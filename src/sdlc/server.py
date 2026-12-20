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

from sdlc import attribution, dispatch_record, facets, guides, ledger, overview, pr_state
from sdlc import iterate as iterate_state

PACKAGE_DIR = Path(__file__).resolve().parent
SKILLS_DIR = PACKAGE_DIR / "skills"
AGENTS_MD_PATH = PACKAGE_DIR / "AGENTS.md"
ROLE_TEMPLATE_PATH = PACKAGE_DIR / "role-template.md"
REVIEW_TEMPLATE_PATH = PACKAGE_DIR / "review-template.md"
REVIEW_RATIONALE_PATH = PACKAGE_DIR / "review-rationale.md"

_state = guides.load_state(cwd=Path.cwd(), package_dir=PACKAGE_DIR)

# Kept under the 4,096 characters a client may cap server instructions at,
# and led by the stage names and keywords tool search matches on.
INSTRUCTIONS = (
    "SDLC pipeline for LLM agents: issue, implement, test, commit, pr, review "
    "(GitHub issues, feature branches, tests, atomic commits, draft pull "
    "requests, local review documents under .sdlc/reviews/). Stages run in "
    "that order: sdlc_issue → sdlc_implement → sdlc_test → sdlc_commit → "
    "sdlc_pr → sdlc_review. sdlc_iterate drives an issue through the pipeline "
    "and then repeated review and remediation rounds until it terminates "
    "clean or escalates.\n\n"
    "Instructions are disclosed in phases. A stage tool returns the workflow "
    "for the phase you are in, and the next phase arrives in the return of a "
    "call that phase names, which you cannot skip because it returns "
    "something the next step needs. The review runs in four calls: "
    "sdlc_review (dispatch: steps 1-7, with a round token), "
    "sdlc_review_register (before any reviewer is spawned), "
    "sdlc_review_consolidate (step 8) and sdlc_review_finalize (steps 9-11 "
    "and the document template). Execute each return step by step, respecting its "
    "human-in-the-loop approval gates.\n\n"
    "A call refused for its arguments, or made out of order, is a tool error "
    "whose first line is `Refused (<code>): …`, followed by the governing "
    "instruction and the call to make. Correct it and retry once, unless its "
    "last line says retrying does not help. Any tool may refuse; AGENTS.md "
    "and the iterate skill list every code."
)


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
        "invalid-reviewers", "unregistered", "not-consolidated",
        "already-consolidated", "unknown-token", "unsealed-round",
        "not-a-control-round", "invalid-prose", "flat-layout",
    })
    # Codes that depend on the review on disk rather than on the call, so a
    # corrected call cannot clear them: the loop escalates them to the user.
    ESCALATES = frozenset({"verify-target", "unsealed-round", "not-a-control-round", "flat-layout"})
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

    @classmethod
    def flat(cls, exc: "pr_state.FlatLayout") -> "Refusal":
        """Return the refusal for a target directory still in the flat layout."""
        return cls(
            "flat-layout",
            exc.directory.as_posix(),
            f"{exc} Nothing reads or writes a flat-layout review: a new round beside "
            "one would split the target across two layouts.",
            f"stop and tell the user to run `{pr_state.MIGRATE_COMMAND}` from the "
            "repository top, then call the same tool again",
        )

    @classmethod
    def unsealed(cls, exc: "dispatch_record.UnsealedRound", subject: str, then: str) -> "Refusal":
        """Return the refusal for a phased round its header does not seal.

        Its next step branches on the cause, and either way an earlier round
        is the user's to edit: a round that went through every phase and
        lacks only its header line may have the user add the line, then
        ``then``; any other was written outside phases 2-3, and sealing it
        now would seal content they never governed.
        """
        if exc.stampable:
            next_call = (
                f"stop and tell the user, who may add the header line **Round token:** "
                f"{exc.stampable} (the round went through every phase), then {then}"
            )
        else:
            next_call = (
                "the round was written outside phases 2-3 and cannot be sealed after the "
                "fact: stop and tell the user, who removes it or reviews again"
            )
        return cls("unsealed-round", subject, str(exc), next_call)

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


def _listed(items: list[str], noun: str, limit: int) -> str:
    """Return ``<n> <noun>(s): a; b; …`` within ``limit`` characters.

    Whole items only: as many as fit, then ``… and <m> more``, so no item is
    cut mid-text and the count says how many were not shown.
    """
    head = f"{len(items)} {noun}(s): "
    for shown in range(len(items), -1, -1):
        listed = "; ".join(items[:shown])
        rest = len(items) - shown
        text = head + listed + (f"{'; ' if shown else ''}… and {rest} more" if rest else "")
        if len(text) <= limit:
            return text
    return _clip(head, limit)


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

        Lists whole problems within the subject limit and counts the rest
        (`_listed`), so the subject stays short whatever the number of
        malformed entries.
        """
        problems = _listed(
            [
                f"{'.'.join(str(p) for p in e.get('loc', ())) or 'arguments'}: {e.get('msg')}"
                for e in error.errors()
            ],
            "problem",
            Refusal.SUBJECT_LIMIT - len(f"{name} — "),
        )
        tool = self._tool_manager.get_tool(name)
        purpose = (tool.description or "").strip().split("\n\n")[0] if tool else ""
        return Refusal(
            "invalid-arguments",
            f"{name} — {problems}",
            purpose,
            f"call {name} again with arguments of the types its schema gives",
        )


mcp = _Server("sdlc", instructions=INSTRUCTIONS)


def _tool(
    title: str,
    *,
    read_only: bool = False,
    destructive: bool = False,
    idempotent: bool = False,
    gh: bool = False,
    prose: bool = True,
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

# Whole blocks only one target mode runs — step 1 and the PR acquisition,
# or the paths acquisition — so the other mode is not handed them. Mode
# references inline in shared paragraphs stay unfenced.
_PR_BEGIN = "<!-- pr:begin -->"
_PR_END = "<!-- pr:end -->"
_PATHS_BEGIN = "<!-- paths:begin -->"
_PATHS_END = "<!-- paths:end -->"

_FENCES = {
    "re-review": (_REREVIEW_BEGIN, _REREVIEW_END),
    "iterate": (_ITERATE_BEGIN, _ITERATE_END),
    "pr": (_PR_BEGIN, _PR_END),
    "paths": (_PATHS_BEGIN, _PATHS_END),
}

# The review is disclosed in three phases, each returned by its own call:
# `sdlc_review` (dispatch), `sdlc_review_consolidate` and
# `sdlc_review_finalize`. A re-review adds a fourth span, `register`: the
# re-review dispatch protocol `sdlc_review_register` returns, kept out of
# the `--verify` dispatch so that return fits 50,000 characters. A phase
# fence names the phases its span belongs to — `<!-- phase: consolidate,
# finalize -->` … `<!-- phase:end -->` — and text outside every phase fence
# belongs to all of them. Phase fences do not nest; the other axes may sit
# inside them.
PHASES = ("dispatch", "register", "consolidate", "finalize")
_PHASE_BEGIN = re.compile(r"<!-- phase: ([a-z]+(?:, [a-z]+)*) -->")
_PHASE_END = "<!-- phase:end -->"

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
    mode: str | None = None,
    phase: str | None = None,
) -> str:
    """Return ``text`` with the fence lines and every fenced span not kept removed.

    A fresh round is handed a prompt that never mentions dispositions, seeded
    findings or the pass ledger — material it cannot act on and which competes
    for attention with the steps it must actually run. ``keep_rereview``
    keeps the re-review spans and ``keep_iterate`` the iterate spans; the
    fence lines themselves are always dropped. Phase-1 reviewer briefs are
    built from the assembled text, so an iterate rule that is not fenced
    reaches them. ``source`` is the file the text came from, for the errors.

    ``mode`` (`pr` or `paths`) drops the other target mode's whole blocks,
    and ``phase`` keeps only the spans fenced for that phase plus the text
    outside every phase fence; ``None`` keeps both modes, or every phase.
    """
    keep = {
        "re-review": keep_rereview,
        "iterate": keep_iterate,
        "pr": mode in (None, "pr"),
        "paths": mode in (None, "paths"),
    }
    depth = {name: 0 for name in _FENCES}
    phases: tuple[str, ...] | None = None
    out = []
    for line in text.splitlines(keepends=True):
        marker = line.strip()
        opened = _PHASE_BEGIN.fullmatch(marker)
        if opened or marker == _PHASE_END:
            if opened and phases is not None:
                raise ValueError(f"{source}: phase fence opened inside another")
            if not opened and phases is None:
                raise ValueError(f"{source}: unbalanced phase fence")
            phases = tuple(opened.group(1).split(", ")) if opened else None
            unknown = set(phases or ()) - set(PHASES)
            if unknown:
                raise ValueError(f"{source}: unknown phase(s) {sorted(unknown)}")
            continue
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
        in_phase = phase is None or phases is None or phase in phases
        if in_phase and all(keep[name] or depth[name] == 0 for name in _FENCES):
            out.append(line)
    for name, open_spans in depth.items():
        if open_spans:
            raise ValueError(f"{source}: {name} fence opened and never closed")
    if phases is not None:
        raise ValueError(f"{source}: phase fence opened and never closed")
    return "".join(out)


def _strip_front_matter(text: str) -> str:
    """Return ``text`` without its leading YAML front matter, if any."""
    if text.startswith("---\n"):
        end = text.find("\n---\n", 4)
        if end != -1:
            return text[end + len("\n---\n"):].lstrip("\n")
    return text


def review_phase(
    phase: str | None, *, rereview: bool, iterate: bool = False, mode: str | None = None
) -> str:
    """Return one phase of the review skill, assembled for the active modes.

    `dispatch` for `sdlc_review`, `register` for a re-review's
    `sdlc_review_register`, `consolidate` for `sdlc_review_consolidate` and
    `finalize` for `sdlc_review_finalize`; ``None`` for the whole file,
    front matter included, which only the tests read. ``mode`` is the
    target mode (`pr` or `paths`); ``None`` keeps both. The review endpoint
    renders its own `Iterate mode:` directive, so none is appended here.
    """
    if phase is not None and phase not in PHASES:
        raise ValueError(f"unknown review phase {phase!r}; expected one of {PHASES}")
    return _skill(
        "review", rereview=rereview, iterate=iterate, directive=False, mode=mode, phase=phase
    )


def _skill(
    name: str,
    *,
    rereview: bool = False,
    iterate: bool = False,
    directive: bool = True,
    mode: str | None = None,
    phase: str | None = None,
) -> str:
    """Return a skill assembled for the active mode — the one assembly step.

    The implement, implement-feedback, test, commit and pr skills each fence
    an **Iterate mode** section naming exactly which of their approval rules
    the `sdlc_iterate` loop waives. Outside iterate mode the section is
    stripped, so the waivers cannot be read, let alone applied, by an
    ordinary run; inside it the `Iterate mode:` directive is appended, the
    same way `Target repo:` is, unless ``directive`` is False or the skill
    has no iterate section — a waiver claim with nothing behind it.

    ``mode`` and ``phase`` select the review's target-mode blocks and its
    phase (see `_strip_fences`). A phase return drops the front matter: it
    describes the skill to a registry, repeats the tool's description, and
    would cost the dispatch phase its 50,000-character fit.
    """
    source = _read_skill(name)
    if phase is not None:
        source = _strip_front_matter(source)
    text = _strip_fences(
        source,
        keep_rereview=rereview,
        keep_iterate=iterate,
        source=f"{name}.md",
        mode=mode,
        phase=phase,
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

    It reaches the agent with phase 3 (`sdlc_review_finalize`) and through
    the `sdlc://review-template` resource; the fields only an iterate round
    writes — a finding's origin, the dispositions section — are fenced like
    the skill's iterate rules, so an ordinary round's template does not
    carry them.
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

    Returns bare lines; a caller concatenating them into a return adds its
    own separators.
    """
    return [
        f"Review round: {round}",
        f"Review metadata: {pr_state.metadata_path(document)}",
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
    reviews (`review-<#>/`) under one `.sdlc/reviews/<slug>/` directory.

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
    Pass an issue number to start fresh or a PR number to continue it.
    Returns the fresh, continue or feedback workflow, the last from the
    latest local review under `.sdlc/reviews/issue-#<N>/`. `review`: omit
    for the latest review, an int for that review, or a GitHub PR URL whose
    comments become a new local review. `target` bases a fresh branch
    on another. `iterate` is for `sdlc_iterate` only. Refused as
    `review-selector`, `unsealed-round` or `flat-layout`.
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
    except pr_state.FlatLayout as exc:
        raise Refusal.flat(exc) from exc
    except dispatch_record.UnsealedRound as exc:
        raise Refusal.unsealed(
            exc,
            f"the review for #{number}",
            f"call sdlc_implement({number}) again",
        ) from exc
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
        auto = _implement_auto_accept_directive(state.issue_number) if iterate else ""
        head = f"{skill}\n---\n\nTarget: #{number}\n"
        tail = f"{reverted}{auto}{repo_suffix}"
        block = state.disclose()
        # The skill stays whole, so the outline is what gives: past the limit
        # the walk still names every id and fetches each body as it goes.
        if len(head) + len(block) + len(tail) > pr_state.RETURN_LIMIT:
            block = state.enumeration()
        return f"{head}{block}{tail}"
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
    state = _iterate_state(issue_number)
    if state is None:
        return ""
    reverts = iterate_state.reverted_remediations(state)
    if not reverts:
        return ""
    return "\n\nReverted remediations: " + "; ".join(
        f"`{r['finding']}` — {r['commit'][:7]} \"{r.get('subject', '')}\" ({r['guard']})"
        for r in reverts
    )


def _implement_auto_accept_directive(issue_number: int) -> str:
    """Render the remediator's `Auto-accept: on` directive on a hands-off run, else ``""``."""
    state = _iterate_state(issue_number)
    if state is None or not state.get("auto_accept"):
        return ""
    return (
        "\n\nAuto-accept: on — the run is hands-off. Do not escalate a gating finding "
        "with no [x], only Other, or no alternative left: write your own remediation, "
        'record it with sdlc_iterate_record(event="auto-accept", '
        'kind="no-remediation"|"no-alternative", id=<finding>, decision="applied", '
        "rationale=<the remediation>), then apply it. A remediation that trips only the "
        "scope check may be committed: sdlc_iterate_check replies AUTO-ACCEPT (scope)."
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
    `review-<verify>/round-<k>.md`, a new file, so no earlier round is ever
    overwritten — and the loaded findings are parsed into the round's
    dispatch record rather than rendered here: this return names only their
    count and the seeded document, and `sdlc_review_register` returns their
    enumeration and routing.

    Raises `Refusal` — ``verify-target`` when a PR target's closing issue
    cannot be resolved or there is none, or the target has no round of
    review `<verify>` it can parse; ``unsealed-round`` when that round is
    phased and its header does not seal it.
    """
    mode = "paths" if paths is not None else "pr"
    skill = review_phase("dispatch", rereview=True, iterate=iterate, mode=mode)
    try:
        issue_number, directory = _review_directory(pr_number, paths)
    except pr_state.GhUnavailable as exc:
        # The fresh PR path guards this same call and carries on with an
        # `unresolved` directive. A re-review cannot: without the issue
        # number there is no `issue-#<N>/` directory to read
        # `review-<verify>/` from. Stopping is right; stopping with a
        # bare GhUnavailable is not, because every other way this target
        # can fail is a `verify-target` refusal, and the caller tells a
        # refusal from an escalation by its first line.
        raise Refusal(
            "verify-target",
            f"--verify {verify} for PR #{pr_number}: the closing issue could "
            f"not be resolved: {exc}",
            "Without the closing issue there is no .sdlc/reviews/issue-#<N>/ "
            f"directory to read review-{verify}/ from.",
            "install or authenticate gh, or run the review in paths mode",
        ) from exc
    if directory is None:
        raise Refusal(
            "verify-target",
            f"--verify {verify} for PR #{pr_number}: the PR closes no issue",
            "A re-review reads the review from .sdlc/reviews/issue-#<N>/, "
            "keyed on the issue the PR closes.",
            "link the issue (`Closes #<N>` in the PR body), then call "
            "sdlc_review again",
        )
    findings = _load_seeded(issue_number, verify, directory)
    if paths is not None:
        issue_number = None
        paths_block = "\n".join(paths)
        target_directive = f"Target paths:\n{paths_block}"
        mode_note = (
            "Paths mode: no PR, no diff, and no linked issue — expand the "
            "literal paths and globs above against the working tree and review "
            "each matched file's whole contents. Run no gh and post nothing."
        )
        repo_directive = None
    else:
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
    seeded_roles = list(pr_state.parse_composition_models(findings.path))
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
    # running `gh` in a mode that forbids it, so it leads, as on a fresh round.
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
        # The confirmation answers and reverted remediations a re-review's
        # directive adds are step 8's, and arrive with consolidate.
        parts.append(f"\n\n{_review_iterate_directive(issue_number)}")
    parts.extend(f"\n\n{d}" for d in _review_round_directives(document, round))
    token = _mint_round(
        document,
        round=round,
        mode=mode,
        target=pr_number if paths is None else paths,
        issue=issue_number,
        review=verify,
        seeded_document=str(findings.path),
        # Parsed once, here: registration routes these to the reviewers it
        # records without reading the seeded document again.
        seeded=_seeded_findings(findings, roles),
        roles=roles,
        reviewers_per_role=subagents,
        iterate=iterate,
    )
    parts.append(f"\n\n{_round_token_directive(token)}")
    # The seeded findings are not in this return. Their enumeration, their
    # routing and the re-review dispatch protocol arrive with
    # `sdlc_review_register`, which the round cannot skip, so this return —
    # whose skill text a phase-1 reviewer brief is built from — carries no
    # seeded-finding text at all and fits 50,000 characters.
    parts.append(
        f"\nSeeded findings: {len(findings.findings)} in {findings.path}; "
        "their enumeration, routing and the re-review dispatch protocol arrive "
        f"in the return of sdlc_review_register({token}, …)."
    )
    return "".join(parts)


@_tool("Review a PR or files (phase 1)", gh=True)
async def sdlc_review(
    pr_number: int | None = None,
    paths: list[str] | None = None,
    roles: list[str] | None = None,
    subagents: int | None = None,
    verify: int | None = None,
    iterate: bool = False,
) -> str:
    """Review a PR, or local files, into a document under `.sdlc/reviews/` (phase 1 of 3).

    Call when asked to review a PR or files. Pass exactly one of
    `pr_number` or `paths`. Returns the dispatch phase (steps 1-7) and a
    `Round token:` (none for a PR closing no issue), writing the round's
    dispatch record; then call `sdlc_review_register`, `sdlc_review_consolidate`
    and `sdlc_review_finalize` with it, in order. `verify=<#>` continues
    review <#>, seeded with its findings and roles. `roles` (default
    general-purpose) and `subagents` (reviewers per role; 1, or 2 when
    iterating) set the composition; it posts nothing. `iterate` is for
    `sdlc_iterate` only. Refused as `one-target`, `verify-target`,
    `unsealed-round` or `flat-layout`.
    """
    if subagents is None:
        subagents = iterate_state.REVIEWERS_PER_ROLE if iterate else 1
    _require_one_target("sdlc_review", pr_number, paths)
    if verify is not None:
        # `roles` stays None here on purpose: a re-review inherits the roles the
        # seeded document was produced under, and only an explicit list overrides
        # that. Defaulting to `general-purpose` first would erase the distinction.
        return _render_rereview(pr_number, paths, roles, subagents, verify, iterate)
    if not roles:
        roles = ["general-purpose"]
    mode = "paths" if paths is not None else "pr"
    skill = review_phase("dispatch", rereview=False, iterate=iterate, mode=mode)
    roles_line = ", ".join(roles)
    fields = {"mode": mode, "roles": roles, "reviewers_per_role": subagents, "iterate": iterate}
    try:
        issue_number, directory = _review_directory(pr_number, paths)
    except pr_state.GhUnavailable:
        issue_number, directory = None, None
    if paths is not None:
        slug = directory.name
        paths_block = "\n".join(paths)
        iteration = pr_state._next_iteration(0, directory=directory)
        _require_nested(directory)
        document = pr_state.round_path(directory, iteration, 1).as_posix()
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
        parts.extend(f"\n\n{d}" for d in _review_round_directives(document, 1))
        token = _mint_round(document, round=1, target=paths, issue=None, review=iteration, **fields)
        parts.append(f"\n\n{_round_token_directive(token)}")
        return "".join(parts)
    if directory is not None:
        _require_nested(directory)
        iteration = pr_state._next_iteration(issue_number, directory=directory)
        document = pr_state.round_path(directory, iteration, 1).as_posix()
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
        parts.extend(f"\n\n{d}" for d in _review_round_directives(document, 1))
        token = _mint_round(
            document, round=1, target=pr_number, issue=issue_number, review=iteration, **fields
        )
        parts.append(f"\n\n{_round_token_directive(token)}")
    return "".join(parts)


def _require_nested(directory: Path | None) -> None:
    """Refuse as `flat-layout` when ``directory`` still holds a flat-layout review."""
    try:
        pr_state.require_nested(directory)
    except pr_state.FlatLayout as exc:
        raise Refusal.flat(exc) from exc


def _require_one_target(tool: str, pr_number: int | None, paths: list[str] | None) -> None:
    """Refuse ``tool``'s call as `one-target` unless exactly one of ``pr_number`` and ``paths`` is given."""
    if (pr_number is None) == (paths is None):
        raise Refusal(
            "one-target",
            "pr_number and paths" if pr_number is not None else "pr_number or paths",
            f"{tool} requires exactly one target: pass either pr_number "
            "(PR mode) or paths (paths mode), not both and not neither.",
            f"{tool}(pr_number=<PR>) or {tool}(paths=[<path or glob>, …])",
        )


def _review_directory(pr_number: int | None, paths: list[str] | None) -> tuple[int | None, Path | None]:
    """Return a review target's issue number and the review directory `sdlc_review` resolves.

    In paths mode the issue number is ``0`` and the directory is the paths
    slug's under `dispatch_record.REVIEWS_ROOT`; in PR mode they are the
    PR's closing issue and its ``issue-#<N>/`` directory, or ``(None,
    None)`` when the PR closes no issue. `pr_state.GhUnavailable`
    propagates, so each caller reports it in its own way.
    """
    if paths is not None:
        return 0, dispatch_record.REVIEWS_ROOT / _paths_slug(paths)
    issue_number = pr_state.closing_issue(pr_number)
    if issue_number is None:
        return None, None
    return issue_number, pr_state.reviews_dir(issue_number)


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
    state = _iterate_state(issue_number)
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
            + _deferral_answers_clause(state, answers)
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
    if rereview and state and (auto := _auto_accepted_directive(state)):
        lines.append(auto)
    return "\n".join(lines)


def _auto_accepted_directive(state: dict) -> str | None:
    """Render the `Auto-accepted:` line seeding a hands-off run's decisions into the next round.

    The decisions made since the last counted round, finalize-pass kinds
    excepted; ``None`` when there are none. The line carries its own
    instruction, so a review that has none pays nothing for it.
    """
    entries = iterate_state.auto_accepted_since_last_round(state)
    if not entries:
        return None
    return (
        "Auto-accepted (decisions the loop made without the user since the seeded "
        "round; check each against the current code and raise one you judge wrong as "
        "a new finding naming it; for no-remediation/no-alternative, the rationale is "
        "the finding's Other remediation): "
        + "; ".join(
            f"`{e['kind']}` {e['id']} {e['decision']} — {e['rationale']}" for e in entries
        )
    )


def _iterate_state(issue_number: int | None) -> dict | None:
    """Return the iterate run's state for an issue, `None` when there is no issue, no state file, or the state is malformed."""
    if issue_number is None:
        return None
    try:
        return iterate_state.load(iterate_state.state_path(issue_number))
    except ValueError:
        return None


def _deferral_answers_clause(state: dict, answers: dict) -> str:
    """Return the ``; deferrals: …`` clause naming the answered ids that were deferrals.

    A deferral's answers invert the removal rule — confirmed makes it gate
    again, declined rejects it — so the consolidator is told which ids they
    are rather than reconstructing it from the pending ledger. Empty when
    none of the answered ids was a deferral in the last round.
    """
    ids = iterate_state.answered_deferrals(state, answers["confirmed"], answers["declined"])
    return "; deferrals: " + ", ".join(f"`{i}`" for i in ids) if ids else ""


def _load_seeded(issue_number: int, verify: int, directory: Path) -> pr_state.ReviewFindings:
    """Load the latest round of review ``verify``, refusing what cannot seed a round."""
    try:
        return pr_state.load_review_findings(issue_number, iteration=verify, directory=directory)
    except pr_state.FlatLayout as exc:
        raise Refusal.flat(exc) from exc
    except dispatch_record.UnsealedRound as exc:
        raise Refusal.unsealed(
            exc,
            f"review-{verify} in {directory.as_posix()}",
            "call sdlc_review again with the same arguments",
        ) from exc
    except ValueError as exc:
        raise Refusal(
            "verify-target",
            f"--verify {verify}",
            f"{exc} The seeded round is the user's to repair — a hand-edited finding "
            "heading (an en dash or a hyphen where `### <id> — <title>` needs a spaced "
            "em dash) or a review that does not exist — and starting another review "
            "does not repair it: its blocking findings would leave the termination "
            "predicate unexamined (sdlc://review-rationale §R12.3).",
            "the seeded round is the user's to repair; stop and tell the user",
        ) from exc


def _seeded_findings(findings: pr_state.ReviewFindings, roles: list[str]) -> list[dict]:
    """Return the seeded set a re-review's record routes: id, severity and recorded roles.

    A finding naming a stem that is neither a known role nor one this pass
    runs — the tail of a title read as an attribution — is recorded with no
    roles, so it is routed to every reviewer instead of to none. A known
    role absent from this pass is kept: that finding carries unexamined, as
    the coverage warning says.
    """
    known = set(guides.list_roles(_state.discovered)) | set(roles)
    return [
        {"id": f.id, "severity": f.severity, "roles": list(f.roles) if set(f.roles) <= known else []}
        for f in findings.findings
    ]


def _mint_round(document: str, **fields) -> str:
    """Mint the round token for ``document`` and write its dispatch record in its review's directory.

    ``directory`` records the target directory, the `Review document
    directory:` the later phases repeat, not the review's own ``review-<#>/``.
    """
    return dispatch_record.mint(
        Path(document).parent,
        at=iterate_state.timestamp(),
        document=document,
        directory=f"{Path(document).parent.parent.as_posix()}/",
        metadata=pr_state.metadata_path(document),
        **fields,
    )


def _round_token_directive(token: str, *, next_calls: bool = True) -> str:
    """Render the `Round token:` directive, bare.

    Phase 1 ends its directives with it and the ``Next calls:`` line naming
    the three calls that follow; the later phases repeat only the token line
    (``next_calls=False``), since each names its own next call.
    """
    line = f"Round token: {token}"
    if not next_calls:
        return line
    return (
        f"{line}\n"
        f"Next calls: sdlc_review_register({token}, reviewers=[…]) before any reviewer "
        f"is spawned (step 7); sdlc_review_consolidate({token}) once every reviewer "
        f"has returned (step 8); then sdlc_review_finalize({token}) (steps 9–11)."
    )


def _round_record(token: str) -> tuple[Path, dict]:
    """Return the dispatch record for ``token``, refusing an unknown or unreadable one."""
    path = dispatch_record.locate(token)
    if path is None:
        raise Refusal(
            "unknown-token",
            f"round token {token!r}",
            "A round token is minted by sdlc_review and printed on its `Round token:` "
            "line; its dispatch record lives under .sdlc/reviews/<dir>/review-<#>/dispatch/<token>/.",
            "pass the `Round token:` value sdlc_review returned for this round, "
            "or call sdlc_review again to start the round",
        )
    try:
        record = dispatch_record.load(path)
    except ValueError as exc:
        raise Refusal(
            "unknown-token", f"round token {token!r}", str(exc), "call sdlc_review again to start the round"
        ) from exc
    if record.get("superseded_by"):
        raise Refusal(
            "unknown-token",
            f"round token {token!r} was superseded ({record['superseded_by']})",
            "A later sdlc_review for the same document, or a PR-review conversion "
            "written to it, released this round's claim on its path.",
            "continue the round that superseded it, or call sdlc_review again",
        )
    return path, record


@_tool("Register a review round's reviewers", idempotent=True)
async def sdlc_review_register(token: str, reviewers: list[dict]) -> str:
    """Record which reviewers a review round dispatches, before any is spawned.

    Call only from `sdlc_review`'s step 7, with the `Round token:` it
    returned. Each reviewer is `{"role": "<stem>", "reviewer": "<name>"}`;
    on a re-review the server routes the seeded ids to them and returns the
    re-review dispatch protocol with the routing. Re-registering a name
    replaces it. In iterate mode it also returns one `Reviewer model: <m>`
    line, the model for every reviewer spawn. Refused after consolidation.
    """
    path, record = _round_record(token)
    if record.get("consolidated_at"):
        raise Refusal(
            "already-consolidated",
            f"sdlc_review_register({token})",
            "Reviewers are registered before any is spawned (step 7); this round was "
            "consolidated already, so its dispatch is closed.",
            "call sdlc_review again to dispatch a new round",
        )
    try:
        record = dispatch_record.register(record, reviewers, at=iterate_state.timestamp())
    except ValueError as exc:
        raise Refusal(
            "invalid-reviewers",
            str(exc),
            "Step 7: register every reviewer you are about to spawn, each as "
            '{"role": "<stem>", "reviewer": "<stem>-<n>"}, with a role this round runs; '
            "on a re-review the server routes the seeded ids itself.",
            f"sdlc_review_register({token}, reviewers=[…]) with the entry corrected",
        ) from exc
    if record.get("iterate"):
        # Fixed at the first registration, the call that precedes every
        # spawn, so finalize records the model the reviewers ran on even if
        # the gate or the config changes mid-round.
        record.setdefault("reviewer_model", _reviewer_model(record.get("issue")))
    dispatch_record.save(path, record)
    names = ", ".join(f"{r['reviewer']} ({r['role']})" for r in record["reviewers"])
    registered = f"Registered {len(record['reviewers'])} reviewer(s) for round {token}: {names}."
    # The reviewer model arrives here, with the call that precedes every
    # spawn, rather than with phase 1, whose iterate re-review return is at
    # the return limit.
    model = f"Reviewer model: {record['reviewer_model']}\n" if record.get("iterate") else ""
    if not record.get("seeded_document"):
        head = f"{_record_phase(record, 'register')}\n---\n\n" if model else ""
        return (
            f"{head}{registered}\n{model}"
            f"Next: spawn them (step 7); when every one has returned, sdlc_review_consolidate({token})."
        )
    skill = _record_phase(record, "register")
    state = _iterate_state(record.get("issue")) if record.get("iterate") else None
    auto = _auto_accepted_directive(state) if state else None
    auto = f"{auto}\n\n" if auto else ""
    return (
        f"{skill}\n---\n\n{registered}\n{model}"
        f"{_round_token_directive(token, next_calls=False)}\n"
        f"Seeded document: {record['seeded_document']}\n\n"
        f"{dispatch_record.render_routing(record)}\n\n{auto}"
        f"Next: spawn them in two turns (step 7); when every one has returned, "
        f"sdlc_review_consolidate({token})."
    )


@_tool("Consolidate a review round (phase 2)", idempotent=True)
async def sdlc_review_consolidate(token: str) -> str:
    """Return a review round's phase 2: step 8, consolidating the reviewers' findings.

    Call only after `sdlc_review` and `sdlc_review_register`, once every
    reviewer has returned, with the round's `Round token:`. Returns the
    document invariants, step 8 and the dispatch record the server holds.
    Refused for an unknown token or a round with no registered reviewer.
    Next: `sdlc_review_finalize`.
    """
    path, record = _round_record(token)
    if not record["reviewers"]:
        raise Refusal(
            "unregistered",
            f"sdlc_review_register({token}, reviewers=[…]) was never called",
            "Step 7: register the dispatch before spawning any reviewer. The record, "
            "not the metadata file, is the evidence a round was dispatched, and step 8 "
            "counts the reviewers dispatched each finding from it.",
            f"sdlc_review_register({token}, reviewers=[…]) naming the reviewers you "
            f"spawned, then sdlc_review_consolidate({token})",
        )
    record = dispatch_record.advance(path, record, "consolidated", at=iterate_state.timestamp())
    skill = _record_phase(record, "consolidate")
    directives = [
        _round_token_directive(token, next_calls=False),
        f"Review document: {record.get('document')}",
        *_review_round_directives(record["document"], record.get("round")),
        dispatch_record.render(record),
    ]
    parts = [f"{skill}\n---\n\nDispatch record ({path.as_posix()}):\n" + "\n".join(directives)]
    # Step 8 assigns each finding a nature from the template's legend, and the
    # template itself arrives only with phase 3, so the legend comes here.
    parts.append(f"\n\nThe template's Nature legend, for step 8:\n\n{_read_file(pr_state.NATURE_TAXONOMY_PATH).strip()}")
    if record.get("iterate"):
        rereview = _record_rereview(record)
        parts.append(f"\n\n{_review_iterate_directive(record.get('issue'), rereview=rereview)}")
    parts.append(f"\n\nNext: sdlc_review_finalize({token}) once step 8 is done.")
    return "".join(parts)


@_tool("Finalize a review round (phase 3)", idempotent=True)
async def sdlc_review_finalize(token: str) -> str:
    """Return a review round's phase 3: steps 9–11 and the review-document template.

    Call only after `sdlc_review_consolidate` for the same `Round token:`,
    once step 8 is done. The document's header carries the token; a round
    whose token was never finalized is refused by `sdlc_implement --review`,
    `sdlc_review --verify` and `sdlc_iterate_round`. In iterate mode it
    returns `Reviewer model: <m>`. Refused before consolidation.
    """
    path, record = _round_record(token)
    if not record.get("consolidated_at"):
        raise Refusal(
            "not-consolidated",
            f"sdlc_review_consolidate({token}) was never called",
            "Step 8 consolidates the reviewers' findings and arrives in the return of "
            "sdlc_review_consolidate; steps 9–11 finish what it built.",
            f"sdlc_review_consolidate({token}), then step 8, then sdlc_review_finalize({token})",
        )
    record = dispatch_record.advance(path, record, "finalized", at=iterate_state.timestamp())
    # The metadata step 2 wrote carries the seal too, so a round stays
    # readable if its `dispatch/` directory is not kept with the review.
    if meta := pr_state.read_metadata(record["metadata"]):
        pr_state.write_metadata(
            record["metadata"], {**meta, "round_token": token, "finalized_at": record["finalized_at"]}
        )
    skill = _record_phase(record, "finalize")
    directives = [
        f"Review document directory: {record.get('directory')}",
        f"Review document: {record.get('document')}",
        *_review_round_directives(record["document"], record.get("round")),
        _round_token_directive(token, next_calls=False),
    ]
    if record.get("seeded_document"):
        directives.append(f"Seeded document: {record['seeded_document']}")
    if record.get("iterate"):
        # The model registration fixed; a record written before the field
        # reads it now.
        model = record.get("reviewer_model") or _reviewer_model(record.get("issue"))
        directives.append(f"Reviewer model: {model}")
    return (
        f"{skill}\n---\n\n" + "\n".join(directives)
        + f"\n\nReview document template:\n\n{_review_template(bool(record.get('iterate')))}"
    )


def _record_phase(record: dict, phase: str) -> str:
    """Return the skill text of ``phase`` for the round a dispatch record describes."""
    return review_phase(
        phase,
        rereview=_record_rereview(record),
        iterate=bool(record.get("iterate")),
        mode=record.get("mode"),
    )


def _record_rereview(record: dict) -> bool:
    """Return whether the round a dispatch record describes is a re-review."""
    return bool(record.get("seeded_document"))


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

    Call before acting on a finding known only from an outline or an
    enumeration; it is required. `document`: the `Review document:` or `Seeded document:` path;
    `ids` such as `["B1", "A7"]`, batched. A batch past 50,000 characters is
    cut, its `Not rendered (return limit):` line naming the call for the
    rest. Empty `ids` returns the enumeration: an id / severity / reference /
    title line per finding, then `Outside any tier:` and `Ids:`.
    """
    try:
        return pr_state.render_findings(document, ids)
    except (ValueError, OSError) as exc:
        raise Refusal(
            "invalid-document",
            f"sdlc_review_findings({document!r}, …)",
            f"{str(exc).rstrip('.')}. `document` is a review round under .sdlc/reviews/, taken "
            "verbatim from a `Review document:` or `Seeded document:` line.",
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
                pr_state.write_metadata(metadata, meta)
            except OSError as exc:
                note = f"\nNote: the graph status was not recorded in {metadata}: {exc}"
        else:
            note = f"\nNote: the graph status was not recorded: no readable metadata at {metadata}"
    return "\n".join(
        [graph.render(), *lines, f"Unresolved: {', '.join(unresolved) or 'none'}"]
    ) + note


@_tool("Render a review's findings overview", idempotent=True, gh=True)
async def sdlc_review_overview(
    pr_number: int | None = None, paths: list[str] | None = None, review: int | None = None
) -> str:
    """Render a review's rounds as a self-contained HTML overview page.

    Call after a review round or from the iterate summary. One of `pr_number`
    or `paths`; `review` defaults to the latest. Writes `review-<#>/overview.html`
    (and a graph overlay) by the rounds; returns paths and round lines.
    Refused (`one-target`) unless exactly one target is given; other failures
    answer `Overview not rendered:`. The overlay is written only beside a
    current graph.
    """
    _require_one_target("sdlc_review_overview", pr_number, paths)
    try:
        issue_number, directory = _review_directory(pr_number, paths)
    except pr_state.GhUnavailable as exc:
        return (
            f"Overview not rendered: the closing issue of PR #{pr_number} could not be resolved: {exc} "
            "(install or authenticate gh, or pass paths=…)"
        )
    if directory is None:
        return f"Overview not rendered: PR #{pr_number} closes no issue, so it has no review directory"
    if pr_state.flat_reviews(directory):
        return f"Overview not rendered: {pr_state.FlatLayout(directory, pr_state.flat_reviews(directory))}"
    if review is None:
        found = pr_state.iterations(issue_number, directory=directory)
        if not found:
            return f"Overview not rendered: no review under {directory.as_posix()}/"
        review = found[-1]
    top = _repo_top()
    try:
        written, lines, note, notices = overview.write(
            directory,
            issue_number=issue_number,
            review=review,
            top=top,
            subsystems=_config_section("subsystems"),
        )
    except (OSError, ValueError) as exc:
        return f"Overview not rendered: {exc}"
    shown = [overview.sanitize(path.resolve().as_posix(), top) for path in written]
    parts = [f"Overview: {shown[0]}"]
    if len(shown) > 1:
        parts.append(f"Overlay: {shown[1]}")
    elif note:
        parts.append(f"Overlay: {note}")
    parts += [f"Note: {notice}" for notice in notices]
    parts.append("Rounds:")
    parts += [f"- {line}" for line in lines]
    return "\n".join(parts)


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


def _session(session_id: str | None) -> str | None:
    """Return the Claude Code session driving the run: the id passed, else the server's own.

    The agent's id comes first: the server's environment is fixed when it
    starts, and a session may change under a server that lives on.
    """
    return session_id or iterate_state.current_session()


def _assumed_session(issue_number: int, session_id: str | None) -> str:
    """Return the line naming a session taken from the server's environment, or ``""``.

    It is ``""`` when ``session_id`` was passed or the environment names none;
    the server's id may be stale after `/clear` or `--resume`.
    """
    if session_id or (session := iterate_state.current_session()) is None:
        return ""
    return (
        f"Session: {session}, from the server's environment (no session_id passed). If "
        '`echo "$CLAUDE_CODE_SESSION_ID"` prints another id, record it with '
        f"`sdlc_iterate_gate({issue_number}, session_id=…)`.\n"
    )


def _token_spend(state: dict) -> tuple[iterate_state.TokenSpend | None, str | None]:
    """Count the run's token spend from its transcripts; return ``(spend, unavailable)``.

    ``unavailable`` is ``None``, or why the count could not be made: an
    unreadable count is unavailable, never zero.
    """
    try:
        spend = iterate_state.token_spend(
            state,
            iterate_state.projects_dir(),
            roles=guides.list_roles(_state.discovered),
            cwd=Path.cwd(),
        )
    except iterate_state.TranscriptsUnavailable as exc:
        return None, str(exc)
    return spend, None


def _render_models(state: dict) -> str:
    """Render the models a run's gate approved, and the session's model it was told."""
    models = iterate_state.recorded_models(state)
    told = state.get("session_model")
    reviewer = models["reviewer"]
    how = (
        "no model passed; reviewers run on the session's"
        if reviewer == "inherit"
        else "passed to each reviewer spawn, checked against transcripts"
    )
    return (
        f"reviewer {reviewer} ({how}), "
        f"remediator {models['remediator']} (recorded, not enforced)"
        f"{f'; session model {told}' if told else ''}"
    )


def _reviewer_model(issue_number: int | None) -> str:
    """Return the model an iterate round's reviewers run on: the run's gate answer, else the config's.

    Read from the run's state when one exists (`_iterate_state`,
    `iterate.recorded_models`), otherwise from the config as it reads on
    disk now.
    """
    state = _iterate_state(issue_number)
    if state is not None:
        return iterate_state.recorded_models(state)["reviewer"]
    return iterate_state.approved_models(_config_section("iterate"), None)["reviewer"]


def _control_round_state(state: dict) -> str:
    """Render the run's control round: approved or not, and recorded, due or not due."""
    approved = "approved" if state["budget"].get("control-round") else "not approved"
    if iterate_state.find_control_round(state):
        return f"{approved}, recorded"
    if approved == "not approved":
        return approved
    return f"{approved}, {'due' if iterate_state.control_due(state) else 'not due'}"


def _render_overrides(overrides: dict, config: dict | None) -> str:
    """Render a run's cap overrides beside the config value each replaces."""
    return ", ".join(
        f"{key} {json.dumps(value)}"
        + (f" (config {json.dumps(config.get(key))})" if config is not None else "")
        for key, value in sorted(overrides.items())
    )


def _render_state(state: dict, config: dict | None = None) -> str:
    """Render the parts of a run's state the loop reads at a resume.

    The caps shown are the run's own, from its state — the values the round,
    stage and check tools enforce — not the config's. ``config``, the
    config's ``iterate`` section, is what each override is shown beside.
    """
    rounds = state["rounds"]
    last = rounds[-1] if rounds else None
    budget = state["budget"]
    tokens = budget["tokens"] or "none"
    if budget["tokens"]:
        if budget.get("transcripts"):
            tokens = f"{tokens} (enforced from the session transcripts, weighted)"
        elif budget.get("token_counts"):
            tokens = f"{tokens} (enforced from the reported counts)"
        else:
            tokens = f"{tokens} (not enforced: no readable transcript and no token counts)"
    sessions = state.get("sessions") or []
    lines = [
        f"Status: {state['status']}",
        f"Approved file set: {', '.join(state['approved_files'])}",
        f"Push policy: {state['push']}",
        f"Budget: wall-clock {budget['wall-clock'] or 'none'}, tokens {tokens}"
        f"{', uncapped by explicit yes' if budget.get('uncapped') else ''}; "
        f"elapsed {iterate_state.elapsed_seconds(state)}s",
        f"Sessions: {', '.join(sessions) or 'none recorded'}",
        f"Caps: {json.dumps(state['caps'], sort_keys=True)}",
        *(
            [f"Overrides (this run): {_render_overrides(state['overrides'], config)}"]
            if state.get("overrides")
            else []
        ),
        *(["Hands-off: on (auto-accept, approved at the gate)"] if state.get("auto_accept") else []),
        f"Control round: {_control_round_state(state)}",
        f"Models: {_render_models(state)}",
        f"Frozen: {'yes, at ' + state['frozen']['rev'] if state['frozen'] else 'not yet (round 1 freezes)'}",
        f"Rounds: {iterate_state.loop_round(state)}"
        f"{' (and the control round)' if iterate_state.find_control_round(state) else ''}",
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


def _auto_scope_report(
    issue_number: int, sha: str, violations: list[iterate_state.Violation]
) -> str:
    """Render the hands-off reply to a commit that trips only the scope check."""
    report = "\n".join(v.render() for v in violations)
    return (
        f"AUTO-ACCEPT (scope): {sha[:12]} trips only the scope check, and the run is "
        "hands-off, so it is not escalated and stays unchecked until you decide: "
        "accept it if the change is needed for the finding it remediates, else "
        'decide "reverted" (the tool reverts it) and try the next remediation. '
        f'Record it with sdlc_iterate_record({issue_number}, event="auto-accept", '
        f'kind="scope", id="{sha[:12]}", decision="accepted"|"reverted", rationale="…").\n'
        f"{report}"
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
            recorded = ledger.record_commit(recorded, **commit, round=iterate_state.loop_round(state))
    if recorded != before:
        try:
            ledger.update_recorded(path, recorded)
        except (OSError, ValueError, TypeError) as exc:
            return f"\nNote: the iterate ledger's commit map was not written: {exc}"
    return ""


@_tool("Iterate an issue until clean", gh=True)
async def sdlc_iterate(
    issue_number: int,
    resume: bool = False,
    session_id: str | None = None,
    auto_accept: bool = False,
    overrides: dict | None = None,
) -> str:
    """Drive an issue through the pipeline, then review rounds until clean or escalated.

    Call when the user asks to iterate on #N or loop it until clean. Returns
    the iterate workflow, run in the main thread: implement, test, commit and
    pr, then remediation and `sdlc_review --verify` rounds. State lives at
    `.sdlc/iterate/issue-#<N>/state.json`; `resume=True` continues an escalated
    or interrupted run. With `resume=True`, pass `session_id`, what
    `echo "$CLAUDE_CODE_SESSION_ID"` prints. `auto_accept`: hands-off mode;
    `overrides`: iterate caps for this run.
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
            state = iterate_state.resume(
                iterate_state.load(path), caps=caps, session=_session(session_id)
            )
        except ValueError as exc:
            return f"Cannot resume the iterate run for #{issue_number}: {exc}"
        drift = iterate_state.frozen_drift(
            Path.cwd(), state, criteria=_issue_criteria(issue_number)
        )
        if note := _save(path, state, issue_number):
            parts.append(note.lstrip("\n") + "\n")
        escalation = iterate_state.last_escalation(state) or {}
        parts.append(_assumed_session(issue_number, session_id))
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
        config_caps, caps = caps, state["caps"]
        if auto_accept or overrides:
            parts.append(
                "Note: auto_accept and overrides are gate answers; at a resume, "
                "amend them with sdlc_iterate_gate after the user approves.\n"
            )
        if drift:
            parts.append(
                "Frozen-input drift: " + ", ".join(drift) + " changed while the "
                "run was stopped. Say so in the summary, then re-freeze with "
                "`sdlc_iterate_freeze(refreeze=True)` before the next round.\n"
            )
        parts.append(f"\n{_render_state(state, config_caps)}\n")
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
    else:
        try:
            guides.validate_overrides(overrides or {})
        except ValueError as exc:
            return f"Cannot start an iterate run for #{issue_number}: {exc}"
        config_caps = caps
        caps = iterate_state.apply_overrides(caps, overrides)
        if overrides:
            parts.append(
                f"Iterate overrides: {_render_overrides(overrides, config_caps)}; state "
                "them in the plan, then pass overrides={…} to sdlc_iterate_gate\n"
            )
        if auto_accept:
            parts.append(
                "Auto-accept: requested — state hands-off mode in the plan (the "
                "iterate skill's Hands-off mode); it needs the user's explicit yes, "
                "then pass auto_accept=True to sdlc_iterate_gate\n"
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
    control_round: bool | None = None,
    session_id: str | None = None,
    models: dict[str, str] | None = None,
    model: str | None = None,
    auto_accept: bool | None = None,
    overrides: dict | None = None,
) -> str:
    """Record the iterate run's up-front gate: approved files, budget, push policy, control round, models.

    Only from the iterate skill's step 2, after the user approves; at a
    resume, to record a change the user approved or the session.
    `session_id`: what `echo "$CLAUDE_CODE_SESSION_ID"` prints; `model`: yours,
    an alias or a transcript model id (`opus`, `claude-opus-5-5`); `models`:
    `{"reviewer", "remediator"}` → opus, sonnet, haiku, fable or inherit, a key
    left out keeping its current value; `remediator` is recorded, not
    enforced. An unknown key or name is refused as `Gate not recorded`.
    `auto_accept` only on the user's explicit yes; `overrides`: iterate caps
    for this run.
    """
    path = iterate_state.state_path(issue_number)
    session = _session(session_id)
    projects = iterate_state.projects_dir()
    assumed = ""
    try:
        caps = _config_section("iterate")
        current = iterate_state.load(path) if path.is_file() else {}
        # The sessions after this call; an id that is not a session id is refused.
        sessions = iterate_state.sessions_with(current.get("sessions") or [], session)
        unreadable = iterate_state.unreadable_transcripts(sessions, projects, Path.cwd())
        if current:
            assumed = _assumed_session(issue_number, session_id)
            state = iterate_state.amend_gate(
                current,
                approved_files=approved_files,
                push=push,
                wall_clock=wall_clock,
                tokens=tokens,
                uncapped=uncapped,
                token_counts=token_counts,
                unreadable=unreadable,
                session=session,
                control_round=control_round,
                models=models,
                model=model,
                caps=caps,
                auto_accept=auto_accept,
                overrides=overrides,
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
                unreadable=unreadable,
                session=session,
                control_round=(
                    caps["control-round"] if control_round is None else control_round
                ),
                models=models,
                model=model,
                auto_accept=bool(auto_accept),
                overrides=overrides,
                root=Path.cwd(),
            )
    except Refusal:
        raise
    except ValueError as exc:
        return f"Gate not recorded: {exc}"
    note = _save(path, state, issue_number)
    return (
        f"Gate recorded at {path}.\n{assumed}{_render_state(state, caps)}\n"
        f"{_remediator_note(state, projects)}{note}"
    )


def _remediator_note(state: dict, projects: Path) -> str:
    """Render the gate's statement of the session's model and the remediator setting.

    Remediation runs inline, in the main thread, so the loop cannot change
    its model: `remediator` is recorded, not enforced, and a value naming
    another model than the session's does not take effect.
    """
    try:
        records = iterate_state.transcript_models(state, projects, cwd=Path.cwd())
    except iterate_state.TranscriptsUnavailable:
        records = None
    session, found = iterate_state.resolve_session_model(state, records)
    source = {
        "transcripts": "from the session transcript",
        "gate": "as you named it",
    }.get(found, "no readable transcript and no `model` passed")
    remediator = iterate_state.recorded_models(state)["remediator"]
    line = (
        f"Session model: {session or 'unknown'} ({source}). The remediator model "
        f"({remediator}) is recorded, not enforced: remediation runs inline, in the main "
        "thread, on the session's model."
    )
    if remediator == "inherit":
        return line
    if session is None:
        line += (
            f" Note: the session's model is unknown, so whether remediator {remediator} takes "
            "effect cannot be checked; pass `model=` (your own model) to the gate."
        )
    elif iterate_state.model_alias(session) != remediator:
        line += (
            f" Note: remediator {remediator} will not take effect; remediation runs on {session}. "
            "If that is not the model the approved plan stated, tell the user and ask whether to proceed."
        )
    return line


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
    `PASS`, or records and returns an escalation; hands-off, a scope-only
    trip returns `AUTO-ACCEPT (scope)`.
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
    if state.get("auto_accept") and iterate_state.scope_only(violations):
        return _auto_scope_report(issue_number, sha, violations)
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
        "step 9: finalize (strip residue and lint it (sdlc_iterate_lint), autosquash, "
        'full suite, push only under each-round), then sdlc_iterate_record(event="finish", '
        'condition="clean")'
    ),
    "stop": "step 10: the run is escalated; write the summary and stop",
    "control": (
        "step 7: remediate the Gating: line (none: go straight to its review, item 4), "
        "then sdlc_review(pr_number=<PR>, verify=<review #>, iterate=True) and this tool again"
    ),
}
# A hands-off run answers its own batched confirmation (the iterate skill's
# Hands-off mode).
_NEXT_STEP_AUTO = {
    "confirm": (
        "step 8 (hands-off): answer each Confirm: line yourself, recording each with "
        'sdlc_iterate_record(event="auto-accept", kind="confirm", …), then '
        'event="confirm" naming every id'
    ),
}
# Not a verdict: the step a `continue` leads to when the control round is due.
_CONTROL_DUE_STEP = (
    "step 6: the approved control round — sdlc_review(pr_number=<PR>, verify=<review #>, "
    "iterate=True) over this HEAD, unchanged, with the same roles and reviewers per role, "
    "then this tool with control=True"
)


@_tool("Fold a review round into the run", idempotent=True, gh=True)
async def sdlc_iterate_round(
    issue_number: int,
    review_document: str,
    tokens_used: int | None = None,
    control: bool = False,
) -> str:
    """Fold a written review round into the iterate run and return the verdict.

    Only from the iterate skill, after every review round, with its document
    path; `tokens_used` only if reported (else counted from transcripts);
    `control=True` for the control round.
    The verdict names the next step; model notes are `Note:` lines.
    Hands-off, `AUTO-ACCEPT (scope)` holds the round and undecided churn
    escalates (`auto-accept-unrecorded`).
    Refused as `not-a-round-document`, `not-frozen`, `unsealed-round` or
    `not-a-control-round`.
    """
    path = iterate_state.state_path(issue_number)
    iteration = pr_state.iteration_of(review_document)
    if iteration is None:
        raise Refusal(
            "not-a-round-document",
            review_document,
            "Call after every review round with the document that round wrote: "
            ".sdlc/reviews/issue-#<N>/review-<#>/round-<k>.md.",
            f"sdlc_iterate_round({issue_number}, \"<the round's Review document: path>\")",
        )
    try:
        state = iterate_state.load(path)
        document = pr_state.parse_review_document(review_document, issue_number, iteration)
        repeat = bool(state["rounds"]) and state["rounds"][-1]["document"] == document.path
        if state["rounds"] and state["frozen"] is None and not repeat:
            raise _not_frozen(issue_number, "sdlc_iterate_round again")
        if control and not repeat:
            reasons = iterate_state.check_control(state, review_document)
            if reasons:
                raise Refusal(
                    "not-a-control-round",
                    f"{review_document}: " + "; ".join(reasons),
                    "Step 6 (control round): the control round reviews the previous "
                    "round's HEAD unchanged — the same head, a clean tree, no "
                    "remediation commit since — and a run has one.",
                    "stop and tell the user: this round cannot be the control round; "
                    "they may turn the control round off at the gate "
                    f"(sdlc_iterate_gate({issue_number}, control_round=False)) and record it as a "
                    "counted round",
                )
        if (
            not control
            and not repeat
            and iterate_state.control_due(state)
            and not iterate_state.check_control(state, review_document)
        ):
            # `invalid-arguments`, not the escalating `not-a-control-round`:
            # the round on disk is a valid control round and the corrected
            # call clears the refusal.
            raise Refusal(
                "invalid-arguments",
                f"control: {review_document} repeats the previous round's HEAD unchanged "
                "while the approved control round is due, and control=True was not passed",
                "Step 6 (control round): a round over loop round 1's code, unchanged, is "
                "the control round; recording it as a counted round would charge attempts "
                "no remediation earned and cannot be undone.",
                f"sdlc_iterate_round({issue_number}, \"{review_document}\", control=True)",
            )
        commit_note = ""
        if unchecked := iterate_state.unchecked_commits(Path.cwd(), state):
            hands_off = bool(state.get("auto_accept"))
            state, sha, violations = iterate_state.check_unchecked(
                Path.cwd(), state, criteria=_issue_criteria(issue_number), hold_scope=hands_off
            )
            passed = [c for c in unchecked if c in state["checked"] and c != sha]
            commit_note = _record_commits(issue_number, state, passed)
            if sha is not None and hands_off and iterate_state.scope_only(violations):
                note = _save(path, state, issue_number)
                return (
                    _auto_scope_report(issue_number, sha, violations)
                    + "\nThen call sdlc_iterate_round again."
                    + note
                    + commit_note
                )
            if sha is not None:
                note = _save(path, _escalate_check(state, sha, violations), issue_number)
                return _check_report(sha, violations) + note + commit_note
        if state.get("auto_accept") and not repeat and (
            churned := iterate_state.unresolved_churn(state)
        ):
            ids = ", ".join(sorted({c["finding"] for c in churned}))
            state = iterate_state.escalate(
                state,
                reason="auto-accept-unrecorded",
                resume_step="remediate",
                detail=f"churn flagged on {ids} with no decision recorded",
            )
            note = _save(path, state, issue_number)
            return (
                f"ESCALATE (auto-accept-unrecorded): churn was flagged on {ids} and no "
                'sdlc_iterate_record(event="auto-accept", kind="churn", …) decision was '
                "recorded before this round. The run is escalated and its state saved; "
                f"write the summary and stop.{note}{commit_note}"
            )
        spend, unavailable = (None, None) if tokens_used is not None or repeat else _token_spend(state)
        models = None if repeat else iterate_state.round_models(
            state,
            review_document,
            iterate_state.projects_dir(),
            control=control,
            cwd=Path.cwd(),
            records=spend.models if spend is not None else None,
        )
        state, verdict = iterate_state.record_round(
            state,
            document,
            tokens_used=tokens_used,
            spend=spend,
            unavailable=unavailable,
            head=attribution.round_head(review_document),
            control=control,
            models=models,
        )
    except dispatch_record.UnsealedRound as exc:
        raise Refusal.unsealed(
            exc,
            review_document,
            "call sdlc_iterate_round again",
        ) from exc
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
        if state.get("auto_accept"):
            step = _NEXT_STEP_AUTO.get(verdict.verdict, step)
        if verdict.verdict == "continue" and iterate_state.control_due(state):
            step = _CONTROL_DUE_STEP
        if verdict.reverts:
            step = step.replace("step 7: ", "step 7: sdlc_iterate_revert for the Revert: lines, then ", 1)
        lines.append(f"{verdict.verdict} — next: {step}")
    note = "" if verdict.repeat else _save(path, state, issue_number)
    recorded = state["rounds"][-1]
    if recorded.get("tokens_source") is not None:
        lines.append(f"tokens: {iterate_state.render_tokens(recorded['tokens_used'], recorded['tokens_source'])}")
    if verdict.gating:
        lines.append(f"Gating: {', '.join(verdict.gating)}")
    for plan in verdict.reverts:
        lines.append(
            f"Revert: {plan['commit']} — {plan['guard']}: it remediated "
            f"{plan['finding']} and caused {', '.join(plan['regressions'])}"
        )
    if verdict.debt:
        lines.append(f"Remaining debt (advisories no longer gate): {', '.join(verdict.debt)}")
    if verdict.deferred:
        lines.append(
            f"Deferred (not gating, for the batched confirmation): "
            f"{', '.join(verdict.deferred)}"
        )
    for item in verdict.confirm:
        lines.append(f"Confirm: `{item['id']}` — {item['how']} ({item['source']})")
    if verdict.repeat:
        lines.append(
            f"Note: {review_document} is already the last recorded round; the "
            "state is unchanged and this is the verdict recorded for it."
        )
    if state["rounds"][-1].get("control"):
        lines.append(_render_floor(state["rounds"][-1]))
        if state["rounds"][-1]["noise_floor"]["reviewers_per_role"] is None:
            lines.append(
                "Note: the control round's Composition line cannot be read, so its "
                "noise floor calibrates no later round: the stall rule, the latent "
                "release and the noise marks behave as without a control round"
            )
    elif verdict.latent:
        noise = f" — {verdict.noise} (against the control round's floor)" if verdict.noise else ""
        lines.append(
            f"Recall: {', '.join(verdict.latent)} latent — missed by an earlier "
            f"round; a review-quality metric no stop condition reads{noise}"
        )
    lines.extend(f"Note: {item}" for item in verdict.notes)
    if not verdict.repeat:
        lines.extend(f"Note: {item}" for item in (recorded.get("models") or {}).get("notes", []))
    return "\n".join(lines) + note + commit_note


def _render_floor(control: dict) -> str:
    """Render the control round's noise floor as the round tool's `Noise floor:` line."""
    floor = control["noise_floor"]

    def cells(grid: dict) -> str:
        found = [f"{tier} {basis} {n}" for tier, row in grid.items() for basis, n in row.items() if n]
        return ", ".join(found) or "none"

    flipped = "; ".join(f"{d} {cells(grid)}" for d, grid in floor["flipped"].items())
    if floor["reviewers_per_role"] is None:
        composed = "composition unreadable: the floor calibrates no later round"
    else:
        composed = (
            f"{floor['reviewers_per_role']} reviewer(s) per role across "
            f"{', '.join(floor['roles']) or 'no recorded roles'}"
        )
    return (
        f"Noise floor: new {cells(floor['new'])}; flipped {flipped}; "
        f"disagreement {floor['disagreement']}; {composed} — the control's "
        "new findings are attributed as usual and gate by the ordinary rules"
    )


@_tool("Record an iterate event", destructive=True)
async def sdlc_iterate_record(
    issue_number: int,
    event: Literal[
        "stage",
        "escalate",
        "confirm",
        "finish",
        "hypothesis",
        "finalize",
        "graph-refreshed",
        "auto-accept",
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
    kind: str | None = None,
    id: str | None = None,
    decision: str | None = None,
    rationale: str | None = None,
) -> str:
    """Record an iterate loop event in the run's state.

    Only from the iterate skill. Events: `stage`, `escalate`, `confirm`,
    `finish`, `hypothesis`, `finalize`, `graph-refreshed`, `auto-accept`;
    `escalate` and `finish` end the run. `finish` with `condition="clean"` is
    refused while the residue lint reports a hit or cannot run. `auto-accept`
    (hands-off runs only) records a decision: `kind`, `id`, `decision`, `rationale`.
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
        if event == "auto-accept":
            if not (kind and id and decision and rationale):
                raise _event_refusal(issue_number, "auto-accept", "kind, id, decision and rationale")
            if decision not in iterate_state.AUTO_ACCEPT_DECISIONS.get(kind, ()):
                table = "; ".join(
                    f"{k}: {' | '.join(v)}" for k, v in iterate_state.AUTO_ACCEPT_DECISIONS.items()
                )
                raise Refusal(
                    "invalid-arguments",
                    f"kind={kind!r}, decision={decision!r}",
                    "Hands-off mode resolves only the conflicts its kinds name; the frozen "
                    "judge and the caps are not kinds, and still escalate.",
                    f'sdlc_iterate_record({issue_number}, event="auto-accept", …) with one of {table}',
                )
            return _record_auto_accept(issue_number, path, state, kind, id, decision, rationale)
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
            residue = _finish_residue(state, condition)
            state = iterate_state.finish(state, condition=condition)
            outcome = "finished" + residue
    except Refusal:
        raise
    except ValueError as exc:
        return f"Event not recorded: {exc}"
    return outcome + _save(path, state, issue_number)


def _lint(state: dict, base: str | None) -> list[iterate_state.ResidueHit]:
    """Run the residue lint over ``base..HEAD`` (default: `iterate.resolve_base`); raise ``ValueError`` when it cannot run."""
    top = _repo_top()
    return iterate_state.residue(top, state, base or iterate_state.resolve_base(top, state))


def _finish_residue(state: dict, condition: str) -> str:
    """Lint the finalized branch before a ``finish`` records ``condition``; return its report.

    A ``clean`` finish raises ``ValueError`` listing the hits, or saying the
    lint could not run — the error runs toward a false escalation the user
    resolves by reading the hits, never toward a missed one. Any other
    condition is recorded whatever the lint finds, and the hits, or why the
    lint did not run, are returned as a ``Residue:`` block for the summary.
    On a hands-off run a ``clean`` finish drops the hits whose location has
    an accepted ``residue`` decision, and lists them in a ``Residue:`` block.
    """
    try:
        hits = _lint(state, None)
    except ValueError as exc:
        if condition == "clean":
            raise ValueError(f"the residue lint could not run, so the run cannot finish clean: {exc}") from exc
        return f"\nResidue: not linted: {exc}"
    accepted_block = ""
    if condition == "clean" and state.get("auto_accept"):
        accepted = {
            e["id"] for e in state.get("auto_accepted", []) if e["kind"] == "residue"
        }
        kept = [h for h in hits if h.where in accepted]
        hits = [h for h in hits if h.where not in accepted]
        if kept:
            accepted_block = (
                f"\nResidue: {len(kept)} hit(s) accepted under hands-off mode:\n"
                + iterate_state.render_residue(kept)
            )
    if not hits:
        return accepted_block
    report = iterate_state.render_residue(hits)
    if condition == "clean":
        raise ValueError(
            f"the finalized branch carries loop residue ({len(hits)} hit(s)); escalate with "
            f'reason `residue` and `resume_step="finalize"` — the resumed finalize pass strips '
            f"the residue among them; a legitimate hit is the user's to resolve:\n{report}"
        )
    return f"\nResidue: {len(hits)} hit(s), not refused for `{condition}`:\n{report}"


def _revert_commit(top: Path, sha: str, trailer: str | None = None) -> tuple[str, str]:
    """Revert ``sha`` as its own commit; return ``(revert sha, reverted subject)``.

    A revert of a `fixup!` remediation is itself a `fixup!` of the same
    target, so the finalize autosquash folds the remediation and its revert
    into one commit and neither survives. On a conflict the revert is
    aborted and ``ValueError`` raised.
    """
    try:
        attribution.git(top, "revert", "--no-commit", sha)
        subject = attribution.subject(attribution.message_of(top, sha))
        title = subject if subject.startswith("fixup! ") else f'Revert "{subject}"'
        message = ["-m", title, "-m", f"This reverts commit {sha}."]
        if trailer:
            message += ["-m", trailer]
        attribution.git(top, "commit", *message)
        return attribution.git(top, "rev-parse", "HEAD").strip(), subject
    except ValueError:
        try:
            attribution.git(top, "revert", "--abort")
        except ValueError:
            pass
        raise


def _record_auto_accept(
    issue_number: int, path: Path, state: dict, kind: str, id: str, decision: str, rationale: str
) -> str:
    """Check a hands-off decision against git where it needs to, then record it.

    ``scope``: the commit must trip only the scope check; ``accepted``
    records it as checked, ``reverted`` reverts it first. ``revert-conflict``:
    HEAD must be the checked, hand-resolved revert of a planned commit,
    recorded as that revert. ``residue``: ``id`` must be a current lint
    hit's location. ``autosquash-conflict``: ``id`` must name a commit.
    Raises ``ValueError`` (``Event not recorded``) when a check fails.
    """
    top = Path.cwd()
    review = ledger.current_review(state)
    note = ""
    commit_note = ""
    # The guards the state answers come first, so nothing is changed in git
    # for a decision that cannot be recorded.
    recorded = iterate_state.record_auto_accept(
        state, kind=kind, id=id, decision=decision, rationale=rationale, review=review
    )
    if kind == "scope":
        if state["frozen"] is None:
            raise _not_frozen(issue_number, "record the decision again")
        sha = iterate_state.resolve_commit(top, id)
        if sha in state.get("checked", []):
            raise ValueError(f"{id} is already checked; there is no scope trip to decide.")
        violations = iterate_state.check_remediation(
            top, state, commit=sha, criteria=_issue_criteria(issue_number)
        )
        if not iterate_state.scope_only(violations):
            raise ValueError(
                f"{id} does not trip only the scope check"
                + (" (the frozen judge trips: escalate it)" if violations else "")
                + "."
            )
        state = iterate_state.record_check(recorded, sha)
        if decision == "accepted":
            commit_note = _record_commits(issue_number, state, [sha])
        else:
            try:
                revert_sha, _ = _revert_commit(top, sha)
            except ValueError as exc:
                raise ValueError(f"reverting {sha[:7]} failed and was aborted: {exc}") from exc
            state = iterate_state.record_check(state, revert_sha)
            note = f" Reverted {sha[:7]} → {revert_sha[:7]}; try the next remediation."
    elif kind == "revert-conflict":
        plan = next(
            (p for p in state.get("pending_reverts", []) if p["commit"].startswith(id) or id.startswith(p["commit"])),
            None,
        )
        if plan is None:
            raise ValueError(f"{id} names no planned revert.")
        sha = iterate_state.resolve_commit(top, plan["commit"])
        head = iterate_state.resolve_commit(top, "HEAD")
        made = attribution.reverts(attribution.message_of(top, head))
        if made is None or not sha.startswith(made["commit"]):
            raise ValueError(
                f"HEAD is not the revert of {sha[:7]}: commit it with "
                f'"This reverts commit {sha}." and its Reverts: trailer.'
            )
        if head not in state.get("checked", []):
            raise ValueError(
                f"check the resolved revert first: sdlc_iterate_check({issue_number}, \"HEAD\")"
            )
        subject = attribution.subject(attribution.message_of(top, sha))
        state = iterate_state.record_revert(
            recorded, plan, revert_commit=head, reverted=sha, subject=subject
        )
    elif kind == "residue":
        if id not in {hit.where for hit in _lint(state, None)}:
            raise ValueError(f"{id} is not the location of a current residue hit.")
        state = recorded
    elif kind == "autosquash-conflict":
        iterate_state.resolve_commit(top, id)
        state = recorded
    else:
        state = recorded
    return "recorded" + note + _save(path, state, issue_number) + commit_note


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
            recorded,
            finding=finding,
            hypothesis=" ".join(hypothesis.split()),
            round=iterate_state.loop_round(state),
        )
    else:
        recorded = ledger.map_squashed(Path.cwd(), recorded, base)
        # The residue lint (`sdlc_iterate_lint`, the finish) reads from it.
        state["finalize_base"] = base
    try:
        ledger.update_recorded(path, recorded)
    except (OSError, ValueError, TypeError) as exc:
        # The hypothesis or the map is the event, and nothing can rebuild it.
        return f"Event not recorded: {exc}"
    return "recorded" + _save(iterate_state.state_path(issue_number), state, issue_number)


@_tool("Lint the branch for loop residue", read_only=True)
async def sdlc_iterate_lint(issue_number: int, base: str | None = None, body: str | None = None) -> str:
    """Lint the iterate run's branch, or a PR `body`, for loop residue; records nothing.

    Only from the iterate skill's finalize pass and `sdlc_pr` in iterate mode.
    `base` (default: the merge-base with the default branch) sets the range;
    `body` checks that text for ids and paths only, ignoring `base`. Returns
    `no hits`, `<n> hit(s):` and the hits, or `Lint could not run:`.
    """
    try:
        state = iterate_state.load(iterate_state.state_path(issue_number))
        if body is not None:
            hits = iterate_state.residue_in_text(body, state, kinds=("id", "path"))
        else:
            hits = _lint(state, base)
    except ValueError as exc:
        return f"Lint could not run: {exc}"
    if not hits:
        return "no hits"
    return f"{len(hits)} hit(s):\n{iterate_state.render_residue(hits)}"


@_tool("Render the iterate summary's counts", read_only=True)
async def sdlc_iterate_summary(issue_number: int, prose: str | None = None) -> str:
    """Render the iterate summary's counts from the ledger into `prose`'s `{{token}}`s.

    Only from the iterate skill's summary and `sdlc_pr` in iterate mode.
    Without `prose`, renders a default sentence set. Refused (`invalid-prose`)
    when `prose` types a count or names an unknown token; `Summary not
    rendered:` when a round document cannot be read.
    """
    path = iterate_state.state_path(issue_number)
    try:
        state = iterate_state.load(path)
    except ValueError as exc:
        return f"Summary not rendered: {exc}"
    for summary in state["rounds"]:
        document = summary["document"]
        if ledger.parse_round(document, issue_number, pr_state.iteration_of(document) or 1) is None:
            return f"Summary not rendered: round document {document} cannot be read"
    text = ledger.DEFAULT_SUMMARY_PROSE if prose is None else prose
    ledgers = [
        built
        for _, built in ledger.build_all(
            state, issue_number=issue_number, repo=Path.cwd(), state_path=path.as_posix()
        )
    ]
    counts = ledger.summary_counts(state, ledgers)
    try:
        return ledger.render_summary(text, counts)
    except ValueError as exc:
        raise Refusal(
            "invalid-prose",
            _listed(str(exc).splitlines(), "problem", Refusal.SUBJECT_LIMIT),
            "Every count the summary states is rendered from the ledger: prose "
            "writes `{{token}}` where it needs one, one of "
            + ", ".join(ledger.SUMMARY_TOKENS)
            + ", and types no number next to a count word.",
            f"sdlc_iterate_summary({issue_number}, prose=…) with every typed count in "
            "the draft replaced by its token, not only those listed",
        ) from exc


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
    # The round being attributed is the next counted one; a control round,
    # which is not counted, is attributed as the round after the one it repeats.
    round = iterate_state.loop_round(state) + 1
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
    before its commit. Returns `PASS`, `ADMIT` or `ESCALATE (churn)`, or
    hands-off `AUTO-ACCEPT (churn)`.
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
        and finding_record.confirmed_by_user is None
    )
    state = iterate_state.record_churn(state, finding, entries, admitted=admitted)
    if admitted:
        note = _save(path, state, issue_number)
        return (
            f"ADMIT: {finding} is a defect the last round confirmed with a failing "
            "artifact, so the earlier remediation was the bug; commit as usual. "
            f"Churn: {report}.{note}"
        )
    if state.get("auto_accept"):
        note = _save(path, state, issue_number)
        return (
            f"AUTO-ACCEPT (churn): the staged patch for {finding} reverses {report}. "
            "The run is hands-off: read the hunks (lines are matched by text per file), "
            f'then sdlc_iterate_record({issue_number}, event="auto-accept", kind="churn", '
            f'id="{finding}", decision="accepted" (commit it) or "dropped" (discard the '
            'staged patch and try the next remediation), rationale="…") before the next round.'
            f"{note}"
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
    printed `Revert:` lines; each is reverted as its own commit. Hands-off,
    a conflict returns `AUTO-ACCEPT (revert-conflict)`.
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
            revert_commit, subject = _revert_commit(top, sha, trailer)
        except ValueError as exc:
            if state.get("auto_accept"):
                note = _save(path, state, issue_number)
                made = f"Reverted {'; '.join(done)}. " if done else ""
                return (
                    f"{made}AUTO-ACCEPT (revert-conflict): reverting {sha[:7]} conflicted and "
                    f"was aborted: {exc}. Resolve it by hand: git revert --no-commit {sha}, "
                    "fix the conflicts, then commit with -m \"<its subject, or Revert \"…\">\" "
                    f'-m "This reverts commit {sha}." -m "{trailer}"; run the suite, '
                    f'sdlc_iterate_check({issue_number}, "HEAD"), then '
                    f'sdlc_iterate_record({issue_number}, event="auto-accept", '
                    f'kind="revert-conflict", id="{sha[:7]}", decision="resolved", '
                    'rationale="…"), then sdlc_iterate_revert again for the rest.'
                    f"{note}"
                )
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
