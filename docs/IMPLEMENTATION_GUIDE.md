# Implementation Guide & Architecture Deep-Dive

This document provides detailed instructions and architectural context for the core components implemented in **`production-debug`**.

For live incident operation, read [Operating Model](OPERATING_MODEL.md) first. It defines the firefighting roles, handoff minimum, stop conditions, evidence handling, and blameless review expectations. For the security and operational tradeoffs behind this design, read [Engineering Decisions](ENGINEERING_DECISIONS.md).

---

## 📑 Contents
1. [Overview of What Has Been Built](#1-overview-of-what-has-been-built)
2. [Container Architecture (`docker/`)](#2-container-architecture-docker)
3. [4-Pane Tmux Incident Triage Workspace](#3-4-pane-tmux-incident-triage-workspace)
4. [Kubernetes Ephemeral Manifests & Security Boundary (`k8s/`)](#4-kubernetes-ephemeral-manifests--security-boundary-k8s)
5. [Model Context Protocol (MCP) AI Diagnostic Server (`mcp/`)](#5-model-context-protocol-mcp-ai-diagnostic-server-mcp)
6. [Testing & Quality Gates (`tests/`)](#6-testing--quality-gates-tests)
7. [eBPF & Cilium Multipass Sandbox](#7-ebpf--cilium-multipass-sandbox)

---

## 1. Overview of What Has Been Built

| Component | Path | Purpose |
|---|---|---|
| **Container Engine** | [`docker/Dockerfile`](../docker/Dockerfile) | Minimal Debian Bookworm slim runtime with cloud & network diagnostic toolsets. |
| **Container Bootstrapper** | [`docker/entrypoint.sh`](../docker/entrypoint.sh) | MOTD, runtime privilege detection (`UID 10001`), and Azure IMDS / Workload Identity validation. |
| **Tmux Workspace** | [`scripts/launch-tmux-triage.sh`](../scripts/launch-tmux-triage.sh) | Standard 4-pane live triage dashboard with auto-pipe session logging. |
| **K8s Pod Manifest** | [`k8s/debug-pod.yaml`](../k8s/debug-pod.yaml) | Ephemeral debug pod with non-root security context, capability drops, and node tolerations. |
| **Scoped RBAC** | [`k8s/rbac.yaml`](../k8s/rbac.yaml) | Three read-only layers: nodes/namespaces (standing), workload metadata and logs (each bound per incident namespace with a RoleBinding by [`scripts/grant-incident-access.sh`](../scripts/grant-incident-access.sh), only into namespaces in [`access/<env>.namespaces`](../access/README.md)). |
| **Kustomize Overlay** | [`k8s/kustomization.yaml`](../k8s/kustomization.yaml) | 1-step deployment into the `debug-system` namespace. |
| **MCP AI Server** | [`mcp/server.py`](../mcp/server.py) | FastMCP / JSON-RPC server exposing read-only diagnostic tools to AI assistants. |
| **Test Suite** | [`tests/test_support_scripts.py`](../tests/test_support_scripts.py) | 100% automated test suite validating bash scripts, CLI contracts, and MCP functions. |

---

## 2. Container Architecture (`docker/`)

### Design Considerations
* **Debian vs Alpine**: `debian:trixie-slim` (Debian 13; bookworm until 0.5.2) was chosen over Alpine for glibc eBPF tracing support, official Microsoft Azure CLI performance, and consistent networking utility behavior (`mtr-tiny`, `tcpdump`, `bind9-dnsutils`).
* **Non-Root by Default**: The container creates and switches to `debuguser` (`UID 10001`), proving that incident responders do not need root access inside containers to run network queries and cluster inspections.

### Testing Locally
```bash
# Build the container
docker build -t production-debug:latest -f docker/Dockerfile .

# Run container interactively
docker run --rm -it production-debug:latest
```

---

## 3. 4-Pane Tmux Incident Triage Workspace

Responders run `k8s-debug-tmux` (or `bash /usr/local/bin/launch-tmux-triage.sh`) inside the debug environment to immediately establish visibility:

```
+------------------------------------+------------------------------------+
| PANE 1: Cluster & Pod Events       | PANE 2: Continuous Network Monitor |
| Live streaming `kubectl get events`| Real-time DNS & latency probe loop |
+------------------------------------+------------------------------------+
| PANE 3: Azure Identity & IMDS      | PANE 4: Primary Interactive Shell  |
| Workload Identity / IMDS audits    | Full terminal; piped to session.log|
+------------------------------------+------------------------------------+
```

* **Session Recording**: Pane 4 records terminal activity to `/tmp/incident-bundle/session-<timestamp>.log` using the `script` utility. The log is useful for review but is not tamper-proof; protect and retain it according to local evidence-handling policy.

---

## 4. Kubernetes Ephemeral Manifests & Security Boundary (`k8s/`)

### Least-Privilege Capability Profile
```yaml
securityContext:
  runAsNonRoot: true
  runAsUser: 10001
  allowPrivilegeEscalation: false
  readOnlyRootFilesystem: true
  capabilities:
    drop:
      - ALL
    add:
      - NET_ADMIN    # Required for socket & routing diagnostics
      - NET_RAW      # Required for ICMP ping and packet capture
      - SYS_PTRACE   # Required for process inspection & strace
```

### Deploying Scoped Pod
```bash
# The standing install: the Helm chart (ADR 011) or the kustomize files it is generated from.
helm install production-debug oci://ghcr.io/manujacks/charts/production-debug \
  --version <version> --namespace kube-system --set image.digest=sha256:<digest>
# or: kubectl apply -k gitops/clusters/<env>
scripts/grant-incident-access.sh --env <env> grant <incident-namespace> [--logs]
kubectl apply -f k8s/debug-pod.yaml   # on demand; expires after 1 h
kubectl exec -it -n debug-system pod/production-debug -- env INCIDENT_NAMESPACE=<incident-namespace> /bin/bash
# when the incident closes:
scripts/grant-incident-access.sh revoke <incident-namespace>
kubectl delete -f k8s/debug-pod.yaml
```

The ServiceAccount has no workload access until it is granted, and only
namespaces in `access/<env>.namespaces` can be granted. Each grant is a
RoleBinding to a ClusterRole, so the rules apply in that one namespace only:

| Layer | ClusterRole | Grants | How |
|---|---|---|---|
| 1 | `prod-debug-cluster-reader` | nodes, namespaces | standing ClusterRoleBinding |
| 2 | `prod-debug-reader` | pods, events, services, endpoints, EndpointSlices, workloads, ingresses, NetworkPolicies | `grant <ns>` |
| 3 | `prod-debug-log-reader` | `pods/log` | `grant <ns> --logs` |

Logs are separate because they can contain credentials, tokens and personal
data. Secrets, ConfigMaps, `pods/exec`, `pods/portforward` and all write verbs
are never granted. Database access is out of scope and needs its own model.

The pod's root filesystem is read-only. Writable runtime state is provided only
through the dedicated `/tmp` and `/tmp/incident-bundle` `emptyDir` mounts.

---

## 5. Model Context Protocol (MCP) AI Diagnostic Server (`mcp/`)

The container includes a Model Context Protocol server exposing diagnostic tools to AI assistants like Claude Desktop, Cursor, and Antigravity over JSON-RPC (stdio).

### Incident gate and debug log (ADR 010)

Every tool refuses to run until `PRODUCTION_DEBUG_INCIDENT_ID` names the incident (letters, digits, `.`, `_`, `-`, at most 63 characters). The server still starts and lists its tools without it, so registries can inspect it. The ID is read only from the server's environment; no tool can set it. Each call writes one redacted JSON line (incident, tool, arguments, outcome fields, duration) to stderr and to `PRODUCTION_DEBUG_MCP_LOG` if set. In an incident session the MCP pod's main process follows that file, so the operator console reads it with `kubectl logs`.

### Available Tools:
1. `k8s_list_pods`, `k8s_get_events`, `k8s_describe_pod`, `k8s_get_pod_logs`: read-only Kubernetes tools. All run through one function that refuses any `kubectl` verb other than `get`, `describe` and `logs`.
2. `inspect_worker_registry_trust(node, registry)`: reads the worker inspector's logs in `debug-inspector` (read-only).
3. `jenkins_get_job_info(jenkins_url, job_name, build_id)`: standard-library HTTP GET to the Jenkins JSON API (read-only).
4. `check_tls_handshake`, `probe_registry_v2`: launch `openssl` / `curl` against the host you give; non-destructive, annotated `readOnlyHint: false` because they start processes.
5. `run_dns_probe(domain, nameserver)`: sanitized DNS inspection without risk of command injection.
6. `check_azure_workload_identity()`: audits Azure Workload Identity variables (`AZURE_CLIENT_ID`, `AZURE_FEDERATED_TOKEN_FILE`) and verifies 169.254.169.254 IMDS metadata without revealing token secrets.
7. `capture_network_trace_summary(interface, duration_sec)`: non-destructive local packet observation by starting `tcpdump -p` (no promiscuous mode), returning at most 25 packet summaries observed within `duration_sec` (max 30 s; a quiet interface returns what was seen, marked `partial`). It starts a transient subprocess and capture socket, but does not write files, change interface configuration, intentionally transmit packets, or modify Kubernetes/cloud resources. Because it executes an external capture process, its MCP `readOnlyHint` is `false`. It requires `tcpdump` and packet-capture capabilities; the standard restricted pod may reject it because it drops all capabilities.
8. `generate_incident_bundle(incident_id)`: calls the incident bundle script to create an archive, named for the session's incident (any other ID is refused). The script attempts best-effort redaction of recognized secret patterns and removes certain sensitive filenames; it does not guarantee complete sanitization or tamper-proof storage. Review the bundle before sharing.
9. `record_diagnosis(summary, likely_cause, evidence, confidence, recommended_actions)`: appends the AI's diagnosis for the incident to `diagnoses.jsonl` and the debug log, for the human operator. An opinion, not an action; annotated `readOnlyHint: false` because it writes a local file.

### Starting MCP Server:
```bash
PRODUCTION_DEBUG_INCIDENT_ID=SIM-20261204-01 python3 mcp/server.py
# Or inside the container:
docker run -i -e PRODUCTION_DEBUG_INCIDENT_ID=SIM-20261204-01 production-debug:latest mcp
# Or, for a real incident, in an incident session:
scripts/incident-session.sh mcp-config
```

---

## 6. Testing & Quality Gates (`tests/`)

Run tests locally using pytest:
```bash
pytest tests/ -v
```

All 13 test suites validate:
* Bash syntax sanity (`bash -n`) across all operational scripts.
* CLI contract and flag validation (`incident_preflight.sh`, `kpi_collect.sh`, `kpi_report.sh`, etc.).
* Automated sanitized bundle creation and archive compression.
* MCP server functions and input validation guardrails.

---

## 7. eBPF & Cilium Multipass Sandbox

To showcase advanced cloud-native networking troubleshooting:
* **Multipass VM**: Ubuntu 24.04 with kernel 6.8+ eBPF support.
* **Lightweight K8s**: `k3s` initialized with `--flannel-backend=none --disable-network-policy`.
* **Cilium CNI**: Installed with Hubble observability to inspect live L7 network flows and policy drops in real-time.
