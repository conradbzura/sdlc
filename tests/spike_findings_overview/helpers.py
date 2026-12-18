"""Round documents, review chains, ledger facets and git repositories for the spike's tests.

The spike reads archived review chains off disk, so its tests write real
round documents (in the shape `sdlc.pr_state.parse_review_document` reads)
under a temporary ``.sdlc/reviews`` directory. The unit tests and the
integration tests (`tests/integration/spike_findings_overview/`) share them.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from skill_text import GIT_ENV

_ENV = {"PATH": "/usr/bin:/bin:/usr/local/bin", **GIT_ENV}

_TIER_HEADINGS = {
    "blocking": "## Tier 1 — Blocking",
    "advisory": "## Tier 2 — Advisory",
    "incidental": "## Tier 3 — Incidental",
}


def finding(
    fid: str,
    title: str = "A problem",
    reference: str = "`src/sdlc/app.py:3`",
    *,
    origin: str | None = None,
    subsystem: str | None = None,
    nature: str | None = None,
    issue: str = "It is wrong.",
    remediation: str = "- [x] Fix it.\n- [ ] Leave it.\n- [ ] Other: ___",
) -> str:
    """Return one finding's Markdown; its tier comes from the section it is put in."""
    marker = " **(BLOCKING)**" if fid.startswith("B") else ""
    lines = [f"### {fid} — {title}{marker} — general-purpose", f"**Reference:** {reference}"]
    if origin is not None:
        lines.append(f"**Origin:** {origin}")
    if subsystem is not None:
        lines.append(f"**Subsystem:** {subsystem}")
    if nature is not None:
        lines.append(f"**Nature:** {nature}")
    lines += ["", f"**Issue:** {issue}", "", "**Remediation:**", remediation, ""]
    return "\n".join(lines)


def document(
    findings: list[str] = (),
    *,
    closed: list[str] = (),
    rejected: list[str] = (),
    dispositions: list[str] = (),
) -> str:
    """Return a round document holding ``findings``, each placed in its id's tier.

    ``closed``, ``rejected`` and ``dispositions`` are the ledger lines, written
    verbatim under their headings.
    """
    tiers = {"blocking": [], "advisory": [], "incidental": []}
    for text in findings:
        fid = text.split(" ", 2)[1]
        tier = {"B": "blocking", "A": "advisory", "I": "incidental"}[fid[0]]
        tiers[tier].append(text)
    parts = [
        "# Review",
        "",
        "Composition: `1` reviewer(s) per role across role(s) `general-purpose`.",
        "",
    ]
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


def write_chain(
    reviews: Path, issue: int, review: int, documents: list[str], heads: list[str] | None = None
) -> list[Path]:
    """Write ``documents`` as the rounds of one review under ``reviews``; return their paths.

    Each round gets a ``.meta.json`` recording ``heads[k]`` when given.
    """
    directory = reviews / f"issue-#{issue}"
    directory.mkdir(parents=True, exist_ok=True)
    paths = []
    for k, text in enumerate(documents, start=1):
        name = f"review-{review}.md" if k == 1 else f"review-{review}.{k}.md"
        path = directory / name
        path.write_text(text)
        if heads is not None:
            path.with_name(name.replace(".md", ".meta.json")).write_text(json.dumps({"head": heads[k - 1]}))
        paths.append(path)
    return paths


def facet(severity: str, *, inflow="baseline", anchor=None, stated_of=(), reference="`src/a.py:1`") -> dict:
    """Return one finding's ledger facets, in the shape `chains.build_ledger` records."""
    return {
        "severity": severity,
        "nature": "correctness",
        "inflow": inflow,
        "anchor": anchor,
        "stated_of": list(stated_of),
        "reference": reference,
    }


def git(cwd: Path, *args: str) -> str:
    """Run git in ``cwd`` with a fixed identity and return its stripped output."""
    result = subprocess.run(["git", *args], cwd=cwd, env=_ENV, capture_output=True, text=True)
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


_APP_1 = "def run():\n    return helper()\n\n\ndef helper():\n    return 1\n"
_APP_2 = "def run():\n    return helper()\n\n\ndef helper():\n    return 2\n"


def make_workspace(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Return ``(repo, reviews, out)``: a two-commit repository, two chains and an output path.

    Issue 40's review 1 has two rounds reviewed at the repository's two
    commits; issue 41's review 1 has one round.
    """
    repo = init_repo(tmp_path / "repo")
    first = commit(repo, {"src/sdlc/app.py": _APP_1}, "Initial")
    second = commit(repo, {"src/sdlc/app.py": _APP_2}, "Fix helper")
    reviews = tmp_path / "reviews"
    write_chain(
        reviews,
        40,
        1,
        [
            document([finding("B1", "Wrong value", "`src/sdlc/app.py:6`"), finding("A1", "Naming", "`src/sdlc/app.py:1`")]),
            document(
                [finding("A1", "Naming", "`src/sdlc/app.py:1`"), finding("A2", "Residue", "`src/sdlc/app.py:2`")],
                closed=["- `B1` — Wrong value — closed: fixed, but raised anew as A2"],
            ),
        ],
        heads=[first, second],
    )
    write_chain(reviews, 41, 1, [document([finding("B1")])], heads=[second])
    return repo, reviews, tmp_path / "out"
