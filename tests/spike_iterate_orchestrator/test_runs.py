"""Tests for spikes.iterate_orchestrator.runs — launching a headless probe and archiving its transcripts.

`subprocess.Popen` is replaced by a fake session that writes a stream the way
`claude -p --output-format stream-json` does, and the persisted transcripts
are written under a temporary config directory, so no Claude Code process runs.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from spikes.iterate_orchestrator import runs


class _Session:
    """A stand-in for the headless `claude -p` process."""

    def __init__(self, command, *, stdin, text, cwd, env, stdout, stderr, lines, alive=0):
        self.command, self.cwd, self.env, self.stdout = command, cwd, env, stdout
        self.stdin = _Stdin()
        self.killed = False
        self._alive = alive
        for line in lines:
            stdout.write(line + "\n")
        stdout.flush()

    def poll(self):
        if self.killed:
            return -9
        if self._alive > 0:
            self._alive -= 1
            return None
        return 0

    def kill(self):
        self.killed = True

    def wait(self):
        return 0


class _Stdin:
    def __init__(self):
        self.text, self.closed = "", False

    def write(self, text):
        self.text += text

    def close(self):
        self.closed = True


@pytest.fixture
def config_dir(tmp_path, mocker):
    """A Claude config directory holding one persisted session, `s-1`."""
    directory = tmp_path / "claude"
    project = directory / "projects" / "-tmp-fixture"
    (project / "s-1" / "subagents").mkdir(parents=True)
    (project / "s-1.jsonl").write_text('{"type": "user"}\n')
    (project / "s-1" / "subagents" / "agent-a.jsonl").write_text('{"type": "user"}\n')
    mocker.patch.object(runs, "CONFIG_DIR", directory)
    return directory


def _launch(mocker, lines, alive=0):
    sessions = []

    def popen(command, **kwargs):
        sessions.append(_Session(command, lines=lines, alive=alive, **kwargs))
        return sessions[-1]

    mocker.patch.object(subprocess, "Popen", popen)
    mocker.patch.object(runs.time, "sleep")
    return sessions


@pytest.mark.parametrize(
    ("server", "tail"),
    [("shipped", ["sdlc-mcp"]), ("release", ["python", "-m", "spikes.iterate_orchestrator.release_server"])],
)
def test_mcp_config_should_launch_the_named_server_from_the_worktree(server, tail):
    """Test the run's only MCP server is the shipped one or the spike's.

    Given:
        `shipped` or `release`.
    When:
        mcp_config is called.
    Then:
        It should run that entry point with `uv run --project <worktree>`
        and the worktree on PYTHONPATH.
    """
    # Act
    config = runs.mcp_config(server)

    # Assert
    entry = config["mcpServers"]["sdlc"]
    assert entry["command"] == "uv"
    assert entry["args"] == ["run", "--project", str(runs.WORKTREE), *tail]
    assert entry["env"] == {"PYTHONPATH": str(runs.WORKTREE)}


def test_run_should_send_the_filled_probe_and_archive_the_sessions_transcripts(tmp_path, config_dir, mocker):
    """Test one headless run end to end with the process replaced.

    Given:
        A probe with `{FIXTURE}` and `{ROUND}` placeholders, VIRTUAL_ENV set,
        and a session that streams its id `s-1`.
    When:
        run is called with `--var ROUND=2`.
    Then:
        It should send the filled probe on stdin, run strict-MCP headless
        Claude Code in the fixture without VIRTUAL_ENV, write the stream
        and the MCP config, and copy the session's transcripts.
    """
    # Arrange
    probe = tmp_path / "probe.md"
    probe.write_text("Work in {FIXTURE} on round {ROUND}.")
    cwd = tmp_path / "fixture"
    cwd.mkdir()
    out = tmp_path / "out"
    mocker.patch.dict(os.environ, {"VIRTUAL_ENV": "/elsewhere/.venv"})
    sessions = _launch(mocker, ["not json", json.dumps({"type": "system", "session_id": "s-1"})])

    # Act
    stream = runs.run("probe-1", cwd, probe, "release", "sonnet", out, {"ROUND": "2"})

    # Assert
    (session,) = sessions
    assert session.stdin.text == f"Work in {cwd.resolve()} on round 2."
    assert session.stdin.closed
    assert session.cwd == cwd
    assert "VIRTUAL_ENV" not in session.env
    command = session.command
    assert command[:2] == ["claude", "-p"]
    assert "--strict-mcp-config" in command
    assert command[command.index("--mcp-config") + 1] == str(out / "probe-1.mcp.json")
    assert command[command.index("--model") + 1] == "sonnet"
    assert json.loads((out / "probe-1.mcp.json").read_text()) == runs.mcp_config("release")
    assert stream == out / "probe-1.jsonl"
    assert (out / "probe-1" / "s-1.jsonl").exists()
    assert (out / "probe-1" / "s-1" / "subagents" / "agent-a.jsonl").exists()


def test_run_should_kill_the_session_once_the_marker_appears(tmp_path, config_dir, mocker):
    """Test the resume probe's mid-round kill.

    Given:
        A session still running when the marker file exists.
    When:
        run is called with `kill_when` and a delay.
    Then:
        It should kill the process after the delay and append a `killed`
        record to the stream.
    """
    # Arrange
    probe = tmp_path / "probe.md"
    probe.write_text("go")
    cwd = tmp_path / "fixture"
    (cwd / ".sdlc").mkdir(parents=True)
    (cwd / ".sdlc" / "marker").write_text("")
    sessions = _launch(mocker, [json.dumps({"session_id": "s-1"})], alive=5)

    # Act
    stream = runs.run("killed", cwd, probe, "shipped", "sonnet", tmp_path / "out", {}, kill_when=".sdlc/marker", kill_delay=30)

    # Assert
    assert sessions[0].killed
    runs.time.sleep.assert_called_with(30)
    assert json.loads(stream.read_text().splitlines()[-1]) == {"type": "killed", "after": ".sdlc/marker", "delay": 30}


def test_run_should_archive_nothing_when_the_stream_has_no_session_id(tmp_path, config_dir, mocker):
    """Test a run that never started a session.

    Given:
        A stream with no session id.
    When:
        run is called.
    Then:
        It should write the stream and create no transcript directory.
    """
    # Arrange
    probe = tmp_path / "probe.md"
    probe.write_text("go")
    _launch(mocker, ["error: not logged in"])

    # Act
    stream = runs.run("empty", tmp_path, probe, "shipped", "sonnet", tmp_path / "out", {})

    # Assert
    assert stream.read_text() == "error: not logged in\n"
    assert not (tmp_path / "out" / "empty").exists()


def test_run_should_insert_a_var_value_carrying_another_placeholder_verbatim(tmp_path, config_dir, mocker):
    """Test the probe's placeholders are filled in one pass.

    Given:
        A probe with `{A}` and `{B}`, and `--var A={B}!`.
    When:
        run is called.
    Then:
        The probe sent on stdin should carry A's value verbatim, its `{B}`
        not replaced by B's value.
    """
    # Arrange
    probe = tmp_path / "probe.md"
    probe.write_text("{A} and {B}")
    cwd = tmp_path / "fixture"
    cwd.mkdir()
    sessions = _launch(mocker, [json.dumps({"type": "system", "session_id": "s-1"})])

    # Act
    runs.run("probe-1", cwd, probe, "shipped", "sonnet", tmp_path / "out", {"A": "{B}!", "B": "b"})

    # Assert
    assert sessions[0].stdin.text == "{B}! and b"


def test_run_should_refuse_a_probe_placeholder_no_value_fills(tmp_path, config_dir, mocker):
    """Test an unfilled placeholder stops the run before launching it.

    Given:
        A probe with a `{PY}` placeholder and no `--var PY`.
    When:
        run is called.
    Then:
        It should raise ValueError naming PY, and launch no session.
    """
    # Arrange
    probe = tmp_path / "probe.md"
    probe.write_text("Run {PY} in {FIXTURE}.")
    cwd = tmp_path / "fixture"
    cwd.mkdir()
    sessions = _launch(mocker, [])

    # Act & assert
    with pytest.raises(ValueError, match="PY"):
        runs.run("probe-1", cwd, probe, "shipped", "sonnet", tmp_path / "out", {})
    assert sessions == []


def test_main_should_exit_with_a_usage_error_without_out(tmp_path, config_dir, mocker, capsys):
    """Test the caller must choose where whole-payload transcripts land.

    Given:
        A command line without `--out`.
    When:
        main is called.
    Then:
        It should exit with argparse's usage error naming `--out`, and
        launch no session.
    """
    # Arrange
    sessions = _launch(mocker, [])
    mocker.patch.object(sys, "argv", ["runs", "probe-1", str(tmp_path), str(tmp_path / "probe.md")])

    # Act & assert
    with pytest.raises(SystemExit) as exited:
        runs.main()
    assert exited.value.code == 2
    assert "--out" in capsys.readouterr().err
    assert sessions == []


@pytest.mark.parametrize("var", ["NOEQUALS", "=value"], ids=["no-equals", "no-key"])
def test_main_should_exit_with_a_usage_error_on_a_var_that_is_not_key_value(tmp_path, config_dir, mocker, capsys, var):
    """Test a malformed `--var` is a usage error, not a traceback.

    Given:
        A command line whose `--var` has no `=` or no key.
    When:
        main is called.
    Then:
        It should exit with code 2 naming `--var`, and launch no session.
    """
    # Arrange
    sessions = _launch(mocker, [])
    argv = ["runs", "probe-1", str(tmp_path), str(tmp_path / "probe.md"), "--out", str(tmp_path / "out"), "--var", var]
    mocker.patch.object(sys, "argv", argv)

    # Act & assert
    with pytest.raises(SystemExit) as exited:
        runs.main()
    assert exited.value.code == 2
    assert "--var" in capsys.readouterr().err
    assert sessions == []


def test_main_should_pass_each_var_as_a_key_value_pair(tmp_path, config_dir, mocker, capsys):
    """Test `--var` splits at the first `=` only.

    Given:
        A probe with `{A}` and `{B}`, and two `--var` items, the second
        value itself containing `=`.
    When:
        main is called.
    Then:
        The session should receive the probe with both values filled, the
        second intact, and main should print the stream's path.
    """
    # Arrange
    probe = tmp_path / "probe.md"
    probe.write_text("{A} and {B}")
    cwd = tmp_path / "fixture"
    cwd.mkdir()
    out = tmp_path / "out"
    sessions = _launch(mocker, [json.dumps({"type": "system", "session_id": "s-1"})])
    argv = ["runs", "probe-1", str(cwd), str(probe), "--out", str(out)]
    mocker.patch.object(sys, "argv", [*argv, "--var", "A=1", "--var", "B=x=y"])

    # Act
    runs.main()

    # Assert
    (session,) = sessions
    assert session.stdin.text == "1 and x=y"
    assert session.command[:2] == ["claude", "-p"]
    assert capsys.readouterr().out == f"{out / 'probe-1.jsonl'}\n"
