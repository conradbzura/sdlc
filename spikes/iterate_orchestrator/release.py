"""Server-mediated release of a reviewer's seeded set (spike prototype, #56 question 8).

Phase-1 blindness today rests on the dispatcher: the reviewer is spawned with a
brief that carries no seeded text, and the seeded set arrives later in a second
message (`SendMessage`). This module moves that ordering into the server. A
round is registered with each reviewer's id and the seeded ids routed to it;
the reviewer is briefed with its id and the round token only. When its blind
review is done it submits its phase-1 findings, the server records them (text,
SHA-256 and timestamp) and only then returns its seeded subset and the phase-2
instructions. Its dispositions are refused until that record exists.

What the server enforces is the order of the two calls and the record of when
each landed, not that a review happened first: any non-empty submission
unlocks the release, and anything holding the token and a reviewer id can
submit.

Everything is kept on disk beside the round document, under
``review-<#>/dispatch/<token>/``, so the record survives context compaction,
a dead orchestrator and a server restart, and a consolidator can read the
dispatch record instead of being handed it. Each record is written once and
atomically: it is complete or absent, never truncated.

Nothing here is wired into ``src/sdlc``; ``release_server.py`` registers these
operations as tools on the shipped server, in-process.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
from datetime import UTC, datetime
from pathlib import Path

from sdlc import pr_state

SKILL = Path(__file__).resolve().parents[2] / "src" / "sdlc" / "skills" / "review.md"
DISPOSE_TOOL = "`sdlc_review_dispose(token, reviewer, dispositions)`"
SUBMIT_TOOL = "`sdlc_review_submit`"
DISPOSITIONS = ("close", "reject", "carry", "reopen")
_PHASE2_START = "The phase-2 message to each reviewer:"
_REVIEWER_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
# One line of the five-field disposition block: an id, then `|`, then the
# disposition word, ignoring bullets, backticks and other leading punctuation.
_DISPOSITION_LINE = re.compile(r"^\W*([A-Z]\d+)\W*\|\s*([^|\s]*)")


def is_round_document(path: str | Path) -> bool:
    """Return whether ``path`` names a round document of the working directory's reviews.

    A round document is ``.sdlc/reviews/<target>/review-<#>/round-<k>.md``,
    read with `sdlc.pr_state.iteration_of`; the file need not exist yet.
    """
    resolved = Path(path).resolve()
    return (
        pr_state.iteration_of(resolved) is not None
        and len(resolved.parents) > 2
        and resolved.parents[2] == Path(".sdlc/reviews").resolve()
    )


class Refused(Exception):
    """A release call made out of order or with arguments the record contradicts."""


class Registry:
    """The dispatch record of review rounds, rooted at a review's ``review-<#>/`` directory."""

    def __init__(self, review_dir: Path):
        self.review_dir = Path(review_dir)

    def register(
        self,
        document: str,
        seeded_document: str | None,
        reviewers: list[dict],
    ) -> str:
        """Register a round and return its token.

        ``reviewers`` is ``[{reviewer, role, seeded_ids}]``: a non-empty list
        whose every entry names a reviewer and a string role, with
        ``seeded_ids`` absent or a list of distinct strings (a repeated id
        would count twice in a disposition's ``(n/n)``). A reviewer id becomes a
        file name, so it must match ``[A-Za-z0-9][A-Za-z0-9._-]*``. The seeded
        document must exist as a round document (`is_round_document`) of the
        working directory's ``.sdlc/reviews``, the only place the release can
        serve it from, and every seeded id must exist in it; a fresh round (no seeded
        document) routes none. Everything is validated before anything is
        written, so a refused registration leaves nothing on disk.
        """
        if not reviewers:
            raise Refused("Refused (reviewers): a round needs at least one reviewer")
        incomplete = [n for n, r in enumerate(reviewers) if not isinstance(r, dict) or "reviewer" not in r or "role" not in r]
        if incomplete:
            raise Refused(
                f"Refused (reviewers): every entry needs a `reviewer` and a `role`; entries {', '.join(map(str, incomplete))} lack one"
            )
        malformed = [
            n
            for n, r in enumerate(reviewers)
            if not isinstance(r["role"], str)
            or (
                "seeded_ids" in r
                and (
                    not isinstance(r["seeded_ids"], list)
                    or not all(isinstance(i, str) for i in r["seeded_ids"])
                    or len(set(r["seeded_ids"])) != len(r["seeded_ids"])
                )
            )
        ]
        if malformed:
            raise Refused(
                "Refused (reviewers): `role` must be a string and `seeded_ids`, when given, a list of distinct "
                f"strings; entries {', '.join(map(str, malformed))} are not"
            )
        names = [r["reviewer"] for r in reviewers]
        bad = [name for name in names if not isinstance(name, str) or not _REVIEWER_ID.fullmatch(name)]
        if bad:
            raise Refused(
                f"Refused (reviewers): reviewer ids must match {_REVIEWER_ID.pattern}: {', '.join(map(repr, bad))}"
            )
        if len(set(names)) != len(names):
            raise Refused("Refused (reviewers): reviewer ids must be unique")
        if seeded_document is None:
            if any(r.get("seeded_ids") for r in reviewers):
                raise Refused("Refused (seeded_ids): a fresh round routes no seeded ids")
        else:
            seeded = Path(seeded_document)
            if not seeded.is_file() or not is_round_document(seeded):
                raise Refused(
                    f"Refused (seeded_document): {seeded_document} is not a round document "
                    ".sdlc/reviews/<target>/review-<#>/round-<k>.md of the working directory"
                )
            parsed = pr_state.parse_review_document(seeded_document, 0, 0)
            known = {finding.id for finding in parsed.findings}
            unknown = sorted({i for r in reviewers for i in r.get("seeded_ids", [])} - known)
            if unknown:
                raise Refused(f"Refused (seeded_ids): not in {seeded_document}: {', '.join(unknown)}")
        token = secrets.token_hex(8)
        path = self.review_dir / "dispatch" / token
        path.mkdir(parents=True)
        record = {
            "token": token,
            "document": document,
            "seeded_document": seeded_document,
            "registered_at": _now(),
            "reviewers": [
                {"reviewer": r["reviewer"], "role": r["role"], "seeded_ids": list(r.get("seeded_ids", []))}
                for r in reviewers
            ],
        }
        _write_once(path / "round.json", record)
        return token

    def submit(self, token: str, reviewer: str, findings: str, dispose_with: str = DISPOSE_TOOL) -> str:
        """Record a reviewer's phase-1 findings, then release its seeded subset.

        Phase 1 is recorded once, so the hash a consolidator reads is the one
        the seeded set was released against. A retry with the same findings
        (the reply was lost, or compacted away) returns the same release; a
        submission with different findings is refused. The release is built
        before the record is written, so a failure to build it leaves no
        record behind. ``dispose_with`` names the next call in the reply: the
        MCP tool, or the mailbox command for a reviewer without the server.
        """
        path = self._round_dir(token)
        record = self._round(token)
        entry = self._reviewer(record, reviewer)
        if not findings.strip():
            raise Refused("Refused (findings): an empty submission; submit `none` when phase 1 found nothing")
        target = path / f"{reviewer}.phase1.json"
        if target.exists():
            stamp = json.loads(target.read_text())
            if stamp["sha256"] != _sha(findings):
                raise Refused(
                    f"Refused (phase1-recorded): {reviewer}'s phase-1 findings are already on record "
                    f"(sha256:{stamp['sha256'][:16]}); a different submission is not accepted"
                )
            return self._release(record, entry, stamp, dispose_with)
        stamp = {"submitted_at": _now(), "sha256": _sha(findings), "findings": findings}
        reply = self._release(record, entry, stamp, dispose_with)
        try:
            _write_once(target, stamp)
        except FileExistsError:
            return self.submit(token, reviewer, findings, dispose_with)
        return reply

    def dispose(self, token: str, reviewer: str, dispositions: str, submit_with: str = SUBMIT_TOOL) -> str:
        """Record a reviewer's dispositions; refused until its phase 1 is on record.

        Only lines of the disposition block's shape count (an id, `|`, a
        disposition word), so bullets, backticks and fences are tolerated and
        an evidence line quoting a pipe adds no id. A block that is empty,
        carries a disposition word other than close, reject, carry or reopen,
        names an id twice, names an id not routed to this reviewer (a
        ``reopen`` of an id in the seeded document's `Rejected in earlier
        passes` ledger excepted: ledger ids are not routed), or lacks a line
        for a routed id is refused without being recorded, so the reviewer can
        correct it: the record holds exactly one disposition per routed id, or
        is absent. ``submit_with`` names the phase-1 call in the refusal.
        """
        path = self._round_dir(token)
        record = self._round(token)
        entry = self._reviewer(record, reviewer)
        if not (path / f"{reviewer}.phase1.json").exists():
            raise Refused(
                f"Refused (phase1-missing): {reviewer} has no phase-1 findings on record. "
                f"Finish your own review and call {submit_with} first."
            )
        target = path / f"{reviewer}.phase2.json"
        if target.exists():
            raise Refused(f"Refused (phase2-recorded): {reviewer}'s dispositions are already on record")
        lines = [m.groups() for m in map(_DISPOSITION_LINE.match, dispositions.splitlines()) if m]
        if not lines:
            raise Refused("Refused (dispositions): no disposition line (`<id> | <disposition> | …`); nothing was recorded")
        invalid = [f"{fid} {word!r}" for fid, word in lines if word not in DISPOSITIONS]
        if invalid:
            raise Refused(
                f"Refused (dispositions): not one of {', '.join(DISPOSITIONS)}: {', '.join(invalid)}; nothing was recorded"
            )
        ids = [fid for fid, _ in lines]
        duplicated = sorted({fid for fid in ids if ids.count(fid) > 1})
        reopenable = _rejected_ids(record["seeded_document"])
        unrouted = sorted(
            {
                fid
                for fid, word in lines
                if fid not in entry["seeded_ids"] and not (word == "reopen" and fid in reopenable)
            }
        )
        if duplicated or unrouted:
            problems = []
            if duplicated:
                problems.append(f"more than one line for {', '.join(duplicated)}")
            if unrouted:
                problems.append(f"not routed to {reviewer}: {', '.join(unrouted)}")
            raise Refused(
                f"Refused (dispositions): {'; '.join(problems)}; nothing was recorded. "
                "Resubmit the whole block, one line per seeded finding."
            )
        missing = sorted(set(entry["seeded_ids"]) - set(ids))
        if missing:
            raise Refused(
                f"Refused (missing): no line for {', '.join(missing)}; nothing was recorded. "
                "Resubmit the whole block, one line per seeded finding."
            )
        stamp = {"submitted_at": _now(), "sha256": _sha(dispositions), "dispositions": dispositions}
        try:
            _write_once(target, stamp)
        except FileExistsError:
            raise Refused(f"Refused (phase2-recorded): {reviewer}'s dispositions are already on record") from None
        count = len(entry["seeded_ids"])
        return f"Dispositions recorded: {reviewer} ({count}/{count})"

    def dispatch(self, token: str) -> dict:
        """Return the dispatch record a consolidator reads: who was sent what, and when each phase landed.

        Until every registered reviewer's phase 1 is on record the record
        carries ids, routes and stamps only: no phase text and no seeded
        document path, so a reviewer still in phase 1 cannot read a sibling's
        findings or the prior round through it. ``phase1_complete`` says
        which form was returned.
        """
        path = self._round_dir(token)
        record = self._round(token)
        complete = all((path / f"{e['reviewer']}.phase1.json").exists() for e in record["reviewers"])
        record["phase1_complete"] = complete
        if not complete:
            record.pop("seeded_document")
        for entry in record["reviewers"]:
            for phase in ("phase1", "phase2"):
                file = path / f"{entry['reviewer']}.{phase}.json"
                if file.exists():
                    data = json.loads(file.read_text())
                    entry[phase] = {k: v for k, v in data.items() if k in ("submitted_at", "sha256")}
                    if complete:
                        entry[f"{phase}_text"] = data.get("findings") or data.get("dispositions")
                else:
                    entry[phase] = None
        return record

    def _round_dir(self, token: str) -> Path:
        if not re.fullmatch(r"[0-9a-f]{16}", token):
            raise Refused(f"Refused (token): {token!r} is not a round token")
        path = self.review_dir / "dispatch" / token
        if not (path / "round.json").exists():
            raise Refused(f"Refused (token): no round is registered under {token}")
        return path

    def _round(self, token: str) -> dict:
        return json.loads((self._round_dir(token) / "round.json").read_text())

    def _reviewer(self, record: dict, reviewer: str) -> dict:
        for entry in record["reviewers"]:
            if entry["reviewer"] == reviewer:
                return entry
        raise Refused(f"Refused (reviewer): {reviewer!r} is not registered in round {record['token']}")

    def _release(self, record: dict, entry: dict, stamp: dict, dispose_with: str) -> str:
        reviewer = entry["reviewer"]
        receipt = f"Phase 1 recorded: {reviewer} sha256:{stamp['sha256'][:16]} at {stamp['submitted_at']}"
        if record["seeded_document"] is None or not entry["seeded_ids"]:
            return f"{receipt}\nNo seeded findings are routed to you. Your review is complete; return your phase-1 findings."
        bodies = pr_state.render_findings(record["seeded_document"], entry["seeded_ids"])
        message = phase2_message()
        message = message.replace("`<the findings routed to this reviewer, as sdlc_review_findings returned them>`", "the findings under **Seeded findings** below")
        message = message.replace(
            "`<the Rejected in earlier passes ledger, read from the Seeded document file>`", "the ledger under **Rejected in earlier passes** below"
        )
        return (
            f"{receipt}\n\n{message}\n\n"
            f"Submit the disposition block with {dispose_with} before you reply.\n\n"
            f"## Seeded findings\n\n{bodies}\n\n"
            f"## Rejected in earlier passes\n\n{rejected_ledger(Path(record['seeded_document']))}\n"
        )


def phase2_message(skill: Path | None = None) -> str:
    """Return the review skill's phase-2 message block, unquoted.

    The text is read from the shipped skill (`SKILL`, looked up at call time,
    when ``skill`` is not given) rather than copied, so the prototype releases
    exactly what a `SendMessage` dispatcher would send.
    """
    lines = (skill or SKILL).read_text().splitlines()
    start = lines.index(_PHASE2_START) + 1
    block = []
    for line in lines[start:]:
        if not line.strip() and block:
            break
        if line.startswith(">"):
            block.append(line[2:] if line.startswith("> ") else line[1:])
    return "\n".join(block)


def rejected_ledger(document: Path) -> str:
    """Return the seeded document's `Rejected in earlier passes` section, or `none`."""
    text = document.read_text()
    # Parallels `pr_state._REJECTED_SECTION`, which yields the ledger's ids; the release needs its raw text.
    match = re.search(r"^## Rejected in earlier passes\b.*?(?=^## |\Z)", text, re.M | re.S)
    if not match:
        return "none"
    body = match.group(0).split("\n", 1)[1].strip()
    return body or "none"


def _rejected_ids(seeded_document: str | None) -> set[str]:
    """The ids in the seeded document's `Rejected in earlier passes` ledger: the ones a ``reopen`` may name."""
    if seeded_document is None:
        return set()
    return set(pr_state.parse_review_document(seeded_document, 0, 0).rejected)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _write_once(target: Path, data: dict) -> None:
    """Write ``data`` to ``target`` atomically, raising `FileExistsError` if it exists.

    The JSON goes to a temporary file first and is hard-linked into place, so
    a reader sees the whole record or none, and of two racing writers exactly
    one wins. Parallels `sdlc.iterate.write_json`, which publishes with
    `os.replace` and so overwrites; the release needs create-only, so the
    follow-up folds this into ``write_json`` as a create-only mode rather than
    keeping a second writer.
    """
    temporary = target.with_name(f".{target.name}.{secrets.token_hex(4)}.tmp")
    try:
        temporary.write_text(json.dumps(data, indent=2) + "\n")
        os.link(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
