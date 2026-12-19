"""Integration tests for sdlc.migrate over a built flat-layout review tree.

Unlike `test_migrate.py`, which reads this checkout's own review history and
skips when it holds none, these build the history they migrate, so they run
in every checkout and on CI.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from overview_helpers import document, finding

from sdlc import migrate, pr_state
from sdlc.server import sdlc_review_findings, sdlc_review_overview

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("in_tmp_cwd")]

TOKEN = "abc0123456789def"
ISSUE = ".sdlc/reviews/issue-#7"


@pytest.fixture
def flat_issue(tmp_path) -> Path:
    """Write issue 7's flat-layout history: review 1 in two rounds, review 2 in one, with every flat artifact kind."""
    target = tmp_path / ISSUE
    (target / "dispatch" / TOKEN).mkdir(parents=True)
    rounds = {
        "review-1.md": document([finding("B1", "Wrong value"), finding("A1", "Unclear name", "`src/app.py:1`")]),
        "review-1.2.md": document(
            [finding("A1", "Unclear name", "`src/app.py:1`")],
            closed=["- `B1` — Wrong value (`src/app.py:3`) — closed: fixed, quoting `return 2`"],
            dispositions=["- `B1` — close — unanimous — applied yes", "- `A1` — carry — unanimous — applied no"],
        ),
        "review-2.md": document([finding("B1", "Another problem", "`src/other.py:9`")]),
    }
    for name, text in rounds.items():
        (target / name).write_text(text)
        (target / name.replace(".md", ".meta.json")).write_text(json.dumps({"head": "0" * 40, "mode": "pr"}))
    (target / "dispatch" / TOKEN / "round.json").write_text(
        json.dumps(
            {
                "document": f"{ISSUE}/review-1.2.md",
                "metadata": f"{ISSUE}/review-1.2.meta.json",
                "seeded": f"{ISSUE}/review-1.md",
                "reviewers": [],
            }
        )
    )
    (target / "iterate-1.json").write_text(json.dumps({"issue": 7, "review": 1, "rounds": [{"document": f"{ISSUE}/review-1.2.md"}]}))
    return target


@pytest.mark.asyncio
async def test_migrate_should_leave_every_round_readable_through_sdlc_review_findings(tmp_path, flat_issue):
    """Test every migrated round reads back through the findings tool.

    Given:
        Issue 7's flat-layout history: two reviews, a later round, metadata, a
        dispatch record and a ledger.
    When:
        migrate is run over the reviews root and sdlc_review_findings is called
        on each round with its findings' ids.
    Then:
        No flat round should remain, and every round should return the body
        of each of its findings.
    """
    # Arrange
    migrate.migrate(tmp_path / ".sdlc" / "reviews", tmp_path / ".sdlc" / "iterate")
    expected = {(1, 1): ["B1", "A1"], (1, 2): ["A1"], (2, 1): ["B1"]}
    replies = {}

    # Act
    for (review, k), ids in expected.items():
        path = pr_state.round_path(Path(ISSUE), review, k).as_posix()
        replies[(review, k)] = await sdlc_review_findings(document=path, ids=ids)

    # Assert
    assert pr_state.flat_reviews(flat_issue) == []
    for key, ids in expected.items():
        assert f"({len(ids)} of {len(ids)} requested)" in replies[key]
        assert all(f"] {fid} — " in replies[key] for fid in ids)


def test_migrate_should_carry_the_dispatch_record_and_ledger_into_their_review(tmp_path, flat_issue):
    """Test the stored artifacts land in review 1 and name its nested rounds.

    Given:
        Issue 7's flat-layout history with a dispatch record and a ledger
        naming review 1's second round.
    When:
        migrate is run over the reviews root.
    Then:
        Both should sit in `review-1/`, and every path they store should name
        the nested round files.
    """
    # Act
    migrate.migrate(tmp_path / ".sdlc" / "reviews", tmp_path / ".sdlc" / "iterate")

    # Assert
    record = json.loads((flat_issue / "review-1" / "dispatch" / TOKEN / "round.json").read_text())
    ledger = json.loads((flat_issue / "review-1" / "iterate.json").read_text())
    assert record["document"] == f"{ISSUE}/review-1/round-2.md"
    assert record["metadata"] == f"{ISSUE}/review-1/round-2.meta.json"
    assert record["seeded"] == f"{ISSUE}/review-1/round-1.md"
    assert ledger["rounds"][0]["document"] == f"{ISSUE}/review-1/round-2.md"
    assert not (flat_issue / "dispatch").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("review", [1, 2])
async def test_migrate_should_leave_every_review_renderable_through_sdlc_review_overview(
    tmp_path, flat_issue, mocker, review
):
    """Test every migrated review renders through the overview tool.

    Given:
        Issue 7's flat-layout history, migrated, and PR 10 closing issue 7.
    When:
        sdlc_review_overview(pr_number=10, review=<#>) is called for each review.
    Then:
        It should write `review-<#>/overview.html` and reply with one line per
        round of that review.
    """
    # Arrange
    mocker.patch.object(pr_state, "closing_issue", lambda pr_number: 7)
    migrate.migrate(tmp_path / ".sdlc" / "reviews", tmp_path / ".sdlc" / "iterate")

    # Act
    result = await sdlc_review_overview(pr_number=10, review=review)

    # Assert
    lines = result.splitlines()
    assert lines[0] == f"Overview: {ISSUE}/review-{review}/overview.html"
    assert (flat_issue / f"review-{review}" / "overview.html").is_file()
    assert sum(1 for line in lines if line.startswith("- round ")) == len(pr_state.rounds(flat_issue, review))
