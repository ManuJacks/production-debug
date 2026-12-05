# ADR-SEC-001: Diagnostic access model for production-debug

- Status: Accepted
- Date: 2026-11-25
- Deciders: Maintainers
- Technical area: security (authorization, least privilege, AI agent access)
- Related: [ADR 004](../adr/004-production-access-no-ssh-by-default.md),
  [ADR 005](../adr/005-mcp-readonly-incident-diagnostics.md),
  [ADR 008](../adr/008-allowlisted-just-in-time-diagnostic-access.md),
  [Engineering decisions](../ENGINEERING_DECISIONS.md),
  kubernetes-in-finance `docs/runbooks/tenant-namespaces.md`

This is the security record for how the production-debug identity, and any AI
assistant using it through the MCP server, is allowed to read a Kubernetes
cluster. It records:

- the exposure that existed before
- the decision and the controls that replaced it
- a false-assurance defect found while verifying them
- the evidence
- what remains open

ADR 008 is the engineering decision. This record is the security view of
the same change.

## 1. Context

production-debug lets people and AI assistants investigate incidents under a
read-only identity, the ServiceAccount `debug-system/prod-debug-sa`.
Remediation stays with a human operator using separate credentials. The
security question is not only "can it write?" but "what can it read, where,
and when?" In financial services, read access to application namespaces is
itself sensitive:

- **ConfigMaps** often hold connection strings and endpoints.
- **Logs** can hold credentials, tokens and personal data.
- **Standing access** means an assistant can read a namespace when there is
  no incident at all.

## 2. Exposure before this decision (before PR #13)

The general-purpose manifests (`k8s/rbac.yaml`, `gitops/base/rbac.yaml`)
bound the ClusterRole `prod-debug-reader` with a **ClusterRoleBinding**
(`prod-debug-reader-binding`). The ServiceAccount could get, list and watch,
across **every namespace**, at all times:

- pods and `pods/log`
- events, services and endpoints
- **ConfigMaps**
- nodes and namespaces
- workloads, ingresses and NetworkPolicies

The demo used a correctly scoped namespaced Role, so the demo's guarantees
did not hold for the general-purpose deployment. The README listed this as a
known limitation.

On the kubernetes-in-finance HA lab cluster this binding had been live for 19
days. No pod was running under it when it was removed. No production
environment used it.

## 3. Decision

### 3.1 Three layers of read access

| Layer | ClusterRole | Grants | Bound by | Lifetime |
|---|---|---|---|---|
| 1 Infrastructure discovery | `prod-debug-cluster-reader` | nodes, namespaces | ClusterRoleBinding | standing |
| 2 Workload diagnostics | `prod-debug-reader` | pods, events, services, endpoints, EndpointSlices, Deployments, ReplicaSets, StatefulSets, DaemonSets, ingresses, NetworkPolicies | RoleBinding in one namespace | one incident |
| 3 Sensitive diagnostics | `prod-debug-log-reader` | `pods/log` | RoleBinding in one namespace, only with `--logs` | one incident |

All verbs are `get`, `list` and `watch` (logs: `get` only). Layers 2 and 3
are ClusterRoles used as templates. A RoleBinding confines them to the
namespace it lives in.

**Never granted, at any layer:**
- Secrets and ConfigMaps
- `pods/exec`, `pods/attach`, `pods/portforward` and `pods/proxy`
- any write verb

Database access is out of scope and needs its own access model.

### 3.2 Allowlisted, just-in-time grants (scope option C)

Three scopes were considered:

- A. Only `debug-system`: safe, but it cannot diagnose anything.
- B. Every non-system namespace: the reachable surface grows silently with
  each new namespace.
- C. An explicit per-environment allowlist (chosen).

The allowlist decides **what may be granted**. It is not standing access.

- `access/<env>.namespaces` holds a required `context=` line plus the
  namespaces that may be granted. Changing it is a reviewed pull request.
- `lab` lists `app-team-a` and `app-team-b`. `production` starts empty: each
  entry needs an approved change naming the namespace, its owner and the
  justification.
- `scripts/grant-incident-access.sh --env <env> grant <ns> [--logs]` creates
  the RoleBinding(s). The script then verifies the result with 10 impersonated
  `kubectl auth can-i` checks and exits non-zero if any check is unexpected.
- `revoke <ns>` removes both bindings. Revoking is never restricted.

The script refuses (exit 2) and creates nothing when:

- no environment is given
- the namespace is not on the allowlist
- the namespace is a system namespace (`kube-system`, `kube-public`,
  `kube-node-lease`, `debug-system`), even if it is listed
- the current kubeconfig context differs from the allowlist's `context=`.
  This stops a lab allowlist from being used against production.

Re-granting a namespace without `--logs` removes an earlier log grant, so a
log grant never carries over unnoticed.

### 3.3 Ownership

Application namespaces belong to the platform, not to the diagnostic tool.
The lab tenants are declared in kubernetes-in-finance `kubernetes/tenants/`
with:

- Pod Security `restricted` (enforce, warn and audit)
- a ResourceQuota
- a `kif.io/tenant` owner label

Creating a namespace there does not make it diagnosable. That takes a
separate, reviewed change to this repository's allowlist. The two repositories
therefore act as two controls run by two different owners.

### 3.4 Server-side enforcement: `production-debug-access-guard`

The script's allowlist protects only people who use the script. A
ValidatingAdmissionPolicy (`k8s/admission-policy.yaml`) makes the API server
enforce the same boundary for **every** RoleBinding and ClusterRoleBinding
create or update, whether it comes from kubectl, GitOps or automation:

1. A RoleBinding to a production-debug role is admitted only in a namespace
   labelled `production-debug/diagnosable="true"`, and never in a system
   namespace. This applies whoever the subject is.
2. `prod-debug-reader` and `prod-debug-log-reader` are never admitted in a
   ClusterRoleBinding. Only Layer 1 may be cluster-wide.
3. The production-debug identity may be bound only to production-debug
   roles. It is recognised under all three of its RBAC names: as a
   ServiceAccount, as the User `system:serviceaccount:debug-system:prod-debug-sa`,
   and through the Group `system:serviceaccounts:debug-system`. Nobody can
   give it `view`, `edit` or `cluster-admin`.
4. A new production-debug RoleBinding must carry
   `production-debug/expires-at` (RFC 3339 UTC), no more than 24 hours after
   its creation (plus 10 minutes for clock skew).
5. An update cannot change or remove that expiry. Longer access is a new
   grant.

The `prod-debug-grant-reaper` CronJob (`k8s/grant-reaper.yaml`) deletes
grants whose expiry has passed, and fails closed on grants without one. It
runs every 5 minutes with a ClusterRole that can list RoleBindings and
delete only those named `prod-debug-reader` or `prod-debug-log-reader`, so
it can only take access away. `grant --ttl` (default 4h, 5m to 24h) sets the
expiry.

Settings:

- `failurePolicy: Fail`
- `validationActions: [Deny]`
- matches CREATE and UPDATE only, so revoking (DELETE) is never blocked

**Two approvals, two owners.** A grant now needs both:

| Approval | Owner | Enforced by |
|---|---|---|
| Namespace label `production-debug/diagnosable: "true"` | Platform, in kubernetes-in-finance `kubernetes/tenants/` | API server (this policy) and the grant script |
| Namespace in `access/<env>.namespaces` | production-debug maintainers | Grant script |

How it works, how to test it, how to debug it, and rehearsal drills:
[admission-policy-guide.md](admission-policy-guide.md).

### 3.5 Any namespace on demand, and lab break-glass (ADR 009)

**Lab scope.** `access/lab.namespaces` contains `*`: any namespace the
platform has labelled `production-debug/diagnosable=true` may be granted,
several at once (`grant ns1 ns2 ...`, all checked before any is bound). The
label remains a server-side approval. The production allowlist stays
explicit, and a test refuses `*` or `breakglass=` there.

**Break-glass, lab only.** `grant-incident-access.sh --env lab breakglass
--ticket <id> --approved-by <name> [--ttl ≤1h]` binds
`prod-debug-breakglass-reader` (the same rules as `prod-debug-reader`: no logs,
Secrets or ConfigMaps) with one ClusterRoleBinding, `prod-debug-breakglass`,
covering every namespace including `kube-system`.

- **Rule 6** admits it only under that name, only for `prod-debug-sa`, with a
  ticket, an approver who is not the requesting user, and an expiry at most
  1 h after creation (plus 10 min).
- **Rule 7** refuses any update to it.
- **`production-debug-breakglass-gate`**, a second policy, refuses it unless
  the ConfigMap `debug-system/production-debug-breakglass` says
  `enabled: "true"`. That ConfigMap, and the break-glass role, ship only in
  `gitops/clusters/lab/`. The gate matches only that one binding name, so a
  missing parameter in production blocks nothing else.
- The grant reaper deletes the binding once it expires. It may delete only
  that one ClusterRoleBinding.

### 3.6 Worker inspector evidence (ADR 009)

The worker inspector DaemonSet runs alone in `debug-inspector`.
`prod-debug-sa` has a standing RoleBinding there to the namespaced Role
`prod-debug-inspector-reader` (`get`/`list` pods, `get` `pods/log`). It is the
only exception to Rule 3, and it is valid only in that namespace for that
Role. For every other production-debug role, `debug-inspector` is a system
namespace. The grant is standing because it can read nothing but the
inspector's own fixed output: true/false flags and a CA certificate digest. A
deny-all NetworkPolicy covers the namespace.

### 3.7 Incident sessions: the AI's pod and the operator's pod (ADR 010)

An incident session is one incident ID and two pods, opened by
`scripts/incident-session.sh start` with a person's admin credentials:

- **The MCP pod** (`debug-system/prod-debug-mcp`) runs the MCP server as
  `prod-debug-sa`, with exactly the grants above. The server refuses every
  tool call until `PRODUCTION_DEBUG_INCIDENT_ID` is set, logs each call
  (redacted, outcome fields only) and can record its diagnosis to its own
  output directory. It cannot reach the operator pod.
- **The operator pod** (`debug-operator/prod-debug-operator`) is the human's
  console. It is itself unprivileged. For the session it holds a token bound
  by the ClusterRoleBinding `prod-debug-operator` to `cluster-admin`, which
  expires within 4 hours and which the grant reaper deletes. `node-shell`
  creates one privileged pod per call, pinned to a node, without a token,
  deleted on exit.

Two further admission policies hold the shape whoever creates the objects:
`production-debug-operator-access` (rules O1 to O3: only that binding, only
`cluster-admin`, only by a person, with a ticket and expiry, never updated;
node shells never bound) and `production-debug-operator-pods` (rules P1 to
P4: only consoles and node shells in `debug-operator`, with the shapes above;
no ephemeral containers). `scripts/test-operator-guard.sh` proves them with 44
live cases, including that `prod-debug-sa` cannot `exec`, `attach`, create
pods or create tokens in `debug-operator`.

## 4. Threats and controls

| Threat | Control |
|---|---|
| AI assistant reads namespaces unrelated to the incident | Layer 2 bound per namespace; allowlist; `prod-debug-reader` never bound cluster-wide (contract test) |
| Standing read access with no open incident | No RoleBindings shipped (contract test); grant/revoke per incident |
| Credentials or personal data exposed through logs | Logs are Layer 3, granted only with `--logs`; re-grant drops it |
| Configuration secrets exposed through ConfigMaps | ConfigMaps and Secrets are never granted (contract test on every role) |
| Lab allowlist applied to the production cluster | Required `context=` match before any grant |
| Unreviewed growth of diagnosable scope | Allowlist in Git; new namespaces are not diagnosable by default |
| Diagnostic identity changes or executes in workloads | Read verbs only; no exec, attach, port-forward or proxy (contract test) |
| Access checks give false assurance | Subresources checked with `--subresource` (section 5); script and demo fail on unexpected results |
| Someone bypasses the script and binds a debug role by hand or through GitOps | Admission policy Rule 1: unlabelled namespaces denied server-side |
| Debug identity silently given broader roles (`view`, `edit`, `cluster-admin`) | Admission policy Rule 3, covering the ServiceAccount, User and Group forms |
| Workload or log layer bound cluster-wide | Admission policy Rule 2 and the manifest contract test |
| A broken policy expression fails open | `failurePolicy: Fail`; contract test; 45 live cases in CI |
| Break-glass used in production | Allowlist `breakglass=` (script); gate policy with no parameter in production (API server); role ships only in the lab overlay |
| Break-glass left open or quietly extended | Rule 6 (≤1 h expiry), Rule 7 (no updates), grant reaper |
| Break-glass self-approved | Rule 6 and the script compare the approver with the requesting username (a record, not proof: section 7, item 8) |
| Inspector grant used to read other workloads' logs | Inspector alone in `debug-inspector`; Rule 3 exception limited to that Role in that namespace (contract test, live case) |
| AI works without an incident, or chooses its own | MCP tools refuse without `PRODUCTION_DEBUG_INCIDENT_ID`, read only from the server's environment; `incident-session.sh start` refuses without an ID (ADR 010) |
| AI identity reaches the operator's console or its cluster-admin token | No `exec`, `attach`, pod or token creation for `prod-debug-sa` anywhere (live `can-i` cases); the operator pod reads the MCP log, never the reverse |
| Operator grant created by automation, extended, or left open | Rule O1 (a person, ticket, ≤4 h), Rule O2 (no updates), grant reaper, pod deadline |
| Privileged pods in the operator namespace beyond node shells | Rules P1 to P4: consoles unprivileged; node shells tokenless, digest-pinned, node-pinned, ≤1 h; no ephemeral containers |
| Node-shell identity given API access | Rule O3: it is never bound to any role |

## 5. Defect found during verification: `can-i` false assurance

`kubectl auth can-i get pods/log` does **not** check the log subresource. The
`resource/name` form asks whether the identity can get *a pod named `log`*.
The correct form is `kubectl auth can-i get pods --subresource=log`.

Live verification showed `can-i get pods/log` returning `yes` while an actual
log request from the pod was Forbidden. Before this fix, these checks passed
regardless of RBAC:

- the demo's `pods/log`, `pods/exec` and `deployments/scale` checks, which
  are 3 of the 12 checks in its "least-privilege proof"
- the grant script's checks in v0.2.0

The demo's `exec` and `scale` denials happened to be correct, because a pod
named `exec` cannot be created either. They did not prove what they claimed,
though. `demo/run.sh`, the grant script and the README example now pass
`--subresource`, and contract tests assert it.

**Lesson recorded:** a security check that has never been seen to fail proves
nothing. The positive control ("as admin, `can-i create pods
--subresource=exec` → yes") is part of the verification below.

## 6. Verification evidence (2026-11-25)

**HA lab cluster** (kubeadm v1.36.6, 3 control planes, 2 workers, Cilium),
from inside the `production-debug` pod (image `0.2.0`) and by impersonation:

| Check | Result |
|---|---|
| Old `prod-debug-reader-binding` deleted, new manifests applied | Only `prod-debug-cluster-reader` is bound cluster-wide |
| Before grant: `list pods -A`, `configmaps -A`, `secrets -A`, `pods -n kube-system` | Forbidden |
| Before grant: `list nodes`, `list namespaces` | allowed (Layer 1) |
| `grant kif-drill` (not listed) / `--env production` / no `--env` | Refused, exit 2, no binding |
| `--env lab grant app-team-a` | Pods readable; logs Forbidden; `app-team-b` Forbidden |
| `grant app-team-a --logs` | Logs readable |
| Re-grant without `--logs` | Logs Forbidden again |
| `revoke` | All checks `no`; no `production-debug-toolkit` RoleBindings remain |
| Positive control: admin `can-i create pods --subresource=exec` | yes |

**Automated checks:**

- `tests/test_rbac_manifests.py`:
  - **Manifest contract:** read-only verbs; no sensitive resources; logs only
    in Layer 3; only Layer 1 bound cluster-wide; no RoleBindings shipped; the
    two RBAC copies identical.
  - **Allowlist contract:** no system namespaces; `context=` required;
    production list empty.
  - **Script behaviour against a fake kubectl:** grant, logs, re-grant,
    revoke, eight refusal paths that must create nothing, and `--subresource`
    usage.
- kubernetes-in-finance `tests/test_tenant_namespaces.py`: tenants enforce
  `restricted`, have quotas, and run compliant workloads.
- CI runs the corrected demo end to end on kind for every pull request.
- `scripts/test-access-guard.sh` runs 17 live admission cases (all three
  rules, unrelated bindings, existing objects, UPDATE and DELETE) using
  `--dry-run=server`. CI runs them on kind for every pull request.
- On the HA lab cluster (2026-11-25):
  - all 17 cases matched
  - `grant app-team-a --logs`, then reading logs from the pod, then `revoke`,
    all succeeded with the policy active
  - before the platform label was applied, the grant was refused by both the
    script and the API server
  - `status.typeChecking` is empty

**ADR 009 changes, verified on kind** (2026-12-03, Kubernetes v1.37.0,
throwaway cluster. The same suites run on kind in CI on every change, and
from 0.5.0 also against the installed Helm chart):

| Check | Result |
|---|---|
| `scripts/test-access-guard.sh` | 45 of 45 cases matched, including: break-glass denied without the lab switch and with it set to `false`; other ClusterRoleBindings unaffected without the switch; Rule 6 refusals (no ticket, no approver, self-approval, 2 h expiry, other name, other subject, RoleBinding); Rule 7; the inspector exception and its three negative cases |
| `scripts/test-grant-reaper.sh` | Expired RoleBinding and expired break-glass ClusterRoleBinding reaped; unexpired grant kept; reaper RBAC limited to listing bindings and deleting the named ones |
| `grant` with one unlabelled namespace among two | Refused, exit 2, nothing bound |
| `grant team-x team-y --ttl 30m` | Both granted, checks pass, one expiry |
| `breakglass --approved-by` the requester | Refused by the script |
| `breakglass --ticket INC-7 --approved-by second-operator --ttl 20m` | Bound; `kube-system` pods listable through the MCP `k8s_list_pods` tool as `prod-debug-sa`; `k8s_get_pod_logs` there Forbidden |
| MCP `inspect_worker_registry_trust` as `prod-debug-sa` | `status: success` with inspector evidence from `debug-inspector`; `pods/log` in `debug-system` still `no` |

## 7. Residual risks and follow-ups

1. **Resolved by section 3.4, with remaining limits:**
   - A cluster-admin can delete or change the policy. That is now a
     deliberate change to a security control; API audit logging (item 3)
     would record it.
   - Rule 3 does not catch bindings to the broad groups
     `system:serviceaccounts` or `system:authenticated`. Matching them could
     block the API server's reconciliation of built-in bindings such as
     `system:basic-user`. Accepted risk.
   - Admission does not re-check existing objects. Removing the label leaves
     open grants in place, so they must be revoked too.
   - A broken `Fail` policy blocks every RoleBinding and ClusterRoleBinding
     write in the cluster. Policy changes must be tested on kind or with a
     scratch copy first (guide, section 5, item 7).
2. **Resolved: grants expire.** Every grant carries an expiry (default 4 h,
   at most 24 h). Rules 4 and 5 (section 3.4) enforce it, and the grant
   reaper removes it once it passes. Remaining limits: access can outlive its
   expiry by up to about 5 minutes (the reaper interval), or longer if the
   reaper is not running, for example when its image cannot be pulled, so
   watch for failed `prod-debug-grant-reaper` Jobs. Grants made before this
   change have no expiry; the reaper removes them on its first run.
3. **Resolved: API audit trail.** Since 2026-11-28 the kubernetes-in-finance
   control planes log grants, revokes and the diagnostic identity's reads,
   attributed and without Secret bodies (kubernetes-in-finance
   `docs/changes/CHG-2026-11-27-apiserver-audit.md`). Remaining limit: the
   policy is matched before impersonation, so `kubectl --as` reads are not
   logged; test with a real token.
4. **Layer 1 is standing.** Node and namespace objects expose node names,
   addresses, capacity and namespace names cluster-wide. This is accepted,
   because it is needed to triage node pressure before a namespace is known.
5. **Layer 2 still includes some potentially sensitive metadata.** Pod specs
   and environment variables set inline in workload specs are readable once
   Layer 2 is granted. Secrets referenced by name are not readable.
6. **Resolved: the general-purpose debug pod expires on its own.** Like the
   demo pod, `k8s/debug-pod.yaml` sets `activeDeadlineSeconds: 3600`, so a
   forgotten pod and its mounted ServiceAccount token stop after 1 hour; a
   test enforces it. Longer incidents recreate the pod. Since 0.5.2 it is
   applied on demand, not part of the standing install, so no installer
   tries to keep it alive, and `restartPolicy: OnFailure` brings its
   container back within the hour after a container-runtime restart. Remaining limit: the RBAC grant itself still
   lasts until `revoke` (item 2). The standing privileged variant was
   removed in ADR 010; node-level work goes through `node-shell`.
7. **Breaking CLI change.** `grant` requires `--env` since this change. The
   v0.2.0 form (`grant <ns>`) is refused.
8. **Break-glass approval is a record, not proof (ADR 009).** The admission
   guard and the script check that `approved-by` differs from the requesting
   username. With one shared admin identity in the lab, anyone holding it can
   name any approver. Real two-person control needs distinct identities
   (OIDC). The ticket and approver are kept on the binding and in the API
   audit log.
9. **In the lab, the platform label is the only per-namespace approval
   (ADR 009).** With `*` in the lab allowlist, the second approval no longer
   limits which namespaces can be granted. Production keeps both approvals.
10. **The inspector grant is standing (ADR 009).** It is limited to one
    namespace that runs only the inspector. If anything else is ever
    deployed into `debug-inspector`, the diagnostic identity can read its
    logs. A contract test allows only the inspector DaemonSet in
    `worker-inspector.yaml`. Nothing stops a workload being deployed there
    from outside this repository.

11. **The operator pod holds cluster-admin during a session (ADR 010).**
    Anyone who can `exec` into it can use that token; only cluster
    administrators can. It loses its permissions when the binding expires or
    is revoked. The operator identity can also delete the admission policies,
    as any cluster-admin can.
12. **Operator sessions need no second approver (ADR 010).** The operator is
    already an administrator. With a shared lab admin certificate, the
    recorded requester is a credential, not a person; production should use
    OIDC users, and may add an approver requirement to rule O1.
13. **`debug-operator` runs Pod Security `privileged`.** Node shells need it.
    Admission rules P1 to P4 are what limit the namespace; Pod Security warns
    and audits at `restricted`.
14. **Audit coverage depends on the cluster's audit policy.** The incident
    bundle carries the API server's own record of the session, but only what
    the policy records. kubectl 1.30+ sends `exec` as a WebSocket `GET` on
    `pods/exec`; a policy that records writes only misses interactive
    sessions. On a managed control plane, the provider holds the audit log
    and the bundle says so.

## 8. Change history

| Date | Change | Reference |
|---|---|---|
| 2026-11-25 | Cluster-wide ClusterRoleBinding replaced by per-namespace RoleBinding; ConfigMaps removed | PR #13 (`790b9ae`), released in v0.2.0 (`a59c0c1`) |
| 2026-11-25 | Old binding removed from the HA lab cluster; v0.2.0 manifests applied | Operator action, verified as in section 6 |
| 2026-11-25 | Tenant namespaces `app-team-a`, `app-team-b` | kubernetes-in-finance PR #7 |
| 2026-11-25 | Allowlist, log layer, `can-i` subresource fix, this record | PR #15, ADR 008 |
| 2026-11-25 | Admission policy `production-debug-access-guard`, platform approval label, live test script, study guide | PR #16; kubernetes-in-finance PR #8 |
| 2026-11-27 | Debug pod self-expiry (`activeDeadlineSeconds: 3600`) | PR #17 |
| 2026-11-27 | Grant expiry: `--ttl`, admission Rules 4 and 5, grant reaper CronJob | PR #18 |
| 2026-12-03 | Lab `*` allowlist, multi-namespace grants, lab break-glass (Rules 6 and 7, gate policy), worker inspector in `debug-inspector` with a standing read grant; 45 live cases | ADR 009 |
| 2026-12-04 | Incident bundles include the session's Kubernetes API audit events (`collect-audit-log`); operator console egress on default-deny clusters; verified on the KIF HA lab | ADR 010 |
| 2026-12-04 | Incident sessions: MCP pod and operator pod, incident-gated MCP tools with a debug log and `record_diagnosis`, operator grant (rules O1 to O3), operator pod policy (P1 to P4), `node-shell`, privileged variant removed; 44 live cases | ADR 010 |
