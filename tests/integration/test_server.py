"""Server resources that resolve paths through a real git repository."""

from __future__ import annotations

import subprocess

import pytest

from sdlc.server import knowledge_graph

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
async def test_knowledge_graph_should_read_the_graph_at_the_repository_top(monkeypatch, tmp_path):
    """Test knowledge_graph reads the graph sdlc_review_facets anchors against.

    Given:
        A git repository with a knowledge graph at its top, and the server's
        working directory a subdirectory of it.
    When:
        knowledge_graph() is called.
    Then:
        It should return the graph at the repository top.
    """
    # Arrange
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    kg_dir = tmp_path / ".understand-anything"
    kg_dir.mkdir()
    (kg_dir / "knowledge-graph.json").write_text('{"project": "top"}')
    sub = tmp_path / "sub"
    sub.mkdir()
    monkeypatch.chdir(sub)

    # Act
    result = await knowledge_graph()

    # Assert
    assert '"top"' in result
