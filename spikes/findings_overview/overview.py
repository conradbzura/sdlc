"""The self-contained HTML overview of one or more ledgers.

Pure rendering: each view is an inline SVG or table built from a ledger as
`chains.build_ledger` returns it, with no script dependency and no network
fetch, so the page opens from disk. Hover detail rides on SVG ``<title>``
elements; a small inline script switches between chains.

Views per chain:

* an alluvial chart of findings across rounds — open by tier, out to
  closed / rejected / reverted (and ``vanished`` for a finding a round
  dropped without recording why), in from the inflows `chains.INFLOWS`
  names;
* stacked open findings by origin per round;
* a subsystem × nature heatmap over the chain's distinct findings;
* a causal graph of remediation → regression edges (see `causal_graph`);
* a findings timeline table, the table view behind the charts;
* optionally, the architectural view: open findings per knowledge-graph
  layer, from the round overlays, when they are supplied.
"""

from __future__ import annotations

import html
from collections import Counter, defaultdict

from sdlc import pr_state

from . import chains

TIER_COLOURS = {"blocking": "#257de0", "advisory": "#f47230", "incidental": "#00b894"}
OUTCOME_COLOURS = {
    "closed": "#008a17",
    "rejected": "#6a4ce2",
    "reverted": "#ec4647",
    "vanished": "#9c9c9c",
}
INFLOW_COLOURS = {
    "baseline": "#84b9f3",
    "regression": "#ec4647",
    "stated": "#ee7fac",
    "latent": "#f2a600",
    "undetermined": "#6a4ce2",
    "unrecorded": "#b4b4b4",
}
# The sequential ramp the heatmap steps through, lightest (one finding) first.
RAMP = ("#cce3fd", "#9dc8f7", "#6aabf1", "#338ced", "#2370cd", "#1757ac", "#0e3d7e")

_NODE_W = 14
_COL_W = 120
_HEIGHT = 380
_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Review findings overview</title>
<style>
body {{ font: 14px/1.45 system-ui, sans-serif; color: #191919; background: #ffffff; margin: 24px; }}
h1 {{ font-size: 20px; }} h2 {{ font-size: 17px; margin-top: 8px; }} h3 {{ font-size: 14px; margin: 22px 0 6px; color: #444; }}
.viz {{ display: block; max-width: 100%; height: auto; }}
.viz .axis {{ font-size: 11px; fill: #666666; }}
.viz .label {{ font-size: 11px; fill: #191919; }}
.viz .cell {{ font-size: 11px; }}
.viz .grid {{ stroke: #e3e3e3; }}
.viz .empty {{ fill: #f6f6f6; }}
.viz .link {{ opacity: 0.35; }} .viz .link:hover {{ opacity: 0.7; }}
.summary {{ margin: 4px 0; padding-left: 18px; color: #444; }}
.key {{ display: inline-flex; align-items: center; margin-right: 12px; font-size: 12px; color: #444; }}
.key i {{ width: 10px; height: 10px; border-radius: 2px; margin-right: 4px; display: inline-block; }}
table.grid {{ border-collapse: collapse; font-size: 12px; }}
table.grid th, table.grid td {{ border: 1px solid #e3e3e3; padding: 2px 6px; text-align: left; }}
table.grid td.tier {{ color: #ffffff; text-align: center; font-weight: 600; }}
table.grid td.out {{ color: #666666; font-style: italic; }}
table.grid td.title {{ max-width: 520px; }}
.note {{ font-size: 12px; color: #666666; }}
header {{ display: flex; gap: 16px; align-items: baseline; flex-wrap: wrap; }}
</style>
</head>
<body>
<header><h1>Review findings overview</h1>
<label>Chain <select id="chain">
{options}
</select></label></header>
<p class="legend">{legend}</p>
{sections}
<script>
document.getElementById("chain").addEventListener("change", function (event) {{
  document.querySelectorAll("section.chain").forEach(function (section) {{
    section.hidden = section.id !== event.target.value;
  }});
}});
</script>
</body>
</html>
"""


def render(ledgers: list[dict], overlays: dict[str, list[dict]] | None = None, hints: dict[str, list[dict]] | None = None) -> str:
    """Return the overview page for ``ledgers``.

    ``overlays`` and ``hints`` are keyed by chain (``<issue>.<review>``):
    the per-round overlays for the architectural view and the
    suspected-regression hints for the causal graph. Both are optional.
    """
    overlays = overlays or {}
    hints = hints or {}
    options = []
    sections = []
    shown = len(ledgers) - 1  # the most recent chain opens first
    for index, ledger in enumerate(ledgers):
        key = f"{ledger['issue']}.{ledger['review']}"
        label = f"Issue #{ledger['issue']}, review {ledger['review']} ({len(ledger['rounds'])} rounds)"
        selected = " selected" if index == shown else ""
        options.append(f'<option value="c{index}"{selected}>{_e(label)}</option>')
        sections.append(_chain_section(index, ledger, overlays.get(key), hints.get(key, []), index != shown))
    return _PAGE.format(
        options="\n".join(options),
        sections="\n".join(sections),
        legend=_legend(),
    )


def sankey(ledger: dict) -> tuple[dict, list[tuple[str, str, int, str]]]:
    """Return the alluvial chart's nodes and links.

    A node is ``id → (layer, label, colour)``; a link is ``(source,
    target, value, tooltip)``. Round ``k``'s tiers and the outcomes of the
    findings round ``k-1`` held sit in layer ``2(k-1)``; round ``k``'s
    inflows sit in the layer before it.
    """
    nodes: dict[str, tuple[int, str, str]] = {}
    links: list[tuple[str, str, int, str]] = []
    rounds = ledger["rounds"]
    for k, record in enumerate(rounds, start=1):
        layer = 2 * (k - 1)
        for tier in chains.TIERS:
            if any(f["severity"] == tier for f in record["findings"].values()):
                nodes[f"r{k}:{tier}"] = (layer, f"{tier}", TIER_COLOURS[tier])
        if k == 1:
            continue
        previous = rounds[k - 2]["findings"]
        pairs: dict[tuple[str, str], list[str]] = defaultdict(list)
        for fid, outcome in record["outcomes"].items():
            source = f"r{k - 1}:{previous[fid]['severity']}"
            if outcome == "carried":
                target = f"r{k}:{record['findings'][fid]['severity']}"
            else:
                target = f"out{k}:{outcome}"
                nodes[target] = (layer, outcome, OUTCOME_COLOURS[outcome])
            pairs[(source, target)].append(fid)
        inflows: dict[tuple[str, str], list[str]] = defaultdict(list)
        for fid in record["new"]:
            facet = record["findings"][fid]
            inflow = facet.get("inflow", "unrecorded")
            source = f"in{k}:{inflow}"
            nodes[source] = (layer - 1, inflow, INFLOW_COLOURS.get(inflow, "#b4b4b4"))
            inflows[(source, f"r{k}:{facet['severity']}")].append(fid)
        for (source, target), ids in [*pairs.items(), *inflows.items()]:
            links.append((source, target, len(ids), ", ".join(ids)))
    return nodes, links


def alluvial(ledger: dict) -> str:
    """Return the alluvial chart of findings across the ledger's rounds."""
    nodes, links = sankey(ledger)
    if not nodes:
        return "<p>No findings.</p>"
    value_in: Counter = Counter()
    value_out: Counter = Counter()
    for source, target, value, _ in links:
        value_out[source] += value
        value_in[target] += value
    rounds = ledger["rounds"]
    for k, record in enumerate(rounds, start=1):
        for tier in chains.TIERS:
            node = f"r{k}:{tier}"
            if node in nodes and k == 1:
                value_in[node] = sum(1 for f in record["findings"].values() if f["severity"] == tier)
    size = {n: max(value_in[n], value_out[n], 1) for n in nodes}
    layers: dict[int, list[str]] = defaultdict(list)
    for node, (layer, _, _) in nodes.items():
        layers[layer].append(node)
    pad, gap = 6, 22
    totals = {
        layer: sum(size[n] for n in members) for layer, members in layers.items()
    }
    scale = (_HEIGHT - 40 - gap - pad * 6) / max(totals.values())
    position: dict[str, tuple[float, float]] = {}
    for layer, members in layers.items():
        order = sorted(members, key=_node_order)
        y = 24.0
        first_outcome = next((n for n in order if n.startswith("out")), None)
        for node in order:
            if node == first_outcome:
                y += gap
            position[node] = (y, size[node] * scale)
            y += size[node] * scale + pad
    width = (max(layers) + 1) * _COL_W + 60
    svg = [f'<svg class="viz" viewBox="0 0 {width} {_HEIGHT}" width="{width}" height="{_HEIGHT}" role="img" aria-label="Alluvial chart of findings across rounds">']
    for k in range(1, len(rounds) + 1):
        x = 2 * (k - 1) * _COL_W + 20
        svg.append(f'<text class="axis" x="{x}" y="14">Round {k}</text>')
    used_out: Counter = Counter()
    used_in: Counter = Counter()
    for source, target, value, ids in sorted(links, key=lambda link: (_node_order(link[0]), _node_order(link[1]))):
        sx = nodes[source][0] * _COL_W + 20 + _NODE_W
        tx = nodes[target][0] * _COL_W + 20
        sy = position[source][0] + used_out[source] * scale
        ty = position[target][0] + used_in[target] * scale
        h = value * scale
        used_out[source] += value
        used_in[target] += value
        mid = (sx + tx) / 2
        colour = nodes[target][2] if target.startswith("out") else nodes[source][2]
        path = (
            f"M{sx:.1f},{sy:.1f} C{mid:.1f},{sy:.1f} {mid:.1f},{ty:.1f} {tx:.1f},{ty:.1f} "
            f"L{tx:.1f},{ty + h:.1f} C{mid:.1f},{ty + h:.1f} {mid:.1f},{sy + h:.1f} {sx:.1f},{sy + h:.1f} Z"
        )
        tip = f"{nodes[source][1]} → {nodes[target][1]}: {value} ({ids})"
        svg.append(f'<path class="link" d="{path}" fill="{colour}"><title>{_e(tip)}</title></path>')
    for node, (layer, label, colour) in nodes.items():
        x = layer * _COL_W + 20
        y, h = position[node]
        svg.append(
            f'<rect x="{x}" y="{y:.1f}" width="{_NODE_W}" height="{max(h, 1):.1f}" rx="2" fill="{colour}">'
            f"<title>{_e(label)}: {size[node]}</title></rect>"
        )
        svg.append(f'<text class="label" x="{x + _NODE_W + 3}" y="{y + min(h, 14) / 2 + 4:.1f}">{_e(label)} {size[node]}</text>')
    svg.append("</svg>")
    return "".join(svg)


def origin_bars(ledger: dict) -> str:
    """Return stacked bars of each round's open findings by origin."""
    rounds = ledger["rounds"]
    counts = [Counter(f.get("inflow", "unrecorded") for f in r["findings"].values()) for r in rounds]
    peak = max((sum(c.values()) for c in counts), default=0) or 1
    bar_w, gap, height = 46, 30, 220
    width = len(rounds) * (bar_w + gap) + 200
    scale = (height - 40) / peak
    svg = [f'<svg class="viz" viewBox="0 0 {width} {height}" width="{width}" height="{height}" role="img" aria-label="Open findings by origin per round">']
    svg.append(f'<line class="grid" x1="30" y1="{height - 20}" x2="{width - 180}" y2="{height - 20}"/>')
    for index, count in enumerate(counts):
        x = 40 + index * (bar_w + gap)
        y = height - 20
        for inflow in chains.INFLOWS:
            value = count[inflow]
            if not value:
                continue
            h = value * scale
            svg.append(
                f'<rect x="{x}" y="{y - h + 1:.1f}" width="{bar_w}" height="{max(h - 2, 1):.1f}" rx="2" fill="{INFLOW_COLOURS[inflow]}">'
                f"<title>Round {rounds[index]['round']}: {value} {inflow}</title></rect>"
            )
            y -= h
        svg.append(f'<text class="axis" x="{x + bar_w / 2}" y="{height - 6}" text-anchor="middle">R{rounds[index]["round"]}</text>')
        svg.append(f'<text class="label" x="{x + bar_w / 2}" y="{y - 4:.1f}" text-anchor="middle">{sum(count.values())}</text>')
    present = [i for i in chains.INFLOWS if any(c[i] for c in counts)]
    for row, inflow in enumerate(present):
        y = 24 + row * 18
        svg.append(f'<rect x="{width - 170}" y="{y - 10}" width="12" height="12" rx="2" fill="{INFLOW_COLOURS[inflow]}"/>')
        svg.append(f'<text class="label" x="{width - 152}" y="{y}">{inflow}</text>')
    svg.append("</svg>")
    return "".join(svg)


def distinct(ledger: dict) -> dict[str, dict]:
    """Return each finding of the ledger once, with the facets it was last written with."""
    seen: dict[str, dict] = {}
    for record in ledger["rounds"]:
        for fid, facet in record["findings"].items():
            seen[fid] = facet
    return seen


def heatmap(ledger: dict) -> str:
    """Return the subsystem × nature heatmap of the ledger's distinct findings.

    A note under it says how many findings `chains.build_ledger` remapped to
    `pr_state.NATURE_UNASSIGNED` because their graded nature is not in the
    shipped taxonomy.
    """
    findings = distinct(ledger)
    natures = [*pr_state.NATURES, pr_state.NATURE_NONE, pr_state.NATURE_UNASSIGNED]
    cells: dict[tuple[str, str], list[str]] = defaultdict(list)
    for fid, facet in findings.items():
        cells[(facet["subsystem"], facet["nature"])].append(fid)
    # `.get`, not indexing: indexing the defaultdict would insert an empty
    # cell for every pair and keep every unused nature's column below.
    subsystems = sorted({s for s, _ in cells}, key=lambda s: -sum(len(cells.get((s, n), ())) for n in natures))
    natures = [n for n in natures if any((s, n) in cells for s in subsystems)]
    if not subsystems:
        return "<p>No findings.</p>"
    peak = max(len(v) for v in cells.values())
    cell, left, top = 40, 130, 110
    width = left + len(natures) * cell + 20
    height = top + len(subsystems) * cell + 10
    svg = [f'<svg class="viz" viewBox="0 0 {width} {height}" width="{width}" height="{height}" role="img" aria-label="Subsystem by nature heatmap">']
    for column, nature in enumerate(natures):
        x = left + column * cell + cell / 2
        svg.append(f'<text class="axis" transform="translate({x + 4},{top - 6}) rotate(-50)">{_e(nature)}</text>')
    for row, subsystem in enumerate(subsystems):
        y = top + row * cell
        svg.append(f'<text class="axis" x="{left - 6}" y="{y + cell / 2 + 4}" text-anchor="end">{_e(subsystem)}</text>')
        for column, nature in enumerate(natures):
            ids = cells.get((subsystem, nature), [])
            x = left + column * cell
            if not ids:
                svg.append(f'<rect class="empty" x="{x + 1}" y="{y + 1}" width="{cell - 2}" height="{cell - 2}" rx="3"/>')
                continue
            step = RAMP[min(len(RAMP) - 1, round((len(ids) - 1) / max(peak - 1, 1) * (len(RAMP) - 1)))]
            ink = "#ffffff" if RAMP.index(step) >= 3 else "#191919"
            svg.append(
                f'<rect x="{x + 1}" y="{y + 1}" width="{cell - 2}" height="{cell - 2}" rx="3" fill="{step}">'
                f"<title>{_e(subsystem)} × {_e(nature)}: {len(ids)} ({', '.join(ids)})</title></rect>"
            )
            svg.append(f'<text x="{x + cell / 2}" y="{y + cell / 2 + 4}" text-anchor="middle" fill="{ink}" class="cell">{len(ids)}</text>')
    svg.append("</svg>")
    remapped = ledger.get("spike", {}).get("natures_remapped", 0)
    if remapped:
        svg.append(f"<p>{remapped} finding(s) graded outside the shipped taxonomy are shown as {pr_state.NATURE_UNASSIGNED}.</p>")
    return "".join(svg)


def causal_graph(ledger: dict, hints: list[dict]) -> str:
    """Return the remediation → regression graph: stated and established edges solid, suspected dashed."""
    edges: list[tuple[str, str, str]] = []
    for record in ledger["rounds"]:
        for pair in record["stated_residues"]:
            edges.append((pair["of"], pair["id"], "stated"))
        for item in record["regressions"]:
            for of in item["of"]:
                edges.append((of, item["id"], "established"))
    for hint in hints:
        for of in hint["of"]:
            if (of, hint["id"], "stated") not in edges:
                edges.append((of, hint["id"], "suspected"))
    if not edges:
        return "<p>No remediation → regression edge was stated, established or suspected.</p>"
    first: dict[str, int] = {}
    for record in ledger["rounds"]:
        for fid in record["findings"]:
            first.setdefault(fid, record["round"])
    facets = distinct(ledger)
    involved = sorted({n for a, b, _ in edges for n in (a, b)}, key=lambda n: (first.get(n, 0), _id_key(n)))
    columns: dict[int, list[str]] = defaultdict(list)
    for node in involved:
        columns[first.get(node, 0)].append(node)
    row_h, col_w = 26, 170
    height = 40 + max(len(v) for v in columns.values()) * row_h
    width = 40 + len(ledger["rounds"]) * col_w
    position = {}
    for round_number, members in columns.items():
        for row, node in enumerate(members):
            position[node] = (30 + (round_number - 1) * col_w, 40 + row * row_h)
    svg = [
        f'<svg class="viz" viewBox="0 0 {width} {height}" width="{width}" height="{height}" role="img" aria-label="Remediation to regression graph">',
        '<defs><marker id="arrow" viewBox="0 0 10 10" refX="10" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse"><path d="M0,0 L10,5 L0,10 z" fill="#666666"/></marker></defs>',
    ]
    for round_number in range(1, len(ledger["rounds"]) + 1):
        svg.append(f'<text class="axis" x="{30 + (round_number - 1) * col_w}" y="18">Round {round_number}</text>')
    for source, target, kind in edges:
        if source not in position or target not in position:
            continue
        (x1, y1), (x2, y2) = position[source], position[target]
        dash = ' stroke-dasharray="4 3"' if kind == "suspected" else ""
        colour = {"stated": "#ee7fac", "established": "#ec4647", "suspected": "#9c9c9c"}[kind]
        svg.append(
            f'<path d="M{x1 + 46},{y1} C{x1 + 100},{y1} {x2 - 60},{y2} {x2 - 8},{y2}" fill="none" stroke="{colour}" stroke-width="2"{dash} marker-end="url(#arrow)">'
            f"<title>{source} → {target}: {kind}</title></path>"
        )
    for node, (x, y) in position.items():
        facet = facets.get(node, {})
        colour = TIER_COLOURS.get(facet.get("severity"), "#9c9c9c")
        title = f"{node} ({facet.get('severity')}, {facet.get('nature')}, {facet.get('subsystem')}): {facet.get('title', '')}"
        svg.append(f'<circle cx="{x}" cy="{y}" r="6" fill="{colour}" stroke="#ffffff" stroke-width="2"><title>{_e(title)}</title></circle>')
        svg.append(f'<text class="label" x="{x + 10}" y="{y + 4}">{_e(node)}</text>')
    svg.append("</svg>")
    return "".join(svg) + (
        '<p class="note">Solid pink: a residue the consolidator stated. Solid red: a regression the counterfactual check '
        "established. Dashed grey: suspected by graph proximity (non-gating).</p>"
    )


def layer_table(overlay_rounds: list[dict]) -> str:
    """Return a table of open findings per knowledge-graph layer, one column per round."""
    layers = sorted({layer for o in overlay_rounds for layer in o["layers"]})
    head = "".join(f"<th>R{o['round']}</th>" for o in overlay_rounds)
    rows = []
    for layer in layers:
        cells = []
        for o in overlay_rounds:
            tally = o["layers"].get(layer)
            cells.append(
                f'<td title="{_e(", ".join(tally["findings"]))}">{len(tally["findings"])}</td>' if tally else "<td></td>"
            )
        rows.append(f"<tr><th>{_e(layer.removeprefix('layer:'))}</th>{''.join(cells)}</tr>")
    return f'<table class="grid"><tr><th>Layer</th>{head}</tr>{"".join(rows)}</table>'


def timeline(ledger: dict) -> str:
    """Return the findings timeline: one row per finding, one column per round."""
    rounds = ledger["rounds"]
    findings = distinct(ledger)
    order = sorted(findings, key=lambda f: (min(r["round"] for r in rounds if f in r["findings"]), _id_key(f)))
    head = "".join(f"<th>R{r['round']}</th>" for r in rounds)
    rows = []
    for fid in order:
        facet = findings[fid]
        cells = []
        for record in rounds:
            if fid in record["findings"]:
                tier = record["findings"][fid]["severity"]
                cells.append(f'<td class="tier" style="background:{TIER_COLOURS[tier]}" title="{tier}">{tier[0].upper()}</td>')
            elif fid in record["outcomes"]:
                outcome = record["outcomes"][fid]
                cells.append(f'<td class="out" title="{outcome}">{outcome}</td>')
            else:
                cells.append("<td></td>")
        rows.append(
            f"<tr><th>{fid}</th><td>{_e(facet['subsystem'])}</td><td>{_e(facet['nature'])}</td>"
            f"<td>{_e(facet.get('inflow', ''))}</td>{''.join(cells)}<td class=\"title\">{_e(facet.get('title', ''))}</td></tr>"
        )
    return (
        f'<table class="grid timeline"><tr><th>Id</th><th>Subsystem</th><th>Nature</th><th>Origin</th>{head}<th>Title</th></tr>'
        f"{''.join(rows)}</table>"
    )


def _chain_section(
    index: int, ledger: dict, overlay_rounds: list[dict] | None, hints: list[dict], hidden: bool
) -> str:
    parts = [
        f'<section class="chain" id="c{index}"{" hidden" if hidden else ""}>',
        f"<h2>Issue #{ledger['issue']}, review {ledger['review']}</h2>",
        _summary(ledger),
        "<h3>Findings across rounds</h3>",
        alluvial(ledger),
        "<h3>Open findings by origin</h3>",
        origin_bars(ledger),
        "<h3>Subsystem × nature</h3>",
        heatmap(ledger),
        "<h3>Remediation → regression</h3>",
        causal_graph(ledger, hints),
    ]
    if overlay_rounds:
        parts += ["<h3>Architectural view: open findings per graph layer</h3>", layer_table(overlay_rounds)]
    parts += ["<h3>Findings timeline</h3>", timeline(ledger), "</section>"]
    return "\n".join(parts)


def _summary(ledger: dict) -> str:
    cells = []
    for record in ledger["rounds"]:
        tiers = Counter(f["severity"] for f in record["findings"].values())
        outcomes = Counter(record["outcomes"].values())
        cells.append(
            f"<li><b>Round {record['round']}</b> — {len(record['findings'])} open "
            f"({', '.join(f'{tiers[t]} {t}' for t in chains.TIERS if tiers[t])}); "
            f"{len(record['new'])} new, {outcomes['closed']} closed, {outcomes['rejected']} rejected, "
            f"{outcomes['carried']} carried</li>"
        )
    return f'<ul class="summary">{"".join(cells)}</ul>'


def _node_order(node: str) -> tuple[int, int]:
    kind, _, name = node.partition(":")
    if kind.startswith("r"):
        return (0, chains.TIERS.index(name))
    if kind.startswith("in"):
        return (1, chains.INFLOWS.index(name) if name in chains.INFLOWS else 99)
    return (2, chains.OUTCOMES.index(name))


def _legend() -> str:
    items = [*TIER_COLOURS.items(), *OUTCOME_COLOURS.items(), *INFLOW_COLOURS.items()]
    return "".join(f'<span class="key"><i style="background:{c}"></i>{_e(n)}</span>' for n, c in items)


def _id_key(fid: str) -> tuple[str, int]:
    return (fid[:1], int(fid[1:]) if fid[1:].isdigit() else 0)


def _e(text: object) -> str:
    return html.escape(str(text), quote=True)
