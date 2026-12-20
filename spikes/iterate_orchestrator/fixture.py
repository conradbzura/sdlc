"""A small local repository with planted defects, for running review rounds without GitHub.

``build`` creates a git repository holding ``inventory.py`` (five planted
defects) and a ``.sdlc/config.json`` mapping it to the `general-purpose` role.
``seed`` writes a hand-made round-1 paths-mode review document naming three of
the defects, for probes that need a seeded set without paying for a fresh
round. ``gate`` records issue #1's up-front gate in the fixture, run from
inside it so the server resolves `.sdlc/` there. ``patch <n> [--remediates <id>,<id>]`` applies scripted remediation
``n`` and commits it with a ``Remediates:`` trailer, so two hosting arms see
the same code at every round. Remediation 1 fixes the `page` slice;
remediation 2 guards `average` against an empty inventory and copies the
`items` argument instead of aliasing the shared mutable default.

    python -m spikes.iterate_orchestrator.fixture build <dir>
    python -m spikes.iterate_orchestrator.fixture seed <dir>
    python -m spikes.iterate_orchestrator.fixture gate <dir>
    python -m spikes.iterate_orchestrator.fixture patch <dir> 1 --remediates B1
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

from sdlc import pr_state

INVENTORY = '''"""A tiny in-memory inventory."""


class Inventory:
    def __init__(self, items={}):
        self.items = items

    def add(self, name, quantity):
        self.items[name] = self.items.get(name, 0) + quantity

    def remove(self, name, quantity):
        try:
            self.items[name] -= quantity
        except Exception:
            pass

    def page(self, number, size=10):
        names = sorted(self.items)
        start = number * size
        return names[start : start + size + 1]

    def average(self):
        return sum(self.items.values()) / len(self.items)
'''

PATCHES = {
    1: [
        ("return names[start : start + size + 1]", "return names[start : start + size]"),
    ],
    2: [
        (
            "        return sum(self.items.values()) / len(self.items)\n",
            "        if not self.items:\n            return 0.0\n        return sum(self.items.values()) / len(self.items)\n",
        ),
        # Copy rather than re-sign: a changed `__init__` signature is a
        # public-contract change, which `sdlc_iterate_check`'s scope check
        # escalates (the first pair of cost runs stopped there).
        ("        self.items = items", "        self.items = dict(items)"),
    ],
}

SEEDED = """# inventory — Round 1 Review

**Pass 1** — 2 blocking, 1 advisory, 0 incidental open. Closed 0, rejected 0, added 3, carried unexamined 0 this pass.

Generated from a `1`-reviewer review of paths `inventory.py`. Composition: `1` reviewer(s) per role across role(s) `general-purpose` (`1 × 1` reviewer subagents total). Findings are deduped within each role, merged across roles, and grouped by severity tier (blocking first).

**Retired ids** — none.

**Scope** — per role:

- `general-purpose` — globs `**/*`; in scope `inventory.py`

---

## Tier 1 — Blocking

### B1 — `page` returns one name too many **(BLOCKING)** — general-purpose / 1/1
**Reference:** `inventory.py:20`
**Basis:** judgement — the slice end is `start + size + 1`
**Subsystem:** unresolved (no subsystems map)
**Nature:** correctness

**Issue:** `page(number, size)` slices `names[start : start + size + 1]`, so every page holds `size + 1` names and consecutive pages overlap by one.

**Remediation:**
- [x] Slice `names[start : start + size]`. *(Recommended — a page holds `size` names.)*
- [ ] Other: ________________________________________________

---

### B2 — `average` divides by zero on an empty inventory **(BLOCKING)** — general-purpose / 1/1
**Reference:** `inventory.py:23`
**Basis:** judgement — `len(self.items)` is zero for a new inventory
**Subsystem:** unresolved (no subsystems map)
**Nature:** error-handling

**Issue:** `average()` returns `sum(...) / len(self.items)` with no guard, so `Inventory().average()` raises `ZeroDivisionError`.

**Remediation:**
- [x] Return `0.0` when the inventory is empty. *(Recommended — an empty inventory has no average quantity to report.)*
- [ ] Other: ________________________________________________

---

## Tier 2 — Advisory

### A1 — mutable default argument shares one dict between inventories — general-purpose / 1/1
**Reference:** `inventory.py:5`
**Basis:** judgement — `def __init__(self, items={})`
**Subsystem:** unresolved (no subsystems map)
**Nature:** correctness

Every `Inventory()` built without `items` shares the same dict, so adding to one adds to all.
- [x] Default to `None` and copy: `self.items = dict(items or {})`. *(Recommended — no shared state.)*
- [ ] Other: ________________________________________________

---

## Rejected in earlier passes

none

## Pass 1 — cross-cutting decisions

none
"""


def build(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=False)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.name", "fixture")
    _git(root, "config", "user.email", "fixture@example.invalid")
    (root / "inventory.py").write_text(INVENTORY)
    (root / ".sdlc").mkdir()
    (root / ".sdlc" / "config.json").write_text(
        json.dumps({"guide-map": {"role": {"**/*": ["general-purpose"]}}}, indent=2) + "\n"
    )
    (root / ".gitignore").write_text(".sdlc/reviews/\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "feat: Add the inventory")


def seed(root: Path) -> Path:
    path = pr_state.round_path(root / ".sdlc" / "reviews" / "inventory", 1, 1)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(SEEDED)
    return path


def patch(root: Path, number: int, remediates: list[str] | None = None) -> None:
    source = root / "inventory.py"
    text = source.read_text()
    for old, new in PATCHES[number]:
        if old not in text:
            raise SystemExit(f"patch {number}: {old!r} not found")
        text = text.replace(old, new)
    source.write_text(text)
    message = f"fix: Apply scripted remediation {number}"
    if remediates:
        message += f"\n\nRemediates: {', '.join(remediates)}"
    _git(root, "commit", "-q", "-am", message)


_GATE = (
    "import asyncio\n"
    "from sdlc import server\n"
    "print(asyncio.run(server.sdlc_iterate_gate(1, approved_files=['inventory.py'], wall_clock='2h')), end='')\n"
)


def gate(root: Path) -> str:
    """Record the up-front gate for issue #1 in ``root``, as the main thread would after the user approved it.

    It runs in a child process started in ``root``, because `sdlc.server`
    reads `.sdlc/` from the working directory when it is imported; the
    caller's working directory and imports are left untouched.
    """
    result = subprocess.run([sys.executable, "-c", _GATE], cwd=root, check=True, capture_output=True, text=True)
    return result.stdout


def main(argv: list[str]) -> None:
    parser = argparse.ArgumentParser(prog="python -m spikes.iterate_orchestrator.fixture")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("build", "seed", "gate"):
        commands.add_parser(name).add_argument("root", type=Path)
    patching = commands.add_parser("patch")
    patching.add_argument("root", type=Path)
    patching.add_argument("number", type=int, choices=sorted(PATCHES))
    patching.add_argument(
        "--remediates", type=_ids, help="comma-separated finding ids for the commit's `Remediates:` trailer"
    )
    args = parser.parse_args(argv)
    if args.command == "build":
        build(args.root)
    elif args.command == "seed":
        print(seed(args.root))
    elif args.command == "gate":
        print(gate(args.root))
    else:
        patch(args.root, args.number, args.remediates)


def _ids(value: str) -> list[str]:
    """Parse ``--remediates``: a non-empty id list, so an empty value cannot drop the trailer."""
    ids = [item.strip() for item in value.split(",")]
    if not all(ids):
        raise argparse.ArgumentTypeError(f"expected comma-separated finding ids, got {value!r}")
    return ids


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


if __name__ == "__main__":
    main(sys.argv[1:])
