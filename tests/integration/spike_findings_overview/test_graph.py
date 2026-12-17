"""Tests for spikes.findings_overview.graph's git-reading functions over a real repository.

`build`, `load` and `changed_nodes` read a commit through git, so every
test here builds a real repository. The pure `adjacency` and `within` are
tested in `tests/spike_findings_overview/test_graph.py`.
"""

from __future__ import annotations

import pytest

from sdlc import facets
from spike_findings_overview.helpers import commit, init_repo
from spikes.findings_overview import graph

pytestmark = pytest.mark.integration

_APP = '''"""App."""

from sdlc import helpers


def run():
    return helper() + helpers.assist()


def helper():
    return 1


class App:
    def go(self):
        return run()


LIMIT = 3
'''

# Sorts after app.py, so a call from app.py into it is a call forward.
_HELPERS = '''def assist():
    return 2
'''

_TEST = '''from sdlc import app


def test_run():
    assert app.run() == 3
'''

_SKILL = """# Review

Intro.

## Steps

```
# not a heading
```

### Step one

Text.

## Notes

End.
"""


@pytest.fixture
def repo(tmp_path):
    """A repository holding a module, a helper it calls, a test, a skill and an excluded file."""
    path = init_repo(tmp_path / "repo")
    sha = commit(
        path,
        {
            "src/sdlc/app.py": _APP,
            "src/sdlc/helpers.py": _HELPERS,
            "src/sdlc/skills/review.md": _SKILL,
            "tests/test_app.py": _TEST,
            "docs/notes.md": "# Notes\n",
            "src/other.py": "x = 1\n",
        },
        "Initial",
    )
    return path, sha


@pytest.fixture
def built(repo):
    """The stand-in graph of the repository's first commit."""
    path, sha = repo
    return graph.build(path, sha)


def _ids(built, kind):
    return {n["id"] for n in built["nodes"] if n["type"] == kind}


def _edges(built, kind):
    return {(e["source"], e["target"]) for e in built["edges"] if e["type"] == kind}


# ---------------------------------------------------------------------------
# build and load
# ---------------------------------------------------------------------------


def test_build_should_hold_a_file_node_only_for_included_paths(built):
    """Test the graph covers the package, the tests and the top-level docs only.

    Given:
        Files under src/sdlc/, tests/, docs/ and src/ outside the package.
    When:
        build is called.
    Then:
        It should hold file nodes for the src/sdlc/ and tests/ files only.
    """
    # Act
    files = _ids(built, "file")

    # Assert
    assert files == {
        "file:src/sdlc/app.py",
        "file:src/sdlc/helpers.py",
        "file:src/sdlc/skills/review.md",
        "file:tests/test_app.py",
    }


def test_build_should_hold_python_definitions_with_their_line_ranges(built):
    """Test functions, classes and methods are nodes spanning their source lines.

    Given:
        app.py with run, helper and App.go.
    When:
        build is called.
    Then:
        Each should be a node with the lines it spans.
    """
    # Act
    ranges = {n["id"]: n["lineRange"] for n in built["nodes"] if n["filePath"] == "src/sdlc/app.py"}

    # Assert
    assert ranges == {
        "file:src/sdlc/app.py": [1, 20],
        "function:src/sdlc/app.py:run": [6, 7],
        "function:src/sdlc/app.py:helper": [10, 11],
        "class:src/sdlc/app.py:App": [14, 16],
        "function:src/sdlc/app.py:App.go": [15, 16],
    }


def test_build_should_nest_markdown_sections_and_skip_fenced_headings(built):
    """Test headings become sections contained by their parent, fences excluded.

    Given:
        A skill with `# Review`, `## Steps` holding a fenced `# not a
        heading` and `### Step one`, then `## Notes`.
    When:
        build is called.
    Then:
        It should hold four sections with their spans, each contained by the
        heading above it.
    """
    # Arrange
    prefix = "section:src/sdlc/skills/review.md"

    # Act
    sections = {n["id"]: n["lineRange"] for n in built["nodes"] if n["type"] == "section"}
    contains = _edges(built, "contains")

    # Assert
    assert sections == {
        f"{prefix}:review": [1, 17],
        f"{prefix}:steps": [5, 14],
        f"{prefix}:step-one": [11, 14],
        f"{prefix}:notes": [15, 17],
    }
    assert {
        ("file:src/sdlc/skills/review.md", f"{prefix}:review"),
        (f"{prefix}:review", f"{prefix}:steps"),
        (f"{prefix}:steps", f"{prefix}:step-one"),
        (f"{prefix}:review", f"{prefix}:notes"),
    } <= contains


def test_build_should_keep_a_section_id_when_its_heading_moves(tmp_path):
    """Test a section's id does not change when lines are added above it.

    Given:
        A skill committed once, then again with two lines added above
        `## Steps`.
    When:
        build is called at both commits.
    Then:
        The same section ids should be present at both, at shifted lines.
    """
    # Arrange
    path = init_repo(tmp_path / "repo")
    first = commit(path, {"src/sdlc/skills/review.md": _SKILL}, "First")
    second = commit(path, {"src/sdlc/skills/review.md": _SKILL.replace("Intro.", "Intro.\n\nMore.")}, "Second")

    # Act
    before = {n["id"]: n["lineRange"] for n in graph.build(path, first)["nodes"] if n["type"] == "section"}
    after = {n["id"]: n["lineRange"] for n in graph.build(path, second)["nodes"] if n["type"] == "section"}

    # Assert
    assert set(before) == set(after)
    assert before["section:src/sdlc/skills/review.md:steps"] == [5, 14]
    assert after["section:src/sdlc/skills/review.md:steps"] == [7, 16]


def test_build_should_give_a_repeated_heading_an_ordinal(tmp_path):
    """Test headings sharing a slug within a file get distinct ids.

    Given:
        A document with two `## Notes` headings and a later `## Notes 2`.
    When:
        build is called.
    Then:
        The ids should be `notes`, `notes-2` and `notes-2-2`, all distinct.
    """
    # Arrange
    path = init_repo(tmp_path / "repo")
    sha = commit(path, {"README.md": "# Top\n\n## Notes\n\n## Notes\n\n## Notes 2\n"}, "Initial")

    # Act
    ids = [n["id"] for n in graph.build(path, sha)["nodes"] if n["type"] == "section"]

    # Assert
    assert ids == [
        "section:README.md:top",
        "section:README.md:notes",
        "section:README.md:notes-2",
        "section:README.md:notes-2-2",
    ]


def test_build_should_emit_one_imports_edge_for_a_module_imported_both_ways(tmp_path):
    """Test both import forms of one sibling yield a single imports edge.

    Given:
        A module that imports helpers with `from sdlc import helpers` and
        `from sdlc.helpers import assist`.
    When:
        build is called.
    Then:
        It should hold exactly one imports edge from it to helpers.py.
    """
    # Arrange
    path = init_repo(tmp_path / "repo")
    source = "from sdlc import helpers\nfrom sdlc.helpers import assist\n\n\ndef go():\n    return helpers.assist() + assist()\n"
    sha = commit(path, {"src/sdlc/app.py": source, "src/sdlc/helpers.py": _HELPERS}, "Initial")

    # Act
    edges = [
        (e["source"], e["target"]) for e in graph.build(path, sha)["edges"] if e["type"] == "imports"
    ]

    # Assert
    assert edges == [("file:src/sdlc/app.py", "file:src/sdlc/helpers.py")]


def test_build_should_link_imports_and_calls(built):
    """Test imports and calls are edges, including a call into a module that sorts later.

    Given:
        app.py importing helpers and calling helper() and helpers.assist(),
        and a test importing app and calling app.run().
    When:
        build is called.
    Then:
        It should hold both imports edges and the three calls edges.
    """
    # Act
    imports, calls = _edges(built, "imports"), _edges(built, "calls")

    # Assert
    assert imports == {
        ("file:src/sdlc/app.py", "file:src/sdlc/helpers.py"),
        ("file:tests/test_app.py", "file:src/sdlc/app.py"),
    }
    assert calls == {
        ("function:src/sdlc/app.py:run", "function:src/sdlc/app.py:helper"),
        ("function:src/sdlc/app.py:run", "function:src/sdlc/helpers.py:assist"),
        ("function:src/sdlc/app.py:App.go", "function:src/sdlc/app.py:run"),
        ("function:tests/test_app.py:test_run", "function:src/sdlc/app.py:run"),
    }


def test_build_should_group_file_nodes_into_one_layer_per_subsystem(built):
    """Test the graph's layers are the spike's subsystems.

    Given:
        Package files outside the prototype map, a skill it maps, and a test.
    When:
        build is called.
    Then:
        It should hold layers `review skill`, `src` and `tests` with their
        file nodes.
    """
    # Act
    layers = {layer["id"]: (layer["name"], sorted(layer["nodeIds"])) for layer in built["layers"]}

    # Assert
    assert layers == {
        "layer:review-skill": ("review skill", ["file:src/sdlc/skills/review.md"]),
        "layer:src": ("src", ["file:src/sdlc/app.py", "file:src/sdlc/helpers.py"]),
        "layer:tests": ("tests", ["file:tests/test_app.py"]),
    }


def test_load_should_read_the_stand_in_as_current_at_its_commit(repo, built, tmp_path):
    """Test the pipeline's graph loader accepts the stand-in.

    Given:
        The stand-in graph built at a commit.
    When:
        load writes it under a scratch directory for that commit.
    Then:
        facets.load_graph should read it as current at that commit, and a
        finding inside run should anchor to run.
    """
    # Arrange
    _, sha = repo

    # Act
    loaded = graph.load(built, tmp_path / "scratch", sha)

    # Assert
    assert (loaded.status, loaded.commit) == (facets.GRAPH_CURRENT, sha)
    assert facets.anchor_for("`src/sdlc/app.py:7`", loaded) == "function:src/sdlc/app.py:run"


# ---------------------------------------------------------------------------
# changed_nodes
# ---------------------------------------------------------------------------


def test_changed_nodes_should_land_each_hunk_on_its_innermost_node(repo):
    """Test a change inside a definition names it and one outside every definition names the file.

    Given:
        A second commit changing helper's body and the module constant.
    When:
        changed_nodes is called for the two commits.
    Then:
        It should return helper and app.py's file node.
    """
    # Arrange
    path, base = repo
    head = commit(path, {"src/sdlc/app.py": _APP.replace("return 1", "return 0").replace("LIMIT = 3", "LIMIT = 4")}, "Change")
    built = graph.build(path, head)

    # Act
    changed = graph.changed_nodes(path, built, base, head)

    # Assert
    assert changed == {"function:src/sdlc/app.py:helper", "file:src/sdlc/app.py"}


def test_changed_nodes_should_name_no_node_the_graph_does_not_hold(repo):
    """Test a change to a file outside the graph yields no id.

    Given:
        A second commit changing only src/other.py, which the graph excludes.
    When:
        changed_nodes is called for the two commits.
    Then:
        It should return an empty set.
    """
    # Arrange
    path, base = repo
    head = commit(path, {"src/other.py": "x = 2\n"}, "Change")
    built = graph.build(path, head)

    # Act
    changed = graph.changed_nodes(path, built, base, head)

    # Assert
    assert changed == set()
