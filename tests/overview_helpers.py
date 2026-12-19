"""Round documents, chains and repositories for the findings-overview suites.

Not a test module, so pytest does not collect it: `tests/test_overview.py`,
`tests/test_overlay.py` and `tests/integration/test_overview.py` share it.
The round documents are real Markdown in the shape
`sdlc.pr_state.parse_review_document` reads, written under a review
directory, because `overview.derive` builds the chain from them.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from skill_text import GIT_ENV

_TIER_HEADINGS = {
    "blocking": "## Tier 1 — Blocking",
    "advisory": "## Tier 2 — Advisory",
    "incidental": "## Tier 3 — Incidental",
}


def finding(
    fid: str,
    title: str = "A problem",
    reference: str = "`src/app.py:3`",
    *,
    origin: str | None = None,
    subsystem: str | None = None,
    nature: str | None = None,
    residue_of: str | None = None,
    issue: str = "It is wrong.",
) -> str:
    """Return one finding's Markdown; its tier comes from the section it is put in."""
    marker = " **(BLOCKING)**" if fid.startswith("B") else ""
    lines = [f"### {fid} — {title}{marker} — general-purpose", f"**Reference:** {reference}"]
    for label, value in (("Origin", origin), ("Subsystem", subsystem), ("Nature", nature), ("Residue of", residue_of)):
        if value is not None:
            lines.append(f"**{label}:** {value}")
    lines += ["", f"**Issue:** {issue}", "", "**Remediation:**", "- [x] Fix it.", "- [ ] Other: ___", ""]
    return "\n".join(lines)


def document(
    findings: list[str] = (),
    *,
    roles: tuple[str, ...] = ("general-purpose",),
    per_role: int = 1,
    closed: list[str] = (),
    rejected: list[str] = (),
    dispositions: list[str] = (),
) -> str:
    """Return a round document holding ``findings``, each in its id's tier.

    ``closed``, ``dispositions`` and ``rejected`` are the ledgers' lines,
    written verbatim under their headings; the Composition line names
    ``roles`` and ``per_role``.
    """
    tiers: dict[str, list[str]] = {"blocking": [], "advisory": [], "incidental": []}
    for text in findings:
        fid = text.split(" ", 2)[1]
        tiers[{"B": "blocking", "A": "advisory", "I": "incidental"}[fid[0]]].append(text)
    stems = ", ".join(f"`{r}`" for r in roles)
    parts = ["# Review", "", f"Composition: `{per_role}` reviewer(s) per role across role(s) {stems}.", ""]
    for tier, heading in _TIER_HEADINGS.items():
        parts += [heading, "", *tiers[tier], ""]
    if closed:
        parts += ["## Closed this round", "", *closed, ""]
    if dispositions:
        parts += ["## Dispositions this round", "", *dispositions, ""]
    if rejected:
        parts += ["## Rejected in earlier passes", "", *rejected, ""]
    parts += ["## Cross-cutting decisions", "", "None.", ""]
    return "\n".join(parts)


def write_chain(directory: Path, review: int, documents: list[str], heads: list[str] | None = None) -> list[Path]:
    """Write ``documents`` as the rounds of review ``review`` in ``directory``; return their paths.

    Each round is ``review-<#>/round-<k>.md`` and gets a ``round-<k>.meta.json``
    recording ``heads[k]`` when given.
    """
    folder = directory / f"review-{review}"
    folder.mkdir(parents=True, exist_ok=True)
    paths = []
    for k, text in enumerate(documents, start=1):
        path = folder / f"round-{k}.md"
        path.write_text(text)
        if heads is not None:
            (folder / f"round-{k}.meta.json").write_text(json.dumps({"head": heads[k - 1]}))
        paths.append(path)
    return paths


def three_rounds() -> list[str]:
    """Three rounds of one review: B1 closed leaving residue A2, I1 rejected, B2 a regression, A1 carried.

    Round 2 runs under a second role, so a boundary falls before it.
    """
    return [
        document(
            [
                finding("B1", "Wrong value", "`src/app.py:3`", nature="correctness"),
                finding("A1", "Unclear name", "`src/app.py:1`", nature="style"),
                finding("I1", "Stale comment", "`docs/notes.md:2`", nature="docs-drift"),
            ]
        ),
        document(
            [
                finding("A1", "Unclear name", "`src/app.py:1`", nature="style"),
                finding("A2", "Left behind", "`src/app.py:4`", nature="correctness", residue_of="B1"),
                finding("B2", "Broken caller", "`src/caller.py:7`", origin="regression of B1@1 (1111111)", nature="correctness"),
            ],
            roles=("general-purpose", "python"),
            closed=["- `B1` — Wrong value (`src/app.py:3`) — closed: fixed, quoting `return 2`"],
            rejected=["- `I1` — Stale comment (`docs/notes.md:2`) — rejected pass 2: it is current"],
            dispositions=[
                "- `B1` — close — split — applied yes",
                "- `A1` — carry — majority — applied no",
                "- `I1` — reject — unanimous — applied —",
            ],
        ),
        document(
            [finding("A1", "Unclear name", "`src/app.py:1`", nature="style")],
            roles=("general-purpose", "python"),
            closed=[
                "- `A2` — Left behind (`src/app.py:4`) — closed: removed",
                "- `B2` — Broken caller (`src/caller.py:7`) — closed: fixed",
            ],
            rejected=["- `I1` — Stale comment (`docs/notes.md:2`) — rejected pass 2: it is current"],
            dispositions=["- `A2` — close — unanimous — applied yes", "- `B2` — close — missing — applied yes"],
        ),
    ]


def git(cwd: Path, *args: str) -> str:
    """Run git in ``cwd`` with a fixed identity and return its stripped output."""
    env = {"PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin", **GIT_ENV}
    result = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True)
    assert result.returncode == 0, f"git {args}: {result.stderr}"
    return result.stdout.strip()


def commit(repo: Path, files: dict[str, str], message: str) -> str:
    """Write ``files`` (path → content) in ``repo``, commit them and return the sha."""
    for name, content in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD")


def init_repo(path: Path) -> Path:
    """Initialise an empty repository at ``path``."""
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q", "-b", "main")
    return path


def graph(commit_sha: str, nodes: list[dict], *, edges: list[dict] = (), layers: list[dict] = ()) -> dict:
    """Return a knowledge graph current at ``commit_sha``."""
    return {
        "project": {"gitCommitHash": commit_sha},
        "nodes": nodes,
        "edges": list(edges),
        "layers": list(layers),
    }
