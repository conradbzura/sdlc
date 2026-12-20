"""The round token and dispatch record a phased review round is keyed on.

`sdlc_review` mints a token for every round that has a write target and
writes ``<target dir>/review-<#>/dispatch/<token>/round.json`` before returning phase 1.
`sdlc_review_register` adds the reviewers to it before any is spawned,
`sdlc_review_consolidate` refuses a round with none and returns the record,
and `sdlc_review_finalize` marks the round finalized. The record lives on
disk, so it survives context compaction, a dead orchestrator and a server
restart, and it is written by the server rather than recalled by the agent.

A round on a re-review also records its seeded findings (`seeded`: each
id with its severity and the roles recorded on it), parsed once when the
round is minted; `register` routes them to the reviewers it records.

A record is released when something else takes its document's path: a new
round minted for the same document, or a PR-review conversion written to
it (`release`). A released record that never reached consolidation is
deleted; one that did is kept, marked ``superseded_by``, and no longer
names its document. Timestamps are passed in by the callers, so this
leaf module imports nothing else of the package.

A round document that a live record names, or whose metadata records a
``round_token``, is *phased*: `check_sealed` refuses it unless its header
carries a token whose record was finalized. A document with neither parses
as it did before rounds were phased.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import tempfile
from pathlib import Path

REVIEWS_ROOT = Path(".sdlc/reviews")
DISPATCH_DIR = "dispatch"
RECORD_NAME = "round.json"
# What `advance` records, each as an `<event>_at` key: past-tense events, not
# the server's imperative phase names (`server.PHASES`).
EVENTS = ("consolidated", "finalized")

_TOKEN = re.compile(r"[0-9a-f]{16}")
_HEADER_TOKEN = re.compile(r"^\*\*Round token:\*\*\s*`?([^`\s]+)`?\s*$")


class UnsealedRound(ValueError):
    """A phased round document whose header lacks its finalized round token.

    ``stampable`` is the finalized token when the round went through every
    phase and only the header's `**Round token:**` line is missing, so the
    line can be added; otherwise it is ``None``, and the round was written
    outside phases 2-3 and cannot be sealed after the fact.
    """

    def __init__(self, message: str, stampable: str | None = None) -> None:
        super().__init__(message)
        self.stampable = stampable


def record_path(directory: Path, token: str) -> Path:
    """Return where the dispatch record for ``token`` lives under a review's ``review-<N>/`` directory."""
    return Path(directory) / DISPATCH_DIR / token / RECORD_NAME


def mint(review_dir: Path, *, at: str, **fields) -> str:
    """Mint a round token and write its dispatch record; return the token.

    ``fields`` are recorded as given (document, metadata, round, mode,
    roles, seeded, …); ``at`` is the creation time. The record starts with
    no reviewers and no phase served. Any earlier record naming the same
    document is released first (`release`): the document was never
    written, or this round could not have been given its path.
    """
    token = secrets.token_hex(8)
    if fields.get("document"):
        release(fields["document"], by=token)
    path = record_path(review_dir, token)
    path.parent.mkdir(parents=True, exist_ok=True)
    save(
        path,
        {
            "token": token,
            "created_at": at,
            **fields,
            "reviewers": [],
            "consolidated_at": None,
            "finalized_at": None,
        },
    )
    return token


def locate(token: str, root: Path = REVIEWS_ROOT) -> Path | None:
    """Return the record path for ``token`` under any review, or ``None``.

    A record lives in its own review's directory,
    ``<target>/review-<N>/dispatch/<token>/round.json``. ``root`` is the
    reviews root, whose children are the targets, or one target directory.
    """
    if not isinstance(token, str) or not _TOKEN.fullmatch(token):
        return None
    tail = f"review-*/{DISPATCH_DIR}/{token}/{RECORD_NAME}"
    hits = sorted([*Path(root).glob(f"*/{tail}"), *Path(root).glob(tail)])
    return hits[0] if hits else None


def load(path: Path) -> dict:
    """Read a dispatch record; raise ``ValueError`` when it is not one."""
    try:
        record = json.loads(Path(path).read_text())
    except (OSError, ValueError) as exc:
        raise ValueError(f"the dispatch record at {path} cannot be read: {exc}") from exc
    if not isinstance(record, dict) or not isinstance(record.get("reviewers"), list):
        raise ValueError(f"the dispatch record at {path} is malformed")
    return record


def save(path: Path, record: dict) -> None:
    """Write a dispatch record back, atomically (`write_json`)."""
    write_json(Path(path), record, prefix=".round.")


def write_json(path: Path, data: dict, *, prefix: str) -> None:
    """Write a state file as JSON atomically, creating its directory.

    The JSON is serialised first — an unserialisable value raises
    ``TypeError`` before any directory or file is created — then written
    with `write_text` under ``<prefix>*.json``, so an interrupted write
    leaves the old file. It sits in this leaf module so every state writer
    can share it without an import cycle.
    """
    write_text(path, json.dumps(data, indent=2, sort_keys=True) + "\n", prefix=prefix, suffix=".json")


def write_text(path: Path, text: str, *, prefix: str, suffix: str) -> None:
    """Write ``text`` to ``path`` atomically as UTF-8, creating its directory.

    The text goes to a temporary file named ``<prefix>*<suffix>`` beside
    ``path`` and replaces it only once written, so a reader never opens a
    half-written file and an interrupted write leaves the old one. The
    temporary name is unique, so two concurrent writers of one path do not
    share it; on any failure the temporary file is removed and the error
    re-raised.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=prefix, suffix=suffix)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def register(record: dict, reviewers: list[dict], *, at: str) -> dict:
    """Return ``record`` with ``reviewers`` added, each replacing one of the same name.

    Each entry is ``{role, reviewer}``. On a re-review each added reviewer
    is routed the seeded ids whose recorded roles include its role (see
    `route`) and records them as ``seeded_ids``. Raises ``ValueError``
    naming the first malformed entry: a role outside the round's roles, an
    empty reviewer name, a name given twice in one call, or an unknown key.
    """
    if not isinstance(reviewers, list) or not reviewers:
        raise ValueError("reviewers must be a non-empty list of {role, reviewer} objects")
    roles = set(record.get("roles") or [])
    added = []
    for n, entry in enumerate(reviewers):
        if not isinstance(entry, dict):
            raise ValueError(f"reviewers[{n}] is not an object")
        unknown = set(entry) - {"role", "reviewer"}
        if unknown:
            raise ValueError(
                f"reviewers[{n}] has unknown key(s) {sorted(unknown)}; the server routes "
                "seeded ids itself"
            )
        role = entry.get("role")
        if not isinstance(role, str) or role not in roles:
            raise ValueError(f"reviewers[{n}].role {role!r} is not one of this round's roles {sorted(roles)}")
        name = entry.get("reviewer")
        if not isinstance(name, (str, int)) or not str(name).strip():
            raise ValueError(f"reviewers[{n}].reviewer must name the reviewer")
        # Step 8 counts the reviewers dispatched a finding from this list, so
        # one reviewer named twice in a call would count as two.
        if any(a["reviewer"] == str(name) for a in added):
            raise ValueError(f"reviewers[{n}].reviewer {str(name)!r} is named twice")
        added.append(
            {"role": role, "reviewer": str(name), "seeded_ids": route(record, role), "registered_at": at}
        )
    names = {a["reviewer"] for a in added}
    kept = [r for r in record["reviewers"] if r.get("reviewer") not in names]
    return {**record, "reviewers": kept + added}


def route(record: dict, role: str) -> list[str]:
    """Return the seeded ids a reviewer of ``role`` is dispatched, in document order.

    A seeded finding goes to the reviewers of every role recorded on it.
    One whose heading records no role the parser can read goes to every
    reviewer, so it is examined rather than carried unexamined by default.
    """
    return [
        f["id"] for f in record.get("seeded") or [] if not f.get("roles") or role in f["roles"]
    ]


def unrouted(record: dict) -> list[str]:
    """Return the seeded ids no registered reviewer was dispatched."""
    routed = {i for r in record["reviewers"] for i in r.get("seeded_ids") or []}
    return [f["id"] for f in record.get("seeded") or [] if f["id"] not in routed]


def advance(path: Path, record: dict, event: str, *, at: str) -> dict:
    """Record that ``event`` happened and write the record back; return it.

    Sets ``<event>_at`` to ``at``, keeping the first time it happened.
    ``event`` is one of `EVENTS` — the record's past-tense keys, not the
    server's phase names — and anything else raises ``ValueError``, so a
    misspelling fails at the call rather than writing a key nothing reads.
    """
    if event not in EVENTS:
        raise ValueError(f"unknown dispatch event {event!r}; expected one of {EVENTS}")
    key = f"{event}_at"
    record = record if record.get(key) else {**record, key: at}
    save(path, record)
    return record


def render(record: dict) -> str:
    """Render a dispatch record's composition and routing for the consolidate phase.

    The round directives — `Round token:`, `Review document:`,
    `Review round:`, `Review metadata:` — are not part of it. Ends with a shortfall line when the registered reviewers fall short of
    the round's composition: a role with none, fewer reviewers than
    ``reviewers_per_role`` times the roles, or seeded ids no reviewer was
    dispatched. A partial round is legitimate, so it is reported, not refused.
    """
    lines = [
        f"Roles: {', '.join(record.get('roles') or [])}",
        f"Reviewers per role: {record.get('reviewers_per_role')}",
    ]
    if record.get("seeded_document"):
        lines.append(f"Seeded document: {record['seeded_document']}")
    lines.append(
        f"Registered reviewers ({len(record['reviewers'])}), per role — `role` (reviewers): seeded ids:"
    )
    lines.extend(_routing_lines(record))
    shortfall = _shortfall(record)
    if shortfall:
        lines.append(f"Dispatch shortfall: {'; '.join(shortfall)}.")
    return "\n".join(lines)


def render_routing(record: dict) -> str:
    """Render the seeded findings and their routing, for the re-review dispatch.

    The authoritative enumeration of the seeded set — every id with its
    severity and recorded roles — then, per role, its registered reviewers
    and the ids they are dispatched, then any id no reviewer was dispatched.
    """
    seeded = record.get("seeded") or []
    lines = [
        f"Seeded findings ({len(seeded)}) — id | severity | recorded roles; a finding "
        "absent here is absent from this pass:"
    ]
    for f in seeded:
        lines.append(f"- {f['id']} | {f.get('severity')} | {', '.join(f.get('roles') or []) or 'none recorded'}")
    lines.append("")
    lines.append(
        "Routing — per role, `role` (reviewers): the seeded ids each of its reviewers' "
        "phase-2 message carries:"
    )
    lines.extend(_routing_lines(record))
    if ids := unrouted(record):
        lines.append(f"Unrouted (no reviewer of a recorded role; carry unexamined, count in <u>): {', '.join(ids)}")
    return "\n".join(lines)


def header_token(path: str | Path) -> str | None:
    """Return the token on a document's `**Round token:**` line, or ``None``."""
    try:
        text = Path(path).read_text()
    except OSError:
        return None
    for line in text.splitlines():
        if line.startswith("## Tier"):
            break
        match = _HEADER_TOKEN.match(line.strip())
        if match:
            return match.group(1)
    return None


def records_for(document: str | Path, *, unreadable: bool = False) -> list[tuple[Path, dict]]:
    """Return every live dispatch record beside ``document`` that names it, with its path.

    A record released by `release` (``superseded_by`` set) names nothing.
    A record that cannot be read is skipped, unless ``unreadable``: then it
    is returned with an empty record, since it may name ``document`` and
    nothing can show it does not. `check_sealed` asks for them so that a
    corrupted record fails closed; `release` does not, so a new round never
    deletes a record it cannot read.
    """
    document = Path(document)
    found = []
    for path in sorted((document.parent / DISPATCH_DIR).glob(f"*/{RECORD_NAME}")):
        try:
            record = load(path)
        except ValueError:
            if unreadable:
                found.append((path, {}))
            continue
        target = record.get("document")
        if (
            isinstance(target, str)
            and Path(target).name == document.name
            and not record.get("superseded_by")
        ):
            found.append((path, record))
    return found


def release(document: str | Path, *, by: str) -> list[Path]:
    """Release every live record naming ``document``; return their paths.

    ``by`` records what took the path. A record that never reached
    consolidation is deleted, since nothing
    was built on it; one that did is kept, marked ``superseded_by``, so a
    later phase call on its token is refused rather than reviving it.
    """
    released = []
    for path, record in records_for(document):
        if record.get("consolidated_at"):
            save(path, {**record, "superseded_by": by})
        else:
            shutil.rmtree(path.parent, ignore_errors=True)
        released.append(path)
    return released


def check_sealed(document: str | Path, metadata: dict) -> None:
    """Raise `UnsealedRound` when a phased round's header lacks its finalized token.

    A round is phased when a live dispatch record beside it names it, or
    when its metadata records a ``round_token``. Its header must then carry
    a token whose record names this document and was finalized, and that
    agrees with the metadata's when the metadata has one. When no record
    names the document — its ``dispatch/`` directory was not kept with the
    review — metadata that `sdlc_review_finalize` marked ``finalized_at``
    stands in for it; a record that exists still decides. A record that
    cannot be read counts as one naming the document and never finalized, so
    the round is refused rather than read as unphased. The refusal names
    what made the document phased, so a stale claim can be found.
    """
    found = records_for(document, unreadable=True)
    meta = metadata if isinstance(metadata, dict) else {}
    meta_token = meta.get("round_token")
    if not found and not meta_token:
        return
    token = header_token(document)
    finalized = {r.get("token") for _, r in found if r.get("finalized_at")}
    if not found and meta.get("finalized_at"):
        finalized = {meta_token}
    if token is not None and token in finalized and (not meta_token or meta_token == token):
        return
    if token is None:
        why = "its header has no `**Round token:**` line"
    elif token not in finalized:
        why = f"its header token {token} names no finalized dispatch record for this document"
    else:
        why = f"its header token {token} does not match the metadata's round_token {meta_token}"
    sources = [p.as_posix() if r else f"{p.as_posix()} (unreadable)" for p, r in found]
    if meta_token:
        sources.append(f"the metadata's round_token {meta_token}")
    # Only a header missing its line can be stamped, and only with the one
    # finalized token the metadata (when it has one) agrees with.
    candidates = {meta_token} & finalized if meta_token else finalized
    stampable = next(iter(candidates)) if token is None and len(candidates) == 1 else None
    raise UnsealedRound(
        f"{document} is a phased review round ({'; '.join(sources)}), but {why}. "
        "A round is written only after sdlc_review_consolidate and sdlc_review_finalize "
        "were called with its token, and the template's `**Round token:**` line carries it.",
        stampable,
    )


def _routing_lines(record: dict) -> list[str]:
    """Return one line per role with registered reviewers: its reviewers and their seeded ids.

    Every reviewer of a role is routed the same ids (`route`), so the list
    is printed once per role rather than once per reviewer, and a return
    does not grow with the reviewer count. A reviewer whose recorded ids
    differ from its role's is listed on its own line after.
    """
    roles = list(dict.fromkeys([*(record.get("roles") or []), *(r["role"] for r in record["reviewers"])]))
    lines, odd = [], []
    for role in roles:
        reviewers = [r for r in record["reviewers"] if r["role"] == role]
        if not reviewers:
            continue
        ids = route(record, role)
        lines.append(f"- `{role}` ({', '.join(r['reviewer'] for r in reviewers)}): {', '.join(ids) or 'none'}")
        odd += [r for r in reviewers if (r.get("seeded_ids") or []) != ids]
    lines += [
        f"- {r['reviewer']} (`{r['role']}`), routed differently: {', '.join(r.get('seeded_ids') or []) or 'none'}"
        for r in odd
    ]
    return lines


def _shortfall(record: dict) -> list[str]:
    roles = record.get("roles") or []
    registered = {r["role"] for r in record["reviewers"]}
    notes = []
    missing = [role for role in roles if role not in registered]
    if missing:
        notes.append(f"no reviewer registered for role(s) {', '.join(missing)}")
    per_role = record.get("reviewers_per_role")
    if isinstance(per_role, int) and len(record["reviewers"]) < per_role * len(roles):
        notes.append(
            f"{len(record['reviewers'])} reviewer(s) registered of the "
            f"{per_role} × {len(roles)} = {per_role * len(roles)} this round's composition dispatches"
        )
    if record.get("seeded") and (ids := unrouted(record)):
        notes.append(
            f"seeded id(s) {', '.join(ids)} were dispatched to no reviewer and carry unexamined"
        )
    return notes
