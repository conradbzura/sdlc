# #56 ruling on #53

This is a draft for the maintainer to apply: the spike edits no issue. Applying the edit below to #53 and filing [`follow-up.md`](follow-up.md) are left to them.

**Outstanding maintainer steps, before #53 is implemented:** (1) apply the edit below to #53's body, and (2) file [`follow-up.md`](follow-up.md) as a sub-issue of #39. Until (1) is done, #53's body still asks for `--continue`, and an implementer who reads #53 alone builds what this ruling drops.

The evidence is in [`README.md`](README.md) beside this file, and the derived reports it cites are in [`evidence/`](evidence/). Every run used Claude Code 2.1.352 on the headless CLI with Sonnet. The IDE and desktop entry points were not tried.

## Ruling

1. **The orchestrator is viable, so #53's `--continue` is unnecessary for rounds hosted in an orchestrator.** Drop Expected Outcome 5's `--continue` half and the `iterate.md` rule that sets it. In the orchestrator run (`cost-orch`), each round's `sdlc_review` return reached a context that had never seen an earlier one: the main thread held no review payload at all and peaked at 34k tokens over three rounds. In the main-thread run it peaked at 162k. No context sees a second `--verify`, so there is nothing for `--continue` to compress. A context compacted mid-round has a better recovery: a fresh orchestrator rendered from the records, which `resume-resumed` showed works. **This depends on the follow-up.** Rounds move into orchestrators only when [`follow-up.md`](follow-up.md) lands; until then the loop stays in the main thread, which is the accumulating context `--continue` was for (`cost-main` peaked at 162k tokens), and a main-thread loop has no `--continue`. The recovery the replacement text below offers a compacted main thread, calling the round's tools again, was not exercised by any run, and is labelled untested there. The maintainer may therefore order the follow-up before #53, or keep a main-thread-only `--continue` in #53 until the follow-up lands. Viability is also established on the CLI only. The five-round payload measurement stays. It now answers "how big is one round's payload" rather than "how much accumulates", so the budget becomes a per-round budget.

2. **`sdlc_review_consolidate` should read the dispatch record from the server, keyed by a round token minted at dispatch, instead of taking `reviewers=[…]` as an argument.** There are three reasons:
   - The record is what the follow-up's server-mediated release needs anyway. The submit tool records each reviewer's phase 1 against it, and an argument passed at consolidation would duplicate it, with nothing to stop the two disagreeing.
   - The record is written before any reviewer is spawned, so it does not depend on the consolidating agent remembering who was sent what. That memory is exactly what an orchestrator, or a compacted main thread, may have lost.
   - **`.meta.json` existing is weak evidence that a round was dispatched.** In `resume-killed`, a round killed mid-review left its `.meta.json` and nothing else. The resumed round then reused that file, with the dead run's `captured_at`. A registration made at dispatch time is the record that answers "was this round dispatched, and to whom". The metadata should be rewritten by the round that writes the document.

3. **The rest of #53 stands.** The phases, the under-50,000-character returns, the round-token header check, the listing, the refusals and the budgets are all needed however rounds are hosted. An orchestrator's `sdlc_review --verify` return (129,890 characters) was still saved to a file and paged (`resume-killed`).

## The exact edit to #53

Apply these replacements to #53's body. Quoted text is #53's current wording.

The token contract below is #53's, not the prototype's. The spike's `sdlc_spike_register(document, reviewers, seeded_document=None)` (named `sdlc_review_register` when the spike ran) takes the round and seeded document paths and mints and returns the token itself; under #53, `sdlc_review` mints the token and writes the document and seeded paths into the record, and `sdlc_review_register(token, reviewers)` only adds the reviewers. What moves is where the token is minted; the record's contents and the release built on it are the ones the spike ran.

### In "Phase 1: dispatch (`sdlc_review`)" — add to the list of what it returns

After the bullet "the full name of the phase-2 tool. …", add:

> - a **round token**, minted here and written under `<review dir>/dispatch/<token>/round.json` with the round's `Review document:` path and the seeded document. Step 7 MUST register the dispatch before spawning any reviewer: `sdlc_review_register(token, reviewers=[{role, reviewer, seeded_ids}])` adds who is sent which seeded ids. The record lives on disk, so it survives context compaction, a dead orchestrator and a server restart. #56's follow-up builds server-mediated release on the same record.

### Replace the "Phase 2: consolidate" paragraph that begins "It is called with two arguments"

Replace:

> **Phase 2: consolidate (`sdlc_review_consolidate`).** It is called with two arguments:
>
> - the round's metadata path;
> - a structured dispatch record, `reviewers=[{role, reviewer, seeded_ids}]`.
>
> The server refuses the call unless the round's `.meta.json` exists. That file is written by step 2, so it is the server-visible evidence that the round was dispatched. The server writes the dispatch record beside it, so the step-8 rule about "two reviewers that were dispatched that finding" rests on a record that survives context compaction and server restarts.

with:

> **Phase 2: consolidate (`sdlc_review_consolidate`).** It is called with one argument, the round token phase 1 returned. The server refuses the call unless that token's dispatch record exists with at least one registered reviewer: the record, not `.meta.json`, is the server-visible evidence that the round was dispatched. A round killed mid-review leaves its `.meta.json` behind (#56), so the file's existence proves nothing about dispatch, and a resumed round MUST rewrite it. The server reads the dispatch record itself and returns it in the phase-2 payload, so the step-8 rule about "two reviewers that were dispatched that finding" rests on a record that survives context compaction and server restarts, and that the consolidating agent did not have to remember.

In the list that follows ("It returns:"), replace the bullet "a **round token**, which the document's header must carry." with:

> - the dispatch record (each reviewer's role and seeded ids), and the reminder that the document's header must carry the round token.

### Replace the whole "Repeated rounds (`--continue`)" section

Replace the section, from its heading through "…so `--continue` is the caller's explicit claim, and a bare `--verify` stays self-contained.", with:

> ### Repeated rounds
>
> There is no `--continue`. #56 established that each iterate round can run in a fresh orchestrator subagent, so no context receives a second `--verify`: each round's instructions arrive once, at the start of the context that runs that round. The `iterate.md` Execution-model rewrite that moves rounds into orchestrators is #56's follow-up. Until it lands, a main-thread run that is compacted mid-loop recovers the same way an orchestrator would: from the records, by calling the round's tools again, each of whose returns carries what its own phase needs. (#56 did not exercise this main-thread recovery; it is untested.)

This edit leaves #53's "Phase 2 is not self-contained" paragraph standing: the dispatch record becomes server-side, but the phase-1 findings remain conversation state until #56's follow-up records them.

### Replace Expected Outcome 3

Replace:

> 3. `sdlc_review_consolidate(<metadata path>, reviewers=[…])` refuses unless the round's `.meta.json` exists. It records the dispatch beside it, and returns the repeated document invariants, steps 8–11, the template and a round token.

with:

> 3. `sdlc_review` mints a round token and writes its dispatch record. `sdlc_review_register(<token>, reviewers=[{role, reviewer, seeded_ids}])` records the reviewers before any is spawned. `sdlc_review_consolidate(<token>)` refuses unless the token's dispatch record exists with at least one reviewer. It reads the record itself, and returns it with the repeated document invariants, steps 8–11 and the template.

### Replace Expected Outcome 5

Replace:

> 5. Both phases' `--continue` forms drop only explanatory prose and are enough to run a round from a freshly compacted context; a test asserts each resent element is present. `iterate.md` sets `--continue` from the second `--verify` on, and never after `--resume` or compaction. A five-round run's total review payload is measured before and after, stated in the PR, and budgeted.

with:

> 5. Each phase's return is self-contained for its phase: a test asserts that phase 1 carries the invariants, the brief, the phase-2 message and the round directives, and that consolidate carries the invariants, the dispatch record, steps 8–11 and the template. One `--verify` round's review payload (both phases) is measured before and after, stated in the PR, and budgeted per round. There is no `--continue` (see #56).

### In Expected Outcome 11's last line

Replace "AGENTS.md describes the phases, `sdlc_review_consolidate`, the round token, `--continue`, and the character budgets." with:

> AGENTS.md describes the phases, `sdlc_review_consolidate`, the round token and its dispatch record, and the character budgets.

## Order of work

#53 is next in the chain, and the follow-up comes after it. #53 adds the token, the dispatch record and `sdlc_review_register`. The follow-up adds `sdlc_review_submit` / `sdlc_review_dispose` on that same record, and the orchestrator Execution model. #53 does not depend on the follow-up, and the follow-up does not need to change #53's tools: it adds phase records beside the dispatch record, and consolidate reads them when they exist.
