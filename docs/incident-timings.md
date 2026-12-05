# Incident timings and MTTR

How long an incident took, phase by phase, measured from incident-session
bundles. This answers what the SLOs in [SLO.md](SLO.md) cannot. The SLOs say
whether the AI's tools worked. Timings say whether the incident got shorter.

## Milestones

Every time comes from the bundle's evidence. None is inferred.

| Milestone | Source in the bundle |
|---|---|
| `detected_at` | `session.json`, stated by the closer with `close --detected-at`: when the alert fired, or when someone reported the problem |
| `session_started` | `session.json`, set by `start` |
| `first_ai_call` | the first `tool_call` in `mcp/debug.log` |
| `first_diagnosis` | the first `record_diagnosis` in `mcp/diagnoses.jsonl` |
| `first_operator_command` | the first timestamped command in the operator's `bash_history` |
| `recovered_at` | `session.json`, stated by the closer with `close --recovered-at`: when the service worked again, checked, not when the fix was typed |
| `closed_at` | `session.json`, set by `close` |

`detected_at` and `recovered_at` are a person's statement, because only the
person knows when the alert fired and when they confirmed recovery. They go
into the bundle at `close`, beside the evidence they can be checked against:
the operator's commands and the audit events.

## Durations

| Duration | From → to | What a long one means |
|---|---|---|
| `time_to_engage` | detected → session started | Paging, or starting a session, is slow |
| `time_to_ai_diagnosis` | session started → first diagnosis | The AI is slow to an opinion, or has not been asked |
| `time_to_operator_command` | session started → first operator command | The operator waits, for the AI or for access |
| `time_to_recover` | detected → recovered | The incident itself |
| `session_length` | session started → closed | Includes collecting evidence after recovery |

**MTTR** is the mean of `time_to_recover` over the incidents that record it.
The median is reported too: with few incidents, one long one moves the mean.

## Use

```bash
# At the end of an incident:
scripts/incident-session.sh close --out <dir> \
    --detected-at 2026-12-05T04:39:53Z --recovered-at now

# Over any set of bundles:
python3 -m production_debug.incident_timings <dir>/SIM-*.tar.gz
python3 -m production_debug.incident_timings <dir>/*.tar.gz --format json
```

Run it from the repository root. It needs only the standard library.

For a bundle closed without the two times, `--times times.csv` can supply
them (`incident_id,detected_at,recovered_at`). They fill gaps only, never
override the bundle, and every one is flagged in the output.

## Trust

- **Verification first.** Each bundle is verified, as for an incident
  record. An unsafe bundle is refused.
- **Unchanged since close.** `close` records each bundle's fingerprint, in
  the operator pod, in `<bundle>.verification.json` beside it. A bundle whose
  fingerprint differs is refused. A bundle without that record is reported as
  unchecked.
- **Limit.** Someone who rewrites both the bundle and its record is not
  detected. Signing bundles closes that gap (the 2026-12-04 postmortem's
  action 6).
- **Negative durations** (for example, recovery before detection) are
  reported and left out of the summary.

## Known limits

- **Rehearsals are not incidents.** In a rehearsal the fault is injected on
  purpose. Measure them to see the response improve, but keep them apart
  from real incidents: pass only one kind of bundle in each run.
- **Detection starts at the alert, not at the fault.** Time from the fault
  to the alert (time to detect) is not in the bundle. In a rehearsal it is
  the injection time; record it in the field report.
- **Bundles before 0.4.2** have no `detected_at` or `recovered_at`. The tool
  shows the phases they do prove and reports the gap.
