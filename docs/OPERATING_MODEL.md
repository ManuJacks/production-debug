# Operating model: firefighting and learning

## Purpose

Make incident response resilient to handoffs and knowledge concentration. No single responder should have to carry the complete technical picture, decision history and next steps alone. This is a systems goal, not an expectation that every responder know every subsystem.

## During an incident

The immediate objective is to reduce customer impact while preserving the ability to learn. The incident commander owns priorities and stop conditions; the driver executes commands; the navigator maintains hypotheses and next checks; the scribe records decisions, timestamps and evidence locations. Assign people to roles explicitly; titles or technical seniority alone do not establish incident authority.

Use the smallest reversible action that tests the current hypothesis. Announce commands before execution, avoid destructive cleanup until evidence is captured, and record why an action was safe enough to take.

An incident session ([ADR 010](adr/010-incident-sessions-mcp-pod-and-operator-pod.md)) supports these roles. The driver works in the operator console, with the full toolkit and `node-shell`; every command is recorded with its time. The AI assistant investigates read-only in its own pod and can record a diagnosis, which the console shows as it happens: treat it as input for the navigator, not as a decision. The scribe's evidence comes from the session bundle at close: the operator's history and session logs, and the AI's tool calls and diagnoses, under one incident ID. The operator console never waits on the AI; if the AI is unavailable or wrong, the driver continues without it.

If containment authority, approval requirements or investigation boundaries are unclear, pause the proposed action and escalate through the organization's designated incident process. The toolkit can make observations and gaps visible; it does not grant authorization.

## Blameless review

Post-incident reviews focus on system behavior and organizational conditions. Include contributing factors, missing or misleading signals, unsafe defaults, recovery friction, and concrete owners for prevention work. Do not infer intent or competence from an outcome.

## Handoff minimum

A handoff must include impact, timeline, current hypothesis, tested hypotheses, commands already run, evidence paths, current risk, next action, and explicit stop conditions. In an incident session, "commands already run" is the operator console's bash history, and the AI's view is its debug log; both are in the pods until the session is closed, and a handoff should say when the session's deadline is (`scripts/incident-session.sh status`).

The incoming responder should be able to continue from the written record without relying on private context from the outgoing responder. Mark unknowns and unverified actions explicitly; do not turn an absence of evidence into a claim that a system is safe or contained.

## Evidence handling

Capture raw output only where approved, redact before sharing, checksum finalized bundles, and document retention and access. Never paste tokens, private keys, or customer data into chat or tickets.

Use the [incident evidence template](procedures/INCIDENT_EVIDENCE_TEMPLATE.md) to record observations, decisions, action ownership and verification. Bundle sanitization is best-effort; inspect artifacts before sharing.
