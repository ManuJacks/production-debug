# ADR 010: Incident sessions, with an MCP pod for the AI and an operator pod for the human

- Status: Accepted
- Date: 2026-12-04
- Deciders: Maintainers
- Technical area: safety, operations, MCP
- Builds on: [ADR 005](005-mcp-readonly-incident-diagnostics.md), [ADR 008](008-allowlisted-just-in-time-diagnostic-access.md), [ADR 009](009-any-namespace-on-demand-and-lab-breakglass.md)
- Supersedes: the standing privileged variant `k8s/debug-pod-privileged.yaml` (removed)
- Security record: [ADR-SEC-001](../security/ADR-SEC-001-diagnostic-access-model.md) section 3.7

## Context

Rehearsing the Jenkins registry-trust incident exposed four gaps between how
the toolkit was meant to be used and how it was used:

1. **No incident identity.** The MCP server started and ran tools with no
   record of which incident they served. `generate_incident_bundle` defaulted
   to the name `INCIDENT`. Nothing tied the AI's calls, the human's commands
   and the final bundle together.
2. **The human fixed things from the host.** The rehearsal restored worker
   trust with `multipass exec` from the operator's laptop: outside the
   toolkit, without a record, and with nothing that expires.
3. **The privileged variant did not work and was dangerous.**
   `k8s/debug-pod-privileged.yaml` ran as the diagnostic identity
   (`prod-debug-sa`) with `SYS_ADMIN`, `hostPID` and the CRI socket, as a
   non-root user, so its capabilities were not even effective. It was outside
   the tested model, and had it worked, the AI's identity would have had root
   on a node.
4. **Nobody could see what the AI was doing as it happened**, and nothing the
   human typed reached the incident bundle. The triage workspace's logged
   shell had never started in the published image (`script` was called with
   arguments util-linux 2.38 refuses).

The operator is normally a cluster administrator already. Restricting what
they can do during an incident slows recovery without adding protection.
What needs protecting is the boundary between the AI and the human, and the
record of what each did.

## Decision

An **incident session** is one incident ID and two pods, opened and closed by
`scripts/incident-session.sh`:

| | MCP pod (the AI) | Operator pod (the human) |
|---|---|---|
| Name | `debug-system/prod-debug-mcp` | `debug-operator/prod-debug-operator` |
| Identity | `prod-debug-sa`, read-only (ADR 008, 009) | `prod-debug-operator`, cluster-admin for the session |
| Pod | restricted: non-root, read-only root filesystem, no capabilities | the same restrictions; power comes from its token and from node shells |
| Node access | none; worker state through the inspector | `node-shell <node>`: a privileged pod per call, pinned to the node, deleted on exit |
| Lifetime | the session TTL (5 m to 4 h) | the same |
| Record | MCP debug log and recorded diagnoses | bash history, `script` session log, node-shell logs |

### 1. Every MCP tool call belongs to an incident

`PRODUCTION_DEBUG_INCIDENT_ID` names the incident. Without a valid one, every
tool refuses to run. The server still **starts** and lists its tools, because
registries and sandboxes (MCP Registry, M8ven) launch it to inspect it; a
server that exits without an incident would fail that inspection. The ID is
read only from the environment of whoever started the server: no tool can set
or change it, so the AI cannot choose the incident it works for.
`generate_incident_bundle` uses the session's ID and refuses any other.

`incident-session.sh start` refuses to start without an incident ID. That is
the hard gate: no session, no pods.

### 2. The AI's work is visible as it happens and recorded

Every tool call writes one JSON line to a debug log: the incident, tool,
arguments, outcome fields (status, error, verification result) and duration.
Full results stay out of it. Values are redacted with the bundle sanitizer and
truncated. The log goes to stderr (stdout carries JSON-RPC) and, in the MCP
pod, to a file that the pod's main process follows, so it is what
`kubectl logs` shows. The operator console follows it in a tmux pane. The
operator reads from the MCP pod; the MCP pod never reaches the operator pod.

A new tool, `record_diagnosis`, lets the AI leave its opinion: summary,
likely cause, evidence, confidence and recommended actions. It appends one
redacted line to the server's own output directory and to the debug log. It
changes nothing in the cluster. It is annotated `readOnlyHint: false`
because it writes a local file.

### 3. The operator is not limited, once they have proved who they are

Proving identity means that a person, authenticated by the API server with
admin credentials, created the session. A ServiceAccount cannot. The session
then gives the operator:

- the ClusterRoleBinding `prod-debug-operator` to `cluster-admin`, carrying
  the incident ID (`production-debug/ticket`), the requester and an expiry of
  at most 4 hours, which the grant reaper enforces;
- the full toolkit image in a pod that is itself unprivileged, and
- `node-shell <node>` for root on any node, the way `kubectl debug node`
  would, but with a pod shape the API server checks: the node-shell identity
  has no token and no bindings, the image is pinned by digest, and the pod is
  pinned to one node, ends within 1 hour and is deleted when the shell ends.

The operator pod never waits on the MCP pod. If the AI is down, slow, or
wrong, the operator works without it.

### 4. Two admission policies hold the shape

`production-debug-operator-access` (bindings):

- **O1** the operator identity is only ever bound by the ClusterRoleBinding
  `prod-debug-operator`: `cluster-admin`, that one subject, a valid incident
  ticket, an expiry within 4 h, created by a person;
- **O2** that binding cannot be updated: revoke and grant again;
- **O3** the node-shell identity, and the debug-operator ServiceAccounts as a
  group, are never bound to anything.

`production-debug-operator-pods` (pods in `debug-operator`):

- **P1** every pod is an operator console or a node shell, labelled with the
  incident;
- **P2** a console is created by a person and runs as `prod-debug-operator`,
  non-root, unprivileged, without host namespaces or hostPath, ending within
  4 h;
- **P3** a node shell is created by the operator identity or a person, runs
  as `prod-debug-node-shell` without a token, is pinned to a node, uses
  digest-pinned images, and ends within 1 h;
- **P4** no ephemeral containers, so `kubectl debug` cannot add a privileged
  container to a console.

Pod Security for `debug-operator` is `privileged`, because node shells need
it, with `warn` and `audit` at `restricted`. The policies, not Pod Security,
limit that namespace.

### 5. One bundle at close

`incident-session.sh close --out <dir>` copies the MCP debug log and
diagnoses into the operator pod, collects the session's Kubernetes API audit
events (`collect-audit-log`, below), records who opened and closed the session,
builds the bundle there with `incident_bundle.sh` (redact, verify, archive),
copies it out and verifies it again locally. Only then does it end the
session: pods, the operator binding, the AI's grants recorded against the
incident, break-glass for the incident, and the session's Secret and
ConfigMaps. If anything in that chain fails, nothing is removed. `abort`
ends a session without collecting, after the incident ID is typed again.

The audit events come from the API servers themselves, so they are the one
part of the record that neither the AI nor the operator writes.
`collect-audit-log` reads each control-plane node's audit log files through
`node-shell` (they are root-only on the node), from 10 seconds before the
session's first object was created, by the API server's clock. It keeps the
requests made by the two session identities and the requests about the
session's objects, and leaves out nodes and controllers. Where no
control-plane nodes are visible (a managed control plane), the bundle says
that the provider holds the audit log. What appears depends on the cluster's
audit policy, and the summary says so.

On a cluster whose network policy denies by default, the operator console
gets egress to anything (`operator-console-egress`), and nothing may connect
to it. The MCP pod's egress stays as narrow as the cluster's policies make it.

## Consequences

- The boundary is identity, not convention: the AI's identity has no `exec`,
  `attach`, pod creation or token creation anywhere, including
  `debug-operator` (checked live by `scripts/test-operator-guard.sh`).
- During a session there is a cluster-admin token in the operator pod. Anyone
  who can `exec` into that pod can use it. Only cluster administrators can.
  It loses its permissions when the binding expires or is revoked.
- The operator identity can delete the admission policies. That is true of
  every cluster-admin; the policies are guardrails for mistakes and
  automation, not a defence against an administrator.
- In the lab, the administrator is the shared `kubernetes-admin` client
  certificate, so "a person created this" means "someone holding admin
  credentials did". In production this should be an OIDC user, which makes
  the requester recorded on every object a real name.
- The operator binding does not require a second approver, unlike
  break-glass for the AI (ADR 009): the operator is already an administrator.
  An organisation that wants two-person control for production can add an
  approver requirement to rule O1.
- MCP tools refuse calls until an incident is set. A registry that only lists
  tools is unaffected; one that calls tools sees an explicit refusal naming
  the variable.
- The pods' storage ends with them. `close` must run before the session's
  deadline, or the operator's record is lost; `status` shows the deadline.
- Node shells run with host PID, IPC and network namespaces and the node's
  root filesystem. That is the point of them; the record of what was done is
  the node-shell log, not the node's shell history, which is not written.
- The scripts need a toolkit image that contains `node-shell`,
  `collect-audit-log` and the incident-aware MCP server: version 0.3.0 or
  later.
- Audit coverage is the cluster's decision. kubectl 1.30 and later opens
  `exec` over WebSockets, which the API server audits as `get` on
  `pods/exec`; a policy that records only writes misses every interactive
  session. The kubernetes-in-finance lab had exactly that gap
  (CHG-2026-12-04-audit-exec there).
- Restarting containerd on a node breaks the exec stream into that node's
  shell, and into the console if it runs on that node: both run through
  containerd. `node-shell <node> -- systemd-run --on-active=3 systemctl restart containerd`
  returns before the restart; `console` reattaches to the running tmux
  session.
