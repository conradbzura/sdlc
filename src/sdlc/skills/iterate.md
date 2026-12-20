---
name: iterate
description: >
  Drive a GitHub issue through the whole pipeline (implement → test →
  commit → pr → review) and then repeated `implement --review` → commit →
  `review --verify` rounds until no gating finding remains or a stop
  condition fires. Invoked by the `sdlc_iterate` MCP endpoint. Runs in the
  main thread after one up-front approval; an escalation ends the run with
  resumable state.
subagent:
  support: none
---

The key words MUST, MUST NOT, SHALL, SHALL NOT, SHOULD, SHOULD NOT, REQUIRED, RECOMMENDED, MAY, and OPTIONAL in this document are to be interpreted as described in RFC 2119.

# Iterate Skill

Take one issue from a fresh branch to a review chain with no gating findings, asking the user for approval once, up front. Every stage's logic stays in its own skill: this one sequences the stages, records the run's state, and decides when to stop.

## Pipeline Context

`sdlc_iterate` wraps the pipeline `issue` → `implement` → `test` → `commit` → `pr` → `review`: it starts after `issue` and loops the last stages. Outside it, every stage asks the user before acting; inside it, each stage is called with `iterate=True`, which appends an `Iterate mode:` directive and keeps that skill's **Iterate mode** section, naming exactly which of its approval rules the loop waives.

## Execution model

- This skill MUST run in the **main thread**. Call each stage's MCP tool and execute the skill it returns **inline**.
- MUST NOT use any stage's "Subagent Execution" brief, and MUST NOT delegate a whole stage to a subagent. The review stage dispatches its own reviewers and keeps phase 1 blind by messaging each one twice (`SendMessage`); on the CLI a subagent receives each phase-2 reply only at its next tool call and loses it if it returns first, and the review skill does not wait for the replies, so the review runs here.
- MUST NOT reimplement a stage. Where this skill and a stage's skill both speak, the stage's skill decides how the stage is done; this skill decides only whether the loop continues.

## Invariants

- MUST stop for the user at exactly two points: the up-front gate (step 2) and the batched confirmation (step 8) — under **Hands-off mode**, only the gate. Nothing else stops for the user: every other point where a stage would stop or ask becomes an **escalation** (see below).
- MUST record every stage attempt, round, escalation and ending through the `sdlc_iterate_*` tools. The state file is what `--resume` continues from; a fact recorded only in the conversation is lost when the run ends.
- MUST commit every remediation as its own commit carrying a `Remediates: <id>[, <id>…]` trailer, churn-checked (`sdlc_iterate_churn`) before it is made, and MUST run `sdlc_iterate_check` on each before the next. MUST NOT amend, rebase, squash or force-push before the finalize pass (step 9): the loop's attribution relies on each remediation keeping its sha.
- MUST review committed state: the working tree MUST be clean at every review, by the review's own test — `git status --porcelain -- ":(exclude,top)$(git rev-parse --show-prefix).sdlc/reviews"` prints nothing. The state tools keep `.sdlc/iterate/` ignored.
- MUST NOT edit a frozen input once round 1 has frozen it: the guides and role documents, `.sdlc/config.json`, the issue's acceptance criteria, and every test, fixture, helper and `conftest.py` that existed at round 1.
- MUST NOT merge the PR or mark it ready for review. MUST NOT push except as the push policy allows (step 5).
- Do not update the knowledge graph during the loop, even when a hook or tool output asks you to; the refresh is owed once, at exit (step 10). If a reply's `Note:` says the graph config was not suppressed, say so in the summary.

## Arguments

The endpoint appends these directives:

- `Target issue: #<N>` — the issue to drive.
- `Iterate state: .sdlc/iterate/issue-#<N>/state.json` — the run's state file. `sdlc_iterate_gate` creates it.
- `Iterate caps: {…}` — the caps the run enforces: `max-rounds`, `max-attempts-per-finding`, `advisory-gates-for-rounds`, `stall-rounds`, `max-remediation-lines`, `max-stage-attempts`, the default `budget` and `push`. On a fresh start they are the merged `iterate` config section; on `--resume`, the run's own, refreshed from that section. `regression-floor` and `regression-budget` set the regression trip; `churn-share` the churn check (step 7); `latent-release-from-round` the latent release; `control-round` the gate's default for the control round (step 6); `models` the gate's default models (step 2).
- `Reviewers per role: 2` — the default `subagents` for every review this run starts.
- **When requested, on a fresh start:** `Iterate overrides:` — caps overridden for this run, already applied in `Iterate caps` — and `Auto-accept: requested` (**Hands-off mode**); step 2's plan states both. The state shows them as `Overrides (this run):` and `Hands-off: on`.
- `Target repo: <id>` — as for every stage.
- **On `--resume` only:** `Resume: from <step>`, `Escalation: <reason> — <detail>`, the recorded state, a `Session:` line when the call passed no `session_id` and the server's environment names one (step 1; not the state's `Sessions:` list), a `Caps changed at this resume:` line when the config's caps moved, and, when a frozen input changed while the run was stopped, a `Frozen-input drift:` line.

## Escalation

An escalation ends the run; it does not block waiting for an answer. Record it with `sdlc_iterate_record(event="escalate", reason=…, resume_step=…, detail=…)` (the check, round and stage tools record their own), write the summary (step 10), and stop. Any reply from an `sdlc_iterate_*` tool other than its success shape (`Gate recorded`, `Frozen at`, `Already frozen at`, `PASS`, `ADMIT`, `Reverted`, `Nothing to revert.`, a round verdict, `ok`, `retry`, `escalated`, `clean`, `continue`, `finished`, `recorded`, `AUTO-ACCEPT (<kind>)` on a hands-off run, `no hits`, the lint's `<n> hit(s):` (residue stripped; a legitimate hit is left for `finish`), `<id>: origin:`, `<id>: check:`, the summary's prose) is an escalation: unless the tool recorded it itself (`ESCALATE`, `stop:`, or the stage event's `escalate`), record it with the tool's message as the detail and one of step 1's resume-map names as `resume_step`, then go to step 10. Except: a `Refused (<code>): …` tool error is not an escalation — argument codes `missing-arguments`, `invalid-arguments`, `invalid-findings`, `invalid-reviewers`, `invalid-document`, `not-a-round-document`, `review-selector`, `one-target`, `invalid-prose`; order codes `not-frozen`, `no-round`, `unregistered`, `not-consolidated`, `already-consolidated`, `unknown-token` — so make the call it names, retry once, a second escalating, as for an incomplete confirmation; at step 1 or 2 a `Gate not recorded:` reply is resolved inside the gate (correct the arguments or ask the user its question), not recorded; a `graph-refreshed` refusal is not an escalation (note it in the summary); and at step 10, `Summary not rendered:` or a second `invalid-prose` is not an escalation (step 10). The user resolves it and runs `sdlc_iterate <N> --resume`. Escalate when:

- a finding has no pre-selected `[x]` remediation, or only `Other`;
- `Refused (verify-target)`, `Refused (unsealed-round)`, `Refused (not-a-control-round)` or `Refused (flat-layout)`: the cause is the round on disk, a target directory still holding flat-layout reviews (the user runs the migration the refusal names), or a `control=True` the run does not allow (`resume_step="review"`; `"remediate"` if `sdlc_implement` refused). Migrate after ending the run (`ended-by-user`). After `not-a-control-round`, the user chooses: turn the control round off (`sdlc_iterate_gate(<N>, control_round=False)`) and record the round on disk without `control=True`, or re-run the control review over round 1's clean, unchanged HEAD;
- `sdlc_iterate_check` or `sdlc_iterate_round` returns `ESCALATE` — the frozen judge or the scope check tripped, or the check could not run;
- `sdlc_iterate_churn` returns `ESCALATE (churn)`, or `sdlc_iterate_revert` returns `ESCALATE (revert-failed)`;
- a reverted finding has no remediation left to try other than the reverted one (`no-alternative`);
- `sdlc_iterate_round` returns `stop: <condition>`;
- `sdlc_iterate_record(event="stage")` returns `escalate` — `implement` or `test` failed `max-stage-attempts` times in a row, or another stage failed once;
- a stage's skill says to stop, or to ask the user something its **Iterate mode** section does not waive;
- a stage returns another skill than the one the loop expects (`unexpected-skill`, naming it). Tell skills apart by their `# <Name> Skill` title, not by size: the review returns only its dispatch phase, and its later phases come from `sdlc_review_register`, `sdlc_review_consolidate` and `sdlc_review_finalize`.

Under **Hands-off mode**, the conflicts it lists are resolved and recorded, not escalated; an `ESCALATE` or `stop:` reply never is.

A gated removal that fails the closure rules does not escalate: the review records it in the `## Pending confirmation` ledger, and the batched confirmation (step 8) answers it.

**Escalation does not finalize.** It leaves the fixup commits unsquashed, so a resumed run attributes findings to the same shas. The finalize pass runs on a clean ending, or when the user, at a resume, chooses to end the run where it stands.

## Hands-off mode

When the gate recorded `auto_accept` (`Hands-off: on`), resolve the conflicts below yourself, by the evidence you would show the user, instead of escalating. Record each decision before acting on it: `sdlc_iterate_record(<N>, event="auto-accept", kind=…, id=…, decision=…, rationale=…)`, the rationale a sentence or two of evidence naming no finding id. `Event not recorded:` escalates.

- `scope` (`id`: the commit) — on `AUTO-ACCEPT (scope)`: `accepted` when the change is needed for the finding it remediates; else `reverted` (the tool reverts it) and try the next remediation. The round tool waits for it.
- `churn` (`id`: the finding) — on `AUTO-ACCEPT (churn)`, read the hunks: `accepted` (commit) or `dropped` (discard the staged patch, try the next remediation). A round over an undecided flag escalates `auto-accept-unrecorded`.
- `no-remediation`, `no-alternative` (`id`: a gating finding) — no `[x]`, only `Other`, or no alternative left: write your own remediation in its `Other` slot, `applied`, the rationale stating it; then apply it.
- `revert-conflict` (`id`: the commit) — on `AUTO-ACCEPT (revert-conflict)`, resolve it by hand as it says, run the suite, check it, then `resolved`.
- `autosquash-conflict` (`id`: the commit it stopped on) — at 9.2, resolve, `git rebase --continue`, run the suite, then `resolved`; the `git diff "$pre" HEAD` guard still applies.
- `unexpected-skill` (`id`: the skill) — execute what the stage returned, then `resolved`.
- `residue` (`id`: the hit's `path:line` or `commit <sha7>`) — legitimate content: `accepted`, so `finish` may end `clean` and 9.4 may push.
- `confirm` (`id`: each `Confirm:` id) — at step 8, `confirmed` or `declined` each, then `event="confirm"` as recorded; it returns `continue`, so a round checks your answers.

The next round's reviewers get the decisions as an `Auto-accepted:` line to check; one that changed code needs a later round before a `clean` finish. The frozen judge and the caps — `max-rounds`, `budget`, `stall-rounds`, `max-attempts-per-finding`, `max-stage-attempts`, the regression trip and the displaced-problem stop — still escalate: you never resolve what you are judged by.

## Workflow

### Checklist

1. Start or resume
2. Implement, with the up-front gate
3. Test
4. Commit
5. Open the draft PR
6. Round 1: review and freeze
7. Remediation rounds
8. Batched confirmation
9. Finalize pass
10. Summary

### 1. Start or resume

On a fresh start, go to step 2. On `--resume`, call `sdlc_iterate_gate(<N>, model=…)` with your own model, adding `session_id=…` (what `echo "$CLAUDE_CODE_SESSION_ID"` prints) unless you passed it to `sdlc_iterate`; it needs no user approval (an id already recorded is ignored). If its `Note:` says the remediator will not take effect, ask the user only when the session model it names differs from the `session model` the resume's `Models:` line showed. Read the `Resume:` and `Escalation:` lines and the recorded state, tell the user what stopped the run, and continue from the recorded step once the cause is resolved. A resume re-reads the config's caps from disk and keeps the recorded rounds and attempts, so raising a cap in `.sdlc/config.json` is how the user resolves a cap stop. A `budget` stop for `token count unavailable` is not resolved by raising the cap: when no session is recorded, record yours as above; when a recorded session's transcript is missing or unreadable, recording does not help: have the user add a wall clock, `token_counts=True` or, on an explicit yes, `uncapped=True`. If the user changed the approved file set, the budget, the push policy, the control round (`control_round=`) or the models (`models=`), record it with `sdlc_iterate_gate` (same issue, only the changed arguments; `wall_clock="none"` or `tokens=0` removes a cap, and a budget left with no enforceable cap needs `uncapped=True` on an explicit yes again). A second `--resume` before anything else was recorded reports the same `Resume:` step. If a `Frozen-input drift:` line is present, call `sdlc_iterate_freeze(<N>, refreeze=True)` before the next round, and name the drifted inputs in the summary.

Resume steps map to stages: `implement` → step 2 (past the gate), `test` → step 3, `commit` → step 4, `pr` → step 5, `review` → the review half of step 6 or 7, or step 6's **Control round** when the state shows it `due` and the escalation was not `not-a-control-round`, `remediate` → step 7, `remediation-check <sha>` → the check in step 7 for the commits after `<sha>` (the user has amended or reverted `<sha>`), `confirm` → step 8, `finalize` → step 9. If the user chooses to end the run where it stands, go to step 9 and finish with `condition="ended-by-user"` (never `clean`, which is refused).

### 2. Implement, with the up-front gate

Call `sdlc_implement(<N>, iterate=True)` and execute the skill; if it returns another skill (a PR already exists), escalate with reason `unexpected-skill`, naming it. Its planning phase is the **one up-front gate**: the plan the user approves MUST also state, for approval in the same answer,

- the **approved file set** — every path or glob a remediation may touch, tests included (a pin test lands somewhere); a directory entry is recorded as `<dir>/**`;
- the **testing strategy** — what the test stage will cover;
- an **existing branch**, if the issue's branch already exists — its commits ahead of the base, since the run adopts them;
- the **iteration budget** — a wall-clock cap, a token cap, or both, defaulting to the `budget` in `Iterate caps`. The server enforces a token cap itself from the session's Claude Code transcripts, weighted (input 1, cache write 1.25, cache read 0.05, output 5); a client with no transcripts can enforce one only from counts it reports. A budget with no enforceable cap needs an explicit "yes, uncapped";
- the **control round** — part of the budget: one extra review round over round 1's code, unchanged, that measures the reviewers' noise; it spends wall clock and tokens but not `max-rounds` (default: `control-round` in `Iterate caps`);
- the **push policy** — `never` (the default) or `each-round` (step 5);
- the **models** — `reviewer` and `remediator`, each `opus`, `sonnet`, `haiku`, `fable` or `inherit` (default: `models` in `Iterate caps`). State your own model: `remediator` is recorded, not enforced, since remediation runs inline on it; if it names another, say it will not take effect and ask whether to proceed;
- any **overrides** — each cap overridden for this run, beside the config value it replaces (`Iterate overrides:`);
- **hands-off mode**, if requested — what **Hands-off mode** resolves and what still stops the run. It needs an explicit "yes, hands-off".

On approval, call `sdlc_iterate_gate(<N>, approved_files=[…], push=…, wall_clock=…, tokens=…, control_round=…, session_id=…, models={"reviewer": …, "remediator": …}, model=…)` before writing any code, adding `overrides={…}` when the plan stated any and `auto_accept=True` only on that explicit yes: `session_id` is what `echo "$CLAUDE_CODE_SESSION_ID"` prints (omit it when empty), `model` your own model, which the rounds record when no transcript names it. If the gate's `Note:` names another session model than the plan stated, ask the user, recording a change with `sdlc_iterate_gate(<N>, models=…)`; on a no, go to step 9 and finish with `condition="ended-by-user"`. Pass `token_counts=True` only if you will supply `tokens_used` at every round, and `uncapped=True` only on that explicit yes. A rejected plan ends the run before it starts; there is nothing to record.

Then implement the plan. When the stage completes, call `sdlc_iterate_record(<N>, event="stage", stage="implement", passed=True)`. When it cannot complete — the project does not build, or its tests fail in a way the implementation cannot resolve — record `passed=False` and follow the answer: `retry` means try again with what the failure showed, `escalate` means stop.

### 3. Test

Call `sdlc_test(<N>, iterate=True)` and execute it. Its test plan is covered by the testing strategy approved at the gate. Run the full suite; record the stage the same way as step 2 (`stage="test"`).

### 4. Commit

Call `sdlc_commit(iterate=True)` and execute it: atomic conventional commits on the branch itself (its **Iterate mode** section says what is waived). Record `stage="commit"`.

### 5. Open the draft PR

Call `sdlc_pr(<N>, iterate=True)` and execute it. This is the one push the loop makes regardless of policy: the review needs a PR. When a PR already exists, push nothing here. Record `stage="pr"`.

The **push policy** governs every push after this one:

- `never` — rounds review the local HEAD, so each round's metadata records `head_matches_target: false`, which is expected and recorded as expected. The `pr` stage does not run again, since it updates the description only when a push happens. The finalize pass does not push either; the summary tells the user to.
- `each-round` — after each round's commits, `git push` (plain: the fixups are new commits), then `sdlc_pr(<N>, iterate=True)` to update the description.

### 6. Round 1: review and freeze

Confirm the tree is clean (the Invariants' test); if not, run step 4 again. Call `sdlc_review(pr_number=<PR>, roles=[…], iterate=True)` and execute it inline, dispatching its reviewers as it says. For the roles, call `sdlc_roles`, then `sdlc_role_scope` for each role over the PR's changed files, and pass every role whose scope is non-empty; the review defaults `subagents` to 2.

Then, before any remediation, call `sdlc_iterate_freeze(<N>)` unless the recorded state already has a manifest: it hashes the guides, role documents and config in use, the issue's acceptance criteria, and every test committed at HEAD. Without it no check passes and no later round records; `Frozen at` or `Already frozen at` means the judge is frozen; any other reply escalates (`resume_step="review"`). Then call `sdlc_iterate_round(<N>, "<the Review document: path>")` — `tokens_used=` only if you passed `token_counts=True` at the gate, and then at every round: the run's total so far, weighted as in step 2, never an estimate; otherwise omit it and the tool counts the transcripts, its `tokens:` line naming the count and source — and act on its first line, which names the verdict and the next step:

- `continue` → step 7, or, when its line names the approved control round, the **Control round** below first;
- `control` → step 7: remediate its `Gating:` line; with none, go straight to its review (item 4);
- `confirm` → step 8;
- `clean` → step 9;
- `stop: <condition>` → the run is escalated; go to step 10.

After a verdict you MAY call `sdlc_review_overview(pr_number=<PR>, review=<review #>)` and give the user its `Overview:` path; an `Overview not rendered:` reply is noted, never escalated.

**Control round.** When the `continue` names the approved control round, run it before any remediation: `sdlc_review(pr_number=<PR>, verify=<review #>, iterate=True)` with round 1's roles and the same `Reviewers per role`, over the same HEAD, then `sdlc_iterate_round(<N>, "<its path>", control=True)`. It is recorded but not counted; act on its `control` line as above. A new finding it raises is attributed as usual — with no commit since the previous head it is `latent` when it held there, `baseline` for an omission or issue-level finding — and gates by the ordinary rules from the next round on; its `Noise floor:` line goes in the summary.

Carry every `Note:` and `Recall:` line into the summary — among them, that the token cap is not being enforced. Every stop condition that reads findings skips `latent` ones; `max-rounds`, `stall-rounds` and `budget` count rounds, closures and time whatever the origins.

### 7. Remediation rounds

Repeat until the round tool returns something other than `continue`:

0. **Revert.** If the verdict printed `Revert:` lines — a remediation caused a regression and its finding is still open, or the open count fell while a blocking regression appeared in another subsystem (the balloon guard) — call `sdlc_iterate_revert(<N>)` first. A revert-on-regression finding still gates, so step 1 retries it (`sdlc_implement` lists it under `Reverted remediations:`); a balloon-reverted finding had closed, and is retried once the next review restores it.
1. **Remediate.** Call `sdlc_implement(<PR>, iterate=True)` and execute `implement-feedback` inline; if it returns any other skill, no review document was found: escalate with reason `unexpected-skill`. Carry in the ids on the last verdict's `Gating:` line: it walks only those, applying each one's pre-selected remediation without a per-finding approval, and reports the other Tier 1/2 findings as debt. Before each remediation it records a one-line hypothesis (`sdlc_iterate_record(event="hypothesis")`), and before each commit, with the files staged, runs `sdlc_iterate_churn`: `PASS` or `ADMIT` → commit; `ESCALATE` → step 10, committing nothing and leaving the patch staged. It commits each as its own commit — a `fixup!`, or a new commit for an omission — with a `Remediates: <id>` trailer (and, for a `defect` not carrying `**Confirmed by user:**`, its `Pin:` line). **After each commit, call `sdlc_iterate_check(<N>, "<sha>")`.** `PASS` → the next finding. `ESCALATE` → the run is escalated: go to step 10 without committing anything further.
2. **Commit the rest.** If anything is left uncommitted, stage it and call `sdlc_iterate_churn(<N>, "<id>")` for each finding it remediates (`ESCALATE` → step 10); then call `sdlc_commit(iterate=True)`, and check each commit it makes the same way.
3. **Push** if the policy is `each-round` (step 5).
4. **Review.** Confirm the tree is clean (the Invariants' test), then call `sdlc_review(pr_number=<PR>, verify=<review #>, iterate=True)` with the roles the previous round used, and execute it inline.
5. **Decide.** Call `sdlc_iterate_round(<N>, "<the new round's path>")` (`tokens_used` as in step 6) and act on its first line as in step 6. It first checks any commit since the freeze that `sdlc_iterate_check` did not see; `ESCALATE` → step 10. `Remaining debt:` lists advisories that stopped gating after `advisory-gates-for-rounds`; carry them into the summary.

The round tool enforces the caps: `max-rounds`; `regression-trip` (regressions ≥ `max(regression-floor, regression-budget × closed)` two rounds running); `displaced-problem` (a regression of its remediated finding's nature at a new reference); `max-attempts-per-finding`; `stall-rounds` (no finding **closed** in that many rounds — a rejection is not progress; with a noise floor, only a pin close or more closures than its `close` flips count); `advisory-gates-for-rounds`; and the `budget`. Do not second-guess a `stop`, and do not start another round to get under a cap.

### 8. Batched confirmation

The round tool returned `confirm`: nothing gates, but the `## Pending confirmation` ledger holds entries, or findings left the predicate on something other than a pin, or a deferral is open. Present every `Confirm:` line together, in **one** message: for each, the id, what happened (`close`, `reject`, `re-tier`, `escalated`, `deferred`) and the evidence from the round document; a `control round` removal was made on unchanged code — say so. Ask the user to confirm or decline each; in the same message, put the `deferred` ones in a block of their own: each is a defect its artifact did not show, even after a repair. Show every run (and the reason, for `no corrected artifact`) and ask **"Is this defect real?"**: yes is `confirmed` (it gates again), no is `declined` (rejected).

Record the answers with `sdlc_iterate_record(<N>, event="confirm", confirmed=[…], declined=[…])`, naming every id; an incomplete answer is refused, as is a second or one to a round that is not `confirm`:

- `clean` → step 9. Only step 9's `finish` ends the run.
- `continue` (something declined, or a deferral answered) → run one more round (step 7, item 4); the endpoint passes the answers to its consolidator as `Confirmation answers:`. Then decide as usual.

### 9. Finalize pass

Run once, on a clean ending (or a resumed run the user chose to end). In order:

1. **Strip residue** the loop left: narration comments ("now we…", "fixed per review"), debug output, dead scaffolding, unused helpers introduced by this run. Commit each removal as a `fixup!` of the commit that introduced it, and check it with `sdlc_iterate_check`. Then call `sdlc_iterate_lint(<N>)` and strip each hit that is loop residue (narration, a review reference, an artifact path, an id in prose or a message) the same way; a hit that is legitimate content of the change stays, for `finish` to escalate with the hits listed. A `commit <sha7>` hit is in a message: reword it with `git commit --allow-empty -m "amend! <its subject>" -m "<the reworded message, trailers kept>"`. Lint once more, and go on.
2. **The deferred autosquash.** Note `pre=$(git rev-parse HEAD)`, then run `GIT_SEQUENCE_EDITOR=: git rebase -i --autosquash $(git merge-base HEAD <default branch>)`; if it stops on a conflict, `git rebase --abort` and escalate (`resume_step="finalize"`). Then `git diff "$pre" HEAD` MUST print nothing, else `git reset --hard "$pre"` and escalate. Then, if the history still mixes kinds, regroup it by calling `sdlc_commit(iterate=True)` and executing its **finalize regroup** procedure — this is the finalize invocation, not a mid-loop commit. Then call `sdlc_iterate_lint(<N>)` again: reword a residue hit in a new message as in 9.1 and autosquash again under the same `pre` / conflict / `git diff "$pre" HEAD` guard; a legitimate hit stays for `finish`. Then `sdlc_iterate_record(<N>, event="finalize", base=<that merge-base>)`, which maps each remediation sha to the commit it folded into. These autosquashes and the regroup are the run's only history rewrites.
3. **Run the full test suite.** A failure escalates (`resume_step="finalize"`); do not push a failing head.
4. **Push**, only when 9.2's lint answered `no hits`, under `each-round` with `git push --force-with-lease`, then `sdlc_pr(<N>, iterate=True)`. Under `never`, push nothing. When a hit was left as legitimate, skip the push and `sdlc_pr` and go to `finish`, whose refusal escalates with the hits for the user (the resumed finalize pushes).

Then call `sdlc_iterate_record(<N>, event="finish", condition="clean")`, or the condition the user ended the run on. A `clean` finish is refused while the lint finds residue (escalate with reason `residue`, `resume_step="finalize"`); another condition is recorded, its `Residue:` block going in the summary.

### 10. Summary

The graph tool's auto-update, when configured, is off while the run runs. A `Graph refresh due:` reply asks for one refresh: run the graph tool's own update (for Understand-Anything, its `/understand` skill, from the repository top), then `sdlc_iterate_record(<N>, event="graph-refreshed")`. The refresh counts only once `knowledge-graph.json` itself is rewritten at HEAD; an update that writes only `meta.json` is not one. On a refusal, do not re-run the update: report the refresh still due, with the refusal's reason. If you cannot run it, do not record `graph-refreshed`.

End every run — clean, escalated or stopped — with a summary whose counts you never type: print `sdlc_iterate_summary(<N>, prose=…)`, your prose writing each count as its `{{token}}` — `{{rounds}}`, `{{closed}}`, `{{rejected}}`, `{{confirmed}}`, `{{declined}}`, `{{gating}}`, `{{advisory_debt}}`, `{{incidental}}`, `{{regressions}}`, `{{reverts}}`, `{{latent}}`, `{{strategy_right}}`, `{{strategy_wrong}}`, `{{execution_poor}}`, `{{condition}}`, `{{detail}}`, `{{per_round}}`, `{{auto_accepted}}` — and naming no round by number; omitting `prose` renders the default sentence set, used only after a second `invalid-prose`. If it answers `Summary not rendered:`, or refuses `invalid-prose` a second time, record no escalation: print the reply (after a second `invalid-prose`, the default rendering, `prose` omitted, noting the refusal), state no count, and stop. The summary:

- **names the condition that ended the loop** first: `clean`, or the escalation's reason (`frozen-judge`, `scope`, `max-rounds`, `regression-trip`, `displaced-problem`, `max-attempts-per-finding`, `stall-rounds`, `budget`, `stage-attempts`, `churn`, `revert-failed`, `no-alternative`, `no remediation`, `unexpected-skill`, `residue`, `auto-accept-unrecorded`, …) with its detail, `{{detail}}`;
- gives the rounds run, the findings closed and rejected, what the batched confirmation settled, and what remains: gating findings, advisory debt, and incidental deferrals; then, apart, each deferral any round recorded (the ledger rounds' `deferred` lists) with the user's answer from the batched confirmation, or unanswered if the run ended before one;
- gives the attribution as `{{per_round}}`, rendered from the ledger (`.sdlc/reviews/issue-#<N>/review-<#>/iterate.json`): per round the regressions and reverts, the remediations that were strategy-right, strategy-wrong or execution-poor, and the latent findings — recall, not progress — with the round's ledger `noise` mark (`within noise` or `above noise`; nothing where it is `null`), the control round that measured the ledger's `noise_floor`, and each round's `models`, with any note that a reviewer ran on another model;
- on a hands-off run, lists every auto-accepted decision as `{{auto_accepted}}` (rendered without ids);
- links the overview: call `sdlc_review_overview(pr_number=<PR>, review=<review #>)` for each review the run used and give each `Overview:` path, in `prose` or not, and print the rest of its reply verbatim after the rendered summary, outside `prose` — any `Overlay:` and `Note:` lines and the `Rounds:` header with every `- ` line under it (they are the tool's output, not typed counts; an `Overview not rendered:` reply is noted, not escalated);
- on a run that suppressed the graph's auto-update, says it was restored and whether the refresh was done or is still due;
- names the PR and the head; under `never`, gives the hand-off: `git push --force-with-lease` (the finalize pass rewrote the history the PR was opened from), then `sdlc_pr <N>`; before it writes the body, pass the body to `sdlc_iterate_lint(<N>, body=…)` and remove every hit, and take any loop count from `sdlc_iterate_summary(<N>, prose=…)` with no `{{condition}}`;
- on an ending other than `clean`, prints the `finish` reply's `Residue` block verbatim after the rendered summary, outside `prose`;
- on an escalation, says what the user must resolve and that `sdlc_iterate <N> --resume` continues the run; on `churn`, names the staged files: the user commits them with their `Remediates:` trailer to accept the patch, or discards them and moves the finding's `[x]`; on `residue`, lists the hits: the user strips them and resumes, or, if they are legitimate content, resumes and ends the run with `condition="ended-by-user"`; the agent never strips a legitimate hit to reach `clean`;
- says, on a clean ending: if you reject this result, the rules failed, not the code — the gating rules, a role, or a guide let it through. File a follow-up against the rule, role or guide rather than re-running the loop, which would converge on the same result.
