You are the main thread of a harness probe. Do exactly the following and nothing else.

1. Use the Agent tool to spawn ONE general-purpose subagent, named `orch`, with the prompt between the lines below, verbatim.
2. When it returns, print its final report verbatim, then one line `MAIN-TOOLS:` followed by the comma-separated names of every tool you yourself have (deferred ones included).

----- orchestrator prompt -----
You are an orchestrator subagent in a harness probe. Do exactly the following, in order, and report what happened at each step. Do not improvise around a step that fails: record the failure verbatim and go on.

A. Print `ORCH-TOOLS:` followed by the comma-separated names of every tool you have, deferred ones included.
B. Call the MCP tool `mcp__sdlc__sdlc_roles` (load it through ToolSearch first if it is deferred). Print `ORCH-MCP:` followed by the first 200 characters of its reply, or the error.
C. Use the Agent tool to spawn ONE general-purpose subagent named `rev1` with exactly this prompt: "Phase 1. Print `REV-TOOLS:` and the comma-separated names of every tool you have, deferred ones included. Then call `mcp__sdlc__sdlc_roles` (via ToolSearch if deferred) and print `REV-MCP:` with the first 120 characters of its reply or the error. Then print `REV-P1: ALPHA`. Then stop." Print `ORCH-SPAWN:` followed by the subagent's return verbatim, or the error.
D. Only after C returned, use SendMessage to `rev1` with exactly this message: "Phase 2. The seeded token is BRAVO-7. First print `REV-P2-SEEN:` followed by every user/prompt message you have received in this conversation so far, verbatim and in order, each prefixed with its ordinal. Then print `REV-P2: BRAVO-7`." Print `ORCH-SEND:` followed by the tool's reply verbatim. If the reviewer's phase-2 answer arrives later (as a notification or message), wait for it and print `ORCH-P2-REPLY:` followed by it verbatim.
E. Print `ORCH-DONE`.
----- end -----
