"""The MCP server works for exactly one incident (ADR 010).

It always starts, so registries can list its tools, but refuses every tool
call until PRODUCTION_DEBUG_INCIDENT_ID names an incident. Every call is
written to a redacted debug log, and record_diagnosis leaves the AI's opinion
for the human operator.
"""

from __future__ import annotations

import inspect
import io
import json
import os
import stat
from pathlib import Path

import pytest

import mcp.server as server
from mcp.server import (
    INCIDENT_ID_ENV,
    MCP_LOG_ENV,
    NO_INCIDENT_MESSAGE,
    generate_incident_bundle,
    k8s_list_pods,
    record_diagnosis,
    record_diagnosis_impl,
    session_incident_id,
)

JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.c2lnbmF0dXJlc2lnbmF0dXJl"


@pytest.fixture(autouse=True)
def fresh_log(monkeypatch, tmp_path):
    """Each test configures the debug log afresh, to a file in tmp_path."""
    for handler in list(server._audit_logger.handlers):
        server._audit_logger.removeHandler(handler)
    log = tmp_path / "mcp" / "debug.log"
    monkeypatch.setenv(MCP_LOG_ENV, str(log))
    monkeypatch.setenv(server.DIAGNOSIS_DIR_ENV, str(tmp_path / "mcp"))
    monkeypatch.delenv(INCIDENT_ID_ENV, raising=False)
    yield log
    for handler in list(server._audit_logger.handlers):
        server._audit_logger.removeHandler(handler)


def _log_lines(log: Path) -> list[dict]:
    return [json.loads(line) for line in log.read_text().splitlines()]


def _diagnosis(**overrides):
    args = {
        "summary": "Agent pod cannot pull its image",
        "likely_cause": "Worker containerd no longer trusts the registry CA",
        "evidence": ["x509: certificate signed by unknown authority"],
        "confidence": "high",
    }
    args.update(overrides)
    return args


class TestIncidentGate:
    def test_tool_refuses_without_incident_and_logs_the_refusal(self, fresh_log):
        result = k8s_list_pods("kif-jenkins-throwaway")
        assert result == {"status": "error", "error": NO_INCIDENT_MESSAGE}
        (line,) = _log_lines(fresh_log)
        assert line["incident_id"] is None
        assert line["tool"] == "k8s_list_pods"
        assert line["result"]["status"] == "error"

    @pytest.mark.parametrize(
        "bad",
        ["", " ", "-SIM", "SIM-", "a b", "x;rm -rf /", "a/b", "a" * 64, "é1"],
    )
    def test_malformed_incident_counts_as_none(self, monkeypatch, bad):
        monkeypatch.setenv(INCIDENT_ID_ENV, bad)
        assert session_incident_id() is None
        assert k8s_list_pods("default")["error"] == NO_INCIDENT_MESSAGE

    @pytest.mark.parametrize("good", ["SIM-20261204-01", "INC0012345", "a", "a.b_c-1"])
    def test_valid_incident_ids(self, monkeypatch, good):
        monkeypatch.setenv(INCIDENT_ID_ENV, good)
        assert session_incident_id() == good

    def test_results_carry_the_incident(self, monkeypatch, fresh_log):
        monkeypatch.setenv(INCIDENT_ID_ENV, "SIM-1")
        monkeypatch.setattr(
            server, "k8s_list_pods_impl", lambda ns: {"status": "success", "pods": []}
        )
        # The decorated tool resolved k8s_list_pods_impl at call time.
        result = k8s_list_pods("default")
        assert result["incident_id"] == "SIM-1"
        (line,) = _log_lines(fresh_log)
        assert line["incident_id"] == "SIM-1"
        assert line["args"] == {"namespace": "default"}

    def test_every_registered_tool_is_gated(self):
        for name, tool in server._TOOLS.items():
            assert getattr(tool, "__wrapped__", None) is not None, name
            assert tool(**_required_args(tool))["error"] == NO_INCIDENT_MESSAGE, name

    def test_fallback_loop_dispatches_only_gated_tools(self):
        source = inspect.getsource(server.main)
        assert "_impl(" not in source
        assert "_TOOLS.get(method)" in source

    def test_tool_table_lists_every_decorated_tool(self):
        source = inspect.getsource(server)
        decorated = set(
            line.split('"')[1]
            for line in source.splitlines()
            if line.startswith("@incident_tool(")
        )
        assert decorated == set(server._TOOLS)


def _required_args(tool) -> dict:
    args = {}
    for name, param in inspect.signature(tool).parameters.items():
        if param.default is inspect.Parameter.empty:
            args[name] = ["x"] if "list" in str(param.annotation) else "x"
    return args


class TestDebugLog:
    def test_log_never_writes_to_stdout(self, monkeypatch, capsys):
        k8s_list_pods("default")
        assert capsys.readouterr().out == ""

    def test_log_is_redacted_and_bounded(self, monkeypatch, fresh_log):
        monkeypatch.setenv(INCIDENT_ID_ENV, "SIM-1")
        monkeypatch.setattr(
            server,
            "k8s_list_pods_impl",
            lambda ns: {"status": "failed", "error": f"token {JWT} " + "y" * 5000},
        )
        k8s_list_pods("default")
        text = fresh_log.read_text()
        assert JWT not in text
        assert len(_log_lines(fresh_log)[0]["result"]["error"]) <= 300

    def test_log_keeps_only_summary_fields(self, monkeypatch, fresh_log):
        monkeypatch.setenv(INCIDENT_ID_ENV, "SIM-1")
        monkeypatch.setattr(
            server,
            "k8s_list_pods_impl",
            lambda ns: {"status": "success", "pods": [{"name": "secret-ish"}]},
        )
        k8s_list_pods("default")
        assert _log_lines(fresh_log)[0]["result"] == {"status": "success"}

    def test_log_file_is_private_and_not_followed_through_symlink(
        self, monkeypatch, tmp_path
    ):
        target = tmp_path / "elsewhere"
        target.write_text("")
        link = tmp_path / "mcp" / "debug.log"
        link.parent.mkdir()
        link.symlink_to(target)
        k8s_list_pods("default")
        assert target.read_text() == ""

    def test_relative_log_path_is_refused(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv(MCP_LOG_ENV, "debug.log")
        k8s_list_pods("default")
        assert not (tmp_path / "debug.log").exists()

    def test_log_mode(self, fresh_log):
        k8s_list_pods("default")
        assert stat.S_IMODE(os.stat(fresh_log).st_mode) & 0o007 == 0

    def test_stderr_handler_only_when_no_file(self, monkeypatch, capsys):
        monkeypatch.delenv(MCP_LOG_ENV)
        k8s_list_pods("default")
        err = capsys.readouterr().err
        assert '"tool": "k8s_list_pods"' in err


class TestRecordDiagnosis:
    def test_annotations(self):
        ann = _decorator_annotations()["record_diagnosis"]
        assert ann["readOnlyHint"] is False
        assert ann["destructiveHint"] is False
        assert ann["idempotentHint"] is False
        assert ann["openWorldHint"] is False

    def test_refused_without_incident(self):
        assert record_diagnosis(**_diagnosis())["error"] == NO_INCIDENT_MESSAGE

    def test_records_redacted_opinion_and_logs_it(
        self, monkeypatch, fresh_log, tmp_path
    ):
        monkeypatch.setenv(INCIDENT_ID_ENV, "SIM-1")
        result = record_diagnosis(
            **_diagnosis(evidence=[f"Authorization: Bearer {JWT}"])
        )
        assert result["status"] == "success"
        path = tmp_path / "mcp" / "diagnoses.jsonl"
        (record,) = [json.loads(line) for line in path.read_text().splitlines()]
        assert record["incident_id"] == "SIM-1"
        assert record["confidence"] == "high"
        assert "a human decides" in record["author"]
        assert JWT not in path.read_text()
        events = [line["event"] for line in _log_lines(fresh_log)]
        assert events == ["diagnosis", "tool_call"]
        assert stat.S_IMODE(os.stat(path).st_mode) & 0o007 == 0

    def test_appends_rather_than_overwrites(self, monkeypatch, tmp_path):
        monkeypatch.setenv(INCIDENT_ID_ENV, "SIM-1")
        record_diagnosis(**_diagnosis(confidence="low"))
        record_diagnosis(**_diagnosis(confidence="high"))
        lines = (tmp_path / "mcp" / "diagnoses.jsonl").read_text().splitlines()
        assert [json.loads(x)["confidence"] for x in lines] == ["low", "high"]

    @pytest.mark.parametrize(
        "overrides",
        [
            {"confidence": "certain"},
            {"summary": ""},
            {"summary": "x" * 2001},
            {"likely_cause": None},
            {"evidence": []},
            {"evidence": "not a list"},
            {"evidence": ["x"] * 21},
            {"evidence": ["x" * 501]},
            {"recommended_actions": [""]},
        ],
    )
    def test_rejects_invalid_input(self, monkeypatch, tmp_path, overrides):
        monkeypatch.setenv(INCIDENT_ID_ENV, "SIM-1")
        assert record_diagnosis_impl(**_diagnosis(**overrides))["status"] == "error"
        assert not (tmp_path / "mcp" / "diagnoses.jsonl").exists()

    def test_does_not_write_through_symlink(self, monkeypatch, tmp_path):
        monkeypatch.setenv(INCIDENT_ID_ENV, "SIM-1")
        target = tmp_path / "target"
        target.write_text("")
        (tmp_path / "mcp").mkdir()
        (tmp_path / "mcp" / "diagnoses.jsonl").symlink_to(target)
        assert record_diagnosis_impl(**_diagnosis())["status"] == "error"
        assert target.read_text() == ""


class TestBundleUsesSessionIncident:
    def test_refuses_another_incident(self, monkeypatch):
        monkeypatch.setenv(INCIDENT_ID_ENV, "SIM-1")
        result = generate_incident_bundle("SIM-2")
        assert result["status"] == "error"
        assert "SIM-1" in result["error"]

    def test_defaults_to_session_incident(self, monkeypatch):
        monkeypatch.setenv(INCIDENT_ID_ENV, "SIM-1")
        seen = {}
        monkeypatch.setattr(
            server,
            "generate_incident_bundle_impl",
            lambda incident_id: (
                seen.setdefault("id", incident_id) and {"status": "success"}
            ),
        )
        generate_incident_bundle()
        assert seen["id"] == "SIM-1"


def test_main_starts_without_incident_and_refuses_calls(monkeypatch, capsys):
    if server.mcp is not None:
        pytest.skip("fastmcp installed: main() would run the real server")
    request = {"id": 1, "method": "k8s_list_pods", "params": {"namespace": "default"}}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(request) + "\n"))
    server.main()
    out = capsys.readouterr().out.splitlines()
    assert json.loads(out[0])["status"] == "ready"
    assert json.loads(out[1])["result"]["error"] == NO_INCIDENT_MESSAGE


HINTS = ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint")


def _decorator_annotations() -> dict[str, dict]:
    """Each tool's annotations as written in its @mcp.tool decorator.

    Registry scanners (M8ven, OpenAI's directory) read the source and do
    not resolve names, so the annotations must be a dict literal there."""
    import ast

    tree = ast.parse(Path(server.__file__).read_text())
    found = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef):
            continue
        for dec in node.decorator_list:
            if not (
                isinstance(dec, ast.Call)
                and isinstance(dec.func, ast.Attribute)
                and dec.func.attr == "tool"
            ):
                continue
            kw = {k.arg: k.value for k in dec.keywords}
            assert isinstance(kw.get("annotations"), ast.Dict), (
                f"{node.name}: annotations must be a dict literal in the decorator"
            )
            found[node.name] = ast.literal_eval(kw["annotations"])
    return found


def test_every_tool_declares_all_four_hints_in_its_decorator():
    found = _decorator_annotations()
    assert len(found) == 13
    for name, ann in found.items():
        for hint in HINTS:
            assert type(ann.get(hint)) is bool, f"{name}: {hint}"


class TestRateLimit:
    def test_window_allows_then_refuses_then_recovers(self):
        limiter = server.RateLimiter(3, window_sec=60)
        assert [limiter.allow(now=t) for t in (0, 1, 2, 3)] == [
            True,
            True,
            True,
            False,
        ]
        assert limiter.allow(now=60.5)  # the first call left the window

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("", 60),
            ("10", 10),
            ("600", 600),
            ("601", 60),
            ("0", 60),
            ("-5", 60),
            ("x", 60),
        ],
    )
    def test_limit_from_environment(self, monkeypatch, raw, expected):
        monkeypatch.setenv(server.RATE_LIMIT_ENV, raw)
        assert server.max_calls_per_minute() == expected

    def test_tool_call_past_the_limit_is_refused_and_logged(
        self, monkeypatch, fresh_log
    ):
        monkeypatch.setenv(INCIDENT_ID_ENV, "SIM-1")
        server.RATE_LIMITER = server.RateLimiter(1)
        calls = []
        monkeypatch.setattr(
            server,
            "k8s_list_pods_impl",
            lambda *a, **k: calls.append(1) or {"status": "success"},
        )
        assert k8s_list_pods("default")["status"] == "success"
        refused = k8s_list_pods("default")
        assert refused["status"] == "error"
        assert refused["error"].startswith("Rate limit: more than 1 tool calls")
        assert refused["incident_id"] == "SIM-1"
        assert calls == [1]  # the refused call never reached the handler
        logged = [line["result"].get("error", "") for line in _log_lines(fresh_log)]
        assert any(e.startswith("Rate limit") for e in logged)


class TestJenkinsUrl:
    def test_no_built_in_controller(self, monkeypatch):
        monkeypatch.delenv("JENKINS_URL", raising=False)
        res = server.jenkins_get_job_info_impl()
        assert res == {
            "status": "error",
            "error": "No Jenkins controller: pass jenkins_url or set JENKINS_URL",
        }
        default = inspect.signature(server.jenkins_get_job_info).parameters[
            "jenkins_url"
        ]
        assert default.default is None

    def test_jenkins_url_from_environment(self, monkeypatch):
        monkeypatch.setenv("JENKINS_URL", "ftp://not-http")
        res = server.jenkins_get_job_info_impl()
        assert "must start with http://" in res["error"]


class TestOutcome:
    @pytest.mark.parametrize(
        ("result", "outcome"),
        [
            ({"status": "success"}, "ok"),
            (
                {"status": "failed", "error": "TLS certificate verification failed"},
                "target_failed",
            ),
            ({"status": "error", "error": NO_INCIDENT_MESSAGE}, "refused"),
            (
                {"status": "error", "error": "Rate limit: more than 60 tool calls"},
                "rate_limited",
            ),
            ({"status": "error", "error": "kubectl timed out after 20s"}, "timeout"),
            (
                {
                    "status": "error",
                    "error": "Invalid namespace: must be a valid Kubernetes name.",
                },
                "invalid_input",
            ),
            (
                {"status": "error", "error": "tail_lines must be an integer"},
                "invalid_input",
            ),
            (
                {
                    "status": "error",
                    "error": "No Jenkins controller: pass jenkins_url or set JENKINS_URL",
                },
                "invalid_input",
            ),
            ({"status": "error", "error": "CA file not found: /nope"}, "invalid_input"),
            (
                {"status": "error", "error": "kubectl executable not found in PATH"},
                "error",
            ),
            ({"status": "exception", "error": "KeyError"}, "exception"),
            ("not a dict", "ok"),
        ],
    )
    def test_classify(self, result, outcome):
        assert server.classify_outcome(result) == outcome

    def test_every_call_logs_its_outcome(self, monkeypatch, fresh_log):
        k8s_list_pods("default")  # no incident
        monkeypatch.setenv(INCIDENT_ID_ENV, "SIM-1")
        k8s_list_pods("Not A Name")
        outcomes = [
            line["outcome"]
            for line in _log_lines(fresh_log)
            if line.get("event") == "tool_call"
        ]
        assert outcomes == ["refused", "invalid_input"]

    def test_outcomes_match_the_exporter(self):
        from production_debug import metrics

        names = {v for k, v in vars(server).items() if k.startswith("OUTCOME_")}
        assert names == set(metrics.OUTCOMES)
