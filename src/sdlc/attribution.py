"""Counterfactual attribution, churn and the origin-based stop conditions.

The ``sdlc_iterate`` loop has to tell three failures apart: a wrong
strategy, a strategy carried out badly, and a review that missed something
before. Each finding a round raises is therefore attributed to its cause by
asking one question — did it hold at the *previous* round's HEAD?

* Held there: ``baseline`` (raised in round 1) or ``latent`` (missed by an
  earlier round). ``latent`` is recall noise: a review-quality metric that no
  stop condition reading findings counts.
* Not held there: a **regression**, and bisecting the commits since names
  the one responsible — ``regression of <id>@<k> (<sha>)``, ``<id>`` the
  finding its ``Remediates:`` trailer names and ``<k>`` the round whose
  findings it answered.
* Neither can be established: ``undetermined (<reason>)``, never a guess.

A ``defect`` is decided by running its artifact in a throwaway tree of each
commit; anything else by the consolidator, who judges at each commit this
module asks about (`next_probe` keeps the bisection a pure function of the
answers). ``git blame -w -M -C`` and the lines a commit deleted are hints
that order the probes, never the answer: blame alone misses an untouched
caller broken by a changed contract, and regressions caused by deleted code.

This module reads git and runs artifacts; it never writes a ref, a worktree
or the state. `iterate` folds what it returns into the run.
"""

from __future__ import annotations

import io
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path, PurePath

from sdlc import guides, pr_state

# The finding origins, in the order the ledger reports them. `unrecorded` is
# a finding with no `**Origin:**` line: every finding outside iterate mode.
ORIGINS = ("baseline", "latent", "regression", "undetermined", "unrecorded")

# The guards that plan a revert, as the ledger and the revert commit name them.
REVERT_ON_REGRESSION = "revert-on-regression"
BALLOON = "balloon"

# The tree the review's clean-tree test and the residue lint read:
# everything outside the loop's own artifacts.
CLEAN_PATHSPEC = (":(exclude,top).sdlc/reviews", ":(exclude,top).sdlc/iterate")

_REGRESSION = re.compile(
    r"^regression\s+of\s+(?P<of>[^@]+?)\s*@\s*(?P<round>\d+)"
    r"(?:\s*\(`?(?P<commit>[0-9a-f]{4,40})`?\))?",
    re.IGNORECASE,
)
_UNDETERMINED = re.compile(r"^undetermined\s*(?:\((?P<reason>.*)\))?", re.IGNORECASE)

# A `**Reference:**` that names a file: a path token holding a `/` or a `.`,
# optionally backticked, optionally `:<line>` (or a `:<start>-<end>` range,
# read as its start, or `:<line>:<col>`) or `:<symbol>` / `::<symbol>` (the
# file, no line: a symbol, or a pytest node id). A reference listing
# several locations yields its first, so the token may end at a `,` or `;`.
# Issue-level and cross-cutting references name none.
_REFERENCE = re.compile(
    r"^`?(?P<path>[^`\s:()]*[./][^`\s:()]*)"
    r"(?::(?P<line>\d+)(?:[-–]\d+|:\d+)?|::?[A-Za-z_][\w.\[\]-]*(?:::[A-Za-z_][\w.\[\]-]*)*)?"
    r"`?(?:[\s,;]|$)"
)

# An issue-level reference, for attribution: `issue acceptance criterion
# #<n>` only. The template also calls `(cross-cutting — no single line)`
# issue-level, but uses it for diff-spanning concerns a remediation can
# cause, so such a reference is not `baseline` here: unless it is an omission
# it is `undetermined (no line and no artifact)`.
_ISSUE_LEVEL = re.compile(r"^\s*`?issue\b", re.IGNORECASE)

# The reason both branches of `attribute` give for a finding that does not
# hold at the previous head when no commit followed it.
_NO_COMMIT_FOLLOWED = "it does not hold at the previous head and no commit followed"

_REMEDIATES = re.compile(r"^Remediates:\s*(?P<ids>.+?)\s*$", re.MULTILINE)
_REVERTS = re.compile(r"^Reverts:\s*(?P<value>.+?)\s*$", re.MULTILINE)
_REVERTED_SHA = re.compile(r"This reverts commit (?P<sha>[0-9a-f]{7,40})")


@dataclass(frozen=True)
class Origin:
    """A parsed ``**Origin:**`` value.

    ``kind`` is one of `ORIGINS`. A regression names the finding(s) its
    responsible commit remediated (``of``), the round they were open in and
    the commit; an undetermined origin names its reason.
    """

    kind: str
    of: tuple[str, ...] = ()
    round: int | None = None
    commit: str | None = None
    reason: str | None = None


@dataclass
class OriginRequest:
    """One new finding to attribute, as the consolidator describes it.

    ``id`` is the finding's id, echoed on its result line. ``reference`` is
    its ``Reference`` value (``file:line``, a file, or an issue-level form).
    ``basis`` is the bare basis word (``defect``, ``criterion``, ``rule`` or
    ``judgement``); only ``defect`` runs ``artifact``, the command or test
    path its ``**Basis:**`` line names. ``omission`` is true when the finding
    reports a change that should have been made and was not. ``held`` maps a
    commit sha (or a unique prefix) to the consolidator's judgement of
    whether the finding holds in that commit's tree; it is how a
    non-``defect`` finding answers the probes `attribute` asks.
    """

    id: str
    reference: str = ""
    basis: str = "unrecorded"
    artifact: str | None = None
    omission: bool = False
    held: dict[str, bool] = field(default_factory=dict)


@dataclass
class Hunk:
    """One hunk of a ``-U0`` diff (`diff_files`).

    ``old_start`` / ``old_count`` and ``new_start`` / ``new_count`` are its
    header's ranges (an omitted count is 1); ``lines`` are its body lines,
    each with its ``+`` or ``-`` sign.
    """

    old_start: int
    old_count: int
    new_start: int
    new_count: int
    lines: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class DiffFile:
    """One file of a ``-U0`` diff (`diff_files`).

    ``old`` and ``new`` are its paths before and after, ``None`` for
    ``/dev/null`` (a new or a deleted file); a rename is read from its
    ``rename from`` / ``rename to`` lines, so a pure rename, which has no
    hunks, still names both.
    """

    old: str | None
    new: str | None
    hunks: tuple[Hunk, ...]


def parse_origin(text: str | None) -> Origin:
    """Read an ``**Origin:**`` value; ``None`` or an unknown word is ``unrecorded``."""
    if not text:
        return Origin("unrecorded")
    value = text.strip().strip("`").strip()
    lowered = value.lower()
    word = re.match(r"(baseline|latent)\b", lowered)
    if word is not None:
        return Origin(word.group(1))
    match = _REGRESSION.match(value)
    if match is not None:
        ids = tuple(i.strip().strip("`") for i in match.group("of").split(",") if i.strip())
        return Origin(
            "regression", of=ids, round=int(match.group("round")), commit=match.group("commit")
        )
    match = _UNDETERMINED.match(value)
    if match is not None:
        return Origin("undetermined", reason=(match.group("reason") or "").strip() or None)
    return Origin("unrecorded", reason=value)


def format_regression(ids: list[str], round: int, commit: str) -> str:
    """Return the origin naming ``commit`` as the cause, for ``ids`` open in ``round``."""
    return f"regression of {', '.join(ids)}@{round} ({commit[:7]})"


def parse_reference(reference: str) -> tuple[str | None, int | None]:
    """Return ``(path, line)`` from a ``**Reference:**`` value; either may be ``None``."""
    match = _REFERENCE.match(reference.strip())
    if match is None:
        return None, None
    line = match.group("line")
    return match.group("path"), int(line) if line else None


def subsystem(reference: str) -> str:
    """Return the parent directory of the reference's file.

    The scheme `subsystems_of` compares on when either summary entry has no
    resolved subsystem facet. An issue-level or cross-cutting reference has
    none (``""``).
    """
    path, _ = parse_reference(reference)
    if path is None:
        return ""
    return PurePath(path).parent.as_posix()


def subsystems_of(entry: dict, other: dict) -> tuple[str, str]:
    """Return the subsystems of two summary entries, compared on one scheme.

    Their recorded ``subsystem`` facets when both carry a resolved one;
    otherwise the parent-directory fallback for both, since a facet name and
    a directory are not comparable. A reference that names no file has no
    subsystem (``""``).
    """
    here, there = entry.get("subsystem"), other.get("subsystem")
    if _resolved(here) and _resolved(there):
        return here, there
    return subsystem(entry.get("reference", "")), subsystem(other.get("reference", ""))


def remediates(message: str) -> list[str]:
    """Return the finding ids a commit message's ``Remediates:`` trailers name."""
    ids: list[str] = []
    for match in _REMEDIATES.finditer(message):
        for value in match.group("ids").split(","):
            value = value.strip().strip("`")
            if value and value not in ids:
                ids.append(value)
    return ids


def reverts(message: str) -> dict | None:
    """Return what a revert commit made by `sdlc_iterate_revert` records, or ``None``.

    ``{"commit": <reverted sha>, "value": <the Reverts: trailer>}``; a revert
    the loop did not make carries no ``Reverts:`` trailer and is not one.
    """
    trailer = _REVERTS.search(message)
    sha = _REVERTED_SHA.search(message)
    if trailer is None or sha is None:
        return None
    return {"commit": sha.group("sha"), "value": trailer.group("value")}


def round_head(document: str | Path) -> str | None:
    """Return the ``head`` a review round's ``.meta.json`` records, or ``None``."""
    head = pr_state.read_metadata(pr_state.metadata_path(document)).get("head")
    return head if isinstance(head, str) and head else None


def git(repo: Path, *args: str, input: bytes | None = None) -> str:
    """Run git in ``repo`` and return its decoded output; see `git_bytes`."""
    return git_bytes(repo, *args, input=input).decode("utf-8", errors="replace")


def git_bytes(repo: Path, *args: str, input: bytes | None = None) -> bytes:
    """Run git in ``repo``; raise ``ValueError`` with its stderr on failure."""
    result = subprocess.run(
        ["git", "-c", "core.quotepath=false", *args],
        cwd=repo,
        capture_output=True,
        input=input,
        check=False,
    )
    if result.returncode != 0:
        stderr = result.stderr.decode("utf-8", errors="replace").strip()
        raise ValueError(f"git {' '.join(args)} failed: {stderr}")
    return result.stdout


def toplevel(repo: Path) -> Path:
    """Return the top of the repository ``repo`` is in."""
    return Path(git(repo, "rev-parse", "--show-toplevel").strip()).resolve()


def commits_between(repo: Path, base: str, head: str = "HEAD") -> list[str]:
    """Return the first-parent commits after ``base`` up to ``head``, oldest first."""
    return git(repo, "rev-list", "--first-parent", "--reverse", f"{base}..{head}").split()


def message_of(repo: Path, sha: str) -> str:
    """Return a commit's full message."""
    return git(repo, "log", "-1", "--format=%B", sha)


def subject(message: str) -> str:
    """Return a commit message's subject line, ``""`` for an empty message."""
    return message.splitlines()[0] if message else ""


def remediation(repo: Path, sha: str) -> dict | None:
    """Return a remediation commit as ``{"sha", "subject", "findings"}``.

    ``findings`` are the ids its ``Remediates:`` trailers name; a commit
    with no such trailer is not a remediation and yields ``None``. Raises
    ``ValueError`` when git cannot read the commit.
    """
    message = message_of(repo, sha)
    findings = remediates(message)
    if not findings:
        return None
    return {"sha": sha, "subject": subject(message), "findings": findings}


def diff_lines(diff: str) -> dict[str, tuple[list[str], list[str]]]:
    """Return ``{path: (added lines, removed lines)}`` from a ``-U0`` diff.

    Read with `diff_hunks`, so the diff MUST come from `git`.
    """
    files: dict[str, tuple[list[str], list[str]]] = {}
    for path, sign, _, text in diff_hunks(diff):
        added, removed = files.setdefault(path, ([], []))
        (added if sign == "+" else removed).append(text)
    return files


# A unified diff's hunk header: its old and new ranges, a count omitted when it is 1 (`diff_files`).
_HUNK = re.compile(r"^@@ -(?P<old>\d+)(?:,(?P<old_count>\d+))? \+(?P<new>\d+)(?:,(?P<new_count>\d+))? @@")


def diff_files(diff: str) -> Iterator[DiffFile]:
    """Yield each file of a ``-U0`` diff with its old and new paths and its hunks.

    File headers are read only between a ``diff --git`` line and the first
    hunk, so a removed line that itself begins ``--`` is not mistaken for
    one. A hunk header that does not parse starts no hunk, and its body is
    dropped. The diff MUST come from `git`, which prints paths unquoted.
    """
    paths: list[str | None] | None = None
    hunks: list[Hunk] = []
    hunk: Hunk | None = None
    in_header = False
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            if paths is not None:
                yield DiffFile(paths[0], paths[1], tuple(hunks))
            paths, hunks, hunk, in_header = [None, None], [], None, True
        elif paths is None:
            continue
        elif in_header and line.startswith("rename from "):
            paths[0] = line.removeprefix("rename from ")
        elif in_header and line.startswith("rename to "):
            paths[1] = line.removeprefix("rename to ")
        elif in_header and line.startswith(("--- ", "+++ ")):
            # Git ends a header path that contains a space with a tab.
            path = line[4:].rstrip("\t")
            side = 0 if line.startswith("--- ") else 1
            paths[side] = None if path == "/dev/null" else path.removeprefix("ab"[side] + "/")
        elif line.startswith("@@"):
            in_header = False
            match = _HUNK.match(line)
            hunk = None
            if match is not None:
                hunk = Hunk(
                    int(match["old"]),
                    int(match["old_count"]) if match["old_count"] is not None else 1,
                    int(match["new"]),
                    int(match["new_count"]) if match["new_count"] is not None else 1,
                )
                hunks.append(hunk)
        elif hunk is not None:
            hunk.lines.append(line)
    if paths is not None:
        yield DiffFile(paths[0], paths[1], tuple(hunks))


def diff_hunks(diff: str) -> Iterator[tuple[str, str, int, str]]:
    """Yield ``(path, sign, line, text)`` for each added or removed line of a ``-U0`` diff.

    ``sign`` is ``"+"`` or ``"-"``; ``line`` is the new-side line number an
    added line takes, or for a removed line the new-side position it was
    removed at. ``path`` is the new path, or the old one for a deleted
    file. Read with `diff_files`, so the diff MUST come from `git`.
    """
    for file in diff_files(diff):
        path = file.new or file.old
        if path is None:
            continue
        for hunk in file.hunks:
            number = hunk.new_start
            for line in hunk.lines:
                if line[:1] == "+":
                    yield path, "+", number, line[1:]
                    number += 1
                elif line[:1] == "-":
                    yield path, "-", number, line[1:]


def is_dirty(repo: Path) -> bool:
    """Return whether the tree differs from HEAD outside the loop's own artifacts."""
    return bool(git(toplevel(repo), "status", "--porcelain", "--", ".", *CLEAN_PATHSPEC).strip())


def blame_commit(repo: Path, path: str, line: int, rev: str = "HEAD") -> str | None:
    """Return the commit ``git blame -w -M -C`` gives ``path:line`` at ``rev``, or ``None``."""
    try:
        out = git(toplevel(repo), "blame", "-w", "-M", "-C", "--porcelain", "-L", f"{line},{line}", rev, "--", path)
    except ValueError:
        return None
    first = out.split(" ", 1)[0].strip()
    return first if re.fullmatch(r"[0-9a-f]{40}", first) else None


def deleting_commits(repo: Path, commits: list[str], path: str) -> list[str]:
    """Return the commits among ``commits`` whose diff deletes lines in ``path``."""
    top = toplevel(repo)
    found = []
    for sha in commits:
        try:
            diff = git(top, "diff", "-U0", "--no-color", "--no-renames", f"{sha}^", sha, "--", path)
        except ValueError:
            continue
        if any(removed for _, removed in diff_lines(diff).values()):
            found.append(sha)
    return found


def next_probe(n: int, answers: dict[int, bool], hints: list[int]) -> tuple[str, int | None]:
    """Return the next bisection step over positions ``0..n``.

    Position 0 is the previous round's HEAD, where the finding did not hold;
    position ``n`` is HEAD, where it does; position ``i`` is the ``i``-th
    commit since. ``answers`` maps probed positions to whether the finding
    held there. Returns ``("found", i)`` when commit ``i`` is the first at
    which it holds, ``("probe", i)`` for the position to ask about next — a
    hinted commit (and the one before it) first, else the midpoint — or
    ``("inconsistent", None)`` when the answers cannot come from one change.
    """
    lo, hi = 0, n
    for position, held in answers.items():
        if not 0 < position < n:
            continue
        if held:
            hi = min(hi, position)
        else:
            lo = max(lo, position)
    if lo >= hi:
        return "inconsistent", None
    if hi - lo == 1:
        return "found", hi
    for hint in hints:
        for probe in (hint, hint - 1):
            if lo < probe < hi and probe not in answers:
                return "probe", probe
    return "probe", (lo + hi) // 2


def extract_tree(repo: Path, rev: str, into: Path) -> None:
    """Extract ``rev``'s committed tree into ``into`` with ``git archive``.

    No ref, worktree or index is written, so the user's checkout is
    untouched. Raises ``ValueError`` when the commit or the archive fails.
    """
    tar = git_bytes(toplevel(repo), "archive", "--format=tar", rev)
    into.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(tar)) as archive:
        archive.extractall(into, filter="data")


def materialize(repo: Path, rev: str) -> Path:
    """Return a throwaway tree of ``rev`` for the consolidator to judge in.

    The tree is extracted into a fresh ``mkdtemp`` directory and moved to
    ``<tmp>/sdlc-origin-<sha>`` only once the extraction succeeded, beside
    a ``sdlc-origin-<sha>.complete`` marker written after the move. It is
    reused while both exist, so asking about one commit twice extracts it
    once, and a directory at that path that no completed extraction
    produced — a half-written tree, another user's — is never handed over as
    the commit: it is replaced, or, when it cannot be, the fresh tree is
    returned where it was extracted. The consolidator removes it when done.
    """
    target = Path(tempfile.gettempdir()) / f"sdlc-origin-{rev}"
    marker = target.with_name(f"{target.name}.complete")
    if target.is_dir() and marker.is_file():
        return target
    fresh = Path(tempfile.mkdtemp(prefix=f"sdlc-origin-{rev[:12]}-"))
    try:
        extract_tree(repo, rev, fresh)
    except (ValueError, OSError, tarfile.TarError) as exc:
        shutil.rmtree(fresh, ignore_errors=True)
        raise ValueError(f"the throwaway tree at {rev[:7]} failed: {exc}") from exc
    marker.unlink(missing_ok=True)
    shutil.rmtree(target, ignore_errors=True)
    try:
        os.replace(fresh, target)
    except OSError:
        return fresh
    marker.touch()
    return target


def run_artifact(repo: Path, rev: str, artifact: str, timeout: int = 900) -> tuple[int | None, str]:
    """Run ``artifact`` in a throwaway tree of ``rev``; return ``(exit status, output)``.

    The status is ``None`` when the tree could not be extracted or the
    command timed out. As with a pin, only exit 1 counts as the defect
    holding; the command MUST resolve its environment from the directory it
    runs in.
    """
    with tempfile.TemporaryDirectory(prefix="sdlc-artifact-") as tmp:
        try:
            extract_tree(repo, rev, Path(tmp))
        except (ValueError, OSError, tarfile.TarError) as exc:
            return None, f"the throwaway tree at {rev[:7]} failed: {exc}"
        try:
            result = subprocess.run(
                ["bash", "-c", artifact],
                cwd=tmp,
                capture_output=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return None, f"timed out after {timeout}s"
    output = (result.stdout + result.stderr).decode("utf-8", errors="replace")
    return result.returncode, output


def attribute(
    repo: Path,
    request: OriginRequest,
    *,
    previous_head: str | None,
    round: int,
    run: Callable[[Path, str, str], tuple[int | None, str]] = run_artifact,
    tree: Callable[[Path, str], Path] = materialize,
) -> tuple[str, str, str | None]:
    """Attribute one new finding of review round ``round``.

    Returns ``("origin", <value>, None)`` once the origin is settled, or
    ``("check", <sha>, <tree path>)`` when the consolidator must judge
    whether the finding holds in that commit's tree and call again with the
    answer in ``request.held``. ``previous_head`` is the ``head`` recorded
    for round ``round - 1``. ``run`` and ``tree`` are the artifact runner
    and the tree materializer, injectable for tests.
    """
    if round <= 1:
        return "origin", "baseline", None

    def undetermined(reason: str) -> tuple[str, str, None]:
        return "origin", f"undetermined ({reason})", None

    if previous_head is None:
        return undetermined("no head recorded for the previous round")
    try:
        top = toplevel(repo)
        if is_dirty(top):
            return undetermined("dirty tree")
        try:
            git(top, "cat-file", "-e", f"{previous_head}^{{commit}}")
        except ValueError:
            shallow = git(top, "rev-parse", "--is-shallow-repository").strip() == "true"
            return undetermined(
                "shallow clone" if shallow else f"previous head {previous_head[:7]} not found"
            )
        previous = git(top, "rev-parse", previous_head).strip()
        commits = commits_between(top, previous)
    except ValueError as exc:
        return undetermined(f"git failed: {exc}")

    path, line = parse_reference(request.reference)
    has_artifact = request.basis == "defect" and bool(request.artifact)
    if path is None and not has_artifact:
        if request.omission or _ISSUE_LEVEL.match(request.reference):
            # Omissions and issue-level findings name no code that existed
            # before, so nothing a remediation did can have caused them.
            return "origin", "baseline", None
        return undetermined("no line and no artifact")
    if request.omission and path is not None and not deleting_commits(top, commits, path):
        return "origin", "baseline", None
    if not has_artifact and line is None and not request.omission:
        return undetermined("no line and no artifact")

    positions = {0: previous} | {i: sha for i, sha in enumerate(commits, 1)}
    hints: list[int] = []
    if path is not None:
        suspects = []
        if line is not None and (blamed := blame_commit(top, path, line)) is not None:
            suspects.append(blamed)
        suspects += deleting_commits(top, commits, path)
        index = {sha: i for i, sha in enumerate(commits, 1)}
        hints = [index[s] for s in suspects if s in index]

    if has_artifact:
        answers: dict[int, bool] = {}

        def holds(position: int) -> bool | str:
            status, output = run(top, positions[position], request.artifact or "")
            if status == 1:
                return True
            if status == 0:
                return False
            detail = f"exit {status}" if status is not None else output.strip()
            return f"artifact errored ({detail}) at {positions[position][:7]}"

        at_previous = holds(0)
        if isinstance(at_previous, str):
            return undetermined(at_previous)
        if at_previous:
            return "origin", "latent", None
        if not commits:
            return undetermined(_NO_COMMIT_FOLLOWED)
        while True:
            step, position = next_probe(len(commits), answers, hints)
            if step == "found":
                return "origin", _name_regression(top, positions[position], round), None
            if step == "inconsistent" or position is None:
                return undetermined("the artifact's results are inconsistent across the commits")
            result = holds(position)
            if isinstance(result, str):
                return undetermined(result)
            answers[position] = result

    answers = {}
    for key, held in request.held.items():
        matched = [i for i, sha in positions.items() if len(key) >= 7 and sha.startswith(key)]
        if len(matched) == 1:
            answers[matched[0]] = bool(held)
    if 0 not in answers:
        return _check(top, previous, tree)
    if answers[0]:
        return "origin", "latent", None
    if not commits:
        return undetermined(_NO_COMMIT_FOLLOWED)
    step, position = next_probe(len(commits), answers, hints)
    if step == "found":
        return "origin", _name_regression(top, positions[position], round), None
    if step == "inconsistent" or position is None:
        return undetermined("the answers are inconsistent across the commits")
    return _check(top, positions[position], tree)


def churn(repo: Path, since: str, *, share: float, diff: str | None = None) -> list[dict]:
    """Return every ``Remediates:`` commit since ``since`` that ``diff`` reverses beyond ``share``.

    ``diff`` is the patch about to be committed — the staged diff
    (``git diff --cached -U0``) when not given. A commit's lines are its
    non-blank added and removed lines; the patch reverses one by removing a
    line the commit added or re-adding a line it removed, counted per file
    as a multiset. Each entry is ``{"commit", "remediates", "share",
    "reversed", "lines"}``.
    """
    top = toplevel(repo)
    patch = diff_lines(diff if diff is not None else git(top, "diff", "--cached", "-U0", "--no-color", "--no-renames"))
    found = []
    for sha in commits_between(top, since):
        ids = remediates(message_of(top, sha))
        if not ids:
            continue
        lines = diff_lines(git(top, "diff", "-U0", "--no-color", "--no-renames", f"{sha}^", sha))
        total = 0
        undone = 0
        for path, (added, removed) in lines.items():
            added_set = Counter(x.strip() for x in added if x.strip())
            removed_set = Counter(x.strip() for x in removed if x.strip())
            total += sum(added_set.values()) + sum(removed_set.values())
            p_added, p_removed = patch.get(path, ([], []))
            undone += sum((Counter(x.strip() for x in p_removed if x.strip()) & added_set).values())
            undone += sum((Counter(x.strip() for x in p_added if x.strip()) & removed_set).values())
        if total and undone / total > share:
            found.append(
                {
                    "commit": sha,
                    "remediates": ids,
                    "share": round(undone / total, 3),
                    "reversed": undone,
                    "lines": total,
                }
            )
    return found


def regression_threshold(floor: int, budget: float, closed: int) -> float:
    """Return how many regressions trip a round: ``max(floor, budget × closed)``."""
    return max(floor, budget * closed)


def regression_tripped(rounds: list[dict], *, floor: int, budget: float, window: int = 2) -> str | None:
    """Return the trip's detail when the last ``window`` rounds each reached the threshold.

    Each round's ``regressions`` are the new findings whose origin is a
    regression, of any tier — a remediation that damaged code damaged it
    whether or not the observation pertains to the issue — and its
    ``closures`` what it closed. ``latent`` findings are never regressions,
    so recall noise cannot trip it. ``None`` otherwise.
    """
    if len(rounds) < window:
        return None
    recent = rounds[-window:]
    counts = []
    for summary in recent:
        regressions = len(summary.get("regressions", []))
        closed = len(summary.get("closures", []))
        threshold = regression_threshold(floor, budget, closed)
        if regressions < threshold:
            return None
        counts.append(f"{regressions} ≥ max({floor}, {budget} × {closed})")
    return f"regressions in {window} consecutive rounds: " + "; ".join(counts)


def displaced_problem(rounds: list[dict]) -> str | None:
    """Return the detail when a new regression shares its remediated finding's nature elsewhere.

    A regression of the same nature as the finding whose remediation caused
    it, at a different reference, is the problem moving rather than being
    solved. Only a nature of the closed taxonomy matches: ``none`` (no
    category fits), ``unassigned`` and a summary with no nature never do,
    since two findings that share no category are not the same problem.
    """
    current = rounds[-1]
    for rid in current.get("regressions", []):
        entry = current["open"].get(rid, {})
        nature = entry.get("nature")
        if nature not in pr_state.NATURES:
            continue
        origin = parse_origin(entry.get("origin"))
        for of in origin.of:
            for earlier in reversed(rounds[:-1]):
                prior = earlier["open"].get(of)
                if prior is None:
                    continue
                if prior.get("nature") == nature and prior.get("reference") != entry.get("reference"):
                    return (
                        f"{rid} ({nature}) at {entry.get('reference')} displaces {of} "
                        f"at {prior.get('reference')}"
                    )
                break
    return None


def plan_reverts(previous: dict, current: dict) -> list[dict]:
    """Return the reverts the round's new regressions call for, one per commit.

    * Revert on regression: the finding the responsible commit remediated is
      still open. A regression of any tier counts, incidental and non-gating
      advisory included.
    * Balloon (the only guard that reads the tier): the open count fell,
      yet a new blocking regression sits in a different subsystem than the
      finding the commit remediated — the findings' ``subsystem`` facets
      when both record one, else both files' parent directories
      (`subsystems_of`). An unresolved subsystem, or a reference that names
      no file, is no evidence of a cross-subsystem effect, so no balloon
      revert is planned when either side's subsystem is unknown.

    Each entry is ``{"commit", "finding", "regressions", "guard"}``, the
    commit as the origin names it (an abbreviated sha).
    """
    plans: dict[str, dict] = {}
    fell = len(current["open"]) < len(previous["open"])
    for rid in current.get("regressions", []):
        entry = current["open"][rid]
        origin = parse_origin(entry.get("origin"))
        if origin.commit is None:
            continue
        for of in origin.of:
            guard = None
            if of in current["open"]:
                guard = REVERT_ON_REGRESSION
            elif fell and entry.get("severity") == "blocking" and of in previous["open"]:
                here, there = subsystems_of(entry, previous["open"][of])
                if here and there and here != there:
                    guard = BALLOON
            if guard is None:
                continue
            plan = plans.setdefault(
                origin.commit,
                {"commit": origin.commit, "finding": of, "regressions": [], "guard": guard},
            )
            if rid not in plan["regressions"]:
                plan["regressions"].append(rid)
    return list(plans.values())


def _resolved(name: object) -> bool:
    return isinstance(name, str) and bool(name) and name != guides.RESERVED_SUBSYSTEM


def _check(top: Path, sha: str, tree: Callable[[Path, str], Path]) -> tuple[str, str, str | None]:
    try:
        return "check", sha, str(tree(top, sha))
    except ValueError as exc:
        return "origin", f"undetermined ({exc})", None


def _name_regression(top: Path, sha: str, round: int) -> str:
    try:
        ids = remediates(message_of(top, sha))
    except ValueError as exc:
        return f"undetermined (git failed: {exc})"
    if not ids:
        return f"undetermined (the responsible commit {sha[:7]} remediates no finding)"
    return format_regression(ids, round - 1, sha)
