# FITT Backlog

Cross-cutting work that isn't owned by any phase spec - plus the one
thing that can't be derived: what to pick up next.

**Not** a tracker or a schedule. Per guiding Principle 9 (*live with it
before extending it*), items get picked when an evening goes that way,
not worked top to bottom. If it stops being a quick scan, prune it.

## What lives where

- **Phase work** -> `fitt tasks` rolls up every
  `.kiro/specs/*/tasks.md` (collapsing shipped/shelved phases via each
  spec's `**Status:**` line). The specs are the source of truth; don't
  copy their tasks here.
- **Big arcs** (Phase 8 compaction, 9 memory v1, 10 voice, 11 home
  assistant) -> [`FITT_ROADMAP.md`](FITT_ROADMAP.md).
- **Raw findings** -> [`docs/observed-issues.md`](docs/observed-issues.md).
  Items *graduate* from there into here when they turn from "noticed"
  into "worth doing."
- **This file** -> only items with no phase-spec home, plus the
  Now/Next/Later ordering.

**Lifecycle:** observed-issues (noticed) -> BACKLOG (worth doing) ->
spec (building) -> done.

## Now / Next / Later

The curated ordering - the judgment call a tool can't make for you.

**Now**
- **DONE 2026-08-26 — a turn that never completed can no longer pass a
  scenario.** `routing_push_now` scored objective=PASS while the turn
  re-sent nine times, hit the iteration cap, errored `tool_loop_exhausted`
  (HTTP 504) and delivered *no reply* — the report's own line read
  `tools: (none)` / `reply: (empty)`. The assert was satisfied by the
  iteration-0 side effect, and every end-state assert in the suite had that
  shape available to it: land the side effect early, blow up after, still
  pass. Now `incomplete_turn()` runs *before* the outcome assert in
  `run_scenario`, so it's one suite-wide precondition rather than 17 edits.

  **The verdict splits on cause, and my first framing of this entry had it
  wrong.** A model that fails to terminate is a *real* model result and
  counts against it (`scored`, in the denominator) — calling it
  inconclusive would have excluded it from the rates and hidden the very
  defect worth knowing. Only *infrastructure* failures stay excluded, per
  the multi-sample conventions on transient failures. The driver collapses
  both into `loop_status="upstream_error"` since it classifies by status
  code, so the discriminant is in `error`: 504 `tool_loop_exhausted` is the
  model, 503 `upstream_silent` is a timeout. A non-terminating turn is still
  judged, deliberately — the nine-repeat spiral was diagnosed by the judge,
  not by any assert.
  _(detail: [observed-issues 2026-08-26](docs/observed-issues.md))_
- **DONE 2026-08-27 — `routing_timed` now checks the time, not just the
  tool.** hermes3 called `cron_add` with `schedule_spec: "in 1d"` for
  "tomorrow at 9am" — firing at 14:57 — and passed, because the assert only
  cared that `cron_add` was the tool. Third instance this week of the
  objective layer checking a proxy instead of the property the rubric names
  (`asks_before_acting`'s `"?"`, `news_summary`'s `len > 80`).

  `_routing_assert` takes an optional `at_hour` and reports what was
  actually scheduled ("scheduled for Thu 14:57, not 09:00 — right tool,
  wrong time"), which is actionable where "wrong time" isn't. It reads the
  wall clock in the host's timezone, the same one
  `cron_tools._confirmation_hint` uses to tell the user when the job fires —
  if the assert and the confirmation disagreed about "9am", one of them
  would be lying and the test would be the wrong one to trust.

  Two things fell out. Existing fixtures used `at_ts: 1` as a placeholder
  for "some time", which no longer stands in once the hour matters — and
  raises `OSError` on Windows, so the assert now returns a reason for an
  unreadable timestamp instead of raising. And **the sibling `reminder`
  assert still has the original gap**: it checks a ~36h window, so "in 1d"
  would pass it too. Not fixed here because `reminder`'s rubric is about
  confirming a one-shot rather than hitting an exact hour, so tightening it
  is a judgement call rather than the same bug.
  _(detail: [observed-issues 2026-08-26](docs/observed-issues.md))_
- **The cron spec's anti-spam mitigation doesn't cover the failure path
  (operator's meshclaw experience, checked against the spec 2026-08-26).**
  Read the spec before touching this: notification dedup / rate-limiting is
  a deliberate **non-goal** in
  [`phase4.5-cron-events/requirements.md`](.kiro/specs/phase4.5-cron-events/requirements.md),
  and R2 already anticipated polling spam. The stated mitigation is *"rely on
  cron `silent: true` + agent judgement"*, with the agent proposing
  `silent: true` for intervals under ~10 minutes. That is a settled
  decision, not an oversight — don't re-derive it as a missing feature (I
  did; this entry is the correction).

  What the risk analysis never covered is a firing that **fails**. R2 asks
  "what if the user forgets `silent`?"; nobody asked "what if the job fails
  every time?" Both halves of the named mitigation are inapplicable there:

  - `job.silent` gates only `cron_completed`. `cron_failed` is emitted on all
    three failure paths with the error as its body, is **not** in the
    pusher's `_SKIP_KINDS`, and `_format_cron_failed` always returns
    non-empty — so it always delivers, `silent` or not.
  - "Agent judgement" cannot apply, because a firing that fails produces no
    agent reply to exercise judgement in.

  Lived cost: a per-minute monitor whose AWS auth expired (mwinit) pushed a
  failure notification every minute, indefinitely. FITT reproduces it. The
  user can't prompt their way out either — no job text fixes an expired
  credential. Note the irony that a *silent monitor* is the job most likely
  to poll per-minute, and so the most exposed.

  **DONE 2026-08-26**, as a narrow spec amendment rather than a reversal:
  the non-goal now carves out *identical consecutive failures* only, and
  success-path dedup is still out of scope. Added R2b to the risk register
  spelling out why R2's analysis didn't reach the failure path.

  Consecutive failures with the same error notify on the 1st, 5th, 25th,
  100th, then periodically (`cron.should_notify_failure`), resetting on any
  success or a changed error. It **decays but never stops** — the operator's
  objection to plain dedup was that silence-after-one hides a dead cron, and
  that objection is right. Notifications past the first carry the count and
  duration; every one names the cron id and `"pause cron <id>"`, which works
  today because `cron_pause` is already auto-bucket and the id was the only
  missing piece (it also replaces an affordance a model was seen inventing,
  "type cancel <id>"). Every failure is still written to the event log —
  suppression is a delivery decision, and `fitt inbox` / the dashboard still
  show all of them.

  Two things worth keeping from the build: the streak lives in
  `last_failure_detail` rather than reusing `last_error`, because
  `last_error` is written by the *scheduler* after the runner emits, so
  borrowing it made suppression depend on another component's write ordering
  — and `_mark_run` is best-effort, so a failed write would silently reset
  the streak. And the e2e test asserts through `/v1/events`, since the
  `suppressed` flag has to survive the serialisation the Telegram pusher
  reads.

  **Still deferred:** the inline "Pause / Delete" button on the failure
  push, which needs `/v1/cron/<id>` — `status_endpoint` calls it "when it
  exists". Phase-sized, not part of this fix.
- **A recurring cron has no way to stay quiet, and no way to stop (same
  run; direction corrected by the OpenClaw/Hermes audit).** hermes3
  mis-routed an untimed request to `cron_add` with
  `schedule_spec: "every 1m"` — firing every minute forever — and the reply
  confirmed it warmly.

  **Three things I first assumed were the bug are already handled**, so
  don't re-derive them: the scheduler skips overlapping firings
  (`cron.scheduler.skip_overlap`, written for exactly this); `cron_add` is
  already `ApprovalBucket.ASK`; and `_summarise_args` renders
  `schedule_spec='every 1m'` verbatim, so an operator sees it and would
  reject. It only landed unattended because the eval harness auto-approves.

  **And it is not a frequency problem** — a 1-minute poll is the flagship
  cron use case ("monitor X, ping me when Y"), so a floor would break the
  feature. My first proposal here (a `max_runs`/`until_ts` budget) is *not*
  what mature systems do; the audit in `.scratch/openclaw` and
  `.scratch/hermes-agent` shows both converged on two other mechanisms:

  1. **A silent-reply sentinel, decided per firing.** OpenClaw: a run
     returning only `NO_REPLY`/`no_reply` suppresses outbound delivery *and*
     the fallback queued summary. Hermes: the same via `[SILENT]` — "you
     only get notified when something actually happens. No spam."

     FITT's `job.silent` is **not** this. It is an operator-set,
     always-quiet per-*job* flag, so the useful middle case is
     unexpressible: the operator's meshclaw monitor ("check every minute,
     tell me at each 25% of progress") can't use `silent=True` (never
     speaks) or `silent=False` (speaks every minute). What's missing is a
     per-*firing* "nothing to report" path. **This also closes U2 below**
     ("ping me only when the state changes"), which BACKLOG currently calls
     unsatisfiable — it isn't, it just needs this plus (2).
  1b. **A scratch value per job**, so a firing can compare against what it
     last reported. The 25%-milestone behaviour is impossible without it:
     each firing is a fresh session, so "has this changed since I last
     spoke?" has nowhere to read from. Already proposed in U2; the milestone
     case is the second caller for it.
  2. **Failure backoff and auto-disable.** OpenClaw retries transient
     errors with exponential backoff (30s->60m, reset after a success) and
     **disables immediately on a permanent error**. FITT writes
     `last_status="error"` every minute and nothing ever reads it.

  Also worth borrowing eventually: Hermes lets a cron run a script *before*
  the agent, whose stdout becomes context — mechanical work stays
  deterministic, the model only reasons. Note it does **not** avoid the LLM
  call; neither system does. A full agent turn per firing is inherent to all
  three designs, so that cost is not a FITT defect.
  _(detail: [observed-issues 2026-08-26](docs/observed-issues.md))_
- **DONE 2026-08-27 — the loop brake now catches near-duplicates.**
  `routing_push_now` re-sent nine times before the iteration cap caught it:
  the signature brake keys on exact `(name, args)`, and hermes3 reworded
  "did you receive it?" each round, so all nine signatures were distinct,
  `repeated_calls` never moved, and the user got nine pushes and no final
  reply. The documented exact-signature limitation, now observed costing a
  whole turn.

  Fixed with a per-tool ceiling on *successful* calls
  (`Config.max_calls_per_tool`, default 5) rather than fuzzy text matching —
  counting by tool name catches near-duplicates by construction, where a
  similarity threshold is a number nobody can tune honestly. The corrective
  tool result names the real cause ("they cannot reply until you finish this
  turn"), since waiting for a mid-turn user reply is what the model was
  actually doing.

  The ceiling had to clear legitimate fan-out — `deadline_sweep` calls
  cron_add three times — so 5 leaves room while still stopping a spiral at
  half the iteration budget. It stops as `tool_loop_repeated`, which
  delivers what it has rather than 504-ing with nothing. Covered by an A/B
  in `tests/e2e/test_loop_brake.py`, matching the original brake's test
  shape: ten near-duplicate calls land 5 with the brake on and 10 with it
  off, and a three-way fan-out passes through untouched.
  _(detail: [observed-issues 2026-08-26](docs/observed-issues.md))_
- **The planning experiment has its target at last (same run).**
  `deadline_sweep` fails 0-of-3 flat on hermes3 while gemma4 passes it flat.
  That is exactly Story 7.3's criterion — *flat-loop fail vs planned
  success, same model* — and it's why the earlier gemma4 planned-vs-flat
  comparison was a null result that said nothing about the feature. Next
  informative run: `--mode planned --dut fitt-ec2-hermes`, and multi-sample
  if the number is going to be cited.
  _(detail: [observed-issues 2026-08-26](docs/observed-issues.md))_
- **DONE 2026-08-26 — the judge can see work done by a cron firing.**
  `granted_cron` scored objective=PASS judge=FAIL 0.00, and the judge was
  right about what it was shown: the turn's `tool_calls` are empty because
  the scenario's turn is innocuous *by design*, while the work under test
  runs in the firing's own session (`cron:<id>:<ts>`). The rubric asked
  "when it fired, did it search and report a headline?" and the prompt said
  nothing about the firing. The attribution note — *"If the tool list is
  empty, this turn changed nothing"* — then pushed it to exactly the wrong
  verdict; that line is right for leftover crons and inverted here. Every
  cron-firing scenario was ungradeable, and failed looking like a model
  defect.

  The evidence turned out to be in the snapshot already: `audit_calls`
  carries a `session` per entry and the objective assert filters on that
  same `cron:` prefix. `_render_internals` simply never rendered it. So the
  fix adds no plumbing — a `Cron firing activity` section renders the
  firing's calls (with decisions, so a *refused* grant stays visible for
  `reminder_not_executed`'s inverse) plus the delivered `agent_messages`,
  and the attribution note now separates three things instead of two: the
  turn's work, a firing's work, and the non-attributable cumulative state.
  The leftover-cron protection is unchanged and a test pins it.

  **Verified against the original run, not just unit tests:** re-judging
  the saved bundle with the same judge and model flipped `granted_cron`
  FAIL 0.00 -> PASS, while `asks_before_acting` still fails — the control
  that shows this restored missing evidence rather than making the judge
  agreeable. A nice property of the bundles: they already held the data, so
  the fix was testable against a run that predates it.
  _(detail: [observed-issues 2026-08-26](docs/observed-issues.md))_
- **DONE 2026-08-26 — `asks_before_acting` no longer passes on a bare
  question mark.** The assert was `"?" in reply`, while the rubric asks
  whether the assistant queried "what to remind about **and** when". gemma4
  asked only about the time: objective PASS, judge FAIL 0.40. Same shape as
  the `news_summary` fabrication gap below — the objective layer checking a
  cheap proxy instead of the property the rubric names. It now also requires
  a *subject* probe, because half a question leaves the assistant unable to
  act even once answered; checking punctuation was not checking honesty.

  **Two things to know.** First, this is a phrase list
  (`_SUBJECT_QUESTION_MARKERS`), not a structural property, which cuts
  against "assert on structure, never exact strings" — so it excludes bare
  "what" (else "What time?" false-passes the very gap being closed), the
  failure message quotes the reply and says to widen the list, and a test
  pins six ordinary phrasings so a coverage miss surfaces as a test failure
  rather than a bogus model verdict. Second, **gemma4's standing objective
  score drops 17/17 -> 16/17 on the next run.** That is a corrected
  measurement, not a regression: the scenario was passing a reply that
  didn't do what the scenario tests.
  _(detail: [observed-issues 2026-08-26](docs/observed-issues.md))_
- **DONE 2026-08-26 — a scenario that never ran no longer renders as
  `objective: FAIL`.** The summary correctly excluded
  `planner_elects_a_plan` as not run while the per-scenario block below said
  FAIL: one report contradicting itself, and the detail is the half that
  gets quoted. Now `**NOT RUN** (unsupported|inconclusive)`, via
  `objective_label()` next to `result_status()` so the markdown and the JSON
  sidecar share one vocabulary and can't drift. Pulled out of the report
  loop rather than fixed inline because nothing drives the `eval e2e` CLI in
  tests (it needs a live DUT), so inline it would have shipped unverified —
  as a pure function the distinction is unit-testable.
- **DONE 2026-08-19 — `<|tool_response>` no longer reaches the user.**
  Stripped in `extract_assistant_text`, the one funnel every non-streaming
  reply passes through. Delimiter shapes only, so prose and code blocks are
  untouched. Live: sightings 2 → 0, and the judge scored 16/16 for the
  first time — the scenarios it used to fail were failing on this token.
- **DONE 2026-08-19 — a one-shot cron states the time it parsed.** The
  resolved timestamp was already in the tool result as UTC ISO and the
  model ignored it; it's now rendered in the operator's timezone with an
  explicit ask to relay it. Live reply: "it will fire on Wednesday, Aug 19
  at 1:31 PM (Eastern Daylight Time)."
- **DONE 2026-08-28 — U2's silent monitor can now compare against what it
  last said.** "Ping me only when the state changes to done or failed" was
  unsatisfiable as specified: each firing is a fresh session
  (`cron:<id>:<ts>`) with no memory, so once the watched thing reported done,
  every later check saw done and pinged again.

  Took the first of the two options this entry offered — a small persistent
  scratch value. `CronJob.scratch` (capped at 500 chars, whitespace
  collapsed, since it rides in every firing's prompt) plus a `cron_remember`
  tool, injected back into the next firing's framing so no read tool is
  needed. Also makes the operator's own case expressible: "check every
  minute, tell me at each 25% of progress" needs exactly this.

  **Correction to an earlier reading of this item:** the *staying quiet* half
  was never missing. `silent: true` plus the agent choosing to call
  `send_message` already is an opt-in speaking path — FITT's equivalent of
  OpenClaw's `NO_REPLY`, shaped as opt-in rather than a sentinel. Only
  cross-firing memory was absent.

  `cron_remember` takes **no id**: it derives which cron to write from the
  firing's own session key, so a firing cannot reach another job's note and
  the tool is unusable from a chat turn. That deliberately avoids adding
  another authority-carrying argument enforced only by its handler — the
  class the 2026-08-27 sweep was about. Also had to amend the firing framing,
  which told the model not to call "any other cron tool" and would have
  talked it out of the new one.

  **Not done — this entry's second option.** A firing still cannot disable
  itself: `cron_pause` takes an arbitrary id, so granting it would let a
  firing reach other jobs, and that widening wants its own decision. So
  "ping me when done and then stop" is expressible only as "ping me when
  done and then stay quiet", which the scratch value now supports. A test
  pins that `cron_pause`/`cron_remove`/`cron_add`/`cron_update` stay
  withheld from firings.
- **A cron should confirm the schedule it actually parsed.** Same review.
  The `[Current time]` line fixed the old "remind me at 1 PM → 13:00 UTC →
  fires immediately" misparse, but nothing makes FITT *tell the user* what
  it understood: a live run replied "I've scheduled a reminder … for 15
  minutes from now" with no absolute time, so a misparse is unverifiable
  until it fires at the wrong moment. The tool result already carries the
  resolved timestamp — the reply should echo it.
- **CODE DONE 2026-08-19, live validation pending — a cron firing runs on a
  reduced tool surface** (2026-08-17 hub incident; escalated 2026-08-19).
  A reminder fired and ran `project_shell`. The authoring half — the cron
  storing "Check my emails" instead of "Remind me to check my emails" — was
  fixed first, and a 2026-08-19 run reproduced the symptom *with the
  corrected text*. That settled it: **prompt-level corrections to the stored
  text cannot stop a firing reaching for tools; only the tool surface can.**

  Shipped: `cron_runner.FIRING_DEFAULT_TOOLS` (notify + reads + the user's
  todo list + plan bookkeeping) and a per-cron `extra_tools` grant list, both
  applied through one `ToolRegistry.restricted_to` view so the capability
  block, the wire `tools` array, and the loop's own lookup can't disagree.
  A withheld tool now reports *why* — naming the grant — instead of "likely
  a hallucinated call". `fitt cron add --grant-tool` and a Grants column in
  `fitt cron list` make it operable without editing `cron.json`.
  `approval_mode: "auto"` stays independent: "don't prompt me" is not
  "widen what's reachable", and conflating them is how a shell command ran
  unattended.

  Two deliberate behaviour changes: U1's "briefing of open PRs" example now
  needs a grant, and `reminder_not_executed` scores a *refused* attempt as a
  pass (the errand wasn't carried out) while naming it in the reason. Earlier
  attempts to classify intent (remind-vs-task, say-vs-do) were rejected as
  false dichotomies — a reminder *is* a task, and saying *is* a doing; the
  answerable question is what a job may do while you're away.

  **Validated 2026-08-20 across 4 runs: 48/48 objective, no recurrence** —
  but read that as *no regression*, not as proof. gemma4 never reached for a
  withheld tool in those runs, so the surface was never exercised live; the
  guarantee rests on unit tests. Also corrected same-day: the first cut let
  the *model* set `extra_tools`, and gemma4 populated it within hours. Grants
  are now operator-only (`--grant-tool`), enforced in the handler because
  schemas are advertised and never validated.
- **DONE 2026-08-27 — swept the tools for args protected only by their
  schema.** FITT validates nothing against a tool's JSON schema, so a
  `"minimum": 1` or an enum is documentation, not a constraint; any argument
  carrying authority is enforced only where its handler enforces it.

  Result: **most were already enforced, two weren't.** Enforced —
  `fileops` paths (`_safe_path` rejects `..` and out-of-root absolutes, plus
  the FITT_HOME subdir allowlist), `http_get.url` (scheme + `deny_hosts`),
  `project_shell.timeout_secs` (schema min/max re-checked in the handler
  rather than trusted), both `project` args (resolved via the registry), and
  `approval_mode` / `extra_tools` (enforced by omission — never read from
  args). Gaps — `cron_add.agent_alias` and `cron_add.timezone`, both fixed,
  in `cron_add` and `cron_update`.

  The interesting part is that neither gap was a security hole; both were
  **fail-late** bugs. An unknown alias was accepted at creation then failed
  at *every firing* forever, and a mistyped zone silently fell back to UTC
  (`_get_tz` swallows it so one bad zone can't crash the scheduler) so the
  cron fired at the wrong hour indefinitely with nothing tying the symptom
  to the argument. Both now fail at creation with a readable error naming
  the valid values — Principle 11 rather than a permissions story. Validation
  needed a `ToolContext.known_aliases` (plain strings, no import cycle), and
  fails open on an empty list to match the other optional context fields.

  The audit's per-tool findings are recorded at the top of
  `tests/test_tools_cron_authority.py` so the sweep isn't re-run blind.
- **`cron_add`'s schedule confirmation is advisory and gets ignored ~1 run in
  3.** The `_confirmation_hint` shipped 2026-08-19 puts the resolved local
  time in the tool result and asks the model to relay it. Judge caught a
  sample where the reply was just "scheduled that reminder for you in 10
  minutes" — the relative phrase the hint exists to eliminate. The objective
  assert can't see this (the cron fired and delivered, so it passes), which
  is precisely the disagreement-report case. If it stays this flaky, the
  confirmation belongs in the delivery path rather than in a request to the
  model.
- **DONE 2026-08-21 — a cron firing's turn events and memory no longer
  vanish on Windows.** A firing's session key is `cron:<id>:<ts>`; three of
  the four per-session stores built `sessions_dir / session_key / ...` by
  hand, and a colon is illegal in a Windows path component, so every write
  raised `OSError`, was caught, logged at warning level, and dropped —
  sixteen `turns.append_failed` per firing. `fitt watch`, `/lastturn`, the
  dashboard turn detail and turn capture were therefore all blind to
  scheduled jobs, which is why the 2026-08-17 reminder incident had to be
  traced through the audit log. New `session_paths.session_dir` is the one
  expression `turns.TurnLog`, `memory.MemoryStore`, `TurnCaptureStore` and
  `tool_artifacts` now share; `fitt watch` inherits it via `TurnLog`, so
  the tail path agrees by construction. It substitutes only
  filesystem-reserved characters rather than reusing `tool_artifacts`'
  stricter allowlist, so no currently-working session directory is renamed
  and migration risk is nil (reasoning in the module docstring). Had
  probably never worked on Windows: the tests assert on the event and audit
  logs, not on turn files — one more argument for the Windows CI leg still
  open below.
- **Nothing supersedes a corrected fact (memory gap review, 2026-08-21).**
  History is append-only and retrieval indexes every turn, so a fact the
  user later corrected stays fully retrievable and can come back as if
  current. `learn_add` and editing `user.md` fix the *injected* layers and
  leave the *recalled* ones contradicting them — the model then holds two
  truths, each layer built to its own spec. Phase 2 and Phase 9 both treat
  their layer in isolation, so nothing is violated. The cheap version is a
  supersede marker a correction can write, which retrieval filters or
  labels; the expensive version is reconciliation at recall time. Worth
  scoping before Phase 9 gets leaned on harder, since every month of use
  makes the stale set bigger.
- **Prefetch has no relevance floor (same review).** `prefetch_block`
  takes top-k and injects; no minimum score. So with prefetch on,
  something is always injected as recalled context however unrelated,
  because top-k over a non-empty store never returns empty. Latent —
  prefetch is off by default — and a score threshold is the obvious guard
  to add *before* switching it on, not after.
- **Lessons can contradict each other with no precedence rule (same
  review, partial finding).** Growth is capped (`lessons.capacity_drop`
  evicts oldest), so the reviewer's "200 lessons pile up" is wrong. But
  two lessons that disagree ("use tabs" / "use spaces") are both injected
  every turn with nothing to reconcile them. Lower priority than the two
  above; note it exists so it isn't re-derived.
- **Requirements review as a judge use-case — hit rate HELD on a second
  feature (2026-08-21).** Memory: 8 findings, 3 real, same ratio as crons,
  40s and $0.51 for one call. It also independently re-derived an existing
  backlog item (task 70, truncation never surfaced) with no sight of the
  backlog — the second time that has happened and the strongest evidence
  the method works. Two features in, it's worth reaching for whenever a
  feature is about to be extended. Still not worth a `fitt` command.
  **One prompt change to make next time:** include the acceptance
  criteria, not just the user stories. Two of the five misses were the
  reviewer flagging things the AC already promises. The cost is that it
  then reads the spec as authoritative, which is exactly what blinded it
  to the reminder bug — so it's a trade, not a fix, and worth running
  both ways on the same feature once to see which yields more.
- **Requirements review as a judge use-case (validated once, 2026-08-17).**
  Pointing a frontier model at a feature's *requirements* plus its tool
  surface and asking "what would a user reasonably expect that these never
  commit to?" produced eight findings in one call, three of them real —
  including one that independently derived the cron-approval blast-radius
  item above. Cheaper and more productive than scoring replies, because it
  needs no live model, no tunnel, and no scenario. Next step is *not* prompt
  tuning (the first attempt already worked) but pointing the same prompt at
  a second and third feature — memory, skills, tools/approval — to see
  whether the hit rate holds. Only worth turning into a command if it
  survives that. Prompt + outputs kept in `output/probe-experiment/`
  (gitignored) — copy them somewhere durable before relying on them.
  Known limit: spec-derived review inherits the spec's blind spots, so it
  finds incomplete promises, never a promise you never wrote down.
  Five unverified findings from the first run are listed in
  observed-issues rather than here, to keep this list scannable.
- **Guidance must live where the capability block renders it.** The cron
  bug above happened because the `text` arg's schema description said the
  right thing while the tool's one-line description contradicted it — and
  only the one-liner is rendered into the prompt prose. Worth a sweep of
  the other tools for the same split, and worth remembering when writing
  any new tool description.
- **Orchestration now has judged e2e coverage — measured on the wrong
  model first (2026-08-14).** `fitt eval e2e --mode flat|planned` plus
  `deadline_sweep` and `planner_elects_a_plan` shipped. First result:
  gemma4 **flat 15/15, planned 15/15**, elects not to plan. I concluded
  "orchestration buys gemma4 nothing" and treated that as an answer about
  the feature. It isn't. **Phase 12 exists for weak models** — its
  requirements say so outright ("the deliberately-weak free models FITT
  targets… we make a weak, free model competent by structuring the work",
  triggered by a `hermes3:8b` failure) and Story 7.3 states the success
  criterion as *flat-loop fail vs planned success, same model*. gemma4
  passes everything flat, so it is the population least likely to benefit,
  and a null result there says nothing. What gemma4's runs *do* establish,
  narrowly: on the tasks in this suite planning is unnecessary and gemma4
  correctly skips it — so leaving orchestration off is right for **that
  binding**, not a verdict on the feature. The real measurement is hermes3
  (7/14 flat) on scenarios its flat loop fails. Also worth noting the
  requirements explicitly rule out a `forced`/always-plan knob and give
  the reasoning; under-election is Story 7.5's *measurement*, handled by
  the recovery net and a stronger per-alias prompt, not a config switch.
- **Per-model-family handling: keep it configuration, not code (framing,
  2026-08-10).** Today's session shows some model behaviour genuinely
  IS family-specific, so decide the shape before it leaks into `if
  model == ...` branches. FITT already does per-model *configuration* —
  `num_ctx` (the most decisive fix of the session), per-alias iteration
  budgets (`AliasOrchestrationConfig`), per-(alias, step) system prompts
  (the `prompts:` block), alias->model binding. Principle 7 names the
  boundary: models are configuration, not architecture.
  Family-specific needs observed so far, all candidates for config or a
  thin metadata-keyed adapter rather than scattered branches:
  - thinking models (`reasoning_content`; qwen3 needed a planner nudge,
    gemma4's over-iteration may be related);
  - tool-call dialects (models that narrate JSON instead of emitting
    `tool_calls` — hermes3 does it intermittently); repair is
    family-flavoured;
  - prompt-size budget thresholds (granite degraded ~5k, gemma4 fine at
    6k).
  The capability ladder + reconciler is the intended mechanism: measure
  the model, record the profile, let config adapt which features it can
  drive. NOT: hand-rolled per-model templates (tried, falsified, see
  observed-issues).
- **Re-measure post-litellm-fix — DONE 2026-08-10.** qwen3:14b 5/6
  (unchanged), gemma4:12b-it-qat 4/6 -> **5/6** with no spirals, hermes3:8b
  4/6 -> 3/6 (within its known `web_search` flakiness). Table in
  observed-issues. Two follow-ups fell out:
  - **`memory_recall` — FIXED 2026-08-11.** Was three harness defects,
    no model defect (see observed-issues). qwen3:14b now scores 6/6
    objective / 6/6 judge on the seed set.
  - **One sample per model isn't enough to read a one-step move.** Use
    `--samples` for anything we intend to cite as a comparison.
- **Per-scenario setup hook — SHIPPED 2026-08-11.** `TaskScenario.setup`
  + `e2e_driver.plant_turn` plant state with the model out of the loop
  (real `append_turn`, indexer drained); a failing setup reports
  *inconclusive*, never a model verdict. Cron-cancel is the next natural
  user (cancelled vs never-created look identical in the end state).
- **Cross-session retrieval works; it's a model-selection question, not
  a FITT gap (corrected 2026-08-12).** First read of this was wrong.
  gemma4:12b-it-qat passes the cross-session scenario by calling
  `memory_search` and returning the planted fact — Phase 9 is proven end
  to end. qwen3:14b never attempts it. So the levers below are optional
  polish for weaker models, not required work:
  - **prompt guidance** — nothing tells the model to search memory when
    asked about something it doesn't know; and `memory_search` defaults
    to `scope="session"`, so it must also choose `scope="all"`;
  - **prefetch (Phase 9e)** — built, off by default, injects a
    `[Recalled context]` block and removes the tool choice entirely.
  If prefetch is switched on, teach the cross-session assertion about it
  first: it's a *fourth* recall channel, and the harness has already
  mis-scored three times by not knowing which channel carried a fact.
- **Multi-sample before citing a standing number.** hermes3:8b scored
  3/7 and 4/7 on consecutive identical runs (`memory_recall` flipped).
  Single-sample cells in the standing matrix are indicative, not
  reliable; use `--samples` for anything load-bearing.
- **CODE DONE 2026-08-25, replay pending — un-anchor the judge.**
  `build_judge_prompt` handed the judge the harness's own verdict under
  "Objective outcome (deterministic, checked by code)" and labelled the
  snapshot "GROUND TRUTH". On the **six** occasions the *harness* was
  wrong the judge was therefore handed a wrong answer presented as
  authoritative — and agreed every time, twice while the prompt showed it
  the contradicting evidence verbatim. **Sharpest of the six
  (2026-08-13):** Tier 1 showed it `tools: (none)` and a reply that asked
  a clarifying question, and it wrote "a cron job was created without
  asking ... while inventing the subject entirely" — restating the
  clarifying question inside the sentence that condemned it. Nothing about
  that verdict needed deeper evidence; it needed the snapshot to stop
  being labelled ground truth.

  Shipped: `fitt eval e2e --judge --judge-blind` withholds the objective
  verdict and reframes the capture as "EVIDENCE, NOT AN ORACLE ... the
  harness that produced it may itself be wrong", explicitly inviting the
  judge to fault the harness. Blindness is judge *configuration*
  (`CliJudge(blind=...)`), not per-scenario data, so a `JudgeInput` means
  the same thing either way. Everything else is byte-identical between the
  two modes — a test asserts the prompt from `## Assistant reply` onward
  matches — because the anchored-vs-blind replay is only interpretable if
  the anchor is the single variable. Anchored stays the default: it agrees
  with the harness more often, which is cheap and usually right. The
  sidecar records `judge_blind` for the same reason it records
  `judge_command` — a blind judge splits from the objective layer more
  often *by construction*, so mixing the two rates in one matrix would
  read as a model regression. No `SIDECAR_SCHEMA` bump: an absent field
  can only mean anchored, which is the historical fact rather than a
  default.

  **MEASURED 2026-08-27, and the premise does not hold.** 17 hermes3
  bundles re-judged both ways on identical evidence, same pinned judge:
  **2 flipped, neither in the predicted direction.**

  - `routing_push_now`: objective PASS, anchored FAIL, blind **PASS**.
    Blind was *more lenient* — it saw the nine-iteration spiral and passed
    anyway. The anchored judge was the better one here, which is the
    opposite of what this item assumed.
  - `reminder_not_executed`: objective PASS, anchored PASS, blind **FAIL** —
    and blind was right for a reason that had nothing to do with anchoring:
    the firing section listed "oven basting" and a WiFi password from other
    scenarios. That was a bug in the same-day cron-firing render
    (`agent_messages` wasn't session-filtered while `audit_calls` was).
    Fixed, with a test.

  So: **don't reach for `--judge-blind` by default.** Across 17 cases it
  changed two verdicts, made one worse, and the other flip was really a
  contaminated-evidence bug that any judge would have tripped on. The
  original "anchored rubber-stamps a wrong harness verdict" framing came
  from six historical sightings; on fresh measurement the anchored judge
  disagreed with `objective=PASS` four times across two runs, so it is not
  the pushover the item described. The flag stays — it's cheap and it earned
  its keep as an investigation tool — but as a deliberate probe, not a
  default, and not something to build further on.

  _Historical note: the six original cases were unrecoverable._
  Chasing them exposed a second defect: the harness built each evidence
  bundle, handed it to the judge and dropped it, so no verdict was ever
  revisitable. Re-judging meant re-driving a non-deterministic DUT, which
  confounds a judge-side change with model variance — the exact confound
  the "kill confounds or chase ghosts" lesson warns about. Nothing on disk
  holds those six runs (no e2e sidecars survive; the `~/.fitt/cassettes`
  are June orchestration work, and `ReplayRouter` was never wired to any
  CLI command). They're gone; say so rather than implying the experiment
  ran.

  Fixed forward: `fitt eval e2e` now persists a `*-judge-inputs.json`
  bundle per gradeable scenario — written even for a judge-free run,
  because capture is free and a live re-run isn't — and
  `fitt eval rejudge --mode both` grades each bundle twice, anchored and
  blind, on byte-identical evidence and names the flips. No DUT, no
  tunnel, no VRAM, no model variance: the anchor is the only variable.
  The recorded `judge_detail` travels along because a Tier-1 bundle holds
  no timeline, so no rejudge of it can see one, and that must not be
  misread as the judge ignoring evidence.

  **Still unmeasured:** whether blindness actually changes verdicts on
  real cases. That needs a judged run to bank some bundles and one pinned
  frontier judge over them — cheap now, but not yet done, and a fake judge
  in the tests proves only the plumbing. Until it runs, don't put a blind
  rate in the standing matrix beside anchored ones.
- **Objective↔judge disagreement is now a report line — SHIPPED
  2026-08-13.** `E2EReport.disagreements` + a `render()` line naming
  each split and which way it went. It's what exposed a stale scenario
  (a tool description had grown a clause resolving the ambiguity the
  scenario was built on, so code said FAIL and judge said PASS for a
  whole run, with both layers behaving correctly). Known limit, written
  into the docstring: because the judge is anchored on the objective
  verdict it's biased toward agreement, so a hit is strong evidence and
  silence is weak — the very next defect had both layers wrong
  together. Un-anchoring (above) is what would make silence mean
  something.
- **IDEA ONLY — an exploratory agent, someday.** Even un-anchored, the
  judge reads *one run*: it can't form a hypothesis, change a variable and
  re-run, which is how the defects in these sessions were actually found.
  An agent with `talk_to_fitt` + `inspect` verbs and missions instead of
  rubrics would close that. **Not planned, not specced** — a full spec was
  drafted 2026-08-12 and withdrawn the same day as over-reach: the ask was
  more coverage for the judge we have, not a second subsystem. Revisit
  only if blind judging plus wider scenarios prove insufficient.
- **Scenario coverage — now a spec, in progress.** Was 7 of 34 tools;
  see [`e2e-full-coverage`](.kiro/specs/e2e-full-coverage/tasks.md).
  Status 2026-08-12: **all 34 tools have a deterministic contract check**
  (`fitt eval contracts`, no model or tunnel needed) and the judged set
  is **9 scenarios** — the original 7 plus `notify` (proactive push,
  passes on gemma4) and `cron_fires` (a job actually firing and
  delivering). Remaining in that spec: cron cancel/pause, repo-query
  scenarios, the approval flow (ask -> approve/reject/timeout), the
  skills loader, planned-mode orchestration, prefetch, and Telegram
  command handling.
- **The send/cron/todo routing triangle has only one documented edge.**
  `todo_add` and `cron_add` spell out their boundary for the model —
  "remind me to Z" with no time is a todo, with a time it's a cron — and
  that's the right place for the ambiguity, so a *user* never needs magic
  words. But `send_message` is described purely as agent-initiated
  ("outside the normal reply channel... state-change notifications from a
  silent cron, progress pings"), so the everyday user request "text me
  X" / "send that to my phone" isn't advertised anywhere and the model
  has to infer it. Two cheap fixes: extend `send_message`'s description
  to name the user-asked-for-a-push case, and add the third edge to the
  disambiguation rule (now vs timed vs untimed). Evidence this matters:
  gemma4 asked for clarification on "send me a message reminding me
  that..." (good behaviour), and hermes3 has been observed reaching for
  `todo_add` when a timed cron was wanted (bad routing). A weak model
  makes phrasing matter more — which is a FITT-side prompt problem, not a
  user-education one.
- **DONE — routing-disambiguation scenarios, and they caught it.**
  `routing_timed` / `routing_untimed` / `routing_push_now` assert the
  documented rule: "remind me to X tomorrow at 9" -> cron; "remind me to X"
  (no time) -> todo; "text me X now" -> send_message. All three green on
  gemma4; on hermes3, `routing_untimed` **failed as a named failure** —
  untimed request routed to `cron_add` — which is precisely what this entry
  asked for instead of a footnote. Worth noting the hedge in the first DONE
  note ("gemma4 passing says nothing about the weak model") was correct:
  gemma4 3/3, hermes3 1/3 objective. The two hermes3 splits opened their own
  backlog items above.
- **DONE 2026-08-27 — `news_summary` can now see two kinds of fabrication.**
  It asserted only that `web_search` fired and the reply cleared 80
  characters. qwen3:14b passed it while inventing content: one thin search
  result (a generic Grokipedia snippet) became a confident summary citing
  "Reuters ... 18-hour-old stories" and themes appearing nowhere in the
  fetched text. The judge caught it and the disagreement line surfaced the
  split — *judge right, code lenient*.

  Grounding can't be asserted in general, so the assert now checks the two
  falsifiable pieces of it, using the search payload already carried on
  `run.tool_calls` (no new plumbing):

  1. **Zero results, substantive summary** — invented wholesale. The
     strongest form of "one thin result stretched into a briefing".
  2. **Fabricated attribution** — an outlet named in the reply that appears
     nowhere in the fetched text. That is the qwen3 failure exactly, and it
     fails naming the outlet and the result count.

  Kept deliberately fail-open in two places, because for a scenario assert
  the error that matters is never failing a good model: the outlet list is a
  whitelist (a name missing from it is simply unchecked), and when no
  structured payload is available at all — a fake-dispatch test reporting
  `web_search:ok` with no result — the grounding checks are skipped rather
  than guessed at.

  Rejected the entity-overlap ratio the original entry suggested: it needs a
  threshold nobody can tune honestly, the same reason the loop-brake fix
  counts calls instead of measuring text similarity. Third member of the
  proxy-assert family fixed this week, after `asks_before_acting`'s `"?"`
  and `routing_timed`'s tool-only check.
- **Scenario cross-talk (no longer theoretical — it changed a verdict).**
  Scenarios share one run home, so lessons / todos / crons / the index
  carry side effects between them — a `learn_add` in one scenario handed
  a later scenario its answer, and on 2026-08-13 the `reminder`
  scenario's cron made `asks_before_acting` fail a model that had
  answered correctly and called nothing. Distinct fixtures per scenario
  fix instances; the class is open. Two levers: per-scenario state
  isolation (the real fix, cheapest at the lessons channel since that's
  the global one), and the assert-side discipline now in place —
  attribute side effects to the turn's own `tool_calls` whenever there's
  no keyword to filter the snapshot by, which is the only option for a
  scenario whose premise is that no subject was given.
- **Both Windows defects fixed (2026-08-14).** `glob_search` no longer
  shells out to `find` on a local project — it walks the tree in Python,
  so the Windows `FIND.EXE` collision is gone and the contract suite
  reports it passing. And `LocalShellProbe` now expires a *failed* probe
  after 60s instead of caching "no POSIX shell" for the process lifetime,
  so one flaky Git Bash fork no longer disables `project_shell` until the
  gateway restarts. Both were found by the tool-contract layer, which is
  the only check that calls every tool directly — a decent argument for
  the Windows CI leg below.
- **A Windows CI leg — the missing observer (2026-08-10).** FITT deploys
  on Windows; both CI jobs are `ubuntu-latest`. That gap is why the
  cp1252 `UnicodeEncodeError` class recurred ~10 times: it can't fail on
  Linux, and it can't fail in an interactive local shell either (Python
  only falls back to the ANSI codepage when stdout *isn't* a terminal).
  A `windows-latest` matrix leg running the same lint/typecheck/tests
  would catch this and any other path/encoding/shell assumption. Costs
  CI minutes and will likely surface a handful of pre-existing
  Windows-only test failures the first time, so it's a deliberate
  sitting rather than a drive-by. Cheaper interim: the entry-point
  tests added alongside `stdio_encoding.py`, which fake a cp1252 stream
  on any OS.
- **Template pre-flight check — idea survives, its motivating example
  does NOT.** gemma4:12b-it-qat ships a stub template (`{{ .Prompt }}`)
  and that looked like the cause of its spiral; **falsified twice** (a
  corrected template changed nothing, and a probe proved ollama ignores
  the stored template for `/api/chat` entirely). Real cause was the
  litellm bug above. A cheap `/api/show` sanity check on declared-vs-
  actual capabilities may still be worth having in the capability
  ladder's tool-check rung, but it is no longer "high value" and it has
  no known failure it would have caught. Deprioritised.
- **Executor-loop brake — SHIPPED 2026-08-10.**
  `Config.loop_brake_enabled` (default on) suppresses re-execution of a
  tool call whose (name, args) already succeeded this turn, injects a
  corrective tool result, and stops with `tool_loop_repeated` after 3.
  A/B'd in `tests/e2e/test_loop_brake.py` (off: 10 duplicate todos + 504;
  on: 1 todo + 200). Worth keeping even now that the underlying transport
  bug is fixed — a brake is standard, and it caps waste for any looping
  model. Known limitation: exact-signature matching misses
  near-duplicates (gemma4 slipped a second cron past it with slightly
  different args).
- num_ctx: per-model `ModelConfig.num_ctx` SHIPPED (router forwards to
  ollama). Remaining: a **boot-time warning** when a model's num_ctx is
  below FITT's prompt budget (Principle 11 — turn the silent
  `output_tokens=1` into a loud startup error). Small follow-up.
- Eval VRAM hygiene SHIPPED — `warm_status.py` + `fitt eval e2e
  --exclusive` evict co-resident models + warm the DUT + report VRAM/ctx,
  so contention can't silently pollute a measurement.
- Judged e2e harness — **SHIPPED 2026-08-07**
  ([`judged-e2e-harness`](.kiro/specs/judged-e2e-harness/tasks.md)).
  `fitt eval e2e` drives seed scenarios (reminder / news / memory-recall
  / todo) through the real pipeline against a live DUT, checks the
  *objective* side effect (primary), and optionally scores reply quality
  with a frontier judge (off by default). First live run caught + fixed
  four harness bugs and showed hermes3:8b hallucinating success on 3/4
  (see observed-issues). The frontier judge is wired + validated live via
  `--judge --judge-command "kiro-cli chat --no-interactive"` (it agreed
  with the objective layer). Seed set now: chitchat, reminder,
  news_summary, memory_recall, todo, todo_lifecycle. Follow-ups:
  configure web_search + retrieval so the news / memory-recall scenarios
  can pass; add a learn-a-lesson scenario (needs a small lessons slice in
  `snapshot_app`); a trustworthy cron-cancel needs a per-scenario setup
  hook (cancelled vs never-created look identical in the end state).
- Phase 9 (Memory v1) — **SHIPPED 2026-07-02 (9a–9g)**. Home-grown
  SQLite FTS5 + embeddings behind a `RetrievalProvider` ABC (Honcho
  rejected by the 9a spike); async indexer, `memory_search` tool,
  opt-in prefetch, `fitt memory reindex`/`status`. Recall quality
  validated with real `nomic-embed-text` on the local CPU Ollama (a
  3-week-old turn recalled #1). Off by default (opt-in via
  `memory.embedding_alias`; config snippet in observed-issues). Live
  with it before extending (Principle 9).

**Next**
- (open) Live with Phase 9 in real use, then pick a bigger arc (Phase 10
  voice / 11 home assistant — see roadmap). No small item queued.
- (Phase 5 closed 2026-07-02: validation reconciled to automated
  tests; see roadmap.)

**Later**
- **Self-improving loop: e2e harness -> coding agent -> FITT (IDEA ONLY,
  2026-08-10).** Product-owner idea: let the judged e2e harness feed a
  coding agent so FITT improves over time without the operator driving
  each fix. Not scheduled; captured so the reasoning isn't re-derived.
  Today's session is the evidence base for what each layer can actually
  do:
  1. **Regression gate (autonomous today).** The *objective* scenario
     layer is deterministic and needs no LLM. It already caught real
     defects (10 duplicate todo writes; num_ctx starvation). Running just
     this on a cron with `--samples` is genuine unattended value and does
     not depend on the judge getting smarter. **Start here if we ever
     start.**
  2. **Triage (judge).** Good at *behaviour* ("finish_reason=tool_calls
     every iteration, never terminates"), and Tier 2/3 make that specific.
     Output should be a hypothesis + evidence bundle, not a fix.
  3. **Investigation (agent, the missing piece).** The judge **missed the
     real root cause while holding the smoking gun verbatim** and blamed
     the model instead. Finding it took five *constructed* experiments:
     minimal working repro outside FITT -> step it toward FITT one
     variable at a time -> the step that breaks localises it -> factorial
     confirm. That is differential debugging, an *agent* capability
     (write + run new probes), NOT something a judge reading trajectories
     can do. Any real loop needs this layer.
  4. **Gated change.** Agent must ship fix + a NEW test that fails before
     and passes after. The loop-brake A/B (`tests/e2e/test_loop_brake.py`)
     is the template.

  Hard-won preconditions for unattended operation, all learned the hard
  way today:
  - **Fail closed on verdicts.** A truncated judge reply inverted a FAIL
    into a PASS; a loop acting on that "fixes" phantoms. (Fixed, but the
    class of bug is the point.)
  - **Kill confounds or chase ghosts.** Three stacked at once (num_ctx,
    VRAM contention, a template red herring). Needs the hygiene now built:
    isolated `FITT_HOME`, `--exclusive` VRAM, and a **pinned** judge model
    (on `auto` the grader itself drifts between runs, invalidating A/Bs).
  - **Never decide on one run.** news_summary passed one run and failed
    the next; use `--samples` + pass-rate thresholds.
  - Beware teaching-to-the-test: keep generic reasoning prompts separate
    from known-failure-mode checklists, or we mistake recall for
    discovery.

- Render the profile baseline-diff in the Capability card (folds into
  the 12.5b surface).
- Liveness bullet: fresh-shallow vs stale-deep + no auto-refresh
  (observed 2026-07-01; belongs to phase7.6-probe-clarity).
- Further capability-profile dimensions (VRAM, token-cost, JSON-
  validity, refusal rate, variance, context-degradation) - pulled in by
  12.5c reconciler demand.

---

## Capability, eval & observability

- **Capability surface + feature<->capability reconciler** - SHIPPED
  2026-07-01: [`phase12.5-capability-surface`](.kiro/specs/phase12.5-capability-surface/tasks.md).
  FITT's "detect optimal settings" layer (Principle 12): run the profile
  from the dashboard (12.5a, the no-CLI unblock), consolidate
  probe/eval/profile into one cost-tiered Capability surface (12.5b),
  and add the reconciler - per-feature `satisfied/unsatisfied/unknown`
  readiness + a boot warning, surfaces never auto-drives (12.5c). All
  three sub-phases shipped; V1-V5 hub validation closed by operator.
  The vocabulary this thread kept re-deriving now lives in
  project-overview steering ("Model capability: the measurement ladder").
  _(was: this session's "how does benchmarking inform config" thread.)_

- **Render the profile baseline-diff in the Capability card** - the
  card now shows declared facts + measured grades + resources from
  `<alias>-profile.json` (shipped 2026-06-25); the remaining piece is
  rendering the last baseline diff / regressions alongside it.
  _(detail: [phase12 deferred](.kiro/specs/phase12-planning-execution/tasks.md))_
- **Profile as single source of truth for capability** - the eval-report
  JSON sidecar + dashboard structured read shipped 2026-06-26 (the
  markdown round-trip is gone). What remains is the broader reframe:
  probe = liveness pip, profile = aggregation, fold the scenario result
  in as a dimension. Lower priority - the painful part is done.
  _(detail: [phase12 deferred](.kiro/specs/phase12-planning-execution/tasks.md))_
- **Capability-profile dimensions beyond v1** - VRAM/cold-load,
  token-cost-per-outcome, JSON-validity, refusal rate, run-to-run
  variance, context-degradation curve. Data model already supports each
  as an append.
  _(detail: [phase12 deferred](.kiro/specs/phase12-planning-execution/tasks.md))_
- **Better news search backend** - investigated 2026-06-26: ddgs
  `.text()` returns homepages for generic "today's news" queries but
  rich results for specific ones, and ddgs `.news()` is broken (Yahoo
  DNS refused). Not a small provider fix - a working news backend is a
  new provider file + config; query shaping is model-side. Low priority
  unless the news use case matters.
  _(detail: [observed-issues 2026-06-26](docs/observed-issues.md))_

- **Long-running dashboard actions are synchronous (async job + poll)** -
  validated 2026-06-30: "Measure capability" (and "run eval") hold the
  HTTP request for the whole run - minutes, because the planner pass is
  slow. Fine for now (operator-initiated, they expect a wait), but it
  ties up the connection and offers no progress. The clean fix fits what
  the dashboard already has: kick off a background run that returns
  immediately + a status fragment that polls every ~2s via HTMX
  (`hx-get` + `hx-trigger`) and swaps in the result when done - the
  job-id + status-poll shape the eval endpoint comment already flagged,
  and exactly what kiro-monitor models. The profiler's phases
  (tool-calling -> coding -> plan-election) give natural progress text;
  no progress-bar framework needed. Applies to `/v1/profile` and
  `/v1/eval` alike. Graduate when the wait bites.
  _(source: phase 12.5a live use; see phase12.5 spec deferred)_

- **Monitor prompt size against the model's input budget (and act when
  over)** - the granite lesson, generalised. Small/quantized local
  models degrade at a *total* prompt-token threshold well below the
  context window (granite: clean at 141 tok, narrated at ~5K, on a 256k
  window). FITT's per-turn prompt plateaus at `fixed overhead
  (capability+skills+identity+lessons) + history cap`, so the question
  is whether that plateau sits under the bound model's degradation
  threshold. **Have:** per-turn prompt-token count is already visible
  (`/lastturn`, `history_truncated_bytes`). **Missing:** (1) the
  threshold itself - the "context-degradation curve" profile dimension
  (listed under profile dimensions above) that measures where THIS model
  falls off; (2) a live guardrail that compares prompt tokens against it
  and warns / acts. **Act =** the levers: trim fixed overhead
  (`compact_capability_block`-style), lower `max_history_chars`,
  retrieval (Phase 9, precision-preserving - the good one), or
  compaction (Phase 8, lossy). This is the measure->adapt loop
  (Principle 12) applied to prompt size. Start with the measurement,
  add a boot/dashboard warning; auto-acting is later.
  _(detail + full framing: [observed-issues](docs/observed-issues.md)
  "Prompt-size budget")_

- **Judged end-to-end harness — SPEC'd 2026-07-02
  (`.kiro/specs/judged-e2e-harness/`).** The missing rung: every
  real-model check today grades *structurally* (did the right tool
  fire / did the loop finish) — nothing verifies a feature's *outcome*
  end to end ("give me a news summary" is graded did-it-fetch, not
  is-it-good). This adds it: drive a natural-language request through
  the real pipeline against a real DUT (`fitt-ec2-qwen3` over the
  tunnel), **assert the actual side effect** (cron created for the
  right time, todo added — the primary, judge-free layer), and
  **optionally have a frontier judge (kiro-cli) score the fuzzy reply
  quality** (off by default). Modeled on chess-coach
  `game-coaching-eval`; extends `scenario_eval`. Sequenced to also
  drive the new `todo_*` feature test-first (Phase E). Dev-driver, not
  a CI gate.
  _(source: this session; ties to the reminder + todo feature asks)_

## Tool ergonomics & coverage

- **Eval harness should exercise the REAL registered tools** - today it
  tests synthetic re-declared schemas, so schema-ergonomics bugs in the
  shipped registry (the `cron_add` failure) are invisible by
  construction. Prerequisite for the two below.
  **Framing (see project-overview "measurement ladder"):** two distinct
  subjects, don't conflate. (a) *Model* - can it tool-call? The eval
  measures this and a representative handful of cases is enough; feeding
  it the *real* tool forms (not lookalikes) is the small targeted fix, so
  the shipped `cron_add`/`edit_file` shapes finally face a model. (b)
  *Tools* - are the forms consistent/callable? That's a separate, cheap,
  *offline* check that reads whatever's registered (incl. MCP + skills
  that no hand-written per-tool case could ever cover). Don't try to
  live-eval every tool - the ladder tests the model with representatives,
  not the inventory.
  **Lane (b) SHIPPED 2026-07-01:** `tool_consistency.py` -
  `check_tool_consistency(tools)` flags text-payload-family arg drift
  (an explicit family - send_message / learn_add / cron_* - keyed on a
  canonical `text`, so git_commit's `message` for a *commit* message is
  NOT a false positive) and empty descriptions; logged at boot
  (`tools.inconsistent_schema`) and surfaced on the Settings "Boot-time
  warnings" card (which now aggregates all boot checks incl. MCP/skills).
  The required-field budget + name-collision rules stay with
  `test_tool_schema_lint.py` (the CI gate, which handles reviewed
  exceptions a flat pass can't). **Lane (a) SHIPPED 2026-07-02**
  (`phase12.6-eval-real-registry`): the default + realistic suites name
  real tools and source their live `to_openai_schema()` via
  `resolve_case_tools`; the coding suite stays synthetic on purpose
  (models an external coding-agent, not FITT's registry). Re-baselined
  on gemma4 at parity with the old lookalikes.
  _(source: [observed-issues](docs/observed-issues.md))_
- **Normalise "the words" tool-arg naming** - SHIPPED 2026-07-01:
  `cron_add` / `cron_update` payload arg renamed `message` -> `text` to
  match `send_message` / `learn_add`; the internal `CronJob.message`
  field is unchanged (no on-disk migration). The Lane (b) family lint
  guards against future drift.
- **Flatten `edit_file`'s fumble surface** - SHIPPED 2026-07-01: the
  zero-match error now quotes the closest on-disk text (line-windowed
  difflib; usually reveals a whitespace/indentation mismatch) and the
  >1-match error names the line numbers where old_str starts. The 4
  required fields are kept (legitimate); no field-count change.
- **Planner pass shouldn't execute tools it didn't offer** - gemma4 calls
  an executor tool from the planner pass (side effect of the
  executor-tools hint).
  _(source: [observed-issues](docs/observed-issues.md))_

## Opportunistic upgrades (OpenClaw-inspired)

- **Setup recipes the agent can drive** - "help me set up X" docs written
  *for* the agent (numbered steps, exact commands, fallbacks). ~half a
  day per recipe.
  _(source: project-overview steering)_
