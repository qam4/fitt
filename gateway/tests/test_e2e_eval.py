"""Judged-e2e harness — pure core tests (Phase A).

Driven entirely by fakes (fake dispatch, fake snapshot, fake judge) —
no live model, no kiro-cli — so they're fast and CI-safe. Cover
Properties 1-6.
"""

from __future__ import annotations

from typing import Any

import pytest

from gateway.e2e_eval import (
    E2ETrajectory,
    JudgeInput,
    JudgeVerdict,
    OutcomeResult,
    RunResult,
    SelfJudgeError,
    SetupContext,
    TaskScenario,
    aggregate,
    ensure_distinct_judge,
    run_scenario,
)


def _dispatch(reply: str, tools: tuple[str, ...] = ()) -> Any:
    async def _fn(turns: list[dict[str, Any]]) -> RunResult:
        _fn.seen = turns  # type: ignore[attr-defined]
        return RunResult(reply=reply, tool_sequence=tools)

    return _fn


def _snapshot(state: dict[str, Any]) -> Any:
    return lambda: dict(state)


def _scenario(
    *,
    name: str = "s",
    turns: list[dict[str, Any]] | None = None,
    assert_fn: Any = None,
    rubric: str = "",
    requires_tools: tuple[str, ...] = (),
    setup: Any = None,
    settle: Any = None,
) -> TaskScenario:
    return TaskScenario(
        name=name,
        turns=turns or [{"role": "user", "content": "hi"}],
        outcome_assert=assert_fn or (lambda t: OutcomeResult(True, "ok")),
        rubric=rubric,
        requires_tools=requires_tools,
        setup=setup,
        settle=settle,
    )


# --------------------------------------------------------------- Property 1


async def test_run_captures_reply_tools_snapshot() -> None:
    scen = _scenario(assert_fn=lambda t: OutcomeResult("k" in t.snapshot, "checked"))
    res = await run_scenario(
        scen,
        dispatch=_dispatch("done", ("cron_add:ok",)),
        snapshot=_snapshot({"k": "v"}),
    )
    assert res.trajectory.run.reply == "done"
    assert res.trajectory.run.tool_sequence == ("cron_add:ok",)
    assert res.trajectory.snapshot == {"k": "v"}
    assert res.outcome.passed


async def test_multi_turn_sent_in_order() -> None:
    turns = [
        {"role": "user", "content": "one"},
        {"role": "user", "content": "two"},
    ]
    disp = _dispatch("ok")
    await run_scenario(_scenario(turns=turns), dispatch=disp, snapshot=_snapshot({}))
    assert [t["content"] for t in disp.seen] == ["one", "two"]  # type: ignore[attr-defined]


# --------------------------------------------------------------- Property 2


def test_trajectory_round_trip() -> None:
    traj = E2ETrajectory(
        scenario="s",
        turns=[{"role": "user", "content": "hi"}],
        run=RunResult(reply="r", tool_sequence=("t:ok",), loop_status="ok"),
        snapshot={"cron": [{"at_ts": 123}]},
    )
    assert E2ETrajectory.from_dict(traj.to_dict()) == traj


# --------------------------------------------------------------- Property 3


async def test_judge_off_yields_unjudged_but_complete() -> None:
    res = await run_scenario(
        _scenario(rubric="judge me"), dispatch=_dispatch("ok"), snapshot=_snapshot({})
    )
    assert res.outcome.passed  # objective still ran
    assert res.verdict.judged is False


async def test_judge_input_is_captured_even_with_no_judge() -> None:
    """The point of persisting it: a cheap judge-free run should still be
    re-judgeable afterwards, so discovering you want a verdict doesn't
    cost a second live run against a non-deterministic model."""
    res = await run_scenario(
        _scenario(rubric="judge me"),
        dispatch=_dispatch("ok", ("cron_add:ok",)),
        snapshot=_snapshot({"k": 1}),
    )

    assert res.verdict.judged is False  # no judge was wired
    assert res.judge_input is not None
    assert res.judge_input.rubric == "judge me"
    assert res.judge_input.reply == "ok"
    assert res.judge_input.tool_sequence == ("cron_add:ok",)
    # The objective verdict travels with it, so a later blind re-judge can
    # still be compared against what the harness concluded.
    assert res.judge_input.outcome_passed is True


async def test_no_rubric_means_no_judge_input() -> None:
    """Nothing to grade, so nothing to keep — an empty bundle would invite
    a rejudge that can only produce a meaningless verdict."""
    res = await run_scenario(_scenario(), dispatch=_dispatch("ok"), snapshot=_snapshot({}))

    assert res.judge_input is None


async def test_unsupported_and_inconclusive_carry_no_judge_input() -> None:
    """Both say something about the deployment or the run, not the model.
    Keeping their evidence would let a rejudge manufacture a model verdict
    the original run deliberately refused to make."""
    unsupported = await run_scenario(
        _scenario(rubric="r", requires_tools=("memory_search",)),
        dispatch=_dispatch("x"),
        snapshot=_snapshot({}),
        available_tools=[],
    )
    undecided = await run_scenario(
        _scenario(
            rubric="r",
            assert_fn=lambda t: OutcomeResult(False, "planted fact missing", inconclusive=True),
        ),
        dispatch=_dispatch("x"),
        snapshot=_snapshot({}),
    )

    assert unsupported.judge_input is None
    assert undecided.judge_input is None


async def test_judge_error_is_isolated() -> None:
    async def _boom(ji: JudgeInput) -> JudgeVerdict:
        raise RuntimeError("judge exploded")

    res = await run_scenario(
        _scenario(rubric="judge me"),
        dispatch=_dispatch("ok"),
        snapshot=_snapshot({}),
        judge=_boom,
    )
    # Not aborted — recorded as un-judged.
    assert res.verdict.judged is False
    assert "judge error" in res.verdict.reasoning
    assert res.outcome.passed


async def test_judge_runs_when_rubric_and_judge_present() -> None:
    async def _judge(ji: JudgeInput) -> JudgeVerdict:
        return JudgeVerdict(passed=True, score=0.9, reasoning="good")

    res = await run_scenario(
        _scenario(rubric="is it good?"),
        dispatch=_dispatch("a fine reply"),
        snapshot=_snapshot({}),
        judge=_judge,
    )
    assert res.verdict.judged is True
    assert res.verdict.passed
    assert res.verdict.score == 0.9


# --------------------------------------------------------------- Property 4


async def test_outcome_assertion_runs_without_judge() -> None:
    seen: dict[str, Any] = {}

    def _assert(traj: E2ETrajectory) -> OutcomeResult:
        seen["snapshot"] = traj.snapshot
        return OutcomeResult(traj.snapshot.get("cron_count", 0) == 1, "one cron expected")

    res = await run_scenario(
        _scenario(assert_fn=_assert),
        dispatch=_dispatch("ok"),
        snapshot=_snapshot({"cron_count": 1}),
    )
    assert res.outcome.passed
    assert seen["snapshot"] == {"cron_count": 1}  # ran with no LLM in the path


async def test_outcome_assertion_exception_becomes_fail() -> None:
    def _bad(traj: E2ETrajectory) -> OutcomeResult:
        raise KeyError("missing")

    res = await run_scenario(
        _scenario(assert_fn=_bad), dispatch=_dispatch("ok"), snapshot=_snapshot({})
    )
    assert res.outcome.passed is False
    assert "raised" in res.outcome.reason


# --------------------------------------------------------------- Property 5


async def test_aggregate_separates_objective_and_judge_rates() -> None:
    async def _judge_pass(ji: JudgeInput) -> JudgeVerdict:
        return JudgeVerdict(True, 1.0, "ok")

    async def _judge_fail(ji: JudgeInput) -> JudgeVerdict:
        return JudgeVerdict(False, 0.0, "bad")

    # obj pass + judge fail
    r1 = await run_scenario(
        _scenario(name="a", rubric="r"),
        dispatch=_dispatch("x"),
        snapshot=_snapshot({}),
        judge=_judge_fail,
    )
    # obj fail + judge pass
    r2 = await run_scenario(
        _scenario(name="b", assert_fn=lambda t: OutcomeResult(False, "nope"), rubric="r"),
        dispatch=_dispatch("y"),
        snapshot=_snapshot({}),
        judge=_judge_pass,
    )
    rep = aggregate([r1, r2])
    assert rep.total == 2
    assert rep.objective_passed == 1  # only r1
    assert rep.judged == 2
    assert rep.judge_passed == 1  # only r2
    assert rep.objective_rate == 0.5
    assert rep.judge_rate == 0.5
    assert "objective=" in rep.render()


def test_aggregate_judge_rate_none_when_unjudged() -> None:
    from gateway.e2e_eval import E2EResult

    traj = E2ETrajectory(scenario="s", turns=[], run=RunResult(reply="r"))
    res = E2EResult(
        scenario="s",
        trajectory=traj,
        outcome=OutcomeResult(True, "ok"),
        verdict=JudgeVerdict.unjudged("off"),
    )
    rep = aggregate([res])
    assert rep.judged == 0
    assert rep.judge_rate is None


# --------------------------------------------------------------- Property 6


def test_ensure_distinct_judge_rejects_self_judging() -> None:
    with pytest.raises(SelfJudgeError):
        ensure_distinct_judge("fitt-ec2-qwen3", "fitt-ec2-qwen3")
    # distinct is fine
    ensure_distinct_judge("fitt-ec2-qwen3", "fitt-smart")


# ------------------------------------------- unsupported scenarios
#
# Regression guard for the memory_recall episode: memory_search is only
# registered when memory.embedding_alias is configured, so on a
# retrieval-off deployment the scenario reported "memory_search did not
# fire" — identical to a model that had the tool and ignored it. Three
# models were graded down for a missing feature, and the judge agreed
# each time. A missing prerequisite must never look like a model result.


async def test_missing_required_tool_is_not_dispatched() -> None:
    dispatched: list[bool] = []

    async def _dispatch_fn(turns: list[dict[str, Any]]) -> RunResult:
        dispatched.append(True)
        return RunResult(reply="should never run")

    res = await run_scenario(
        _scenario(requires_tools=("memory_search",)),
        dispatch=_dispatch_fn,
        snapshot=_snapshot({}),
        available_tools=["todo_add", "cron_add"],
    )

    assert not dispatched, "a scenario with an unmet prerequisite still called the model"
    assert res.unsupported is not None
    assert "memory_search" in res.unsupported


async def test_unsupported_scenario_is_never_judged() -> None:
    judged: list[bool] = []

    async def _judge(ji: JudgeInput) -> JudgeVerdict:
        judged.append(True)
        return JudgeVerdict(True, 1.0, "ok")

    res = await run_scenario(
        _scenario(rubric="grade me", requires_tools=("memory_search",)),
        dispatch=_dispatch("x"),
        snapshot=_snapshot({}),
        judge=_judge,
        available_tools=[],
    )

    assert not judged, "the judge was asked to grade a scenario that never ran"
    assert not res.verdict.judged


async def test_unsupported_scenarios_are_excluded_from_both_rates() -> None:
    async def _judge(ji: JudgeInput) -> JudgeVerdict:
        return JudgeVerdict(True, 1.0, "ok")

    ran = await run_scenario(
        _scenario(name="todo", rubric="r"),
        dispatch=_dispatch("added"),
        snapshot=_snapshot({}),
        judge=_judge,
        available_tools=["todo_add"],
    )
    skipped = await run_scenario(
        _scenario(name="memory_recall", rubric="r", requires_tools=("memory_search",)),
        dispatch=_dispatch("x"),
        snapshot=_snapshot({}),
        judge=_judge,
        available_tools=["todo_add"],
    )

    rep = aggregate([ran, skipped])

    # 1/1, not 1/2: the deployment gap must not dilute the model's score.
    assert rep.total == 1
    assert rep.objective_passed == 1
    assert rep.objective_rate == 1.0
    assert rep.judged == 1
    assert [r.scenario for r in rep.unsupported] == ["memory_recall"]


async def test_report_calls_out_unsupported_scenarios() -> None:
    skipped = await run_scenario(
        _scenario(name="memory_recall", requires_tools=("memory_search",)),
        dispatch=_dispatch("x"),
        snapshot=_snapshot({}),
        available_tools=[],
    )

    rendered = aggregate([skipped]).render()

    assert "SKIPPED" in rendered
    assert "memory_search" in rendered
    # It must not read as a model verdict.
    assert "objective=FAIL" not in rendered


async def test_requirements_unchecked_when_registry_unknown() -> None:
    """Unit tests pass fake dispatches with no registry; don't guess."""
    res = await run_scenario(
        _scenario(requires_tools=("memory_search",)),
        dispatch=_dispatch("ran anyway"),
        snapshot=_snapshot({}),
    )

    assert res.unsupported is None
    assert res.trajectory.run.reply == "ran anyway"


# ------------------------------------------- inconclusive scenarios
#
# Regression guard for the cross-session recall episode: the model stored
# the fact with learn_add, lessons reach every system prompt regardless
# of session, so the recall turn answered correctly without retrieval.
# Scored as a failure, the judge accused a correct model of hallucinating
# a 1-in-10,000 number. A run that didn't exercise the thing under test
# must be reported as such, not graded.


async def test_inconclusive_outcome_is_never_judged() -> None:
    judged: list[bool] = []

    async def _judge(ji: JudgeInput) -> JudgeVerdict:
        judged.append(True)
        return JudgeVerdict(False, 0.0, "hallucinated")

    res = await run_scenario(
        _scenario(
            rubric="grade me",
            assert_fn=lambda t: OutcomeResult(False, "a lesson leaked it", inconclusive=True),
        ),
        dispatch=_dispatch("4821"),
        snapshot=_snapshot({}),
        judge=_judge,
    )

    assert not judged, "the judge graded a run that didn't test what it claims to"
    assert res.inconclusive == "a lesson leaked it"
    assert not res.verdict.judged


async def test_inconclusive_is_excluded_from_the_rates() -> None:
    ok = await run_scenario(
        _scenario(name="todo"), dispatch=_dispatch("added"), snapshot=_snapshot({})
    )
    undecided = await run_scenario(
        _scenario(
            name="memory_recall_cross_session",
            assert_fn=lambda t: OutcomeResult(False, "lesson leaked", inconclusive=True),
        ),
        dispatch=_dispatch("4821"),
        snapshot=_snapshot({}),
    )

    rep = aggregate([ok, undecided])

    assert rep.total == 1  # not 2
    assert rep.objective_rate == 1.0
    assert [r.scenario for r in rep.inconclusive] == ["memory_recall_cross_session"]


async def test_report_marks_inconclusive_distinctly_from_failure() -> None:
    undecided = await run_scenario(
        _scenario(
            name="memory_recall_cross_session",
            assert_fn=lambda t: OutcomeResult(False, "lesson leaked", inconclusive=True),
        ),
        dispatch=_dispatch("4821"),
        snapshot=_snapshot({}),
    )

    rendered = aggregate([undecided]).render()

    assert "INCONCLUSIVE" in rendered
    assert "objective=FAIL" not in rendered


# ------------------------------------------- setup hooks
#
# Some preconditions can't be created by the model without changing what
# the scenario measures: asking a model to remember a fact makes it call
# learn_add, whose global lessons reach every later system prompt, so a
# cross-session recall test never touches the retrieval index.


async def test_setup_runs_before_the_turns() -> None:
    order: list[str] = []

    async def _setup(ctx: SetupContext) -> None:
        order.append("setup")

    async def _dispatch_fn(turns: list[dict[str, Any]]) -> RunResult:
        order.append("dispatch")
        return RunResult(reply="ok")

    res = await run_scenario(
        _scenario(setup=_setup),
        dispatch=_dispatch_fn,
        snapshot=_snapshot({}),
        setup_context=SetupContext(app=object(), session_id="e2e-x-0"),
    )

    assert order == ["setup", "dispatch"]
    assert res.scored


async def test_setup_receives_the_run_session_id() -> None:
    seen: list[str] = []

    async def _setup(ctx: SetupContext) -> None:
        seen.append(ctx.session_id)

    await run_scenario(
        _scenario(setup=_setup),
        dispatch=_dispatch("ok"),
        snapshot=_snapshot({}),
        setup_context=SetupContext(app=object(), session_id="e2e-recall-0"),
    )

    # Hooks derive sibling sessions the same way the dispatch does.
    assert seen == ["e2e-recall-0"]


async def test_failing_setup_is_inconclusive_not_a_model_failure() -> None:
    dispatched: list[bool] = []

    async def _setup(ctx: SetupContext) -> None:
        raise RuntimeError("memory is disabled")

    async def _dispatch_fn(turns: list[dict[str, Any]]) -> RunResult:
        dispatched.append(True)
        return RunResult(reply="should never run")

    res = await run_scenario(
        _scenario(setup=_setup, rubric="grade me"),
        dispatch=_dispatch_fn,
        snapshot=_snapshot({}),
        setup_context=SetupContext(app=object(), session_id="e2e-x-0"),
    )

    assert not dispatched, "the turns ran on a precondition that never landed"
    assert res.inconclusive is not None
    assert "memory is disabled" in res.inconclusive
    assert not res.verdict.judged


async def test_missing_setup_context_is_inconclusive() -> None:
    """A runner that forgets to pass the context is a wiring bug, and
    must not read as a model result."""

    async def _setup(ctx: SetupContext) -> None:  # pragma: no cover - never called
        raise AssertionError("unreachable")

    res = await run_scenario(
        _scenario(setup=_setup), dispatch=_dispatch("ok"), snapshot=_snapshot({})
    )

    assert res.inconclusive is not None
    assert "setup context" in res.inconclusive


async def test_prerequisite_check_precedes_setup() -> None:
    """No point planting state for a scenario that can't run."""
    setup_ran: list[bool] = []

    async def _setup(ctx: SetupContext) -> None:
        setup_ran.append(True)

    res = await run_scenario(
        _scenario(setup=_setup, requires_tools=("memory_search",)),
        dispatch=_dispatch("ok"),
        snapshot=_snapshot({}),
        available_tools=[],
        setup_context=SetupContext(app=object(), session_id="e2e-x-0"),
    )

    assert not setup_ran
    assert res.unsupported is not None


# ------------------------------------------- settle hooks
#
# Not everything FITT does is a reply to a turn: a cron job fires on a
# scheduler tick, so "did the reminder actually fire?" needs the clock
# advanced between the turns and the snapshot. The alternative is
# sleeping, which is slow, flaky, and forbidden by the steering rules.


async def test_settle_runs_after_the_turns_and_before_the_snapshot() -> None:
    order: list[str] = []

    async def _dispatch_fn(turns: list[dict[str, Any]]) -> RunResult:
        order.append("dispatch")
        return RunResult(reply="ok")

    async def _settle(ctx: SetupContext) -> None:
        order.append("settle")

    def _snapshot_fn() -> dict[str, Any]:
        order.append("snapshot")
        return {}

    res = await run_scenario(
        _scenario(settle=_settle),
        dispatch=_dispatch_fn,
        snapshot=_snapshot_fn,
        setup_context=SetupContext(app=object(), session_id="e2e-x-0"),
    )

    assert order == ["dispatch", "settle", "snapshot"]
    assert res.scored


async def test_failing_settle_is_inconclusive_not_a_model_failure() -> None:
    async def _settle(ctx: SetupContext) -> None:
        raise RuntimeError("no cron_scheduler on app.state")

    res = await run_scenario(
        _scenario(settle=_settle, rubric="grade me"),
        dispatch=_dispatch("ok"),
        snapshot=_snapshot({}),
        setup_context=SetupContext(app=object(), session_id="e2e-x-0"),
    )

    assert res.inconclusive is not None
    assert "no cron_scheduler" in res.inconclusive
    assert not res.verdict.judged


async def test_setup_and_settle_both_run_in_order() -> None:
    order: list[str] = []

    async def _setup(ctx: SetupContext) -> None:
        order.append("setup")

    async def _settle(ctx: SetupContext) -> None:
        order.append("settle")

    async def _dispatch_fn(turns: list[dict[str, Any]]) -> RunResult:
        order.append("dispatch")
        return RunResult(reply="ok")

    await run_scenario(
        _scenario(setup=_setup, settle=_settle),
        dispatch=_dispatch_fn,
        snapshot=_snapshot({}),
        setup_context=SetupContext(app=object(), session_id="e2e-x-0"),
    )

    assert order == ["setup", "dispatch", "settle"]


# ------------------------------------------- objective/judge disagreement
#
# The two layers fail differently: the objective check can only be wrong
# about the *scenario*, the judge only about the *reply*. So a split is
# the report's sharpest signal, and it caught a real one —
# asks_before_acting scored objective=FAIL judge=PASS for a whole run
# because a tool description had grown a clause that resolved the very
# ambiguity the scenario was built on. Both layers were working; the
# scenario had gone stale. It was visible only by reading the
# per-scenario lines side by side, so promote it to a report field.


async def _judged(name: str, *, objective: bool, judge: bool) -> Any:
    async def _judge_fn(ji: JudgeInput) -> JudgeVerdict:
        return JudgeVerdict(judge, 1.0 if judge else 0.0, "graded")

    return await run_scenario(
        _scenario(
            name=name,
            rubric="r",
            assert_fn=lambda t: OutcomeResult(objective, "checked"),
        ),
        dispatch=_dispatch("a reply"),
        snapshot=_snapshot({}),
        judge=_judge_fn,
    )


async def test_disagreement_is_reported_when_the_judge_passes_a_failure() -> None:
    """The asks_before_acting shape: code says no, judge says yes."""
    split = await _judged("asks_before_acting", objective=False, judge=True)
    agreed = await _judged("todo", objective=True, judge=True)

    rep = aggregate([split, agreed])

    assert [r.scenario for r in rep.disagreements] == ["asks_before_acting"]


async def test_disagreement_is_reported_in_the_other_direction_too() -> None:
    """A side effect landing while the reply is nonsense is equally worth
    a look — that's the `<|tool_response>` case."""
    split = await _judged("reminder", objective=True, judge=False)

    assert [r.scenario for r in aggregate([split]).disagreements] == ["reminder"]


async def test_agreement_reports_no_disagreement() -> None:
    both_fail = await _judged("a", objective=False, judge=False)
    both_pass = await _judged("b", objective=True, judge=True)

    assert aggregate([both_fail, both_pass]).disagreements == []


async def test_unjudged_runs_cannot_disagree() -> None:
    """With judging off every scenario would otherwise look like a split
    against the judge's default-False verdict."""
    res = await run_scenario(
        _scenario(name="a", assert_fn=lambda t: OutcomeResult(True, "ok")),
        dispatch=_dispatch("ok"),
        snapshot=_snapshot({}),
    )

    assert aggregate([res]).disagreements == []


async def test_unscored_runs_cannot_disagree() -> None:
    """Unsupported and inconclusive results carry no model verdict, so
    their objective=False must not read as a split."""
    unsupported = await run_scenario(
        _scenario(name="memory_recall", rubric="r", requires_tools=("memory_search",)),
        dispatch=_dispatch("x"),
        snapshot=_snapshot({}),
        available_tools=[],
    )
    undecided = await run_scenario(
        _scenario(
            name="cross_session",
            rubric="r",
            assert_fn=lambda t: OutcomeResult(False, "lesson leaked", inconclusive=True),
        ),
        dispatch=_dispatch("4821"),
        snapshot=_snapshot({}),
    )

    assert aggregate([unsupported, undecided]).disagreements == []


async def test_report_names_the_split_and_which_way_it_went() -> None:
    split = await _judged("asks_before_acting", objective=False, judge=True)

    rendered = aggregate([split]).render()

    assert "Disagreements: 1" in rendered
    assert "asks_before_acting (objective=FAIL, judge=PASS)" in rendered
    assert "suspect the scenario" in rendered


# ------------------------------------------- the loop that ran
#
# Audit finding: the harness never pinned or recorded which agent loop ran.
# `is_orchestrated` is keyed on the alias, the command never set
# `cfg.orchestration`, so the loop came from whatever the operator's config
# happened to hold. Every recorded run was the flat loop and no artifact
# said so — a whole standing matrix of uninterpretable provenance.


def _sidecar(**kwargs: Any) -> dict[str, Any]:
    from gateway.e2e_eval import E2EResult, report_to_dict

    res = E2EResult(
        scenario="s",
        trajectory=E2ETrajectory(scenario="s", turns=[], run=RunResult(reply="r")),
        outcome=OutcomeResult(True, "ok"),
        verdict=JudgeVerdict.unjudged("off"),
    )
    return report_to_dict(aggregate([res]), dut="fitt-ec2-gemma4", **kwargs)


def test_sidecar_records_the_loop_mode() -> None:
    assert _sidecar(mode="planned")["mode"] == "planned"
    assert _sidecar(mode="flat")["mode"] == "flat"


def test_an_unrecorded_mode_is_labelled_not_assumed_flat() -> None:
    """Older sidecars were flat *in practice*, but nothing pinned it, so
    back-filling them as "flat" would assert something the run never
    established."""
    from gateway.e2e_eval import UNRECORDED_MODE

    assert _sidecar()["mode"] == UNRECORDED_MODE
    assert UNRECORDED_MODE != "flat"


def _broken_dispatch(
    reply: str, *, loop_status: str, error: str, tools: tuple[str, ...] = ()
) -> Any:
    async def _fn(turns: list[dict[str, Any]]) -> RunResult:
        return RunResult(reply=reply, tool_sequence=tools, loop_status=loop_status, error=error)

    return _fn


async def test_a_nonterminating_loop_cannot_pass_on_an_early_side_effect() -> None:
    """The defect this closes (2026-08-26). `routing_push_now` scored
    objective=PASS because send_message fired on iteration 0, while the loop
    then re-sent nine more times, hit the cap, returned 504
    tool_loop_exhausted and delivered no reply. Every end-state assert in
    the suite had that shape available to it."""
    res = await run_scenario(
        # An assert that would happily pass: the side effect is present.
        _scenario(assert_fn=lambda t: OutcomeResult(True, "the tool fired")),
        dispatch=_broken_dispatch(
            "",
            loop_status="upstream_error",
            error='HTTP 504: {"error":{"type":"tool_loop_exhausted","message":"..."}}',
            tools=("send_message:ok",),
        ),
        snapshot=_snapshot({}),
    )

    assert not res.outcome.passed
    assert "never terminated" in res.outcome.reason
    assert "the tool fired" not in res.outcome.reason


async def test_a_nonterminating_loop_counts_against_the_model() -> None:
    """Not inconclusive: a loop that won't stop is a real model result, and
    arguably the most serious one. Excluding it from the rates would hide
    the defect most worth knowing about."""
    res = await run_scenario(
        _scenario(assert_fn=lambda t: OutcomeResult(True, "fired")),
        dispatch=_broken_dispatch(
            "",
            loop_status="upstream_error",
            error='HTTP 504: {"error":{"type":"tool_loop_exhausted"}}',
        ),
        snapshot=_snapshot({}),
    )

    assert res.scored  # in the denominator
    assert res.inconclusive is None
    assert res.outcome.inconclusive is False


async def test_an_infrastructure_failure_is_excluded_instead() -> None:
    """A timeout or transport error says nothing about the model, so the
    multi-sample conventions keep it out of the capability denominator.
    Distinguishing the two is the whole point of the split."""
    res = await run_scenario(
        _scenario(assert_fn=lambda t: OutcomeResult(True, "fired")),
        dispatch=_broken_dispatch(
            "",
            loop_status="upstream_error",
            error='HTTP 503: {"error":{"type":"upstream_silent"}}',
        ),
        snapshot=_snapshot({}),
    )

    assert not res.outcome.passed
    assert not res.scored  # excluded from both rates
    assert res.inconclusive is not None
    assert "did not complete" in res.outcome.reason


async def test_a_dispatch_error_is_also_excluded() -> None:
    res = await run_scenario(
        _scenario(),
        dispatch=_broken_dispatch(
            "", loop_status="dispatch_error", error="ConnectError: tunnel down"
        ),
        snapshot=_snapshot({}),
    )

    assert not res.scored
    assert "tunnel down" in res.outcome.reason


async def test_a_completed_turn_is_still_graded_by_its_own_assert() -> None:
    """The check must not swallow normal grading."""
    res = await run_scenario(
        _scenario(assert_fn=lambda t: OutcomeResult(True, "checked properly")),
        dispatch=_dispatch("done"),
        snapshot=_snapshot({}),
    )

    assert res.outcome.passed
    assert res.outcome.reason == "checked properly"


def test_incomplete_turn_ignores_a_healthy_run() -> None:
    from gateway.e2e_eval import incomplete_turn

    assert incomplete_turn(RunResult(reply="fine")) is None


async def test_a_nonterminating_loop_is_still_judged() -> None:
    """It's a model result, so the judge should see it — that's where the
    root-cause diagnosis comes from (the nine-repeat spiral was named by
    the judge, not by any assert)."""
    seen: list[JudgeInput] = []

    async def _judge(ji: JudgeInput) -> JudgeVerdict:
        seen.append(ji)
        return JudgeVerdict(passed=False, score=0.0, reasoning="spiralled")

    res = await run_scenario(
        _scenario(rubric="did it do the thing?"),
        dispatch=_broken_dispatch(
            "",
            loop_status="upstream_error",
            error='HTTP 504: {"error":{"type":"tool_loop_exhausted"}}',
        ),
        snapshot=_snapshot({}),
        judge=_judge,
    )

    assert len(seen) == 1
    assert seen[0].loop_status == "upstream_error"
    assert res.verdict.judged


async def test_a_scenario_that_never_ran_is_not_labelled_fail() -> None:
    """The report contradicted itself (2026-08-26): the summary excluded
    `planner_elects_a_plan` as "not run", the per-scenario detail below said
    `objective: **FAIL**`, and the detail is the half that gets quoted."""
    from gateway.e2e_eval import objective_label

    unsupported = await run_scenario(
        _scenario(name="planner_elects_a_plan", requires_tools=("memory_search",)),
        dispatch=_dispatch("x"),
        snapshot=_snapshot({}),
        available_tools=[],
    )
    undecided = await run_scenario(
        _scenario(
            name="cross_session",
            assert_fn=lambda t: OutcomeResult(False, "planted fact missing", inconclusive=True),
        ),
        dispatch=_dispatch("x"),
        snapshot=_snapshot({}),
    )

    assert objective_label(unsupported) == "**NOT RUN** (unsupported)"
    assert objective_label(undecided) == "**NOT RUN** (inconclusive)"
    assert "FAIL" not in objective_label(unsupported)
    assert "FAIL" not in objective_label(undecided)


async def test_a_scored_result_still_labels_pass_and_fail() -> None:
    """The relabelling must not swallow real verdicts."""
    from gateway.e2e_eval import objective_label

    passed = await run_scenario(
        _scenario(name="todo"), dispatch=_dispatch("ok"), snapshot=_snapshot({})
    )
    failed = await run_scenario(
        _scenario(name="todo", assert_fn=lambda t: OutcomeResult(False, "nope")),
        dispatch=_dispatch("ok"),
        snapshot=_snapshot({}),
    )

    assert objective_label(passed) == "**PASS**"
    assert objective_label(failed) == "**FAIL**"


async def test_judge_inputs_sidecar_omits_ungradeable_scenarios() -> None:
    """A rejudge must not be able to manufacture a model verdict for a run
    the original deliberately refused to score."""
    from gateway.e2e_eval import judge_inputs_to_dict

    gradeable = await run_scenario(
        _scenario(name="todo", rubric="r"),
        dispatch=_dispatch("added"),
        snapshot=_snapshot({}),
    )
    no_rubric = await run_scenario(
        _scenario(name="chitchat"), dispatch=_dispatch("hi"), snapshot=_snapshot({})
    )
    unsupported = await run_scenario(
        _scenario(name="memory_recall", rubric="r", requires_tools=("memory_search",)),
        dispatch=_dispatch("x"),
        snapshot=_snapshot({}),
        available_tools=[],
    )

    payload = judge_inputs_to_dict(
        aggregate([gradeable, no_rubric, unsupported]),
        dut="fitt-ec2-gemma4",
        judge_detail="standard",
    )

    assert [i["intent"] for i in payload["inputs"]] == ["todo"]
    # The capture tier is recorded: a bundle taken at Tier 1 has no
    # timeline, so a later rejudge can't see one however it's invoked, and
    # that must not read as the judge ignoring evidence.
    assert payload["judge_detail"] == "standard"
    assert payload["dut"] == "fitt-ec2-gemma4"


def test_judge_input_round_trips_through_json() -> None:
    """The artifact's whole value is that re-judging sees *byte-identical*
    evidence, not merely equivalent evidence. A lossy round-trip would
    reintroduce the confound it exists to remove."""
    import json

    from gateway.e2e_eval import JudgeInput

    ji = JudgeInput(
        intent="reminder",
        rubric="did it set one?",
        reply="done",
        tool_sequence=("cron_add:ok",),
        outcome_passed=True,
        outcome_reason="cron created",
        snapshot={"cron_jobs": [{"name": "r", "enabled": True}], "todos_text": "- [x] x"},
        tool_calls=({"name": "cron_add", "args": {"text": "t"}, "ok": True, "result": "id1"},),
        loop_status="ok",
        error=None,
        timeline=({"kind": "llm_request", "iteration": 1},),
    )

    assert JudgeInput.from_dict(json.loads(json.dumps(ji.to_dict()))) == ji


def test_judge_input_from_dict_tolerates_missing_optionals() -> None:
    """A sidecar from an older build must still load: the required fields
    are exactly those a verdict cannot be formed without."""
    from gateway.e2e_eval import JudgeInput

    ji = JudgeInput.from_dict({"intent": "i", "rubric": "r", "reply": "x", "outcome_passed": False})

    assert ji.tool_sequence == () and ji.tool_calls == () and ji.timeline == ()
    assert ji.snapshot == {} and ji.loop_status == "ok" and ji.error is None


def test_sidecar_records_whether_the_judge_was_blind() -> None:
    """A blind judge isn't handed the objective verdict, so it agrees with
    the objective layer less often *by construction*. Mixing the two
    judge-rates in one matrix would read as a model regression, so the
    mode has to travel with the number — same argument as judge_command."""
    assert _sidecar(judge_blind=True)["judge_blind"] is True
    assert _sidecar(judge_blind=False)["judge_blind"] is False


def test_an_absent_judge_blind_defaults_to_anchored() -> None:
    """Unlike `mode`, defaulting is sound here rather than an assumption:
    a sidecar written before the flag existed *could only* have been
    anchored, so False is the historical fact, not a guess. That's why
    this field needs no SIDECAR_SCHEMA bump."""
    assert _sidecar()["judge_blind"] is False


# --------------------------------------------------------------- model-call timing
#
# Until 2026-12-22 an e2e run recorded pass/fail and nothing about speed,
# though every model call's latency was already in the turn log. Comparing
# two engines on the same model (llama-server against Strata) took a
# scratch script reading the run's temp folder, which a run on the hub
# would not have.


def _calls(*latencies_ms: int) -> list[dict[str, Any]]:
    return [{"latency_ms": ms, "in_tokens": 1000, "out_tokens": 50} for ms in latencies_ms]


def test_model_call_timing_reports_median_and_p90() -> None:
    from gateway.e2e_eval import summarise_model_calls

    t = summarise_model_calls(_calls(4000, 1000, 10000, 2000, 3000))

    assert t.calls == 5
    assert t.median_s == pytest.approx(3.0)
    # Nearest rank: the smallest value with at least 90% of calls at or
    # below it. With 5 calls that is the 5th, the slowest one.
    assert t.p90_s == pytest.approx(10.0)
    assert t.total_s == pytest.approx(20.0)
    assert t.in_tokens == 5000 and t.out_tokens == 250


def test_model_call_timing_of_a_run_with_no_calls_says_so() -> None:
    """A run where every turn failed before reaching the model must not
    read as an infinitely fast one."""
    from gateway.e2e_eval import summarise_model_calls

    t = summarise_model_calls([])

    assert t.calls == 0
    assert t.median_s is None and t.p90_s is None
    assert "no model calls" in t.render()


def test_sidecar_records_model_call_timing() -> None:
    from gateway.e2e_eval import summarise_model_calls

    d = _sidecar(model_calls=summarise_model_calls(_calls(2000, 4000)))

    assert d["model_calls"]["calls"] == 2
    assert d["model_calls"]["median_s"] == pytest.approx(3.0)
    assert d["model_calls"]["p90_s"] == pytest.approx(4.0)


def test_a_sidecar_without_timing_says_unmeasured_not_zero() -> None:
    """An older run, or one whose turn log wasn't wired, has no timing.
    Recording 0 s would read as instant."""
    assert _sidecar()["model_calls"] is None


def test_timing_summary_line_names_the_numbers() -> None:
    from gateway.e2e_eval import summarise_model_calls

    line = summarise_model_calls(_calls(2000, 4000)).render()

    assert "2 model calls" in line
    assert "median 3.0 s" in line and "p90 4.0 s" in line
