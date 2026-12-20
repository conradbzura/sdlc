---
name: implement-feedback
description: >
  Address the findings recorded in a local review document for an open
  pull request. Invoked by the `sdlc_implement` MCP endpoint when a local
  `.sdlc/reviews/issue-#<N>/review-<#>/round-<k>.md` document is selected —
  the latest review by default, an explicit `--review <int>` review,
  or a document freshly converted from a `--review <pr-url>`. Walks through
  findings sequentially with per-finding evaluation, approval, and
  fixup-commit guidance.
subagent:
  support: optional
  type: general-purpose
  artifacts:
    - branch_name
    - pr_url
    - pr_number
    - findings_addressed
---

The key words MUST, MUST NOT, SHALL, SHALL NOT, SHOULD, SHOULD NOT, REQUIRED, RECOMMENDED, MAY, and OPTIONAL in this document are to be interpreted as described in RFC 2119.

# Implement Feedback Skill

Walk through the findings in a local review document systematically, one finding at a time, with per-finding evaluation and approval gates. Generate ready-to-execute fixup-commit commands after each remediation; do not auto-commit.

## Pipeline Context

This skill is part of the development workflow pipeline: `issue` → `implement` → `test` → `commit` → `pr` → `review`. The `sdlc_implement` MCP endpoint dispatches between three sibling prompts based on PR state and the `--review` selector — this skill is returned when a local review document is selected: the latest round of the latest `.sdlc/reviews/issue-#<N>/review-<#>/` for the closing issue (the default when one exists), an explicit `--review <int>` review, or a document just converted from a `--review <pr-url>`. Fresh-start work is routed to the `implement` skill; mid-implementation continuation with no local review document is routed to the `implement-continue` skill.

## Implementation Notes

This skill does **not** use the structured planning interface (`EnterPlanMode` for Claude Code, structured-plan-text for other LLM assistants). Instead, each finding gets its own inline mini-plan and approval gate during the sequential walkthrough. Reserve the planning interface for end-to-end implementation tasks; per-finding remediation works better as a conversational loop.

## Invariants

- MUST verify the server-supplied finding enumeration by re-reading the LOCAL review document the endpoint named before walking through findings.
- MUST order findings by the canonical severity sequence (correctness → code quality → integration tests → unit tests → style → docs), within which the document's own tiering — blocking, then advisory, then incidental — is honored.
- MUST walk Tier 1 and Tier 2 findings only. An **incidental** finding does not pertain to the issue this PR closes; it is reported as a deferral already recorded in the review document and MUST NOT be walked through the per-finding approval gate, because remediating it here is the scope creep the tier exists to prevent.
- MUST track findings as a todo list, one task per walked finding, kept visible to the user.
- MUST present findings sequentially. For each finding the agent MUST restate the finding with its `Reference` (which may be `file:line`, a whole-file path, or an issue-level reference), evaluate correctness/relevance, present the document's pre-selected `[x]` remediation as the recommended option (alongside any alternatives), and wait for explicit user approval before editing.
- MUST NOT auto-commit. After each approved remediation, MUST emit a copy-paste-able `git commit --fixup=<sha>` block mapping each touched file back to the commit on the branch that owns that surface. The agent MUST NOT execute these commands.
- MUST prompt the user to run `sdlc_commit` when they are ready to commit the accumulated remediations.
- MUST NOT proceed to the next pipeline step autonomously.
- MUST use the `understand-chat` skill to query the knowledge graph for context gathering when `.understand-anything/knowledge-graph.json` exists.

<!-- iterate:begin -->
## Iterate mode

When an `Iterate mode:` directive is present this skill runs inside `sdlc_iterate`, and exactly these rules are waived:

- **The per-finding approval gate** — the Invariants' "wait for explicit user approval before editing" and step 7's item 4: walk only the findings whose ids the loop carries in from the last verdict's `Gating:` line, applying each one's pre-selected `[x]` remediation without asking (a reverted finding excepted, below), and report the other Tier 1 and Tier 2 findings as debt, as Tier 3 is reported — a deferred defect (`**Escalated:** … after repair`) as awaiting the user's confirmation; this replaces the advisory election. A gating finding with no `[x]`, or with only `Other` checked, is not applied: escalate. An `Auto-accept: on` directive says otherwise.
- **"MUST NOT auto-commit"** and step 8's **"The agent MUST NOT execute these commands"**: after each remediation, stage only its files and run its commit command yourself, keeping both trailers in the message's final block (the `Pin:` trailer only for a `defect`). For a finding with an owning commit use `git commit --fixup=<sha> --trailer "Pin: <id> — files: <paths>; command: <command>" --trailer "Remediates: <id>"`, one per owning commit when the remediation spans several; for an omission, `git commit -m "<type>: <subject>" --trailer "Pin: <id> — files: <paths>; command: <command>" --trailer "Remediates: <id>"`, never a `--fixup` against an invented sha. Then return each sha to the loop, which checks it before the next finding.
- Step 7's item 5 **pin** for a finding carrying `**Confirmed by user:**`: it needs no `Pin:` trailer, since its artifact cannot pin it, and the loop closes it by corroboration or the next batched confirmation, never a pin, and `record_round` still adds its closure to that confirmation.
- **"MUST prompt the user to run `sdlc_commit`"**, **"MUST NOT proceed to the next pipeline step autonomously"** and step 9's prompt: return to the `iterate` skill instead.

Before editing for a finding, record a one-line hypothesis — what you will change, and the evidence you expect to close the finding — with `sdlc_iterate_record(<N>, event="hypothesis", finding="<id>", hypothesis="<…>")`. With the remediation's files staged and before its commit, call `sdlc_iterate_churn(<N>, "<id>")`: `PASS` or `ADMIT` → commit; `ESCALATE (churn)` → commit nothing, leave the patch staged, name its files and return to the loop, which ends the run. A finding named in the `Reverted remediations:` directive takes the checked option only if no listed reverted commit implemented it (`git show <sha>`); otherwise apply a listed `[ ]` alternative, recording it as the hypothesis, and when only `Other` remains, escalate `no-alternative` (unless `Auto-accept: on`).

A finding step 7's evaluation judges stale or invalid is left unremediated and named in your report: the next round's reviewers close or reject it, not you.

The loop checks every commit and escalates when one edits a test, fixture, helper or `conftest.py` that existed at round 1; adds a skip or deselect marker; removes or weakens an assertion; adds a `noqa`, `type: ignore`, `pragma` or `pylint: disable`; touches a file outside the approved set; changes a public Python signature; or exceeds `max-remediation-lines`. A remediation that can only be done one of those ways is not committed: name it in your report instead (under `Auto-accept: on`, one that trips only the scope check may be).
<!-- iterate:end -->

## Arguments

The MCP endpoint supplies a rendered review-document block appended below this skill prompt. The block carries the source document path (the latest round of the selected review under `.sdlc/reviews/issue-#<N>/`), the issue number, the iteration and round, and the enumerated findings — each with its id, severity, `Reference`, title and touched commit, in the document's own structure, ordered blocking, then advisory, then incidental. When that outline would push the return past 50,000 characters, the block lists each finding on one tab-separated `id`, `severity`, `reference`, `touched commit` line instead, and step 3's fetch supplies the titles. **Each finding's `Issue` text and `Remediation` checklist are elided** behind a marker — the block names every finding but carries no bodies, so a walk pays for a finding when it reaches it rather than for all of them up front. Fetch a body with `sdlc_review_findings(<the document path>, [<ids>])`; a batch too large for one return is cut, and its closing `Not rendered (return limit):` line names the call that fetches the rest. The document was selected by the `--review` argument: the latest review by default, an explicit `--review <int>` review, or a document just converted from a `--review <pr-url>` (in which case each finding carries a generic pre-selected "address the reviewer's comment" remediation that the user disambiguates per finding). The agent MUST treat the rendered block as a starting point and re-read the named local document (step 3) to confirm completeness before walking through findings. The endpoint also appends a `Target repo: <id>` directive identifying the repository for `gh` commands that reference issues or PRs (the upstream `<owner>/<name>` when the current repo is a fork, otherwise the current repo); consume it in step 1 rather than re-deriving the target repo.

## Subagent Execution (Optional)

This skill MAY be executed in an isolated subagent to preserve parent context. When invoked with a `--subagent` flag, execute according to your tool:

**Claude Code:**
- MUST spawn a general-purpose subagent using the Agent tool with this brief:
  > You are executing the **`implement-feedback`** skill from the SDLC pipeline (`issue` → `implement` → `test` → `commit` → `pr` → `review`).
  > 1. Read the project instructions in `AGENTS.md`
  > 2. Call `sdlc_implement(<the arguments this tool was called with, verbatim>)` and execute the workflow it returns
  > 3. Follow every step faithfully, especially the Invariants section
  > 4. Return a structured summary: accomplishments, findings addressed, fixup-commit commands emitted, and the next pipeline step prompt from the skill

- Replace the placeholder with the arguments before spawning; for a `--review <pr-url>` call, pass `--review <the review number the conversion wrote>` instead, so the subagent does not convert the PR's review again.
- When the subagent returns, reproduce its full output to the user exactly as written — do not summarize, condense, paraphrase, or omit sections. The user needs to review the complete output to give informed approval. Do not repeat work or add your own commentary.

**Other LLM assistants:**
- Subagent execution may not be supported in your tool. Execute the skill inline following the normal workflow.

## Workflow

### Checklist

1. Resolve target repository
2. Check out the PR branch
3. Verify findings
4. Order findings by severity
5. Track findings as a todo list
6. Gather context
7. Walk through findings sequentially
8. Emit fixup commands after each remediation
9. Prompt the user to run `sdlc_commit`

### 1. Resolve target repository

The MCP tool resolves the target repository once and appends a `Target repo: <id>` directive to this skill prompt. Consume it — do NOT run `gh repo view` to re-derive it. `Target repo: <owner>/<name>` means the current repo is a fork and `gh` commands referencing issues or PRs MUST include `--repo <owner>/<name>`; `Target repo: current repo …` means no `--repo` flag is needed. If the directive is absent — which only happens when the tool could not reach `gh` — surface that `gh` is unavailable and STOP (or ask the user how to proceed). Every `gh` command in the steps below would fail for the same reason, so there is no actionable fallback; do not guess the target repo.

**User override:** If the user explicitly asks to target the fork — by saying "fork", "on the fork", "fork #N", or similar — the target repo MUST be set to the current (fork) repo instead of the injected upstream. The user's explicit intent always takes precedence over the injected directive.

All `gh` commands in subsequent steps that reference issues or PRs MUST include `--repo <target>` when the target repo differs from the current repo.

### 2. Check out the PR branch

The appended block names the closing issue `#<N>` but not the PR branch, so resolve the PR that closes `#<N>` and check out its head branch. Find the linked PR and read its head ref:

```bash
gh pr list --repo <target> --search "Closes #<N>" --json number,headRefName --jq '.[0]'
```

(Omit `--repo <target>` when the target is the current repo, per step 1.)

Then fetch and check out that branch:

```bash
git fetch origin <branch> && git checkout <branch>
```

If the working tree has uncommitted changes that would conflict with the checkout, stop and ask the user how to proceed. If no open PR closes `#<N>` (the review document predates the PR being reopened, or the branch was deleted), stop and ask the user which branch to work on.

### 3. Verify findings

The server-supplied enumeration is the starting point but MUST be verified against its source — the LOCAL review document named in the appended block. Read its **finding enumeration**, not the whole file:

`sdlc_review_findings("<the Path: line of the appended block>", [])`

Use the `Path:` the block names, verbatim. It is the selected review's **latest round** — `review-<#>/round-1.md` for round 1, `review-<#>/round-<k>.md` after a re-review — so do not rebuild it from the iteration number.

An empty id list returns the enumeration alone — one `id / severity / reference / title` line per finding, no bodies — which is exactly what this step needs. It runs the same parser that produced the injected block, so the two cannot disagree by construction.

Do **not** `cat` the document here, and do **not** shell out to `uv run python -c "from sdlc import ..."`: `uv run` resolves against the REVIEWED project's environment, and this package is installed out of process, so the import fails in every project but the one that develops it. The injected block already elides every finding's body precisely so this walk pays for a finding when it reaches it; reading the file whole puts all of them back in context, makes step 7's fetch redundant ceremony, and gives up the saving on the larger of the two consumers. Step 7 fetches each body at its point of use.

This is a local artifact `sdlc_review` (or a `--review <pr-url>` conversion) wrote; nothing is re-queried from GitHub. The document is the authoritative finding set for this round — there is no GitHub `isResolved` state to consult, because the review was never posted to GitHub.

The findings are recorded in the document under up to three severity tiers and ALL of them MUST be enumerated — a tier you do not read is a tier you cannot report:

- **Tier 1 — Blocking** — a correctness defect, or an implementation that does something other than what the issue asked for. Gates approval.
- **Tier 2 — Advisory** — on-issue work that adds to technical debt if it is not addressed now; the user elects which to fix.
- **Tier 3 — Incidental** — a real observation about a file this PR happens to touch, not about the work the issue specified. Recorded as a deferral, carried as a candidate for a future issue, and not remediated here. Absent from documents written before this tier existed, and from paths-mode documents, which have no originating issue.

Each finding carries a stable id, a `Basis` (`defect`, `criterion`, `rule` or `judgement`, or `unrecorded` on a document that predates the field), a `Reference` (a `file:line` citation, a whole-file path, or an issue-level reference for line-less findings), an `Issue` section with evidence, and a `Remediation` checklist whose pre-selected `[x]` option is the consolidator's recommendation. The rendered block carries the ids and references, and the titles unless it is the enumeration fallback (then step 3's fetch supplies them); the `Issue` and `Remediation` are fetched per finding in step 7. Use this enumeration to confirm the block names every finding the document holds — if the two disagree, the document is the source of truth and the disagreement is worth saying out loud before you walk anything.

### 4. Order findings by severity

Sort the verified findings **that will be walked** — Tier 1 and Tier 2 — by the canonical severity sequence, so downstream remediations may be obviated by upstream fixes:

1. Correctness bugs in source
2. Code quality / hygiene in source
3. Test issues — integration tests
4. Test issues — unit tests
5. Stylistic issues
6. Documentation issues

**Rationale:** A correctness fix may rewrite the surface a quality finding targeted, and a source-code rename may invalidate a doc finding verbatim. Front-loading impact prevents wasted churn.

### 5. Track findings as a todo list

Create one task per finding so the user can see progress. The task description SHOULD include the finding's id and `Reference` and a short summary so each task is self-contained when read out of context.

### 6. Gather context

Before walking through findings, MUST read enough of the codebase to evaluate them confidently:

- MUST check whether `.understand-anything/knowledge-graph.json` exists. If it does, MUST use the `understand-chat` skill with a query synthesized from the highest-severity finding to gather architectural context. If the graph does not exist, skip this bullet and continue.
- MUST read source files named in any finding's `Reference` (the file in a `file:line` or whole-file reference; the region the issue text points to for an issue-level reference).
- MUST read existing tests for the affected modules.
- MUST resolve applicable test guides by calling `sdlc_guides_for` with the candidate or referenced source-file paths and `kind="test"`, then read every returned URI to internalize the relevant testing conventions.
- MUST read project-level instructions (`AGENTS.md`) for build tooling, documentation style, and architecture context.

### 7. Walk through findings sequentially

The walk covers **Tier 1 and Tier 2 only**. Tier 3 findings are **not walked** — see the report at the end of this step.

For each finding, in severity order:

1. **Fetch the body, then restate the finding.** The injected block elides every finding's `Issue` text and `Remediation` checklist, so you MUST call `sdlc_review_findings(<the document path>, [<this finding's id>])` before you restate it — the pre-selected `[x]` option you are about to present lives in the body, and a finding you have not fetched has no remediation to present and no evidence to evaluate. Batch the fetch across the next few findings if you prefer; do not reason about one from its heading. Then restate it with its `Reference` (which may be a `file:line` citation, a whole-file path, or an issue-level reference such as `issue acceptance criterion #3`), its id, and its `Issue` text, and mark the corresponding todo as in-progress.
2. **Evaluate correctness/relevance.** The consolidated review can be wrong or out of date. Read the code at the cited reference (or, for an issue-level reference, the relevant region). State whether the finding is valid, partially valid, or stale, and explain why.
3. **Present the document's pre-selected remediation** as the recommended option. The `[x]`-marked option in the finding's `Remediation` checklist is the consolidator's recommendation; surface it as such, list any `[ ]` alternatives and the `Other:` slot, and call out which you would pick grounded in the PR's objectives. For a document converted from a `--review <pr-url>`, the pre-selected remediation is a generic "address the reviewer's comment" — restate the underlying GitHub comment and propose a concrete fix for the user to confirm.
4. **Wait for explicit user approval** before editing. Allow the user to push back, ask clarifying questions, or pick a different option (including `Other:`). The agent MUST NOT edit any file before approval is given.
5. **Implement the approved option.** Edit only the files in scope of the approved option. For a finding whose `**Basis:**` is `defect`, the remediation MUST leave a **pin**: add a test that fails before your fix and passes after it — run it both ways — or make the finding's own artifact pass. Name the pin when you report the remediation, and record it in the step-8 commit command as a `Pin: <id> — files: <paths>; command: <command>` line (both relative to the repository top), so the next re-review can read it from `git log` before the fixups are folded: it closes a `defect` finding by running the pin (an unverifiable pin goes to the user), and reviewer agreement does not substitute.
6. **Mark the todo complete** after the user confirms the remediation looks right (or after step 8's fixup-command block has been emitted, whichever the user prefers).

**After the walk — report the deferrals.** When the document carries a Tier 3 section, list those findings once, together, after the walk: id, title and `Reference` each. The outline, or step 3's enumeration, already carries all three, so report them **without fetching** their bodies — a deferral is never acted on here, so it never has to be paid for. Say that they are **not remediated in this PR** — each is a deferral the review already recorded, with its evidence intact, against a file this PR happens to touch rather than against the work the issue specified. Do not create a todo for them, do not propose a remediation, and do not open an approval gate: a deferral walked like a finding is the scope creep the tier exists to prevent, and the pre-selected `[x]` option on an incidental finding is advice for whoever picks it up later, not a proposal for now. If the user wants one addressed anyway, that is their call to make against a document they can see — not a default of this walk.
<!-- iterate:begin -->
**(iterate)** These rules are for Tier 3 only. A deferred defect is reported as debt, as the Iterate mode section says, and a finding carrying `**Confirmed by user:**` gates and is walked like any gating finding.
<!-- iterate:end -->

### 8. Emit fixup commands after each remediation

After each approved remediation, map every touched file back to the commit on the branch that owns that surface, and emit a copy-paste-able block of `git commit --fixup=<sha>` commands. To find the owning commit:

```bash
git log --oneline main..HEAD -- <touched-file>
```

The most recent commit touching the file is usually the right target. Include the target commit's subject as a trailing comment so the user can sanity-check the mapping:

```bash
git add path/to/touched/file.py
git commit --fixup=<sha>      # <commit subject as appears in git log>
```

For a `defect` finding, add its pin to that commit's message — `git commit --fixup=<sha> -m "Pin: <id> — files: <paths>; command: <command>"` — which `git` appends below the `fixup!` subject.

**Fixup vs new commit:** Prefer `git commit --fixup=<sha>` when the remediation touches code that already belongs to an existing commit on the branch. An autosquash rebase later folds these in cleanly. Net-new commits are warranted ONLY when the remediation introduces an entirely new subsystem, feature, or concept. If the remediation *replaces* something already in a prior commit, fixup that prior commit instead.

**A finding whose `Touched commit` reads `(no commit — omission)`** reports a change that was never made, so no commit on the branch owns the surface and `git log ... -- <file>` returns nothing. Emit an ordinary `git commit` with a conventional subject for it, not a `--fixup` against a sha you had to invent — the mapping is only useful if the user can paste it. Where the review grouped the finding under an existing commit instead (the criterion's related work has an owner), fixup that one as usual.

The agent MUST NOT execute these commands. The user reviews and runs them.

### 9. Prompt the user to run `sdlc_commit`

Once all findings have been remediated (or the user chooses to stop early), do NOT auto-commit. Prompt the user with the next pipeline step:

> Ready to commit the remediations? Run the `commit` skill (`sdlc_commit`) to stage and commit the changes; an autosquash rebase against `main` will fold the fixups into their owning commits. When any remediated finding is a `defect`, run the re-review (`sdlc_review --verify <#>`) before the autosquash: its `Pin:` lines live in the fixup commits, so the fold follows the review that closes them. Then re-run `sdlc_pr` to update the PR description.

DO NOT proceed on your own.

## Edge Cases

- **Branch checkout fails (uncommitted changes):** Stop and ask the user how to handle the conflict.
- **Branch checkout fails (missing remote ref):** Stop and report the situation; the supplied branch name may be stale.
- **Reviewer's intent is ambiguous:** Ask the user to clarify before proposing solutions; do not guess.
- **Finding is already addressed by an earlier remediation in this session:** Mark the corresponding todo complete with a note (e.g., "obviated by remediation of finding #1") and move on.
- **Finding is obviated by a newer round or review:** If a later round of the selected review (`review-<#>/round-<k>.md`), or a later review (`review-<#>/`), exists that supersedes the selected document, surface the discrepancy and ask the user which review and round to work from; do not silently merge them.
- **No file owns the touched surface (entirely new code):** A net-new commit is appropriate. Emit `git commit -m "<subject>"` instead of a fixup, with a recommended subject in the conventional-commit style.
