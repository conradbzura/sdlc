"""Tests for sdlc.iterate — run state, stop conditions and the pure checks.

The checks that read a git repository (`freeze`, `check_remediation`,
`frozen_drift`) are exercised against real repositories in
`tests/integration/test_iterate.py`; everything here is pure.
"""

from __future__ import annotations

import dataclasses
import json
import tempfile
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest
from hypothesis import assume, given, settings
from hypothesis import strategies as st

from sdlc import guides, iterate, pr_state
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


def test_timestamp_should_format_a_moment_in_utc():
    """Test the run's one timestamp writer.

    Given:
        A moment in a non-UTC zone.
    When:
        timestamp is called with it.
    Then:
        It should render the same instant in UTC with a trailing Z.
    """
    # Arrange
    moment = datetime(2026, 1, 1, 14, 0, 0, tzinfo=timezone(timedelta(hours=2)))

    # Act
    rendered = iterate.timestamp(moment)

    # Assert
    assert rendered == "2026-01-01T12:00:00Z"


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
        "control-round": False,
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
        "control-round": False,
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


def test_FROZEN_JUDGE_KINDS_should_be_disjoint_from_SCOPE_KINDS():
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


def test_save_should_write_plain_json(tmp_path):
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


# ---------------------------------------------------------------------------
# Attribution in the round tool
# ---------------------------------------------------------------------------


def _attributed(finding_id, origin, severity="blocking", basis="defect", reference="`src/mod.py:1`"):
    return ReviewFinding(
        id=finding_id,
        title=f"Finding {finding_id}",
        severity=severity,
        reference=reference,
        issue="",
        remediation="",
        touched_commit=None,
        basis=basis,
        origin=origin,
    )


_B1 = _attributed("B1", "baseline")


def test_record_round_should_record_new_regressions_and_latent_findings():
    """Test a round's new findings are split by origin and latent ones reported.

    Given:
        Round 1 with B1, then round 2 carrying B1 and adding a regression of
        B1 and a latent advisory.
    When:
        record_round folds round 2 in.
    Then:
        The summary should list both as new, the regression and the latent
        apart, and the verdict should report the latent one.
    """
    # Arrange
    state, _ = _round(_state(), _B1)

    # Act
    state, verdict = _round(
        state,
        _B1,
        _attributed("B2", "regression of B1@1 (abc1234)"),
        _attributed("A2", "latent", severity="advisory", basis="criterion"),
    )

    # Assert
    summary = state["rounds"][-1]
    assert summary["new"] == ["B2", "A2"]
    assert summary["regressions"] == ["B2"]
    assert summary["latent"] == ["A2"]
    assert verdict.latent == ["A2"]


def test_record_round_should_not_call_a_reopened_finding_new():
    """Test an id an earlier round closed is a reopen, not a new finding.

    Given:
        B1 open in round 1, closed in round 2, back in round 3 as latent.
    When:
        record_round folds round 3 in.
    Then:
        It should list nothing new and no latent finding.
    """
    # Arrange
    state, _ = _round(_state(), _B1)
    state, _ = _round(state, closed=["B1"])

    # Act
    state, verdict = _round(state, _attributed("B1", "latent"))

    # Assert
    assert state["rounds"][-1]["new"] == []
    assert verdict.latent == []


def test_record_round_should_release_a_new_latent_judgement_finding_from_round_3():
    """Test the frozen gating scope: from round 3 a latent finding gates only on a defect or criterion.

    Given:
        Two rounds with B1, then round 3 adding a latent rule finding and a
        latent defect.
    When:
        record_round folds round 3 in.
    Then:
        The rule finding should be released — not gating, reported as debt —
        and the defect should still gate.
    """
    # Arrange
    state, _ = _round(_state(), _B1)
    state, _ = _round(state, _B1)

    # Act
    state, verdict = _round(
        state, _B1, _attributed("B5", "latent", basis="rule"), _attributed("B6", "latent", basis="defect")
    )

    # Assert
    assert state["rounds"][-1]["released"] == ["B5"]
    assert "B5" not in verdict.gating and "B5" in verdict.debt
    assert "B6" in verdict.gating


def test_record_round_should_keep_a_released_latent_finding_released_while_it_stays_open():
    """Test a release is a property of the finding, not of the round that released it.

    Given:
        Two rounds with B1, a third adding a latent rule finding B5 (released),
        a fourth carrying both, and a fifth closing B1 and carrying B5 alone.
    When:
        record_round folds rounds 3, 4 and 5 in.
    Then:
        B5 should be out of the gating set and in the debt in rounds 3 and 4,
        never be charged an attempt, and round 5, whose only open finding is
        B5, should be clean.
    """
    # Arrange
    released = _attributed("B5", "latent", basis="rule")
    state, _ = _round(_state(), _B1)
    state, _ = _round(state, _B1)

    # Act
    state, third = _round(state, _B1, released)
    state, fourth = _round(state, _B1, released)
    state, fifth = _round(state, released, closed=["B1"])

    # Assert
    for verdict in (third, fourth):
        assert "B5" not in verdict.gating
        assert verdict.debt.count("B5") == 1
    assert state["rounds"][3]["released"] == ["B5"]
    assert state["attempts"].get("B5", 0) == 0
    assert fifth.verdict == "clean"
    assert "B5" in fifth.debt


def test_record_round_should_note_a_new_finding_with_no_recorded_origin():
    """Test a new finding the consolidator gave no origin is named in a note.

    Given:
        Round 1 with B1, then round 2 carrying B1 and adding B2 with no
        Origin line.
    When:
        record_round folds round 2 in.
    Then:
        The summary should list B2 as unrecorded and the verdict carry a note
        that attribution did not run for it.
    """
    # Arrange
    state, _ = _round(_state(), _B1)

    # Act
    state, verdict = _round(state, _B1, _attributed("B2", None))

    # Assert
    assert state["rounds"][-1]["unrecorded"] == ["B2"]
    assert any("B2" in note and "attribution did not run" in note for note in verdict.notes)


def test_new_finding_ids_should_exclude_ids_any_earlier_round_held_closed_or_rejected():
    """Test the one statement of what makes a finding new.

    Given:
        Earlier rounds that held B1, closed B2 and rejected A3.
    When:
        new_finding_ids is called with B1, B2, A3 and B4.
    Then:
        It should return only B4.
    """
    # Act
    new = iterate.new_finding_ids([({"B1"}, {"B2"}, set()), (set(), set(), {"A3"})], ["B1", "B2", "A3", "B4"])

    # Assert
    assert new == ["B4"]


def test_record_round_should_gate_a_new_latent_rule_finding_before_round_3():
    """Test the release starts at round 3, not before.

    Given:
        Round 1 with B1, then round 2 adding a latent rule finding.
    When:
        record_round folds round 2 in.
    Then:
        The latent rule finding should gate and nothing be released.
    """
    # Arrange
    state, _ = _round(_state(), _B1)

    # Act
    state, verdict = _round(state, _B1, _attributed("B5", "latent", basis="rule"))

    # Assert
    assert state["rounds"][-1]["released"] == []
    assert "B5" in verdict.gating


def test_record_round_should_not_confirm_a_released_finding_that_leaves():
    """Test a released latent finding that later disappears needs no confirmation.

    Given:
        A latent rule finding released in round 3, absent from round 4.
    When:
        record_round folds round 4 in.
    Then:
        It should not join the batched confirmation.
    """
    # Arrange
    state, _ = _round(_state(), _B1)
    state, _ = _round(state, _B1)
    state, _ = _round(state, _B1, _attributed("B5", "latent", basis="rule"))

    # Act
    state, _ = _round(state, _B1)

    # Assert
    assert [c["id"] for c in state["to_confirm"]] == []


def test_record_round_should_plan_reverts_on_a_continue():
    """Test revert on regression is planned when the loop continues.

    Given:
        B1 still open in round 2 alongside a new regression of the commit
        that remediated it.
    When:
        record_round folds round 2 in.
    Then:
        It should continue, plan a revert-on-regression of that commit, and
        store it as pending.
    """
    # Arrange
    state, _ = _round(_state(), _B1)

    # Act
    state, verdict = _round(state, _B1, _attributed("B2", "regression of B1@1 (abc1234)"))

    # Assert
    assert verdict.verdict == "continue"
    assert verdict.reverts == [
        {"commit": "abc1234", "finding": "B1", "regressions": ["B2"], "guard": "revert-on-regression"}
    ]
    assert state["pending_reverts"] == verdict.reverts


def test_record_round_should_plan_a_balloon_revert():
    """Test the balloon guard fires through the round tool.

    Given:
        Round 1 with B1, B2 and B3 in src/a; round 2 closing B1 and B3 while
        a blocking regression of B1's commit appears in src/b.
    When:
        record_round folds round 2 in.
    Then:
        It should continue and plan a balloon revert of that commit.
    """
    # Arrange
    in_a = [_attributed(i, "baseline", reference=f"`src/a/{i}.py:1`") for i in ("B1", "B2", "B3")]
    state, _ = _round(_state(), *in_a)

    # Act
    state, verdict = _round(
        state,
        in_a[1],
        _attributed("B4", "regression of B1@1 (abc1234)", reference="`src/b/w.py:2`"),
        closed=["B1", "B3"],
    )

    # Assert
    assert verdict.verdict == "continue"
    assert [(r["commit"], r["finding"], r["guard"]) for r in verdict.reverts] == [("abc1234", "B1", "balloon")]


def test_record_round_should_only_name_the_reverts_when_the_loop_stops():
    """Test a run that stops makes no revert, and says which it would have made.

    Given:
        max-rounds 2, and round 2 with B1 open and a regression of its commit.
    When:
        record_round folds round 2 in.
    Then:
        It should stop on max-rounds, plan nothing, and note the revert not made.
    """
    # Arrange
    state, _ = _round(_state(caps=_caps(**{"max-rounds": 2})), _B1)

    # Act
    state, verdict = _round(state, _B1, _attributed("B2", "regression of B1@1 (abc1234)"))

    # Assert
    assert (verdict.verdict, verdict.condition) == ("stop", "max-rounds")
    assert verdict.reverts == [] and state["pending_reverts"] == []
    assert any(n.startswith("Not reverted, because the loop does not continue: abc1234") for n in verdict.notes)


def test_record_round_should_stop_on_the_regression_trip_before_the_attempt_cap():
    """Test two consecutive rounds of regressions trip, ahead of the per-finding caps.

    Given:
        regression-floor 1, and rounds 2 and 3 each adding a regression,
        with B1 also exhausting max-attempts-per-finding (2) in round 3.
    When:
        record_round folds round 3 in.
    Then:
        It should stop on regression-trip, not max-attempts-per-finding.
    """
    # Arrange
    state = _state(caps=_caps(**{"regression-floor": 1, "regression-budget": 1.0}))
    state, _ = _round(state, _B1)
    regression_2 = _attributed("B2", "regression of B1@1 (abc1234)", reference="`src/mod.py:9`")
    state, second = _round(state, _B1, regression_2)

    # Act
    state, verdict = _round(state, _B1, regression_2, _attributed("B3", "regression of B1@2 (def5678)"))

    # Assert
    assert second.verdict == "continue"
    assert (verdict.verdict, verdict.condition) == ("stop", "regression-trip")
    assert verdict.detail.startswith("regressions in 2 consecutive rounds")


def test_record_round_should_never_trip_on_latent_findings():
    """Test recall noise is excluded from the regression trip.

    Given:
        regression-floor 1, and rounds 2 and 3 each adding latent findings.
    When:
        record_round folds round 3 in.
    Then:
        It should not stop on regression-trip.
    """
    # Arrange
    state = _state(caps=_caps(**{"regression-floor": 1, "stall-rounds": 9, "max-attempts-per-finding": 9}))
    state, _ = _round(state, _B1)
    state, _ = _round(state, _B1, _attributed("B2", "latent"))

    # Act
    state, verdict = _round(state, _B1, _attributed("B2", "latent"), _attributed("B3", "latent"))

    # Assert
    assert verdict.verdict == "continue"


def test_record_round_should_not_exhaust_the_attempts_of_a_latent_finding():
    """Test max-attempts-per-finding does not read a latent finding.

    Given:
        max-attempts-per-finding 1, and a latent defect B2 new in round 2
        and still open in rounds 3 and 4.
    When:
        record_round folds round 4 in.
    Then:
        It should continue rather than stop on the attempt cap.
    """
    # Arrange
    state = _state(caps=_caps(**{"max-attempts-per-finding": 1, "stall-rounds": 9}))
    state, _ = _round(state, _attributed("A1", "baseline", severity="advisory", basis="judgement"))
    latent = _attributed("B2", "latent")
    state, _ = _round(state, latent)
    state, _ = _round(state, latent)

    # Act
    state, verdict = _round(state, latent)

    # Assert
    assert state["attempts"]["B2"] >= 1
    assert verdict.verdict == "continue"


def test_record_round_should_record_the_head_it_reviewed():
    """Test the round's head is kept on its summary.

    Given:
        A gated run.
    When:
        record_round is called with a head.
    Then:
        The summary should carry it.
    """
    # Arrange
    document = _document(_B1)

    # Act
    state, _ = iterate.record_round(_state(), document, head="a" * 40, now=T0)

    # Assert
    assert state["rounds"][-1]["head"] == "a" * 40


# ---------------------------------------------------------------------------
# Reverts and churn
# ---------------------------------------------------------------------------


_PLAN = {"commit": "abc1234", "finding": "B1", "regressions": ["B2"], "guard": "revert-on-regression"}


def test_record_revert_should_record_the_event_without_charging_a_revert_on_regression():
    """Test a carried-out revert-on-regression is recorded and exempted, not charged again.

    Given:
        A state with one round recorded and a revert-on-regression pending.
    When:
        record_revert is called.
    Then:
        It should record the event in round 1 with the reverted commit's
        subject, leave B1's attempts as they
        were (the round charged them), record the revert commit as checked,
        clear the plan, and not mutate the input.
    """
    # Arrange
    state, _ = _round(_state(), _B1)
    state["pending_reverts"] = [dict(_PLAN)]

    # Act
    result = iterate.record_revert(
        state, _PLAN, revert_commit="r" * 40, reverted="abc1234" + "0" * 33, subject="fixup! feat: app", now=T0
    )

    # Assert
    assert result["reverts"] == [
        {
            "commit": "abc1234" + "0" * 33,
            "subject": "fixup! feat: app",
            "revert_commit": "r" * 40,
            "finding": "B1",
            "regressions": ["B2"],
            "guard": "revert-on-regression",
            "round": 1,
            "at": "2026-01-01T12:00:00Z",
        }
    ]
    assert result["attempts"].get("B1", 0) == state["attempts"].get("B1", 0)
    assert "r" * 40 in result["checked"]
    assert result["pending_reverts"] == []
    assert result["history"][-1]["event"] == "revert"
    assert state["pending_reverts"] == [_PLAN]


def test_record_revert_should_charge_a_balloon_reverts_closed_finding_an_attempt():
    """Test a balloon revert charges the closed finding whose remediation it undid.

    Given:
        A state with one round recorded and a balloon revert of B1's
        remediation pending.
    When:
        record_revert is called.
    Then:
        B1 should be charged exactly one attempt.
    """
    # Arrange
    state, _ = _round(_state(), _B1)
    plan = dict(_PLAN, guard="balloon")
    state["pending_reverts"] = [plan]

    # Act
    result = iterate.record_revert(state, plan, revert_commit="r" * 40, reverted="1" * 40, now=T0)

    # Assert
    assert result["attempts"]["B1"] == state["attempts"].get("B1", 0) + 1


def test_record_revert_should_leave_one_attempt_after_a_planned_revert_on_regression():
    """Test a remediation undone by revert-on-regression costs its finding one attempt in all.

    Given:
        Round 1 with B1, then round 2 carrying B1 and adding a regression of
        B1 that plans a revert-on-regression.
    When:
        The planned revert is carried out with record_revert.
    Then:
        B1 should have exactly one attempt.
    """
    # Arrange
    state, _ = _round(_state(), _B1)
    state, verdict = _round(state, _B1, _attributed("B2", "regression of B1@1 (abc1234)"))
    [plan] = verdict.reverts

    # Act
    result = iterate.record_revert(state, plan, revert_commit="r" * 40, reverted="abc1234" + "0" * 33, now=T0)

    # Assert
    assert plan["guard"] == "revert-on-regression"
    assert result["attempts"]["B1"] == 1


def test_reverted_since_last_round_should_return_only_this_rounds_reverts():
    """Test the next review is told only of reverts made since the last round.

    Given:
        A revert recorded after round 1, then round 2 recorded and another revert.
    When:
        reverted_since_last_round is called after each.
    Then:
        It should return the first revert, then only the second.
    """
    # Arrange
    state, _ = _round(_state(), _B1)
    state = iterate.record_revert(state, _PLAN, revert_commit="r" * 40, reverted="1" * 40, now=T0)
    first = iterate.reverted_since_last_round(state)
    state, _ = _round(state, _B1)
    state = iterate.record_revert(state, dict(_PLAN, commit="def5678"), revert_commit="s" * 40, reverted="2" * 40, now=T0)

    # Act
    second = iterate.reverted_since_last_round(state)

    # Assert
    assert [r["commit"] for r in first] == ["1" * 40]
    assert [r["commit"] for r in second] == ["2" * 40]


def test_reverted_remediations_should_return_every_revert_oldest_first():
    """Test the remediator is told of every revert the run has made.

    Given:
        A revert recorded after round 1, then round 2 recorded and another revert.
    When:
        reverted_remediations is called.
    Then:
        It should return both reverts, oldest first.
    """
    # Arrange
    state, _ = _round(_state(), _B1)
    state = iterate.record_revert(state, _PLAN, revert_commit="r" * 40, reverted="1" * 40, now=T0)
    state, _ = _round(state, _B1)
    state = iterate.record_revert(state, dict(_PLAN, commit="def5678"), revert_commit="s" * 40, reverted="2" * 40, now=T0)

    # Act
    reverts = iterate.reverted_remediations(state)

    # Assert
    assert [r["commit"] for r in reverts] == ["1" * 40, "2" * 40]


def test_reverted_remediations_should_return_nothing_before_a_revert():
    """Test a run with no revert has nothing to retry.

    Given:
        A run with one round recorded and no revert.
    When:
        reverted_remediations is called.
    Then:
        It should return an empty list.
    """
    # Arrange
    state, _ = _round(_state(), _B1)

    # Act
    reverts = iterate.reverted_remediations(state)

    # Assert
    assert reverts == []


def test_record_churn_should_flag_the_finding_without_dropping_it():
    """Test churn is recorded per reversed commit with its admission flag.

    Given:
        Two reversed commits for B1.
    When:
        record_churn is called, not admitted.
    Then:
        It should record two flags naming B1, unadmitted, in round 1, and
        leave the finding's open state untouched.
    """
    # Arrange
    state, _ = _round(_state(), _B1)
    entries = [{"commit": "1" * 40, "share": 0.75}, {"commit": "2" * 40, "share": 0.6}]

    # Act
    result = iterate.record_churn(state, "B1", entries, admitted=False, now=T0)

    # Assert
    assert [(c["commit"], c["finding"], c["admitted"], c["round"]) for c in result["churn"]] == [
        ("1" * 40, "B1", False, 1),
        ("2" * 40, "B1", False, 1),
    ]
    assert result["rounds"] == state["rounds"]
    assert "churn" not in state or state["churn"] == []


def test_default_regression_floor_should_equal_the_bundled_config():
    """Test DEFAULT_REGRESSION_FLOOR cannot drift from config.json's `regression-floor`.

    Given:
        The bundled config's iterate section.
    When:
        DEFAULT_REGRESSION_FLOOR, the fallback for a pre-origin state, is compared with it.
    Then:
        It should equal the bundled `regression-floor`.
    """
    # Arrange
    bundled = guides.load_package_default()["iterate"]

    # Act & assert
    assert iterate.DEFAULT_REGRESSION_FLOOR == bundled["regression-floor"]


def test_default_regression_budget_should_equal_the_bundled_config():
    """Test DEFAULT_REGRESSION_BUDGET cannot drift from config.json's `regression-budget`.

    Given:
        The bundled config's iterate section.
    When:
        DEFAULT_REGRESSION_BUDGET, the fallback for a pre-origin state, is compared with it.
    Then:
        It should equal the bundled `regression-budget`.
    """
    # Arrange
    bundled = guides.load_package_default()["iterate"]

    # Act & assert
    assert iterate.DEFAULT_REGRESSION_BUDGET == bundled["regression-budget"]


def test_default_churn_share_should_equal_the_bundled_config():
    """Test DEFAULT_CHURN_SHARE cannot drift from config.json's `churn-share`.

    Given:
        The bundled config's iterate section.
    When:
        DEFAULT_CHURN_SHARE, the fallback for a pre-origin state, is compared with it.
    Then:
        It should equal the bundled `churn-share`.
    """
    # Arrange
    bundled = guides.load_package_default()["iterate"]

    # Act & assert
    assert iterate.DEFAULT_CHURN_SHARE == bundled["churn-share"]


# ---------------------------------------------------------------------------
# Facets on the round summary
# ---------------------------------------------------------------------------


def _faceted(finding_id, reference, nature, subsystem, origin=None):
    return ReviewFinding(
        id=finding_id,
        title=f"Finding {finding_id}",
        severity="blocking",
        reference=reference,
        issue="",
        remediation="",
        touched_commit=None,
        basis="defect",
        origin=origin,
        nature=nature,
        subsystem=subsystem,
    )


def test_record_round_should_keep_each_findings_nature_and_subsystem():
    """Test the round summary carries the facets the displaced-problem and balloon checks read.

    Given:
        A gated run and a round whose finding records a nature and a subsystem.
    When:
        record_round is called.
    Then:
        The summary's open entry should carry both.
    """
    # Arrange
    finding = _faceted("B1", "`src/a.py:1`", "correctness", "core", origin="baseline")

    # Act
    state, _ = _round(_state(), finding)

    # Assert
    entry = state["rounds"][-1]["open"]["B1"]
    assert (entry["nature"], entry["subsystem"]) == ("correctness", "core")


@pytest.mark.parametrize(("nature", "stops"), [("correctness", True), ("none", False)])
def test_record_round_should_stop_on_a_displaced_problem(nature, stops):
    """Test the displaced-problem cap fires end to end from recorded natures.

    Given:
        Round 1 with B1 at src/a.py, then round 2 with B1 still open and a
        new regression B2 of B1 at src/b.py, both of a taxonomy nature or
        both `none`.
    When:
        record_round records round 2.
    Then:
        It should stop on displaced-problem for the taxonomy nature, and not
        for `none`.
    """
    # Arrange
    state, _ = _round(_state(), _faceted("B1", "`src/a.py:1`", nature, "src", origin="baseline"))

    # Act
    _, verdict = _round(
        state,
        _faceted("B1", "`src/a.py:1`", nature, "src", origin="baseline"),
        _faceted("B2", "`src/b.py:3`", nature, "src", origin="regression of B1@1 (abc1234)"),
    )

    # Assert
    assert (verdict.verdict == "stop" and verdict.condition == "displaced-problem") is stops


@pytest.mark.parametrize(("raw", "noted"), [(None, True), ("doc-drift", True), ("none — no category fits", False)])
def test_record_round_should_note_a_regression_with_no_taxonomy_nature(raw, noted):
    """Test a regression whose nature is missing or misspelled is named, not silently skipped.

    Given:
        Round 1 with B1 of nature `correctness`, then round 2 adding regression
        B2 of B1 whose Nature line is absent, misspelled (`doc-drift`), or
        `none — <why>`.
    When:
        record_round folds round 2 in.
    Then:
        For the absent and misspelled natures the summary should list B2 in
        unassigned_natures and the verdict carry a note that the
        displaced-problem check skipped it; for `none` neither.
    """
    # Arrange
    b1 = _faceted("B1", "`src/a.py:1`", "correctness", "src", origin="baseline")
    state, _ = _round(_state(), b1)
    b2 = _faceted("B2", "`src/b.py:3`", pr_state.parse_nature(raw), "src", origin="regression of B1@1 (abc1234)")

    # Act
    state, verdict = _round(state, b1, b2)

    # Assert
    assert state["rounds"][-1]["unassigned_natures"] == (["B2"] if noted else [])
    assert any("B2" in note and "displaced-problem check skipped" in note for note in verdict.notes) is noted


# ---------------------------------------------------------------------------
# Deferrals: a defect its artifact did not confirm, even after one repair
# ---------------------------------------------------------------------------

_UNREPAIRED = "unconfirmed — pytest tests/test_x.py passed at abc1234"
_AFTER_REPAIR = "unconfirmed after repair — pytest tests/test_x.py passed at abc1234"


def _escalated(finding_id, escalated, *, severity="blocking", origin=None, confirmed_by_user=None):
    return ReviewFinding(
        id=finding_id,
        title=f"Finding {finding_id}",
        severity=severity,
        reference="`src/mod.py:1`",
        issue="",
        remediation="",
        touched_commit=None,
        basis="defect",
        escalated=escalated,
        confirmed_by_user=confirmed_by_user,
        origin=origin,
    )


def _deferral(finding_id="B1", **kwargs):
    return _escalated(finding_id, _AFTER_REPAIR, **kwargs)


def _confirmed(finding_id="B1", round="1"):
    return _escalated(finding_id, None, confirmed_by_user=round)


def test_record_round_should_send_a_sole_deferral_to_the_batched_confirmation():
    """Test a run whose only remaining finding is a deferral reaches the confirmation.

    Given:
        A run with max-attempts-per-finding 1 and stall-rounds 1 whose round 1
        escalated defect B1 unconfirmed, so it gated, and whose round 2 holds
        B1 as a deferral after the failed repair, with nothing closed and no
        ledger entry.
    When:
        record_round folds round 2 in.
    Then:
        It should return confirm, not clean or a stop, with B1 off the gating
        list, listed as deferred and in the confirm list, and charged no
        attempt.
    """
    # Arrange
    state = _state(caps=_caps(**{"max-attempts-per-finding": 1, "stall-rounds": 1}))
    state, first = _round(state, _escalated("B1", _UNREPAIRED))

    # Act
    state, verdict = _round(state, _deferral())

    # Assert
    assert first.gating == ["B1"]
    assert verdict.verdict == "confirm"
    assert verdict.gating == []
    assert verdict.deferred == ["B1"]
    assert verdict.confirm == [{"id": "B1", "how": "deferred", "source": "deferral"}]
    assert state["attempts"].get("B1", 0) == 0
    assert state["to_confirm"] == []
    assert state["outstanding"] == ["B1"]


def test_record_round_should_ask_about_a_deferral_dropped_without_an_answer():
    """Test a deferral the consolidator removed unanswered still reaches the user.

    Given:
        Round 1 holding deferral B1 beside gating B2, and round 2 closing both
        with no batched confirmation between them.
    When:
        record_round folds round 2 in.
    Then:
        Its verdict should be confirm, not clean, with B1 asked about as a
        closed removal.
    """
    # Arrange
    state, first = _round(_state(), _deferral(), _escalated("B2", None))

    # Act
    state, verdict = _round(state, closed=["B1", "B2"])

    # Assert
    assert first.verdict == "continue"
    assert verdict.verdict == "confirm"
    assert [(c["id"], c["how"], c["source"]) for c in verdict.confirm] == [("B1", "closed", "removal")]


def test_record_round_should_not_re_ask_about_an_answered_deferral_it_rejected():
    """Test a declined deferral the next round rejects is not asked about again.

    Given:
        A confirm round whose only item is deferral B1, the user declining
        it, and the next round rejecting B1.
    When:
        record_round folds that round in.
    Then:
        It should return clean with nothing to confirm.
    """
    # Arrange
    state, _ = _round(_state(), _deferral())
    state, _ = iterate.record_confirmation(state, confirmed=[], declined=["B1"])

    # Act
    state, verdict = _round(state, rejected=["B1"])

    # Assert
    assert verdict.verdict == "clean"
    assert verdict.confirm == []
    assert state["to_confirm"] == []


def test_record_round_should_gate_a_confirmed_deferral_that_kept_its_escalated_line():
    """Test the user's confirmation takes effect without the consolidator's line edit.

    Given:
        A confirm round whose only item is deferral B1, the user confirming
        it, and the next round holding B1 with both its after-repair line
        and a Confirmed by user line.
    When:
        record_round folds that round in.
    Then:
        B1 should gate and not be listed as deferred.
    """
    # Arrange
    state, _ = _round(_state(), _deferral())
    state, _ = iterate.record_confirmation(state, confirmed=["B1"], declined=[])

    # Act
    _, verdict = _round(state, _deferral(confirmed_by_user="1"))

    # Assert
    assert verdict.gating == ["B1"]
    assert verdict.deferred == []


def test_record_round_should_ask_about_a_confirmed_deferral_the_next_round_closed():
    """Test a confirmed answer does not excuse the deferral's removal.

    Given:
        A confirm round whose only item is deferral B1, the user confirming
        it, and the next round closing B1 with no pending entry.
    When:
        record_round folds that round in.
    Then:
        Its verdict should be confirm with B1 asked about as a closed
        removal.
    """
    # Arrange
    state, _ = _round(_state(), _deferral())
    state, _ = iterate.record_confirmation(state, confirmed=["B1"], declined=[])

    # Act
    state, verdict = _round(state, closed=["B1"])

    # Assert
    assert verdict.verdict == "confirm"
    assert [(c["id"], c["how"]) for c in state["to_confirm"]] == [("B1", "closed")]


def test_record_round_should_not_ask_about_a_deferral_left_open_at_its_tier():
    """Test a deferral that stays open at its severity is not reported as re-tiered.

    Given:
        advisory-gates-for-rounds 1, round 1 holding advisory deferral A1, and
        round 2 holding A1 at the same severity with its after-repair line
        dropped, so it no longer gates.
    When:
        record_round folds round 2 in.
    Then:
        A1 should not join the confirmation and should be reported as debt.
    """
    # Arrange
    state = _state(caps=_caps(**{"advisory-gates-for-rounds": 1}))
    state, _ = _round(state, _deferral("A1", severity="advisory"))

    # Act
    state, verdict = _round(state, _escalated("A1", None, severity="advisory"))

    # Assert
    assert state["to_confirm"] == []
    assert verdict.confirm == []
    assert verdict.debt == ["A1"]


def test_record_round_should_gate_a_confirmed_advisory_deferral_past_the_cap():
    """Test the user's confirmation outranks the advisory-gates cap.

    Given:
        advisory-gates-for-rounds 1, round 1 holding advisory deferral A1, the
        user confirming it, and round 2 holding A1 with a Confirmed by user
        line.
    When:
        record_round folds round 2 in.
    Then:
        It should continue with A1 gating and not reported as debt.
    """
    # Arrange
    state = _state(caps=_caps(**{"advisory-gates-for-rounds": 1}))
    state, _ = _round(state, _deferral("A1", severity="advisory"))
    state, _ = iterate.record_confirmation(state, confirmed=["A1"], declined=[])

    # Act
    _, verdict = _round(
        state, _escalated("A1", None, severity="advisory", confirmed_by_user="1")
    )

    # Assert
    assert (verdict.verdict, verdict.gating, verdict.debt) == ("continue", ["A1"], [])


def test_record_round_should_gate_a_confirmed_deferral_the_document_left_a_deferral():
    """Test the user's confirmation takes effect when the consolidator does not apply it.

    Given:
        A confirm round whose only item is deferral B1, the user confirming
        it, and the next round still holding B1 with its after-repair line
        and no Confirmed by user line.
    When:
        record_round folds that round in.
    Then:
        B1 should gate, not be listed as deferred or asked about again, and
        a note should name it.
    """
    # Arrange
    state, _ = _round(_state(), _deferral())
    state, _ = iterate.record_confirmation(state, confirmed=["B1"], declined=[])

    # Act
    _, verdict = _round(state, _deferral())

    # Assert
    assert (verdict.verdict, verdict.gating, verdict.deferred) == ("continue", ["B1"], [])
    assert verdict.confirm == []
    assert any(note.startswith("B1 confirmed by the user") for note in verdict.notes)


def test_record_round_should_keep_gating_a_confirmed_deferral_in_later_rounds():
    """Test an applied confirmation outlasts the round that applied it.

    Given:
        Deferral B1 confirmed by the user and two later rounds both still
        holding it with its after-repair line.
    When:
        record_round folds the second of them in.
    Then:
        B1 should still gate rather than return to the deferrals.
    """
    # Arrange
    state, _ = _round(_state(), _deferral())
    state, _ = iterate.record_confirmation(state, confirmed=["B1"], declined=[])
    state, _ = _round(state, _deferral())

    # Act
    _, verdict = _round(state, _deferral())

    # Assert
    assert (verdict.gating, verdict.deferred) == (["B1"], [])


def test_record_round_should_not_ask_again_about_a_declined_deferral_left_open():
    """Test the user's decline takes effect when the consolidator does not apply it.

    Given:
        A confirm round whose only item is deferral B1, the user declining
        it, and the next two rounds still holding B1 as a deferral.
    When:
        record_round folds each of them in.
    Then:
        Neither should list B1 as deferred or ask about it, and the first
        should name it in a note.
    """
    # Arrange
    state, _ = _round(_state(), _deferral())
    state, _ = iterate.record_confirmation(state, confirmed=[], declined=["B1"])

    # Act
    state, first = _round(state, _deferral())
    _, second = _round(state, _deferral())

    # Assert
    for verdict in (first, second):
        assert (verdict.verdict, verdict.deferred, verdict.confirm) == ("clean", [], [])
    assert any(note.startswith("B1 declined but still open") for note in first.notes)


def test_record_round_should_ask_about_a_confirmed_deferral_demoted_with_its_line():
    """Test a confirmed deferral re-tiered out of the predicate is asked about.

    Given:
        Round 1 holding advisory deferral A1, the user confirming it, and
        round 2 carrying A1 in Tier 3 with a Confirmed by user line and no
        pending entry.
    When:
        record_round folds round 2 in.
    Then:
        A1 should join the confirmation as re-tiered.
    """
    # Arrange
    state, _ = _round(_state(), _deferral("A1", severity="advisory"))
    state, _ = iterate.record_confirmation(state, confirmed=["A1"], declined=[])

    # Act
    state, verdict = _round(
        state, _escalated("A1", None, severity="incidental", confirmed_by_user="1")
    )

    # Assert
    assert [(c["id"], c["how"]) for c in state["to_confirm"]] == [("A1", "re-tiered")]
    assert verdict.verdict == "confirm"


def test_answered_deferrals_should_list_answered_ids_the_last_round_deferred_in_answer_order():
    """Test the answered deferrals keep answer order and ignore other ids.

    Given:
        A round holding deferrals B1 and B2 and a gating B3.
    When:
        answered_deferrals is asked about B3 and B2 confirmed and B1 declined.
    Then:
        It should return B2 then B1.
    """
    # Arrange
    state, _ = _round(_state(), _deferral("B1"), _deferral("B2"), _finding("B3"))

    # Act
    ids = iterate.answered_deferrals(state, ["B3", "B2"], ["B1"])

    # Assert
    assert ids == ["B2", "B1"]


def test_answered_deferrals_should_be_empty_before_any_round():
    """Test a state with no round has no answered deferrals.

    Given:
        A fresh state.
    When:
        answered_deferrals is called.
    Then:
        It should return an empty list.
    """
    # Act & assert
    assert iterate.answered_deferrals(_state(), ["B1"], []) == []


def test_record_round_should_list_a_pending_deferral_once():
    """Test a deferral the consolidator entered in the ledger is not asked twice.

    Given:
        A round holding deferral B1 with its deferred Pending confirmation
        entry.
    When:
        record_round is called.
    Then:
        The confirm list should hold B1 once, from the ledger.
    """
    # Act
    _, verdict = _round(_state(), _deferral(), pending=[("B1", "deferred")])

    # Assert
    assert verdict.verdict == "confirm"
    assert verdict.confirm == [{"id": "B1", "how": "deferred", "source": "pending"}]


def test_record_round_should_ask_about_a_deferral_as_deferred_whatever_its_ledger_kind():
    """Test the tool, not the ledger line, decides a deferral's confirm kind.

    Given:
        A round holding deferral B1 whose Pending confirmation line the
        consolidator left as escalated.
    When:
        record_round is called.
    Then:
        B1's confirm entry should read deferred, and a note should name the
        disagreement.
    """
    # Act
    _, verdict = _round(_state(), _deferral(), pending=[("B1", "escalated")])

    # Assert
    assert verdict.confirm == [{"id": "B1", "how": "deferred", "source": "pending"}]
    assert any(note.startswith("B1 (escalated): the Pending confirmation line does not read") for note in verdict.notes)


def test_record_round_should_charge_no_attempt_to_a_deferral_while_others_gate():
    """Test a deferral consumes no rounds while the loop works on other findings.

    Given:
        max-attempts-per-finding 2 and three rounds in which deferral B1 stays
        open beside gating findings, one of which closes each round, so B1
        would exhaust its attempts in round 3 were it charged.
    When:
        record_round folds round 3 in.
    Then:
        It should continue with only the other finding gating, B1 deferred,
        B1 charged no attempt and never sent to the confirmation as a
        removal.
    """
    # Arrange
    state = _state(caps=_caps(**{"max-attempts-per-finding": 2}))
    state, _ = _round(state, _deferral(), _finding("B2"), _finding("B3"))
    state, second = _round(state, _deferral(), _finding("B3"), closed=["B2"])

    # Act
    state, verdict = _round(state, _deferral(), _finding("B4"), closed=["B3"])

    # Assert
    assert second.verdict == "continue"
    assert verdict.verdict == "continue"
    assert verdict.gating == ["B4"]
    assert verdict.deferred == ["B1"]
    assert "B1" not in state["attempts"]
    assert state["to_confirm"] == []


def test_record_round_should_not_count_a_deferred_regression():
    """Test a regression whose evidence is in doubt does not trip the loop.

    Given:
        regression-floor 1, and rounds 2 and 3 each adding a new finding of
        origin regression that is a deferral, while B1 still gates.
    When:
        record_round folds round 3 in.
    Then:
        It should continue rather than stop on regression-trip, the new
        findings should be new but not regressions, and no revert planned.
    """
    # Arrange
    state = _state(caps=_caps(**{"regression-floor": 1, "regression-budget": 1.0, "stall-rounds": 9,
                                 "max-attempts-per-finding": 9}))
    state, _ = _round(state, _B1)
    state, second = _round(state, _B1, _deferral("B2", origin="regression of B1@1 (abc1234)"))

    # Act
    state, verdict = _round(
        state,
        _B1,
        _deferral("B2", origin="regression of B1@1 (abc1234)"),
        _deferral("B3", origin="regression of B1@2 (def5678)"),
    )

    # Assert
    assert second.verdict == "continue"
    assert verdict.verdict == "continue"
    assert state["rounds"][-1]["new"] == ["B3"]
    assert state["rounds"][-1]["regressions"] == []
    assert verdict.reverts == []
    assert verdict.deferred == ["B2", "B3"]


def test_record_round_should_gate_a_deferral_the_user_confirmed():
    """Test a confirmed deferral gates again in the next round.

    Given:
        A round-1 deferral B1 whose batched confirmation confirmed it.
    When:
        Round 2 holds B1 with Confirmed by user in place of its Escalated line.
    Then:
        The confirmation should answer continue, and round 2 should continue
        with B1 gating and nothing deferred.
    """
    # Arrange
    state, _ = _round(_state(), _deferral())
    state, outcome = iterate.record_confirmation(state, confirmed=["B1"], declined=[])

    # Act
    state, verdict = _round(state, _confirmed())

    # Assert
    assert outcome == "continue"
    assert verdict.verdict == "continue"
    assert verdict.gating == ["B1"]
    assert verdict.deferred == []


def test_record_round_should_confirm_the_closure_of_a_confirmed_deferral():
    """Test a confirmed deferral cannot leave the predicate on a pin.

    Given:
        A run in which B1 was a deferral, the user confirmed it, and round 2
        held it gating under Confirmed by user.
    When:
        Round 3 closes B1 with nothing else open.
    Then:
        It should return confirm, listing B1's closure as a removal, since its
        artifact never showed the defect and so cannot pin its fix.
    """
    # Arrange
    state, _ = _round(_state(), _deferral())
    state, _ = iterate.record_confirmation(state, confirmed=["B1"], declined=[])
    state, _ = _round(state, _confirmed())

    # Act
    state, verdict = _round(state, closed=["B1"])

    # Assert
    assert verdict.verdict == "confirm"
    assert [(c["id"], c["how"], c["source"]) for c in verdict.confirm] == [("B1", "closed", "removal")]


def test_record_round_should_end_clean_once_a_declined_deferral_is_rejected():
    """Test a declined deferral leaves the run through the rejected ledger.

    Given:
        A round-1 deferral B1 whose batched confirmation declined it.
    When:
        Round 2 records B1 rejected with nothing open.
    Then:
        Round 2 should be clean, with no removal to confirm, and the clean
        finish accepted.
    """
    # Arrange
    state, _ = _round(_state(), _deferral())
    state, _ = iterate.record_confirmation(state, confirmed=[], declined=["B1"])

    # Act
    state, verdict = _round(state, rejected=["B1"])

    # Assert
    assert verdict.verdict == "clean"
    assert state["to_confirm"] == []
    iterate.check_clean_finish(state)


@pytest.mark.parametrize("answer", ["confirmed", "declined"])
def test_record_confirmation_should_continue_on_any_answered_deferral(answer):
    """Test an answered deferral always needs one more round.

    Given:
        A confirm round whose only item is deferral B1.
    When:
        The user confirms or declines it.
    Then:
        It should return continue.
    """
    # Arrange
    state, _ = _round(_state(), _deferral(), pending=[("B1", "deferred")])
    answers = {"confirmed": [], "declined": [], answer: ["B1"]}

    # Act
    _, outcome = iterate.record_confirmation(state, **answers)

    # Assert
    assert outcome == "continue"


def test_check_clean_finish_should_refuse_while_a_deferral_is_unanswered():
    """Test an unanswered deferral keeps the run from finishing clean.

    Given:
        A confirm round whose only open item is deferral B1, with no batched
        confirmation recorded.
    When:
        check_clean_finish is called.
    Then:
        It should raise, naming B1 as awaiting the batched confirmation.
    """
    # Arrange
    state, _ = _round(_state(), _deferral())

    # Act / Assert
    with pytest.raises(ValueError, match="await the batched confirmation: `B1`"):
        iterate.check_clean_finish(state)


@pytest.mark.parametrize("answer", ["confirmed", "declined"])
def test_check_clean_finish_should_refuse_while_an_answered_deferral_is_open(answer):
    """Test an answered deferral still open in the last round blocks a clean finish.

    Given:
        A confirm round whose only item is deferral B1, which the user
        confirmed or declined, with no round since to apply the answer.
    When:
        check_clean_finish is called.
    Then:
        It should raise, naming B1 as an open deferral.
    """
    # Arrange
    state, _ = _round(_state(), _deferral(), pending=[("B1", "deferred")])
    answers = {"confirmed": [], "declined": [], answer: ["B1"]}
    state, _ = iterate.record_confirmation(state, **answers)

    # Act / Assert
    with pytest.raises(ValueError, match="deferral is open: `B1`"):
        iterate.check_clean_finish(state)


def test_record_confirmation_should_answer_clean_when_the_deferral_is_not_among_the_answers():
    """Test only an answered deferral forces another round.

    Given:
        A confirm round holding a pending close B3 and no deferral.
    When:
        The user confirms B3.
    Then:
        It should return clean.
    """
    # Arrange
    state, _ = _round(_state(), pending=[("B3", "close")])

    # Act
    _, outcome = iterate.record_confirmation(state, confirmed=["B3"], declined=[])

    # Assert
    assert outcome == "clean"


def _legacy_round(*, open=None, gating=(), pending=(), verdict="continue", confirm=()):
    """A loop round 1 summary as a state file written before schema 3 holds it: no ``deferred``."""
    return {
        "round": 1,
        "document": ".sdlc/reviews/issue-#40/review-1.md",
        "open": open or {},
        "gating": list(gating),
        "closed": [],
        "rejected": [],
        "pending": list(pending),
        "loop_round": 1,
        "head": None,
        "new": [],
        "regressions": [],
        "latent": [],
        "unrecorded": [],
        "unassigned_natures": [],
        "released": [],
        "closures": [],
        "elapsed": 0,
        "tokens_used": None,
        "verdict": {
            "verdict": verdict,
            "condition": None,
            "detail": "",
            "gating": list(gating),
            "debt": [],
            "confirm": list(confirm),
            "notes": [],
            "reverts": [],
            "latent": [],
        },
    }


def test_check_clean_finish_should_accept_a_round_recorded_before_deferrals_existed():
    """Test a state file written before the field still finishes clean.

    Given:
        A confirm round whose summary has no deferred list and records its
        escalations as bools, then a full confirmation.
    When:
        check_clean_finish is called.
    Then:
        It should not raise.
    """
    # Arrange
    state = _state()
    state["rounds"].append(
        _legacy_round(
            pending=[{"id": "B3", "kind": "close"}],
            verdict="confirm",
            confirm=[{"id": "B3", "how": "close", "source": "pending"}],
        )
    )
    state["outstanding"] = ["B3"]
    state, _ = iterate.record_confirmation(state, confirmed=["B3"], declined=[])

    # Act & assert
    iterate.check_clean_finish(state)


def test_record_round_should_charge_an_attempt_to_a_legacy_bool_escalation():
    """Test a round summary that kept only whether a defect was escalated still gates.

    Given:
        A legacy round 1 summary holding B1, an unrepaired escalated defect,
        whose escalation is recorded as a bool.
    When:
        Round 2 holds B1 the same way.
    Then:
        B1 should gate and be charged an attempt, as before the change.
    """
    # Arrange
    state = _state()
    state["rounds"].append(
        _legacy_round(
            open={
                "B1": {
                    "severity": "blocking",
                    "basis": "defect",
                    "escalated": True,
                    "title": "Finding B1",
                    "reference": "`src/mod.py:1`",
                    "origin": None,
                    "nature": "unassigned",
                    "subsystem": None,
                }
            },
            gating=["B1"],
        )
    )

    # Act
    state, verdict = _round(state, _escalated("B1", _UNREPAIRED))

    # Assert
    assert verdict.gating == ["B1"]
    assert state["attempts"]["B1"] == 1


_DEFERRALS = st.lists(
    st.tuples(
        st.sampled_from(["blocking", "advisory"]),
        st.sampled_from([_AFTER_REPAIR, "artifact not found after repair — tests/test_gone.py"]),
    ),
    min_size=1,
    max_size=4,
)


@settings(max_examples=50, deadline=None)
@given(deferrals=_DEFERRALS, incidental=st.integers(min_value=0, max_value=2), loop_round=st.integers(1, 3))
def test_record_round_should_never_report_clean_while_a_deferral_is_open(deferrals, incidental, loop_round):
    """Test a deferral is never clean on its own.

    Given:
        Any round, at loop round 1 to 3, whose open findings are one or more
        blocking or advisory deferrals with either after-repair reason, plus
        any number of incidental findings.
    When:
        record_round is called.
    Then:
        It should return confirm, nothing should gate, and every deferral
        should be both deferred and in the confirm list.
    """
    # Arrange
    state = _state()
    for number in range(1, loop_round):
        state, _ = _round(state, _finding(f"I{90 + number}", "incidental"))
    findings = [
        _escalated(("B" if severity == "blocking" else "A") + str(index + 1), reason, severity=severity)
        for index, (severity, reason) in enumerate(deferrals)
    ] + [_finding(f"I{index + 1}", "incidental") for index in range(incidental)]
    ids = [f.id for f in findings if f.severity != "incidental"]

    # Act
    _, verdict = _round(state, *findings)

    # Assert
    assert verdict.verdict == "confirm"
    assert verdict.gating == []
    assert verdict.deferred == ids
    assert {c["id"] for c in verdict.confirm} == set(ids)


# ---------------------------------------------------------------------------
# The control round and the noise floor
# ---------------------------------------------------------------------------


_HEAD = "a" * 40


def _composed(tmp_path, *findings, round, reviewers=2, roles=("general-purpose",), **ledgers):
    """Return a round document whose file carries a Composition line, so its composition can be read."""
    directory = tmp_path / f"r{reviewers}-{'-'.join(roles)}"
    directory.mkdir(exist_ok=True)
    path = directory / f"review-1.{round}.md"
    names = ", ".join(f"`{r}`" for r in roles)
    path.write_text(f"# Review\n\nComposition: `{reviewers}` reviewer(s) per role across role(s) {names}.\n")
    document = _document(*findings, round=round, **{k: v for k, v in ledgers.items() if k != "dispositions"})
    return dataclasses.replace(document, path=str(path), dispositions=ledgers.get("dispositions", {}))


def _control(state, *findings, now=T0, **ledgers):
    document = _document(*findings, round=len(state["rounds"]) + 1, **ledgers)
    return iterate.record_round(state, document, head=_HEAD, control=True, now=now)


def _first(**caps):
    """Return a run whose round 1, reviewed at `_HEAD`, holds B1 open."""
    state, _ = iterate.record_round(_state(caps=_caps(**caps)), _document(_B1), head=_HEAD, now=T0)
    return state


def test_new_state_should_record_an_approved_control_round():
    """Test the gate's answer on the control round is part of the budget.

    Given:
        A gate approving the control round.
    When:
        new_state is called with control_round=True.
    Then:
        The budget should record it.
    """
    # Act
    state = iterate.new_state(
        40, caps=_caps(), approved_files=["src/**"], push="never", wall_clock="2h", tokens=None,
        control_round=True, now=T0,
    )

    # Assert
    assert state["budget"]["control-round"] is True


def test_amend_gate_should_change_the_control_round_only_when_passed():
    """Test a resume keeps the control-round answer unless the user changes it.

    Given:
        A run whose gate declined the control round.
    When:
        amend_gate is called without control_round, then with control_round=True.
    Then:
        The first should keep it declined and record no change of it; the
        second should approve it and record the change.
    """
    # Arrange
    state = _state()

    # Act
    kept = iterate.amend_gate(state, push="each-round", now=T0)
    changed = iterate.amend_gate(state, control_round=True, now=T0)

    # Assert
    assert kept["budget"]["control-round"] is False
    assert "control-round" not in kept["history"][-1]["changed"]
    assert changed["budget"]["control-round"] is True
    assert changed["history"][-1]["changed"] == {"control-round": True}


def _with_control():
    state = _first(**{"max-attempts-per-finding": 9})
    state, _ = _control(state, _B1)
    state, _ = _round(state, _B1)
    return state


def test_loop_rounds_should_return_only_the_counted_rounds():
    """Test the control round is recorded but not listed as counted.

    Given:
        A run with round 1, a control round and round 2 recorded.
    When:
        loop_rounds is read.
    Then:
        The state should hold three rounds, of which the two counted ones
        should be returned, numbered 1 and 2.
    """
    # Arrange
    state = _with_control()

    # Act
    counted = iterate.loop_rounds(state)

    # Assert
    assert len(state["rounds"]) == 3
    assert [r["loop_round"] for r in counted] == [1, 2]


def test_loop_round_should_count_only_the_counted_rounds():
    """Test the loop round skips the control round.

    Given:
        A run with round 1, a control round and round 2 recorded.
    When:
        loop_round is read.
    Then:
        It should be 2.
    """
    # Arrange
    state = _with_control()

    # Act
    number = iterate.loop_round(state)

    # Assert
    assert number == 2


def test_find_control_round_should_return_the_control_round():
    """Test the control round is found among the recorded rounds.

    Given:
        A run with round 1, a control round and round 2 recorded.
    When:
        find_control_round is called.
    Then:
        It should return the second round recorded.
    """
    # Arrange
    state = _with_control()

    # Act
    control = iterate.find_control_round(state)

    # Assert
    assert control is state["rounds"][1]


def test_find_control_round_should_return_none_without_a_control_round():
    """Test a run that ran no control round has none.

    Given:
        A run with round 1 recorded.
    When:
        find_control_round is called.
    Then:
        It should return None, and loop_round should be 1.
    """
    # Arrange
    state = _first()

    # Act & assert
    assert iterate.find_control_round(state) is None
    assert iterate.loop_round(state) == 1


_ROUND_2 = ".sdlc/reviews/issue-#40/review-1.2.md"


def _approved(state):
    state["budget"]["control-round"] = True
    return state


def _round_file(tmp_path, *, head=_HEAD, dirty=False):
    """Return the path of a round document whose metadata records ``head`` and ``dirty`` (omitted when None)."""
    path = tmp_path / "review-1.2.md"
    path.write_text("# Review\n")
    metadata = {k: v for k, v in (("head", head), ("worktree_dirty", dirty)) if v is not None}
    Path(pr_state.metadata_path(path)).write_text(json.dumps(metadata))
    return str(path)


@pytest.mark.parametrize(
    ("arrange", "due"),
    [
        (lambda s: _approved(s), True),
        (lambda s: s, False),
        (lambda s: _control(_approved(s), _B1)[0], False),
        (lambda s: _round(_approved(s), _B1)[0], False),
    ],
    ids=["approved-after-round-1", "not-approved", "control-recorded", "after-round-2"],
)
def test_control_due_should_hold_only_after_round_1_of_an_approved_run(arrange, due):
    """Test the one predicate for "the control round is due".

    Given:
        Round 1 recorded, then the gate's approval, a control round or a
        round 2 as the case says.
    When:
        control_due is called.
    Then:
        It should hold only when the gate approved it, loop round 1 is the
        last counted round and no control round exists.
    """
    # Arrange
    state = arrange(_first())

    # Act & assert
    assert iterate.control_due(state) is due


def _confirmed_first():
    """Return an approved run whose round 1, reviewed at `_HEAD`, returned confirm and whose B1 removal was declined."""
    state, verdict = iterate.record_round(
        _approved(_state()), _document(pending=[("B1", "close")]), head=_HEAD, now=T0
    )
    assert verdict.verdict == "confirm"
    return state


def test_control_due_should_not_hold_after_a_round_1_that_returned_confirm():
    """Test the control round follows only a round 1 that returned continue.

    Given:
        An approved run whose round 1 returned confirm.
    When:
        control_due is called before and after the batched confirmation
        declines the pending removal, which returns continue.
    Then:
        It should not hold either time.
    """
    # Arrange
    state = _confirmed_first()

    # Act
    before = iterate.control_due(state)
    state, outcome = iterate.record_confirmation(state, confirmed=[], declined=["B1"])
    after = iterate.control_due(state)

    # Assert
    assert outcome == "continue"
    assert before is False
    assert after is False


def test_check_control_should_refuse_a_round_after_a_round_1_that_returned_confirm(tmp_path):
    """Test the round applying round 1's confirmation answers is not a control round.

    Given:
        An approved run whose round 1 returned confirm, answered by the
        batched confirmation.
    When:
        check_control is called for an unchanged, clean round.
    Then:
        It should say round 1 did not return continue, naming its verdict.
    """
    # Arrange
    state, _ = iterate.record_confirmation(_confirmed_first(), confirmed=[], declined=["B1"])

    # Act
    reasons = iterate.check_control(state, _round_file(tmp_path))

    # Assert
    assert reasons == ["round 1 did not return `continue` (it returned `confirm`)"]


@pytest.mark.parametrize(
    "arrange",
    [
        lambda: _approved(_state()),
        lambda: _approved(_first()),
        lambda: _first(),
        lambda: _control(_approved(_first()), _B1)[0],
        lambda: _round(_approved(_first()), _B1)[0],
        lambda: _confirmed_first(),
        lambda: iterate.record_confirmation(_confirmed_first(), confirmed=[], declined=["B1"])[0],
    ],
    ids=[
        "no-round", "approved-after-round-1", "not-approved", "control-recorded",
        "after-round-2", "round-1-confirm", "round-1-confirm-answered",
    ],
)
def test_control_due_should_agree_with_check_control_on_an_unchanged_clean_round(arrange, tmp_path):
    """Test "the control round is due" has one definition.

    Given:
        A run in each state the control round's due-ness turns on: no round,
        approval or not, a control round recorded, a round 2, and a round 1
        that returned confirm, answered or not.
    When:
        control_due is called, and check_control for a round over the
        previous round's HEAD, unchanged and clean.
    Then:
        control_due should hold exactly when check_control gives no reason.
    """
    # Arrange
    state = arrange()

    # Act
    due = iterate.control_due(state)
    reasons = iterate.check_control(state, _round_file(tmp_path))

    # Assert
    assert due is (reasons == [])


def test_check_control_should_accept_an_unchanged_clean_round(tmp_path):
    """Test a round over the previous HEAD, clean, with nothing checked since, is a control round.

    Given:
        An approved run whose round 1 reviewed at a head, and nothing
        checked or reverted since.
    When:
        check_control is called for a round whose metadata records that
        head and worktree_dirty false.
    Then:
        It should return no reason.
    """
    # Act
    reasons = iterate.check_control(_approved(_first()), _round_file(tmp_path))

    # Assert
    assert reasons == []


def _with_check(state):
    return iterate.record_check(state, "c" * 40)


def _with_revert(state):
    plan = {"commit": "abc1234", "finding": "B1", "regressions": ["B2"], "guard": "revert-on-regression"}
    return iterate.record_revert(state, plan, revert_commit="d" * 40, reverted="e" * 40, now=T0)


@pytest.mark.parametrize(
    ("arrange", "head", "dirty", "reason"),
    [
        (lambda s: s, "b" * 40, False, "is not the previous round's"),
        (lambda s: s, None, False, "(none recorded) is not the previous round's"),
        (lambda s: s, _HEAD, True, "its tree was dirty"),
        (lambda s: s, _HEAD, None, "records no worktree_dirty: false"),
        (lambda s: s, _HEAD, "false", "records no worktree_dirty: false"),
        (_with_check, _HEAD, False, "a remediation commit was recorded since the previous round"),
        (_with_revert, _HEAD, False, "a remediation commit was recorded since the previous round"),
    ],
    ids=["head-moved", "no-head", "dirty", "dirty-absent", "dirty-not-a-bool", "checked-since", "reverted-since"],
)
def test_check_control_should_refuse_a_round_that_is_not_over_unchanged_code(
    tmp_path, arrange, head, dirty, reason
):
    """Test an unchanged tree is checked, not trusted.

    Given:
        An approved run whose round 1 reviewed at a head, then optionally a
        checked commit or a revert.
    When:
        check_control is called for a round whose metadata records a moved
        or missing head, a dirty or unstated tree, or after that commit or
        revert.
    Then:
        It should return the reason the round is not a control round.
    """
    # Arrange
    state = arrange(_approved(_first()))

    # Act
    reasons = iterate.check_control(state, _round_file(tmp_path, head=head, dirty=dirty))

    # Assert
    assert len(reasons) == 1
    assert reason in reasons[0]


def test_check_control_should_refuse_a_round_the_gate_did_not_approve(tmp_path):
    """Test the gate's answer on the control round is enforced, not only advised.

    Given:
        A run whose gate declined the control round, with round 1 recorded.
    When:
        check_control is called for an unchanged, clean round.
    Then:
        It should say the gate did not approve a control round.
    """
    # Act
    reasons = iterate.check_control(_first(), _round_file(tmp_path))

    # Assert
    assert reasons == ["the gate did not approve a control round"]


def test_check_control_should_refuse_a_control_round_after_loop_round_2(tmp_path):
    """Test the control round repeats loop round 1 and no later round.

    Given:
        An approved run with rounds 1 and 2 recorded at the same head.
    When:
        check_control is called for an unchanged, clean round.
    Then:
        It should say the round does not follow loop round 1.
    """
    # Arrange
    state = _approved(_first(**{"max-attempts-per-finding": 9}))
    state, _ = iterate.record_round(state, _document(_B1, round=2), head=_HEAD, now=T0)

    # Act
    reasons = iterate.check_control(state, _round_file(tmp_path))

    # Assert
    assert len(reasons) == 1
    assert "does not follow loop round 1" in reasons[0]


def test_check_control_should_refuse_a_control_round_before_any_round(tmp_path):
    """Test the control round repeats a recorded round.

    Given:
        A gated run with no round recorded.
    When:
        check_control is called.
    Then:
        It should say no round precedes it.
    """
    # Act
    reasons = iterate.check_control(_state(), _round_file(tmp_path))

    # Assert
    assert reasons == ["no round precedes it: the control round repeats a recorded round"]


def test_check_control_should_refuse_a_second_control_round(tmp_path):
    """Test a run has at most one control round.

    Given:
        An approved run with round 1 and a control round recorded at the
        same head.
    When:
        check_control is called again for an unchanged, clean round.
    Then:
        It should say the run already has a control round, naming it.
    """
    # Arrange
    state, _ = _control(_approved(_first()), _B1)

    # Act
    reasons = iterate.check_control(state, _round_file(tmp_path))

    # Assert
    assert len(reasons) == 1
    assert "already has a control round" in reasons[0]
    assert state["rounds"][1]["document"] in reasons[0]


def test_record_round_should_record_a_control_round_without_counting_it():
    """Test a control round keeps the loop round it repeats and returns control.

    Given:
        Round 1 with B1 open.
    When:
        record_round is called with control=True for a round carrying B1.
    Then:
        It should return control with B1 gating, mark the summary control at
        loop round 1, and record the history event as a control round.
    """
    # Act
    state, verdict = _control(_first(), _B1)

    # Assert
    summary = state["rounds"][-1]
    assert verdict.verdict == "control"
    assert verdict.gating == ["B1"]
    assert (summary["control"], summary["loop_round"]) == (True, 1)
    assert state["history"][-1]["control"] is True
    assert state["history"][-1]["round"] == 1
    assert iterate.loop_round(state) == 1


def test_record_round_should_never_return_clean_for_a_control_round():
    """Test a control round cannot end the run.

    Given:
        Round 1 with an incidental finding only.
    When:
        A control round carrying nothing that gates is recorded.
    Then:
        It should return control, not clean.
    """
    # Arrange
    state, _ = _round(_state(), _finding("I1", "incidental"))

    # Act
    _, verdict = _control(state, _finding("I1", "incidental"))

    # Assert
    assert verdict.verdict == "control"


def test_record_round_should_not_advance_max_rounds_on_a_control_round():
    """Test max-rounds counts the counted rounds only.

    Given:
        max-rounds 2, round 1 with B1 and B2, and a control round.
    When:
        Round 2 is recorded, closing B2.
    Then:
        The control round should return control and round 2 should stop on
        max-rounds as the second round.
    """
    # Arrange
    state = _state(caps=_caps(**{"max-rounds": 2, "max-attempts-per-finding": 9}))
    state, _ = _round(state, _B1, _finding("B2"))
    state, control = _control(state, _B1, _finding("B2"))

    # Act
    _, verdict = _round(state, _B1, closed=["B2"])

    # Assert
    assert control.verdict == "control"
    assert (verdict.verdict, verdict.condition) == ("stop", "max-rounds")
    assert verdict.detail.startswith("2 rounds reached max-rounds")


def test_record_round_should_check_only_the_budget_on_a_control_round():
    """Test no round cap stops a control round.

    Given:
        max-rounds 1, so round 1 already stopped on it.
    When:
        A control round is recorded.
    Then:
        It should return control: the control round checks no round cap.
    """
    # Arrange
    state = _state(caps=_caps(**{"max-rounds": 1}))
    state, first = _round(state, _B1)

    # Act
    _, verdict = _control(state, _B1)

    # Assert
    assert first.condition == "max-rounds"
    assert verdict.verdict == "control"


def test_record_round_should_stop_a_control_round_on_the_budget():
    """Test the budget is the one stop a control round can return.

    Given:
        A one-hour wall clock and round 1 recorded at the gate.
    When:
        A control round is recorded two hours later.
    Then:
        It should stop on the budget.
    """
    # Arrange
    state, _ = _round(_state(wall_clock="1h"), _B1)

    # Act
    _, verdict = _control(state, _B1, now=T0 + timedelta(hours=2))

    # Assert
    assert (verdict.verdict, verdict.condition) == ("stop", "budget")


def test_record_round_should_judge_advisories_in_a_control_round_as_round_1_was():
    """Test a control round does not advance advisory-gates-for-rounds.

    Given:
        advisory-gates-for-rounds 1 and a round 1 with an advisory criterion
        finding.
    When:
        A control round carrying it is recorded, then round 2.
    Then:
        The advisory should gate in the control round, as in round 1, and
        stop gating in round 2.
    """
    # Arrange
    advisory = _finding("A1", "advisory", basis="criterion")
    state = _state(caps=_caps(**{"advisory-gates-for-rounds": 1}))
    state, _ = _round(state, _B1, advisory)

    # Act
    state, control = _control(state, _B1, advisory)
    _, second = _round(state, _B1, advisory)

    # Assert
    assert "A1" in control.gating
    assert "A1" not in second.gating and "A1" in second.debt


def test_record_round_should_not_count_a_control_round_toward_stall_rounds():
    """Test a control round that closes nothing does not stall the run.

    Given:
        stall-rounds 2, round 1 with B1, and a control round closing nothing.
    When:
        Round 2, closing nothing and raising B2, is recorded.
    Then:
        It should continue: only one counted round after the first closed
        nothing.
    """
    # Arrange
    state = _state(caps=_caps(**{"stall-rounds": 2, "max-attempts-per-finding": 9}))
    state, _ = _round(state, _B1)
    state, _ = _control(state, _B1)

    # Act
    _, verdict = _round(state, _B1, _finding("B2"))

    # Assert
    assert verdict.verdict == "continue"


def test_record_round_should_charge_no_attempt_in_a_control_round():
    """Test a control round answers no remediation, so it charges none.

    Given:
        Round 1 with B1 open.
    When:
        A control round carrying B1 is recorded, then round 2 carrying it.
    Then:
        B1 should have no attempt after the control round and one after
        round 2.
    """
    # Arrange
    state = _first()

    # Act
    after_control, _ = _control(state, _B1)
    after_second, _ = _round(after_control, _B1)

    # Assert
    assert after_control["attempts"].get("B1", 0) == 0
    assert after_second["attempts"]["B1"] == 1


def test_record_round_should_release_nothing_in_a_control_round():
    """Test a control round does not advance the latent release.

    Given:
        latent-release-from-round 1 and round 1 with B1.
    When:
        A control round raises a new latent rule finding.
    Then:
        The finding should gate and nothing be released.
    """
    # Arrange
    state = _first(**{"latent-release-from-round": 1})

    # Act
    state, verdict = _control(state, _B1, _attributed("B5", "latent", basis="rule"))

    # Assert
    assert state["rounds"][-1]["released"] == []
    assert "B5" in verdict.gating
    assert verdict.latent == ["B5"]


def test_record_round_should_plan_no_revert_in_a_control_round():
    """Test a control round leaves the planned reverts as they were.

    Given:
        Round 2 planning a revert of the commit a regression came from.
    When:
        A control round carrying another regression is recorded.
    Then:
        It should plan no revert and keep round 2's plan pending.
    """
    # Arrange
    state, _ = _round(_state(), _B1)
    state, second = _round(state, _B1, _attributed("B2", "regression of B1@1 (abc1234)"))
    planned = list(state["pending_reverts"])

    # Act
    state, verdict = _control(
        state, _B1, _attributed("B2", "regression of B1@1 (abc1234)"), _attributed("B3", "regression of B1@1 (abc1234)")
    )

    # Assert
    assert second.reverts and planned == second.reverts
    assert verdict.reverts == []
    assert state["pending_reverts"] == planned


def test_record_round_should_send_a_control_rounds_removal_to_the_confirmation():
    """Test a seeded finding a control round removed is confirmed like any removal.

    Given:
        Round 1 with a blocking criterion finding.
    When:
        A control round rejects it.
    Then:
        It should join the batched confirmation as rejected.
    """
    # Arrange
    state, _ = _round(_state(), _finding("B1", basis="criterion"))

    # Act
    state, _ = _control(state, rejected=["B1"])

    # Assert
    assert [(c["id"], c["how"]) for c in state["to_confirm"]] == [("B1", "rejected")]


def test_record_round_should_send_a_defect_a_control_round_closed_to_the_confirmation():
    """Test no close is a machine close on unchanged code.

    Given:
        Round 1 with a gating blocking defect finding, not confirmed by the
        user.
    When:
        A control round closes it.
    Then:
        It should not be a pin closure, and it should join the batched
        confirmation as closed.
    """
    # Arrange
    state, _ = _round(_state(), _finding("B1"))

    # Act
    state, _ = _control(state, closed=["B1"])

    # Assert
    control = state["rounds"][-1]
    assert control["pin_closures"] == []
    assert [(c["id"], c["how"]) for c in state["to_confirm"]] == [("B1", "closed")]


def test_record_round_should_mark_a_control_rounds_removal_at_the_confirmation():
    """Test a removal made on unchanged code reaches the confirmation labelled.

    Given:
        Round 1 with a gating blocking defect finding, closed by a control
        round.
    When:
        The next counted round holds nothing open.
    Then:
        The to_confirm entry should be marked control, and the confirm item
        should name its source as a control round removal.
    """
    # Arrange
    state, _ = _round(_state(), _finding("B1"))
    state, _ = _control(state, closed=["B1"])

    # Act
    state, verdict = _round(state)

    # Assert
    assert [(c["id"], c.get("control")) for c in state["to_confirm"]] == [("B1", True)]
    assert [(c["id"], c["source"]) for c in verdict.confirm] == [("B1", "removal, control round")]


@settings(max_examples=40, deadline=None)
@given(before=st.integers(1, 4), after=st.integers(0, 4))
def test_record_round_should_number_the_counted_rounds_whatever_follows_the_control(before, after):
    """Test the control round never shifts the loop numbering.

    Given:
        Any number of counted rounds before and after one control round,
        each carrying B1, with every cap out of reach.
    When:
        The rounds are recorded.
    Then:
        Each counted round's loop_round should be its position among the
        counted rounds, the control round should keep the loop round it
        follows and return control, and loop_round should count the counted
        rounds.
    """
    # Arrange
    caps = _caps(**{"max-rounds": 99, "max-attempts-per-finding": 99, "stall-rounds": 99})
    state = _state(caps=caps)
    for _ in range(before):
        state, _ = _round(state, _B1)

    # Act
    state, control = _control(state, _B1)
    for _ in range(after):
        state, _ = _round(state, _B1)

    # Assert
    assert control.verdict == "control"
    assert [r["loop_round"] for r in iterate.loop_rounds(state)] == list(range(1, before + after + 1))
    assert iterate.find_control_round(state)["loop_round"] == before
    assert iterate.loop_round(state) == before + after


def test_tier_basis_counts_should_count_every_tier_and_basis():
    """Test a tier × basis grid lists every cell, counted.

    Given:
        Two blocking defects and an advisory with no recorded basis.
    When:
        tier_basis_counts is called.
    Then:
        Every tier should list every basis plus unrecorded, with those counts
        and zero elsewhere.
    """
    # Arrange
    entries = [
        {"severity": "blocking", "basis": "defect"},
        {"severity": "blocking", "basis": "defect"},
        {"severity": "advisory", "basis": "unrecorded"},
    ]

    # Act
    counts = iterate.tier_basis_counts(entries)

    # Assert
    assert set(counts) == set(pr_state.SEVERITIES)
    for row in counts.values():
        assert set(row) == {*pr_state.BASES, "unrecorded"}
    assert counts["blocking"]["defect"] == 2
    assert counts["advisory"]["unrecorded"] == 1
    assert sum(n for row in counts.values() for n in row.values()) == 3


@settings(max_examples=60, deadline=None)
@given(
    entries=st.lists(
        st.fixed_dictionaries(
            {
                "severity": st.sampled_from(pr_state.SEVERITIES),
                "basis": st.sampled_from((*pr_state.BASES, "unrecorded")),
            }
        ),
        max_size=12,
    )
)
def test_tier_basis_counts_should_count_each_entry_once(entries):
    """Test the grid partitions the entries.

    Given:
        Any list of entries with a tier and a basis.
    When:
        tier_basis_counts is called.
    Then:
        The cells should sum to the number of entries, each cell counting its
        own entries.
    """
    # Act
    counts = iterate.tier_basis_counts(entries)

    # Assert
    assert sum(n for row in counts.values() for n in row.values()) == len(entries)
    for entry in entries:
        expected = sum(1 for e in entries if e == entry)
        assert counts[entry["severity"]][entry["basis"]] == expected


def test_composition_should_read_the_reviewers_and_roles(tmp_path):
    """Test a round's composition is read from its Composition line.

    Given:
        A round document run with 3 reviewers per role across two roles.
    When:
        composition is called with its path.
    Then:
        It should return 3 and both roles.
    """
    # Arrange
    document = _composed(tmp_path, round=1, reviewers=3, roles=("python", "docs"))

    # Act
    reviewers, roles = iterate.composition(document.path)

    # Assert
    assert reviewers == 3
    assert roles == ["python", "docs"]


def test_composition_should_return_nothing_for_an_unreadable_document(tmp_path):
    """Test a document that cannot be read has no composition.

    Given:
        A path with no file.
    When:
        composition is called.
    Then:
        It should return (None, []).
    """
    # Act & assert
    assert iterate.composition(str(tmp_path / "missing.md")) == (None, [])


def _measured(tmp_path, carried=(), **caps):
    """Return a run whose control round closed B1, rejected A1, re-tiered B3 and raised a latent judgement advisory.

    ``carried`` findings are open, unchanged, in round 1 and the control round.
    """
    round_1 = _composed(
        tmp_path,
        _finding("B1"),
        _finding("A1", "advisory", basis="criterion"),
        _finding("B3", basis="rule"),
        _finding("B4", basis="criterion"),
        _finding("B7", basis="criterion"),
        *carried,
        round=1,
    )
    state, _ = iterate.record_round(_state(caps=_caps(**caps)), round_1, head=_HEAD, now=T0)
    control = _composed(
        tmp_path,
        _finding("B3", "advisory", basis="rule"),
        _finding("B7", basis="criterion"),
        _attributed("A9", "latent", severity="advisory", basis="judgement"),
        *carried,
        round=2,
        closed=["B1"],
        rejected=["A1"],
        pending=[("B4", "close")],
        dispositions={
            "B1": {"disposition": "close", "agreement": "split", "applied": "—"},
            "A1": {"disposition": "reject", "agreement": "majority", "applied": "—"},
            "B3": {"disposition": "carry", "agreement": "unanimous", "applied": "—"},
            "B7": {"disposition": "carry", "agreement": "unanimous", "applied": "—"},
        },
    )
    state, verdict = iterate.record_round(state, control, head=_HEAD, control=True, now=T0)
    return state, verdict


@pytest.mark.parametrize(
    ("summary", "disposition"),
    [
        ({"open": {}, "closed": ["X1"], "rejected": [], "pending": []}, "close"),
        ({"open": {}, "closed": [], "rejected": ["X1"], "pending": []}, "reject"),
        (
            {"open": {"X1": {"severity": "advisory", "basis": "defect"}}, "closed": [], "rejected": [], "pending": []},
            "re-tier",
        ),
        (
            {
                "open": {"X1": {"severity": "blocking", "basis": "defect"}},
                "closed": [],
                "rejected": [],
                "pending": [{"id": "X1", "kind": "re-tier"}],
            },
            "re-tier",
        ),
    ],
    ids=["close", "reject", "re-tier-by-severity", "re-tier-by-pending-kind"],
)
def test_noise_floor_should_count_each_flip_under_its_disposition(tmp_path, summary, disposition):
    """Test each kind of flip is counted under its disposition.

    Given:
        A previous round holding one blocking defect, and a control round's
        summary that closed, rejected or re-tiered it (by a severity change or
        by a pending re-tier) and raised nothing new.
    When:
        noise_floor is called directly.
    Then:
        It should count exactly one flip, under that disposition at the
        finding's previous tier × basis, no new finding, and the document's
        composition.
    """
    # Arrange
    previous = {"open": {"X1": {"severity": "blocking", "basis": "defect"}}}
    document = _composed(tmp_path, round=2)

    # Act
    floor = iterate.noise_floor(previous, {**summary, "new": []}, document)

    # Assert
    assert floor["flipped"][disposition]["blocking"]["defect"] == 1
    assert sum(n for g in floor["flipped"].values() for row in g.values() for n in row.values()) == 1
    assert sum(n for row in floor["new"].values() for n in row.values()) == 0
    assert (floor["reviewers_per_role"], floor["roles"]) == (2, ["general-purpose"])


def test_record_round_should_record_the_control_rounds_noise_floor(tmp_path):
    """Test the control round's noise floor.

    Given:
        A round 1 and a control round that closed a blocking defect, rejected
        an advisory criterion finding, re-tiered a blocking rule finding to
        advisory, put a blocking criterion close in the pending ledger and
        raised a latent advisory judgement finding, with a split and a
        majority disposition, at 2 reviewers per role.
    When:
        The control round is recorded.
    Then:
        Its summary's noise_floor should count the new finding and each flip
        by tier × basis under its disposition, count two disagreements, and
        record the composition.
    """
    # Act
    state, _ = _measured(tmp_path)

    # Assert
    floor = state["rounds"][-1]["noise_floor"]
    assert floor["new"]["advisory"]["judgement"] == 1
    assert sum(n for row in floor["new"].values() for n in row.values()) == 1
    assert floor["flipped"]["close"]["blocking"]["defect"] == 1
    assert floor["flipped"]["close"]["blocking"]["criterion"] == 1
    assert floor["flipped"]["reject"]["advisory"]["criterion"] == 1
    assert floor["flipped"]["re-tier"]["blocking"]["rule"] == 1
    assert {d: sum(n for row in g.values() for n in row.values()) for d, g in floor["flipped"].items()} == {
        "close": 2,
        "reject": 1,
        "re-tier": 1,
    }
    assert floor["disagreement"] == 2
    assert (floor["reviewers_per_role"], floor["roles"]) == (2, ["general-purpose"])


def test_comparable_floor_should_return_the_floor_only_for_the_same_composition(tmp_path):
    """Test a floor is compared only with rounds run the same way.

    Given:
        A run with a control round at 2 reviewers per role across
        general-purpose.
    When:
        comparable_floor is called for a round of that composition, one with
        another reviewer count and one with another role.
    Then:
        It should return the floor for the first and None for the others.
    """
    # Arrange
    state, _ = _measured(tmp_path)
    same = _composed(tmp_path, round=3)
    more = _composed(tmp_path, round=3, reviewers=3)
    other = _composed(tmp_path, round=3, roles=("python",))

    # Act & assert
    assert iterate.comparable_floor(state, same.path) == state["rounds"][1]["noise_floor"]
    assert iterate.comparable_floor(state, more.path) is None
    assert iterate.comparable_floor(state, other.path) is None


def test_comparable_floor_should_return_none_without_a_measured_floor(tmp_path):
    """Test a run without a control round, or whose control's composition is unreadable, compares with nothing.

    Given:
        A run with no control round, and one whose control document has no
        file.
    When:
        comparable_floor is called.
    Then:
        It should return None for both.
    """
    # Arrange
    document = _composed(tmp_path, round=2)
    unmeasured, _ = _control(_first(), _B1)

    # Act & assert
    assert iterate.comparable_floor(_first(), document.path) is None
    assert iterate.comparable_floor(unmeasured, document.path) is None


def _floor(**cells):
    grid = iterate.tier_basis_counts([])
    for key, n in cells.items():
        tier, basis = key.split("_")
        grid[tier][basis] = n
    return {"new": grid}


@pytest.mark.parametrize(
    ("floor", "latents", "expected"),
    [
        (None, [{"severity": "advisory", "basis": "rule"}], None),
        (_floor(advisory_rule=1), [], None),
        (_floor(advisory_rule=1), [{"severity": "advisory", "basis": "rule"}], iterate.WITHIN_NOISE),
        (_floor(advisory_rule=1), [{"severity": "advisory", "basis": "rule"}] * 2, iterate.ABOVE_NOISE),
        (_floor(advisory_rule=1), [{"severity": "blocking", "basis": "rule"}], iterate.ABOVE_NOISE),
    ],
    ids=["no-floor", "no-latents", "at-floor", "above-a-cell", "another-cell"],
)
def test_noise_mark_should_mark_new_latents_against_the_floor(floor, latents, expected):
    """Test a round's new latents are within noise only when no cell exceeds the floor.

    Given:
        No floor, no latents, latents at the floor, above it in its cell, or
        in a cell the floor holds none of.
    When:
        noise_mark is called.
    Then:
        It should say nothing, within noise or above noise accordingly.
    """
    # Act & assert
    assert iterate.noise_mark(floor, latents) == expected


_CELL = st.fixed_dictionaries(
    {"severity": st.sampled_from(pr_state.SEVERITIES), "basis": st.sampled_from(pr_state.BASES)}
)


@settings(max_examples=80, deadline=None)
@given(floor_entries=st.lists(_CELL, max_size=8), latents=st.lists(_CELL, min_size=1, max_size=8))
def test_noise_mark_should_be_within_noise_exactly_when_no_cell_exceeds_the_floor(floor_entries, latents):
    """Test the noise mark's invariant.

    Given:
        Any floor of new findings and any non-empty list of new latents.
    When:
        noise_mark is called.
    Then:
        It should be within noise exactly when, tier × basis, the latents
        number no more than the floor's, and above noise otherwise.
    """
    # Arrange
    floor = {"new": iterate.tier_basis_counts(floor_entries)}
    counts = iterate.tier_basis_counts(latents)
    within = all(
        n <= floor["new"][tier][basis] for tier, row in counts.items() for basis, n in row.items()
    )

    # Act
    mark = iterate.noise_mark(floor, latents)

    # Assert
    assert mark == (iterate.WITHIN_NOISE if within else iterate.ABOVE_NOISE)


def test_latent_release_round_should_default_to_the_cap():
    """Test the release starts at the configured cap without a control round.

    Given:
        A run with the default caps and one with latent-release-from-round 5.
    When:
        latent_release_round is called.
    Then:
        It should return 3 and 5.
    """
    # Act & assert
    assert iterate.latent_release_round(_first(), _ROUND_2) == 3
    assert iterate.latent_release_round(_first(**{"latent-release-from-round": 5}), _ROUND_2) == 5


def test_latent_release_round_should_fall_back_to_3_for_a_run_without_the_key():
    """Test a run gated before the key existed keeps the old constant.

    Given:
        A run whose caps carry no latent-release-from-round.
    When:
        latent_release_round is called.
    Then:
        It should return 3.
    """
    # Arrange
    state = _first()
    del state["caps"]["latent-release-from-round"]

    # Act & assert
    assert iterate.latent_release_round(state, _ROUND_2) == iterate.DEFAULT_LATENT_RELEASE_FROM_ROUND == 3


def test_latent_release_round_should_move_to_the_round_after_a_noisy_control(tmp_path):
    """Test measured noise brings the release forward.

    Given:
        A control round after round 1 that raised a new judgement finding.
    When:
        latent_release_round is called.
    Then:
        It should return 2, the loop round after the control.
    """
    # Arrange
    state, _ = _measured(tmp_path)

    # Act & assert
    assert iterate.latent_release_round(state, _composed(tmp_path, round=3).path) == 2


def test_latent_release_round_should_keep_the_cap_for_a_round_of_another_composition(tmp_path):
    """Test the release, like every calibration, applies only against a floor of the same composition.

    Given:
        A control round after round 1, at 2 reviewers per role across
        general-purpose, that raised a new judgement finding.
    When:
        latent_release_round is called for a round with another reviewer
        count and for one with another role.
    Then:
        It should return the cap, 3, for both.
    """
    # Arrange
    state, _ = _measured(tmp_path)
    more = _composed(tmp_path, round=3, reviewers=3)
    other = _composed(tmp_path, round=3, roles=("python",))

    # Act & assert
    assert iterate.latent_release_round(state, more.path) == 3
    assert iterate.latent_release_round(state, other.path) == 3


def _composition_file(root, reviewers, roles):
    path = Path(root) / "review-1.3.md"
    names = ", ".join(f"`{r}`" for r in roles)
    path.write_text(f"# Review\n\nComposition: `{reviewers}` reviewer(s) per role across role(s) {names}.\n")
    return str(path)


@settings(max_examples=60, deadline=None)
@given(cap=st.integers(1, 8), before=st.integers(1, 6))
def test_latent_release_round_should_never_raise_the_cap(cap, before):
    """Test the control can only bring the release forward.

    Given:
        Any latent-release-from-round cap, and a control round following any
        number of counted rounds whose floor holds a new judgement finding,
        compared with a round of the same composition.
    When:
        latent_release_round is called.
    Then:
        It should be at least 1 and at most the cap.
    """
    # Arrange
    floor = {
        "new": {"advisory": {"judgement": 1}},
        "reviewers_per_role": 2,
        "roles": ["general-purpose"],
    }
    rounds = [{"loop_round": n} for n in range(1, before + 1)]
    state = {
        "caps": {"latent-release-from-round": cap},
        "rounds": [*rounds, {"control": True, "loop_round": before, "noise_floor": floor}],
    }
    with tempfile.TemporaryDirectory() as root:
        path = _composition_file(root, 2, ["general-purpose"])

        # Act
        release = iterate.latent_release_round(state, path)

    # Assert
    assert 1 <= release <= cap


_STEMS = st.from_regex(r"[a-z][a-z0-9-]{0,15}", fullmatch=True)


@settings(max_examples=60, deadline=None)
@given(reviewers=st.integers(1, 99), roles=st.lists(_STEMS, min_size=1, max_size=4, unique=True))
def test_composition_should_read_back_any_composition_line_it_was_written_with(reviewers, roles):
    """Test a Composition line round-trips through composition.

    Given:
        Any reviewers-per-role count and any list of distinct role stems,
        written as a round document's Composition line.
    When:
        composition is called with the document's path.
    Then:
        It should return that count and those roles, in order.
    """
    # Arrange
    with tempfile.TemporaryDirectory() as root:
        path = _composition_file(root, reviewers, roles)

        # Act
        result = iterate.composition(path)

    # Assert
    assert result == (reviewers, roles)


def test_latent_release_round_should_keep_the_cap_when_the_control_raised_only_defects_and_criteria(tmp_path):
    """Test only measured noise of a releasable basis moves the release.

    Given:
        A control round after round 1 whose only new findings are a latent
        defect and a latent criterion finding.
    When:
        latent_release_round is called.
    Then:
        It should return the cap, 3.
    """
    # Arrange
    round_1 = _composed(tmp_path, _B1, round=1)
    state, _ = iterate.record_round(_state(), round_1, head=_HEAD, now=T0)
    control = _composed(
        tmp_path,
        _B1,
        _attributed("B8", "latent", basis="defect"),
        _attributed("A8", "latent", severity="advisory", basis="criterion"),
        round=2,
    )
    state, _ = iterate.record_round(state, control, head=_HEAD, control=True, now=T0)

    # Act & assert
    assert iterate.latent_release_round(state, _composed(tmp_path, round=3).path) == 3


def test_record_round_should_release_a_latent_judgement_finding_in_the_round_after_a_noisy_control(tmp_path):
    """Test the release applies from the loop round after a control that measured such noise.

    Given:
        A control round after round 1 that raised a new latent judgement
        finding.
    When:
        Round 2 raises a new latent rule finding.
    Then:
        Round 2 should release it — not gating, reported as debt — though
        the default cap is round 3.
    """
    # Arrange
    state, _ = _measured(tmp_path, **{"max-attempts-per-finding": 9})
    second = _composed(
        tmp_path,
        _finding("B3", "advisory", basis="rule"),
        _finding("B7", basis="criterion"),
        _attributed("A9", "latent", severity="advisory", basis="judgement"),
        _attributed("B6", "latent", basis="rule"),
        round=3,
    )

    # Act
    state, verdict = iterate.record_round(state, second, head="b" * 40, now=T0)

    # Assert
    assert "B6" in state["rounds"][-1]["released"]
    assert "B6" not in verdict.gating and "B6" in verdict.debt


def test_record_round_should_not_release_early_in_a_round_of_another_composition(tmp_path):
    """Test a noisy control does not bring the release forward for a round run another way.

    Given:
        A control round after round 1, at 2 reviewers per role, that raised
        a new latent judgement finding.
    When:
        Round 2, at 3 reviewers per role, raises a new latent rule finding.
    Then:
        Round 2 should not release it: it gates, since the default cap is
        round 3.
    """
    # Arrange
    state, _ = _measured(tmp_path, **{"max-attempts-per-finding": 9})
    second = _composed(
        tmp_path,
        _finding("B3", "advisory", basis="rule"),
        _finding("B7", basis="criterion"),
        _attributed("A9", "latent", severity="advisory", basis="judgement"),
        _attributed("B6", "latent", basis="rule"),
        round=3,
        reviewers=3,
    )

    # Act
    state, verdict = iterate.record_round(state, second, head="b" * 40, now=T0)

    # Assert
    assert "B6" not in state["rounds"][-1]["released"]
    assert "B6" in verdict.gating


def test_record_round_should_release_from_the_configured_round():
    """Test latent-release-from-round replaces the literal round 3.

    Given:
        latent-release-from-round 2 and round 1 with B1.
    When:
        Round 2 raises a new latent rule finding.
    Then:
        It should be released.
    """
    # Arrange
    state = _first(**{"latent-release-from-round": 2})

    # Act
    state, verdict = _round(state, _B1, _attributed("B5", "latent", basis="rule"))

    # Assert
    assert state["rounds"][-1]["released"] == ["B5"]
    assert "B5" not in verdict.gating


def _stalled(tmp_path, *, closed, roles=("general-purpose",)):
    """Record round 2 after a control round whose floor holds two close flips; return its verdict."""
    carried = [_finding("D1"), *(_finding(i, basis="criterion") for i in ("C1", "C2", "C3"))]
    state, _ = _measured(tmp_path, carried, **{"stall-rounds": 1, "max-attempts-per-finding": 9})
    second = _composed(
        tmp_path,
        _finding("B7", basis="criterion"),
        *[f for f in carried if f.id not in closed],
        round=3,
        roles=roles,
        closed=list(closed),
    )
    _, verdict = iterate.record_round(state, second, head="b" * 40, now=T0)
    return verdict


_STALL_DETAIL = "no closure above the noise floor in the last 1 round(s)"


@pytest.mark.parametrize(
    ("closed", "expected", "condition", "detail"),
    [
        (["C1"], "stop", "stall-rounds", _STALL_DETAIL),
        (["C1", "C2"], "stop", "stall-rounds", _STALL_DETAIL),
        (["C1", "C2", "C3"], "continue", None, ""),
        (["D1"], "continue", None, ""),
    ],
    ids=["one-close", "at-the-floor", "above-the-floor", "pin-close"],
)
def test_record_round_should_count_progress_above_the_noise_floor_only(tmp_path, closed, expected, condition, detail):
    """Test stall-rounds reads closures against the floor's close flips.

    Given:
        stall-rounds 1 and a control round whose floor holds two close flips,
        then round 2, of the same composition, closing one, two or three
        criterion findings, or a defect by its pin.
    When:
        Round 2 is recorded.
    Then:
        It should stop on stall-rounds while its closures do not exceed the
        floor's, and continue once they do or when it closed a defect by its
        pin.
    """
    # Act
    verdict = _stalled(tmp_path, closed=closed)

    # Assert
    assert (verdict.verdict, verdict.condition, verdict.detail) == (expected, condition, detail)


def test_record_round_should_count_any_closure_against_a_floor_of_another_composition(tmp_path):
    """Test a floor measured another way does not calibrate the stall rule.

    Given:
        stall-rounds 1, a control round whose floor holds two close flips,
        and round 2 run across another role closing one criterion finding.
    When:
        Round 2 is recorded.
    Then:
        It should continue: without a comparable floor any closure is
        progress.
    """
    # Act
    verdict = _stalled(tmp_path, closed=["C1"], roles=("python",))

    # Assert
    assert verdict.verdict == "continue"


@pytest.mark.parametrize(
    ("latents", "roles", "expected"),
    [
        (1, ("general-purpose",), iterate.WITHIN_NOISE),
        (2, ("general-purpose",), iterate.ABOVE_NOISE),
        (1, ("python",), None),
    ],
    ids=["within", "above", "other-composition"],
)
def test_record_round_should_mark_new_latents_against_the_noise_floor(tmp_path, latents, roles, expected):
    """Test a round's new latents carry a noise mark against a comparable floor.

    Given:
        A control round whose floor holds one new advisory judgement finding,
        then round 2 raising one or two new latent advisory judgement
        findings, under the same composition or across another role.
    When:
        Round 2 is recorded.
    Then:
        The verdict and the summary should mark them within noise, above
        noise, or nothing against another composition.
    """
    # Arrange
    state, _ = _measured(tmp_path, **{"max-attempts-per-finding": 9})
    new = [_attributed(f"A{20 + i}", "latent", severity="advisory", basis="judgement") for i in range(latents)]
    second = _composed(tmp_path, _finding("B7", basis="criterion"), *new, round=3, roles=roles)

    # Act
    state, verdict = iterate.record_round(state, second, head="b" * 40, now=T0)

    # Assert
    assert verdict.noise == expected
    assert state["rounds"][-1]["noise"] == expected


def test_record_round_should_say_nothing_about_noise_without_a_control_round():
    """Test a run with no floor marks no round.

    Given:
        Round 1, then round 2 raising a latent finding, and no control round.
    When:
        Round 2 is recorded.
    Then:
        Its verdict and summary should carry no noise mark.
    """
    # Arrange
    state = _first()

    # Act
    state, verdict = _round(state, _B1, _attributed("A2", "latent", severity="advisory", basis="judgement"))

    # Assert
    assert verdict.latent == ["A2"]
    assert verdict.noise is None
    assert state["rounds"][-1]["noise"] is None
