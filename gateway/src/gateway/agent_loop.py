"""Headless agent loop — dispatch, tool-execute, repeat, return.

Extracted from :mod:`gateway.chat` during Phase 4.5 so cron
firings (and, later, the Phase 6 spec runner) can drive the same
machinery without an HTTP request in flight. The chat endpoint
now wraps this function with its stream/non-stream envelope
shaping and request logging; the cron fire callback calls it
directly with a synthesized ``messages`` list.

What "headless" means here:

* No ``Request`` / ``Response`` types; pure async function.
* Takes the alias router, tool registry, approval middleware,
  memory store, and a pre-built :class:`ToolContext`. The caller
  owns wiring — this module owns the loop.
* Returns a :class:`AgentLoopResult` with everything the caller
  needs to build a response or emit an event: the final assistant
  text, the raw response dict from the upstream model, the full
  message list (for memory replay or detached-delivery
  continuation), token counts, and a ``status`` discriminant.
* Bounded by ``_MAX_TOOL_CALL_ITERATIONS`` (10). Going over emits
  ``status="tool_loop_exhausted"`` so the caller can surface the
  right HTTP code (504 for chat) or event kind (``cron_failed``
  for cron).

What this module *doesn't* do:

* HTTP status translation — live in :mod:`chat`.
* Streaming-envelope rewriting — live in :mod:`chat`.
* Cost computation — trivial on the caller side via
  :func:`gateway.cost.estimate_cost` + ``model_used`` + token
  counts.
* Memory persistence — caller owns it. We *do* read the
  capability-gap log because parsing the final assistant text
  for gaps is a loop-level concern (we need the last reply in
  hand); the caller passes in the log it wants us to write to.
"""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any

from .audit import new_entry as new_audit_entry
from .capabilities import parse_gap
from .errors import NoBackendAvailable, UnknownAlias, UnknownTool
from .memory import PersistedToolCall
from .router import AliasRouter
from .tool_artifacts import ArtifactStore
from .tools import ApprovalDecision, Tool, ToolContext, ToolRegistry, ToolResult

_log = logging.getLogger(__name__)


# Safety rail on tool-call loops. The model could in principle
# call tools forever; bound it. Picked by feel — enough for a
# multi-step "read a few files, grep, summarize" turn without
# giving a runaway loop room to fester.
_MAX_TOOL_CALL_ITERATIONS = 10

# Loop brake (2026-08-10). A model that never registers a tool result
# re-emits the SAME call every iteration until the cap: 10 slow
# round-trips, a context blown out by accumulated history, an empty
# reply to the user — and, worst, N duplicate side effects (gemma4 wrote
# "call the doctor" into the todo list 10 times). No-progress detection
# is standard in agent loops, so we apply it generically: a call whose
# (name, args) already SUCCEEDED this turn is not executed again;
# instead the model is handed a corrective tool result telling it the
# work is done and to answer. That preserves the chance to recover into
# a good reply (a hard stop would just truncate the turn). If the model
# keeps repeating past this many corrections, we stop the loop.
_MAX_REPEATED_CALLS = 3

# Per-tool ceiling on *successful* calls in one turn (2026-08-27).
#
# The signature brake above only catches an EXACT (name, args) repeat, and
# on 2026-08-26 hermes3 slipped nine calls past it: `send_message` with a
# slightly reworded "did you receive it?" each time, waiting for a user
# reply that cannot arrive mid-turn. Nine distinct signatures, so
# `repeated_calls` never moved, and only the iteration cap stopped it — by
# which point the user had nine pushes and no final reply.
#
# Counting by tool NAME catches near-duplicates by construction, without
# guessing at text similarity (a threshold nobody can tune honestly).
#
# The ceiling has to clear legitimate fan-out: `deadline_sweep` calls
# cron_add three times for three deadlines, and a read-heavy turn may open
# several files. Five leaves room for both while still stopping a spiral
# less than halfway to the iteration cap.
_MAX_CALLS_PER_TOOL = 5

_REPEAT_NOTICE = (
    "You already called {tool} with these exact arguments earlier in this "
    "turn and it SUCCEEDED. It was not run again (repeating it would "
    "duplicate the effect). Its result was: {result}\n"
    "Do not call this tool again. Reply to the user now with your final "
    "answer, based on what you have."
)

_TOOL_CEILING_NOTICE = (
    "You have already called {tool} successfully {count} times in this "
    "turn, which is the limit. It was NOT run again. If you are waiting "
    "for the user to respond, note that they cannot reply until you finish "
    "this turn — so stop calling {tool} and give your final answer now, "
    "based on what you have."
)


def call_signature(call: dict[str, Any]) -> str:
    """Stable identity for a tool call: name + canonicalised args.

    ``sort_keys`` so argument order from the model can't disguise a
    duplicate; ``default=str`` so an exotic value can't raise here."""
    name = ""
    fn = call.get("function")
    if isinstance(fn, dict):
        name = str(fn.get("name", ""))
    try:
        args_json = json.dumps(tool_call_args(call), sort_keys=True, default=str)
    except Exception:  # pragma: no cover - defensive
        args_json = "<unserialisable>"
    return f"{name}:{args_json}"


# --------------------------------------------------------------- result


@dataclass(slots=True)
class AgentLoopResult:
    """What the loop produces. ``status`` is the discriminant:

    * ``"ok"`` — model produced a final assistant reply; consumer
      should deliver ``assistant_text`` (and usually append to
      memory).
    * ``"tool_loop_exhausted"`` — hit the iteration cap; consumer
      should surface as an error to the user and probably log.
    * ``"tool_loop_repeated"`` — the loop brake stopped a model that
      kept re-emitting an already-successful call despite corrections.
      Treated like ``ok`` by consumers (deliver whatever
      ``assistant_text`` we have): the work was done, the model just
      wouldn't stop asking for it, so salvaging beats a 504.
    * ``"upstream_error"`` — the upstream model dispatch raised;
      ``error`` carries the exception for translation.

    ``response_obj``, ``model_used``, ``fallback_used``, and
    ``messages`` are useful regardless of status (a late
    ``upstream_error`` still has partial data)."""

    status: str
    assistant_text: str = ""
    response_obj: Any = None
    model_used: Any = None
    fallback_used: bool = False
    in_tokens: int = 0
    out_tokens: int = 0
    iterations: int = 0
    error: Exception | None = None
    messages: list[dict[str, Any]] = field(default_factory=list)
    tool_calls_for_memory: list[PersistedToolCall] = field(default_factory=list)
    """Phase 5 — structured record of every tool call this turn
    executed. Populated by :func:`run_agent_loop` regardless of
    ``status`` (a failed turn still ran tools that the caller
    might want to persist). Consumers pass this list to
    :meth:`MemoryStore.append_turn(tool_calls=...)` so future
    context sees the OUTCOME of past tool calls, not just the
    paraphrased reply."""


# --------------------------------------------------------------- response shape helpers


def response_to_dict(response: Any) -> dict[str, Any] | None:
    """Coerce a LiteLLM response (pydantic or dict) to a dict."""
    if response is None:
        return None
    if hasattr(response, "model_dump"):
        dumped = response.model_dump(exclude_none=True)
        return dumped if isinstance(dumped, dict) else None
    if isinstance(response, dict):
        return response
    return None


def extract_tool_calls(response: Any) -> list[dict[str, Any]]:
    """Return the model's ``tool_calls`` array from a response, or
    ``[]`` if no tools were requested. Handles the subtle case
    where finish_reason is ``"stop"`` but tool_calls is present
    anyway — treat as "done", ignore the dangling calls."""
    dumped = response_to_dict(response)
    if dumped is None:
        return []
    choices = dumped.get("choices")
    if not isinstance(choices, list) or not choices:
        return []
    choice0 = choices[0]
    if not isinstance(choice0, dict):
        return []
    finish_reason = choice0.get("finish_reason")
    msg = choice0.get("message")
    if not isinstance(msg, dict):
        return []
    tool_calls = msg.get("tool_calls")
    if not isinstance(tool_calls, list) or not tool_calls:
        return []
    if finish_reason not in (None, "tool_calls"):
        return []
    return [tc for tc in tool_calls if isinstance(tc, dict)]


def assistant_message_from_response(response: Any) -> dict[str, Any] | None:
    dumped = response_to_dict(response)
    if dumped is None:
        return None
    choices = dumped.get("choices")
    if not isinstance(choices, list) or not choices:
        return None
    choice0 = choices[0]
    if not isinstance(choice0, dict):
        return None
    msg = choice0.get("message")
    return msg if isinstance(msg, dict) else None


_TEMPLATE_TOKEN_RE = re.compile(
    r"""<\|[a-z0-9_\-]{1,40}\|?>|\[/?(?:INST|SYS|s)\]|<<(?:SYS|/SYS)>>""",
    re.IGNORECASE,
)
"""Chat-template control tokens that sometimes escape into content.

Not an attempt to enumerate every template dialect — just the shapes
observed leaking, plus the two common Llama-family ones. Deliberately
narrow: a token must look like a delimiter, so ordinary prose containing
``<`` is untouched."""


def strip_template_tokens(text: str) -> str:
    """Remove chat-template control tokens from a user-visible reply.

    ``<|tool_response>`` reached a real user five times this month as the
    ENTIRE reply after a successful `cron_add` — the reminder was created,
    so every objective check passed on the side effect, and only the
    frontier judge ever noticed the user was shown a raw delimiter. It's
    been the most-reproduced open item in observed-issues.

    Whether the model emits it or FITT fails to strip it was never
    separated, and this is deliberately agnostic: a reply that is only
    template tokens is garbage either way, and suppressing it here — at
    the single point every non-streaming reply passes through — costs one
    regex and cannot make a good reply worse.

    Returns ``""`` when nothing survives, which callers already handle:
    an empty reply reads as "no reply" rather than as noise, and the
    delivered side effect still stands on its own."""
    if not text or ("<" not in text and "[" not in text):
        return text
    return _TEMPLATE_TOKEN_RE.sub("", text).strip()


def extract_assistant_text(response: Any) -> str:
    """Pull the assistant's text from a non-streaming response.

    Template control tokens are stripped here rather than at each call
    site: this is the one funnel every non-streaming reply passes
    through, so a leak can't reappear via a path someone forgot."""
    dumped = response_to_dict(response)
    if not dumped:
        return ""
    choices = dumped.get("choices")
    if not isinstance(choices, list) or not choices:
        return ""
    msg = choices[0].get("message") if isinstance(choices[0], dict) else None
    if not isinstance(msg, dict):
        return ""
    content = msg.get("content")
    if not isinstance(content, str):
        return ""
    cleaned = strip_template_tokens(content)
    if cleaned != content:
        _log.warning(
            "agent_loop.template_token_stripped",
            extra={
                "original_len": len(content),
                "cleaned_len": len(cleaned),
                "head": content[:80],
            },
        )
    return cleaned


def extract_usage(response: Any) -> tuple[int, int]:
    if response is None:
        return 0, 0
    usage = getattr(response, "usage", None) or (
        response.get("usage") if isinstance(response, dict) else None
    )
    if not usage:
        return 0, 0
    if hasattr(usage, "prompt_tokens"):
        return int(usage.prompt_tokens or 0), int(usage.completion_tokens or 0)
    if isinstance(usage, dict):
        return (
            int(usage.get("prompt_tokens", 0)),
            int(usage.get("completion_tokens", 0)),
        )
    return 0, 0


def _attempted_name(call: dict[str, Any]) -> str:
    """The tool name in a call payload, whether or not it resolves."""
    fn = call.get("function") or {}
    name = fn.get("name") if isinstance(fn, dict) else None
    return name if isinstance(name, str) else ""


def tool_call_args(call: dict[str, Any]) -> dict[str, Any]:
    """Parse the args dict out of an OpenAI tool_call payload.
    Best-effort — the loop itself tolerates malformed args."""
    fn = call.get("function") or {}
    raw = fn.get("arguments") if isinstance(fn, dict) else None
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            return {}
    return {}


# --------------------------------------------------------------- tool execution


async def execute_tool_call(
    call: dict[str, Any],
    *,
    registry: ToolRegistry,
    approval: Any,
    tool_ctx: ToolContext,
    iteration: int = 0,
) -> tuple[str, ToolResult, ApprovalDecision, Tool | None]:
    """Resolve one tool call. Any failure surface — unknown tool,
    bad args, approval reject — is expressed as a ToolResult with
    is_error=True so the loop can continue.

    Phase 4.8: emits ``tool_call_planned`` and
    ``tool_call_executed`` turn events via the helpers when
    ``tool_ctx.turns`` is set. No-op when it isn't, so the
    existing test contracts that don't wire a TurnLog still
    pass.
    """
    from .turn_events import record_tool_call_executed, record_tool_call_planned

    call_id = str(call.get("id") or "")
    function = call.get("function") or {}
    name = function.get("name") if isinstance(function, dict) else None
    raw_args = function.get("arguments") if isinstance(function, dict) else None

    if not isinstance(name, str) or not name:
        return (
            call_id,
            ToolResult.error("tool_call missing function.name"),
            ApprovalDecision.rejected(detail="malformed tool_call"),
            None,
        )

    if isinstance(raw_args, dict):
        args = raw_args
    elif isinstance(raw_args, str) and raw_args.strip():
        try:
            args = json.loads(raw_args)
        except json.JSONDecodeError as e:
            return (
                call_id,
                ToolResult.error(f"tool {name!r} arguments are not valid JSON: {e}"),
                ApprovalDecision.rejected(detail="bad args"),
                None,
            )
        if not isinstance(args, dict):
            return (
                call_id,
                ToolResult.error(f"tool {name!r} arguments must be a JSON object"),
                ApprovalDecision.rejected(detail="bad args"),
                None,
            )
    else:
        args = {}

    # Phase 4.8: emit tool_call_planned before dispatch so the
    # renderer shows the in-flight "🔵 Reading X…" bubble while
    # the tool actually runs.
    turns = getattr(tool_ctx, "turns", None)
    turn_id = getattr(tool_ctx, "turn_id", None)
    record_tool_call_planned(
        turns,
        turn_id,
        tool_ctx.session_key,
        tool_name=name,
        args=args,
        call_id=call_id,
        iteration=iteration,
    )

    try:
        tool = registry.lookup(name)
    except UnknownTool:
        # A withheld tool is a different failure from an invented one.
        # ``absence_reason`` is non-None only when the registry is a
        # restricted view that deliberately excludes this name (today:
        # a cron firing's least-privilege surface). Saying
        # "hallucinated" there would be a lie, and would hide the fact
        # that an operator can fix it with a grant.
        reason = None
        absence_reason = getattr(registry, "absence_reason", None)
        if callable(absence_reason):
            reason = absence_reason(name)
        if reason:
            result = ToolResult.error(
                f"tool {name!r} exists but is not available in this "
                f"session: {reason}. Do not retry it — say what you "
                f"could not do and why."
            )
        else:
            result = ToolResult.error(
                f"tool {name!r} is not registered; this is likely a "
                f"hallucinated call. Try again using only the tools "
                f"listed in the capabilities block."
            )
        record_tool_call_executed(
            turns,
            turn_id,
            tool_ctx.session_key,
            tool_name=name,
            call_id=call_id,
            ok=False,
            duration_ms=0,
            result_summary=result.payload,
        )
        return (
            call_id,
            result,
            ApprovalDecision.rejected(detail="unknown tool"),
            None,
        )

    started = time.perf_counter()
    decision = await approval.check(tool, args, tool_ctx)
    if not decision.execute:
        result = ToolResult.error(decision.detail or f"tool {name!r} not executed")
        record_tool_call_executed(
            turns,
            turn_id,
            tool_ctx.session_key,
            tool_name=name,
            call_id=call_id,
            ok=False,
            duration_ms=int((time.perf_counter() - started) * 1000),
            result_summary=result.payload,
        )
        return (
            call_id,
            result,
            decision,
            tool,
        )

    try:
        result = await tool.callable(args, tool_ctx)
    except Exception as exc:
        _log.warning(
            "tool.execute_failed",
            extra={"tool": name, "error": str(exc)},
        )
        result = ToolResult.error(f"tool {name!r} raised {type(exc).__name__}: {exc}")
    record_tool_call_executed(
        turns,
        turn_id,
        tool_ctx.session_key,
        tool_name=name,
        call_id=call_id,
        ok=not result.is_error,
        duration_ms=int((time.perf_counter() - started) * 1000),
        result_summary=result.payload if not result.is_error else result.payload[:300],
    )
    return call_id, result, decision, tool


# --------------------------------------------------------------- capability gaps


def record_gap(
    gap_log: Any,
    assistant_text: str,
    session_key: str,
    *,
    tool_registry: Any = None,
) -> None:
    """Append a capability-gap entry if the assistant's final
    reply contains the standard gap phrasing. Swallowed errors
    keep gap logging from ever breaking a successful turn.

    When ``tool_registry`` is provided and the parsed gap's
    ``suggestion`` matches a tool that's already registered,
    skip the append and log ``capabilities.gap_false_positive``
    instead. This catches the 2026-05-10 failure mode where a
    different bug (argument-name errors) made the model fall
    back to the gap-reporter phrasing for tools it actually
    had, polluting the log with entries like "I'd need a tool
    to read a file. Consider adding read_file." for a
    read_file that was registered the entire time.

    The filter is suggestion-only. A short-form gap
    ("I'd need a tool to X." with no "Consider adding")
    logs as before — we can't tell which tool it means.
    That's intentional: false-negative (missing some noise
    entries) beats false-positive (suppressing real gap
    reports that just happened not to include a suggestion)."""
    if not assistant_text or gap_log is None:
        return
    try:
        gap = parse_gap(assistant_text, session_key=session_key)
    except Exception as exc:
        _log.debug("capabilities.parse_gap_failed", extra={"error": str(exc)})
        return
    if gap is None:
        return
    if tool_registry is not None and gap.suggestion:
        # Suggestion text is often prose ("Consider adding
        # ``read_file``" or "consider a read_file tool"). Strip
        # punctuation/backticks and check each word against
        # the registry — if any word matches a registered tool
        # name, this is a false positive.
        suggestion_tokens = {
            token.strip("`'\".,;:!?()[]{}").lower() for token in gap.suggestion.split()
        }
        try:
            registered_names = {n.lower() for n in tool_registry.list_names()}
        except Exception as exc:
            _log.debug(
                "capabilities.registry_check_failed",
                extra={"error": str(exc)},
            )
            registered_names = set()
        collision = suggestion_tokens & registered_names
        if collision:
            _log.info(
                "capabilities.gap_false_positive",
                extra={
                    "session_key": session_key,
                    "action": gap.action,
                    "suggestion": gap.suggestion,
                    "matched_tool": sorted(collision)[0],
                    "hint": (
                        "model used gap-reporter phrasing for a "
                        "tool that is already registered; not "
                        "appending to capability_gaps.log"
                    ),
                },
            )
            return
    try:
        gap_log.append(gap)
    except Exception as exc:
        _log.warning("capabilities.gap_append_failed", extra={"error": str(exc)})


# --------------------------------------------------------------- narrated tool calls


# --------------------------------------------------------------- the loop


async def run_agent_loop(
    *,
    alias: str,
    messages: list[dict[str, Any]],
    request_body_extras: dict[str, Any] | None = None,
    alias_router: AliasRouter,
    tool_registry: ToolRegistry,
    approval: Any,
    tool_ctx: ToolContext,
    session_key: str,
    max_iterations: int = _MAX_TOOL_CALL_ITERATIONS,
    artifact_store: ArtifactStore | None = None,
    loop_brake: bool = True,
    max_repeated_calls: int = _MAX_REPEATED_CALLS,
    max_calls_per_tool: int = _MAX_CALLS_PER_TOOL,
    record_requests: bool = False,
) -> AgentLoopResult:
    """Run the tool-use loop to a natural stop.

    Parameters:

    * ``alias`` — FITT alias to dispatch against (``fitt-smart``
      etc). Resolved per iteration via ``alias_router``.
    * ``messages`` — OpenAI-shape message list. Copied once; the
      loop appends assistant + tool-result messages as it goes
      and returns the final list via ``result.messages``.
    * ``request_body_extras`` — passed through to the dispatch
      body untouched. The chat endpoint uses it to forward
      things like ``temperature``, ``tools`` (with FITT's
      appended), and ``tool_choice``.
    * ``alias_router`` / ``tool_registry`` / ``approval`` /
      ``tool_ctx`` — the loop's collaborators, all caller-owned
      so tests (and cron firings) can supply test doubles.
    * ``session_key`` — used for audit + gap entries and logged
      on the per-tool info line.
    * ``artifact_store`` — optional. When supplied, tool payloads
      over the store's threshold are written to disk and the
      model sees a preview + path pointer instead. The audit
      log still receives the full error payload for forensics.
      ``None`` disables hoisting, which is appropriate for
      tests that want byte-exact tool-result assertions.

    Does NOT touch memory. Callers that want persistence (the
    chat endpoint, the cron runner) should call
    ``memory.append_turn(session_key, user_message, result.assistant_text)``
    themselves after inspecting ``result.status``. Why? The
    "what counts as the user message" is context-specific — chat
    has it from the request, cron uses the cron's stored prompt,
    a future subagent would pass its parent's instruction.

    Capability-gap logging is driven by ``tool_ctx.events``'
    sibling hook on the context: ``tool_ctx``-attached objects
    are read lazily by :func:`record_gap`, which the caller
    runs after this returns. Same separation-of-concerns reason
    as memory.
    """
    working_body = dict(request_body_extras or {})
    working_messages = list(messages)
    model_used = None
    fallback_used = False
    in_tok_total = 0
    out_tok_total = 0
    response_obj: Any = None
    # Phase 5 — accumulator for tool calls this turn ran. Passed
    # to memory.append_turn so structured call records persist
    # alongside the user + assistant message pair. One entry per
    # executed call; order matches the model's tool_calls list.
    tool_calls_for_memory: list[PersistedToolCall] = []

    iterations = 0
    turns = getattr(tool_ctx, "turns", None)
    turn_id = getattr(tool_ctx, "turn_id", None)
    # Loop brake state: signatures of calls that already succeeded this
    # turn (-> their result), and how many corrections we've issued.
    succeeded_calls: dict[str, str] = {}
    # Successful calls per tool NAME, for the near-duplicate ceiling.
    succeeded_per_tool: dict[str, int] = {}
    # (note, probe) pairs from ToolResult.user_note — see _append_user_notes.
    user_notes: list[tuple[str, str]] = []
    repeated_calls = 0

    for iteration in range(max_iterations):
        iterations = iteration + 1
        working_body["messages"] = working_messages
        # Phase 4.8: emit llm_call_started before dispatch so the
        # renderer knows "thinking" is in flight.
        from .turn_events import (
            record_llm_call_completed,
            record_llm_call_started,
            record_llm_request,
        )

        record_llm_call_started(
            turns,
            turn_id,
            session_key,
            alias=alias,
            iteration=iteration,
        )
        if record_requests:
            record_llm_request(
                turns,
                turn_id,
                session_key,
                iteration=iteration,
                messages=working_messages,
            )
        dispatch_started = time.perf_counter()
        try:
            dispatch = await alias_router.dispatch(alias, working_body)
        except (UnknownAlias, NoBackendAvailable):
            raise
        except Exception as exc:
            return AgentLoopResult(
                status="upstream_error",
                response_obj=response_obj,
                model_used=model_used,
                fallback_used=fallback_used,
                in_tokens=in_tok_total,
                out_tokens=out_tok_total,
                iterations=iterations,
                error=exc,
                messages=working_messages,
            )

        response_obj = dispatch.response
        model_used = dispatch.model_used
        fallback_used = fallback_used or dispatch.fallback_used
        in_tok, out_tok = extract_usage(response_obj)
        in_tok_total += in_tok
        out_tok_total += out_tok

        tool_calls = extract_tool_calls(response_obj)
        # Phase 4.8: emit llm_call_completed with the dispatch
        # outcome.
        _finish_reason: str | None = None
        _dumped = response_to_dict(response_obj)
        if _dumped:
            _choices = _dumped.get("choices")
            if isinstance(_choices, list) and _choices:
                _choice0 = _choices[0]
                if isinstance(_choice0, dict):
                    _fr = _choice0.get("finish_reason")
                    if isinstance(_fr, str):
                        _finish_reason = _fr
        record_llm_call_completed(
            turns,
            turn_id,
            session_key,
            model=model_used.id if model_used else "(unknown)",
            latency_ms=int((time.perf_counter() - dispatch_started) * 1000),
            in_tokens=in_tok,
            out_tokens=out_tok,
            finish_reason=_finish_reason,
            tool_calls_count=len(tool_calls),
            cost_usd=None,
        )

        if not tool_calls:
            break  # natural stop — model produced a final reply

        assistant_msg = assistant_message_from_response(response_obj)
        if assistant_msg is not None:
            working_messages.append(assistant_msg)

        for call in tool_calls:
            # --- loop brake: don't re-run a call that already worked ---
            signature = call_signature(call) if loop_brake else ""
            if loop_brake and signature in succeeded_calls:
                repeated_calls += 1
                fn = call.get("function")
                dup_name = str(fn.get("name", "?")) if isinstance(fn, dict) else "?"
                _log.info(
                    "tool.repeat_suppressed",
                    extra={
                        "tool": dup_name,
                        "session_id": session_key,
                        "iteration": iteration,
                        "repeats": repeated_calls,
                    },
                )
                working_messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": str(call.get("id") or f"repeat-{repeated_calls}"),
                        "content": _REPEAT_NOTICE.format(
                            tool=dup_name,
                            result=succeeded_calls[signature][:300],
                        ),
                    }
                )
                continue

            # --- loop brake: per-tool ceiling on near-duplicates ---
            fn_obj = call.get("function")
            call_name = str(fn_obj.get("name", "")) if isinstance(fn_obj, dict) else ""
            if loop_brake and succeeded_per_tool.get(call_name, 0) >= max_calls_per_tool:
                repeated_calls += 1
                _log.info(
                    "tool.ceiling_suppressed",
                    extra={
                        "tool": call_name,
                        "session_id": session_key,
                        "iteration": iteration,
                        "successes": succeeded_per_tool.get(call_name, 0),
                    },
                )
                working_messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": str(call.get("id") or f"ceiling-{repeated_calls}"),
                        "content": _TOOL_CEILING_NOTICE.format(
                            tool=call_name or "that tool",
                            count=succeeded_per_tool.get(call_name, 0),
                        ),
                    }
                )
                continue

            tool_started = time.perf_counter()
            call_id, result, decision, tool = await execute_tool_call(
                call,
                registry=tool_registry,
                approval=approval,
                tool_ctx=tool_ctx,
                iteration=iteration,
            )
            duration_ms = int((time.perf_counter() - tool_started) * 1000)
            _log.info(
                "tool.invoked",
                extra={
                    "tool": tool.name if tool else "(unknown)",
                    "decision": decision.reason,
                    "ok": not result.is_error,
                    "session_id": session_key,
                    "iteration": iteration,
                },
            )
            audit_log = tool_ctx.audit
            if audit_log is not None:
                try:
                    audit_log.append(
                        new_audit_entry(
                            session_key=session_key,
                            client=tool_ctx.client,
                            # Record the NAME that was attempted even when
                            # no tool was resolved. "a scheduled job tried
                            # to run project_shell and was refused" is the
                            # audit line you want; "(unknown)" throws away
                            # the only interesting part.
                            tool=tool.name if tool else (_attempted_name(call) or "(unknown)"),
                            args=tool_call_args(call),
                            decision=decision.reason,
                            ok=not result.is_error,
                            duration_ms=duration_ms,
                            error=result.payload if result.is_error else "",
                            extra={"iteration": iteration},
                        )
                    )
                except Exception as e:
                    _log.warning("audit.append_failed", extra={"error": str(e)})
            working_messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call_id,
                    "content": _hoist_if_configured(
                        payload=result.payload,
                        artifact_store=artifact_store,
                        session_key=session_key,
                        tool_name=tool.name if tool else "(unknown)",
                    ),
                }
            )
            # Phase 5 — record the call for persistence.
            tool_calls_for_memory.append(
                _persisted_tool_call_from_result(
                    call=call,
                    tool=tool,
                    result=result,
                )
            )
            # Remember successful calls so a repeat is suppressed rather
            # than duplicating its effect. Errors are NOT recorded: a
            # retry after a failure is legitimate progress.
            if loop_brake and not result.is_error:
                succeeded_calls[signature] = result.payload
                name_for_count = tool.name if tool else call_name
                if name_for_count:
                    succeeded_per_tool[name_for_count] = (
                        succeeded_per_tool.get(name_for_count, 0) + 1
                    )

            # Facts the user must see whatever the model chooses to say.
            # Collected here rather than emitted immediately so they land
            # once, at the end, after the final reply is known (and so a
            # note whose content the model DID relay can be dropped).
            if result.user_note and not result.is_error:
                user_notes.append((result.user_note, result.user_note_probe))

        # The model ignored our corrections and keeps repeating. Stop
        # rather than burn the remaining iterations.
        if loop_brake and repeated_calls >= max_repeated_calls:
            return AgentLoopResult(
                status="tool_loop_repeated",
                assistant_text=_append_user_notes(extract_assistant_text(response_obj), user_notes),
                response_obj=response_obj,
                model_used=model_used,
                fallback_used=fallback_used,
                in_tokens=in_tok_total,
                out_tokens=out_tok_total,
                iterations=iterations,
                messages=working_messages,
                tool_calls_for_memory=tool_calls_for_memory,
            )
    else:
        return AgentLoopResult(
            status="tool_loop_exhausted",
            response_obj=response_obj,
            model_used=model_used,
            fallback_used=fallback_used,
            in_tokens=in_tok_total,
            out_tokens=out_tok_total,
            iterations=iterations,
            messages=working_messages,
            tool_calls_for_memory=tool_calls_for_memory,
        )

    return AgentLoopResult(
        status="ok",
        assistant_text=_append_user_notes(extract_assistant_text(response_obj), user_notes),
        response_obj=response_obj,
        model_used=model_used,
        fallback_used=fallback_used,
        in_tokens=in_tok_total,
        out_tokens=out_tok_total,
        iterations=iterations,
        messages=working_messages,
        tool_calls_for_memory=tool_calls_for_memory,
    )


def _append_user_notes(text: str, notes: list[tuple[str, str]]) -> str:
    """Append any ``ToolResult.user_note`` the reply didn't already convey.

    The point is to stop a fact the user needs from depending on the model
    repeating it. Cron schedule confirmation was advisory — the tool result
    stated the resolved local fire time and asked the model to relay it —
    and a judged run caught it being dropped in about one sample in three,
    leaving "in 10 minutes" as the only thing the user saw. A confirmation
    that arrives two times in three is not a confirmation.

    A note is skipped when its ``probe`` already appears in the reply, so a
    model that did its job isn't followed by a redundant restatement. Empty
    probe means always append.

    Duplicates are collapsed: two calls to the same tool in one turn
    shouldn't produce the same sentence twice."""
    if not notes:
        return text
    seen: set[str] = set()
    additions: list[str] = []
    for note, probe in notes:
        if note in seen:
            continue
        seen.add(note)
        if probe and probe in text:
            continue
        additions.append(note)
    if not additions:
        return text
    joined = " ".join(additions)
    return f"{text}\n\n{joined}" if text.strip() else joined


def _persisted_tool_call_from_result(
    *,
    call: dict[str, Any],
    tool: Tool | None,
    result: ToolResult,
) -> PersistedToolCall:
    """Build a :class:`PersistedToolCall` from a live tool
    invocation's inputs + result.

    * ``tool_name``: from the tool's registry entry (or the
      raw call's name if the tool wasn't found in the registry).
    * ``args``: the structured arguments dict as the model
      emitted them. The 2026-05-11 correction replaces the
      earlier ``args_summary`` string: the summary was lossy
      and couldn't round-trip, producing the
      ``_persisted_args`` placeholder that poisoned
      subsequent turns (see docs/observed-issues.md).
    * ``result_status`` / ``result_summary``: derived from the
      tool's :class:`ToolResult`. Success = ``ok``; error =
      ``error`` plus the first ~300 chars of the payload; the
      shell tools' exit-code convention is detected and
      surfaced as ``exit=N`` (``project_shell`` writes
      ``exit=N\\n\\n...`` in its payload — parse that shape
      out so the persisted record is cleaner).
    """
    tool_name = tool.name if tool is not None else call.get("function", {}).get("name", "(unknown)")
    args = _extract_args_dict(call)
    status, summary = _status_and_summary_from_result(result)
    return PersistedToolCall(
        tool_name=tool_name,
        args=args,
        result_status=status,
        result_summary=summary,
    )


def _extract_args_dict(call: dict[str, Any]) -> dict[str, Any]:
    """Parse the model's emitted arguments from a tool-call
    dict into a structured Python dict.

    OpenAI's contract: ``function.arguments`` is a JSON
    string. We decode it so the persisted record carries the
    real structure. On malformed input (model emitted
    non-JSON, or the arguments field is the wrong type) we
    persist an empty dict and move on — the rest of the turn
    still completes, and the audit log has the raw input if
    forensics are needed."""
    raw = call.get("function", {}).get("arguments", "{}")
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
    except (json.JSONDecodeError, TypeError):
        return {}
    if not isinstance(parsed, dict):
        return {}
    return parsed


def _status_and_summary_from_result(result: ToolResult) -> tuple[str, str]:
    """Extract a short ``(status, summary)`` from a tool
    result.

    Success → ``("ok", "")``. Error → ``(status, summary)``
    where status parses out the common shell convention
    (``exit=N\\n\\n...`` from ``project_shell``) when
    present, otherwise falls back to ``"error"``. Summary
    caps at 300 chars so tomorrow's context stays compact
    even for verbose failures."""
    if not result.is_error:
        return "ok", ""
    payload = result.payload or "error"
    # Shell-ish payloads start with "exit=N\n\n..." — lift the
    # status out so the persisted record carries both the
    # exit code and a short tail of stderr, not just "error".
    status = "error"
    summary = payload
    if payload.startswith("exit="):
        first_newline = payload.find("\n")
        if first_newline != -1:
            status = payload[:first_newline].strip()
            summary = payload[first_newline:].strip()
        else:
            status = payload.strip()
            summary = ""
    if len(summary) > 300:
        summary = summary[:297] + "..."
    return status, summary


def _hoist_if_configured(
    *,
    payload: str,
    artifact_store: ArtifactStore | None,
    session_key: str,
    tool_name: str,
) -> str:
    """Delegate to :meth:`ArtifactStore.maybe_hoist` when a store
    is configured, else pass the payload through unchanged.

    Pulled into its own function so the call site in the tool
    loop stays readable and so tests for the hoisting behaviour
    can target this helper directly without spinning up the full
    loop. The audit log still gets the original (unhoisted)
    payload — that happens before this call and is the forensic
    record we don't compress."""
    if artifact_store is None:
        return payload
    hoist = artifact_store.maybe_hoist(payload, session_key=session_key, tool_name=tool_name)
    return hoist.content
