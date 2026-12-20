"""The per-review iterate ledger, ``.sdlc/reviews/issue-#<N>/review-<#>/iterate.json``.

One file per review number, not per issue: one issue directory can hold
several reviews, and each round's origins are relative to its own review's
baseline. For every round it records the HEAD reviewed, the open counts by
tier × origin, the dispositions with their agreement level, the remediation
commits and hypotheses, the outcome of each remediation attempt, the revert
events, the frozen-input hashes, the budget spent, the stop condition, and
a copy of the resume state ``--resume`` reads from the run's state file.
Each round also records every open finding's facets — severity, basis,
origin, subsystem, nature and anchor — the ids whose subsystem could not be
resolved, the ids of its deferrals (``deferred``), and the knowledge-graph
status its metadata recorded; the ledger records whether the run suppressed
the graph tool's auto-update and whether the graph was refreshed at exit.
Its baseline also records ``reviewers_per_role`` from round 1's Composition
line and flags ``under_powered`` below two, when the ``latent`` counts are
less reliable. A run with a same-code control round records it in
``rounds`` with ``"control": true`` and its measurement as the top-level
``noise_floor``, and marks each later round's new latents ``within noise``
or ``above noise`` (``noise``) against a floor of the same composition.
Each round's ``budget`` records the token count's source and, for a count
read from the session transcripts, its weighted and raw totals, rebuilds
and per-role totals. Each round's ``models`` records the model its
reviewers ran on, by role, and the main thread's, which consolidated it
and made the remediation before it (`iterate.round_models`), and the
ledger records the models the gate approved; `compare_models` groups
rounds across ledgers by those models. Each round also records, for the
findings overview, each finding's title, reference and stated residue
(`residue_of`), what it did to every finding open in the round before
(`outcomes`), the ids it rejected, its own token spend and its
reviewers' composition. `summary_counts` derives the
figures the iterate summary states from the ledgers and the run's state,
and `render_summary` puts them into the agent's prose in place of its
``{{token}}``s, refusing a count the prose types itself.

Everything in it is derived except two fields recorded at the moment they
are made (`RECORDED_FIELDS`): the remediator's hypotheses, which exist
nowhere else, and the finding → sha map, which the finalize autosquash
rewrites. The rounds, open counts, dispositions, commits and attempts are
derived from the round documents, their metadata and git; the verdicts, the
stop condition, the budget spent, the frozen-input hashes, the revert
events, the churn flags and the resume state are derived from the run's
state under ``.sdlc/iterate/``, which a rebuild therefore needs as well.
`build` is both the writer and the rebuilder: it re-derives the file and
carries the recorded section over from the one on disk.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from collections import Counter
from datetime import datetime
from importlib import metadata
from pathlib import Path

from sdlc import attribution, guides, iterate, pr_state

# 2: each round records its findings' facets, the subsystems left
# unresolved and the knowledge-graph status; the ledger records the run's
# graph auto-update suppression.
# 3: each round records its deferrals (`deferred`).
# 4: each round records whether it is the same-code control round
# (`control`) and its new latents' noise mark (`noise`); a run with a control
# round records its `noise_floor`.
# 5: each round's `budget` records where its token count came from
# (`tokens_source`) and, for a count read from the transcripts, the
# weighted total, the raw total per usage field, the rebuilds and the
# weighted total per role (`tokens_weighted`, `tokens_raw`, `rebuilds`,
# `by_role`).
# 6: each round records the models behind it (`models`: the reviewers' by
# role, the consolidator's and the remediator's, with their source and the
# notes of a reviewer whose transcript disagrees); the ledger records the
# models the gate approved (`model_settings`).
# 7: each round records the ids in its `Rejected in earlier passes` ledger
# (`rejected`), which `summary_counts` reads.
# 8: what the findings overview draws from the ledger alone: each finding's
# `title`, `reference` and `residue_of` (the `**Residue of:**` ids a
# consolidator stated); each round's `outcomes` (what it did to every
# finding open in the round before, `ROUND_OUTCOMES`), the ids it rejected
# (`rejected_this_round`), its own token spend (`tokens_spent`) and its
# reviewers' `composition` (roles and reviewers per role).
# 9: the gate's `auto_accept` and `overrides`, and the run's `auto_accepted`
# decisions (hands-off mode) made on this review.
SCHEMA_VERSION = 9

# What a round does to a finding open in the round before it (`outcomes`): a
# finding still open is ``carried``; one that left the tiers is ``reverted``
# when the round reverted its remediation, ``closed`` or ``rejected`` by the
# round's ledgers, and ``vanished`` when the round recorded neither.
ROUND_OUTCOMES = ("carried", "closed", "rejected", "reverted", "vanished")

# The group a round with no recorded model falls in (`compare_models`): a
# ledger written before schema 6, or a round whose model nothing recorded.
UNRECORDED_MODEL = "unrecorded"
# The outcomes of a remediation attempt (`outcome`), the ones `compare_models`
# reports a share of. ``pending``, a malformed ``applied`` answer, is not
# among them: it settles nothing about the remediation.
STRATEGY_RIGHT, STRATEGY_WRONG, EXECUTION_POOR = OUTCOMES = (
    "strategy-right",
    "strategy-wrong",
    "execution-poor",
)

# The fields recorded at the moment they are made and carried over by every
# rebuild, since neither the documents, git nor the run's state hold them.
# Not the full list of what a rebuild needs: the state-derived fields named
# in the module docstring need the run's state.
RECORDED_FIELDS = ("hypotheses", "commits")

# The figures the iterate summary states, each written `{{<token>}}` in the
# agent's prose and rendered from the ledgers and the run's state
# (`summary_counts`, `render_summary`).
SUMMARY_TOKENS = (
    "rounds",
    "closed",
    "rejected",
    "confirmed",
    "declined",
    "gating",
    "advisory_debt",
    "incidental",
    "regressions",
    "reverts",
    "latent",
    "strategy_right",
    "strategy_wrong",
    "execution_poor",
    "condition",
    "detail",
    "per_round",
    "auto_accepted",
)
# The words a typed count sits next to, each form as matched; the prose writes
# the token instead. `_COUNT_WORD` is built from it.
COUNT_WORDS = (
    "round",
    "rounds",
    "finding",
    "findings",
    "closed",
    "rejected",
    "regression",
    "regressions",
    "revert",
    "reverts",
    "reverted",
    "latent",
    "latents",
    "attempt",
    "attempts",
)
# The prose `render_summary` uses when the agent supplies none: every token,
# and no number of its own.
DEFAULT_SUMMARY_PROSE = (
    "Ended: {{condition}} ({{detail}}). Rounds run: {{rounds}}. Findings closed: {{closed}}; "
    "rejected: {{rejected}}. Batched confirmation: {{confirmed}} confirmed, "
    "{{declined}} declined. Remaining: {{gating}} gating, {{advisory_debt}} "
    "advisory debt, {{incidental}} incidental. Attribution: {{regressions}} "
    "regressions, {{reverts}} reverts, {{latent}} latent; remediations "
    "{{strategy_right}} strategy-right, {{strategy_wrong}} strategy-wrong, "
    "{{execution_poor}} execution-poor.\nAuto-accepted:\n{{auto_accepted}}"
    "\nPer round:\n{{per_round}}"
)

# A `{{token}}` in the summary's prose (`prose_problems`, `render_summary`),
# on one line: a `{{…}}` broken across lines is plain text to both, so the
# validator and the renderer always see the same tokens.
_TOKEN = re.compile(r"\{\{[ \t]*([^{}\n]*?)[ \t]*\}\}")


def producer() -> str:
    """Return the producer every record is stamped with: ``sdlc <version>``."""
    try:
        version = metadata.version("sdlc-mcp")
    except metadata.PackageNotFoundError:
        version = "unknown"
    return f"sdlc {version}"


def ledger_path(issue_number: int, review: int, root: Path | None = None) -> Path:
    """Return the ledger of review ``review`` for ``issue_number``."""
    return ledger_file((root or Path(".")) / pr_state.reviews_dir(issue_number), review)


def ledger_file(directory: Path, review: int) -> Path:
    """Return the ledger of review ``review`` in the target directory ``directory``."""
    return pr_state.review_dir(directory, review) / "iterate.json"


def load(path: Path) -> dict | None:
    """Return the ledger at ``path``, ``None`` when it is absent, unreadable or not a JSON object."""
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def empty_recorded() -> dict:
    """Return an empty recorded section."""
    return {field: [] for field in RECORDED_FIELDS}


def load_recorded(path: Path) -> dict:
    """Return the recorded section of the ledger at ``path``, empty when there is none."""
    data = load(path)
    recorded = data.get("recorded") if data is not None else None
    if not isinstance(recorded, dict):
        return empty_recorded()
    return {field: list(recorded.get(field, [])) for field in RECORDED_FIELDS}


def record_hypothesis(
    recorded: dict, *, finding: str, hypothesis: str, round: int, now: datetime | None = None
) -> dict:
    """Return ``recorded`` with the remediator's one-line hypothesis for ``finding``.

    ``round`` is the loop round whose findings the remediation answers.
    """
    recorded = copy.deepcopy(recorded)
    recorded["hypotheses"].append(
        {"finding": finding, "hypothesis": hypothesis, "round": round, "at": iterate.timestamp(now)}
    )
    return recorded


def record_commit(
    recorded: dict, *, sha: str, subject: str, findings: list[str], round: int
) -> dict:
    """Return ``recorded`` with a remediation commit mapped to the findings it remediates.

    Idempotent per sha. ``final`` is filled in by `map_squashed` once the
    finalize autosquash has folded the commit into another.
    """
    recorded = copy.deepcopy(recorded)
    if any(c["sha"] == sha for c in recorded["commits"]):
        return recorded
    recorded["commits"].append(
        {"sha": sha, "subject": subject, "findings": findings, "round": round, "final": None}
    )
    return recorded


def map_squashed(repo: Path, recorded: dict, base: str) -> dict:
    """Return ``recorded`` with each commit mapped to the commit the autosquash folded it into.

    A ``fixup! <subject>`` commit folds into the commit on ``base..HEAD``
    whose subject is ``<subject>``; any other commit keeps its subject. It
    runs after any finalize regroup, so a commit with no match — one the
    regroup dissolved — keeps ``final: null`` rather than naming a commit no
    longer on the branch. The pre-squash shas stay in the map either way.
    """
    recorded = copy.deepcopy(recorded)
    top = attribution.toplevel(repo)
    log = attribution.git(top, "log", "--format=%H%x00%s", f"{base}..HEAD")
    by_subject: dict[str, str] = {}
    for line in log.splitlines():
        sha, _, subject = line.partition("\0")
        by_subject.setdefault(subject, sha)
    for commit in recorded["commits"]:
        commit["final"] = by_subject.get(iterate.strip_squash_prefixes(commit["subject"]))
    return recorded


def current_review(state: dict) -> int | None:
    """Return the review number of the run's last recorded round."""
    if not state["rounds"]:
        return None
    return pr_state.iteration_of(state["rounds"][-1]["document"])


def build(
    state: dict,
    *,
    issue_number: int,
    review: int,
    repo: Path,
    recorded: dict | None = None,
    state_path: str | None = None,
) -> dict:
    """Return the ledger of review ``review``, derived afresh.

    ``recorded`` is the section carried over from the file on disk. Round
    documents that cannot be read and git commands that fail leave their
    fields empty rather than failing the build.
    """
    recorded = recorded if recorded is not None else empty_recorded()
    stamp = {"schema": SCHEMA_VERSION, "producer": producer()}
    summaries = [s for s in state["rounds"] if pr_state.iteration_of(s["document"]) == review]
    documents = [parse_round(s["document"], issue_number, review) for s in summaries]
    frozen = _frozen(state.get("frozen"))
    reverts = [dict(r) for r in state.get("reverts", [])]
    rounds = []
    earlier: list[tuple[set[str], set[str], set[str]]] = []
    previous_head: str | None = None
    previous_open: set[str] = set()
    previous_rejected: set[str] = set()
    previous_count: tuple[int | None, str | None] = (None, None)
    for index, (summary, document) in enumerate(zip(summaries, documents)):
        head = attribution.round_head(summary["document"]) or summary.get("head")
        findings = document.findings if document is not None else []
        new = iterate.new_finding_ids(earlier, [f.id for f in findings]) if index else []
        origins = {f.id: attribution.parse_origin(f.origin) for f in findings}
        loop_round = summary.get("loop_round", index + 1)
        is_control = bool(summary.get("control"))
        # A control round reviews the previous round's code unchanged: no
        # commit precedes it and it answers no remediation.
        commits = (
            _commits(repo, previous_head, head, recorded, loop_round - 1) if index and not is_control else []
        )
        attempts = _attempts(
            loop_round=loop_round,
            commits=commits,
            recorded=recorded,
            document=document,
            new=new,
            origins=origins,
            reverts=reverts,
        ) if index and not is_control else []
        dispositions = document.dispositions if document is not None else {}
        verdict = summary.get("verdict", {})
        rejected = list(document.rejected) if document is not None else []
        round_reverts = [] if is_control else [r for r in reverts if r.get("round") == loop_round]
        open_now = {f.id for f in findings}
        count = (summary.get("tokens_used"), summary.get("tokens_source"))
        reviewers_per_role, roles = iterate.composition(summary["document"])
        rounds.append(
            {
                **stamp,
                "round": summary.get("round", index + 1),
                "loop_round": loop_round,
                "control": is_control,
                "document": summary["document"],
                "head": head,
                "open": _open_counts(findings, origins),
                "findings": {f.id: _facets(f) for f in findings},
                "outcomes": round_outcomes(
                    previous_open,
                    open_now,
                    closed=set(document.closed) | _pending(document, "close") if document is not None else set(),
                    rejected=(set(rejected) - previous_rejected) | _pending(document, "reject")
                    if document is not None
                    else set(),
                    reverted={r["finding"] for r in round_reverts if r.get("finding")},
                ),
                "unresolved_subsystems": [f.id for f in findings if f.subsystem == guides.RESERVED_SUBSYSTEM],
                "graph": _round_graph(summary["document"]),
                "new": new,
                "latent": [i for i in new if origins[i].kind == "latent"],
                "noise": summary.get("noise"),
                "unrecorded": [i for i in new if origins[i].kind == "unrecorded"],
                "unassigned_natures": [
                    f.id
                    for f in findings
                    if f.id in new
                    and origins[f.id].kind == "regression"
                    and f.nature == pr_state.NATURE_UNASSIGNED
                ],
                "regressions": [
                    {"id": i, "of": list(origins[i].of), "round": origins[i].round, "commit": origins[i].commit}
                    for i in new
                    if origins[i].kind == "regression"
                ],
                "deferred": pr_state.deferrals(findings),
                "closed": list(document.closed) if document is not None else [],
                "rejected": rejected,
                "rejected_this_round": sorted(set(rejected) - previous_rejected),
                "dispositions": {
                    i: d for i, d in dispositions.items() if d.get("disposition") != "unexamined"
                },
                "carried_unexamined": sorted(
                    i for i, d in dispositions.items() if d.get("disposition") == "unexamined"
                ),
                "remediation_commits": commits,
                "attempts": attempts,
                "reverts": round_reverts,
                "frozen": frozen,
                "budget": _budget(summary),
                "tokens_spent": tokens_spent(previous_count, count) if index else None,
                "composition": {"roles": roles, "reviewers_per_role": reviewers_per_role},
                "models": _models(summary.get("models")),
                "verdict": verdict.get("verdict"),
                "stop": (
                    {"condition": verdict.get("condition"), "detail": verdict.get("detail", "")}
                    if verdict.get("verdict") == "stop"
                    else None
                ),
            }
        )
        earlier.append(
            (
                {f.id for f in findings},
                set(document.closed) if document is not None else set(),
                set(document.rejected) if document is not None else set(),
            )
        )
        previous_head = head
        previous_open = open_now
        previous_rejected |= set(rejected)
        previous_count = count
    control_summary, control_entry = next(
        (
            (s, entry)
            for s, entry in zip(summaries, rounds)
            if s.get("control") and s.get("noise_floor")
        ),
        (None, None),
    )
    noise_floor = (
        {
            **control_summary["noise_floor"],
            "document": control_summary["document"],
            "head": control_entry["head"],
        }
        if control_summary is not None
        else None
    )
    baseline_document = summaries[0]["document"] if summaries else None
    reviewers = rounds[0]["composition"]["reviewers_per_role"] if rounds else None
    return {
        **stamp,
        "issue": issue_number,
        "review": review,
        "baseline": {
            "document": baseline_document,
            "findings": [f.id for f in documents[0].findings] if documents and documents[0] is not None else [],
            "reviewers_per_role": reviewers,
            "under_powered": reviewers is not None and reviewers < 2,
        },
        **({"noise_floor": noise_floor} if noise_floor is not None else {}),
        "rounds": rounds,
        "churn": [c for c in state.get("churn", [])],
        "auto_accept": bool(state.get("auto_accept")),
        "overrides": dict(state.get("overrides") or {}),
        "auto_accepted": _auto_accepted_of(state, review),
        "model_settings": dict(state["models"]) if state.get("models") else None,
        "graph": _graph_record(state.get("graph")),
        "recorded": recorded,
        "resume": {
            "state": state_path,
            "status": state["status"],
            "escalation": state.get("escalation"),
            "resume_step": (state.get("escalation") or {}).get("resume_step"),
            "pending_reverts": list(state.get("pending_reverts", [])),
            "ended": state.get("ended"),
        },
    }


def _auto_accepted_of(state: dict, review: int) -> list[dict]:
    """Return the run's hands-off decisions made on review ``review``.

    A decision made before any round was recorded names no review and
    belongs to the run's first.
    """
    entries = state.get("auto_accepted") or []
    if not entries:
        return []
    reviews = iterate.reviews_of(state) if state.get("rounds") else []
    first = reviews[0] if reviews else None
    return [dict(e) for e in entries if (e.get("review") if e.get("review") is not None else first) == review]


def round_outcomes(
    previous: set[str], current: set[str], *, closed: set[str], rejected: set[str], reverted: set[str]
) -> dict[str, str]:
    """Return what a round did to each finding open in the round before it (`ROUND_OUTCOMES`).

    ``previous`` and ``current`` are the open ids of the two rounds;
    ``closed`` and ``rejected`` are the ids the caller counts as closed and
    rejected this round, and ``reverted`` the findings whose remediation it
    reverted. A revert outranks a closure, which outranks a
    rejection; an id in none of them ``vanished``.
    """
    outcomes = {}
    for finding in sorted(previous, key=id_order):
        if finding in current:
            outcomes[finding] = "carried"
        elif finding in reverted:
            outcomes[finding] = "reverted"
        elif finding in closed:
            outcomes[finding] = "closed"
        elif finding in rejected:
            outcomes[finding] = "rejected"
        else:
            outcomes[finding] = "vanished"
    return outcomes


def tokens_spent(previous: tuple[int | None, str | None], current: tuple[int | None, str | None]) -> int | None:
    """Return a round's own token spend from two running totals, ``None`` when unknown.

    Each argument is a round's ``(tokens_used, tokens_source)``. The counts
    are the run's running total, so a round's spend is its count less the
    previous round's — known only when both are recorded from the same
    source, since a reported count and a transcript count do not subtract.
    """
    (before, before_source), (after, after_source) = previous, current
    if before is None or after is None or before_source != after_source:
        return None
    return after - before


def id_order(finding: str) -> tuple[str, int]:
    """Return the sort key of a finding id: its prefix, then its number."""
    number = finding[1:]
    return (finding[:1], int(number) if number.isdigit() else 0)


def write(path: Path, ledger: dict) -> None:
    """Write a ledger atomically; a failed write leaves no temporary file."""
    iterate.write_json(path, ledger, prefix=".iterate.")


def build_all(
    state: dict, *, issue_number: int, repo: Path, root: Path | None = None, state_path: str | None = None
) -> list[tuple[Path, dict]]:
    """Rebuild the ledger of every review the run's rounds belong to, each with its path.

    In the order the run recorded the reviews; nothing is written.
    """
    built = []
    for review in iterate.reviews_of(state):
        path = ledger_path(issue_number, review, root)
        ledger = build(
            state,
            issue_number=issue_number,
            review=review,
            repo=repo,
            recorded=load_recorded(path),
            state_path=state_path,
        )
        built.append((path, ledger))
    return built


def write_all(
    state: dict, *, issue_number: int, repo: Path, root: Path | None = None, state_path: str | None = None
) -> list[Path]:
    """Rebuild and write the ledger of every review the run's rounds belong to."""
    built = build_all(state, issue_number=issue_number, repo=repo, root=root, state_path=state_path)
    for path, ledger in built:
        write(path, ledger)
    return [path for path, _ in built]


def update_recorded(path: Path, recorded: dict) -> None:
    """Replace the recorded section of the ledger at ``path``, creating it if absent."""
    data = load(path)
    if data is None:
        data = {"schema": SCHEMA_VERSION, "producer": producer()}
    data["recorded"] = recorded
    write(path, data)


def outcome(applied: str | None, closed: bool, regressions: list[str]) -> str:
    """Return the three-way split for one remediation attempt.

    ``execution-poor`` when the remediation was not applied or caused a
    regression; otherwise ``strategy-right`` when its finding closed and
    ``strategy-wrong`` when it was applied and the finding is still carried;
    ``pending`` when the ``applied`` answer is neither ``yes`` nor ``no`` (a
    malformed answer kept as written). When the round gave no
    ``applied`` answer, `_attempts` settles it from the commits: a
    ``Remediates:`` commit stands for an applied remediation (``yes``), and
    an attempt with none was not applied (``no``).
    """
    if applied == "no" or regressions:
        return EXECUTION_POOR
    if closed:
        return STRATEGY_RIGHT
    if applied == "yes":
        return STRATEGY_WRONG
    return "pending"


def parse_round(document: str, issue_number: int, review: int) -> pr_state.ReviewFindings | None:
    """Return a round document of review ``review`` parsed, or ``None`` when it cannot be read.

    A missing or unreadable file, or a document the parser rejects, is
    ``None`` rather than an error. An unsealed phased round is read like any
    other: the ledger records a round, it does not consume one.
    """
    try:
        return pr_state.parse_review_document(document, issue_number, review, sealed=False)
    except (OSError, ValueError):
        return None


def compare_models(ledgers: list[dict]) -> dict:
    """Return the loop's quality metrics grouped by reviewer model and by remediator model.

    ``ledgers`` are iterate ledgers as read from disk, of any schema. The
    result has a ``reviewer`` and a ``remediator`` grouping, each mapping a
    model to that model's metrics:

    * ``latents_per_reviewer`` — new ``latent`` findings per round per
      reviewer: the latents of every round after a review's first (the
      control round included), divided by the reviewers those rounds ran,
      ``reviewers_per_role`` (from the baseline, 1 when unreadable) × the
      round's roles; ``None`` with no such round. A round with no recorded
      models names no roles and counts as one, so the `UNRECORDED_MODEL`
      group's rate is an upper bound.
    * ``strategy-right``, ``strategy-wrong``, ``execution-poor`` — each
      outcome's share of the remediation attempts, ``None`` with none.
    * ``rounds_to_clean`` — the loop rounds of each ledger that ended clean
      and whose rounds all fall in the group. A ledger ended clean when its
      recorded ending (``resume.ended``) is ``clean`` — a run whose last
      round's verdict is ``confirm`` ends so after the batched confirmation
      — and, for a ledger with no recorded ending, when its last round's
      verdict is ``clean``.
    * ``tokens_per_round`` — the mean of each round's weighted transcript
      count less the previous round's, over the rounds where both are
      recorded; ``None`` with none. The counts are the run's running total,
      so a review's first round, whose count includes the stages before it,
      is not a round's spend and is left out.

    with the counts they rest on (``ledgers``, ``rounds``, ``latent_rounds``,
    ``latents``, ``reviewer_rounds``, ``attempts``, ``token_rounds``). A
    round's reviewer model is its roles' model when they agree, their models
    joined with ``+`` when they do not; a round with no ``models`` — a
    ledger before schema 6 — or no value is `UNRECORDED_MODEL`. Loop round
    1 and the control round, which no remediation precedes, are left out of
    the remediator grouping; any other round whose remediator is unknown
    falls in `UNRECORDED_MODEL` there.
    """
    groups: dict[str, dict] = {"reviewer": {}, "remediator": {}}
    for ledger in ledgers:
        per_role = (ledger.get("baseline") or {}).get("reviewers_per_role") or 1
        rounds = ledger.get("rounds") or []
        keys: dict[str, set[str]] = {"reviewer": set(), "remediator": set()}
        previous_tokens: int | None = None
        for index, entry in enumerate(rounds):
            models = entry.get("models") or {}
            reviewers = models.get("reviewers") or {}
            by = {"reviewer": _group_key(list(reviewers.values()))}
            # Loop round 1 and the control round had no remediation before
            # them (the rule `iterate.round_models` writes ``None`` by): they
            # say nothing about a remediator. Any other round without one is
            # unrecorded, not left out.
            if not entry.get("control") and entry.get("loop_round") != 1:
                by["remediator"] = _group_key([models.get("remediator")])
            tokens = (entry.get("budget") or {}).get("tokens_weighted")
            spent = tokens - previous_tokens if tokens is not None and previous_tokens is not None else None
            previous_tokens = tokens
            for grouping, key in by.items():
                keys[grouping].add(key)
                metrics = groups[grouping].setdefault(key, _empty_metrics())
                metrics["rounds"] += 1
                if index:
                    metrics["latent_rounds"] += 1
                    metrics["latents"] += len(entry.get("latent") or [])
                    metrics["reviewer_rounds"] += per_role * max(len(reviewers), 1)
                for attempt in entry.get("attempts") or []:
                    metrics["attempts"] += 1
                    if attempt.get("outcome") in OUTCOMES:
                        metrics["_outcomes"][attempt["outcome"]] += 1
                if spent is not None:
                    metrics["token_rounds"] += 1
                    metrics["_tokens"] += spent
        ended = (ledger.get("resume") or {}).get("ended")
        if ended:
            clean = ended.get("condition") == "clean"
        else:
            clean = bool(rounds) and rounds[-1].get("verdict") == "clean"
        loop_rounds = max((r.get("loop_round") or 0 for r in rounds), default=0)
        for grouping, seen in keys.items():
            for key in seen:
                groups[grouping][key]["ledgers"] += 1
            if clean and len(seen) == 1:
                groups[grouping][next(iter(seen))]["rounds_to_clean"].append(loop_rounds)
    return {grouping: {key: _finish_metrics(m) for key, m in sorted(found.items())} for grouping, found in groups.items()}


def summary_counts(state: dict, ledgers: list[dict]) -> dict[str, int | str]:
    """Return every `SUMMARY_TOKENS` figure from the run's ledgers and state.

    ``ledgers`` are the run's ledgers, one per review, in the order the run
    recorded them. Summed over every ledger's rounds: ``closed`` (each
    round's `Closed this round`), ``regressions``, ``latent`` and the
    attempt outcomes ``strategy_right``, ``strategy_wrong`` and
    ``execution_poor``; ``rejected`` is each review's last round's rejected
    ids that are not open there. From the last round: ``gating`` (the run's
    state), ``advisory_debt`` (open advisories not gating) and
    ``incidental``. From the state: ``rounds`` (counted rounds, the control
    round excluded), ``confirmed`` and ``declined`` (every batched
    confirmation's answers), ``reverts`` (every revert made), and
    ``condition`` — the ending's condition, else the escalation's reason,
    else the run's status — and ``detail``, the escalation's detail, else
    ``none``. ``per_round`` is one line per counted round (`round_lines`).
    ``auto_accepted`` lists the hands-off decisions, one
    ``- <kind>, <decision>: <rationale>`` line each, with the chain's
    finding ids and the run's artifact paths scrubbed from the rationale
    (`iterate.scrub_residue`), so a PR description may carry it; ``none``
    when there are none.
    """
    counts: dict[str, int | str] = dict.fromkeys(SUMMARY_TOKENS, 0)
    outcomes = {STRATEGY_RIGHT: "strategy_right", STRATEGY_WRONG: "strategy_wrong", EXECUTION_POOR: "execution_poor"}
    for entry in ledgers:
        rounds = entry.get("rounds") or []
        for item in rounds:
            counts["closed"] += len(item.get("closed") or [])
            counts["regressions"] += len(item.get("regressions") or [])
            counts["latent"] += len(item.get("latent") or [])
            for attempt in item.get("attempts") or []:
                if attempt.get("outcome") in outcomes:
                    counts[outcomes[attempt["outcome"]]] += 1
        if rounds:
            last = rounds[-1]
            open_ids = set(last.get("findings") or {})
            counts["rejected"] += len([i for i in last.get("rejected") or [] if i not in open_ids])
    last_round = state["rounds"][-1] if state["rounds"] else None
    gating = set(last_round.get("gating", [])) if last_round else set()
    counts["gating"] = len(gating)
    last_findings = ((ledgers[-1].get("rounds") or [{}])[-1].get("findings") or {}) if ledgers else {}
    for finding_id, facets in last_findings.items():
        severity = (facets or {}).get("severity")
        if severity == "advisory" and finding_id not in gating:
            counts["advisory_debt"] += 1
        elif severity == "incidental":
            counts["incidental"] += 1
    counts["rounds"] = iterate.loop_round(state)
    for event in state["history"]:
        if event["event"] == "confirm":
            counts["confirmed"] += len(event.get("confirmed") or [])
            counts["declined"] += len(event.get("declined") or [])
    counts["reverts"] = len(state.get("reverts") or [])
    if state.get("ended"):
        counts["condition"] = state["ended"]["condition"]
    elif state.get("escalation"):
        counts["condition"] = state["escalation"]["reason"]
    else:
        counts["condition"] = state["status"]
    detail = "" if state.get("ended") else (state.get("escalation") or {}).get("detail", "")
    counts["detail"] = detail or "none"
    counts["per_round"] = "\n".join(round_lines(ledgers)) or "none"
    entries = state.get("auto_accepted") or []
    if entries:
        ids = iterate.chain_ids(state)
        counts["auto_accepted"] = "\n".join(
            f"- {e['kind']}, {e['decision']}: {iterate.scrub_residue(e['rationale'], state, ids=ids)}"
            for e in entries
        )
    else:
        counts["auto_accepted"] = "none"
    return counts


def round_lines(ledgers: list[dict]) -> list[str]:
    """Return the summary's attribution, one ``- round <k>: …`` line per counted round.

    Each line gives the round's regressions, reverts, latent findings and
    attempt outcomes, its ``noise`` mark when recorded, and its reviewer,
    consolidator and remediator models with any note; a control round is
    not counted, and a ledger with a ``noise_floor`` adds a line naming the
    control round that measured it.
    """
    lines = []
    for entry in ledgers:
        for item in entry.get("rounds") or []:
            if item.get("control"):
                continue
            outcomes = Counter(a.get("outcome") for a in item.get("attempts") or [])
            parts = [
                f"{len(item.get('regressions') or [])} regression(s), "
                f"{len(item.get('reverts') or [])} revert(s), {len(item.get('latent') or [])} latent",
                f"remediations {outcomes[STRATEGY_RIGHT]} strategy-right, "
                f"{outcomes[STRATEGY_WRONG]} strategy-wrong, {outcomes[EXECUTION_POOR]} execution-poor",
            ]
            if item.get("noise"):
                parts.append(str(item["noise"]))
            models = _models_line(item.get("models"))
            if models:
                parts.append(models)
            lines.append(f"- round {item.get('loop_round', item.get('round'))}: " + "; ".join(parts))
        floor = entry.get("noise_floor")
        if floor:
            lines.append("- noise floor: measured by the control round")
    return lines


def _models_line(models: dict | None) -> str:
    """Return a round's recorded models as one summary clause, or ``""`` when none were recorded."""
    if not models:
        return ""
    named = [f"{role} {model}" for role, model in sorted((models.get("reviewers") or {}).items())]
    named += [f"{who} {models[who]}" for who in ("consolidator", "remediator") if models.get(who)]
    text = "models " + (", ".join(named) if named else "unrecorded")
    notes = models.get("notes") or []
    return text + ("".join(f" ({note})" for note in notes))


# A typed count (`prose_problems`): a number, digits or a cardinal word up to
# twenty, within one word of a `COUNT_WORDS` word on either side.
_NUMBER = (
    r"(?<![\w.#])(?:\d+|zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve"
    r"|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty)(?![\w])"
)
_COUNT_WORD = r"\b(?:" + "|".join(map(re.escape, COUNT_WORDS)) + r")\b"
_TYPED_COUNT = re.compile(
    rf"{_NUMBER}(?:\s+[A-Za-z-]+)?\s+{_COUNT_WORD}"
    rf"|{_COUNT_WORD}\s*[:=]?\s*(?:[A-Za-z-]+\s*[:=]?\s*)?[(\[]?\s*{_NUMBER}",
    re.IGNORECASE,
)


def prose_problems(prose: str) -> list[str]:
    """Return what `render_summary` refuses in ``prose``, one line each, in order.

    An unknown ``{{token}}`` (not in `SUMMARY_TOKENS`), and a number typed
    within one word of a `COUNT_WORDS` word on either side (after it,
    possibly in parentheses or brackets), digits or a cardinal word up to
    twenty. Empty when the prose may be rendered.
    """
    problems = []
    for number, line in enumerate(prose.splitlines(), 1):
        for match in _TOKEN.finditer(line):
            if match.group(1) not in SUMMARY_TOKENS:
                problems.append(f"line {number}: unknown token `{match.group(0)}`")
        bare = _TOKEN.sub("TOKEN", line)
        for match in _TYPED_COUNT.finditer(bare):
            problems.append(
                f"line {number}: typed count `{' '.join(match.group(0).split())}` — write its {{{{token}}}}"
            )
    return problems


def render_summary(prose: str, counts: dict[str, int | str]) -> str:
    """Return ``prose`` with each ``{{token}}`` replaced by its figure in ``counts``.

    Raises ``ValueError`` listing every `prose_problems` line when the prose
    types a count or names an unknown token. The same prose and counts
    always render the same bytes.
    """
    problems = prose_problems(prose)
    if problems:
        raise ValueError("\n".join(problems))
    return _TOKEN.sub(lambda m: str(counts[m.group(1)]), prose)


def _budget(summary: dict) -> dict:
    """Return a round's budget spent: wall clock, token count and its source.

    The transcript fields are ``null`` for a round whose count was reported
    or not made, and for a summary written before they were recorded.
    """
    return {
        "elapsed": summary.get("elapsed"),
        "tokens_used": summary.get("tokens_used"),
        "tokens_source": summary.get("tokens_source"),
        "tokens_weighted": summary.get("tokens_weighted"),
        "tokens_raw": summary.get("tokens_raw"),
        "rebuilds": summary.get("rebuilds"),
        "by_role": summary.get("by_role"),
    }


def _models(models: dict | None) -> dict | None:
    """Return a round's models as the ledger records them; ``None`` when none were recorded."""
    if not isinstance(models, dict):
        return None
    return {
        "reviewers": dict(models.get("reviewers") or {}),
        "consolidator": models.get("consolidator"),
        "remediator": models.get("remediator"),
        "source": models.get("source"),
        "notes": list(models.get("notes") or []),
    }


def _group_key(models: list[str | None]) -> str:
    """Return the group a round's models put it in: one model, ``a+b``, or `UNRECORDED_MODEL`.

    A value that is already ``+``-joined — a role whose reviewers ran on
    more than one model (`iterate.round_models`) — contributes each of its
    models.
    """
    named = sorted({iterate.model_alias(part) for m in models if m for part in m.split("+")})
    return "+".join(named) if named else UNRECORDED_MODEL


def _empty_metrics() -> dict:
    return {
        "ledgers": 0,
        "rounds": 0,
        "latent_rounds": 0,
        "latents": 0,
        "reviewer_rounds": 0,
        "attempts": 0,
        "_outcomes": dict.fromkeys(OUTCOMES, 0),
        "rounds_to_clean": [],
        "token_rounds": 0,
        "_tokens": 0,
    }


def _finish_metrics(metrics: dict) -> dict:
    """Return a group's counts with its rates computed and its working totals dropped."""
    outcomes = metrics.pop("_outcomes")
    tokens = metrics.pop("_tokens")
    attempts = metrics["attempts"]
    return {
        **metrics,
        "latents_per_reviewer": (
            metrics["latents"] / metrics["reviewer_rounds"] if metrics["reviewer_rounds"] else None
        ),
        **{outcome: (n / attempts if attempts else None) for outcome, n in outcomes.items()},
        "tokens_per_round": tokens / metrics["token_rounds"] if metrics["token_rounds"] else None,
    }


def _frozen(manifest: dict | None) -> dict | None:
    if manifest is None:
        return None
    hashed = {k: v for k, v in manifest.items() if k != "captured_at"}
    digest = hashlib.sha256(json.dumps(hashed, sort_keys=True).encode()).hexdigest()
    return {
        "rev": manifest.get("rev"),
        "digest": digest,
        "files": manifest.get("files", {}),
        "criteria": manifest.get("criteria"),
        "tests": len(manifest.get("tests", {})),
    }


def _facets(finding: pr_state.ReviewFinding) -> dict:
    """Return one finding's facets as the ledger records them."""
    anchor = (
        {"node": finding.anchor, "commit": finding.anchor_commit}
        if finding.anchor is not None
        else None
    )
    return {
        "severity": finding.severity,
        "basis": finding.basis,
        "origin": finding.origin,
        "subsystem": finding.subsystem,
        "nature": finding.nature,
        "anchor": anchor,
        "title": finding.title,
        "reference": finding.reference,
        "residue_of": list(finding.residue_of),
    }


def _round_graph(document: str) -> dict | None:
    """Return the knowledge-graph status a round's metadata records, or ``None``."""
    graph = pr_state.read_metadata(pr_state.metadata_path(document)).get("graph")
    return graph if isinstance(graph, dict) else None


def _graph_record(record: dict | None) -> dict | None:
    """Return the run's auto-update record without the config text it keeps for restoring."""
    if not isinstance(record, dict):
        return None
    return {k: v for k, v in record.items() if k != "original"}


def _open_counts(findings: list[pr_state.ReviewFinding], origins: dict) -> dict:
    counts = {tier: {origin: 0 for origin in attribution.ORIGINS} for tier in pr_state.SEVERITIES}
    for finding in findings:
        counts[finding.severity][origins[finding.id].kind] += 1
    return counts


def _commits(repo: Path, base: str | None, head: str | None, recorded: dict, round: int) -> list[dict]:
    """Return the remediation commits a round reviewed: from git, else from the record."""
    if base and head:
        try:
            top = attribution.toplevel(repo)
            commits = (attribution.remediation(top, sha) for sha in attribution.commits_between(top, base, head))
            return [commit for commit in commits if commit is not None]
        except ValueError:
            pass
    return [
        {"sha": c["sha"], "subject": c["subject"], "findings": c["findings"]}
        for c in recorded["commits"]
        if c.get("round") == round
    ]


def _pending(document: pr_state.ReviewFindings, kind: str) -> set[str]:
    """Return the ids the round removed provisionally by ``kind`` (``close`` or ``reject``), awaiting confirmation."""
    return {i for i in document.pending_confirmation if document.pending_kinds.get(i) == kind}


def _attempts(
    *,
    loop_round: int,
    commits: list[dict],
    recorded: dict,
    document: pr_state.ReviewFindings | None,
    new: list[str],
    origins: dict,
    reverts: list[dict],
) -> list[dict]:
    answered = loop_round - 1
    hypotheses = [h for h in recorded["hypotheses"] if h["round"] == answered]
    findings: list[str] = []
    for item in hypotheses:
        if item["finding"] not in findings:
            findings.append(item["finding"])
    for commit in commits:
        for finding in commit["findings"]:
            if finding not in findings:
                findings.append(finding)
    closed = set(document.closed) | _pending(document, "close") if document is not None else set()
    dispositions = document.dispositions if document is not None else {}
    attempts = []
    for finding in findings:
        shas = [c["sha"] for c in commits if finding in c["findings"]]
        disposition = dispositions.get(finding, {})
        applied = "yes" if finding in closed else disposition.get("applied") if disposition else None
        if applied == "—":
            applied = None
        # With no answer from the round, the commits decide: a `Remediates:`
        # commit is the remediator's record that it applied a remediation,
        # and none means it did not.
        if applied is None:
            applied = "yes" if shas else "no"
        caused = [
            i for i in new
            if origins[i].kind == "regression" and finding in origins[i].of and origins[i].round == answered
        ]
        reverted = any(r["finding"] == finding and r.get("round") == loop_round for r in reverts)
        attempts.append(
            {
                "finding": finding,
                "hypothesis": next((h["hypothesis"] for h in reversed(hypotheses) if h["finding"] == finding), None),
                "commits": shas,
                "applied": applied,
                "closed": finding in closed,
                "regressions": caused,
                "reverted": reverted,
                "outcome": outcome(applied, finding in closed, caused),
            }
        )
    return attempts
