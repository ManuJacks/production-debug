"""collect-audit-log keeps only an incident session's API audit events (ADR 010).

The script runs in the operator console. Here a fake kubectl lists the
control-plane nodes and a fake node-shell prints what each node's audit log
would yield, so the filter, the summary and the exit codes can be checked.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "collect-audit-log.sh"
AI = "system:serviceaccount:debug-system:prod-debug-sa"
OPERATOR = "system:serviceaccount:debug-operator:prod-debug-operator"
SINCE = "2026-12-04T19:00:00Z"

FAKE_KUBECTL = """#!/usr/bin/env bash
case "$*" in
  get\\ nodes\\ -l\\ node-role.kubernetes.io/control-plane*) printf '%b' "${FAKE_CP_NODES:-}" ;;
  get\\ rolebindings,clusterrolebindings*) [ -n "${FAKE_BINDINGS:-}" ] || exit 1; echo "$FAKE_BINDINGS" ;;
  get\\ secrets,configmaps*) printf '%b' "${FAKE_LABELLED:-}" ;;
  *) exit 1 ;;
esac
"""

# Records its arguments and environment, then prints the node's lines.
FAKE_NODE_SHELL = """#!/usr/bin/env bash
node="$1"; shift
echo "$node RECORD=${NODE_SHELL_RECORD_OUTPUT:-yes} PURPOSE=${NODE_SHELL_PURPOSE:-} $*" >>"$CALLS"
[ "$node" != "${FAKE_FAIL_NODE:-}" ] || exit 3
if [ -n "${FAKE_RUN_NODE_SCRIPT:-}" ]; then shift; exec "$@"; fi
cat "$AUDIT_FIXTURES/$node.log" 2>/dev/null
echo "node shell noise on stderr" >&2
"""


def event(audit_id, user, when="2026-12-04T19:05:00.000000Z", **ref):
    return json.dumps(
        {
            "auditID": audit_id,
            "requestReceivedTimestamp": when,
            "user": {"username": user},
            "verb": "get",
            "objectRef": ref,
        }
    )


@pytest.fixture
def run(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("kubectl", FAKE_KUBECTL), ("node-shell", FAKE_NODE_SHELL)):
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    fixtures = tmp_path / "fixtures"
    fixtures.mkdir()
    calls = tmp_path / "calls"
    calls.touch()

    def go(*args, nodes=(), logs=None, **extra):
        for node, lines in (logs or {}).items():
            (fixtures / f"{node}.log").write_text("\n".join(lines) + "\n")
        env = {
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "CALLS": str(calls),
            "AUDIT_FIXTURES": str(fixtures),
            "FAKE_CP_NODES": "".join(f"{n}\\n" for n in nodes),
            "PRODUCTION_DEBUG_INCIDENT_ID": "SIM-1",
            "INCIDENT_SESSION_STARTED": SINCE,
            **extra,
        }
        result = subprocess.run(
            ["bash", str(SCRIPT), *args], capture_output=True, text=True, env=env
        )
        out = Path(args[0]) if args else None
        events = []
        if out and (out / "apiserver-audit.jsonl").exists():
            events = [
                json.loads(line)
                for line in (out / "apiserver-audit.jsonl").read_text().splitlines()
            ]
        result.events = events
        result.summary = (
            (out / "summary.txt").read_text()
            if out and (out / "summary.txt").exists()
            else ""
        )
        result.calls = calls.read_text().splitlines()
        return result

    run.tmp = tmp_path
    return go


def test_keeps_only_the_sessions_events_in_time_order(run, tmp_path):
    cp1 = [
        event("3", AI, "2026-12-04T19:10:00.000000Z", resource="pods", namespace="kif"),
        event("1", OPERATOR, resource="nodes", name="tf-ha-worker1"),
        event("x-old", AI, "2026-12-04T18:50:00.000000Z", resource="pods"),
        event("x-node", "system:node:tf-ha-worker1", resource="pods",
              namespace="debug-operator", name="node-shell-w1-abcde"),
        event("x-ctrl", "system:kube-controller-manager", resource="pods",
              namespace="debug-operator"),
        event("x-other", "kubernetes-admin", resource="pods", namespace="app-team-a"),
        "not json: node-shell noise",
    ]  # fmt: skip
    cp2 = [
        event("2", "kubernetes-admin", resource="pods", subresource="exec",
              namespace="debug-operator", name="prod-debug-operator"),
        event("4", "kubernetes-admin", "2026-12-04T19:11:00.000000Z",
              resource="clusterrolebindings", name="prod-debug-operator"),
        event("5", "kubernetes-admin", "2026-12-04T19:12:00.000000Z",
              resource="pods", namespace="debug-system", name="prod-debug-mcp"),
        event("6", "kubernetes-admin", "2026-12-04T19:13:00.000000Z",
              resource="secrets", namespace="debug-system", name="prod-debug-jenkins"),
        event("x-sa-token", "kubernetes-admin", resource="secrets",
              namespace="debug-system", name="other-secret"),
        event("1", OPERATOR, resource="nodes", name="tf-ha-worker1"),  # duplicate
    ]  # fmt: skip
    out = tmp_path / "audit"
    result = run(str(out), nodes=["cp1", "cp2"], logs={"cp1": cp1, "cp2": cp2})
    assert result.returncode == 0, result.stderr
    assert [e["auditID"] for e in result.events] == ["1", "2", "3", "4", "5", "6"]
    assert "events: 6" in result.summary
    assert "control-plane nodes read: cp1 cp2" in result.summary
    assert "audit policy decides" in result.summary


def test_reads_each_node_through_node_shell_without_logging_the_raw_stream(
    run, tmp_path
):
    result = run(str(tmp_path / "audit"), nodes=["cp1"], logs={"cp1": []})
    assert result.returncode == 0, result.stderr
    call = "\n".join(result.calls)  # the node script spans several lines
    assert call.startswith("cp1 RECORD=no PURPOSE=collect-audit-log -- sh -c ")
    assert call.count("cp1 RECORD=") == 1
    # The window opens 2 minutes before the session started, as an epoch.
    assert call.endswith(" sh /var/log/kubernetes/audit 1796410680")


def test_window_allows_two_minutes_of_clock_difference(run, tmp_path):
    early = event("e", AI, "2026-12-04T18:58:30.000000Z", resource="pods")
    result = run(str(tmp_path / "audit"), nodes=["cp1"], logs={"cp1": [early]})
    assert [e["auditID"] for e in result.events] == ["e"]


def test_a_node_that_cannot_be_read_fails_but_keeps_the_rest(run, tmp_path):
    ok = [event("1", AI, resource="pods")]
    result = run(
        str(tmp_path / "audit"),
        nodes=["cp1", "cp2"],
        logs={"cp1": ok},
        FAKE_FAIL_NODE="cp2",
    )
    assert result.returncode == 1
    assert [e["auditID"] for e in result.events] == ["1"]
    assert "NOT read: cp2 (exit 3)" in result.summary


def test_no_control_plane_nodes_means_a_managed_control_plane(run, tmp_path):
    result = run(str(tmp_path / "audit"), nodes=[])
    assert result.returncode == 0, result.stderr
    assert result.events == []
    assert "provider holds the audit log" in result.summary


@pytest.mark.parametrize(
    "args, extra",
    [
        ((), {}),
        (("out", "yesterday"), {}),
        (("out",), {"INCIDENT_SESSION_STARTED": ""}),
        (("out", "2026-12-04T19:00:00+01:00"), {}),
        (("out",), {"AUDIT_LOG_DIR": "relative/path"}),
        (("out",), {"AUDIT_LOG_DIR": "/var/log;rm -rf /"}),
    ],
)
def test_refusals(run, tmp_path, args, extra):
    args = tuple(str(tmp_path / a) if a == "out" else a for a in args)
    result = run(*args, **extra)
    assert result.returncode == 2
    assert result.calls == []


def _bindings(*items):
    return json.dumps(
        {
            "items": [
                {
                    "metadata": {
                        "name": name,
                        "creationTimestamp": created,
                        "annotations": {"production-debug/ticket": ticket},
                    }
                }
                for name, created, ticket in items
            ]
        }
    )


def test_window_opens_at_the_first_session_object_by_server_clock(run, tmp_path):
    # The host clock said 19:00:00, but the API server created the session's
    # first grant at 19:21:07. Events from just before it (a test run of the
    # admission policies, say) must stay out.
    lines = [
        event("before", "kubernetes-admin", "2026-12-04T19:19:15.000000Z",
              resource="clusterrolebindings", name="prod-debug-breakglass"),
        event("margin", AI, "2026-12-04T19:20:58.000000Z", resource="pods"),
        event("in", OPERATOR, "2026-12-04T19:21:30.000000Z", resource="pods",
              namespace="debug-operator"),
    ]  # fmt: skip
    result = run(
        str(tmp_path / "audit"),
        nodes=["cp1"],
        logs={"cp1": lines},
        FAKE_BINDINGS=_bindings(
            ("prod-debug-operator", "2026-12-04T19:21:09Z", "SIM-1"),
            ("prod-debug-reader", "2026-12-04T19:21:07Z", "SIM-1"),
            ("prod-debug-reader", "2026-12-04T18:00:00Z", "SIM-OLD"),
        ),
        FAKE_LABELLED="2026-12-04T19:21:08Z\\n",
    )
    assert result.returncode == 0, result.stderr
    assert [e["auditID"] for e in result.events] == ["margin", "in"]
    assert (
        "first session object created (API server clock) 2026-12-04T19:21:07Z"
        in result.summary
    )
    assert "from 2026-12-04T19:20:57Z" in result.summary


def test_a_labelled_secret_can_be_the_first_object(run, tmp_path):
    result = run(
        str(tmp_path / "audit"),
        nodes=[],
        FAKE_BINDINGS=_bindings(
            ("prod-debug-operator", "2026-12-04T19:21:09Z", "SIM-1")
        ),
        FAKE_LABELLED="2026-12-04T19:21:01Z\\n",
    )
    assert result.returncode == 0, result.stderr
    assert "from 2026-12-04T19:20:51Z" in result.summary


def test_an_explicit_since_is_used_exactly(run, tmp_path):
    result = run(
        str(tmp_path / "audit"),
        "2026-12-04T19:30:00Z",
        nodes=[],
        FAKE_BINDINGS=_bindings(
            ("prod-debug-operator", "2026-12-04T19:21:09Z", "SIM-1")
        ),
    )
    assert result.returncode == 0, result.stderr
    assert "from 2026-12-04T19:30:00Z (given" in result.summary


def test_falls_back_to_the_host_clock_with_a_wider_margin(run, tmp_path):
    result = run(str(tmp_path / "audit"), nodes=[])
    assert result.returncode == 0, result.stderr
    assert "session start (host clock) 2026-12-04T19:00:00Z, less 120s" in (
        result.summary
    )


def test_the_node_script_reads_audit_files_that_contain_nul_bytes(run, tmp_path):
    """A node that stopped mid-write leaves NUL runs in audit.log. GNU grep
    then calls the file binary and prints no lines: the node was "read" but
    gave nothing. Seen on the KIF lab on 2026-12-04."""
    audit_dir = tmp_path / "node-audit"
    audit_dir.mkdir()
    before = event("1", AI, resource="pods")
    after = event("2", OPERATOR, resource="pods", subresource="exec")
    (audit_dir / "audit.log").write_bytes(
        (before + "\n").encode() + b"\0" * 512 + (after + "\n").encode()
    )
    out = tmp_path / "audit"
    result = run(
        str(out),
        "2020-01-01T00:00:00Z",
        nodes=["cp1"],
        AUDIT_LOG_DIR=str(audit_dir),
        FAKE_RUN_NODE_SCRIPT="1",
    )
    assert result.returncode == 0, result.stderr
    assert [e["auditID"] for e in result.events] == ["1", "2"]
    assert "candidate lines per node, before filtering: cp1=2" in result.summary


def test_the_node_script_reports_a_node_without_audit_files(run, tmp_path):
    empty = tmp_path / "no-audit"
    empty.mkdir()
    result = run(
        str(tmp_path / "audit"),
        "2020-01-01T00:00:00Z",
        nodes=["cp1"],
        AUDIT_LOG_DIR=str(empty),
        FAKE_RUN_NODE_SCRIPT="1",
    )
    assert result.returncode == 1
    assert "NOT read: cp1 (exit 3)" in result.summary
