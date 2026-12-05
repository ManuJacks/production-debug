"""Incident timings and MTTR from verified bundles (production_debug.incident_timings)."""

from __future__ import annotations

import io
import json
import subprocess
import tarfile
from pathlib import Path

import pytest

from production_debug import incident_timings as it

ROOT = Path(__file__).resolve().parent.parent
BUNDLER = ROOT / "scripts" / "incident_bundle.sh"


def bundle(
    tmp_path: Path,
    incident: str,
    session: dict,
    history: str = "",
    calls: tuple[str, ...] = (),
    diagnoses: tuple[str, ...] = (),
) -> Path:
    """A real bundle, built by incident_bundle.sh as close builds it."""
    evidence = tmp_path / incident / "operator"
    (evidence / "mcp").mkdir(parents=True)
    (evidence / "session.json").write_text(
        json.dumps({"incident_id": incident, **session})
    )
    (evidence / "bash_history").write_text(history)
    (evidence / "mcp" / "debug.log").write_text(
        "".join(
            json.dumps({"event": "tool_call", "ts": t, "tool": "k8s_list_pods"}) + "\n"
            for t in calls
        )
        + "not json\n"
        + json.dumps({"event": "server_start", "ts": "2026-12-05T00:00:00Z"})
        + "\n"
    )
    (evidence / "mcp" / "diagnoses.jsonl").write_text(
        "".join(json.dumps({"recorded_at": t}) + "\n" for t in diagnoses)
    )
    out = tmp_path / incident / "out"
    result = subprocess.run(
        ["bash", str(BUNDLER), str(out), str(evidence), "--name", incident],
        capture_output=True,
        text=True,
        cwd=tmp_path,
    )
    assert result.returncode == 0, result.stderr
    (path,) = out.glob("*.tar.gz")
    return path


FULL = {
    "session_started": "2026-12-05T10:05:00Z",
    "closed_at": "2026-12-05T10:40:00Z",
    "detected_at": "2026-12-05T10:00:00Z",
    "recovered_at": "2026-12-05T10:30:00Z",
}


def test_full_timeline_from_a_verified_bundle(tmp_path):
    archive = bundle(
        tmp_path,
        "SIM-1",
        FULL,
        history="#1796465400\nkubectl get pods\n#1796465100\nnode-shell w1\n",
        calls=("2026-12-05T10:05:20Z", "2026-12-05T10:05:10Z"),
        diagnoses=("2026-12-05T10:07:00Z",),
    )
    t = it.timeline_from_archive(archive)
    assert t.incident_id == "SIM-1"
    assert len(t.fingerprint) == 64
    assert t.times["first_ai_call"] == "2026-12-05T10:05:10Z"
    # 1796465100 = 2026-12-05T10:05:00Z: the earliest stamp, not the first line.
    assert t.times["first_operator_command"] == "2026-12-05T10:05:00Z"
    assert t.durations == {
        "time_to_engage": 300,
        "time_to_ai_diagnosis": 120,
        "time_to_operator_command": 0,
        "time_to_recover": 1800,
        "session_length": 2100,
    }
    assert (t.ai_calls, t.operator_commands) == (2, 2)
    assert t.problems == []


def test_no_recovery_time_is_reported_not_guessed(tmp_path):
    archive = bundle(
        tmp_path,
        "SIM-2",
        {
            "session_started": "2026-12-05T10:05:00Z",
            "closed_at": "2026-12-05T10:06:00Z",
            "detected_at": "",
            "recovered_at": "",
        },
    )
    t = it.timeline_from_archive(archive)
    assert "time_to_recover" not in t.durations
    assert "time_to_engage" not in t.durations
    assert any("no time to recover" in p for p in t.problems)
    assert it.summarize([t])["mttr_s"] is None


def test_times_file_fills_gaps_but_never_overrides_the_bundle(tmp_path):
    old = bundle(
        tmp_path,
        "SIM-3",
        {
            "session_started": "2026-12-05T10:05:00Z",
            "closed_at": "2026-12-05T10:20:00Z",
        },
    )
    new = bundle(tmp_path, "SIM-4", FULL)
    times = tmp_path / "times.csv"
    times.write_text(
        "incident_id,detected_at,recovered_at\n"
        "SIM-3,2026-12-05T10:01:00Z,2026-12-05T10:11:00Z\n"
        "SIM-4,2026-12-05T09:00:00Z,2026-12-05T11:00:00Z\n"
    )
    supplied = it.read_times(times)
    a, b = (it.timeline_from_archive(p, supplied) for p in (old, new))
    assert a.durations["time_to_recover"] == 600
    assert any("supplied by --times" in p for p in a.problems)
    assert b.durations["time_to_recover"] == 1800
    s = it.summarize([a, b])
    assert s["mttr_s"] == 1200
    assert s["time_to_recover"] == {
        "incidents": 2,
        "median_s": 1200,
        "mean_s": 1200,
        "max_s": 1800,
    }


def test_negative_durations_are_flagged_and_left_out(tmp_path):
    archive = bundle(
        tmp_path, "SIM-5", {**FULL, "recovered_at": "2026-12-05T09:00:00Z"}
    )
    t = it.timeline_from_archive(archive)
    assert "time_to_recover" not in t.durations
    assert any("time_to_recover is negative" in p for p in t.problems)


def _rewrite_session(archive: Path, dest: Path, **changes: str) -> None:
    """Copy a bundle, changing fields of its session.json."""
    with tarfile.open(archive) as src, tarfile.open(dest, "w:gz") as dst:
        for member in src.getmembers():
            data = src.extractfile(member) if member.isfile() else None
            if member.name.endswith("session.json"):
                session = {**json.loads(data.read()), **changes}
                body = json.dumps(session).encode()
                member.size = len(body)
                data = io.BytesIO(body)
            dst.addfile(member, data)


def test_a_bundle_changed_after_close_is_refused(tmp_path, capsys):
    archive = bundle(tmp_path, "SIM-6", FULL)
    assert it.main([str(archive)]) == 0
    capsys.readouterr()
    # Make recovery look 29 minutes faster, keeping the close-time record.
    original = archive.read_bytes()
    _rewrite_session(
        archive, tmp_path / "t.tar.gz", recovered_at="2026-12-05T10:01:00Z"
    )
    archive.write_bytes((tmp_path / "t.tar.gz").read_bytes())
    assert archive.read_bytes() != original
    assert it.main([str(archive)]) == 1
    assert "has changed since close" in capsys.readouterr().err


def test_a_bundle_without_its_close_record_is_reported_unchecked(tmp_path):
    archive = bundle(tmp_path, "SIM-9", FULL)
    archive.with_name(archive.name.replace(".tar.gz", ".verification.json")).unlink()
    t = it.timeline_from_archive(archive)
    assert t.problems == [
        "not checked against close: no .verification.json beside the bundle"
    ]


def test_an_unsafe_bundle_is_refused(tmp_path, capsys):
    archive = bundle(tmp_path, "SIM-10", FULL)
    _rewrite_session(
        archive, tmp_path / "bad.tar.gz", notes="token=abcdefghijklmnopqrst"
    )
    assert it.main([str(tmp_path / "bad.tar.gz")]) == 1
    assert "failed verification" in capsys.readouterr().err


def test_bad_times_file_is_refused(tmp_path, capsys):
    archive = bundle(tmp_path, "SIM-7", FULL)
    times = tmp_path / "t.csv"
    times.write_text("incident_id,detected_at,recovered_at\nSIM-7,yesterday,\n")
    assert it.main([str(archive), "--times", str(times)]) == 1
    assert "not a UTC time" in capsys.readouterr().err


def test_cli_text_and_json(tmp_path, capsys):
    archive = bundle(tmp_path, "SIM-8", FULL, diagnoses=("2026-12-05T10:05:30Z",))
    assert it.main([str(archive)]) == 0
    text = capsys.readouterr().out
    assert "SIM-8" in text and "MTTR" in text and "30m00s" in text
    assert it.main([str(archive), "--format", "json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["summary"]["mttr_s"] == 1800
    assert data["incidents"][0]["durations"]["time_to_ai_diagnosis"] == 30


@pytest.mark.parametrize(
    ("value", "ok"),
    [
        ("2026-12-05T10:00:00Z", True),
        ("2026-12-05T10:00:00.123456Z", True),
        ("2026-12-05T10:00:00+01:00", False),
        ("2026-02-30T10:00:00Z", False),
        ("", False),
        (None, False),
    ],
)
def test_parse_time(value, ok):
    assert (it.parse_time(value) is not None) is ok


def test_incomplete_evidence_at_close_is_reported(tmp_path):
    archive = bundle(
        tmp_path, "SIM-11", {**FULL, "evidence_completeness": {"status": "incomplete"}}
    )
    t = it.timeline_from_archive(archive)
    assert "close found the evidence incomplete (session.json)" in t.problems
    assert t.durations["time_to_recover"] == 1800
