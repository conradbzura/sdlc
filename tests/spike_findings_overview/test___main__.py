"""Tests for spikes.findings_overview.__main__ — the `grade` command and the dispatch.

`grade` runs with `subprocess.run` replaced, since each grader is a headless
CLI run. `build` runs end to end over a real repository, so its tests are in
`tests/integration/spike_findings_overview/test___main__.py`.
"""

from __future__ import annotations

import json
import re
import subprocess
import threading

import pytest

from spikes.findings_overview import __main__ as cli

from .helpers import document, finding, make_workspace, write_chain


@pytest.fixture
def workspace(tmp_path):
    """A repository with two commits, a two-round chain reviewed at them, and a one-round chain."""
    return make_workspace(tmp_path)


def test_grade_should_run_two_blind_graders_and_write_the_agreement(workspace, mocker):
    """Test `grade` runs two graders per issue and records their agreement.

    Given:
        The two chains, and subprocess.run replaced by graders that answer
        `correctness` for every key in their prompt.
    When:
        main is called with `grade`.
    Then:
        It should grade only issue 40's chain, twice with distinct seeds,
        and write the items, both answers and run.json with perfect
        agreement and nothing dropped.
    """
    # Arrange
    _, reviews, out = workspace
    prompts = []

    def run(command, **kwargs):
        prompts.append(kwargs["input"])
        keys = re.findall(r"^### (\S+)$", kwargs["input"], re.MULTILINE)
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(dict.fromkeys(keys, "correctness")), stderr="")

    mocker.patch.object(subprocess, "run", run)

    # Act
    cli.main(["grade", "--reviews", str(reviews), "--out", str(out)])

    # Assert
    items = json.loads((out / "items-40.json").read_text())
    run_json = json.loads((out / "run.json").read_text())
    assert [i["key"] for i in items] == ["40.1.B1", "40.1.A1", "40.1.A2"]
    assert not (out / "items-41.json").exists()
    assert (out / "answer-40-a.txt").is_file() and (out / "answer-40-b.txt").is_file()
    assert len(prompts) == 2
    assert run_json["a"] == run_json["b"] == dict.fromkeys(["40.1.B1", "40.1.A1", "40.1.A2"], "correctness")
    assert run_json["stats"]["kappa"] == 1.0
    assert run_json["dropped"] == []
    assert run_json["confusions"] == []


def test_grade_should_write_the_graders_disagreement_pairs(workspace, mocker):
    """Test `grade` records the commonest disagreements beside the statistics.

    Given:
        The two chains, and subprocess.run replaced by graders of which the
        first answers `correctness` and the second `style` for every key.
    When:
        main is called with `grade`.
    Then:
        run.json should carry the one pair, correctness against style, on
        all three keys.
    """
    # Arrange
    _, reviews, out = workspace
    lock, answered = threading.Lock(), []

    def run(command, **kwargs):
        keys = re.findall(r"^### (\S+)$", kwargs["input"], re.MULTILINE)
        with lock:
            value = "correctness" if not answered else "style"
            answered.append(value)
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(dict.fromkeys(keys, value)), stderr="")

    mocker.patch.object(subprocess, "run", run)

    # Act
    cli.main(["grade", "--reviews", str(reviews), "--out", str(out)])

    # Assert
    run_json = json.loads((out / "run.json").read_text())
    assert run_json["confusions"] == [["correctness", "style", 3]]


def test_grade_should_keep_every_answer_when_one_cannot_be_parsed(workspace, mocker):
    """Test a grader answer that is not valid JSON costs its keys, not the run.

    Given:
        The two chains, and subprocess.run replaced by graders of which one
        answers `{not json}`.
    When:
        main is called with `grade`.
    Then:
        Both answers and run.json should be written, with the bad grader's
        keys read as `missing`.
    """
    # Arrange
    _, reviews, out = workspace
    lock, answered = threading.Lock(), []

    def run(command, **kwargs):
        keys = re.findall(r"^### (\S+)$", kwargs["input"], re.MULTILINE)
        with lock:
            first = not answered
            answered.append(first)
        stdout = json.dumps(dict.fromkeys(keys, "correctness")) if first else "{not json}"
        return subprocess.CompletedProcess(command, 0, stdout=stdout, stderr="")

    mocker.patch.object(subprocess, "run", run)

    # Act
    cli.main(["grade", "--reviews", str(reviews), "--out", str(out)])

    # Assert
    run_json = json.loads((out / "run.json").read_text())
    assert (out / "answer-40-a.txt").is_file() and (out / "answer-40-b.txt").is_file()
    assert sorted(set(run_json["a"].values()) | set(run_json["b"].values())) == ["correctness", "missing"]
    assert run_json["stats"]["unanswered"] == 3


def test_grade_should_keep_the_finished_answers_when_one_grader_fails(workspace, mocker):
    """Test a grader that exits non-zero loses no other grader's answer.

    Given:
        The two chains, and subprocess.run replaced by graders of which one
        exits non-zero.
    When:
        main is called with `grade`.
    Then:
        It should raise CalledProcessError, yet the other grader's answer
        should be on disk and no run.json written.
    """
    # Arrange
    _, reviews, out = workspace
    lock, calls = threading.Lock(), []

    def run(command, **kwargs):
        keys = re.findall(r"^### (\S+)$", kwargs["input"], re.MULTILINE)
        with lock:
            first = not calls
            calls.append(first)
        if first:
            raise subprocess.CalledProcessError(1, command)
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(dict.fromkeys(keys, "correctness")), stderr="")

    mocker.patch.object(subprocess, "run", run)

    # Act & assert
    with pytest.raises(subprocess.CalledProcessError):
        cli.main(["grade", "--reviews", str(reviews), "--out", str(out)])
    assert len(calls) == 2
    assert len(list(out.glob("answer-*.txt"))) == 1
    assert not (out / "run.json").exists()


@pytest.mark.parametrize("command", ["grade", "build"])
def test_main_should_exit_with_a_message_when_no_multi_round_chain_is_found(tmp_path, capsys, command):
    """Test a reviews directory with no multi-round chain stops either command with a clear message.

    Given:
        An empty reviews directory.
    When:
        main is called with `grade` or `build`.
    Then:
        It should exit with status 2 and a message naming --reviews, and
        write nothing under --out.
    """
    # Arrange
    reviews = tmp_path / "reviews"
    reviews.mkdir()
    out = tmp_path / "out"

    # Act
    with pytest.raises(SystemExit) as exited:
        cli.main([command, "--reviews", str(reviews), "--out", str(out)])

    # Assert
    assert exited.value.code == 2
    assert "--reviews" in capsys.readouterr().err
    assert not out.exists()


def test_remeasure_should_grade_the_consolidators_natures_against_an_isolated_grader(tmp_path, mocker):
    """Test `remeasure` writes the cross-model agreement over consolidator-assigned natures.

    Given:
        A chain whose findings carry consolidator natures (`correctness`,
        `docs-drift`), and subprocess.run replaced by a grader answering
        `docs-drift` for every key.
    When:
        main is called with `remeasure --model haiku`.
    Then:
        One isolated `haiku` grader should run, and `remeasure.json` should
        hold both graders, the single `correctness` ↔ `docs-drift`
        disagreement and the displaced-problem count.
    """
    # Arrange
    reviews = tmp_path / "reviews"
    out = tmp_path / "out"
    write_chain(
        reviews,
        40,
        1,
        [
            document([finding("B1", nature="correctness")]),
            document([finding("A2", "Doc", nature="docs-drift")], closed=["- `B1` — A problem — closed: fixed"]),
        ],
    )
    commands = []

    def run(command, **kwargs):
        commands.append(command)
        keys = re.findall(r"^### (\S+)$", kwargs["input"], re.MULTILINE)
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(dict.fromkeys(keys, "docs-drift")), stderr="")

    mocker.patch.object(subprocess, "run", run)

    # Act
    cli.main(["remeasure", "--reviews", str(reviews), "--out", str(out), "--model", "haiku"])

    # Assert
    data = json.loads((out / "remeasure.json").read_text())
    assert commands == [["claude", "-p", "--bare", "--strict-mcp-config", "--model", "haiku", "--tools", ""]]
    assert data["model"] == "haiku"
    assert data["a"] == {"40.1.B1": "correctness", "40.1.A2": "docs-drift"}
    assert data["b"] == {"40.1.B1": "docs-drift", "40.1.A2": "docs-drift"}
    assert data["correctness_docs_drift"] == 1
    assert data["displaced"]["new"] == 1
    assert (out / "remeasure-40.txt").is_file()


def test_remeasure_should_exit_when_no_chain_carries_consolidator_natures(tmp_path, mocker):
    """Test the re-measure refuses a corpus it cannot measure.

    Given:
        A chain whose findings carry no Nature line.
    When:
        main is called with `remeasure`.
    Then:
        It should exit saying so, without running a grader.
    """
    # Arrange
    reviews = tmp_path / "reviews"
    write_chain(reviews, 40, 1, [document([finding("B1")]), document([finding("B1")])])
    run = mocker.patch.object(subprocess, "run")

    # Act
    with pytest.raises(SystemExit, match="no chain under --reviews carries consolidator-assigned natures"):
        cli.main(["remeasure", "--reviews", str(reviews), "--out", str(tmp_path / "out")])

    # Assert
    run.assert_not_called()
