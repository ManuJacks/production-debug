# Incident Game-Day Checklist

Use this checklist to run repeatable quarterly exercises and assess whether procedures and tools support a clear, transferable response. Exercise results are not by themselves proof of production readiness or real-world impact.

## Purpose

- Rehearse the shared tmux incident workflow under stress-like conditions.
- Validate that key runbooks and support scripts still work end to end.
- Capture measurable before/after evidence for operational outcomes.
- Practice blameless firefighting, explicit stop conditions, and responder handoffs.

## Cadence and ownership

- Frequency: quarterly (minimum).
- Owner: platform incident tooling owner.
- Required participants: incident commander, primary operator, secondary responder, observer/scribe.
- Recommended duration: 60 to 90 minutes.

## Pre-exercise checklist (T-14 to T-1 days)

- Confirm exercise date, participants, and communication channel.
- Select one scenario from the scenario catalog below.
- Confirm exercise environment and safety constraints.
- Use synthetic indicators and isolated lab systems; do not probe real suspected-malicious infrastructure.
- Confirm all responders can attach to a shared tmux session host.
- Confirm required environment variables are available on the host.
- Confirm baseline telemetry source exists for KPI delta comparison.
- Confirm evidence destination path for logs and artifacts.

## Scenario catalog (starter)

Pick one scenario each quarter and rotate coverage.

1. Vault unreachable
- Trigger condition: simulated network or auth failure to Vault.
- Expected tools: profiles/incident-toolkit.json and scripts/vault_path_probe.sh.
- Success criteria: responders classify failure domain and produce a validated next action list.

2. Jenkins agent degradation
- Trigger condition: queue growth and agent unavailability.
- Expected tools: profiles/multi-host.json, scripts/docker-health.sh, scripts/jcasc_render_precheck.sh.
- Success criteria: responders identify bottleneck component and verify mitigation path.

3. Artifact resolution disruption
- Trigger condition: package fetch failures and intermittent 502 responses.
- Expected tools: profiles/incident-toolkit.json, scripts/artifactory-package-resolution-check.sh, scripts/artifactory-502-triage.sh.
- Success criteria: responders classify fault domain and capture metric lines for evidence.

4. Synthetic supply-chain incident and responder handoff
- Trigger condition: a fictional package/version is reported as suspicious, with separate simulated evidence for upstream access and internal artifact presence.
- Expected tools: the published incident evidence template and approved diagnostic scripts; do not contact real external indicators or handle secret values.
- Expected inputs: a scenario-provided mock credential-rotation plan; do not use real credentials.
- Success criteria: responders distinguish upstream blocking from internal artifact remediation, identify credential dependencies and verification gaps, and hand the investigation to a responder who was not given private scenario context.

## Execution checklist (exercise day)

### A. Kickoff (10 minutes)

- State scenario, boundaries, and stop conditions.
- Assign roles: commander, driver, navigator, scribe.
- Start a shared tmux incident session.
- Confirm all participants can attach and observe commands.
- State that the exercise is a learning activity; do not evaluate individual performance.
- Confirm the incident commander may pause the exercise at any time for safety.

### B. Runbook validation (15 to 25 minutes)

- Run local preflight checks.
- Run the scenario-specific script set.
- Validate at least one success path and one failure path output.
- Confirm script outputs are understandable by a non-driver responder.
- Record any command ambiguity, missing parameters, or unsafe defaults.

### C. Telemetry and evidence validation (15 to 20 minutes)

- Capture METRIC lines from scenario scripts (when available).
- Generate KPI report for the candidate exercise data.
- Generate KPI baseline delta report.
- Verify KPI checksum artifact generation command path.
- Record scenario observations and decisions using `docs/procedures/INCIDENT_EVIDENCE_TEMPLATE.md`.
- Record exercise outcomes using `docs/procedures/TOOLING_OUTCOME_TEMPLATE.md`.

### D. Teamwork and handoff validation (10 to 15 minutes)

- Perform one role swap and one mid-exercise handoff to a responder who has not been briefed privately.
- Give the incoming responder only the written record and referenced evidence.
- Confirm they can identify current impact, verified findings, open questions, next owner and stop conditions.
- Record blockers to follow-the-sun continuity.
- Record system and process contributors, not individual fault.

## Exit criteria

All criteria should be true before the exercise is marked complete.

- Shared session model validated by at least two responders.
- Scenario classified with explicit fault domain and next checks.
- Runbook path executed without hidden or private steps.
- A new responder continues the exercise from the written handoff without private coaching.
- Decisions, owners, authorization needs, unknowns and independent verification are explicit.
- KPI summary and KPI delta generated.
- The session closed with `--detected-at` (the alert or report that started the response) and `--recovered-at` (when service was checked as restored), and the bundle's `evidence_completeness` is `complete`.
- Incident timings recorded with `python3 -m production_debug.incident_timings`, and compared with earlier exercises of the same scenario ([incident-timings.md](../incident-timings.md)). Record the fault-injection time in the exercise record: time to detect is not in the bundle.
- Incident record and tooling-outcome templates populated for the exercise.
- Follow-up actions assigned with owners and target dates.

## Scoring rubric

Use this lightweight score to track improvement quarter over quarter.

- 0: not attempted.
- 1: attempted but incomplete.
- 2: completed with minor issues.
- 3: completed cleanly and repeatably.

Score each dimension:

- Shared visibility and teamwork.
- Runbook clarity and completeness.
- Script reliability in failure paths.
- Evidence capture quality.
- Handoff readiness.

Total score target: 12 or higher (out of 15).

## Follow-up actions checklist

- Open remediation items for every blocker found.
- Link each blocker to a backlog item in docs/NEW_FEATURES.md or issue tracker.
- Add one changelog entry if a behavior-affecting fix is delivered.
- Schedule next quarterly game-day with a different scenario.

## Exercise record template

- Exercise ID:
- Date:
- Scenario:
- Participants:
- What worked:
- What failed:
- KPI delta summary:
- Evidence artifact locations:
- Follow-up actions and owners:
- Target completion date:
