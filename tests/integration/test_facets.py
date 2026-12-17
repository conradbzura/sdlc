"""Suppress and restore a tracked graph config in a real repository.

A tracked `.understand-anything/config.json` is edited while an iterate run
suppresses its auto-update, and the review's clean-tree test would see that
edit; the suppression marks it skip-worktree, which only a real git index
can show.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from sdlc import facets
from skill_text import GIT_ENV

pytestmark = pytest.mark.integration

ORIGINAL = '{\n  "autoUpdate": true\n}\n'


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    assert result.returncode == 0, f"git {args}: {result.stderr}"
    return result.stdout


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A repository whose graph config, enabling auto-update, is committed."""
    for key, value in GIT_ENV.items():
        monkeypatch.setenv(key, value)
    _git(tmp_path, "init", "-b", "main")
    config = tmp_path / ".understand-anything/config.json"
    config.parent.mkdir()
    config.write_text(ORIGINAL)
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-m", "Initial")
    return tmp_path


def test_suppress_auto_update_should_hide_a_tracked_configs_edit_from_the_clean_tree_test(repo):
    """Test a tracked config is suppressed without dirtying the tree.

    Given:
        A committed graph config enabling autoUpdate.
    When:
        suppress_auto_update is called.
    Then:
        The config should set autoUpdate false, be marked skip-worktree, and
        git status should report a clean tree.
    """
    # Act
    record = facets.suppress_auto_update(repo)

    # Assert
    assert record["tracked"] is True and record["active"] is True
    assert json.loads((repo / ".understand-anything/config.json").read_text()) == {"autoUpdate": False}
    assert _git(repo, "ls-files", "-v", ".understand-anything/config.json").startswith("S ")
    assert _git(repo, "status", "--porcelain") == ""


def test_restore_auto_update_should_unmark_a_tracked_config_and_restore_it(repo):
    """Test the restore puts a tracked config back and clears skip-worktree.

    Given:
        A committed graph config whose auto-update was suppressed.
    When:
        restore_auto_update is called.
    Then:
        The config should be the committed bytes, no longer skip-worktree,
        the tree clean, and a refresh due.
    """
    # Arrange
    record = facets.suppress_auto_update(repo)

    # Act
    restored = facets.restore_auto_update(repo, record)

    # Assert
    assert (repo / ".understand-anything/config.json").read_text() == ORIGINAL
    assert _git(repo, "ls-files", "-v", ".understand-anything/config.json").startswith("H ")
    assert _git(repo, "status", "--porcelain") == ""
    assert restored["refresh"] == "due"


def test_suppress_auto_update_should_leave_skip_worktree_unset_when_the_write_fails(repo, monkeypatch):
    """Test a failed suppression leaves nothing half-done.

    Given:
        A committed graph config enabling autoUpdate, and a filesystem that
        refuses to write it.
    When:
        suppress_auto_update is called.
    Then:
        The record should be inactive with the reason under `error`, the
        config its committed bytes, and the file not marked skip-worktree.
    """
    # Arrange
    config = repo / ".understand-anything/config.json"
    write_text = Path.write_text

    def refuse(self, *args, **kwargs):
        if self == config:
            raise PermissionError("read-only")
        return write_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", refuse)

    # Act
    record = facets.suppress_auto_update(repo)

    # Assert
    assert record["active"] is False
    assert "was not suppressed: read-only" in record["error"]
    assert config.read_text() == ORIGINAL
    assert _git(repo, "ls-files", "-v", ".understand-anything/config.json").startswith("H ")


def _lock_index(repo: Path) -> None:
    """Leave a stale `.git/index.lock`, so any `git update-index` fails as it does in the field."""
    (repo / ".git/index.lock").touch()


def test_suppress_auto_update_should_report_a_config_it_could_not_hide(repo):
    """Test a failed --skip-worktree is reported, not swallowed.

    Given:
        A committed graph config enabling autoUpdate, and a stale
        `.git/index.lock` that makes `update-index --skip-worktree` fail.
    When:
        suppress_auto_update is called.
    Then:
        The record should be active, with an `error` saying the config was
        suppressed but could not be hidden from git.
    """
    # Arrange
    _lock_index(repo)

    # Act
    record = facets.suppress_auto_update(repo)

    # Assert
    assert record["active"] is True
    assert "was suppressed but could not be hidden from git: " in record["error"]
    assert "index.lock" in record["error"]


def test_restore_auto_update_should_report_a_config_it_could_not_unhide(repo):
    """Test a failed --no-skip-worktree is reported, not swallowed.

    Given:
        A committed graph config whose auto-update was suppressed, and then a
        stale `.git/index.lock` that makes `update-index --no-skip-worktree`
        fail.
    When:
        restore_auto_update is called.
    Then:
        The config should be restored and the record inactive with a refresh
        due, with an `error` saying it is still hidden from git.
    """
    # Arrange
    record = facets.suppress_auto_update(repo)
    _lock_index(repo)

    # Act
    restored = facets.restore_auto_update(repo, record)

    # Assert
    assert (repo / ".understand-anything/config.json").read_text() == ORIGINAL
    assert (restored["active"], restored["refresh"]) == (False, "due")
    assert "was restored but is still hidden from git: " in restored["error"]
    assert "index.lock" in restored["error"]
