# Run each iterate round in a fresh orchestrator, with server-mediated phase-1 release

Part of #39. Follows #56 (spike) and #53 (phased disclosure, which adds the round token, the dispatch record and `sdlc_review_register`).

## Description

#56 established, from runs on the Claude Code CLI, that an iterate round can run in an orchestrator subagent with a fresh context:

- a subagent spawns reviewers at depth 2;
- it messages them a second time with their context intact;
- it reaches the same `sdlc` server.

In a three-round comparison on the same issue, the main thread's peak context fell from 162k to 34k tokens and its spend by 91%, with whole-run spend about even. The spike also found that the `SendMessage` phase-2 path is asynchronous: the reviewer's reply is delivered only at the dispatcher's next tool round, so an orchestrator that ends its turn first loses the reply to the main thread. Its prototype of **server-mediated release** removes the second message: the reviewer submits its phase-1 findings to the server, which records them and only then returns that reviewer's seeded subset.

This issue ships both.

### 1. Server-mediated release

Build it on #53's dispatch record (`<review dir>/dispatch/<token>/round.json`). Under #53's contract `sdlc_review` mints the token and writes the round's document and seeded paths, and `sdlc_review_register(token, reviewers)` adds the reviewers. The spike's prototype differs: its `sdlc_spike_register(document, reviewers, seeded_document=None)` (named `sdlc_review_register` when the spike ran) takes both paths itself and mints and returns the token, so moving the minting into `sdlc_review` is the one change to what the spike ran. Add:

- **`sdlc_review_submit(token, reviewer, findings)`**, called by a reviewer when its blind review is finished.
  - The server writes `<reviewer>.phase1.json` (the text, its SHA-256 and a timestamp), then returns a receipt line (`Phase 1 recorded: <reviewer> sha256:<16 hex> at <time>`), the phase-2 message read from `review.md` at call time, that reviewer's seeded findings with their bodies, and the `Rejected in earlier passes` ledger.
  - It refuses: an unknown token or reviewer (`Refused (token)` / `Refused (reviewer)`); a second submission with different findings (`Refused (phase1-recorded)`; an identical one returns the same release); and an empty one (`Refused (findings)`; `none` is the empty answer).
  - A reviewer with no seeded ids is told its review is complete; `sdlc_review_dispose` refuses an empty block, so its `phase2` stays `null` in the dispatch record, and that is its normal end state, not a reviewer that failed to finish.
- **`sdlc_review_dispose(token, reviewer, dispositions)`**, which records the disposition block. It reads only lines of the block's five-field shape (an id, `|`, a disposition word), so bullets, backticks and fences are tolerated and an evidence line quoting a pipe adds no id. It refuses, without recording, so the reviewer can resubmit: while the reviewer's phase 1 is not on record (`Refused (phase1-missing)`); an empty block or a disposition word other than `close`, `reject`, `carry` or `reopen` (`Refused (dispositions)`); and a block that lacks a line for a routed id (`Refused (missing)`, naming the ids). It refuses a block that names an id twice, or an id not routed to that reviewer, naming them (`Refused (dispositions)`), except a `reopen` line whose id is in the seeded document's `Rejected in earlier passes` ledger, since ledger ids are not routed. It refuses a second recorded block (`Refused (phase2-recorded)`). The record holds exactly one disposition per routed id, or is absent, never partial.
- **Both submissions are retry-safe and written atomically.** `sdlc_review_submit` builds its release before writing the record, so a failure to build it leaves no record; a retry whose findings hash to the recorded SHA-256 returns the same release (a reply lost to the reviewer's compaction is recoverable), and only a different submission is refused. Each record is written to a temporary file and linked into place, so it is whole or absent.
- **Registration validates everything before it writes anything**, so a refused registration leaves no `dispatch/<token>/` behind. Reviewer ids become file names, so it refuses one outside `[A-Za-z0-9][A-Za-z0-9._-]*`; it refuses an empty reviewer list, an entry lacking a `reviewer` or a `role`, a `role` that is not a string, and `seeded_ids` that is present but not a list of distinct strings (`null`, a bare string, or a repeated id, which would count twice in a disposition's `(n/n)`); all of these are `Refused (reviewers)`. The seeded document must exist as a round document `.sdlc/reviews/<target>/review-<#>/round-<k>.md` of the server's own working directory (`Refused (seeded_document)`). The round document must be one too (`Refused (document)`), but need not exist yet, since it is written after the reviewers return. Seeded ids the seeded document does not hold, or seeded ids routed on a fresh round, are `Refused (seeded_ids)`. Each check stops a round being registered that no later call can find or serve.
- **Each reply names the caller's next step for its transport**: the MCP tool on the server, the mailbox command on the fallback.
- **What the server enforces is the order of the two calls and the record of when each landed, not that a review happened first.** Any non-empty submission, a placeholder included, unlocks the release, and anything holding the token and a reviewer id can submit on a reviewer's behalf. During phase 1 a reviewer can also reach seeded or sibling text through other tools on the same server: `sdlc_review_findings` returns any finding of a document under `.sdlc/reviews/`, and `sdlc_review --verify <#>` injects the seeded document's outline, and a dispatch record read in full carries every reviewer's phase texts. The spike's `sdlc_review_dispatch` returns ids and stamps only until every reviewer's phase 1 is on record. Decide whether the submit tool's server withholds the fetch tools from a reviewer whose phase 1 is not on record, or whether the brief's prohibition stays the only guard for them.
- **`sdlc_review_consolidate(token)`** (#53) reads each reviewer's phase records beside the dispatch record. It returns, per reviewer, its seeded ids, its phase-1 findings and its dispositions. A reviewer that never submitted either phase is reported, and its seeded ids fall back to `carry` exactly as the review skill's step 7, item 4 (re-send missing ids once, then `carry`) does today.
- **Step 8's rediscovery weighting** may rest on the record. A reviewer whose phase-1 findings were recorded before its seeded subset was released earns the outranks-close weight, whatever client ran it. The pass header's `Phase-1 blindness` line records which path each role used: `server` for the record, `structural` for `SendMessage`, `instructional` for an inline role.
- **The phase-1 brief** gains the reviewer's id and the token, and the instruction to call `sdlc_review_submit` when finished. It keeps the `.sdlc/reviews/` prohibition: the server proves when the seeded set was released, not that the reviewer never read the prior round some other way.
- **The fallback for clients whose subagents cannot reach the server** is the same registry behind a command (#56's `mailbox.py`): one Bash call that records phase 1 and prints the seeded subset. It needs no wait, because the release is a pure function of the record on disk.
- **The productised release and relay read the review document through `pr_state` accessors.** The spike re-parses two sections `pr_state` already parses: `release.rejected_ledger` beside `pr_state._REJECTED_SECTION`, and `relay._pass_line` beside `pr_state._PASS_LINE`. Add public accessors that return the ledger's text and the whole pass line, and use them. Likewise the spike's `prompts.verdict_lines` re-renders the lines `sdlc_iterate_round` prints from the same recorded verdict (its `Revert:` line had already drifted once): give the server one renderer over the persisted verdict that both the round tool and the relay call.
- **The release's write-once record comes from `iterate.write_json`.** The spike's `release._write_once` is a second atomic JSON writer beside `sdlc.iterate.write_json`, differing only in being create-only (`os.link`, raising `FileExistsError`) where `write_json` replaces (`os.replace`); the record-once guarantee rests on that. Extend `write_json` with a create-only mode (for example `exclusive=True`, publishing with `os.link`) and use it, rather than shipping two writers.
- **`SendMessage` stays as a path, not the default.** On it, the skill MUST say that the dispatcher stays active, polling with a short `sleep`, until every reviewer's phase-2 reply is delivered, and never ends its turn with a reply outstanding.

### 2. The orchestrator Execution model

Rewrite `iterate.md`'s **Execution model**, and the AGENTS.md text that repeats it, around #56's `driver.md` and `orchestrator.md`:

- **The main thread** runs steps 1–5 (start or resume, implement with the up-front gate, test, commit, the PR) and steps 8–10 (the batched confirmation, the finalize pass, the summary). The two points where the user is asked, and the history rewrite the user pushes, stay with the user.
- **Step 6 (round 1's fresh review and the freeze) stays in the main thread.** The orchestrator prompt is rendered from the last round document, which round 1 does not have, and the spike's prototype refuses to render it there.
- **Each round of step 7 runs in a fresh `general-purpose` orchestrator subagent**, foreground, never a fork. Its prompt is rendered from the records:
  - the issue, the PR, the review number and roles from the last round document;
  - the push policy and the last verdict from `state.json`;
  - `iterate.md`'s Invariants, Escalation and step 7, verbatim.

  Add a tool for it, `sdlc_iterate_orchestrator(<N>)`, so the rendering is the server's and cannot drift from the skill. The orchestrator asks nothing; every ask is an escalation it records. It hands back only `sdlc_iterate_round`'s reply and the round document's path, or `ESCALATED: <reason> — <detail>` with the recorded `resume_step`.
- **The main thread reads only the records between rounds**: a relay tool, `sdlc_iterate_status(<N>)`, prints the status, the recorded verdict, the pass line, any escalation and any pending confirmation. It never reads code, diffs, review documents or an orchestrator's prose, and where the prose and the relay disagree, the relay is right.
- **A dead orchestrator** is replaced from the records. If the relay's round count went up, the verdict decides. If the run escalated, go to step 10. Otherwise spawn one fresh orchestrator for the same round. A second death in the same round escalates with `resume_step="remediate"`. The count is a record, not the main thread's memory: add an `sdlc_iterate_record` event for an orchestrator death that counts deaths per round and escalates on the second (the stage counter cannot carry it, since any stage but `implement` and `test` escalates on its first failure; the spike's `driver.md` keeps the count in a file instead). The spike did not exercise the retry limit.
- **The orchestrator prompt's implement-feedback stage is the first thing to check.** The spike's runs used scripted remediation, so `orchestrator.md`'s implement-feedback stage, with its own approval gate turned into an escalation, never ran. No run used `orchestrator.md` or `driver.md` themselves either: the orchestrators were given hand-written probes equivalent to `orchestrator.md`, and the main thread a probe prompt rather than `driver.md`, so neither the rendered prompt nor the driver's dead-orchestrator rule has been given to an agent. Run one real round on a small PR from `prompts.py`'s rendering before relying on it.
- **The `subagent: support: none` front matter** and the "MUST NOT delegate a whole stage to a subagent" bullet go. The premise "a review run inside a subagent cannot do that" is recorded as checked and false on the CLI (#56).

### 3. Metadata on a resumed round

A round killed mid-review leaves its round metadata (`review-<#>/round-<k>.meta.json`; `review-<#>.<k>.meta.json` before the nesting) and no document, and in #56 the resumed round reused it, carrying the dead run's `captured_at`. Step 2 MUST rewrite a round's metadata whenever it writes the round, not reuse an existing file.

### Not covered

The IDE and desktop entry points were not tried by #56. The skill text keeps the `SendMessage` and inline fallbacks for clients where nested dispatch or server access is unavailable, and AGENTS.md says which entry points were verified.

## Motivation

The main thread carries the conversation, is compacted under the loop's feet, and in #56's three-round run re-read, on every request, a context that grew by 78k, 61k and 19k tokens over its three rounds. An orchestrator per round keeps the main thread at the size of the conversation and the relay. Server-mediated release makes phase-1 blindness a recorded fact rather than an ordering the dispatcher has to get right. It works in any MCP client whose subagents reach the server, survives compaction, and removes the polling that `SendMessage` needs from a subagent.

## Expected Outcome

1. `sdlc_review_submit` and `sdlc_review_dispose` exist with the refusals above, each a stable `Refused (<code>): …` tool error (#53's convention). Tests cover the following:
   - a submission records the text, its hash and a timestamp, and releases exactly the registered subset;
   - a second, different submission is refused, and an identical one returns the same release;
   - a disposition block missing a routed id, carrying an invalid disposition word, or empty is refused and not recorded;
   - dispositions before phase 1 are refused;
   - an unknown id in a registration is refused;
   - the phase-2 text released equals the skill's phase-2 message.
2. `sdlc_review_consolidate(<token>)` returns each reviewer's phase records, and step 8 reads its dispatch count and rediscovery weighting from them. The pass header's `Phase-1 blindness` line names the path per role.
3. `review.md`'s step 7 makes server-mediated release the default dispatch. It names the `SendMessage` path's stay-active rule, and keeps the inline fallback and the `.sdlc/reviews/` prohibition.
4. `iterate.md`'s Execution model, AGENTS.md and the README describe the orchestrator model.
   - `sdlc_iterate_orchestrator(<N>)` renders the round prompt from the records.
   - `sdlc_iterate_status(<N>)` is the relay.
   - The main thread's steps are 1–5 and 8–10.
   - A dead orchestrator is replaced from the records, with a second death in the same round escalating.
   - A test asserts the rendered prompt carries `iterate.md`'s Invariants, Escalation and step 7 verbatim.
5. A resumed round rewrites its metadata; a test covers a round directory holding a `.meta.json` without its document.
6. The prompt budgets cover the orchestrator prompt and the reviewer's submit reply; both are under 50,000 characters.
7. The mailbox fallback is a module behind a command, with the same refusals as the tools, and the skill names it for clients whose subagents cannot reach the server.
