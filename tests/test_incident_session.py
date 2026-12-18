"""Incident sessions (ADR 010): the manifests, scripts/incident-session.sh and
scripts/node-shell.sh.

The scripts run against a fake kubectl that records every call and every
manifest it is given, so these tests check what would be created, by whom,
and that a failure leaves nothing behind.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
SESSION = ROOT / "scripts" / "incident-session.sh"
NODE_SHELL = ROOT / "scripts" / "node-shell.sh"
BUNDLER = ROOT / "scripts" / "incident_bundle.sh"
MANIFESTS = [
    ROOT / "k8s" / "incident-session.yaml",
    ROOT / "gitops/base/incident-session.yaml",
]
LAB_CONTEXT = "kubernetes-admin@kubernetes"
DIGEST_IMAGE = "busybox:1.36.1@sha256:73aaf090f3d85aa34ee199857f03fa3a95c8ede2ffd4cc2cdb5b94e566b11662"

FAKE_KUBECTL = r"""#!/usr/bin/env bash
# Records each call; answers from FAKE_* variables.
printf '%s\n' "$*" >>"$CALLS"
args="$*"
case "$args" in
  "config current-context") echo "$FAKE_CONTEXT"; exit 0 ;;
  auth\ whoami*) [ -z "${FAKE_WHOAMI_FAIL:-}" ] || exit 1; echo "$FAKE_USER"; exit 0 ;;
  "create -f -"*)
    n=$(ls "$STATE"/created.*.yaml 2>/dev/null | wc -l)
    cat >"$STATE/created.$n.yaml"
    [ -z "${FAKE_CREATE_STDERR:-}" ] || printf '%b' "$FAKE_CREATE_STDERR" >&2
    exit "${FAKE_CREATE_STATUS:-0}" ;;
  wait*) [ -z "${FAKE_WAIT_FAIL:-}" ] || exit 1; exit 0 ;;
  get\ node\ *) [ -z "${FAKE_NO_NODE:-}" ] || exit 1; exit 0 ;;
  get\ pod/prod-debug-*|get\ pod\ prod-debug-*)
    [ -n "${FAKE_OPEN:-}" ] || exit 1
    case "$args" in
      *creationTimestamp*) echo "2026-12-04T10:00:00Z" ;;
      *requested-by*) echo "kubernetes-admin" ;;
      *go-template*) echo "$FAKE_OPEN" ;;
    esac
    exit 0 ;;
  get\ clusterrolebinding\ prod-debug-operator*)
    [ -n "${FAKE_OPEN:-}" ] || exit 1; echo "$FAKE_OPEN"; exit 0 ;;
  get\ clusterrolebinding\ prod-debug-breakglass*)
    [ -n "${FAKE_BREAKGLASS:-}" ] || exit 1; echo "$FAKE_BREAKGLASS"; exit 0 ;;
  get\ namespace\ *|get\ serviceaccount\ *) [ -z "${FAKE_NO_OPERATOR_NS:-}" ] || exit 1; exit 0 ;;
  get\ rolebindings\ --all-namespaces*) printf '%b' "${FAKE_RB_ROWS:-}"; exit 0 ;;
  exec\ *incident_bundle.sh*)
    echo "archive_path=/tmp/incident-bundle/out/${FAKE_ARCHIVE_NAME}"
    echo "verification_report=/tmp/incident-bundle/out/${FAKE_ARCHIVE_NAME%.tar.gz}.verification.json"
    exit 0 ;;
  exec\ *\ test\ -f\ *) exit 0 ;;
  exec\ *collect-audit-log*) exit "${FAKE_AUDIT_STATUS:-0}" ;;
  exec\ *evidence_completeness*)
    [ -n "${FAKE_COMPLETENESS:-}" ] || exit 1
    printf '%s\n' "$FAKE_COMPLETENESS"; exit 0 ;;
  exec\ *cat\ /tmp/incident-bundle/out/*.tar.gz) cat "$FAKE_ARCHIVE"; exit 0 ;;
  exec\ *cat\ /tmp/incident-bundle/out/*.json) echo '{}'; exit 0 ;;
  exec\ *cat\ /tmp/incident-bundle/mcp/*) echo '{"event":"tool_call"}'; exit 0 ;;
  exec\ -i\ *)
    n=$(ls "$STATE"/stdin.* 2>/dev/null | wc -l)
    cat >"$STATE/stdin.$n"; exit "${FAKE_EXEC_STATUS:-0}" ;;
  exec\ *) exit "${FAKE_EXEC_STATUS:-0}" ;;
  logs\ *) echo '{"event":"tool_call"}'; exit 0 ;;
  *) exit 0 ;;
esac
"""

FAKE_GRANT = """#!/usr/bin/env bash
printf 'GRANT %s\\n' "$*" >>"$CALLS"
exit "${FAKE_GRANT_STATUS:-0}"
"""


@pytest.fixture
def fake(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "kubectl").write_text(FAKE_KUBECTL)
    (bin_dir / "kubectl").chmod(0o755)
    grant = tmp_path / "grant.sh"
    grant.write_text(FAKE_GRANT)
    grant.chmod(0o755)
    state, calls = tmp_path / "state", tmp_path / "calls"
    state.mkdir()
    calls.touch()
    allow = tmp_path / "access"
    allow.mkdir()
    (allow / "lab.namespaces").write_text(
        f"context={LAB_CONTEXT}\n*\nbreakglass=enabled\n"
    )
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "STATE": str(state),
        "CALLS": str(calls),
        "FAKE_CONTEXT": LAB_CONTEXT,
        "FAKE_USER": "kubernetes-admin",
        "PROD_DEBUG_ALLOWLIST_DIR": str(allow),
        "PROD_DEBUG_GRANT_SCRIPT": str(grant),
        "HOME": str(tmp_path),
    }

    def run(*args: str, script: Path = SESSION, stdin: str = "", **extra: str):
        return subprocess.run(
            ["bash", str(script), *args],
            capture_output=True,
            text=True,
            input=stdin,
            env={**env, **extra},
            cwd=tmp_path,
        )

    run.calls = lambda: calls.read_text().splitlines()
    run.created = lambda: [
        yaml.safe_load(p.read_text())
        for p in sorted(
            state.glob("created.*.yaml"), key=lambda p: int(p.name.split(".")[1])
        )
    ]
    run.stdin_files = lambda: sorted(state.glob("stdin.*"))
    run.tmp = tmp_path
    return run


def _by_kind(docs: list[dict]) -> dict[str, dict]:
    return {f"{d['kind']}/{d['metadata']['name']}": d for d in docs}


START = ["--env", "lab", "start", "--incident", "SIM-20261204-01"]


# ---------------------------------------------------------------------------
# start: refusals create nothing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("args", "extra", "message"),
    [
        (["--env", "lab", "start"], {}, "no incident"),
        (["--env", "lab", "start", "--incident", "-x"], {}, "not a valid incident"),
        (["--env", "lab", "start", "--incident", "a b"], {}, "not a valid incident"),
        (["--env", "lab", "start", "--incident", "x;rm"], {}, "not a valid incident"),
        (["--env", "lab", "start", "--incident", "a" * 64], {}, "not a valid incident"),
        (["start", "--incident", "SIM-1"], {}, "no environment"),
        (START, {"FAKE_CONTEXT": "prod"}, "current context"),
        (
            START,
            {"FAKE_USER": "system:serviceaccount:debug-operator:prod-debug-operator"},
            "own admin credentials",
        ),
        (START, {"FAKE_USER": "system:node:w1"}, "own admin credentials"),
        (START, {"FAKE_WHOAMI_FAIL": "1"}, "cannot tell who you are"),
        ([*START, "--ttl", "5h"], {}, "outside 5m..4h"),
        ([*START, "--ttl", "1m"], {}, "outside 5m..4h"),
        ([*START, "--ttl", "2d"], {}, "invalid --ttl"),
        (START, {"FAKE_OPEN": "SIM-OLD"}, "already open for incident SIM-OLD"),
        (START, {"FAKE_NO_OPERATOR_NS": "1"}, "not set up"),
        ([*START, "--breakglass"], {}, "needs --approved-by"),
        ([*START, "--approved-by", "x"], {}, "only for --breakglass"),
        ([*START, "--logs"], {}, "--logs needs --grant"),
        ([*START, "--grant", "Bad_NS"], {}, "not a valid namespace"),
        ([*START, "--image", "evil image"], {}, "invalid --image"),
    ],
)
def test_start_refusals_create_nothing(fake, args, extra, message):
    result = fake(*args, **extra)
    assert result.returncode == 2, result.stdout + result.stderr
    assert message in result.stderr
    assert fake.created() == []
    assert not any(c.startswith("GRANT") for c in fake.calls())


def test_trusted_ca_must_be_a_certificate_without_a_key(fake):
    key = fake.tmp / "key.pem"
    key.write_text("-----BEGIN CERTIFICATE-----\n-----BEGIN PRIVATE KEY-----\n")
    result = fake(*START, "--trusted-ca", str(key))
    assert result.returncode == 2
    assert "private key" in result.stderr
    other = fake.tmp / "other.txt"
    other.write_text("hello\n")
    assert "PEM certificate" in fake(*START, "--trusted-ca", str(other)).stderr


def test_jenkins_credentials_must_be_curl_config(fake):
    creds = fake.tmp / "creds"
    creds.write_text("admin:secret\n")
    result = fake(*START, "--jenkins-credentials", str(creds))
    assert result.returncode == 2
    assert "curl-config" in result.stderr


# ---------------------------------------------------------------------------
# start: what a session is made of
# ---------------------------------------------------------------------------


@pytest.fixture
def started(fake):
    ca = fake.tmp / "ca.crt"
    ca.write_text("-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n")
    creds = fake.tmp / "jenkins"
    creds.write_text('user = "reader:token"\n')
    result = fake(
        *START,
        "--ttl", "2h",
        "--grant", "kif-jenkins-throwaway,app-team-a",
        "--logs",
        "--trusted-ca", str(ca),
        "--jenkins-credentials", str(creds),
    )  # fmt: skip
    assert result.returncode == 0, result.stdout + result.stderr
    fake.result = result
    return fake


def test_start_creates_binding_and_two_pods(started):
    objects = _by_kind(started.created())
    assert set(objects) == {
        "ClusterRoleBinding/prod-debug-operator",
        "Pod/prod-debug-mcp",
        "Pod/prod-debug-operator",
    }


def test_operator_binding_is_cluster_admin_for_the_incident_only(started):
    crb = _by_kind(started.created())["ClusterRoleBinding/prod-debug-operator"]
    assert crb["roleRef"] == {
        "apiGroup": "rbac.authorization.k8s.io",
        "kind": "ClusterRole",
        "name": "cluster-admin",
    }
    assert crb["subjects"] == [
        {
            "kind": "ServiceAccount",
            "name": "prod-debug-operator",
            "namespace": "debug-operator",
        }
    ]
    annotations = crb["metadata"]["annotations"]
    assert annotations["production-debug/ticket"] == "SIM-20261204-01"
    assert annotations["production-debug/requested-by"] == "kubernetes-admin"
    assert annotations["production-debug/expires-at"].endswith("Z")


_MAIN = {"prod-debug-mcp": "mcp", "prod-debug-operator": "console"}


def _container(pod: dict, name: str | None = None) -> dict:
    name = name or _MAIN[pod["metadata"]["name"]]
    (container,) = [c for c in pod["spec"]["containers"] if c["name"] == name]
    return container


def _env(pod: dict, container: str | None = None) -> dict[str, str]:
    return {
        e["name"]: e.get("value", e.get("valueFrom"))
        for e in _container(pod, container)["env"]
    }


@pytest.mark.parametrize("name", ["Pod/prod-debug-mcp", "Pod/prod-debug-operator"])
def test_both_pods_are_restricted_and_end_with_the_session(started, name):
    pod = _by_kind(started.created())[name]
    spec = pod["spec"]
    assert spec["activeDeadlineSeconds"] == 7200
    assert spec["terminationGracePeriodSeconds"] == 5
    assert spec["securityContext"]["runAsNonRoot"] is True
    assert spec["securityContext"]["seccompProfile"] == {"type": "RuntimeDefault"}
    for key in ("hostPID", "hostIPC", "hostNetwork", "nodeName"):
        assert key not in spec
    assert all("hostPath" not in v for v in spec["volumes"])
    for container in spec["containers"]:
        sc = container["securityContext"]
        assert sc["allowPrivilegeEscalation"] is False
        assert sc["readOnlyRootFilesystem"] is True
        assert sc["capabilities"]["drop"] == ["ALL"]
    assert pod["metadata"]["labels"]["production-debug/incident"] == "SIM-20261204-01"
    assert _env(pod)["PRODUCTION_DEBUG_INCIDENT_ID"] == "SIM-20261204-01"


def test_mcp_pod_runs_as_the_read_only_identity_and_serves_its_log(started):
    pod = _by_kind(started.created())["Pod/prod-debug-mcp"]
    assert pod["metadata"]["namespace"] == "debug-system"
    assert pod["spec"]["serviceAccountName"] == "prod-debug-sa"
    # Labelled so the base egress policy applies, plus the lab MCP policy.
    assert pod["metadata"]["labels"]["app.kubernetes.io/name"] == "production-debug"
    assert pod["metadata"]["labels"]["app.kubernetes.io/component"] == "mcp"
    command = _container(pod)["command"][-1]
    assert "exec tail -n +1 -F /tmp/incident-bundle/mcp/debug.log" in command
    env = _env(pod)
    assert env["PRODUCTION_DEBUG_MCP_LOG"] == "/tmp/incident-bundle/mcp/debug.log"
    volumes = {v["name"]: v for v in pod["spec"]["volumes"]}
    assert volumes["jenkins-creds"]["secret"]["optional"] is True
    assert volumes["jenkins-creds"]["secret"]["defaultMode"] == 0o440


def test_mcp_pod_serves_metrics_from_its_log_without_a_token(started):
    pod = _by_kind(started.created())["Pod/prod-debug-mcp"]
    assert [c["name"] for c in pod["spec"]["containers"]] == ["mcp", "metrics"]
    # kubectl exec and logs without -c land on the server, not the exporter.
    annotations = pod["metadata"]["annotations"]
    assert annotations["kubectl.kubernetes.io/default-container"] == "mcp"
    metrics = _container(pod, "metrics")
    assert metrics["command"] == [
        "/opt/mcp-venv/bin/python",
        "-m",
        "production_debug.metrics",
    ]
    assert metrics["ports"] == [
        {"name": "metrics", "containerPort": 9464, "protocol": "TCP"}
    ]
    env = _env(pod, "metrics")
    assert env["PRODUCTION_DEBUG_MCP_LOG"] == "/tmp/incident-bundle/mcp/debug.log"
    assert env["INCIDENT_SESSION_EXPIRES"] == {
        "fieldRef": {"fieldPath": "metadata.annotations['production-debug/expires-at']"}
    }
    mounts = {m["mountPath"]: m for m in metrics["volumeMounts"]}
    assert mounts["/tmp"]["readOnly"] is True
    # An empty directory over the token path: the exporter gets no token.
    token = mounts["/var/run/secrets/kubernetes.io/serviceaccount"]
    volumes = {v["name"]: v for v in pod["spec"]["volumes"]}
    assert "emptyDir" in volumes[token["name"]]
    assert not any(m["mountPath"].startswith("/etc/jenkins") for m in mounts.values())


def test_operator_pod_records_history_and_follows_the_mcp_log(started):
    pod = _by_kind(started.created())["Pod/prod-debug-operator"]
    assert pod["metadata"]["namespace"] == "debug-operator"
    assert pod["spec"]["serviceAccountName"] == "prod-debug-operator"
    assert pod["spec"]["automountServiceAccountToken"] is True
    env = _env(pod)
    assert env["HISTFILE"] == "/tmp/incident-bundle/operator/bash_history"
    assert env["PROMPT_COMMAND"] == "history -a"
    assert env["HISTTIMEFORMAT"]
    assert env["INCIDENT_LOG_DIR"] == "/tmp/incident-bundle/operator"
    assert env["MCP_LOG_POD"] == "prod-debug-mcp"
    assert "@sha256:" in env["NODE_SHELL_IMAGE"]
    # collect-audit-log reads the API server audit log from this moment.
    assert re.fullmatch(
        r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", env["INCIDENT_SESSION_STARTED"]
    )


def test_start_grants_the_ai_for_the_incident_with_the_same_ttl(started):
    grants = [c for c in started.calls() if c.startswith("GRANT")]
    assert grants == [
        "GRANT --env lab grant kif-jenkins-throwaway app-team-a --ttl 2h --ticket SIM-20261204-01 --logs"
    ]


def test_start_stores_jenkins_credentials_and_ca_labelled_with_the_incident(started):
    calls = started.calls()
    assert any(
        c.startswith("create secret generic prod-debug-jenkins -n debug-system")
        for c in calls
    )
    for ns in ("debug-system", "debug-operator"):
        assert any(
            c.startswith(f"create configmap prod-debug-trusted-ca -n {ns}")
            for c in calls
        )
    assert sum("production-debug/incident=SIM-20261204-01" in c for c in calls) == 3


def test_breakglass_is_capped_at_one_hour_and_needs_an_approver(fake):
    result = fake(*START, "--ttl", "3h", "--breakglass", "--approved-by", "lead")
    assert result.returncode == 0, result.stderr
    assert (
        "GRANT --env lab breakglass --ticket SIM-20261204-01 --approved-by lead --ttl 1h"
        in (fake.calls())
    )


def test_failed_start_removes_what_it_created(fake):
    result = fake(*START, "--grant", "app-team-a", FAKE_WAIT_FAIL="1")
    assert result.returncode != 0
    calls = fake.calls()
    assert "delete clusterrolebinding prod-debug-operator --ignore-not-found" in calls
    assert any(c.startswith("delete pod prod-debug-mcp") for c in calls)
    assert any(c.startswith("delete pod prod-debug-operator") for c in calls)


def test_failed_grant_stops_start_before_any_pod(fake):
    result = fake(*START, "--grant", "app-team-a", FAKE_GRANT_STATUS="1")
    assert result.returncode != 0
    assert fake.created() == []


# ---------------------------------------------------------------------------
# mcp-config, abort, close
# ---------------------------------------------------------------------------


def test_mcp_config_runs_the_server_in_the_mcp_pod(fake):
    result = fake("mcp-config")
    assert result.returncode == 0, result.stderr
    server = json.loads(result.stdout)["mcpServers"]["production-debug"]
    assert server["command"] == "kubectl"
    assert server["args"][:2] == ["--context", LAB_CONTEXT]
    assert server["args"][2:9] == [
        "exec", "-i", "-n", "debug-system", "prod-debug-mcp", "-c", "mcp",
    ]  # fmt: skip
    assert server["args"][-2:] == ["/usr/local/bin/entrypoint.sh", "mcp"]
    assert "-t" not in server["args"]


def test_mcp_config_names_the_kubeconfig_when_one_is_set(fake):
    result = fake("mcp-config", KUBECONFIG="/home/me/.kube/lab.conf")
    assert result.returncode == 0, result.stderr
    args = json.loads(result.stdout)["mcpServers"]["production-debug"]["args"]
    assert args[:4] == [
        "--kubeconfig",
        "/home/me/.kube/lab.conf",
        "--context",
        LAB_CONTEXT,
    ]


@pytest.mark.parametrize("value", ["/a:/b", '/tmp/x"y', "/tmp/x y"])
def test_mcp_config_refuses_kubeconfig_it_cannot_write_safely(fake, value):
    assert fake("mcp-config", KUBECONFIG=value).returncode == 2


def test_abort_needs_the_matching_incident(fake):
    result = fake("abort", "--incident", "SIM-OTHER", FAKE_OPEN="SIM-1")
    assert result.returncode == 2
    assert "not SIM-OTHER" in result.stderr
    assert not any(c.startswith("delete") for c in fake.calls())


def test_abort_ends_everything_for_the_incident(fake):
    result = fake(
        "abort",
        "--incident",
        "SIM-1",
        FAKE_OPEN="SIM-1",
        FAKE_BREAKGLASS="SIM-1",
        FAKE_RB_ROWS="app-a\\tSIM-1\\napp-b\\tSIM-2\\napp-c\\t<no value>\\napp-d\\tSIM-1\\n",
    )
    assert result.returncode == 0, result.stderr
    calls = fake.calls()
    assert "GRANT revoke app-a app-d" in calls
    assert "GRANT breakglass-revoke" in calls
    assert "delete clusterrolebinding prod-debug-operator --ignore-not-found" in calls
    assert (
        "delete pods -n debug-operator -l production-debug/incident=SIM-1 --ignore-not-found --wait=false"
        in calls
    )


def test_abort_leaves_another_incidents_breakglass(fake):
    fake("abort", "--incident", "SIM-1", FAKE_OPEN="SIM-1", FAKE_BREAKGLASS="SIM-2")
    assert "GRANT breakglass-revoke" not in fake.calls()


@pytest.mark.parametrize(
    ("args", "extra", "message"),
    [
        (["close"], {"FAKE_OPEN": "SIM-1"}, "needs --out"),
        (
            ["close", "--out", "b"],
            {
                "FAKE_OPEN": "SIM-1",
                "FAKE_USER": "system:serviceaccount:debug-operator:prod-debug-operator",
            },
            "own admin credentials",
        ),
        (["close", "--out", "b"], {}, "no incident session is open"),
    ],
)
def test_close_refusals(fake, args, extra, message):
    result = fake(*args, **extra)
    assert result.returncode == 2
    assert message in result.stderr
    assert not any(c.startswith("delete") for c in fake.calls())


@pytest.fixture
def archive(tmp_path):
    """A real bundle, as incident_bundle.sh builds it in the operator pod."""
    evidence = tmp_path / "operator"
    evidence.mkdir()
    (evidence / "bash_history").write_text("#1764842400\nnode-shell tf-ha-worker1\n")
    out = tmp_path / "bundles"
    result = subprocess.run(
        ["bash", str(BUNDLER), str(out), str(evidence), "--name", "SIM-1"],
        capture_output=True,
        text=True,
        cwd=tmp_path,
    )
    assert result.returncode == 0, result.stderr
    (path,) = out.glob("*.tar.gz")
    return path


def test_close_collects_verifies_then_ends_the_session(fake, archive):
    out = fake.tmp / "evidence"
    result = fake(
        "close",
        "--out",
        str(out),
        FAKE_OPEN="SIM-1",
        FAKE_ARCHIVE=str(archive),
        FAKE_ARCHIVE_NAME=archive.name,
        PROD_DEBUG_PYTHON=os.environ.get("PYTHON", "python3"),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert (out / archive.name).read_bytes() == archive.read_bytes()
    report = json.loads(
        (out / archive.name.replace(".tar.gz", ".local-verification.json")).read_text()
    )
    assert report["status"] != "rejected"
    calls = fake.calls()
    # The MCP side was copied into the operator's evidence before bundling.
    bundle_call = next(i for i, c in enumerate(calls) if "incident_bundle.sh" in c)
    copies = [
        i for i, c in enumerate(calls) if c.startswith("exec -i -n debug-operator")
    ]
    assert copies and max(copies) < bundle_call
    # The API server audit log was collected into the evidence, before
    # session.json and the bundle.
    audit_call = next(i for i, c in enumerate(calls) if "collect-audit-log" in c)
    assert calls[audit_call].endswith(
        "-c console -- collect-audit-log /tmp/incident-bundle/operator/audit"
    )
    assert audit_call < bundle_call
    session = json.loads(fake.stdin_files()[-1].read_text())
    assert session["incident_id"] == "SIM-1"
    assert session["closed_by"] == "kubernetes-admin"
    assert "audit" not in session["notes"]
    # Teardown only after the bundle was verified here.
    first_delete = next(i for i, c in enumerate(calls) if c.startswith("delete"))
    assert first_delete > bundle_call


def test_close_records_detection_and_recovery_times(fake, archive):
    result = fake(
        "close",
        "--out",
        str(fake.tmp / "evidence"),
        "--detected-at",
        "2026-12-05T04:00:00Z",
        "--recovered-at",
        "now",
        FAKE_OPEN="SIM-1",
        FAKE_ARCHIVE=str(archive),
        FAKE_ARCHIVE_NAME=archive.name,
        PROD_DEBUG_PYTHON=os.environ.get("PYTHON", "python3"),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    session = json.loads(fake.stdin_files()[-1].read_text())
    assert session["detected_at"] == "2026-12-05T04:00:00Z"
    assert re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", session["recovered_at"]
    )


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--detected-at", "2026-12-05"], "not a UTC time"),
        (["--detected-at", "2026-02-30T00:00:00Z"], "not a real time"),
        (["--recovered-at", "2099-01-01T00:00:00Z"], "in the future"),
        (
            [
                "--detected-at",
                "2026-12-05T04:00:00Z",
                "--recovered-at",
                "2026-12-05T03:00:00Z",
            ],
            "before --detected-at",
        ),
    ],
)
def test_close_refuses_bad_incident_times_before_touching_anything(fake, args, message):
    result = fake("close", "--out", "b", *args, FAKE_OPEN="SIM-1")
    assert result.returncode == 2
    assert message in result.stderr
    assert fake.calls() == []


def test_incident_times_are_only_for_close(fake):
    result = fake("status", "--recovered-at", "now")
    assert result.returncode == 2
    assert "are for close" in result.stderr


def _close_with(fake, archive, **env):
    result = fake(
        "close",
        "--out",
        str(fake.tmp / "evidence"),
        FAKE_OPEN="SIM-1",
        FAKE_ARCHIVE=str(archive),
        FAKE_ARCHIVE_NAME=archive.name,
        PROD_DEBUG_PYTHON=os.environ.get("PYTHON", "python3"),
        **env,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result, json.loads(fake.stdin_files()[-1].read_text())


def test_close_records_complete_evidence(fake, archive):
    check = {"status": "complete", "problems": [], "node_shell_logs": 3}
    result, session = _close_with(fake, archive, FAKE_COMPLETENESS=json.dumps(check))
    assert session["evidence_completeness"] == check
    assert "incomplete" not in session["notes"]
    assert "warning" not in result.stderr
    calls = fake.calls()
    check_call = next(i for i, c in enumerate(calls) if "evidence_completeness" in c)
    audit_call = next(i for i, c in enumerate(calls) if "collect-audit-log" in c)
    bundle_call = next(i for i, c in enumerate(calls) if "incident_bundle.sh" in c)
    assert audit_call < check_call < bundle_call


def test_close_warns_and_records_incomplete_evidence_but_still_closes(fake, archive):
    check = {"status": "incomplete", "problems": ['no audit lines read from "cp1"']}
    result, session = _close_with(fake, archive, FAKE_COMPLETENESS=json.dumps(check))
    assert session["evidence_completeness"]["status"] == "incomplete"
    assert "Evidence incomplete: no audit lines read from cp1." in session["notes"]
    assert "warning: Evidence incomplete" in result.stderr
    assert any(c.startswith("delete") for c in fake.calls())


@pytest.mark.parametrize(
    ("output", "note"),
    [("", "could not be cross-checked"), ("not json", "unreadable result")],
)
def test_close_notes_when_evidence_cannot_be_checked(fake, archive, output, note):
    env = {"FAKE_COMPLETENESS": output} if output else {}
    _, session = _close_with(fake, archive, **env)
    assert session["evidence_completeness"] is None
    assert note in session["notes"]


def test_close_notes_an_unreadable_audit_log_and_still_closes(fake, archive):
    result = fake(
        "close",
        "--out",
        str(fake.tmp / "evidence"),
        FAKE_OPEN="SIM-1",
        FAKE_ARCHIVE=str(archive),
        FAKE_ARCHIVE_NAME=archive.name,
        FAKE_AUDIT_STATUS="1",
        PROD_DEBUG_PYTHON=os.environ.get("PYTHON", "python3"),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    session = json.loads(fake.stdin_files()[-1].read_text())
    assert "audit log could not be read" in session["notes"]


def test_close_keeps_the_session_when_the_bundle_does_not_verify(fake, tmp_path):
    bad = tmp_path / "SIM-1-bad.tar.gz"
    bad.write_bytes(b"not a tarball")
    result = fake(
        "close",
        "--out",
        str(fake.tmp / "evidence"),
        FAKE_OPEN="SIM-1",
        FAKE_ARCHIVE=str(bad),
        FAKE_ARCHIVE_NAME=bad.name,
    )
    assert result.returncode == 1
    assert "still open" in result.stderr
    assert not any(c.startswith("delete") for c in fake.calls())


def test_close_refuses_unexpected_archive_paths(fake, archive):
    result = fake(
        "close",
        "--out",
        str(fake.tmp / "evidence"),
        FAKE_OPEN="SIM-1",
        FAKE_ARCHIVE=str(archive),
        FAKE_ARCHIVE_NAME="../../etc/passwd.tar.gz",
    )
    assert result.returncode == 1
    assert not any(c.startswith("delete") for c in fake.calls())


# ---------------------------------------------------------------------------
# node-shell
# ---------------------------------------------------------------------------

NODE_ENV = {
    "PRODUCTION_DEBUG_INCIDENT_ID": "SIM-1",
    "NODE_SHELL_IMAGE": DIGEST_IMAGE,
}


@pytest.mark.parametrize(
    ("args", "extra", "message"),
    [
        (["tf-ha-worker1"], {"PRODUCTION_DEBUG_INCIDENT_ID": ""}, "no incident"),
        (["tf-ha-worker1"], {"NODE_SHELL_IMAGE": "busybox:latest"}, "pinned by digest"),
        (["Bad_Node"], {}, "not a valid node name"),
        (["tf-ha-worker1"], {"FAKE_NO_NODE": "1"}, "not found"),
        (
            ["tf-ha-worker1"],
            {"NODE_SHELL_NAMESPACE": "x;y"},
            "invalid NODE_SHELL_NAMESPACE",
        ),
    ],
)
def test_node_shell_refusals(fake, args, extra, message):
    result = fake(*args, script=NODE_SHELL, **{**NODE_ENV, **extra})
    assert result.returncode == 2
    assert message in result.stderr
    assert fake.created() == []


def test_node_shell_usage(fake):
    assert fake(script=NODE_SHELL, **NODE_ENV).returncode == 2
    assert fake("w1", "--", script=NODE_SHELL, **NODE_ENV).returncode == 2
    assert fake("w1", "ls", script=NODE_SHELL, **NODE_ENV).returncode == 2


def test_node_shell_command_runs_in_a_pinned_pod_that_is_deleted(fake):
    log_dir = fake.tmp / "operator"
    result = fake(
        "tf-ha-worker1", "--", "systemctl", "restart", "containerd",
        script=NODE_SHELL,
        stdin="",
        INCIDENT_LOG_DIR=str(log_dir),
        **NODE_ENV,
    )  # fmt: skip
    assert result.returncode == 0, result.stderr
    (pod,) = fake.created()
    spec = pod["spec"]
    assert pod["metadata"]["namespace"] == "debug-operator"
    assert pod["metadata"]["name"].startswith("node-shell-tf-ha-worker1-")
    assert len(pod["metadata"]["name"]) <= 63
    assert pod["metadata"]["labels"]["app.kubernetes.io/component"] == "node-shell"
    assert pod["metadata"]["labels"]["production-debug/incident"] == "SIM-1"
    assert spec["nodeName"] == "tf-ha-worker1"
    assert spec["serviceAccountName"] == "prod-debug-node-shell"
    assert spec["automountServiceAccountToken"] is False
    assert spec["activeDeadlineSeconds"] == 3600
    assert spec["containers"][0]["image"] == DIGEST_IMAGE
    assert spec["containers"][0]["securityContext"] == {"privileged": True}
    assert spec["volumes"] == [
        {"name": "host", "hostPath": {"path": "/", "type": "Directory"}}
    ]
    calls = fake.calls()
    exec_call = next(c for c in calls if c.startswith("exec -i"))
    assert exec_call.endswith(
        "-c shell -- chroot /host /usr/bin/env HISTFILE=/dev/null systemctl restart containerd"
    )
    assert calls[-1].startswith(
        f"delete pod {pod['metadata']['name']} -n debug-operator"
    )
    (log,) = log_dir.glob("node-shell-tf-ha-worker1-*.log")
    text = log.read_text()
    assert "incident=SIM-1 node=tf-ha-worker1" in text
    assert "# command: systemctl restart containerd" in text
    assert "status=0" in text


def test_node_shell_can_leave_a_commands_output_out_of_its_log(fake):
    log_dir = fake.tmp / "operator"
    result = fake(
        "cp1", "--", "cat", "/var/log/kubernetes/audit/audit.log",
        script=NODE_SHELL,
        INCIDENT_LOG_DIR=str(log_dir),
        NODE_SHELL_RECORD_OUTPUT="no",
        **NODE_ENV,
    )  # fmt: skip
    assert result.returncode == 0, result.stderr
    (log,) = log_dir.glob("node-shell-cp1-*.log")
    text = log.read_text()
    # The command and its status are still recorded.
    assert "# command: cat /var/log/kubernetes/audit/audit.log" in text
    assert "# output not recorded (NODE_SHELL_RECORD_OUTPUT=no)" in text
    assert "status=0" in text


def test_node_shell_records_its_purpose_under_the_header(fake):
    log_dir = fake.tmp / "operator"
    result = fake(
        "cp1", "--", "true",
        script=NODE_SHELL,
        INCIDENT_LOG_DIR=str(log_dir),
        NODE_SHELL_PURPOSE="collect-audit-log",
        **NODE_ENV,
    )  # fmt: skip
    assert result.returncode == 0, result.stderr
    (log,) = log_dir.glob("node-shell-cp1-*.log")
    lines = log.read_text().splitlines()
    assert lines[0].startswith("# incident=SIM-1 node=cp1 pod=node-shell-cp1-")
    assert lines[1] == "# purpose: collect-audit-log"


def test_node_shell_refuses_a_malformed_purpose(fake):
    result = fake(
        "cp1", "--", "true", script=NODE_SHELL, NODE_SHELL_PURPOSE="x; rm -rf /", **NODE_ENV
    )  # fmt: skip
    assert result.returncode == 2
    assert "invalid NODE_SHELL_PURPOSE" in result.stderr
    assert fake.created() == []


def test_node_shell_hides_only_the_expected_pod_security_warning(fake):
    result = fake(
        "w1", "--", "true",
        script=NODE_SHELL,
        FAKE_CREATE_STDERR=(
            'Warning: would violate PodSecurity "restricted:latest": host namespaces\\n'
            "Warning: something else\\n"
        ),
        **NODE_ENV,
    )  # fmt: skip
    assert result.returncode == 0, result.stderr
    assert "PodSecurity" not in result.stderr
    assert "Warning: something else" in result.stderr


def test_node_shell_reports_a_refused_pod(fake):
    result = fake(
        "w1", "--", "true",
        script=NODE_SHELL,
        FAKE_CREATE_STATUS="1",
        FAKE_CREATE_STDERR="Error from server (Forbidden): denied by production-debug-operator-pods\\n",
        **NODE_ENV,
    )  # fmt: skip
    assert result.returncode == 1
    assert "production-debug-operator-pods" in result.stderr
    assert not any(c.startswith("exec") for c in fake.calls())


def test_node_shell_deletes_the_pod_when_it_never_becomes_ready(fake):
    result = fake("w1", "--", "true", script=NODE_SHELL, FAKE_WAIT_FAIL="1", **NODE_ENV)
    assert result.returncode != 0
    assert fake.calls()[-1].startswith("delete pod node-shell-w1-")


def test_node_shell_returns_the_commands_status(fake):
    result = fake(
        "w1", "--", "false", script=NODE_SHELL, FAKE_EXEC_STATUS="3", **NODE_ENV
    )
    assert result.returncode == 3
    assert fake.calls()[-1].startswith("delete pod node-shell-w1-")


# ---------------------------------------------------------------------------
# Manifests
# ---------------------------------------------------------------------------


def _docs() -> dict[str, dict]:
    return {
        f"{d['kind']}/{d['metadata']['name']}": d
        for d in yaml.safe_load_all(MANIFESTS[0].read_text())
        if d
    }


def test_manifest_copies_are_identical():
    assert MANIFESTS[0].read_text() == MANIFESTS[1].read_text()


@pytest.mark.parametrize("base", ["k8s", "gitops/base"])
def test_manifest_is_deployed_by_kustomization(base):
    kustomization = yaml.safe_load((ROOT / base / "kustomization.yaml").read_text())
    assert "incident-session.yaml" in kustomization["resources"]


def test_operator_namespace_and_identities():
    docs = _docs()
    labels = docs["Namespace/debug-operator"]["metadata"]["labels"]
    assert labels["pod-security.kubernetes.io/enforce"] == "privileged"
    assert labels["pod-security.kubernetes.io/warn"] == "restricted"
    assert labels["pod-security.kubernetes.io/audit"] == "restricted"
    for name in ("prod-debug-operator", "prod-debug-node-shell"):
        assert docs[f"ServiceAccount/{name}"]["automountServiceAccountToken"] is False
    # Nothing is bound statically: the operator's access exists only per session.
    assert not [k for k in docs if "Binding/" in k and "Policy" not in k]


@pytest.mark.parametrize(
    "name", ["production-debug-operator-access", "production-debug-operator-pods"]
)
def test_policies_fail_closed_deny_and_never_block_deletes(name):
    docs = _docs()
    policy = docs[f"ValidatingAdmissionPolicy/{name}"]["spec"]
    binding = docs[f"ValidatingAdmissionPolicyBinding/{name}"]["spec"]
    assert policy["failurePolicy"] == "Fail"
    assert binding == {"policyName": name, "validationActions": ["Deny"]}
    for rule in policy["matchConstraints"]["resourceRules"]:
        assert "DELETE" not in rule["operations"]
    for validation in policy["validations"]:
        assert validation.get("message") or validation.get("messageExpression")
        assert validation["reason"] == "Forbidden"


def test_access_policy_shape():
    policy = _docs()["ValidatingAdmissionPolicy/production-debug-operator-access"][
        "spec"
    ]
    text = json.dumps(policy)
    assert len(policy["validations"]) == 3
    for needle in (
        "prod-debug-operator",
        "cluster-admin",
        "4h10m",
        "byPerson",
        "prod-debug-node-shell",
    ):
        assert needle in text


def test_pod_policy_covers_debug_operator_and_ephemeral_containers():
    policy = _docs()["ValidatingAdmissionPolicy/production-debug-operator-pods"]["spec"]
    match = policy["matchConstraints"]
    assert match["namespaceSelector"] == {
        "matchLabels": {"kubernetes.io/metadata.name": "debug-operator"}
    }
    (rule,) = match["resourceRules"]
    assert rule["resources"] == ["pods", "pods/ephemeralcontainers"]
    text = json.dumps(policy)
    for needle in (
        "14400",
        "3600",
        "@sha256:",
        "prod-debug-node-shell",
        "automountServiceAccountToken",
    ):
        assert needle in text


def test_ai_identity_never_reaches_the_operator_namespace():
    # prod-debug-sa's roles hold no exec, attach or pod creation anywhere, and
    # no static binding names debug-operator.
    for path in (ROOT / "k8s").glob("*.yaml"):
        for doc in yaml.safe_load_all(path.read_text()):
            if not doc or doc.get("kind") not in ("RoleBinding", "ClusterRoleBinding"):
                continue
            assert doc["metadata"].get("namespace") != "debug-operator", path
    rbac = [d for d in yaml.safe_load_all((ROOT / "k8s/rbac.yaml").read_text()) if d]
    for role in (d for d in rbac if d["kind"] == "ClusterRole"):
        for rule in role["rules"]:
            assert not {"create", "update", "patch", "delete"} & set(rule["verbs"])
            assert not {"pods/exec", "pods/attach"} & set(rule["resources"])


def test_lab_overlay_gives_the_mcp_pod_lab_egress_and_production_does_not():
    lab = yaml.safe_load((ROOT / "gitops/clusters/lab/kustomization.yaml").read_text())
    prod = yaml.safe_load(
        (ROOT / "gitops/clusters/production/kustomization.yaml").read_text()
    )
    assert "mcp-egress.yaml" in lab["resources"]
    assert "mcp-egress.yaml" not in prod["resources"]
    policy = yaml.safe_load((ROOT / "gitops/clusters/lab/mcp-egress.yaml").read_text())
    assert (
        policy["spec"]["podSelector"]["matchLabels"]["app.kubernetes.io/component"]
        == "mcp"
    )


def test_scripts_are_executable_and_in_the_image():
    for script in (SESSION, NODE_SHELL, ROOT / "scripts" / "collect-audit-log.sh"):
        assert os.access(script, os.X_OK), script
    dockerfile = (ROOT / "docker/Dockerfile").read_text()
    assert "/usr/local/bin/node-shell.sh /usr/local/bin/node-shell" in dockerfile
    assert (
        "/usr/local/bin/collect-audit-log.sh /usr/local/bin/collect-audit-log"
        in dockerfile
    )


def test_operator_console_egress_is_open_and_nothing_else_is_selected():
    docs = list(yaml.safe_load_all((ROOT / "k8s/incident-session.yaml").read_text()))
    (policy,) = [d for d in docs if d and d["kind"] == "NetworkPolicy"]
    assert policy["metadata"]["namespace"] == "debug-operator"
    selector = policy["spec"]["podSelector"]["matchLabels"]
    assert selector["app.kubernetes.io/component"] == "operator-console"
    # Egress only: it never opens the console to inbound connections.
    assert policy["spec"]["policyTypes"] == ["Egress"]
    assert policy["spec"]["egress"] == [{}]
