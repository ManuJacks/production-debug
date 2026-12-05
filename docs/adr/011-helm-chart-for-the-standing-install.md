# ADR 011: A Helm chart for the standing install, generated from gitops/

- Status: Accepted
- Date: 2026-12-05
- Deciders: Maintainers
- Technical area: packaging, release, safety
- Builds on: [ADR 009](009-any-namespace-on-demand-and-lab-breakglass.md), [ADR 010](010-incident-sessions-mcp-pod-and-operator-pod.md)

## Context

production-debug installs with `kubectl apply -k gitops/clusters/<env>`.
That works, but:

- **Upgrades leave objects behind.** `kubectl apply` does not delete objects a
  new version dropped: the 0.2.0 upgrade needed a manual `kubectl delete
  clusterrolebinding`. Nothing removes the install as a whole.
- **Most people expect `helm install`** from a signed OCI chart.

A chart also brings risks that a plain kustomize install does not have:

1. **Values that weaken guardrails.** A value for an admission rule or an
   RBAC verb lets anyone switch protection off in a values file.
2. **Per-incident objects in a release.** If Helm owned grants, sessions or
   node shells, an upgrade could delete an open incident's access, or
   revive an expired grant.
3. **Lab break-glass in production.**
4. **An uninstall during an incident** would delete the session's pods, and
   the evidence with them.
5. **Two copies drifting apart:** the chart and `gitops/`, which Flux
   applies.

## Decision

1. **The chart is generated from `gitops/`.** `scripts/build-helm-chart.py`
   turns the kustomize manifests into `charts/production-debug/templates`.
   A test fails if the templates are stale. Another renders the chart for lab
   and production and requires the same objects as `kubectl kustomize`.
   CEL whitespace is the only allowed difference, because kustomize
   re-folds YAML blocks. There is one source, so there is nothing to drift.
2. **Only safe settings are values:** the image (repository, tag, digest),
   the grant reaper's schedule, `environment`, and the lab-only switches
   `breakglass.enabled` and `labEgress`. The admission policies, RBAC verbs
   and network policies are copied unchanged. The values schema refuses
   unknown keys, so a value cannot be invented to switch a policy off.
3. **Production refuses lab settings.** With `environment: production`, the
   chart fails to render if break-glass or the lab egress is enabled.
4. **The standing install only.** Namespaces, identities, roles, admission
   policies, network policies, the grant reaper and the worker inspector
   (the debug pod left the standing install in 0.5.2: see the amendment
   below). Incident sessions, grants, the operator binding and node shells
   stay with the scripts, which create and expire them.
5. **Uninstall never deletes a session.** `debug-system` and `debug-operator`
   carry `helm.sh/resource-policy: keep`. Delete them by hand once no
   session is open. The release must live outside the namespaces it
   creates; the chart refuses those, and `kube-system` is the documented
   choice.
6. **Released like the image.** On a version tag, the release workflow
   pushes the chart to `oci://ghcr.io/manujacks/charts/production-debug`
   and signs it keylessly with cosign. The chart version must equal the tag.
7. **Tested on a live cluster in CI.** A kind job installs the chart with lab
   values and runs the live admission suites, then upgrades and uninstalls
   it. The suites are the access guard, the operator guard and the grant
   reaper. CI then checks that no cluster-wide object is left behind.
   `helm test` is not used. The suites need a person's cluster-admin
   credentials, which a test pod would have to hold.

## Consequences

- **Two install routes, one source.** `gitops/` (kustomize) and the chart
  render the same objects. On the KIF lab the second route was removed on
  2026-12-05 (amendment below).
- **Moving an existing install to Helm** means adopting objects that
  `kubectl apply` created. Helm refuses to take over objects it does not
  own, so the move must be planned. The chart README describes it.
- **The CEL normalization in the drift test** is the one place where the
  comparison is not byte-for-byte. It applies only to `expression` fields.

## Amendment, 2026-12-05: Flux installs the chart on the KIF lab

This ADR said Flux applied `gitops/` on the lab. That was wrong: KIF's Flux
never managed production-debug, which was applied by hand with
`kubectl apply -k gitops/clusters/lab`. That left drift and a dead standing
pod that nobody saw.

Since kubernetes-in-finance CHG-2026-12-05-flux-production-debug, Flux's
helm-controller installs this chart on the lab:

- an `OCIRepository` pins the chart by digest and fetches it only if this
  repository's release workflow signed it on a version tag (a wrong
  identity was shown to be refused);
- a `HelmRelease` installs it into `kube-system` with the lab values and the
  image by digest, with drift detection (a hand edit was put back);
- the 35 objects already on the lab were adopted in place, by labelling and
  annotating them for the release first, as the chart README describes.

A release reaches the lab as a KIF pull request that changes the two
digests. `kubectl apply -k gitops/clusters/lab` is no longer used there.

## Amendment, 2026-12-05: the debug pod is not part of the chart (0.5.2)

The chart rendered the general-purpose debug pod, a bare pod with
`activeDeadlineSeconds: 3600` (ADR-SEC-001). Nothing recreates a bare pod,
so an hour after every install it was dead. Helm's install then timed out
waiting for it, and Flux reported the release Ready over it; on the KIF lab
both happened on 2026-12-05. A hand-recreated pod with a different spec
also stopped the release reconciling, because a pod's spec cannot be
patched. The pod's expiry is a security control and stays. The pod leaves
the standing install instead: `gitops/base`, the `k8s/` kustomization and
the chart no longer include it, `k8s/debug-pod.yaml` is applied on demand,
and a test refuses a bare Pod in either install. Its restart policy is now
`OnFailure`, so a container-runtime restart no longer ends it early.
