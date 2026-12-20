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
  ``max-remediation-lines`` escalates, unless the run is hands-off
  (``auto_accept``), when the agent decides it and records the decision
  (`record_auto_accept`); the frozen judge and the caps escalate either way.
* **Overrides** — a run may override any cap in
  ``guides.ITERATE_OVERRIDE_KEYS`` at its gate (`apply_overrides`); the
  override is a gate answer, kept across a resume, never a config edit.
* **Stop conditions** — after each review round: ``budget``, ``max-rounds``,
  ``regression-trip``, ``displaced-problem``, ``max-attempts-per-finding`` and
  ``stall-rounds``, with ``advisory-gates-for-rounds`` deciding whether
  advisories still gate. An optional same-code control round
  (``iterate.control-round``) measures the reviewers' recall noise as a
  ``noise_floor`` that calibrates ``stall-rounds`` and the latent release;
  it is recorded but not counted.
* **Token spend** — `token_spend` counts what the run's sessions and
  their subagents spent from Claude Code's transcripts, weighted per usage
  field, so ``budget.tokens`` is enforced without the agent reporting a
  count; a supplied ``tokens_used`` still wins.
* **Attribution** — each round's findings carry the origin the consolidator
  recorded (`attribution`); a round's new regressions plan reverts (revert on
  regression, the balloon guard), and ``latent`` findings are recall noise
  that no stop condition reading findings counts.
"""

from __future__ import annotations

import ast
import copy
import glob
import hashlib
import json
import os
import re
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePath
from types import MappingProxyType

from sdlc import attribution, guides, pr_state
from sdlc.dispatch_record import write_json

STATE_ROOT = Path(".sdlc/iterate")

# How many reviewers per role every review of an iterate run starts with.
REVIEWERS_PER_ROLE = 2

# The origin-based caps' defaults, for a state written before they existed;
# a resume refreshes the caps from the config, which always carries them.
DEFAULT_REGRESSION_FLOOR = 2
DEFAULT_REGRESSION_BUDGET = 1.0
DEFAULT_CHURN_SHARE = 0.5
# The loop round from which a new latent finding whose basis is not `defect`
# or `criterion` is released, when the config predates the key.
DEFAULT_LATENT_RELEASE_FROM_ROUND = 3
# The bases whose latent findings are never released from gating.
_UNRELEASED_BASES = ("defect", "criterion")

# The dispositions a control round's flips are counted under: a seeded
# finding the control closed, rejected or re-tiered on unchanged code.
FLIP_DISPOSITIONS = ("close", "reject", "re-tier")
# The noise marks a round's new latents carry against a comparable floor.
WITHIN_NOISE = "within noise"
ABOVE_NOISE = "above noise"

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

# The usage fields a transcript records per request, and the weight each
# carries in the run's token spend: a cache read costs a twentieth of an
# input token, a cache write a quarter more, an output token five times
# (auto-optimize's `TOKEN_WEIGHTS`). Transcripts under-record output.
TOKEN_WEIGHTS = MappingProxyType(
    {
        "input_tokens": 1.0,
        "cache_creation_input_tokens": 1.25,
        "cache_read_input_tokens": 0.05,
        "output_tokens": 5.0,
    }
)
# The roles a run's token spend is split into: the session's own thread,
# the review rounds' reviewer subagents, and every other subagent.
TOKEN_ROLES = ("main", "reviewers", "other")
# The environment variable naming the Claude Code session, and the one
# naming its configuration directory, which holds `projects/`.
SESSION_ENV = "CLAUDE_CODE_SESSION_ID"
CONFIG_DIR_ENV = "CLAUDE_CONFIG_DIR"
# Phrases that narrate the loop rather than describe the code: the review's
# vocabulary and step 9.1's narration opener. Matched case-insensitively at
# word boundaries in every added line and commit message (`residue`).
RESIDUE_PHRASES = (
    "per review",
    "per the review",
    "review round",
    "review finding",
    "fixed per",
    "as the reviewer",
    "now we",
)
# Commit-message lines the lint never reads: the trailers the loop writes on
# purpose (`commit.md`, `sdlc_iterate_revert`), which are the record a reader
# of `git log` uses to find the review.
RESIDUE_TRAILERS = ("Remediates:", "Pin:", "Reverts:")
RESIDUE_KINDS = ("id", "phrase", "path")
# The subject prefixes git's autosquash reads (`strip_squash_prefixes`).
SQUASH_PREFIXES = ("fixup! ", "amend! ", "squash! ")

# The caps the run's state snapshots at the gate and refreshes at a resume.
# `budget`, `push` and `models` are excluded from the refresh report: the run
# enforces what the user approved at the gate, recorded under `budget`,
# `push` and `models`, and only `sdlc_iterate_gate` changes those.
_GATE_KEYS = ("budget", "push", "models")

# Hands-off mode (`auto_accept`): the conflicts the agent may resolve itself,
# each with the decisions it may record (`record_auto_accept`). A cap or the
# frozen judge is not a kind, so neither can be recorded as resolved.
AUTO_ACCEPT_DECISIONS = MappingProxyType(
    {
        "scope": ("accepted", "reverted"),
        "churn": ("accepted", "dropped"),
        "no-remediation": ("applied",),
        "no-alternative": ("applied",),
        "revert-conflict": ("resolved",),
        "autosquash-conflict": ("resolved",),
        "unexpected-skill": ("resolved",),
        "residue": ("accepted",),
        "confirm": ("confirmed", "declined"),
    }
)
# The kinds decided during the finalize pass, after the last review round:
# no later round can review them, so they are listed in the summary and the
# PR description only.
FINALIZE_KINDS = ("residue", "autosquash-conflict")
# The decisions that undo the change they decide, leaving nothing to review.
UNDOING_DECISIONS = ("reverted", "dropped")

# A model the agent names for its own session: a transcript's `message.model`
# (`claude-opus-5-5`) or an alias (`opus`). Any id of `pr_state.MODEL_NAME`'s
# shape otherwise, since the server cannot know every model id.
_MODEL_NAME = re.compile(pr_state.MODEL_NAME)

# Claude Code writes `<synthetic>` as `message.model` on records no model
# produced; they name no model.
_SYNTHETIC_MODEL = "<synthetic>"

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
# A Claude Code session id: a UUID, so letters, digits and `-`. Anything
# else is refused where an id enters the state, and is never a glob.
_SESSION_ID = re.compile(r"[A-Za-z0-9-]+")


class TranscriptsUnavailable(ValueError):
    """The run's token spend cannot be counted from its transcripts.

    Raised rather than a zero count: a session recorded with no transcript,
    or a transcript that cannot be read, would otherwise read as nothing
    spent and let the token cap pass.
    """


@dataclass(frozen=True)
class TranscriptModels:
    """The models a run's transcripts record, read once (`transcript_models`).

    ``main`` is ``(at, model)`` for each assistant record of every recorded
    session's main transcript; ``subagents`` is, for each subagent
    transcript, its name and description (`_agent_labels`) with its own
    ``(at, model)`` records. Unwindowed: each reader applies its own window.
    """

    main: list[tuple[datetime, str]]
    subagents: list[tuple[list[str], list[tuple[datetime, str]]]]


@dataclass(frozen=True)
class TokenSpend:
    """What a run's sessions and their subagents spent, from the transcripts.

    ``weighted`` is the sum of each usage field times its `TOKEN_WEIGHTS`
    weight, rounded; ``raw`` the unweighted total per field. ``turns``
    counts requests, ``rebuilds`` the turns after a transcript's first
    whose cache write is over half its context. ``by_role`` is the weighted
    total per `TOKEN_ROLES` role. ``models`` is what the same pass read of
    the transcripts' models, for `round_models`; ``None`` when not read.
    """

    weighted: int
    raw: dict[str, int]
    turns: int
    rebuilds: int
    by_role: dict[str, int]
    models: TranscriptModels | None = None


@dataclass(frozen=True)
class _TranscriptCost:
    """What one transcript spent inside the run's windows (`_cost`).

    The measures of `TokenSpend`, with ``weighted`` unrounded: `token_spend`
    rounds once per role.
    """

    turns: int
    weighted: float
    raw: dict[str, int]
    rebuilds: int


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
    confirmation must run before the run may report clean), ``clean``,
    ``stop``, or ``control`` for a same-code control round, which is recorded
    but not counted. ``condition`` names the stop condition when it is
    ``stop``.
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
    # The reverts the round's new regressions call for (`attribution.plan_reverts`).
    reverts: list[dict] = field(default_factory=list)
    # New `latent` findings: recall noise, reported as a review-quality metric.
    latent: list[str] = field(default_factory=list)
    # Open deferrals (`pr_state.is_deferral`): unconfirmed defects that do
    # not gate and wait for the batched confirmation.
    deferred: list[str] = field(default_factory=list)
    # `within noise` or `above noise` when the round has new latents and the
    # run has a noise floor of the same composition; `None` otherwise.
    noise: str | None = None
    # True when the round was already recorded and this is its stored verdict.
    repeat: bool = False


@dataclass(frozen=True)
class ResidueHit:
    """One trace of the loop in the finalized branch: its kind, the text matched, and where.

    ``kind`` is one of `RESIDUE_KINDS`; ``where`` is ``<path>:<line>`` for an
    added line, ``commit <sha7>`` for a commit message and ``body:<line>``
    for a text checked on its own (`residue_in_text`); ``text`` is the line,
    stripped.
    """

    kind: str
    match: str
    where: str
    text: str

    def render(self) -> str:
        line = self.text if len(self.text) <= 120 else self.text[:119] + "…"
        return f"{self.where}: {self.kind} `{self.match}` — {line}"


def state_path(issue_number: int, state_root: Path = STATE_ROOT) -> Path:
    """Return the state file of ``issue_number``'s run under the state directory ``state_root``."""
    return Path(state_root) / f"issue-#{issue_number}" / "state.json"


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
    write_json(path, state, prefix=".state.")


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
    unreadable: Iterable[str] | None = None,
    session: str | None = None,
    control_round: bool = False,
    models: Mapping[str, str] | None = None,
    model: str | None = None,
    auto_accept: bool = False,
    overrides: Mapping | None = None,
    root: Path | None = None,
    now: datetime | None = None,
) -> dict:
    """Return the state the up-front gate's approval starts a run with.

    ``caps`` is the merged ``iterate`` config section; ``wall_clock``,
    ``tokens`` and ``push`` are what the user approved, which may differ from
    the config's defaults. A token cap is enforced from the run's Claude
    Code transcripts (`token_spend`) when a session is recorded and
    ``unreadable`` (`unreadable_transcripts`) names none of its sessions —
    ``None`` when the transcripts were not looked for — or from the count
    the agent reports at each round when ``token_counts`` says it can; with
    neither, a budget whose only cap is tokens counts as uncapped, and the
    refusal names the sessions in ``unreadable``. ``session`` is the Claude
    Code session that drives the run, the first of ``sessions``; one that is
    not a session id raises ``ValueError``.
    ``control_round`` is whether the user approved the same-code control
    round, which costs one review round (`check_control`). ``models`` is
    what the user approved for ``reviewer`` and ``remediator``, each key
    missing from it taken from ``caps["models"]`` (else ``inherit``); and
    ``model`` the session's model as the agent names it, which the rounds
    record when no transcript says (`round_models`). ``auto_accept`` is
    hands-off mode, which the user approved with an explicit yes, and
    ``overrides`` the caps this run overrides, validated as the config is
    (`guides.validate_overrides`) and applied over ``caps``.
    Raises ``ValueError`` on a budget with no enforceable cap unless
    ``uncapped`` is set — the loop never runs uncapped without an explicit
    yes — and on an empty approved file set, which would make every
    remediation escalate. Directory entries in the approved set are
    normalised to ``<dir>/**`` against ``root`` (default: the working
    directory), so approving ``src/sdlc/`` approves the files under it.
    """
    unreadable = None if unreadable is None else list(unreadable)
    overrides = dict(overrides or {})
    guides.validate_overrides(overrides)
    sessions = sessions_with([], session)
    transcripts = _transcripts_readable(sessions, unreadable)
    _validate_gate(
        push=push,
        wall_clock=wall_clock,
        tokens=tokens,
        approved_files=approved_files,
        uncapped=uncapped,
        token_counts=token_counts,
        transcripts=bool(transcripts),
        unreadable=unreadable or (),
        models=models,
        model=model,
    )
    moment = _now(now)
    return {
        "issue": issue_number,
        "status": "running",
        "started_at": timestamp(moment),
        "approved_files": _normalise_approved(approved_files, root),
        "push": push,
        "budget": {
            "wall-clock": wall_clock,
            "tokens": tokens,
            "uncapped": uncapped,
            "token_counts": token_counts,
            "transcripts": bool(transcripts),
            "control-round": control_round,
        },
        "caps": apply_overrides(caps, overrides),
        "overrides": overrides,
        "auto_accept": bool(auto_accept),
        # Hands-off decisions (`record_auto_accept`), in the order made.
        "auto_accepted": [],
        "models": approved_models(caps, models),
        "session_model": model,
        "clock": {"elapsed": 0, "since": timestamp(moment)},
        "tokens_used": None,
        "tokens_source": None,
        "sessions": sessions,
        "frozen": None,
        # The base the `finalize` event recorded, which the residue lint
        # (`resolve_base`) reads from; a state written before it has no key.
        "finalize_base": None,
        "rounds": [],
        "attempts": {},
        "stages": {},
        "to_confirm": [],
        "outstanding": [],
        "checked": [],
        "pending_reverts": [],
        "reverts": [],
        "churn": [],
        # The graph tool's auto-update record (`facets.suppress_auto_update`),
        # filled in when the state is first saved.
        "graph": None,
        "escalation": None,
        "ended": None,
        "history": [
            {
                "at": timestamp(moment),
                "event": "gate",
                **({"auto_accept": True} if auto_accept else {}),
                **({"overrides": overrides} if overrides else {}),
            }
        ],
    }


def apply_overrides(caps: Mapping, overrides: Mapping | None) -> dict:
    """Return a copy of ``caps`` with one run's ``overrides`` applied over it."""
    return {**copy.deepcopy(dict(caps)), **copy.deepcopy(dict(overrides or {}))}


def amend_gate(
    state: dict,
    *,
    approved_files: list[str] | None = None,
    push: str | None = None,
    wall_clock: str | None = None,
    tokens: int | None = None,
    uncapped: bool = False,
    token_counts: bool | None = None,
    unreadable: Iterable[str] | None = None,
    session: str | None = None,
    control_round: bool | None = None,
    models: Mapping[str, str] | None = None,
    model: str | None = None,
    caps: Mapping | None = None,
    auto_accept: bool | None = None,
    overrides: Mapping | None = None,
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
    ``session`` adds a session that drives the run (`add_session`), and
    ``unreadable`` names the sessions, this one included, whose transcript
    is missing or unreadable (`unreadable_transcripts`): the transcripts are
    readable when it names none and a session is recorded, and ``None``
    keeps the recorded answer. ``models`` changes the ``reviewer`` or
    ``remediator`` it names, and ``model`` the session's model.
    ``auto_accept`` turns hands-off mode on or off. ``overrides`` replaces
    the run's overrides as a whole (``{}`` clears them): a key it sets is
    written into the caps, and a key it drops falls back to ``caps``, the
    config's ``iterate`` section as it is now (else the run's current value).
    """
    unreadable = None if unreadable is None else list(unreadable)
    if overrides is not None:
        overrides = dict(overrides)
        guides.validate_overrides(overrides)
    state = copy.deepcopy(state)
    added = add_session(state, session)
    budget = state["budget"]
    files = state["approved_files"] if approved_files is None else approved_files
    new_push = state["push"] if push is None else push
    new_wall_clock = resolve_budget_value(wall_clock, default=budget["wall-clock"], clear="none")
    new_tokens = resolve_budget_value(tokens, default=budget["tokens"], clear=0)
    new_counts = budget.get("token_counts", False) if token_counts is None else token_counts
    observed = _transcripts_readable(state.get("sessions") or [], unreadable)
    new_transcripts = budget.get("transcripts", False) if observed is None else observed
    # Whether a transcript is readable is a fact the gate observes, not
    # something the user approved: it does not void an explicit yes.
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
        transcripts=new_transcripts,
        unreadable=unreadable or (),
        models=models,
        model=model,
    )
    changed: dict = {}
    if approved_files is not None:
        state["approved_files"] = _normalise_approved(approved_files, root)
        changed["approved_files"] = state["approved_files"]
    if push is not None:
        state["push"] = push
        changed["push"] = push
    run_models = recorded_models(state)
    for key, value in (models or {}).items():
        if run_models.get(key) != value:
            run_models[key] = value
            changed[f"{key}_model"] = value
    state["models"] = run_models
    if model is not None and state.get("session_model") != model:
        state["session_model"] = model
        changed["model"] = model
    if auto_accept is not None and bool(state.get("auto_accept")) != auto_accept:
        state["auto_accept"] = auto_accept
        state.setdefault("auto_accepted", [])
        changed["auto_accept"] = auto_accept
    if overrides is not None and (state.get("overrides") or {}) != overrides:
        run_caps = state["caps"]
        for key in set(state.get("overrides") or {}) - set(overrides):
            if caps is not None and key in caps:
                run_caps[key] = copy.deepcopy(caps[key])
        run_caps.update(copy.deepcopy(overrides))
        state["overrides"] = overrides
        changed["overrides"] = overrides
    if control_round is not None and budget.get("control-round", False) != control_round:
        budget["control-round"] = control_round
        changed["control-round"] = control_round
    for key, value in (
        ("wall-clock", new_wall_clock),
        ("tokens", new_tokens),
        ("token_counts", new_counts),
        ("transcripts", new_transcripts),
        ("uncapped", new_uncapped),
    ):
        if budget.get(key) != value:
            budget[key] = value
            changed[key] = value
    if added:
        changed["session"] = session
    state["history"].append({"at": timestamp(now), "event": "amend", "changed": changed})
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


def approved_models(caps: Mapping, models: Mapping[str, str] | None) -> dict[str, str]:
    """Return the ``reviewer`` and ``remediator`` models a run records at its gate.

    Each is what the user approved in ``models``, else the config's
    ``iterate.models`` value in ``caps``, else ``inherit``.
    """
    configured = caps.get("models") or {}
    models = models or {}
    return {
        key: models.get(key) or configured.get(key) or "inherit"
        for key in guides.ITERATE_MODEL_KEYS
    }


def recorded_models(state: dict) -> dict[str, str]:
    """Return a copy of the models a run's gate recorded, else the defaults its caps give (`approved_models`)."""
    return dict(state.get("models") or approved_models(state["caps"], None))


def model_alias(model: str | None) -> str | None:
    """Return the Agent-tool alias a model id belongs to, else the id itself.

    ``claude-sonnet-5-5`` is ``sonnet``; ``inherit``, an unknown id and
    ``None`` are returned unchanged. Rounds are compared by alias, so a
    reviewer set to ``opus`` and a session whose transcript says
    ``claude-opus-5-5`` fall in one group.
    """
    if not model:
        return None
    lowered = model.lower()
    return next((alias for alias in guides.MODEL_ALIASES if alias in lowered), model)


def refresh_caps(state: dict, caps: dict) -> tuple[dict, dict]:
    """Return ``(state, changed)`` with the run's caps replaced by ``caps``.

    Used at ``--resume``: raising a cap in the config is how the user resolves
    a cap stop, so the run takes the current config's caps. Recorded rounds,
    attempts and stage failures are kept, so a raised cap grants exactly the
    headroom the user chose. ``changed`` maps each cap that moved to
    ``{"from": old, "to": new}``; the approved budget and push policy are not
    caps and change only through the gate. The run's ``overrides`` are
    applied over ``caps`` first, so an overridden cap keeps its override
    whatever the config now says and is never reported as changed.
    """
    state = copy.deepcopy(state)
    caps = apply_overrides(caps, state.get("overrides"))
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


def active_intervals(state: dict, now: datetime | None = None) -> list[tuple[datetime, datetime]]:
    """Return the run's active windows, the time `elapsed_seconds` charges.

    Read from the history: the gate opens the first window, an escalation
    or the finish closes one, and a resume opens the next — closing a
    window a session left open at the entry before it, as `resume` charges
    the clock. A window still open ends at ``now``.
    """
    windows: list[tuple[datetime, datetime]] = []
    opened: datetime | None = None
    previous: datetime | None = None
    for entry in state["history"]:
        at = _parse_iso(entry["at"])
        event = entry["event"]
        if event == "gate" and opened is None and not windows:
            opened = at
        elif event in ("escalate", "finish") and opened is not None:
            windows.append((opened, at))
            opened = None
        elif event == "resume":
            if opened is not None and previous is not None:
                windows.append((opened, max(previous, opened)))
            opened = at
        previous = at
    if opened is not None:
        windows.append((opened, max(_now(now), opened)))
    return windows


def render_tokens(count: int, source: str | None) -> str:
    """Render a token count with its source, as the round tool's verdict names it.

    ``<n> weighted (transcripts)`` for a transcript count, ``<n> (reported)``
    for one the agent supplied, a bare ``<n>`` for a state written before
    the source was recorded.
    """
    if source == "transcripts":
        return f"{count} weighted (transcripts)"
    if source == "reported":
        return f"{count} (reported)"
    return str(count)


def projects_dir(environ: Mapping[str, str] | None = None) -> Path:
    """Return the directory Claude Code keeps its session transcripts under.

    ``$CLAUDE_CONFIG_DIR/projects``, else ``~/.claude/projects``.
    """
    environ = os.environ if environ is None else environ
    config = environ.get(CONFIG_DIR_ENV)
    return (Path(config) if config else Path.home() / ".claude") / "projects"


def current_session(environ: Mapping[str, str] | None = None) -> str | None:
    """Return the Claude Code session named in ``environ`` (default: this process's).

    ``$CLAUDE_CODE_SESSION_ID``, or ``None`` when it is unset or is not a
    session id (`_check_session`).
    """
    environ = os.environ if environ is None else environ
    session = environ.get(SESSION_ENV)
    return session if session and _SESSION_ID.fullmatch(session) else None


def project_folder(path: str | Path) -> str:
    """Return the folder name Claude Code keeps a directory's sessions under.

    The directory with every character other than a letter, a digit or
    ``-`` written ``-``.
    """
    return re.sub(r"[^A-Za-z0-9-]", "-", str(path))


def find_transcript(projects: Path, session: str, cwd: Path | None = None) -> Path | None:
    """Return the main transcript of ``session``, or ``None`` when there is none.

    The folder of ``cwd`` (default: the working directory) first; a session
    started in another directory is found by its id across every folder.
    An id that is not a session id (`_check_session`) has none.
    """
    if not session or not _SESSION_ID.fullmatch(session):
        return None
    direct = projects / project_folder((cwd or Path.cwd()).resolve()) / f"{session}.jsonl"
    if direct.is_file():
        return direct
    if not projects.is_dir():
        return None
    found = sorted(p for p in projects.glob(f"*/{glob.escape(session)}.jsonl") if p.is_file())
    return found[0] if found else None


def unreadable_transcripts(
    sessions: Iterable[str], projects: Path, cwd: Path | None = None
) -> list[str]:
    """Return the sessions in ``sessions`` whose main transcript is missing or unreadable.

    The transcripts are readable when this is empty and ``sessions`` is not:
    with no session there is nothing to count from.
    """
    unreadable = []
    for session in sessions:
        path = find_transcript(projects, session, cwd)
        if path is None or not os.access(path, os.R_OK):
            unreadable.append(session)
    return unreadable


def token_spend(
    state: dict,
    projects: Path,
    *,
    roles: Iterable[str] = (),
    cwd: Path | None = None,
    now: datetime | None = None,
) -> TokenSpend:
    """Return what the run spent, from its sessions' Claude Code transcripts.

    Every session in ``state["sessions"]`` is read: its main transcript and
    every subagent transcript under ``<session>/subagents/``, at any depth
    (a workflow's subagents sit a level deeper). Only usage inside the run's
    active windows (`active_intervals`) counts, and only from the session's
    first call to one of the run's tools for the issue — an assistant's
    tool call, never a tool's output, which can name any run
    (`_read_transcript`) — applied to its subagents too, so a session that
    started on other work is not charged for it; a session that never makes
    such a call is counted over the windows alone. A request is counted
    once across the run: one that several transcripts hold (a resumed
    session that replays history) is counted by the first that holds it,
    every session's main transcript before any subagent's. Each subagent
    is charged to the role `_agent_role` gives it; every other transcript
    is ``main``. Each role's weighted total is rounded once and
    ``weighted`` is their sum, so the roles add up to it. The same pass
    collects the transcripts' models (``models``, `TranscriptModels`).

    Raises `TranscriptsUnavailable` — never a zero count — when no session
    is recorded, a session's main transcript cannot be found, or any
    transcript cannot be read.
    """
    sessions = _read_sessions(state, projects, cwd)
    windows = active_intervals(state, now)
    reviewer_names = [_reviewer_pattern(r) for r in roles]
    raw = dict.fromkeys(TOKEN_WEIGHTS, 0)
    by_role = dict.fromkeys(TOKEN_ROLES, 0.0)
    turns = rebuilds = 0
    counted: set[str] = set()
    costs = [
        (_cost(usage, windows, since, counted), "main")
        for (since, usage, _), _ in sessions
    ]
    for (since, _, _), subagents in sessions:
        for _, labels, (_, usage, _) in subagents:
            costs.append((_cost(usage, windows, since, counted), _agent_role(labels, reviewer_names)))
    for cost, role in costs:
        turns += cost.turns
        rebuilds += cost.rebuilds
        by_role[role] += cost.weighted
        for key, n in cost.raw.items():
            raw[key] += n
    rounded = {role: round(n) for role, n in by_role.items()}
    return TokenSpend(
        weighted=sum(rounded.values()),
        raw=raw,
        turns=turns,
        rebuilds=rebuilds,
        by_role=rounded,
        models=_models_of(sessions),
    )


def transcript_models(state: dict, projects: Path, *, cwd: Path | None = None) -> TranscriptModels:
    """Return the models the run's transcripts record (`TranscriptModels`).

    Raises `TranscriptsUnavailable` like `token_spend` (`_session_transcripts`).
    """
    return _models_of(_read_sessions(state, projects, cwd))


def resolve_session_model(
    state: dict,
    records: TranscriptModels | None,
    *,
    since: datetime | None = None,
    until: datetime | None = None,
) -> tuple[str | None, str | None]:
    """Return the main thread's model and where it came from: ``(model, source)``.

    The latest model ``records`` (the transcripts, `transcript_models`)
    hold inside ``since``–``until``, with source ``transcripts``; else the
    ``model`` the gate recorded (``session_model``), with source ``gate``;
    else ``(None, None)``. ``records`` is ``None`` when the transcripts
    could not be read: the caller reads them, since what an unreadable
    transcript means is its own to say.
    """
    found = _latest_model(records.main, since, until) if records is not None else None
    if found:
        return found, "transcripts"
    if state.get("session_model"):
        return state["session_model"], "gate"
    return None, None


def round_models(
    state: dict,
    document_path: str,
    projects: Path,
    *,
    control: bool = False,
    cwd: Path | None = None,
    now: datetime | None = None,
    records: TranscriptModels | None = None,
) -> dict:
    """Return the models behind the round about to be recorded from ``document_path``.

    ``reviewers`` maps each role on the round's Composition line to the
    model written after it (`pr_state.parse_composition_models`); a role it
    names without one takes the run's reviewer model (`recorded_models`),
    with a ``notes`` entry saying so, so the transcript check below still
    runs and the record names what ran. ``inherit`` resolves to the main
    thread's model, which the reviewers then ran on, and stays ``inherit``
    when that is unknown. ``consolidator`` is the main thread's model since
    the previous round (`resolve_session_model`). ``remediator`` is the
    same model — remediation runs in the main thread — and ``None`` on loop
    round 1 and on the control round, which no remediation precedes. Every
    value is a `model_alias`.

    ``records`` are the transcripts' models when the caller has read them
    already (`TokenSpend.models`); otherwise they are read here. Where the
    transcripts are readable, each reviewer subagent of a role that ran in
    the round's window — the round's reviewers are named and described
    ``<role>-<n>`` — is checked against the role's model: a
    ``message.model`` of another alias is a ``notes`` entry, since an Agent
    call can fall back to the session's model without saying so, and the
    role is recorded under what ran — the observed alias, or the aliases
    joined with ``+`` when its reviewers ran on more than one — so a
    comparison groups the round by the model that reviewed it. A round that
    names a model other than ``inherit`` but whose transcripts cannot be
    read notes that too. ``source`` is ``transcripts`` when the main
    thread's model came from them, ``gate`` when from the gate, ``None``
    when neither said.
    """
    try:
        written = pr_state.parse_composition_models(document_path)
    except OSError:
        written = {}
    roles = list(written)
    since = _last_round_at(state)
    until = _now(now)
    notes: list[str] = []
    run_reviewer = recorded_models(state)["reviewer"]
    for role in roles:
        if written[role] is None:
            written[role] = run_reviewer
            notes.append(
                f"the Composition line names no model for {role}; recorded the run's "
                f"reviewer model ({run_reviewer})"
            )
    observed: dict[str, list[str]] = {}
    try:
        if records is None:
            records = transcript_models(state, projects, cwd=cwd)
        observed = _reviewer_models(records, roles, since=since, until=until)
    except TranscriptsUnavailable as exc:
        records = None
        if any(value not in (None, "inherit") for value in written.values()):
            notes.append(f"reviewer models not checked against the transcripts: {exc}")
    main, source = resolve_session_model(state, records, since=since, until=until)
    main = model_alias(main)
    reviewers: dict[str, str | None] = {}
    for role in roles:
        value = written.get(role)
        expected = (main or value) if value == "inherit" else model_alias(value)
        reviewers[role] = expected
        if expected in (None, "inherit"):
            continue
        ran = observed.get(role, [])
        for model in ran:
            if model_alias(model) != expected:
                notes.append(
                    f"a {role} reviewer ran on {model}, not {expected}: the Agent call's "
                    "model did not take effect"
                )
        aliases = sorted({model_alias(model) for model in ran})
        if aliases and aliases != [expected]:
            reviewers[role] = "+".join(aliases)
    first = not control and loop_round(state) == 0
    return {
        "reviewers": reviewers,
        "consolidator": main,
        "remediator": None if control or first else main,
        "source": source,
        "notes": notes,
    }


def sessions_with(sessions: Iterable[str], session: str | None) -> list[str]:
    """Return ``sessions`` with ``session`` appended, as a new list.

    ``None``, an empty id or one already in ``sessions`` adds nothing.
    Raises ``ValueError`` on an id that is not a session id
    (`_check_session`).
    """
    result = list(sessions)
    if _check_session(session) and session not in result:
        result.append(session)
    return result


def add_session(state: dict, session: str | None) -> bool:
    """Record ``session`` among the sessions that drove the run, in place (`sessions_with`).

    Returns whether it was added.
    """
    before = state.get("sessions") or []
    after = sessions_with(before, session)
    if len(after) == len(before):
        return False
    state["sessions"] = after
    return True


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
        "at": timestamp(moment),
    }
    state["history"].append({"at": timestamp(moment), "event": "escalate", "reason": reason})
    return state


def resume(
    state: dict,
    *,
    caps: dict | None = None,
    session: str | None = None,
    now: datetime | None = None,
) -> dict:
    """Return ``state`` running again, its escalation moved into the history.

    A run whose session ended without an escalation is still ``running``; it
    resumes the same way, from the step its last recorded event implies, and
    is charged its active time only up to that event: the interval is closed
    at the last history entry and the clock restarts now, so the downtime
    between sessions does not count against the wall-clock budget.
    ``caps``, when given, replaces the run's caps (`refresh_caps`), with the
    run's overrides kept over it, and the caps that changed are recorded in
    the ``resume`` history entry.
    ``session``, when given and not yet recorded, is added to the sessions
    that drove the run, and the entry names it: a resumed run spans
    sessions, and `token_spend` reads each one's transcript.
    """
    if state["status"] == "finished":
        raise ValueError(
            "This iterate run finished; there is nothing to resume. Remove its "
            "state file to start a new run."
        )
    state = copy.deepcopy(state)
    moment = _now(now)
    entry = {"at": timestamp(moment), "event": "resume", "escalation": state["escalation"]}
    if caps is not None:
        state, changed = refresh_caps(state, caps)
        if changed:
            entry["caps"] = changed
    if add_session(state, session):
        entry["session"] = session
    clock = state["clock"]
    if clock["since"] is not None:
        last = _parse_iso(state["history"][-1]["at"])
        active = int((last - _parse_iso(clock["since"])).total_seconds())
        clock["elapsed"] += max(active, 0)
    clock["since"] = timestamp(moment)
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
    state["ended"] = {"condition": condition, "at": timestamp(moment)}
    state["history"].append({"at": timestamp(moment), "event": "finish", "condition": condition})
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
    top = attribution.toplevel(repo)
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
    for path in attribution.git(top, "ls-tree", "-r", "-z", "--name-only", rev).split("\0"):
        if path and is_test_path(path):
            source = _show(top, rev, path)
            if source is not None:
                tests.update(tests_in(source, path))
    return {
        "captured_at": timestamp(now),
        "rev": attribution.git(repo, "rev-parse", rev).strip(),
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

    A revert `sdlc_iterate_revert` made — the exact inverse of a commit
    that already passed this check — passes: it restores a state the judge
    accepted. Any other commit is compared with its first parent. Without
    the round-1 manifest in ``state`` the frozen-file, criteria and
    pre-existing-test checks are skipped; the suppression, skip and
    assertion checks and the scope check still run. ``criteria`` is the
    issue's acceptance criteria as they read now, or ``None`` when they
    could not be fetched, in which case they are not compared.
    """
    top = attribution.toplevel(repo)
    if is_exact_revert(top, state, commit):
        return []
    parent = f"{commit}^"
    violations: list[Violation] = []
    status = attribution.git(top, "diff", "--name-status", "-z", "--no-renames", parent, commit)
    fields = [f for f in status.split("\0") if f]
    changed = [(code[:1], path) for code, path in zip(fields[::2], fields[1::2])]
    diff = attribution.diff_lines(attribution.git(top, "diff", "-U0", "--no-renames", "--no-color", parent, commit))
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
    for line in attribution.git(top, "diff", "--numstat", "--no-renames", parent, commit).splitlines():
        added, removed, _ = line.split("\t", 2)
        if added != "-":
            total += int(added) + int(removed)
    if total > limit:
        violations.append(
            Violation(DIFF_LIMIT, "", f"{total} changed lines exceed max-remediation-lines ({limit})")
        )
    return violations


def is_exact_revert(repo: Path, state: dict, commit: str) -> bool:
    """Return whether ``commit`` is the loop's revert of a checked commit, and nothing else.

    It must carry the ``Reverts:`` trailer `sdlc_iterate_revert` writes,
    name a commit recorded as checked, and have the same patch id as that
    commit's inverse — so a hand-edited "revert" is checked like any other.
    """
    top = attribution.toplevel(repo)
    record = attribution.reverts(attribution.message_of(top, commit))
    if record is None:
        return False
    try:
        reverted = resolve_commit(top, record["commit"])
    except ValueError:
        return False
    if reverted not in state.get("checked", []):
        return False
    return _patch_id(top, f"{commit}^", commit) == _patch_id(top, reverted, f"{reverted}^")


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
    top = attribution.toplevel(repo)
    drift = []
    for path, digest in frozen["files"].items():
        current = top / path
        if not current.is_file() or _sha256(current.read_bytes()) != digest:
            drift.append(path)
    if criteria is not None and frozen.get("criteria") not in (None, _sha256(criteria)):
        drift.append("acceptance criteria")
    return drift


def new_finding_ids(earlier: list[tuple[set[str], set[str], set[str]]], current: list[str]) -> list[str]:
    """Return the ids in ``current`` that no earlier round held, closed or rejected.

    ``earlier`` holds one ``(held, closed, rejected)`` triple of id sets per
    earlier round. A reopen reclaims an old id and so is not new.
    """
    seen: set[str] = set()
    for held, closed, rejected in earlier:
        seen |= held | closed | rejected
    return [i for i in current if i not in seen]


def loop_rounds(state: dict) -> list[dict]:
    """Return the run's counted rounds: every recorded round but the control round."""
    return [r for r in state["rounds"] if not r.get("control")]


def loop_round(state: dict) -> int:
    """Return the number of the last counted round, ``0`` before round 1."""
    return len(loop_rounds(state))


def find_control_round(state: dict) -> dict | None:
    """Return the run's control round summary, or ``None`` when it has none."""
    return next((r for r in state["rounds"] if r.get("control")), None)


def _control_ineligible(state: dict) -> list[str]:
    """Return why the run's state rules out a control round now; empty when it is due.

    The one definition of "the control round is due": approved at the gate
    (``budget["control-round"]``), loop round 1 is the last recorded round
    and returned ``continue``, and no control round exists yet. A round 1
    that returned ``confirm`` is followed by the batched confirmation, and
    the round over its unchanged HEAD after that applies the answers: it is
    counted, not the control.
    """
    if not state["rounds"]:
        return ["no round precedes it: the control round repeats a recorded round"]
    if (control := find_control_round(state)) is not None:
        return [f"the run already has a control round ({control['document']})"]
    reasons = []
    if not state["budget"].get("control-round"):
        reasons.append("the gate did not approve a control round")
    if loop_round(state) != 1:
        reasons.append(f"it does not follow loop round 1 (the last counted round is {loop_round(state)})")
    elif (verdict := state["rounds"][-1]["verdict"]["verdict"]) != "continue":
        reasons.append(f"round 1 did not return `continue` (it returned `{verdict}`)")
    return reasons


def control_due(state: dict) -> bool:
    """Return whether the run's control round is due now (`_control_ineligible` is empty)."""
    return not _control_ineligible(state)


def check_control(state: dict, document_path: str) -> list[str]:
    """Return why the round at ``document_path`` may not be the control round; empty when it may.

    It starts from `_control_ineligible`, the reasons the state alone gives.
    A control round reviews the previous round's code unchanged, so that is
    checked rather than trusted from the round's metadata: its ``head`` MUST
    equal the previous round's, its ``worktree_dirty`` MUST be ``false`` (an
    absent value is not evidence of a clean tree), and no remediation commit
    may have been checked, nor any revert made, since the previous round.
    """
    reasons = _control_ineligible(state)
    if not state["rounds"] or find_control_round(state) is not None:
        return reasons
    previous = state["rounds"][-1]
    head = attribution.round_head(document_path)
    if head is None or head != previous.get("head"):
        reasons.append(
            f"its head {head or '(none recorded)'} is not the previous round's "
            f"{previous.get('head') or '(none recorded)'}"
        )
    dirty = pr_state.read_metadata(pr_state.metadata_path(document_path)).get("worktree_dirty")
    if dirty is not False:
        reasons.append(
            "its tree was dirty" if dirty is True else "its metadata records no worktree_dirty: false"
        )
    checked = len(state.get("checked", []))
    if checked > previous.get("checked", checked) or reverted_since_last_round(state):
        reasons.append("a remediation commit was recorded since the previous round")
    return reasons


def tier_basis_counts(entries: list[dict]) -> dict:
    """Return how many of ``entries`` (each with ``severity`` and ``basis``) fall in each tier × basis."""
    bases = (*pr_state.BASES, "unrecorded")
    counts = {tier: {basis: 0 for basis in bases} for tier in pr_state.SEVERITIES}
    for entry in entries:
        counts[entry["severity"]][entry["basis"]] += 1
    return counts


def composition(path: str) -> tuple[int | None, list[str]]:
    """Return a round document's reviewers per role and roles; ``(None, [])`` when unreadable."""
    try:
        return pr_state.parse_reviewers_per_role(path), list(pr_state.parse_composition_models(path))
    except OSError:
        return None, []


def noise_floor(
    previous: dict, summary: dict, document: pr_state.ReviewFindings
) -> dict:
    """Return the noise floor a control round measured over the previous round's code.

    ``new`` counts the control's new findings by tier × basis. ``flipped``
    counts, per disposition (`FLIP_DISPOSITIONS`) and by the tier × basis the
    finding had before, the seeded findings it closed, rejected or re-tiered
    with no code change: each a false flip. ``disagreement`` counts its
    ``split`` and ``majority`` dispositions. ``reviewers_per_role`` and
    ``roles`` are its composition, so the floor is compared only with
    rounds run the same way.
    """
    pending = {p["id"]: p["kind"] for p in summary["pending"]}
    flips: dict[str, list[dict]] = {d: [] for d in FLIP_DISPOSITIONS}
    for finding_id, entry in previous["open"].items():
        current = summary["open"].get(finding_id)
        kind = pending.get(finding_id)
        if finding_id in summary["closed"] or kind == "close":
            flips["close"].append(entry)
        elif finding_id in summary["rejected"] or kind == "reject":
            flips["reject"].append(entry)
        elif kind == "re-tier" or (current is not None and current["severity"] != entry["severity"]):
            flips["re-tier"].append(entry)
    reviewers, roles = composition(document.path)
    return {
        "new": tier_basis_counts([summary["open"][i] for i in summary["new"]]),
        "flipped": {d: tier_basis_counts(entries) for d, entries in flips.items()},
        # The agreement levels a control round's disagreement counts.
        "disagreement": sum(
            1 for d in document.dispositions.values() if d.get("agreement") in ("split", "majority")
        ),
        "reviewers_per_role": reviewers,
        "roles": roles,
    }


def comparable_floor(state: dict, document_path: str) -> dict | None:
    """Return the run's noise floor when ``document_path`` ran under its composition, else ``None``."""
    control = find_control_round(state)
    floor = control.get("noise_floor") if control is not None else None
    if floor is None or floor.get("reviewers_per_role") is None:
        return None
    reviewers, roles = composition(document_path)
    if (reviewers, sorted(roles)) != (floor["reviewers_per_role"], sorted(floor["roles"])):
        return None
    return floor


def noise_mark(floor: dict | None, latents: list[dict]) -> str | None:
    """Return `within noise` or `above noise` for a round's new latents, ``None`` without both."""
    if floor is None or not latents:
        return None
    counts = tier_basis_counts(latents)
    above = any(
        n > floor["new"].get(tier, {}).get(basis, 0)
        for tier, row in counts.items()
        for basis, n in row.items()
    )
    return ABOVE_NOISE if above else WITHIN_NOISE


def latent_release_round(state: dict, document_path: str) -> int:
    """Return the loop round from which a new non-`defect`/`criterion` latent is released.

    ``latent-release-from-round`` is a cap: when the control round raised a
    new finding whose basis is not ``defect`` or ``criterion``, that noise is
    measured rather than presumed, and the release starts at the first loop
    round after the control instead, if that is earlier. Like every
    calibration, this holds only for a round at ``document_path`` run under
    the floor's composition (`comparable_floor`); any other keeps the cap.
    """
    cap = state["caps"].get("latent-release-from-round", DEFAULT_LATENT_RELEASE_FROM_ROUND)
    floor = comparable_floor(state, document_path)
    if floor is not None and any(
        n for row in floor["new"].values() for basis, n in row.items()
        if basis not in _UNRELEASED_BASES
    ):
        return min(cap, find_control_round(state)["loop_round"] + 1)
    return cap


def record_round(
    state: dict,
    document: pr_state.ReviewFindings,
    *,
    tokens_used: int | None = None,
    spend: TokenSpend | None = None,
    unavailable: str | None = None,
    head: str | None = None,
    control: bool = False,
    models: dict | None = None,
    now: datetime | None = None,
) -> tuple[dict, RoundVerdict]:
    """Fold a review round into ``state`` and decide what the loop does next.

    In order: a round where nothing gates is ``clean``, or ``confirm`` when
    the pending ledger, a gated removal or an open deferral still needs the
    batched user confirmation. Otherwise the stop conditions are checked —
    ``budget``, ``max-rounds``, ``regression-trip``, ``displaced-problem``,
    ``max-attempts-per-finding``, ``stall-rounds`` — and the first that
    fires stops the run. Otherwise the loop continues.

    * Advisory findings gate for the first ``advisory-gates-for-rounds``
      rounds of the run and not after; what is still open is reported as debt.
    * An attempt is a round in which a finding that gated in the previous
      round is still open. A gating finding with ``max-attempts-per-finding``
      attempts means the strategy is wrong — unless its origin is ``latent``,
      which no stop condition reading findings counts.
    * Progress is a closure: an entry in the round's ``Closed this round``
      ledger, or a new ``close`` in its pending ledger. A rejection is not
      progress. ``stall-rounds`` consecutive rounds without one stop the run.
    * Every finding that left the predicate — closed, rejected or re-tiered —
      other than a ``defect`` closed by its pin, and that is not already in
      the pending ledger, joins the batched confirmation. A ``defect`` the
      user confirmed (``**Confirmed by user:**``) has no pin: its closure
      joins it too.
    * A deferral (`pr_state.is_deferral`) does not gate, is charged no
      attempt and is always in the batched confirmation, under the kind
      ``deferred`` whatever its pending line names. A previous round's
      deferral that left the tiers or changed severity joins it as a
      removal, and the user's answers outrank the document
      (`_apply_deferral_answers`); AGENTS.md states the whole contract.
    * A finding is new when no earlier round held, closed or rejected its id.
      A new finding of origin ``latent`` is recall noise, counted in the
      verdict's ``latent``; from loop round `latent_release_round` (the
      ``latent-release-from-round`` cap, default 3) one whose basis is not
      ``defect`` or ``criterion`` is released — for as long as it stays
      open it does not gate, is charged no attempt and is reported as debt.
      A new finding of origin ``regression`` counts toward the regression
      trip, and on a ``continue`` the reverts it calls for
      (`attribution.plan_reverts`) are planned in ``pending_reverts``. A new
      finding with no recorded origin is named in a note, since attribution
      did not run for it.
    * ``control`` records a same-code control round (the caller first runs
      `check_control`). It is recorded but not counted: it keeps the loop
      round it follows, so it advances none of ``max-rounds``,
      ``advisory-gates-for-rounds``, ``stall-rounds`` or the latent
      release, charges no attempt, plans no revert, and returns
      ``control`` — or ``stop`` on the ``budget`` alone, never ``clean``. Its
      summary carries the `noise_floor`. Its new findings are
      attributed as usual and gate by the ordinary rules; its removals still join the
      batched confirmation.
    * With a noise floor of the round's composition (`comparable_floor`), a
      round's new latents are marked `within noise` or `above noise`, and a
      round is progress for ``stall-rounds`` only when it closed a
      ``defect`` by its pin or its other closures exceed the floor's
      ``close`` flips. The release starts at `latent_release_round`.

    ``tokens_used`` is the run's token use as the agent reports it, and
    ``spend`` the count `token_spend` made from the transcripts; a reported
    count wins, so a client other than Claude Code can still supply one.
    Either is what the ``budget`` checks against ``budget.tokens`` — the
    transcript count weighted — and the round's summary records which
    (``tokens_source``: ``reported`` or ``transcripts``), with the
    transcript breakdown. A round with neither keeps the last count in the
    state for the cap, records ``tokens_used`` as ``None``, and notes that
    the token cap is not being enforced, with ``unavailable``, the reason
    the transcripts could not be counted (`_count_lost` says when that is a
    ``budget`` stop instead).

    ``head`` is the commit the round reviewed, from its metadata, and
    ``models`` the models behind it (`round_models`), recorded in its
    summary as given.
    Recording is idempotent: when ``document`` is the round recorded last,
    the state is returned unchanged with that round's stored verdict, marked
    ``repeat``, so a retried call cannot count a round twice.
    """
    if state["rounds"] and state["rounds"][-1]["document"] == document.path:
        return state, RoundVerdict(**state["rounds"][-1]["verdict"], repeat=True)
    state = copy.deepcopy(state)
    caps = state["caps"]
    number = loop_round(state) + (0 if control else 1)
    advisory_gates = number <= caps["advisory-gates-for-rounds"]
    summary = _summarise(document, advisory_gates)
    summary["loop_round"] = number
    summary["control"] = control
    summary["head"] = head
    summary["models"] = models
    summary["checked"] = len(state.get("checked", []))
    previous = state["rounds"][-1] if state["rounds"] else None
    pending_ids = {p["id"] for p in summary["pending"]}
    answers = confirmation_answers(state) or {"confirmed": [], "declined": []}
    applied_notes = _apply_deferral_answers(state, summary, answers, advisory_gates)

    new = (
        new_finding_ids(
            [(set(r["open"]), set(r["closed"]), set(r["rejected"])) for r in state["rounds"]],
            [f.id for f in document.findings],
        )
        if previous is not None
        else []
    )
    kinds = {i: attribution.parse_origin(e["origin"]).kind for i, e in summary["open"].items()}
    summary["new"] = new
    deferred = set(summary["deferred"])
    summary["regressions"] = [i for i in new if kinds[i] == "regression" and i not in deferred]
    summary["latent"] = [i for i in new if kinds[i] == "latent"]
    summary["unrecorded"] = [i for i in new if kinds[i] == "unrecorded"]
    summary["unassigned_natures"] = [
        i for i in summary["regressions"]
        if summary["open"][i].get("nature", pr_state.NATURE_UNASSIGNED) == pr_state.NATURE_UNASSIGNED
    ]
    # A release is a property of the finding: once released it stays released
    # for as long as it is open, so it neither gates nor counts attempts.
    released_before = set(previous.get("released", [])) if previous is not None else set()
    release_from = latent_release_round(state, document.path)
    summary["released"] = [
        i for i in summary["open"]
        if i in released_before
        or (
            not control
            and i in summary["latent"]
            and number >= release_from
            and summary["open"][i]["basis"] not in _UNRELEASED_BASES
            and i in summary["gating"]
        )
    ]
    summary["gating"] = [i for i in summary["gating"] if i not in summary["released"]]

    # A defect closed by its pin: a machine close, never reviewer noise, and
    # so never asked about in the batched confirmation. A control round has
    # none: on unchanged code every close is noise, a defect's included, and
    # joins the batched confirmation like any other removal.
    summary["pin_closures"] = [
        i for i in summary["closed"]
        if not control
        and previous is not None
        and previous["open"].get(i, {}).get("basis") == "defect"
        and not previous["open"][i].get("confirmed_by_user")
    ]
    if previous is not None:
        earlier_pending = {p["id"] for p in previous["pending"]}
        summary["closures"] = sorted(
            set(summary["closed"])
            | {p["id"] for p in summary["pending"] if p["kind"] == "close" and p["id"] not in earlier_pending}
        )
        # A deferral never gated, so it is asked about only when it left the
        # tiers or changed severity with no pending entry and no answer
        # declining it — a confirmed answer is no licence to drop it. Every
        # other finding is asked about when it gated and left the predicate.
        declined = set(answers["declined"])
        previous_deferred = set(previous.get("deferred", []))
        for finding_id, entry in previous["open"].items():
            current = summary["open"].get(finding_id)
            if finding_id in previous_deferred:
                if (
                    finding_id in deferred
                    or finding_id in declined
                    or finding_id in pending_ids
                    or finding_id in summary["gating"]
                    or (current is not None and current["severity"] == entry["severity"])
                ):
                    continue
            else:
                if finding_id in previous.get("released", []) or not pr_state.gates(
                    entry["severity"],
                    entry["basis"],
                    escalated=entry["escalated"],
                    iterate=True,
                    advisory_gates=advisory_gates,
                    confirmed_by_user=entry.get("confirmed_by_user"),
                ):
                    continue
                if finding_id in deferred:
                    continue
                if current is not None and not control:
                    state["attempts"][finding_id] = state["attempts"].get(finding_id, 0) + 1
                if finding_id in summary["gating"] or finding_id in pending_ids:
                    continue
                if finding_id in summary["pin_closures"]:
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
                    **({"control": True} if control else {}),
                }
            )
    else:
        summary["closures"] = []
    if control:
        summary["noise_floor"] = noise_floor(previous, summary, document)
        floor = None
    else:
        floor = comparable_floor(state, document.path)
    summary["noise"] = noise_mark(floor, [summary["open"][i] for i in summary["latent"]])
    pinless = [i for i in summary["closures"] if i not in summary["pin_closures"]]
    summary["progress"] = (
        bool(summary["closures"])
        if floor is None
        else bool(summary["pin_closures"]) or len(pinless) > sum(
            n for row in floor["flipped"]["close"].values() for n in row.values()
        )
    )
    state["rounds"].append(summary)
    source = None
    if tokens_used is not None:
        state["tokens_used"], source = tokens_used, "reported"
    elif spend is not None:
        state["tokens_used"], source = spend.weighted, "transcripts"
    if source is not None:
        state["tokens_source"] = source
    summary["elapsed"] = elapsed_seconds(state, now)
    # A round with no count of its own records none; the state keeps the
    # last count, which the budget check reads.
    summary["tokens_used"] = state.get("tokens_used") if source else None
    summary["tokens_source"] = source
    if source == "transcripts":
        summary["tokens_weighted"] = spend.weighted
        summary["tokens_raw"] = dict(spend.raw)
        summary["turns"] = spend.turns
        summary["rebuilds"] = spend.rebuilds
        summary["by_role"] = dict(spend.by_role)
    state["history"].append(
        {"at": timestamp(now), "event": "round", "round": number, **({"control": True} if control else {})}
    )

    # The debt is what would gate had the cap not passed, read from the
    # gating rule rather than a copy of its bases, plus the released latents.
    debt = [
        f.id
        for f in document.findings
        if not advisory_gates
        and f.severity == "advisory"
        and pr_state.finding_gates(f, iterate=True, advisory_gates=True)
        and f.id not in summary["gating"]
        and f.id not in summary["released"]
    ] + summary["released"]
    gating = summary["gating"]
    notes = list(applied_notes)
    lost = None if source is not None else _count_lost(state, unavailable)
    if state["budget"].get("tokens") is not None and source is None:
        notes.append(
            f"The {state['budget']['tokens']}-token cap is not being enforced this round: "
            "no token count was supplied (tokens_used) and none could be read from the "
            f"session transcripts{f' ({unavailable})' if unavailable else ''}."
        )
    if summary["unrecorded"]:
        notes.append(
            f"{', '.join(summary['unrecorded'])} carr{'ies' if len(summary['unrecorded']) == 1 else 'y'} "
            "no recorded origin: regression attribution did not run for "
            f"{'it' if len(summary['unrecorded']) == 1 else 'them'}."
        )
    if summary["unassigned_natures"]:
        unassigned = summary["unassigned_natures"]
        notes.append(
            f"{', '.join(unassigned)} carr{'ies' if len(unassigned) == 1 else 'y'} "
            "no taxonomy nature (missing, misspelled or retired): the displaced-problem "
            f"check skipped {'it' if len(unassigned) == 1 else 'them'}."
        )
    reverts = (
        attribution.plan_reverts(previous, summary) if previous is not None and not control else []
    )
    if control:
        stop = lost or _budget_stop(state, now)
        verdict = RoundVerdict(
            "stop" if stop else "control",
            *(stop or (None, "")),
            gating=gating,
            debt=debt,
            notes=notes,
            latent=summary["latent"],
            deferred=summary["deferred"],
        )
    elif not gating:
        confirm = [
            {"id": p["id"], "how": "deferred" if p["id"] in deferred else p["kind"], "source": "pending"}
            for p in summary["pending"]
        ]
        misrecorded = [
            f"{p['id']} ({p['kind'] or 'no kind'})"
            for p in summary["pending"]
            if p["id"] in deferred and p["kind"] != "deferred"
        ]
        if misrecorded:
            notes.append(
                f"{', '.join(misrecorded)}: the Pending confirmation line does not read "
                "`deferred`, but the document holds "
                f"{'it' if len(misrecorded) == 1 else 'them'} as a deferral, so "
                f"{'it is' if len(misrecorded) == 1 else 'they are'} asked about as one."
            )
        confirm += [
            dict(c, source="removal, control round" if c.get("control") else "removal")
            for c in state["to_confirm"]
        ]
        confirm += [
            {"id": i, "how": "deferred", "source": "deferral"}
            for i in summary["deferred"]
            if i not in pending_ids
        ]
        verdict = RoundVerdict(
            "confirm" if confirm else "clean",
            debt=debt,
            confirm=confirm,
            notes=notes,
            latent=summary["latent"],
            deferred=summary["deferred"],
            noise=summary["noise"],
        )
    elif (stop := lost or _stop_condition(state, now)) is not None:
        condition, detail = stop
        verdict = RoundVerdict(
            "stop",
            condition,
            detail,
            gating=gating,
            debt=debt,
            notes=notes,
            latent=summary["latent"],
            deferred=summary["deferred"],
            noise=summary["noise"],
        )
    else:
        verdict = RoundVerdict(
            "continue",
            gating=gating,
            debt=debt,
            notes=notes,
            reverts=reverts,
            latent=summary["latent"],
            deferred=summary["deferred"],
            noise=summary["noise"],
        )
    if reverts and verdict.verdict != "continue":
        verdict.notes.append(
            "Not reverted, because the loop does not continue: "
            + ", ".join(f"{r['commit']} ({r['guard']}, {', '.join(r['regressions'])})" for r in reverts)
            + "."
        )
    if not control:
        state["pending_reverts"] = list(verdict.reverts)
    summary["verdict"] = {k: v for k, v in asdict(verdict).items() if k != "repeat"}
    state["outstanding"] = [c["id"] for c in verdict.confirm]
    return state, verdict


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

    The confirmation never ends the run. ``clean`` (nothing declined and no
    deferral answered) tells the loop to run the finalize pass, after which
    ``finish`` — guarded by `check_clean_finish` — is the one door to a
    clean ending. A declined removal is restored to its tier by the next
    review round, which the loop runs with the answers, so the run
    continues. So does any answered deferral: a confirmed one gates again
    and a declined one is moved to the rejected ledger, and only a round
    can apply either.

    On a hands-off run (``auto_accept``) the agent answers, so every
    answered id needs a ``confirm`` decision recorded since the last round
    (`record_auto_accept`) that matches its list, and the run always
    continues: one more round's reviewers check the agent's answers.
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
    if confirmation_answers(state) is not None:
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
    if state.get("auto_accept"):
        decided = {
            e["id"]: e["decision"]
            for e in auto_accepted_since_last_round(state, finalize=True)
            if e["kind"] == "confirm"
        }
        wrong = [
            i
            for i, decision in [*((i, "confirmed") for i in confirmed), *((i, "declined") for i in declined)]
            if decided.get(i) != decision
        ]
        if wrong:
            raise ValueError(
                "Hands-off mode: record each answer first, with "
                'sdlc_iterate_record(event="auto-accept", kind="confirm", …), '
                "and answer as recorded; no matching decision for "
                + ", ".join(f"`{i}`" for i in wrong)
                + "."
            )
    deferred = answered_deferrals(state, confirmed, declined)
    state = copy.deepcopy(state)
    state["to_confirm"] = [c for c in state["to_confirm"] if c["id"] not in answered]
    state["outstanding"] = []
    state["history"].append(
        {"at": timestamp(now), "event": "confirm", "confirmed": confirmed, "declined": declined}
    )
    hands_off = bool(state.get("auto_accept"))
    return state, "continue" if declined or deferred or hands_off else "clean"


def answered_deferrals(state: dict, confirmed: list[str], declined: list[str]) -> list[str]:
    """Return the answered ids, in answer order, the last round recorded as deferrals.

    A deferral's answers invert the removal rule — confirmed makes it gate
    again, declined rejects it — so both the confirmation and the next
    round's directive need these ids. Empty when no round is recorded, and
    for a round summary with no ``deferred`` key.
    """
    if not state.get("rounds"):
        return []
    deferred = set(state["rounds"][-1].get("deferred", []))
    return [i for i in [*confirmed, *declined] if i in deferred]


def outstanding(state: dict) -> list[str]:
    """Return the ids awaiting the batched confirmation, in the order asked."""
    ids = list(state.get("outstanding", []))
    ids += [c["id"] for c in state["to_confirm"] if c["id"] not in ids]
    return ids


def check_clean_finish(state: dict) -> None:
    """Raise ``ValueError`` unless the run may be recorded as finished ``clean``.

    Clean needs every removal answered, no deferral open in the last round
    (an answered one is applied by the round after it), and a last round
    whose verdict was ``clean``, or ``confirm`` followed by a batched
    confirmation that declined nothing. The termination rule is held here
    rather than left to the agent calling the tools in the right order.
    A hands-off decision that changed code needs a later review round
    (`unreviewed_auto_accepts`), so no decision ends the run unread.
    """
    unreviewed = unreviewed_auto_accepts(state)
    if unreviewed:
        raise ValueError(
            "The run cannot finish clean while a hands-off decision awaits a "
            "review round: "
            + ", ".join(f"{e['kind']} `{e['id']}` ({e['decision']})" for e in unreviewed)
            + ". Run one more round, which checks it."
        )
    waiting = outstanding(state)
    if waiting:
        raise ValueError(
            "The run cannot finish clean while removals await the batched "
            "confirmation: " + ", ".join(f"`{i}`" for i in waiting) + "."
        )
    if not state["rounds"]:
        raise ValueError("The run cannot finish clean before a review round is recorded.")
    deferred = state["rounds"][-1].get("deferred", [])
    if deferred:
        raise ValueError(
            "The run cannot finish clean while a deferral is open: "
            + ", ".join(f"`{i}`" for i in deferred)
            + ". A review round applies the batched confirmation's answer to it."
        )
    verdict = state["rounds"][-1]["verdict"]["verdict"]
    if verdict == "clean":
        return
    if verdict == "confirm":
        answers = confirmation_answers(state)
        if answers is not None and not answers["declined"]:
            return
    raise ValueError(
        f"The run cannot finish clean: the last round's verdict was `{verdict}`"
        + (", and its batched confirmation has not ended clean." if verdict == "confirm" else ".")
    )


def record_revert(
    state: dict,
    plan: dict,
    *,
    revert_commit: str,
    reverted: str,
    subject: str = "",
    now: datetime | None = None,
) -> dict:
    """Return ``state`` with one planned revert carried out.

    ``plan`` is the `pending_reverts` entry, ``reverted`` the full sha it
    named, ``subject`` that commit's subject line, and ``revert_commit`` the
    commit that reverted it, which is recorded as checked: it is the exact
    inverse of a commit that passed.
    A balloon revert charges its remediated finding an attempt, since the
    finding closed and the round charged it nothing; a revert-on-regression's
    finding was still open, so the round already charged its attempt. The
    plan leaves ``pending_reverts``.
    """
    state = copy.deepcopy(state)
    event = {
        "commit": reverted,
        "subject": subject,
        "revert_commit": revert_commit,
        "finding": plan["finding"],
        "regressions": list(plan["regressions"]),
        "guard": plan["guard"],
        "round": loop_round(state),
        "at": timestamp(now),
    }
    state.setdefault("reverts", []).append(event)
    state["pending_reverts"] = [
        p for p in state.get("pending_reverts", []) if p["commit"] != plan["commit"]
    ]
    if plan["guard"] == attribution.BALLOON:
        state["attempts"][plan["finding"]] = state["attempts"].get(plan["finding"], 0) + 1
    state = record_check(state, revert_commit)
    state["history"].append(
        {"at": event["at"], "event": "revert", "commit": reverted, "guard": plan["guard"]}
    )
    return state


def reverted_remediations(state: dict) -> list[dict]:
    """Return the run's revert records (``state["reverts"]``), oldest first."""
    return list(state.get("reverts", []))


def reverted_since_last_round(state: dict) -> list[dict]:
    """Return the revert records made since the last recorded round.

    Those are the records whose ``round`` is the number of counted rounds
    recorded (`loop_round`).
    """
    current = loop_round(state)
    return [r for r in state.get("reverts", []) if r["round"] == current]


def scope_only(violations: list[Violation]) -> bool:
    """Return whether ``violations`` are all the scope check's — none the frozen judge's."""
    return bool(violations) and all(v.kind in SCOPE_KINDS for v in violations)


def record_auto_accept(
    state: dict,
    *,
    kind: str,
    id: str,
    decision: str,
    rationale: str,
    review: int | None = None,
    now: datetime | None = None,
) -> dict:
    """Return ``state`` with one hands-off decision recorded.

    ``kind`` and ``decision`` are a pair of `AUTO_ACCEPT_DECISIONS`; ``id``
    names what was decided (a finding, a commit, a residue location);
    ``rationale`` is why, whitespace-normalised; ``review`` the review the
    run is on. Raises ``ValueError`` unless the run is hands-off and
    running, on a pair the table does not hold, an empty rationale, and on
    the checks the state can answer: a ``confirm`` id must await the
    confirmation of a last round whose verdict was an unanswered
    ``confirm``; a ``no-remediation`` or ``no-alternative`` id must gate in
    the last round; a ``churn`` id must carry a churn flag not yet admitted
    this loop round. The server checks what needs git.
    """
    if not state.get("auto_accept"):
        raise ValueError("This run is not hands-off: the user did not approve auto_accept at the gate.")
    if state["status"] != "running":
        raise ValueError(f"The run is {state['status']}; resume it first.")
    decisions = AUTO_ACCEPT_DECISIONS.get(kind)
    if decisions is None or decision not in decisions:
        raise ValueError(f"`{kind}` cannot be recorded as `{decision}`.")
    rationale = " ".join((rationale or "").split())
    if not rationale or not id:
        raise ValueError("An auto-accepted decision needs an id and a rationale.")
    if kind == "confirm":
        last = state["rounds"][-1]["verdict"]["verdict"] if state["rounds"] else None
        if last != "confirm" or confirmation_answers(state) is not None:
            raise ValueError("There is no confirmation to answer.")
        if id not in outstanding(state):
            raise ValueError(f"`{id}` does not await the batched confirmation.")
    if kind in ("no-remediation", "no-alternative"):
        gating = state["rounds"][-1].get("gating", []) if state["rounds"] else []
        if id not in gating:
            raise ValueError(f"`{id}` does not gate in the last round.")
    if kind == "churn" and id not in {c["finding"] for c in unresolved_churn(state, recorded=False)}:
        raise ValueError(f"`{id}` carries no churn flag this round.")
    state = copy.deepcopy(state)
    moment = timestamp(now)
    state.setdefault("auto_accepted", []).append(
        {
            "kind": kind,
            "id": id,
            "decision": decision,
            "rationale": rationale,
            "round": loop_round(state),
            "review": review,
            "at": moment,
        }
    )
    state["history"].append(
        {"at": moment, "event": "auto-accept", "kind": kind, "id": id, "decision": decision}
    )
    return state


def auto_accepted_since_last_round(state: dict, *, finalize: bool = False) -> list[dict]:
    """Return the hands-off decisions made since the last counted round.

    The finalize pass's decisions are left out unless ``finalize``: no round
    follows them, so they are not seeded. Those are the `FINALIZE_KINDS`, and
    an ``unexpected-skill`` decided after a ``clean`` verdict, since the only
    stages called after one are the finalize pass's regroup and PR update.
    """
    current = loop_round(state)
    after_clean = bool(state["rounds"]) and state["rounds"][-1]["verdict"]["verdict"] == "clean"
    finalize_kinds = (*FINALIZE_KINDS, "unexpected-skill") if after_clean else FINALIZE_KINDS
    return [
        e
        for e in state.get("auto_accepted", [])
        if e["round"] == current and (finalize or e["kind"] not in finalize_kinds)
    ]


def unreviewed_auto_accepts(state: dict) -> list[dict]:
    """Return the decisions that changed code and that no later round has reviewed.

    A decision is reviewed once a counted round is recorded after it; the
    `FINALIZE_KINDS` and the `UNDOING_DECISIONS` are never waited on.
    """
    return [
        e
        for e in auto_accepted_since_last_round(state)
        if e["decision"] not in UNDOING_DECISIONS
    ]


def unresolved_churn(state: dict, *, recorded: bool = True) -> list[dict]:
    """Return this loop round's churn flags that were not admitted.

    With ``recorded`` (the default), flags whose finding already has a
    ``churn`` decision this round are left out: on a hands-off run a round
    recorded over any that remain escalates.
    """
    current = loop_round(state)
    decided = (
        {e["id"] for e in auto_accepted_since_last_round(state) if e["kind"] == "churn"}
        if recorded
        else set()
    )
    return [
        c
        for c in state.get("churn", [])
        if c.get("round") == current and not c.get("admitted") and c["finding"] not in decided
    ]


def record_churn(
    state: dict,
    finding: str,
    entries: list[dict],
    *,
    admitted: bool,
    now: datetime | None = None,
) -> dict:
    """Return ``state`` with a churn flag on ``finding`` for each reversed commit."""
    state = copy.deepcopy(state)
    moment = timestamp(now)
    for entry in entries:
        state.setdefault("churn", []).append(
            dict(entry, finding=finding, admitted=admitted, round=loop_round(state), at=moment)
        )
    return state


def resolve_commit(repo: Path, commit: str) -> str:
    """Return the full sha ``commit`` names; raise ``ValueError`` when it names none."""
    return attribution.git(repo, "rev-parse", "--verify", f"{commit}^{{commit}}").strip()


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
    revs = attribution.git(attribution.toplevel(repo), "rev-list", "--reverse", f"{frozen['rev']}..HEAD").split()
    checked = set(state.get("checked", []))
    return [rev for rev in revs if rev not in checked]


def check_unchecked(
    repo: Path, state: dict, *, criteria: str | None = None, hold_scope: bool = False
) -> tuple[dict, str | None, list[Violation]]:
    """Check every unchecked commit in order; return ``(state, sha, violations)``.

    Stops at the first commit that trips a check and returns its sha and
    violations; ``sha`` is ``None`` when every commit passed. Each commit
    checked is recorded, so none is checked twice — except, with
    ``hold_scope`` (a hands-off run), a commit that trips only the scope
    check, which stays unchecked until its decision is recorded.
    """
    for sha in unchecked_commits(repo, state):
        violations = check_remediation(repo, state, commit=sha, criteria=criteria)
        if hold_scope and scope_only(violations):
            return state, sha, violations
        state = record_check(state, sha)
        if violations:
            return state, sha, violations
    return state, None, []


def reviews_of(state: dict) -> list[int]:
    """Return the review numbers the run's recorded rounds belong to."""
    numbers = []
    for summary in state["rounds"]:
        iteration = pr_state.iteration_of(summary["document"])
        if iteration is not None and iteration not in numbers:
            numbers.append(iteration)
    return numbers


def chain_ids(state: dict) -> list[str]:
    """Return every finding id this run's round documents issued, open, closed or rejected.

    Read from each recorded round's open findings, `Closed this round`,
    `Rejected in earlier passes`, `Pending confirmation` and dispositions,
    in order of first appearance. Raises ``ValueError`` naming a round
    document that cannot be read, so the lint cannot pass without its ids.
    """
    ids: list[str] = []
    for summary in state["rounds"]:
        document = summary["document"]
        try:
            parsed = pr_state.parse_review_document(
                document, state["issue"], pr_state.iteration_of(document) or 1, sealed=False
            )
        except (OSError, ValueError) as exc:
            raise ValueError(f"round document {document} cannot be read: {exc}") from exc
        for found in (
            [f.id for f in parsed.findings],
            parsed.closed,
            parsed.rejected,
            parsed.pending_confirmation,
            list(parsed.dispositions),
        ):
            ids += [i for i in found if i not in ids]
    return ids


def artifact_patterns(state: dict) -> list[str]:
    """Return the regular expressions that match a path to this run's artifacts.

    The run's issue directories under ``.sdlc/reviews/`` and
    ``.sdlc/iterate/``, and the ``review-<#>/`` directory of each review it
    recorded, which holds every artifact of that review. Each holds the run's
    literal numbers, so a template form (``issue-#<N>``, ``review-<#>/``)
    never matches.
    """
    patterns = [
        rf"\.sdlc/(?:reviews|iterate)/issue-#{state['issue']}(?!\d)",
    ]
    patterns += [rf"(?<![\w.-])review-{n}/" for n in reviews_of(state)]
    return patterns


def residue_in_text(
    text: str,
    state: dict,
    *,
    kinds: Iterable[str] = RESIDUE_KINDS,
    ids: list[str] | None = None,
) -> list[ResidueHit]:
    """Return the residue hits in ``text``, each located ``body:<line>``.

    ``kinds`` selects the rules (`RESIDUE_KINDS`); ``ids`` are the chain's
    finding ids, read from the round documents (`chain_ids`) when ``None``.
    """
    return _scan_lines(
        [(f"body:{n}", line) for n, line in enumerate(text.splitlines(), 1)],
        _residue_rules(state, kinds, ids),
    )


def scrub_residue(text: str, state: dict, *, ids: list[str] | None = None) -> str:
    """Return ``text`` with the chain's finding ids and this run's artifact paths replaced by ``…``.

    ``ids`` as for `residue_in_text`. Used on a hands-off decision's
    rationale before it reaches the summary or a PR description, which the
    lint reads for ids and paths.
    """
    for _, pattern in _residue_rules(state, ("id", "path"), ids):
        text = pattern.sub("…", text)
    return text


def residue(repo: Path, state: dict, base: str) -> list[ResidueHit]:
    """Return the traces the loop left on ``base..HEAD``: added lines and commit messages.

    An added line of ``git diff <base> HEAD`` (outside the loop's own
    ``.sdlc/reviews`` and ``.sdlc/iterate``, which hold the ids by design)
    is located ``<path>:<line>``; a commit message line, ``commit <sha7>``,
    with the `RESIDUE_TRAILERS` lines exempt. Messages are read as the
    autosquash will leave them: a ``fixup!`` commit's message is not read
    when its target is in range (an untargeted one survives, and is read),
    and an ``amend!`` commit's message, without its ``amend! …`` first
    line, replaces that of the in-range commit it targets and is located
    at the target (a ``squash!`` message survives, and is read). A hit is
    a finding id this run's chain issued (`chain_ids`) at a word boundary,
    a `RESIDUE_PHRASES` phrase, or a path to this run's artifacts
    (`artifact_patterns`). ``base`` is resolved to a commit before git
    reads it, so it is never taken for an option. Raises ``ValueError``
    when ``base`` is not a commit, git cannot read the range, or a round
    document cannot be read.
    """
    rules = _residue_rules(state, RESIDUE_KINDS, None)
    top = attribution.toplevel(repo)
    base = attribution.git(top, "rev-parse", "--verify", "--end-of-options", f"{base}^{{commit}}").strip()
    diff = attribution.git(
        top, "diff", "-U0", "--no-color", "--no-ext-diff", base, "HEAD", "--", ".",
        *attribution.CLEAN_PATHSPEC,
    )
    lines = [
        (f"{path}:{number}", text)
        for path, sign, number, text in attribution.diff_hunks(diff)
        if sign == "+"
    ]
    log = attribution.git(top, "log", "--reverse", "--format=%H%x00%B%x1e", f"{base}..HEAD")
    commits = []
    for record in log.split("\x1e"):
        sha, _, message = record.strip("\n").partition("\0")
        if sha:
            commits.append((sha, message))
    for sha, message in _autosquashed(commits):
        lines += [
            (f"commit {sha[:7]}", line)
            for line in message.splitlines()
            if not line.lstrip().startswith(RESIDUE_TRAILERS)
        ]
    return _scan_lines(lines, rules)


def resolve_base(repo: Path, state: dict) -> str:
    """Return the base the residue lint reads from.

    The merge-base of HEAD with the default branch of ``upstream`` (when
    the repository has that remote) or ``origin``, read from
    ``refs/remotes/<remote>/HEAD`` as the review's metadata resolves it, and
    the base the ``finalize`` event recorded (``finalize_base``): when both
    resolve, the earlier of the two (their own merge-base), so the recorded
    base can widen the lint's range but never shorten it; when one does, that
    one. Raises ``ValueError`` when neither is available.
    """
    recorded = state.get("finalize_base")
    top = attribution.toplevel(repo)
    remote = "upstream" if "upstream" in attribution.git(top, "remote").split() else "origin"
    try:
        ref = attribution.git(top, "symbolic-ref", "-q", f"refs/remotes/{remote}/HEAD").strip()
        default = attribution.git(top, "merge-base", "HEAD", ref).strip()
    except ValueError as exc:
        if recorded:
            return recorded
        raise ValueError(
            f"no base to lint from: no finalize event recorded one, and the default branch of "
            f"'{remote}' cannot be resolved (`git remote set-head {remote} -a` fixes it): {exc}"
        ) from exc
    if not recorded:
        return default
    try:
        return attribution.git(
            top, "merge-base", "--end-of-options", recorded, default
        ).strip()
    except ValueError:
        return default


# server._listed shapes a refusal subject, but this module cannot import it, so hits get their own capped list here.
def render_residue(hits: list[ResidueHit], limit: int = 40) -> str:
    """Render residue hits one per line, the first ``limit`` of them and a count of the rest."""
    lines = [hit.render() for hit in hits[:limit]]
    if len(hits) > limit:
        lines.append(f"… and {len(hits) - limit} more")
    return "\n".join(lines)


def strip_squash_prefixes(subject: str) -> str:
    """Return ``subject`` without its leading `SQUASH_PREFIXES`, as git's autosquash reads it."""
    while subject.startswith(SQUASH_PREFIXES):
        subject = subject.split(" ", 1)[1]
    return subject


def timestamp(now: datetime | None = None) -> str:
    """Return ``now`` (the current time when ``None``) in the run's UTC format.

    The format is ``YYYY-MM-DDTHH:MM:SSZ``; `_parse_iso` reads it back.
    """
    return _now(now).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


# A `RESIDUE_PHRASES` phrase at word boundaries, any case and spacing (`_residue_rules`).
_PHRASE = re.compile(
    r"\b(?:" + "|".join(re.escape(p).replace(r"\ ", r"\s+") for p in RESIDUE_PHRASES) + r")\b",
    re.IGNORECASE,
)


def _residue_rules(
    state: dict, kinds: Iterable[str], ids: list[str] | None
) -> list[tuple[str, re.Pattern]]:
    kinds = set(kinds)
    rules: list[tuple[str, re.Pattern]] = []
    if "id" in kinds:
        chain = chain_ids(state) if ids is None else ids
        if chain:
            by_length = sorted(chain, key=len, reverse=True)
            rules.append(("id", re.compile(r"\b(?:" + "|".join(map(re.escape, by_length)) + r")\b")))
    if "phrase" in kinds:
        rules.append(("phrase", _PHRASE))
    if "path" in kinds:
        rules += [("path", re.compile(p)) for p in artifact_patterns(state)]
    return rules


def _scan_lines(
    lines: list[tuple[str, str]], rules: list[tuple[str, re.Pattern]]
) -> list[ResidueHit]:
    hits = []
    for where, line in lines:
        for kind, pattern in rules:
            hits += [
                ResidueHit(kind, match.group(0), where, line.strip())
                for match in pattern.finditer(line)
            ]
    return hits



def _autosquashed(commits: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Return ``(sha, message)`` for each message the autosquash leaves.

    ``commits`` are ``(sha, message)`` oldest first. A ``fixup!`` message
    whose target is in range is dropped; an ``amend!`` message, without its
    first line, replaces its target's, kept at the target's sha; any other
    message, a ``squash!`` or a ``fixup!``/``amend!`` with no target in
    range among them, is kept as it stands, at its own sha. The target is found as git finds it: the earlier commit whose
    subject is the one named (its own prefixes stripped), else whose sha
    starts with it, else whose subject starts with it.
    """
    kept: list[list[str]] = []
    slots: list[int | None] = []
    subjects: list[str] = []
    for sha, message in commits:
        first, _, rest = message.partition("\n")
        named = strip_squash_prefixes(first)
        target = None
        if first.startswith(SQUASH_PREFIXES) and named:
            earlier = range(len(subjects))
            target = next((j for j in earlier if subjects[j] == named), None)
            if target is None and re.fullmatch(r"[0-9a-f]{4,40}", named):
                target = next((j for j in earlier if commits[j][0].startswith(named)), None)
            if target is None:
                target = next((j for j in earlier if subjects[j].startswith(named)), None)
        subjects.append(first)
        slot = slots[target] if target is not None else None
        if first.startswith("fixup! ") and slot is not None:
            slots.append(slot)
        elif first.startswith("amend! ") and slot is not None:
            kept[slot][1] = rest.lstrip("\n")
            slots.append(slot)
        else:
            slots.append(len(kept))
            kept.append([sha, message])
    return [(sha, message) for sha, message in kept]


def _now(now: datetime | None) -> datetime:
    return now or datetime.now(UTC)


def _parse_iso(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)


def _transcripts_readable(sessions: list[str], unreadable: list[str] | None) -> bool | None:
    """Return whether the run's transcripts can be counted; ``None`` when not looked for."""
    if unreadable is None:
        return None
    return bool(sessions) and not unreadable


def _validate_gate(
    *,
    push: str,
    wall_clock: str | None,
    tokens: int | None,
    approved_files: list[str],
    uncapped: bool,
    token_counts: bool,
    transcripts: bool = False,
    unreadable: Iterable[str] = (),
    models: Mapping[str, str] | None = None,
    model: str | None = None,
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
    enforceable = wall_clock is not None or (tokens is not None and (token_counts or transcripts))
    if not enforceable and not uncapped:
        missing = ", ".join(unreadable)
        reason = (
            "Its only cap is tokens, and with no readable session transcript"
            f"{f' (missing or unreadable: session {missing})' if missing else ''} "
            "and no reported token counts (token_counts) it cannot be enforced"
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
    problem = guides.models_problem(models or {}, "models")
    if problem is not None:
        raise ValueError(problem)
    if model is not None and not _MODEL_NAME.fullmatch(model):
        raise ValueError(f"model must name the session's model, such as `opus` or `claude-opus-5-5`, not {model!r}")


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


def _transcript_records(path: Path) -> Iterable[dict]:
    """Yield a transcript's JSON records line by line, skipping lines that do not parse.

    Raises `TranscriptsUnavailable` when the transcript cannot be read, even
    part-way through; `token_spend` then discards the whole count.
    """
    try:
        with path.open(encoding="utf-8") as lines:
            for line in lines:
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(record, dict):
                    yield record
    except (OSError, UnicodeDecodeError) as exc:
        raise TranscriptsUnavailable(f"transcript {path} cannot be read: {exc}") from exc


def _read_transcript(
    path: Path, issue_number: int | None = None
) -> tuple[
    datetime | None, list[tuple[datetime, str | None, dict]], list[tuple[datetime, str]]
]:
    """Return a transcript's mention of the issue's run, its usage records and its models, in one pass.

    The mention is the time of the first assistant tool call to one of the
    run's tools for ``issue_number`` — never a tool's output or a user
    record, which can name any run; ``None`` when there is none or no issue
    is given. It is when a session's count starts (`token_spend`). Each
    usage record is ``(at, request, usage)`` for an assistant message that
    carries a timestamp and a usage block. Each model record is ``(at,
    model)`` for an assistant message that carries a timestamp and a model;
    a missing model or Claude Code's ``<synthetic>`` placeholder is skipped.
    """
    mention: datetime | None = None
    mentioned = issue_number is None
    usage: list[tuple[datetime, str | None, dict]] = []
    models: list[tuple[datetime, str]] = []
    for record in _transcript_records(path):
        message = record.get("message")
        if record.get("type") != "assistant" or not isinstance(message, dict):
            continue
        at = _record_time(record)
        if not mentioned and _calls_run(message, issue_number):
            mention, mentioned = at, True
        if at is None:
            continue
        if isinstance(message.get("usage"), dict):
            usage.append((at, record.get("requestId") or record.get("uuid"), message["usage"]))
        model = message.get("model")
        if isinstance(model, str) and model and model != _SYNTHETIC_MODEL:
            models.append((at, model))
    return mention, usage, models


# A transcript record that calls one of the run's tools: the mention a
# session's count starts from (`_read_transcript`). An MCP client prefixes the
# tool's name (`mcp__sdlc__sdlc_iterate_gate`).
_ITERATE_TOOL = re.compile(r"(?:^|__)sdlc_iterate(?:_[a-z]+)?$")


def _calls_run(message: dict, issue_number: int) -> bool:
    """Return whether an assistant message calls one of the run's tools for the issue."""
    content = message.get("content")
    return any(
        isinstance(block, dict)
        and block.get("type") == "tool_use"
        and _ITERATE_TOOL.search(str(block.get("name", "")))
        and str((block.get("input") or {}).get("issue_number")) == str(issue_number)
        for block in (content if isinstance(content, list) else [])
    )


def _cost(
    records: list[tuple[datetime, str | None, dict]],
    windows: list[tuple[datetime, datetime]],
    since: datetime | None,
    counted: set[str] | None = None,
) -> _TranscriptCost:
    """Return the spend of a transcript's usage records inside ``windows``, from ``since`` on.

    A request in ``counted`` was counted by an earlier transcript and is
    skipped; the requests counted here are added to it.
    """
    seen = set() if counted is None else counted
    usage: dict[str | int, dict] = {}
    for at, request, item in records:
        if since is not None and at < since:
            continue
        if not any(start <= at <= end for start, end in windows):
            continue
        if request in seen:
            continue
        # A later record of the same request replaces its usage and keeps
        # its place: turns stay in the order their requests began. A record
        # with no request id is its own request.
        usage[request if request is not None else len(usage)] = item
    seen.update(key for key in usage if isinstance(key, str))
    raw = dict.fromkeys(TOKEN_WEIGHTS, 0)
    weighted = 0.0
    rebuilds = 0
    for index, item in enumerate(usage.values()):
        counts = {key: _count(item.get(key)) for key in TOKEN_WEIGHTS}
        for key, n in counts.items():
            raw[key] += n
        weighted += sum(n * TOKEN_WEIGHTS[key] for key, n in counts.items())
        context = (
            counts["input_tokens"]
            + counts["cache_read_input_tokens"]
            + counts["cache_creation_input_tokens"]
        )
        if index and counts["cache_creation_input_tokens"] > context / 2:
            rebuilds += 1
    return _TranscriptCost(turns=len(usage), weighted=weighted, raw=raw, rebuilds=rebuilds)


def _session_transcripts(
    state: dict, projects: Path, cwd: Path | None
) -> list[tuple[Path, list[Path]]]:
    """Return each recorded session's main transcript with its subagent transcripts.

    The subagents are every ``*.jsonl`` under ``<session>/subagents/``, at
    any depth, sorted. Every session's main transcript is found before any
    is returned. Raises `TranscriptsUnavailable` when no session is
    recorded or a session's main transcript cannot be found.
    """
    sessions = list(state.get("sessions") or [])
    if not sessions:
        raise TranscriptsUnavailable("no Claude Code session is recorded for the run")
    found = []
    for session in sessions:
        main = find_transcript(projects, session, cwd)
        if main is None:
            raise TranscriptsUnavailable(f"no transcript of session {session} under {projects}")
        folder = main.with_suffix("") / "subagents"
        found.append((main, sorted(folder.rglob("*.jsonl")) if folder.is_dir() else []))
    return found


# One read transcript, as `_read_transcript` returns it.
_Read = tuple[
    datetime | None, list[tuple[datetime, str | None, dict]], list[tuple[datetime, str]]
]


def _read_sessions(
    state: dict, projects: Path, cwd: Path | None
) -> list[tuple[_Read, list[tuple[Path, list[str], _Read]]]]:
    """Read every recorded session's transcripts once: the walk `token_spend` and `transcript_models` share.

    Per session, its main transcript read with the run's issue (so the read
    carries the session's mention), and each subagent transcript's path,
    labels (`_agent_labels`) and read, in `_session_transcripts`' order.
    Raises `TranscriptsUnavailable` like `_session_transcripts`.
    """
    return [
        (
            _read_transcript(main, state["issue"]),
            [(path, _agent_labels(path), _read_transcript(path)) for path in subagents],
        )
        for main, subagents in _session_transcripts(state, projects, cwd)
    ]


def _models_of(
    sessions: list[tuple[_Read, list[tuple[Path, list[str], _Read]]]],
) -> TranscriptModels:
    """Return the models `_read_sessions`' reads record (`TranscriptModels`)."""
    return TranscriptModels(
        main=[record for (_, _, models), _ in sessions for record in models],
        subagents=[
            (labels, models) for _, subagents in sessions for _, labels, (_, _, models) in subagents
        ],
    )


def _reviewer_pattern(role: str) -> re.Pattern:
    """Return the pattern of a role's reviewer name, ``<role>-<n>``."""
    return re.compile(rf"\b{re.escape(role)}-\d+\b")


def _in_window(
    records: list[tuple[datetime, str]], since: datetime | None, until: datetime | None
) -> list[tuple[datetime, str]]:
    """Return the ``(at, model)`` records inside the window.

    The window is open at ``since`` and closed at ``until``; a bound that is
    ``None`` is no bound.
    """
    return [
        (at, model)
        for at, model in records
        if (since is None or at > since) and (until is None or at <= until)
    ]


def _latest_model(
    records: list[tuple[datetime, str]], since: datetime | None, until: datetime | None
) -> str | None:
    """Return the model of the latest record inside the window, ``None`` when there is none."""
    latest: tuple[datetime, str] | None = None
    for at, model in _in_window(records, since, until):
        if latest is None or at >= latest[0]:
            latest = (at, model)
    return latest[1] if latest is not None else None


def _reviewer_models(
    records: TranscriptModels,
    roles: list[str],
    *,
    since: datetime | None,
    until: datetime | None,
) -> dict[str, list[str]]:
    """Return the models each role's reviewer subagents ran on inside the window.

    A subagent belongs to a role when its metadata's name or description
    names ``<role>-<n>``, as `_agent_role` reads it; each model is listed
    once per role.
    """
    patterns = {role: _reviewer_pattern(role) for role in roles}
    found: dict[str, list[str]] = {}
    for labels, models in records.subagents:
        role = next(
            (r for r, p in patterns.items() if any(p.search(label) for label in labels)), None
        )
        if role is None:
            continue
        for _, model in _in_window(models, since, until):
            if model not in found.setdefault(role, []):
                found[role].append(model)
    return found


def _last_round_at(state: dict) -> datetime | None:
    """Return when the run last recorded a round, else when it started; ``None`` for neither."""
    for entry in reversed(state.get("history") or []):
        if entry.get("event") == "round":
            return _parse_iso(entry["at"])
    started = state.get("started_at")
    return _parse_iso(started) if started else None


def _record_time(record: dict) -> datetime | None:
    """Return a transcript record's timestamp, or ``None`` when it has none."""
    value = record.get("timestamp")
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _count(value: object) -> int:
    """Return a usage field's count, ``0`` when absent or not a number."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


# A subagent label that says it reviews: one that starts with the word, so
# "Review round 2" is a reviewer and "Address review findings" is not.
_REVIEWER_WORD = re.compile(r"^\s*review(?:er)?s?\b", re.IGNORECASE)


def _agent_role(labels: list[str], reviewer_names: list[re.Pattern]) -> str:
    """Return a subagent's `TOKEN_ROLES` role from its metadata's labels (`_agent_labels`).

    A ``<role>-<n>`` name or description is a reviewer; failing that, so is
    a name or description that starts with the word "review". Every other
    subagent is ``other``.
    """
    if any(p.search(label) for label in labels for p in reviewer_names):
        return "reviewers"
    if any(_REVIEWER_WORD.search(label) for label in labels):
        return "reviewers"
    return "other"


def _agent_labels(path: Path) -> list[str]:
    """Return a subagent transcript's name and description, from the metadata beside it."""
    try:
        meta = json.loads(path.with_suffix(".meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        meta = {}
    meta = meta if isinstance(meta, dict) else {}
    return [str(meta.get(key) or "") for key in ("name", "description")]


def _check_session(session: str | None) -> str | None:
    """Return ``session`` when it is ``None``, empty or a session id; raise otherwise.

    A session id is letters, digits and ``-`` (Claude Code's are UUIDs):
    anything else is refused with ``ValueError`` before it enters the state,
    since it is looked up by name under every project folder.
    """
    if session and not _SESSION_ID.fullmatch(session):
        raise ValueError(
            f"session_id {session!r} is not a Claude Code session id (letters, digits and '-')"
        )
    return session


def _pause(state: dict, now: datetime | None) -> None:
    state["clock"] = {"elapsed": elapsed_seconds(state, now), "since": None}


def _show(repo: Path, rev: str, path: str) -> str | None:
    """Return ``path`` as it reads at ``rev``, or ``None`` when it is absent there."""
    try:
        return attribution.git(repo, "show", f"{rev}:{path}")
    except ValueError:
        return None


def _patch_id(top: Path, old: str, new: str) -> str | None:
    diff = attribution.git(top, "diff", "--no-color", "--no-renames", old, new)
    if not diff.strip():
        return None
    out = attribution.git(top, "patch-id", "--stable", input=diff.encode())
    return out.split(" ", 1)[0] or None


def _sha256(text: str | bytes) -> str:
    data = text.encode() if isinstance(text, str) else text
    return hashlib.sha256(data).hexdigest()


def _assigned_names(node: ast.Assign | ast.AnnAssign) -> str:
    """Return the names a module-level assignment binds, or ``""`` for any other target."""
    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
    if not all(isinstance(t, ast.Name) for t in targets):
        return ""
    return ",".join(t.id for t in targets)


def _approved(path: str, approved: list[str]) -> bool:
    pure = PurePath(path)
    return any(path == pattern or pure.full_match(pattern) for pattern in approved)


# What a round summary records as a deferral's `confirmed_by_user` when the
# tool, not the document, applied the user's confirmation.
APPLIED_CONFIRMATION = "applied from the batched confirmation"


def _apply_deferral_answers(
    state: dict, summary: dict, answers: dict, advisory_gates: bool
) -> list[str]:
    """Apply the user's answers to deferrals the document left as deferrals.

    The answer outranks the document. A deferral the user confirmed — by the
    batched answer this round applies, or in an earlier round, recorded on
    the previous round's summary — that is still a deferral here is treated
    as confirmed: it leaves ``summary["deferred"]`` and gates as
    `pr_state.gates` would with the ``**Confirmed by user:**`` line written,
    so the round caps bound it. One the user declined that is still a
    deferral leaves ``summary["deferred"]`` too, recorded in
    ``summary["declined_deferrals"]`` for as long as it stays one, so it is
    not asked about again. Returns the notes naming each.
    """
    previous = state["rounds"][-1] if state["rounds"] else None
    answered = set(answered_deferrals(state, answers["confirmed"], answers["declined"]))
    confirmed = {i for i in answers["confirmed"] if i in answered}
    declined = {i for i in answers["declined"] if i in answered}
    if previous is not None:
        confirmed |= {i for i, e in previous["open"].items() if e.get("confirmed_by_user")}
        declined |= set(previous.get("declined_deferrals", []))
    applied = [i for i in summary["deferred"] if i in confirmed]
    for finding_id in applied:
        entry = summary["open"][finding_id]
        entry["confirmed_by_user"] = APPLIED_CONFIRMATION
        if finding_id not in summary["gating"] and pr_state.gates(
            entry["severity"],
            entry["basis"],
            escalated=entry["escalated"],
            iterate=True,
            advisory_gates=advisory_gates,
            confirmed_by_user=entry["confirmed_by_user"],
        ):
            summary["gating"].append(finding_id)
    summary["gating"] = [i for i in summary["open"] if i in summary["gating"]]
    summary["declined_deferrals"] = [
        i for i in summary["deferred"] if i in declined and i not in applied
    ]
    summary["deferred"] = [
        i for i in summary["deferred"]
        if i not in applied and i not in summary["declined_deferrals"]
    ]
    notes = []
    if applied:
        notes.append(
            f"{', '.join(applied)} confirmed by the user but still a deferral in the "
            "document: treated as confirmed, so it gates."
        )
    if summary["declined_deferrals"]:
        notes.append(
            f"{', '.join(summary['declined_deferrals'])} declined but still open: it no "
            "longer gates or joins the confirmation; move it to the rejected ledger."
        )
    return notes


def _summarise(document: pr_state.ReviewFindings, advisory_gates: bool) -> dict:
    """Return the per-round summary the state keeps of one review document."""
    return {
        "round": document.round,
        "document": document.path,
        "open": {
            f.id: {
                "severity": f.severity,
                "basis": f.basis,
                "escalated": f.escalated,
                "confirmed_by_user": f.confirmed_by_user,
                "title": f.title,
                "reference": f.reference,
                "origin": f.origin,
                "nature": f.nature,
                "subsystem": f.subsystem,
            }
            for f in document.findings
        },
        "gating": [
            f.id
            for f in document.findings
            if pr_state.finding_gates(f, iterate=True, advisory_gates=advisory_gates)
        ],
        "deferred": pr_state.deferrals(document.findings),
        "closed": list(document.closed),
        "rejected": list(document.rejected),
        "pending": [
            {"id": i, "kind": document.pending_kinds.get(i, "")}
            for i in document.pending_confirmation
        ],
    }


def _count_lost(state: dict, unavailable: str | None) -> tuple[str, str] | None:
    """Return the ``budget`` stop for a lost transcript count, or ``None``.

    Only when the token cap is the run's one enforceable cap: no wall
    clock, no reported counts (``token_counts``) and not ``uncapped``.
    """
    budget = state["budget"]
    if unavailable is None or budget.get("tokens") is None:
        return None
    if budget.get("wall-clock") is not None or budget.get("token_counts") or budget.get("uncapped"):
        return None
    return "budget", f"token count unavailable: {unavailable}"


def _budget_stop(state: dict, now: datetime | None) -> tuple[str, str] | None:
    budget = state["budget"]
    if budget.get("wall-clock") is not None:
        limit = guides.parse_duration(budget["wall-clock"])
        elapsed = elapsed_seconds(state, now)
        if elapsed >= limit:
            return "budget", f"wall clock {elapsed}s reached the {budget['wall-clock']} budget"
    if budget.get("tokens") is not None and state.get("tokens_used") is not None:
        if state["tokens_used"] >= budget["tokens"]:
            return "budget", (
                f"tokens {render_tokens(state['tokens_used'], state.get('tokens_source'))} "
                f"reached the {budget['tokens']} budget"
            )
    return None


def _stop_condition(state: dict, now: datetime | None) -> tuple[str, str] | None:
    caps = state["caps"]
    if (stop := _budget_stop(state, now)) is not None:
        return stop
    # The control round is recorded but not counted: every cap reads the
    # counted rounds only.
    rounds = loop_rounds(state)
    if len(rounds) >= caps["max-rounds"]:
        return "max-rounds", f"{len(rounds)} rounds reached max-rounds ({caps['max-rounds']})"
    tripped = attribution.regression_tripped(
        rounds,
        floor=caps.get("regression-floor", DEFAULT_REGRESSION_FLOOR),
        budget=caps.get("regression-budget", DEFAULT_REGRESSION_BUDGET),
    )
    if tripped is not None:
        return "regression-trip", tripped
    displaced = attribution.displaced_problem(rounds)
    if displaced is not None:
        return "displaced-problem", displaced
    current = rounds[-1]
    exhausted = sorted(
        i for i in current["gating"]
        if state["attempts"].get(i, 0) >= caps["max-attempts-per-finding"]
        and attribution.parse_origin(current["open"][i].get("origin")).kind != "latent"
    )
    if exhausted:
        return (
            "max-attempts-per-finding",
            f"{', '.join(exhausted)} still open after {caps['max-attempts-per-finding']} attempt(s)",
        )
    window = caps["stall-rounds"]
    later = rounds[1:]
    if len(later) >= window and not any(r.get("progress", bool(r["closures"])) for r in later[-window:]):
        return "stall-rounds", (
            f"no finding closed in the last {window} round(s)"
            if not any(r["closures"] for r in later[-window:])
            else f"no closure above the noise floor in the last {window} round(s)"
        )
    return None
