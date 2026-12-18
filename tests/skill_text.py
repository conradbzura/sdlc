"""Shared fixtures for the review-skill suites.

Not a test module: it holds the constants and text helpers that both the
document-assertion suite in `tests/` and the subprocess suite in
`tests/integration/` read. The test guide requires routines exercised by
integration tests to live outside a `test_`-prefixed file so pytest does not
collect them, and these are read by both suites besides.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest


SKILL = Path(__file__).resolve().parents[1] / "src/sdlc/skills/review.md"


RATIONALE = Path(__file__).resolve().parents[1] / "src/sdlc/review-rationale.md"


AGENTS = Path(__file__).resolve().parents[1] / "src/sdlc/AGENTS.md"


TAXONOMY = Path(__file__).resolve().parents[1] / "src/sdlc/nature-taxonomy.md"


def taxonomy_block() -> str:
    """Return the nature taxonomy's marked block, markers included."""
    text = TAXONOMY.read_text()
    start = text.index("<!-- nature-taxonomy:begin -->")
    end = text.index("<!-- nature-taxonomy:end -->") + len("<!-- nature-taxonomy:end -->")
    return text[start:end]


EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"


GIT_ENV = {
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_SYSTEM": "/dev/null",
}


def _skill_text() -> str:
    return SKILL.read_text()


def _section(text: str, heading: str) -> str:
    """Return the body of the section introduced by `heading`."""
    start = text.index(heading)
    nxt = text.find("\n### ", start + len(heading))
    end = nxt if nxt != -1 else len(text)
    return text[start:end]


def _line(text: str, prefix: str) -> str:
    """Return the single line starting with `prefix`.

    Markdown prose here is never hard-wrapped, so a block-level element is one
    line and can be asserted on without a section scan picking up its
    neighbours.
    """
    return next(line for line in text.splitlines() if line.startswith(prefix))


def _bash_blocks(text: str) -> list[str]:
    """Return every ```bash fenced block in `text`, in order.

    The closing fence is anchored to the start of a line. A block whose body
    legitimately contains a backtick run — an awk program matching Markdown
    fences, say — would otherwise be truncated at that run, and the tests that
    EXECUTE these blocks would then run a fragment.
    """
    return re.findall(
        r"^[ \t]*```bash\n(.*?)^[ \t]*```", text, flags=re.DOTALL | re.MULTILINE
    )


def _fill_meta(script: str, round: int = 1) -> str:
    """Fill the metadata placeholders as a PATHS-mode agent is told to.

    Every field whose placeholder says to omit the whole line is dropped,
    rather than named one by one — that is the instruction the block carries
    inline, so following it generically keeps this helper from silently
    diverging when a field is added.
    """
    script = re.sub(
        r'^\s*"[a-z_]+": <[^>]*omit this WHOLE LINE[^>]*>,?\n',
        "",
        script,
        flags=re.MULTILINE,
    )
    script = script.replace("<pr|paths>", "paths")
    script = script.replace("<Review round>", str(round))
    return re.sub(r"<true\|false[^>]*>", "false", script)


def _metadata_script(metadata: str, round: int = 1) -> str:
    """The step-2 metadata block, extracted verbatim and pointed at `metadata`."""
    section = _section(_skill_text(), "#### Record the reviewed state (all modes)")
    blocks = _bash_blocks(section)
    assert len(blocks) == 1, f"expected 1 metadata block, found {len(blocks)}"
    script = "set -e\n" + blocks[0]
    # Fail loudly if the extraction drifted off the block the prose describes.
    assert "git read-tree --empty" in script
    assert '":(exclude,top)$excl"' in script
    assert 'meta="<Review metadata>"' in script, "the metadata placeholder moved"
    script = _fill_meta(script.replace("<Review metadata>", metadata), round)
    return script + '\necho "TREE=$tree"\necho "BASE=$base"\n'


def _overwrite_guard_script(directory: str, document: str) -> str:
    """The step-10 guard that refuses to write over an existing document."""
    section = _section(_skill_text(), "### 10. Write the review document")
    blocks = [b for b in _bash_blocks(section) if "refusing to overwrite" in b]
    assert len(blocks) == 1, f"expected 1 guard block, found {len(blocks)}"
    script = blocks[0].replace("<Review document directory>", directory)
    return script.replace("<Review document>", document) + "\necho PROCEED\n"


ITERATE_BEGIN = "<!-- iterate:begin -->"


ITERATE_END = "<!-- iterate:end -->"


def _iterate_depths(text: str) -> list[tuple[str, int]]:
    """Pair each line of `text` with the iterate-fence depth after it.

    A marker line carries the depth it leaves behind, so a closer that runs
    ahead of its opener shows as a negative depth rather than being skipped.
    """
    pairs, depth = [], 0
    for line in text.splitlines():
        if line.strip() == ITERATE_BEGIN:
            depth += 1
        elif line.strip() == ITERATE_END:
            depth -= 1
        pairs.append((line, depth))
    return pairs


def _pin_block() -> str:
    """The single step-8 block that verifies a `defect` close by its pin."""
    section = _section(_skill_text(), "### 8. Consolidate the findings")
    blocks = [b for b in _bash_blocks(section) if "git archive" in b]
    assert len(blocks) == 1, f"expected 1 pin block, found {len(blocks)}"
    return blocks[0]


def _pin_script(
    raised_tree: str, pin_files: str = "pin.sh", pin_command: str = "bash pin.sh"
) -> str:
    """The step-8 block that verifies a `defect` close by its pin.

    Extracted verbatim, with its placeholders filled: it materializes the
    raised tree, overlays the pin files from HEAD, and runs the pin there and
    at HEAD.
    """
    script = (
        _pin_block()
        .replace("<raised tree>", raised_tree)
        .replace("<pin files>", pin_files)
        .replace("<pin command>", pin_command)
    )
    assert not re.search(r"<(raised tree|pin files|pin command)>", script)
    assert "git cat-file -e" in script
    return script


def _field(output: str, name: str) -> str:
    match = re.search(rf"^{name}=(.*)$", output, flags=re.MULTILINE)
    assert match is not None, f"{name} missing from:\n{output}"
    return match.group(1).strip()


STEP7 = "### 7. Dispatch reviewer subagents (N per role)"
# A re-review's half of step 7 is the register phase, returned by
# `sdlc_review_register`, under a heading of its own.
STEP7_REREVIEW = "### 7. Dispatch reviewer subagents — the re-review protocol"


def _step7(text: str | None = None) -> str:
    """Return step 7 of ``text`` (the skill file by default), both halves of it."""
    text = _skill_text() if text is None else text
    halves = [_section(text, STEP7)]
    if STEP7_REREVIEW in text:
        halves.append(_section(text, STEP7_REREVIEW))
    return "\n".join(halves)


def _step8() -> str:
    return _section(_skill_text(), "### 8. Consolidate the findings")


def _invariants() -> str:
    return _section(_skill_text(), "## Invariants")


def _step9() -> str:
    return _section(_skill_text(), "### 9. Finalize the consolidated document")


def _scope_section() -> str:
    return _section(_skill_text(), "## Context and scope")


def _step2() -> str:
    return _section(_skill_text(), "### 2. Acquire the review targets")
