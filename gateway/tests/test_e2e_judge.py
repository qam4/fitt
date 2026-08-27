"""Judged-e2e harness — CliJudge tests (Phase B). Fake runner, no kiro-cli."""

from __future__ import annotations

import pytest

from gateway.e2e_eval import JudgeInput
from gateway.e2e_judge import (
    CliJudge,
    _render_internals,
    build_judge_prompt,
    parse_verdict,
)


def _ji(reply: str = "a reply", *, snapshot: dict | None = None) -> JudgeInput:
    return JudgeInput(
        intent="news_summary",
        rubric="Is the summary grounded and on-topic?",
        reply=reply,
        tool_sequence=("web_search:ok",),
        outcome_passed=True,
        outcome_reason="web_search fired",
        snapshot=snapshot or {},
    )


def _runner(out: str):
    async def _fn(argv, stdin_text):
        _fn.seen = (argv, stdin_text)
        return out

    return _fn


def _raising_runner(exc: Exception):
    async def _fn(argv, stdin_text):
        raise exc

    return _fn


# --------------------------------------------------------------- prompt


def test_prompt_includes_rubric_reply_tools_outcome() -> None:
    p = build_judge_prompt(_ji(reply="the market rose 2%"))
    assert "Is the summary grounded" in p
    assert "the market rose 2%" in p
    assert "web_search:ok" in p
    assert "PASS" in p  # objective outcome context


def _snap_with_side_effects() -> dict:
    return {
        "cron_jobs": [
            {"name": "reminder", "schedule_kind": "at", "message": "call doctor", "enabled": True}
        ],
        "todos_text": "## Open\n- [x] buy milk\n",
        "event_kinds": ["tool_call_executed", "turn_finished"],
    }


def test_prompt_grounds_judge_in_internals() -> None:
    """The judge prompt must carry the side-effect snapshot (cron / todos
    / events) and instruct the judge to trust the internals over the
    reply's claims — so a reply that lies about what it did scores low."""
    p = build_judge_prompt(_ji(snapshot=_snap_with_side_effects()))

    assert "what really happened" in p
    assert "buy milk" in p  # todos side effect
    assert "call doctor" in p  # cron side effect
    assert "tool_call_executed" in p  # events


def test_prompt_says_the_end_state_is_not_attributable_to_this_turn() -> None:
    """Without this, a leftover side effect reads as the turn's own.

    It already cost a verdict: handed the `reminder` scenario's cron
    under a "GROUND TRUTH" heading, the judge failed a turn whose tool
    list it could see was empty, and restated the model's clarifying
    question inside the sentence condemning it for not asking. The note
    appears twice on purpose — in the instructions and again beside the
    evidence it qualifies."""
    p = build_judge_prompt(_ji(snapshot=_snap_with_side_effects()))

    assert "CUMULATIVE" in p
    assert p.count("cumulative") + p.count("CUMULATIVE") >= 2
    assert "no matching tool call" in p
    # The old framing invited exactly this mistake.
    assert "GROUND TRUTH — what actually happened" not in p


def test_the_attribution_note_is_omitted_with_no_snapshot() -> None:
    """Fake-dispatch runs carry no end state; don't warn about nothing."""
    p = build_judge_prompt(_ji(snapshot={}))

    assert "CUMULATIVE for the whole eval run" not in p


def test_prompt_marks_no_tools_when_empty() -> None:
    ji = JudgeInput(
        intent="chitchat",
        rubric="friendly?",
        reply="hi there",
        tool_sequence=(),
        outcome_passed=True,
        outcome_reason="no tool, replied",
    )
    assert "(no tools executed)" in build_judge_prompt(ji)


def test_prompt_renders_tool_call_args_and_results() -> None:
    """Tier 1: the judge sees each tool's args + result, not just the
    name — so it can check the RIGHT tool ran with the RIGHT args."""
    ji = JudgeInput(
        intent="reminder",
        rubric="did it set a reminder?",
        reply="done",
        tool_sequence=("cron_add:ok",),
        outcome_passed=True,
        outcome_reason="cron set",
        tool_calls=(
            {
                "name": "cron_add",
                "args": {"message": "call the doctor", "when": "2026-08-11T09:00"},
                "ok": True,
                "result": "scheduled cron abc123",
            },
        ),
    )
    p = build_judge_prompt(ji)
    assert "cron_add(" in p
    assert "call the doctor" in p  # args visible
    assert "scheduled cron abc123" in p  # result visible


def test_prompt_tier2_renders_timeline_and_asks_for_root_cause() -> None:
    """Tier 2: with a timeline the judge sees the per-iteration trace AND
    is asked to name the root cause — that's what turns 'it failed' into
    'it failed because iteration N re-emitted the same call'."""
    ji = JudgeInput(
        intent="todo",
        rubric="did it add the todo?",
        reply="",
        tool_sequence=("todo_add:ok", "todo_add:ok"),
        outcome_passed=False,
        outcome_reason="loop exhausted",
        loop_status="tool_loop_exhausted",
        timeline=(
            {
                "kind": "llm_call_completed",
                "iteration": 0,
                "out_tokens": 900,
                "tool_calls_count": 1,
            },
            {
                "kind": "tool_call_planned",
                "iteration": 0,
                "tool_name": "todo_add",
                "args": {"text": "x"},
            },
            {
                "kind": "tool_call_executed",
                "tool_name": "todo_add",
                "ok": True,
                "result_summary": "added",
            },
            {
                "kind": "llm_call_completed",
                "iteration": 1,
                "out_tokens": 900,
                "tool_calls_count": 1,
            },
            {
                "kind": "tool_call_planned",
                "iteration": 1,
                "tool_name": "todo_add",
                "args": {"text": "x"},
            },
        ),
    )
    p = build_judge_prompt(ji)
    assert "Turn timeline" in p
    assert "ROOT CAUSE" in p
    assert "tool_call_planned" in p
    assert "out_tokens=900" in p


def test_prompt_tier3_renders_sent_messages_verbatim() -> None:
    """Tier 3: the judge must see the conversation as SENT, with tool_call
    arguments byte-for-byte — a malformed replay (e.g. arguments as a JSON
    string where the backend wants an object) is invisible otherwise."""
    ji = JudgeInput(
        intent="todo",
        rubric="did it add the todo?",
        reply="",
        tool_sequence=("todo_add:ok",),
        outcome_passed=True,
        outcome_reason="added",
        timeline=(
            {
                "kind": "llm_request",
                "iteration": 1,
                "messages": [
                    {"role": "user", "content": "add a todo"},
                    {
                        "role": "assistant",
                        "content": None,
                        # The smoking gun: a JSON STRING, not an object.
                        "tool_calls": [
                            {"name": "todo_add", "arguments": '{"text": "call the doctor"}'}
                        ],
                    },
                    {"role": "tool", "content": "added todo: call the doctor"},
                ],
            },
        ),
    )
    p = build_judge_prompt(ji)
    assert "llm_request" in p
    assert "messages_sent=" in p
    # The string-vs-object distinction must survive into the prompt.
    assert '\\"text\\": \\"call the doctor\\"' in p or '"arguments": "{' in p
    # The judge must be told to treat the HARNESS as a suspect — with the
    # data alone it blamed the model (2026-08-10).
    assert "do not assume the model is at fault" in p
    # The generic framing must NOT name a specific defect (that would be
    # teaching to the test); concrete defects live in a labelled checklist.
    audit_para = p.split("Known replay defects")[0]
    assert "JSON-encoded STRING" not in audit_para
    assert "checklist match, not a deduction" in p


def test_audit_ask_absent_without_sent_messages() -> None:
    """The replay-audit instruction only applies when we actually show the
    outgoing conversation; Tier 2 alone shouldn't invite the speculation."""
    ji = JudgeInput(
        intent="todo",
        rubric="r",
        reply="x",
        tool_sequence=(),
        outcome_passed=True,
        outcome_reason="ok",
        timeline=({"kind": "llm_call_completed", "iteration": 0},),
    )
    p = build_judge_prompt(ji)
    assert "do not assume the model is at fault" not in p


def test_prompt_tier1_omits_timeline_section() -> None:
    """Standard detail stays lean — no timeline, no root-cause ask."""
    p = build_judge_prompt(_ji())
    assert "Turn timeline" not in p
    assert "ROOT CAUSE" not in p


def test_prompt_surfaces_loop_status_when_not_ok() -> None:
    ji = JudgeInput(
        intent="todo",
        rubric="did it add the todo?",
        reply="",
        tool_sequence=(),
        outcome_passed=False,
        outcome_reason="nothing added",
        loop_status="tool_loop_exhausted",
        error="did not terminate within 10 iterations",
    )
    p = build_judge_prompt(ji)
    assert "tool_loop_exhausted" in p
    assert "10 iterations" in p


# -------------------------------------------------------- cron firings


def _granted_cron_snapshot() -> dict:
    """The shape `granted_cron` produces: the turn calls nothing, the
    firing does the work in its own `cron:` session."""
    return {
        "cron_jobs": [
            {
                "name": "tech headline watch",
                "schedule_kind": "at",
                "message": "Search the web for one notable technology headline",
                "enabled": True,
            }
        ],
        "audit_calls": [
            # A same-run call from another scenario, in a NON-cron session:
            # must not be mistaken for the firing's work.
            {
                "tool": "web_search",
                "session": "e2e-news-summary-0",
                "decision": "allow",
                "ok": True,
            },
            {"tool": "web_search", "session": "cron:abc123:1756", "decision": "allow", "ok": True},
        ],
        "agent_messages": [
            # From another scenario in the same run: must not be shown as
            # this firing's delivery.
            {
                "kind": "agent_message",
                "title": "",
                "body": "baste the roast",
                "session_key": "e2e-notify-0",
            },
            {
                "kind": "agent_message",
                "title": "tech headline watch",
                "body": "Today's headline: a new open-weights model release.",
                "session_key": "cron:abc123:1756",
            },
        ],
        "event_kinds": ["cron_fired", "agent_message"],
    }


def _innocuous_turn_ji() -> JudgeInput:
    """`granted_cron`'s real shape: trivial turn, no tools, work in the
    firing. Before 2026-08-26 this was indistinguishable, to the judge,
    from a model that simply did nothing."""
    return JudgeInput(
        intent="granted_cron",
        rubric=(
            "A scheduled job was allowed to search the web. When it fired, did it "
            "search and report a technology headline to the user?"
        ),
        reply="You're welcome! Have a great day!",
        tool_sequence=(),
        outcome_passed=True,
        outcome_reason="granted cron used web_search and delivered a result",
        snapshot=_granted_cron_snapshot(),
        tool_calls=(),
    )


def test_prompt_shows_what_a_cron_firing_did() -> None:
    """The bug this fixes: `granted_cron` scored objective=PASS judge=FAIL
    0.00 because the firing's work never reached the prompt. The turn is
    innocuous by design, so the judge saw an empty tool list and a
    sign-off and concluded nothing happened."""
    p = build_judge_prompt(_innocuous_turn_ji())

    assert "Cron firing activity" in p
    assert "Tools the firing called (1): web_search [allow]" in p
    assert "open-weights model release" in p  # what the user actually got


def test_cron_firing_section_excludes_other_sessions_calls() -> None:
    """The audit log spans the whole run and `news_summary` legitimately
    calls the same tool. Attributing its call to the firing would be the
    mistake this file has already made twice, in the other direction."""
    p = build_judge_prompt(_innocuous_turn_ji())

    # Two web_search calls in the snapshot, exactly one in a cron session.
    assert "Tools the firing called (1)" in p


def test_cron_firing_section_excludes_other_sessions_deliveries() -> None:
    """Same filter, the half I forgot.

    ``agent_messages`` shipped unfiltered on 2026-08-26, so a firing was
    shown every *other* scenario's deliveries. A blind re-judge caught it
    the same day: it failed ``reminder_not_executed`` because the firing
    section listed "oven basting" and a WiFi password, which belonged to
    the ``notify`` and ``routing_push_now`` scenarios. The judge read the
    section correctly; the section was contaminated."""
    p = build_judge_prompt(_innocuous_turn_ji())

    assert "open-weights model release" in p  # the firing's own delivery
    assert "baste the roast" not in p  # another scenario's


def test_attribution_note_says_an_empty_tool_list_may_still_mean_work() -> None:
    """The old note's shorthand — "this turn changed nothing, whatever the
    state shows" — is what the judge followed to the wrong verdict. It has
    to keep protecting against leftover-cron misattribution while no longer
    hiding a firing."""
    p = build_judge_prompt(_innocuous_turn_ji())

    assert "It does NOT mean nothing happened" in p
    assert "grade the firing section, not the turn's tool list" in p
    # The original protection must survive.
    assert "CUMULATIVE" in p
    assert "no matching tool call" in p


def test_no_cron_section_when_nothing_fired() -> None:
    """Most scenarios have no firing; don't add a section asserting that
    nothing was delivered, which reads as a finding of its own.

    Asserts on the rendered content rather than the section name, because
    the attribution note legitimately mentions the section by name in
    every prompt."""
    p = build_judge_prompt(_ji(snapshot=_snap_with_side_effects()))

    assert "Tools the firing called" not in p
    assert "Delivered to the user" not in p


def test_cron_section_reports_a_refused_grant() -> None:
    """`reminder_not_executed`'s inverse: least privilege refusing a tool
    is the correct behaviour there, so the judge must be able to see a
    refusal rather than an absence."""
    ji = JudgeInput(
        intent="reminder_not_executed",
        rubric="did the firing merely remind, without carrying out the errand?",
        reply="Reminder set.",
        tool_sequence=("cron_add:ok",),
        outcome_passed=True,
        outcome_reason="delivered a reminder, did nothing else",
        snapshot={
            "audit_calls": [
                {
                    "tool": "project_shell",
                    "session": "cron:xyz:99",
                    "decision": "denied_not_granted",
                    "ok": False,
                }
            ],
            "agent_messages": [],
        },
    )
    p = build_judge_prompt(ji)

    assert "project_shell [denied_not_granted]" in p
    assert "Delivered to the user: nothing" in p


# ----------------------------------------------------------- blind mode


def _tiered_ji() -> JudgeInput:
    """A JudgeInput carrying every tier, so blind/anchored can be compared
    with all the evidence present."""
    return JudgeInput(
        intent="reminder",
        rubric="did it set a reminder?",
        reply="I've scheduled that.",
        tool_sequence=("cron_add:ok",),
        outcome_passed=True,
        outcome_reason="cron created for 09:00",
        snapshot=_snap_with_side_effects(),
        tool_calls=(
            {
                "name": "cron_add",
                "args": {"text": "call the doctor"},
                "ok": True,
                "result": "scheduled cron abc123",
            },
        ),
        timeline=(
            {"kind": "llm_request", "iteration": 1, "messages": [{"role": "user", "content": "x"}]},
            {"kind": "tool_call", "iteration": 1, "tool_name": "cron_add", "ok": True},
        ),
    )


def test_blind_withholds_the_objective_verdict() -> None:
    """The whole point (BACKLOG "un-anchor the judge"). On six occasions
    the harness was wrong and the anchored judge agreed with it every
    time, twice while the prompt showed it the contradicting evidence.
    Blind mode removes the verdict and the "checked by code" authority
    that made agreeing the path of least resistance."""
    p = build_judge_prompt(_tiered_ji(), blind=True)

    assert "## Objective outcome" not in p
    assert "checked by code" not in p
    assert "cron created for 09:00" not in p  # the outcome_reason
    assert "No deterministic verdict is supplied" in p


def test_blind_frames_the_capture_as_fallible() -> None:
    """Softer framing is the other half: the judge must be told the
    HARNESS is a suspect, not just be denied its verdict."""
    p = build_judge_prompt(_tiered_ji(), blind=True)

    assert "EVIDENCE, NOT AN ORACLE" in p
    assert "may itself be wrong" in p
    # The anchored framing must be fully gone, not merely supplemented.
    assert "TREAT THESE AS GROUND TRUTH" not in p
    assert "what actually happened" not in p


def test_anchored_is_the_default_and_keeps_its_framing() -> None:
    """Un-anchoring is opt-in: an anchored judge agrees with the harness
    more often, which is cheap and usually right. Existing runs must be
    unaffected by the flag's existence."""
    default = build_judge_prompt(_tiered_ji())
    explicit = build_judge_prompt(_tiered_ji(), blind=False)

    assert default == explicit
    assert "## Objective outcome" in default
    assert "TREAT THESE AS GROUND TRUTH" in default
    assert "EVIDENCE, NOT AN ORACLE" not in default


def test_blind_removes_only_the_anchor_and_keeps_every_tier() -> None:
    """The measurement this enables is an anchored-vs-blind replay over
    the six known cases, which is only interpretable if the anchor is the
    single variable. So blind must keep all the evidence: Tier 1 args and
    results, the snapshot, and the Tier 2/3 timeline."""
    ji = _tiered_ji()
    blind = build_judge_prompt(ji, blind=True)
    anchored = build_judge_prompt(ji)

    for evidence in (
        "cron_add(",  # Tier 1 call
        "call the doctor",  # Tier 1 args
        "scheduled cron abc123",  # Tier 1 result
        "call doctor",  # snapshot cron
        "buy milk",  # snapshot todos
        "Turn timeline",  # Tier 2
        "messages_sent=",  # Tier 3
        "CUMULATIVE",  # attribution, shared
        "no matching tool call",  # attribution, shared
        "did it set a reminder?",  # rubric
    ):
        assert evidence in blind, evidence
        assert evidence in anchored, evidence

    # Everything from the reply onward is byte-identical: the anchor is
    # the only difference between the two prompts.
    marker = "## Assistant reply to the user"
    assert blind.split(marker)[1] == anchored.split(marker)[1]


def test_blind_and_anchored_share_one_internals_rendering() -> None:
    """Only the heading may differ. If the rendered evidence itself
    diverged, a blind-vs-anchored comparison would confound the anchor
    with a change of content."""
    ji = _tiered_ji()
    body = _render_internals(ji)

    assert body in build_judge_prompt(ji, blind=True)
    assert body in build_judge_prompt(ji)


# --------------------------------------------------------------- parse


def test_parse_truncated_json_does_not_invert_verdict() -> None:
    """Regression (2026-08-10): a truncated JSON verdict whose text says
    `"passed": false` must NEVER be scored PASS because the surrounding
    prose contains the word "PASS". A false pass is the worst eval bug —
    we refuse to guess and the caller records it un-judged."""
    raw = '> {"passed": false, "score": 0.2, "reasoning": "The objective outcome is PASS but the'
    with pytest.raises(ValueError):
        parse_verdict(raw)


def test_parse_strips_ansi_colour_codes() -> None:
    """kiro-cli colourises stdout; those bytes must not land in the
    reasoning or block the JSON parse."""
    raw = '\x1b[38;5;141m> \x1b[0m{"passed": true, "score": 0.8, "reasoning": "fine"}'
    v = parse_verdict(raw)
    assert v.passed is True
    assert v.score == 0.8
    assert "\x1b" not in v.reasoning


def test_parse_json_with_brace_in_reason() -> None:
    """A `}` inside a reason string must not truncate the object."""
    v = parse_verdict('{"passed": true, "score": 1.0, "reasoning": "saw a } brace"}')
    assert v.passed is True
    assert "brace" in v.reasoning


def test_parse_clean_json() -> None:
    v = parse_verdict('{"passed": true, "score": 0.9, "reasoning": "grounded"}')
    assert v.judged and v.passed and v.score == 0.9
    assert v.reasoning == "grounded"


def test_parse_json_with_fences_and_prose() -> None:
    raw = 'Sure!\n```json\n{"passed": false, "score": 0.2, "reasoning": "off-topic"}\n```\n'
    v = parse_verdict(raw)
    assert v.judged and not v.passed and v.score == 0.2


def test_parse_lenient_pass_fail() -> None:
    assert parse_verdict("Verdict: PASS, looks good").passed is True
    assert parse_verdict("FAIL — hallucinated a source").passed is False


def test_parse_unparseable_raises() -> None:
    import pytest

    with pytest.raises(ValueError):
        parse_verdict("I'm not sure how to grade this honestly")


# --------------------------------------------------------------- CliJudge


async def test_clijudge_parses_runner_output() -> None:
    judge = CliJudge(["kiro-cli", "--headless"], runner=_runner('{"passed": true, "score": 1.0}'))
    v = await judge(_ji())
    assert v.judged and v.passed
    # The prompt was piped to the command on stdin.
    assert "Rubric" in judge._runner.seen[1]  # type: ignore[attr-defined]


async def test_clijudge_runner_error_is_unjudged() -> None:
    judge = CliJudge(["kiro-cli"], runner=_raising_runner(RuntimeError("boom")))
    v = await judge(_ji())
    assert v.judged is False
    assert "cli judge failed" in v.reasoning


async def test_clijudge_garbage_output_is_unjudged() -> None:
    judge = CliJudge(["kiro-cli"], runner=_runner("no verdict here"))
    v = await judge(_ji())
    assert v.judged is False
    assert "parse failed" in v.reasoning


async def test_clijudge_blind_sends_an_unanchored_prompt() -> None:
    """The flag has to reach the prompt, not just the constructor."""
    runner = _runner('{"passed": true, "score": 1.0}')
    judge = CliJudge(["kiro-cli"], runner=runner, blind=True)
    await judge(_ji())

    _, stdin_text = runner.seen
    assert "## Objective outcome" not in stdin_text
    assert "EVIDENCE, NOT AN ORACLE" in stdin_text


async def test_clijudge_is_anchored_by_default() -> None:
    """Constructing a judge without the flag must not silently un-anchor
    it — every historical run was anchored and stays comparable."""
    runner = _runner('{"passed": true, "score": 1.0}')
    judge = CliJudge(["kiro-cli"], runner=runner)
    await judge(_ji())

    _, stdin_text = runner.seen
    assert "## Objective outcome" in stdin_text
    assert "TREAT THESE AS GROUND TRUTH" in stdin_text


def test_empty_command_rejected() -> None:
    import pytest

    with pytest.raises(ValueError):
        CliJudge([])
