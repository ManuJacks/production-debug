# Engineering Decisions and Tradeoffs

This document records the decisions that matter most when operating `production-debug` in a real incident. It is intentionally concise: the goal is to make the security boundary, operational assumptions, and future direction reviewable by someone who did not build the system.

## Threat model

The diagnostic pod is treated as sensitive infrastructure. It can observe cluster state, read workload logs, inspect network traffic, and access cloud metadata endpoints. The default workflow therefore assumes:

- responders are authenticated and authorized by the deploying organization;
- the pod may see confidential incident data;
- incident bundles are untrusted until reviewed and verified;
- a diagnostic tool must not mutate workloads by default;
- elevated node inspection is an exceptional, separately approved workflow.

This project does not provide authorization, immutable evidence storage, or complete secret detection. Those controls remain deployment responsibilities.

## Default versus elevated capabilities

The standard pod, the AI's MCP pod and the operator's console all run as UID 10001, disable privilege escalation, use RuntimeDefault seccomp, drop all Linux capabilities, and use a read-only root filesystem. `/tmp` and `/tmp/incident-bundle` are the only writable locations. Packet capture with elevated capabilities and node or process inspection are not available in any of them.

Node-level work is a human operator's, in an incident session ([ADR 010](adr/010-incident-sessions-mcp-pod-and-operator-pod.md)): `node-shell <node>` creates one privileged pod per call, pinned to the node, without a ServiceAccount token, with a digest-pinned image, deleted when the shell ends. There is no standing privileged pod. The earlier privileged manifest ran as the AI's diagnostic identity and was removed.

## Why the operator is not limited

The operator in an incident session gets cluster-admin, for the session only (at most 4 hours). The operator is normally a cluster administrator already; restricting them during an incident slows recovery without protecting anything. What the design protects instead is the boundary between the AI and the human (separate pods, separate identities; the AI's identity cannot `exec`, create pods or create tokens anywhere) and the record of what each did (the AI's debug log and diagnoses, the operator's history and session logs, bundled and verified at close). Admission policies make the operator's grant expire, require that a person created it, and fix the shape of the pods in the operator namespace.

## Why access is granted per incident namespace

Earlier releases bound a read-only ClusterRole with a ClusterRoleBinding, on the grounds that responders compare state across the cluster and an emergency grant would be less auditable than a declared role. In practice that gave the diagnostic identity standing read access to every namespace, including ConfigMaps, whether or not an incident was open. Read-only is not harmless.

The default is now namespace-scoped. `prod-debug-reader` is a ClusterRole used as a template and bound with a RoleBinding in the incident namespace only (`scripts/grant-incident-access.sh grant <ns>`), and the binding is removed when the incident closes. The grant is still declared in Git and auditable: it is one well-known role, one well-known binding name, and the script checks the result with `kubectl auth can-i`. The only standing cluster-wide grant is read access to `nodes` and `namespaces`, which are cluster-scoped and needed to triage node pressure before a namespace is known. Secrets, ConfigMaps, `pods/exec` and write verbs are never granted.

Since ADR 008, only namespaces in the environment's allowlist (`access/<env>.namespaces`) can be granted, and container logs are a separate role granted only with `--logs`. Cross-namespace investigations bind the same role into each affected, allowlisted namespace. Since ADR 009, the lab allows any namespace the platform has labelled, several per grant, and has a cluster-wide break-glass grant: one hour, metadata only, with a ticket and a second approver, enforced by the API server and unavailable in production.

## Release and rollback policy

Manifests reference a release tag rather than `latest`; the GitOps overlay supplies the version used by a cluster. Production deployments should promote an immutable digest alongside the tag, record the change in the changelog, and retain the previous digest for rollback.

## Evidence handling

Bundle sanitization is best-effort pattern matching. Verification rejects known sensitive filenames and recognized credential patterns, computes per-file SHA-256 digests, and creates a deterministic bundle fingerprint. Verification is a gate for review, not proof that a bundle contains no secrets. Bundles must still be manually reviewed before sharing.

## Next hardening steps

1. Promote image digests in GitOps environments and verify signatures before deployment. The Helm chart takes `image.digest`, and its signature can be verified like the image's.
2. Add adversarial archive tests for links, duplicate entries, oversized payloads, and existing extraction directories.
3. Measure handoff completeness in game-day exercises. Time to diagnosis and time to recover are measured from 0.4.2 ([incident-timings.md](incident-timings.md)).
4. Sign incident bundles, so a bundle and its close-time fingerprint cannot both be rewritten (postmortem 2026-12-04, action 6).
