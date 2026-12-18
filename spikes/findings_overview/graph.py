"""A stand-in knowledge graph in Understand-Anything's format, built at a commit.

The repository's own `.understand-anything/knowledge-graph.json` is from an
older layout (it predates `src/sdlc/`), so it is `stale` for every archived
round and anchors nothing. The overlay prototype needs a graph that is
current at each round's HEAD, and the real graph is an LLM run per commit,
so the spike builds a deterministic stand-in instead: one ``file:`` node per
tracked file under `src/sdlc/` and `tests/`, plus the root `README.md` and
`AGENTS.md`; ``class:`` / ``function:`` nodes from the Python AST and
``section:`` nodes from Markdown headings, each with a ``lineRange``;
``contains``, ``imports`` and ``calls`` edges; and one layer per subsystem.
It is shaped so `sdlc.facets.load_graph` accepts it as current, which is the
only contract the review pipeline holds with a graph.
"""

from __future__ import annotations

import ast
import json
import re
from collections import defaultdict
from pathlib import Path

from sdlc import attribution, facets

from . import chains

_INCLUDE = re.compile(r"^(src/sdlc/|tests/|README\.md$|AGENTS\.md$)")
_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(?P<start>\d+)(?:,(?P<count>\d+))? @@")


def build(repo: Path, sha: str) -> dict:
    """Return the stand-in graph of ``repo`` at commit ``sha``."""
    top = attribution.toplevel(repo)
    paths = [p for p in attribution.git(top, "ls-tree", "-r", "--name-only", sha).splitlines() if _INCLUDE.match(p)]
    nodes: list[dict] = []
    edges: list[dict] = []
    modules: dict[str, str] = {}
    sources: dict[str, str] = {}
    for path in paths:
        try:
            text = attribution.git(top, "show", f"{sha}:{path}")
        except ValueError:
            continue
        sources[path] = text
        nodes.append(_node(f"file:{path}", "file", path, Path(path).name, 1, max(1, text.count("\n") + 1)))
        if path.endswith(".py") and path.startswith("src/sdlc/"):
            modules[Path(path).stem] = path
    for path, text in sources.items():
        if path.endswith(".py"):
            _python(path, text, modules, nodes, edges)
        elif path.endswith(".md"):
            _markdown(path, text, nodes, edges)
    # A call into another module is kept only when that module defines the
    # callee, which is known once every file is read: filtering per file
    # dropped every call into a module that sorts after its caller.
    known = {n["id"] for n in nodes}
    edges[:] = [e for e in edges if e["type"] != "calls" or e["target"] in known]
    layers: dict[str, list[str]] = defaultdict(list)
    for node in nodes:
        if node["type"] == "file":
            name = facets.resolve_subsystem(node["filePath"], chains.SPIKE_SUBSYSTEMS) or "unresolved"
            layers[name].append(node["id"])
    return {
        "version": "1.0.0",
        "project": {
            "name": top.name,
            "languages": ["python", "markdown"],
            "frameworks": [],
            "description": "Stand-in graph built by the findings-overview spike (not an Understand-Anything run).",
            "gitCommitHash": sha,
        },
        "nodes": nodes,
        "edges": edges,
        "layers": [
            {"id": f"layer:{_slug(name)}", "name": name, "description": f"Subsystem `{name}`.", "nodeIds": ids}
            for name, ids in sorted(layers.items())
        ],
        "tour": [],
    }


def load(graph: dict, into: Path, head: str) -> facets.Graph:
    """Write ``graph`` where `facets.load_graph` reads it under ``into`` and load it for ``head``."""
    path = into / facets.GRAPH_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(graph))
    return facets.load_graph(into, head)


def adjacency(graph: dict) -> dict[str, set[str]]:
    """Return the graph's edges as undirected adjacency."""
    adjacent: dict[str, set[str]] = defaultdict(set)
    for edge in graph["edges"]:
        adjacent[edge["source"]].add(edge["target"])
        adjacent[edge["target"]].add(edge["source"])
    return adjacent


def within(adjacent: dict[str, set[str]], ids: set[str], hops: int = 1) -> dict[str, int]:
    """Return every node within ``hops`` of ``ids``, with its distance."""
    distance = {i: 0 for i in ids}
    frontier = set(ids)
    for hop in range(1, hops + 1):
        frontier = {n for f in frontier for n in adjacent.get(f, ()) if n not in distance}
        for n in frontier:
            distance[n] = hop
    return distance


def changed_nodes(repo: Path, graph: dict, base: str, head: str) -> set[str]:
    """Return the nodes of ``graph`` (built at ``head``) that ``base..head`` changed.

    Each hunk's new-side lines land on the innermost node containing them;
    lines no inner node contains land on the file node. A hunk that only
    deletes lands on the line it deleted at.
    """
    top = attribution.toplevel(repo)
    diff = attribution.git(top, "diff", "-U0", base, head, "--", "src", "tests", "README.md", "AGENTS.md")
    by_file: dict[str, list[dict]] = defaultdict(list)
    for node in graph["nodes"]:
        by_file[node["filePath"]].append(node)
    changed: set[str] = set()
    path = None
    for line in diff.splitlines():
        if line.startswith("+++ "):
            path = line[6:] if line.startswith("+++ b/") else None
            continue
        match = _HUNK.match(line)
        if match is None or path is None:
            continue
        on_file = by_file.get(path)
        if not on_file:
            # Diffed (it is under src/ or tests/) but not a graph file.
            continue
        start, count = int(match.group("start")), int(match.group("count") or 1)
        for number in range(start, start + max(count, 1)):
            changed.add(_innermost(on_file, number) or f"file:{path}")
    return changed


def _innermost(nodes: list[dict], line: int) -> str | None:
    inner = [
        n
        for n in nodes
        if n["type"] != "file" and n["lineRange"][0] <= line <= n["lineRange"][1]
    ]
    if not inner:
        return None
    return min(inner, key=lambda n: (n["lineRange"][1] - n["lineRange"][0], -n["lineRange"][0]))["id"]


def _node(node_id: str, kind: str, path: str, name: str, start: int, end: int) -> dict:
    return {"id": node_id, "type": kind, "name": name, "filePath": path, "lineRange": [start, end]}


def _edge(source: str, target: str, kind: str, weight: float) -> dict:
    return {"source": source, "target": target, "type": kind, "direction": "forward", "weight": weight}


def _python(path: str, text: str, modules: dict[str, str], nodes: list[dict], edges: list[dict]) -> None:
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return
    file_id = f"file:{path}"
    local: dict[str, str] = {}
    imported: dict[str, str] = {}
    # Both import forms land in one set, so a module imported both ways
    # (`from sdlc import m` and `from sdlc.m import x`) gets one edge.
    imports: set[str] = set()
    for stmt in tree.body:
        if isinstance(stmt, ast.ImportFrom) and stmt.module in ("sdlc", None) and stmt.level <= 1:
            for alias in stmt.names:
                if alias.name in modules:
                    imported[alias.asname or alias.name] = modules[alias.name]
                    imports.add(modules[alias.name])
        elif isinstance(stmt, ast.ImportFrom) and stmt.module and stmt.module.startswith("sdlc."):
            name = stmt.module.split(".", 1)[1]
            if name in modules:
                imports.add(modules[name])
    for target in sorted(imports):
        edges.append(_edge(file_id, f"file:{target}", "imports", 0.5))
    definitions: list[tuple[str, ast.AST]] = []
    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            node_id = f"function:{path}:{stmt.name}"
            local[stmt.name] = node_id
            nodes.append(_node(node_id, "function", path, stmt.name, stmt.lineno, stmt.end_lineno or stmt.lineno))
            edges.append(_edge(file_id, node_id, "contains", 1.0))
            definitions.append((node_id, stmt))
        elif isinstance(stmt, ast.ClassDef):
            class_id = f"class:{path}:{stmt.name}"
            local[stmt.name] = class_id
            nodes.append(_node(class_id, "class", path, stmt.name, stmt.lineno, stmt.end_lineno or stmt.lineno))
            edges.append(_edge(file_id, class_id, "contains", 1.0))
            for item in stmt.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    node_id = f"function:{path}:{stmt.name}.{item.name}"
                    nodes.append(_node(node_id, "function", path, f"{stmt.name}.{item.name}", item.lineno, item.end_lineno or item.lineno))
                    edges.append(_edge(class_id, node_id, "contains", 1.0))
                    definitions.append((node_id, item))
    seen: set[tuple[str, str]] = set()
    for source, definition in definitions:
        for call in ast.walk(definition):
            if not isinstance(call, ast.Call):
                continue
            target = None
            if isinstance(call.func, ast.Name) and call.func.id in local:
                target = local[call.func.id]
            elif (
                isinstance(call.func, ast.Attribute)
                and isinstance(call.func.value, ast.Name)
                and call.func.value.id in imported
            ):
                target = f"function:{imported[call.func.value.id]}:{call.func.attr}"
            if target and target != source and (source, target) not in seen:
                seen.add((source, target))
                edges.append(_edge(source, target, "calls", 0.8))


def _markdown(path: str, text: str, nodes: list[dict], edges: list[dict]) -> None:
    lines = text.splitlines()
    headings: list[tuple[int, int, str]] = []
    fence = False
    for number, line in enumerate(lines, start=1):
        if line.lstrip().startswith(("```", "~~~")):
            fence = not fence
            continue
        match = None if fence else _HEADING.match(line)
        if match:
            headings.append((number, len(match.group(1)), match.group(2)))
    stack: list[tuple[int, str]] = []
    # Section ids carry no line number, so a heading that moves between
    # rounds keeps its id; a slug repeated within the file takes an ordinal.
    used: set[str] = set()
    for index, (number, level, title) in enumerate(headings):
        end = len(lines)
        for later_number, later_level, _ in headings[index + 1 :]:
            if later_level <= level:
                end = later_number - 1
                break
        slug = candidate = _slug(title)
        ordinal = 1
        while candidate in used:
            ordinal += 1
            candidate = f"{slug}-{ordinal}"
        used.add(candidate)
        node_id = f"section:{path}:{candidate}"
        nodes.append(_node(node_id, "section", path, title, number, max(number, end)))
        while stack and stack[-1][0] >= level:
            stack.pop()
        parent = stack[-1][1] if stack else f"file:{path}"
        edges.append(_edge(parent, node_id, "contains", 1.0))
        stack.append((level, node_id))


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:60] or "section"
