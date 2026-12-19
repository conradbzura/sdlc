"""Fixtures shared by the review-skill suites.

A fixture only registers when pytest imports the module that defines it,
so a shared one lives here rather than in `skill_text.py`, which both
suites import as an ordinary module.
"""

from __future__ import annotations

import os

import pytest


@pytest.fixture
def bare_tree(tmp_path):
    """A directory of files that is not a git repository at all."""
    tree = tmp_path / "loose"
    tree.mkdir()
    (tree / "notes.md").write_text("# notes\n")
    return tree


@pytest.fixture
def in_tmp_cwd(tmp_path, monkeypatch):
    """Run the test from its temporary directory.

    `sdlc_review` writes each round's dispatch record under the working
    directory's `.sdlc/reviews/`, so a module that calls it opts in with
    `pytestmark = pytest.mark.usefixtures("in_tmp_cwd")` rather than writing
    into the checkout.
    """
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.fixture(autouse=True)
def no_claude_session(tmp_path_factory, mocker):
    """Hide the Claude Code session the suite may be running under.

    The iterate tools fall back to `CLAUDE_CODE_SESSION_ID` and count
    tokens from the transcripts under `CLAUDE_CONFIG_DIR`; a suite run from
    a Claude Code shell would otherwise read that session's real
    transcripts. A test that wants a session sets one itself.
    """
    environ = {k: v for k, v in os.environ.items() if k not in ("CLAUDE_CODE_SESSION_ID", "CLAUDE_CONFIG_DIR")}
    environ["CLAUDE_CONFIG_DIR"] = str(tmp_path_factory.mktemp("claude-config"))
    mocker.patch.dict(os.environ, environ, clear=True)
