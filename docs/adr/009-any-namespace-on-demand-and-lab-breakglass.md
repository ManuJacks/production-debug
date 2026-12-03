# ADR 009: Any namespace on demand, lab break-glass, and an isolated inspector

- Status: Accepted
- Date: 2026-12-03
- Deciders: Maintainers
- Technical area: safety, operations
- Amends: [ADR 008](008-allowlisted-just-in-time-diagnostic-access.md) (lab scope only)
- Security record: [ADR-SEC-001](../security/ADR-SEC-001-diagnostic-access-model.md) sections 3.5 and 3.6

## Context

The diagnostic identity (`debug-system:prod-debug-sa`) may need to read any
namespace at some point, depending on the fault being investigated. Three
gaps showed this in practice, while rehearsing the Jenkins registry-trust
incident on the lab:

1. The incident namespace (`kif-jenkins-throwaway`) was not on the lab
   allowlist, so `k8s_get_events` and `k8s_describe_pod` were Forbidden.
2. The worker inspector ran in `debug-system`, where the admission guard
   refuses every production-debug grant. `inspect_worker_registry_trust` could
   not work under the diagnostic identity at all.
3. Faults in DNS, the CNI or other platform components live in
   `kube-system`, which can never be granted.

Standing cluster-wide read was rejected. `get pods` returns environment
variables written inline in pod specs, which often hold credentials. A token
in a pod used by an AI client is a likely target. And cluster-wide read is
what v0.2.0 removed on purpose (ADR-SEC-001 section 2).

## Decision

**1. Lab: any namespace the platform has labelled, on demand.**
`access/lab.namespaces` may contain `*`, meaning any namespace. The
namespace must still carry `production-debug/diagnosable=true`, set by the
platform. The admission guard checks that label server-side. System
namespaces are still refused. In the lab, the platform label is the single
approval for each namespace. The production allowlist stays explicit and
empty, and a test fails if it ever gains `*`.

**2. Several namespaces in one grant.** `grant`, `revoke` and `check` take
several namespaces. Every namespace is checked before anything is bound, so
one refusal grants nothing. Each grant still expires (default 4 h, at most
24 h), and logs still need `--logs`.

**3. Lab break-glass, which also covers `kube-system`.** For an incident whose
scope is unknown:

```bash
scripts/grant-incident-access.sh --env lab breakglass \
    --ticket <id> --approved-by <second operator> [--ttl 30m]
```

It binds `prod-debug-breakglass-reader` cluster-wide, `kube-system` included.
That role has the same rules as `prod-debug-reader`: workload metadata only,
no logs, no Secrets, no ConfigMaps, no write verbs. Its controls:

| Control | Where |
|---|---|
| Only the binding `prod-debug-breakglass`, only for `prod-debug-sa` | Admission Rule 6 |
| Needs `production-debug/ticket` and `production-debug/approved-by`, and the approver must not be the requesting user | Admission Rule 6; script (`kubectl auth whoami`) |
| Expires at most 1 h after creation (plus 10 min for clock skew) | Admission Rule 6; script `--ttl` 5m..1h |
| Cannot be changed once made; a longer break-glass is a new one | Admission Rule 7 |
| Deleted when it expires | Grant reaper, which can delete only that one ClusterRoleBinding |
| Lab only | `breakglass=enabled` in the allowlist (script); the `production-debug-breakglass-gate` policy, which refuses the binding unless the lab switch ConfigMap exists; the role and switch ship only in `gitops/clusters/lab/` |

The gate policy matches only the binding name `prod-debug-breakglass`. When
its parameter ConfigMap is missing (production), it denies that binding and
nothing else. A live test proves other ClusterRoleBindings still work.

**4. The worker inspector gets its own namespace and a standing grant.** The
inspector moves to `debug-inspector`, a namespace that holds nothing else.
`prod-debug-sa` gets a namespaced Role there: `get`/`list` pods and `get`
`pods/log`. This is a standing grant, like Layer 1. It is not
just-in-time, because the only thing it can read is the inspector's fixed
output: true/false flags and a CA certificate digest, with no secrets and no
tenant data. The admission guard allows this one RoleBinding as the only
exception to Rule 3. It treats `debug-inspector` as a system namespace for
every other production-debug role. A deny-all NetworkPolicy isolates the
inspector.

## Consequences

- The AI can be given read access to any lab namespace within a minute,
  including `kube-system` through break-glass, and nothing is standing except
  Layer 1 and the inspector evidence.
- In the lab, the allowlist no longer limits scope by itself; the platform
  label does. That is the price of "any namespace". Production keeps both
  approvals.
- The approver annotation is a record, not proof. In a lab with a single
  admin identity, the script and the API server can only check that the
  approver's name differs from the requester's username. Real two-person
  control needs distinct identities, such as OIDC users.
- Break-glass reads appear in the API audit log under the diagnostic
  identity, like any other grant (ADR-SEC-001 section 7, item 3).
- The lab is now applied with `kubectl apply -k gitops/clusters/lab`.
  `kubectl apply -k k8s` still works but has no break-glass.
- `gitops/base` now carries its own copy of `worker-inspector.yaml`, with a
  test that it equals `k8s/`. Before, it referenced `../../k8s/`, which
  `kubectl kustomize` refuses.
