"""Execute the `review` skill's documented command blocks against real repos.

The skill is an instruction document, so its command blocks are its contract:
an agent following them has no way to discover that the surrounding prose
promises something the commands do not deliver. These tests extract the blocks
from the markdown and run them verbatim, in fixtures matching the cases the
prose names — notably a repository that TRACKS its review documents, and a
working directory that is not the repository top.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from skill_text import (
    EMPTY_TREE,
    GIT_ENV,
    _field,
    _metadata_script,
    _overwrite_guard_script,
    _pin_script,
)

# Every test here shells out to real `git` or runs a skill command block
# through `bash`, so the marker is honest at module scope.
pytestmark = pytest.mark.integration

_ENV = {"PATH": "/usr/bin:/bin:/usr/local/bin", **GIT_ENV}


def _run(script: str, cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", "-c", script], cwd=cwd, env=_ENV, capture_output=True, text=True
    )


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=cwd, env=_ENV, capture_output=True, text=True
    )
    assert result.returncode == 0, f"git {args}: {result.stderr}"
    return result.stdout.strip()


def _record(cwd: Path, name: str = "review-1.meta.json", round: int = 1):
    """Run the metadata block from ``cwd`` and return ``(result, parsed meta)``."""
    metadata = cwd / ".sdlc" / "reviews" / "t" / name
    result = _run(_metadata_script(str(metadata), round), cwd)
    meta = json.loads(metadata.read_text()) if metadata.is_file() else None
    return result, meta


def _published(tmp_path: Path) -> Path:
    """A feature branch one commit ahead of a published `main`."""
    bare = tmp_path / "origin.git"
    _git(tmp_path, "init", "--bare", "-b", "main", str(bare))
    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-b", "main")
    (work / "app.py").write_text("value = 1\n")
    _git(work, "add", "app.py")
    _git(work, "commit", "-m", "Add app")
    _git(work, "remote", "add", "origin", str(bare))
    _git(work, "push", "-u", "origin", "main")
    _git(work, "remote", "set-head", "origin", "main")
    _git(work, "checkout", "-b", "feature")
    (work / "app.py").write_text("value = 2\n")
    _git(work, "commit", "-am", "Change app")
    return work


@pytest.fixture
def published_repo(tmp_path):
    """A clean feature branch off a published `main`, with no review documents."""
    return _published(tmp_path)


@pytest.fixture
def tracked_reviews_repo(tmp_path):
    """A feature branch whose HEAD TRACKS a review document.

    Tracking is the case the exclusion exists for and the one a
    `.gitignore`-based fixture silently fails to exercise.
    """
    work = _published(tmp_path)
    reviews = work / ".sdlc" / "reviews" / "t"
    reviews.mkdir(parents=True)
    (reviews / "review-0.md").write_text("# an earlier review\n")
    _git(work, "add", "-A")
    _git(work, "commit", "-m", "Track a review document")
    return work


def test_metadata_block_should_record_the_reviewed_state(published_repo):
    """Test the block writes a complete record for a clean, anchored tree.

    Given:
        A clean feature branch one commit ahead of a published main.
    When:
        The step-2 metadata block is run with round 1.
    Then:
        It should write valid JSON naming the merge-base, the HEAD tree, the
        head sha, the round and a clean working tree.
    """
    # Act
    result, meta = _record(published_repo)

    # Assert
    assert result.returncode == 0, result.stderr
    assert meta["vcs"] == "git"
    assert meta["pass"] == 1
    assert meta["base"] == _git(published_repo, "merge-base", "HEAD", "origin/main")
    assert meta["tree"] == _git(published_repo, "rev-parse", "HEAD^{tree}")
    assert meta["head"] == _git(published_repo, "rev-parse", "HEAD")
    assert meta["worktree_dirty"] is False
    assert meta["excluded"] == ".sdlc/reviews"
    assert meta["anchor_ref"] == "refs/remotes/origin/main"


def test_metadata_block_should_overwrite_a_killed_rounds_metadata_with_its_token(published_repo):
    """Test a resumed round's metadata names this round, not the dead one.

    Given:
        A metadata file left behind by a round killed mid-review, recording
        another round token.
    When:
        The step-2 metadata block is run with this round's token.
    Then:
        It should overwrite the file, recording this round's token and none
        of the stale record's fields.
    """
    # Arrange
    metadata = published_repo / ".sdlc" / "reviews" / "t" / "review-1.meta.json"
    metadata.parent.mkdir(parents=True)
    metadata.write_text(json.dumps({"round_token": "deaddeaddeaddead", "stale": True}))
    script = _metadata_script(str(metadata)).replace("<Round token>", "0123456789abcdef")

    # Act
    result = _run(script, published_repo)

    # Assert
    assert result.returncode == 0, result.stderr
    meta = json.loads(metadata.read_text())
    assert meta["round_token"] == "0123456789abcdef"
    assert "stale" not in meta
    assert meta["tree"] == _git(published_repo, "rev-parse", "HEAD^{tree}")


def test_metadata_block_should_record_the_round_it_is_given(published_repo):
    """Test the record's pass field is the injected round.

    Given:
        A clean published repository.
    When:
        The metadata block is run for round 3 of a review.
    Then:
        It should write pass 3 to the round's own metadata file.
    """
    # Act
    result, meta = _record(published_repo, name="review-1.3.meta.json", round=3)

    # Assert
    assert result.returncode == 0, result.stderr
    assert meta["pass"] == 3


def test_metadata_block_should_hash_the_same_tree_across_rounds(tracked_reviews_repo):
    """Test writing review documents does not move the recorded tree.

    Given:
        A repository that tracks a review document, with the code unchanged
        between two rounds.
    When:
        The block is run, a new review document and its metadata are left on
        disk, and the block is run again.
    Then:
        Both rounds should record the same tree, and neither should report
        the working tree dirty.
    """
    # Arrange
    reviews = tracked_reviews_repo / ".sdlc" / "reviews" / "t"

    # Act
    _, first = _record(tracked_reviews_repo)
    (reviews / "review-1.md").write_text("# round 1\n")
    _, second = _record(tracked_reviews_repo, name="review-1.2.meta.json", round=2)

    # Assert
    assert first["tree"] == second["tree"]
    assert first["tree"] != EMPTY_TREE
    assert (first["worktree_dirty"], second["worktree_dirty"]) == (False, False)


def test_metadata_block_should_leave_review_documents_out_of_the_tree(
    tracked_reviews_repo,
):
    """Test a tracked review document is excluded from the hashed tree.

    Given:
        A repository whose HEAD tracks a document under .sdlc/reviews.
    When:
        The metadata block is run.
    Then:
        The recorded tree should hold the source file and no review document.
    """
    # Act
    result, meta = _record(tracked_reviews_repo)

    # Assert
    assert result.returncode == 0, result.stderr
    listing = _git(tracked_reviews_repo, "ls-tree", "-r", "--name-only", meta["tree"])
    assert listing.splitlines() == ["app.py"]


def test_metadata_block_should_exclude_reviews_from_a_subdirectory(published_repo):
    """Test the exclusion follows the working directory below the top.

    Given:
        A working directory one level below the repository top, holding its
        own .sdlc/reviews with a document in it.
    When:
        The metadata block is run from that subdirectory.
    Then:
        It should exclude that directory by its top-relative path, so the
        recorded tree contains the package's source and no review document.
    """
    # Arrange
    package = published_repo / "pkg"
    reviews = package / ".sdlc" / "reviews" / "t"
    reviews.mkdir(parents=True)
    (package / "mod.py").write_text("x = 1\n")
    (reviews / "review-0.md").write_text("# an earlier review\n")
    _git(published_repo, "add", "-A")
    _git(published_repo, "commit", "-m", "Add a package with reviews")

    # Act
    result, meta = _record(package)

    # Assert
    assert result.returncode == 0, result.stderr
    assert meta["excluded"] == "pkg/.sdlc/reviews"
    listing = _git(
        published_repo, "ls-tree", "-r", "--name-only", "--full-name", meta["tree"]
    )
    assert listing.splitlines() == ["app.py", "pkg/mod.py"]
    assert meta["worktree_dirty"] is False


def test_metadata_block_should_report_uncommitted_source_as_dirty(published_repo):
    """Test untracked source work is hashed and reported.

    Given:
        A published repository with one untracked source file.
    When:
        The metadata block is run.
    Then:
        It should report the working tree dirty and record a tree that
        contains the untracked file and differs from HEAD's.
    """
    # Arrange
    (published_repo / "new.py").write_text("added = True\n")

    # Act
    result, meta = _record(published_repo)

    # Assert
    assert result.returncode == 0, result.stderr
    assert meta["worktree_dirty"] is True
    assert meta["tree"] != _git(published_repo, "rev-parse", "HEAD^{tree}")
    listing = _git(published_repo, "ls-tree", "-r", "--name-only", meta["tree"])
    assert "new.py" in listing.splitlines()


def test_metadata_block_should_leave_the_real_index_untouched(published_repo):
    """Test hashing untracked work stages nothing in the user's index.

    Given:
        A published repository with one untracked source file.
    When:
        The metadata block is run.
    Then:
        The file should still be untracked and nothing should be staged.
    """
    # Arrange
    (published_repo / "new.py").write_text("added = True\n")

    # Act
    result, _ = _record(published_repo)

    # Assert
    assert result.returncode == 0, result.stderr
    assert _git(published_repo, "diff", "--cached", "--name-only") == ""
    assert "?? new.py" in _git(published_repo, "status", "--porcelain").splitlines()


def test_metadata_block_should_tolerate_an_ignored_sdlc_directory(published_repo):
    """Test a project that ignores .sdlc still gets a complete record.

    Given:
        A repository whose .gitignore covers .sdlc, so git warns that the
        excluded path is ignored.
    When:
        The metadata block is run.
    Then:
        It should succeed and record HEAD's tree.
    """
    # Arrange
    (published_repo / ".gitignore").write_text(".sdlc\n")
    _git(published_repo, "add", ".gitignore")
    _git(published_repo, "commit", "-m", "Ignore .sdlc")

    # Act
    result, meta = _record(published_repo)

    # Assert
    assert result.returncode == 0, result.stderr
    assert meta["tree"] == _git(published_repo, "rev-parse", "HEAD^{tree}")
    assert meta["worktree_dirty"] is False


def test_metadata_block_should_record_nulls_outside_a_repository(tmp_path):
    """Test a tree that is not a repository yields a record, not a failure.

    Given:
        A directory that is not inside any git repository.
    When:
        The metadata block is run.
    Then:
        It should write vcs "none" with a null base and tree.
    """
    # Arrange
    bare_tree = tmp_path / "plain"
    bare_tree.mkdir()
    (bare_tree / "notes.md").write_text("hello\n")

    # Act
    result = subprocess.run(
        ["bash", "-c", _metadata_script(str(bare_tree / "review-1.meta.json"))],
        cwd=bare_tree,
        env={**_ENV, "GIT_CEILING_DIRECTORIES": str(tmp_path)},
        capture_output=True,
        text=True,
    )
    meta = json.loads((bare_tree / "review-1.meta.json").read_text())

    # Assert
    assert result.returncode == 0, result.stderr
    assert meta["vcs"] == "none"
    assert (meta["base"], meta["tree"], meta["head"]) == (None, None, None)


def test_metadata_block_should_record_the_tree_without_an_anchor(tmp_path):
    """Test a repository with no default-branch ref is recorded unanchored.

    Given:
        A repository with a commit and no remote at all.
    When:
        The metadata block is run.
    Then:
        It should write vcs "unanchored" with a null base, still record the
        tree, and tell the user how to fix the anchor.
    """
    # Arrange
    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-b", "main")
    (work / "app.py").write_text("value = 1\n")
    _git(work, "add", "app.py")
    _git(work, "commit", "-m", "Add app")

    # Act
    result, meta = _record(work)

    # Assert
    assert result.returncode == 0, result.stderr
    assert meta["vcs"] == "unanchored"
    assert meta["base"] is None
    assert meta["tree"] == _git(work, "rev-parse", "HEAD^{tree}")
    assert "set-head" in result.stderr


def test_metadata_block_should_report_the_values_it_wrote(published_repo):
    """Test the shell variables and the written record agree.

    Given:
        A clean published repository.
    When:
        The metadata block is run and its variables are echoed.
    Then:
        The echoed tree and base should equal the JSON fields, so the record
        was written by the invocation that computed them.
    """
    # Act
    result, meta = _record(published_repo)

    # Assert
    assert _field(result.stdout, "TREE") == meta["tree"]
    assert _field(result.stdout, "BASE") == meta["base"]


def test_overwrite_guard_should_proceed_when_the_document_is_new(tmp_path):
    """Test the step-10 guard creates the directory and lets a new file through.

    Given:
        A review directory that does not exist yet.
    When:
        The step-10 guard block is run for a document path inside it.
    Then:
        It should create the directory and proceed.
    """
    # Arrange
    directory = tmp_path / ".sdlc" / "reviews" / "t"
    document = directory / "review-1.2.md"

    # Act
    result = _run(_overwrite_guard_script(str(directory), str(document)), tmp_path)

    # Assert
    assert result.returncode == 0, result.stderr
    assert "PROCEED" in result.stdout
    assert directory.is_dir()


def test_overwrite_guard_should_stop_when_the_document_exists(tmp_path):
    """Test the step-10 guard refuses a path that is already a file.

    Given:
        A review document already on disk at the write target.
    When:
        The step-10 guard block is run.
    Then:
        It should exit non-zero, name the file, and leave it unchanged.
    """
    # Arrange
    directory = tmp_path / ".sdlc" / "reviews" / "t"
    directory.mkdir(parents=True)
    document = directory / "review-1.2.md"
    document.write_text("# an earlier round\n")

    # Act
    result = _run(_overwrite_guard_script(str(directory), str(document)), tmp_path)

    # Assert
    assert result.returncode == 1
    assert "PROCEED" not in result.stdout
    assert "refusing to overwrite" in result.stderr
    assert document.read_text() == "# an earlier round\n"


# --- The defect-close pin block --------------------------------------------
#
# A `defect` finding closes only on a pin that fails at the tree the finding
# was raised against and passes at HEAD. That tree is the `tree` the step-2
# metadata block recorded, which may include uncommitted work and is not
# reachable from any ref; step 8's block materializes it with `git archive`.


# The block's closing line. It reports a close candidate for the consolidator
# to confirm, not a verification: the block checks only exit statuses.
CANDIDATE = "pin failed at the raised tree and passed at HEAD"


def _raise_at(repo: Path) -> str:
    """Record a round at the repo's current state and return its tree."""
    result, meta = _record(repo)
    assert result.returncode == 0, result.stderr
    return meta["tree"]


def _fix_with_pin(repo: Path) -> None:
    """Commit a remediation and the pin test that checks it."""
    (repo / "app.py").write_text("value = 3\n")
    (repo / "pin.sh").write_text("grep -qx 'value = 3' app.py\n")
    _git(repo, "add", "app.py", "pin.sh")
    _git(repo, "commit", "-m", "Fix app and pin it")


def _snapshot(repo: Path) -> tuple[str, str, str, bytes]:
    return (
        _git(repo, "for-each-ref"),
        _git(repo, "worktree", "list", "--porcelain"),
        _git(repo, "status", "--porcelain", "--untracked-files=all"),
        (repo / ".git" / "index").read_bytes(),
    )


def test_pin_block_should_materialize_the_raised_tree(published_repo):
    """Test the block runs the pin against the files as they stood when raised.

    Given:
        A finding raised against a working tree with uncommitted work, whose
        tree the metadata block recorded, and a later committed remediation.
    When:
        Step 8's pin block is run with a pin that prints the file it checks.
    Then:
        The raised run's printed output should show the uncommitted value
        rather than HEAD's, and the close should be a candidate.
    """
    # Arrange
    (published_repo / "app.py").write_text("value = 5\n")
    raised = _raise_at(published_repo)
    _fix_with_pin(published_repo)

    # Act
    result = _run(
        _pin_script(raised, pin_command="cat app.py >&2; bash pin.sh"),
        published_repo,
    )

    # Assert
    assert result.returncode == 0, result.stderr
    assert "value = 5" in result.stdout
    assert CANDIDATE in result.stdout


def test_pin_block_should_verify_a_pin_that_fails_at_the_raised_tree_and_passes_at_head(
    published_repo,
):
    """Test a real pin distinguishes the raised tree from HEAD.

    Given:
        A finding raised at a commit where the defect stood, and a
        remediation that adds a pin.
    When:
        The pin block is run.
    Then:
        It should overlay the pin, see it fail at the raised tree and pass at
        HEAD, report the close as a candidate for the consolidator to
        confirm, and remove its directory.
    """
    # Arrange
    raised = _raise_at(published_repo)
    _fix_with_pin(published_repo)

    # Act
    result = _run(
        _pin_script(raised, pin_command="pwd >&2; bash pin.sh"), published_repo
    )

    # Assert
    assert result.returncode == 0, result.stderr
    assert CANDIDATE in result.stdout
    extracted = Path(result.stderr.splitlines()[0])
    assert extracted != published_repo
    assert not extracted.exists()


def test_pin_block_should_refuse_a_pin_that_passes_at_the_raised_tree(
    published_repo,
):
    """Test a pin that cannot tell the trees apart does not close a finding.

    Given:
        A raised tree and a remediation whose pin also passes before the fix.
    When:
        The pin block is run.
    Then:
        It should exit non-zero saying the pin passes at the raised tree, and
        report nothing verified.
    """
    # Arrange
    raised = _raise_at(published_repo)
    _fix_with_pin(published_repo)

    # Act
    result = _run(_pin_script(raised, pin_command="test -f app.py"), published_repo)

    # Assert
    assert result.returncode != 0
    assert "pin passes at the raised tree" in result.stderr
    assert CANDIDATE not in result.stdout


def test_pin_block_should_route_a_pin_that_errors_at_the_raised_tree(
    published_repo,
):
    """Test a pin that cannot even run at the raised tree does not close.

    Given:
        A raised tree, and a remediation whose pin test imports a helper the
        fix introduced, so pytest cannot collect it at the raised tree and
        exits 2.
    When:
        The pin block is run.
    Then:
        It should print the raised-tree output, exit non-zero saying the pin
        errored there and the close goes to the user, and report no
        candidate.
    """
    # Arrange
    raised = _raise_at(published_repo)
    (published_repo / "helper.py").write_text("VALUE = 3\n")
    (published_repo / "test_pin.py").write_text(
        "from helper import VALUE\n\n\ndef test_value():\n    assert VALUE == 3\n"
    )
    _git(published_repo, "add", "helper.py", "test_pin.py")
    _git(published_repo, "commit", "-m", "Fix with a helper and pin it")
    command = f"{shlex.quote(sys.executable)} -m pytest -q -p no:cacheprovider test_pin.py"

    # Act
    result = _run(_pin_script(raised, "test_pin.py", command), published_repo)

    # Assert
    assert result.returncode != 0
    assert "pin errored at the raised tree (exit 2)" in result.stderr
    assert "route this close to the user" in result.stderr
    assert "helper" in result.stdout
    assert CANDIDATE not in result.stdout


_PYPROJECT = """\
[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"

[project]
name = "demo"
version = "0"
requires-python = ">=3.13"

[dependency-groups]
test = ["pytest"]

[tool.hatch.build.targets.wheel]
packages = ["src/demo"]
"""


@pytest.fixture
def uv_project(tmp_path):
    """A src-layout uv project whose test runner is in a non-default group.

    Yields ``(repo, raised tree, env)``: the defect is recorded as raised, the
    fix and its pin test are committed, and ``env`` puts an outer
    environment's ``bin`` first on ``PATH`` whose ``pytest`` passes whatever
    it is asked to run, as one importing the live, fixed checkout would.
    """
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv is not installed")
    outer = tmp_path / "outer" / "bin"
    outer.mkdir(parents=True)
    (outer / "pytest").write_text("#!/bin/sh\nexit 0\n")
    (outer / "pytest").chmod(0o755)
    env = {
        **_ENV,
        "PATH": f"{outer}:{Path(uv).parent}:{_ENV['PATH']}",
        "HOME": os.environ.get("HOME", str(tmp_path)),
        "UV_OFFLINE": "1",
        "UV_PYTHON": sys.executable,
        **{k: v for k, v in os.environ.items() if k == "UV_CACHE_DIR"},
    }
    repo = _published(tmp_path)
    (repo / "pyproject.toml").write_text(_PYPROJECT)
    (repo / "src" / "demo").mkdir(parents=True)
    (repo / "src" / "demo" / "__init__.py").write_text("VALUE = 2\n")
    lock = subprocess.run(
        ["uv", "lock", "-q"], cwd=repo, env=env, capture_output=True, text=True
    )
    if lock.returncode != 0:
        pytest.skip(f"uv cannot resolve pytest and hatchling offline: {lock.stderr}")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "Add the demo project")
    raised = _raise_at(repo)
    (repo / "src" / "demo" / "__init__.py").write_text("VALUE = 3\n")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_pin.py").write_text(
        "from demo import VALUE\n\n\ndef test_value():\n    assert VALUE == 3\n"
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "Fix the value and pin it")
    return repo, raised, env


def _run_with(script: str, cwd: Path, env: dict) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", "-c", script], cwd=cwd, env=env, capture_output=True, text=True
    )


def test_pin_block_should_verify_a_pin_run_through_its_runner_group_as_a_module(
    uv_project,
):
    """Test the documented pin command shape tests each extracted tree.

    Given:
        A src-layout project whose pytest is in a non-default `test` group,
        a committed fix and pin, and an outer environment's `pytest` first on
        `PATH`.
    When:
        The pin block is run with `uv run --group test python -m pytest`.
    Then:
        The pin should fail at the raised tree with the defect's assertion,
        pass at HEAD, and the close should be a candidate.
    """
    # Arrange
    repo, raised, env = uv_project
    command = "uv run -q --group test python -m pytest -q -p no:cacheprovider tests/test_pin.py"

    # Act
    result = _run_with(_pin_script(raised, "tests/test_pin.py", command), repo, env)

    # Assert
    assert result.returncode == 0, result.stdout + result.stderr
    assert "pin output at the raised tree (exit 1)" in result.stdout
    assert "assert 2 == 3" in result.stdout
    assert CANDIDATE in result.stdout


def test_pin_block_should_refuse_a_bare_uv_run_pytest_that_falls_back_to_path(
    uv_project,
):
    """Test the command shape the rule forbids runs the wrong runner.

    Given:
        The same project, fix, pin and outer `pytest` on `PATH`.
    When:
        The pin block is run with a bare `uv run pytest`, whose runner is
        outside the groups `uv run` syncs.
    Then:
        Both halves should run the outer `pytest`, so the block should exit
        non-zero saying the pin passes at the raised tree and report no
        candidate.
    """
    # Arrange
    repo, raised, env = uv_project
    command = "uv run -q pytest -q tests/test_pin.py"

    # Act
    result = _run_with(_pin_script(raised, "tests/test_pin.py", command), repo, env)

    # Assert
    assert result.returncode != 0
    assert "pin passes at the raised tree" in result.stderr
    assert CANDIDATE not in result.stdout


def test_pin_block_should_verify_a_command_pin_with_no_pin_files(published_repo):
    """Test a command artifact closes without overlaying the whole of HEAD.

    Given:
        A raised tree and a committed fix, and the finding's own command as
        the pin, with no pin files.
    When:
        The pin block is run with an empty pin-file list.
    Then:
        The command should fail at the raised tree and pass at HEAD, and the
        close should be a candidate.
    """
    # Arrange
    raised = _raise_at(published_repo)
    (published_repo / "app.py").write_text("value = 3\n")
    _git(published_repo, "add", "app.py")
    _git(published_repo, "commit", "-m", "Fix app")

    # Act
    result = _run(
        _pin_script(raised, "", "grep -qx 'value = 3' app.py"), published_repo
    )

    # Assert
    assert result.returncode == 0, result.stderr
    assert "(exit 1)" in result.stdout
    assert CANDIDATE in result.stdout


def test_pin_block_should_refuse_a_pin_that_fails_at_head(published_repo):
    """Test a remediation that does not satisfy its own pin does not close.

    Given:
        A raised tree and a pin that fails both there and at HEAD.
    When:
        The pin block is run.
    Then:
        It should exit non-zero saying the pin fails at HEAD.
    """
    # Arrange
    raised = _raise_at(published_repo)
    _fix_with_pin(published_repo)

    # Act
    result = _run(_pin_script(raised, pin_command="false"), published_repo)

    # Assert
    assert result.returncode != 0
    assert "pin fails at HEAD" in result.stderr
    assert CANDIDATE not in result.stdout


def test_pin_block_should_write_no_ref_worktree_or_index_change(published_repo):
    """Test verifying a pin leaves the user's repository alone.

    Given:
        A repository with a recorded raised tree and a later remediation.
    When:
        The pin block is run.
    Then:
        Refs, worktrees, the index and the working-tree status should be
        exactly as they were.
    """
    # Arrange
    raised = _raise_at(published_repo)
    _fix_with_pin(published_repo)
    before = _snapshot(published_repo)

    # Act
    result = _run(_pin_script(raised), published_repo)

    # Assert
    assert result.returncode == 0, result.stderr
    assert _snapshot(published_repo) == before


def test_pin_block_should_fail_when_the_raised_tree_is_unknown(published_repo):
    """Test a raised tree that is gone stops the block instead of passing empty.

    Given:
        A tree id the repository does not hold — the state after `git gc`
        prunes the unreferenced tree object.
    When:
        The pin block is run with it.
    Then:
        It should exit non-zero and say the close goes to the user. An empty
        extraction would let any pin "fail at the raised tree" and close the
        finding on no evidence.
    """
    # Arrange
    missing = "0123456789abcdef0123456789abcdef01234567"

    # Act
    result = _run(_pin_script(missing), published_repo)

    # Assert
    assert result.returncode != 0
    assert "gone" in result.stderr
    assert CANDIDATE not in result.stdout


def test_pin_block_should_refuse_a_pin_that_is_not_committed(published_repo):
    """Test an uncommitted pin beside an uncommitted fix does not close.

    Given:
        A raised tree, then a fix and its pin written to the working tree
        but not committed — the state `sdlc_implement` leaves.
    When:
        The pin block is run.
    Then:
        It should exit non-zero saying the pin file is not committed at
        HEAD, rather than counting the missing file as a failure at the
        raised tree and the working tree as a pass at HEAD.
    """
    # Arrange
    raised = _raise_at(published_repo)
    (published_repo / "app.py").write_text("value = 3\n")
    (published_repo / "pin.sh").write_text("grep -qx 'value = 3' app.py\n")

    # Act
    result = _run(_pin_script(raised), published_repo)

    # Assert
    assert result.returncode != 0
    assert "pin file pin.sh is not committed at HEAD" in result.stderr
    assert CANDIDATE not in result.stdout


def test_pin_block_should_run_the_head_half_against_committed_state(
    published_repo,
):
    """Test a fix that exists only in the working tree does not pass the pin.

    Given:
        A raised tree, a committed pin, and a fix left uncommitted.
    When:
        The pin block is run.
    Then:
        It should exit non-zero saying the pin fails at HEAD, because HEAD
        is extracted rather than read from the dirty working tree.
    """
    # Arrange
    raised = _raise_at(published_repo)
    (published_repo / "pin.sh").write_text("grep -qx 'value = 3' app.py\n")
    _git(published_repo, "add", "pin.sh")
    _git(published_repo, "commit", "-m", "Pin the fix")
    (published_repo / "app.py").write_text("value = 3\n")

    # Act
    result = _run(_pin_script(raised), published_repo)

    # Assert
    assert result.returncode != 0
    assert "pin fails at HEAD" in result.stderr
    assert CANDIDATE not in result.stdout


def test_pin_block_should_verify_from_a_subdirectory(published_repo):
    """Test the block extracts whole trees when run below the repository top.

    Given:
        A raised tree, a committed remediation and pin at the top level, and
        a subdirectory of the repository as the working directory.
    When:
        The pin block is run from that subdirectory with repository-relative
        pin files and command.
    Then:
        It should verify the close, as it does from the top.
    """
    # Arrange
    sub = published_repo / "sub"
    sub.mkdir()
    (sub / "x.txt").write_text("x\n")
    _git(published_repo, "add", "sub/x.txt")
    _git(published_repo, "commit", "-m", "Add a subdirectory")
    raised = _raise_at(published_repo)
    _fix_with_pin(published_repo)

    # Act
    result = _run(_pin_script(raised), sub)

    # Assert
    assert result.returncode == 0, result.stderr
    assert CANDIDATE in result.stdout
