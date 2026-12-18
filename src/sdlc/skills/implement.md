---
name: implement
description: >
  Begin a fresh implementation of a GitHub issue. Invoked by the
  `sdlc_implement` MCP endpoint when the supplied number is an issue with
  no linked PR. Fetches the issue, creates a branch, gathers codebase
  context, and enters planning phase to design a concrete execution plan
  before writing any code.
subagent:
  support: optional
  type: general-purpose
  artifacts:
    - branch_name
    - pr_url
    - pr_number
---

The key words MUST, MUST NOT, SHALL, SHALL NOT, SHOULD, SHOULD NOT, REQUIRED, RECOMMENDED, MAY, and OPTIONAL in this document are to be interpreted as described in RFC 2119.

# Implement Skill

Fetch a GitHub issue, create a branch, gather codebase context, and enter planning phase to design a concrete execution plan before writing any code. The MCP endpoint routes PR-based work to sibling skills (`implement-continue`, `implement-feedback`); this skill covers the fresh-start path only.

## Pipeline Context

This skill is part of the development workflow pipeline: `issue` → `implement` → `test` → `commit` → `pr` → `review`. This skill is the **second** stage. The `sdlc_implement` MCP endpoint dispatches between three sibling prompts based on PR state and the `--review` selector — this skill is returned when the supplied number is an issue with no linked PR and no local review document applies. Continuing an in-progress branch is routed to the `implement-continue` skill; addressing a local review document's findings is routed to the `implement-feedback` skill.

## Implementation Notes

**Planning phase** is a structured approval workflow. When instructions reference "enter planning phase," execute it according to your coding assistant tool:

**Claude Code:**
- MUST invoke the `EnterPlanMode` tool to present the plan in the planning interface.
- MUST wait for the tool to collect user approval before returning control to you.
- After approval, MUST implement exactly as specified in the approved plan.

**Other LLM assistants:**
- MUST output the plan as clearly structured text with explicit sections (Overview, Files to Modify, Implementation Steps, Testing Strategy, Verification Command).
- MUST append an explicit approval request: "Does this plan look good? Please approve to proceed, request changes, or reject."
- MUST wait for the user's explicit approval before implementing.
- MUST NOT proceed without clear user confirmation.

## Invariants

- MUST enter planning phase and receive user approval before writing any code.
- MUST NOT create or modify files outside the scope of the approved plan.
- MUST NOT proceed to the next pipeline step autonomously -- always prompt the user.
- MUST use the `understand-chat` skill to query the knowledge graph for context gathering when `.understand-anything/knowledge-graph.json` exists.

<!-- iterate:begin -->
## Iterate mode

When an `Iterate mode:` directive is present this skill runs inside `sdlc_iterate`, and exactly these rules are waived:

- **"MUST NOT proceed to the next pipeline step autonomously"** and step 8's prompt: return to the `iterate` skill instead.
- **Step 3's "the user MUST be asked whether to switch to it or recreate it"**: switch to the existing branch. On a resumed run it is this run's own; on a fresh run the plan MUST name it and list its commits ahead of the base (`git log --oneline <base>..<branch>`), so the gate covers adopting it.

The planning-phase approval is **not** waived: it is the loop's one up-front gate. The plan MUST also state, for approval in the same answer, the approved file set, the testing strategy (what the test stage will cover), the iteration budget and the push policy (the `iterate` skill's step 2).
<!-- iterate:end -->

## Arguments

An issue number MUST be provided (e.g., `implement` with issue #103). The MCP endpoint routes PR numbers to sibling skills; if this skill is reached, the supplied number is an issue with no linked PR.

The tool output carries a `Target repo: <id>` directive identifying the repository for `gh` commands that reference issues or PRs (the upstream `<owner>/<name>` when the current repo is a fork, otherwise the current repo). Consume it in step 1 rather than re-deriving the target repo.

An optional `target` branch MAY be provided to override the branch the new branch is created from. When set, the tool output carries a `Target branch override: <target>` directive and the new branch MUST be created from `<target>` instead of the resolved repo default (see step 4).

## Subagent Execution (Optional)

This skill MAY be executed in an isolated subagent to preserve parent context. When invoked with a `--subagent` flag, execute according to your tool:

**Claude Code:**
- MUST spawn a general-purpose subagent using the Agent tool with this brief:
  > You are executing the **`implement`** skill from the SDLC pipeline (`issue` → `implement` → `test` → `commit` → `pr` → `review`).
  > 1. Read the project instructions in `AGENTS.md`
  > 2. Call `sdlc_implement(<the arguments this tool was called with, verbatim>)` and execute the workflow it returns
  > 3. Follow every step faithfully, especially the Invariants section
  > 4. Return a structured summary: accomplishments, key artifacts (branch name, PR URL if applicable), and the next pipeline step prompt from the skill

- Replace the placeholder with the arguments before spawning.
- When the subagent returns, reproduce its full output to the user exactly as written — do not summarize, condense, paraphrase, or omit sections. The user needs to review the complete output to give informed approval. Do not repeat work or add your own commentary.

**Other LLM assistants:**
- Subagent execution may not be supported in your tool. Execute the skill inline following the normal workflow.

## Workflow

### Checklist

1. Resolve target repository
2. Fetch the issue
3. Generate branch name and create branch
4. Assign the issue
5. Gather context
6. Enter planning phase
7. Execute after approval
8. Prompt the user to move onto the test or commit step

### 1. Resolve target repository

The MCP tool resolves the target repository once and appends a `Target repo: <id>` directive to this skill prompt. Consume it — do NOT run `gh repo view` to re-derive it:

- `Target repo: <owner>/<name>` — the current repo is a fork; `<owner>/<name>` is the upstream. All subsequent `gh` commands that reference issues or pull requests MUST include `--repo <owner>/<name>`.
- `Target repo: current repo — omit --repo …` — the current repo is the target; no `--repo` flag is needed.

If the directive is absent — which only happens when the tool could not reach `gh` — surface that `gh` is unavailable and STOP (or ask the user how to proceed). Every `gh` command in the steps below would fail for the same reason, so there is no actionable fallback; do not guess the target repo.

**User override:** If the user explicitly asks to target the fork — by saying "fork", "on the fork", "fork #N", or similar — the target repo MUST be set to the current (fork) repo instead of the injected upstream. The user's explicit intent always takes precedence over the injected directive.

All `gh` commands in subsequent steps that reference issues or PRs MUST include `--repo <target>` when the target repo differs from the current repo.

### 2. Fetch the issue

```bash
gh issue view <number> --repo <target>
```

Read the issue title, body, and labels. If the issue does not exist or is closed, inform the user and stop. The `--repo <target>` flag ensures the issue is fetched from the upstream repo when working from a fork (as resolved in step 1). If the target repo is the current repo, the flag MAY be omitted.

### 3. Generate branch name and create branch

Derive a short, descriptive branch name from the issue number and title:

```
<number>-<kebab-case-summary>
```

Examples:
- `96-fix-worker-factory-credentials`
- `102-add-retry-logic-to-discovery`

The branch name MUST be under 50 characters. Filler words SHOULD be stripped.

Resolve the branch to create from before checking out. Precedence:

1. **Target branch override** — when a `Target branch override: <target>` directive is present in the tool output, the new branch MUST be created from `<target>`.
2. **Repo default** — otherwise the new branch MUST be created from the repository's default branch, resolved dynamically:

   ```bash
   gh repo view --json defaultBranchRef --jq .defaultBranchRef.name
   ```

There is no literal `main` fallback — the default branch MUST always be resolved via `gh`.

```bash
git checkout -b <branch-name> <resolved-base>
```

If the branch already exists, the user MUST be asked whether to switch to it or recreate it.

### 4. Assign the issue

Assign the issue to the current user so that ownership is visible on the board:

```bash
gh issue edit <number> --repo <target> --add-assignee @me
```

The `--repo <target>` flag MUST be included when the target repo differs from the current repo.

### 5. Gather context

Before entering planning phase, MUST read enough of the codebase to plan confidently:

- MUST check whether `.understand-anything/knowledge-graph.json` exists. If it does, MUST use the `understand-chat` skill with a query synthesized from the issue title and body to gather architectural context — component summaries, relationships, and layer assignments — that informs the planning phase by revealing which files, components, and layers are relevant to the issue. If the graph does not exist, skip this bullet and continue.
- MUST read source files referenced in the issue's description.
- MUST read existing tests for the affected modules.
- MUST resolve applicable test guides by calling `sdlc_guides_for` with the candidate or referenced source-file paths and `kind="test"`, then read every returned URI to internalize the relevant testing conventions.
- MUST read project-level instructions (`AGENTS.md`) for build tooling, documentation style, and architecture context.

### 6. Enter planning phase

The execution plan must be presented to the user for approval. It:

- MUST map the issue's requirements to concrete code changes: exact files, functions, classes, and the nature of each modification.
- SHOULD prefer test-first ordering when applicable.
- MUST follow the testing conventions in the test guides resolved via `sdlc_guides_for` (kind=`test`). Test case IDs (e.g., WC-001, VP-001) MUST NOT be assigned — the docstring provides sufficient traceability without the maintenance burden of cross-PR ID schemes.
- MUST include a verification section with the exact command(s) to run the test suite (see the project test guide for the runner command).

### 7. Execute after approval

Once the user approves the plan, implement each step sequentially.

### 8. Prompt the user to move onto the test or commit step

The user MUST be prompted with the next pipeline step: "Ready to generate tests? Run the `test` skill with the issue number to analyze coverage and write tests. Or ready to commit? Run the `commit` skill to stage and commit the changes." DO NOT proceed on your own.

## Edge Cases

- **Branch already exists:** Ask the user whether to switch to it or recreate it.
- **Issue is closed:** Inform the user and stop.
- **Merge conflicts:** Stop and explain the situation rather than trying to resolve automatically.
