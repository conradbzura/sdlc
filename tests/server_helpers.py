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


def patch_resolve_repo(mocker, repo):
    """Patch pr_state.resolve_repo to return ``repo`` for the duration of a test."""
    mocker.patch.object(pr_state, "resolve_repo", lambda: repo)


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
    path = target / f"review-{iteration}" / f"round-{round}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(document)
    return path


STATE = Path(".sdlc/iterate/issue-#40/state.json")

# The most characters `tools/list` may take as compact JSON. AGENTS.md states
# the same figure, and a test holds the two equal.
LISTING_BUDGET = 25_300


def load_state():
    return json.loads(STATE.read_text())


def edit_state(**changes):
    state = load_state()
    state.update(changes)
    STATE.write_text(json.dumps(state))


def write_round(tmp_path, *, round, blocking=True, deferral=False, pending=()):
    """Write round ``round`` of review 1 for issue #40, with or without B1 open.

    ``deferral`` makes B1 a ``defect`` escalated unconfirmed after repair, so
    it does not gate; ``pending`` adds ``(id, kind)`` entries to a
    ``## Pending confirmation`` section.
    """
    if blocking and not (deferral or pending):
        path = write_review_doc(tmp_path, ".sdlc/reviews/issue-#40", 1, round=round)
        return str(path.relative_to(tmp_path))
    directory = tmp_path / ".sdlc/reviews/issue-#40"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "review-1" / f"round-{round}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    if deferral or pending:
        finding = (
            "### B1 — Rename foo to bar **(BLOCKING)** — aie (1/1 aie)\n"
            "**Reference:** `src/sdlc/server.py:64`\n"
            "**Basis:** defect — `pytest` — 1 failed\n"
            "**Escalated:** unconfirmed after repair — pytest passed at abc1234; "
            "then pytest -k foo passed at abc1234\n\n"
            "**Issue:** The symbol `foo` should be `bar`.\n\n"
            "**Remediation:**\n"
            "- [x] Rename `foo` to `bar`. *(Recommended.)*\n"
            "- [ ] Other: ________________________________________________\n\n"
            "**Touched commit:** `abc1234`\n\n"
            if deferral
            else ""
        )
        ledger = (
            "## Pending confirmation\n\n"
            + "".join(f"- `{i}` — {kind} — evidence\n" for i, kind in pending)
            + "\n"
            if pending
            else ""
        )
        path.write_text(
            "# Review\n\n## Tier 1 — Blocking\n\n"
            + finding
            + "## Tier 2 — Advisory\n\n"
            + ledger
            + "## Cross-cutting decisions\n\nNone.\n"
        )
    else:
        path.write_text(
            "# Review\n\n## Tier 1 — Blocking\n\n## Tier 2 — Advisory\n\n"
            "## Cross-cutting decisions\n\nNone.\n"
        )
    return str(path.relative_to(tmp_path))

