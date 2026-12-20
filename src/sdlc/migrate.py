"""Migrate flat-layout reviews into one directory per review.

Before reviews were nested, every artifact of review ``<N>`` sat beside the
others in its target directory, tied to them only by the number in its name::

    <target>/review-<N>.md               → <target>/review-<N>/round-1.md
    <target>/review-<N>.<k>.md           → <target>/review-<N>/round-<k>.md
    <target>/review-<N>[.<k>].meta.json  → <target>/review-<N>/round-<k>.meta.json
    <target>/iterate-<N>.json            → <target>/review-<N>/iterate.json
    <target>/overview-<N>.html           → <target>/review-<N>/overview.html
    <target>/findings-overlay-<N>.json   → <target>/review-<N>/findings-overlay.json
    <target>/dispatch/<token>/           → <target>/review-<N>/dispatch/<token>/

Run it from the repository top::

    uv run python -m sdlc.migrate [<reviews dir>]

Every path a moved dispatch record, metadata file or ledger stores, and the
iterate state of the target's issue, is rewritten to the new location. A
target whose iterate run is ``running`` or ``escalated`` is refused and left
untouched: the run's state names paths the loop is still reading. So is a
target whose issue has a state file that cannot be read, which may be such a
run's. Nothing is overwritten: a target any of whose files would land on an
existing path is refused, naming those paths, and left as it was. Running it
again moves nothing, since a nested review is not flat. Anything else in the target directory — the
pre-phases ``snapshot-<k>/`` directories among them — stays where it is.

Files are moved with ``os.rename``, not ``git mv``: whether ``.sdlc/reviews``
is tracked is the project's decision, and git records a tracked move as a
rename once it is staged.
"""

from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

from sdlc import dispatch_record, iterate, pr_state

ITERATE_ROOT = iterate.STATE_ROOT
UNFINISHED = frozenset({"running", "escalated"})

_PER_REVIEW = {
    re.compile(r"iterate-(?P<n>[1-9]\d*)\.json"): "iterate.json",
    re.compile(r"overview-(?P<n>[1-9]\d*)\.html"): "overview.html",
    re.compile(r"findings-overlay-(?P<n>[1-9]\d*)\.json"): "findings-overlay.json",
}
_ISSUE = re.compile(r"issue-#(?P<n>\d+)")


@dataclass
class Report:
    """What a migration did, per target directory."""

    moved: list[tuple[Path, Path]] = field(default_factory=list)
    rewritten: list[Path] = field(default_factory=list)
    refused: list[tuple[Path, str]] = field(default_factory=list)
    left: list[tuple[Path, str]] = field(default_factory=list)

    def lines(self) -> list[str]:
        """Return the report as lines, one per move, rewrite, refusal or file left in place."""
        out = [f"moved {old} -> {new}" for old, new in self.moved]
        out += [f"rewrote paths in {path}" for path in self.rewritten]
        out += [f"refused {path}: {reason}" for path, reason in self.refused]
        out += [f"left {path}: {reason}" for path, reason in self.left]
        return out or ["nothing to migrate"]


def target_of(name: str) -> tuple[int, str] | None:
    """Return the review number and nested name a flat file ``name`` moves to, or ``None``.

    ``None`` for anything that is not a flat-layout review artifact. Round
    files are recognised by `pr_state.flat_round`, the rule the flat-layout
    refusal applies, so the migration moves every round document the refusal
    names.
    """
    flat = pr_state.flat_round(name)
    if flat is not None:
        n, k, suffix = flat
        return n, f"round-{k}{suffix}"
    for pattern, nested in _PER_REVIEW.items():
        match = pattern.fullmatch(name)
        if match:
            return int(match.group("n")), nested
    return None


def plan(directory: Path) -> tuple[list[tuple[Path, Path]], list[tuple[Path, str]]]:
    """Return the moves that migrate one target ``directory``, and what stays.

    A dispatch record moves with the review its ``document`` names; one that
    cannot be read, or names no flat round, stays where it is.
    """
    moves: list[tuple[Path, Path]] = []
    left: list[tuple[Path, str]] = []
    for path in sorted(directory.iterdir()):
        if not path.is_file():
            continue
        target = target_of(path.name)
        if target is not None:
            n, nested = target
            moves.append((path, directory / f"review-{n}" / nested))
    dispatch = directory / dispatch_record.DISPATCH_DIR
    if dispatch.is_dir():
        for record in sorted(dispatch.glob(f"*/{dispatch_record.RECORD_NAME}")):
            try:
                document = json.loads(record.read_text()).get("document")
            except (OSError, ValueError, AttributeError):
                left.append((record.parent, "its dispatch record cannot be read"))
                continue
            target = target_of(Path(document).name) if isinstance(document, str) else None
            if target is None:
                left.append((record.parent, "its dispatch record names no flat round"))
                continue
            moves.append((record.parent, directory / f"review-{target[0]}" / dispatch_record.DISPATCH_DIR / record.parent.name))
    return moves, left


def unfinished_run(directory: Path, iterate_root: Path) -> str | None:
    """Return the status of the unfinished iterate run on ``directory``'s issue, or ``None``.

    Only an absent state file means there is no run. A state that cannot be
    read may belong to a run still going, so it is not taken for a finished
    one.

    Raises:
        ValueError: The issue's state file exists but cannot be read.
    """
    match = _ISSUE.fullmatch(directory.name)
    if match is None:
        return None
    path = iterate.state_path(int(match.group("n")), iterate_root)
    if not path.is_file():
        return None
    try:
        state = iterate.load(path)
    except OSError as exc:
        raise ValueError(f"cannot read {path.as_posix()}: {exc}") from exc
    if not isinstance(state, dict):
        raise ValueError(f"{path.as_posix()} is not a JSON object")
    status = state.get("status")
    return status if status in UNFINISHED else None


def renames(directory: Path, moves: list[tuple[Path, Path]]) -> list[tuple[str, str]]:
    """Return the ``(old, new)`` path tails a stored path is rewritten by, longest first.

    Each tail starts at the target directory's name, so a stored path is
    rewritten whatever it is relative to — the repository top or another
    root — and a path into another target is never touched. A moved round
    also gives its metadata file's pair, whether or not that file was
    written: a dispatch record names it either way.
    """
    def tail(path: Path) -> str:
        return f"{directory.name}/{path.relative_to(directory).as_posix()}"

    pairs = {tail(old): tail(new) for old, new in moves}
    for old, new in moves:
        if new.suffix == ".md":
            pairs.setdefault(tail(old.with_name(old.name[: -len(".md")] + ".meta.json")), tail(new.with_suffix(".meta.json")))
    return sorted(pairs.items(), key=lambda pair: -len(pair[0]))


def rewrite(value, pairs: list[tuple[str, str]]):
    """Return ``value`` with every stored path tail in ``pairs`` rewritten, recursively."""
    if isinstance(value, str):
        for old, new in pairs:
            value = re.sub(rf"(?<![\w.#-]){re.escape(old)}(?![\w.-])", new, value)
        return value
    if isinstance(value, list):
        return [rewrite(item, pairs) for item in value]
    if isinstance(value, dict):
        return {key: rewrite(item, pairs) for key, item in value.items()}
    return value


def _rewrite_file(path: Path, pairs: list[tuple[str, str]]) -> bool:
    """Rewrite the stored paths in the JSON file at ``path``; return whether it changed."""
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return False
    updated = rewrite(data, pairs)
    if updated == data:
        return False
    dispatch_record.write_json(path, updated, prefix=".migrate.")
    return True


def migrate_target(directory: Path, iterate_root: Path = ITERATE_ROOT, report: Report | None = None) -> Report:
    """Migrate the flat-layout reviews in one target ``directory``."""
    report = report if report is not None else Report()
    moves, left = plan(directory)
    report.left += left
    if not moves:
        return report
    try:
        status = unfinished_run(directory, iterate_root)
    except ValueError as exc:
        report.refused.append((directory, f"its iterate state cannot be read ({exc}); repair or remove it first"))
        return report
    if status is not None:
        report.refused.append((directory, f"its iterate run is {status}; finish or end it first"))
        return report
    conflicts = [new for _, new in moves if new.exists()]
    if conflicts:
        report.refused.append((directory, "would overwrite " + ", ".join(p.as_posix() for p in conflicts)))
        return report
    for old, new in moves:
        new.parent.mkdir(parents=True, exist_ok=True)
        old.rename(new)
        report.moved.append((old, new))
    dispatch = directory / dispatch_record.DISPATCH_DIR
    if dispatch.is_dir() and not any(dispatch.iterdir()):
        dispatch.rmdir()
    pairs = renames(directory, moves)
    stored = [new for _, new in moves if new.suffix == ".json"]
    stored += [new / dispatch_record.RECORD_NAME for _, new in moves if new.is_dir()]
    match = _ISSUE.fullmatch(directory.name)
    if match is not None:
        stored.append(iterate.state_path(int(match.group("n")), iterate_root))
    for path in stored:
        if path.is_file() and _rewrite_file(path, pairs):
            report.rewritten.append(path)
    return report


def migrate(root: Path = dispatch_record.REVIEWS_ROOT, iterate_root: Path = ITERATE_ROOT) -> Report:
    """Migrate every target directory under the reviews ``root``; return what was done."""
    report = Report()
    if not Path(root).is_dir():
        return report
    for directory in sorted(Path(root).iterdir()):
        if directory.is_dir():
            migrate_target(directory, iterate_root, report)
    return report


def main(argv: list[str] | None = None) -> int:
    """Run the migration over ``argv[0]`` (default ``.sdlc/reviews``); exit 1 when a target was refused."""
    args = sys.argv[1:] if argv is None else argv
    root = Path(args[0]) if args else dispatch_record.REVIEWS_ROOT
    report = migrate(root)
    print("\n".join(report.lines()))
    return 1 if report.refused else 0


if __name__ == "__main__":
    raise SystemExit(main())
