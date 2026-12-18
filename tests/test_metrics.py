"""The metrics exporter turns the MCP debug log into Prometheus metrics (docs/SLO.md)."""

from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from production_debug import metrics as m

# One sample line of the text exposition format.
SAMPLE = re.compile(r'^[a-z_]+(\{([a-z_]+="[^"]*",?)+\})? [0-9.e+-]+$')


def call(
    tool="k8s_list_pods", outcome="ok", ms=120, ts="2026-12-04T20:47:53Z", **extra
):
    record = {"ts": ts, "event": "tool_call", "tool": tool, "duration_ms": ms, **extra}
    if outcome is not None:
        record["outcome"] = outcome
    return json.dumps(record)


def samples(text: str) -> dict[str, float]:
    out = {}
    for line in text.splitlines():
        if line.startswith("#") or not line:
            continue
        assert SAMPLE.match(line), line
        name, value = line.rsplit(" ", 1)
        out[name] = float(value)
    return out


def test_counts_calls_by_tool_and_outcome():
    metrics = m.Metrics(incident="SIM-1")
    for line in (call(), call(), call(outcome="target_failed"), call(outcome="error")):
        metrics.observe_line(line)
    got = samples(metrics.render())
    assert (
        got['production_debug_tool_calls_total{tool="k8s_list_pods",outcome="ok"}'] == 2
    )
    assert (
        got[
            'production_debug_tool_calls_total{tool="k8s_list_pods",outcome="target_failed"}'
        ]
        == 1
    )
    assert (
        got['production_debug_tool_calls_total{tool="k8s_list_pods",outcome="error"}']
        == 1
    )
    assert got['production_debug_session_info{incident="SIM-1"}'] == 1


def test_latency_histogram_holds_only_calls_that_did_their_work():
    metrics = m.Metrics()
    metrics.observe_line(call(ms=80))  # ok
    metrics.observe_line(call(ms=3000, outcome="target_failed"))
    metrics.observe_line(call(ms=10000, outcome="timeout"))  # not served
    got = samples(metrics.render())
    prefix = "production_debug_tool_call_duration_seconds"
    assert got[f'{prefix}_bucket{{tool="k8s_list_pods",le="0.1"}}'] == 1
    assert got[f'{prefix}_bucket{{tool="k8s_list_pods",le="2.5"}}'] == 1
    assert got[f'{prefix}_bucket{{tool="k8s_list_pods",le="5"}}'] == 2
    assert got[f'{prefix}_bucket{{tool="k8s_list_pods",le="+Inf"}}'] == 2
    assert got[f'{prefix}_count{{tool="k8s_list_pods"}}'] == 2
    assert got[f'{prefix}_sum{{tool="k8s_list_pods"}}'] == pytest.approx(3.08)


def test_lines_from_before_outcomes_were_logged_fall_back_to_status():
    metrics = m.Metrics()
    metrics.observe_line(call(outcome=None, result={"status": "success"}))
    metrics.observe_line(call(outcome=None, result={"status": "failed"}))
    metrics.observe_line(call(outcome=None, result={"status": "error"}))
    got = samples(metrics.render())
    for outcome in ("ok", "target_failed", "error"):
        assert (
            got[
                f'production_debug_tool_calls_total{{tool="k8s_list_pods",outcome="{outcome}"}}'
            ]
            == 1
        )


def test_label_values_are_bounded():
    metrics = m.Metrics(incident='bad"incident')
    metrics.observe_line(call(tool='x"} 1\nevil 2'))
    metrics.observe_line(call(outcome="made_up"))
    text = metrics.render()
    assert "evil" not in text
    got = samples(text)
    assert got['production_debug_tool_calls_total{tool="other",outcome="ok"}'] == 1
    assert (
        got['production_debug_tool_calls_total{tool="k8s_list_pods",outcome="error"}']
        == 1
    )
    assert got['production_debug_session_info{incident="unknown"}'] == 1


def test_other_events_and_bad_lines():
    metrics = m.Metrics(expires=m._rfc3339("2026-12-04T22:47:40Z"))
    for line in (
        json.dumps({"event": "server_start"}),
        json.dumps({"event": "diagnosis", "summary": "x"}),
        "not json",
        "[1, 2]",
        "",
    ):
        metrics.observe_line(line)
    got = samples(metrics.render())
    assert got["production_debug_mcp_server_starts_total"] == 1
    assert got["production_debug_diagnoses_total"] == 1
    assert got["production_debug_log_parse_errors_total"] == 2
    assert got["production_debug_session_expires_timestamp_seconds"] == 1796424460
    assert "production_debug_last_tool_call_timestamp_seconds" not in got


def test_last_call_time():
    metrics = m.Metrics()
    metrics.observe_line(call(ts="2026-12-04T20:47:53Z"))
    metrics.observe_line(call(ts="2026-12-04T20:40:00Z"))
    got = samples(metrics.render())
    assert got["production_debug_last_tool_call_timestamp_seconds"] == 1796417273


def _wait_for(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def _calls(metrics):
    return sum(metrics.calls.values())  # all start at 0


def test_follows_a_log_that_appears_grows_is_truncated_and_replaced(tmp_path):
    log = tmp_path / "debug.log"
    metrics = m.Metrics()
    stop = threading.Event()
    thread = threading.Thread(target=m.follow, args=(str(log), metrics, stop, 0.02))
    thread.start()
    try:
        time.sleep(0.1)  # the log does not exist yet
        log.write_text(call() + "\n" + call())  # second line not finished
        assert _wait_for(lambda: _calls(metrics) == 1)
        with log.open("a") as f:
            f.write("\n")
        assert _wait_for(lambda: _calls(metrics) == 2)
        log.write_text("")  # truncated
        time.sleep(0.1)
        log.write_text(call() + "\n")
        assert _wait_for(lambda: _calls(metrics) == 3)
        replacement = tmp_path / "new.log"
        replacement.write_text(call() + "\n" + call() + "\n")
        os.replace(replacement, log)  # rotated: a new file at the same path
        assert _wait_for(lambda: _calls(metrics) == 5)
    finally:
        stop.set()
        thread.join(timeout=5)
    assert not thread.is_alive()


def test_http_endpoint():
    metrics = m.Metrics(incident="SIM-1")
    metrics.observe_line(call())
    server = ThreadingHTTPServer(("127.0.0.1", 0), m.make_handler(metrics))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        with urllib.request.urlopen(f"{base}/metrics", timeout=5) as resp:
            assert resp.headers["Content-Type"].startswith("text/plain; version=0.0.4")
            assert b'outcome="ok"} 1' in resp.read()
        with urllib.request.urlopen(f"{base}/healthz", timeout=5) as resp:
            assert resp.read() == b"ok\n"
        with pytest.raises(urllib.error.HTTPError) as err:
            urllib.request.urlopen(f"{base}/", timeout=5)
        assert err.value.code == 404
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize(
    ("env", "message"),
    [
        ({"PRODUCTION_DEBUG_MCP_LOG": "relative.log"}, "absolute path"),
        (
            {
                "PRODUCTION_DEBUG_MCP_LOG": "/tmp/x.log",
                "PRODUCTION_DEBUG_METRICS_PORT": "80",
            },
            "1024-65535",
        ),
    ],
)
def test_main_refuses_bad_configuration(monkeypatch, capsys, env, message):
    monkeypatch.delenv("PRODUCTION_DEBUG_METRICS_PORT", raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    assert m.main() == 2
    assert message in capsys.readouterr().err


def test_every_tool_and_outcome_starts_at_zero():
    got = samples(m.Metrics().render())
    for tool in m.TOOLS:
        for outcome in m.OUTCOMES:
            assert (
                got[
                    f'production_debug_tool_calls_total{{tool="{tool}",outcome="{outcome}"}}'
                ]
                == 0
            )
        assert (
            got[f'production_debug_tool_call_duration_seconds_count{{tool="{tool}"}}']
            == 0
        )


def test_tools_match_the_server():
    import mcp.server as server

    assert set(m.TOOLS) == set(server._TOOLS)


def test_prometheus_first_scrape_is_a_zero_baseline():
    """Calls made before the first scrape must still show as an increase."""
    metrics = m.Metrics(incident="SIM-1", expires=1796424460.0)
    for line in (call(), call(outcome="error"), json.dumps({"event": "diagnosis"})):
        metrics.observe_line(line)
    # A person reading the metrics gets real values and does not use it up.
    manual = samples(metrics.scrape(prometheus=False))
    assert (
        manual['production_debug_tool_calls_total{tool="k8s_list_pods",outcome="ok"}']
        == 1
    )
    first = samples(metrics.scrape(prometheus=True))
    counters = {
        k: v
        for k, v in first.items()
        if k.startswith(("production_debug_tool_call", "production_debug_diagnoses"))
    }
    assert counters and set(counters.values()) == {0}
    # Gauges are not counters: they are true from the start.
    assert first["production_debug_session_expires_timestamp_seconds"] == 1796424460
    second = samples(metrics.scrape(prometheus=True))
    assert (
        second['production_debug_tool_calls_total{tool="k8s_list_pods",outcome="ok"}']
        == 1
    )
    assert (
        second[
            'production_debug_tool_calls_total{tool="k8s_list_pods",outcome="error"}'
        ]
        == 1
    )
    assert second["production_debug_diagnoses_total"] == 1


def test_http_baseline_follows_the_prometheus_user_agent():
    metrics = m.Metrics()
    metrics.observe_line(call())
    server = ThreadingHTTPServer(("127.0.0.1", 0), m.make_handler(metrics))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/metrics"
    ok = 'outcome="ok"} '

    def get(agent):
        req = urllib.request.Request(url, headers={"User-Agent": agent})
        with urllib.request.urlopen(req, timeout=5) as resp:
            text = resp.read().decode()
        return next(
            line for line in text.splitlines() if 'tool="k8s_list_pods",' + ok in line
        )

    try:
        assert get("curl/8").endswith(" 1")
        assert get("Prometheus/3.16.0").endswith(" 0")
        assert get("Prometheus/3.16.0").endswith(" 1")
    finally:
        server.shutdown()
        server.server_close()
