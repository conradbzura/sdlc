"""The double-blind agreement check on the `nature` facet.

Two graders, each a fresh headless consolidator run with no access to the
other's answers, assign a nature to every distinct finding of the archived
chains from the taxonomy legend the consolidator reads
(`src/sdlc/nature-taxonomy.md`). Each grader sees the findings in its own
shuffled order. `agreement` then measures, per category, how often the two
reproduce each other.
"""

from __future__ import annotations

import json
import random
import re
import subprocess
from collections import Counter
from pathlib import Path

from sdlc import pr_state

from . import chains

# A category whose positive specific agreement falls below this is dropped
# from the taxonomy (the issue's "about 80%").
THRESHOLD = 0.8

# Fewer assignments than this, across both graders, cannot measure a
# category: one disagreement moves it by tens of points.
MIN_SUPPORT = 6

_ISSUE_CHARS = 1500

_INSTRUCTIONS = """You are the consolidator of a code review. For each finding below, assign its nature: exactly one value from the legend, settled by what the repair changes. A finding is about the code it cites at the time of the review; read its title, reference, issue and selected remediation.

{legend}

Answer with one JSON object and nothing else: keys are the finding keys exactly as given, values are a legend value (`none` when no category fits). Every key must appear once.

Findings:

{findings}
"""


def legend(taxonomy: Path = pr_state.NATURE_TAXONOMY_PATH) -> str:
    """Return the taxonomy legend between its markers, without them."""
    text = taxonomy.read_text()
    start = text.index("<!-- nature-taxonomy:begin -->") + len("<!-- nature-taxonomy:begin -->")
    end = text.index("<!-- nature-taxonomy:end -->")
    return text[start:end].strip()


def values(taxonomy: Path = pr_state.NATURE_TAXONOMY_PATH) -> tuple[str, ...]:
    """Return the values a taxonomy file defines, ``none`` last."""
    return (*pr_state.nature_values(taxonomy), pr_state.NATURE_NONE)


def items(chain_list: list[chains.Chain]) -> list[dict]:
    """Return one grading item per distinct finding of ``chain_list``."""
    out = []
    for chain in chain_list:
        for finding in chains.distinct_findings(chain):
            out.append(
                {
                    "key": f"{chain.key}.{finding.id}",
                    "title": finding.title,
                    "severity": finding.severity,
                    "reference": finding.reference,
                    "issue": finding.issue[:_ISSUE_CHARS],
                    "remediation": selected_remediation(finding.remediation),
                }
            )
    return out


def selected_remediation(remediation: str) -> str:
    """Return the pre-selected (``[x]``) options of a remediation checklist, else all of it."""
    chosen = [line.strip() for line in remediation.splitlines() if re.match(r"\s*-\s*\[x\]", line, re.I)]
    return "\n".join(chosen) if chosen else remediation.strip()[:_ISSUE_CHARS]


def prompt(batch: list[dict], seed: int, taxonomy: Path = pr_state.NATURE_TAXONOMY_PATH) -> str:
    """Return a grader's prompt for ``batch``, shuffled with ``seed``."""
    order = list(batch)
    random.Random(seed).shuffle(order)
    body = "\n\n".join(
        f"### {item['key']}\n- Title: {item['title']}\n- Severity: {item['severity']}\n"
        f"- Reference: {item['reference']}\n- Issue: {item['issue']}\n- Selected remediation: {item['remediation']}"
        for item in order
    )
    return _INSTRUCTIONS.format(legend=legend(taxonomy), findings=body)


def parse_answer(text: str, keys: list[str], allowed: tuple[str, ...] | None = None) -> dict[str, str]:
    """Return a grader's answer as ``key → value``.

    A key it left out, or answered outside ``allowed`` (the shipped
    taxonomy's values by default), reads ``missing``; so does every key of
    an answer that holds no valid JSON object.
    """
    start, end = text.find("{"), text.rfind("}")
    try:
        data = json.loads(text[start : end + 1]) if start != -1 and end > start else {}
    except json.JSONDecodeError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    allowed = allowed or values()
    answer = {}
    for key in keys:
        value = str(data.get(key, "")).strip().strip("`").lower()
        answer[key] = value if value in allowed else "missing"
    return answer


def grade(
    batch: list[dict],
    seed: int,
    model: str = "opus",
    cwd: Path | None = None,
    taxonomy: Path = pr_state.NATURE_TAXONOMY_PATH,
) -> str:
    """Run one blind grader over ``batch`` with the headless CLI and return its raw answer.

    No built-in tools, so it cannot read the repository or the rounds; run it
    from a ``cwd`` outside the repository so no project instructions load
    either. User-level instructions, auto-memory, hooks and user-scope MCP
    servers still load, the same for every grader; ``--bare`` and
    ``--strict-mcp-config`` would exclude them.
    """
    result = subprocess.run(
        ["claude", "-p", "--model", model, "--tools", ""],
        input=prompt(batch, seed, taxonomy),
        capture_output=True,
        text=True,
        cwd=cwd,
        check=True,
    )
    return result.stdout


def agreement(a: dict[str, str], b: dict[str, str], categories: tuple[str, ...] | None = None) -> dict:
    """Return the agreement between two graders' answers over their common keys.

    Per category: ``a`` and ``b`` (how often each grader assigned it),
    ``both`` (keys both assigned it), ``psa`` — positive specific agreement,
    ``2·both / (a + b)``, the symmetric form of "the second grader
    reproduced it N of M times" — and ``measured`` (support ≥
    `MIN_SUPPORT`). Overall: raw agreement and Cohen's kappa over the
    ``n`` keys both graders answered, ``unanswered`` (the keys at least one
    left ``missing``, which count toward neither), plus the reconciled
    level per key (``unanimous`` or ``split``, ``missing`` when either
    grader left it out).
    """
    keys = sorted(set(a) & set(b))
    counts_a = Counter(a[k] for k in keys)
    counts_b = Counter(b[k] for k in keys)
    categories = categories or values()
    per = {}
    for category in categories:
        both = sum(1 for k in keys if a[k] == b[k] == category)
        total = counts_a[category] + counts_b[category]
        per[category] = {
            "a": counts_a[category],
            "b": counts_b[category],
            "both": both,
            "psa": (2 * both / total) if total else None,
            "measured": total >= MIN_SUPPORT,
        }
    answered = [k for k in keys if "missing" not in (a[k], b[k])]
    n = len(answered)
    answered_a = Counter(a[k] for k in answered)
    answered_b = Counter(b[k] for k in answered)
    observed = sum(1 for k in answered if a[k] == b[k]) / n if n else 0.0
    expected = sum(answered_a[c] * answered_b[c] for c in set(answered_a) | set(answered_b)) / (n * n) if n else 0.0
    kappa = (observed - expected) / (1 - expected) if expected < 1 else 1.0
    levels = {
        k: "missing" if "missing" in (a[k], b[k]) else "unanimous" if a[k] == b[k] else "split" for k in keys
    }
    return {
        "n": n,
        "unanswered": len(keys) - n,
        "observed": observed,
        "kappa": kappa,
        "per_category": per,
        "levels": levels,
    }


def dropped(stats: dict, threshold: float = THRESHOLD) -> list[str]:
    """Return the measured categories whose agreement falls below ``threshold``."""
    return [
        category
        for category, row in stats["per_category"].items()
        if category != pr_state.NATURE_NONE and row["measured"] and row["psa"] is not None and row["psa"] < threshold
    ]


def confusions(a: dict[str, str], b: dict[str, str], top: int = 12) -> list[tuple[str, str, int]]:
    """Return the most frequent unordered disagreement pairs."""
    pairs = Counter(tuple(sorted((a[k], b[k]))) for k in set(a) & set(b) if a[k] != b[k])
    return [(x, y, n) for (x, y), n in pairs.most_common(top)]


def reconciled(a: dict[str, str], b: dict[str, str]) -> dict[str, str]:
    """Return the agreed nature per key, ``unassigned`` where the graders split."""
    return {k: a[k] if a[k] == b[k] and a[k] != "missing" else pr_state.NATURE_UNASSIGNED for k in set(a) & set(b)}
