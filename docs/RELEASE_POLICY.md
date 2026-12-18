# Release Policy

## Versioning model

This project follows semantic versioning:

- `MAJOR`: backward-incompatible command or behavior changes
- `MINOR`: backward-compatible additions and enhancements
- `PATCH`: backward-compatible fixes and reliability improvements

## Compatibility contract

- Existing script commands and flags should remain stable across patch and minor releases.
- Breaking changes must be introduced only in a major release with explicit migration notes.

## Changelog requirements

Behavior-impacting changes must update `CHANGELOG.md` with:

1. What changed
2. Why it changed
3. Operator impact or migration guidance (if applicable)

## Deprecation policy

- Deprecated flags/commands should remain functional for at least one minor release.
- Deprecations must be documented in `CHANGELOG.md` and in script usage text where applicable.

## Release checklist

1. All CI gates pass (Python lint/tests, shell lint, secret scan, dependency audit, diagnostic image vulnerability scan)
2. `CHANGELOG.md` updated
3. Docs updated for any user-visible behavior
4. Version updated/tagged according to semantic versioning
5. For container releases, verify by digest, for the image and the Helm chart: the signature (`cosign verify`), the build provenance (`gh attestation verify oci://<ref>@<digest> --owner ManuJacks`), and for the image the signed SBOM (`cosign verify-attestation --type cyclonedx`). Releases before 0.5.1 have an attached, unsigned SBOM and no provenance.
6. **Rehearse the exact release before announcing it.** After the tag's image is published, run one incident session on a live cluster with that image, by digest. Use the change's own feature, at realistic timing: for example, the AI calling tools as soon as the session opens. Only then publish the release notes. If the rehearsal fails, cut a patch release and mark the failed release's notes as superseded. This rule comes from the 2026-12-04 postmortem, action 3. It caught a 0.3.0 fault (audit events lost to NUL bytes) and a 0.4.0 fault (SLIs blind to calls made before the first scrape). Both passed CI and release-candidate tests.

## Supply chain controls

- Third-party GitHub Actions in every workflow are pinned to immutable commit SHAs.
- Dependency vulnerability scanning runs in CI on every push via `pip-audit`.
- The diagnostic image is scanned in CI and again before the publish workflow pushes or signs it: trivy 0.68.1 by digest, fixed HIGH and CRITICAL vulnerabilities fail the build. These are the scanner and flags kubernetes-in-finance's admission check uses, so a published image is one that check accepts. From 0.5.3; 0.5.2 and earlier were never scanned and carry many such findings.
- The bundled Go tools are built from source (`docker/build-go-tools.sh`) with the current Go toolchain and patched dependencies, each tag checked against a pinned commit. Their upstream release binaries carried fixed vulnerabilities even at their latest versions. kubectl is built from its published k8s.io modules with upstream's main package. crictl and etcdctl come from checksum-verified upstream releases.
- The container publish workflow signs the published image and the Helm chart (keyless, cosign), attests the image's CycloneDX SBOM as a signed in-toto attestation, and publishes SLSA build provenance for both (`actions/attest-build-provenance`) to the registry and GitHub's attestation store.
- The KPI publishing workflow includes a SHA256 manifest for its KPI output artifacts.
- From 0.5.1. Earlier releases have only the signature and an attached, unsigned SBOM; do not describe those as attested.
- Verify the signature, provenance and SBOM by immutable digest before relying on them.

## Third-party artifact policy

- Runtime binaries extracted from third-party images are **not committed** to this repository.
- Allowed `third_party/` content is limited to metadata and operational evidence:
	- manifest YAML,
	- provenance/readme notes,
	- observed host lists,
	- redacted sample outputs.
- CI enforces this policy by failing if tracked files under `third_party/` include runtime directories (`app/`) or common binary extensions (`.dll`, `.so`, `.dylib`, `.exe`, `.jar`, `.zip`, etc.).
- If source-level review is required, reference the upstream source repository or image digest in documentation instead of committing runtime payloads.

Current verification command for the KPI publishing artifact:

```bash
sha256sum -c kpi-artifacts.sha256
```
