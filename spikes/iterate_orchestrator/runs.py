"""Launch a headless Claude Code run of a probe and archive every transcript it leaves.

    python -m spikes.iterate_orchestrator.runs <name> <cwd> <probe.md> [--server shipped|release] [--model M]
        --out DIR [--var KEY=VALUE ...] [--kill-when PATH --kill-delay SECONDS]

The probe's ``{KEY}`` placeholders are filled from ``--var`` in one pass
(``{FIXTURE}`` is always the run's working directory), and a placeholder no
value fills is an error. ``--out`` is required: the transcripts quote whole
skill payloads, so the caller chooses where they land, outside the
repository. The run is `claude -p` with
``--output-format stream-json --verbose`` and ``--strict-mcp-config``, so only
the spike's ``sdlc`` server is connected: the shipped one (``sdlc-mcp``) or the
spike-local server with the release tools. The stream lands in
``<out>/<name>.jsonl``, and the session's persisted transcripts, the main
thread's and every subagent's at every depth, are copied to ``<out>/<name>/``.
``--kill-when`` kills the session a set time after a file appears under the
working directory, to leave a round half done for the resume probe.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

from spikes.iterate_orchestrator.prompts import fill

WORKTREE = Path(__file__).resolve().parents[2]
CONFIG_DIR = Path(os.environ.get("CLAUDE_CONFIG_DIR", Path.home() / ".claude"))


def mcp_config(server: str) -> dict:
    if server == "shipped":
        args = ["run", "--project", str(WORKTREE), "sdlc-mcp"]
    else:
        args = ["run", "--project", str(WORKTREE), "python", "-m", "spikes.iterate_orchestrator.release_server"]
    return {"mcpServers": {"sdlc": {"command": "uv", "args": args, "env": {"PYTHONPATH": str(WORKTREE)}}}}


def run(
    name: str,
    cwd: Path,
    probe: Path,
    server: str,
    model: str,
    out: Path,
    variables: dict[str, str],
    kill_when: str | None = None,
    kill_delay: int = 0,
) -> Path:
    out.mkdir(parents=True, exist_ok=True)
    prompt = fill(probe.read_text(), {"FIXTURE": str(cwd.resolve()), **variables})
    config = out / f"{name}.mcp.json"
    config.write_text(json.dumps(mcp_config(server), indent=2) + "\n")
    stream = out / f"{name}.jsonl"
    env = {k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"}
    command = [
        "claude", "-p", "--output-format", "stream-json", "--verbose", "--model", model,
        "--strict-mcp-config", "--mcp-config", str(config),
        "--permission-mode", "acceptEdits",
        "--allowedTools", "Bash", "Read", "Write", "Edit", "Glob", "Grep", "Agent", "SendMessage", "ToolSearch", "mcp__sdlc",
    ]
    with stream.open("w") as handle:
        process = subprocess.Popen(
            command, stdin=subprocess.PIPE, text=True, cwd=cwd, env=env, stdout=handle, stderr=subprocess.STDOUT
        )
        process.stdin.write(prompt)
        process.stdin.close()
        if kill_when is not None:
            # Simulate a host that dies mid-round: once the marker file exists,
            # wait `kill_delay` seconds and kill the whole session.
            while process.poll() is None and not (cwd / kill_when).exists():
                time.sleep(1)
            time.sleep(kill_delay)
            if process.poll() is None:
                process.kill()
                handle.write(json.dumps({"type": "killed", "after": kill_when, "delay": kill_delay}) + "\n")
        process.wait()
    session = None
    for line in stream.read_text().splitlines():
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            continue
        if data.get("session_id"):
            session = data["session_id"]
            break
    if session:
        target = out / name
        target.mkdir(exist_ok=True)
        for path in (CONFIG_DIR / "projects").glob(f"*/{session}*"):
            if path.is_dir():
                shutil.copytree(path, target / path.name, dirs_exist_ok=True)
            else:
                shutil.copy2(path, target / path.name)
    return stream


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("name")
    parser.add_argument("cwd", type=Path)
    parser.add_argument("probe", type=Path)
    parser.add_argument("--server", choices=("shipped", "release"), default="shipped")
    parser.add_argument("--model", default="sonnet")
    parser.add_argument("--out", type=Path, required=True, help="where the stream and transcripts land: keep it outside the repository")
    parser.add_argument("--var", action="append", default=[], type=_variable, help="KEY=VALUE for a probe placeholder")
    parser.add_argument("--kill-when", help="kill the session once this path (relative to cwd) exists")
    parser.add_argument("--kill-delay", type=int, default=0, help="seconds to wait after --kill-when appears")
    args = parser.parse_args()
    variables = dict(args.var)
    print(
        run(
            args.name, args.cwd, args.probe, args.server, args.model, args.out, variables,
            kill_when=args.kill_when, kill_delay=args.kill_delay,
        )
    )


def _variable(item: str) -> tuple[str, str]:
    """Parse one ``--var``: ``KEY=VALUE``, refused as a usage error without ``=``."""
    key, sep, value = item.partition("=")
    if not sep or not key:
        raise argparse.ArgumentTypeError(f"expected KEY=VALUE, got {item!r}")
    return key, value


if __name__ == "__main__":
    main()
