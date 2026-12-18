**Main-thread driver for an orchestrated `sdlc_iterate` run (spike prototype).** This replaces `iterate.md`'s step 7 loop in the main thread. Steps 1–5 (start or resume, implement with the up-front gate, test, commit, the PR) and steps 8–10 (the batched confirmation, the finalize pass, the summary) are unchanged and stay in the main thread: the gate and the confirmation are the two points where the user is asked, and the finalize pass rewrites history the user will push. Step 6 (round 1's review, the freeze and the first `sdlc_iterate_round`) stays in the main thread. Round 1 ran in an orchestrator only in the `cost-orch` run, from the hand-written `probes/cost-orch.md`; a step-6 orchestrator would need its own prompt (there is no last round document to render from, and it runs a fresh review and the freeze rather than a remediation), which the follow-up does not specify.

The main thread reads the run's **records**, never code, diffs, review documents or an orchestrator's prose: `python -m spikes.iterate_orchestrator.relay .sdlc/iterate/issue-#<N>/state.json` prints everything a decision needs.

## The loop

Repeat while the last recorded verdict is `continue`:

1. **Render the round's prompt**: `python -m spikes.iterate_orchestrator.prompts orchestrator .sdlc/iterate/issue-#<N>/state.json --pr <PR>`. It fills `orchestrator.md` with the issue, PR, review number, roles, push policy and the last recorded verdict, and pastes `iterate.md`'s Invariants, Escalation and step 7 verbatim, so the orchestrator receives the round's rules once, at the start of its own context.
2. **Spawn one orchestrator**: a `general-purpose` subagent, foreground, never a fork, with exactly that prompt. Do not add to it.
3. **Relay**: when it returns, run the relay and show its lines to the user. Read the orchestrator's first line only to cross-check it against the relay; where they differ, the relay is right.
4. **Decide** from the relay's verdict, as `iterate.md` step 6 does: `continue` → the next round (1); `confirm` → step 8; `clean` → step 9; `stop` or `Escalated:` → step 10.

## When an orchestrator dies

An orchestrator that errors, is killed, or returns without a verdict line has left the run somewhere inside a round. Do not ask it what happened. Run the relay and compare its round count with the count before the orchestrator started:

- **The round was recorded** (the count went up): the orchestrator died after `sdlc_iterate_round`; the relay's verdict decides, as in step 4.
- **The run escalated** (`Escalated:`): go to step 10, as on any escalation.
- **Neither**: the round is incomplete. Commits it made carry their `Remediates:` trailers and were each checked, so they stand; a review it started and did not write left no round document, because a round is written only at its end. Spawn a fresh orchestrator from step 1: `sdlc_implement` walks only what is still open, `sdlc_iterate_round` checks any commit `sdlc_iterate_check` did not see, and `sdlc_review --verify` writes the same next round the dead one would have. A second death in the same round escalates (`resume_step="remediate"`), so a round that kills its host is a fact the user sees rather than a loop. The count lives on disk, not in this context: before spawning the replacement, read `.sdlc/iterate/issue-#<N>/deaths.json`. If it records a death at the relay's current round count, this is the second: call `sdlc_iterate_record(<N>, event="escalate", reason="orchestrator-died", resume_step="remediate", detail="round <k>: a second orchestrator died")` and go to step 10. Otherwise write `{"round": <k>, "deaths": 1}` there first, then spawn. (`sdlc_iterate_record(event="stage", passed=False)` cannot carry the count: any stage but `implement` and `test` escalates on its first failure.)
