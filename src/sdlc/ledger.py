"""The per-review iterate ledger, ``.sdlc/reviews/issue-#<N>/iterate-<#>.json``.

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
rounds across ledgers by those models.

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
SCHEMA_VERSION = 6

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


def producer() -> str:
    """Return the producer every record is stamped with: ``sdlc <version>``."""
    try:
        version = metadata.version("sdlc-mcp")
    except metadata.PackageNotFoundError:
        version = "unknown"
    return f"sdlc {version}"


def ledger_path(issue_number: int, review: int, root: Path | None = None) -> Path:
    """Return the ledger of review ``review`` for ``issue_number``."""
    return (root or Path(".")) / pr_state.reviews_dir(issue_number) / f"iterate-{review}.json"


def empty_recorded() -> dict:
    """Return an empty recorded section."""
    return {field: [] for field in RECORDED_FIELDS}


def load_recorded(path: Path) -> dict:
    """Return the recorded section of the ledger at ``path``, empty when there is none."""
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return empty_recorded()
    recorded = data.get("recorded") if isinstance(data, dict) else None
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
        subject = commit["subject"]
        while subject.startswith(("fixup! ", "squash! ", "amend! ")):
            subject = subject.split(" ", 1)[1]
        commit["final"] = by_subject.get(subject)
    return recorded


def reviews_of(state: dict) -> list[int]:
    """Return the review numbers the run's recorded rounds belong to."""
    numbers = []
    for summary in state["rounds"]:
        iteration = pr_state.iteration_of(summary["document"])
        if iteration is not None and iteration not in numbers:
            numbers.append(iteration)
    return numbers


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
                "dispositions": {
                    i: d for i, d in dispositions.items() if d.get("disposition") != "unexamined"
                },
                "carried_unexamined": sorted(
                    i for i, d in dispositions.items() if d.get("disposition") == "unexamined"
                ),
                "remediation_commits": commits,
                "attempts": attempts,
                "reverts": [] if is_control else [r for r in reverts if r.get("round") == loop_round],
                "frozen": frozen,
                "budget": _budget(summary),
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
    reviewers = iterate.composition(baseline_document)[0] if baseline_document else None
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


def write(path: Path, ledger: dict) -> None:
    """Write a ledger atomically; a failed write leaves no temporary file."""
    iterate.write_json(path, ledger, prefix=".iterate.")


def write_all(
    state: dict, *, issue_number: int, repo: Path, root: Path | None = None, state_path: str | None = None
) -> list[Path]:
    """Rebuild and write the ledger of every review the run's rounds belong to."""
    written = []
    for review in reviews_of(state):
        path = ledger_path(issue_number, review, root)
        ledger = build(
            state,
            issue_number=issue_number,
            review=review,
            repo=repo,
            recorded=load_recorded(path),
            state_path=state_path,
        )
        write(path, ledger)
        written.append(path)
    return written


def update_recorded(path: Path, recorded: dict) -> None:
    """Replace the recorded section of the ledger at ``path``, creating it if absent."""
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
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
    closed = set(document.closed) if document is not None else set()
    if document is not None:
        closed |= {i for i in document.pending_confirmation if document.pending_kinds.get(i) == "close"}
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
