"""Tests for spikes.findings_overview.overlay over graphs built from a real repository.

A section's id must survive its heading moving between rounds, and only
`graph.build` at two real commits can move one, so these tests build the
round graphs from a repository. The tests over constructed graphs are in
`tests/spike_findings_overview/test_overlay.py`.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from spike_findings_overview.helpers import commit, facet, init_repo
from spikes.findings_overview import graph, overlay

pytestmark = pytest.mark.integration

_PATH = "src/sdlc/skills/review.md"
_SKILL_1 = "# Review\n\nIntro.\n\n## Steps\n\nDo it.\n\n### Step one\n\nText.\n"
# Two lines added above `## Steps`, and the line inside it changed.
_SKILL_2 = "# Review\n\nIntro.\n\nMore.\n\n## Steps\n\nDo it now.\n\n### Step one\n\nText.\n"


@pytest.fixture
def moved(tmp_path):
    """Two rounds over a skill whose `## Steps` heading moves down two lines while a line inside it changes.

    In round 1, C1 sits on Steps and K1 on Step one; in round 2, C1 is
    closed, K1 carried and N new on Step one. Returns the ledger, both round
    graphs (raw and loaded) and each round's changed nodes.
    """
    repo = init_repo(tmp_path / "repo")
    heads = [commit(repo, {_PATH: _SKILL_1}, "First"), commit(repo, {_PATH: _SKILL_2}, "Second")]
    raw = [graph.build(repo, head) for head in heads]
    loaded = [graph.load(g, tmp_path / f"graph-{i}", h) for i, (g, h) in enumerate(zip(raw, heads))]
    changed = [set(), graph.changed_nodes(repo, raw[1], heads[0], heads[1])]
    ledger = {
        "issue": 44,
        "review": 1,
        "rounds": [
            {
                "round": 1,
                "document": "review-1/round-1.md",
                "findings": {
                    "C1": facet("blocking", reference=f"`{_PATH}:7`"),
                    "K1": facet("advisory", reference=f"`{_PATH}:11`"),
                },
                "new": [],
                "outcomes": {},
                "regressions": [],
                "stated_residues": [],
            },
            {
                "round": 2,
                "document": "review-1/round-2.md",
                "findings": {
                    "K1": facet("advisory", reference=f"`{_PATH}:11`"),
                    "N": facet("advisory", inflow="unrecorded", reference=f"`{_PATH}:13`"),
                },
                "new": ["N"],
                "outcomes": {"C1": "closed", "K1": "carried"},
                "regressions": [],
                "stated_residues": [],
            },
        ],
    }
    return SimpleNamespace(ledger=ledger, raw=raw, loaded=loaded, changed=changed)


# ---------------------------------------------------------------------------
# anchors
# ---------------------------------------------------------------------------


def test_anchors_should_follow_a_section_whose_heading_moved_between_rounds(moved):
    """Test a finding is anchored to its section in the graph of the round it first appears in.

    Given:
        The two rounds over the skill whose `## Steps` heading moved, with
        C1 on Steps and K1 on Step one in round 1 and N new on Step one in
        round 2.
    When:
        anchors is called with both rounds' graphs.
    Then:
        C1 should anchor to the steps section and K1 and N to step-one,
        by the section ids both graphs share.
    """
    # Act
    anchor = overlay.anchors(moved.ledger, moved.loaded)

    # Assert
    assert anchor == {
        "C1": f"section:{_PATH}:steps",
        "K1": f"section:{_PATH}:step-one",
        "N": f"section:{_PATH}:step-one",
    }


# ---------------------------------------------------------------------------
# suspected
# ---------------------------------------------------------------------------


def test_suspected_should_name_the_finding_closed_on_a_moved_section_as_cause(moved):
    """Test the hint finds a cause on a section whose heading moved.

    Given:
        The two rounds, with round 2's change inside the moved Steps
        section, C1 on Steps closed in round 2 and N new on Step one.
    When:
        suspected is called on the round graphs and their changed nodes.
    Then:
        It should flag N alone, naming C1 as its candidate cause.
    """
    # Arrange
    anchor = overlay.anchors(moved.ledger, moved.loaded)

    # Act
    hints = overlay.suspected(moved.ledger, moved.raw, moved.changed, anchor)

    # Assert
    assert [(h["id"], h["of"]) for h in hints] == [("N", ["C1"])]


# ---------------------------------------------------------------------------
# build
# ---------------------------------------------------------------------------


def test_build_should_roll_findings_on_a_moved_section_up_to_its_layer(moved):
    """Test the overlay rolls findings on a moved section up to the skill's layer.

    Given:
        The two rounds, with K1 carried and N new in round 2, both on Step
        one, and the round's hints.
    When:
        build is called on round 2's graph.
    Then:
        Its layers should hold K1 and N under the review skill's layer,
        both advisory.
    """
    # Arrange
    anchor = overlay.anchors(moved.ledger, moved.loaded)
    hints = overlay.suspected(moved.ledger, moved.raw, moved.changed, anchor)

    # Act
    built = overlay.build(moved.ledger, moved.raw[1], 1, anchor, hints)

    # Assert
    assert built["layers"] == {"layer:review-skill": {"findings": ["K1", "N"], "tiers": {"advisory": 2}}}
