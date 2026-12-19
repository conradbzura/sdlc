"""Finding facets: the subsystem a finding sits in, its knowledge-graph anchor, and the graph's auto-update.

The rules are stated once, in AGENTS.md **Facets**.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path, PurePath

from sdlc import attribution, guides

GRAPH_PATH = Path(".understand-anything/knowledge-graph.json")
GRAPH_CONFIG_PATH = Path(".understand-anything/config.json")

# The graph statuses a round records. Only `current` writes anchors.
GRAPH_CURRENT = "current"
GRAPH_ABSENT = "absent"
GRAPH_INCOMPATIBLE = "incompatible"
GRAPH_STALE = "stale"

# The auto-update record's outcomes: the run suppressed it, there was nothing
# configured to suppress, or the suppressed config could not be written.
AUTO_UPDATE_SUPPRESSED = "suppressed"
AUTO_UPDATE_NOT_CONFIGURED = "not-configured"
AUTO_UPDATE_FAILED = "failed"


@dataclass(frozen=True)
class Node:
    """One graph node that can anchor a finding: it names a file."""

    id: str
    type: str
    path: str
    lines: tuple[int, int] | None


@dataclass(frozen=True)
class Graph:
    """The knowledge graph as read for one round.

    ``status`` is one of `GRAPH_CURRENT`, `GRAPH_ABSENT`,
    `GRAPH_INCOMPATIBLE` or `GRAPH_STALE`; ``commit`` is the graph's
    ``project.gitCommitHash`` when it could be read; ``reason`` says why a
    graph is not current; ``nodes`` holds the anchorable nodes, ``edges``
    each edge's ``(source, target)`` and ``layers`` each layer's ``(id,
    node ids)``, all three empty unless the graph is current, so a reader
    of the graph works from this one parse of it.
    """

    status: str
    commit: str | None = None
    reason: str = ""
    nodes: tuple[Node, ...] = ()
    edges: tuple[tuple[str, str], ...] = ()
    layers: tuple[tuple[str, tuple[str, ...]], ...] = ()

    def record(self) -> dict:
        """Return what a round's metadata records about the graph."""
        return {"status": self.status, "commit": self.commit, "reason": self.reason}

    def render(self) -> str:
        """Return the ``Graph:`` line `sdlc_review_facets` prints."""
        if self.status == GRAPH_CURRENT:
            return f"Graph: current at {self.commit[:7]} — anchors are written"
        return f"Graph: {self.status} ({self.reason}) — treated as absent, no anchor is written"


def resolve_subsystem(reference: str, subsystems: dict[str, str]) -> str | None:
    """Return the subsystem of the file ``reference`` names, or ``None`` when it names none.

    The first pattern of ``subsystems`` the path matches (with
    `PurePath.full_match`, as the guide map matches), in declaration order;
    otherwise the path's top-level directory, or ``.`` for a file at the
    repository top. A directory reference (one ending ``/``) falls back to
    its own top-level directory, so ``src/`` is ``src``. A path naming the
    repository itself (``.``) or one outside it (absolute, or containing
    ``..``) names no repository file, so it is ``None`` too. A top-level
    directory spelled as the reserved name is returned with a trailing
    slash (``unresolved/``), so it reads back as a name, not as the reserved
    value.
    """
    path, _ = attribution.parse_reference(reference)
    if path is None:
        return None
    path = path.removeprefix("./")
    pure = PurePath(path)
    if not pure.parts or pure.anchor or ".." in pure.parts:
        return None
    for pattern, name in subsystems.items():
        if pure.full_match(pattern):
            return name
    if len(pure.parts) == 1 and not path.endswith("/"):
        return "."
    top = pure.parts[0]
    if top.lower() == guides.RESERVED_SUBSYSTEM:
        return f"{top}/"
    return top


def load_graph(top: Path, head: str | None) -> Graph:
    """Return the knowledge graph at ``top`` as it stands for a round at ``head``.

    Read tolerantly: a node lacking a usable ``filePath`` or ``lineRange`` is
    skipped rather than failing the graph. The graph is ``incompatible``
    when it is not a JSON object carrying a string ``project.gitCommitHash``
    and a ``nodes`` list with at least one node holding a string ``id`` and
    ``type``; ``stale`` when its commit is not ``head`` (or ``head`` is
    unknown); ``absent`` when the file does not exist or cannot be read.
    """
    path = top / GRAPH_PATH
    if not path.is_file():
        return Graph(GRAPH_ABSENT, reason=f"no {GRAPH_PATH.as_posix()}")
    try:
        data = json.loads(path.read_text())
    except OSError as exc:
        return Graph(GRAPH_ABSENT, reason=f"unreadable: {exc}")
    except ValueError as exc:
        return Graph(GRAPH_INCOMPATIBLE, reason=f"not JSON: {exc}")
    if not isinstance(data, dict):
        return Graph(GRAPH_INCOMPATIBLE, reason="not a JSON object")
    project = data.get("project")
    commit = project.get("gitCommitHash") if isinstance(project, dict) else None
    if not isinstance(commit, str) or not commit.strip():
        return Graph(GRAPH_INCOMPATIBLE, reason="no project.gitCommitHash")
    commit = commit.strip().lower()
    raw = data.get("nodes")
    if not isinstance(raw, list):
        return Graph(GRAPH_INCOMPATIBLE, commit, reason="no nodes list")
    typed = [n for n in raw if isinstance(n, dict) and isinstance(n.get("id"), str) and isinstance(n.get("type"), str)]
    if not typed:
        return Graph(GRAPH_INCOMPATIBLE, commit, reason="no node carries a string id and type")
    if not head:
        return Graph(GRAPH_STALE, commit, reason="the round's HEAD is unknown")
    if not _same_commit(commit, head):
        return Graph(GRAPH_STALE, commit, reason=f"graph at {commit[:7]}, round HEAD {head[:7]}")
    nodes = tuple(node for node in (_node(n) for n in typed) if node is not None)
    return Graph(GRAPH_CURRENT, commit, nodes=nodes, edges=_edges(data.get("edges")), layers=_layers(data.get("layers")))


def anchor_for(reference: str, graph: Graph) -> str | None:
    """Return the node id anchoring ``reference`` in a current ``graph``, or ``None``.

    The innermost node of the reference's file whose ``lineRange`` contains
    its line (the narrowest range, the later start on a tie); a reference
    with no line, or a line no range contains, falls back to the file's
    ``file:`` node. ``None`` when the graph is not current or has no node for
    the file.
    """
    if graph.status != GRAPH_CURRENT:
        return None
    path, line = attribution.parse_reference(reference)
    if path is None:
        return None
    path = path.removeprefix("./")
    on_file = [n for n in graph.nodes if n.path == path]
    if line is not None:
        containing = [n for n in on_file if n.lines is not None and n.lines[0] <= line <= n.lines[1]]
        if containing:
            return min(containing, key=lambda n: (n.lines[1] - n.lines[0], -n.lines[0])).id
    file_id = f"file:{path}"
    for node in graph.nodes:
        if node.id == file_id:
            return node.id
    for node in on_file:
        if node.type == "file":
            return node.id
    return None


def resolve(findings: list[dict], subsystems: dict[str, str], graph: Graph) -> tuple[list[str], list[str]]:
    """Return the facet lines for ``findings`` and the ids whose subsystem is unresolved.

    Each finding is ``{"id": …, "reference": …}``. A line reads
    ``<id>: subsystem: <name>``, or ``<id>: subsystem: unresolved (<why>)``,
    followed by ``; anchor: `<node>` @ `<commit>``` when the graph is current
    and has a node for the reference.
    """
    lines: list[str] = []
    unresolved: list[str] = []
    for finding in findings:
        fid = str(finding.get("id", "")).strip() or "?"
        reference = str(finding.get("reference", ""))
        name = resolve_subsystem(reference, subsystems)
        if name is None:
            unresolved.append(fid)
            line = f"{fid}: subsystem: {guides.RESERVED_SUBSYSTEM} (the reference names no file)"
        else:
            line = f"{fid}: subsystem: {name}"
        node = anchor_for(reference, graph)
        if node is not None:
            line += f"; anchor: `{node}` @ `{graph.commit[:7]}`"
        lines.append(line)
    return lines, unresolved


def suppress_auto_update(top: Path) -> dict:
    """Turn Understand-Anything's auto-update off for an iterate run; return the record.

    When ``.understand-anything/config.json`` sets ``autoUpdate`` to true,
    rewrite it with ``autoUpdate`` false and return a record carrying the
    original text, so `restore_auto_update` can put it back byte for byte. A
    tracked config is marked ``--skip-worktree`` while suppressed, so the
    review's clean-tree test does not see the edit. Otherwise nothing is
    changed and the record says there was nothing to suppress.
    """
    path = top / GRAPH_CONFIG_PATH
    record = {
        "auto_update": AUTO_UPDATE_NOT_CONFIGURED,
        "config": GRAPH_CONFIG_PATH.as_posix(),
        "active": False,
        "original": None,
        "tracked": False,
        "refresh": None,
    }
    try:
        text = path.read_text()
        config = json.loads(text)
    except (OSError, ValueError):
        return record
    if not isinstance(config, dict) or config.get("autoUpdate") is not True:
        return record
    record.update(auto_update=AUTO_UPDATE_SUPPRESSED, original=text)
    return _suppress(top, record)


def resume_suppression(top: Path, record: dict) -> dict:
    """Return ``record`` suppressed again for a run that had suppressed it, or had tried to.

    The run restored the config when it exited; a resume suppresses it once
    more, re-reading the original in case the user changed it meanwhile. A
    ``failed`` record — the suppressed config could not be written — is
    retried the same way, and becomes ``suppressed`` once the write
    succeeds. A config that no longer sets ``autoUpdate`` is left alone:
    a ``suppressed`` record is returned inactive with its ``refresh``
    bookkeeping intact, while a ``failed`` one becomes the fresh
    ``not-configured`` record, since no suppression is outstanding.
    """
    if record.get("auto_update") not in (AUTO_UPDATE_SUPPRESSED, AUTO_UPDATE_FAILED) or record.get("active"):
        return record
    fresh = suppress_auto_update(top)
    if fresh["auto_update"] == AUTO_UPDATE_NOT_CONFIGURED:
        if record.get("auto_update") == AUTO_UPDATE_FAILED:
            return fresh
        return {**record, "active": False}
    return {**fresh, "refresh": None}


def restore_auto_update(top: Path, record: dict) -> dict:
    """Put back the config `suppress_auto_update` changed; return the record with a refresh due.

    A no-op for a record that is not actively suppressing. When the config
    cannot be written the record is returned still active, with the reason
    under ``error``, so a later save retries the restore. When it was
    restored but could not be un-hidden from git, the record is returned
    restored, with that reason under ``error``.
    """
    if not record.get("active"):
        return record
    path = top / record["config"]
    if record.get("original") is not None:
        try:
            path.write_text(record["original"])
        except OSError as exc:
            return {**record, "error": f"the graph config {record['config']} was not restored: {exc}"}
    restored = {**record, "active": False, "refresh": "due"}
    if record.get("tracked"):
        try:
            attribution.git(top, "update-index", "--no-skip-worktree", "--", record["config"])
        except (OSError, ValueError) as exc:
            restored["error"] = f"the graph config {record['config']} was restored but is still hidden from git: {exc}"
    return restored


def _suppress(top: Path, record: dict) -> dict:
    """Write the suppressed config, then hide a tracked one from git; see `suppress_auto_update`.

    The write comes first, so a failed write leaves nothing half-done: the
    record is returned inactive and ``failed``, with the reason under
    ``error``. A config written but not hidden is returned active, with that
    reason under ``error``.
    """
    path = top / record["config"]
    config = json.loads(record["original"])
    config["autoUpdate"] = False
    try:
        attribution.git(top, "ls-files", "--error-unmatch", "--", record["config"])
        tracked = True
    except (OSError, ValueError):
        tracked = False
    try:
        path.write_text(json.dumps(config, indent=2) + "\n")
    except OSError as exc:
        return {
            **record,
            "auto_update": AUTO_UPDATE_FAILED,
            "active": False,
            "error": f"the graph config {record['config']} was not suppressed: {exc}",
        }
    suppressed = {**record, "active": True, "tracked": tracked}
    if tracked:
        try:
            attribution.git(top, "update-index", "--skip-worktree", "--", record["config"])
        except (OSError, ValueError) as exc:
            suppressed["error"] = (
                f"the graph config {record['config']} was suppressed but could not be hidden from git: {exc}"
            )
    return suppressed


def _same_commit(graph_commit: str, head: str) -> bool:
    """Return whether the graph's commit names ``head``; an abbreviation of at least 7 counts."""
    a, b = graph_commit.lower(), head.strip().lower()
    if len(a) < 7 or len(b) < 7:
        return a == b
    return a.startswith(b) or b.startswith(a)


def _edges(value: object) -> tuple[tuple[str, str], ...]:
    if not isinstance(value, list):
        return ()
    return tuple(
        (edge["source"], edge["target"])
        for edge in value
        if isinstance(edge, dict) and isinstance(edge.get("source"), str) and isinstance(edge.get("target"), str)
    )


def _layers(value: object) -> tuple[tuple[str, tuple[str, ...]], ...]:
    if not isinstance(value, list):
        return ()
    return tuple(
        (layer["id"], tuple(n for n in layer.get("nodeIds") if isinstance(n, str)))
        for layer in value
        if isinstance(layer, dict) and isinstance(layer.get("id"), str) and isinstance(layer.get("nodeIds"), list)
    )


def _node(raw: dict) -> Node | None:
    path = raw.get("filePath")
    if not isinstance(path, str) or not path:
        return None
    return Node(id=raw["id"], type=raw["type"], path=path.removeprefix("./"), lines=_line_range(raw.get("lineRange")))


def _line_range(value: object) -> tuple[int, int] | None:
    if isinstance(value, dict):
        value = [value.get("start"), value.get("end")]
    if (
        isinstance(value, (list, tuple))
        and len(value) == 2
        and all(isinstance(v, int) and not isinstance(v, bool) for v in value)
        and value[0] <= value[1]
    ):
        return (value[0], value[1])
    return None
