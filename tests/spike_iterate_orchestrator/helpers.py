"""Fixture repositories, state files and transcripts for the spike's tests.

The release reads seeded findings through `sdlc.pr_state.render_findings`,
which serves only documents under the working directory's `.sdlc/reviews`,
so a test that releases a seeded set builds the spike's own fixture
repository and chdirs into it, as the server runs from the directory under
review. Transcripts are written in the shape Claude Code persists them:
``<session>.jsonl`` for the main thread and
``<session>/subagents/agent-<id>.jsonl`` with a ``.meta.json`` beside it.
The unit tests and the integration tests share these helpers.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from skill_text import GIT_ENV

from spikes.iterate_orchestrator import fixture

SEEDED_RELATIVE = Path(".sdlc/reviews/inventory/review-1/round-1.md")
NEXT_ROUND = ".sdlc/reviews/inventory/review-1/round-2.md"

# The seeded document's finding titles, as `transcripts.seeded_titles` reads them.
TITLES = {
    "B1": "`page` returns one name too many",
    "B2": "`average` divides by zero on an empty inventory",
    "A1": "mutable default argument shares one dict between i",
}


def git_env(mocker) -> None:
    """Isolate the fixture's git calls from the user's global and system config."""
    mocker.patch.dict(os.environ, GIT_ENV)


def make_fixture(tmp_path: Path, monkeypatch, mocker) -> Path:
    """Build the spike's fixture repository, seed its round-1 document, and chdir into it."""
    git_env(mocker)
    root = tmp_path / "fixture"
    fixture.build(root)
    fixture.seed(root)
    monkeypatch.chdir(root)
    return root


def reviewers(**routes: list[str]) -> list[dict]:
    """Return the `register` reviewer list routing each named reviewer its seeded ids."""
    return [{"reviewer": name, "role": "general-purpose", "seeded_ids": ids} for name, ids in routes.items()]


def write_state(root: Path, rounds: list[dict], **extra) -> Path:
    """Write `.sdlc/iterate/issue-#1/state.json` under ``root`` in `sdlc.iterate`'s shape."""
    path = root / ".sdlc" / "iterate" / "issue-#1" / "state.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    state = {"status": "running", "push": "never", "rounds": rounds, "to_confirm": [], "escalation": None}
    state.update(extra)
    path.write_text(json.dumps(state, indent=2))
    return path


def usage(input_tokens=0, write_5m=0, write_1h=0, read=0, output=0) -> dict:
    """Return an API usage block in the shape the transcripts record."""
    return {
        "input_tokens": input_tokens,
        "cache_creation_input_tokens": write_5m + write_1h,
        "cache_creation": {"ephemeral_5m_input_tokens": write_5m, "ephemeral_1h_input_tokens": write_1h},
        "cache_read_input_tokens": read,
        "output_tokens": output,
    }


def assistant(message_id: str, stamp: str, used: dict, content=None, **extra) -> dict:
    """Return one assistant record."""
    record = {
        "type": "assistant",
        "timestamp": stamp,
        "message": {"id": message_id, "usage": used, "content": content or []},
    }
    record.update(extra)
    return record


def user(content, stamp: str) -> dict:
    """Return one user record: a prompt string, or a list of text / tool_result parts."""
    return {"type": "user", "timestamp": stamp, "message": {"content": content}}


def queued(prompt: str, stamp: str) -> dict:
    """Return one queued-command attachment: a message delivered at a tool round."""
    return {"type": "attachment", "timestamp": stamp, "attachment": {"type": "queued_command", "prompt": prompt}}


def write_jsonl(path: Path, records: list) -> Path:
    """Write ``records`` one per line, with a malformed line the reader must skip."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(r) for r in records]
    lines.insert(1 if lines else 0, "{not json")
    path.write_text("\n".join(lines) + "\n")
    return path


def write_subagent(run: Path, agent_id: str, records: list, *, name: str | None, depth: int, parent: str | None) -> Path:
    """Write a subagent transcript and its `.meta.json` under ``run/session/subagents``."""
    directory = run / "session" / "subagents"
    write_jsonl(directory / f"agent-{agent_id}.jsonl", records)
    meta = {"spawnDepth": depth, "parentAgentId": parent}
    if name is not None:
        meta["name"] = name
    (directory / f"agent-{agent_id}.meta.json").write_text(json.dumps(meta))
    return directory / f"agent-{agent_id}.jsonl"
