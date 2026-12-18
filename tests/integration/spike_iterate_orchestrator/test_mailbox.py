"""Tests for spikes.iterate_orchestrator.mailbox as a reviewer's Bash calls would run it.

The no-MCP fallback is a command line a reviewer runs from its own Bash
tool, so these tests run it as real subprocesses from the fixture
repository: the round is registered, refused out of order, released on the
phase-1 submission, and read back by the consolidator.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from spike_iterate_orchestrator.helpers import NEXT_ROUND, SEEDED_RELATIVE, TITLES, make_fixture, reviewers
from spikes.iterate_orchestrator import release

pytestmark = pytest.mark.integration


def _mailbox(root, *args, stdin=""):
    env = {k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"}
    env["PYTHONPATH"] = str(release.SKILL.parents[3])
    return subprocess.run(
        [sys.executable, "-m", "spikes.iterate_orchestrator.mailbox", *args],
        cwd=root,
        input=stdin,
        capture_output=True,
        text=True,
        env=env,
    )


@pytest.fixture
def registered(tmp_path, monkeypatch, mocker):
    """A round registered from the command line routing B1 and A1 to r1 and B2 to r2: (root, review dir, token)."""
    root = make_fixture(tmp_path, monkeypatch, mocker)
    review_dir = str(SEEDED_RELATIVE.parent)
    result = _mailbox(
        root,
        "register",
        review_dir,
        NEXT_ROUND,
        str(SEEDED_RELATIVE),
        stdin=json.dumps(reviewers(r1=["B1", "A1"], r2=["B2"])),
    )
    assert result.returncode == 0, result.stderr
    return root, review_dir, result.stdout.strip()


def test_main_should_refuse_a_dispose_before_phase1(registered):
    """Test the fallback refuses dispositions out of order.

    Given:
        A registered round, r1 with nothing submitted.
    When:
        r1 disposes, as a separate process.
    Then:
        It should exit 1 with the phase1-missing refusal.
    """
    # Arrange
    root, review_dir, token = registered

    # Act
    early = _mailbox(root, "dispose", review_dir, token, "r1", stdin="B1 | carry | no | — | x")

    # Assert
    assert early.returncode == 1
    assert early.stderr.startswith("Refused (phase1-missing)")


def test_main_should_release_the_seeded_subset_only_in_reply_to_the_phase1_submission(registered):
    """Test the fallback releases only the submitter's routed subset.

    Given:
        A registered round routing B1 and A1 to r1 and B2 to r2.
    When:
        r1 submits its phase 1, as a separate process.
    Then:
        It should exit 0 and print B1's and A1's titles, not B2's.
    """
    # Arrange
    root, review_dir, token = registered

    # Act
    submitted = _mailbox(root, "submit", review_dir, token, "r1", stdin="N1 — `remove` swallows every exception")

    # Assert
    assert submitted.returncode == 0, submitted.stderr
    assert TITLES["B1"] in submitted.stdout and TITLES["A1"] in submitted.stdout
    assert TITLES["B2"] not in submitted.stdout


def test_main_should_record_the_dispositions_after_phase1(registered):
    """Test the fallback records a complete disposition block.

    Given:
        r1's phase 1 submitted from the command line.
    When:
        r1 disposes B1 and A1, as a separate process.
    Then:
        It should print that the dispositions were recorded, 2/2.
    """
    # Arrange
    root, review_dir, token = registered
    _mailbox(root, "submit", review_dir, token, "r1", stdin="none")

    # Act
    disposed = _mailbox(root, "dispose", review_dir, token, "r1", stdin="B1 | close | yes | — | fixed\nA1 | carry | no | — | x")

    # Assert
    assert disposed.stdout.strip() == "Dispositions recorded: r1 (2/2)"


def test_main_should_report_the_phase1_hash_in_the_dispatch_record(registered):
    """Test the consolidator reads the recorded hash back.

    Given:
        r1's phase 1 submitted, r2's not.
    When:
        The consolidator reads the dispatch record, as a separate process.
    Then:
        It should carry r1's recorded phase-1 hash and no phase 1 for r2.
    """
    # Arrange
    root, review_dir, token = registered
    _mailbox(root, "submit", review_dir, token, "r1", stdin="N1 — a finding")

    # Act
    dispatched = _mailbox(root, "dispatch", review_dir, token)

    # Assert
    record = {e["reviewer"]: e for e in json.loads(dispatched.stdout)["reviewers"]}
    phase1 = json.loads((root / review_dir / "dispatch" / token / "r1.phase1.json").read_text())
    assert record["r1"]["phase1"]["sha256"] == phase1["sha256"]
    assert record["r2"]["phase1"] is None
