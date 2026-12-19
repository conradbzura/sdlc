"""Render a round orchestrator's prompt from the run's records.

    python -m spikes.iterate_orchestrator.prompts orchestrator <state.json> --pr <PR> [--skill <iterate.md>]

Everything the prompt carries comes from disk: the issue from the state
file's path, the review number and roles from the last recorded round
document, the push policy and the last verdict from the state, and the
iterate skill's Invariants, Escalation and step 7 verbatim from `iterate.md`.
A fresh orchestrator rendered after a dead one therefore receives the same
prompt, which is what makes the driver's resume rule free.
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

from sdlc import pr_state

HERE = Path(__file__).resolve().parent
ITERATE = HERE.parents[1] / "src" / "sdlc" / "skills" / "iterate.md"


def iterate_rules(skill: Path = ITERATE) -> str:
    """Return iterate.md's Invariants, Escalation and step 7 sections, verbatim."""
    text = skill.read_text()
    sections = []
    for pattern in (r"^## Invariants\n.*?(?=^## )", r"^## Escalation\n.*?(?=^## )", r"^### 7\. .*?(?=^### 8\. )"):
        match = re.search(pattern, text, re.M | re.S)
        if match is None:
            raise ValueError(f"iterate.md has no section matching {pattern!r}")
        sections.append(match.group(0).strip())
    return "\n\n".join(sections)


def verdict_lines(verdict: dict) -> str:
    """Return a recorded verdict's head line and its `Gating:`, `Revert:` and debt lines."""
    head = verdict.get("verdict", "?")
    if verdict.get("condition"):
        head = f"stop: {verdict['condition']} — {verdict.get('detail', '')}"
    lines = [head]
    if verdict.get("gating"):
        lines.append(f"Gating: {', '.join(verdict['gating'])}")
    for plan in verdict.get("reverts", []):
        # Parallels `server.sdlc_iterate_round`'s `Revert:` line, which renders the same plan.
        lines.append(
            f"Revert: {plan['commit']} — {plan['guard']}: it remediated "
            f"{plan['finding']} and caused {', '.join(plan['regressions'])}"
        )
    if verdict.get("debt"):
        lines.append(f"Remaining debt (advisories no longer gate): {', '.join(verdict['debt'])}")
    return "\n".join(lines)


def fill(template: str, values: dict[str, str]) -> str:
    """Replace every ``{KEY}`` placeholder in ``template`` in one pass.

    One pass, so a value carrying a placeholder (a verdict's free-text detail,
    a ``--var`` value) is inserted verbatim and never substituted again.
    Raises `ValueError` naming any placeholder ``values`` does not supply,
    rather than leaving it in the prompt.
    """
    unknown = sorted(set(re.findall(r"\{([A-Z_]+)\}", template)) - set(values))
    if unknown:
        raise ValueError(f"no value for placeholder(s): {', '.join(unknown)}")
    return re.sub(r"\{([A-Z_]+)\}", lambda match: values[match.group(1)], template)


def orchestrator(state_path: Path, pr: str, root: Path | None = None, skill: Path = ITERATE) -> str:
    root = root or state_path.parents[3]
    state = json.loads(state_path.read_text())
    if not state.get("rounds"):
        raise ValueError("no round is recorded yet: round 1 runs in the main thread (iterate.md step 6)")
    issue = re.search(r"issue-#(\d+)", state_path.as_posix())
    if issue is None:
        raise ValueError(f"cannot read the issue number from {state_path}: no `issue-#<N>` segment")
    last = state["rounds"][-1]
    document = root / last["document"]
    roles = list(pr_state.parse_composition_models(document)) or ["general-purpose"]
    review = pr_state.iteration_of(document)
    if review is None:
        raise ValueError(f"cannot read the review number from {last['document']}: not a `review-<#>/round-<k>.md` path")
    values = {
        "ISSUE": issue.group(1),
        "PR": pr,
        "STATE": state_path.as_posix(),
        "VERDICT": verdict_lines(last["verdict"]),
        "REVIEW": last["document"],
        "REVIEW_NUMBER": str(review),
        "ROLES": json.dumps(roles),
        "PUSH": state["push"],
        "ITERATE_RULES": iterate_rules(skill),
    }
    return fill((HERE / "orchestrator.md").read_text(), values)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("orchestrator",))
    parser.add_argument("state", type=Path)
    parser.add_argument("--pr", required=True)
    parser.add_argument("--skill", type=Path, default=ITERATE)
    args = parser.parse_args()
    print(orchestrator(args.state, args.pr, skill=args.skill))


if __name__ == "__main__":
    main()
