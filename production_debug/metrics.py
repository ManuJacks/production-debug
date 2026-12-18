"""Prometheus metrics for an incident session's MCP server, from its debug log.

The MCP server runs once per client connection (``kubectl exec`` into the MCP
pod), so it cannot hold an HTTP endpoint of its own. Every tool call already
writes one JSON line to the debug log, with its outcome and duration. This
exporter follows that log and serves counters derived from it:

    python -m production_debug.metrics

It runs as the ``metrics`` container of the MCP pod, with the log's volume
mounted read-only. It reads the log and answers ``GET /metrics`` and
``GET /healthz``; it changes nothing. Standard library only.

Environment:
    PRODUCTION_DEBUG_MCP_LOG        the debug log to follow (required)
    PRODUCTION_DEBUG_METRICS_PORT   port to listen on (default 9464)
    PRODUCTION_DEBUG_INCIDENT_ID    the session's incident, as a label
    INCIDENT_SESSION_EXPIRES        the session's deadline, RFC 3339 UTC

The SLIs these metrics feed are defined in docs/SLO.md.
"""

from __future__ import annotations

import calendar
import json
import os
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, TextIO

DEFAULT_PORT = 9464
BUCKETS = (0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0)
# The MCP server's tools (mcp/server.py _TOOLS; a test keeps them equal).
# Every tool and outcome is published at 0 from the start: Prometheus cannot
# see the increase of a series that first appears at 1, so without this the
# first failure of each kind would never count against the error budget.
TOOLS = (
    "run_dns_probe",
    "check_azure_workload_identity",
    "capture_network_trace_summary",
    "generate_incident_bundle",
    "record_diagnosis",
    "k8s_list_pods",
    "k8s_get_events",
    "k8s_describe_pod",
    "k8s_get_pod_logs",
    "inspect_worker_registry_trust",
    "check_tls_handshake",
    "probe_registry_v2",
    "jenkins_get_job_info",
)
OUTCOMES = (
    "ok",
    "target_failed",
    "invalid_input",
    "refused",
    "rate_limited",
    "timeout",
    "error",
    "exception",
)
# Outcomes where the tool did its work: their durations are the latency SLI.
SERVED = ("ok", "target_failed")
_TOOL_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_INCIDENT_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9._-]{0,61}[A-Za-z0-9])?$")
_TIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


def _outcome(record: dict[str, Any]) -> str:
    """The logged outcome; for lines written before it existed, the status."""
    outcome = record.get("outcome")
    if outcome in OUTCOMES:
        return outcome
    status = (record.get("result") or {}).get("status")
    return {"success": "ok", "failed": "target_failed", "exception": "exception"}.get(
        status, "error"
    )


def _rfc3339(value: str | None) -> float | None:
    if not value or not _TIME_RE.match(value):
        return None
    return float(calendar.timegm(time.strptime(value, "%Y-%m-%dT%H:%M:%SZ")))


class Metrics:
    """Counters and a latency histogram, built from debug-log records."""

    def __init__(self, incident: str | None = None, expires: float | None = None):
        self.incident = incident if incident and _INCIDENT_RE.match(incident) else None
        self.expires = expires
        self.calls: dict[tuple[str, str], int] = {
            (tool, outcome): 0 for tool in TOOLS for outcome in OUTCOMES
        }
        self.buckets: dict[str, list[int]] = {t: [0] * len(BUCKETS) for t in TOOLS}
        self.duration_sum: dict[str, float] = dict.fromkeys(TOOLS, 0.0)
        self.duration_count: dict[str, int] = dict.fromkeys(TOOLS, 0)
        self.diagnoses = 0
        self.server_starts = 0
        self.parse_errors = 0
        self.last_call: float | None = None
        self.baselined = False
        self._lock = threading.Lock()

    def observe_line(self, line: str) -> None:
        line = line.strip()
        if not line:
            return
        try:
            record = json.loads(line)
            if not isinstance(record, dict):
                raise ValueError("not an object")
        except ValueError:
            with self._lock:
                self.parse_errors += 1
            return
        event = record.get("event")
        with self._lock:
            if event == "tool_call":
                self._tool_call(record)
            elif event == "diagnosis":
                self.diagnoses += 1
            elif event == "server_start":
                self.server_starts += 1

    def _tool_call(self, record: dict[str, Any]) -> None:
        tool = record.get("tool")
        tool = tool if isinstance(tool, str) and _TOOL_RE.match(tool) else "other"
        outcome = _outcome(record)
        self.calls[(tool, outcome)] = self.calls.get((tool, outcome), 0) + 1
        ts = _rfc3339(record.get("ts"))
        if ts is not None:
            self.last_call = max(self.last_call or 0.0, ts)
        duration_ms = record.get("duration_ms")
        if outcome not in SERVED or not isinstance(duration_ms, (int, float)):
            return
        seconds = max(float(duration_ms), 0.0) / 1000
        counts = self.buckets.setdefault(tool, [0] * len(BUCKETS))
        for i, bound in enumerate(BUCKETS):
            if seconds <= bound:
                counts[i] += 1
        self.duration_sum[tool] = self.duration_sum.get(tool, 0.0) + seconds
        self.duration_count[tool] = self.duration_count.get(tool, 0) + 1

    def scrape(self, prometheus: bool) -> str:
        """What GET /metrics returns.

        Prometheus cannot see the increase of a counter whose first sample
        is already above 0, and the AI usually calls tools before the pod's
        first scrape: on 2026-12-05 every call of a session on the released
        0.4.0 image was missed that way. So until Prometheus has scraped
        once, its scrape shows every counter at 0. Calls made by then
        appear one scrape later, as an increase it can see. Other readers
        always get the current values and do not use up the baseline.
        """
        with self._lock:
            baseline = prometheus and not self.baselined
            if prometheus:
                self.baselined = True
        return self.render(baseline=baseline)

    def render(self, baseline: bool = False) -> str:
        """The exposition text; with baseline, every counter at 0."""
        z = 0 if baseline else 1
        with self._lock:
            out: list[str] = []

            def family(name: str, kind: str, help_text: str) -> None:
                out.append(f"# HELP {name} {help_text}")
                out.append(f"# TYPE {name} {kind}")

            family(
                "production_debug_tool_calls_total",
                "counter",
                "MCP tool calls by tool and outcome (docs/SLO.md defines the outcomes).",
            )
            for (tool, outcome), n in sorted(self.calls.items()):
                out.append(
                    f'production_debug_tool_calls_total{{tool="{tool}",outcome="{outcome}"}} {n * z}'
                )
            family(
                "production_debug_tool_call_duration_seconds",
                "histogram",
                "Duration of tool calls that did their work (outcome ok or target_failed).",
            )
            for tool in sorted(self.buckets):
                for bound, n in zip(BUCKETS, self.buckets[tool], strict=True):
                    out.append(
                        "production_debug_tool_call_duration_seconds_bucket"
                        f'{{tool="{tool}",le="{bound:g}"}} {n * z}'
                    )
                count = self.duration_count[tool] * z
                out.append(
                    "production_debug_tool_call_duration_seconds_bucket"
                    f'{{tool="{tool}",le="+Inf"}} {count}'
                )
                out.append(
                    f'production_debug_tool_call_duration_seconds_sum{{tool="{tool}"}} '
                    f"{self.duration_sum[tool] * z:.6f}"
                )
                out.append(
                    f'production_debug_tool_call_duration_seconds_count{{tool="{tool}"}} {count}'
                )
            family(
                "production_debug_diagnoses_total",
                "counter",
                "Diagnoses recorded with record_diagnosis.",
            )
            out.append(f"production_debug_diagnoses_total {self.diagnoses * z}")
            family(
                "production_debug_mcp_server_starts_total",
                "counter",
                "MCP server processes started (one per client connection).",
            )
            out.append(
                f"production_debug_mcp_server_starts_total {self.server_starts * z}"
            )
            family(
                "production_debug_log_parse_errors_total",
                "counter",
                "Debug-log lines that were not JSON objects.",
            )
            out.append(
                f"production_debug_log_parse_errors_total {self.parse_errors * z}"
            )
            family(
                "production_debug_session_info",
                "gauge",
                "Always 1; labels the incident this session works for.",
            )
            out.append(
                f'production_debug_session_info{{incident="{self.incident or "unknown"}"}} 1'
            )
            if self.expires is not None:
                family(
                    "production_debug_session_expires_timestamp_seconds",
                    "gauge",
                    "When the session ends and its pods are deleted (Unix time).",
                )
                out.append(
                    f"production_debug_session_expires_timestamp_seconds {self.expires:.0f}"
                )
            if self.last_call is not None:
                family(
                    "production_debug_last_tool_call_timestamp_seconds",
                    "gauge",
                    "When the most recent tool call was logged (Unix time).",
                )
                out.append(
                    f"production_debug_last_tool_call_timestamp_seconds {self.last_call:.0f}"
                )
            return "\n".join(out) + "\n"


def follow(
    path: str, metrics: Metrics, stop: threading.Event, poll: float = 0.5
) -> None:
    """Feed every line of the log to metrics, from the start, as it grows.

    Survives the file not existing yet, being truncated, and being replaced.
    """
    handle: TextIO | None = None
    inode = None
    partial = ""
    while not stop.is_set():
        if handle is None:
            try:
                handle = open(path, encoding="utf-8", errors="replace")  # noqa: SIM115
                inode = os.fstat(handle.fileno()).st_ino
                partial = ""
            except OSError:
                stop.wait(poll)
                continue
        chunk = handle.read()
        if chunk:
            partial += chunk
            *lines, partial = partial.split("\n")
            for line in lines:
                metrics.observe_line(line)
            continue
        try:
            st = os.stat(path)
            replaced = st.st_ino != inode
            truncated = st.st_size < handle.tell()
        except OSError:
            replaced, truncated = True, False
        if replaced or truncated:
            handle.close()
            handle = None
            continue
        stop.wait(poll)
    if handle is not None:
        handle.close()


def make_handler(metrics: Metrics) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "production-debug-metrics"
        sys_version = ""

        def do_GET(self) -> None:  # noqa: N802 (http.server's naming)
            if self.path == "/metrics":
                agent = self.headers.get("User-Agent", "")
                body = metrics.scrape(agent.startswith("Prometheus/")).encode()
                content_type = "text/plain; version=0.0.4; charset=utf-8"
            elif self.path == "/healthz":
                body, content_type = b"ok\n", "text/plain; charset=utf-8"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return  # scrapes every 30 s would drown the container log

    return Handler


def main() -> int:
    path = os.environ.get("PRODUCTION_DEBUG_MCP_LOG", "")
    if not path.startswith("/"):
        print("PRODUCTION_DEBUG_MCP_LOG must be an absolute path", file=sys.stderr)
        return 2
    port_raw = os.environ.get("PRODUCTION_DEBUG_METRICS_PORT", str(DEFAULT_PORT))
    if not port_raw.isdigit() or not 1024 <= int(port_raw) <= 65535:
        print("PRODUCTION_DEBUG_METRICS_PORT must be 1024-65535", file=sys.stderr)
        return 2
    metrics = Metrics(
        incident=os.environ.get("PRODUCTION_DEBUG_INCIDENT_ID"),
        expires=_rfc3339(os.environ.get("INCIDENT_SESSION_EXPIRES")),
    )
    stop = threading.Event()
    threading.Thread(target=follow, args=(path, metrics, stop), daemon=True).start()
    server = ThreadingHTTPServer(("0.0.0.0", int(port_raw)), make_handler(metrics))  # noqa: S104
    print(f"serving /metrics on :{port_raw} from {path}", file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
