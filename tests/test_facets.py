"""Tests for sdlc.facets — finding subsystems, the knowledge-graph anchor and auto-update.

Also holds the nature taxonomy's sync test: the taxonomy is defined once, in
`nature-taxonomy.md`, and every copy of it must be byte-identical (the
parser's vocabulary read from it, `pr_state.NATURES`, is tested in
`tests/test_pr_state.py`). The auto-update tests that need a tracked config
run git, so they live in `tests/integration/test_facets.py`; everything here
touches only a temporary directory.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from sdlc import facets, pr_state
from sdlc.server import (
    review_template,
    sdlc_review,
    sdlc_review_consolidate,
    sdlc_review_finalize,
    sdlc_review_register,
)
from skill_text import taxonomy_block

pytestmark = pytest.mark.usefixtures("in_tmp_cwd")

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "src/sdlc/review-template.md"
AGENTS = ROOT / "src/sdlc/AGENTS.md"
README = ROOT / "README.md"

HEAD = "0123456789abcdef0123456789abcdef01234567"
OTHER = "fedcba9876543210fedcba9876543210fedcba98"

def _graph(tmp_path: Path, data: object, *, raw: str | None = None) -> Path:
    """Write ``data`` (or ``raw`` text) as the knowledge graph under ``tmp_path``."""
    path = tmp_path / ".understand-anything/knowledge-graph.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(raw if raw is not None else json.dumps(data))
    return tmp_path


def _graph_data(nodes: list[dict], commit: str = HEAD) -> dict:
    return {"project": {"name": "x", "gitCommitHash": commit}, "nodes": nodes, "edges": []}


def _graph_with_edges_and_layers():
    """Return graph data with a well-formed edge, an edge with a non-string end, a layer and a layer with no id."""
    return {
        **_graph_data(_NODES),
        "edges": [{"source": "file:src/app.py", "target": "class:src/app.py:App"}, {"source": 1, "target": "x"}],
        "layers": [{"id": "layer:core", "nodeIds": ["file:src/app.py", 3]}, {"nodeIds": ["file:src/app.py"]}],
    }


_NODES = [
    {"id": "file:src/app.py", "type": "file", "filePath": "src/app.py"},
    {"id": "class:src/app.py:App", "type": "class", "filePath": "src/app.py", "lineRange": [1, 40]},
    {"id": "function:src/app.py:App.run", "type": "function", "filePath": "src/app.py", "lineRange": [10, 20]},
    {"id": "function:src/app.py:helper", "type": "function", "filePath": "src/app.py", "lineRange": {"start": 50, "end": 60}},
]


def _config(tmp_path: Path, text: str) -> Path:
    path = tmp_path / ".understand-anything/config.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


# ---------------------------------------------------------------------------
# The nature taxonomy: one definition, byte-identical copies
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("copy", [TEMPLATE, AGENTS], ids=["review-template", "AGENTS"])
def test_nature_taxonomy_should_be_included_byte_for_byte(copy):
    """Test every file that carries the taxonomy carries the canonical block unchanged.

    Given:
        The canonical block in nature-taxonomy.md, between its markers.
    When:
        The review template and AGENTS.md are read.
    Then:
        Each should contain that block byte for byte, exactly once.
    """
    # Arrange
    block = taxonomy_block()

    # Act
    text = copy.read_text()

    # Assert
    assert text.count(block) == 1
    assert text.count("<!-- nature-taxonomy:begin -->") == 1


@pytest.mark.asyncio
async def test_nature_taxonomy_should_reach_every_assembled_template(tmp_path, monkeypatch, mocker):
    """Test the consolidator is handed the taxonomy in every mode.

    Given:
        The canonical taxonomy block.
    When:
        An ordinary paths-mode round is finalized, and the iterate-inclusive
        template resource is read.
    Then:
        Both should carry the block byte for byte — it is not fenced away
        from an ordinary round.
    """
    # Arrange
    mocker.patch.dict(os.environ)
    os.environ.pop("SDLC_CONFIG", None)
    monkeypatch.chdir(tmp_path)
    block = taxonomy_block()

    # Act
    dispatched = await sdlc_review(paths=["src/sdlc/server.py"])
    token = re.search(r"^Round token: (\w+)$", dispatched, re.M).group(1)
    await sdlc_review_register(token, [{"role": "general-purpose", "reviewer": "gp-1"}])
    await sdlc_review_consolidate(token)
    ordinary = await sdlc_review_finalize(token)
    resource = await review_template()

    # Assert
    assert block in ordinary
    assert block in resource


def test_nature_taxonomy_should_be_the_list_the_readme_gives():
    """Test the README names exactly the natures the parser accepts.

    Given:
        The README's sentence listing the closed taxonomy.
    When:
        Its backticked values are collected.
    Then:
        They should be pr_state.NATURES, in order, so a trimmed value cannot
        linger in the user-facing list.
    """
    # Arrange
    sentence = re.search(r"closed taxonomy \(([^)]*)\)", README.read_text())
    assert sentence is not None, "the README no longer lists the closed taxonomy in parentheses"

    # Act
    listed = tuple(re.findall(r"`([a-z-]+)`", sentence.group(1)))

    # Assert
    assert listed == pr_state.NATURES


def test_nature_taxonomy_should_settle_docs_drift_by_a_prose_only_repair():
    """Test the docs-drift value carries the tie-breaker the agreement check added.

    Given:
        The canonical taxonomy block.
    When:
        Its docs-drift entry is read.
    Then:
        It should say the repair changes only the prose.
    """
    # Act
    entry = next(line for line in taxonomy_block().splitlines() if line.startswith("- `docs-drift`"))

    # Assert
    assert "repair changes only the prose" in entry


def test_agents_should_state_what_becomes_of_each_retired_nature():
    """Test AGENTS.md tells a reader what happened to each value the taxonomy dropped.

    Given:
        AGENTS.md's Nature facet bullet.
    When:
        It is read.
    Then:
        It should say `contract` was folded into `correctness` and
        `intent-mismatch` dropped, that a value no longer in the taxonomy
        parses as `unassigned`, and that a carried finding written with one
        is given a current value.
    """
    # Act
    bullet = next(line for line in AGENTS.read_text().splitlines() if line.startswith("- `**Nature:**`"))

    # Assert
    assert re.search(r"folded `contract` into `correctness`", bullet)
    assert re.search(r"dropped `intent-mismatch`", bullet)
    assert re.search(r"no longer in the taxonomy parses as `unassigned`", bullet)
    assert re.search(r"carried finding .* current value", bullet)


# ---------------------------------------------------------------------------
# Subsystem
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("reference", "expected"),
    [
        ("`src/sdlc/skills/review.md:12`", "skills"),
        ("`src/sdlc/server.py:3`", "server"),
        ("`tests/test_x.py`", "tests"),
        ("`docs/guide.md:4`", "docs"),
        ("`./docs/guide.md`", "docs"),
        ("`README.md:1`", "."),
    ],
)
def test_resolve_subsystem_should_take_the_first_matching_glob_else_the_top_directory(reference, expected):
    """Test the glob map is the source of record, with the top-level directory as fallback.

    Given:
        A subsystems map whose first two patterns both match a skill file,
        and references in mapped files, an unmapped directory and the
        repository top.
    When:
        resolve_subsystem is called.
    Then:
        It should return the first matching pattern's name in declaration
        order, else the top-level directory, else `.`.
    """
    # Arrange
    subsystems = {
        "src/sdlc/skills/**": "skills",
        "src/sdlc/**": "server",
        "tests/**": "tests",
    }

    # Act
    result = facets.resolve_subsystem(reference, subsystems)

    # Assert
    assert result == expected


@pytest.mark.parametrize(
    "reference", ["issue acceptance criterion #2", "(cross-cutting — no single line)", ""]
)
def test_resolve_subsystem_should_return_none_for_a_reference_naming_no_file(reference):
    """Test a reference with no file cannot be resolved.

    Given:
        An issue-level, a cross-cutting or an empty reference.
    When:
        resolve_subsystem is called.
    Then:
        It should return None.
    """
    # Act
    result = facets.resolve_subsystem(reference, {"**": "everything"})

    # Assert
    assert result is None


@pytest.mark.parametrize(
    "reference", ["`/abs/x.py:3`", "`../x.py:1`", "`../x/y.py`", "`x/../../y.py:2`", "`a/../b.py`"]
)
def test_resolve_subsystem_should_return_none_for_a_path_outside_the_repository(reference):
    """Test an absolute or parent-relative path is unresolved, not a bogus subsystem.

    Given:
        A reference to an absolute path or to one containing `..` anywhere.
    When:
        resolve_subsystem is called, even with a catch-all pattern.
    Then:
        It should return None, so the finding is reported as unresolved.
    """
    # Act
    unmapped = facets.resolve_subsystem(reference, {})
    mapped = facets.resolve_subsystem(reference, {"**": "everything"})

    # Assert
    assert unmapped is None
    assert mapped is None


@pytest.mark.parametrize("reference", [".", "./", ".:3", "./:3", "`.`"])
def test_resolve_subsystem_should_return_none_for_a_reference_naming_the_repository(reference):
    """Test a reference to the repository itself is unresolved rather than a crash.

    Given:
        A reference naming the repository root, with or without a line.
    When:
        resolve_subsystem is called, even with a catch-all pattern.
    Then:
        It should return None.
    """
    # Act
    unmapped = facets.resolve_subsystem(reference, {})
    mapped = facets.resolve_subsystem(reference, {"**": "everything"})

    # Assert
    assert unmapped is None
    assert mapped is None


@pytest.mark.parametrize(
    ("reference", "expected"),
    [("`src/`", "src"), ("`./src/`", "src"), ("`src/sdlc/`", "src"), ("`unresolved/`", "unresolved/")],
)
def test_resolve_subsystem_should_resolve_a_directory_reference_to_its_top_directory(reference, expected):
    """Test a directory reference takes its own top-level directory, not `.`.

    Given:
        A reference to a directory, written with a trailing slash.
    When:
        resolve_subsystem is called with an empty subsystems map.
    Then:
        It should return the directory's top-level component, with the
        reserved name still suffixed by a slash.
    """
    # Act
    result = facets.resolve_subsystem(reference, {})

    # Assert
    assert result == expected


def test_resolve_should_list_a_reference_naming_the_repository_as_unresolved():
    """Test a finding whose reference names the repository is reported, not fatal.

    Given:
        A finding referencing `.` and one referencing a file, and no graph.
    When:
        resolve is called.
    Then:
        The `.` finding should be written `unresolved (…)` and listed as
        unresolved, and the other should resolve normally.
    """
    # Arrange
    findings = [{"id": "A1", "reference": "`.`"}, {"id": "A2", "reference": "`src/x.py:1`"}]

    # Act
    lines, unresolved = facets.resolve(findings, {}, facets.Graph(status=facets.GRAPH_ABSENT))

    # Assert
    assert unresolved == ["A1"]
    assert lines == ["A1: subsystem: unresolved (the reference names no file)", "A2: subsystem: src"]


@pytest.mark.parametrize("directory", ["unresolved", "Unresolved"])
def test_resolve_subsystem_should_not_return_the_reserved_word_for_a_directory_named_so(directory):
    """Test a top-level directory spelled as the reserved name is returned as a name.

    Given:
        An unmapped file under a top-level directory named `unresolved`, in
        any case.
    When:
        resolve_subsystem is called.
    Then:
        It should return the directory with a trailing slash, which the
        parser reads as a name rather than as the reserved value.
    """
    # Act
    name = facets.resolve_subsystem(f"`{directory}/x.py:2`", {})

    # Assert
    assert name == f"{directory}/"


@settings(max_examples=100)
@given(
    st.lists(
        st.text(alphabet="abcdefghijklmnopqrstuvwxyz_", min_size=1, max_size=8),
        min_size=2,
        max_size=5,
    )
)
def test_resolve_subsystem_should_fall_back_to_the_first_component(parts):
    """Test an unmapped file resolves to its top-level directory.

    Given:
        Any nested relative path and an empty subsystems map.
    When:
        resolve_subsystem is called on a reference to it.
    Then:
        It should return the path's first component.
    """
    # Arrange
    reference = f"`{'/'.join(parts)}.py:1`"

    # Act
    result = facets.resolve_subsystem(reference, {})

    # Assert
    assert result == parts[0]


# ---------------------------------------------------------------------------
# The knowledge graph
# ---------------------------------------------------------------------------


def test_load_graph_should_report_a_missing_graph_as_absent(tmp_path):
    """Test everything works with no graph at all.

    Given:
        A repository with no .understand-anything directory.
    When:
        load_graph is called.
    Then:
        It should return an absent graph with no nodes and no commit.
    """
    # Act
    graph = facets.load_graph(tmp_path, HEAD)

    # Assert
    assert graph.status == facets.GRAPH_ABSENT
    assert graph.commit is None and graph.nodes == ()
    assert graph.reason == "no .understand-anything/knowledge-graph.json"


@pytest.mark.parametrize(
    ("data", "raw", "reason"),
    [
        (None, "{not json", "not JSON"),
        ([1, 2], None, "not a JSON object"),
        ({"nodes": _NODES}, None, "no project.gitCommitHash"),
        ({"project": {"gitCommitHash": 7}, "nodes": _NODES}, None, "no project.gitCommitHash"),
        ({"project": {"gitCommitHash": "  "}, "nodes": _NODES}, None, "no project.gitCommitHash"),
        ({"project": "x", "nodes": _NODES}, None, "no project.gitCommitHash"),
        ({"project": {"gitCommitHash": HEAD}, "nodes": {}}, None, "no nodes list"),
        ({"project": {"gitCommitHash": HEAD}}, None, "no nodes list"),
        ({"project": {"gitCommitHash": HEAD}, "nodes": [{"id": 1, "type": "file"}, "x"]}, None, "no node carries"),
        ({"project": {"gitCommitHash": HEAD}, "nodes": []}, None, "no node carries"),
    ],
)
def test_load_graph_should_treat_a_graph_failing_the_format_check_as_incompatible(tmp_path, data, raw, reason):
    """Test a graph not in Understand-Anything's format is incompatible.

    Given:
        A graph file that is not JSON, not an object, lacks a string
        project.gitCommitHash, lacks a nodes list, or has no node with a
        string id and type.
    When:
        load_graph is called at the graph's own commit.
    Then:
        It should be incompatible, say why, and carry no nodes.
    """
    # Arrange
    _graph(tmp_path, data, raw=raw)

    # Act
    graph = facets.load_graph(tmp_path, HEAD)

    # Assert
    assert graph.status == facets.GRAPH_INCOMPATIBLE
    assert reason in graph.reason
    assert graph.nodes == ()


@pytest.mark.parametrize(("head", "reason"), [(OTHER, "round HEAD fedcba9"), (None, "HEAD is unknown")])
def test_load_graph_should_treat_a_graph_at_another_commit_as_stale(tmp_path, head, reason):
    """Test a compatible graph that does not match the round's HEAD is stale.

    Given:
        A compatible graph at HEAD, and a round at another commit or with no
        known HEAD.
    When:
        load_graph is called.
    Then:
        It should be stale, keep the graph's commit, say why, and carry no nodes.
    """
    # Arrange
    _graph(tmp_path, _graph_data(_NODES))

    # Act
    graph = facets.load_graph(tmp_path, head)

    # Assert
    assert graph.status == facets.GRAPH_STALE
    assert graph.commit == HEAD
    assert reason in graph.reason
    assert graph.nodes == ()


@pytest.mark.parametrize(
    ("graph_commit", "head"),
    [(HEAD, HEAD), (HEAD[:7], HEAD), (HEAD, HEAD[:12]), (HEAD.upper(), HEAD)],
)
def test_load_graph_should_accept_a_graph_at_the_rounds_head(tmp_path, graph_commit, head):
    """Test a compatible graph at the round's HEAD is current, abbreviations included.

    Given:
        A compatible graph whose commit is HEAD, written in full, abbreviated
        to 7, or upper-cased, and a HEAD given in full or abbreviated to 12.
    When:
        load_graph is called.
    Then:
        It should be current, with every node that names a file.
    """
    # Arrange
    _graph(tmp_path, _graph_data(_NODES, commit=graph_commit))

    # Act
    graph = facets.load_graph(tmp_path, head)

    # Assert
    assert graph.status == facets.GRAPH_CURRENT
    assert graph.commit == graph_commit.lower()
    assert [n.id for n in graph.nodes] == [n["id"] for n in _NODES]


def test_load_graph_should_not_match_an_abbreviation_shorter_than_seven(tmp_path):
    """Test a too-short commit prefix does not count as the round's HEAD.

    Given:
        A graph whose commit is HEAD abbreviated to 6 characters.
    When:
        load_graph is called at the full HEAD.
    Then:
        It should be stale.
    """
    # Arrange
    _graph(tmp_path, _graph_data(_NODES, commit=HEAD[:6]))

    # Act
    result = facets.load_graph(tmp_path, HEAD).status

    # Assert
    assert result == facets.GRAPH_STALE


def test_load_graph_should_read_nodes_tolerantly(tmp_path):
    """Test a node without a usable filePath is skipped and a bad lineRange dropped.

    Given:
        A current graph with a node lacking filePath, one with an empty
        filePath, one with an inverted range, one with a boolean range, and
        one whose filePath starts with ./
    When:
        load_graph is called.
    Then:
        The file-less nodes should be skipped, the bad ranges read as no
        range, and the ./ prefix dropped.
    """
    # Arrange
    nodes = [
        {"id": "layer:core", "type": "layer"},
        {"id": "x", "type": "file", "filePath": ""},
        {"id": "function:a.py:f", "type": "function", "filePath": "a.py", "lineRange": [9, 3]},
        {"id": "function:a.py:g", "type": "function", "filePath": "a.py", "lineRange": [True, 4]},
        {"id": "file:b.py", "type": "file", "filePath": "./b.py", "lineRange": {"start": 1, "end": 2}},
    ]
    _graph(tmp_path, _graph_data(nodes))

    # Act
    graph = facets.load_graph(tmp_path, HEAD)

    # Assert
    assert [(n.id, n.path, n.lines) for n in graph.nodes] == [
        ("function:a.py:f", "a.py", None),
        ("function:a.py:g", "a.py", None),
        ("file:b.py", "b.py", (1, 2)),
    ]


def test_load_graph_should_keep_the_edges_and_layers_of_a_current_graph(tmp_path):
    """Test one parse of the graph carries what the findings overlay reads.

    Given:
        A current graph with a well-formed edge, an edge with a non-string
        end, a layer, and a layer with no id.
    When:
        load_graph is called at its head.
    Then:
        It should carry the well-formed edge and the layer.
    """
    # Arrange
    _graph(tmp_path, _graph_with_edges_and_layers())

    # Act
    current = facets.load_graph(tmp_path, HEAD)

    # Assert
    assert current.edges == (("file:src/app.py", "class:src/app.py:App"),)
    assert current.layers == (("layer:core", ("file:src/app.py",)),)


def test_load_graph_should_drop_the_edges_and_layers_of_a_stale_graph(tmp_path):
    """Test a graph built at another commit gives the overlay nothing to read.

    Given:
        A graph with an edge and a layer, built at HEAD.
    When:
        load_graph is called at another commit.
    Then:
        It should carry no edge and no layer.
    """
    # Arrange
    _graph(tmp_path, _graph_with_edges_and_layers())

    # Act
    stale = facets.load_graph(tmp_path, OTHER)

    # Assert
    assert stale.edges == ()
    assert stale.layers == ()


@pytest.mark.parametrize(
    ("reference", "expected"),
    [
        ("`src/app.py:15`", "function:src/app.py:App.run"),
        ("`src/app.py:5`", "class:src/app.py:App"),
        ("`src/app.py:55`", "function:src/app.py:helper"),
        ("`src/app.py:45`", "file:src/app.py"),
        ("`src/app.py`", "file:src/app.py"),
        ("`./src/app.py:15`", "function:src/app.py:App.run"),
        ("`src/other.py:3`", None),
        ("issue acceptance criterion #1", None),
    ],
)
def test_anchor_for_should_pick_the_innermost_containing_node(tmp_path, reference, expected):
    """Test the anchor is the innermost node containing the line, else the file node.

    Given:
        A current graph with a file node, a class spanning lines 1-40, a
        method spanning 10-20 inside it and a helper at 50-60.
    When:
        anchor_for is called for a line in the method, in the class only, in
        the helper, in no range, for no line, for a file not in the graph and
        for an issue-level reference.
    Then:
        It should return the narrowest containing node, else the file: node,
        else None.
    """
    # Arrange
    graph = facets.load_graph(_graph(tmp_path, _graph_data(_NODES)), HEAD)

    # Act
    result = facets.anchor_for(reference, graph)

    # Assert
    assert result == expected


def test_anchor_for_should_prefer_the_later_start_on_an_equal_span(tmp_path):
    """Test two containing nodes of equal span resolve to the later one.

    Given:
        Two nodes of the same span containing line 5, starting at 1 and 3.
    When:
        anchor_for is called for line 5.
    Then:
        It should return the node starting at 3.
    """
    # Arrange
    nodes = [
        {"id": "function:a.py:f", "type": "function", "filePath": "a.py", "lineRange": [1, 6]},
        {"id": "function:a.py:g", "type": "function", "filePath": "a.py", "lineRange": [3, 8]},
    ]
    graph = facets.load_graph(_graph(tmp_path, _graph_data(nodes)), HEAD)

    # Act
    anchor = facets.anchor_for("`a.py:5`", graph)

    # Assert
    assert anchor == "function:a.py:g"


def _innermost_oracle(ranges, line, file_node):
    """The anchor rule stated directly: narrowest containing range, later start on a tie."""
    best = None
    for index, (start, end) in enumerate(ranges):
        if not start <= line <= end:
            continue
        if best is None:
            best = index
            continue
        b_start, b_end = ranges[best]
        if (end - start, -start) < (b_end - b_start, -b_start):
            best = index
    if best is not None:
        return f"function:a.py:n{best}"
    return "file:a.py" if file_node else None


@settings(max_examples=200, deadline=None)
@given(
    st.lists(
        st.tuples(st.integers(1, 30), st.integers(0, 10)).map(lambda t: (t[0], t[0] + t[1])),
        max_size=6,
    ),
    st.integers(1, 45),
    st.booleans(),
)
def test_anchor_for_should_return_the_narrowest_containing_node_for_any_ranges(
    tmp_path_factory, ranges, line, file_node
):
    """Test the anchor rule holds over any set of ranges and any line.

    Given:
        Any list of line ranges on one file (nested, equal-span, touching or
        a single line), any line, and a `file:` node or none.
    When:
        anchor_for is called on a current graph of those nodes.
    Then:
        It should return the narrowest range containing the line, the later
        start on a tie, else the file node, else None — as a brute-force
        oracle of the rule computes.
    """
    # Arrange
    nodes = [
        {"id": f"function:a.py:n{i}", "type": "function", "filePath": "a.py", "lineRange": [start, end]}
        for i, (start, end) in enumerate(ranges)
    ]
    if file_node:
        nodes.append({"id": "file:a.py", "type": "file", "filePath": "a.py"})
    nodes.append({"id": "file:b.py", "type": "file", "filePath": "b.py"})
    graph = facets.load_graph(_graph(tmp_path_factory.mktemp("anchor"), _graph_data(nodes)), HEAD)

    # Act
    anchor = facets.anchor_for(f"`a.py:{line}`", graph)

    # Assert
    assert anchor == _innermost_oracle(ranges, line, file_node)


def test_anchor_for_should_fall_back_to_a_file_typed_node(tmp_path):
    """Test a file node whose id is not `file:<path>` still anchors the file.

    Given:
        A current graph whose only node for a.py is of type file with id
        `module:a`.
    When:
        anchor_for is called for a line in a.py.
    Then:
        It should return `module:a`.
    """
    # Arrange
    nodes = [{"id": "module:a", "type": "file", "filePath": "a.py"}]
    graph = facets.load_graph(_graph(tmp_path, _graph_data(nodes)), HEAD)

    # Act
    result = facets.anchor_for("`a.py:2`", graph)

    # Assert
    assert result == "module:a"


@pytest.mark.parametrize("status", [facets.GRAPH_ABSENT, facets.GRAPH_INCOMPATIBLE, facets.GRAPH_STALE])
def test_anchor_for_should_return_none_unless_the_graph_is_current(status):
    """Test only a current graph anchors.

    Given:
        An absent, incompatible or stale graph that nevertheless holds a
        node for the file.
    When:
        anchor_for is called.
    Then:
        It should return None.
    """
    # Arrange
    graph = facets.Graph(status, HEAD, nodes=(facets.Node("file:a.py", "file", "a.py", None),))

    # Act
    result = facets.anchor_for("`a.py:1`", graph)

    # Assert
    assert result is None


class TestGraph:
    def test_render_should_name_the_commit_and_say_anchors_are_written_when_current(self):
        """Test a current graph's line names its abbreviated commit.

        Given:
            A current graph.
        When:
            render is called.
        Then:
            It should name the commit abbreviated to seven characters and say
            anchors are written.
        """
        # Arrange
        graph = facets.Graph(facets.GRAPH_CURRENT, HEAD)

        # Act
        line = graph.render()

        # Assert
        assert line == "Graph: current at 0123456 — anchors are written"

    def test_render_should_say_it_is_treated_as_absent_when_not_current(self):
        """Test a graph that is not current says why and that it is treated as absent.

        Given:
            A stale graph with a reason.
        When:
            render is called.
        Then:
            It should name the status and the reason and say no anchor is
            written.
        """
        # Arrange
        graph = facets.Graph(facets.GRAPH_STALE, HEAD, reason="graph at 0123456, round HEAD fedcba9")

        # Act
        line = graph.render()

        # Assert
        assert line == (
            "Graph: stale (graph at 0123456, round HEAD fedcba9) — treated as absent, no anchor is written"
        )

    @pytest.mark.parametrize(
        ("status", "reason"),
        [(facets.GRAPH_CURRENT, ""), (facets.GRAPH_STALE, "graph at 0123456, round HEAD fedcba9")],
    )
    def test_record_should_carry_status_commit_and_reason(self, status, reason):
        """Test the metadata record carries the graph's status, commit and reason.

        Given:
            A current graph, or a stale one with a reason.
        When:
            record is called.
        Then:
            It should return exactly the status, the full commit and the reason.
        """
        # Arrange
        graph = facets.Graph(status, HEAD, reason=reason)

        # Act
        record = graph.record()

        # Assert
        assert record == {"status": status, "commit": HEAD, "reason": reason}


def test_resolve_should_write_subsystems_anchors_and_report_the_unresolved(tmp_path):
    """Test one facet line per finding, an anchor only where the graph has a node.

    Given:
        A current graph, a subsystems map, and findings in a mapped file, an
        unmapped file not in the graph, and at an issue-level reference.
    When:
        resolve is called.
    Then:
        Each finding should get a subsystem line; the mapped one its anchor
        at the abbreviated graph commit; the issue-level one `unresolved
        (<why>)` and its id in the unresolved list.
    """
    # Arrange
    graph = facets.load_graph(_graph(tmp_path, _graph_data(_NODES)), HEAD)
    findings = [
        {"id": "B1", "reference": "`src/app.py:15`"},
        {"id": "A1", "reference": "`docs/x.md:2`"},
        {"id": "A2", "reference": "issue acceptance criterion #3"},
    ]

    # Act
    lines, unresolved = facets.resolve(findings, {"src/**": "core"}, graph)

    # Assert
    assert lines == [
        "B1: subsystem: core; anchor: `function:src/app.py:App.run` @ `0123456`",
        "A1: subsystem: docs",
        "A2: subsystem: unresolved (the reference names no file)",
    ]
    assert unresolved == ["A2"]


def test_resolve_should_write_no_anchor_without_a_graph(tmp_path):
    """Test an absent graph changes nothing but the anchors.

    Given:
        No graph and a finding in src/app.py.
    When:
        resolve is called.
    Then:
        It should write the subsystem and no anchor.
    """
    # Arrange
    graph = facets.load_graph(tmp_path, HEAD)

    # Act
    lines, unresolved = facets.resolve([{"id": "B1", "reference": "`src/app.py:15`"}], {}, graph)

    # Assert
    assert lines == ["B1: subsystem: src"]
    assert unresolved == []


# ---------------------------------------------------------------------------
# Auto-update suppression (untracked config; tracked ones in tests/integration)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("text", [None, "{bad", "[]", '{"autoUpdate": false}', '{"autoUpdate": "yes"}'])
def test_suppress_auto_update_should_change_nothing_without_an_enabled_auto_update(tmp_path, text):
    """Test there is nothing to suppress unless the config sets autoUpdate to true.

    Given:
        No graph config, a malformed one, a non-object, or one whose
        autoUpdate is false or not a boolean.
    When:
        suppress_auto_update is called.
    Then:
        It should record `not-configured`, inactive, and leave the file as it was.
    """
    # Arrange
    path = _config(tmp_path, text) if text is not None else None

    # Act
    record = facets.suppress_auto_update(tmp_path)

    # Assert
    assert record["auto_update"] == facets.AUTO_UPDATE_NOT_CONFIGURED
    assert record["active"] is False and record["refresh"] is None
    assert path is None or path.read_text() == text


def test_suppress_auto_update_should_turn_it_off_and_keep_the_original(tmp_path):
    """Test an enabled auto-update is turned off and the original text kept for the restore.

    Given:
        An untracked graph config enabling autoUpdate, with unusual formatting
        and another key.
    When:
        suppress_auto_update is called.
    Then:
        The config should set autoUpdate false and keep the other key, and
        the record should be active, untracked and carry the original text.
    """
    # Arrange
    original = '{ "autoUpdate":true,   "model": "m" }'
    path = _config(tmp_path, original)

    # Act
    record = facets.suppress_auto_update(tmp_path)

    # Assert
    assert record["auto_update"] == facets.AUTO_UPDATE_SUPPRESSED
    assert record["active"] is True and record["tracked"] is False
    assert record["original"] == original
    assert json.loads(path.read_text()) == {"autoUpdate": False, "model": "m"}


def test_restore_auto_update_should_put_back_the_original_bytes_with_a_refresh_due(tmp_path):
    """Test a restore writes the original text back exactly and asks for a refresh.

    Given:
        A config with unusual formatting, suppressed.
    When:
        restore_auto_update is called.
    Then:
        The config should be the original bytes, and the record inactive
        with a refresh due.
    """
    # Arrange
    original = '{ "autoUpdate":true,   "model": "m" }'
    path = _config(tmp_path, original)
    record = facets.suppress_auto_update(tmp_path)

    # Act
    restored = facets.restore_auto_update(tmp_path, record)

    # Assert
    assert path.read_text() == original
    assert restored["active"] is False and restored["refresh"] == "due"


_JSON_VALUES = st.recursive(
    st.none() | st.booleans() | st.integers() | st.text(max_size=8),
    lambda children: st.lists(children, max_size=3) | st.dictionaries(st.text(max_size=6), children, max_size=3),
    max_leaves=8,
)


@settings(max_examples=100, deadline=None)
@given(
    st.dictionaries(st.text(max_size=8).filter(lambda k: k != "autoUpdate"), _JSON_VALUES, max_size=4),
    st.sampled_from([None, 2, 4]),
    st.booleans(),
    st.sampled_from(["", "\n", "  \n\n", "\t"]),
)
def test_suppress_auto_update_should_round_trip_any_enabled_config(
    tmp_path_factory, obj, indent, ensure_ascii, trailing
):
    """Test any enabled config is suppressed faithfully and restored byte for byte.

    Given:
        Any JSON object (nested values, unicode keys and strings) with
        autoUpdate true, serialised with no indent or an indent of 2 or 4,
        escaped or raw unicode, and any trailing whitespace.
    When:
        suppress_auto_update and then restore_auto_update are called.
    Then:
        The suppressed config should parse to the object with autoUpdate
        false, the record should carry the text read, and the restore should
        leave the file byte-identical.
    """
    # Arrange
    top = tmp_path_factory.mktemp("config")
    text = json.dumps({**obj, "autoUpdate": True}, indent=indent, ensure_ascii=ensure_ascii) + trailing
    path = _config(top, text)

    # Act
    record = facets.suppress_auto_update(top)
    suppressed = json.loads(path.read_text())
    facets.restore_auto_update(top, record)

    # Assert
    assert suppressed == {**obj, "autoUpdate": False}
    assert record["original"] == text
    assert path.read_text() == text


@pytest.mark.parametrize("active", [False, None])
def test_restore_auto_update_should_do_nothing_for_an_inactive_record(tmp_path, active):
    """Test a record that is not suppressing restores nothing.

    Given:
        A config on disk and a record that is not active.
    When:
        restore_auto_update is called.
    Then:
        It should return the record unchanged and leave the file alone.
    """
    # Arrange
    path = _config(tmp_path, '{"autoUpdate": false}')
    record = {"auto_update": "suppressed", "config": ".understand-anything/config.json",
              "active": active, "original": '{"autoUpdate": true}', "refresh": None}

    # Act
    result = facets.restore_auto_update(tmp_path, record)

    # Assert
    assert result == record
    assert path.read_text() == '{"autoUpdate": false}'


def test_resume_suppression_should_suppress_a_restored_config_again(tmp_path):
    """Test a resumed run suppresses the auto-update its exit restored.

    Given:
        A config suppressed, restored at an exit (refresh due), then edited
        by the user while the run was stopped.
    When:
        resume_suppression is called.
    Then:
        The config should be suppressed again, the record should keep the
        user's edited text as the original, and no refresh should be due.
    """
    # Arrange
    path = _config(tmp_path, '{"autoUpdate": true}')
    restored = facets.restore_auto_update(tmp_path, facets.suppress_auto_update(tmp_path))
    path.write_text('{"autoUpdate": true, "x": 1}')

    # Act
    record = facets.resume_suppression(tmp_path, restored)

    # Assert
    assert record["active"] is True and record["refresh"] is None
    assert record["original"] == '{"autoUpdate": true, "x": 1}'
    assert json.loads(path.read_text()) == {"autoUpdate": False, "x": 1}


def test_resume_suppression_should_leave_a_config_that_no_longer_auto_updates(tmp_path):
    """Test a resume does not suppress what the user has since turned off.

    Given:
        A restored record, and a config the user then set to autoUpdate false.
    When:
        resume_suppression is called.
    Then:
        The record should stay inactive and the file unchanged.
    """
    # Arrange
    path = _config(tmp_path, '{"autoUpdate": true}')
    restored = facets.restore_auto_update(tmp_path, facets.suppress_auto_update(tmp_path))
    path.write_text('{"autoUpdate": false}')

    # Act
    record = facets.resume_suppression(tmp_path, restored)

    # Assert
    assert record["active"] is False
    assert record["auto_update"] == facets.AUTO_UPDATE_SUPPRESSED
    assert path.read_text() == '{"autoUpdate": false}'


def _refuse_writes_to(path, mocker):
    """Make writes to ``path`` raise PermissionError; return a callable that undoes it."""
    write_text = Path.write_text

    def refuse(self, *args, **kwargs):
        if self == path:
            raise PermissionError("read-only")
        return write_text(self, *args, **kwargs)

    mocker.patch.object(Path, "write_text", refuse)
    return lambda: mocker.patch.object(Path, "write_text", write_text)


def test_resume_suppression_should_clear_a_failed_record_once_nothing_needs_suppressing(tmp_path, mocker):
    """Test a failed suppression stops being reported once the config no longer asks for one.

    Given:
        A `failed` record, and a config the user then set to autoUpdate false.
    When:
        resume_suppression is called.
    Then:
        It should return a `not-configured`, inactive record with no refresh
        due, and leave the file unchanged.
    """
    # Arrange
    path = _config(tmp_path, '{"autoUpdate": true}')
    allow = _refuse_writes_to(path, mocker)
    failed = facets.suppress_auto_update(tmp_path)
    allow()
    failed.pop("error", None)
    path.write_text('{"autoUpdate": false}')

    # Act
    record = facets.resume_suppression(tmp_path, failed)

    # Assert
    assert failed["auto_update"] == facets.AUTO_UPDATE_FAILED
    assert record["auto_update"] == facets.AUTO_UPDATE_NOT_CONFIGURED
    assert record["active"] is False and record["refresh"] is None
    assert path.read_text() == '{"autoUpdate": false}'


@pytest.mark.parametrize("which", ["active", "not-configured"])
def test_resume_suppression_should_return_an_active_or_unconfigured_record_unchanged(tmp_path, which):
    """Test a resume neither suppresses twice nor suppresses what was never configured.

    Given:
        A record still actively suppressing, or one that found nothing to
        suppress.
    When:
        resume_suppression is called.
    Then:
        It should return the record unchanged.
    """
    # Arrange
    _config(tmp_path, '{"autoUpdate": true}')
    record = (
        facets.suppress_auto_update(tmp_path)
        if which == "active"
        else facets.suppress_auto_update(tmp_path / "elsewhere")
    )

    # Act
    result = facets.resume_suppression(tmp_path, record)

    # Assert
    assert result == record


def test_suppress_auto_update_should_record_failed_when_the_config_cannot_be_written(tmp_path, mocker):
    """Test a suppression that could not be written says so and changes nothing.

    Given:
        A config enabling autoUpdate that cannot be written.
    When:
        suppress_auto_update is called.
    Then:
        The record should be `failed` and inactive, with the reason under
        `error`, and the file should be unchanged.
    """
    # Arrange
    path = _config(tmp_path, '{"autoUpdate": true}')
    _refuse_writes_to(path, mocker)

    # Act
    failed = facets.suppress_auto_update(tmp_path)

    # Assert
    assert failed["auto_update"] == facets.AUTO_UPDATE_FAILED and failed["active"] is False
    assert "was not suppressed: read-only" in failed["error"]
    assert path.read_text() == '{"autoUpdate": true}'


def test_resume_suppression_should_retry_a_failed_suppression(tmp_path, mocker):
    """Test a later save retries a suppression that failed, and it then takes.

    Given:
        A `failed` record from a suppression whose write was refused, and a
        config that can now be written.
    When:
        resume_suppression is called.
    Then:
        The record should be `suppressed` and active with no `error`, and the
        config should set autoUpdate false.
    """
    # Arrange
    path = _config(tmp_path, '{"autoUpdate": true}')
    allow = _refuse_writes_to(path, mocker)
    failed = {k: v for k, v in facets.suppress_auto_update(tmp_path).items() if k != "error"}
    allow()

    # Act
    resumed = facets.resume_suppression(tmp_path, failed)

    # Assert
    assert resumed["auto_update"] == facets.AUTO_UPDATE_SUPPRESSED and resumed["active"] is True
    assert "error" not in resumed
    assert json.loads(path.read_text()) == {"autoUpdate": False}
