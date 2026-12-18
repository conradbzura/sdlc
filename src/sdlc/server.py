"""SDLC MCP server — exposes pipeline skills as MCP tools and guides as resources."""

import hashlib
import json
import re
from pathlib import Path
from typing import Literal

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from pydantic import ValidationError

from sdlc import attribution, facets, guides, ledger, pr_state
from sdlc import iterate as iterate_state

PACKAGE_DIR = Path(__file__).resolve().parent
SKILLS_DIR = PACKAGE_DIR / "skills"
AGENTS_MD_PATH = PACKAGE_DIR / "AGENTS.md"
ROLE_TEMPLATE_PATH = PACKAGE_DIR / "role-template.md"
REVIEW_TEMPLATE_PATH = PACKAGE_DIR / "review-template.md"
REVIEW_RATIONALE_PATH = PACKAGE_DIR / "review-rationale.md"

_state = guides.load_state(cwd=Path.cwd(), package_dir=PACKAGE_DIR)

class Refusal(ValueError):
    """A call refused for its arguments or its order, rendered as a tool error.

    The first line is stable — `Refused (<code>): <subject>` — so a caller
    can tell a refusal from an escalation by its shape. After it come the
    part of the instructions that governs the refusal and the call that
    gives more, then the instruction to retry once — or, for a code in
    `ESCALATES`, that retrying does not help. A ``ValueError`` so the
    callers that already expect one, and the tests that call a tool
    function directly, keep working.
    """

    # Every code a refusal may carry; the iterate skill and AGENTS.md list
    # the same set, and the constructor rejects any other.
    CODES = frozenset({
        "missing-arguments", "invalid-arguments", "invalid-findings",
        "invalid-document", "not-a-round-document", "review-selector",
        "one-target", "verify-target", "not-frozen", "no-round",
    })
    # Codes that depend on the review on disk rather than on the call, so a
    # corrected call cannot clear them: the loop escalates them to the user.
    ESCALATES = frozenset({"verify-target"})
    RETRY = "Correct the call and retry once; a second refusal is reported, not retried."
    ESCALATE = (
        "Retrying the same call will not clear this refusal: inside sdlc_iterate, "
        "escalate it; otherwise report it to the user."
    )
    LIMIT = 1_500
    # The subject and the `Next:` call are cut to these, so the governing
    # text keeps some room and the `Next:` line, the one part a refusal must
    # never lose, always fits.
    SUBJECT_LIMIT = 600
    NEXT_LIMIT = 300

    def __init__(self, code: str, subject: str, governs: str, next_call: str) -> None:
        if code not in self.CODES:
            raise ValueError(f"unknown refusal code {code!r}; Refusal.CODES lists the codes")
        self.code = code
        self.subject = subject
        self.governs = governs
        self.next_call = next_call
        super().__init__(self.render())

    def render(self) -> str:
        subject = _clip(self.subject, self.SUBJECT_LIMIT)
        head = f"Refused ({self.code}): {subject}"
        closing = self.ESCALATE if self.code in self.ESCALATES else self.RETRY
        tail = f"\nNext: {_clip(self.next_call, self.NEXT_LIMIT)}\n{closing}"
        room = self.LIMIT - len(head) - len(tail) - 1
        return f"{head}\n{_clip(self.governs, room)}{tail}"


def _clip(text: str, limit: int) -> str:
    """Return ``text`` cut to ``limit`` characters, ending in `…` when cut."""
    return text if len(text) <= limit else text[: max(limit - 1, 0)] + "…"


class _Server(FastMCP):
    """FastMCP that returns a refusal as an `isError` result with its own text first.

    FastMCP wraps every exception a tool raises as `Error executing tool
    <name>: …`, which would push the stable `Refused (<code>):` line off the
    first line. FastMCP also disables the low-level JSON-schema check and
    validates arguments with pydantic inside the tool call, so a malformed
    argument surfaces here as a ``ValidationError`` and is refused the same
    way, as `invalid-arguments`.
    """

    async def call_tool(self, name, arguments):
        try:
            return await super().call_tool(name, arguments)
        except ToolError as exc:
            cause = exc.__cause__
            if isinstance(cause, Refusal):
                refusal = cause
            elif isinstance(cause, ValidationError):
                refusal = self._invalid_arguments(name, cause)
            else:
                raise
            return CallToolResult(
                content=[TextContent(type="text", text=refusal.render())], isError=True
            )

    def _invalid_arguments(self, name: str, error: ValidationError) -> Refusal:
        """Return the refusal for arguments that failed the tool's schema.

        Names the first few problems and counts the rest, so the subject
        stays short whatever the number of malformed entries.
        """
        errors = error.errors()
        problems = "; ".join(
            f"{'.'.join(str(p) for p in e.get('loc', ())) or 'arguments'}: {e.get('msg')}"
            for e in errors[:3]
        )
        if len(errors) > 3:
            problems += f"; … and {len(errors) - 3} more"
        tool = self._tool_manager.get_tool(name)
        purpose = (tool.description or "").strip().split("\n\n")[0] if tool else ""
        return Refusal(
            "invalid-arguments",
            f"{name} — {problems}",
            purpose,
            f"call {name} again with arguments of the types its schema gives",
        )


mcp = _Server(
    "sdlc",
    instructions=(
        "SDLC pipeline for LLM agents. "
        "Tools follow the pipeline: issue → implement → test → commit → pr → review. "
        "sdlc_iterate drives an issue through that pipeline and then repeated "
        "review and remediation rounds until it terminates clean or escalates. "
        "Each tool returns the full workflow instructions for that stage. "
        "The LLM reads these instructions and executes them step-by-step, "
        "respecting human-in-the-loop approval gates."
    ),
)


def _tool(
    title: str,
    *,
    read_only: bool = False,
    destructive: bool = False,
    idempotent: bool = False,
    gh: bool = False,
    prose: bool = True,
    meta: dict | None = None,
):
    """Register a tool with its title and the annotations that apply to it.

    ``prose`` tools return text, so they set ``structured_output=False``: the
    payload is sent once rather than again as `structuredContent`, and the
    listing carries no output schema for them. The annotations are hints a
    client may ignore; no instruction depends on them.
    """
    # The title is the tool's own field; repeating it in the annotations
    # would cost every tool its length again in the listing.
    annotations = ToolAnnotations(
        readOnlyHint=True if read_only else None,
        # The MCP default for `destructiveHint` is true when `readOnlyHint` is
        # not, so a non-destructive tool says so explicitly: one that only
        # adds state, or that removes only the server's own abandoned
        # dispatch records (a new round, or a PR-review conversion, claiming a
        # document's path), never a review document or anything the user
        # wrote.
        destructiveHint=None if read_only else destructive,
        idempotentHint=True if idempotent else None,
        openWorldHint=gh,
    )
    return mcp.tool(
        title=title,
        annotations=annotations,
        structured_output=False if prose else None,
        meta=meta,
    )


def _read_skill(name: str) -> str:
    """Read a skill markdown file and return its content."""
    path = SKILLS_DIR / f"{name}.md"
    if not path.is_file():
        return f"Error: skill '{name}' not found at {path}"
    return path.read_text()


# Spans of the review skill that only a re-review needs. The markers are block
# FENCES, not per-line tags: roughly three quarters of the re-review-only text
# carries no `**(re-review)**` marker of its own, because a marked header
# introduces paragraphs, bullets and command blocks that inherit its mode
# silently. Filtering on the literal marker would strip a fifth of the material
# and mangle a dozen shared paragraphs.
_REREVIEW_BEGIN = "<!-- rereview:begin -->"
_REREVIEW_END = "<!-- rereview:end -->"

# Spans only an iterate-mode run needs: executing `defect` artifacts, gating
# advisories, the batched confirmation ledger, the frozen gating scope. Same
# fence discipline as the re-review spans, stripped by the same pass. An
# iterate span MAY sit inside a re-review span — the two are orthogonal axes —
# so each marker type keeps its own depth and a line survives only when every
# span enclosing it is kept.
_ITERATE_BEGIN = "<!-- iterate:begin -->"
_ITERATE_END = "<!-- iterate:end -->"

_FENCES = {
    "re-review": (_REREVIEW_BEGIN, _REREVIEW_END),
    "iterate": (_ITERATE_BEGIN, _ITERATE_END),
}

# Appended to a skill assembled in iterate mode, the same way `Target repo:` is.
_ITERATE_DIRECTIVE = (
    "Iterate mode: on\n"
    "This stage runs inside the `sdlc_iterate` loop. The approval rules this "
    "skill's **Iterate mode** section names are waived, and only those; every "
    "other rule stands. Where a rule that is not waived says to stop or to "
    "ask the user, escalate instead: record it with `sdlc_iterate_record` "
    "and end the run, except for an approval this skill's **Iterate mode** "
    "section says is kept, which you ask for as usual."
)

# The review has no **Iterate mode** section — its iterate rules are spans
# through the skill, and its stop rules hand back to the loop — so it gets
# its own directive rather than one pointing at a section it lacks.
_REVIEW_ITERATE_DIRECTIVE = (
    "Iterate mode: on\n"
    "This review is a round of the `sdlc_iterate` loop. Its **(iterate)** "
    "spans apply; where the skill says to stop, stop and hand back to the "
    "`iterate` skill, which records the escalation."
)


def _strip_fences(
    text: str,
    keep_rereview: bool = False,
    keep_iterate: bool = False,
    source: str = "review.md",
) -> str:
    """Return ``text`` with the fence lines and every fenced span not kept removed.

    A fresh round is handed a prompt that never mentions dispositions, seeded
    findings or the pass ledger — material it cannot act on and which competes
    for attention with the steps it must actually run. ``keep_rereview``
    keeps the re-review spans and ``keep_iterate`` the iterate spans; the
    fence lines themselves are always dropped. Phase-1 reviewer briefs are
    built from the assembled text, so an iterate rule that is not fenced
    reaches them. ``source`` is the file the text came from, for the errors.
    """
    keep = {"re-review": keep_rereview, "iterate": keep_iterate}
    depth = {name: 0 for name in _FENCES}
    out = []
    for line in text.splitlines(keepends=True):
        marker = line.strip()
        fence = next(
            (
                (name, marker == begin)
                for name, (begin, end) in _FENCES.items()
                if marker in (begin, end)
            ),
            None,
        )
        if fence is not None:
            name, opening = fence
            depth[name] += 1 if opening else -1
            if depth[name] < 0:
                raise ValueError(f"{source}: unbalanced {name} fence")
            continue
        if all(keep[name] or depth[name] == 0 for name in _FENCES):
            out.append(line)
    for name, open_spans in depth.items():
        if open_spans:
            raise ValueError(f"{source}: {name} fence opened and never closed")
    return "".join(out)


def review_skill(rereview: bool, iterate: bool = False) -> str:
    """Return the review skill assembled for the active mode.

    The `Re-review:` directive is known here, before the skill body is ever
    concatenated, so a fresh round need not carry the re-review protocol.
    Every fence line is dropped; the re-review spans are kept only on a
    re-review and the iterate spans only when ``iterate`` is set; all other
    text is byte identical to the file on disk. ``iterate`` is False for
    every ordinary `sdlc_review`, so an ordinary round pays nothing for the
    loop's rules.

    Both modes go through one pass so they cannot disagree about what a
    marker IS: an earlier form assembled the re-review by exact `str.replace`
    of the marker plus its newline, which required column 0 and no trailing
    whitespace, while the fresh path matched on `line.strip()`. A marker that
    drifted by one space would then have been honoured on one path and
    emitted literally on the other, and only the fresh path ran the balance
    check that catches an unclosed opener — whose failure mode is silently
    deleting the rest of the prompt.

    The review endpoint renders its own `Iterate mode:` directive, with the
    run's push policy, so none is appended here.
    """
    return _skill("review", rereview=rereview, iterate=iterate, directive=False)


def _skill(
    name: str, *, rereview: bool = False, iterate: bool = False, directive: bool = True
) -> str:
    """Return a skill assembled for the active mode — the one assembly step.

    The implement, implement-feedback, test, commit and pr skills each fence
    an **Iterate mode** section naming exactly which of their approval rules
    the `sdlc_iterate` loop waives. Outside iterate mode the section is
    stripped, so the waivers cannot be read, let alone applied, by an
    ordinary run; inside it the `Iterate mode:` directive is appended, the
    same way `Target repo:` is, unless ``directive`` is False or the skill
    has no iterate section — a waiver claim with nothing behind it.
    """
    source = _read_skill(name)
    text = _strip_fences(
        source, keep_rereview=rereview, keep_iterate=iterate, source=f"{name}.md"
    )
    if iterate and directive and _ITERATE_BEGIN in source:
        return f"{text}\n---\n\n{_ITERATE_DIRECTIVE}\n"
    return text


def _read_file(path: Path) -> str:
    """Read a file and return its content."""
    if not path.is_file():
        return f"Error: file not found at {path}"
    return path.read_text()


def _review_template(iterate: bool) -> str:
    """Return the review-document template with its iterate spans kept or stripped.

    The template is appended to every review prompt, so the fields only an
    iterate round writes — a finding's origin, the dispositions section —
    are fenced like the skill's iterate rules and cost a fresh round nothing.
    """
    return _strip_fences(
        _read_file(REVIEW_TEMPLATE_PATH),
        keep_rereview=True,
        keep_iterate=iterate,
        source="review-template.md",
    )


def _target_branch_directive(target: str) -> str:
    """Render the target-branch-override directive for a resolved target.

    The wording is byte-identical across `sdlc_implement` and `sdlc_pr` so the
    skills can reference it uniformly: implement branches FROM this branch and
    pr bases the PR AGAINST it, instead of the resolved default branch.
    """
    return (
        f"Target branch override: {target}\n"
        "Branch from / base against this branch instead of the resolved "
        "default branch."
    )


def _review_round_directives(document: str, round: int) -> list[str]:
    """Render the round directives shared by every review mode.

    Fresh and re-review rounds, in PR and paths mode alike, each write one new
    document and one metadata file beside it, so they all carry the same tail.
    The round is injected rather than left for the skill to read out of the
    seeded document and increment: it is a fact about the filenames on disk,
    which this endpoint has just listed, and a number the agent derives is a
    number that can disagree with the name of the file it is written to.
    """
    return [
        f"\n\nReview round: {round}",
        f"\n\nReview metadata: {pr_state.metadata_path(document)}",
    ]


def _target_repo_directive(repo: pr_state.Repo) -> str:
    """Render the target-repo directive for a resolved repository.

    The wording is identical across every tool whose skill runs `gh` against
    issues or PRs, so the skills consume it uniformly. When the current repo is
    a fork, `repo.repo_flag` is the upstream `<owner>/<name>` and `gh` commands
    that reference issues or PRs MUST pass `--repo <id>`; otherwise the current
    repo applies and `--repo` MUST be omitted.
    """
    if repo.repo_flag is None:
        return (
            "Target repo: current repo — omit --repo on gh commands that "
            "reference issues or PRs."
        )
    return (
        f"Target repo: {repo.repo_flag}\n"
        f"Pass --repo {repo.repo_flag} on gh commands that reference issues "
        "or PRs — unless the user explicitly asked to target the fork, in "
        "which case omit --repo and use the current repo."
    )


def _resolve_target_repo_directive() -> str | None:
    """Resolve the target repo once and render its directive.

    Returns the directive string, or ``None`` when `gh` is unavailable so the
    caller degrades gracefully (the skill falls back to resolving the repo
    itself via its user-prose fork-override note).
    """
    try:
        repo = pr_state.resolve_repo()
    except pr_state.GhUnavailable:
        return None
    return _target_repo_directive(repo)


_GLOB_METACHARS = set("*?[]")


def _paths_slug(paths: list[str]) -> str:
    """Derive a stable directory slug from raw `sdlc_review` path arguments.

    Pure and filesystem-free — the slug is computed from the path/glob STRINGS
    so that successive `paths`-mode reviews of the same target accumulate their
    `review-1/2/3…` rounds under one `.sdlc/reviews/<slug>/` directory.

    A single literal file path (one element with no glob metacharacters
    `*?[]`) yields that file's stem (e.g. ``src/sdlc/role-guides/aie.md`` →
    ``aie``). A glob, or any multi-element list, yields a sanitized join of the
    raw arguments (non-alphanumerics collapsed to ``-``, leading/trailing ``-``
    stripped, truncated to ~40 chars) suffixed with ``-<hash8>``, where
    ``<hash8>`` is the first 8 hex digits of the SHA-256 over the sorted,
    newline-joined raw path strings. Both the label and the hash are taken over
    the sorted paths, so the whole slug is stable and collision-resistant
    regardless of argument order.
    """
    if len(paths) == 1 and not (_GLOB_METACHARS & set(paths[0])):
        return Path(paths[0]).stem
    ordered = sorted(paths)
    digest = hashlib.sha256("\n".join(ordered).encode()).hexdigest()[:8]
    sanitized = (
        re.sub(r"[^a-zA-Z0-9]+", "-", "-".join(ordered)).strip("-")[:40].strip("-")
    )
    return f"{sanitized}-{digest}"


@_tool("File a GitHub issue", read_only=True, gh=True)
async def sdlc_issue(
    issue_number: int | None = None, context: str | None = None
) -> str:
    """Draft and file a GitHub issue, or update an existing one.

    Call when the user asks to file, open or update an issue or bug report;
    not to implement one (that is `sdlc_implement`). Returns the issue
    workflow to execute. `issue_number` updates that issue instead of drafting
    a new one; `context` describes the problem. A `.issue.md` in the
    repository root is used as the source when present.
    """
    skill = _read_skill("issue")
    parts = [skill]
    repo_directive = _resolve_target_repo_directive()
    if repo_directive is not None:
        parts.append(f"\n---\n\n{repo_directive}")
    if issue_number is not None:
        parts.append(
            f"\n---\n\nTarget issue to update: #{issue_number}\n\n"
            "Enter the update workflow defined in this skill."
        )
    if context:
        parts.append(f"\n---\n\nUser context for this issue:\n\n{context}")
    return "\n".join(parts)


@_tool("Implement an issue or remediate a review", gh=True)
async def sdlc_implement(
    number: int,
    target: str | None = None,
    review: int | str | None = None,
    iterate: bool = False,
) -> str:
    """Implement a GitHub issue, continue its PR, or remediate a review's findings.

    Call when the user asks to implement #N or to address review feedback.
    Pass an issue number to start fresh, or a PR number to continue it.
    Returns one of three workflows: fresh, continue, or feedback, sourced from
    the latest local review under `.sdlc/reviews/issue-#<N>/`. `review`: omit
    it for the latest review, an int for that review, or a GitHub PR URL to
    convert that PR's review comments into a new local review first. `target`
    bases a fresh branch on another branch. `iterate` is set by the
    `sdlc_iterate` loop only.
    """
    try:
        repo = pr_state.resolve_repo()
    except pr_state.GhUnavailable:
        repo = None
    repo_suffix = (
        f"\n\n{_target_repo_directive(repo)}" if repo is not None else ""
    )
    try:
        state = pr_state.dispatch(number, repo=repo, review=review)
    except pr_state.GhUnavailable as exc:
        skill = _skill("implement", iterate=iterate)
        parts = [
            f"{skill}\n---\n\nTarget: #{number}\n\n"
            f"<!-- diagnostic: PR state could not be determined ({exc}); "
            "falling back to fresh-implementation prompt. -->"
        ]
        if target:
            parts.append(f"\n{_target_branch_directive(target)}")
        parts.append(repo_suffix)
        return "".join(parts)
    except ValueError as exc:
        raise Refusal(
            "review-selector",
            f"review={review!r} for #{number}",
            f"Could not load the requested review feedback for #{number}: {exc}. "
            "`review` is omitted (the latest local review), an int (that review), "
            "or a GitHub PR URL whose review comments are converted first.",
            f"sdlc_implement({number}) or sdlc_implement({number}, review=<an existing review #>)",
        ) from exc

    if state is None:
        skill = _skill("implement", iterate=iterate)
        parts = [f"{skill}\n---\n\nTarget issue: #{number}"]
        if target:
            parts.append(f"\n{_target_branch_directive(target)}")
        parts.append(repo_suffix)
        return "".join(parts)
    if isinstance(state, pr_state.ReviewFindings):
        skill = _skill("implement-feedback", iterate=iterate)
        reverted = _implement_reverted_directive(state.issue_number) if iterate else ""
        return (
            f"{skill}\n---\n\nTarget: #{number}\n"
            f"{state.disclose()}{reverted}{repo_suffix}"
        )
    skill = _skill("implement-continue", iterate=iterate)
    return (
        f"{skill}\n---\n\n"
        f"Target PR: #{state.pr_number} ({state.url})\n"
        f"Branch: {state.head_ref}{repo_suffix}"
    )


def _implement_reverted_directive(issue_number: int) -> str:
    """Render the remediator's `Reverted remediations:` directive, or ``""``.

    Read from the run's state on every call, so a `--resume` sees the same
    reverted set: each reverted finding with the commit and subject of the
    remediation the loop reverted, which a retry must not repeat. An
    unreadable state, or a run with no revert, renders nothing.
    """
    try:
        state = iterate_state.load(iterate_state.state_path(issue_number))
    except ValueError:
        return ""
    reverts = iterate_state.reverted_remediations(state)
    if not reverts:
        return ""
    return "\n\nReverted remediations: " + "; ".join(
        f"`{r['finding']}` — {r['commit'][:7]} \"{r.get('subject', '')}\" ({r['guard']})"
        for r in reverts
    )


@_tool("Write tests for an issue", read_only=True, gh=True)
async def sdlc_test(issue_number: int, iterate: bool = False) -> str:
    """Analyze an issue's changes and write tests for them.

    Call after implementing, when the user asks to test #N or write tests.
    Returns the test workflow to execute. `iterate` is set by the
    `sdlc_iterate` loop only.
    """
    skill = _skill("test", iterate=iterate)
    parts = [f"{skill}\n---\n\nTarget issue: #{issue_number}"]
    repo_directive = _resolve_target_repo_directive()
    if repo_directive is not None:
        parts.append(f"\n\n{repo_directive}")
    return "".join(parts)


@_tool("Commit changes atomically", read_only=True, gh=True)
async def sdlc_commit(iterate: bool = False) -> str:
    """Stage and commit the working tree as atomic conventional commits.

    Call when the user asks to commit. Returns the commit workflow to
    execute. `iterate` is set by the `sdlc_iterate` loop only.
    """
    skill = _skill("commit", iterate=iterate)
    repo_directive = _resolve_target_repo_directive()
    if repo_directive is None:
        return skill
    return f"{skill}\n---\n\n{repo_directive}"


@_tool("Open a draft pull request", read_only=True, gh=True)
async def sdlc_pr(
    issue_number: int, target: str | None = None, iterate: bool = False
) -> str:
    """Create or update the draft pull request for an issue.

    Call when the user asks to open a PR for #N, after committing. Returns
    the PR workflow to execute. `target` bases the PR on another branch;
    `iterate` is set by the `sdlc_iterate` loop only.
    """
    skill = _skill("pr", iterate=iterate)
    parts = [f"{skill}\n---\n\nTarget issue: #{issue_number}"]
    if target:
        parts.append(f"\n{_target_branch_directive(target)}")
    repo_directive = _resolve_target_repo_directive()
    if repo_directive is not None:
        parts.append(f"\n\n{repo_directive}")
    return "".join(parts)


def _render_rereview(
    pr_number: int | None,
    paths: list[str] | None,
    roles: list[str] | None,
    subagents: int,
    verify: int,
    iterate: bool = False,
) -> str:
    """Render the `sdlc_review` re-review directive block.

    A re-review is an ordinary review seeded with an existing round's findings.
    It loads the latest round of review `<verify>` for the active target (an
    issue-keyed directory in PR mode, a slug directory in paths mode) and
    renders the same directive set a fresh review does, with two differences:
    the write target is the NEXT round of that review —
    `review-<verify>.<k>.md`, a new file, so no earlier round is ever
    overwritten — and the loaded findings are appended for the reviewers to
    close, reject, or carry.

    Raises ``ValueError`` when a PR target closes no issue, or when the target
    has no round of review `<verify>` (surfaced by `load_review_findings`).
    """
    skill = review_skill(rereview=True, iterate=iterate)
    template = _review_template(iterate)
    issue_number = None
    if paths is not None:
        slug = _paths_slug(paths)
        directory = Path(".sdlc/reviews") / slug
        findings = pr_state.load_review_findings(
            0, iteration=verify, directory=directory
        )
        paths_block = "\n".join(paths)
        target_directive = f"Target paths:\n{paths_block}"
        mode_note = (
            "Paths mode: no PR, no diff, and no linked issue — expand the "
            "literal paths and globs above against the working tree and review "
            "each matched file's whole contents. Run no gh and post nothing."
        )
        repo_directive = None
    else:
        try:
            issue_number = pr_state.closing_issue(pr_number)
        except pr_state.GhUnavailable as exc:
            # The fresh PR path guards this same call and carries on with an
            # `unresolved` directive. A re-review cannot: without the issue
            # number there is no `issue-#<N>/` directory to read
            # `review-<verify>.md` from. Stopping is right; stopping with a
            # bare GhUnavailable is not, because every other way this target
            # can fail is a `verify-target` refusal, and the caller tells a
            # refusal from an escalation by its first line.
            raise Refusal(
                "verify-target",
                f"--verify {verify} for PR #{pr_number}: the closing issue could "
                f"not be resolved: {exc}",
                "Without the closing issue there is no .sdlc/reviews/issue-#<N>/ "
                f"directory to read review-{verify}.md from.",
                "install or authenticate gh, or run the review in paths mode",
            ) from exc
        if issue_number is None:
            raise Refusal(
                "verify-target",
                f"--verify {verify} for PR #{pr_number}: the PR closes no issue",
                "A re-review reads the review from .sdlc/reviews/issue-#<N>/, "
                "keyed on the issue the PR closes.",
                "link the issue (`Closes #<N>` in the PR body), then call "
                "sdlc_review again",
            )

        directory = Path(".sdlc/reviews") / f"issue-#{issue_number}"
        findings = pr_state.load_review_findings(
            issue_number, iteration=verify, directory=directory
        )
        target_directive = (
            f"Target PR: #{pr_number}\n"
            f"Resolved issue: #{issue_number}"
        )
        mode_note = None
        repo_directive = _resolve_target_repo_directive()
    directory_str = directory.as_posix()
    round = findings.round + 1
    document = pr_state.round_path(directory, verify, round).as_posix()
    # Inherit the seeded document's roles. A seeded finding whose originating
    # role is absent from this pass has no reviewer at all and carries
    # unexamined, so a re-review that silently fell back to `general-purpose`
    # would carry EVERY finding of a round run under another role, forever,
    # while still reporting progress. The document is already parsed here, so
    # the list is free.
    seeded_roles = pr_state.parse_composition_roles(findings.path)
    coverage_note = None
    # An explicit empty list is an omission, not a request for no roles: it
    # would otherwise render a bare `Roles:` line AND suppress inheritance
    # while warning against every seeded role, which is the worst of both.
    if not roles:
        roles = None
    if roles is None:
        roles = seeded_roles or ["general-purpose"]
        if not seeded_roles:
            # The inheritance failed rather than being declined. This is
            # strictly worse than a user narrowing the roles — which IS warned
            # about below — because nobody chose it and nothing else says so.
            coverage_note = (
                "Seeded-role coverage warning: the seeded document's "
                "Composition line could not be read, so no roles were "
                "inherited and this pass runs general-purpose only. Every "
                "seeded finding raised by another role will carry unexamined. "
                "Check the Composition line names its roles as backticked, "
                "comma-separated stems immediately after the literal "
                "`role(s)`, or pass --roles explicitly."
            )
    elif not seeded_roles:
        # An explicit list against a Composition line that could not be read.
        # Coverage is LEAST knowable here and was, until this arm existed, the
        # one case that reported nothing: the warning below is guarded on a
        # non-empty seeded set, and the inheritance warning above is guarded on
        # `roles is None`.
        coverage_note = (
            "Seeded-role coverage warning: the seeded document's Composition "
            "line could not be read, so the roles this pass runs "
            f"({', '.join(roles)}) could not be checked against the roles the "
            "seeded findings were raised by. Any finding raised by a role not "
            "in this pass will carry unexamined. Check the Composition line "
            "names its roles as backticked, comma-separated stems immediately "
            "after the literal `role(s)`."
        )
    else:
        uncovered = [role for role in seeded_roles if role not in roles]
        if uncovered:
            coverage_note = (
                "Seeded-role coverage warning: this pass runs "
                f"{', '.join(roles)}, but the seeded findings were raised by "
                f"{', '.join(uncovered)}, which no reviewer in this pass "
                "carries. Every finding from those roles will carry "
                "unexamined — record that in the pass header, or re-run with "
                # The UNION. `seeded_roles` alone fixes the seeded coverage by
                # discarding whatever lens the caller deliberately added this
                # pass, turning one coverage gap into the opposite one.
                f"--roles {' '.join(sorted(set(roles) | set(seeded_roles)))}."
            )
    roles_line = ", ".join(roles)
    # The target directive selects the mode, and in paths mode a miss means
    # running `gh` in a mode that forbids it. It therefore leads, as on a fresh
    # round, rather than trailing the seeded block — a rendered dump of an
    # entire prior review document, routinely thousands of tokens, and exactly
    # the kind of long distractor-dense span that buries what follows it.
    parts = [
        f"{skill}\n---\n\n"
        f"{target_directive}\n"
        f"Roles: {roles_line}\n"
        f"Reviewers per role: {subagents}\n"
        f"Re-review: review-{verify}\n"
        f"Seeded document: {findings.path}\n"
        f"Review document directory: {directory_str}/\n"
        f"Review document: {document}"
    ]
    if mode_note is not None:
        parts.append(f"\n{mode_note}")
    if coverage_note is not None:
        parts.append(f"\n\n{coverage_note}")
    if repo_directive is not None:
        parts.append(f"\n\n{repo_directive}")
    if iterate:
        parts.append(f"\n\n{_review_iterate_directive(issue_number, rereview=True)}")
    parts.extend(_review_round_directives(document, round))
    parts.append(f"\n\nReview document template:\n\n{template}")
    # The seeded block goes LAST. It is a rendered dump of an entire prior
    # review document — routinely thousands of tokens — and it is bulk context
    # rather than a directive: nothing above it depends on it, while the
    # write-target and round directives above ARE consumed by steps 2 and 10,
    # and their failure mode is a document written over an earlier round.
    # Keeping every directive in the leading span and the largest distractor in
    # the trailing one is the whole point of the ordering.
    parts.append(
        "\n\nSeeded findings — the authoritative FINDING-SET enumeration for "
        "this pass: a finding absent here is absent from this pass, and the "
        "set is not re-derived from the file. This is the document's own "
        "structure with each finding's issue text and remediation checklist "
        "elided; step 7(0) is the one enumeration of what else is and is not "
        "carried. The seeded document itself is never modified — this round "
        "is written to a new file. Fetch the bodies you act "
        "on with `sdlc_review_findings` — a disposition is judged against a "
        "body, so applying one to a finding you have not fetched is applying "
        "it to text you never read.\n"
        f"{findings.disclose(label='Seeded from')}"
    )
    return "".join(parts)


@_tool("Review a PR or files", gh=True)
async def sdlc_review(
    pr_number: int | None = None,
    paths: list[str] | None = None,
    roles: list[str] | None = None,
    subagents: int | None = None,
    verify: int | None = None,
    iterate: bool = False,
) -> str:
    """Review a PR, or local files, into a consolidated document under `.sdlc/reviews/`.

    Call when the user asks to review a PR or files. Pass exactly one of
    `pr_number` or `paths`. Returns the review workflow to execute.
    `verify=<#>` continues review <#> as its next round, seeded with its
    findings and inheriting its roles. `roles` (default general-purpose) and
    `subagents` (reviewers per role; 1, or 2 when iterating) set the
    composition. Posts nothing to GitHub. `iterate` is set by the
    `sdlc_iterate` loop only.
    """
    if subagents is None:
        subagents = iterate_state.REVIEWERS_PER_ROLE if iterate else 1
    if (pr_number is None) == (paths is None):
        raise Refusal(
            "one-target",
            "pr_number and paths" if pr_number is not None else "pr_number or paths",
            "sdlc_review requires exactly one target: pass either pr_number "
            "(PR mode) or paths (paths mode), not both and not neither.",
            "sdlc_review(pr_number=<PR>) or sdlc_review(paths=[<path or glob>, …])",
        )
    if verify is not None:
        # `roles` stays None here on purpose: a re-review inherits the roles the
        # seeded document was produced under, and only an explicit list overrides
        # that. Defaulting to `general-purpose` first would erase the distinction.
        return _render_rereview(pr_number, paths, roles, subagents, verify, iterate)
    if not roles:
        roles = ["general-purpose"]
    skill = review_skill(rereview=False, iterate=iterate)
    template = _review_template(iterate)
    roles_line = ", ".join(roles)
    if paths is not None:
        slug = _paths_slug(paths)
        paths_block = "\n".join(paths)
        directory = Path(".sdlc/reviews") / slug
        iteration = pr_state._next_iteration(0, directory=directory)
        document = f".sdlc/reviews/{slug}/review-{iteration}.md"
        parts = [
            f"{skill}\n---\n\n"
            f"Roles: {roles_line}\n"
            f"Reviewers per role: {subagents}\n"
            f"Target paths:\n{paths_block}\n"
            f"Review document directory: .sdlc/reviews/{slug}/\n"
            f"Review document: {document}\n"
            "Paths mode: no PR, no diff, and no linked issue — expand the "
            "literal paths and globs above against the working tree and review "
            "each matched file's whole contents. Run no gh and post nothing.",
        ]
        if iterate:
            parts.append(f"\n\n{_review_iterate_directive(None)}")
        parts.extend(_review_round_directives(document, 1))
        parts.append(f"\n\nReview document template:\n\n{template}")
        return "".join(parts)
    try:
        issue_number = pr_state.closing_issue(pr_number)
    except pr_state.GhUnavailable:
        issue_number = None
    if issue_number is not None:
        directory = Path(".sdlc/reviews") / f"issue-#{issue_number}"
        iteration = pr_state._next_iteration(issue_number, directory=directory)
        document = (
            f".sdlc/reviews/issue-#{issue_number}/review-{iteration}.md"
        )
        issue_line = (
            f"Resolved issue: #{issue_number}\n"
            f"Review document directory: .sdlc/reviews/issue-#{issue_number}/\n"
            f"Review document: {document}"
        )
    else:
        document = None
        issue_line = (
            "Resolved issue: unresolved -- the PR has no linked issue via the "
            "closingIssuesReferences relationship or a Closes/Fixes/Resolves "
            "keyword; ask the user which issue it addresses before writing the "
            "review document."
        )
    parts = [
        f"{skill}\n---\n\n"
        f"Target PR: #{pr_number}\n"
        f"Roles: {roles_line}\n"
        f"Reviewers per role: {subagents}\n"
        f"{issue_line}"
    ]
    repo_directive = _resolve_target_repo_directive()
    if repo_directive is not None:
        parts.append(f"\n\n{repo_directive}")
    if iterate:
        parts.append(f"\n\n{_review_iterate_directive(issue_number)}")
    if document is not None:
        parts.extend(_review_round_directives(document, 1))
    parts.append(f"\n\nReview document template:\n\n{template}")
    return "".join(parts)


def _review_iterate_directive(issue_number: int | None, *, rereview: bool = False) -> str:
    """Render the review's `Iterate mode:` directive, naming the push policy.

    The push policy decides whether `head_matches_target: false` is expected,
    so the review reads it here rather than guessing: from the run's state
    file when the issue resolves and one exists, otherwise from the config as
    it reads on disk now (a malformed config raises ``ValueError``). On a
    re-review it also carries the batched confirmation's answers, read from
    the state, for the consolidator to apply to the Pending confirmation
    ledger, and the remediations reverted since the last round, so a finding
    closed by a reverted remediation is restored to its tier.
    """
    state = None
    if issue_number is not None:
        try:
            state = iterate_state.load(iterate_state.state_path(issue_number))
        except ValueError:
            pass
    push = state.get("push") if state is not None else None
    if push is None:
        push = _config_section("iterate")["push"]
    lines = [_REVIEW_ITERATE_DIRECTIVE, f"Iterate push policy: {push}"]
    answers = iterate_state.confirmation_answers(state) if rereview and state else None
    if answers is not None:
        lines.append(
            "Confirmation answers: confirmed "
            + (", ".join(f"`{i}`" for i in answers["confirmed"]) or "none")
            + "; declined "
            + (", ".join(f"`{i}`" for i in answers["declined"]) or "none")
        )
    reverted = iterate_state.reverted_since_last_round(state) if rereview and state else []
    if reverted:
        lines.append(
            "Reverted remediations: "
            + "; ".join(
                f"`{r['finding']}` ({r['commit'][:7]}, {r['guard']}, regression "
                + ", ".join(f"`{i}`" for i in r["regressions"])
                + ")"
                for r in reverted
            )
        )
    return "\n".join(lines)


@_tool("Ask the knowledge graph", read_only=True)
async def sdlc_understand_chat(query: str) -> str:
    """Answer a question about the codebase from its knowledge graph.

    Call to gather architectural context (components, relationships, layers)
    while planning or reviewing. Returns the workflow that answers `query`.
    """
    skill = _read_skill("understand-chat")
    return f"{skill}\n---\n\nQuery: {query}"


@_tool("Resolve guides for paths", read_only=True, idempotent=True, prose=False)
async def sdlc_guides_for(
    paths: list[str], kind: Literal["test", "style"]
) -> list[str]:
    """Resolve which test or style guides apply to a set of file paths.

    Call before writing or reviewing files, to find the guides to follow.
    Returns `sdlc://guides/<kind>/<stem>` URIs; read each one.
    """
    stems = guides.resolve_guides(paths, kind, _state.guide_map, _state.discovered)
    return [f"sdlc://guides/{kind}/{stem}" for stem in stems]


@_tool("List review roles", read_only=True, idempotent=True, prose=False)
async def sdlc_roles() -> list[str]:
    """List the available review roles.

    Call to choose or validate a review's roles. Returns
    `sdlc://guides/role/<stem>` URIs; read one for its lens, blocking policy
    and globs.
    """
    return [
        f"sdlc://guides/role/{stem}" for stem in guides.list_roles(_state.discovered)
    ]


@_tool("Scope a review role", read_only=True, idempotent=True, prose=False)
async def sdlc_role_scope(paths: list[str], role: str) -> list[str]:
    """Return the paths a review role covers.

    Call from the review to seed a role's scope from the changed files
    (step 5), and to check a finding's file against the role that raised it
    (step 8). Returns the subset of `paths` the role's merged `guide-map.role`
    globs match: empty when the role covers none of them or has no mapping.
    A seed, not a boundary.
    """
    return guides.files_for_role(paths, role, _state.guide_map)


@_tool("Fetch review findings", read_only=True, idempotent=True)
async def sdlc_review_findings(document: str, ids: list[str]) -> str:
    """Return the full text of findings from a review document.

    Call whenever you act on a finding from an injected outline (a
    disposition, a remediation, a phase-2 message): the outline elides
    bodies, so this fetch is required, not optional. `document` is the path
    from `Review document:` or `Seeded from:`; `ids` such as `["B1", "A7"]`,
    batched. Empty `ids` returns the enumeration instead: one id / severity /
    reference / title line per finding, then `Outside any tier:` and `Ids:`
    lines.
    """
    try:
        return pr_state.render_findings(document, ids)
    except (ValueError, OSError) as exc:
        raise Refusal(
            "invalid-document",
            f"sdlc_review_findings({document!r}, …)",
            f"{str(exc).rstrip('.')}. `document` is a review round under .sdlc/reviews/, taken "
            "verbatim from a `Review document:` or `Seeded from:` line.",
            "call again with that path and the ids to fetch ([] for the enumeration)",
        ) from exc



@_tool("Resolve finding facets", idempotent=True)
async def sdlc_review_facets(findings: list[dict], metadata: str | None = None) -> str:
    """Resolve each finding's subsystem and knowledge-graph anchor.

    Call once per round from the review's step 8, after ids are assigned,
    with every finding that has no `**Subsystem:**` line yet, or `[]` to
    record only the graph status. `findings`: `[{"id", "reference"}]`;
    `metadata`: the round's `Review metadata:` path, where the graph status is
    recorded. Returns a `Graph:` line, one `<id>: subsystem: …` line per
    finding (ending `; anchor: …` when the graph has one), and `Unresolved:`.
    """
    if not isinstance(findings, list) or not all(
        isinstance(f, dict) and str(f.get("id", "")).strip() for f in findings
    ):
        raise Refusal(
            "invalid-findings",
            "findings",
            "Step 8: pass every finding with no `**Subsystem:**` line, each as "
            '{"id": "B4", "reference": "src/x.py:12"}, or [] to record only the graph status.',
            "sdlc_review_facets([{\"id\": …, \"reference\": …}, …], \"<Review metadata>\")",
        )
    try:
        subsystems = _config_section("subsystems")
    except ValueError as exc:
        return f"Facets not resolved: {exc}"
    meta = pr_state.read_metadata(metadata) if metadata is not None else {}
    head = meta.get("head") if isinstance(meta.get("head"), str) else None
    top = _repo_top()
    if head is None:
        try:
            head = attribution.git(top, "rev-parse", "HEAD").strip() or None
        except ValueError:
            head = None
    graph = facets.load_graph(top, head)
    lines, unresolved = facets.resolve(findings, subsystems, graph)
    note = ""
    if metadata is not None:
        if meta:
            meta["graph"] = graph.record()
            try:
                Path(metadata).write_text(json.dumps(meta, indent=2) + "\n")
            except OSError as exc:
                note = f"\nNote: the graph status was not recorded in {metadata}: {exc}"
        else:
            note = f"\nNote: the graph status was not recorded: no readable metadata at {metadata}"
    return "\n".join(
        [graph.render(), *lines, f"Unresolved: {', '.join(unresolved) or 'none'}"]
    ) + note


def _repo_top() -> Path:
    """Return the top of the repository the server runs in, else the working directory."""
    try:
        return attribution.toplevel(Path.cwd())
    except ValueError:
        return Path.cwd()


@_tool("Author a review role", read_only=True)
async def sdlc_role(name: str) -> str:
    """Author a review role document (lens, blocking policy, focus globs).

    Call when the user asks to create or add a review role. Returns the
    role-authoring workflow and template; on approval it writes
    `.sdlc/guides/role/<name>.md`.
    """
    skill = _read_skill("role")
    template = _read_file(ROLE_TEMPLATE_PATH)
    return (
        f"{skill}\n---\n\n"
        f"Target role: {name}\n\n"
        f"Role document template:\n\n{template}"
    )


def _config_section(name: str) -> dict:
    """Return the config section ``name`` as the config reads on disk now.

    `_state` is loaded once, when the server starts, and the server lives for
    the whole session; this is read by any entry point whose behaviour should
    follow a config edit without a restart. A malformed config raises
    ``ValueError``.
    """
    return guides.load_config(Path.cwd(), PACKAGE_DIR)[0].get(name, {})


def _frozen_files() -> list[Path]:
    """Return the guide, role and config files the frozen judge hashes.

    Every discovered guide and role is frozen, not only those a round reads:
    which guides a round resolves depends on the files it touches, and a
    remediation could otherwise reach a guide by touching a new file type.
    """
    files = list(_state.discovered.values())
    files.append(guides.user_config_path(Path.cwd()))
    files.append(guides.DEFAULT_CONFIG_PATH)
    return files


def _issue_criteria(issue_number: int) -> str | None:
    """Fetch the issue's acceptance criteria, or ``None`` when `gh` cannot."""
    try:
        body = pr_state.fetch_issue_body(issue_number)
    except pr_state.GhUnavailable:
        return None
    return iterate_state.extract_criteria(body)


def _render_state(state: dict) -> str:
    """Render the parts of a run's state the loop reads at a resume.

    The caps shown are the run's own, from its state — the values the round,
    stage and check tools enforce — not the config's.
    """
    rounds = state["rounds"]
    last = rounds[-1] if rounds else None
    budget = state["budget"]
    tokens = budget["tokens"] or "none"
    if budget["tokens"] and not budget.get("token_counts"):
        tokens = f"{tokens} (not enforced: no token counts)"
    lines = [
        f"Status: {state['status']}",
        f"Approved file set: {', '.join(state['approved_files'])}",
        f"Push policy: {state['push']}",
        f"Budget: wall-clock {budget['wall-clock'] or 'none'}, tokens {tokens}"
        f"{', uncapped by explicit yes' if budget.get('uncapped') else ''}; "
        f"elapsed {iterate_state.elapsed_seconds(state)}s",
        f"Caps: {json.dumps(state['caps'], sort_keys=True)}",
        f"Frozen: {'yes, at ' + state['frozen']['rev'] if state['frozen'] else 'not yet (round 1 freezes)'}",
        f"Rounds: {len(rounds)}",
    ]
    if last is not None:
        lines.append(
            f"Last round: {last['document']} — gating {', '.join(last['gating']) or 'none'}"
        )
    if state["to_confirm"]:
        ids = ", ".join(c["id"] for c in state["to_confirm"])
        lines.append(f"Awaiting the batched confirmation: {ids}")
    if state.get("pending_reverts"):
        plans = ", ".join(f"{p['commit']} ({p['guard']})" for p in state["pending_reverts"])
        lines.append(f"Reverts planned, not yet made: {plans} — sdlc_iterate_revert first")
    return "\n".join(lines)


def _escalate_check(state: dict, commit: str, violations: list[iterate_state.Violation]) -> dict:
    """Return ``state`` escalated by a remediation commit that failed its check."""
    return iterate_state.escalate(
        state,
        reason=iterate_state.escalation_reason(violations),
        resume_step=f"remediation-check {commit}",
        detail="\n".join(v.render() for v in violations),
    )


def _check_report(commit: str, violations: list[iterate_state.Violation]) -> str:
    """Render the `ESCALATE` report for a remediation commit that failed its check."""
    report = "\n".join(v.render() for v in violations)
    return (
        f"ESCALATE ({iterate_state.escalation_reason(violations)}): {commit} trips "
        f"the check. The run is escalated and its state saved; write the summary "
        f"and stop.\n{report}"
    )


def _save(path: Path, state: dict, issue_number: int) -> str:
    """Save the run's state, then rebuild the ledger of every review it touched.

    Returns ``""``, or the ``Graph refresh due:`` request when a restore
    makes a refresh due, and ``Note:`` lines when the graph config could not
    be suppressed or restored, or the ledger could not be written: the state —
    what ``--resume`` reads — is saved first and stands either way, and the
    ledger can be rebuilt from it on the next save. When saving the state
    fails, the config is put back as the last saved state has it before the
    error propagates: restored when this save had just suppressed it, so the
    original text never exists only in memory, and suppressed again when
    this save had just restored it, so a resumed run does not run with
    auto-update on while its state says it is suppressed.
    """
    was_active = bool((state.get("graph") or {}).get("active"))
    graph_note = _sync_graph_auto_update(state)
    try:
        iterate_state.save(path, state)
    except BaseException:
        record = state.get("graph") or {}
        if record.get("active") and not was_active:
            state["graph"] = facets.restore_auto_update(_repo_top(), record)
        elif was_active and not record.get("active"):
            state["graph"] = facets.resume_suppression(_repo_top(), record)
        raise
    try:
        ledger.write_all(
            state, issue_number=issue_number, repo=Path.cwd(), state_path=path.as_posix()
        )
    except (OSError, ValueError, TypeError) as exc:
        return f"{graph_note}\nNote: the iterate ledger was not written: {exc}"
    return graph_note


def _sync_graph_auto_update(state: dict) -> str:
    """Suppress or restore the graph tool's auto-update in ``state`` (in place); return a note.

    A running run suppresses it (`facets.suppress_auto_update`): on its first
    save, and again after a resume. A run that has exited — finished or
    escalated — restores it, and the note tells the agent to refresh the
    graph once and record that it did. Done here because every exit and
    every resume goes through `_save`. ``state`` is updated in place, so a
    caller saving the same state twice does not suppress twice — a second
    suppression would read the already-suppressed config and record that
    nothing was configured. A suppression that could not be written is
    recorded ``failed`` and a restore that could not be written leaves the
    record active; either way the note carries a ``Note:`` line saying why
    and the next save tries again.
    """
    record = state.get("graph")
    top = _repo_top()
    note = ""
    if state["status"] == "running":
        if record is None:
            record = facets.suppress_auto_update(top)
        else:
            record = facets.resume_suppression(top, record)
    elif record is not None and record.get("active"):
        record = facets.restore_auto_update(top, record)
        if not record.get("active"):
            note = (
                "\nGraph refresh due: the knowledge graph's auto-update, suppressed "
                "during the run, is restored. Refresh the graph once now with the "
                "graph tool's own update (for Understand-Anything, its /understand "
                "skill, from the repository top), then call "
                "sdlc_iterate_record(event=\"graph-refreshed\"). If you cannot run "
                "it, do not record graph-refreshed; say in the summary that the "
                "refresh is still due."
            )
    if record is not None and "error" in record:
        record = dict(record)
        note += f"\nNote: {record.pop('error')}"
    state["graph"] = record
    return note


def _record_commits(issue_number: int, state: dict, shas: list[str]) -> str:
    """Map each checked remediation commit to the findings its trailer names, in the ledger.

    Recorded now, at check time, because the finalize autosquash rewrites
    these shas; a commit with no ``Remediates:`` trailer records nothing.
    Returns ``""``, or a ``Note:`` line when the map could not be written,
    which the caller appends after `_save` has saved the state: nothing can
    rebuild the map later, so its loss is reported rather than silent.
    """
    review = ledger.current_review(state)
    if review is None:
        return ""
    path = ledger.ledger_path(issue_number, review)
    recorded = ledger.load_recorded(path)
    before = recorded
    for sha in shas:
        try:
            commit = attribution.remediation(Path.cwd(), sha)
        except ValueError:
            continue
        if commit is not None:
            recorded = ledger.record_commit(recorded, **commit, round=len(state["rounds"]))
    if recorded != before:
        try:
            ledger.update_recorded(path, recorded)
        except (OSError, ValueError, TypeError) as exc:
            return f"\nNote: the iterate ledger's commit map was not written: {exc}"
    return ""


@_tool("Iterate an issue until clean", gh=True)
async def sdlc_iterate(issue_number: int, resume: bool = False) -> str:
    """Drive an issue through the pipeline, then review rounds until clean or escalated.

    Call when the user asks to iterate on #N or loop it until clean. Returns
    the iterate workflow, run in the main thread: implement, test, commit and
    pr, then remediation and `sdlc_review --verify` rounds. State lives at
    `.sdlc/iterate/issue-#<N>/state.json`; `resume=True` continues an escalated
    or interrupted run.
    """
    path = iterate_state.state_path(issue_number)
    try:
        caps = _config_section("iterate")
    except ValueError as exc:
        if resume:
            return f"Cannot resume the iterate run for #{issue_number}: {exc}"
        return f"Cannot start an iterate run for #{issue_number}: {exc}"
    parts = [_read_skill("iterate"), "\n---\n\n", f"Target issue: #{issue_number}\n"]
    if resume:
        try:
            state = iterate_state.resume(iterate_state.load(path), caps=caps)
        except ValueError as exc:
            return f"Cannot resume the iterate run for #{issue_number}: {exc}"
        drift = iterate_state.frozen_drift(
            Path.cwd(), state, criteria=_issue_criteria(issue_number)
        )
        if note := _save(path, state, issue_number):
            parts.append(note.lstrip("\n") + "\n")
        escalation = iterate_state.last_escalation(state) or {}
        parts.append(
            f"Resume: from {escalation.get('resume_step', 'the last recorded step')}\n"
            f"Escalation: {escalation.get('reason', 'none recorded')}"
            f"{' — ' + escalation['detail'] if escalation.get('detail') else ''}\n"
        )
        changed = state["history"][-1].get("caps")
        if changed:
            parts.append(
                "Caps changed at this resume: "
                + ", ".join(f"{k} {v['from']} → {v['to']}" for k, v in changed.items())
                + "\n"
            )
        caps = state["caps"]
        if drift:
            parts.append(
                "Frozen-input drift: " + ", ".join(drift) + " changed while the "
                "run was stopped. Say so in the summary, then re-freeze with "
                "`sdlc_iterate_freeze(refreeze=True)` before the next round.\n"
            )
        parts.append(f"\n{_render_state(state)}\n")
    elif path.is_file():
        try:
            status = iterate_state.load(path)["status"]
        except ValueError as exc:
            return f"Cannot start an iterate run for #{issue_number}: {exc}"
        return (
            f"An iterate run for #{issue_number} already exists at {path} "
            f"(status: {status}). Pass resume=True to continue it, or remove the "
            "file to start a new run."
        )
    parts.append(f"Iterate state: {path.as_posix()}\n")
    parts.append(f"Iterate caps: {json.dumps(caps, sort_keys=True)}\n")
    parts.append(f"Reviewers per role: {iterate_state.REVIEWERS_PER_ROLE}\n")
    repo_directive = _resolve_target_repo_directive()
    if repo_directive is not None:
        parts.append(f"\n{repo_directive}\n")
    return "".join(parts)


@_tool("Record the iterate gate")
async def sdlc_iterate_gate(
    issue_number: int,
    approved_files: list[str] | None = None,
    push: str | None = None,
    wall_clock: str | None = None,
    tokens: int | None = None,
    uncapped: bool = False,
    token_counts: bool | None = None,
) -> str:
    """Record the iterate run's up-front gate: approved files, budget, push policy.

    Only from the iterate skill's step 2, after the user approves; at a
    resume, only to record a change the user approved.
    """
    path = iterate_state.state_path(issue_number)
    try:
        caps = _config_section("iterate")
        if path.is_file():
            state = iterate_state.amend_gate(
                iterate_state.load(path),
                approved_files=approved_files,
                push=push,
                wall_clock=wall_clock,
                tokens=tokens,
                uncapped=uncapped,
                token_counts=token_counts,
                root=Path.cwd(),
            )
        elif approved_files is None:
            raise Refusal(
                "missing-arguments",
                "approved_files",
                "Step 2: the up-front gate records the approved file set, budget and "
                "push policy together; a new run needs approved_files.",
                f"sdlc_iterate_gate({issue_number}, approved_files=[…], …)",
            )
        else:
            budget = caps["budget"]
            state = iterate_state.new_state(
                issue_number,
                caps=caps,
                approved_files=approved_files,
                push=push or caps["push"],
                wall_clock=iterate_state.resolve_budget_value(
                    wall_clock, default=budget["wall-clock"], clear="none"
                ),
                tokens=iterate_state.resolve_budget_value(
                    tokens, default=budget["tokens"], clear=0
                ),
                uncapped=uncapped,
                token_counts=bool(token_counts),
                root=Path.cwd(),
            )
    except Refusal:
        raise
    except ValueError as exc:
        return f"Gate not recorded: {exc}"
    note = _save(path, state, issue_number)
    return f"Gate recorded at {path}.\n{_render_state(state)}{note}"


@_tool("Freeze the iterate judge", idempotent=True, gh=True)
async def sdlc_iterate_freeze(issue_number: int, refreeze: bool = False) -> str:
    """Freeze the iterate run's judge (guides, roles, config, criteria, tests).

    Only from the iterate skill, once, after round 1's document is written;
    `refreeze` only at a resume after the user changed a frozen input.
    """
    path = iterate_state.state_path(issue_number)
    try:
        state = iterate_state.load(path)
    except ValueError as exc:
        return f"Not frozen: {exc}"
    if state["frozen"] is not None and not refreeze:
        return f"Already frozen at {state['frozen']['rev']}; pass refreeze=True to replace it."
    criteria = _issue_criteria(issue_number)
    try:
        config, user_config_dir = guides.load_config(Path.cwd(), PACKAGE_DIR)
        manifest = iterate_state.freeze(
            Path.cwd(),
            files=_frozen_files(),
            criteria=criteria,
            watched_dirs=[guides.user_guides_dir(config, Path.cwd(), user_config_dir)],
        )
    except ValueError as exc:
        return f"Not frozen: {exc}"
    state["frozen"] = manifest
    state["history"].append(
        {"at": manifest["captured_at"], "event": "refreeze" if refreeze else "freeze"}
    )
    note = _save(path, state, issue_number)
    criteria_note = (
        "acceptance criteria hashed" if criteria is not None
        else "acceptance criteria NOT frozen (gh unavailable) — say so in the summary"
    )
    return (
        f"Frozen at {manifest['rev']}: {len(manifest['files'])} guide/role/config "
        f"file(s), {len(manifest['tests'])} test, fixture and helper entr(ies), "
        f"{criteria_note}.{note}"
    )


@_tool("Check a remediation commit", gh=True)
async def sdlc_iterate_check(issue_number: int, commit: str = "HEAD") -> str:
    """Check one remediation commit against the frozen judge and approved scope.

    Only from the iterate skill, after every remediation commit. Returns
    `PASS`, or records and returns an escalation.
    """
    path = iterate_state.state_path(issue_number)
    try:
        state = iterate_state.load(path)
    except ValueError as exc:
        return f"Check could not run: {exc}. Treat it as an escalation."
    if state["frozen"] is None:
        raise _not_frozen(issue_number, f"sdlc_iterate_check({issue_number}, {commit!r})")
    try:
        sha = iterate_state.resolve_commit(Path.cwd(), commit)
        violations = iterate_state.check_remediation(
            Path.cwd(), state, commit=sha, criteria=_issue_criteria(issue_number)
        )
    except ValueError as exc:
        state = iterate_state.escalate(
            state,
            reason="check-failed",
            resume_step=f"remediation-check {commit}",
            detail=str(exc),
        )
        note = _save(path, state, issue_number)
        return (
            f"ESCALATE (check-failed): the check could not run on {commit}: {exc}. "
            f"The run is escalated and its state saved; write the summary and stop.{note}"
        )
    state = iterate_state.record_check(state, sha)
    if not violations:
        commit_note = _record_commits(issue_number, state, [sha])
        note = _save(path, state, issue_number)
        return f"PASS: {commit} stays inside the frozen judge and the approved scope.{note}{commit_note}"
    note = _save(path, _escalate_check(state, commit, violations), issue_number)
    return _check_report(commit, violations) + note


# Each verdict carries the step it leads to, so the loop's next move is in
# front of the agent at the point of decision even after the `iterate`
# skill, returned once at the top of a long run, has scrolled far back.
_NEXT_STEP = {
    "continue": (
        "step 7: sdlc_implement(<PR>, iterate=True), sdlc_commit(iterate=True) for "
        "anything left, sdlc_iterate_check each commit, push only under each-round, "
        "then sdlc_review(pr_number=<PR>, verify=<review #>, iterate=True) and this "
        "tool again"
    ),
    "confirm": (
        "step 8: present every Confirm: line in one message, then "
        'sdlc_iterate_record(event="confirm") naming every id'
    ),
    "clean": (
        "step 9: finalize (strip residue, autosquash, full suite, push only "
        'under each-round), then sdlc_iterate_record(event="finish", condition="clean")'
    ),
    "stop": "step 10: the run is escalated; write the summary and stop",
}


@_tool("Fold a review round into the run", idempotent=True, gh=True)
async def sdlc_iterate_round(
    issue_number: int, review_document: str, tokens_used: int | None = None
) -> str:
    """Fold a written review round into the iterate run and return the verdict.

    Only from the iterate skill, after every review round, with the round's
    document path; `tokens_used` when known. The verdict names the next step.
    """
    path = iterate_state.state_path(issue_number)
    iteration = pr_state.iteration_of(review_document)
    if iteration is None:
        raise Refusal(
            "not-a-round-document",
            review_document,
            "Call after every review round with the document that round wrote: "
            "review-<#>.md or review-<#>.<k>.md under .sdlc/reviews/issue-#<N>/.",
            f"sdlc_iterate_round({issue_number}, \"<the round's Review document: path>\")",
        )
    try:
        state = iterate_state.load(path)
        document = pr_state.parse_review_document(review_document, issue_number, iteration)
        repeat = bool(state["rounds"]) and state["rounds"][-1]["document"] == document.path
        if state["rounds"] and state["frozen"] is None and not repeat:
            raise _not_frozen(issue_number, "sdlc_iterate_round again")
        commit_note = ""
        if unchecked := iterate_state.unchecked_commits(Path.cwd(), state):
            state, sha, violations = iterate_state.check_unchecked(
                Path.cwd(), state, criteria=_issue_criteria(issue_number)
            )
            passed = [c for c in unchecked if c in state["checked"] and c != sha]
            commit_note = _record_commits(issue_number, state, passed)
            if sha is not None:
                note = _save(path, _escalate_check(state, sha, violations), issue_number)
                return _check_report(sha, violations) + note + commit_note
        state, verdict = iterate_state.record_round(
            state,
            document,
            tokens_used=tokens_used,
            head=attribution.round_head(review_document),
        )
    except Refusal:
        raise
    except (ValueError, OSError) as exc:
        return f"Round not recorded: {exc}"
    lines = []
    if verdict.verdict == "stop":
        if not verdict.repeat:
            state = iterate_state.escalate(
                state, reason=verdict.condition, resume_step="remediate", detail=verdict.detail
            )
        lines.append(
            f"stop: {verdict.condition} — {verdict.detail} — next: {_NEXT_STEP['stop']}"
        )
    else:
        step = _NEXT_STEP[verdict.verdict]
        if verdict.reverts:
            step = step.replace("step 7: ", "step 7: sdlc_iterate_revert for the Revert: lines, then ", 1)
        lines.append(f"{verdict.verdict} — next: {step}")
    note = "" if verdict.repeat else _save(path, state, issue_number)
    if verdict.gating:
        lines.append(f"Gating: {', '.join(verdict.gating)}")
    for plan in verdict.reverts:
        lines.append(
            f"Revert: {plan['commit']} — {plan['guard']}: it remediated "
            f"{plan['finding']} and caused {', '.join(plan['regressions'])}"
        )
    if verdict.debt:
        lines.append(f"Remaining debt (advisories no longer gate): {', '.join(verdict.debt)}")
    for item in verdict.confirm:
        lines.append(f"Confirm: `{item['id']}` — {item['how']} ({item['source']})")
    if verdict.repeat:
        lines.append(
            f"Note: {review_document} is already the last recorded round; the "
            "state is unchanged and this is the verdict recorded for it."
        )
    if verdict.latent:
        lines.append(
            f"Recall: {', '.join(verdict.latent)} latent — missed by an earlier "
            "round; a review-quality metric no stop condition reads"
        )
    lines.extend(f"Note: {item}" for item in verdict.notes)
    return "\n".join(lines) + note + commit_note


@_tool("Record an iterate event", destructive=True)
async def sdlc_iterate_record(
    issue_number: int,
    event: Literal[
        "stage", "escalate", "confirm", "finish", "hypothesis", "finalize", "graph-refreshed"
    ],
    stage: str | None = None,
    passed: bool | None = None,
    reason: str | None = None,
    resume_step: str | None = None,
    detail: str | None = None,
    confirmed: list[str] | None = None,
    declined: list[str] | None = None,
    condition: str | None = None,
    finding: str | None = None,
    hypothesis: str | None = None,
    base: str | None = None,
) -> str:
    """Record an iterate loop event in the run's state.

    Only from the iterate skill. Events: `stage`, `escalate`, `confirm`,
    `finish`, `hypothesis`, `finalize`, `graph-refreshed`; `escalate` and
    `finish` end the run.
    """
    path = iterate_state.state_path(issue_number)
    try:
        state = iterate_state.load(path)
        if event == "graph-refreshed":
            record = state.get("graph") or {}
            if record.get("refresh") != "due":
                return "Event not recorded: no knowledge-graph refresh is due."
            top = _repo_top()
            try:
                head = attribution.git(top, "rev-parse", "HEAD").strip() or None
            except (OSError, ValueError):
                head = None
            graph = facets.load_graph(top, head)
            if graph.status != facets.GRAPH_CURRENT:
                return f"Event not recorded: the graph is {graph.status} ({graph.reason})."
            state["graph"] = {**record, "refresh": "done"}
            return "recorded" + _save(path, state, issue_number)
        if event in ("hypothesis", "finalize"):
            return _record_ledger_event(
                issue_number, state, event, finding=finding, hypothesis=hypothesis, base=base
            )
        if event == "stage":
            if stage is None or passed is None:
                raise _event_refusal(issue_number, "stage", "stage and passed")
            state, outcome = iterate_state.record_stage(state, stage=stage, passed=passed)
        elif event == "escalate":
            if not reason or not resume_step:
                raise _event_refusal(issue_number, "escalate", "reason and resume_step")
            state = iterate_state.escalate(
                state, reason=reason, resume_step=resume_step, detail=detail or ""
            )
            outcome = "escalated"
        elif event == "confirm":
            state, outcome = iterate_state.record_confirmation(
                state, confirmed=confirmed or [], declined=declined or []
            )
        else:
            if not condition:
                raise _event_refusal(issue_number, "finish", "condition")
            if condition == "clean":
                iterate_state.check_clean_finish(state)
            state = iterate_state.finish(state, condition=condition)
            outcome = "finished"
    except Refusal:
        raise
    except ValueError as exc:
        return f"Event not recorded: {exc}"
    return outcome + _save(path, state, issue_number)


def _event_refusal(issue_number: int, event: str, needs: str) -> Refusal:
    """Return the refusal for an iterate event missing its arguments."""
    article = "An" if event[0] in "aeiou" else "A"
    return Refusal(
        "missing-arguments",
        f"{article} {event} event needs {needs}.",
        "The iterate skill names each event's arguments where it records it.",
        f'sdlc_iterate_record({issue_number}, event="{event}", …) with {needs}',
    )


def _not_frozen(issue_number: int, then: str) -> Refusal:
    """Return the refusal for an iterate call that needs the frozen judge first."""
    return Refusal(
        "not-frozen",
        f"sdlc_iterate_freeze({issue_number}) was never called",
        "Step 6: freeze the judge once round 1's document is written, before "
        "any remediation; a round after the first, a remediation check and a "
        "churn check each need it.",
        f"sdlc_iterate_freeze({issue_number}), then {then}",
    )


def _record_ledger_event(
    issue_number: int,
    state: dict,
    event: str,
    *,
    finding: str | None,
    hypothesis: str | None,
    base: str | None,
) -> str:
    """Record a `hypothesis` or `finalize` event in the current review's ledger."""
    if event == "hypothesis" and (not finding or not hypothesis):
        raise _event_refusal(issue_number, "hypothesis", "finding and hypothesis")
    if event == "finalize" and not base:
        raise _event_refusal(issue_number, "finalize", "base")
    if state["status"] != "running":
        raise ValueError(f"the run is {state['status']}")
    review = ledger.current_review(state)
    if review is None:
        raise Refusal(
            "no-round",
            f"a {event} event before any review round",
            "The ledger a hypothesis or finalize event writes to is created by the "
            "first round sdlc_iterate_round records.",
            f"sdlc_iterate_round({issue_number}, \"<the round's Review document: path>\"), "
            "then record the event again",
        )
    path = ledger.ledger_path(issue_number, review)
    recorded = ledger.load_recorded(path)
    if event == "hypothesis":
        recorded = ledger.record_hypothesis(
            recorded, finding=finding, hypothesis=" ".join(hypothesis.split()), round=len(state["rounds"])
        )
    else:
        recorded = ledger.map_squashed(Path.cwd(), recorded, base)
    try:
        ledger.update_recorded(path, recorded)
    except (OSError, ValueError, TypeError) as exc:
        # The hypothesis or the map is the event, and nothing can rebuild it.
        return f"Event not recorded: {exc}"
    return "recorded" + _save(iterate_state.state_path(issue_number), state, issue_number)


@_tool("Attribute new findings")
async def sdlc_iterate_origin(issue_number: int, findings: list[dict]) -> str:
    """Attribute each new finding of an iterate re-review to its cause.

    Only from the review's step 8 in iterate mode, for the findings the round
    adds. Returns `<id>: origin: …` or `<id>: check: <sha> at <path>` lines.
    """
    path = iterate_state.state_path(issue_number)
    try:
        state = iterate_state.load(path)
    except ValueError as exc:
        return f"Origin not attributed: {exc}"
    try:
        requests = [attribution.OriginRequest(**item) for item in findings]
    except (ValueError, TypeError) as exc:
        raise Refusal(
            "invalid-findings",
            f"findings: {exc}",
            "Step 8 (iterate): one object per new finding with id, reference, basis, "
            "artifact, omission and held; resend only the objects whose line was check:.",
            f"sdlc_iterate_origin({issue_number}, [{{\"id\": …, \"reference\": …, \"basis\": …, \"held\": {{}}}}, …])",
        ) from exc
    previous = state["rounds"][-1]["document"] if state["rounds"] else None
    head = attribution.round_head(previous) if previous else None
    round = len(state["rounds"]) + 1
    lines = []
    for request in requests:
        step, value, where = attribution.attribute(
            Path.cwd(), request, previous_head=head, round=round
        )
        if step == "check":
            lines.append(f"{request.id}: check: {value} at {where}")
        else:
            lines.append(f"{request.id}: origin: {value}")
    return "\n".join(lines)


@_tool("Check a staged remediation for churn")
async def sdlc_iterate_churn(issue_number: int, finding: str) -> str:
    """Check a staged remediation for churn against earlier remediations.

    Only from the iterate skill's remediation step, with the patch staged and
    before its commit. Returns `PASS`, `ADMIT` or `ESCALATE (churn)`.
    """
    path = iterate_state.state_path(issue_number)
    try:
        state = iterate_state.load(path)
    except ValueError as exc:
        return f"Churn not checked: {exc}. Treat it as an escalation."
    if state["frozen"] is None:
        raise _not_frozen(issue_number, f"sdlc_iterate_churn({issue_number}, {finding!r})")
    try:
        share = state["caps"].get("churn-share", iterate_state.DEFAULT_CHURN_SHARE)
        entries = attribution.churn(Path.cwd(), state["frozen"]["rev"], share=share)
    except ValueError as exc:
        return f"Churn not checked: {exc}. Treat it as an escalation."
    if not entries:
        return f"PASS: the staged patch reverses no remediation beyond {share:.0%}."
    report = "; ".join(
        f"{e['commit'][:7]} (remediates {', '.join(e['remediates'])}): {e['share']:.0%} reversed"
        for e in entries
    )
    finding_record = _last_round_finding(issue_number, state, finding)
    admitted = (
        finding_record is not None
        and finding_record.basis == "defect"
        and finding_record.escalated is None
    )
    state = iterate_state.record_churn(state, finding, entries, admitted=admitted)
    if admitted:
        note = _save(path, state, issue_number)
        return (
            f"ADMIT: {finding} is a defect the last round confirmed with a failing "
            "artifact, so the earlier remediation was the bug; commit as usual. "
            f"Churn: {report}.{note}"
        )
    state = iterate_state.escalate(
        state,
        reason="churn",
        resume_step="remediate",
        detail=f"{finding} reverses earlier remediation: {report}",
    )
    note = _save(path, state, issue_number)
    return (
        f"ESCALATE (churn): the staged patch for {finding} reverses {report}. "
        "Lines are matched by text per file, so an identical line elsewhere can count: "
        "the user resolving this should check the hunks. "
        "The finding stays open, flagged; commit nothing, write the summary and stop."
        f"{note}"
    )


def _last_round_finding(
    issue_number: int, state: dict, finding: str
) -> pr_state.ReviewFinding | None:
    if not state["rounds"]:
        return None
    document = state["rounds"][-1]["document"]
    parsed = ledger.parse_round(document, issue_number, pr_state.iteration_of(document) or 1)
    if parsed is None:
        return None
    return next((f for f in parsed.findings if f.id == finding), None)


@_tool("Revert planned remediations", destructive=True)
async def sdlc_iterate_revert(issue_number: int) -> str:
    """Revert the remediations the last round's verdict planned.

    Only from the iterate skill, at the start of step 7, when the round tool
    printed `Revert:` lines; each is reverted as its own commit.
    """
    path = iterate_state.state_path(issue_number)
    try:
        state = iterate_state.load(path)
    except ValueError as exc:
        return f"Revert not run: {exc}"
    plans = list(state.get("pending_reverts", []))
    if not plans:
        return "Nothing to revert."
    top = Path.cwd()
    resolved = []
    try:
        for plan in plans:
            sha = iterate_state.resolve_commit(top, plan["commit"])
            resolved.append((plan, sha))
        order = attribution.commits_between(top, state["frozen"]["rev"]) if state["frozen"] else []
    except ValueError as exc:
        return f"Revert not run: {exc}"
    rank = {sha: i for i, sha in enumerate(order)}
    resolved.sort(key=lambda item: rank.get(item[1], -1), reverse=True)
    done = []
    for plan, sha in resolved:
        trailer = f"Reverts: {plan['finding']} — regression {', '.join(plan['regressions'])} ({plan['guard']})"
        try:
            attribution.git(top, "revert", "--no-commit", sha)
            subject = attribution.subject(attribution.message_of(top, sha))
            # A revert of a `fixup!` remediation is itself a `fixup!` of the
            # same target, so the finalize autosquash folds the remediation
            # and its revert into one commit and neither survives.
            title = subject if subject.startswith("fixup! ") else f'Revert "{subject}"'
            attribution.git(
                top,
                "commit",
                "-m",
                title,
                "-m",
                f"This reverts commit {sha}.",
                "-m",
                trailer,
            )
            revert_commit = attribution.git(top, "rev-parse", "HEAD").strip()
        except ValueError as exc:
            try:
                attribution.git(top, "revert", "--abort")
            except ValueError:
                pass
            state = iterate_state.escalate(
                state,
                reason="revert-failed",
                resume_step="remediate",
                detail=f"git revert {sha[:7]} failed: {exc}",
            )
            note = _save(path, state, issue_number)
            return (
                f"ESCALATE (revert-failed): reverting {sha[:7]} failed and was aborted: "
                f"{exc}. Write the summary and stop.{note}"
            )
        state = iterate_state.record_revert(
            state, plan, revert_commit=revert_commit, reverted=sha, subject=subject
        )
        done.append(f"{sha[:7]} → {revert_commit[:7]} ({plan['guard']}; retry {plan['finding']} differently)")
    note = _save(path, state, issue_number)
    return "Reverted " + "; ".join(done) + "." + note


@mcp.resource("sdlc://guides/test/{stem}")
async def get_test_guide(stem: str) -> str:
    """Return the test guide identified by `stem` (e.g. "python")."""
    return guides.read_guide("test", stem, _state.discovered)


@mcp.resource("sdlc://guides/style/{stem}")
async def get_style_guide(stem: str) -> str:
    """Return the style guide identified by `stem` (e.g. "markdown")."""
    return guides.read_guide("style", stem, _state.discovered)


@mcp.resource("sdlc://guides/role/{stem}")
async def get_role_guide(stem: str) -> str:
    """Return the role guide identified by `stem` (e.g. "general-purpose")."""
    return guides.read_guide("role", stem, _state.discovered)


@mcp.resource("sdlc://config/default")
async def get_default_config() -> str:
    """Return the package-default config.json content."""
    return _read_file(guides.DEFAULT_CONFIG_PATH)


@mcp.resource("sdlc://role-template")
async def role_template() -> str:
    """Return the bundled role-document template."""
    return _read_file(ROLE_TEMPLATE_PATH)


@mcp.resource("sdlc://review-template")
async def review_template() -> str:
    """Return the consolidated-review-document template, iterate fields included.

    The fence lines are stripped and the iterate-only spans kept (the
    `**Origin:**` line, the `## Dispositions this round` section), so the
    resource is a superset of the template an ordinary review is handed.
    """
    return _review_template(iterate=True)


@mcp.resource("sdlc://review-rationale")
async def review_rationale() -> str:
    """Return the review skill's design rationale.

    Read on demand by an agent executing `sdlc_review` — when a command block
    misbehaves, or before deviating from an instruction whose reason is not
    obvious. Deliberately NOT concatenated into the tool's return: the whole
    point is that the skill carries the protocol and this carries the why.
    """
    return _read_file(REVIEW_RATIONALE_PATH)


@mcp.resource("sdlc://agents-md")
async def agents_md() -> str:
    """Project-level instructions for agent implementations (AGENTS.md)."""
    return _read_file(AGENTS_MD_PATH)


@mcp.resource("sdlc://knowledge-graph")
async def knowledge_graph() -> str:
    """Codebase knowledge graph (if available)."""
    kg_path = _repo_top() / facets.GRAPH_PATH
    if kg_path.exists():
        return _read_file(kg_path)
    return "No knowledge graph found. Run /understand to generate one."


def main() -> None:
    """Run the SDLC MCP server."""
    mcp.run()
