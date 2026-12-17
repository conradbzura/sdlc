"""Attribute findings, find hints and measure churn in real repositories.

Origin is a counterfactual question about earlier commits, so each test
builds the history that answers it — a previous round's head, then
remediation commits with `Remediates:` trailers, one of which introduces the
finding — and asks `attribution` exactly as `sdlc_iterate_origin` does.
"""

from __future__ import annotations

import subprocess
import tempfile
from pathlib import Path

import pytest

from sdlc import attribution
from sdlc.attribution import OriginRequest
from skill_text import GIT_ENV

pytestmark = pytest.mark.integration

_ENV = {"PATH": "/usr/bin:/bin:/usr/local/bin", **GIT_ENV}

_APP = "".join(f"line {i}\n" for i in range(1, 11))

# Exit 1 when the defect holds (the tree's app has a BUG line), 0 otherwise.
_ARTIFACT = "if grep -q BUG src/app.py; then exit 1; fi; exit 0"


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=cwd, env=_ENV, capture_output=True, text=True)
    assert result.returncode == 0, f"git {args}: {result.stderr}"
    return result.stdout.strip()


def _commit(repo: Path, files: dict[str, str], message: str) -> str:
    for name, content in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _app(**lines: str) -> str:
    """The app with the numbered lines replaced (``l3="BUG"``)."""
    rows = [f"line {i}" for i in range(1, 11)]
    for key, value in lines.items():
        rows[int(key[1:]) - 1] = value
    return "".join(f"{row}\n" for row in rows)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A repository whose first commit stands for the previous round's head.

    Throwaway trees go under the test's own temporary directory.
    """
    for key, value in GIT_ENV.items():
        monkeypatch.setenv(key, value)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-b", "main")
    _commit(work, {"src/app.py": _APP, "README.md": "# App\n"}, "Initial")
    return work


@pytest.fixture
def history(repo):
    """Three remediation commits after the previous head; the second adds a BUG at line 5."""
    previous = _git(repo, "rev-parse", "HEAD")
    c1 = _commit(repo, {"README.md": "# App\n\nDocs.\n"}, "fixup! docs\n\nRemediates: A1")
    c2 = _commit(repo, {"src/app.py": _app(l5="BUG")}, "fixup! feat\n\nRemediates: B2")
    c3 = _commit(repo, {"src/app.py": _app(l5="BUG", l9="nine")}, "fixup! feat\n\nRemediates: B3")
    return previous, [c1, c2, c3]


def _judge(request: OriginRequest, repo: Path, previous: str, round: int = 3) -> tuple[str, int]:
    """Answer the tool's probes as a consolidator would, by reading each tree.

    Returns the settled origin and how many probes were asked.
    """
    probes = 0
    while True:
        step, value, where = attribution.attribute(repo, request, previous_head=previous, round=round)
        if step == "origin":
            return value, probes
        probes += 1
        assert probes < 20, "the probe protocol did not terminate"
        request.held[value] = "BUG" in (Path(where) / "src/app.py").read_text()


# ---------------------------------------------------------------------------
# attribute: what cannot be established
# ---------------------------------------------------------------------------


def test_attribute_should_call_every_round_1_finding_baseline(repo):
    """Test round 1 is the baseline by definition.

    Given:
        Any finding in round 1, with no previous head.
    When:
        attribute is called.
    Then:
        It should return the origin baseline.
    """
    # Act
    result = attribution.attribute(repo, OriginRequest("B1", "`src/app.py:1`"), previous_head=None, round=1)

    # Assert
    assert result == ("origin", "baseline", None)


def test_attribute_should_be_undetermined_without_a_previous_head(repo):
    """Test a round with no recorded previous head cannot be attributed.

    Given:
        Round 2 and no head recorded for round 1.
    When:
        attribute is called.
    Then:
        It should return undetermined naming the missing head.
    """
    # Act
    result = attribution.attribute(repo, OriginRequest("B1", "`src/app.py:1`"), previous_head=None, round=2)

    # Assert
    assert result == ("origin", "undetermined (no head recorded for the previous round)", None)


def test_attribute_should_be_undetermined_on_a_dirty_tree(repo, history):
    """Test uncommitted work makes the counterfactual unanswerable.

    Given:
        A modified tracked file.
    When:
        attribute is called.
    Then:
        It should return undetermined (dirty tree).
    """
    # Arrange
    previous, _ = history
    (repo / "README.md").write_text("edited\n")

    # Act
    result = attribution.attribute(repo, OriginRequest("B9", "`src/app.py:5`"), previous_head=previous, round=3)

    # Assert
    assert result == ("origin", "undetermined (dirty tree)", None)


def test_attribute_should_ignore_the_loops_own_artifacts_when_testing_the_tree(repo, history):
    """Test review documents and the iterate state do not make the tree dirty.

    Given:
        Untracked files under .sdlc/reviews and .sdlc/iterate only.
    When:
        attribute is called for a finding with no line and no artifact.
    Then:
        It should reach the reference check rather than report a dirty tree.
    """
    # Arrange
    previous, _ = history
    for name in (".sdlc/reviews/issue-#1/review-1.md", ".sdlc/iterate/issue-#1/state.json"):
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text("x\n")

    # Act
    result = attribution.attribute(repo, OriginRequest("B9", "`src/app.py`"), previous_head=previous, round=3)

    # Assert
    assert result == ("origin", "undetermined (no line and no artifact)", None)


def test_attribute_should_be_undetermined_when_the_previous_head_is_missing(repo):
    """Test a previous head the repository does not hold is named.

    Given:
        A previous head sha that is no commit in a full clone.
    When:
        attribute is called.
    Then:
        It should return undetermined naming the head as not found.
    """
    # Act
    result = attribution.attribute(repo, OriginRequest("B1", "`src/app.py:1`"), previous_head="0" * 40, round=2)

    # Assert
    assert result == ("origin", "undetermined (previous head 0000000 not found)", None)


def test_attribute_should_be_undetermined_in_a_shallow_clone(repo, history, tmp_path):
    """Test a shallow clone that lacks the previous head says so.

    Given:
        A depth-1 clone of the history, which does not hold the previous head.
    When:
        attribute is called there.
    Then:
        It should return undetermined (shallow clone).
    """
    # Arrange
    previous, _ = history
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "--depth", "1", f"file://{repo}", str(clone))

    # Act
    result = attribution.attribute(clone, OriginRequest("B1", "`src/app.py:5`"), previous_head=previous, round=3)

    # Assert
    assert result == ("origin", "undetermined (shallow clone)", None)


def test_attribute_should_be_undetermined_without_a_line_or_artifact(repo, history):
    """Test a file-level finding with no artifact has nothing to check.

    Given:
        A rule finding referencing a whole file, no artifact.
    When:
        attribute is called.
    Then:
        It should return undetermined (no line and no artifact).
    """
    # Arrange
    previous, _ = history

    # Act
    result = attribution.attribute(
        repo, OriginRequest("A4", "`src/app.py`", basis="rule"), previous_head=previous, round=3
    )

    # Assert
    assert result == ("origin", "undetermined (no line and no artifact)", None)


def test_attribute_should_be_undetermined_for_a_cross_cutting_finding_that_is_no_omission(repo, history):
    """Test a cross-cutting reference is not issue-level for attribution.

    Given:
        A rule finding referencing "(cross-cutting — no single line)", not an
        omission, with no artifact, in round 2.
    When:
        attribute is called.
    Then:
        It should return undetermined (no line and no artifact), not baseline.
    """
    # Arrange
    previous, _ = history
    request = OriginRequest("A9", "(cross-cutting — no single line)", basis="rule", omission=False)

    # Act
    result = attribution.attribute(repo, request, previous_head=previous, round=2)

    # Assert
    assert result == ("origin", "undetermined (no line and no artifact)", None)


@pytest.mark.parametrize("reference", ["issue acceptance criterion #2", "(cross-cutting — no single line)"])
def test_attribute_should_call_an_issue_level_or_omission_finding_baseline(repo, history, reference):
    """Test omissions and issue-level findings name no earlier code.

    Given:
        An issue-level finding, and an omission with a cross-cutting reference.
    When:
        attribute is called.
    Then:
        It should return baseline.
    """
    # Arrange
    previous, _ = history
    omission = reference.startswith("(")

    # Act
    result = attribution.attribute(
        repo, OriginRequest("B7", reference, basis="criterion", omission=omission), previous_head=previous, round=3
    )

    # Assert
    assert result == ("origin", "baseline", None)


def test_attribute_should_call_an_omission_baseline_when_no_commit_deleted_its_code(repo, history):
    """Test an omission in a file no remediation deleted lines from is baseline.

    Given:
        An omission referencing README.md, which the commits only added to.
    When:
        attribute is called.
    Then:
        It should return baseline.
    """
    # Arrange
    previous, _ = history

    # Act
    result = attribution.attribute(
        repo, OriginRequest("B7", "`README.md`", basis="criterion", omission=True), previous_head=previous, round=3
    )

    # Assert
    assert result == ("origin", "baseline", None)


def test_attribute_should_check_an_omission_whose_code_a_commit_deleted(repo, history):
    """Test an omission in a file a remediation deleted lines from is checked.

    Given:
        An omission referencing src/app.py, from which a commit removed line 5.
    When:
        attribute is called with no answers.
    Then:
        It should ask about the previous head's tree rather than call it baseline.
    """
    # Arrange
    previous, _ = history

    # Act
    step, sha, where = attribution.attribute(
        repo, OriginRequest("B7", "`src/app.py`", basis="criterion", omission=True), previous_head=previous, round=3
    )

    # Assert
    assert (step, sha) == ("check", previous)
    assert (Path(where) / "src/app.py").read_text() == _APP


# ---------------------------------------------------------------------------
# attribute: a defect's artifact
# ---------------------------------------------------------------------------


def test_attribute_should_call_a_defect_latent_when_its_artifact_failed_before(repo):
    """Test a defect already present at the previous head is latent.

    Given:
        A BUG at the previous head, and a later unrelated remediation.
    When:
        attribute is called for a defect whose artifact detects the BUG.
    Then:
        It should return latent.
    """
    # Arrange
    previous = _commit(repo, {"src/app.py": _app(l2="BUG")}, "feat: buggy")
    _commit(repo, {"README.md": "# App\n\nMore.\n"}, "fixup! docs\n\nRemediates: A1")

    # Act
    result = attribution.attribute(
        repo,
        OriginRequest("B5", "`src/app.py:2`", basis="defect", artifact=_ARTIFACT),
        previous_head=previous,
        round=2,
    )

    # Assert
    assert result == ("origin", "latent", None)


def test_attribute_should_name_no_following_commit_for_an_artifact_finding(repo):
    """Test an artifact finding absent at the previous head with nothing after it.

    Given:
        A previous head equal to HEAD, without the BUG.
    When:
        attribute is called for a defect whose artifact detects the BUG.
    Then:
        It should be undetermined because no commit followed, the reason the
        judged branch gives, not because the answers were inconsistent.
    """
    # Arrange
    previous = _git(repo, "rev-parse", "HEAD")

    # Act
    result = attribution.attribute(
        repo,
        OriginRequest("B5", "`src/app.py:2`", basis="defect", artifact=_ARTIFACT),
        previous_head=previous,
        round=2,
    )

    # Assert
    assert result == (
        "origin",
        "undetermined (it does not hold at the previous head and no commit followed)",
        None,
    )


def test_attribute_should_bisect_a_defect_to_the_remediation_that_caused_it(repo, history):
    """Test a defect absent at the previous head is a regression of the commit that added it.

    Given:
        Three remediation commits, the second (Remediates: B2) adding the BUG.
    When:
        attribute is called in round 3 for a defect whose artifact detects it.
    Then:
        It should name B2, round 2 and the second commit.
    """
    # Arrange
    previous, commits = history

    # Act
    result = attribution.attribute(
        repo,
        OriginRequest("B5", "`src/app.py:5`", basis="defect", artifact=_ARTIFACT),
        previous_head=previous,
        round=3,
    )

    # Assert
    assert result == ("origin", f"regression of B2@2 ({commits[1][:7]})", None)


def test_attribute_should_find_a_non_local_regression_blame_does_not_point_at(repo):
    """Test bisection finds a regression in a file other than the one the finding names.

    Given:
        A defect at src/app.py:1 whose artifact fails when src/lib.py changes
        its contract, changed by the second of three remediation commits.
    When:
        attribute is called.
    Then:
        It should name the commit that changed src/lib.py.
    """
    # Arrange
    _commit(repo, {"src/lib.py": "CONTRACT = 1\n"}, "feat: lib")
    previous = _git(repo, "rev-parse", "HEAD")
    _commit(repo, {"README.md": "a\n"}, "fixup! a\n\nRemediates: A1")
    culprit = _commit(repo, {"src/lib.py": "CONTRACT = 2\n"}, "fixup! b\n\nRemediates: B2")
    _commit(repo, {"README.md": "b\n"}, "fixup! c\n\nRemediates: A3")
    artifact = "if grep -q 'CONTRACT = 2' src/lib.py; then exit 1; fi"

    # Act
    result = attribution.attribute(
        repo,
        OriginRequest("B6", "`src/app.py:1`", basis="defect", artifact=artifact),
        previous_head=previous,
        round=4,
    )

    # Assert
    assert result == ("origin", f"regression of B2@3 ({culprit[:7]})", None)


def test_attribute_should_be_undetermined_when_the_artifact_errors(repo, history):
    """Test an artifact that neither passes nor fails settles nothing.

    Given:
        A defect whose artifact exits 2.
    When:
        attribute is called.
    Then:
        It should return undetermined, naming the exit status and the commit.
    """
    # Arrange
    previous, _ = history

    # Act
    result = attribution.attribute(
        repo,
        OriginRequest("B5", "`src/app.py:5`", basis="defect", artifact="exit 2"),
        previous_head=previous,
        round=3,
    )

    # Assert
    assert result == ("origin", f"undetermined (artifact errored (exit 2) at {previous[:7]})", None)


def test_attribute_should_be_undetermined_when_the_responsible_commit_remediates_nothing(repo):
    """Test a regression from a commit with no Remediates: trailer is not pinned on a neighbour.

    Given:
        A residue commit with no trailer adding the BUG.
    When:
        attribute is called.
    Then:
        It should return undetermined naming that commit.
    """
    # Arrange
    previous = _git(repo, "rev-parse", "HEAD")
    culprit = _commit(repo, {"src/app.py": _app(l5="BUG")}, "chore: residue")

    # Act
    result = attribution.attribute(
        repo,
        OriginRequest("B5", "`src/app.py:5`", basis="defect", artifact=_ARTIFACT),
        previous_head=previous,
        round=2,
    )

    # Assert
    assert result == (
        "origin",
        f"undetermined (the responsible commit {culprit[:7]} remediates no finding)",
        None,
    )


# ---------------------------------------------------------------------------
# attribute: the consolidator's probe protocol
# ---------------------------------------------------------------------------


def test_attribute_should_ask_about_the_previous_head_first(repo, history):
    """Test a non-defect finding starts with the previous head's tree.

    Given:
        A rule finding with a line and no answers.
    When:
        attribute is called.
    Then:
        It should ask about the previous head, with its tree extracted.
    """
    # Arrange
    previous, _ = history

    # Act
    step, sha, where = attribution.attribute(
        repo, OriginRequest("A8", "`src/app.py:5`", basis="rule"), previous_head=previous, round=3
    )

    # Assert
    assert (step, sha) == ("check", previous)
    assert (Path(where) / "src/app.py").read_text() == _APP


def test_attribute_should_call_a_finding_held_at_the_previous_head_latent(repo, history):
    """Test the consolidator's held answer at the previous head makes it latent.

    Given:
        A rule finding answered as holding at the previous head.
    When:
        attribute is called.
    Then:
        It should return latent.
    """
    # Arrange
    previous, _ = history
    request = OriginRequest("A8", "`src/app.py:5`", basis="rule", held={previous[:7]: True})

    # Act
    result = attribution.attribute(repo, request, previous_head=previous, round=3)

    # Assert
    assert result == ("origin", "latent", None)


def test_git_should_raise_value_error_when_the_command_fails(repo):
    """Test a failing git command raises ValueError carrying its stderr.

    Given:
        A repository and a revision that does not exist.
    When:
        git is called to verify it.
    Then:
        It should raise ValueError naming the command.
    """
    # Act & assert
    with pytest.raises(ValueError, match=r"^git rev-parse --verify no-such-rev failed: "):
        attribution.git(repo, "rev-parse", "--verify", "no-such-rev")


def test_commits_between_should_list_first_parent_commits_oldest_first(repo, history):
    """Test the commits after a base are listed oldest first.

    Given:
        The previous head and three remediation commits after it.
    When:
        commits_between is called from the previous head.
    Then:
        It should return the three commits in the order they were made.
    """
    # Arrange
    previous, commits = history

    # Act & assert
    assert attribution.commits_between(repo, previous) == commits


def test_attribute_should_be_undetermined_when_naming_the_regression_fails(repo, history, monkeypatch):
    """Test a git failure while naming the responsible commit is undetermined, not an exception.

    Given:
        The three-commit history and a `git log` for a commit message that
        exits non-zero at the subprocess boundary, every other command
        running for real.
    When:
        attribute bisects a defect whose artifact detects the BUG.
    Then:
        It should return an undetermined origin naming the git failure.
    """
    # Arrange
    previous, _ = history
    real_run = subprocess.run

    def run(args, *pargs, **kwargs):
        if isinstance(args, list) and args[:1] == ["git"] and "--format=%B" in args:
            return subprocess.CompletedProcess(args, 128, stdout=b"", stderr=b"boom")
        return real_run(args, *pargs, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)

    # Act
    result = attribution.attribute(
        repo,
        OriginRequest("B5", "`src/app.py:5`", basis="defect", artifact=_ARTIFACT),
        previous_head=previous,
        round=3,
    )

    # Assert
    step, value, where = result
    assert (step, where) == ("origin", None)
    assert value.startswith("undetermined (git failed: git log -1 --format=%B ")
    assert value.endswith("failed: boom)")


def test_attribute_should_bisect_through_the_consolidators_answers(repo, history):
    """Test the probe protocol names the responsible commit from truthful answers.

    Given:
        A rule finding about the BUG line and a consolidator judging each
        tree by whether it holds the BUG.
    When:
        attribute is called repeatedly with the answers so far.
    Then:
        It should name B2's commit, round 2.
    """
    # Arrange
    previous, commits = history
    request = OriginRequest("A8", "`src/app.py:5`", basis="rule")

    # Act
    origin, probes = _judge(request, repo, previous)

    # Assert
    assert origin == f"regression of B2@2 ({commits[1][:7]})"
    assert 1 <= probes <= 4


def test_attribute_should_be_undetermined_on_inconsistent_answers(repo, history):
    """Test answers no single commit explains are reported, not guessed.

    Given:
        Answers: not held at the previous head, held at the first commit,
        not held at the second.
    When:
        attribute is called.
    Then:
        It should return undetermined for inconsistent answers.
    """
    # Arrange
    previous, commits = history
    held = {previous: False, commits[0]: True, commits[1]: False}

    # Act
    result = attribution.attribute(
        repo, OriginRequest("A8", "`src/app.py:5`", basis="rule", held=held), previous_head=previous, round=3
    )

    # Assert
    assert result == ("origin", "undetermined (the answers are inconsistent across the commits)", None)


# ---------------------------------------------------------------------------
# Hints, trees and artifacts
# ---------------------------------------------------------------------------


def test_blame_commit_should_name_the_commit_that_wrote_the_line(repo, history):
    """Test blame names the commit that last wrote a line.

    Given:
        The BUG line written by the second remediation commit.
    When:
        blame_commit is called for src/app.py:5.
    Then:
        It should return that commit, and None for a line that does not exist.
    """
    # Arrange
    _, commits = history

    # Act
    blamed = attribution.blame_commit(repo, "src/app.py", 5)
    missing = attribution.blame_commit(repo, "src/app.py", 500)

    # Assert
    assert blamed == commits[1]
    assert missing is None


def test_deleting_commits_should_return_the_commits_that_removed_lines(repo, history):
    """Test the deleted-line hint picks only commits that removed lines in the file.

    Given:
        Three commits, the second and third each replacing a line of src/app.py.
    When:
        deleting_commits is called for src/app.py and for README.md.
    Then:
        It should return the second and third for the app, and none for the
        README, which the first commit only added to.
    """
    # Arrange
    _, commits = history

    # Act
    app = attribution.deleting_commits(repo, commits, "src/app.py")
    readme = attribution.deleting_commits(repo, commits, "README.md")

    # Assert
    assert app == commits[1:]
    assert readme == []


def test_materialize_should_extract_a_commits_tree_once(repo, history):
    """Test the throwaway tree holds the commit's files and is reused.

    Given:
        The previous head.
    When:
        materialize is called twice for it.
    Then:
        It should return the same directory, holding that commit's app.
    """
    # Arrange
    previous, _ = history

    # Act
    first = attribution.materialize(repo, previous)
    (first / "marker").write_text("kept\n")
    second = attribution.materialize(repo, previous)

    # Assert
    assert first == second
    assert (second / "src/app.py").read_text() == _APP
    assert (second / "marker").exists()


def test_materialize_should_not_return_a_directory_no_completed_extraction_produced(repo, history):
    """Test a partial tree left at the target path is never handed over as the commit.

    Given:
        A directory at the previous head's throwaway-tree path holding only a
        stray file, with no completion marker beside it.
    When:
        materialize is called for the previous head.
    Then:
        It should return a complete tree of that commit, without the stray file.
    """
    # Arrange
    previous, _ = history
    partial = Path(tempfile.gettempdir()) / f"sdlc-origin-{previous}"
    partial.mkdir()
    (partial / "stray").write_text("half-written\n")

    # Act
    tree = attribution.materialize(repo, previous)

    # Assert
    assert (tree / "src/app.py").read_text() == _APP
    assert not (tree / "stray").exists()


def test_materialize_should_raise_when_the_tree_cannot_be_extracted(repo):
    """Test a failed extraction is an error the caller reports as undetermined.

    Given:
        A sha that names no commit.
    When:
        materialize is called.
    Then:
        It should raise ValueError naming the failed throwaway tree.
    """
    # Act & assert
    with pytest.raises(ValueError, match="the throwaway tree at 1234567 failed"):
        attribution.materialize(repo, "1234567" + "0" * 33)


def test_run_artifact_should_run_in_the_commits_tree(repo, history):
    """Test the artifact runs against the commit's files, not the checkout's.

    Given:
        The BUG present at HEAD but not at the previous head.
    When:
        run_artifact runs the artifact at each.
    Then:
        It should exit 0 at the previous head and 1 at HEAD.
    """
    # Arrange
    previous, commits = history

    # Act
    before, _ = attribution.run_artifact(repo, previous, _ARTIFACT)
    after, _ = attribution.run_artifact(repo, commits[-1], _ARTIFACT)

    # Assert
    assert (before, after) == (0, 1)


def test_is_dirty_should_see_only_changes_outside_the_loops_artifacts(repo):
    """Test the clean-tree test ignores the review documents and the state.

    Given:
        A clean checkout, then a review document, then an edited source file.
    When:
        is_dirty is called after each.
    Then:
        It should be false, false, then true.
    """
    # Arrange
    clean = attribution.is_dirty(repo)
    (repo / ".sdlc/reviews").mkdir(parents=True)
    (repo / ".sdlc/reviews/review-1.md").write_text("x\n")
    reviews_only = attribution.is_dirty(repo)
    (repo / "src/app.py").write_text("changed\n")

    # Act
    edited = attribution.is_dirty(repo)

    # Assert
    assert (clean, reviews_only, edited) == (False, False, True)


# ---------------------------------------------------------------------------
# Churn
# ---------------------------------------------------------------------------


def _churn_history(repo: Path, added: str, message: str = "fixup! feat\n\nRemediates: B1") -> str:
    since = _git(repo, "rev-parse", "HEAD")
    _commit(repo, {"src/app.py": _APP + added}, message)
    return since


def test_churn_should_report_a_patch_that_reverses_a_remediation(repo):
    """Test a staged patch undoing most of a remediation is churn.

    Given:
        A remediation adding four lines, and a staged patch removing three.
    When:
        churn is called with share 0.5.
    Then:
        It should report that commit, its finding and a 0.75 share.
    """
    # Arrange
    since = _churn_history(repo, "a\nb\nc\nd\n")
    (repo / "src/app.py").write_text(_APP + "d\n")
    _git(repo, "add", "-A")

    # Act
    found = attribution.churn(repo, since, share=0.5)

    # Assert
    assert [(e["remediates"], e["share"], e["reversed"], e["lines"]) for e in found] == [(["B1"], 0.75, 3, 4)]


def test_churn_should_pass_a_patch_under_the_share(repo):
    """Test reversing a small part of a remediation is not churn.

    Given:
        A remediation adding four lines, and a staged patch removing one.
    When:
        churn is called with share 0.5.
    Then:
        It should report nothing.
    """
    # Arrange
    since = _churn_history(repo, "a\nb\nc\nd\n")
    (repo / "src/app.py").write_text(_APP + "a\nb\nc\n")
    _git(repo, "add", "-A")

    # Act & assert
    assert attribution.churn(repo, since, share=0.5) == []


def test_churn_should_ignore_a_commit_that_remediates_nothing(repo):
    """Test only Remediates: commits are compared.

    Given:
        A commit with no trailer adding lines, and a staged patch removing them all.
    When:
        churn is called.
    Then:
        It should report nothing.
    """
    # Arrange
    since = _churn_history(repo, "a\nb\n", message="chore: residue")
    (repo / "src/app.py").write_text(_APP)
    _git(repo, "add", "-A")

    # Act & assert
    assert attribution.churn(repo, since, share=0.5) == []


def test_churn_should_not_count_blank_lines(repo):
    """Test blank lines neither inflate nor dilute the share.

    Given:
        A remediation adding two lines and four blank ones, and a staged
        patch removing the two lines.
    When:
        churn is called with share 0.5.
    Then:
        It should report a share of 1.0 over two lines.
    """
    # Arrange
    since = _churn_history(repo, "\n\na\n\n\nb\n")
    (repo / "src/app.py").write_text(_APP + "\n\n\n\n")
    _git(repo, "add", "-A")

    # Act
    found = attribution.churn(repo, since, share=0.5)

    # Assert
    assert [(e["share"], e["lines"]) for e in found] == [(1.0, 2)]


def test_churn_should_match_an_identical_line_elsewhere_in_the_file(repo):
    """Test churn matches lines by text per file, not by position.

    Given:
        A remediation adding `    return None` to a(), and a staged patch
        changing b()'s own identical `    return None`.
    When:
        churn is called with share 0.5.
    Then:
        It should report a full reversal, the documented over-report.
    """
    # Arrange
    _commit(repo, {"src/mod.py": "def a():\n    x = 1\n\n\ndef b():\n    return None\n"}, "feat: mod")
    since = _git(repo, "rev-parse", "HEAD")
    _commit(
        repo,
        {"src/mod.py": "def a():\n    x = 1\n    return None\n\n\ndef b():\n    return None\n"},
        "fixup! feat\n\nRemediates: B1",
    )
    (repo / "src/mod.py").write_text("def a():\n    x = 1\n    return None\n\n\ndef b():\n    return 0\n")
    _git(repo, "add", "-A")

    # Act
    found = attribution.churn(repo, since, share=0.5)

    # Assert
    assert [(e["remediates"], e["share"]) for e in found] == [(["B1"], 1.0)]


def test_churn_should_count_re_adding_a_line_the_remediation_removed(repo):
    """Test restoring removed lines reverses a remediation too.

    Given:
        A remediation deleting lines 1–3, and an explicit patch adding them back.
    When:
        churn is called with that diff.
    Then:
        It should report a full reversal.
    """
    # Arrange
    since = _git(repo, "rev-parse", "HEAD")
    _commit(repo, {"src/app.py": _APP.split("\n", 3)[3]}, "fixup! feat\n\nRemediates: B4")
    diff = (
        "diff --git a/src/app.py b/src/app.py\n--- a/src/app.py\n+++ b/src/app.py\n"
        "@@ -0,0 +1,3 @@\n+line 1\n+line 2\n+line 3\n"
    )

    # Act
    found = attribution.churn(repo, since, share=0.5, diff=diff)

    # Assert
    assert [(e["remediates"], e["share"]) for e in found] == [(["B4"], 1.0)]


# ---------------------------------------------------------------------------
# remediation
# ---------------------------------------------------------------------------


def test_remediation_should_return_the_commits_sha_subject_and_findings(repo):
    """Test a commit with a Remediates: trailer reads as a remediation.

    Given:
        A commit whose message carries "Remediates: B1, A2".
    When:
        remediation is called on it.
    Then:
        It should return its sha, subject and the findings named.
    """
    # Arrange
    sha = _commit(repo, {"README.md": "# App\n\nMore.\n"}, "fixup! docs\n\nRemediates: B1, A2")

    # Act
    result = attribution.remediation(repo, sha)

    # Assert
    assert result == {"sha": sha, "subject": "fixup! docs", "findings": ["B1", "A2"]}


def test_remediation_should_return_none_without_a_trailer(repo):
    """Test a commit with no Remediates: trailer is no remediation.

    Given:
        A commit with no trailer.
    When:
        remediation is called on it.
    Then:
        It should return None.
    """
    # Arrange
    sha = _commit(repo, {"README.md": "# App\n\nOther.\n"}, "docs: Expand the readme")

    # Act & assert
    assert attribution.remediation(repo, sha) is None
