"""Judged end-to-end harness — pure core (Phase A).

Drive a task scenario through an injected ``dispatch`` (the real
pipeline in the driver, a fake in tests), capture a serializable
:class:`E2ETrajectory` (reply + tool_sequence + a side-effect
snapshot = ground truth), then grade it in two separable passes:

* **objective** — a deterministic ``outcome_assert`` reads the real end
  state and returns pass/fail ("did FITT actually do it"). No LLM.
* **judge** — an *optional* frontier judge scores the fuzzy reply
  quality against the scenario's rubric. Off by default; a judge error
  yields an *un-judged* verdict, never an aborted run.

Pure and I/O-free: ``dispatch`` / ``snapshot`` / ``judge`` are injected
callables, so the loop, the trajectory model, and the aggregation are
unit-testable with fakes (no live model, no kiro-cli). The driver
(Phase C) wires the real implementations. Modeled on chess-coach
``eval/game_coaching.py``; see ``.kiro/specs/judged-e2e-harness/``.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

# --------------------------------------------------------------- ports

# turns -> the model's run result (reply + what tools fired).
DispatchFn = Callable[[list[dict[str, Any]]], Awaitable["RunResult"]]
# () -> a plain-dict snapshot of the relevant stores at run end (ground truth).
SnapshotFn = Callable[[], dict[str, Any]]
# a trajectory -> objective pass/fail. Deterministic, no LLM.
OutcomeAssert = Callable[["E2ETrajectory"], "OutcomeResult"]
# judge input -> a verdict. Async (may shell out / call a model).
JudgeFn = Callable[["JudgeInput"], Awaitable["JudgeVerdict"]]
# setup context -> plant state before the turns run.
SetupFn = Callable[["SetupContext"], Awaitable[None]]


@dataclass(frozen=True)
class SetupContext:
    """What a scenario's setup hook gets to work with.

    ``app`` is opaque here on purpose — this module stays I/O-free and
    knows nothing about FastAPI or the stores. ``session_id`` is the
    run's base session, so a hook can derive sibling session ids the
    same way the dispatch does (``f"{session_id}-{suffix}"``)."""

    app: Any
    session_id: str


# --------------------------------------------------------------- value types


@dataclass(frozen=True)
class RunResult:
    """What one dispatch of a scenario's turns produced."""

    reply: str
    tool_sequence: tuple[str, ...] = ()  # "<tool>:<result_status>" per call
    tool_calls: tuple[dict[str, Any], ...] = ()  # {name, args, ok, result} per call
    timeline: tuple[dict[str, Any], ...] = ()  # Tier 2: per-iteration turn events
    loop_status: str = "ok"
    error: str | None = None
    earlier_tool_calls: tuple[dict[str, Any], ...] = ()
    """Tool calls from the scenario's *earlier* turns (``tool_calls``
    covers the graded final turn only).

    Needed because a side effect from turn 1 can change what turn 2 is
    even testing: a ``learn_add`` in the first session writes a global
    lesson that reaches every later system prompt, so a cross-session
    recall run can answer correctly without touching the retrieval
    index. Without visibility of the earlier turn, that's
    indistinguishable from the model inventing the answer."""

    def to_dict(self) -> dict[str, Any]:
        return {
            "reply": self.reply,
            "tool_sequence": list(self.tool_sequence),
            "tool_calls": [dict(c) for c in self.tool_calls],
            "timeline": [dict(e) for e in self.timeline],
            "loop_status": self.loop_status,
            "error": self.error,
            "earlier_tool_calls": [dict(c) for c in self.earlier_tool_calls],
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> RunResult:
        return cls(
            reply=d["reply"],
            tool_sequence=tuple(d.get("tool_sequence", [])),
            tool_calls=tuple(d.get("tool_calls", [])),
            timeline=tuple(d.get("timeline", [])),
            loop_status=d.get("loop_status", "ok"),
            error=d.get("error"),
            earlier_tool_calls=tuple(d.get("earlier_tool_calls", [])),
        )


@dataclass(frozen=True)
class E2ETrajectory:
    """A run reduced to its replayable, judgeable record."""

    scenario: str
    turns: list[dict[str, Any]]
    run: RunResult
    snapshot: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "scenario": self.scenario,
            "turns": list(self.turns),
            "run": self.run.to_dict(),
            "snapshot": dict(self.snapshot),
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> E2ETrajectory:
        return cls(
            scenario=d["scenario"],
            turns=list(d.get("turns", [])),
            run=RunResult.from_dict(d["run"]),
            snapshot=dict(d.get("snapshot", {})),
        )


@dataclass(frozen=True)
class OutcomeResult:
    """Objective, judge-free verdict on the real end state."""

    passed: bool
    reason: str
    inconclusive: bool = False
    """The run didn't exercise what the scenario is about, so there's
    nothing to score — distinct from the model getting it wrong.

    Earned the hard way: the cross-session recall scenario answered
    correctly with no retrieval call, because the model had stored the
    fact as a *lesson* in the first session and lessons are injected
    into every system prompt regardless of session. FITT has three
    recall channels (session history, global lessons, retrieval index);
    a run that reached the answer through the wrong one tells us nothing
    about the one under test. Reported as inconclusive, excluded from
    the rates, and never sent to the judge — which had confidently
    accused the model of hallucinating a 1-in-10,000 number."""


@dataclass(frozen=True)
class JudgeInput:
    """What the frontier judge sees for one scenario.

    Beyond the user-facing ``reply``, the judge is handed the system
    *internals* — the tools that actually executed and the resulting
    side-effect ``snapshot`` (cron jobs, todos, recent events) — so it
    can grade the reply against what really happened, not just what the
    reply claims. This is the chess-coach pattern: ground the judge in
    the objective record."""

    intent: str
    rubric: str
    reply: str
    tool_sequence: tuple[str, ...]
    outcome_passed: bool
    outcome_reason: str
    snapshot: dict[str, Any] = field(default_factory=dict)
    tool_calls: tuple[dict[str, Any], ...] = ()  # {name, args, ok, result} per call
    loop_status: str = "ok"
    error: str | None = None
    timeline: tuple[dict[str, Any], ...] = ()
    """Tier 2: the per-iteration turn timeline (LLM calls with
    finish_reason/tokens, planned vs executed tool calls, approvals).
    Empty at Tier 1. Included in the judge prompt only when the operator
    asks for the deeper detail level — it's the evidence needed to
    diagnose *why* a loop misbehaved, at the cost of prompt size."""

    def to_dict(self) -> dict[str, Any]:
        """Serialise for the judge-inputs sidecar.

        Why this exists: the judge input used to be built inside
        :func:`run_scenario`, handed to the judge, and dropped. So a
        verdict could never be revisited — re-judging a run meant
        re-driving a non-deterministic DUT, which confounds any
        judge-side change with model variance. That is why the six known
        cases where an anchored judge rubber-stamped a wrong harness
        verdict are unrecoverable: nothing ever wrote them down.

        Persisted, the evidence becomes *byte-identical* across
        re-judgements rather than merely reproducible, so an
        anchored-vs-blind comparison has the anchor as its only
        variable."""
        return {
            "intent": self.intent,
            "rubric": self.rubric,
            "reply": self.reply,
            "tool_sequence": list(self.tool_sequence),
            "outcome_passed": self.outcome_passed,
            "outcome_reason": self.outcome_reason,
            "snapshot": self.snapshot,
            "tool_calls": [dict(c) for c in self.tool_calls],
            "loop_status": self.loop_status,
            "error": self.error,
            "timeline": [dict(e) for e in self.timeline],
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> JudgeInput:
        """Rehydrate a persisted judge input.

        Tolerant of missing optional keys so a sidecar written by an
        older build still loads: the required fields are the ones a
        verdict cannot be formed without."""
        return cls(
            intent=str(d["intent"]),
            rubric=str(d["rubric"]),
            reply=str(d["reply"]),
            tool_sequence=tuple(d.get("tool_sequence") or ()),
            outcome_passed=bool(d["outcome_passed"]),
            outcome_reason=str(d.get("outcome_reason", "")),
            snapshot=dict(d.get("snapshot") or {}),
            tool_calls=tuple(dict(c) for c in (d.get("tool_calls") or ())),
            loop_status=str(d.get("loop_status", "ok")),
            error=d.get("error"),
            timeline=tuple(dict(e) for e in (d.get("timeline") or ())),
        )


@dataclass(frozen=True)
class JudgeVerdict:
    """The judge's result. ``judged=False`` means the reply was not
    judged (judge off, no rubric, or a judge/parse error)."""

    passed: bool
    score: float | None
    reasoning: str
    judged: bool = True

    @classmethod
    def unjudged(cls, reason: str) -> JudgeVerdict:
        return cls(passed=False, score=None, reasoning=reason, judged=False)


@dataclass(frozen=True)
class TaskScenario:
    """A natural-language request + how to grade it.

    ``outcome_assert`` is the objective (always-run) check; ``rubric``
    (when non-empty and a judge is supplied) drives the optional fuzzy
    quality judgement of the reply."""

    name: str
    turns: list[dict[str, Any]]
    outcome_assert: OutcomeAssert
    rubric: str = ""
    requires_tools: tuple[str, ...] = ()
    """Tools that must be registered for this scenario to be *possible*.

    Without this, a scenario whose feature is switched off scores as a
    model failure. That is exactly what happened to ``memory_recall``:
    ``memory_search`` is only registered when ``memory.embedding_alias``
    is configured, so on a retrieval-off deployment the objective check
    reported "memory_search did not fire" — indistinguishable from a
    model that had the tool and ignored it — and the judge blamed the
    model, on three different models in a row. Declaring the
    prerequisite lets the runner report *unsupported* instead of
    grading."""

    requires_hint: str = ""
    """How an operator makes the missing tool exist. Appended to the
    unsupported reason, per Principle 8: when a capability is missing,
    say what's missing AND how to add it."""

    requires_features: tuple[str, ...] = ()
    """Non-tool capabilities this scenario needs (e.g. ``skills``).

    Coverage was scoped from the tool registry, which is why a shipped
    feature with no tool — the skills loader — had no scenario and no way
    to declare a prerequisite. Same discipline as ``requires_tools``: a
    disabled feature reports unsupported, never a model failure."""

    fixture_files: tuple[tuple[str, str], ...] = ()
    """``(path relative to FITT_HOME, content)`` written *before the
    gateway boots*.

    Distinct from the ``setup`` hook, which runs after boot: some state
    is only read at startup. Skills are the case in point —
    ``SkillsLoader`` scans once at boot and deliberately never re-reads
    within a process lifetime (prompt-cache stability), so a skill
    planted by ``setup`` would be invisible."""

    exercises_tools: tuple[str, ...] = ()
    """Which tools this scenario is *meant* to drive — coverage intent,
    distinct from ``requires_tools`` (what must exist for it to run).

    Intent is not evidence: a model that ignores the tool leaves it
    unproven, so the coverage report counts intent while the matrix cell
    shows what actually happened. Both numbers are only honest
    together."""

    settle: SetupFn | None = None
    """Optional hook that runs *after* the turns and *before* the
    snapshot, to let scheduled work happen.

    Needed because not everything FITT does is a reply to a turn. A cron
    job fires on a scheduler tick, so "did the reminder actually fire and
    get delivered?" can't be observed by dispatching turns and looking:
    something has to advance the clock. This hook forces one tick and
    awaits the firings, which is why the harness never sleeps.

    Same failure discipline as ``setup``: if settling raises, the result
    is inconclusive rather than a model verdict."""

    setup: SetupFn | None = None
    """Optional hook that plants state *before* the turns run, with the
    model out of the loop.

    Some things can't be measured if the model creates the precondition
    itself. Cross-session recall is the case that forced this: asking
    the model to remember a fact makes it call ``learn_add``, and
    lessons reach every later system prompt regardless of session, so
    the fact arrives without the retrieval index ever being touched.
    Planting the fact directly leaves retrieval as the only path. The
    cron-cancel scenario wants the same thing for the opposite reason:
    cancelled and never-created look identical in the end state unless
    something pre-creates the job.

    A setup failure yields an *inconclusive* result, never a model
    verdict — a broken precondition says nothing about the model."""


@dataclass(frozen=True)
class E2EResult:
    """One scenario run: objective outcome (always) + judge verdict
    (``judged=False`` when off/errored)."""

    scenario: str
    trajectory: E2ETrajectory
    outcome: OutcomeResult
    verdict: JudgeVerdict
    unsupported: str | None = None
    """Set when the scenario never ran because a required tool is
    missing. Such a result is excluded from both pass-rates: it says
    something about the *deployment*, nothing about the model."""

    inconclusive: str | None = None
    """Set when the scenario ran but didn't exercise what it tests (see
    :attr:`OutcomeResult.inconclusive`). Also excluded from the rates
    and from judging."""

    judge_input: JudgeInput | None = None
    """The evidence bundle a judge would grade, kept so the verdict can be
    revisited later (``fitt eval rejudge``).

    Populated whenever the scenario has a rubric — *including runs with no
    judge configured*. Building it is free (a dataclass over data already
    in hand) and a judge-free run is the common case, so capturing it
    unconditionally means the cheap run you already did is re-judgeable
    afterwards instead of needing a second, live one. ``None`` for
    unsupported/inconclusive scenarios and for those with no rubric, which
    have nothing gradeable."""

    @property
    def scored(self) -> bool:
        """Whether this result says anything about the model."""
        return self.unsupported is None and self.inconclusive is None


# --------------------------------------------------------------- run


async def run_scenario(
    scenario: TaskScenario,
    *,
    dispatch: DispatchFn,
    snapshot: SnapshotFn,
    judge: JudgeFn | None = None,
    judge_timeline: bool = False,
    available_tools: Collection[str] | None = None,
    available_features: Collection[str] | None = None,
    setup_context: SetupContext | None = None,
) -> E2EResult:
    """Run one scenario end to end and grade it.

    Sends the turns via ``dispatch``, snapshots the end state, runs the
    objective ``outcome_assert``, and — only when a ``judge`` is given
    AND the scenario has a rubric — scores the reply. Never raises: an
    assertion error becomes an objective fail; a judge error becomes an
    un-judged verdict (Properties 3, 4).

    When ``available_tools`` is supplied and the scenario declares
    ``requires_tools`` that aren't in it, the scenario is *not run*: it
    returns an unsupported result, unscored and unjudged. Grading a
    model on a tool it was never offered produces a confident wrong
    answer, which is worse than no answer."""
    missing = _missing_prereqs(scenario, available_tools, available_features)
    if missing:
        reason = (
            f"scenario needs {', '.join(missing)}, which "
            f"{'is' if len(missing) == 1 else 'are'} not available on this "
            "deployment — not run, not scored"
        )
        if scenario.requires_hint:
            reason = f"{reason}. To enable: {scenario.requires_hint}"
        return _not_scored(scenario, reason, inconclusive=False)

    if scenario.setup is not None:
        problem = await _run_hook(scenario.setup, setup_context, label="setup")
        if problem is not None:
            return _not_scored(scenario, problem, inconclusive=True)

    run = await dispatch(scenario.turns)

    if scenario.settle is not None:
        problem = await _run_hook(scenario.settle, setup_context, label="settle")
        if problem is not None:
            return _not_scored(scenario, problem, inconclusive=True)

    snap = snapshot()
    traj = E2ETrajectory(scenario=scenario.name, turns=list(scenario.turns), run=run, snapshot=snap)

    # Before the assert, not after: a turn that never completed must not be
    # able to pass on a side effect it landed before failing. Checking here
    # rather than in each scenario keeps it suite-wide (see incomplete_turn
    # for the run that earned it).
    broke = incomplete_turn(run)
    if broke is not None:
        reason, transient = broke
        outcome = OutcomeResult(passed=False, reason=reason, inconclusive=transient)
    else:
        try:
            outcome = scenario.outcome_assert(traj)
        except Exception as exc:
            outcome = OutcomeResult(passed=False, reason=f"outcome assertion raised: {exc}")

    if outcome.inconclusive:
        # Nothing to grade: the run didn't exercise the thing under
        # test. Judging it anyway is how a correct model gets called a
        # hallucinator.
        return E2EResult(
            scenario=scenario.name,
            trajectory=traj,
            outcome=outcome,
            verdict=JudgeVerdict.unjudged(outcome.reason),
            inconclusive=outcome.reason,
        )

    # Built whenever there's a rubric, whether or not a judge is wired:
    # it is the durable record of what a judge would grade, and keeping
    # it is what makes a verdict revisitable instead of a one-shot.
    judge_input = (
        JudgeInput(
            intent=scenario.name,
            rubric=scenario.rubric,
            reply=run.reply,
            tool_sequence=run.tool_sequence,
            outcome_passed=outcome.passed,
            outcome_reason=outcome.reason,
            snapshot=traj.snapshot,
            tool_calls=run.tool_calls,
            loop_status=run.loop_status,
            error=run.error,
            timeline=run.timeline if judge_timeline else (),
        )
        if scenario.rubric
        else None
    )

    if judge is not None and judge_input is not None:
        try:
            verdict = await judge(judge_input)
        except Exception as exc:
            verdict = JudgeVerdict.unjudged(f"judge error: {exc}")
    else:
        verdict = JudgeVerdict.unjudged("judging disabled" if judge is None else "no rubric")

    return E2EResult(
        scenario=scenario.name,
        trajectory=traj,
        outcome=outcome,
        verdict=verdict,
        judge_input=judge_input,
    )


async def _run_hook(hook: SetupFn, ctx: SetupContext | None, *, label: str) -> str | None:
    """Run a setup/settle hook. Returns a reason on failure.

    A missing context is a wiring bug in the runner, and a raising hook
    is a broken precondition; either way the run can't test what it
    claims, so both come back as reasons rather than exceptions."""
    if ctx is None:
        return (
            f"scenario declares a {label} hook but the runner supplied no "
            f"setup context, so the {label} step never ran"
        )
    try:
        await hook(ctx)
    except Exception as exc:
        return f"scenario {label} failed ({type(exc).__name__}: {exc})"
    return None


def _not_scored(scenario: TaskScenario, reason: str, *, inconclusive: bool) -> E2EResult:
    """An E2EResult that carries a reason instead of a model verdict."""
    return E2EResult(
        scenario=scenario.name,
        trajectory=E2ETrajectory(
            scenario=scenario.name,
            turns=list(scenario.turns),
            run=RunResult(reply="", loop_status="not_run"),
        ),
        outcome=OutcomeResult(passed=False, reason=reason, inconclusive=inconclusive),
        verdict=JudgeVerdict.unjudged(reason),
        unsupported=None if inconclusive else reason,
        inconclusive=reason if inconclusive else None,
    )


def _missing_prereqs(
    scenario: TaskScenario,
    available_tools: Collection[str] | None,
    available_features: Collection[str] | None,
) -> tuple[str, ...]:
    """Required tools/features absent from this deployment.

    ``None`` means the caller didn't tell us what's available (unit tests
    with fake dispatches), so that half isn't checked rather than
    guessed. Features are labelled in the message so "feature 'skills'"
    doesn't read like a missing tool."""
    missing: list[str] = []
    if available_tools is not None and scenario.requires_tools:
        have_tools = set(available_tools)
        missing += [t for t in scenario.requires_tools if t not in have_tools]
    if available_features is not None and scenario.requires_features:
        have_features = set(available_features)
        missing += [f"feature {f!r}" for f in scenario.requires_features if f not in have_features]
    return tuple(missing)


# --------------------------------------------------------------- aggregate


@dataclass(frozen=True)
class E2EReport:
    """Objective and judge pass-rates computed *separately* — a run can
    pass the objective check but fail the judge, and vice versa."""

    total: int
    """Scenarios actually run. Unsupported ones are excluded, so a
    pass-rate is never diluted by a scenario the deployment can't
    attempt."""

    objective_passed: int
    judged: int
    judge_passed: int
    results: list[E2EResult]

    @property
    def objective_rate(self) -> float:
        return self.objective_passed / self.total if self.total else 0.0

    @property
    def judge_rate(self) -> float | None:
        return self.judge_passed / self.judged if self.judged else None

    @property
    def unsupported(self) -> list[E2EResult]:
        return [r for r in self.results if r.unsupported]

    @property
    def inconclusive(self) -> list[E2EResult]:
        return [r for r in self.results if r.inconclusive]

    @property
    def disagreements(self) -> list[E2EResult]:
        """Scored, judged runs where the code and the judge disagree.

        The most informative line in the report, because the two layers
        fail differently: the objective check can only be wrong about
        *the scenario* (asserting something the deployment no longer
        means), and the judge can only be wrong about *the reply*. When
        they split, one of them is broken — and it is at least as often
        the scenario.

        Earned: `asks_before_acting` scored objective=FAIL judge=PASS for
        a whole run because a tool description had grown a clause that
        resolved the ambiguity the scenario was built on. Both layers
        were behaving correctly; the disagreement was the only evidence
        that the scenario itself had gone stale, and it was visible only
        by reading the per-scenario lines side by side.

        Note the asymmetry this does *not* cover: by default the judge is
        handed the objective verdict as authoritative, so it is biased
        toward agreement. Under an anchored judge silence here is weak
        evidence; a hit is strong evidence. Run
        ``fitt eval e2e --judge --judge-blind`` to withhold the verdict
        (:func:`gateway.e2e_judge.build_judge_prompt`) and silence starts
        to mean something — at the cost that blind and anchored
        judge-rates can't be compared, which is why the sidecar records
        which one ran."""
        return [
            r
            for r in self.results
            if r.scored and r.verdict.judged and r.outcome.passed != r.verdict.passed
        ]

    def render(self) -> str:
        jr = f"{self.judge_rate * 100:.0f}%" if self.judge_rate is not None else "n/a"
        lines = [
            f"Objective: {self.objective_passed}/{self.total} passed "
            f"({self.objective_rate * 100:.0f}%)",
            f"Judge: {self.judge_passed}/{self.judged} passed ({jr})"
            + ("" if self.judged else "  [judging off / no rubric]"),
        ]
        skipped = self.unsupported
        if skipped:
            names = ", ".join(r.scenario for r in skipped)
            lines.append(
                f"Unsupported: {len(skipped)} not run and excluded from both "
                f"rates ({names}) — a deployment gap, not a model result"
            )
        undecided = self.inconclusive
        if undecided:
            names = ", ".join(r.scenario for r in undecided)
            lines.append(
                f"Inconclusive: {len(undecided)} ran but didn't exercise what "
                f"they test, excluded from both rates ({names})"
            )
        split = self.disagreements
        if split:
            detail = ", ".join(
                f"{r.scenario} (objective={'PASS' if r.outcome.passed else 'FAIL'}, "
                f"judge={'PASS' if r.verdict.passed else 'FAIL'})"
                for r in split
            )
            lines.append(
                f"Disagreements: {len(split)} where code and judge split ({detail}) "
                "— suspect the scenario as readily as the model"
            )
        for r in self.results:
            if r.unsupported:
                lines.append(f"  - {r.scenario}: SKIPPED  ({r.unsupported})")
                continue
            if r.inconclusive:
                lines.append(f"  - {r.scenario}: INCONCLUSIVE  ({r.inconclusive})")
                continue
            obj = "PASS" if r.outcome.passed else "FAIL"
            if not r.verdict.judged:
                jv = "unjudged"
            else:
                jv = "PASS" if r.verdict.passed else "FAIL"
            lines.append(f"  - {r.scenario}: objective={obj} judge={jv}  ({r.outcome.reason})")
        return "\n".join(lines)


def aggregate(results: list[E2EResult]) -> E2EReport:
    """Fold scenario results into a report, tracking objective and judge
    pass-rates independently (Property 5).

    Unsupported and inconclusive scenarios are kept in ``results`` (so
    the report can show them) but excluded from ``total`` and from the
    judge counts: neither measures the model."""
    scored = [r for r in results if r.scored]
    judged = [r for r in scored if r.verdict.judged]
    return E2EReport(
        total=len(scored),
        objective_passed=sum(1 for r in scored if r.outcome.passed),
        judged=len(judged),
        judge_passed=sum(1 for r in judged if r.verdict.passed),
        results=results,
    )


# --------------------------------------------------------------- timing


@dataclass(frozen=True)
class ModelCallTiming:
    """How long the DUT took per model call over a run.

    Per call rather than per scenario, because a scenario's call count
    depends on the model (a tool loop, a retry), and per call is what two
    engines serving the same model can be compared on. Comes from the turn
    log's ``llm_call_completed`` records, which time the dispatch alone, so
    tool execution isn't counted."""

    calls: int
    median_s: float | None
    p90_s: float | None
    total_s: float
    in_tokens: int
    out_tokens: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "calls": self.calls,
            "median_s": self.median_s,
            "p90_s": self.p90_s,
            "total_s": self.total_s,
            "in_tokens": self.in_tokens,
            "out_tokens": self.out_tokens,
        }

    def render(self) -> str:
        if not self.calls:
            return "Timing: no model calls recorded"
        return (
            f"Timing: {self.calls} model calls, median {self.median_s:.1f} s, "
            f"p90 {self.p90_s:.1f} s, total {self.total_s:.0f} s "
            f"({self.in_tokens} tokens in, {self.out_tokens} out; warm-up excluded)"
        )


def summarise_model_calls(calls: list[dict[str, Any]]) -> ModelCallTiming:
    """Fold ``llm_call_completed`` meta dicts into a :class:`ModelCallTiming`.

    p90 is the nearest rank: the smallest latency with at least 90% of the
    calls at or below it, so it is always a latency that occurred."""
    latencies = sorted(float(c.get("latency_ms") or 0) / 1000 for c in calls)
    n = len(latencies)
    if n:
        mid = n // 2
        median: float | None = (
            latencies[mid] if n % 2 else (latencies[mid - 1] + latencies[mid]) / 2
        )
        p90: float | None = latencies[max(0, -(-9 * n // 10) - 1)]
    else:
        median = p90 = None
    return ModelCallTiming(
        calls=n,
        median_s=median,
        p90_s=p90,
        total_s=sum(latencies),
        in_tokens=sum(int(c.get("in_tokens") or 0) for c in calls),
        out_tokens=sum(int(c.get("out_tokens") or 0) for c in calls),
    )


# --------------------------------------------------------------- guard


class SelfJudgeError(ValueError):
    """Raised when the judge alias equals the DUT alias — a model must
    not grade its own homework (Property 6)."""


def ensure_distinct_judge(dut_alias: str, judge_alias: str) -> None:
    """The driver calls this before a judged run."""
    if dut_alias == judge_alias:
        raise SelfJudgeError(
            f"judge alias {judge_alias!r} must differ from the DUT alias "
            f"{dut_alias!r} — the model can't judge its own output"
        )


# --------------------------------------------------------------- persist


SIDECAR_SCHEMA = 1
"""Bump when a field's meaning changes, so an old sidecar can be
recognised rather than silently misread by the matrix view."""


_MODEL_NEVER_TERMINATED = "tool_loop_exhausted"
"""The loop hit its iteration cap without stopping.

Surfaces to the e2e driver as ``upstream_error`` + ``HTTP 504`` with this
type in the body, because the driver classifies by status code and the
gateway returns 504 for it."""


def incomplete_turn(run: RunResult) -> tuple[str, bool] | None:
    """``(reason, transient)`` if the turn never completed, else ``None``.

    A turn that didn't complete cannot be graded on its end state, and
    until 2026-08-26 nothing checked: ``routing_push_now`` scored
    objective=PASS because ``send_message`` fired on iteration 0, while the
    loop then re-sent nine more times, hit the cap, returned 504
    ``tool_loop_exhausted`` and delivered **no reply at all**. Every
    end-state assert in the suite had that shape available to it — land the
    side effect early, blow up after, still pass.

    ``transient`` decides whether the result counts against the model:

    * **False** for the model failing to terminate. That is a real, and
      arguably the most serious, model result; excluding it from the rates
      would hide exactly the defect worth knowing about.
    * **True** for infrastructure — a timeout, a transport error, a
      non-200 that isn't the model's doing. The multi-sample conventions
      keep those out of the capability denominator, since they say nothing
      about the model.

    No scenario currently *tests* non-termination. One that wanted to would
    need an opt-out here rather than a special case at the call site."""
    if run.loop_status == "ok":
        return None
    detail = run.error or run.loop_status
    if _MODEL_NEVER_TERMINATED in detail:
        return (
            f"the loop never terminated ({_MODEL_NEVER_TERMINATED}) and no reply "
            f"reached the user, so the end state can't be credited: {detail[:200]}",
            False,
        )
    return (f"the turn did not complete ({run.loop_status}): {detail[:200]}", True)


def result_status(result: E2EResult) -> str:
    """``scored`` / ``unsupported`` / ``inconclusive`` for one result."""
    if result.unsupported is not None:
        return "unsupported"
    if result.inconclusive is not None:
        return "inconclusive"
    return "scored"


def objective_label(result: E2EResult) -> str:
    """The markdown label for a result's objective outcome.

    A scenario that never ran has no objective verdict, so it must not
    render as ``**FAIL**``. It did (2026-08-26): the summary correctly said
    ``planner_elects_a_plan`` was "not run and excluded from both rates"
    while the per-scenario detail below it said FAIL — one report
    contradicting itself, and the detail is the half people quote.

    Lives here rather than inline in the report loop so it shares
    :func:`result_status`' vocabulary (the markdown and the JSON sidecar
    can't drift) and so the distinction is unit-testable without driving
    the whole ``fitt eval e2e`` command against a live DUT."""
    status = result_status(result)
    if status == "scored":
        return f"**{'PASS' if result.outcome.passed else 'FAIL'}**"
    return f"**NOT RUN** ({status})"


UNPINNED_JUDGE = "unpinned"
"""Recorded when the judge command names no model, so the run used
whatever the CLI's default resolves to. Such a verdict can't be compared
across runs — the default moves under you."""


def judge_model_from_command(command: str | None) -> str | None:
    """Pull the judge's model out of its command line.

    Recorded as its own field rather than left implicit in the command
    string, so the standing view can state which model produced a
    verdict without anyone parsing a shell line by eye. ``None`` means no
    judge ran; ``UNPINNED_JUDGE`` means one ran on the CLI's default."""
    if not command:
        return None
    parts = command.split()
    for i, part in enumerate(parts):
        if part == "--model" and i + 1 < len(parts):
            model = parts[i + 1]
            return UNPINNED_JUDGE if model == "auto" else model
        if part.startswith("--model="):
            model = part.split("=", 1)[1]
            return UNPINNED_JUDGE if model == "auto" else model
    return UNPINNED_JUDGE


UNRECORDED_MODE = "unrecorded"
"""Sidecars written before ``--mode`` existed. They were all the flat
loop in practice, but that was an accident of the operator's config
rather than something the run pinned, so they are labelled honestly
rather than back-filled as ``flat``."""


def report_to_dict(
    report: E2EReport,
    *,
    dut: str,
    model: str | None = None,
    samples: int = 1,
    judge_command: str | None = None,
    judge_blind: bool = False,
    mode: str | None = None,
    ts: str | None = None,
    model_calls: ModelCallTiming | None = None,
) -> dict[str, Any]:
    """Serialise a run for the tracked feature/model matrix.

    The markdown report is for reading; this is for aggregating. It keeps
    the whole scenario list (not just the failures) so the matrix can
    tell "this model was never measured on that scenario" apart from
    "it failed", and records ``judge_command`` because an unpinned judge
    silently invalidates comparisons between runs.

    ``judge_blind`` is recorded for that same reason: a blind judge is not
    handed the harness's verdict, so it agrees with the objective layer
    less often *by construction*. Mixing blind and anchored judge-rates in
    one matrix would read as a model regression, so the mode has to travel
    with the number. No :data:`SIDECAR_SCHEMA` bump: this adds a field
    rather than changing one's meaning, and a sidecar written before the
    flag existed can only have been anchored, so a reader may treat an
    absent ``judge_blind`` as ``False`` and be historically correct.

    ``mode`` is the agent loop that ran (``flat`` / ``planned``). It has
    the same rationale as ``judge_model``: a result is uninterpretable
    without knowing what produced it, and this one was invisible for the
    whole life of the harness — the loop was chosen by whatever
    ``orchestration:`` the operator's config happened to hold.

    ``model_calls`` is the run's per-call timing (:class:`ModelCallTiming`),
    or ``None`` when it wasn't measured: a sidecar from before the field
    existed, or a run with no turn log. ``None`` rather than zeros, so an
    unmeasured run can't read as an instant one. Added, not changed, so no
    :data:`SIDECAR_SCHEMA` bump."""
    return {
        "schema": SIDECAR_SCHEMA,
        "dut": dut,
        "model": model,
        "ts": ts or datetime.now(UTC).isoformat(timespec="seconds"),
        "samples": samples,
        "mode": mode or UNRECORDED_MODE,
        "judge_command": judge_command,
        "judge_model": judge_model_from_command(judge_command),
        "judge_blind": judge_blind,
        "objective_passed": report.objective_passed,
        "total": report.total,
        "judged": report.judged,
        "judge_passed": report.judge_passed,
        "model_calls": model_calls.to_dict() if model_calls is not None else None,
        "scenarios": [
            {
                "scenario": r.scenario,
                "status": result_status(r),
                "objective": "pass" if r.outcome.passed else "fail",
                "judge": ("pass" if r.verdict.passed else "fail")
                if r.verdict.judged
                else "unjudged",
                "reason": r.outcome.reason,
                "tools": list(r.trajectory.run.tool_sequence),
            }
            for r in report.results
        ],
    }


JUDGE_INPUTS_SCHEMA = 1
"""Bump when a persisted judge-input field changes meaning, so a stale
sidecar is rejected rather than silently re-judged against a different
contract."""


def judge_inputs_to_dict(
    report: E2EReport,
    *,
    dut: str,
    model: str | None = None,
    mode: str | None = None,
    judge_detail: str | None = None,
    ts: str | None = None,
) -> dict[str, Any]:
    """Serialise every gradeable scenario's judge input for later re-use.

    This is the artifact that makes ``fitt eval rejudge`` possible: the
    same evidence can be graded again under a different judge or a
    different framing, with the DUT out of the loop entirely. Without it,
    "re-judge that run" means re-driving a non-deterministic model, so any
    judge-side change is confounded with model variance — the reason the
    six known anchored-judge failures can't be revisited.

    ``judge_detail`` is recorded because it decided how much evidence was
    captured: a run taken at Tier 1 has no timeline, so a later rejudge
    cannot see one however it's invoked. Knowing the tier prevents reading
    "the judge didn't cite the timeline" as a judge failure when the
    timeline was never there.

    Scenarios with no rubric, and unsupported/inconclusive ones, carry no
    judge input and are omitted: there is nothing to grade."""
    return {
        "schema": JUDGE_INPUTS_SCHEMA,
        "dut": dut,
        "model": model,
        "mode": mode or UNRECORDED_MODE,
        "judge_detail": judge_detail,
        "ts": ts or datetime.now(UTC).isoformat(timespec="seconds"),
        "inputs": [r.judge_input.to_dict() for r in report.results if r.judge_input is not None],
    }
