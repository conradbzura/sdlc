"""Archived review chains, and the iterate ledger derived from them.

A chain is one review's round documents in order: ``round-1.md``,
``round-2.md``, … under ``.sdlc/reviews/issue-#<N>/review-<#>/``. The spike
feeds a chain to the real `sdlc.ledger.build` through a minimal run state, so the
ledger it renders is the one an iterate run would write, then adds what the
overview needs and the ledger does not hold (see `build_ledger`).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from sdlc import attribution, facets, ledger, pr_state

# A prototype `subsystems` map for this repository (the config key ships
# empty). Without one every finding falls back to its top-level directory,
# `src` or `tests`, and a subsystem axis says nothing.
SPIKE_SUBSYSTEMS: dict[str, str] = {
    "src/sdlc/skills/review.md": "review skill",
    "src/sdlc/skills/iterate.md": "iterate skill",
    "src/sdlc/skills/*.md": "other skills",
    "src/sdlc/review-template.md": "templates",
    "src/sdlc/review-rationale.md": "templates",
    "src/sdlc/role-template.md": "templates",
    "src/sdlc/nature-taxonomy.md": "templates",
    "src/sdlc/pr_state.py": "parser",
    "src/sdlc/server.py": "server",
    "src/sdlc/iterate.py": "iterate engine",
    "src/sdlc/attribution.py": "iterate engine",
    "src/sdlc/ledger.py": "iterate engine",
    "src/sdlc/facets.py": "facets",
    "src/sdlc/guides.py": "config",
    "src/sdlc/config.json": "config",
    "src/sdlc/**/*-guides/*.md": "guides",
    "src/sdlc/AGENTS.md": "docs",
    "AGENTS.md": "docs",
    "README.md": "docs",
    "tests/**": "tests",
}

# The tiers in the order every view stacks them.
TIERS = pr_state.SEVERITIES

# What a round does to a finding that was open in the round before it.
OUTCOMES = ("carried", "closed", "rejected", "reverted", "vanished")

# Where a finding new in a round came from, as the spike can tell. Round 1
# is the baseline; `regression` is established by #42's counterfactual check
# (an `**Origin:**` line); `stated` is a consolidator's own note that a
# finding is the residue of an earlier finding's remediation ("raised anew
# as A4"), which no check established; the rest are `attribution.ORIGINS`.
INFLOWS = ("baseline", "regression", "stated", "latent", "undetermined", "unrecorded")

# A closed-ledger bullet or a dispositions row, and the finding id it is about.
_ROW_ID = re.compile(r"^\s*(?:-\s*|\|\s*)`?(?P<id>[BAI]\d+)`?\s*(?:—|\|)")
# "raised anew as A4 and A5", "residue is the new A32", "Residue … is A23".
_RESIDUE = re.compile(
    r"(?:raised anew as|residue is (?:the new )?|residue in [^.;|]*? is )"
    r"\s*(?P<ids>(?:`?[BAI]\d+`?(?:\s*(?:,|and)\s*)?)+)",
    re.IGNORECASE,
)
_ID = re.compile(r"[BAI]\d+")


@dataclass(frozen=True)
class Chain:
    """One review's round documents, in round order."""

    issue: int
    review: int
    documents: tuple[Path, ...]

    @property
    def key(self) -> str:
        return f"{self.issue}.{self.review}"


def discover(root: Path) -> list[Chain]:
    """Return every review chain under the reviews directory ``root``.

    ``root`` is a ``.sdlc/reviews`` directory. Chains are ordered by issue,
    then review; the older ``snapshot-N/`` format is ignored.
    """
    chains = []
    for directory in sorted(root.glob("issue-#*")):
        match = re.fullmatch(r"issue-#(\d+)", directory.name)
        if match is None:
            continue
        issue = int(match.group(1))
        for review in pr_state.iterations(issue, directory):
            rounds = pr_state.rounds(directory, review)
            documents = tuple(pr_state.round_path(directory, review, k) for k in rounds)
            if documents:
                chains.append(Chain(issue, review, documents))
    chains.sort(key=lambda c: (c.issue, c.review))
    return chains


def parse(chain: Chain) -> list[pr_state.ReviewFindings]:
    """Return every round of ``chain`` parsed."""
    return [pr_state.parse_review_document(doc, chain.issue, chain.review) for doc in chain.documents]


def distinct_findings(chain: Chain) -> list[pr_state.ReviewFinding]:
    """Return each finding of ``chain`` once, as first written."""
    seen: dict[str, pr_state.ReviewFinding] = {}
    for document in parse(chain):
        for finding in document.findings:
            seen.setdefault(finding.id, finding)
    return list(seen.values())


def stated_residues(text: str) -> list[tuple[str, str]]:
    """Return ``(new id, earlier id)`` pairs a round document states as residues.

    Read from the lines about one finding — a closed-ledger bullet or a
    dispositions row, whose id is the earlier finding — that say its
    remediation left a residue raised anew under another id.
    """
    pairs: list[tuple[str, str]] = []
    for line in text.splitlines():
        row = _ROW_ID.match(line)
        if row is None:
            continue
        for match in _RESIDUE.finditer(line):
            for new in _ID.findall(match.group("ids")):
                pair = (new, row.group("id"))
                if new != row.group("id") and pair not in pairs:
                    pairs.append(pair)
    return pairs


def build_ledger(chain: Chain, repo: Path, natures: dict[str, str] | None = None) -> dict:
    """Return the iterate ledger of ``chain``, extended with what the overview needs.

    `sdlc.ledger.build` derives the ledger from a minimal finished run
    state naming the chain's documents. The spike then adds, under each
    round:

    * per finding, its ``title`` and ``reference`` (the ledger records
      neither), a ``subsystem`` resolved with `SPIKE_SUBSYSTEMS` when the
      document wrote none, a ``nature`` from ``natures`` (keyed
      ``<issue>.<review>.<id>``) when the document wrote none, and the
      spike's ``inflow`` (`INFLOWS`) with the ids it is ``stated_of``; a
      ``natures`` value outside the shipped taxonomy becomes
      `pr_state.NATURE_UNASSIGNED`, and the ``spike`` stamp's
      ``natures_remapped`` counts the distinct findings so remapped;
    * ``rejected``: the ids rejected this round (the ledger keeps only
      dispositions), and ``outcomes``: what happened to each finding open
      in the round before (`OUTCOMES`);
    * ``stated_residues``: the residue pairs the round document states.

    Document paths are written relative to the repository, as
    ``.sdlc/reviews/issue-#<N>/review-<#>/<name>``.
    """
    natures = natures or {}
    state = {
        "status": "finished",
        "rounds": [
            {"document": str(doc), "round": k, "loop_round": k}
            for k, doc in enumerate(chain.documents, start=1)
        ],
    }
    built = ledger.build(state, issue_number=chain.issue, review=chain.review, repo=repo)
    documents = parse(chain)
    first_round: dict[str, int] = {}
    stated_of: dict[str, list[str]] = {}
    previous_open: set[str] = set()
    previous_rejected: set[str] = set()
    remapped: set[str] = set()
    for record, document, path in zip(built["rounds"], documents, chain.documents):
        k = record["round"]
        residues = stated_residues(path.read_text())
        for new, of in residues:
            stated_of.setdefault(new, [])
            if of not in stated_of[new]:
                stated_of[new].append(of)
        by_id = {f.id: f for f in document.findings}
        for fid, facet in record["findings"].items():
            finding = by_id[fid]
            first_round.setdefault(fid, k)
            facet["title"] = finding.title
            facet["reference"] = finding.reference
            if facet["subsystem"] is None:
                facet["subsystem"] = facets.resolve_subsystem(finding.reference, SPIKE_SUBSYSTEMS) or "unresolved"
            if facet["nature"] == pr_state.NATURE_UNASSIGNED:
                agreed = natures.get(f"{chain.key}.{fid}", pr_state.NATURE_UNASSIGNED)
                # A value graded against another taxonomy (`grade --taxonomy`)
                # is treated as the shipped parser treats a retired one.
                if agreed not in (*pr_state.NATURES, pr_state.NATURE_NONE, pr_state.NATURE_UNASSIGNED):
                    remapped.add(fid)
                    agreed = pr_state.NATURE_UNASSIGNED
                facet["nature"] = agreed
            facet["inflow"] = _inflow(facet["origin"], first_round[fid], stated_of.get(fid))
            facet["stated_of"] = list(stated_of.get(fid, []))
        rejected = set(document.rejected) - previous_rejected
        closed = set(record["closed"])
        reverted = {r["finding"] for r in record["reverts"]}
        open_now = set(record["findings"])
        outcomes = {}
        for fid in sorted(previous_open):
            if fid in open_now:
                outcomes[fid] = "carried"
            elif fid in reverted:
                outcomes[fid] = "reverted"
            elif fid in closed:
                outcomes[fid] = "closed"
            elif fid in rejected:
                outcomes[fid] = "rejected"
            else:
                outcomes[fid] = "vanished"
        record["rejected"] = sorted(rejected)
        record["outcomes"] = outcomes
        record["stated_residues"] = [{"id": new, "of": of} for new, of in residues]
        previous_open = open_now
        previous_rejected |= set(document.rejected)
    _relativise(built, chain)
    built["spike"] = {
        "chain": chain.key,
        "subsystems": "SPIKE_SUBSYSTEMS (prototype map)",
        "natures": "double-blind agreement check" if natures else "unassigned",
        "natures_remapped": len(remapped),
    }
    return built


def _inflow(origin: str | None, first: int, stated: list[str] | None) -> str:
    """Return where a finding came from: its recorded origin first, then the spike's evidence."""
    if origin:
        return attribution.parse_origin(origin).kind
    if first == 1:
        return "baseline"
    if stated:
        return "stated"
    return "unrecorded"


def _relativise(built: dict, chain: Chain) -> None:
    def rel(document: str | None) -> str | None:
        if document is None:
            return None
        path = Path(document)
        return f".sdlc/reviews/issue-#{chain.issue}/{path.parent.name}/{path.name}"

    built["baseline"]["document"] = rel(built["baseline"]["document"])
    for record in built["rounds"]:
        record["document"] = rel(record["document"])
