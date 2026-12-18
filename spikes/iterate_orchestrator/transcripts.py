"""Read a headless run's persisted transcripts: who received what, when, and at what cost.

    python -m spikes.iterate_orchestrator.transcripts timeline <run dir> [--marker TEXT ...]
    python -m spikes.iterate_orchestrator.transcripts cost <run dir> [<run dir> ...]
    python -m spikes.iterate_orchestrator.transcripts rounds <run dir> [<run dir> ...]
    python -m spikes.iterate_orchestrator.transcripts blindness <run dir> --seeded <round document> ...

A run directory is what ``runs.py`` archives: ``<session>.jsonl`` (the main
thread) and ``<session>/subagents/agent-<id>.jsonl`` with ``.meta.json``
(every subagent at every depth, with its name, depth and parent).

``timeline`` prints, per agent, every input it received (prompt, agent
messages, tool results, and task notifications queued at a tool round) in
order, flagging the first one that contains any
``--marker``: the blindness evidence, since a seeded finding's title appearing
first in the second input, or in the reply to the phase-1 submission, is
exactly what phase-1 blindness means.

``cost`` sums the API requests of each agent, deduplicated by message id,
with the weights of auto-optimize's ``autoopt.py tokens``, relative to one
uncached input token: input 1, cache write 1.25 (5-minute) or 2 (1-hour),
cache read 0.1, output 5. It also reports the main thread's peak context
(input + cache read + cache write of its largest request) and its cache
rebuilds: requests after its first that read less than half of the previous
request's context from the cache, which is what a context whose cached
prefix expired, or was compacted, pays. (A request whose write is large
because a big tool result was just appended is not a rebuild: its prefix is
still read from the cache.) It also reports the run's list cost in USD and
its wall-clock duration, from the ``result`` event of the run's stream
(``<run dir>.jsonl`` beside the run directory, as ``runs.py`` writes it), or
``null`` for a stream that has none (a killed run).

``blindness`` takes the seeded round documents' finding titles as markers
and reports, per subagent, whether its spawn prompt carried any and which
input first did: for a reviewer, the phase-2 message (or the reply to its
phase-1 submission) is the right answer. It fails, rather than report a
clean result it did not measure, when no document is named or a named one
has no finding titles.

``rounds`` charges each request to the round whose `sdlc_iterate_round`
result follows it (the last bucket is what ran after the final round tool
call: the relay and the closing report), and reports the main thread's peak
context within each bucket.
"""

from __future__ import annotations

import argparse
import json
from dataclasses import dataclass, field
from pathlib import Path

from sdlc import pr_state

WEIGHTS = {"input": 1.0, "write_5m": 1.25, "write_1h": 2.0, "read": 0.1, "output": 5.0}


@dataclass
class Agent:
    name: str
    depth: int
    path: Path
    parent: str | None = None
    requests: dict[str, dict] = field(default_factory=dict)
    stamps: dict[str, str] = field(default_factory=dict)


def agents(run: Path) -> list[Agent]:
    mains = sorted(p for p in run.glob("*.jsonl"))
    found = [Agent("main", 0, p) for p in mains]
    for meta in sorted(run.glob("*/subagents/*.meta.json")):
        data = json.loads(meta.read_text())
        transcript = meta.with_name(meta.name.replace(".meta.json", ".jsonl"))
        found.append(
            Agent(
                data.get("name") or meta.name.removesuffix(".meta.json"),
                data.get("spawnDepth", 1),
                transcript,
                data.get("parentAgentId"),
            )
        )
    for agent in found:
        for data in _lines(agent.path):
            if data.get("type") == "assistant" and agent.depth == 0 and data.get("isSidechain"):
                continue
            message = data.get("message") or {}
            if data.get("type") == "assistant" and message.get("usage") and message.get("id"):
                agent.requests[message["id"]] = message["usage"]
                agent.stamps.setdefault(message["id"], data.get("timestamp", ""))
    return found


def timeline(run: Path, markers: list[str]) -> str:
    out = []
    for agent in agents(run):
        out.append(f"== {agent.name} (depth {agent.depth}) {agent.path.name}")
        first = None
        for n, (stamp, kind, text) in enumerate(_inputs(agent.path), 1):
            hit = [m for m in markers if m in text]
            if hit and first is None:
                first = n
            flag = f"  <-- first seeded text ({', '.join(hit)})" if hit and first == n else ""
            preview = " ".join(text.split())[:160]
            out.append(f"  {n:>3} {stamp} {kind:<11} {preview}{flag}")
        out.append(f"  first input carrying a marker: {first if first is not None else 'none'}")
    return "\n".join(out)


def weigh(usage: dict) -> dict:
    creation = usage.get("cache_creation") or {}
    write_1h = creation.get("ephemeral_1h_input_tokens", 0)
    write_5m = creation.get("ephemeral_5m_input_tokens", usage.get("cache_creation_input_tokens", 0) - write_1h)
    row = {
        "input": usage.get("input_tokens", 0),
        "write_5m": write_5m,
        "write_1h": write_1h,
        "read": usage.get("cache_read_input_tokens", 0),
        "output": usage.get("output_tokens", 0),
    }
    row["weighted"] = sum(WEIGHTS[k] * row[k] for k in WEIGHTS)
    row["context"] = row["input"] + row["write_5m"] + row["write_1h"] + row["read"]
    return row


def cost(run: Path) -> dict:
    report = {"run": run.name, "agents": []}
    total = 0.0
    for agent in agents(run):
        rows = [weigh(u) for u in agent.requests.values()]
        weighted = sum(r["weighted"] for r in rows)
        total += weighted
        entry = {
            "name": agent.name,
            "depth": agent.depth,
            "requests": len(rows),
            "weighted": round(weighted),
            "peak_context": max((r["context"] for r in rows), default=0),
            "cache_written": sum(r["write_5m"] + r["write_1h"] for r in rows),
            "rebuilds": sum(1 for before, r in zip(rows, rows[1:]) if r["read"] < before["context"] / 2),
        }
        report["agents"].append(entry)
    report["weighted_total"] = round(total)
    main = [a for a in report["agents"] if a["depth"] == 0]
    report["main_peak_context"] = max((a["peak_context"] for a in main), default=0)
    report["main_rebuilds"] = sum(a["rebuilds"] for a in main)
    report["main_weighted"] = sum(a["weighted"] for a in main)
    result = _result(run)
    report["usd"] = result.get("total_cost_usd")
    report["duration_ms"] = result.get("duration_ms")
    return report


def round_boundaries(found: list[Agent]) -> list[str]:
    """Timestamps of every `sdlc_iterate_round` result, across all agents, in order."""
    stamps: dict[str, str] = {}
    for agent in found:
        calls = set()
        for data in _lines(agent.path):
            for part in (data.get("message") or {}).get("content") or []:
                if not isinstance(part, dict):
                    continue
                if part.get("type") == "tool_use" and part.get("name", "").endswith("sdlc_iterate_round"):
                    calls.add(part["id"])
                elif part.get("type") == "tool_result" and part.get("tool_use_id") in calls:
                    stamps.setdefault(part["tool_use_id"], data.get("timestamp", ""))
    return sorted(stamps.values())


def per_round(run: Path) -> dict:
    """Weighted tokens per round, and the main thread's peak context in each.

    Each request is charged to the round whose `sdlc_iterate_round` result
    follows it; ``main_peak_context`` is the largest context of a main-thread
    request in that bucket (0 when the main thread made none).
    """
    found = agents(run)
    bounds = round_boundaries(found)
    rounds = [{"main": 0.0, "other": 0.0, "peak": 0} for _ in range(len(bounds) + 1)]
    for agent in found:
        for key, usage in agent.requests.items():
            index = sum(1 for b in bounds if b < agent.stamps.get(key, ""))
            row = weigh(usage)
            rounds[index]["main" if agent.depth == 0 else "other"] += row["weighted"]
            if agent.depth == 0:
                rounds[index]["peak"] = max(rounds[index]["peak"], row["context"])
    return {
        "run": run.name,
        "rounds": [
            {
                "main": round(r["main"]),
                "subagents": round(r["other"]),
                "total": round(r["main"] + r["other"]),
                "main_peak_context": r["peak"],
            }
            for r in rounds
        ],
    }


def seeded_titles(documents: list[Path]) -> set[str]:
    """The finding titles of the given round documents, read by `pr_state`, truncated to 50 characters.

    Raises `ValueError` naming a document that yields no title: a blindness
    report built on no markers would read as clean without having looked.
    """
    titles = set()
    for document in documents:
        found = {finding.title[:50] for finding in pr_state.parse_review_document(document, 0, 0).findings}
        if not found:
            raise ValueError(f"{document}: no finding titles to search for")
        titles |= found
    return titles


def blindness(run: Path, documents: list[Path]) -> str:
    """For each subagent: does its spawn prompt carry any seeded title, and which input first does.

    Raises `ValueError` when no seeded document is named, or one yields no
    title, since there would then be nothing to measure.
    """
    if not documents:
        raise ValueError("blindness needs at least one seeded round document (--seeded)")
    titles = seeded_titles(documents)
    out = [f"{run.name}: {len(titles)} seeded titles"]
    for agent in agents(run):
        if agent.depth == 0:
            continue
        rows = list(_inputs(agent.path))
        hits = [(n, kind) for n, (_, kind, text) in enumerate(rows, 1) if any(t in text for t in titles)]
        prompt = bool(rows) and any(t in rows[0][2] for t in titles)
        first = f"input {hits[0][0]} ({hits[0][1]})" if hits else "never"
        out.append(f"  {agent.name} (depth {agent.depth}): spawn prompt carries a seeded title: {prompt}; first seen: {first}")
    return "\n".join(out)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("timeline", "cost", "rounds", "blindness"))
    parser.add_argument("runs", nargs="+", type=Path)
    parser.add_argument("--marker", action="append", default=[])
    parser.add_argument("--seeded", action="append", default=[], type=Path, help="seeded round documents (blindness)")
    args = parser.parse_args()
    for run in args.runs:
        if args.command == "timeline":
            print(timeline(run, args.marker))
        elif args.command == "blindness":
            try:
                print(blindness(run, args.seeded))
            except ValueError as exc:
                parser.error(str(exc))
        elif args.command == "rounds":
            print(json.dumps(per_round(run), indent=2))
        else:
            print(json.dumps(cost(run), indent=2))


def _lines(path: Path):
    for line in path.read_text().splitlines():
        try:
            yield json.loads(line)
        except json.JSONDecodeError:
            continue


def _inputs(path: Path):
    for data in _lines(path):
        attachment = data.get("attachment") or {}
        if data.get("type") == "attachment" and attachment.get("type") == "queued_command":
            # A task notification or agent message delivered at a tool round.
            yield data.get("timestamp", ""), "queued", str(attachment.get("prompt", ""))
            continue
        if data.get("type") != "user":
            continue
        content = data["message"]["content"]
        stamp = data.get("timestamp", "")
        if isinstance(content, str):
            yield stamp, "prompt", content
            continue
        for part in content:
            if part.get("type") == "text":
                yield stamp, "text", part["text"]
            elif part.get("type") == "tool_result":
                body = part.get("content")
                if isinstance(body, list):
                    body = "\n".join(x.get("text", "") for x in body if isinstance(x, dict))
                yield stamp, "tool_result", str(body)


def _result(run: Path) -> dict:
    """The ``result`` event of the run's stream, ``<run dir>.jsonl``, or ``{}`` when there is none."""
    stream = run.parent / f"{run.name}.jsonl"
    if not stream.exists():
        return {}
    for data in _lines(stream):
        if data.get("type") == "result":
            return data
    return {}


if __name__ == "__main__":
    main()
