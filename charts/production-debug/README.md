# production-debug Helm chart

The standing install of [production-debug](https://github.com/ManuJacks/production-debug):
namespaces, identities, roles, admission policies, network policies, the
grant reaper, the debug pod and the worker inspector. Incident sessions are
opened and closed by `scripts/incident-session.sh`, never by Helm
([ADR 011](https://github.com/ManuJacks/production-debug/blob/main/docs/adr/011-helm-chart-for-the-standing-install.md)).

The templates are generated from the repository's `gitops/` manifests, and a
test keeps the rendered chart identical to `kubectl kustomize`.

## Install

```bash
# Verify the chart's signature first:
cosign verify ghcr.io/manujacks/charts/production-debug:<version> \
  --certificate-identity 'https://github.com/ManuJacks/production-debug/.github/workflows/publish-container.yml@refs/tags/v<version>' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com

# Production: pin the image by the digest in the release notes.
helm install production-debug oci://ghcr.io/manujacks/charts/production-debug \
  --version <version> --namespace kube-system \
  --set image.digest=sha256:<digest from the release notes>

# Lab: break-glass (ADR 009) and the lab egress.
helm install production-debug oci://ghcr.io/manujacks/charts/production-debug \
  --version <version> --namespace kube-system \
  --set environment=lab --set breakglass.enabled=true --set labEgress.enabled=true
```

Install the release in `kube-system` (or any namespace the chart does not
create). The chart refuses `debug-system`, `debug-operator` and
`debug-inspector`.

## Values

| Value | Default | |
|---|---|---|
| `environment` | `production` | `lab` or `production`. Production refuses the two lab switches |
| `image.repository` | `ghcr.io/manujacks/production-debug` | |
| `image.tag` | the chart's appVersion | |
| `image.digest` | empty | `sha256:…`; set it in production |
| `grantReaper.schedule` | `*/5 * * * *` | How often expired incident grants are removed |
| `breakglass.enabled` | `false` | Lab only |
| `labEgress.enabled`, `labEgress.cidr` | `false`, `10.97.0.1/32` | Lab only: the MCP pod's egress to the lab's Jenkins (8080) and registry (5443) |

There are no values for the admission policies, RBAC verbs or network
policies, by design. The values schema refuses unknown keys.

## Upgrade and uninstall

- **Upgrade:** `helm upgrade` removes objects a new version drops.
- **Uninstall:** `helm uninstall` removes everything except the
  `debug-system` and `debug-operator` namespaces, which are kept so an open
  incident session's pods and evidence are never deleted with the release.
  Close every session, then delete them yourself.

## Moving from `kubectl apply -k`

Helm will not take over objects it did not create. Either install into a
fresh cluster, or, between incidents, delete the kustomize install
(`kubectl delete -k gitops/clusters/<env>`) and then install the chart.
Check first that no session is open: `scripts/incident-session.sh status`.
