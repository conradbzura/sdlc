"""Tests for spikes.iterate_orchestrator.release_server — the release tools on the shipped server.

The tools are awaited directly from the fixture repository as the cwd, which
is where the spike's runs start the server.
"""

from __future__ import annotations

import json
import re

import pytest

from sdlc import server
from spikes.iterate_orchestrator import release_server

from .helpers import NEXT_ROUND, SEEDED_RELATIVE, TITLES, make_fixture, reviewers


@pytest.fixture
def root(tmp_path, monkeypatch, mocker):
    """The spike's fixture repository with its seeded round-1 document, as the cwd."""
    return make_fixture(tmp_path, monkeypatch, mocker)


async def _register(routes):
    reply = await release_server.sdlc_spike_register(NEXT_ROUND, routes, str(SEEDED_RELATIVE))
    return re.fullmatch(r"Round token: ([0-9a-f]{16})", reply).group(1)


@pytest.mark.asyncio
async def test_sdlc_spike_register_should_refuse_a_document_outside_the_reviews_directory(root):
    """Test the dispatch record lives beside a round document only.

    Given:
        A round document path not under `.sdlc/reviews`.
    When:
        sdlc_spike_register is called.
    Then:
        It should return the refusal rather than raise.
    """
    # Act
    reply = await release_server.sdlc_spike_register("notes/review-1/round-2.md", reviewers(r1=[]))

    # Assert
    assert reply.startswith(
        "Refused (document): notes/review-1/round-2.md is not a round document "
        ".sdlc/reviews/<target>/review-<#>/round-<k>.md"
    )


@pytest.mark.parametrize(
    "document",
    [
        "x.sdlc/reviewsfoo/review-1/round-2.md",
        "elsewhere/.sdlc/reviews/inventory/review-1/round-2.md",
        ".sdlc/reviews/review-1/round-2.md",
        ".sdlc/reviews/inventory/round-2.md",
    ],
    ids=["lookalike", "another-tree", "no-target-directory", "no-review-directory"],
)
@pytest.mark.asyncio
async def test_sdlc_spike_register_should_refuse_a_document_its_token_tools_could_not_find(root, document, tmp_path):
    """Test a round registers only where the token tools look for it.

    Given:
        A path that merely contains `.sdlc/reviews`, a `.sdlc/reviews` of
        another directory, a review directory directly in `.sdlc/reviews`,
        or a round document directly in a target directory.
    When:
        sdlc_spike_register is called.
    Then:
        It should return the document refusal and write no dispatch record.
    """
    # Arrange
    path = str(tmp_path / document) if document.startswith("elsewhere") else document

    # Act
    reply = await release_server.sdlc_spike_register(path, reviewers(r1=[]))

    # Assert
    assert reply.startswith("Refused (document):")
    assert not list(root.rglob("dispatch")) and not list(tmp_path.rglob("dispatch"))


@pytest.mark.asyncio
async def test_sdlc_spike_register_should_return_the_refusal_when_registration_is_refused(root):
    """Test a registry refusal comes back as the tool's reply.

    Given:
        A reviewer routed an id the seeded document does not have.
    When:
        sdlc_spike_register is called.
    Then:
        It should return the seeded_ids refusal.
    """
    # Act
    reply = await release_server.sdlc_spike_register(NEXT_ROUND, reviewers(r1=["B9"]), str(SEEDED_RELATIVE))

    # Assert
    assert reply.startswith("Refused (seeded_ids)")


@pytest.mark.asyncio
async def test_sdlc_review_submit_should_release_the_routed_subset_between_a_refused_and_a_recorded_dispose(root):
    """Test the four tools find a round by its token alone and enforce the order.

    Given:
        A round registered through the tool, routing B1 to r1.
    When:
        r1 disposes early, submits, disposes, and the dispatch is read.
    Then:
        The early dispose should be refused, the submit reply should carry
        B1 only, the dispose should be recorded and the dispatch JSON
        should show both phases.
    """
    # Arrange
    token = await _register(reviewers(r1=["B1"]))

    # Act
    early = await release_server.sdlc_review_dispose(token, "r1", "B1 | carry | no | — | x")
    released = await release_server.sdlc_review_submit(token, "r1", "none")
    disposed = await release_server.sdlc_review_dispose(token, "r1", "B1 | close | yes | — | fixed")
    record = json.loads(await release_server.sdlc_review_dispatch(token))

    # Assert
    assert early.startswith("Refused (phase1-missing)")
    assert TITLES["B1"] in released and TITLES["B2"] not in released
    assert disposed == "Dispositions recorded: r1 (1/1)"
    assert record["token"] == token
    assert record["reviewers"][0]["phase1_text"] == "none"
    assert set(record["reviewers"][0]["phase2"]) == {"submitted_at", "sha256"}


@pytest.mark.asyncio
async def test_sdlc_review_submit_should_refuse_an_unknown_token(root):
    """Test a token no round was registered under is refused.

    Given:
        No round registered.
    When:
        sdlc_review_submit is called with a well-formed token.
    Then:
        It should return the token refusal.
    """
    # Act
    reply = await release_server.sdlc_review_submit("0123456789abcdef", "r1", "none")

    # Assert
    assert reply == "Refused (token): no round is registered under '0123456789abcdef'"


@pytest.mark.asyncio
async def test_sdlc_review_dispose_should_refuse_an_unknown_token(root):
    """Test a token no round was registered under is refused.

    Given:
        No round registered.
    When:
        sdlc_review_dispose is called with a well-formed token.
    Then:
        It should return the token refusal.
    """
    # Act
    reply = await release_server.sdlc_review_dispose("0123456789abcdef", "r1", "none")

    # Assert
    assert reply == "Refused (token): no round is registered under '0123456789abcdef'"


@pytest.mark.asyncio
async def test_sdlc_review_dispatch_should_refuse_an_unknown_token(root):
    """Test a token no round was registered under is refused.

    Given:
        No round registered.
    When:
        sdlc_review_dispatch is called with a well-formed token.
    Then:
        It should return the token refusal.
    """
    # Act
    reply = await release_server.sdlc_review_dispatch("0123456789abcdef")

    # Assert
    assert reply == "Refused (token): no round is registered under '0123456789abcdef'"


@pytest.mark.asyncio
async def test_release_server_should_register_its_tools_beside_the_shipped_ones():
    """Test the spike server is the shipped server plus four tools.

    Given:
        The spike server module imported.
    When:
        The shared FastMCP instance's tools are listed.
    Then:
        It should list the four release tools and the shipped tools on
        the same instance.
    """
    # Act
    names = {tool.name for tool in await server.mcp.list_tools()}

    # Assert
    assert release_server.mcp is server.mcp
    assert {"sdlc_spike_register", "sdlc_review_submit", "sdlc_review_dispose", "sdlc_review_dispatch"} <= names
    assert {"sdlc_review", "sdlc_iterate_round", "sdlc_review_findings"} <= names


def test_main_should_run_the_shared_server_once(mocker):
    """Test the entry point the spike's runs launch starts the shared server.

    Given:
        The shared FastMCP instance's `run` replaced.
    When:
        main is called.
    Then:
        It should run the server once.
    """
    # Arrange
    run = mocker.patch.object(release_server.mcp, "run")

    # Act
    release_server.main()

    # Assert
    run.assert_called_once_with()
