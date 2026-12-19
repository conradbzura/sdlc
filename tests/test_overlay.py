"""Tests for sdlc.overlay — a review's open findings laid over the knowledge graph.

The graphs and ledgers are constructed here; the directory is no git
repository, so a commit's changed nodes are empty. Pairing a remediation
commit with the nodes it changed needs real commits and is tested in
`tests/integration/test_overview.py`.
"""

from __future__ import annotations

import json

import pytest

from overview_helpers import graph
from sdlc import facets, overlay

_HEAD = "c" * 40

_NODES = [
    {"id": "file:src/app.py", "type": "file", "filePath": "src/app.py"},
    {"id": "function:src/app.py:run", "type": "function", "filePath": "src/app.py", "lineRange": [1, 4]},
    {"id": "function:src/app.py:inner", "type": "function", "filePath": "src/app.py", "lineRange": [2, 3]},
    {"id": "file:src/caller.py", "type": "file", "filePath": "src/caller.py"},
    {"id": "file:docs/notes.md", "type": "file", "filePath": "docs/notes.md"},
]
_EDGES = [
    {"source": "file:src/caller.py", "target": "function:src/app.py:run"},
    {"source": "function:src/app.py:run", "target": "file:docs/notes.md"},
    {"source": 1, "target": "ignored"},
]
_LAYERS = [
    {"id": "layer:core", "nodeIds": ["file:src/app.py", "file:src/caller.py"]},
    {"id": "layer:docs", "nodeIds": ["file:docs/notes.md"]},
    {"name": "no id"},
]


@pytest.fixture
def top(tmp_path):
    """A directory holding a knowledge graph current at `_HEAD`."""
    path = tmp_path / facets.GRAPH_PATH
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(graph(_HEAD, _NODES, edges=_EDGES, layers=_LAYERS)))
    return tmp_path


def _facet(severity, reference, *, anchor=None, residue_of=()):
    return {
        "severity": severity,
        "nature": "correctness",
        "reference": reference,
        "anchor": anchor,
        "residue_of": list(residue_of),
    }


@pytest.fixture
def chain():
    """Two rounds: B1 closed by a remediation commit, B2 its established regression, A2 a stated residue."""
    return {
        "rounds": [
            {
                "round": 1,
                "document": "review-1.md",
                "findings": {"B1": _facet("blocking", "`src/app.py:3`"), "A1": _facet("advisory", "`docs/notes.md:1`")},
                "regressions": [],
                "remediation_commits": [],
            },
            {
                "round": 2,
                "document": "review-1.2.md",
                "findings": {
                    "A1": _facet("advisory", "`docs/notes.md:1`"),
                    "B2": _facet("blocking", "`src/caller.py:7`", anchor={"node": "file:src/caller.py", "commit": _HEAD}),
                    "A2": _facet("advisory", "`src/app.py:1`", residue_of=["B1"]),
                    "I9": _facet("incidental", "the whole PR"),
                },
                "regressions": [{"id": "B2", "of": ["B1"], "round": 1, "commit": "1111111"}],
                "remediation_commits": [{"sha": "a" * 40, "subject": "fixup! feat", "findings": ["B1"]}],
            },
        ]
    }


# ---------------------------------------------------------------------------
# adjacency, layer_of
# ---------------------------------------------------------------------------


def test_adjacency_should_return_the_edges_undirected(top):
    """Test the graph's edges read both ways.

    Given:
        The current graph, with two well-formed edges and one with a
        non-string end.
    When:
        adjacency is called.
    Then:
        Each well-formed edge should appear from both ends, and the
        malformed one not at all.
    """
    # Act
    adjacent = overlay.adjacency(facets.load_graph(top, _HEAD))

    # Assert
    assert adjacent["function:src/app.py:run"] == {"file:src/caller.py", "file:docs/notes.md"}
    assert adjacent["file:src/caller.py"] == {"function:src/app.py:run"}
    assert "ignored" not in adjacent


def test_layer_of_should_give_a_node_inside_a_file_its_files_layer(top):
    """Test a function node takes the layer of the file holding it.

    Given:
        Layers naming file nodes only, and a layer with no id.
    When:
        layer_of is called.
    Then:
        File nodes and the functions inside them should map to their layer.
    """
    # Act
    layers = overlay.layer_of(facets.load_graph(top, _HEAD))

    # Assert
    assert layers["function:src/app.py:inner"] == "layer:core"
    assert layers["file:docs/notes.md"] == "layer:docs"
    assert set(layers.values()) == {"layer:core", "layer:docs"}


# ---------------------------------------------------------------------------
# anchors, regression_of, remediates, build
# ---------------------------------------------------------------------------


def test_anchors_should_prefer_the_recorded_anchor_and_resolve_the_rest(top, chain):
    """Test a finding's anchor is its round's recorded one, else resolved on the current graph.

    Given:
        B2 with a recorded anchor, B1 and A2 without, and I9 naming no file.
    When:
        anchors is called on the current graph.
    Then:
        B2 should keep its recorded node, B1 resolve to the innermost
        function holding its line, and I9 to none.
    """
    # Arrange
    loaded = facets.load_graph(top, _HEAD)

    # Act
    resolved = overlay.anchors(chain, loaded)

    # Assert
    assert resolved["B2"] == "file:src/caller.py"
    assert resolved["B1"] == "function:src/app.py:inner"
    assert resolved["A2"] == "function:src/app.py:run"
    assert resolved["I9"] is None


def test_anchors_should_re_anchor_a_recorded_node_the_current_graph_no_longer_holds(top, chain):
    """Test a recorded anchor renamed or removed since is resolved again by its reference.

    Given:
        B2's recorded anchor naming a node absent from the current graph.
    When:
        anchors is called on the current graph.
    Then:
        B2 should be anchored by its reference, on a node the graph holds.
    """
    # Arrange
    chain["rounds"][1]["findings"]["B2"]["anchor"] = {"node": "function:src/caller.py:gone", "commit": "d" * 40}
    loaded = facets.load_graph(top, _HEAD)

    # Act
    resolved = overlay.anchors(chain, loaded)

    # Assert
    assert resolved["B2"] == "file:src/caller.py"
    assert resolved["B2"] in {node.id for node in loaded.nodes}


def test_regression_of_should_keep_the_established_and_the_stated_relation_apart(chain):
    """Test each regression relation carries its basis.

    Given:
        B2 an established regression of B1, and A2 a stated residue of B1.
    When:
        regression_of is called.
    Then:
        It should return B2 as `established` and A2 as `stated`.
    """
    # Act & assert
    assert overlay.regression_of(chain) == [
        {"id": "B2", "of": ["B1"], "basis": "established"},
        {"id": "A2", "of": ["B1"], "basis": "stated"},
    ]


def test_regression_of_should_not_repeat_an_established_pair_as_stated(chain):
    """Test a residue the check also established is drawn once, as established.

    Given:
        B2, established as a regression of B1, also stating it is a residue
        of B1 and of A1.
    When:
        regression_of is called.
    Then:
        B2 → B1 should be established only, and B2 → A1 stated.
    """
    # Arrange
    chain["rounds"][1]["findings"]["B2"]["residue_of"] = ["B1", "A1"]

    # Act
    relations = overlay.regression_of(chain)

    # Assert
    assert {"id": "B2", "of": ["B1"], "basis": "established"} in relations
    assert {"id": "B2", "of": ["A1"], "basis": "stated"} in relations
    assert all(r["basis"] in ("established", "stated") for r in relations)


def test_final_commits_should_map_each_recorded_commit_to_the_commit_it_was_folded_into():
    """Test the recorded section's commits map to their folded commit.

    Given:
        A ledger whose recorded section lists one folded commit, one with no
        `final`, and one with no sha.
    When:
        final_commits is called.
    Then:
        It should map each sha to its `final`, or None, and skip the entry
        with no sha.
    """
    # Arrange
    data = {"recorded": {"commits": [{"sha": "a" * 40, "final": "f" * 40}, {"sha": "b" * 40}, {"final": "e" * 40}]}}

    # Act
    found = overlay.final_commits(data)

    # Assert
    assert found == {"a" * 40: "f" * 40, "b" * 40: None}


def test_final_commits_should_return_nothing_for_a_ledger_with_no_recorded_section(chain):
    """Test a ledger the finalize pass has not written maps no commit.

    Given:
        A chain with no recorded section.
    When:
        final_commits is called.
    Then:
        It should return an empty mapping.
    """
    # Act & assert
    assert overlay.final_commits(chain) == {}


def test_readable_commit_should_return_none_when_git_can_read_neither_commit(tmp_path):
    """Test an unreadable commit and fold target resolve to nothing.

    Given:
        A directory that is no git repository.
    When:
        readable_commit is called with a sha and its recorded final.
    Then:
        It should return None.
    """
    # Act & assert
    assert overlay.readable_commit(tmp_path, "a" * 40, "b" * 40) is None


def test_changed_nodes_should_return_no_node_when_git_cannot_read_the_commit(tmp_path):
    """Test an unreadable commit changes no node rather than failing the overlay.

    Given:
        A directory that is no git repository.
    When:
        changed_nodes is called.
    Then:
        It should return an empty list.
    """
    # Act & assert
    assert overlay.changed_nodes(tmp_path, facets.Graph(facets.GRAPH_CURRENT, _HEAD), "a" * 40, _HEAD) == []


def test_remediates_should_list_each_remediation_commit_once(top, chain):
    """Test every `Remediates:` commit is paired with its findings, once.

    Given:
        The chain whose round 2 lists one commit, repeated in a later round.
    When:
        remediates is called outside any git repository.
    Then:
        It should list the commit once with its findings and round, and no
        nodes since git cannot read it.
    """
    # Arrange
    chain["rounds"].append({**chain["rounds"][1], "round": 3})

    # Act
    pairs = overlay.remediates(chain, facets.load_graph(top, _HEAD), top, _HEAD)

    # Assert
    assert pairs == [{"commit": "a" * 40, "findings": ["B1"], "nodes": [], "round": 2}]


def test_build_should_lay_the_latest_rounds_findings_over_nodes_and_layers(top, chain):
    """Test the overlay holds the latest round's open findings per node and per layer.

    Given:
        The chain and the current graph.
    When:
        build is called.
    Then:
        It should place each anchored finding on its node with its tier,
        tally the layers, list I9 unanchored, and name the nodes and their
        neighbours in `changedNodeIds` / `affectedNodeIds`.
    """
    # Arrange
    loaded = facets.load_graph(top, _HEAD)

    # Act
    built = overlay.build(chain, loaded, top, ledger_path=None, head=_HEAD)

    # Assert
    assert built["kind"] == "findings-overlay" and built["version"] == overlay.OVERLAY_VERSION
    assert built["graphCommit"] == _HEAD and built["round"] == 2 and built["ledger"] is None
    assert built["nodes"] == {
        "file:docs/notes.md": [{"id": "A1", "tier": "advisory", "nature": "correctness"}],
        "file:src/caller.py": [{"id": "B2", "tier": "blocking", "nature": "correctness"}],
        "function:src/app.py:run": [{"id": "A2", "tier": "advisory", "nature": "correctness"}],
    }
    assert built["layers"]["layer:core"] == {"findings": ["B2", "A2"], "tiers": {"blocking": 1, "advisory": 1}}
    assert built["unanchored"] == ["I9"]
    assert built["changedNodeIds"] == sorted(built["nodes"])
    assert set(built["affectedNodeIds"]).isdisjoint(built["changedNodeIds"])
    assert [r["basis"] for r in built["regressionOf"]] == ["established", "stated"]


def test_build_should_name_the_ledger_it_was_drawn_from(top, chain):
    """Test a recorded chain's overlay names its ledger.

    Given:
        The chain and a ledger path.
    When:
        build is called with it.
    Then:
        `ledger` should be that path.
    """
    # Arrange
    loaded = facets.load_graph(top, _HEAD)

    # Act
    built = overlay.build(chain, loaded, top, ledger_path=".sdlc/reviews/issue-#40/iterate-1.json", head=_HEAD)

    # Assert
    assert built["ledger"] == ".sdlc/reviews/issue-#40/iterate-1.json"


def test_build_should_name_the_one_hop_neighbours_of_the_nodes_holding_findings(top, chain):
    """Test `affectedNodeIds` is the changed nodes' one-hop neighbourhood.

    Given:
        A latest round whose only finding is anchored on the caller, in the
        edge chain caller → run → notes.
    When:
        build is called.
    Then:
        `affectedNodeIds` should be `run` only, not `notes` two hops away.
    """
    # Arrange
    chain["rounds"][1]["findings"] = {"B2": chain["rounds"][1]["findings"]["B2"]}

    # Act
    built = overlay.build(chain, facets.load_graph(top, _HEAD), top, ledger_path=None, head=_HEAD)

    # Assert
    assert built["changedNodeIds"] == ["file:src/caller.py"]
    assert built["affectedNodeIds"] == ["function:src/app.py:run"]
