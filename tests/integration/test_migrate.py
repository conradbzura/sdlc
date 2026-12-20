"""Integration tests for sdlc.migrate over this repository's own review history."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from sdlc import migrate, overview, pr_state
from sdlc.server import sdlc_review_findings, sdlc_review_overview

pytestmark = pytest.mark.integration

REPO = Path(__file__).resolve().parents[2]
REVIEWS = REPO / ".sdlc" / "reviews"


@pytest.fixture
def migrated(tmp_path):
    """Return a migrated copy of the repository's reviews root, skipping when it has none."""
    flat = [path for path in REVIEWS.glob("*/review-*.md")] if REVIEWS.is_dir() else []
    if not flat:
        pytest.skip("this checkout holds no flat-layout review history to migrate")
    root = tmp_path / "reviews"
    shutil.copytree(REVIEWS, root, ignore=shutil.ignore_patterns("review-*", "iterate-*", "overview-*", "findings-overlay-*", "dispatch", "snapshot-*"))
    for path in flat:
        shutil.copy2(path, root / path.parent.name / path.name)
    for path in REVIEWS.glob("*/review-*.meta.json"):
        shutil.copy2(path, root / path.parent.name / path.name)
    report = migrate.migrate(root, tmp_path / "iterate")
    return root, report


def test_migrate_should_leave_every_real_round_readable(migrated):
    """Test the repository's whole review history parses after migration.

    Given:
        A copy of this repository's flat-layout round documents and their
        metadata.
    When:
        migrate is run over the copy.
    Then:
        No target should be refused, no flat round should remain, and every
        round of every review should parse as a review document.
    """
    # Arrange
    root, report = migrated
    rounds = []

    # Act
    for target in sorted(p for p in root.iterdir() if p.is_dir()):
        for review in pr_state.iterations(0, target):
            for k in pr_state.rounds(target, review):
                rounds.append(pr_state.parse_review_document(pr_state.round_path(target, review, k), 0, review, sealed=False))

    # Assert
    assert report.refused == []
    assert all(pr_state.flat_reviews(target) == [] for target in root.iterdir() if target.is_dir())
    assert rounds
    assert len(rounds) == len(report.moved) - sum(1 for _, new in report.moved if new.name.endswith(".meta.json"))


def test_migrate_should_leave_every_real_review_renderable(migrated):
    """Test the findings overview renders every migrated review.

    Given:
        A migrated copy of this repository's review history.
    When:
        overview.write is called for each review of each issue directory.
    Then:
        Each should write review-<#>/overview.html.
    """
    # Arrange
    root, _ = migrated
    top = Path(subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=REPO, capture_output=True, text=True, check=True).stdout.strip())
    written = []

    # Act
    for target in sorted(p for p in root.iterdir() if p.is_dir()):
        match = re.fullmatch(r"issue-#(\d+)", target.name)
        for review in pr_state.iterations(0, target):
            paths, *_ = overview.write(target, issue_number=int(match.group(1)) if match else 0, review=review, top=top)
            written += paths

    # Assert
    pages = [path for path in written if path.name == "overview.html"]
    assert pages
    assert all(path.parent.name.startswith("review-") and path.is_file() for path in pages)


@pytest.fixture
def migrated_checkout(tmp_path, monkeypatch):
    """Copy this checkout's whole `.sdlc/reviews` and `.sdlc/iterate` into a working directory, migrate it there, and return the report."""
    if not REVIEWS.is_dir() or not list(REVIEWS.glob("*/review-*.md")):
        pytest.skip("this checkout holds no flat-layout review history to migrate")
    shutil.copytree(REVIEWS, tmp_path / ".sdlc" / "reviews")
    if (REPO / ".sdlc" / "iterate").is_dir():
        shutil.copytree(REPO / ".sdlc" / "iterate", tmp_path / ".sdlc" / "iterate")
    monkeypatch.chdir(tmp_path)
    return migrate.migrate(Path(".sdlc/reviews"), Path(".sdlc/iterate"))


@pytest.mark.asyncio
async def test_migrate_should_leave_the_whole_real_history_readable_through_the_tools(migrated_checkout, mocker):
    """Test this repository's whole review history, ledgers, records and runs included, reads through the tools.

    Given:
        A working directory holding a copy of this checkout's `.sdlc/reviews`
        and `.sdlc/iterate`, migrated there.
    When:
        sdlc_review_findings is called on every migrated round and
        sdlc_review_overview on every review of every issue directory.
    Then:
        Only a target whose iterate run is unfinished should be refused, and
        every round should read and every review render.
    """
    # Arrange
    report = migrated_checkout
    reviews = Path(".sdlc/reviews")
    refused = {path.name for path, _ in report.refused}
    unfinished = {target.name for target in reviews.iterdir() if target.is_dir() and migrate.unfinished_run(target, Path(".sdlc/iterate"))}
    targets = sorted(target for target in reviews.iterdir() if target.is_dir() and target.name not in refused)
    mocker.patch.object(pr_state, "closing_issue", lambda pr_number: pr_number)
    replies = []

    # Act
    for target in targets:
        match = re.fullmatch(r"issue-#(\d+)", target.name)
        for review in pr_state.iterations(0, target):
            for k in pr_state.rounds(target, review):
                replies.append(await sdlc_review_findings(str(pr_state.round_path(target, review, k)), []))
            if match:
                replies.append(await sdlc_review_overview(pr_number=int(match.group(1)), review=review))

    # Assert
    assert refused == unfinished
    assert replies
    assert not [reply for reply in replies if reply.startswith(("Refused", "Overview not rendered"))]
