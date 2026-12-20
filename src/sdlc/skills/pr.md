---
name: pr
description: >
  Review committed changes on a branch and create a draft pull request. Use
  this skill whenever the user says "pr", "create a PR for #N", "open a PR",
  or similar. Accepts an issue number, reviews the branch diff, and drafts a
  PR description based on what was actually implemented.
subagent:
  support: optional
  type: general-purpose
  artifacts:
    - pr_url
    - pr_number
    - branch_name
---

The key words MUST, MUST NOT, SHALL, SHALL NOT, SHOULD, SHOULD NOT, REQUIRED, RECOMMENDED, MAY, and OPTIONAL in this document are to be interpreted as described in RFC 2119.

# PR Skill

Review committed source and test changes on a branch and create a draft pull request with a description based on what was actually implemented.

## Pipeline Context

This skill is part of the development workflow pipeline: `issue` → `implement` → `test` → `commit` → `pr` → `review`. This skill is the **fifth** stage. After review feedback is received, the user re-enters the loop at the `implement` skill to address comments, then optionally re-runs the `test` and `commit` skills before re-running the `pr` skill to update the description.

## Invariants

- MUST always create the PR as a draft -- never mark it ready for review automatically.
- MUST NOT create the PR until the user explicitly approves the description.
- MUST match the PR title exactly to the issue title with ` — Closes #<number>` appended.
- MUST describe the net `<base>..HEAD` diff in the PR body, where `<base>` is the resolved base branch, not the sequence of changes across the PR's commits. `<base>` is resolved by precedence (see step 3): a `Target branch override: <target>` directive when present, otherwise the existing PR's base branch (`gh pr view <number> --json baseRefName`) when a PR exists, otherwise the repo default branch resolved via `gh repo view --json defaultBranchRef --jq .defaultBranchRef.name`. There is no literal `main` fallback. If a file, block, or behavior was added and later removed within the same PR (e.g., via fixup rebase or interactive history rewriting), it MUST NOT appear in the description — from the base branch's perspective it never existed.
- MUST use a heredoc for the `gh pr create` body to avoid shell escaping issues.
- MUST structure the PR description according to the project's PR template if one exists, otherwise the built-in format defined in this document.
- MUST assign the PR to the current user upon creation via `gh pr edit <number> --add-assignee @me`.
- MUST use the `understand-chat` skill to query the knowledge graph for context gathering when `.understand-anything/knowledge-graph.json` exists.

<!-- iterate:begin -->
## Iterate mode

When an `Iterate mode:` directive is present this skill runs inside `sdlc_iterate`, and exactly these rules are waived:

- **"MUST NOT create the PR until the user explicitly approves the description"** and step 6's approval: show the draft, then create or update the PR without waiting.

The PR is still a draft and is never marked ready. Push only when the loop's push policy allows it (the `iterate` skill's step 5). Any count the description gives about the loop is taken from `sdlc_iterate_summary(<N>, prose=…)` with the `iterate` skill's step-10 tokens, never typed; the run has not ended yet, so the prose states no `{{condition}}` and is never omitted for the default; before writing the body, pass it to `sdlc_iterate_lint(<N>, body=…)` and remove every hit (a finding id, a path to the run's artifacts). After a second `invalid-prose`, the description states no loop count. On a hands-off run (`Hands-off: on`), the description lists the loop's auto-accepted decisions with `{{auto_accepted}}`, which renders them without ids.
<!-- iterate:end -->

## Arguments

An issue number MUST be provided (e.g., `pr` with issue #103). The issue number is used to identify the branch (`<number>-<kebab-case-summary>`) and to link the PR via `Closes #<number>`.

The tool output carries a `Target repo: <id>` directive identifying the repository for `gh` commands that reference issues or PRs (the upstream `<owner>/<name>` when the current repo is a fork, otherwise the current repo). Consume it in step 1 rather than re-deriving the target repo.

An optional `target` branch MAY be provided to override the PR base. When set, the tool output carries a `Target branch override: <target>` directive and the PR MUST be based against `<target>` instead of the existing PR base or resolved repo default (see step 3 and step 7).

## Subagent Execution (Optional)

This skill MAY be executed in an isolated subagent to preserve parent context. When invoked with a `--subagent` flag, execute according to your tool:

**Claude Code:**
- MUST spawn a general-purpose subagent using the Agent tool with this brief:
  > You are executing the **`pr`** skill from the SDLC pipeline (`issue` → `implement` → `test` → `commit` → `pr` → `review`).
  > 1. Read the project instructions in `AGENTS.md`
  > 2. Call `sdlc_pr(<the arguments this tool was called with, verbatim>)` and execute the workflow it returns
  > 3. Follow every step faithfully, especially the Invariants section
  > 4. Return a structured summary: accomplishments, key artifacts (PR URL, PR number, branch name), and the next pipeline step prompt from the skill

- Replace the placeholder with the arguments before spawning.
- When the subagent returns, reproduce its full output to the user exactly as written — do not summarize, condense, paraphrase, or omit sections. The user needs to review the complete output to give informed approval. Do not repeat work or add your own commentary.

**Other LLM assistants:**
- Subagent execution may not be supported in your tool. Execute the skill inline following the normal workflow.

## Workflow

### Checklist

1. Resolve target repository
2. Identify the issue and branch
3. Review the branch diff
4. Gather knowledge graph context
5. Draft the PR description
6. Show draft for approval
7. Push and create the draft PR
8. Return the PR URL

### 1. Resolve target repository

The MCP tool resolves the target repository once and appends a `Target repo: <id>` directive to this skill prompt. Consume it — do NOT run `gh repo view` to re-derive it:

- `Target repo: <owner>/<name>` — the current repo is a fork; `<owner>/<name>` is the upstream. All subsequent `gh` commands that reference issues or pull requests MUST include `--repo <owner>/<name>`, the default PR base becomes the upstream repo's default branch, and the PR will be opened against the upstream repo.
- `Target repo: current repo — omit --repo …` — the current repo is the target; no `--repo` flag is needed.

If the directive is absent — which only happens when the tool could not reach `gh` — surface that `gh` is unavailable and STOP (or ask the user how to proceed). Every `gh` command in the steps below would fail for the same reason, so there is no actionable fallback; do not guess the target repo.

**User override:** If the user explicitly asks to target the fork — by saying "fork", "on the fork", "fork #N", or similar — the target repo MUST be set to the current (fork) repo instead of the injected upstream. The user's explicit intent always takes precedence over the injected directive.

All `gh` commands in subsequent steps that reference issues or PRs MUST include `--repo <target>` when the target repo differs from the current repo.

### 2. Identify the issue and branch

Fetch the issue:

```bash
gh issue view <number> --repo <target>
```

Read the issue title, body, and labels. If the issue does not exist or is closed, inform the user and stop.

Check out the branch. The branch name follows the convention `<number>-<kebab-case-summary>`:

```bash
git fetch origin
git checkout <branch>
```

If the branch does not exist, inform the user that the implement skill must be run first and stop.

Check for an existing PR:

```bash
gh pr list --repo <target> --search "Closes #<number>" --json number --jq '.[0].number'
```

If a PR already exists, this is an update — the description will be edited rather than a new PR created.

### 3. Review the branch diff

Resolve the base branch `<base>` before diffing. Precedence:

1. **Target branch override** — when a `Target branch override: <target>` directive is present in the tool output, `<base>` MUST be `<target>`.
2. **Existing PR base** — otherwise, when a PR already exists (detected in step 2), `<base>` MUST be that PR's base branch:

   ```bash
   gh pr view <number> --repo <target-repo> --json baseRefName --jq .baseRefName
   ```

3. **Repo default** — otherwise `<base>` MUST be the repository's default branch, resolved dynamically:

   ```bash
   gh repo view --json defaultBranchRef --jq .defaultBranchRef.name
   ```

There is no literal `main` fallback — the base MUST always resolve to an override, an existing PR base, or the `gh`-resolved default branch.

Then diff against the resolved base:

```bash
git merge-base HEAD <base>
git log <merge-base>..HEAD --oneline
git diff <merge-base>..HEAD
git diff <merge-base>..HEAD --stat
```

Analyze all committed source and test changes. Understand what was implemented, what was refactored, what tests were added or modified.

### 4. Gather knowledge graph context

MUST check whether a knowledge graph exists:

```bash
test -f .understand-anything/knowledge-graph.json && echo "exists" || echo "missing"
```

If the graph exists, MUST use the `understand-chat` skill with a query listing the changed files and branch diff summary to gather architectural context — component summaries, relationships, and layer assignments — that provides architectural context for writing the PR description. If the graph does not exist, skip this step and continue.

### 5. Draft the PR description

#### 4a. Detect a PR template

Before drafting, check whether the repository provides a PR template:

```bash
cat "$(git rev-parse --show-toplevel)/.github/pull_request_template.md" 2>/dev/null
```

- **If the file exists** — read its section headings (lines starting with `##`) and use them as the scaffold for the PR body. Populate each section contextually based on the diff analysis from step 3. Any guidance inside HTML comments (`<!-- ... -->`) informs what content belongs in that section but MUST NOT appear in the final PR body.
- **If the file does not exist** — fall back to the built-in three-section format defined below.

The remaining rules in this step apply regardless of whether a template is used.

#### 4b. Title

The PR title MUST match the associated issue title exactly with ` — Closes #<number>` appended to the end.

#### 4c. Body prose rules

All PR description prose MUST be written in the imperative mood — "Add retry logic" not "Adds retry logic" or "Added retry logic". This applies to the title, summary, and proposed changes. Descriptions of the current state of the system are exempt and SHOULD use present tense — "The registry stores entries in memory" not "Store entries in memory".

Prose in PR descriptions MUST NOT be hard-wrapped at a fixed column width. Write each sentence or logical phrase as a single unwrapped line. Markdown renderers handle line wrapping automatically — manual line breaks inside paragraphs create unnecessary diffs and awkward rendering.

#### 4d. Built-in section format (fallback)

When no PR template file is detected, the PR description MUST contain a **Summary** and **Proposed changes** section. A **Test cases** section MUST be included when the PR contains code changes; it MAY be omitted for PRs that only modify documentation, configuration, or other non-code files.

**Summary** — A recap of what was implemented, the high-level approach, and any trade-offs worth noting. The summary is based on the actual diff, not the issue body. The summary MUST end with `Closes #<number>` to link the issue.

**Proposed changes** — Subsections for each logical change, derived from the committed diff. Design rationale SHOULD be included where useful.

**Test cases** (code changes only) — An enumerated Given-When-Then table summarizing the test coverage from committed test files. Read the test files and generate a table in this format:

| # | Test Suite | Given | When | Then | Coverage Target |
|---|------------|-------|------|------|-----------------|
| 1 | `TestParser` | A parser with default config | Empty input is processed | Returns an empty result | Default behavior |

The first word of every plain-language table entry MUST be capitalized. Table entries MUST NOT end with punctuation (no trailing periods, commas, etc.). Code spans in entries (e.g., `` `foo.bar()` is called ``) are exempt from the capitalization rule.

### 6. Show draft for approval

The full PR (title, body, branch name) MUST be presented to the user. The PR MUST NOT be created until the user explicitly approves.

### 7. Push and create the draft PR

Push the branch if not already pushed:

```bash
git push -u origin <branch-name>
```

**Creating a new PR:**

A heredoc MUST be used for the body to avoid shell escaping issues. The `--base <base>` flag MUST be passed so the PR targets the same branch the diff was computed against in step 3:

```bash
gh pr create --draft --base <base> --title "<title>" --body "$(cat <<'EOF'
<body>
EOF
)"
```

When the repo is a fork (detected in step 1), add `--repo <upstream-owner>/<upstream-name>` so the PR is opened against the upstream repo.

The PR MUST always be created as a **draft**. The user marks it ready for review when satisfied.

After the PR is created, link the issue to the PR in the Development sidebar:

```bash
gh issue develop <issue-number> --repo <target> --branch <branch-name>
```

If the command is not available in the installed `gh` version, the `Closes #<number>` reference in the PR body serves as the fallback.

**Updating an existing PR:**

If a PR already exists (detected in step 2), update the description instead of creating a new PR:

```bash
gh pr edit <pr-number> --repo <target> --body "$(cat <<'EOF'
<updated body>
EOF
)"
```

The `--repo <target>` flag MUST be included when the target repo differs from the current repo.

After the PR is created (or updated), assign it to the current user:

```bash
gh pr edit <number> --repo <target> --add-assignee @me
```

The `--repo <target>` flag MUST be included when the target repo differs from the current repo.

### 8. Return the PR URL

The PR URL MUST be printed so the user can access it directly.

The user MUST be informed that the draft PR is created and can be marked ready for review via `gh pr ready <number>`. Note that if review feedback is received, they can re-enter the implementation loop by running the `implement` skill again.
