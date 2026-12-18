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

from .helpers import make_workspace


@pytest.fixture
def workspace(tmp_path):
    """A repository with two commits, a two-round chain reviewed at them, and a one-round chain."""
    return make_workspace(tmp_path)


def test_grade_should_run_two_blind_graders_and_write_the_agreement(workspace, monkeypatch):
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

    monkeypatch.setattr(subprocess, "run", run)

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


def test_grade_should_write_the_graders_disagreement_pairs(workspace, monkeypatch):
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

    monkeypatch.setattr(subprocess, "run", run)

    # Act
    cli.main(["grade", "--reviews", str(reviews), "--out", str(out)])

    # Assert
    run_json = json.loads((out / "run.json").read_text())
    assert run_json["confusions"] == [["correctness", "style", 3]]


def test_grade_should_keep_every_answer_when_one_cannot_be_parsed(workspace, monkeypatch):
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

    monkeypatch.setattr(subprocess, "run", run)

    # Act
    cli.main(["grade", "--reviews", str(reviews), "--out", str(out)])

    # Assert
    run_json = json.loads((out / "run.json").read_text())
    assert (out / "answer-40-a.txt").is_file() and (out / "answer-40-b.txt").is_file()
    assert sorted(set(run_json["a"].values()) | set(run_json["b"].values())) == ["correctness", "missing"]
    assert run_json["stats"]["unanswered"] == 3


def test_grade_should_keep_the_finished_answers_when_one_grader_fails(workspace, monkeypatch):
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

    monkeypatch.setattr(subprocess, "run", run)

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
