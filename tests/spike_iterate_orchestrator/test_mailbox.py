"""Tests for spikes.iterate_orchestrator.mailbox — the release behind a command line.

`main` is called in-process with `sys.stdin` replaced; the same commands run
as real subprocesses in `tests/integration/spike_iterate_orchestrator/`.
"""

from __future__ import annotations

import io
import json
import re
import sys

import pytest

from spikes.iterate_orchestrator import mailbox

from .helpers import NEXT_ROUND, SEEDED_RELATIVE, TITLES, make_fixture, reviewers

_REVIEW_DIR = str(SEEDED_RELATIVE.parent)


@pytest.fixture
def root(tmp_path, monkeypatch, mocker):
    """The spike's fixture repository with its seeded round-1 document, as the cwd."""
    return make_fixture(tmp_path, monkeypatch, mocker)


def _run(mocker, argv, stdin=""):
    mocker.patch.object(sys, "stdin", io.StringIO(stdin))
    return mailbox.main(argv)


@pytest.fixture
def token(root, mocker, capsys):
    """A round registered through the CLI, routing B1 to r1."""
    assert _run(mocker, ["register", _REVIEW_DIR, NEXT_ROUND, str(SEEDED_RELATIVE)], json.dumps(reviewers(r1=["B1"]))) == 0
    return capsys.readouterr().out.strip()


def test_main_should_print_the_token_when_registering(root, mocker, capsys):
    """Test `register` reads the reviewers from stdin and prints the round token.

    Given:
        The seeded document and a reviewer list on stdin.
    When:
        main is called with `register`.
    Then:
        It should exit 0 and print a 16-hex-digit token.
    """
    # Arrange
    argv = ["register", _REVIEW_DIR, NEXT_ROUND, str(SEEDED_RELATIVE)]

    # Act
    code = _run(mocker, argv, json.dumps(reviewers(r1=["B1"])))

    # Assert
    assert code == 0
    assert re.fullmatch(r"[0-9a-f]{16}", capsys.readouterr().out.strip())


def test_main_should_register_a_fresh_round_when_the_seeded_document_is_a_dash(root, mocker, capsys):
    """Test `-` names no seeded document.

    Given:
        `-` in the seeded-document position.
    When:
        main is called with `register`.
    Then:
        It should register a round with no seeded document.
    """
    # Act
    code = _run(mocker, ["register", _REVIEW_DIR, NEXT_ROUND, "-"], json.dumps(reviewers(r1=[])))

    # Assert
    assert code == 0
    record = json.loads((SEEDED_RELATIVE.parent / "dispatch" / capsys.readouterr().out.strip() / "round.json").read_text())
    assert record["seeded_document"] is None


def test_main_should_print_the_release_when_submitting(token, mocker, capsys):
    """Test `submit` records stdin as phase 1 and prints the seeded subset.

    Given:
        A round routing B1 to r1.
    When:
        main is called with `submit` and phase 1 on stdin.
    Then:
        It should print the receipt and B1's title, and return 0.
    """
    # Act
    code = _run(mocker, ["submit", _REVIEW_DIR, token, "r1"], "none")

    # Assert
    out = capsys.readouterr().out
    assert code == 0
    assert out.startswith("Phase 1 recorded: r1")
    assert TITLES["B1"] in out


def test_main_should_name_the_mailbox_commands_rather_than_the_mcp_tools(token, mocker, capsys):
    """Test the fallback directs its caller to its own next command.

    Given:
        A round routing B1 to r1.
    When:
        main is called with `dispose` before `submit`, then `submit`.
    Then:
        The refusal should name the mailbox `submit` command and the
        release the mailbox `dispose` command, and neither an MCP tool.
    """
    # Act
    _run(mocker, ["dispose", _REVIEW_DIR, token, "r1"], "B1 | carry | no | — | x")
    refusal = capsys.readouterr().err
    _run(mocker, ["submit", _REVIEW_DIR, token, "r1"], "none")
    release = capsys.readouterr().out

    # Assert
    assert f"python -m spikes.iterate_orchestrator.mailbox submit {_REVIEW_DIR} {token} r1 < phase1.md" in refusal
    assert f"python -m spikes.iterate_orchestrator.mailbox dispose {_REVIEW_DIR} {token} r1 < dispositions.txt" in release
    assert "sdlc_review_submit" not in refusal
    assert "sdlc_review_dispose" not in release


@pytest.mark.parametrize(
    "argv",
    [[], ["submit"], ["submit", _REVIEW_DIR, "0123456789abcdef"], ["dispatch", _REVIEW_DIR, "a", "b"]],
    ids=["no-arguments", "no-review-dir", "submit-missing-reviewer", "dispatch-extra-argument"],
)
def test_main_should_return_2_with_the_usage_when_the_arity_is_wrong(root, mocker, capsys, argv):
    """Test a wrong argument count is a usage error, not a traceback.

    Given:
        A command with too few or too many arguments.
    When:
        main is called.
    Then:
        It should return 2 and print the module's usage on stderr.
    """
    # Act
    code = _run(mocker, argv)

    # Assert
    err = capsys.readouterr().err
    assert code == 2
    assert "python -m spikes.iterate_orchestrator.mailbox submit  <review dir> <token> <reviewer> < phase1.md" in err


def test_main_should_print_the_receipt_and_the_record_after_disposing(token, mocker, capsys):
    """Test `dispose` and `dispatch` after a submission.

    Given:
        r1's phase 1 submitted through the CLI.
    When:
        main is called with `dispose`, then `dispatch`.
    Then:
        It should print the disposition receipt, then the JSON record with
        both of r1's phases.
    """
    # Arrange
    _run(mocker, ["submit", _REVIEW_DIR, token, "r1"], "none")
    capsys.readouterr()

    # Act
    disposed = _run(mocker, ["dispose", _REVIEW_DIR, token, "r1"], "B1 | close | yes | — | fixed")
    receipt = capsys.readouterr().out
    dispatched = _run(mocker, ["dispatch", _REVIEW_DIR, token])
    record = json.loads(capsys.readouterr().out)

    # Assert
    assert (disposed, dispatched) == (0, 0)
    assert receipt.strip() == "Dispositions recorded: r1 (1/1)"
    assert record["reviewers"][0]["phase1"] is not None
    assert set(record["reviewers"][0]["phase2"]) == {"submitted_at", "sha256"}


def test_main_should_return_1_and_print_the_refusal_when_disposing_before_submitting(token, mocker, capsys):
    """Test an out-of-order call fails on stderr.

    Given:
        r1 has not submitted.
    When:
        main is called with `dispose`.
    Then:
        It should print the refusal on stderr and return 1.
    """
    # Act
    code = _run(mocker, ["dispose", _REVIEW_DIR, token, "r1"], "B1 | carry | no | — | x")

    # Assert
    captured = capsys.readouterr()
    assert code == 1
    assert captured.err.startswith("Refused (phase1-missing)")
    assert captured.out == ""


def test_main_should_return_2_when_the_command_is_unknown(root, mocker, capsys):
    """Test an unknown command is a usage error.

    Given:
        A command the mailbox does not know.
    When:
        main is called.
    Then:
        It should return 2 and name the command on stderr.
    """
    # Act
    code = _run(mocker, ["wait", _REVIEW_DIR])

    # Assert
    assert code == 2
    assert "unknown command wait" in capsys.readouterr().err


def test_main_should_return_1_and_write_nothing_when_the_reviewer_list_is_not_json(root, mocker, capsys):
    """Test a malformed reviewer list is a refusal, as the MCP tool's would be.

    Given:
        `{bad` on stdin.
    When:
        main is called with `register`.
    Then:
        It should return 1, print a `Refused (reviewers)` line, and leave
        no dispatch directory.
    """
    # Act
    code = _run(mocker, ["register", _REVIEW_DIR, NEXT_ROUND, str(SEEDED_RELATIVE)], "{bad")

    # Assert
    assert code == 1
    assert capsys.readouterr().err.startswith("Refused (reviewers): stdin is not a JSON reviewer list")
    assert not (SEEDED_RELATIVE.parent / "dispatch").exists()
