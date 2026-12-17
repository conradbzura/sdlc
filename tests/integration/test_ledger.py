"""Map the ledger's recorded shas through a real finalize autosquash.

The finding → sha map is recorded before the finalize pass rewrites the
history, so the only way to know it survives is to rewrite a history the
way the loop does — `git rebase -i --autosquash` — and map it.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from sdlc import ledger
from skill_text import GIT_ENV

pytestmark = pytest.mark.integration

_ENV = {"PATH": "/usr/bin:/bin:/usr/local/bin", **GIT_ENV}


def _git(cwd: Path, *args: str, env: dict | None = None) -> str:
    result = subprocess.run(
        ["git", *args], cwd=cwd, env={**_ENV, **(env or {})}, capture_output=True, text=True
    )
    assert result.returncode == 0, f"git {args}: {result.stderr}"
    return result.stdout.strip()


def _commit(repo: Path, name: str, content: str, message: str) -> str:
    (repo / name).write_text(content)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A repository with a base commit and a feature commit after it."""
    for key, value in GIT_ENV.items():
        monkeypatch.setenv(key, value)
    _git(tmp_path, "init", "-b", "main")
    _commit(tmp_path, "app.py", "a = 1\n", "Initial")
    _commit(tmp_path, "app.py", "a = 2\n", "feat: Add the app")
    return tmp_path


def test_map_squashed_should_map_each_fixup_to_the_commit_it_folded_into(repo):
    """Test the finding → sha map survives the finalize autosquash.

    Given:
        Two recorded remediation commits — a `fixup!` of the feature commit
        and a commit whose subject no longer exists after a regroup.
    When:
        The branch is autosquashed and map_squashed is called.
    Then:
        The fixup should map to the rewritten feature commit, the other to
        None, and both keep their pre-squash shas and findings.
    """
    # Arrange
    base = _git(repo, "rev-parse", "HEAD~1")
    fixup = _commit(repo, "app.py", "a = 3\n", "fixup! feat: Add the app\n\nRemediates: B1")
    recorded = ledger.record_commit(
        ledger.empty_recorded(), sha=fixup, subject="fixup! feat: Add the app", findings=["B1"], round=1
    )
    recorded = ledger.record_commit(
        recorded, sha="9" * 40, subject="fix: Gone in a regroup", findings=["A2"], round=1
    )
    _git(
        repo, "rebase", "-i", "--autosquash", base,
        env={"GIT_SEQUENCE_EDITOR": ":", "HOME": os.environ.get("HOME", "/tmp")},
    )
    squashed = _git(repo, "rev-parse", "HEAD")

    # Act
    mapped = ledger.map_squashed(repo, recorded, base)

    # Assert
    assert _git(repo, "log", "-1", "--format=%s") == "feat: Add the app"
    assert [(c["sha"], c["findings"], c["final"]) for c in mapped["commits"]] == [
        (fixup, ["B1"], squashed),
        ("9" * 40, ["A2"], None),
    ]
    assert recorded["commits"][0]["final"] is None
