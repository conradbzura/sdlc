"""SDLC MCP server — exposes pipeline skills as MCP tools and guides as resources."""

import hashlib
import json
import re
from pathlib import Path
from typing import Literal

from mcp.server.fastmcp import FastMCP

from sdlc import attribution, facets, guides, ledger, pr_state
from sdlc import iterate as iterate_state

PACKAGE_DIR = Path(__file__).resolve().parent
SKILLS_DIR = PACKAGE_DIR / "skills"
AGENTS_MD_PATH = PACKAGE_DIR / "AGENTS.md"
ROLE_TEMPLATE_PATH = PACKAGE_DIR / "role-template.md"
REVIEW_TEMPLATE_PATH = PACKAGE_DIR / "review-template.md"
REVIEW_RATIONALE_PATH = PACKAGE_DIR / "review-rationale.md"

_state = guides.load_state(cwd=Path.cwd(), package_dir=PACKAGE_DIR)

mcp = FastMCP(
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


@mcp.tool()
async def sdlc_issue(
    issue_number: int | None = None, context: str | None = None
) -> str:
    """Draft and push a GitHub issue, or update an existing one.

    Use when the user says "issue", "file an issue", "create an issue",
    "open a bug report", or similar. If `.issue.md` exists in the repo root,
    it is used as the source. Otherwise the issue is drafted interactively.
    When an issue number is provided, the existing issue is updated instead of
    a new one being created.

    Args:
        issue_number: Optional GitHub issue number to update. When omitted, a
            new issue is drafted; when provided, enter the update workflow.
        context: Optional description of the problem or feature to file.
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


@mcp.tool()
async def sdlc_implement(
    number: int,
    target: str | None = None,
    review: int | str | None = None,
    iterate: bool = False,
) -> str:
    """Implement a GitHub issue or address local review feedback on a PR.

    Use when the user says "implement", "implement #N", or similar.
    Pass an issue number for a fresh start; pass a PR number to continue
    work on an in-progress PR or to address review feedback.

    The endpoint inspects the GitHub state for ``number`` and the ``review``
    selector, then returns one of three skill prompts: the fresh-implementation
    prompt, the continue-on-existing-branch prompt, or the feedback-remediation
    prompt sourced from a local review document under
    ``.sdlc/reviews/issue-#<N>/``. If ``gh`` is unavailable, falls back to the
    fresh prompt with a diagnostic note.

    Args:
        number: An issue number or an open PR number.
        target: Optional branch to override the resolved default. When set,
            a fresh implementation creates its branch from this branch instead
            of the repo default. Ignored on the continue and feedback paths,
            which operate on an existing branch.
        review: Polymorphic review-feedback selector.
            * ``None`` (default) — load the latest local review document for
              the closing issue when one exists; otherwise route to the
              continue (linked PR) or fresh (bare issue) prompt.
            * ``int`` — load that exact local review iteration. A missing
              iteration returns a clear diagnostic string.
            * ``str`` — a GitHub PR URL whose review feedback is converted into
              a new local review document (next iteration) and consumed. A
              non-PR-URL string returns a clear diagnostic string.
        iterate: Set by the `sdlc_iterate` loop only. Keeps the skill's
            **Iterate mode** section, which waives its named approval rules,
            and appends the `Iterate mode:` directive. Only the fresh and
            feedback prompts have that section: the `implement-continue`
            prompt has none, so the flag changes nothing there, and the loop
            escalates on receiving it. The feedback prompt also carries a
            `Reverted remediations:` directive once the run has reverted
            a remediation.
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
        return (
            f"Could not load the requested review feedback for #{number}: "
            f"{exc}"
        )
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


@mcp.tool()
async def sdlc_test(issue_number: int, iterate: bool = False) -> str:
    """Analyze code changes and write comprehensive tests.

    Use when the user says "test", "test #N", "write tests for #N",
    or similar. Analyzes what changed, evaluates existing coverage,
    and plans new tests targeting 100% coverage of public APIs.

    Args:
        issue_number: The GitHub issue number to write tests for.
        iterate: Set by the `sdlc_iterate` loop only; see `sdlc_implement`.
    """
    skill = _skill("test", iterate=iterate)
    parts = [f"{skill}\n---\n\nTarget issue: #{issue_number}"]
    repo_directive = _resolve_target_repo_directive()
    if repo_directive is not None:
        parts.append(f"\n\n{repo_directive}")
    return "".join(parts)


@mcp.tool()
async def sdlc_commit(iterate: bool = False) -> str:
    """Stage and commit changes with atomic, well-described commits.

    Use when the user says "commit", "commit my changes", "stage and commit",
    or similar. Analyzes the working tree diff, groups changes by logical kind,
    and creates disciplined atomic commits with conventional-commit messages.

    Args:
        iterate: Set by the `sdlc_iterate` loop only; see `sdlc_implement`.
    """
    skill = _skill("commit", iterate=iterate)
    repo_directive = _resolve_target_repo_directive()
    if repo_directive is None:
        return skill
    return f"{skill}\n---\n\n{repo_directive}"


@mcp.tool()
async def sdlc_pr(
    issue_number: int, target: str | None = None, iterate: bool = False
) -> str:
    """Review changes and create a draft pull request.

    Use when the user says "pr", "create a PR for #N", "open a PR",
    or similar. Reviews the branch diff and drafts a PR description
    based on what was actually implemented.

    Args:
        issue_number: The GitHub issue number to create a PR for.
        target: Optional branch to override the resolved default. When set,
            the PR is based against this branch instead of the repo default.
        iterate: Set by the `sdlc_iterate` loop only; see `sdlc_implement`.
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
            # bare GhUnavailable is not, because this function's contract —
            # `sdlc_review`'s docstring and AGENTS.md alike — enumerates its
            # failures as ValueError, and the two raised just below are.
            raise ValueError(
                f"--verify {verify} was requested for PR #{pr_number}, but the "
                f"closing issue could not be resolved: {exc}. Without it there "
                "is no .sdlc/reviews/issue-#<N>/ directory to read "
                f"review-{verify}.md from. Install or authenticate gh, or run "
                "the review in paths mode."
            ) from exc
        if issue_number is None:
            raise ValueError(
                f"--verify {verify} was requested for PR #{pr_number}, but the "
                "PR closes no issue, so there is no .sdlc/reviews/issue-#<N>/ "
                "directory to read the review document from."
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


@mcp.tool()
async def sdlc_review(
    pr_number: int | None = None,
    paths: list[str] | None = None,
    roles: list[str] | None = None,
    subagents: int | None = None,
    verify: int | None = None,
    iterate: bool = False,
) -> str:
    """Review an open PR, or a set of local paths, into a consolidated document.

    Use when the user says "review", "review PR #N", "review this PR",
    "review these files", or similar. Exactly one target MUST be supplied:

    - **PR mode** (`pr_number`): review the PR diff. Spawns `subagents`
      reviewer(s) per role across `roles` (`subagents × len(roles)` reviewer
      subagents total), each reviewing the diff through its role's lens and
      confined to that role's `guide-map.role` files. The main session agent
      consolidates their findings into a single
      `.sdlc/reviews/issue-#<N>/review-<iteration>.md`. The linked issue `<N>`
      is resolved here via the `closingIssuesReferences` relationship (with a
      PR-body fallback) and supplied to the skill.
    - **PATHS mode** (`paths`): review the literal file paths and globs as they
      stand in the working tree — no PR, no diff, no linked issue, and no `gh`.
      The skill expands the globs and reviews each matched file's whole
      contents. Reviewers and consolidation work the same way, but the document
      lives at `.sdlc/reviews/<slug>/review-<iteration>.md`, where `<slug>` is
      derived deterministically from the raw `paths` strings (see
      `_paths_slug`) so successive runs of the same target accumulate together.

    `verify` makes the run a **re-review** rather than a fresh one: it loads
    the latest round of review `<verify>` for the active target, seeds the
    reviewers with its findings, and writes the result as the NEXT round —
    `review-<verify>.<k>.md`, beside the earlier rounds, which are never
    modified. Each round may close a finding whose remediation is present,
    reject one that does not hold up, or add one the current state newly
    exposes. The chain terminates when no blocking findings remain; advisory
    and incidental findings carry forward and neither gates.

    Nothing here runs `git` or commits anything: a review's history is the
    sequence of round files, each recording what it closed and why.

    Nothing is posted to GitHub in any mode.

    Args:
        pr_number: The PR number to review. Mutually exclusive with `paths`.
        paths: Literal file paths and/or globs to review in place. Mutually
            exclusive with `pr_number`.
        roles: Review-role stems to run, one reviewer set per role. On a
            fresh round, defaults to ["general-purpose"] when omitted. On a
            re-review, defaults to the roles named on the seeded document's
            Composition line, falling back to ["general-purpose"] only when
            none are recorded — a seeded finding whose originating role is
            absent from a pass has no reviewer and carries unexamined, so
            passing an explicit list that does not cover the seeded roles
            narrows coverage rather than widening it.
        subagents: Number of independent reviewers to run per role. Defaults
            to 1, or to 2 in iterate mode.
        verify: When set, re-review review `<verify>` for the active target
            instead of starting a fresh chain, seeding from its latest round
            and writing the next. Raises `ValueError` when no target is supplied (the
            exactly-one-target guard), when a PR target closes no issue (no
            issue directory to read from), or when the target has no round of
            review `<verify>`. An explicit `roles` list that fails to cover
            the seeded document's roles emits a coverage warning naming the
            uncovered ones, as does a Composition line that cannot be read.
        iterate: Set by the `sdlc_iterate` loop only. Keeps the review
            skill's iterate spans — executing `defect` artifacts, gating
            advisories, the Pending confirmation ledger, the clean-tree rule,
            origin attribution and the dispositions section — and appends the
            `Iterate mode:` directive with the run's push policy. A re-review
            also appends `Confirmation answers:` once the batched confirmation
            has run, and `Reverted remediations:` once the loop has reverted a
            remediation since the last round. Outside it the termination
            predicate is unchanged.
    """
    if subagents is None:
        subagents = iterate_state.REVIEWERS_PER_ROLE if iterate else 1
    if (pr_number is None) == (paths is None):
        raise ValueError(
            "sdlc_review requires exactly one target: pass either pr_number "
            "(PR mode) or paths (paths mode), not both and not neither."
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


@mcp.tool()
async def sdlc_understand_chat(query: str) -> str:
    """Answer questions about the codebase using the knowledge graph.

    Use to gather architectural context — component summaries, relationships,
    and layer assignments — that informs planning, scoping, and review.

    Args:
        query: The question about the codebase to answer.
    """
    skill = _read_skill("understand-chat")
    return f"{skill}\n---\n\nQuery: {query}"


@mcp.tool()
async def sdlc_guides_for(
    paths: list[str], kind: Literal["test", "style"]
) -> list[str]:
    """Resolve which guides apply to a set of file paths.

    Returns a deduplicated list of `sdlc://guides/{kind}/{stem}` URIs whose
    glob patterns match any of the given paths. Read each returned URI to
    obtain the guide content.

    Args:
        paths: File paths (relative to project root) to resolve guides for.
        kind: Guide namespace — "test" or "style".
    """
    stems = guides.resolve_guides(paths, kind, _state.guide_map, _state.discovered)
    return [f"sdlc://guides/{kind}/{stem}" for stem in stems]


@mcp.tool()
async def sdlc_roles() -> list[str]:
    """List the available review roles as resource URIs.

    Returns a list of `sdlc://guides/role/{stem}` URIs, one per discovered
    role (bundled or user-supplied). Read each URI to obtain the role's lens,
    blocking policy, and focus globs.
    """
    return [
        f"sdlc://guides/role/{stem}" for stem in guides.list_roles(_state.discovered)
    ]


@mcp.tool()
async def sdlc_role_scope(paths: list[str], role: str) -> list[str]:
    """Return the subset of `paths` that seeds a role's review scope.

    Performs the reverse lookup over the server's already-merged
    `guide-map.role` (default config deep-merged with `.sdlc/config.json`) and
    intersects the role's globs with `paths` using the same
    `pathlib.PurePath.full_match` semantics `sdlc_guides_for` uses. The
    `sdlc_review` skill calls this to seed each reviewer's scope instead of
    re-deriving the merge and glob match by hand. The result is a SEED, not a
    boundary: it can only contain paths that were passed in, so a review whose
    scope is defined by an issue rather than by a diff extends it (see the
    skill's "Context and scope" section). The role's globs remain the outer
    bound, and the skill re-calls this per finding to enforce it. An empty list
    means the role maps to none of the given paths (a role with no
    `guide-map.role` entry, or a real role whose globs match no changed file);
    callers MUST distinguish those cases (see the review skill). The bundled
    `general-purpose` role maps to `**/*`, so every path is in scope.

    Args:
        paths: File paths (relative to project root) to scope — the PR's
            changed files when seeding, or a single finding's file when the
            skill validates which role that finding belongs to.
        role: The review-role stem to scope `paths` for.
    """
    return guides.files_for_role(paths, role, _state.guide_map)


@mcp.tool()
async def sdlc_review_findings(document: str, ids: list[str]) -> str:
    """Return the full text of specific findings from a review document.

    The endpoints inject a review document as an OUTLINE — every finding's
    heading, reference and touched commit, with the issue text and remediation
    checklist elided behind a marker. Call this when you reach a finding you
    have to act on: composing a reviewer's phase-2 message, applying a
    disposition, or walking a remediation with the user.

    Unlike `sdlc://review-rationale`, which is read on a symptom and may be
    skipped, this fetch is REQUIRED at the point of use. A finding's body is
    what a disposition or a remediation is judged against; acting on an
    elided finding means acting on a body you never read.

    Args:
        document: The review document path, taken verbatim from the injected
            `Review document:` or `Seeded from:` directive. Must resolve
            inside `.sdlc/reviews/`.
        ids: Finding ids to fetch, e.g. `["B1", "B4", "A7"]`. Batch a whole
            role's subset in one call rather than fetching one at a time. An
            id the document does not hold is named in the result. Pass an
            EMPTY list to get the enumeration instead — every finding as one
            `id / severity / reference / title` line with no bodies, then an
            `Outside any tier:` line, then a trailing `Ids:` line for
            comparing id sets. Use that to reconcile a seeded block against
            the file, or to order a remediation walk, without paying for a
            body you are not going to read. `Outside any tier:` names every
            well-formed finding heading that parsed OUTSIDE every severity
            tier — those are not findings, carry no severity and get no
            disposition, and they are the only thing in a review document
            that goes missing without raising. It reads `none` when there are
            none, so an absent line means an older server rather than a clean
            document.
    """
    try:
        return pr_state.render_findings(document, ids)
    except (ValueError, OSError) as exc:
        return f"Error: {exc}"


@mcp.tool()
async def sdlc_review_facets(findings: list[dict], metadata: str | None = None) -> str:
    """Resolve each finding's subsystem and knowledge-graph anchor for consolidation.

    Call from the review's step 8 once every round, once the findings have
    ids, with every finding that has no `**Subsystem:**` line yet — the new
    ones, and a carried finding written before the facets existed — or with
    an empty list when there are none, which records the graph status alone.
    A carried finding keeps the facets it was written with. Returns:

    * `Graph: current at <sha> …` or `Graph: <absent|incompatible|stale>
      (<why>) …`. Only a graph in Understand-Anything's format
      (`.understand-anything/knowledge-graph.json` with
      `project.gitCommitHash` and `nodes[]` carrying `id` and `type`) whose
      commit is the round's HEAD is current; any other is treated as absent.
      With `metadata`, the status is also recorded in that file as `graph`.
    * One `<id>: subsystem: <name>` line per finding — write
      `**Subsystem:** <name>` on it — or `<id>: subsystem: unresolved (<why>)`
      when the reference names no file; write that value as given, so the
      finding is reported rather than dropped. A line may end
      `; anchor: `<node>` @ `<sha>`` — write `**Anchor:** `<node>` @ `<sha>``
      on that finding. No anchor, no line.
    * `Unresolved: <ids>` or `Unresolved: none`.
    * With `metadata`, a final `Note:` line when the status could not be
      recorded in that file.

    The subsystem is the first pattern of the config's `subsystems` glob map
    the reference's file matches, else its top-level directory (`.` at the
    repository top). A refusal returns `Facets not resolved: <why>`.

    Args:
        findings: One object per finding, `{"id": "B4", "reference":
            "src/x.py:12"}`, the reference as the finding's `**Reference:**`
            line gives it.
        metadata: The `Review metadata:` path of the round being consolidated.
            Its `head` is the round's HEAD (else `git rev-parse HEAD`), and
            the graph status is written into it.
    """
    if not isinstance(findings, list) or not all(
        isinstance(f, dict) and str(f.get("id", "")).strip() for f in findings
    ):
        return "Facets not resolved: findings must be a list of objects, each with an id and a reference."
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


@mcp.tool()
async def sdlc_role(name: str) -> str:
    """Author a review role document.

    Use when the user says "role", "create a role", "add a review role",
    or similar. Drafts a role document (lens, blocking policy, focus globs)
    and, on approval, writes it to `.sdlc/guides/role/<name>.md`.

    Args:
        name: The role name (stem) to author, e.g. "architect".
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


@mcp.tool()
async def sdlc_iterate(issue_number: int, resume: bool = False) -> str:
    """Drive an issue through the pipeline and repeated review rounds until done.

    Use when the user says "iterate", "iterate on #N", "loop #N until clean",
    or similar. Returns the `iterate` skill, which the agent runs in its MAIN
    thread, calling each stage's skill inline with `iterate=True`: implement,
    test, commit and pr, then `sdlc_implement --review` → commit →
    `sdlc_review --verify` rounds until the run terminates clean or
    escalates. One up-front gate — the plan with its approved file set, the
    budget and the push policy — is the only approval asked for.

    The run's state lives at `.sdlc/iterate/issue-#<N>/state.json`. An
    escalation ends the run and leaves that state; `resume` continues it.
    A refusal is returned as a string beginning `Cannot start an iterate
    run for #<N>:` or `Cannot resume the iterate run for #<N>:`; a fresh
    start over an existing state file returns `An iterate run for #<N>
    already exists at <path> (status: …). Pass resume=True …`. A resumed
    run's reply may carry `Note:` lines when the graph config or the
    iterate ledger could not be written.

    Args:
        issue_number: The GitHub issue to iterate on.
        resume: Continue the escalated (or interrupted) run for this issue
            from its recorded step instead of starting a new one. The run
            takes the caps of the config as it reads on disk now, so raising
            a cap is how a cap stop is resolved, with no server restart; its
            recorded rounds and attempts are kept.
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


@mcp.tool()
async def sdlc_iterate_gate(
    issue_number: int,
    approved_files: list[str] | None = None,
    push: str | None = None,
    wall_clock: str | None = None,
    tokens: int | None = None,
    uncapped: bool = False,
    token_counts: bool | None = None,
) -> str:
    """Record the up-front gate the user approved, starting the iterate run's clock.

    Call once, right after the user approves the plan, its approved file set,
    the budget and the push policy together. At a resume, call it again only
    to record a change the user approved: pass only what changed, and every
    other argument is kept. Returns `Gate recorded at <path>.` and the
    rendered state, or a refusal beginning `Gate not recorded:`. A reply
    may end with `Note:` lines when the graph config or the iterate ledger
    could not be written; the run's state is saved either way.

    Args:
        issue_number: The issue being iterated on.
        approved_files: The approved file set — paths or globs (matched with
            `PurePath.full_match`); a directory entry (`src/sdlc/`) is
            recorded as `src/sdlc/**`. A remediation commit touching anything
            else escalates. Required for a new run.
        push: `never` or `each-round`. Defaults to the config's `iterate.push`.
        wall_clock: Wall-clock budget such as `2h`, or `none` for no cap.
            Defaults to the config's `iterate.budget.wall-clock`.
        tokens: Token budget, or 0 for no cap. Defaults to the config's.
        uncapped: Pass True only when the user explicitly said yes to a run
            with no enforceable cap. Re-checked at a resume whenever the
            budget changes.
        token_counts: True when you can report the run's token use at each
            round (`sdlc_iterate_round(tokens_used=…)`). Without it a token cap
            is not enforced, so a budget whose only cap is tokens counts as
            uncapped. Defaults to False for a new run.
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
            return "Gate not recorded: a new run needs approved_files."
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
    except ValueError as exc:
        return f"Gate not recorded: {exc}"
    note = _save(path, state, issue_number)
    return f"Gate recorded at {path}.\n{_render_state(state)}{note}"


@mcp.tool()
async def sdlc_iterate_freeze(issue_number: int, refreeze: bool = False) -> str:
    """Freeze the judge at round 1: hash the guides, roles, config, criteria and tests.

    Call once, after the round-1 review document is written and before any
    remediation. From then on a remediation commit that changes a frozen
    input escalates (`sdlc_iterate_check`). Tests are read from HEAD's
    committed tree, so commit before freezing. Returns `Frozen at <rev>: …`,
    `Already frozen at <rev>; pass refreeze=True to replace it.` when a
    manifest exists and `refreeze` is not set, or a refusal beginning
    `Not frozen:`. A reply may end with `Note:` lines when the graph config
    or the iterate ledger could not be written; the run's state is saved
    either way.

    Args:
        issue_number: The issue being iterated on.
        refreeze: Replace an existing manifest. Only at a resume where the
            user changed a frozen input while the run was stopped.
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


@mcp.tool()
async def sdlc_iterate_check(issue_number: int, commit: str = "HEAD") -> str:
    """Run the frozen-judge and scope checks on one remediation commit.

    Call after every remediation commit. The commit is compared with its
    parent. It escalates — and this call records the escalation — when the
    commit changes a frozen guide, role, config, the acceptance criteria or a
    pre-existing test; deletes or skips a test; weakens an assertion; adds a
    `noqa` / `type: ignore` / `pragma` suppression; touches a file outside the
    approved set; changes a public Python signature; or exceeds
    `max-remediation-lines`. Returns `PASS` otherwise. Each commit checked
    is recorded, and `sdlc_iterate_round` checks any commit since the freeze
    that was not. A check that cannot run — including one before the judge
    is frozen — is recorded as an escalation too, never a `PASS`. Returns
    `PASS: …`, `ESCALATE (<reason>): …` when it recorded an escalation, or
    `Check could not run: <why>. Treat it as an escalation.` when no run
    state can be read, so nothing was recorded. A `PASS` records the
    commit's `Remediates:` findings in the review's ledger, and may end with
    `Note: the iterate ledger's commit map was not written: …`. A reply may
    end with `Note:` lines when the graph config or the iterate ledger could
    not be written, and with a `Graph refresh due:` request when it ended
    the run; the run's state is saved either way.

    Args:
        issue_number: The issue being iterated on.
        commit: The remediation commit. Defaults to HEAD.
    """
    path = iterate_state.state_path(issue_number)
    try:
        state = iterate_state.load(path)
    except ValueError as exc:
        return f"Check could not run: {exc}. Treat it as an escalation."
    try:
        if state["frozen"] is None:
            raise ValueError(
                "the judge is not frozen, so the frozen-judge checks cannot run; "
                "call sdlc_iterate_freeze after the first round"
            )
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


@mcp.tool()
async def sdlc_iterate_round(
    issue_number: int, review_document: str, tokens_used: int | None = None
) -> str:
    """Fold a written review round into the run and say what the loop does next.

    Call after every review round, with the document that round wrote. Returns
    one verdict: `continue` (remediate the gating findings), `confirm`
    (nothing gates; run the batched confirmation now), `clean` (finalize), or
    `stop: <condition>` — `budget`, `max-rounds`, `regression-trip`,
    `displaced-problem` (a regression of its remediated finding's nature at
    a new reference), `max-attempts-per-finding` or `stall-rounds` — which
    this call records as an escalation. Below it, on a `continue` verdict:
    a `Revert: <sha> — <guard>` line per remediation the round's new
    regressions call for (carry them out with `sdlc_iterate_revert`); any
    other verdict notes them as not reverted, since the loop does not
    continue. Then a `Recall:` line naming the round's new `latent`
    findings, a review-quality metric no stop condition reads, and a
    `Note:` naming any new regression whose nature is unassigned, which the
    displaced-problem check skips. The round is also written to the
    review's ledger, `.sdlc/reviews/issue-#<N>/iterate-<#>.json`. The
    verdict's line ends with ` — next: <step>`, the loop step it leads to.
    Before folding the round in it checks every commit since the freeze
    that `sdlc_iterate_check` has not, and returns `ESCALATE` — recorded,
    the round not folded in — when one trips the check. A round after the
    first is refused until `sdlc_iterate_freeze` has run. Calling it again
    with the round recorded last changes nothing and repeats that round's
    verdict, so a retried call is safe. A refusal, recording nothing,
    returns `Not a review round document: <path>` or `Round not recorded:
    <why>`. A reply that saves state may end with the `Graph refresh due:`
    request and with `Note:` lines when the graph config, the iterate
    ledger or its commit map could not be written; the run's state is saved
    either way.

    Args:
        issue_number: The issue being iterated on.
        review_document: The path of the round the review just wrote.
        tokens_used: The run's token use so far, when known; checked against
            a token budget.
    """
    path = iterate_state.state_path(issue_number)
    iteration = pr_state.iteration_of(review_document)
    if iteration is None:
        return f"Not a review round document: {review_document}"
    try:
        state = iterate_state.load(path)
        document = pr_state.parse_review_document(review_document, issue_number, iteration)
        repeat = bool(state["rounds"]) and state["rounds"][-1]["document"] == document.path
        if state["rounds"] and state["frozen"] is None and not repeat:
            return (
                "Round not recorded: the judge is not frozen. Call "
                "sdlc_iterate_freeze after the first round, before any other is recorded."
            )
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


@mcp.tool()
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
    """Record a loop event in the iterate run's state.

    * `stage` — a stage attempt: pass `stage` and `passed`. Returns `ok`,
      `retry`, or `escalate` once `implement` or `test` has failed
      `max-stage-attempts` times in a row (any other stage on its first).
    * `escalate` — an escalation the skill detected: pass `reason`,
      `resume_step` and optionally `detail`. Ends the run, resumably.
    * `confirm` — the batched confirmation's answers: `confirmed` and
      `declined` ids, which together MUST name every id it asked about; an
      incomplete answer is refused, as is an answer when the last round's
      verdict was not `confirm` or was already answered. Returns `clean`
      when nothing was declined; the run stays running, and `finish` ends it
      after the finalize pass.
    * `finish` — the run ended: pass `condition` (normally `clean`). `clean`
      is refused while a removal awaits confirmation or the last round did
      not end clean; it is the only event that ends a run clean.
    * `hypothesis` — before each remediation, the one-line hypothesis: pass
      `finding` and `hypothesis` (what will change, and the evidence
      expected to close the finding). Recorded in the review's ledger,
      `iterate-<#>.json`, which is the only place it exists.
    * `finalize` — after the finalize autosquash and any regroup: pass
      `base`, the merge-base it rebased onto. Maps each recorded remediation
      sha to the commit it was folded into, so the finding → sha map
      survives.
    * `graph-refreshed` — after refreshing the knowledge graph once, when a
      reply carried `Graph refresh due:`. Records that the refresh was done;
      refused when none is due, or when the graph does not read current at
      HEAD (`Event not recorded: the graph is <status> (<why>).`). Allowed
      after the run has ended.

    Returns, per event: `stage` → `ok`, `retry` or `escalate`; `escalate` →
    `escalated`; `confirm` → `clean`, or `continue` when an answer declined
    a removal; `finish` → `finished`; `hypothesis`, `finalize` and
    `graph-refreshed` → `recorded`. A refused event returns `Event not
    recorded: <why>`; one missing its arguments returns `A stage event
    needs stage and passed.`, `An escalate event needs reason and
    resume_step.`, `A finish event needs condition.`, `A hypothesis event
    needs finding and hypothesis.` or `A finalize event needs base.` A reply
    that saves state may end with the `Graph refresh due:` request, when a
    restore makes a refresh due, and with `Note:` lines when the graph
    config or the iterate ledger could not be written; the run's state is
    saved either way.

    Args:
        issue_number: The issue being iterated on.
        event: `stage`, `escalate`, `confirm`, `finish`, `hypothesis`,
            `finalize` or `graph-refreshed`.
        stage: The stage attempted (`implement`, `test`, `commit`, `pr`);
            `stage` events only.
        passed: Whether the stage attempt completed; `stage` events only.
        reason: The escalation's reason, named first in the summary;
            `escalate` events only.
        resume_step: The step `--resume` continues from; `escalate` events
            only.
        detail: What the user must resolve, recorded with the reason;
            `escalate` events only, optional.
        confirmed: The ids the user confirmed; `confirm` events only.
        declined: The ids the user declined; `confirm` events only.
        condition: The ending: `clean`, or the condition the user ended the
            run on; `finish` events only.
        finding: The finding id the hypothesis is for; `hypothesis` events
            only.
        hypothesis: The one-line hypothesis; `hypothesis` events only.
        base: The merge-base the finalize autosquash rebased onto;
            `finalize` events only.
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
                return "A stage event needs stage and passed."
            state, outcome = iterate_state.record_stage(state, stage=stage, passed=passed)
        elif event == "escalate":
            if not reason or not resume_step:
                return "An escalate event needs reason and resume_step."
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
                return "A finish event needs condition."
            if condition == "clean":
                iterate_state.check_clean_finish(state)
            state = iterate_state.finish(state, condition=condition)
            outcome = "finished"
    except ValueError as exc:
        return f"Event not recorded: {exc}"
    return outcome + _save(path, state, issue_number)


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
        return "A hypothesis event needs finding and hypothesis."
    if event == "finalize" and not base:
        return "A finalize event needs base."
    if state["status"] != "running":
        raise ValueError(f"the run is {state['status']}")
    review = ledger.current_review(state)
    if review is None:
        raise ValueError("no review round has been recorded, so there is no ledger yet")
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


@mcp.tool()
async def sdlc_iterate_origin(issue_number: int, findings: list[dict]) -> str:
    """Attribute each new finding of the round being consolidated to its cause.

    Call from the review's step 8 in an iterate re-review, for every finding
    the round adds (not the carried ones, which keep their origin). The
    question is whether the finding held at the previous round's HEAD — the
    `head` of the last recorded round's metadata. Returns one line per
    finding:

    * `<id>: origin: <value>` — write `**Origin:** <value>` on the finding:
      `latent` (it held there), `regression of <id>@<k> (<sha>)` (it did
      not, and bisecting the commits since names the one responsible),
      `baseline` (an omission or issue-level finding no commit deleted code
      for), or `undetermined (<reason>)`.
    * `<id>: check: <sha> at <path>` — judge whether the finding holds in
      the tree at `<path>` (that commit, extracted), then call again with
      `held` extended by `{"<sha>": true|false}`; remove the tree when done.
      A `defect` with an artifact never asks: its artifact is run there.

    An `origin:` line is final. Call again with only the objects whose line
    was `check:`, each carrying all its `held` answers so far; the loop ends
    when every finding has an `origin:` line.

    A refusal returns `Origin not attributed: <why>` — an unreadable state,
    or a finding object with a missing or unknown key.

    Args:
        issue_number: The issue being iterated on.
        findings: One object per new finding: `id`, `reference` (its
            `**Reference:**` value), `basis` (`defect`, `criterion`, `rule`,
            `judgement`, the bare word), `artifact` (a `defect`'s command),
            `omission` (true when the finding reports a change that should
            have been made and was not), and `held` (your answers so far,
            sha → bool).
    """
    path = iterate_state.state_path(issue_number)
    try:
        state = iterate_state.load(path)
        requests = [attribution.OriginRequest(**item) for item in findings]
    except (ValueError, TypeError) as exc:
        return f"Origin not attributed: {exc}"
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


@mcp.tool()
async def sdlc_iterate_churn(issue_number: int, finding: str) -> str:
    """Check a staged remediation for churn before it is committed.

    Call with the remediation's files staged, before its commit. A patch
    that reverses more than `churn-share` of an earlier `Remediates:`
    commit's lines is churn. Lines are matched by text per file, not by
    position, so an identical line elsewhere in the file can count. Returns
    one of:

    * `PASS` — commit as usual.
    * `ADMIT: …` — the finding is a `defect` the last round confirmed with a
      failing artifact, so the earlier remediation was the bug: recorded
      with the flag; commit as usual.
    * `ESCALATE (churn): …` — recorded with the finding flagged (never
      dropped): commit nothing, leave the patch staged, write the summary
      and stop.
    * `Churn not checked: <why>` — a refusal; treat it as an escalation.

    An `ADMIT` or `ESCALATE` reply may end with `Note:` lines when the graph
    config or the iterate ledger could not be written, and an `ESCALATE`
    reply with a `Graph refresh due:` request, since it ended the run; the
    run's state is saved either way.

    Args:
        issue_number: The issue being iterated on.
        finding: The id of the finding the staged patch remediates.
    """
    path = iterate_state.state_path(issue_number)
    try:
        state = iterate_state.load(path)
        if state["frozen"] is None:
            raise ValueError("the judge is not frozen; call sdlc_iterate_freeze after round 1")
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


@mcp.tool()
async def sdlc_iterate_revert(issue_number: int) -> str:
    """Carry out the reverts the last round's verdict planned (its `Revert:` lines).

    Call at the start of step 7 when the round tool printed `Revert:` lines,
    before any remediation. Each planned commit is reverted as its own
    commit, newest first, with a `Reverts: <id> — regression <ids>
    (<guard>)` trailer; each revert is recorded and passes
    `sdlc_iterate_check`. `sdlc_implement(iterate=True)` then lists the
    reverted findings under `Reverted remediations:` for a retry with
    another option. Returns `Reverted …`, `Nothing to revert.`,
    `ESCALATE (revert-failed): …` when a revert conflicts (aborted,
    recorded), or `Revert not run: <why>` when the state or a planned commit
    cannot be read. A reply may end with `Note:` lines when the graph config
    or the iterate ledger could not be written, and with a `Graph refresh
    due:` request when it ended the run; the run's state is saved either
    way.

    Args:
        issue_number: The issue being iterated on.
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
