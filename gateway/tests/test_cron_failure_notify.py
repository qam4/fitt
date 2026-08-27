"""Failure-notification rate limiting for recurring crons.

The lived defect: a per-minute monitor whose AWS credentials expired
pushed a Telegram failure message every minute, indefinitely. The cron
spec lists notification dedup as a non-goal and names ``silent: true`` +
agent judgement as the mitigation, but neither applies to a *failure* —
``silent`` gates only ``cron_completed``, and a firing that fails produces
no agent reply to exercise judgement in. So the accepted risk was assessed
on the success path only.

The fix notifies on an escalating schedule instead of every firing, and
deliberately never stops entirely: silence-after-one would trade a flood
for the worse bug, where one missed message leaves a dead cron looking
healthy forever.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from gateway.app import create_app
from gateway.cron import (
    FAILURE_NOTIFY_PERIOD,
    FAILURE_NOTIFY_THRESHOLDS,
    CronJob,
    CronSchedule,
    should_notify_failure,
)
from gateway.cron_runner import _format_failure_body, _humanise_duration, _same_failure

from ._fixtures import build_test_config

# --------------------------------------------------------- the pure schedule


def test_the_first_failure_always_notifies() -> None:
    """A broken cron must announce itself immediately; the thinning only
    applies to repeats."""
    assert should_notify_failure(1) is True


def test_repeats_thin_out_but_never_stop() -> None:
    """The property that matters: decaying, not terminating. If it ever
    returned False forever, a missed message would hide a dead cron."""
    notified = [n for n in range(1, 5001) if should_notify_failure(n)]

    assert notified[: len(FAILURE_NOTIFY_THRESHOLDS)] == list(FAILURE_NOTIFY_THRESHOLDS)
    # Still speaking up 5000 failures in.
    assert notified[-1] >= 5000 - FAILURE_NOTIFY_PERIOD
    # A per-minute cron: single digits per day, not 1440.
    assert len([n for n in notified if n <= 1440]) < 10


def test_the_quiet_stretches_really_are_quiet() -> None:
    for n in (2, 3, 4, 6, 24, 26, 99, 101, 499, 501):
        assert should_notify_failure(n) is False, n


def test_a_nonsense_count_does_not_notify() -> None:
    assert should_notify_failure(0) is False
    assert should_notify_failure(-1) is False


# --------------------------------------------------------- streak identity


def test_the_same_error_continues_a_streak() -> None:
    assert _same_failure("403 Forbidden", "403 Forbidden") is True
    assert _same_failure("  403 Forbidden\n", "403 Forbidden") is True


def test_a_different_error_starts_a_new_streak() -> None:
    """A changed error is new information and gets its own notification —
    it must not inherit suppression earned by an unrelated fault."""
    assert _same_failure("500 Server Error", "403 Forbidden") is False


def test_no_previous_error_is_not_a_streak() -> None:
    assert _same_failure("403 Forbidden", "") is False


# --------------------------------------------------------- the message


def test_a_repeat_message_carries_the_count_and_duration() -> None:
    """What the first notification couldn't say: this is systematic, not a
    blip."""
    body = _format_failure_body(
        "403 Forbidden",
        failure_number=25,
        first_failure_ts=1000.0,
        cron_id="abc123",
        now=1000.0 + 5400,
    )

    assert "403 Forbidden" in body
    assert "25 times in a row" in body
    assert "1h30m" in body


def test_the_first_message_does_not_claim_a_streak() -> None:
    body = _format_failure_body(
        "403 Forbidden",
        failure_number=1,
        first_failure_ts=1000.0,
        cron_id="abc123",
        now=1000.0,
    )

    assert "times in a row" not in body


def test_every_failure_message_says_how_to_stop_it() -> None:
    """``cron_pause`` is already an auto-bucket tool, so the id was the only
    missing piece. Stated explicitly because a model was seen inventing an
    affordance here ("type cancel <id>") that doesn't exist."""
    body = _format_failure_body(
        "403 Forbidden",
        failure_number=1,
        first_failure_ts=None,
        cron_id="abc123",
        now=0.0,
    )

    assert "pause cron abc123" in body


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [(5, "5s"), (90, "1m"), (3600, "1h"), (5400, "1h30m"), (86400, "1d"), (200000, "2d7h")],
)
def test_durations_are_coarse_but_readable(seconds: int, expected: str) -> None:
    assert _humanise_duration(seconds) == expected


# --------------------------------------------------------- through the runner


@pytest.fixture
def app(tmp_path: Path) -> Any:
    return create_app(build_test_config(tmp_path, memory_enabled=True))


def _failing_job(id: str = "brk") -> CronJob:
    return CronJob(
        id=id,
        name="status watch",
        message="check the training run",
        schedule=CronSchedule(kind="every", every_secs=60),
    )


async def _fire_failing(app: Any, monkeypatch: pytest.MonkeyPatch, job: CronJob) -> None:
    """Fire once with the upstream raising the same error every time."""

    async def boom(**kwargs: Any) -> Any:
        raise RuntimeError("403 Forbidden")

    monkeypatch.setattr("gateway.router.litellm.acompletion", boom)
    # The runner re-raises so the scheduler records last_status=error.
    with pytest.raises(RuntimeError):
        await app.state.cron_runner.fire(job)


def _failures(app: Any) -> list[Any]:
    return [e for e in app.state.events.read() if e.kind == "cron_failed"]


async def test_a_repeated_failure_is_logged_but_not_pushed(
    app: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The event log is the audit trail ``fitt inbox`` reads, so suppression
    must be a *delivery* decision, never a decision to forget. Every
    failure produces an event; only some are marked for pushing."""
    svc = app.state.cron
    job = svc.add(_failing_job())

    for _ in range(4):
        fresh = svc.get(job.id)
        assert fresh is not None
        await _fire_failing(app, monkeypatch, fresh)

    events = _failures(app)
    assert len(events) == 4, "every failure must be recorded"
    # First notifies, next three are suppressed (thresholds are 1, 5, ...).
    assert [e.meta["suppressed"] for e in events] == [False, True, True, True]
    assert [e.meta["consecutive_failures"] for e in events] == [1, 2, 3, 4]


async def test_the_streak_survives_across_firings(
    app: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each firing is a fresh session, so the count has to live on the
    persisted job record or it resets to 1 every time and nothing is ever
    suppressed."""
    svc = app.state.cron
    job = svc.add(_failing_job())

    for _ in range(3):
        fresh = svc.get(job.id)
        assert fresh is not None
        await _fire_failing(app, monkeypatch, fresh)

    stored = svc.get(job.id)
    assert stored is not None
    assert stored.consecutive_failures == 3
    assert stored.first_failure_ts is not None


async def test_a_success_clears_the_streak(app: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Otherwise a cron that broke, got fixed, and broke again would stay
    suppressed on the strength of the old fault."""
    from ._llm_stubs import make_response

    svc = app.state.cron
    job = svc.add(_failing_job())

    for _ in range(3):
        fresh = svc.get(job.id)
        assert fresh is not None
        await _fire_failing(app, monkeypatch, fresh)

    async def ok(**kwargs: Any) -> Any:
        return make_response(content="all good")

    monkeypatch.setattr("gateway.router.litellm.acompletion", ok)
    fresh = svc.get(job.id)
    assert fresh is not None
    await app.state.cron_runner.fire(fresh)

    stored = svc.get(job.id)
    assert stored is not None
    assert stored.consecutive_failures == 0
    assert stored.first_failure_ts is None


async def test_a_changed_error_notifies_again(app: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """A new fault is new information, even mid-suppression."""
    svc = app.state.cron
    job = svc.add(_failing_job())

    for _ in range(3):
        fresh = svc.get(job.id)
        assert fresh is not None
        await _fire_failing(app, monkeypatch, fresh)

    async def other(**kwargs: Any) -> Any:
        raise RuntimeError("connection reset")

    monkeypatch.setattr("gateway.router.litellm.acompletion", other)
    fresh = svc.get(job.id)
    assert fresh is not None
    with pytest.raises(RuntimeError):
        await app.state.cron_runner.fire(fresh)

    latest = _failures(app)[-1]
    assert latest.meta["suppressed"] is False
    assert latest.meta["consecutive_failures"] == 1


async def test_the_failure_body_reaches_the_event(
    app: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = app.state.cron
    job = svc.add(_failing_job())
    fresh = svc.get(job.id)
    assert fresh is not None
    await _fire_failing(app, monkeypatch, fresh)

    body = _failures(app)[0].body
    assert "403 Forbidden" in body
    assert f"pause cron {job.id}" in body


def test_an_old_record_without_the_streak_fields_loads_as_fresh() -> None:
    """Every cron written before this change lacks both fields. Zero /
    ``None`` is the safe reading — the next failure notifies rather than
    being silently swallowed."""
    from gateway.cron import _deserialise

    job = _deserialise(
        {
            "id": "old",
            "name": "legacy",
            "message": "x",
            "schedule": {"kind": "every", "every_secs": 60},
        }
    )

    assert job.consecutive_failures == 0
    assert job.first_failure_ts is None
    assert job.last_failure_detail == ""


def test_the_streak_does_not_depend_on_the_schedulers_bookkeeping() -> None:
    """Regression on a coupling bug caught while writing these tests.

    The streak first compared against ``last_error``, which the *scheduler*
    writes after the runner has emitted. That made suppression depend on
    another component's write ordering, and since ``_mark_run`` is
    best-effort a failed write would silently reset the streak and
    re-notify. Identity now lives in ``last_failure_detail``, owned by the
    runner alongside the count."""
    from dataclasses import fields

    names = {f.name for f in fields(CronJob)}

    assert "last_failure_detail" in names
