"""The no-MCP fallback for server-mediated release: the same registry, behind a command line.

Issue #56 sketches the fallback as a file mailbox, a Bash call that writes the
phase-1 file and waits for the seeded set to appear. The wait turns out to be
unnecessary: the release is a pure function of the dispatch record on disk,
so the reviewer's own Bash call can run it, exactly as the MCP tool does. One
call records phase 1 and prints the seeded subset; nothing has to be awake on
the other side.

    python -m spikes.iterate_orchestrator.mailbox register <review dir> <document> <seeded document|-> < reviewers.json
    python -m spikes.iterate_orchestrator.mailbox submit  <review dir> <token> <reviewer> < phase1.md
    python -m spikes.iterate_orchestrator.mailbox dispose <review dir> <token> <reviewer> < dispositions.txt
    python -m spikes.iterate_orchestrator.mailbox dispatch <review dir> <token>
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from spikes.iterate_orchestrator.release import Refused, Registry


_ARITY = {"register": 2, "submit": 2, "dispose": 2, "dispatch": 1}
_MODULE = "python -m spikes.iterate_orchestrator.mailbox"


def main(argv: list[str]) -> int:
    if not argv or argv[0] not in _ARITY or len(argv) != _ARITY[argv[0]] + 2:
        if argv and argv[0] not in _ARITY:
            print(f"unknown command {argv[0]}", file=sys.stderr)
        print(__doc__.strip().split("\n\n")[-1], file=sys.stderr)
        return 2
    command, review_dir, *rest = argv
    registry = Registry(Path(review_dir))
    try:
        if command == "register":
            document, seeded = rest
            try:
                reviewers = json.load(sys.stdin)
            except json.JSONDecodeError as exc:
                raise Refused(f"Refused (reviewers): stdin is not a JSON reviewer list: {exc}") from exc
            print(registry.register(document, None if seeded == "-" else seeded, reviewers))
        elif command == "submit":
            token, reviewer = rest
            dispose_with = f"`{_MODULE} dispose {review_dir} {token} {reviewer} < dispositions.txt`"
            print(registry.submit(token, reviewer, sys.stdin.read(), dispose_with))
        elif command == "dispose":
            token, reviewer = rest
            submit_with = f"`{_MODULE} submit {review_dir} {token} {reviewer} < phase1.md`"
            print(registry.dispose(token, reviewer, sys.stdin.read(), submit_with))
        else:
            (token,) = rest
            print(json.dumps(registry.dispatch(token), indent=2))
    except Refused as exc:
        print(exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
