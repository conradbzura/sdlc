"""Budget the tool returns and skill prompts, and verify the rationale split holds.

Every tool return is a cost paid per call rather than per release, and past
50,000 characters a client saves it to a file instead of reading it inline,
so each return — a review phase, a stage skill with its directives, a
findings fetch — is held under `RETURN_LIMIT` in characters, directives
included. The review skill is disclosed in phases, each budgeted per return;
every other skill is returned whole and also carries a per-skill drift
budget. `review.md` grew 2.95x in a single PR by a mechanism that repeats: a
rule is missed mid-document, so the next pass promotes it into the
Invariants block, which lengthens the document for the rule after that.
These budgets exist to make that growth a deliberate, visible act rather
than an accumulation.

The limits are characters, the unit a client's result limit counts in, and
deterministic where tokens are not; roughly four to the token. The
rationale resource, read on demand rather than returned by a call, keeps a
byte budget on its file.
"""

from __future__ import annotations

import ast
import json
import re
from collections import Counter
from pathlib import Path

import pytest

from sdlc import pr_state, server
from sdlc.pr_state import parse_review_document
from sdlc.server import (
    review_phase,
    review_template,
    sdlc_commit,
    sdlc_implement,
    sdlc_issue,
    sdlc_pr,
    sdlc_review,
    sdlc_review_consolidate,
    sdlc_review_finalize,
    sdlc_review_findings,
    sdlc_review_register,
    sdlc_role,
    sdlc_test,
)
from server_helpers import current_repo, write_review_doc
from skill_text import ITERATE_BEGIN, ITERATE_END, _iterate_depths

pytestmark = pytest.mark.usefixtures("in_tmp_cwd")

ROOT = Path(__file__).resolve().parents[1]
SKILLS = ROOT / "src/sdlc/skills"
SKILL = SKILLS / "review.md"
RATIONALE = ROOT / "src/sdlc/review-rationale.md"
AGENTS = ROOT / "src/sdlc/AGENTS.md"
README = ROOT / "README.md"
SERVER = ROOT / "src/sdlc/server.py"

# The assembled prompt a fresh round pays. This is the number that matters:
# what a caller is charged, not what is on disk.
#
# Raised once, for the third severity tier (#36), which added protocol rather
# than rationale: a classification step in the reviewer brief, a relevance
# rule and a third gated removal path in step 8, a third list at step 9's
# gate, and a tier section in the template. That is new required content, and
# compressing it to hold a number would have meant paraphrasing rules that
# have to be unambiguous. The guard is against *regrowth* — a justification
# promoted into the skill because a rule was missed mid-document — which is
# what the rationale resource exists to absorb. A raise is a deliberate,
# reviewable act; that is the whole point of the budget, not a defect in it.
#
# Raised a second time, for the context/scope definitions. Worth recording
# what the two raises have cost together: #37 cut the assembled fresh prompt
# from 138,587 to 85,790 bytes, and the two features since have spent most of
# that back. That entry then said a third raise should be answered with an
# extraction pass rather than another number.
#
# Raised a third time anyway, for the review-2 pass-2 remediation, and the
# reasoning is recorded here rather than left to contradict the line above.
# The re-review budget is the one that moved; the fresh one did not, because
# the same pass REMOVED 2,233 bytes of re-review-only material that had been
# leaking into every fresh round. What pushed the re-review assembly over was
# not regrowth of the kind this guard exists to catch: it is the gate wording
# the pass's own findings required — a close gate restated over the reviewers
# that judged a finding rather than over glob coverage, a STOP that step 9
# never carried, and routing defined over every role recorded on a finding
# instead of one. Those are rules, and rules belong in the skill; the
# rationale resource cannot absorb them. Two enumerations were collapsed into
# template pointers in the same pass to pay part of it back.
#
# The extraction pass that entry asks for is still the right answer to the
# NEXT raise. This one bought correctness in the approval gates, which is the
# thing the budget is protecting the agent's attention for.
#
# Lowered when the git layer was removed. Dropping repository resolution, the
# commit-branch worktree, staging and promotion, and the per-mutation commit
# walk took the fresh prompt from 99,431 to 75,840 and the re-review skill
# from 131,787 to 98,773. The budgets follow the measurement down rather than
# keeping the headroom, so the next feature has to pay for itself.
#
# Raised with the finding basis. The defect-close pin block learned to tell a
# failure from an error, to run a command artifact with no files, and to
# require a command that imports the extracted tree rather than an editable
# install; the brief labels each guide with its URI and asks for a defect's
# failing output. Those are rules the closure-by-pin criterion needs, the
# brief cannot be fenced, and the explanation already moved to §R16, so the
# fresh prompt gains about 0.1 KB and the re-review skill about 1.4 KB.
#
# Raised with the finding facets: 83,000 (measured 82,841) and 106,500
# (measured 106,290). Every round's consolidator writes a subsystem and a
# nature on each finding, so step 8's facets bullet and the template's
# field lines and Nature legend apply in every mode and cannot be fenced;
# the legend is the closed taxonomy itself, which the consolidator must see
# to assign from it.
#
# Raised to 83,500 (measured 83,382) and 107,000 (measured 106,831) when the
# facets bullet said what to do on a `Facets not resolved:` refusal, with no
# `Review metadata:` directive, and for a finding whose reference moved to
# another file: rules for the facets every round writes, so unfenceable.
#
# Re-review raised to 107,100 (measured 107,014) when the pin command's
# environment rule named the test runner's group and `python -m`: `uv run`
# falls back to a runner on `PATH` when the runner is outside the groups it
# syncs, so the corrected rule and the phase-2 example carrying it are
# closure-path text every re-review needs.
#
# Replaced by per-return character budgets when the review was disclosed in
# phases (#53). No call returns the whole skill any more: `sdlc_review`
# returns the dispatch phase, and `sdlc_review_consolidate` and
# `sdlc_review_finalize` return the other two. What a caller pays is one
# return, and the number that matters for a return is the 50,000
# characters past which Claude Code saves a tool result to a file and hands
# the agent a path instead. Every return fits that limit, a `--verify`
# dispatch included: the re-review dispatch protocol and the seeded
# enumeration arrive with `sdlc_review_register`, so no phase has a budget
# of its own above it.
RETURN_LIMIT = 50_000

# The rationale's own size. This REPLACES a combined skill-plus-rationale cap,
# and the replacement is a real loosening, so here is the argument for it.
#
# The combined cap existed to stop the split becoming licence to write more
# prose overall. It treated the two files as fungible, and they are not: the
# skill is paid on every call, the rationale only when an agent fetches it.
# Adding a paragraph to the skill costs every pass of every chain; adding one
# here costs nothing until something goes wrong. Three features in, the
# combined cap was firing on rationale growth — which is the behaviour the
# split exists to encourage — while the number that actually matters, the
# assembled prompt above, still had headroom.
#
# The discipline the combined cap was standing in for is kept where it bites:
# the fresh prompt is 3 KB under its budget, so the "extraction pass, not
# another number" rule still governs the skill. What is given up is a guard
# against the rationale becoming a dumping ground — and that is covered by
# `test_every_rationale_section_should_be_cited`, which already fails on a
# section nothing points at.
#
# Raised to 43,000 with the finding basis: §R16 took the pin block's
# explanation (failure against error, the editable-install trap, the
# tautological pin) so the skill would not have to.
#
# Raised to 43,700 (measured 43,682) when §R15.1 said why a re-review no
# longer receives the outline: the reason sits here so the skill's register
# phase need only name what the enumeration carries.
RATIONALE_BUDGET = 43_700

# The `iterate` skill, returned by `sdlc_iterate` and held in the main
# thread's context for the whole loop, alongside every stage skill the loop
# calls inline. That residency is why it has a budget of its own, tighter
# than the common one for the other skills: it is paid once per run but read
# against everything the run accumulates.
#
# Raised to 17,500 (measured 17,105) when the skill gained the testing
# strategy and existing-branch gate terms, the `unexpected-skill` reason, the
# escalate-by-exclusion rule, the role tools for round 1, the user ending at
# a resume and the `never` hand-off: every line of it is iterate-only, so
# none of it can be fenced away.
#
# Raised to 18,000 (measured 17,872) when the escalation rule gained its
# correctable-refusal and already-frozen cases, the remediation walk its
# gating-only scope and omission commits, and the autosquash its conflict
# escape: iterate-only text again, after tightening what it replaced.
#
# Raised to 19,800 (measured 19,329) for counterfactual attribution: the
# revert step, the hypothesis and churn calls, the origin-based stop
# conditions, the finalize sha mapping, their escalation reasons and the
# ledger in the summary. Iterate-only, so none of it can be fenced.
#
# Raised to 20,000 (measured 19,856) when the revert step said where each
# reverted finding is retried (the same step from the injected
# `Reverted remediations:` directive, or after the next review restores a
# balloon revert) and the caps list marked `displaced-problem` inactive.
#
# Raised to 20,300 (measured 20,184) for the knowledge-graph refresh at the
# run's exit: the graph tool's auto-update is suppressed during the run, and
# the one refresh it owes at exit, with the event that records it, is
# iterate-only text.
#
# Raised to 20,600 (measured 20,497) for the refresh's example action and
# fallback, the summary line reporting it, and the escalation exception for a
# refused `graph-refreshed`: iterate-only text the review of the facets asked for.
#
# Raised to 21,100 (measured 20,955) for the invariant setting aside a graph
# update a hook asks for mid-loop, and step 10's rule that a metadata-only
# update is not a refresh: iterate-only text.
#
# Raised to 21,700 (measured 21,594) when the escalation rule listed the
# `Refused (<code>)` codes a stage or iterate tool may return, which are
# retried rather than escalated, and the `unexpected-skill` rule said a skill
# is told apart by its title, since the review now returns one phase of
# three: iterate-only text that replaces the argument-refusal shapes it
# listed before.
#
# Raised to 22,000 (measured 21,878) when step 8 put the deferral question
# (show both artifact runs; confirmed gates again, declined is rejected; an
# answered deferral continues) and step 10 listed deferrals apart from
# advisory debt and incidental deferrals: iterate-only text, so unfenceable.
# Raised to 22,200 (measured 22,128) when step 8 kept the deferrals in the one
# message and named an open deferral as a cause of confirm, and step 10 named
# the ledger as the deferrals' source.
#
# Raised to 23,250 (measured 23,152) for the control round: the gate's
# offer, step 6's control-round paragraph, the noise-calibrated stall rule,
# step 10's noise marks and the `not-a-control-round` escalation — iterate-only
# text, so unfenceable.
# Raised to 23,900 (measured 23,786) when step 6's verdict map gained the
# control round's entries, the gate stated the control round's cost, step 1
# covered resuming into it, and the attribution and refusal wording followed
# the code — iterate-only text, so unfenceable.
# Raised to 24,250 (measured 24,116) when the control verdict said to
# remediate its `Gating:` line, the resume and escalation named the recovery
# from `not-a-control-round`, step 8 labelled a control round's removals and
# step 10 reported the recorded noise marks — iterate-only text, so unfenceable.
# Raised to 24,450 (measured 24,377) when the gate and the resume passed the
# Claude Code session id and the budget, step 6 and step 7 said the server
# counts tokens from the transcripts with its weights — iterate-only text,
# so unfenceable.
# Raised to 24,850 (measured 24,819) when the resume said when to record
# the session and that it needs no approval, how to resolve a stop for an
# unavailable token count, and step 6 tied a reported count to
# `token_counts=True` and its weighting — iterate-only text, so unfenceable.
# Raised to 25,100 (measured 25,066) when the resume's session recording
# became unconditional, the unavailable-count remedy branched on whether a
# session is recorded or its transcript is lost, the resume directives named
# the `Session:` line, and the gate-refusal carve-out covered step 1.
# Raised to 25,700 (measured 25,657) when the gate offered the reviewer and
# remediator models, stated the session's model and that the remediator is
# recorded, not enforced, and the summary named each round's models —
# iterate-only text in an iterate-only skill, so unfenceable. Raised to
# 25,800 (measured 25,800) when step 2 said what to do with a gate `Note:`
# that names another session model than the plan stated. Raised to 26,100
# (measured 26,043) when step 2 ended the run on a no to that question and
# step 1 said when a resume's remediator `Note:` needs the user. Raised to
# 26,550 (measured 26,534) when the finalize pass called the residue lint,
# the finish named its refusal, and the summary printed its counts from
# `sdlc_iterate_summary`, and to 26,700 (measured 26,689) when the
# escalation rules named the lint's hit listing a success shape and step 9.1
# said a hit in a commit message is reworded, not fixed up — iterate-only
# text, so unfenceable. Raised to 27,750 (measured 27,729) when step 9.1
# stripped only residue hits with a non-interactive amend! command, step 9.2
# linted the regrouped messages before the push, and step 10 listed the
# summary's tokens, rendered the per-round attribution and the detail, and
# said what to do when the summary cannot be rendered — iterate-only text.
# Raised to 28,800 (measured 28,756) when step 9.4 held the push for a clean
# lint, step 9.2 guarded its second autosquash, the residue escalation was
# named and settled, step 10 printed the finish's Residue block, linted the
# `never` hand-off's description, and the Escalation section excepted an
# unrenderable summary — iterate-only text.
# 29,250 (measured 29,238) since step 10 links the findings overview; 29,300
# (measured 29,298) since step 6 permits rendering it after each verdict and
# step 10 prints its `Note:` lines; 29,400 (measured 29,392) since step 10
# names every line of the overview's reply it prints; 29,550 (measured
# 29,526) since the Escalation section names the `flat-layout` refusal a
# target directory still holding flat-layout reviews returns; 32,750
# (measured 32,731) since the Hands-off mode section, the gate's overrides
# and hands-off items, and step 10's `{{auto_accepted}}`.
ITERATE_SKILL_BUDGET = 32_750

# The share of a full render that the disclosed block may cost. The review
# document outgrew the skill without anyone measuring it — 108,405 bytes for
# 55 findings, against a 102,452-byte fresh prompt — because nothing budgeted
# the one artifact that grows with every pass of every chain.
DISCLOSURE_SHARE = 0.60

REMEDY = (
    "Design rationale belongs in src/sdlc/review-rationale.md "
    "(`sdlc://review-rationale`), not in the skill."
)


@pytest.mark.asyncio
async def test_sdlc_review_should_stay_within_the_fresh_prompt_budget():
    """Test a fresh round's dispatch return stays inside the return limit.

    Given:
        A fresh paths-mode review, which returns the dispatch phase and its
        directives.
    When:
        The prompt is assembled.
    Then:
        It should fit the budget. A fresh round pays this before the diff or
        any file contents arrive, on every pass of every chain.
    """
    # Act
    prompt = await sdlc_review(paths=["src/sdlc/server.py"])

    # Assert
    assert len(prompt) <= RETURN_LIMIT, (
        f"fresh review prompt is {len(prompt) - RETURN_LIMIT} characters over "
        f"the {RETURN_LIMIT}-character return limit. {REMEDY}"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("iterate", [False, True], ids=["ordinary", "iterate"])
@pytest.mark.parametrize("mode", ["pr", "paths"])
async def test_every_rereview_phase_should_stay_within_the_return_limit(mode, iterate):
    """Test each phase a re-review returns stays inside the return limit.

    Given:
        The re-review assembly of each phase, the template with the last
        (the `sdlc://review-template` resource, whose iterate fields make it
        an upper bound on an ordinary round's).
    When:
        Its size is measured.
    Then:
        Every phase should fit the return limit, the dispatch and register
        phases included, leaving room for their directives and the seeded
        enumeration, which the per-return test measures. The skill is paid
        on every call.
    """
    # Act
    sizes = {
        phase: len(review_phase(phase, rereview=True, iterate=iterate, mode=mode))
        for phase in ("dispatch", "register", "consolidate", "finalize")
    }
    sizes["finalize"] += len(await review_template())

    # Assert
    for name, size in sizes.items():
        assert size <= RETURN_LIMIT, (
            f"the re-review {name} phase is {size - RETURN_LIMIT} characters over "
            f"the return limit. {REMEDY}"
        )


def test_the_rationale_should_stay_within_its_budget():
    """Test the rationale stays inside its own budget.

    Given:
        The rationale resource.
    When:
        Its size is measured.
    Then:
        It should fit its budget. It is read on demand, so this is a one-off
        cost rather than a per-call one.
    """
    # Act
    rationale = RATIONALE.stat().st_size

    # Assert
    assert rationale <= RATIONALE_BUDGET, (
        f"the rationale is {rationale - RATIONALE_BUDGET} bytes over its "
        "budget. It is read on demand, so this is a one-off cost rather than "
        "a per-call one — but a document this size is one nobody finishes. "
        "Consider the templated `sdlc://review-rationale/{topic}` split."
    )


# Content belonging to the re-review protocol alone. A fresh round has no
# seeded findings and no prior pass, so each of these describes a state it can
# never reach. Every entry is also asserted PRESENT in the re-review assembly,
# so the list cannot rot into strings that match nothing and pass vacuously —
# which is how the six-literal sample this replaced went green while a whole
# re-review-only protocol leaked into a fresh round.
REREVIEW_ONLY = (
    "MUST build step 9's consolidated document",
    "Phase 2 — reconcile",
    "Fold the seeded findings' dispositions",
    "Retired ids",
    "rediscovered",
    "disposition block",
    "The seeded document stays where it is, unchanged",
    "Every seeded finding carries (re-review)",
    "The seeded document is read, never written",
    "carried WITHOUT re-examination",
    "Every seeded finding carried",
)

# A line OPENING with the marker is a block only a re-review can act on — a
# paragraph, bullet or command block that inherits the label. An inline
# `**(re-review)**` clause inside a rule both modes need is a different thing
# and stays: fencing those would fragment rules that have to be read whole.
_OPENS_REREVIEW = re.compile(r"^\s*(?:[-*]|\d+\.)?\s*(?:—\s*)?\*\*\(re-review\)\*\*")

# Content BOTH assemblies need. A fence that swallows one of these DELETES it
# from the fresh prompt, and no absence check can see a deletion — which is
# why this list exists alongside the one above rather than instead of it.
MODE_INDEPENDENT = (
    "**(paths mode):**",
    'mkdir -p "$(dirname "<Review document>")"',
    "refusing to overwrite it",
    'cat > "$meta" <<EOF',
    "Nothing is committed, and no earlier round is touched",
)


# A line that opens a new block element, so a line break before it is Markdown
# structure rather than a wrap. `*Why:` is this repository's rationale-pointer
# idiom, which always follows the sentence it annotates as its own block.
_BLOCK_START = re.compile(r"^(\||#|>|<!--|\*Why:|([-*+]|\d+\.)\s)")


def _wrapped_paragraphs(text: str) -> list[list[tuple[int, str]]]:
    """Return runs of consecutive prose lines that look hard-wrapped."""
    runs: list[list[tuple[int, str]]] = []
    current: list[tuple[int, str]] = []
    in_fence = in_frontmatter = False
    for number, line in enumerate(text.splitlines(), 1):
        if number == 1 and line.strip() == "---":
            in_frontmatter = True
            continue
        if in_frontmatter:
            in_frontmatter = line.strip() != "---"
            continue
        if re.match(r"^\s*(`{3,}|~{3,})", line):
            in_fence = not in_fence
            current = []
            continue
        stripped = line.strip()
        if in_fence or not stripped or _BLOCK_START.match(stripped):
            if len(current) > 1:
                runs.append(current)
            current = []
            continue
        current.append((number, line))
    if len(current) > 1:
        runs.append(current)
    # A run is a wrap only if every line but the last stopped short of the
    # width a deliberate long line would have run past.
    return [r for r in runs if all(len(l) < 100 for _, l in r[:-1])]


@pytest.mark.parametrize(
    "document",
    sorted((ROOT / "src/sdlc").rglob("*.md")),
    ids=lambda p: str(p.relative_to(ROOT)),
)
def test_bundled_markdown_should_never_hard_wrap_prose(document):
    """Test no bundled document wraps a paragraph at a fixed column.

    Given:
        The Markdown style guide's only MUST NOT: prose is never arbitrarily
        hard-wrapped, and each block-level element is a single long line.
    When:
        Every bundled document is scanned outside fences and frontmatter.
    Then:
        No run of consecutive prose lines should look wrapped. The convention
        is load-bearing here beyond the rule: this suite and the skill tests
        assert on block-level elements by line, so a wrapped paragraph
        silently breaks the assertions that read them.
    """
    # Act
    runs = _wrapped_paragraphs(document.read_text())

    # Assert
    assert not runs, "\n".join(
        f"{document.name}:{r[0][0]}-{r[-1][0]} looks hard-wrapped: {r[0][1][:70]!r}"
        for r in runs
    )


def test_the_rereview_fences_should_be_balanced_and_flat():
    """Test the mode fences are well formed and the assemblies nest.

    Given:
        The review skill, whose re-review spans are fenced with paired HTML
        comments.
    When:
        Both assemblies are built.
    Then:
        Fences should be balanced and non-nested, neither assembly should
        emit a marker, and the fresh assembly should be the re-review one
        with whole spans removed — every fresh line present, in order. An
        unbalanced fence would silently delete the rest of the document from
        a fresh round.
    """
    # Arrange
    raw = SKILL.read_text()
    depth = 0
    for line in raw.splitlines():
        marker = line.strip()
        if marker == "<!-- rereview:begin -->":
            depth += 1
            assert depth == 1, "re-review fences must not nest"
        elif marker == "<!-- rereview:end -->":
            depth -= 1
            assert depth >= 0, "re-review fence closed before it opened"

    # Act
    fresh = review_phase(None, rereview=False)
    rereview = review_phase(None, rereview=True)

    # Assert
    assert depth == 0, "a re-review fence was opened and never closed"
    assert "<!-- rereview:" not in fresh
    assert "<!-- rereview:" not in rereview
    assert len(fresh) < len(rereview)
    remaining = iter(rereview.splitlines())
    for line in fresh.splitlines():
        assert line in remaining, (
            f"fresh assembly line is not in the re-review assembly, in order: "
            f"{line!r}. The two must differ only by whole fenced spans."
        )


def test_the_fresh_assembly_should_carry_no_rereview_protocol():
    """Test a fresh round is not handed instructions it cannot act on.

    Given:
        Both assemblies.
    When:
        They are searched for the re-review protocol.
    Then:
        None of it should reach the fresh assembly, and all of it should be
        in the re-review one. A fresh round has no seeded findings, so a
        disposition rule or a ledger instruction is not merely wasted
        context — it describes a state the run can never reach.
    """
    # Act
    fresh = review_phase(None, rereview=False)
    rereview = review_phase(None, rereview=True)

    # Assert
    for protocol in REREVIEW_ONLY:
        assert protocol in rereview, (
            f"{protocol!r} is in neither assembly, so the check below is "
            "vacuous. Update the list to track the skill."
        )
        assert protocol not in fresh, protocol
    for line in fresh.splitlines():
        assert not _OPENS_REREVIEW.match(line), (
            f"a re-review-only block reached the fresh assembly: {line[:120]!r}. "
            "A fence is enclosing the label rather than the material it governs."
        )


# Content belonging to iterate mode alone: the `sdlc_iterate` loop's rules,
# which no ordinary `sdlc_review` — fresh or re-review — can act on, and which
# must never reach a phase-1 brief built from an ordinary assembly. Each entry
# is asserted PRESENT in an iterate assembly too, so the list cannot rot.
ITERATE_ONLY = (
    "Execute every other `defect` artifact against HEAD's committed files",
    "`judgement` findings never gate",
    "Advisory findings gate only on a `defect` or `criterion` basis",
    "origin is `latent`",
    "Nothing stops for the user mid-loop",
    "The run MUST NOT report clean while the section holds an entry",
    "Do not STOP: record every entry of the three lists",
    "(iterate)",
)

# Basis rules every review needs, iterate or not. A fence that swallowed one
# would delete it from the ordinary assemblies, where no absence check sees it.
BASIS_RULES_EVERY_MODE = (
    "**Record each finding's basis**",
    "**Verify each basis, then gate by it**",
    "MUST be **escalated**",
    "list every finding carrying an `**Escalated:**` line",
)


def test_the_iterate_fences_should_be_balanced():
    """Test every iterate span closes, and closes after it opens.

    Given:
        The review skill, whose iterate-only spans are fenced with paired
        HTML comments that may sit inside re-review spans.
    When:
        The iterate-fence depth is walked in document order.
    Then:
        The depth should never go negative and should end at zero, and the
        skill should carry at least one iterate span. An unclosed opener
        would silently delete the rest of every ordinary assembly.
    """
    # Arrange
    text = SKILL.read_text()

    # Act
    pairs = _iterate_depths(text)
    depths = [depth for _, depth in pairs]
    spans = sum(1 for line, _ in pairs if line.strip() == ITERATE_BEGIN)

    # Assert
    assert min(depths) >= 0, "iterate fence closed before it opened"
    assert depths[-1] == 0, "an iterate fence was opened and never closed"
    assert spans > 0, "the skill carries no iterate span"


@pytest.mark.parametrize("rereview", [False, True])
def test_the_ordinary_assemblies_should_carry_no_iterate_rule(rereview):
    """Test an ordinary review is not handed the loop's rules.

    Given:
        The fresh and re-review assemblies.
    When:
        They are searched for the iterate-only rules and the fence markers.
    Then:
        No iterate rule and no iterate fence marker should survive in either.
    """
    # Act
    ordinary = review_phase(None, rereview=rereview)

    # Assert
    for rule in ITERATE_ONLY:
        assert rule not in ordinary, rule
    assert ITERATE_BEGIN not in ordinary
    assert ITERATE_END not in ordinary


@pytest.mark.parametrize(
    ("rereview", "rule"),
    [
        (rereview, rule)
        for rereview in (False, True)
        for rule in ITERATE_ONLY
        # Step 9's gate is itself re-review-only, so its iterate variant is
        # nested inside a re-review span and absent from a fresh assembly.
        if rereview or not rule.startswith("Do not STOP")
    ],
)
def test_the_iterate_assemblies_should_carry_every_iterate_rule(rereview, rule):
    """Test the iterate-only list tracks the skill, so its absence check bites.

    Given:
        An iterate-only rule, and the fresh or re-review iterate assembly
        that should carry it.
    When:
        The assembly is built.
    Then:
        It should contain the rule and no fence marker. A rule missing from
        both assemblies would make the ordinary-assembly check vacuous.
    """
    # Act
    iterate = review_phase(None, rereview=rereview, iterate=True)

    # Assert
    assert rule in iterate, (
        f"{rule!r} is not in the iterate assembly. Update the list to track "
        "the skill."
    )
    assert ITERATE_BEGIN not in iterate


@pytest.mark.parametrize(("rereview", "iterate"), [(False, False), (False, True), (True, False), (True, True)])
def test_every_assembly_should_carry_the_basis_rules(rereview, iterate):
    """Test no fence swallows a basis rule every review needs.

    Given:
        The four assemblies: fresh and re-review, each with and without
        iterate mode.
    When:
        The assembly is built.
    Then:
        It should carry every basis rule.
    """
    # Act
    text = review_phase(None, rereview=rereview, iterate=iterate)

    # Assert
    for rule in BASIS_RULES_EVERY_MODE:
        assert rule in text, rule


def _iterate_span_lines(text: str, rereview: bool) -> list[str]:
    """The lines inside an iterate fence that survive the re-review strip."""
    lines, rereview_depth = [], 0
    for line, depth in _iterate_depths(text):
        marker = line.strip()
        if marker in (ITERATE_BEGIN, ITERATE_END):
            continue
        if marker == "<!-- rereview:begin -->":
            rereview_depth += 1
        elif marker == "<!-- rereview:end -->":
            rereview_depth -= 1
        elif depth and (rereview or not rereview_depth):
            lines.append(line)
    return lines


@pytest.mark.parametrize("rereview", [False, True])
def test_each_ordinary_assembly_should_be_its_iterate_assembly_minus_whole_spans(
    rereview,
):
    """Test the iterate fences remove whole spans and nothing else.

    Given:
        An ordinary assembly, its iterate counterpart, and the lines the
        source's iterate fences enclose in that mode.
    When:
        Their lines are compared.
    Then:
        The lines the iterate assembly has and the ordinary one lacks should
        be exactly the enclosed lines, and every ordinary line should appear
        in the iterate assembly in the same order.
    """
    # Arrange
    spans = _iterate_span_lines(SKILL.read_text(), rereview=rereview)

    # Act
    ordinary = review_phase(None, rereview=rereview)
    iterate = review_phase(None, rereview=rereview, iterate=True)

    # Assert
    assert spans
    assert Counter(iterate.splitlines()) - Counter(ordinary.splitlines()) == Counter(spans)
    remaining = iter(iterate.splitlines())
    for line in ordinary.splitlines():
        assert line in remaining, (
            f"ordinary assembly line is not in the iterate assembly, in order: "
            f"{line!r}"
        )


def test_the_fresh_assembly_should_orphan_no_rationale_pointer():
    """Test no `*Why:` pointer survives the stripping of what it points at.

    Given:
        Both assemblies. A `*Why:` line is trigger-gated disclosure: it names
        an observable symptom and the block it sits under is what the symptom
        is about.
    When:
        Each pointer's preceding non-blank line is compared between them.
    Then:
        It should be the same line in both. A pointer whose subject block is
        fenced while the pointer is not lands in the fresh prompt attached to
        whatever happens to precede it — advice about a state that round
        cannot reach, filed under an unrelated instruction.

        This is a property rather than a list, so unlike `REREVIEW_ONLY` it
        cannot rot: a fence added anywhere is checked the moment it lands.
    """
    # Arrange
    fresh = review_phase(None, rereview=False).splitlines()
    rereview = review_phase(None, rereview=True).splitlines()

    def preceding(lines, index):
        cursor = index - 1
        while cursor >= 0 and not lines[cursor].strip():
            cursor -= 1
        return lines[cursor] if cursor >= 0 else ""

    # Stripped, not raw. A pointer under a list item is indented so it renders
    # as a block inside that item, and an unstripped `startswith` silently
    # drops every one of those from this check rather than failing — which
    # loses the coverage without anything going red.
    subjects = {}
    for index, line in enumerate(rereview):
        if line.strip().startswith("*Why:"):
            subjects.setdefault(line.strip(), []).append(
                preceding(rereview, index).strip()
            )

    # Act & assert
    for index, raw in enumerate(fresh):
        line = raw.strip()
        if not line.startswith("*Why:"):
            continue
        assert line in subjects, (
            f"a pointer is in the fresh assembly but not the re-review one, "
            f"which cannot happen unless the fences are unbalanced: {line[:90]!r}"
        )
        assert preceding(fresh, index).strip() in subjects[line], (
            f"orphaned rationale pointer in the fresh assembly: {line[:90]!r}\n"
            f"  it follows: {preceding(fresh, index).strip()[:90]!r}\n"
            f"  but in the re-review assembly it follows: "
            f"{subjects[line][0][:90]!r}\n"
            "The fence encloses the subject block but not the pointer."
        )


def test_the_fresh_assembly_should_define_every_marker_it_carries():
    """Test no `**(re-review)**` marker outlives its own definition.

    Given:
        The fresh assembly, and the two sentences in the source that say what
        the marker means.
    When:
        The assembly is searched for the marker.
    Then:
        Either no marker should survive, or the sentence defining it should
        survive with them. An inline marker is deliberately left unfenced —
        fencing it would fragment a rule both modes need — but that only works
        while the fresh prompt still says what the label means. One of the
        markers that leaked was on the approval-gate invariant, pointing at an
        invariant that had itself been fenced away.
    """
    # Act
    fresh = review_phase(None, rereview=False)

    # Assert
    if "**(re-review)**" in fresh:
        assert "applies only when the `Re-review` directive is present" in fresh, (
            f"the fresh assembly carries {fresh.count('**(re-review)**')} "
            "`**(re-review)**` marker(s) while every sentence defining the "
            "marker is fenced out of it. Either fence the clauses carrying "
            "the marker, or leave an unfenced gloss of what it means."
        )


def test_the_fresh_assembly_should_keep_every_mode_independent_block():
    """Test a fence has not swallowed a block a fresh round needs.

    Given:
        Both assemblies.
    When:
        They are searched for blocks neither mode can do without — the
        metadata heredoc, step 10's overwrite guard, and the paths-mode
        next-steps prompt.
    Then:
        Each should be present in both. A fence misplaced around a label
        rather than around the material it governs deletes these from the
        fresh prompt silently, and an absence check cannot detect a deletion.
    """
    # Act
    fresh = review_phase(None, rereview=False)
    rereview = review_phase(None, rereview=True)

    # Assert
    for block in MODE_INDEPENDENT:
        assert block in rereview, f"{block!r} is missing from the skill entirely"
        assert block in fresh, (
            f"{block!r} was stripped from the fresh assembly. A re-review "
            "fence is enclosing material that is not re-review-only."
        )


def _cited_anchors() -> set[str]:
    # A refusal's governing text reaches the agent exactly where it applies,
    # so a pointer there (the `verify-target` refusal's) leads to the
    # rationale as surely as one in the skill does.
    return set(re.findall(r"§(R\d+(?:\.\d+)?)", SKILL.read_text() + SERVER.read_text()))


def _rationale_sections() -> set[str]:
    return set(re.findall(r"^#{2,3} (R\d+(?:\.\d+)?)\b", RATIONALE.read_text(), re.M))


def test_every_cited_rationale_anchor_should_resolve():
    """Test no pointer in the skill names a section that does not exist.

    Given:
        The skill's `§R<n>` citations.
    When:
        They are resolved against the rationale's headings.
    Then:
        Every one should resolve. A pointer to a missing section sends an
        agent looking for reasoning that is not there, at the moment it has
        already decided something is wrong.
    """
    # Act & assert
    assert _cited_anchors(), "the skill cites no rationale sections at all"
    assert _cited_anchors() <= _rationale_sections(), (
        f"dangling: {sorted(_cited_anchors() - _rationale_sections())}"
    )


def test_every_rationale_section_should_be_cited():
    """Test the rationale does not become a write-only dumping ground.

    Given:
        The rationale's sections.
    When:
        They are checked against the citations in the skill and in the
        server's refusal texts.
    Then:
        Each should be cited by at least one pointer. Rationale nothing leads
        an agent to is rationale nobody reads, and this is the direction that
        rots quietly — a dangling pointer is noticed, an orphaned section is
        not.
    """
    # Act — a parent section is reached through any cited child, so `R8` counts
    # as cited when `R8.3` is.
    cited = _cited_anchors()
    reached = {a.split(".")[0] for a in cited} | cited
    orphans = sorted(_rationale_sections() - reached)

    # Assert
    assert not orphans, f"uncited rationale sections: {orphans}"


def test_rationale_pointers_should_be_conditional_rather_than_imperative():
    """Test a rationale pointer never reads like an instruction to obey.

    Given:
        Every mention of the rationale resource in the skill.
    When:
        Each is inspected.
    Then:
        All but the single Invariants introduction should be italic, lead with
        "Why:", and name an observable trigger. A guide is read
        unconditionally; rationale is read when a block misbehaves, and a
        pointer shaped like the guide idiom would put a resource fetch on the
        critical path of every run.
    """
    # Arrange
    mentions = [
        line for line in SKILL.read_text().splitlines()
        if "sdlc://review-rationale" in line
    ]

    # Act
    pointers = [m for m in mentions if "Passages below and in the steps cite" not in m]

    # Assert
    assert len(mentions) - len(pointers) == 1, "expected exactly one unconditional mention"
    for pointer in pointers:
        body = pointer.strip()
        # Inside a shell fence a pointer is a comment, where markdown italics
        # would be literal text; there it leads with "See" instead.
        in_fence = body.startswith("#")
        assert in_fence or "*Why:" in body, body
        assert "read it" in body or "See `sdlc://review-rationale`" in body, body
        assert any(t in body for t in (" if ", " before ", " when ")), body


def test_the_rationale_should_carry_no_rules():
    """Test no obligation can have been moved out of the skill.

    Given:
        The rationale document.
    When:
        Its lines are scanned for normative sentences.
    Then:
        None should open with an obligation. This is the safety property the
        whole split rests on: every rule either stays in the skill, where the
        existing contract tests assert it, or it would have to appear here as
        a normative sentence — which this forbids. A bare "MUST" substring
        check would be wrong, because the rationale legitimately QUOTES rules
        while explaining them.
    """
    # Arrange
    normative = re.compile(r"^(?:[-*]\s+)?\*{0,2}(MUST|SHALL|STOP|Do NOT)\b")

    # Act
    offenders = [
        line for line in RATIONALE.read_text().splitlines()
        if normative.match(line.strip())
    ]

    # Assert
    assert not offenders, f"rules found in the rationale: {offenders}"
    assert "**This document carries NO rules.**" in RATIONALE.read_text()


def _registered_resources() -> set[str]:
    """URIs registered with `@mcp.resource(<uri>)` in server.py."""
    tree = ast.parse(SERVER.read_text())
    found = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for d in node.decorator_list:
            if not isinstance(d, ast.Call):
                continue
            name = getattr(d.func, "attr", None) or getattr(d.func, "id", None)
            if name == "resource" and d.args and isinstance(d.args[0], ast.Constant):
                found.add(d.args[0].value)
    return found


async def _registered_tools() -> set[str]:
    """Names of the tools the server registers, narrowed to those `sdlc.server` defines."""
    return {
        t.name
        for t in await server.mcp.list_tools()
        if getattr(getattr(server, t.name, None), "__module__", None) == "sdlc.server"
    }


def test_every_registered_resource_should_be_documented():
    """Test AGENTS.md's resource table lists every registered resource.

    Given:
        The `@mcp.resource` registrations in server.py.
    When:
        They are checked against AGENTS.md, which calls itself the canonical
        source for pipeline behaviour and is served as a resource itself.
    Then:
        Each URI should appear in the table, so adding a resource without
        documenting it fails here rather than going unnoticed.

        This deliberately does NOT also run over README.md yet: the README
        documents templated URIs by concrete instance rather than by pattern,
        and it is missing `sdlc://config/default` — a finding recorded as
        incidental (it predates this branch), so it is deferred rather than
        fixed here. The tool check below DOES cover both documents, which is
        the half that matters: a tool a consumer is required to call.
    """
    # Arrange
    uris = _registered_resources()
    agents = AGENTS.read_text()

    # Act
    undocumented = sorted(u for u in uris if u not in agents)

    # Assert
    assert uris, "no resources found in server.py"
    assert not undocumented, f"undocumented resources: {undocumented}"


@pytest.mark.asyncio
@pytest.mark.parametrize("document", [AGENTS, README], ids=lambda p: p.name)
async def test_every_registered_tool_should_be_documented(document):
    """Test both user-facing documents list every registered tool.

    Given:
        The tools the server lists, narrowed to those `sdlc.server` defines.
    When:
        They are checked against AGENTS.md and README.md.
    Then:
        Each tool name should appear in both. A tool a consumer is REQUIRED
        to call is the one whose absence costs most, and that is exactly the
        one that shipped undocumented.
    """
    # Arrange
    tools = await _registered_tools()
    text = document.read_text()

    # Act
    undocumented = sorted(t for t in tools if f"`{t}`" not in text)

    # Assert
    assert tools, "the server lists no tools"
    assert not undocumented, f"undocumented in {document.name}: {undocumented}"


@pytest.mark.parametrize(
    ("skill", "budget"),
    [
        (p, ITERATE_SKILL_BUDGET if p.name == "iterate.md" else 26_000)
        for p in sorted(SKILLS.glob("*.md"))
        if p.name != "review.md"
    ],
    ids=lambda x: x.name if isinstance(x, Path) else x,
)
def test_other_skills_should_stay_within_their_budget(skill, budget):
    """Test no other skill drifts toward review.md's size.

    Given:
        Each bundled skill other than the review skill.
    When:
        Its length in characters is measured.
    Then:
        It should fit a common budget. review.md reached 7.7x the next
        largest skill before anyone measured; this is the measurement.
    """
    # Act
    size = len(skill.read_text())

    # Assert
    assert size <= budget, f"{skill.name} is {size - budget} characters over budget"


async def _stage_return(name, iterate, mocker, tmp_path):
    """Call the stage tool that returns skill ``name``, with its directives."""
    mocker.patch.object(pr_state, "resolve_repo", current_repo)
    if name == "issue":
        return await sdlc_issue(40)
    if name == "role":
        return await sdlc_role("architect")
    if name.startswith("implement"):
        routed = {
            "implement": None,
            "implement-continue": pr_state.PrContext(pr_number=45, head_ref="40-x", url="https://example/pr/45"),
        }.get(name)
        if name == "implement-feedback":
            path = write_review_doc(tmp_path, ".sdlc/reviews/issue-#40", 1)
            routed = pr_state.parse_review_document(path, issue_number=40, iteration=1)
        mocker.patch.object(pr_state, "dispatch", lambda number, repo=None, review=None: routed)
        return await sdlc_implement(number=40, iterate=iterate)
    if name == "test":
        return await sdlc_test(40, iterate=iterate)
    if name == "commit":
        return await sdlc_commit(iterate=iterate)
    return await sdlc_pr(40, iterate=iterate)


@pytest.mark.asyncio
@pytest.mark.parametrize("iterate", [False, True], ids=["ordinary", "iterate"])
@pytest.mark.parametrize(
    "name", ["issue", "role", "implement", "implement-continue", "implement-feedback", "test", "commit", "pr"]
)
async def test_every_stage_return_should_fit_the_return_limit(name, iterate, mocker, tmp_path):
    """Test each stage tool's whole return, directives included, fits the limit.

    Given:
        A stage tool, called ordinarily or as an iterate stage (the issue
        and role tools take no iterate flag, so both calls are the same).
    When:
        Its return is measured in characters.
    Then:
        It should be at most RETURN_LIMIT.
    """
    # Act
    result = await _stage_return(name, iterate, mocker, tmp_path)

    # Assert
    assert len(result) <= RETURN_LIMIT, f"the {name} return is {len(result) - RETURN_LIMIT} characters over. {REMEDY}"


def _synthetic_review_document(findings: int) -> str:
    """Build a review document with `findings` blocking findings."""
    blocks = []
    for n in range(1, findings + 1):
        blocks.append(
            f"### B{n} — A finding with a reasonably typical title **(BLOCKING)** "
            f"— general-purpose (1/1)\n"
            f"**Reference:** `src/sdlc/module_{n}.py:{n * 7}`\n\n"
            "**Issue:** " + ("Evidence prose that states the defect concretely. " * 12)
            + "\n\n**Remediation:**\n"
            "- [x] Do the recommended thing. *(Recommended — it is the fix.)*\n"
            "- [ ] Do the alternative thing.\n"
            "- [ ] Other: ________________________________________________\n\n"
            f"**Touched commit:** `abc{n:04d}`\n"
        )
    return (
        "# PR #1 — Round 1 Review\n\n**Pass 1** — "
        f"{findings} blocking, 0 advisory, 0 incidental open.\n\n"
        "---\n\n## Tier 1 — Blocking\n\n"
        + "\n---\n\n".join(blocks)
        + "\n## Tier 2 — Advisory\n\n## Cross-cutting decisions\n\nNone.\n"
    )


def test_the_disclosed_document_should_cost_a_fraction_of_the_full_render(tmp_path):
    """Test the review document is disclosed rather than dumped.

    Given:
        A fifty-finding review document, the size a chain reaches after a
        few passes.
    When:
        The block both endpoints inject is compared with the full render
        they used to inject.
    Then:
        It should cost a fraction of it while still naming every finding.
        This is the first budget on the review document, which outgrew the
        skill precisely because nothing measured it.
    """
    # Arrange
    path = tmp_path / "review-1.md"
    path.write_text(_synthetic_review_document(50))
    parsed = parse_review_document(path, issue_number=1, iteration=1)

    # Act
    disclosed = parsed.disclose()
    full = parsed.format()

    # Assert
    assert len(disclosed) <= DISCLOSURE_SHARE * len(full), (
        f"the disclosed block is {len(disclosed):,} bytes against a "
        f"{len(full):,}-byte full render — over the "
        f"{DISCLOSURE_SHARE:.0%} share. Finding bodies belong behind "
        "`sdlc_review_findings`, not in the injected block."
    )
    # And the enumeration is whole, which is what makes the elision safe.
    for n in range(1, 51):
        assert f"### B{n} —" in disclosed, n
    assert disclosed.count("body elided") == 50


# The seeded outline of the largest existing chain (#32's) was 47.5 KB; 200
# synthetic findings outline to 48.3 KB, so a `--verify` round seeded with
# them is at least as large as any the tool has been asked to serve.
LARGEST_CHAIN_FINDINGS = 200

# One `--verify` round's payload: its four returns, on the largest chain,
# PR mode, iterate, under three roles of three reviewers each, directives
# and the target-repo line included, every seeded finding recording all three
# roles so every reviewer is routed every id. Measured at 174,698 when the
# re-review protocol and the seeded enumeration moved into
# `sdlc_review_register`'s return. The per-return limit decides whether a
# client keeps a return in context; this is what one round costs in all.
VERIFY_ROUND_PAYLOAD_BUDGET = 176_000

# A five-round iterate run: a fresh round 1 and four `--verify` rounds, each
# seeded with 140 findings (a 33.8 KB outline, the size of #41's second
# review), under three roles of three reviewers each, every reviewer routed
# every seeded id. Every return of every phase is counted, directives and
# the target-repo line included. Measured at 837,818 characters when the
# review was disclosed in phases (#53). The total is not what phasing
# shrinks — each phase restates the invariants that govern it — so the
# budget exists to make its growth a visible act, as the per-skill budgets
# do; what phasing bought is that every return but a `--verify` dispatch
# lands in context inline.
FIVE_ROUND_FINDINGS = 140
FIVE_ROUND_PAYLOAD_BUDGET = 850_000

_ROLES = ["general-purpose", "aie", "python"]
_PER_ROLE = 3


def _seal(text: str, token: str) -> str:
    """Put the round token on the document's header line, as the template asks."""
    title, rest = text.split("\n", 1)
    return f"{title}\n\n**Round token:** `{token}`\n{rest}"


async def _run_round(mode: str, *, verify: int | None, iterate: bool, per_role: int = _PER_ROLE) -> list[str]:
    """Run one round through its four calls and return every return, in order.

    Every reviewer of every role is registered; on a re-review the server
    routes each seeded finding to every reviewer of the roles it records.
    """
    target = {"pr_number": 10} if mode == "pr" else {"paths": ["src/sdlc/server.py"]}
    dispatch = await sdlc_review(
        **target, roles=_ROLES, subagents=per_role, verify=verify, iterate=iterate
    )
    token = re.search(r"^Round token: ([0-9a-f]{16})$", dispatch, re.M).group(1)
    reviewers = [
        {"role": role, "reviewer": f"{role}-{n}"}
        for role in _ROLES
        for n in range(1, per_role + 1)
    ]
    register = await sdlc_review_register(token, reviewers)
    consolidate = await sdlc_review_consolidate(token)
    finalize = await sdlc_review_finalize(token)
    return [dispatch, register, consolidate, finalize]


def _review_dir(mode: str) -> Path:
    return Path(".sdlc/reviews") / ("issue-#7" if mode == "pr" else "server")


def _stub_gh(mocker) -> None:
    mocker.patch.object(pr_state, "closing_issue", lambda pr_number: 7)
    mocker.patch.object(pr_state, "resolve_repo", current_repo)


def _seed_largest_chain(mode: str) -> None:
    document = pr_state.round_path(_review_dir(mode), 1, 1)
    document.parent.mkdir(parents=True)
    document.write_text(_all_roles(_synthetic_review_document(LARGEST_CHAIN_FINDINGS)))


def _all_roles(document: str) -> str:
    """Attribute every finding to all three roles, so every reviewer is routed every id."""
    return document.replace("— general-purpose (1/1)", "— general-purpose (1/1), aie (1/1), python (1/1)")


@pytest.mark.asyncio
@pytest.mark.parametrize("per_role", [_PER_ROLE, 2 * _PER_ROLE], ids=["3-per-role", "6-per-role"])
@pytest.mark.parametrize("iterate", [False, True], ids=["ordinary", "iterate"])
@pytest.mark.parametrize("verify", [False, True], ids=["fresh", "verify"])
@pytest.mark.parametrize("mode", ["pr", "paths"])
async def test_every_review_return_should_fit_the_return_limit(mocker, mode, verify, iterate, per_role):
    """Test each call of a round returns less than a client saves to a file.

    Given:
        A round in each target mode, fresh or a `--verify` seeded with a
        document as large as the largest chain's, ordinary or iterate, under
        three roles of three or six reviewers each, directives included.
    When:
        The round is run through sdlc_review, sdlc_review_register,
        sdlc_review_consolidate and sdlc_review_finalize.
    Then:
        Every return should be at most 50,000 characters, the `--verify`
        dispatch included, and a re-review's register return should carry
        the whole seeded enumeration.
    """
    # Arrange
    _stub_gh(mocker)
    if verify:
        _seed_largest_chain(mode)

    # Act
    returns = await _run_round(mode, verify=1 if verify else None, iterate=iterate, per_role=per_role)

    # Assert
    for name, text in zip(("dispatch", "register", "consolidate", "finalize"), returns):
        assert len(text) <= RETURN_LIMIT, f"{name} is {len(text):,} characters. {REMEDY}"
    if verify:
        enumeration = returns[1][returns[1].index("Seeded findings ("):]
        assert all(f"- B{n} | blocking |" in enumeration for n in range(1, LARGEST_CHAIN_FINDINGS + 1))


@pytest.mark.asyncio
@pytest.mark.parametrize("iterate", [False, True], ids=["ordinary", "iterate"])
@pytest.mark.parametrize("findings", [FIVE_ROUND_FINDINGS, LARGEST_CHAIN_FINDINGS])
async def test_implement_with_a_large_review_should_fit_the_return_limit(mocker, findings, iterate):
    """Test the feedback walk-through's return fits the limit on a large review.

    Given:
        A review of 140 or 200 findings for issue 7, whose outline would
        carry `implement-feedback` past 50,000 characters.
    When:
        sdlc_implement(7, review=1) is called, ordinary or iterate.
    Then:
        The return should be at most 50,000 characters and should list
        every finding id the document holds in place of the outline.
    """
    # Arrange
    _stub_gh(mocker)
    document = pr_state.round_path(_review_dir("pr"), 1, 1)
    document.parent.mkdir(parents=True)
    document.write_text(_synthetic_review_document(findings))

    # Act
    result = await sdlc_implement(7, review=1, iterate=iterate)

    # Assert
    assert len(result) <= RETURN_LIMIT, f"sdlc_implement --review is {len(result):,} characters. {REMEDY}"
    assert "body elided" not in result
    assert all(f"  B{n}\tblocking\t`src/sdlc/module_{n}.py:{n * 7}`\t`abc{n:04d}`" in result for n in range(1, findings + 1))


@pytest.mark.asyncio
async def test_implement_with_a_small_review_should_carry_the_whole_outline(mocker):
    """Test the outline is kept whenever it fits.

    Given:
        A fifty-finding review for issue 7.
    When:
        sdlc_implement(7, review=1) is called.
    Then:
        The return should carry the outline, every body elided behind its
        marker, rather than the one-line enumeration.
    """
    # Arrange
    _stub_gh(mocker)
    document = pr_state.round_path(_review_dir("pr"), 1, 1)
    document.parent.mkdir(parents=True)
    document.write_text(_synthetic_review_document(50))

    # Act
    result = await sdlc_implement(7, review=1)

    # Assert
    assert len(result) <= RETURN_LIMIT
    assert result.count("body elided") == 50
    assert "\t`abc0001`" not in result


_RENDERED = re.compile(r"^  \d+\. \[\w+\] (\S+) — ", re.M)
_NOT_RENDERED = re.compile(r"^  Not rendered \(return limit\): .*sdlc_review_findings\('([^']+)', \[([^\]]*)\]\)", re.M)


@pytest.mark.asyncio
async def test_sdlc_review_findings_should_cut_a_fetch_past_the_return_limit_and_name_the_rest():
    """Test a whole chain's bodies can be fetched without a return passing the limit.

    Given:
        A 200-finding review document.
    When:
        sdlc_review_findings is called with every id, then with the ids each
        return's `Not rendered` line names, until a return names none.
    Then:
        Every return should be at most 50,000 characters, the first should
        be cut, and the returns together should render every id once, in
        order.
    """
    # Arrange
    directory = _review_dir("paths")
    directory.mkdir(parents=True)
    document = directory / "review-1.md"
    document.write_text(_synthetic_review_document(LARGEST_CHAIN_FINDINGS))
    ids = [f"B{n}" for n in range(1, LARGEST_CHAIN_FINDINGS + 1)]

    # Act
    returns, rendered, request = [], [], (str(document), ids)
    while request is not None and len(returns) <= LARGEST_CHAIN_FINDINGS:
        result = await sdlc_review_findings(*request)
        returns.append(result)
        rendered += _RENDERED.findall(result)
        rest = _NOT_RENDERED.search(result)
        request = (rest[1], re.findall(r'"([^"]+)"', rest[2])) if rest else None

    # Assert
    assert len(returns) > 1
    assert max(len(r) for r in returns) <= RETURN_LIMIT, f"a findings fetch is {max(len(r) for r in returns):,} characters. {REMEDY}"
    assert "cut at the return limit" in returns[0]
    assert rendered == ids


@pytest.mark.asyncio
async def test_sdlc_review_findings_should_return_a_fetch_that_fits_whole():
    """Test a batch under the limit is not cut.

    Given:
        A 200-finding review document.
    When:
        sdlc_review_findings is called with five ids.
    Then:
        It should render all five and carry no `Not rendered` line.
    """
    # Arrange
    directory = _review_dir("paths")
    directory.mkdir(parents=True)
    document = directory / "review-1.md"
    document.write_text(_synthetic_review_document(LARGEST_CHAIN_FINDINGS))

    # Act
    result = await sdlc_review_findings(str(document), ["B1", "B2", "B3", "B4", "B5"])

    # Assert
    assert result.startswith(f"Findings from {document.resolve()} (5 of 5 requested):")
    assert _RENDERED.findall(result) == ["B1", "B2", "B3", "B4", "B5"]
    assert "Not rendered" not in result


@pytest.mark.asyncio
async def test_a_verify_round_should_stay_within_its_payload_budget(mocker):
    """Test one `--verify` round's whole payload is budgeted.

    Given:
        A PR-mode iterate `--verify` round seeded with the largest chain,
        under three roles of three reviewers each.
    When:
        Its four returns are summed.
    Then:
        The total should fit the per-round payload budget.
    """
    # Arrange
    _stub_gh(mocker)
    _seed_largest_chain("pr")

    # Act
    total = sum(len(text) for text in await _run_round("pr", verify=1, iterate=True))

    # Assert
    assert total <= VERIFY_ROUND_PAYLOAD_BUDGET, (
        f"one --verify round receives {total:,} characters of review instructions, "
        f"{total - VERIFY_ROUND_PAYLOAD_BUDGET:,} over budget. {REMEDY}"
    )


@pytest.mark.asyncio
async def test_a_five_round_iterate_run_should_stay_within_its_payload_budget(mocker):
    """Test the review instructions a whole iterate run receives are budgeted.

    Given:
        A PR-mode iterate run: a fresh round 1, then four `--verify` rounds,
        each round written and sealed with its token before the next is
        dispatched, every seeded round holding 140 findings.
    When:
        Every return of every round is summed.
    Then:
        The total should fit the five-round payload budget, and each round
        after the first should have seeded from the round before it.
    """
    # Arrange
    _stub_gh(mocker)
    document = _all_roles(_synthetic_review_document(FIVE_ROUND_FINDINGS))
    total = 0
    documents = []

    # Act
    for round in range(1, 6):
        returns = await _run_round("pr", verify=None if round == 1 else 1, iterate=True)
        total += sum(len(text) for text in returns)
        token = re.search(r"^Round token: ([0-9a-f]{16})$", returns[0], re.M).group(1)
        written = re.search(r"^Review document: (.+)$", returns[-1], re.M).group(1)
        Path(written).write_text(_seal(document, token))
        Path(pr_state.metadata_path(written)).write_text(json.dumps({"round_token": token}))
        documents.append(Path(written).relative_to(_review_dir("pr")).as_posix())

    # Assert
    assert documents == [f"review-1/round-{round}.md" for round in range(1, 6)]
    assert total <= FIVE_ROUND_PAYLOAD_BUDGET, (
        f"a five-round iterate run receives {total:,} characters of review "
        f"instructions, {total - FIVE_ROUND_PAYLOAD_BUDGET:,} over budget. {REMEDY}"
    )
