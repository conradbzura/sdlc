"""Tests for spikes.findings_overview.__main__'s `build` command over a real repository.

`build` reads each round's head out of git and builds the stand-in graph
at it, so these tests run it end to end over a real repository and a real
two-round chain. `grade` and the dispatch are tested in
`tests/spike_findings_overview/test___main__.py`.
"""

from __future__ import annotations

import json

import pytest

from spike_findings_overview.helpers import document, finding, make_workspace, write_chain
from spikes.findings_overview import __main__ as cli

pytestmark = pytest.mark.integration


@pytest.fixture
def workspace(tmp_path):
    """A repository with two commits, a two-round chain reviewed at them, and a one-round chain."""
    return make_workspace(tmp_path)


def test_build_should_write_the_ledger_overlay_hints_and_overview_for_each_multi_round_chain(workspace):
    """Test `build` writes every output under --out, for multi-round chains only.

    Given:
        A two-round chain of issue 40 and a one-round chain of issue 41,
        reviewed at real commits.
    When:
        main is called with `build`.
    Then:
        It should write issue 40's ledger and overlay, the hint evaluation
        and the overview, and nothing for issue 41.
    """
    # Arrange
    repo, reviews, out = workspace

    # Act
    cli.main(["build", "--reviews", str(reviews), "--repo", str(repo), "--out", str(out)])

    # Assert
    ledger = json.loads((out / "issue-#40/review-1/iterate.json").read_text())
    overlay = json.loads((out / "issue-#40/review-1/findings-overlay.json").read_text())
    evaluation = json.loads((out / "hint-evaluation.json").read_text())
    page = (out / "overview.html").read_text()
    assert [r["round"] for r in ledger["rounds"]] == [1, 2]
    assert ledger["rounds"][1]["outcomes"] == {"A1": "carried", "B1": "closed"}
    assert overlay["round"] == 2
    assert overlay["remediates"] == [{"finding": "B1", "node": "function:src/sdlc/app.py:helper", "round": 2}]
    assert {"id": "A2", "of": ["B1"], "basis": "stated"} in overlay["regressionOf"]
    assert set(evaluation) == {"40.1"}
    assert evaluation["40.1"]["one_hop"]["stated_pairs_found"] == 1
    assert "Issue #40, review 1" in page
    assert not (out / "issue-#41").exists()


def test_build_should_skip_a_chain_whose_rounds_record_no_head_and_build_the_rest(workspace, capsys):
    """Test `build` skips, visibly, a chain it cannot anchor and builds the others.

    Given:
        The workspace, plus a two-round chain of issue 42 written without
        `.meta.json` files.
    When:
        main is called with `build`.
    Then:
        It should write issue 40's ledger, write nothing for issue 42, and
        name chain 42.1 and its headless round on stderr.
    """
    # Arrange
    repo, reviews, out = workspace
    write_chain(reviews, 42, 1, [document([finding("B1")]), document([finding("B1")])])

    # Act
    cli.main(["build", "--reviews", str(reviews), "--repo", str(repo), "--out", str(out)])

    # Assert
    assert (out / "issue-#40/review-1/iterate.json").exists()
    assert not (out / "issue-#42").exists()
    assert "skipping chain 42.1: round 1 records no head" in capsys.readouterr().err
    assert "Issue #42" not in (out / "overview.html").read_text()
