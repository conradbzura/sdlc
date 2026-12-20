"""A spike-local `sdlc` MCP server with the server-mediated release tools added.

It imports the shipped server unchanged and registers four more tools on the
same `FastMCP` instance, so a client configured with this entry point sees
every shipped `sdlc_*` tool plus:

- `sdlc_spike_register` — the dispatcher registers a round: the round
  document, the seeded document, and each reviewer's id, role and seeded ids.
  Returns the round token.
- `sdlc_review_submit` — a reviewer submits its phase-1 findings; the server
  records them with a hash and a timestamp and only then returns that
  reviewer's seeded subset and the phase-2 instructions.
- `sdlc_review_dispose` — a reviewer submits its disposition block; refused
  while its phase-1 findings are not on record.
- `sdlc_review_dispatch` — the consolidator reads the dispatch record.

Run with ``uv run --project <worktree> python -m spikes.iterate_orchestrator.release_server``
from the directory under review (the server resolves `.sdlc/reviews` from its
working directory, as the shipped one does).
"""

from __future__ import annotations

import json
from pathlib import Path

from sdlc.server import mcp

from spikes.iterate_orchestrator.release import Refused, Registry, is_round_document


def _registry(document: str) -> Registry:
    """Return the registry for a round document of a review of the cwd.

    `_locate` finds a round by globbing
    ``.sdlc/reviews/*/review-*/dispatch/<token>`` from the working directory,
    so a document anywhere else would register a round no later call can
    find: it is refused here instead.
    """
    path = Path(document)
    if not is_round_document(path):
        raise Refused(
            f"Refused (document): {document} is not a round document "
            ".sdlc/reviews/<target>/review-<#>/round-<k>.md of the working directory"
        )
    return Registry(path.parent)


@mcp.tool()
async def sdlc_spike_register(document: str, reviewers: list[dict], seeded_document: str | None = None) -> str:
    """Register a review round's dispatch before spawning any reviewer (spike).

    Call once per round, after the round's `Review document:` path is known and
    before the first reviewer is spawned. Brief each reviewer with its
    `reviewer` id and the returned token, never with seeded text: the server
    releases each reviewer's seeded subset only in reply to its phase-1
    submission.

    Args:
        document: The round's `Review document:` path.
        reviewers: `[{"reviewer": "<id>", "role": "<stem>", "seeded_ids": ["B1", ...]}]`.
        seeded_document: The `Seeded document:` path on a re-review; omit on a fresh round.
    """
    try:
        token = _registry(document).register(document, seeded_document, reviewers)
    except Refused as exc:
        return str(exc)
    return f"Round token: {token}"


@mcp.tool()
async def sdlc_review_submit(token: str, reviewer: str, findings: str) -> str:
    """Submit your phase-1 findings; the reply carries your phase-2 task (spike).

    Call exactly once, when your own review is finished, with every finding
    you are returning, individually addressable. The server records them, and
    only then returns the seeded findings routed to you and the instructions
    for judging them. Submit `none` if you found nothing.
    """
    try:
        return _locate(token).submit(token, reviewer, findings)
    except Refused as exc:
        return str(exc)


@mcp.tool()
async def sdlc_review_dispose(token: str, reviewer: str, dispositions: str) -> str:
    """Submit your disposition block for the seeded findings (spike).

    Refused until your phase-1 findings are on record through
    `sdlc_review_submit`.
    """
    try:
        return _locate(token).dispose(token, reviewer, dispositions)
    except Refused as exc:
        return str(exc)


@mcp.tool()
async def sdlc_review_dispatch(token: str) -> str:
    """Return a round's dispatch record: each reviewer's seeded ids and phase records (spike).

    The consolidator reads this instead of reconstructing who was sent what
    from its own context.
    """
    try:
        return json.dumps(_locate(token).dispatch(token), indent=2)
    except Refused as exc:
        return str(exc)


def main() -> None:
    mcp.run()


def _locate(token: str) -> Registry:
    for match in Path(".sdlc/reviews").glob(f"*/review-*/dispatch/{token}/round.json"):
        return Registry(match.parents[2])
    raise Refused(f"Refused (token): no round is registered under {token!r}")


if __name__ == "__main__":
    main()
