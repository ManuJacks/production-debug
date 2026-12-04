# CLI reference

| Command | Purpose | Exit behavior |
|---|---|---|
| `scripts/incident-session.sh` | Open, inspect and close an incident session: the AI's MCP pod and the operator's pod for one incident ID ([ADR 010](adr/010-incident-sessions-mcp-pod-and-operator-pod.md)); `close` bundles both sides' records and verifies them before ending the session | 2 when refused (no incident ID, a ServiceAccount, wrong context, a session already open); 1 when collection fails, and then nothing is removed |
| `collect-audit-log <dir> [<since>]` | In the operator console (`close` runs it): the session's Kubernetes API audit events, read from each control-plane node | 1 when a control-plane node could not be read; 0 when there are none (managed control plane) |
| `node-shell <node> [-- command]` | In the operator console: root shell or one command on a node, through a short-lived pinned pod that is deleted on exit | The command's own status; 2 when refused |
| `scripts/grant-incident-access.sh` | Grant, check and revoke the AI identity's read access per namespace (`--ticket` records the incident), and lab break-glass | 2 when refused; 1 when access checks do not match |
| `scripts/test-access-guard.sh`, `scripts/test-operator-guard.sh` | Prove the admission policies against a live cluster | Non-zero when any case differs from its expectation |
| `scripts/incident_preflight.sh` | Validate local and incident prerequisites | Non-zero for failed required checks |
| `scripts/remote_dns_tls_check.sh` | Check DNS, TCP, and TLS to an endpoint | Non-zero when a check fails |
| `scripts/incident_bundle.sh` | Create an evidence archive with best-effort redaction of recognized secret patterns | Non-zero on invalid input or packaging failure; review contents before sharing |
| `scripts/kpi_collect.sh` | Normalize `METRIC|` records | Non-zero for missing or invalid input |
| `scripts/kpi_report.sh` | Report aggregate incident-tool metrics | Non-zero for unreadable input |
| `scripts/kpi_compare.sh` | Compare baseline and candidate metrics | Non-zero for invalid sources |
| `scripts/fw-host-probe-check.sh` | Test approved host/port reachability | Non-zero when one or more probes fail |

Run any command with `--help` for options. Treat all output as potentially sensitive and use the evidence-handling procedure before sharing it.
