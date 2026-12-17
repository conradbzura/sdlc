"""Helpers shared by the server suites in `tests/` and `tests/integration/`.

Not a test module, so pytest does not collect it: it holds the repo stubs,
the review-document writer and the iterate-state accessors that both
`tests/test_server.py` and `tests/integration/test_iterate_server.py` use.
"""

from __future__ import annotations

import json
from pathlib import Path

from sdlc import pr_state


def current_repo():
    """A resolved repo standing in for a non-fork (current repo applies)."""
    return pr_state.Repo(owner="conradbzura", name="sdlc", repo_flag=None)


def patch_resolve_repo(monkeypatch, repo):
    """Patch pr_state.resolve_repo to return ``repo`` for the duration of a test."""
    monkeypatch.setattr(pr_state, "resolve_repo", lambda: repo)


def write_review_doc(tmp_path, directory, iteration, finding_id="B1", round=1):
    """Write a minimal one-finding review document under ``directory``.

    Returns the path written. ``directory`` is relative to ``tmp_path`` (the
    cwd the test chdirs into); the document carries a single blocking finding
    whose id is ``finding_id`` so the rendered output is identifiable.
    ``round`` selects the file: round 1 is ``review-<N>.md`` and every later
    round is ``review-<N>.<round>.md``.
    """
    target = tmp_path / directory
    target.mkdir(parents=True, exist_ok=True)
    document = (
        "# PR #10 — Round 1 Review\n\n"
        "Header prose.\n\n"
        "---\n\n"
        "## Tier 1 — Blocking\n\n"
        f"### {finding_id} — Rename foo to bar **(BLOCKING)** — aie (1/1 aie)\n"
        "**Reference:** `src/sdlc/server.py:64`\n\n"
        "**Issue:** The symbol `foo` should be `bar`.\n\n"
        "**Remediation:**\n"
        "- [x] Rename `foo` to `bar`. *(Recommended.)*\n"
        "- [ ] Other: ________________________________________________\n\n"
        "**Touched commit:** `abc1234`\n\n"
        "## Tier 2 — Advisory\n\n"
        "## Cross-cutting decisions\n\nNone.\n"
    )
    name = f"review-{iteration}.md" if round == 1 else f"review-{iteration}.{round}.md"
    path = target / name
    path.write_text(document)
    return path


STATE = Path(".sdlc/iterate/issue-#40/state.json")


def load_state():
    return json.loads(STATE.read_text())


def edit_state(**changes):
    state = load_state()
    state.update(changes)
    STATE.write_text(json.dumps(state))


def write_round(tmp_path, *, round, blocking=True):
    """Write round ``round`` of review 1 for issue #40, with or without B1 open."""
    if blocking:
        path = write_review_doc(tmp_path, ".sdlc/reviews/issue-#40", 1, round=round)
    else:
        directory = tmp_path / ".sdlc/reviews/issue-#40"
        directory.mkdir(parents=True, exist_ok=True)
        name = "review-1.md" if round == 1 else f"review-1.{round}.md"
        path = directory / name
        path.write_text(
            "# Review\n\n## Tier 1 — Blocking\n\n## Tier 2 — Advisory\n\n"
            "## Cross-cutting decisions\n\nNone.\n"
        )
    return str(path.relative_to(tmp_path))

