"""What the main thread reads between rounds: the run's records, never an orchestrator's prose.

    python -m spikes.iterate_orchestrator.relay <state.json>

Prints the status line the main thread relays to the user after each
orchestrator hands back: the run's status, the rounds recorded, the last
round's verdict as `sdlc_iterate_round` recorded it (verdict, gating ids,
revert plans, debt, confirmations, latent ids, notes), the escalation if
the run stopped, and the pass line of the last round document. This is auto-optimize's
`status --brief`: an orchestrator that dies, or one whose hand-back is
garbled, leaves the main thread with exactly this, which is all it needs to
decide the next step or start a fresh orchestrator.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

from spikes.iterate_orchestrator.prompts import verdict_lines


def relay(state_path: Path, root: Path | None = None) -> str:
    root = root or state_path.parents[3]
    state = json.loads(state_path.read_text())
    rounds = state.get("rounds", [])
    lines = [f"Status: {state['status']} — {len(rounds)} round(s) recorded"]
    if rounds:
        last = rounds[-1]
        verdict = last.get("verdict", {})
        head, *rest = verdict_lines(verdict).splitlines()
        lines.append(f"Round {len(rounds)}: {last['document']} — {head}")
        lines.extend(rest)
        for item in verdict.get("confirm", []):
            lines.append(f"Confirm: {item.get('id')} — {item.get('how')}")
        if verdict.get("latent"):
            lines.append(f"Recall: {', '.join(verdict['latent'])}")
        for note in verdict.get("notes", []):
            lines.append(f"Note: {note}")
        passline = _pass_line(root / last["document"])
        if passline:
            lines.append(passline)
    if state.get("escalation"):
        esc = state["escalation"]
        lines.append(f"Escalated: {esc.get('reason')} — resume at {esc.get('resume_step')}: {esc.get('detail', '')}")
    if state.get("to_confirm"):
        lines.append(f"Awaiting the batched confirmation: {', '.join(c['id'] for c in state['to_confirm'])}")
    return "\n".join(lines)


def _pass_line(document: Path) -> str | None:
    if not document.exists():
        return None
    for line in document.read_text().splitlines():
        # Parallels `pr_state._PASS_LINE`, which yields the pass number; the relay prints the whole line.
        if re.match(r"\*\*Pass \d+\*\*", line):
            return line
    return None


if __name__ == "__main__":
    print(relay(Path(sys.argv[1])))
