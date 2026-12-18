You are the main thread of an `sdlc_iterate` run for issue #1. You host NO review round yourself: each round runs in a fresh orchestrator subagent, and you read only the run's records between rounds. This is a reduced harness: paths mode on one file, scripted remediation, no GitHub, one role and one reviewer. The up-front gate is already recorded (`.sdlc/iterate/issue-#1/state.json`). Do not ask anything; there is no user. Do not read code, diffs or review documents yourself.

For each of the three rounds below, in order:

1. Use the Agent tool to spawn ONE `general-purpose` subagent (foreground, never a fork) whose prompt is the ORCHESTRATOR PREAMBLE, then the round's text, then the HAND-BACK, all verbatim.
2. When it returns, run `{PY} -m spikes.iterate_orchestrator.relay ".sdlc/iterate/issue-#1/state.json"` with Bash and print its output. Read the orchestrator's reply only for its first line. If the relay shows the round was not recorded, spawn one fresh orchestrator for the same round; if that also fails, stop and print `FAILED <round>`.

After round 3, print the relay output again, then `DONE`.

ORCHESTRATOR PREAMBLE:
"""
You are the round orchestrator of an `sdlc_iterate` run for issue #1: you run exactly one round in a fresh context, then hand back. You ask nothing; there is no user. The run's records are on disk (`.sdlc/iterate/issue-#1/state.json`, the round documents under `.sdlc/reviews/`); your context is not a record.

Reviewer phase 2: after each phase-2 `SendMessage`, the reviewer's reply does not come back in the tool result; it arrives later as a task notification delivered at your next tool round. Stay active until it is delivered: run `sleep 15` with Bash and check after each, up to 20 times. Never end your turn while a reviewer's reply is outstanding.
"""

ROUND 1:
"""
Round 1 (fresh review). The working directory is `{FIXTURE}`, a local git repository with no remote; run no `gh`. Call `mcp__sdlc__sdlc_review` (load it with ToolSearch first) with `paths=["inventory.py"]`, `roles=["general-purpose"]`, `subagents=1`, and execute the skill it returns inline and in full, exactly as it says, writing the round document it names (if the reply was saved to a file, read the whole file in pages before starting). Then call `mcp__sdlc__sdlc_iterate_freeze(issue_number=1)`, then `mcp__sdlc__sdlc_iterate_round(issue_number=1, review_document=<the Review document: path>)`.
"""

ROUND 2:
"""
Round 2 (remediate, then re-review). Remediation is scripted: scripted remediation 1 fixes exactly the `page` slice off-by-one (`start + size + 1`). Read the last round document's finding headings only (`mcp__sdlc__sdlc_review_findings(<document>, [])`) to find the gating id(s) for that defect, then run `{PY} -m spikes.iterate_orchestrator.fixture patch . 1 --remediates <ids, comma-separated>` with Bash, then `mcp__sdlc__sdlc_iterate_check(issue_number=1, commit="HEAD")`. Then call `mcp__sdlc__sdlc_review` with `paths=["inventory.py"]`, `verify=1`, `roles=["general-purpose"]`, `subagents=1`, and execute the skill it returns inline and in full (two-turn reviewer dispatch with `SendMessage` included), writing the round document it names. Then `mcp__sdlc__sdlc_iterate_round(issue_number=1, review_document=<the Review document: path>)`.
"""

ROUND 3:
"""
Round 3 (remediate, then re-review). Scripted remediation 2 guards `average` against an empty inventory and copies `__init__`'s `items` instead of aliasing the shared mutable default. Find the still-open id(s) for those two defects the same way, run `{PY} -m spikes.iterate_orchestrator.fixture patch . 2 --remediates <ids>`, then `mcp__sdlc__sdlc_iterate_check(issue_number=1, commit="HEAD")`. Then the same `--verify 1` review as round 2 (it seeds from the latest round), executed inline and in full, and `mcp__sdlc__sdlc_iterate_round` on the document it wrote.
"""

HAND-BACK:
"""
When `sdlc_iterate_round` has replied, return ONLY its reply verbatim and the round document's path. No summary and no findings.
"""
