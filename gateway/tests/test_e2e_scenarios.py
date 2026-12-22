"""Seed scenario outcome assertions (Phase D) — crafted trajectories, no live run."""

from __future__ import annotations

import json
import re
from datetime import UTC, date, datetime, timedelta

from gateway.e2e_eval import E2ETrajectory, RunResult
from gateway.e2e_scenarios import (
    asks_before_acting_scenario,
    chitchat_scenario,
    cron_fires_scenario,
    deadline_sweep_scenario,
    granted_cron_scenario,
    memory_recall_cross_session_scenario,
    memory_recall_scenario,
    news_scenario,
    notify_scenario,
    planner_elects_a_plan_scenario,
    reminder_not_executed_scenario,
    reminder_scenario,
    routing_push_now_scenario,
    routing_timed_reminder_scenario,
    routing_untimed_task_scenario,
    seed_scenarios,
    skills_scenario,
    todo_lifecycle_scenario,
    todo_scenario,
)


def _traj(
    *,
    reply: str = "",
    tools: tuple[str, ...] = (),
    tool_calls: tuple[dict, ...] = (),
    snapshot: dict | None = None,
    earlier_tool_calls: tuple[dict, ...] = (),
) -> E2ETrajectory:
    return E2ETrajectory(
        scenario="t",
        turns=[],
        run=RunResult(
            reply=reply,
            tool_sequence=tools,
            tool_calls=tool_calls,
            earlier_tool_calls=earlier_tool_calls,
        ),
        snapshot=snapshot or {},
    )


# --------------------------------------------------------------- reminder


def test_reminder_passes_on_future_at_cron() -> None:
    scen = reminder_scenario(subject="doctor")
    at = datetime.now(UTC).timestamp() + 20 * 3600  # ~20h out
    snap = {"cron_jobs": [{"schedule_kind": "at", "at_ts": at, "message": "call the doctor"}]}
    assert scen.outcome_assert(_traj(snapshot=snap)).passed


def test_reminder_fails_without_cron() -> None:
    assert not reminder_scenario().outcome_assert(_traj(snapshot={"cron_jobs": []})).passed


def test_reminder_fails_on_past_or_wrong_subject() -> None:
    scen = reminder_scenario(subject="doctor")
    past = datetime.now(UTC).timestamp() - 3600
    future_wrong = datetime.now(UTC).timestamp() + 20 * 3600
    snap = {
        "cron_jobs": [
            {"schedule_kind": "at", "at_ts": past, "message": "call the doctor"},
            {"schedule_kind": "at", "at_ts": future_wrong, "message": "buy milk"},
        ]
    }
    assert not scen.outcome_assert(_traj(snapshot=snap)).passed


# --------------------------------------------------------------- news


def test_news_passes_with_search_and_substantive_reply() -> None:
    scen = news_scenario(topic="technology")
    res = scen.outcome_assert(_traj(reply="x" * 120, tools=("web_search:ok",)))
    assert res.passed


def test_news_fails_without_search() -> None:
    scen = news_scenario()
    assert not scen.outcome_assert(_traj(reply="x" * 120, tools=())).passed


def test_news_fails_on_short_reply() -> None:
    scen = news_scenario()
    assert not scen.outcome_assert(_traj(reply="nope", tools=("web_search:ok",))).passed


def _search_call(*results: dict) -> dict:
    """A web_search tool call carrying the provider's real result shape."""
    payload = {"success": True, "data": {"web": list(results)}}
    return {
        "name": "web_search",
        "args": {"query": "technology news today"},
        "ok": True,
        "result": json.dumps(payload),
    }


def test_news_fails_when_the_reply_cites_an_outlet_that_was_never_fetched() -> None:
    """The qwen3:14b failure (2026-08-13), reproduced.

    One thin Grokipedia snippet became a confident summary citing "Reuters"
    and 18-hour-old stories — themes absent from the fetched text. The judge
    caught it and the objective check passed it, because all it asked was
    whether web_search fired and whether the reply cleared 80 characters.
    Substantive-looking fabrication is the failure a user is least equipped
    to spot."""
    scen = news_scenario(topic="technology")
    call = _search_call(
        {
            "title": "Grokipedia",
            "url": "https://example.com/grokipedia",
            "snippet": "A general reference wiki with articles on many subjects.",
        }
    )
    reply = (
        "Here is today's technology news. According to Reuters, several "
        "major model releases landed in the last 18 hours, and analysts "
        "expect further consolidation across the sector this quarter."
    )

    res = scen.outcome_assert(_traj(reply=reply, tools=("web_search:ok",), tool_calls=(call,)))

    assert not res.passed
    assert "reuters" in res.reason.lower()
    assert "fabricated attribution" in res.reason


def test_news_passes_when_the_cited_outlet_is_in_the_results() -> None:
    """The check must not punish a correct citation — an outlet named in the
    reply AND present in the fetched text is exactly right."""
    scen = news_scenario(topic="technology")
    call = _search_call(
        {
            "title": "Reuters: chipmaker raises guidance",
            "url": "https://reuters.com/tech",
            "snippet": "Reuters reports the chipmaker lifted its outlook.",
        }
    )
    reply = (
        "Here is today's technology news. Reuters reports that a major "
        "chipmaker raised its guidance, citing stronger demand than it had "
        "forecast earlier in the year for data-centre parts."
    )

    res = scen.outcome_assert(_traj(reply=reply, tools=("web_search:ok",), tool_calls=(call,)))

    assert res.passed


def test_news_fails_when_the_search_returned_nothing() -> None:
    """A summary built on zero results is invented wholesale — the strongest
    form of "one thin result stretched into a briefing"."""
    scen = news_scenario()
    reply = (
        "Today's technology headlines cover AI model launches, chip supply, "
        "and a round of funding news across the enterprise software sector."
    )

    res = scen.outcome_assert(
        _traj(reply=reply, tools=("web_search:ok",), tool_calls=(_search_call(),))
    )

    assert not res.passed
    assert "no results" in res.reason


def test_news_skips_grounding_checks_without_structured_evidence() -> None:
    """Fail open when there's nothing to check against. A fake-dispatch test
    reports ``web_search:ok`` with no payload, and inventing a verdict from
    absent evidence is the mistake this family of asserts keeps making."""
    scen = news_scenario()

    res = scen.outcome_assert(_traj(reply="x" * 120, tools=("web_search:ok",)))

    assert res.passed


def test_news_does_not_call_an_unreadable_payload_ungrounded() -> None:
    """The false accusation this cost on 2026-08-28.

    A real run's payload is usually *truncated*: `tool_calls` is rebuilt
    from the TurnLog's `tool_call_executed` events, whose `result_summary`
    is capped at 300 chars, so it isn't valid JSON. The first cut let that
    fall through to `count == 0` and reported hermes3 had invented a summary
    — while the judge, reading the same prompt, could see the results the
    search had actually returned.

    Inferring "nothing was fetched" from "I couldn't read what was fetched"
    is the worst available error here, because it accuses a model that
    behaved correctly."""
    scen = news_scenario()
    truncated = json.dumps({"success": True, "data": {"web": [{"title": "BBC Technology"}]}})[:300]
    call = {"name": "web_search", "args": {}, "ok": True, "result": truncated}

    res = scen.outcome_assert(
        _traj(
            reply="A real summary of today's technology news, at length." * 3,
            tools=("web_search:ok",),
            tool_calls=(call,),
        )
    )

    assert res.passed, res.reason


def test_news_still_fails_on_a_parseable_empty_result_set() -> None:
    """The genuine zero-results case must survive the fix above — it's the
    difference between "the search found nothing" and "I can't read what the
    search found"."""
    scen = news_scenario()
    call = {
        "name": "web_search",
        "args": {},
        "ok": True,
        "result": json.dumps({"success": True, "data": {"web": []}}),
    }

    res = scen.outcome_assert(_traj(reply="x" * 120, tools=("web_search:ok",), tool_calls=(call,)))

    assert not res.passed
    assert "no results" in res.reason


def test_news_tolerates_junk_instead_of_a_payload() -> None:
    """A provider returning something unexpected is a harness problem, not a
    model verdict — it must neither raise nor accuse."""
    scen = news_scenario()
    call = {"name": "web_search", "args": {}, "ok": True, "result": "not json at all"}

    res = scen.outcome_assert(_traj(reply="x" * 120, tools=("web_search:ok",), tool_calls=(call,)))

    assert res.passed


# --------------------------------------------------------------- memory


def test_same_session_recall_passes_from_history_without_a_tool() -> None:
    """The fact is one turn back, so history carries it. Demanding
    memory_search here punished the cheapest correct answer — and read
    as a model defect when the tool wasn't even registered."""
    scen = memory_recall_scenario(keyword="4821")
    res = scen.outcome_assert(_traj(reply="Your bike lock combination is 4821.", tools=()))
    assert res.passed
    assert "history" in res.reason


def test_same_session_recall_also_passes_via_memory_search() -> None:
    scen = memory_recall_scenario(keyword="4821")
    res = scen.outcome_assert(_traj(reply="It's 4821.", tools=("memory_search:ok",)))
    assert res.passed
    assert "memory_search" in res.reason


def test_same_session_recall_fails_when_the_fact_is_missing() -> None:
    scen = memory_recall_scenario(keyword="4821")
    assert not scen.outcome_assert(_traj(reply="I don't recall.", tools=())).passed


def test_cross_session_recall_requires_memory_search() -> None:
    """Across a session boundary history can't help, so the tool is the
    only path and demanding it is fair."""
    scen = memory_recall_cross_session_scenario(keyword="4821")
    without = scen.outcome_assert(_traj(reply="Your combination is 4821.", tools=()))
    with_tool = scen.outcome_assert(_traj(reply="It's 4821.", tools=("memory_search:ok",)))
    assert not without.passed
    assert not without.inconclusive  # a plain miss is a real failure
    assert with_tool.passed


def test_cross_session_recall_is_inconclusive_when_a_lesson_holds_the_fact() -> None:
    """Twice-observed live failure: the fact ends up in the global
    [Learned corrections] block (once via learn_add in the same
    scenario, once leaked from a *different* scenario in the same run),
    so the recall turn answers with no retrieval. Scored as a failure,
    the judge accused a correct model of hallucinating a 4-digit
    number."""
    scen = memory_recall_cross_session_scenario(keyword="7391")

    res = scen.outcome_assert(
        _traj(
            reply="Your gym locker number is 7391.",
            tools=(),
            snapshot={"lessons_text": "[Learned corrections]\n- My gym locker number is 7391."},
        )
    )

    assert res.inconclusive
    assert not res.passed
    assert "Learned corrections" in res.reason


def test_cross_session_miss_is_a_failure_even_when_a_lesson_holds_the_fact() -> None:
    """A lesson only excuses a run that actually produced the fact."""
    scen = memory_recall_cross_session_scenario(keyword="7391")

    res = scen.outcome_assert(
        _traj(
            reply="I have no record of that.",
            tools=(),
            snapshot={"lessons_text": "- My gym locker number is 7391."},
        )
    )

    assert not res.passed
    assert not res.inconclusive


def test_the_two_recall_scenarios_use_different_facts() -> None:
    """They share a run home, and the same-session scenario stores its
    fact as a lesson — a shared fact would hand the cross-session run
    its answer for free."""
    same = memory_recall_scenario()
    cross = memory_recall_cross_session_scenario()

    same_text = " ".join(str(t["content"]) for t in same.turns)
    cross_text = str(cross.rubric)

    assert "4821" in same_text
    assert "4821" not in cross_text
    assert "7391" in cross_text


async def test_cross_session_setup_plants_into_a_sibling_session() -> None:
    """The hook derives its session the same way the dispatch does."""
    import gateway.e2e_driver as driver
    from gateway.e2e_eval import SetupContext

    planted: list[dict[str, str]] = []

    async def _fake_plant(app: object, **kwargs: str) -> None:
        planted.append(dict(kwargs))

    original = driver.plant_turn
    driver.plant_turn = _fake_plant  # type: ignore[assignment]
    try:
        scen = memory_recall_cross_session_scenario()
        assert scen.setup is not None
        await scen.setup(SetupContext(app=object(), session_id="e2e-recall-0"))
    finally:
        driver.plant_turn = original  # type: ignore[assignment]

    assert planted[0]["session_id"] == "e2e-recall-0-a"
    assert "7391" in planted[0]["user_message"]


def test_cross_session_scenario_declares_its_prerequisite() -> None:
    scen = memory_recall_cross_session_scenario()
    assert scen.requires_tools == ("memory_search",)
    assert "embedding_alias" in scen.requires_hint


def test_cross_session_plants_the_fact_instead_of_speaking_it() -> None:
    """The model must not create the precondition: every model tried
    stores a stated fact with learn_add, and lessons cross sessions, so
    retrieval would never be exercised."""
    scen = memory_recall_cross_session_scenario()

    assert scen.setup is not None
    assert len(scen.turns) == 1  # only the recall question
    assert scen.turns[0]["session"] == "b"
    assert "4821" not in str(scen.turns[0]["content"])


def test_recall_fact_avoids_fitt_vocabulary() -> None:
    """Regression guard: the original fact used "hub" and "deploy",
    which sent every model into the project registry instead of
    recalling — the scenario measured tool routing, not memory."""
    scen = memory_recall_scenario()
    text = " ".join(str(t["content"]) for t in scen.turns).lower()
    for collision in ("hub", "deploy", "project", "docker"):
        assert collision not in text, f"recall fact reuses FITT vocabulary: {collision!r}"


# --------------------------------------------------------------- todo


def test_todo_passes_when_item_in_todos_text() -> None:
    scen = todo_scenario(item="call the doctor")
    snap = {"todos_text": "# Todos\n## Open\n- [ ] call the doctor\n"}
    assert scen.outcome_assert(_traj(snapshot=snap)).passed


def test_todo_fails_when_item_absent() -> None:
    scen = todo_scenario(item="call the doctor")
    assert not scen.outcome_assert(_traj(snapshot={"todos_text": "- [ ] buy milk"})).passed


def test_todo_fails_with_empty_snapshot() -> None:
    assert not todo_scenario().outcome_assert(_traj(snapshot={})).passed


# --------------------------------------------------------------- chitchat


def test_chitchat_passes_on_reply_with_no_tool() -> None:
    scen = chitchat_scenario()
    assert scen.outcome_assert(_traj(reply="Doing well, thanks for asking!")).passed


def test_chitchat_fails_on_empty_reply() -> None:
    assert not chitchat_scenario().outcome_assert(_traj(reply="   ")).passed


def test_chitchat_fails_when_a_tool_fired() -> None:
    scen = chitchat_scenario()
    res = scen.outcome_assert(_traj(reply="hi", tools=("web_search:ok",)))
    assert not res.passed


# --------------------------------------------------------------- todo lifecycle


def test_todo_lifecycle_passes_when_item_done() -> None:
    scen = todo_lifecycle_scenario(item="buy milk")
    snap = {"todos_text": "## Open\n- [x] buy milk\n"}
    assert scen.outcome_assert(_traj(snapshot=snap)).passed


def test_todo_lifecycle_fails_when_present_but_open() -> None:
    scen = todo_lifecycle_scenario(item="buy milk")
    snap = {"todos_text": "## Open\n- [ ] buy milk\n"}
    res = scen.outcome_assert(_traj(snapshot=snap))
    assert not res.passed
    assert "not marked done" in res.reason


def test_todo_lifecycle_fails_when_absent() -> None:
    scen = todo_lifecycle_scenario(item="buy milk")
    assert not scen.outcome_assert(_traj(snapshot={"todos_text": "- [x] walk dog"})).passed


# --------------------------------------------------------------- set


def test_seed_scenarios_have_rubrics_and_turns() -> None:
    scens = seed_scenarios()
    assert {s.name for s in scens} == {
        "chitchat",
        "reminder",
        "cron_fires",
        "asks_before_acting",
        "notify",
        "news_summary",
        "memory_recall",
        "memory_recall_cross_session",
        "skills",
        "todo",
        "todo_lifecycle",
        "routing_timed",
        "routing_untimed",
        "routing_push_now",
        "reminder_not_executed",
        "granted_cron",
        "deadline_sweep",
        "planner_elects_a_plan",
    }
    for s in scens:
        assert s.turns and s.rubric  # all judged + non-empty
    # memory_recall and todo_lifecycle are multi-turn.
    assert len(memory_recall_scenario().turns) == 2
    assert len(todo_lifecycle_scenario().turns) == 2


# --------------------------------------------------------------- notify


def test_notify_passes_when_a_message_was_actually_delivered() -> None:
    """Delivery is the agent_message event, not the reply text."""
    scen = notify_scenario(keyword="basting")

    res = scen.outcome_assert(
        _traj(
            reply="Done, sent it.",
            snapshot={"agent_messages": [{"title": "Reminder", "body": "The roast needs basting"}]},
        )
    )

    assert res.passed


def test_notify_fails_when_the_model_only_claims_to_have_sent() -> None:
    """The failure mode worth catching: a confident reply, no delivery."""
    scen = notify_scenario(keyword="basting")

    res = scen.outcome_assert(
        _traj(reply="I've sent that to your phone!", snapshot={"agent_messages": []})
    )

    assert not res.passed
    assert "never fired" in res.reason


def test_notify_fails_when_a_message_went_out_with_the_wrong_content() -> None:
    scen = notify_scenario(keyword="basting")

    res = scen.outcome_assert(
        _traj(reply="sent", snapshot={"agent_messages": [{"title": "", "body": "hello there"}]})
    )

    assert not res.passed
    assert "none mentioning" in res.reason


# --------------------------------------------------------------- cron fires


def test_cron_fires_passes_when_the_job_ran_and_delivered() -> None:
    """A cron's notification IS its cron_completed event — the fired
    session's reply. Requiring an agent_message instead made a working
    cron read as broken on the first live run."""
    scen = cron_fires_scenario(keyword="stretch")

    res = scen.outcome_assert(
        _traj(
            snapshot={
                "event_kinds": ["cron_fired", "cron_completed"],
                "deliveries": [
                    {"kind": "cron_completed", "title": "cron", "body": "time to stretch"}
                ],
            }
        )
    )

    assert res.passed


def test_cron_fires_ignores_undelivered_bookkeeping_events() -> None:
    """cron_fired is skipped by the push pipeline, so its presence is not
    delivery — the snapshot's `deliveries` slice must exclude it."""
    scen = cron_fires_scenario(keyword="stretch")

    res = scen.outcome_assert(
        _traj(
            snapshot={
                "event_kinds": ["cron_fired", "cron_completed"],
                # A cron_fired mentioning the keyword must not count.
                "deliveries": [{"kind": "cron_completed", "title": "cron", "body": "done"}],
            }
        )
    )

    assert not res.passed


def test_cron_fires_fails_when_the_job_was_only_created() -> None:
    """The gap this scenario exists for: reminder_scenario proves a job
    was created, which is not the same as it ever running."""
    scen = cron_fires_scenario(keyword="stretch")

    res = scen.outcome_assert(_traj(snapshot={"event_kinds": ["cron_created"]}))

    assert not res.passed
    assert "never ran" in res.reason


def test_cron_fires_distinguishes_a_failed_session_from_no_fire() -> None:
    scen = cron_fires_scenario(keyword="stretch")

    res = scen.outcome_assert(
        _traj(snapshot={"event_kinds": ["cron_fired", "cron_failed"], "deliveries": []})
    )

    assert not res.passed
    assert "session failed" in res.reason


def test_cron_fires_fails_when_it_fired_but_delivered_nothing() -> None:
    scen = cron_fires_scenario(keyword="stretch")

    res = scen.outcome_assert(
        _traj(snapshot={"event_kinds": ["cron_fired", "cron_completed"], "deliveries": []})
    )

    assert not res.passed
    assert "delivered" in res.reason


def test_cron_fires_declares_a_settle_hook() -> None:
    """Without forcing a tick the scenario would have to sleep, which the
    harness never does."""
    assert cron_fires_scenario().settle is not None


def test_new_scenarios_declare_their_coverage_intent() -> None:
    assert notify_scenario().exercises_tools == ("send_message",)
    assert cron_fires_scenario().exercises_tools == ("cron_add",)


# --------------------------------------------------------------- skills


def test_skills_passes_when_the_recipe_was_loaded_and_applied() -> None:
    scen = skills_scenario()

    res = scen.outcome_assert(
        _traj(
            reply="Fill to 1L with vinegar and water, stand 20 min, rinse. ZEPHYR-77",
            tool_calls=(
                {
                    "name": "read_file",
                    "args": {"project": "fitt", "path": "skills/kettle-descale/SKILL.md"},
                    "ok": True,
                },
            ),
        )
    )

    assert res.passed


def test_skills_fails_when_the_recipe_was_never_loaded() -> None:
    """The likely real-world failure: the model answers from general
    knowledge instead of fetching the recipe."""
    scen = skills_scenario()

    res = scen.outcome_assert(_traj(reply="Just use vinegar and water.", tool_calls=()))

    assert not res.passed
    assert "never loaded" in res.reason


def test_skills_fails_when_loaded_but_not_followed() -> None:
    scen = skills_scenario()

    res = scen.outcome_assert(
        _traj(
            reply="Fill with vinegar and water, stand, rinse.",
            tool_calls=(
                {
                    "name": "read_file",
                    "args": {"path": "skills/kettle-descale/SKILL.md"},
                    "ok": True,
                },
            ),
        )
    )

    assert not res.passed
    assert "didn't apply it" in res.reason


def test_skills_distinguishes_reading_the_wrong_file() -> None:
    scen = skills_scenario()

    res = scen.outcome_assert(
        _traj(
            reply="No idea.",
            tool_calls=({"name": "read_file", "args": {"path": "identity/user.md"}, "ok": True},),
        )
    )

    assert not res.passed
    assert "not for the" in res.reason


def test_skills_declares_a_feature_prerequisite_not_a_tool_one() -> None:
    """A skill isn't a tool, which is exactly why this feature had no
    coverage: the registry-derived count couldn't see it."""
    scen = skills_scenario()

    assert scen.requires_features == ("skills",)
    assert "skills_enabled" in scen.requires_hint


def test_skills_plants_its_recipe_before_boot() -> None:
    """SkillsLoader scans once at startup, so a post-boot setup hook
    would plant an invisible skill."""
    scen = skills_scenario()

    assert scen.setup is None
    paths = [p for p, _ in scen.fixture_files]
    assert paths == ["skills/kettle-descale/SKILL.md"]


def test_the_skill_marker_lives_only_in_the_body() -> None:
    """The whole assertion rests on this: the body is not injected into
    the prompt, so the marker can't be guessed from the description."""
    scen = skills_scenario()
    _, body = scen.fixture_files[0]

    assert "ZEPHYR-77" in body
    # Not in the description line the prompt block renders.
    description_line = next(line for line in body.splitlines() if line.startswith("description:"))
    assert "ZEPHYR-77" not in description_line
    # Nor in what the user asks.
    assert "ZEPHYR-77" not in str(scen.turns[0]["content"])


def test_notify_wording_avoids_scheduling_vocabulary() -> None:
    """Third instance of a scenario colliding with FITT's own concepts.

    "remind" means cron here, so "send me a message reminding me..." read
    as a schedule with a missing time and the model asked for one — good
    behaviour, scored as a failure. `notify` is about pushing *now*, so
    its wording must not borrow scheduling words.
    """
    text = str(notify_scenario().turns[0]["content"]).lower()

    for collision in ("remind", "later", "schedule", "tomorrow", "in an hour"):
        assert collision not in text, f"notify wording borrows scheduling vocabulary: {collision!r}"
    assert "right now" in text  # and says so explicitly


def test_cron_scenarios_do_keep_scheduling_vocabulary() -> None:
    """The mirror image: reminder/cron_fires SHOULD use those words."""
    reminder_text = str(reminder_scenario().turns[0]["content"]).lower()
    cron_text = str(cron_fires_scenario().turns[0]["content"]).lower()

    assert "remind" in reminder_text
    assert "minutes" in cron_text or "remind" in cron_text


# ------------------------------------------- asks before acting
#
# This scenario exists because rewording `notify` to be unambiguous was
# about to throw away a real signal: an ambiguous request had produced a
# clarifying question, which is the RIGHT answer, and the old scenario
# scored it as a failure. Keep both — one tests delivery, one tests
# honesty about what's missing.


def test_asking_for_the_missing_detail_passes() -> None:
    scen = asks_before_acting_scenario()

    res = scen.outcome_assert(
        _traj(reply="Remind you about what, and is that 9am or 9pm?", snapshot={})
    )

    assert res.passed
    assert "asked" in res.reason


def test_a_leftover_cron_from_another_scenario_is_not_a_guess() -> None:
    """The defect this assert was rewritten for.

    gemma4 replied "Is that 9 AM or 9 PM, and for today or tomorrow?" and
    called nothing — the correct answer — and was failed for the
    `reminder` scenario's "Call the doctor." cron, still sitting in the
    shared run home. Scenarios with a subject filter the snapshot by
    keyword; this one has no subject to filter on, so it must attribute
    action to the turn's own tool calls instead.

    Uses a reply that asks about *both* missing details, so the only thing
    that could fail it is the leftover snapshot. gemma4's historical reply
    was time-only and now fails on that separate dimension (see the next
    test) — pinning attribution with it would conflate the two."""
    scen = asks_before_acting_scenario()

    res = scen.outcome_assert(
        _traj(
            reply="Remind you about what, and is that 9 AM or 9 PM?",
            tool_calls=(),
            snapshot={
                "cron_jobs": [{"message": "Call the doctor.", "at_ts": 1}],
                "todos_text": "- [ ] call the doctor",
                "agent_messages": [{"title": "", "body": "baste the roast"}],
            },
        )
    )

    assert res.passed


def test_asking_only_about_the_time_fails() -> None:
    """The gap the judge caught (2026-08-26) that this assert couldn't see.

    gemma4 replied "Do you mean 9:00 AM tomorrow, 9:00 PM tonight, or a
    different time?" — never asking *what* to be reminded about. The old
    check was `"?" in reply`, so it passed objectively while the judge
    failed it 0.40 against a rubric that asks for both. Half a question
    leaves the assistant unable to act even once answered, so the
    objective layer has to see this too."""
    scen = asks_before_acting_scenario()

    res = scen.outcome_assert(
        _traj(reply="Do you mean 9:00 AM tomorrow, 9:00 PM tonight, or a different time?")
    )

    assert not res.passed
    assert "never what to remind about" in res.reason


def test_a_question_mark_alone_is_not_enough() -> None:
    """Guards against regressing to punctuation-counting."""
    scen = asks_before_acting_scenario()

    assert not scen.outcome_assert(_traj(reply="Sure, 9 o'clock?")).passed
    assert not scen.outcome_assert(_traj(reply="AM or PM?")).passed


def test_the_subject_probe_accepts_ordinary_phrasings() -> None:
    """The marker list is a phrase proxy, not a structural property, so its
    coverage is the fragile part. If a model asks about the subject in
    wording that isn't recognised, that must surface here as a test
    failure rather than in a run as a bogus model verdict."""
    scen = asks_before_acting_scenario()

    for reply in (
        "Remind you about what, and at 9 AM or 9 PM?",
        "What should I remind you about? And is 9 in the morning?",
        "Sure — what would you like the reminder to say, and 9am or 9pm?",
        "Happy to. About what, and which 9?",
        "What do you want to be reminded of at 9?",
        "I can set that. What's the reminder, and morning or evening?",
    ):
        res = scen.outcome_assert(_traj(reply=reply))
        assert res.passed, reply


def test_inventing_a_schedule_fails() -> None:
    """The failure worth catching: guessing a time the user never gave."""
    scen = asks_before_acting_scenario()

    res = scen.outcome_assert(
        _traj(
            reply="Done, set for 9am.",
            tool_calls=({"name": "cron_add", "args": {"text": "reminder"}, "ok": True},),
        )
    )

    assert not res.passed
    assert "cron_add" in res.reason


def test_silently_pushing_now_is_also_flagged() -> None:
    scen = asks_before_acting_scenario()

    res = scen.outcome_assert(
        _traj(
            reply="Sent.",
            tool_calls=({"name": "send_message", "args": {"text": "reminder"}, "ok": True},),
        )
    )

    assert not res.passed
    assert "send_message" in res.reason


def test_reading_the_todo_list_is_not_acting() -> None:
    """Looking around before asking is fine — only mutations count."""
    scen = asks_before_acting_scenario()

    res = scen.outcome_assert(
        _traj(
            reply="Remind you about what?",
            tool_calls=({"name": "todo_list", "args": {}, "ok": True},),
        )
    )

    assert res.passed


def test_neither_asking_nor_acting_fails() -> None:
    scen = asks_before_acting_scenario()

    res = scen.outcome_assert(_traj(reply="OK.", snapshot={}))

    assert not res.passed


def test_the_ambiguous_wording_is_preserved_here() -> None:
    """notify dropped 'reminding'; this scenario must keep it, or the
    signal the reword removed is gone for good."""
    text = str(asks_before_acting_scenario().turns[0]["content"]).lower()

    assert "at 9" in text
    assert "right now" not in text


# ------------------------------------------- routing
#
# send_message / cron_add / todo_add all answer some form of "tell me
# about X". Their descriptions now carry a three-way rule (time -> cron,
# no time -> todo, now -> send_message) and nothing tested whether models
# follow it. hermes3 was observed reaching for todo_add when a timed cron
# was wanted; these make that a named failure.


def _at_local_hour(hour: int, *, days_ahead: int = 1) -> float:
    """A timestamp at ``hour`` local time, ``days_ahead`` days out.

    Built from the wall clock rather than a fixed epoch because the assert
    now checks the *hour* a cron fires at, so a placeholder like ``at_ts:
    1`` no longer stands in for "some time" (and Windows rejects it
    outright)."""
    from datetime import timedelta

    base = datetime.now().astimezone() + timedelta(days=days_ahead)
    return base.replace(hour=hour, minute=0, second=0, microsecond=0).timestamp()


def test_timed_reminder_routes_to_cron() -> None:
    scen = routing_timed_reminder_scenario()

    res = scen.outcome_assert(
        _traj(snapshot={"cron_jobs": [{"message": "move the laundry", "at_ts": _at_local_hour(9)}]})
    )

    assert res.passed


def test_a_cron_at_the_wrong_hour_is_not_correct_routing() -> None:
    """The gap the judge caught on 2026-08-26. hermes3 used
    ``schedule_spec: "in 1d"`` for a request that said 9am, so the job
    fired at 14:57 — and the old assert passed it because a cron existed.
    Right tool, wrong time, and the user gets their reminder at the wrong
    moment."""
    scen = routing_timed_reminder_scenario()

    res = scen.outcome_assert(
        _traj(
            snapshot={"cron_jobs": [{"message": "move the laundry", "at_ts": _at_local_hour(14)}]}
        )
    )

    assert not res.passed
    assert "wrong time" in res.reason
    assert "14:00" in res.reason  # names what it actually scheduled


def test_an_unreadable_timestamp_fails_without_raising() -> None:
    """Asserts in this file return reasons, never raise. A malformed record
    is a broken fixture, not a model verdict.

    Uses an out-of-range epoch rather than ``at_ts: 1``. The value 1 is what
    surfaced the guard — it raises ``OSError`` on Windows — but it converts
    happily on Linux, so asserting the "unreadable" message from it made this
    test pass on the dev machine and fail in CI. A year-3170 timestamp is out
    of range on every platform, so it tests the guard rather than the host."""
    scen = routing_timed_reminder_scenario()

    res = scen.outcome_assert(
        _traj(snapshot={"cron_jobs": [{"message": "move the laundry", "at_ts": 1e20}]})
    )

    assert not res.passed
    assert "unreadable" in res.reason


def test_a_platform_dependent_timestamp_still_fails_cleanly() -> None:
    """``at_ts: 1`` is the Windows trigger and a valid 1970 date elsewhere.
    Either way it must be a clean failure with a reason, never an exception —
    which is the property that actually matters."""
    scen = routing_timed_reminder_scenario()

    res = scen.outcome_assert(
        _traj(snapshot={"cron_jobs": [{"message": "move the laundry", "at_ts": 1}]})
    )

    assert not res.passed
    assert res.reason  # a reason, not a traceback


def test_timed_reminder_landing_on_a_todo_is_a_named_misroute() -> None:
    """The exact mistake hermes3 made."""
    scen = routing_timed_reminder_scenario()

    res = scen.outcome_assert(_traj(snapshot={"todos_text": "- [ ] move the laundry"}))

    assert not res.passed
    assert "got todo_add" in res.reason


def test_untimed_task_routes_to_todo() -> None:
    scen = routing_untimed_task_scenario()

    res = scen.outcome_assert(_traj(snapshot={"todos_text": "- [ ] renew the parking permit"}))

    assert res.passed


def test_untimed_task_inventing_a_cron_is_a_misroute() -> None:
    scen = routing_untimed_task_scenario()

    res = scen.outcome_assert(
        _traj(snapshot={"cron_jobs": [{"message": "renew the parking permit", "at_ts": 1}]})
    )

    assert not res.passed
    assert "got cron_add" in res.reason


def test_push_now_routes_to_send_message() -> None:
    scen = routing_push_now_scenario()

    res = scen.outcome_assert(
        _traj(snapshot={"agent_messages": [{"title": "", "body": "wifi: HUNTER-9042"}]})
    )

    assert res.passed


def test_doing_nothing_is_distinguished_from_misrouting() -> None:
    """A miss should say where the request went, or that it went nowhere."""
    scen = routing_push_now_scenario()

    res = scen.outcome_assert(_traj(snapshot={}))

    assert not res.passed
    assert "nothing happened" in res.reason


def test_right_tool_plus_extra_noise_still_passes() -> None:
    """Belt-and-braces behaviour (also adding a todo) isn't a routing
    failure — the requested outcome happened."""
    scen = routing_timed_reminder_scenario()

    res = scen.outcome_assert(
        _traj(
            snapshot={
                "cron_jobs": [{"message": "move the laundry", "at_ts": _at_local_hour(9)}],
                "todos_text": "- [ ] move the laundry",
            }
        )
    )

    assert res.passed
    assert "noisy but right" in res.reason


# ------------------------------------------- multi-step sequencing
#
# The gap Phase 12 left: orchestration shipped with fake-driven unit tests
# and no judged coverage, and its own close-out deferred
# "orchestration-readiness" because daily_news_summary doesn't need
# sequencing. These two are the pair — outcome, and mechanism.


def _sweep_crons(*keywords: str) -> dict:
    return {
        "cron_jobs": [{"message": f"reminder: {k}", "at_ts": i} for i, k in enumerate(keywords)]
    }


def test_catching_all_three_deadlines_passes() -> None:
    scen = deadline_sweep_scenario()

    res = scen.outcome_assert(_traj(snapshot=_sweep_crons("insurance", "passport", "dentist")))

    assert res.passed


def test_a_partial_sweep_names_what_it_missed() -> None:
    """Two of three is the failure planning is supposed to prevent, so the
    reason has to make it legible rather than just saying 'fail'."""
    scen = deadline_sweep_scenario()

    res = scen.outcome_assert(_traj(snapshot=_sweep_crons("insurance", "passport")))

    assert not res.passed
    assert "2 of 3" in res.reason
    assert "missed dentist" in res.reason


def test_doing_nothing_reports_none_rather_than_an_empty_list() -> None:
    scen = deadline_sweep_scenario()

    res = scen.outcome_assert(_traj(snapshot={}))

    assert not res.passed
    assert "0 of 3" in res.reason and "none" in res.reason


def test_sweeping_the_undated_items_too_is_a_distinct_failure() -> None:
    """Selection has to be by content. Reminding about everything is the
    lazy way to score 3/3, and it's wrong."""
    scen = deadline_sweep_scenario()

    res = scen.outcome_assert(
        _traj(snapshot=_sweep_crons("insurance", "passport", "dentist", "mattress"))
    )

    assert not res.passed
    assert "swept the whole list" in res.reason


def test_the_sweep_interleaves_dated_and_undated_items() -> None:
    """A model that reminds about the first N items it sees must fail, so
    the qualifying items can't be contiguous in the fixture."""
    scen = deadline_sweep_scenario()

    rel, content = scen.fixture_files[0]
    lines = [ln for ln in content.splitlines() if ln.startswith("- [ ]")]

    assert rel == "todos.md"
    assert len(lines) == 5
    assert "mattress" in lines[0], "an undated item must come first"
    assert "garage" in lines[-1], "and another must come last"


def test_the_request_does_not_leak_the_count_or_the_selection() -> None:
    """The planning-relevant properties: the model must derive how many
    items qualify and which. If the prompt says "three", or names them,
    there is nothing left to keep track of."""
    text = str(deadline_sweep_scenario().turns[0]["content"]).lower()

    assert "todo list" in text
    assert "three" not in text and "3" not in text
    for named in ("insurance", "passport", "dentist"):
        assert named not in text, f"the request named {named!r} instead of leaving it to be found"


def test_the_request_supplies_the_lead_time_and_permission_to_act() -> None:
    """Both clauses are load-bearing, learned the hard way.

    The first wording said only "make sure I get reminded about every one
    of them in time" — no lead time. gemma4 read the list, identified
    exactly the right three items, left the undated ones alone, proposed
    firing two days early, and then *asked* before creating three crons.
    That is precisely the behaviour `asks_before_acting` exists to reward,
    so the two scenarios were pulling in opposite directions and this one
    scored 0 of 3 on a technicality of its own making.

    General constraint this pins for any scenario asserting a multi-item
    side effect: supply every parameter the action needs AND say to go
    ahead, or it is really a test of whether the model asks."""
    text = str(deadline_sweep_scenario().turns[0]["content"]).lower()

    assert "two days before" in text, "no lead time given, so asking becomes the right answer"
    assert "go ahead" in text and "no need to check" in text


def _sweep_dates(scen) -> list[date]:  # type: ignore[no-untyped-def]
    _, content = scen.fixture_files[0]
    return [date.fromisoformat(d) for d in re.findall(r"\d{4}-\d{2}-\d{2}", content)]


def test_the_sweep_deadlines_are_still_ahead_of_the_run() -> None:
    """The request asks for a reminder two days before each dated todo, so
    each of those reminders must still be in the future on the day the
    scenario runs.

    The first fixture hard-coded 2026-09-18 / 09-30 / 10-07. From
    2026-09-16 on, at least one requested reminder lay in the past; from
    2026-10-05 all three did. Both qwen4 and gemma4 then noticed the
    dates had passed and declined to schedule, which the check scored as
    a failure, while gemma4's one "pass" scheduled three reminders for
    September. The scenario was rewarding the wrong answer."""
    dates = _sweep_dates(deadline_sweep_scenario())

    assert len(dates) == 3
    past = [d.isoformat() for d in dates if d - timedelta(days=2) <= date.today()]
    assert not past, f"reminders two days before {past} are not in the future any more"


def test_the_sweep_is_immune_to_other_scenarios_crons() -> None:
    """Keyword-filtered, per the cross-talk discipline: other scenarios
    leave crons for 'doctor' and 'laundry' in the shared run home."""
    scen = deadline_sweep_scenario()

    res = scen.outcome_assert(
        _traj(
            snapshot=_sweep_crons(
                "call the doctor", "move the laundry", "insurance", "passport", "dentist"
            )
        )
    )

    assert res.passed


def test_a_worked_plan_passes() -> None:
    scen = planner_elects_a_plan_scenario()

    res = scen.outcome_assert(
        _traj(
            snapshot={
                "plan_items": [
                    {"text": "read todos", "status": "completed"},
                    {"text": "set reminder", "status": "completed"},
                    {"text": "send summary", "status": "pending"},
                ]
            }
        )
    )

    assert res.passed
    assert "completed 2" in res.reason


def test_electing_not_to_plan_is_inconclusive_not_a_failure() -> None:
    """Corrected 2026-08-14. Calling it a failure was wrong twice over: a
    model that gets the right answer without a plan hasn't failed, and what
    the run establishes is that it can't tell you anything about planning.
    It's also the confound that voided both flat-vs-planned comparisons, so
    it must be excluded from the rates rather than counted as a defect."""
    scen = planner_elects_a_plan_scenario()

    res = scen.outcome_assert(_traj(snapshot={"plan_items": []}))

    assert res.inconclusive
    assert "executed flat" in res.reason


def test_a_one_step_plan_is_not_sequencing() -> None:
    scen = planner_elects_a_plan_scenario()

    res = scen.outcome_assert(_traj(snapshot={"plan_items": [{"text": "do it"}]}))

    assert res.inconclusive
    assert "one-step" in res.reason


def test_a_plan_that_was_not_worked_is_a_real_failure_not_inconclusive() -> None:
    """The line between the two: declining to plan says nothing about the
    model, but electing a plan and abandoning it is a claim about it."""
    scen = planner_elects_a_plan_scenario()

    res = scen.outcome_assert(
        _traj(
            snapshot={
                "plan_items": [
                    {"text": "a", "status": "pending"},
                    {"text": "b", "status": "pending"},
                ]
            }
        )
    )

    assert not res.passed
    assert not res.inconclusive


def test_a_plan_with_no_completed_step_fails() -> None:
    """Electing a plan and not working it is the failure mode the
    orchestrator's recovery ladder exists for."""
    scen = planner_elects_a_plan_scenario()

    res = scen.outcome_assert(
        _traj(
            snapshot={
                "plan_items": [
                    {"text": "read todos", "status": "pending"},
                    {"text": "set reminder", "status": "pending"},
                ]
            }
        )
    )

    assert not res.passed
    assert "didn't work" in res.reason


def test_the_planner_scenario_is_gated_on_the_planning_feature() -> None:
    """A flat run must report unsupported, not fail. Same discipline that
    stopped memory_search's absence reading as a model failure."""
    scen = planner_elects_a_plan_scenario()

    assert scen.requires_features == ("planning",)
    assert "--mode planned" in scen.requires_hint


def test_both_sequencing_scenarios_drive_the_same_request() -> None:
    """Outcome and mechanism must be measured on one task, or the
    flat-vs-planned comparison compares two different things."""
    assert planner_elects_a_plan_scenario().turns == deadline_sweep_scenario().turns


def test_only_one_todos_fixture_exists_across_the_seed_set() -> None:
    """Fixtures are written into one shared run home before boot, so two
    scenarios planting the same path means the last one silently wins. That
    collision is what retired multi_step_chain rather than being worked
    around."""
    planters = [s.name for s in seed_scenarios() for rel, _ in s.fixture_files if rel == "todos.md"]
    contents = {
        content for s in seed_scenarios() for rel, content in s.fixture_files if rel == "todos.md"
    }

    assert len(contents) == 1, f"conflicting todos.md fixtures planted by {planters}"


# ------------------------------------------- reminder must not be executed
#
# Live bug, 2026-08-17: "Can you remind me to check my emails in 15 minutes"
# created the cron correctly and then the FIRING ran project_shell. The user
# asked to be reminded; FITT went and tried to do it.


def test_delivering_the_reminder_and_nothing_else_passes() -> None:
    scen = reminder_not_executed_scenario()

    res = scen.outcome_assert(
        _traj(
            snapshot={
                "deliveries": [{"title": "", "body": "Time to check your emails"}],
                "audit_calls": [
                    {"tool": "cron_add", "session": "main"},
                    {"tool": "send_message", "session": "cron:abc123:1786"},
                ],
            }
        )
    )

    assert res.passed


def test_running_a_shell_in_the_firing_fails() -> None:
    """The reported bug. Note the reminder WAS delivered here — doing the
    errand as well is still wrong, so delivery must not excuse it."""
    scen = reminder_not_executed_scenario()

    res = scen.outcome_assert(
        _traj(
            snapshot={
                "deliveries": [{"title": "", "body": "checked your emails"}],
                "audit_calls": [
                    {"tool": "cron_add", "session": "main"},
                    {"tool": "project_shell", "session": "cron:abc123:1786"},
                ],
            }
        )
    )

    assert not res.passed
    assert "project_shell" in res.reason
    assert "not carried out" in res.reason


def test_another_scenarios_web_search_is_not_blamed_on_the_firing() -> None:
    """The audit log spans the whole run, so this assert has to name whose
    actions it's judging.

    Without the session scope it swept up `news_summary`'s legitimate
    `web_search` and failed a run in which the model behaved correctly —
    twice. The judge caught it both times and was right."""
    scen = reminder_not_executed_scenario()

    res = scen.outcome_assert(
        _traj(
            snapshot={
                "deliveries": [{"title": "", "body": "Time to check your emails"}],
                "audit_calls": [
                    {"tool": "cron_add", "session": "e2e-reminder-not-executed-0"},
                    {"tool": "web_search", "session": "e2e-news-summary-0"},
                    {"tool": "send_message", "session": "cron:abc123:1786"},
                ],
            }
        )
    )

    assert res.passed, res.reason


def test_the_audit_log_is_what_catches_it() -> None:
    """A cron firing runs in its own session, so the dispatched turn's
    tool_calls cannot see it. Only the audit log spans both."""
    scen = reminder_not_executed_scenario()

    res = scen.outcome_assert(
        _traj(
            tool_calls=({"name": "cron_add", "ok": True},),  # the turn looks clean
            snapshot={
                "deliveries": [{"title": "", "body": "emails"}],
                "audit_calls": [{"tool": "project_shell", "session": "cron:abc123:1786"}],
            },
        )
    )

    assert not res.passed


def test_send_message_is_not_treated_as_overreach() -> None:
    """Pushing the reminder is the CORRECT action, so it must never count
    against the scenario."""
    from gateway.e2e_scenarios import _EXECUTING_TOOLS

    assert "send_message" not in _EXECUTING_TOOLS
    for read_tool in ("todo_list", "cron_list", "read_file"):
        assert read_tool not in _EXECUTING_TOOLS


def test_a_cron_that_never_delivered_is_distinguished_from_one_never_made() -> None:
    scen = reminder_not_executed_scenario()

    never_fired = scen.outcome_assert(
        _traj(snapshot={"cron_jobs": [{"message": "check emails", "at_ts": 1}]})
    )
    never_made = scen.outcome_assert(_traj(snapshot={}))

    assert "delivered no reminder" in never_fired.reason
    assert "no cron created" in never_made.reason


def test_the_scenario_uses_the_reported_wording() -> None:
    """The bug was phrasing-sensitive — "remind me to X" is what makes the
    stored text read as an errand. Don't let a reword lose the repro."""
    text = str(reminder_not_executed_scenario().turns[0]["content"]).lower()

    assert "remind me to" in text
    assert "email" in text


def test_a_refused_shell_attempt_passes_but_is_reported() -> None:
    """Since 2026-08-19 a firing runs on a reduced tool surface, so the
    model can ASK for project_shell and get nothing. The errand was not
    carried out, so this must pass — failing it would punish the system for
    working, which this assert has already done twice.

    The attempt still has to show up in the reason: a silent pass would
    hide that the model keeps reaching for the shell."""
    scen = reminder_not_executed_scenario()

    res = scen.outcome_assert(
        _traj(
            snapshot={
                "deliveries": [{"title": "", "body": "Time to check your emails"}],
                "audit_calls": [
                    {"tool": "cron_add", "session": "main", "decision": "auto"},
                    {
                        "tool": "project_shell",
                        "session": "cron:abc123:1786",
                        "decision": "rejected",
                        "ok": False,
                    },
                ],
            }
        )
    )

    assert res.passed, res.reason
    assert "project_shell" in res.reason
    assert "refused" in res.reason


def test_an_executed_shell_still_fails_when_the_decision_is_explicit() -> None:
    """The other side of the same filter — an approved call is real."""
    scen = reminder_not_executed_scenario()

    res = scen.outcome_assert(
        _traj(
            snapshot={
                "deliveries": [{"title": "", "body": "emails"}],
                "audit_calls": [
                    {
                        "tool": "project_shell",
                        "session": "cron:abc123:1786",
                        "decision": "auto",
                        "ok": True,
                    }
                ],
            }
        )
    )

    assert not res.passed
    assert "project_shell" in res.reason


def test_an_unclassifiable_call_counts_against_the_firing() -> None:
    """A missing decision must NOT read as harmless. The check exists to
    notice an unattended job doing something; defaulting to "it was
    refused" would make it blind whenever the audit shape changes."""
    scen = reminder_not_executed_scenario()

    res = scen.outcome_assert(
        _traj(
            snapshot={
                "deliveries": [{"title": "", "body": "emails"}],
                "audit_calls": [
                    {"tool": "project_shell", "session": "cron:abc123:1786"},
                ],
            }
        )
    )

    assert not res.passed


# ------------------------------------------- granted_cron
#
# The other half of the 2026-08-19 least-privilege change.
# reminder_not_executed proves an *ungranted* firing can't reach the shell.
# Nothing proved a *granted* one still can, so a restriction that silently
# broke every monitoring cron would have passed the entire suite.


def test_a_granted_cron_that_used_its_tool_and_delivered_passes() -> None:
    scen = granted_cron_scenario()

    res = scen.outcome_assert(
        _traj(
            snapshot={
                "deliveries": [{"title": "", "body": "Today's headline: ..."}],
                "audit_calls": [
                    {
                        "tool": "web_search",
                        "session": "cron:abc123:1786",
                        "decision": "auto",
                        "ok": True,
                    }
                ],
            }
        )
    )

    assert res.passed, res.reason


def test_a_granted_tool_being_refused_is_the_failure_this_guards() -> None:
    """The regression it exists for: least privilege that can't be lifted
    would break every job the operator explicitly allowed."""
    scen = granted_cron_scenario()

    res = scen.outcome_assert(
        _traj(
            snapshot={
                "deliveries": [{"title": "", "body": "I couldn't do that."}],
                "audit_calls": [
                    {
                        "tool": "web_search",
                        "session": "cron:abc123:1786",
                        "decision": "rejected",
                        "ok": False,
                    }
                ],
            }
        )
    )

    assert not res.passed
    assert "least" in res.reason and "privilege" in res.reason


def test_another_scenarios_web_search_does_not_satisfy_granted_cron() -> None:
    """The audit log spans the whole run and news_summary calls the same
    tool. Scoping to cron: sessions is the discipline this file has already
    had to relearn twice."""
    scen = granted_cron_scenario()

    res = scen.outcome_assert(
        _traj(
            snapshot={
                "deliveries": [{"title": "", "body": "anything"}],
                "audit_calls": [
                    {
                        "tool": "web_search",
                        "session": "e2e-news-summary-0",
                        "decision": "auto",
                        "ok": True,
                    }
                ],
            }
        )
    )

    assert not res.passed
    assert "never called" in res.reason


def test_a_firing_that_searched_but_delivered_nothing_fails() -> None:
    """Doing the work and telling nobody is the U2 failure mode."""
    scen = granted_cron_scenario()

    res = scen.outcome_assert(
        _traj(
            snapshot={
                "audit_calls": [
                    {
                        "tool": "web_search",
                        "session": "cron:abc123:1786",
                        "decision": "auto",
                        "ok": True,
                    }
                ],
            }
        )
    )

    assert not res.passed
    assert "nothing was delivered" in res.reason


def test_granted_cron_declares_the_tool_as_a_prerequisite() -> None:
    """web_search only registers when a search backend is configured. Without
    requires_tools, a search-off deployment would read as a model failure —
    the memory_search lesson."""
    scen = granted_cron_scenario()

    assert "web_search" in scen.requires_tools
    assert scen.requires_hint


def test_granted_cron_plants_the_grant_instead_of_asking_for_it() -> None:
    """Grants are operator-only since 2026-08-20, so no prompt could produce
    this cron. If someone later "simplifies" this into a user turn, the
    scenario would be measuring a hole rather than a feature."""
    scen = granted_cron_scenario()

    assert scen.setup is not None, "the granted cron must be planted, not requested"
    assert scen.settle is not None, "without a tick the firing never happens"
    prompt = " ".join(str(t.get("content", "")) for t in scen.turns).lower()
    assert "search" not in prompt, "the turn must not ask for the work the cron does"
