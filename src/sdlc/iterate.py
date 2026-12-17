"""State, frozen judge, scope check and stop conditions for the ``sdlc_iterate`` loop.

The loop itself is a skill (``skills/iterate.md``) the agent runs in its main
thread; this module holds the parts of it that must not depend on the agent's
judgement. Each is a pure function over the run's state file and the
repository, so a check that escalates can be tested by constructing the
commit that should trip it.

* **State** — one JSON file per issue, ``.sdlc/iterate/issue-#<N>/state.json``:
  what the up-front gate approved, the frozen manifest, one summary per review
  round, the per-finding attempt counts, the per-stage failure counts, the
  wall clock, and the escalation that ended the last run. ``--resume`` reads it.
* **Frozen judge** — at round 1 the guides, role documents and config in use,
  the issue's acceptance criteria and every pre-existing test, with the
  fixtures and helpers beside it, are hashed.
  A remediation commit that changes any of them, skips or deletes a test,
  weakens an assertion or adds a suppression escalates.
* **Scope check** — a remediation commit that touches a file outside the
  approved file set, changes a public Python signature, or exceeds
  ``max-remediation-lines`` escalates.
* **Stop conditions** — after each review round: ``budget``, ``max-rounds``,
  ``max-attempts-per-finding`` and ``stall-rounds``, with
  ``advisory-gates-for-rounds`` deciding whether advisories still gate.
"""

from __future__ import annotations

import ast
import copy
import hashlib
import json
import os
import re
import subprocess
import tempfile
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path, PurePath

from sdlc import guides, pr_state

STATE_ROOT = Path(".sdlc/iterate")

# How many reviewers per role every review of an iterate run starts with.
REVIEWERS_PER_ROLE = 2

# The stages whose repeated failure escalates rather than spins. Review and
# commit failures are not retried by the loop: they escalate on the first.
RETRIED_STAGES = ("implement", "test")

# Violation kinds. The first six are the frozen judge, the last three the
# scope check; the split decides which reason an escalation records.
FROZEN_INPUT = "frozen-input"
TEST_MODIFIED = "pre-existing-test-modified"
TEST_DELETED = "test-deleted"
TEST_SKIPPED = "test-skipped"
ASSERTION_WEAKENED = "assertion-weakened"
SUPPRESSION_ADDED = "suppression-added"
OUTSIDE_APPROVED_SET = "outside-approved-set"
PUBLIC_CONTRACT = "public-contract"
DIFF_LIMIT = "diff-limit"
FROZEN_JUDGE_KINDS = (
    FROZEN_INPUT,
    TEST_MODIFIED,
    TEST_DELETED,
    TEST_SKIPPED,
    ASSERTION_WEAKENED,
    SUPPRESSION_ADDED,
)
SCOPE_KINDS = (OUTSIDE_APPROVED_SET, PUBLIC_CONTRACT, DIFF_LIMIT)

# The caps the run's state snapshots at the gate and refreshes at a resume.
# `budget` and `push` are excluded from the refresh report: the run enforces
# what the user approved at the gate, recorded under `budget` and `push`, and
# only `sdlc_iterate_gate` changes those.
_GATE_KEYS = ("budget", "push")

# The history events that do not move the loop forward. A resume reports the
# escalation recorded by the last `resume` entry when only these follow it.
_IDLE_EVENTS = ("resume", "amend", "refreeze")

# Paths that hold tests, by the conventions of the common test runners. A
# file matching any of these is a test file whose tests are frozen at round 1.
_TEST_GLOBS = (
    "tests/**",
    "test/**",
    "**/tests/**",
    "**/test/**",
    "**/__tests__/**",
    "**/test_*.py",
    "**/*_test.py",
    "**/*_test.go",
    "**/*.test.*",
    "**/*.spec.*",
    "**/conftest.py",
)

# Lines that skip or expect-fail a test, across the common runners, or that
# stop pytest collecting or selecting one.
_SKIP = re.compile(
    r"pytest\.mark\.(?:skip|skipif|xfail)\b|pytest\.(?:skip|xfail)\(|"
    r"unittest\.skip|@skip(?:If|Unless)?\b|\b(?:it|test|describe)\.(?:skip|todo)\(|"
    r"\bx(?:it|describe|test)\(|\bt\.Skip(?:Now|f)?\(|#\[ignore\]|"
    r"\bcollect_ignore(?:_glob)?\b|\bpytest_collection_modifyitems\b|--deselect\b"
)

# Lines that silence a linter or type checker, or exclude code from coverage.
_SUPPRESSION = re.compile(
    r"#\s*noqa\b|#\s*type:\s*ignore\b|#\s*pragma\b|#\s*pylint:\s*disable|"
    r"#\s*pyright:\s*ignore|eslint-disable|@ts-(?:ignore|nocheck|expect-error)|"
    r"//\s*nolint\b|#\[allow\("
)

# An assertion, in the forms the common runners use.
_ASSERTION = re.compile(
    r"^\s*assert\b|\bself\.assert\w*\(|\bexpect\(|\bassert_\w+\(|"
    r"\bpytest\.raises\(|\bassert\w*!\("
)

# An assertion that cannot fail.
_TRIVIAL_ASSERTION = re.compile(
    r"^\s*assert\s+(?:True|1|not\s+(?:False|0|None))\s*(?:,.*)?$"
)

# The issue section the acceptance criteria live in. The sdlc `issue` skill
# writes `## Expected Outcome`; other templates say `Acceptance Criteria`.
_CRITERIA_HEADING = re.compile(
    r"^(?P<hashes>#{1,6})\s+(?:expected\s+outcomes?|acceptance\s+criteria)\b",
    re.IGNORECASE | re.MULTILINE,
)


@dataclass(frozen=True)
class Violation:
    """One reason a remediation commit escalates."""

    kind: str
    path: str
    detail: str

    def render(self) -> str:
        """Return the violation as one line for the tool's report."""
        where = f"`{self.path}`" if self.path else "(commit)"
        return f"- {self.kind}: {where} — {self.detail}"


@dataclass(frozen=True)
class RoundVerdict:
    """What the loop does after a review round.

    ``verdict`` is ``continue``, ``confirm`` (nothing gates, but the batched
    confirmation must run before the run may report clean), ``clean`` or
    ``stop``. ``condition`` names the stop condition when it is ``stop``.
    ``notes`` are warnings the round tool prints, such as a token cap that is
    not being enforced.
    """

    verdict: str
    condition: str | None = None
    detail: str = ""
    gating: list[str] = field(default_factory=list)
    debt: list[str] = field(default_factory=list)
    confirm: list[dict] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    # True when the round was already recorded and this is its stored verdict.
    repeat: bool = False


def state_path(issue_number: int, root: Path | None = None) -> Path:
    """Return the state file of the iterate run for ``issue_number``."""
    return (root or Path(".")) / STATE_ROOT / f"issue-#{issue_number}" / "state.json"


def load(path: Path) -> dict:
    """Read a state file. Raises ``ValueError`` when it is absent or malformed."""
    if not path.is_file():
        raise ValueError(f"No iterate state at {path}. Start the run with sdlc_iterate.")
    try:
        return json.loads(path.read_text())
    except json.JSONDecodeError as exc:
        raise ValueError(f"Malformed iterate state {path}: {exc}") from exc


def save(path: Path, state: dict) -> None:
    """Write a state file atomically, so an interrupted write leaves the old one.

    The state directory's parent (``.sdlc/iterate/``) is given a
    ``.gitignore`` of ``*`` first, so the state and its temporary file never
    make the tree dirty — the review stops on a dirty tree — and are never
    staged, whatever the project ignores.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    ignore = path.parent.parent / ".gitignore"
    if not ignore.is_file():
        ignore.write_text("*\n")
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".state.", suffix=".json")
    with os.fdopen(fd, "w") as handle:
        json.dump(state, handle, indent=2, sort_keys=True)
        handle.write("\n")
    os.replace(tmp, path)


def new_state(
    issue_number: int,
    *,
    caps: dict,
    approved_files: list[str],
    push: str,
    wall_clock: str | None,
    tokens: int | None,
    uncapped: bool = False,
    token_counts: bool = False,
    root: Path | None = None,
    now: datetime | None = None,
) -> dict:
    """Return the state the up-front gate's approval starts a run with.

    ``caps`` is the merged ``iterate`` config section; ``wall_clock``,
    ``tokens`` and ``push`` are what the user approved, which may differ from
    the config's defaults. ``token_counts`` says the agent can report the
    run's token use at each round; without it a token cap cannot be
    enforced, so a budget whose only cap is tokens counts as uncapped.
    Raises ``ValueError`` on a budget with no enforceable cap unless
    ``uncapped`` is set — the loop never runs uncapped without an explicit
    yes — and on an empty approved file set, which would make every
    remediation escalate. Directory entries in the approved set are
    normalised to ``<dir>/**`` against ``root`` (default: the working
    directory), so approving ``src/sdlc/`` approves the files under it.
    """
    _validate_gate(
        push=push,
        wall_clock=wall_clock,
        tokens=tokens,
        approved_files=approved_files,
        uncapped=uncapped,
        token_counts=token_counts,
    )
    moment = _now(now)
    return {
        "issue": issue_number,
        "status": "running",
        "started_at": _iso(moment),
        "approved_files": _normalise_approved(approved_files, root),
        "push": push,
        "budget": {
            "wall-clock": wall_clock,
            "tokens": tokens,
            "uncapped": uncapped,
            "token_counts": token_counts,
        },
        "caps": copy.deepcopy(caps),
        "clock": {"elapsed": 0, "since": _iso(moment)},
        "tokens_used": None,
        "frozen": None,
        "rounds": [],
        "attempts": {},
        "stages": {},
        "to_confirm": [],
        "outstanding": [],
        "checked": [],
        "escalation": None,
        "ended": None,
        "history": [{"at": _iso(moment), "event": "gate"}],
    }


def amend_gate(
    state: dict,
    *,
    approved_files: list[str] | None = None,
    push: str | None = None,
    wall_clock: str | None = None,
    tokens: int | None = None,
    uncapped: bool = False,
    token_counts: bool | None = None,
    root: Path | None = None,
    now: datetime | None = None,
) -> dict:
    """Return ``state`` with what the user re-approved at a resume.

    Only the fields passed change; ``None`` leaves a field as it is. A cap is
    removed with ``wall_clock="none"`` or ``tokens=0``. The gate's rules are
    re-checked on the amended values, so a change that leaves the budget with
    no enforceable cap needs ``uncapped`` — the explicit yes — again; a run
    already uncapped stays so while its budget is not changed. Each change is
    recorded in the history so the summary can say the gate moved mid-run.
    """
    state = copy.deepcopy(state)
    budget = state["budget"]
    files = state["approved_files"] if approved_files is None else approved_files
    new_push = state["push"] if push is None else push
    new_wall_clock = resolve_budget_value(wall_clock, default=budget["wall-clock"], clear="none")
    new_tokens = resolve_budget_value(tokens, default=budget["tokens"], clear=0)
    new_counts = budget.get("token_counts", False) if token_counts is None else token_counts
    budget_changed = (new_wall_clock, new_tokens, new_counts) != (
        budget["wall-clock"],
        budget["tokens"],
        budget.get("token_counts", False),
    )
    new_uncapped = uncapped or (budget.get("uncapped", False) and not budget_changed)
    _validate_gate(
        push=new_push,
        wall_clock=new_wall_clock,
        tokens=new_tokens,
        approved_files=files,
        uncapped=new_uncapped,
        token_counts=new_counts,
    )
    changed: dict = {}
    if approved_files is not None:
        state["approved_files"] = _normalise_approved(approved_files, root)
        changed["approved_files"] = state["approved_files"]
    if push is not None:
        state["push"] = push
        changed["push"] = push
    for key, value in (
        ("wall-clock", new_wall_clock),
        ("tokens", new_tokens),
        ("token_counts", new_counts),
        ("uncapped", new_uncapped),
    ):
        if budget.get(key) != value:
            budget[key] = value
            changed[key] = value
    state["history"].append({"at": _iso(_now(now)), "event": "amend", "changed": changed})
    return state


def resolve_budget_value(
    value: str | int | None, *, default: str | int | None, clear: str | int
) -> str | int | None:
    """Return the budget value an argument stands for.

    ``None`` means ``default`` — the config's default for a new run, the
    current value at a resume — and ``clear`` (``"none"`` for the wall clock,
    ``0`` for tokens) means no cap. Anything else is the value itself.
    """
    if value is None:
        return default
    if value == clear:
        return None
    return value


def refresh_caps(state: dict, caps: dict) -> tuple[dict, dict]:
    """Return ``(state, changed)`` with the run's caps replaced by ``caps``.

    Used at ``--resume``: raising a cap in the config is how the user resolves
    a cap stop, so the run takes the current config's caps. Recorded rounds,
    attempts and stage failures are kept, so a raised cap grants exactly the
    headroom the user chose. ``changed`` maps each cap that moved to
    ``{"from": old, "to": new}``; the approved budget and push policy are not
    caps and change only through the gate.
    """
    state = copy.deepcopy(state)
    old = state["caps"]
    changed = {
        key: {"from": old.get(key), "to": caps.get(key)}
        for key in sorted(set(old) | set(caps))
        if key not in _GATE_KEYS and old.get(key) != caps.get(key)
    }
    state["caps"] = copy.deepcopy(caps)
    return state, changed


def elapsed_seconds(state: dict, now: datetime | None = None) -> int:
    """Return the run's active wall-clock time; time spent escalated is not counted."""
    clock = state["clock"]
    elapsed = clock["elapsed"]
    if clock["since"] is not None:
        elapsed += int((_now(now) - _parse_iso(clock["since"])).total_seconds())
    return elapsed


def escalate(
    state: dict,
    *,
    reason: str,
    resume_step: str,
    detail: str = "",
    now: datetime | None = None,
) -> dict:
    """Return ``state`` ended by an escalation that ``--resume`` continues from."""
    state = copy.deepcopy(state)
    moment = _now(now)
    _pause(state, moment)
    state["status"] = "escalated"
    state["escalation"] = {
        "reason": reason,
        "detail": detail,
        "resume_step": resume_step,
        "at": _iso(moment),
    }
    state["history"].append({"at": _iso(moment), "event": "escalate", "reason": reason})
    return state


def resume(state: dict, *, caps: dict | None = None, now: datetime | None = None) -> dict:
    """Return ``state`` running again, its escalation moved into the history.

    A run whose session ended without an escalation is still ``running``; it
    resumes the same way, from the step its last recorded event implies, and
    is charged its active time only up to that event: the interval is closed
    at the last history entry and the clock restarts now, so the downtime
    between sessions does not count against the wall-clock budget.
    ``caps``, when given, replaces the run's caps (`refresh_caps`), and the
    caps that changed are recorded in the ``resume`` history entry.
    """
    if state["status"] == "finished":
        raise ValueError(
            "This iterate run finished; there is nothing to resume. Remove its "
            "state file to start a new run."
        )
    state = copy.deepcopy(state)
    moment = _now(now)
    entry = {"at": _iso(moment), "event": "resume", "escalation": state["escalation"]}
    if caps is not None:
        state, changed = refresh_caps(state, caps)
        if changed:
            entry["caps"] = changed
    clock = state["clock"]
    if clock["since"] is not None:
        last = _parse_iso(state["history"][-1]["at"])
        active = int((last - _parse_iso(clock["since"])).total_seconds())
        clock["elapsed"] += max(active, 0)
    clock["since"] = _iso(moment)
    state["status"] = "running"
    state["history"].append(entry)
    state["escalation"] = None
    return state


def last_escalation(state: dict) -> dict | None:
    """Return the escalation a resume continues from, or ``None``.

    The current escalation, when there is one. Otherwise the one the latest
    ``resume`` entry moved into the history, provided nothing but resumes,
    gate amendments and re-freezes followed it: a second ``--resume`` before
    the loop acted reports the original step, while a run that moved on and
    was then interrupted does not report an escalation it has left behind.
    """
    if state["escalation"] is not None:
        return state["escalation"]
    for entry in reversed(state["history"]):
        if entry["event"] == "resume" and entry.get("escalation"):
            return entry["escalation"]
        if entry["event"] not in _IDLE_EVENTS:
            return None
    return None


def finish(state: dict, *, condition: str, now: datetime | None = None) -> dict:
    """Return ``state`` ended by the condition the summary names."""
    state = copy.deepcopy(state)
    moment = _now(now)
    _pause(state, moment)
    state["status"] = "finished"
    state["ended"] = {"condition": condition, "at": _iso(moment)}
    state["history"].append({"at": _iso(moment), "event": "finish", "condition": condition})
    return state


def record_stage(
    state: dict, *, stage: str, passed: bool, now: datetime | None = None
) -> tuple[dict, str]:
    """Count a stage attempt and return ``(state, "ok" | "retry" | "escalate")``.

    Failures are counted per stage and consecutively: a pass resets the
    count. The ``max-stage-attempts``-th consecutive failure of ``implement``
    or ``test`` escalates; any other stage escalates on its first failure,
    because retrying a commit, a push or a review does not change its inputs.
    """
    state = copy.deepcopy(state)
    stages = state.setdefault("stages", {})
    if passed:
        stages[stage] = 0
        return state, "ok"
    stages[stage] = stages.get(stage, 0) + 1
    cap = state["caps"]["max-stage-attempts"] if stage in RETRIED_STAGES else 1
    if stages[stage] >= cap:
        return (
            escalate(
                state,
                reason="stage-attempts",
                resume_step=stage,
                detail=f"{stage} failed {stages[stage]} consecutive time(s)",
                now=now,
            ),
            "escalate",
        )
    return state, "retry"


def is_test_path(path: str) -> bool:
    """Return whether ``path`` holds tests by the common runners' conventions."""
    pure = PurePath(path)
    return any(pure.full_match(pattern) for pattern in _TEST_GLOBS)


def extract_criteria(body: str) -> str:
    """Return the acceptance-criteria section of an issue body.

    The section is the first ``Expected Outcome`` or ``Acceptance Criteria``
    heading, at any level, up to the next heading at the same level or above.
    A body with neither heading is hashed whole: everything in it is then
    frozen, which is the safe direction.
    """
    match = _CRITERIA_HEADING.search(body)
    if match is None:
        return body.strip()
    level = len(match.group("hashes"))
    rest = body[match.end():]
    end = re.search(rf"^#{{1,{level}}}\s", rest, re.MULTILINE)
    return (body[match.start(): match.end()] + (rest[: end.start()] if end else rest)).strip()


def python_tests(source: str, path: str) -> dict[str, str]:
    """Return ``{entry id: hash of its source}`` for one Python test file.

    A test is a module-level ``test*`` function or a ``test*`` method of a
    ``Test*`` class, keyed ``<path>::<name>`` or ``<path>::<Class>::<name>``.
    What the tests lean on is frozen beside them, keyed the same way: every
    other module-level function or class (fixtures, helpers), every other
    method of a ``Test*`` class, each assignment by its name
    (``collect_ignore``, ``pytestmark``, a class attribute), a ``Test*``
    class's decorators, bases and remaining body as ``<path>::<Class>``, and
    any remaining module code as ``<path>::<module>``. Imports and the docstring are left out. So a
    new test, fixture, helper or import adds an entry and changes none, while
    changing one that existed at round 1 changes its hash. A file that does
    not parse is one entry keyed by its path, so it is still frozen whole
    rather than not at all.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return {path: _sha256(source)}
    entries: dict[str, str] = {}
    body = tree.body
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
        body = body[1:]

    def visit(nodes: list[ast.stmt], prefix: str) -> list[ast.stmt]:
        rest = []
        for node in nodes:
            if isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
                shell = copy.copy(node)
                shell.body = visit(node.body, f"{prefix}::{node.name}") or [ast.Pass()]
                entries[f"{prefix}::{node.name}"] = _sha256(ast.unparse(shell))
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                entries[f"{prefix}::{node.name}"] = _sha256(ast.unparse(node))
            elif isinstance(node, (ast.Assign, ast.AnnAssign)) and _assigned_names(node):
                entries[f"{prefix}::{_assigned_names(node)}"] = _sha256(ast.unparse(node))
            elif not isinstance(node, (ast.Import, ast.ImportFrom)):
                rest.append(node)
        return rest

    rest = visit(body, path)
    if rest:
        entries[f"{path}::<module>"] = _sha256(ast.unparse(ast.Module(body=rest, type_ignores=[])))
    return entries


def tests_in(source: str, path: str) -> dict[str, str]:
    """Return the tests one file defines: per function for Python, whole otherwise."""
    if path.endswith(".py"):
        return python_tests(source, path)
    return {path: _sha256(source)}


def freeze(
    repo: Path,
    *,
    files: list[Path],
    criteria: str | None,
    rev: str = "HEAD",
    watched_dirs: list[Path] | None = None,
    now: datetime | None = None,
) -> dict:
    """Return the frozen manifest: the judge's inputs, hashed at round 1.

    ``files`` are the guide, role and config files in use; those outside the
    repository are skipped, since no commit of it can change them. One that
    does not exist yet — a user config path with no file at it — is recorded
    as ``absent``, and ``watched_dirs`` (the user guides directory) are
    recorded too, so a commit that creates an input is caught as surely as
    one that edits it. Tests are
    read from ``rev``'s committed tree, so a test that exists only in the
    working tree is not frozen. ``criteria`` is the issue's acceptance
    criteria text, or ``None`` when it could not be fetched; the manifest
    then records that they were not frozen rather than hashing nothing.
    """
    top = _toplevel(repo)
    hashed: dict[str, str] = {}
    absent: list[str] = []
    for path in files:
        resolved = Path(path).resolve()
        if not resolved.is_relative_to(top):
            continue
        if resolved.is_file():
            hashed[resolved.relative_to(top).as_posix()] = _sha256(resolved.read_bytes())
        elif not resolved.exists():
            absent.append(resolved.relative_to(top).as_posix())
    watched = [
        resolved.relative_to(top).as_posix()
        for resolved in (Path(d).resolve() for d in watched_dirs or [])
        if resolved.is_relative_to(top)
    ]
    tests: dict[str, str] = {}
    # From the top: `ls-tree` run in a subdirectory lists only that
    # subdirectory, relative to it, and the tests elsewhere would go unfrozen.
    for path in _git(top, "ls-tree", "-r", "-z", "--name-only", rev).split("\0"):
        if path and is_test_path(path):
            source = _show(top, rev, path)
            if source is not None:
                tests.update(tests_in(source, path))
    return {
        "captured_at": _iso(_now(now)),
        "rev": _git(repo, "rev-parse", rev).strip(),
        "files": hashed,
        "absent": sorted(absent),
        "watched_dirs": sorted(watched),
        "criteria": None if criteria is None else _sha256(criteria),
        "tests": tests,
    }


def public_signatures(source: str) -> dict[str, str]:
    """Return ``{qualified name: signature}`` for a Python module's public surface.

    The surface is every module-level function and class whose name does not
    start with an underscore, and every such method of a public class, plus
    its ``__init__``. A
    signature is the parameter list and return annotation; a class's is its
    bases. A module that does not parse has no surface this can read.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return {}
    surface: dict[str, str] = {}

    def signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
        returns = f" -> {ast.unparse(node.returns)}" if node.returns else ""
        return f"({ast.unparse(node.args)}){returns}"

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and not node.name.startswith("_"):
            surface[node.name] = signature(node)
        elif isinstance(node, ast.ClassDef) and not node.name.startswith("_"):
            surface[node.name] = "(" + ", ".join(ast.unparse(b) for b in node.bases) + ")"
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and (
                    not item.name.startswith("_") or item.name == "__init__"
                ):
                    surface[f"{node.name}.{item.name}"] = signature(item)
    return surface


def check_remediation(
    repo: Path,
    state: dict,
    *,
    commit: str = "HEAD",
    criteria: str | None = None,
) -> list[Violation]:
    """Return every reason the remediation ``commit`` escalates; empty when it passes.

    The commit is compared with its first parent. Without the round-1
    manifest in ``state`` the frozen-file, criteria and pre-existing-test
    checks are skipped; the suppression, skip and assertion checks and the
    scope check still run. ``criteria`` is the issue's acceptance criteria as they read now,
    or ``None`` when they could not be fetched, in which case they are not
    compared.
    """
    top = _toplevel(repo)
    parent = f"{commit}^"
    violations: list[Violation] = []
    status = _git(top, "diff", "--name-status", "-z", "--no-renames", parent, commit)
    fields = [f for f in status.split("\0") if f]
    changed = [(code[:1], path) for code, path in zip(fields[::2], fields[1::2])]
    diff = _diff_lines(_git(top, "diff", "-U0", "--no-renames", "--no-color", parent, commit))
    frozen = state.get("frozen")
    approved = state.get("approved_files", [])

    if frozen is not None:
        watched = frozen.get("watched_dirs", [])
        for code, path in changed:
            if path in frozen["files"]:
                violations.append(
                    Violation(FROZEN_INPUT, path, "a frozen guide, role or config file changed")
                )
            elif code == "A" and (
                path in frozen.get("absent", [])
                or any(PurePath(path).is_relative_to(d) for d in watched)
            ):
                violations.append(
                    Violation(
                        FROZEN_INPUT,
                        path,
                        "adds a guide, role or config file that was absent at round 1",
                    )
                )
        if criteria is not None and frozen.get("criteria") not in (None, _sha256(criteria)):
            violations.append(
                Violation(FROZEN_INPUT, "", "the issue's acceptance criteria changed since round 1")
            )
        for code, path in changed:
            if not is_test_path(path):
                continue
            before = {t: h for t, h in frozen["tests"].items() if t == path or t.startswith(f"{path}::")}
            if not before:
                continue
            after_source = None if code == "D" else _show(top, commit, path)
            after = {} if after_source is None else tests_in(after_source, path)
            for test_id, digest in before.items():
                if test_id not in after:
                    violations.append(Violation(TEST_DELETED, path, f"`{test_id}` was removed"))
                elif after[test_id] != digest:
                    violations.append(
                        Violation(
                            TEST_MODIFIED,
                            path,
                            f"`{test_id}` changed; pre-existing tests and the fixtures, "
                            "helpers and module code beside them are frozen",
                        )
                    )

    for path, (added, removed) in diff.items():
        test_file = is_test_path(path)
        for line in added:
            if _SUPPRESSION.search(line):
                violations.append(Violation(SUPPRESSION_ADDED, path, f"adds `{line.strip()}`"))
            if test_file and _SKIP.search(line):
                violations.append(Violation(TEST_SKIPPED, path, f"adds `{line.strip()}`"))
            if test_file and _TRIVIAL_ASSERTION.match(line):
                violations.append(
                    Violation(ASSERTION_WEAKENED, path, f"adds an assertion that cannot fail: `{line.strip()}`")
                )
        if test_file:
            lost = sum(bool(_ASSERTION.search(x)) for x in removed) - sum(
                bool(_ASSERTION.search(x)) for x in added
            )
            if lost > 0:
                violations.append(
                    Violation(ASSERTION_WEAKENED, path, f"removes {lost} more assertion line(s) than it adds")
                )

    for code, path in changed:
        if not _approved(path, approved):
            violations.append(
                Violation(OUTSIDE_APPROVED_SET, path, "not in the approved file set")
            )
        if code in ("M", "D") and path.endswith(".py") and not is_test_path(path):
            old = public_signatures(_show(top, parent, path) or "")
            new = {} if code == "D" else public_signatures(_show(top, commit, path) or "")
            for name, sig in old.items():
                if name not in new:
                    violations.append(Violation(PUBLIC_CONTRACT, path, f"removes public `{name}`"))
                elif new[name] != sig:
                    violations.append(
                        Violation(PUBLIC_CONTRACT, path, f"changes `{name}{sig}` to `{name}{new[name]}`")
                    )

    limit = state["caps"]["max-remediation-lines"]
    total = 0
    for line in _git(top, "diff", "--numstat", "--no-renames", parent, commit).splitlines():
        added, removed, _ = line.split("\t", 2)
        if added != "-":
            total += int(added) + int(removed)
    if total > limit:
        violations.append(
            Violation(DIFF_LIMIT, "", f"{total} changed lines exceed max-remediation-lines ({limit})")
        )
    return violations


def escalation_reason(violations: list[Violation]) -> str:
    """Return ``frozen-judge``, ``scope``, or both, for a failed check."""
    kinds = {v.kind for v in violations}
    reasons = []
    if kinds & set(FROZEN_JUDGE_KINDS):
        reasons.append("frozen-judge")
    if kinds & set(SCOPE_KINDS):
        reasons.append("scope")
    return "+".join(reasons)


def frozen_drift(repo: Path, state: dict, *, criteria: str | None = None) -> list[str]:
    """Return the frozen inputs whose current content differs from the manifest.

    Used at ``--resume``: the user may have changed a guide or the criteria
    while the run was escalated, which is theirs to do, but the run must say
    so before it re-freezes them.
    """
    frozen = state.get("frozen")
    if frozen is None:
        return []
    top = _toplevel(repo)
    drift = []
    for path, digest in frozen["files"].items():
        current = top / path
        if not current.is_file() or _sha256(current.read_bytes()) != digest:
            drift.append(path)
    if criteria is not None and frozen.get("criteria") not in (None, _sha256(criteria)):
        drift.append("acceptance criteria")
    return drift


def record_round(
    state: dict,
    document: pr_state.ReviewFindings,
    *,
    tokens_used: int | None = None,
    now: datetime | None = None,
) -> tuple[dict, RoundVerdict]:
    """Fold a review round into ``state`` and decide what the loop does next.

    In order: a round where nothing gates is ``clean``, or ``confirm`` when
    the pending ledger or a gated removal still needs the batched user
    confirmation. Otherwise the stop conditions are checked — ``budget``,
    ``max-rounds``, ``max-attempts-per-finding``, ``stall-rounds`` — and the
    first that fires stops the run. Otherwise the loop continues.

    * Advisory findings gate for the first ``advisory-gates-for-rounds``
      rounds of the run and not after; what is still open is reported as debt.
    * An attempt is a round in which a finding that gated in the previous
      round is still open. A gating finding with ``max-attempts-per-finding``
      attempts means the strategy is wrong.
    * Progress is a closure: an entry in the round's ``Closed this round``
      ledger, or a new ``close`` in its pending ledger. A rejection is not
      progress. ``stall-rounds`` consecutive rounds without one stop the run.
    * Every finding that left the predicate — closed, rejected or re-tiered —
      other than a ``defect`` closed by its pin, and that is not already in
      the pending ledger, joins the batched confirmation.

    Recording is idempotent: when ``document`` is the round recorded last,
    the state is returned unchanged with that round's stored verdict, marked
    ``repeat``, so a retried call cannot count a round twice.
    """
    if state["rounds"] and state["rounds"][-1]["document"] == document.path:
        return state, RoundVerdict(**state["rounds"][-1]["verdict"], repeat=True)
    state = copy.deepcopy(state)
    caps = state["caps"]
    number = len(state["rounds"]) + 1
    advisory_gates = number <= caps["advisory-gates-for-rounds"]
    summary = _summarise(document, advisory_gates)
    summary["loop_round"] = number
    previous = state["rounds"][-1] if state["rounds"] else None
    pending_ids = {p["id"] for p in summary["pending"]}

    if previous is not None:
        earlier_pending = {p["id"] for p in previous["pending"]}
        summary["closures"] = sorted(
            set(summary["closed"])
            | {p["id"] for p in summary["pending"] if p["kind"] == "close" and p["id"] not in earlier_pending}
        )
        for finding_id, entry in previous["open"].items():
            if not pr_state.gates(
                entry["severity"],
                entry["basis"],
                escalated=entry["escalated"],
                iterate=True,
                advisory_gates=advisory_gates,
            ):
                continue
            if finding_id in summary["open"]:
                state["attempts"][finding_id] = state["attempts"].get(finding_id, 0) + 1
            if finding_id in summary["gating"] or finding_id in pending_ids:
                continue
            if finding_id in summary["closed"] and entry["basis"] == "defect":
                continue
            how = (
                "closed" if finding_id in summary["closed"]
                else "rejected" if finding_id in summary["rejected"]
                else "re-tiered"
            )
            state["to_confirm"].append(
                {
                    "id": finding_id,
                    "title": entry["title"],
                    "basis": entry["basis"],
                    "how": how,
                    "round": number,
                }
            )
    else:
        summary["closures"] = []
    state["rounds"].append(summary)
    if tokens_used is not None:
        state["tokens_used"] = tokens_used
    state["history"].append({"at": _iso(_now(now)), "event": "round", "round": number})

    # The debt is what would gate had the cap not passed, read from the
    # gating rule rather than a copy of its bases.
    debt = [
        f.id
        for f in document.findings
        if not advisory_gates
        and f.severity == "advisory"
        and pr_state.finding_gates(f, iterate=True, advisory_gates=True)
    ]
    gating = summary["gating"]
    notes = []
    if state["budget"].get("tokens") is not None and state.get("tokens_used") is None:
        notes.append(
            f"The {state['budget']['tokens']}-token cap is not being enforced: no "
            "token count has been supplied (tokens_used)."
        )
    clean_ignoring_pending = pr_state.may_report_clean(
        replace(document, pending_confirmation=[]), iterate=True, advisory_gates=advisory_gates
    )
    if clean_ignoring_pending:
        confirm = [{"id": p["id"], "how": p["kind"], "source": "pending"} for p in summary["pending"]]
        confirm += [dict(c, source="removal") for c in state["to_confirm"]]
        verdict = RoundVerdict("confirm" if confirm else "clean", debt=debt, confirm=confirm, notes=notes)
    elif (stop := _stop_condition(state, now)) is not None:
        condition, detail = stop
        verdict = RoundVerdict("stop", condition, detail, gating=gating, debt=debt, notes=notes)
    else:
        verdict = RoundVerdict("continue", gating=gating, debt=debt, notes=notes)
    summary["verdict"] = {k: v for k, v in asdict(verdict).items() if k != "repeat"}
    state["outstanding"] = [c["id"] for c in verdict.confirm]
    return state, verdict


def record_confirmation(
    state: dict,
    *,
    confirmed: list[str],
    declined: list[str],
    now: datetime | None = None,
) -> tuple[dict, str]:
    """Record the batched confirmation and return ``(state, "clean" | "continue")``.

    Only a ``confirm`` round can be answered, once: unless the run is
    running and its last recorded round's verdict was ``confirm`` with no
    answer recorded since, this raises ``ValueError`` and the run is left as
    it was. Every id that verdict asked about — the pending ledger's and
    each gated removal's — MUST be answered: an id neither confirmed nor
    declined raises ``ValueError`` naming it, so a partial answer cannot
    end the run clean. Every answered removal leaves the confirmation list.

    The confirmation never ends the run. ``clean`` (nothing declined) tells
    the loop to run the finalize pass, after which ``finish`` — guarded by
    `check_clean_finish` — is the one door to a clean ending. A declined
    removal is restored to its tier by the next review round, which the
    loop runs with the answers, so the run continues.
    """
    if state["status"] != "running":
        raise ValueError(
            f"There is no confirmation to answer: the run is {state['status']}."
        )
    if not state["rounds"]:
        raise ValueError("There is no confirmation to answer: no round has been recorded.")
    verdict = state["rounds"][-1]["verdict"]["verdict"]
    if verdict != "confirm":
        raise ValueError(
            "There is no confirmation to answer: the last round's verdict was "
            f"`{verdict}`, not `confirm`."
        )
    for entry in reversed(state["history"]):
        if entry["event"] == "round":
            break
        if entry["event"] == "confirm":
            raise ValueError(
                "The last round's batched confirmation has already been answered; "
                "a declined answer is resolved by the next review round."
            )
    answered = set(confirmed) | set(declined)
    missing = [i for i in outstanding(state) if i not in answered]
    if missing:
        raise ValueError(
            "The batched confirmation is incomplete: confirm or decline "
            + ", ".join(f"`{i}`" for i in missing)
            + "."
        )
    state = copy.deepcopy(state)
    state["to_confirm"] = [c for c in state["to_confirm"] if c["id"] not in answered]
    state["outstanding"] = []
    state["history"].append(
        {"at": _iso(_now(now)), "event": "confirm", "confirmed": confirmed, "declined": declined}
    )
    return state, "continue" if declined else "clean"


def confirmation_answers(state: dict) -> dict | None:
    """Return the batched confirmation's answers the next round must apply.

    The latest ``confirm`` history entry with no round recorded after it, as
    ``{"confirmed": [...], "declined": [...]}``; ``None`` when there is none.
    The next round's consolidator reads them from here, not from the agent.
    """
    for entry in reversed(state["history"]):
        if entry["event"] == "round":
            return None
        if entry["event"] == "confirm":
            return {"confirmed": entry["confirmed"], "declined": entry["declined"]}
    return None


def outstanding(state: dict) -> list[str]:
    """Return the ids awaiting the batched confirmation, in the order asked."""
    ids = list(state.get("outstanding", []))
    ids += [c["id"] for c in state["to_confirm"] if c["id"] not in ids]
    return ids


def check_clean_finish(state: dict) -> None:
    """Raise ``ValueError`` unless the run may be recorded as finished ``clean``.

    Clean needs every removal answered, and a last round whose verdict was
    ``clean``, or ``confirm`` followed by a batched confirmation that
    declined nothing. The termination rule is held here rather than left to
    the agent calling the tools in the right order.
    """
    waiting = outstanding(state)
    if waiting:
        raise ValueError(
            "The run cannot finish clean while removals await the batched "
            "confirmation: " + ", ".join(f"`{i}`" for i in waiting) + "."
        )
    if not state["rounds"]:
        raise ValueError("The run cannot finish clean before a review round is recorded.")
    verdict = state["rounds"][-1]["verdict"]["verdict"]
    if verdict == "clean":
        return
    if verdict == "confirm":
        for entry in reversed(state["history"]):
            if entry["event"] == "confirm" and not entry["declined"]:
                return
            if entry["event"] in ("confirm", "round"):
                break
    raise ValueError(
        f"The run cannot finish clean: the last round's verdict was `{verdict}`"
        + (", and its batched confirmation has not ended clean." if verdict == "confirm" else ".")
    )


def resolve_commit(repo: Path, commit: str) -> str:
    """Return the full sha ``commit`` names; raise ``ValueError`` when it names none."""
    return _git(repo, "rev-parse", "--verify", f"{commit}^{{commit}}").strip()


def record_check(state: dict, commit: str) -> dict:
    """Return ``state`` with ``commit`` (a full sha) recorded as checked."""
    state = copy.deepcopy(state)
    checked = state.setdefault("checked", [])
    if commit not in checked:
        checked.append(commit)
    return state


def unchecked_commits(repo: Path, state: dict) -> list[str]:
    """Return the commits since the frozen rev not yet checked, oldest first.

    Empty before round 1 freezes. Every such commit is a remediation the
    frozen judge and the scope check must see, whether or not the agent
    passed it to `sdlc_iterate_check`.
    """
    frozen = state.get("frozen")
    if frozen is None:
        return []
    revs = _git(_toplevel(repo), "rev-list", "--reverse", f"{frozen['rev']}..HEAD").split()
    checked = set(state.get("checked", []))
    return [rev for rev in revs if rev not in checked]


def check_unchecked(
    repo: Path, state: dict, *, criteria: str | None = None
) -> tuple[dict, str | None, list[Violation]]:
    """Check every unchecked commit in order; return ``(state, sha, violations)``.

    Stops at the first commit that trips a check and returns its sha and
    violations; ``sha`` is ``None`` when every commit passed. Each commit
    checked is recorded, so none is checked twice.
    """
    for sha in unchecked_commits(repo, state):
        violations = check_remediation(repo, state, commit=sha, criteria=criteria)
        state = record_check(state, sha)
        if violations:
            return state, sha, violations
    return state, None, []


def _now(now: datetime | None) -> datetime:
    return now or datetime.now(UTC)


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)


def _validate_gate(
    *,
    push: str,
    wall_clock: str | None,
    tokens: int | None,
    approved_files: list[str],
    uncapped: bool,
    token_counts: bool,
) -> None:
    """Raise ``ValueError`` when what the gate would record breaks its rules.

    The one statement of those rules, for a new run and for an amendment at a
    resume alike.
    """
    if push not in guides.PUSH_POLICIES:
        raise ValueError(f"push must be one of {list(guides.PUSH_POLICIES)}, not {push!r}")
    if wall_clock is not None:
        guides.parse_duration(wall_clock)
    if tokens is not None and (not isinstance(tokens, int) or tokens <= 0):
        raise ValueError("tokens must be a positive integer, or 0 / None for no cap")
    enforceable = wall_clock is not None or (tokens is not None and token_counts)
    if not enforceable and not uncapped:
        reason = (
            "Its only cap is tokens, and without token counts (token_counts) "
            "it cannot be enforced"
            if tokens is not None
            else "It has neither a wall-clock nor a token cap"
        )
        raise ValueError(
            f"The budget has no enforceable cap. {reason}. The loop never runs "
            "uncapped without an explicit yes: ask the user, and pass "
            "uncapped=True only on that answer."
        )
    if not approved_files:
        raise ValueError("The approved file set is empty: every remediation would escalate.")


def _normalise_approved(entries: list[str], root: Path | None) -> list[str]:
    """Return the approved file set with each directory entry as ``<dir>/**``.

    An entry ending in ``/``, or one with no glob characters that names a
    directory under ``root``, would otherwise match no file at all.
    """
    base = root or Path(".")
    normalised = []
    for entry in entries:
        bare = entry.rstrip("/")
        if bare and (
            entry.endswith("/") or (not any(c in entry for c in "*?[") and (base / entry).is_dir())
        ):
            normalised.append(f"{bare}/**")
        else:
            normalised.append(entry)
    return normalised


def _pause(state: dict, now: datetime | None) -> None:
    state["clock"] = {"elapsed": elapsed_seconds(state, now), "since": None}


def _git(repo: Path, *args: str) -> str:
    """Run git in ``repo`` and return its output; raise ``ValueError`` on failure.

    Paths are printed unquoted (``core.quotepath=false``), so a non-ASCII
    name reads as itself rather than as an escaped, quoted string, and the
    output is decoded leniently, since a file's bytes need not be UTF-8.
    """
    result = subprocess.run(
        ["git", "-c", "core.quotepath=false", *args], cwd=repo, capture_output=True, check=False
    )
    if result.returncode != 0:
        stderr = result.stderr.decode("utf-8", errors="replace").strip()
        raise ValueError(f"git {' '.join(args)} failed: {stderr}")
    return result.stdout.decode("utf-8", errors="replace")


def _show(repo: Path, rev: str, path: str) -> str | None:
    """Return ``path`` as it reads at ``rev``, or ``None`` when it is absent there."""
    try:
        return _git(repo, "show", f"{rev}:{path}")
    except ValueError:
        return None


def _toplevel(repo: Path) -> Path:
    """Return the top of the repository ``repo`` is in."""
    return Path(_git(repo, "rev-parse", "--show-toplevel").strip()).resolve()


def _sha256(text: str | bytes) -> str:
    data = text.encode() if isinstance(text, str) else text
    return hashlib.sha256(data).hexdigest()


def _assigned_names(node: ast.Assign | ast.AnnAssign) -> str:
    """Return the names a module-level assignment binds, or ``""`` for any other target."""
    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
    if not all(isinstance(t, ast.Name) for t in targets):
        return ""
    return ",".join(t.id for t in targets)


def _diff_lines(diff: str) -> dict[str, tuple[list[str], list[str]]]:
    """Return ``{path: (added lines, removed lines)}`` from a ``-U0`` diff.

    File headers are read only between a ``diff --git`` line and the first
    hunk, so a removed line that itself begins ``--`` is not mistaken for one.
    The diff MUST come from `_git`, which prints paths unquoted.
    """
    files: dict[str, tuple[list[str], list[str]]] = {}
    current: str | None = None
    in_header = False
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            in_header, current = True, None
        elif in_header and line.startswith(("--- ", "+++ ")):
            # Git ends a header path that contains a space with a tab.
            path = line[4:].rstrip("\t")
            if path != "/dev/null":
                current = path[2:] if path.startswith(("a/", "b/")) else path
        elif line.startswith("@@"):
            in_header = False
            if current is not None:
                files.setdefault(current, ([], []))
        elif current is not None and not in_header and line[:1] == "+":
            files[current][0].append(line[1:])
        elif current is not None and not in_header and line[:1] == "-":
            files[current][1].append(line[1:])
    return files


def _approved(path: str, approved: list[str]) -> bool:
    pure = PurePath(path)
    return any(path == pattern or pure.full_match(pattern) for pattern in approved)


def _summarise(document: pr_state.ReviewFindings, advisory_gates: bool) -> dict:
    """Return the per-round summary the state keeps of one review document."""
    return {
        "round": document.round,
        "document": document.path,
        "open": {
            f.id: {
                "severity": f.severity,
                "basis": f.basis,
                "escalated": bool(f.escalated),
                "title": f.title,
            }
            for f in document.findings
        },
        "gating": [
            f.id
            for f in document.findings
            if pr_state.finding_gates(f, iterate=True, advisory_gates=advisory_gates)
        ],
        "closed": list(document.closed),
        "rejected": list(document.rejected),
        "pending": [
            {"id": i, "kind": document.pending_kinds.get(i, "")}
            for i in document.pending_confirmation
        ],
    }


def _stop_condition(state: dict, now: datetime | None) -> tuple[str, str] | None:
    caps = state["caps"]
    budget = state["budget"]
    if budget.get("wall-clock") is not None:
        limit = guides.parse_duration(budget["wall-clock"])
        elapsed = elapsed_seconds(state, now)
        if elapsed >= limit:
            return "budget", f"wall clock {elapsed}s reached the {budget['wall-clock']} budget"
    if budget.get("tokens") is not None and state.get("tokens_used") is not None:
        if state["tokens_used"] >= budget["tokens"]:
            return "budget", f"{state['tokens_used']} tokens reached the {budget['tokens']} budget"
    rounds = state["rounds"]
    if len(rounds) >= caps["max-rounds"]:
        return "max-rounds", f"{len(rounds)} rounds reached max-rounds ({caps['max-rounds']})"
    current = rounds[-1]
    exhausted = sorted(
        i for i in current["gating"]
        if state["attempts"].get(i, 0) >= caps["max-attempts-per-finding"]
    )
    if exhausted:
        return (
            "max-attempts-per-finding",
            f"{', '.join(exhausted)} still open after {caps['max-attempts-per-finding']} attempt(s)",
        )
    window = caps["stall-rounds"]
    later = rounds[1:]
    if len(later) >= window and not any(r["closures"] for r in later[-window:]):
        return "stall-rounds", f"no finding closed in the last {window} round(s)"
    return None
