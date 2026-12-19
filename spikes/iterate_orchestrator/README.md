# Spike: each iterate round in a fresh-context orchestrator subagent

This spike asks whether each `sdlc_iterate` round can run in its own orchestrator subagent, with a fresh context, while the main thread only talks to the user and relays state from the run's records. It also prototypes a second way to keep a reviewer's phase 1 blind, **server-mediated release**, that needs no second message. Every answer below comes from a real run. Each run names its environment and entry point, and nothing is claimed for an entry point that was not tried.

Everything here is prototype code. It is not packaged (`pyproject.toml` builds `src/sdlc` only), no shipped tool calls it, and it makes no shipped Python or tool changes (only `src/sdlc/AGENTS.md` and `skills/iterate.md` are edited, to correct the premise the spike disproved). The release tools are four extra tools that `release_server.py` registers on the shipped server, in-process.

## Verdict

- **The orchestrator is viable** on the Claude Code CLI for hosting, two-phase dispatch, the round tool, the hand-back and resume. `orchestrator.md`'s implement-feedback stage is untested, as are the IDE and desktop entry points: the runs remediated with scripted patches (see [Why a fixture and not a PR](#why-a-fixture-and-not-a-pr)), so running `orchestrator.md` on one real round is the follow-up's first check. Nor did any run use `orchestrator.md` or `driver.md` themselves: the orchestrators were given hand-written probes equivalent to `orchestrator.md` (`probes/cost-orch.md`, `probes/resume.md`), and the main thread a probe prompt rather than `driver.md`, so the rendered prompt (its polling clause, its register and submit instructions, its hand-back rules) and the driver's dead-orchestrator rule have not been given to an agent. The follow-up's first check is therefore one real round from `prompts.py`'s rendering. A depth-1 subagent spawns reviewers, messages them a second time with their context intact, and reaches the same `sdlc` server. One orchestrator per round ran three full review rounds and handed back only the round tool's verdict. The main thread then relayed from `state.json`, with its peak context at 34k tokens instead of 162k.
- **Server-mediated release is the better phase-2 path.** The `SendMessage` path works from an orchestrator, but its reply is asynchronous. It is delivered only at the orchestrator's next tool round, so the orchestrator has to poll. An orchestrator that ends its turn first loses the reply to the main thread, which happened in the first probe. With server-mediated release the reviewer stays one synchronous agent making two tool calls. The server enforces the order of the two calls and records when each landed, and the dispatch record already exists when consolidation starts. It does not prove that a review happened before the release (see its limits under question 8).
- **For #53:** `--continue` is unnecessary once rounds are hosted in orchestrators, which waits on the follow-up (the ruling states the dependency), and `sdlc_review_consolidate` should read the dispatch record from the server instead of taking it as an argument. The ruling and the exact edit to #53 are in [`recommendation.md`](recommendation.md). The follow-up issue is drafted in [`follow-up.md`](follow-up.md). Both are drafts: applying the edit to #53 and filing the follow-up are left to the maintainer, and both are owed before #53 is implemented.

## Environment

- **Claude Code 2.1.352**, model `claude-sonnet-5-5` for every agent at every depth. The CLI defaulted subagents to the session model.
- **Entry point tried: the CLI, headless (`claude -p`)**, launched by `runs.py` with `--output-format stream-json --verbose --strict-mcp-config`, so only the spike's `sdlc` server is connected. The headless main thread plays the iterate main thread. Every transcript (the main thread's and each subagent's, at every depth) is persisted and archived next to the run's stream.
- **Not tried: the IDE extensions and the desktop app.** They cannot be driven from this spike, and no result here is claimed for them.
- **Workflow subagents cannot nest.** The agent that ran this spike was itself spawned by a workflow step, and it has no Agent tool: `ToolSearch select:Agent,Task` loads only `SendMessage`. So an orchestrator must be spawned by a session's main thread, or by an Agent-capable subagent, not by a workflow step. That is why every run here is a headless session of its own.

The raw transcripts and the fixtures they ran in stay outside the repository, because they quote whole skill payloads. The reports derived from them are in [`evidence/`](evidence/): each run's `<run>.cost.json`, the `<run>.blindness.txt` reports of the four runs with a seeded set, the cost arms' `<run>.rounds.json`, and `release-1`'s dispatch record (`release-1.dispatch/`), as that run's server wrote it. That server still stored a `missing` field in the phase-2 record, which the branch's `release.py` has since dropped (a phase-2 record is now written only when it answers every routed id, so it holds just `submitted_at`, `sha256` and `dispositions`); re-running `release-1` today writes the record without it. The table names each run, with its list cost from the `usd` of its `evidence/<run>.cost.json`:

| Run | What it tests | Cost (USD) |
|---|---|---|
| `nested-1` | nested Agent, `SendMessage` from depth 1 to depth 2, MCP at both depths | 0.54 |
| `wait-1` | question 2 on the fixture: two-phase dispatch from an orchestrator by `SendMessage`, with the orchestrator staying active for the reply | 0.27 |
| `release-1` | question 8 on the same fixture and reviewer brief: server-mediated release, plus an out-of-order call | 0.28 |
| `escalate-main` / `escalate-orch` | the first pair of three-round runs; both escalated at round 3 on the scope check (see question 4) | 1.07 / 1.13 |
| `cost-main` / `cost-orch` | the cost comparison: three rounds hosted in the main thread, then one orchestrator per round | 1.44 / 1.63 |
| `resume-killed` / `resume-resumed` | question 6: a round killed mid-review, then resumed by a fresh session from the records | 0.45 (resumed) |

## What was built

| File | What it is |
|---|---|
| `orchestrator.md` | The round orchestrator's prompt for a real iterate round: revert, implement-feedback, commit, `review --verify` with the reviewers dispatched by either phase-2 path, and `sdlc_iterate_round`. It hands back only the round tool's reply and the document path. |
| `driver.md` | The main-thread protocol that replaces `iterate.md`'s step 7 loop: render a prompt, spawn an orchestrator, relay, decide. It also covers what to do when an orchestrator dies. |
| `prompts.py` | Renders `orchestrator.md` from the records: the issue, the PR, the review number and roles from the last round document, the push policy and the last verdict from `state.json`, and `iterate.md`'s Invariants, Escalation and step 7, verbatim. |
| `relay.py` | What the main thread reads between rounds, auto-optimize's `status --brief`: the status, the last verdict as recorded, its pass line, any escalation, and any pending confirmation. |
| `release.py` | Server-mediated release. It registers a round (a token, plus each reviewer's id, role and seeded ids), records a phase-1 submission (text, SHA-256 and timestamp) and only then releases that reviewer's seeded subset and the phase-2 instructions, refuses dispositions until phase 1 is on record, and returns the dispatch record. A registration with no reviewers, an entry lacking a `reviewer` or `role`, or a seeded document that is missing or is not a round document `.sdlc/reviews/<target>/review-<#>/round-<k>.md` of the working directory is refused with nothing written. A retried submission with the same findings returns the same release; a disposition block that is empty, carries an unknown disposition word, names an id twice, names an id not routed to the reviewer (a `reopen` of a ledger id excepted) or lacks a routed id is refused without being recorded; the dispatch record withholds phase texts until every reviewer's phase 1 is on record. All of it is kept on disk under the review's `review-<#>/dispatch/<token>/`, each record written once and atomically. The phase-2 text is read from `review.md` at call time. |
| `release_server.py` | The shipped `sdlc.server.mcp`, unchanged, with four tools added: `sdlc_spike_register`, `sdlc_review_submit`, `sdlc_review_dispose` and `sdlc_review_dispatch`. |
| `mailbox.py` | The no-MCP fallback: the same registry behind a command line. See question 8 for why it needs no wait. |
| `fixture.py` | A local git repository with five planted defects in `inventory.py`. Subcommands: `build` creates the repository with its five planted defects, `seed` writes a hand-made round-1 paths-mode document, `gate` records issue #1's gate, and `patch <n> --remediates <ids>` applies a scripted remediation with its trailer. |
| `runs.py` | Launches a headless probe and archives its transcripts. `--kill-when` / `--kill-delay` kill the session partway through a round. |
| `transcripts.py` | `timeline` lists each agent's inputs in order. `blindness` reports where each subagent first saw a seeded finding's title, and fails when it has no title to look for. `cost` gives weighted tokens, peak context, cache rebuilds, and the run's USD and wall clock from its stream's `result` event. `rounds` gives cost and the main thread's peak context per round. |
| `probes/` | The prompts for every run. `brief-phase1.md` is the reviewer brief that `wait.md` and `release.md` inline, kept as the reference copy. |
| `mcp.json` | The hand-written MCP config of the first probe, `nested-1`; `runs.py` writes its own per run (`<name>.mcp.json`). |
| `recommendation.md` | The ruling on #53, with the exact edit to its text, as a draft for the maintainer to apply. |
| `follow-up.md` | The follow-up issue, drafted for the maintainer to file: the orchestrator Execution model and server-mediated release, including the submit tool. |
| `evidence/` | The reports derived from the runs' transcripts, and `release-1`'s dispatch record. |

### Why a fixture and not a PR

A real iterate round needs a PR, and the spike may not open one on the project. The iterate state tools work on a local fixture with `gh` unavailable: `sdlc_iterate_gate`, `_freeze`, `_check` and `_round` run on issue #1, and the freeze notes that the criteria were not hashed. So the rounds run in paths mode on `inventory.py`, and the harness is reduced as follows:

- remediation is a scripted patch (`fixture.py patch`), committed with its `Remediates:` trailer and checked with `sdlc_iterate_check`, instead of `implement-feedback`;
- the review runs without `iterate=True`, because its iterate spans call `sdlc_iterate_origin`, which needs a PR;
- one role (`general-purpose`) and one reviewer per role.

So the runs exercise hosting, two-phase dispatch, the round tool, the hand-back, the relay and resume. They do not exercise implement-feedback. `orchestrator.md` is written for the real round.

## The eight questions

### 1. Nested dispatch

**Yes, on the CLI.** In `nested-1`, the orchestrator (depth 1) spawned `rev1` (depth 2) with the Agent tool. The run's `subagent_stats` reports `max_depth: 2` and `spawned_by_subagents: 1`, with no `depth_limit` refusals. Every three-round orchestrator run dispatched its reviewers at depth 2 the same way (`cost-orch`: 3 orchestrators, 4 reviewers).

An orchestrator listed the main thread's tools except `Workflow`, `ScheduleWakeup`, `McpTaskCheck` and `PublishPlugin`, and it also had `WebFetch`, which the main thread lacked. A depth-2 reviewer listed the same tools as its orchestrator, the Agent tool included.

The IDE and desktop entry points were not tried. As noted above, a workflow-spawned subagent has no Agent tool at all.

### 2. Phase-1 blindness from a subagent

**Yes, with one caveat the skill must state.** `SendMessage` from an orchestrator to a reviewer it spawned resumes that reviewer with its context intact:

- In `nested-1`, asked to list every prompt it had received, `rev1` listed only its phase-1 prompt.
- In `cost-orch`, the round-2 and round-3 reviewers dispositioned the seeded set against their own phase-1 findings, and marked the defects they had rediscovered.

The transcripts show the seeded set only in the second message. `transcripts.py blindness` takes the seeded documents' finding titles as markers. For every reviewer in `wait-1`, `cost-main` and `cost-orch`, the spawn prompt carries none of them, and the first input that does is the phase-2 agent message (`evidence/<run>.blindness.txt`). A reviewer messaged by the main thread sees "The coordinator sent a message while you were working". A reviewer messaged by an orchestrator sees "Another Claude session sent a message while you were working: `<agent-message from=…>`". Reviewers acted on both.

**The caveat: the phase-2 reply is asynchronous.** `SendMessage` returns at once (`"Resuming agent …"`). The reviewer's answer arrives later as a task notification, queued for the sender's next tool round:

- In `nested-1`, the orchestrator ended its turn without another tool call, and the reply went to the **main thread** after the orchestrator had returned. The orchestrator never saw it.
- In `wait-1`, the orchestrator ran `sleep 20` with Bash after sending. The notification was delivered to it, as a `queued_command` attachment, at that tool round.

So an orchestrator on the `SendMessage` path must stay active with a polling loop until every reply is delivered, and `orchestrator.md` says so. The main thread has the same constraint today, but there it is masked: a main thread that ends its turn is re-invoked by the notification, whereas an orchestrator that ends its turn has returned.

### 3. MCP access

**Yes: one server connection per session, shared at every depth.**

- In `nested-1`, `sdlc_roles` answered identically at depth 0, 1 and 2.
- In the cost runs, orchestrators called `sdlc_review`, `sdlc_review_findings`, `sdlc_role_scope`, `sdlc_review_facets` and the `sdlc_iterate_*` tools.
- In `release-1`, a depth-2 reviewer called the spike's `sdlc_review_submit` and `sdlc_review_dispose`, and its orchestrator then read the record those calls wrote with `sdlc_review_dispatch`. While the two cost sessions ran concurrently, exactly two spike-launched server processes existed, one per session. This agrees with #53's note that subagents share the parent's connection.

One consequence for #53: the >50,000-character rule applies in subagents too. In `resume-killed`, the orchestrator's `sdlc_review --verify` return (129,890 characters) was saved to a file and read in pages. So phased disclosure is needed however rounds are hosted.

### 4. Hand-back shape

**The round tool's reply and the document path are enough. The main thread relayed every round from the records.** In `cost-orch` and `escalate-orch`, each orchestrator returned the verdict line, its `Gating:` and `Note:` lines, and the round document. After each return the main thread ran `relay.py`, which prints the status, the recorded verdict, the pass line, and any escalation or pending confirmation. It never read code, a diff or a review document. Its context peaked at 34k tokens over three rounds.

The relay is what makes the prose unnecessary. In `escalate-orch`, round 3's orchestrator stopped on an `ESCALATE (scope)` from `sdlc_iterate_check`, and answered with a paragraph instead of the verdict lines (that probe's hand-back rule did not cover escalation; `orchestrator.md`'s does). The main thread still got the full escalation, reason and resume step from the relay's `Escalated:` line. It also correctly declined to start a replacement orchestrator into an escalated run. `relay.py` replaces the orchestrator's prose with the state file, and `Recall:` and `Note:` lines come through `state.json`'s recorded verdict.

### 5. Where the user is asked

**The up-front gate and the batched confirmation stay in the main thread. So does implement's planning, which is the gate.** No run here had a user, so this answer is a design that the runs bear out, not a tested interaction:

- `resume-resumed` ended on `confirm`. The relay surfaced `Awaiting the batched confirmation: B1, B2` to the main thread, which is where step 8 asks.
- No orchestrator needed to ask anything: every ask became an escalation that the relay showed.

`driver.md` keeps steps 1–5 (start or resume, implement with the gate, test, commit, the PR) and steps 8–10 in the main thread. Steps 3–5 return 10–21 KB skills once per run, so moving them buys little. Step 6 (round 1, the freeze and the first verdict) ran in an orchestrator only in `cost-orch`, from the hand-written `probes/cost-orch.md`; a step-6 orchestrator would need its own prompt (no last round document to render from; a fresh review and the freeze), which the follow-up does not specify, so step 6 stays in the main thread. Handing stage 2's plan back for approval from a subagent was not tried. It would add a round trip for no saving, since the plan must reach the user anyway.

### 6. Failure and resume

These runs, and the files under `evidence/`, predate the nested review layout (#34), so the paths they report are flat: `review-1.2.md` is what is now `review-1/round-2.md`.

**A dead round leaves state that a fresh session resumes from; resuming needs no new state, though the retry limit does.** `resume-killed` killed the whole headless session 20 seconds after the round's `.meta.json` appeared, which was mid-way through the reviewer's phase 1. On disk, the state still recorded 1 round, the remediation commit stood (checked before the kill), there was no `review-1.2.md`, and the only residue was `review-1.2.meta.json`. A fresh session (`resume-resumed`) relayed, spawned one orchestrator with the same round prompt, and that orchestrator:

- wrote `review-1.2.md` at the same path (the next round is computed from the documents, not the metadata);
- recorded the round;
- handed back `confirm`.

One residue matters. The resumed orchestrator found the dead round's `review-1.2.meta.json` and **reused it**: it kept the dead run's `captured_at`. It was harmless here because HEAD had not moved. In general, a round's metadata can describe a state the round never reviewed, so a resumed round must rewrite it. It also means that `.meta.json` existing is weak evidence that a round was dispatched, which bears on #53's refusal rule (see the recommendation).

The orchestrator-only death, with the main thread surviving, was not isolated: killing a headless session kills every agent in it. `driver.md`'s rule for it rests on the same records: compare the relay's round count, retry once, then escalate, with the death count kept on disk (`deaths.json` beside the state) rather than in the main thread's context. That file is the one piece of new state the orchestrator model adds; no tool validates it, and the follow-up moves it into an `sdlc_iterate_record` event. The retry limit was not exercised: no run killed an orchestrator twice in one round. The escalated runs also showed the main thread declining to start a fresh orchestrator into a run whose state said `escalated`.

### 7. Cost

A **reduced** comparison: one issue (the fixture), three rounds per arm (a fresh round, then two `--verify` rounds, with a scripted remediation before each), one role and one reviewer, Sonnet, each arm run once. Weighted tokens use auto-optimize's weights, relative to one uncached input token: input 1, cache write 1.25 (5-minute TTL) or 2 (1-hour), cache read 0.1, output 5. They come from the persisted transcripts (`transcripts.py cost` / `rounds`), not estimates, and every figure in the table is in `evidence/<run>.cost.json` (whole-run rows, `usd`, `duration_ms`, and each orchestrator's `peak_context`) or `evidence/<run>.rounds.json` (the per-round rows, with `main_peak_context`). Both arms used the `SendMessage` path, so the comparison isolates hosting. Both ended identically: three rounds recorded, then `stop: max-attempts-per-finding` on the defect neither scripted patch fixes, with pass 3 at 1 blocking, 5 advisory, 2 closed and 2 added.

| | main thread hosts (`cost-main`) | orchestrator per round (`cost-orch`) |
|---|---:|---:|
| Weighted tokens, whole run | 934,035 | 985,683 |
| Weighted tokens, main thread | 821,397 | 73,559 |
| Main-thread peak context (tokens) | 162,331 | 33,673 |
| Main-thread peak context in rounds 1 / 2 / 3 | 77,950 / 139,433 / 158,754 | 28,791 / 30,401 / 32,117 |
| Weighted tokens per round 1 / 2 / 3, then after the last round | 248,851 / 357,546 / 286,999, then 40,640 | 206,488 / 331,149 / 425,131, then 22,915 |
| Orchestrator peak context, rounds 1 / 2 / 3 | — | 67,366 / 98,576 / 112,839 |
| Cache rebuilds on the main thread | 0 | 0 |
| List cost (USD) / wall clock | 1.44 / 260 s | 1.63 / 291 s |

How to read the table:

- **The per-round rows sum to the whole-run row.** The fourth figure is the spend on requests made after the last `sdlc_iterate_round` returned, the run's closing turns (`evidence/<run>.rounds.json`).
- **Whole-run spend is about even at three rounds.** The orchestrator arm is 5.5% higher in weighted tokens and 13% higher in dollars. Part of that is a deviation: round 3's orchestrator dispatched two reviewers instead of one, and the extra reviewer cost 32,957 weighted (`evidence/cost-orch.cost.json`). Without it the orchestrator arm comes to 952,726, 2.0% above the main arm, and its round 3 to 392,174. The rest is structural. Each orchestrator writes its whole context to the cache once, about 57k, 88k and 102k tokens at the 5-minute rate. The main arm instead re-reads, on every request, a context that grew by 78k, 61k and 19k tokens over the three rounds (its per-round peaks). That re-read grows with the number of rounds, so a longer run favours the orchestrator. That last point is an inference from the per-round figures, not a measurement past three rounds.
- **The main thread is where the difference is.** It spends 91% fewer weighted tokens and peaks at a fifth of the context. Its context stays flat (28.8k → 32.1k across rounds) where the main arm's grew by 78k, 61k and 19k.
- **No cache rebuilds in either arm.** A headless run has no quiet spells, so neither arm rebuilt. The main thread writes its cache at the 1-hour rate. After an idle hour, an interactive run would rewrite its whole context at weight 2: about 325k weighted tokens for the main arm's 162k context, against 67k for the orchestrator arm's 34k. That figure is computed, not measured. Orchestrators write at the 5-minute rate, but each lives only for one round of continuous work.

### 8. Blindness without `SendMessage`: server-mediated release

**Prototyped, and it works from a depth-2 reviewer.** In `release-1`, the orchestrator ran the following sequence:

1. It registered the round, and got `Round token: cfdfa64cfe54e305`.
2. It tried to dispose for `gp-1` before any submission, and was refused: `Refused (phase1-missing): gp-1 has no phase-1 findings on record. Finish your own review and call sdlc_review_submit first.`
3. It spawned `gp-1` with the same phase-1 brief as `wait-1`, plus its id and the token.
4. The reviewer reviewed blind, called `sdlc_review_submit` with its seven findings, and received `Phase 1 recorded: gp-1 sha256:ffcdfbd455b90c38 at 2026-12-18T14:47:58.346+00:00`, followed by the phase-2 instructions and its three seeded findings.
5. It dispositioned them (`B1 close`, `B2 carry` rediscovered as its F4, `A1 carry` rediscovered as its F1) and submitted them: `Dispositions recorded: gp-1 (3/3)`.
6. The orchestrator read the dispatch record: who was sent which ids, and each phase's hash and timestamp.

The reviewer's transcript shows the seeded titles first in input 4, the reply to its own submission (`evidence/release-1.blindness.txt`); the record it wrote is `evidence/release-1.dispatch/`. A unit run of `release.py` also showed that a second phase-1 submission with different findings is refused (`phase1-recorded`), as is a registration naming an id the seeded document lacks.

Compared with the `SendMessage` path on question 2's run (`wait-1` against `release-1`: same fixture, same brief, same seeded set):

| | `SendMessage` (`wait-1`) | server-mediated release (`release-1`) |
|---|---|---|
| Dispositions | B1 close, B2 carry (rediscovered), A1 carry (rediscovered) | the same |
| Reviewer calls | spawned, then resumed by a message | one Agent call; two tool calls inside it |
| Orchestrator waits for phase 2 | yes, polling with `sleep` until the notification is queued; the reply is lost to the main thread if it returns first (`nested-1`) | no: the Agent call returns when the reviewer has finished both phases |
| Evidence of blindness | the transcripts' input order | the transcripts, plus a server record: the phase-1 text, its SHA-256, and the timestamps of release and disposition |
| Out-of-order phase 2 | nothing prevents a seeded message being sent first | the server enforces the order of the two calls and records when each landed |
| Works without agent messaging | no (the skill's inline fallback is instructional only) | any MCP client whose subagents reach the server; otherwise `mailbox.py` |
| Survives compaction of the dispatcher | the dispatcher must remember who was sent what | the dispatch record is on disk |
| Weighted tokens / USD / wall clock | 149,763 / 0.27 / 62 s | 154,337 / 0.28 / 54 s |

Its limits are the ones the issue names:

- A reviewer can still read `.sdlc/reviews/` directly, so the phase-1 prohibition stays in the brief. The server proves when the seeded set was released, not that it was never read some other way.
- The order is all the server enforces. Any non-empty submission, a placeholder such as `none` included, unlocks the release, and anything holding the token and a reviewer id (the orchestrator does) can submit on a reviewer's behalf.
- Other tools on the same server reach seeded text during phase 1: `sdlc_review_findings` returns any finding of a document under `.sdlc/reviews/`, and `sdlc_review --verify <#>` injects the seeded document's outline; `release_server.py` registers both unchanged. `sdlc_review_dispatch` returns ids and stamps only until every reviewer's phase 1 is on record, so it no longer shows a sibling's findings or the seeded document's path early. The follow-up should decide whether the server withholds the fetch tools from a reviewer whose phase 1 is not on record.
- A client whose subagents cannot reach the server needs the fallback. The file mailbox the issue sketches turns out to need **no wait**: the release is a pure function of the dispatch record on disk, so the reviewer's own Bash call can run it. `python -m spikes.iterate_orchestrator.mailbox submit <review dir> <token> <reviewer> < phase1.md` records phase 1 and prints the seeded subset in one call, with the same refusals. Nothing has to be awake on the other side.
- The record is per round and lives beside the round document. A round abandoned mid-dispatch (question 6) leaves an orphan `dispatch/<token>/`, which a fresh registration simply supersedes.

## Recommendation

1. **Run every remediation round, and optionally round 1, in a fresh orchestrator, with the main thread relaying from `state.json`.** Rewrite `iterate.md`'s Execution model and AGENTS.md around it in a follow-up (drafted in [`follow-up.md`](follow-up.md)). The premise "a review run inside a subagent cannot do that" is false on the CLI: nested dispatch, a second message and MCP access all work at depth 2. It remains untested on the IDE and desktop entry points.
2. **Adopt server-mediated release as the phase-2 path, with `SendMessage` as the fallback.** On the fallback, the orchestrator must poll until every reply is delivered. The submit tool is specified in the follow-up.
3. **#53 drops `--continue`, and its `sdlc_review_consolidate` reads the dispatch record from the server instead of taking it as an argument.** The ruling and the exact edit to #53's text are in [`recommendation.md`](recommendation.md).

## Reproducing

From the worktree, with `PY="env -u VIRTUAL_ENV PYTHONPATH=$PWD uv run --project $PWD python"`:

```bash
uv run python -m spikes.iterate_orchestrator.fixture build <dir>
uv run python -m spikes.iterate_orchestrator.fixture gate <dir>
uv run python -m spikes.iterate_orchestrator.runs cost-orch <dir> spikes/iterate_orchestrator/probes/cost-orch.md --out <runs> --var "PY=$PY"
uv run python -m spikes.iterate_orchestrator.transcripts cost <runs>/cost-orch
uv run python -m spikes.iterate_orchestrator.transcripts blindness <runs>/cost-orch --seeded <dir>/.sdlc/reviews/inventory/review-1/round-1.md
```

`wait-1` and `release-1` also need `fixture seed <dir>` and `fixture patch <dir> 1`. `release-1` runs with `--server release`. The resume pair is `resume.md` run twice on one fixture, the first time with `--kill-when .sdlc/reviews/inventory/review-1/round-2.meta.json --kill-delay 20`, after the fixture has been brought to round 2 (`gate`, `seed`, then in-process `sdlc_iterate_round`, `sdlc_iterate_freeze` and `patch 1`).
