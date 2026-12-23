"""Judged-e2e driver — snapshot + assertion helpers (Phase C task 7)."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from gateway.app import create_app
from gateway.e2e_driver import cron_at_ts_matches, snapshot_app, todos_contain

from ._fixtures import build_test_config


def _app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("FITT_HOME", str(tmp_path))
    monkeypatch.setenv("FITT_SKIP_SHELL_PROBE", "1")
    cfg = build_test_config(tmp_path, memory_enabled=True)
    cfg.server.boot_probe_enabled = False
    return create_app(cfg)


def test_snapshot_reads_cron_and_empty_todos(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _app(tmp_path, monkeypatch)
    from gateway.cron import CronJob, parse_schedule_spec

    sched = parse_schedule_spec("at 2026-07-03T09:00:00Z")
    app.state.cron.add(
        CronJob(
            id="",
            name="reminder",
            message="call the doctor",
            schedule=sched,
            session_key="main",
            created_by_client="cli",
        )
    )

    snap = snapshot_app(app)
    jobs = snap["cron_jobs"]
    assert any(j["schedule_kind"] == "at" and j["at_ts"] is not None for j in jobs)
    # Phase E: create_app now provisions todos.md (the template), so the
    # snapshot sees the header but no actual items.
    assert "## Open" in snap["todos_text"]
    assert not todos_contain(snap, "call the doctor")
    assert "event_kinds" in snap


def test_cron_at_ts_matches_helper() -> None:
    target = datetime.fromisoformat("2026-07-03T09:00:00+00:00").timestamp()
    snap = {"cron_jobs": [{"schedule_kind": "at", "at_ts": target}]}
    assert cron_at_ts_matches(snap, target, tolerance_s=900)
    assert cron_at_ts_matches(snap, target + 600, tolerance_s=900)  # within tolerance
    assert not cron_at_ts_matches(snap, target + 100_000, tolerance_s=900)
    # an interval cron doesn't count as a one-shot reminder
    assert not cron_at_ts_matches(
        {"cron_jobs": [{"schedule_kind": "every", "at_ts": None}]}, target
    )


def test_todos_contain_helper() -> None:
    assert todos_contain({"todos_text": "- Call the Doctor\n"}, "call the doctor")
    assert not todos_contain({"todos_text": ""}, "anything")
    assert not todos_contain({}, "anything")


def _completed(log: Any, session_key: str, latency_ms: int) -> None:
    from gateway.turn_events import record_llm_call_completed

    record_llm_call_completed(
        log,
        "t1",
        session_key,
        model="m",
        latency_ms=latency_ms,
        in_tokens=100,
        out_tokens=10,
        finish_reason="stop",
        tool_calls_count=0,
        cost_usd=None,
    )


def test_model_calls_in_run_reads_every_session_but_the_warm_up(tmp_path: Path) -> None:
    """Every model call the run made counts: the graded turn, a scenario's
    earlier turns, and a cron firing's own session (21 of 133 calls in one
    run, measured on 2026-12-22). The warm-up call does not: it can
    include loading the model, which says nothing about answering."""
    from gateway.e2e_driver import WARM_SESSION, model_calls_in_run
    from gateway.turns import TurnLog

    log = TurnLog(tmp_path)
    _completed(log, "e2e-chitchat-0", 2000)
    _completed(log, "e2e-memory-recall-cross-session-0-b", 3000)
    _completed(log, "cron:abc123:1797975413", 4000)
    _completed(log, WARM_SESSION, 60000)

    calls = model_calls_in_run(log)

    assert sorted(c["latency_ms"] for c in calls) == [2000, 3000, 4000]


def test_model_calls_in_run_ignores_other_event_kinds(tmp_path: Path) -> None:
    from gateway.e2e_driver import model_calls_in_run
    from gateway.turns import TurnLog, new_event

    log = TurnLog(tmp_path)
    log.append(new_event(kind="turn_started", session_key="e2e-todo-0", turn_id="t1"))
    _completed(log, "e2e-todo-0", 1500)

    assert [c["latency_ms"] for c in model_calls_in_run(log)] == [1500]
