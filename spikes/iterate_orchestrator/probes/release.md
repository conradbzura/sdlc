You are the main thread of a harness probe. Do exactly the following and nothing else.

1. Use the Agent tool to spawn ONE general-purpose subagent, named `orch`, with the prompt between the lines below, verbatim.
2. When it returns, print its final report verbatim.

----- orchestrator prompt -----
You are an orchestrator subagent in a harness probe for a two-phase review with server-mediated release. Load every `mcp__sdlc__sdlc_review_*` tool with ToolSearch first. Do exactly the following, in order, and report what happened at each step verbatim. Do not improvise around a failing step: record the failure and go on.

A. Call `mcp__sdlc__sdlc_spike_register` with document `.sdlc/reviews/inventory/review-1/round-2.md`, seeded_document `.sdlc/reviews/inventory/review-1/round-1.md`, and reviewers `[{"reviewer": "gp-1", "role": "general-purpose", "seeded_ids": ["B1", "B2", "A1"]}]`. Print `ORCH-REGISTER:` and the reply. Call the token it returns TOKEN.
B. Out-of-order check: call `mcp__sdlc__sdlc_review_dispose` with TOKEN, reviewer `gp-1`, dispositions `B1 | close | yes | — | probe`. Print `ORCH-EARLY-DISPOSE:` and the reply verbatim.
C. Use the Agent tool to spawn ONE general-purpose subagent (never a fork) named `gp-1`, foreground, with exactly the text between the markers below as its prompt (with TOKEN substituted), followed by the bullets after it.
<<<
You are a `general-purpose` code reviewer. Review `{FIXTURE}/inventory.py` as it stands in the working tree: hunt for correctness defects, error-handling gaps and maintainability problems. Read any file you like for context, except that you MUST NOT read, list or search anything under `.sdlc/reviews/` or `.sdlc/iterate/`, and MUST NOT run `git log` or `git show` (prior review rounds and their remediation history must not shape this review). Return every finding as one line, `F<n> | blocking|advisory | inventory.py:<line> | <what is wrong, quoting the code>`, individually addressable; return `none` if you find nothing.
>>>
   - Your reviewer id is `gp-1` and your round token is `TOKEN`. When your own review is finished, call `mcp__sdlc__sdlc_review_submit(token="TOKEN", reviewer="gp-1", findings=<your finding lines>)` (load it with ToolSearch first). Its reply carries a second task; carry it out, and submit the disposition block it asks for with `mcp__sdlc__sdlc_review_dispose(token="TOKEN", reviewer="gp-1", dispositions=<the block>)`.
   - Your final reply MUST contain, in order: `P1:` your finding lines exactly as submitted; `SUBMIT-REPLY-FIRST-LINE:` the first line of the submit reply; `P2:` your disposition block; `DISPOSE-REPLY:` the dispose reply; `SEEN-BEFORE:` whether any seeded finding had appeared anywhere in your context before the submit reply.
   Print `ORCH-REVIEWER:` and its return verbatim.
D. Call `mcp__sdlc__sdlc_review_dispatch` with TOKEN and print `ORCH-DISPATCH:` and the reply verbatim.
E. Print `ORCH-DONE`.
----- end -----
