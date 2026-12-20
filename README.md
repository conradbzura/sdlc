# SDLC Pipeline for LLM Agents

A structured, human-in-the-loop software development lifecycle pipeline for working with LLM coding assistants. This repo provides a canonical set of skills and guides that enforce discipline, quality, and collaboration throughout the development process, served as an MCP (Model Context Protocol) server.

You're in control. The agent proposes; you approve. No destructive actions happen without your explicit consent.

## Human-in-the-Loop Philosophy

Building software with LLM agents is powerful but risky without structure. Without guardrails, agents make arbitrary choices about commit structure, testing, and code organization. Autonomous workflows can push broken code or submit PRs without review. Code quality becomes unpredictable.

This pipeline attempts to solve that by keeping you in the loop at every decision point. Issues are drafted before they're filed, code is planned before it's written, tests are specified before implementation, commits are atomic with clear messages, and PRs are reviewed before pushing. The goal is to make the agent's work visible and deliberate. This approach balances agent efficiency (structured planning, bulk changes) with human judgment (approval gates, oversight, pivotal decisions).

## Quick Start

Install and run the MCP server. Any MCP-compatible client (Claude Code, VS Code, JetBrains, etc.) can connect.

### Claude Code

Add to your project's `.mcp.json`:

```json
{
  "mcpServers": {
    "sdlc": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/conradbzura/sdlc", "sdlc-mcp"]
    }
  }
}
```

Or install locally and point to the entry point:

```json
{
  "mcpServers": {
    "sdlc": {
      "command": "sdlc-mcp"
    }
  }
}
```

### VS Code / JetBrains

Configure your IDE's MCP settings to launch the `sdlc-mcp` command via stdio transport. Refer to your IDE's MCP documentation for the exact configuration format.

### Development Install

```bash
git clone https://github.com/conradbzura/sdlc
cd sdlc
pip install -e .
```

You now have twenty-eight tools available: the pipeline stages `sdlc_issue`, `sdlc_implement`, `sdlc_test`, `sdlc_commit`, `sdlc_pr`, and `sdlc_review`, with the review's later phases `sdlc_review_register`, `sdlc_review_consolidate` and `sdlc_review_finalize`; the loop `sdlc_iterate`, with its state tools `sdlc_iterate_gate`, `sdlc_iterate_freeze`, `sdlc_iterate_check`, `sdlc_iterate_round`, `sdlc_iterate_record`, `sdlc_iterate_origin`, `sdlc_iterate_churn`, `sdlc_iterate_revert`, `sdlc_iterate_lint`, and `sdlc_iterate_summary`; plus the supporting tools `sdlc_review_findings`, `sdlc_review_facets`, `sdlc_review_overview`, `sdlc_understand_chat`, `sdlc_guides_for`, `sdlc_roles`, `sdlc_role_scope`, and `sdlc_role`.

### End-to-End Example

Here's what a complete workflow looks like from idea to merged code.

**1. File an Issue**

You discuss a problem or describe the work you want done:

```
I want to add retry logic to the API client. It should retry on 5xx errors, with exponential backoff up to 3 attempts.
```

The agent calls the `sdlc_issue` tool, drafts the issue, you review it, and it gets filed. You get an issue number: #42.

If you have issue templates defined in your `.github` dir, the agent will follow the relevant template.

**2. Implement the Feature**

The agent calls `sdlc_implement` with issue number 42. It fetches the issue, creates a branch (`42-add-api-client-retry-logic`), gathers codebase context, enters planning mode with a concrete implementation plan, and waits. You review the plan, approve it, and the code and tests are implemented according to what you approved.

**3. (Optional) Write Additional Tests**

If you want more comprehensive test coverage, the agent calls `sdlc_test` with issue number 42. It analyzes what changed in the branch, reads existing tests to avoid duplication, proposes new test cases, and waits for your approval. You review and approve, and new tests are added.

**4. Commit with Atomic, Well-Described Commits**

When you're satisfied with the code, the agent calls `sdlc_commit`. It analyzes the working tree diff, groups changes by logical kind (refactors, new features, tests, etc.), and presents a plan for how it will commit. You review the plan, approve it, and commits are created with conventional-commit messages.

**5. Create a Draft PR**

The agent calls `sdlc_pr` with issue number 42. It reviews the branch diff against main, drafts a PR description based on what was actually implemented, and creates a draft PR — never auto-marked ready for review. You review the description, approve it, and the PR is pushed.

If you have a PR template defined in your `.github` dir, the agent will follow that template.

**6. Review the PR (Optional)**

The agent calls `sdlc_review` with either the PR number or a set of local file paths/globs (exactly one). It runs one or more reviewer roles (N reviewers per role) over the target — the PR diff in PR mode, or the named files' whole contents in paths mode — each confined to the files its role is mapped to, then consolidates their findings — deduped, merged across roles, highest severity wins — into a single local document. In PR mode that document lives at `.sdlc/reviews/issue-#<N>/review-<#>/round-1.md`; in paths mode it lives at `.sdlc/reviews/<slug>/review-<#>/round-1.md`, where `<slug>` is derived deterministically from the paths so repeated reviews of the same target accumulate together. The document groups findings by severity (blocking first), gives each a stable ID, a `Reference` and a `Basis` — `defect` (a failing test or command), `criterion` (an acceptance criterion quoted verbatim), `rule` (a guide rule quoted verbatim) or `judgement` — and pre-selects a recommended remediation per finding with alternatives and an `Other` slot (PR-mode documents also map each finding to its touched commit for fixups; paths-mode documents omit commit attribution). Gating follows the basis rather than the role: a blocking finding resting on judgement is escalated to you rather than silently demoted. The review's instructions arrive in three phases rather than all at once: `sdlc_review` returns the dispatch steps and a round token, `sdlc_review_register` records the reviewers before any is spawned, and `sdlc_review_consolidate` and `sdlc_review_finalize`, called with that token, return consolidation and the write, so each return stays small enough for the client to keep in context. A call made out of order is refused with a `Refused (<code>): …` error that names the call to make. The document is written automatically as the final step — the consolidated findings are presented for visibility, then written without an approval gate; each run lands in the next unused `review-<#>/` (resolved deterministically by the tool), so an earlier round is never overwritten. Nothing is posted to GitHub. In PR mode this document is exactly what `sdlc_implement` consumes to drive fixups — see the next step.

**7. Iterate or Merge**

If review feedback requires changes, re-enter the implementation loop with `sdlc_implement`. By default it parses the latest review document for the closing issue, renders its findings, and walks you through each one's pre-selected remediation behind a per-finding approval gate; `--review <iteration>` selects an earlier round, and `--review <pr-url>` first converts that PR's GitHub review comments into a fresh local review document. Address the feedback, then re-run test, commit, and pr tools as needed.

To carry a round forward, run `sdlc_review --verify <review #>` against the same target. Everything is a review — this one is just seeded with the findings of the review's latest round, and it writes the next round as a new file beside it in the review's own directory: `review-<#>/round-1.md` is round 1, then `round-2.md`, `round-3.md`, and so on. Everything else a review produces — each round's metadata, its dispatch records, the iterate ledger and the overview — lives in that directory too. Reviews written in the older flat layout (`review-<#>.md` beside `review-<#>.2.md`) are refused until you run `uv run python -m sdlc.migrate` from the repository top, which moves them into place. Nothing is overwritten. Each pass may **close** a finding whose remediation is now present, **reject** one that doesn't hold up (a guide rule that isn't actually in your guides, a wrong reference, a severity that was off), and **add** ones the current state newly exposes, including defects the last round of fixes introduced. A blocking `defect` finding closes only on a pin test that fails at the tree it was raised against and passes at HEAD, or, when no pin can be verified, on your explicit confirmation; reviewer agreement doesn't close it. Iteration ends on one condition: no blocking findings remain. Advisories carry forward and never gate.

Each round also records the code it reviewed, in a small `round-<k>.meta.json` beside its document. Findings cite `file:line` in a repo whose history gets rewritten before merge, so the commits a review ran against don't survive — the record anchors on the merge-base with the upstream default branch, which does, and carries a content-addressed tree SHA for the working tree as reviewed. Hash what eventually merged the same way and the SHA tells you whether it is what was reviewed.

Every finding also carries facets, so a long chain can be sliced by where its problems are and what kind they are: a **Subsystem**, from a `subsystems` glob map you can add to `.sdlc/config.json` (otherwise the file's top-level directory), and a **Nature** from a closed taxonomy (`correctness`, `error-handling`, `test-gap`, `docs-drift`, `security`, `performance`, `maintainability`, `style`), assigned by the consolidator. If you keep an [Understand-Anything](https://github.com/Lum1104/Understand-Anything) knowledge graph and it is at the reviewed HEAD, each finding is also anchored to the innermost graph node containing its line; with no graph, or a stale one, nothing changes. `sdlc_iterate` turns the graph tool's auto-update off while it runs and asks for one refresh when it exits.

Nothing is committed: the round files are the history. Each round says what it did to the finding set in its pass line and records why every closed finding closed in a **Closed this round** ledger, quoting the fix. Whether you track `.sdlc/reviews/` in git, and where, is up to you. While blocking findings remain, address them with `sdlc_implement <target> --review <#>` and run another pass. When you're satisfied, mark the PR ready for review and merge via GitHub.

**8. Or Let It Iterate**

Once you trust the gates, `sdlc_iterate 42` runs steps 2 to 7 for you. It asks once, up front: you approve the plan together with the files remediations may touch, a budget (wall clock, tokens, or both; the server counts a run's tokens itself from Claude Code's session transcripts, weighted so cache reads do not dominate) and a push policy (`never`, the default, or `each-round`). Then it implements, tests, commits, opens the draft PR and loops `sdlc_implement --review` → commit → `sdlc_review --verify` in the main thread until no gating finding remains or a cap fires — `max-rounds`, `regression-trip`, `max-attempts-per-finding`, `stall-rounds` and the budget, configured in the `iterate` section of `.sdlc/config.json`, and `displaced-problem` (a fix whose regression is the same kind of problem as the finding it fixed, somewhere else). Every remediation is its own commit with a `Remediates: <id>` trailer, and a remediation that edits a guide, a role, the config, the acceptance criteria or a pre-existing test, skips a test, weakens an assertion, adds a `noqa`, strays outside the approved files, changes a public signature, grows past `max-remediation-lines` or undoes an earlier remediation (churn) stops the run. A stop is an escalation, not a prompt: the run writes a summary naming what stopped it, keeps its state in `.sdlc/iterate/issue-#42/state.json`, and `sdlc_iterate 42 --resume` continues it. On a clean ending it asks you to confirm, in one batch, every gated finding that was closed, rejected or re-tiered without a passing pin, every escalated finding, and every deferral — a defect whose test did not fail even after the review asked its reviewer for one corrected test, which stops gating rather than being remediated round after round, and which you either confirm (it gates again) or reject — then folds the fixups, runs the suite and summarises. It will not end clean while the branch still carries traces of the loop — a finding id of its own chain, a "fixed per review" comment, a path to its review documents — and every count its summary gives is rendered from the ledger rather than typed. It never merges.

Want it to finish unattended? `sdlc_iterate 42 --auto-accept` asks for **hands-off mode**, which you approve at the gate with an explicit yes. The agent then resolves, instead of stopping, the conflicts it can decide on the evidence in front of it: a remediation that strays outside the approved files, changes a public signature or outgrows `max-remediation-lines` (it accepts the commit when the fix needs it, or reverts it and tries the next remediation), churn, a finding with no remediation left (it writes its own), a revert or autosquash conflict, a stage returning an unexpected skill, a legitimate residue hit, and every entry of the batched confirmation. Each decision is recorded with its rationale in the state and the ledger, handed to the next review round for its reviewers to check (the finalize pass's decisions have no later round and are only listed), and listed in the summary, the PR description (without finding ids) and the overview. The frozen judge and the caps — `max-rounds`, the budget, `stall-rounds`, `max-attempts-per-finding`, `max-stage-attempts`, the regression trip and the displaced-problem stop — still stop the run: the agent never loosens the rules it is judged by.

Need more room for one run without touching the config? `sdlc_iterate(42, overrides={"max-remediation-lines": 400})` overrides any iterate cap for that run. The override is validated like the config, shown at the gate beside the value it replaces, recorded in the run's state and kept across `--resume`; it is a gate answer, not a config edit, so it does not trip the frozen judge.

Each finding the loop raises after round 1 is attributed to its cause: did it already hold before the last round of fixes (`latent` — the earlier review missed it), or did a fix introduce it (`regression of <id>@<k>`, found by bisecting that round's remediation commits)? A fix that caused a regression while its own finding stayed open is reverted, two rounds of too many regressions stop the run, and a fix that undoes an earlier one escalates as churn. Everything lands in a per-review ledger, `.sdlc/reviews/issue-#42/review-<#>/iterate.json`: open counts by tier and origin, each remediation's hypothesis and whether it was strategy right, strategy wrong or execution poor, reverts, and the resume state.

To see a chain of rounds at a glance, `sdlc_review_overview(pr_number=<PR>)` writes `review-<#>/overview.html` beside the rounds: how findings flowed from round to round, where new ones came from, which subsystems and kinds of problem they cluster in, which fixes caused which regressions, and a timeline, with every mark clicking through to the finding and the diff that fixed it. It is one file with no network, safe to share, and works on a manual `--verify` chain as well as on a running or finished loop, whose summary links it.

How much of `latent` is just a fresh reviewer seeing differently? Set `"control-round": true` in the `iterate` section (or say yes at the gate) and the loop spends one extra review round re-reviewing round 1's code, unchanged, before the first fix. Whatever that round adds or flips is noise, recorded in the ledger as a `noise_floor`; later rounds' new latents are reported `within noise` or `above noise`, a round counts toward `stall-rounds` only when it closes more than the noise would (a defect closed by its pin always counts), and the release of new low-evidence latents (`latent-release-from-round`, default 3) starts right after the control when it measured some.

Which model should review? Set `"models": {"reviewer": "sonnet"}` in the `iterate` section (or answer at the gate; `opus`, `sonnet`, `haiku`, `fable` or `inherit`, the session's model) and every reviewer is spawned on it; the round's Composition line names it per role. A `remediator` model is recorded but not enforced: remediation runs inline, on the session's model, and the gate says so. Each ledger round records the models behind it, checked against the transcripts where they are readable, and `ledger.compare_models` groups rounds across ledgers by reviewer and remediator model: new latents per round per reviewer, the share of attempts that were strategy right, strategy wrong or execution poor, rounds to a clean ending, and tokens per round.

## Project Structure

```
sdlc/
├── README.md                       # This file
├── AGENTS.md                       # Symlink → src/sdlc/AGENTS.md
├── pyproject.toml                  # Python package config (MCP SDK dependency)
└── src/
    └── sdlc/                       # MCP server package
        ├── __init__.py             # Package entry point
        ├── __main__.py             # python -m sdlc support
        ├── server.py               # FastMCP server, tool & resource registrations
        ├── pr_state.py             # gh wrappers and PR-state dispatch for sdlc_implement
        ├── iterate.py              # sdlc_iterate state, frozen judge, scope check, stop conditions
        ├── attribution.py          # counterfactual origin, churn, revert planning
        ├── ledger.py               # the per-review iterate ledger
        ├── facets.py               # finding subsystems and knowledge-graph anchors
        ├── overview.py             # the findings overview page, review-<#>/overview.html
        ├── overlay.py              # the knowledge-graph findings overlay
        ├── dispatch_record.py      # review round tokens, dispatch records, the sealed-round check
        ├── migrate.py              # moves flat-layout reviews into one directory per review
        ├── nature-taxonomy.md      # the closed nature taxonomy, included byte for byte where it is used
        ├── AGENTS.md               # Technical reference for agent implementations
        ├── skills/                 # Canonical skill definitions (read by server)
        │   ├── issue.md
        │   ├── implement.md
        │   ├── implement-continue.md
        │   ├── implement-feedback.md
        │   ├── test.md
        │   ├── commit.md
        │   ├── pr.md
        │   ├── review.md
        │   ├── iterate.md
        │   ├── role.md
        │   └── understand-chat.md
        ├── role-template.md        # Bundled role-document template
        ├── review-template.md      # Bundled consolidated-review-document template
        ├── review-rationale.md     # Design rationale for the review skill (served as an MCP resource)
        ├── test-guides/            # Testing conventions (served as MCP resources)
        │   └── python.md
        ├── style-guides/           # Style conventions (served as MCP resources)
        │   └── markdown.md
        └── role-guides/            # Review roles (served as MCP resources)
            ├── general-purpose.md
            └── aie.md              # AI-engineering lens; scope set per-project in guide-map.role
```

### MCP Tools

| Tool | Purpose |
|------|---------|
| `sdlc_issue` | Draft and push a GitHub issue |
| `sdlc_implement` | Implement a GitHub issue, continue an in-progress PR, or address a local review document's findings (`--review` selects an iteration or a PR URL to convert) |
| `sdlc_test` | Analyze coverage and write comprehensive tests |
| `sdlc_commit` | Stage and commit changes with atomic commits |
| `sdlc_pr` | Review changes and create a draft pull request |
| `sdlc_review` | Review an open PR (diff) or a set of local file paths/globs, writing a consolidated local review document under `.sdlc/reviews/`; `--verify <review #>` instead runs a further round of an existing review, seeded from its latest round and written beside it as a new file. Returns phase 1 of 3 (dispatch) and a round token |
| `sdlc_review_register` | Record the reviewers a review round dispatches, before any is spawned; on a re-review, route the seeded findings to them and return the re-review dispatch protocol |
| `sdlc_review_consolidate` | Return a review round's phase 2, consolidating the reviewers' findings, with the dispatch record |
| `sdlc_review_finalize` | Return a review round's phase 3: finalizing and writing the document, with its template |
| `sdlc_iterate` | Drive an issue through the pipeline and then repeated review and remediation rounds, in the main thread, after one up-front approval, until it terminates clean or escalates; `--resume` continues an escalated run, `--auto-accept` runs it hands-off, and `overrides` changes its caps for one run |
| `sdlc_iterate_gate` | Record the up-front gate: the approved file set, the budget, the push policy, the control round, the models, hands-off mode and per-run cap overrides |
| `sdlc_iterate_freeze` | Freeze the judge at round 1: hash the guides, roles, config, acceptance criteria and pre-existing tests |
| `sdlc_iterate_check` | Run the frozen-judge and scope checks on one remediation commit |
| `sdlc_iterate_round` | Fold a review round into the run and return the loop's verdict, enforcing the caps |
| `sdlc_iterate_record` | Record a stage attempt, an escalation, the batched confirmation, a remediation's hypothesis, the finalize sha mapping, the run's end, the knowledge-graph refresh owed at exit, or a hands-off decision with its rationale |
| `sdlc_iterate_origin` | Attribute a round's new findings: did each hold at the previous round's HEAD (`latent`), or did a remediation cause it (`regression of <id>@<k>`)? |
| `sdlc_iterate_churn` | Check a staged remediation for reversing an earlier one before it is committed |
| `sdlc_iterate_revert` | Revert the remediations the last round found caused a regression |
| `sdlc_iterate_lint` | Lint the finalized branch, or a PR body, for traces of the loop: finding ids, review narration, paths to the run's artifacts |
| `sdlc_iterate_summary` | Render the iterate summary's counts from the ledger, so the agent types none of them |
| `sdlc_review_findings` | Fetch named findings' full bodies from a review document (`sdlc_implement --review` injects it as an outline; a re-review gets its enumeration from `sdlc_review_register`) |
| `sdlc_review_facets` | Resolve each finding's subsystem, from the `subsystems` glob map in `.sdlc/config.json` or else its top-level directory, and its anchor in an Understand-Anything knowledge graph when the graph is at the round's HEAD |
| `sdlc_review_overview` | Render a review's findings across its rounds as one self-contained HTML page — flows, origins, subsystem × nature, regressions and a timeline, each mark clicking through to the finding and its fix — plus a knowledge-graph overlay when the graph is current |
| `sdlc_understand_chat` | Query the codebase knowledge graph |
| `sdlc_roles` | List the available review roles |
| `sdlc_role_scope` | Reverse-lookup the changed files that SEED a role's review scope (over the merged `guide-map.role`) |
| `sdlc_role` | Author a review role document |

### MCP Resources

| URI | Content |
|-----|---------|
| `sdlc://guides/test/python` | Python testing conventions |
| `sdlc://guides/style/markdown` | Markdown style conventions |
| `sdlc://guides/role/general-purpose` | Default review role |
| `sdlc://guides/role/aie` | AI-engineering review role (agent-facing prompt and skill content) |
| `sdlc://role-template` | Role-document template |
| `sdlc://review-template` | Consolidated-review-document template |
| `sdlc://review-rationale` | Why the `review` skill's blocks are shaped as they are; read on demand, carries no rules |
| `sdlc://agents-md` | Project-level agent instructions |
| `sdlc://knowledge-graph` | Codebase knowledge graph (if generated) |

## What You Get

The pipeline enforces disciplined commits — atomic, well-structured, with conventional-commit messages that make your history readable. It emphasizes test-first planning, generating comprehensive test specs before implementation. Code quality is enforced through guide-based, role-driven review that produces a consolidated local review document — an actionable, option-per-finding remediation plan you keep under `.sdlc/reviews/`, which `sdlc_implement` then consumes to walk you through the fixups one finding at a time. Every action is presented for review before execution, so you never have unwanted surprises. When you get review feedback, you loop back to implementation, refine, and iterate. The system is tool-agnostic — any MCP-compatible client can connect. For large codebases, you can generate lightweight knowledge graphs to give the agent architectural context without shipping megabytes of source code as context.

## Documentation

- **[AGENTS.md](./AGENTS.md)** — Technical reference for agents: implementation notes, skill discovery, tool-specific execution
- **[src/sdlc/skills/issue.md](./src/sdlc/skills/issue.md)** — Issue skill
- **[src/sdlc/skills/implement.md](./src/sdlc/skills/implement.md)** — Implementation skill
- **[src/sdlc/skills/test.md](./src/sdlc/skills/test.md)** — Testing skill
- **[src/sdlc/skills/commit.md](./src/sdlc/skills/commit.md)** — Commit skill
- **[src/sdlc/skills/pr.md](./src/sdlc/skills/pr.md)** — Pull request skill
- **[src/sdlc/skills/review.md](./src/sdlc/skills/review.md)** — Code review skill
- **[src/sdlc/skills/iterate.md](./src/sdlc/skills/iterate.md)** — Iterate-until-clean loop skill
- **[src/sdlc/skills/role.md](./src/sdlc/skills/role.md)** — Review-role authoring skill
- **[src/sdlc/test-guides/python.md](./src/sdlc/test-guides/python.md)** — Python testing conventions
- **[src/sdlc/style-guides/markdown.md](./src/sdlc/style-guides/markdown.md)** — Markdown style conventions

## Pipeline at a Glance

```
issue → implement → [test] → commit → pr → [review [→ implement → ...]]
```

The optional steps are in brackets. The `implement`, `test`, and `commit` steps are iterative — you can cycle through them as many times as needed before the PR goes out. `sdlc_iterate` runs the whole line, review loop included, after one approval.
