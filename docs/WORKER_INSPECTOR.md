# Worker registry-trust inspector

The worker inspector provides MCP with read-only, structured evidence from the
containerd registry configuration. It does not execute commands through MCP,
open a worker shell, or change node state.

## Deploy

Render and review the manifests before applying them:

```bash
kubectl kustomize k8s > /tmp/production-debug.yaml
kubectl apply -k k8s
kubectl -n debug-system rollout status daemonset/prod-debug-worker-inspector
```

The DaemonSet mounts only `/etc/containerd` read-only, has no host networking,
does not receive a service-account token, drops all Linux capabilities, and
uses a read-only root filesystem. Its output is periodic JSON evidence in pod
logs. The MCP server reads only the latest bounded log records.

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
4. Call `inspect_worker_registry_trust` for both worker nodes. The expected
   fault evidence is `ca_file_present: false` and
   `ca_reference_present: false`.
5. Restore trust manually and repeat the inspector calls. Both values should
   become `true`; the Jenkins recovery build is the end-to-end confirmation.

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
kubectl auth can-i get pods --as=system:serviceaccount:debug-system:prod-debug-sa -n debug-system
kubectl auth can-i create pods --as=system:serviceaccount:debug-system:prod-debug-sa -n debug-system
```

The first command must show the digest-pinned image. The second may be needed
by the existing MCP identity; the third must return `no`. HostPath admission,
image scanning, and signature verification are cluster-policy gates and must
be checked in the target cluster rather than assumed from this repository.
