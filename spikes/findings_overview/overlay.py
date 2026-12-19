"""The ``findings-overlay.json`` prototype, and the suspected-regression hint.

The overlay sits next to the ledger and follows Understand-Anything's
``diff-overlay.json`` pattern: it names graph nodes, never edits the graph.
Per graph node and per layer it holds the finding ids and tiers anchored
there; it carries the ``remediates`` and ``regressionOf`` pairs; and it
repeats the diff overlay's own two keys, ``changedNodeIds`` and
``affectedNodeIds``, so the graph tool's dashboard, which understands only
those, can show it unchanged (nodes holding an open finding as changed,
their one-hop neighbours as affected).

The suspected-regression hint is non-gating: a finding new in round ``k``
whose anchor is within one hop of a node the remediation between rounds
``k-1`` and ``k`` changed, and whose origin no counterfactual check
established, is flagged together with the earlier findings remediated near
the same change.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sdlc import facets

from . import graph as graphs

OVERLAY_VERSION = "0.1.0"


def anchors(ledger: dict, round_graphs: list[facets.Graph]) -> dict[str, str | None]:
    """Return each finding's anchor, resolved against the graph of the round it was first written in."""
    resolved: dict[str, str | None] = {}
    for record, graph in zip(ledger["rounds"], round_graphs):
        for fid, facet in record["findings"].items():
            if fid in resolved:
                continue
            recorded = facet.get("anchor")
            resolved[fid] = recorded["node"] if recorded else facets.anchor_for(facet["reference"], graph)
    return resolved


def suspected(
    ledger: dict,
    raw_graphs: list[dict],
    changed: list[set[str]],
    anchor: dict[str, str | None],
    *,
    exact: bool = False,
) -> list[dict]:
    """Return the suspected regressions of every round after the first.

    ``changed[k]`` is the node set the remediation before round ``k`` (0-based)
    changed, empty for round 1. As the issue states it, a finding is flagged
    when its anchor is within one hop of a changed node, and its candidate
    causes are the findings closed that round whose anchors are within
    one hop of the same changed node. ``exact`` is the narrower variant the
    spike also measured: the anchor itself changed, and a candidate cause's
    anchor changed too and is within one hop of it.
    """
    hints = []
    rounds = ledger["rounds"]
    for index in range(1, len(rounds)):
        record = rounds[index]
        adjacent = graphs.adjacency(raw_graphs[index])
        near_change = graphs.within(adjacent, changed[index], hops=1)
        # Only a closed finding had its code changed for it; a rejected or
        # vanished one cannot be the remediation that caused a regression.
        remediated = [fid for fid, outcome in record["outcomes"].items() if outcome == "closed"]
        for fid in record["new"]:
            facet = record["findings"][fid]
            node = anchor.get(fid)
            if node is None or facet.get("inflow") == "regression" or node not in near_change:
                continue
            if exact and near_change[node] != 0:
                continue
            touching = graphs.within(adjacent, {node}, hops=1)
            if exact:
                causes = sorted(
                    other for other in remediated if anchor.get(other) in changed[index] and anchor[other] in touching
                )
            else:
                causes = sorted(
                    other
                    for other in remediated
                    if anchor.get(other) is not None
                    and graphs.within(adjacent, {anchor[other]}, hops=1).keys() & touching.keys() & changed[index]
                )
            hints.append(
                {
                    "id": fid,
                    "round": record["round"],
                    "node": node,
                    "distance": near_change[node],
                    "of": causes,
                    "stated": facet.get("stated_of", []),
                }
            )
    return hints


def evaluate(ledger: dict, hints: list[dict]) -> dict:
    """Return how the hints compare with the residues the consolidators stated.

    The stated residues are the only cause → effect record the archived
    chains hold, and an incomplete one (a consolidator notes a residue when
    it notices one), so ``precision`` is a lower bound.
    """
    new = [i for r in ledger["rounds"][1:] for i in r["new"]]
    stated = {(p["id"], p["of"]) for r in ledger["rounds"] for p in r["stated_residues"]}
    stated_ids = {fid for fid, _ in stated}
    flagged = {h["id"] for h in hints}
    pairs = {(h["id"], of) for h in hints for of in h["of"]}
    return {
        "new": len(new),
        "flagged": len(flagged),
        "stated": len(stated_ids),
        "stated_flagged": len(stated_ids & flagged),
        "pairs": len(pairs),
        "stated_pairs": len(stated),
        "stated_pairs_found": len(stated & pairs),
    }


def build(
    ledger: dict, raw_graph: dict, round_index: int, anchor: dict[str, str | None], hints: list[dict]
) -> dict:
    """Return the overlay of round ``round_index`` (0-based) of ``ledger`` on ``raw_graph``."""
    record = ledger["rounds"][round_index]
    layer_of = {node: layer["id"] for layer in raw_graph["layers"] for node in layer["nodeIds"]}
    file_of = {node["id"]: f"file:{node['filePath']}" for node in raw_graph["nodes"]}
    nodes: dict[str, list[dict]] = {}
    layers: dict[str, dict] = {}
    unanchored = []
    for fid, facet in record["findings"].items():
        node = anchor.get(fid)
        if node is None:
            unanchored.append(fid)
            continue
        entry = {"id": fid, "tier": facet["severity"], "nature": facet["nature"]}
        nodes.setdefault(node, []).append(entry)
        layer = layer_of.get(file_of.get(node, node))
        if layer is not None:
            tally = layers.setdefault(layer, {"findings": [], "tiers": {}})
            tally["findings"].append(fid)
            tally["tiers"][facet["severity"]] = tally["tiers"].get(facet["severity"], 0) + 1
    regression_of = [
        {"id": pair["id"], "of": [pair["of"]], "basis": "stated"}
        for r in ledger["rounds"][: round_index + 1]
        for pair in r["stated_residues"]
    ]
    regression_of += [
        {"id": item["id"], "of": item["of"], "basis": "established"}
        for r in ledger["rounds"][: round_index + 1]
        for item in r["regressions"]
    ]
    regression_of += [
        {"id": h["id"], "of": h["of"], "basis": "suspected", "distance": h["distance"]}
        for h in hints
        if h["round"] <= record["round"]
    ]
    # A closed finding paired with the node it was anchored to: the node its
    # remediation answered. Remediation commits (`Remediates:` trailers) would
    # name the changed nodes exactly; the archived chains carry none.
    remediates = [
        {"finding": fid, "node": anchor[fid], "round": r["round"]}
        for r in ledger["rounds"][1 : round_index + 1]
        for fid, outcome in r["outcomes"].items()
        if outcome == "closed" and anchor.get(fid)
    ]
    changed_ids = sorted(nodes)
    affected = sorted(set(graphs.within(graphs.adjacency(raw_graph), set(changed_ids), hops=1)) - set(changed_ids))
    return {
        "version": OVERLAY_VERSION,
        "kind": "findings-overlay",
        "generatedAt": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "graphCommit": raw_graph["project"]["gitCommitHash"],
        "ledger": f".sdlc/reviews/issue-#{ledger['issue']}/review-{ledger['review']}/iterate.json",
        "round": record["round"],
        "document": record["document"],
        "nodes": nodes,
        "layers": layers,
        "unanchored": unanchored,
        "remediates": remediates,
        "regressionOf": regression_of,
        "changedNodeIds": changed_ids,
        "affectedNodeIds": affected,
    }
