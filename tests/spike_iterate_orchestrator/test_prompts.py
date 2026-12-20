"""Tests for spikes.iterate_orchestrator.prompts and the prompts it renders.

`prompts` builds a round orchestrator's prompt from the run's records alone,
which is what lets a fresh orchestrator replace a dead one. The orchestrator
and driver prompts are the spike's contract with the agents that run them,
so the rules the issue asks of them are pinned as text, in the style of
`tests/test_review_skill.py`.
"""

from __future__ import annotations

import re
import shutil
import sys

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from spikes.iterate_orchestrator import fixture, prompts

from .helpers import write_state

SPIKE = prompts.HERE
_DOCUMENT = ".sdlc/reviews/issue-#1/review-1/round-2.md"


@pytest.fixture
def state(tmp_path):
    """A run with one recorded continue round whose document is the fixture's seeded one."""
    path = tmp_path / _DOCUMENT
    path.parent.mkdir(parents=True)
    path.write_text(fixture.SEEDED)
    verdict = {"verdict": "continue", "gating": ["B1", "B2"], "debt": ["A1"]}
    return write_state(tmp_path, [{"document": _DOCUMENT, "verdict": verdict}], push="each-round")


# ---------------------------------------------------------------------------
# iterate_rules / verdict_lines
# ---------------------------------------------------------------------------


def test_iterate_rules_should_return_invariants_escalation_and_step_7_verbatim():
    """Test the orchestrator receives iterate.md's binding rules unedited.

    Given:
        The shipped iterate.md.
    When:
        iterate_rules is called.
    Then:
        It should return the Invariants, Escalation and step 7 sections in
        that order, each a verbatim span of the skill, and stop before step 8.
    """
    # Arrange
    skill = prompts.ITERATE.read_text()

    # Act
    rules = prompts.iterate_rules()

    # Assert
    sections = rules.split("\n\n## Escalation\n")
    assert rules.startswith("## Invariants\n")
    assert rules.index("## Escalation") < rules.index("### 7. Remediation rounds")
    assert "### 8." not in rules
    assert sections[0] in skill
    step7 = rules[rules.index("### 7. ") :]
    assert step7 in skill


def test_iterate_rules_should_raise_when_a_section_is_missing(tmp_path):
    """Test a reshaped skill fails loudly rather than sending partial rules.

    Given:
        A skill with Invariants and Escalation but no step 7.
    When:
        iterate_rules is called on it.
    Then:
        It should raise ValueError naming the missing pattern.
    """
    # Arrange
    skill = tmp_path / "iterate.md"
    skill.write_text("## Invariants\n\n- one\n\n## Escalation\n\n- two\n\n## Workflow\n\n### 8. Next\n")

    # Act & assert
    with pytest.raises(ValueError, match=r"no section matching .*### 7"):
        prompts.iterate_rules(skill)


@pytest.mark.parametrize(
    ("verdict", "expected"),
    [
        (
            {
                "verdict": "continue",
                "gating": ["B1"],
                "reverts": [{"commit": "abc1234", "guard": "scope", "finding": "B3", "regressions": ["B1", "A4"]}],
                "debt": ["A2"],
            },
            "continue\nGating: B1\nRevert: abc1234 — scope: it remediated B3 and caused B1, A4\n"
            "Remaining debt (advisories no longer gate): A2",
        ),
        ({"verdict": "stop", "condition": "budget", "detail": "2h spent"}, "stop: budget — 2h spent"),
        ({}, "?"),
    ],
    ids=["continue", "stop", "empty"],
)
def test_verdict_lines_should_render_the_recorded_verdict(verdict, expected):
    """Test the verdict the orchestrator starts from is rendered from the record.

    Given:
        A continue verdict with gating, a revert and debt; a stop with a
        condition; an empty verdict.
    When:
        verdict_lines is called.
    Then:
        It should render the lines the round tool prints, each `Revert:`
        line naming the finding it remediated and the regressions it caused.
    """
    # Act & assert
    assert prompts.verdict_lines(verdict) == expected


def test_fill_should_insert_a_value_carrying_another_placeholder_verbatim():
    """Test placeholders are filled in one pass.

    Given:
        A template with {A} and {B}, and a value for A that contains "{B}".
    When:
        fill is called.
    Then:
        It should insert A's value verbatim, its "{B}" unsubstituted.
    """
    # Act
    text = prompts.fill("{A} then {B}", {"A": "x{B}y", "B": "b"})

    # Assert
    assert text == "x{B}y then b"


def test_fill_should_raise_naming_a_placeholder_with_no_value():
    """Test an unfilled placeholder is an error, not left in the prompt.

    Given:
        A template with {A}, {PY} and {MISSING}, and a value for A only.
    When:
        fill is called.
    Then:
        It should raise ValueError naming MISSING and PY, sorted.
    """
    # Act & assert
    with pytest.raises(ValueError, match=r"no value for placeholder\(s\): MISSING, PY$"):
        prompts.fill("{A} {PY} {MISSING}", {"A": "a"})


_NAMES = st.from_regex(r"[A-Z_]+", fullmatch=True)
_CHUNKS = st.text().filter(lambda chunk: "{" not in chunk)


@st.composite
def _templates(draw):
    """A template as alternating literal chunks and placeholder names, with a value per name."""
    names = draw(st.lists(_NAMES, max_size=6))
    chunks = draw(st.lists(_CHUNKS, min_size=len(names) + 1, max_size=len(names) + 1))
    values = draw(st.fixed_dictionaries({name: st.text() for name in names}))
    return chunks, names, values


@settings(max_examples=100, deadline=None)
@given(template=_templates())
def test_fill_should_replace_each_placeholder_with_exactly_its_value(template):
    """Test fill substitutes every placeholder once, inserting each value verbatim.

    Given:
        Any template of literal text without `{` interleaved with `{NAME}`
        placeholders (names drawn from `[A-Z_]+`), and any text values,
        including ones carrying placeholders, braces, backslashes or `\\g<0>`.
    When:
        fill is called.
    Then:
        It should equal the left-to-right join of the chunks and the values.
    """
    # Arrange
    chunks, names, values = template
    text = chunks[0] + "".join(f"{{{name}}}{chunk}" for name, chunk in zip(names, chunks[1:]))
    expected = chunks[0] + "".join(values[name] + chunk for name, chunk in zip(names, chunks[1:]))

    # Act
    result = prompts.fill(text, values)

    # Assert
    assert result == expected


@settings(max_examples=100, deadline=None)
@given(names=st.sets(_NAMES, min_size=1, max_size=6), data=st.data())
def test_fill_should_raise_naming_exactly_the_missing_placeholders(names, data):
    """Test fill names every placeholder it has no value for, sorted.

    Given:
        Any set of placeholder names in a template, and values for a drawn
        proper subset of them.
    When:
        fill is called.
    Then:
        It should raise ValueError naming exactly the missing names, sorted.
    """
    # Arrange
    supplied = data.draw(st.sets(st.sampled_from(sorted(names)), max_size=len(names) - 1))
    template = " ".join(f"{{{name}}}" for name in sorted(names))
    missing = sorted(names - supplied)

    # Act & assert
    with pytest.raises(ValueError, match=re.escape(f"no value for placeholder(s): {', '.join(missing)}") + "$"):
        prompts.fill(template, {name: "v" for name in supplied})


# ---------------------------------------------------------------------------
# orchestrator
# ---------------------------------------------------------------------------


def test_orchestrator_should_fill_every_placeholder_from_the_records(state):
    """Test the round prompt is rendered from disk alone.

    Given:
        A state with one recorded round on review 1's second round
        document, push `each-round`.
    When:
        orchestrator is called for PR 7.
    Then:
        It should name issue 1, PR 7, the state path, the verdict, review
        number 1, the document's roles, the push policy and the iterate
        rules, and leave no placeholder unfilled.
    """
    # Act
    text = prompts.orchestrator(state, "7")

    # Assert
    assert "issue #1 (PR #7)" in text
    assert f"`{state.as_posix()}`" in text
    assert "continue\nGating: B1, B2\nRemaining debt (advisories no longer gate): A1" in text
    assert f"Review to verify: `{_DOCUMENT}`" in text
    assert 'Roles the previous round used: ["general-purpose"]' in text
    assert "Push policy: each-round" in text
    assert 'sdlc_review(pr_number=7, verify=1, roles=["general-purpose"], iterate=True)' in text
    assert prompts.iterate_rules() in text
    assert not re.search(r"\{[A-Z_]+\}", text)


def test_orchestrator_should_raise_when_no_round_is_recorded(tmp_path):
    """Test round 1 is not an orchestrated round.

    Given:
        A state with no rounds.
    When:
        orchestrator is called.
    Then:
        It should raise, saying round 1 runs in the main thread.
    """
    # Arrange
    state = write_state(tmp_path, [])

    # Act & assert
    with pytest.raises(ValueError, match="round 1 runs in the main thread"):
        prompts.orchestrator(state, "7")


def test_orchestrator_should_render_a_placeholder_inside_a_recorded_value_literally(tmp_path):
    """Test substitution is one pass, so a value is never substituted again.

    Given:
        A recorded stop verdict whose free-text detail contains `{PUSH}`
        and `{PR}`.
    When:
        orchestrator is called.
    Then:
        The verdict should carry both placeholders literally.
    """
    # Arrange
    path = tmp_path / _DOCUMENT
    path.parent.mkdir(parents=True)
    path.write_text(fixture.SEEDED)
    verdict = {"verdict": "stop", "condition": "budget", "detail": "spent {PUSH} on {PR}"}
    state = write_state(tmp_path, [{"document": _DOCUMENT, "verdict": verdict}])

    # Act
    text = prompts.orchestrator(state, "7")

    # Assert
    assert "stop: budget — spent {PUSH} on {PR}" in text


def test_orchestrator_should_raise_when_the_state_path_names_no_issue(tmp_path):
    """Test a state outside `issue-#<N>` fails loudly.

    Given:
        A state file whose path has no `issue-#<N>` segment.
    When:
        orchestrator is called with an explicit root.
    Then:
        It should raise a ValueError naming the path.
    """
    # Arrange
    state = tmp_path / "state.json"
    state.write_text('{"status": "running", "push": "never", "rounds": [{"document": "r.md", "verdict": {}}]}')

    # Act & assert
    with pytest.raises(ValueError, match=r"cannot read the issue number from .*state\.json"):
        prompts.orchestrator(state, "7", root=tmp_path)


def test_orchestrator_should_raise_when_the_round_document_has_no_review_number(tmp_path):
    """Test a document name `iteration_of` does not read fails loudly.

    Given:
        A recorded round whose document is not a `review-<#>/round-<k>.md` path.
    When:
        orchestrator is called.
    Then:
        It should raise a ValueError naming the document, rather than
        render `None` as the review number.
    """
    # Arrange
    document = ".sdlc/reviews/issue-#1/notes.md"
    path = tmp_path / document
    path.parent.mkdir(parents=True)
    path.write_text(fixture.SEEDED)
    state = write_state(tmp_path, [{"document": document, "verdict": {"verdict": "continue"}}])

    # Act & assert
    with pytest.raises(ValueError, match=r"cannot read the review number from .*notes\.md"):
        prompts.orchestrator(state, "7")


def test_orchestrator_should_render_the_same_prompt_from_the_same_records(state, tmp_path):
    """Test a replacement orchestrator receives exactly the dead one's prompt.

    Given:
        The same records copied to a second root.
    When:
        orchestrator is called on each, with the roots made equal by path.
    Then:
        It should render identical prompts apart from the state path.
    """
    # Arrange
    copy = tmp_path / "copy"
    shutil.copytree(tmp_path / ".sdlc", copy / ".sdlc")
    replica = copy / ".sdlc" / "iterate" / "issue-#1" / "state.json"

    # Act
    first = prompts.orchestrator(state, "7")
    second = prompts.orchestrator(replica, "7")

    # Assert
    assert first.replace(state.as_posix(), "<state>") == second.replace(replica.as_posix(), "<state>")
    assert prompts.orchestrator(state, "7") == first


def test_main_should_print_the_rendered_prompt(state, mocker, capsys):
    """Test the command line renders the orchestrator prompt.

    Given:
        The recorded state.
    When:
        main is called with `orchestrator <state> --pr 7`.
    Then:
        It should print the rendered prompt.
    """
    # Arrange
    mocker.patch.object(sys, "argv", ["prompts", "orchestrator", str(state), "--pr", "7"])

    # Act
    prompts.main()

    # Assert
    assert capsys.readouterr().out == prompts.orchestrator(state, "7") + "\n"


# ---------------------------------------------------------------------------
# orchestrator.md and driver.md: the rules the prompts state
# ---------------------------------------------------------------------------


def _orchestrator_md() -> str:
    return (SPIKE / "orchestrator.md").read_text()


def _driver_md() -> str:
    return (SPIKE / "driver.md").read_text()


def test_orchestrator_prompt_should_ask_nothing_and_escalate_instead():
    """Test the user is asked only by the main thread.

    Given:
        The orchestrator prompt.
    When:
        Its opening is read.
    Then:
        It should say the orchestrator asks nothing, that every stop is an
        escalation, and that the records, not its context, carry the run.
    """
    # Act
    text = _orchestrator_md()

    # Assert
    assert "You ask nothing" in text
    assert "escalation" in text
    assert "are the record" in text
    assert "never only into your hand-back" in text


def test_orchestrator_prompt_should_keep_phase_1_blind_on_both_paths():
    """Test the orchestrator dispatches reviewers itself with no seeded text in phase 1.

    Given:
        The orchestrator prompt's dispatch section.
    When:
        It is read.
    Then:
        It should require the Agent tool, never a fork, phase 1 with no
        seeded text, registration before any spawn on the release path,
        no second message there, and the dispatch record at consolidation.
    """
    # Arrange
    section = _orchestrator_md().split("## Dispatching the reviewers", 1)[1].split("## Hand-back", 1)[0]

    # Act & assert
    assert "with the Agent tool" in section
    assert "never a fork" in section
    assert "phase 1 with no seeded text" in section
    assert "Register the round before spawning anyone" in section
    assert "You send no second message" in section
    assert "not from your memory" in section
    assert "the review skill's step 7, item 4" in section
    assert "step 7(4)" not in section


def test_orchestrator_prompt_should_stay_active_until_every_phase_2_reply():
    """Test the SendMessage path does not lose a reply to the main thread.

    Given:
        The orchestrator prompt's SendMessage path.
    When:
        It is read.
    Then:
        It should say the reply arrives as a later notification, require
        staying active and polling, forbid ending the turn with a reply
        outstanding, and fall back to carry.
    """
    # Act
    text = _orchestrator_md()

    # Assert
    assert "task notification" in text
    assert "Stay active until every reviewer's phase-2 reply is delivered" in text
    assert "Never end your turn while a reply is outstanding" in text
    assert "falls back to `carry`" in text


def test_orchestrator_prompt_should_hand_back_only_the_round_reply_and_document():
    """Test the hand-back carries nothing the main thread must read as prose.

    Given:
        The orchestrator prompt's Hand-back section.
    When:
        It is read.
    Then:
        It should return only the round tool's reply verbatim (or an
        ESCALATED line) and the document path, and forbid any summary.
    """
    # Arrange
    section = _orchestrator_md().split("## Hand-back", 1)[1]

    # Act & assert
    assert "return **only**" in section
    assert "the round tool's reply, verbatim" in section
    assert "`ESCALATED: <reason> — <detail>`" in section
    assert "the new round document's path" in section
    assert "no summary" in section


def test_driver_should_relay_from_the_records_and_trust_them_over_the_orchestrator():
    """Test the main thread decides from state.json, not from an orchestrator's prose.

    Given:
        The driver prompt.
    When:
        It is read.
    Then:
        It should keep the gate and the batched confirmation in the main
        thread, read only the records through the relay, spawn one
        foreground orchestrator per round with the rendered prompt
        unedited, and prefer the relay where they differ.
    """
    # Act
    text = _driver_md()

    # Assert
    assert "the two points where the user is asked" in text
    assert "never code, diffs, review documents or an orchestrator's prose" in text
    assert "foreground, never a fork, with exactly that prompt" in text
    assert "the relay is right" in text


def test_driver_should_resume_a_dead_round_from_the_records_and_escalate_a_second_death():
    """Test an orchestrator's death is recovered from disk, once.

    Given:
        The driver's When-an-orchestrator-dies section.
    When:
        It is read.
    Then:
        It should forbid asking the dead orchestrator, decide from the
        relay's round count, restart an incomplete round from a fresh
        orchestrator, and escalate a second death at `remediate`, keeping
        the death count in a file on disk and naming the escalate call.
    """
    # Arrange
    section = _driver_md().split("## When an orchestrator dies", 1)[1]

    # Act & assert
    assert "Do not ask it what happened" in section
    assert "The round was recorded" in section
    assert "Spawn a fresh orchestrator from step 1" in section
    assert 'A second death in the same round escalates (`resume_step="remediate"`)' in section
    assert "`.sdlc/iterate/issue-#<N>/deaths.json`" in section
    assert 'reason="orchestrator-died"' in section

