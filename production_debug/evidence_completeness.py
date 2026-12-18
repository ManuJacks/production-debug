"""Cross-check an incident session's evidence before it is bundled.

Postmortem 2026-12-04, action 1: two records written by different systems
should agree, and when they do not, one of them is incomplete. In the
2026-12-04 rehearsals the API server's audit events held 11 node-shell
creations for 26 node-shell logs, and nobody noticed until a release.

Checks, on the operator's evidence directory:

- every node-shell session (its header is written after its pod was created
  and Ready) has that pod's creation and an exec into it in the audit events;
- every node-shell pod the audit events show created has a log;
- every control-plane node contributed audit lines (audit/summary.txt).

collect-audit-log reads each control plane through node-shell, so its own
last shells can be recorded by an API server it has already read. Those
sessions (``# purpose: collect-audit-log``, or before 0.4.2 the collector's
command, which reads ``audit*.log``) are counted apart, and missing audit
events for them are expected. A log file can hold more than one session:
two shells started on one node in the same second share a file name.

Prints one JSON object. ``close`` records it in session.json and warns on a
mismatch; it does not stop the close, because incomplete evidence is still
evidence.

Usage: python3 -m production_debug.evidence_completeness EVIDENCE_DIR
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

OPERATOR = "system:serviceaccount:debug-operator:prod-debug-operator"
NAMESPACE = "debug-operator"
_HEADER_RE = re.compile(
    r"^# incident=\S+ node=(?P<node>\S+) pod=(?P<pod>node-shell-[a-z0-9-]+) started=\S+$"
)
_COLLECTOR_PURPOSE = "# purpose: collect-audit-log"
_COLLECTOR_COMMAND = "/audit*.log"
_COUNTS_RE = re.compile(
    r"^candidate lines per node, before filtering:\s*(?P<counts>.*)$"
)


def node_shell_logs(evidence: Path) -> tuple[set[str], set[str]]:
    """Pods of the node-shell sessions in the logs: the operator's, the collector's."""
    sessions: dict[str, bool] = {}
    for log in sorted(evidence.glob("node-shell-*.log")):
        current = None
        with log.open(encoding="utf-8", errors="replace") as handle:
            for raw in handle:
                line = raw.rstrip("\n")
                match = _HEADER_RE.match(line.strip())
                if match:
                    current = match["pod"]
                    sessions.setdefault(current, False)
                elif current and (
                    line == _COLLECTOR_PURPOSE
                    or (line.startswith("# command:") and _COLLECTOR_COMMAND in line)
                ):
                    sessions[current] = True
    operator = {pod for pod, is_collector in sessions.items() if not is_collector}
    collector = {pod for pod, is_collector in sessions.items() if is_collector}
    return operator, collector


def audit_node_shells(audit_file: Path) -> tuple[set[str], set[str]]:
    """Node-shell pods the operator created, and exec'd into, per the audit events."""
    created: set[str] = set()
    execed: set[str] = set()
    with audit_file.open(encoding="utf-8", errors="replace") as handle:
        for line in handle:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            ref = event.get("objectRef") or {}
            name = ref.get("name") or ""
            if (
                (event.get("user") or {}).get("username") != OPERATOR
                or ref.get("resource") != "pods"
                or ref.get("namespace") != NAMESPACE
                or not name.startswith("node-shell-")
            ):
                continue
            code = (event.get("responseStatus") or {}).get("code")
            failed = isinstance(code, int) and code >= 300
            subresource = ref.get("subresource")
            verb = event.get("verb")
            if subresource == "exec" and verb in ("get", "create"):
                # Over WebSocket an exec is a GET; over SPDY a POST.
                execed.add(name)
            elif subresource is None and verb == "create" and not failed:
                created.add(name)
    return created, execed


def silent_control_planes(summary_file: Path) -> list[str] | None:
    """Control-plane nodes with no candidate audit lines; None if not stated."""
    for line in summary_file.read_text(encoding="utf-8", errors="replace").splitlines():
        match = _COUNTS_RE.match(line.strip())
        if not match:
            continue
        silent = []
        for item in match["counts"].split():
            node, _, count = item.partition("=")
            if not count.isdigit() or int(count) == 0:
                silent.append(node)
        return sorted(silent)
    return None


def check(evidence: Path) -> dict[str, Any]:
    logs, collector = node_shell_logs(evidence)
    result: dict[str, Any] = {
        "node_shell_logs": len(logs),
        "collector_node_shells": len(collector),
    }
    problems: list[str] = []
    audit_file = evidence / "audit" / "apiserver-audit.jsonl"
    if not audit_file.is_file():
        result["audit_collected"] = False
        problems.append(
            "no audit events were collected, so nothing could be cross-checked"
        )
    else:
        result["audit_collected"] = True
        created, execed = audit_node_shells(audit_file)
        result["audit_node_shell_creates"] = len(created)
        result["audit_node_shell_execs"] = len(execed)
        result["logs_without_audit_create"] = sorted(logs - created)
        result["logs_without_audit_exec"] = sorted(logs - execed)
        result["audit_creates_without_log"] = sorted(created - logs - collector)
        if result["logs_without_audit_create"] or result["logs_without_audit_exec"]:
            problems.append(
                "node-shell logs without their pod's creation or exec in the audit "
                "events: the audit events are incomplete"
            )
        if result["audit_creates_without_log"]:
            problems.append(
                "node-shell pods created without a log: the pod may never have "
                "become Ready, or its log is missing"
            )
    summary_file = evidence / "audit" / "summary.txt"
    silent = silent_control_planes(summary_file) if summary_file.is_file() else None
    if silent is None:
        problems.append("audit/summary.txt does not give per-node line counts")
    else:
        result["control_planes_without_lines"] = silent
        if silent:
            problems.append(f"no audit lines read from {', '.join(silent)}")
    result["status"] = "incomplete" if problems else "complete"
    result["problems"] = problems
    return result


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1 or not Path(args[0]).is_dir():
        print(
            "usage: python3 -m production_debug.evidence_completeness EVIDENCE_DIR",
            file=sys.stderr,
        )
        return 2
    print(json.dumps(check(Path(args[0])), sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
