"""Run the sdlc_iterate tools against a real git repository.

The freeze, the remediation check, the round tool's sweep and the
confirmation they feed all read commits, so these tests drive the MCP tool
functions over a throwaway repository in the test's working directory.
"""

import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

import pytest

from sdlc import pr_state, server
from sdlc.pr_state import GhUnavailable
from sdlc.server import Refusal
from sdlc.server import (
    sdlc_implement,
    sdlc_iterate,
    sdlc_iterate_check,
    sdlc_iterate_churn,
    sdlc_iterate_freeze,
    sdlc_iterate_gate,
    sdlc_iterate_lint,
    sdlc_iterate_origin,
    sdlc_iterate_record,
    sdlc_iterate_revert,
    sdlc_iterate_round,
    sdlc_review,
    sdlc_review_consolidate,
    sdlc_review_register,
)
from server_helpers import (
    STATE,
    current_repo,
    edit_state,
    load_state,
    patch_resolve_repo,
    write_round,
)
from skill_text import GIT_ENV

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _isolated_review_config(monkeypatch, mocker, tmp_path):
    """Run every test from an empty directory carrying no review documents or config."""
    mocker.patch.dict(os.environ)
    os.environ.pop("SDLC_CONFIG", None)
    monkeypatch.chdir(tmp_path)


@pytest.fixture(autouse=True)
def _stub_gh_unavailable(mocker):
    """Default resolve_repo to GhUnavailable so no test reaches the real gh."""

    def raise_unavailable():
        raise GhUnavailable("gh stubbed unavailable in tests")

    mocker.patch.object(pr_state, "resolve_repo", raise_unavailable)


def _git(cwd, *args):
    result = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


@pytest.fixture
def git_repo(tmp_path, mocker):
    """The test's working directory as a git repository with one commit.

    It holds a source file, a test file and a user config, so the frozen
    judge has a config and a test to hash.
    """
    mocker.patch.dict(os.environ, GIT_ENV)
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
    git_repo, mocker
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
    patch_resolve_repo(mocker, current_repo())
    real_run = subprocess.run

    def fake_run(cmd, *args, **kwargs):
        if cmd[0] == "gh":
            return subprocess.CompletedProcess(
                cmd, 0, stdout="## Expected Outcome\n\n- Works.\n", stderr=""
            )
        return real_run(cmd, *args, **kwargs)

    mocker.patch.object(subprocess, "run", fake_run)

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
async def test_sdlc_iterate_round_should_list_removals_to_confirm(git_repo):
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
async def test_sdlc_iterate_record_should_leave_the_run_running_on_a_full_confirmation(git_repo):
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
    await sdlc_iterate_record(40, event="finalize", base=_git(git_repo, "rev-parse", "HEAD"))
    finished = await sdlc_iterate_record(40, event="finish", condition="clean")

    # Assert
    assert confirmed == "clean"
    assert after_confirm["status"] == "running"
    assert after_confirm["ended"] is None
    assert finished == "finished"
    assert load_state()["ended"]["condition"] == "clean"


@pytest.mark.asyncio
async def test_sdlc_iterate_record_should_refuse_a_clean_finish_with_a_removal_outstanding(git_repo):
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
async def test_sdlc_iterate_record_should_refuse_an_incomplete_confirmation(git_repo):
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
        It should refuse as `not-frozen`, naming the freeze then the check
        as the next calls, and leave the run running: an out-of-order call
        is corrected and retried, not escalated.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])
    (git_repo / "src/app.py").write_text("def run():\n    return 2\n")
    _git(git_repo, "commit", "-am", "fixup! x")

    # Act
    with pytest.raises(Refusal) as refused:
        await sdlc_iterate_check(40)

    # Assert
    assert refused.value.code == "not-frozen"
    assert refused.value.next_call == "sdlc_iterate_freeze(40), then sdlc_iterate_check(40, 'HEAD')"
    assert load_state()["status"] == "running"


def _fake_gh(mocker, pr_number=45, issue_number=40):
    """Answer the gh queries that resolve PR ``pr_number`` and the issue it closes.

    The repository resolves as the current one (the file's convention, as
    the freeze tests do); the PR-classification and closing-issue queries are
    answered at ``subprocess.run``; any other gh command fails as gh would
    without a remote, and every other command runs for real.
    """
    patch_resolve_repo(mocker, current_repo())
    real_run = subprocess.run
    answers = {
        ("pr", "view"): {"number": pr_number, "headRefName": "branch", "url": f"https://github.com/conradbzura/sdlc/pull/{pr_number}"},
        ("api", "graphql"): {"data": {"repository": {"pullRequest": {"closingIssuesReferences": {"nodes": [{"number": issue_number}]}}}}},
    }

    def fake_run(cmd, *args, **kwargs):
        if isinstance(cmd, list) and cmd[:1] == ["gh"]:
            answer = answers.get(tuple(cmd[1:3]))
            if answer is None or (cmd[1:3] == ["pr", "view"] and str(pr_number) not in cmd):
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="no remote")
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(answer), stderr="")
        return real_run(cmd, *args, **kwargs)

    mocker.patch.object(subprocess, "run", fake_run)


async def _iterate_verify_round():
    """Dispatch PR 45's next iterate re-review, register a reviewer per role, and consolidate it."""
    dispatch = await sdlc_review(pr_number=45, verify=1, iterate=True)
    token = re.search(r"^Round token: (\w+)$", dispatch, re.M).group(1)
    roles = re.search(r"^Roles: (.+)$", dispatch, re.M).group(1).split(", ")
    await sdlc_review_register(token, [{"role": role, "reviewer": f"{role}-1"} for role in roles])
    return dispatch, await sdlc_review_consolidate(token)


@pytest.mark.asyncio
async def test_sdlc_review_consolidate_should_carry_the_confirmation_answers_into_the_next_iterate_round(
    git_repo, mocker
):
    """Test the round after a declined confirmation receives the answers from the state.

    Given:
        A frozen run whose confirm round's removal B1 the user declined.
    When:
        The next iterate round of the PR is dispatched and
        sdlc_review_consolidate is called with its token.
    Then:
        The consolidate return, where step 8 applies them, should carry a
        `Confirmation answers:` line naming B1 as declined and nothing
        confirmed; the dispatch should not.
    """
    # Arrange
    _fake_gh(mocker)
    await sdlc_iterate_gate(40, approved_files=["src/**"])
    await sdlc_iterate_round(40, write_round(git_repo, round=1))
    await sdlc_iterate_freeze(40)
    await sdlc_iterate_round(40, write_round(git_repo, round=2, blocking=False))
    await sdlc_iterate_record(40, event="confirm", declined=["B1"])

    # Act
    dispatch, result = await _iterate_verify_round()

    # Assert
    assert re.search(
        r"^Confirmation answers: confirmed none; declined `B1`$", result, re.MULTILINE
    )
    assert not re.search(r"^Confirmation answers:", dispatch, re.MULTILINE)



# ---------------------------------------------------------------------------
# Attribution, reverts, churn and the ledger
# ---------------------------------------------------------------------------

LEDGER = Path(".sdlc/reviews/issue-#40/review-1/iterate.json")

# Exit 1 when the defect holds: src/app.py returns 99.
_ARTIFACT = "if grep -q 'return 99' src/app.py; then exit 1; fi"


def _finding_md(finding_id, *, reference="`src/app.py:2`", basis="defect — `pytest` — 1 failed", origin=None):
    tier = "BLOCKING" if finding_id.startswith("B") else None
    heading = f"### {finding_id} — Finding {finding_id}" + (f" **({tier})**" if tier else "") + " — general-purpose\n"
    origin_line = f"**Origin:** {origin}\n" if origin else ""
    issue = "**Issue:** Wrong.\n\n" if tier else "Wrong.\n\n"
    return (
        f"{heading}**Reference:** {reference}\n**Basis:** {basis}\n{origin_line}\n{issue}"
        "**Remediation:**\n- [x] Fix it.\n\n"
    )


def _write_attributed_round(root, round, *findings, head=None):
    """Write round ``round`` of review 1 for issue #40 and its metadata; return its relative path."""
    blocking = "".join(_finding_md(f[0], **f[1]) for f in findings if f[0].startswith("B"))
    advisory = "".join(_finding_md(f[0], **f[1]) for f in findings if f[0].startswith("A"))
    directory = root / ".sdlc/reviews/issue-#40/review-1"
    directory.mkdir(parents=True, exist_ok=True)
    name = f"round-{round}.md"
    (directory / name).write_text(
        "# Review\n\nComposition: `2` reviewer(s) per role across role(s) `general-purpose`.\n\n"
        f"## Tier 1 — Blocking\n\n{blocking}## Tier 2 — Advisory\n\n{advisory}"
        "## Cross-cutting decisions\n\nNone.\n"
    )
    head = head or _git(root, "rev-parse", "HEAD")
    (directory / name.replace(".md", ".meta.json")).write_text(json.dumps({"head": head}))
    return str((directory / name).relative_to(root))


@pytest.fixture
def scratch(tmp_path_factory, mocker):
    """Throwaway trees go outside the repository, so they never dirty it."""
    directory = tmp_path_factory.mktemp("trees")
    mocker.patch.object(tempfile, "tempdir", str(directory))
    return directory


async def _frozen_after_round_1(root, *findings, control_round=False):
    """Gate, record round 1 with ``findings`` and freeze; return the round's path."""
    await sdlc_iterate_gate(40, approved_files=["src/**"], control_round=control_round)
    path = _write_attributed_round(root, 1, *findings)
    await sdlc_iterate_round(40, path)
    await sdlc_iterate_freeze(40)
    return path


def _block_ledger():
    """Put a directory where the ledger file goes, so every real write of it raises OSError."""
    LEDGER.unlink(missing_ok=True)
    LEDGER.mkdir(parents=True)


def _remediate(root, content, finding="B1", subject="fixup! Initial"):
    (root / "src/app.py").write_text(content)
    _git(root, "commit", "-am", f"{subject}\n\nRemediates: {finding}")
    return _git(root, "rev-parse", "HEAD")


@pytest.mark.asyncio
async def test_sdlc_iterate_round_should_write_the_reviews_ledger(git_repo):
    """Test every recorded round rebuilds the review's ledger.

    Given:
        A gated run.
    When:
        sdlc_iterate_round records round 1.
    Then:
        review-1/iterate.json should exist, stamped, with round 1 as its baseline.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])
    path = _write_attributed_round(git_repo, 1, ("B1", {"origin": "baseline"}))

    # Act
    await sdlc_iterate_round(40, path)

    # Assert
    data = json.loads(LEDGER.read_text())
    assert data["schema"] == 9 and data["producer"].startswith("sdlc ")
    assert data["baseline"]["findings"] == ["B1"]
    assert data["baseline"]["reviewers_per_role"] == 2
    assert data["baseline"]["under_powered"] is False
    assert [r["head"] for r in data["rounds"]] == [_git(git_repo, "rev-parse", "HEAD")]
    assert data["resume"]["status"] == "running"


@pytest.mark.asyncio
async def test_sdlc_iterate_round_should_write_the_rounds_models_into_the_ledger(git_repo):
    """Test the ledger a real round rebuilds carries its models and the gate's.

    Given:
        A run gated with the reviewer sonnet and the agent's model opus, and
        a round-1 document in a real repository naming `general-purpose` on
        sonnet.
    When:
        sdlc_iterate_round records it.
    Then:
        review-1/iterate.json should record round 1's reviewers sonnet, the
        consolidator opus from the gate, no remediator, a note that with no
        recorded session the reviewers were not checked, and the gate's
        model settings.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"], models={"reviewer": "sonnet"}, model="opus")
    path = _write_attributed_round(git_repo, 1, ("B1", {"origin": "baseline"}))
    document = git_repo / path
    document.write_text(document.read_text().replace("`general-purpose`.", "`general-purpose` on sonnet (2 total)."))

    # Act
    await sdlc_iterate_round(40, path)

    # Assert
    data = json.loads(LEDGER.read_text())
    assert data["model_settings"] == {"reviewer": "sonnet", "remediator": "inherit"}
    assert data["rounds"][0]["models"] == {
        "reviewers": {"general-purpose": "sonnet"},
        "consolidator": "opus",
        "remediator": None,
        "source": "gate",
        "notes": [
            "reviewer models not checked against the transcripts: no Claude Code session is recorded for the run"
        ],
    }


@pytest.mark.asyncio
async def test_sdlc_iterate_check_should_record_the_finding_to_sha_map(git_repo):
    """Test a passing remediation is mapped to its findings when it is checked.

    Given:
        A frozen run after round 1 and a remediation commit naming B1.
    When:
        sdlc_iterate_check passes it.
    Then:
        The ledger's recorded commits should map its sha to B1.
    """
    # Arrange
    await _frozen_after_round_1(git_repo, ("B1", {}))
    sha = _remediate(git_repo, "def run():\n    return 2\n")

    # Act
    result = await sdlc_iterate_check(40, sha)

    # Assert
    commits = json.loads(LEDGER.read_text())["recorded"]["commits"]
    assert result.startswith("PASS")
    assert [(c["sha"], c["findings"], c["round"]) for c in commits] == [(sha, ["B1"], 1)]


@pytest.mark.asyncio
async def test_sdlc_iterate_check_should_save_the_check_when_the_commit_map_cannot_be_written(git_repo):
    """Test an unwritable commit map is reported without losing the check.

    Given:
        A frozen run after round 1, a remediation of B1, and a directory at
        the ledger's path, so writing it raises OSError.
    When:
        sdlc_iterate_check passes it.
    Then:
        It should answer PASS with a Note:, and the state should record the
        commit as checked.
    """
    # Arrange
    await _frozen_after_round_1(git_repo, ("B1", {}))
    sha = _remediate(git_repo, "def run():\n    return 2\n")
    _block_ledger()

    # Act
    result = await sdlc_iterate_check(40, sha)

    # Assert
    assert result.startswith("PASS")
    assert "Note: the iterate ledger's commit map was not written: " in result
    assert sha in load_state()["checked"]


@pytest.mark.asyncio
async def test_sdlc_iterate_record_should_report_a_hypothesis_it_cannot_write(git_repo):
    """Test a hypothesis that cannot be written is the event failing.

    Given:
        Round 1 recorded and a directory at the ledger's path, so writing it
        raises OSError.
    When:
        sdlc_iterate_record records a hypothesis.
    Then:
        It should answer Event not recorded: with the error.
    """
    # Arrange
    await _frozen_after_round_1(git_repo, ("B1", {}))
    _block_ledger()

    # Act
    result = await sdlc_iterate_record(40, event="hypothesis", finding="B1", hypothesis="Return 2.")

    # Assert
    assert result.startswith("Event not recorded: ")
    assert LEDGER.is_dir()


@pytest.mark.asyncio
async def test_sdlc_iterate_gate_should_append_the_note_when_the_ledger_cannot_be_written(git_repo):
    """Test a ledger failure at the gate is reported, not silent.

    Given:
        A gated run with round 1 recorded, and a directory at the ledger's
        path, so writing it raises OSError.
    When:
        sdlc_iterate_gate amends the run.
    Then:
        It should answer Gate recorded with the ledger Note:.
    """
    # Arrange
    await _frozen_after_round_1(git_repo, ("B1", {}))
    _block_ledger()

    # Act
    result = await sdlc_iterate_gate(40, push="never")

    # Assert
    assert result.startswith("Gate recorded")
    assert "\nNote: the iterate ledger was not written: " in result


@pytest.mark.asyncio
async def test_sdlc_iterate_gate_should_keep_the_state_and_return_a_note_when_the_ledger_cannot_be_serialised(
    git_repo, mocker
):
    """Test a ledger that cannot be serialised leaves the gate's state saved.

    Given:
        A gated run with round 1 recorded, and JSON serialisation raising
        TypeError for the ledger alone.
    When:
        sdlc_iterate_gate amends the push policy.
    Then:
        It should answer Gate recorded with the ledger Note:, and the saved
        state should carry the new push policy.
    """
    # Arrange
    await _frozen_after_round_1(git_repo, ("B1", {}))
    real_dumps = json.dumps

    def dumps(data, **kwargs):
        if isinstance(data, dict) and "baseline" in data:
            raise TypeError("Object of type object is not JSON serializable")
        return real_dumps(data, **kwargs)

    mocker.patch.object(json, "dumps", dumps)

    # Act
    result = await sdlc_iterate_gate(40, push="each-round")

    # Assert
    assert result.startswith("Gate recorded")
    assert result.endswith(
        "Note: the iterate ledger was not written: Object of type object is not JSON serializable"
    )
    assert load_state()["push"] == "each-round"


@pytest.mark.asyncio
async def test_sdlc_iterate_record_should_keep_the_hypothesis_only_in_the_ledger(git_repo):
    """Test the remediator's hypothesis is recorded in the ledger, not the state.

    Given:
        Round 1 recorded.
    When:
        sdlc_iterate_record records a hypothesis with ragged whitespace.
    Then:
        It should answer recorded, store one normalised line in the ledger's
        recorded section, and leave the state without it.
    """
    # Arrange
    await _frozen_after_round_1(git_repo, ("B1", {}))

    # Act
    result = await sdlc_iterate_record(
        40, event="hypothesis", finding="B1", hypothesis="Return 2;\n  the   test passes."
    )

    # Assert
    hypotheses = json.loads(LEDGER.read_text())["recorded"]["hypotheses"]
    assert result == "recorded"
    assert [(h["finding"], h["hypothesis"], h["round"]) for h in hypotheses] == [
        ("B1", "Return 2; the test passes.", 1)
    ]
    assert "the test passes" not in json.dumps(load_state())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"event": "hypothesis", "finding": "B1"}, "A hypothesis event needs finding and hypothesis."),
        ({"event": "hypothesis", "hypothesis": "x"}, "A hypothesis event needs finding and hypothesis."),
        ({"event": "finalize"}, "A finalize event needs base."),
    ],
)
async def test_sdlc_iterate_record_should_name_a_missing_ledger_argument(git_repo, kwargs, message):
    """Test a ledger event missing its arguments says which.

    Given:
        Round 1 recorded.
    When:
        sdlc_iterate_record is called for hypothesis or finalize without its arguments.
    Then:
        It should refuse as `missing-arguments`, naming what the event needs.
    """
    # Arrange
    await _frozen_after_round_1(git_repo, ("B1", {}))

    # Act
    with pytest.raises(Refusal) as refused:
        await sdlc_iterate_record(40, **kwargs)

    # Assert
    assert refused.value.code == "missing-arguments"
    assert refused.value.subject == message


@pytest.mark.asyncio
async def test_sdlc_iterate_record_should_refuse_a_hypothesis_before_any_round(git_repo):
    """Test there is no ledger to record into before round 1.

    Given:
        A gated run with no round recorded.
    When:
        sdlc_iterate_record records a hypothesis.
    Then:
        It should refuse as `no-round`, naming sdlc_iterate_round as the
        call to make first.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])

    # Act
    with pytest.raises(Refusal) as refused:
        await sdlc_iterate_record(40, event="hypothesis", finding="B1", hypothesis="x")

    # Assert
    assert refused.value.code == "no-round"
    assert refused.value.next_call.startswith("sdlc_iterate_round(40, ")


@pytest.mark.asyncio
async def test_sdlc_iterate_record_should_map_the_shas_through_the_finalize_autosquash(git_repo):
    """Test the finding → sha map survives the finalize pass's autosquash.

    Given:
        A feature commit, a checked fixup remediation of it naming B1, and
        the branch autosquashed onto the initial commit.
    When:
        sdlc_iterate_record records the finalize event with that base.
    Then:
        It should answer recorded and map the pre-squash sha to the squashed commit.
    """
    # Arrange
    base = _git(git_repo, "rev-parse", "HEAD")
    (git_repo / "src/app.py").write_text("def run():\n    return 3\n")
    _git(git_repo, "commit", "-am", "feat: Return three")
    await _frozen_after_round_1(git_repo, ("B1", {}))
    sha = _remediate(git_repo, "def run():\n    return 4\n", subject="fixup! feat: Return three")
    await sdlc_iterate_check(40, sha)
    subprocess.run(
        ["git", "rebase", "-i", "--autosquash", base],
        cwd=git_repo, env={**os.environ, "GIT_SEQUENCE_EDITOR": ":"},
        check=True, capture_output=True,
    )

    # Act
    result = await sdlc_iterate_record(40, event="finalize", base=base)

    # Assert
    commits = json.loads(LEDGER.read_text())["recorded"]["commits"]
    assert result == "recorded"
    assert [(c["sha"], c["final"]) for c in commits] == [(sha, _git(git_repo, "rev-parse", "HEAD"))]


@pytest.mark.asyncio
async def test_sdlc_iterate_origin_should_attribute_a_defect_and_ask_about_the_rest(git_repo, scratch):
    """Test the origin tool settles a defect by its artifact and asks the consolidator otherwise.

    Given:
        Round 1 recorded at the initial head, then a remediation of B1
        making run return 99.
    When:
        sdlc_iterate_origin is called for a defect whose artifact detects
        that and a rule finding.
    Then:
        It should name the defect a regression of B1@1 at that commit, and
        ask about the rule finding at round 1's head with a tree path.
    """
    # Arrange
    previous = _git(git_repo, "rev-parse", "HEAD")
    await _frozen_after_round_1(git_repo, ("B1", {}))
    sha = _remediate(git_repo, "def run():\n    return 99\n")

    # Act
    result = await sdlc_iterate_origin(
        40,
        [
            {"id": "B2", "reference": "`src/app.py:2`", "basis": "defect", "artifact": _ARTIFACT},
            {"id": "A3", "reference": "`src/app.py:1`", "basis": "rule"},
        ],
    )

    # Assert
    first, second = result.splitlines()
    assert first == f"B2: origin: regression of B1@1 ({sha[:7]})"
    assert second.startswith(f"A3: check: {previous} at {scratch}")


@pytest.mark.asyncio
async def test_sdlc_iterate_origin_should_refuse_a_malformed_finding(git_repo):
    """Test an unknown field is refused rather than ignored.

    Given:
        A gated run.
    When:
        sdlc_iterate_origin is called with a finding carrying an unknown key.
    Then:
        It should refuse as `invalid-findings`.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])

    # Act
    with pytest.raises(Refusal) as refused:
        await sdlc_iterate_origin(40, [{"id": "B2", "line": 3}])

    # Assert
    assert refused.value.code == "invalid-findings"


@pytest.mark.asyncio
async def test_sdlc_iterate_round_should_plan_a_revert_and_report_recall(git_repo):
    """Test the round verdict carries the revert and the recall metric.

    Given:
        A frozen run, a checked remediation of B1, and round 2 carrying B1
        with a regression of that commit and a latent advisory.
    When:
        sdlc_iterate_round records round 2.
    Then:
        It should continue with the revert first, print a Revert: line and a
        Recall: line, and plan the revert in the state.
    """
    # Arrange
    await _frozen_after_round_1(git_repo, ("B1", {"origin": "baseline"}))
    sha = _remediate(git_repo, "def run():\n    return 99\n")
    await sdlc_iterate_check(40, sha)
    path = _write_attributed_round(
        git_repo,
        2,
        ("B1", {"origin": "baseline"}),
        ("B2", {"origin": f"regression of B1@1 ({sha[:7]})"}),
        ("A3", {"basis": "criterion — \"x\" — y", "origin": "latent"}),
    )

    # Act
    result = await sdlc_iterate_round(40, path)

    # Assert
    lines = result.splitlines()
    assert lines[0].startswith("continue — next: step 7: sdlc_iterate_revert for the Revert: lines, then ")
    assert f"Revert: {sha[:7]} — revert-on-regression: it remediated B1 and caused B2" in lines
    assert any(line.startswith("Recall: A3 latent") for line in lines)
    assert [p["commit"] for p in load_state()["pending_reverts"]] == [sha[:7]]
    assert json.loads(LEDGER.read_text())["rounds"][1]["regressions"][0]["id"] == "B2"


async def _planned_revert(root):
    """A frozen run whose round 2 planned the revert of a checked remediation; return its sha."""
    await _frozen_after_round_1(root, ("B1", {"origin": "baseline"}))
    sha = _remediate(root, "def run():\n    return 99\n")
    await sdlc_iterate_check(40, sha)
    await sdlc_iterate_round(
        40,
        _write_attributed_round(
            root, 2, ("B1", {"origin": "baseline"}), ("B2", {"origin": f"regression of B1@1 ({sha[:7]})"})
        ),
    )
    return sha


@pytest.mark.asyncio
async def test_sdlc_iterate_revert_should_revert_the_planned_commit(git_repo, mocker):
    """Test the planned revert is made, recorded, charged and passes the judge.

    Given:
        Round 2 planned the revert of B1's remediation.
    When:
        sdlc_iterate_revert is called, then sdlc_iterate_check on the result,
        then the next iterate review is dispatched and consolidated.
    Then:
        The revert commit should undo it with the Reverts: trailer, the state
        should record it without charging B1 again (the round charged the
        attempt), the check should pass, and the review should carry a
        Reverted remediations: line.
    """
    # Arrange
    sha = await _planned_revert(git_repo)
    attempts = load_state()["attempts"].get("B1", 0)
    _fake_gh(mocker)

    # Act
    result = await sdlc_iterate_revert(40)
    check = await sdlc_iterate_check(40)
    _, review = await _iterate_verify_round()

    # Assert
    state = load_state()
    message = _git(git_repo, "log", "-1", "--format=%B")
    assert result.startswith(f"Reverted {sha[:7]} → ")
    assert (git_repo / "src/app.py").read_text() == "def run():\n    return 1\n"
    assert f"This reverts commit {sha}." in message
    assert "Reverts: B1 — regression B2 (revert-on-regression)" in message
    assert [r["commit"] for r in state["reverts"]] == [sha]
    assert state["attempts"]["B1"] == attempts
    assert state["pending_reverts"] == []
    assert check.startswith("PASS")
    assert re.search(
        rf"^Reverted remediations: `B1` \({sha[:7]}, revert-on-regression, regression `B2`\)$",
        review,
        re.MULTILINE,
    )


@pytest.mark.asyncio
async def test_sdlc_implement_should_name_the_reverted_remediations_in_iterate_mode(git_repo, mocker):
    """Test the remediator is handed the reverted set as injected data.

    Given:
        Round 2 planned the revert of B1's remediation and sdlc_iterate_revert
        carried it out.
    When:
        sdlc_implement is called for the PR with iterate=True.
    Then:
        It should return the feedback skill with a Reverted remediations:
        line naming B1, the reverted commit, its subject and the guard.
    """
    # Arrange
    sha = await _planned_revert(git_repo)
    await sdlc_iterate_revert(40)
    _fake_gh(mocker)

    # Act
    result = await sdlc_implement(45, iterate=True)

    # Assert
    assert "# Implement Feedback Skill" in result
    assert re.search(
        rf'^Reverted remediations: `B1` — {sha[:7]} "fixup! Initial" \(revert-on-regression\)$',
        result,
        re.MULTILINE,
    )


@pytest.mark.asyncio
async def test_sdlc_implement_should_name_no_reverted_remediations_before_a_revert(git_repo, mocker):
    """Test the reverted-set directive appears only once a revert is recorded.

    Given:
        Round 2 planned the revert of B1's remediation, not yet carried out.
    When:
        sdlc_implement is called for the PR with iterate=True.
    Then:
        It should carry no Reverted remediations: line.
    """
    # Arrange
    await _planned_revert(git_repo)
    _fake_gh(mocker)

    # Act
    result = await sdlc_implement(45, iterate=True)

    # Assert
    assert "# Implement Feedback Skill" in result
    assert not re.search(r"^Reverted remediations:", result, re.MULTILINE)


@pytest.mark.asyncio
async def test_sdlc_iterate_revert_should_fold_away_with_a_fixup_remediation(git_repo):
    """Test the revert of a fixup! remediation leaves nothing after the autosquash.

    Given:
        A feature commit, then round 2 planning the revert of a checked
        fixup! remediation of it.
    When:
        sdlc_iterate_revert is called and the branch is autosquashed.
    Then:
        The revert should carry the remediation's fixup! subject, and after
        the autosquash no Revert commit should remain and the tree should be
        unchanged.
    """
    # Arrange
    base = _git(git_repo, "rev-parse", "HEAD")
    (git_repo / "src/app.py").write_text("def run():\n    return 3\n")
    _git(git_repo, "commit", "-am", "feat: Return three")
    await _frozen_after_round_1(git_repo, ("B1", {"origin": "baseline"}))
    sha = _remediate(git_repo, "def run():\n    return 99\n", subject="fixup! feat: Return three")
    await sdlc_iterate_check(40, sha)
    await sdlc_iterate_round(
        40,
        _write_attributed_round(
            git_repo, 2, ("B1", {"origin": "baseline"}), ("B2", {"origin": f"regression of B1@1 ({sha[:7]})"})
        ),
    )

    # Act
    result = await sdlc_iterate_revert(40)
    subject = _git(git_repo, "log", "-1", "--format=%s")
    pre = _git(git_repo, "rev-parse", "HEAD")
    subprocess.run(
        ["git", "rebase", "-i", "--autosquash", base],
        cwd=git_repo, env={**os.environ, "GIT_SEQUENCE_EDITOR": ":"},
        check=True, capture_output=True,
    )

    # Assert
    assert result.startswith(f"Reverted {sha[:7]} → ")
    assert subject == "fixup! feat: Return three"
    assert _git(git_repo, "log", "--format=%s", f"{base}..HEAD").splitlines() == ["feat: Return three"]
    assert _git(git_repo, "diff", pre, "HEAD") == ""


@pytest.mark.asyncio
async def test_sdlc_iterate_revert_should_say_when_nothing_is_planned(git_repo):
    """Test a call with no planned revert changes nothing.

    Given:
        A gated run with no pending revert.
    When:
        sdlc_iterate_revert is called.
    Then:
        It should answer Nothing to revert.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])

    # Act & assert
    assert await sdlc_iterate_revert(40) == "Nothing to revert."


@pytest.mark.asyncio
async def test_sdlc_iterate_revert_should_abort_and_escalate_on_a_conflict(git_repo):
    """Test a conflicting revert is aborted and ends the run resumably.

    Given:
        A planned revert of B1's remediation, then a later commit rewriting
        the same line.
    When:
        sdlc_iterate_revert is called.
    Then:
        It should escalate revert-failed, leave no revert in progress and the
        tree clean, and keep HEAD where it was.
    """
    # Arrange
    await _planned_revert(git_repo)
    (git_repo / "src/app.py").write_text("def run():\n    return 100\n")
    _git(git_repo, "commit", "-am", "feat: later")
    head = _git(git_repo, "rev-parse", "HEAD")

    # Act
    result = await sdlc_iterate_revert(40)

    # Assert
    state = load_state()
    assert result.startswith("ESCALATE (revert-failed)")
    assert state["status"] == "escalated"
    assert state["escalation"]["reason"] == "revert-failed"
    assert _git(git_repo, "rev-parse", "HEAD") == head
    assert _git(git_repo, "status", "--porcelain", "--", "src") == ""


@pytest.mark.asyncio
async def test_sdlc_iterate_churn_should_pass_a_patch_that_reverses_nothing(git_repo):
    """Test a staged patch that leaves earlier remediations alone passes.

    Given:
        A frozen run, a remediation of B1, and a staged patch adding a new line.
    When:
        sdlc_iterate_churn is called.
    Then:
        It should answer PASS.
    """
    # Arrange
    await _frozen_after_round_1(git_repo, ("B1", {}))
    _remediate(git_repo, "def run():\n    return 2\n")
    (git_repo / "src/app.py").write_text("def run():\n    return 2\n\n\nX = 1\n")
    _git(git_repo, "add", "src/app.py")

    # Act
    result = await sdlc_iterate_churn(40, "B1")

    # Assert
    assert result.startswith("PASS")


@pytest.mark.asyncio
async def test_sdlc_iterate_churn_should_escalate_and_flag_a_reversing_patch(git_repo):
    """Test churn on a non-defect finding is flagged and escalated, never dropped.

    Given:
        A frozen run after round 1 holding B1 and an advisory A1, a
        remediation of B1, and a staged patch for A1 undoing it.
    When:
        sdlc_iterate_churn is called for A1.
    Then:
        It should escalate churn naming the commit, flag A1 unadmitted in the
        state, and leave A1 in the round.
    """
    # Arrange
    await _frozen_after_round_1(git_repo, ("B1", {}), ("A1", {"basis": "rule — \"x\" (`g`)"}))
    sha = _remediate(git_repo, "def run():\n    return 2\n")
    (git_repo / "src/app.py").write_text("def run():\n    return 1\n")
    _git(git_repo, "add", "src/app.py")

    # Act
    result = await sdlc_iterate_churn(40, "A1")

    # Assert
    state = load_state()
    assert result.startswith(f"ESCALATE (churn): the staged patch for A1 reverses {sha[:7]}")
    assert [(c["finding"], c["admitted"], c["commit"]) for c in state["churn"]] == [("A1", False, sha)]
    assert state["escalation"]["reason"] == "churn"
    assert "A1" in state["rounds"][-1]["open"]


@pytest.mark.asyncio
async def test_sdlc_iterate_churn_should_admit_a_defect_with_a_failing_artifact(git_repo):
    """Test churn by a confirmed defect is admitted with the flag.

    Given:
        A frozen run whose round 1 holds an unescalated defect B2, a
        remediation of B1, and a staged patch for B2 undoing it.
    When:
        sdlc_iterate_churn is called for B2.
    Then:
        It should admit it, record the flag admitted, and leave the run running.
    """
    # Arrange
    await _frozen_after_round_1(git_repo, ("B1", {}), ("B2", {}))
    _remediate(git_repo, "def run():\n    return 2\n")
    (git_repo / "src/app.py").write_text("def run():\n    return 1\n")
    _git(git_repo, "add", "src/app.py")

    # Act
    result = await sdlc_iterate_churn(40, "B2")

    # Assert
    state = load_state()
    assert result.startswith("ADMIT: B2 is a defect the last round confirmed with a failing artifact")
    assert [c["admitted"] for c in state["churn"]] == [True]
    assert state["status"] == "running"


@pytest.mark.asyncio
async def test_sdlc_iterate_churn_should_escalate_an_escalated_defect(git_repo):
    """Test churn by a defect whose artifact did not fail is escalated, not admitted.

    Given:
        A frozen run whose round 1 holds B1 and a defect B2 written with an
        **Escalated:** line, a remediation of B1, and a staged patch for B2
        undoing it.
    When:
        sdlc_iterate_churn is called for B2.
    Then:
        It should escalate churn and record the flag unadmitted.
    """
    # Arrange
    escalated = {"basis": "defect — `pytest` — 1 failed\n**Escalated:** the artifact passed at HEAD"}
    await _frozen_after_round_1(git_repo, ("B1", {}), ("B2", escalated))
    _remediate(git_repo, "def run():\n    return 2\n")
    (git_repo / "src/app.py").write_text("def run():\n    return 1\n")
    _git(git_repo, "add", "src/app.py")

    # Act
    result = await sdlc_iterate_churn(40, "B2")

    # Assert
    state = load_state()
    assert result.startswith("ESCALATE (churn)")
    assert [(c["finding"], c["admitted"]) for c in state["churn"]] == [("B2", False)]


@pytest.mark.asyncio
async def test_sdlc_iterate_churn_should_refuse_before_the_freeze(git_repo):
    """Test churn needs the freeze, which marks where remediations start.

    Given:
        A gated run that has not frozen.
    When:
        sdlc_iterate_churn is called.
    Then:
        It should refuse as `not-frozen`, naming the freeze then the churn
        check as the next calls.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])

    # Act
    with pytest.raises(Refusal) as refused:
        await sdlc_iterate_churn(40, "B1")

    # Assert
    assert refused.value.code == "not-frozen"
    assert refused.value.next_call == "sdlc_iterate_freeze(40), then sdlc_iterate_churn(40, 'B1')"


@pytest.mark.asyncio
async def test_sdlc_review_consolidate_should_name_no_reverted_remediation_before_a_revert(git_repo, mocker):
    """Test the next round is told of a revert only once it has been made.

    Given:
        Round 2 planned a revert that has not been carried out.
    When:
        The next iterate review is dispatched and sdlc_review_consolidate is
        called with its token.
    Then:
        Its return should carry no Reverted remediations: line.
    """
    # Arrange
    await _planned_revert(git_repo)
    mocker.patch.object(pr_state, "closing_issue", lambda pr_number: 40)

    # Act
    _, review = await _iterate_verify_round()

    # Assert
    assert not re.search(r"^Reverted remediations:", review, re.MULTILINE)


# ---------------------------------------------------------------------------
# The knowledge graph's auto-update
# ---------------------------------------------------------------------------


GRAPH_CONFIG = Path(".understand-anything/config.json")
_AUTO_UPDATE = '{\n  "autoUpdate": true,\n  "model": "m"\n}\n'


@pytest.fixture
def auto_updating(git_repo):
    """The git repository with a committed graph config that enables auto-update."""
    (git_repo / GRAPH_CONFIG).parent.mkdir()
    (git_repo / GRAPH_CONFIG).write_text(_AUTO_UPDATE)
    _git(git_repo, "add", "-A")
    _git(git_repo, "commit", "-m", "Graph config")
    return git_repo


@pytest.fixture
def lock_state_directory(auto_updating):
    """Return a callable that makes run #40's state directory unwritable, undone at teardown.

    The state save writes a temporary file into that directory and renames
    it, so a read-only directory is the filesystem fault that makes it fail.
    """
    directory = auto_updating / ".sdlc/iterate/issue-#40"

    def lock():
        directory.mkdir(parents=True, exist_ok=True)
        directory.chmod(0o555)
        if os.access(directory, os.W_OK):
            pytest.skip("mode bits do not stop this user's writes")

    yield lock
    if directory.exists():
        directory.chmod(0o755)


@pytest.mark.asyncio
async def test_sdlc_iterate_gate_should_suppress_the_graphs_auto_update(auto_updating):
    """Test a run turns the graph tool's auto-update off from its first save.

    Given:
        A repository whose committed graph config enables autoUpdate.
    When:
        sdlc_iterate_gate starts a run.
    Then:
        The config should set autoUpdate false, the tree should stay clean,
        and the state should record the suppression with no refresh due.
    """
    # Act
    await sdlc_iterate_gate(40, approved_files=["src/**"])

    # Assert
    assert json.loads(GRAPH_CONFIG.read_text())["autoUpdate"] is False
    assert _git(auto_updating, "status", "--porcelain", "--", ".understand-anything") == ""
    graph = load_state()["graph"]
    assert (graph["auto_update"], graph["active"], graph["refresh"]) == ("suppressed", True, None)


@pytest.mark.asyncio
async def test_sdlc_iterate_record_should_restore_the_auto_update_at_an_escalation(auto_updating):
    """Test an escalation restores the config and asks for one refresh.

    Given:
        A run that suppressed the graph's auto-update.
    When:
        The run escalates.
    Then:
        The config should be its original bytes, the reply should ask for one
        refresh and the graph-refreshed event, and the state should record a
        refresh due.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])

    # Act
    result = await sdlc_iterate_record(40, event="escalate", reason="scope", resume_step="remediate")

    # Assert
    assert GRAPH_CONFIG.read_text() == _AUTO_UPDATE
    assert result.startswith("escalated")
    assert "Graph refresh due: the knowledge graph's auto-update" in result
    assert 'sdlc_iterate_record(event="graph-refreshed")' in result
    graph = load_state()["graph"]
    assert (graph["active"], graph["refresh"]) == (False, "due")


@pytest.mark.asyncio
async def test_sdlc_iterate_record_should_save_the_escalation_when_the_restore_cannot_write(auto_updating):
    """Test a graph config that cannot be restored costs the run neither its state nor a reply.

    Given:
        A run that suppressed the auto-update, whose config path has since
        become a directory, so the restore's write fails.
    When:
        The run escalates.
    Then:
        The escalation should be saved, the reply should carry a Note naming
        the config, ask for no refresh, and the record should stay active so
        a later save retries.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])
    GRAPH_CONFIG.unlink()
    GRAPH_CONFIG.mkdir()

    # Act
    result = await sdlc_iterate_record(40, event="escalate", reason="scope", resume_step="remediate")

    # Assert
    assert result.startswith("escalated")
    assert "Note: the graph config .understand-anything/config.json was not restored" in result
    assert "Graph refresh due:" not in result
    state = load_state()
    assert state["status"] == "escalated"
    assert (state["graph"]["active"], state["graph"]["refresh"]) == (True, None)
    assert "error" not in state["graph"]


@pytest.mark.asyncio
async def test_sdlc_iterate_gate_should_restore_the_config_when_the_state_save_fails(
    auto_updating, lock_state_directory
):
    """Test a failed first state save does not leave the user's config suppressed.

    Given:
        A repository whose committed graph config enables autoUpdate, and a
        state directory that cannot be written.
    When:
        sdlc_iterate_gate starts a run.
    Then:
        The error should propagate and the config should be its original
        bytes, since its original text was never saved anywhere.
    """
    # Arrange
    lock_state_directory()

    # Act
    with pytest.raises(PermissionError):
        await sdlc_iterate_gate(40, approved_files=["src/**"])

    # Assert
    assert GRAPH_CONFIG.read_text() == _AUTO_UPDATE


@pytest.mark.asyncio
async def test_sdlc_iterate_record_should_resuppress_the_config_when_the_exit_save_fails(
    auto_updating, lock_state_directory
):
    """Test a failed escalation save does not leave the config restored under a running state.

    Given:
        A run that suppressed the auto-update, and a state directory that
        cannot be written once the run escalates.
    When:
        The run escalates.
    Then:
        The error should propagate, the saved state should still be running
        with suppression active, and the config should again set autoUpdate
        false, matching it.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])
    lock_state_directory()

    # Act
    with pytest.raises(PermissionError):
        await sdlc_iterate_record(40, event="escalate", reason="scope", resume_step="remediate")

    # Assert
    state = load_state()
    assert (state["status"], state["graph"]["active"]) == ("running", True)
    assert json.loads(GRAPH_CONFIG.read_text())["autoUpdate"] is False


@pytest.mark.asyncio
async def test_sdlc_iterate_gate_should_note_a_config_it_could_not_hide(auto_updating):
    """Test a failed --skip-worktree reaches the reply as a Note.

    Given:
        A repository whose committed graph config enables autoUpdate, and a
        stale `.git/index.lock` that makes `update-index --skip-worktree`
        fail.
    When:
        sdlc_iterate_gate starts a run.
    Then:
        The reply should carry a Note saying the config could not be hidden
        from git, and the saved record should be active with no `error`.
    """
    # Arrange
    (auto_updating / ".git/index.lock").touch()

    # Act
    result = await sdlc_iterate_gate(40, approved_files=["src/**"])

    # Assert
    assert "Note: the graph config .understand-anything/config.json was suppressed but could not be hidden from git" in result
    graph = load_state()["graph"]
    assert graph["active"] is True and "error" not in graph


@pytest.mark.asyncio
async def test_sdlc_iterate_should_suppress_the_auto_update_again_on_resume(auto_updating):
    """Test a resumed run suppresses what its escalation restored.

    Given:
        A run that suppressed the auto-update and then escalated, restoring it.
    When:
        sdlc_iterate resumes the run.
    Then:
        The config should set autoUpdate false again and the state record an
        active suppression with no refresh due.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])
    await sdlc_iterate_record(40, event="escalate", reason="scope", resume_step="remediate")

    # Act
    await sdlc_iterate(40, resume=True)

    # Assert
    assert json.loads(GRAPH_CONFIG.read_text())["autoUpdate"] is False
    graph = load_state()["graph"]
    assert (graph["active"], graph["refresh"]) == (True, None)


@pytest.mark.asyncio
async def test_sdlc_iterate_record_should_restore_at_a_finish_and_record_the_refresh(auto_updating):
    """Test a finish restores the config once and the refresh is recorded once.

    Given:
        A run that suppressed the auto-update.
    When:
        The run finishes, the graph is regenerated at HEAD, graph-refreshed
        is recorded, and graph-refreshed is recorded again.
    Then:
        The config should be restored, the first event recorded with the
        refresh `done` in the state and the ledger, and the second refused.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])
    path = _write_attributed_round(auto_updating, 1, ("B1", {"origin": "baseline"}))
    await sdlc_iterate_round(40, path)

    # Act
    finished = await sdlc_iterate_record(40, event="finish", condition="max-rounds")
    _write_graph(auto_updating, _git(auto_updating, "rev-parse", "HEAD"))
    refreshed = await sdlc_iterate_record(40, event="graph-refreshed")
    again = await sdlc_iterate_record(40, event="graph-refreshed")

    # Assert
    assert GRAPH_CONFIG.read_text() == _AUTO_UPDATE
    assert finished.startswith("finished") and "Graph refresh due:" in finished
    assert refreshed == "recorded"
    assert again == "Event not recorded: no knowledge-graph refresh is due."
    assert load_state()["graph"]["refresh"] == "done"
    ledger_graph = json.loads(LEDGER.read_text())["graph"]
    assert ledger_graph["refresh"] == "done" and ledger_graph["auto_update"] == "suppressed"
    assert "original" not in ledger_graph


def _write_graph(root, commit):
    """Write an Understand-Anything knowledge graph at ``root`` generated at ``commit``."""
    path = root / ".understand-anything/knowledge-graph.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "project": {"name": "app", "gitCommitHash": commit.strip()},
        "nodes": [{"id": "file:src/app.py", "type": "file", "filePath": "src/app.py"}],
        "edges": [],
    }))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("graph", "reason"),
    [(None, "absent (no .understand-anything/knowledge-graph.json)"), ("0" * 40, "stale (graph at 0000000")],
    ids=["absent", "stale"],
)
async def test_sdlc_iterate_record_should_refuse_a_refresh_the_graph_does_not_show(auto_updating, graph, reason):
    """Test graph-refreshed is checked against the graph rather than taken on trust.

    Given:
        A finished run with a refresh due, and no knowledge graph or one
        generated at another commit.
    When:
        graph-refreshed is recorded.
    Then:
        It should be refused naming the graph's status and reason, and the
        refresh should still be due.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])
    path = _write_attributed_round(auto_updating, 1, ("B1", {"origin": "baseline"}))
    await sdlc_iterate_round(40, path)
    await sdlc_iterate_record(40, event="finish", condition="max-rounds")
    if graph is not None:
        _write_graph(auto_updating, graph)

    # Act
    result = await sdlc_iterate_record(40, event="graph-refreshed")

    # Assert
    assert result.startswith(f"Event not recorded: the graph is {reason}")
    assert load_state()["graph"]["refresh"] == "due"


@pytest.mark.asyncio
async def test_sdlc_iterate_record_should_record_an_unconfigured_auto_update(git_repo):
    """Test a run with no graph config records that there was nothing to suppress.

    Given:
        A repository with no graph config.
    When:
        A run is gated and then escalates.
    Then:
        The state should record `not-configured`, the escalation reply should
        carry no Graph note, and no config should be created.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])

    # Act
    result = await sdlc_iterate_record(40, event="escalate", reason="scope", resume_step="remediate")

    # Assert
    assert load_state()["graph"]["auto_update"] == "not-configured"
    assert "Graph refresh due:" not in result
    assert not GRAPH_CONFIG.exists()


# ---------------------------------------------------------------------------
# Deferrals
# ---------------------------------------------------------------------------

_DEFERRED_BASIS = (
    "defect — `pytest` — 1 failed\n"
    "**Escalated:** unconfirmed after repair — pytest passed at abc1234; then pytest -k run passed at abc1234"
)


@pytest.mark.asyncio
async def test_sdlc_iterate_round_should_carry_a_sole_deferral_to_the_confirmation_and_back(git_repo):
    """Test a deferral reaches the batched confirmation and, confirmed, gates again.

    Given:
        A gated run whose round 1 holds only B1, a defect escalated
        unconfirmed after repair.
    When:
        Round 1 is recorded, B1 confirmed, and round 2 recorded with B1
        carrying Confirmed by user.
    Then:
        Round 1 should answer confirm with the Deferred line and B1 to
        confirm as a deferral; the confirmation should answer continue; and
        round 2 should answer continue with B1 gating.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])
    round_1 = _write_attributed_round(git_repo, 1, ("B1", {"basis": _DEFERRED_BASIS}))

    # Act
    first = await sdlc_iterate_round(40, round_1)
    await sdlc_iterate_freeze(40)
    confirmed = await sdlc_iterate_record(40, event="confirm", confirmed=["B1"])
    round_2 = _write_attributed_round(
        git_repo, 2, ("B1", {"basis": "defect — `pytest` — 1 failed\n**Confirmed by user:** 1"})
    )
    second = await sdlc_iterate_round(40, round_2)

    # Assert
    lines = first.splitlines()
    assert lines[0].startswith("confirm — next: step 8:")
    assert "Deferred (not gating, for the batched confirmation): B1" in lines
    assert "Confirm: `B1` — deferred (deferral)" in lines
    assert not any(line.startswith("Gating:") for line in lines)
    assert confirmed == "continue"
    assert second.splitlines()[0].startswith("continue — next: step 7:")
    assert "Gating: B1" in second.splitlines()


@pytest.mark.asyncio
async def test_sdlc_iterate_record_should_refuse_a_clean_finish_while_a_deferral_is_open(git_repo):
    """Test the finish door stays shut until a round applies a deferral's answer.

    Given:
        A gated run whose round 1 holds only deferral B1, confirmed by the
        batched confirmation.
    When:
        A clean finish is attempted before another round.
    Then:
        It should be refused, naming the open deferral.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])
    await sdlc_iterate_round(40, _write_attributed_round(git_repo, 1, ("B1", {"basis": _DEFERRED_BASIS})))
    await sdlc_iterate_freeze(40)
    await sdlc_iterate_record(40, event="confirm", confirmed=["B1"])

    # Act
    finished = await sdlc_iterate_record(40, event="finish", condition="clean")

    # Assert
    assert finished.startswith("Event not recorded")
    assert "deferral is open" in finished


@pytest.mark.asyncio
async def test_sdlc_iterate_round_should_ledger_the_rounds_deferrals(git_repo):
    """Test the ledger round lists its deferrals.

    Given:
        A gated run.
    When:
        Round 1, holding deferral B1 beside gating B2, is recorded.
    Then:
        The ledger's round should list B1 only as deferred.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])
    path = _write_attributed_round(git_repo, 1, ("B1", {"basis": _DEFERRED_BASIS}), ("B2", {}))

    # Act
    await sdlc_iterate_round(40, path)

    # Assert
    data = json.loads(LEDGER.read_text())
    assert data["rounds"][0]["deferred"] == ["B1"]


@pytest.mark.asyncio
async def test_sdlc_iterate_churn_should_escalate_a_confirmed_deferral(git_repo):
    """Test churn by a defect the user confirmed is escalated, not admitted.

    Given:
        A frozen run whose round 1 holds B1 and a defect B2 carrying
        Confirmed by user and no Escalated line, a remediation of B1, and a
        staged patch for B2 undoing it.
    When:
        sdlc_iterate_churn is called for B2.
    Then:
        It should escalate churn and record the flag unadmitted, since B2's
        artifact never failed.
    """
    # Arrange
    confirmed = {"basis": "defect — `pytest` — 1 failed\n**Confirmed by user:** 1"}
    await _frozen_after_round_1(git_repo, ("B1", {}), ("B2", confirmed))
    _remediate(git_repo, "def run():\n    return 2\n")
    (git_repo / "src/app.py").write_text("def run():\n    return 1\n")
    _git(git_repo, "add", "src/app.py")

    # Act
    result = await sdlc_iterate_churn(40, "B2")

    # Assert
    state = load_state()
    assert result.startswith("ESCALATE (churn)")
    assert [(c["finding"], c["admitted"]) for c in state["churn"]] == [("B2", False)]


# ---------------------------------------------------------------------------
# The control round
# ---------------------------------------------------------------------------


def _control_round(root, round, *findings, dirty=False, head=None, composition=True):
    """Write round ``round`` with metadata recording its head and ``worktree_dirty``; return its path."""
    path = _write_attributed_round(root, round, *findings, head=head)
    if not composition:
        document = root / path
        document.write_text(
            "\n".join(line for line in document.read_text().splitlines() if not line.startswith("Composition:"))
        )
    meta = root / pr_state.metadata_path(path)
    meta.write_text(json.dumps(dict(json.loads(meta.read_text()), worktree_dirty=dirty)))
    return path


_LATENT = {"basis": "criterion — \"x\" — y", "origin": "latent"}


@pytest.mark.asyncio
async def test_sdlc_iterate_round_should_record_a_control_round_over_unchanged_code(git_repo):
    """Test a control round over round 1's HEAD, unchanged and clean, is recorded but not counted.

    Given:
        A frozen run after round 1, and a round 2 at the same HEAD with a
        clean tree, carrying B1 and raising a latent advisory.
    When:
        sdlc_iterate_round is called with control=True.
    Then:
        It should answer control with step 7 next, print the Noise floor
        line, keep the loop at round 1, and write the noise floor with the
        round's head into the ledger.
    """
    # Arrange
    await _frozen_after_round_1(git_repo, ("B1", {"origin": "baseline"}), control_round=True)
    path = _control_round(git_repo, 2, ("B1", {"origin": "baseline"}), ("A3", _LATENT))

    # Act
    result = await sdlc_iterate_round(40, path, control=True)

    # Assert
    lines = result.splitlines()
    head = _git(git_repo, "rev-parse", "HEAD")
    state = load_state()
    floor = json.loads(LEDGER.read_text())["noise_floor"]
    assert lines[0].startswith("control — next: step 7: ")
    assert any(
        line.startswith("Noise floor: new advisory criterion 1;") and "2 reviewer(s) per role across general-purpose" in line
        for line in lines
    )
    assert [r["loop_round"] for r in state["rounds"]] == [1, 1]
    assert state["rounds"][-1]["control"] is True
    assert floor["new"]["advisory"]["criterion"] == 1
    assert (floor["document"], floor["head"]) == (path, head)


@pytest.mark.asyncio
async def test_sdlc_iterate_round_should_refuse_a_control_round_after_a_remediation(git_repo):
    """Test a round whose head moved since round 1 is not a control round.

    Given:
        A frozen run after round 1, a checked remediation commit, and a
        clean round 2 at the new HEAD.
    When:
        sdlc_iterate_round is called with control=True.
    Then:
        It should refuse as not-a-control-round, which escalates, naming the
        moved head and the remediation commit, and record nothing.
    """
    # Arrange
    await _frozen_after_round_1(git_repo, ("B1", {"origin": "baseline"}), control_round=True)
    sha = _remediate(git_repo, "def run():\n    return 2\n")
    await sdlc_iterate_check(40, sha)
    path = _control_round(git_repo, 2, ("B1", {"origin": "baseline"}))

    # Act
    with pytest.raises(Refusal) as refused:
        await sdlc_iterate_round(40, path, control=True)

    # Assert
    assert refused.value.code == "not-a-control-round"
    assert refused.value.code in Refusal.ESCALATES
    assert "is not the previous round's" in str(refused.value)
    assert "a remediation commit was recorded since the previous round" in str(refused.value)
    assert len(load_state()["rounds"]) == 1


@pytest.mark.asyncio
async def test_sdlc_iterate_round_should_refuse_a_control_round_over_a_dirty_tree(git_repo):
    """Test a round reviewed over a dirty tree is not a control round.

    Given:
        A frozen run after round 1, and a round 2 at the same HEAD whose
        metadata records a dirty tree.
    When:
        sdlc_iterate_round is called with control=True.
    Then:
        It should refuse as not-a-control-round, saying the tree was dirty.
    """
    # Arrange
    await _frozen_after_round_1(git_repo, ("B1", {"origin": "baseline"}), control_round=True)
    path = _control_round(git_repo, 2, ("B1", {"origin": "baseline"}), dirty=True)

    # Act
    with pytest.raises(Refusal) as refused:
        await sdlc_iterate_round(40, path, control=True)

    # Assert
    assert refused.value.code == "not-a-control-round"
    assert "its tree was dirty" in str(refused.value)
    assert len(load_state()["rounds"]) == 1


@pytest.mark.asyncio
async def test_sdlc_iterate_round_should_refuse_a_control_round_after_a_checked_commit_was_reset_away(git_repo):
    """Test an unchanged head does not hide a remediation recorded since round 1.

    Given:
        A frozen run after round 1, a remediation commit that was checked and
        then reset away, and a clean round 2 at round 1's HEAD.
    When:
        sdlc_iterate_round is called with control=True.
    Then:
        It should refuse as not-a-control-round, naming the remediation
        commit only.
    """
    # Arrange
    await _frozen_after_round_1(git_repo, ("B1", {"origin": "baseline"}), control_round=True)
    before = _git(git_repo, "rev-parse", "HEAD")
    sha = _remediate(git_repo, "def run():\n    return 2\n")
    await sdlc_iterate_check(40, sha)
    _git(git_repo, "reset", "--hard", before)
    path = _control_round(git_repo, 2, ("B1", {"origin": "baseline"}))

    # Act
    with pytest.raises(Refusal) as refused:
        await sdlc_iterate_round(40, path, control=True)

    # Assert
    message = str(refused.value)
    assert refused.value.code == "not-a-control-round"
    assert "a remediation commit was recorded since the previous round" in message
    assert "is not the previous round's" not in message


@pytest.mark.asyncio
async def test_sdlc_iterate_round_should_refuse_a_control_round_the_gate_did_not_approve(git_repo):
    """Test control=True is refused on a run whose gate declined the control round.

    Given:
        A frozen run whose gate declined the control round, and a clean
        round 2 at round 1's HEAD.
    When:
        sdlc_iterate_round is called with control=True.
    Then:
        It should refuse as not-a-control-round, saying the gate did not
        approve it, and record nothing.
    """
    # Arrange
    await _frozen_after_round_1(git_repo, ("B1", {"origin": "baseline"}))
    path = _control_round(git_repo, 2, ("B1", {"origin": "baseline"}))

    # Act
    with pytest.raises(Refusal) as refused:
        await sdlc_iterate_round(40, path, control=True)

    # Assert
    assert refused.value.code == "not-a-control-round"
    assert "the gate did not approve a control round" in str(refused.value)
    assert len(load_state()["rounds"]) == 1


@pytest.mark.asyncio
async def test_sdlc_iterate_round_should_refuse_a_due_control_round_recorded_without_control(git_repo):
    """Test the approved control round cannot be counted by omitting control=True.

    Given:
        A frozen run whose gate approved the control round, after round 1,
        and a clean round 2 at round 1's HEAD.
    When:
        sdlc_iterate_round is called without control=True.
    Then:
        It should refuse as invalid-arguments, a retryable code, naming the
        call with control=True, and leave the state unchanged.
    """
    # Arrange
    await _frozen_after_round_1(git_repo, ("B1", {"origin": "baseline"}), control_round=True)
    path = _control_round(git_repo, 2, ("B1", {"origin": "baseline"}))
    before = load_state()

    # Act
    with pytest.raises(Refusal) as refused:
        await sdlc_iterate_round(40, path)

    # Assert
    assert refused.value.code == "invalid-arguments"
    assert refused.value.code not in Refusal.ESCALATES
    assert "control=True" in refused.value.next_call
    assert load_state() == before


async def _confirmed_after_round_1(root):
    """Gate approving the control round, record a round 1 that returns confirm, freeze and decline its removal."""
    await sdlc_iterate_gate(40, approved_files=["src/**"], control_round=True)
    path = _write_attributed_round(root, 1)
    with (root / path).open("a") as document:
        document.write("\n## Pending confirmation\n\n- `B1` — close — fixed.\n")
    first = await sdlc_iterate_round(40, path)
    assert first.startswith("confirm")
    await sdlc_iterate_freeze(40)
    assert await sdlc_iterate_record(40, event="confirm", declined=["B1"]) == "continue"


@pytest.mark.asyncio
async def test_sdlc_iterate_round_should_count_the_confirmation_round_after_a_round_1_confirm(git_repo):
    """Test the round applying round 1's confirmation answers is counted, not refused.

    Given:
        A frozen run whose gate approved the control round, whose round 1
        returned confirm and whose batched confirmation declined B1, and a
        clean round 2 at round 1's HEAD.
    When:
        sdlc_iterate_round is called without control=True.
    Then:
        It should record round 2 as counted loop round 2, with no refusal.
    """
    # Arrange
    await _confirmed_after_round_1(git_repo)
    path = _control_round(git_repo, 2, ("B1", {"origin": "baseline"}))

    # Act
    await sdlc_iterate_round(40, path)

    # Assert
    state = load_state()
    assert len(state["rounds"]) == 2
    assert not state["rounds"][-1].get("control")
    assert state["rounds"][-1]["loop_round"] == 2


@pytest.mark.asyncio
async def test_sdlc_iterate_round_should_refuse_a_control_round_after_a_round_1_confirm(git_repo):
    """Test control=True is refused when round 1 did not return continue.

    Given:
        A frozen run whose gate approved the control round, whose round 1
        returned confirm and whose batched confirmation declined B1, and a
        clean round 2 at round 1's HEAD.
    When:
        sdlc_iterate_round is called with control=True.
    Then:
        It should refuse as not-a-control-round, naming round 1's verdict.
    """
    # Arrange
    await _confirmed_after_round_1(git_repo)
    path = _control_round(git_repo, 2, ("B1", {"origin": "baseline"}))

    # Act
    with pytest.raises(Refusal) as refused:
        await sdlc_iterate_round(40, path, control=True)

    # Assert
    assert refused.value.code == "not-a-control-round"
    assert "round 1 did not return `continue` (it returned `confirm`)" in str(refused.value)


async def _continued_after_round_1(root):
    """Gate approving the control round, record a round 1 holding B1 that returns continue, and freeze."""
    await _frozen_after_round_1(root, ("B1", {"origin": "baseline"}), control_round=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arrange", "expected"),
    [(_continued_after_round_1, "approved, due"), (_confirmed_after_round_1, "approved, not due")],
    ids=["after-continue", "after-confirm"],
)
async def test_render_state_should_show_the_control_round_due_only_when_the_tool_would_take_it(
    git_repo, arrange, expected
):
    """Test the state line shows the control round due by the tool's own condition.

    Given:
        A frozen run whose gate approved the control round, whose round 1
        returned continue or returned confirm.
    When:
        The run's state is rendered.
    Then:
        The Control round line should read due after a continue and not
        due after a confirm.
    """
    # Arrange
    await arrange(git_repo)

    # Act
    rendered = server._render_state(load_state())

    # Assert
    assert re.search(rf"^Control round: {expected}$", rendered, re.MULTILINE)


@pytest.mark.asyncio
async def test_sdlc_iterate_round_should_count_a_refused_control_round_once_the_gate_turns_it_off(git_repo):
    """Test the named recovery from not-a-control-round records the round as counted.

    Given:
        A frozen run whose gate approved the control round, a checked
        remediation commit after round 1, and a clean round 2 at the new
        HEAD refused with control=True.
    When:
        The gate turns the control round off and sdlc_iterate_round records
        the same round without control=True.
    Then:
        The refusal should name the gate call, and round 2 should be
        recorded as counted loop round 2.
    """
    # Arrange
    await _frozen_after_round_1(git_repo, ("B1", {"origin": "baseline"}), control_round=True)
    sha = _remediate(git_repo, "def run():\n    return 2\n")
    await sdlc_iterate_check(40, sha)
    path = _control_round(git_repo, 2, ("B1", {"origin": "baseline"}))
    with pytest.raises(Refusal) as refused:
        await sdlc_iterate_round(40, path, control=True)

    # Act
    await sdlc_iterate_gate(40, control_round=False)
    await sdlc_iterate_round(40, path)

    # Assert
    state = load_state()
    assert "sdlc_iterate_gate(40, control_round=False)" in refused.value.next_call
    assert [(r.get("control", False), r["loop_round"]) for r in state["rounds"]] == [(False, 1), (False, 2)]


@pytest.mark.asyncio
async def test_sdlc_iterate_round_should_say_a_floor_of_unreadable_composition_calibrates_nothing(git_repo):
    """Test a control round whose Composition line cannot be read says its floor is unusable.

    Given:
        A frozen run whose gate approved the control round, and a control
        round 2 raising a latent advisory whose document has no Composition
        line, then a round 3 raising another latent advisory.
    When:
        sdlc_iterate_round records the control round, then round 3.
    Then:
        The Noise floor line and a Note should say the floor calibrates no
        later round, and round 3's Recall line and ledger round should carry
        no noise mark.
    """
    # Arrange
    await _frozen_after_round_1(git_repo, ("B1", {"origin": "baseline"}), control_round=True)
    control = _control_round(
        git_repo, 2, ("B1", {"origin": "baseline"}), ("A3", _LATENT), composition=False
    )
    later = _write_attributed_round(git_repo, 3, ("B1", {"origin": "baseline"}), ("A3", _LATENT), ("A4", _LATENT))

    # Act
    measured = await sdlc_iterate_round(40, control, control=True)
    result = await sdlc_iterate_round(40, later)

    # Assert
    lines = measured.splitlines()
    floor = next(line for line in lines if line.startswith("Noise floor: "))
    recall = next(line for line in result.splitlines() if line.startswith("Recall: "))
    assert "composition unreadable: the floor calibrates no later round" in floor
    assert "None reviewer(s)" not in floor
    assert any(line.startswith("Note: the control round's Composition line cannot be read") for line in lines)
    assert "noise" not in recall
    assert json.loads(LEDGER.read_text())["rounds"][-1]["noise"] is None


@pytest.mark.parametrize(
    ("latents", "mark"),
    [(1, "within noise"), (2, "above noise")],
)
@pytest.mark.asyncio
async def test_sdlc_iterate_round_should_mark_the_recall_line_against_the_noise_floor(git_repo, latents, mark):
    """Test a later round's Recall line says where its new latents sit against the floor.

    Given:
        A control round that raised one latent advisory criterion finding,
        then round 2, of the same composition, raising one or two more.
    When:
        sdlc_iterate_round records round 2.
    Then:
        Its Recall line should end with within noise or above noise, and the
        ledger round should carry the same mark.
    """
    # Arrange
    await _frozen_after_round_1(git_repo, ("B1", {"origin": "baseline"}), control_round=True)
    await sdlc_iterate_round(
        40, _control_round(git_repo, 2, ("B1", {"origin": "baseline"}), ("A3", _LATENT)), control=True
    )
    new = [(f"A{4 + i}", _LATENT) for i in range(latents)]
    path = _write_attributed_round(git_repo, 3, ("B1", {"origin": "baseline"}), ("A3", _LATENT), *new)

    # Act
    result = await sdlc_iterate_round(40, path)

    # Assert
    recall = next(line for line in result.splitlines() if line.startswith("Recall: "))
    assert recall.endswith(f" — {mark} (against the control round's floor)")
    assert json.loads(LEDGER.read_text())["rounds"][-1]["noise"] == mark


@pytest.mark.asyncio
async def test_sdlc_iterate_round_should_say_nothing_about_noise_without_a_control_round(git_repo):
    """Test a run with no floor reports recall without a noise mark.

    Given:
        A frozen run after round 1 and a round 2 raising a latent advisory,
        with no control round.
    When:
        sdlc_iterate_round records round 2.
    Then:
        Its Recall line should not mention noise, and the ledger should have
        no noise floor.
    """
    # Arrange
    await _frozen_after_round_1(git_repo, ("B1", {"origin": "baseline"}))
    path = _write_attributed_round(git_repo, 2, ("B1", {"origin": "baseline"}), ("A3", _LATENT))

    # Act
    result = await sdlc_iterate_round(40, path)

    # Assert
    recall = next(line for line in result.splitlines() if line.startswith("Recall: "))
    assert "noise" not in recall
    assert "noise_floor" not in json.loads(LEDGER.read_text())


# ---------------------------------------------------------------------------
# The residue lint
# ---------------------------------------------------------------------------


async def _confirmed_and_finalized(git_repo):
    """Run B1 through round 1, a clean round 2 and its confirmation, then finalize at HEAD; return the base."""
    await sdlc_iterate_gate(40, approved_files=["src/**"])
    await sdlc_iterate_round(40, write_round(git_repo, round=1))
    await sdlc_iterate_freeze(40)
    await sdlc_iterate_round(40, write_round(git_repo, round=2, blocking=False))
    await sdlc_iterate_record(40, event="confirm", confirmed=["B1"])
    base = _git(git_repo, "rev-parse", "HEAD")
    await sdlc_iterate_record(40, event="finalize", base=base)
    return base


@pytest.mark.asyncio
async def test_sdlc_iterate_lint_should_answer_could_not_run_for_an_option_shaped_base(git_repo, tmp_path):
    """Test a base git would read as an option is refused by the read-only lint, writing nothing.

    Given:
        A finalized run, and a base of --output=<file>.
    When:
        sdlc_iterate_lint is called with that base.
    Then:
        It should answer "Lint could not run:", and no file should be written.
    """
    # Arrange
    await _confirmed_and_finalized(git_repo)
    out = tmp_path / "out.diff"

    # Act
    result = await sdlc_iterate_lint(40, base=f"--output={out}")

    # Assert
    assert result.startswith("Lint could not run:")
    assert not out.exists()


@pytest.fixture
async def finalized(git_repo):
    """A run whose chain issued B1, confirmed clean and finalized at the initial commit; the base."""
    return await _confirmed_and_finalized(git_repo)


@pytest.mark.asyncio
async def test_sdlc_iterate_record_should_store_the_finalize_base_for_the_lint(git_repo, finalized):
    """Test the finalize event keeps its base in the state, where the lint reads it.

    Given:
        A run finalized at the initial commit.
    When:
        The state is read.
    Then:
        Its finalize_base should be that commit.
    """
    # Act
    stored = load_state()["finalize_base"]

    # Assert
    assert stored == finalized


@pytest.mark.asyncio
async def test_sdlc_iterate_lint_should_lint_from_the_finalize_base(git_repo, finalized):
    """Test the lint reads from the recorded base: nothing before a commit, the hit after it.

    Given:
        A run whose chain issued B1, finalized at the initial commit.
    When:
        sdlc_iterate_lint is called, then again after a commit adding a
        comment naming B1.
    Then:
        The first lint should answer "no hits" and the second list the hit
        at src/app.py:3.
    """
    # Act
    clean = await sdlc_iterate_lint(40)
    (git_repo / "src/app.py").write_text("def run():\n    return 1\n# guard B1\n")
    _git(git_repo, "commit", "-am", "fix: Guard the run")
    dirty = await sdlc_iterate_lint(40)

    # Assert
    assert clean == "no hits"
    assert dirty == "1 hit(s):\nsrc/app.py:3: id `B1` — # guard B1"


@pytest.mark.asyncio
async def test_sdlc_iterate_lint_should_record_nothing(git_repo, finalized):
    """Test a lint that finds a hit leaves the run's state as it was.

    Given:
        A finalized run whose chain issued B1, and a commit naming B1.
    When:
        sdlc_iterate_lint is called.
    Then:
        The state file should be unchanged.
    """
    # Arrange
    (git_repo / "src/app.py").write_text("def run():\n    return 1\n# guard B1\n")
    _git(git_repo, "commit", "-am", "fix: Guard the run")
    before = STATE.read_text()

    # Act
    await sdlc_iterate_lint(40)

    # Assert
    assert STATE.read_text() == before


@pytest.mark.asyncio
async def test_sdlc_iterate_lint_should_list_only_the_hits_after_the_base_given(git_repo, finalized):
    """Test an explicit base replaces the resolved one.

    Given:
        A finalized run whose chain issued B1, then two commits each adding
        a line naming B1.
    When:
        sdlc_iterate_lint is called with the first of them as its base.
    Then:
        It should list only the second commit's hit.
    """
    # Arrange
    (git_repo / "src/app.py").write_text("def run():\n    return 1\n# guard B1\n")
    _git(git_repo, "commit", "-am", "fix: Guard the run")
    first = _git(git_repo, "rev-parse", "HEAD")
    (git_repo / "src/app.py").write_text("def run():\n    return 1\n# guard B1\n# keep B1\n")
    _git(git_repo, "commit", "-am", "fix: Keep the guard")

    # Act
    result = await sdlc_iterate_lint(40, base=first)

    # Assert
    assert result == "1 hit(s):\nsrc/app.py:4: id `B1` — # keep B1"


@pytest.mark.asyncio
async def test_sdlc_iterate_lint_should_say_it_could_not_run_without_a_base(git_repo):
    """Test a lint with no recorded base and no default branch says so rather than answering no hits.

    Given:
        A gated run in a repository with no remote and no finalize event.
    When:
        sdlc_iterate_lint is called.
    Then:
        It should answer "Lint could not run:".
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])

    # Act
    result = await sdlc_iterate_lint(40)

    # Assert
    assert result.startswith("Lint could not run: ")


@pytest.mark.asyncio
async def test_sdlc_iterate_record_should_finish_clean_over_a_branch_with_no_residue(git_repo):
    """Test a clean finish is accepted once the last round was clean and the lint finds nothing.

    Given:
        A run whose only round had nothing gating, finalized at HEAD.
    When:
        A finish event is recorded with condition clean.
    Then:
        It should answer finished and end the run clean.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])
    await sdlc_iterate_round(40, write_round(git_repo, round=1, blocking=False))
    await sdlc_iterate_record(40, event="finalize", base=_git(git_repo, "rev-parse", "HEAD"))

    # Act
    result = await sdlc_iterate_record(40, event="finish", condition="clean")

    # Assert
    assert result == "finished"
    assert load_state()["ended"]["condition"] == "clean"


@pytest.mark.asyncio
async def test_sdlc_iterate_record_should_refuse_a_clean_finish_when_the_lint_cannot_run(git_repo):
    """Test the error runs toward a false escalation: an unlinted branch cannot finish clean.

    Given:
        A run whose only round had nothing gating, with no recorded base and
        no default branch.
    When:
        A finish event is recorded with condition clean.
    Then:
        It should answer "Event not recorded:" saying the lint could not
        run, and leave the run unended.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])
    await sdlc_iterate_round(40, write_round(git_repo, round=1, blocking=False))

    # Act
    result = await sdlc_iterate_record(40, event="finish", condition="clean")

    # Assert
    assert result.startswith("Event not recorded: the residue lint could not run, so the run cannot finish clean: ")
    assert load_state()["ended"] is None


@pytest.mark.asyncio
async def test_sdlc_iterate_record_should_note_an_unlinted_ending(git_repo):
    """Test an ending other than clean is recorded when the lint cannot run, saying so.

    Given:
        A gated run with no recorded base and no default branch.
    When:
        A finish event is recorded with condition max-rounds.
    Then:
        It should answer finished with a "Residue: not linted:" note and end
        the run.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])

    # Act
    result = await sdlc_iterate_record(40, event="finish", condition="max-rounds")

    # Assert
    lines = result.splitlines()
    assert lines[0] == "finished" and lines[1].startswith("Residue: not linted: ")
    assert load_state()["ended"]["condition"] == "max-rounds"


@pytest.mark.asyncio
async def test_sdlc_iterate_record_should_tell_a_clean_finish_refused_for_residue_to_escalate(git_repo, finalized):
    """Test the residue refusal sends the agent to escalate, not to rewrite history and finish again.

    Given:
        A finalized run whose chain issued B1, then a commit naming B1.
    When:
        A clean finish is recorded.
    Then:
        The refusal should name the reason residue and resume_step="finalize",
        leave a legitimate hit to the user, not tell the agent to finish
        again, and leave the state unchanged.
    """
    # Arrange
    (git_repo / "src/app.py").write_text("def run():\n    return 1\n# guard B1\n")
    _git(git_repo, "commit", "-am", "fix: Guard the run")
    before = STATE.read_text()

    # Act
    result = await sdlc_iterate_record(40, event="finish", condition="clean")

    # Assert
    first = result.splitlines()[0]
    assert first.startswith("Event not recorded: the finalized branch carries loop residue (1 hit(s))")
    assert 'reason `residue` and `resume_step="finalize"`' in first
    assert "strips the residue among them; a legitimate hit is the user's to resolve" in first
    assert "finish again" not in result
    assert STATE.read_text() == before


@pytest.mark.asyncio
async def test_sdlc_iterate_record_should_refuse_a_clean_finish_over_real_residue_but_not_a_user_ending(git_repo):
    """Test the finish is refused clean over residue in the branch and recorded when the user ends it.

    Given:
        A finalized run whose chain issued B1, then a commit whose message
        says it was fixed per review.
    When:
        A clean finish is recorded, then an ended-by-user finish.
    Then:
        The clean finish should be refused naming the commit's hit; the
        user's ending should be recorded, listing the same hit.
    """
    # Arrange
    await _confirmed_and_finalized(git_repo)
    (git_repo / "src/app.py").write_text("def run():\n    return 2\n")
    _git(git_repo, "commit", "-am", "fix: Return two as fixed per review")
    sha = _git(git_repo, "rev-parse", "--short=7", "HEAD")

    # Act
    clean = await sdlc_iterate_record(40, event="finish", condition="clean")
    ended = await sdlc_iterate_record(40, event="finish", condition="ended-by-user")

    # Assert
    hit = f"commit {sha}: phrase `fixed per` — fix: Return two as fixed per review"
    assert clean.startswith("Event not recorded: the finalized branch carries loop residue")
    assert hit in clean.splitlines()
    assert ended.startswith("finished\nResidue: 1 hit(s), not refused for `ended-by-user`:")
    assert hit in ended.splitlines()
    assert load_state()["ended"]["condition"] == "ended-by-user"


@pytest.mark.asyncio
async def test_sdlc_iterate_record_should_refuse_a_clean_finish_when_the_recorded_base_skips_a_hit(git_repo, tmp_path):
    """Test a finalize base later than the merge-base cannot hide residue from the finish.

    Given:
        A run whose chain issued B1, origin's default branch at the initial
        commit, a commit whose message says it was fixed per review, and
        the finalize event recorded with base=HEAD after it.
    When:
        A clean finish is recorded.
    Then:
        It should be refused naming the commit's hit, and the run should
        not be ended.
    """
    # Arrange
    initial = _git(git_repo, "rev-parse", "HEAD")
    _git(git_repo, "update-ref", "refs/remotes/origin/main", initial)
    _git(git_repo, "remote", "add", "origin", str(tmp_path / "origin.git"))
    _git(git_repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    (git_repo / "src/app.py").write_text("def run():\n    return 2\n")
    _git(git_repo, "commit", "-am", "fix: Return two as fixed per review")
    sha = _git(git_repo, "rev-parse", "--short=7", "HEAD")
    await _confirmed_and_finalized(git_repo)

    # Act
    result = await sdlc_iterate_record(40, event="finish", condition="clean")

    # Assert
    assert result.startswith("Event not recorded: the finalized branch carries loop residue")
    assert f"commit {sha}: phrase `fixed per` — fix: Return two as fixed per review" in result.splitlines()
    assert not load_state().get("ended")


@pytest.mark.asyncio
async def test_sdlc_iterate_record_should_refuse_a_clean_finish_when_a_round_document_cannot_be_read(git_repo):
    """Test a round document missing at the finish stops the lint rather than dropping its ids.

    Given:
        A finalized run whose round 1 document has been deleted.
    When:
        A clean finish is recorded.
    Then:
        It should be refused saying the lint could not run, naming the
        document, and the run should not be ended.
    """
    # Arrange
    await _confirmed_and_finalized(git_repo)
    document = Path(load_state()["rounds"][0]["document"])
    document.unlink()

    # Act
    result = await sdlc_iterate_record(40, event="finish", condition="clean")

    # Assert
    assert result.startswith("Event not recorded: the residue lint could not run")
    assert document.name in result
    assert not load_state().get("ended")


# ---------------------------------------------------------------------------
# Hands-off mode and per-run overrides (#76)
# ---------------------------------------------------------------------------


async def _hands_off(**gate):
    """Amend the run's gate to hands-off mode."""
    return await sdlc_iterate_gate(40, auto_accept=True, **gate)


def _out_of_scope(root, finding="B1"):
    """Commit a remediation touching only a file outside the approved set; return its sha."""
    (root / "docs").mkdir(exist_ok=True)
    (root / "docs/notes.md").write_text("Notes.\n")
    _git(root, "add", "docs/notes.md")
    _git(root, "commit", "-m", f"fixup! Initial\n\nRemediates: {finding}")
    return _git(root, "rev-parse", "HEAD")


def _long_remediation(root, lines=300):
    """Commit a remediation adding ``lines`` lines with run's signature unchanged; return its sha."""
    (root / "src/app.py").write_text("def run():\n    return 1\n" + "".join(f"X{i} = {i}\n" for i in range(lines)))
    _git(root, "commit", "-am", "fixup! Initial\n\nRemediates: B1")
    return _git(root, "rev-parse", "HEAD")


def _commit_frozen_config(root):
    """Commit an edit of the frozen user config, outside the approved set; return its sha."""
    (root / ".sdlc/config.json").write_text('{"guide-map": {}}\n')
    _git(root, "commit", "-am", "fixup! x")
    return _git(root, "rev-parse", "HEAD")


async def _hands_off_awaiting_confirmation(root):
    """Run a hands-off B1 to a round 2 that awaits its confirmation; return that round's reply."""
    await sdlc_iterate_gate(40, approved_files=["src/**"], auto_accept=True)
    await sdlc_iterate_round(40, write_round(root, round=1))
    await sdlc_iterate_freeze(40)
    return await sdlc_iterate_round(40, write_round(root, round=2, blocking=False))


async def _iterate_verify_round_registered():
    """Dispatch, register and consolidate PR 45's next iterate re-review; return all three replies."""
    dispatch = await sdlc_review(pr_number=45, verify=1, iterate=True)
    token = re.search(r"^Round token: (\w+)$", dispatch, re.M).group(1)
    roles = re.search(r"^Roles: (.+)$", dispatch, re.M).group(1).split(", ")
    registered = await sdlc_review_register(token, [{"role": role, "reviewer": f"{role}-1"} for role in roles])
    return dispatch, registered, await sdlc_review_consolidate(token)


async def _churn_flagged(root):
    """A hands-off run whose staged patch for A1 reverses B1's remediation, flagged; return that sha."""
    await _frozen_after_round_1(root, ("B1", {}), ("A1", {"basis": "rule — \"x\" (`g`)"}))
    await _hands_off()
    sha = _remediate(root, "def run():\n    return 2\n")
    (root / "src/app.py").write_text("def run():\n    return 1\n")
    _git(root, "add", "src/app.py")
    return sha, await sdlc_iterate_churn(40, "A1")


async def _revert_conflicted(root):
    """A hands-off run whose planned revert of B1's remediation conflicted; return its sha."""
    sha = await _planned_revert(root)
    await _hands_off()
    (root / "src/app.py").write_text("def run():\n    return 100\n")
    _git(root, "commit", "-am", "feat: later")
    await sdlc_iterate_revert(40)
    return sha


def _resolve_revert_by_hand(root, sha):
    """Commit the hand-resolved revert of ``sha`` with its trailers."""
    (root / "src/app.py").write_text("def run():\n    return 1\n")
    _git(
        root,
        "commit",
        "-am",
        "fixup! Initial",
        "-m",
        f"This reverts commit {sha}.",
        "-m",
        "Reverts: B1 — regression B2 (revert-on-regression)",
    )


async def _hands_off_residue_hit(root):
    """A hands-off run finalized clean, then a commit whose message is a residue hit; return its short sha."""
    await sdlc_iterate_gate(40, approved_files=["src/**"], auto_accept=True)
    await sdlc_iterate_round(40, write_round(root, round=1, blocking=False))
    await sdlc_iterate_record(40, event="finalize", base=_git(root, "rev-parse", "HEAD"))
    (root / "src/app.py").write_text("def run():\n    return 2\n")
    _git(root, "commit", "-am", "fix: Return two as fixed per review")
    return _git(root, "rev-parse", "--short=7", "HEAD")


@pytest.mark.asyncio
async def test_sdlc_iterate_round_should_write_the_hands_off_gate_and_its_decisions_into_the_ledger(git_repo):
    """Test the ledger records hands-off mode, the overrides and each decision.

    Given:
        A hands-off run gated with a max-remediation-lines override and a
        round 1 holding a gating B1.
    When:
        A no-remediation decision is recorded for B1.
    Then:
        The ledger should be schema 9 and carry auto_accept, the overrides
        and the decision.
    """
    # Arrange
    await sdlc_iterate_gate(
        40, approved_files=["src/**"], auto_accept=True, overrides={"max-remediation-lines": 400}
    )
    await sdlc_iterate_round(40, _write_attributed_round(git_repo, 1, ("B1", {})))

    # Act
    result = await sdlc_iterate_record(
        40, event="auto-accept", kind="no-remediation", id="B1", decision="applied", rationale="Return two"
    )

    # Assert
    data = json.loads(LEDGER.read_text())
    assert result.startswith("recorded")
    assert data["schema"] == 9
    assert data["auto_accept"] is True
    assert data["overrides"] == {"max-remediation-lines": 400}
    assert data["auto_accepted"][0]["kind"] == "no-remediation"
    assert data["auto_accepted"][0]["id"] == "B1"


@pytest.mark.asyncio
async def test_sdlc_iterate_check_should_pass_a_300_line_remediation_under_an_override(git_repo):
    """Test a per-run override raises the diff limit for that run.

    Given:
        A frozen run gated with max-remediation-lines overridden to 400, and
        a remediation adding 300 lines.
    When:
        sdlc_iterate_check is called.
    Then:
        It should answer PASS and leave the run running.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"], overrides={"max-remediation-lines": 400})
    await sdlc_iterate_freeze(40)
    _long_remediation(git_repo)

    # Act
    result = await sdlc_iterate_check(40)

    # Assert
    assert result.startswith("PASS")
    assert load_state()["status"] == "running"


@pytest.mark.asyncio
async def test_sdlc_iterate_check_should_escalate_the_same_remediation_without_the_override(git_repo):
    """Test the 300-line remediation trips the default diff limit.

    Given:
        A frozen run gated with no override, and a remediation adding 300
        lines.
    When:
        sdlc_iterate_check is called.
    Then:
        It should escalate on the scope check's diff limit of 200.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])
    await sdlc_iterate_freeze(40)
    _long_remediation(git_repo)

    # Act
    result = await sdlc_iterate_check(40)

    # Assert
    assert result.startswith("ESCALATE (scope)")
    assert "diff-limit" in result
    assert "300 changed lines exceed max-remediation-lines (200)" in result
    assert load_state()["status"] == "escalated"


@pytest.mark.asyncio
async def test_sdlc_iterate_check_should_hand_a_hands_off_run_a_diff_limit_trip_to_decide(git_repo):
    """Test a hands-off run is handed a scope-only trip rather than escalated.

    Given:
        A frozen hands-off run with no override, and a remediation adding
        300 lines.
    When:
        sdlc_iterate_check is called.
    Then:
        It should answer AUTO-ACCEPT (scope) naming the record call, leave
        the run running and unescalated, and leave the commit unchecked.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"], auto_accept=True)
    await sdlc_iterate_freeze(40)
    sha = _long_remediation(git_repo)

    # Act
    result = await sdlc_iterate_check(40)

    # Assert
    state = load_state()
    assert result.startswith(f"AUTO-ACCEPT (scope): {sha[:12]} trips only the scope check")
    assert "diff-limit" in result
    assert f'kind="scope", id="{sha[:12]}"' in result
    assert state["status"] == "running"
    assert state["escalation"] is None
    assert sha not in state["checked"]


@pytest.mark.asyncio
async def test_sdlc_iterate_record_should_accept_a_scope_trip_and_mark_it_checked(git_repo):
    """Test an accepted scope trip is recorded and its commit marked checked.

    Given:
        A frozen hands-off run and a remediation touching a file outside the
        approved set.
    When:
        A scope decision of accepted is recorded for the commit.
    Then:
        It should answer recorded, mark the commit checked, and record the
        decision, leaving the run running.
    """
    # Arrange
    await _frozen_after_round_1(git_repo, ("B1", {}))
    await _hands_off()
    sha = _out_of_scope(git_repo)

    # Act
    result = await sdlc_iterate_record(
        40, event="auto-accept", kind="scope", id=sha[:12], decision="accepted", rationale="the notes document the fix"
    )

    # Assert
    state = load_state()
    assert result.startswith("recorded")
    assert sha in state["checked"]
    entry = state["auto_accepted"][-1]
    assert (entry["kind"], entry["id"], entry["decision"]) == ("scope", sha[:12], "accepted")
    assert state["status"] == "running"


@pytest.mark.asyncio
async def test_sdlc_iterate_record_should_revert_a_scope_trip_decided_reverted(git_repo):
    """Test a scope trip decided reverted is reverted as a fixup of the same target.

    Given:
        A frozen hands-off run and a remediation touching a file outside the
        approved set.
    When:
        A scope decision of reverted is recorded for the commit.
    Then:
        It should revert the commit with a fixup subject naming it, remove
        the file, and mark both the commit and its revert checked.
    """
    # Arrange
    await _frozen_after_round_1(git_repo, ("B1", {}))
    await _hands_off()
    sha = _out_of_scope(git_repo)

    # Act
    result = await sdlc_iterate_record(
        40, event="auto-accept", kind="scope", id=sha[:12], decision="reverted", rationale="not needed"
    )

    # Assert
    state = load_state()
    head = _git(git_repo, "rev-parse", "HEAD")
    message = _git(git_repo, "log", "-1", "--format=%B")
    assert result.startswith(f"recorded Reverted {sha[:7]} → ")
    assert "try the next remediation" in result
    assert not (git_repo / "docs/notes.md").exists()
    assert f"This reverts commit {sha}." in message
    assert message.splitlines()[0] == "fixup! Initial"
    assert sha in state["checked"]
    assert head in state["checked"]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["config", "clean"])
async def test_sdlc_iterate_record_should_refuse_a_scope_decision_on_a_commit_the_judge_trips(git_repo, case):
    """Test a scope decision is refused for a commit that is not a scope-only trip.

    Given:
        A frozen hands-off run and either a commit editing the frozen config
        (judge and scope trip) or an in-scope remediation (nothing trips).
    When:
        A scope decision of accepted is recorded for HEAD.
    Then:
        It should answer "Event not recorded:" saying the commit does not
        trip only the scope check, telling the judge's case to escalate,
        and record nothing, leaving git untouched.
    """
    # Arrange
    await _frozen_after_round_1(git_repo, ("B1", {}))
    await _hands_off()
    if case == "config":
        sha = _commit_frozen_config(git_repo)
    else:
        sha = _remediate(git_repo, "def run():\n    return 2\n")
    status = _git(git_repo, "status", "--porcelain")

    # Act
    result = await sdlc_iterate_record(
        40, event="auto-accept", kind="scope", id=sha, decision="accepted", rationale="r"
    )

    # Assert
    assert result.startswith(f"Event not recorded: {sha} does not trip only the scope check")
    assert ("(the frozen judge trips: escalate it)" in result) is (case == "config")
    assert load_state()["auto_accepted"] == []
    assert _git(git_repo, "rev-parse", "HEAD") == sha
    assert _git(git_repo, "status", "--porcelain") == status


@pytest.mark.asyncio
async def test_sdlc_iterate_record_should_refuse_a_scope_decision_on_a_checked_commit(git_repo):
    """Test a scope trip is decided only once.

    Given:
        A frozen hands-off run whose out-of-scope remediation was accepted.
    When:
        The same scope decision is recorded again.
    Then:
        It should say the commit is already checked and keep one decision.
    """
    # Arrange
    await _frozen_after_round_1(git_repo, ("B1", {}))
    await _hands_off()
    sha = _out_of_scope(git_repo)
    await sdlc_iterate_record(
        40, event="auto-accept", kind="scope", id=sha[:12], decision="accepted", rationale="r"
    )

    # Act
    result = await sdlc_iterate_record(
        40, event="auto-accept", kind="scope", id=sha[:12], decision="accepted", rationale="r"
    )

    # Assert
    assert "is already checked; there is no scope trip to decide." in result
    assert len(load_state()["auto_accepted"]) == 1


@pytest.mark.asyncio
async def test_sdlc_iterate_record_should_refuse_a_scope_decision_before_the_freeze(git_repo):
    """Test a scope decision needs the round-1 manifest.

    Given:
        A hands-off run gated but not frozen, and an out-of-scope commit.
    When:
        A scope decision of accepted is recorded.
    Then:
        It should refuse as not-frozen and record nothing.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"], auto_accept=True)
    sha = _out_of_scope(git_repo)

    # Act
    with pytest.raises(Refusal) as refused:
        await sdlc_iterate_record(
            40, event="auto-accept", kind="scope", id=sha[:12], decision="accepted", rationale="r"
        )

    # Assert
    assert refused.value.code == "not-frozen"
    assert load_state()["auto_accepted"] == []


@pytest.mark.asyncio
async def test_sdlc_iterate_round_should_hold_the_round_on_an_undecided_scope_trip_when_hands_off(git_repo):
    """Test the round tool hands an unchecked scope-only trip back to be decided.

    Given:
        A frozen hands-off run, an unchecked out-of-scope remediation, and a
        written round 2.
    When:
        sdlc_iterate_round is called.
    Then:
        It should answer AUTO-ACCEPT (scope) and say to call the round again,
        record no round, keep the run running and leave the commit unchecked.
    """
    # Arrange
    await _frozen_after_round_1(git_repo, ("B1", {}))
    await _hands_off()
    sha = _out_of_scope(git_repo)
    path = _write_attributed_round(git_repo, 2, ("B1", {}))

    # Act
    result = await sdlc_iterate_round(40, path)

    # Assert
    state = load_state()
    assert result.startswith(f"AUTO-ACCEPT (scope): {sha[:12]}")
    assert "Then call sdlc_iterate_round again." in result
    assert len(state["rounds"]) == 1
    assert state["status"] == "running"
    assert sha not in state["checked"]


@pytest.mark.asyncio
async def test_sdlc_iterate_round_should_fold_the_round_in_once_the_scope_trip_is_decided(git_repo):
    """Test the round is recorded once its scope trip has a decision.

    Given:
        A hands-off run whose round 2 was held on an out-of-scope commit,
        then that commit accepted.
    When:
        sdlc_iterate_round is called again.
    Then:
        It should fold round 2 in with a continue verdict.
    """
    # Arrange
    await _frozen_after_round_1(git_repo, ("B1", {}))
    await _hands_off()
    sha = _out_of_scope(git_repo)
    path = _write_attributed_round(git_repo, 2, ("B1", {}))
    await sdlc_iterate_round(40, path)
    await sdlc_iterate_record(
        40, event="auto-accept", kind="scope", id=sha[:12], decision="accepted", rationale="r"
    )

    # Act
    result = await sdlc_iterate_round(40, path)

    # Assert
    assert result.splitlines()[0].startswith("continue — next:")
    assert len(load_state()["rounds"]) == 2


@pytest.mark.asyncio
async def test_sdlc_iterate_check_should_still_escalate_a_frozen_judge_commit_when_hands_off(git_repo):
    """Test hands-off mode never resolves a frozen-judge trip.

    Given:
        A frozen hands-off run and a remediation adding a noqa suppression.
    When:
        sdlc_iterate_check is called on it.
    Then:
        It should escalate frozen-judge naming suppression-added, resumable
        at the check of that commit.
    """
    # Arrange
    await _frozen_after_round_1(git_repo, ("B1", {}))
    await _hands_off()
    sha = _remediate(git_repo, "def run():\n    return 1  # noqa\n")

    # Act
    result = await sdlc_iterate_check(40, sha)

    # Assert
    state = load_state()
    assert result.startswith("ESCALATE (frozen-judge)")
    assert "suppression-added" in result
    assert state["status"] == "escalated"
    assert state["escalation"]["resume_step"] == f"remediation-check {sha}"


@pytest.mark.asyncio
async def test_sdlc_iterate_check_should_still_escalate_judge_and_scope_together_when_hands_off(git_repo):
    """Test a commit tripping both the judge and the scope check still escalates.

    Given:
        A frozen hands-off run and a commit editing the frozen config.
    When:
        sdlc_iterate_check is called on it.
    Then:
        It should escalate frozen-judge+scope and not offer an auto-accept.
    """
    # Arrange
    await _frozen_after_round_1(git_repo, ("B1", {}))
    await _hands_off()
    sha = _commit_frozen_config(git_repo)

    # Act
    result = await sdlc_iterate_check(40, sha)

    # Assert
    assert result.startswith("ESCALATE (frozen-judge+scope)")
    assert "AUTO-ACCEPT" not in result
    assert load_state()["status"] == "escalated"


@pytest.mark.asyncio
async def test_sdlc_iterate_round_should_still_escalate_an_unchecked_frozen_judge_commit_when_hands_off(git_repo):
    """Test the round's sweep still escalates a judge trip on a hands-off run.

    Given:
        A frozen hands-off run, an unchecked commit editing the frozen
        config, and a written round 2.
    When:
        sdlc_iterate_round is called.
    Then:
        It should escalate frozen-judge+scope, resumable at that commit's
        check, and record no round.
    """
    # Arrange
    await _frozen_after_round_1(git_repo, ("B1", {}))
    await _hands_off()
    sha = _commit_frozen_config(git_repo)
    path = write_round(git_repo, round=2)

    # Act
    result = await sdlc_iterate_round(40, path)

    # Assert
    state = load_state()
    assert result.startswith("ESCALATE (frozen-judge+scope)")
    assert state["status"] == "escalated"
    assert state["escalation"]["resume_step"] == f"remediation-check {sha}"
    assert len(state["rounds"]) == 1


@pytest.mark.asyncio
async def test_sdlc_iterate_churn_should_answer_auto_accept_for_a_reversing_patch_when_hands_off(git_repo):
    """Test a hands-off run is handed churn to decide rather than escalated.

    Given:
        A frozen hands-off run, a remediation of B1, and a staged patch for
        A1 undoing it.
    When:
        sdlc_iterate_churn is called for A1.
    Then:
        It should answer AUTO-ACCEPT (churn) naming the record call, keep
        the run running, and flag A1 unadmitted.
    """
    # Arrange
    await _frozen_after_round_1(git_repo, ("B1", {}), ("A1", {"basis": "rule — \"x\" (`g`)"}))
    await _hands_off()
    sha = _remediate(git_repo, "def run():\n    return 2\n")
    (git_repo / "src/app.py").write_text("def run():\n    return 1\n")
    _git(git_repo, "add", "src/app.py")

    # Act
    result = await sdlc_iterate_churn(40, "A1")

    # Assert
    state = load_state()
    assert result.startswith(f"AUTO-ACCEPT (churn): the staged patch for A1 reverses {sha[:7]}")
    assert 'kind="churn", id="A1"' in result
    assert state["status"] == "running"
    assert state["escalation"] is None
    assert [(c["finding"], c["admitted"], c["commit"]) for c in state["churn"]] == [("A1", False, sha)]


@pytest.mark.asyncio
async def test_sdlc_iterate_round_should_escalate_churn_left_undecided_when_hands_off(git_repo):
    """Test a round recorded over undecided churn escalates.

    Given:
        A hands-off run whose churn on A1 was flagged with no decision
        recorded, the staged patch discarded, and a written round 2.
    When:
        sdlc_iterate_round is called.
    Then:
        It should escalate auto-accept-unrecorded naming A1, resumable at
        remediation, and record no round.
    """
    # Arrange
    await _churn_flagged(git_repo)
    _git(git_repo, "reset", "--hard")
    path = _write_attributed_round(git_repo, 2, ("B1", {}), ("A1", {"basis": "rule — \"x\" (`g`)"}))

    # Act
    result = await sdlc_iterate_round(40, path)

    # Assert
    state = load_state()
    assert result.startswith("ESCALATE (auto-accept-unrecorded): churn was flagged on A1")
    assert state["escalation"]["reason"] == "auto-accept-unrecorded"
    assert state["escalation"]["resume_step"] == "remediate"
    assert len(state["rounds"]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["accepted", "dropped"])
async def test_sdlc_iterate_round_should_proceed_once_the_churn_is_decided(git_repo, decision):
    """Test a decided churn lets the next round be recorded.

    Given:
        A hands-off run whose churn on A1 was flagged, then decided accepted
        (the patch committed) or dropped (the patch discarded), and a
        written round 2.
    When:
        sdlc_iterate_round is called.
    Then:
        The decision should be recorded and the round folded in without an
        escalation.
    """
    # Arrange
    await _churn_flagged(git_repo)
    recorded = await sdlc_iterate_record(
        40, event="auto-accept", kind="churn", id="A1", decision=decision, rationale="r"
    )
    if decision == "accepted":
        _git(git_repo, "commit", "-m", "fixup! Initial\n\nRemediates: A1")
    else:
        _git(git_repo, "reset", "--hard")
    path = _write_attributed_round(git_repo, 2, ("B1", {}), ("A1", {"basis": "rule — \"x\" (`g`)"}))

    # Act
    result = await sdlc_iterate_round(40, path)

    # Assert
    assert recorded.startswith("recorded")
    assert not result.splitlines()[0].startswith("ESCALATE")
    assert len(load_state()["rounds"]) == 2


@pytest.mark.asyncio
async def test_sdlc_iterate_revert_should_hand_a_conflict_to_a_hands_off_run_to_resolve(git_repo):
    """Test a conflicting revert on a hands-off run is aborted and handed back, not escalated.

    Given:
        A hands-off run with a planned revert of B1's remediation, then a
        later commit rewriting the same line.
    When:
        sdlc_iterate_revert is called.
    Then:
        It should answer AUTO-ACCEPT (revert-conflict) naming the record
        call, keep the run running with the revert still planned, and leave
        HEAD and the tree as they were.
    """
    # Arrange
    sha = await _planned_revert(git_repo)
    await _hands_off()
    (git_repo / "src/app.py").write_text("def run():\n    return 100\n")
    _git(git_repo, "commit", "-am", "feat: later")
    head = _git(git_repo, "rev-parse", "HEAD")

    # Act
    result = await sdlc_iterate_revert(40)

    # Assert
    state = load_state()
    assert result.startswith(f"AUTO-ACCEPT (revert-conflict): reverting {sha[:7]} conflicted and was aborted")
    assert f'kind="revert-conflict", id="{sha[:7]}"' in result
    assert state["status"] == "running"
    assert [p["commit"] for p in state["pending_reverts"]] == [sha[:7]]
    assert _git(git_repo, "rev-parse", "HEAD") == head
    assert _git(git_repo, "status", "--porcelain", "--", "src") == ""


@pytest.mark.asyncio
async def test_sdlc_iterate_record_should_record_a_hand_resolved_revert(git_repo):
    """Test a hand-resolved revert is recorded as the planned revert.

    Given:
        A hands-off run whose planned revert conflicted, then resolved by
        hand and checked.
    When:
        A revert-conflict decision of resolved is recorded, then
        sdlc_iterate_revert is called.
    Then:
        The revert should be recorded at HEAD, nothing left planned, the
        decision recorded, and nothing left to revert.
    """
    # Arrange
    sha = await _revert_conflicted(git_repo)
    _resolve_revert_by_hand(git_repo, sha)
    head = _git(git_repo, "rev-parse", "HEAD")
    check = await sdlc_iterate_check(40, "HEAD")
    assert check.startswith("PASS")

    # Act
    result = await sdlc_iterate_record(
        40, event="auto-accept", kind="revert-conflict", id=sha[:7], decision="resolved", rationale="kept the later return"
    )
    again = await sdlc_iterate_revert(40)

    # Assert
    state = load_state()
    assert result.startswith("recorded")
    assert [r["commit"] for r in state["reverts"]] == [sha]
    assert state["reverts"][0]["revert_commit"] == head
    assert state["pending_reverts"] == []
    assert state["auto_accepted"][-1]["kind"] == "revert-conflict"
    assert again == "Nothing to revert."


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["unchecked", "not-a-revert", "unplanned"])
async def test_sdlc_iterate_record_should_refuse_a_revert_conflict_decision_it_cannot_verify(git_repo, case):
    """Test a revert-conflict decision is refused unless HEAD is the checked revert of a planned commit.

    Given:
        A hands-off run whose planned revert conflicted, then either the
        resolution committed but not checked, an unrelated commit checked,
        or a decision naming no planned revert.
    When:
        The revert-conflict decision is recorded.
    Then:
        It should answer "Event not recorded:" naming why, keep the revert
        planned and record no decision.
    """
    # Arrange
    sha = await _revert_conflicted(git_repo)
    decision_id = sha[:7]
    if case == "unchecked":
        _resolve_revert_by_hand(git_repo, sha)
        fragment = 'check the resolved revert first: sdlc_iterate_check(40, "HEAD")'
    elif case == "not-a-revert":
        (git_repo / "src/app.py").write_text("def run():\n    return 1\n")
        _git(git_repo, "commit", "-am", "feat: other")
        await sdlc_iterate_check(40, "HEAD")
        fragment = f"HEAD is not the revert of {sha[:7]}"
    else:
        decision_id = "deadbee"
        fragment = "deadbee names no planned revert."
    pending = load_state()["pending_reverts"]

    # Act
    result = await sdlc_iterate_record(
        40, event="auto-accept", kind="revert-conflict", id=decision_id, decision="resolved", rationale="r"
    )

    # Assert
    state = load_state()
    assert result.startswith("Event not recorded:")
    assert fragment in result
    assert state["pending_reverts"] == pending
    assert state["auto_accepted"] == []


@pytest.mark.asyncio
async def test_sdlc_iterate_record_should_record_a_resolved_autosquash_conflict(git_repo):
    """Test a resolved autosquash conflict naming a commit is recorded.

    Given:
        A frozen hands-off run.
    When:
        An autosquash-conflict decision of resolved is recorded for HEAD.
    Then:
        It should answer recorded and record the decision.
    """
    # Arrange
    await _frozen_after_round_1(git_repo, ("B1", {}))
    await _hands_off()

    # Act
    result = await sdlc_iterate_record(
        40,
        event="auto-accept",
        kind="autosquash-conflict",
        id=_git(git_repo, "rev-parse", "HEAD"),
        decision="resolved",
        rationale="kept both hunks",
    )

    # Assert
    assert result.startswith("recorded")
    assert load_state()["auto_accepted"][-1]["kind"] == "autosquash-conflict"


@pytest.mark.asyncio
async def test_sdlc_iterate_record_should_refuse_an_autosquash_conflict_naming_no_commit(git_repo):
    """Test an autosquash-conflict decision must name a commit.

    Given:
        A frozen hands-off run.
    When:
        An autosquash-conflict decision is recorded for an id naming no
        commit.
    Then:
        It should answer "Event not recorded:" and record nothing.
    """
    # Arrange
    await _frozen_after_round_1(git_repo, ("B1", {}))
    await _hands_off()

    # Act
    result = await sdlc_iterate_record(
        40, event="auto-accept", kind="autosquash-conflict", id="no-such-commit", decision="resolved", rationale="r"
    )

    # Assert
    assert result.startswith("Event not recorded:")
    assert load_state()["auto_accepted"] == []


@pytest.mark.asyncio
async def test_sdlc_iterate_round_should_tell_a_hands_off_run_to_answer_the_confirmation_itself(git_repo):
    """Test a hands-off confirm verdict sends the agent to answer the confirmation itself.

    Given:
        A hands-off run whose gated B1 vanished in round 2.
    When:
        Round 2 is recorded.
    Then:
        Its verdict should be confirm with the hands-off step 8 and name B1.
    """
    # Act
    result = await _hands_off_awaiting_confirmation(git_repo)

    # Assert
    assert result.splitlines()[0].startswith(
        "confirm — next: step 8 (hands-off): answer each Confirm: line yourself"
    )
    assert "Confirm: `B1` — re-tiered (removal)" in result


@pytest.mark.asyncio
async def test_sdlc_iterate_record_should_continue_after_a_hands_off_confirmation(git_repo):
    """Test a hands-off confirmation always continues to a round that checks it.

    Given:
        A hands-off run awaiting confirmation of B1, with a confirmed
        decision recorded for it.
    When:
        The confirm event confirms B1.
    Then:
        It should answer continue, keep the run running and leave nothing
        to confirm.
    """
    # Arrange
    await _hands_off_awaiting_confirmation(git_repo)
    await sdlc_iterate_record(
        40, event="auto-accept", kind="confirm", id="B1", decision="confirmed", rationale="pinned by test_run"
    )

    # Act
    result = await sdlc_iterate_record(40, event="confirm", confirmed=["B1"])

    # Assert
    state = load_state()
    assert result.startswith("continue")
    assert state["status"] == "running"
    assert state["to_confirm"] == []


@pytest.mark.asyncio
async def test_sdlc_iterate_record_should_refuse_a_clean_finish_while_a_decision_awaits_a_round(git_repo):
    """Test a hands-off decision no round has reviewed blocks a clean finish.

    Given:
        A hands-off run that answered its own confirmation of B1 and was
        finalized at HEAD, with no round since.
    When:
        A clean finish is recorded.
    Then:
        It should refuse naming the confirm decision and leave the run
        unended.
    """
    # Arrange
    await _hands_off_awaiting_confirmation(git_repo)
    await sdlc_iterate_record(
        40, event="auto-accept", kind="confirm", id="B1", decision="confirmed", rationale="r"
    )
    await sdlc_iterate_record(40, event="confirm", confirmed=["B1"])
    await sdlc_iterate_record(40, event="finalize", base=_git(git_repo, "rev-parse", "HEAD"))

    # Act
    result = await sdlc_iterate_record(40, event="finish", condition="clean")

    # Assert
    assert result.startswith(
        "Event not recorded: The run cannot finish clean while a hands-off decision awaits "
        "a review round: confirm `B1` (confirmed)"
    )
    assert load_state()["ended"] is None


@pytest.mark.asyncio
async def test_sdlc_iterate_record_should_finish_clean_once_a_round_reviewed_the_decisions(git_repo):
    """Test a hands-off run finishes clean once a round follows its decisions.

    Given:
        A hands-off run that answered its own confirmation of B1, then a
        clean round 3, finalized at HEAD.
    When:
        A clean finish is recorded.
    Then:
        It should answer finished and end the run clean.
    """
    # Arrange
    await _hands_off_awaiting_confirmation(git_repo)
    await sdlc_iterate_record(
        40, event="auto-accept", kind="confirm", id="B1", decision="confirmed", rationale="r"
    )
    await sdlc_iterate_record(40, event="confirm", confirmed=["B1"])
    verdict = await sdlc_iterate_round(40, write_round(git_repo, round=3, blocking=False))
    assert verdict.splitlines()[0].startswith("clean")
    await sdlc_iterate_record(40, event="finalize", base=_git(git_repo, "rev-parse", "HEAD"))

    # Act
    result = await sdlc_iterate_record(40, event="finish", condition="clean")

    # Assert
    assert result.startswith("finished")
    assert load_state()["ended"]["condition"] == "clean"


@pytest.mark.asyncio
async def test_sdlc_iterate_record_should_finish_clean_over_an_accepted_residue_hit(git_repo):
    """Test an accepted residue hit no longer refuses a clean finish and is listed.

    Given:
        A hands-off run finalized clean, a commit whose message says it was
        fixed per review, and that hit accepted.
    When:
        A clean finish is recorded.
    Then:
        It should finish clean and list the hit as accepted under hands-off
        mode.
    """
    # Arrange
    sha7 = await _hands_off_residue_hit(git_repo)
    recorded = await sdlc_iterate_record(
        40,
        event="auto-accept",
        kind="residue",
        id=f"commit {sha7}",
        decision="accepted",
        rationale="the phrase is the user's own",
    )
    assert recorded.startswith("recorded")

    # Act
    result = await sdlc_iterate_record(40, event="finish", condition="clean")

    # Assert
    assert result.startswith("finished\nResidue: 1 hit(s) accepted under hands-off mode:")
    assert f"commit {sha7}: phrase `fixed per` — fix: Return two as fixed per review" in result.splitlines()
    assert load_state()["ended"]["condition"] == "clean"


@pytest.mark.asyncio
async def test_sdlc_iterate_record_should_refuse_a_residue_decision_for_a_location_with_no_hit(git_repo):
    """Test a residue decision must name a current hit's location.

    Given:
        A hands-off run finalized clean, then a commit carrying a residue hit.
    When:
        A residue decision is recorded for a location with no hit.
    Then:
        It should answer that the location is not a current hit.
    """
    # Arrange
    await _hands_off_residue_hit(git_repo)

    # Act
    result = await sdlc_iterate_record(
        40, event="auto-accept", kind="residue", id="src/app.py:9", decision="accepted", rationale="r"
    )

    # Assert
    assert result == "Event not recorded: src/app.py:9 is not the location of a current residue hit."


@pytest.mark.asyncio
async def test_sdlc_review_register_should_seed_the_hands_off_decisions_into_an_iterate_rereview(git_repo, mocker):
    """Test the next iterate re-review is seeded with the decisions made since the last round.

    Given:
        A frozen hands-off run with a no-remediation decision for B1.
    When:
        The next iterate re-review is dispatched, registered and
        consolidated.
    Then:
        The register and consolidate returns should each carry an
        Auto-accepted line naming the decision; the dispatch should not.
    """
    # Arrange
    _fake_gh(mocker)
    await _frozen_after_round_1(git_repo, ("B1", {}))
    await _hands_off()
    await sdlc_iterate_record(
        40, event="auto-accept", kind="no-remediation", id="B1", decision="applied", rationale="Return two from run"
    )

    # Act
    dispatch, registered, consolidated = await _iterate_verify_round_registered()

    # Assert
    pattern = r"^Auto-accepted \(decisions the loop made without the user.*$"
    for reply in (registered, consolidated):
        line = re.search(pattern, reply, re.M)
        assert line
        assert "`no-remediation` B1 applied — Return two from run" in line.group(0)
    assert not re.search(pattern, dispatch, re.M)


@pytest.mark.asyncio
async def test_sdlc_review_consolidate_should_not_seed_a_finalize_pass_decision(git_repo, mocker):
    """Test a finalize-pass decision is not seeded into a review round.

    Given:
        A frozen hands-off run with only an autosquash-conflict decision.
    When:
        The next iterate re-review is dispatched, registered and
        consolidated.
    Then:
        Neither the register nor the consolidate return should carry an
        Auto-accepted line.
    """
    # Arrange
    _fake_gh(mocker)
    await _frozen_after_round_1(git_repo, ("B1", {}))
    await _hands_off()
    await sdlc_iterate_record(
        40,
        event="auto-accept",
        kind="autosquash-conflict",
        id=_git(git_repo, "rev-parse", "HEAD"),
        decision="resolved",
        rationale="r",
    )

    # Act
    _, registered, consolidated = await _iterate_verify_round_registered()

    # Assert
    assert not re.search(r"^Auto-accepted", registered, re.M)
    assert not re.search(r"^Auto-accepted", consolidated, re.M)


@pytest.mark.asyncio
async def test_sdlc_implement_should_direct_a_hands_off_remediator_to_write_its_own_remediation(git_repo, mocker):
    """Test the remediator of a hands-off run is told to write its own remediation.

    Given:
        A frozen hands-off run with B1 open.
    When:
        sdlc_implement is called for the PR with iterate=True.
    Then:
        It should return the feedback skill with an Auto-accept: on
        directive naming the no-remediation and no-alternative kinds.
    """
    # Arrange
    await _frozen_after_round_1(git_repo, ("B1", {}))
    await _hands_off()
    _fake_gh(mocker)

    # Act
    result = await sdlc_implement(45, iterate=True)

    # Assert
    assert "# Implement Feedback Skill" in result
    assert re.search(r"^Auto-accept: on — the run is hands-off", result, re.M)
    assert 'kind="no-remediation"|"no-alternative"' in result


@pytest.mark.asyncio
async def test_sdlc_implement_should_carry_no_auto_accept_directive_on_an_attended_run(git_repo, mocker):
    """Test an attended run's remediator gets no auto-accept directive.

    Given:
        A frozen run that is not hands-off, with B1 open.
    When:
        sdlc_implement is called for the PR with iterate=True.
    Then:
        It should carry no Auto-accept: line.
    """
    # Arrange
    await _frozen_after_round_1(git_repo, ("B1", {}))
    _fake_gh(mocker)

    # Act
    result = await sdlc_implement(45, iterate=True)

    # Assert
    assert "# Implement Feedback Skill" in result
    assert not re.search(r"^Auto-accept:", result, re.M)
