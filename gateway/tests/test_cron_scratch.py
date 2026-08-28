"""A cron firing can leave a note for its next firing.

The gap this closes, from U2: "ping me only when the state changes to done
or failed" was unsatisfiable as specified, because each firing runs in its
own session (``cron:<id>:<ts>``) and remembers nothing — so once the watched
thing reports done, every later check sees done and pings again. The
operator's own case is the same shape from the other side: "check every
minute, tell me at each 25% of progress" needs a firing to know what it last
said.

Note what was NOT missing: staying quiet already worked. ``silent: true``
plus the agent choosing to call ``send_message`` is exactly an opt-in
speaking path. Only cross-firing memory was absent.

The scoping is the interesting design bit. ``cron_remember`` takes no id —
it derives which cron to write from the firing's own session key, so a
firing structurally cannot write to another cron's note, and the tool is
unusable from a chat turn. That avoids adding another authority-carrying
argument enforced only by its handler, which is the class the 2026-08-27
sweep was about.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from gateway.app import create_app
from gateway.cron import (
    SCRATCH_MAX_CHARS,
    CronJob,
    CronSchedule,
    clamp_scratch,
)
from gateway.cron_runner import FIRING_DEFAULT_TOOLS, _build_cron_framing
from gateway.tools import ToolContext
from gateway.tools.cron_tools import _firing_cron_id, build_cron_tools

from ._fixtures import build_test_config
from ._llm_stubs import make_response, make_tool_call

# --------------------------------------------------------------- clamping


def test_a_note_is_capped() -> None:
    """It rides in every firing's prompt, so an unbounded note would eat the
    context budget of the very monitors that use it."""
    assert len(clamp_scratch("x" * 5000)) == SCRATCH_MAX_CHARS


def test_a_note_is_collapsed_to_one_line() -> None:
    """Multi-line input would otherwise reshape the framing block it gets
    injected into."""
    assert clamp_scratch("first\n\n  second   third\n") == "first second third"


def test_an_old_record_has_no_note() -> None:
    from gateway.cron import _deserialise

    job = _deserialise(
        {
            "id": "old",
            "name": "legacy",
            "message": "x",
            "schedule": {"kind": "every", "every_secs": 60},
        }
    )

    assert job.scratch == ""


# --------------------------------------------------------------- scoping


def test_the_cron_id_comes_from_a_firing_session_key() -> None:
    assert _firing_cron_id("cron:abc123:1756400000") == "abc123"


@pytest.mark.parametrize("key", ["main", "telegram-42", "cron:", "cron:abc", "cron::1756"])
def test_a_non_firing_session_yields_no_cron_id(key: str) -> None:
    """Everything that isn't a well-formed firing key must yield None, so
    the tool refuses rather than guessing which cron to write."""
    assert _firing_cron_id(key) is None


class _FakeCronService:
    def __init__(self) -> None:
        self.jobs: dict[str, Any] = {}

    def add(self, job: Any) -> Any:
        job.id = job.id or f"c{len(self.jobs)}"
        self.jobs[job.id] = job
        return job

    def get(self, id: str) -> Any:
        return self.jobs.get(id)

    def update(self, id: str, **kwargs: Any) -> Any:
        from gateway.cron import UnknownCron

        job = self.jobs.get(id)
        if job is None:
            raise UnknownCron(f"no cron with id {id!r}")
        for k, v in kwargs.items():
            setattr(job, k, clamp_scratch(v) if k == "scratch" else v)
        return job


def _remember() -> Any:
    for t in build_cron_tools():
        if t.name == "cron_remember":
            return t
    raise AssertionError("cron_remember not registered")


def _ctx(svc: Any, session_key: str) -> ToolContext:
    return ToolContext(
        client="cron",
        session_key=session_key,
        projects=None,  # type: ignore[arg-type]
        cron=svc,
    )


async def test_a_firing_writes_its_own_note() -> None:
    svc = _FakeCronService()
    job = svc.add(
        CronJob(
            id="j1", name="watch", message="x", schedule=CronSchedule(kind="every", every_secs=60)
        )
    )

    res = await _remember().callable({"text": "reported 50%"}, _ctx(svc, f"cron:{job.id}:1756"))

    assert not res.is_error
    assert svc.get("j1").scratch == "reported 50%"


async def test_a_chat_turn_cannot_leave_a_note() -> None:
    """No cron is firing, so there is nothing to write against — and the
    error says so rather than silently doing nothing."""
    svc = _FakeCronService()
    svc.add(
        CronJob(
            id="j1", name="watch", message="x", schedule=CronSchedule(kind="every", every_secs=60)
        )
    )

    res = await _remember().callable({"text": "sneaky"}, _ctx(svc, "main"))

    assert res.is_error
    assert "only works inside a scheduled firing" in res.payload
    assert svc.get("j1").scratch == ""


async def test_a_firing_cannot_write_another_crons_note() -> None:
    """The security property, and it holds by construction: there is no id
    argument to point elsewhere."""
    svc = _FakeCronService()
    mine = svc.add(
        CronJob(
            id="mine", name="a", message="x", schedule=CronSchedule(kind="every", every_secs=60)
        )
    )
    svc.add(
        CronJob(
            id="theirs", name="b", message="x", schedule=CronSchedule(kind="every", every_secs=60)
        )
    )

    await _remember().callable({"text": "mine only"}, _ctx(svc, f"cron:{mine.id}:1756"))

    assert svc.get("mine").scratch == "mine only"
    assert svc.get("theirs").scratch == ""
    assert "id" not in _remember().schema["properties"]


async def test_a_note_for_a_deleted_cron_does_not_fail_the_turn() -> None:
    """A one-shot that self-deleted, or an operator cleaning up mid-run. Not
    worth failing an otherwise good firing over."""
    svc = _FakeCronService()

    res = await _remember().callable({"text": "note"}, _ctx(svc, "cron:gone:1756"))

    assert not res.is_error
    assert "no longer exists" in res.payload


async def test_an_overlong_note_reports_its_truncation() -> None:
    """Silent truncation would leave the model believing it stored something
    it didn't."""
    svc = _FakeCronService()
    svc.add(
        CronJob(id="j1", name="w", message="x", schedule=CronSchedule(kind="every", every_secs=60))
    )

    res = await _remember().callable({"text": "y" * 2000}, _ctx(svc, "cron:j1:1756"))

    assert not res.is_error
    assert "truncated" in res.payload
    assert len(svc.get("j1").scratch) == SCRATCH_MAX_CHARS


# --------------------------------------------------------------- framing


def _job(scratch: str = "") -> CronJob:
    return CronJob(
        id="j1",
        name="progress watch",
        message="check the run",
        schedule=CronSchedule(kind="every", every_secs=60),
        scratch=scratch,
    )


def test_the_framing_shows_the_previous_note() -> None:
    framing = _build_cron_framing(_job(scratch="reported 50% at 14:02"))

    assert "reported 50% at 14:02" in framing
    assert "previous firing" in framing


def test_the_framing_offers_the_tool_when_there_is_no_note_yet() -> None:
    """The first firing has nothing to compare against, so it needs to be
    told the mechanism exists — otherwise it never starts."""
    framing = _build_cron_framing(_job())

    assert "cron_remember" in framing
    assert "remembers nothing by default" in framing


def test_the_framing_no_longer_forbids_every_cron_tool() -> None:
    """The framing told the model not to call "any other cron tool", which
    would have talked it out of the tool this feature adds."""
    framing = _build_cron_framing(_job())

    assert "any cron tool other than `cron_remember`" in framing


def test_the_framing_contains_no_example_sentence() -> None:
    """Standing rule for this block: name the mechanism, never model a
    situation. A naked qwen-coder once copied a bracketed example as its
    actual input."""
    framing = _build_cron_framing(_job(scratch="50%"))

    assert "[" not in framing.replace("[Scheduled firing]", "")


def test_firings_are_granted_the_tool() -> None:
    assert "cron_remember" in FIRING_DEFAULT_TOOLS


def test_firings_still_cannot_pause_or_remove_a_cron() -> None:
    """Deliberate boundary: cron_pause takes an arbitrary id, so granting it
    would let a firing reach other jobs. U2's alternative fix (a cron
    disabling itself) is therefore still not available."""
    for withheld in ("cron_pause", "cron_remove", "cron_add", "cron_update"):
        assert withheld not in FIRING_DEFAULT_TOOLS, withheld


# --------------------------------------------------------------- end to end


@pytest.fixture
def app(tmp_path: Path) -> Any:
    return create_app(build_test_config(tmp_path, memory_enabled=True))


async def test_a_note_survives_to_the_next_firing(
    app: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The property U2 needs, end to end: firing one records something,
    firing two is told about it. Each firing is a separate session, so this
    only works because the note lives on the job record."""
    svc = app.state.cron
    job = svc.add(
        CronJob(
            id="",
            name="progress watch",
            message="check the run and report each 25%",
            schedule=CronSchedule(kind="every", every_secs=60),
            silent=True,
        )
    )

    # Firing 1: the model records what it reported.
    calls = [
        make_response(tool_calls=[make_tool_call("t1", "cron_remember", {"text": "reported 25%"})]),
        make_response(content="Run is at 25%."),
    ]

    async def fake(**kwargs: Any) -> Any:
        return calls.pop(0)

    monkeypatch.setattr("gateway.router.litellm.acompletion", fake)
    await app.state.cron_runner.fire(svc.get(job.id))

    stored = svc.get(job.id)
    assert stored is not None
    assert stored.scratch == "reported 25%"

    # Firing 2: the note reaches the prompt.
    seen: dict[str, Any] = {}

    async def capture(**kwargs: Any) -> Any:
        seen["messages"] = kwargs.get("messages")
        return make_response(content="No change since 25%.")

    monkeypatch.setattr("gateway.router.litellm.acompletion", capture)
    await app.state.cron_runner.fire(svc.get(job.id))

    system = "\n".join(
        str(m.get("content", "")) for m in seen["messages"] if m.get("role") == "system"
    )
    assert "reported 25%" in system
