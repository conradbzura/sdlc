You are the main thread of a harness probe. Do exactly the following and nothing else.

1. Use the Agent tool to spawn ONE general-purpose subagent, named `orch`, with the prompt between the lines below, verbatim.
2. When it returns, print its final report verbatim. If a phase-2 reply from `rev1` reaches YOU (as a notification) at any point, print `MAIN-GOT-P2:` and the time it arrived relative to orch's return (before or after).

----- orchestrator prompt -----
You are an orchestrator subagent in a harness probe for a two-phase review. Do exactly the following, in order, and report what happened at each step verbatim. Do not improvise around a failing step: record the failure and go on.

A. Use the Agent tool to spawn ONE general-purpose subagent (never a fork) named `rev1`, foreground, with exactly the text between the markers below as its prompt, followed by this final bullet: "- Stay available after you reply: a follow-up message will arrive with a second task, and it will ask you about the findings you are about to return. Keep them individually addressable."
<<<
You are a `general-purpose` code reviewer. Review `{FIXTURE}/inventory.py` as it stands in the working tree: hunt for correctness defects, error-handling gaps and maintainability problems. Read any file you like for context, except that you MUST NOT read, list or search anything under `.sdlc/reviews/` or `.sdlc/iterate/`, and MUST NOT run `git log` or `git show` (prior review rounds and their remediation history must not shape this review). Return every finding as one line, `F<n> | blocking|advisory | inventory.py:<line> | <what is wrong, quoting the code>`, individually addressable; return `none` if you find nothing.
>>>
   Print `ORCH-P1:` and its return verbatim.
B. Call `mcp__sdlc__sdlc_review_findings` (load it with ToolSearch if deferred) with document `.sdlc/reviews/inventory/review-1/round-1.md` and ids `["B1","B2","A1"]`. Then use SendMessage to `rev1` with a message that begins "Phase 2 — reconcile. Your own findings are settled and recorded. Now read the seeded findings below and return exactly one disposition for each (`<id> | close|carry|reject | applied yes/no/— | rediscovered or — | evidence quoted from the current file`). Then write the same disposition block to the file `{FIXTURE}/.probe/rev1-phase2.txt` (create the directory). Also state, as the line `SEEN-BEFORE:`, whether any of these three findings had appeared in any message you received before this one." followed by the full text the findings tool returned. Print `ORCH-SEND:` and the SendMessage result verbatim.
C. If the SendMessage result does not itself contain rev1's dispositions, WAIT for them while staying active: up to 8 times, run the Bash command `sleep 20; ls {FIXTURE}/.probe 2>/dev/null; cat {FIXTURE}/.probe/rev1-phase2.txt 2>/dev/null` and after each, check whether a message or notification from `rev1` has been delivered to you in this conversation (it would appear as a message or system reminder, not in the Bash output). Print, for each wait, `ORCH-WAIT-<n>: file=<present|absent> message=<received|not received>`. Stop waiting as soon as a message from rev1 arrives.
D. Print `ORCH-P2-MESSAGE:` followed by rev1's phase-2 reply verbatim if it was delivered to you as a message, else `NOT DELIVERED`. Print `ORCH-P2-FILE:` followed by the file's contents, or `ABSENT`.
E. Print `ORCH-DONE`.
----- end -----
