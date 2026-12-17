"""Run the sdlc_iterate tools against a real git repository.

The freeze, the remediation check, the round tool's sweep and the
confirmation they feed all read commits, so these tests drive the MCP tool
functions over a throwaway repository in the test's working directory.
"""

import re
import subprocess

import pytest

from sdlc import pr_state
from sdlc.pr_state import GhUnavailable
from sdlc.server import (
    sdlc_iterate,
    sdlc_iterate_check,
    sdlc_iterate_freeze,
    sdlc_iterate_gate,
    sdlc_iterate_record,
    sdlc_iterate_round,
    sdlc_review,
)
from server_helpers import (
    current_repo,
    edit_state,
    load_state,
    patch_resolve_repo,
    write_round,
)
from skill_text import GIT_ENV

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _isolated_review_config(monkeypatch, tmp_path):
    """Run every test from an empty directory carrying no review documents or config."""
    monkeypatch.delenv("SDLC_CONFIG", raising=False)
    monkeypatch.chdir(tmp_path)


@pytest.fixture(autouse=True)
def _stub_gh_unavailable(monkeypatch):
    """Default resolve_repo to GhUnavailable so no test reaches the real gh."""

    def raise_unavailable():
        raise GhUnavailable("gh stubbed unavailable in tests")

    monkeypatch.setattr(pr_state, "resolve_repo", raise_unavailable)


def _git(cwd, *args):
    result = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


@pytest.fixture
def git_repo(tmp_path, monkeypatch):
    """The test's working directory as a git repository with one commit.

    It holds a source file, a test file and a user config, so the frozen
    judge has a config and a test to hash.
    """
    for key, value in GIT_ENV.items():
        monkeypatch.setenv(key, value)
    _git(tmp_path, "init", "-b", "main")
    (tmp_path / "src").mkdir()
    (tmp_path / "src/app.py").write_text("def run():\n    return 1\n")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_app.py").write_text("def test_run():\n    assert True is True\n")
    (tmp_path / ".sdlc").mkdir()
    (tmp_path / ".sdlc/config.json").write_text("{}\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-m", "Initial")
    return tmp_path


@pytest.mark.asyncio
async def test_sdlc_iterate_should_report_frozen_input_drift_on_resume(git_repo):
    """Test a resume names a frozen input the user changed while stopped.

    Given:
        A frozen run, escalated, whose user config was then edited.
    When:
        sdlc_iterate is called with resume=True.
    Then:
        It should report the drifted config and say to refreeze.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])
    await sdlc_iterate_freeze(40)
    await sdlc_iterate_record(40, event="escalate", reason="scope", resume_step="remediate")
    (git_repo / ".sdlc/config.json").write_text('{"guide-map": {}}\n')

    # Act
    result = await sdlc_iterate(40, resume=True)

    # Assert
    assert "Frozen-input drift: .sdlc/config.json" in result
    assert "refreeze=True" in result


@pytest.mark.asyncio
async def test_sdlc_iterate_freeze_should_freeze_once(git_repo):
    """Test round 1 freezes the config and tests, and only once.

    Given:
        A gated run in a repository with a user config and one test, and gh
        unavailable.
    When:
        sdlc_iterate_freeze is called twice.
    Then:
        The first call should freeze the config and the test, saying the
        criteria were not frozen; the second should refuse.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])

    # Act
    first = await sdlc_iterate_freeze(40)
    second = await sdlc_iterate_freeze(40)

    # Assert
    frozen = load_state()["frozen"]
    assert first.startswith(f"Frozen at {_git(git_repo, 'rev-parse', 'HEAD')}")
    assert "NOT frozen (gh unavailable)" in first
    assert ".sdlc/config.json" in frozen["files"]
    assert list(frozen["tests"]) == ["tests/test_app.py::test_run"]
    assert frozen["criteria"] is None
    assert second.startswith("Already frozen")


@pytest.mark.asyncio
async def test_sdlc_iterate_freeze_should_hash_the_criteria_when_gh_answers(
    git_repo, monkeypatch
):
    """Test the acceptance criteria are frozen when the issue can be fetched.

    Given:
        A gated run and gh returning an issue body with an Expected Outcome.
    When:
        sdlc_iterate_freeze is called.
    Then:
        It should report the criteria hashed and store a hash.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])
    patch_resolve_repo(monkeypatch, current_repo())
    real_run = subprocess.run

    def fake_run(cmd, *args, **kwargs):
        if cmd[0] == "gh":
            return subprocess.CompletedProcess(
                cmd, 0, stdout="## Expected Outcome\n\n- Works.\n", stderr=""
            )
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake_run)

    # Act
    result = await sdlc_iterate_freeze(40)

    # Assert
    assert "acceptance criteria hashed" in result
    assert load_state()["frozen"]["criteria"] is not None


@pytest.mark.asyncio
async def test_sdlc_iterate_freeze_should_replace_the_manifest_on_refreeze(git_repo):
    """Test a resume can re-freeze after the user changed a frozen input.

    Given:
        A frozen run whose config was then edited and committed.
    When:
        sdlc_iterate_freeze is called with refreeze=True.
    Then:
        It should store the new HEAD and record a refreeze event.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])
    await sdlc_iterate_freeze(40)
    (git_repo / ".sdlc/config.json").write_text('{"guide-map": {}}\n')
    _git(git_repo, "commit", "-am", "Tighten config")

    # Act
    await sdlc_iterate_freeze(40, refreeze=True)

    # Assert
    state = load_state()
    assert state["frozen"]["rev"] == _git(git_repo, "rev-parse", "HEAD")
    assert state["history"][-1]["event"] == "refreeze"


@pytest.mark.asyncio
async def test_sdlc_iterate_check_should_pass_an_in_scope_remediation(git_repo):
    """Test a clean remediation commit passes and leaves the run running.

    Given:
        A frozen run approving src/** and a commit editing src/app.py.
    When:
        sdlc_iterate_check is called.
    Then:
        It should return PASS.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])
    await sdlc_iterate_freeze(40)
    (git_repo / "src/app.py").write_text("def run():\n    return 2\n")
    _git(git_repo, "commit", "-am", "fixup! x")

    # Act
    result = await sdlc_iterate_check(40)

    # Assert
    assert result.startswith("PASS")
    assert load_state()["status"] == "running"


@pytest.mark.asyncio
async def test_sdlc_iterate_check_should_escalate_and_record_a_violation(git_repo):
    """Test a tripped check ends the run resumably at that commit.

    Given:
        A frozen run approving src/** and a commit editing the frozen config.
    When:
        sdlc_iterate_check is called with the commit's sha.
    Then:
        It should return ESCALATE naming both checks, and save the run
        escalated with resume step remediation-check <sha>.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])
    await sdlc_iterate_freeze(40)
    (git_repo / ".sdlc/config.json").write_text('{"guide-map": {}}\n')
    _git(git_repo, "commit", "-am", "fixup! x")
    sha = _git(git_repo, "rev-parse", "HEAD")

    # Act
    result = await sdlc_iterate_check(40, sha)

    # Assert
    state = load_state()
    assert result.startswith("ESCALATE (frozen-judge+scope)")
    assert "frozen-input" in result
    assert "outside-approved-set" in result
    assert state["status"] == "escalated"
    assert state["escalation"]["resume_step"] == f"remediation-check {sha}"


@pytest.mark.asyncio
async def test_sdlc_iterate_check_should_record_the_checked_commit(git_repo):
    """Test a passing check records the commit so the round does not recheck it.

    Given:
        A frozen run and an in-scope remediation commit.
    When:
        sdlc_iterate_check is called with HEAD.
    Then:
        It should pass and record the commit's full sha as checked.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])
    await sdlc_iterate_freeze(40)
    (git_repo / "src/app.py").write_text("def run():\n    return 2\n")
    _git(git_repo, "commit", "-am", "fixup! x")

    # Act
    result = await sdlc_iterate_check(40)

    # Assert
    assert result.startswith("PASS")
    assert load_state()["checked"] == [_git(git_repo, "rev-parse", "HEAD")]


@pytest.mark.asyncio
async def test_sdlc_iterate_check_should_record_an_escalation_when_the_check_cannot_run(git_repo):
    """Test a check that cannot run leaves a resumable escalation.

    Given:
        A frozen run and a commit name that does not exist.
    When:
        sdlc_iterate_check is called with it.
    Then:
        It should return ESCALATE (check-failed) and save the run escalated
        with resume step remediation-check <name>.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])
    await sdlc_iterate_freeze(40)

    # Act
    result = await sdlc_iterate_check(40, "no-such-commit")

    # Assert
    state = load_state()
    assert result.startswith("ESCALATE (check-failed)")
    assert state["status"] == "escalated"
    assert state["escalation"]["reason"] == "check-failed"
    assert state["escalation"]["resume_step"] == "remediation-check no-such-commit"


@pytest.mark.asyncio
async def test_sdlc_iterate_round_should_escalate_on_an_unchecked_commit_that_trips(git_repo):
    """Test the round checks a remediation the agent never passed to the check tool.

    Given:
        A frozen run approving src/**, a commit editing the frozen config that
        was never checked, and a written round.
    When:
        sdlc_iterate_round is called.
    Then:
        It should return ESCALATE for that commit, save the run escalated and
        not fold the round in.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])
    await sdlc_iterate_freeze(40)
    (git_repo / ".sdlc/config.json").write_text('{"guide-map": {}}\n')
    _git(git_repo, "commit", "-am", "fixup! x")
    sha = _git(git_repo, "rev-parse", "HEAD")
    document = write_round(git_repo, round=2)

    # Act
    result = await sdlc_iterate_round(40, document)

    # Assert
    state = load_state()
    assert result.startswith("ESCALATE")
    assert sha in result
    assert state["status"] == "escalated"
    assert state["escalation"]["resume_step"] == f"remediation-check {sha}"
    assert state["rounds"] == []


@pytest.mark.asyncio
async def test_sdlc_iterate_round_should_not_recheck_a_checked_commit(git_repo):
    """Test a commit already checked is not checked again by the round.

    Given:
        A frozen run and a remediation commit that sdlc_iterate_check
        passed, after which the approved file set was narrowed so that a
        recheck of that commit would trip the scope check.
    When:
        sdlc_iterate_round is called.
    Then:
        It should fold the round in rather than escalate.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])
    await sdlc_iterate_freeze(40)
    (git_repo / "src/app.py").write_text("def run():\n    return 2\n")
    _git(git_repo, "commit", "-am", "fixup! x")
    await sdlc_iterate_check(40)
    edit_state(approved_files=["docs/**"])

    # Act
    result = await sdlc_iterate_round(40, write_round(git_repo, round=2))

    # Assert
    assert result.splitlines()[0].startswith("continue — next: step 7")
    assert len(load_state()["rounds"]) == 1


@pytest.mark.asyncio
async def test_sdlc_iterate_round_should_list_removals_to_confirm(git_repo, monkeypatch):
    """Test a gating finding that vanished without a pin goes to the confirmation.

    Given:
        A gated run, a round 1 with blocking B1 (unrecorded basis), and a
        round 2 with nothing open and no ledger entry for it.
    When:
        sdlc_iterate_round is called for round 2.
    Then:
        It should answer confirm, naming step 8 as the next step, and name
        B1 as re-tiered.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])
    await sdlc_iterate_round(40, write_round(git_repo, round=1))
    await sdlc_iterate_freeze(40)

    # Act
    result = await sdlc_iterate_round(40, write_round(git_repo, round=2, blocking=False))

    # Assert
    first, *rest = result.splitlines()
    assert first.startswith("confirm — next: step 8:")
    assert rest == ["Confirm: `B1` — re-tiered (removal)"]


@pytest.mark.asyncio
async def test_sdlc_iterate_record_should_leave_the_run_running_on_a_full_confirmation(
    git_repo, monkeypatch
):
    """Test the batched confirmation answers clean but only finish ends the run.

    Given:
        A frozen run awaiting confirmation of B1.
    When:
        A confirm event confirms B1, then a clean finish event is recorded.
    Then:
        The confirmation should answer clean and leave the run running, and
        the finish should end it clean.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])
    await sdlc_iterate_round(40, write_round(git_repo, round=1))
    await sdlc_iterate_freeze(40)
    await sdlc_iterate_round(40, write_round(git_repo, round=2, blocking=False))

    # Act
    confirmed = await sdlc_iterate_record(40, event="confirm", confirmed=["B1"])
    after_confirm = load_state()
    finished = await sdlc_iterate_record(40, event="finish", condition="clean")

    # Assert
    assert confirmed == "clean"
    assert after_confirm["status"] == "running"
    assert after_confirm["ended"] is None
    assert finished == "finished"
    assert load_state()["ended"]["condition"] == "clean"


@pytest.mark.asyncio
async def test_sdlc_iterate_record_should_refuse_a_clean_finish_with_a_removal_outstanding(git_repo, monkeypatch):
    """Test a clean finish cannot skip the batched confirmation.

    Given:
        A run whose last round closed the gated B1, so B1 awaits confirmation.
    When:
        A finish event is recorded with condition clean.
    Then:
        It should refuse, naming B1, and leave the run running.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])
    await sdlc_iterate_round(40, write_round(git_repo, round=1))
    await sdlc_iterate_freeze(40)
    await sdlc_iterate_round(40, write_round(git_repo, round=2, blocking=False))

    # Act
    result = await sdlc_iterate_record(40, event="finish", condition="clean")

    # Assert
    assert result.startswith("Event not recorded")
    assert "`B1`" in result
    assert load_state()["status"] == "running"


@pytest.mark.asyncio
async def test_sdlc_iterate_record_should_refuse_an_incomplete_confirmation(git_repo, monkeypatch):
    """Test a confirm event that answers nothing does not end the run.

    Given:
        A run awaiting confirmation of B1.
    When:
        A confirm event is recorded with no answers.
    Then:
        It should refuse, naming B1, and leave the run running with B1
        still awaiting confirmation.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])
    await sdlc_iterate_round(40, write_round(git_repo, round=1))
    await sdlc_iterate_freeze(40)
    await sdlc_iterate_round(40, write_round(git_repo, round=2, blocking=False))

    # Act
    result = await sdlc_iterate_record(40, event="confirm")

    # Assert
    state = load_state()
    assert result.startswith("Event not recorded")
    assert "`B1`" in result
    assert state["status"] == "running"
    assert [c["id"] for c in state["to_confirm"]] == ["B1"]


@pytest.mark.asyncio
async def test_sdlc_iterate_check_should_not_pass_before_the_freeze(git_repo):
    """Test the check never reports PASS without the round-1 manifest.

    Given:
        A gated run with no manifest and an in-scope remediation commit.
    When:
        sdlc_iterate_check is called.
    Then:
        It should escalate as a check that could not run, not print PASS.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])
    (git_repo / "src/app.py").write_text("def run():\n    return 2\n")
    _git(git_repo, "commit", "-am", "fixup! x")

    # Act
    result = await sdlc_iterate_check(40)

    # Assert
    assert not result.startswith("PASS")
    assert result.startswith("ESCALATE (check-failed)")
    assert "not frozen" in result
    assert load_state()["status"] == "escalated"


@pytest.mark.asyncio
async def test_sdlc_review_should_carry_the_confirmation_answers_into_the_next_iterate_round(
    git_repo, monkeypatch
):
    """Test the round after a declined confirmation receives the answers from the state.

    Given:
        A frozen run whose confirm round's removal B1 the user declined.
    When:
        sdlc_review is called with verify=1 and iterate=True for the PR.
    Then:
        It should carry a `Confirmation answers:` line naming B1 as declined
        and nothing confirmed.
    """
    # Arrange
    monkeypatch.setattr(pr_state, "closing_issue", lambda pr_number: 40)
    await sdlc_iterate_gate(40, approved_files=["src/**"])
    await sdlc_iterate_round(40, write_round(git_repo, round=1))
    await sdlc_iterate_freeze(40)
    await sdlc_iterate_round(40, write_round(git_repo, round=2, blocking=False))
    await sdlc_iterate_record(40, event="confirm", declined=["B1"])

    # Act
    result = await sdlc_review(pr_number=45, verify=1, iterate=True)

    # Assert
    assert re.search(
        r"^Confirmation answers: confirmed none; declined `B1`$", result, re.MULTILINE
    )

