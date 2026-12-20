"""``review-<#>/findings-overlay.json``: a review's open findings laid over the knowledge graph.

The overlay follows Understand-Anything's ``diff-overlay.json`` pattern: it
names graph nodes and never edits the graph. Per node and per layer it holds
the finding ids and tiers anchored there; it pairs each remediation commit
(its ``Remediates:`` trailer) with the nodes that commit changed; it records
each regression relation with its ``basis`` — ``established`` (an
``**Origin:** regression of …`` the counterfactual check attributed) or
``stated`` (a ``**Residue of:**`` line a consolidator wrote); and it repeats
the diff overlay's own two keys, ``changedNodeIds`` and ``affectedNodeIds``,
so the graph tool's dashboard, which reads only those, shows which parts of
the architecture hold open findings with no change on its side.

It is written only beside a graph that is current for the review's latest
round (`facets.load_graph`); a stale or absent graph writes none. No
suspected-regression hint is computed: graph proximity over-flags new
findings, so attribution stays with the counterfactual check.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path

from sdlc import attribution, facets

OVERLAY_VERSION = "1.0.0"

# Per path at one commit: its path at a later one (``None`` when deleted)
# and the ``-U0`` hunks between them, ``(old start, old count, new start,
# new count)``.
type _Moves = dict[str, tuple[str | None, list[tuple[int, int, int, int]]]]

def adjacency(graph: facets.Graph) -> dict[str, set[str]]:
    """Return the graph's edges as undirected adjacency."""
    adjacent: dict[str, set[str]] = defaultdict(set)
    for source, target in graph.edges:
        adjacent[source].add(target)
        adjacent[target].add(source)
    return adjacent


def layer_of(graph: facets.Graph) -> dict[str, str]:
    """Return each node's layer id; a node inside a file takes its file node's layer."""
    layers = {node: layer for layer, members in graph.layers for node in members}
    for node in graph.nodes:
        if node.id in layers:
            continue
        file_layer = layers.get(f"file:{node.path}")
        if file_layer is not None:
            layers[node.id] = file_layer
    return layers


def anchors(ledger: dict, graph: facets.Graph) -> dict[str, str | None]:
    """Return each finding's anchor on ``graph``: the one its round recorded, else resolved on it.

    A recorded anchor was resolved on the graph of the round that wrote it;
    it is used only while ``graph`` still holds a node of that id, and a
    finding whose node was renamed or removed since is anchored again by its
    reference, so every anchor names a node of ``graph``.
    """
    known = {node.id for node in graph.nodes}
    resolved: dict[str, str | None] = {}
    for record in ledger["rounds"]:
        for finding, facet in record["findings"].items():
            recorded = facet.get("anchor")
            if isinstance(recorded, dict) and recorded.get("node") in known:
                resolved[finding] = recorded["node"]
            elif resolved.get(finding) is None:
                resolved[finding] = facets.anchor_for(facet.get("reference") or "", graph)
    return resolved


def readable_commit(top: Path, sha: str, final: str | None) -> str | None:
    """Return the one of ``sha`` and the commit it was folded into (``final``) git can read, ``sha`` first.

    The finalize autosquash rewrites a run's history, so a remediation
    commit's own object may be gone while the commit it was folded into is
    readable. ``None`` when git can read neither.
    """
    for candidate in (sha, final):
        if not candidate:
            continue
        try:
            attribution.git(top, "cat-file", "-e", f"{candidate}^{{commit}}")
        except ValueError:
            continue
        return candidate
    return None


def changed_nodes(top: Path, graph: facets.Graph, sha: str, head: str | None) -> list[str]:
    """Return the nodes of ``graph`` the commit ``sha`` changed, empty when git cannot read it.

    ``graph`` is current for ``head``, the review's latest round, so each
    new-side line of the commit's diff is first carried to where it stands
    at ``head`` (`_line_at`, over ``git diff -U0 -M <sha> <head>``): shifted by
    the lines later commits added or removed above it, following a rename,
    and dropped when a later commit changed it, since that code no longer
    stands. The carried line is anchored as `facets.anchor_for` anchors a
    finding's reference: on the innermost node whose line range contains
    it, else on the file's node; a line of a file the graph holds no node
    for names none. With no ``head``, or when git cannot diff the two, the
    lines are anchored as the commit left them.
    """
    try:
        diff = attribution.git(top, "show", "-U0", "--format=", "--no-color", sha)
    except ValueError:
        return []
    moves = _moves(top, sha, head)
    changed: list[str] = []
    for path, _, line, _ in attribution.diff_hunks(diff):
        moved = _line_at(moves, path, line)
        if moved is None:
            continue
        node = facets.anchor_for(f"{moved[0]}:{moved[1]}", graph)
        if node is not None and node not in changed:
            changed.append(node)
    return changed


def build(ledger: dict, graph: facets.Graph, top: Path, *, ledger_path: str | None, head: str | None) -> dict:
    """Return the overlay of the ledger's latest round on ``graph``, current for ``head``."""
    record = ledger["rounds"][-1]
    anchor = anchors(ledger, graph)
    layers_of = layer_of(graph)
    nodes: dict[str, list[dict]] = {}
    layers: dict[str, dict] = {}
    unanchored = []
    for finding, facet in record["findings"].items():
        node = anchor.get(finding)
        if node is None:
            unanchored.append(finding)
            continue
        nodes.setdefault(node, []).append(
            {"id": finding, "tier": facet["severity"], "nature": facet.get("nature")}
        )
        layer = layers_of.get(node)
        if layer is not None:
            tally = layers.setdefault(layer, {"findings": [], "tiers": {}})
            tally["findings"].append(finding)
            tally["tiers"][facet["severity"]] = tally["tiers"].get(facet["severity"], 0) + 1
    changed_ids = sorted(nodes)
    adjacent = adjacency(graph)
    affected = sorted({n for c in changed_ids for n in adjacent.get(c, ())} - set(changed_ids))
    return {
        "version": OVERLAY_VERSION,
        "kind": "findings-overlay",
        "generatedAt": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "graphCommit": graph.commit,
        "ledger": ledger_path,
        "round": record["round"],
        "document": record["document"],
        "nodes": nodes,
        "layers": layers,
        "unanchored": unanchored,
        "remediates": remediates(ledger, graph, top, head),
        "regressionOf": regression_of(ledger),
        "changedNodeIds": changed_ids,
        "affectedNodeIds": affected,
    }


def remediates(ledger: dict, graph: facets.Graph, top: Path, head: str | None) -> list[dict]:
    """Return each remediation commit with the findings it remediates and the nodes it changed.

    The nodes are read from the commit itself, else from the commit the
    finalize autosquash folded it into (`readable_commit`), as the page's
    click-through reads its diff, and carried to ``head``, the commit
    ``graph`` is current for (`changed_nodes`). An entry whose nodes were
    read from the folded commit names it as ``read_from``, since they are
    then everything that commit changed, not the remediation's own.
    """
    finals = final_commits(ledger)
    pairs = []
    seen: set[str] = set()
    for record in ledger["rounds"]:
        for commit in record.get("remediation_commits") or []:
            sha = commit.get("sha")
            if not sha or sha in seen:
                continue
            seen.add(sha)
            readable = readable_commit(top, sha, commit.get("final") or finals.get(sha))
            pair = {
                "commit": sha,
                "findings": list(commit.get("findings") or []),
                "nodes": changed_nodes(top, graph, readable, head) if readable else [],
                "round": record["round"],
            }
            if readable and readable != sha:
                pair["read_from"] = readable
            pairs.append(pair)
    return pairs


def final_commits(ledger: dict) -> dict[str, str | None]:
    """Return the commit the finalize autosquash folded each recorded remediation commit into.

    A round lists a commit without the ``final`` the ledger's recorded
    section maps it to.
    """
    recorded = (ledger.get("recorded") or {}).get("commits") or []
    return {c["sha"]: c.get("final") for c in recorded if c.get("sha")}


def regression_of(ledger: dict) -> list[dict]:
    """Return every regression relation the ledger records, each with its ``basis``.

    ``established`` from a round's ``regressions`` (the counterfactual
    check's ``**Origin:**``), ``stated`` from a finding's ``residue_of``; a
    pair the check established is not repeated as stated.
    """
    relations = []
    established: set[tuple[str, str]] = set()
    for record in ledger["rounds"]:
        for item in record.get("regressions") or []:
            relations.append({"id": item["id"], "of": list(item["of"]), "basis": "established"})
            established |= {(item["id"], of) for of in item["of"]}
    stated: dict[str, list[str]] = {}
    for record in ledger["rounds"]:
        for finding, facet in record["findings"].items():
            for of in facet.get("residue_of") or []:
                if (finding, of) not in established and of not in stated.setdefault(finding, []):
                    stated[finding].append(of)
    relations += [{"id": finding, "of": of, "basis": "stated"} for finding, of in stated.items() if of]
    return relations


def _moves(top: Path, sha: str, head: str | None) -> _Moves:
    """Return, per path at ``sha``, its path at ``head`` and the ``-U0`` hunks between them (`_line_at`)."""
    if not head:
        return {}
    try:
        diff = attribution.git(top, "diff", "-U0", "-M", "--no-color", sha, head)
    except ValueError:
        return {}
    return {
        file.old: (file.new, [(h.old_start, h.old_count, h.new_start, h.new_count) for h in file.hunks])
        for file in attribution.diff_files(diff)
        if file.old is not None
    }


def _line_at(moves: _Moves, path: str, line: int) -> tuple[str, int] | None:
    """Return where ``path:line`` stands after the changes ``moves`` holds, ``None`` when they changed it.

    ``moves`` maps a path to its path afterwards (``None`` when deleted) and
    its ``-U0`` hunks ``(old start, old count, new start, new count)``; a
    path it does not name is unchanged. A line inside a hunk's old range is
    changed; a line past a hunk (past its start, for a pure insertion) is
    shifted by the hunk's new count less its old count.
    """
    if path not in moves:
        return path, line
    after, hunks = moves[path]
    if after is None:
        return None
    shift = 0
    for start, count, _, new_count in hunks:
        if count and start <= line < start + count:
            return None
        if (count and line >= start + count) or (not count and line > start):
            shift += new_count - count
    return after, line + shift
