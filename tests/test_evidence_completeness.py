"""The close-time cross-check of node-shell logs and audit events (postmortem action 1)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from production_debug import evidence_completeness as ec

OP = ec.OPERATOR


def header(pod: str, node: str = "w1") -> str:
    return f"# incident=SIM-1 node={node} pod={pod} started=20261205T040000Z\n"


def event(
    verb: str,
    name: str,
    sub: str | None = None,
    code: int = 200,
    user: str = OP,
    ns: str = "debug-operator",
) -> str:
    ref = {"resource": "pods", "namespace": ns, "name": name}
    if sub:
        ref["subresource"] = sub
    return (
        json.dumps(
            {
                "verb": verb,
                "objectRef": ref,
                "user": {"username": user},
                "responseStatus": {"code": code},
            }
        )
        + "\n"
    )


SUMMARY = (
    "control-plane nodes read: cp1 cp2\n"
    "candidate lines per node, before filtering: cp1=40 cp2=12\n"
)


def evidence(
    tmp_path: Path,
    logs: dict[str, str],
    audit: str | None,
    summary: str | None = SUMMARY,
) -> Path:
    for name, text in logs.items():
        (tmp_path / name).write_text(text)
    if audit is not None or summary is not None:
        (tmp_path / "audit").mkdir()
    if audit is not None:
        (tmp_path / "audit" / "apiserver-audit.jsonl").write_text(audit)
    if summary is not None:
        (tmp_path / "audit" / "summary.txt").write_text(summary)
    return tmp_path


def both(name: str, exec_verb: str = "get") -> str:
    return event("create", name, code=201) + event(exec_verb, name, "exec", 101)


def test_matching_records_are_complete(tmp_path):
    result = ec.check(evidence(
        tmp_path,
        {
            "node-shell-w1-1.log": header("node-shell-w1-aaaaa") + "output\n",
            # Two shells in the same second share a file; both count.
            "node-shell-w2-2.log": header("node-shell-w2-bbbbb", "w2") + "x\n"
            + header("node-shell-w2-ccccc", "w2"),
        },
        # WebSocket exec is a GET; SPDY a POST (create).
        both("node-shell-w1-aaaaa") + both("node-shell-w2-bbbbb", "create")
        + both("node-shell-w2-ccccc") + "not json\n",
    ))  # fmt: skip
    assert result["status"] == "complete", result["problems"]
    assert result["node_shell_logs"] == 3
    assert result["audit_node_shell_creates"] == 3
    assert result["audit_node_shell_execs"] == 3
    assert result["control_planes_without_lines"] == []


def test_logs_missing_from_the_audit_events_make_it_incomplete(tmp_path):
    result = ec.check(evidence(
        tmp_path,
        {"node-shell-w1-1.log": header("node-shell-w1-aaaaa"),
         "node-shell-w1-2.log": header("node-shell-w1-bbbbb")},
        both("node-shell-w1-aaaaa")
        # Not the operator's, a refused create, another namespace: none count.
        + event("create", "node-shell-w1-bbbbb", user="system:serviceaccount:x:y", code=201)
        + event("create", "node-shell-w1-bbbbb", code=403)
        + event("create", "node-shell-w1-bbbbb", ns="default", code=201),
    ))  # fmt: skip
    assert result["status"] == "incomplete"
    assert result["logs_without_audit_create"] == ["node-shell-w1-bbbbb"]
    assert result["logs_without_audit_exec"] == ["node-shell-w1-bbbbb"]
    assert "audit events are incomplete" in result["problems"][0]


def test_a_created_shell_without_a_log_is_reported(tmp_path):
    result = ec.check(evidence(tmp_path, {}, both("node-shell-w1-zzzzz")))
    assert result["status"] == "incomplete"
    assert result["audit_creates_without_log"] == ["node-shell-w1-zzzzz"]


@pytest.mark.parametrize(
    "marker",
    [
        "# purpose: collect-audit-log\n",
        # Before 0.4.2 the collector left only its command.
        "# command: sh -c $'for f in \"$1\"/audit*.log; do' sh /var/log/kubernetes/audit\n",
    ],
)
def test_the_collectors_own_shells_are_expected_to_be_missing(tmp_path, marker):
    result = ec.check(evidence(
        tmp_path,
        {"node-shell-cp1-1.log": header("node-shell-cp1-ccccc", "cp1") + marker,
         "node-shell-cp2-1.log": header("node-shell-cp2-ddddd", "cp2") + marker},
        both("node-shell-cp1-ccccc"),  # recorded for one, not the other
    ))  # fmt: skip
    assert result["status"] == "complete", result["problems"]
    assert result["node_shell_logs"] == 0
    assert result["collector_node_shells"] == 2


def test_a_silent_control_plane_makes_it_incomplete(tmp_path):
    result = ec.check(evidence(
        tmp_path, {}, "",
        summary="candidate lines per node, before filtering: cp1=40 cp2=0 cp3=\n",
    ))  # fmt: skip
    assert result["status"] == "incomplete"
    assert result["control_planes_without_lines"] == ["cp2", "cp3"]
    assert result["problems"] == ["no audit lines read from cp2, cp3"]


def test_no_audit_at_all_is_incomplete(tmp_path):
    result = ec.check(
        evidence(
            tmp_path, {"node-shell-w1-1.log": header("node-shell-w1-a")}, None, None
        )
    )
    assert result["status"] == "incomplete"
    assert result["audit_collected"] is False
    assert any("summary.txt" in p for p in result["problems"])


def test_cli(tmp_path, capsys):
    assert ec.main([str(evidence(tmp_path, {}, ""))]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "complete"
    assert ec.main([str(tmp_path / "missing")]) == 2
