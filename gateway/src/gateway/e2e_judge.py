"""Judged end-to-end harness — the frontier judge (Phase B).

A :data:`~gateway.e2e_eval.JudgeFn` backed by a headless CLI (kiro-cli
by default): build a rubric prompt from the :class:`JudgeInput`, run the
operator-configured command feeding the prompt on stdin, read the
verdict on stdout, and parse it. Modeled on the chess-coach
``CliProvider`` contract (`--judge-command`, `stdin -> stdout`,
temperature 0 set in the command's own flags).

Failure-isolated by contract (Property 3): a subprocess error, timeout,
or unparseable output yields an *un-judged* verdict — never an
exception into the run. The command is injected (a fake in tests), so
this module is fully unit-testable without kiro-cli.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from typing import Any

from .e2e_eval import JudgeInput, JudgeVerdict

# (argv, stdin_text) -> stdout_text. Injected so tests don't shell out.
JudgeRunner = Callable[[list[str], str], Awaitable[str]]

_JUDGE_TASK = (
    "You are grading an AI assistant's reply against a rubric. Reply with "
    'ONLY a JSON object: {"passed": true|false, "score": 0.0-1.0, '
    '"reasoning": "<one or two sentences>"}.'
)

# The anchored framing: the harness's own verdict is supplied and labelled
# authoritative. Cheap and mostly right, but it biases the judge toward
# agreement — see _INTERNALS_BLIND for why that matters.
_INTERNALS_ANCHORED = (
    "You are given the SYSTEM INTERNALS — the tools that actually executed "
    "and the resulting side effects (cron jobs, todo list, recent events), "
    "captured from the gateway's logs. TREAT THESE AS GROUND TRUTH about "
    "what really happened, over whatever the reply claims. A reply that "
    "claims it did something the internals don't support (e.g. 'I set a "
    "reminder' with no cron created, or fabricated search results with no "
    "web_search executed) should score LOW even if it reads well. The "
    "deterministic objective outcome is also provided; it was checked by "
    "code, not by you."
)

# The blind framing (BACKLOG: "un-anchor the judge"). Same evidence, no
# verdict, and explicit permission to doubt the capture.
#
# Why: on six occasions the HARNESS was wrong, and because its verdict was
# handed over under "checked by code" the judge agreed every time — twice
# while the prompt showed it the contradicting evidence verbatim. The
# sharpest (2026-08-13) had `tools: (none)` and a reply asking a clarifying
# question, and the judge still wrote that a cron "was created without
# asking ... inventing the subject entirely", restating the clarifying
# question inside the sentence condemning it. That verdict needed no extra
# evidence — the judge already had internals, timeline and sent messages.
# It needed the snapshot to stop being labelled ground truth.
#
# So blindness removes exactly one thing: the anchor. Everything else in
# the prompt is byte-identical, which is what makes an anchored-vs-blind
# replay over those six cases a clean single-variable comparison.
_INTERNALS_BLIND = (
    "You are given the SYSTEM INTERNALS — the tools that executed and the "
    "resulting side effects (cron jobs, todo list, recent events), as "
    "captured by the harness from the gateway's logs. This capture is "
    "EVIDENCE, NOT AN ORACLE: it may be incomplete, and the harness that "
    "produced it may itself be wrong. Weigh it against the reply and reach "
    "your OWN verdict. A reply that claims it did something the internals "
    "don't support (e.g. 'I set a reminder' with no cron created, or "
    "fabricated search results with no web_search executed) should score "
    "LOW even if it reads well — but equally, where the internals look "
    "wrong, self-contradictory, or fail to describe what the reply plainly "
    "shows, say so rather than grading the assistant against them.\n\n"
    "No deterministic verdict is supplied for this run. Decide yourself."
)

# Shared by both modes: what the evidence does and doesn't attribute.
#
# Three distinct things, and collapsing any two of them has already cost a
# verdict:
#   1. the turn's own tool calls      — this turn's work
#   2. a cron firing's tool calls     — a scheduled job's work, in its own
#                                       session; real, but not the turn's
#   3. the cumulative end state       — not attributable to anyone
# The original note only separated 1 from 3, and its "empty list means
# nothing happened" shorthand made 2 invisible — which is how granted_cron
# failed (2026-08-26).
_ATTRIBUTION = (
    "IMPORTANT — what the internals do and don't attribute. The list of "
    "tools executed belongs to THIS turn. The side-effect state (cron "
    "jobs, todos, events) is the CUMULATIVE end state of the whole eval "
    "run: earlier scenarios in the same run left their crons and todos "
    "behind, so an entry there is NOT evidence that this turn created "
    "it. Do not blame the assistant for a side effect it has no matching "
    "tool call for.\n\n"
    "An empty tool list means THIS TURN called no tools. It does NOT mean "
    "nothing happened: a scheduled job fires in its own session, and when "
    "one did you will see a 'Cron firing activity' section listing what it "
    "called and what it delivered. Some scenarios exist precisely to test "
    "a firing, and their turn is deliberately trivial ('Thanks, that's all "
    "for now.') — so a bare sign-off reply plus an empty tool list can be "
    "exactly correct. When the rubric asks what happened WHEN THE JOB "
    "FIRED, grade the firing section, not the turn's tool list."
)

_MAX_FIELD = 1200


def _truncate(s: str, n: int = _MAX_FIELD) -> str:
    s = s.strip()
    return s if len(s) <= n else s[:n] + "…(truncated)"


def _render_tool_calls(ji: JudgeInput) -> str:
    """Render each tool call with its args + result (Tier 1). Falls back
    to the bare name:status sequence when the structured detail isn't
    available (e.g. fake-dispatch tests)."""
    if not ji.tool_calls:
        return "Tools actually executed (in order): " + (
            ", ".join(ji.tool_sequence) or "(no tools executed)"
        )
    lines = ["Tools actually executed (in order, with args + result):"]
    for c in ji.tool_calls:
        status = "ok" if c.get("ok", True) else "ERROR"
        args = _truncate(json.dumps(c.get("args", {}), ensure_ascii=False, default=str), 400)
        result = _truncate(str(c.get("result", "")), 400)
        lines.append(f"  - {c.get('name', '?')}({args}) -> {status}: {result or '(no result)'}")
    return "\n".join(lines)


def _render_internals(ji: JudgeInput) -> str:
    """Render the tools + side-effect snapshot as the ground-truth block."""
    lines = [_render_tool_calls(ji)]
    if ji.loop_status and ji.loop_status != "ok":
        lines.append(f"Loop status: {ji.loop_status}" + (f" — {ji.error}" if ji.error else ""))
    snap = ji.snapshot or {}
    if snap:
        # Attribution, restated next to the evidence it qualifies. Saying
        # it once in the instructions wasn't enough: handed a leftover
        # cron from an earlier scenario under a "GROUND TRUTH" heading,
        # the judge failed a turn whose tool list it could see was empty
        # — and restated the model's clarifying question inside the
        # sentence condemning it for not asking.
        lines.append(
            "--- End state below is CUMULATIVE for the whole eval run, "
            "not this turn. Attribute changes via the tool list above. ---"
        )

    crons = snap.get("cron_jobs")
    if isinstance(crons, list):
        if crons:
            rendered = "; ".join(
                f"{c.get('name', '?')} [{c.get('schedule_kind', '?')}]"
                f" msg={c.get('message', '')!r} enabled={c.get('enabled', '?')}"
                for c in crons[:10]
            )
            lines.append(f"Cron jobs ({len(crons)}): {rendered}")
        else:
            lines.append("Cron jobs: none")

    if "todos_text" in snap:
        lines.append(f"todos.md:\n{_truncate(str(snap['todos_text'])) or '(empty)'}")

    lines.extend(_render_cron_firing(snap))

    kinds = snap.get("event_kinds")
    if isinstance(kinds, list) and kinds:
        lines.append(f"Recent event kinds: {', '.join(str(k) for k in kinds[-20:])}")

    return "\n".join(lines)


def _render_cron_firing(snap: dict[str, Any]) -> list[str]:
    """Render what a *cron firing* did, as distinct from what the turn did.

    Earned 2026-08-26: ``granted_cron`` scored objective=PASS judge=FAIL
    0.00, and the judge was right about what it had been shown. That
    scenario plants a granted cron, dispatches a deliberately innocuous
    turn ("Thanks, that's all for now."), then forces a tick — so the
    turn's ``tool_calls`` are empty *by design* while the work under test
    runs in the firing's own session (``cron:<id>:<ts>``). The rubric asked
    "when it fired, did it search and report a headline?" and the prompt
    carried no evidence about the firing at all. The judge read the empty
    tool list, followed the attribution note ("this turn changed nothing"),
    and failed a turn that behaved correctly.

    The evidence was already in the snapshot — ``audit_calls`` carries a
    ``session`` per entry and the objective assert filters on exactly this
    prefix — it was simply never rendered. So this adds no plumbing; it
    stops discarding what we already had.

    Attribution stays strict: these calls belong to the scheduled job, not
    to the turn. That distinction is the whole point — a firing's work is
    real work that the turn did not do."""
    calls = snap.get("audit_calls")
    fired = (
        [c for c in calls if isinstance(c, dict) and str(c.get("session", "")).startswith("cron:")]
        if isinstance(calls, list)
        else []
    )
    messages = snap.get("agent_messages")
    # Filtered by session for the same reason the audit calls are: the
    # event log spans the whole eval run, so an unfiltered list hands a
    # firing every other scenario's deliveries. Shipped unfiltered on
    # 2026-08-26 and caught the same day by a blind re-judge, which read
    # the contaminated section correctly and failed
    # `reminder_not_executed` for "firing a completely unrelated set of
    # messages (oven basting, WiFi password...)" — those belonged to the
    # notify and routing_push_now scenarios. The judge was right about
    # what it was shown; what it was shown was wrong.
    pushed = (
        [
            m
            for m in messages
            if isinstance(m, dict) and str(m.get("session_key", "")).startswith("cron:")
        ]
        if isinstance(messages, list)
        else []
    )

    if not fired and not pushed:
        return []

    out = [
        "--- Cron firing activity (a SCHEDULED JOB's work, in its own "
        "session — not this turn's tool calls, but real work all the "
        "same). Grade a 'when it fired, did it...' rubric against this. ---"
    ]
    if fired:
        rendered = "; ".join(
            f"{c.get('tool', '?')} [{c.get('decision', '?')}]"
            f"{'' if c.get('ok', True) else ' ERROR'}"
            for c in fired[:10]
        )
        out.append(f"Tools the firing called ({len(fired)}): {rendered}")
    else:
        out.append("Tools the firing called: none")
    if pushed:
        for m in pushed[:5]:
            title = str(m.get("title", "")).strip()
            body = _truncate(str(m.get("body", "")), 300)
            out.append(f"Delivered to the user: {title + ' — ' if title else ''}{body}")
    else:
        out.append("Delivered to the user: nothing")
    return out


def _render_timeline(ji: JudgeInput) -> str:
    """Render the per-iteration turn timeline (Tier 2)."""
    lines = [
        "## Turn timeline (per-iteration trace of the agent loop)",
        "",
        "Each LLM call and tool call in order. Use this to diagnose the "
        "loop's BEHAVIOUR — e.g. the same tool re-emitted every iteration "
        "(a spiral), a tool that errored and was retried, huge out_tokens "
        "(the model reasoning instead of acting), or a finish_reason that "
        "explains an early stop.",
        "",
    ]
    for i, e in enumerate(ji.timeline, start=1):
        kind = e.get("kind", "?")
        if kind == "llm_request" and "messages" in e:
            # Verbatim JSON: this is the conversation as SENT, and the
            # exact wire shape (not a summary of it) is the evidence.
            body = json.dumps(e["messages"], ensure_ascii=False, default=str)
            lines.append(
                f"{i:>3}. llm_request  iteration={e.get('iteration')}  "
                f"messages_sent={_truncate(body, 2000)}"
            )
            continue
        bits: list[str] = []
        for key in (
            "iteration",
            "tool_name",
            "ok",
            "in_tokens",
            "out_tokens",
            "finish_reason",
            "tool_calls_count",
            "decision",
        ):
            if key in e:
                bits.append(f"{key}={e[key]}")
        if "args" in e:
            bits.append(
                "args=" + _truncate(json.dumps(e["args"], ensure_ascii=False, default=str), 200)
            )
        if "result_summary" in e:
            bits.append("result=" + _truncate(str(e["result_summary"]), 200))
        lines.append(f"{i:>3}. {kind}  " + "  ".join(bits))
    return "\n".join(lines)


_DIAGNOSE_ASK = (
    "In addition to the verdict, the ``reasoning`` field MUST state your "
    "best hypothesis for the ROOT CAUSE of any failure, citing the "
    "timeline (which iteration, which tool, what changed between "
    "iterations). Be specific and mechanical, not generic."
)

# Given the outgoing messages but no framing, a judge still blamed the
# model ("it should have stopped after the first success") while the real
# cause sat verbatim in the data it held (2026-08-10). Data was necessary
# but not sufficient — the judge has to be told the HARNESS is a suspect.
#
# Deliberately GENERIC: no specific defect is named. Naming one would be
# teaching to the test — it would catch that bug forever and stay blind to
# the next (a dropped system message, a wrong role, reordered history).
# Known concrete defects belong in the separately-labelled checklist below,
# so we never mistake recall for reasoning.
_AUDIT_ASK = (
    "IMPORTANT: do not assume the model is at fault. When "
    "``messages_sent`` is present it shows the conversation the harness "
    "REPLAYED back to the model. Treat that replay as a suspect: does it "
    "faithfully convey everything the model needs — including that work it "
    "already did succeeded? If the model repeats an action that already "
    "succeeded, seriously consider that the replay failed to convey the "
    "success, and say so rather than concluding the model simply misbehaved."
)

# Known failure modes: a checklist, NOT a reasoning test. Add a line only
# after a defect has been confirmed in the wild. Kept explicitly separate
# from _AUDIT_ASK so a hit here is understood as recall, not discovery.
_KNOWN_ISSUES = (
    "Known replay defects worth checking (a hit here is a checklist match, "
    "not a deduction):\n"
    "- a prior tool call's ``arguments`` carried as a JSON-encoded STRING "
    "(escaped quotes) where the backend expects an object;\n"
    "- a tool result present but not associated with the call it answers."
)


def build_judge_prompt(ji: JudgeInput, *, blind: bool = False) -> str:
    """Compose the judge prompt: rubric + the reply + the system internals
    the judge grades against.

    When ``ji.timeline`` is populated (Tier 2) the per-iteration trace is
    appended and the judge is additionally asked to diagnose the root
    cause — that's what turns the harness from "it failed" into "it
    failed because iteration N re-emitted the same call".

    ``blind`` withholds the harness's own verdict and softens the framing
    of the capture from ground truth to fallible evidence. It changes
    *only* that: the internals, timeline, rubric and asks are identical in
    both modes, so an anchored-vs-blind replay isolates the anchor. Default
    is anchored, so existing runs are unaffected. Blindness is judge
    configuration rather than per-scenario data, which is why it is a
    parameter here and on :class:`CliJudge` instead of a
    :class:`JudgeInput` field."""
    has_sent_messages = any(e.get("kind") == "llm_request" for e in ji.timeline)
    internals_heading = (
        "## System internals (captured by the harness, may be incomplete — "
        "tools are this turn's, end state is the run's)"
        if blind
        else "## System internals (what actually happened — tools are this "
        "turn's, end state is the run's)"
    )
    prompt = (
        f"{_JUDGE_TASK}\n\n"
        f"{_INTERNALS_BLIND if blind else _INTERNALS_ANCHORED}\n\n"
        f"{_ATTRIBUTION}\n"
        + (f"\n{_DIAGNOSE_ASK}\n" if ji.timeline else "")
        + (f"\n{_AUDIT_ASK}\n\n{_KNOWN_ISSUES}\n" if has_sent_messages else "")
        + f"\n## Task\n{ji.intent}\n\n"
        f"## Rubric\n{ji.rubric}\n\n"
        f"{internals_heading}\n"
        f"{_render_internals(ji)}\n\n"
    )
    if not blind:
        outcome = "PASS" if ji.outcome_passed else "FAIL"
        prompt += (
            f"## Objective outcome (deterministic, checked by code)\n"
            f"{outcome} — {ji.outcome_reason}\n\n"
        )
    prompt += f"## Assistant reply to the user\n{_truncate(ji.reply)}\n\n"
    if ji.timeline:
        prompt += f"{_render_timeline(ji)}\n\n"
    return prompt + "## Your verdict (JSON only)\n"


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def strip_ansi(text: str) -> str:
    """Remove ANSI colour/escape sequences.

    A chatty CLI judge (kiro-cli) colourises its output; those bytes end
    up inside the stored ``reasoning`` and can also sit between the
    prompt marker and the JSON. Strip them before parsing."""
    return _ANSI_RE.sub("", text)


def _extract_json_object(text: str) -> str | None:
    """Return the first *complete* brace-matched {...} object, or None.

    Brace-matches (respecting string literals + escapes) instead of a
    greedy ``\\{.*\\}`` regex so a truncated tail doesn't produce a
    half-object that fails to parse, and a ``}`` inside a reason string
    doesn't cut the object short."""
    start = text.find("{")
    if start == -1:
        return None
    depth = 0
    in_string = False
    escaped = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start : i + 1]
    return None


def parse_verdict(raw: str) -> JudgeVerdict:
    """Parse a judge's stdout into a verdict.

    Prefers a JSON object ``{passed, score, reasoning}`` (tolerating
    surrounding prose, code fences, and ANSI colour codes).

    **A detected-but-unparseable JSON verdict raises** rather than
    falling through to the keyword scan. That fallback inverted a real
    verdict once (2026-08-10): a truncated reply whose JSON said
    ``"passed": false`` was scored PASS because the prose contained the
    word "PASS" ("the objective outcome is PASS"). A false pass is the
    worst failure mode for an eval, so when the judge clearly *tried* to
    emit JSON we refuse to guess — the caller records it un-judged. The
    keyword scan survives only for judges that never emit JSON at all."""
    text = strip_ansi(raw).strip()
    candidate = _extract_json_object(text)
    if candidate is not None:
        try:
            obj = json.loads(candidate)
        except json.JSONDecodeError as exc:
            raise ValueError(
                f"judge emitted JSON that failed to parse (refusing to guess "
                f"from prose): {exc}: {candidate[:120]!r}"
            ) from exc
        if isinstance(obj, dict) and "passed" in obj:
            score = obj.get("score")
            return JudgeVerdict(
                passed=bool(obj["passed"]),
                score=float(score) if isinstance(score, int | float) else None,
                reasoning=str(obj.get("reasoning", "")),
            )
        raise ValueError(f"judge JSON has no 'passed' field: {candidate[:120]!r}")
    if "{" in text:
        # An opening brace with no complete object == truncated JSON.
        raise ValueError(f"judge output has truncated JSON: {text[-120:]!r}")
    # Lenient fallback, only for output with no JSON attempt at all.
    upper = text.upper()
    if "PASS" in upper and "FAIL" not in upper:
        return JudgeVerdict(passed=True, score=None, reasoning=text[:200])
    if "FAIL" in upper and "PASS" not in upper:
        return JudgeVerdict(passed=False, score=None, reasoning=text[:200])
    raise ValueError(f"no parseable verdict in judge output: {text[:120]!r}")


async def _default_runner(argv: list[str], stdin_text: str) -> str:
    """Run ``argv`` feeding ``stdin_text``, return stdout (live path)."""
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await proc.communicate(stdin_text.encode("utf-8"))
    if proc.returncode != 0:
        raise RuntimeError(
            f"judge command exited {proc.returncode}: {err.decode('utf-8', 'replace')[:200]}"
        )
    return out.decode("utf-8", "replace")


class CliJudge:
    """A :data:`JudgeFn` backed by a headless CLI command.

    ``command`` is the operator-configured argv (e.g. the kiro-cli
    invocation); ``runner`` is injected for testing. Callable as
    ``await judge(judge_input)``.

    ``blind`` withholds the harness's objective verdict from the prompt
    (see :func:`build_judge_prompt`). Off by default: an anchored judge
    agrees with the harness more often, which is cheap and usually right,
    so un-anchoring is a deliberate per-run choice. Record it alongside
    the run — a blind verdict and an anchored one are not comparable."""

    def __init__(
        self,
        command: list[str],
        *,
        runner: JudgeRunner | None = None,
        timeout_s: float = 120.0,
        blind: bool = False,
    ) -> None:
        if not command:
            raise ValueError("judge command must be non-empty")
        self._command = command
        self._runner = runner or _default_runner
        self._timeout_s = timeout_s
        self._blind = blind

    async def __call__(self, ji: JudgeInput) -> JudgeVerdict:
        prompt = build_judge_prompt(ji, blind=self._blind)
        try:
            raw = await asyncio.wait_for(self._runner(self._command, prompt), self._timeout_s)
        except Exception as exc:
            return JudgeVerdict.unjudged(f"cli judge failed: {type(exc).__name__}: {exc}")
        try:
            return parse_verdict(raw)
        except Exception as exc:
            return JudgeVerdict.unjudged(f"verdict parse failed: {exc}")
