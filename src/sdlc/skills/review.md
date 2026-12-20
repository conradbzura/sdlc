---
name: review
description: >
  Review an open pull request, or a set of local file paths, for guide
  compliance, correctness, and code quality. Use this skill whenever the user
  says "review", "review PR #N", "review this PR", "review these files", or
  similar. In PR mode it fetches the diff and metadata; in paths mode it
  expands the supplied paths and globs against the working tree and reviews the
  matched files as they stand. Either way it runs one or more reviewer
  subagents per role (each confined to its role's mapped files), consolidates
  their findings into a single standardized local document under
  `.sdlc/reviews/`, and writes it for the user to drive fixups. `--verify <#>`
  layers a re-review on either mode: the review's latest round is seeded into
  the reviewers and the result is written as the NEXT round, a new file beside
  the earlier ones, which are never modified. Each round records the code
  state it reviewed in a small metadata file. Runs no git commit and does not
  post to GitHub.
subagent:
  support: optional
  type: general-purpose
  artifacts:
    - review_document_path
    - review_metadata_path
    - review_round
    - findings_count
    - blocking_count
    - incidental_count
    - findings_closed
    - findings_rejected
    - findings_added
    - findings_carried_unexamined
    - uncovered_roles
    - pr_number
---

The key words MUST, MUST NOT, SHALL, SHALL NOT, SHOULD, SHOULD NOT, REQUIRED, RECOMMENDED, MAY, and OPTIONAL in this document are to be interpreted as described in RFC 2119.

<!-- phase: consolidate -->
# Review Skill — phase 2: consolidate

The second of the review's three phases, returned by `sdlc_review_consolidate(<Round token>)` once every reviewer has returned. **It is not self-contained.** Step 8 works from the phase-1 instructions earlier in this conversation (the reviewer brief, the arguments, **Context and scope**), from the reviewers' returns, which exist only in this conversation, and from the dispatch record below, which the server read from disk. If this conversation was compacted or summarized after you called `sdlc_review_register`, or you cannot quote, for each reviewer the dispatch record below lists, one finding title (or its no-findings reply) verbatim from its return, treat the returns as lost: do not reconstruct them from memory, start the round again: call `sdlc_review` with the same arguments, `verify` included on a re-review, which mints a new round token and dispatch record.

Run step 8, then call `sdlc_review_finalize(<Round token>)`: it returns steps 9–11 and the review-document template. Do not write the document before that call.
<!-- phase:end -->
<!-- phase: register -->
<!-- rereview:begin -->
# Review Skill — re-review dispatch

Returned by `sdlc_review_register(<Round token>, …)` on a re-review, before any reviewer is spawned. It completes the dispatch return's step 7 for a seeded round: the two-turn dispatch, the phase-2 message, and — below the rule — the seeded findings' enumeration and the server's routing of them to the reviewers you registered. **It is not self-contained:** the reviewer brief, the arguments and steps 1–6 are the dispatch return's, earlier in this conversation. Read it before spawning anyone.

<!-- rereview:end -->
<!-- phase:end -->
<!-- phase: finalize -->
# Review Skill — phase 3: finalize

The last of the review's three phases, returned by `sdlc_review_finalize(<Round token>)` after step 8. Like the consolidate return it is not self-contained: it finishes the consolidated set step 8 built in this conversation. It carries the review-document template and the round token, which the header MUST carry on its `**Round token:**` line: `sdlc_implement --review`, `sdlc_review --verify` and `sdlc_iterate_round` refuse a round whose dispatch record exists but whose header lacks its finalized token (`Refused (unsealed-round)`).
<!-- phase:end -->
<!-- phase: dispatch -->
# Review Skill

This is phase 1 of three, **dispatch**: steps 1–7. Steps 8–11 are not in this text. Three calls carry the rest, in order: `sdlc_review_register(<Round token>, …)` before any reviewer is spawned (step 7; on a re-review its return carries the re-review dispatch protocol), then, once the reviewers have returned, `sdlc_review_consolidate(<Round token>)` (step 8) and `sdlc_review_finalize(<Round token>)` (steps 9–11 and the review-document template). Add all three to your todo list now. They are tools of this server; if your client defers tools, load them through tool search by those names before step 7.

Review either a pull request's diff or a set of local file paths through one or more role lenses (N reviewers per role), consolidate the findings into a single standardized local review document under `.sdlc/reviews/`, and write it for the user to drive fixups. This skill writes a local document; it does NOT post to GitHub.

The arguments appended below select the **base mode** by carrying **exactly one** of two target directives:

- **PR mode** — a `Target PR: #<pr-number>` directive is present. Review the PR diff; the steps fetch metadata, the diff, and the branch commit map, and the document lands under `.sdlc/reviews/issue-#<N>/`.
- **PATHS mode** — a `Target paths:` directive is present. There is no PR, no diff, no linked issue, and no `Target repo` directive. Expand the listed literal paths and globs against the working tree and review each matched file's whole contents. The endpoint computes the document directory and injects it as `Review document directory: .sdlc/reviews/<slug>/`. Run no `gh` and post nothing.

<!-- rereview:begin -->
A third, orthogonal axis layers on top of either: **re-review**, marked by a `Re-review: review-<#>` directive. The round is seeded with review `<#>`'s latest round and written to the NEXT round, a new file. Run steps 1–6 as on a fresh round. The seeded findings are NOT in this return, and no reviewer's phase-1 brief may carry any of them: their enumeration, their routing and the two-turn dispatch protocol arrive in the return of `sdlc_review_register` at step 7, which you call before spawning anyone.

<!-- rereview:end -->
<!-- phase:end -->
<!-- phase: register -->
<!-- rereview:begin -->
**Re-review** — a `Re-review: review-<#>` directive is present (alongside the active PR-mode or paths-mode target). This is an ordinary review **seeded with an existing round's findings**, not a different kind of pass: the endpoint has loaded the latest round of review `<#>` for the target and named the NEXT round — a new file — as the write target, and the server has enumerated the seeded findings below the rule and routed them to the reviewers you registered. Each reviewer reviews the current files exactly as it would on a fresh round — dispatched with the seeded findings withheld entirely, so it forms its own findings before it has seen them — and is then sent the seeded set and reconciles, returning a disposition for each seeded finding: **close** it (the remediation is present), **reject** it (it does not hold up as written), or **carry** it (it still stands). The seeding is context for that reconciliation, not a worklist to walk. Each round is a new version of the same review, written beside the earlier ones rather than over them, so the files together are the record of how the review evolved and no round re-derives findings already agreed. A re-review keeps the base mode's target acquisition (PR head contents or paths-mode file contents), role lenses, and `guide-map.role` confinement; it changes every step marked **(re-review)**, here and in the consolidate and finalize returns.

<!-- rereview:end -->
<!-- phase:end -->
<!-- phase: dispatch -->
Where a step below is marked **(PR mode)** or **(paths mode)** it applies only to that base mode; unmarked steps apply to all.
A step or clause marked **(re-review)** applies only when the `Re-review` directive is present, layered on whichever base mode is active. On a fresh round, skip any inline **(re-review)** clause that survives.

Every round — fresh or re-review — is its own file in its review's own directory: `review-<#>/round-1.md` for round 1 and `review-<#>/round-<k>.md` for each round after it. **No round is ever overwritten and nothing is committed** — this skill runs no `git commit`.

## Pipeline Context

This skill is part of the development workflow pipeline: `issue` → `implement` → `test` → `commit` → `pr` → `review`.

*Why: `sdlc://review-rationale` §R1 — read it if you are unsure how this document reaches the implement loop.*

## Composition

A review runs through one or more **roles**, with N **reviewers per role**. The arguments appended below this prompt supply the role list and the per-role reviewer count:

- **Roles** — the role stems to review through (default: a single `general-purpose` role). Each role is a named lens with a blocking policy, discoverable via `sdlc_roles` and readable at `sdlc://guides/role/<stem>`.
- **Reviewers per role** — N independent reviewer subagents per role (default: 1).

The total number of reviewer subagents is **N × (number of roles)**. Each reviewer reviews the same diff but through exactly one assigned role's lens, confined to the files that role is mapped to, and returns structured findings. A reviewer NEVER writes a file or posts anything — it only returns findings.

<!-- phase:end -->
<!-- phase: register -->
<!-- rereview:begin -->
**(re-review)** The same fan-out applies, and every reviewer stays a reviewer, but each is dispatched in two turns. The first carries the ordinary fresh-round brief and no seeded text at all; the reviewer performs its normal lens-driven review of the current files and returns its own findings, settled and recorded. Only then does a second message deliver the seeded round's findings routed to it — those its role raised last round, and any whose role the record could not read — for which it returns a disposition each — close, reject, or carry — with evidence quoted from the current file. The consolidator folds those dispositions and any new findings into the updated finding set.

*Why: `sdlc://review-rationale` §R1 — read it if you are unsure why the two turns cannot be collapsed into one.*
<!-- rereview:end -->
<!-- phase:end -->
<!-- phase: dispatch -->

## Context and scope

Two different bounds, and they are not the same bound. Reading a file and being answerable for what is in it are separate permissions, so they are defined separately here and every "confined to" below means the second.

**Review context** — the **entire repository**. A reviewer MAY read any file, at any time, to understand what it is looking at: the module a changed test exercises, a caller, a config, a sibling implementation. Reading is never restricted, costs the review nothing, and is never, by itself, grounds for a finding.

*Why: `sdlc://review-rationale` §R14.1 — read it before restricting what a reviewer may read.*

**Review scope** — the code a reviewer is **responsible for**. A defect in scope is a finding it is obliged to raise. **(PR mode)** scope is the union of **(a)** code logically related to the originating issue's expected outcomes, **whether or not this PR touched it** — a change an acceptance criterion required and nobody made is in scope precisely because it is missing — and **(b)** code this PR introduced or changed, wherever it landed, since damage this PR caused is this PR's responsibility. That union is then intersected with the files the role's `guide-map.role` globs match, which is the hard outer bound and the only mechanical one: `general-purpose` maps to `**/*`, so a default single-role pass is bounded by issue relevance alone. **(paths mode)** scope is the matched files. The paths the user named ARE the intent statement, and there is no issue to derive relatedness from, so nothing widens scope there.

Something real noticed **outside** scope — a pre-existing defect in a file this PR happened to touch, anything met while reading context — is not discarded. It is an **Incidental** finding: recorded with its evidence, not gating, not remediated in this PR. Scope decides what a reviewer must go and find; Tier 3 is where what it merely noticed goes, which is what lets scope be this tight without losing information.

*Why: `sdlc://review-rationale` §R14.2 — read it if you are about to drop an observation because it fell outside scope.*
<!-- phase:end -->

## Invariants

Passages below and in the steps cite `sdlc://review-rationale` §`R<n>` for the reasoning behind a rule. That resource carries **no rules** — it never changes what this document requires, and it is read on demand, not as a precondition for any step.

- MUST NOT post anything to GitHub. This skill produces a local document only — there is no `gh api .../reviews` call, no review event, and no inline comments. In **paths mode** the skill additionally runs no `gh` at all (no repo resolution, no PR fetch, no commit map).

  *Why: `sdlc://review-rationale` §R12.1 — read it before running any `gh` command in paths mode.*
<!-- phase: dispatch, finalize -->
- When the review proceeds to completion, MUST write exactly one consolidated document **file** per invocation, at the endpoint-injected `Review document:` path, used verbatim. Two PR-mode branches may end without writing one: an unresolved linked issue, and a declined large diff. **(re-review)** The injected path is the NEXT round of the review, `review-<#>/round-<k>.md`, and it MUST NOT exist yet: a round is written once, to a new file, and the seeded document is never modified.

  *Why: `sdlc://review-rationale` §R1 — read it if you are unsure whether a branch should write a document.*
<!-- phase:end -->
<!-- phase: finalize -->
- MUST write the document autonomously as the final step (step 10). It has no approval gate on a fresh round. **(re-review)** There is exactly **one** gate: a blocking `reject`, `close`, or re-tier to incidental lacking the corroboration the invariant below requires stops for the user at step 9. Step 10 states the same one; if the two ever disagree, one of them is wrong.
  <!-- iterate:begin -->
  **(iterate)** It does not stop there: the removal is applied provisionally and recorded in **Pending confirmation** instead of treated as **carry** (step 9).
  <!-- iterate:end -->
<!-- phase:end -->
<!-- phase: dispatch, finalize -->
- MUST NOT overwrite an existing review document, and MUST NOT run `git commit`, `git add` or `git init` for a review document. If the `Review document:` path already exists, STOP and tell the user — the endpoint resolved it as unused, so something else wrote it.
<!-- phase:end -->
<!-- phase: consolidate -->
- Every finding in the document MUST sit in the scope of the role it is attributed to, as **Context and scope** above defines scope — that is, its file MUST match that role's `guide-map.role` globs. Stated over the finished document rather than over what a reviewer may say, because the consolidator is the only party that can check it, and step 8 now does. A reviewer working at the edge of its lens is not the failure; a document that credits a role with a finding outside its map is.
<!-- phase:end -->
<!-- phase: consolidate -->
- When consolidating, each finding MUST be assigned the **highest** severity any role gives it, ranking `blocking > advisory > incidental`; where roles disagree, the dissent MUST be noted on the finding. A **blocking**-versus-**incidental** split is a disagreement about relevance rather than severity: resolve it against the originating issue's acceptance criteria, and until it is resolved the finding stays blocking. **(paths mode)** there is no originating issue, so the incidental tier is unavailable.
- For each finding, the consolidator MUST pre-select the recommended remediation option with `[x]`, list any alternatives with `[ ]`, and always include an `Other: ___` slot.
<!-- phase:end -->
<!-- phase: consolidate, finalize -->
<!-- rereview:begin -->
- **(re-review)** MUST build step 9's consolidated document by reading the `Seeded document:` file itself rather than from the seeded enumeration or from recall. The enumeration `sdlc_review_register` returned carries ids, severities and roles only, and **Step 7(0) is the one statement of what it does and does not carry** — do not restate that list here or anywhere else. The seeded document stays on disk untouched, so nothing is destroyed by a mistake here; what is lost is carried findings whose bodies were paraphrased instead of copied, and the next round seeds from the paraphrase.
<!-- rereview:end -->
<!-- phase:end -->
<!-- phase: register -->
<!-- rereview:begin -->
- **(re-review)** MUST dispatch each reviewer in two turns, and the phase-1 message MUST contain no seeded-finding text, no disposition vocabulary and no content from any round of the review. MUST keep the phase-1 brief's `.sdlc/reviews/` prohibition bullet verbatim. Step 8's rediscovery-outranks-close weighting is earned by these two together and is unfounded without both.
<!-- rereview:end -->
<!-- phase:end -->
<!-- phase: consolidate, finalize -->
<!-- rereview:begin -->
- **(re-review)** MUST NOT apply a `reject` to a **blocking** finding, nor re-tier one to **incidental**, without either two reviewers agreeing or explicit user confirmation; with neither, treat it as **carry** and note the dissent. MUST NOT close a **blocking** finding without quoting the remediating text from the current file and — unless at least **two reviewers that were dispatched that finding** returned `close` independently — without explicit user confirmation; uncorroborated, treat it as **carry** and note the dissent. All three remove a finding from the single predicate termination depends on, at a default composition of one reviewer per role. A blocking **`defect`** finding closes **by machine** instead: a pin that fails at the tree where it was raised and passes at HEAD (step 8). Reviewer agreement is neither needed nor sufficient for it, and without a verified pin its close needs explicit user confirmation — except one carrying `**Confirmed by user:**`, which its own artifact cannot pin, and which closes only by the non-`defect` route above.
<!-- rereview:end -->
<!-- phase:end -->
<!-- phase: consolidate -->
<!-- rereview:begin -->
- **(re-review)** A seeded finding nobody dispositioned MUST carry unchanged, keeping its id, text and severity, and MUST be counted in `<u>`. Ids MUST NOT be renumbered between passes, and a new finding's id is `max(retired ∪ open) + 1` computed over every id carrying that prefix, across BOTH the surviving findings and the `Retired ids` line, regardless of the tier each now sits in. A re-tiered finding keeps its id and moves between the sections, so a `B4` sitting in Tier 2 still counts against the next `B`.
<!-- rereview:end -->
<!-- phase:end -->
<!-- phase: register, consolidate -->
<!-- rereview:begin -->
- **(re-review)** MUST fetch a finding's body with `sdlc_review_findings` before applying any disposition, re-tier or correction to it. The seeded enumeration carries ids, severities and roles, not the bodies, and reasoning about a finding from its id is reasoning about a label. Step 9 verifies it.
<!-- rereview:end -->
<!-- phase:end -->
<!-- phase: dispatch, consolidate -->
- MUST NOT fabricate guide requirements that do not exist in the project's actual guides.
<!-- phase:end -->
<!-- phase: dispatch -->
- MUST use the `understand-chat` skill to query the knowledge graph for context gathering when `.understand-anything/knowledge-graph.json` exists **and is current** for the reviewed tree. A graph whose analysis commit does not descend from the reviewed base, or whose nodes do not cover the files under review, is treated as ABSENT — step 6 has the check. Its summary would otherwise enter every reviewer's brief as architectural ground truth.
<!-- phase:end -->

<!-- phase: dispatch -->
## Arguments

The MCP endpoint appends the following below this skill prompt. **Exactly one** of `Target PR:` / `Target paths:` is present — it selects the mode:

- `Target PR: #<pr-number>` — *(PR mode)* the PR to review.
- `Target paths:` followed by the literal file paths and/or globs to review, one per line — *(paths mode)* the artifacts to review in place against the working tree. No PR, no diff, no linked issue.
- `Roles: <role-a>, <role-b>, …` — the role stems to review through (defaults to `general-purpose`). Same meaning in both modes.
- `Reviewers per role: <N>` — how many independent reviewers to run per role (defaults to 1). Same meaning in both modes.
- `Resolved issue: #<N>` — *(PR mode only)* the linked issue resolved by the endpoint via the `closingIssuesReferences` relationship (or an `unresolved` notice when the PR has no linked issue). Defines the `.sdlc/reviews/issue-#<N>/` path. Present on fresh rounds and re-reviews alike. Absent in paths mode.
- `Review document directory: .sdlc/reviews/<dir>/` — the target directory under which each review's `review-<#>/` directory sits: `issue-#<N>/` in PR mode, or a slug derived deterministically from the raw `paths` strings in paths mode.

  *Why: `sdlc://review-rationale` §R3 — read it if the directive is absent and you are unsure which branch you are on.*
- `Review document: <dir>/review-<#>/round-<k>.md` — the exact, pre-resolved write target for this round, used verbatim: a file that does not exist yet. Round 1 of a review is `round-1.md`. Do NOT glob the directory to recompute it.
- `Review round: <k>` — which round of the review this run writes: `1` on a fresh review, and on a re-review one more than the round it was seeded from. It is the `<k>` of the template's pass line, the `<k>` in this round's `## Pass <k>` heading, and the `pass` field of the metadata file — one number, supplied here, never derived by reading a pass line and incrementing it.
- `Review metadata: <dir>/review-<#>/round-<k>.meta.json` — where step 2 records the code state this round reviewed, named after the document it sits beside.
- `Round token: <token>` — minted by the endpoint with this round's dispatch record, written to `<dir>/review-<#>/dispatch/<token>/round.json`. Step 2 records it in the metadata, step 7 registers the reviewers against it, and the two later phases are called with it. Absent only when no `Review document:` was injected.

  *Why: `sdlc://review-rationale` §R3 — read it if you are tempted to recompute the iteration yourself.*
<!-- rereview:begin -->
- `Re-review: review-<#>` — *(re-review only)* marks the run as a further round of review `<#>`, present only when the user passed `--verify <#>`. Its presence is what switches the **(re-review)** behavior on.
- `Seeded document: <path>` — *(re-review only)* the latest existing round of the review, which this round was seeded from. READ it; never write it.
- `Seeded-role coverage warning: …` — *(re-review only)* names the seeded findings' roles this pass does not cover (a narrowing `--roles`, or an unreadable Composition line). Every seeded finding of those roles carries unexamined and MUST be counted in `<u>` at step 8 and reported at step 11.
<!-- rereview:end -->
<!-- phase:end -->
<!-- phase: register -->
### What this return appends

<!-- iterate:begin -->
- `Reviewer model: <m>` — *(iterate only)* the model this run's reviewers run on: pass `<m>` as the Agent call's `model` on every reviewer spawn, a fresh round's and a re-review's phase 1 alike, or no `model` for `inherit`, which runs them on this session's model. Phase 3 repeats it for the Composition line.
<!-- iterate:end -->
<!-- rereview:begin -->
- `Seeded findings (<N>) —` followed by one `id | severity | recorded roles` line per seeded finding, then `Routing —` with, per role, its registered reviewers and the seeded ids each is dispatched — *(re-review only)* appended by `sdlc_review_register` below this text, from the seeded document as the server parsed it when it minted the round. It is the authoritative enumeration: a finding absent from it is absent from this pass, so do NOT re-derive the set from the file. An `Unrouted` line names any id whose recorded roles have no registered reviewer; those carry unexamined. **Step 7(0) states what the enumeration does and does not carry.**
- `Seeded-role coverage warning: …` — *(re-review only)* arrives with the dispatch return's directives (see its Arguments); count its roles' findings in `<u>` at step 8.
<!-- rereview:end -->
<!-- phase:end -->
<!-- phase: dispatch -->
<!-- iterate:begin -->
- `Iterate mode: on` and `Iterate push policy: <never|each-round>` — *(iterate only)* a round of the `sdlc_iterate` loop, which reviews committed state (step 2) and reads the document itself (step 11). On a re-review register adds `Auto-accepted:` (phase 2); consolidate adds it, `Confirmation answers:` and `Reverted remediations:` (step 8).
<!-- iterate:end -->
- The review-document template, which defines the exact structure of the document to write, is NOT appended here: it arrives with the finalize return (`sdlc_review_finalize`), where the document is written, and is also available as the `sdlc://review-template` resource.

**(PR mode)** The tool output also carries a `Target repo: <id>` directive identifying the repository for `gh` commands that reference issues or PRs (the upstream `<owner>/<name>` when the current repo is a fork, otherwise the current repo). Consume it in step 1 rather than re-deriving the target repo. **In paths mode there is no `Target repo` directive** — paths mode runs no `gh`, so skip step 1 entirely.

## Subagent Execution (Optional)

This skill MAY run in an isolated orchestrator subagent, distinct from the reviewer subagents it spawns, when invoked with a `--subagent` flag:

**Claude Code:**
- MUST spawn a general-purpose subagent using the Agent tool with this brief:
  > You are executing the **`review`** skill from the SDLC pipeline (`issue` → `implement` → `test` → `commit` → `pr` → `review`).
  > 1. Read the project instructions in `AGENTS.md`
  > 2. Call `sdlc_review(<the arguments this tool was called with, verbatim>)` and execute the phase it returns, then the returns of the three calls it names, `sdlc_review_register`, `sdlc_review_consolidate` and `sdlc_review_finalize`
  > 3. Follow every step faithfully, especially each phase's Invariants
  > 4. Return a structured summary: accomplishments, the next pipeline step prompt from the skill, and every declared artifact — `review_document_path`, `review_metadata_path`, `review_round`, `findings_count`, `blocking_count`, `incidental_count` and `pr_number` on every run, plus `findings_closed`, `findings_rejected`, `findings_added`, `findings_carried_unexamined` and `uncovered_roles` on a re-review, where step 11 reports them and names any role nobody covered.

- Replace the placeholder before spawning, then neither execute this return nor call `sdlc_review` yourself: the subagent's call mints the round, releasing this return's token.
- When the subagent returns, reproduce its full output to the user exactly as written — do not summarize, condense, paraphrase, or omit sections.

**Other LLM assistants:** execute the skill inline.

## Workflow

### Checklist

1. Resolve target repository *(PR mode only)*
2. Acquire the review targets (PR diff + commit map, or the matched paths) **and record the reviewed state**
3. Resolve the review-document path
4. Read project guides and styles
5. Resolve each role's lens and mapped files
6. Gather knowledge graph context
7. Register the dispatch (`sdlc_review_register`), then dispatch reviewer subagents (N per role)
<!-- rereview:begin -->
   — **(re-review)** in two turns, as `sdlc_review_register` returns
<!-- rereview:end -->
8. Consolidate the findings — call `sdlc_review_consolidate(<Round token>)` first; its return is this step
9. Finalize the consolidated document — call `sdlc_review_finalize(<Round token>)` first; it returns steps 9–11 and the template
10. Write the review document
11. Prompt the user with next steps

<!-- pr:begin -->
### 1. Resolve target repository *(PR mode)*

**In paths mode, skip this step** — there is no `Target repo` directive and no `gh` is run; go straight to step 2.

The MCP tool resolves the target repository once and appends a `Target repo: <id>` directive to this skill prompt. Consume it — do NOT run `gh repo view` to re-derive it:

- `Target repo: <owner>/<name>` — the current repo is a fork; `<owner>/<name>` is the upstream. All subsequent `gh` commands that reference issues or pull requests MUST include `--repo <owner>/<name>`.
- `Target repo: current repo — omit --repo …` — the current repo is the target; no `--repo` flag is needed.

If the directive is absent — which only happens when the tool could not reach `gh` — surface that `gh` is unavailable and STOP (or ask the user how to proceed). Every `gh` command in the steps below would fail for the same reason, so there is no actionable fallback; do not guess the target repo.

**User override:** If the user explicitly asks to target the fork — by saying "fork", "on the fork", "fork #N", or similar — the target repo MUST be set to the current (fork) repo instead of the injected upstream. The user's explicit intent always takes precedence over the injected directive.

All `gh` commands in subsequent steps that reference issues or PRs MUST include `--repo <target>` when the target repo differs from the current repo.
<!-- pr:end -->

### 2. Acquire the review targets

The two base modes acquire different inputs for the reviewers. Follow the subsection for the base mode the appended arguments selected.

<!-- rereview:begin -->
**(re-review)** Acquire the **current** state exactly as the base mode does: reviewers judge the seeded findings and any new defect against it, since the seeded findings describe the *prior* state.
<!-- rereview:end -->

<!-- pr:begin -->
#### PR mode — fetch the PR metadata, diff, and commit map

```bash
gh pr view <number> --repo <target> --json title,body,headRefName,baseRefName,changedFiles,headRefOid
gh pr diff <number> --repo <target>
```

If the PR does not exist, inform the user and stop. Parse the PR title, body, branch names, the list of changed files, and `headRefOid` (the target HEAD sha recorded in the document header). The `--repo <target>` flag ensures commands operate against the upstream repo when working from a fork (as resolved in step 1). If the target repo is the current repo, the flag MAY be omitted.

**Capture the diff text** returned by `gh pr diff` — this exact text is interpolated into each reviewer's brief in step 7 (the reviewers are spawned into fresh contexts and do NOT inherit this read).

<!-- iterate:begin -->
**(iterate)** Take the diff from local committed state instead, under either push policy: `git fetch <remote> <baseRefName>` and then `git diff "$(git merge-base HEAD <remote>/<baseRefName>)" HEAD`, where `<remote>` is the target repo's remote. Under `never` the round's remediations exist only locally, so this is the only source that contains them; under `each-round` it equals `gh pr diff` once the round's push is made. Capture this text as the diff in place of `gh pr diff`'s, and record the local HEAD as the reviewed sha.
<!-- iterate:end -->

**Fetch the originating issue too, and capture its body the same way.** `<N>` is the `Resolved issue: #<N>` directive appended below this prompt; do not re-derive it.

```bash
gh issue view <N> --repo <target> --json title,body
```

A reviewer cannot tell an on-issue defect from an incidental one without the acceptance criteria to test against, and confinement to a role's mapped files is *file* scope, not relevance — it says where a reviewer may look, not what the work was. So this body is interpolated into each reviewer's brief in step 7 alongside the diff. If the appended directive reports the issue as **unresolved**, skip this fetch: step 3 stops the run on that branch, so there is nothing to brief.

**Verify the local working tree is at the PR head.** The diff above comes from the remote, but reviewers read the changed files from the local filesystem, so the recorded `headRefOid` and the lines they read must correspond:

```bash
git rev-parse HEAD
```

If `HEAD` does not equal `headRefOid`, the local tree is not on the PR head (a stale branch, or a different worktree) and the `file:line` references would be off. Note what this check does *not* catch: `git rev-parse HEAD` returns the same sha however dirty the tree is, so a matching sha is not by itself evidence that the working tree is the PR head's content. The block below tests cleanliness separately and folds it into `head_matches_target`. Fetch and check out the PR head (`gh pr checkout <number> --repo <target>`, or `git fetch` + checkout of `headRefOid`), or — if you cannot or the user declines — warn the user that the recorded `<sha>` assumes the working tree is at the PR head and that references may drift.

<!-- iterate:begin -->
**(iterate)** Skip the checkout and the warning: the reviewed tree is the local HEAD the diff above ends at, so there is nothing to check out, and a mismatch with `headRefOid` is expected under `never` and recorded in the metadata below. In step 7, interpolate the checkout line as "the checkout is the local HEAD `<sha>` the diff above was taken from, so your `file:line` references line up with it".
<!-- iterate:end -->

**Build the branch commit map.** The header commit map, each finding's `Touched commit`, and the fixup mapping all need each commit's sha, conventional-commit subject, and touched files. No earlier step supplies these, so enumerate them now from the PR's commit range:

```bash
git log <baseRefName>..<headRefName> --name-only --pretty=format:'%h %s'
```

(or `gh pr view <number> --repo <target> --json commits` combined with the `--name-only` log). This yields the per-commit `(<sha>, <conventional-commit subject>, <touched files>)` tuples. Hold this **branch commit map** for use in step 8: it fills the header commit map, attributes each finding's `file:line` to the commit that owns that file, and builds the fixup mapping. Do NOT improvise shas — derive them from this command.

<!-- pr:end -->
<!-- paths:begin -->
#### PATHS mode — expand the paths and capture file contents

There is no PR, no remote diff, and no commit map in this mode. Instead, expand the literal paths and globs from the `Target paths:` directive against the working tree and collect the files that match:

```bash
# For each entry under `Target paths:` — a literal file is itself; a glob expands.
# e.g. with shell globbing (nullglob), or `git ls-files -- <pattern>` to respect tracking:
git ls-files -- <each Target paths entry>
```

Resolve every entry: a literal path contributes that file (warn if it does not exist); a glob contributes every working-tree file it matches. Deduplicate the union into the **matched file set**. If the union is empty, see the "no files matched" edge case below.

**Capture each matched file's WHOLE contents** (not a diff) — this exact text is interpolated into each reviewer's brief in step 7 (reviewers are spawned into fresh contexts and do NOT inherit your reads). Skip binary files (note them to the user). There is no `headRefOid`, no PR-head verification, and no commit map: the reviewers review the artifacts exactly as they stand in the working tree, and step 8 omits all commit-attribution.

<!-- paths:end -->

#### Record the reviewed state (all modes)

Run this **here**, at acquisition, so the recorded state matches what the reviewers read — not later, when the tree may have moved. That correspondence is *proved* only on the branch where the PR-head verification above succeeded; when you continued past a `HEAD != headRefOid` mismatch, the record states the mismatch rather than claiming a correspondence it cannot support.

*Why: `sdlc://review-rationale` §R4 — read it if you are tempted to move this later in the run.*

**First, confirm a `Review metadata:` path was injected.** If the directive is absent, do NOT invent a path: skip this block and continue to step 3, which settles the branch.

The record is one small JSON file beside the document it describes: the merge-base with the upstream default branch, a content-addressed tree SHA for the working tree as reviewed, and the head it was taken at. It carries no patch. Findings cite `file:line` in a branch whose commits are routinely rewritten before merge; the tree SHA is what still identifies the reviewed content afterwards.

*Why: `sdlc://review-rationale` §R4.1 — read it if you are about to anchor on the PR's base branch instead, or want the patch back.*

Run the block as ONE shell invocation — its variables do not survive between tool calls, and the heredoc at the end reads all of them. `git remote set-head -a` is a **network call that writes `refs/remotes/<remote>/HEAD` in the user's repository**, so it is a fallback, not the opening move.

```bash
meta="<Review metadata>"
mkdir -p "$(dirname "$meta")"
q() { [ -n "$1" ] && printf '"%s"' "$1" || printf null; }
vcs=git; ref=; base=; tree=; remote=; head=; excl=; dirty=false

if ! git rev-parse --git-dir >/dev/null 2>&1; then
    vcs=none                                 # not a repository — null base and tree
else
    # The review documents live in the tree under review, and this round is
    # about to add one. Leave them out of the hash, or the tree SHA changes
    # every round whatever the code does. DERIVED, never substituted: the
    # pathspec is anchored to the repository top, so it needs the working
    # directory's prefix whenever that is not the top.
    excl="$(git rev-parse --show-prefix).sdlc/reviews"
    [ -n "$(git status --porcelain -- ":(exclude,top)$excl")" ] && dirty=true
    head=$(git rev-parse --verify -q HEAD) || head=

    # `origin` is the FORK when working from a fork, so prefer a distinct
    # `upstream` remote. The DEFAULT branch is the ref that never moves; the
    # PR's base branch may be deleted once a stacked PR merges.
    remote=$(git remote | grep -qx upstream && echo upstream || echo origin)
    ref=$(git symbolic-ref -q "refs/remotes/$remote/HEAD") || ref=
    if [ -z "$ref" ]; then
        git remote set-head "$remote" -a >/dev/null 2>&1 || true    # NETWORK; writes a ref
        ref=$(git symbolic-ref -q "refs/remotes/$remote/HEAD") || ref=
    fi
    [ -n "$ref" ] && base=$(git merge-base HEAD "$ref" 2>/dev/null)
    if [ -z "$base" ]; then
        vcs=unanchored                       # null base; the tree is still recorded
        echo "review: no default-branch ref on '$remote' — recording the tree without an anchor." >&2
        echo "review: run 'git remote set-head $remote -a' when online to fix this." >&2
    fi

    # A throwaway index built from EMPTY, so uncommitted and untracked work is
    # hashed without touching the real index. A non-zero exit from `git add`
    # is expected when `.gitignore` already covers the excluded path.
    idx=$(mktemp -u)
    GIT_INDEX_FILE="$idx" git read-tree --empty
    GIT_INDEX_FILE="$idx" git add -A -- ":(exclude,top)$excl" 2>/dev/null || true
    tree=$(GIT_INDEX_FILE="$idx" git write-tree)
    rm -f "$idx"
    if [ "$tree" = "$(git hash-object -t tree /dev/null)" ]; then
        echo "review: the recorded tree is empty — nothing was staged (check the working directory)." >&2
        tree=
    fi
fi

cat > "$meta" <<EOF
{
  "mode": "<pr|paths>",
  "pr": <PR number — PR mode only; omit this WHOLE LINE in paths mode, trailing comma included>,
  "pass": <Review round>,
  "vcs": "$vcs",
  "excluded": $(q "$excl"),
  "upstream": "$(git remote get-url "$remote" 2>/dev/null)",
  "anchor_ref": $(q "$ref"),
  "base": $(q "$base"),
  "tree": $(q "$tree"),
  "head": $(q "$head"),
  "worktree_dirty": $dirty,
  "round_token": "<Round token>",
  "head_matches_target": <true|false — PR mode only; omit this WHOLE LINE in paths mode. See below>,
  "target_head": <the headRefOid sha, quoted — omit this WHOLE LINE, trailing comma included, whenever head_matches_target is true or absent>,
  "captured_at": "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
}
EOF
```

Only the `<…>` placeholders are yours to substitute; every `$` field is filled by the shell. `pass` is the `Review round:` directive, verbatim, and `round_token` the `Round token:` directive. The block overwrites whatever metadata the path already holds, and a resumed round MUST run it again: a round killed mid-review leaves its metadata behind, and that file is not evidence this round was dispatched. On the `none` path `base` and `tree` are empty, which `q()` serialises as JSON `null`; on the `unanchored` path only `base` is. Neither is a failure to retry, and neither stops the review: tell the user the state could not be anchored and carry on to step 3, since the reviewers' findings are the round's deliverable.

*Why: `sdlc://review-rationale` §R4.2 — read it if the tree SHA changes between rounds on unchanged code, or if you are about to drop the `top` anchor or seed the index from `HEAD`.*

`worktree_dirty` is `true` when `git status --porcelain`, **over the same pathspec `excluded` records**, was non-empty — review documents written by earlier rounds do not make the reviewed tree dirty. `head_matches_target` records whether the reviewed state corresponds to the PR head. **(PR mode)** Set it `true` only when `HEAD == headRefOid` **and** `worktree_dirty` is `false`. The sha check alone is not enough: `git rev-parse HEAD` returns the same sha however dirty the tree is, while `tree` is hashed over the **working tree** and deliberately includes uncommitted and untracked work. When either condition fails, write `false` and record `"target_head": "<headRefOid>"` beside it: `tree` still states what was reviewed, but it is NOT a claim about the PR head. **(paths mode)** There is no PR head, so omit `head_matches_target` and `target_head` entirely.

<!-- iterate:begin -->
**(iterate)** The loop reviews committed state, so `head` is the commit reviewed. If `worktree_dirty` is `true`, delete the metadata file and STOP before dispatching any reviewer: the loop commits or escalates, and a round over uncommitted work could not be attributed to a commit. Under `Iterate push policy: never` the PR head trails the local HEAD by design, so `head_matches_target` is `false` as expected: add `"head_mismatch_expected": true` on the line after `target_head`.
<!-- iterate:end -->

`git add -A` honours `.gitignore`, so ignored files stay out of the hash. To check later whether what merged is what was reviewed, hash the merged tree the same way — empty index, `git add -A` with the pathspec `excluded` records — and compare.

### 3. Resolve the review-document path

<!-- rereview:begin -->
**(re-review)** `Review document:` names the NEXT round, `review-<#>/round-<k>.md`, which does not exist yet; `Seeded document:` names the round it was seeded from, read and never written.
<!-- rereview:end -->

**The write target is injected — use it verbatim.** For the review/produce flow the endpoint appends a `Review document:` line that IS the exact path to write this round to. Do NOT create the document file yet — that happens in step 10.

*Why: `sdlc://review-rationale` §R5 — read it if you are about to compute the iteration yourself.*

**(paths mode)** There is no linked-issue resolution in this mode (skip the `<N>` discussion below); the injected `Review document:` line is all you need.

**(PR mode)** The remainder of this step resolves which `issue-#<N>/` directory the injected path names; paths mode is fully covered above.

**`<N>` — the linked issue — is resolved for you.** It appends the result below this prompt as `Resolved issue: #<N>`, together with the `Review document directory`. Use the provided `<N>` directly; do NOT re-derive it. If you can tell the PR closes more than one issue, surface a note to the user confirming the chosen `issue-#<N>/` directory before writing. If the appended directive reports the issue as **unresolved** (the PR has no linked issue), ask the user which issue the PR addresses, then **STOP this run**. Tell them to link the issue to the PR — `gh pr edit <number> --body "Closes #<N>"`, or via the GitHub UI — and re-run `sdlc_review`, which then emits every directive this run lacked. Do NOT guess the path and do NOT continue to step 4.

*Why: `sdlc://review-rationale` §R5 — read it if you are about to re-derive the issue, or to continue after an unresolved one.*

**The review number and the round are resolved for you.** The endpoint has already scanned the review directory and injected the next unused file as the `Review document:` line, with its round as `Review round:`; use both verbatim. Do NOT `ls` the directory to recompute either — the endpoint's resolution is deterministic and never names a file that exists. Do NOT create the document file yet — that happens in step 10.

### 4. Read project guides and styles

MUST read the following files to establish the review baseline:

- `AGENTS.md` — project-level instructions, architecture context, docstring conventions.
- Resolve applicable test guides by calling `sdlc_guides_for` with the changed test-file paths and `kind="test"`. Read every returned URI.
- Resolve applicable style guides by calling `sdlc_guides_for` with the changed file paths and `kind="style"`. Read every returned URI.

Only the guides relevant to the changed files are returned by the resolver — no manual filtering required. If `sdlc_guides_for` returns an empty list for a kind, no guide of that kind applies to the diff.

### 5. Resolve each role's lens and mapped files

**Validate the role list first.** Call `sdlc_roles` to list the discovered roles. Every supplied role stem MUST appear among them. If a stem is not a discovered role — or if reading its document at `sdlc://guides/role/<stem>` returns a string beginning with `Error: guide ... not found` — the role does not exist (likely a typo). In that case you MUST stop and ask the user to correct the role name; do NOT brief a reviewer with the error text as its lens. (`sdlc://config/default` is the unmerged package default; do not treat it as the live merged map.)

For every validated role in the role list:

- Read the role document at `sdlc://guides/role/<stem>` to obtain its **lens / identity** and **blocking policy**.
- **Seed the role's scope** by calling `sdlc_role_scope(<the PR's changed files>, "<stem>")`. This returns the changed files the role's globs match — it performs the `guide-map.role` reverse lookup over the server's already-merged config (default deep-merged with `.sdlc/config.json`) and applies the `pathlib.PurePath.full_match` matching for you, so you do NOT re-derive the merge or the glob match by hand. The default `general-purpose` role maps to `**/*`, so every changed file is seeded. **This is the seed, not the boundary.** It can only ever return files the PR changed, and scope is defined by the issue rather than by the diff (**Context and scope** above), so a reviewer extends it to related files this PR did not touch. The role's globs — which this call applies but does not report — remain the outer bound; step 8 checks each finding against them.

  *Why: `sdlc://review-rationale` §R14.3 — read it if you are about to let a reviewer extend past its role's globs.*

Distinguish the two empty-scope cases: an empty result for a **discovered** role means it maps to none of this PR's changed files (it has nothing to review here — note it in the header and skip dispatching reviewers for it). A role with **no `guide-map.role` entry at all** also returns empty; warn the user it will contribute nothing before skipping it. (An unknown / misspelled stem was already rejected by the validation above.)

### 6. Gather knowledge graph context

MUST check whether a knowledge graph exists:

```bash
test -f .understand-anything/knowledge-graph.json && echo "exists" || echo "missing"
```

**Check the graph is current before using it, and treat a stale one as absent.** Read the graph's recorded analysis commit and its node paths: when that commit does not descend from the reviewed base, or when the files under review do not appear among its nodes, SKIP this step, tell the user the graph is stale and why, and omit the architectural-context bullet from the brief rather than passing through a summary you could not validate.

*Why: `sdlc://review-rationale` §R6 — read it if you are unsure whether a graph is stale enough to skip.*

Otherwise, if the graph exists, MUST use the `understand-chat` skill with a query listing the file paths under review (the PR's changed files in PR mode, or the matched file set from step 2 in paths mode) to gather architectural context — component summaries, relationships, and layer assignments — that reveals how changed components fit into the broader architecture and informs review quality. If the graph does not exist, skip this step and continue. When a graph exists, pass the resulting summary to the reviewer subagents via the optional architectural-context slot in the step-7 brief (the reviewers do NOT inherit this `understand-chat` output otherwise); omit that slot when no graph exists.

### 7. Dispatch reviewer subagents (N per role)

For each role, spawn **N independent reviewer subagents** (N = reviewers per role). A reviewer reviews the artifacts (the PR diff in PR mode, or the matched files in paths mode) through exactly one role's lens and returns structured findings — it MUST NOT write any file or post anything.

*Why: `sdlc://review-rationale` §R14.4 — read it before deriving how much scope to hand a reviewer, or before withholding an extension you are unsure of.*

**Register the dispatch, and read its return, before spawning any reviewer.** Call `sdlc_review_register(<Round token>, reviewers=[{"role": "<stem>", "reviewer": "<stem>-<n>"}, …])` naming every reviewer you are about to spawn. **(re-review)** The server routes the seeded ids to them itself, and its return carries the re-review dispatch protocol, the seeded enumeration and the routing. The server writes them into the round's dispatch record, which survives context compaction and a server restart, so step 8's count of the reviewers dispatched a finding rests on that record rather than on recall; `sdlc_review_consolidate` refuses a round with no registered reviewer. Registering again before step 8 adds reviewers, or replaces the one with the same `reviewer` name.

**Claude Code:** Spawn each reviewer with the Agent tool, named and described by its registered `<stem>-<n>`, concurrently where the tool allows. A reviewer is spawned into a fresh, isolated context: it inherits none of your reads, so every input it needs MUST be interpolated into its brief (fill every `<…>` placeholder before spawning). Each reviewer's brief MUST include:

> You are a **reviewer** for the SDLC `review` skill, assigned the **`<role-stem>`** role.
> - Your lens and blocking policy: `<the role document body>`.
> - **Context — read anything.** The whole repository is available to you: the module a changed test exercises, a caller, a sibling implementation, a config. Reading is never restricted and is never by itself grounds for a finding.
> - **Scope — what you are answerable for.** Your **starting point** is this set, the files your role's `guide-map.role` globs match in this PR's diff: `<the role's in-scope changed files>`. It is a starting point and not a boundary, because it can only contain files the PR changed. **(PR mode)** extend it to any file **your role covers** that is logically related to one of the acceptance criteria above — whether or not this PR touched it — and **name the criterion** that puts it in scope when you raise against it. Your role's subject matter is what its document above describes and this list exemplifies; if you are unsure whether a file is yours, raise the finding and say you are unsure, because the orchestrator owns attribution and would rather re-attribute a finding than lose it. Do NOT extend to a file you cannot tie to a criterion: that is scope creep, and an observation you merely noticed while reading belongs in the Incidental tier instead. **(paths mode)** your scope is exactly the files supplied below — the paths the user named are the intent statement, and there is nothing to widen it with.
> - **(PR mode)** The issue this PR closes, whose acceptance criteria are what "on-issue" means: `<the originating issue's title and body, captured in step 2>`.
> - Classify each finding as **Blocking**, **Advisory** or **Incidental**. Two questions, in this order. **First, does it pertain to the issue above?** A finding traces to an acceptance criterion, or to code this PR introduced, or it does not; one that does not is **Incidental** — a real observation about a file this PR happens to touch, not about the work the issue specified. Say which criterion, or say that none covers it; relevance is a claim you evidence like any other, not an aside. **Then, for an on-issue finding, apply your role's blocking policy**: a correctness defect, or an implementation that does something other than what the issue asked for, is **Blocking**; work that adds to technical debt if it is not addressed now is **Advisory**. An incidental finding is a deferral and not a dismissal — it is recorded with its evidence intact — so hold it to the same standard of proof as the other two, and do NOT use the tier to park a finding you have not evidenced. **(paths mode)** There is no originating issue and therefore no relevance to test, so the Incidental tier is unavailable: classify as **Blocking** or **Advisory** only, and omit the issue slot above.
> - **Record each finding's basis** — what it rests on, settled by asking where the smallest repair lands: would fixing it change code, or an acceptance criterion? Exactly one of: **`defect`** — name a runnable artifact that shows it, a test path or a command, which fails on the current files — run from the repository top against committed files, resolving the project and its test runner from there (`uv run --group <group> python -m pytest …`), and exiting 1 when the defect is present; run it if you can and quote its failing output, or say you could not; **`criterion`** *(PR mode)* — quote the acceptance criterion **verbatim** and state the observable violation; **`rule`** — quote the MUST / SHALL / SHOULD rule **verbatim** from the guide text below and name the guide's URI, or its repository path for a project file that has no URI; **`judgement`** — everything else: text vaguer but not wrong, phrasing preferences, structural taste. Claim no stronger basis than your evidence carries: every quote is checked against its source.
> - The artifacts under review — interpolate the slot for the active mode (include exactly one):
>   - **(PR mode)** The PR diff under review (full text): `<pr-diff>` — the `gh pr diff` output captured in step 2. Review THIS diff; do not infer the diff from whatever branch or working tree you happen to be on.
>   - **(paths mode)** The files under review, each as its whole current contents (no diff): for each matched file from step 2, `<file-path>` followed by `<the file's full contents>`. Review these artifacts as they stand in the working tree — there is no PR, no diff, and no base to compare against.
> - The project guides to review against (full text): `<for each guide from step 4, its label then its body: AGENTS.md by its repository path (`AGENTS.md`), then each resolved test and style guide by its URI>`. Cite guide rules only from this text — do NOT fabricate requirements that are not in it.
> - Architectural context for the files under review (when a knowledge graph exists): `<the understand-chat summary from step 6>`. *(Omit this bullet entirely when no knowledge graph exists.)*
> - Do NOT read anything under `.sdlc/reviews/`. Those are review artifacts, not the code under review; a prior round's findings live there and reading them would replace your own judgement with the last reviewer's.
> - **(PR mode)** Read each in-scope changed file from the local checkout. Interpolate exactly one of these, chosen by whether step 2's PR-head verification actually succeeded: **(verified)** "the checkout is at the PR head `<sha>`, so your `file:line` references line up with the diff above"; **(not verified)** "the checkout is at `<HEAD sha>`, which does **not** match the PR head `<headRefOid>` — line numbers may not correspond to the diff above, so prefer file-level references and say so whenever you cite a line." Never assert the first when step 2 continued past a mismatch: the reviewer has no way to check it, and a wrong reference seeded into the document is carried into every later round and costs one of them a disposition to undo. If a changed file is a test, also read the module it tests (and vice versa). **(paths mode)** Your in-scope files' whole contents are supplied above; you MAY read any other file for context, and if an in-scope file is a test, also read the module it tests (and vice versa). Drop the PR-head / `<sha>` wording in paths mode — there is no PR head.
> - **(PR mode) Sweep the acceptance criteria before you finish.** For each criterion in the issue above, identify the code that should satisfy it and verify that it does. **A change that should have been made and was not is a first-class finding** — the strongest one a review can make, and the only one a diff cannot show you, because an omission leaves no trace in it. Reference it at the file level, or as `issue acceptance criterion #<n>` where no single file applies, and say what you looked at to conclude the code is absent rather than elsewhere. *(In paths mode there are no criteria to sweep; skip this bullet.)*
> - Investigate through your assigned lens: apply the focus areas your role's lens / blocking policy defines above. **Only** when your role is `general-purpose` (or its document does not enumerate its own focus) fall back to the generic checklist: guide compliance (cite the specific MUST / SHALL / SHOULD rule), naming and convention drift, coverage regressions (new public APIs without tests, removed tests without justification), correctness bugs (logic errors, race conditions, missing error handling at boundaries, incorrect API use), and code quality (unnecessary complexity, dead code, duplicated logic). Do not pull yourself off your lens to chase items the generic list names but your role does not.
> - Return **structured findings only** — for each: a short title, severity, a basis, a reference, **(PR mode)** the acceptance criterion it traces to, or `none`, the issue with concrete evidence, a recommended remediation (and any alternatives), and optional tests-to-add. The reference is `file:line` when a single line applies; otherwise use a file-level reference (`<file>`) or a cross-cutting one (`(cross-cutting — no single line)`; in PR mode an issue-level `issue acceptance criterion #<n>` is also available). Omissions and file-spanning architectural concerns are first-class findings even without a line — raise them. **(PR mode only)** Do NOT attribute a commit sha — the orchestrator owns commit attribution in step 8. *(In paths mode there are no commits to attribute, so there is nothing to omit here.)* Do NOT write a file, do NOT post to GitHub, do NOT consolidate — return your raw findings to the orchestrator.
<!-- iterate:begin -->
> - **(iterate)** One follow-up may ask for a corrected `defect` artifact; answer it.
<!-- iterate:end -->

*Why: `sdlc://review-rationale` §R13.1 — read it before dropping an off-issue finding a reviewer returned, rather than tiering it.*


<!-- phase:end -->
<!-- phase: register -->
<!-- rereview:begin -->
### 7. Dispatch reviewer subagents — the re-review protocol

**(re-review) 0. Know what the seeded enumeration carries, and what it does not.** It carries each seeded finding's id, severity and recorded roles, and the server's routing of those ids to the reviewers you registered. Nothing else of the seeded document is in this conversation: titles, references, `Tests to add` lines, the seeded round's own `## Pass <k> — cross-cutting decisions` section and the **Rejected in earlier passes**, **Retired ids** and **Closed this round** ledgers are read from the `Seeded document:` file itself.

*Why: `sdlc://review-rationale` §R15.1 — read it before treating the enumeration as the document.*

Above all it does not carry each finding's **body** — the `**Issue:**` paragraph and the `**Remediation:**` checklist. Fetch the bodies you act on with `sdlc_review_findings(<the Seeded document path>, [<ids>])`, batching a whole reviewer's routed ids in one call. A batch too large for one return is cut, and its closing `Not rendered (return limit):` line names the call that fetches the rest — make it. This fetch is **required, not advisory**: a disposition is judged against a body, so applying one to a finding you have not fetched is applying it to text you never read.

**The seeded document is read, never written.** This round goes to a new file, so the `Seeded document:` path stays exactly as the last round left it and is the ground truth for everything you carry: build step 9's document by reading it, not by recalling the enumeration.

*Why: `sdlc://review-rationale` §R7.1 — read it if you are about to rely on recall, or to edit the seeded document.*

What a new round carries forward is not uniform. Each carried finding keeps its heading, role attribution, full title, body and `Tests to add` line **unchanged**. `Retired ids` and **Rejected in earlier passes** are cumulative: copy them **and extend** them — step 8 appends every id that leaves the tiers to `Retired ids`, appends every rejection to the ledger, and removes an id from `Retired ids` when a finding is re-opened. **Closed this round** and the cross-cutting section are **per round**: write this round's only, and do not copy the seeded round's — they stay in the file that recorded them.

**Reconcile the counts while you are here.** Compare the file's finding ids against the ids in the enumeration, whose `Seeded findings (<N>)` line states the count. Compare **id sets**, not counts, and get the file's set from the parser itself — across all three tiers, and outside fenced code blocks — by calling the fetch tool with an EMPTY id list:

`sdlc_review_findings(<the Seeded document path>, [])`

It returns one `id / severity / reference / title` line per finding, then an `Outside any tier:` line, then a trailing `Ids:` line; compare `Ids:` against the enumeration's ids, and treat a non-empty `Outside any tier:` as a failure in its own right.

**Call the parser; do not re-implement it.** The tool runs the same `parse_review_document` that produced the seeded enumeration, so the two id SETS cannot disagree; `Outside any tier:` is the side that can. STOP on either a set mismatch or a non-empty `Outside any tier:` and tell the user which heading drifted — the seeded document is theirs to repair, since this skill does not write earlier rounds. Do NOT substitute `grep -c '^### '`, a hand-written `awk`, or a shell-out to `uv run python -c "from sdlc import ..."`: every hand-rolled scanner here has been wrong in the direction that costs the round, and the shell-out resolves against the REVIEWED project's environment, where this package is not installed. On a real mismatch, STOP and name the ids present in the file but missing from the enumeration.

*Why: `sdlc://review-rationale` §R7.2 — read it if the reconciliation reports ids you cannot find.*

**(re-review)** Each reviewer stays a reviewer and performs the full review above — it hunts for defects in the current files exactly as it would on a fresh round. The seeded findings are **context for reconciliation, not a worklist**, and the order the reviewer works in decides which of those it actually is: a reviewer that reads the prior findings first tends to confirm them rather than review the code, and a remediation that resolved every prior finding while introducing a new one sails through that.

That ordering is **structural, not an instruction**. A brief is read as a single context, so a reviewer told not to read ahead has already read ahead — its phase-1 findings are conditioned on the seeded text no matter what order the text asks for. The seeded findings therefore must not be in the phase-1 prompt at all. Dispatch each reviewer in two turns:

1. **Phase 1 — review.** Spawn the reviewer with the fresh-round brief above and **no seeded-finding content**: no seeded finding, no disposition vocabulary, and nothing from any round of the review. Keep the brief's `.sdlc/reviews/` prohibition bullet exactly as written — it is load-bearing, and naming the directory is not the same as disclosing what a prior round found. It reviews the current files through its lens and returns findings exactly as on a fresh round.

   The prohibition is on seeded **content**, not on operational scaffolding, so append this one bullet to the phase-1 brief:

   > - Stay available after you reply: a follow-up message will arrive with a second task, and it will ask you about the findings you are about to return. Keep them individually addressable rather than compressing them into a summary.

   It discloses nothing about what a prior round found, so it costs the blindness guarantee nothing — and phase 2 depends on the reviewer still holding its phase-1 findings per-finding, which a reviewer that believes its reply is terminal has no reason to do.
2. Collect its phase-1 findings. This is not its return: dispatch ends only once its phase-2 disposition block is in.
3. **Phase 2 — reconcile.** **Fetch the bodies first.** The routing names the ids this reviewer is dispatched, and a reviewer cannot disposition a finding it was not shown — call `sdlc_review_findings(<the Seeded document path>, [<this reviewer's routed ids>])`, then the call any `Not rendered` line names, and compose the message from what it returns. You MUST NOT interpolate a marker, a heading alone, or your own summary of a finding in place of its body. Then send the SAME reviewer a follow-up message carrying those findings. It still holds its phase-1 context, so it reconciles against work it has already done rather than forming an opinion for the first time.
4. Collect its dispositions, and **reconcile them against the subset you dispatched.** Compare the returned ids against the ids you sent that reviewer. Re-send any missing ids to the same reviewer once, then fall back to carry, recording which ids took that path so the pass header's `<u>` can distinguish them.

   *Why: `sdlc://review-rationale` §R7.4 — read it if a reviewer returns fewer dispositions than you dispatched.*

**Claude Code:** spawn a **`general-purpose`** subagent with the Agent tool, named and described by its registered `<stem>-<n>`, for phase 1 — **never a fork**, which inherits this context including the seeded enumeration and voids the blindness this dispatch exists to create — then continue that same agent with `SendMessage` for phase 2. Here the guarantee is **structural**, and it is worth stating precisely rather than overstating: **the phase-1 prompt contains no seeded-finding text, and the phase-1 brief forbids reading `.sdlc/reviews/`**. Both halves rest on the reviewer starting from a fresh context, so the type is named here rather than left to the harness default.
<!-- iterate:begin -->
**(iterate)** Spawn each with `model` set from `Reviewer model:` (none for `inherit`).
<!-- iterate:end -->

**Other LLM assistants:** where agent messaging is unavailable, run the two phases as two separate inline passes per role, and do not read the seeded set until the phase-1 findings are written down. **The guarantee is NOT the same on this path, and this skill will not claim it is.** The ordering here is instructional, and instructional ordering is better than none, but it is not blindness. Two consequences follow and both are mandatory: step 8's rediscovery-outranks-close weighting does NOT apply to a role run inline — treat such a rediscovery as ordinary agreement — and the pass header MUST record that phase-1 blindness was unavailable for those roles, so a later pass reading the document knows which weighting was in force.

*Why: `sdlc://review-rationale` §R7.3 — read it if you are running inline and unsure what the ordering does and does not buy.*

**Scoping the seeded subset.** The server has routed each seeded finding to the reviewers of **every role recorded on it** that you registered, rather than by matching its `Reference` against a file set, and to every reviewer when its heading records no role it can read; use the routing as given. The document records `<role(s) / reviewer agreement>` and step 8 deliberately produces multi-role entries, so "the originating role" is not always singular: routing such a finding to one role arbitrarily halves the corroboration the step-8 and step-9 gates count. A seeded finding is unexamined only when **none** of its recorded roles ran — the `Unrouted` line; step 8 then carries it unchanged and records that it was not re-examined.

*Why: `sdlc://review-rationale` §R7.4 — read it if you are about to route seeded findings by their file reference.*

The phase-2 message to each reviewer:

> - **Phase 2 — reconcile.** Your own findings are settled and recorded. Now read the seeded findings routed to you below — those your role raised in the previous round, and any whose role the record could not read — and return exactly one disposition for each, with concrete evidence quoted from the current file: `<the findings routed to this reviewer, as sdlc_review_findings returned them>`
>   - **close** — the remediation the finding calls for is present. Quote the text that shows it was addressed.
>   - **reject** — the finding does not hold up as written: it cites a guide rule that is not in the guide text you were given, names the wrong symbol or reference, or carries a severity your lens does not support. Say which, and give either the corrected finding or a recommendation to withdraw it outright.
>   - **carry** — the defect is still present and the finding still states it correctly. Quote the evidence that it remains.
> - **The `Reference` on a seeded finding is where the defect stood in the pass that RAISED it, not where it stands now.** Between passes the user ran `sdlc_implement --review <#>`, which by construction edited those files, so every line number below may have moved. Locate each defect by the symptom its Issue describes, in the current file. A missing or unrelated line at the cited offset is **NOT** evidence of a close and **NOT** grounds for "names the wrong symbol or reference" — re-reference the finding and carry it. Both failure directions here delete a blocking finding on a citation that simply drifted.
> - Ask two separate questions of each seeded finding: **was its stated remediation applied?** and **does the finding still hold?** Close a `defect` finding by naming the pin — the test that now passes, or its own artifact — as `pin files: <paths>; pin command: <command>`, from the remediation commit's `Pin:` line in `git log` where there is one.
> - Where one of your phase-1 findings describes the same defect as a seeded finding, say so and **carry the seeded one** — do NOT raise both. The seeded finding keeps its id, which earlier rounds and the implement loop cite. Where no seeded finding matches, your phase-1 finding stands on its own as new.
> - A defect introduced by the remediation of a seeded finding is a **new finding**, not a disposition; raise it normally, and name in its Issue the seeded id(s) whose remediation introduced it (`residue of <id>`), so the consolidator can record `**Residue of:**`.
> - Findings rejected in earlier passes, with the reasoning that rejected them: `<the Rejected in earlier passes ledger, read from the Seeded document file>`. This is given to you and NOT to your phase-1 self, deliberately. If one of your phase-1 findings restates a ledger entry, say so: either accept the recorded reasoning, or **re-open** it explicitly and say what the earlier rejection missed. Do not silently raise it again under a new id.
<!-- iterate:begin -->
> - **(iterate)** Decisions the loop made without the user, when `sdlc_review_register` returned an `Auto-accepted:` line, verbatim: `<the Auto-accepted: line>`. Check each against the current file; raise one you judge wrong as a new finding naming it.
<!-- iterate:end -->
> - Open your reply with a disposition block — one line per seeded finding, every finding you were given getting exactly one line — then the evidence for each below it:
>
>   ```
>   B1 | carry  | no  | rediscovered | the unguarded index write is still at parser.py:204
>   B2 | close  | yes | —            | pin files: tests/test_x.py; pin command: uv run --group test python -m pytest tests/test_x.py
>   A3 | reject | —   | —            | cited MUST rule is not in the supplied guide text
>   B7 | reopen | —   | —            | the rejection missed the paths-mode branch; the rule IS in the guide at python.md:244
>   ```
>
>   Five `|`-separated fields: the finding id; the disposition (`close`, `reject`, `carry`, or `reopen` for a ledger entry you are re-opening); whether its stated remediation was applied (`yes`, `no`, or `—` where the question does not arise); whether one of your phase-1 findings independently rediscovered the defect (`rediscovered`, else `—`); and the evidence, quoted from the current file. A `reopen` line is keyed on the **ledger** id rather than on a seeded finding — it is the only disposition that is not one-per-seeded-finding, and it is the signal that keeps a wrongly rejected blocking finding from blocking forever, so it gets a slot rather than riding in prose. The separator is `|` rather than ` — ` because `—` is also the empty value of the `applied` and `rediscovered` fields, and a line carrying both reads as two em-dash fields. Do not hedge a disposition; if you genuinely cannot settle one, write `carry` and say why.

<!-- rereview:end -->
<!-- phase:end -->
<!-- phase: dispatch -->
**Other LLM assistants:** If subagents are unavailable, perform each role's review inline, one role at a time, holding each role's findings — and, in a re-review, its dispositions — separately so they can be consolidated in step 8. **(re-review)** Run every role's phase-1 pass and write its findings down before calling `sdlc_review_register`: its return carries the seeded set.

**The consolidation contract.** Step 8 arrives with the consolidate return and applies its rules to what you hold when dispatch ends, so keep, per reviewer, exactly as returned: its role and name (`<stem>-<n>`) and, on a re-review, the seeded ids it was routed; each finding's title, severity, basis with its quote or artifact output, reference and evidence, and **(PR mode)** its acceptance criterion, or `none`; and step 2's reviewed state (`head`, `tree`, and whether the PR-head check passed).
<!-- phase:end -->
<!-- phase: register -->
<!-- rereview:begin -->
**(re-review)** Keep each reviewer's disposition block verbatim too, with the quoted remediating text for each close, the rediscovery claims and each `defect` close's pin files and command, and which ids were re-sent after a missing disposition and which fell back to carry.
<!-- rereview:end -->
<!-- phase:end -->
<!-- phase: dispatch -->

**Dispatch ends here.** When every reviewer registered with `sdlc_review_register` has returned, call `sdlc_review_consolidate(<Round token>)`. Its return is step 8, with the dispatch record the server holds for this round.

<!-- phase:end -->
<!-- phase: consolidate -->
### 8. Consolidate the findings

<!-- rereview:begin -->
**(re-review)** Fold the seeded findings' dispositions in FIRST, then run the consolidation below over the reviewers' new findings — with one change to its scope, stated here because it is easy to miss: **"Merge across roles" runs over the union of the CARRIED seeded findings and this pass's new findings, not over the new findings alone.** Seeded findings are routed by originating role, so a reviewer never sees another role's subset and cannot report a cross-role rediscovery as a disposition. Without this widening, role A's phase-1 reviewer independently finding a defect role B raised last round produces a *second open id for one defect*: `<B>` is inflated, termination is delayed, `sdlc_implement --review <#>` walks the same remediation twice, and id stability breaks. A new finding that merges with a carried one is folded INTO it, keeps the carried id, and is recorded as cross-role agreement — outranking a `close` from the originating role exactly as a same-role rediscovery does. Two roles covering one file is the ordinary configuration here, not a corner case.

- **Fetch before you apply** — the seeded enumeration carries no finding's body, so a disposition, a re-tier or a correction MUST NOT be applied to a finding whose body you have not fetched with `sdlc_review_findings`. Phase-2 dispatch already fetched each reviewer's routed ids; anything you touch outside that set — a cross-role merge, a ledger re-open, a finding you are correcting in place — needs its own fetch. Reasoning about a finding from its heading is reasoning about a title.

  *Why: `sdlc://review-rationale` §R15.2 — read it if you are about to treat this fetch as optional the way a rationale pointer is.*
- **Apply each disposition** — a finding whose consolidated disposition is **close** is REMOVED from the tiers and recorded in this round's **Closed this round** ledger — id, title, reference, and the reason with the remediating text quoted from the current file, which is the only place the reason for a closure is kept; one that is **rejected** is either corrected in place (re-tiered, reference fixed, evidence restated) or removed when the recommendation is to withdraw it outright; one that is **carried** stays as it is. When reviewers disagree about a seeded finding, **carry** wins over **close** — a single reviewer holding that the defect remains keeps it open — and a **reject** is applied only when no reviewer carried it. A return that does not classify cleanly ("looks addressed but I would keep an eye on it") is treated as **carry**: the safe disposition is the one that keeps a finding open, and the reviewer is the only party who read the evidence. **Every id that LEAVES the tiers — closed, or rejected-and-withdrawn — MUST be appended to the header's `Retired ids` line, in tier order.** That line is half of `max(retired ∪ open) + 1`, and nothing else in this workflow writes it. Without this write the line freezes at whatever the seeded round held, `max(retired ∪ open)` collapses to `max(open)` on the round after a closure, and a closed id is reissued to a different defect that every earlier-round and implement-loop citation of it then points at.
- **A re-tier MUST move the `**(BLOCKING)**` marker with the finding** — re-tiering is the primary outcome of a `reject`, and ids are never renumbered, so a re-tiered finding keeps its id and moves between tiers. Blocking → advisory, and blocking → incidental into Tier 3, MUST strip `**(BLOCKING)**` from the heading; advisory or incidental → blocking MUST add it. Do NOT invent an `**(INCIDENTAL)**` counterpart: the blocking marker outranks the enclosing tier, and that override only ever promotes a finding INTO the termination predicate, so a stale one costs a pass the next round recovers — where a demoting marker would drop a blocking finding OUT of the predicate silently. Tier 3 membership is by section alone.

  *Why: `sdlc://review-rationale` §R8.2 — read it if a chain will not terminate although its blocking findings were re-tiered, and §R13.4 before inventing a marker for Tier 3.*
- **A seeded finding nobody dispositioned carries unchanged** — its originating role was not in this pass's role list, or its reviewers returned nothing for it. It is NOT dropped and NOT closed: it keeps its id, its text and its severity, and the pass header records that it was carried without re-examination. **Record which of the two causes applied**, per finding: they have different remedies — a role change versus a re-dispatch or a higher reviewer count — and step 11 has a prompt for each.

  *Why: `sdlc://review-rationale` §R8.4 — read it if you are tempted to drop a finding nobody dispositioned.*
- **A disposition whose only evidence is absence at a line is a carry** — "nothing at `<file>:<line>`" says the reference drifted, which it did for every finding the last remediation touched; it does not say the defect is gone. Treat such a `close` or `reject` as **carry**, and update the finding's `Reference` to where the defect actually stands now.
- **Fold phase-1 rediscoveries into the seeded finding** — where a reviewer reported that one of its phase-1 findings describes the same defect as a seeded finding, the seeded finding **carries** and the phase-1 finding is NOT added as a separate entry. Record the independent rediscovery as agreement on the carried finding: a reviewer that found the defect without being told about it is stronger evidence it remains than one that read the finding and agreed, so it outranks any **close** disposition on that finding. **Corroborate the claim before granting it that weight.** Match the claimed rediscovery against them yourself; where none matches, treat it as ordinary agreement rather than as the upgraded signal. This weighting is earned by the two-turn dispatch in step 7 — the phase-1 prompt carried no seeded-finding text, and the phase-1 brief forbade seeking it out on disk — and would be unfounded without both; it therefore does NOT apply to a role run inline, where neither condition holds.

  *Why: `sdlc://review-rationale` §R8.3 — read it before granting a rediscovery more weight than ordinary agreement.*
- **A blocking finding leaves the termination predicate only with corroboration** — `reject` applies only when no reviewer carried it, and requires either **two reviewers agreeing** or an explicit user confirmation; with neither, treat it as **carry** and note the dissent. Closing a **blocking** finding MUST quote the remediating text from the current file rather than assert its presence, and unless at least **two reviewers that were dispatched that finding** returned `close` independently, the closures MUST be surfaced for explicit user confirmation at step 9 rather than as an informational summary. The count is over the reviewers that actually judged the finding, read from the dispatch record this phase carries (each reviewer's `seeded_ids`), NOT over the roles whose globs cover its file: seeded findings are routed by role, so glob coverage can be two while the number of agents that ever saw the finding is `Reviewers per role` — which defaults to 1. **Re-tiering a blocking finding to incidental takes the same gate**, by the same route. Uncorroborated, the finding stays **blocking** with the dissent noted. `carry` stays autonomous. A **`defect`** close is the exception to the reviewer count, in both directions: it is settled by its pin (next bullet), and two reviewers agreeing do not settle it.

  *Why: `sdlc://review-rationale` §R13.3 — read it before re-tiering a blocking finding off-issue on one reviewer's judgement.*

*Why: `sdlc://review-rationale` §R8.3 — read it before removing a blocking finding on one reviewer's judgement.*
- **A `defect` close is verified by machine** — the closing reviewer names the pin: a test the remediation added, or the finding's own artifact. It MUST fail at the tree where the finding was raised — the `tree` in the `.meta.json` beside the earliest round whose tiers carry the id — and pass at HEAD. The block extracts both trees without touching the user's refs or worktrees, overlays the pin's files from HEAD onto the raised one, and runs the pin in each. `<pin files>` and `<pin command>` are repository-relative, and the pin MUST be committed; a command artifact has no pin files and runs unchanged against both trees. The command MUST exit 1 on an assertion failure (wrap a bare `python -c` in a test) and MUST resolve the project and its test runner from the directory it runs in — name the runner's group and run it as a module, `uv run --group <group> python -m pytest …` — never an installed or editable copy or a runner on `PATH`. A failure that is not the defect the finding describes — an import error, a missing tool, environment or generated file — MUST NOT verify the close:

  ```bash
  cd "$(git rev-parse --show-toplevel)"; raised=$(mktemp -d); head=$(mktemp -d); trap 'rm -rf "$raised" "$head"' EXIT
  git cat-file -e "<raised tree>^{tree}" || { echo "review: raised tree <raised tree> is gone — route this close to the user" >&2; exit 1; }
  for f in <pin files>; do git cat-file -e "HEAD:$f" || { echo "review: pin file $f is not committed at HEAD — route this close to the user" >&2; exit 1; }; done
  git archive "<raised tree>" | tar -x -C "$raised"; [ -z "<pin files>" ] || git archive HEAD -- <pin files> | tar -x -C "$raised"; git archive HEAD | tar -x -C "$head"
  out=$(cd "$raised" && { <pin command>; } 2>&1); rc=$?; echo "review: pin output at the raised tree (exit $rc):"; printf '%s\n' "$out"
  [ "$rc" -ne 0 ] || { echo "review: pin passes at the raised tree — not a close" >&2; exit 1; }
  [ "$rc" -eq 1 ] || { echo "review: pin errored at the raised tree (exit $rc) — route this close to the user" >&2; exit 1; }
  (cd "$head" && <pin command>) || { echo "review: pin fails at HEAD — not a close" >&2; exit 1; }
  echo "review: pin failed at the raised tree and passed at HEAD — confirm the quoted failure is the defect before closing"
  ```

  The last line is a candidate: read the pin and confirm it exercises the behaviour the finding's Issue describes — a tautological pin, asserting the remediation's own wording or symbol, does not. Verified: closed, and the **Closed this round** entry records the pin, the tree, the HEAD sha, the pin's failing output at the raised tree, quoted, and a one-line `pin exercises: …` note. A pin passing at both trees because its environment imports the live checkout is a wrong command: fix it and rerun. Nothing else verifies — no pin, a pin that passes at the raised tree, a tree that no longer exists: carry it, or route it to the user at step 9.
  <!-- iterate:begin -->
  **(iterate)** A finding carrying `**Confirmed by user:**` is not pin-verified: apply the ordinary blocking-close rule (two dispatched reviewers, or the user).
  <!-- iterate:end -->
- **Record every rejection in the ledger** — a rejected finding leaves the document, so without a record the next pass's phase-1 reviewers, working in fresh contexts with the seeded set deliberately withheld, have every reason to raise the same claim again; step 8 below then classifies it as new and gives it a fresh id, and a blocking finding rejected each pass blocks forever. Append it to the document's **Rejected in earlier passes** ledger — id, title, reference, the pass that rejected it, and the rationale — and preserve the ledger across passes. It is supplied to the **phase-2** message only, NEVER to phase 1, so blindness is untouched. A phase-1 finding matching a ledger entry is folded into that entry rather than admitted as a new id.
- **A re-opened finding RECLAIMS its original id** — `reopen` is a normal disposition and it needs an id rule, because the finding's id is sitting in `Retired ids` while `max(retired ∪ open) + 1` would hand it a fresh one. It is the same defect, and earlier rounds already cite the original, so the original is what it takes: restore the finding to its tier under its old id, **remove that id from `Retired ids`**, and leave the ledger entry in place annotated with the pass that re-opened it and what the rejection missed. This is the one case where an id leaves the retired line, and it is why that line is a ledger rather than an append-only log. Count a re-opened finding in `<a>`: it re-enters the open set this round exactly as a new one does.
- **Keep finding IDs stable** — a carried or corrected finding KEEPS its original id. Ids are cited by earlier rounds' ledgers and in `sdlc_implement --review <#>`, so they MUST NOT be renumbered between rounds. New findings take the next id **computed over every id carrying that prefix, across BOTH the surviving findings and the `Retired ids` line, regardless of the tier each now sits in** — that is, `max(retired ∪ open) + 1`. Neither source alone is the maximum, and the tier is not part of the computation: a re-tiered finding keeps its id, so a `B4` in Tier 2 still blocks `B4` from being reissued.

  *Why: `sdlc://review-rationale` §R8.1 — read it if you are about to compute the next id from one source alone.*
- **Record a residue** — a new finding whose Issue cites an earlier finding's remediation (its commit or the text it changed) as the cause gets a `**Residue of:** <id>[, <id>]` line where the template places it, naming each such finding; a remediation commit an Issue cites maps to its finding through that commit's `Remediates: <id>` trailer; sharing a file or nearby lines with a remediation is not enough. This is a finding an earlier remediation left behind — not the loop residue the iterate lint strips. It is what you read, not what a check established; an Origin regression may sit beside it.
- **Classify each carry by its two answers** — a carry whose remediation was not `applied` is an execution failure; one whose remediation was applied but still holds means the strategy was wrong. Say which, per carried finding, in this round's cross-cutting section.
- **Count what changed** — record how many findings were closed (`<c>`), rejected (`<r>`) and added (`<a>`) this pass, how many blocking (`<B>`), advisory (`<A>`) and incidental (`<I>`) findings remain open, and how many were **carried without re-examination** (`<u>`) — which has **two** causes and they are not interchangeable: the finding's originating role was absent from this pass, or a reviewer that WAS dispatched returned no disposition for it. Record the split, because step 11's prompt for the first tells the user to re-run with the missing roles, and telling them that when the role already ran is a false diagnosis with an inapplicable remedy. Those are the symbols the template's pass line and step 11's prompts use; `<u>` in particular is the one number that keeps an unexamined blocking finding from being reported as a reviewed one. These fill the template's pass header and decide the prompt in step 11.

<!-- rereview:end -->
The main session agent (NOT a reviewer) merges every reviewer's findings into one set:

- **Dedup within a role** — collapse findings from the same role that name the same defect at the same reference into a single finding, recording the reviewer agreement (e.g. `4/5 reviewers`).
- **Merge across roles** — combine findings about the same defect raised by different roles into one entry that records every role that raised it.
- **Highest severity wins** — assign each finding the highest severity any role gave it, ranking `blocking > advisory > incidental`. Where roles disagree (one rated it Blocking, another Advisory or did not raise it), NOTE the dissent on the finding. **Blocking versus Incidental is the one disagreement this rule does not settle by itself**: it is not a disagreement about severity but about **relevance** — whether the issue asked for the work at all — and relevance is not role-relative, so neither lens outranks the other. Resolve it against the originating issue's acceptance criteria, state which criterion the finding traces to or that none does, and record the resolution on the finding. Until it is resolved the finding **stays blocking**, so nothing leaves the termination predicate by default while the question is open. *Why: `sdlc://review-rationale` §R13.2 — read it if you are about to settle a blocking-versus-incidental split by ranking the tiers.*
- **Verify each basis, then gate by it** — every finding MUST carry a `**Basis:**` line. Check each `criterion` quote verbatim against the originating issue, and each `rule` quote verbatim against the guide it names, which MUST be one supplied at step 4 (a guide named by path, such as `AGENTS.md`, is checked against the checkout). Check each `defect` without running it: its artifact exists in the checkout and its failing output is quoted. A check that fails makes the basis `judgement`, with the reason noted (`artifact not found`, `no failing output`). Gating then follows basis, not role: `defect` and `criterion` findings MAY sit in Tier 1 whichever role raised them, QA and docs included — an acceptance criterion with no test is a legitimate blocking finding; `rule` findings follow the raising role's **Blocking policy**, which MAY declare them advisory-only. A blocking finding whose basis is `judgement`, missing or failed its check MUST be **escalated** — an `**Escalated:** <reason>` line, the finding left in Tier 1 — never demoted silently. A carried finding with no basis line predates the rule: it is `unrecorded` and keeps its tier. **(paths mode)** `criterion` is unavailable; there is no issue to quote.

  *Why: `sdlc://review-rationale` §R16 — read it before demoting a blocking finding whose basis is weak, or before letting a role's policy keep a `defect` out of Tier 1.*
<!-- iterate:begin -->
- **(iterate)** **Skip** two `defect` findings in the execution and repair below: one carrying `**Confirmed by user:**`, whose evidence is the user's answer, and a carried one whose `**Escalated:**` line already reads `… after repair …`, whose one repair is spent, so it keeps its line and its deferral until the batched confirmation answers it. Both are exempt from the static check above too and keep basis `defect`.
- **(iterate)** Execute every other `defect` artifact against HEAD's committed files, as the pin block's HEAD half does — `cd "$(git rev-parse --show-toplevel)"; head=$(mktemp -d); trap 'rm -rf "$head"' EXIT; git archive HEAD | tar -x -C "$head"; out=$(cd "$head" && { <artifact>; } 2>&1); rc=$?; echo "review: artifact output at HEAD (exit $rc):"; printf '%s\n' "$out"` — under the pin command's environment rule. Execution supersedes the static check above, so the basis stays `defect`: an artifact that exists but has no quoted output is run rather than relabelled, its output becoming the failing output, and a missing one is escalated `artifact not found` and repaired. Only exit 1 showing the defect confirms it — read the artifact first: one asserting the code's wording or a symbol's presence rather than exercising the behaviour the Issue describes does not, per the pin block's tautology rule. Otherwise the finding is escalated, not demoted, with the output quoted: `**Escalated:** unconfirmed — <artifact> passed at <sha>` on exit 0, `**Escalated:** unconfirmed — <artifact> errored (exit <n>) at <sha>` on any other status or an exit 1 that is not the defect, `**Escalated:** artifact not found` when it is missing.
- **(iterate)** Then make **one repair attempt**. Send it to the reviewer or reviewers that raised the finding this round, or, for a carried finding, the reviewers this round dispatched it to in phase 2 — continue each as the same agent, by the name the consolidation contract kept (in Claude Code, `SendMessage`, as phase 2 does), on a fresh round as on a re-review — with this message, once, sending the braced alternative that applies:

  > Repair request for `<id>`. {Your artifact `<artifact>` exited `<n>` at `<sha>` and did not show the defect; its output: `<output>`. | Your artifact `<artifact>` was not found at `<sha>`: `<what was missing>`.} Write one corrected artifact — another test selection, the runner's group (`uv run --group <group> python -m pytest …`), or an inline command. It runs once from the repository top of a `git archive HEAD` extraction (committed files only, no `.git`), must exit 1 only when the defect is present, and may add no file. Reply with one line: `Artifact: <command>`, or `No artifact: <reason>`.

  Run each returned artifact once, the same way, quoting every run; a `No artifact:` reply counts only when no reviewer returned an artifact. Any run that exits 1 showing the defect confirms it: drop the `**Escalated:**` line, remove the `escalated` Pending confirmation entry the first run gave it, and quote the new output in the basis evidence. Otherwise write `**Escalated:** unconfirmed after repair — <artifact> <passed|errored (exit <n>)|not found> at <sha>`, or `artifact not found after repair — …` when the first was missing, quoting every run. With no second run — a `No artifact:` reply, no reviewer dispatched it this round (the reason reads `no reviewer was dispatched it this round`), or a harness that cannot continue an agent at all, and only those — write `unconfirmed after repair — no corrected artifact (<the reviewer's reason, or "reviewer could not be messaged: <why>">) at <sha>` (`artifact not found after repair — no corrected artifact (…)` when the first was missing), quoting the one run. That finding is a **deferral**: it keeps its tier, id, basis and evidence, does not gate, and its Pending confirmation entry reads `deferred` — it replaces the `escalated` entry the first run gave it and never sits beside it.
- **(iterate)** `judgement` findings never gate: a blocking one is escalated rather than counted, and one left unescalated still holds the run. Advisory findings gate only on a `defect` or `criterion` basis — a Tier 2 `rule` finding is one its role's policy placed below blocking. From round 3 a new finding whose origin is `latent` gates only on a `defect` or `criterion` basis; the round tool records any other as debt.
- **(iterate)** Assign every new finding's `**Nature:**` now, from its own Issue text, before any origin is attributed; do not revise it afterwards, including under **Record the facets** below, unless its value is not in the legend.
- **(iterate)** Give every finding an `**Origin:**` line after its basis (or escalation) line, as the template shows. Round 1: `baseline`, every finding. A re-review: a carried finding keeps its origin, and a restored finding takes the origin its earlier round recorded; for the new ones, once "Assign stable IDs" below has given them ids, call `sdlc_iterate_origin(<N>, [<one object per finding>])`, each shaped like `{"id": "B4", "reference": "src/x.py:12", "basis": "defect", "artifact": "uv run --group test python -m pytest tests/test_x.py::test_y", "omission": false, "held": {}}` — `basis` the bare word, `omission` true when the finding reports a change that should have been made and was not — and write the origin each line returns. On `<id>: check: <sha> at <path>`, judge whether the finding holds in that tree as you would in the current one, call again with `held` on that finding's object extended by `{"<sha>": true|false}`, and remove the tree when done. Resend only the objects whose line was `check:`, each with all its `held` answers; an `origin:` line is final, and the loop ends when every finding has one. A judged answer quotes one line of the probed tree on the Origin line: `latent — held at <sha7>: "<line>"`, or for a regression `… — absent at <sha7>: "<line>"` from the last commit where it did not hold. Never guess: `undetermined (<reason>)` is an answer. Phase-1 reviewers are never given an origin; phase 2 sees it as part of the seeded finding.
<!-- rereview:begin -->
- **(iterate, re-review)** Write the `## Dispositions this round` section: per seeded finding, its consolidated disposition, the agreement among the reviewers dispatched it — `unanimous` (every reviewer dispatched it returned that disposition), `majority` (more than half), `split`, or `missing` (none, disposition `unexamined`) — and the `applied` answer most gave; on a tie, `applied —`, so the `Remediates:` commits decide. A `Reverted remediations:` directive names findings whose remediation the loop reverted since the seeded round: restore each one that round closed to its tier under its id, as a reopen counted in `<a>`, its body fetched with `sdlc_review_findings(<the latest earlier round that held it open>, [<id>])` and kept verbatim. On every finding it names, restored or carried, move the `[x]` off the option the reverted commit implemented (`git show <sha>`, compared with each option's text) to an untried `[ ]` alternative (leaving only `Other` when none remains) and note the revert on the finding.
<!-- rereview:end -->
- **(iterate)** Nothing stops for the user mid-loop. Every escalation, and every gated removal step 9 would ask about, is recorded in the cumulative `## Pending confirmation` section — one `` - `<id>` — <close|reject|re-tier|escalated|deferred> — <evidence> `` line each, copied forward every round — and a pending removal leaves the tiers provisionally rather than being treated as **carry**. Every removal gate in this step and step 9 applies to a gating advisory (Tier 2, basis `defect` or `criterion`) as to a blocking finding. The run MUST NOT report clean while the section holds an entry; the batched confirmation at loop end empties it. The round after it carries the answers in a `Confirmation answers:` directive, whose trailing `deferrals:` clause names the answered ids that were deferrals, which the consolidator applies: every answered id leaves the section, and a declined removal is restored to its tier. Confirming a `judgement` escalation accepts that it does not gate, and it keeps its tier and `**Escalated:**` line; declining one makes it gate again — restate its basis or drop that line. A `deferred` entry asks whether the defect is real: **confirmed** replaces its `**Escalated:**` line with `**Confirmed by user:** <round>` and it gates again, leaving the predicate only by corroboration or the next batched confirmation, never a pin (`record_round` still adds its closure to the batched confirmation); **declined** moves it to `Rejected in earlier passes` with the user's answer as the reason, which satisfies the blocking-removal gate. A deferral is never re-tiered to incidental: its relevance is not in doubt, only its evidence.
<!-- iterate:end -->
- **Assign stable IDs** — `B1, B2, …` for blocking findings, `A1, A2, …` for advisory, `I1, I2, …` for incidental, in a stable order. The prefix records where a finding was FIRST raised, not where it sits now: a re-tiered finding keeps its id, so `max(retired ∪ open) + 1` is computed per PREFIX rather than per section. **(re-review)** Only NEW findings are assigned here, by that same per-prefix rule; findings carried over from the seeded set keep the ids they already have.
- **Pre-select remediation** — for each finding, choose the recommended remediation and mark it `[x]`, list reasonable alternatives as `[ ]`, and always append an `Other: ___` slot.
- **Group by severity tier, blocking first** — Tier 1 (Blocking), Tier 2 (Advisory), then Tier 3 (Incidental). **(paths mode)** omit Tier 3 entirely; it has no originating issue to test relevance against.
- **(PR mode) Attribute each finding to a commit** — using the **branch commit map** built in step 2, match each finding's `file:line` (or file-level reference) against the commit that touched that file to set its `Touched commit`. The consolidator owns this attribution; do not rely on any sha from a reviewer (the reviewers were told not to supply one). A finding with no single file (cross-cutting / issue-level) maps to the commit(s) most responsible, or is grouped under the relevant commit in the fixup mapping with a note. **A finding that reports a change which was never made has no commit that touched its file** — that is what the finding says. Map it to the commit most responsible for the related criterion where one exists, so the remediation lands beside the work it completes; where none does, write `(no commit — omission)` and group it in the fixup mapping under a **new commit**, since `git commit --fixup` against a sha that does not exist is not a thing the user can run. **(paths mode) Skip this bullet entirely** — there is no commit map, so findings carry no `Touched commit`.
- **Validate each finding's attribution** — call `sdlc_role_scope([<the finding's file>], "<the raising role>")` for every finding with a file-level or `file:line` reference. An empty result means the file is outside that role's `guide-map.role` map, which reviewers can now reach by extending their own scope. The finding is **NOT dropped**: re-attribute it to a role in this pass whose globs DO cover the file, folding it into that role's finding on the same defect if there is one; where no role in this pass covers it, keep the finding and note in the header that it fell outside every role's map, which tells the user a glob is missing. Dropping it would trade a real defect for a bookkeeping rule, and the rule exists to keep a role's findings reflecting its lens — not to discard evidence. *(A cross-cutting or issue-level finding has no file to check; skip it.)*

  *Why: `sdlc://review-rationale` §R14.3 — read it if you are tempted to drop a finding that fell outside the raising role's map.*
- **Record the facets** — once ids are assigned, call `sdlc_review_facets([{"id": …, "reference": …}, …], "<Review metadata>")` once every round, passing every finding with no `**Subsystem:**` line — or `[]` when there is none, so the round still records its graph status — and write what it returns: a `**Subsystem:**` line on each, `unresolved (<why>)` included — reported, never dropped — and an `**Anchor:**` line only where it returned one. Give each finding a `**Nature:**` from the template's Nature legend, or `none — <why>`; no reviewer assigns one. A carried finding keeps the facets it was written with; one with no `**Subsystem:**` or `**Nature:**` line is given them now, and one whose Nature is not a value of the legend is given a current one. A finding whose `Reference` this round moved to another file loses its `**Subsystem:**` and `**Anchor:**` lines and is passed with the others. On `Facets not resolved:`, correct the call and retry once; if it is still refused, write `**Subsystem:** unresolved (<the refusal>)` on each finding and report it in step 11. With no `Review metadata:` directive, omit the second argument.
- **A `Dispatch shortfall:` line** in the dispatch record names what was not dispatched: carry every id it names unchanged and count it in `<u>`, record a role with no reviewer in the header, and report the shortfall at step 11.
<!-- phase:end -->
<!-- phase: finalize -->
#### Header and cross-cutting section (from step 8)

- Populate the document header and fill the **cross-cutting decisions** section, headed `## Pass <k> — cross-cutting decisions` with `<k>` the `Review round:` directive — the same number the pass line carries. It holds this round's decisions only. *Why: `sdlc://review-rationale` §R15.4 — read it if you expected an earlier round's cross-cutting section in this document.* Fill it following the bundled template appended below this prompt exactly. **The template is the one enumeration of the header's shape** — fill every field it carries and do not work from a list restated here. A local enumeration outcompetes a general "follow the template" directive, and the two that used to be here were each shorter than the template by several load-bearing fields. **(PR mode)** also fill the **fixup mapping** section, and take the branch commit map from step 2. **(paths mode)** identify the reviewed paths in place of the PR / HEAD-sha / Closes line; **omit the branch-commit-map line, every finding's `Touched commit`, and the entire fixup-mapping section** — none of them have meaning without a PR. Keep the severity tiers, stable IDs, references, evidence, and remediation checklists exactly as in PR mode.

  **The Composition line is machine-read, so its shape is a contract.** `sdlc_review --verify` parses it to inherit the roles this round ran under, so the next pass dispatches them without the user restating `--roles`. Render the role stems **backticked and comma-separated, immediately after the literal `role(s)`**, and put nothing between that literal and the opening parenthesis but the stems and, in iterate mode, each stem's ` on <m>`. A line it cannot read yields no roles, and the pass falls back to `general-purpose`: every seeded finding raised by another role then carries unexamined while the pass still reports progress. The endpoint says so when it happens (`Seeded-role coverage warning`), but the cheap fix is upstream: write the line in this shape every round.
  <!-- iterate:begin -->
  **(iterate)** Follow each role stem with ` on <m>`, `<m>` the `Reviewer model:` directive below, unbackticked so the stems parse as before: ``role(s) `general-purpose` on sonnet, `python` on sonnet (…)``. The ledger reads each role's model from it.
  <!-- iterate:end -->

<!-- phase:end -->
<!-- phase: consolidate -->
Severity definitions. The tiers are defined by what a finding **is**, not by what it does to approval — the two are not the same question, and only the first one a reviewer can answer from the code. These are the definitions the template's legend carries; the consolidator fills that legend from here, so the two MUST say the same thing.

- **Blocking** — a correctness defect, or an *incorrect intent* finding: the implementation does something other than what the originating issue asked for. Gates termination.
- **Advisory** — on-issue work that adds to technical debt if it is not addressed now. Does not gate.
- **Incidental** — the finding **does not pertain to the originating issue**: a legitimate observation about a file the PR happens to touch, not about the work the issue specified. Does not gate, is not remediated in this PR, and is carried as a candidate for a future issue. A **deferral, not a dismissal** — the finding keeps its id and its evidence, so the chain records the observation without the observation holding the chain open. **(paths mode)** unavailable: there is no originating issue to test relevance against, so an off-issue observation is Advisory there.

The raising role's blocking policy is authoritative for the Blocking / Advisory split on ON-ISSUE work — a MUST / SHALL violation is the common Blocking case and a SHOULD / MAY observation the common Advisory one, but a policy need not be phrased in those terms. Relevance to the originating issue is what separates Incidental from both, and relevance is **not role-relative**: two roles disagreeing about it are disagreeing about the issue, not about their lenses.

<!-- phase:end -->
<!-- phase: finalize -->
### 9. Finalize the consolidated document

Render the full consolidated document and present it to the user as informational. On a **fresh round** there is no approval gate to clear before writing: the document is written autonomously as the final step (step 10). Presenting it gives the user visibility into what was found and a chance to steer follow-up: they MAY

- **Remove** any finding they disagree with.
- **Edit** the text, reference, or remediation options of any finding.
- **Add** new findings the reviewers missed.
- **Change** the severity of any finding (re-tiering it).
- **Re-select** which remediation option is recommended.

Fold any such adjustments into the document, then proceed straight to writing it in step 10 — on a fresh round, do not block on an explicit "approved" from the user.

<!-- rereview:begin -->
**(re-review)** Present the updated document the same way, and additionally summarize what moved this pass — which findings closed, which were rejected and why, and which are new — so the user can see the round's progress before it is written.

**This is the step the blocking-disposition gate fires at.** Step 8 requires corroboration before a **blocking** finding may be removed from the termination predicate, and routes the uncorroborated case here. So, before going to step 10:

- List every **blocking** `close` that fewer than **two reviewers that were dispatched that finding** returned independently — and every blocking **`defect`** close whose pin step 8 did not verify, whatever its reviewer count; a verified pin is never listed. Quote, for each, the remediating text from the current file. Ask the user to confirm the closures explicitly. **STOP here and wait for the user's answer.** Do not infer it, and do not proceed on the assumption that they would confirm. Anything they do not confirm explicitly is **carry** with the dissent noted.
  <!-- iterate:begin -->
  **(iterate)** A finding carrying `**Confirmed by user:**` is excepted from the `defect` clause: it follows the first clause.
  <!-- iterate:end -->
- List every **blocking** `reject` that neither two reviewers agreed on nor the user has already confirmed. Ask for that confirmation, and treat anything unconfirmed as **carry** with the dissent noted.
- List every **blocking** finding this pass would re-tier to **incidental**, with the criterion it was judged not to trace to. That move removes it from the termination predicate as surely as a reject does, so it takes the same corroboration; anything unconfirmed stays **blocking** with the dissent noted.
- **Reconcile the fetched set against the dispositioned set.** Every finding this pass closes, rejects, re-tiers or corrects MUST appear in the set of ids passed to `sdlc_review_findings` during step 7. Where an id was dispositioned without being fetched, STOP and say which: the disposition rests on an id and its recorded roles, and nothing in the enumeration can tell you what the body said. Fetch it and re-derive that one disposition before continuing. This is the same read-back-from-ground-truth the id reconciliation performs; without it the fetch is the one load-bearing rule in this skill that nothing verifies.
- Where none of the three lists has an entry — the case at a composition of several reviewers per role; at the default of one reviewer per role, expect entries — say so in one line and continue without a gate. The gate is a function of the composition, not a step to perform ceremonially.

<!-- iterate:begin -->
**(iterate)** Do not STOP: record every entry of the three lists — and of the same three lists over every **gating advisory** (Tier 2, basis `defect` or `criterion`) — in the `## Pending confirmation` section (step 8) and continue. An uncorroborated removal is applied provisionally and recorded there, not treated as **carry**. The user answers them all at once, at loop end.

<!-- iterate:end -->
Everything else about step 9 is unchanged: fold in any adjustment the user offers, then go to step 10. Advisory dispositions, and blocking `carry`, never gate — `carry` keeps the finding open, so its worst case is a wasted pass.
<!-- iterate:begin -->
**(iterate)** Except a gating advisory's removal, which takes the gates above.
<!-- iterate:end -->

<!-- rereview:end -->
### 10. Write the review document

The document is written autonomously — there is no approval gate on a fresh round. **(re-review)** There is exactly **one** exception, a question only the user can answer: rejecting, closing or re-tiering to incidental a **blocking** finding without the corroboration step 8 requires, which stopped at step 9.
<!-- iterate:begin -->
**(iterate)** It does not stop there: it is recorded in **Pending confirmation** instead (step 9), and the batched confirmation answers it.
<!-- iterate:end -->

Write the consolidated document to the injected `Review document:` path, verbatim, as ONE write:

```bash
mkdir -p "$(dirname "<Review document>")"
[ -e "<Review document>" ] && { echo "review: <Review document> already exists — refusing to overwrite it" >&2; exit 1; }
```

Before writing, check that the header's `**Round token:**` line carries the `Round token:` directive verbatim. Then write the file — one document, whole.

*Why: `sdlc://review-rationale` §R15.3 — read it before splitting the review document into one file per finding.*

The path was resolved by the endpoint as unused, so the guard firing means something else wrote it since — another run on the same target, most likely. STOP and tell the user; do not pick another name, and do not overwrite. Re-running `sdlc_review` resolves the next unused path.

**Nothing is committed, and no earlier round is touched.** Do not run `git add`, `git commit` or `git init` for a review document, and do not edit, move or delete any other round document (`review-<#>/round-<k>.md`) or its metadata — whether and where `.sdlc/reviews/` is tracked is the project's decision, and each round's file is the record of that round.

<!-- rereview:begin -->
**(re-review)** The seeded document stays where it is, unchanged. What this round did to the finding set is stated IN the new document, by three things that MUST agree with one another and with the tiers: the pass line's `<c>` / `<r>` / `<a>` / `<u>` deltas, the **Closed this round** ledger (one entry per `<c>`), and the entries this round appended to **Rejected in earlier passes** (one per `<r>`). Check that before writing — a closed finding with no ledger entry has lost the only record of why it closed.

*Why: `sdlc://review-rationale` §R10 — read it if you are about to rewrite the seeded document instead, or want the per-finding history back.*
<!-- rereview:end -->

Confirm the metadata file step 2 wrote is beside the document — `Review metadata:` — and names this round. If step 2 skipped it, say so in step 11 rather than writing one now: the tree may have moved since the reviewers read it.

### 11. Prompt the user with next steps

<!-- iterate:begin -->
**(iterate)** Prompt nobody: hand the `Review document:` path back to the `iterate` skill, whose next call is `sdlc_iterate_round`. The escalated findings go into the loop's summary.
<!-- iterate:end -->

After the document is written, prompt the user. **(PR mode):**

> Review written to `<Review document>`, with the reviewed state recorded beside it. Nothing was committed or posted to GitHub. A later `sdlc_implement <N>` picks this document up automatically — it reads the review's latest round off disk and walks each finding's pre-selected remediation through a per-finding approval gate, emitting the fixup commands from the mapping section. Read it yourself first if you want to drop or re-tier anything. When the findings are resolved and you are satisfied, run `gh pr ready <number>` to mark the PR ready for merge.

**(paths mode):**

> Review written to `<Review document>`, with the reviewed state recorded beside it. This document is a local artifact — nothing was committed or posted to GitHub, and the `implement` skill does not read it automatically. Read it yourself (or with the user) and use each finding's pre-selected remediation as the work list, applying the fixups directly to the reviewed files. To continue this review once they are fixed, run `sdlc_review --verify <#> --roles <the roles this round used>` over the same paths — that seeds this document's findings and writes the next round beside it. Running a bare `review` over the same paths instead starts a SEPARATE review at a new number. There is no PR or fixup mapping in this mode.

Then, in either mode, list every finding carrying an `**Escalated:**` line, with its reason. Each is a question about its basis that only the user can settle: keep it where it is, restate its basis, or re-tier it.

<!-- rereview:begin -->
**(re-review):** After the document is written, prompt based on the remaining blocking count:

> Round `<k>` of review `<#>` written to `<Review document>` — `<B>` blocking, `<A>` advisory, `<I>` incidental remaining. Closed `<c>`, rejected `<r>`, added `<a>` this round; the reasons are in its **Closed this round** and rejection ledgers. The previous round is unchanged at `<Seeded document>`. Nothing was committed or posted to GitHub.

When `<u>` is non-zero, say which of its two causes applied, so an unexamined blocking finding is never reported as a reviewed one and the remedy offered is the one that fits. Emit whichever variants have entries — both, if the round hit both:

> `<n>` finding(s) were carried WITHOUT re-examination — their originating role(s) `<roles>` were not in this pass. Re-run with `--roles <those roles>` to have them looked at.

> `<n>` finding(s) were carried WITHOUT re-examination — `<ids>` were dispatched to a reviewer of role `<r>`, which returned no disposition for them and did not supply one when re-asked. Re-running the same composition may cover them; a higher `subagents` (`Reviewers per role`) is the more reliable fix.

The second variant exists because the first one's remedy is actively wrong for it: the role DID run, so telling the user to re-run with that role names a list that already ran and diagnoses a cause that was not the cause.

When `<c>`, `<r>` and `<a>` are all zero, no finding changed. Say so, then continue with the blocking/non-blocking branch below:

> Round `<k>` of review `<#>` written to `<Review document>` with the finding set unchanged — `<B>` blocking, `<A>` advisory, `<I>` incidental still open. Every seeded finding carried. Nothing was committed or posted to GitHub.
<!-- rereview:end -->

- When `<B>` > 0:
  > `<B>` blocking finding(s) remain. Re-enter the implement loop to address them: `sdlc_implement <target> --review <#>` (the same target, with the review number `<#>`; it reads the latest round). After fixing, re-run `sdlc_review --verify <#> --roles <the roles this round used>` for the next round.

  Name the roles explicitly. The endpoint inherits them from the document's Composition line when `--roles` is omitted, but stating them keeps the chain legible and survives a document whose header predates that line — and a pass run under a narrower role list carries every finding of the missing roles unexamined.
- When `<B>` == 0:
  > No blocking findings remain — review `<#>` is complete. `<A>` advisory finding(s) and `<I>` incidental finding(s) are carried and neither gates. They are different backlogs and are reported as two numbers for that reason: the advisory count is debt this PR took on and can still pay, while the incidental count is observations that do not pertain to this issue at all and belong to a future one. Run another pass if you want the advisories addressed. In PR mode you may now mark the PR ready (`gh pr ready <number>`); in paths mode the reviewed artifacts are clean.

DO NOT proceed on your own.

<!-- phase:end -->
<!-- phase: dispatch, consolidate, finalize -->
## Edge Cases

<!-- phase:end -->
<!-- phase: dispatch -->
**No files matched the paths/globs (paths mode):** If expanding the `Target paths:` entries against the working tree yields no files (every literal path is missing and every glob matches nothing), inform the user that nothing matched, list the entries you tried, and stop — there is nothing to review and no document is written. If only some entries are empty, note the misses and proceed with the files that did match.

**PR is already merged or closed (PR mode):** Inform the user that the PR is not open and stop.

<!-- phase:end -->
<!-- phase: finalize -->
**No findings:** If every reviewer returns clean, present the empty-findings document (header plus empty severity tiers) as informational (step 9) and write it autonomously (step 10) so the round is recorded; inform the user that no issues were found and the target looks clean. On a fresh round there is no approval gate on the review (produce) document — the empty-findings document is written the same way a document with findings is.

*Why: `sdlc://review-rationale` §R12.2 — read it before treating a clean round as a reason to skip the document.*

<!-- phase:end -->
<!-- phase: finalize -->
<!-- rereview:begin -->
**Every seeded finding closes (re-review):** When every seeded finding is closed and no new one is raised, the new round is written with empty severity tiers, a pass header recording the closures, and a **Closed this round** entry for each. Write it exactly as usual, so the chain's completion is recorded, then give the `<B>` == 0 next-step prompt.
<!-- rereview:end -->

<!-- rereview:begin -->
**Every seeded finding carries (re-review):** The opposite extreme, and the common one early in a fix loop. When nothing closes, is rejected, or is added, the round is STILL written: a new file whose finding set matches the seeded one, with fresh dispositions, references re-checked against the current files, and its own metadata.

*Why: `sdlc://review-rationale` §R12.4 — read it before skipping the document for a round where nothing changed.*
<!-- rereview:end -->

<!-- phase:end -->
<!-- phase: dispatch, consolidate -->
**No originating issue in paths mode (the incidental tier is unavailable):** Paths mode reviews files as they stand, with no PR and no linked issue, so there is nothing for a finding's relevance to be tested against. Tier 3 is omitted from the document, the reviewer brief drops both the issue slot and the third classification, and an observation that would have been incidental in PR mode is **Advisory** there — it is still real, it still does not gate, and it is still recorded. Do not invent a stand-in for the issue: the paths a run was given say which files to read, not what work was asked for.

*Why: `sdlc://review-rationale` §R13.5 — read it if you are about to substitute something for the missing issue in paths mode.*

<!-- phase:end -->
<!-- phase: dispatch -->
**A role maps to globs that match none of the reviewed files:** Note in the header that the discovered, mapped role had no in-scope files on this target (the PR's changed files, or paths mode's matched files) and skip its reviewers; it contributes no findings.

**Binary files:** Binary files MUST be skipped during analysis — in both the PR diff and a paths-mode match. Note their presence to the user but do not attempt to review them.

**Very large diffs (PR mode):** For PRs with more than 20 changed files or more than 1000 lines changed, the agent SHOULD summarize the scope to the user and ask whether to review the full diff, focus on specific files, or decline the review entirely. On a decline the run ends and no document is written: delete the `Review metadata:` file step 2 wrote, since it describes a round that produced none.

*Why: `sdlc://review-rationale` §R12.5 — read it before deciding how much of a large diff to put in each brief.*

**Files outside the repository's guide coverage:** If reviewed files are in a language or domain not covered by any project guide, review them for general correctness and code quality only. Do not fabricate guide requirements that do not exist.
<!-- phase:end -->
