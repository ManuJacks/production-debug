"""Incident timings and MTTR from verified incident-session bundles.

Every time comes from evidence in the bundle, never from a guess
(docs/incident-timings.md):

- ``detected_at`` and ``recovered_at``: stated by the person who closed the
  session (``incident-session.sh close --detected-at ... --recovered-at
  ...``), recorded in ``session.json``. For a bundle closed without them,
  ``--times`` may supply them; the bundle's own values always win.
- ``session_started`` and ``closed_at``: ``session.json``.
- ``first_ai_call``: the first tool call in the MCP debug log.
- ``first_diagnosis``: the first ``record_diagnosis`` in ``diagnoses.jsonl``.
- ``first_operator_command``: the first timestamped command in the operator's
  bash history.

A bundle that fails verification is refused, as in incident_record. So is
one whose fingerprint differs from the one ``close`` recorded beside it
(``<bundle>.verification.json``, written in the operator pod): verification
alone proves a bundle safe, not unchanged. A bundle with no such record is
reported as unchecked. Someone who can rewrite both files is not detected
until bundles are signed.

Usage:
  python3 -m production_debug.incident_timings BUNDLE.tar.gz [...] \\
      [--times times.csv] [--format text|json]

times.csv has a header row: incident_id,detected_at,recovered_at
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import statistics
import sys
import tempfile
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from production_debug.bundle_verifier import (
    BundleVerificationError,
    verify_bundle_archive,
)

# Milestones, in the order an incident normally passes them.
MILESTONES = (
    "detected_at",
    "session_started",
    "first_ai_call",
    "first_diagnosis",
    "first_operator_command",
    "recovered_at",
    "closed_at",
)
# Durations: name -> (from milestone, to milestone).
DURATIONS = {
    "time_to_engage": ("detected_at", "session_started"),
    "time_to_ai_diagnosis": ("session_started", "first_diagnosis"),
    "time_to_operator_command": ("session_started", "first_operator_command"),
    "time_to_recover": ("detected_at", "recovered_at"),
    "session_length": ("session_started", "closed_at"),
}
_TIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z$")
_EPOCH_RE = re.compile(r"^#(\d{9,11})$")


class TimingsError(Exception):
    pass


@dataclass
class Timeline:
    incident_id: str
    bundle: str
    fingerprint: str
    times: dict[str, str] = field(default_factory=dict)
    durations: dict[str, float] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)
    ai_calls: int = 0
    operator_commands: int = 0


def parse_time(value: Any) -> datetime | None:
    """A UTC time in the formats the bundle uses; None for anything else."""
    if not isinstance(value, str) or not _TIME_RE.match(value):
        return None
    try:
        return datetime.strptime(value[:19], "%Y-%m-%dT%H:%M:%S").replace(
            tzinfo=timezone.utc
        )
    except ValueError:
        return None


def _iso(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    records = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def _earliest(values: list[datetime]) -> datetime | None:
    return min(values) if values else None


def _session_dir(root: Path) -> Path:
    found = sorted(root.rglob("session.json"))
    if not found:
        raise TimingsError("bundle has no session.json: not an incident-session bundle")
    return found[0].parent


def build_timeline(
    evidence: Path,
    bundle: str,
    fingerprint: str,
    supplied: dict[str, str] | None = None,
) -> Timeline:
    """The timeline of one incident session's evidence directory."""
    session = json.loads((evidence / "session.json").read_text(encoding="utf-8"))
    timeline = Timeline(
        incident_id=str(session.get("incident_id", "")),
        bundle=bundle,
        fingerprint=fingerprint,
    )
    moments: dict[str, datetime | None] = {
        key: parse_time(session.get(key))
        for key in ("session_started", "closed_at", "detected_at", "recovered_at")
    }
    for key, value in (supplied or {}).items():
        if moments.get(key) is None and parse_time(value) is not None:
            moments[key] = parse_time(value)
            timeline.problems.append(f"{key} supplied by --times, not by the bundle")

    calls = [
        r
        for r in _jsonl(evidence / "mcp" / "debug.log")
        if r.get("event") == "tool_call"
    ]
    timeline.ai_calls = len(calls)
    moments["first_ai_call"] = _earliest(
        [t for t in (parse_time(r.get("ts")) for r in calls) if t]
    )
    moments["first_diagnosis"] = _earliest(
        [
            t
            for t in (
                parse_time(r.get("recorded_at"))
                for r in _jsonl(evidence / "mcp" / "diagnoses.jsonl")
            )
            if t
        ]
    )
    history = evidence / "bash_history"
    stamps: list[datetime] = []
    if history.is_file():
        for line in history.read_text(encoding="utf-8", errors="replace").splitlines():
            match = _EPOCH_RE.match(line.strip())
            if match:
                stamps.append(datetime.fromtimestamp(int(match[1]), tz=timezone.utc))
    timeline.operator_commands = len(stamps)
    moments["first_operator_command"] = _earliest(stamps)

    timeline.times = {k: _iso(moments[k]) for k in MILESTONES if moments.get(k)}
    for name, (start, end) in DURATIONS.items():
        a, b = moments.get(start), moments.get(end)
        if a is None or b is None:
            continue
        seconds = (b - a).total_seconds()
        if seconds < 0:
            timeline.problems.append(f"{name} is negative: {end} is before {start}")
            continue
        timeline.durations[name] = seconds
    completeness = session.get("evidence_completeness")
    if isinstance(completeness, dict) and completeness.get("status") == "incomplete":
        timeline.problems.append("close found the evidence incomplete (session.json)")
    if "time_to_recover" not in timeline.durations:
        timeline.problems.append(
            "no time to recover: the bundle does not record both detected_at and recovered_at"
        )
    return timeline


def timeline_from_archive(
    archive: Path, supplied: dict[str, dict[str, str]] | None = None
) -> Timeline:
    """Verify the archive, then build its timeline."""
    with tempfile.TemporaryDirectory(prefix="production-debug-timings-") as tmp:
        try:
            report = verify_bundle_archive(archive, Path(tmp) / "x")
        except BundleVerificationError as exc:
            raise TimingsError(f"{archive.name} failed verification: {exc}") from exc
        fingerprint = report["bundle_fingerprint_sha256"]
        recorded = _recorded_fingerprint(archive)
        if recorded is not None and recorded != fingerprint:
            raise TimingsError(
                f"{archive.name} has changed since close: its fingerprint is "
                f"{fingerprint[:12]}..., close recorded {recorded[:12]}..."
            )
        evidence = _session_dir(Path(tmp) / "x")
        incident = json.loads(
            (evidence / "session.json").read_text(encoding="utf-8")
        ).get("incident_id", "")
        timeline = build_timeline(
            evidence, archive.name, fingerprint, (supplied or {}).get(str(incident))
        )
        if recorded is None:
            timeline.problems.append(
                "not checked against close: no .verification.json beside the bundle"
            )
        return timeline


def _recorded_fingerprint(archive: Path) -> str | None:
    """The fingerprint close recorded for this bundle, if its report is beside it."""
    name = archive.name.removesuffix(".tar.gz")
    report = archive.with_name(f"{name}.verification.json")
    if not report.is_file():
        return None
    try:
        value = json.loads(report.read_text(encoding="utf-8")).get(
            "bundle_fingerprint_sha256"
        )
    except (OSError, ValueError) as exc:
        raise TimingsError(f"{report.name} is unreadable: {exc}") from exc
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
        raise TimingsError(f"{report.name} has no valid bundle_fingerprint_sha256")
    return value


def summarize(timelines: list[Timeline]) -> dict[str, Any]:
    """Median, mean and maximum of each duration, over the incidents that have it."""
    summary: dict[str, Any] = {"incidents": len(timelines)}
    for name in DURATIONS:
        values = [t.durations[name] for t in timelines if name in t.durations]
        summary[name] = (
            {
                "incidents": len(values),
                "median_s": statistics.median(values),
                "mean_s": statistics.fmean(values),
                "max_s": max(values),
            }
            if values
            else {"incidents": 0}
        )
    # MTTR: the mean time to recover, from detection to restored service.
    summary["mttr_s"] = summary["time_to_recover"].get("mean_s")
    return summary


def read_times(path: Path) -> dict[str, dict[str, str]]:
    supplied: dict[str, dict[str, str]] = {}
    with path.open(newline="", encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            incident = (row.get("incident_id") or "").strip()
            if not incident:
                continue
            for key in ("detected_at", "recovered_at"):
                value = (row.get(key) or "").strip()
                if value and parse_time(value) is None:
                    raise TimingsError(
                        f"--times: {incident} {key} '{value}' is not a UTC time"
                    )
                if value:
                    supplied.setdefault(incident, {})[key] = value
    return supplied


def _fmt(seconds: float | None) -> str:
    if seconds is None:
        return "-"
    seconds = round(seconds)
    if seconds < 60:
        return f"{seconds}s"
    minutes, secs = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m{secs:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02d}m"


def render_text(timelines: list[Timeline], summary: dict[str, Any]) -> str:
    columns = list(DURATIONS)
    header = ["incident", *columns, "ai_calls", "op_cmds"]
    rows = [
        [
            t.incident_id,
            *(_fmt(t.durations.get(c)) for c in columns),
            str(t.ai_calls),
            str(t.operator_commands),
        ]
        for t in timelines
    ]
    widths = [max(len(r[i]) for r in [header, *rows]) for i in range(len(header))]
    out = ["  ".join(h.ljust(w) for h, w in zip(header, widths, strict=True))]
    out += ["  ".join(v.ljust(w) for v, w in zip(r, widths, strict=True)) for r in rows]
    out.append("")
    for name in columns:
        s = summary[name]
        if s["incidents"]:
            out.append(
                f"{name}: median {_fmt(s['median_s'])}, mean {_fmt(s['mean_s'])}, "
                f"max {_fmt(s['max_s'])} ({s['incidents']} of {summary['incidents']} incidents)"
            )
        else:
            out.append(f"{name}: no incident records it")
    out.append(
        f"MTTR (mean time to recover, detection to restored service): {_fmt(summary['mttr_s'])}"
    )
    notes = [f"{t.incident_id}: {p}" for t in timelines for p in t.problems]
    if notes:
        out += ["", "Notes:", *(f"  {n}" for n in notes)]
    return "\n".join(out) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Incident timings and MTTR from verified incident-session bundles."
    )
    parser.add_argument("archives", type=Path, nargs="+")
    parser.add_argument(
        "--times",
        type=Path,
        help="CSV of incident_id,detected_at,recovered_at for bundles closed without them",
    )
    parser.add_argument("--format", choices=("text", "json"), default="text")
    args = parser.parse_args(argv)
    try:
        supplied = read_times(args.times) if args.times else {}
        timelines = [timeline_from_archive(a, supplied) for a in args.archives]
    except (TimingsError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    timelines.sort(key=lambda t: t.times.get("session_started", ""))
    summary = summarize(timelines)
    if args.format == "json":
        print(
            json.dumps(
                {"incidents": [asdict(t) for t in timelines], "summary": summary},
                indent=2,
            )
        )
    else:
        print(render_text(timelines, summary), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
