"""Phase 4.5 cron subsystem — data model + persistence.

A cron is a scheduled agent session: on its schedule, the
gateway spawns a fresh session, runs the cron's ``message`` as
a user prompt, lets the agent work, and delivers the result (or
doesn't, if ``silent``). This module holds the data model and
persistence; the scheduler loop lives in :mod:`gateway.cron_service`
(task 4).

Three schedule kinds:

- ``every N seconds`` — interval firing.
- ``at <iso-ts>`` — one-shot at a specific moment.
- ``cron <5-field expr>`` — classic cron expression with
  optional timezone.

Persistence is a single JSON file at ``$FITT_HOME/cron.json``.
Atomic writes (tmp + rename) plus a ``.lock`` sidecar serialise
concurrent mutations from the gateway process and the ``fitt
cron`` CLI. We don't use fcntl here because Windows lacks
``fcntl.flock``; a best-effort sentinel file is enough for the
single-hub topology we support.

Mtime-based sync: the scheduler loop calls ``reload_if_changed``
every poll. If the file's mtime differs from what we loaded,
re-read. That makes ``fitt cron add ...`` visible to the live
gateway within a poll interval without a restart.
"""

from __future__ import annotations

import json
import logging
import re
import secrets
import threading
import time
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, tzinfo
from pathlib import Path
from typing import Literal

from croniter import croniter

_log = logging.getLogger(__name__)


# --------------------------------------------------------------- errors


class CronError(Exception):
    """Base class for user-facing cron failures. Subclasses map
    to specific tool-call error messages the model can read."""


class InvalidSchedule(CronError):
    """Couldn't parse a schedule spec string."""


class UnknownCron(CronError):
    """No cron with that id."""


class DuplicateCron(CronError):
    """A cron with the same id already exists (shouldn't happen
    in practice because we generate random ids, but guard
    against restore-from-backup collisions)."""


# --------------------------------------------------------------- schedule


ScheduleKind = Literal["every", "at", "cron"]


@dataclass(frozen=True, slots=True)
class CronSchedule:
    """A firing schedule.

    Only one of ``every_secs`` / ``at_ts`` / ``cron_expr`` is
    populated depending on ``kind``. Mutually exclusive, enforced
    by the parser and :meth:`next_run`.
    """

    kind: ScheduleKind
    every_secs: int | None = None
    at_ts: float | None = None
    cron_expr: str | None = None
    timezone: str = "UTC"
    """IANA timezone for cron-expression evaluation. Ignored for
    ``every`` and ``at`` (interval math is timezone-agnostic,
    and ``at`` timestamps are already absolute)."""

    def next_run(self, *, after: float) -> float | None:
        """Return the next firing time strictly *after* ``after``
        (unix seconds), or None for a consumed one-shot.

        - ``every``: next multiple of ``every_secs`` > ``after``.
          We don't anchor to wall clock because the previous run's
          timestamp is already passed in via ``after`` (the
          scheduler tracks ``last_run_ts`` per job).
        - ``at``: returns ``at_ts`` if ``at_ts > after``, else None.
        - ``cron``: delegates to :mod:`croniter`.
        """
        if self.kind == "every":
            assert self.every_secs is not None
            return after + self.every_secs
        if self.kind == "at":
            assert self.at_ts is not None
            return self.at_ts if self.at_ts > after else None
        if self.kind == "cron":
            assert self.cron_expr is not None
            # croniter works in naive-localtime by default. We
            # feed it a tz-aware datetime so its arithmetic is
            # correct across DST; result comes back as
            # tz-aware which we then epoch-ify.
            try:
                tz = _get_tz(self.timezone)
            except _TzError:
                tz = UTC
            base_dt = datetime.fromtimestamp(after, tz=tz)
            it = croniter(self.cron_expr, start_time=base_dt)
            next_dt = it.get_next(datetime)
            return next_dt.timestamp()
        raise InvalidSchedule(f"unknown schedule kind: {self.kind!r}")


# --------------------------------------------------------------- schedule parser


# Order alternatives longest-first so ``hour`` wins over ``h`` inside
# "every 1 hour". Without this, the regex greedily matches ``h`` and then
# ``our`` is left dangling before ``$``.
#
# Days and weeks were missing until 2026-08-14, when a live eval showed
# hermes3 asking for ``every 2d`` to get a reminder two days before a
# deadline and being refused. A day is the most natural unit for a
# personal assistant's recurring reminder, and its absence read to the
# model as "scheduling is broken" — it gave up on the task.
_UNIT_ALTERNATION = (
    r"seconds|minutes|hours|weeks|hour|week|days|day|sec|secs|min|mins|hr|hrs|wk|wks|s|m|h|d|w"
)

_SPEC_EVERY = re.compile(
    rf"""^\s*every\s+(?P<n>\d+)\s*(?P<unit>{_UNIT_ALTERNATION})?\s*$""",
    re.IGNORECASE,
)
_SPEC_IN = re.compile(
    rf"""^\s*in\s+(?P<n>\d+)\s*(?P<unit>{_UNIT_ALTERNATION})\s*$""",
    re.IGNORECASE,
)
_SPEC_AT = re.compile(r"""^\s*at\s+(?P<ts>\S.*?)\s*$""", re.IGNORECASE)
_SPEC_CRON = re.compile(r"""^\s*cron\s+(?P<expr>\S.*\S)\s*$""", re.IGNORECASE)

_UNIT_SECS = {
    "s": 1,
    "sec": 1,
    "secs": 1,
    "seconds": 1,
    "m": 60,
    "min": 60,
    "mins": 60,
    "minutes": 60,
    "h": 3600,
    "hr": 3600,
    "hrs": 3600,
    "hour": 3600,
    "hours": 3600,
    "d": 86400,
    "day": 86400,
    "days": 86400,
    "w": 604800,
    "wk": 604800,
    "wks": 604800,
    "week": 604800,
    "weeks": 604800,
}
"""Fixed-length units only.

Months and years are deliberately absent: they aren't a fixed number of
seconds, so ``every 1 month`` as an interval would drift by up to three
days a month and silently diverge from what the user meant. Calendar
recurrence is what ``cron`` expressions are for, and the error below says
so rather than leaving the model to guess."""

_CALENDAR_UNITS = ("month", "months", "year", "years", "quarter", "quarters")
"""Units a model reaches for that only a cron expression can express."""


def parse_schedule_spec(
    spec: str,
    *,
    now: float | None = None,
    tz: str = "UTC",
) -> CronSchedule:
    """Parse a human-written schedule spec into a CronSchedule.

    Accepts:

    - ``every 60`` / ``every 60s`` / ``every 5m`` / ``every 1h``
    - ``in 30 minutes`` / ``in 10s`` (resolves to ``at`` under the
      hood — the absolute timestamp is what gets stored).
    - ``at 2026-05-06T09:00:00`` (ISO-8601; naive is interpreted
      in ``tz``, aware takes its own offset).
    - ``at 1777497338`` (raw unix epoch seconds).
    - ``cron 0 9 * * *`` (5-field).

    The ``tz`` argument is attached to cron-kind schedules and
    used to resolve naive ISO timestamps in ``at``. It doesn't
    affect ``every`` arithmetic.

    Raises :exc:`InvalidSchedule` on anything else. Keep error
    messages readable — they surface verbatim as the tool's
    structured error back to the model.
    """
    if not spec or not spec.strip():
        raise InvalidSchedule("schedule spec is empty")

    # every N [unit]
    m = _SPEC_EVERY.match(spec)
    if m:
        n = int(m.group("n"))
        unit = (m.group("unit") or "s").lower()
        secs = n * _UNIT_SECS[unit]
        if secs <= 0:
            raise InvalidSchedule("'every' interval must be > 0")
        return CronSchedule(kind="every", every_secs=secs, timezone=tz)

    # in N unit  (sugar for at <now+delta>)
    m = _SPEC_IN.match(spec)
    if m:
        n = int(m.group("n"))
        unit = m.group("unit").lower()
        delta_secs = n * _UNIT_SECS[unit]
        if delta_secs <= 0:
            raise InvalidSchedule("'in' delta must be > 0")
        base = now if now is not None else time.time()
        return CronSchedule(kind="at", at_ts=base + delta_secs, timezone=tz)

    # at <timestamp>
    m = _SPEC_AT.match(spec)
    if m:
        raw = m.group("ts")
        at_ts = _parse_at_timestamp(raw, tz=tz)
        return CronSchedule(kind="at", at_ts=at_ts, timezone=tz)

    # cron <expr>
    m = _SPEC_CRON.match(spec)
    if m:
        expr = m.group("expr")
        if not croniter.is_valid(expr):
            raise InvalidSchedule(f"invalid cron expression: {expr!r}")
        return CronSchedule(kind="cron", cron_expr=expr, timezone=tz)

    # A calendar unit isn't a typo — it's a real intent this grammar
    # can't express as an interval. Name the alternative instead of
    # listing the forms that just failed.
    lowered = spec.lower()
    if any(u in lowered for u in _CALENDAR_UNITS):
        raise InvalidSchedule(
            f"{spec!r} is a calendar recurrence, which 'every' can't express "
            "(a month isn't a fixed number of seconds). Use a cron "
            "expression instead: 'cron 0 9 1 * *' is 9am on the 1st of "
            "every month, 'cron 0 9 1 1 *' is 9am every 1 January."
        )

    raise InvalidSchedule(
        f"could not parse schedule spec: {spec!r}. "
        "Expected one of: 'every N' (seconds), 'every 5m', 'every 2h', "
        "'every 3d', 'every 1w', 'in N minutes', 'at <iso|epoch>', "
        "'cron <5-field expr>'."
    )


def _parse_at_timestamp(raw: str, *, tz: str) -> float:
    """Accept either a unix-epoch number or an ISO-8601 string."""
    try:
        # Raw epoch seconds (integer or float).
        return float(raw)
    except ValueError:
        pass
    # ISO-8601. Naive → interpret in `tz`. Aware → honour the offset.
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError as e:
        raise InvalidSchedule(f"invalid 'at' timestamp {raw!r}: {e}") from e
    if dt.tzinfo is None:
        try:
            dt = dt.replace(tzinfo=_get_tz(tz))
        except _TzError:
            dt = dt.replace(tzinfo=UTC)
    return dt.timestamp()


class _TzError(Exception):
    pass


def _get_tz(name: str) -> tzinfo:
    """Resolve an IANA tz name to a tzinfo via zoneinfo. Falls
    back to UTC on unknown names so a mistyped zone doesn't
    crash the gateway — it just schedules in UTC."""
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    if not name or name.upper() == "UTC":
        return UTC
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError as e:
        raise _TzError(str(e)) from e


def is_known_timezone(name: str) -> bool:
    """Whether ``name`` is a resolvable IANA timezone (empty means UTC).

    Exists so a *caller* can reject a bad zone up front. :func:`_get_tz`
    deliberately falls back to UTC at evaluation time so one mistyped zone
    can't crash the scheduler, but that fallback is silent: a cron created
    with ``timezone: "Americas/New_York"`` (note the typo) fires at the
    wrong hour indefinitely and nothing ever says why. Validating at
    creation turns a permanent silent wrongness into an immediate readable
    error (Principle 11)."""
    if not name or name.upper() == "UTC":
        return True
    try:
        _get_tz(name)
    except _TzError:
        return False
    return True


# --------------------------------------------------------------- cron job


ApprovalModeOverride = Literal["", "auto"]
LastStatus = Literal["", "ok", "error"]


@dataclass(slots=True)
class CronJob:
    """Persisted cron record.

    Mutable only through :class:`CronService` — direct field
    mutation is discouraged because the service is responsible
    for keeping the on-disk file in sync.
    """

    id: str
    name: str
    message: str
    schedule: CronSchedule

    enabled: bool = True
    silent: bool = False
    approval_mode: ApprovalModeOverride = ""
    """When ``"auto"``, tool calls inside this cron's firings
    auto-approve even if their default bucket is ``ask``.
    Applied on top of the Phase 4 approval middleware, not
    instead of it — the deny list still short-circuits."""

    extra_tools: list[str] = field(default_factory=list)
    """World-touching tools this cron is granted, on top of the safe
    default set (:data:`gateway.cron_runner.FIRING_DEFAULT_TOOLS`).

    Empty means the firing can notify, read, and manage the user's own
    lists — nothing that mutates a repo, runs a command, or reaches the
    network. A firing runs with nobody watching, and on 2026-08-17 a
    reminder's firing ran ``project_shell`` on the operator's hub; the
    prompt-level fix was tried first and the symptom recurred with
    correctly-authored text, so the surface is what has to be bounded.

    Independent of ``approval_mode``. Auto-approve means "don't prompt
    me", not "widen what's reachable" — conflating them is how a shell
    command ran unattended in the first place."""

    agent_alias: str = ""
    """Empty → use the gateway's default alias at fire time.
    Resolving late means flipping ``aliases.fitt-default`` in
    ``config.yaml`` propagates to existing crons without
    needing to edit them."""

    session_key: str = ""
    """Session that created this cron (audit trail). A cron's
    *firings* use ``cron:<id>:<ts>`` session keys; this field
    is the human origin."""

    created_by_client: str = ""
    """``ide`` / ``telegram`` / ``webui`` / ``cli`` — propagated
    from the creating request's client tag."""

    created_ts: float = 0.0
    last_run_ts: float | None = None
    last_status: LastStatus = ""
    last_error: str = ""
    delete_after_run: bool = False
    """One-shot ``at`` schedules set this so the service drops
    the record after firing once."""

    consecutive_failures: int = 0
    """How many times in a row this job has failed with the *same*
    error, including the current one. 0 after any success.

    Drives failure-notification rate limiting
    (:func:`should_notify_failure`). A per-minute job whose credentials
    expired used to push a Telegram message every minute forever — the
    operator lived through exactly that — because ``silent`` gates only
    ``cron_completed`` and a failed firing has no agent reply to exercise
    judgement in. Counting lets us notify on an escalating schedule
    instead of on every firing."""

    first_failure_ts: float | None = None
    """When the current failure streak started, so a notification can say
    *how long* it has been broken. Cleared alongside the counter."""

    scratch: str = ""
    """A short note this cron's last firing left for its next firing.

    Each firing runs in its own session (``cron:<id>:<ts>``), so nothing
    carries over — which makes "ping me only when the state *changes*"
    unsatisfiable as U2 specified it: once the watched thing reports done,
    every later check sees done and pings again. This is the small
    persistent value that item asked for, and the same thing the operator's
    "check every minute, tell me at each 25% of progress" needs, since a
    firing has to know what it last said to know whether to speak.

    Written only via ``cron_remember``, which derives *which* cron from the
    firing's own session key rather than taking an id, so a firing cannot
    write to another cron's note.

    Capped at :data:`SCRATCH_MAX_CHARS`: it is injected into every firing's
    prompt, so an unbounded note would eat the context budget of exactly
    the long-running monitors that rely on it."""

    last_failure_detail: str = ""
    """The error text the current streak is counting, owned by
    :class:`gateway.cron_runner.CronRunner`.

    Deliberately separate from ``last_error``, which the *scheduler*
    writes in its own format after the runner has already emitted the
    event. Borrowing that field made the streak depend on another
    component's write ordering — and since ``_mark_run`` is best-effort, a
    failed bookkeeping write would silently reset the streak and
    re-notify. Keeping identity, count and start timestamp under one
    owner removes that coupling."""


# --------------------------------------------------------------- service


@dataclass(slots=True)
class _DiskState:
    """What we just read from disk. Kept separately so a partial
    parse doesn't clobber the in-memory map on an edit race."""

    jobs: dict[str, CronJob]
    mtime_ns: int


class CronService:
    """File-backed CRUD for crons.

    Hot-reloads the on-disk file when its mtime changes. All
    mutations go through write-through methods that rewrite the
    whole file atomically — the file is tiny (tens of jobs at
    most), the cost is noise, and we never half-write.
    """

    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._state = _DiskState(jobs={}, mtime_ns=-1)
        self.reload_if_changed()

    # ------------------------------------------------ introspection

    def get(self, id: str) -> CronJob | None:
        with self._lock:
            return self._state.jobs.get(id)

    def list(self, *, include_disabled: bool = True) -> list[CronJob]:
        """Return jobs in a stable order (by ``created_ts`` then
        ``id``) so CLI output and tool responses are reproducible."""
        with self._lock:
            jobs = list(self._state.jobs.values())
        if not include_disabled:
            jobs = [j for j in jobs if j.enabled]
        jobs.sort(key=lambda j: (j.created_ts, j.id))
        return jobs

    # ------------------------------------------------ mutation

    def add(self, job: CronJob) -> CronJob:
        """Persist a new job. Generates an id if ``job.id`` is
        empty. Fills ``created_ts`` if zero."""
        with self._lock:
            j = _materialise(job)
            if j.id in self._state.jobs:
                raise DuplicateCron(f"cron {j.id!r} already exists")
            self._state.jobs[j.id] = j
            self._write_locked()
            return j

    def update(
        self,
        id: str,
        *,
        name: str | None = None,
        message: str | None = None,
        schedule: CronSchedule | None = None,
        enabled: bool | None = None,
        silent: bool | None = None,
        approval_mode: ApprovalModeOverride | None = None,
        # ``Sequence`` rather than ``list`` because ``list`` resolves to
        # this class's own ``list`` method inside the class body.
        extra_tools: Sequence[str] | None = None,
        agent_alias: str | None = None,
        last_run_ts: float | None = None,
        last_status: LastStatus | None = None,
        last_error: str | None = None,
        consecutive_failures: int | None = None,
        first_failure_ts: float | None = None,
        last_failure_detail: str | None = None,
        scratch: str | None = None,
        clear_failure_streak: bool = False,
    ) -> CronJob:
        """Partial update. Returns the post-update record.

        Only the fields callers typically care about are exposed;
        fields like ``created_ts`` / ``created_by_client`` are
        immutable by design (audit trail).

        ``clear_failure_streak`` exists because ``None`` already means
        "leave alone" for the two streak fields, so there'd otherwise be
        no way to reset ``first_failure_ts`` back to ``None`` on a
        success. An explicit flag beats a sentinel value.
        """
        with self._lock:
            job = self._state.jobs.get(id)
            if job is None:
                raise UnknownCron(f"no cron with id {id!r}")
            if name is not None:
                job.name = name
            if message is not None:
                job.message = message
            if schedule is not None:
                job.schedule = schedule
            if enabled is not None:
                job.enabled = enabled
            if silent is not None:
                job.silent = silent
            if approval_mode is not None:
                job.approval_mode = approval_mode
            if extra_tools is not None:
                # Whole-list replacement, not a merge: a grant list is
                # a security boundary and "add-only" semantics would
                # make revoking one impossible through this path.
                job.extra_tools = list(extra_tools)
            if agent_alias is not None:
                job.agent_alias = agent_alias
            if last_run_ts is not None:
                job.last_run_ts = last_run_ts
            if last_status is not None:
                job.last_status = last_status
            if last_error is not None:
                job.last_error = last_error
            if scratch is not None:
                # Clamped here as well as at the tool, so any future caller
                # inherits the cap rather than having to remember it.
                job.scratch = clamp_scratch(scratch)
            if clear_failure_streak:
                job.consecutive_failures = 0
                job.first_failure_ts = None
                job.last_failure_detail = ""
            else:
                if consecutive_failures is not None:
                    job.consecutive_failures = consecutive_failures
                if first_failure_ts is not None:
                    job.first_failure_ts = first_failure_ts
                if last_failure_detail is not None:
                    job.last_failure_detail = last_failure_detail
            self._write_locked()
            return job

    def remove(self, id: str) -> bool:
        """Drop a job. Returns True if it existed."""
        with self._lock:
            if id not in self._state.jobs:
                return False
            del self._state.jobs[id]
            self._write_locked()
            return True

    def set_enabled(self, id: str, enabled: bool) -> CronJob:
        return self.update(id, enabled=enabled)

    # ------------------------------------------------ reload

    def reload_if_changed(self) -> bool:
        """If the file's mtime differs from the last load, re-read
        and return True. Missing file is treated as "empty set".

        External edits (``fitt cron`` CLI from a different shell,
        or hand-editing the JSON) become visible via this hook."""
        try:
            stat = self._path.stat()
        except FileNotFoundError:
            with self._lock:
                if self._state.jobs:
                    self._state = _DiskState(jobs={}, mtime_ns=-1)
                    return True
                self._state = _DiskState(jobs={}, mtime_ns=-1)
            return False
        current_mtime = stat.st_mtime_ns
        with self._lock:
            if current_mtime == self._state.mtime_ns:
                return False
            loaded = self._load_from_disk_locked()
            self._state = _DiskState(jobs=loaded, mtime_ns=current_mtime)
            return True

    # ------------------------------------------------ disk I/O

    def _load_from_disk_locked(self) -> dict[str, CronJob]:
        """Parse the file. Missing/invalid returns an empty map
        with a warning; we don't want a corrupted file to crash
        the gateway's startup."""
        if not self._path.exists():
            return {}
        try:
            raw = self._path.read_text(encoding="utf-8")
            data = json.loads(raw) if raw.strip() else {"jobs": []}
        except (OSError, json.JSONDecodeError) as e:
            _log.warning("cron.load_failed", extra={"path": str(self._path), "error": str(e)})
            return {}
        jobs_raw = data.get("jobs") or []
        out: dict[str, CronJob] = {}
        for entry in jobs_raw:
            try:
                job = _deserialise(entry)
            except (KeyError, TypeError, ValueError) as e:
                _log.warning(
                    "cron.deserialise_failed",
                    extra={"entry_sample": json.dumps(entry)[:120], "error": str(e)},
                )
                continue
            out[job.id] = job
        return out

    def _write_locked(self) -> None:
        """Atomic write under the in-process lock. Caller holds
        ``self._lock``; we don't re-acquire."""
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"jobs": [_serialise(j) for j in self._state.jobs.values()]}
        tmp = self._path.with_suffix(self._path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self._path)
        try:
            self._state = _DiskState(jobs=self._state.jobs, mtime_ns=self._path.stat().st_mtime_ns)
        except FileNotFoundError:  # pragma: no cover — rename guarantees existence
            pass


# --------------------------------------------------------------- serialise


def _serialise(job: CronJob) -> dict[str, object]:
    """Convert a CronJob to a JSON-safe dict. Handles the nested
    CronSchedule explicitly because dataclasses.asdict recurses
    but we want the schedule keys flattened predictably."""
    out: dict[str, object] = asdict(job)
    # asdict already flattened schedule into a dict. Good enough.
    return out


def _deserialise(data: dict[str, object]) -> CronJob:
    """Inverse of :func:`_serialise`. Tolerates extra fields (for
    forward compat) and missing optional fields (for backward
    compat).

    Each field is coerced via a small helper that narrows
    ``object`` to the expected type, so a hand-edited file with
    e.g. a string ``created_ts`` raises ``ValueError`` with a
    readable message rather than surviving as an invariant-broken
    record.
    """
    sched_raw = data.get("schedule")
    if not isinstance(sched_raw, dict):
        raise ValueError("missing or invalid 'schedule' field")
    schedule = CronSchedule(
        kind=_as_schedule_kind(sched_raw.get("kind")),
        every_secs=_as_optional_int(sched_raw.get("every_secs")),
        at_ts=_as_optional_float(sched_raw.get("at_ts")),
        cron_expr=_as_optional_str(sched_raw.get("cron_expr")),
        timezone=_as_str(sched_raw.get("timezone", "UTC")),
    )
    return CronJob(
        id=_as_str(data["id"]),
        name=_as_str(data.get("name", "")),
        message=_as_str(data.get("message", "")),
        schedule=schedule,
        enabled=bool(data.get("enabled", True)),
        silent=bool(data.get("silent", False)),
        approval_mode=_as_approval_mode(data.get("approval_mode", "")),
        # Missing on every cron written before 2026-08-19; absent means
        # "no grant", which is the safe reading for an old job.
        extra_tools=_as_str_list(data.get("extra_tools", [])),
        agent_alias=_as_str(data.get("agent_alias", "")),
        session_key=_as_str(data.get("session_key", "")),
        created_by_client=_as_str(data.get("created_by_client", "")),
        created_ts=_as_float(data.get("created_ts", 0.0)),
        last_run_ts=_as_optional_float(data.get("last_run_ts")),
        last_status=_as_last_status(data.get("last_status", "")),
        last_error=_as_str(data.get("last_error", "")),
        delete_after_run=bool(data.get("delete_after_run", False)),
        # Absent on every cron written before 2026-08-26. Zero is the
        # right reading: a job with no recorded streak gets a fresh
        # notification on its next failure, which is the safe direction
        # (notify, don't silently swallow).
        consecutive_failures=_as_optional_int(data.get("consecutive_failures")) or 0,
        first_failure_ts=_as_optional_float(data.get("first_failure_ts")),
        last_failure_detail=_as_str(data.get("last_failure_detail", "")),
        # Absent on every cron written before 2026-08-28. Empty is right:
        # a firing with no note behaves as it always did.
        scratch=clamp_scratch(_as_str(data.get("scratch", ""))),
    )


# ---- narrowing helpers. Each raises ValueError on bad shape so
# _load_from_disk_locked's except-ValueError catches it and the
# entry is skipped with a warning.


def _as_str(v: object) -> str:
    if isinstance(v, str):
        return v
    return str(v)


def _as_optional_str(v: object) -> str | None:
    if v is None:
        return None
    if isinstance(v, str):
        return v
    raise ValueError(f"expected string or null, got {type(v).__name__}")


def _as_float(v: object) -> float:
    if isinstance(v, int | float):
        return float(v)
    raise ValueError(f"expected number, got {type(v).__name__}")


def _as_optional_float(v: object) -> float | None:
    if v is None:
        return None
    return _as_float(v)


def _as_optional_int(v: object) -> int | None:
    if v is None:
        return None
    if isinstance(v, int) and not isinstance(v, bool):
        return v
    raise ValueError(f"expected integer or null, got {type(v).__name__}")


def _as_schedule_kind(v: object) -> ScheduleKind:
    if isinstance(v, str) and v in {"every", "at", "cron"}:
        return v  # type: ignore[return-value]
    raise ValueError(f"invalid schedule kind: {v!r}")


def _as_approval_mode(v: object) -> ApprovalModeOverride:
    # Tolerate null → empty string so an old file without the
    # field survives a reload.
    if v is None:
        return ""
    if isinstance(v, str) and v in {"", "auto"}:
        return v  # type: ignore[return-value]
    raise ValueError(f"invalid approval_mode: {v!r}")


def _as_str_list(v: object) -> list[str]:
    """Parse a list-of-strings field, tolerating null as empty.

    Strict about element type: a grant list is a security-relevant field,
    so a malformed entry should fail the load loudly rather than be
    coerced into something that might match a tool name."""
    if v is None:
        return []
    if not isinstance(v, list):
        raise ValueError(f"expected a list of strings, got {type(v).__name__}")
    out: list[str] = []
    for i, item in enumerate(v):
        if not isinstance(item, str):
            raise ValueError(f"element {i} is {type(item).__name__}, expected str")
        out.append(item)
    return out


def _as_last_status(v: object) -> LastStatus:
    if v is None:
        return ""
    if isinstance(v, str) and v in {"", "ok", "error"}:
        return v  # type: ignore[return-value]
    raise ValueError(f"invalid last_status: {v!r}")


def _materialise(job: CronJob) -> CronJob:
    """Fill in defaults for an incoming job: id (fresh random
    hex) and created_ts (now). We don't use uuid4 because a
    shorter ID fits better in CLI output and the collision
    space is still huge at ~64 bits."""
    if not job.id:
        job.id = secrets.token_hex(8)  # 16 hex chars, ~64 bits
    if not job.created_ts:
        job.created_ts = time.time()
    # For one-shot 'at' schedules, flag delete-after-run unless
    # the caller explicitly set it.
    if job.schedule.kind == "at" and not job.delete_after_run:
        job.delete_after_run = True
    return job


# --------------------------------------------------------------- paths


SCRATCH_MAX_CHARS = 500
"""Cap on :attr:`CronJob.scratch`.

Generous for its purpose ("reported 50% at 14:02") and small enough that
injecting it into every firing costs nothing meaningful. Truncation is
silent on the write path but reported back to the model in the tool result,
so a firing that tried to store an essay learns it stored a prefix."""


def clamp_scratch(text: str) -> str:
    """Normalise and cap a scratch note. Collapses whitespace so a
    multi-line dump can't reshape the framing block it gets injected into."""
    collapsed = " ".join(text.split())
    return collapsed[:SCRATCH_MAX_CHARS]


FAILURE_NOTIFY_THRESHOLDS: tuple[int, ...] = (1, 5, 25, 100)
"""Which consecutive identical failures get pushed to the user."""

FAILURE_NOTIFY_PERIOD = 500
"""Past the last threshold, notify once every this many failures.

Deliberately not "never again". Silence-after-one trades a flood for the
worse failure: miss the single message and a dead cron looks like a
working one indefinitely. A decaying-but-never-zero cadence means a
broken job cannot hide, while a per-minute job settles to a handful of
messages a day rather than 1440."""


def should_notify_failure(failure_number: int) -> bool:
    """Whether the ``failure_number``-th consecutive identical failure
    should reach the user.

    Pure and derivable from the count alone, which is why no
    "last notified at" field is needed — the same count always yields the
    same answer, so the decision can't drift from the record.

    First failure always notifies. Then it thins out: 5th, 25th, 100th,
    and every :data:`FAILURE_NOTIFY_PERIOD` after that. For a job firing
    every minute that's messages at 0m, 5m, 25m, 100m, then roughly every
    8 hours."""
    if failure_number < 1:
        return False
    if failure_number in FAILURE_NOTIFY_THRESHOLDS:
        return True
    return failure_number > max(FAILURE_NOTIFY_THRESHOLDS) and (
        failure_number % FAILURE_NOTIFY_PERIOD == 0
    )


def default_cron_path(fitt_home: Path) -> Path:
    return fitt_home / "cron.json"
