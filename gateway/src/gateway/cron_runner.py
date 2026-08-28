"""Cron firing → agent session bridge.

Phase 4.5 task 5. Wires the :class:`CronScheduler` to the
headless agent loop so a due cron runs through the same machinery
as a chat request — identity + memory + tools + approval + audit —
minus the HTTP surface.

Produces these events per firing:

* ``cron_fired``      — at the start, before the agent runs.
* ``cron_completed``  — on success, with the final reply as body
                         (unless ``silent=True``, in which case the
                         body is empty).
* ``cron_failed``     — on any failure (upstream, tool loop, or
                         unexpected exception). Body is the error.

``approval_mode="auto"`` is honoured by wrapping the real
approval middleware with :class:`_AutoApproveWrapper`, which
replaces ``ask`` / ``trust_session`` decisions with ``auto``.
Block stays block, deny_list stays deny_list — the override only
collapses the prompt-the-user rung. That matches the doc: "the
deny list still short-circuits."
"""

from __future__ import annotations

import logging
import time
import traceback
from typing import TYPE_CHECKING, Any

from .agent_loop import run_agent_loop
from .capabilities import build_capability_block
from .cron import CronJob, should_notify_failure
from .events import EventLog
from .events import new_entry as new_event
from .orchestrator import run_orchestrated_turn
from .router import AliasRouter
from .tools import ApprovalBucket, ApprovalDecision, Tool, ToolContext, ToolRegistry

if TYPE_CHECKING:
    from .config import Config
    from .memory import MemoryStore

_log = logging.getLogger(__name__)


FIRING_DEFAULT_TOOLS: frozenset[str] = frozenset(
    {
        # The point of a scheduled job: tell the user something.
        "send_message",
        # Reads. Can't damage anything, and a monitoring cron needs them
        # (U2 watches a status file via read_file).
        "read_file",
        "list_directory",
        "glob_search",
        "grep_repo",
        "git_status",
        "git_diff",
        "list_capabilities",
        "memory_search",
        "spec_list",
        "spec_read",
        "cron_list",
        # Lets a polling firing remember what it last reported, which is
        # what "only tell me when the state changes" requires. Safe to
        # grant: it writes only the firing job's own note, derived from the
        # session key, so it cannot reach another cron and has no effect
        # the user sees.
        "cron_remember",
        "todo_list",
        "learn_list",
        # The user's own lists. Reversible, visible, and theirs.
        "todo_add",
        "todo_done",
        "todo_remove",
        # Plan bookkeeping, internal to the turn.
        "todowrite",
    }
)
"""Tools a cron firing may use without an explicit grant.

A firing runs with nobody watching. On 2026-08-17 a reminder's firing ran
``project_shell`` on the operator's hub; the prompt-level fix was tried
first and the symptom recurred on 2026-08-19 with correctly-authored text,
so the surface itself is what has to be bounded (least privilege, not
intent classification — earlier attempts to categorise "remind vs task"
and "say vs do" were rejected as false dichotomies).

What's deliberately NOT here, and why each needs ``extra_tools``:

* ``project_shell`` / ``run_tests`` — arbitrary command execution.
* ``write_file`` / ``edit_file`` / ``git_commit`` — mutate a repo.
* ``http_get`` / ``web_search`` — reach the network.
* ``learn_add`` / ``learn_remove`` — write a global lesson injected into
  every future prompt, so a bad firing poisons later turns.
* the cron mutators (``cron_add``, ``cron_update``, ``cron_remove``,
  ``cron_pause``, ``cron_resume``) — the framing already tells a firing
  not to reschedule itself; this makes the prose enforceable. A cron that
  genuinely manages other crons must say so.

``U1``'s own example ("a briefing of open PRs") needs a grant under this
rule. That's a deliberate behaviour change, not an oversight: the briefing
is a world-touching job and should be declared as one."""


class CronRunner:
    """Executes a cron firing against the agent loop.

    Stateless apart from the collaborator references it holds
    (registry, approval middleware, event log, etc). One instance
    lives on ``app.state.cron_runner``; the :class:`CronScheduler`
    uses its :meth:`fire` method as the ``on_fire`` callback.
    """

    def __init__(
        self,
        *,
        config: Config,
        tool_registry: ToolRegistry,
        approval: Any,
        memory: MemoryStore,
        events: EventLog,
        audit: Any = None,
        project_registry: Any = None,
        execution_backend: Any = None,
        capability_gaps: Any = None,
        cron_service: Any = None,
        local_shell: Any = None,
        lessons: Any = None,
        artifact_store: Any = None,
        turns: Any = None,
        plan_store: Any = None,
        retrieval: Any = None,
        todos: Any = None,
        prompt_resolver: Any = None,
    ) -> None:
        self._config = config
        self._tool_registry = tool_registry
        self._approval = approval
        self._memory = memory
        self._events = events
        self._audit = audit
        self._project_registry = project_registry
        self._execution_backend = execution_backend
        self._capability_gaps = capability_gaps
        self._cron_service = cron_service
        self._local_shell = local_shell
        self._lessons = lessons
        self._artifact_store = artifact_store
        self._turns = turns
        self._plan_store = plan_store
        self._retrieval = retrieval
        self._todos = todos
        self._prompt_resolver = prompt_resolver

    # -------------------------------------------------- public API

    async def fire(self, job: CronJob) -> None:
        """Run ``job`` through the agent loop and emit events.

        Called by :class:`gateway.cron_scheduler.CronScheduler`
        when a job is due. Never raises — errors become
        ``cron_failed`` events so the scheduler's
        ``last_status`` / ``last_error`` and the Telegram push
        both stay in sync.
        """
        session_key = f"cron:{job.id}:{int(time.time())}"
        alias = job.agent_alias or self._default_alias()

        # Phase 4.8: turn_id is generated once per firing, used
        # by both the turn_started event below and the
        # ToolContext constructed inside _run.
        import uuid as _uuid

        turn_id = str(_uuid.uuid4())

        # --- cron_fired ---
        self._emit(
            kind="cron_fired",
            session_key=session_key,
            title=f"cron {job.name!r}",
            body="",
            meta={"cron_id": job.id, "alias": alias},
        )

        # Phase 4.8: turn_started / turn_finished around the
        # actual agent-loop work so the per-turn event stream
        # reflects cron firings alongside chat requests.
        from .turn_events import record_turn_finished, record_turn_started

        record_turn_started(
            self._turns,
            turn_id,
            session_key,
            alias=alias,
            client=job.created_by_client or "cron",
            user_msg_len=len(job.message or ""),
        )

        try:
            result = await self._run(job, session_key, alias, turn_id=turn_id)
        except Exception as exc:  # pragma: no cover - defensive
            _log.exception("cron.run_failed", extra={"cron_id": job.id})
            record_turn_finished(
                self._turns,
                turn_id,
                session_key,
                status="upstream_error",
                iterations=0,
                final_reply_len=0,
            )
            body, streak_meta = self._note_failure(job, f"{type(exc).__name__}: {exc}")
            self._emit(
                kind="cron_failed",
                session_key=session_key,
                title=f"cron {job.name!r} failed",
                body=body,
                meta={"cron_id": job.id, "alias": alias, **streak_meta},
            )
            # Re-raise so the scheduler marks last_status=error.
            raise

        # Map agent-loop status to an event kind.
        if result.status == "ok":
            # A success ends any suppression, so the next failure is
            # reported immediately rather than inheriting a streak that
            # has since been fixed.
            self._clear_failure_streak(job)
            record_turn_finished(
                self._turns,
                turn_id,
                session_key,
                status="ok",
                iterations=result.iterations,
                final_reply_len=len(result.assistant_text or ""),
            )
            self._emit(
                kind="cron_completed",
                session_key=session_key,
                title=f"cron {job.name!r}",
                # Silent crons produce the event but no body —
                # Telegram push skips delivery for empty-body
                # cron_completed events (wiring lands in task 7).
                body="" if job.silent else result.assistant_text,
                meta={
                    "cron_id": job.id,
                    "alias": alias,
                    "iterations": result.iterations,
                    "silent": job.silent,
                },
            )
            # Persist the turn so the model remembers what
            # happened on this firing when the same cron fires
            # again (or when the user looks at the session
            # history manually).
            if self._memory is not None and job.message and result.assistant_text:
                try:
                    self._memory.append_turn(
                        session_key,
                        job.message,
                        result.assistant_text,
                        tool_calls=(result.tool_calls_for_memory or None),
                    )
                except Exception as exc:
                    _log.warning(
                        "cron.memory_append_failed",
                        extra={"cron_id": job.id, "error": str(exc)},
                    )
            return

        if result.status == "tool_loop_exhausted":
            record_turn_finished(
                self._turns,
                turn_id,
                session_key,
                status="tool_loop_exhausted",
                iterations=result.iterations,
                final_reply_len=0,
            )
            body, streak_meta = self._note_failure(job, "tool-call loop did not terminate")
            self._emit(
                kind="cron_failed",
                session_key=session_key,
                title=f"cron {job.name!r} failed",
                body=body,
                meta={
                    "cron_id": job.id,
                    "alias": alias,
                    "iterations": result.iterations,
                    "reason": "tool_loop_exhausted",
                    **streak_meta,
                },
            )
            raise RuntimeError("tool_loop_exhausted")

        # upstream_error
        record_turn_finished(
            self._turns,
            turn_id,
            session_key,
            status="upstream_error",
            iterations=result.iterations,
            final_reply_len=0,
        )
        err_detail = (
            f"{type(result.error).__name__}: {result.error}"
            if result.error is not None
            else "unknown upstream error"
        )
        body, streak_meta = self._note_failure(job, err_detail)
        self._emit(
            kind="cron_failed",
            session_key=session_key,
            title=f"cron {job.name!r} failed",
            body=body,
            meta={
                "cron_id": job.id,
                "alias": alias,
                "reason": "upstream_error",
                "traceback": _tb_tail(result.error),
                **streak_meta,
            },
        )
        raise RuntimeError(err_detail)

    # -------------------------------------------------- failure streaks

    def _note_failure(self, job: CronJob, detail: str) -> tuple[str, dict[str, Any]]:
        """Record this failure and return ``(body, extra_meta)``.

        The streak is entirely runner-owned — count, start timestamp and
        the error text it is counting (``last_failure_detail``). It
        deliberately does *not* compare against ``last_error``, which the
        scheduler writes in its own format after this returns: borrowing
        that field would make suppression depend on another component's
        write ordering, and since ``_mark_run`` is best-effort a failed
        bookkeeping write would silently reset the streak and re-notify.

        Always returns a body: the event is emitted either way, since the
        event log is the audit trail ``fitt inbox`` reads. Suppression is a
        delivery decision, signalled to the Telegram pusher via
        ``suppressed`` in the meta, not a decision to forget the failure.
        """
        now = time.time()
        streak = job.consecutive_failures if _same_failure(detail, job.last_failure_detail) else 0
        failure_number = streak + 1
        first_ts = job.first_failure_ts if streak and job.first_failure_ts else now
        notify = should_notify_failure(failure_number)

        if self._cron_service is not None:
            try:
                self._cron_service.update(
                    job.id,
                    consecutive_failures=failure_number,
                    first_failure_ts=first_ts,
                    last_failure_detail=detail,
                )
            except Exception as exc:  # pragma: no cover - defensive
                # A bookkeeping write must not turn one failure into two.
                # Losing the count only costs an extra notification.
                _log.warning(
                    "cron.failure_streak_write_failed",
                    extra={"cron_id": job.id, "error": str(exc)},
                )

        body = _format_failure_body(
            detail,
            failure_number=failure_number,
            first_failure_ts=first_ts,
            cron_id=job.id,
            now=now,
        )
        meta: dict[str, Any] = {
            "consecutive_failures": failure_number,
            "suppressed": not notify,
        }
        if not notify:
            _log.info(
                "cron.failure_notification_suppressed",
                extra={"cron_id": job.id, "consecutive_failures": failure_number},
            )
        return body, meta

    def _clear_failure_streak(self, job: CronJob) -> None:
        """Reset after a success, so the next failure notifies immediately."""
        if (
            job.consecutive_failures == 0
            and job.first_failure_ts is None
            and not job.last_failure_detail
        ):
            return
        if self._cron_service is None:
            return
        try:
            self._cron_service.update(job.id, clear_failure_streak=True)
        except Exception as exc:  # pragma: no cover - defensive
            _log.warning(
                "cron.failure_streak_clear_failed",
                extra={"cron_id": job.id, "error": str(exc)},
            )

    # -------------------------------------------------- internals

    async def _run(
        self,
        job: CronJob,
        session_key: str,
        alias: str,
        *,
        turn_id: str,
    ) -> Any:
        """Build the initial message list and invoke the loop.

        Kept small on purpose — cron firings mirror chat requests
        almost exactly, minus the request-body extras and stream
        wrapping. The agent loop module owns the real behaviour.
        """
        # Bound the surface FIRST, so every downstream use of the
        # NOTE: see _firing_registry for the least-privilege rationale.
        # registry — the capability block the model reads, the tools
        # array on the wire, and the loop's own lookup/approval path —
        # sees the same restricted view. Deriving it once here is the
        # point: three call sites that each had to remember to filter
        # would be three chances to forget.
        firing_registry = self._firing_registry(job)

        # System prompt: capability block + identity/memory + the
        # cron-runner framing.
        capability_block = build_capability_block(firing_registry)
        framing = _build_cron_framing(job)
        system_prefix = f"{capability_block}\n\n{framing}"
        if self._memory is not None:
            ctx = self._memory.load_context(session_key)
            if ctx.system_prefix:
                system_prefix = f"{system_prefix}\n\n{ctx.system_prefix}"
            history = ctx.history_messages
        else:
            history = []

        messages: list[dict[str, Any]] = []
        if system_prefix:
            messages.append({"role": "system", "content": system_prefix})
        messages.extend(history)
        messages.append({"role": "user", "content": job.message})

        # Observability: log a short fingerprint of the system
        # prompt so we can tell from logs whether the framing
        # actually reached the model on a given firing. Full
        # prompt would be too noisy; the first 200 chars of each
        # section header is enough to confirm "capabilities +
        # scheduled firing + identity" all present.
        _log.info(
            "cron.runner.prompt_built",
            extra={
                "cron_id": job.id,
                "system_len": len(system_prefix),
                "system_head": system_prefix[:200],
                "has_scheduled_firing_section": "[Scheduled firing]" in system_prefix,
                "has_current_time": "[Current time]" in system_prefix,
                "history_turns": len(history),
            },
        )

        # Approval wrapper honours job.approval_mode.
        approval_for_firing: Any = self._approval
        if job.approval_mode == "auto":
            approval_for_firing = _AutoApproveWrapper(self._approval)

        # Phase 4.8: turn_id is generated in fire() and passed
        # in as a kwarg so both turn_started and every turn event
        # inside the loop share the same handle.

        tool_ctx = ToolContext(
            client=job.created_by_client or "cron",
            session_key=session_key,
            projects=self._project_registry,
            backend=self._execution_backend,
            policy=self._tool_registry.policy,
            audit=self._audit,
            cron=self._cron_service,
            events=self._events,
            local_shell=self._local_shell,
            lessons=self._lessons,
            turns=self._turns,
            turn_id=turn_id,
            web_search_backend=self._config.web.search_backend,
            plan_store=self._plan_store,
            retrieval=self._retrieval,
            todos=self._todos,
            known_aliases=tuple(self._config.aliases),
        )

        alias_router = AliasRouter(self._config)

        # FITT's registered tools are injected into the request
        # body so the model can call them. Same shape the HTTP
        # endpoint uses via ``_inject_fitt_tools``.
        request_body_extras: dict[str, Any] = {
            "tools": [t.to_openai_schema() for t in firing_registry.list_all()],
            "tool_choice": "auto",
        }

        # Phase 12: route through the plan -> execute orchestrator when
        # this alias is opted in (Config.orchestration); otherwise the
        # flat loop exactly as before. Default off, so cron behaviour
        # is unchanged until an alias is enabled.
        if (
            self._config.is_orchestrated(alias)
            and self._prompt_resolver is not None
            and self._plan_store is not None
        ):
            ocfg = self._config.orchestration.get(alias)
            return await run_orchestrated_turn(
                alias=alias,
                messages=messages,
                request_body_extras=request_body_extras,
                alias_router=alias_router,
                tool_registry=firing_registry,
                approval=approval_for_firing,
                tool_ctx=tool_ctx,
                prompt_resolver=self._prompt_resolver,
                session_key=session_key,
                planner_alias=ocfg.planner_alias if ocfg is not None else "",
                planner_max_iterations=(ocfg.planner_iterations if ocfg is not None else None),
                executor_max_iterations=(ocfg.executor_iterations if ocfg is not None else None),
                artifact_store=self._artifact_store,
            )

        return await run_agent_loop(
            alias=alias,
            messages=messages,
            request_body_extras=request_body_extras,
            alias_router=alias_router,
            tool_registry=firing_registry,
            approval=approval_for_firing,
            tool_ctx=tool_ctx,
            session_key=session_key,
            artifact_store=self._artifact_store,
        )

    def _firing_registry(self, job: CronJob) -> ToolRegistry:
        """The tool surface this firing gets: safe defaults + its grants.

        Least privilege for unattended work. A grant naming a tool that
        isn't registered on this deployment is ignored rather than an
        error — the same posture the rest of the harness takes toward
        conditionally-registered tools like ``memory_search``.

        Logged at info: the surface a firing ran with is the first thing
        you want when a scheduled job did something surprising, and it is
        otherwise invisible after the fact."""
        granted = set(job.extra_tools)
        allowed = FIRING_DEFAULT_TOOLS | granted
        view = self._tool_registry.restricted_to(
            allowed,
            reason=(
                "scheduled jobs run unattended, so they get a reduced "
                "tool surface. The operator can grant it to this cron "
                f"by adding it to extra_tools on cron {job.id!r}"
            ),
        )

        withheld = sorted(set(self._tool_registry.list_names()) - set(view.list_names()))
        if withheld:
            _log.info(
                "cron.firing_tools_restricted",
                extra={
                    "cron_id": job.id,
                    "granted": sorted(granted),
                    "withheld_count": len(withheld),
                    "withheld_head": withheld[:8],
                },
            )
        return view

    def _default_alias(self) -> str:
        """Resolve job.agent_alias='' to the gateway's default.

        Falls back to ``fitt-default`` — the user's everyday
        alias — rather than silently upgrading to ``fitt-smart``.
        The principle (roadmap §7: "models are configuration,
        not architecture") says the operator's choice wins; our
        job is to surface when that choice isn't handling a
        workload well, not to route around it invisibly.

        Tool-calling in cron firings is where weak local models
        (qwen2.5-coder:14b observed 2026-05-07) most visibly
        fail — they narrate tool JSON in content instead of
        emitting a tool_calls structure. The right response is
        (a) test whether the operator's actually-configured
        local model handles it (llm-checker toolcheck, or the
        opt-in real-model trajectory suite), and (b) let the
        operator pick a different local model or explicitly
        pin ``agent_alias: fitt-smart`` per-cron when they
        want the cloud route.

        Resolution order:

        1. ``fitt-default`` — the operator's chosen everyday
           alias. Used first because the whole alias system
           exists to let the operator pick.
        2. First alias in the map — last-resort fallback for
           test configs and unusual deployments that don't
           define fitt-default.
        """
        aliases = list(self._config.aliases.keys())
        if "fitt-default" in aliases:
            return "fitt-default"
        return aliases[0] if aliases else "fitt-default"

    def _emit(
        self,
        *,
        kind: str,
        session_key: str,
        title: str,
        body: str,
        meta: dict[str, Any],
    ) -> None:
        if self._events is None:
            return
        try:
            self._events.append(
                new_event(
                    kind=kind,
                    session_key=session_key,
                    title=title,
                    body=body,
                    meta=meta,
                )
            )
        except Exception as exc:
            _log.warning("cron.event_emit_failed", extra={"error": str(exc)})


# --------------------------------------------------------------- helpers


class _AutoApproveWrapper:
    """Wraps an ApprovalMiddleware, substituting AUTO for any
    ASK / TRUST_SESSION decisions so a cron with ``approval_mode
    == "auto"`` doesn't sit around waiting for a user it can't
    prompt.

    AUTO / BLOCK / YOLO fall through unchanged. Deny-list hits,
    which the real middleware resolves before bucket lookup,
    are preserved — we don't second-guess the deny list.

    Implementation note: we resolve the bucket up front via the
    registry rather than calling ``self._inner.check`` and
    inspecting the result, because ``inner.check`` on an ASK-
    bucket tool blocks for the full ``approval_timeout_secs``
    waiting on a human tap that will never arrive. With the
    historical 45s default that was annoying but bounded; with
    the post-2026-05-13 10-minute default it would lock the
    cron firing for ten minutes per ASK call. The same
    short-circuit was needed before — the wrapper was just
    accidentally working because nothing exercised it past the
    timeout."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    async def check(
        self, tool: Tool, args: dict[str, Any], context: ToolContext
    ) -> ApprovalDecision:
        # Mirror the deny-list short-circuit so destructive
        # commands are still blocked even under auto-mode.
        # Same logic as ApprovalMiddleware.check: if the tool
        # surfaces a shell command and the deny list matches,
        # reject. Doesn't enter the inner check at all.
        from .tools import deny_list

        if tool.shell_command_for is not None:
            command_str = tool.shell_command_for(args)
            if command_str:
                hit = deny_list.check(command_str)
                if hit is not None:
                    return ApprovalDecision.denied_deny_list(
                        detail=(
                            f"Tool {tool.name!r} blocked by the deny list "
                            f"under cron auto-mode: {hit.label}."
                        )
                    )

        # Resolve the bucket without entering the inner's wait
        # path. We rely on the registry's policy ladder (the
        # same ladder ApprovalMiddleware.check uses) to figure
        # out what bucket this tool sits in, then translate
        # ASK / TRUST_SESSION / YOLO to AUTO directly.
        bucket = self._inner._registry.resolve_bucket(
            tool, client=context.client, session_key=context.session_key
        )
        if bucket is ApprovalBucket.AUTO:
            return ApprovalDecision.auto()
        if bucket is ApprovalBucket.BLOCK:
            return ApprovalDecision.blocked(
                detail=(
                    f"Tool {tool.name!r} is blocked by policy for "
                    f"client {context.client!r} and approval_mode=auto "
                    f"does not override block."
                )
            )
        # ASK / TRUST_SESSION / YOLO under cron auto-mode all
        # collapse to AUTO. The tool runs without prompting.
        return ApprovalDecision.auto(detail=f"cron auto-approve (was {bucket.value})")

    # Pass-through surface: request_approval / resolve_approval
    # don't exist in this wrapper because a cron never awaits a
    # human. The approval middleware provides them for the chat
    # handler's HTTP-facing approval endpoints.
    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def _same_failure(new_error: str, previous_error: str) -> bool:
    """Whether two failure texts are the same recurring problem.

    Compared after trimming because the interesting cases — an expired
    credential, an unreachable host — reproduce their message verbatim.
    A *changed* error means something new happened and deserves its own
    notification, so it restarts the streak rather than inheriting a
    suppression earned by a different fault."""
    return bool(previous_error) and new_error.strip() == previous_error.strip()


def _format_failure_body(
    detail: str,
    *,
    failure_number: int,
    first_failure_ts: float | None,
    cron_id: str,
    now: float,
) -> str:
    """The user-facing failure text.

    A repeat carries what the first one couldn't: how many times and for
    how long, which is what distinguishes "a blip" from "systematically
    broken since lunch". It also names the cron id and the phrasing that
    stops it — ``cron_pause`` is already an auto-bucket tool, so the id is
    the only thing the user was missing. Worth stating explicitly because
    a model was observed inventing an affordance here ("type cancel
    <id>"), which does not exist."""
    lines = [detail]
    if failure_number > 1:
        span = ""
        if first_failure_ts is not None and now > first_failure_ts:
            span = f" over {_humanise_duration(now - first_failure_ts)}"
        lines.append(f"Failed {failure_number} times in a row{span} with the same error.")
    lines.append(f"To stop it: reply “pause cron {cron_id}”. (id: {cron_id})")
    return "\n".join(lines)


def _humanise_duration(seconds: float) -> str:
    """``90`` -> ``"1m"``, ``5400`` -> ``"1h30m"``, ``200000`` -> ``"2d7h"``.

    Coarse on purpose: the reader wants "has this been broken for minutes
    or for days", not a precise interval."""
    total = int(seconds)
    if total < 60:
        return f"{total}s"
    minutes = total // 60
    if minutes < 60:
        return f"{minutes}m"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours}h{minutes}m" if minutes else f"{hours}h"
    days, hours = divmod(hours, 24)
    return f"{days}d{hours}h" if hours else f"{days}d"


def _tb_tail(exc: BaseException | None, limit: int = 800) -> str:
    """Last ~limit chars of a traceback string. Useful meta for
    cron_failed events without blowing up the log line."""
    if exc is None:
        return ""
    tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    return tb[-limit:]


def _build_cron_framing(job: CronJob) -> str:
    """Render the cron-firing's system-prompt framing.

    Sits between the capability block and identity/memory. Its
    whole job is to stop the model from treating the stored
    ``job.message`` as a fresh instruction to *create* a cron.
    Observed live 2026-05-07: a firing of "It's time to go have
    lunch" produced a reply with JSON-in-text for a fresh
    ``cron_add`` call instead of the plain reminder. The model
    pattern-matches on "schedule-flavoured language + cron_add
    is in the tool list" and tries to re-schedule itself.

    The framing is deliberately short and concrete. Two things
    it pins:

    1. **You are the scheduled firing.** The stored message is
       what the user wanted to hear or have done at this moment,
       not a request to set up a new reminder.
    2. **Tools are allowed but not required.** A monitoring cron
       legitimately needs to call tools; a reminder cron does
       not. The framing permits both without embedding concrete
       example phrases — a naked qwen-coder happily copied a
       bracketed example ("check the build and tell me when
       it's done") as its actual input on 2026-05-07, so the
       rule now is: no example sentences in the framing prose.
       Name the tools (`send_message`, etc.), don't name a
       situation that parses as a user request.

    We include the job's name + schedule kind so the model sees
    context ("this is the 'lunch reminder' every 1d cron") and
    can phrase its reply appropriately. No stored JSON of the
    cron's internals — just the human-meaningful shape.
    """
    kind = job.schedule.kind
    # Short human-readable shape for the schedule. Mirrors the
    # cron_tools ``_format_schedule`` output but inlined here to
    # avoid an import cycle (cron_runner -> tools.cron_tools ->
    # cron_runner).
    if kind == "every" and job.schedule.every_secs is not None:
        n = job.schedule.every_secs
        if n % 3600 == 0:
            schedule_phrase = f"every {n // 3600}h"
        elif n % 60 == 0:
            schedule_phrase = f"every {n // 60}m"
        else:
            schedule_phrase = f"every {n}s"
    elif kind == "at":
        schedule_phrase = "one-shot"
    elif kind == "cron":
        schedule_phrase = f"cron {job.schedule.cron_expr}"
    else:
        schedule_phrase = kind

    # The note the previous firing left, if any. Named as a mechanism, with
    # no example sentence — the framing's standing rule, earned when a
    # naked qwen-coder copied a bracketed example as its actual input.
    if job.scratch:
        memory_block = (
            "\n"
            f"Note your previous firing left for you: {job.scratch}\n"
            "Use it to decide whether anything has changed since then. If "
            "nothing has, say so briefly and do not push a notification. "
            "When you do report something, call `cron_remember` to record "
            "what you reported so your next firing can compare.\n"
        )
    else:
        memory_block = (
            "\n"
            "Each firing of this job is a fresh session and remembers "
            "nothing by default. If this job is polling something and "
            "should only speak when the state changes, call "
            "`cron_remember` to leave yourself a note for next time.\n"
        )

    return (
        "[Scheduled firing]\n"
        f"You are running as a scheduled agent session for the cron "
        f"{job.name!r} ({schedule_phrase}). The next user message in "
        "this conversation is the stored prompt the user asked you to "
        "act on at this moment. It is NOT a fresh request to create "
        "or re-create a cron — do not call `cron_add`, `cron_update`, "
        "or any cron tool other than `cron_remember` in response to "
        "it.\n"
        "\n"
        "Respond to the stored prompt the way you would respond to a "
        "fresh chat turn carrying the same text. If it asks for "
        "information, fetch it and answer. If it tells you to push a "
        "notification out, call `send_message`. If it is something "
        "the user wanted to hear out loud, deliver it as a short "
        "natural reply. Do not narrate tool JSON in your reply; "
        "actually call the tool, or don't.\n"
        f"{memory_block}"
        "\n"
        "Match the user's preferred reply tone. Keep it brief."
    )
