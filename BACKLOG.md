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
- **MEASURED 2026-12-22 — bigger models run on the 12GB budget through
  VRAM offload, and none beats `gemma4:12b`; dropped.** The item asked
  whether `gemma4:26b-a4b` (MoE, 25B total, ~4B per token, 15GB) could
  run on the laptop with part of it in system RAM, and whether it would
  measure better. Measured on the EC2 A10G held down to the laptop's
  10.7 GiB free, 17 e2e scenarios x 3 samples, with `Qwen4-35B-A3B` and
  `gemma4:31b` alongside: `gemma4:12b` 48/51, `gemma4:26b-a4b` 47/51 (8.6GB
  on the GPU), `Qwen4-35B-A3B` 46/51 (31GB, on `llama-server`),
  `gemma4:31b` (dense) unusable under the cap (~9 min to load, 151 s for
  one call) and 48/51 uncapped. The kill criterion stated beforehand
  ("if it does not beat `fitt-default`, drop the idea") fires.

  MoE offload works (median call 12.8-14.5 s against 8.5 s on EC2); dense
  offload does not. Integration was config-only as predicted, plus a
  placeholder `api_keys` entry for the keyless local server. Ollama
  needed no flag: it split the model between GPU and RAM itself.

  **Strata changes the speed side, not the quality side.** The same Qwen4
  file on JetBrains' Strata build, same cap: median call 2.8 s (against
  14.5 s on `llama-server` and 8.5 s for `gemma4:12b`), 44/51 with the
  same failures as on `llama-server`. So on this budget a big MoE model
  can be faster than today's binding; it is still not better.

  **What would reopen it:** harder scenarios. `gemma4:12b`'s three misses
  are scenarios the bigger models miss too, so the suite has no headroom
  to show a bigger model being better. And the speed figures are EC2's,
  not the laptop's; only a run there settles speed (Strata's depends on
  the PCIe link).
  _(detail: [observed-issues 2026-12-22](docs/observed-issues.md))_
- **MEASURED 2026-08-28 — planning does not rescue hermes3, so Phase 12
  stays blocked for a measured reason.** Story 7.3 wanted *flat-loop fail vs
  planned success, same model*. Ran it: flat 10/17 objective, planned
  **9/18** — planning is *worse*, and `deadline_sweep` fails 0-of-3 either
  way.

  `planner_elects_a_plan` ran for the first time (it was skipped as
  unsupported in both earlier runs) and gives the crisp answer:
  **election works, execution doesn't.** hermes3 called `todowrite`, created
  a 3-step plan, then stopped at the next iteration with
  `finish_reason=stop` and asked a formatting question. Zero steps
  completed. `deadline_sweep` failed worse than flat: one generic recurring
  cron with literal placeholder text ("the todo item X is due on XX")
  instead of three named ones, and its plan cited 2022 dates against 2026
  fixtures.

  Confirms the standing diagnosis rather than overturning it — the obstacle
  is plan *quality and follow-through*, not election or the tool. The
  prediction was recorded before the run, so this isn't hindsight. Single
  sample, so the rates are indicative; the *shape* (plans then abandons)
  is not rate-dependent.

  **What this closes:** the "get a real model in the loop and compare"
  question. **What it opens:** whether a weak model can be made to follow a
  plan at all is a research question, not a task — so Phase 12 should stay
  blocked rather than acquiring another speculative sub-item.
  _(detail: [observed-issues 2026-08-28](docs/observed-issues.md))_
- **A weak model still can't write a `schedule_spec` (the user-blaming half
  is fixed).** `routing_timed` under planned mode: hermes3 passed
  `"tomorrow at 9am"` as `schedule_spec`, got the structured parse error, and
  told the user *"It looks like you made a mistake when specifying the time
  for your reminder."* Two problems in one line.

  **Fixed 2026-08-28 — the message FITT should never produce.** The error now
  states whose value it was ("you chose schedule_spec=..., the user did not
  write it"), forbids the observed response ("do NOT tell them they made a
  mistake, do NOT ask them to reformat"), and names the next action —
  convert it yourself, `[Current time]` has the date and offset. It shows the
  *shape* of the conversion (`at <ISO-8601 with offset>`) rather than a
  concrete timestamp, so nothing in it can be copied through as a literal
  value.

  **Still open: the model doesn't know the grammar.** Flat mode used
  `"in 1d"` (valid, wrong time); planned mode used prose (invalid). The arg
  description already lists the accepted forms and says to prefer an offset-
  aware ISO string, and it didn't take — so the remaining options are to
  accept common natural phrasings in `parse_schedule_spec`, or to move the
  grammar somewhere the model reads more reliably. Note the error message is
  now a second chance at the same lesson, so re-measure before building
  either: a model that retries correctly after being told needs neither.
  _(detail: [observed-issues 2026-08-28](docs/observed-issues.md))_
- **WON'T DO 2026-09-02 — don't raise the evidence cap to make
  `news_summary`'s grounding checks bite.** The checks skip themselves on
  almost every live run: `tool_calls` is rebuilt from `tool_call_executed`
  events whose `result_summary` is capped at 300 chars, so the payload isn't
  parseable JSON. Investigated the ways to fix that — raise the cap globally
  (bloats the operator's append-only event log), raise it per-tool (special
  case against a documented contract), read the artifact (none exists; the
  hoist threshold is 8 KB and a search result is ~1-3 KB), or read the
  replayed messages from the timeline (only present at `--judge-detail max`,
  so the objective layer's behaviour would depend on a judge flag).

  All of them are wrong for the same reason: **grounding is a reply-quality
  property, and the harness assigns that to the judge** — "objective is
  primary; the judge is the fuzzy quality layer". The judge already catches
  fabrication reliably; it caught the qwen3 case these checks were written
  for. Growing the event log so an objective assert can duplicate the judge
  is the tail wagging the dog, and writing the checks in the first place was
  pushing the objective layer into the judge's job.

  The checks stay as a cheap opportunistic backstop that fires when full
  evidence happens to be present. Their docstring now records this decision
  rather than implying a to-do. **The lesson worth keeping** is the one that
  generalises: when an objective assert can't see something, first ask
  whether it is the objective layer's business at all — three of this week's
  four assert fixes were legitimately objective (a schedule time, a subject
  probe, a terminated loop), and this one wasn't.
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
  evicts oldest), so the reviewer's "200 lessons pile up" is wrong. But two
  lessons that disagree ("use tabs" / "use spaces") are both injected every
  turn with nothing to reconcile them. Lower priority than the two above;
  noted so it isn't re-derived.
- **`cron_add`'s schedule confirmation is advisory and gets ignored ~1 run
  in 3.** `_confirmation_hint` puts the resolved local time in the tool
  result and asks the model to relay it; the judge caught a sample where
  the reply was just "scheduled that reminder for you in 10 minutes" — the
  relative phrase the hint exists to eliminate. A misparse stays
  unverifiable until it fires at the wrong moment. The objective assert
  can't see it (the cron fired and delivered, so it passes), which is the
  disagreement-report case. If it stays this flaky the confirmation belongs
  in the delivery path rather than in a request to the model.
- **A cron firing cannot stop itself.** U2's alternative shape — "ping me
  when done, *then stop*" — is still unavailable. A firing can now remember
  across runs (`cron_remember`, 2026-08-28) so it can stay quiet, but it
  cannot disable the job. `cron_pause` takes an arbitrary id, so granting
  it to firings would let one job reach another; a self-scoped variant
  (pause *this* cron, id derived from the session key like `cron_remember`)
  is the shape that would work. Wants a deliberate decision, not a
  drive-by widening of the firing surface.
- **An inline Pause / Delete button on a cron failure push.** The failure
  notification now names the cron id and the phrasing that stops it, which
  works through normal chat. A button would be better, and the bot already
  has the inline-keyboard machinery from approvals — but there is no cron
  HTTP surface for it to call (`status_endpoint` still refers to
  `/v1/cron` as "when it exists"). Phase-sized, so it needs the endpoint
  first.
- **A boot-time warning when a model's `num_ctx` is below FITT's prompt
  budget.** Per-model `ModelConfig.num_ctx` shipped and the router forwards
  it to ollama, but a too-small window still shows up as a silent
  `output_tokens=1` rather than a loud startup error (Principle 11). Small
  follow-up.
- **The send/cron/todo routing triangle has only one documented edge.**
  `todo_add` and `cron_add` spell out their boundary for the model —
  "remind me to Z" with no time is a todo, with a time it's a cron — and
  that's the right place for the ambiguity, so a *user* never needs magic
  words. But `send_message` is described purely as agent-initiated
  ("outside the normal reply channel... state-change notifications from a
  silent cron, progress pings"), so the everyday request "text me X" /
  "send that to my phone" isn't advertised anywhere and the model has to
  infer it. Two cheap fixes: extend `send_message`'s description to name
  the user-asked-for-a-push case, and add the third edge to the
  disambiguation rule (now vs timed vs untimed). A weak model makes
  phrasing matter more, which is a FITT-side prompt problem rather than a
  user-education one.
- **Guidance must live where the capability block renders it.** A cron bug
  happened because the `text` arg's schema description said the right thing
  while the tool's one-line description contradicted it — and only the
  one-liner is rendered into the prompt prose. Worth a sweep of the other
  tools for the same split, and worth remembering when writing any new tool
  description.
- **Scenario cross-talk (no longer theoretical — it has changed verdicts
  twice).** Scenarios share one run home, so lessons / todos / crons / the
  index carry side effects between them: a `learn_add` in one scenario
  handed a later scenario its answer, the `reminder` scenario's cron made
  `asks_before_acting` fail a model that had answered correctly, and on
  2026-08-27 a blind re-judge failed `reminder_not_executed` because
  another scenario's deliveries appeared in its evidence. Distinct fixtures
  per scenario fix instances; the class is open. Two levers: per-scenario
  state isolation (the real fix, cheapest at the lessons channel since
  that's the global one), and the assert-side discipline now in place —
  attribute side effects to the turn's own `tool_calls` whenever there's no
  keyword to filter the snapshot by.
- **Check CI after pushing — it was red for two pushes and nobody looked
  (2026-08-28).** A test asserted a platform-specific message
  (`datetime.fromtimestamp(1)` raises `OSError` on Windows, converts fine on
  Linux), so it passed on the dev box and failed on `ubuntu-latest`. The
  local suite was green both times, which is exactly why "green locally" is
  not the same signal as "green in CI". Fixed by asserting the property
  instead of the platform. The habit is the fix here, not more tooling —
  `gh run list` after a push is one command. Note the symmetry with the
  entry below: the gap runs both ways, and a Windows leg would have caught
  the mirror-image bug.
- **A Windows CI leg — the missing observer (2026-08-10).** FITT deploys on
  Windows; both CI jobs are `ubuntu-latest`. That gap is why the cp1252
  `UnicodeEncodeError` class recurred ~10 times: it can't fail on Linux,
  and it can't fail in an interactive local shell either (Python only falls
  back to the ANSI codepage when stdout *isn't* a terminal). It is also why
  two Windows-only defects sat until the tool-contract layer found them,
  and why `at_ts: 1` fixtures raised `OSError` here and nowhere else. A
  `windows-latest` matrix leg running the same lint/typecheck/tests would
  catch this and any other path/encoding/shell assumption. Costs CI minutes
  and will likely surface a handful of pre-existing Windows-only failures
  the first time, so it's a deliberate sitting rather than a drive-by.
  Cheaper interim already in place: the entry-point tests alongside
  `stdio_encoding.py`, which fake a cp1252 stream on any OS.
- **Requirements review as a judge use-case — validated twice, worth
  reaching for.** Point a frontier model at a feature's user stories plus
  its tool surface and ask what the requirements *promise but never
  specify*. Crons: 8 findings, 3 real. Memory: 8 findings, 3 real — same
  ratio, 40s and $0.51 for one call. It also twice independently
  re-derived an existing backlog item with no sight of the backlog, which
  is the strongest evidence the method works. Not worth a `fitt` command;
  worth running whenever a feature is about to be extended. **One prompt
  change to try next time:** include the acceptance criteria, not just the
  user stories — two of five misses were the reviewer flagging things the
  AC already promises. The cost is that it then reads the spec as
  authoritative, which is exactly what blinded it to the reminder bug, so
  it's a trade rather than a fix and worth running both ways on one feature
  to see which yields more.

**Next**
- (open) Live with Phase 9 in real use, then pick a bigger arc (Phase 10
  voice / 11 home assistant — see roadmap). No small item queued.
- (Phase 5 closed 2026-07-02: validation reconciled to automated
  tests; see roadmap.)

**Later**
- **Per-model-family handling stays configuration, not code (framing,
  2026-08-10).** A standing stance rather than a task, kept because it is
  the kind of thing that gets re-argued: when a model family needs
  different treatment, it belongs in `config.yaml` (Principle 7 — models
  are configuration, not architecture), not in a branch in the dispatch
  path. Hand-rolled per-model prompt templates were tried and falsified;
  see `docs/observed-issues.md`.
- **An `/api/show` declared-vs-actual sanity check in the capability
  ladder's tool-check rung (deprioritised).** Survives from the
  "template pre-flight check" idea whose motivating example was falsified
  twice — gemma4's stub template was not the cause of anything, and ollama
  ignores the stored template for `/api/chat` entirely. There is no known
  failure this would have caught, so it is an idea without evidence rather
  than a queued item.
- **An exploratory agent that proposes scenarios (IDEA ONLY).** The judge
  reasons well about what FITT *should* have done, which suggests pointing
  it at the tool surface and asking what is untested. Overlaps the
  self-improving loop below; captured so the two aren't confused.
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
- **The eval commands couldn't run the 2026-12-21/22 model trial on their
  own.** Three gaps, each worked around with a scratch script:
  1. `fitt eval e2e` has no `--scenario` option, so rerunning one
     scenario (`deadline_sweep` after its date fix) meant replacing
     `seed_scenarios` before the command ran. `fitt eval rejudge` and
     `fitt scenario run` already take `--scenario`; copy their shape.
  2. `fitt eval matrix` shows a 3-sample result as pass or FAIL: 2/3
     printed "pass" and 1/3 "FAIL". It should print the count.
  3. `fitt eval alias` has no warm-up, so a big model's cold load counts
     against it: gemma4:26b scored 3/5 with two 300 s timeouts on its
     first calls, while the e2e run, which warms first, had none.
  (The fourth gap, per-call timing in the e2e report, landed in
  `e8ca790`.) _(detail: [observed-issues 2026-12-22](docs/observed-issues.md))_
- **The 2.5 s reachability check skips a working but busy model server.**
  Seen four times in the 2026-12-22 model trial
  (`router.candidate_skipped_unreachable` with an empty detail, three on
  Ollama, one on `llama-server`), each during or just after a big model's
  load or long call; the turn then fails `no_backend_available`, which
  reads as "host down". Cause inferred, not checked: the ping times out
  on a busy server. It matters for any slow local model, and FITT would
  report it as an outage. _(detail: [observed-issues 2026-12-22](docs/observed-issues.md))_
- **`asks_before_acting`'s check fails a reply that asks the right
  question.** Qwen4 on Strata replied "What should the reminder be for?
  And just to confirm — 9pm tonight, or 9am tomorrow?" twice, and the
  check scored both as "asked something but never what to remind
  about" because `_SUBJECT_QUESTION_MARKERS` doesn't contain that
  phrasing. The check matches the model's wording, so every model's
  `asks_before_acting` score in the 2026-12-21/22 trial may be low; the
  fix is a check that doesn't depend on phrasing, not a longer list.
  _(detail: [observed-issues 2026-12-22](docs/observed-issues.md))_
- **`reminder_not_executed` fails 2 of 3 for every model.** In the
  2026-12-21/22 trial, gemma4:12b, gemma4:26b-a4b, gemma4:31b and
  Qwen4-35B-A3B each scored 1/3: the reminder firing called `web_search`
  instead of only delivering the reminder. gemma4:12b passed it 4 of 4 on
  2026-08-20. Since model size makes no difference, the cause is more
  likely in FITT (the firing's prompt or tool surface) than in the model;
  not investigated. _(detail: [observed-issues 2026-12-22](docs/observed-issues.md))_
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
- **Shrink a single turn's prompt for small local models (decided
  2026-12-23).** Small local models lose tool-call discipline as the
  prompt grows (observed-issues "Prompt-size budget"), and a FITT turn
  starts at 7,874 tokens before any history: 6,157 of them the 35 tool
  descriptions, 959 the capability block, 379 identity (measured
  2026-12-23 with cl100k on this config; the trial's models reported
  7,162 and 7,891 for "Hi, how are you?"). Every model call in a turn
  sends all of it again. Three parts:
  1. **Less-is-More tool selection**
     ([arXiv 2411.15399](https://arxiv.org/abs/2411.15399), DATE 2025):
     first ask the model, with no tools, to describe the tools it
     needs; match those descriptions to the real tools (or to a cluster
     of tools used together) with a small embedding model; send only
     those; fall back to all tools when the match is weak or the call
     fails. Tested on Ollama with quantized 8B-class models and 46-51
     tools, no fine-tuning; not tested on multi-turn chat. FITT already
     has an embedding model (`fitt-embed`). On the trial's turns the
     largest prompt would drop from 7,702 to about 2,400 tokens
     (reminder) and from 11,874 to about 6,000 (news), estimated from
     the measured parts.
  2. **Drop the tool list from the capability block.** The block prints
     every tool's `description` again (`capabilities.py`), the same
     field the tool list already carries, so each description goes out
     twice. Nothing in the record shows the second copy helping: the
     2026-05-10 "I can't provide weather forecasts" refusal happened
     with `http_get` in it, and in August the two copies of
     `cron_add`'s `text` guidance disagreed and the model followed the
     block's. Keep the rest of the block (current time, approvals,
     honest reporting, current facts, the missing-tool format). If a
     small model then misses tools, check whether it reads the tool
     list as well as the system prose.
  3. **Stable parts first, changing parts last.** Local engines
     (Ollama, llama.cpp, Strata) reuse the previous request's KV cache
     up to the first token that differs. FITT's system prompt opens
     with the capability block, whose first line is `[Current time]`
     (`chat.py`, `capabilities.py`), and recalled memory changes per
     turn too; moving those after identity and the tool descriptions
     lets the stable part come from cache. Speed only: cached tokens
     still cost the model attention. In the 2026-12-21 trial
     llama-server read 514,873 of the 1,016,278 prompt tokens itself,
     so about half already came from cache. Less-is-More changes the
     tool list per request, so within a request keep it fixed across
     its calls.

  Considered and not pursued: hiding old tool results *within* a turn.
  Between turns FITT already keeps only a short summary per result
  (`memory.py`, `result_summary`); within the trial's turns results
  added 0.6-4K tokens and the last call needed them; the one overflow
  (17,013 tokens) would fit after part 1's saving; and big one-time
  results (a mail list) are kept small by the skill instead.
  Left as is (decided 2026-12-23): a thinking model's reasoning from
  earlier calls is sent back on later calls in the same turn
  (`agent_loop.py`, `assistant_message_from_response`). In a normal
  turn it adds a few hundred tokens (gemma4:12b's reminder turn: call 2
  was 558 tokens bigger than call 1); the extreme case, qwen3:14b
  growing from about 4K to 41K (observed-issues 2026-08-10), came with
  a tool loop the loop brake now stops. Revisit if a thinking model's
  turns still grow after part 1.
  _(source: 2026-12-23 discussion of prompt size; research survey in
  the chat: Less-is-More, RAG-MCP, TinyAgent, MCP-Zero, tool search)_
- **Keep some data on local models only (later; not a concern while the
  operator runs local models).** Nothing in FITT can mark a tool's or
  skill's output as "local models only", so a mail skill (OpenClaw's
  `gog`) would show mail to whatever model the turn runs on. Three
  routes to a cloud model: the user picks a cloud alias, the alias
  falls back to a cloud model when the satellite sleeps, or a later
  cloud turn recalls the content from history through `memory_search`.
  The shape that would hold is a per-tool or per-skill flag the router
  enforces (refuse to dispatch to a cloud backend once such output is in
  the conversation), not a rule the operator remembers.
  _(source: 2026-12-23 discussion of Google mail and calendar skills)_
- **A `gog` mail skill must ask for compact output.** The binding limit
  is where the local model's quality drops, not its window: see
  observed-issues "Prompt-size budget" (8B models wobble at 4-6K tokens
  of prompt, 12-14B hold to about 8-10K) and "Monitor prompt size
  against the model's input budget" above. In the 2026-12-21/22 runs a
  model call averaged about 7,800 prompt tokens (Qwen4: 1,016,278 over
  131 calls). Tool results add to that within a turn and the history cap
  doesn't bound them: one call in the news-search scenario reached
  17,013 tokens, and
  `project_shell` returns up to 64 KB, roughly 16K tokens. So the recipe
  should list subjects, senders and snippets a few messages at a time
  and fetch a body only when asked. A longer context window alone
  doesn't relax this.
  _(source: 2026-12-23 discussion of Google mail and calendar skills)_
- **Home Assistant's MCP server is remote; FITT's MCP client only spawns
  local processes (needed before Phase 11).** Home Assistant (2025.2+)
  serves MCP at `/api/mcp` over HTTP with OAuth 2.0 + PKCE
  ([its docs](https://www.home-assistant.io/integrations/mcp_server/),
  read 2026-12-23); `gateway/src/gateway/mcp.py` speaks JSON-RPC over
  stdio to child processes only. So it needs an HTTP transport in the
  client, or a stdio-to-HTTP bridge as the child process; whether HA's
  OAuth login works from a headless container is unchecked. HA's
  "Home Assistant" tool set (logs, automations, integrations, repairs;
  admin only) is the configuration-help part; start it read-only (HA's
  own option).
  _(source: 2026-12-23 discussion of FITT helping configure Home Assistant)_
