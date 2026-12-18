---
name: issue
description: >
  Draft and push a GitHub issue. Use this skill whenever the user says "issue",
  "file an issue", "create an issue", "open a bug report", or similar. If
  `.issue.md` exists in the repo root, it is used as the source. Otherwise the
  issue is drafted interactively from the conversation.
subagent:
  support: optional
  type: general-purpose
  artifacts:
    - issue_url
    - issue_number
    - labels
---

The key words MUST, MUST NOT, SHALL, SHALL NOT, SHOULD, SHOULD NOT, REQUIRED, RECOMMENDED, MAY, and OPTIONAL in this document are to be interpreted as described in RFC 2119.

# Issue Skill

Create a well-structured GitHub issue, either from a prepared `.issue.md` file or interactively from conversation context, or update an existing issue.

## Pipeline Context

This skill is part of the development workflow pipeline: `issue` → `implement` → `test` → `commit` → `pr` → `review`. This skill is the **first** stage. The implement, test, and commit steps are iterative — they can be invoked multiple times for a given issue.

## Arguments

An issue number is OPTIONAL.

- **Absent** — draft and push a **new** issue (the default path). Follow the **Create workflow** below.
- **Present** (e.g., `issue #42`) — **update** the existing issue with that number. Follow the **Update workflow** below instead of the Create workflow.

The tool output carries a `Target repo: <id>` directive identifying the repository for `gh` commands that reference issues or PRs (the upstream `<owner>/<name>` when the current repo is a fork, otherwise the current repo). Consume it in the "Resolve target repository" step rather than re-deriving the target repo.

## Invariants

- MUST NOT push the issue to GitHub until the user explicitly approves the draft.
- MUST NOT edit an existing issue until the user explicitly approves the proposed changes.
- MUST use a heredoc for the `gh issue create` body to avoid shell escaping issues.
- MUST use `gh issue edit <n> --body-file` (not an inline `--body`) when updating an existing issue's body.
- MUST NOT add the `--assignee` flag -- issues are not auto-assigned at creation.
- MUST use the `understand-chat` skill to query the knowledge graph for context gathering when `.understand-anything/knowledge-graph.json` exists.

## Subagent Execution (Optional)

This skill MAY be executed in an isolated subagent to preserve parent context. When invoked with a `--subagent` flag, execute according to your tool:

**Claude Code:**
- MUST spawn a general-purpose subagent using the Agent tool with this brief:
  > You are executing the **`issue`** skill from the SDLC pipeline (`issue` → `implement` → `test` → `commit` → `pr` → `review`).
  > 1. Read the project instructions in `AGENTS.md`
  > 2. Call `sdlc_issue(<the arguments this tool was called with, verbatim>)` and execute the workflow it returns
  > 3. Follow every step faithfully, especially the Invariants section
  > 4. Return a structured summary: accomplishments, key artifacts (issue URL, issue number, labels), and the next pipeline step prompt from the skill

- Replace the placeholder with the arguments before spawning.
- When the subagent returns, reproduce its full output to the user exactly as written — do not summarize, condense, paraphrase, or omit sections. The user needs to review the complete output to give informed approval. Do not repeat work or add your own commentary.

**Other LLM assistants:**
- Subagent execution may not be supported in your tool. Execute the skill inline following the normal workflow.

## Create workflow

Follow this workflow when **no issue number** is supplied (the default path).

### Checklist

1. Determine the source
2. Resolve target repository
3. Gather knowledge graph context
4. Draft interactively
5. Suggest labels
6. Show draft for approval
7. Push the issue
8. Clean up `.issue.md` (if applicable)
9. Return the issue URL
10. Prompt the user to move onto the implement step

### 1. Determine the source

Check whether `.issue.md` exists in the repository root:

```bash
test -f .issue.md && echo "exists" || echo "missing"
```

- **If `.issue.md` exists** — read it. The first `# heading` MUST be parsed as the issue title and the remaining content as the body. Proceed to step 3.
- **If `.issue.md` does not exist** — draft the issue interactively (step 2).

### 2. Resolve target repository

The MCP tool resolves the target repository once and appends a `Target repo: <id>` directive to this skill prompt. Consume it — do NOT run `gh repo view` to re-derive it:

- `Target repo: <owner>/<name>` — the current repo is a fork; `<owner>/<name>` is the upstream. All subsequent `gh` commands that reference issues or pull requests MUST include `--repo <owner>/<name>`.
- `Target repo: current repo — omit --repo …` — the current repo is the target; no `--repo` flag is needed.

If the directive is absent — which only happens when the tool could not reach `gh` — surface that `gh` is unavailable and STOP (or ask the user how to proceed). Every `gh` command in the steps below would fail for the same reason, so there is no actionable fallback; do not guess the target repo.

**User override:** If the user explicitly asks to target the fork — by saying "fork", "on the fork", "fork #N", or similar — the target repo MUST be set to the current (fork) repo instead of the injected upstream. The user's explicit intent always takes precedence over the injected directive.

All `gh` commands in subsequent steps that reference issues or PRs MUST include `--repo <target>` when the target repo differs from the current repo.

### 3. Gather knowledge graph context

MUST check whether a knowledge graph exists:

```bash
test -f .understand-anything/knowledge-graph.json && echo "exists" || echo "missing"
```

If the graph exists, MUST use the `understand-chat` skill with a query synthesized from the conversation context (the user's description of the problem or feature) to gather architectural context — component summaries, relationships, and layer assignments — that helps scope the issue by revealing which components and layers are relevant. If the graph does not exist, skip this step and continue.

### 4. Draft interactively

Based on conversation context, MUST determine the issue type and draft using the matching template. All templates share the same structure — only the field names and auto-label differ.

Issue titles MUST be written in the imperative mood. Issue body prose SHOULD use the imperative mood for proposed actions and present tense for descriptions of current system state.

Prose in issue bodies MUST NOT be hard-wrapped at a fixed column width. Write each sentence or logical phrase as a single unwrapped line. Markdown renderers handle line wrapping automatically — manual line breaks inside paragraphs create unnecessary diffs and awkward rendering.

**Bug** (label: `bug`):

```markdown
# <title>

## Description

<What is the bug? Steps to reproduce if applicable.>

## Expected Behavior

<What did you expect to happen?>

## Root Cause

<What is causing the bug? Include relevant code snippets.>
```

**Feature** (label: `feature`):

```markdown
# <title>

## Description

<What is the feature? Describe the desired behavior.>

## Motivation

<Why is this feature needed? What problem does it solve?>

## Expected Outcome

<What should be true when this is done?>
```

**Refactor** (label: `refactor`):

```markdown
# <title>

## Description

<What should be restructured and what does the end state look like?>

## Motivation

<Why is this restructuring needed?>

## Expected Outcome

<What should be true when this is done?>
```

**Test** (label: `test`):

```markdown
# <title>

## Description

<What needs to be tested or what test infrastructure is needed?>

## Motivation

<Why is this test work needed? What gap does it fill?>

## Expected Outcome

<What should be true when this is done?>
```

**CI/CD** (label: `cicd`):

```markdown
# <title>

## Description

<What CI/CD change is needed?>

## Motivation

<Why is this change needed? What does it improve?>

## Expected Outcome

<What should be true when this is done?>
```

**Build** (label: `build`):

```markdown
# <title>

## Description

<What build system or dependency change is needed?>

## Motivation

<Why is this change needed?>

## Expected Outcome

<What should be true when this is done?>
```

For issue types backed by a GitHub form template (Bug, Feature), the **Expected outcome** / **Expected behavior** section is required by the form and MUST be included. For fallback-only templates (Refactor, Test, CI/CD, Build), the section MAY be omitted if it is not relevant.

When the project defines a GitHub issue form template in `.github/ISSUE_TEMPLATE/` that matches the issue type (e.g., `bug.yaml` for bugs, `feature.yaml` for features), the skill MUST mirror the form template's section structure instead of using the built-in Markdown template above. The built-in Markdown templates serve as a fallback for issue types that do not have a corresponding GitHub form template.

The draft MUST be shown to the user and iterated until they approve.

### 5. Suggest labels

The issue content MUST be analyzed and one or more labels suggested from the repository's label set:

| Label | Use when |
|-------|----------|
| `bug` | Something isn't working |
| `feature` | New feature or capability |
| `refactor` | Code restructuring without behavior change |
| `test` | The core focus is test coverage or test infrastructure |
| `cicd` | CI/CD pipeline changes |
| `build` | Build system or dependency changes |

Each label SHOULD only be applied when the issue's **primary focus** matches that category. For example, a bug fix will naturally include tests as part of its implementation — that MUST NOT warrant the `test` label. The `test` label is reserved for issues whose core purpose is adding, fixing, or improving tests or test infrastructure.

The suggested labels MUST be shown alongside the draft for user approval.

### 6. Show draft for approval

The full issue (title, body, labels) MUST be presented to the user. The issue MUST NOT be pushed until the user explicitly approves.

### 7. Push the issue

A heredoc MUST be used for the body to avoid shell escaping issues:

```bash
gh issue create --repo <target> --title "<title>" --label "<label1>,<label2>" --body "$(cat <<'EOF'
<body>
EOF
)"
```

The `--repo <target>` flag MUST be included when the target repo differs from the current repo (as resolved in step 2). The `--assignee` flag MUST NOT be used — issues are not auto-assigned.

### 8. Clean up `.issue.md`

If the issue was created from `.issue.md`, the user MUST be asked whether to delete the file now that the issue has been pushed. If they agree:

```bash
rm .issue.md
```

### 9. Return the issue URL

The issue URL returned by `gh issue create` MUST be printed so the user can access it directly.

The user SHOULD be prompted with the next pipeline step: "Ready to implement? Run the `implement` skill with the issue number to create a branch and start planning."

### 10. Prompt the user to move onto the implement step

The user MUST be prompted with the next pipeline step: "Ready to implement? Run the `implement` skill with the issue number to create a branch and start planning." When working from a fork, note that the issue number refers to the issue on the upstream repo. DO NOT proceed on your own.

## Update workflow

Follow this workflow when an **issue number is supplied**. The goal is to apply a targeted edit to an existing issue — not to rewrite it from scratch.

### Checklist

1. Resolve target repository
2. Fetch the existing issue
3. Analyze the intended changes
4. Pre-check labels
5. Present the diff for approval
6. Edit the issue
7. Return the issue URL

### 1. Resolve target repository

Resolve the target repository exactly as in the Create workflow's "Resolve target repository" step: consume the injected `Target repo: <id>` directive from the tool output (the upstream `<owner>/<name>` when the current repo is a fork, otherwise the current repo). If the directive is absent, `gh` is unavailable — surface that and STOP, exactly as the Create workflow's step does, since every `gh` command below would fail. The user-prose fork override still takes precedence. All `gh` commands below that reference the issue or its labels MUST include `--repo <target>` when the target repo differs from the current repo.

### 2. Fetch the existing issue

Fetch the current title, body, and labels:

```bash
gh issue view <n> --repo <target> --json title,body,labels,state
```

- **If the issue does not exist** — `gh` exits non-zero. Surface the error to the user and stop; do not attempt to create a new issue.
- **If the issue is closed** (`state` is `CLOSED`) — do NOT silently edit it. Ask the user whether to reopen it (`gh issue reopen <n> --repo <target>`) before editing, or to refuse the update. Proceed only on the user's explicit instruction.

Record the fetched title, body, and label set as the **current** state — this is the baseline for the diff.

### 3. Analyze the intended changes

Determine the intended changes from the conversational context — what the user asked to add, remove, clarify, or relabel. Compute a **targeted** edit against the current state: change only what the user asked to change. MUST NOT reflow, reword, or restructure untouched prose, and MUST NOT reorder existing sections.

When the current body follows a GitHub form-template structure (the issue was created from a form template in `.github/ISSUE_TEMPLATE/`), the section ordering MUST be preserved and the surrounding sections MUST NOT be reflowed — insert or amend content within the relevant section only.

### 4. Pre-check labels

When the intended changes add or remove labels, the label names MUST be validated against the repository's label set **before** editing, so unknown labels surface early:

```bash
gh label list --repo <target> --json name --jq '.[].name'
```

Any label to be added that is not in this set MUST be surfaced to the user before proceeding — do not pass an unknown label to `gh issue edit`. Resolve the discrepancy (correct the name, or ask the user to create the label) before continuing.

### 5. Present the diff for approval

Present the proposed change as a unified diff inside a fenced ` ```diff ` block, showing the current versus proposed **title**, **body**, and **labels**. The diff MUST be targeted — show only the lines that change plus minimal surrounding context, not a full rewrite of the issue:

````markdown
```diff
 # <unchanged title line for context>
@@ Body @@
-<removed line>
+<added line>
@@ Labels @@
-<removed label>
+<added label>
```
````

The user MUST explicitly approve the diff before any edit is posted. DO NOT proceed on your own.

### 6. Edit the issue

After approval, post the edit with `gh issue edit`. Write the new body to a temporary file and pass it via `--body-file` so the body is applied verbatim without shell-escaping issues:

```bash
gh issue edit <n> --repo <target> \
  --title "<new title>" \
  --body-file <path> \
  --add-label "<label>" \
  --remove-label "<label>"
```

- Include `--title` only when the title changes.
- Include `--body-file` only when the body changes; the file MUST contain the full proposed body.
- Include `--add-label` / `--remove-label` only for labels that actually change. Every `--add-label` value MUST have passed the step-4 pre-check.
- The `--repo <target>` flag MUST be included when the target repo differs from the current repo.

### 7. Return the issue URL

Print the issue URL returned by `gh issue edit` so the user can review the updated issue directly. If further changes are still needed, the user MAY re-run this skill with the same issue number.
