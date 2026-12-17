"""Tests for sdlc.iterate — run state, stop conditions and the pure checks.

The checks that read a git repository (`freeze`, `check_remediation`,
`frozen_drift`) are exercised against real repositories in
`tests/integration/test_iterate.py`; everything here is pure.
"""

from __future__ import annotations

import json
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from hypothesis import assume, given, settings
from hypothesis import strategies as st

from sdlc import guides, iterate
from sdlc.pr_state import ReviewFinding, ReviewFindings, parse_review_document

T0 = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)


def _caps(**overrides):
    caps = dict(guides.load_package_default()["iterate"])
    caps.update(overrides)
    return caps


def _state(
    *, caps=None, wall_clock=None, tokens=1_000_000, push="never", token_counts=True, now=T0
):
    return iterate.new_state(
        40,
        caps=caps or _caps(),
        approved_files=["src/**"],
        push=push,
        wall_clock=wall_clock,
        tokens=tokens,
        token_counts=token_counts,
        now=now,
    )


def _finding(finding_id, severity="blocking", basis="defect", escalated=None):
    return ReviewFinding(
        id=finding_id,
        title=f"Finding {finding_id}",
        severity=severity,
        reference="`src/mod.py:1`",
        issue="",
        remediation="",
        touched_commit=None,
        basis=basis,
        escalated=escalated,
    )


def _document(*findings, pending=(), closed=(), rejected=(), round=1):
    return ReviewFindings(
        issue_number=40,
        iteration=1,
        path=f".sdlc/reviews/issue-#40/review-1.{round}.md",
        findings=list(findings),
        round=round,
        pending_confirmation=[i for i, _ in pending],
        pending_kinds=dict(pending),
        closed=list(closed),
        rejected=list(rejected),
    )


def _round(state, *findings, closed=(), rejected=(), pending=(), tokens_used=None, now=T0):
    document = _document(
        *findings,
        pending=pending,
        closed=closed,
        rejected=rejected,
        round=len(state["rounds"]) + 1,
    )
    return iterate.record_round(state, document, tokens_used=tokens_used, now=now)


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------


def test_state_path_should_key_the_run_by_issue():
    """Test the state file sits beside the reviews, one directory per issue.

    Given:
        An issue number and a root directory.
    When:
        state_path is called.
    Then:
        It should return <root>/.sdlc/iterate/issue-#<N>/state.json.
    """
    # Act
    path = iterate.state_path(40, Path("/repo"))

    # Assert
    assert path == Path("/repo/.sdlc/iterate/issue-#40/state.json")


def test_save_should_round_trip_through_load(tmp_path):
    """Test a saved state reads back unchanged and leaves no temporary file.

    Given:
        A freshly gated run state.
    When:
        It is saved under a directory that does not exist yet and loaded again.
    Then:
        It should equal the original, and the directory should hold only the
        state file.
    """
    # Arrange
    path = iterate.state_path(40, tmp_path)
    state = _state()

    # Act
    iterate.save(path, state)
    loaded = iterate.load(path)

    # Assert
    assert loaded == state
    assert [p.name for p in path.parent.iterdir()] == ["state.json"]


_TEXT = st.text(min_size=1, max_size=20)


@st.composite
def _run_states(draw):
    """Build a reachable run state: a gated run, rounds, checks, a confirmation and an ending."""
    caps = _caps(
        **{
            key: draw(st.integers(min_value=1, max_value=9))
            for key in ("max-rounds", "max-attempts-per-finding", "stall-rounds")
        }
    )
    state = iterate.new_state(
        40,
        caps=caps,
        approved_files=draw(st.lists(st.sampled_from(["src/**", "tests/**", "dé/ü.py"]), min_size=1, unique=True)),
        push=draw(st.sampled_from(["never", "each-round"])),
        wall_clock=draw(st.sampled_from([None, "2h", "90m"])),
        tokens=draw(st.sampled_from([None, 1_000, 1_000_000])),
        uncapped=True,
        token_counts=draw(st.booleans()),
        now=T0,
    )
    for _ in range(draw(st.integers(min_value=0, max_value=3))):
        findings = [
            _finding(f"B{i}", basis=draw(st.sampled_from(["defect", "criterion", "judgement"])))
            for i in range(draw(st.integers(min_value=0, max_value=2)))
        ]
        state, _ = _round(state, *findings, tokens_used=draw(st.none() | st.integers(0, 10**6)))
        if state["status"] != "running":
            break
    for sha in draw(st.lists(st.text("0123456789abcdef", min_size=40, max_size=40), max_size=3)):
        state = iterate.record_check(state, sha)
    if state["status"] == "running" and draw(st.booleans()):
        # A gated criterion finding rejected next round leaves the predicate
        # without a pin, so the round answers confirm and fills to_confirm.
        state, _ = _round(state, _finding("C1", basis="criterion"))
        if state["status"] == "running":
            state, _ = _round(state, rejected=["C1"])
    ending = draw(st.sampled_from(["none", "escalate", "finish"]))
    if state["status"] == "running" and ending == "escalate":
        state = iterate.escalate(
            state, reason=draw(_TEXT), resume_step=draw(_TEXT), detail=draw(_TEXT), now=T0
        )
    elif state["status"] == "running" and ending == "finish":
        state = iterate.finish(
            state, condition=draw(st.sampled_from(["clean", "ended-by-user"])), now=T0
        )
    return state


@settings(max_examples=50, deadline=None)
@given(state=_run_states())
def test_save_should_round_trip_any_state(state):
    """Test any reachable run state reads back unchanged.

    Given:
        A run state built from a gate with generated caps, push policy,
        approved files (non-ASCII paths among them) and budget, then up to
        three recorded rounds with generated findings and token counts, up
        to three recorded checked shas, optionally a confirm round that
        fills `to_confirm` and `outstanding`, and optionally an ending:
        either an escalation with generated (possibly non-ASCII) reason,
        resume step and detail, or a finish that records `ended`.
    When:
        It is saved and loaded again.
    Then:
        It should equal the original.
    """
    # Arrange
    with tempfile.TemporaryDirectory() as root:
        path = iterate.state_path(40, Path(root))

        # Act
        iterate.save(path, state)
        loaded = iterate.load(path)

    # Assert
    assert loaded == state


def test_save_should_keep_the_state_directory_ignored(tmp_path):
    """Test the state tools make their own files ignorable in every project.

    Given:
        A fresh directory with no ignore rules.
    When:
        A state is saved.
    Then:
        `.sdlc/iterate/.gitignore` should exist and ignore everything.
    """
    # Act
    iterate.save(iterate.state_path(40, tmp_path), _state())

    # Assert
    assert (tmp_path / ".sdlc/iterate/.gitignore").read_text() == "*\n"


def test_load_should_raise_when_the_state_is_absent(tmp_path):
    """Test a missing state file is reported, not treated as a fresh run.

    Given:
        No state file.
    When:
        load is called.
    Then:
        It should raise ValueError pointing at sdlc_iterate.
    """
    # Act & assert
    with pytest.raises(ValueError, match="sdlc_iterate"):
        iterate.load(iterate.state_path(40, tmp_path))


def test_load_should_raise_when_the_state_is_malformed(tmp_path):
    """Test a corrupt state file is reported as malformed.

    Given:
        A state file that is not JSON.
    When:
        load is called.
    Then:
        It should raise ValueError saying it is malformed.
    """
    # Arrange
    path = iterate.state_path(40, tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text("{ not json")

    # Act & assert
    with pytest.raises(ValueError, match="Malformed"):
        iterate.load(path)


def test_new_state_should_record_what_the_gate_approved():
    """Test the gate's approval starts a running run with its clock started.

    Given:
        An approved file set, a push policy and a budget.
    When:
        new_state is called.
    Then:
        It should be running, carry the approvals and caps, have no frozen
        manifest, no rounds and no escalation, and record the gate event.
    """
    # Act
    state = iterate.new_state(
        40,
        caps=_caps(),
        approved_files=["src/**", "tests/test_x.py"],
        push="each-round",
        wall_clock="2h",
        tokens=None,
        now=T0,
    )

    # Assert
    assert state["status"] == "running"
    assert state["approved_files"] == ["src/**", "tests/test_x.py"]
    assert state["push"] == "each-round"
    assert state["budget"] == {
        "wall-clock": "2h",
        "tokens": None,
        "uncapped": False,
        "token_counts": False,
    }
    assert state["caps"] == _caps()
    assert state["frozen"] is None
    assert state["rounds"] == []
    assert state["escalation"] is None
    assert [h["event"] for h in state["history"]] == ["gate"]


def test_new_state_should_refuse_a_budget_with_neither_cap():
    """Test the loop never runs uncapped without an explicit yes.

    Given:
        A budget with no wall-clock and no token cap, and uncapped unset.
    When:
        new_state is called.
    Then:
        It should raise ValueError telling the agent to ask the user.
    """
    # Act & assert
    with pytest.raises(ValueError, match="explicit yes"):
        _state(wall_clock=None, tokens=None)


def test_new_state_should_accept_an_uncapped_budget_on_an_explicit_yes():
    """Test an explicit yes lets the run start uncapped, and says so.

    Given:
        A budget with neither cap and uncapped=True.
    When:
        new_state is called.
    Then:
        It should record the budget as uncapped.
    """
    # Act
    state = iterate.new_state(
        40,
        caps=_caps(),
        approved_files=["src/**"],
        push="never",
        wall_clock=None,
        tokens=None,
        uncapped=True,
    )

    # Assert
    assert state["budget"]["uncapped"] is True


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"push": "always"}, "push must be one of"),
        ({"wall_clock": "soon"}, "invalid duration"),
        ({"tokens": 0}, "tokens must be"),
        ({"approved_files": []}, "approved file set is empty"),
    ],
)
def test_new_state_should_raise_on_an_invalid_approval(kwargs, match):
    """Test each malformed gate argument is refused before a run starts.

    Given:
        An unknown push policy, an unparseable duration, a zero token cap, or
        an empty approved file set.
    When:
        new_state is called.
    Then:
        It should raise ValueError naming the problem.
    """
    # Arrange
    arguments = {
        "caps": _caps(),
        "approved_files": ["src/**"],
        "push": "never",
        "wall_clock": "2h",
        "tokens": None,
    } | kwargs

    # Act & assert
    with pytest.raises(ValueError, match=match):
        iterate.new_state(40, **arguments)


def test_amend_gate_should_change_only_the_fields_passed():
    """Test a resume's re-approval changes what it names and records the change.

    Given:
        A running state.
    When:
        amend_gate is called with a new push policy and token cap only.
    Then:
        It should change those two, keep the approved file set and the
        wall-clock budget, and append an amend event listing the change.
    """
    # Arrange
    state = _state(wall_clock="2h", tokens=None)

    # Act
    amended = iterate.amend_gate(state, push="each-round", tokens=500, now=T0)

    # Assert
    assert amended["push"] == "each-round"
    assert amended["budget"]["tokens"] == 500
    assert amended["budget"]["wall-clock"] == "2h"
    assert amended["approved_files"] == state["approved_files"]
    assert amended["history"][-1] == {
        "at": "2026-01-01T12:00:00Z",
        "event": "amend",
        "changed": {"push": "each-round", "tokens": 500},
    }
    assert state["push"] == "never"


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"approved_files": []}, "approved file set is empty"),
        ({"push": "sometimes"}, "push must be one of"),
        ({"wall_clock": "0h"}, "longer than zero"),
        ({"tokens": -1}, "positive integer"),
    ],
)
def test_amend_gate_should_raise_on_an_invalid_change(kwargs, match):
    """Test a re-approval is validated as strictly as the first.

    Given:
        An empty file set, an unknown push policy, a zero duration or a
        negative token cap.
    When:
        amend_gate is called with it.
    Then:
        It should raise ValueError.
    """
    # Act & assert
    with pytest.raises(ValueError, match=match):
        iterate.amend_gate(_state(), **kwargs)


def test_new_state_should_refuse_a_tokens_only_budget_without_token_counts():
    """Test a token cap the agent cannot report against counts as no cap.

    Given:
        A budget whose only cap is tokens, no token counts and uncapped unset.
    When:
        new_state is called.
    Then:
        It should raise ValueError saying the cap cannot be enforced.
    """
    # Act & assert
    with pytest.raises(ValueError, match="cannot be enforced"):
        _state(wall_clock=None, tokens=1_000, token_counts=False)


def test_new_state_should_accept_a_tokens_only_budget_on_an_explicit_yes():
    """Test an explicit yes lets an unenforceable token cap through, recorded as such.

    Given:
        A tokens-only budget with no token counts and uncapped=True.
    When:
        new_state is called.
    Then:
        It should record the token cap, no counts, and the explicit yes.
    """
    # Act
    state = iterate.new_state(
        40,
        caps=_caps(),
        approved_files=["src/**"],
        push="never",
        wall_clock=None,
        tokens=1_000,
        uncapped=True,
    )

    # Assert
    assert state["budget"] == {
        "wall-clock": None,
        "tokens": 1_000,
        "uncapped": True,
        "token_counts": False,
    }


def test_new_state_should_record_a_directory_entry_as_everything_under_it(tmp_path):
    """Test a directory in the approved file set approves the files under it.

    Given:
        An approved set with a trailing-slash entry, a bare entry naming an
        existing directory, a glob and a file path.
    When:
        new_state is called with the repository as root.
    Then:
        The two directory entries should be recorded as <dir>/** and the
        others unchanged.
    """
    # Arrange
    (tmp_path / "docs").mkdir()
    (tmp_path / "README.md").write_text("x")

    # Act
    state = iterate.new_state(
        40,
        caps=_caps(),
        approved_files=["src/sdlc/", "docs", "tests/**", "README.md"],
        push="never",
        wall_clock="2h",
        tokens=None,
        root=tmp_path,
    )

    # Assert
    assert state["approved_files"] == ["src/sdlc/**", "docs/**", "tests/**", "README.md"]


def test_amend_gate_should_change_the_push_policy_without_the_file_set():
    """Test a resume can change one gate field without restating the rest.

    Given:
        A running state.
    When:
        amend_gate is called with only a new push policy.
    Then:
        It should change the push policy, keep the approved file set and the
        budget, and record only the push change.
    """
    # Arrange
    state = _state(wall_clock="2h")

    # Act
    amended = iterate.amend_gate(state, push="each-round", now=T0)

    # Assert
    assert amended["push"] == "each-round"
    assert amended["approved_files"] == state["approved_files"]
    assert amended["budget"] == state["budget"]
    assert amended["history"][-1]["changed"] == {"push": "each-round"}


def test_amend_gate_should_refuse_to_remove_the_last_cap_without_an_explicit_yes():
    """Test removing a cap at a resume re-runs the explicit-yes rule.

    Given:
        A run whose only cap is a wall clock.
    When:
        amend_gate is called with wall_clock="none" and no uncapped.
    Then:
        It should raise ValueError naming the explicit yes.
    """
    # Arrange
    state = _state(wall_clock="2h", tokens=None)

    # Act & assert
    with pytest.raises(ValueError, match="explicit yes"):
        iterate.amend_gate(state, wall_clock="none")


def test_amend_gate_should_remove_a_cap_on_an_explicit_yes():
    """Test a cap removed at a resume with the explicit yes is removed.

    Given:
        A run whose only cap is a wall clock.
    When:
        amend_gate is called with wall_clock="none" and uncapped=True.
    Then:
        The budget should have no wall clock and record the explicit yes, and
        the amend event should list both changes.
    """
    # Arrange
    state = _state(wall_clock="2h", tokens=None)

    # Act
    amended = iterate.amend_gate(state, wall_clock="none", uncapped=True, now=T0)

    # Assert
    assert amended["budget"]["wall-clock"] is None
    assert amended["budget"]["uncapped"] is True
    assert amended["history"][-1]["changed"] == {"wall-clock": None, "uncapped": True}


def test_amend_gate_should_remove_a_token_cap_given_zero():
    """Test tokens=0 at a resume removes the token cap.

    Given:
        A run with a wall clock and a token cap.
    When:
        amend_gate is called with tokens=0.
    Then:
        The token cap should be gone and the wall clock kept, with no explicit
        yes needed.
    """
    # Arrange
    state = _state(wall_clock="2h", tokens=1_000)

    # Act
    amended = iterate.amend_gate(state, tokens=0)

    # Assert
    assert amended["budget"]["tokens"] is None
    assert amended["budget"]["wall-clock"] == "2h"
    assert amended["budget"]["uncapped"] is False


def test_amend_gate_should_keep_an_uncapped_run_uncapped_while_its_budget_holds():
    """Test an earlier explicit yes stands while the budget is not changed.

    Given:
        A run started uncapped on an explicit yes.
    When:
        amend_gate is called with only a new push policy.
    Then:
        It should succeed and keep the run uncapped.
    """
    # Arrange
    state = iterate.new_state(
        40,
        caps=_caps(),
        approved_files=["src/**"],
        push="never",
        wall_clock=None,
        tokens=None,
        uncapped=True,
    )

    # Act
    amended = iterate.amend_gate(state, push="each-round")

    # Assert
    assert amended["budget"]["uncapped"] is True


@pytest.mark.parametrize(
    ("value", "default", "clear", "expected"),
    [
        (None, "2h", "none", "2h"),
        ("none", "2h", "none", None),
        ("30m", "2h", "none", "30m"),
        (None, 1_000, 0, 1_000),
        (0, 1_000, 0, None),
        (500, None, 0, 500),
    ],
)
def test_resolve_budget_value_should_read_default_clear_and_value(value, default, clear, expected):
    """Test the one statement of what a budget argument stands for.

    Given:
        An omitted value, the clear value, or a value, for either cap.
    When:
        resolve_budget_value is called.
    Then:
        It should return the default, no cap, or the value.
    """
    # Act & assert
    assert iterate.resolve_budget_value(value, default=default, clear=clear) == expected


def test_elapsed_seconds_should_count_from_the_gate():
    """Test the clock runs from the gate while the run is active.

    Given:
        A run gated at T0.
    When:
        elapsed_seconds is read 90 seconds later.
    Then:
        It should return 90.
    """
    # Act
    elapsed = iterate.elapsed_seconds(_state(), T0 + timedelta(seconds=90))

    # Assert
    assert elapsed == 90


def test_escalate_should_end_the_run_resumably_and_pause_the_clock():
    """Test an escalation records where to resume and stops the clock.

    Given:
        A run gated at T0.
    When:
        It escalates 60 seconds later and the clock is read an hour after that.
    Then:
        It should be escalated with its reason, detail and resume step, and
        the clock should read 60.
    """
    # Act
    state = iterate.escalate(
        _state(),
        reason="scope",
        resume_step="remediation-check abc1234",
        detail="- outside-approved-set",
        now=T0 + timedelta(seconds=60),
    )

    # Assert
    assert state["status"] == "escalated"
    assert state["escalation"] == {
        "reason": "scope",
        "detail": "- outside-approved-set",
        "resume_step": "remediation-check abc1234",
        "at": "2026-01-01T12:01:00Z",
    }
    assert iterate.elapsed_seconds(state, T0 + timedelta(hours=1)) == 60


def test_resume_should_continue_an_escalated_run():
    """Test --resume runs the escalated state again from where it stopped.

    Given:
        A run escalated 60 seconds after the gate.
    When:
        It is resumed an hour later and the clock read 30 seconds after that.
    Then:
        It should be running with no escalation, the history's resume event
        should carry the escalation, and the clock should read 90: the hour
        escalated is not counted.
    """
    # Arrange
    escalated = iterate.escalate(
        _state(), reason="max-rounds", resume_step="remediate", now=T0 + timedelta(seconds=60)
    )
    later = T0 + timedelta(hours=1, seconds=60)

    # Act
    state = iterate.resume(escalated, now=later)

    # Assert
    assert state["status"] == "running"
    assert state["escalation"] is None
    assert state["history"][-1]["event"] == "resume"
    assert state["history"][-1]["escalation"]["reason"] == "max-rounds"
    assert iterate.elapsed_seconds(state, later + timedelta(seconds=30)) == 90


def test_resume_should_charge_an_interrupted_run_only_its_active_time():
    """Test the downtime between sessions does not count against the budget.

    Given:
        A run still marked running, as after an interrupted session, whose
        last recorded event was a stage 60 seconds after the gate.
    When:
        It is resumed five hours after the gate and the clock read 30
        seconds later.
    Then:
        It should stay running and the clock should read 90: the 60 seconds
        up to the last event plus the 30 since the resume.
    """
    # Arrange
    state = _state()
    state["history"].append({"at": "2026-01-01T12:01:00Z", "event": "stage"})
    resumed_at = T0 + timedelta(hours=5)

    # Act
    state = iterate.resume(state, now=resumed_at)

    # Assert
    assert state["status"] == "running"
    assert iterate.elapsed_seconds(state, resumed_at + timedelta(seconds=30)) == 90


def test_resume_should_refuse_a_finished_run():
    """Test a finished run cannot be resumed.

    Given:
        A run that finished clean.
    When:
        resume is called.
    Then:
        It should raise ValueError saying there is nothing to resume.
    """
    # Arrange
    state = iterate.finish(_state(), condition="clean")

    # Act & assert
    with pytest.raises(ValueError, match="nothing to resume"):
        iterate.resume(state)


def test_resume_should_refresh_the_caps_and_record_what_changed():
    """Test a resume takes the config's current caps and says which moved.

    Given:
        A run escalated by max-rounds whose config has since raised
        max-rounds from 5 to 7.
    When:
        It is resumed with the current caps.
    Then:
        The state's caps should be the current ones and the resume entry
        should record max-rounds 5 to 7 and nothing else.
    """
    # Arrange
    escalated = iterate.escalate(_state(), reason="max-rounds", resume_step="remediate")
    raised = _caps(**{"max-rounds": 7})

    # Act
    state = iterate.resume(escalated, caps=raised, now=T0)

    # Assert
    assert state["caps"] == raised
    assert state["history"][-1]["caps"] == {"max-rounds": {"from": 5, "to": 7}}


def test_resume_should_record_no_cap_change_when_the_config_is_unchanged():
    """Test an unchanged config leaves the resume entry without a caps record.

    Given:
        An escalated run and the same caps it started with.
    When:
        It is resumed with those caps.
    Then:
        The resume entry should carry no caps key.
    """
    # Arrange
    escalated = iterate.escalate(_state(), reason="budget", resume_step="remediate")

    # Act
    state = iterate.resume(escalated, caps=_caps(), now=T0)

    # Assert
    assert "caps" not in state["history"][-1]


def test_refresh_caps_should_not_report_the_gate_defaults_as_caps():
    """Test the budget and push defaults are not reported as changed caps.

    Given:
        A run and a config whose default budget and push policy differ.
    When:
        refresh_caps is called.
    Then:
        It should report no change, while the state's caps take the new
        section and its approved budget and push stay as approved.
    """
    # Arrange
    state = _state()
    caps = _caps(push="each-round", budget={"wall-clock": "9h", "tokens": None})

    # Act
    refreshed, changed = iterate.refresh_caps(state, caps)

    # Assert
    assert changed == {}
    assert refreshed["caps"] == caps
    assert (refreshed["push"], refreshed["budget"]) == (state["push"], state["budget"])


def test_last_escalation_should_survive_a_repeated_resume():
    """Test a second resume before the loop acted reports the original step.

    Given:
        A run escalated at resume step remediation-check abc123, resumed once,
        with a gate amendment recorded after the resume.
    When:
        It is resumed again and last_escalation is read.
    Then:
        It should return the original escalation.
    """
    # Arrange
    escalated = iterate.escalate(
        _state(), reason="scope", resume_step="remediation-check abc123", now=T0
    )
    once = iterate.amend_gate(iterate.resume(escalated, now=T0), push="each-round", now=T0)

    # Act
    twice = iterate.resume(once, now=T0)

    # Assert
    assert iterate.last_escalation(twice)["resume_step"] == "remediation-check abc123"


def test_last_escalation_should_not_report_an_escalation_the_run_moved_past():
    """Test an interrupted run that progressed after its resume reports none.

    Given:
        A run escalated, resumed, then advanced by a recorded round.
    When:
        It is resumed again and last_escalation is read.
    Then:
        It should return None.
    """
    # Arrange
    escalated = iterate.escalate(_state(), reason="scope", resume_step="remediate", now=T0)
    moved, _ = _round(iterate.resume(escalated, now=T0), _finding("B1"))

    # Act
    again = iterate.resume(moved, now=T0)

    # Assert
    assert iterate.last_escalation(again) is None


def test_finish_should_record_the_ending_condition():
    """Test a finished run names the condition that ended it.

    Given:
        A running state.
    When:
        finish is called with condition clean 5 seconds after the gate.
    Then:
        It should be finished, name clean, and stop the clock at 5.
    """
    # Act
    state = iterate.finish(_state(), condition="clean", now=T0 + timedelta(seconds=5))

    # Assert
    assert state["status"] == "finished"
    assert state["ended"] == {"condition": "clean", "at": "2026-01-01T12:00:05Z"}
    assert iterate.elapsed_seconds(state, T0 + timedelta(days=1)) == 5


_CLOCK_EVENTS = st.lists(
    st.tuples(st.sampled_from(["escalate", "resume"]), st.integers(1, 10_000)),
    max_size=8,
)


@settings(max_examples=100, deadline=None)
@given(events=_CLOCK_EVENTS)
def test_elapsed_seconds_should_never_count_escalated_time(events):
    """Test the clock is the sum of the running spans only.

    Given:
        Any sequence of escalations and resumes, each after some delay.
    When:
        They are applied in order and the clock is read after a final delay.
    Then:
        It should equal the delays spent running, never those spent escalated.
    """
    # Arrange
    state, moment, running, expected = _state(), T0, True, 0
    for event, delay in events:
        moment += timedelta(seconds=delay)
        if running:
            expected += delay
        if event == "escalate" and running:
            state = iterate.escalate(state, reason="x", resume_step="y", now=moment)
            running = False
        elif event == "resume" and not running:
            state = iterate.resume(state, now=moment)
            running = True
    final = moment + timedelta(seconds=7)
    expected += 7 if running else 0

    # Act
    elapsed = iterate.elapsed_seconds(state, final)

    # Assert
    assert elapsed == expected


# ---------------------------------------------------------------------------
# Per-stage attempt cap
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("stage", iterate.RETRIED_STAGES)
def test_record_stage_should_escalate_at_the_cap_for_a_retried_stage(stage):
    """Test an implement or test stage that keeps failing escalates, not spins.

    Given:
        A run whose max-stage-attempts is 3.
    When:
        The stage fails three times in a row.
    Then:
        It should answer retry, retry, then escalate with reason
        stage-attempts and resume step the stage.
    """
    # Arrange
    state = _state(caps=_caps(**{"max-stage-attempts": 3}))
    outcomes = []

    # Act
    for _ in range(3):
        state, outcome = iterate.record_stage(state, stage=stage, passed=False)
        outcomes.append(outcome)

    # Assert
    assert outcomes == ["retry", "retry", "escalate"]
    assert state["status"] == "escalated"
    assert state["escalation"]["reason"] == "stage-attempts"
    assert state["escalation"]["resume_step"] == stage


def test_record_stage_should_reset_the_count_on_a_pass():
    """Test failures count consecutively, so a pass starts the count again.

    Given:
        A run whose max-stage-attempts is 2.
    When:
        The test stage fails, passes, then fails again.
    Then:
        It should answer retry, ok, retry: the second failure is the first in
        a row.
    """
    # Arrange
    state = _state(caps=_caps(**{"max-stage-attempts": 2}))
    outcomes = []

    # Act
    for passed in (False, True, False):
        state, outcome = iterate.record_stage(state, stage="test", passed=passed)
        outcomes.append(outcome)

    # Assert
    assert outcomes == ["retry", "ok", "retry"]
    assert state["status"] == "running"


@pytest.mark.parametrize("stage", ["commit", "pr", "review"])
def test_record_stage_should_escalate_any_other_stage_on_its_first_failure(stage):
    """Test a stage whose retry would not change its inputs escalates at once.

    Given:
        A run with the default caps.
    When:
        A commit, pr or review stage fails once.
    Then:
        It should escalate.
    """
    # Act
    state, outcome = iterate.record_stage(_state(), stage=stage, passed=False)

    # Assert
    assert outcome == "escalate"
    assert state["status"] == "escalated"


# ---------------------------------------------------------------------------
# Pure checks
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("tests/test_server.py", True),
        ("tests/integration/conftest.py", True),
        ("conftest.py", True),
        ("src/pkg/conftest.py", True),
        ("pkg/test/helpers.go", True),
        ("web/__tests__/app.js", True),
        ("src/test_utils.py", True),
        ("src/server_test.py", True),
        ("cmd/main_test.go", True),
        ("web/app.test.ts", True),
        ("web/app.spec.js", True),
        ("src/sdlc/server.py", False),
        ("src/testing.py", False),
        ("README.md", False),
    ],
)
def test_is_test_path_should_follow_the_common_runner_conventions(path, expected):
    """Test which paths count as test files for the frozen judge.

    Given:
        A path in or out of the common test-runner layouts.
    When:
        is_test_path is called.
    Then:
        It should say whether the file holds tests.
    """
    # Act & assert
    assert iterate.is_test_path(path) is expected


def test_extract_criteria_should_return_the_expected_outcome_section():
    """Test the frozen criteria are the issue's Expected Outcome section only.

    Given:
        An issue body with Description, Expected Outcome and a later section.
    When:
        extract_criteria is called.
    Then:
        It should return the Expected Outcome heading and body, and nothing
        from the sections around it.
    """
    # Arrange
    body = (
        "## Description\n\nMotivation.\n\n"
        "## Expected Outcome\n\n- It works.\n\n### Detail\n\n- Sub-bullet.\n\n"
        "## Notes\n\nLater.\n"
    )

    # Act
    criteria = iterate.extract_criteria(body)

    # Assert
    assert criteria == "## Expected Outcome\n\n- It works.\n\n### Detail\n\n- Sub-bullet."


def test_extract_criteria_should_accept_an_acceptance_criteria_heading():
    """Test the other common template's heading is recognised, at any level.

    Given:
        A body whose criteria sit under `### Acceptance Criteria`.
    When:
        extract_criteria is called.
    Then:
        It should return that section to the end of the body.
    """
    # Act
    criteria = iterate.extract_criteria("Intro.\n\n### Acceptance criteria\n\n- Done.\n")

    # Assert
    assert criteria == "### Acceptance criteria\n\n- Done."


def test_extract_criteria_should_return_the_whole_body_without_a_heading():
    """Test a body with no criteria heading is frozen whole.

    Given:
        A body with neither heading.
    When:
        extract_criteria is called.
    Then:
        It should return the whole body, stripped: the safe direction.
    """
    # Act & assert
    assert iterate.extract_criteria("  Just do the thing.\n") == "Just do the thing."


@settings(max_examples=100, deadline=None)
@given(
    before=st.text(alphabet=st.characters(blacklist_characters="#"), max_size=40),
    after=st.text(alphabet=st.characters(blacklist_characters="#"), max_size=40),
)
def test_extract_criteria_should_ignore_edits_outside_the_section(before, after):
    """Test editing the rest of an issue never changes the frozen criteria.

    Given:
        Any heading-free text before the criteria section and after the next
        same-level heading.
    When:
        extract_criteria is called on the body with and without that text.
    Then:
        It should return the same criteria.
    """
    # Arrange
    section = "## Expected Outcome\n\n- Criterion one.\n"
    plain = f"{section}## Next\n"
    edited = f"{before}\n{section}## Next\n{after}"

    # Act & assert
    assert iterate.extract_criteria(edited) == iterate.extract_criteria(plain)


def test_python_tests_should_key_each_test_function_and_method():
    """Test the frozen test set is per definition, so new tests can be added.

    Given:
        A module with a module-level test, a Test class with a test method and
        a setup method, a helper and a non-Test class.
    When:
        python_tests is called.
    Then:
        It should key each test, the helper, the setup method, the Test
        class's shell and the other class by path::name or path::Class::name.
    """
    # Arrange
    source = (
        "def helper():\n    pass\n\n"
        "def test_a():\n    assert helper() is None\n\n"
        "class TestB:\n    def test_b(self):\n        assert True\n"
        "    def setup(self):\n        pass\n\n"
        "class Other:\n    def test_c(self):\n        pass\n"
    )

    # Act
    tests = iterate.python_tests(source, "tests/test_x.py")

    # Assert
    assert sorted(tests) == [
        "tests/test_x.py::Other",
        "tests/test_x.py::TestB",
        "tests/test_x.py::TestB::setup",
        "tests/test_x.py::TestB::test_b",
        "tests/test_x.py::helper",
        "tests/test_x.py::test_a",
    ]


def test_python_tests_should_freeze_fixtures_assignments_and_module_code():
    """Test what pre-existing tests lean on is frozen beside them.

    Given:
        A test module with a docstring, an import, a fixture, a collect_ignore
        assignment, a decorated Test class with an attribute, and a
        module-level if block.
    When:
        python_tests is called.
    Then:
        It should key the fixture, both assignments, the class shell and the
        module code, and nothing for the docstring or the import.
    """
    # Arrange
    source = (
        '"""Docstring."""\n'
        "import pytest\n\n"
        "@pytest.fixture\ndef data():\n    return [1]\n\n"
        "collect_ignore = []\n\n"
        "@pytest.mark.slow\nclass TestA:\n    flag = 1\n"
        "    def test_a(self, data):\n        assert data\n\n"
        "if True:\n    VALUE = 1\n"
    )

    # Act
    entries = iterate.python_tests(source, "t.py")

    # Assert
    assert sorted(entries) == [
        "t.py::<module>",
        "t.py::TestA",
        "t.py::TestA::flag",
        "t.py::TestA::test_a",
        "t.py::collect_ignore",
        "t.py::data",
    ]


def test_python_tests_should_leave_existing_entries_alone_when_tests_are_added():
    """Test adding a test, a fixture and an import changes no frozen entry.

    Given:
        A test module, and the same module with a new import, a new fixture
        and a new test added.
    When:
        python_tests is called on both.
    Then:
        Every entry of the first should be present in the second with the same
        hash.
    """
    # Arrange
    before = "import pytest\n\ndef helper():\n    return 1\n\ndef test_a():\n    assert helper()\n"
    after = (
        "import json\nimport pytest\n\ndef helper():\n    return 1\n\n"
        "@pytest.fixture\ndef extra():\n    return 2\n\n"
        "def test_a():\n    assert helper()\n\ndef test_b(extra):\n    assert extra\n"
    )

    # Act
    old = iterate.python_tests(before, "t.py")
    new = iterate.python_tests(after, "t.py")

    # Assert
    assert old.items() <= new.items()


def test_python_tests_should_change_a_fixture_entry_when_its_body_changes():
    """Test a fixture made to return trivial data changes its frozen hash.

    Given:
        A fixture, and the same fixture returning something else.
    When:
        python_tests is called on both.
    Then:
        The fixture's entry should differ and the test's should not.
    """
    # Arrange
    before = "def data():\n    return [1, 2]\n\ndef test_a():\n    assert data()\n"
    after = "def data():\n    return [1]\n\ndef test_a():\n    assert data()\n"

    # Act
    old = iterate.python_tests(before, "t.py")
    new = iterate.python_tests(after, "t.py")

    # Assert
    assert old["t.py::data"] != new["t.py::data"]
    assert old["t.py::test_a"] == new["t.py::test_a"]


def test_python_tests_should_hash_by_source_not_formatting():
    """Test a whitespace-only edit does not count as modifying a test.

    Given:
        The same test written with different blank lines and spacing.
    When:
        python_tests is called on both.
    Then:
        It should give the same hash; a changed assertion gives another.
    """
    # Arrange
    one = "def test_a():\n    assert 1 == 1\n"
    two = "\n\ndef test_a( ):\n\n    assert 1==1\n"
    three = "def test_a():\n    assert 1 == 2\n"

    # Act
    hashes = [iterate.python_tests(s, "t.py")["t.py::test_a"] for s in (one, two, three)]

    # Assert
    assert hashes[0] == hashes[1] != hashes[2]


_SPACES = st.text(" ", max_size=3)


@settings(max_examples=50, deadline=None)
@given(
    leading=st.integers(0, 3),
    inner=st.integers(0, 3),
    gaps=st.tuples(_SPACES, _SPACES, _SPACES),
    constant=st.integers(-1_000, 1_000),
    other=st.integers(-1_000, 1_000),
)
def test_python_tests_should_hash_any_reformatting_alike(leading, inner, gaps, constant, other):
    """Test the frozen hash ignores generated formatting and sees a changed constant.

    Given:
        A test body written canonically, the same body with generated blank
        lines and spacing, and the canonical body with a generated
        different constant.
    When:
        python_tests is called on each.
    Then:
        The reformatted body should hash like the canonical one, and the
        changed constant should hash differently.
    """
    # Arrange
    assume(constant != other)
    a, b, c = gaps
    canonical = f"def test_a():\n    assert {constant} == 1\n"
    reformatted = "\n" * leading + f"def test_a({a}):\n" + "\n" * inner + f"    assert {constant}{b}=={c}1\n"
    changed = f"def test_a():\n    assert {other} == 1\n"

    # Act
    hashes = [iterate.python_tests(s, "t.py")["t.py::test_a"] for s in (canonical, reformatted, changed)]

    # Assert
    assert hashes[0] == hashes[1] != hashes[2]


def test_python_tests_should_freeze_an_unparseable_file_whole():
    """Test a test file that does not parse is still frozen.

    Given:
        A Python test file with a syntax error.
    When:
        python_tests is called.
    Then:
        It should return one entry keyed by the path.
    """
    # Act & assert
    assert list(iterate.python_tests("def test(:\n", "tests/test_x.py")) == ["tests/test_x.py"]


def test_tests_in_should_freeze_a_non_python_file_whole():
    """Test a non-Python test file is frozen per file.

    Given:
        A JavaScript test file.
    When:
        tests_in is called.
    Then:
        It should return one entry keyed by the path.
    """
    # Act & assert
    assert list(iterate.tests_in("it('works', () => {})\n", "web/a.test.js")) == ["web/a.test.js"]


def test_public_signatures_should_read_the_public_surface():
    """Test the public contract is module functions, classes and public methods.

    Given:
        A module with a public function, a private function, a public class
        with __init__, a public and a private method, and a private class.
    When:
        public_signatures is called.
    Then:
        It should list the function's parameters and return, the class's
        bases, __init__ and the public method, and nothing private.
    """
    # Arrange
    source = (
        "def run(a: int, b=2) -> str:\n    return ''\n\n"
        "def _helper():\n    pass\n\n"
        "class Box(Base):\n"
        "    def __init__(self, x):\n        pass\n"
        "    def open(self, *, force=False):\n        pass\n"
        "    def _peek(self):\n        pass\n\n"
        "class _Hidden:\n    def go(self):\n        pass\n"
    )

    # Act
    surface = iterate.public_signatures(source)

    # Assert
    assert surface == {
        "run": "(a: int, b=2) -> str",
        "Box": "(Base)",
        "Box.__init__": "(self, x)",
        "Box.open": "(self, *, force=False)",
    }


def test_public_signatures_should_return_nothing_for_an_unparseable_module():
    """Test a module that does not parse has no readable surface.

    Given:
        Source with a syntax error.
    When:
        public_signatures is called.
    Then:
        It should return an empty mapping.
    """
    # Act & assert
    assert iterate.public_signatures("def (:\n") == {}


@settings(max_examples=100, deadline=None)
@given(name=st.from_regex(r"_[a-z][a-z0-9_]{0,8}", fullmatch=True))
def test_public_signatures_should_ignore_any_private_name(name):
    """Test no private definition is ever part of the public contract.

    Given:
        Any underscore-prefixed function and class name.
    When:
        public_signatures is called on a module defining both.
    Then:
        It should return an empty mapping.
    """
    # Arrange
    source = f"def {name}(x):\n    pass\n\nclass {name}C:\n    def go(self):\n        pass\n"

    # Act & assert
    assert iterate.public_signatures(source) == {}


class TestViolation:
    def test_render_should_name_the_kind_path_and_detail(self):
        """Test a violation renders as one report line.

        Given:
            A violation with a path and one without.
        When:
            render is called on each.
        Then:
            It should name the kind and the path, or say it concerns the commit.
        """
        # Act
        with_path = iterate.Violation(iterate.DIFF_LIMIT, "src/a.py", "too big").render()
        without = iterate.Violation(iterate.DIFF_LIMIT, "", "too big").render()

        # Assert
        assert with_path == "- diff-limit: `src/a.py` — too big"
        assert without == "- diff-limit: (commit) — too big"


@pytest.mark.parametrize(
    ("kinds", "reason"),
    [
        ([iterate.SUPPRESSION_ADDED], "frozen-judge"),
        ([iterate.PUBLIC_CONTRACT, iterate.DIFF_LIMIT], "scope"),
        ([iterate.TEST_DELETED, iterate.OUTSIDE_APPROVED_SET], "frozen-judge+scope"),
    ],
)
def test_escalation_reason_should_name_the_check_that_tripped(kinds, reason):
    """Test an escalation records which check tripped.

    Given:
        Violations from the frozen judge, the scope check, or both.
    When:
        escalation_reason is called.
    Then:
        It should return frozen-judge, scope, or both joined by +.
    """
    # Arrange
    violations = [iterate.Violation(kind, "", "") for kind in kinds]

    # Act & assert
    assert iterate.escalation_reason(violations) == reason


def test_frozen_judge_and_scope_kinds_should_cover_every_violation_kind():
    """Test every violation kind belongs to exactly one check.

    Given:
        The two kind tuples.
    When:
        They are compared.
    Then:
        They should be disjoint and together name all nine kinds.
    """
    # Act
    frozen, scope = set(iterate.FROZEN_JUDGE_KINDS), set(iterate.SCOPE_KINDS)

    # Assert
    assert not frozen & scope
    assert len(frozen | scope) == 9


# ---------------------------------------------------------------------------
# Rounds and stop conditions
# ---------------------------------------------------------------------------


def test_record_round_should_report_clean_when_nothing_gates():
    """Test a round with no gating finding and nothing pending is clean.

    Given:
        A first round whose only open finding is incidental.
    When:
        record_round is called.
    Then:
        It should return clean and record the round.
    """
    # Act
    state, verdict = _round(_state(), _finding("I1", "incidental"))

    # Assert
    assert verdict.verdict == "clean"
    assert len(state["rounds"]) == 1
    assert state["rounds"][0]["loop_round"] == 1


def test_record_round_should_continue_while_a_finding_gates():
    """Test a gating finding keeps the loop going under its caps.

    Given:
        A first round with an open blocking defect finding.
    When:
        record_round is called.
    Then:
        It should return continue and list the finding as gating.
    """
    # Act
    _, verdict = _round(_state(), _finding("B1"))

    # Assert
    assert verdict.verdict == "continue"
    assert verdict.gating == ["B1"]


def test_record_round_should_ask_for_confirmation_while_the_ledger_holds_entries():
    """Test pending removals hold the run until the batched confirmation.

    Given:
        A round with no open gating finding but a close in its Pending
        confirmation ledger.
    When:
        record_round is called.
    Then:
        It should return confirm and list the pending entry.
    """
    # Act
    _, verdict = _round(_state(), pending=[("B1", "close")])

    # Assert
    assert verdict.verdict == "confirm"
    assert verdict.confirm == [{"id": "B1", "how": "close", "source": "pending"}]


def test_record_round_should_send_a_gated_removal_to_the_confirmation():
    """Test a gating finding that left the predicate without a pin is confirmed.

    Given:
        A round-1 blocking criterion finding, rejected in round 2 with nothing
        else open.
    When:
        record_round is called for round 2.
    Then:
        It should return confirm, listing the removal as rejected.
    """
    # Arrange
    state, _ = _round(_state(), _finding("B1", basis="criterion"))

    # Act
    state, verdict = _round(state, rejected=["B1"])

    # Assert
    assert verdict.verdict == "confirm"
    assert verdict.confirm == [
        {
            "id": "B1",
            "title": "Finding B1",
            "basis": "criterion",
            "how": "rejected",
            "round": 2,
            "source": "removal",
        }
    ]


def test_record_round_should_not_confirm_a_defect_closed_by_its_pin():
    """Test a defect closure needs no user confirmation.

    Given:
        A round-1 blocking defect finding, closed in round 2.
    When:
        record_round is called for round 2.
    Then:
        It should return clean.
    """
    # Arrange
    state, _ = _round(_state(), _finding("B1", basis="defect"))

    # Act
    _, verdict = _round(state, closed=["B1"])

    # Assert
    assert verdict.verdict == "clean"


def test_record_round_should_confirm_a_re_tiered_finding():
    """Test a gating finding that drops out of the tiers unrecorded is confirmed.

    Given:
        A round-1 blocking defect finding that round 2 holds as incidental,
        with no ledger entry.
    When:
        record_round is called for round 2.
    Then:
        It should return confirm, listing the finding as re-tiered.
    """
    # Arrange
    state, _ = _round(_state(), _finding("B1"))

    # Act
    _, verdict = _round(state, _finding("B1", "incidental"))

    # Assert
    assert verdict.verdict == "confirm"
    assert [c["how"] for c in verdict.confirm] == ["re-tiered"]


def test_record_round_should_stop_on_max_rounds():
    """Test the hard cap on rounds stops the run.

    Given:
        A run whose max-rounds is 2, with a blocking finding open each round
        and a closure in round 2 so no other cap fires.
    When:
        The second round is recorded.
    Then:
        It should stop with condition max-rounds.
    """
    # Arrange
    state = _state(caps=_caps(**{"max-rounds": 2, "max-attempts-per-finding": 9}))
    state, _ = _round(state, _finding("B1"), _finding("B2"))

    # Act
    _, verdict = _round(state, _finding("B1"), closed=["B2"])

    # Assert
    assert (verdict.verdict, verdict.condition) == ("stop", "max-rounds")


def test_record_round_should_stop_when_a_finding_exhausts_its_attempts():
    """Test a finding still gating after N attempts means the strategy is wrong.

    Given:
        max-attempts-per-finding 2 and a blocking finding open in three
        consecutive rounds, with another finding closing each round.
    When:
        The third round is recorded.
    Then:
        It should stop with condition max-attempts-per-finding naming it.
    """
    # Arrange
    state = _state(caps=_caps(**{"max-attempts-per-finding": 2}))
    state, _ = _round(state, _finding("B1"), _finding("B2"), _finding("B3"))
    state, first = _round(state, _finding("B1"), _finding("B3"), closed=["B2"])

    # Act
    state, verdict = _round(state, _finding("B1"), closed=["B3"])

    # Assert
    assert first.verdict == "continue"
    assert (verdict.verdict, verdict.condition) == ("stop", "max-attempts-per-finding")
    assert "B1" in verdict.detail
    assert state["attempts"]["B1"] == 2


def test_record_round_should_stop_when_no_finding_closes_for_stall_rounds():
    """Test a run that makes no progress for N rounds stops.

    Given:
        stall-rounds 2 and a run whose rounds 2 and 3 close nothing, with
        fresh findings each round so no attempt cap fires.
    When:
        The third round is recorded.
    Then:
        It should stop with condition stall-rounds.
    """
    # Arrange
    state = _state(caps=_caps(**{"stall-rounds": 2}))
    state, _ = _round(state, _finding("B1"))
    state, second = _round(state, _finding("B2"), rejected=["B1"])

    # Act
    _, verdict = _round(state, _finding("B3"), rejected=["B1", "B2"])

    # Assert
    assert second.verdict == "continue"
    assert (verdict.verdict, verdict.condition) == ("stop", "stall-rounds")


def test_record_round_should_count_a_new_pending_close_as_progress():
    """Test a close awaiting confirmation is still a closure.

    Given:
        stall-rounds 1 and a round 2 whose only change is a new close in the
        Pending confirmation ledger while another finding stays open.
    When:
        Round 2 is recorded.
    Then:
        It should continue: the pending close is progress.
    """
    # Arrange
    state = _state(caps=_caps(**{"stall-rounds": 1}))
    state, _ = _round(state, _finding("B1"), _finding("B2", basis="criterion"))

    # Act
    _, verdict = _round(state, _finding("B1"), pending=[("B2", "close")])

    # Assert
    assert verdict.verdict == "continue"


@settings(max_examples=60, deadline=None)
@given(
    rejections=st.lists(st.integers(0, 2), min_size=2, max_size=4),
    window=st.integers(1, 3),
)
def test_record_round_should_never_count_a_rejection_as_progress(rejections, window):
    """Test stall-rounds counts closures only, however many rejections occur.

    Given:
        Any number of rounds after the first, each rejecting any number of
        findings and closing none, with a fresh blocking finding open each
        round, and any stall-rounds window.
    When:
        The rounds are recorded with the other caps out of reach.
    Then:
        It should stop with stall-rounds exactly when the rounds after the
        first reach the window, and continue before that.
    """
    # Arrange
    caps = _caps(**{"stall-rounds": window, "max-rounds": 99, "max-attempts-per-finding": 99})
    state, _ = _round(_state(caps=caps), _finding("B0"))
    verdicts = []

    # Act
    for index, count in enumerate(rejections, start=1):
        rejected = [f"B{100 + index * 10 + j}" for j in range(count)]
        state, verdict = _round(state, _finding(f"B{index}"), rejected=rejected)
        verdicts.append(verdict)

    # Assert
    for later, verdict in enumerate(verdicts, start=1):
        expected = "stop" if later >= window else "continue"
        assert verdict.verdict == expected
        if expected == "stop":
            assert verdict.condition == "stall-rounds"


def test_record_round_should_gate_advisories_only_for_the_first_rounds():
    """Test advisory findings stop gating after advisory-gates-for-rounds.

    Given:
        advisory-gates-for-rounds 1 and a gating advisory defect finding open
        in rounds 1 and 2.
    When:
        Both rounds are recorded.
    Then:
        Round 1 should continue with it gating; round 2 should be clean with
        it reported as remaining debt and not sent to the confirmation.
    """
    # Arrange
    state = _state(caps=_caps(**{"advisory-gates-for-rounds": 1}))

    # Act
    state, first = _round(state, _finding("A1", "advisory"))
    state, second = _round(state, _finding("A1", "advisory"))

    # Assert
    assert (first.verdict, first.gating) == ("continue", ["A1"])
    assert (second.verdict, second.debt, second.confirm) == ("clean", ["A1"], [])


def test_record_round_should_not_report_a_judgement_advisory_as_debt():
    """Test only advisories that could gate are reported as debt.

    Given:
        advisory-gates-for-rounds 1, and a round 2 with an advisory judgement
        finding and an advisory criterion finding open.
    When:
        Round 2 is recorded.
    Then:
        It should list only the criterion finding as debt.
    """
    # Arrange
    state = _state(caps=_caps(**{"advisory-gates-for-rounds": 1}))
    state, _ = _round(state, _finding("B1"))

    # Act
    _, verdict = _round(
        state,
        _finding("A1", "advisory", "judgement"),
        _finding("A2", "advisory", "criterion"),
        closed=["B1"],
    )

    # Assert
    assert verdict.debt == ["A2"]


def test_record_round_should_stop_when_the_wall_clock_budget_is_spent():
    """Test the wall-clock budget stops the run.

    Given:
        A 1h wall-clock budget and a gating finding.
    When:
        The first round is recorded an hour after the gate.
    Then:
        It should stop with condition budget.
    """
    # Act
    _, verdict = _round(
        _state(wall_clock="1h", tokens=None), _finding("B1"), now=T0 + timedelta(hours=1)
    )

    # Assert
    assert (verdict.verdict, verdict.condition) == ("stop", "budget")


def test_record_round_should_stop_when_the_token_budget_is_spent():
    """Test the token budget stops the run, against the reported use.

    Given:
        A 1,000-token budget and a gating finding.
    When:
        The first round is recorded with 1,000 tokens used.
    Then:
        It should stop with condition budget and keep the reported use.
    """
    # Act
    state, verdict = _round(
        _state(wall_clock=None, tokens=1_000), _finding("B1"), tokens_used=1_000
    )

    # Assert
    assert (verdict.verdict, verdict.condition) == ("stop", "budget")
    assert state["tokens_used"] == 1_000


def test_record_round_should_report_clean_even_past_a_cap():
    """Test a clean round is clean whatever the caps say.

    Given:
        A spent wall-clock budget and max-rounds 1.
    When:
        A round with nothing gating is recorded.
    Then:
        It should return clean: the stop conditions are checked only while
        something gates.
    """
    # Act
    _, verdict = _round(
        _state(caps=_caps(**{"max-rounds": 1}), wall_clock="1m", tokens=None),
        now=T0 + timedelta(hours=1),
    )

    # Assert
    assert verdict.verdict == "clean"


def test_record_round_should_not_count_a_fenced_ledger_sample_as_a_closure(tmp_path):
    """Test a round's closures come from the parsed document, fence-aware.

    Given:
        A recorded round with B1 and B2 open, then a round document on disk in
        which B1 is still open and its body quotes a fenced Closed this round
        sample listing B2, while B2 is in the real Pending confirmation ledger.
    When:
        The document is parsed and record_round is called with it.
    Then:
        It should record no closure from the sample and read the pending
        close as the only progress.
    """
    # Arrange
    state, _ = _round(_state(), _finding("B1"), _finding("B2"))
    path = tmp_path / "review-1.2.md"
    path.write_text(
        "# Round 2\n\n"
        "## Tier 1 — Blocking\n\n"
        "### B1 — Finding B1 **(BLOCKING)** — general-purpose\n"
        "**Reference:** `src/mod.py:1`\n\n"
        "**Basis:** defect — `pytest tests/test_mod.py::test_b1`\n\n"
        "**Issue:** It quotes a ledger:\n\n"
        "```markdown\n## Closed this round\n\n- `B2` — sample\n```\n\n"
        "**Remediation:**\n- [x] Fix it.\n\n"
        "## Pending confirmation\n\n"
        "- `B2` — close — one reviewer, no pin\n"
    )
    document = parse_review_document(path, 40, 1)

    # Act
    state, _ = iterate.record_round(state, document, now=T0)

    # Assert
    assert state["rounds"][-1]["closed"] == []
    assert state["rounds"][-1]["closures"] == ["B2"]


def test_record_round_should_not_count_the_same_document_twice():
    """Test re-recording the round recorded last changes nothing.

    Given:
        A run with two rounds recorded, B1 gating in both.
    When:
        record_round is called again with the second round's document.
    Then:
        It should return the stored verdict marked repeat, and leave the
        rounds, the attempts and the history as they were.
    """
    # Arrange
    state, _ = _round(_state(), _finding("B1"), _finding("B2"))
    state, recorded = _round(state, _finding("B1"), closed=["B2"])
    document = _document(_finding("B1"), closed=["B2"], round=2)

    # Act
    again, verdict = iterate.record_round(state, document, now=T0)

    # Assert
    assert again == state
    assert verdict.repeat is True
    assert (verdict.verdict, verdict.gating) == (recorded.verdict, recorded.gating)
    assert len(again["rounds"]) == 2
    assert again["attempts"] == {"B1": 1}


def test_record_round_should_note_a_token_cap_with_no_count():
    """Test the round says when a token cap is not being enforced.

    Given:
        A run with a wall clock and a token cap and no token count reported.
    When:
        A round with a gating finding is recorded without tokens_used.
    Then:
        Its verdict should carry a note that the token cap is not enforced.
    """
    # Act
    _, verdict = _round(_state(wall_clock="2h", tokens=5_000, token_counts=False), _finding("B1"))

    # Assert
    assert any("not being enforced" in note for note in verdict.notes)


def test_record_round_should_not_note_a_token_cap_once_a_count_is_reported():
    """Test no note is made while token use is being reported.

    Given:
        A run with a token cap.
    When:
        A round is recorded with tokens_used.
    Then:
        Its verdict should carry no note.
    """
    # Act
    _, verdict = _round(_state(tokens=5_000), _finding("B1"), tokens_used=10)

    # Assert
    assert verdict.notes == []


def test_record_round_should_continue_past_max_rounds_once_resumed_with_it_raised():
    """Test raising max-rounds and resuming grants the extra rounds.

    Given:
        A run with max-rounds 2 stopped by it at round 2, escalated, and
        resumed with max-rounds raised to 4.
    When:
        Round 3 is recorded with a finding still gating and another closed.
    Then:
        Round 2 should have stopped on max-rounds and round 3 should continue.
    """
    # Arrange
    caps = _caps(**{"max-rounds": 2, "max-attempts-per-finding": 9})
    state, _ = _round(_state(caps=caps), _finding("B1"), _finding("B2"), _finding("B3"))
    state, stopped = _round(state, _finding("B1"), _finding("B3"), closed=["B2"])
    state = iterate.escalate(state, reason="max-rounds", resume_step="remediate")
    state = iterate.resume(state, caps=dict(caps, **{"max-rounds": 4}))

    # Act
    _, verdict = _round(state, _finding("B1"), closed=["B3"])

    # Assert
    assert (stopped.verdict, stopped.condition) == ("stop", "max-rounds")
    assert verdict.verdict == "continue"


def test_record_round_should_continue_past_the_attempt_cap_once_resumed_with_it_raised():
    """Test raising max-attempts-per-finding and resuming grants more attempts.

    Given:
        A run with max-attempts-per-finding 1 stopped when B1 survived one
        attempt, escalated, and resumed with the cap raised to 3.
    When:
        The next round is recorded with B1 still open and another closed.
    Then:
        The earlier round should have stopped on the attempt cap, the next
        should continue, and B1's attempts should be kept and counted on.
    """
    # Arrange
    caps = _caps(**{"max-attempts-per-finding": 1})
    state, _ = _round(_state(caps=caps), _finding("B1"), _finding("B2"), _finding("B3"))
    state, stopped = _round(state, _finding("B1"), _finding("B3"), closed=["B2"])
    state = iterate.escalate(state, reason="max-attempts-per-finding", resume_step="remediate")
    state = iterate.resume(state, caps=dict(caps, **{"max-attempts-per-finding": 3}))

    # Act
    state, verdict = _round(state, _finding("B1"), closed=["B3"])

    # Assert
    assert (stopped.verdict, stopped.condition) == ("stop", "max-attempts-per-finding")
    assert verdict.verdict == "continue"
    assert state["attempts"]["B1"] == 2


def test_record_round_should_not_mutate_the_state_passed():
    """Test record_round returns a new state.

    Given:
        A gated state.
    When:
        record_round is called.
    Then:
        It should leave the original without rounds.
    """
    # Arrange
    state = _state()

    # Act
    _round(state, _finding("B1"))

    # Assert
    assert state["rounds"] == []


def test_record_confirmation_should_leave_the_run_running_when_nothing_is_declined():
    """Test a fully confirmed batch tells the loop to finalize without ending the run.

    Given:
        A run with one removal awaiting confirmation.
    When:
        The user confirms it.
    Then:
        It should return clean and empty the list, and the run should stay
        running with no ending recorded.
    """
    # Arrange
    state, _ = _round(_state(), _finding("B1", basis="criterion"))
    state, _ = _round(state, rejected=["B1"])

    # Act
    state, outcome = iterate.record_confirmation(state, confirmed=["B1"], declined=[])

    # Assert
    assert outcome == "clean"
    assert state["to_confirm"] == []
    assert state["status"] == "running"
    assert state["ended"] is None


def test_finish_should_end_a_confirmed_run_clean_once_check_clean_finish_accepts():
    """Test the finish event is the one door to a clean ending after a confirmation.

    Given:
        A confirm round whose removal the user then confirmed.
    When:
        check_clean_finish is called and the run is finished clean.
    Then:
        The check should accept and the run should end clean.
    """
    # Arrange
    state, _ = _round(_state(), _finding("B1", basis="criterion"))
    state, _ = _round(state, rejected=["B1"])
    state, _ = iterate.record_confirmation(state, confirmed=["B1"], declined=[])

    # Act
    iterate.check_clean_finish(state)
    state = iterate.finish(state, condition="clean")

    # Assert
    assert state["status"] == "finished"
    assert state["ended"]["condition"] == "clean"


def test_resume_should_continue_a_confirmed_run_whose_finalize_pass_escalated():
    """Test a finalize failure after the confirmation is resumable and can still end clean.

    Given:
        A confirm round answered with nothing declined, then a finalize
        escalation.
    When:
        The run is resumed.
    Then:
        It should be running again and check_clean_finish should accept it.
    """
    # Arrange
    state, _ = _round(_state(), pending=[("B3", "close")])
    state, _ = iterate.record_confirmation(state, confirmed=["B3"], declined=[])
    state = iterate.escalate(state, reason="stage-attempts", resume_step="finalize")

    # Act
    state = iterate.resume(state)

    # Assert
    assert state["status"] == "running"
    iterate.check_clean_finish(state)


def _escalated_after_continue():
    state, _ = _round(_state(), _finding("B1"))
    return iterate.escalate(state, reason="scope", resume_step="remediate")


@pytest.mark.parametrize(
    ("build", "match"),
    [
        (lambda: _state(), "no round has been recorded"),
        (lambda: _round(_state(), _finding("B1"))[0], "`continue`"),
        (lambda: _round(_state(caps=_caps(**{"max-rounds": 1})), _finding("B1"))[0], "`stop`"),
        (_escalated_after_continue, "escalated"),
    ],
    ids=["no-round", "continue", "stop", "escalated"],
)
def test_record_confirmation_should_refuse_when_no_confirm_round_awaits_an_answer(build, match):
    """Test the confirm event cannot end or advance a run that is not at a confirmation.

    Given:
        A run with no round, one whose last verdict is continue, one whose
        last verdict is stop, or an escalated run.
    When:
        record_confirmation is called with empty answers.
    Then:
        It should raise naming why, and leave the state unchanged.
    """
    # Arrange
    state = build()
    before = json.loads(json.dumps(state))

    # Act / Assert
    with pytest.raises(ValueError, match=match):
        iterate.record_confirmation(state, confirmed=[], declined=[])
    assert state == before


def test_record_confirmation_should_refuse_a_second_answer_to_the_same_round():
    """Test a declined answer cannot be replaced by a later empty one.

    Given:
        A confirm round whose removal B1 the user declined.
    When:
        record_confirmation is called again with empty answers.
    Then:
        It should raise, so the declined removal still needs a round.
    """
    # Arrange
    state, _ = _round(_state(), _finding("B1", basis="criterion"))
    state, _ = _round(state, rejected=["B1"])
    state, _ = iterate.record_confirmation(state, confirmed=[], declined=["B1"])

    # Act / Assert
    with pytest.raises(ValueError, match="already been answered"):
        iterate.record_confirmation(state, confirmed=[], declined=[])


def test_confirmation_answers_should_return_the_unconsumed_answers():
    """Test the answers reach the round after the confirmation and no later one.

    Given:
        A confirm round whose removal B1 was declined.
    When:
        confirmation_answers is read before and after the next round.
    Then:
        It should return the answers first and None once a round follows.
    """
    # Arrange
    state, _ = _round(_state(), _finding("B1", basis="criterion"))
    state, _ = _round(state, rejected=["B1"])
    state, _ = iterate.record_confirmation(state, confirmed=[], declined=["B1"])

    # Act
    before = iterate.confirmation_answers(state)
    after_round, _ = _round(state, _finding("B1", basis="criterion"))
    after = iterate.confirmation_answers(after_round)

    # Assert
    assert before == {"confirmed": [], "declined": ["B1"]}
    assert after is None


def test_record_confirmation_should_continue_when_a_removal_is_declined():
    """Test a declined removal sends the run back for another round.

    Given:
        A run with one removal awaiting confirmation.
    When:
        The user declines it.
    Then:
        It should return continue and the run should stay running.
    """
    # Arrange
    state, _ = _round(_state(), _finding("B1", basis="criterion"))
    state, _ = _round(state, rejected=["B1"])

    # Act
    state, outcome = iterate.record_confirmation(state, confirmed=[], declined=["B1"])

    # Assert
    assert outcome == "continue"
    assert state["status"] == "running"
    assert state["history"][-1]["declined"] == ["B1"]


@pytest.mark.parametrize(
    ("confirmed", "declined"), [([], []), (["B2"], []), ([], ["B2"])]
)
def test_record_confirmation_should_refuse_an_incomplete_answer(confirmed, declined):
    """Test a partial answer cannot end the run clean.

    Given:
        A run whose gated B1 and B2 were both rejected, so both await
        confirmation.
    When:
        The answer omits B1 (answering nothing, or only B2).
    Then:
        It should raise naming B1, and the run should stay running with both
        still awaiting confirmation.
    """
    # Arrange
    state, _ = _round(_state(), _finding("B1", basis="criterion"), _finding("B2", basis="criterion"))
    state, _ = _round(state, rejected=["B1", "B2"])

    # Act / Assert
    with pytest.raises(ValueError, match="`B1`"):
        iterate.record_confirmation(state, confirmed=confirmed, declined=declined)
    assert state["status"] == "running"
    assert [c["id"] for c in state["to_confirm"]] == ["B1", "B2"]


def test_record_confirmation_should_refuse_an_unanswered_pending_ledger_id():
    """Test the pending ledger's ids must be answered too.

    Given:
        A round with nothing gating and B3 in its pending ledger.
    When:
        The answer is empty.
    Then:
        It should raise naming B3.
    """
    # Arrange
    state, verdict = _round(_state(), pending=[("B3", "close")])
    assert verdict.verdict == "confirm"

    # Act / Assert
    with pytest.raises(ValueError, match="`B3`"):
        iterate.record_confirmation(state, confirmed=[], declined=[])


def test_record_confirmation_should_clear_the_outstanding_ids_once_answered():
    """Test a complete answer leaves nothing awaiting confirmation.

    Given:
        A round with B3 in its pending ledger.
    When:
        B3 is confirmed.
    Then:
        It should end clean with nothing outstanding.
    """
    # Arrange
    state, _ = _round(_state(), pending=[("B3", "close")])

    # Act
    state, outcome = iterate.record_confirmation(state, confirmed=["B3"], declined=[])

    # Assert
    assert outcome == "clean"
    assert iterate.outstanding(state) == []


def test_check_clean_finish_should_accept_a_clean_last_round():
    """Test a run whose last round was clean may finish clean.

    Given:
        A run whose only round had nothing gating.
    When:
        check_clean_finish is called.
    Then:
        It should not raise.
    """
    # Arrange
    state, _ = _round(_state())

    # Act / Assert
    iterate.check_clean_finish(state)


def test_check_clean_finish_should_accept_an_answered_confirmation():
    """Test a confirm round followed by a full confirmation may finish clean.

    Given:
        A confirm round whose pending B3 was then confirmed.
    When:
        check_clean_finish is called.
    Then:
        It should not raise.
    """
    # Arrange
    state, _ = _round(_state(), pending=[("B3", "close")])
    state, _ = iterate.record_confirmation(state, confirmed=["B3"], declined=[])

    # Act / Assert
    iterate.check_clean_finish(state)


def test_check_clean_finish_should_refuse_a_round_that_did_not_end_clean():
    """Test a run whose last round still gates cannot finish clean.

    Given:
        A run whose last round left B1 gating.
    When:
        check_clean_finish is called.
    Then:
        It should raise naming the verdict.
    """
    # Arrange
    state, _ = _round(_state(), _finding("B1"))

    # Act / Assert
    with pytest.raises(ValueError, match="`continue`"):
        iterate.check_clean_finish(state)


def test_check_clean_finish_should_refuse_an_unanswered_confirm_round():
    """Test a confirm verdict with no answer recorded cannot finish clean.

    Given:
        A confirm round whose outstanding ids were cleared by hand, with no
        confirmation recorded.
    When:
        check_clean_finish is called.
    Then:
        It should raise.
    """
    # Arrange
    state, _ = _round(_state(), pending=[("B3", "close")])
    state["outstanding"] = []

    # Act / Assert
    with pytest.raises(ValueError, match="batched confirmation"):
        iterate.check_clean_finish(state)


def test_record_check_should_record_a_commit_once():
    """Test a commit checked twice is recorded once.

    Given:
        A gated run.
    When:
        The same sha is recorded as checked twice.
    Then:
        The checked list should hold it once, and the input should be unchanged.
    """
    # Arrange
    state = _state()

    # Act
    checked = iterate.record_check(iterate.record_check(state, "abc"), "abc")

    # Assert
    assert checked["checked"] == ["abc"]
    assert state["checked"] == []


class TestRoundVerdict:
    def test_init_should_default_every_field_but_the_verdict(self):
        """Test a bare verdict carries no condition, gating, debt, confirmation or notes.

        Given:
            A RoundVerdict built with only its verdict.
        When:
            Its fields are read.
        Then:
            The condition should be None, the detail empty, every list empty
            and repeat False.
        """
        # Act
        verdict = iterate.RoundVerdict("continue")

        # Assert
        assert verdict.verdict == "continue"
        assert (verdict.condition, verdict.detail) == (None, "")
        assert verdict.gating == verdict.debt == verdict.confirm == verdict.notes == []
        assert verdict.repeat is False


def test_saved_state_should_be_plain_json(tmp_path):
    """Test the state file is readable without the package.

    Given:
        A state with a recorded round.
    When:
        It is saved.
    Then:
        It should parse with the json module and carry the round summary.
    """
    # Arrange
    state, _ = _round(_state(), _finding("B1"))
    path = iterate.state_path(40, tmp_path)

    # Act
    iterate.save(path, state)

    # Assert
    data = json.loads(path.read_text())
    assert data["rounds"][0]["gating"] == ["B1"]
