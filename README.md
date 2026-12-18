# production-debug

[![CI](https://github.com/ManuJacks/production-debug/actions/workflows/ci.yml/badge.svg)](https://github.com/ManuJacks/production-debug/actions/workflows/ci.yml)
[![M8ven Verified](https://m8ven.ai/badge/mcp/manujacks-production-debug-1mpz9n?variant=verified)](https://m8ven.ai/mcp/manujacks-production-debug-1mpz9n?s=readme)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

![Production-debug](docs/images/production-debug.png)

**How do you debug production without making production worse?**

`production-debug` is a Kubernetes incident-diagnostics toolkit built around one constraint: the people and tools investigating an incident should be *able* to read what they need, and *unable* to change anything. That includes AI assistants.

It provides an ephemeral, least-privilege diagnostic pod, a read-only evidence collector, a sanitized and verifiable incident bundle, and an MCP server that lets an AI assistant investigate under the same read-only identity. Remediation stays with a human operator using separate credentials.

During an incident, both sides run as an [incident session](#incident-sessions): one incident ID, an MCP pod where the AI investigates read-only, and an operator pod where the human has the full toolkit, cluster-admin for the session only, and root on any node through `node-shell`. The operator watches the AI's tool calls live, and when the incident closes, both sides' records go into one verified bundle.

---

## See it work

`demo/run.sh` reproduces a complete incident on a disposable cluster and checks every safety property as it goes. It stops at the first expectation that does not hold.

| Step | What happens | What it proves |
|---|---|---|
| 1. Break | Deploys a workload that crash-loops (`missing CONFIG_URL`) | A real, observable failure |
| 2. Isolate | Starts a diagnostic pod in its own namespace | Pod Security `restricted`, non-root, read-only root filesystem, no capabilities, self-expires after 1 h |
| 3. Prove | Runs 12 `kubectl auth can-i` checks and a live server-side-dry-run delete from inside the pod | Reads allowed in the incident namespace only; every write, `exec`, Secret, ConfigMap and cluster-scope request denied |
| 4. Collect | Gathers pods, events, descriptions and logs *as the diagnostic identity* | Structured evidence with a per-step `manifest.json`, redacted, verified and archived; the archive is re-verified locally, and an incident record (INC) is drafted from it at a derived severity |
| 5. Investigate | An MCP client (as an AI assistant would) queries the cluster through the MCP server running *inside the diagnostic pod* | The AI finds the root cause using only `get`/`describe`/`logs`; an out-of-scope request is Forbidden |
| 6. Remediate | The operator applies the reviewed fix with operator credentials | The diagnostic identity never performs the change |
| 7. Verify | Waits for rollout, then a 20 s stability window | All pods Ready with zero restarts |
| 8. Clean up | Removes both namespaces; no cluster-scoped objects were created | Safe to run again; cleanup is idempotent |

CI runs the whole sequence on a fresh kind cluster for every push and pull request (`e2e-incident-demo` job). It has also been run end to end on a five-node kubeadm cluster (three control planes, Cilium), including [while the etcd leader was powered off](https://github.com/ManuJacks/kubernetes-in-finance/blob/main/docs/gameday/2026-11-21-api-availability.md). On that cluster it surfaced a real fault: see the [field report](docs/field-reports/2026-11-21-clock-drift.md).

### Run it

Requirements: `kubectl`, Python 3.12, Docker (for a local image), and a **disposable** cluster where creating and deleting the `production-debug-lab` and `production-debug-diag` namespaces is acceptable.

```bash
python3 -m venv demo/.venv && demo/.venv/bin/pip install -r demo/requirements.txt

# kind example: build the image locally and load it into the cluster
docker build -f docker/Dockerfile -t production-debug:local .
kind load docker-image production-debug:local

DEMO_CONTEXT=kind-kind DEMO_IMAGE=production-debug:local demo/run.sh run
```

The script prints the target context and API server, then asks you to type `<context>/production-debug-lab` before changing anything. Remove everything at any time with `demo/run.sh cleanup`.

---

## Architecture

![Architecture Diagram](docs/images/architecture.svg)

<details>
<summary>View Mermaid Source</summary>

```mermaid
flowchart LR
  subgraph lab["production-debug-lab (incident namespace)"]
    app["crashloop-demo<br/>Deployment"]
  end

  subgraph diag["production-debug-diag (Pod Security: restricted)"]
    pod["incident-debug pod<br/>non-root · read-only rootfs<br/>no capabilities · expires in 1 h"]
    ev["k8s_evidence.sh"]
    mcp["MCP server<br/>get / describe / logs only"]
    pod --- ev
    pod --- mcp
  end

  sa["ServiceAccount incident-reader"]
  role["Role in incident namespace<br/>get · list · watch<br/>pods, pods/log, events, workloads"]
  api[("Kubernetes API")]

  ai["AI assistant<br/>(MCP client)"] -- "stdio via kubectl exec" --> mcp
  ev -- "read-only" --> api
  mcp -- "read-only" --> api
  pod -. "runs as" .-> sa
  sa -. "bound by RoleBinding" .-> role
  api --- app

  ev --> bundle["incident bundle<br/>redact → verify → archive"]
  bundle -- "kubectl cp" --> operator["operator"]
  operator -- "reviewed fix<br/>(operator credentials)" --> api
```

</details>

Two independent controls stop the AI from changing the cluster:

1. **Tool design.** The MCP server exposes four Kubernetes tools. All of them run through one function that refuses any `kubectl` verb other than `get`, `describe` and `logs`, and every argument is validated against Kubernetes naming rules before it reaches `kubectl`.
2. **Identity.** The MCP server runs inside the diagnostic pod under a ServiceAccount that has no write permissions. Even a tool bug could not mutate anything.

In an [incident session](#incident-sessions) the same holds, and a third control is added: the server refuses every tool call until it has been started for an incident, and it logs every call.

---

## Security model

Every row below is enforced in code and covered by a test or a demo check. Anything not in this table should be treated as unverified.

| Property | Enforced by | Verified by |
|---|---|---|
| Diagnostic identity cannot write, `exec`, read Secrets/ConfigMaps or reach other namespaces | Namespace-scoped `Role` (`demo/manifests/diagnostics.yaml`) | Demo step 3 (12 `auth can-i` checks + live dry-run delete); `tests/test_demo_contract.py` |
| Diagnostic pod runs non-root, read-only, with no capabilities | Pod spec + `restricted` Pod Security admission | Admission rejects a non-compliant pod (demo step 2); `tests/test_demo_contract.py` |
| MCP tools can only run `get`/`describe`/`logs` | `_run_kubectl` allowlist in `mcp/server.py` | `tests/test_mcp_kubernetes.py` (19 mutating/interactive verbs refused) |
| MCP arguments cannot inject flags or shell syntax | Kubernetes name validation before execution | `tests/test_mcp_kubernetes.py` |
| MCP and evidence output is redacted and size-bounded | `production_debug/sanitizer.py` | `tests/test_mcp_and_security.py`, `tests/test_mcp_kubernetes.py` |
| Evidence collector never requests Secrets or ConfigMap data | Fixed command set in `scripts/k8s_evidence.sh` | `tests/test_k8s_evidence.py` |
| Evidence collection survives missing resources and API failures | Per-step status, bounded retries recorded in `manifest.json` | `tests/test_k8s_evidence.py` |
| A bundle that fails sanitization or verification is deleted, not shipped | Fail-closed `scripts/incident_bundle.sh` | `tests/test_support_scripts.py` (failure injection) |
| Bundle archives with path traversal, absolute paths, links or oversized payloads are rejected | `production_debug/bundle_verifier.py` | `tests/test_mcp_and_security.py`, `tests/test_demo_contract.py` |
| Incident records are drafted only from a verified bundle, contain only source-quoted facts (no inferred root cause), and derive severity from impact × urgency | `production_debug/incident_record.py` ([ADR 007](docs/adr/007-incident-records-from-verified-evidence.md)) | `tests/test_incident_record.py` |
| Scenario and demo scripts refuse to act without naming the exact target | Typed `<context>/<namespace>` confirmation | `tests/test_scenario_runner.py`, `tests/test_demo_contract.py` |
| MCP tools refuse to run without an incident ID, which no tool can set; every call is logged, redacted | `incident_tool` in `mcp/server.py` ([ADR 010](docs/adr/010-incident-sessions-mcp-pod-and-operator-pod.md)) | `tests/test_mcp_incident_session.py` |
| The operator's cluster-admin grant exists only for an incident, at most 4 h, created by a person, never extended | `production-debug-operator-access` admission policy; grant reaper | `scripts/test-operator-guard.sh` (live), `tests/test_grant_reaper.py` |
| Only consoles and node shells of a fixed shape run in `debug-operator`; node shells have no token, a pinned image and node, and end within 1 h | `production-debug-operator-pods` admission policy | `scripts/test-operator-guard.sh` (live), `tests/test_incident_session.py` |
| The AI's identity cannot `exec`, `attach`, create pods or create tokens in the operator's namespace | RBAC: `prod-debug-sa` holds read verbs only | `scripts/test-operator-guard.sh` (`can-i` cases), `tests/test_incident_session.py` |
| An incident session ends only after its bundle verifies locally | `scripts/incident-session.sh close` | `tests/test_incident_session.py` |
| The bundle carries the API server's own audit events for the session, from the API server's clock | `scripts/collect-audit-log.sh` | `tests/test_collect_audit_log.py` |

### Limitations

- **Redaction is pattern-based.** It catches recognized credential formats (JWTs, private keys, bearer tokens, common key/password assignments). Unrecognized secrets can remain. Review bundles before sharing them.
- **Logs are evidence and may contain sensitive data.** `pods/log` access is required to diagnose most incidents.
- **Bundles are verified, not tamper-proof.** The SHA-256 fingerprint detects accidental change; it is not a signature.
- **Access is layered, allowlisted and temporary.** The general-purpose manifests in `k8s/` and `gitops/` grant no workload access by default. An operator binds workload metadata (`prod-debug-reader`) into one incident namespace, and container logs (`prod-debug-log-reader`) only with an explicit `--logs`. Only namespaces listed in the environment's allowlist (`access/<env>.namespaces`, [ADR 008](docs/adr/008-allowlisted-just-in-time-diagnostic-access.md)) can be granted. Node and namespace objects are the only standing cluster-wide read, so node pressure can be triaged first. The API server enforces the boundary too: the `production-debug-access-guard` ValidatingAdmissionPolicy admits production-debug RoleBindings only in namespaces the platform labelled `production-debug/diagnosable=true`, never binds the workload or log layers cluster-wide, and never lets the identity be bound to any other role ([guide](docs/security/admission-policy-guide.md)). A cluster-admin can still remove the policy. In the lab only, any labelled namespace can be granted, several at once, and a one-hour, approved break-glass grant reaches every namespace including `kube-system` (metadata only, no logs) ([ADR 009](docs/adr/009-any-namespace-on-demand-and-lab-breakglass.md)).
- **Node access is a human's, during an incident session.** There is no standing privileged pod (the former `k8s/debug-pod-privileged.yaml` was removed in [ADR 010](docs/adr/010-incident-sessions-mcp-pod-and-operator-pod.md)). The operator pod holds cluster-admin for the session; anyone who can `exec` into it can use that, and only cluster administrators can. In the lab, the "person" who opens a session is whoever holds the shared admin certificate.
- **Only the four Kubernetes MCP tools are covered by the read-only guarantee.** `generate_incident_bundle` and `record_diagnosis` write local files and are annotated `readOnlyHint=false`; the DNS, Azure identity and packet-capture tools are outside the demo.
- **The MCP debug log is a record, not an audit trail.** It is redacted and holds outcome fields only, but it is a file in the MCP pod: not signed and not tamper-proof. The API server's audit log remains the authoritative record of what the identity did.
- **The network trace tool is read-only with respect to system and infrastructure state, but performs active local observation.** It may consume bounded process/CPU resources, create a transient capture socket, and expose packet metadata visible to the diagnostic identity. It captures in non-promiscuous mode (`tcpdump -p`), and does not persist captures, change interface configuration, intentionally transmit packets, or modify Kubernetes/cloud resources. It requires `tcpdump` and suitable capabilities and may fail in the default restricted pod.

### Supply chain

The publish workflow builds multi-architecture images for pushes to `main` and version tags, signs them keylessly with cosign (GitHub OIDC), and attaches a CycloneDX SBOM. Signature (`.sig`) and SBOM (`.sbom`) artifacts are visible next to each published digest in GHCR. To verify an image yourself:

```bash
cosign verify ghcr.io/manujacks/production-debug@<digest> \
  --certificate-identity-regexp 'https://github.com/ManuJacks/production-debug/.github/workflows/publish-container.yml@.*' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
```

This command was run with cosign v3.1.4 against the `latest` digest on 2026-11-21 and verified the signature, the transparency-log entry and the certificate chain. Pre-release `-rc` images were pushed manually for testing and are **not** signed.

From 0.5.1, each release image and Helm chart also has signed SLSA build provenance, and the image's SBOM is a signed attestation rather than an attachment:

```bash
gh attestation verify oci://ghcr.io/manujacks/production-debug@<digest> --owner ManuJacks
cosign verify-attestation ghcr.io/manujacks/production-debug@<digest> --type cyclonedx \
  --certificate-identity-regexp 'https://github.com/ManuJacks/production-debug/.github/workflows/publish-container.yml@.*' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
```

---

## Toolkit components

```text
production-debug/
├── demo/                   # End-to-end incident demonstration
├── docker/                 # Diagnostic container image (non-root)
├── mcp/                    # MCP server (read-only Kubernetes tools + diagnostics)
├── production_debug/       # Sanitizer and bundle verifier
├── scripts/                # Incident sessions, node-shell, evidence collection, bundling, preflight, KPI tooling
├── scenarios/              # Synthetic Kubernetes failure manifests
├── k8s/  gitops/           # General-purpose deployment manifests (Kustomize / Flux)
├── vm/  dev-lab/           # VM launchers and local practice environments
├── tests/                  # Automated tests
└── docs/                   # ADRs, procedures, exercises
```

### Diagnostic runtime

The container packages a collection of infrastructure troubleshooting tools, including:

| Tool | Operational purpose |
|---|---|
| kubectl | Kubernetes API inspection |
| K9s | Interactive Kubernetes resource navigation |
| Stern | Multi-pod and multi-container log streaming |
| kubectx / kubens | Context and namespace navigation |
| kubectl-neat | Cleaner Kubernetes resource output |
| kubectl-tree | Resource ownership visualization |
| tmux | Persistent multi-pane diagnostic workspace (`k8s-debug-tmux`); in an incident session one pane follows the AI's MCP debug log |
| node-shell | Root shell or one command on a node, through a short-lived pinned pod (operator console only) |
| tcpdump / iproute2 / conntrack | Network and connection inspection |
| dig / nslookup / curl | DNS, HTTP and connectivity investigation |
| Azure CLI | Azure resource and network diagnostics |

The image is built from Debian Bookworm Slim. Kubernetes tooling versions are explicitly declared in the Dockerfile, and the Helm archive is SHA-256 verified during installation.


---

## Troubleshooting examples

The following workflows illustrate how the toolkit supports evidence-driven investigation. They use standard Kubernetes commands and the repository's synthetic scenarios.

The examples are laboratory demonstrations, not claims of completed production incidents.

### 1. CrashLoopBackOff — application startup failure

A synthetic startup command reports a missing CONFIG_URL and exits with status 1, simulating an application startup failure.

Inspect the workload:

```bash
kubectl get pods -n production-debug-lab
kubectl describe pod -n production-debug-lab -l app=crashloop-demo
```

Inspect the previous container execution:

```bash
kubectl logs -n production-debug-lab \
  -l app=crashloop-demo --previous
```

**Evidence to look for:**

- Container restart count.
- Exit code and termination reason.
- Previous container logs.
- Pod events and restart timing.

**Engineering lesson:** Distinguish an application startup failure from an infrastructure or scheduling failure before changing the workload.

### 2. ImagePullBackOff — image retrieval failure

**Scenario:** The workload references a synthetic image that does not exist.

Inspect pod events:

```bash
kubectl describe pod -n production-debug-lab \
  -l app=imagepull-demo
```

Inspect the configured image:

```bash
kubectl get deployment imagepull-demo \
  -n production-debug-lab \
  -o jsonpath='{.spec.template.spec.containers[*].image}'
```

**Evidence to look for:**

- Requested image and tag.
- Registry hostname.
- Pull failure messages.
- Whether the failure indicates a missing manifest, registry access issue or authentication problem.

**Engineering lesson:** Separate image-reference errors from registry connectivity and authentication failures.

The current synthetic manifest demonstrates a nonexistent image reference. Invalid registry credentials are a useful additional exercise, but are not currently configured by this manifest.

### 3. Pending pod — scheduling constraints

**Scenario:** A pod cannot be scheduled because its node selector does not match available nodes and its CPU request is deliberately high.

Inspect scheduling events:

```bash
kubectl describe pod -n production-debug-lab \
  -l app=pending-demo
```

Inspect available nodes and allocatable resources:

```bash
kubectl get nodes
kubectl describe nodes
```

**Evidence to look for:**

- Node selector requirements.
- Scheduler failure events.
- Available node capacity.
- Resource requests versus allocatable resources.

**Engineering lesson:** A Pending pod is not necessarily an application problem. Investigate scheduling predicates and cluster capacity.

### 4. Readiness failure — traffic eligibility

**Scenario:** NGINX is running, but the readiness probe checks an invalid HTTP path.

Inspect pod conditions:

```bash
kubectl describe pod -n production-debug-lab \
  -l app=readiness-demo
```

Inspect Service and EndpointSlices:

```bash
kubectl get service,endpoints -n production-debug-lab
kubectl get endpointslices -n production-debug-lab
```

**Evidence to look for:**

- Container running state.
- Readiness probe failures.
- Pod readiness condition.
- Service endpoint membership.

**Engineering lesson:** Running does not mean ready. Readiness determines whether a workload is eligible to receive Service traffic.

### 5. DNS failure — name resolution

**Scenario:** A diagnostic pod attempts to resolve a deliberately nonexistent Service name.

Inspect the pod:

```bash
kubectl describe pod -n production-debug-lab dns-demo
```

Inspect its logs:

```bash
kubectl logs -n production-debug-lab dns-demo
```

Compare with a known Kubernetes Service:

```bash
kubectl exec -n production-debug-lab dns-demo -- \
  nslookup kubernetes.default.svc.cluster.local
```

**Evidence to look for:**

- DNS lookup response.
- Resolver configuration.
- Whether known Service names resolve.
- CoreDNS pod health and relevant events.

**Engineering lesson:** Separate an invalid application hostname from resolver, cluster DNS and upstream DNS failures.

### 6. NetworkPolicy denial — traffic restrictions

**Scenario:** A default-deny ingress and egress policy is applied to the synthetic namespace.

Inspect the policy:

```bash
kubectl get networkpolicy -n production-debug-lab
kubectl describe networkpolicy deny-all-demo \
  -n production-debug-lab
```

Inspect the affected workload:

```bash
kubectl get pods -n production-debug-lab -o wide
kubectl describe pod -n production-debug-lab \
  -l app=networkpolicy-demo
```

**Evidence to look for:**

- Policy selectors.
- Ingress and egress policy types.
- Affected pod labels.
- Connectivity differences when the policy is present.

**Engineering lesson:** NetworkPolicy troubleshooting requires understanding selectors, policy direction and the behavior of the cluster's network implementation. Enforcement depends on CNI support; a policy may exist in the Kubernetes API without actually blocking traffic if the network plugin does not enforce NetworkPolicy rules.

### 7. OOMKilled — memory pressure

**Scenario:** A synthetic workload attempts to allocate more memory than its container limit permits.

Inspect the pod:

```bash
kubectl describe pod -n production-debug-lab \
  -l app=oom-demo
```

Inspect container state and restart history:

```bash
kubectl get pods -n production-debug-lab
kubectl logs -n production-debug-lab \
  -l app=oom-demo --previous
```

**Evidence to look for:**

- Container termination reason.
- Memory limit and request.
- Restart count.
- Pod and node events.

**Engineering lesson:** Distinguish container-level OOM termination from node-pressure eviction and investigate resource sizing and QoS implications.

### 8. RBAC Forbidden — authorization boundaries

**Scenario:** A dedicated ServiceAccount can read pods but does not have permission to read pod logs or deployments.

**Prerequisite:** The user running these checks must have permission to impersonate the specified ServiceAccount.

Check authorization:

```bash
kubectl auth can-i get pods \
  --as=system:serviceaccount:production-debug-lab:restricted-demo \
  -n production-debug-lab

kubectl auth can-i get pods --subresource=log \
  --as=system:serviceaccount:production-debug-lab:restricted-demo \
  -n production-debug-lab

kubectl auth can-i get deployments.apps \
  --as=system:serviceaccount:production-debug-lab:restricted-demo \
  -n production-debug-lab
```

**Expected result:** Pod reads are allowed; pod log and deployment reads are denied by the synthetic Role.

**Engineering lesson:** Use authorization checks to identify the missing permission and grant only the access required by the diagnostic task.

---

## Synthetic Kubernetes failure lab

The repository contains eight synthetic manifests for practicing controlled incident diagnosis.

| Scenario | Primary fault domain | Investigation focus |
|---|---|---|
| `01-crashloop` | Application startup | Exit state, logs, events |
| `02-imagepull` | Image distribution | Image reference, registry errors |
| `03-pending` | Scheduling | Node selectors, resource requests |
| `04-readiness` | Workload health | Probe behavior, endpoints |
| `05-dns` | Name resolution | Service DNS, resolver behavior |
| `06-networkpolicy` | Network security | Ingress and egress policy |
| `07-oom` | Resource management | Memory limits, termination |
| `08-rbac` | Authorization | ServiceAccount permissions |

### Run the exercises

Use a disposable Minikube, kind or k3s cluster.

List the available scenarios:

```bash
bash scenarios/run.sh list
```

Select the intended Kubernetes context:

```bash
export K8S_LAB_CONTEXT=minikube
```

Deploy a scenario:

```bash
bash scenarios/run.sh setup 01-crashloop
```

The runner validates the context and asks for explicit confirmation of the target context and namespace before applying resources.

Inspect scenario resources:

```bash
bash scenarios/run.sh status
```

Remove the lab namespace:

```bash
bash scenarios/run.sh cleanup
```

The default namespace is `production-debug-lab`. It can be changed using `K8S_LAB_NAMESPACE`.

**Safety warning:** Use only disposable lab clusters. Cleanup deletes the entire configured namespace and all resources within it. Review the selected context and namespace before confirming either setup or cleanup.

Each exercise should produce a documented symptom, hypothesis, fault-domain assessment, diagnostic timeline, recovery verification and blameless learning note.

See [docs/EXERCISES.md](docs/EXERCISES.md) for the exercise objectives and expected troubleshooting approach.

---

## Deployment and quick start

### Kubernetes

Install with Helm, from the signed OCI chart
([charts/production-debug](charts/production-debug/README.md), [ADR 011](docs/adr/011-helm-chart-for-the-standing-install.md)):

```bash
helm install production-debug oci://ghcr.io/manujacks/charts/production-debug \
  --version <version> --namespace kube-system \
  --set image.digest=sha256:<digest from the release notes>      # production
# lab: --set environment=lab --set breakglass.enabled=true --set labEgress.enabled=true
```

With Flux, install it with an `OCIRepository` that pins the chart by digest and verifies its keyless signature, and a `HelmRelease`. kubernetes-in-finance does this for its lab: see its `kubernetes/production-debug/` and CHG-2026-12-05-flux-production-debug, which also shows how to adopt an install made with `kubectl apply`.

Or apply the Kustomize deployment, from which the chart is generated:

```bash
kubectl apply -k gitops/clusters/production   # production: no break-glass
kubectl apply -k gitops/clusters/lab          # lab: adds break-glass (ADR 009)
```

The chart installs only the standing platform. Incident sessions are opened
and closed with `scripts/incident-session.sh`.

Both include the worker registry-trust inspector, which runs alone in the `debug-inspector` namespace ([docs/WORKER_INSPECTOR.md](docs/WORKER_INSPECTOR.md)).

When you want a general-purpose debug pod, apply it on demand and attach to it. It is not part of the standing install: it expires after 1 hour, with its token, and Helm and Flux cannot keep a pod that expires. Delete and re-apply it for longer work:

```bash
kubectl apply -f k8s/debug-pod.yaml
kubectl exec -it -n debug-system \
  pod/production-debug -- /bin/bash
kubectl delete -f k8s/debug-pod.yaml   # when done
```

The pod starts with no access to any workload namespace. Grant read-only access to the incident namespaces only, and revoke it when the incident closes (run with operator credentials). Each namespace must be allowed by `access/<env>.namespaces` (production: listed by name; lab: `*`, any namespace) and labelled `production-debug/diagnosable=true` by the platform, and the current kubeconfig context must match that file's `context=`. Without `--logs`, the MCP log tool and the evidence collector's log steps are Forbidden:

```bash
scripts/grant-incident-access.sh --env lab grant app-team-a          # workload metadata only, expires in 4h
scripts/grant-incident-access.sh --env lab grant app-team-a --logs   # plus container logs
scripts/grant-incident-access.sh --env lab grant app-team-a --ttl 30m  # 5m to 24h
scripts/grant-incident-access.sh --env lab grant app-team-a app-team-b # several at once; one refusal grants none
scripts/grant-incident-access.sh check app-team-a                    # what it can do, and when that expires
scripts/grant-incident-access.sh revoke app-team-a app-team-b
```

System namespaces (`kube-system`, `debug-system`, ...) are never granted this way. When the fault could be anywhere, including `kube-system`, the lab has break-glass: workload metadata in every namespace (never logs, Secrets or ConfigMaps) for at most one hour, with a ticket and an approver other than you:

```bash
scripts/grant-incident-access.sh --env lab breakglass --ticket INC-123 --approved-by <second operator> --ttl 30m
scripts/grant-incident-access.sh breakglass-check
scripts/grant-incident-access.sh breakglass-revoke                   # as soon as the incident is scoped
```

The API server enforces break-glass too (admission Rules 6 and 7), and refuses it on any cluster without the lab switch ConfigMap from `gitops/clusters/lab/`, so production cannot use it. Once you know which namespace is affected, revoke break-glass and grant that namespace instead.

Every grant expires. The admission guard refuses a grant without an expiry, or one more than 24 hours ahead, and the `prod-debug-grant-reaper` CronJob in `debug-system` removes grants once they expire. To extend access, grant again.

Upgrading from a release before this change: the old cluster-wide binding is not removed by `kubectl apply`. Delete it explicitly:

```bash
kubectl delete clusterrolebinding prod-debug-reader-binding --ignore-not-found
```

Review the RBAC and pod security manifests before deploying into a shared or production cluster.

### Container on a Linux VM

Clone the repository:

```bash
git clone https://github.com/ManuJacks/production-debug.git
cd production-debug
```

Launch the containerized diagnostic environment:

```bash
./vm/run-debug-vm.sh
```

### Standalone Linux installation

For hosts without Docker or Podman:

```bash
./vm/install-vm-standalone.sh --prefix /opt/production-debug
```

### Run the MCP server locally

The MCP server also runs outside the diagnostic pod, for trying it out or connecting it to a local MCP client. It speaks MCP over stdio and needs no environment variables to start, so registries and sandboxes can list its tools. **Its tools refuse to run until `PRODUCTION_DEBUG_INCIDENT_ID` names the incident** you are working on (letters, digits, `.`, `_`, `-`, at most 63 characters): every call is recorded against it. Each tool also reports a clear error when what it needs is missing, such as `kubectl` or cluster access.

For a real incident, run it in an [incident session](#incident-sessions) instead, where it runs inside the cluster as the read-only identity.

Install it into a virtual environment (Python 3.12 or later):

```bash
python3 -m venv .venv
.venv/bin/pip install git+https://github.com/ManuJacks/production-debug.git
.venv/bin/production-debug-mcp
```

Or run it without installing, using [uv](https://docs.astral.sh/uv/):

```bash
uvx --from git+https://github.com/ManuJacks/production-debug.git production-debug-mcp
```

Or run it in Docker. The `Dockerfile` at the repository root builds a small image that runs only the MCP server; the published toolkit image runs the same server when given the `mcp` argument:

```bash
docker build -t production-debug-mcp . && docker run -i --rm production-debug-mcp
docker run -i --rm ghcr.io/manujacks/production-debug:latest mcp
```

`server.json` describes the server for MCP registries in the [official format](https://github.com/modelcontextprotocol/registry).

To add it to an MCP client, for example Claude Desktop or Claude Code (`.mcp.json`):

```json
{
  "mcpServers": {
    "production-debug": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/ManuJacks/production-debug.git", "production-debug-mcp"],
      "env": {"PRODUCTION_DEBUG_INCIDENT_ID": "SIM-20261204-01"}
    }
  }
}
```

Every tool call writes one redacted JSON line (incident, tool, arguments, outcome, duration) to stderr, and to the file named by `PRODUCTION_DEBUG_MCP_LOG` if set. `record_diagnosis` appends the AI's conclusion to `diagnoses.jsonl` in `PRODUCTION_DEBUG_DIAGNOSIS_DIR` (default `/tmp/incident-bundle/mcp`).

The Kubernetes tools use the current kubeconfig context, or the one named in `PRODUCTION_DEBUG_KUBE_CONTEXT`; point them at a context with read-only access. The optional `JENKINS_USER`/`JENKINS_TOKEN` (or `JENKINS_CREDENTIALS_FILE`) and Azure Workload Identity variables enable the Jenkins and Azure tools; leave them unset if you don't use those tools.

### Local practice environments

Minikube:

```bash
./dev-lab/run-minikube.sh
```

Multipass:

```bash
./dev-lab/run-multipass.sh
```

See [dev-lab/MULTIPASS_PRACTICE_GUIDE.md](dev-lab/MULTIPASS_PRACTICE_GUIDE.md) for the local VM practice workflow.

---

## Incident response and evidence collection

### Incident sessions

An incident session ([ADR 010](docs/adr/010-incident-sessions-mcp-pod-and-operator-pod.md)) is how the AI and the human work one incident together, each with the access their role needs:

```mermaid
flowchart LR
  subgraph sys["debug-system"]
    mcp["prod-debug-mcp<br/>MCP server as prod-debug-sa<br/>read-only · incident-gated"]
  end
  subgraph op["debug-operator"]
    con["prod-debug-operator<br/>full toolkit · cluster-admin<br/>for the session (≤ 4 h)"]
    ns["node-shell pod<br/>per call · pinned to a node<br/>no token · deleted on exit"]
  end
  ai["AI assistant"] -- "kubectl exec -i (stdio)" --> mcp
  human["operator"] -- "kubectl exec -it" --> con
  con -- "kubectl logs -f<br/>(AI's tool calls, live)" --> mcp
  con -- "creates" --> ns
  ns -- "chroot /host" --> node[("node")]
  con -- "close: one verified bundle" --> bundle["history · session log · node-shell logs<br/>+ MCP debug log · diagnoses"]
```

Requirements: the standing install (the Helm chart or `kubectl apply -k gitops/clusters/<env>`), a toolkit image 0.3.0 or later (0.4.0 for metrics, 0.4.2 for the evidence check and incident times), and your own admin credentials.

```bash
# Open: refuses without an incident ID, or as a ServiceAccount.
scripts/incident-session.sh --env lab start --incident SIM-20261204-01 --ttl 2h \
    --grant kif-jenkins-throwaway [--logs] \
    [--jenkins-credentials ~/.config/jenkins-reader] [--trusted-ca ./ca.crt]

scripts/incident-session.sh mcp-config   # .mcp.json for your MCP client
scripts/incident-session.sh console      # your tmux workspace in the operator pod
scripts/incident-session.sh status

# Close before the deadline: collect, verify locally, then remove everything.
# --detected-at and --recovered-at record the incident's times for MTTR.
scripts/incident-session.sh close --out ./evidence \
    --detected-at 2026-12-05T04:54:41Z --recovered-at now
```

- **The AI** runs in `debug-system/prod-debug-mcp` as `prod-debug-sa`, with only the grants `start` made for this incident (`--grant` per namespace, or lab-only `--breakglass --approved-by <name>` cluster-wide). It can record its diagnosis with `record_diagnosis`; that is an opinion for you, not an action.
- **You** work in `debug-operator/prod-debug-operator`. One tmux pane follows the AI's debug log, so you see each tool call and its diagnosis as it happens. Your console never depends on the AI's pod. `node-shell <node>` opens a root shell on any node, and `node-shell <node> -- <command>` runs one command there.
- **The record:** every shell you open appends to one timestamped bash history; the logged shell pane and every node shell record what was on screen. `close` bundles those with the AI's debug log and diagnoses, the API server's own audit events for the session (read from each control-plane node; see `audit/summary.txt` for what the cluster's audit policy records), and `session.json` (who opened and closed it). It verifies the archive twice, in the pod and locally, before ending the session. If the bundle does not verify, nothing is removed.
- **The evidence check:** before bundling, `close` cross-checks your node-shell sessions against the audit events, and checks that every control plane contributed. The result goes into `session.json`; a gap is warned about and noted, never hidden.
- **Measured:** the MCP pod's `metrics` container feeds Prometheus. The SLOs, alerts and runbooks are in [docs/SLO.md](docs/SLO.md); a page fires 15 minutes before a session's deadline if it is still open.
- **Networks that deny by default:** the operator console may connect anywhere (`operator-console-egress`); nothing may connect to it.
- **Restarting containerd** on a node breaks the exec stream through it. Use `node-shell <node> -- systemd-run --on-active=3 systemctl restart containerd`; if your console drops, `console` reattaches.
- **Expiry:** the operator grant, both pods, and the AI's grants for the incident all end at `--ttl` (at most 4 h), even if nobody closes the session; the grant reaper removes the operator grant. Collect before then, because the pods' storage ends with them.

### Preflight checks

Check the diagnostic environment and target connectivity:

```bash
./scripts/incident_preflight.sh
PS_HOST_1=your-diagnostic-host \
PS_TLS_PORT=443 \
bash ./scripts/remote_dns_tls_check.sh api.production.internal
```

Replace the example hostname with an authorized target in your environment.

### Azure NSG and egress diagnostics

The Azure scripts support network-security and egress investigation:

```bash
./scripts/azure-nsg-map-from-env.sh
./scripts/nsg-egress-validate.sh
```

These workflows depend on appropriate Azure CLI authentication, environment configuration and resource permissions.

### Incident evidence bundle

Package selected diagnostic artifacts:

```bash
bash ./scripts/incident_bundle.sh /tmp/bundles ./telemetry
```

The script creates a timestamped compressed archive containing selected inputs, metadata and KPI reports.

The bundle attempts best-effort redaction of recognized secret patterns and removes certain sensitive filenames, but sanitization is not comprehensive or guaranteed and may fail without preventing bundle creation. Review and sanitize every bundle before sharing. The archive is not tamper-proof.

### Incident record (INC) draft

Draft a ServiceNow-style incident record from a verified bundle:

```bash
python3 -m production_debug.incident_record /tmp/bundles/<bundle>.tar.gz \
  --impact 3 --urgency 1 --service <service> \
  --short-description "<service>: <symptom>" [--format json]
```

The archive is verified first; an unsafe bundle produces no record. Work
notes are facts quoted from named evidence files, in UTC order; the tool
never infers a root cause. Priority is derived from impact and urgency
([severity matrix](docs/procedures/SEVERITY_MATRIX.md)). Nothing is
submitted to ServiceNow or any other system.

### Operational metrics

- **Service level:** the incident-session MCP server has SLIs, two SLOs (availability and latency, 30 days), burn-rate alerts and an error budget policy ([docs/SLO.md](docs/SLO.md)).
- **Incident timings and MTTR:** measured from verified bundles, using the times `close` records ([docs/incident-timings.md](docs/incident-timings.md)):

  ```bash
  python3 -m production_debug.incident_timings ./evidence/SIM-*.tar.gz
  ```

  The first timed rehearsal and its follow-up are in the [field report](docs/field-reports/2026-12-05-timed-rehearsal-first-mttr.md).
- **Script KPIs:** `scripts/kpi_*.sh` report the toolkit scripts' own runs. They are only as reliable as the timestamps the workflow supplies.

---

## Testing and verification

Run the automated test suite:

```bash
python3 -m pytest tests/ -v
```

Validate shell syntax:

```bash
bash -n scenarios/run.sh
```

Run ShellCheck where installed (the same set CI checks):

```bash
shellcheck scripts/*.sh vm/*.sh dev-lab/*.sh demo/*.sh scenarios/run.sh
```

Run the end-to-end incident demonstration against a disposable cluster (see [See it work](#see-it-work)):

```bash
DEMO_CONTEXT=<context> DEMO_IMAGE=<image> demo/run.sh run
```

Check patch whitespace:

```bash
git diff --check
```

Build the container image:

```bash
docker build -f docker/Dockerfile \
  -t production-debug:local .
```

Verify the runtime identity and key tools:

```bash
docker run --rm --entrypoint /bin/bash \
  production-debug:local -c \
  'id && kubectl version --client && helm version --short && k9s version'
```

The Kubernetes deployment, local container build and synthetic scenario runner should be tested independently. A successful container build does not establish that every diagnostic workflow works in every target cluster.

---

## Firefighting and blameless operations

The toolkit supports a structured incident-response model:

1. Establish shared visibility and confirm customer impact.
2. Identify the relevant fault domain and gather initial evidence.
3. Maintain explicit hypotheses and record observations.
4. Prefer reversible, observable diagnostic actions.
5. Preserve relevant evidence before cleanup or restart.
6. Verify recovery from the perspective of the affected service.
7. Record follow-up controls and systemic improvements.

The operating model is blameless. Investigations focus on system behavior, missing signals, contributing conditions and the controls that can prevent recurrence—not individual fault.

The toolkit supports incident command and driver/navigator/scribe collaboration, but it does not replace organizational incident-management procedures.

---

## Limitations and future development

This project is an evolving engineering reference and diagnostic toolkit. Its current boundaries are explicit:

- The general-purpose deployment in `k8s/` and `gitops/` can read node and namespace objects cluster-wide; workload access is granted per incident namespace. See [Security model](#security-model).
- Bundle redaction is best-effort and does not replace manual review.
- Session logs, bash history and the MCP debug log are not immutable or tamper-proof. A bundle changed after `close` is detected by comparing it with the fingerprint recorded at close, but not if both are rewritten.
- MTTR rests on a handful of lab rehearsals so far, and the 30-day SLOs on sessions from a few days.
- Azure identity configuration detection does not prove successful authentication.
- Synthetic exercises model selected failure modes and do not reproduce every production condition.
- Network diagnostics depend on the capabilities and policies of the target environment.
- The local Multipass environment does not represent independent physical infrastructure or production-grade high availability.

**Roadmap (not implemented):**

- Signed incident bundles (today: SHA-256 fingerprint, checked against the one recorded at close).
- Load testing the MCP server against its rate limit and latency SLO.
- Signed or append-only storage for the MCP debug log and operator session records (today: files in the pods, collected into the bundle at close).
- End-to-end coverage for scenarios beyond `01-crashloop`.

---

## Documentation

- [Demonstration video script](docs/demo/VIDEO_SCRIPT.md)
- [Field report: the demo surfaced a real cluster fault](docs/field-reports/2026-11-21-clock-drift.md)
- [Postmortem: silent failures found by rehearsing incident sessions](docs/field-reports/2026-12-04-incident-session-rehearsal-postmortem.md)
- [Service level objectives for the incident-session MCP server](docs/SLO.md)
- [Incident timings and MTTR from incident-session bundles](docs/incident-timings.md)
- [Field report: the first timed rehearsal, and what MTTR shows](docs/field-reports/2026-12-05-timed-rehearsal-first-mttr.md)
- [Implementation Guide](docs/IMPLEMENTATION_GUIDE.md)
- [Operating Model](docs/OPERATING_MODEL.md)
- [CLI Reference](docs/REFERENCE_CLI.md)
- [New Features](docs/NEW_FEATURES.md)
- [Incident Readiness Roadmap](docs/roadmap/incident-response-resilience.md)
- [Troubleshooting Exercises](docs/EXERCISES.md)
- [Synthetic Proof and Evidence](docs/evidence/SYNTHETIC_PROOF.md)
- [Game Day Checklist](docs/procedures/GAME_DAY_CHECKLIST.md)
- [Incident Evidence Template](docs/procedures/INCIDENT_EVIDENCE_TEMPLATE.md)
- [Severity Matrix](docs/procedures/SEVERITY_MATRIX.md)
- [Incident Record (INC) Template](docs/procedures/INCIDENT_RECORD_TEMPLATE.md), [Problem Record and Post-Incident Review (PRB)](docs/procedures/PROBLEM_RECORD_TEMPLATE.md), [Change Request (CHG)](docs/procedures/CHANGE_REQUEST_TEMPLATE.md)
- Worked examples for the demo: [PRB](docs/demo/records/PRB-example-crashloop-demo.md), [CHG](docs/demo/records/CHG-example-crashloop-demo.md)
- [Tooling Outcome Template](docs/procedures/TOOLING_OUTCOME_TEMPLATE.md)
- [Release Policy](docs/RELEASE_POLICY.md)
- [Architecture Decision Records](docs/adr/), including [ADR 010: incident sessions](docs/adr/010-incident-sessions-mcp-pod-and-operator-pod.md) and [ADR 011: the Helm chart](docs/adr/011-helm-chart-for-the-standing-install.md)
- [Privilege escalation: node access through `node-shell`](docs/procedures/PRIVILEGE_ESCALATION.md)
- [Privacy Policy](PRIVACY.md)

## License

This project is licensed under the [MIT License](LICENSE).
