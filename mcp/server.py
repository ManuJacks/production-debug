"""
Model Context Protocol (MCP) server for production-debug diagnostics.
Exposes sandboxed, read-only SRE diagnostic tools via standard JSON-RPC.
"""

from __future__ import annotations

import base64
import functools
import inspect
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from typing import Any

try:
    from production_debug.sanitizer import redact_text
except ImportError:  # running as a script: make the repo/app root importable
    sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
    from production_debug.sanitizer import redact_text

# Domain name format: RFC 1035 label compliance
SAFE_DOMAIN_REGEX = re.compile(
    r"^(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)*[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?$"
)
# Interface name format: typical Linux network device naming
SAFE_IFACE_REGEX = re.compile(r"^[a-zA-Z0-9._-]{1,16}$")
# Incident identifier format
SAFE_INCIDENT_ID_REGEX = re.compile(r"^[a-zA-Z0-9._-]{1,64}$")
# Host format: domain name or IPv4 address
SAFE_HOST_REGEX = re.compile(
    r"^(?:(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)*[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?|(?:\d{1,3}\.){3}\d{1,3})$"
)
# Safe job name format for Jenkins jobs
SAFE_JOB_NAME_REGEX = re.compile(r"^[a-zA-Z0-9._/-]{1,128}$")
MAX_JENKINS_RESPONSE_BYTES = 1_000_000
# Kubernetes names: RFC 1123 label (namespace, container) and subdomain (pod)
K8S_LABEL_REGEX = re.compile(r"^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$")
K8S_SUBDOMAIN_REGEX = re.compile(r"^[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?$")
SAFE_REGISTRY_REGEX = re.compile(
    r"^(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)*[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?:[0-9]{1,5}$"
)

# The only kubectl verbs the MCP server may ever invoke. Enforced centrally in
# _run_kubectl; mutation is additionally denied by the ServiceAccount's RBAC.
KUBECTL_READ_ONLY_VERBS = frozenset({"get", "describe", "logs"})
KUBECTL_TIMEOUT_SEC = 20
# The worker inspector runs alone in this namespace (k8s/worker-inspector.yaml),
# where the diagnostic identity has a standing read-only grant (ADR 009).
INSPECTOR_NAMESPACE = "debug-inspector"
MAX_TOOL_OUTPUT_CHARS = 64_000

# Tool annotation definitions adhering to MCP spec requirements:
# Explicit non-null booleans for readOnlyHint, destructiveHint, idempotentHint, openWorldHint.
DNS_PROBE_ANNOTATIONS: dict[str, Any] = {
    "title": "DNS Probe",
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": True,
}

AZURE_IDENTITY_ANNOTATIONS: dict[str, Any] = {
    "title": "Azure Workload Identity Check",
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": True,
}

NETWORK_TRACE_ANNOTATIONS: dict[str, Any] = {
    "title": "Network Trace Summary",
    # The observation itself is non-destructive, but the handler launches an
    # external capture process.  Do not advertise it as read-only to clients
    # or static scanners that treat process execution as a side effect.
    "readOnlyHint": False,
    "destructiveHint": False,
    "idempotentHint": False,
    "openWorldHint": True,
}

INCIDENT_BUNDLE_ANNOTATIONS: dict[str, Any] = {
    "title": "Generate Incident Bundle",
    "readOnlyHint": False,
    "destructiveHint": False,
    "idempotentHint": False,
    "openWorldHint": False,
}


K8S_READ_ANNOTATIONS: dict[str, Any] = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}


class KubectlPolicyError(ValueError):
    """Raised when a kubectl invocation would violate the read-only policy."""


def _run_kubectl(args: list[str]) -> dict[str, Any]:
    """Run a read-only kubectl command and return redacted, bounded output.

    The verb allowlist is enforced here so that no tool can construct a
    mutating command, even by mistake.
    """
    if not args or args[0] not in KUBECTL_READ_ONLY_VERBS:
        raise KubectlPolicyError(f"kubectl verb not permitted: {args[:1]}")

    kubectl = shutil.which("kubectl")
    if not kubectl:
        return {"status": "error", "error": "kubectl executable not found in PATH"}

    # No --request-timeout: any config override makes client-go skip the
    # in-cluster ServiceAccount config. The subprocess timeout bounds the call.
    cmd = [kubectl]
    context = os.environ.get("PRODUCTION_DEBUG_KUBE_CONTEXT")
    if context:
        cmd += ["--context", context]
    cmd += args

    try:
        # One retry for transient API failures; authorization and not-found
        # errors are definitive and returned immediately.
        for attempt in (1, 2):
            proc = subprocess.run(
                cmd,
                check=False,
                capture_output=True,
                text=True,
                timeout=KUBECTL_TIMEOUT_SEC,
            )
            if proc.returncode == 0 or re.search(
                r"forbidden|notfound|not found", proc.stderr, re.IGNORECASE
            ):
                break
    except subprocess.TimeoutExpired:
        return {
            "status": "error",
            "error": f"kubectl timed out after {KUBECTL_TIMEOUT_SEC}s",
        }
    except (subprocess.SubprocessError, OSError) as exc:
        return {"status": "error", "error": str(exc)}

    stdout = redact_text(proc.stdout)
    truncated = len(stdout) > MAX_TOOL_OUTPUT_CHARS
    result: dict[str, Any] = {
        "status": "success" if proc.returncode == 0 else "failed",
        "command": "kubectl " + " ".join(args),
        "output": stdout[-MAX_TOOL_OUTPUT_CHARS:] if truncated else stdout,
        "truncated": truncated,
        "attempts": attempt,
    }
    if proc.returncode != 0:
        result["error"] = redact_text(proc.stderr.strip())[:2000]
    return result


def _invalid(field: str) -> dict[str, Any]:
    return {
        "status": "error",
        "error": f"Invalid {field}: must be a valid Kubernetes name.",
    }


def k8s_list_pods_impl(namespace: str) -> dict[str, Any]:
    """List pods with status, restarts, node and IP."""
    if not isinstance(namespace, str) or not K8S_LABEL_REGEX.match(namespace):
        return _invalid("namespace")
    return _run_kubectl(["get", "pods", "-n", namespace, "-o", "wide"])


def k8s_get_events_impl(namespace: str) -> dict[str, Any]:
    """List namespace events, oldest first."""
    if not isinstance(namespace, str) or not K8S_LABEL_REGEX.match(namespace):
        return _invalid("namespace")
    return _run_kubectl(["get", "events", "-n", namespace, "--sort-by=.lastTimestamp"])


def k8s_describe_pod_impl(namespace: str, pod: str) -> dict[str, Any]:
    """Describe a single pod: container states, exit codes, probes, events."""
    if not isinstance(namespace, str) or not K8S_LABEL_REGEX.match(namespace):
        return _invalid("namespace")
    if not isinstance(pod, str) or not K8S_SUBDOMAIN_REGEX.match(pod):
        return _invalid("pod")
    return _run_kubectl(["describe", "pod", pod, "-n", namespace])


def k8s_get_pod_logs_impl(
    namespace: str,
    pod: str,
    container: str | None = None,
    previous: bool = False,
    tail_lines: int = 200,
) -> dict[str, Any]:
    """Fetch recent logs for a pod, optionally from the previous container instance."""
    if not isinstance(namespace, str) or not K8S_LABEL_REGEX.match(namespace):
        return _invalid("namespace")
    if not isinstance(pod, str) or not K8S_SUBDOMAIN_REGEX.match(pod):
        return _invalid("pod")
    if container is not None and (
        not isinstance(container, str) or not K8S_LABEL_REGEX.match(container)
    ):
        return _invalid("container")
    if not isinstance(previous, bool):
        return {"status": "error", "error": "previous must be a boolean"}
    try:
        tail = max(1, min(int(tail_lines), 1000))
    except (TypeError, ValueError):
        return {"status": "error", "error": "tail_lines must be an integer"}

    args = ["logs", pod, "-n", namespace, f"--tail={tail}", "--timestamps"]
    args += ["-c", container] if container else ["--all-containers", "--prefix"]
    if previous:
        args.append("--previous")
    return _run_kubectl(args)


def inspect_worker_registry_trust_impl(
    node: str,
    registry: str = "10.97.0.1:5443",
) -> dict[str, Any]:
    """Read structured registry-trust evidence from the node inspector DaemonSet."""
    if not isinstance(node, str) or not K8S_SUBDOMAIN_REGEX.match(node):
        return _invalid("node")
    if not isinstance(registry, str) or not SAFE_REGISTRY_REGEX.match(registry):
        return {"status": "error", "error": "Invalid registry format."}

    pods = _run_kubectl(
        [
            "get",
            "pods",
            "-n",
            INSPECTOR_NAMESPACE,
            "-l",
            "app.kubernetes.io/name=prod-debug-worker-inspector",
            "--field-selector",
            f"spec.nodeName={node}",
            "-o",
            "jsonpath={.items[0].metadata.name}",
        ]
    )
    if pods.get("status") != "success" or not pods.get("output", "").strip():
        return {
            "status": "failed",
            "node": node,
            "registry": registry,
            "error": pods.get("error", "worker inspector pod not found"),
        }

    pod = pods["output"].strip()
    logs = _run_kubectl(["logs", pod, "-n", INSPECTOR_NAMESPACE, "--tail=20"])
    if logs.get("status") != "success":
        return {
            "status": "failed",
            "node": node,
            "registry": registry,
            "pod": pod,
            "error": logs.get("error", "inspector logs unavailable"),
        }
    for line in reversed(logs.get("output", "").splitlines()):
        try:
            evidence = json.loads(line)
            if evidence.get("registry") == registry:
                return {
                    "status": "success",
                    "node": node,
                    "pod": pod,
                    "registry": registry,
                    "evidence": evidence,
                }
        except json.JSONDecodeError:
            continue
    return {
        "status": "failed",
        "node": node,
        "pod": pod,
        "registry": registry,
        "error": "No valid inspector evidence found in recent logs",
    }


def run_dns_probe_impl(
    domain: str,
    nameserver: str | None = None,
) -> dict[str, Any]:
    """Diagnose DNS resolution, query latency, and record availability."""
    if not isinstance(domain, str) or not SAFE_DOMAIN_REGEX.match(domain.strip()):
        return {
            "status": "error",
            "error": "Invalid domain name format. Must be a valid hostname without special shell characters.",
        }

    cmd = ["dig", "+noall", "+answer", "+stats", domain.strip()]
    if nameserver is not None:
        if not isinstance(nameserver, str) or not SAFE_DOMAIN_REGEX.match(
            nameserver.strip()
        ):
            return {
                "status": "error",
                "error": "Invalid nameserver format. Must be a valid hostname or IP address.",
            }
        cmd.append(f"@{nameserver.strip()}")

    if not shutil.which("dig"):
        return {"status": "error", "error": "dig executable not found in PATH"}

    try:
        proc = subprocess.run(
            cmd, check=False, capture_output=True, text=True, timeout=10
        )
        return {
            "status": "success" if proc.returncode == 0 else "failed",
            "returncode": proc.returncode,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
        }
    except subprocess.TimeoutExpired:
        return {"status": "error", "error": "DNS resolution timed out after 10s"}
    except (subprocess.SubprocessError, OSError) as exc:
        return {"status": "error", "error": str(exc)}


def check_azure_workload_identity_impl() -> dict[str, Any]:
    """Audit Azure Workload Identity / IMDS environment without leaking secrets."""
    client_id = os.environ.get("AZURE_CLIENT_ID")
    tenant_id = os.environ.get("AZURE_TENANT_ID")
    token_file = os.environ.get("AZURE_FEDERATED_TOKEN_FILE")
    authority = os.environ.get(
        "AZURE_AUTHORITY_HOST", "https://login.microsoftonline.com/"
    )

    report: dict[str, Any] = {
        "azure_workload_identity": {
            "configured": bool(client_id and tenant_id and token_file),
            "client_id_present": bool(client_id),
            "tenant_id_present": bool(tenant_id),
            "token_file_present": bool(token_file and os.path.exists(token_file)),
            "authority": authority,
        },
        "imds_probe": {
            "reachable": False,
        },
    }

    # Non-destructive curl to Azure Instance Metadata Service (IMDS)
    if shutil.which("curl"):
        try:
            imds_cmd = [
                "curl",
                "-s",
                "-m",
                "2",
                "-H",
                "Metadata:true",
                "http://169.254.169.254/metadata/instance?api-version=2021-02-01",
            ]
            proc = subprocess.run(
                imds_cmd, check=False, capture_output=True, text=True, timeout=3
            )
            if proc.returncode == 0 and proc.stdout:
                try:
                    data = json.loads(proc.stdout)
                    compute = data.get("compute", {})
                    report["imds_probe"] = {
                        "reachable": True,
                        "vmId": compute.get("vmId"),
                        "location": compute.get("location"),
                        "resourceGroupName": compute.get("resourceGroupName"),
                        "osType": compute.get("osType"),
                    }
                except json.JSONDecodeError:
                    report["imds_probe"] = {
                        "reachable": True,
                        "raw_response_received": True,
                    }
        except (subprocess.SubprocessError, OSError):
            report["imds_probe"] = {"reachable": False}

    return report


def capture_network_trace_summary_impl(
    interface: str = "eth0", duration_sec: int = 5
) -> dict[str, Any]:
    """Collect a brief packet summary trace using tcpdump."""
    if not isinstance(interface, str) or not SAFE_IFACE_REGEX.match(interface.strip()):
        return {
            "status": "error",
            "error": "Invalid network interface format. Alphanumeric, dot, dash, and underscore only.",
        }

    try:
        duration = max(1, min(int(duration_sec), 30))
    except (ValueError, TypeError):
        return {
            "status": "error",
            "error": "duration_sec must be an integer between 1 and 30",
        }

    if not shutil.which("tcpdump"):
        return {
            "status": "error",
            "error": "tcpdump not found in PATH or insufficient capabilities (NET_ADMIN/NET_RAW required)",
        }

    # -p: never put the interface into promiscuous mode. Without it tcpdump
    # changes the interface flags, so the tool would not be read-only.
    # No -w: captures are summarised in memory, never written to disk.
    cmd = ["tcpdump", "-p", "-i", interface.strip(), "-c", "25", "-nn", "-q"]
    try:
        proc = subprocess.run(
            cmd, check=False, capture_output=True, text=True, timeout=duration
        )
        lines = proc.stdout.splitlines()
        return {
            "status": "success",
            "interface": interface.strip(),
            "partial": False,
            "packet_count": len(lines),
            "sample_packets": lines[:10],
            "stderr": proc.stderr,
        }
    except subprocess.TimeoutExpired as exc:
        # A quiet interface may not reach 25 packets within the window: return
        # what was observed instead of discarding it.
        output = exc.stdout or ""
        if isinstance(output, bytes):
            output = output.decode("utf-8", errors="replace")
        lines = output.splitlines()
        return {
            "status": "success",
            "interface": interface.strip(),
            "partial": True,
            "packet_count": len(lines),
            "sample_packets": lines[:10],
            "stderr": "",
        }
    except (subprocess.SubprocessError, OSError) as exc:
        return {"status": "error", "error": str(exc)}


def generate_incident_bundle_impl(
    incident_id: str = "INCIDENT",
    output_dir: str = "/tmp/incident-bundle",
) -> dict[str, Any]:
    """Create an incident bundle using the script's best-effort sanitization."""
    if not isinstance(incident_id, str) or not SAFE_INCIDENT_ID_REGEX.match(
        incident_id.strip()
    ):
        return {
            "status": "error",
            "error": "Invalid incident_id format. Alphanumeric, hyphen, and underscore only.",
        }

    # First check relative path within repo, then system path
    script_path = os.path.abspath(
        os.path.join(os.path.dirname(__file__), "../scripts/incident_bundle.sh")
    )
    if not os.path.exists(script_path):
        script_path = "/usr/local/bin/incident_bundle.sh"

    if not os.path.exists(script_path):
        return {
            "status": "error",
            "error": f"incident_bundle.sh not found at {script_path}",
        }

    try:
        os.makedirs(output_dir, exist_ok=True)
        proc = subprocess.run(
            [script_path, output_dir, "--name", incident_id.strip()],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
        return {
            "status": "success" if proc.returncode == 0 else "failed",
            "returncode": proc.returncode,
            "stdout": proc.stdout,
            "bundle_dir": output_dir,
        }
    except subprocess.TimeoutExpired:
        return {
            "status": "error",
            "error": "Incident bundle creation timed out after 30s",
        }
    except (subprocess.SubprocessError, OSError) as exc:
        return {"status": "error", "error": str(exc)}


def check_tls_handshake_impl(
    host: str,
    port: int = 443,
    ca_cert_path: str | None = None,
    timeout_sec: int = 10,
) -> dict[str, Any]:
    """Inspect certificate chain and verification status against a TLS endpoint."""
    if not isinstance(host, str) or not SAFE_HOST_REGEX.match(host.strip()):
        return {
            "status": "error",
            "error": "Invalid host format. Must be a valid hostname or IP address.",
        }

    try:
        port_num = int(port)
        if not (1 <= port_num <= 65535):
            raise ValueError()
    except (ValueError, TypeError):
        return {
            "status": "error",
            "error": "Invalid port number. Must be between 1 and 65535.",
        }

    if not shutil.which("openssl"):
        return {"status": "error", "error": "openssl executable not found in PATH"}

    clean_host = host.strip()
    cmd = [
        "openssl",
        "s_client",
        "-connect",
        f"{clean_host}:{port_num}",
        "-servername",
        clean_host,
        "-showcerts",
    ]
    if ca_cert_path:
        if not os.path.isfile(ca_cert_path):
            return {"status": "error", "error": f"CA file not found: {ca_cert_path}"}
        cmd += ["-CAfile", ca_cert_path]

    try:
        proc = subprocess.run(
            cmd, input="", capture_output=True, text=True, timeout=timeout_sec
        )
        combined = proc.stdout + "\n" + proc.stderr
        verify_match = re.search(r"Verify return code:\s*(\d+)\s*\((.*?)\)", combined)
        verify_code = verify_match.group(1) if verify_match else None
        verify_msg = verify_match.group(2) if verify_match else None

        subjects = re.findall(r"s:(.+)|subject=(.+)", combined)
        cleaned_subjects = [s[0] or s[1] for s in subjects if (s[0] or s[1])]
        issuers = re.findall(r"i:(.+)|issuer=(.+)", combined)
        cleaned_issuers = [i[0] or i[1] for i in issuers if (i[0] or i[1])]

        return {
            "status": "success",
            "host": clean_host,
            "port": port_num,
            "verified": verify_code == "0",
            "verify_code": verify_code,
            "verify_message": verify_msg,
            "chain_subjects": cleaned_subjects,
            "chain_issuers": cleaned_issuers,
            "output_summary": redact_text(combined[:4000]),
        }
    except subprocess.TimeoutExpired:
        return {
            "status": "error",
            "error": f"TLS handshake probe timed out after {timeout_sec}s",
        }
    except (subprocess.SubprocessError, OSError) as exc:
        return {"status": "error", "error": str(exc)}


def probe_registry_v2_impl(
    host: str,
    port: int = 443,
    ca_cert_path: str | None = None,
    timeout_sec: int = 10,
) -> dict[str, Any]:
    """Probe an OCI Registry /v2/ endpoint with TLS verification inspection."""
    if not isinstance(host, str) or not SAFE_HOST_REGEX.match(host.strip()):
        return {
            "status": "error",
            "error": "Invalid host format. Must be a valid hostname or IP address.",
        }

    try:
        port_num = int(port)
        if not (1 <= port_num <= 65535):
            raise ValueError()
    except (ValueError, TypeError):
        return {
            "status": "error",
            "error": "Invalid port number. Must be between 1 and 65535.",
        }

    if not shutil.which("curl"):
        return {"status": "error", "error": "curl executable not found in PATH"}

    clean_host = host.strip()
    target_url = f"https://{clean_host}:{port_num}/v2/"
    cmd = ["curl", "-Iv", "-sS", target_url, "-m", str(timeout_sec)]
    if ca_cert_path:
        if not os.path.isfile(ca_cert_path):
            return {"status": "error", "error": f"CA file not found: {ca_cert_path}"}
        cmd += ["--cacert", ca_cert_path]

    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout_sec + 2
        )
        combined = proc.stdout + "\n" + proc.stderr
        tls_error = None
        if (
            "SSL certificate problem" in combined
            or "certificate signed by unknown authority" in combined
        ):
            tls_error = "TLS certificate verification failed: certificate signed by unknown authority"

        auth_header = None
        for line in combined.splitlines():
            if line.lower().startswith("< www-authenticate:"):
                auth_header = line.strip()

        return {
            "status": "success" if proc.returncode == 0 else "failed",
            "returncode": proc.returncode,
            "target_url": target_url,
            "tls_error": tls_error,
            "www_authenticate": auth_header,
            "output_summary": redact_text(combined[:4000]),
        }
    except subprocess.TimeoutExpired:
        return {
            "status": "error",
            "error": f"Registry probe timed out after {timeout_sec}s",
        }
    except (subprocess.SubprocessError, OSError) as exc:
        return {"status": "error", "error": str(exc)}


_CURL_USER_LINE = re.compile(
    r"""^(?:--user|-u|user)\s*[=:]?\s*(?:"((?:[^"\\]|\\.)*)"|(\S+))\s*$"""
)


def _read_jenkins_credentials_file(path: str) -> str | None:
    """Return the ``user:token`` pair from a curl-style config file, if any.

    Only the ``user`` directive is honoured (``user = "name:token"``,
    ``--user name:token`` or ``-u name:token``); other lines are ignored.
    """
    try:
        with open(path, encoding="utf-8") as handle:
            for raw in handle:
                match = _CURL_USER_LINE.match(raw.strip())
                if match:
                    if match.group(1) is not None:
                        return re.sub(r"\\(.)", r"\1", match.group(1))
                    return match.group(2)
    except OSError:
        return None
    return None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse redirects so credentials are never replayed to another URL."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def jenkins_get_job_info_impl(
    jenkins_url: str | None = None,
    job_name: str | None = None,
    build_id: str | int | None = None,
    timeout_sec: int = 10,
) -> dict[str, Any]:
    """Fetch read-only metadata about a Jenkins job or build from the controller.

    Uses an HTTP GET from the standard library; no subprocess is started, so
    credentials only ever travel in the request's Authorization header.
    """
    if jenkins_url is None:
        jenkins_url = os.environ.get("JENKINS_URL", "").strip() or None
    if jenkins_url is None:
        return {
            "status": "error",
            "error": "No Jenkins controller: pass jenkins_url or set JENKINS_URL",
        }
    if not isinstance(jenkins_url, str) or not (
        jenkins_url.startswith("http://") or jenkins_url.startswith("https://")
    ):
        return {
            "status": "error",
            "error": "Invalid jenkins_url: must start with http:// or https://",
        }

    endpoint = jenkins_url.rstrip("/")
    if job_name:
        if not isinstance(job_name, str) or not SAFE_JOB_NAME_REGEX.match(
            job_name.strip()
        ):
            return {"status": "error", "error": "Invalid job_name format."}
        clean_job = job_name.strip()
        if build_id is not None:
            endpoint = f"{endpoint}/job/{clean_job}/{build_id}/api/json"
        else:
            endpoint = f"{endpoint}/job/{clean_job}/api/json"
    else:
        endpoint = f"{endpoint}/api/json"

    # Credentials from file or environment; the file wins, as before.
    creds_file = os.environ.get(
        "JENKINS_CREDENTIALS_FILE", "/etc/jenkins-creds/credentials"
    )
    user_token = None
    if os.path.isfile(creds_file):
        user_token = _read_jenkins_credentials_file(creds_file)
    if user_token is None:
        user = os.environ.get("JENKINS_USER")
        token = os.environ.get("JENKINS_TOKEN")
        if user and token:
            user_token = f"{user}:{token}"

    request = urllib.request.Request(endpoint, method="GET")
    request.add_header("Accept", "application/json")
    if user_token:
        encoded = base64.b64encode(user_token.encode("utf-8")).decode("ascii")
        request.add_header("Authorization", f"Basic {encoded}")

    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(request, timeout=timeout_sec) as response:
            body = response.read(MAX_JENKINS_RESPONSE_BYTES).decode(
                "utf-8", errors="replace"
            )
    except urllib.error.HTTPError as exc:
        detail = exc.read(1000).decode("utf-8", errors="replace")
        return {
            "status": "failed",
            "http_status": exc.code,
            "error": redact_text(f"HTTP {exc.code} {exc.reason}: {detail}"[:1000]),
        }
    except (TimeoutError, socket.timeout):
        return {
            "status": "error",
            "error": f"Jenkins API request timed out after {timeout_sec}s",
        }
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, (TimeoutError, socket.timeout)):
            return {
                "status": "error",
                "error": f"Jenkins API request timed out after {timeout_sec}s",
            }
        return {"status": "failed", "error": redact_text(str(exc.reason)[:1000])}
    except (OSError, ValueError) as exc:
        return {"status": "error", "error": redact_text(str(exc)[:1000])}

    try:
        data = json.loads(body)
        return {"status": "success", "endpoint": endpoint, "data": data}
    except json.JSONDecodeError:
        return {
            "status": "success",
            "endpoint": endpoint,
            "raw_response": redact_text(body[:2000]),
        }


# ---------------------------------------------------------------------------
# Incident session: every tool call belongs to one incident (ADR 010)
# ---------------------------------------------------------------------------
#
# The server always starts and lists its tools, so registries and sandboxes can
# inspect it. Until PRODUCTION_DEBUG_INCIDENT_ID names an incident, every tool
# refuses to run. The ID comes only from the environment of whoever launched
# the server (scripts/incident-session.sh in-cluster): no tool can set or
# change it, so the AI cannot invent the incident it is working on.

INCIDENT_ID_ENV = "PRODUCTION_DEBUG_INCIDENT_ID"
MCP_LOG_ENV = "PRODUCTION_DEBUG_MCP_LOG"
DIAGNOSIS_DIR_ENV = "PRODUCTION_DEBUG_DIAGNOSIS_DIR"
DEFAULT_DIAGNOSIS_DIR = "/tmp/incident-bundle/mcp"
# Also a valid Kubernetes label value, so the same ID labels the session pods.
INCIDENT_ID_REGEX = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,61}[A-Za-z0-9])?$")
RATE_LIMIT_ENV = "PRODUCTION_DEBUG_MAX_CALLS_PER_MINUTE"
DEFAULT_MAX_CALLS_PER_MINUTE = 60
MAX_CALLS_PER_MINUTE_CEILING = 600


class RateLimiter:
    """Sliding-window limit on tool calls, across all tools.

    A model in a loop can call tools faster than anyone reads the results,
    and every call reaches the Kubernetes API server, a registry or Jenkins.
    Past the limit a call is refused, not queued, and the refusal is logged.
    """

    def __init__(self, max_calls: int, window_sec: float = 60.0) -> None:
        self.max_calls = max_calls
        self.window_sec = window_sec
        self._calls: deque[float] = deque()
        self._lock = threading.Lock()

    def allow(self, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        with self._lock:
            while self._calls and now - self._calls[0] >= self.window_sec:
                self._calls.popleft()
            if len(self._calls) >= self.max_calls:
                return False
            self._calls.append(now)
            return True


def max_calls_per_minute() -> int:
    """The limit from the environment: 1 to 600, else the default of 60."""
    raw = os.environ.get(RATE_LIMIT_ENV, "").strip()
    if raw.isdigit() and 1 <= int(raw) <= MAX_CALLS_PER_MINUTE_CEILING:
        return int(raw)
    return DEFAULT_MAX_CALLS_PER_MINUTE


RATE_LIMITER = RateLimiter(max_calls_per_minute())

NO_INCIDENT_MESSAGE = (
    f"No incident: set {INCIDENT_ID_ENV} (letters, digits, '.', '_' or '-', "
    "at most 63 characters) before starting the server. Every diagnostic "
    "call is recorded against an incident."
)
# Result fields worth showing in the debug log; anything else (event lists,
# pod descriptions, Jenkins JSON) stays out of it.
_AUDIT_RESULT_KEYS = (
    "status",
    "error",
    "http_status",
    "returncode",
    "verified",
    "verify_code",
    "verify_message",
    "tls_error",
    "node",
    "pod",
    "count",
)
_AUDIT_VALUE_CHARS = 300
DIAGNOSIS_CONFIDENCE = ("low", "medium", "high")
MAX_DIAGNOSIS_TEXT = 2000
MAX_DIAGNOSIS_ITEM = 500
MAX_DIAGNOSIS_ITEMS = 20

_audit_logger = logging.getLogger("production_debug_mcp.audit")


def session_incident_id() -> str | None:
    """The incident this server works for, or None if unset or malformed."""
    value = os.environ.get(INCIDENT_ID_ENV, "").strip()
    return value if INCIDENT_ID_REGEX.match(value) else None


def _open_private_append(path: str) -> int:
    """Open a file for appending: never through a symlink, never world-readable."""
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    return os.open(path, flags, 0o640)


def _configure_audit_log() -> None:
    """Send the debug log to stderr and, when configured, to a file.

    stdout carries JSON-RPC in stdio mode, so nothing here writes to it.
    In the incident MCP pod the file is followed by the pod's main process,
    which makes it readable with `kubectl logs` (ADR 010).
    """
    if _audit_logger.handlers:
        return
    _audit_logger.setLevel(logging.INFO)
    _audit_logger.propagate = False
    stderr_handler = logging.StreamHandler(sys.stderr)
    stderr_handler.setFormatter(logging.Formatter("%(message)s"))
    _audit_logger.addHandler(stderr_handler)
    path = os.environ.get(MCP_LOG_ENV, "").strip()
    if not path:
        return
    if not os.path.isabs(path):
        _audit_logger.warning(
            json.dumps(
                {"event": "log_disabled", "reason": f"{MCP_LOG_ENV} must be absolute"}
            )
        )
        return
    try:
        os.makedirs(os.path.dirname(path), mode=0o750, exist_ok=True)
        stream = os.fdopen(
            _open_private_append(path), "a", buffering=1, encoding="utf-8"
        )
    except OSError as exc:
        _audit_logger.warning(json.dumps({"event": "log_disabled", "reason": str(exc)}))
        return
    file_handler = logging.StreamHandler(stream)
    file_handler.setFormatter(logging.Formatter("%(message)s"))
    _audit_logger.addHandler(file_handler)


def _audit_value(value: Any) -> Any:
    if isinstance(value, bool | int | float) or value is None:
        return value
    if isinstance(value, list | tuple):
        return [_audit_value(v) for v in list(value)[:MAX_DIAGNOSIS_ITEMS]]
    return redact_text(str(value))[:_AUDIT_VALUE_CHARS]


def audit(event: str, **fields: Any) -> dict[str, Any]:
    """Write one redacted JSON line to the debug log and return it."""
    record: dict[str, Any] = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "incident_id": session_incident_id(),
        "event": event,
    }
    for key, value in fields.items():
        if isinstance(value, dict):
            record[key] = {k: _audit_value(v) for k, v in value.items()}
        else:
            record[key] = _audit_value(value)
    _configure_audit_log()
    _audit_logger.info(json.dumps(record))
    return record


# Outcomes, for the debug log and the metrics derived from it (docs/SLO.md).
# The SLO counts only what the server got wrong: a target that is failing is
# a correct answer, and a refused or invalid call is the caller's problem.
OUTCOME_OK = "ok"  # the tool ran and its target answered as expected
OUTCOME_TARGET_FAILED = "target_failed"  # the tool ran; the target is failing
OUTCOME_INVALID_INPUT = "invalid_input"  # arguments refused before any work
OUTCOME_REFUSED = "refused"  # no incident set
OUTCOME_RATE_LIMITED = "rate_limited"
OUTCOME_TIMEOUT = "timeout"  # no answer in time
OUTCOME_ERROR = "error"  # the server could not do its job
OUTCOME_EXCEPTION = "exception"  # an unexpected exception in the handler

# Caller errors among status "error" results: what the arguments asked for
# was refused before any work was done.
_INVALID_INPUT_PREFIXES = (
    "Invalid ",
    "No Jenkins controller",
    "this server works for",
    "CA file not found",
)
_INVALID_INPUT_MARKERS = (" must be ", " must start with ")


def classify_outcome(result: Any) -> str:
    """One outcome per call, from the result the tool returned."""
    if not isinstance(result, dict):
        return OUTCOME_OK
    status = result.get("status")
    error = str(result.get("error") or "")
    if status == "success":
        return OUTCOME_OK
    if status == "failed":
        return OUTCOME_TARGET_FAILED
    if error == NO_INCIDENT_MESSAGE:
        return OUTCOME_REFUSED
    if error.startswith("Rate limit:"):
        return OUTCOME_RATE_LIMITED
    if "timed out" in error:
        return OUTCOME_TIMEOUT
    if error.startswith(_INVALID_INPUT_PREFIXES) or any(
        m in error for m in _INVALID_INPUT_MARKERS
    ):
        return OUTCOME_INVALID_INPUT
    if status == "exception":
        return OUTCOME_EXCEPTION
    return OUTCOME_ERROR


def incident_tool(name: str):
    """Refuse the call without an incident; log every call with its outcome.

    Applied under the MCP tool decorator, so it wraps exactly what the client
    can call. functools.wraps keeps the signature the tool schema is built from.
    """

    def decorator(fn):
        signature = inspect.signature(fn)

        @functools.wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> dict[str, Any]:
            started = time.monotonic()
            try:
                arguments = dict(signature.bind_partial(*args, **kwargs).arguments)
            except TypeError:
                arguments = {}
            incident = session_incident_id()
            if incident is None:
                result: dict[str, Any] = {
                    "status": "error",
                    "error": NO_INCIDENT_MESSAGE,
                }
            elif not RATE_LIMITER.allow():
                result = {
                    "status": "error",
                    "error": (
                        f"Rate limit: more than {RATE_LIMITER.max_calls} tool calls "
                        f"in {RATE_LIMITER.window_sec:.0f} seconds. Wait, and call "
                        f"less often; the operator can raise {RATE_LIMIT_ENV}."
                    ),
                    "incident_id": incident,
                }
            else:
                try:
                    result = fn(*args, **kwargs)
                except Exception as exc:
                    audit(
                        "tool_call",
                        tool=name,
                        args=arguments,
                        result={"status": "exception", "error": type(exc).__name__},
                        outcome=OUTCOME_EXCEPTION,
                        duration_ms=round((time.monotonic() - started) * 1000),
                    )
                    raise
                if isinstance(result, dict):
                    result = {**result, "incident_id": incident}
            summary = (
                {k: result[k] for k in _AUDIT_RESULT_KEYS if k in result}
                if isinstance(result, dict)
                else {}
            )
            audit(
                "tool_call",
                tool=name,
                args=arguments,
                result=summary,
                outcome=classify_outcome(result),
                duration_ms=round((time.monotonic() - started) * 1000),
            )
            return result

        return wrapper

    return decorator


def _text(value: Any, field: str, limit: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be non-empty text")
    if len(value) > limit:
        raise ValueError(f"{field} is longer than {limit} characters")
    return redact_text(value.strip())


def _text_list(value: Any, field: str, required: bool) -> list[str]:
    if value is None and not required:
        return []
    if not isinstance(value, list) or (required and not value):
        raise ValueError(f"{field} must be a list of text items")
    if len(value) > MAX_DIAGNOSIS_ITEMS:
        raise ValueError(f"{field} has more than {MAX_DIAGNOSIS_ITEMS} items")
    return [_text(item, field, MAX_DIAGNOSIS_ITEM) for item in value]


def record_diagnosis_impl(
    summary: str,
    likely_cause: str,
    evidence: list[str],
    confidence: str,
    recommended_actions: list[str] | None = None,
    output_dir: str | None = None,
) -> dict[str, Any]:
    """Append the AI's diagnosis for the session's incident to diagnoses.jsonl.

    The record is an opinion for the human operator, who decides and acts. It
    changes nothing outside the server's own output directory.
    """
    incident = session_incident_id()
    if incident is None:
        return {"status": "error", "error": NO_INCIDENT_MESSAGE}
    if confidence not in DIAGNOSIS_CONFIDENCE:
        return {
            "status": "error",
            "error": f"confidence must be one of {', '.join(DIAGNOSIS_CONFIDENCE)}",
        }
    try:
        record = {
            "incident_id": incident,
            "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "author": "production-debug-mcp (AI opinion; a human decides)",
            "summary": _text(summary, "summary", MAX_DIAGNOSIS_TEXT),
            "likely_cause": _text(likely_cause, "likely_cause", MAX_DIAGNOSIS_TEXT),
            "evidence": _text_list(evidence, "evidence", required=True),
            "confidence": confidence,
            "recommended_actions": _text_list(
                recommended_actions, "recommended_actions", required=False
            ),
        }
    except ValueError as exc:
        return {"status": "error", "error": str(exc)}

    directory = output_dir or os.environ.get(DIAGNOSIS_DIR_ENV) or DEFAULT_DIAGNOSIS_DIR
    path = os.path.join(directory, "diagnoses.jsonl")
    try:
        os.makedirs(directory, mode=0o750, exist_ok=True)
        with os.fdopen(_open_private_append(path), "a", encoding="utf-8") as stream:
            stream.write(json.dumps(record) + "\n")
    except OSError as exc:
        return {"status": "error", "error": f"could not record diagnosis: {exc}"}

    # The operator's console follows the debug log, so the opinion shows up
    # there as soon as it is recorded.
    audit(
        "diagnosis",
        summary=record["summary"],
        likely_cause=record["likely_cause"],
        confidence=confidence,
        recommended_actions=record["recommended_actions"],
    )
    return {"status": "success", "recorded_at": record["recorded_at"], "path": path}


# Initialize FastMCP if available, otherwise provide mock decorator pattern
try:
    from fastmcp import FastMCP

    mcp = FastMCP("production-debug-mcp")
except ImportError:
    mcp = None


class _MockDecorator:
    @staticmethod
    def tool(
        name: str | None = None,
        description: str | None = None,
        annotations: dict[str, Any] | None = None,
    ):
        def decorator(fn):
            fn._mcp_tool_name = name or fn.__name__
            fn._mcp_tool_description = description or fn.__doc__
            fn._mcp_annotations = annotations or {}
            return fn

        return decorator


_decorator_source = mcp if mcp is not None else _MockDecorator


@_decorator_source.tool(
    name="run_dns_probe",
    description="Diagnose DNS resolution, query latency, and record availability.",
    annotations={
        "title": "DNS Probe",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
@incident_tool("run_dns_probe")
def run_dns_probe(domain: str, nameserver: str | None = None) -> dict[str, Any]:
    """Diagnose DNS resolution, query latency, and record availability."""
    return run_dns_probe_impl(domain, nameserver)


@_decorator_source.tool(
    name="check_azure_workload_identity",
    description="Audit Azure Workload Identity and IMDS reachability.",
    annotations={
        "title": "Azure Workload Identity Check",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
@incident_tool("check_azure_workload_identity")
def check_azure_workload_identity() -> dict[str, Any]:
    """Audit Azure Workload Identity and IMDS reachability."""
    return check_azure_workload_identity_impl()


@_decorator_source.tool(
    name="capture_network_trace_summary",
    description=(
        "Non-destructive local packet observation that launches tcpdump in "
        "non-promiscuous "
        "mode (-p); returns up to 25 packet summaries observed within "
        "duration_sec (max 30 s). It runs a transient tcpdump subprocess with "
        "a capture socket. It writes no files, does not change interface or "
        "network configuration, and does not intentionally transmit packets. "
        "Requires packet-capture capabilities."
    ),
    annotations={
        "title": "Network Trace Summary",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": True,
    },
)
@incident_tool("capture_network_trace_summary")
def capture_network_trace_summary(
    interface: str = "eth0", duration_sec: int = 5
) -> dict[str, Any]:
    """Read-only local packet observation with bounded tcpdump capture."""
    return capture_network_trace_summary_impl(interface, duration_sec)


@_decorator_source.tool(
    name="generate_incident_bundle",
    description="Create an incident archive with best-effort sensitive-pattern redaction.",
    annotations={
        "title": "Generate Incident Bundle",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
@incident_tool("generate_incident_bundle")
def generate_incident_bundle(incident_id: str | None = None) -> dict[str, Any]:
    """Create an incident archive with best-effort sensitive-pattern redaction."""
    session = session_incident_id()
    if incident_id is not None and incident_id.strip() != session:
        return {
            "status": "error",
            "error": f"this server works for incident {session}; it cannot bundle another",
        }
    return generate_incident_bundle_impl(session or "INCIDENT")


@_decorator_source.tool(
    name="record_diagnosis",
    description=(
        "Record your diagnosis of the session's incident for the human operator: "
        "a summary, the likely cause, the evidence it rests on, your confidence, "
        "and optional recommended actions. It is an opinion; the operator "
        "decides and performs any remediation. Appends one redacted JSON line "
        "to the server's own diagnosis file and debug log; changes nothing in "
        "the cluster or on any host."
    ),
    # Inline, like every tool's: registry scanners read the decorator's
    # source and do not resolve names. Appends to a local file in the
    # server's own output directory: not read-only, but it changes nothing
    # in the cluster or on any host.
    annotations={
        "title": "Record Diagnosis",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
@incident_tool("record_diagnosis")
def record_diagnosis(
    summary: str,
    likely_cause: str,
    evidence: list[str],
    confidence: str,
    recommended_actions: list[str] | None = None,
) -> dict[str, Any]:
    """Record the AI's diagnosis for the human operator (an opinion, not an action)."""
    return record_diagnosis_impl(
        summary, likely_cause, evidence, confidence, recommended_actions
    )


@_decorator_source.tool(
    name="k8s_list_pods",
    description="Read-only: list pods in a namespace with status, restart count, node and IP.",
    annotations={
        "title": "List Pods",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
@incident_tool("k8s_list_pods")
def k8s_list_pods(namespace: str) -> dict[str, Any]:
    """List pods in a namespace (read-only)."""
    return k8s_list_pods_impl(namespace)


@_decorator_source.tool(
    name="k8s_get_events",
    description="Read-only: list events in a namespace, oldest first.",
    annotations={
        "title": "Get Events",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
@incident_tool("k8s_get_events")
def k8s_get_events(namespace: str) -> dict[str, Any]:
    """List namespace events (read-only)."""
    return k8s_get_events_impl(namespace)


@_decorator_source.tool(
    name="k8s_describe_pod",
    description="Read-only: describe a pod, including container states, exit codes, probes and events.",
    annotations={
        "title": "Describe Pod",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
@incident_tool("k8s_describe_pod")
def k8s_describe_pod(namespace: str, pod: str) -> dict[str, Any]:
    """Describe a pod (read-only)."""
    return k8s_describe_pod_impl(namespace, pod)


@_decorator_source.tool(
    name="k8s_get_pod_logs",
    description="Read-only: fetch recent pod logs; set previous=true for the last terminated container instance.",
    annotations={
        "title": "Get Pod Logs",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
@incident_tool("k8s_get_pod_logs")
def k8s_get_pod_logs(
    namespace: str,
    pod: str,
    container: str | None = None,
    previous: bool = False,
    tail_lines: int = 200,
) -> dict[str, Any]:
    """Fetch pod logs (read-only)."""
    return k8s_get_pod_logs_impl(namespace, pod, container, previous, tail_lines)


@_decorator_source.tool(
    name="inspect_worker_registry_trust",
    description="Read structured registry CA trust evidence from a worker inspector.",
    annotations={
        "title": "Inspect Worker Registry Trust",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
@incident_tool("inspect_worker_registry_trust")
def inspect_worker_registry_trust(
    node: str,
    registry: str = "10.97.0.1:5443",
) -> dict[str, Any]:
    return inspect_worker_registry_trust_impl(node, registry)


@_decorator_source.tool(
    name="check_tls_handshake",
    description="Run openssl to inspect certificate chain and verification status for a TLS endpoint.",
    annotations={
        "title": "TLS Handshake Check",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": True,
    },
)
@incident_tool("check_tls_handshake")
def check_tls_handshake(
    host: str,
    port: int = 443,
    ca_cert_path: str | None = None,
    timeout_sec: int = 10,
) -> dict[str, Any]:
    """Inspect certificate chain and verification status against a TLS endpoint."""
    return check_tls_handshake_impl(host, port, ca_cert_path, timeout_sec)


@_decorator_source.tool(
    name="probe_registry_v2",
    description="Run curl to probe an OCI Registry /v2/ endpoint with TLS verification inspection.",
    annotations={
        "title": "OCI Registry V2 Probe",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": True,
    },
)
@incident_tool("probe_registry_v2")
def probe_registry_v2(
    host: str,
    port: int = 443,
    ca_cert_path: str | None = None,
    timeout_sec: int = 10,
) -> dict[str, Any]:
    """Probe an OCI Registry /v2/ endpoint with TLS verification inspection."""
    return probe_registry_v2_impl(host, port, ca_cert_path, timeout_sec)


@_decorator_source.tool(
    name="jenkins_get_job_info",
    description=(
        "Read-only: fetch Jenkins job or build metadata with an HTTP GET; never "
        "issues a Jenkins mutation. The controller is jenkins_url, or JENKINS_URL "
        "when it is omitted; there is no built-in default."
    ),
    annotations={
        "title": "Jenkins Job Info",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
@incident_tool("jenkins_get_job_info")
def jenkins_get_job_info(
    jenkins_url: str | None = None,
    job_name: str | None = None,
    build_id: str | int | None = None,
    timeout_sec: int = 10,
) -> dict[str, Any]:
    """Fetch read-only metadata about a Jenkins job or build from the controller."""
    return jenkins_get_job_info_impl(jenkins_url, job_name, build_id, timeout_sec)


# Every tool a client can call, already wrapped by incident_tool. The
# fallback loop below dispatches through this table, never to an *_impl
# function, so it enforces the same incident gate and debug log as FastMCP.
_TOOLS = {
    "run_dns_probe": run_dns_probe,
    "check_azure_workload_identity": check_azure_workload_identity,
    "capture_network_trace_summary": capture_network_trace_summary,
    "generate_incident_bundle": generate_incident_bundle,
    "record_diagnosis": record_diagnosis,
    "k8s_list_pods": k8s_list_pods,
    "k8s_get_events": k8s_get_events,
    "k8s_describe_pod": k8s_describe_pod,
    "k8s_get_pod_logs": k8s_get_pod_logs,
    "inspect_worker_registry_trust": inspect_worker_registry_trust,
    "check_tls_handshake": check_tls_handshake,
    "probe_registry_v2": probe_registry_v2,
    "jenkins_get_job_info": jenkins_get_job_info,
}


def main():
    # Starts with or without an incident, so registries can list the tools;
    # without one, every tool call is refused (see incident_tool).
    incident = session_incident_id()
    audit(
        "server_start",
        incident_ready=incident is not None,
        note=None if incident else NO_INCIDENT_MESSAGE,
    )
    if mcp:
        mcp.run(show_banner=False)
        return
    # Fallback JSON-RPC stdio loop if fastmcp is not installed
    print(
        json.dumps({"status": "ready", "server": "production-debug-mcp-standalone"}),
        flush=True,
    )
    for line in sys.stdin:
        try:
            req = json.loads(line)
            method = req.get("method")
            params = req.get("params") or {}
            req_id = req.get("id")
            tool = _TOOLS.get(method)
            if tool is None:
                res = {"error": f"Unknown method {method}"}
            elif not isinstance(params, dict):
                raise TypeError("params must be an object")
            else:
                res = tool(**params)
            print(
                json.dumps({"jsonrpc": "2.0", "id": req_id, "result": res}),
                flush=True,
            )
        except (json.JSONDecodeError, KeyError, TypeError, ValueError) as e:
            print(json.dumps({"jsonrpc": "2.0", "error": str(e)}), flush=True)


if __name__ == "__main__":
    main()
