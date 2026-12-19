"""Tests for spikes.findings_overview.overlay — the findings overlay and the suspected-regression hint.

The ledger and graphs are constructed in the shapes `chains.build_ledger`
and `graph.build` return, so no repository or review chain is needed. The
tests that build their graphs from a real repository are in
`tests/integration/spike_findings_overview/test_overlay.py`.
"""

from __future__ import annotations

import pytest

from sdlc import facets
from spikes.findings_overview import overlay

from .helpers import facet

SHA = "0123456789abcdef0123456789abcdef01234567"

# x — y — z in a chain, plus an isolated far node; x and y in one file.
_RAW = {
    "project": {"gitCommitHash": SHA},
    "nodes": [
        {"id": "file:src/a.py", "type": "file", "filePath": "src/a.py", "lineRange": [1, 40]},
        {"id": "x", "type": "function", "filePath": "src/a.py", "lineRange": [1, 10]},
        {"id": "y", "type": "function", "filePath": "src/a.py", "lineRange": [11, 20]},
        {"id": "file:src/b.py", "type": "file", "filePath": "src/b.py", "lineRange": [1, 40]},
        {"id": "z", "type": "function", "filePath": "src/b.py", "lineRange": [1, 10]},
        {"id": "far", "type": "function", "filePath": "src/b.py", "lineRange": [30, 40]},
    ],
    "edges": [{"source": "x", "target": "y"}, {"source": "y", "target": "z"}],
    "layers": [
        {"id": "layer:core", "nodeIds": ["file:src/a.py"]},
        {"id": "layer:edge", "nodeIds": ["file:src/b.py"]},
    ],
}


@pytest.fixture
def ledger():
    """Two rounds: C1 and C2 remediated after round 1; N, M, R, U and F new in round 2."""
    return {
        "issue": 44,
        "review": 1,
        "rounds": [
            {
                "round": 1,
                "document": ".sdlc/reviews/issue-#44/review-1/round-1.md",
                "findings": {"C1": facet("blocking"), "C2": facet("advisory"), "K1": facet("incidental")},
                "new": [],
                "outcomes": {},
                "regressions": [],
                "stated_residues": [],
            },
            {
                "round": 2,
                "document": ".sdlc/reviews/issue-#44/review-1/round-2.md",
                "findings": {
                    "K1": facet("incidental"),
                    "N": facet("advisory", inflow="stated", stated_of=["C1"]),
                    "M": facet("blocking", inflow="unrecorded"),
                    "R": facet("blocking", inflow="regression"),
                    "U": facet("advisory", inflow="unrecorded"),
                    "F": facet("advisory", inflow="unrecorded"),
                },
                "new": ["N", "M", "R", "U", "F"],
                "outcomes": {"C1": "closed", "C2": "rejected", "K1": "carried"},
                "regressions": [{"id": "R", "of": ["C1"], "round": 1, "commit": "abc1234"}],
                "stated_residues": [{"id": "N", "of": "C1"}],
            },
        ],
    }


@pytest.fixture
def anchor():
    """Each finding's anchor: C1, M and R on x (the changed node), N on y, F far, U unanchored."""
    return {"C1": "x", "C2": "z", "K1": "file:src/b.py", "N": "y", "M": "x", "R": "x", "U": None, "F": "far"}


# ---------------------------------------------------------------------------
# anchors
# ---------------------------------------------------------------------------


def test_anchors_should_prefer_a_recorded_anchor_and_resolve_the_rest_at_first_sight():
    """Test each finding is anchored once, against the graph of the round it first appears in.

    Given:
        A recorded anchor on B1; A1 first written in round 1 at line 12;
        A2 first written in round 2 at line 5; and round graphs where line
        12 and line 5 fall in different nodes.
    When:
        anchors is called.
    Then:
        B1 should keep its recorded node, A1 resolve in round 1's graph and
        A2 in round 2's.
    """
    # Arrange
    node = facets.Node
    first = facets.Graph(facets.GRAPH_CURRENT, SHA, nodes=(node("old", "function", "src/a.py", (10, 15)),))
    second = facets.Graph(facets.GRAPH_CURRENT, SHA, nodes=(node("new", "function", "src/a.py", (1, 20)),))
    ledger = {
        "rounds": [
            {
                "findings": {
                    "B1": {"anchor": {"node": "recorded", "commit": SHA}, "reference": "`src/a.py:12`"},
                    "A1": {"anchor": None, "reference": "`src/a.py:12`"},
                }
            },
            {
                "findings": {
                    "A1": {"anchor": None, "reference": "`src/a.py:12`"},
                    "A2": {"anchor": None, "reference": "`src/a.py:5`"},
                }
            },
        ]
    }

    # Act
    resolved = overlay.anchors(ledger, [first, second])

    # Assert
    assert resolved == {"B1": "recorded", "A1": "old", "A2": "new"}


def test_anchors_should_leave_a_finding_unanchored_without_a_current_graph():
    """Test a stale graph anchors nothing.

    Given:
        One round whose graph is stale.
    When:
        anchors is called.
    Then:
        The finding's anchor should be None.
    """
    # Arrange
    ledger = {"rounds": [{"findings": {"A1": {"anchor": None, "reference": "`src/a.py:1`"}}}]}

    # Act
    resolved = overlay.anchors(ledger, [facets.Graph(facets.GRAPH_STALE, SHA)])

    # Assert
    assert resolved == {"A1": None}


# ---------------------------------------------------------------------------
# suspected and evaluate
# ---------------------------------------------------------------------------


def test_suspected_should_flag_new_findings_one_hop_from_a_change(ledger, anchor):
    """Test the hint as the issue states it: within one hop of a changed node.

    Given:
        A remediation that changed x; N on y (one hop), M on x, R on x with
        an established regression origin, U unanchored and F far away;
        C1 (on x) and C2 (on z) remediated that round.
    When:
        suspected is called.
    Then:
        It should flag M at distance 0 and N at distance 1, each caused by
        C1 (C2's node is two hops from x), and never R, U or F.
    """
    # Act
    hints = overlay.suspected(ledger, [_RAW, _RAW], [set(), {"x"}], anchor)

    # Assert
    assert hints == [
        {"id": "N", "round": 2, "node": "y", "distance": 1, "of": ["C1"], "stated": ["C1"]},
        {"id": "M", "round": 2, "node": "x", "distance": 0, "of": ["C1"], "stated": []},
    ]


def test_suspected_should_flag_only_a_changed_anchor_when_exact(ledger, anchor):
    """Test the exact variant needs the finding's own anchor to have changed.

    Given:
        The same round, with the exact variant.
    When:
        suspected is called with exact=True.
    Then:
        It should flag only M, caused by C1.
    """
    # Act
    hints = overlay.suspected(ledger, [_RAW, _RAW], [set(), {"x"}], anchor, exact=True)

    # Assert
    assert [(h["id"], h["of"]) for h in hints] == [("M", ["C1"])]


def test_suspected_should_flag_nothing_when_nothing_changed(ledger, anchor):
    """Test a round with no changed node raises no hint.

    Given:
        The same round with an empty changed set.
    When:
        suspected is called.
    Then:
        It should return no hint.
    """
    # Act
    hints = overlay.suspected(ledger, [_RAW, _RAW], [set(), set()], anchor)

    # Assert
    assert hints == []


def test_suspected_should_not_count_a_rejected_finding_as_a_cause(ledger, anchor):
    """Test only a closed finding can be the remediation that caused a regression.

    Given:
        The same round with C1 rejected instead of closed, so no finding
        was remediated, and C2 anchored on the changed node x.
    When:
        suspected is called.
    Then:
        M and N should still be flagged, each with no candidate cause.
    """
    # Arrange
    ledger["rounds"][1]["outcomes"]["C1"] = "rejected"
    anchor["C2"] = "x"

    # Act
    hints = overlay.suspected(ledger, [_RAW, _RAW], [set(), {"x"}], anchor)

    # Assert
    assert [(h["id"], h["of"]) for h in hints] == [("N", []), ("M", [])]


def test_evaluate_should_compare_the_hints_with_the_stated_residues(ledger, anchor):
    """Test the evaluation counts how many stated residues the hint recovers.

    Given:
        The one-hop hints of the round (N and M, both caused by C1) and the
        one stated residue (N of C1).
    When:
        evaluate is called.
    Then:
        It should count five new, two flagged, one stated and flagged, two
        pairs and the one stated pair found.
    """
    # Arrange
    hints = overlay.suspected(ledger, [_RAW, _RAW], [set(), {"x"}], anchor)

    # Act
    evaluation = overlay.evaluate(ledger, hints)

    # Assert
    assert evaluation == {
        "new": 5,
        "flagged": 2,
        "stated": 1,
        "stated_flagged": 1,
        "pairs": 2,
        "stated_pairs": 1,
        "stated_pairs_found": 1,
    }


# ---------------------------------------------------------------------------
# build
# ---------------------------------------------------------------------------


@pytest.fixture
def built(ledger, anchor):
    """Round 2's overlay, with the one-hop hints."""
    hints = overlay.suspected(ledger, [_RAW, _RAW], [set(), {"x"}], anchor)
    return overlay.build(ledger, _RAW, 1, anchor, hints)


def test_build_should_name_its_ledger_round_and_graph_commit(built):
    """Test the overlay says what it overlays, like a diff overlay.

    Given:
        Round 2's overlay.
    When:
        Its header keys are read.
    Then:
        It should name the kind, version, ledger path, round, document and
        graph commit.
    """
    # Act
    header = {k: built[k] for k in ("version", "kind", "ledger", "round", "document", "graphCommit")}

    # Assert
    assert header == {
        "version": overlay.OVERLAY_VERSION,
        "kind": "findings-overlay",
        "ledger": ".sdlc/reviews/issue-#44/review-1/iterate.json",
        "round": 2,
        "document": ".sdlc/reviews/issue-#44/review-1/round-2.md",
        "graphCommit": SHA,
    }
    assert built["generatedAt"].endswith("Z")


def test_build_should_list_the_open_findings_per_node_and_per_layer(built):
    """Test each anchored open finding sits on its node and its file's layer, the rest unanchored.

    Given:
        Round 2's open findings: M and R on x, N on y, K1 on b.py's file
        node, F on far, and U unanchored.
    When:
        build is called.
    Then:
        Nodes should hold each finding's id, tier and nature, layers their
        ids and tier counts, and U should be listed as unanchored.
    """
    # Act
    nodes, layers = built["nodes"], built["layers"]

    # Assert
    assert {node: [e["id"] for e in entries] for node, entries in nodes.items()} == {
        "file:src/b.py": ["K1"],
        "y": ["N"],
        "x": ["M", "R"],
        "far": ["F"],
    }
    assert nodes["y"] == [{"id": "N", "tier": "advisory", "nature": "correctness"}]
    assert layers == {
        "layer:edge": {"findings": ["K1", "F"], "tiers": {"incidental": 1, "advisory": 1}},
        "layer:core": {"findings": ["N", "M", "R"], "tiers": {"advisory": 1, "blocking": 2}},
    }
    assert built["unanchored"] == ["U"]


def test_build_should_carry_regression_pairs_with_their_basis(built):
    """Test every remediation → regression pair says how it is known.

    Given:
        A stated residue N of C1, an established regression R of C1, and
        one-hop suspicions N and M of C1.
    When:
        build is called for round 2.
    Then:
        regressionOf should hold the stated, established and suspected pairs.
    """
    # Act
    pairs = built["regressionOf"]

    # Assert
    assert pairs == [
        {"id": "N", "of": ["C1"], "basis": "stated"},
        {"id": "R", "of": ["C1"], "basis": "established"},
        {"id": "N", "of": ["C1"], "basis": "suspected", "distance": 1},
        {"id": "M", "of": ["C1"], "basis": "suspected", "distance": 0},
    ]


def test_build_should_hold_no_later_rounds_pairs(ledger, anchor):
    """Test round 1's overlay knows nothing round 2 found.

    Given:
        The one-hop hints of round 2.
    When:
        build is called for round 1.
    Then:
        regressionOf and remediates should be empty.
    """
    # Arrange
    hints = overlay.suspected(ledger, [_RAW, _RAW], [set(), {"x"}], anchor)

    # Act
    first = overlay.build(ledger, _RAW, 0, anchor, hints)

    # Assert
    assert (first["regressionOf"], first["remediates"]) == ([], [])


def test_build_should_pair_each_closed_finding_with_the_node_it_remediated(built):
    """Test a closed finding is recorded as remediating its anchor; a rejected one is not.

    Given:
        C1 closed and C2 rejected in round 2.
    When:
        build is called for round 2.
    Then:
        remediates should hold only C1 on x.
    """
    # Act
    remediates = built["remediates"]

    # Assert
    assert remediates == [{"finding": "C1", "node": "x", "round": 2}]


def test_build_should_repeat_the_diff_overlays_changed_and_affected_nodes(built):
    """Test the dashboard's two keys name finding nodes as changed and their neighbours as affected.

    Given:
        Open findings on x, y, far and b.py's file node.
    When:
        build is called.
    Then:
        changedNodeIds should be those nodes sorted, and affectedNodeIds
        their one-hop neighbours that hold no finding (z).
    """
    # Act
    changed, affected = built["changedNodeIds"], built["affectedNodeIds"]

    # Assert
    assert changed == ["far", "file:src/b.py", "x", "y"]
    assert affected == ["z"]
