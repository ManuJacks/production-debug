# Postmortem: silent failures found by rehearsing incident sessions

- **Date:** 2026-12-04 (all times UTC)
- **Status:** Complete. All fixes merged and released. The open actions are listed in [Action items](#action-items).
- **Cluster:** kubernetes-in-finance HA lab: Kubernetes v1.36.6, three control planes, two workers, Cilium default-deny, containerd 2.3.7. Built from [kubernetes-in-finance](https://github.com/ManuJacks/kubernetes-in-finance).
- **Exercise:** the Jenkins registry-trust incident from the launch runbook. It was rehearsed end to end with incident sessions ([ADR 010](../adr/010-incident-sessions-mcp-pod-and-operator-pod.md)) before recording a demo.
- **Format:** blameless. It describes what the systems did and why, not who did what.

## Summary

Incident sessions were built and unit-tested on 2026-12-04, then rehearsed on the HA lab. Four rehearsals (`SIM-20261204-01` to `-04`) and one CI run turned up **seven faults**:

- **One would have blocked the remediation:** the runbook's fix could not have worked on the cluster as built.
- **Three would have made the evidence quietly incomplete.**
- **One made a test unreliable.**
- **Two broke the session itself on a real cluster.**

None caused an outage; the cluster is a lab. The serious risk was to **evidence integrity**. Before the fixes, an incident bundle could say it held the API server's audit events from every control plane while holding about a fifth of them. That bundle would have been presented as a complete record.

One of the faults shipped. **v0.3.0 was released with the audit-log fault (F6) and replaced by v0.3.1 37 minutes later.** That fault came to light only because two independent records of the same session disagreed.

## Impact

| Area | Impact |
|---|---|
| Lab service | None. No workload outside the exercise was affected. |
| Remediation | Before F1 was fixed, the runbook's fix, restoring the CA in containerd's `certs.d`, could not have restored pulls: containerd was not reading `certs.d` at all. |
| Evidence | Bundles `-01` to `-03` are incomplete. `-03` held 50 audit events where the logs held 226, and 4 of the 22 node-shell exec sessions. Only `-04` is complete. |
| Released software | v0.3.0 (19:54 to 20:30): sessions on that version could lose audit events from any control plane whose log contained NUL bytes. |
| CI | One false failure on PR #29. Before the fix, every access-guard run spent 30 s waiting for a check that could never pass. |

## Timeline

Exact times come from GitHub, the evidence bundles and the KIF change record. Times marked ~ come from the working session's log and are accurate to a few minutes.

| Time | Event |
|---|---|
| ~18:12 | First lab rehearsal of incident sessions begins, on a release candidate image. |
| ~19:10 | **F1 found.** The repaired worker still could not pull. containerd 2.x's CRI `config_path` was `''`, so it ignored `/etc/containerd/certs.d/` entirely. Trust had really come from the OS trust store, installed by a hand-deployed DaemonSet in no repository. Fixed on the workers; KIF fix written (later PR #31). |
| ~19:15 | **F2 found.** The operator console could not reach the API server. Cilium's `kif-default-deny` covers every namespace except `kube-system`, and `debug-operator` had no egress. `operator-console-egress` NetworkPolicy added. |
| ~19:18 | **F3 found.** The bundle's audit window, taken from the host clock minus 120 s, took in a test run from before the session. The window now opens 10 s before the session's first object was created, by the API server's own clock. |
| ~19:23 | **F4 found.** Restarting containerd through `node-shell` cut that node shell's own exec stream, and the console's when it shared the node. Pattern adopted: `systemd-run --on-active=3 systemctl restart containerd`. |
| 19:24:31 | Bundle `SIM-20261204-01`. |
| ~19:27 | **F5 found.** The audit events lacked the operator's `kubectl exec` sessions. kubectl 1.30+ opens exec over WebSocket, which the API server audits as `get pods/exec`, and the KIF policy recorded writes only. |
| 19:29:57 | Bundle `SIM-20261204-02`. |
| 19:42–19:45 | KIF CHG-2026-12-04-audit-exec applied: all three API servers restarted one at a time. A test exec at 19:45:14 is recorded as `get pods/exec`. |
| 19:48 / 19:51 | KIF PRs #31 (containerd `certs.d`) and #32 (audit policy) merged. |
| 19:53:58 | production-debug PR #27 merged; tag `v0.3.0` at 19:54. |
| 20:19:56 | Rehearsal `SIM-20261204-03` opens on the released 0.3.0 image (digest `bfe7ec47…`). |
| 20:21:37 | `close` reports "control-plane nodes read: tf-ha-control1 tf-ha-control2 tf-ha-control3", **50 events**. |
| ~20:22 | **F6 found.** The bundle has 22 node-shell logs but only 4 node-shell creations in its audit events. On control1 and control3, `audit.log` held runs of NUL bytes, so GNU grep printed only "binary file matches". The collector received nothing from those nodes and still counted them as read. |
| 20:24 | PR #28 opened, with a test that runs the node script against a file containing NUL bytes. Re-reading the same window with the fix gives **226 events**. |
| 20:30:52 | PR #28 merged; tag `v0.3.1` at 20:30:55. The v0.3.0 release notes now point to it. |
| 20:47:40 | Rehearsal `SIM-20261204-04` opens on 0.3.1 (digest `d012624a…`). |
| 20:49:10 | Bundle `-04`: 137 events from all three control planes; 14 node-shell logs, 14 creations, 14 exec events. **The first complete bundle.** |
| 21:27:49 | **F7 found.** PR #29's CI fails operator-guard cases 2 and 3, which were allowed when they should have been denied. The PR changed no policy. |
| 21:38:57 | PR #29 merged. The operator-guard tests now wait until a known-bad request is refused, and the existing wait in access-guard is fixed. |

## Faults and root causes

### F1. containerd ignored per-registry trust

- **What:** the KIF containerd template left the CRI registry `config_path` unset, so containerd 2.x read nothing from `certs.d`.
- **Why it was not seen:** a DaemonSet deployed by hand, `node-registry-ca-trust`, had put the lab CA into each node's OS trust store. Pulls worked for the wrong reason. Injecting the fault and repairing it both edited `certs.d`, which had no effect either way.
- **Fix:** `config_path = "/etc/containerd/certs.d"` in the KIF template (PR #31). The hand-made DaemonSet and the OS-store CA were removed, so trust now comes only from where the runbook says.

### F2. The operator console had no egress

- **What:** new namespaces under Cilium default-deny get no traffic at all.
- **Fix:** `operator-console-egress` (all egress, no ingress) in both manifest trees. The MCP pod's egress stays narrow.

### F3. The audit window trusted the host clock

- **What:** a 120 s margin for clock difference also took in unrelated events from before the session.
- **Fix:** the window opens 10 s before the session's first object was created, by the API server's own clock. The host clock is used only as a fallback.

### F4. Restarting containerd from a node shell

- **What:** exec streams run through containerd, so restarting it ends the shell that asked for the restart.
- **Fix:** delay the restart with `systemd-run`, which lets the command return first. The console reattaches to its tmux session. This is documented in ADR 010 and the runbook.

### F5. The audit policy recorded writes only

- **What:** WebSocket exec arrives as a `get` on `pods/exec`, so a policy that records writes misses every interactive session. The operator identity's reads went unrecorded too.
- **Fix:** KIF CHG-2026-12-04-audit-exec (PR #32), which records `pods/exec`, `attach` and `portforward` whatever the verb, and everything the operator identity does.

### F6. Audit logs with NUL bytes read as empty (shipped in v0.3.0)

- **What:** a node that stops while the API server is writing can leave NUL runs in `audit.log`. GNU grep then treats the whole file as binary: it prints no matching lines and exits 0.
- **Why it shipped:**
  - **Success was inferred from the exit code, not from the data.** grep exit 0 meant "read", whatever arrived.
  - **The tests never ran the code that failed.** The fake `node-shell` returned fixture lines without executing the node script, so the grep inside it was never tested.
  - **The release came before a full rehearsal on the release build.** The earlier lab runs used a release candidate, and their bundles were already incomplete in the same way: `-01` has 26 node-shell logs but only 11 node-shell creations in its audit events, and `-02` has 4 against 2. Nobody had cross-checked them.
- **How it was found:** two independent records disagreed. The operator pod's node-shell logs counted 22 sessions; the API server's audit events showed 4.
- **Fix:** strip NULs and grep with `-a` (PR #28). `summary.txt` now gives each node's candidate line count, so an empty node is visible. A test runs the real node script against a file containing NUL bytes.

### F7. A policy-readiness wait that could never succeed

- **What:**
  - CI applied the admission policies and tested them about a second later, before the API server enforced them. That is a race.
  - `test-access-guard.sh` already had a wait for this, but under `set -o pipefail` the denied `kubectl` failed the `kubectl … | grep -q` pipeline. The pipe failed exactly when the policy worked, so the wait always ran its full 30 s.
  - The new operator-guard suite had no wait at all.
- **Fix:** both scripts capture the output, then check it (PR #29). The access-guard suite went from 42 s to 10.5 s. CI now shows the race directly: "production-debug-operator-access enforced after 2s".

## What went well

- **Rehearsing on a real cluster before recording.** Five of the seven faults cannot appear on kind or in unit tests; they need real containerd, Cilium and HA control planes.
- **Independent records of the same session.** The operator's logs and the API server's audit events are written by different systems. The disagreement between them is what found F6.
- **Change records for the cluster.** Both KIF fixes went through a CHG record, CI and a merge, so a re-run of Ansible keeps them rather than undoing them.
- **Fast correction.** From finding F6 to a signed, verified v0.3.1: 9 minutes.

## What went wrong

- **Silent success.** F1, F6 and F7 all looked healthy: pulls worked, nodes were "read", the probe "waited". Each one reported success without checking the result it was supposed to produce.
- **The test double hid the code under test.** The fake node-shell made the collector's tests fast, but it skipped the one part that ran on the node.
- **Hand-made lab state.** A DaemonSet that existed in no repository changed how the cluster behaved and hid F1.
- **Release order.** 0.3.0 was tagged before a full rehearsal on the release build.

## Where we got lucky

The difference between the logs and the audit events (F6) was noticed by a person comparing counts. No check would have caught it. Had the bundle been shown as recorded, it would have looked complete. Action 1 turns that comparison into a check.

## Action items

| # | Action | Type | Status |
|---|---|---|---|
| 1 | At `close`, compare the node-shell logs with the audit events' node-shell exec sessions, and record any mismatch in `session.json`. | Detect | Done in 0.4.2 (`evidence_completeness`). Run against this postmortem's bundles, it marks `-01`, `-02` and `-03` incomplete and `-04` complete |
| 2 | Tool-call and session metrics, an SLO for the MCP server, and alerts, including a session nearing its deadline without `close` | Detect | Done in 0.4.0 and 0.4.1 ([SLO.md](../SLO.md)). The deadline page was tested end to end through ntfy on 2026-12-05 |
| 3 | Rehearse on the exact release build (tag, digest) before announcing a release, and add it to `RELEASE_POLICY.md` | Prevent | Done. Practised from 0.4.0, where it caught the SLIs missing calls made before the first scrape (fixed in 0.4.1). Now step 6 of the release checklist |
| 4 | Tests that run node-side scripts for real against fixture files, not only through fakes | Prevent | Done for `collect-audit-log` (PR #28) |
| 5 | Remove hand-made lab state; everything the lab runs comes from a repository | Prevent | Done (DaemonSet removed, PR #31) |
| 6 | Sign incident bundles (Vault transit proposed), so a bundle cannot be altered after `close` | Integrity | Open: needs a key-custody decision |
| 7 | The KIF audit policy records exec over WebSocket and the operator identity | Fix | Done (KIF PR #32) |
| 8 | Wait for policies to take effect in the live policy tests | Fix | Done (PR #29) |

## Lessons

1. **Check the result, not the exit code.** "The command succeeded" is not "the data arrived". Count what came back, compare it with an independent source, and say so in the output.
2. **Rehearse the real thing.** Unit tests and kind proved the design; only the HA lab showed how it behaves on real containerd, Cilium and three control planes.
3. **Keep two records of anything you will rely on.** One record says what it says. Two records written by different systems can disagree, and that disagreement is the cheapest test of completeness there is.
