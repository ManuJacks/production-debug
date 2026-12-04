# Worker registry-trust inspector

The worker inspector provides MCP with read-only, structured evidence from the
containerd registry configuration. It does not execute commands through MCP,
open a worker shell, or change node state.

## Deploy

Render and review the manifests before applying them:

```bash
kubectl kustomize gitops/clusters/lab > /tmp/production-debug.yaml   # review
kubectl apply -k gitops/clusters/lab
kubectl -n debug-inspector rollout status daemonset/prod-debug-worker-inspector
```

The inspector runs alone in the `debug-inspector` namespace. The DaemonSet
mounts only `/etc/containerd` read-only, has no host networking, does not
receive a service-account token, drops all Linux capabilities, and uses a
read-only root filesystem. A deny-all NetworkPolicy covers the namespace. Its
output is one JSON evidence record every 30 seconds in the pod logs. The MCP
server reads only the latest bounded log records.

## Access

The diagnostic identity `debug-system:prod-debug-sa` has a standing,
read-only grant in `debug-inspector` only: the Role
`prod-debug-inspector-reader` (`get`/`list` pods, `get` `pods/log`). Because
nothing else runs in that namespace, the grant reaches only the inspector's
output. The admission guard allows this one RoleBinding as the only exception
to its Rule 3 ([ADR 009](adr/009-any-namespace-on-demand-and-lab-breakglass.md)).
No per-incident grant is needed for `inspect_worker_registry_trust`. Do not
deploy anything else into `debug-inspector`.

## MCP call

```json
{
  "name": "inspect_worker_registry_trust",
  "arguments": {
    "node": "tf-ha-worker1",
    "registry": "10.97.0.1:5443"
  }
}
```

The result identifies the inspector pod and reports whether the registry
`hosts.toml`, CA file, and CA reference are present, plus a CA SHA-256 digest.
The digest is evidence only; it is not a secret.

## Demo sequence

1. Run the baseline Jenkins build.
2. Remove registry trust as described in the rehearsal runbook.
3. Use `jenkins_get_job_info`, Kubernetes events, `check_tls_handshake`, and
   `probe_registry_v2` to establish the incident.
4. Wait at least 30 seconds after changing trust (one inspector cycle), then
   call `inspect_worker_registry_trust` for both worker nodes. The expected
   fault evidence is `ca_file_present: false` and
   `ca_reference_present: false`.
5. Restore trust from the operator console of an incident session, with
   `node-shell <node>` ([ADR 010](adr/010-incident-sessions-mcp-pod-and-operator-pod.md)),
   and repeat the inspector calls. Both values should become `true`; the
   Jenkins recovery build is the end-to-end confirmation.

## Rollout requirements

The manifest pins `busybox:1.36.1` to its OCI index digest. CI must verify that
the tag resolves to the pinned digest and must fail on tag-only image
references. The image must also pass the organization's vulnerability and
license scan before promotion. The deployment uses a read-only hostPath by
design; admission review must allow this exact mount only for this named
DaemonSet and reject equivalent mounts on other workloads. Keep the
inspector's node coverage and registry identifiers explicit; do not generalize
this tool into arbitrary host inspection.

Verify the rendered object before deployment:

```bash
kubectl kustomize k8s | rg -A8 'name: prod-debug-worker-inspector'
kubectl auth can-i get pods --subresource=log --as=system:serviceaccount:debug-system:prod-debug-sa -n debug-inspector
kubectl auth can-i get pods --subresource=log --as=system:serviceaccount:debug-system:prod-debug-sa -n debug-system
kubectl auth can-i create pods --as=system:serviceaccount:debug-system:prod-debug-sa -n debug-inspector
```

The first command must show the digest-pinned image. The second must return
`yes`, and the third and fourth `no`. HostPath admission,
image scanning, and signature verification are cluster-policy gates and must
be checked in the target cluster rather than assumed from this repository.
