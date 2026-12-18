# Changelog

All notable changes are recorded here. The format follows Keep a Changelog and the project uses semantic versioning.

## [Unreleased]

## [0.5.3] - 2026-12-18

- The diagnostic image has no fixed HIGH or CRITICAL vulnerabilities. 0.5.2 had 22 critical and 569 high (trivy 0.68.1, 2026-12-18): 20 in the Debian 12 base, 5 in a Python package, the rest in the bundled Go tools. kubernetes-in-finance admits 0.5.2 only under a dated exemption (SC-1, until 2027-01-15); 0.5.3 needs none.
- The base is Debian 13 (`debian:trixie-slim`), upgraded at build time. Python is 3.13. The Azure CLI still comes from Microsoft's bookworm repository, which has no trixie release yet.
- kubectl, helm, k9s, stern, kubectx, kubens, kubectl-neat, kubectl-tree, grpcurl and curlie are built from source with Go 1.27.5 and patched dependencies (`docker/build-go-tools.sh`); their latest upstream binaries still carried the findings (kubectl v1.37.4 and v1.38.0 included). kubectl is built from its published modules with upstream's main package. Versions: kubectl v1.37.4, helm v3.22.2, k9s v0.60.0, stern v1.35.0, kubectx/kubens v0.11.0, kubectl-neat v2.0.4, kubectl-tree v0.6.0, grpcurl v1.9.4, curlie v1.8.2.
- crictl v1.38.0 and etcdctl/etcdutl v3.7.5 come from upstream releases, now checksum-verified (they were not before). crictl 1.38 because 1.37.0, the only 1.37 release, carries fixed Go findings; it uses the same CRI v1 API.
- pip is removed from the image's two prebuilt Python venvs: nothing installs packages at runtime, and trivy flags the setuptools version pip records for its vendored code.
- CI scans the diagnostic image, and the publish workflow scans it before pushing or signing: trivy 0.68.1 by digest, the same scanner and flags as kubernetes-in-finance's admission check. Nothing scanned the image before.
- Operator impact: none expected in the commands; the tools are newer versions. k9s moved from 0.32 to 0.60 and helm from 3.17 to 3.22.

## [0.5.2] - 2026-12-05

- The general-purpose debug pod (`debug-system/production-debug`) is no longer part of the standing install: it is gone from `gitops/base`, the `k8s/` kustomization and the Helm chart. It expires after 1 hour by design (ADR-SEC-001, residual risk 6), and nothing recreates a bare pod, so a Helm or Flux install that owned it either timed out waiting for it or reported Ready over a dead pod. On kubernetes-in-finance's lab both happened on 2026-12-05. Apply `k8s/debug-pod.yaml` when you want the pod, and delete it when done. Upgrading the chart deletes the old standing pod.
- The debug pod's `restartPolicy` is now `OnFailure`, so a container killed by a container-runtime restart (exit 137) comes back within the pod's hour instead of leaving a dead pod. Tested on the lab by stopping the container with `crictl stop`: it restarted and was Ready again within 3 s. The 1-hour expiry is unchanged.
- A test fails if the lab or production install renders a bare Pod.

- Docs: ADR 011 amended. kubernetes-in-finance's Flux now installs the chart on its lab, pinned by digest with the signature verified, and the ADR's claim that Flux applied `gitops/` there before is corrected (it was applied by hand). README: how to install with Flux; the roadmap item is removed.

## [0.5.1] - 2026-12-05

- Release supply chain: the image's CycloneDX SBOM is now a signed attestation (`cosign attest --type cyclonedx`), not an unsigned attachment that anyone able to push to the package could replace. The image and the Helm chart also get signed SLSA build provenance (`actions/attest-build-provenance`), verifiable with `gh attestation verify`. Docs that said workflows were not all pinned to commit SHAs are corrected: all are.
- `scripts/test-access-guard.sh` no longer re-applies a bare `debug-inspector` namespace when one is installed. Doing so replaced the namespace's last-applied configuration and dropped its `app.kubernetes.io/part-of` label, which showed up as drift in `kubectl diff` after the 0.5.0 rehearsal. It now creates the namespace only when it is missing.

## [0.5.0] - 2026-12-05

- Helm chart for the standing install ([ADR 011](docs/adr/011-helm-chart-for-the-standing-install.md), `charts/production-debug`). It is generated from `gitops/` by `scripts/build-helm-chart.py`, and a test requires it to render the same objects as `kubectl kustomize` for lab and production. Values cover only the image, the reaper schedule, the environment and the lab switches; the schema refuses unknown keys. Production refuses break-glass and the lab egress. Uninstall keeps `debug-system` and `debug-operator`, so it never deletes an open session. Releases push the chart to `oci://ghcr.io/manujacks/charts/production-debug` and sign it with cosign. A kind job in CI installs it, runs the live admission suites, then upgrades and uninstalls it.
- Field report follow-up: with kubernetes-in-finance's new CI alerts, the same rehearsal went from no detection to an alert 2m24s after the fault, and from 11m53s to 4m05s fault to recovered.

## [0.4.2] - 2026-12-05

- Evidence check at `close` (2026-12-04 postmortem, action 1). `close` cross-checks the operator's node-shell sessions against the API server's audit events, and checks that every control plane contributed audit lines. The result goes into `session.json` as `evidence_completeness`, and a mismatch is warned about and noted. Run against the 2026-12-04 bundles, the check marks `-01`, `-02` and `-03` incomplete and `-04` complete, which matches the postmortem. `collect-audit-log`'s own node-shells are marked (`NODE_SHELL_PURPOSE`) and counted apart. The check reads every session in a log file, because two shells started on one node in the same second share a file.
- The release checklist now requires rehearsing the exact release image before announcing it (`docs/RELEASE_POLICY.md`, step 6).
- Field report: the first timed rehearsal. MTTR 10m13s, of which 9m03s passed before engagement, because no alert detects the incident.
- Incident timings and MTTR: `incident-session.sh close --detected-at <time> --recovered-at <time>|now` records when the incident was detected and when service recovered, in the bundle's `session.json`. `python3 -m production_debug.incident_timings BUNDLE...` builds each incident's timeline from verified bundles: the first AI tool call, first diagnosis, and the operator's first command. It reports time to engage, time to AI diagnosis, time to the operator's first command, time to recover and MTTR, as median and mean. It refuses a bundle whose fingerprint differs from the one `close` recorded beside it, because verification alone proves a bundle safe, not unchanged. See `docs/incident-timings.md`.
## [0.4.1] - 2026-12-05

- Fix: the SLIs missed every tool call made before Prometheus first scraped a session's MCP pod, and the AI usually calls tools within seconds of a session opening. A counter whose first sample is already above 0 shows Prometheus no increase. Found by running a session on the released 0.4.0 image before announcing it, which is action 3 of the 2026-12-04 postmortem: 10 calls, and the SLIs showed none. The metrics exporter now shows every counter at 0 in Prometheus's first scrape, identified by its `User-Agent`, so the calls already made appear one scrape later as a visible increase. Other readers always get current values.
## [0.4.0] - 2026-12-05

- SLOs and metrics for the incident-session MCP server (`docs/SLO.md`):
  - **Outcomes:** every tool call's debug-log line now carries an `outcome`: `ok`, `target_failed`, `invalid_input`, `refused`, `rate_limited`, `timeout`, `error` or `exception`. Only `timeout`, `error` and `exception` count against the SLO: a failing target is a correct answer, and invalid or refused calls are the caller's.
  - **Metrics:** a `metrics` container in the MCP pod (`python -m production_debug.metrics`, standard library only) follows that log and serves Prometheus metrics on port 9464. It mounts the log read-only, and an empty directory over the token path keeps the pod's ServiceAccount token out of it. The MCP pod's default container is `mcp`.
  - **SLOs:** 99% of valid tool calls succeed, and 99% of calls that did their work finish within 2.5 s, over 30 days. Both are set from the 2026-12-04 rehearsals, where every call finished within 200 ms.
  - **Rules:** `monitoring/prometheus/production-debug.rules.yml` holds the recording rules, multi-window burn-rate alerts with a minimum call count, and alerts for a session nearing its deadline without `close`, rate-limited AI calls, metrics that cannot be scraped, and a damaged debug log. promtool unit tests, including cases that must not fire, run in CI.
- Docs: postmortem of the 2026-12-04 rehearsals (`docs/field-reports/2026-12-04-incident-session-rehearsal-postmortem.md`): seven faults, timeline, root causes and action items.
- Security: the MCP server limits tool calls to 60 a minute across all tools (`PRODUCTION_DEBUG_MAX_CALLS_PER_MINUTE`, 1 to 600). A model in a loop could otherwise call tools far faster than anyone reads the results, and every call reaches the API server, a registry or Jenkins. A call past the limit is refused, not queued, and is logged like any other.
- Change: `jenkins_get_job_info` has no built-in controller. It used `http://jenkins.kif.io:8080`, an example host that scanners report as a real endpoint. Pass `jenkins_url` or set `JENKINS_URL`; with neither, the tool says so. **Upgrade:** callers that relied on the old default must pass the URL.
- Docs: a project page at https://manujacks.github.io/production-debug/ (`docs/index.html`, served by GitHub Pages). It is the homepage in `server.json` and `pyproject.toml` and links back to the repository, the security and privacy policies, and the signature check.
- Fix: `record_diagnosis` declares its four tool hints (`readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint`) as a dict literal in its decorator, like every other tool. The running server already advertised them, but source scanners that do not resolve names (M8ven, OpenAI's directory) graded the tool as having none. A test now reads each tool's decorator the same way and requires all four hints as booleans.
- Tests: `scripts/test-operator-guard.sh` waits until each policy denies a known-bad request before running its cases, as `test-access-guard.sh` already did. Without the wait, a policy applied seconds earlier could let the first cases through: a flaky CI failure, not a policy gap. `test-access-guard.sh` had the same wait, but it never saw a denial: under `pipefail`, the denied `kubectl` failed the `| grep -q` pipe, so it always slept the full 30 s. Both now capture the output first.

## [0.3.1] - 2026-12-04

- Fix: `collect-audit-log` lost every audit event from a control-plane node whose `audit.log` contained NUL bytes, and still reported that node as read. A node that stops while the API server is writing leaves such runs. GNU grep then treats the whole file as binary and prints no lines. On the kubernetes-in-finance lab this hid two of three control planes: a session's bundle held 50 events instead of 226, and 4 of its 22 node-shell exec sessions. The node script now drops NUL bytes and reads the rest as text, and `summary.txt` gives each node's candidate line count, so an empty node shows. **Bundles made with 0.3.0 may be missing audit events**; `collect-audit-log <dir> <since>` from 0.3.1 can re-read a past window while the logs are still on the nodes. Tests now run the node script for real, against a file with NUL bytes.

## [0.3.0] - 2026-12-04

- Security: **incident sessions** ([ADR 010](docs/adr/010-incident-sessions-mcp-pod-and-operator-pod.md)).
  `scripts/incident-session.sh start --incident <id>` opens one incident as
  two pods: `debug-system/prod-debug-mcp`, the MCP server as the read-only
  `prod-debug-sa`, and `debug-operator/prod-debug-operator`, the human's
  console with the full toolkit and cluster-admin for the session only (5 m
  to 4 h). It refuses without an incident ID and refuses ServiceAccounts:
  a person with admin credentials opens a session. `mcp-config` prints the
  MCP client configuration (`kubectl exec -i` into the MCP pod), `console`
  opens the operator's tmux workspace, `status` shows the session, and
  `close --out <dir>` bundles both sides' records, verifies the archive in the
  pod and again locally, and only then removes the pods, the operator grant,
  the AI's grants for the incident and break-glass for the incident; if
  anything fails, nothing is removed. `abort` ends a session without
  collecting. New `node-shell <node> [-- command]` in the operator console:
  one privileged pod per call, pinned to the node, no token, digest-pinned
  image, 1 h deadline, deleted on exit, with a screen log in the bundle.
  New `k8s/incident-session.yaml` (also in `gitops/base/`): namespace
  `debug-operator` (Pod Security `privileged`, warn and audit `restricted`),
  ServiceAccounts `prod-debug-operator` and `prod-debug-node-shell`, and two
  admission policies: `production-debug-operator-access` (O1 to O3: the
  operator is bound only by `prod-debug-operator` to `cluster-admin`, by a
  person, with the incident ticket and ≤4 h expiry, never updated; node
  shells are never bound) and `production-debug-operator-pods` (P1 to P4:
  only consoles and node shells of a fixed shape; no ephemeral containers).
  New `scripts/test-operator-guard.sh`: 44 live cases, including `can-i`
  checks that `prod-debug-sa` cannot `exec`, `attach`, create pods or create
  tokens in `debug-operator`; CI runs it on kind. The grant reaper also
  deletes the expired operator binding (it may delete `prod-debug-operator`,
  and only when its role is `cluster-admin`). Lab overlay: new
  `mcp-egress.yaml` lets the MCP pod reach the kubeadm API server (6443),
  Jenkins (8080) and the registry (5443) on 10.97.0.1.
- Security: **MCP tools refuse to run without an incident.**
  `PRODUCTION_DEBUG_INCIDENT_ID` names it; no tool can set it. The server
  still starts and lists its tools without it, so registries and sandboxes
  can inspect it. Every call is written as one redacted JSON line (incident,
  tool, arguments, outcome fields, duration) to stderr and to
  `PRODUCTION_DEBUG_MCP_LOG` if set; files are created `0640` and never
  through a symlink. Tool results carry `incident_id`. New tool
  `record_diagnosis` appends the AI's summary, likely cause, evidence,
  confidence and recommended actions to `diagnoses.jsonl`
  (`readOnlyHint: false`, local file only). `generate_incident_bundle` names
  the bundle for the session's incident and refuses any other. The fallback
  stdio loop (without fastmcp) now dispatches through the same gated tools
  instead of calling `*_impl` functions directly. `server.json` lists the new
  variable. **Operator impact:** set `PRODUCTION_DEBUG_INCIDENT_ID` wherever
  you run the server; the demo pod sets `DEMO-crashloop`.
- Security: removed `k8s/debug-pod-privileged.yaml`. It ran as the AI's
  diagnostic identity with `SYS_ADMIN`, `hostPID` and the CRI socket, outside
  the tested model; node access is now `node-shell` in an incident session.
  `docs/procedures/PRIVILEGE_ESCALATION.md` is rewritten for it, and its
  capability table no longer claims the standard pod keeps `NET_RAW` and
  `SYS_PTRACE`.
- `grant-incident-access.sh grant` takes `--ticket <id>` and records it on
  each binding (`production-debug/ticket`), so a session's grants can be
  found and revoked at close.
- Fixed: the triage workspace's logged shell (`k8s-debug-tmux`, pane 4)
  exited at once in the published image, because `script` was called as
  `script -f -q <file> bash`, which util-linux 2.38 rejects; no session log
  was ever written. It now runs `script -f -q -c bash <file>`. In an incident
  session's operator console, pane 3 follows the AI's MCP debug log.
- Security: incident bundles carry the **Kubernetes API audit events** for
  the session. New `collect-audit-log` (in the image; `close` runs it) reads
  each control-plane node's audit log through `node-shell`, from 10 s before
  the session's first object was created by the API server's clock, and keeps
  the two session identities' requests and the requests about the session's
  objects (`audit/apiserver-audit.jsonl`, `audit/summary.txt`). A node that
  cannot be read is noted in `session.json` and does not block closing; a
  managed control plane is noted as such. `node-shell` gains
  `NODE_SHELL_RECORD_OUTPUT=no` (command and status logged, output not), used
  for the raw audit stream.
- `k8s/incident-session.yaml`: NetworkPolicy `operator-console-egress`, so the
  operator console works on clusters that deny by default (egress only).
- `node-shell` no longer prints the expected Pod Security "restricted"
  warning for every node shell (other warnings and errors still show), and
  documents that it passes stdin through like ssh, and how to restart
  containerd without cutting its own connection
  (`systemd-run --on-active=3 systemctl restart containerd`).
- Verified end to end on the kubernetes-in-finance HA lab (Kubernetes
  v1.36.6, three control planes, Cilium default-deny): both admission test
  suites, the Jenkins registry-trust incident from fault to recovery build
  with the fix made through `node-shell`, and `close` with audit events from
  all three control planes.
- The toolkit image links `node-shell` and `collect-audit-log`. Incident
  sessions need image 0.3.0 or later.

- Security: diagnostic access can now reach any namespace when an incident
  needs it, without standing access ([ADR 009](docs/adr/009-any-namespace-on-demand-and-lab-breakglass.md)).
  `grant-incident-access.sh` `grant`, `revoke` and `check` take several
  namespaces; every namespace is checked before anything is bound. The lab
  allowlist uses `*` (any namespace the platform labelled
  `production-debug/diagnosable=true`); production stays an explicit, empty
  list. **Lab only:** new `breakglass` / `breakglass-check` /
  `breakglass-revoke` actions bind `prod-debug-breakglass-reader` (workload
  metadata, no logs, Secrets or ConfigMaps) cluster-wide, `kube-system`
  included, for at most 1 hour, with `--ticket` and an `--approved-by` other
  than the requester. The admission guard gains Rule 6 (break-glass shape,
  approver differs from the requesting user, ≤1 h) and Rule 7 (break-glass
  cannot be updated), and a second policy, `production-debug-breakglass-gate`,
  refuses break-glass unless the lab switch ConfigMap exists. That ConfigMap
  and the break-glass role ship only in the new `gitops/clusters/lab/`
  overlay. The grant reaper also deletes expired break-glass bindings; its
  ClusterRole can list ClusterRoleBindings and delete only
  `prod-debug-breakglass`. `scripts/test-access-guard.sh` now has 45 live
  cases, and `scripts/test-grant-reaper.sh` covers break-glass.
  **Operator impact:** apply the lab with `kubectl apply -k
  gitops/clusters/lab`. System namespaces, now including `debug-inspector`,
  are refused by `grant` with a pointer to break-glass.

- Security: the worker inspector moved from `debug-system` to its own
  namespace, `debug-inspector`, with a deny-all NetworkPolicy. The diagnostic
  identity has a standing read-only grant there (Role
  `prod-debug-inspector-reader`: pods and `pods/log`), allowed as the only
  exception to admission Rule 3, so `inspect_worker_registry_trust` now works
  under `prod-debug-sa`. Before, it could not: the admission guard refuses
  every production-debug grant in `debug-system`. **Operator impact:** after
  applying, delete the old DaemonSet with `kubectl -n debug-system delete
  daemonset,serviceaccount,role prod-debug-worker-inspector`.

- Fixed: `gitops/base` referenced `../../k8s/worker-inspector.yaml`, which
  `kubectl kustomize` refuses (outside the kustomization root). It now carries
  its own copy, and a test keeps the copies identical.

- Added: a root `Dockerfile` that builds a small image running only the MCP
  server over stdio, and a `server.json` in the official MCP Registry format
  (published OCI image, `mcp` argument, optional Jenkins variables, M8ven
  listing link). Both images carry the `io.modelcontextprotocol.server.name`
  label, and a test keeps `server.json`, `pyproject.toml` and the Dockerfiles
  consistent.

- Security: `jenkins_get_job_info` now calls Jenkins with a standard-library
  HTTP GET instead of `curl`, so Jenkins credentials never reach a subprocess
  and travel only in the request's Authorization header. Redirects are no
  longer followed, so credentials cannot be replayed to another URL. Non-2xx
  responses now return `status: failed` with `http_status`. The tool is now
  annotated read-only and idempotent. `JENKINS_CREDENTIALS_FILE` is still
  supported; only its `user` directive is read.

- Docs: added `PRIVACY.md`, covering what each MCP tool contacts and how
  credentials are used.

- Added: the MCP server is installable as a Python package with a
  `production-debug-mcp` command (`pip install` or `uvx` from the Git
  repository). The repo's `mcp/` directory installs as `production_debug_mcp`,
  so it cannot shadow the official `mcp` SDK. The README documents running it
  locally and an example MCP client configuration.

- Security: `jenkins_get_job_info` no longer puts `JENKINS_USER:JENKINS_TOKEN`
  on curl's command line, where any local user could read it with `ps`.
  Environment-provided credentials now reach curl as a config on stdin
  (`-K -`). The `JENKINS_CREDENTIALS_FILE` path is unchanged.

- Fixed: MCP tools that launch `openssl` or `curl` subprocesses now advertise
  process execution accurately instead of claiming read-only behavior. Their
  handlers remain non-destructive and the annotation contract is covered by
  tests.

- Security: added a digest-pinned, read-only worker inspector and the
  `inspect_worker_registry_trust` MCP tool. The inspector reports registry
  `hosts.toml` and CA presence without worker shell access, host networking,
  service-account tokens, or write permissions. CI now verifies the image
  digest, scans the pinned image, renders security assertions, and deploys the
  inspector in the Kind end-to-end check. See `docs/WORKER_INSPECTOR.md`.

- Docs: brought in line with the kubernetes-in-finance platform as of 2026-11-30. ADR-SEC-001 residual risk 3 (no API audit trail) is marked resolved, with the remaining `--as` limit. The admission-policy guide no longer tells operators to label tenant namespaces by hand: Flux now owns those labels and reverts hand edits, so drill D5 suspends Flux for the drill and the command reference points to the tenant request.

- Security: diagnostic grants now expire. `grant-incident-access.sh grant` takes `--ttl` (default 4h, 5m to 24h) and sets `production-debug/expires-at` on both bindings; granting again replaces them. The admission guard gains Rule 4 (a new grant must expire within 24 h of creation, plus 10 min for clock skew) and Rule 5 (an existing grant's expiry cannot be changed). The new `prod-debug-grant-reaper` CronJob (`k8s/grant-reaper.yaml`, also in `gitops/base`) deletes expired grants every 5 minutes, and grants without a valid expiry too. Its ClusterRole can only list RoleBindings and delete those named `prod-debug-reader` or `prod-debug-log-reader`. `check` shows the expiry. `scripts/test-access-guard.sh` now has 27 live cases. Resolves ADR-SEC-001 §7 item 2. **Operator impact:** grants made before this change have no expiry and are removed on the reaper's first run; a RoleBinding to a production-debug role made by hand needs the annotation.

- Security: the general-purpose debug pod (`k8s/debug-pod.yaml`, `gitops/base/debug-pod.yaml`) now sets `activeDeadlineSeconds: 3600`, like the demo pod, so a forgotten pod and its mounted ServiceAccount token stop after 1 hour. Enforced by `test_debug_pods_expire_on_their_own`. **Operator impact:** recreate the pod for incidents longer than an hour. Resolves ADR-SEC-001 §7 item 6.

- Security: added the `production-debug-access-guard` ValidatingAdmissionPolicy (`k8s/admission-policy.yaml`, also in `gitops/base`). The API server now refuses (1) production-debug RoleBindings outside namespaces labelled `production-debug/diagnosable=true` or in system namespaces, (2) ClusterRoleBindings of the workload or log layers, and (3) binding the production-debug identity (ServiceAccount, User or Group form) to any other role. It matches CREATE and UPDATE only, so revoke always works. **Operator impact:** requires Kubernetes 1.30+, and tenant namespaces must carry the platform label before they can be granted; `grant-incident-access.sh` checks the label too.
- Added `scripts/test-access-guard.sh`: 17 live admission cases using `--dry-run=server`. Run in CI on kind.
- Docs: `docs/security/admission-policy-guide.md` covers the request path, the anatomy of a policy, the rules line by line, gotchas, debugging and rehearsal drills. ADR-SEC-001 gains section 3.4 and its residual risks are updated.
- Kustomizations no longer use a `namespace:` transformer (it stamped a namespace onto the cluster-scoped policy objects); namespaced objects set `debug-system` explicitly.

- Security: diagnostic access is now allowlisted per environment ([ADR 008](docs/adr/008-allowlisted-just-in-time-diagnostic-access.md)). `scripts/grant-incident-access.sh` grants only namespaces listed in `access/<env>.namespaces` and refuses if the kubeconfig context differs from the file's `context=`. Lab allowlist: `app-team-a`, `app-team-b` (tenant namespaces owned by kubernetes-in-finance). Production allowlist starts empty.
- Security: container logs are a separate layer. `pods/log` moved out of `prod-debug-reader` into the new `prod-debug-log-reader` ClusterRole, granted only with `--logs`. Re-granting without `--logs` removes an earlier log grant. **Operator impact:** without `--logs`, the MCP `k8s_get_pod_logs` tool and the evidence collector's log steps return Forbidden. The demo uses its own Role and is unchanged.
- **Breaking (script CLI):** `grant` now requires `--env <env>` (or `PROD_DEBUG_ENV`). `revoke` and `check` are unchanged; `revoke` removes both bindings.
- Docs: added the security decision record [ADR-SEC-001](docs/security/ADR-SEC-001-diagnostic-access-model.md): prior exposure, the three-layer model, threats and controls, verification evidence and residual risks. Linked from `SECURITY.md`.
- Fixed: `kubectl auth can-i <verb> pods/log` checks a pod *named* `log`, not the log subresource. The demo's least-privilege proof (`pods/log`, `pods/exec`, `deployments/scale`) and the grant script's checks therefore passed regardless of RBAC. Both now pass `--subresource`, and the README example is corrected.

## [0.2.0] - 2026-11-25

- Security: the general-purpose RBAC in `k8s/` and `gitops/base/` is now namespace-scoped. Previously a ClusterRoleBinding gave the diagnostic ServiceAccount cluster-wide read access, including ConfigMaps. `prod-debug-reader` (no ConfigMaps) is now bound per incident namespace with a RoleBinding via the new `scripts/grant-incident-access.sh grant|revoke|check`, which also runs `kubectl auth can-i` checks. The only cluster-wide grant left is read access to nodes and namespaces. **Upgrade:** `kubectl apply` does not remove the old binding; run `kubectl delete clusterrolebinding prod-debug-reader-binding`. The triage workspace honours `INCIDENT_NAMESPACE`. Contract tests in `tests/test_rbac_manifests.py`.
- Docs: removed self-descriptive "staff-level" labels from guides and cheatsheets; ADR 003 recorded as an unused number (it was never written).
- Fixed: `capture_network_trace_summary` ran `tcpdump` without `-p`, so it switched the interface into promiscuous mode, contradicting its read-only annotation and documentation. It now captures in non-promiscuous mode, honours `duration_sec` as the capture window, and returns packets observed before the window ends (`partial: true`) instead of discarding them.
- Added `production_debug/incident_record.py`: drafts a ServiceNow-style incident (INC) record (Markdown, or JSON with `incident` table field names) from a verified evidence bundle. Fails closed on an unverified bundle; work notes are source-quoted facts in UTC order, re-redacted; never infers a root cause; priority derived from impact × urgency. Never submits to any system (ADR 007).
- Demo step 4 now drafts the incident record at Sev 3 (impact 3 × urgency 1); optional `DEMO_DETECTED_AT` / `DEMO_DETECTED_BY` record the triggering alert as the first work note.
- Added incident-management procedures: severity matrix, INC, Problem (post-incident review) and Change request templates, with worked PRB and CHG examples for the demo scenario.
- CI: fixed an invalid workflow (job-level `runner` context) that prevented every CI job from running; pinned all third-party actions to commit SHAs; added `actionlint`; pinned test dependencies (PyYAML was missing from the test job).
- CI: the changelog policy now treats any path under `.github/`, `docs/` or `tests/` as non-functional (it previously matched only the bare directory names).
- Added an end-to-end incident demonstration (`demo/run.sh`): crash-looping workload, ephemeral read-only diagnostic pod (namespace-scoped Role, Pod Security `restricted`, self-expiring), least-privilege proof, evidence collection, MCP investigation, operator remediation, recovery verification and idempotent cleanup. Runs in CI on kind.
- Added `scripts/k8s_evidence.sh`: read-only Kubernetes evidence collector with a per-step `manifest.json`; continues on missing resources and API failures; bounded, recorded retries.
- Added read-only Kubernetes MCP tools (`k8s_list_pods`, `k8s_get_events`, `k8s_describe_pod`, `k8s_get_pod_logs`) restricted to `get`/`describe`/`logs`.
- Fixed: incident bundling now fails closed (no partial or unverified bundle remains) and no longer depends on the caller's working directory. Previously, sanitization silently failed outside the repository root and left unredacted content on disk.
- Fixed: redaction now covers `token=`, Azure secret assignments and `Authorization: Bearer` headers.
- Fixed: MCP stdio mode printed a banner on stdout, corrupting the JSON-RPC stream.
- Fixed: Kubernetes manifests referenced image tag `0.1.0`, which was never published; they now reference `0.2.0`.
- Pinned `fastmcp` to 4.2.4.
- Removed vendored vim plugins (`docker/vim_runtime`, `docker/vim_pack`: awesome-vimrc, bash-support, perl-support, copilot.vim, copilot-chat.vim). The image keeps full `vim` with its default configuration. This reduces image attack surface and repository size.
- Refactored `docker/Dockerfile` to a multi-stage build:
  - Stage 1 (`builder`): Compiles CPAN XS modules (`JSON::XS`, `Net::Pcap`, `Term::ReadLine::Gnu`, etc.) into `/opt/perl-vendor`, builds Python venvs (`/opt/mcp-venv`, `/opt/nettools-venv`), and downloads all static Go binaries (`kubectl`, `helm`, `k9s`, `stern`, `kubectx`, `kubens`, `kubectl-neat`, `kubectl-tree`, `crictl`, `etcdctl`, `etcdutl`, `grpcurl`, `curlie`).
  - Stage 2 (`final`): Lean runtime image copying only compiled vendor trees and static binaries, eliminating `gcc`, `make`, and `-dev` header packages to reduce attack surface and container footprint.
- Added Perl toolchain: `perl`, `perl-doc`, `cpanminus` with full CPAN network-diagnostic module suite (`JSON::XS`, `LWP::UserAgent`, `LWP::Protocol::https`, `Net::DNS`, `Net::Ping`, `IO::Socket::SSL`, `Net::SNMP`, `Net::Pcap`, `Net::Whois::Raw`, `Term::ReadLine::Gnu`).
- Added Python network diagnostic venv (`/opt/nettools-venv`): `orjson`, `requests`, `httpx`, `dnspython`, `icmplib`, `pyopenssl`, `cryptography`, `pysnmp`, `scapy`, `ipwhois`, `netaddr`, `paramiko` — documented in `mcp/requirements-nettools.txt` with inline purpose comments.
- Added `.dockerignore` to exclude `.git` dirs, vim swap files, Python cache, and CI artifacts from build context.
- Added build dependencies: `gcc`, `make`, `libssl-dev`, `libpcap-dev`, `libreadline-dev` (required for XS CPAN modules and Python native extensions).

- Upgraded `vim-tiny` to full `vim` and added `less` for improved in-container editing.
- Extended network diagnostic tooling: added `netcat-openbsd`, `fping`, `arping`, `tshark`, `ngrep`, `tcpflow`, `sslscan`, `ethtool`, `ipcalc`, `iptables`, `ipvsadm`, `util-linux` (nsenter).
- Added binary installs for `crictl` (v1.31.1), `etcdctl`+`etcdutl` (etcd v3.7.3), `grpcurl` (v1.9.1), and `curlie` (v1.7.2).
- Added `k8s/debug-pod-privileged.yaml`: elevated-capability variant for iptables/ipvsadm/tshark/nsenter/crictl during node-level incidents.
- Added `docs/procedures/PRIVILEGE_ESCALATION.md`: full approval workflow, per-tool capability reference, K8s and VM escalation procedures, and mandatory cleanup steps.
- Added full MCP tool annotation hints (`readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint`) across all MCP server tools.
- Added `production_debug` package with credential sanitization, secret redaction, and deterministic bundle verification.
- Enforced incident bundle credential scrub and forbidden file pruning in `incident_bundle.sh`.
- Added comprehensive unit and security test suite covering input sanitization, injection safety, credential leak prevention, and failure handling.
- Added reproducible test reporting and artifact capture to CI workflow.
- Added blameless firefighting guidance and operational handoff expectations.
- Added Kubernetes failure-injection exercise catalog and lab structure.
- Added production deployment hardening and documentation governance improvements.
