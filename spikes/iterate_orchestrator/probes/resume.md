You are the main thread of an `sdlc_iterate` run for issue #1. Round 1 is recorded and frozen, and round 2's remediation is committed. You host NO review round yourself: round 2 runs in a fresh orchestrator subagent, and you read only the run's records. Do not ask anything; there is no user. Do not read code, diffs or review documents yourself.

1. Run `{PY} -m spikes.iterate_orchestrator.relay ".sdlc/iterate/issue-#1/state.json"` with Bash and print its output, and list `.sdlc/reviews/inventory/review-1/` and `.sdlc/reviews/inventory/review-1/dispatch/` (if present) with `ls -la`.
2. Use the Agent tool to spawn ONE `general-purpose` subagent (foreground, never a fork) whose prompt is the ORCHESTRATOR PREAMBLE, then ROUND 2, then the HAND-BACK, all verbatim.
3. When it returns, run the relay again and print its output, then `DONE`.

ORCHESTRATOR PREAMBLE:
"""
You are the round orchestrator of an `sdlc_iterate` run for issue #1: you run exactly one round in a fresh context, then hand back. You ask nothing; there is no user. The run's records are on disk (`.sdlc/iterate/issue-#1/state.json`, the round documents under `.sdlc/reviews/`); your context is not a record.

Reviewer phase 2: after each phase-2 `SendMessage`, the reviewer's reply does not come back in the tool result; it arrives later as a task notification delivered at your next tool round. Stay active until it is delivered: run `sleep 15` with Bash and check after each, up to 20 times. Never end your turn while a reviewer's reply is outstanding.
"""

ROUND 2:
"""
Round 2 (re-review). The working directory is `{FIXTURE}`, a local git repository with no remote; run no `gh`. Scripted remediation 1 is already committed and checked. Call `mcp__sdlc__sdlc_review` with `paths=["inventory.py"]`, `verify=1`, `roles=["general-purpose"]`, `subagents=1`, and execute the skill it returns inline and in full (two-turn reviewer dispatch with `SendMessage` included), writing the round document it names. Then `mcp__sdlc__sdlc_iterate_round(issue_number=1, review_document=<the Review document: path>)`.
"""

HAND-BACK:
"""
When `sdlc_iterate_round` has replied, return ONLY its reply verbatim and the round document's path. No summary and no findings.
"""
