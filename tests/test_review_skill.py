"""Assert the `review` skill document states what it is supposed to state.

The skill is an instruction document, so its text is its contract: a rule that
drifted, an enumeration that went stale, or a cross-reference that no longer
resolves is a defect an agent cannot discover by following it. These tests read
the markdown and the assembled prompts; none of them starts a subprocess, so
they run in the default suite. The blocks that execute against real git
repositories live in `tests/integration/test_review_skill.py`.
"""

from __future__ import annotations

import json
import re
import shlex
import string
import subprocess
import sys
from pathlib import Path

import pytest
from hypothesis import assume, given, settings
from hypothesis import strategies as st

from sdlc import pr_state
from sdlc.server import PHASES, review_phase, review_template
from skill_text import (
    AGENTS,
    RATIONALE,
    ITERATE_BEGIN,
    ITERATE_END,
    SKILL,
    _bash_blocks,
    _invariants,
    _iterate_depths,
    _line,
    _pin_block,
    _scope_section,
    _section,
    _skill_text,
    _step2,
    _step7,
    _step8,
    _step9,
)

TEMPLATE = Path(__file__).resolve().parents[1] / "src/sdlc/review-template.md"

# Phrasings that would DENY the gate exists, as opposed to describing when it
# does not fire. The distinction is the finding: a step that says "no approval
# gate" reads as permission to proceed.
_GATE_DENIALS = (
    "no approval gate",
    "absence of an approval gate",
    "without an approval gate",
)

# What makes such a sentence honest: it names the case in which the gate does
# not fire, rather than asserting the write is ungated outright.
_DENIAL_QUALIFIERS = (
    "fresh round",
    "exception",
    "per-finding approval gate",
    "two",
)


from sdlc.pr_state import render_findings

def test_rereview_brief_should_withhold_the_seeded_findings_from_phase_one():
    """Test the phase-1 dispatch carries no seeded-finding text.

    Given:
        The step-7 re-review dispatch protocol.
    When:
        Its phase-1 instruction is read.
    Then:
        It should withhold every seeded-finding slot and the disposition
        vocabulary, keep the `.sdlc/reviews/` prohibition, tell the reviewer a
        second turn follows, and defer the seeded set to a second message.
        The prohibition is on seeded CONTENT — operational scaffolding is
        explicitly allowed, because phase 2 needs the reviewer to still hold
        its phase-1 findings individually.
    """
    # Arrange
    section = _step7()

    # Act
    phase_one = section[section.index("1. **Phase 1"): section.index("2. Collect")]

    # Assert — no seeded content reaches phase 1
    assert "<the seeded findings" not in phase_one
    assert "<the Rejected in earlier passes ledger>" not in phase_one
    for vocabulary in ("**close**", "**reject**", "**carry**"):
        assert vocabulary not in phase_one
    # ...and the two things phase 1 must carry
    assert ".sdlc/reviews/" in phase_one
    assert "follow-up message" in phase_one
    assert "SendMessage" in section



def test_directive_placeholders_should_be_quoted_in_command_blocks():
    """Test every substituted path is quoted against shell globbing.

    Given:
        The skill's bash blocks, whose PR-mode paths always contain a `#`.
    When:
        Directive placeholders are located in them.
    Then:
        Each should sit inside double quotes, since an unquoted `issue-#33`
        path fails under zsh with extendedglob.
    """
    # Arrange
    placeholders = [
        "<Review document directory>",
        "<Review document>",
        "<Review metadata>",
    ]

    # Act
    unquoted = []
    for block in _bash_blocks(_skill_text()):
        for line in block.splitlines():
            for token in line.split():
                for placeholder in placeholders:
                    index = token.find(placeholder)
                    if index == -1:
                        continue
                    quoted = '"' in token[:index] or token[index + len(placeholder):].startswith('"')
                    if not quoted:
                        unquoted.append(token)

    # Assert
    assert unquoted == []



def test_rereview_should_reconcile_the_seeded_count_against_the_file():
    """Test a finding the parser dropped is detected rather than deleted.

    Given:
        Step 7's read-back.
    When:
        Its reconciliation instruction is read.
    Then:
        It should compare id SETS against the seeded enumeration's, computed
        the way the parser computes them — outside fences, inside the tiers — and stop on
        a mismatch. A raw heading count is fence-blind where the parser is
        not, so it reports a mismatch on a document that parsed perfectly.
    """
    # Arrange
    section = _step7()

    # Act & assert
    assert "`Seeded findings (<N>)` line states the count" in section
    assert "STOP and name the ids present in the file but missing" in section
    assert "id sets" in section
    assert "sdlc_review_findings(<the Seeded document path>, [])" in section
    assert not any(
        b.lstrip().startswith(("awk", "grep")) for b in _bash_blocks(section)
    ), "a hand-written scanner is back; call the parser instead"
    assert not any("from sdlc import" in b for b in _bash_blocks(section)), (
        "the enumeration is back on a shell-out. `uv run` resolves against the "
        "REVIEWED project's environment, where this package is not installed, "
        "so the step would be unrunnable everywhere but this repository. Prose "
        "NAMING the pattern is the prohibition and is expected here; an "
        "executable block carrying it is the defect."
    )



def test_the_reviewer_brief_should_be_one_unbroken_blockquote():
    """Test no pointer splits or contaminates the brief the reviewer receives.

    Given:
        The brief is a blockquote, copied wholesale into each reviewer's
        prompt, and the rationale must never be quoted into one.
    When:
        Every line between the brief's introduction and its closing bullet is
        read.
    Then:
        Each should be a quote line. A blank line followed by unquoted prose
        TERMINATES the blockquote — silently dropping every bullet below it,
        including the `.sdlc/reviews/` prohibition that phase-1 blindness
        rests on — and an unquoted line with no blank before it is absorbed
        INTO the preceding bullet, putting orchestrator-directed text in the
        reviewer's prompt.
    """
    # Arrange
    lines = _skill_text().splitlines()
    start = next(
        i for i, l in enumerate(lines) if "Each reviewer's brief MUST include:" in l
    )
    end = next(
        i
        for i, l in enumerate(lines)
        if "return your raw findings to the orchestrator" in l
    )

    # Act
    body = [l for l in lines[start + 1 : end + 1] if l.strip()]

    # Assert
    assert body, "the brief is empty"
    for line in body:
        assert line.startswith(">"), (
            f"non-quote line inside the reviewer brief: {line[:120]!r}"
        )
    assert any("Do NOT read anything under `.sdlc/reviews/`" in l for l in body)



def test_phase_one_brief_should_forbid_reading_review_artifacts():
    """Test phase-1 blindness is enforced, not merely asserted.

    Given:
        The reviewer brief, which otherwise permits reading any file.
    When:
        Its file-access rules are read.
    Then:
        It should prohibit `.sdlc/reviews/`, where the seeded document sits
        at a guessable path inside the tree under review.
    """
    # Arrange
    section = _step7()

    # Act & assert
    assert "Do NOT read anything under `.sdlc/reviews/`" in section
    assert "the phase-1 brief forbids reading `.sdlc/reviews/`" in section
    assert "phase 1 never saw the seeded set" not in _skill_text()



def test_reviewer_brief_should_not_assert_the_pr_head_unconditionally():
    """Test the brief does not claim a verification that may not have run.

    Given:
        Step 2 permits continuing past a `HEAD != headRefOid` mismatch.
    When:
        The brief's PR-head wording is read.
    Then:
        It should offer a verified and an unverified variant rather than
        asserting the checkout is at the PR head.
    """
    # Arrange
    section = _step7()

    # Act & assert
    assert "the orchestrator verified this in step 2" not in section
    assert "**(verified)**" in section
    assert "**(not verified)**" in section



def test_rejected_findings_should_be_recorded_in_a_ledger():
    """Test a rejection survives the pass that made it.

    Given:
        A rejected finding leaves the document, and phase 1 is blind.
    When:
        Step 8 and the template are read.
    Then:
        The rejection should be recorded in a ledger supplied to phase 2
        only, so a later pass cannot re-raise it as new unnoticed.
    """
    # Arrange
    template = TEMPLATE.read_text()

    # Act & assert
    assert "## Rejected in earlier passes" in template
    assert "Rejected in earlier passes" in _step8()
    assert "the Rejected in earlier passes ledger" in _step7()
    assert "NEVER to phase 1" in _step8()



def test_invariants_should_carry_the_mandatory_fetch():
    """Test the one mandatory fetch has an invariant and a verification.

    Given:
        The seeded block is an outline, so every finding body must be fetched
        with `sdlc_review_findings` before it is acted on.
    When:
        The Invariants block and step 9 are read.
    Then:
        The invariant should be stated where every other load-bearing MUST is
        stated, and step 9 should verify it against the dispositioned set.
        Stated only at its point of use, it was the sole load-bearing rule in
        this skill that nothing restated and nothing checked.
    """
    # Arrange
    invariants = _invariants()
    step9 = _section(_skill_text(), "### 9. Finalize the consolidated document")

    # Act & assert
    assert "sdlc_review_findings" in invariants
    assert "Reconcile the fetched set" in step9



@pytest.mark.parametrize("document", [SKILL, AGENTS], ids=lambda p: p.name)
def test_the_write_should_never_be_described_as_ungated_without_qualification(
    document,
):
    """Test no sentence claims the write is ungated without saying where.

    Given:
        Every sentence in the skill and in AGENTS.md that says there is no
        approval gate.
    When:
        Each is read on its own, as an agent retrieving one passage would.
    Then:
        Each should name the path it describes or the exceptions that apply,
        and the document should still describe the gate somewhere — by a
        qualified denial or by stating it positively. The gate is real on a
        re-review, and a bare denial mid-document is what let three documents
        disagree about it for four passes.
    """
    # Arrange
    text = document.read_text()
    sentences = [
        sentence
        for sentence in re.split(r"(?<=[.!?])\s+", text)
        if any(denial in sentence for denial in _GATE_DENIALS)
    ]

    # Act & assert
    assert "approval gate" in text, (
        f"{document.name} no longer describes the gate at all"
    )
    for sentence in sentences:
        assert any(q in sentence for q in _DENIAL_QUALIFIERS), sentence



def test_step9_should_route_the_uncorroborated_blocking_disposition_to_the_user():
    """Test the step the gate is routed to actually performs it.

    Given:
        Step 8 requires corroboration before a blocking finding leaves the
        termination predicate and routes the uncorroborated case to step 9.
    When:
        Step 9 is read.
    Then:
        It should gate both dispositions, require the quoted remediating text
        for a close, and name `carry` as the outcome when the user does not
        confirm — so the routing has a destination rather than terminating in
        a step that denies the gate exists.
    """
    # Arrange
    step9 = _step9()

    # Act & assert
    assert "close" in step9 and "reject" in step9
    assert "carry" in step9
    assert "quote" in step9.lower()
    assert "two reviewers that were dispatched that finding" in step9
    assert "STOP here and wait for the user's answer" in step9



def test_the_blocking_close_gate_should_count_dispositioning_reviewers_everywhere():
    """Test all four statements of the close gate name the same predicate.

    Given:
        The gate appears in review.md's Invariants, step 8 and step 9, and in
        AGENTS.md.
    When:
        Each statement is read.
    Then:
        Every one should key on the reviewers that were dispatched the
        finding, and none should key on glob coverage. "Covers" means glob
        coverage everywhere else in these documents, and both shipped roles
        cover every skill file — so the glob-keyed form exempted the gate for
        essentially every finding in the ordinary two-role composition.
    """
    # Arrange
    predicate = "two reviewers that were dispatched that finding"
    skill, agents = SKILL.read_text(), AGENTS.read_text()

    # Act & assert
    assert skill.count(predicate) == 3, "Invariants, step 8 and step 9"
    assert agents.count(predicate) == 1
    for text, name in ((skill, "review.md"), (agents, "AGENTS.md")):
        assert "a single role covers it" not in text, name
        assert "only one role covers the finding" not in text, name
        assert "one reviewer of one role covers it" not in text, name



def test_the_new_id_rule_should_never_be_qualified_by_tier():
    """Test no statement of the id rule computes the maximum per tier.

    Given:
        Every place review.md, AGENTS.md and the template state how a new
        finding's id is chosen.
    When:
        Each is read.
    Then:
        None should qualify the maximum by tier. Re-tiering keeps a finding's
        id, so a `B4` re-tiered into Tier 2 is invisible to a maximum taken
        over Tier 1 and the next blocking finding is issued `B4` again — a
        live collision with an open finding, which silently re-points every
        commit-history and implement-loop citation of it at a different
        defect. Three of five sites carried the tier reading before this.
    """
    # Arrange
    template = (
        Path(__file__).resolve().parents[1] / "src/sdlc/review-template.md"
    ).read_text()

    # Act & assert
    for text, name in (
        (SKILL.read_text(), "review.md"),
        (AGENTS.read_text(), "AGENTS.md"),
        (template, "review-template.md"),
    ):
        for phrase in ("in its tier", "in their tier", "in that tier"):
            assert phrase not in text, f"{name} states the id rule per tier"



def test_agents_md_should_state_the_same_blocking_safeguards_as_the_skill():
    """Test the canonical document does not state a weaker rule than the skill.

    Given:
        AGENTS.md, which step 4 makes every reviewer read and which the
        reviewer brief interpolates — so it is read BEFORE step 8.
    When:
        Its re-review consolidation account is read.
    Then:
        It should carry every safeguard the skill defines, not just the
        carry-beats-close rule, and cover all three ways a blocking finding
        can leave the termination predicate. A reviewer that reads only the
        weaker version applies the weaker version.
    """
    # Arrange
    text = AGENTS.read_text()
    paragraph = next(
        line for line in text.splitlines() if "carry beats close" in line
    )

    # Act & assert
    assert "two reviewers agreeing" in paragraph
    assert "explicit user confirmation" in paragraph
    assert "quote the remediating text" in paragraph
    # The third way out of the termination predicate takes the same gate.
    assert "incidental" in paragraph



def test_step8_should_instruct_the_write_that_the_retired_id_rule_depends_on():
    """Test something actually APPENDS to the Retired ids line.

    Given:
        `max(retired ∪ open) + 1` is stated in the Invariants, in step 8 and
        in the template, and every one of those is a read.
    When:
        Step 8's disposition bullets are read.
    Then:
        They should instruct the write. A line nothing extends freezes, at
        which point `max(retired ∪ open)` collapses to `max(open)` and the
        pass after a closure reissues the closed id to a different defect.
    """
    # Arrange
    step8 = _step8()

    # Act
    apply_bullet = _section(step8, "- **Apply each disposition**").split("\n- ")[0]

    # Assert
    assert "Retired ids" in apply_bullet
    assert "append" in apply_bullet.lower()



def test_step8_should_move_the_blocking_marker_with_a_retiered_finding():
    """Test a re-tier is told to strip or add the heading marker.

    Given:
        `parse_review_document` treats `**(BLOCKING)**` as authoritative over
        the enclosing tier, and re-tiering is the primary outcome of a reject.
    When:
        Step 8 and the bundled template are read.
    Then:
        Both should say the marker moves with the finding. A Tier 2 finding
        that kept its marker re-seeds as blocking, so the termination
        predicate never clears and the chain cannot end.
    """
    # Arrange
    step8 = _step8()
    template = TEMPLATE.read_text()

    # Act & assert
    for text in (step8, template):
        assert "**(BLOCKING)**" in text
        assert "strip" in text
        assert "re-tier" in text.lower()



def test_the_disposition_block_should_have_a_slot_for_every_named_disposition():
    """Test no disposition the phase-2 message names lacks a field value.

    Given:
        The phase-2 message names close, reject, carry and re-open.
    When:
        Its machine-readable disposition block and field list are read.
    Then:
        Every named disposition should appear as a value. One that has to
        ride in free prose is the one that gets dropped — and re-open is the
        signal that keeps a wrongly rejected blocking finding from blocking
        forever.
    """
    # Arrange
    step7 = _step7()
    fields = next(
        line for line in step7.splitlines() if "`|`-separated fields" in line
    )

    # Act
    # The sample block sits inside a blockquote, so its lines carry a `> ` prefix.
    sample = "\n".join(
        line for line in step7.splitlines() if re.search(r"\|\s*\w+\s*\|", line)
    )

    # Assert
    for disposition in ("close", "reject", "carry", "reopen"):
        assert f"`{disposition}`" in fields, disposition
        assert disposition in sample, disposition



def test_a_reopened_finding_should_have_an_id_rule():
    """Test re-open says which id the restored finding takes.

    Given:
        A re-opened finding's original id sits in `Retired ids`, while the
        new-id rule would allocate it a fresh one.
    When:
        Step 8 is read.
    Then:
        It should state which id applies and what happens to the retired
        line, rather than leaving a load-bearing id decision to the agent.
    """
    # Arrange
    step8 = _step8()

    # Act
    bullet = _section(step8, "- **A re-opened finding").split("\n- ")[0]

    # Assert
    assert "original" in bullet
    assert "Retired ids" in bullet



def test_the_cross_role_merge_should_span_carried_and_new_findings():
    """Test a cross-role rediscovery cannot acquire a second id.

    Given:
        Seeded findings route by originating role, so a reviewer never sees
        another role's subset and cannot report a cross-role rediscovery.
    When:
        Step 8's re-review preamble is read.
    Then:
        It should scope the cross-role merge over carried AND new findings.
        Scoped to new findings alone, one defect ends the pass with two open
        ids, inflating the blocking count that termination depends on.
    """
    # Act
    preamble = _step8().split("\n- ")[0]

    # Assert
    assert "carried" in preamble.lower()
    assert "Merge across roles" in preamble



def test_the_stale_reference_warning_should_reach_the_phase_two_message():
    """Test reviewers are told the seeded line numbers have moved.

    Given:
        The user runs `sdlc_implement --review <#>` between passes, which by
        construction edits the files the seeded references cite.
    When:
        The phase-2 message is read.
    Then:
        It should warn that a missing or unrelated line at the cited offset
        is not evidence of a close, and step 8 should carry such a
        disposition. Both failure directions delete a blocking finding on a
        citation that merely drifted.
    """
    # Arrange
    step7 = _step7()
    step8 = _step8()

    # Act & assert
    assert "not evidence of a close" in step7.lower().replace("**", "")
    assert "re-reference" in step7.lower()
    assert "absence at a line is a carry" in step8.lower().replace("**", "")



def test_the_unexamined_count_should_carry_both_of_its_causes():
    """Test `<u>`'s two causes are distinguishable wherever it is reported.

    Given:
        A finding is carried unexamined either because its role was absent or
        because a dispatched reviewer returned nothing for it.
    When:
        Step 8's counting bullet and step 11's prompts are read.
    Then:
        Both should cover both causes. The first cause's remedy — re-run with
        the missing roles — is a false diagnosis for the second, since that
        role already ran.
    """
    # Arrange
    text = _skill_text()
    counting = next(
        line
        for line in text.splitlines()
        if "**carried without re-examination** (`<u>`)" in line
    )
    step11 = _section(text, "### 11. Prompt the user with next steps")

    # Act & assert
    assert "two" in counting
    assert "no disposition" in counting
    assert "returned no disposition" in step11
    assert "were not in this pass" in step11



def test_the_inline_fallback_should_not_claim_the_blindness_guarantee():
    """Test the non-subagent path says what it actually delivers.

    Given:
        On the inline path there is no separate phase-1 prompt — the endpoint
        appends the seeded block to the tool return the orchestrator reads,
        and the orchestrator is the reviewer.
    When:
        The fallback paragraph and step 8's weighting are read.
    Then:
        The fallback should state the asymmetry, and the weighting it cannot
        earn should be withdrawn for inline-run roles rather than applied
        unconditionally on a foundation that is absent.
    """
    # Arrange
    step7 = _step7()
    step8 = _step8()

    # Act
    fallback = step7[step7.index("**Other LLM assistants:** where agent messaging"):]

    # Assert
    assert "NOT the same" in fallback
    assert "instructional" in fallback
    assert "inline" in step8



def test_step7_should_reconcile_returned_dispositions_against_the_dispatch():
    """Test a reviewer's dropped disposition is noticed rather than counted.

    Given:
        Step 8 defaults a missing disposition to carry, silently, and the
        dispatched subsets are long enumerations.
    When:
        Step 7's collection step is read.
    Then:
        It should compare returned ids against dispatched ids and re-ask once
        before falling back, so the gap is closed where it occurs rather than
        counted downstream under a cause that misdescribes it.
    """
    # Arrange
    step7 = _step7()

    # Act
    collect = next(
        line for line in step7.splitlines() if line.startswith("4. Collect")
    )

    # Assert
    assert "reconcile" in collect.lower()
    assert "re-send" in collect.lower()



def test_count_reconciliation_should_agree_with_the_parser_on_a_fenced_heading(
    tmp_path, monkeypatch
):
    """Test the id-set gate agrees with the parser and reports the drifted id.

    Given:
        A review document whose finding quotes a finding heading inside a
        fence, and which carries a heading outside the severity tiers.
    When:
        Step 7(0)'s reconciliation route is run against it.
    Then:
        Its `Ids:` line should hold exactly the ids `parse_review_document`
        yields — the incidental tier included, the fenced sample and the
        heading quoted inside a NESTED fence both skipped. The scanner this
        replaced failed all three: it matched only Tiers 1 and 2, and its
        fence toggle desynced on a nested opener and invented an id. A
        MUST-STOP gate that fires on healthy input is one an agent learns to
        skip.

        The out-of-tier heading is not a finding and stays out of `Ids:`, but
        it MUST be named on the `Outside any tier:` line. It is the one
        failure this gate exists for, and while it was merely ignored both
        sides of the comparison came from this same parser, so the gate could
        not fire on it by construction.
    """
    # Arrange
    monkeypatch.chdir(tmp_path)
    document = tmp_path / ".sdlc" / "reviews" / "issue-#1" / "review-1.md"
    document.parent.mkdir(parents=True)
    document.write_text(
        "# Doc\n\n## Tier 1 — Blocking\n\n"
        "### B1 — Real one **(BLOCKING)** — aie\n"
        "**Reference:** `a.py:1`\n\n"
        "**Issue:** quoting a sample:\n\n"
        "```markdown\n### B9 — Phantom **(BLOCKING)** — aie\n```\n\n"
        "**Remediation:**\n- [x] Fix.\n\n"
        "### B2 — Quoting a nested sample **(BLOCKING)** — aie\n"
        "**Reference:** `a.py:9`\n\n"
        "**Issue:** the template heads its findings like this:\n\n"
        "````markdown\n```\n### B98 — Phantom inside a nested fence\n```\n````\n\n"
        "**Remediation:**\n- [x] Fix.\n\n"
        "## Tier 2 — Advisory\n\n"
        "### A1 — Real advisory — aie\n"
        "**Reference:** `b.py:2`\n\n"
        "Body.\n- [x] Fix.\n\n"
        "## Tier 3 — Incidental\n\n"
        "### I1 — Real incidental — aie\n"
        "**Reference:** `c.py:3`\n\n"
        "Body.\n- [x] Fix.\n\n"
        "## Cross-cutting decisions\n\n"
        "### B99 — Outside the tiers — aie\n"
    )
    # Act
    enumeration = render_findings(document, [])

    # Assert
    from sdlc.pr_state import parse_review_document

    ids = enumeration.rpartition("\nIds: ")[2].split()
    result = parse_review_document(document, 1, 1)
    parsed = [f.id for f in result.findings]
    assert ids == ["B1", "B2", "A1", "I1"], enumeration
    assert ids == parsed
    outside = enumeration.rpartition("\nOutside any tier: ")[2].splitlines()[0]
    assert outside.split() == ["B99"], enumeration
    assert result.orphaned_ids == ["B99"]



def test_the_knowledge_graph_mandate_should_be_conditioned_on_freshness():
    """Test a stale graph is treated as absent rather than fed to N briefs.

    Given:
        The graph's summary lands in every reviewer brief's architectural
        context slot, where it reads as ground truth.
    When:
        The invariant and step 6 are read.
    Then:
        Both should condition the mandate on the graph being current, not on
        the file existing. A graph describing a layout the tree no longer has
        is worse than no graph, in all N briefs at once.
    """
    # Arrange
    invariant = next(
        line for line in _invariants().splitlines() if "understand-chat" in line
    )
    step6 = _section(_skill_text(), "### 6. Gather knowledge graph context")

    # Act & assert
    assert "current" in invariant
    assert "ABSENT" in invariant or "absent" in invariant
    assert "stale" in step6.lower()
    assert "analysis commit" in step6



def test_retired_ids_should_be_recorded_so_they_are_not_reused():
    """Test the next id is computed from a high-water mark, not the survivors.

    Given:
        Closed and rejected findings are deleted from the tiers.
    When:
        Step 8's id rule and the template header are read.
    Then:
        Both should take the maximum across the retired line AND the surviving
        findings. Either source alone is wrong, and in opposite directions:
        the survivors miss every retired id, and the retired line misses the
        highest-ever id whenever it is still open — the normal case.
    """
    # Arrange
    template = TEMPLATE.read_text()
    rule = next(
        line for line in _step8().splitlines() if "Keep finding IDs stable" in line
    )

    # Act & assert
    assert "**Retired ids**" in template
    assert "Retired ids" in rule
    assert "surviving findings" in rule
    # The rule must not name the retired line as the sole source.
    assert "read from the document's **Retired ids** line" not in rule



def test_blocking_rejection_should_require_corroboration():
    """Test one reviewer cannot delete a blocking finding unaided.

    Given:
        `reject` removes a finding and reviewers-per-role defaults to 1.
    When:
        Step 8's disposition rules are read.
    Then:
        A blocking rejection should need two reviewers or the user, and
        closing a blocking finding — which removes it from the same
        termination predicate — should carry a check of its own rather than
        being grouped with carry as unconditionally autonomous.
    """
    # Arrange
    rule = next(
        line
        for line in _step8().splitlines()
        if "only with corroboration" in line
    )

    # Act & assert
    assert "two reviewers agreeing" in rule
    assert "explicit user confirmation" in rule
    assert "carry" in rule and "autonomous" in rule
    # `close` also removes a blocking finding, so it is not unconditional.
    assert "`close` and `carry` stay autonomous" not in rule
    assert "quote the remediating text" in rule



def test_pass_line_should_count_findings_carried_unexamined():
    """Test a finding nobody looked at is reported as such.

    Given:
        A seeded finding whose originating role is absent carries unchanged.
    When:
        The template's pass line and step 8's counting rule are read.
    Then:
        Both should carry a carried-unexamined count.
    """
    # Arrange
    template = TEMPLATE.read_text()

    # Act & assert
    assert "carried unexamined <u>" in template
    assert "carried without re-examination" in _step8()
    assert "carried WITHOUT re-examination" in _skill_text()



def test_the_skill_should_define_context_and_scope_separately():
    """Test reading a file and being answerable for it are distinct.

    Given:
        "You MAY read any file for context" appeared only in passing, so
        nothing separated what a reviewer may look at from what it is
        responsible for finding defects in.
    When:
        The Context and scope section is read.
    Then:
        It should define both by name — context unbounded across the
        repository, scope as an obligation — and state that reading alone is
        never grounds for a finding.
    """
    # Arrange
    section = _scope_section()

    # Act & assert
    assert "**Review context**" in section
    assert "**Review scope**" in section
    assert "entire repository" in section
    assert "never, by itself, grounds for a finding" in section
    assert "responsible for" in section



def test_scope_should_be_defined_by_the_issue_rather_than_the_diff():
    """Test a change that was never made can still be found.

    Given:
        Scope was the role's mapped subset of the PR's changed files, so
        code an acceptance criterion required but nobody wrote was in no
        reviewer's scope and the omission could not be raised.
    When:
        The scope definition is read.
    Then:
        It should admit code the PR did not touch, keep the role's globs as
        the outer bound, and say what scope means in paths mode, which has
        no issue to derive relatedness from.
    """
    # Arrange
    section = _scope_section()

    # Act & assert
    assert "whether or not this PR touched it" in section
    assert "nobody made is in scope precisely because it is missing" in section
    assert "expected outcomes" in section
    assert "guide-map.role" in section
    assert "paths mode" in section



def test_the_confinement_invariant_should_defer_to_the_scope_definition():
    """Test the invariant and the definition cannot state different bounds.

    Given:
        The invariant stated the whole of scope itself — the role's mapped
        changed files — which is now only its outer bound.
    When:
        The confinement invariant is read.
    Then:
        It should point at the definition rather than restate a narrower
        one, and express the confinement as a property of the finished
        document, which is the only place it can be checked.
    """
    # Arrange
    invariant = next(
        line
        for line in _skill_text().splitlines()
        if line.startswith("- Every finding in the document MUST")
    )

    # Act & assert
    assert "Context and scope" in invariant
    assert "guide-map.role" in invariant
    assert "step 8" in invariant



def test_the_brief_should_seed_scope_rather_than_bound_it():
    """Test the changed files start the reviewer off instead of fencing it in.

    Given:
        `sdlc_role_scope` can only ever return changed files, so treating
        its result as the boundary is what put a missing change out of
        reach.
    When:
        Step 5 and the reviewer brief are read.
    Then:
        Both should call that set a seed, and the brief should authorize
        extension to any file the role covers that is related to a
        criterion — naming the criterion that admits it.
    """
    # Arrange
    step5 = _section(_skill_text(), "### 5. Resolve each role's lens and mapped files")
    brief = _step7()

    # Act & assert
    assert "seed" in step5
    assert "not the boundary" in step5
    assert "starting point" in brief
    assert "name the criterion" in brief
    # The hard outer bound survives the widening.
    assert "guide-map.role" in brief



def test_the_brief_should_direct_a_sweep_for_changes_that_were_never_made():
    """Test a reviewer is sent looking for what is absent, not just present.

    Given:
        A change an acceptance criterion required and nobody made leaves no
        trace in the diff, so nothing in a diff-driven review surfaces it.
    When:
        The reviewer brief is read.
    Then:
        It should direct a per-criterion sweep — identify the code that
        should satisfy each criterion and verify it does — and name the
        missing change as a finding in its own right.
    """
    # Arrange
    brief = _step7()

    # Act & assert
    assert "should have been made and was not" in brief
    assert "first-class finding" in brief
    assert "verify that it does" in brief
    assert "identify the code that should satisfy it" in brief



def test_step8_should_validate_the_role_a_finding_is_attributed_to():
    """Test the confinement invariant is checked and not merely instructed.

    Given:
        Reviewers now extend their own scope, so the role glob is the only
        mechanical bound left and the brief is the only thing that had ever
        enforced it.
    When:
        Step 8's consolidation rules are read.
    Then:
        They should re-run `sdlc_role_scope` per finding and re-attribute an
        out-of-map finding rather than drop it — losing a real finding to a
        bookkeeping rule is the worse of the two failures.
    """
    # Arrange
    rule = _line(_step8(), "- **Validate each finding's attribution**")

    # Act & assert
    assert "sdlc_role_scope" in rule
    assert "NOT dropped" in rule
    assert "re-attribute" in rule.lower()



def test_a_finding_with_no_owning_commit_should_still_be_attributable():
    """Test an omission can be recorded where every finding needs a commit.

    Given:
        A change that was never made has no commit that touched it, and
        every PR-mode finding carries a `Touched commit`.
    When:
        Step 8's attribution rule, the template and the fixup mapping are
        read.
    Then:
        All three should carry the omission form, and the fixup mapping
        should route it to a new commit rather than to a fixup against a
        commit that does not exist.
    """
    # Arrange
    rule = _line(_step8(), "- **(PR mode) Attribute each finding to a commit**")
    template = TEMPLATE.read_text()

    # Act & assert
    assert "(no commit — omission)" in rule
    assert "(no commit — omission)" in template
    assert "new commit" in rule
    assert "new commit" in _section(template, "## Fixup mapping")



def test_the_document_should_record_scope_extensions():
    """Test a widened scope is auditable after the fact.

    Given:
        Reviewers may now admit files the PR never touched, on their own
        judgement.
    When:
        The template's header is read.
    Then:
        It should record, per role, the globs that scoped it and any file
        admitted by extension with the criterion that admitted it — so a
        later pass can see what was reviewed and why.
    """
    # Arrange
    scope_line = _line(TEMPLATE.read_text(), "**Scope**")

    # Act & assert
    assert "globs" in scope_line
    assert "extension" in scope_line
    assert "criterion" in scope_line



def test_step7_should_fetch_bodies_before_composing_a_phase_two_message():
    """Test a reviewer is never handed a finding with its body elided.

    Given:
        The seeded enumeration carries each finding's id, severity and
        roles, and no body.
    When:
        Step 7's phase-2 dispatch is read.
    Then:
        It should require fetching each reviewer's routed ids with
        `sdlc_review_findings` before the message is composed — a reviewer
        cannot disposition a finding whose body it was not shown.
    """
    # Arrange
    step7 = _step7()

    # Act & assert
    assert "sdlc_review_findings(<the Seeded document path>, [<this reviewer's routed ids>])" in step7
    assert "does not carry each finding's **body**" in step7
    assert "MUST" in step7.split("sdlc_review_findings")[0].rsplit("\n", 3)[0]



def test_step8_should_forbid_dispositioning_an_unfetched_finding():
    """Test the fetch is a precondition for acting, not a suggestion.

    Given:
        A disposition is judged against a finding's body, which the outline
        does not carry.
    When:
        Step 8 is read.
    Then:
        It should forbid applying a disposition to a finding whose body was
        never fetched — the failure that would make disclosure worse than no
        disclosure.
    """
    # Arrange
    step8 = _step8()

    # Act & assert
    assert "sdlc_review_findings" in step8
    assert "MUST NOT" in step8



def test_the_body_fetch_should_not_use_the_rationale_pointer_idiom():
    """Test a required fetch is not written as an optional one.

    Given:
        `sdlc://review-rationale` pointers are italic, trigger-gated and
        skippable by design.
    When:
        The skill's `sdlc_review_findings` mentions are read.
    Then:
        None should be written in that idiom. The two look alike, and a
        later pass that harmonizes them turns a required read into an
        optional one.
    """
    # Arrange
    mentions = [
        line
        for line in _skill_text().splitlines()
        if "sdlc_review_findings" in line
    ]

    # Act & assert
    assert mentions
    for line in mentions:
        assert not line.strip().startswith("*Why:"), line



def test_step2_should_capture_the_originating_issue_for_relevance():
    """Test the issue the PR closes is fetched and held for the reviewers.

    Given:
        A reviewer can only judge a finding's relevance against the issue's
        acceptance criteria, and it is spawned into a fresh context that
        inherits none of the orchestrator's reads.
    When:
        Step 2's PR-mode acquisition is read.
    Then:
        It should fetch the issue body, say it is interpolated into the
        step-7 brief, and skip the fetch when the endpoint reported the
        issue unresolved — the branch step 3 stops the run on.
    """
    # Arrange
    step2 = _step2()

    # Act & assert
    assert "gh issue view <N> --repo <target> --json title,body" in step2
    assert "step 7" in step2.split("gh issue view")[1]
    assert "unresolved" in step2



def test_the_reviewer_brief_should_classify_findings_against_the_issue():
    """Test a reviewer is asked whether a finding pertains to the issue.

    Given:
        Confinement to a role's mapped files is file scope, not relevance —
        a reviewer may raise anything anywhere in those files.
    When:
        The step-7 reviewer brief is read.
    Then:
        It should name all three tiers, carry the issue's acceptance criteria
        as a slot, and state the test that separates Incidental: the finding
        traces to no criterion and to no code this PR introduced.
    """
    # Arrange
    brief = _step7()

    # Act & assert
    assert "**Blocking**, **Advisory** or **Incidental**" in brief
    assert "acceptance criteri" in brief
    assert "<the originating issue" in brief
    # Paths mode has no issue, so it has neither the slot nor the tier.
    assert "**(paths mode)**" in brief
    assert "Incidental" in brief.split("**(paths mode)**")[1]



def test_severity_definitions_should_agree_between_the_skill_and_the_template():
    """Test the consolidator and the document define the tiers identically.

    Given:
        The consolidator reads step 8's definitions and fills the template's
        legend, so a disagreement between them is a tiering the document
        contradicts.
    When:
        Both are read.
    Then:
        Each should define all three tiers by what a finding is, and neither
        should define a tier by its effect on approval alone.
    """
    # Arrange
    definitions = _step8()
    legend = _line(TEMPLATE.read_text(), "**Severity legend**")

    # Act & assert
    for phrase in ("incorrect intent", "technical debt", "not role-relative"):
        assert phrase in definitions, phrase
        assert phrase in legend, phrase
    assert "does not pertain to the originating issue" in definitions
    assert "deferral" in definitions and "dismissal" in definitions
    assert "paths mode" in definitions



def test_the_template_should_carry_an_incidental_tier():
    """Test the document shape has somewhere to record a deferral.

    Given:
        A finding that is real but does not pertain to the originating issue.
    When:
        The review template is read.
    Then:
        It should carry a Tier 3 section after Tier 2, with the pass line
        counting its open findings, so the observation is recorded without
        holding the chain open.
    """
    # Arrange
    template = TEMPLATE.read_text()

    # Act & assert
    assert "## Tier 3 — Incidental" in template
    assert template.index("## Tier 2 — Advisory") < template.index(
        "## Tier 3 — Incidental"
    )
    assert "<I> incidental" in template



def test_the_template_should_define_the_tiers_by_what_a_finding_is():
    """Test the severity legend is about the work, not about approval.

    Given:
        Both original tiers were glossed by their effect on approval, which
        says nothing about whether a finding pertains to the issue.
    When:
        The severity legend is read.
    Then:
        Each tier should be defined by what the finding is — a correctness
        or incorrect-intent defect, technical debt, or an observation off
        the issue — and relevance should be named as what separates the
        third from the other two.
    """
    # Arrange
    legend = _line(TEMPLATE.read_text(), "**Severity legend**")

    # Act & assert
    assert "incorrect intent" in legend
    assert "technical debt" in legend
    assert "does not pertain to the originating issue" in legend
    assert "not role-relative" in legend
    # A deferral, not a dismissal: the evidence survives.
    assert "deferral" in legend and "dismissal" in legend



def test_the_template_should_give_the_incidental_tier_no_heading_marker():
    """Test the third tier is not given a demoting heading marker.

    Given:
        The BLOCKING marker outranks the enclosing tier, and that override
        only ever promotes a finding into the termination predicate.
    When:
        The template's re-tiering rule is read.
    Then:
        It should forbid an INCIDENTAL peer outright, since a stale demoting
        marker would drop a blocking finding out of the predicate silently
        rather than costing a recoverable wasted pass.
    """
    # Arrange
    template = TEMPLATE.read_text()
    rule = _line(template, "**Re-tiering**")

    # Act & assert
    assert "**(INCIDENTAL)**" in rule and "MUST NOT be introduced" in rule
    assert "by section alone" in rule
    # And nowhere does the template model one on a heading.
    headings = [line for line in template.splitlines() if line.startswith("### ")]
    assert headings
    assert not any("(INCIDENTAL)" in line for line in headings)



def test_step8_should_resolve_a_blocking_versus_incidental_disagreement():
    """Test the consolidator is told how to settle a relevance disagreement.

    Given:
        One role calls a finding blocking and another calls it incidental.
        Highest-severity-wins treats that as a severity disagreement, but it
        is a disagreement about whether the issue asked for the work at all.
    When:
        Step 8's merge rules are read.
    Then:
        They should rank the three tiers, and route a blocking-versus-
        incidental split to the acceptance criteria rather than to tier
        arithmetic — keeping the finding blocking until it is resolved, so
        nothing leaves the predicate by default.
    """
    # Arrange
    rule = _line(_step8(), "- **Highest severity wins**")

    # Act & assert
    assert "blocking > advisory > incidental" in rule
    assert "acceptance criteri" in rule
    assert "relevance" in rule
    assert "stays blocking" in rule



def test_retiering_a_blocking_finding_should_require_corroboration():
    """Test the third way out of the termination predicate is gated too.

    Given:
        `close` and `reject` are gated because each removes a blocking
        finding from the single predicate termination depends on. Moving one
        to Tier 3 has the same effect by a different door.
    When:
        Step 8's corroboration rule and step 9's gate are read.
    Then:
        Both should name the re-tier alongside close and reject, and treat an
        uncorroborated one as carry.
    """
    # Arrange
    rule = next(
        line
        for line in _step8().splitlines()
        if "only with corroboration" in line
    )
    step9 = _step9()

    # Act & assert
    assert "incidental" in rule
    assert "two reviewers agreeing" in rule
    assert "incidental" in step9
    assert "carry" in step9



def test_pass_line_should_count_incidental_findings():
    """Test a deferral is counted where a debt item is counted.

    Given:
        The pass header states the open counts the document carries.
    When:
        The template's pass line and step 8's counting rule are read.
    Then:
        Both should carry an incidental count, so a reader can size the
        deferral backlog without reading the tier.
    """
    # Arrange
    template = TEMPLATE.read_text()
    counting = _line(_step8(), "- **Count what changed**")

    # Act & assert
    assert "<I> incidental" in template
    assert "incidental (`<I>`)" in counting
    # The deltas are not per tier, and the document says so rather than
    # leaving a reader to infer whether `<c>` covers a closed deferral.
    pass_line = _line(template, "**Pass line**")
    assert "across all three tiers" in pass_line



def test_the_dedup_rule_should_carry_the_relevance_exception():
    """Test the document states the split highest-severity-wins cannot settle.

    Given:
        The template's dedup paragraph is what a later pass reads to learn
        how cross-role disagreement was resolved.
    When:
        It is read.
    Then:
        It should name Blocking-versus-Incidental as a relevance question
        settled against the acceptance criteria, not by ranking the tiers.
    """
    # Arrange
    dedup = _line(TEMPLATE.read_text(), "**Dedup approach**")

    # Act & assert
    assert "relevance" in dedup
    assert "acceptance criteri" in dedup
    assert "stays blocking" in dedup



def test_termination_should_report_advisory_and_incidental_separately():
    """Test the completion prompt distinguishes debt from deferral.

    Given:
        Termination gates on blocking alone, and the two non-gating tiers
        mean different things — work to do later against work for another
        issue entirely.
    When:
        Step 11's no-blocking-findings prompt is read.
    Then:
        It should still gate on blocking alone and report the other two
        counts as separate numbers rather than a single carried total.
    """
    # Arrange
    step11 = _section(_skill_text(), "### 11. Prompt the user with next steps")
    prompt = _line(step11, "  > No blocking findings remain")

    # Act & assert
    assert "`<A>` advisory" in prompt
    assert "`<I>` incidental" in prompt
    assert "When `<B>` == 0:" in step11
    # The gate itself is unchanged: blocking alone.
    assert "When `<B>` > 0:" in step11



def test_the_skill_should_give_the_incidental_tier_no_heading_marker():
    """Test the marker asymmetry is stated where a re-tier is performed.

    Given:
        The template forbids an INCIDENTAL marker, but step 8 is where the
        consolidator actually moves a finding between tiers.
    When:
        Step 8's re-tier rule is read.
    Then:
        It should cover the move to Tier 3 and forbid inventing a marker for
        it, so the rule is present at the point of use rather than only in
        the document the consolidator is filling in.
    """
    # Arrange
    rule = _line(_step8(), "- **A re-tier MUST move the `**(BLOCKING)**` marker")

    # Act & assert
    assert "Tier 3" in rule
    assert "**(INCIDENTAL)**" in rule
    assert "by section alone" in rule



def test_paths_mode_edge_case_should_state_the_incidental_tier_is_unavailable():
    """Test the mode without an originating issue says so where it is read.

    Given:
        Paths mode has no linked issue, so there is nothing to test a
        finding's relevance against.
    When:
        The Edge Cases section is read.
    Then:
        It should state that the incidental tier is unavailable there and
        say what becomes of an off-issue observation instead.
    """
    # Arrange
    edge_cases = _section(_skill_text(), "## Edge Cases")
    entry = _line(edge_cases, "**No originating issue in paths mode")

    # Act & assert
    assert "incidental" in entry.lower()
    assert "Advisory" in entry
    assert "Tier 3" in entry



def test_subagent_brief_should_request_every_declared_artifact():
    """Test the brief asks for what the frontmatter promises.

    Given:
        The frontmatter declares the subagent artifacts.
    When:
        The orchestrator brief is read.
    Then:
        Each declared artifact should be named, since step 11's re-review
        prompt reports the three deltas.
    """
    # Arrange
    text = _skill_text()
    declared = re.search(r"  artifacts:\n((?:    - \w+\n)+)", text)
    assert declared is not None
    names = re.findall(r"- (\w+)", declared.group(1))

    # Act
    start = text.index("4. Return a structured summary")
    end = text.index("\n\n", start)
    brief = text[start:end]

    # Assert
    assert names, "the frontmatter declares no artifacts"
    for name in names:
        assert name in brief, name



def test_every_cited_rationale_section_should_carry_prose():
    """Test no `*Why:` pointer resolves to an unwritten section.

    Given:
        Every `§R<n>` id review.md cites, and the rationale's sections.
    When:
        Each cited section is read.
    Then:
        It should resolve, and carry prose rather than a placeholder. The
        `*Why:` idiom is trigger-gated disclosure: an agent that fetches on
        the stated trigger and finds `_Pending extraction._` proceeds on its
        own guess, which is the outcome the idiom exists to prevent. A
        pointer to a placeholder is worse than no pointer.
    """
    # Arrange
    rationale = RATIONALE.read_text()
    cited = set(re.findall(r"§(R\d+(?:\.\d+)*)", SKILL.read_text()))
    sections = {
        match.group(1): match.start()
        for match in re.finditer(r"^#{2,4} (R\d+(?:\.\d+)*)\.?\s", rationale, re.M)
    }

    # Act & assert
    assert cited, "review.md cites no rationale sections at all"
    for anchor in sorted(cited):
        assert anchor in sections, f"§{anchor} is cited but has no section"
    assert "_Pending extraction._" not in rationale, (
        "a rationale section is still a placeholder; every §R id review.md "
        "cites must resolve to prose that answers the trigger it names"
    )


def test_invariants_should_carry_the_rereview_rules_that_gate_the_round():
    """Test the rules a re-review cannot recover from sit in the leading span.

    Given:
        The Invariants block, which the subagent brief singles out and which
        is the document's own high-salience summary.
    When:
        It is read.
    Then:
        It should carry the read-back from the seeded document, the
        no-overwrite rule and the blocking-disposition corroboration gate.
    """
    # Arrange
    invariants = _invariants()

    # Act & assert
    assert "by reading the `Seeded document:` file itself" in invariants
    assert "MUST NOT overwrite an existing review document" in invariants
    assert "Retired ids" in invariants
    assert "two reviewers agreeing" in invariants
    assert "explicit user confirmation" in invariants


def test_the_gate_count_should_agree_across_the_invariants_and_step_10():
    """Test the two passages that COUNT the exceptions report the same number.

    Given:
        The write invariant and step 10, which each state how many cases stop
        an otherwise autonomous write.
    When:
        Both are read.
    Then:
        They should name the same count, and that count should be one. A
        model told how many exceptions exist reasons past any gate it did not
        see enumerated.
    """
    # Arrange
    text = _skill_text()
    invariant = next(
        line
        for line in text.splitlines()
        if "MUST write the document autonomously" in line
    )
    step10 = _section(text, "### 10. Write the review document")
    opening = step10.split("\n\n")[1]

    # Act
    written = {
        name: re.search(r"\*\*(one|two|three)\*\*", passage)
        for name, passage in (("invariant", invariant), ("step10", opening))
    }

    # Assert
    assert written["invariant"] is not None, invariant
    assert written["step10"] is not None, opening
    assert written["invariant"].group(1) == written["step10"].group(1) == "one"


def test_readback_fields_should_be_enumerated_in_exactly_one_place():
    """Test both summaries defer to step 7(0) instead of re-listing fields.

    Given:
        Three passages could describe what the seeded enumeration carries —
        the note on what register's return appends, the re-review read-back
        invariant, and step 7(0).
    When:
        The note and the invariant are read.
    Then:
        Both should defer to step 7(0) rather than enumerate the fields. Two
        independent lists drift, and they had.
    """
    # Arrange
    text = _skill_text()
    note = next(line for line in text.splitlines() if line.startswith("- `Seeded findings (<N>) —`"))
    invariant = next(
        line
        for line in _invariants().splitlines()
        if "MUST build step 9's consolidated document" in line
    )

    # Act & assert
    assert "**Step 7(0) states what the enumeration does and does not carry.**" in note
    for passage in (note, invariant):
        assert "Tests to add" not in passage
        assert "cross-cutting decisions" not in passage
        assert "Step 7(0)" in passage


def test_step7_zero_should_name_what_the_enumeration_carries_and_what_it_does_not():
    """Test step 7(0) separates what the enumeration carries from what is read.

    Given:
        The seeded enumeration carries each finding's id, severity and roles
        and the server's routing.
    When:
        Step 7(0) is read.
    Then:
        It should name what it carries, name the three ledgers and the
        titles as read from the seeded file, and finding bodies as what is
        fetched.
    """
    # Arrange
    step7 = _step7()
    start = step7.index("**(re-review) 0. Know what the seeded enumeration carries")
    section = step7[start : step7.index("**The seeded document is read", start)]

    # Act & assert
    assert "id, severity and recorded roles" in section
    assert "titles" in section
    assert "Closed this round" in section
    assert "Retired ids" in section
    assert "read from the `Seeded document:` file itself" in section
    assert "sdlc_review_findings(<the Seeded document path>" in section


def test_skill_should_never_commit_or_stage_a_review_document():
    """Test no executable block runs a git write for the review.

    Given:
        Review rounds are plain files and the skill commits nothing.
    When:
        Every bash block in the skill is scanned.
    Then:
        None should run git commit, git init, git worktree, or a git add
        against the real index.
    """
    # Arrange
    blocks = _bash_blocks(_skill_text())

    # Act
    offending = [
        line.strip()
        for block in blocks
        for line in block.splitlines()
        if not line.lstrip().startswith("#")
        if re.search(r"\bgit\b.*\b(commit|init|worktree)\b", line)
        or (re.search(r"\bgit\b.*\badd\b", line) and "GIT_INDEX_FILE=" not in line)
    ]

    # Assert
    assert offending == []


def test_step_ten_should_refuse_to_overwrite_an_existing_document():
    """Test the one write is guarded against an existing file.

    Given:
        Step 10 writes the round to a path the endpoint resolved as unused.
    When:
        Its command block is read.
    Then:
        It should test for the file and stop rather than overwrite it.
    """
    # Arrange
    step10 = _section(_skill_text(), "### 10. Write the review document")

    # Act
    blocks = _bash_blocks(step10)

    # Assert
    assert any('[ -e "<Review document>" ]' in block and "exit 1" in block for block in blocks)
    assert "do not overwrite" in step10


def test_metadata_block_should_take_the_round_from_the_directive():
    """Test the reviewed-state record does not derive its own round number.

    Given:
        The endpoint injects the round as a directive.
    When:
        Step 2's metadata block is read.
    Then:
        Its pass field should be the directive placeholder, and its exclusion
        should be derived from the working directory's prefix rather than
        substituted by hand.
    """
    # Arrange
    step2 = _section(_skill_text(), "### 2. Acquire the review targets")

    # Act
    block = next(b for b in _bash_blocks(step2) if 'cat > "$meta"' in b)

    # Assert
    assert '"pass": <Review round>,' in block
    assert 'excl="$(git rev-parse --show-prefix).sdlc/reviews"' in block
    assert "review.patch" not in block


def test_closed_findings_should_be_recorded_in_the_round_ledger():
    """Test a closure's reason has a home now that nothing is committed.

    Given:
        A closed finding leaves the tiers and no commit records why.
    When:
        Step 8 and the template are read.
    Then:
        Both should name the Closed this round ledger, and step 10 should
        require it to agree with the pass line's closed count.
    """
    # Arrange
    text = _skill_text()
    step8 = _section(text, "### 8. Consolidate the findings")
    step10 = _section(text, "### 10. Write the review document")
    template = TEMPLATE.read_text()

    # Act & assert
    assert "**Closed this round** ledger" in step8
    assert "one entry per `<c>`" in step10
    assert "## Closed this round" in template



# --- Basis, gating by basis and closure by pin -----------------------------

ROLE_TEMPLATE = Path(__file__).resolve().parents[1] / "src/sdlc/role-template.md"


ROLE_SKILL = Path(__file__).resolve().parents[1] / "src/sdlc/skills/role.md"


def _reviewer_brief() -> str:
    """The phase-1 brief, from its introduction to its closing bullet."""
    lines = _skill_text().splitlines()
    start = next(
        i
        for i, line in enumerate(lines)
        if "Each reviewer's brief MUST include:" in line
    )
    end = next(
        i
        for i, line in enumerate(lines)
        if "return your raw findings to the orchestrator" in line
    )
    return "\n".join(lines[start + 1 : end + 1])


def _basis_bullet() -> str:
    return _line(_reviewer_brief(), "> - **Record each finding's basis**")


def _iterate_spans() -> str:
    """Every line inside an iterate fence, in order."""
    return "\n".join(
        line
        for line, depth in _iterate_depths(_skill_text())
        if depth and line.strip() not in (ITERATE_BEGIN, ITERATE_END)
    )


def test_the_reviewer_brief_should_ask_for_a_basis_of_each_kind():
    """Test a reviewer is asked what each finding rests on.

    Given:
        The phase-1 reviewer brief.
    When:
        Its basis bullet and its return format are read.
    Then:
        It should name all four kinds, require the criterion and rule to be
        quoted verbatim, ask for the guide's URI and a runnable artifact,
        mark `criterion` as PR mode, and list the basis among the fields
        each returned finding carries.
    """
    # Arrange
    bullet = _basis_bullet()
    returned = _line(_reviewer_brief(), "> - Return **structured findings only**")

    # Act & assert
    for kind in ("**`defect`**", "**`criterion`**", "**`rule`**", "**`judgement`**"):
        assert kind in bullet, kind
    assert bullet.count("**verbatim**") == 2
    assert "runnable artifact" in bullet
    assert "URI" in bullet
    assert "**`criterion`** *(PR mode)*" in bullet
    assert "a basis" in returned


def test_the_reviewer_brief_should_carry_no_gating_or_iterate_information():
    """Test phase-1 reviewers stay blind to what a basis does.

    Given:
        A reviewer that knows a finding will not gate unless it is blocking
        has a reason to inflate tiers just to be heard.
    When:
        The phase-1 brief is read.
    Then:
        It should name no iterate mode, gating, escalation, pin, pending
        ledger, advisory window or unrecorded basis, and its basis bullet
        should say nothing about blocking or the round.
    """
    # Arrange
    brief = _reviewer_brief()
    bullet = _basis_bullet()

    # Act & assert
    for word in (
        r"\biterat",
        r"\bgating\b",
        r"\bescalat",
        r"\bpin\b",
        r"Pending confirmation",
        r"advisory window",
        r"\bunrecorded\b",
        r"\btermination\b",
    ):
        assert not re.search(word, brief, flags=re.IGNORECASE), word
    for word in (r"\bblock", r"\bgate", r"\bround\b", r"\bpolicy\b"):
        assert not re.search(word, bullet, flags=re.IGNORECASE), word


def _verify_basis_rule() -> str:
    return _line(_step8(), "- **Verify each basis, then gate by it**")


def test_step8_should_verify_every_criterion_and_rule_quote():
    """Test the consolidator checks each quote against its source.

    Given:
        Step 8's basis rule.
    When:
        It is read.
    Then:
        It should require every finding to carry a Basis line, check each
        criterion quote verbatim against the issue and each rule quote
        verbatim against a guide supplied at step 4, and make a quote that
        does not check a judgement basis.
    """
    # Arrange
    rule = _verify_basis_rule()

    # Act & assert
    assert "every finding MUST carry a `**Basis:**` line" in rule
    assert "`criterion` quote verbatim against the originating issue" in rule
    assert "`rule` quote verbatim against the guide it names" in rule
    assert "supplied at step 4" in rule
    assert "makes the basis `judgement`" in rule


def test_step8_should_gate_by_basis_rather_than_role():
    """Test which findings may gate is decided by evidence, not by lens.

    Given:
        Step 8's basis rule.
    When:
        It is read.
    Then:
        Defect and criterion findings should be allowed in Tier 1 whichever
        role raised them, QA and docs included; rule findings should follow
        the raising role's Blocking policy, which may declare them
        advisory-only.
    """
    # Arrange
    rule = _verify_basis_rule()

    # Act & assert
    assert "follows basis, not role" in rule
    assert re.search(r"`defect` and `criterion` findings MAY sit in Tier 1", rule)
    assert "QA and docs" in rule
    assert "`rule` findings follow the raising role's **Blocking policy**" in rule
    assert "advisory-only" in rule


def test_step8_should_escalate_rather_than_demote_a_blocking_finding_without_a_valid_basis():
    """Test a weak basis never removes a finding from the predicate silently.

    Given:
        A blocking finding whose basis is judgement, missing, or failed its
        quote check.
    When:
        Step 8's basis rule is read.
    Then:
        It should escalate the finding with an Escalated line, leave it in
        Tier 1, and forbid demoting it silently.
    """
    # Arrange
    rule = _verify_basis_rule()

    # Act & assert
    assert "`judgement`, missing or failed its check MUST be **escalated**" in rule
    assert "`**Escalated:** <reason>` line, the finding left in Tier 1" in rule
    assert "never demoted silently" in rule


def test_step8_should_keep_a_carried_unrecorded_finding_in_its_tier():
    """Test findings that predate the basis are not escalated retroactively.

    Given:
        A carried finding written before the Basis field existed.
    When:
        Step 8's basis rule is read.
    Then:
        It should treat the finding as `unrecorded` and keep its tier.
    """
    # Arrange
    rule = _verify_basis_rule()

    # Act & assert
    assert "`unrecorded`" in rule
    assert "keeps its tier" in rule


def test_criterion_should_be_unavailable_in_paths_mode():
    """Test a basis with nothing to quote is not offered in paths mode.

    Given:
        Paths mode has no originating issue.
    When:
        Step 8's basis rule and the reviewer brief are read.
    Then:
        Step 8 should state `criterion` is unavailable in paths mode and the
        brief should mark it as PR mode only.
    """
    # Act & assert
    assert "**(paths mode)** `criterion` is unavailable" in _verify_basis_rule()
    assert "**`criterion`** *(PR mode)*" in _basis_bullet()


def test_a_defect_close_should_require_a_pin_in_the_invariants_and_step8():
    """Test a defect finding closes by machine, not by agreement.

    Given:
        Two copies of the same model agreeing is weak evidence, and a test
        result is not.
    When:
        The invariants' blocking-removal rule and step 8's pin rule are read.
    Then:
        Both should require a pin that fails at the tree where the finding
        was raised and passes at HEAD, state reviewer agreement is neither
        needed nor sufficient, locate the raised tree in the round metadata,
        and refuse a close with no pin, a pin that passes at the raised tree,
        or a raised tree that no longer exists.
    """
    # Arrange
    invariant = next(
        line
        for line in _invariants().splitlines()
        if "MUST NOT apply a `reject` to a **blocking** finding" in line
    )
    pin = _line(_step8(), "- **A `defect` close is verified by machine**")
    gate = _line(_step8(), "- **A blocking finding leaves the termination predicate")
    tail = _step8()[_step8().index(pin) :]

    # Act & assert
    assert "closes **by machine**" in invariant
    assert "fails at the tree where it was raised and passes at HEAD" in invariant
    assert "neither needed nor sufficient" in invariant
    assert "MUST fail at the tree where the finding was raised" in pin
    assert "and pass at HEAD" in pin
    assert "`tree` in the `.meta.json`" in pin
    assert "earliest round whose tiers carry the id" in pin
    assert "two reviewers agreeing do not settle it" in gate
    assert "no pin, a pin that passes at the raised tree, a tree that no longer exists" in tail


def test_a_defect_close_should_quote_the_pin_failure_and_refuse_unrelated_ones():
    """Test a pin that fails for an unrelated reason does not close a finding.

    Given:
        The raised tree is materialized into a bare directory, where an
        import error or a missing tool also makes a pin "fail".
    When:
        Step 8's pin rule is read.
    Then:
        It should require the pin's failing output at the raised tree to be
        quoted in the Closed this round entry, and state that a failure which
        is not the defect does not verify the close but routes to the user.
    """
    # Arrange
    pin = _line(_step8(), "- **A `defect` close is verified by machine**")
    tail = _step8()[_step8().index(pin) :]

    # Act & assert
    assert "the pin's failing output at the raised tree, quoted" in tail
    assert "A failure that is not the defect the finding describes" in tail
    assert "an import error, a missing tool, environment or generated file" in tail
    assert "route it to the user at step 9" in tail


def test_the_pin_block_should_run_the_pin_at_both_trees():
    """Test the pin block carries the whole check, not just the extraction.

    Given:
        The check that decides a machine close.
    When:
        Step 8's pin command block is read.
    Then:
        It should overlay the pin files from HEAD, refuse a pin that passes
        at the raised tree or fails at HEAD, and remove its directory.
    """
    # Arrange
    block = _pin_block()

    # Act & assert
    assert "git archive HEAD -- <pin files>" in block
    assert "pin passes at the raised tree" in block
    assert "pin fails at HEAD" in block
    assert "trap 'rm -rf \"$raised\" \"$head\"' EXIT" in block


def test_the_pin_block_should_read_committed_state_from_the_repository_top():
    """Test both halves of the pin check read committed trees.

    Given:
        An uncommitted pin is missing at the raised tree and "fails" there,
        and a working-tree HEAD run passes beside an uncommitted fix; a
        block run below the top extracts only a subtree.
    When:
        Step 8's pin command block and its bullet are read.
    Then:
        The block should change to the repository top, refuse a pin file
        not committed at HEAD, and run the HEAD half in an extraction; the
        bullet should require repository-relative, committed pins.
    """
    # Arrange
    block = _pin_block()
    pin = _line(_step8(), "- **A `defect` close is verified by machine**")

    # Act & assert
    assert block.lstrip().startswith('cd "$(git rev-parse --show-toplevel)"')
    assert 'git cat-file -e "HEAD:$f"' in block
    assert "is not committed at HEAD" in block
    assert 'git archive HEAD | tar -x -C "$head"' in block
    assert '(cd "$head" && <pin command>)' in block
    assert "repository-relative, and the pin MUST be committed" in pin


def test_the_removal_gate_should_name_pending_confirmation_only_in_iterate_mode():
    """Test the invariant and step 10 say what iterate mode does with the gate.

    Given:
        The invariant and step 10 say an uncorroborated blocking removal
        stops at step 9, which iterate mode replaces with the Pending
        confirmation ledger.
    When:
        The re-review assembly is built with and without iterate mode.
    Then:
        The iterate assembly's invariant and step 10 should name Pending
        confirmation; the non-iterate assembly's should not.
    """
    # Arrange
    heading = "### 10. Write the review document"
    gate = "- MUST write the document autonomously as the final step"

    # Act
    iterate = review_phase(None, rereview=True, iterate=True)
    plain = review_phase(None, rereview=True)

    # Assert
    for text, expected in ((iterate, True), (plain, False)):
        step10 = _section(text, heading)
        invariant = text[text.index(gate) : text.index("\n- MUST NOT overwrite")]
        assert ("**Pending confirmation**" in step10) is expected
        assert ("**Pending confirmation**" in invariant) is expected


def test_the_pin_block_should_refuse_a_raised_tree_that_is_gone():
    """Test the pin block stops rather than archiving nothing.

    Given:
        `git archive` of a missing tree prints an error but the pipeline
        exits with `tar`'s status, leaving an empty directory in which any
        pin "fails at the raised tree".
    When:
        Step 8's pin command block is read.
    Then:
        It should check the raised tree exists before archiving it, and
        exit non-zero naming the user as where the close goes.
    """
    # Arrange
    block = _pin_block()

    # Act & assert
    assert block.index('git cat-file -e "<raised tree>^{tree}"') < block.index(
        "git archive"
    )
    assert "exit 1" in block
    assert "to the user" in block


def test_the_pin_block_should_count_only_exit_one_as_a_failure_at_the_raised_tree():
    """Test the block, not the prose after it, tells a failure from an error.

    Given:
        The block overlays HEAD's pin files onto the raised tree, so a pin
        that imports what the fix introduced errors there rather than fails.
    When:
        Step 8's pin block is read.
    Then:
        The block should capture and print the raised-tree output, treat
        only exit 1 as failing, and route any other non-zero status to the
        user.
    """
    # Arrange
    block = _pin_block()

    # Act & assert
    assert 'rc=$?' in block
    assert 'printf \'%s\\n\' "$out"' in block
    assert '[ "$rc" -eq 1 ]' in block
    assert "route this close to the user" in block


def test_the_pin_block_should_end_with_a_candidate_rather_than_a_verification():
    """Test the block's last line asks for confirmation.

    Given:
        The block checks exit statuses only, not what failed.
    When:
        Step 8's pin block is read.
    Then:
        It should not announce a verification, and should ask for the
        quoted failure to be confirmed as the defect.
    """
    # Arrange
    block = _pin_block()

    # Act & assert
    assert "pin verified" not in block
    assert "confirm the quoted failure is the defect" in block


def test_the_pin_bullet_should_require_exit_one_and_state_the_defect_rule():
    """Test the bullet holds the pin command to the block's status rule.

    Given:
        Only exit 1 counts as a failure at the raised tree.
    When:
        Step 8's pin bullet is read.
    Then:
        It should require the command to exit 1 on an assertion failure and
        put the not-the-defect rule immediately above the block.
    """
    # Arrange
    pin = _line(_step8(), "- **A `defect` close is verified by machine**")

    # Act & assert
    assert "MUST exit 1 on an assertion failure" in pin
    assert pin.endswith("MUST NOT verify the close:")


def test_the_pin_block_should_skip_the_overlay_for_a_command_pin():
    """Test a command artifact with no files can still close by machine.

    Given:
        `git archive HEAD --` with no paths archives the whole of HEAD.
    When:
        Step 8's pin bullet and block are read.
    Then:
        The block should guard the overlay on an empty pin-file list, and the
        bullet should say a command artifact has no pin files.
    """
    # Arrange
    block = _pin_block()
    pin = _line(_step8(), "- **A `defect` close is verified by machine**")

    # Act & assert
    assert '[ -z "<pin files>" ] || git archive HEAD -- <pin files>' in block
    assert "a command artifact has no pin files" in pin


def test_the_pin_command_should_resolve_its_environment_from_the_extracted_tree():
    """Test an editable install cannot make both halves run the live checkout.

    Given:
        In a src-layout project installed editable, `cd` into an extracted
        tree does not change what `import` resolves.
    When:
        Step 8's pin bullet, the text after its block and §R16 are read.
    Then:
        The bullet should forbid importing an installed or editable copy
        or a runner on `PATH`, naming the runner's group and `python -m`,
        the text should name a both-trees pass from that cause as a wrong
        command, and §R16 should no longer claim both halves read committed
        state.
    """
    # Arrange
    pin = _line(_step8(), "- **A `defect` close is verified by machine**")
    tail = _step8()[_step8().index(pin) :]
    rationale = RATIONALE.read_text()

    # Act & assert
    assert "resolve the project and its test runner from the directory it runs in" in pin
    assert "`uv run --group <group> python -m pytest …`" in pin
    assert "never an installed or editable copy or a runner on `PATH`" in pin
    assert "its environment imports the live checkout is a wrong command" in tail
    assert "both halves read committed state" not in rationale
    assert "What code a half runs is the command's, not the block's" in rationale


def test_the_phase_two_example_pin_should_name_the_runner_group_and_python_m():
    """Test the example close an agent copies follows the pin command's rule.

    Given:
        A test runner outside the dependency groups `uv run` syncs resolves
        from `PATH`, which may be an outer environment's.
    When:
        The phase-2 disposition block's sample close is read.
    Then:
        Its pin command should name the runner's group and run it as a
        module, and no sample line should give a bare `uv run pytest`.
    """
    # Arrange
    sample = [
        line for line in _step7().splitlines() if re.match(r">\s+[A-Z]\d+\s*\|", line)
    ]

    # Act
    close = next(line for line in sample if "pin command:" in line)

    # Assert
    assert "pin command: uv run --group test python -m pytest tests/test_x.py" in close
    assert not any("uv run pytest" in line for line in sample)


def test_the_consolidator_should_confirm_the_pin_exercises_the_defect():
    """Test a pin the implementer wrote is read before it closes a finding.

    Given:
        A pin asserting the remediation's own wording fails at the raised
        tree and passes at HEAD whether or not the defect is fixed.
    When:
        The text after step 8's pin block is read.
    Then:
        It should require the consolidator to confirm the pin exercises the
        behaviour the Issue describes, name a tautological pin as not
        verifying, and record a `pin exercises` note, for which the
        template's closed-by-pin line has a slot.
    """
    # Arrange
    pin = _line(_step8(), "- **A `defect` close is verified by machine**")
    tail = _step8()[_step8().index(pin) :]
    closed = _line(TEMPLATE.read_text(), "- `<id>` — <title> (`<reference>`) — closed by pin")

    # Act & assert
    assert "confirm it exercises the behaviour the finding's Issue describes" in tail
    assert "tautological pin" in tail
    assert "`pin exercises: …` note" in tail
    assert "pin exercises: <one line>" in closed


def test_the_brief_should_label_each_guide_with_the_source_a_rule_basis_names():
    """Test a reviewer is handed the label a rule basis must name.

    Given:
        `sdlc://agents-md` serves the sdlc package's own AGENTS.md, not the
        reviewed project's, and step 8 checks a rule quote against the guide
        it names.
    When:
        The brief's guide slot, its rule basis, step 8's check and the
        template's basis shape are read.
    Then:
        The slot should label AGENTS.md by its repository path and never as
        `sdlc://agents-md`, the rule basis should admit a path, step 8 should
        check a path-labelled guide against the checkout, and the template's
        rule shape should take a URI or a path.
    """
    # Arrange
    brief = _reviewer_brief()
    slot = _line(brief, "> - The project guides to review against")
    basis_item = _line(brief, "> - **Record each finding's basis**")
    check = _line(_step8(), "- **Verify each basis, then gate by it**")
    basis = _line(TEMPLATE.read_text(), "**Basis:** <defect")

    # Act & assert
    assert "AGENTS.md by its repository path" in slot
    assert "sdlc://agents-md" not in slot
    assert "or its repository path for a project file that has no URI" in basis_item
    assert "is checked against the checkout" in check
    assert "(`<guide URI or path>`)" in basis


def test_the_brief_should_state_the_defect_artifact_contract():
    """Test a reviewer is told the contract its defect artifact is held to.

    Given:
        Step 8 and the loop run a defect artifact from the repository top,
        under the pin command's environment and exit-status rules.
    When:
        The brief's basis item is read.
    Then:
        It should say the artifact runs from the repository top against
        committed files, resolves the project and its test runner there
        through the runner's group and `python -m`, and exits 1 when the
        defect is present.
    """
    # Arrange
    basis_item = _line(_reviewer_brief(), "> - **Record each finding's basis**")

    # Act & assert
    assert "run from the repository top against committed files" in basis_item
    assert "(`uv run --group <group> python -m pytest …`)" in basis_item
    assert "exiting 1 when the defect is present" in basis_item


def test_a_defect_basis_should_be_run_by_the_reviewer_and_checked_by_the_consolidator():
    """Test the strongest basis is not accepted on a reviewer's word.

    Given:
        Outside iterate mode nothing executes a `defect` artifact.
    When:
        The brief's basis bullet and step 8's basis rule are read.
    Then:
        The brief should ask the reviewer to run the artifact and quote its
        failing output; step 8 should check, without running it, that the
        artifact exists and the output is quoted, and make one that fails
        the check a `judgement` basis with the reason.
    """
    # Arrange
    bullet = _basis_bullet()
    rule = _verify_basis_rule()

    # Act & assert
    assert "run it if you can and quote its failing output" in bullet
    assert "Check each `defect` without running it" in rule
    assert "exists in the checkout" in rule
    assert "`artifact not found`" in rule
    assert "`no failing output`" in rule


def test_the_phase_two_message_should_return_a_pin_in_the_block_s_shape():
    """Test a defect close carries the two values the pin block takes.

    Given:
        The pin block needs exact `<pin files>` and `<pin command>`, and the
        re-review runs in a different session from the remediation.
    When:
        The phase-2 message is read.
    Then:
        It should ask for a `defect` close's pin as `pin files` and
        `pin command`, read from the remediation commit's `Pin:` line.
    """
    # Arrange
    step7 = _step7(review_phase(None, rereview=True))
    line = _line(step7, "> - Ask two separate questions of each seeded finding")

    # Act & assert
    assert "`pin files: <paths>; pin command: <command>`" in line
    assert "`Pin:` line in `git log`" in line


def test_step9_should_route_an_unverified_defect_close_to_the_user():
    """Test a defect close without a verified pin is not applied unaided.

    Given:
        Step 9's list of blocking closes needing confirmation.
    When:
        It is read.
    Then:
        It should list every blocking defect close whose pin was not
        verified, whatever its reviewer count, and never list a verified pin.
    """
    # Arrange
    entry = next(
        line for line in _step9().splitlines() if "List every **blocking** `close`" in line
    )

    # Act & assert
    assert "every blocking **`defect`** close whose pin step 8 did not verify" in entry
    assert "whatever its reviewer count" in entry
    assert "a verified pin is never listed" in entry


def test_the_phase_two_message_should_ask_both_verification_questions():
    """Test verification separates execution from strategy.

    Given:
        The phase-2 message and its disposition block.
    When:
        They are read.
    Then:
        The message should ask whether the remediation was applied and
        whether the finding still holds, and the block should carry an
        `applied` field with a value on every sample line.
    """
    # Arrange
    step7 = _step7()
    fields = next(line for line in step7.splitlines() if "`|`-separated fields" in line)
    sample = [
        line
        for line in step7.splitlines()
        if re.match(r">\s+[A-Z]\d+\s*\|", line)
    ]

    # Act & assert
    assert "**was its stated remediation applied?**" in step7
    assert "**does the finding still hold?**" in step7
    assert fields.startswith(">   Five `|`-separated fields")
    assert "whether its stated remediation was applied (`yes`, `no`, or `—`" in fields
    assert sample, "no sample disposition lines"
    for line in sample:
        cells = [cell.strip() for cell in line.lstrip("> ").split("|")]
        assert len(cells) == 5, line
        assert cells[2] in ("yes", "no", "—"), line


def test_step8_should_classify_each_carry_by_its_two_answers():
    """Test a carried finding is attributed to execution or to strategy.

    Given:
        Step 8's carry classification.
    When:
        It is read.
    Then:
        A carry whose remediation was not applied should be an execution
        failure, one whose remediation was applied a wrong strategy, recorded
        per finding in the round's cross-cutting section.
    """
    # Arrange
    rule = _line(_step8(), "- **Classify each carry by its two answers**")

    # Act & assert
    assert "not `applied` is an execution failure" in rule
    assert "strategy was wrong" in rule
    assert "cross-cutting section" in rule


def test_the_iterate_rules_should_execute_defect_artifacts_and_escalate_unconfirmed_ones():
    """Test the loop runs every defect artifact and never demotes on a pass.

    Given:
        The iterate-fenced rules.
    When:
        They are read.
    Then:
        They should execute every defect artifact against HEAD's committed
        files, extracted as the pin block's HEAD half is from the repository
        top into a directory it removes, print the artifact's exit status
        with its output, count only exit 1 as the defect's failure, and
        escalate, not demote, one that passes or errors, naming which.
    """
    # Arrange
    rules = _iterate_spans()

    # Act & assert
    assert "Execute every other `defect` artifact against HEAD's committed files" in rules
    assert 'out=$(cd "$head" && { <artifact>; } 2>&1); rc=$?' in rules
    assert 'echo "review: artifact output at HEAD (exit $rc):"' in rules
    assert 'cd "$(git rev-parse --show-toplevel)"; head=$(mktemp -d); trap \'rm -rf "$head"\' EXIT' in rules
    assert "Only exit 1 showing the defect confirms it" in rules
    assert "`**Escalated:** unconfirmed — <artifact> passed at <sha>`" in rules
    assert "`**Escalated:** unconfirmed — <artifact> errored (exit <n>) at <sha>`" in rules
    assert "not demoted" in rules


def test_the_template_should_carry_both_unconfirmed_reasons():
    """Test the template's escalation reasons match the iterate execution.

    Given:
        The iterate execution escalates a passing and an erroring artifact
        with different reasons.
    When:
        The template's Escalated line is read.
    Then:
        It should carry both reasons.
    """
    # Arrange
    escalated = _line(TEMPLATE.read_text(), "**Escalated:** <Only when escalated")

    # Act & assert
    assert "`unconfirmed — <artifact> passed at <sha>`" in escalated
    assert "`unconfirmed — <artifact> errored (exit <n>) at <sha>`" in escalated


def test_the_iterate_execution_should_supersede_the_static_defect_check():
    """Test an unrun defect artifact is run by the loop, not relabelled.

    Given:
        The brief lets a reviewer name a defect artifact it could not run,
        and step 8's static check relabels one with no quoted output.
    When:
        The iterate-fenced rules are read.
    Then:
        They should say execution supersedes the static check and that the
        artifact's output becomes the failing output.
    """
    # Arrange
    rules = _iterate_spans()

    # Act & assert
    assert "Execution supersedes the static check above" in rules
    assert "is run rather than relabelled" in rules


def test_the_iterate_rules_should_gate_advisories_and_bar_judgement():
    """Test the loop's predicate cannot be emptied by re-tiering.

    Given:
        The iterate-fenced rules.
    When:
        They are read.
    Then:
        Judgement findings should never gate, an unescalated blocking one
        should still hold the run, advisory findings should gate only on a
        defect or criterion basis, and every removal gate should apply to
        them where the Pending confirmation ledger is defined.
    """
    # Arrange
    rules = _iterate_spans()

    # Act & assert
    assert "`judgement` findings never gate" in rules
    assert "one left unescalated still holds the run" in rules
    assert "Advisory findings gate only on a `defect` or `criterion` basis" in rules
    pending = _line(rules, "- **(iterate)** Nothing stops for the user mid-loop.")
    assert "Every removal gate in this step and step 9 applies to a gating advisory" in pending


def test_the_iterate_rules_should_record_removals_for_the_batched_confirmation():
    """Test the loop defers every user question to one batch at loop end.

    Given:
        The iterate-fenced rules in steps 8 and 9.
    When:
        They are read.
    Then:
        They should record every escalation and every gated removal in a
        cumulative Pending confirmation section in the shape the parser
        reads, forbid reporting clean while it holds an entry, and replace
        step 9's STOP with that record.
    """
    # Arrange
    rules = _iterate_spans()

    # Act & assert
    assert "cumulative `## Pending confirmation` section" in rules
    assert "`` - `<id>` — <close|reject|re-tier|escalated|deferred> — <evidence> ``" in rules
    assert "MUST NOT report clean while the section holds an entry" in rules
    assert "Do not STOP: record every entry of the three lists" in rules
    assert "restored to its tier" in rules


def test_the_iterate_step9_should_record_gating_advisory_removals():
    """Test a gating advisory's removal reaches Pending confirmation.

    Given:
        Step 9's three lists name blocking findings only, and a sentence in
        the re-review span says advisory dispositions never gate.
    When:
        Step 9 of the iterate and the ordinary re-review assemblies is read.
    Then:
        The iterate step 9 should name gating advisories among the entries it
        records and except them from the never-gate sentence; the ordinary
        one should carry neither.
    """
    # Arrange
    def step9(text: str) -> str:
        return _section(text, "### 9. Finalize the consolidated document")

    iterate = step9(review_phase(None, rereview=True, iterate=True))
    ordinary = step9(review_phase(None, rereview=True))

    # Act & assert
    assert "of the same three lists over every **gating advisory**" in iterate
    assert "Except a gating advisory's removal, which takes the gates above" in iterate
    assert "gating advisory" not in ordinary


def test_the_iterate_rules_should_apply_an_uncorroborated_removal_provisionally():
    """Test the iterate notes lift the carry default the invariant states.

    Given:
        The re-review invariant treats an uncorroborated removal as carry.
    When:
        The iterate-fenced rules are read.
    Then:
        The invariant's iterate note and step 9's should say the removal is
        applied provisionally and recorded instead of treated as carry.
    """
    # Arrange
    rules = _iterate_spans()

    # Act & assert
    assert "the removal is applied provisionally and recorded in **Pending confirmation** instead of treated as **carry**" in rules
    assert "An uncorroborated removal is applied provisionally and recorded there, not treated as **carry**" in rules


def test_the_iterate_rules_should_define_an_escalation_entrys_outcomes():
    """Test the batched confirmation knows what answering an escalation does.

    Given:
        An escalated finding never left its tier, so "restored" does not
        apply to it.
    When:
        The iterate Pending confirmation bullet is read.
    Then:
        It should say confirming a judgement escalation keeps the finding
        non-gating, declining one makes it gate again, and a deferred entry
        confirmed gates again under a Confirmed by user line while one
        declined is rejected.
    """
    # Arrange
    pending = _line(_iterate_spans(), "- **(iterate)** Nothing stops for the user mid-loop.")

    # Act & assert
    assert "Confirming a `judgement` escalation accepts that it does not gate" in pending
    assert "restates its basis as `judgement`" not in pending
    assert "declining one makes it gate again" in pending
    assert "with `**Confirmed by user:** <round>` and it gates again" in pending
    assert "**declined** moves it to `Rejected in earlier passes`" in pending


def test_the_iterate_rules_should_freeze_gating_scope():
    """Test the frozen gating scope is stated and active.

    Given:
        Findings now record an origin.
    When:
        The iterate-fenced rules are read.
    Then:
        From round 3 a new latent finding should gate only on a defect or
        criterion basis, the round tool recording any other as debt, and
        the rule should no longer say it is inactive.
    """
    # Arrange
    rules = _iterate_spans()

    # Act & assert
    assert "From round 3 a new finding whose origin is `latent`" in rules
    assert "gates only on a `defect` or `criterion` basis" in rules
    assert "the round tool records any other as debt" in rules
    assert "inactive until findings record an origin" not in rules


def _origin_rule() -> str:
    return _line(_iterate_spans(), "- **(iterate)** Give every finding an `**Origin:**` line")


def test_the_origin_rule_should_make_round_1_baseline_and_keep_earlier_origins():
    """Test round 1 is baseline and carried or restored findings keep their origin.

    Given:
        The iterate-fenced origin rule at step 8.
    When:
        It is read.
    Then:
        Round 1 should be `baseline`, and a carried or restored finding
        should keep the origin recorded earlier.
    """
    # Arrange
    rule = _origin_rule()

    # Act & assert
    assert "Round 1: `baseline`" in rule
    assert re.search(r"carried[^.;]*keeps", rule)
    assert re.search(r"restored[^.;]*earlier round", rule)


def test_the_origin_rule_should_show_one_concrete_origin_request():
    """Test the origin call shows a finding object with its values, `held` included.

    Given:
        The iterate-fenced origin rule at step 8.
    When:
        It is read.
    Then:
        It should call sdlc_iterate_origin with an example object carrying
        the bare basis word, the omission flag and `held`, and put the
        probe answers in that finding's `held`.
    """
    # Arrange
    rule = _origin_rule()

    # Act & assert
    assert "`sdlc_iterate_origin(<N>," in rule
    for token in ('"basis": "defect"', '"omission": false', '"held": {}', "`basis` the bare word"):
        assert token in rule, token
    assert "`held` on that finding's object" in rule


def test_the_origin_rule_should_define_omission_by_what_the_finding_reports():
    """Test the omission flag is defined by the finding, not by a touched commit.

    Given:
        The iterate-fenced origin rule at step 8.
    When:
        It is read.
    Then:
        It should define `omission` as a change that should have been made
        and was not, and never by `(no commit — omission)`.
    """
    # Arrange
    rule = _origin_rule()

    # Act & assert
    assert "`omission` true when the finding reports a change that should have been made and was not" in rule
    assert "(no commit — omission)" not in rule


def test_the_origin_rule_should_call_the_tool_once_ids_are_assigned():
    """Test the origin call waits for the ids it echoes.

    Given:
        The iterate-fenced origin rule at step 8.
    When:
        It is read.
    Then:
        It should defer the call until "Assign stable IDs" has run.
    """
    # Act & assert
    assert 'once "Assign stable IDs" below has given them ids' in _origin_rule()


def test_the_origin_rule_should_accept_undetermined_and_hide_origin_from_phase_1():
    """Test the consolidator never guesses and phase-1 reviewers never see origin.

    Given:
        The iterate-fenced origin rule at step 8.
    When:
        It is read.
    Then:
        `undetermined (<reason>)` should be an answer, and only phase-1
        reviewers should be denied an origin.
    """
    # Arrange
    rule = _origin_rule()

    # Act & assert
    assert "`undetermined (<reason>)` is an answer" in rule
    assert "Phase-1 reviewers are never given an origin" in rule
    assert "No reviewer is given an origin." not in rule


def test_the_origin_rule_should_resend_only_the_probed_findings_until_each_has_an_origin():
    """Test the origin round trip names what to resend and when it ends.

    Given:
        The iterate-fenced origin rule at step 8.
    When:
        It is read.
    Then:
        It should resend only the findings whose line was `check:`, treat an
        `origin:` line as final, and end when every finding has one.
    """
    # Arrange
    rule = _origin_rule()

    # Act & assert
    assert re.search(r"[Rr]esend only[^.]*`check:`", rule)
    assert re.search(r"`origin:` line is final", rule)
    assert re.search(r"ends when every finding has one", rule)


def test_the_origin_rule_should_require_a_quoted_line_for_a_judged_answer():
    """Test a judged `held` answer records the line it rests on.

    Given:
        The iterate-fenced origin rule at step 8.
    When:
        It is read.
    Then:
        A judged `latent` should cite a quoted line where the finding held,
        and a judged regression one where it did not.
    """
    # Arrange
    rule = _origin_rule()

    # Act & assert
    assert 'held at <sha7>: "' in rule
    assert 'absent at <sha7>: "' in rule


def test_the_reviewer_brief_should_carry_no_origin():
    """Test phase-1 reviewers never see origin.

    Given:
        The phase-1 reviewer brief.
    When:
        It is read.
    Then:
        It should name no origin, origin line or origin tool.
    """
    # Act & assert
    assert not re.search(r"\borigins?\b", _reviewer_brief(), flags=re.IGNORECASE)


def test_the_dispositions_rule_should_reach_only_an_iterate_re_review():
    """Test the dispositions section is asked for only on a loop's re-review.

    Given:
        The review skill assembled for each mode.
    When:
        The dispositions rule is looked for.
    Then:
        It should appear only when assembled for both re-review and iterate.
    """
    # Arrange
    marker = "Write the `## Dispositions this round` section"

    # Act
    assembled = {
        (rereview, iterate): marker in review_phase(None, rereview=rereview, iterate=iterate)
        for rereview in (False, True)
        for iterate in (False, True)
    }

    # Assert
    assert assembled == {(False, False): False, (False, True): False, (True, False): False, (True, True): True}


def _dispositions_rule() -> str:
    return _line(review_phase(None, rereview=True, iterate=True), "- **(iterate, re-review)** Write the `## Dispositions this round` section")


@pytest.mark.parametrize(
    "level",
    ["`unanimous` (every reviewer dispatched it", "`majority` (more than half)", "`split`", "`missing` (none, disposition `unexamined`)"],
)
def test_the_dispositions_rule_should_define_each_agreement_level(level):
    """Test the dispositions rule defines every agreement level.

    Given:
        The iterate re-review rule for the dispositions section.
    When:
        It is read.
    Then:
        It should define the level.
    """
    # Act & assert
    assert level in _dispositions_rule()


def test_the_dispositions_rule_should_restore_a_reverted_closure_from_an_earlier_round():
    """Test a closed finding whose remediation was reverted is restored with its body.

    Given:
        The iterate re-review rule for the dispositions section.
    When:
        It is read.
    Then:
        A `Reverted remediations:` finding should be restored as a reopen,
        its body fetched with sdlc_review_findings from an earlier round.
    """
    # Arrange
    rule = _dispositions_rule()

    # Act & assert
    assert "`Reverted remediations:`" in rule
    assert "as a reopen" in rule
    assert "`sdlc_review_findings(<the latest earlier round that held it open>, [<id>])`" in rule


def test_the_dispositions_rule_should_move_a_reverted_findings_selection():
    """Test the consolidator moves a reverted finding's `[x]` off the reverted option.

    Given:
        The iterate re-review rule for the dispositions section.
    When:
        It is read.
    Then:
        Every finding the directive names, restored or carried, should have
        its `[x]` moved to an untried `[ ]` alternative and its revert noted.
    """
    # Arrange
    rule = _dispositions_rule()

    # Act & assert
    assert "restored or carried, move the `[x]` off the option the reverted commit implemented" in rule
    assert "untried `[ ]` alternative" in rule
    assert "note the revert on the finding" in rule


def test_the_dispositions_rule_should_route_an_applied_tie_to_the_commits():
    """Test a tied `applied` answer falls back to the remediation commits.

    Given:
        The iterate re-review rule for the dispositions section.
    When:
        It is read.
    Then:
        A tie should record `applied —`, which the `Remediates:` commits
        decide.
    """
    # Arrange
    rule = _dispositions_rule()

    # Act & assert
    assert re.search(r"tie[^.]*`applied —`[^.]*`Remediates:`", rule)


def test_the_template_should_fence_its_iterate_only_fields():
    """Test the origin line and dispositions section sit inside iterate fences.

    Given:
        The review template.
    When:
        Its iterate spans are read.
    Then:
        Both the Origin line and the Dispositions this round section should
        be inside them, and nowhere outside.
    """
    # Arrange
    depths = list(_iterate_depths(TEMPLATE.read_text()))

    # Act
    inside = "\n".join(line for line, depth in depths if depth)
    outside = "\n".join(line for line, depth in depths if not depth)

    # Assert
    assert "**Origin:**" in inside and "**Origin:**" not in outside
    assert "## Dispositions this round" in inside and "## Dispositions this round" not in outside


def test_step11_should_surface_every_escalation():
    """Test an escalation reaches the user in every mode.

    Given:
        Escalation hands a basis question to the user instead of demoting.
    When:
        Step 11 is read.
    Then:
        It should list every escalated finding with its reason, in either
        mode, outside the re-review fence.
    """
    # Arrange
    step11 = _section(_skill_text(), "### 11. Prompt the user with next steps")
    line = _line(step11, "Then, in either mode, list every finding carrying")

    # Act & assert
    assert "`**Escalated:**` line, with its reason" in line
    assert line in review_phase(None, rereview=False)


def test_the_template_should_carry_a_basis_on_every_finding_example():
    """Test every finding shape in the template records its basis.

    Given:
        The review template's finding examples in all three tiers.
    When:
        Each finding block is read.
    Then:
        Each should carry a Basis line directly after its Reference line.
    """
    # Arrange
    lines = TEMPLATE.read_text().splitlines()
    references = [
        i for i, line in enumerate(lines) if line.startswith("**Reference:**")
    ]

    # Act & assert
    assert references
    for index in references:
        assert lines[index + 1].startswith("**Basis:**"), lines[index + 1]


def test_the_template_should_carry_a_basis_legend_and_an_escalation_field():
    """Test the document explains the basis and has a slot for escalation.

    Given:
        The review template.
    When:
        Its legend and first finding are read.
    Then:
        The legend should define the four kinds, the gating by basis, the
        escalation and the `unrecorded` reading; the first finding should
        carry an optional Escalated line.
    """
    # Arrange
    template = TEMPLATE.read_text()
    legend = _line(template, "**Basis legend**")

    # Act & assert
    for kind in ("`defect`", "`criterion`", "`rule`", "`judgement`"):
        assert kind in legend, kind
    assert "may gate whichever role raised them" in legend
    assert "`**Escalated:**`" in legend
    assert "`unrecorded`" in legend
    assert "**Escalated:** <Only when escalated" in template


def test_the_template_should_carry_a_pending_confirmation_ledger():
    """Test the template has the ledger the parser reads.

    Given:
        The review template.
    When:
        Its sections are read.
    Then:
        It should carry a Pending confirmation section, marked iterate mode
        only, whose entries open with a backticked id.
    """
    # Arrange
    template = TEMPLATE.read_text()
    section = template[template.index("## Pending confirmation") :]
    section = section[: section.index("\n## ", 1)]

    # Act & assert
    assert "Iterate mode only" in section
    assert "cannot report clean" in section
    assert re.search(r"^- `<id>` — ", section, flags=re.MULTILINE)


def test_the_role_template_should_leave_basis_gating_to_the_authoring_skill():
    """Test how basis affects gating reaches the role author, not the reviewer.

    Given:
        A role document's body is interpolated into every phase-1 brief, and
        phase-1 reviewers are kept blind to how basis affects gating.
    When:
        The role template and the role skill's blocking-policy step are read.
    Then:
        The template should say nothing about basis; the step should tell
        the author the policy decides the tier of `rule` and `judgement`
        findings but cannot keep a `defect` or `criterion` one out of Tier 1,
        and forbid the role document from restating it.
    """
    # Arrange
    template = ROLE_TEMPLATE.read_text()
    step = _section(ROLE_SKILL.read_text(), "### 3. Define the blocking policy")

    # Act & assert
    assert not re.search(r"\bbasis\b|`defect`|`criterion`", template)
    assert "decides the tier of findings whose basis is `rule` or `judgement`" in step
    assert "advisory-only" in step
    assert "cannot keep a `defect` or `criterion` finding out of Tier 1" in step
    assert "MUST NOT restate how a finding's basis affects gating" in step


def test_agents_md_should_describe_basis_and_the_iterate_fence():
    """Test the canonical project document states the new behaviour.

    Given:
        AGENTS.md is the canonical statement of pipeline behaviour.
    When:
        It is read.
    Then:
        It should describe the Basis field and its four kinds, the iterate
        fence and how it is stripped, and closure of defects by pin.
    """
    # Arrange
    text = AGENTS.read_text()

    # Act & assert
    assert "`**Basis:** <kind> — <evidence>`" in text
    for kind in ("`defect`", "`criterion`", "`rule`", "`judgement`"):
        assert kind in text, kind
    assert "<!-- iterate:begin -->" in text
    assert "review_phase(…, iterate=False)" in text
    assert "## Pending confirmation" in text
    assert "closes **by machine**, on a pin" in text
    assert "fails at the tree where the finding was raised and passes at HEAD" in text


def test_agents_md_should_not_claim_a_blindness_self_review_lacks():
    """Test AGENTS.md scopes phase-1 blindness to the brief's instructions.

    Given:
        The brief interpolates the reviewed project's AGENTS.md, which in
        this repository states the gating and iterate rules.
    When:
        AGENTS.md and §R16 are read.
    Then:
        AGENTS.md should claim the rules stay out of the brief's
        instructions rather than out of every brief, and §R16 should record
        the self-review limitation.
    """
    # Arrange
    text = AGENTS.read_text()
    rationale = RATIONALE.read_text()

    # Act & assert
    assert "no phase-1 brief carries them" not in text
    assert "phase-1 reviewers are not told" not in text
    assert "out of the brief's instructions" in text
    assert "known limit of self-review" in rationale


# ---------------------------------------------------------------------------
# Finding facets
# ---------------------------------------------------------------------------


def test_step8_should_have_the_consolidator_record_the_facets():
    """Test step 8 tells the consolidator how to write each finding's facets.

    Given:
        Step 8 of the review skill.
    When:
        Its facets bullet is read.
    Then:
        It should call sdlc_review_facets with the ids, references and the
        round's metadata once every round, with an empty list when no finding
        needs facets, report an unresolved subsystem rather than drop it,
        write an Anchor only where one was returned, and have the
        consolidator and no reviewer assign the nature (or `none — <why>`).
    """
    # Act
    bullet = _line(_step8(), "- **Record the facets**")

    # Assert
    assert 'sdlc_review_facets([{"id": …, "reference": …}, …], "<Review metadata>")' in bullet
    assert "once every round" in bullet
    assert "`[]`" in bullet
    assert "`unresolved (<why>)`" in bullet and "never dropped" in bullet
    assert "`**Anchor:**` line only where it returned one" in bullet
    assert "`**Nature:**`" in bullet and "`none — <why>`" in bullet
    assert "no reviewer assigns one" in bullet


def test_step8_should_keep_a_carried_findings_facets_and_fill_missing_ones():
    """Test a carried finding keeps its facets, and one written before facets is given them.

    Given:
        Step 8 of the review skill.
    When:
        Its facets bullet is read.
    Then:
        It should say a carried finding keeps the facets it was written with,
        and that one with no Subsystem or Nature line is given them now.
    """
    # Act
    bullet = _line(_step8(), "- **Record the facets**")

    # Assert
    assert "A carried finding keeps the facets it was written with" in bullet
    assert re.search(r"no `\*\*Subsystem:\*\*` or `\*\*Nature:\*\*` line is given them now", bullet)


def test_step8_should_give_a_carried_finding_a_current_nature_for_one_outside_the_legend():
    """Test a carried finding written with a retired nature is given a current one.

    Given:
        Step 8 of the review skill, and its iterate-fenced nature rule.
    When:
        The facets bullet and the nature rule are read.
    Then:
        The facets bullet should give a carried finding whose Nature is not
        a value of the legend a current one, and the nature rule's "do not
        revise it afterwards" should except a value not in the legend.
    """
    # Act
    bullet = _line(_step8(), "- **Record the facets**")
    rule = _line(_iterate_spans(), "- **(iterate)** Assign every new finding's `**Nature:**` now")

    # Assert
    assert re.search(r"whose Nature is not a value of the legend is given a current one", bullet)
    assert re.search(r"do not revise it afterwards[^.]*unless its value is not in the legend", rule)


def test_the_nature_rule_should_fix_a_new_findings_nature_before_its_origin():
    """Test the iterate-only order: nature from the finding's own text, before attribution.

    Given:
        Step 8's iterate-fenced rules.
    When:
        The nature rule is read.
    Then:
        It should be its own bullet, placed immediately before the origin
        rule, giving each new finding's Nature from its own Issue text before
        any origin is attributed and not revising it afterwards.
    """
    # Arrange
    spans = _iterate_spans()

    # Act
    rule = _line(spans, "- **(iterate)** Assign every new finding's `**Nature:**` now")

    # Assert
    assert "from its own Issue text, before any origin is attributed" in rule
    assert "do not revise it afterwards" in rule
    assert spans.index(rule) < spans.index(_origin_rule())
    assert "`**Nature:**`" not in _origin_rule()


def test_step8_facets_bullet_should_drop_the_facets_of_a_finding_whose_reference_moved():
    """Test a finding moved to another file is given facets for its new reference.

    Given:
        Step 8 of the review skill.
    When:
        Its facets bullet is read.
    Then:
        It should say a finding whose Reference moved to another file loses
        its Subsystem and Anchor lines and is passed to the tool again.
    """
    # Act
    bullet = _line(_step8(), "- **Record the facets**")

    # Assert
    assert "`Reference` this round moved to another file" in bullet
    assert "loses its `**Subsystem:**` and `**Anchor:**` lines" in bullet


def test_step8_facets_bullet_should_say_what_to_do_on_a_refusal_and_without_metadata():
    """Test the facets call's refusal and the absent-metadata case are covered.

    Given:
        Step 8 of the review skill.
    When:
        Its facets bullet is read.
    Then:
        It should retry a `Facets not resolved:` refusal once and then write
        the refusal as an unresolved subsystem reported in step 11, and omit
        the metadata argument when no `Review metadata:` directive exists.
    """
    # Act
    bullet = _line(_step8(), "- **Record the facets**")

    # Assert
    assert "`Facets not resolved:`" in bullet and "retry once" in bullet
    assert "`**Subsystem:** unresolved (<the refusal>)`" in bullet
    assert "step 11" in bullet
    assert "With no `Review metadata:` directive, omit the second argument" in bullet


def test_step8_facets_bullet_should_apply_in_every_mode():
    """Test the facets rule is not fenced to iterate or re-review rounds.

    Given:
        The review skill assembled for a fresh ordinary round.
    When:
        It is searched for the facets bullet.
    Then:
        The bullet should be present.
    """
    # Act
    fresh = review_phase(None, rereview=False)

    # Assert
    assert "- **Record the facets** — once ids are assigned, call `sdlc_review_facets(" in fresh


@pytest.mark.parametrize("tier", ["## Tier 1 — Blocking", "## Tier 2 — Advisory", "## Tier 3 — Incidental"])
def test_review_template_should_give_every_tier_the_facet_lines(tier):
    """Test each tier's finding skeleton carries the Subsystem and Nature lines.

    Given:
        The review template.
    When:
        Each tier's section is read.
    Then:
        It should carry a `**Subsystem:**` and a `**Nature:**` line.
    """
    # Arrange
    template = TEMPLATE.read_text()
    start = template.index(tier)
    nxt = template.find("\n## ", start + len(tier))

    # Act
    section = template[start : nxt if nxt != -1 else len(template)]

    # Assert
    assert "**Subsystem:**" in section
    assert "**Nature:**" in section


def test_review_template_should_keep_the_facet_lines_outside_the_iterate_fence():
    """Test an ordinary round's template carries the facet lines, the Anchor's condition included.

    Given:
        The review template.
    When:
        Its iterate spans are removed.
    Then:
        The Subsystem, Nature and Anchor lines should remain, the Anchor
        written only when sdlc_review_facets returned one.
    """
    # Arrange
    template = TEMPLATE.read_text()

    # Act
    ordinary = re.sub(r"<!-- iterate:begin -->.*?<!-- iterate:end -->\n", "", template, flags=re.DOTALL)

    # Assert
    assert "**Subsystem:** <What `sdlc_review_facets` returned for the finding" in ordinary
    assert "**Nature:** <One value of the Nature legend, or `none — <why>`.>" in ordinary
    assert "**Anchor:** <Only when `sdlc_review_facets` returned one — the graph matched HEAD" in ordinary
    assert "Omit the line otherwise." in ordinary


# Which phases state each invariant, keyed by a phrase unique to it. A new
# invariant must be added here, which is the point: placing it is a decision
# about which call's return carries it, and an invariant no phase states is
# one no agent is ever shown.
_INVARIANT_PHASES = {
    "MUST NOT post anything to GitHub": {"dispatch", "register", "consolidate", "finalize"},
    "MUST write exactly one consolidated document **file** per invocation": {"dispatch", "finalize"},
    "MUST write the document autonomously as the final step": {"finalize"},
    "MUST NOT overwrite an existing review document": {"dispatch", "finalize"},
    "Every finding in the document MUST sit in the scope of the role": {"consolidate"},
    "MUST be assigned the **highest** severity": {"consolidate"},
    "the consolidator MUST pre-select the recommended remediation": {"consolidate"},
    "MUST build step 9's consolidated document by reading the `Seeded document:` file": {"consolidate", "finalize"},
    "MUST dispatch each reviewer in two turns": {"register"},
    "MUST NOT apply a `reject` to a **blocking** finding": {"consolidate", "finalize"},
    "A seeded finding nobody dispositioned MUST carry unchanged": {"consolidate"},
    "MUST fetch a finding's body with `sdlc_review_findings`": {"register", "consolidate"},
    "MUST NOT fabricate guide requirements": {"dispatch", "consolidate"},
    "MUST use the `understand-chat` skill": {"dispatch"},
}


def _invariant_bullets(text: str) -> list[str]:
    """The top-level bullets of a text's `## Invariants` section."""
    section = text.split("\n## Invariants\n", 1)[1].split("\n## ", 1)[0]
    return [line for line in section.splitlines() if line.startswith("- ")]


def test_review_skill_should_map_every_invariant_to_a_phase():
    """Test every invariant of the review skill has a phase that states it.

    Given:
        The review skill assembled whole, every re-review and iterate span
        kept, and the invariant-to-phase map.
    When:
        Each invariant bullet is matched against the map.
    Then:
        Every invariant should match exactly one entry, every entry should
        match an invariant, and every entry should name at least one phase.
    """
    # Arrange
    bullets = _invariant_bullets(review_phase(None, rereview=True, iterate=True))

    # Act
    matches = {b: [k for k in _INVARIANT_PHASES if k in b] for b in bullets}

    # Assert
    assert [b[:80] for b, keys in matches.items() if len(keys) != 1] == []
    assert sorted(k for keys in matches.values() for k in keys) == sorted(_INVARIANT_PHASES)
    assert all(_INVARIANT_PHASES.values())


@pytest.mark.parametrize("phase", PHASES)
def test_review_phase_should_state_exactly_the_invariants_mapped_to_it(phase):
    """Test each phase carries the invariants that govern it, and no others.

    Given:
        A phase of the review skill, assembled as an iterate re-review in
        each target mode.
    When:
        Its Invariants section is read.
    Then:
        It should state every invariant mapped to the phase and none mapped
        only to other phases.
    """
    for mode in ("pr", "paths"):
        # Act
        bullets = "\n".join(_invariant_bullets(review_phase(phase, rereview=True, iterate=True, mode=mode)))

        # Assert
        stated = {k for k in _INVARIANT_PHASES if k in bullets}
        assert stated == {k for k, phases in _INVARIANT_PHASES.items() if phase in phases}, mode


def test_review_phase_should_register_the_dispatch_before_spawning():
    """Test phase 1 records its reviewers with the server before dispatch.

    Given:
        The dispatch phase.
    When:
        Its step 7 and step 2 are read.
    Then:
        Step 7 should register every reviewer with sdlc_review_register
        and read its return before any is spawned; step 2's metadata should record the round
        token and say a resumed round reruns the block.
    """
    # Arrange
    text = review_phase("dispatch", rereview=True, iterate=False, mode="pr")

    # Act
    step7 = text.split("### 7.", 1)[1]
    step2 = text.split("#### Record the reviewed state (all modes)", 1)[1].split("\n### 3.", 1)[0]

    # Assert
    assert "**Register the dispatch, and read its return, before spawning any reviewer.**" in step7
    assert "sdlc_review_register(<Round token>, reviewers=[" in step7
    assert '"round_token": "<Round token>",' in step2
    assert "a resumed round MUST run it again" in step2


def test_review_phase_should_name_the_reviewer_model_where_an_iterate_re_review_spawns():
    """Test the re-review spawn instruction names the Agent call's model only in iterate mode.

    Given:
        The register phase of a re-review, assembled with and without
        iterate mode.
    When:
        The text after the Claude Code spawn sentence is read.
    Then:
        The iterate assembly should set the spawn's model from Reviewer
        model:, and the ordinary one should not.
    """
    # Arrange
    iterate = review_phase("register", rereview=True, iterate=True)
    plain = review_phase("register", rereview=True, iterate=False)
    spawn = "**Claude Code:** spawn a **`general-purpose`** subagent"

    # Act
    iterate_spawn = iterate.split(spawn, 1)[1].split("**Other LLM assistants:**", 1)[0]
    plain_spawn = plain.split(spawn, 1)[1].split("**Other LLM assistants:**", 1)[0]

    # Assert
    assert "Spawn each with `model` set from `Reviewer model:` (none for `inherit`)" in iterate_spawn
    assert "`model`" not in plain_spawn


def test_review_phase_should_relay_auto_accepted_decisions_in_an_iterate_phase_2_message():
    """Test the phase-2 message carries register's Auto-accepted: line only in iterate mode.

    Given:
        The register phase of a re-review, assembled with and without
        iterate mode.
    When:
        The phase-2 message template is read.
    Then:
        The iterate assembly should relay the Auto-accepted: line to the
        reviewer for checking, and the ordinary one should not mention it.
    """
    # Arrange
    iterate = review_phase("register", rereview=True, iterate=True)
    plain = review_phase("register", rereview=True, iterate=False)
    start = "The phase-2 message to each reviewer:"

    # Act
    iterate_message = iterate.split(start, 1)[1].split("Open your reply with a disposition block", 1)[0]
    plain_message = plain.split(start, 1)[1].split("Open your reply with a disposition block", 1)[0]

    # Assert
    assert "`sdlc_review_register` returned an `Auto-accepted:` line, verbatim" in iterate_message
    assert "raise one you judge wrong as a new finding naming it" in iterate_message
    assert "Auto-accepted" not in plain_message


def test_review_phase_should_have_finalize_seal_the_round_with_its_token():
    """Test phase 3 tells the writer to seal the round.

    Given:
        The finalize phase.
    When:
        Its intro is read.
    Then:
        It should say the header MUST carry the round token, and that the
        three readers refuse an unsealed round as `unsealed-round`.
    """
    # Act
    text = review_phase("finalize", rereview=True, iterate=False, mode="pr")

    # Assert
    assert "the header MUST carry on its `**Round token:**` line" in text
    for reader in ("`sdlc_implement --review`", "`sdlc_review --verify`", "`sdlc_iterate_round`"):
        assert reader in text, reader
    assert "`Refused (unsealed-round)`" in text


@pytest.mark.parametrize("rereview", [False, True], ids=["fresh", "rereview"])
def test_review_phase_should_check_the_round_token_line_before_the_write(rereview):
    """Test step 10 checks the header's token line at the write it governs.

    Given:
        The finalize phase, fresh or re-review.
    When:
        Its step 10 is read.
    Then:
        It should check the header's `**Round token:**` line against the
        `Round token:` directive before the file is written.
    """
    # Arrange
    text = review_phase("finalize", rereview=rereview, iterate=False, mode="pr")

    # Act
    step10 = _section(text, "### 10. Write the review document")

    # Assert
    check = step10.index("`**Round token:**` line carries the `Round token:` directive verbatim")
    assert check < step10.index("Then write the file")


@pytest.mark.parametrize("mode", ["pr", "paths"])
def test_review_phase_should_ask_the_brief_for_every_field_the_consolidation_contract_keeps(mode):
    """Test the reviewer brief's return shape names what step 8 is told to keep.

    Given:
        The dispatch phase in PR or paths mode.
    When:
        The brief's return-shape bullet and the consolidation contract are read.
    Then:
        Every per-finding field the contract keeps should be named in the
        return-shape bullet, the acceptance criterion included in PR mode.
    """
    # Arrange
    text = review_phase("dispatch", rereview=False, iterate=False, mode=mode)

    # Act
    shape = _line(text, "> - Return **structured findings only**")
    contract = _line(text, "**The consolidation contract.**")

    # Assert
    for field in ("title", "severity", "basis", "reference", "evidence"):
        assert field in contract, field
        assert field in shape, field
    if mode == "pr":
        assert "acceptance criterion" in contract
        assert "acceptance criterion" in shape


# ---------------------------------------------------------------------------
# Deferral of an unconfirmed defect (iterate)
# ---------------------------------------------------------------------------


def _execution_rule() -> str:
    return _line(_iterate_spans(), "- **(iterate)** Execute every other `defect` artifact against HEAD")


def _skip_rule() -> str:
    return _line(_iterate_spans(), "- **(iterate)** **Skip** two `defect` findings")


def _repair_rule(text: str | None = None) -> str:
    """The repair bullet with its quoted template and continuation paragraph."""
    lines = (text if text is not None else _iterate_spans()).splitlines()
    start = next(n for n, line in enumerate(lines) if line.startswith("- **(iterate)** Then make **one repair attempt**"))
    end = next(n for n in range(start + 1, len(lines)) if lines[n].startswith("- "))
    return "\n".join(lines[start:end])


def test_the_iterate_rules_should_state_the_skips_before_the_execution():
    """Test the two exemptions precede the instruction they narrow.

    Given:
        The iterate rules, where a confirmed deferral and a carried deferral
        are exempt from execution and repair.
    When:
        The skip bullet and the execution bullet are located.
    Then:
        The skip bullet should come first and name both exemptions.
    """
    # Arrange
    rules = _iterate_spans()

    # Act
    skip = _skip_rule()

    # Assert
    assert rules.index(skip) < rules.index(_execution_rule())
    assert "Confirmed by user" in skip
    assert "after repair" in skip
    assert "batched confirmation" in skip


def test_the_iterate_rules_should_make_one_repair_attempt_for_an_unconfirmed_defect():
    """Test an unconfirmed defect gets one corrected artifact before it is deferred.

    Given:
        The iterate execution rule escalates a defect whose artifact did not
        fail at HEAD, or was missing.
    When:
        The repair bullet is read.
    Then:
        It should follow the escalation, address the raising reviewers or,
        for a carried finding, the phase-2 reviewers, continue the same
        agent with SendMessage, and run the corrected artifact once.
    """
    # Arrange
    rules = _iterate_spans()

    # Act
    repair = _repair_rule()

    # Assert
    assert "**one repair attempt**" in repair
    assert rules.index(_execution_rule()) < rules.index(repair)
    assert "raised the finding this round" in repair
    assert "carried finding" in repair and "phase 2" in repair
    assert "SendMessage" in repair
    assert "consolidation contract" in repair


def test_the_repair_request_should_carry_the_run_rules_and_a_reply_shape():
    """Test the repair message is a template with a parseable reply.

    Given:
        The repair bullet.
    When:
        Its quoted message is read.
    Then:
        It should carry the id, the first run's exit status and output, the
        run rules, and a one-line Artifact or No artifact reply.
    """
    # Arrange
    repair = _repair_rule()

    # Act
    message = next(line for line in repair.splitlines() if line.strip().startswith("> Repair request for"))

    # Assert
    for token in ("`<id>`", "`<n>`", "`<output>`", "git archive HEAD", "exit 1", "may add no file"):
        assert token in message
    assert "`Artifact: <command>`" in message
    assert "`No artifact: <reason>`" in message


def test_the_iterate_rules_should_drop_the_escalation_when_the_repair_confirms():
    """Test a corrected artifact that fails confirms the defect.

    Given:
        The repair bullet.
    When:
        Its repair outcome is read.
    Then:
        A run that exits 1 showing the defect should confirm it, dropping the
        Escalated line and the escalated Pending confirmation entry, and quote
        the new output in the basis evidence.
    """
    # Arrange
    repair = _repair_rule()

    # Act
    confirming = repair[repair.index("confirms it") :].split(". Otherwise", 1)[0]

    # Assert
    assert "exits 1" in repair[: repair.index("confirms it")]
    assert "`**Escalated:**`" in confirming
    assert "`escalated` Pending confirmation entry" in confirming
    assert "basis evidence" in confirming


def test_the_iterate_rules_should_write_the_after_repair_reasons():
    """Test a failed repair is recorded as a deferral with what was run.

    Given:
        The repair bullet.
    When:
        Its failed-repair outcome is read.
    Then:
        It should write the after-repair reasons quoting every run, a
        no-corrected-artifact reason quoting the one run when there was no
        second, and make the finding a non-gating deferral.
    """
    # Arrange
    repair = _repair_rule()

    # Act & assert
    assert "`**Escalated:** unconfirmed after repair — <artifact> <passed|errored (exit <n>)|not found> at <sha>`" in repair
    assert "`artifact not found after repair — …`" in repair
    assert "quoting every run" in repair
    assert "no corrected artifact" in repair
    assert "quoting the one run" in repair
    assert "That finding is a **deferral**" in repair
    assert "does not gate" in repair


def test_the_iterate_rules_should_limit_the_unmessageable_repair_to_the_harness():
    """Test a skipped repair is only the harness's and is visible.

    Given:
        The repair bullet.
    When:
        Its no-second-run case is read.
    Then:
        It should close the no-second-run list on a harness that cannot
        continue an agent, and write the reason on the Escalated line.
    """
    # Arrange
    repair = _repair_rule()

    # Act
    cases = repair[repair.index("With no second run") :].split("write", 1)[0]

    # Assert
    assert "harness" in cases and "only those" in cases
    assert "reviewer could not be messaged" in repair


def test_the_iterate_rules_should_replace_the_escalated_entry_with_the_deferred_one():
    """Test a deferral holds one pending entry.

    Given:
        The repair bullet.
    When:
        Its deferral sentence is read.
    Then:
        It should say the deferred entry replaces the escalated one.
    """
    # Arrange
    repair = _repair_rule()

    # Act & assert
    assert "reads `deferred`" in repair
    assert "replaces the `escalated` entry" in repair
    assert "never sits beside it" in repair


def test_the_iterate_rules_should_keep_a_defect_basis_through_the_static_check():
    """Test the iterate rules keep a defect's basis that the static check would relabel.

    Given:
        The general static check, which relabels a missing artifact or one
        with no failing output as judgement.
    When:
        The iterate skip and execution bullets are read.
    Then:
        A missing artifact should keep basis defect and be escalated and
        repaired, and both skipped classes should be exempt from the static
        check.
    """
    # Arrange
    execution = _execution_rule()
    skip = _skip_rule()

    # Act
    supersedes = execution[execution.index("Execution supersedes the static check") :].split(". Only", 1)[0]

    # Assert
    assert "basis stays `defect`" in supersedes
    assert "missing" in supersedes and "`artifact not found`" in supersedes and "repaired" in supersedes
    assert "exempt from the static check" in skip and "basis `defect`" in skip


def test_the_execution_rule_should_refuse_a_tautological_confirmation():
    """Test an artifact that only asserts wording cannot confirm a defect.

    Given:
        The iterate execution bullet, whose confirmation the repair reuses.
    When:
        Its confirmation sentence is read.
    Then:
        It should cite the pin block's tautology rule.
    """
    # Arrange
    execution = _execution_rule()

    # Act
    confirming = execution[execution.index("Only exit 1 showing the defect confirms it") :].split(". Otherwise", 1)[0]

    # Assert
    assert "tautology" in confirming
    assert "symbol" in confirming


def test_the_repair_rule_should_combine_several_replies_and_name_the_unrouted_case():
    """Test several raising reviewers and an unrouted finding each have an outcome.

    Given:
        The repair bullet, addressed to one or more reviewers.
    When:
        Its run and no-second-run rules are read.
    Then:
        Each returned artifact should run once with any confirming run
        deciding, a No artifact reply should count only when none returned
        one, and a finding no reviewer was dispatched should be a no-second-run
        case.
    """
    # Arrange
    repair = _repair_rule()

    # Act
    cases = repair[repair.index("With no second run") :].split("only those", 1)[0]

    # Assert
    assert "Run each returned artifact once" in repair
    assert "Any run that exits 1" in repair
    assert "counts only when no reviewer returned an artifact" in repair
    assert "no reviewer dispatched it this round" in cases


def test_the_repair_request_should_cover_a_missing_artifact():
    """Test the one repair template also serves the not-found case.

    Given:
        The repair bullet's quoted message.
    When:
        It is read.
    Then:
        It should carry a not-found alternative beside the run outcome.
    """
    # Arrange
    repair = _repair_rule()

    # Act
    message = next(line for line in repair.splitlines() if line.strip().startswith("> Repair request for"))

    # Assert
    assert "was not found at `<sha>`" in message
    assert "`<what was missing>`" in message
    assert "did not show the defect" in message


@pytest.mark.parametrize(
    "prefix",
    ["**Claude Code:** Spawn each reviewer", "**Claude Code:** spawn a **`general-purpose`** subagent"],
    ids=["fresh", "rereview"],
)
def test_the_claude_code_spawn_should_name_the_agent_by_its_registered_name(prefix):
    """Test the repair's address is bound when the reviewer is spawned.

    Given:
        The Claude Code spawn paragraph of the fresh dispatch or of the
        re-review dispatch protocol.
    When:
        It is read.
    Then:
        It should name the agent by its registered stem-n.
    """
    # Act
    paragraph = _line(_skill_text(), prefix)

    # Assert
    assert "registered `<stem>-<n>`" in paragraph


@pytest.mark.parametrize(
    "prefix",
    ["**Claude Code:** Spawn each reviewer", "**Claude Code:** spawn a **`general-purpose`** subagent"],
    ids=["fresh", "rereview"],
)
def test_the_claude_code_spawn_should_describe_the_agent_by_its_registered_name(prefix):
    """Test a reviewer's Agent description carries its stem-n.

    Given:
        The iterate loop's token count tells a reviewer subagent from
        another by its Agent description.
    When:
        The Claude Code spawn paragraph of the fresh dispatch or of the
        re-review dispatch protocol is read.
    Then:
        It should describe the agent, as well as name it, by its
        registered stem-n.
    """
    # Act
    paragraph = _line(_skill_text(), prefix)

    # Assert
    assert "named and described by its registered `<stem>-<n>`" in paragraph


_REVIEWER_FOLLOW_UP = "> - **(iterate)** One follow-up may ask for a corrected `defect` artifact"


def test_the_fresh_iterate_brief_should_tell_the_reviewer_about_the_repair():
    """Test the repair ask is inside the brief and only in iterate mode.

    Given:
        The dispatch phase assembled for a fresh round, with and without
        iterate mode.
    When:
        The brief's follow-up bullet is looked for.
    Then:
        It should sit in the quoted brief in iterate mode only.
    """
    # Act
    in_loop = review_phase("dispatch", rereview=False, iterate=True)
    outside = review_phase("dispatch", rereview=False, iterate=False)

    # Assert
    assert _REVIEWER_FOLLOW_UP in in_loop
    assert _REVIEWER_FOLLOW_UP not in outside
    assert "stay available after replying" not in in_loop


def test_the_fresh_iterate_consolidate_should_name_the_repair_channel():
    """Test the repair step names its channel in text a fresh round keeps.

    Given:
        The consolidate phase assembled for a fresh iterate round, with the
        re-review spans stripped.
    When:
        The repair bullet is read.
    Then:
        It should continue the same reviewer agent with SendMessage as phase
        2 does, without claiming a brief kept it available.
    """
    # Arrange
    text = review_phase("consolidate", rereview=False, iterate=True)

    # Act
    repair = _repair_rule(text)

    # Assert
    assert "`SendMessage`, as phase 2 does" in repair
    assert "kept it available" not in repair


def test_the_consolidation_contract_should_keep_each_reviewer_name():
    """Test the repair's addressee survives the dispatch boundary.

    Given:
        The consolidation contract.
    When:
        It is read.
    Then:
        It should keep each reviewer's name.
    """
    # Arrange
    contract = _line(_skill_text(), "**The consolidation contract.**")

    # Act & assert
    assert "its role and name (`<stem>-<n>`)" in contract


def test_the_pending_rule_should_name_the_deferrals_clause():
    """Test the consolidator is told which answered ids were deferrals.

    Given:
        The iterate Pending confirmation rule.
    When:
        Its Confirmation answers sentence is read.
    Then:
        It should name the directive's trailing deferrals clause.
    """
    # Arrange
    rule = _line(_iterate_spans(), "- **(iterate)** Nothing stops for the user mid-loop.")

    # Act
    clause = rule[rule.index("`Confirmation answers:`") :].split(".", 1)[0]

    # Assert
    assert "`deferrals:`" in clause and "answered ids" in clause


def test_the_review_skill_should_not_restate_a_confirmed_defect_as_judgement():
    """Test PR #52's restatement rule is gone from the whole skill.

    Given:
        The deferral supersedes confirming a defect escalation by restating
        its basis as judgement.
    When:
        review.md is read.
    Then:
        It should state the restatement nowhere, and the deferral should
        never be re-tiered to incidental.
    """
    # Arrange
    text = _skill_text()
    pending = _line(_iterate_spans(), "- **(iterate)** Nothing stops for the user mid-loop.")

    # Act & assert
    assert "restates its basis as `judgement`" not in text
    assert "A deferral is never re-tiered to incidental" in pending


def test_the_template_should_carry_the_after_repair_reasons_and_the_deferred_kind():
    """Test the template names what a deferral looks like.

    Given:
        The review template.
    When:
        Its Escalated line and Pending confirmation entry are read.
    Then:
        The Escalated line should carry both after-repair reasons as a
        non-gating deferral, and the pending entry should offer deferred.
    """
    # Arrange
    template = TEMPLATE.read_text()
    escalated = _line(template, "**Escalated:** <Only when escalated")

    # Act & assert
    assert "`unconfirmed after repair — <artifact> <passed|errored (exit <n>)|not found> at <sha>`" in escalated
    assert "`artifact not found after repair — …`" in escalated
    assert "both runs quoted" in escalated
    assert "no corrected artifact" in escalated
    assert "a deferral, which does not gate" in escalated
    assert "- `<id>` — <close | reject | re-tier | escalated | deferred> — <evidence>" in template


def test_the_template_should_fence_the_confirmed_by_user_line():
    """Test the Confirmed by user line reaches only iterate documents.

    Given:
        The review template.
    When:
        Its Confirmed by user line is located.
    Then:
        It should sit inside an iterate fence and say it gates again.
    """
    # Arrange
    pairs = _iterate_depths(TEMPLATE.read_text())

    # Act
    line, depth = next(pair for pair in pairs if pair[0].startswith("**Confirmed by user:**"))

    # Assert
    assert depth > 0
    assert "It gates again" in line


@pytest.mark.parametrize(
    ("section", "sentence"),
    [
        (_step8, "**(iterate)** A finding carrying `**Confirmed by user:**` is not pin-verified"),
        (_step9, "**(iterate)** A finding carrying `**Confirmed by user:**` is excepted from the `defect` clause"),
    ],
    ids=["step-8-pin", "step-9-list"],
)
def test_the_close_steps_should_except_a_confirmed_deferral_from_the_pin(section, sentence):
    """Test the confirmed-deferral close rule is stated where closes are applied.

    Given:
        The step-8 pin bullet and the step-9 list of closes routed to the
        user.
    When:
        Each step is read.
    Then:
        Each should name the Confirmed by user exception inside an iterate
        fence.
    """
    # Arrange
    iterate_lines = _iterate_spans()

    # Act
    text = section()

    # Assert
    assert sentence in text
    assert sentence in iterate_lines


def test_the_blocking_defect_close_rule_should_name_the_confirmed_deferral_exception():
    """Test the by-machine close rule names its one exception.

    Given:
        The invariant that a blocking defect closes only by its pin or the
        user, and the iterate rule that a confirmed deferral leaves the
        predicate by corroboration.
    When:
        Both are read.
    Then:
        The invariant should except a finding carrying Confirmed by user, and
        the iterate rule should say record_round still asks about its
        closure.
    """
    # Arrange
    invariant = next(
        line
        for line in _invariants().splitlines()
        if "MUST NOT apply a `reject` to a **blocking** finding" in line
    )
    pending = _line(_iterate_spans(), "- **(iterate)** Nothing stops for the user mid-loop.")

    # Act & assert
    assert "Confirmed by user" in invariant
    assert "its own artifact cannot pin" in invariant
    assert "`record_round` still adds its closure to the batched confirmation" in pending


# ---------------------------------------------------------------------------
# The reviewer model (#57)
# ---------------------------------------------------------------------------


def test_review_skill_should_pass_the_reviewer_model_to_every_spawn_in_iterate_mode():
    """Test the register phase tells the consolidator to spawn reviewers on the model.

    Given:
        The review skill's register phase, assembled for a fresh round and a
        re-review, with and without iterate.
    When:
        It is read.
    Then:
        Only the iterate assemblies should describe the `Reviewer model:`
        directive, say to pass it as the Agent call's `model` on every
        reviewer spawn, a fresh round's as well as a re-review's (the fresh
        iterate return included), and to pass none for `inherit`.
    """
    # Arrange
    assemblies = {
        (rereview, iterate): review_phase("register", rereview=rereview, iterate=iterate)
        for rereview in (False, True)
        for iterate in (False, True)
    }

    # Act & assert
    for (rereview, iterate), text in assemblies.items():
        has = "- `Reviewer model: <m>` — *(iterate only)*" in text
        assert has is iterate, (rereview, iterate)
        if iterate:
            bullet = _line(text, "- `Reviewer model: <m>`")
            assert "pass `<m>` as the Agent call's `model` on every reviewer spawn" in bullet
            assert "a fresh round's and a re-review's phase 1 alike" in bullet
            assert "no `model` for `inherit`" in bullet
            assert "Phase 3 repeats it for the Composition line" in bullet


def test_review_skill_should_keep_the_rereview_protocol_out_of_a_fresh_register_return():
    """Test a fresh iterate round's register return carries only what applies to it.

    Given:
        The register phase assembled for a fresh iterate round and for an
        iterate re-review.
    When:
        They are read.
    Then:
        The re-review header and protocol should be in the re-review only.
    """
    # Act
    fresh = review_phase("register", rereview=False, iterate=True)
    rereview = review_phase("register", rereview=True, iterate=True)

    # Assert
    for heading in ("# Review Skill — re-review dispatch", "### 7. Dispatch reviewer subagents — the re-review protocol"):
        assert heading not in fresh
        assert heading in rereview


def test_review_skill_should_record_the_reviewer_model_on_the_composition_line_in_iterate_mode():
    """Test the finalize phase writes each role's model on the Composition line.

    Given:
        The finalize phase with and without iterate.
    When:
        It is read.
    Then:
        Only the iterate assembly should say to follow each role stem with
        ` on <m>` from the `Reviewer model:` directive, unbackticked so the
        stems parse as before, and show the shape.
    """
    # Act
    iterate = review_phase("finalize", rereview=False, iterate=True)
    plain = review_phase("finalize", rereview=False, iterate=False)

    # Assert
    rule = _line(iterate, "  **(iterate)** Follow each role stem with ` on <m>`")
    assert "the `Reviewer model:` directive" in rule
    assert "unbackticked so the stems parse as before" in rule
    assert "``role(s) `general-purpose` on sonnet, `python` on sonnet (…)``" in rule
    assert "Follow each role stem with ` on <m>`" not in plain


def test_review_skills_composition_example_should_parse_to_roles_and_models(tmp_path):
    """Test the iterate example the skill shows parses to its roles and their models.

    Given:
        A Composition line built from the finalize phase's iterate example.
    When:
        parse_composition_models reads it.
    Then:
        The roles should be the backticked stems and each should map to
        sonnet.
    """
    # Arrange
    rule = _line(review_phase("finalize", rereview=False, iterate=True), "  **(iterate)** Follow each role stem")
    example = re.search(r"``(role\(s\) .*?)``", rule).group(1)
    document = tmp_path / "review-1.md"
    document.write_text(f"# Review\n\nComposition: `1` reviewer(s) per role across {example}\n")

    # Act
    models = pr_state.parse_composition_models(document)

    # Assert
    assert list(models) == ["general-purpose", "python"]
    assert models == {"general-purpose": "sonnet", "python": "sonnet"}


async def test_review_template_should_give_the_composition_line_a_model_slot_in_iterate_mode_only():
    """Test the template the consolidator fills carries each role's model only in an iterate round.

    Given:
        The review template.
    When:
        The review_template resource is read, and the template's iterate
        spans are removed for an ordinary round.
    Then:
        The resource's iterate assembly should carry a placeholder asking for
        ` on <model>` after each role stem, and the ordinary template should
        not.
    """
    # Act
    iterate = await review_template()
    plain = re.sub(r"<!-- iterate:begin -->.*?<!-- iterate:end -->\n", "", TEMPLATE.read_text(), flags=re.DOTALL)

    # Assert
    assert "<(iterate) Write ` on <model>` after each role stem in the Composition sentence above" in iterate
    assert "and omit this line.>" in iterate
    assert " on <model>" not in plain


def test_review_skills_composition_contract_should_admit_the_iterate_model():
    """Test the Composition contract sentence allows the model the iterate span asks for.

    Given:
        The finalize phase assembled for an iterate round.
    When:
        The Composition contract is read.
    Then:
        It should admit each stem's ` on <m>` in iterate mode between the
        literal and the parenthesis.
    """
    # Act
    finalize = review_phase("finalize", rereview=False, iterate=True)

    # Assert
    assert "but the stems and, in iterate mode, each stem's ` on <m>`" in finalize


# ---------------------------------------------------------------------------
# The stated residue relation
# ---------------------------------------------------------------------------


def test_review_skill_should_state_the_residue_line_only_on_a_re_review():
    """Test the consolidator is told to record a residue, and only when re-reviewing.

    Given:
        The review skill assembled for a re-review and for a fresh round.
    When:
        Both are read.
    Then:
        The re-review assembly should tell the consolidator to write a
        `**Residue of:** <id>[, <id>]` line where the template places it, only
        on a new finding whose Issue cites an earlier remediation as the
        cause, as a stated relation beside any Origin regression; the fresh
        assembly should not carry the rule.
    """
    # Act
    rereview = review_phase(None, rereview=True)
    fresh = review_phase(None, rereview=False)

    # Assert
    rule = _line(rereview, "- **Record a residue**")
    assert "`**Residue of:** <id>[, <id>]`" in rule and "template" in rule
    assert "remediation" in rule and "not enough" in rule
    assert "Origin regression" in rule
    assert "`Remediates: <id>`" in rule and "not the loop residue" in rule
    assert "**Record a residue**" not in fresh


def test_review_skill_should_ask_for_the_seeded_id_a_remediation_defect_traces_to_only_on_a_re_review():
    """Test the phase-2 message asks for the cause a residue line is written from.

    Given:
        The review skill assembled for a re-review and for a fresh round.
    When:
        Both are read.
    Then:
        The re-review's phase-2 bullet on a remediation-introduced defect
        should ask for the seeded id it traces to (`residue of <id>`), and
        the fresh assembly should not carry the bullet.
    """
    # Act
    rereview = review_phase(None, rereview=True)
    fresh = review_phase(None, rereview=False)

    # Assert
    bullet = _line(rereview, "> - A defect introduced by the remediation of a seeded finding")
    assert "`residue of <id>`" in bullet and "`**Residue of:**`" in bullet
    assert "residue of <id>" not in fresh


def test_review_template_should_carry_an_optional_re_review_residue_line():
    """Test the template a consolidator copies shows where the Residue line goes.

    Given:
        The bundled review template.
    When:
        Its finding block is read.
    Then:
        A `**Residue of:**` line should follow the Anchor line, marked
        re-review only and to be omitted otherwise.
    """
    # Arrange
    text = TEMPLATE.read_text()

    # Act
    line = _line(text, "**Residue of:**")

    # Assert
    assert "(re-review)" in line and "Omit the line otherwise" in line
    assert text.index("**Anchor:**") < text.index("**Residue of:**") < text.index("**Issue:**")
