"""Tests for spikes.findings_overview.overview — the self-contained HTML overview.

Each view is rendered from a ledger in the shape `chains.build_ledger`
returns, constructed here directly.
"""

from __future__ import annotations

import re

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from spikes.findings_overview import chains, overview


def _facet(severity, subsystem="parser", nature="correctness", inflow="baseline", title="A problem"):
    return {"severity": severity, "subsystem": subsystem, "nature": nature, "inflow": inflow, "title": title}


def _round(number, findings, *, new=(), outcomes=None, stated=(), regressions=()):
    return {
        "round": number,
        "findings": findings,
        "new": list(new),
        "outcomes": outcomes or {},
        "stated_residues": [{"id": i, "of": o} for i, o in stated],
        "regressions": list(regressions),
    }


@pytest.fixture
def ledger():
    """Three rounds: B1 carried throughout, A1 closed leaving residue A2, I1 rejected, B2 latent."""
    return {
        "issue": 44,
        "review": 1,
        "rounds": [
            _round(1, {"B1": _facet("blocking"), "A1": _facet("advisory", "docs", "docs-drift"), "I1": _facet("incidental")}),
            _round(
                2,
                {
                    "B1": _facet("blocking"),
                    "A2": _facet("advisory", "docs", "docs-drift", "stated", title="<script>alert(1)</script>"),
                    "B2": _facet("blocking", inflow="latent"),
                },
                new=["A2", "B2"],
                outcomes={"A1": "closed", "B1": "carried", "I1": "rejected"},
                stated=[("A2", "A1")],
            ),
            _round(
                3,
                {"B1": _facet("advisory")},
                outcomes={"A2": "closed", "B1": "carried", "B2": "vanished"},
            ),
        ],
    }


# ---------------------------------------------------------------------------
# The alluvial chart
# ---------------------------------------------------------------------------


def test_sankey_should_lay_out_tiers_outcomes_and_inflows_per_round(ledger):
    """Test the alluvial chart's nodes sit in the layer of the round they describe.

    Given:
        The three-round ledger.
    When:
        sankey is called.
    Then:
        Round k's tiers and the outcomes of round k − 1 should sit in layer
        2(k − 1), and round k's inflows in the layer before it.
    """
    # Act
    nodes, _ = overview.sankey(ledger)

    # Assert
    assert {node: layer for node, (layer, _, _) in nodes.items()} == {
        "r1:blocking": 0,
        "r1:advisory": 0,
        "r1:incidental": 0,
        "out2:closed": 2,
        "out2:rejected": 2,
        "in2:stated": 1,
        "in2:latent": 1,
        "r2:blocking": 2,
        "r2:advisory": 2,
        "out3:closed": 4,
        "out3:vanished": 4,
        "r3:advisory": 4,
    }


def test_sankey_should_link_each_finding_from_its_tier_to_its_fate(ledger):
    """Test every link carries the findings it stands for.

    Given:
        The three-round ledger, where B1 moves from blocking to advisory in
        round 3.
    When:
        sankey is called.
    Then:
        It should link carried findings between tiers, departing ones to
        their outcome, and new ones from their inflow.
    """
    # Act
    _, links = overview.sankey(ledger)

    # Assert
    assert sorted(links) == sorted(
        [
            ("r1:advisory", "out2:closed", 1, "A1"),
            ("r1:blocking", "r2:blocking", 1, "B1"),
            ("r1:incidental", "out2:rejected", 1, "I1"),
            ("in2:stated", "r2:advisory", 1, "A2"),
            ("in2:latent", "r2:blocking", 1, "B2"),
            ("r2:advisory", "out3:closed", 1, "A2"),
            ("r2:blocking", "r3:advisory", 1, "B1"),
            ("r2:blocking", "out3:vanished", 1, "B2"),
        ]
    )


_TIER = st.sampled_from(chains.TIERS)


@st.composite
def _ledgers(draw):
    """Ledgers of up to four rounds whose outcomes are consistent with their finding sets."""
    ids = [f"F{i}" for i in range(6)]
    rounds = []
    previous: dict[str, dict] = {}
    for number in range(1, draw(st.integers(1, 4)) + 1):
        open_ids = draw(st.sets(st.sampled_from(ids)))
        findings = {
            fid: _facet(draw(_TIER), inflow=draw(st.sampled_from(chains.INFLOWS))) for fid in sorted(open_ids)
        }
        outcomes = {
            fid: "carried" if fid in findings else draw(st.sampled_from(chains.OUTCOMES[1:])) for fid in previous
        }
        new = [fid for fid in findings if fid not in previous] if number > 1 else []
        rounds.append(_round(number, findings, new=new, outcomes=outcomes))
        previous = findings
    return {"issue": 1, "review": 1, "rounds": rounds}


@given(_ledgers())
@settings(max_examples=150)
def test_sankey_should_conserve_findings_between_rounds(ledger):
    """Test no finding is lost or invented between two rounds of the alluvial chart.

    Given:
        Any ledger whose outcomes cover the previous round's open findings.
    When:
        sankey is called.
    Then:
        For every round after the first, the links out of the previous
        round's tier nodes should sum to its open findings per tier, and the
        links into this round's tier nodes to its open findings per tier.
    """
    # Act
    _, links = overview.sankey(ledger)

    # Assert
    rounds = ledger["rounds"]
    for k in range(2, len(rounds) + 1):
        for tier in chains.TIERS:
            before = sum(1 for f in rounds[k - 2]["findings"].values() if f["severity"] == tier)
            now = sum(1 for f in rounds[k - 1]["findings"].values() if f["severity"] == tier)
            assert sum(v for s, _, v, _ in links if s == f"r{k - 1}:{tier}") == before
            assert sum(v for _, t, v, _ in links if t == f"r{k}:{tier}") == now


def test_alluvial_should_say_so_when_there_are_no_findings():
    """Test a chain with nothing open draws no chart.

    Given:
        A one-round ledger with no findings.
    When:
        alluvial is called.
    Then:
        It should return the empty message.
    """
    # Arrange
    empty = {"issue": 1, "review": 1, "rounds": [_round(1, {})]}

    # Act
    html = overview.alluvial(empty)

    # Assert
    assert html == "<p>No findings.</p>"


def test_alluvial_should_draw_an_svg_naming_every_round(ledger):
    """Test the alluvial chart is an inline SVG with a column per round.

    Given:
        The three-round ledger.
    When:
        alluvial is called.
    Then:
        It should be one SVG labelling rounds 1 to 3 with a link per sankey link.
    """
    # Act
    html = overview.alluvial(ledger)

    # Assert
    assert html.startswith("<svg") and html.endswith("</svg>")
    assert all(f">Round {k}</text>" in html for k in (1, 2, 3))
    assert html.count('class="link"') == len(overview.sankey(ledger)[1])


# ---------------------------------------------------------------------------
# The other views
# ---------------------------------------------------------------------------


def test_origin_bars_should_stack_each_rounds_findings_by_origin(ledger):
    """Test each round's bar is split by origin, with its total.

    Given:
        The three-round ledger: round 2 holds one baseline, one stated and
        one latent finding.
    When:
        origin_bars is called.
    Then:
        It should draw a segment per origin present with its count, and label
        each round's total.
    """
    # Act
    html = overview.origin_bars(ledger)

    # Assert
    assert "<title>Round 2: 1 stated</title>" in html
    assert "<title>Round 2: 1 latent</title>" in html
    assert "<title>Round 1: 3 baseline</title>" in html
    assert re.findall(r'text-anchor="middle">(\d+)</text>', html) == ["3", "3", "1"]


def test_distinct_should_return_each_finding_with_its_last_facets(ledger):
    """Test a finding carried across rounds is counted once, as last written.

    Given:
        B1, blocking in rounds 1 and 2 and advisory in round 3.
    When:
        distinct is called.
    Then:
        It should hold each of the five ids once, and B1 as advisory.
    """
    # Act
    found = overview.distinct(ledger)

    # Assert
    assert sorted(found) == ["A1", "A2", "B1", "B2", "I1"]
    assert found["B1"]["severity"] == "advisory"


def test_heatmap_should_count_distinct_findings_per_subsystem_and_nature(ledger):
    """Test each heatmap cell holds the number of findings with that subsystem and nature.

    Given:
        Two docs-drift findings in docs and three correctness findings in the
        parser.
    When:
        heatmap is called.
    Then:
        It should have a docs × docs-drift cell of 2 and a parser ×
        correctness cell of 3, and no column for an unused nature.
    """
    # Act
    html = overview.heatmap(ledger)

    # Assert
    assert "<title>docs × docs-drift: 2 (A1, A2)</title>" in html
    assert "<title>parser × correctness: 3 (B1, I1, B2)</title>" in html
    assert ">security</text>" not in html


def test_heatmap_should_show_every_finding_and_say_how_many_natures_were_remapped(ledger):
    """Test the heatmap places every distinct finding and reports the remapped count.

    Given:
        The ledger with I1 recorded as unassigned and a spike stamp counting
        one remapped nature.
    When:
        heatmap is called.
    Then:
        Its cells should total the five distinct findings, and a note should
        say one finding is shown as unassigned.
    """
    # Arrange
    ledger["rounds"][0]["findings"]["I1"]["nature"] = "unassigned"
    ledger["spike"] = {"natures_remapped": 1}

    # Act
    html = overview.heatmap(ledger)

    # Assert
    assert sum(int(n) for n in re.findall(r": (\d+) \(", html)) == 5
    assert "<title>parser × unassigned: 1 (I1)</title>" in html
    assert "1 finding(s) graded outside the shipped taxonomy are shown as unassigned." in html


def test_heatmap_should_add_no_note_when_no_nature_was_remapped(ledger):
    """Test a ledger with nothing remapped gets no note.

    Given:
        The ledger with no spike stamp.
    When:
        heatmap is called.
    Then:
        It should carry no remapped-nature note.
    """
    # Act
    html = overview.heatmap(ledger)

    # Assert
    assert "outside the shipped taxonomy" not in html


def test_heatmap_should_say_so_when_there_are_no_findings():
    """Test a chain with no findings draws no heatmap.

    Given:
        A one-round ledger with no findings.
    When:
        heatmap is called.
    Then:
        It should return the empty message.
    """
    # Act
    html = overview.heatmap({"rounds": [_round(1, {})]})

    # Assert
    assert html == "<p>No findings.</p>"


def test_causal_graph_should_draw_stated_edges_solid_and_suspected_ones_dashed(ledger):
    """Test the causal graph distinguishes a stated residue from a suspicion.

    Given:
        The stated residue A2 of A1, and hints suspecting A2 of A1 again
        and B2 of B1.
    When:
        causal_graph is called.
    Then:
        A1 → A2 should be drawn once, solid, and B1 → B2 dashed.
    """
    # Arrange
    hints = [{"id": "A2", "of": ["A1"]}, {"id": "B2", "of": ["B1"]}]

    # Act
    html = overview.causal_graph(ledger, hints)

    # Assert
    assert html.count("<title>A1 → A2:") == 1
    assert '<title>A1 → A2: stated</title>' in html
    dashed = re.search(r'<path [^>]*stroke-dasharray[^>]*><title>([^<]*)</title>', html)
    assert dashed is not None and dashed.group(1) == "B1 → B2: suspected"


def test_causal_graph_should_draw_an_established_regression(ledger):
    """Test a regression the counterfactual check established is an edge.

    Given:
        Round 2 recording B2 as an established regression of B1.
    When:
        causal_graph is called with no hints.
    Then:
        It should draw B1 → B2 as established.
    """
    # Arrange
    ledger["rounds"][1]["regressions"] = [{"id": "B2", "of": ["B1"], "round": 1, "commit": "abc1234"}]

    # Act
    html = overview.causal_graph(ledger, [])

    # Assert
    assert "<title>B1 → B2: established</title>" in html


def test_causal_graph_should_say_so_without_any_edge():
    """Test a chain with no remediation → regression edge draws no graph.

    Given:
        A ledger with no stated residue, no regression and no hint.
    When:
        causal_graph is called.
    Then:
        It should return the no-edge message.
    """
    # Act
    html = overview.causal_graph({"rounds": [_round(1, {"B1": _facet("blocking")})]}, [])

    # Assert
    assert html.startswith("<p>No remediation → regression edge")


def test_layer_table_should_count_open_findings_per_layer_per_round():
    """Test the architectural view tabulates each layer's findings by round.

    Given:
        Two round overlays: core holding two findings then one, edge only in
        round 2.
    When:
        layer_table is called.
    Then:
        It should have a row per layer with its count per round, blank where
        the layer held none.
    """
    # Arrange
    overlays = [
        {"round": 1, "layers": {"layer:core": {"findings": ["B1", "A1"]}}},
        {"round": 2, "layers": {"layer:core": {"findings": ["B1"]}, "layer:edge": {"findings": ["A2"]}}},
    ]

    # Act
    html = overview.layer_table(overlays)

    # Assert
    assert '<tr><th>core</th><td title="B1, A1">2</td><td title="B1">1</td></tr>' in html
    assert '<tr><th>edge</th><td></td><td title="A2">1</td></tr>' in html


def test_timeline_should_show_each_findings_tier_per_round_and_how_it_left(ledger):
    """Test the timeline row of a finding reads across the rounds.

    Given:
        A1 open in round 1 and closed in round 2, and B1 open in all three.
    When:
        timeline is called.
    Then:
        A1's row should hold an advisory cell then `closed`, and B1's two
        blocking cells then an advisory one.
    """
    # Act
    html = overview.timeline(ledger)

    # Assert
    rows = {m.group(1): m.group(0) for m in re.finditer(r"<tr><th>(\w+)</th>.*?</tr>", html)}
    assert re.findall(r'title="(\w+)"', rows["A1"]) == ["advisory", "closed"]
    assert re.findall(r'title="(\w+)"', rows["B1"]) == ["blocking", "blocking", "advisory"]


# ---------------------------------------------------------------------------
# The page
# ---------------------------------------------------------------------------


def test_render_should_show_the_latest_chain_and_hide_the_rest(ledger):
    """Test the page opens on the most recent chain with a selector for the others.

    Given:
        Two ledgers.
    When:
        render is called.
    Then:
        It should hold a section per ledger, the second selected and shown
        and the first hidden.
    """
    # Arrange
    other = {**ledger, "issue": 43}

    # Act
    html = overview.render([other, ledger])

    # Assert
    assert '<section class="chain" id="c0" hidden>' in html
    assert '<section class="chain" id="c1">' in html
    assert '<option value="c1" selected>Issue #44, review 1 (3 rounds)</option>' in html


@pytest.mark.parametrize("with_overlays", [False, True], ids=["no-overlay", "overlay"])
def test_render_should_add_the_architectural_view_only_with_overlays(ledger, with_overlays):
    """Test the knowledge-graph layers appear only as an optional view.

    Given:
        One ledger, with and without its round overlays.
    When:
        render is called.
    Then:
        The architectural view should appear exactly when overlays are given.
    """
    # Arrange
    overlays = {"44.1": [{"round": 1, "layers": {"layer:core": {"findings": ["B1"]}}}]} if with_overlays else None

    # Act
    html = overview.render([ledger], overlays)

    # Assert
    assert ("Architectural view" in html) is with_overlays


def test_render_should_load_nothing_from_outside_the_page_and_escape_finding_text(ledger):
    """Test the page opens from disk and a finding's text cannot inject markup.

    Given:
        A ledger with a finding titled `<script>alert(1)</script>`.
    When:
        render is called.
    Then:
        The page should reference no external resource and carry the title
        escaped, never raw.
    """
    # Act
    html = overview.render([ledger])

    # Assert
    assert html.startswith("<!DOCTYPE html>")
    assert not re.search(r'(?:src|href)="(?:https?:)?//', html)
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
