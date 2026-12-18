# CLI reference

| Command | Purpose | Exit behavior |
|---|---|---|
| `scripts/incident-session.sh` | Open, inspect and close an incident session: the AI's MCP pod and the operator's pod for one incident ID ([ADR 010](adr/010-incident-sessions-mcp-pod-and-operator-pod.md)); `close` bundles both sides' records, cross-checks them (`evidence_completeness` in `session.json`) and verifies the bundle before ending the session; `close --detected-at <UTC> --recovered-at <UTC>\|now` records the incident's times | 2 when refused (no incident ID, a ServiceAccount, wrong context, a session already open); 1 when collection fails, and then nothing is removed |
| `collect-audit-log <dir> [<since>]` | In the operator console (`close` runs it): the session's Kubernetes API audit events, read from each control-plane node | 1 when a control-plane node could not be read; 0 when there are none (managed control plane) |
| `python3 -m production_debug.incident_timings <bundle>...` | Incident timings and MTTR from verified bundles ([incident-timings.md](incident-timings.md)); `--times <csv>` fills times older bundles lack, `--format json` | 1 when a bundle fails verification or differs from the fingerprint `close` recorded |
| `python3 -m production_debug.evidence_completeness <dir>` | In the operator pod (`close` runs it): node-shell sessions against audit events, and every control plane's audit lines; prints JSON | 0 with `status` complete or incomplete; 2 for misuse |
| `python3 -m production_debug.incident_record <bundle> ...` | Draft an INC record from a verified bundle | 1 when the bundle fails verification |
| `scripts/build-helm-chart.py [--check]` | Generate the Helm chart's templates from `gitops/` ([ADR 011](adr/011-helm-chart-for-the-standing-install.md)); `--check` fails if they are stale | 1 when stale |
| `node-shell <node> [-- command]` | In the operator console: root shell or one command on a node, through a short-lived pinned pod that is deleted on exit | The command's own status; 2 when refused |
| `scripts/grant-incident-access.sh` | Grant, check and revoke the AI identity's read access per namespace (`--ticket` records the incident), and lab break-glass | 2 when refused; 1 when access checks do not match |
| `scripts/test-access-guard.sh`, `scripts/test-operator-guard.sh`, `scripts/test-grant-reaper.sh` | Prove the admission policies and the grant reaper against a live cluster | Non-zero when any case differs from its expectation |
| `scripts/incident_preflight.sh` | Validate local and incident prerequisites | Non-zero for failed required checks |
| `scripts/remote_dns_tls_check.sh` | Check DNS, TCP, and TLS to an endpoint | Non-zero when a check fails |
| `scripts/incident_bundle.sh` | Create an evidence archive with best-effort redaction of recognized secret patterns | Non-zero on invalid input or packaging failure; review contents before sharing |
| `scripts/kpi_collect.sh` | Normalize `METRIC|` records | Non-zero for missing or invalid input |
| `scripts/kpi_report.sh` | Report aggregate incident-tool metrics | Non-zero for unreadable input |
| `scripts/kpi_compare.sh` | Compare baseline and candidate metrics | Non-zero for invalid sources |
| `scripts/fw-host-probe-check.sh` | Test approved host/port reachability | Non-zero when one or more probes fail |

Run any command with `--help` for options. Treat all output as potentially sensitive and use the evidence-handling procedure before sharing it.
