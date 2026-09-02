"""Args that carry authority must be enforced by their handler.

The sweep BACKLOG asked for after the `extra_tools` incident: FITT
validates nothing against a tool's JSON schema, so `"minimum": 1` or an
enum in a schema is documentation, not a constraint. Any argument carrying
authority is enforced only where its handler enforces it.

Audit result (2026-08-27), so nobody re-runs it blind:

* ``fileops`` paths — ENFORCED. ``_safe_path`` rejects ``..`` and absolute
  paths outside the project root, and the ``fitt`` pseudo-project adds a
  FITT_HOME subdir allowlist on top.
* ``http_get.url`` — ENFORCED. Scheme restricted to http(s), host checked
  against ``tools.http_get.deny_hosts``.
* ``project_shell.timeout_secs`` — ENFORCED. The schema's min/max is
  re-checked in the handler rather than trusted.
* ``project_shell.project`` / ``fileops.project`` — ENFORCED, resolved
  through the project registry.
* ``cron_add.approval_mode`` / ``extra_tools`` — ENFORCED by omission;
  both are operator-only and deliberately never read from args.
* ``cron_add.agent_alias`` — **was not enforced**. Fixed here.
* ``cron_add.timezone`` — **was not enforced**. Fixed here.

The two gaps share a shape worth remembering: neither was a security hole,
both were *fail-late* bugs. An unknown alias or a mistyped zone was
accepted at creation and then went wrong on every firing, indefinitely,
with nothing tying the symptom back to the bad argument.
"""

from __future__ import annotations

from typing import Any

import pytest

from gateway.cron import CronSchedule, is_known_timezone
from gateway.tools import ToolContext
from gateway.tools.cron_tools import build_cron_tools


class _FakeCronService:
    def __init__(self) -> None:
        self.added: list[Any] = []
        self.jobs: dict[str, Any] = {}

    def add(self, job: Any) -> Any:
        job.id = job.id or f"c{len(self.added)}"
        self.added.append(job)
        self.jobs[job.id] = job
        return job

    def get(self, id: str) -> Any:
        return self.jobs.get(id)

    def update(self, id: str, **kwargs: Any) -> Any:
        job = self.jobs[id]
        for k, v in kwargs.items():
            setattr(job, k, v)
        return job


def _tool(name: str) -> Any:
    for t in build_cron_tools():
        if t.name == name:
            return t
    raise AssertionError(f"no such tool: {name}")


def _ctx(svc: Any, *, aliases: tuple[str, ...] = ("fitt-default", "fitt-smart")) -> ToolContext:
    return ToolContext(
        client="telegram",
        session_key="main",
        projects=None,  # type: ignore[arg-type]
        cron=svc,
        known_aliases=aliases,
    )


# --------------------------------------------------------------- agent_alias


async def test_an_unknown_agent_alias_is_rejected_at_creation() -> None:
    """It used to be accepted and then fail at every firing, forever, with
    the reason buried in a dispatch error rather than reported to whoever
    created the cron."""
    svc = _FakeCronService()

    res = await _tool("cron_add").callable(
        {
            "text": "check the training run",
            "schedule_spec": "every 5m",
            "agent_alias": "fitt-turbo",  # not configured
        },
        _ctx(svc),
    )

    assert res.is_error
    assert "unknown agent_alias" in res.payload
    assert "fitt-default" in res.payload  # names the valid ones
    assert svc.added == [], "must not persist a cron that can never fire"


async def test_a_configured_alias_is_accepted() -> None:
    svc = _FakeCronService()

    res = await _tool("cron_add").callable(
        {"text": "x", "schedule_spec": "every 5m", "agent_alias": "fitt-smart"},
        _ctx(svc),
    )

    assert not res.is_error
    assert svc.added[0].agent_alias == "fitt-smart"


async def test_an_empty_alias_still_means_the_gateway_default() -> None:
    """Empty is the documented "use the cron default" value, not a bad
    alias — rejecting it would break every cron that omits the field."""
    svc = _FakeCronService()

    res = await _tool("cron_add").callable(
        {"text": "x", "schedule_spec": "every 5m", "agent_alias": ""}, _ctx(svc)
    )

    assert not res.is_error


async def test_validation_is_skipped_when_the_context_cannot_check() -> None:
    """Fail-open on an empty alias list, matching the convention for the
    other optional context fields — a minimal test context shouldn't have
    to supply one."""
    svc = _FakeCronService()

    res = await _tool("cron_add").callable(
        {"text": "x", "schedule_spec": "every 5m", "agent_alias": "anything"},
        _ctx(svc, aliases=()),
    )

    assert not res.is_error


async def test_cron_update_validates_the_alias_too() -> None:
    """An alias that can be *edited* onto a cron is as broken as one set at
    creation."""
    svc = _FakeCronService()
    svc.add(
        type(
            "J",
            (),
            {
                "id": "c0",
                "agent_alias": "fitt-default",
                "schedule": CronSchedule(kind="every", every_secs=60),
            },
        )()
    )

    res = await _tool("cron_update").callable({"id": "c0", "agent_alias": "fitt-turbo"}, _ctx(svc))

    assert res.is_error
    assert "unknown agent_alias" in res.payload


# --------------------------------------------------------------- timezone


def test_is_known_timezone_accepts_real_zones_and_blank() -> None:
    assert is_known_timezone("America/New_York")
    assert is_known_timezone("UTC")
    assert is_known_timezone("")  # blank means UTC


def test_is_known_timezone_rejects_a_typo() -> None:
    """The realistic mistake: a plausible-looking near-miss."""
    assert not is_known_timezone("Americas/New_York")
    assert not is_known_timezone("Mars/Olympus_Mons")


async def test_a_mistyped_timezone_is_rejected_rather_than_silently_utc() -> None:
    """`_get_tz` falls back to UTC at evaluation time so one bad zone can't
    crash the scheduler — but that fallback is silent, so a cron created
    with a typo fires at the wrong hour indefinitely and nothing says why.
    Validating at creation turns permanent silent wrongness into an
    immediate readable error."""
    svc = _FakeCronService()

    res = await _tool("cron_add").callable(
        {
            "text": "morning briefing",
            "schedule_spec": "cron 0 9 * * *",
            "timezone": "Americas/New_York",
        },
        _ctx(svc),
    )

    assert res.is_error
    assert "unknown timezone" in res.payload
    assert "America/New_York" in res.payload  # shows the right shape
    assert svc.added == []


async def test_a_valid_timezone_is_accepted() -> None:
    svc = _FakeCronService()

    res = await _tool("cron_add").callable(
        {
            "text": "morning briefing",
            "schedule_spec": "cron 0 9 * * *",
            "timezone": "America/New_York",
        },
        _ctx(svc),
    )

    assert not res.is_error
    assert svc.added[0].schedule.timezone == "America/New_York"


@pytest.mark.parametrize("tool_name", ["cron_add", "cron_update"])
async def test_both_cron_writers_validate_the_timezone(tool_name: str) -> None:
    svc = _FakeCronService()
    svc.add(
        type(
            "J",
            (),
            {
                "id": "c0",
                "agent_alias": "",
                "schedule": CronSchedule(kind="every", every_secs=60),
            },
        )()
    )
    args: dict[str, Any] = {"schedule_spec": "cron 0 9 * * *", "timezone": "Nowhere/Nothing"}
    if tool_name == "cron_add":
        args["text"] = "x"
    else:
        args["id"] = "c0"

    res = await _tool(tool_name).callable(args, _ctx(svc))

    assert res.is_error
    assert "unknown timezone" in res.payload


# ------------------------------------------------- schedule_spec ownership


async def test_a_bad_schedule_spec_does_not_blame_the_user() -> None:
    """The message FITT must never produce (2026-08-28).

    hermes3 passed "tomorrow at 9am" as schedule_spec, got the parse error,
    and replied "It looks like you made a mistake when specifying the time
    for your reminder" — blaming the user for an argument the user never
    wrote. The old error named the valid forms but never said whose value it
    was, so a weak model read a tool failure as a user failure and handed it
    onward."""
    svc = _FakeCronService()

    res = await _tool("cron_add").callable(
        {"text": "move the laundry", "schedule_spec": "tomorrow at 9am"}, _ctx(svc)
    )

    assert res.is_error
    # Says whose value it was.
    assert "you chose schedule_spec" in res.payload
    assert "the user did not write it" in res.payload
    # And forbids the exact response that was observed.
    assert "Do NOT tell them they made a mistake" in res.payload
    assert "do NOT ask them to reformat" in res.payload
    assert svc.added == []


async def test_a_bad_schedule_spec_says_what_to_do_next() -> None:
    """Naming the owner isn't enough — a weak model needs the next action,
    and the arg description already failed to land the grammar once."""
    svc = _FakeCronService()

    res = await _tool("cron_add").callable(
        {"text": "x", "schedule_spec": "next Tuesday-ish"}, _ctx(svc)
    )

    assert "call this tool again" in res.payload
    assert "[Current time]" in res.payload
    # Still carries the underlying grammar from parse_schedule_spec.
    assert "every" in res.payload


async def test_the_error_carries_no_copyable_timestamp() -> None:
    """Shows the *shape* of the conversion, not a concrete value. A naked
    qwen-coder once copied a bracketed example through as its literal input,
    so nothing here may look like a usable answer."""
    svc = _FakeCronService()

    res = await _tool("cron_add").callable({"text": "x", "schedule_spec": "soon please"}, _ctx(svc))

    assert "<ISO-8601 with offset>" in res.payload
    # No digits that could be lifted as a timestamp.
    assert "2026-" not in res.payload
    assert "T09:00" not in res.payload


async def test_cron_update_gives_the_same_ownership_error() -> None:
    """A spec edited onto an existing cron fails the same way, so the model
    shouldn't get a different story depending on which tool it reached for."""
    svc = _FakeCronService()
    svc.add(
        type(
            "J",
            (),
            {
                "id": "c0",
                "agent_alias": "",
                "schedule": CronSchedule(kind="every", every_secs=60),
            },
        )()
    )

    res = await _tool("cron_update").callable(
        {"id": "c0", "schedule_spec": "tomorrow at 9am"}, _ctx(svc)
    )

    assert res.is_error
    assert "you chose schedule_spec" in res.payload


async def test_a_valid_spec_is_unaffected() -> None:
    svc = _FakeCronService()

    res = await _tool("cron_add").callable(
        {"text": "x", "schedule_spec": "in 30 minutes"}, _ctx(svc)
    )

    assert not res.is_error
    assert len(svc.added) == 1
