"""The findings overview: a review's rounds rendered as one self-contained HTML page.

`sdlc_review_overview` writes ``review-<#>/overview.html`` beside a review's
rounds. The page is drawn deterministically from the review's iterate ledger
(``review-<#>/iterate.json``) or, where no iterate run wrote one, from a ledger
derived from the round documents (`derive`); no round document is modified.
The views, their boundaries and the sanitizing that makes the page shareable
are described by each function here and by AGENTS.md's **The findings
overview**.
"""

from __future__ import annotations

import copy
import getpass
import html
import itertools
import json
import re
import socket
from collections import Counter, defaultdict
from pathlib import Path

from sdlc import attribution, dispatch_record, facets, guides, ledger, overlay, pr_state

# Where a finding entering a round came from. Round 1 is the baseline;
# ``regression``, ``latent`` and ``undetermined`` are the origins the
# counterfactual check recorded; ``stated`` is a finding with a
# ``**Residue of:**`` line and no established origin; ``reopened`` is a
# finding open again after a round it was not open in (a reopen reclaims
# its old id, so it is not new); the rest is ``unrecorded``.
INFLOWS = ("baseline", "regression", "stated", "latent", "undetermined", "reopened", "unrecorded")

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
    "reopened": "#a0785a",
    "unrecorded": "#b4b4b4",
}
# The heatmap's one-hue ramp, lightest (one finding) first.
RAMP = ("#cce3fd", "#9dc8f7", "#6aabf1", "#338ced", "#2370cd", "#1757ac", "#0e3d7e")
# The mark each disposition agreement level draws; `unanimous` draws none.
AGREEMENT_MARKS = {"majority": "~", "split": "?", "missing": "!"}

# The boundary reason before a same-code control round (`ledger.noise_floor`).
CONTROL_REASON = "control round: the same code reviewed again, so its closes and rejects are false flips"

# A remediation diff embedded in the page is cut past this many characters.
DIFF_LIMIT = 40_000

_NODE_W = 14
_COL_W = 120
_HEIGHT = 380
_STYLE = """
:root { --fg: #191919; --muted: #5f5f5f; --bg: #ffffff; --grid: #dedede; --empty: #f3f3f3; --panel: #f7f7f7; --edge: #666666; }
@media (prefers-color-scheme: dark) {
  :root { --fg: #e9e9e9; --muted: #a8a8a8; --bg: #141414; --grid: #3a3a3a; --empty: #222222; --panel: #1d1d1d; --edge: #b0b0b0; }
}
body { font: 14px/1.45 system-ui, sans-serif; color: var(--fg); background: var(--bg); margin: 24px; }
h1 { font-size: 20px; } h2 { font-size: 15px; margin: 24px 0 6px; color: var(--muted); }
.viz { display: block; max-width: 100%; height: auto; }
.viz text { fill: var(--fg); font-size: 11px; } .viz .axis { fill: var(--muted); }
.viz .grid { stroke: var(--grid); } .viz .empty { fill: var(--empty); }
.viz .boundary { stroke: var(--muted); stroke-width: 1.5; stroke-dasharray: 3 3; }
.viz .link { opacity: 0.4; } .viz .link:hover { opacity: 0.75; }
.viz .uncertain { stroke: var(--fg); stroke-dasharray: 2 2; stroke-width: 1; }
.viz .unfinished { stroke: var(--fg); stroke-dasharray: 4 3; fill-opacity: 0.45; }
[data-ids] { cursor: pointer; }
.summary { margin: 4px 0; padding-left: 18px; color: var(--muted); }
.key { display: inline-flex; align-items: center; margin-right: 12px; font-size: 12px; color: var(--muted); }
.key i { width: 10px; height: 10px; border-radius: 2px; margin-right: 4px; display: inline-block; }
table.grid { border-collapse: collapse; font-size: 12px; }
table.grid th, table.grid td { border: 1px solid var(--grid); padding: 2px 6px; text-align: left; }
table.grid td.tier { color: #ffffff; text-align: center; font-weight: 600; }
table.grid td.out { color: var(--muted); font-style: italic; }
table.grid .boundary { border-left: 3px dashed var(--muted); }
table.grid .unfinished { border-style: dashed; opacity: 0.7; }
table.grid td.agree-majority, table.grid td.agree-split, table.grid td.agree-missing { outline: 2px dashed var(--fg); outline-offset: -3px; }
table.grid sup { font-weight: 700; }
.note { font-size: 12px; color: var(--muted); }
#detail { position: fixed; top: 0; right: 0; width: min(640px, 92vw); height: 100vh; overflow: auto; background: var(--panel); border-left: 1px solid var(--grid); padding: 16px; box-sizing: border-box; }
#detail pre { white-space: pre-wrap; font-size: 12px; }
#detail button { float: right; }
"""
_SCRIPT = """
var data = JSON.parse(document.getElementById("findings-data").textContent);
var panel = document.getElementById("detail");
function add(parent, tag, text) { var el = document.createElement(tag); if (text) el.textContent = text; parent.appendChild(el); return el; }
function show(ids) {
  panel.replaceChildren();
  var close = add(panel, "button", "Close");
  close.addEventListener("click", function () { panel.hidden = true; });
  ids.forEach(function (id) {
    var f = data.findings[id];
    if (!f) { add(panel, "p", id + ": not in this review"); return; }
    add(panel, "h3", id + " \\u2014 " + f.title);
    add(panel, "pre", f.body);
    f.shas.forEach(function (sha) {
      var d = data.diffs[sha];
      var box = add(panel, "details");
      add(box, "summary", "Remediation " + sha.slice(0, 7) + " \\u2014 " + d.subject);
      add(box, "pre", d.diff);
    });
  });
  panel.hidden = false;
}
document.addEventListener("click", function (event) {
  var mark = event.target.closest("[data-ids]");
  if (mark && mark.dataset.ids) show(mark.dataset.ids.split(" "));
});
"""


def derive(directory: Path, issue_number: int, review: int, repo: Path) -> dict:
    """Return the ledger of review ``review`` derived from its round documents alone.

    `ledger.build` over a minimal finished run state naming the review's
    rounds on disk, so the result is the ledger an iterate run would write,
    less what only a run's state holds (verdicts, budget, models, reverts).
    """
    documents = [pr_state.round_path(directory, review, k) for k in pr_state.rounds(directory, review)]
    state = {
        "status": "finished",
        "rounds": [
            {"document": document.as_posix(), "round": k, "loop_round": k}
            for k, document in enumerate(documents, start=1)
        ],
    }
    return ledger.build(state, issue_number=issue_number, review=review, repo=repo)


def load(
    directory: Path, issue_number: int, review: int, repo: Path, subsystems: dict[str, str] | None = None
) -> dict:
    """Return review ``review``'s chain as it stands, ready to render.

    The iterate ledger on disk when there is one, else the derived ledger
    (``source`` says which). A field an older-schema ledger lacks is filled
    from the derived ledger's round of the same document; a round document no
    recorded round names is appended with ``unfinished: "unrecorded"``; a
    running loop whose last round's verdict is ``continue`` gets
    ``pending: "remediating"``. A finding written with no
    ``**Subsystem:**`` line is given one with `facets.resolve_subsystem`
    over ``subsystems`` (the config's map). Raises ``ValueError`` when the
    review has no round on disk and no recorded round.
    """
    chain = _load(directory, issue_number, review, repo)
    for record in chain["rounds"]:
        for facet in record["findings"].values():
            if facet.get("subsystem") is None:
                facet["subsystem"] = facets.resolve_subsystem(facet.get("reference") or "", subsystems or {}) or guides.RESERVED_SUBSYSTEM
    return chain


def inflow(facet: dict, first_round: bool) -> str:
    """Return where a finding new in a round came from (`INFLOWS`)."""
    kind = attribution.parse_origin(facet.get("origin")).kind
    if kind in ("regression", "latent", "undetermined"):
        return kind
    if first_round:
        return "baseline"
    if facet.get("residue_of"):
        return "stated"
    return "unrecorded"


def boundaries(chain: dict) -> dict[int, list[str]]:
    """Return, by round index, why a boundary falls before that round.

    A boundary falls where the roles or the reviewers per role changed from
    the round before (both known), before a same-code control round (its
    closes and rejects are false flips, `CONTROL_REASON`), and at every
    round after one that reverted a remediation, so a shift in counts they
    caused is not read as progress. A round's reverts are recorded after its review, during the
    remediation, so they change the code the NEXT round reviews: the
    boundary falls before that round. A revert on the last round is keyed
    at ``len(chain["rounds"])``, before the round still to come.
    """
    found: dict[int, list[str]] = defaultdict(list)
    rounds = chain["rounds"]
    for index in range(len(rounds)):
        if index:
            before = rounds[index - 1].get("composition") or {}
            after = rounds[index].get("composition") or {}
            if before.get("roles") and after.get("roles") and sorted(before["roles"]) != sorted(after["roles"]):
                found[index].append(f"roles {', '.join(before['roles'])} → {', '.join(after['roles'])}")
            b, a = before.get("reviewers_per_role"), after.get("reviewers_per_role")
            if b is not None and a is not None and b != a:
                found[index].append(f"reviewers per role {b} → {a}")
            if rounds[index].get("control"):
                found[index].append(CONTROL_REASON)
        reverted = [r.get("finding") for r in rounds[index].get("reverts") or [] if r.get("finding")]
        if reverted:
            found[index + 1].append(f"reverted the remediation of {', '.join(reverted)}")
    return dict(found)


def auto_accepted_at(chain: dict, record: dict) -> list[dict]:
    """Return the hands-off decisions made after ``record``'s loop round (`ledger` schema 9)."""
    at = record.get("loop_round", record.get("round"))
    if record.get("control") or record.get("unfinished"):
        return []
    return [e for e in chain.get("auto_accepted") or [] if e.get("round") == at]


def summary_lines(chain: dict) -> list[str]:
    """Return one line per round: open counts by tier, then what the round did."""
    lines = []
    for index, record in enumerate(chain["rounds"]):
        tiers = Counter(f["severity"] for f in record["findings"].values())
        outcomes = Counter((record.get("outcomes") or {}).values())
        open_part = ", ".join(f"{tiers[t]} {t}" for t in pr_state.SEVERITIES if tiers[t]) or "none"
        parts = [
            f"{len(record['findings'])} open ({open_part})",
            f"{len(record.get('new') or [])} new" if index else "baseline",
            f"{outcomes['closed']} closed",
            f"{outcomes['rejected']} rejected",
            f"{outcomes['carried']} carried",
        ]
        if outcomes["reverted"]:
            parts.append(f"{outcomes['reverted']} reverted")
        if outcomes["vanished"]:
            parts.append(f"{outcomes['vanished']} vanished")
        if record.get("tokens_spent") is not None:
            parts.append(f"{record['tokens_spent']:,} tokens")
        if decided := auto_accepted_at(chain, record):
            parts.append(f"{len(decided)} auto-accepted")
        tail = " (unfinished: not yet recorded by the loop)" if record.get("unfinished") else ""
        head = f"round {record['round']}" + (" (control: the same code reviewed again)" if record.get("control") else "")
        lines.append(f"{head}: " + ", ".join(parts) + tail)
    if chain.get("pending"):
        lines.append(f"round {chain['rounds'][-1]['round'] + 1}: remediation in progress (unfinished)")
    return lines


def render(
    chain: dict,
    *,
    findings: dict[str, dict] | None = None,
    layers: list[dict[str, list[str]]] | None = None,
    notes: list[str] | None = None,
) -> str:
    """Return the overview page of ``chain``.

    ``findings`` is the click-through payload (`details`); ``layers``
    is, per round, the open finding ids by knowledge-graph layer, and draws
    the layer view only when given; each of ``notes`` is printed under the
    page's heading.
    """
    edges = boundaries(chain)
    title = f"Review {chain['review']}" + (f" of issue #{chain['issue']}" if chain.get("issue") else "")
    source = "its iterate ledger" if chain.get("source") == "ledger" else "its round documents (no iterate ledger)"
    if chain.get("unreadable_ledger"):
        source = f"its round documents (the iterate ledger {chain['unreadable_ledger']} could not be read)"
    parts = [
        "<!DOCTYPE html>",
        '<html lang="en"><head><meta charset="utf-8">',
        '<meta name="color-scheme" content="light dark">',
        f"<title>{_e(title)}: findings overview</title>",
        f"<style>{_STYLE}</style></head><body>",
        f"<h1>{_e(title)}: findings overview</h1>",
        f'<p class="note">{len(chain["rounds"])} round(s), drawn from {source}. Click any mark for its findings.</p>',
        *(f'<p class="note">{_e(note)}.</p>' for note in notes or []),
        f'<ul class="summary">{"".join(f"<li>{_e(line)}</li>" for line in summary_lines(chain))}</ul>',
        f'<p class="legend">{_legend()}</p>',
        _boundary_note(chain, edges),
        "<h2>Findings across rounds</h2>",
        alluvial(chain, edges),
        "<h2>Open findings by origin</h2>",
        origin_bars(chain, edges),
        "<h2>Subsystem × nature</h2>",
        heatmap(chain),
        "<h2>Remediation → regression</h2>",
        causal_graph(chain, edges),
    ]
    if layers is not None:
        parts += ["<h2>Open findings per knowledge-graph layer</h2>", layer_table(chain, layers, edges)]
    if chain.get("auto_accepted"):
        parts += ["<h2>Auto-accepted decisions</h2>", auto_accepted_table(chain)]
    parts += [
        "<h2>Findings timeline</h2>",
        timeline(chain, edges),
        '<aside id="detail" hidden></aside>',
        f'<script type="application/json" id="findings-data">{_json(findings or {"findings": {}, "diffs": {}})}</script>',
        f"<script>{_SCRIPT}</script>",
        "</body></html>",
    ]
    return "\n".join(p for p in parts if p)


def details(chain: dict, repo: Path, issue_number: int, review: int) -> dict[str, dict]:
    """Return the click-through payload: ``{"findings": {id: …}, "diffs": {sha: …}}``.

    Each finding holds its ``title``, its ``body`` — rendered by
    `pr_state.render_finding`, the block `sdlc_review_findings` emits for
    each finding, from the latest round document that holds it — and the ``shas`` of every remediation commit naming it. Each
    commit's ``subject`` and ``diff`` (``git show``, cut past `DIFF_LIMIT`,
    or a note when git cannot read the commit) are held once under
    ``diffs``, however many findings it remediates.
    """
    bodies: dict[str, str] = {}
    titles: dict[str, str] = {}
    for record in chain["rounds"]:
        document = ledger.parse_round(record["document"], issue_number, review)
        for finding in document.findings if document is not None else []:
            bodies[finding.id] = "\n".join(pr_state.render_finding(1, finding)).strip("\n")
            titles[finding.id] = finding.title
        for finding, facet in record["findings"].items():
            titles.setdefault(finding, facet.get("title") or "")
    commits: dict[str, list[dict]] = defaultdict(list)
    for commit in itertools.chain(
        *(record.get("remediation_commits") or [] for record in chain["rounds"]),
        (chain.get("recorded") or {}).get("commits") or [],
    ):
        for finding in commit.get("findings") or []:
            if all(c["sha"] != commit["sha"] for c in commits[finding]):
                commits[finding].append(commit)
    finals = overlay.final_commits(chain)
    diffs: dict[str, dict] = {}
    payload = {}
    for finding, title in titles.items():
        shas = []
        for commit in commits.get(finding, []):
            sha = commit["sha"]
            if sha not in diffs:
                diffs[sha] = {
                    "subject": commit.get("subject") or "",
                    "diff": _diff(repo, sha, commit.get("final") or finals.get(sha)),
                }
            shas.append(sha)
        payload[finding] = {
            "title": title,
            "body": bodies.get(finding, "The finding's body is not in any readable round document."),
            "shas": shas,
        }
    return {"findings": payload, "diffs": diffs}


def layer_rounds(chain: dict, graph: facets.Graph) -> list[dict[str, list[str]]]:
    """Return, per round, the open finding ids by layer of the current ``graph``."""
    anchor = overlay.anchors(chain, graph)
    layers_of = overlay.layer_of(graph)
    rounds = []
    for record in chain["rounds"]:
        tally: dict[str, list[str]] = defaultdict(list)
        for finding in record["findings"]:
            node = anchor.get(finding)
            layer = layers_of.get(node) if node else None
            tally[layer or "unanchored"].append(finding)
        rounds.append(dict(tally))
    return rounds


def sanitize(text: str, top: Path, redactions: Counter | None = None) -> str:
    """Return ``text`` with no absolute repository path, home directory, user name or hostname.

    The repository top becomes repo-relative, the home directory ``~``, any
    other ``/Users/<name>`` or ``/home/<name>`` prefix ``~`` too, and the
    machine's hostname ``[host]``; the user name is removed wherever it
    appears in such a path or as ``<user>@``. `write` applies it to the
    data the page and the overlay are drawn from (`sanitized`), never to
    the finished markup or JSON, so no tag, attribute or key is rewritten.
    Every match of the hostname or its first label is rewritten, an
    ordinary word included, so the count of those rewrites is added to
    ``redactions["host"]`` when ``redactions`` is given, for `write` to
    disclose.
    """
    for root in sorted({str(top), str(top.resolve())}, key=len, reverse=True):
        if root not in ("", "/"):
            # A sibling sharing the top's prefix (``<top>-wt/50``) is not inside it.
            text = re.sub(rf"{re.escape(root)}(?:/|(?![\w-]|\.\w))", lambda m: "" if m.group(0).endswith("/") else ".", text)
    home = str(Path.home())
    if home not in ("", "/"):
        # Only the home itself: ``<home>x`` is another user's home, left to
        # the ``/Users/<name>`` rule below.
        text = re.sub(rf"{re.escape(home)}(?![\w.-])", "~", text)
    text = re.sub(r"(?<![\w~])/(?:Users|home)/[^/\s\"'<>`]+", "~", text)
    user = getpass.getuser()
    if user:
        text = re.sub(rf"(?<![\w.-]){re.escape(user)}@", "[user]@", text)
    host = socket.gethostname()
    for name in sorted({host, host.split(".")[0]}, key=len, reverse=True):
        if len(name) >= 3 and name != "localhost":
            text, count = re.subn(rf"(?<![\w-]){re.escape(name)}(?![\w-])", "[host]", text)
            if redactions is not None:
                redactions["host"] += count
    return text


def sanitized(value: object, top: Path, redactions: Counter | None = None) -> object:
    """Return ``value`` with `sanitize` applied to every string in it; dict keys are kept."""
    if isinstance(value, str):
        return sanitize(value, top, redactions)
    if isinstance(value, dict):
        return {key: sanitized(item, top, redactions) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [sanitized(item, top, redactions) for item in value]
    return value


def write(
    directory: Path,
    *,
    issue_number: int,
    review: int,
    top: Path,
    subsystems: dict[str, str] | None = None,
) -> tuple[list[Path], list[str], str, list[str]]:
    """Render review ``review`` under ``directory``; return the paths written, the round lines and two notes.

    ``top`` is the repository top, resolved once by the caller. Writes
    ``review-<#>/overview.html``, and ``review-<#>/findings-overlay.json`` when the
    knowledge graph is current for the latest round's head; otherwise the
    overlay note says why no overlay was written, and an overlay an earlier
    render left is removed, since it names the findings of an earlier round.
    The notices say what a reader must know of the page's text: that an
    iterate ledger on disk could not be read, so the page is drawn from the
    round documents, and how many times `sanitize` redacted the machine
    name, so a body or diff may differ from the commit; the page prints the
    redaction notice too. Raises ``ValueError`` when the review has no round.
    """
    chain = load(directory, issue_number, review, top, subsystems)
    head = next((r.get("head") for r in reversed(chain["rounds"]) if r.get("head")), None)
    graph = facets.load_graph(top, head)
    current = graph.status == facets.GRAPH_CURRENT
    redactions: Counter = Counter()
    payload = sanitized(details(chain, top, issue_number, review), top, redactions)
    layers = layer_rounds(chain, graph) if current else None
    shown = sanitized(chain, top, redactions)
    built = None
    if current:
        ledger_path = ledger.ledger_file(directory, review).as_posix() if chain["source"] == "ledger" else None
        built = sanitized(overlay.build(chain, graph, top, ledger_path=ledger_path, head=head), top, redactions)
    notices = []
    if chain.get("unreadable_ledger"):
        notices.append(f"drawn from the round documents: the iterate ledger {chain['unreadable_ledger']} could not be read")
    redacted = []
    if redactions["host"]:
        redacted.append(
            f'the machine name "[host]" was redacted {redactions["host"]} time{"s" if redactions["host"] != 1 else ""}; '
            "text matching it was replaced"
        )
    notices += redacted
    page = render(shown, findings=payload, layers=layers, notes=redacted)
    written = []
    folder = pr_state.review_dir(directory, review)
    path = folder / "overview.html"
    dispatch_record.write_text(path, page, prefix=".overview.", suffix=".html.tmp")
    written.append(path)
    note = ""
    overlay_path = folder / "findings-overlay.json"
    if built is not None:
        dispatch_record.write_text(
            overlay_path,
            json.dumps(built, indent=1) + "\n",
            prefix=".findings-overlay.",
            suffix=".json.tmp",
        )
        written.append(overlay_path)
    else:
        note = f"no overlay: the knowledge graph is {graph.status}" + (f" ({graph.reason})" if graph.reason else "")
        if overlay_path.exists():
            overlay_path.unlink()
            note += "; removed the overlay of an earlier render"
    return written, summary_lines(shown), note, notices


def alluvial(chain: dict, edges: dict[int, list[str]] | None = None) -> str:
    """Return the alluvial chart of findings across the chain's rounds.

    Each band is drawn as two stacked paths, the findings whose disposition
    the reviewers agreed on unanimously and the rest (dashed), so the dashed
    share is the uncertain share. A running chain gets a trailing column for
    the round whose remediation is in progress.
    """
    nodes, links = _sankey(chain)
    if not nodes:
        return "<p>No findings.</p>"
    edges = edges or {}
    rounds = chain["rounds"]
    value_in: Counter = Counter()
    value_out: Counter = Counter()
    for source, target, ids, _ in links:
        value_out[source] += len(ids)
        value_in[target] += len(ids)
    first = rounds[0]
    for tier in pr_state.SEVERITIES:
        if f"r1:{tier}" in nodes:
            value_in[f"r1:{tier}"] = sum(1 for f in first["findings"].values() if f["severity"] == tier)
    size = {n: max(value_in[n], value_out[n], 1) for n in nodes}
    layers: dict[int, list[str]] = defaultdict(list)
    for node, (layer, _, _, _) in nodes.items():
        layers[layer].append(node)
    pad, gap = 6, 22
    totals = {layer: sum(size[n] for n in members) for layer, members in layers.items()}
    scale = (_HEIGHT - 40 - gap - pad * 6) / max(totals.values())
    position: dict[str, tuple[float, float]] = {}
    for layer, members in layers.items():
        y = 24.0
        order = sorted(members, key=_node_order)
        first_outcome = next((n for n in order if n.startswith("out")), None)
        for node in order:
            if node == first_outcome:
                y += gap
            position[node] = (y, size[node] * scale)
            y += size[node] * scale + pad
    columns = len(rounds) + (1 if chain.get("pending") else 0)
    width = max(max(layers) + 1, 2 * columns if chain.get("pending") else 0) * _COL_W + 60
    svg = [_svg_open(width, _HEIGHT, "Alluvial chart of findings across rounds")]
    for k in range(1, columns + 1):
        x = 2 * (k - 1) * _COL_W + 20
        if k > len(rounds):
            label = f"Round {_round_at(chain, k - 1)} (remediation in progress)"
            svg.append(
                f'<rect class="unfinished" x="{x}" y="24" width="{_NODE_W}" height="{_HEIGHT - 48}" rx="2" fill="none">'
                f"<title>{_e(label)}</title></rect>"
            )
        else:
            label = f"Round {rounds[k - 1]['round']}" + _round_suffix(rounds[k - 1])
        svg.append(f'<text class="axis" x="{x}" y="14">{_e(label)}</text>')
        if k - 1 in edges:
            svg.append(_boundary_line(x - _COL_W + 4, 18, _HEIGHT - 4, edges[k - 1]))
    used_out: Counter = Counter()
    used_in: Counter = Counter()
    for source, target, ids, agreement in sorted(links, key=lambda link: (_node_order(link[0]), _node_order(link[1]))):
        sx = nodes[source][0] * _COL_W + 20 + _NODE_W
        tx = nodes[target][0] * _COL_W + 20
        mid = (sx + tx) / 2
        colour = nodes[target][2] if target.startswith("out") else nodes[source][2]
        uncertain = [i for i in ids if agreement.get(i) in AGREEMENT_MARKS]
        agreed = [i for i in ids if i not in uncertain]
        for part in (agreed, uncertain):
            if not part:
                continue
            sy = position[source][0] + used_out[source] * scale
            ty = position[target][0] + used_in[target] * scale
            h = len(part) * scale
            used_out[source] += len(part)
            used_in[target] += len(part)
            path = (
                f"M{sx:.1f},{sy:.1f} C{mid:.1f},{sy:.1f} {mid:.1f},{ty:.1f} {tx:.1f},{ty:.1f} "
                f"L{tx:.1f},{ty + h:.1f} C{mid:.1f},{ty + h:.1f} {mid:.1f},{sy + h:.1f} {sx:.1f},{sy + h:.1f} Z"
            )
            tip = f"{nodes[source][1]} → {nodes[target][1]}: {len(part)} ({', '.join(part)})"
            if part is uncertain:
                tip += f"; disposition agreement: {', '.join(f'{i} {agreement[i]}' for i in part)}"
            css = "link uncertain" if part is uncertain else "link"
            svg.append(f'<path class="{css}" d="{path}" fill="{colour}" data-ids="{_ids(part)}"><title>{_e(tip)}</title></path>')
    for node, (layer, label, colour, ids) in nodes.items():
        x = layer * _COL_W + 20
        y, h = position[node]
        css = ' class="unfinished"' if node.endswith("*") else ""
        svg.append(
            f'<rect{css} x="{x}" y="{y:.1f}" width="{_NODE_W}" height="{max(h, 1):.1f}" rx="2" fill="{colour}" '
            f'data-ids="{_ids(ids)}"><title>{_e(label)}: {size[node]} ({_e(", ".join(ids))})</title></rect>'
        )
        svg.append(f'<text x="{x + _NODE_W + 3}" y="{y + min(h, 14) / 2 + 4:.1f}">{_e(label)} {size[node]}</text>')
    svg.append("</svg>")
    return "".join(svg)


def origin_bars(chain: dict, edges: dict[int, list[str]] | None = None) -> str:
    """Return stacked bars of each round's open findings by origin."""
    edges = edges or {}
    rounds = chain["rounds"]
    by_round = _inflows(chain)
    columns = [*rounds, *([{"round": rounds[-1]["round"] + 1, "pending": True}] if chain.get("pending") else [])]
    peak = max((len(r.get("findings") or {}) for r in rounds), default=0) or 1
    bar_w, gap, height = 46, 30, 220
    width = len(columns) * (bar_w + gap) + 200
    scale = (height - 40) / peak
    svg = [_svg_open(width, height, "Open findings by origin per round")]
    svg.append(f'<line class="grid" x1="30" y1="{height - 20}" x2="{width - 180}" y2="{height - 20}"/>')
    # A carried finding is stacked by the inflow it last entered by.
    origin_of: dict[str, str] = {}
    for index, record in enumerate(columns):
        x = 40 + index * (bar_w + gap)
        if index in edges:
            svg.append(_boundary_line(x - gap / 2, 10, height - 20, edges[index]))
        label = f"R{record['round']}"
        if record.get("pending"):
            svg.append(
                f'<rect class="unfinished" x="{x}" y="{height - 60}" width="{bar_w}" height="40" fill="none">'
                f"<title>Round {record['round']}: remediation in progress</title></rect>"
            )
            svg.append(f'<text class="axis" x="{x + bar_w / 2}" y="{height - 6}" text-anchor="middle">{label}…</text>')
            continue
        origin_of.update(by_round[index])
        groups: dict[str, list[str]] = defaultdict(list)
        for finding in record["findings"]:
            groups[origin_of.get(finding, "unrecorded")].append(finding)
        y = height - 20
        css = ' class="unfinished"' if record.get("unfinished") else ""
        for name in INFLOWS:
            ids = groups.get(name)
            if not ids:
                continue
            h = len(ids) * scale
            svg.append(
                f'<rect{css} x="{x}" y="{y - h + 1:.1f}" width="{bar_w}" height="{max(h - 2, 1):.1f}" rx="2" '
                f'fill="{INFLOW_COLOURS[name]}" data-ids="{_ids(ids)}">'
                f"<title>Round {record['round']}: {len(ids)} {name} ({_e(', '.join(ids))})</title></rect>"
            )
            y -= h
        if record.get("control"):
            label += " ctl"
        if record.get("unfinished"):
            label += "*"
        svg.append(f'<text class="axis" x="{x + bar_w / 2}" y="{height - 6}" text-anchor="middle">{label}</text>')
        svg.append(f'<text x="{x + bar_w / 2}" y="{y - 4:.1f}" text-anchor="middle">{len(record["findings"])}</text>')
    present = [name for name in INFLOWS if any(name in r.values() for r in by_round)]
    for row, name in enumerate(present):
        y = 24 + row * 18
        svg.append(f'<rect x="{width - 170}" y="{y - 10}" width="12" height="12" rx="2" fill="{INFLOW_COLOURS[name]}"><title>{name}</title></rect>')
        svg.append(f'<text x="{width - 152}" y="{y}">{name}</text>')
    svg.append("</svg>")
    return "".join(svg)


def distinct(chain: dict) -> dict[str, dict]:
    """Return each finding of the chain once, with the facets it was last written with."""
    seen: dict[str, dict] = {}
    for record in chain["rounds"]:
        for finding, facet in record["findings"].items():
            seen[finding] = facet
    return seen


def heatmap(chain: dict) -> str:
    """Return the subsystem × nature heatmap of the chain's distinct findings."""
    findings = distinct(chain)
    natures = [*pr_state.NATURES, pr_state.NATURE_NONE, pr_state.NATURE_UNASSIGNED]
    cells: dict[tuple[str, str], list[str]] = defaultdict(list)
    for finding, facet in findings.items():
        cells[(facet.get("subsystem") or guides.RESERVED_SUBSYSTEM, facet.get("nature") or pr_state.NATURE_UNASSIGNED)].append(finding)
    if not cells:
        return "<p>No findings.</p>"
    subsystems = sorted({s for s, _ in cells}, key=lambda s: (-sum(len(cells.get((s, n), ())) for n in natures), s))
    natures = [n for n in natures if any((s, n) in cells for s in subsystems)]
    peak = max(len(v) for v in cells.values())
    cell, left, top = 40, 150, 110
    width = left + len(natures) * cell + 20
    height = top + len(subsystems) * cell + 10
    svg = [_svg_open(width, height, "Subsystem by nature heatmap")]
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
                svg.append(
                    f'<rect class="empty" x="{x + 1}" y="{y + 1}" width="{cell - 2}" height="{cell - 2}" rx="3">'
                    f"<title>{_e(subsystem)} × {_e(nature)}: 0</title></rect>"
                )
                continue
            step = RAMP[min(len(RAMP) - 1, round((len(ids) - 1) / max(peak - 1, 1) * (len(RAMP) - 1)))]
            ink = "#ffffff" if RAMP.index(step) >= 3 else "#191919"
            svg.append(
                f'<rect x="{x + 1}" y="{y + 1}" width="{cell - 2}" height="{cell - 2}" rx="3" fill="{step}" data-ids="{_ids(ids)}">'
                f"<title>{_e(subsystem)} × {_e(nature)}: {len(ids)} ({_e(', '.join(ids))})</title></rect>"
            )
            svg.append(
                f'<text x="{x + cell / 2}" y="{y + cell / 2 + 4}" text-anchor="middle" '
                f'style="fill:{ink};pointer-events:none">{len(ids)}</text>'
            )
    svg.append("</svg>")
    return "".join(svg)


def causal_edges(chain: dict) -> list[tuple[str, str, str]]:
    """Return the ``(cause, effect, basis)`` edges: ``established`` regressions, then ``stated`` residues."""
    return [(of, item["id"], item["basis"]) for item in overlay.regression_of(chain) for of in item["of"]]


def causal_graph(chain: dict, boundary: dict[int, list[str]] | None = None) -> str:
    """Return the remediation → regression graph: established edges solid, stated ones dashed.

    Nodes are laid out in one column per round, so ``boundary`` (`boundaries`)
    draws a dashed rule before each round it names, as on the other per-round
    views.
    """
    boundary = boundary or {}
    edges = causal_edges(chain)
    if not edges:
        return "<p>No remediation → regression edge was established or stated.</p>"
    first: dict[str, int] = {}
    for index, record in enumerate(chain["rounds"]):
        for finding in record["findings"]:
            first.setdefault(finding, index)
    facets_of = distinct(chain)
    involved = sorted({n for a, b, _ in edges for n in (a, b)}, key=lambda n: (first.get(n, 0), ledger.id_order(n)))
    columns: dict[int, list[str]] = defaultdict(list)
    for node in involved:
        columns[first.get(node, 0)].append(node)
    row_h, col_w = 26, 170
    height = 40 + max(len(v) for v in columns.values()) * row_h
    width = 60 + len(chain["rounds"]) * col_w
    position = {}
    for index, members in columns.items():
        for row, node in enumerate(members):
            position[node] = (30 + index * col_w, 40 + row * row_h)
    svg = [
        _svg_open(width, height, "Remediation to regression graph"),
        '<defs><marker id="arrow" viewBox="0 0 10 10" refX="10" refY="5" markerWidth="6" markerHeight="6" '
        'orient="auto-start-reverse"><path d="M0,0 L10,5 L0,10 z" style="fill:var(--edge)"/></marker></defs>',
    ]
    for index, record in enumerate(chain["rounds"]):
        label = f"Round {record['round']}{_round_suffix(record)}"
        svg.append(f'<text class="axis" x="{30 + index * col_w}" y="18">{_e(label)}</text>')
    for index, reasons in sorted(boundary.items()):
        svg.append(_boundary_line(30 + index * col_w - 20, 6, height - 4, reasons))
    for source, target, basis in edges:
        (x1, y1), (x2, y2) = position[source], position[target]
        dash = ' stroke-dasharray="5 4"' if basis == "stated" else ""
        colour = INFLOW_COLOURS["stated" if basis == "stated" else "regression"]
        svg.append(
            f'<path d="M{x1 + 46},{y1} C{x1 + 100},{y1} {x2 - 60},{y2} {x2 - 8},{y2}" fill="none" stroke="{colour}" '
            f'stroke-width="2"{dash} marker-end="url(#arrow)" data-ids="{_ids([source, target])}">'
            f"<title>{_e(source)} → {_e(target)}: {basis}</title></path>"
        )
    for node, (x, y) in position.items():
        facet = facets_of.get(node, {})
        colour = TIER_COLOURS.get(facet.get("severity"), "#9c9c9c")
        tip = f"{node} ({facet.get('severity')}, {facet.get('nature')}, {facet.get('subsystem')}): {facet.get('title', '')}"
        svg.append(
            f'<circle cx="{x}" cy="{y}" r="6" fill="{colour}" stroke="var(--bg)" stroke-width="2" data-ids="{_ids([node])}">'
            f"<title>{_e(tip)}</title></circle>"
        )
        svg.append(f'<text x="{x + 10}" y="{y + 4}" data-ids="{_ids([node])}">{_e(node)}<title>{_e(tip)}</title></text>')
    svg.append("</svg>")
    return "".join(svg) + (
        '<p class="note">Solid red: a regression the counterfactual check established. '
        "Dashed pink: a residue the consolidator stated (<code>**Residue of:**</code>), which no check established.</p>"
    )


def layer_table(chain: dict, layers: list[dict[str, list[str]]], edges: dict[int, list[str]] | None = None) -> str:
    """Return a table of open findings per knowledge-graph layer, one column per round."""
    edges = edges or {}
    names = sorted({layer for tally in layers for layer in tally})
    head = "".join(_round_header(record, index, edges) for index, record in enumerate(chain["rounds"]))
    if chain.get("pending"):
        head += _pending_header(chain, edges)
    rows = []
    for name in names:
        cells = []
        for index, tally in enumerate(layers):
            ids = tally.get(name) or []
            css = ' class="boundary"' if index in edges else ""
            attrs = f' data-ids="{_ids(ids)}" title="{_e(", ".join(ids))}"' if ids else ' title="0"'
            cells.append(f"<td{css}{attrs}>{len(ids) or ''}</td>")
        if chain.get("pending"):
            cells.append(_pending_cell(chain, edges))
        rows.append(f"<tr><th>{_e(name.removeprefix('layer:'))}</th>{''.join(cells)}</tr>")
    return f'<table class="grid"><tr><th>Layer</th>{head}</tr>{"".join(rows)}</table>'


def auto_accepted_table(chain: dict) -> str:
    """Return the table of the run's hands-off decisions on this review, in the order made."""
    rows = "".join(
        f"<tr><td>{_e(e.get('round'))}</td><td>{_e(e.get('kind'))}</td><td>{_e(e.get('id'))}</td>"
        f"<td>{_e(e.get('decision'))}</td><td>{_e(e.get('rationale'))}</td></tr>"
        for e in chain.get("auto_accepted") or []
    )
    return (
        '<table class="grid auto-accepted"><tr><th>After round</th><th>Kind</th><th>Id</th>'
        f"<th>Decision</th><th>Rationale</th></tr>{rows}</table>"
        '<p class="note">Decisions the loop made without the user in hands-off mode; the next '
        "round's reviewers were asked to check each, except those made in the finalize pass "
        "(such as residue and autosquash-conflict), which no round follows and which are "
        "only listed. "
        "<sup>A</sup> marks one on the timeline.</p>"
    )


def timeline(chain: dict, edges: dict[int, list[str]] | None = None) -> str:
    """Return the findings timeline: one row per finding, one column per round.

    A cell shows the finding's tier while it is open, else what the round
    did to it; a cell whose round recorded a ``majority``, ``split`` or
    ``missing`` disposition agreement for it is outlined and marked
    (`AGREEMENT_MARKS`).
    """
    edges = edges or {}
    rounds = chain["rounds"]
    findings = distinct(chain)
    inflows = _inflows(chain)
    first = {}
    for index, record in enumerate(rounds):
        for finding in record["findings"]:
            first.setdefault(finding, index)
    order = sorted(findings, key=lambda f: (first[f], ledger.id_order(f)))
    head = "".join(_round_header(record, index, edges) for index, record in enumerate(rounds))
    if chain.get("pending"):
        head += _pending_header(chain, edges)
    rows = []
    for finding in order:
        facet = findings[finding]
        cells = []
        for index, record in enumerate(rounds):
            classes = ["boundary"] if index in edges else []
            if record.get("unfinished"):
                classes.append("unfinished")
            disposition = (record.get("dispositions") or {}).get(finding) or {}
            agreement = disposition.get("agreement")
            mark = ""
            tip = ""
            if disposition:
                tip = f"; disposition {disposition.get('disposition')}, agreement {agreement}"
                if agreement in AGREEMENT_MARKS:
                    classes.append(f"agree-{agreement}")
                    mark = f"<sup>{AGREEMENT_MARKS[agreement]}</sup>"
            for decided in auto_accepted_at(chain, record):
                if decided.get("id") == finding:
                    classes.append("auto")
                    tip += (
                        f"; auto-accepted {decided.get('kind')}: {decided.get('decision')}"
                        f" — {decided.get('rationale')}"
                    )
                    mark += "<sup>A</sup>"
            if finding in record["findings"]:
                tier = record["findings"][finding]["severity"]
                classes.append("tier")
                cells.append(
                    f'<td class="{" ".join(classes)}" style="background:{TIER_COLOURS[tier]}" data-ids="{finding}" '
                    f'title="Round {record["round"]}: {tier}{_e(tip)}">{tier[0].upper()}{mark}</td>'
                )
            elif finding in (record.get("outcomes") or {}):
                outcome = record["outcomes"][finding]
                classes.append("out")
                cells.append(
                    f'<td class="{" ".join(classes)}" data-ids="{finding}" title="Round {record["round"]}: {outcome}{_e(tip)}">'
                    f"{outcome}{mark}</td>"
                )
            else:
                css = f' class="{" ".join(classes)}"' if classes else ""
                cells.append(f'<td{css} title="Round {record["round"]}: not open"></td>')
        if chain.get("pending"):
            cells.append(_pending_cell(chain, edges))
        origin = inflows[first[finding]].get(finding, "")
        rows.append(
            f'<tr data-ids="{finding}"><th>{finding}</th><td title="subsystem">{_e(facet.get("subsystem") or "")}</td>'
            f'<td title="nature">{_e(facet.get("nature") or "")}</td><td title="origin">{_e(origin)}</td>'
            f'{"".join(cells)}<td title="{_e(facet.get("reference") or "")}">{_e(facet.get("title") or "")}</td></tr>'
        )
    return (
        f'<table class="grid timeline"><tr><th>Id</th><th>Subsystem</th><th>Nature</th><th>Origin</th>{head}<th>Title</th></tr>'
        f"{''.join(rows)}</table>"
        '<p class="note">An outlined cell marks a disposition the reviewers did not agree on unanimously: '
        "<sup>~</sup> majority, <sup>?</sup> split, <sup>!</sup> missing. A dashed column rule is a boundary "
        "(roles or reviewers per role changed, or a remediation was reverted); a dashed round is unfinished.</p>"
    )


def _sankey(chain: dict) -> tuple[dict, list]:
    """Return the alluvial chart's nodes and links.

    A node is ``id → (layer, label, colour, ids)``; a link is ``(source,
    target, ids, agreement)``, ``agreement`` mapping each id with a recorded
    disposition to its agreement level. An unfinished round's node ids end
    in ``*``.
    """
    nodes: dict[str, tuple[int, str, str, list[str]]] = {}
    links: list = []
    rounds = chain["rounds"]
    inflows = _inflows(chain)

    def node(key: str, layer: int, label: str, colour: str, finding: str) -> None:
        if key not in nodes:
            nodes[key] = (layer, label, colour, [])
        nodes[key][3].append(finding)

    def tier_key(k: int, tier: str) -> str:
        return f"r{k}:{tier}" + ("*" if rounds[k - 1].get("unfinished") else "")

    for k, record in enumerate(rounds, start=1):
        layer = 2 * (k - 1)
        for finding, facet in record["findings"].items():
            node(tier_key(k, facet["severity"]), layer, facet["severity"], TIER_COLOURS[facet["severity"]], finding)
        if k == 1:
            continue
        previous = rounds[k - 2]["findings"]
        dispositions = record.get("dispositions") or {}
        pairs: dict[tuple[str, str], list[str]] = defaultdict(list)
        for finding, outcome in (record.get("outcomes") or {}).items():
            if finding not in previous:
                continue
            source = tier_key(k - 1, previous[finding]["severity"])
            if outcome == "carried":
                target = tier_key(k, record["findings"][finding]["severity"])
            else:
                target = f"out{k}:{outcome}"
                node(target, layer, outcome, OUTCOME_COLOURS[outcome], finding)
            pairs[(source, target)].append(finding)
        for finding, name in inflows[k - 1].items():
            source = f"in{k}:{name}"
            node(source, layer - 1, name, INFLOW_COLOURS[name], finding)
            pairs[(source, tier_key(k, record["findings"][finding]["severity"]))].append(finding)
        for (source, target), ids in pairs.items():
            agreement = {i: dispositions[i].get("agreement") for i in ids if i in dispositions}
            links.append((source, target, ids, agreement))
    return nodes, links


def _inflows(chain: dict) -> list[dict[str, str]]:
    """Return, per round, the inflow of each finding entering it; round 1's are all ``baseline``.

    A finding enters a round when it is new in it, or open in it after a
    round it was not open in — a reopen, ``reopened``, since it reclaims its
    old id and so is not new.
    """
    found = []
    rounds = chain["rounds"]
    for index, record in enumerate(rounds):
        if index == 0:
            found.append({f: inflow(facet, True) for f, facet in record["findings"].items()})
            continue
        new = set(record.get("new") or [])
        previous = rounds[index - 1]["findings"]
        found.append(
            {
                f: inflow(facet, False) if f in new else "reopened"
                for f, facet in record["findings"].items()
                if f in new or f not in previous
            }
        )
    return found


def _load(directory: Path, issue_number: int, review: int, repo: Path) -> dict:
    derived = derive(directory, issue_number, review, repo)
    path = ledger.ledger_file(directory, review)
    recorded = ledger.load(path)
    rounds = recorded.get("rounds") if recorded is not None else None
    if not rounds or not isinstance(rounds, list):
        if not derived["rounds"]:
            raise ValueError(f"review {review} has no round under {directory.as_posix()}")
        unreadable = path.exists() and (recorded is None or (rounds and not isinstance(rounds, list)))
        return {**derived, "source": "documents"} | ({"unreadable_ledger": path.relative_to(directory).as_posix()} if unreadable else {})
    view = copy.deepcopy(recorded)
    view["source"] = "ledger"
    by_name = {Path(r["document"]).name: r for r in derived["rounds"]}
    for record in view["rounds"]:
        match = by_name.get(Path(record.get("document") or "").name)
        if match is not None:
            _fill(record, match)
    known = {Path(r.get("document") or "").name for r in view["rounds"]}
    for record in derived["rounds"]:
        if Path(record["document"]).name not in known:
            view["rounds"].append({**record, "unfinished": "unrecorded"})
    resume = view.get("resume") or {}
    last = view["rounds"][-1]
    if resume.get("status") == "running" and not last.get("unfinished") and last.get("verdict") == "continue":
        view["pending"] = "remediating"
    return view


def _fill(record: dict, derived: dict) -> None:
    """Fill the fields an older-schema ledger round lacks from the derived round of the same document."""
    for key, value in derived.items():
        record.setdefault(key, copy.deepcopy(value))
    for finding, facet in record.get("findings", {}).items():
        for key, value in (derived["findings"].get(finding) or {}).items():
            facet.setdefault(key, copy.deepcopy(value))


def _round_header(record: dict, index: int, edges: dict[int, list[str]]) -> str:
    classes = []
    tip = f"Round {record['round']}"
    if index in edges:
        classes.append("boundary")
        tip += ": " + "; ".join(edges[index])
    label = f"R{record['round']}"
    if record.get("control"):
        tip += " (control: the same code reviewed again)"
        label += " ctl"
    if record.get("unfinished"):
        classes.append("unfinished")
        tip += " (unfinished: not yet recorded by the loop)"
        label += "*"
    css = f' class="{" ".join(classes)}"' if classes else ""
    return f'<th{css} title="{_e(tip)}">{label}</th>'


def _boundary_note(chain: dict, edges: dict[int, list[str]]) -> str:
    if not edges:
        return ""
    items = "".join(
        f"<li>Before round {_round_at(chain, index)}: {_e('; '.join(reasons))}</li>"
        for index, reasons in sorted(edges.items())
    )
    return f'<p class="note">Boundaries (dashed rules) — a count shift across one is not progress:</p><ul class="summary">{items}</ul>'


def _round_suffix(record: dict) -> str:
    """Return what a round's column label adds to its number: control, unfinished."""
    return (" (control)" if record.get("control") else "") + (" (unfinished)" if record.get("unfinished") else "")


def _round_at(chain: dict, index: int) -> int:
    """Return the number of the round at ``index``; past the last, the round still to come."""
    rounds = chain["rounds"]
    return rounds[index]["round"] if index < len(rounds) else rounds[-1]["round"] + index - len(rounds) + 1


def _pending_header(chain: dict, edges: dict[int, list[str]]) -> str:
    """Return the header of a running chain's trailing column, the round whose remediation is in progress."""
    index = len(chain["rounds"])
    css = "unfinished boundary" if index in edges else "unfinished"
    tip = "remediation in progress" + (f": {'; '.join(edges[index])}" if index in edges else "")
    return f'<th class="{css}" title="{_e(tip)}">R{_round_at(chain, index)}…</th>'


def _pending_cell(chain: dict, edges: dict[int, list[str]]) -> str:
    css = "unfinished boundary" if len(chain["rounds"]) in edges else "unfinished"
    return f'<td class="{css}" title="remediation in progress"></td>'


def _legend() -> str:
    items = [*TIER_COLOURS.items(), *OUTCOME_COLOURS.items(), *INFLOW_COLOURS.items()]
    return "".join(f'<span class="key"><i style="background:{c}"></i>{_e(n)}</span>' for n, c in items)


def _diff(repo: Path, sha: str, final: str | None) -> str:
    """Return ``git show`` of a remediation commit, else of the commit it was folded into, cut past `DIFF_LIMIT`.

    It is read from the same commit the overlay reads.
    """
    candidate = overlay.readable_commit(repo, sha, final)
    if candidate is not None:
        try:
            text = attribution.git(repo, "show", "--no-color", "--format=%H%n%s%n%n%b", candidate)
        except ValueError:
            candidate = None
    if candidate is None:
        return f"The diff of {sha[:7]} is not available: git cannot read the commit here."
    if candidate != sha:
        text = f"(folded into {candidate[:7]} by the finalize autosquash)\n{text}"
    if len(text) > DIFF_LIMIT:
        text = text[:DIFF_LIMIT] + f"\n… cut at {DIFF_LIMIT:,} characters"
    return text


def _node_order(node: str) -> tuple[int, int]:
    kind, _, name = node.rstrip("*").partition(":")
    if kind.startswith("r"):
        return (0, pr_state.SEVERITIES.index(name))
    if kind.startswith("in"):
        return (1, INFLOWS.index(name))
    return (2, ledger.ROUND_OUTCOMES.index(name))


def _boundary_line(x: float, top: float, bottom: float, reasons: list[str]) -> str:
    """Return a boundary's dashed vertical rule at ``x``, its reasons as the hover text."""
    return f'<line class="boundary" x1="{x}" y1="{top}" x2="{x}" y2="{bottom}"><title>{_e("; ".join(reasons))}</title></line>'


def _svg_open(width: float, height: float, label: str) -> str:
    return f'<svg class="viz" viewBox="0 0 {width} {height}" width="{width}" height="{height}" role="img" aria-label="{_e(label)}">'


def _ids(ids: list[str]) -> str:
    return _e(" ".join(ids))


def _json(payload: dict) -> str:
    """Return ``payload`` as JSON safe inside a ``<script>`` element."""
    return json.dumps(payload, sort_keys=True).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def _e(text: object) -> str:
    return html.escape(str(text), quote=True)
