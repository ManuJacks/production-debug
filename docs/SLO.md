# Service level objectives: the incident-session MCP server

During an incident session the AI investigates through the MCP server
([ADR 010](adr/010-incident-sessions-mcp-pod-and-operator-pod.md)). If its
tools fail or stall, the AI is blind exactly when it is needed, and the
operator may wait on it instead of investigating by hand. These objectives
say what "working" means, how it is measured, and what happens when it is
not met.

- **Rules and alerts:** [`monitoring/prometheus/production-debug.rules.yml`](../monitoring/prometheus/production-debug.rules.yml)
- **Rule tests:** [`production-debug.rules.test.yml`](../monitoring/prometheus/production-debug.rules.test.yml), run in CI with promtool. They include the cases that must *not* fire.
- **Metrics:** [`production_debug/metrics.py`](../production_debug/metrics.py)

## How it is measured

Every tool call writes one JSON line to the session's debug log, with an
`outcome` and a duration. The MCP pod's `metrics` container follows that log
and serves Prometheus metrics on port 9464. The MCP server itself is not
long-lived: it runs once per client connection, through `kubectl exec`. The
log is the one record every connection shares, and it is already the record
the incident bundle keeps, so the SLIs come from the same evidence.

| Metric | Type | Meaning |
|---|---|---|
| `production_debug_tool_calls_total{tool, outcome}` | counter | Calls, by tool and outcome. Every tool and outcome starts at 0. |
| `production_debug_tool_call_duration_seconds{tool}` | histogram | Duration of calls that did their work (`ok`, `target_failed`). |
| `production_debug_session_expires_timestamp_seconds` | gauge | When the session's pods are deleted. |
| `production_debug_session_info{incident}` | gauge | Always 1; labels the incident. |
| `production_debug_diagnoses_total` | counter | `record_diagnosis` calls. |
| `production_debug_mcp_server_starts_total` | counter | Client connections. |
| `production_debug_log_parse_errors_total` | counter | Log lines that are not JSON records. |
| `production_debug_last_tool_call_timestamp_seconds` | gauge | Time of the latest call. |

### Outcomes

The server classifies each call once, in `classify_outcome`
(`mcp/server.py`). The SLO counts only what the server got wrong.

| Outcome | Meaning | Availability SLI |
|---|---|---|
| `ok` | The tool did its work and the target answered as expected | good |
| `target_failed` | The tool did its work and found the target failing, for example a registry refusing TLS, or the API server refusing an out-of-scope list | good: a correct answer |
| `timeout` | No answer in time | **bad** |
| `error` | The server could not do its work, for example a missing binary | **bad** |
| `exception` | An unexpected exception in the handler | **bad** |
| `invalid_input` | Arguments refused before any work | not counted: the caller's error |
| `refused` | No incident set | not counted: the gate working |
| `rate_limited` | Over the call rate limit | not counted: the limit working; it has its own alert |

## Objectives

Both are measured over a rolling 30 days, the same window as the
kubernetes-in-finance platform SLO.

| SLI | Objective | Error budget |
|---|---|---|
| **Availability:** good calls / valid calls (`ok`, `target_failed`, `timeout`, `error`, `exception`) | **99%** | 1% of valid calls |
| **Latency:** calls that did their work within 2.5 s / calls that did their work | **99%** | 1% of those calls |

### Why these numbers

They are set from measurement, not aspiration. In the four rehearsals of
2026-12-04 on the HA lab:

- **Latency:** every call finished within 200 ms. The slowest was `k8s_get_events` at 195 ms; the worker inspector averaged 143 ms. 2.5 s leaves room for a loaded API server, while still catching a call that is heading for its timeout: the tools time out at 10 to 30 s.
- **Availability:** no call failed for a server-side reason. The only non-`ok` calls were correct answers: two `target_failed` registry probes during the fault, and two refused out-of-scope lists.

99% rather than 99.9% because of volume. A session makes tens of calls, and
a month of rehearsals and incidents a few hundred. At 99.9% the budget would
be less than one call, so every single failure would exhaust it; that is a
zero-defect target, not an SLO. At 99% a few hundred calls leave a budget of
two or three failures. Review the targets once three months of data exist.

## Alerts

Traffic exists only while a session is open. Every burn-rate alert
therefore needs a minimum number of calls, so that one failure among three
calls does not page. That is the same reason the platform SLO needs each
window to hold half its expected samples.

Thresholds follow the Google SRE Workbook's multi-window burn rates for a 1%
budget. The long windows are 30 minutes and 6 hours, not 1 and 6 hours,
because a session lasts at most 4.

| Alert | Condition | Severity |
|---|---|---|
| `ProductionDebugToolCallsFailing` | Error ratio > 14.4% over 30 min and 5 min, at least 10 calls | page |
| `ProductionDebugToolCallsErodingBudget` | Error ratio > 6% over 6 h and 30 min, at least 20 calls, for 15 min | ticket |
| `ProductionDebugToolCallsSlow` | More than 14.4% of calls over 2.5 s, over 30 min and 5 min, at least 10 calls | ticket |
| `ProductionDebugErrorBudgetExhausted` | Either 30-day budget spent, at least 100 calls, for 1 h | ticket |
| `ProductionDebugSessionNearDeadline` | Under 15 minutes until the session's pods are deleted | page |
| `ProductionDebugAIRateLimited` | Any rate-limited call in 10 min | ticket |
| `ProductionDebugMetricsDown` | A session's metrics cannot be scraped for 5 min | ticket |
| `ProductionDebugLogDamaged` | A debug-log line that is not a JSON record | ticket |

The pages go to the operator who is already running the incident. They are
there to change what that person does next, not to wake someone else.

### Tool calls failing

The AI's tools are failing during an incident.

1. Do not wait for the AI. Diagnose from the operator console; you have the full toolkit.
2. Check the operator console's MCP log pane, or `kubectl logs -n debug-system prod-debug-mcp -c mcp`, for the failing tool's `outcome` and `error`.
3. Common causes:
   - `timeout` on every Kubernetes tool: the API server is slow or unreachable from `debug-system` (network policy).
   - `error` naming a binary: an image built without it.
4. After the incident, record the failure in a field report and fix it before the next release.

### Tool calls slow

Calls are taking more than 2.5 s. Usually the API server is under load,
which may be part of the incident itself. Check API server latency on the
platform dashboard. Consider it a finding, not only an alert.

### Error budget policy

When either 30-day budget is spent:

1. **Reliability before features.** The next release fixes the causes of the spent budget; no new tools or features until the budget recovers.
2. **One postmortem per cause** in [`docs/field-reports/`](field-reports/), with action items.
3. **Review the SLO,** in case it measures the wrong thing. A target that is spent by correct behaviour is a bad SLI, not a bad service.

### Session near deadline

The session's pods are deleted at its deadline. The operator's history,
session log and node-shell logs, and the AI's log and diagnoses, go with
them unless `close` has collected them.

```bash
scripts/incident-session.sh close --out <dir>
```

If the incident is not over, close anyway and open a new session for the
same incident. The record of the first session is then safe.

### AI rate limited

The AI made more than 60 tool calls in a minute (or the configured
`PRODUCTION_DEBUG_MAX_CALLS_PER_MINUTE`). It is probably looping on a
failing call. Look at its recent calls in the MCP log pane, and redirect or
stop it. Raise the limit only if the pace is genuinely needed.

### Metrics down

The session exists but Prometheus cannot scrape the `metrics` container.

- Check `kubectl get pod -n debug-system prod-debug-mcp`: is the `metrics` container ready?
- Check the network path: Prometheus scrapes through the API server's pod proxy, so `debug-system` must allow ingress from the API server on port 9464.

The incident itself is unaffected. Only the SLIs are blind.

### Log damaged

The debug log holds a line that the server did not write as a JSON record.
The log is evidence: note the time in the incident record, and check the
bundle's `mcp/debug.log` after `close`. The bundle verification still
applies, but the damaged lines will not be in the SLIs.

## Scraping

The pod exists only during a session, so discover it rather than list it.
For a Prometheus outside the cluster that reaches it through the API
server, as kubernetes-in-finance's does:

```yaml
- job_name: production-debug-mcp
  scheme: https
  tls_config: {ca_file: …, cert_file: …, key_file: …}
  kubernetes_sd_configs:
    - role: pod
      api_server: https://<api-server>:6443
      tls_config: {ca_file: …, cert_file: …, key_file: …}
      namespaces: {names: [debug-system]}
      selectors:
        - role: pod
          label: app.kubernetes.io/component=mcp
  relabel_configs:
    - source_labels: [__meta_kubernetes_pod_container_port_name]
      regex: metrics
      action: keep
    - source_labels: [__meta_kubernetes_pod_name]
      target_label: __metrics_path__
      replacement: /api/v1/namespaces/debug-system/pods/${1}:9464/proxy/metrics
    - target_label: __address__
      replacement: <api-server>:6443
    - source_labels: [__meta_kubernetes_pod_name]
      target_label: instance
```

The exporter labels the incident itself (`production_debug_session_info`);
do not also copy the pod's incident label onto the target, or the two clash.

A Prometheus inside the cluster can scrape the pod directly on port
`metrics`. Either way, the network policy for `debug-system` must allow
the scrape in. Nothing else may connect to the MCP pod.

With Cilium, the API server's pod-proxy traffic to a pod on another node
arrives from that node's Cilium router address, so Cilium identifies it
as `remote-node`, not `kube-apiserver`. kubernetes-in-finance allows
`remote-node` to port 9464 of the MCP pod only, and records that as its
single exception to "no broad entities"
([CHG-2026-12-05](https://github.com/ManuJacks/kubernetes-in-finance/blob/main/docs/changes/CHG-2026-12-05-production-debug-slo.md)).

## Known limits

- **Calls before the first scrape.** A counter whose first sample is already above 0 shows Prometheus no increase. The AI starts calling tools seconds after a session opens, usually before Prometheus has discovered the pod: on the released 0.4.0 image every call of a test session was missed this way. Since 0.4.1, the first scrape by Prometheus (`User-Agent: Prometheus/…`) shows every counter at 0, and the calls already made appear one scrape later. Other readers always get current values. If Prometheus restarts during a session, calls before its first scrape are still missed; the bundle's debug log remains the complete record.
- **Counts are approximate; ratios are not.** `increase()` extrapolates when a series starts inside its window, as every session's series do. On the lab, 21 calls read as 37 in `valid_increase5m`. The minimum-call guards are therefore approximate thresholds. The error ratios are unaffected, because both sides of the ratio are extrapolated alike.
- **The SLIs measure the server, not the AI's judgement.** A correct call that leads to a wrong conclusion is good here. Diagnosis quality is judged in the postmortem, against `diagnoses.jsonl`.
