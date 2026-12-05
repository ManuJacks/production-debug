# Field report: the first timed rehearsal, and what MTTR shows

- **Date:** 2026-12-05 (UTC)
- **Cluster:** kubernetes-in-finance HA lab, as in the [2026-12-04 postmortem](2026-12-04-incident-session-rehearsal-postmortem.md)
- **Exercise:** the Jenkins registry-trust incident from the launch runbook. The registry CA was removed from both workers, and Jenkins agent pods could not pull their image.
- **Image:** a 0.4.2 release candidate (incident timings and the evidence check at `close`)
- **Bundle:** `SIM-20261205-07-20261205T050508Z.tar.gz`, fingerprint `a089cb6488216927…`. `close` found the evidence complete.

## Purpose

Measure an incident end to end for the first time. The 2026-12-04 rehearsals
recorded no detection or recovery times, so they show how fast the session
went, not how long the incident lasted.

## Timeline (UTC)

| Time | Event | Source |
|---|---|---|
| 04:52:49 | Baseline build #14 succeeds | Jenkins |
| 04:53:01 | Fault injected on both workers | host, `multipass exec` |
| 04:53:33 | Build #15 starts; its agent pod gets `ErrImagePull` | Jenkins, kubectl |
| 04:54:17 | `KubeContainerImagePullFailing` pending (`for: 5m`) | Prometheus |
| **04:54:41** | **Build #15 aborted; Jenkins deletes the agent pod. The alert can no longer fire. Detected: the failure is visible to whoever started the build** | Jenkins |
| 05:03:44 | Incident session opened | `session.json` |
| 05:03:51 | The AI's first tool call | MCP debug log |
| 05:03:52 | The AI's diagnosis: the workers lack the registry CA | `diagnoses.jsonl` |
| 05:04:03 | The operator's first command: confirms `x509` on both workers | bash history |
| 05:04:22 | CA restored on both workers; containerd restarting | bash history |
| **05:04:54** | **Build #16 succeeds: service recovered** | Jenkins |
| 05:05:08 | Session closed; bundle verified; evidence complete | `session.json` |

## Timings

From `python3 -m production_debug.incident_timings` on the bundle:

| Measure | Value |
|---|---|
| Time to engage (detected → session) | 9m03s |
| Time to AI diagnosis (session → diagnosis) | 8 s |
| Time to the operator's first command | 19 s |
| **Time to recover (detected → recovered)** | **10m13s** |
| Session open → service restored | 1m10s |

Not in the bundle: the fault was injected 1m40s before it was visible.

## Findings

1. **Nothing detects this incident.** `KubeContainerImagePullFailing` went
   pending 44 s after the pull failed. Jenkins aborted the build and deleted
   the agent pod 24 s later, so the alert's 5 minutes never passed. No alert
   watches build results. In this scenario, someone learns of the incident
   when their build fails, or when they notice it has.
2. **The time to recover is almost all before engagement.** Once the session
   opened, the AI and the operator restored service in 70 s. Of the
   10m13s, 9m03s passed before anyone engaged. Here that was the time spent
   confirming finding 1. In a real incident it is however long it takes a
   person to notice, because nothing pages.
3. **Restarting containerd on the operator pod's own node ends the console
   session**, as `node-shell` documents. The verification command did not
   run, and had to be run again. It cost about 15 s here, and could confuse
   someone under pressure.
4. **The evidence check works on live evidence.** It matched all 14 of the
   operator's node-shell sessions to their audit events, counted the
   collector's 3 separately, and confirmed all three control planes.

## Actions

| # | Action | Status |
|---|---|---|
| 1 | Detect failing CI builds directly: an alert on Jenkins build results (the Jenkins Prometheus plugin), or on agent pods that fail to pull, keyed to events rather than to a pod that lives for one minute. A kubernetes-in-finance change. | Done the same day: [CHG-2026-12-05-ci-detection](https://github.com/ManuJacks/kubernetes-in-finance/blob/main/docs/changes/CHG-2026-12-05-ci-detection.md). See [Follow-up](#follow-up-the-same-rehearsal-with-detection) |
| 2 | Record the detection source with the time (`close --detected-by`), so time to engage can be split into detection and response. | Open |
| 3 | In the runbook, verify from a node other than the operator pod's own after restarting containerd, or wait for the console to reconnect. | Open |

MTTR is one sample. It will become meaningful as real incidents and further
rehearsals are closed with their times. Keep rehearsal bundles apart from
real incidents when you measure them ([incident-timings.md](../incident-timings.md)).

## Follow-up: the same rehearsal, with detection

kubernetes-in-finance added `CIBuildFailing` (Jenkins build results) and
`KubeShortLivedPodImagePullFailed` (pods that failed to pull and are gone),
both tickets. The same fault was then injected the same way, on the
released 0.4.2 image (`SIM-20261205-09`):

| | Before (`-07`) | After (`-09`) |
|---|---|---|
| Detected by | nobody: the aborted build stood in for a person noticing | both alerts, at 05:48:24 |
| Fault → detected | no alert in 10 minutes | 2m24s (57 s after the build aborted) |
| Detected → session open | 9m03s | 44 s |
| **Detected → recovered** | **10m13s** | **1m41s** |
| **Fault → recovered** | **11m53s** | **4m05s** |

The ticket reached ntfy 32 s after the alerts fired. Fault → recovered is the
fairest comparison, because both runs start from the same injected fault.
The response after the notification was scripted, so `-09`'s 44 s is not a
person's reaction time. The fix proves the detection: from nothing to a
notification 2m56s after the fault.

