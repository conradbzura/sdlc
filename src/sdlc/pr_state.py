"""GitHub PR state helpers for the ``sdlc_implement`` and ``sdlc_review`` MCP endpoints."""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from collections.abc import Callable, Iterable
from typing import Literal, get_args

from sdlc import dispatch_record, guides


# Past this many characters Claude Code saves a tool result to a file and
# hands the agent a path, so every return is held under it. Defined here, not
# in `server`, because `render_findings` bounds its own return by it.
RETURN_LIMIT = 50_000

# A model name as a Composition line records it and the iterate gate takes it:
# an Agent-tool alias (`opus`) or a transcript's `message.model`
# (`claude-opus-5-5`). One definition, so the writer's check and the reader's
# parse cannot drift.
MODEL_NAME = r"[A-Za-z0-9][A-Za-z0-9._\[\]-]{0,99}"


class GhUnavailable(Exception):
    """Raised when ``gh`` is missing, unauthenticated, or returns an unexpected error.

    The dispatcher in ``server.py`` catches this and falls back to the
    fresh-implementation prompt with a diagnostic comment so the LLM can
    proceed manually.
    """


@dataclass(frozen=True)
class Finding:
    """A single piece of unresolved PR review feedback."""

    kind: Literal["review_thread", "review_body"]
    path: str | None
    line: int | None
    body: str
    author: str | None


@dataclass(frozen=True)
class PrContext:
    """PR metadata for the no-feedback (continue) flow."""

    pr_number: int
    head_ref: str
    url: str


@dataclass(frozen=True)
class Findings:
    """PR metadata plus the enumerated review feedback."""

    pr_number: int
    head_ref: str
    url: str
    findings: list[Finding]

    def format(self) -> str:
        """Render the findings as a human-readable block for the skill prompt."""
        lines = [
            f"PR: #{self.pr_number} ({self.url})",
            f"Branch: {self.head_ref}",
            f"Findings ({len(self.findings)}):",
        ]
        for index, finding in enumerate(self.findings, start=1):
            if finding.path is not None and finding.line is not None:
                citation = f"{finding.path}:{finding.line}"
            elif finding.path is not None:
                citation = finding.path
            else:
                citation = "(PR-level review)"
            author = finding.author or "unknown"
            lines.append(
                f"  {index}. [{finding.kind}] {citation} — @{author}: {finding.body}"
            )
        return "\n".join(lines)


# The three severity tiers, in gate order. Only ``blocking`` gates termination;
# ``advisory`` records debt to pay now or later; ``incidental`` records an
# observation that does not pertain to the issue the PR closes, deferred rather
# than dismissed.
_Severity = Literal["blocking", "advisory", "incidental"]
# The tiers in gate order, derived from the alias so the vocabulary has one
# source of truth.
SEVERITIES: tuple[str, ...] = get_args(_Severity)

# What a finding rests on, stated as the repair question: would fixing it
# require changing code or an acceptance criterion? ``defect`` names a runnable
# artifact, ``criterion`` quotes an acceptance criterion verbatim, ``rule``
# quotes a guide rule verbatim and names the guide, ``judgement`` is everything
# else. ``unrecorded`` is not a basis a writer chooses: it is what a document
# written before the field existed — or a PR-URL conversion — parses as.
_Basis = Literal["defect", "criterion", "rule", "judgement", "unrecorded"]
# The bases a writer may choose, derived from the alias so the vocabulary has
# one source of truth.
BASES: tuple[str, ...] = tuple(b for b in get_args(_Basis) if b != "unrecorded")

# The bases on which an advisory finding gates in iterate mode. ``rule`` is
# absent because a Tier 2 rule finding is one its role's Blocking policy
# placed below blocking; ``unrecorded`` because an advisory never gated.
_ADVISORY_GATING_BASES = ("defect", "criterion")

# The nature taxonomy is defined once, in `nature-taxonomy.md`, and included
# byte for byte wherever it is used; the vocabulary is parsed from that file
# so the parser cannot drift from the text the consolidator reads.
NATURE_TAXONOMY_PATH = Path(__file__).resolve().parent / "nature-taxonomy.md"
_NATURE_ENTRY = re.compile(r"^- `(?P<value>[a-z-]+)` — ")
# What a consolidator writes when no category fits. Not a category.
NATURE_NONE = "none"
# What a finding with no `**Nature:**` line (or an unrecognised value) reads
# as: nobody assigned one, which is not the same as "no category fits".
NATURE_UNASSIGNED = "unassigned"


# Sits among the taxonomy constants, not with the functions, because `NATURES`
# below is computed from it at import (the Python Style Guide's topic-interleaved
# exception).
def nature_values(path: Path = NATURE_TAXONOMY_PATH) -> tuple[str, ...]:
    """Return the nature values the taxonomy file at ``path`` defines, in order, without `NATURE_NONE`."""
    return tuple(
        match.group("value")
        for match in map(_NATURE_ENTRY.match, path.read_text().splitlines())
        if match is not None and match.group("value") != NATURE_NONE
    )


# The closed nature taxonomy, in its defined order; `none` is not in it.
NATURES: tuple[str, ...] = nature_values()


@dataclass(frozen=True)
class ReviewFinding:
    """A single finding parsed from a local ``.sdlc/reviews`` review document.

    Evidence fields:

    * ``basis`` — the finding's evidence kind, one of `BASES`, or
      ``unrecorded`` for a finding with no recognised kind: what a legacy
      document or a PR-URL conversion parses as. An ``unrecorded`` finding
      keeps the severity its tier gives it.
    * ``basis_evidence`` — the text after the kind; when the kind is not
      recognised, the whole value of the ``**Basis:**`` line.
    * ``escalated`` — the ``**Escalated:**`` reason, or ``None`` unless the
      consolidator escalated the finding. An escalated finding keeps its tier.
      An ``after repair`` reason makes it a deferral (`is_deferral`).
    * ``confirmed_by_user`` — the ``**Confirmed by user:**`` value: the round
      whose batched confirmation confirmed a deferral, after which it gates
      again; ``None`` otherwise.
    * ``origin`` — the ``**Origin:**`` value an iterate round recorded, or
      ``None``.

    Facets (`facets`):

    * ``subsystem`` — the ``**Subsystem:**`` value resolved at consolidation
      (``unresolved`` when the reference names no file), or ``None`` for a
      finding written without one.
    * ``nature`` — one of `NATURES`, `NATURE_NONE`, or `NATURE_UNASSIGNED`
      for a finding with no recognised ``**Nature:**`` value.
    * ``anchor`` / ``anchor_commit`` — the knowledge-graph node id and graph
      commit of the ``**Anchor:**`` line, or ``None``: written only when the
      graph was current for the round.
    """

    id: str
    title: str
    severity: _Severity
    reference: str
    issue: str
    remediation: str
    touched_commit: str | None
    # Defaulted so a document without the field, and every existing
    # constructor, keeps working: a legacy finding is `unrecorded` and keeps
    # the severity its tier gives it.
    basis: _Basis = "unrecorded"
    # Everything after the kind on the `**Basis:**` line — the artifact, the
    # quoted criterion or rule — or the whole value when the kind is not one
    # of `BASES`, so a malformed line is reported rather than lost.
    basis_evidence: str = ""
    # The `**Escalated:**` reason, when the consolidator escalated the finding
    # to the user. Escalation never moves a finding between tiers.
    escalated: str | None = None
    # The `**Confirmed by user:**` value — the round whose batched
    # confirmation confirmed this deferral — or `None`. Its artifact never
    # showed the defect, so it is neither closed by a pin nor admitted by churn.
    confirmed_by_user: str | None = None
    # The `**Origin:**` value an iterate consolidator recorded — `baseline`,
    # `latent`, `regression of <id>@<k> (<sha>)` or `undetermined (<reason>)`
    # (`attribution.parse_origin` reads it) — or `None` when the finding has
    # no origin line, as every finding outside iterate mode does.
    origin: str | None = None
    # The facets, all defaulted so a document written before them parses.
    subsystem: str | None = None
    nature: str = NATURE_UNASSIGNED
    anchor: str | None = None
    anchor_commit: str | None = None
    # The role stems the heading's attribution names (`— general-purpose
    # (3/3 reviewers), python (1/3)`), which a re-review routes the finding
    # by; empty when the heading carries no readable attribution.
    roles: tuple[str, ...] = ()
    # The ids the `**Residue of:**` line names: the earlier findings whose
    # remediation the consolidator read this one as the residue of. Stated,
    # not established — an `**Origin:** regression of …` is the established
    # relation — and empty for a finding with no such line.
    residue_of: tuple[str, ...] = ()


def basis_may_gate(basis: str, *, iterate: bool, rule_gates: bool = True) -> bool:
    """Return whether a finding resting on ``basis`` may hold a review open.

    Gating is decided by basis, not by the role that raised the finding:

    * ``defect`` and ``criterion`` may always gate, whichever role raised them.
    * ``rule`` follows the raising role's Blocking policy; pass ``rule_gates``
      False for a role whose policy declares rule findings advisory-only.
    * ``judgement`` never gates in iterate mode. Outside it, a blocking
      judgement finding still gates — it is escalated, never demoted.
    * ``unrecorded`` (a legacy or converted document) gates as a BLOCKING
      finding always did. An advisory never gated, and `may_report_clean`
      does not consult this function for one: an advisory gates only on
      ``defect`` or ``criterion``, because a Tier 2 ``rule`` finding is one
      its role's Blocking policy already placed below blocking.
    """
    if basis == "rule":
        return rule_gates
    if basis == "judgement":
        return not iterate
    return True


def parse_nature(value: str | None) -> str:
    """Return the nature a ``**Nature:**`` value names.

    The first word, case-insensitively and with any backticks dropped: one of
    `NATURES`, or `NATURE_NONE` when the consolidator found no category fits.
    A missing value, or a word outside both, is `NATURE_UNASSIGNED`.
    """
    if not value:
        return NATURE_UNASSIGNED
    match = re.match(r"^[`*_]*(?P<word>[A-Za-z-]+)", value.strip())
    word = match.group("word").lower() if match is not None else ""
    if word in NATURES or word == NATURE_NONE:
        return word
    return NATURE_UNASSIGNED


def _by_severity(findings: list[ReviewFinding]) -> list[ReviewFinding]:
    """Return ``findings`` blocking first, then advisory, then incidental.

    The order a consumer spends attention in: only the first tier gates, and
    only the last is a deferral.
    """
    return (
        [f for f in findings if f.severity == "blocking"]
        + [f for f in findings if f.severity == "advisory"]
        + [f for f in findings if f.severity == "incidental"]
    )


def _render_enumeration(
    findings: list[ReviewFinding],
    orphaned_ids: list[str] | None = None,
    *,
    last: Callable[[ReviewFinding], str] = lambda f: f.title,
) -> list[str]:
    """Render every finding as one line: id, severity, reference, title.

    ``last`` chooses the final column: the title by default, or another field
    for a caller whose consumer reads the title elsewhere —
    `ReviewFindings.enumeration` lists the touched commit there.

    The enumeration half of the fetch tool. A consumer that needs to know
    WHICH findings a document holds — reconciling a seeded enumeration against
    the file, or listing a walk's work — needs no body, and paying for 41 bodies
    to learn 41 ids is the cost incremental disclosure exists to avoid.

    The trailing ``Ids:`` line is the reconciliation surface: a caller
    comparing id sets compares that one line rather than parsing the table,
    which is what the hand-written scanners this replaced kept getting wrong.
    It stays LAST so a caller may keep reading it by suffix.

    ``Outside any tier:`` sits immediately above it and is what gives step
    7(0) a second source to compare against. Without it the gate compared the
    parser's enumeration against the parser's enumeration — a heading that
    drifted outside the tiers is absent from both sides, so the one failure
    the gate exists for could never fire. It is emitted UNCONDITIONALLY, as
    ``none`` when there are none: an omitted line cannot be told from a server
    that predates the field, and the gate would silently degrade back to the
    no-op it was.
    """
    ordered = _by_severity(findings)
    lines = [""]
    lines.extend(
        f"  {f.id}\t{f.severity}\t{f.reference}\t{last(f)}" for f in ordered
    )
    outside = " ".join(orphaned_ids) if orphaned_ids else "none"
    lines += [
        "",
        f"Outside any tier: {outside}",
        f"Ids: {' '.join(f.id for f in ordered)}",
    ]
    return lines


@dataclass(frozen=True)
class ReviewFindings:
    """A parsed local review document: its provenance and its findings.

    ``pending_confirmation`` lists the ids in the document's
    ``## Pending confirmation`` ledger, in order; empty when the ledger is
    absent. While it is non-empty, `may_report_clean` returns False.
    ``pending_kinds`` maps each of those ids to its entry's kind (``close``,
    ``reject``, ``re-tier``, ``escalated`` or ``deferred``), and ``closed`` and
    ``rejected`` list the ids in the ``## Closed this round`` and
    ``## Rejected in earlier passes`` ledgers. ``dispositions`` maps each
    seeded id in the iterate-only ``## Dispositions this round`` section to
    ``{"disposition", "agreement", "applied"}``, lower-cased, with
    ``applied`` ``—`` when unstated; it is empty outside an iterate
    re-review. All four are read under the same fence mask as the findings,
    so a quoted ledger sample is not one.
    """

    issue_number: int
    iteration: int
    path: str
    findings: list[ReviewFinding]
    # Well-formed `### <id> — <title>` headings that parsed outside every tier
    # section. They are NOT findings — they have no severity, so there is
    # nothing to disposition — but they are the one failure step 7(0) exists
    # to catch, and until they were surfaced the gate compared this parser's
    # output against this parser's output and could never fire. Defaulted so
    # every existing constructor keeps working.
    orphaned_ids: list[str] = field(default_factory=list)
    # Which round of review `iteration` this document is. Round 1 is
    # `review-<N>/round-1.md`; each re-review writes `round-<k>.md` beside it
    # rather than rewriting the last one, so the round is a fact about the
    # FILE and is read from its name, never from the pass line inside it.
    round: int = 1
    # Ids listed in the document's `## Pending confirmation` ledger: gated
    # removals that lacked a pin or corroboration, and escalations, each
    # waiting for the batched user confirmation at the end of an iterate run.
    # A run cannot report clean while any remain — see `may_report_clean`.
    pending_confirmation: list[str] = field(default_factory=list)
    # The kind each pending entry records — the word after its id — keyed by
    # id; a `close` is a removal.
    pending_kinds: dict[str, str] = field(default_factory=dict)
    # Ids in the round's `## Closed this round` ledger. Per round, not
    # cumulative, so this is exactly what the round closed.
    closed: list[str] = field(default_factory=list)
    # Ids in the cumulative `## Rejected in earlier passes` ledger.
    rejected: list[str] = field(default_factory=list)
    dispositions: dict[str, dict[str, str]] = field(default_factory=dict)

    def format(self) -> str:
        """Render the review document as a human-readable feedback block.

        The header carries the document's actual path (``self.path``), the
        issue number, and iteration so the agent can re-read the document.
        The path is emitted verbatim rather than reconstructed, so a paths-mode
        ``<slug>/review-<#>/round-<k>.md`` document renders correctly (in the
        issue-keyed case ``self.path`` already equals that reconstruction).
        Findings are emitted blocking first, then advisory, then
        incidental — the order in which a consumer spends attention,
        since only the first gates and only the last is a deferral. Each
        is numbered with its id, severity, reference, title, basis,
        escalation, issue, and pre-selected remediation block.
        """
        lines = self._header(f"Findings ({len(self.findings)}):")
        for index, finding in enumerate(_by_severity(self.findings), start=1):
            lines.extend(render_finding(index, finding))
        return "\n".join(lines)

    def disclose(self) -> str:
        """Render the document for injection, with every finding body elided.

        The elided view an endpoint injects in place of the full bodies,
        with `enumeration` as its fallback past the return limit. The header is `format`'s, so the
        provenance lines a consumer reads are unchanged; the body is
        `render_outline` over the document on disk rather than a re-render of
        parsed fields.

        Two things follow, and the second is the reason to prefer this over
        `format` regardless of size. The **enumeration stays inline** — every
        id, severity, reference and title is present, so nothing can be lost
        to the disclosure. And the block stops being **lossy**: role
        attribution, untruncated titles, `Tests to add`, the ledgers and the
        cross-cutting sections arrive verbatim, where `format` drops all of
        them and leaves a consumer to read them back off disk before it
        rewrites the document over them.

        Only each finding's issue text and remediation checklist are held
        back, behind a per-finding marker naming `sdlc_review_findings`.
        """
        header = self._header(
            f"Findings ({len(self.findings)}): every finding's heading, "
            "reference and touched commit are below, in the document's own "
            "structure. Each body is elided behind a marker — fetch the ones "
            "you act on with `sdlc_review_findings`, and do not act on a "
            "finding whose body you have not read."
        )
        try:
            return "\n".join(header) + "\n" + render_outline(self.path)
        except OSError as exc:
            # The document was parsed from disk, so it existed a moment ago;
            # if it does not now, the outline cannot be built. Fall back to
            # the full rendering rather than failing the call — but SAY so,
            # because the fallback is the lossy one and a consumer that
            # believes it holds the ledgers when it does not will rewrite the
            # document over them.
            return "\n".join(
                header
                + [
                    f"NOTE: {self.path} could not be re-read ({exc.strerror}), "
                    "so the full rendering follows instead of the document "
                    "outline. It does NOT carry role attribution, the "
                    "ledgers or the cross-cutting sections — read them off "
                    "disk before rewriting the document.",
                ]
            ) + "\n" + self.format()

    def enumeration(self) -> str:
        """Render the document's findings as one line each, for a return `disclose` would overflow.

        `sdlc_implement` injects this in place of the outline when the skill
        and the outline together would pass the 50,000 characters past which
        a client saves a result to a file. Every id stays inline, with its
        severity, reference and touched commit — `_render_enumeration`'s
        lines with the touched commit as the last column — followed by the
        ledgers' ids; titles and bodies are fetched with
        `sdlc_review_findings`.
        """
        lines = self._header(
            f"Findings ({len(self.findings)}): the document's outline would not fit "
            "this return, so each finding is listed on one tab-separated line: id, "
            "severity, reference, touched commit. Read titles with "
            "`sdlc_review_findings(<Path>, [])` and bodies with "
            "`sdlc_review_findings(<Path>, [<ids>])`, and do not act on a finding "
            "whose body you have not read."
        )
        lines += _render_enumeration(
            self.findings,
            self.orphaned_ids,
            last=lambda f: f.touched_commit or "none",
        )
        for label, ids in (
            ("Closed this round", self.closed),
            ("Rejected in earlier passes", self.rejected),
            ("Pending confirmation", self.pending_confirmation),
        ):
            lines.append(f"{label}: {', '.join(ids) or 'none'}")
        return "\n".join(lines)

    def _header(self, findings_line: str) -> list[str]:
        """Return the provenance lines every rendering opens with, then ``findings_line``.

        Shared by `format`, `disclose` and `enumeration`, so a provenance
        field is added once and the three renderings cannot drift apart.
        """
        lines = [f"Review document: {self.path}"]
        if self.issue_number:
            lines.append(f"Issue: #{self.issue_number}")
        lines += [
            f"Iteration: {self.iteration}",
            f"Round: {self.round}",
            f"Path: {self.path}",
            findings_line,
        ]
        return lines


@dataclass(frozen=True)
class Repo:
    """The repository ``gh`` commands address, as `resolve_repo` resolved it.

    ``repo_flag`` is the ``--repo`` value when the current checkout is a fork
    and issues or PRs belong to the upstream, and ``None`` when the current
    repo applies and no flag is needed.
    """

    owner: str
    name: str
    repo_flag: str | None


_GRAPHQL_REVIEW_THREADS = (
    "query($owner: String!, $repo: String!, $pr: Int!) "
    "{ repository(owner: $owner, name: $repo) { pullRequest(number: $pr) "
    "{ reviewThreads(first: 100) { nodes { isResolved comments(first: 1) "
    "{ nodes { body path line author { login } } } } } } } }"
)

_GRAPHQL_CLOSING_ISSUES = (
    "query($owner: String!, $repo: String!, $pr: Int!) "
    "{ repository(owner: $owner, name: $repo) { pullRequest(number: $pr) "
    "{ closingIssuesReferences(first: 10) { nodes { number } } } } }"
)

# Closing keywords GitHub honors in a PR body: close/closes/closed,
# fix/fixes/fixed, resolve/resolves/resolved — each followed by `#<number>`.
_CLOSING_KEYWORD = re.compile(
    r"\b(?:close[sd]?|fix(?:es|ed)?|resolve[sd]?)\s+#(\d+)",
    re.IGNORECASE,
)


def _run_gh(args: list[str], allow_failure: bool = False) -> str | None:
    """Invoke ``gh`` and return stdout.

    Raises ``GhUnavailable`` when the binary is missing or the command exits
    non-zero (unless ``allow_failure`` is set, in which case the function
    returns ``None`` on non-zero exits).
    """
    try:
        result = subprocess.run(
            ["gh", *args],
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError as exc:
        raise GhUnavailable("gh executable not found on PATH") from exc
    if result.returncode != 0:
        if allow_failure:
            return None
        stderr = result.stderr.strip() or f"exit code {result.returncode}"
        raise GhUnavailable(f"gh {' '.join(args)} failed: {stderr}")
    return result.stdout


def resolve_repo() -> Repo:
    """Resolve the target repository for ``gh`` commands.

    Returns a ``Repo`` whose ``repo_flag`` is the ``--repo`` value
    (``"<owner>/<name>"``) when the current repo is a fork — so that issues
    and PRs are addressed against the upstream — and ``None`` otherwise (the
    current repo applies and no ``--repo`` flag is needed).

    Raises ``GhUnavailable`` when ``gh`` is missing, unauthenticated, or
    returns an unexpected error.
    """
    out = _run_gh(["repo", "view", "--json", "owner,name,isFork,parent"])
    try:
        data = json.loads(out)
        if data.get("isFork"):
            parent = data["parent"]
            owner = parent["owner"]["login"]
            name = parent["name"]
            return Repo(owner=owner, name=name, repo_flag=f"{owner}/{name}")
        return Repo(
            owner=data["owner"]["login"], name=data["name"], repo_flag=None
        )
    except (json.JSONDecodeError, KeyError, TypeError) as exc:
        raise GhUnavailable(f"gh repo view returned unexpected output: {exc}") from exc


def _with_repo(args: list[str], repo_flag: str | None) -> list[str]:
    if repo_flag is None:
        return args
    return [*args, "--repo", repo_flag]


# A PR URL passed as the ``--review`` argument: it MUST look like a GitHub PR
# URL (``…github.com/<owner>/<repo>/pull/<n>``) so a numeric string is never
# silently coerced into a local-iteration selector.
_PR_URL = re.compile(
    r"github\.com/(?P<owner>[^/]+)/(?P<repo>[^/]+)/pull/(?P<number>\d+)",
    re.IGNORECASE,
)

# Finding heading in a local review document, e.g.
# ``### B1 — Title here **(BLOCKING)** — aie (3/10 …)`` or
# ``### A1 — Title here — aie (4/10 …)``. The ``**(BLOCKING)**`` marker is
# optional; the tier section the heading sits under is authoritative for
# severity, with the marker as a secondary signal.
#
# There is deliberately NO ``**(INCIDENTAL)**`` peer. The marker override is
# **monotone toward blocking**: it can only promote a finding INTO the
# termination predicate, never out of it, so a stale or misplaced marker costs
# a wasted pass, which the next round recovers. A marker that demoted would
# break that property — a stale one left on a Tier 1 heading would drop a
# blocking finding out of the predicate and the chain would terminate with the
# defect unaddressed and no trace. Tier 3 membership is by section alone.
_FINDING_HEADING = re.compile(
    r"^###\s+(?P<id>\S+)\s+—\s+(?P<rest>.*)$",
)
_BLOCKING_MARKER = "**(BLOCKING)**"
_TIER_BLOCKING = re.compile(r"^##\s+Tier\s+1\b.*Blocking", re.IGNORECASE)
_TIER_ADVISORY = re.compile(r"^##\s+Tier\s+2\b.*Advisory", re.IGNORECASE)
_TIER_INCIDENTAL = re.compile(r"^##\s+Tier\s+3\b.*Incidental", re.IGNORECASE)

# The ledger sections the parser collects ids from: the iterate-mode ledger of
# removals and escalations awaiting the batched user confirmation, the round's
# closures, and the cumulative rejections. One entry in any of them is a list
# item opening with a backticked id; what follows the next em dash is the
# entry's kind in the pending ledger.
_PENDING_SECTION = re.compile(r"^##\s+Pending confirmation\b", re.IGNORECASE)
_CLOSED_SECTION = re.compile(r"^##\s+Closed this round\b", re.IGNORECASE)
_REJECTED_SECTION = re.compile(r"^##\s+Rejected in earlier passes\b", re.IGNORECASE)
_DISPOSITIONS_SECTION = re.compile(r"^##\s+Dispositions this round\b", re.IGNORECASE)
_LEDGER_ENTRY = re.compile(r"^\s*[-*]\s+`(?P<id>[^`\s]+)`(?:\s*—\s*(?P<rest>.*))?")

# Fenced code blocks inside a finding's prose hold Markdown samples, and this
# project's own documents quote review structure: `style-guides/markdown.md`
# carries `### Do` / `### Don't` and `review-template.md` carries `### B1 — …`.
# A line-oriented scan with no fence awareness reads those as document
# structure — aborting the parse on the unparsed-heading guard, or admitting a
# quoted heading as a phantom finding that the in-place re-review then writes
# back as real.
#
# Two rules govern this module, and they are stated here rather than at each
# call site because the defect they prevent has now been introduced three
# times, each time by a fix that enumerated the scanners it knew about:
#
#   1. EVERY scanner over review-document text matches structure only on lines
#      where `in_fence` is False. There are four — `_extract_field`,
#      `_extract_issue`, `_extract_remediation` and `parse_review_document` —
#      plus `_composition_line` over the header, which `parse_composition_models`
#      and `parse_reviewers_per_role` share. A scanner added without the mask
#      reads a quoted sample as document structure.
#   2. EVERY generator that embeds text this package did not write — a GitHub
#      comment body, say — fences it. A generator that does not can manufacture
#      a document the parser cannot read, which is worse than a parser that
#      cannot read one, because the file is on disk before the failure.
_FENCE = re.compile(r"^(?P<marker>`{3,}|~{3,})(?P<info>.*)$")


def _fence_scan(lines: list[str]) -> tuple[list[bool], int | None]:
    """Return the per-line fence mask and the line number of an open fence.

    The mask reports, per line, whether it lies inside a fenced code block.
    The fence delimiters themselves report ``True``, so a caller that skips
    structural matching on an inside line never mistakes a delimiter for
    content either. Follows CommonMark on closing: a fence ends only on a run
    of the SAME character at least as long as the opener and carrying no info
    string, so a ``~~~`` line inside a backtick fence does not close it.

    The second element is the 1-based line number of a fence still open at end
    of input, or ``None`` when every fence closed. An unbalanced opener marks
    the whole remainder of the document as fenced, which silently swallows
    every finding below it — the same "deleted with no disposition and no
    trace" failure the unparsed-heading guard exists to prevent, so the
    document-level caller raises on it rather than returning a short
    enumeration.
    """
    inside: list[bool] = []
    opener: str | None = None
    opened_at: int | None = None
    for number, line in enumerate(lines, start=1):
        match = _FENCE.match(line.lstrip())
        if opener is None:
            opener = match.group("marker") if match is not None else None
            opened_at = number if match is not None else None
            inside.append(match is not None)
            continue
        inside.append(True)
        if (
            match is not None
            and match.group("marker")[0] == opener[0]
            and len(match.group("marker")) >= len(opener)
            and not match.group("info").strip()
        ):
            opener = None
            opened_at = None
    return inside, opened_at


def _fenced(lines: list[str]) -> list[bool]:
    """Return, per line, whether it lies inside a fenced code block.

    The mask half of `_fence_scan`, for the body-level scanners. They operate
    on a slice of a document `parse_review_document` has already checked for
    balance, so the unclosed-opener half has nothing to report to them.
    """
    return _fence_scan(lines)[0]


def reviews_dir(issue_number: int) -> Path:
    """Return the review-document directory for ``issue_number``.

    Mirrors the cwd-relative convention `sdlc_review` writes to:
    ``.sdlc/reviews/issue-#<N>``.
    """
    return dispatch_record.REVIEWS_ROOT / f"issue-#{issue_number}"


MIGRATE_COMMAND = "uv run python -m sdlc.migrate"

# One spelling per number: no leading zero and no round 0, so two names can
# never claim the same review or round.
_REVIEW_DIR = re.compile(r"review-([1-9]\d*)")
_ROUND_NAME = re.compile(r"round-([1-9]\d*)\.md")
# A flat round artifact: round 1 has only the unnumbered spelling, and
# neither the review number nor a later round's has a leading zero.
_FLAT_ROUND = re.compile(r"review-([1-9]\d*)(?:\.([2-9]|[1-9]\d+))?(\.meta\.json|\.md)")


class FlatLayout(ValueError):
    """A target directory still holds reviews in the flat layout.

    Every artifact of review ``<N>`` lives under ``review-<N>/``; a directory
    holding a flat ``review-<N>.md`` predates that layout and is read by
    nothing until it is migrated. ``paths`` are the flat round documents found.
    """

    def __init__(self, directory: Path, paths: list[Path]) -> None:
        names = ", ".join(path.name for path in paths[:5])
        more = f" and {len(paths) - 5} more" if len(paths) > 5 else ""
        super().__init__(
            f"{directory} holds reviews in the flat layout ({names}{more}); "
            f"every review now lives in its own review-<#>/ directory. Run "
            f"`{MIGRATE_COMMAND}` from the repository top to migrate them."
        )
        self.directory = directory
        self.paths = paths


def flat_round(name: str) -> tuple[int, int, str] | None:
    """Return the review, round and suffix of a flat-layout round file ``name``, or ``None``.

    ``review-<N>.md`` is round 1 of review ``<N>`` and ``review-<N>.<k>.md`` its
    round ``<k>``, each with its ``.meta.json`` beside it; the suffix is
    ``.md`` or ``.meta.json``. Only the unnumbered spelling is round 1, and a
    review or round number has no leading zero and no review is numbered 0,
    so ``review-<N>.1.md``, ``review-<N>.02.md``, ``review-04.md`` and
    ``review-0.md`` are not round files.
    """
    match = _FLAT_ROUND.fullmatch(name)
    if match is None:
        return None
    return int(match.group(1)), int(match.group(2) or 1), match.group(3)


def flat_reviews(directory: Path) -> list[Path]:
    """Return the flat-layout round documents (``review-<N>[.<k>].md``) in ``directory``.

    These are exactly the round documents the migration moves, so a directory
    the migration has cleared holds none.
    """
    if not Path(directory).is_dir():
        return []
    return sorted(
        path for path in Path(directory).iterdir()
        if path.is_file() and (flat := flat_round(path.name)) is not None and flat[2] == ".md"
    )


def require_nested(directory: Path | None) -> None:
    """Raise `FlatLayout` when ``directory`` still holds a flat-layout review."""
    if directory is None:
        return
    flat = flat_reviews(directory)
    if flat:
        raise FlatLayout(Path(directory), flat)


def review_dir(directory: Path, iteration: int) -> Path:
    """Return the directory holding every artifact of review ``iteration``."""
    return Path(directory) / f"review-{iteration}"


def iterations(
    issue_number: int, directory: Path | None = None
) -> list[int]:
    """Return the sorted review numbers present in the target directory.

    A review is a ``review-<N>/`` directory holding ``round-1.md``. When
    ``directory`` is given, that explicit directory is scanned; otherwise the
    issue-keyed ``reviews_dir`` applies. A ``review-<N>/`` whose round 1 was
    never written — an interrupted round that created the directory, or one
    holding only a dispatch record — is not a review and consumes no number.
    Returns an empty list when the directory is absent or holds none.
    """
    if directory is None:
        directory = reviews_dir(issue_number)
    if not directory.is_dir():
        return []
    found = []
    for path in directory.iterdir():
        match = _REVIEW_DIR.fullmatch(path.name)
        if match and (path / "round-1.md").is_file():
            found.append(int(match.group(1)))
    return sorted(found)


def iteration_of(path: str | Path) -> int | None:
    """Return the review a round document belongs to, or ``None``.

    ``review-<N>/round-<k>.md`` belongs to review ``<N>``; any other path is
    not a review round document.
    """
    path = Path(path)
    review = _REVIEW_DIR.fullmatch(path.parent.name)
    if review is None or _ROUND_NAME.fullmatch(path.name) is None:
        return None
    return int(review.group(1))


def _latest_iteration(
    issue_number: int, directory: Path | None = None
) -> int | None:
    """Return the highest review number under the target directory, or ``None``."""
    found = iterations(issue_number, directory)
    return found[-1] if found else None


def _next_iteration(
    issue_number: int, directory: Path | None = None
) -> int:
    """Return the next iteration to write (``max + 1``).

    When ``directory`` is given, the next unused iteration is computed over that
    explicit directory (the slug-aware paths-mode and PR-mode location the
    server supplies); when ``None``, behavior is keyed on the issue-keyed
    ``reviews_dir(issue_number)`` location.
    """
    found = iterations(issue_number, directory)
    return (found[-1] if found else 0) + 1


def _round_of(path: str | Path) -> int:
    """Return the round a review document's filename names, defaulting to 1."""
    match = _ROUND_NAME.fullmatch(Path(path).name)
    return int(match.group(1)) if match else 1


def metadata_path(document: str | Path) -> str:
    """Return the reviewed-state metadata path that sits beside a round ``document``.

    ``review-<N>/round-<k>.md`` records its state in
    ``review-<N>/round-<k>.meta.json``.
    """
    return f"{str(document).removesuffix('.md')}.meta.json"


def read_metadata(path: str | Path) -> dict:
    """Return the reviewed-state metadata at ``path`` (see `metadata_path`).

    Empty when the file is absent, unreadable, not JSON or not an object.
    """
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_metadata(path: str | Path, metadata: dict) -> None:
    """Write the reviewed-state metadata at ``path`` atomically, the counterpart of `read_metadata`."""
    dispatch_record.write_json(Path(path), metadata, prefix=".meta.")


def round_path(directory: Path, iteration: int, round: int) -> Path:
    """Return the document path for ``round`` of review ``iteration``.

    Every round of review ``<N>`` is ``review-<N>/round-<k>.md``, round 1
    included.
    """
    if round < 1:
        raise ValueError(f"review round must be 1 or greater, got {round}")
    return review_dir(directory, iteration) / f"round-{round}.md"


def rounds(directory: Path, iteration: int) -> list[int]:
    """Return the sorted rounds present on disk for review ``iteration``.

    A round is a ``round-<k>.md`` in ``review-<N>/``. ``round-0.md`` and a
    zero-padded name such as ``round-02.md`` are not rounds: each round has
    exactly one name, so two files can never both claim it.
    """
    folder = review_dir(directory, iteration)
    if not folder.is_dir():
        return []
    found: list[int] = []
    for path in folder.iterdir():
        match = _ROUND_NAME.fullmatch(path.name)
        if match and path.is_file():
            found.append(int(match.group(1)))
    return sorted(found)


def latest_round(directory: Path, iteration: int) -> int | None:
    """Return the highest round on disk for review ``iteration``, or ``None``."""
    found = rounds(directory, iteration)
    return found[-1] if found else None


def _extract_field(block: str, label: str) -> str | None:
    """Return the inline value of a ``**Label:** value`` line in ``block``.

    Fence-aware, per rule 1 above. This supplies both ``Reference`` and
    ``Touched commit``, and a finding whose prose quotes a template sample
    carries those very labels inside a fence — so an unmasked leftmost search
    reads the sample rather than the finding. Both values are written back into
    the seeded set a re-review rewrites the document from, so a fabricated
    reference becomes the document's own citation on the next pass and a
    fabricated sha drives `git commit --fixup` through the fixup mapping.
    """
    pattern = re.compile(rf"^\*\*{re.escape(label)}:\*\*\s*(?P<value>.*)$")
    lines = block.splitlines()
    for line, in_fence in zip(lines, _fenced(lines)):
        if in_fence:
            continue
        match = pattern.match(line)
        if match is not None:
            return match.group("value").strip()
    return None


def _parse_finding_block(
    finding_id: str,
    rest: str,
    body: str,
    severity: _Severity,
) -> ReviewFinding:
    """Build a ``ReviewFinding`` from one finding heading and its body text.

    ``rest`` is the heading text after the id; ``body`` is everything between
    this heading and the next heading / tier boundary.
    """
    title = rest
    if _BLOCKING_MARKER in title:
        # A blocking heading reads `<title> **(BLOCKING)** — <attribution>`, so
        # splitting on the marker has already dropped the attribution. Splitting
        # again on ` — ` would eat the title itself wherever it contains one.
        title, attribution = title.split(_BLOCKING_MARKER, 1)
        attribution = attribution.strip().removeprefix("—")
    else:
        # An advisory or incidental heading reads `<title> — <attribution>`;
        # neither carries a marker, so both take this path. Split on the LAST
        # separator so only the attribution goes: titles legitimately contain
        # ` — `, and a leftmost split silently truncates them, which then gets
        # written back to the document on the next in-place re-review.
        title, _, attribution = title.rpartition(" — ") if " — " in title else (title, "", "")
    title = title.strip()

    reference = _extract_field(body, "Reference") or ""
    touched_commit = _extract_field(body, "Touched commit")
    basis, basis_evidence = _parse_basis(_extract_field(body, "Basis"))
    escalated = _extract_field(body, "Escalated")
    confirmed_by_user = _extract_field(body, "Confirmed by user")
    origin = _extract_field(body, "Origin")
    subsystem = _parse_subsystem(_extract_field(body, "Subsystem"))
    nature = parse_nature(_extract_field(body, "Nature"))
    anchor, anchor_commit = _parse_anchor(_extract_field(body, "Anchor"))
    residue_of = parse_residue_of(_extract_field(body, "Residue of"))

    # The issue text is the labelled `**Issue:**` paragraph for blocking
    # findings; advisory findings carry a bare paragraph between the Reference
    # line and the first remediation checkbox instead.
    issue = _extract_issue(body)
    remediation = _extract_remediation(body)

    return ReviewFinding(
        id=finding_id,
        title=title,
        severity=severity,
        reference=reference,
        issue=issue,
        remediation=remediation,
        touched_commit=touched_commit,
        basis=basis,
        basis_evidence=basis_evidence,
        escalated=escalated or None,
        confirmed_by_user=confirmed_by_user or None,
        origin=origin or None,
        subsystem=subsystem,
        nature=nature,
        anchor=anchor,
        anchor_commit=anchor_commit,
        roles=_parse_roles(attribution),
        residue_of=residue_of,
    )


_FINDING_ID = re.compile(r"\b[BAI]\d+\b")


def parse_residue_of(value: str | None) -> tuple[str, ...]:
    """Return the finding ids a ``**Residue of:**`` value names, in order, once each."""
    if not value:
        return ()
    return tuple(dict.fromkeys(_FINDING_ID.findall(value)))


_PARENTHESISED = re.compile(r"\([^()]*\)")
_ROLE_STEM = re.compile(r"[A-Za-z0-9][\w.-]*")


def _parse_roles(attribution: str) -> tuple[str, ...]:
    """Return the role stems a finding heading's attribution names, in order.

    The attribution reads `<role> (<agreement>), <role> (<agreement>)`; the
    parenthesised agreement may itself hold commas, so it is removed before
    the list is split. An attribution with any non-empty segment that is not
    a stem is unreadable and returns ``()``: a partly read attribution would
    drop a role, and seeded routing sends an unreadable one to every
    reviewer rather than to too few.
    """
    text = attribution
    while (stripped := _PARENTHESISED.sub("", text)) != text:
        text = stripped
    stems = [stem for part in text.split(",") if (stem := part.strip().strip("`"))]
    if not all(_ROLE_STEM.fullmatch(stem) for stem in stems):
        return ()
    return tuple(dict.fromkeys(stems))


def _parse_subsystem(value: str | None) -> str | None:
    """Return the subsystem name a ``**Subsystem:**`` value carries.

    Backticks are dropped, and the reserved word alone or followed by a
    parenthetical reason — ``unresolved (<why>)`` — reads as
    `guides.RESERVED_SUBSYSTEM`; any other name, ``unresolved-legacy``
    included, reads as written.
    """
    if not value:
        return None
    name = value.strip().strip("`").strip()
    if guides.RESERVED_SUBSYSTEM_VALUE.fullmatch(name):
        return guides.RESERVED_SUBSYSTEM
    return name or None


def _parse_anchor(value: str | None) -> tuple[str | None, str | None]:
    """Return ``(node id, graph commit)`` from an ``**Anchor:** `<node>` @ `<sha>``` value."""
    if not value or " @ " not in value:
        return None, None
    node, _, commit = value.rpartition(" @ ")
    node = node.strip().strip("`")
    words = commit.strip().split()
    commit = words[0].strip("`") if words else ""
    if not node or not commit:
        return None, None
    return node, commit


# The kind ends at a boundary that is neither a hyphen nor a word character,
# so `rule-based approach` and `rule_x` are not read as `rule`; an underscore
# is allowed only as closing emphasis, so `_rule_` is.
_BASIS_VALUE = re.compile(
    r"^[`*_]*(?P<kind>[A-Za-z]+)(?![A-Za-z0-9-]|_[A-Za-z0-9])[`*_]*\s*[:—–-]*\s*(?P<rest>.*)$"
)


def _parse_basis(value: str | None) -> tuple[_Basis, str]:
    """Split a ``**Basis:**`` value into its kind and its evidence.

    The kind is the first word, matched case-insensitively and with any
    backticks dropped, so ``defect — `tests/x.py::test_y``` and
    ```defect`: …`` both read as ``defect``. A missing value is
    ``unrecorded`` with no evidence. A value whose first word is not one of
    `BASES` is ALSO ``unrecorded``, but keeps the whole value as evidence: a
    basis the consolidator cannot classify is not a valid basis, and turning
    it into one silently would hide exactly what escalation exists to show.
    """
    if not value:
        return "unrecorded", ""
    match = _BASIS_VALUE.match(value)
    if match is None or match.group("kind").lower() not in BASES:
        return "unrecorded", value.strip()
    kind: _Basis = match.group("kind").lower()  # type: ignore[assignment]
    return kind, match.group("rest").strip()


def _extract_issue(body: str) -> str:
    """Return the finding's issue text.

    Prefers an explicit ``**Issue:**`` paragraph; falls back to the bare
    paragraph between the ``**Reference:**`` line and the first remediation
    checkbox (the advisory shape in the review template).
    """
    lines = body.splitlines()
    fenced = _fenced(lines)
    labelled: list[str] = []
    capturing = False
    for line, in_fence in zip(lines, fenced):
        if not in_fence and line.startswith("**Issue:**"):
            capturing = True
            labelled.append(line[len("**Issue:**"):].strip())
            continue
        if capturing:
            if not in_fence and (
                line.startswith(_FIELD_LABELS) or line.lstrip().startswith("- [")
            ):
                break
            # A fenced line is code: keep its indentation, and let no `**bold**`
            # or `- [x]` line in the sample terminate the paragraph.
            labelled.append(line.rstrip() if in_fence else line.strip())
    if any(labelled):
        return "\n".join(labelled).strip()

    # Advisory shape: text after the Reference line, before the first checkbox.
    bare: list[str] = []
    seen_reference = False
    for line, in_fence in zip(lines, fenced):
        if not in_fence and line.startswith("**Reference:**"):
            seen_reference = True
            continue
        if not seen_reference:
            continue
        if not in_fence:
            if line.lstrip().startswith("- ["):
                break
            if line.startswith(_PRECURSOR_LABELS) and not any(bare):
                # A single-line field between the Reference and the paragraph
                # precedes the text rather than ending it.
                continue
            if line.startswith(_FIELD_LABELS):
                break
        bare.append(line.rstrip() if in_fence else line.strip())
    return "\n".join(bare).strip()


def _extract_remediation(body: str) -> str:
    """Return the remediation checklist block verbatim.

    Captures the contiguous run of ``- [ ]`` / ``- [x]`` checkbox lines
    (and their continuations), preserving the pre-selected option, any
    alternatives, and the ``Other:`` slot.

    Terminates on ``_FIELD_LABELS``, exactly as :func:`_extract_issue` does,
    and for the reason recorded above that tuple. An earlier form here broke
    on ANY line opening ``**``, which cannot tell a label from a bolded
    continuation between two options — a consolidator writing
    ``**Note that this changes behaviour.**`` between them silently dropped
    every option below it, the ``Other:`` slot included. That slot is required
    on every finding, the fetch that serves this block is mandatory, and
    ``render_outline`` elides the body, so the alternatives existed only on a
    path no consumer is permitted to take.
    """
    lines = body.splitlines()
    captured: list[str] = []
    capturing = False
    for line, in_fence in zip(lines, _fenced(lines)):
        stripped = line.lstrip()
        if not in_fence and stripped.startswith("- ["):
            capturing = True
            captured.append(line.rstrip())
            continue
        if capturing:
            if in_fence:
                # A fenced sample inside a checkbox continuation: keep it
                # verbatim, blank lines included, and let nothing in it
                # terminate the checklist.
                captured.append(line.rstrip())
                continue
            if not stripped:
                continue
            if (
                stripped.startswith(_FIELD_LABELS)
                or stripped.startswith("###")
                or stripped.startswith("---")
            ):
                break
            # A continuation line of the current checkbox item.
            captured.append(line.rstrip())
    return "\n".join(captured).strip()


# Everything between the literal `role(s)` and the first `(` or end of line.
# An earlier form required the backticked run to be followed by `(` or `.`,
# which the template's own elided shape — ``role(s) `<a>`, `<b>`, … (…)`` —
# does not satisfy, so the line the writing agent is told to copy exactly
# parsed as no roles at all and the re-review fell back to general-purpose
# without saying so.
_COMPOSITION_ROLES = re.compile(r"role\(s\)\s+(?P<roles>[^(\n]*)")
# A backticked role stem, followed in an iterate round by the model its
# reviewers ran on, unbackticked so the stems read the same either way:
# ``role(s) `general-purpose` on sonnet, `python` on sonnet (…)``.
_COMPOSITION_STEM = re.compile(rf"`(?P<role>[^`]+)`(?:\s+on\s+(?P<model>{MODEL_NAME}))?")


def parse_composition_models(path: str | Path) -> dict[str, str | None]:
    """Return each role on a review document's Composition line, in order, with its reviewers' model.

    The header records the composition a round ran under, e.g. ``Composition: 5
    reviewer(s) per role across role(s) `aie` (5 × 1 = 5 …)``. A re-review that
    does not inherit these roles dispatches the wrong lens entirely: every
    seeded finding whose originating role is absent carries unexamined,
    forever, while each pass still reports progress. The keys, in order, are
    the roles to inherit.

    The line is identified by carrying both the literal ``Composition`` and the
    literal ``role(s)``, outside any code fence, and the FIRST such line
    decides — see rule 1 above. Every backticked role stem on it is a key:
    mapped to the model written after it as ``on <model>`` (``inherit``
    included), ``None`` when none is — a document written outside iterate
    mode, or before models were recorded. An unfilled template's ``<role>``
    placeholders are not roles.

    Returns ``{}`` when no such line is present or when it names no
    backticked stem, which a caller treats as "nothing to inherit" rather
    than as an error — an older document may predate the line. That empty
    result is what raises the endpoint's coverage warning, so it is the
    reportable outcome for a malformed header, not a reason to keep scanning.
    """
    line = _composition_line(Path(path).read_text().splitlines())
    match = _COMPOSITION_ROLES.search(line) if line is not None else None
    if match is None:
        return {}
    models: dict[str, str | None] = {}
    for m in _COMPOSITION_STEM.finditer(match.group("roles")):
        stem = m.group("role").strip()
        # An unfilled template still has its `<role-a>` placeholders. Treat
        # those as nothing to inherit rather than dispatching a role by that
        # name, which no `guide-map.role` entry could ever match.
        if stem and not (stem.startswith("<") and stem.endswith(">")):
            models.setdefault(stem, m.group("model"))
    return models


def parse_review_document(
    path: str | Path, issue_number: int, iteration: int, *, sealed: bool = True
) -> ReviewFindings:
    """Parse a local review markdown document into a ``ReviewFindings``.

    ``sealed`` (the default) refuses a phased round whose header carries no
    finalized token, with `dispatch_record.UnsealedRound` (a ``ValueError``);
    pass ``sealed=False`` to read a document without consuming it. A
    document no live dispatch record names, and whose metadata records no
    round token, parses as it did before rounds were phased.

    Splits the document on its severity-tier sections (``## Tier 1 — Blocking``
    / ``## Tier 2 — Advisory`` / ``## Tier 3 — Incidental``) and on the
    per-finding ``### <ID> — <title>`` headings, extracting each finding's
    reference, issue, remediation block, and touched commit. Severity comes
    from the enclosing tier section, with the ``**(BLOCKING)**`` heading marker
    as a corroborating signal.

    A document carrying only the first two tiers parses exactly as it did
    before the third existed: ``_TIER_INCIDENTAL`` simply never matches, so no
    migration is required of a chain already in flight.

    Each finding's ``**Basis:**`` and ``**Escalated:**`` lines are read the
    same way; a finding without a basis line — every finding of a document
    written before the field, or of a PR-URL conversion — parses as
    ``basis: unrecorded`` with its severity unchanged. The ids listed under a
    ``## Pending confirmation`` section are collected into
    ``pending_confirmation`` (with each entry's kind in ``pending_kinds``),
    and those under ``## Closed this round`` and ``## Rejected in earlier
    passes`` into ``closed`` and ``rejected``.
    """
    if sealed:
        dispatch_record.check_sealed(path, read_metadata(metadata_path(path)))
    text = Path(path).read_text()
    lines = text.splitlines()
    fence_mask, unclosed_at = _fence_scan(lines)
    if unclosed_at is not None:
        # An opener still open at EOF marks every later line as fenced, so each
        # remaining finding is appended to the current finding's body and
        # vanishes — the same silent deletion the unparsed-heading guard below
        # raises on, and worse, because `sdlc_review_register`'s enumeration of
        # the parsed set is authoritative and step 10 rewrites the document
        # from it.
        raise ValueError(
            f"{path}: unclosed code fence opened at line {unclosed_at}: "
            f"{lines[unclosed_at - 1]!r}. Every finding below it would be "
            "swallowed into the preceding finding's body."
        )

    findings: list[ReviewFinding] = []
    current_severity: _Severity | None = None
    pending: tuple[str, str, _Severity] | None = None
    body_lines: list[str] = []
    # A tier heading is a section, not a label: a document carrying two of the
    # same one has a second, stray section whose findings a READER files under
    # the wrong severity while this parser, which prefers the `**(BLOCKING)**`
    # marker, reports them correctly. That divergence is invisible to every
    # check that goes through this function — which is every check there is —
    # so it is caught here or not at all.
    seen_tiers: set[_Severity] = set()
    # Id uniqueness is what the retired-id ledger protects and nothing else
    # enforces. `max(retired ∪ open) + 1` is computed by hand by the
    # consolidating agent, one mutation at a time, which is the same
    # reachability class as the three guards below — and a repeat is worse
    # than a stray heading: a reviewer returns one `B1 | close` line, the
    # consolidator removes AN entry, and a real finding leaves with no
    # disposition while earlier rounds cite an ambiguous id.
    seen_ids: dict[str, int] = {}
    orphaned_ids: list[str] = []
    pending_confirmation: list[str] = []
    pending_kinds: dict[str, str] = {}
    closed: list[str] = []
    rejected: list[str] = []
    # Seeded ids by their disposition entry; read in the dispositions section.
    dispositions: dict[str, dict[str, str]] = {}
    dispositions_ids: list[str] = []
    # The ledger the current `## ` section is, if any.
    ledger: list[str] | None = None

    def enter_tier(severity: _Severity, line: str) -> None:
        nonlocal current_severity
        if severity in seen_tiers:
            raise ValueError(
                f"{path}: duplicate tier heading {line.strip()!r}. A second "
                f"heading for the {severity} tier opens a stray section, and "
                "findings under it are read by severity marker here but by "
                "enclosing heading anywhere a human looks. Merge the sections."
            )
        seen_tiers.add(severity)
        current_severity = severity

    def flush() -> None:
        nonlocal pending, body_lines
        if pending is not None:
            finding_id, rest, severity = pending
            findings.append(
                _parse_finding_block(
                    finding_id, rest, "\n".join(body_lines), severity
                )
            )
        pending = None
        body_lines = []

    # Structure is recognized only OUTSIDE fenced code blocks; a fenced line is
    # sample text and is appended to the body verbatim.
    for number, (line, in_fence) in enumerate(zip(lines, fence_mask), 1):
        if not in_fence:
            if _TIER_BLOCKING.match(line):
                flush()
                enter_tier("blocking", line)
                continue
            if _TIER_ADVISORY.match(line):
                flush()
                enter_tier("advisory", line)
                continue
            if _TIER_INCIDENTAL.match(line):
                flush()
                enter_tier("incidental", line)
                continue
            heading = _FINDING_HEADING.match(line)
            if heading is not None and current_severity is not None:
                flush()
                rest = heading.group("rest")
                severity: _Severity = current_severity
                if _BLOCKING_MARKER in rest:
                    severity = "blocking"
                finding_id = heading.group("id")
                if finding_id in seen_ids:
                    # Both line numbers, because raising here makes the whole
                    # document unreadable — `render_outline`, `disclose` and
                    # `render_findings` all go through this function, and
                    # `implement-feedback.md` forbids reading the file whole.
                    # This message is the only view of the defect the agent
                    # that has to repair it will get.
                    raise ValueError(
                        f"{path}: duplicate finding id {finding_id!r} at line "
                        f"{number}, already used at line {seen_ids[finding_id]}. "
                        "Ids are cited by earlier rounds and by "
                        "sdlc_implement --review <#>, and new ids are computed "
                        "as max(retired ∪ open) + 1 over them, so a repeat "
                        "makes one finding unaddressable and lets a single "
                        "disposition remove the wrong one. Renumber the second."
                    )
                seen_ids[finding_id] = number
                pending = (finding_id, rest, severity)
                continue
            if (
                current_severity is None
                and (orphan := _FINDING_HEADING.match(line)) is not None
            ):
                # A well-formed heading below `## Rejected in earlier passes`
                # or `## Pass <k> — cross-cutting decisions`, or above Tier 1.
                # Raising here would refuse a document that legitimately
                # quotes a finding heading in unfenced prose — reviews OF
                # review documents do that routinely — so it is reported
                # rather than refused, and step 7(0) decides.
                orphaned_ids.append(orphan.group("id"))
                continue
            if line.startswith("### ") and current_severity is not None:
                # A finding heading the regex could not parse — an en dash or a
                # hyphen where the em dash belongs, most likely. Silently
                # skipping it drops the finding from the enumeration, and
                # because a re-review writes the next round from that
                # enumeration, the finding is then deleted with no disposition
                # and no trace.
                raise ValueError(
                    f"{path}: unparsed finding heading in a severity tier: "
                    f"{line!r}. A finding heading must read "
                    "'### <id> — <title>' with a spaced em dash."
                )
            if line.startswith("## "):
                # A non-tier section heading (e.g. Cross-cutting decisions)
                # ends the findings region.
                flush()
                current_severity = None
                ledger = (
                    pending_confirmation if _PENDING_SECTION.match(line)
                    else closed if _CLOSED_SECTION.match(line)
                    else rejected if _REJECTED_SECTION.match(line)
                    else dispositions_ids if _DISPOSITIONS_SECTION.match(line)
                    else None
                )
                continue
            if ledger is not None and (entry := _LEDGER_ENTRY.match(line)) is not None:
                ledger.append(entry.group("id"))
                rest = entry.group("rest") or ""
                if ledger is pending_confirmation:
                    pending_kinds[entry.group("id")] = rest.split("—", 1)[0].strip()
                elif ledger is dispositions_ids:
                    dispositions[entry.group("id")] = _parse_disposition(rest)
                continue
        if pending is not None:
            body_lines.append(line)

    flush()
    return ReviewFindings(
        issue_number=issue_number,
        iteration=iteration,
        path=str(path),
        findings=findings,
        orphaned_ids=orphaned_ids,
        round=_round_of(path),
        pending_confirmation=pending_confirmation,
        pending_kinds=pending_kinds,
        closed=closed,
        rejected=rejected,
        dispositions=dispositions,
    )


_REVIEWERS_PER_ROLE = re.compile(r"Composition:\s*`?(?P<n>\d+)`?\s*reviewer")


def parse_reviewers_per_role(path: str | Path) -> int | None:
    """Return the reviewers per role a document's Composition line records.

    The line is selected as ``parse_composition_models`` selects it — the first
    line outside a fence carrying both ``Composition`` and ``role(s)`` — so a
    finding body that quotes a Composition line cannot stand in for a header.
    ``None`` when there is no such line or it does not state a number.
    """
    line = _composition_line(Path(path).read_text().splitlines())
    match = _REVIEWERS_PER_ROLE.search(line) if line is not None else None
    return int(match.group("n")) if match is not None else None


def may_report_clean(
    document: ReviewFindings, *, iterate: bool, advisory_gates: bool = True
) -> bool:
    """Return whether a review round may be reported clean.

    Clean means no gating finding is open AND nothing is waiting for the user.
    Incidental findings never gate.

    An open blocking finding gates. In iterate mode one whose basis does not
    gate (``judgement``, by `basis_may_gate`) is the exception, released only
    when it carries an ``**Escalated:**`` line: removing it from the predicate
    unescalated is the silent demotion the escalation rule forbids, and an
    escalated one is held by the pending ledger instead. An escalated
    ``defect`` (``unconfirmed`` or ``artifact not found``) still gates until
    the review's one repair attempt has failed too: its ``**Escalated:**``
    line then reads ``… after repair …`` and the finding is a **deferral**
    (`is_deferral`). A deferral gates in neither Tier 1 nor Tier 2; it keeps
    its tier, id, basis and evidence, and its ``deferred`` entry in the
    pending ledger holds the round open for the batched confirmation, whose
    answer either restores it to gating (``**Confirmed by user:**``) or
    rejects it. It is not re-tiered to incidental: what is in doubt is the
    evidence, not the finding's relevance to the issue.

    An open advisory gates in iterate mode only, and only when its basis is
    ``defect`` or ``criterion``. Role policy is not visible here, but it does
    not need to be: the Blocking/Advisory split of a ``rule`` finding IS the
    raising role's Blocking policy applied at consolidation, so a Tier 2
    ``rule`` finding is one that policy placed below blocking, and an
    ``unrecorded`` advisory never gated.

    The ``## Pending confirmation`` ledger is the other half. A gated removal
    that had neither a pin (for a ``defect`` close) nor two independently
    dispatched reviewers agreeing is recorded there instead of being applied
    on one reviewer's say-so, and so is every escalation. Each entry is a
    question only the user can answer, so a run cannot report clean until the
    batched confirmation at loop end has emptied it. Precondition: the ledger
    lists every escalation. The skill's step-8 iterate rule guarantees it, and
    the release of an escalated blocking finding relies on it.

    ``advisory_gates`` is False once an iterate run has passed its
    ``advisory-gates-for-rounds`` cap: from then on no advisory gates, and the
    ones still open are reported as remaining debt rather than holding the
    run, except one carrying ``**Confirmed by user:**``, which gates on. It
    has no effect outside iterate mode, where no advisory gates.
    """
    if document.pending_confirmation:
        return False
    return not any(
        finding_gates(finding, iterate=iterate, advisory_gates=advisory_gates)
        for finding in document.findings
    )


def finding_gates(
    finding: ReviewFinding, *, iterate: bool, advisory_gates: bool = True
) -> bool:
    """Return whether one open finding holds a review round open.

    The per-finding half of `may_report_clean`, which documents the rules.
    """
    return gates(
        finding.severity,
        finding.basis,
        escalated=finding.escalated,
        iterate=iterate,
        advisory_gates=advisory_gates,
        confirmed_by_user=finding.confirmed_by_user,
    )


# The `**Escalated:**` reasons that make an iterate `defect` finding a
# deferral: its artifact did not show the defect at HEAD, nor after the one
# repair the review asks the raising reviewer for. It keeps its tier, id and
# evidence, stops gating and waits for the batched user confirmation.
_DEFERRAL_REASONS = ("unconfirmed after repair", "artifact not found after repair")
_DEFERRAL = re.compile(
    r"^[`*_\s]*(?:" + "|".join(re.escape(r) for r in _DEFERRAL_REASONS) + r")\b",
    re.IGNORECASE,
)


def is_deferral(
    escalated: str | bool | None, *, basis: str, confirmed_by_user: str | None = None
) -> bool:
    """Return whether a finding with these facts is a deferral.

    True for a ``defect`` finding whose ``**Escalated:**`` reason opens with
    one of `_DEFERRAL_REASONS` and that carries no ``**Confirmed by user:**``
    line: the user's confirmation outranks a reason line the consolidator
    failed to remove, and only a ``defect`` has an artifact to repair. A bool
    carries no reason and is never a deferral.
    """
    return (
        basis == "defect"
        and not confirmed_by_user
        and isinstance(escalated, str)
        and _DEFERRAL.match(escalated) is not None
    )


def deferrals(findings: Iterable[ReviewFinding]) -> list[str]:
    """Return the ids of the deferrals (`is_deferral`) among ``findings``, in order."""
    return [
        f.id
        for f in findings
        if is_deferral(f.escalated, basis=f.basis, confirmed_by_user=f.confirmed_by_user)
    ]


def gates(
    severity: str,
    basis: str,
    *,
    escalated: str | bool | None,
    iterate: bool,
    advisory_gates: bool = True,
    confirmed_by_user: str | None = None,
) -> bool:
    """Return whether a finding with these facts holds a round open.

    The core of `finding_gates`, over the only fields the rule reads, so it
    can be asked of a finding recorded in an earlier round without
    rebuilding a `ReviewFinding`. ``escalated`` is the ``**Escalated:**``
    reason, or a bool where only whether there was one is known; in iterate
    mode a deferral (`is_deferral`) never gates, whatever its tier, and
    ``confirmed_by_user`` is what makes a confirmed deferral gate again: a
    confirmed advisory gates even past the ``advisory_gates`` cap, since the
    user's answer outranks it and the run's per-finding and round caps
    remain the exit.
    """
    if iterate and is_deferral(escalated, basis=basis, confirmed_by_user=confirmed_by_user):
        return False
    if severity == "blocking":
        # Outside iterate mode every blocking finding gates. In it, a
        # blocking finding whose basis does not gate is released only by an
        # escalation, which the pending ledger holds until the batched
        # confirmation.
        return basis_may_gate(basis, iterate=iterate) or not escalated
    return (
        iterate
        and (advisory_gates or bool(confirmed_by_user))
        and severity == "advisory"
        and basis in _ADVISORY_GATING_BASES
    )


# Single-line labelled fields kept in an outline. Each is one line — this
# project's markdown style forbids hard-wrapping prose — and each is something
# a consumer routes, orders or attributes on without reading the finding.
#
# The corroboration and dissent records are here by that same test and by a
# stronger one: they are the EVIDENCE a gate is judged on. Step 8 requires a
# dissent to be noted whenever a blocking finding stays open uncorroborated,
# and `implement-feedback.md` forbids reading the document whole, so a record
# the outline drops is one the user is never shown. Note this closes the
# outline half only — `render_finding` has no field for them either, so the
# fetch still cannot return them; `ReviewFinding` would have to grow first.
_OUTLINE_KEEP = (
    "**Reference:**",
    "**Basis:**",
    "**Escalated:**",
    "**Confirmed by user:**",
    "**Origin:**",
    "**Subsystem:**",
    "**Nature:**",
    "**Anchor:**",
    "**Residue of:**",
    "**Touched commit:**",
    "**Tests to add:**",
    "**Corroboration:**",
    "**Relevance dissent:**",
    "**Severity dissent:**",
)

# What replaces an elided body. Deliberately visible and deliberately one per
# finding: a silent gap is what would let a consumer work from the outline and
# supply a body it never read.
# The labelled fields that close a finding's issue text. An earlier form
# terminated on ANY line opening `**`, which cannot tell a label from prose
# that merely begins with a bold span. A body whose first paragraph opened
# `**Criterion #15**` was therefore dropped in full, and one whose second
# opened `**(a) The third door.**` lost everything from there down — measured
# at 6 of 36 findings on a real document, including every Tier 3 finding,
# whose `**Off-issue:**` paragraph is the evidence the tier requires. The
# fetch that serves these bodies is mandatory, so a truncated one is evidence
# the consumer never learns is missing. Extend this tuple, never the test.
_FIELD_LABELS = (
    "**Issue:**",
    "**Reference:**",
    "**Basis:**",
    "**Escalated:**",
    "**Confirmed by user:**",
    "**Origin:**",
    "**Subsystem:**",
    "**Nature:**",
    "**Anchor:**",
    "**Residue of:**",
    "**Remediation:**",
    "**Tests to add:**",
    "**Touched commit:**",
    "**Corroboration:**",
    "**Relevance dissent:**",
    "**Severity dissent:**",
    "**Elided:**",
)

# The single-line fields that may sit between `**Reference:**` and a bare
# advisory paragraph. Only these are skipped while looking for the paragraph;
# every other label ends it, so Remediation prose is never read as the issue.
_PRECURSOR_LABELS = (
    "**Basis:**",
    "**Escalated:**",
    "**Confirmed by user:**",
    "**Origin:**",
    "**Subsystem:**",
    "**Nature:**",
    "**Anchor:**",
    "**Residue of:**",
)

_ELIDED = "**Elided:** _(body elided — fetch with `sdlc_review_findings`)_"

# `## Pass <k> — cross-cutting decisions`. These accumulate: a chain writes one
# per pass and they roughly double each round, so by the time a review has run
# several passes the superseded ones outweigh the findings. Only the current
# pass's decisions are operative — the rest are history, and history that is
# re-read on every pass is history nobody asked for.
_PASS_SECTION = re.compile(
    r"^##\s+Pass\s+(?P<pass>\d+)\s+—.*cross-cutting", re.IGNORECASE
)
_PASS_LINE = re.compile(r"^\*\*Pass\s+(?P<pass>\d+)\*\*")

# A section elided because a later pass superseded it. Unlike a finding body
# there is no fetch for this — it is prose, not an addressable finding — so the
# marker says to read the document, which the block names directly above.
_SUPERSEDED = (
    "_(superseded by a later pass — elided; read the review document itself "
    "if you need it)_"
)


def render_outline(path: str | Path) -> str:
    """Return the review document with every finding's body elided.

    The outline keeps each ``### <id> — <title>`` heading and the single-line
    labelled fields beneath it, and replaces each finding's ``**Issue:**``
    paragraph and ``**Remediation:**`` checklist with one ``_ELIDED`` marker.
    Everything outside a finding block — the header, the ledgers, the
    cross-cutting sections and the fixup mapping — passes through byte for
    byte.

    This is the elided view an endpoint injects in place of the full bodies
    of ``ReviewFindings.format()``.

    Two properties make it safe to substitute, and both are tested:

    * The **enumeration is whole.** Every id, severity, reference and title
      survives, so no consumer can lose a finding to the disclosure — which is
      the failure every guard in this module exists to prevent.
    * The outline is **itself a valid review document**. Parsing it yields the
      same findings with empty bodies, so a consumer that re-parses what it was
      given is not handed a different shape from the file on disk.

    Unlike ``format()``, which re-renders parsed fields, this elides from the
    real text — so role attribution, untruncated titles and the ledgers arrive
    verbatim rather than having to be read back from disk afterwards.
    """
    text = Path(path).read_text()
    lines = text.splitlines(keepends=True)
    fence_mask, unclosed_at = _fence_scan(lines)
    if unclosed_at is not None:
        # Same refusal as the parser, for the same reason: an opener still open
        # at EOF marks every later line as fenced, so every finding below it
        # would be passed through as if it were body text of the one above.
        raise ValueError(
            f"{path}: unclosed code fence opened at line {unclosed_at}: "
            f"{lines[unclosed_at - 1]!r}. Every finding below it would be "
            "swallowed into the preceding finding's body."
        )

    # The pass this document is on. A `## Pass <k> — cross-cutting decisions`
    # section for any EARLIER pass has been superseded. Elision is keyed on the
    # pass number rather than on position: a document that ordered its sections
    # differently would otherwise lose the operative one, and there is no fetch
    # to recover it with.
    current_pass = 0
    for line, in_fence in zip(lines, fence_mask):
        if in_fence:
            continue
        match = _PASS_LINE.match(line)
        if match is not None:
            current_pass = int(match.group("pass"))
            break

    out: list[str] = []
    in_tier = False
    in_finding = False
    in_superseded = False
    elided = False
    for line, in_fence in zip(lines, fence_mask):
        if in_fence:
            # A fenced line is sample text. Inside an elided region it is part
            # of what is being elided; outside one it passes through untouched.
            # Elision inside a finding is announced here as well as below: a
            # body with no unfenced prose and no checklist would otherwise be
            # dropped with no marker at all, and a silent gap is what lets a
            # consumer work from the outline and supply a body it never read.
            if not in_finding and not in_superseded:
                out.append(line)
            elif in_finding and not elided:
                out.append(f"{_ELIDED}\n")
                elided = True
            continue
        if _TIER_BLOCKING.match(line) or _TIER_ADVISORY.match(line):
            in_tier, in_finding, in_superseded = True, False, False
        elif _TIER_INCIDENTAL.match(line):
            in_tier, in_finding, in_superseded = True, False, False
        elif line.startswith("## "):
            in_tier, in_finding = False, False
            match = _PASS_SECTION.match(line)
            in_superseded = (
                match is not None and int(match.group("pass")) < current_pass
            )
            if in_superseded:
                # The heading stays, so the elision is visible and the section
                # is findable; only its body goes.
                out.append(line)
                out.append(f"\n{_SUPERSEDED}\n")
                continue
        elif in_tier and line.startswith("### "):
            in_finding, elided = True, False
        elif in_finding and line.rstrip("\n").rstrip() == "---":
            in_finding = False
        if in_superseded:
            continue
        if not in_finding:
            out.append(line)
            continue
        if line.startswith("### ") or line.startswith(_OUTLINE_KEEP):
            out.append(line)
            continue
        if not line.strip():
            out.append(line)
            continue
        if not elided:
            out.append(f"{_ELIDED}\n")
            elided = True
    return "".join(out)


def render_finding(index: int, finding: ReviewFinding) -> list[str]:
    """Return the lines of one finding's numbered block.

    Every rendering of a finding goes through this, so a body read up front
    and a body fetched later cannot differ.
    """
    lines = [
        "",
        f"  {index}. [{finding.severity}] {finding.id} — {finding.title}",
        f"     Reference: {finding.reference}",
    ]
    if finding.issue:
        lines.append(f"     Issue: {finding.issue}")
    basis = finding.basis
    if finding.basis_evidence:
        basis = f"{basis} — {finding.basis_evidence}"
    lines.append(f"     Basis: {basis}")
    if finding.escalated is not None:
        lines.append(f"     Escalated: {finding.escalated}")
    if finding.confirmed_by_user is not None:
        lines.append(f"     Confirmed by user: {finding.confirmed_by_user}")
    if finding.origin is not None:
        lines.append(f"     Origin: {finding.origin}")
    if finding.subsystem is not None:
        lines.append(f"     Subsystem: {finding.subsystem}")
    if finding.nature != NATURE_UNASSIGNED:
        lines.append(f"     Nature: {finding.nature}")
    if finding.anchor is not None:
        lines.append(f"     Anchor: {finding.anchor} @ {finding.anchor_commit}")
    if finding.residue_of:
        lines.append(f"     Residue of: {', '.join(finding.residue_of)}")
    lines.append("     Remediation:")
    lines.extend(f"       {line}" for line in finding.remediation.splitlines())
    if finding.touched_commit is not None:
        lines.append(f"     Touched commit: {finding.touched_commit}")
    return lines


def render_findings(path: str | Path, ids: list[str]) -> str:
    """Return the full bodies of the findings ``ids`` names, in severity order.

    The fetch half of incremental disclosure: an endpoint injects
    ``render_outline``'s elided view or an enumeration in place of the full
    bodies, and a consumer calls this when it
    reaches a finding it actually has to act on. Each finding renders exactly
    as ``ReviewFindings.format`` would have rendered it — both go through
    ``render_finding`` — so what a consumer reads does not depend on when it
    read it.

    An id that is not in the document is **named in the result** rather than
    silently omitted. A short answer returned without comment is how a
    consumer ends up dispositioning a finding it was never shown, which is the
    failure the whole enumeration discipline in this module guards against.

    The return is **bounded** by ``RETURN_LIMIT``: bodies are rendered in
    severity order until the next would carry the result past it, and a
    trailing ``Not rendered (return limit):`` line names the ids left out and
    the call that returns them. A caller may therefore batch any number of
    ids — a whole reviewer's routed set — and fetch the remainder with a
    second call, rather than receive a result a client saves to a file.

    An **empty** ``ids`` returns the enumeration instead: every finding as one
    ``id / severity / reference / title`` line, no bodies, with a trailing
    ``Ids:`` line to compare id sets against. That is the whole of what a
    reconciliation or a walk-ordering needs, and routing it through this tool
    is what lets the skills stop shelling out to ``uv run python -c "from
    sdlc import ..."`` — which resolves against the REVIEWED project's
    environment and therefore fails everywhere the server is installed out of
    process, which is everywhere but this repository.

    ``path`` is REFUSED unless it resolves inside ``.sdlc/reviews`` under the
    working directory. It reaches the filesystem and it arrives from a prompt
    — an agent interpolating an injected directive — so the location is
    checked rather than assumed.
    """
    resolved = Path(path).resolve()
    reviews = (Path.cwd() / dispatch_record.REVIEWS_ROOT).resolve()
    if not resolved.is_relative_to(reviews):
        raise ValueError(
            f"refusing to read {resolved.as_posix()}: review findings are "
            f"served only from {reviews.as_posix()}. The path is interpolated "
            "from a prompt directive, so a document outside the reviews "
            "directory is a misdirected fetch rather than a review document."
        )
    parsed = parse_review_document(resolved, issue_number=0, iteration=0, sealed=False)
    if not ids:
        header = (
            f"Findings from {parsed.path} ({len(parsed.findings)} total — "
            "enumeration only, no bodies):"
        )
        return "\n".join(
            [header] + _render_enumeration(parsed.findings, parsed.orphaned_ids)
        )
    wanted = list(dict.fromkeys(ids))
    found = {f.id: f for f in parsed.findings}
    ordered = [f for f in _by_severity(parsed.findings) if f.id in wanted]

    missing = [i for i in wanted if i not in found]
    not_found = (
        [
            "",
            f"  NOT FOUND in this document: {', '.join(missing)}. The document "
            "holds "
            f"{', '.join(f.id for f in parsed.findings) or 'no findings'}. An id "
            "that is absent here is absent from the round — do not act on it "
            "from recollection.",
        ]
        if missing
        else []
    )

    def heading(rendered: int) -> str:
        return (
            f"Findings from {parsed.path} ({rendered} of {len(wanted)} requested"
            f"{'' if rendered == len(ordered) else ', cut at the return limit'}):"
        )

    def remainder(rest: list[ReviewFinding]) -> list[str]:
        if not rest:
            return []
        ids_left = ", ".join(f.id for f in rest)
        quoted = ", ".join(f'"{f.id}"' for f in rest)
        return [
            "",
            f"  Not rendered (return limit): {ids_left}. Call "
            f"sdlc_review_findings({str(parsed.path)!r}, [{quoted}]) for them.",
        ]

    # Bodies are added while the whole return — heading, bodies, the
    # not-found line and the line naming what was cut — stays under
    # RETURN_LIMIT, so a batch of any size returns inline. At least one body
    # is always rendered, so a caller fetching the remainder makes progress
    # even past a single finding too large to fit.
    body: list[str] = []
    rendered = 0
    for index, finding in enumerate(ordered, start=1):
        block = render_finding(index, finding)
        candidate = body + block
        size = len(
            "\n".join(
                # The cut heading is the longer of the two, so the bound
                # holds whichever one the return ends up carrying.
                [heading(index) + ", cut at the return limit"]
                + candidate
                + not_found
                + remainder(ordered[index:])
            )
        )
        if rendered and size > RETURN_LIMIT:
            break
        body = candidate
        rendered = index
    lines = [heading(rendered)] + body + not_found + remainder(ordered[rendered:])
    return "\n".join(lines)


def load_review_findings(
    issue_number: int,
    iteration: int | None = None,
    directory: Path | None = None,
) -> ReviewFindings:
    """Load and parse a local review document.

    When ``directory`` is given, its ``review-<N>/`` directories are resolved
    (the slug-aware paths-mode and PR-mode location the server supplies); when
    ``None``, the issue-keyed ``reviews_dir(issue_number)`` location applies.
    With ``iteration=None`` the latest review is loaded; with an explicit
    integer, that review. Either way the document returned is the review's
    LATEST ROUND — ``review-<N>/round-<k>.md`` for the highest ``k`` on disk.
    Raises ``ValueError`` with a clear message naming the actual directory
    when it is absent, holds no review, or the requested explicit iteration
    does not exist; `FlatLayout` (a ``ValueError``) when the directory still
    holds a flat-layout review; or `dispatch_record.UnsealedRound` (a
    ``ValueError``) for a phased round its header does not seal.
    """
    if directory is None:
        directory = reviews_dir(issue_number)
    if not directory.is_dir():
        raise ValueError(
            f"No review documents found: directory {directory} does not "
            "exist. Run sdlc_review on the target first."
        )
    require_nested(directory)
    if iteration is None:
        latest = _latest_iteration(issue_number, directory)
        if latest is None:
            raise ValueError(
                f"No review documents found: {directory} contains no "
                "review-<#>/round-1.md. Run sdlc_review on the target first."
            )
        iteration = latest
    latest = latest_round(directory, iteration)
    if latest is None:
        path = round_path(directory, iteration, 1)
        available = iterations(issue_number, directory)
        raise ValueError(
            f"Review iteration {iteration} not found: {path} does not exist. "
            f"Available iterations: {available or 'none'}."
        )
    return parse_review_document(round_path(directory, iteration, latest), issue_number, iteration)


_BACKTICK_RUN = re.compile(r"`+")


def _fence_for(text: str) -> str:
    """Return a backtick fence long enough to enclose ``text`` verbatim.

    CommonMark closes a fence on a run of the same character at least as long
    as the opener, so an opener must be longer than any run the content holds.
    """
    longest = max((len(run) for run in _BACKTICK_RUN.findall(text)), default=0)
    return "`" * max(3, longest + 1)


def _heading_safe(text: str) -> str:
    """Return ``text`` reduced to something that cannot forge document structure.

    A GitHub comment's first line becomes a finding title, and the heading is
    assembled around it. Leading `#` characters would put a second heading
    marker inside one, and any newline would put the remainder of the comment
    on a line of its own outside the heading.
    """
    flattened = " ".join(text.split())
    stripped = flattened.lstrip("#").strip()
    return stripped or "Review comment"


def _render_github_findings_as_document(
    issue_number: int,
    iteration: int,
    pr_url: str,
    threads: list[Finding],
    body_findings: list[Finding],
) -> str:
    """Render GitHub PR ``Finding``s into the local review-document markdown.

    Produces a template-shaped document — header, all three severity tiers,
    and one finding per GitHub comment — so it can be parsed back by
    ``parse_review_document``. GitHub review feedback carries no severity, so
    every converted finding lands in the blocking tier with a generic,
    pre-selected ``[x]`` "address the reviewer's comment" remediation plus an
    ``Other:`` slot.
    """
    all_findings = [*threads, *body_findings]
    count = len(all_findings)
    header = [
        f"# PR Review (converted) — Round {iteration}",
        "",
        # The three header lines below are load-bearing for everything a
        # re-review does with this file, and it IS a first-class
        # round 1 of a review that `sdlc_review --verify <#>` will
        # seed from. Without the pass line step 2 cannot read `<k>` and step
        # 10(c) has nothing to bump; without `Retired ids` the
        # `max(retired ∪ open) + 1` rule has only half its input; without a
        # Composition line the role inheritance falls back to
        # `general-purpose` without saying so. Nothing raises on their
        # absence — the document degrades silently, which is the same
        # argument that added the empty tier sections here.
        f"**Pass 1** — {count} blocking, 0 advisory, 0 incidental open. "
        f"Closed 0, rejected 0, added {count}, carried unexamined 0 this pass.",
        "",
        "**Retired ids** — none. This document was created by conversion, so "
        "no id has been closed or rejected yet. New findings take the next id "
        "ABOVE the highest id carrying their prefix across BOTH this line and "
        "the surviving findings.",
        "",
        f"Generated by converting the GitHub review feedback on {pr_url} "
        f"(Closes #{issue_number}) into a local review document. GitHub "
        "review comments carry no severity tier, so each is recorded as a "
        "blocking finding with a generic pre-selected remediation; adjust "
        "before applying. Composition: no reviewer subagents ran, so this is "
        "recorded as 1 reviewer(s) per role across role(s) `general-purpose` "
        "— the lens a re-review of this document will dispatch.",
        "",
        "---",
        "",
        "## Tier 1 — Blocking",
        "",
    ]
    other_slot = "- [ ] Other: ________________________________________________"
    blocks: list[str] = []
    for index, finding in enumerate(all_findings, start=1):
        if finding.path is not None and finding.line is not None:
            reference = f"`{finding.path}:{finding.line}`"
        elif finding.path is not None:
            reference = f"`{finding.path}`"
        else:
            reference = "(cross-cutting — no single line)"
        author = finding.author or "unknown"
        body = finding.body.strip()
        title = _heading_safe(body.splitlines()[0]) if body else "Review comment"
        # Rule 2 above: the comment body is text this package did not write. An
        # ordinary comment quoting a Markdown heading — `### Do`, which this
        # project's own style guide carries — otherwise renders as document
        # structure, and the document is WRITTEN to disk before the read-back
        # below raises on it. The file then survives, so a retry computes the
        # next iteration one higher and fails again. Fencing it also keeps a
        # quoted `### C9 — … **(BLOCKING)**` from parsing as a real finding.
        fence = _fence_for(body)
        blocks.append(
            "\n".join(
                [
                    f"### C{index} — {title} **(BLOCKING)** — @{author}",
                    f"**Reference:** {reference}",
                    "",
                    f"**Issue:** @{author} ({finding.kind}) wrote:",
                    "",
                    fence,
                    *body.splitlines(),
                    fence,
                    "",
                    "**Remediation:**",
                    "- [x] Address the reviewer's comment. "
                    "*(Recommended — pre-selected from the GitHub review.)*",
                    other_slot,
                    "",
                ]
            )
        )
    if not blocks:
        blocks.append(
            "_No unresolved GitHub review feedback was found on this PR._\n"
        )
    # Both empty tiers are emitted, not just Tier 2: a later round is written from
    # this document and may re-tier a converted finding down, and a section
    # that is absent has to be hand-created in a shape the parser only accepts
    # exactly. Writing them costs two lines and removes that step.
    tiers = [
        "---",
        "",
        "## Tier 2 — Advisory",
        "",
        "---",
        "",
        "## Tier 3 — Incidental",
        "",
    ]
    return "\n".join(header) + "\n\n---\n\n".join(blocks) + "\n\n" + "\n".join(
        tiers
    )


def convert_pr_review_to_document(
    pr_url: str, repo: Repo | None = None
) -> ReviewFindings:
    """Convert a GitHub PR's review feedback into a new local review document.

    Parses ``owner/repo/pr_number`` from ``pr_url`` (which MUST be a GitHub PR
    URL), fetches the PR's unresolved review threads and non-empty review-body
    comments, resolves the closing issue, renders the GitHub findings into a
    template-shaped markdown document at the NEXT iteration (never overwriting),
    writes it, then parses it back and returns the result.

    Raises ``ValueError`` when ``pr_url`` is not a GitHub PR URL, or when the
    PR has no closing issue (there is no issue directory to write under), and
    `FlatLayout` when the issue directory still holds a flat-layout review.
    """
    match = _PR_URL.search(pr_url)
    if match is None:
        raise ValueError(
            f"--review {pr_url!r} is not a GitHub PR URL "
            "(expected …github.com/<owner>/<repo>/pull/<number>)."
        )
    pr_number = int(match.group("number"))
    if repo is None:
        repo = resolve_repo()
    issue_number = _find_closing_issue(repo, pr_number)
    if issue_number is None:
        raise ValueError(
            f"PR {pr_url} closes no issue (no closingIssuesReferences entry "
            "and no Closes/Fixes/Resolves keyword in the body); cannot place a "
            "review document under .sdlc/reviews/issue-#<N>/."
        )
    threads, body_findings = _query_review_state(repo, pr_number)
    iteration = _next_iteration(issue_number)
    document = _render_github_findings_as_document(
        issue_number, iteration, pr_url, threads, body_findings
    )
    directory = reviews_dir(issue_number)
    require_nested(directory)
    path = round_path(directory, iteration, 1)
    path.parent.mkdir(parents=True, exist_ok=True)
    # The path is the next unused one, so a round abandoned after its
    # dispatch may still claim it; the converted document is not that round.
    dispatch_record.release(path, by="conversion")
    meta_path = metadata_path(path)
    metadata = read_metadata(meta_path)
    if "round_token" in metadata:
        metadata.pop("round_token")
        write_metadata(meta_path, metadata)
    path.write_text(document)
    return parse_review_document(path, issue_number, iteration, sealed=False)


def _classify_number(
    repo: Repo, number: int
) -> tuple[Literal["pr", "issue", "missing"], dict | None]:
    pr_args = ["pr", "view", str(number)]
    pr_args = _with_repo(pr_args, repo.repo_flag)
    pr_args += ["--json", "number,headRefName,url"]
    pr_out = _run_gh(pr_args, allow_failure=True)
    if pr_out is not None:
        return "pr", json.loads(pr_out)
    issue_args = _with_repo(["issue", "view", str(number)], repo.repo_flag)
    issue_out = _run_gh(issue_args, allow_failure=True)
    if issue_out is not None:
        return "issue", None
    return "missing", None


def _find_linked_pr(repo: Repo, issue_number: int) -> dict | None:
    args = ["pr", "list"]
    args = _with_repo(args, repo.repo_flag)
    args += [
        "--search", f"Closes #{issue_number}",
        "--json", "number,headRefName,url",
        "--jq", ".[0]",
    ]
    out = _run_gh(args)
    stripped = out.strip() if out else ""
    if not stripped or stripped == "null":
        return None
    return json.loads(stripped)


def _find_closing_issue(repo: Repo, pr_number: int) -> int | None:
    """Return the issue number PR ``pr_number`` closes, or ``None``.

    Queries GitHub's ``closingIssuesReferences`` connection — the authoritative
    set of issues that close when the PR merges, regardless of whether they were
    linked via a ``Closes #N`` keyword or through the GitHub UI. This is the
    correct relationship check: it is deterministic and does not depend on
    parsing prose. Falls back to scanning the PR body for a
    ``Closes`` / ``Fixes`` / ``Resolves #N`` keyword only when the connection is
    empty, and returns ``None`` when neither surface yields a linked issue.
    """
    graphql_args = [
        "api", "graphql",
        "-f", f"query={_GRAPHQL_CLOSING_ISSUES}",
        "-f", f"owner={repo.owner}",
        "-f", f"repo={repo.name}",
        "-F", f"pr={pr_number}",
    ]
    graphql_out = _run_gh(graphql_args)
    nodes = (
        json.loads(graphql_out)
        .get("data", {})
        .get("repository", {})
        .get("pullRequest", {})
        .get("closingIssuesReferences", {})
        .get("nodes", [])
    )
    if nodes:
        return int(nodes[0]["number"])

    body_args = _with_repo(["pr", "view", str(pr_number)], repo.repo_flag)
    body_args += ["--json", "body", "--jq", ".body"]
    body = _run_gh(body_args) or ""
    match = _CLOSING_KEYWORD.search(body)
    if match:
        return int(match.group(1))
    return None


def _query_review_state(
    repo: Repo, pr_number: int
) -> tuple[list[Finding], list[Finding]]:
    graphql_args = [
        "api", "graphql",
        "-f", f"query={_GRAPHQL_REVIEW_THREADS}",
        "-f", f"owner={repo.owner}",
        "-f", f"repo={repo.name}",
        "-F", f"pr={pr_number}",
    ]
    graphql_out = _run_gh(graphql_args)
    graphql_data = json.loads(graphql_out)
    raw_threads = (
        graphql_data.get("data", {})
        .get("repository", {})
        .get("pullRequest", {})
        .get("reviewThreads", {})
        .get("nodes", [])
    )
    threads: list[Finding] = []
    for thread in raw_threads:
        if thread.get("isResolved"):
            continue
        comments = thread.get("comments", {}).get("nodes", [])
        if not comments:
            continue
        comment = comments[0]
        author = (comment.get("author") or {}).get("login")
        threads.append(
            Finding(
                kind="review_thread",
                path=comment.get("path"),
                line=comment.get("line"),
                body=comment.get("body", ""),
                author=author,
            )
        )

    reviews_args = ["pr", "view", str(pr_number)]
    reviews_args = _with_repo(reviews_args, repo.repo_flag)
    reviews_args += ["--json", "reviews"]
    reviews_out = _run_gh(reviews_args)
    reviews_data = json.loads(reviews_out)
    body_findings: list[Finding] = []
    for review in reviews_data.get("reviews", []):
        body = (review.get("body") or "").strip()
        if not body:
            continue
        author = (review.get("author") or {}).get("login")
        body_findings.append(
            Finding(
                kind="review_body",
                path=None,
                line=None,
                body=body,
                author=author,
            )
        )
    return threads, body_findings


def dispatch(
    number: int,
    repo: Repo | None = None,
    review: int | str | None = None,
) -> ReviewFindings | PrContext | None:
    """Classify ``number`` and resolve the review work to perform.

    The ``review`` argument is polymorphic and selects the finding source:

    * ``int`` — load that explicit local review iteration for the closing
      issue. A missing iteration raises ``ValueError``.
    * ``str`` — a GitHub PR URL whose review feedback is converted into a NEW
      local review document (at the next iteration) and returned. A
      non-PR-URL string raises ``ValueError``.
    * ``None`` (the default) — load the latest local review document for the
      closing issue when one exists; otherwise preserve the legacy
      classification: a linked PR with no local docs yields ``PrContext``
      (continue flow) and a bare issue with no PR yields ``None`` (fresh flow).

    Args:
      number: An issue number or an open PR number.
      repo: A pre-resolved target repository. When ``None`` (the default),
        the repo is resolved via ``resolve_repo()`` — but only if a ``gh``
        round-trip is actually needed; a local-doc lookup for a bare issue
        with ``review`` ``None``/``int`` needs no ``gh``.
      review: The review-feedback selector described above.

    Returns:
      * ``None`` — fresh-implementation flow.
      * ``PrContext`` — continue flow (a PR is in scope, no local review docs).
      * ``ReviewFindings`` — feedback flow, sourced from a local review document
        (or a freshly converted PR-URL document).

    Raises ``GhUnavailable`` for any ``gh`` error (including ``number`` not
    being a known issue or PR), ``ValueError`` for a missing requested
    iteration or a malformed PR-URL ``review`` argument, or
    `dispatch_record.UnsealedRound` (a ``ValueError``) for a phased round its
    header does not seal.
    """
    # A PR-URL conversion is independent of ``number``'s classification.
    if isinstance(review, str):
        if repo is None:
            repo = resolve_repo()
        return convert_pr_review_to_document(review, repo)

    # Local docs need no ``gh``. ``number`` IS the closing issue when it names
    # an issue, so speculatively try a local lookup keyed on it before paying
    # for classification. A hit returns immediately; a miss falls through and
    # the ``gh`` classification below tells us whether it was a PR after all.
    local = _try_local_review(number, review)
    if local is not None:
        return local

    if repo is None:
        repo = resolve_repo()
    kind, pr_meta = _classify_number(repo, number)
    if kind == "missing":
        raise GhUnavailable(f"#{number} is neither an open issue nor a PR")

    if kind == "issue":
        issue_number: int | None = number
    else:
        issue_number = _find_closing_issue(repo, number)

    if review is not None:
        if issue_number is None:
            raise ValueError(
                f"--review {review} was requested for PR #{number}, but the "
                "PR closes no issue, so there is no .sdlc/reviews/issue-#<N>/ "
                "directory to read review documents from."
            )
        # ``number`` was a PR whose closing issue we only just resolved; retry
        # the local lookup against it, surfacing a missing iteration clearly.
        return load_review_findings(issue_number, review)

    if issue_number is not None:
        local = _try_local_review(issue_number, None)
        if local is not None:
            return local

    if kind == "issue":
        pr_meta = _find_linked_pr(repo, number)
        if pr_meta is None:
            return None
    assert pr_meta is not None
    pr_number = int(pr_meta["number"])
    head_ref = pr_meta["headRefName"]
    url = pr_meta["url"]
    return PrContext(pr_number=pr_number, head_ref=head_ref, url=url)


def _try_local_review(
    issue_number: int, iteration: int | None
) -> ReviewFindings | None:
    """Return the local review document for ``issue_number`` if present.

    Returns ``None`` (rather than raising) when the directory or the requested
    iteration is absent, so callers can fall through to a ``gh``-based path.
    Raises `FlatLayout` when the directory still holds a flat-layout review.
    """
    directory = reviews_dir(issue_number)
    if not directory.is_dir():
        return None
    require_nested(directory)
    if iteration is None:
        latest = _latest_iteration(issue_number)
        if latest is None:
            return None
        iteration = latest
    round = latest_round(directory, iteration)
    if round is None:
        return None
    return parse_review_document(round_path(directory, iteration, round), issue_number, iteration)


def closing_issue(pr_number: int) -> int | None:
    """Resolve the issue that PR ``pr_number`` closes.

    Resolves the target repository (routing to upstream when the current repo is
    a fork), then performs the ``closingIssuesReferences`` relationship check
    with a PR-body keyword fallback. Returns the linked issue number, or ``None``
    when the PR has no linked issue. Raises ``GhUnavailable`` when ``gh`` is
    missing, unauthenticated, or errors.
    """
    repo = resolve_repo()
    return _find_closing_issue(repo, pr_number)


def fetch_issue_body(issue_number: int, repo: Repo | None = None) -> str:
    """Return the body of issue ``issue_number`` (empty when it has none).

    Resolves the target repository when ``repo`` is not given, routing to the
    upstream when the current repo is a fork. Raises ``GhUnavailable`` when
    ``gh`` is missing, unauthenticated, or errors.
    """
    repo = repo or resolve_repo()
    body = _run_gh(
        _with_repo(
            ["issue", "view", str(issue_number), "--json", "body", "--jq", ".body"],
            repo.repo_flag,
        )
    )
    return body or ""


_DISPOSITION_ENTRY = re.compile(
    r"^(?P<disposition>[\w-]+)?\s*(?:—\s*(?!applied\b)(?P<agreement>[\w-]+))?"
    r"(?:\s*—\s*applied\s+(?P<applied>\S+))?"
)


def _parse_disposition(rest: str) -> dict[str, str]:
    """Read ``<disposition> — <agreement> — applied <yes|no|—>`` into a dict.

    The dispositions are ``close``, ``carry``, ``reject``, ``reopen`` and
    ``unexamined`` — a carry nobody judged, whose agreement is ``missing``,
    kept apart from a carry so the ledger can report the two separately. The
    agreements are ``unanimous``, ``majority``, ``split`` and ``missing``.
    Values are lower-cased and kept as written even outside their
    vocabularies, so a malformed entry reaches the ledger where it can be
    seen rather than being dropped; a missing field reads as ``""``, and a
    missing ``applied`` as ``—``.
    """
    match = _DISPOSITION_ENTRY.match(rest.strip())
    groups = match.groupdict() if match else {}
    return {
        "disposition": (groups.get("disposition") or "").lower(),
        "agreement": (groups.get("agreement") or "").lower(),
        "applied": (groups.get("applied") or "—").lower(),
    }


def _composition_line(lines: list[str]) -> str | None:
    """Return a review document's Composition header line, or ``None``.

    The line is the FIRST one outside a code fence carrying both the literal
    ``Composition`` and the literal ``role(s)`` — see rule 1 above. The
    literal ``role(s)`` appears in ordinary finding prose whenever a review
    discusses this contract, so an unanchored scan lets a finding body shadow
    a malformed header. Stopping at the first anchored line is deliberate:
    the callers report a header they cannot read (the roles parser as a
    coverage warning), and reading on would replace that visible failure with
    a silent wrong answer.
    """
    for line, in_fence in zip(lines, _fenced(lines)):
        if not in_fence and "Composition" in line and "role(s)" in line:
            return line
    return None
