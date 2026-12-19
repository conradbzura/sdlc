"""Tests for spikes.iterate_orchestrator.relay — what the main thread reads between rounds.

Each test writes a state file in `sdlc.iterate`'s shape under a temporary
root, with the round document where the state's relative path puts it.
"""

from __future__ import annotations

from spikes.iterate_orchestrator import fixture, prompts, relay

from .helpers import write_state

_DOCUMENT = ".sdlc/reviews/issue-#1/review-1/round-2.md"


def _document(root):
    path = root / _DOCUMENT
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(fixture.SEEDED)
    return path


def test_relay_should_print_only_the_status_when_no_round_is_recorded(tmp_path):
    """Test a run with no round yet relays its status alone.

    Given:
        A running state with no rounds.
    When:
        relay is called.
    Then:
        It should print the status line only.
    """
    # Arrange
    state = write_state(tmp_path, [])

    # Act
    text = relay.relay(state)

    # Assert
    assert text == "Status: running — 0 round(s) recorded"


def test_relay_should_print_the_last_verdict_and_the_documents_pass_line(tmp_path):
    """Test the relay carries every verdict field the main thread decides on.

    Given:
        Two recorded rounds, the last a continue with gating, debt, latent,
        a confirmation and a note, and its round document on disk.
    When:
        relay is called with the root derived from the state path.
    Then:
        It should print the status, the last round's document and verdict,
        one line per field, and the document's pass line, in that order.
    """
    # Arrange
    _document(tmp_path)
    verdict = {
        "verdict": "continue",
        "gating": ["B1", "B2"],
        "debt": ["A1"],
        "latent": ["B5"],
        "confirm": [{"id": "B3", "how": "close"}],
        "notes": ["the ledger was rebuilt"],
    }
    state = write_state(tmp_path, [{"document": "old.md", "verdict": {}}, {"document": _DOCUMENT, "verdict": verdict}])

    # Act
    text = relay.relay(state)

    # Assert
    assert text.splitlines() == [
        "Status: running — 2 round(s) recorded",
        f"Round 2: {_DOCUMENT} — continue",
        "Gating: B1, B2",
        "Remaining debt (advisories no longer gate): A1",
        "Confirm: B3 — close",
        "Recall: B5",
        "Note: the ledger was rebuilt",
        "**Pass 1** — 2 blocking, 1 advisory, 0 incidental open. Closed 0, rejected 0, added 3, carried unexamined 0 this pass.",
    ]


def test_relay_should_print_the_condition_escalation_and_pending_confirmations(tmp_path):
    """Test a stopped run relays why and where it resumes.

    Given:
        A stop verdict with a condition, an escalation and two pending
        confirmations, and no round document on disk.
    When:
        relay is called with an explicit root.
    Then:
        It should print the condition, the escalation's reason, resume step
        and detail, and the awaited ids, with no pass line.
    """
    # Arrange
    state = write_state(
        tmp_path,
        [{"document": _DOCUMENT, "verdict": {"verdict": "stop", "condition": "budget", "detail": "2h spent"}}],
        status="escalated",
        escalation={"reason": "scope", "resume_step": "remediate", "detail": "touched setup.py"},
        to_confirm=[{"id": "B1"}, {"id": "A2"}],
    )

    # Act
    text = relay.relay(state, root=tmp_path)

    # Assert
    assert text.splitlines() == [
        "Status: escalated — 1 round(s) recorded",
        f"Round 1: {_DOCUMENT} — stop: budget — 2h spent",
        "Escalated: scope — resume at remediate: touched setup.py",
        "Awaiting the batched confirmation: B1, A2",
    ]


def test_relay_should_omit_the_pass_line_when_the_document_has_none(tmp_path):
    """Test a document without a pass line adds nothing.

    Given:
        A recorded round whose document has no `**Pass <k>**` line.
    When:
        relay is called.
    Then:
        It should end at the round line.
    """
    # Arrange
    path = tmp_path / _DOCUMENT
    path.parent.mkdir(parents=True)
    path.write_text("# Review\n\nno pass line\n")
    state = write_state(tmp_path, [{"document": _DOCUMENT, "verdict": {"verdict": "clean"}}])

    # Act
    text = relay.relay(state)

    # Assert
    assert text.splitlines()[-1] == f"Round 1: {_DOCUMENT} — clean"


def test_relay_should_print_the_verdicts_revert_plans_as_the_hand_back_does(tmp_path):
    """Test the relay carries every line `verdict_lines` renders.

    Given:
        A continue verdict with gating ids and a revert plan.
    When:
        relay is called.
    Then:
        It should print the verdict's lines exactly as
        `prompts.verdict_lines` renders them, the `Revert:` line included
        with the finding it remediated and the regressions it caused.
    """
    # Arrange
    verdict = {
        "verdict": "continue",
        "gating": ["B1"],
        "reverts": [{"commit": "abc1234", "guard": "B1 regressed", "finding": "A3", "regressions": ["B1"]}],
    }
    state = write_state(tmp_path, [{"document": _DOCUMENT, "verdict": verdict}])

    # Act
    text = relay.relay(state)

    # Assert
    assert text.splitlines()[1:] == [
        f"Round 1: {_DOCUMENT} — continue",
        "Gating: B1",
        "Revert: abc1234 — B1 regressed: it remediated A3 and caused B1",
    ]
    assert text.splitlines()[2:] == prompts.verdict_lines(verdict).splitlines()[1:]
