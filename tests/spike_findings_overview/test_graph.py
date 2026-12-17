"""Tests for spikes.findings_overview.graph — the stand-in Understand-Anything graph.

`adjacency` and `within` are pure and tested here. `build`, `load` and
`changed_nodes` read a commit through git, so their tests build a real
repository and are in `tests/integration/spike_findings_overview/test_graph.py`.
"""

from __future__ import annotations

from hypothesis import given, settings
from hypothesis import strategies as st

from spikes.findings_overview import graph


def test_adjacency_should_read_edges_both_ways():
    """Test the adjacency used for hops ignores edge direction.

    Given:
        Edges a → b and b → c.
    When:
        adjacency is called.
    Then:
        b should neighbour a and c, and a and c only b.
    """
    # Arrange
    raw = {"edges": [{"source": "a", "target": "b"}, {"source": "b", "target": "c"}]}

    # Act
    adjacent = graph.adjacency(raw)

    # Assert
    assert dict(adjacent) == {"a": {"b"}, "b": {"a", "c"}, "c": {"b"}}


def test_within_should_return_each_node_with_its_hop_distance():
    """Test nodes within a number of hops are returned with their distance.

    Given:
        A chain a — b — c — d.
    When:
        within is called from a with one and with two hops.
    Then:
        One hop should reach b, two hops b and c.
    """
    # Arrange
    adjacent = {"a": {"b"}, "b": {"a", "c"}, "c": {"b", "d"}, "d": {"c"}}

    # Act
    one, two = graph.within(adjacent, {"a"}), graph.within(adjacent, {"a"}, hops=2)

    # Assert
    assert one == {"a": 0, "b": 1}
    assert two == {"a": 0, "b": 1, "c": 2}


_node = st.sampled_from("abcdefgh")


@given(st.lists(st.tuples(_node, _node)), st.sets(_node, min_size=1), st.integers(0, 3))
@settings(max_examples=150)
def test_within_should_place_seeds_at_zero_and_nothing_beyond_the_hops(edges, seeds, hops):
    """Test hop distances are bounded and seeds are their own origin.

    Given:
        Any undirected graph over a few nodes, any seeds and up to three hops.
    When:
        within is called.
    Then:
        Every seed should be at distance 0, every distance at most `hops`,
        and every node at distance d > 0 should neighbour one at d − 1.
    """
    # Arrange
    adjacent = graph.adjacency({"edges": [{"source": s, "target": t} for s, t in edges]})

    # Act
    distance = graph.within(adjacent, seeds, hops=hops)

    # Assert
    assert all(distance[s] == 0 for s in seeds)
    assert all(d <= hops for d in distance.values())
    assert all(
        any(distance.get(n) == d - 1 for n in adjacent[node]) for node, d in distance.items() if d > 0
    )
