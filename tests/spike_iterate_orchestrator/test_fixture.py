"""Tests for spikes.iterate_orchestrator.fixture's data: the planted source, patches and seeded document.

The git-backed commands (`build`, `seed`, `patch`, `gate`) run end to end in
`tests/integration/spike_iterate_orchestrator/test_fixture.py`.
"""

from __future__ import annotations

import pytest

from sdlc import pr_state
from spikes.iterate_orchestrator import fixture


@pytest.mark.parametrize("number", sorted(fixture.PATCHES))
def test_patches_should_apply_in_order_to_the_planted_source(number):
    """Test every scripted remediation finds its text and leaves valid Python.

    Given:
        The planted inventory source with every earlier patch applied.
    When:
        This patch is applied.
    Then:
        Each text it replaces should be present at its turn, and the
        result should compile.
    """
    # Arrange
    text = fixture.INVENTORY
    for earlier in sorted(n for n in fixture.PATCHES if n < number):
        for old, new in fixture.PATCHES[earlier]:
            text = text.replace(old, new)

    # Act
    found = []
    for old, new in fixture.PATCHES[number]:
        found.append(old in text)
        text = text.replace(old, new)

    # Assert
    assert all(found), found
    compile(text, "inventory.py", "exec")


def test_seeded_should_parse_as_a_review_document_with_two_blocking_and_one_advisory(tmp_path):
    """Test the hand-made round-1 document is one the pipeline reads.

    Given:
        The seeded document written to a review path.
    When:
        It is parsed with the shipped parser and its roles are read.
    Then:
        It should hold B1 and B2 blocking and A1 advisory, under the
        general-purpose role.
    """
    # Arrange
    path = tmp_path / "review-1.md"
    path.write_text(fixture.SEEDED)

    # Act
    parsed = pr_state.parse_review_document(path, 0, 1)

    # Assert
    assert {f.id: f.severity for f in parsed.findings} == {"B1": "blocking", "B2": "blocking", "A1": "advisory"}
    assert list(pr_state.parse_composition_models(path)) == ["general-purpose"]
