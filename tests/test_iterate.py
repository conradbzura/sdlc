"""Tests for sdlc.iterate — run state, stop conditions and the pure checks.

The checks that read a git repository (`freeze`, `check_remediation`,
`frozen_drift`) are exercised against real repositories in
`tests/integration/test_iterate.py`; everything here is pure.
"""

from __future__ import annotations

import dataclasses
import json
import os
import re
import tempfile
from datetime import UTC, datetime, timedelta, timezone
from fractions import Fraction
from pathlib import Path
from random import Random

import pytest
from hypothesis import assume, example, given, settings
from hypothesis import strategies as st

from sdlc import guides, iterate, ledger, pr_state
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
        An issue number and a state directory.
    When:
        state_path is called.
    Then:
        It should return <state directory>/issue-#<N>/state.json.
    """
    # Act
    path = iterate.state_path(40, Path("/repo/.sdlc/iterate"))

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
    path = iterate.state_path(40, tmp_path / iterate.STATE_ROOT)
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
        unreadable=draw(st.sampled_from([None, [], ["s0"]])),
        session=draw(st.none() | st.from_regex(r"[A-Za-z0-9-]{1,36}", fullmatch=True)),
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
        approved files (non-ASCII paths among them), budget and recorded
        session (possibly none), then up to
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
        path = iterate.state_path(40, Path(root) / iterate.STATE_ROOT)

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
    iterate.save(iterate.state_path(40, tmp_path / iterate.STATE_ROOT), _state())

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
        iterate.load(iterate.state_path(40, tmp_path / iterate.STATE_ROOT))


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
    path = iterate.state_path(40, tmp_path / iterate.STATE_ROOT)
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
        "transcripts": False,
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
        "transcripts": False,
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


# ---------------------------------------------------------------------------
# Per-run overrides
# ---------------------------------------------------------------------------


def _hands_off_state(*, caps=None, wall_clock=None, tokens=1_000_000, overrides=None, now=T0):
    return iterate.new_state(
        40,
        caps=caps or _caps(),
        approved_files=["src/**"],
        push="never",
        wall_clock=wall_clock,
        tokens=tokens,
        token_counts=True,
        auto_accept=True,
        overrides=overrides,
        now=now,
    )


def _decide(state, kind, id, decision="accepted", rationale="Needed for the finding."):
    return iterate.record_auto_accept(
        state, kind=kind, id=id, decision=decision, rationale=rationale, review=1, now=T0
    )


def _snapshot(value):
    return json.loads(json.dumps(value))


def test_apply_overrides_should_return_the_caps_with_each_override_winning():
    """Test an override replaces its cap in a copy, leaving both inputs alone.

    Given:
        The package-default caps and an override of max-remediation-lines.
    When:
        apply_overrides is called.
    Then:
        It should return the caps with 400 lines, leave both inputs unchanged,
        and share no nested object with the caps.
    """
    # Arrange
    caps = _caps()
    overrides = {"max-remediation-lines": 400}
    caps_before, overrides_before = _snapshot(caps), _snapshot(overrides)

    # Act
    result = iterate.apply_overrides(caps, overrides)

    # Assert
    assert result == {**_caps(), "max-remediation-lines": 400}
    assert (caps, overrides) == (caps_before, overrides_before)
    result["models"]["reviewer"] = "changed"
    assert caps["models"] == caps_before["models"]


@pytest.mark.parametrize("overrides", [None, {}], ids=["none", "empty"])
def test_apply_overrides_should_return_a_copy_of_the_caps_without_overrides(overrides):
    """Test no override returns the caps unchanged, as a new object.

    Given:
        The package-default caps and no overrides (None or empty).
    When:
        apply_overrides is called.
    Then:
        It should return an equal dict that is not the input.
    """
    # Arrange
    caps = _caps()

    # Act
    result = iterate.apply_overrides(caps, overrides)

    # Assert
    assert result == _caps()
    assert result is not caps


@settings(max_examples=100, deadline=None)
@given(
    overrides=st.fixed_dictionaries(
        {},
        optional={
            key: (
                st.floats(min_value=0, max_value=5, allow_nan=False)
                if key == "regression-budget"
                else st.floats(min_value=0.01, max_value=1, allow_nan=False)
                if key == "churn-share"
                else st.integers(min_value=1, max_value=500)
            )
            for key in guides.ITERATE_OVERRIDE_KEYS
        },
    )
)
def test_apply_overrides_should_let_each_override_win_and_keep_every_other_cap(overrides):
    """Test any valid set of overrides merges over the caps without touching either input.

    Given:
        The package-default caps and any subset of the override keys with
        valid values.
    When:
        apply_overrides is called.
    Then:
        Each overridden key should take its override and every other key
        keep its cap, neither input should change, and the result should
        share no nested object with the caps.
    """
    # Arrange
    caps = _caps()
    caps_before, overrides_before = _snapshot(caps), _snapshot(overrides)

    # Act
    result = iterate.apply_overrides(caps, overrides)

    # Assert
    assert set(result) == set(caps)
    assert all(result[key] == overrides[key] for key in overrides)
    assert all(result[key] == caps[key] for key in caps if key not in overrides)
    assert (_snapshot(caps), _snapshot(overrides)) == (caps_before, overrides_before)
    assert all(result[key] is not caps[key] for key in caps if isinstance(caps[key], (dict, list)))


def test_new_state_should_apply_and_record_the_overrides_and_hands_off_mode():
    """Test the gate records hands-off mode and the overrides, and applies them.

    Given:
        The package-default caps, hands-off mode and an override of
        max-remediation-lines.
    When:
        new_state is called.
    Then:
        The caps should carry the override, the state should record both
        answers and an empty decision list, and the gate entry should name them.
    """
    # Act
    state = iterate.new_state(
        40,
        caps=_caps(),
        approved_files=["src/**"],
        push="never",
        wall_clock=None,
        tokens=1_000_000,
        token_counts=True,
        auto_accept=True,
        overrides={"max-remediation-lines": 400},
        now=T0,
    )

    # Assert
    assert state["caps"]["max-remediation-lines"] == 400
    assert state["overrides"] == {"max-remediation-lines": 400}
    assert state["auto_accept"] is True
    assert state["auto_accepted"] == []
    assert state["history"] == [
        {
            "at": "2026-01-01T12:00:00Z",
            "event": "gate",
            "auto_accept": True,
            "overrides": {"max-remediation-lines": 400},
        }
    ]


def test_new_state_should_record_a_plain_gate_without_overrides_or_hands_off_mode():
    """Test an ordinary gate records neither answer.

    Given:
        A run gated without hands-off mode or overrides.
    When:
        Its state is read.
    Then:
        It should have no overrides, hands-off mode off, no decisions, the
        config's caps, and a gate entry with only its time and event.
    """
    # Act
    state = _state()

    # Assert
    assert state["overrides"] == {}
    assert state["auto_accept"] is False
    assert state["auto_accepted"] == []
    assert state["caps"] == _caps()
    assert set(state["history"][0]) == {"at", "event"}


@pytest.mark.parametrize(
    ("overrides", "match"),
    [
        ({"max-rounds": 0}, "positive integer"),
        ({"push": "never"}, "gate answer"),
        ({"max-round": 3}, "unknown keys"),
    ],
    ids=["invalid-value", "gate-answer", "unknown-key"],
)
def test_new_state_should_raise_on_an_invalid_override(overrides, match):
    """Test an override is validated as the config is.

    Given:
        An override with an invalid value, a gate answer's key, or an unknown key.
    When:
        new_state is called with it.
    Then:
        It should raise ValueError naming the problem.
    """
    # Act & assert
    with pytest.raises(ValueError, match=match):
        iterate.new_state(
            40,
            caps=_caps(),
            approved_files=["src/**"],
            push="never",
            wall_clock=None,
            tokens=1_000_000,
            token_counts=True,
            overrides=overrides,
            now=T0,
        )


def test_amend_gate_should_turn_hands_off_mode_on_and_record_the_change():
    """Test hands-off mode can be turned on at a resume.

    Given:
        An ordinary run.
    When:
        amend_gate is called with auto_accept=True.
    Then:
        The new state should be hands-off with no decisions, the amend entry
        should record the change, and the input should be unchanged.
    """
    # Arrange
    state = _state()
    before = _snapshot(state)

    # Act
    amended = iterate.amend_gate(state, auto_accept=True, now=T0)

    # Assert
    assert amended["auto_accept"] is True
    assert amended["auto_accepted"] == []
    assert amended["history"][-1]["changed"] == {"auto_accept": True}
    assert state == before


def test_amend_gate_should_add_the_decision_list_to_a_state_written_before_hands_off_mode():
    """Test a state with no hands-off keys gains the decision list when turned on.

    Given:
        A run state written before hands-off mode existed.
    When:
        amend_gate turns hands-off mode on.
    Then:
        The state should be hands-off with an empty decision list.
    """
    # Arrange
    state = _state()
    for key in ("auto_accept", "auto_accepted", "overrides"):
        del state[key]

    # Act
    amended = iterate.amend_gate(state, auto_accept=True, now=T0)

    # Assert
    assert amended["auto_accepted"] == []
    assert amended["auto_accept"] is True


def test_amend_gate_should_record_no_change_for_the_same_hands_off_answer_or_overrides():
    """Test repeating the recorded answers changes nothing.

    Given:
        A hands-off run overriding max-rounds to 9.
    When:
        amend_gate is called with the same hands-off answer and overrides.
    Then:
        The amend entry should record no change.
    """
    # Arrange
    state = _hands_off_state(overrides={"max-rounds": 9})

    # Act
    amended = iterate.amend_gate(state, auto_accept=True, overrides={"max-rounds": 9}, now=T0)

    # Assert
    assert amended["history"][-1]["changed"] == {}


def test_amend_gate_should_write_new_overrides_into_the_caps():
    """Test overrides given at a resume are written into the run's caps.

    Given:
        An ordinary run.
    When:
        amend_gate is called with two overrides.
    Then:
        The caps should carry both, the state should record them, and the
        amend entry should name them.
    """
    # Arrange
    overrides = {"max-remediation-lines": 400, "stall-rounds": 4}

    # Act
    amended = iterate.amend_gate(_state(), overrides=overrides, now=T0)

    # Assert
    assert amended["caps"]["max-remediation-lines"] == 400
    assert amended["caps"]["stall-rounds"] == 4
    assert amended["overrides"] == overrides
    assert amended["history"][-1]["changed"] == {"overrides": overrides}


def test_amend_gate_should_raise_on_an_invalid_override_and_leave_the_state():
    """Test an invalid override at a resume is refused before anything changes.

    Given:
        An ordinary run.
    When:
        amend_gate is called with an override of the budget, a gate answer.
    Then:
        It should raise naming the gate answer and leave the state unchanged.
    """
    # Arrange
    state = _state()
    before = _snapshot(state)

    # Act & assert
    with pytest.raises(ValueError, match="gate answer"):
        iterate.amend_gate(state, overrides={"budget": {"tokens": 1}})
    assert state == before


def test_refresh_caps_should_keep_an_override_whatever_the_config_now_says():
    """Test a resume's config refresh keeps an overridden cap and reports only the others.

    Given:
        A hands-off run overriding max-rounds to 9, and a config now setting
        max-rounds 7 and stall-rounds 4.
    When:
        refresh_caps is called.
    Then:
        max-rounds should stay 9, stall-rounds become 4, and only stall-rounds
        be reported as changed.
    """
    # Arrange
    state = _hands_off_state(overrides={"max-rounds": 9})

    # Act
    refreshed, changed = iterate.refresh_caps(state, _caps(**{"max-rounds": 7, "stall-rounds": 4}))

    # Assert
    assert refreshed["caps"]["max-rounds"] == 9
    assert refreshed["caps"]["stall-rounds"] == 4
    assert changed == {"stall-rounds": {"from": _caps()["stall-rounds"], "to": 4}}


def test_refresh_caps_should_refresh_a_state_written_before_overrides_existed():
    """Test a state with no overrides key refreshes as before.

    Given:
        A run state written before overrides existed, and a config raising max-rounds to 7.
    When:
        refresh_caps is called.
    Then:
        It should report max-rounds as changed.
    """
    # Arrange
    state = _state()
    del state["overrides"]

    # Act
    _, changed = iterate.refresh_caps(state, _caps(**{"max-rounds": 7}))

    # Assert
    assert changed == {"max-rounds": {"from": _caps()["max-rounds"], "to": 7}}


def test_resume_should_keep_hands_off_mode_and_the_overrides():
    """Test a resume keeps both gate answers and reports only the config's change.

    Given:
        A hands-off run overriding max-remediation-lines to 400, escalated on
        max-rounds, and a config now raising max-rounds to 7.
    When:
        It is resumed with that config.
    Then:
        It should stay hands-off with its override, and the resume entry
        should record only max-rounds as changed.
    """
    # Arrange
    escalated = iterate.escalate(
        _hands_off_state(overrides={"max-remediation-lines": 400}),
        reason="max-rounds",
        resume_step="remediate",
    )

    # Act
    state = iterate.resume(escalated, caps=_caps(**{"max-rounds": 7}), now=T0)

    # Assert
    assert state["auto_accept"] is True
    assert state["overrides"] == {"max-remediation-lines": 400}
    assert state["caps"]["max-remediation-lines"] == 400
    assert state["history"][-1]["caps"] == {"max-rounds": {"from": _caps()["max-rounds"], "to": 7}}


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


@pytest.mark.parametrize(
    ("kinds", "expected"),
    [
        ([], False),
        ([iterate.DIFF_LIMIT], True),
        ([iterate.OUTSIDE_APPROVED_SET, iterate.PUBLIC_CONTRACT], True),
        ([iterate.DIFF_LIMIT, iterate.SUPPRESSION_ADDED], False),
        ([iterate.FROZEN_INPUT], False),
    ],
    ids=["none", "diff-limit", "scope-pair", "scope-and-judge", "judge"],
)
def test_scope_only_should_hold_only_for_scope_violations(kinds, expected):
    """Test a commit is held for a hands-off decision only when the scope check alone tripped.

    Given:
        No violations, scope violations, frozen-judge violations, or a mix.
    When:
        scope_only is called.
    Then:
        It should hold only for a non-empty list of scope violations.
    """
    # Arrange
    violations = [iterate.Violation(kind, "", "") for kind in kinds]

    # Act & assert
    assert iterate.scope_only(violations) is expected


@settings(deadline=None)
@given(st.lists(st.sampled_from(iterate.SCOPE_KINDS + iterate.FROZEN_JUDGE_KINDS), max_size=6))
def test_scope_only_should_hold_exactly_when_no_frozen_judge_kind_is_present(kinds):
    """Test scope_only never lets a frozen-judge violation through.

    Given:
        Any list of violation kinds from both checks.
    When:
        scope_only is called.
    Then:
        It should hold exactly when the list is non-empty and holds no frozen-judge kind.
    """
    # Act
    held = iterate.scope_only([iterate.Violation(kind, "", "") for kind in kinds])

    # Assert
    assert held == (bool(kinds) and not set(kinds) & set(iterate.FROZEN_JUDGE_KINDS))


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
    path = tmp_path / "review-1/round-2.md"
    path.parent.mkdir()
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
    path = iterate.state_path(40, tmp_path / iterate.STATE_ROOT)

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
        "document": ".sdlc/reviews/issue-#40/review-1/round-1.md",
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
# Hands-off mode (auto-accept): decisions, confirmation, finish, and the stops it keeps
# ---------------------------------------------------------------------------


def _confirm_round():
    state, verdict = _round(_hands_off_state(), pending=[("B3", "close")])
    assert verdict.verdict == "confirm"
    return state


def test_record_auto_accept_should_record_the_decision_with_its_round_and_review():
    """Test a decision is recorded with its normalised rationale, round and review.

    Given:
        A hands-off run after round 1.
    When:
        A scope decision is recorded with a rationale carrying extra whitespace.
    Then:
        The new state should hold one entry with the normalised rationale,
        round 1 and review 1, the history should name it, and the input
        should be unchanged.
    """
    # Arrange
    state, _ = _round(_hands_off_state(), _finding("B1"))

    # Act
    decided = iterate.record_auto_accept(
        state,
        kind="scope",
        id="abc1234",
        decision="accepted",
        rationale="  needed\n for  B1 ",
        review=1,
        now=T0,
    )

    # Assert
    assert decided["auto_accepted"] == [
        {
            "kind": "scope",
            "id": "abc1234",
            "decision": "accepted",
            "rationale": "needed for B1",
            "round": 1,
            "review": 1,
            "at": "2026-01-01T12:00:00Z",
        }
    ]
    assert decided["history"][-1] == {
        "at": "2026-01-01T12:00:00Z",
        "event": "auto-accept",
        "kind": "scope",
        "id": "abc1234",
        "decision": "accepted",
    }
    assert state["auto_accepted"] == []


def test_record_auto_accept_should_record_a_decision_made_before_round_1_at_round_0():
    """Test a decision made before any review round is recorded at round 0.

    Given:
        A hands-off run with no round recorded.
    When:
        An unexpected-skill decision is recorded.
    Then:
        Its entry should carry round 0.
    """
    # Act
    state = _decide(_hands_off_state(), "unexpected-skill", "implement", "resolved")

    # Assert
    assert state["auto_accepted"][0]["round"] == 0


def test_record_auto_accept_should_refuse_a_run_that_is_not_hands_off():
    """Test a decision needs the user's hands-off yes.

    Given:
        An ordinary run.
    When:
        A scope decision is recorded.
    Then:
        It should raise saying the run is not hands-off.
    """
    # Act & assert
    with pytest.raises(ValueError, match="not hands-off"):
        _decide(_state(), "scope", "abc1234")


@pytest.mark.parametrize(
    ("build", "match"),
    [
        (
            lambda: iterate.escalate(_hands_off_state(), reason="scope", resume_step="remediate"),
            "The run is escalated; resume it first",
        ),
        (lambda: iterate.finish(_hands_off_state(), condition="clean"), "The run is finished"),
    ],
    ids=["escalated", "finished"],
)
def test_record_auto_accept_should_refuse_a_run_that_is_not_running(build, match):
    """Test a decision is refused on an escalated or finished run.

    Given:
        A hands-off run that escalated or finished.
    When:
        A scope decision is recorded.
    Then:
        It should raise naming the run's status.
    """
    # Act & assert
    with pytest.raises(ValueError, match=match):
        _decide(build(), "scope", "abc1234")


@pytest.mark.parametrize(
    ("kind", "decision"),
    [
        ("scope", "resolved"),
        ("churn", "applied"),
        ("confirm", "accepted"),
        ("residue", "declined"),
        ("revert-conflict", "accepted"),
    ],
)
def test_record_auto_accept_should_refuse_a_decision_its_kind_does_not_take(kind, decision):
    """Test each kind takes only its own decisions.

    Given:
        A hands-off run after round 1 and a kind with a decision it does not take.
    When:
        The decision is recorded.
    Then:
        It should raise naming the pair.
    """
    # Arrange
    state, _ = _round(_hands_off_state(), _finding("B1"))

    # Act & assert
    with pytest.raises(ValueError, match=re.escape(f"`{kind}` cannot be recorded as `{decision}`")):
        _decide(state, kind, "B1", decision)


@pytest.mark.parametrize(
    "kind",
    [
        "budget",
        "max-rounds",
        "stall-rounds",
        "max-attempts-per-finding",
        "max-stage-attempts",
        "stage-attempts",
        "regression-trip",
        "displaced-problem",
        "frozen-judge",
        *iterate.FROZEN_JUDGE_KINDS,
    ],
)
def test_record_auto_accept_should_refuse_a_cap_or_frozen_judge_kind(kind):
    """Test no cap and no frozen-judge trip can be recorded as an auto-accepted decision.

    Given:
        A hands-off run and a cap, stop condition or frozen-judge kind.
    When:
        It is recorded as accepted.
    Then:
        It should raise and leave the state unchanged.
    """
    # Arrange
    state = _hands_off_state()
    before = _snapshot(state)

    # Act & assert
    with pytest.raises(ValueError, match="cannot be recorded"):
        _decide(state, kind, "x", "accepted")
    assert state == before


@pytest.mark.parametrize(("id", "rationale"), [("", "ok"), ("x", ""), ("x", "  \n ")])
def test_record_auto_accept_should_refuse_a_missing_id_or_rationale(id, rationale):
    """Test a decision needs both an id and a rationale.

    Given:
        A hands-off run and an empty id, an empty rationale, or a blank one.
    When:
        A scope decision is recorded.
    Then:
        It should raise saying both are needed.
    """
    # Act & assert
    with pytest.raises(ValueError, match="needs an id and a rationale"):
        _decide(_hands_off_state(), "scope", id, "accepted", rationale)


def test_record_auto_accept_should_accept_a_confirm_for_an_id_awaiting_the_confirmation():
    """Test the agent may answer a removal awaiting the batched confirmation.

    Given:
        A hands-off run whose last round returned confirm with B3 pending.
    When:
        A confirm decision declining B3 is recorded.
    Then:
        One entry should be recorded with decision declined.
    """
    # Act
    state = _decide(_confirm_round(), "confirm", "B3", "declined")

    # Assert
    assert [e["decision"] for e in state["auto_accepted"]] == ["declined"]


def _no_round():
    return _hands_off_state()


def _continue_round():
    state, _ = _round(_hands_off_state(), _finding("B1"))
    return state


def _answered_confirm_round():
    state = _decide(_confirm_round(), "confirm", "B3", "confirmed")
    state, _ = iterate.record_confirmation(state, confirmed=["B3"], declined=[])
    return state


@pytest.mark.parametrize(
    "build", [_no_round, _continue_round, _answered_confirm_round], ids=["no-round", "continue", "answered"]
)
def test_record_auto_accept_should_refuse_a_confirm_when_no_confirmation_awaits(build):
    """Test a confirm decision needs an unanswered confirmation.

    Given:
        A hands-off run with no round, a last round that returned continue,
        or a confirmation already answered.
    When:
        A confirm decision is recorded.
    Then:
        It should raise saying there is no confirmation to answer.
    """
    # Act & assert
    with pytest.raises(ValueError, match="There is no confirmation to answer"):
        _decide(build(), "confirm", "B3", "confirmed")


def test_record_auto_accept_should_refuse_a_confirm_for_an_id_not_awaiting_it():
    """Test a confirm decision must name an id the confirmation asks about.

    Given:
        A hands-off run whose confirmation asks about B3.
    When:
        A confirm decision for B9 is recorded.
    Then:
        It should raise naming B9.
    """
    # Act & assert
    with pytest.raises(ValueError, match=re.escape("`B9` does not await")):
        _decide(_confirm_round(), "confirm", "B9", "confirmed")


@pytest.mark.parametrize("kind", ["no-remediation", "no-alternative"])
def test_record_auto_accept_should_accept_a_missing_remediation_only_for_a_gating_id(kind):
    """Test a written remediation is recorded only for a finding that gates.

    Given:
        A hands-off run whose last round gates on B1.
    When:
        The decision is recorded for B1, then for B9.
    Then:
        The first should be recorded and the second refused naming B9.
    """
    # Arrange
    state, _ = _round(_hands_off_state(), _finding("B1"))

    # Act
    decided = _decide(state, kind, "B1", "applied")

    # Assert
    assert [e["id"] for e in decided["auto_accepted"]] == ["B1"]
    with pytest.raises(ValueError, match=re.escape("`B9` does not gate in the last round")):
        _decide(decided, kind, "B9", "applied")


def test_record_auto_accept_should_refuse_a_missing_remediation_before_any_round():
    """Test a written remediation needs a round that gates on the finding.

    Given:
        A hands-off run with no round recorded.
    When:
        A no-remediation decision for B1 is recorded.
    Then:
        It should raise saying B1 does not gate.
    """
    # Act & assert
    with pytest.raises(ValueError, match="does not gate"):
        _decide(_hands_off_state(), "no-remediation", "B1", "applied")


def _churned(state, finding="B1", admitted=False):
    return iterate.record_churn(
        state, finding, [{"commit": "1" * 40, "share": 0.75}], admitted=admitted, now=T0
    )


def test_record_auto_accept_should_accept_churn_only_for_an_unadmitted_flag_this_round():
    """Test a churn decision is recorded for a flag this round left unadmitted.

    Given:
        A hands-off run after round 1 with an unadmitted churn flag on B1.
    When:
        A churn decision dropping B1's patch is recorded.
    Then:
        It should be recorded.
    """
    # Arrange
    state, _ = _round(_hands_off_state(), _B1)
    state = _churned(state)

    # Act
    decided = _decide(state, "churn", "B1", "dropped")

    # Assert
    assert [(e["kind"], e["id"], e["decision"]) for e in decided["auto_accepted"]] == [
        ("churn", "B1", "dropped")
    ]


def _without_churn():
    state, _ = _round(_hands_off_state(), _B1)
    return state


def _admitted_churn():
    return _churned(_without_churn(), admitted=True)


def _earlier_rounds_churn():
    state, _ = _round(_churned(_without_churn()), _B1)
    return state


@pytest.mark.parametrize(
    "build", [_without_churn, _admitted_churn, _earlier_rounds_churn], ids=["none", "admitted", "earlier-round"]
)
def test_record_auto_accept_should_refuse_churn_with_no_open_flag(build):
    """Test a churn decision needs an unadmitted flag from this round.

    Given:
        A hands-off run with no churn flag, an admitted one, or one from an
        earlier round.
    When:
        A churn decision for B1 is recorded.
    Then:
        It should raise saying B1 carries no churn flag this round.
    """
    # Act & assert
    with pytest.raises(ValueError, match=re.escape("`B1` carries no churn flag this round")):
        _decide(build(), "churn", "B1", "accepted")


def test_auto_accepted_since_last_round_should_return_only_this_rounds_decisions():
    """Test a decision belongs to the loop round it was made in.

    Given:
        A scope decision after round 1, then round 2 and another scope decision.
    When:
        auto_accepted_since_last_round is called.
    Then:
        It should return only the second decision.
    """
    # Arrange
    state, _ = _round(_hands_off_state(), _finding("B1"))
    state = _decide(state, "scope", "aaa")
    state, _ = _round(state, _finding("B1"))
    state = _decide(state, "scope", "bbb")

    # Act
    decisions = iterate.auto_accepted_since_last_round(state)

    # Assert
    assert [e["id"] for e in decisions] == ["bbb"]


def test_auto_accepted_since_last_round_should_leave_out_the_finalize_kinds_unless_asked():
    """Test the finalize pass's decisions are not seeded into a round.

    Given:
        After round 1, a residue, an autosquash-conflict and a scope decision.
    When:
        auto_accepted_since_last_round is called without and with finalize.
    Then:
        Without, only the scope decision; with, all three in order.
    """
    # Arrange
    state, _ = _round(_hands_off_state())
    state = _decide(state, "residue", "src/a.py:3", "accepted")
    state = _decide(state, "autosquash-conflict", "abc", "resolved")
    state = _decide(state, "scope", "def", "accepted")

    # Act
    seeded = iterate.auto_accepted_since_last_round(state)
    everything = iterate.auto_accepted_since_last_round(state, finalize=True)

    # Assert
    assert [e["kind"] for e in seeded] == ["scope"]
    assert [e["kind"] for e in everything] == ["residue", "autosquash-conflict", "scope"]


@pytest.mark.parametrize(
    ("kind", "decision", "waited"),
    [
        ("scope", "accepted", True),
        ("scope", "reverted", False),
        ("churn", "accepted", True),
        ("churn", "dropped", False),
        ("revert-conflict", "resolved", True),
        ("unexpected-skill", "resolved", True),
        ("autosquash-conflict", "resolved", False),
        ("residue", "accepted", False),
    ],
)
def test_unreviewed_auto_accepts_should_wait_only_on_code_changing_decisions(kind, decision, waited):
    """Test only a decision that changed code waits on a review round.

    Given:
        A hands-off run after round 1 and one decision of each kind and outcome.
    When:
        unreviewed_auto_accepts is called.
    Then:
        It should hold the decision exactly when it changed code and a round can review it.
    """
    # Arrange
    state, _ = _round(_hands_off_state(), _B1)
    if kind == "churn":
        state = _churned(state)
    state = _decide(state, kind, "B1" if kind == "churn" else "abc1234", decision)

    # Act
    unreviewed = iterate.unreviewed_auto_accepts(state)

    # Assert
    assert (state["auto_accepted"][-1] in unreviewed) is waited


def test_unreviewed_auto_accepts_should_clear_once_a_later_round_is_recorded():
    """Test a round recorded after a decision reviews it.

    Given:
        A scope decision after round 1.
    When:
        Round 2 is recorded.
    Then:
        No decision should await review.
    """
    # Arrange
    state, _ = _round(_hands_off_state(), _finding("B1"))
    state = _decide(state, "scope", "abc1234")

    # Act
    state, _ = _round(state)

    # Assert
    assert iterate.unreviewed_auto_accepts(state) == []


def test_unresolved_churn_should_return_this_rounds_unadmitted_flags_without_a_decision():
    """Test a decided churn flag stops being unresolved, and an admitted one never is.

    Given:
        Round 1 with unadmitted flags on B1 and B2, an admitted flag on B4,
        and a churn decision for B2.
    When:
        unresolved_churn is called by default and with recorded=False.
    Then:
        By default only B1's flag; with recorded=False B1's and B2's; never B4's.
    """
    # Arrange
    state, _ = _round(_hands_off_state(), _B1, _finding("B2"), _finding("B4"))
    state = _churned(state, "B1")
    state = _churned(state, "B2")
    state = _churned(state, "B4", admitted=True)
    state = _decide(state, "churn", "B2", "accepted")

    # Act
    default = iterate.unresolved_churn(state)
    unrecorded = iterate.unresolved_churn(state, recorded=False)

    # Assert
    assert [c["finding"] for c in default] == ["B1"]
    assert [c["finding"] for c in unrecorded] == ["B1", "B2"]


def test_unresolved_churn_should_ignore_an_earlier_rounds_flag():
    """Test a churn flag belongs to the loop round it was raised in.

    Given:
        An unadmitted flag in round 1, then round 2.
    When:
        unresolved_churn is called.
    Then:
        It should return nothing.
    """
    # Act & assert
    assert iterate.unresolved_churn(_earlier_rounds_churn()) == []


def test_unresolved_churn_should_read_a_run_that_is_not_hands_off():
    """Test unresolved_churn reads any run's flags.

    Given:
        An ordinary run after round 1 with an unadmitted flag on B1.
    When:
        unresolved_churn is called.
    Then:
        It should return the flag.
    """
    # Arrange
    state, _ = _round(_state(), _B1)
    state = _churned(state)

    # Act & assert
    assert [c["finding"] for c in iterate.unresolved_churn(state)] == ["B1"]


def test_record_confirmation_should_refuse_a_hands_off_answer_with_no_recorded_decision():
    """Test a hands-off answer must be recorded as a decision first.

    Given:
        A hands-off run whose confirmation asks about B3, with no decision recorded.
    When:
        record_confirmation confirms B3.
    Then:
        It should raise naming B3 and leave the state unchanged.
    """
    # Arrange
    state = _confirm_round()
    before = _snapshot(state)

    # Act & assert
    with pytest.raises(ValueError, match=re.escape("no matching decision for `B3`")):
        iterate.record_confirmation(state, confirmed=["B3"], declined=[])
    assert state == before


def test_record_confirmation_should_refuse_a_hands_off_answer_that_contradicts_its_decision():
    """Test a hands-off answer must match the decision recorded for it.

    Given:
        A hands-off run whose B3 was decided declined.
    When:
        record_confirmation confirms B3.
    Then:
        It should raise naming B3.
    """
    # Arrange
    state = _decide(_confirm_round(), "confirm", "B3", "declined")

    # Act & assert
    with pytest.raises(ValueError, match="answer as recorded") as raised:
        iterate.record_confirmation(state, confirmed=["B3"], declined=[])
    assert "`B3`" in str(raised.value)


def test_record_confirmation_should_continue_a_hands_off_run_even_when_nothing_is_declined():
    """Test a hands-off confirmation always needs one more round.

    Given:
        A hands-off run whose B3 was decided confirmed.
    When:
        record_confirmation confirms B3.
    Then:
        It should return continue, leave nothing outstanding, and keep the run running.
    """
    # Arrange
    state = _decide(_confirm_round(), "confirm", "B3", "confirmed")

    # Act
    state, outcome = iterate.record_confirmation(state, confirmed=["B3"], declined=[])

    # Assert
    assert outcome == "continue"
    assert iterate.outstanding(state) == []
    assert state["status"] == "running"


def test_check_clean_finish_should_refuse_while_a_hands_off_decision_awaits_a_round():
    """Test a decision that changed code holds the clean finish.

    Given:
        A clean round 1 on a hands-off run, then an accepted scope decision.
    When:
        check_clean_finish is called.
    Then:
        It should raise naming the decision.
    """
    # Arrange
    state, _ = _round(_hands_off_state())
    state = _decide(state, "scope", "abc1234")

    # Act & assert
    with pytest.raises(ValueError, match=re.escape("awaits a review round: scope `abc1234` (accepted)")):
        iterate.check_clean_finish(state)


def test_check_clean_finish_should_accept_once_a_later_round_reviewed_the_decision():
    """Test a round recorded after the decision releases the clean finish.

    Given:
        An accepted scope decision after a clean round 1, then a clean round 2.
    When:
        check_clean_finish is called.
    Then:
        It should not raise.
    """
    # Arrange
    state, _ = _round(_hands_off_state())
    state = _decide(state, "scope", "abc1234")
    state, _ = _round(state)

    # Act & assert
    iterate.check_clean_finish(state)


@pytest.mark.parametrize(
    ("kind", "decision"),
    [("scope", "reverted"), ("residue", "accepted"), ("autosquash-conflict", "resolved")],
)
def test_check_clean_finish_should_accept_an_undoing_or_finalize_decision_after_a_clean_round(kind, decision):
    """Test an undoing or finalize-pass decision does not wait on a round.

    Given:
        A clean round 1 on a hands-off run and an undoing or finalize-pass decision.
    When:
        check_clean_finish is called.
    Then:
        It should not raise.
    """
    # Arrange
    state, _ = _round(_hands_off_state())
    state = _decide(state, kind, "abc1234", decision)

    # Act & assert
    iterate.check_clean_finish(state)


def test_check_clean_finish_should_accept_an_unexpected_skill_decided_in_the_finalize_pass():
    """Test an unexpected skill resolved after the last clean round does not wait on a round.

    Given:
        A clean round 1 on a hands-off run, then an unexpected-skill decision
        for the finalize pass's PR update.
    When:
        check_clean_finish is called.
    Then:
        It should not raise, and the decision should be listed but not seeded.
    """
    # Arrange
    state, _ = _round(_hands_off_state())
    state = _decide(state, "unexpected-skill", "pr", "resolved")

    # Act
    iterate.check_clean_finish(state)

    # Assert
    assert iterate.auto_accepted_since_last_round(state) == []
    assert iterate.auto_accepted_since_last_round(state, finalize=True) == state["auto_accepted"]


def test_unreviewed_auto_accepts_should_wait_on_an_unexpected_skill_decided_mid_loop():
    """Test an unexpected skill resolved after a continue verdict waits on the next round.

    Given:
        A round 1 that returned continue on a hands-off run, then an
        unexpected-skill decision.
    When:
        unreviewed_auto_accepts is called.
    Then:
        It should hold the decision.
    """
    # Arrange
    state, _ = _round(_hands_off_state(), _B1)
    state = _decide(state, "unexpected-skill", "implement", "resolved")

    # Act
    unreviewed = iterate.unreviewed_auto_accepts(state)

    # Assert
    assert unreviewed == state["auto_accepted"]


def test_check_clean_finish_should_need_a_round_after_a_hands_off_confirmation():
    """Test the agent's confirmation answers are reviewed by one more round before finishing.

    Given:
        A hands-off run that answered its confirmation of B3 itself.
    When:
        check_clean_finish is called before and after a clean round 2.
    Then:
        Before, it should raise naming the confirm decision; after, it should pass.
    """
    # Arrange
    state = _answered_confirm_round()

    # Act & assert
    with pytest.raises(ValueError, match=re.escape("confirm `B3` (confirmed)")):
        iterate.check_clean_finish(state)
    state, _ = _round(state)
    iterate.check_clean_finish(state)


def _play_max_rounds(state):
    state, _ = _round(state, _finding("B1"), _finding("B2"))
    state = _decide(state, "scope", "abc1234")
    return _round(state, _finding("B1"), closed=["B2"])[1]


def _play_budget_wall_clock(state):
    state = _decide(state, "scope", "abc1234")
    return _round(state, _finding("B1"), now=T0 + timedelta(hours=1))[1]


def _play_budget_tokens(state):
    state = _decide(state, "scope", "abc1234")
    return _round(state, _finding("B1"), tokens_used=1_000)[1]


def _play_stall_rounds(state):
    state, _ = _round(state, _finding("B1"))
    state, _ = _round(state, _finding("B2"), rejected=["B1"])
    state = _decide(state, "scope", "abc1234")
    return _round(state, _finding("B3"), rejected=["B1", "B2"])[1]


def _play_max_attempts(state):
    state, _ = _round(state, _finding("B1"), _finding("B2"), _finding("B3"))
    state, _ = _round(state, _finding("B1"), _finding("B3"), closed=["B2"])
    state = _decide(state, "scope", "abc1234")
    return _round(state, _finding("B1"), closed=["B3"])[1]


def _play_regression_trip(state):
    state, _ = _round(state, _B1)
    regression_2 = _attributed("B2", "regression of B1@1 (abc1234)", reference="`src/mod.py:9`")
    state, _ = _round(state, _B1, regression_2)
    state = _decide(state, "scope", "abc1234")
    return _round(state, _B1, regression_2, _attributed("B3", "regression of B1@2 (def5678)"))[1]


def _play_displaced_problem(state):
    state, _ = _round(state, _faceted("B1", "`src/a.py:1`", "correctness", "src", origin="baseline"))
    state = _decide(state, "scope", "abc1234")
    return _round(
        state,
        _faceted("B1", "`src/a.py:1`", "correctness", "src", origin="baseline"),
        _faceted("B2", "`src/b.py:3`", "correctness", "src", origin="regression of B1@1 (abc1234)"),
    )[1]


@pytest.mark.parametrize(
    ("condition", "state_kwargs", "play"),
    [
        ("max-rounds", {"caps": _caps(**{"max-rounds": 2, "max-attempts-per-finding": 9})}, _play_max_rounds),
        ("budget", {"wall_clock": "1h", "tokens": None}, _play_budget_wall_clock),
        ("budget", {"wall_clock": None, "tokens": 1_000}, _play_budget_tokens),
        ("stall-rounds", {"caps": _caps(**{"stall-rounds": 2})}, _play_stall_rounds),
        ("max-attempts-per-finding", {"caps": _caps(**{"max-attempts-per-finding": 2})}, _play_max_attempts),
        ("regression-trip", {"caps": _caps(**{"regression-floor": 1, "regression-budget": 1.0})}, _play_regression_trip),
        ("displaced-problem", {}, _play_displaced_problem),
    ],
    ids=[
        "max-rounds",
        "budget-wall-clock",
        "budget-tokens",
        "stall-rounds",
        "max-attempts-per-finding",
        "regression-trip",
        "displaced-problem",
    ],
)
def test_record_round_should_still_stop_a_hands_off_run_on_each_cap(condition, state_kwargs, play):
    """Test hands-off mode resolves no cap: each still stops the run.

    Given:
        A hands-off run set up to trip one cap, with an auto-accepted decision
        recorded before its final round.
    When:
        The final round is recorded.
    Then:
        It should stop on that cap, and the run should still be hands-off.
    """
    # Arrange
    state = _hands_off_state(**state_kwargs)

    # Act
    verdict = play(state)

    # Assert
    assert (verdict.verdict, verdict.condition) == ("stop", condition)
    assert state["auto_accept"] is True


def test_record_round_should_stop_a_hands_off_run_at_the_overridden_max_rounds():
    """Test an override of max-rounds replaces the config's cap for the run.

    Given:
        A hands-off run whose config sets max-rounds 2, overridden to 3.
    When:
        Three rounds are recorded, each closing the previous round's finding.
    Then:
        Round 2 should continue and round 3 stop on max-rounds.
    """
    # Arrange
    state = _hands_off_state(
        caps=_caps(**{"max-rounds": 2, "max-attempts-per-finding": 9}), overrides={"max-rounds": 3}
    )
    state, _ = _round(state, _finding("B1"))

    # Act
    state, second = _round(state, _finding("B2"), closed=["B1"])
    state, third = _round(state, _finding("B3"), closed=["B2"])

    # Assert
    assert second.verdict == "continue"
    assert (third.verdict, third.condition) == ("stop", "max-rounds")


@pytest.mark.parametrize("stage", iterate.RETRIED_STAGES)
def test_record_stage_should_still_escalate_a_hands_off_run_at_max_stage_attempts(stage):
    """Test hands-off mode does not lift the stage-attempts cap.

    Given:
        A hands-off run with max-stage-attempts 3.
    When:
        The stage fails three times in a row.
    Then:
        It should retry twice and then escalate with reason stage-attempts at that stage.
    """
    # Arrange
    state = _hands_off_state(caps=_caps(**{"max-stage-attempts": 3}))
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


_ROUND_2 = ".sdlc/reviews/issue-#40/review-1/round-2.md"


def _approved(state):
    state["budget"]["control-round"] = True
    return state


def _round_file(tmp_path, *, head=_HEAD, dirty=False):
    """Return the path of a round document whose metadata records ``head`` and ``dirty`` (omitted when None)."""
    path = tmp_path / "review-1/round-2.md"
    path.parent.mkdir(exist_ok=True)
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
    path = Path(root) / "review-1/round-3.md"
    path.parent.mkdir(exist_ok=True)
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


# ---------------------------------------------------------------------------
# Token spend from the Claude Code transcripts
# ---------------------------------------------------------------------------


_SESSION = "11111111-2222-3333-4444-555555555555"


def _at(seconds):
    """Return a transcript timestamp ``seconds`` after T0, as Claude Code writes it."""
    return (T0 + timedelta(seconds=seconds)).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _usage(seconds, request, *, input=0, write=0, read=0, output=0):
    """Return an assistant record carrying one request's usage."""
    return {
        "type": "assistant",
        "timestamp": _at(seconds),
        "requestId": request,
        "message": {
            "role": "assistant",
            "usage": {
                "input_tokens": input,
                "cache_creation_input_tokens": write,
                "cache_read_input_tokens": read,
                "output_tokens": output,
            },
        },
    }


def _call(seconds, name="mcp__sdlc__sdlc_iterate_gate", issue=40):
    """Return an assistant record calling ``name`` for ``issue``."""
    return {
        "type": "assistant",
        "timestamp": _at(seconds),
        "message": {
            "role": "assistant",
            "content": [{"type": "tool_use", "id": "t1", "name": name, "input": {"issue_number": issue}}],
        },
    }


def _write_jsonl(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(record) + "\n" for record in records))
    return path


def _main_transcript(projects, cwd, records, session=_SESSION):
    """Write ``session``'s main transcript in the folder Claude Code keeps ``cwd`` under."""
    return _write_jsonl(projects / iterate.project_folder(cwd.resolve()) / f"{session}.jsonl", records)


def _subagent(main, name, records, *, meta=None, under=""):
    """Write a subagent transcript under ``main``'s session, with its ``.meta.json``."""
    folder = main.with_suffix("") / "subagents"
    path = _write_jsonl((folder / under if under else folder) / f"{name}.jsonl", records)
    if meta is not None:
        path.with_suffix(".meta.json").write_text(json.dumps(meta))
    return path


def _session_state(*sessions, tokens=1_000_000):
    state = iterate.new_state(
        40,
        caps=_caps(),
        approved_files=["src/**"],
        push="never",
        wall_clock="2h",
        tokens=tokens,
        session=sessions[0] if sessions else None,
        now=T0,
    )
    for session in sessions[1:]:
        iterate.add_session(state, session)
    return state


def _spend(state, projects, cwd, **kwargs):
    return iterate.token_spend(state, projects, cwd=cwd, now=T0 + timedelta(hours=1), **kwargs)


def _unreadable(path):
    """Make ``path`` unreadable to its owner; skip when the suite runs as root."""
    if os.geteuid() == 0:
        pytest.skip("root reads any file")
    path.chmod(0)


def test_TOKEN_WEIGHTS_should_weight_each_usage_field_as_the_issue_states():
    """Test the weights the run's token spend is counted with.

    Given:
        The module's TOKEN_WEIGHTS.
    When:
        It is read.
    Then:
        It should weight input 1, cache write 1.25, cache read 0.05 and
        output 5.
    """
    # Act & assert
    assert iterate.TOKEN_WEIGHTS == {
        "input_tokens": 1.0,
        "cache_creation_input_tokens": 1.25,
        "cache_read_input_tokens": 0.05,
        "output_tokens": 5.0,
    }


def test_projects_dir_should_read_the_config_directory_from_the_environment(tmp_path):
    """Test the transcripts are looked for under CLAUDE_CONFIG_DIR when it is set.

    Given:
        An environment naming a CLAUDE_CONFIG_DIR.
    When:
        projects_dir is called with it.
    Then:
        It should return that directory's projects folder.
    """
    # Act
    projects = iterate.projects_dir({"CLAUDE_CONFIG_DIR": str(tmp_path)})

    # Assert
    assert projects == tmp_path / "projects"


def test_projects_dir_should_default_to_the_home_claude_directory():
    """Test the transcripts default to ~/.claude/projects.

    Given:
        An environment without CLAUDE_CONFIG_DIR.
    When:
        projects_dir is called with it.
    Then:
        It should return ~/.claude/projects.
    """
    # Act
    projects = iterate.projects_dir({})

    # Assert
    assert projects == Path.home() / ".claude" / "projects"


def test_project_folder_should_write_every_other_character_as_a_hyphen():
    """Test the folder Claude Code keeps a directory's sessions under.

    Given:
        A directory path with slashes, dots, underscores and a space.
    When:
        project_folder is called with it.
    Then:
        It should keep letters, digits and hyphens and write the rest `-`.
    """
    # Act
    folder = iterate.project_folder("/Users/a.b/my_repo x-1")

    # Assert
    assert folder == "-Users-a-b-my-repo-x-1"


@settings(max_examples=100, deadline=None)
@given(path=st.text(max_size=40))
def test_project_folder_should_keep_the_length_and_only_the_safe_alphabet(path):
    """Test the folder name is a character-for-character rewrite.

    Given:
        Any string, non-ASCII included.
    When:
        project_folder is called with it.
    Then:
        It should have the same length, hold only ASCII letters, digits and
        `-`, and leave every safe character where it was.
    """
    # Act
    folder = iterate.project_folder(path)

    # Assert
    assert len(folder) == len(path)
    assert all(c.isascii() and (c.isalnum() or c == "-") for c in folder)
    assert all(f == p for f, p in zip(folder, path) if p.isascii() and (p.isalnum() or p == "-"))


def test_find_transcript_should_return_the_session_in_the_working_directorys_folder(tmp_path):
    """Test a session started in the working directory is found in its folder.

    Given:
        A transcript of the session in the folder of the working directory,
        and another of the same id in a different folder.
    When:
        find_transcript is called with that working directory.
    Then:
        It should return the one in the working directory's folder.
    """
    # Arrange
    projects = tmp_path / "projects"
    cwd = tmp_path / "repo"
    cwd.mkdir()
    own = _main_transcript(projects, cwd, [])
    _write_jsonl(projects / "-aaa-elsewhere" / f"{_SESSION}.jsonl", [])

    # Act
    found = iterate.find_transcript(projects, _SESSION, cwd)

    # Assert
    assert found == own


def test_find_transcript_should_find_a_session_started_in_another_directory(tmp_path):
    """Test a session whose starting directory is not the server's is found by its id.

    Given:
        A transcript of the session only in another directory's folder.
    When:
        find_transcript is called with a working directory it was not started in.
    Then:
        It should return that transcript.
    """
    # Arrange
    projects = tmp_path / "projects"
    other = _write_jsonl(projects / "-Users-me-main-checkout" / f"{_SESSION}.jsonl", [])

    # Act
    found = iterate.find_transcript(projects, _SESSION, tmp_path / "worktree")

    # Assert
    assert found == other


@pytest.mark.parametrize("session", [_SESSION, "../escape", "", "."])
def test_find_transcript_should_return_none_without_a_transcript_of_that_id(tmp_path, session):
    """Test a session with no transcript, or an id that is a path, finds nothing.

    Given:
        A projects directory holding one transcript, `escape.jsonl`, one
        level above a folder, and no transcript of the session.
    When:
        find_transcript is called with the session id, a path, an empty id
        or `.`.
    Then:
        It should return None.
    """
    # Arrange
    projects = tmp_path / "projects"
    _write_jsonl(projects / "escape.jsonl", [])
    _write_jsonl(projects / "-folder" / "other.jsonl", [])

    # Act
    found = iterate.find_transcript(projects, session, tmp_path)

    # Assert
    assert found is None


def test_find_transcript_should_not_match_a_glob(tmp_path):
    """Test a glob id finds no other session's transcript.

    Given:
        A transcript of another session in another project folder.
    When:
        find_transcript is called with "*".
    Then:
        It should return None.
    """
    # Arrange
    projects = tmp_path / "projects"
    _write_jsonl(projects / "-elsewhere" / f"{_SESSION}.jsonl", [])

    # Act & assert
    assert iterate.find_transcript(projects, "*", tmp_path) is None


@pytest.mark.parametrize(
    "environ, expected",
    [({"CLAUDE_CODE_SESSION_ID": _SESSION}, _SESSION), ({"CLAUDE_CODE_SESSION_ID": "*"}, None), ({}, None)],
)
def test_current_session_should_read_only_a_session_id_from_the_environment(environ, expected):
    """Test the server's own session is read and validated in one place.

    Given:
        An environment naming a session id, a glob, or nothing.
    When:
        current_session is called with it.
    Then:
        It should return the session id, and None otherwise.
    """
    # Act & assert
    assert iterate.current_session(environ) == expected


@pytest.mark.parametrize(
    ("session", "expected"), [(None, ["s1"]), ("", ["s1"]), ("s1", ["s1"]), ("s2", ["s1", "s2"])]
)
def test_sessions_with_should_append_a_new_session_once(session, expected):
    """Test the sessions a run would record after a call from ``session``.

    Given:
        The session list [s1].
    When:
        sessions_with is called with None, an empty id, s1 again or s2.
    Then:
        It should append only s2, and leave its input unchanged.
    """
    # Arrange
    sessions = ["s1"]

    # Act
    result = iterate.sessions_with(sessions, session)

    # Assert
    assert result == expected
    assert sessions == ["s1"]


@pytest.mark.parametrize("session", ["*", "../x"])
def test_sessions_with_should_refuse_an_id_that_is_not_a_session_id(session):
    """Test a non-id is refused before it can enter a run's sessions.

    Given:
        An id holding a glob metacharacter or a path.
    When:
        sessions_with is called with it.
    Then:
        It should raise ValueError.
    """
    # Act & assert
    with pytest.raises(ValueError, match="not a Claude Code session id"):
        iterate.sessions_with([], session)


_SESSION_IDS = st.from_regex(r"[A-Za-z0-9-]{1,12}", fullmatch=True)


@settings(max_examples=200, deadline=None)
@given(session=st.one_of(st.text(max_size=20), _SESSION_IDS))
def test_sessions_with_should_refuse_exactly_the_ids_that_are_not_session_ids(session):
    """Test the session-id rule over any string.

    Given:
        Any string, valid session ids included, and the session list [s1].
    When:
        sessions_with is called with it.
    Then:
        It should raise ValueError exactly when the string is non-empty and
        not letters, digits and hyphens, and leave its input unchanged.
    """
    # Arrange
    sessions = ["s1"]
    invalid = bool(session) and re.fullmatch(r"[A-Za-z0-9-]+", session) is None

    # Act
    try:
        iterate.sessions_with(sessions, session)
        refused = False
    except ValueError:
        refused = True

    # Assert
    assert refused is invalid
    assert sessions == ["s1"]


@settings(max_examples=200, deadline=None)
@given(
    sessions=st.lists(_SESSION_IDS, unique=True, max_size=6),
    session=st.one_of(st.none(), st.just(""), _SESSION_IDS),
)
def test_sessions_with_should_append_an_accepted_id_at_most_once(sessions, session):
    """Test the list rules sessions_with keeps for any accepted id.

    Given:
        Any duplicate-free list of session ids, and None, an empty id or a
        session id that may already be in the list.
    When:
        sessions_with is called, then called again on its result.
    Then:
        The result should keep the input as a prefix, add at most the id,
        hold no duplicates, contain the id when one was given, leave the
        input unchanged, and be returned unchanged by the second call.
    """
    # Arrange
    before = list(sessions)

    # Act
    result = iterate.sessions_with(sessions, session)
    again = iterate.sessions_with(result, session)

    # Assert
    assert result[: len(before)] == before
    assert len(result) - len(before) in (0, 1)
    assert len(set(result)) == len(result)
    assert (session in result) is bool(session)
    assert sessions == before
    assert again == result


@pytest.mark.parametrize("session", ["*", "s?", "[0-9]*", "../s1", "a b"])
def test_add_session_should_refuse_an_id_that_is_not_a_session_id(session):
    """Test an id that could name another session's transcript never enters the state.

    Given:
        A run gated in session s1.
    When:
        add_session is called with an id holding a glob metacharacter, a
        path or a space.
    Then:
        It should raise ValueError and record nothing.
    """
    # Arrange
    state = _session_state("s1")

    # Act & assert
    with pytest.raises(ValueError, match="is not a Claude Code session id"):
        iterate.add_session(state, session)
    assert state["sessions"] == ["s1"]


def test_add_session_should_record_each_session_once():
    """Test the run's sessions are a list with no repeats.

    Given:
        A run gated in session s1.
    When:
        add_session is called with s2, s1 again, None and an empty id.
    Then:
        It should add s2 only, returning True for it and False otherwise.
    """
    # Arrange
    state = _session_state("s1")

    # Act
    added = [iterate.add_session(state, s) for s in ("s2", "s1", None, "")]

    # Assert
    assert added == [True, False, False, False]
    assert state["sessions"] == ["s1", "s2"]


def test_TokenSpend_should_be_immutable():
    """Test a counted spend cannot be changed after the count.

    Given:
        A TokenSpend.
    When:
        Its weighted total is assigned.
    Then:
        It should raise FrozenInstanceError.
    """
    # Arrange
    spend = iterate.TokenSpend(weighted=1, raw={}, turns=1, rebuilds=0, by_role={})

    # Act & assert
    with pytest.raises(dataclasses.FrozenInstanceError):
        spend.weighted = 2


def test_unreadable_transcripts_should_be_empty_without_a_session(tmp_path):
    """Test no recorded session leaves nothing to name as unreadable.

    Given:
        No session.
    When:
        unreadable_transcripts is called.
    Then:
        It should return an empty list.
    """
    # Act & assert
    assert iterate.unreadable_transcripts([], tmp_path / "projects", tmp_path) == []


def test_unreadable_transcripts_should_be_empty_when_every_session_has_a_transcript(tmp_path):
    """Test every recorded session's transcript readable names none.

    Given:
        Two sessions, each with a main transcript.
    When:
        unreadable_transcripts is called with both.
    Then:
        It should return an empty list.
    """
    # Arrange
    projects = tmp_path / "projects"
    _main_transcript(projects, tmp_path, [], session="s1")
    _main_transcript(projects, tmp_path, [], session="s2")

    # Act & assert
    assert iterate.unreadable_transcripts(["s1", "s2"], projects, tmp_path) == []


def test_unreadable_transcripts_should_name_a_session_with_no_transcript(tmp_path):
    """Test a session without a transcript is named.

    Given:
        Two sessions, only the first with a transcript.
    When:
        unreadable_transcripts is called with both.
    Then:
        It should return the second.
    """
    # Arrange
    projects = tmp_path / "projects"
    _main_transcript(projects, tmp_path, [], session="s1")

    # Act & assert
    assert iterate.unreadable_transcripts(["s1", "s2"], projects, tmp_path) == ["s2"]


def test_unreadable_transcripts_should_name_a_transcript_that_cannot_be_read(tmp_path):
    """Test a transcript that exists but cannot be read is named.

    Given:
        A session whose transcript has no read permission.
    When:
        unreadable_transcripts is called.
    Then:
        It should return that session.
    """
    # Arrange
    projects = tmp_path / "projects"
    _unreadable(_main_transcript(projects, tmp_path, []))

    # Act & assert
    assert iterate.unreadable_transcripts([_SESSION], projects, tmp_path) == [_SESSION]


def test_active_intervals_should_skip_the_time_the_run_was_escalated():
    """Test the run's windows are its running spans.

    Given:
        A run gated at T0, escalated at 60s, resumed at 1h and finished
        30s later.
    When:
        active_intervals is read a day later.
    Then:
        It should return the two running spans and nothing after the finish.
    """
    # Arrange
    state = iterate.escalate(_state(), reason="x", resume_step="y", now=T0 + timedelta(seconds=60))
    state = iterate.resume(state, now=T0 + timedelta(hours=1))
    state = iterate.finish(state, condition="clean", now=T0 + timedelta(hours=1, seconds=30))

    # Act
    windows = iterate.active_intervals(state, T0 + timedelta(days=1))

    # Assert
    assert windows == [
        (T0, T0 + timedelta(seconds=60)),
        (T0 + timedelta(hours=1), T0 + timedelta(hours=1, seconds=30)),
    ]


def test_active_intervals_should_close_an_interrupted_window_at_its_last_entry():
    """Test a session that ended without an escalation is charged up to its last entry.

    Given:
        A run gated at T0 whose last entry is an amendment at 60s, resumed
        five hours later.
    When:
        active_intervals is read 30s after the resume.
    Then:
        It should return [T0, 60s] and [resume, resume + 30s].
    """
    # Arrange
    state = iterate.amend_gate(_state(), push="each-round", now=T0 + timedelta(seconds=60))
    resumed = T0 + timedelta(hours=5)
    state = iterate.resume(state, now=resumed)

    # Act
    windows = iterate.active_intervals(state, resumed + timedelta(seconds=30))

    # Assert
    assert windows == [(T0, T0 + timedelta(seconds=60)), (resumed, resumed + timedelta(seconds=30))]


_WINDOW_EVENTS = st.lists(
    st.tuples(st.sampled_from(["escalate", "resume", "amend", "finish"]), st.integers(1, 10_000)),
    max_size=10,
)


@settings(max_examples=100, deadline=None)
@given(events=_WINDOW_EVENTS)
def test_active_intervals_should_total_what_elapsed_seconds_charges(events):
    """Test the token count's windows are the wall clock's running time.

    Given:
        Any sequence of escalations, resumes (of an escalated or an
        interrupted run) and gate amendments, each after some delay, ended
        by a finish or not.
    When:
        They are applied in order and both clocks are read after a final delay.
    Then:
        The windows should be ordered, disjoint, and their total should
        equal elapsed_seconds.
    """
    # Arrange
    state, moment = _state(), T0
    for event, delay in events:
        moment += timedelta(seconds=delay)
        if event == "escalate" and state["status"] == "running":
            state = iterate.escalate(state, reason="x", resume_step="y", now=moment)
        elif event == "resume":
            state = iterate.resume(state, now=moment)
        elif event == "amend":
            state = iterate.amend_gate(state, push="never", now=moment)
        elif event == "finish":
            state = iterate.finish(state, condition="clean", now=moment)
            break
    final = moment + timedelta(seconds=7)

    # Act
    windows = iterate.active_intervals(state, final)

    # Assert
    assert all(start <= end for start, end in windows)
    assert all(a[1] <= b[0] for a, b in zip(windows, windows[1:]))
    total = sum((end - start).total_seconds() for start, end in windows)
    assert total == iterate.elapsed_seconds(state, final)


@pytest.mark.parametrize("name", ["sdlc_iterate", "mcp__sdlc__sdlc_iterate_gate", "sdlc_iterate_round"])
def test_token_spend_should_count_from_the_first_call_to_one_of_the_runs_tools(tmp_path, name):
    """Test a session's count starts at its first call to the run's tools.

    Given:
        A transcript that calls another tool, spends, calls a run tool for
        another issue and spends, then calls `name` for issue 40 at 30s
        and spends, and calls it again at 50s and spends.
    When:
        token_spend is called for the issue 40 run.
    Then:
        It should count only the usage after the 30s call, the bare or
        MCP-prefixed name alike.
    """
    # Arrange
    projects = tmp_path / "projects"
    _main_transcript(
        projects,
        tmp_path,
        [
            _call(5, name="Bash"),
            _usage(7, "before", input=1_000),
            _call(10, name=name, issue=41),
            _usage(20, "other-run", input=100),
            _call(30, name=name),
            _usage(40, "r1", input=7),
            _call(50, name=name),
            _usage(60, "r2", input=3),
        ],
    )

    # Act
    spend = _spend(_session_state(_SESSION), projects, tmp_path)

    # Assert
    assert (spend.turns, spend.weighted) == (2, 10)


def test_token_spend_should_not_start_the_count_at_a_tool_result_or_user_record_naming_the_run(tmp_path):
    """Test only an assistant's tool call starts a session's count.

    Given:
        A transcript that spends at 2s, then holds a user record and a tool
        result that both carry an sdlc_iterate call for issue 40, spends at
        10s, makes no assistant call to the run's tools, and ends with an
        unparseable line.
    When:
        token_spend is called.
    Then:
        It should count both usages over the windows alone.
    """
    # Arrange
    projects = tmp_path / "projects"
    user = dict(_call(5), type="user")
    result = {
        "type": "user",
        "timestamp": _at(6),
        "message": {"content": [{"type": "tool_result", "content": "sdlc_iterate_gate issue_number 40"}]},
    }
    path = _main_transcript(
        projects, tmp_path, [_usage(2, "r1", input=1_000), user, result, _usage(10, "r2", input=7)]
    )
    with path.open("a") as handle:
        handle.write("{not json\n")

    # Act
    spend = _spend(_session_state(_SESSION), projects, tmp_path)

    # Assert
    assert (spend.turns, spend.weighted) == (2, 1_007)


def test_token_spend_should_raise_when_the_main_transcript_is_not_utf8(tmp_path):
    """Test a transcript that cannot be decoded is unavailable, not a transcript with no mention.

    Given:
        A recorded session whose main transcript is not valid UTF-8.
    When:
        token_spend is called.
    Then:
        It should raise TranscriptsUnavailable.
    """
    # Arrange
    projects = tmp_path / "projects"
    _main_transcript(projects, tmp_path, []).write_bytes(b"\xff\xfe\x00")

    # Act & assert
    with pytest.raises(iterate.TranscriptsUnavailable, match="cannot be read"):
        _spend(_session_state(_SESSION), projects, tmp_path)


def test_token_spend_should_count_only_the_last_usage_record_of_each_request(tmp_path):
    """Test a streamed request's several usage records are counted once.

    Given:
        A session whose transcript writes request r1 three times with
        growing output, then request r2.
    When:
        token_spend is called over a window covering them.
    Then:
        It should count two turns, r1 by its last record only.
    """
    # Arrange
    projects = tmp_path / "projects"
    _main_transcript(
        projects,
        tmp_path,
        [
            _call(0),
            _usage(1, "r1", input=10, output=1),
            _usage(2, "r1", input=10, output=5),
            _usage(3, "r1", input=10, output=20),
            _usage(4, "r2", input=4, read=200),
        ],
    )

    # Act
    spend = _spend(_session_state(_SESSION), projects, tmp_path)

    # Assert
    assert spend.turns == 2
    assert spend.raw == {
        "input_tokens": 14,
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": 200,
        "output_tokens": 20,
    }
    assert spend.weighted == round(14 + 200 * 0.05 + 20 * 5)


def test_token_spend_should_count_a_rebuild_only_after_the_first_turn(tmp_path):
    """Test a rebuild is a later turn whose cache write is over half its context.

    Given:
        A session whose first turn writes its whole context, a turn reading
        the cache, a turn writing exactly half its context, and one writing
        more than half.
    When:
        token_spend is called.
    Then:
        It should count one rebuild: the first turn and the half are not.
    """
    # Arrange
    projects = tmp_path / "projects"
    _main_transcript(
        projects,
        tmp_path,
        [
            _call(0),
            _usage(1, "r1", write=1_000),
            _usage(2, "r2", read=1_000, input=10),
            _usage(3, "r3", read=500, write=500),
            _usage(4, "r4", read=100, write=900),
        ],
    )

    # Act
    spend = _spend(_session_state(_SESSION), projects, tmp_path)

    # Assert
    assert (spend.turns, spend.rebuilds) == (4, 1)


def test_token_spend_should_exclude_usage_outside_the_windows_or_before_the_mention(tmp_path):
    """Test only usage inside the run's windows and from the mention on counts.

    Given:
        A run escalated at 60s and resumed at 120s, whose session calls the
        run's gate at 10s and spends at 5s, 20s, 70s and 130s.
    When:
        token_spend is called at 180s.
    Then:
        It should count the 20s and 130s requests only.
    """
    # Arrange
    projects = tmp_path / "projects"
    _main_transcript(
        projects,
        tmp_path,
        [
            _usage(5, "a", input=1),
            _call(10),
            _usage(20, "b", input=10),
            _usage(70, "c", input=100),
            _usage(130, "d", input=1_000),
        ],
    )
    state = iterate.escalate(_session_state(_SESSION), reason="x", resume_step="y", now=T0 + timedelta(seconds=60))
    state = iterate.resume(state, now=T0 + timedelta(seconds=120))

    # Act
    spend = iterate.token_spend(state, projects, cwd=tmp_path, now=T0 + timedelta(seconds=180))

    # Assert
    assert (spend.turns, spend.raw["input_tokens"]) == (2, 1_010)



@settings(max_examples=60, deadline=None)
@given(
    events=st.lists(st.integers(1, 3_500), unique=True, max_size=6).map(sorted),
    finished=st.booleans(),
    mention=st.integers(0, 4_000),
    records=st.lists(st.tuples(st.integers(0, 4_000), st.integers(0, 5_000)), max_size=12),
)
def test_token_spend_should_count_exactly_the_usage_inside_the_windows_from_the_mention(
    events, finished, mention, records
):
    """Test the window and first-mention filter over any run history.

    Given:
        A run gated at 0s whose history alternates escalations and resumes
        at any increasing times, possibly finished while running, a first
        call to the run's tools at any time, and usage records of any
        input count at any times, before, inside, between or after the
        windows, the last open window ending at the one-hour count.
    When:
        token_spend is called.
    Then:
        turns and raw should total exactly the records at or after the
        mention that fall inside a window, boundaries included.
    """
    # Arrange
    state = _session_state(_SESSION)
    starts, ends = [0], []
    for index, second in enumerate(events):
        at = T0 + timedelta(seconds=second)
        if index % 2 == 0:
            state = iterate.escalate(state, reason="x", resume_step="y", now=at)
            ends.append(second)
        else:
            state = iterate.resume(state, now=at)
            starts.append(second)
    if len(starts) > len(ends) and finished:
        end = (events[-1] if events else 0) + 1
        state = iterate.finish(state, condition="clean", now=T0 + timedelta(seconds=end))
        ends.append(end)
    if len(starts) > len(ends):
        ends.append(3_600)
    windows = list(zip(starts, ends, strict=True))
    kept = [n for t, n in records if t >= mention and any(start <= t <= end for start, end in windows)]
    usage = [_usage(t, f"r{index}", input=n) for index, (t, n) in enumerate(records)]
    with tempfile.TemporaryDirectory() as tmp:
        cwd = Path(tmp)
        projects = cwd / "projects"
        _main_transcript(projects, cwd, [_call(mention), *usage])

        # Act
        spend = _spend(state, projects, cwd)

    # Assert
    assert spend.turns == len(kept)
    assert spend.raw == {**dict.fromkeys(iterate.TOKEN_WEIGHTS, 0), "input_tokens": sum(kept)}

def _role_transcripts(projects, cwd):
    """Write a session with two main turns, two reviewers, a workflow subagent and an implementer."""
    main = _main_transcript(
        projects, cwd, [_call(1), _usage(2, "m1", input=100, output=10), _usage(3, "m2", write=1_000, read=100)]
    )
    _subagent(main, "agent-a", [_usage(4, "a1", input=200)], meta={"description": "Review round 2, phase 1"})
    _subagent(main, "agent-b", [_usage(5, "b1", read=2_000)], meta={"name": "python-2", "description": "phase 1"})
    _subagent(main, "agent-c", [_usage(6, "c1", output=3)], under="workflows/run-1")
    _subagent(main, "agent-d", [_usage(7, "d1", input=40)], meta={"description": "Implement the fix"})


def test_token_spend_should_split_the_session_and_its_subagents_by_role(tmp_path):
    """Test each transcript's weighted spend is charged to its role.

    Given:
        A recorded session whose main transcript has two turns, a reviewer
        subagent named by its description, one named `python-2` for a known
        role, a workflow subagent one level deeper with no metadata, and an
        implementer subagent.
    When:
        token_spend is called with the role `python`.
    Then:
        It should split the weighted usage into main, reviewers and other,
        and total them.
    """
    # Arrange
    projects = tmp_path / "projects"
    _role_transcripts(projects, tmp_path)

    # Act
    spend = _spend(_session_state(_SESSION), projects, tmp_path, roles=["python", "general-purpose"])

    # Assert
    assert spend.by_role == {"main": 100 + 50 + 1_250 + 5, "reviewers": 200 + 100, "other": 15 + 40}
    assert spend.weighted == 1_760


def test_token_spend_should_total_the_session_and_its_subagents_raw_turns_and_rebuilds(tmp_path):
    """Test the run's unweighted totals span every transcript.

    Given:
        A recorded session whose main transcript has two turns (the second
        a rebuild) and four subagents, one a level deeper.
    When:
        token_spend is called.
    Then:
        It should sum the raw fields and the turns, and count the rebuild.
    """
    # Arrange
    projects = tmp_path / "projects"
    _role_transcripts(projects, tmp_path)

    # Act
    spend = _spend(_session_state(_SESSION), projects, tmp_path, roles=["python", "general-purpose"])

    # Assert
    assert spend.raw == {
        "input_tokens": 340,
        "cache_creation_input_tokens": 1_000,
        "cache_read_input_tokens": 2_100,
        "output_tokens": 13,
    }
    assert (spend.turns, spend.rebuilds) == (6, 1)


def test_token_spend_should_count_a_subagent_that_only_mentions_review_as_other(tmp_path):
    """Test a remediation subagent is not counted as a reviewer.

    Given:
        A session with a subagent described "Address review findings" and
        one described "Review round 2".
    When:
        token_spend is called.
    Then:
        It should count the first as other and the second as a reviewer.
    """
    # Arrange
    projects = tmp_path / "projects"
    main = _main_transcript(projects, tmp_path, [_call(1)])
    _subagent(main, "agent-a", [_usage(2, "a1", input=100)], meta={"description": "Address review findings"})
    _subagent(main, "agent-b", [_usage(3, "b1", input=10)], meta={"description": "Review round 2"})

    # Act
    spend = _spend(_session_state(_SESSION), projects, tmp_path)

    # Assert
    assert spend.by_role == {"main": 0, "reviewers": 10, "other": 100}


def test_token_spend_should_make_the_roles_add_up_to_the_weighted_total(tmp_path):
    """Test each role is rounded once and the total is their sum.

    Given:
        A main transcript, a reviewer and another subagent, each spending
        12 cache-read tokens (0.6 weighted), which round up per role but
        to 2 over their exact sum of 1.8.
    When:
        token_spend is called.
    Then:
        Each role should be 1 and the weighted total their sum, 3.
    """
    # Arrange
    projects = tmp_path / "projects"
    main = _main_transcript(projects, tmp_path, [_call(1), _usage(2, "m1", read=12)])
    _subagent(main, "agent-a", [_usage(3, "a1", read=12)], meta={"name": "python-1"})
    _subagent(main, "agent-b", [_usage(4, "b1", read=12)], meta={"description": "Implement"})

    # Act
    spend = _spend(_session_state(_SESSION), projects, tmp_path, roles=["python"])

    # Assert
    assert spend.by_role == {"main": 1, "reviewers": 1, "other": 1}
    assert spend.weighted == sum(spend.by_role.values()) == 3


def test_token_spend_should_count_duplicate_usage_records_of_a_request_once(tmp_path):
    """Test a request streamed in several records costs its last record.

    Given:
        A session whose transcript writes request r1 twice, with 10 then
        30 output tokens.
    When:
        token_spend is called.
    Then:
        It should count one turn of 30 output tokens.
    """
    # Arrange
    projects = tmp_path / "projects"
    _main_transcript(projects, tmp_path, [_call(1), _usage(2, "r1", output=10), _usage(3, "r1", output=30)])

    # Act
    spend = _spend(_session_state(_SESSION), projects, tmp_path)

    # Assert
    assert (spend.turns, spend.raw["output_tokens"], spend.weighted) == (1, 30, 150)


def test_token_spend_should_count_only_from_a_late_sessions_first_mention_of_the_run(tmp_path):
    """Test a session that started on other work is not charged for it.

    Given:
        A session that spends at 10s on other work, then calls the run's
        gate at 100s and spends at 110s, and a subagent that spent at 50s
        and at 120s.
    When:
        token_spend is called.
    Then:
        It should count only the 110s and 120s usage.
    """
    # Arrange
    projects = tmp_path / "projects"
    main = _main_transcript(
        projects, tmp_path, [_usage(10, "early", input=1_000), _call(100), _usage(110, "late", input=7)]
    )
    _subagent(main, "agent-a", [_usage(50, "a1", input=500), _usage(120, "a2", input=3)], meta={})

    # Act
    spend = _spend(_session_state(_SESSION), projects, tmp_path)

    # Assert
    assert spend.raw["input_tokens"] == 10
    assert spend.by_role == {"main": 7, "reviewers": 0, "other": 3}


def test_token_spend_should_count_a_session_that_never_names_the_run_over_the_windows(tmp_path):
    """Test a recorded session with no call to the run's tools is not counted as zero.

    Given:
        A recorded session whose transcript spends but never calls one of
        the run's tools.
    When:
        token_spend is called.
    Then:
        It should count its usage inside the run's windows.
    """
    # Arrange
    projects = tmp_path / "projects"
    _main_transcript(projects, tmp_path, [_usage(10, "r1", input=25)])

    # Act
    spend = _spend(_session_state(_SESSION), projects, tmp_path)

    # Assert
    assert spend.weighted == 25


def test_token_spend_should_exclude_the_time_the_run_was_stopped(tmp_path):
    """Test a paused interval is not charged.

    Given:
        A run escalated at 60s and resumed at 1h, whose session spends at
        30s, at 30 minutes (while stopped) and at 1h + 10s.
    When:
        token_spend is called after the resume.
    Then:
        It should count the 30s and 1h + 10s usage only.
    """
    # Arrange
    projects = tmp_path / "projects"
    _main_transcript(
        projects,
        tmp_path,
        [_call(1), _usage(30, "a", input=1), _usage(1_800, "b", input=100), _usage(3_610, "c", input=10)],
    )
    state = iterate.escalate(_session_state(_SESSION), reason="x", resume_step="y", now=T0 + timedelta(seconds=60))
    state = iterate.resume(state, now=T0 + timedelta(hours=1))

    # Act
    spend = iterate.token_spend(state, projects, cwd=tmp_path, now=T0 + timedelta(hours=2))

    # Assert
    assert (spend.turns, spend.weighted) == (2, 11)


def test_token_spend_should_sum_every_session_that_drove_the_run(tmp_path):
    """Test a resumed run spanning two sessions counts both.

    Given:
        Two recorded sessions, the second started in another directory.
    When:
        token_spend is called.
    Then:
        It should total both sessions' main transcripts.
    """
    # Arrange
    projects = tmp_path / "projects"
    _main_transcript(projects, tmp_path, [_call(1), _usage(2, "a", input=5)], session="s1")
    _write_jsonl(projects / "-elsewhere" / "s2.jsonl", [_call(3), _usage(4, "b", input=7)])

    # Act
    spend = _spend(_session_state("s1", "s2"), projects, tmp_path)

    # Assert
    assert (spend.weighted, spend.by_role["main"], spend.turns) == (12, 12, 2)


def test_token_spend_should_count_a_request_two_transcripts_hold_once(tmp_path):
    """Test a request replayed in another session's transcript is not charged twice.

    Given:
        Two recorded sessions whose main transcripts both hold request a at
        the same time, the second also holding b and holding c, which the
        first session's subagent holds too.
    When:
        token_spend is called.
    Then:
        It should count a, b and c once each, c as the main thread's.
    """
    # Arrange
    projects = tmp_path / "projects"
    main = _main_transcript(projects, tmp_path, [_call(1), _usage(2, "a", input=5)], session="s1")
    _subagent(main, "agent-a", [_usage(3, "c", input=11)], meta={})
    _main_transcript(
        projects,
        tmp_path,
        [_call(1), _usage(2, "a", input=5), _usage(3, "c", input=11), _usage(4, "b", input=7)],
        session="s2",
    )

    # Act
    spend = _spend(_session_state("s1", "s2"), projects, tmp_path)

    # Assert
    assert (spend.turns, spend.weighted) == (3, 23)
    assert spend.by_role == {"main": 23, "reviewers": 0, "other": 0}


def test_token_spend_should_count_a_record_with_no_request_id_as_its_own_turn(tmp_path):
    """Test usage records without a request id are not collapsed together.

    Given:
        A session whose transcript holds two usage records with no
        requestId and no uuid, and one record of request r1.
    When:
        token_spend is called.
    Then:
        It should count three turns and every record's usage.
    """
    # Arrange
    projects = tmp_path / "projects"
    bare = [_usage(2, None, input=10), _usage(3, None, input=20)]
    for record in bare:
        del record["requestId"]
    _main_transcript(projects, tmp_path, [_call(1), *bare, _usage(4, "r1", input=5)])

    # Act
    spend = _spend(_session_state(_SESSION), projects, tmp_path)

    # Assert
    assert (spend.turns, spend.raw["input_tokens"]) == (3, 35)


def test_token_spend_should_ignore_a_usage_record_with_no_timestamp(tmp_path):
    """Test a usage record that cannot be placed in a window is not counted.

    Given:
        A session whose transcript holds a usage record with no timestamp
        and one with a timestamp inside the window.
    When:
        token_spend is called.
    Then:
        It should count only the timestamped record.
    """
    # Arrange
    projects = tmp_path / "projects"
    undated = _usage(2, "r1", input=1_000)
    del undated["timestamp"]
    _main_transcript(projects, tmp_path, [_call(1), undated, _usage(3, "r2", input=7)])

    # Act
    spend = _spend(_session_state(_SESSION), projects, tmp_path)

    # Assert
    assert (spend.turns, spend.raw["input_tokens"]) == (1, 7)


@pytest.mark.parametrize("value", [None, "500", True, -500, 2.5])
def test_token_spend_should_count_a_usage_field_that_is_not_a_positive_integer_as_zero(tmp_path, value):
    """Test a malformed usage count adds nothing.

    Given:
        A session whose one usage record holds null, a string, true, a
        negative or a float as its input tokens, and 4 output tokens.
    When:
        token_spend is called.
    Then:
        It should count the input as 0 and the output as 4.
    """
    # Arrange
    projects = tmp_path / "projects"
    record = _usage(2, "r1", output=4)
    record["message"]["usage"]["input_tokens"] = value
    _main_transcript(projects, tmp_path, [_call(1), record])

    # Act
    spend = _spend(_session_state(_SESSION), projects, tmp_path)

    # Assert
    assert spend.raw["input_tokens"] == 0
    assert (spend.turns, spend.weighted) == (1, 20)


_COUNTS = st.tuples(*[st.integers(0, 5_000)] * 4)

# One request: its final usage, the transcript that owns it, the earlier
# (streamed) records written before its last, and whether the main transcript
# also holds it, as a resumed session's replayed history does.
_REQUESTS = st.lists(
    st.tuples(
        _COUNTS,
        st.sampled_from(["main", "reviewers", "other"]),
        st.lists(_COUNTS, max_size=2),
        st.booleans(),
    ),
    max_size=12,
)


def _request_records(requests, owner, order):
    """Return ``owner``'s usage records, interleaved by ``order``, each request's last record last."""
    queues = {}
    for index, (final, role, earlier, replayed) in enumerate(requests):
        if role == owner or (owner == "main" and replayed):
            queues[index] = [*earlier, final]
    records = []
    for second, index in enumerate((index for index in order if index in queues), start=2):
        input_, write, read, output = queues[index].pop(0)
        records.append(_usage(second, f"r{index}", input=input_, write=write, read=read, output=output))
    return records


@settings(max_examples=60, deadline=None)
@given(requests=_REQUESTS, random=st.randoms(use_true_random=False))
@example(
    requests=[
        ((0, 0, 0, 0), "main", [], False),
        ((0, 0, 0, 0), "main", [], False),
        ((0, 4, 182, 240), "main", [], False),
        ((0, 2309, 3781, 0), "main", [], False),
        ((0, 0, 182, 0), "main", [], False),
    ],
    random=Random(0),
)
def test_token_spend_should_count_each_request_once_by_its_last_record_and_sum_the_roles(requests, random):
    """Test the count's invariants over any requests split between transcripts.

    Given:
        Any list of requests, each with non-negative counts over the four
        usage fields, owned by the main transcript, a reviewer or another
        subagent, written one to three times with its final usage last,
        interleaved with the others, and possibly replayed in the main
        transcript, all inside one window after the run's first call.
    When:
        token_spend is called.
    Then:
        The roles should sum to the weighted total; each role should be
        within half a token of its exact weighted spend, a request held by
        the main transcript counting as main; raw should be the per-field
        sum of each request's last record; and turns the number of
        requests.
    """
    # Arrange
    order = [index for index, (_, _, earlier, _) in enumerate(requests) for _ in range(len(earlier) + 1)]
    random.shuffle(order)
    exact = dict.fromkeys(iterate.TOKEN_ROLES, Fraction(0))
    raw = dict.fromkeys(iterate.TOKEN_WEIGHTS, 0)
    for final, role, _, replayed in requests:
        charged = "main" if replayed else role
        for key, n in zip(iterate.TOKEN_WEIGHTS, final):
            exact[charged] += n * Fraction(str(iterate.TOKEN_WEIGHTS[key]))
            raw[key] += n
    with tempfile.TemporaryDirectory() as tmp:
        cwd = Path(tmp)
        projects = cwd / "projects"
        main = _main_transcript(projects, cwd, [_call(0), *_request_records(requests, "main", order)])
        _subagent(main, "agent-a", _request_records(requests, "reviewers", order), meta={"name": "python-1"})
        _subagent(main, "agent-b", _request_records(requests, "other", order), meta={"description": "Implement"})

        # Act
        spend = _spend(_session_state(_SESSION), projects, cwd, roles=["python"])

    # Assert
    assert sum(spend.by_role.values()) == spend.weighted
    assert spend.by_role.keys() == exact.keys()
    assert all(abs(spend.by_role[role] - exact[role]) <= Fraction(1, 2) for role in exact)
    assert abs(spend.weighted - sum(exact.values())) <= Fraction(len(exact), 2)
    assert spend.raw == raw
    assert spend.turns == len(requests)


def test_token_spend_should_raise_when_no_session_is_recorded(tmp_path):
    """Test a run with no recorded session cannot be counted, rather than counting zero.

    Given:
        A run gated without a session.
    When:
        token_spend is called.
    Then:
        It should raise TranscriptsUnavailable.
    """
    # Act & assert
    with pytest.raises(iterate.TranscriptsUnavailable, match="no Claude Code session"):
        _spend(_session_state(), tmp_path / "projects", tmp_path)


def test_token_spend_should_raise_when_a_sessions_transcript_is_missing(tmp_path):
    """Test a recorded session with no transcript makes the count unavailable.

    Given:
        Two recorded sessions, only the first with a transcript.
    When:
        token_spend is called.
    Then:
        It should raise TranscriptsUnavailable naming the missing session,
        not count the first alone.
    """
    # Arrange
    projects = tmp_path / "projects"
    _main_transcript(projects, tmp_path, [_usage(2, "a", input=5)], session="s1")

    # Act & assert
    with pytest.raises(iterate.TranscriptsUnavailable, match="no transcript of session s2"):
        _spend(_session_state("s1", "s2"), projects, tmp_path)


def test_token_spend_should_raise_when_the_main_transcript_cannot_be_read(tmp_path):
    """Test an unreadable main transcript makes the count unavailable.

    Given:
        A recorded session whose transcript has no read permission.
    When:
        token_spend is called.
    Then:
        It should raise TranscriptsUnavailable.
    """
    # Arrange
    projects = tmp_path / "projects"
    _unreadable(_main_transcript(projects, tmp_path, [_usage(2, "a", input=5)]))

    # Act & assert
    with pytest.raises(iterate.TranscriptsUnavailable, match="cannot be read"):
        _spend(_session_state(_SESSION), projects, tmp_path)


def test_token_spend_should_raise_when_a_subagent_transcript_cannot_be_read(tmp_path):
    """Test an unreadable subagent transcript makes the whole count unavailable.

    Given:
        A readable main transcript and a subagent transcript that is not
        valid UTF-8.
    When:
        token_spend is called.
    Then:
        It should raise TranscriptsUnavailable rather than count the main
        transcript alone.
    """
    # Arrange
    projects = tmp_path / "projects"
    main = _main_transcript(projects, tmp_path, [_call(1), _usage(2, "a", input=5)])
    _subagent(main, "agent-a", []).write_bytes(b"\xff\xfe\x00")

    # Act & assert
    with pytest.raises(iterate.TranscriptsUnavailable, match="agent-a.jsonl cannot be read"):
        _spend(_session_state(_SESSION), projects, tmp_path)


def test_new_state_should_refuse_a_session_that_is_not_a_session_id():
    """Test the gate refuses a glob as its session.

    Given:
        A session id of "*".
    When:
        new_state is called with it.
    Then:
        It should raise ValueError.
    """
    # Act & assert
    with pytest.raises(ValueError, match="is not a Claude Code session id"):
        _session_state("*")


def test_new_state_should_record_the_session_and_whether_its_transcript_is_readable():
    """Test the gate records the session driving the run.

    Given:
        A gate in session s1 whose transcript is readable.
    When:
        new_state is called.
    Then:
        It should record s1 in sessions and transcripts in the budget.
    """
    # Act
    state = iterate.new_state(
        40,
        caps=_caps(),
        approved_files=["src/**"],
        push="never",
        wall_clock="2h",
        tokens=None,
        unreadable=[],
        session="s1",
        now=T0,
    )

    # Assert
    assert state["sessions"] == ["s1"]
    assert state["budget"]["transcripts"] is True
    assert state["tokens_source"] is None


def test_new_state_should_accept_a_tokens_only_budget_when_transcripts_are_readable():
    """Test a token cap is enforceable from readable transcripts.

    Given:
        A budget whose only cap is tokens, no token counts and no explicit
        yes, and session s1's transcript readable.
    When:
        new_state is called.
    Then:
        It should record the run as capped.
    """
    # Act
    state = iterate.new_state(
        40,
        caps=_caps(),
        approved_files=["src/**"],
        push="never",
        wall_clock=None,
        tokens=1_000,
        unreadable=[],
        session="s1",
        now=T0,
    )

    # Assert
    assert state["budget"]["uncapped"] is False


@pytest.mark.parametrize("unreadable", [["s1"], None])
def test_new_state_should_refuse_a_tokens_only_budget_when_transcripts_are_unreadable_or_not_looked_for(unreadable):
    """Test a token cap with no transcript to count from is refused.

    Given:
        A budget whose only cap is tokens, no token counts and no explicit
        yes, and session s1's transcript unreadable or not looked for.
    When:
        new_state is called.
    Then:
        It should raise ValueError.
    """
    # Act & assert
    with pytest.raises(ValueError, match="no readable session transcript"):
        iterate.new_state(
            40,
            caps=_caps(),
            approved_files=["src/**"],
            push="never",
            wall_clock=None,
            tokens=1_000,
            unreadable=unreadable,
            session="s1",
            now=T0,
        )


def test_new_state_should_name_the_unreadable_sessions_when_it_refuses_a_tokens_only_budget():
    """Test the refusal of an unenforceable token cap says whose transcript is the cause.

    Given:
        A tokens-only budget, no reported counts, and session s9 named
        unreadable.
    When:
        new_state is called.
    Then:
        It should raise ValueError naming s9.
    """
    # Act & assert
    with pytest.raises(ValueError, match="missing or unreadable: session s9"):
        iterate.new_state(
            40,
            caps=_caps(),
            approved_files=["src/**"],
            push="never",
            wall_clock=None,
            tokens=1_000,
            unreadable=["s9"],
            session="s9",
            now=T0,
        )


def test_amend_gate_should_add_a_session_and_name_it_in_the_history():
    """Test a gate call from a new session records it.

    Given:
        A run gated in session s1.
    When:
        amend_gate is called with session s2.
    Then:
        It should record both sessions and name s2 in the amend entry.
    """
    # Act
    state = iterate.amend_gate(_session_state("s1"), session="s2", now=T0)

    # Assert
    assert state["sessions"] == ["s1", "s2"]
    assert state["history"][-1]["changed"] == {"session": "s2"}


@pytest.mark.parametrize(
    ("session", "unreadable", "sessions", "transcripts"),
    [
        (None, [], None, False),
        (None, None, None, True),
        ("s2", [], ["s2"], True),
    ],
)
def test_amend_gate_should_amend_a_state_written_before_sessions_were_recorded(
    session, unreadable, sessions, transcripts
):
    """Test a run state with no sessions key can still be amended.

    Given:
        A run whose state has no sessions key, as one written before
        sessions were recorded, and whose budget records readable
        transcripts.
    When:
        amend_gate is called with no session and the transcripts looked for
        (none unreadable), with no session and not looked for, or with
        session s2.
    Then:
        It should record the amendment without raising: transcripts false
        with no session to count from, the recorded answer kept when not
        looked for, and s2 recorded as the run's session when given.
    """
    # Arrange
    state = iterate.new_state(
        40, caps=_caps(), approved_files=["src/**"], push="never", wall_clock="1h", tokens=None, now=T0
    )
    del state["sessions"]
    state["budget"]["transcripts"] = True

    # Act
    amended = iterate.amend_gate(state, push="each-round", session=session, unreadable=unreadable, now=T0)

    # Assert
    assert amended["push"] == "each-round"
    assert amended.get("sessions") == sessions
    assert amended["budget"]["transcripts"] is transcripts


def test_amend_gate_should_not_void_an_explicit_yes_when_transcripts_change():
    """Test whether a transcript is readable is a fact, not a budget change.

    Given:
        A tokens-only run in session s1, gated uncapped on an explicit yes
        without its transcript looked for.
    When:
        amend_gate is told s1's transcript is readable and then that it is
        not, without uncapped.
    Then:
        It should keep the run uncapped and record each change in transcripts.
    """
    # Arrange
    state = iterate.new_state(
        40,
        caps=_caps(),
        approved_files=["src/**"],
        push="never",
        wall_clock=None,
        tokens=1_000,
        uncapped=True,
        session="s1",
        now=T0,
    )

    # Act
    readable = iterate.amend_gate(state, unreadable=[], now=T0)
    unreadable = iterate.amend_gate(readable, unreadable=["s1"], now=T0)

    # Assert
    assert readable["budget"]["uncapped"] is True and readable["budget"]["transcripts"] is True
    assert unreadable["budget"]["uncapped"] is True and unreadable["budget"]["transcripts"] is False


def test_resume_should_add_the_resuming_session():
    """Test a resumed run records the session that resumed it.

    Given:
        A run gated in session s1 and escalated.
    When:
        It is resumed in session s2, then again in s2.
    Then:
        It should record s1 and s2 once each, naming s2 in the first resume
        entry only.
    """
    # Arrange
    state = iterate.escalate(_session_state("s1"), reason="x", resume_step="y", now=T0)

    # Act
    first = iterate.resume(state, session="s2", now=T0)
    second = iterate.resume(first, session="s2", now=T0)

    # Assert
    assert second["sessions"] == ["s1", "s2"]
    assert first["history"][-1]["session"] == "s2"
    assert "session" not in second["history"][-1]


def _transcripts_only_state(**budget):
    state = iterate.new_state(
        40,
        caps=_caps(),
        approved_files=["src/**"],
        push="never",
        wall_clock=None,
        tokens=1_000,
        unreadable=[],
        session=_SESSION,
        now=T0,
    )
    state["budget"].update(budget)
    return state


def test_record_round_should_stop_when_a_tokens_only_runs_count_is_unavailable():
    """Test a run capped only by its transcripts escalates when they cannot be counted.

    Given:
        A tokens-only budget enforced from the transcripts, and a gating
        finding.
    When:
        A round is recorded with no count and the reason it is unavailable.
    Then:
        It should stop on budget, naming the reason.
    """
    # Arrange
    document = _document(_finding("B1"))

    # Act
    _, verdict = iterate.record_round(
        _transcripts_only_state(), document, unavailable="no transcript of session x", now=T0
    )

    # Assert
    assert (verdict.verdict, verdict.condition) == ("stop", "budget")
    assert verdict.detail == "token count unavailable: no transcript of session x"


@pytest.mark.parametrize("budget", [{"wall-clock": "2h"}, {"uncapped": True}, {"token_counts": True}])
def test_record_round_should_note_an_unavailable_count_when_another_cap_holds(budget):
    """Test an unavailable count only notes while the run has another enforceable cap.

    Given:
        A token cap beside a wall clock, an explicit uncapped yes, or
        reported counts, and a gating finding.
    When:
        A round is recorded with no count and the reason it is unavailable.
    Then:
        It should continue, noting the cap is not enforced and why.
    """
    # Arrange
    document = _document(_finding("B1"))

    # Act
    _, verdict = iterate.record_round(
        _transcripts_only_state(**budget), document, unavailable="no transcript of session x", now=T0
    )

    # Assert
    assert verdict.verdict == "continue"
    assert any("not being enforced" in n and "(no transcript of session x)" in n for n in verdict.notes)


def _counted(weighted=900, rebuilds=1):
    return iterate.TokenSpend(
        weighted=weighted,
        raw={"input_tokens": 100, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0, "output_tokens": 160},
        turns=3,
        rebuilds=rebuilds,
        by_role={"main": weighted - 200, "reviewers": 200, "other": 0},
    )


def test_record_round_should_record_a_transcript_count_and_its_breakdown():
    """Test a round counted from the transcripts records the weighted total and its parts.

    Given:
        A run with a token cap and a transcript count.
    When:
        A round is recorded with spend and no tokens_used.
    Then:
        It should record the weighted total as the tokens used, the source
        transcripts, the breakdown in the round summary, and note nothing.
    """
    # Arrange
    spend = _counted()

    # Act
    state, verdict = iterate.record_round(_state(tokens=5_000), _document(_finding("B1")), spend=spend, now=T0)

    # Assert
    summary = state["rounds"][-1]
    assert (state["tokens_used"], state["tokens_source"]) == (900, "transcripts")
    assert summary["tokens_used"] == summary["tokens_weighted"] == 900
    assert summary["tokens_source"] == "transcripts"
    assert summary["tokens_raw"] == spend.raw
    assert (summary["turns"], summary["rebuilds"]) == (3, 1)
    assert summary["by_role"] == {"main": 700, "reviewers": 200, "other": 0}
    assert verdict.notes == []


def test_record_round_should_prefer_a_reported_count_to_the_transcripts():
    """Test a supplied tokens_used still wins, for clients other than Claude Code.

    Given:
        A run with a token cap.
    When:
        A round is recorded with both tokens_used and a transcript count.
    Then:
        It should record the reported count and source, with no transcript
        breakdown.
    """
    # Act
    state, _ = iterate.record_round(
        _state(tokens=5_000), _document(_finding("B1")), tokens_used=42, spend=_counted(), now=T0
    )

    # Assert
    summary = state["rounds"][-1]
    assert (summary["tokens_used"], summary["tokens_source"]) == (42, "reported")
    assert "tokens_weighted" not in summary and "by_role" not in summary


def test_record_round_should_record_no_count_for_a_round_whose_transcripts_were_unavailable():
    """Test a round with no count of its own does not carry the last one into its record.

    Given:
        A run with a wall-clock and a token cap whose first round was
        counted from the transcripts at 900.
    When:
        A second round is recorded with the transcripts unavailable.
    Then:
        Its summary should record tokens_used and tokens_source as None,
        while the state keeps the count of 900 for the cap.
    """
    # Arrange
    state, _ = iterate.record_round(
        _state(wall_clock="2h", tokens=5_000), _document(_finding("B1")), spend=_counted(), now=T0
    )

    # Act
    state, _ = iterate.record_round(
        state, _document(_finding("B1"), round=2), unavailable="no transcript of session x", now=T0
    )

    # Assert
    summary = state["rounds"][-1]
    assert (summary["tokens_used"], summary["tokens_source"]) == (None, None)
    assert (state["tokens_used"], state["tokens_source"]) == (900, "transcripts")


def test_record_round_should_stop_on_a_transcript_count_at_the_token_cap():
    """Test the budget stop trips on a count read from the transcripts.

    Given:
        A tokens-only budget of 1,000 enforced from the transcripts, and a
        gating finding.
    When:
        A round is recorded with a transcript count of 1,000 weighted.
    Then:
        It should stop on budget, naming the weighted transcript count.
    """
    # Arrange
    state = iterate.new_state(
        40,
        caps=_caps(),
        approved_files=["src/**"],
        push="never",
        wall_clock=None,
        tokens=1_000,
        unreadable=[],
        session="s1",
        now=T0,
    )

    # Act
    _, verdict = iterate.record_round(state, _document(_finding("B1")), spend=_counted(weighted=1_000), now=T0)

    # Assert
    assert (verdict.verdict, verdict.condition) == ("stop", "budget")
    assert verdict.detail == "tokens 1000 weighted (transcripts) reached the 1000 budget"


@pytest.mark.parametrize(
    ("source", "rendered"),
    [("transcripts", "7 weighted (transcripts)"), ("reported", "7 (reported)"), (None, "7")],
)
def test_render_tokens_should_name_the_counts_source(source, rendered):
    """Test a token count is rendered with where it came from.

    Given:
        A count of 7 from the transcripts, reported, or from a state written
        before the source was recorded.
    When:
        render_tokens is called.
    Then:
        It should render `weighted (transcripts)`, `(reported)` or the bare count.
    """
    # Act & assert
    assert iterate.render_tokens(7, source) == rendered


# ---------------------------------------------------------------------------
# Models: the gate's answer, the session's model and each round's record
# ---------------------------------------------------------------------------


def _modelled(seconds, model):
    """Return an assistant record produced by ``model``, ``seconds`` after T0."""
    return {"type": "assistant", "timestamp": _at(seconds), "message": {"role": "assistant", "model": model}}


def _models_document(root, pairs, name="round-1.md"):
    """Write a round document of review 1 whose Composition line gives each ``(role, model)``."""
    path = Path(root) / "review-1" / name
    path.parent.mkdir(exist_ok=True)
    roles = ", ".join(f"`{role}` on {model}" if model else f"`{role}`" for role, model in pairs)
    path.write_text(f"# Review\n\nComposition: `2` reviewer(s) per role across role(s) {roles} (total).\n")
    return str(path)


def _round_models(state, document, projects, cwd, **kwargs):
    return iterate.round_models(state, document, projects, cwd=cwd, now=T0 + timedelta(hours=1), **kwargs)


@pytest.mark.parametrize(
    ("caps_models", "answer", "expected"),
    [
        ({"reviewer": "sonnet", "remediator": "opus"}, None, {"reviewer": "sonnet", "remediator": "opus"}),
        ({"reviewer": "sonnet", "remediator": "opus"}, {"reviewer": "haiku"}, {"reviewer": "haiku", "remediator": "opus"}),
        (None, {"remediator": "fable"}, {"reviewer": "inherit", "remediator": "fable"}),
        (None, None, {"reviewer": "inherit", "remediator": "inherit"}),
    ],
    ids=["config", "answer-over-config", "answer-over-inherit", "inherit"],
)
def test_approved_models_should_take_the_answer_then_the_config_then_inherit(caps_models, answer, expected):
    """Test where each recorded model comes from.

    Given:
        Caps with or without an iterate.models section, and a gate answer
        naming none, one or both models.
    When:
        approved_models is called.
    Then:
        Each model should be the answer's, else the config's, else inherit.
    """
    # Arrange
    caps = {"models": caps_models} if caps_models else {}

    # Act
    result = iterate.approved_models(caps, answer)

    # Assert
    assert result == expected


def test_recorded_models_should_fall_back_to_the_caps_for_a_state_without_models():
    """Test a run gated before models were recorded takes its caps' models.

    Given:
        A state with no models entry, whose caps configure a sonnet
        reviewer and no remediator.
    When:
        recorded_models is called.
    Then:
        It should return the caps' reviewer and the remediator defaulted to
        inherit.
    """
    # Arrange
    state = _state(caps=_caps(models={"reviewer": "sonnet"}))
    state.pop("models")

    # Act
    result = iterate.recorded_models(state)

    # Assert
    assert result == {"reviewer": "sonnet", "remediator": "inherit"}


def test_recorded_models_should_return_a_copy():
    """Test a caller changing the returned models leaves the state unchanged.

    Given:
        A state whose gate recorded a haiku reviewer.
    When:
        recorded_models is called and its result is changed.
    Then:
        The state's models should be unchanged.
    """
    # Arrange
    state = _state()
    state["models"] = {"reviewer": "haiku", "remediator": "inherit"}

    # Act
    result = iterate.recorded_models(state)
    result["reviewer"] = "opus"

    # Assert
    assert state["models"] == {"reviewer": "haiku", "remediator": "inherit"}


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("claude-sonnet-5-5", "sonnet"),
        ("claude-opus-5-5[1m]", "opus"),
        ("Claude-Haiku-4", "haiku"),
        ("fable", "fable"),
        ("inherit", "inherit"),
        ("gpt-5", "gpt-5"),
        ("", None),
        (None, None),
    ],
)
def test_model_alias_should_name_the_agent_tools_alias(model, expected):
    """Test a model id is reduced to the alias rounds are grouped by.

    Given:
        A transcript model id, an alias, inherit, an unknown id, an empty
        string or None.
    When:
        model_alias is called.
    Then:
        It should return the alias the id belongs to, the value unchanged
        when it names none, and None for no model.
    """
    # Act & assert
    assert iterate.model_alias(model) == expected


@settings(max_examples=200, deadline=None)
@given(model=st.none() | st.text(max_size=30) | st.sampled_from(["claude-opus-5-5", "claude-sonnet-5-5", "inherit"]))
def test_model_alias_should_be_idempotent(model):
    """Test grouping a grouped name again changes nothing.

    Given:
        Any model name, alias, free text or None.
    When:
        model_alias is applied twice.
    Then:
        It should return what one application returns.
    """
    # Act
    once = iterate.model_alias(model)

    # Assert
    assert iterate.model_alias(once) == once


def test_new_state_should_record_the_approved_models_and_the_sessions_model():
    """Test the gate's model answers are kept in the run's state.

    Given:
        Caps whose iterate.models sets the remediator to opus, and a gate
        answer setting the reviewer to sonnet and naming the session's model.
    When:
        new_state is called.
    Then:
        It should record the reviewer sonnet, the remediator from the
        config, and the session's model as named.
    """
    # Act
    state = iterate.new_state(
        40,
        caps=_caps(models={"reviewer": "inherit", "remediator": "opus"}),
        approved_files=["src/**"],
        push="never",
        wall_clock="2h",
        tokens=None,
        models={"reviewer": "sonnet"},
        model="claude-opus-5-5",
        now=T0,
    )

    # Assert
    assert state["models"] == {"reviewer": "sonnet", "remediator": "opus"}
    assert state["session_model"] == "claude-opus-5-5"


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"models": {"consolidator": "opus"}}, "'models' has unknown keys: \\['consolidator'\\]"),
        ({"models": {"reviewer": "gpt-5"}}, "'models.reviewer' must be one of"),
        ({"model": "my model"}, "model must name the session's model"),
        ({"model": "-opus"}, "model must name the session's model"),
    ],
    ids=["unknown-key", "unknown-model", "free-text-model", "leading-hyphen"],
)
def test_new_state_should_raise_on_a_model_it_does_not_take(kwargs, match):
    """Test the gate refuses a model setting it could not honour or record.

    Given:
        A gate answer with an unknown models key, a model name the Agent tool
        does not take, or a session model that is not a model name.
    When:
        new_state is called.
    Then:
        It should raise ValueError naming what is wrong.
    """
    # Act & assert
    with pytest.raises(ValueError, match=match):
        iterate.new_state(
            40, caps=_caps(), approved_files=["src/**"], push="never", wall_clock="2h", tokens=None, now=T0, **kwargs
        )


def test_amend_gate_should_change_a_model_and_record_the_change():
    """Test a resume can change the models the gate approved.

    Given:
        A run gated with the default models.
    When:
        amend_gate is called with the reviewer set to haiku and the
        session's model named.
    Then:
        It should record the new reviewer, keep the remediator, and name
        both changes in the amend history entry.
    """
    # Arrange
    state = _state()

    # Act
    amended = iterate.amend_gate(state, models={"reviewer": "haiku"}, model="sonnet", now=T0)

    # Assert
    assert amended["models"] == {"reviewer": "haiku", "remediator": "inherit"}
    assert amended["session_model"] == "sonnet"
    assert amended["history"][-1]["changed"] == {"reviewer_model": "haiku", "model": "sonnet"}
    assert state["models"]["reviewer"] == "inherit"


def test_amend_gate_should_record_no_change_for_the_same_models():
    """Test restating the recorded models is not a change.

    Given:
        A run gated with the reviewer sonnet and the session's model opus.
    When:
        amend_gate is called with the same reviewer and model.
    Then:
        The amend entry should name no change.
    """
    # Arrange
    state = iterate.amend_gate(_state(), models={"reviewer": "sonnet"}, model="opus", now=T0)

    # Act
    amended = iterate.amend_gate(state, models={"reviewer": "sonnet"}, model="opus", now=T0)

    # Assert
    assert amended["history"][-1]["changed"] == {}


def test_amend_gate_should_raise_on_an_unknown_model():
    """Test a resume cannot record a model the gate would refuse.

    Given:
        A gated run.
    When:
        amend_gate is called with the remediator set to a model the Agent
        tool does not take.
    Then:
        It should raise ValueError.
    """
    # Act & assert
    with pytest.raises(ValueError, match="'models.remediator' must be one of"):
        iterate.amend_gate(_state(), models={"remediator": "gpt-5"}, now=T0)


def test_refresh_caps_should_not_report_a_models_change_as_a_cap_change():
    """Test a config edit to iterate.models is not a cap change at a resume.

    Given:
        A run gated with the default models, and a config whose models moved.
    When:
        refresh_caps is called.
    Then:
        It should report no change and keep the models the gate approved.
    """
    # Arrange
    state = _state()
    caps = _caps(models={"reviewer": "opus", "remediator": "opus"})

    # Act
    refreshed, changed = iterate.refresh_caps(state, caps)

    # Assert
    assert changed == {}
    assert refreshed["models"] == {"reviewer": "inherit", "remediator": "inherit"}


def test_resolve_session_model_should_return_the_latest_transcript_model_in_the_window(tmp_path):
    """Test the main thread's model is the latest its transcript records.

    Given:
        A recorded session whose transcript names opus, then sonnet, then a
        synthetic record, and a record after the window.
    When:
        resolve_session_model is called over the transcripts' models with that window.
    Then:
        It should return sonnet from the transcripts, skipping the synthetic and late records.
    """
    # Arrange
    projects = tmp_path / "projects"
    _main_transcript(
        projects,
        tmp_path,
        [_modelled(1, "claude-opus-5-5"), _modelled(2, "claude-sonnet-5-5"), _modelled(3, "<synthetic>"), _modelled(9_000, "claude-haiku-4")],
    )
    state = _session_state(_SESSION)
    records = iterate.transcript_models(state, projects, cwd=tmp_path)

    # Act
    result = iterate.resolve_session_model(state, records, since=T0, until=T0 + timedelta(hours=1))

    # Assert
    assert result == ("claude-sonnet-5-5", "transcripts")


def test_resolve_session_model_should_return_no_model_and_no_source_when_no_record_names_a_model(tmp_path):
    """Test a transcript with no model is not a model.

    Given:
        A recorded session whose transcript carries only usage records, and
        no model recorded at the gate.
    When:
        resolve_session_model is called over the transcripts' models.
    Then:
        It should return (None, None).
    """
    # Arrange
    projects = tmp_path / "projects"
    _main_transcript(projects, tmp_path, [_usage(1, "r1", input=5)])
    state = _session_state(_SESSION)
    records = iterate.transcript_models(state, projects, cwd=tmp_path)

    # Act & assert
    assert iterate.resolve_session_model(state, records) == (None, None)


def test_transcript_models_should_raise_without_a_transcript(tmp_path):
    """Test a missing transcript is unavailable, not modelless.

    Given:
        A recorded session with no transcript under the projects folder.
    When:
        transcript_models is called to read the models resolve_session_model takes.
    Then:
        It should raise TranscriptsUnavailable.
    """
    # Act & assert
    with pytest.raises(iterate.TranscriptsUnavailable):
        iterate.transcript_models(_session_state(_SESSION), tmp_path / "projects", cwd=tmp_path)


def test_round_models_should_read_the_reviewers_and_the_main_threads_model(tmp_path):
    """Test a first round's models: reviewers from the header, the rest from the transcript.

    Given:
        A recorded session whose transcript says it ran on claude-opus-5-5,
        and loop round 1's document naming `general-purpose` on sonnet and
        `python` on inherit.
    When:
        round_models is called before any round is recorded.
    Then:
        The reviewers should be sonnet and the session's opus, the
        consolidator opus from the transcripts, and the remediator None,
        since no remediation precedes round 1.
    """
    # Arrange
    projects = tmp_path / "projects"
    _main_transcript(projects, tmp_path, [_modelled(5, "claude-opus-5-5")])
    document = _models_document(tmp_path, [("general-purpose", "sonnet"), ("python", "inherit")])

    # Act
    models = _round_models(_session_state(_SESSION), document, projects, tmp_path)

    # Assert
    assert models == {
        "reviewers": {"general-purpose": "sonnet", "python": "opus"},
        "consolidator": "opus",
        "remediator": None,
        "source": "transcripts",
        "notes": [],
    }


def test_round_models_should_record_the_remediator_after_a_remediation(tmp_path):
    """Test a later round records the main thread's model as the remediator.

    Given:
        A run with loop round 1 recorded, and a transcript naming sonnet
        after it.
    When:
        round_models is called for the next round.
    Then:
        The consolidator and the remediator should both be sonnet.
    """
    # Arrange
    projects = tmp_path / "projects"
    _main_transcript(projects, tmp_path, [_modelled(60, "claude-sonnet-5-5")])
    state, _ = _round(_session_state(_SESSION), _finding("B1"))
    document = _models_document(tmp_path, [("general-purpose", "haiku")], name="round-2.md")

    # Act
    models = _round_models(state, document, projects, tmp_path)

    # Assert
    assert (models["consolidator"], models["remediator"]) == ("sonnet", "sonnet")


def test_round_models_should_record_no_remediator_on_the_control_round(tmp_path):
    """Test the control round, which no remediation precedes, has no remediator.

    Given:
        A run with loop round 1 recorded and a transcript naming opus.
    When:
        round_models is called with control=True.
    Then:
        The consolidator should be opus and the remediator None.
    """
    # Arrange
    projects = tmp_path / "projects"
    _main_transcript(projects, tmp_path, [_modelled(60, "claude-opus-5-5")])
    state, _ = _round(_session_state(_SESSION), _finding("B1"))
    document = _models_document(tmp_path, [("general-purpose", "opus")], name="round-2.md")

    # Act
    models = _round_models(state, document, projects, tmp_path, control=True)

    # Assert
    assert (models["consolidator"], models["remediator"]) == ("opus", None)


def test_round_models_should_read_only_the_rounds_window(tmp_path):
    """Test a model the transcript recorded before the previous round is not this round's.

    Given:
        A run whose loop round 1 was recorded at T0 + 30s, and a transcript
        naming opus before it and none after.
    When:
        round_models is called for the next round with no gate model.
    Then:
        The consolidator should be None, with no source.
    """
    # Arrange
    projects = tmp_path / "projects"
    _main_transcript(projects, tmp_path, [_modelled(10, "claude-opus-5-5")])
    state, _ = _round(_session_state(_SESSION), _finding("B1"), now=T0 + timedelta(seconds=30))
    document = _models_document(tmp_path, [("general-purpose", "sonnet")], name="round-2.md")

    # Act
    models = _round_models(state, document, projects, tmp_path)

    # Assert
    assert (models["consolidator"], models["source"]) == (None, None)


def test_round_models_should_fall_back_to_the_gates_model(tmp_path):
    """Test the model the agent named at the gate stands in for a transcript.

    Given:
        A run with no recorded session, gated with model claude-sonnet-5-5,
        and a document naming `general-purpose` on inherit.
    When:
        round_models is called.
    Then:
        The consolidator and the inherited reviewer should be sonnet, from
        the gate.
    """
    # Arrange
    state = iterate.amend_gate(_state(), model="claude-sonnet-5-5", now=T0)
    document = _models_document(tmp_path, [("general-purpose", "inherit")])

    # Act
    models = _round_models(state, document, tmp_path / "projects", tmp_path)

    # Assert
    assert models["reviewers"] == {"general-purpose": "sonnet"}
    assert (models["consolidator"], models["source"]) == ("sonnet", "gate")
    assert models["notes"] == []


def test_round_models_should_leave_inherit_when_no_model_is_known(tmp_path):
    """Test an inherited reviewer model is not guessed.

    Given:
        A run with no session and no gate model, and a document naming
        `python` on inherit and `docs` with no model.
    When:
        round_models is called.
    Then:
        Both roles' reviewers should stay inherit (docs taking the run's
        inherit reviewer model), and the consolidator None with no source.
    """
    # Arrange
    document = _models_document(tmp_path, [("python", "inherit"), ("docs", None)])

    # Act
    models = _round_models(_state(), document, tmp_path / "projects", tmp_path)

    # Assert
    assert models["reviewers"] == {"python": "inherit", "docs": "inherit"}
    assert (models["consolidator"], models["source"]) == (None, None)


def test_round_models_should_record_the_runs_reviewer_model_for_a_role_named_without_one(tmp_path):
    """Test a Composition line in its pre-iterate shape still records what ran.

    Given:
        A run gated with reviewer sonnet, a transcript naming opus for the
        main thread and sonnet for a `python-1` reviewer, and a document
        naming `python` with no model.
    When:
        round_models is called.
    Then:
        The python reviewers should be recorded as sonnet, the run's
        reviewer model, with a note saying the Composition line named none,
        and no note of a mismatch, since the transcript check ran against it.
    """
    # Arrange
    projects = tmp_path / "projects"
    main = _main_transcript(projects, tmp_path, [_modelled(5, "claude-opus-5-5")])
    _subagent(main, "a1", [_modelled(6, "claude-sonnet-5-5")], meta={"name": "python-1", "description": "python-1"})
    state = iterate.amend_gate(_session_state(_SESSION), models={"reviewer": "sonnet"}, now=T0)
    document = _models_document(tmp_path, [("python", None)])

    # Act
    models = _round_models(state, document, projects, tmp_path)

    # Assert
    assert models["reviewers"] == {"python": "sonnet"}
    assert models["notes"] == [
        "the Composition line names no model for python; recorded the run's reviewer model (sonnet)"
    ]


def test_round_models_should_note_a_reviewer_that_ran_on_another_model(tmp_path):
    """Test a reviewer whose transcript disagrees with its role's model is noted.

    Given:
        A session whose `general-purpose-1` reviewer subagent ran on
        claude-opus-5-5 and `python-1` on claude-sonnet-5-5, and a document
        naming both roles on sonnet.
    When:
        round_models is called.
    Then:
        It should record general-purpose under the opus its reviewer ran
        on and python on sonnet, and note only the general-purpose
        reviewer's opus.
    """
    # Arrange
    projects = tmp_path / "projects"
    main = _main_transcript(projects, tmp_path, [_modelled(1, "claude-sonnet-5-5")])
    _subagent(main, "agent-a", [_modelled(2, "claude-opus-5-5")], meta={"name": "general-purpose-1"})
    _subagent(main, "agent-b", [_modelled(3, "claude-sonnet-5-5")], meta={"description": "python-1, phase 1"})
    document = _models_document(tmp_path, [("general-purpose", "sonnet"), ("python", "sonnet")])

    # Act
    models = _round_models(_session_state(_SESSION), document, projects, tmp_path)

    # Assert
    assert models["reviewers"] == {"general-purpose": "opus", "python": "sonnet"}
    assert models["notes"] == [
        "a general-purpose reviewer ran on claude-opus-5-5, not sonnet: the Agent call's model did not take effect"
    ]


def test_round_models_should_record_a_role_whose_reviewers_ran_on_mixed_models_under_both(tmp_path):
    """Test a role whose reviewers split across models is recorded under each.

    Given:
        A session whose `general-purpose-1` reviewer ran on
        claude-sonnet-5-5 and `general-purpose-2` on claude-opus-5-5, and a
        document naming general-purpose on sonnet.
    When:
        round_models is called.
    Then:
        It should record general-purpose as opus+sonnet and note the opus
        reviewer.
    """
    # Arrange
    projects = tmp_path / "projects"
    main = _main_transcript(projects, tmp_path, [_modelled(1, "claude-sonnet-5-5")])
    _subagent(main, "agent-a", [_modelled(2, "claude-sonnet-5-5")], meta={"name": "general-purpose-1"})
    _subagent(main, "agent-b", [_modelled(3, "claude-opus-5-5")], meta={"name": "general-purpose-2"})
    document = _models_document(tmp_path, [("general-purpose", "sonnet")])

    # Act
    models = _round_models(_session_state(_SESSION), document, projects, tmp_path)

    # Assert
    assert models["reviewers"] == {"general-purpose": "opus+sonnet"}
    assert models["notes"] == [
        "a general-purpose reviewer ran on claude-opus-5-5, not sonnet: the Agent call's model did not take effect"
    ]


def test_round_models_should_read_the_models_token_spend_collected(tmp_path):
    """Test the round's models come from the token count's single pass.

    Given:
        A session whose main transcript ran on claude-opus-5-5 and whose
        `python-1` reviewer ran on claude-sonnet-5-5, counted by
        token_spend, and a run state naming no session.
    When:
        round_models is called with the spend's models.
    Then:
        It should take the main thread's model and check the reviewer from
        those records, without reading the transcripts again.
    """
    # Arrange
    projects = tmp_path / "projects"
    main = _main_transcript(projects, tmp_path, [_modelled(1, "claude-opus-5-5")])
    _subagent(main, "agent-a", [_modelled(2, "claude-sonnet-5-5")], meta={"name": "python-1"})
    spend = iterate.token_spend(_session_state(_SESSION), projects, cwd=tmp_path, now=T0 + timedelta(hours=1))
    document = _models_document(tmp_path, [("python", "opus")])

    # Act
    models = _round_models(_state(), document, projects, tmp_path, records=spend.models)

    # Assert
    assert (models["consolidator"], models["source"]) == ("opus", "transcripts")
    assert models["reviewers"] == {"python": "sonnet"}


def test_round_models_should_not_check_a_subagent_outside_the_window_or_of_no_role(tmp_path):
    """Test only this round's reviewers of a named role are checked.

    Given:
        A session with a `general-purpose-1` subagent whose only record
        precedes the run, and an implementer subagent on another model.
    When:
        round_models is called for a document naming general-purpose on
        sonnet.
    Then:
        It should note nothing.
    """
    # Arrange
    projects = tmp_path / "projects"
    main = _main_transcript(projects, tmp_path, [_modelled(1, "claude-sonnet-5-5")])
    _subagent(main, "agent-a", [_modelled(-60, "claude-opus-5-5")], meta={"name": "general-purpose-1"})
    _subagent(main, "agent-b", [_modelled(2, "claude-haiku-4")], meta={"description": "Implement the fix"})
    document = _models_document(tmp_path, [("general-purpose", "sonnet")])

    # Act
    models = _round_models(_session_state(_SESSION), document, projects, tmp_path)

    # Assert
    assert models["notes"] == []


@pytest.mark.parametrize(
    ("model", "noted"),
    [("sonnet", True), ("inherit", False)],
)
def test_round_models_should_note_an_unchecked_model_only_when_one_was_named(tmp_path, model, noted):
    """Test an unreadable transcript is noted only when there was a model to check.

    Given:
        A recorded session with no transcript, and a document naming
        general-purpose on sonnet or on inherit.
    When:
        round_models is called.
    Then:
        It should note that the reviewer models were not checked only for
        sonnet.
    """
    # Arrange
    document = _models_document(tmp_path, [("general-purpose", model)])

    # Act
    models = _round_models(_session_state(_SESSION), document, tmp_path / "projects", tmp_path)

    # Assert
    assert bool(models["notes"]) is noted
    assert all(n.startswith("reviewer models not checked against the transcripts:") for n in models["notes"])


def test_round_models_should_note_an_unchecked_model_when_no_session_is_recorded(tmp_path):
    """Test a run with no recorded session does not read as a checked record.

    Given:
        A run with no recorded session and a document naming
        general-purpose on sonnet.
    When:
        round_models is called.
    Then:
        It should note that the reviewer models were not checked because no
        session is recorded.
    """
    # Arrange
    state = _state()
    state["sessions"] = []
    document = _models_document(tmp_path, [("general-purpose", "sonnet")])

    # Act
    models = _round_models(state, document, tmp_path / "projects", tmp_path)

    # Assert
    assert models["notes"] == [
        "reviewer models not checked against the transcripts: no Claude Code session is recorded for the run"
    ]


def test_round_models_should_record_no_reviewers_for_a_missing_document(tmp_path):
    """Test an unreadable round document records no reviewer models rather than raising.

    Given:
        A document path that does not exist.
    When:
        round_models is called.
    Then:
        It should record no reviewers.
    """
    # Act
    models = _round_models(_state(), str(tmp_path / "missing.md"), tmp_path / "projects", tmp_path)

    # Assert
    assert models["reviewers"] == {}


def test_record_round_should_record_the_rounds_models_in_its_summary():
    """Test the models behind a round are stored with it.

    Given:
        A gated run and the models round_models would return.
    When:
        record_round is called with them.
    Then:
        The round's summary should carry them as given.
    """
    # Arrange
    models = {"reviewers": {"general-purpose": "sonnet"}, "consolidator": "opus", "remediator": None, "source": "gate", "notes": []}

    # Act
    state, _ = iterate.record_round(_state(), _document(_finding("B1")), models=models, now=T0)

    # Assert
    assert state["rounds"][-1]["models"] == models


def test_record_round_should_record_no_models_for_a_round_given_none():
    """Test a round recorded without models carries None rather than a guess.

    Given:
        A run with one round recorded with models.
    When:
        record_round is called for the next round without models.
    Then:
        That round's summary should carry None for its models.
    """
    # Arrange
    models = {"reviewers": {"general-purpose": "sonnet"}, "consolidator": "opus", "remediator": None, "source": "gate", "notes": []}
    state, _ = iterate.record_round(_state(), _document(_finding("B1")), models=models, now=T0)

    # Act
    later, _ = iterate.record_round(state, _document(_finding("B1"), round=2), now=T0)

    # Assert
    assert later["rounds"][-1]["models"] is None


# ---------------------------------------------------------------------------
# The residue lint (pure half)
# ---------------------------------------------------------------------------

_RESIDUE_ROUND_1 = """# Review

## Tier 1 — Blocking

### B1 — Off by one **(BLOCKING)** — general-purpose
**Reference:** `src/app.py:3`

**Issue:** Off by one.

**Remediation:**
- [x] Fix it.

## Tier 2 — Advisory

### A1 — Missing docstring — general-purpose
**Reference:** `src/app.py:1`

No docstring.

**Remediation:**
- [x] Add one.

## Cross-cutting decisions

None.
"""

_RESIDUE_ROUND_2 = """# Review

## Tier 1 — Blocking

### B3 — Broken caller **(BLOCKING)** — general-purpose
**Reference:** `src/caller.py:7`

**Issue:** Broken.

**Remediation:**
- [x] Fix the caller.

## Tier 2 — Advisory

## Closed this round

- `B1` — Off by one — closed

## Rejected in earlier passes

- `A1` — Missing docstring — rejected

## Pending confirmation

- `B2` — removal — evidence

## Dispositions this round

- `I4` — carry — majority — applied yes

## Cross-cutting decisions

None.
"""


def _residue_state(tmp_path: Path, *documents: tuple[str, str]) -> dict:
    """A run state whose rounds are the given ``(path, text)`` documents of issue #40, each path relative to its review directory."""
    directory = tmp_path / ".sdlc/reviews/issue-#40"
    directory.mkdir(parents=True, exist_ok=True)
    rounds = []
    for name, text in documents:
        (directory / name).parent.mkdir(exist_ok=True)
        (directory / name).write_text(text)
        rounds.append({"document": str(directory / name)})
    return {"issue": 40, "rounds": rounds}


@pytest.fixture
def residue_state(tmp_path):
    """A two-round run of review 1 whose chain issued B1, A1, B3, B2 and I4."""
    return _residue_state(tmp_path, ("review-1/round-1.md", _RESIDUE_ROUND_1), ("review-1/round-2.md", _RESIDUE_ROUND_2))


def test_reviews_of_should_list_each_review_the_rounds_belong_to():
    """Test the run's rounds name the reviews, in order of first appearance, once each.

    Given:
        Rounds of review 1, 1 and 2.
    When:
        reviews_of is called.
    Then:
        It should return [1, 2].
    """
    # Arrange
    state = {
        "rounds": [
            {"document": "d/review-1/round-1.md"},
            {"document": "d/review-1/round-2.md"},
            {"document": "d/review-2/round-1.md"},
        ]
    }

    # Act
    reviews = iterate.reviews_of(state)

    # Assert
    assert reviews == [1, 2]


@pytest.mark.parametrize(
    ("subject", "expected"),
    [
        ("fixup! add f", "add f"),
        ("amend! add f", "add f"),
        ("squash! add f", "add f"),
        ("fixup! amend! squash! add f", "add f"),
        ("add f", "add f"),
    ],
    ids=["fixup", "amend", "squash", "stacked", "unprefixed"],
)
def test_strip_squash_prefixes_should_drop_every_leading_prefix(subject, expected):
    """Test the subject git's autosquash matches on is the one under every leading prefix.

    Given:
        A subject with one prefix, a stacked run of them, or none.
    When:
        strip_squash_prefixes is called.
    Then:
        It should return the subject with every leading prefix removed.
    """
    # Act
    stripped = iterate.strip_squash_prefixes(subject)

    # Assert
    assert stripped == expected


@settings(max_examples=150, deadline=None)
@given(
    prefixes=st.lists(st.sampled_from(iterate.SQUASH_PREFIXES), max_size=4),
    rest=st.text(alphabet="abc !fixupamendsq", max_size=20),
)
def test_strip_squash_prefixes_should_leave_a_suffix_that_starts_with_no_prefix(prefixes, rest):
    """Test the result is always a suffix of the subject and never starts with a prefix.

    Given:
        Any run of SQUASH_PREFIXES before any text over a prefix-like alphabet.
    When:
        strip_squash_prefixes is called.
    Then:
        The result should be a suffix of the subject and start with no
        entry of SQUASH_PREFIXES.
    """
    # Arrange
    subject = "".join(prefixes) + rest

    # Act
    stripped = iterate.strip_squash_prefixes(subject)

    # Assert
    assert subject.endswith(stripped)
    assert not stripped.startswith(iterate.SQUASH_PREFIXES)


@pytest.mark.parametrize(
    ("text", "hit"),
    [
        (".sdlc/reviews/issue-#40/review-1/round-1.md", True),
        (".sdlc/iterate/issue-#40/state.json", True),
        ("review-1/iterate.json", True),
        ("review-1/round-1.md", True),
        ("review-1/round-2.md", True),
        (".sdlc/reviews/issue-#<N>/", False),
        ("review-<#>/round-<k>.md", False),
        (".sdlc/reviews/issue-#41/", False),
        (".sdlc/iterate/issue-#400/", False),
        ("review-2/iterate.json", False),
    ],
)
def test_artifact_patterns_should_match_this_runs_literal_paths_only(residue_state, text, hit):
    """Test the patterns match the run's issue directories and review directory, and no template or other run.

    Given:
        A two-round run of review 1 for issue #40.
    When:
        artifact_patterns is called and each pattern searched in a path.
    Then:
        A pattern should match this run's literal paths, the review's ledger
        and round documents included, and none a template form, another
        issue's directory or another review's ledger.
    """
    # Act
    patterns = iterate.artifact_patterns(residue_state)

    # Assert
    assert any(re.search(p, text) for p in patterns) is hit


def test_residue_in_text_should_report_every_phrase_the_issue_names():
    """Test the issue's phrases and step 9.1's narration opener are each listed and reported.

    Given:
        The issue's six phrases and step 9.1's `now we`.
    When:
        Each is scanned on its own by residue_in_text.
    Then:
        Each should be in RESIDUE_PHRASES and reported as one phrase hit.
    """
    # Arrange
    phrases = ["per review", "per the review", "review round", "review finding", "fixed per", "as the reviewer", "now we"]

    # Act
    hits = {p: iterate.residue_in_text(p, {"rounds": [], "issue": 40}, ids=[]) for p in phrases}

    # Assert
    assert set(phrases) <= set(iterate.RESIDUE_PHRASES)
    assert {p: [h.kind for h in found] for p, found in hits.items()} == {p: ["phrase"] for p in phrases}


@pytest.mark.parametrize("phrase", iterate.RESIDUE_PHRASES)
def test_residue_in_text_should_report_each_phrase_whatever_its_case_and_spacing(phrase):
    """Test every listed phrase is a hit, case-insensitively and across runs of whitespace.

    Given:
        A run that issued no ids, and a text whose second line holds the
        phrase upper-cased with its spaces doubled.
    When:
        residue_in_text scans it.
    Then:
        It should report one phrase hit located body:2.
    """
    # Arrange
    text = "Nothing here.\n# " + phrase.upper().replace(" ", "  ") + " the bound\n"

    # Act
    hits = iterate.residue_in_text(text, {"rounds": [], "issue": 40}, ids=[])

    # Assert
    assert [(h.kind, h.where) for h in hits] == [("phrase", "body:2")]
    assert " ".join(hits[0].match.lower().split()) == phrase


@pytest.mark.parametrize("text", ["per reviewer", "superview round", "renow went", "unfixed per-se", "preview roundup"])
def test_residue_in_text_should_not_report_a_phrase_inside_a_longer_word(text):
    """Test a phrase is matched at word boundaries only.

    Given:
        A text in which a phrase's letters run into a longer word.
    When:
        residue_in_text scans it.
    Then:
        It should report nothing.
    """
    # Act & assert
    assert iterate.residue_in_text(text, {"rounds": [], "issue": 40}, ids=[]) == []


def test_chain_ids_should_collect_every_id_the_rounds_issued(residue_state):
    """Test the chain's ids come from every section a round document records ids in.

    Given:
        Round 1 with B1 and A1 open; round 2 with B3 open, B1 closed, A1
        rejected, B2 pending confirmation and I4 dispositioned.
    When:
        chain_ids is called.
    Then:
        It should return each id once, in order of first appearance.
    """
    # Act
    ids = iterate.chain_ids(residue_state)

    # Assert
    assert ids == ["B1", "A1", "B3", "B2", "I4"]


@pytest.mark.parametrize("missing", [True, False], ids=["missing", "malformed"])
def test_chain_ids_should_raise_for_a_round_that_cannot_be_read(tmp_path, missing):
    """Test an unreadable round stops the lint rather than dropping its ids.

    Given:
        A run whose round document is missing, or has a duplicate finding id
        (malformed).
    When:
        chain_ids is called.
    Then:
        It should raise ValueError naming the round document.
    """
    # Arrange
    if missing:
        state = {"issue": 40, "rounds": [{"document": str(tmp_path / "review-1/round-1.md")}]}
    else:
        state = _residue_state(tmp_path, ("review-1/round-1.md", _RESIDUE_ROUND_1.replace("### A1", "### B1")))

    # Act & assert
    with pytest.raises(ValueError, match="review-1/round-1.md cannot be read"):
        iterate.chain_ids(state)


def test_residue_in_text_should_report_only_this_chains_ids_at_word_boundaries(residue_state):
    """Test an id is a hit only when this run's chain issued it, and only as a whole word.

    Given:
        A chain that issued B1, A1, B3, B2 and I4, and lines naming B1,
        B9 (another chain's), B10, xB1 and I4.
    When:
        residue_in_text scans them.
    Then:
        It should report B1 and I4 only.
    """
    # Arrange
    text = "Fix B1.\nSee B9.\nAnd B10 and xB1.\n(I4)\n"

    # Act
    hits = iterate.residue_in_text(text, residue_state, kinds=("id",))

    # Assert
    assert [(h.match, h.where) for h in hits] == [("B1", "body:1"), ("I4", "body:4")]


@settings(max_examples=100, deadline=None)
@given(
    other=st.from_regex(r"[A-Z][0-9]{1,3}", fullmatch=True).filter(lambda i: i not in ("B1", "A1", "B3", "B2", "I4")),
    before=st.text(st.sampled_from("x_1 .-("), max_size=20),
    after=st.text(st.sampled_from("x_1 .-("), max_size=20),
)
def test_residue_in_text_should_never_report_an_id_the_chain_did_not_issue(other, before, after):
    """Test the id rule is confined to the chain's own ids, whatever surrounds another.

    Given:
        A chain that issued B1, A1, B3, B2 and I4, and any text around any
        other letter-and-digits id.
    When:
        residue_in_text scans it for ids.
    Then:
        It should report no hit, since no chain id stands at a word boundary
        in the text.
    """
    # Arrange
    ids = ["B1", "A1", "B3", "B2", "I4"]

    # Act
    hits = iterate.residue_in_text(before + other + after, {"rounds": [], "issue": 40}, kinds=("id",), ids=ids)

    # Assert
    assert hits == []


@pytest.mark.parametrize(
    "text",
    [
        "See .sdlc/reviews/issue-#40/ for the rounds.",
        "State lives in .sdlc/iterate/issue-#40/state.json.",
        "The ledger review-1/iterate.json says so.",
        "Per review-1/round-1.md.",
        "Per review-1/round-2.md.",
    ],
)
def test_residue_in_text_should_report_a_path_to_this_runs_artifacts(residue_state, text):
    """Test a path to this run's review, state, ledger or round documents is a hit.

    Given:
        A run of issue #40 that recorded rounds review-1/round-1.md and
        review-1/round-2.md.
    When:
        residue_in_text scans a line naming one of its artifacts.
    Then:
        It should report a path hit.
    """
    # Act
    hits = iterate.residue_in_text(text, residue_state, kinds=("path",))

    # Assert
    assert [h.kind for h in hits] == ["path"]


@pytest.mark.parametrize(
    "text",
    [
        "Rounds are written to .sdlc/reviews/issue-#<N>/review-<#>/round-<k>.md.",
        "Then review-<#>/round-<k>.md and review-<#>/iterate.json.",
        "Another issue: .sdlc/reviews/issue-#41/ and .sdlc/iterate/issue-#400/.",
        "Another review's ledger, review-2/iterate.json, and round review-2/round-1.md.",
        "A longer name: myreview-1/round-1.md, xreview-1/iterate.json, review-10/round-1.md",
    ],
)
def test_residue_in_text_should_not_report_a_template_or_another_runs_path(residue_state, text):
    """Test template forms and other runs' artifacts are not hits.

    Given:
        A run of issue #40 that recorded review 1's rounds 1 and 2.
    When:
        residue_in_text scans the convention's template forms, another
        issue's directories, another review's files and longer names.
    Then:
        It should report no path hit.
    """
    # Act
    hits = iterate.residue_in_text(text, residue_state, kinds=("path",))

    # Assert
    assert hits == []


def test_residue_in_text_should_apply_only_the_selected_rules(residue_state):
    """Test the PR body check applies the id and path rules and not the phrases.

    Given:
        A body naming a chain id, a run path and a listed phrase on its own lines.
    When:
        residue_in_text scans it with kinds ("id", "path").
    Then:
        It should report the id and the path, not the phrase, located by line.
    """
    # Arrange
    body = "Closes B1.\nSee .sdlc/reviews/issue-#40/.\nFixed per review.\n"

    # Act
    hits = iterate.residue_in_text(body, residue_state, kinds=("id", "path"))

    # Assert
    assert [(h.kind, h.where) for h in hits] == [("id", "body:1"), ("path", "body:2")]


def test_residue_in_text_should_find_nothing_in_a_rendered_per_round_block(residue_state):
    """Test the summary's rendered per-round block passes the PR-body check.

    Given:
        A run of issue #40 whose ledger counted a round after a control
        round and carries a noise floor measured by review-1/round-2.md.
    When:
        render_summary renders {{per_round}} and residue_in_text scans the
        result for ids and paths.
    Then:
        It should report no hit.
    """
    # Arrange
    entry = {
        "rounds": [{"loop_round": 1, "control": True}, {"loop_round": 2}],
        "noise_floor": {"document": ".sdlc/reviews/issue-#40/review-1/round-2.md"},
    }
    counts = dict.fromkeys(ledger.SUMMARY_TOKENS, 0) | {"per_round": "\n".join(ledger.round_lines([entry]))}

    # Act
    hits = iterate.residue_in_text(
        ledger.render_summary("{{per_round}}", counts), residue_state, kinds=("id", "path")
    )

    # Assert
    assert hits == []


def test_scrub_residue_should_replace_chain_ids_and_run_paths_and_keep_the_rest(residue_state):
    """Test a rationale loses the chain's ids and the run's paths and keeps everything else.

    Given:
        Text naming B1 and a round document of issue #40, beside B10 and xB1.
    When:
        scrub_residue is called with the run's state.
    Then:
        B10 and xB1 should survive, B1 and the run's path prefixes should be
        replaced, and the result should carry no id or path hit.
    """
    # Arrange
    text = "B1 fixed per .sdlc/reviews/issue-#40/review-1/round-1.md; B10 and xB1 kept"

    # Act
    result = iterate.scrub_residue(text, residue_state)

    # Assert
    assert result == "… fixed per …/…round-1.md; B10 and xB1 kept"
    assert not re.search(r"\bB1\b", result)
    assert ".sdlc/reviews/issue-#40" not in result
    assert iterate.residue_in_text(result, residue_state, kinds=("id", "path")) == []


def test_scrub_residue_should_leave_a_phrase_and_another_runs_path(residue_state):
    """Test only ids and this run's paths are scrubbed.

    Given:
        Text with a loop phrase, another issue's review path and another review's round path.
    When:
        scrub_residue is called.
    Then:
        It should return the text unchanged.
    """
    # Arrange
    text = "Fixed per review. See .sdlc/reviews/issue-#41/ and review-2/round-1.md."

    # Act & assert
    assert iterate.scrub_residue(text, residue_state) == text


def test_scrub_residue_should_use_the_ids_given():
    """Test the ids passed replace the chain's.

    Given:
        A state with no rounds and the ids [B1].
    When:
        scrub_residue is called on "B1 and A1".
    Then:
        B1 should be replaced and A1 kept.
    """
    # Act
    result = iterate.scrub_residue("B1 and A1", {"issue": 40, "rounds": []}, ids=["B1"])

    # Assert
    assert result == "… and A1"


_SCRUB_STATE = {"issue": 40, "rounds": [{"document": ".sdlc/reviews/issue-#40/review-1/round-1.md"}]}
_SCRUB_IDS = ["B1", "A1", "B3", "I4"]


@settings(max_examples=100, deadline=None)
@given(
    st.lists(
        st.one_of(
            st.sampled_from(
                [
                    *_SCRUB_IDS,
                    ".sdlc/reviews/issue-#40/",
                    ".sdlc/iterate/issue-#40/state.json",
                    "review-1/iterate.json",
                ]
            ),
            st.text(st.sampled_from("x_1 .-(/")),
        )
    ).map("".join)
)
def test_scrub_residue_should_leave_no_id_or_path_hit(text):
    """Test the scrubbed text always passes the lint's id and path checks.

    Given:
        Any text built from the chain's ids, the run's paths and filler.
    When:
        scrub_residue is called.
    Then:
        residue_in_text should find no id or path hit in the result.
    """
    # Act
    result = iterate.scrub_residue(text, _SCRUB_STATE, ids=_SCRUB_IDS)

    # Assert
    assert iterate.residue_in_text(result, _SCRUB_STATE, kinds=("id", "path"), ids=_SCRUB_IDS) == []


class TestResidueHit:
    def test_render_should_truncate_a_long_line(self):
        """Test a hit renders its location, kind, match and at most 120 characters of the line.

        Given:
            A hit on a short line and one on a 200-character line.
        When:
            Each is rendered.
        Then:
            The short line should be whole and the long one cut to 119
            characters and an ellipsis.
        """
        # Arrange
        short = iterate.ResidueHit("id", "B1", "src/app.py:3", "# fix B1")
        long = iterate.ResidueHit("phrase", "now we", "commit abc1234", "now we " + "x" * 193)

        # Act & assert
        assert short.render() == "src/app.py:3: id `B1` — # fix B1"
        assert long.render() == "commit abc1234: phrase `now we` — " + long.text[:119] + "…"


def test_render_residue_should_cap_the_list_and_count_the_rest():
    """Test the rendered report lists the first hits and counts the others.

    Given:
        Five hits.
    When:
        render_residue is called with a limit of 3, and with the default.
    Then:
        The first should list three and "… and 2 more"; the second all five.
    """
    # Arrange
    hits = [iterate.ResidueHit("id", "B1", f"a.py:{n}", "B1") for n in range(1, 6)]

    # Act
    capped = iterate.render_residue(hits, limit=3).splitlines()
    whole = iterate.render_residue(hits).splitlines()

    # Assert
    assert capped == [h.render() for h in hits[:3]] + ["… and 2 more"]
    assert whole == [h.render() for h in hits]


@settings(max_examples=150, deadline=None)
@given(count=st.integers(0, 60), limit=st.integers(1, 50))
def test_render_residue_should_list_at_most_the_limit_and_count_the_rest_for_any_hits(count, limit):
    """Test the report has one line per shown hit and one counting the rest, for any list and limit.

    Given:
        Any number of hits and any positive limit.
    When:
        render_residue is called.
    Then:
        It should list min(count, limit) hits in order, then, only when hits
        were left out, a line counting them.
    """
    # Arrange
    hits = [iterate.ResidueHit("id", "B1", f"a.py:{n}", "B1") for n in range(1, count + 1)]

    # Act
    lines = iterate.render_residue(hits, limit=limit).splitlines()

    # Assert
    shown = min(count, limit)
    assert lines[:shown] == [h.render() for h in hits[:shown]]
    assert lines[shown:] == ([f"… and {count - limit} more"] if count > limit else [])


@settings(max_examples=150, deadline=None)
@given(
    phrase=st.sampled_from(iterate.RESIDUE_PHRASES),
    upper=st.lists(st.booleans(), min_size=20, max_size=20),
    space=st.text(st.sampled_from(" \t"), min_size=1, max_size=3),
    before=st.text(st.sampled_from(" .,;:(-\n"), max_size=3),
    after=st.text(st.sampled_from(" .,;:)-\n"), max_size=3),
)
def test_residue_in_text_should_report_a_phrase_in_any_case_spacing_and_surroundings(phrase, upper, space, before, after):
    """Test a listed phrase is a hit whatever its casing, its whitespace runs and the non-word characters around it.

    Given:
        Any listed phrase, cased letter by letter at random, its spaces
        replaced by any run of spaces and tabs, between any non-word characters.
    When:
        residue_in_text scans it.
    Then:
        It should report exactly one phrase hit.
    """
    # Arrange
    cased = "".join(c.upper() if u else c for c, u in zip(phrase, upper + [False] * len(phrase)))
    text = before + cased.replace(" ", space) + after

    # Act
    hits = iterate.residue_in_text(text, {"rounds": [], "issue": 40}, ids=[])

    # Assert
    assert [h.kind for h in hits] == ["phrase"]


@settings(max_examples=150, deadline=None)
@given(
    chain_id=st.sampled_from(["B1", "A1", "B3", "B2", "I4"]),
    before=st.sampled_from(["", " ", "(", ".", "-", "`"]),
    after=st.sampled_from(["", " ", ")", ".", ",", "`"]),
    glue=st.sampled_from(["x", "_", "1", "é"]),
    glued_before=st.booleans(),
)
def test_residue_in_text_should_report_a_chain_id_only_when_no_word_character_touches_it(
    chain_id, before, after, glue, glued_before
):
    """Test a chain id between non-word characters is always a hit, and one glued to a word character never is.

    Given:
        A chain that issued B1, A1, B3, B2 and I4, any of its ids, and any
        non-word characters, or a word character glued to one side.
    When:
        residue_in_text scans the id alone in its surroundings, and glued.
    Then:
        The free id should be one id hit and the glued id no hit.
    """
    # Arrange
    ids = ["B1", "A1", "B3", "B2", "I4"]
    glued = glue + chain_id + after if glued_before else before + chain_id + glue

    # Act
    free = iterate.residue_in_text(before + chain_id + after, {"rounds": [], "issue": 40}, kinds=("id",), ids=ids)
    stuck = iterate.residue_in_text(glued, {"rounds": [], "issue": 40}, kinds=("id",), ids=ids)

    # Assert
    assert [h.match for h in free] == [chain_id]
    assert stuck == []
