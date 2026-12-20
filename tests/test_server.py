"""Tests for sdlc.server — MCP tools and resources."""

import inspect
import json
import os
import re
import typing
from datetime import UTC, datetime
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from mcp.server.fastmcp.exceptions import ToolError

from sdlc import dispatch_record, guides, iterate, pr_state, server
from sdlc.pr_state import (
    GhUnavailable,
    PrContext,
    ReviewFinding,
    ReviewFindings,
)
from sdlc.server import (
    review_phase,
    agents_md,
    get_default_config,
    get_role_guide,
    get_style_guide,
    get_test_guide,
    knowledge_graph,
    review_rationale,
    review_template,
    role_template,
    sdlc_commit,
    sdlc_guides_for,
    sdlc_implement,
    sdlc_issue,
    sdlc_iterate,
    sdlc_iterate_check,
    sdlc_iterate_freeze,
    sdlc_iterate_gate,
    sdlc_iterate_lint,
    sdlc_iterate_record,
    sdlc_iterate_round,
    sdlc_iterate_summary,
    sdlc_pr,
    sdlc_review,
    sdlc_review_facets,
    sdlc_review_consolidate,
    sdlc_review_finalize,
    sdlc_review_findings,
    sdlc_review_overview,
    sdlc_review_register,
    sdlc_role,
    sdlc_role_scope,
    sdlc_roles,
    sdlc_test,
    sdlc_understand_chat,
)
from server_helpers import (
    LISTING_BUDGET,
    STATE,
    current_repo,
    edit_state,
    load_state,
    patch_resolve_repo,
    write_review_doc,
    write_round,
)

pytestmark = pytest.mark.usefixtures("in_tmp_cwd")


@pytest.fixture(autouse=True)
def _isolated_review_config(mocker):
    """Run every test with no `SDLC_CONFIG` override.

    The config would otherwise be loaded from whatever path the developer's
    environment names, so the tests would assert against the host's config
    rather than the code. The working directory is the module's
    `in_tmp_cwd`, so the developer's own reviews never decide a review
    number or round either.
    """
    mocker.patch.dict(os.environ)
    os.environ.pop("SDLC_CONFIG", None)


@pytest.fixture(autouse=True)
def _stub_gh_unavailable(mocker):
    """Default resolve_repo to GhUnavailable so tools degrade deterministically.

    Tools whose skills run gh against issues/PRs resolve the target repo at
    call time. Without this stub the resolution would shell out to the real
    gh on the host, making output environment-dependent. Tests that exercise
    the injection override this with their own resolve_repo patch.
    """

    def raise_unavailable():
        raise GhUnavailable("gh stubbed unavailable in tests")

    mocker.patch.object(pr_state, "resolve_repo", raise_unavailable)


def _fork_repo():
    """A resolved repo standing in for a fork whose upstream is upstream/sdlc."""
    return pr_state.Repo(owner="upstream", name="sdlc", repo_flag="upstream/sdlc")


def _patch_resolve_repo_unavailable(mocker):
    """Patch pr_state.resolve_repo to raise GhUnavailable."""

    def raise_unavailable():
        raise GhUnavailable("gh executable not found on PATH")

    mocker.patch.object(pr_state, "resolve_repo", raise_unavailable)


def _review_directive(result):
    """Return the directive block sdlc_review appends after the skill prose.

    The skill markdown documents both review modes, so substrings like
    ``Target repo:`` or ``--repo`` legitimately appear in its body. The
    mode-specific contract is about what the tool APPENDS — the directives
    and, on a re-review, the `Seeded findings:` line — so isolate that block
    by stripping the inlined dispatch-phase prefix.
    """
    # The skill is assembled per mode, so strip whichever assembly this result
    # actually carries rather than assuming the whole file is present.
    assemblies = (
        review_phase("dispatch", rereview=rereview, iterate=iterate, mode=mode)
        for rereview in (False, True)
        for iterate in (False, True)
        for mode in ("pr", "paths")
    )
    for skill in assemblies:
        if result.startswith(skill):
            return result[len(skill):]
    raise AssertionError("result does not begin with a dispatch-phase assembly")


async def _finalize(result, roles=("general-purpose",)):
    """Register one reviewer per role for the round ``result`` dispatched, and finalize it."""
    token = re.search(r"^Round token: (\w+)$", result, re.M).group(1)
    await sdlc_review_register(
        token, [{"role": role, "reviewer": f"{role}-1"} for role in roles]
    )
    await sdlc_review_consolidate(token)
    return await sdlc_review_finalize(token)


@pytest.mark.asyncio
async def test_sdlc_issue_should_return_skill_when_no_arguments():
    """Test sdlc_issue returns skill content when called with no arguments.

    Given:
        No issue number and no context argument.
    When:
        sdlc_issue() is called.
    Then:
        It should return the issue skill content with no update directive.
    """
    # Act
    result = await sdlc_issue()

    # Assert
    assert "# Issue Skill" in result
    assert "User context" not in result
    assert "Target issue to update" not in result


@pytest.mark.asyncio
async def test_sdlc_issue_should_append_context_when_provided():
    """Test sdlc_issue appends user context when provided.

    Given:
        A context string is provided.
    When:
        sdlc_issue(context="Add retry logic") is called.
    Then:
        It should return skill content with user context appended.
    """
    # Act
    result = await sdlc_issue(context="Add retry logic")

    # Assert
    assert "# Issue Skill" in result
    assert "Add retry logic" in result
    assert "Target issue to update" not in result


@pytest.mark.asyncio
async def test_sdlc_issue_should_append_update_directive_when_issue_number_given():
    """Test sdlc_issue appends an update directive when an issue number is given.

    Given:
        An issue number is provided.
    When:
        sdlc_issue(issue_number=42) is called.
    Then:
        It should return skill content with the update directive and #42.
    """
    # Act
    result = await sdlc_issue(issue_number=42)

    # Assert
    assert "# Issue Skill" in result
    assert "Target issue to update: #42" in result
    assert "User context" not in result


@pytest.mark.asyncio
async def test_sdlc_issue_should_append_directive_and_context_when_both_given():
    """Test sdlc_issue appends both the update directive and the context.

    Given:
        An issue number and a context string are provided.
    When:
        sdlc_issue(issue_number=42, context="Add retry logic") is called.
    Then:
        It should return skill content with both the update directive and context.
    """
    # Act
    result = await sdlc_issue(issue_number=42, context="Add retry logic")

    # Assert
    assert "# Issue Skill" in result
    assert "Target issue to update: #42" in result
    assert "Add retry logic" in result


@pytest.mark.asyncio
async def test_sdlc_implement_with_no_pr(mocker):
    """Test sdlc_implement returns the fresh skill when no PR is linked.

    Given:
        pr_state.dispatch returns None for the given number.
    When:
        sdlc_implement(number=42) is called.
    Then:
        It should return the fresh implement skill with #42 appended.
    """
    # Arrange
    mocker.patch.object(pr_state, "dispatch", lambda number, repo=None, review=None: None)

    # Act
    result = await sdlc_implement(number=42)

    # Assert
    assert "# Implement Skill" in result
    assert "# Implement Continue Skill" not in result
    assert "# Implement Feedback Skill" not in result
    assert "#42" in result


@pytest.mark.asyncio
async def test_sdlc_implement_with_no_feedback_pr(mocker):
    """Test sdlc_implement returns the continue skill for a PR with no feedback.

    Given:
        pr_state.dispatch returns a PrContext for the given number.
    When:
        sdlc_implement(number=42) is called.
    Then:
        It should return the continue skill with the PR metadata appended.
    """
    # Arrange
    context = PrContext(pr_number=42, head_ref="feature-x", url="https://example/pr/42")
    mocker.patch.object(pr_state, "dispatch", lambda number, repo=None, review=None: context)

    # Act
    result = await sdlc_implement(number=42)

    # Assert
    assert "# Implement Continue Skill" in result
    assert "feature-x" in result
    assert "https://example/pr/42" in result


@pytest.mark.asyncio
async def test_sdlc_implement_with_review_findings(tmp_path, mocker):
    """Test sdlc_implement returns the feedback skill when review findings exist.

    Given:
        pr_state.dispatch returns a ReviewFindings instance for the number.
    When:
        sdlc_implement(number=42) is called.
    Then:
        It should return the feedback skill with the document disclosed as an
        outline — every finding named, each body held back for a fetch.
    """
    # Arrange
    path = write_review_doc(tmp_path, ".sdlc/reviews/issue-#7", 2)
    review_findings = pr_state.parse_review_document(path, issue_number=7, iteration=2)
    mocker.patch.object(
        pr_state, "dispatch", lambda number, repo=None, review=None: review_findings
    )

    # Act
    result = await sdlc_implement(number=42)

    # Assert
    assert "# Implement Feedback Skill" in result
    assert "src/sdlc/server.py:64" in result
    assert "Rename foo to bar" in result
    assert "Iteration: 2" in result
    assert "sdlc_review_findings" in result
    assert "The symbol `foo` should be `bar`." not in result


@pytest.mark.asyncio
async def test_sdlc_implement_should_thread_int_review_to_dispatch(mocker):
    """Test sdlc_implement passes an int review selector through to dispatch.

    Given:
        A captured dispatch spy and review=3.
    When:
        sdlc_implement(number=7, review=3) is called.
    Then:
        dispatch should receive review=3.
    """
    # Arrange
    captured = {}

    def fake_dispatch(number, repo=None, review=None):
        captured["review"] = review
        return None

    mocker.patch.object(pr_state, "dispatch", fake_dispatch)

    # Act
    await sdlc_implement(number=7, review=3)

    # Assert
    assert captured["review"] == 3


@pytest.mark.asyncio
async def test_sdlc_implement_should_thread_pr_url_review_to_dispatch(mocker):
    """Test sdlc_implement passes a PR-URL review selector through to dispatch.

    Given:
        A captured dispatch spy and a PR-URL review argument.
    When:
        sdlc_implement(number=7, review=<pr-url>) is called.
    Then:
        dispatch should receive the PR URL unchanged.
    """
    # Arrange
    captured = {}
    url = "https://github.com/conradbzura/sdlc/pull/42"

    def fake_dispatch(number, repo=None, review=None):
        captured["review"] = review
        return None

    mocker.patch.object(pr_state, "dispatch", fake_dispatch)

    # Act
    await sdlc_implement(number=7, review=url)

    # Assert
    assert captured["review"] == url


@pytest.mark.asyncio
async def test_sdlc_implement_should_refuse_a_missing_iteration(mocker):
    """Test sdlc_implement refuses with a diagnostic when dispatch raises ValueError.

    Given:
        pr_state.dispatch raises ValueError for a missing review iteration.
    When:
        sdlc_implement(number=7, review=9) is called.
    Then:
        It should refuse as `review-selector`, carrying the diagnostic.
    """
    # Arrange
    def raise_value_error(number, repo=None, review=None):
        raise ValueError("Review iteration 9 not found for issue #7")

    mocker.patch.object(pr_state, "dispatch", raise_value_error)

    # Act
    with pytest.raises(server.Refusal) as refused:
        await sdlc_implement(number=7, review=9)

    # Assert
    assert refused.value.code == "review-selector"
    assert "Could not load the requested review feedback" in str(refused.value)
    assert "iteration 9 not found" in str(refused.value)


@pytest.mark.asyncio
async def test_sdlc_implement_should_resolve_repo_exactly_once(tmp_path, mocker):
    """Test sdlc_implement resolves the target repo exactly once per call.

    Given:
        A non-fork repo and a PR number whose closing issue has no local review
        document, with the real dispatch running against a canned gh and a
        counting spy wrapping resolve_repo.
    When:
        sdlc_implement(number=42) is called.
    Then:
        resolve_repo should be invoked exactly once — the single resolution is
        threaded through dispatch rather than recomputed for the PR-state
        classification.
    """
    # Arrange
    call_count = 0

    def counting_resolve_repo():
        nonlocal call_count
        call_count += 1
        return current_repo()

    pr_view = json.dumps(
        {"number": 42, "headRefName": "feature-x", "url": "https://example/pr/42"}
    )
    closing_query = (
        "query=query($owner: String!, $repo: String!, $pr: Int!) "
        "{ repository(owner: $owner, name: $repo) { pullRequest(number: $pr) "
        "{ closingIssuesReferences(first: 10) { nodes { number } } } } }"
    )
    closing_payload = json.dumps(
        {
            "data": {
                "repository": {
                    "pullRequest": {
                        "closingIssuesReferences": {"nodes": [{"number": 7}]}
                    }
                }
            }
        }
    )
    responses = {
        ("pr", "view", "42", "--json", "number,headRefName,url"): pr_view,
        (
            "api", "graphql",
            "-f", closing_query,
            "-f", "owner=conradbzura",
            "-f", "repo=sdlc",
            "-F", "pr=42",
        ): closing_payload,
    }

    def fake_run_gh(args, allow_failure=False):
        return responses[tuple(args)]

    mocker.patch.object(pr_state, "_run_gh", fake_run_gh)
    mocker.patch.object(pr_state, "resolve_repo", counting_resolve_repo)

    # Act
    result = await sdlc_implement(number=42)

    # Assert
    assert call_count == 1
    assert "# Implement Continue Skill" in result


@pytest.mark.asyncio
async def test_sdlc_implement_when_gh_unavailable(mocker):
    """Test sdlc_implement falls back to the fresh skill when gh is unavailable.

    Given:
        pr_state.dispatch raises GhUnavailable.
    When:
        sdlc_implement(number=42) is called.
    Then:
        It should return the fresh skill with a diagnostic comment appended.
    """
    # Arrange
    def raise_unavailable(_number, repo=None, review=None):
        raise GhUnavailable("gh executable not found on PATH")

    mocker.patch.object(pr_state, "dispatch", raise_unavailable)

    # Act
    result = await sdlc_implement(number=42)

    # Assert
    assert "# Implement Skill" in result
    assert "diagnostic" in result
    assert "gh executable not found" in result


@pytest.mark.asyncio
async def test_sdlc_implement_should_omit_target_directive_when_no_target(mocker):
    """Test sdlc_implement omits the override directive when no target is given.

    Given:
        pr_state.dispatch returns None and no target argument is provided.
    When:
        sdlc_implement(number=42) is called.
    Then:
        It should return fresh implement skill content without an override directive.
    """
    # Arrange
    mocker.patch.object(pr_state, "dispatch", lambda number, repo=None, review=None: None)

    # Act
    result = await sdlc_implement(number=42)

    # Assert
    assert "Branch from / base against this branch" not in result


@pytest.mark.asyncio
async def test_sdlc_implement_should_append_target_directive_when_target_given(mocker):
    """Test sdlc_implement appends the override directive when a target is given.

    Given:
        pr_state.dispatch returns None and a target branch of "stable".
    When:
        sdlc_implement(number=42, target="stable") is called.
    Then:
        It should return content with the override directive naming "stable".
    """
    # Arrange
    mocker.patch.object(pr_state, "dispatch", lambda number, repo=None, review=None: None)

    # Act
    result = await sdlc_implement(number=42, target="stable")

    # Assert
    assert "Target branch override: stable" in result
    assert "Branch from / base against this branch" in result


@pytest.mark.asyncio
async def test_sdlc_test_should_interpolate_issue_number():
    """Test sdlc_test returns skill content with interpolated issue number.

    Given:
        An issue number.
    When:
        sdlc_test(issue_number=42) is called.
    Then:
        It should return test skill content with #42 appended.
    """
    # Act
    result = await sdlc_test(issue_number=42)

    # Assert
    assert "# Test Skill" in result
    assert "#42" in result


@pytest.mark.asyncio
async def test_sdlc_commit_should_return_skill_content():
    """Test sdlc_commit returns the commit skill content.

    Given:
        No arguments.
    When:
        sdlc_commit() is called.
    Then:
        It should return the commit skill content.
    """
    # Act
    result = await sdlc_commit()

    # Assert
    assert "# Commit Skill" in result


@pytest.mark.asyncio
async def test_sdlc_pr_should_interpolate_issue_number():
    """Test sdlc_pr returns skill content with interpolated issue number.

    Given:
        An issue number.
    When:
        sdlc_pr(issue_number=42) is called.
    Then:
        It should return pr skill content with #42 appended.
    """
    # Act
    result = await sdlc_pr(issue_number=42)

    # Assert
    assert "# PR Skill" in result
    assert "#42" in result


@pytest.mark.asyncio
async def test_sdlc_pr_should_omit_target_directive_when_no_target():
    """Test sdlc_pr omits the override directive when no target is given.

    Given:
        No target argument.
    When:
        sdlc_pr(issue_number=42) is called.
    Then:
        It should return pr skill content without an override directive.
    """
    # Act
    result = await sdlc_pr(issue_number=42)

    # Assert
    assert "Branch from / base against this branch" not in result


@pytest.mark.asyncio
async def test_sdlc_pr_should_append_target_directive_when_target_given():
    """Test sdlc_pr appends the override directive when a target is given.

    Given:
        A target branch of "master".
    When:
        sdlc_pr(issue_number=42, target="master") is called.
    Then:
        It should return content with the override directive naming "master".
    """
    # Act
    result = await sdlc_pr(issue_number=42, target="master")

    # Assert
    assert "Target branch override: master" in result
    assert "Branch from / base against this branch" in result


@pytest.mark.asyncio
async def test_sdlc_review_should_interpolate_pr_number(mocker):
    """Test sdlc_review returns skill content with interpolated PR number.

    Given:
        A PR number.
    When:
        sdlc_review(pr_number=10) is called.
    Then:
        It should return review skill content with #10 appended.
    """
    # Arrange
    mocker.patch.object(pr_state, "closing_issue", lambda pr_number: 7)

    # Act
    result = await sdlc_review(pr_number=10)

    # Assert
    assert "# Review Skill" in result
    assert "#10" in result


@pytest.mark.asyncio
async def test_sdlc_review_should_default_to_general_purpose_role_when_roles_omitted(
    mocker,
):
    """Test sdlc_review applies the general-purpose role default when roles omitted.

    Given:
        A PR number and no roles argument.
    When:
        sdlc_review(pr_number=10) is called.
    Then:
        It should name the general-purpose role in the appended composition.
    """
    # Arrange
    mocker.patch.object(pr_state, "closing_issue", lambda pr_number: 7)

    # Act
    result = await sdlc_review(pr_number=10)

    # Assert
    assert "Roles: general-purpose" in result


@pytest.mark.asyncio
async def test_sdlc_review_should_default_reviewers_per_role_to_one(mocker):
    """Test sdlc_review defaults the per-role reviewer count to one.

    Given:
        A PR number and no subagents argument.
    When:
        sdlc_review(pr_number=10) is called.
    Then:
        It should report one reviewer per role.
    """
    # Arrange
    mocker.patch.object(pr_state, "closing_issue", lambda pr_number: 7)

    # Act
    result = await sdlc_review(pr_number=10)

    # Assert
    assert "Reviewers per role: 1" in result


@pytest.mark.asyncio
async def test_sdlc_review_should_list_all_roles_when_multiple_given(mocker):
    """Test sdlc_review renders every supplied role in the composition.

    Given:
        A PR number and a roles list of two roles.
    When:
        sdlc_review(pr_number=10, roles=["architect", "security"]) is called.
    Then:
        It should name both roles in the appended composition.
    """
    # Arrange
    mocker.patch.object(pr_state, "closing_issue", lambda pr_number: 7)

    # Act
    result = await sdlc_review(pr_number=10, roles=["architect", "security"])

    # Assert
    assert "Roles: architect, security" in result


@pytest.mark.asyncio
async def test_sdlc_review_should_report_subagent_count_when_given(mocker):
    """Test sdlc_review reports the requested per-role reviewer count.

    Given:
        A PR number and subagents=5.
    When:
        sdlc_review(pr_number=10, subagents=5) is called.
    Then:
        It should report five reviewers per role.
    """
    # Arrange
    mocker.patch.object(pr_state, "closing_issue", lambda pr_number: 7)

    # Act
    result = await sdlc_review(pr_number=10, subagents=5)

    # Assert
    assert "Reviewers per role: 5" in result


@pytest.mark.asyncio
async def test_sdlc_review_finalize_should_inline_review_template(mocker):
    """Test a PR round's finalize phase inlines the review-document template.

    Given:
        A PR round dispatched by sdlc_review(pr_number=10), registered and
        consolidated.
    When:
        sdlc_review_finalize is called with its token.
    Then:
        It should include all three of the template's severity-tier headings.
    """
    # Arrange
    mocker.patch.object(pr_state, "closing_issue", lambda pr_number: 7)

    # Act
    result = await _finalize(await sdlc_review(pr_number=10))

    # Assert
    assert "## Tier 1 — Blocking" in result
    assert "## Tier 2 — Advisory" in result
    assert "## Tier 3 — Incidental" in result


@pytest.mark.asyncio
async def test_sdlc_review_should_append_resolved_issue_directive_when_linked(
    mocker,
):
    """Test sdlc_review appends the resolved issue and its document directory.

    Given:
        closing_issue resolves PR 10 to linked issue 7.
    When:
        sdlc_review(pr_number=10) is called.
    Then:
        It should append the resolved issue number and the issue's review
        document directory.
    """
    # Arrange
    mocker.patch.object(pr_state, "closing_issue", lambda pr_number: 7)

    # Act
    result = await sdlc_review(pr_number=10)

    # Assert
    assert "Resolved issue: #7" in result
    assert "Review document directory: .sdlc/reviews/issue-#7/" in result


@pytest.mark.asyncio
async def test_sdlc_review_should_note_unresolved_when_no_linked_issue(mocker):
    """Test sdlc_review notes an unresolved issue when the PR has no link.

    Given:
        closing_issue returns None for PR 10.
    When:
        sdlc_review(pr_number=10) is called.
    Then:
        It should append an unresolved notice instead of a document directory.
    """
    # Arrange
    mocker.patch.object(pr_state, "closing_issue", lambda pr_number: None)

    # Act
    result = await sdlc_review(pr_number=10)

    # Assert
    directive = (
        result.split("Reviewers per role: 1\n", 1)[1]
        .split("\n\nReview document template:", 1)[0]
    )
    assert directive.startswith("Resolved issue: unresolved")
    assert "Review document directory:" not in directive


@pytest.mark.asyncio
async def test_sdlc_review_should_degrade_when_issue_resolution_unavailable(
    mocker,
):
    """Test sdlc_review degrades gracefully when gh resolution fails.

    Given:
        closing_issue raises GhUnavailable for PR 10.
    When:
        sdlc_review(pr_number=10) is called.
    Then:
        It should still return the review skill with an unresolved-issue notice
        rather than propagating the error.
    """
    # Arrange
    def raise_unavailable(pr_number):
        raise GhUnavailable("gh missing")

    mocker.patch.object(pr_state, "closing_issue", raise_unavailable)

    # Act
    result = await sdlc_review(pr_number=10)

    # Assert
    assert "# Review Skill" in result
    assert "Resolved issue: unresolved" in result


@pytest.mark.asyncio
async def test_sdlc_review_should_raise_when_no_target_given():
    """Test sdlc_review rejects a call naming neither a PR nor paths.

    Given:
        Neither pr_number nor paths is supplied.
    When:
        sdlc_review() is called.
    Then:
        It should raise ValueError, before any skill read or gh call.
    """
    # Act / Assert
    with pytest.raises(ValueError):
        await sdlc_review()


@pytest.mark.asyncio
async def test_sdlc_review_should_raise_when_both_targets_given():
    """Test sdlc_review rejects a call naming both a PR and paths.

    Given:
        Both pr_number and paths are supplied.
    When:
        sdlc_review(pr_number=10, paths=["src/sdlc/server.py"]) is called.
    Then:
        It should raise ValueError, before any skill read or gh call.
    """
    # Act / Assert
    with pytest.raises(ValueError):
        await sdlc_review(pr_number=10, paths=["src/sdlc/server.py"])


@pytest.mark.asyncio
async def test_sdlc_review_paths_mode_should_emit_target_paths_and_skill_header():
    """Test sdlc_review in paths mode names the paths and inlines the skill.

    Given:
        A paths list with a single literal file.
    When:
        sdlc_review(paths=["src/sdlc/server.py"]) is called.
    Then:
        It should return the review skill and a Target paths directive naming
        the path verbatim.
    """
    # Act
    result = await sdlc_review(paths=["src/sdlc/server.py"])

    # Assert
    assert "# Review Skill" in result
    assert "Target paths:" in result
    assert "src/sdlc/server.py" in result


@pytest.mark.asyncio
async def test_sdlc_review_paths_mode_should_omit_target_repo_even_for_fork(
    mocker,
):
    """Test sdlc_review in paths mode never injects a target-repo directive.

    Given:
        resolve_repo reports the current repo is a fork of upstream/sdlc.
    When:
        sdlc_review(paths=["src/sdlc/server.py"]) is called.
    Then:
        It should omit the Target repo directive and any --repo flag, because
        paths mode runs no gh.
    """
    # Arrange
    patch_resolve_repo(mocker, _fork_repo())

    # Act
    result = await sdlc_review(paths=["src/sdlc/server.py"])

    # Assert
    directive = _review_directive(result)
    assert "Target repo:" not in directive
    assert "--repo" not in directive


@pytest.mark.asyncio
async def test_sdlc_review_paths_mode_should_omit_pr_and_issue_directives():
    """Test sdlc_review in paths mode emits no PR or resolved-issue directives.

    Given:
        A paths list with a single literal file.
    When:
        sdlc_review(paths=["src/sdlc/server.py"]) is called.
    Then:
        It should omit both the Target PR directive and the Resolved issue
        directive.
    """
    # Act
    result = await sdlc_review(paths=["src/sdlc/server.py"])

    # Assert
    directive = _review_directive(result)
    assert "Target PR:" not in directive
    assert "Resolved issue:" not in directive


@pytest.mark.asyncio
async def test_sdlc_review_paths_mode_should_default_to_general_purpose_role():
    """Test sdlc_review in paths mode defaults the role to general-purpose.

    Given:
        A paths list and no roles argument.
    When:
        sdlc_review(paths=["src/sdlc/server.py"]) is called.
    Then:
        It should name the general-purpose role in the appended composition.
    """
    # Act
    result = await sdlc_review(paths=["src/sdlc/server.py"])

    # Assert
    assert "Roles: general-purpose" in result


@pytest.mark.asyncio
async def test_sdlc_review_paths_mode_should_render_explicit_roles():
    """Test sdlc_review in paths mode renders an explicit role list.

    Given:
        A paths list and roles=["aie"].
    When:
        sdlc_review(paths=["src/sdlc/server.py"], roles=["aie"]) is called.
    Then:
        It should name the aie role in the appended composition.
    """
    # Act
    result = await sdlc_review(paths=["src/sdlc/server.py"], roles=["aie"])

    # Assert
    assert "Roles: aie" in result


@pytest.mark.asyncio
async def test_sdlc_review_paths_mode_should_report_subagent_count():
    """Test sdlc_review in paths mode reports the per-role reviewer count.

    Given:
        A paths list and subagents=4.
    When:
        sdlc_review(paths=["src/sdlc/server.py"], subagents=4) is called.
    Then:
        It should report four reviewers per role.
    """
    # Act
    result = await sdlc_review(paths=["src/sdlc/server.py"], subagents=4)

    # Assert
    assert "Reviewers per role: 4" in result


@pytest.mark.asyncio
async def test_sdlc_review_finalize_should_inline_review_template_in_paths_mode():
    """Test a paths-mode round's finalize phase inlines the review-document template.

    Given:
        A paths-mode round dispatched by
        sdlc_review(paths=["src/sdlc/server.py"]), registered and consolidated.
    When:
        sdlc_review_finalize is called with its token.
    Then:
        It should include all three of the template's severity-tier headings.
    """
    # Act
    result = await _finalize(await sdlc_review(paths=["src/sdlc/server.py"]))

    # Assert
    assert "## Tier 1 — Blocking" in result
    assert "## Tier 2 — Advisory" in result
    assert "## Tier 3 — Incidental" in result


@pytest.mark.asyncio
async def test_sdlc_review_paths_mode_should_emit_stem_directory_for_single_literal():
    """Test sdlc_review derives a stem-based document directory for one file.

    Given:
        A paths list with a single literal file path.
    When:
        sdlc_review(paths=["src/sdlc/role-guides/aie.md"]) is called.
    Then:
        It should emit a review document directory keyed by the file's stem.
    """
    # Act
    result = await sdlc_review(paths=["src/sdlc/role-guides/aie.md"])

    # Assert
    assert "Review document directory: .sdlc/reviews/aie/" in result


@pytest.mark.asyncio
async def test_sdlc_review_paths_mode_should_emit_hashed_directory_for_glob():
    """Test sdlc_review derives a sanitized, hashed directory for a glob.

    Given:
        A paths list whose single element is a glob.
    When:
        sdlc_review(paths=["src/sdlc/**/*.py"]) is called.
    Then:
        It should emit a review document directory whose slug is the sanitized
        join of the args plus an 8-hex-char hash suffix.
    """
    # Act
    result = await sdlc_review(paths=["src/sdlc/**/*.py"])

    # Assert — the slug is PINNED, not recomputed. It is the directory
    # successive rounds of one target accumulate under, so its stability across
    # releases is the contract; deriving the expectation from the code under
    # test would assert that code against itself and pass through any change.
    expected = "src-sdlc-py-59843563"
    assert f"Review document directory: .sdlc/reviews/{expected}/" in result
    suffix = expected.rsplit("-", 1)[1]
    assert len(suffix) == 8
    assert all(ch in "0123456789abcdef" for ch in suffix)


@pytest.mark.asyncio
async def test_sdlc_review_pr_mode_should_inject_first_iteration_review_path(tmp_path, mocker):
    """Test sdlc_review injects the first review path for an empty issue dir.

    Given:
        closing_issue resolves PR 10 to issue 7 and the issue's review
        directory does not yet exist.
    When:
        sdlc_review(pr_number=10) is called.
    Then:
        It should inject the exact next-unused review path, round 1 of review
        1, alongside the retained review document directory line.
    """
    # Arrange
    mocker.patch.object(pr_state, "closing_issue", lambda pr_number: 7)

    # Act
    result = await sdlc_review(pr_number=10)

    # Assert
    assert "Review document directory: .sdlc/reviews/issue-#7/" in result
    assert "Review document: .sdlc/reviews/issue-#7/review-1/round-1.md" in result


@pytest.mark.asyncio
async def test_sdlc_review_pr_mode_should_inject_next_iteration_without_overwrite(tmp_path, mocker):
    """Test sdlc_review injects the next iteration and leaves prior rounds intact.

    Given:
        Issue 7 already has review-1/round-1.md and closing_issue resolves PR
        10 to it.
    When:
        sdlc_review(pr_number=10) is called.
    Then:
        It should inject review-2/round-1.md as the write target and leave
        the seeded review-1/round-1.md unmodified.
    """
    # Arrange
    mocker.patch.object(pr_state, "closing_issue", lambda pr_number: 7)
    directory = tmp_path / ".sdlc" / "reviews" / "issue-#7" / "review-1"
    directory.mkdir(parents=True)
    seeded = directory / "round-1.md"
    seeded.write_text("existing round one")

    # Act
    result = await sdlc_review(pr_number=10)

    # Assert
    assert "Review document: .sdlc/reviews/issue-#7/review-2/round-1.md" in result
    assert seeded.read_text() == "existing round one"


@pytest.mark.asyncio
async def test_sdlc_review_paths_mode_should_inject_first_iteration_review_path(tmp_path):
    """Test sdlc_review injects the first review path for an empty slug dir.

    Given:
        A single literal path whose slug directory does not yet exist.
    When:
        sdlc_review(paths=["src/sdlc/server.py"]) is called.
    Then:
        It should inject the exact next-unused review path, round 1 of review
        1, under the slug directory.
    """
    # Act
    result = await sdlc_review(paths=["src/sdlc/server.py"])

    # Assert
    assert "Review document directory: .sdlc/reviews/server/" in result
    assert "Review document: .sdlc/reviews/server/review-1/round-1.md" in result


@pytest.mark.asyncio
async def test_sdlc_review_paths_mode_should_inject_next_iteration_without_overwrite(tmp_path):
    """Test sdlc_review injects the next iteration for a seeded slug directory.

    Given:
        The slug directory for a single literal path already holds
        review-1/round-1.md.
    When:
        sdlc_review(paths=["src/sdlc/server.py"]) is called.
    Then:
        It should inject review-2/round-1.md as the write target and leave the
        seeded review-1/round-1.md unmodified.
    """
    # Arrange
    directory = tmp_path / ".sdlc" / "reviews" / "server" / "review-1"
    directory.mkdir(parents=True)
    seeded = directory / "round-1.md"
    seeded.write_text("existing round one")

    # Act
    result = await sdlc_review(paths=["src/sdlc/server.py"])

    # Assert
    assert "Review document: .sdlc/reviews/server/review-2/round-1.md" in result
    assert seeded.read_text() == "existing round one"


@pytest.mark.asyncio
@pytest.mark.parametrize("verify", [None, 7])
async def test_sdlc_review_should_refuse_a_target_directory_in_the_flat_layout(tmp_path, verify):
    """Test a fresh or re-review round refuses a target still in the flat layout.

    Given:
        A slug directory holding a flat-layout `review-7.md` and no
        `review-<#>/` directory.
    When:
        sdlc_review is called over that target, fresh or with verify=7.
    Then:
        It should refuse as `flat-layout`, an escalating refusal naming the
        directory and the migration command, and write no dispatch record.
    """
    # Arrange
    directory = tmp_path / ".sdlc" / "reviews" / "server"
    directory.mkdir(parents=True)
    (directory / "review-7.md").write_text("existing flat round")

    # Act
    with pytest.raises(server.Refusal) as refused:
        await sdlc_review(paths=["src/sdlc/server.py"], verify=verify)

    # Assert
    assert refused.value.code == "flat-layout"
    assert refused.value.code in server.Refusal.ESCALATES
    assert refused.value.subject == ".sdlc/reviews/server"
    assert pr_state.MIGRATE_COMMAND in str(refused.value)
    assert not list(directory.rglob("round.json"))


@pytest.mark.asyncio
@pytest.mark.parametrize("verify", [None, 7])
async def test_sdlc_review_should_refuse_a_pr_whose_issue_directory_is_in_the_flat_layout(tmp_path, mocker, verify):
    """Test a PR-mode round, fresh or re-review, refuses an issue directory still flat.

    Given:
        PR 10 closing issue 7, whose directory holds a flat-layout
        `review-7.md` and no `review-<#>/` directory.
    When:
        sdlc_review(pr_number=10) is called, fresh or with verify=7.
    Then:
        It should refuse as `flat-layout`, naming the issue directory and the
        migration command, and write no dispatch record.
    """
    # Arrange
    mocker.patch.object(pr_state, "closing_issue", lambda pr_number: 7)
    directory = tmp_path / ".sdlc" / "reviews" / "issue-#7"
    directory.mkdir(parents=True)
    (directory / "review-7.md").write_text("existing flat round")

    # Act
    with pytest.raises(server.Refusal) as refused:
        await sdlc_review(pr_number=10, verify=verify)

    # Assert
    assert refused.value.code == "flat-layout"
    assert refused.value.subject == ".sdlc/reviews/issue-#7"
    assert pr_state.MIGRATE_COMMAND in str(refused.value)
    assert not list(directory.rglob("round.json"))


@pytest.mark.asyncio
async def test_sdlc_review_should_raise_when_rereviewing_with_no_target():
    """Test sdlc_review with verify but no target raises ValueError.

    Given:
        verify is set but neither pr_number nor paths is supplied.
    When:
        sdlc_review(verify=1) is called.
    Then:
        It should raise ValueError via the exactly-one-target guard.
    """
    # Act / Assert
    with pytest.raises(ValueError):
        await sdlc_review(verify=1)


@pytest.mark.asyncio
async def test_sdlc_review_should_raise_when_rereviewing_a_pr_that_closes_no_issue(
    mocker,
):
    """Test re-review PR mode raises when the PR closes no issue.

    Given:
        closing_issue returns None for PR 10.
    When:
        sdlc_review(pr_number=10, verify=1) is called.
    Then:
        It should raise ValueError — there is no issue directory to read from.
    """
    # Arrange
    mocker.patch.object(pr_state, "closing_issue", lambda pr_number: None)

    # Act / Assert
    with pytest.raises(ValueError):
        await sdlc_review(pr_number=10, verify=1)


@pytest.mark.asyncio
async def test_sdlc_review_should_raise_when_rereviewing_a_pr_and_gh_is_unavailable(
    mocker,
):
    """Test a re-review fails as ValueError, not GhUnavailable, when gh is down.

    Given:
        closing_issue raises GhUnavailable for PR 10.
    When:
        sdlc_review(pr_number=10, verify=1) is called.
    Then:
        It should raise ValueError naming gh and the document it could not
        locate. Stopping is correct — a re-review cannot resolve the issue
        directory and does not degrade like the fresh-review path — but the
        failure has to match the contract `sdlc_review`'s docstring and
        AGENTS.md both state, which enumerates ValueError only.
    """

    # Arrange
    def raise_unavailable(pr_number):
        raise GhUnavailable("gh executable not found on PATH")

    mocker.patch.object(pr_state, "closing_issue", raise_unavailable)

    # Act / Assert
    with pytest.raises(ValueError, match="gh executable not found") as raised:
        await sdlc_review(pr_number=10, verify=1)
    assert "review-1/" in str(raised.value)
    assert not isinstance(raised.value, GhUnavailable)


@pytest.mark.asyncio
async def test_sdlc_review_should_raise_when_rereviewing_a_pr_with_no_review_document(tmp_path, mocker):
    """Test re-review PR mode raises when the target has no review document.

    Given:
        closing_issue resolves PR 10 to issue 7, but no issue-#7 review
        directory exists on disk.
    When:
        sdlc_review(pr_number=10, verify=1) is called.
    Then:
        It should raise ValueError surfaced by load_review_findings.
    """
    # Arrange
    mocker.patch.object(pr_state, "closing_issue", lambda pr_number: 7)

    # Act / Assert
    with pytest.raises(ValueError):
        await sdlc_review(pr_number=10, verify=1)


@pytest.mark.asyncio
async def test_sdlc_review_should_raise_when_rereviewing_a_missing_iteration(tmp_path, mocker):
    """Test re-review PR mode raises when the requested iteration is absent.

    Given:
        Issue 7 has only review-1/round-1.md but verify=5 is requested.
    When:
        sdlc_review(pr_number=10, verify=5) is called.
    Then:
        It should raise ValueError naming the missing iteration.
    """
    # Arrange
    mocker.patch.object(pr_state, "closing_issue", lambda pr_number: 7)
    write_review_doc(tmp_path, ".sdlc/reviews/issue-#7", 1)

    # Act / Assert
    with pytest.raises(ValueError, match="iteration 5 not found"):
        await sdlc_review(pr_number=10, verify=5)


@pytest.mark.asyncio
async def test_sdlc_review_should_raise_when_rereviewing_paths_with_no_document(tmp_path):
    """Test re-review paths mode raises when no review doc exists for the slug.

    Given:
        No slug directory exists for the single literal file.
    When:
        sdlc_review(paths=["src/sdlc/server.py"], verify=1) is called.
    Then:
        It should raise ValueError surfaced by load_review_findings.
    """
    # Act / Assert
    with pytest.raises(ValueError):
        await sdlc_review(paths=["src/sdlc/server.py"], verify=1)


@pytest.mark.asyncio
async def test_sdlc_review_finalize_should_inline_the_template_when_rereviewing(tmp_path, mocker):
    """Test a re-review's finalize phase still inlines the review-document template.

    Given:
        Issue 7 has review-1/round-1.md, PR 10 closes it, and a re-review round
        dispatched by sdlc_review(pr_number=10, verify=1) was registered and
        consolidated.
    When:
        sdlc_review_finalize is called with its token.
    Then:
        It should include all three of the template's severity-tier headings.
    """
    # Arrange
    mocker.patch.object(pr_state, "closing_issue", lambda pr_number: 7)
    write_review_doc(tmp_path, ".sdlc/reviews/issue-#7", 1)

    # Act
    result = await _finalize(await sdlc_review(pr_number=10, verify=1))

    # Assert
    assert "## Tier 1 — Blocking" in result
    assert "## Tier 2 — Advisory" in result
    assert "## Tier 3 — Incidental" in result


@pytest.mark.asyncio
async def test_sdlc_review_should_omit_the_rereview_directive_when_verify_is_unset(tmp_path, mocker):
    """Test sdlc_review without verify emits no re-review or seeded block.

    Given:
        closing_issue resolves PR 10 to issue 7 and verify is omitted.
    When:
        sdlc_review(pr_number=10) is called.
    Then:
        It should carry neither the re-review directive nor a seeded
        findings block.
    """
    # Arrange
    mocker.patch.object(pr_state, "closing_issue", lambda pr_number: 7)

    # Act
    result = await sdlc_review(pr_number=10)

    # Assert
    directive = _review_directive(result)
    assert "Re-review" not in directive
    assert "Verify" not in directive
    assert "Seeded findings" not in directive
    assert "Seeded from" not in directive


def _document_directory(result):
    """Return the slug directory sdlc_review resolved for a paths-mode call."""
    marker = "Review document directory: .sdlc/reviews/"
    directive = _review_directive(result)
    assert marker in directive, "no review document directory in the directive"
    return directive.split(marker, 1)[1].split("/", 1)[0]


@pytest.mark.asyncio
async def test_sdlc_review_should_name_the_file_stem_for_one_literal_path():
    """Test a single literal path resolves to that file's stem.

    Given:
        A paths-mode review of one literal file path with no glob
        metacharacters.
    When:
        sdlc_review is called with it.
    Then:
        The review document directory should be the file's stem, with no hash
        suffix — the readable case the slug rule exists to preserve.
    """
    # Act
    result = await sdlc_review(paths=["src/sdlc/role-guides/aie.md"])

    # Assert
    assert _document_directory(result) == "aie"


@pytest.mark.asyncio
async def test_sdlc_review_should_resolve_one_directory_regardless_of_path_order():
    """Test the slug is stable and order-independent for a multi-path target.

    Given:
        The same two file paths supplied in each order.
    When:
        sdlc_review is called with both orderings, and twice with the same
        glob.
    Then:
        Every call should resolve the same directory, sanitized of glob
        metacharacters and path separators. Successive rounds of one target
        accumulate under that directory, so an unstable slug would scatter a
        review chain across directories and a re-review would find nothing.
    """
    # Act
    forward = await sdlc_review(paths=["src/a.py", "src/b.py"])
    reversed_order = await sdlc_review(paths=["src/b.py", "src/a.py"])
    glob_first = await sdlc_review(paths=["src/sdlc/**/*.py"])
    glob_again = await sdlc_review(paths=["src/sdlc/**/*.py"])

    # Assert
    assert _document_directory(forward) == _document_directory(reversed_order)
    glob_slug = _document_directory(glob_first)
    assert glob_slug == _document_directory(glob_again)
    assert "*" not in glob_slug
    assert "/" not in glob_slug
    suffix = glob_slug.rsplit("-", 1)[1]
    assert len(suffix) == 8
    assert all(ch in "0123456789abcdef" for ch in suffix)


@pytest.mark.asyncio
async def test_sdlc_understand_chat_should_interpolate_query():
    """Test sdlc_understand_chat returns skill content with interpolated query.

    Given:
        A query string.
    When:
        sdlc_understand_chat(query="How does auth work?") is called.
    Then:
        It should return understand-chat skill content with the query appended.
    """
    # Act
    result = await sdlc_understand_chat(query="How does auth work?")

    # Assert
    assert "# Understand Chat Skill" in result
    assert "How does auth work?" in result


@pytest.mark.asyncio
async def test_sdlc_issue_should_inject_upstream_target_repo_when_fork(mocker):
    """Test sdlc_issue injects the upstream target-repo directive for a fork.

    Given:
        pr_state.resolve_repo reports the current repo is a fork of upstream/sdlc.
    When:
        sdlc_issue() is called.
    Then:
        It should append a "Target repo: upstream/sdlc" directive.
    """
    # Arrange
    patch_resolve_repo(mocker, _fork_repo())

    # Act
    result = await sdlc_issue()

    # Assert
    assert "Target repo: upstream/sdlc" in result
    assert "--repo upstream/sdlc" in result


@pytest.mark.asyncio
async def test_sdlc_issue_should_inject_current_repo_directive_when_not_fork(mocker):
    """Test sdlc_issue injects the current-repo directive when not a fork.

    Given:
        pr_state.resolve_repo reports the current repo is not a fork.
    When:
        sdlc_issue() is called.
    Then:
        It should append a current-repo directive instructing to omit --repo.
    """
    # Arrange
    patch_resolve_repo(mocker, current_repo())

    # Act
    result = await sdlc_issue()

    # Assert
    assert "omit --repo on gh commands that reference issues or PRs" in result


@pytest.mark.asyncio
async def test_sdlc_issue_should_omit_target_repo_when_gh_unavailable(mocker):
    """Test sdlc_issue appends no target-repo directive when gh is unavailable.

    Given:
        pr_state.resolve_repo raises GhUnavailable.
    When:
        sdlc_issue() is called.
    Then:
        It should still return the skill content with no "Target repo" directive.
    """
    # Arrange
    _patch_resolve_repo_unavailable(mocker)

    # Act
    result = await sdlc_issue()

    # Assert
    assert "# Issue Skill" in result
    assert "Target repo: upstream/sdlc" not in result
    assert "omit --repo on gh commands that reference issues or PRs" not in result


@pytest.mark.asyncio
async def test_sdlc_implement_should_inject_upstream_target_repo_when_fork(mocker):
    """Test sdlc_implement injects the upstream target-repo directive for a fork.

    Given:
        pr_state.dispatch returns None and resolve_repo reports a fork.
    When:
        sdlc_implement(number=42) is called.
    Then:
        It should append a "Target repo: upstream/sdlc" directive.
    """
    # Arrange
    mocker.patch.object(pr_state, "dispatch", lambda number, repo=None, review=None: None)
    patch_resolve_repo(mocker, _fork_repo())

    # Act
    result = await sdlc_implement(number=42)

    # Assert
    assert "Target repo: upstream/sdlc" in result


@pytest.mark.asyncio
async def test_sdlc_implement_should_inject_target_repo_on_continue_path(mocker):
    """Test sdlc_implement injects the target-repo directive on the continue path.

    Given:
        pr_state.dispatch returns a PrContext and resolve_repo reports a fork.
    When:
        sdlc_implement(number=42) is called.
    Then:
        It should append the target-repo directive alongside the PR metadata.
    """
    # Arrange
    context = PrContext(pr_number=42, head_ref="feature-x", url="https://example/pr/42")
    mocker.patch.object(pr_state, "dispatch", lambda number, repo=None, review=None: context)
    patch_resolve_repo(mocker, _fork_repo())

    # Act
    result = await sdlc_implement(number=42)

    # Assert
    assert "# Implement Continue Skill" in result
    assert "Target repo: upstream/sdlc" in result


@pytest.mark.asyncio
async def test_sdlc_implement_should_inject_target_repo_on_feedback_path(tmp_path, mocker):
    """Test sdlc_implement injects the target-repo directive on the feedback path.

    Given:
        pr_state.dispatch returns ReviewFindings and resolve_repo reports a fork.
    When:
        sdlc_implement(number=42) is called.
    Then:
        It should append the target-repo directive alongside the findings.
    """
    # Arrange
    path = write_review_doc(tmp_path, ".sdlc/reviews/issue-#7", 1)
    review_findings = pr_state.parse_review_document(path, issue_number=7, iteration=1)
    mocker.patch.object(
        pr_state, "dispatch", lambda number, repo=None, review=None: review_findings
    )
    patch_resolve_repo(mocker, _fork_repo())

    # Act
    result = await sdlc_implement(number=42)

    # Assert
    assert "# Implement Feedback Skill" in result
    assert "Target repo: upstream/sdlc" in result


@pytest.mark.asyncio
async def test_sdlc_implement_should_inject_target_repo_when_gh_state_unavailable(mocker):
    """Test sdlc_implement still injects the target repo on the diagnostic path.

    Given:
        pr_state.dispatch raises GhUnavailable but resolve_repo succeeds for a fork.
    When:
        sdlc_implement(number=42) is called.
    Then:
        It should return the fresh skill with the diagnostic note and the
        target-repo directive both appended.
    """
    # Arrange
    def raise_unavailable(_number, repo=None, review=None):
        raise GhUnavailable("gh state probe failed")

    mocker.patch.object(pr_state, "dispatch", raise_unavailable)
    patch_resolve_repo(mocker, _fork_repo())

    # Act
    result = await sdlc_implement(number=42)

    # Assert
    assert "# Implement Skill" in result
    assert "diagnostic" in result
    assert "Target repo: upstream/sdlc" in result


@pytest.mark.asyncio
async def test_sdlc_implement_should_omit_target_repo_when_resolve_unavailable(mocker):
    """Test sdlc_implement omits the target-repo directive when resolve fails.

    Given:
        pr_state.dispatch returns None and resolve_repo raises GhUnavailable.
    When:
        sdlc_implement(number=42) is called.
    Then:
        It should return the fresh skill with no "Target repo" directive.
    """
    # Arrange
    mocker.patch.object(pr_state, "dispatch", lambda number, repo=None, review=None: None)
    _patch_resolve_repo_unavailable(mocker)

    # Act
    result = await sdlc_implement(number=42)

    # Assert
    assert "# Implement Skill" in result
    assert "Target repo: upstream/sdlc" not in result
    assert "omit --repo on gh commands that reference issues or PRs" not in result


@pytest.mark.asyncio
async def test_sdlc_test_should_inject_target_repo_directive(mocker):
    """Test sdlc_test injects the upstream target-repo directive for a fork.

    Given:
        pr_state.resolve_repo reports the current repo is a fork.
    When:
        sdlc_test(issue_number=42) is called.
    Then:
        It should append a "Target repo: upstream/sdlc" directive.
    """
    # Arrange
    patch_resolve_repo(mocker, _fork_repo())

    # Act
    result = await sdlc_test(issue_number=42)

    # Assert
    assert "# Test Skill" in result
    assert "Target repo: upstream/sdlc" in result


@pytest.mark.asyncio
async def test_sdlc_test_should_omit_target_repo_when_gh_unavailable(mocker):
    """Test sdlc_test appends no target-repo directive when gh is unavailable.

    Given:
        pr_state.resolve_repo raises GhUnavailable.
    When:
        sdlc_test(issue_number=42) is called.
    Then:
        It should return the skill content with no "Target repo" directive.
    """
    # Arrange
    _patch_resolve_repo_unavailable(mocker)

    # Act
    result = await sdlc_test(issue_number=42)

    # Assert
    assert "# Test Skill" in result
    assert "Target repo: upstream/sdlc" not in result
    assert "omit --repo on gh commands that reference issues or PRs" not in result


@pytest.mark.asyncio
async def test_sdlc_commit_should_inject_target_repo_directive(mocker):
    """Test sdlc_commit injects the upstream target-repo directive for a fork.

    Given:
        pr_state.resolve_repo reports the current repo is a fork.
    When:
        sdlc_commit() is called.
    Then:
        It should append a "Target repo: upstream/sdlc" directive.
    """
    # Arrange
    patch_resolve_repo(mocker, _fork_repo())

    # Act
    result = await sdlc_commit()

    # Assert
    assert "# Commit Skill" in result
    assert "Target repo: upstream/sdlc" in result


@pytest.mark.asyncio
async def test_sdlc_commit_should_omit_target_repo_when_gh_unavailable(mocker):
    """Test sdlc_commit appends no target-repo directive when gh is unavailable.

    Given:
        pr_state.resolve_repo raises GhUnavailable.
    When:
        sdlc_commit() is called.
    Then:
        It should return the skill content with no "Target repo" directive.
    """
    # Arrange
    _patch_resolve_repo_unavailable(mocker)

    # Act
    result = await sdlc_commit()

    # Assert
    assert "# Commit Skill" in result
    assert "Target repo: upstream/sdlc" not in result
    assert "omit --repo on gh commands that reference issues or PRs" not in result


@pytest.mark.asyncio
async def test_sdlc_pr_should_inject_target_repo_directive(mocker):
    """Test sdlc_pr injects the upstream target-repo directive for a fork.

    Given:
        pr_state.resolve_repo reports the current repo is a fork.
    When:
        sdlc_pr(issue_number=42) is called.
    Then:
        It should append a "Target repo: upstream/sdlc" directive.
    """
    # Arrange
    patch_resolve_repo(mocker, _fork_repo())

    # Act
    result = await sdlc_pr(issue_number=42)

    # Assert
    assert "# PR Skill" in result
    assert "Target repo: upstream/sdlc" in result


@pytest.mark.asyncio
async def test_sdlc_pr_should_inject_target_repo_alongside_target_branch(mocker):
    """Test sdlc_pr injects the target repo together with the branch override.

    Given:
        pr_state.resolve_repo reports a fork and a target branch is given.
    When:
        sdlc_pr(issue_number=42, target="master") is called.
    Then:
        It should append both the target-branch override and the target-repo
        directive.
    """
    # Arrange
    patch_resolve_repo(mocker, _fork_repo())

    # Act
    result = await sdlc_pr(issue_number=42, target="master")

    # Assert
    assert "Target branch override: master" in result
    assert "Target repo: upstream/sdlc" in result


@pytest.mark.asyncio
async def test_sdlc_pr_should_omit_target_repo_when_gh_unavailable(mocker):
    """Test sdlc_pr appends no target-repo directive when gh is unavailable.

    Given:
        pr_state.resolve_repo raises GhUnavailable.
    When:
        sdlc_pr(issue_number=42) is called.
    Then:
        It should return the skill content with no "Target repo" directive.
    """
    # Arrange
    _patch_resolve_repo_unavailable(mocker)

    # Act
    result = await sdlc_pr(issue_number=42)

    # Assert
    assert "# PR Skill" in result
    assert "Target repo: upstream/sdlc" not in result
    assert "omit --repo on gh commands that reference issues or PRs" not in result


@pytest.mark.asyncio
async def test_sdlc_review_should_inject_target_repo_directive(mocker):
    """Test sdlc_review injects the upstream target-repo directive for a fork.

    Given:
        pr_state.resolve_repo reports the current repo is a fork.
    When:
        sdlc_review(pr_number=10) is called.
    Then:
        It should append a "Target repo: upstream/sdlc" directive.
    """
    # Arrange
    patch_resolve_repo(mocker, _fork_repo())

    # Act
    result = await sdlc_review(pr_number=10)

    # Assert
    assert "# Review Skill" in result
    assert "Target repo: upstream/sdlc" in result


@pytest.mark.asyncio
async def test_sdlc_review_should_omit_target_repo_when_gh_unavailable(mocker):
    """Test sdlc_review appends no target-repo directive when gh is unavailable.

    Given:
        pr_state.resolve_repo raises GhUnavailable.
    When:
        sdlc_review(pr_number=10) is called.
    Then:
        It should return the skill content with no "Target repo" directive.
    """
    # Arrange
    _patch_resolve_repo_unavailable(mocker)

    # Act
    result = await sdlc_review(pr_number=10)

    # Assert
    assert "# Review Skill" in result
    assert "Target repo: upstream/sdlc" not in result
    assert "omit --repo on gh commands that reference issues or PRs" not in result


@pytest.mark.asyncio
async def test_get_test_guide_should_return_bundled_python_guide():
    """Test the test/python URI serves the bundled Python testing guide.

    Given:
        The package bundles src/sdlc/test-guides/python.md.
    When:
        test_guide(stem="python") is called.
    Then:
        It should return the Python test guide content.
    """
    # Act
    result = await get_test_guide(stem="python")

    # Assert
    assert "# Python Test Guide" in result


@pytest.mark.asyncio
async def test_get_test_guide_should_return_error_when_stem_unknown():
    """Test an unknown test guide stem returns an error message.

    Given:
        A stem with no corresponding guide file.
    When:
        test_guide(stem="nonexistent") is called.
    Then:
        It should return a "not found" message.
    """
    # Act
    result = await get_test_guide(stem="nonexistent")

    # Assert
    assert "not found" in result.lower()


@pytest.mark.asyncio
async def test_get_style_guide_should_return_bundled_markdown_guide():
    """Test the style/markdown URI serves the bundled Markdown style guide.

    Given:
        The package bundles src/sdlc/style-guides/markdown.md.
    When:
        style_guide(stem="markdown") is called.
    Then:
        It should return the Markdown style guide content.
    """
    # Act
    result = await get_style_guide(stem="markdown")

    # Assert
    assert "# Markdown style guide" in result


@pytest.mark.asyncio
async def test_get_default_config_should_return_shipped_json():
    """Test default_config returns the package config.json content.

    Given:
        The package ships src/sdlc/config.json.
    When:
        default_config() is called.
    Then:
        It should return parseable JSON containing the kebab-case guide-map.
    """
    # Act
    result = await get_default_config()

    # Assert
    parsed = json.loads(result)
    assert "guide-map" in parsed
    assert "test" in parsed["guide-map"]
    assert "style" in parsed["guide-map"]
    assert "role" in parsed["guide-map"]


@pytest.mark.asyncio
async def test_get_role_guide_should_return_bundled_general_purpose_role():
    """Test the role/general-purpose URI serves the bundled default role.

    Given:
        The package bundles src/sdlc/role-guides/general-purpose.md.
    When:
        get_role_guide(stem="general-purpose") is called.
    Then:
        It should return the general-purpose role content.
    """
    # Act
    result = await get_role_guide(stem="general-purpose")

    # Assert
    assert "# Role: general-purpose" in result


@pytest.mark.asyncio
async def test_get_role_guide_should_return_bundled_aie_role():
    """Test the role/aie URI serves the bundled AI-engineering role.

    Given:
        The package bundles src/sdlc/role-guides/aie.md.
    When:
        get_role_guide(stem="aie") is called.
    Then:
        It should return the aie role content with its lens and blocking policy.
    """
    # Act
    result = await get_role_guide(stem="aie")

    # Assert
    assert "# Role: aie" in result
    assert "## Lens / identity" in result
    assert "## Blocking policy" in result


@pytest.mark.asyncio
async def test_get_role_guide_should_return_error_when_stem_unknown():
    """Test an unknown role guide stem returns an error message.

    Given:
        A stem with no corresponding role file.
    When:
        get_role_guide(stem="nonexistent") is called.
    Then:
        It should return a "not found" message.
    """
    # Act
    result = await get_role_guide(stem="nonexistent")

    # Assert
    assert "not found" in result.lower()


@pytest.mark.asyncio
async def test_role_template_should_return_template_content():
    """Test the role-template resource serves the bundled role template.

    Given:
        The package bundles src/sdlc/role-template.md.
    When:
        role_template() is called.
    Then:
        It should return the two required body section headings.
    """
    # Act
    result = await role_template()

    # Assert
    assert "## Lens / identity" in result
    assert "## Blocking policy" in result


@pytest.mark.asyncio
async def test_review_rationale_should_return_document_content():
    """Test the rationale resource serves the review skill's design reasoning.

    Given:
        The bundled review-rationale document.
    When:
        The sdlc://review-rationale resource is read.
    Then:
        It should return the document, carrying its no-rules disclaimer. The
        disclaimer is the safety property the whole split rests on: a rule can
        only be in the skill, because a normative sentence here is forbidden.
    """
    # Act
    result = await review_rationale()

    # Assert
    assert "# Review skill \u2014 design rationale" in result
    assert "**This document carries NO rules.**" in result
    assert "## R10. Step 10" in result


@pytest.mark.asyncio
async def test_review_template_should_return_template_content():
    """Test the review-template resource serves the bundled review template.

    Given:
        The package bundles src/sdlc/review-template.md.
    When:
        review_template() is called.
    Then:
        It should return all three severity-tier headings.
    """
    # Act
    result = await review_template()

    # Assert
    assert "## Tier 1 — Blocking" in result
    assert "## Tier 2 — Advisory" in result
    assert "## Tier 3 — Incidental" in result


@pytest.mark.asyncio
async def test_review_template_should_serve_the_iterate_fields_without_their_fences():
    """Test the resource carries every field, iterate ones included, and no fence markers.

    Given:
        The template fences its iterate-only origin line and dispositions section.
    When:
        review_template() is called.
    Then:
        It should include both and no fence comment.
    """
    # Act
    result = await review_template()

    # Assert
    assert "**Origin:**" in result
    assert "## Dispositions this round" in result
    assert "<!-- iterate:" not in result


@pytest.mark.asyncio
async def test_sdlc_review_finalize_should_append_the_iterate_template_fields_only_in_iterate_mode(mocker):
    """Test a fresh round's prompt does not pay for the iterate template fields.

    Given:
        Two PR rounds, dispatched by sdlc_review with and without iterate,
        each registered and consolidated.
    When:
        sdlc_review_finalize is called with each token.
    Then:
        The template's Origin line and dispositions section should appear
        only with iterate, and no fence marker in either.
    """
    # Arrange
    mocker.patch.object(pr_state, "closing_issue", lambda pr_number: 40)

    # Act
    plain = await _finalize(await sdlc_review(pr_number=45))
    looped = await _finalize(await sdlc_review(pr_number=45, iterate=True))

    # Assert
    assert "**Origin:** <(iterate)" not in plain
    assert "## Dispositions this round\n\n<Iterate re-review only." not in plain
    assert "**Origin:** <(iterate)" in looped
    assert "## Dispositions this round\n\n<Iterate re-review only." in looped
    assert "<!-- iterate:" not in plain and "<!-- iterate:" not in looped


@pytest.mark.asyncio
async def test_sdlc_roles_should_include_general_purpose_uri():
    """Test sdlc_roles lists the bundled general-purpose role as a URI.

    Given:
        The package bundles the general-purpose role.
    When:
        sdlc_roles() is called.
    Then:
        The general-purpose role URI is present in the result.
    """
    # Act
    result = await sdlc_roles()

    # Assert
    assert "sdlc://guides/role/general-purpose" in result


@pytest.mark.asyncio
async def test_sdlc_roles_should_include_aie_uri():
    """Test sdlc_roles lists the bundled aie role as a URI.

    Given:
        The package bundles the aie role alongside general-purpose.
    When:
        sdlc_roles() is called.
    Then:
        The aie role URI is present in the result.
    """
    # Act
    result = await sdlc_roles()

    # Assert
    assert "sdlc://guides/role/aie" in result


@pytest.mark.asyncio
async def test_sdlc_roles_should_return_role_uris():
    """Test every entry sdlc_roles returns is a role resource URI.

    Given:
        The discovered roles (at least the bundled general-purpose).
    When:
        sdlc_roles() is called.
    Then:
        Every returned entry is an sdlc://guides/role/ URI.
    """
    # Act
    result = await sdlc_roles()

    # Assert
    assert all(uri.startswith("sdlc://guides/role/") for uri in result)


@pytest.mark.asyncio
async def test_sdlc_role_scope_should_return_all_paths_for_general_purpose():
    """Test sdlc_role_scope scopes the whole diff to the general-purpose role.

    Given:
        The bundled default guide-map maps general-purpose to '**/*'.
    When:
        sdlc_role_scope(paths, role="general-purpose") is called.
    Then:
        Every supplied path is returned in scope.
    """
    # Arrange
    paths = ["src/sdlc/server.py", "README.md"]

    # Act
    result = await sdlc_role_scope(paths=paths, role="general-purpose")

    # Assert
    assert result == paths


@pytest.mark.asyncio
async def test_sdlc_role_scope_should_return_empty_for_unknown_role():
    """Test sdlc_role_scope returns no files for a role with no guide-map entry.

    Given:
        A role stem not mapped to any glob in the bundled guide-map.role.
    When:
        sdlc_role_scope(paths, role="nonexistent") is called.
    Then:
        It should return an empty list regardless of the supplied paths.
    """
    # Act
    result = await sdlc_role_scope(paths=["src/sdlc/server.py"], role="nonexistent")

    # Assert
    assert result == []


@pytest.mark.asyncio
async def test_sdlc_role_should_return_skill_with_target_role():
    """Test sdlc_role returns the role skill with the target role appended.

    Given:
        A role name.
    When:
        sdlc_role(name="architect") is called.
    Then:
        It should return the role skill content with "Target role: architect".
    """
    # Act
    result = await sdlc_role(name="architect")

    # Assert
    assert "# Role Skill" in result
    assert "Target role: architect" in result


@pytest.mark.asyncio
async def test_sdlc_role_should_inline_role_template():
    """Test sdlc_role inlines the role-document template into the prompt.

    Given:
        A role name.
    When:
        sdlc_role(name="architect") is called.
    Then:
        It should include the template's two required body section headings.
    """
    # Act
    result = await sdlc_role(name="architect")

    # Assert
    assert "## Lens / identity" in result
    assert "## Blocking policy" in result


@pytest.mark.asyncio
async def test_sdlc_guides_for_should_return_python_uri_for_py_path():
    """Test sdlc_guides_for resolves a Python source path to the python guide URI.

    Given:
        Default guide-map maps '**/*.py' to ['python'].
    When:
        sdlc_guides_for(['src/foo.py'], 'test') is called.
    Then:
        It should return ['sdlc://guides/test/python'].
    """
    # Act
    result = await sdlc_guides_for(paths=["src/foo.py"], kind="test")

    # Assert
    assert result == ["sdlc://guides/test/python"]


@pytest.mark.asyncio
async def test_sdlc_guides_for_should_return_markdown_uri_for_md_path():
    """Test sdlc_guides_for resolves a Markdown path to the markdown style guide.

    Given:
        Default guide-map maps '**/*.md' to ['markdown'] under 'style'.
    When:
        sdlc_guides_for(['README.md'], 'style') is called.
    Then:
        It should return ['sdlc://guides/style/markdown'].
    """
    # Act
    result = await sdlc_guides_for(paths=["README.md"], kind="style")

    # Assert
    assert result == ["sdlc://guides/style/markdown"]


@pytest.mark.asyncio
async def test_sdlc_guides_for_should_return_empty_when_path_unmatched():
    """Test sdlc_guides_for returns an empty list when no pattern matches.

    Given:
        Default guide-map has no entry for files of arbitrary extension '.xyz'.
    When:
        sdlc_guides_for(['foo.xyz'], 'test') is called.
    Then:
        It should return [].
    """
    # Act
    result = await sdlc_guides_for(paths=["foo.xyz"], kind="test")

    # Assert
    assert result == []


@pytest.mark.asyncio
async def test_sdlc_guides_for_should_union_matches_across_paths():
    """Test sdlc_guides_for unions matches across multiple input paths.

    Given:
        Multiple paths with different extensions.
    When:
        sdlc_guides_for is called with a Python and a Markdown path under 'style'.
    Then:
        Only the markdown guide is returned (default style map only knows .md).
    """
    # Act
    result = await sdlc_guides_for(paths=["foo.py", "README.md"], kind="style")

    # Assert
    assert result == ["sdlc://guides/style/markdown"]


@pytest.mark.asyncio
async def test_sdlc_guides_for_should_return_empty_when_paths_empty():
    """Test sdlc_guides_for returns an empty list when no paths are supplied.

    Given:
        An empty list of paths.
    When:
        sdlc_guides_for(paths=[], kind="test") is called.
    Then:
        It should return [].
    """
    # Act
    result = await sdlc_guides_for(paths=[], kind="test")

    # Assert
    assert result == []


@pytest.mark.asyncio
async def test_agents_md_should_return_file_content():
    """Test agents_md returns the AGENTS.md content.

    Given:
        The repo has AGENTS.md.
    When:
        agents_md() is called.
    Then:
        It should return the AGENTS.md content.
    """
    # Act
    result = await agents_md()

    # Assert
    assert "# SDLC Pipeline for LLM Agents" in result


@pytest.mark.asyncio
async def test_agents_md_should_carry_only_loadable_json_examples():
    """Test every fenced json block in AGENTS.md parses as JSON.

    Given:
        AGENTS.md, whose config example is the only worked example of
        .sdlc/config.json and which review.md directs agents to edit.
    When:
        Each ```json block is parsed.
    Then:
        All should load. JSON has no comments, and guides.load_user_config
        raises on a malformed file at import and on every review — so an
        annotated example that gets copied takes down every sdlc_* call for
        that project, not just the review.
    """
    # Arrange
    content = await agents_md()

    # Act
    blocks = re.findall(r"```json\n(.*?)```", content, re.DOTALL)

    # Assert
    assert blocks, "AGENTS.md carries no json examples to check"
    for block in blocks:
        json.loads(block)


@pytest.mark.asyncio
async def test_knowledge_graph_should_return_content_when_file_exists(tmp_path):
    """Test knowledge_graph returns graph content when the file exists.

    Given:
        The knowledge graph file exists in the working directory.
    When:
        knowledge_graph() is called.
    Then:
        It should return the knowledge graph JSON content.
    """
    # Arrange
    kg_dir = tmp_path / ".understand-anything"
    kg_dir.mkdir()
    kg_file = kg_dir / "knowledge-graph.json"
    kg_file.write_text('{"project": "test"}')

    # Act
    result = await knowledge_graph()

    # Assert
    assert '"project"' in result


@pytest.mark.asyncio
async def test_knowledge_graph_should_return_not_found_when_file_missing(tmp_path):
    """Test knowledge_graph returns not-found message when file is missing.

    Given:
        The knowledge graph file does not exist in the working directory.
    When:
        knowledge_graph() is called.
    Then:
        It should return a "not found" message.
    """
    # Act
    result = await knowledge_graph()

    # Assert
    assert "No knowledge graph found" in result


@pytest.mark.asyncio
async def test_sdlc_review_should_omit_the_branch_directive_when_nothing_sets_one(tmp_path):
    """Test no branch directive is emitted when neither argument nor config sets one.

    Given:
        No target argument and no configured review branch.
    When:
        sdlc_review(paths=[...]) is called.
    Then:
        It should emit no review commit branch directive, leaving the skill to
        commit to the checked-out branch.
    """
    # Act
    result = await sdlc_review(paths=["src/sdlc/server.py"])

    # Assert
    assert "Review commit branch" not in _review_directive(result)


@pytest.mark.asyncio
async def test_sdlc_review_should_emit_the_resolved_issue_when_rereviewing_a_pr(tmp_path, mocker):
    """Test a PR-mode re-review names the linked issue like a fresh round does.

    Given:
        Issue 7 has review-1/round-1.md and PR 10 closes it.
    When:
        sdlc_review(pr_number=10, verify=1) is called.
    Then:
        It should emit the Resolved issue directive the skill is told to
        consume rather than re-derive.
    """
    # Arrange
    mocker.patch.object(pr_state, "closing_issue", lambda pr_number: 7)
    write_review_doc(tmp_path, ".sdlc/reviews/issue-#7", 1)

    # Act
    result = await sdlc_review(pr_number=10, verify=1)

    # Assert
    assert "Resolved issue: #7" in _review_directive(result)


@pytest.mark.asyncio
async def test_sdlc_review_should_raise_when_the_requested_iteration_is_zero(tmp_path):
    """Test verify=0 is treated as a requested iteration, not as unset.

    Given:
        A slug directory holding review-1/round-1.md.
    When:
        sdlc_review(paths=[...], verify=0) is called.
    Then:
        It should raise ValueError for the missing round rather than silently
        running a fresh review.
    """
    # Arrange
    write_review_doc(tmp_path, ".sdlc/reviews/server", 1)

    # Act & assert
    with pytest.raises(ValueError):
        await sdlc_review(paths=["src/sdlc/server.py"], verify=0)


@pytest.mark.asyncio
async def test_sdlc_review_should_never_reference_a_verify_document(tmp_path):
    """Test the removed verdict artifact is absent from the whole prompt.

    Given:
        A slug directory holding review-1/round-1.md.
    When:
        sdlc_review(paths=[...], verify=1) is called.
    Then:
        No verify- filename fragment should appear anywhere in the returned
        prompt, inlined skill and template included.
    """
    # Arrange
    write_review_doc(tmp_path, ".sdlc/reviews/server", 1)

    # Act
    result = await sdlc_review(paths=["src/sdlc/server.py"], verify=1)

    # Assert
    assert "verify-" not in result
    assert "Verify document" not in result


@pytest.mark.asyncio
async def test_sdlc_review_should_omit_the_issue_line_when_rereviewing_paths(tmp_path):
    """Test a paths-mode seeded block is not keyed to an issue.

    Given:
        A slug directory holding review-1/round-1.md, reviewed in paths mode where no
        issue applies.
    When:
        sdlc_review(paths=[...], verify=1) is called.
    Then:
        The seeded block should carry no issue line, rather than the sentinel
        issue zero the endpoint passes internally.
    """
    # Arrange
    write_review_doc(tmp_path, ".sdlc/reviews/server", 1)

    # Act
    result = await sdlc_review(paths=["src/sdlc/server.py"], verify=1)

    # Assert
    directive = _review_directive(result)
    assert "Issue: #0" not in directive
    assert "Resolved issue:" not in directive


@pytest.mark.asyncio
async def test_sdlc_review_should_lead_with_the_target_directive_when_rereviewing_a_pr(tmp_path, mocker):
    """Test the mode-selecting directive precedes the seeded findings block.

    Given:
        Issue 7 has review-1/round-1.md and PR 10 closes it.
    When:
        sdlc_review(pr_number=10, verify=1) is called.
    Then:
        Target PR should appear before the seeded-findings header, so the
        directive deciding whether gh runs is not buried behind a rendered
        dump of an entire prior review document.
    """
    # Arrange
    mocker.patch.object(pr_state, "closing_issue", lambda pr_number: 7)
    write_review_doc(tmp_path, ".sdlc/reviews/issue-#7", 1)

    # Act
    directive = _review_directive(await sdlc_review(pr_number=10, verify=1))

    # Assert
    assert directive.index("Target PR: #10") < directive.index("Seeded findings:")


@pytest.mark.asyncio
async def test_sdlc_review_should_lead_with_the_target_directive_when_rereviewing_paths(tmp_path):
    """Test paths mode also puts its target directive ahead of the seeding.

    Given:
        A slug directory holding review-1/round-1.md for the requested paths.
    When:
        sdlc_review(paths=[...], verify=1) is called.
    Then:
        Target paths and its paths-mode note should both precede the
        seeded-findings header, since a missed note means running gh in the
        one mode that forbids it.
    """
    # Arrange
    slug = "server"
    write_review_doc(tmp_path, f".sdlc/reviews/{slug}", 1)

    # Act
    directive = _review_directive(
        await sdlc_review(paths=["src/sdlc/server.py"], verify=1)
    )

    # Assert
    seeded = directive.index("Seeded findings:")
    assert directive.index("Target paths:") < seeded
    assert directive.index("Paths mode: no PR") < seeded


@pytest.mark.asyncio
async def test_sdlc_review_should_inherit_the_seeded_roles_when_rereviewing(tmp_path):
    """Test a re-review runs the roles the seeded document was produced under.

    Given:
        A review document whose Composition line names a non-default role.
    When:
        sdlc_review is re-run with --verify and no explicit roles.
    Then:
        It should dispatch that role rather than falling back to
        general-purpose, which would carry every seeded finding unexamined.
    """
    # Arrange
    directory = ".sdlc/reviews/server"
    path = write_review_doc(tmp_path, directory, 1)
    path.write_text(
        path.read_text().replace(
            "Header prose.",
            "Composition: 5 reviewer(s) per role across role(s) `aie` "
            "(5 × 1 = 5 reviewer subagents total).",
        )
    )

    # Act
    result = await sdlc_review(paths=["src/sdlc/server.py"], verify=1)

    # Assert
    directive = _review_directive(result)
    assert "Roles: aie" in directive
    assert "Roles: general-purpose" not in directive


@pytest.mark.asyncio
async def test_sdlc_review_should_inherit_roles_from_the_elided_composition(tmp_path):
    """Test the template's own elided Composition shape still yields its roles.

    Given:
        A seeded document whose Composition line lists its roles followed by
        an ellipsis before the parenthetical, which is the shape the bundled
        template models and the skill tells the writing agent to follow.
    When:
        sdlc_review is re-run with --verify and no explicit roles.
    Then:
        Both roles should be inherited, and no coverage warning emitted.
    """
    # Arrange
    directory = ".sdlc/reviews/server"
    path = write_review_doc(tmp_path, directory, 1)
    path.write_text(
        path.read_text().replace(
            "Header prose.",
            "Composition: 3 reviewer(s) per role across role(s) `aie`, "
            "`general-purpose`, … (`3 × 2` reviewer subagents total).",
        )
    )

    # Act
    result = await sdlc_review(paths=["src/sdlc/server.py"], verify=1)

    # Assert
    directive = _review_directive(result)
    assert "Roles: aie, general-purpose" in directive
    assert "Seeded-role coverage warning" not in directive


@pytest.mark.asyncio
async def test_sdlc_review_should_warn_when_the_seeded_roles_cannot_be_read(tmp_path):
    """Test a failed role inheritance is announced rather than silent.

    Given:
        A seeded document whose Composition line names its roles in prose,
        with no backticked stems to collect.
    When:
        sdlc_review is re-run with --verify and no explicit roles.
    Then:
        It should fall back to general-purpose AND say so. Narrowing chosen by
        the user is already warned about, so the strictly worse case — nobody
        chose it and every seeded finding from another role carries unexamined
        — must not be the quiet one.
    """
    # Arrange
    directory = ".sdlc/reviews/server"
    path = write_review_doc(tmp_path, directory, 1)
    path.write_text(
        path.read_text().replace(
            "Header prose.",
            "Composition: three reviewers per role across role(s) aie and "
            "general-purpose, six reviewer subagents total.",
        )
    )

    # Act
    result = await sdlc_review(paths=["src/sdlc/server.py"], verify=1)

    # Assert
    directive = _review_directive(result)
    assert "Roles: general-purpose" in directive
    assert "Seeded-role coverage warning" in directive
    assert "Composition line could not be read" in directive


@pytest.mark.asyncio
async def test_sdlc_review_should_treat_an_empty_role_list_as_omitted(tmp_path):
    """Test roles=[] falls back rather than rendering a bare Roles line.

    Given:
        An explicit empty role list on a fresh round and on a re-review whose
        seeded document names a role.
    When:
        sdlc_review is called.
    Then:
        The fresh round should default to general-purpose and the re-review
        should still inherit, instead of emitting `Roles: ` and — on the
        re-review — warning against every seeded role at once.
    """
    # Arrange
    directory = ".sdlc/reviews/server"
    path = write_review_doc(tmp_path, directory, 1)
    path.write_text(
        path.read_text().replace(
            "Header prose.",
            "Composition: 5 reviewer(s) per role across role(s) `aie` "
            "(5 × 1 = 5 reviewer subagents total).",
        )
    )

    # Act
    fresh = _review_directive(
        await sdlc_review(paths=["src/sdlc/server.py"], roles=[])
    )
    rereview = _review_directive(
        await sdlc_review(paths=["src/sdlc/server.py"], roles=[], verify=1)
    )

    # Assert
    assert "Roles: general-purpose" in fresh
    assert "Roles: aie" in rereview
    assert "Seeded-role coverage warning" not in rereview


@pytest.mark.asyncio
async def test_sdlc_review_should_warn_when_roles_miss_the_seeded_set(tmp_path):
    """Test an explicit role list that cannot cover the seeded set is flagged.

    Given:
        A seeded document raised by `aie`, re-reviewed with a different role.
    When:
        sdlc_review is called with that explicit role list.
    Then:
        It should warn that the uncovered role's findings will carry without
        re-examination, and the roles it names to re-run with should be the
        UNION of the seeded and requested roles — naming the seeded roles
        alone would cure the gap by discarding the lens the caller chose.
    """
    # Arrange
    directory = ".sdlc/reviews/server"
    path = write_review_doc(tmp_path, directory, 1)
    path.write_text(
        path.read_text().replace(
            "Header prose.",
            "Composition: 1 reviewer(s) per role across role(s) `aie` "
            "(1 × 1 = 1 reviewer subagents total).",
        )
    )

    # Act
    result = await sdlc_review(
        paths=["src/sdlc/server.py"], verify=1, roles=["general-purpose"]
    )

    # Assert
    directive = _review_directive(result)
    assert "Seeded-role coverage warning" in directive
    assert "--roles aie general-purpose" in directive


@pytest.mark.asyncio
async def test_sdlc_review_rereview_should_emit_the_target_repo_directive(tmp_path, mocker):
    """Test a PR-mode re-review injects the target-repo directive too.

    Given:
        A seeded review document and a fork whose upstream is upstream/sdlc.
    When:
        sdlc_review is re-run with --verify in PR mode.
    Then:
        It should emit the directive, and emit it BEFORE the repository
        directive. Step 1 of the skill STOPs when the directive is absent, so
        a re-review that silently dropped it would halt every PR-mode pass —
        and the ordering is what keeps it in the leading span ahead of the
        seeded dump, which the surrounding comment block argues for and
        nothing asserted.
    """
    # Arrange
    directory = ".sdlc/reviews/issue-#7"
    write_review_doc(tmp_path, directory, 1)
    patch_resolve_repo(mocker, _fork_repo())
    mocker.patch.object(
        pr_state, "_find_closing_issue", lambda repo, number: 7
    )

    # Act
    result = await sdlc_review(pr_number=42, verify=1)

    # Assert — isolate the appended block; the skill prose documents both names
    directive = _review_directive(result)
    assert "Target repo: upstream/sdlc" in directive
    assert directive.index("Target repo: upstream/sdlc") < directive.index(
        "Review round:"
    )


@pytest.mark.asyncio
async def test_sdlc_review_should_warn_when_the_composition_line_is_unreadable_and_roles_are_explicit(tmp_path):
    """Test an explicit role list against an unreadable Composition line warns.

    Given:
        A seeded document whose Composition line names no backticked stems,
        re-reviewed with an explicit role list.
    When:
        sdlc_review is called with that list.
    Then:
        It should still emit a coverage warning. This is the case where
        coverage is least knowable — nothing is known about what raised the
        seeded findings — so reporting nothing is the worst available answer,
        and the tool docstring promises a warning here.
    """
    # Arrange
    directory = ".sdlc/reviews/server"
    path = write_review_doc(tmp_path, directory, 1)
    path.write_text(
        path.read_text().replace(
            "Header prose.",
            "Composition: 1 reviewer(s) per role across role(s) aie, "
            "unbackticked and therefore unreadable.",
        )
    )

    # Act
    result = await sdlc_review(
        paths=["src/sdlc/server.py"], verify=1, roles=["general-purpose"]
    )

    # Assert
    directive = _review_directive(result)
    assert "Seeded-role coverage warning" in directive
    assert "could not be read" in directive
    assert "general-purpose" in directive


@pytest.mark.asyncio
async def test_sdlc_review_findings_should_return_the_requested_body(tmp_path):
    """Test the fetch serves a finding the outline elided.

    Given:
        A review document whose outline carries B1's heading but not its
        issue text.
    When:
        sdlc_review_findings is called for B1.
    Then:
        It should return the issue text and remediation, which is what a
        disposition or a remediation is judged against.
    """
    # Arrange
    path = write_review_doc(tmp_path, ".sdlc/reviews/issue-#7", 1)

    # Act
    result = await sdlc_review_findings(str(path), ["B1"])

    # Assert
    assert "The symbol `foo` should be `bar`." in result
    assert "Rename `foo` to `bar`." in result


@pytest.mark.asyncio
async def test_sdlc_review_findings_should_refuse_a_path_outside_the_reviews_dir(tmp_path):
    """Test a misdirected fetch is refused with the path named.

    Given:
        A document path outside `.sdlc/reviews/`.
    When:
        sdlc_review_findings is called with it.
    Then:
        It should refuse as `invalid-document`, naming the path; the server
        returns a refusal as a tool error the agent can read and correct.
    """
    # Arrange
    outside = tmp_path / "elsewhere.md"
    outside.write_text("# not a review document\n")

    # Act
    with pytest.raises(server.Refusal) as refused:
        await sdlc_review_findings(str(outside), ["B1"])

    # Assert
    assert refused.value.code == "invalid-document"
    assert "elsewhere.md" in str(refused.value)


@pytest.mark.asyncio
async def test_sdlc_review_findings_should_name_only_lines_the_tools_emit(tmp_path):
    """Test the findings tool points at the path lines the review tools print.

    Given:
        The `sdlc_review_findings` description and its `invalid-document`
        refusal.
    When:
        The description is read and a misdirected fetch is refused.
    Then:
        Both should name `Seeded document:`, the line a re-review carries,
        and neither should name `Seeded from:`, which no return carries.
    """
    # Arrange
    outside = tmp_path / "elsewhere.md"
    outside.write_text("# not a review document\n")
    tools = {t.name: t for t in await server.mcp.list_tools()}
    description = tools["sdlc_review_findings"].description

    # Act
    with pytest.raises(server.Refusal) as refused:
        await sdlc_review_findings(str(outside), ["B1"])

    # Assert
    for text in (description, str(refused.value)):
        assert "Seeded document:" in text
        assert "Seeded from:" not in text


@pytest.mark.asyncio
async def test_sdlc_review_findings_should_name_an_id_the_document_lacks(tmp_path):
    """Test a missing id comes back named rather than as a short answer.

    Given:
        A request for a finding the document does not hold.
    When:
        sdlc_review_findings is called.
    Then:
        It should name the id and say the document does not hold it, so the
        caller cannot mistake absence for a finding it already understood.
    """
    # Arrange
    path = write_review_doc(tmp_path, ".sdlc/reviews/issue-#7", 1)

    # Act
    result = await sdlc_review_findings(str(path), ["B4"])

    # Assert
    assert "B4" in result
    assert "NOT FOUND" in result


@pytest.mark.asyncio
async def test_sdlc_implement_should_say_so_when_the_document_cannot_be_reread(tmp_path, mocker):
    """Test a document that vanished degrades loudly, not silently.

    Given:
        A parsed review document whose file is gone by the time the block is
        rendered.
    When:
        sdlc_implement renders it.
    Then:
        It should fall back to the full rendering and SAY the outline was
        unavailable, naming what the fallback does not carry. A consumer that
        believes it holds the ledgers when it does not will rewrite the
        document over them.
    """
    # Arrange
    path = write_review_doc(tmp_path, ".sdlc/reviews/issue-#7", 1)
    review_findings = pr_state.parse_review_document(path, issue_number=7, iteration=1)
    path.unlink()
    mocker.patch.object(
        pr_state, "dispatch", lambda number, repo=None, review=None: review_findings
    )

    # Act
    result = await sdlc_implement(number=42)

    # Assert
    assert "could not be re-read" in result
    assert "ledgers" in result
    # The full rendering is what arrived, so the body IS present.
    assert "The symbol `foo` should be `bar`." in result


@pytest.mark.asyncio
async def test_sdlc_review_should_write_round_one_when_the_review_is_fresh(tmp_path):
    """Test a fresh review names round 1 and its metadata file.

    Given:
        A paths-mode target with no review documents on disk.
    When:
        sdlc_review is called without verify.
    Then:
        It should name review-1/round-1.md as the write target, round 1, and a
        metadata file beside the document.
    """
    # Act
    result = await sdlc_review(paths=["src/sdlc/server.py"])

    # Assert
    directive = _review_directive(result)
    assert "Review document: .sdlc/reviews/server/review-1/round-1.md" in directive
    assert "Review round: 1" in directive
    assert "Review metadata: .sdlc/reviews/server/review-1/round-1.meta.json" in directive


@pytest.mark.asyncio
async def test_sdlc_review_should_write_the_next_round_when_rereviewing_paths(tmp_path):
    """Test a paths-mode re-review writes a new round beside the seeded one.

    Given:
        A slug directory holding only round 1 of review 1.
    When:
        sdlc_review is called with verify=1 over the same paths.
    Then:
        It should seed from review-1/round-1.md and name review-1/round-2.md as the write
        target, leaving the seeded document as a read-only source.
    """
    # Arrange
    write_review_doc(tmp_path, ".sdlc/reviews/server", 1)

    # Act
    result = await sdlc_review(paths=["src/sdlc/server.py"], verify=1)

    # Assert
    directive = _review_directive(result)
    lines = directive.splitlines()
    assert "Re-review: review-1" in directive
    assert sum(1 for line in lines if line.startswith("Review document:")) == 1
    assert "Review document: .sdlc/reviews/server/review-1/round-2.md" in directive
    assert "Seeded document: .sdlc/reviews/server/review-1/round-1.md" in directive
    assert "Seeded findings: 1 in .sdlc/reviews/server/review-1/round-1.md" in directive
    assert "Review round: 2" in directive
    assert "Review metadata: .sdlc/reviews/server/review-1/round-2.meta.json" in directive
    assert "Target PR:" not in directive


@pytest.mark.asyncio
async def test_sdlc_review_should_write_the_next_round_when_rereviewing_a_pr(tmp_path, mocker):
    """Test a PR-mode re-review writes a new round in the issue directory.

    Given:
        Issue 7's directory holding only round 1 of review 1.
    When:
        sdlc_review is called with a PR number and verify=1.
    Then:
        It should name review-1/round-2.md under issue-#7 as the write target and
        count the seeded finding.
    """
    # Arrange
    mocker.patch.object(pr_state, "closing_issue", lambda pr_number: 7)
    write_review_doc(tmp_path, ".sdlc/reviews/issue-#7", 1)

    # Act
    result = await sdlc_review(pr_number=10, verify=1)

    # Assert
    directive = _review_directive(result)
    assert "Target PR: #10" in directive
    assert "Review document: .sdlc/reviews/issue-#7/review-1/round-2.md" in directive
    assert "Review round: 2" in directive
    assert "Seeded findings: 1 in .sdlc/reviews/issue-#7/review-1/round-1.md" in directive


def _three_rounds(tmp_path):
    """Write rounds 1, 2 and 3 of review 1 of the server paths target, naming B1, B2 and B3."""
    write_review_doc(tmp_path, ".sdlc/reviews/server", 1, finding_id="B1")
    write_review_doc(tmp_path, ".sdlc/reviews/server", 1, finding_id="B2", round=2)
    write_review_doc(tmp_path, ".sdlc/reviews/server", 1, finding_id="B3", round=3)


@pytest.mark.asyncio
async def test_sdlc_review_should_seed_from_the_latest_round(tmp_path):
    """Test a re-review seeds from the highest round on disk.

    Given:
        Review 1 with rounds 1, 2 and 3 on disk, each naming a different
        finding id.
    When:
        sdlc_review is called with verify=1.
    Then:
        It should seed from round 3, counting its one finding on the
        `Seeded findings:` line, and name round 4 as the write target.
    """
    # Arrange
    _three_rounds(tmp_path)

    # Act
    result = await sdlc_review(paths=["src/sdlc/server.py"], verify=1)

    # Assert
    directive = _review_directive(result)
    assert "Seeded document: .sdlc/reviews/server/review-1/round-3.md" in directive
    assert "Seeded findings: 1 in " in directive
    assert "Review document: .sdlc/reviews/server/review-1/round-4.md" in directive
    assert "Review round: 4" in directive


@pytest.mark.asyncio
async def test_sdlc_review_register_should_enumerate_only_the_latest_rounds_findings(tmp_path):
    """Test register enumerates the seeded round's findings and no earlier round's.

    Given:
        Review 1 with rounds 1, 2 and 3 on disk, each naming a different
        finding id, and a `--verify 1` round dispatched.
    When:
        sdlc_review_register records a reviewer.
    Then:
        It should enumerate round 3's B3 alone.
    """
    # Arrange
    _three_rounds(tmp_path)
    token = _round_token(await sdlc_review(paths=["src/sdlc/server.py"], verify=1))

    # Act
    register = await _registered(token)

    # Assert
    assert "- B3 | blocking | aie" in register
    assert "- B1 |" not in register
    assert "- B2 |" not in register


@pytest.mark.asyncio
async def test_sdlc_review_should_keep_to_the_requested_review_when_rereviewing(tmp_path):
    """Test a re-review stays on the review it was asked for.

    Given:
        Reviews 1 and 2 of one target, review 2 naming finding B9.
    When:
        sdlc_review is called with verify=1.
    Then:
        It should write the next round of review 1 and neither start review
        3 nor seed review 2's finding.
    """
    # Arrange
    write_review_doc(tmp_path, ".sdlc/reviews/server", 1)
    write_review_doc(tmp_path, ".sdlc/reviews/server", 2, finding_id="B9")

    # Act
    result = await sdlc_review(paths=["src/sdlc/server.py"], verify=1)

    # Assert
    directive = _review_directive(result)
    assert "Review document: .sdlc/reviews/server/review-1/round-2.md" in directive
    assert "review-3/" not in directive
    assert "B9" not in directive


@pytest.mark.asyncio
async def test_sdlc_review_should_not_count_a_later_round_as_a_new_review(tmp_path):
    """Test a fresh review numbers itself past reviews, not past rounds.

    Given:
        Review 1 with rounds 1 and 2 on disk and no review 2.
    When:
        sdlc_review is called without verify.
    Then:
        It should name review-2/round-1.md as the write target.
    """
    # Arrange
    write_review_doc(tmp_path, ".sdlc/reviews/server", 1)
    write_review_doc(tmp_path, ".sdlc/reviews/server", 1, round=2)

    # Act
    result = await sdlc_review(paths=["src/sdlc/server.py"])

    # Assert
    directive = _review_directive(result)
    assert "Review document: .sdlc/reviews/server/review-2/round-1.md" in directive
    assert "Review round: 1" in directive


@pytest.mark.asyncio
async def test_sdlc_review_should_rereview_a_hashed_slug_directory(tmp_path):
    """Test a re-review resolves a glob target's hashed slug directory.

    Given:
        A multi-glob target whose review lives under its hashed slug.
    When:
        sdlc_review is called with verify=1 over the same globs.
    Then:
        It should seed from and write beside the document in that slug
        directory.
    """
    # Arrange
    paths = ["src/**/*.py", "tests/*.py"]
    slug = "src-py-tests-py-b174fbb7"
    write_review_doc(tmp_path, f".sdlc/reviews/{slug}", 1)

    # Act
    result = await sdlc_review(paths=paths, verify=1)

    # Assert
    directive = _review_directive(result)
    assert f"Review document: .sdlc/reviews/{slug}/review-1/round-2.md" in directive
    assert f"Seeded findings: 1 in .sdlc/reviews/{slug}/review-1/round-1.md" in directive


@pytest.mark.asyncio
async def test_sdlc_review_should_place_the_seeded_block_after_the_round_token(tmp_path):
    """Test the seeded block trails every directive.

    Given:
        A target with round 1 of review 1 on disk.
    When:
        sdlc_review is called with verify=1.
    Then:
        It should emit the write-target, round and round-token directives
        before the seeded block, and no template: that is phase 3's.
    """
    # Arrange
    write_review_doc(tmp_path, ".sdlc/reviews/server", 1)

    # Act
    result = await sdlc_review(paths=["src/sdlc/server.py"], verify=1)

    # Assert
    token = result.index("\n\nRound token:")
    assert result.index("\n\nReview round:") < token
    assert result.index("\n\nReview metadata:") < token
    assert token < result.index("\nSeeded findings:")
    assert "\n\nReview document template:" not in result


@pytest.mark.asyncio
async def test_sdlc_review_should_omit_the_round_directives_when_the_issue_is_unresolved(
    mocker,
):
    """Test an unresolved linked issue yields no write-target directives.

    Given:
        A PR that closes no issue.
    When:
        sdlc_review is called in PR mode.
    Then:
        It should emit neither a round nor a metadata directive, since no
        document will be written.
    """
    # Arrange
    mocker.patch.object(pr_state, "closing_issue", lambda pr_number: None)

    # Act
    result = await sdlc_review(pr_number=10)

    # Assert
    directive = _review_directive(result)
    assert "Resolved issue: unresolved" in directive
    assert "Review round:" not in directive
    assert "Review metadata:" not in directive


@pytest.mark.asyncio
async def test_sdlc_review_should_reject_a_commit_branch_argument():
    """Test sdlc_review no longer accepts a commit-destination branch.

    Given:
        A caller passing the removed target argument.
    When:
        sdlc_review is called.
    Then:
        It should raise TypeError rather than silently ignore it.
    """
    # Act & assert
    with pytest.raises(TypeError):
        await sdlc_review(paths=["src/sdlc/server.py"], target="reviews")



# --- Iterate fences ---------------------------------------------------------
#
# Iterate-only review rules sit behind `<!-- iterate:begin -->` /
# `<!-- iterate:end -->` and are stripped by the same pass that strips the
# re-review fences. These tests point `SKILLS_DIR` — the filesystem boundary
# the skill is read across — at a synthetic skill, so nesting and malformed
# fences can be exercised without editing the real one.

_FENCE_MARKERS = {
    "rereview": ("<!-- rereview:begin -->", "<!-- rereview:end -->"),
    "iterate": ("<!-- iterate:begin -->", "<!-- iterate:end -->"),
}


def _synthetic_skill(mocker, tmp_path, text):
    (tmp_path / "review.md").write_text(text)
    mocker.patch.object(server, "SKILLS_DIR", tmp_path)


_NESTED_SKILL = (
    "shared\n"
    "<!-- rereview:begin -->\n"
    "rereview only\n"
    "<!-- iterate:begin -->\n"
    "rereview and iterate\n"
    "<!-- iterate:end -->\n"
    "<!-- rereview:end -->\n"
    "<!-- iterate:begin -->\n"
    "iterate only\n"
    "<!-- iterate:end -->\n"
    "tail\n"
)


def test_review_phase_should_strip_iterate_spans_by_default(mocker, tmp_path):
    """Test an ordinary review pays nothing for the loop's rules.

    Given:
        A skill with an iterate span outside any re-review span.
    When:
        review_phase(None, …) is called for a re-review without `iterate`.
    Then:
        It should drop the iterate span and every fence line, keeping the rest.
    """
    # Arrange
    _synthetic_skill(mocker, tmp_path, _NESTED_SKILL)

    # Act
    result = review_phase(None, rereview=True)

    # Assert
    assert result == "shared\nrereview only\ntail\n"


def test_review_phase_should_keep_iterate_spans_when_iterate(mocker, tmp_path):
    """Test an iterate assembly carries the iterate rules without their fences.

    Given:
        A skill with an iterate span outside any re-review span.
    When:
        review_phase(None, …) is called for a fresh round with `iterate=True`.
    Then:
        It should keep the iterate span's body, drop the re-review span, and
        emit no fence line.
    """
    # Arrange
    _synthetic_skill(mocker, tmp_path, _NESTED_SKILL)

    # Act
    result = review_phase(None, rereview=False, iterate=True)

    # Assert
    assert result == "shared\niterate only\ntail\n"


@pytest.mark.parametrize(
    "rereview, iterate, kept",
    [
        (False, False, False),
        (True, False, False),
        (False, True, False),
        (True, True, True),
    ],
)
def test_review_phase_should_keep_an_iterate_span_nested_in_a_rereview_span_only_when_both_are_kept(
    mocker, tmp_path, rereview, iterate, kept
):
    """Test a nested span needs both of its modes.

    Given:
        An iterate span inside a re-review span.
    When:
        review_phase(None, …) is called in each of the four mode combinations.
    Then:
        The nested line should survive only when both re-review and iterate
        are kept, since each marker type keeps its own depth.
    """
    # Arrange
    _synthetic_skill(mocker, tmp_path, _NESTED_SKILL)

    # Act
    result = review_phase(None, rereview=rereview, iterate=iterate)

    # Assert
    assert ("rereview and iterate" in result) is kept
    assert "<!--" not in result


@pytest.mark.parametrize(
    "text, message",
    [
        ("a\n<!-- iterate:end -->\nb\n", "unbalanced iterate fence"),
        ("a\n<!-- iterate:begin -->\nb\n", "iterate fence opened and never closed"),
    ],
)
def test_review_phase_should_raise_on_an_unbalanced_iterate_fence(
    mocker, tmp_path, text, message
):
    """Test a malformed iterate fence is refused rather than truncating.

    Given:
        A skill whose iterate fence closes before it opens, or never closes.
    When:
        review_phase(None, …) is called with `iterate=True`, so nothing would be
        stripped silently either way.
    Then:
        It should raise ValueError naming the iterate fence. An unclosed
        opener would otherwise delete the rest of the prompt in every
        ordinary assembly.
    """
    # Arrange
    _synthetic_skill(mocker, tmp_path, text)

    # Act & assert
    with pytest.raises(ValueError, match=message):
        review_phase(None, rereview=True, iterate=True)


def _fenced_nodes():
    """Draw a tree of plain lines and re-review / iterate spans."""
    line = st.just(("line",))
    return st.recursive(
        line,
        lambda children: st.tuples(
            st.just("span"),
            st.sampled_from(["rereview", "iterate"]),
            st.lists(children, max_size=4),
        ),
        max_leaves=12,
    )


def _render_fenced(nodes):
    """Render a node list to skill text and the mode set enclosing each line."""
    lines, modes = [], []

    def walk(items, enclosing):
        for node in items:
            if node[0] == "line":
                lines.append(f"line {len(modes)}")
                modes.append(enclosing)
                continue
            _, kind, children = node
            begin, end = _FENCE_MARKERS[kind]
            lines.append(begin)
            walk(children, enclosing | {kind})
            lines.append(end)

    walk(nodes, frozenset())
    return "".join(f"{line}\n" for line in lines), modes


@settings(
    max_examples=100,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(
    nodes=st.lists(_fenced_nodes(), max_size=5),
    rereview=st.booleans(),
    iterate=st.booleans(),
)
def test_review_phase_should_keep_a_line_only_when_every_enclosing_span_is_kept(
    nodes, rereview, iterate, tmp_path_factory, mocker
):
    """Test the single strip pass keeps exactly the lines its modes admit.

    Given:
        Any well-nested arrangement of re-review and iterate spans, nested in
        either order and to any depth, and any combination of modes.
    When:
        review_phase(None, …) assembles it.
    Then:
        A line should survive exactly when every span enclosing it belongs to
        a kept mode, in its original order, and no fence line should survive.
    """
    # Arrange
    text, modes = _render_fenced(nodes)
    kept_modes = {"rereview"} if rereview else set()
    if iterate:
        kept_modes.add("iterate")
    expected = "".join(
        f"line {index}\n"
        for index, enclosing in enumerate(modes)
        if enclosing <= kept_modes
    )
    directory = tmp_path_factory.mktemp("skill")

    # Act
    _synthetic_skill(mocker, directory, text)
    result = review_phase(None, rereview=rereview, iterate=iterate)

    # Assert
    assert result == expected


# ---------------------------------------------------------------------------
# Iterate mode on the stage tools
# ---------------------------------------------------------------------------


_ITERATE_DIRECTIVE_LINE = re.compile(r"^Iterate mode: on$", re.MULTILINE)


async def _stage(name, mocker, tmp_path, iterate):
    """Call one stage tool, routing sdlc_implement to the skill ``name`` names."""
    if name == "implement":
        mocker.patch.object(pr_state, "dispatch", lambda number, repo=None, review=None: None)
        return await sdlc_implement(number=40, iterate=iterate)
    if name == "implement-feedback":
        path = write_review_doc(tmp_path, ".sdlc/reviews/issue-#40", 1)
        findings = pr_state.parse_review_document(path, issue_number=40, iteration=1)
        mocker.patch.object(
            pr_state, "dispatch", lambda number, repo=None, review=None: findings
        )
        return await sdlc_implement(number=40, iterate=iterate)
    if name == "test":
        return await sdlc_test(40, iterate=iterate)
    if name == "commit":
        return await sdlc_commit(iterate=iterate)
    return await sdlc_pr(40, iterate=iterate)


_STAGES = ["implement", "implement-feedback", "test", "commit", "pr"]


@pytest.mark.asyncio
@pytest.mark.parametrize("name", _STAGES)
async def test_stage_tools_should_omit_the_iterate_waivers_without_iterate(
    name, mocker, tmp_path
):
    """Test an ordinary stage call carries no waiver and no directive.

    Given:
        A stage tool whose skill fences an Iterate mode section.
    When:
        It is called without iterate.
    Then:
        Neither the Iterate mode section, any fence comment, nor the
        `Iterate mode:` directive should appear.
    """
    # Act
    result = await _stage(name, mocker, tmp_path, iterate=False)

    # Assert
    assert "## Iterate mode" not in result
    assert "<!-- iterate:" not in result
    assert not _ITERATE_DIRECTIVE_LINE.search(result)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", _STAGES)
async def test_stage_tools_should_keep_the_iterate_waivers_with_iterate(
    name, mocker, tmp_path
):
    """Test a loop's stage call carries its waivers and the directive.

    Given:
        A stage tool whose skill fences an Iterate mode section.
    When:
        It is called with iterate=True.
    Then:
        The Iterate mode section should be present without its fence lines,
        and the `Iterate mode: on` directive appended once.
    """
    # Act
    result = await _stage(name, mocker, tmp_path, iterate=True)

    # Assert
    assert result.count("## Iterate mode\n") == 1
    assert "<!-- iterate:" not in result
    assert len(_ITERATE_DIRECTIVE_LINE.findall(result)) == 1


@pytest.mark.asyncio
async def test_sdlc_implement_should_except_its_kept_approval_from_the_directive(
    mocker, tmp_path
):
    """Test implement's iterate directive does not override its kept planning gate.

    Given:
        The implement stage, whose Iterate mode section keeps the planning
        approval as the loop's up-front gate.
    When:
        It is called with iterate=True.
    Then:
        The appended directive should except an approval the Iterate mode
        section keeps from its escalate-instead rule.
    """
    # Act
    result = await _stage("implement", mocker, tmp_path, iterate=True)

    # Assert
    directive = result[_ITERATE_DIRECTIVE_LINE.search(result).start() :]
    assert "The planning-phase approval is **not** waived" in result
    assert "except for an approval this skill's **Iterate mode** section says is kept" in directive


@pytest.mark.asyncio
async def test_sdlc_implement_should_omit_the_directive_on_the_continue_path(mocker):
    """Test a skill with no Iterate mode section is not handed a waiver claim.

    Given:
        A dispatch that resolves to a PR with no review document, routing to
        implement-continue, which has no iterate section.
    When:
        sdlc_implement is called with iterate=True.
    Then:
        It should return the continue skill without the directive.
    """
    # Arrange
    context = PrContext(pr_number=45, head_ref="40-x", url="https://example/pr/45")
    mocker.patch.object(pr_state, "dispatch", lambda number, repo=None, review=None: context)

    # Act
    result = await sdlc_implement(number=45, iterate=True)

    # Assert
    assert "# Implement Continue Skill" in result
    assert not _ITERATE_DIRECTIVE_LINE.search(result)


@pytest.mark.asyncio
async def test_sdlc_implement_should_keep_the_waivers_when_gh_state_is_unavailable(mocker):
    """Test the degraded implement path still honours iterate mode.

    Given:
        A dispatch that raises GhUnavailable.
    When:
        sdlc_implement is called with iterate=True.
    Then:
        It should return the implement skill with its Iterate mode section.
    """
    # Arrange
    def unavailable(number, repo=None, review=None):
        raise GhUnavailable("offline")

    mocker.patch.object(pr_state, "dispatch", unavailable)

    # Act
    result = await sdlc_implement(number=40, iterate=True)

    # Assert
    assert "## Iterate mode" in result
    assert _ITERATE_DIRECTIVE_LINE.search(result)


@pytest.mark.asyncio
@pytest.mark.parametrize(("iterate", "subagents", "expected"), [(False, None, 1), (True, None, 2), (True, 3, 3)])
async def test_sdlc_review_should_default_reviewers_per_role_by_mode(
    mocker, iterate, subagents, expected
):
    """Test iterate mode defaults the review to two reviewers per role.

    Given:
        A PR review, with and without iterate, and with an explicit count.
    When:
        sdlc_review is called.
    Then:
        It should report one reviewer by default, two in iterate mode, and an
        explicit count unchanged.
    """
    # Arrange
    mocker.patch.object(pr_state, "closing_issue", lambda pr_number: 40)

    # Act
    result = await sdlc_review(pr_number=45, subagents=subagents, iterate=iterate)

    # Assert
    assert f"Reviewers per role: {expected}" in result


@pytest.mark.asyncio
async def test_sdlc_review_should_keep_the_iterate_spans_only_in_iterate_mode(mocker):
    """Test the review skill's iterate rules reach only a loop's round.

    Given:
        A PR review.
    When:
        sdlc_review is called with and without iterate.
    Then:
        The clean-tree rule's `head_mismatch_expected` line and the push
        policy directive should appear only with iterate.
    """
    # Arrange
    mocker.patch.object(pr_state, "closing_issue", lambda pr_number: 40)

    # Act
    plain = await sdlc_review(pr_number=45)
    looped = await sdlc_review(pr_number=45, iterate=True)

    # Assert
    assert "head_mismatch_expected" not in plain
    assert not re.search(r"^Iterate push policy:", plain, re.MULTILINE)
    assert "head_mismatch_expected" in looped
    assert re.search(r"^Iterate push policy: \S+$", looped, re.MULTILINE)


@pytest.mark.asyncio
async def test_sdlc_review_should_give_an_iterate_round_its_own_directive(mocker):
    """Test the review's iterate directive points at its spans, not a missing section.

    Given:
        A PR review in iterate mode.
    When:
        sdlc_review is called.
    Then:
        Its directive should say the review's (iterate) spans apply and that
        a stop hands back to the iterate skill, and should not name an
        Iterate mode section, which the review skill does not have.
    """
    # Arrange
    mocker.patch.object(pr_state, "closing_issue", lambda pr_number: 40)

    # Act
    result = await sdlc_review(pr_number=45, iterate=True)

    # Assert
    directive = result[result.rindex("Iterate mode: on") :]
    assert "Its **(iterate)** spans apply" in directive
    assert "hand back to the `iterate` skill" in directive
    assert "**Iterate mode** section" not in directive


def _with_iterate_config(**section):
    """Write ``section`` as the user config's iterate section, after the server loaded."""
    Path(".sdlc").mkdir(exist_ok=True)
    Path(".sdlc/config.json").write_text(json.dumps({"iterate": section}) + "\n")


@pytest.mark.asyncio
async def test_sdlc_review_should_read_the_push_policy_from_the_config(mocker):
    """Test a round with no run state takes the config's push policy as it is now.

    Given:
        A `.sdlc/config.json` whose iterate.push is each-round, written
        after the server state was loaded, and no state file.
    When:
        sdlc_review is called with iterate=True.
    Then:
        Its directive should name each-round.
    """
    # Arrange
    _with_iterate_config(push="each-round")
    mocker.patch.object(pr_state, "closing_issue", lambda pr_number: 40)

    # Act
    result = await sdlc_review(pr_number=45, iterate=True)

    # Assert
    assert re.search(r"^Iterate push policy: each-round$", result, re.MULTILINE)


@pytest.mark.asyncio
async def test_sdlc_review_should_prefer_the_run_state_push_policy(mocker):
    """Test the push policy the user approved beats the config default.

    Given:
        A config whose iterate.push is never, and a run state for the PR's
        issue that approved each-round.
    When:
        sdlc_review is called with iterate=True.
    Then:
        Its directive should name each-round.
    """
    # Arrange
    _with_iterate_config(push="never")
    mocker.patch.object(pr_state, "closing_issue", lambda pr_number: 40)
    await sdlc_iterate_gate(40, approved_files=["src/**"], push="each-round")

    # Act
    result = await sdlc_review(pr_number=45, iterate=True)

    # Assert
    assert re.search(r"^Iterate push policy: each-round$", result, re.MULTILINE)


@pytest.mark.asyncio
async def test_sdlc_review_should_append_the_iterate_directive_in_paths_mode():
    """Test a paths-mode review in iterate mode carries the directive.

    Given:
        A paths-mode review.
    When:
        sdlc_review is called with iterate=True.
    Then:
        Its output should carry the `Iterate mode: on` directive and a push
        policy line.
    """
    # Act
    result = await sdlc_review(paths=["src/a.py"], iterate=True)

    # Assert
    assert _ITERATE_DIRECTIVE_LINE.search(result)
    assert re.search(r"^Iterate push policy: \S+$", result, re.MULTILINE)


@pytest.mark.asyncio
async def test_sdlc_review_should_append_the_iterate_directive_when_rereviewing(tmp_path):
    """Test a loop's re-review round carries the directive and iterate spans.

    Given:
        A paths-mode review 1 on disk.
    When:
        sdlc_review is called with verify=1 and iterate=True.
    Then:
        It should carry the directive, a push policy line and two reviewers
        per role.
    """
    # Arrange
    write_review_doc(tmp_path, ".sdlc/reviews/a", 1)

    # Act
    result = await sdlc_review(paths=["src/a.py"], verify=1, iterate=True)

    # Assert
    assert _ITERATE_DIRECTIVE_LINE.search(result)
    assert re.search(r"^Iterate push policy: \S+$", result, re.MULTILINE)
    assert "Reviewers per role: 2" in result


# ---------------------------------------------------------------------------
# The sdlc_iterate tools
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sdlc_iterate_should_return_the_skill_and_its_directives():
    """Test a fresh start hands the agent the loop and the run's parameters.

    Given:
        No iterate state for the issue.
    When:
        sdlc_iterate is called.
    Then:
        It should return the iterate skill with the target issue, the state
        path, the merged caps as JSON and two reviewers per role, and no
        resume lines.
    """
    # Act
    result = await sdlc_iterate(40)

    # Assert
    assert "# Iterate Skill" in result
    assert "Target issue: #40" in result
    assert "Iterate state: .sdlc/iterate/issue-#40/state.json" in result
    caps = re.search(r"^Iterate caps: (.*)$", result, re.MULTILINE).group(1)
    assert json.loads(caps) == guides.load_package_default()["iterate"]
    assert "Reviewers per role: 2" in result
    assert not re.search(r"^Resume:", result, re.MULTILINE)
    assert not STATE.exists()


@pytest.mark.asyncio
async def test_sdlc_iterate_should_refuse_to_start_over_an_existing_run():
    """Test a fresh start never overwrites a run that exists.

    Given:
        A recorded gate for the issue.
    When:
        sdlc_iterate is called without resume.
    Then:
        It should refuse, naming the status and the resume option.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])

    # Act
    result = await sdlc_iterate(40)

    # Assert
    assert "already exists" in result
    assert "status: running" in result
    assert "resume=True" in result


@pytest.mark.asyncio
async def test_sdlc_iterate_should_report_a_malformed_state_on_start():
    """Test a corrupt state file is reported rather than overwritten.

    Given:
        A state file that is not JSON.
    When:
        sdlc_iterate is called without resume.
    Then:
        It should say it cannot start and why.
    """
    # Arrange
    STATE.parent.mkdir(parents=True)
    STATE.write_text("{")

    # Act
    result = await sdlc_iterate(40)

    # Assert
    assert result.startswith("Cannot start an iterate run for #40")
    assert "Malformed" in result


@pytest.mark.asyncio
async def test_sdlc_iterate_should_resume_an_escalated_run():
    """Test --resume continues from the recorded step and runs the state again.

    Given:
        A run escalated by a stop condition with a detail.
    When:
        sdlc_iterate is called with resume=True.
    Then:
        It should name the resume step and the escalation, render the state,
        and save the run as running.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])
    await sdlc_iterate_record(
        40, event="escalate", reason="max-rounds", resume_step="remediate", detail="5 rounds"
    )

    # Act
    result = await sdlc_iterate(40, resume=True)

    # Assert
    assert "Resume: from remediate" in result
    assert "Escalation: max-rounds — 5 rounds" in result
    assert "Status: running" in result
    assert not re.search(r"^Frozen-input drift:", result, re.MULTILINE)
    assert load_state()["status"] == "running"


@pytest.mark.asyncio
async def test_sdlc_iterate_should_refresh_the_caps_on_resume(tmp_path):
    """Test a resume reads the config on disk now, not the one loaded at startup.

    Given:
        A run escalated by max-rounds, after which — with the server's
        config already loaded — a `.sdlc/config.json` raising max-rounds
        from its default to 9 is written.
    When:
        sdlc_iterate is called with resume=True.
    Then:
        It should name the changed cap, inject and render the state's caps,
        and save them in the state.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])
    await sdlc_iterate_record(40, event="escalate", reason="max-rounds", resume_step="remediate")
    old = guides.load_package_default()["iterate"]["max-rounds"]
    (tmp_path / ".sdlc").mkdir(exist_ok=True)
    (tmp_path / ".sdlc/config.json").write_text('{"iterate": {"max-rounds": 9}}\n')

    # Act
    result = await sdlc_iterate(40, resume=True)

    # Assert
    assert f"Caps changed at this resume: max-rounds {old} → 9" in result
    caps = re.search(r"^Iterate caps: (.*)$", result, re.MULTILINE).group(1)
    assert json.loads(caps)["max-rounds"] == 9
    assert re.search(r'^Caps: .*"max-rounds": 9', result, re.MULTILINE)
    assert load_state()["caps"]["max-rounds"] == 9


@pytest.mark.asyncio
async def test_sdlc_iterate_should_report_the_original_step_on_a_second_resume():
    """Test resuming twice in a row does not lose the escalation's step.

    Given:
        A run escalated at remediation-check abc123 and resumed once, with
        nothing recorded since.
    When:
        sdlc_iterate is called with resume=True again.
    Then:
        It should still name the original resume step and escalation.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])
    await sdlc_iterate_record(
        40, event="escalate", reason="scope", resume_step="remediation-check abc123"
    )
    await sdlc_iterate(40, resume=True)

    # Act
    result = await sdlc_iterate(40, resume=True)

    # Assert
    assert "Resume: from remediation-check abc123" in result
    assert "Escalation: scope" in result


@pytest.mark.asyncio
async def test_sdlc_iterate_should_report_that_there_is_nothing_to_resume():
    """Test --resume without a run says so.

    Given:
        No iterate state.
    When:
        sdlc_iterate is called with resume=True.
    Then:
        It should say it cannot resume.
    """
    # Act
    result = await sdlc_iterate(40, resume=True)

    # Assert
    assert result.startswith("Cannot resume the iterate run for #40")


@pytest.mark.asyncio
async def test_sdlc_iterate_should_refuse_to_resume_a_finished_run():
    """Test a finished run cannot be resumed through the tool.

    Given:
        A run that finished.
    When:
        sdlc_iterate is called with resume=True.
    Then:
        It should say there is nothing to resume.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])
    await sdlc_iterate_record(40, event="finish", condition="max-rounds")

    # Act
    result = await sdlc_iterate(40, resume=True)

    # Assert
    assert "nothing to resume" in result


@pytest.mark.asyncio
async def test_sdlc_iterate_gate_should_start_the_run_with_the_config_defaults():
    """Test the gate fills the budget and push policy from the config.

    Given:
        No state, and a gate call naming only the approved file set.
    When:
        sdlc_iterate_gate is called.
    Then:
        It should save a running state whose push policy, budget and caps
        come from the merged iterate config.
    """
    # Act
    result = await sdlc_iterate_gate(40, approved_files=["src/**", "tests/**"])

    # Assert
    section = guides.load_package_default()["iterate"]
    state = load_state()
    assert result.startswith("Gate recorded")
    assert state["approved_files"] == ["src/**", "tests/**"]
    assert state["push"] == section["push"]
    assert state["budget"]["wall-clock"] == section["budget"]["wall-clock"]
    assert state["caps"] == section


@pytest.mark.asyncio
async def test_sdlc_iterate_gate_should_refuse_an_uncapped_budget_without_a_yes():
    """Test the gate never starts an uncapped run on its own.

    Given:
        A gate call with wall_clock "none" and tokens 0.
    When:
        sdlc_iterate_gate is called without uncapped.
    Then:
        It should not record the gate and should leave no state.
    """
    # Act
    result = await sdlc_iterate_gate(40, approved_files=["src/**"], wall_clock="none", tokens=0)

    # Assert
    assert result.startswith("Gate not recorded")
    assert "explicit yes" in result
    assert not STATE.exists()


@pytest.mark.asyncio
async def test_sdlc_iterate_gate_should_start_an_uncapped_run_on_a_yes():
    """Test an explicit yes starts the uncapped run.

    Given:
        A gate call with neither cap and uncapped=True.
    When:
        sdlc_iterate_gate is called.
    Then:
        It should record the budget as uncapped.
    """
    # Act
    await sdlc_iterate_gate(
        40, approved_files=["src/**"], wall_clock="none", tokens=0, uncapped=True
    )

    # Assert
    assert load_state()["budget"] == {
        "wall-clock": None,
        "tokens": None,
        "uncapped": True,
        "token_counts": False,
        "transcripts": False,
        "control-round": False,
    }


@pytest.mark.asyncio
async def test_sdlc_iterate_gate_should_default_the_control_round_to_the_config():
    """Test the gate offers the control round as the config's default.

    Given:
        A `.sdlc/config.json` whose iterate.control-round is true.
    When:
        sdlc_iterate_gate is called without control_round.
    Then:
        It should record the control round as approved and say so.
    """
    # Arrange
    _with_iterate_config(**{"control-round": True})

    # Act
    result = await sdlc_iterate_gate(40, approved_files=["src/**"])

    # Assert
    assert load_state()["budget"]["control-round"] is True
    assert re.search(r"^Control round: approved, not due$", result, re.MULTILINE)


@pytest.mark.asyncio
async def test_sdlc_iterate_gate_should_record_the_users_control_round_answer():
    """Test the user's answer at the gate beats the config's default.

    Given:
        A `.sdlc/config.json` whose iterate.control-round is true.
    When:
        sdlc_iterate_gate is called with control_round=False.
    Then:
        It should record the control round as not approved and say so.
    """
    # Arrange
    _with_iterate_config(**{"control-round": True})

    # Act
    result = await sdlc_iterate_gate(40, approved_files=["src/**"], control_round=False)

    # Assert
    assert load_state()["budget"]["control-round"] is False
    assert re.search(r"^Control round: not approved$", result, re.MULTILINE)


@pytest.mark.asyncio
async def test_sdlc_iterate_gate_should_amend_the_control_round_at_a_resume():
    """Test a re-approval may change the control-round answer alone.

    Given:
        A gated run that declined the control round.
    When:
        sdlc_iterate_gate is called again with control_round=True only.
    Then:
        It should approve the control round and keep the approved file set.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])

    # Act
    await sdlc_iterate_gate(40, control_round=True)

    # Assert
    state = load_state()
    assert state["budget"]["control-round"] is True
    assert state["approved_files"] == ["src/**"]


@pytest.mark.asyncio
async def test_sdlc_iterate_gate_should_amend_an_existing_run():
    """Test a resume's re-approval amends the run instead of restarting it.

    Given:
        A recorded gate.
    When:
        sdlc_iterate_gate is called again with a new push policy.
    Then:
        It should keep the run's start and record an amend event.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"], push="never")
    started = load_state()["started_at"]

    # Act
    await sdlc_iterate_gate(40, approved_files=["src/**"], push="each-round")

    # Assert
    state = load_state()
    assert state["push"] == "each-round"
    assert state["started_at"] == started
    assert state["history"][-1]["event"] == "amend"


@pytest.mark.asyncio
async def test_sdlc_iterate_gate_should_need_the_file_set_for_a_new_run():
    """Test a new run cannot start without an approved file set.

    Given:
        No state, and a gate call without approved_files.
    When:
        sdlc_iterate_gate is called.
    Then:
        It should refuse as `missing-arguments` and leave no state.
    """
    # Act
    with pytest.raises(server.Refusal) as refused:
        await sdlc_iterate_gate(40)

    # Assert
    assert refused.value.code == "missing-arguments"
    assert "approved_files" in str(refused.value)
    assert not STATE.exists()


@pytest.mark.asyncio
async def test_sdlc_iterate_gate_should_amend_the_push_policy_alone():
    """Test a resume amends one field without restating the file set.

    Given:
        A recorded gate over src/** and tests/**.
    When:
        sdlc_iterate_gate is called with only a new push policy.
    Then:
        It should change the push policy and keep the file set.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**", "tests/**"])

    # Act
    result = await sdlc_iterate_gate(40, push="each-round")

    # Assert
    state = load_state()
    assert result.startswith("Gate recorded")
    assert state["push"] == "each-round"
    assert state["approved_files"] == ["src/**", "tests/**"]


@pytest.mark.asyncio
async def test_sdlc_iterate_gate_should_remove_a_cap_at_a_resume_only_on_a_yes():
    """Test removing the last cap at a resume needs the explicit yes again.

    Given:
        A recorded gate whose only cap is the default wall clock.
    When:
        sdlc_iterate_gate is called with wall_clock "none", first without
        uncapped and then with it.
    Then:
        The first call should be refused and leave the cap; the second should
        remove it and record the run as uncapped.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"], tokens=0)

    # Act
    refused = await sdlc_iterate_gate(40, wall_clock="none")
    kept = load_state()["budget"]["wall-clock"]
    accepted = await sdlc_iterate_gate(40, wall_clock="none", uncapped=True)

    # Assert
    assert refused.startswith("Gate not recorded")
    assert kept is not None
    assert accepted.startswith("Gate recorded")
    assert load_state()["budget"]["wall-clock"] is None
    assert load_state()["budget"]["uncapped"] is True


@pytest.mark.asyncio
async def test_sdlc_iterate_gate_should_treat_a_tokens_only_budget_without_counts_as_uncapped():
    """Test a token cap the agent cannot report against needs the explicit yes.

    Given:
        A gate call with no wall clock and a token cap.
    When:
        sdlc_iterate_gate is called without token counts, then with them.
    Then:
        The first should be refused; the second should record the cap and the
        counts.
    """
    # Act
    refused = await sdlc_iterate_gate(40, approved_files=["src/**"], wall_clock="none", tokens=500)
    accepted = await sdlc_iterate_gate(
        40, approved_files=["src/**"], wall_clock="none", tokens=500, token_counts=True
    )

    # Assert
    assert refused.startswith("Gate not recorded")
    assert "cannot be enforced" in refused
    assert accepted.startswith("Gate recorded")
    assert load_state()["budget"]["token_counts"] is True


@pytest.mark.asyncio
async def test_sdlc_iterate_gate_should_echo_a_directory_entry_as_a_glob(tmp_path):
    """Test the gate shows the approved set as it will be enforced.

    Given:
        A working directory with a src/ directory.
    When:
        sdlc_iterate_gate is called approving "src".
    Then:
        It should record and echo src/**, with the run's caps.
    """
    # Arrange
    (tmp_path / "src").mkdir()

    # Act
    result = await sdlc_iterate_gate(40, approved_files=["src"])

    # Assert
    assert "Approved file set: src/**" in result
    assert re.search(r"^Caps: \{", result, re.MULTILINE)


@pytest.mark.asyncio
async def test_sdlc_iterate_freeze_should_need_a_gated_run():
    """Test the judge cannot freeze before the gate.

    Given:
        No iterate state.
    When:
        sdlc_iterate_freeze is called.
    Then:
        It should say it did not freeze.
    """
    # Act
    result = await sdlc_iterate_freeze(40)

    # Assert
    assert result.startswith("Not frozen")


@pytest.mark.asyncio
async def test_sdlc_iterate_check_should_say_it_could_not_run_without_a_run():
    """Test a check that cannot run is reported as an escalation to make.

    Given:
        No iterate state.
    When:
        sdlc_iterate_check is called.
    Then:
        It should say the check could not run and to treat it as an escalation.
    """
    # Act
    result = await sdlc_iterate_check(40)

    # Assert
    assert result.startswith("Check could not run")
    assert "escalation" in result


@pytest.mark.asyncio
async def test_sdlc_iterate_round_should_reject_a_path_that_is_not_a_round():
    """Test only a review round document can be recorded.

    Given:
        A gated run.
    When:
        sdlc_iterate_round is called with a path not named review-<N>/round-<k>.md.
    Then:
        It should refuse as `not-a-round-document`.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])

    # Act
    with pytest.raises(server.Refusal) as refused:
        await sdlc_iterate_round(40, ".sdlc/reviews/issue-#40/notes.md")

    # Assert
    assert refused.value.code == "not-a-round-document"


@pytest.mark.asyncio
async def test_sdlc_iterate_round_should_continue_while_a_finding_gates(tmp_path):
    """Test a round with an open blocking finding continues the loop.

    Given:
        A gated run and a round-1 document with one blocking finding.
    When:
        sdlc_iterate_round is called with it and a token count.
    Then:
        It should answer continue with the next step (step 7), name the
        reported token count and the gating finding, and record the round
        and the tokens.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])
    path = write_round(tmp_path, round=1)

    # Act
    result = await sdlc_iterate_round(40, path, tokens_used=1_234)

    # Assert
    state = load_state()
    first, *rest = result.splitlines()
    assert first.startswith("continue — next: step 7: sdlc_implement(<PR>, iterate=True)")
    assert "sdlc_commit(iterate=True)" in first
    assert "sdlc_review(pr_number=<PR>, verify=<review #>, iterate=True)" in first
    assert rest == ["tokens: 1234 (reported)", "Gating: B1"]
    assert len(state["rounds"]) == 1
    assert state["tokens_used"] == 1_234


@pytest.mark.asyncio
async def test_sdlc_iterate_round_should_name_the_approved_control_round_after_round_1(tmp_path):
    """Test round 1's continue leads to the control round when the gate approved one.

    Given:
        A gate that approved the control round, and a round-1 document with
        a blocking finding.
    When:
        sdlc_iterate_round records round 1.
    Then:
        Its continue should name step 6's control round, with control=True,
        rather than step 7.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"], control_round=True)
    path = write_round(tmp_path, round=1)

    # Act
    result = await sdlc_iterate_round(40, path)

    # Assert
    first = result.splitlines()[0]
    assert first.startswith("continue — next: step 6: the approved control round")
    assert "control=True" in first


@pytest.mark.asyncio
async def test_sdlc_iterate_round_should_report_clean_when_nothing_gates(tmp_path):
    """Test a round with nothing open answers clean.

    Given:
        A gated run and a round document with no findings.
    When:
        sdlc_iterate_round is called.
    Then:
        It should answer clean, naming step 9 as the next step.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])

    # Act
    result = await sdlc_iterate_round(40, write_round(tmp_path, round=1, blocking=False))

    # Assert
    assert result.startswith("clean — next: step 9: finalize")
    assert len(result.splitlines()) == 1


@pytest.mark.asyncio
async def test_sdlc_iterate_round_should_escalate_when_a_stop_condition_fires(tmp_path):
    """Test a stop condition ends the run resumably at the remediation step.

    Given:
        A gated run whose max-rounds is 1, and a round-1 document with a
        blocking finding.
    When:
        sdlc_iterate_round is called.
    Then:
        It should answer stop: max-rounds, naming step 10 as the next step,
        and save the run escalated with resume step remediate.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])
    state = load_state()
    edit_state(caps=dict(state["caps"], **{"max-rounds": 1}))

    # Act
    result = await sdlc_iterate_round(40, write_round(tmp_path, round=1))

    # Assert
    state = load_state()
    assert result.startswith("stop: max-rounds")
    assert "— next: step 10:" in result.splitlines()[0]
    assert state["status"] == "escalated"
    assert state["escalation"]["reason"] == "max-rounds"
    assert state["escalation"]["resume_step"] == "remediate"


@pytest.mark.asyncio
async def test_sdlc_iterate_round_should_not_record_the_same_round_twice(tmp_path):
    """Test a retried round call changes nothing and repeats the verdict.

    Given:
        A gated run with round 1 recorded.
    When:
        sdlc_iterate_round is called again with the same document.
    Then:
        It should repeat continue on its first line, say the round was
        already recorded, and keep one round in the state.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])
    path = write_round(tmp_path, round=1)
    await sdlc_iterate_round(40, path)

    # Act
    result = await sdlc_iterate_round(40, path)

    # Assert
    assert result.splitlines()[0].startswith("continue — next: step 7")
    assert "already the last recorded round" in result
    assert len(load_state()["rounds"]) == 1


@pytest.mark.asyncio
async def test_sdlc_iterate_round_should_note_an_unenforced_token_cap(tmp_path):
    """Test a round says when the token cap has nothing to check against.

    Given:
        A run gated with the default wall clock and a token cap, without
        token counts.
    When:
        sdlc_iterate_round is called without tokens_used.
    Then:
        It should add a note that the token cap is not being enforced.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"], tokens=5_000)

    # Act
    result = await sdlc_iterate_round(40, write_round(tmp_path, round=1))

    # Assert
    assert "Note: The 5000-token cap is not being enforced" in result


_SESSION_ID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


def _transcript_append(*records, session=_SESSION_ID):
    """Append ``records`` to ``session``'s transcript under the fixture's CLAUDE_CONFIG_DIR."""
    projects = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "projects"
    path = projects / iterate.project_folder(Path.cwd().resolve()) / f"{session}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as handle:
        handle.writelines(json.dumps(record) + "\n" for record in records)
    return path


def _transcript_now():
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _gate_call():
    """Return the session's call to the run's gate, made now."""
    return {
        "type": "assistant",
        "timestamp": _transcript_now(),
        "message": {"content": [{"type": "tool_use", "name": "mcp__sdlc__sdlc_iterate_gate", "input": {"issue_number": 40}}]},
    }


def _spent(request, **usage):
    """Return one request's usage, made now."""
    return {"type": "assistant", "timestamp": _transcript_now(), "requestId": request, "message": {"usage": usage}}


@pytest.mark.asyncio
async def test_sdlc_iterate_gate_should_accept_a_tokens_only_budget_when_the_transcript_is_readable():
    """Test a token cap is enforceable without an explicit yes when the session's transcript is readable.

    Given:
        A session whose transcript exists under CLAUDE_CONFIG_DIR.
    When:
        sdlc_iterate_gate is called with a tokens-only budget and that
        session_id, without token counts or uncapped.
    Then:
        It should record the run with the session and transcripts, and
        render the cap as enforced from the transcripts.
    """
    # Arrange
    _transcript_append(_gate_call())

    # Act
    result = await sdlc_iterate_gate(
        40, approved_files=["src/**"], wall_clock="none", tokens=500, session_id=_SESSION_ID
    )

    # Assert
    state = load_state()
    assert result.startswith("Gate recorded")
    assert "tokens 500 (enforced from the session transcripts, weighted)" in result
    assert f"Sessions: {_SESSION_ID}" in result
    assert state["sessions"] == [_SESSION_ID]
    assert state["budget"]["transcripts"] is True
    assert state["budget"]["uncapped"] is False


@pytest.mark.asyncio
async def test_sdlc_iterate_gate_should_refuse_a_tokens_only_budget_without_a_readable_transcript():
    """Test a token cap still needs the explicit yes when no transcript can be read.

    Given:
        A session_id with no transcript under CLAUDE_CONFIG_DIR.
    When:
        sdlc_iterate_gate is called with a tokens-only budget and that session_id.
    Then:
        It should refuse, saying the cap cannot be enforced, and write no state.
    """
    # Act
    result = await sdlc_iterate_gate(
        40, approved_files=["src/**"], wall_clock="none", tokens=500, session_id=_SESSION_ID
    )

    # Assert
    assert result.startswith("Gate not recorded")
    assert "no readable session transcript" in result
    assert not STATE.exists()


@pytest.mark.asyncio
async def test_sdlc_iterate_gate_should_fall_back_to_the_servers_session_id(mocker):
    """Test the server's own CLAUDE_CODE_SESSION_ID is used when the agent passes none.

    Given:
        CLAUDE_CODE_SESSION_ID in the server's environment, with a transcript.
    When:
        sdlc_iterate_gate is called without session_id.
    Then:
        It should record that session and the transcript as readable.
    """
    # Arrange
    mocker.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": _SESSION_ID})
    _transcript_append(_gate_call())

    # Act
    await sdlc_iterate_gate(40, approved_files=["src/**"])

    # Assert
    state = load_state()
    assert state["sessions"] == [_SESSION_ID]
    assert state["budget"]["transcripts"] is True


@pytest.mark.asyncio
async def test_sdlc_iterate_gate_should_prefer_the_agents_session_id_to_the_servers(mocker):
    """Test the id the agent passes wins over the server's environment.

    Given:
        A server environment naming one session.
    When:
        sdlc_iterate_gate is called with another session_id.
    Then:
        It should record only the agent's session.
    """
    # Arrange
    mocker.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "server-session"})

    # Act
    await sdlc_iterate_gate(40, approved_files=["src/**"], session_id=_SESSION_ID)

    # Assert
    assert load_state()["sessions"] == [_SESSION_ID]


@pytest.mark.asyncio
async def test_sdlc_iterate_gate_should_add_a_new_session_at_an_amendment():
    """Test a gate call from a later session records it beside the first.

    Given:
        A run gated in one session.
    When:
        sdlc_iterate_gate is called again with only another session_id.
    Then:
        It should record both sessions, in order.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"], session_id="first")

    # Act
    result = await sdlc_iterate_gate(40, session_id="second")

    # Assert
    assert result.startswith("Gate recorded")
    assert load_state()["sessions"] == ["first", "second"]
    assert "Sessions: first, second" in result


@pytest.mark.asyncio
async def test_sdlc_iterate_should_add_the_resuming_session():
    """Test a resume records the session that resumed the run.

    Given:
        A run gated in one session and escalated.
    When:
        sdlc_iterate is called with resume=True and another session_id.
    Then:
        It should record both sessions and render them.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"], session_id="first")
    await sdlc_iterate_record(40, event="escalate", reason="max-rounds", resume_step="remediate")

    # Act
    result = await sdlc_iterate(40, resume=True, session_id="second")

    # Assert
    assert load_state()["sessions"] == ["first", "second"]
    assert "Sessions: first, second" in result


@pytest.mark.asyncio
async def test_sdlc_iterate_round_should_count_the_tokens_from_the_transcripts(tmp_path):
    """Test a round with no reported count is counted from the session transcripts.

    Given:
        A run gated with a token cap in a session whose transcript then
        records one request twice and a reviewer subagent's request.
    When:
        sdlc_iterate_round is called without tokens_used.
    Then:
        It should name the weighted transcript count on its tokens line,
        note nothing about the cap, and record the count by role.
    """
    # Arrange
    main = _transcript_append(_gate_call())
    await sdlc_iterate_gate(40, approved_files=["src/**"], tokens=1_000_000, session_id=_SESSION_ID)
    _transcript_append(_spent("r1", input_tokens=10, output_tokens=1), _spent("r1", input_tokens=10, output_tokens=2))
    reviewer = main.with_suffix("") / "subagents" / "agent-1.jsonl"
    reviewer.parent.mkdir(parents=True)
    reviewer.write_text(json.dumps(_spent("q1", cache_read_input_tokens=200)) + "\n")
    reviewer.with_suffix(".meta.json").write_text(json.dumps({"description": "general-purpose-1 phase 1"}))

    # Act
    result = await sdlc_iterate_round(40, write_round(tmp_path, round=1))

    # Assert
    state = load_state()
    assert result.splitlines()[1:] == ["tokens: 30 weighted (transcripts)", "Gating: B1"]
    assert "Note:" not in result
    assert (state["tokens_used"], state["tokens_source"]) == (30, "transcripts")
    assert state["rounds"][-1]["by_role"] == {"main": 20, "reviewers": 10, "other": 0}


@pytest.mark.asyncio
async def test_sdlc_iterate_round_should_stop_on_the_token_cap_from_the_transcripts(tmp_path):
    """Test the budget stop trips on a transcript count.

    Given:
        A tokens-only budget of 1,000 gated in a session whose transcript
        then records 300 output tokens (1,500 weighted), and a gating finding.
    When:
        sdlc_iterate_round is called without tokens_used.
    Then:
        It should stop on budget, naming the weighted transcript count, and
        escalate the run.
    """
    # Arrange
    _transcript_append(_gate_call())
    await sdlc_iterate_gate(40, approved_files=["src/**"], wall_clock="none", tokens=1_000, session_id=_SESSION_ID)
    _transcript_append(_spent("r1", output_tokens=300))

    # Act
    result = await sdlc_iterate_round(40, write_round(tmp_path, round=1))

    # Assert
    assert result.startswith("stop: budget")
    assert "tokens 1500 weighted (transcripts) reached the 1000 budget" in result
    assert load_state()["status"] == "escalated"


@pytest.mark.asyncio
async def test_sdlc_iterate_round_should_note_why_a_transcript_count_was_unavailable(tmp_path):
    """Test a count that cannot be made is reported, never recorded as zero.

    Given:
        A run gated with a token cap in a session that has no transcript.
    When:
        sdlc_iterate_round is called without tokens_used.
    Then:
        It should note the cap is not enforced this round and why, print no
        tokens line, and record no count.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"], tokens=5_000, session_id=_SESSION_ID)

    # Act
    result = await sdlc_iterate_round(40, write_round(tmp_path, round=1))

    # Assert
    assert "Note: The 5000-token cap is not being enforced this round" in result
    assert f"(no transcript of session {_SESSION_ID}" in result
    assert "tokens:" not in result
    assert load_state()["tokens_used"] is None


@pytest.mark.asyncio
async def test_sdlc_iterate_round_should_stop_when_a_tokens_only_runs_transcript_is_lost(tmp_path):
    """Test a run capped only by its transcripts escalates when they are lost.

    Given:
        A tokens-only budget gated without uncapped because the session's
        transcript was readable, and the transcript then removed.
    When:
        sdlc_iterate_round is called without tokens_used.
    Then:
        It should stop on budget naming why the count is unavailable, and
        escalate the run.
    """
    # Arrange
    transcript = _transcript_append(_gate_call())
    await sdlc_iterate_gate(40, approved_files=["src/**"], wall_clock="none", tokens=1_000, session_id=_SESSION_ID)
    transcript.unlink()

    # Act
    result = await sdlc_iterate_round(40, write_round(tmp_path, round=1))

    # Assert
    assert result.startswith("stop: budget")
    assert f"token count unavailable: no transcript of session {_SESSION_ID}" in result
    assert load_state()["status"] == "escalated"


@pytest.mark.asyncio
async def test_sdlc_iterate_round_should_continue_on_a_lost_transcript_with_a_wall_clock(tmp_path):
    """Test a lost transcript only notes when the wall clock still caps the run.

    Given:
        A budget of a wall clock and tokens gated in a session whose
        transcript is then removed, and a gating finding.
    When:
        sdlc_iterate_round is called without tokens_used.
    Then:
        It should continue, noting that the token cap is not enforced and
        why.
    """
    # Arrange
    transcript = _transcript_append(_gate_call())
    await sdlc_iterate_gate(40, approved_files=["src/**"], wall_clock="2h", tokens=1_000, session_id=_SESSION_ID)
    transcript.unlink()

    # Act
    result = await sdlc_iterate_round(40, write_round(tmp_path, round=1))

    # Assert
    assert result.startswith("continue")
    assert "Note: The 1000-token cap is not being enforced this round: " in result
    assert f"(no transcript of session {_SESSION_ID}" in result


@pytest.mark.asyncio
async def test_sdlc_iterate_gate_should_name_the_session_whose_transcript_is_gone(tmp_path):
    """Test an amendment refused for an unreadable transcript says whose.

    Given:
        A tokens-only run gated in a session whose transcript is then
        removed.
    When:
        sdlc_iterate_gate is called again changing only push.
    Then:
        It should refuse the amendment, naming that session.
    """
    # Arrange
    transcript = _transcript_append(_gate_call())
    await sdlc_iterate_gate(40, approved_files=["src/**"], wall_clock="none", tokens=1_000, session_id=_SESSION_ID)
    transcript.unlink()

    # Act
    result = await sdlc_iterate_gate(40, push="each-round", session_id=_SESSION_ID)

    # Assert
    assert result.startswith("Gate not recorded")
    assert f"missing or unreadable: session {_SESSION_ID}" in result


@pytest.mark.asyncio
@pytest.mark.parametrize("session_id", ["*", "a?", "[0-9]*", "../x"])
async def test_sdlc_iterate_gate_should_refuse_a_session_id_that_is_not_one(session_id):
    """Test an id that could match other sessions never enters the state.

    Given:
        A session_id holding a glob metacharacter or a path.
    When:
        sdlc_iterate_gate is called with it for a new run.
    Then:
        It should refuse the gate and write no state.
    """
    # Act
    result = await sdlc_iterate_gate(40, approved_files=["src/**"], session_id=session_id)

    # Assert
    assert result.startswith("Gate not recorded")
    assert "is not a Claude Code session id" in result
    assert not iterate.state_path(40).exists()


@pytest.mark.asyncio
async def test_sdlc_iterate_should_name_a_resumes_session_from_the_servers_environment(mocker):
    """Test a resume with no session_id says which session it assumed.

    Given:
        A run gated and escalated in the session the server's environment
        names.
    When:
        sdlc_iterate is called with resume=True and no session_id.
    Then:
        It should print the session it took from the environment and how
        to record another, and record no second session.
    """
    # Arrange
    mocker.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": _SESSION_ID})
    await sdlc_iterate_gate(40, approved_files=["src/**"])
    await sdlc_iterate_record(40, event="escalate", reason="max-rounds", resume_step="remediate")

    # Act
    result = await sdlc_iterate(40, resume=True)

    # Assert
    assert f"Session: {_SESSION_ID}, from the server's environment (no session_id passed)" in result
    assert "sdlc_iterate_gate(40, session_id=…)" in result
    assert load_state()["sessions"] == [_SESSION_ID]


@pytest.mark.asyncio
async def test_sdlc_iterate_should_not_name_the_session_when_one_is_passed(mocker):
    """Test the assumed-session line is only for a resume without an id.

    Given:
        A run gated and escalated, and a server environment naming a
        session.
    When:
        sdlc_iterate is called with resume=True and a session_id.
    Then:
        It should print no assumed-session line.
    """
    # Arrange
    mocker.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": _SESSION_ID})
    await sdlc_iterate_gate(40, approved_files=["src/**"])
    await sdlc_iterate_record(40, event="escalate", reason="max-rounds", resume_step="remediate")

    # Act
    result = await sdlc_iterate(40, resume=True, session_id="second")

    # Assert
    assert "from the server's environment" not in result


@pytest.mark.asyncio
async def test_sdlc_iterate_round_should_not_note_an_unavailable_count_without_a_token_cap(tmp_path):
    """Test a run with no token cap is not told about a count it does not need.

    Given:
        A run gated with no token cap in a session that has no transcript.
    When:
        sdlc_iterate_round is called without tokens_used.
    Then:
        It should print no note.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"], tokens=0, session_id=_SESSION_ID)

    # Act
    result = await sdlc_iterate_round(40, write_round(tmp_path, round=1))

    # Assert
    assert "Note:" not in result


@pytest.mark.asyncio
async def test_sdlc_iterate_round_should_report_a_missing_run(tmp_path):
    """Test a round cannot be recorded without a run.

    Given:
        No iterate state and a round document.
    When:
        sdlc_iterate_round is called.
    Then:
        It should say the round was not recorded.
    """
    # Act
    result = await sdlc_iterate_round(40, write_round(tmp_path, round=1))

    # Assert
    assert result.startswith("Round not recorded")


@pytest.mark.asyncio
async def test_sdlc_iterate_record_should_count_stage_attempts():
    """Test the per-stage attempt cap is enforced through the record tool.

    Given:
        A gated run with the default max-stage-attempts.
    When:
        The test stage is recorded failing max-stage-attempts times.
    Then:
        It should answer retry until the last, which escalates.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])
    cap = load_state()["caps"]["max-stage-attempts"]

    # Act
    outcomes = [
        await sdlc_iterate_record(40, event="stage", stage="test", passed=False)
        for _ in range(cap)
    ]

    # Assert
    assert outcomes == ["retry"] * (cap - 1) + ["escalate"]
    assert load_state()["escalation"]["reason"] == "stage-attempts"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"event": "stage", "stage": "test"}, "A stage event needs stage and passed."),
        ({"event": "escalate", "reason": "x"}, "An escalate event needs reason and resume_step."),
        ({"event": "finish"}, "A finish event needs condition."),
    ],
)
async def test_sdlc_iterate_record_should_name_a_missing_argument(kwargs, message):
    """Test an event missing its arguments is refused without changing state.

    Given:
        A gated run.
    When:
        sdlc_iterate_record is called with an event lacking a required argument.
    Then:
        It should name what is missing and leave the run running.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])

    # Act
    with pytest.raises(server.Refusal) as refused:
        await sdlc_iterate_record(40, **kwargs)

    # Assert
    assert refused.value.code == "missing-arguments"
    assert refused.value.subject == message
    assert load_state()["status"] == "running"


def test_sdlc_iterate_record_should_document_every_event_in_its_description():
    """Test the published description names every event the tool accepts.

    Given:
        The event Literal of sdlc_iterate_record's signature.
    When:
        The tool's description is read.
    Then:
        It should name every value of the Literal.
    """
    # Arrange
    events = typing.get_args(inspect.signature(sdlc_iterate_record).parameters["event"].annotation)
    doc = inspect.getdoc(sdlc_iterate_record)

    # Act
    missing = [event for event in events if f"`{event}`" not in doc]

    # Assert
    assert len(events) == 8
    assert missing == []


@pytest.mark.asyncio
async def test_sdlc_iterate_record_should_record_an_escalation():
    """Test the skill can escalate a condition it detected itself.

    Given:
        A gated run.
    When:
        An escalate event is recorded with a reason and resume step.
    Then:
        It should answer escalated and save the escalation.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])

    # Act
    result = await sdlc_iterate_record(
        40, event="escalate", reason="no remediation", resume_step="remediate", detail="B3"
    )

    # Assert
    assert result == "escalated"
    assert load_state()["escalation"]["detail"] == "B3"


@pytest.mark.asyncio
@pytest.mark.parametrize("setup", ["no-round", "continue", "escalated"])
async def test_sdlc_iterate_record_should_refuse_a_confirmation_no_round_asked_for(
    tmp_path, setup
):
    """Test a mistimed confirm event cannot end the run clean.

    Given:
        A gated run with no round, one whose last round's verdict is
        continue, or one escalated after such a round.
    When:
        A confirm event is recorded with no answers.
    Then:
        It should answer `Event not recorded:` and write nothing.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])
    if setup != "no-round":
        await sdlc_iterate_round(40, write_round(tmp_path, round=1))
    if setup == "escalated":
        await sdlc_iterate_record(40, event="escalate", reason="scope", resume_step="remediate")
    before = STATE.read_text()

    # Act
    result = await sdlc_iterate_record(40, event="confirm")

    # Assert
    assert result.startswith("Event not recorded:")
    assert STATE.read_text() == before


@pytest.mark.asyncio
async def test_sdlc_iterate_record_should_finish_on_the_condition_given():
    """Test a finish event records the condition the summary names.

    Given:
        A gated run.
    When:
        A finish event is recorded with condition max-rounds, as when the
        user ends a stopped run where it stands.
    Then:
        It should answer finished and save the run finished on max-rounds.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])

    # Act
    result = await sdlc_iterate_record(40, event="finish", condition="max-rounds")

    # Assert
    assert result.startswith("finished")
    assert load_state()["ended"]["condition"] == "max-rounds"


@pytest.mark.asyncio
async def test_sdlc_iterate_record_should_refuse_a_clean_finish_before_any_round():
    """Test a run cannot finish clean without a recorded round.

    Given:
        A gated run with no round recorded.
    When:
        A finish event is recorded with condition clean.
    Then:
        It should refuse and leave the run running.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])

    # Act
    result = await sdlc_iterate_record(40, event="finish", condition="clean")

    # Assert
    assert result.startswith("Event not recorded")
    assert load_state()["status"] == "running"


@pytest.mark.asyncio
async def test_sdlc_iterate_record_should_report_a_missing_run():
    """Test an event cannot be recorded without a run.

    Given:
        No iterate state.
    When:
        sdlc_iterate_record is called.
    Then:
        It should say the event was not recorded.
    """
    # Act
    result = await sdlc_iterate_record(40, event="finish", condition="clean")

    # Assert
    assert result.startswith("Event not recorded")


# ---------------------------------------------------------------------------
# The sdlc_iterate tools read the config as it is now and hold the judge
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sdlc_iterate_gate_should_record_a_cap_written_after_the_server_loaded():
    """Test a new run takes the caps of the config on disk, not the startup snapshot.

    Given:
        A `.sdlc/config.json` setting max-rounds to 9, written after the
        server state was loaded.
    When:
        sdlc_iterate_gate starts a new run.
    Then:
        The run's caps should carry max-rounds 9.
    """
    # Arrange
    _with_iterate_config(**{"max-rounds": 9})

    # Act
    result = await sdlc_iterate_gate(40, approved_files=["src/**"])

    # Assert
    assert result.startswith("Gate recorded")
    assert load_state()["caps"]["max-rounds"] == 9


@pytest.mark.asyncio
async def test_sdlc_iterate_should_advertise_a_cap_written_after_the_server_loaded():
    """Test a fresh start shows the caps of the config on disk.

    Given:
        A `.sdlc/config.json` setting max-rounds to 9, written after the
        server state was loaded.
    When:
        sdlc_iterate is called.
    Then:
        Its `Iterate caps:` line should carry max-rounds 9.
    """
    # Arrange
    _with_iterate_config(**{"max-rounds": 9})

    # Act
    result = await sdlc_iterate(40)

    # Assert
    caps = re.search(r"^Iterate caps: (.*)$", result, re.MULTILINE).group(1)
    assert json.loads(caps)["max-rounds"] == 9


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["start", "gate"])
async def test_sdlc_iterate_should_refuse_to_start_on_a_malformed_config(entry):
    """Test a malformed config makes the fresh start and the gate refuse.

    Given:
        A `.sdlc/config.json` that is not JSON.
    When:
        sdlc_iterate or sdlc_iterate_gate starts a new run.
    Then:
        It should refuse, saying the run cannot start or the gate was not
        recorded, and write no state.
    """
    # Arrange
    Path(".sdlc").mkdir(exist_ok=True)
    Path(".sdlc/config.json").write_text("{not json\n")

    # Act
    if entry == "start":
        result = await sdlc_iterate(40)
    else:
        result = await sdlc_iterate_gate(40, approved_files=["src/**"])

    # Assert
    prefix = "Cannot start an iterate run for #40:" if entry == "start" else "Gate not recorded:"
    assert result.startswith(prefix)
    assert not STATE.exists()


@pytest.mark.asyncio
async def test_sdlc_iterate_round_should_refuse_a_second_round_before_the_freeze(tmp_path):
    """Test no round after the first is recorded while the judge is not frozen.

    Given:
        A gated run with round 1 recorded and no manifest.
    When:
        sdlc_iterate_round is called for round 2.
    Then:
        It should refuse as `not-frozen`, naming sdlc_iterate_freeze, and
        record nothing.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])
    await sdlc_iterate_round(40, write_round(tmp_path, round=1))
    before = STATE.read_text()

    # Act
    with pytest.raises(server.Refusal) as refused:
        await sdlc_iterate_round(40, write_round(tmp_path, round=2))

    # Assert
    assert refused.value.code == "not-frozen"
    assert "sdlc_iterate_freeze" in str(refused.value)
    assert STATE.read_text() == before


@pytest.mark.asyncio
async def test_sdlc_review_should_carry_no_confirmation_answers_without_a_confirmation(tmp_path, mocker):
    """Test an iterate round with no answered confirmation carries no answers line.

    Given:
        A gated run with round 1 recorded and no confirmation.
    When:
        sdlc_review is called with verify=1 and iterate=True for the PR.
    Then:
        It should carry no `Confirmation answers:` line.
    """
    # Arrange
    mocker.patch.object(pr_state, "closing_issue", lambda pr_number: 40)
    await sdlc_iterate_gate(40, approved_files=["src/**"])
    await sdlc_iterate_round(40, write_round(tmp_path, round=1))

    # Act
    result = await sdlc_review(pr_number=45, verify=1, iterate=True)

    # Assert
    assert not re.search(r"^Confirmation answers:", result, re.MULTILINE)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("deferral", "confirmed", "declined", "expected"),
    [
        (True, ["B1"], ["B3"], "Confirmation answers: confirmed `B1`; declined `B3`; deferrals: `B1`"),
        (True, [], ["B1", "B3"], "Confirmation answers: confirmed none; declined `B1`, `B3`; deferrals: `B1`"),
        (False, ["B3"], [], "Confirmation answers: confirmed `B3`; declined none"),
    ],
    ids=["confirmed-deferral", "declined-deferral", "no-deferral"],
)
async def test_sdlc_review_consolidate_should_name_the_answered_deferrals(
    tmp_path, mocker, deferral, confirmed, declined, expected
):
    """Test the consolidator is told which answered ids were deferrals.

    Given:
        A gated run whose round 1 held pending removal B3 beside deferral B1,
        or B3 alone, and whose batched confirmation answered every id.
    When:
        The next iterate re-review is consolidated.
    Then:
        The consolidate return's Confirmation answers line should end with a
        deferrals clause naming B1 exactly when B1 was a deferral and was
        answered.
    """
    # Arrange
    mocker.patch.object(pr_state, "closing_issue", lambda pr_number: 40)
    await sdlc_iterate_gate(40, approved_files=["src/**"])
    await sdlc_iterate_round(40, write_round(tmp_path, round=1, deferral=deferral, pending=[("B3", "close")]))
    await sdlc_iterate_freeze(40)
    await sdlc_iterate_record(40, event="confirm", confirmed=confirmed, declined=declined)

    token = _round_token(await sdlc_review(pr_number=45, verify=1, iterate=True))
    await sdlc_review_register(token, [{"role": "general-purpose", "reviewer": "general-purpose-1"}])

    # Act
    result = await sdlc_review_consolidate(token)

    # Assert
    assert expected in result.splitlines()


# ---------------------------------------------------------------------------
# sdlc_review_facets
# ---------------------------------------------------------------------------


_FACETS_HEAD = "0123456789abcdef0123456789abcdef01234567"


def _facets_graph(tmp_path, commit=_FACETS_HEAD, nodes=None):
    path = tmp_path / ".understand-anything/knowledge-graph.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    if nodes is None:
        nodes = [
            {"id": "file:src/app.py", "type": "file", "filePath": "src/app.py"},
            {"id": "function:src/app.py:run", "type": "function", "filePath": "src/app.py", "lineRange": [1, 9]},
        ]
    path.write_text(json.dumps({"project": {"gitCommitHash": commit}, "nodes": nodes}))


def _facets_metadata(tmp_path, head=_FACETS_HEAD):
    path = tmp_path / ".sdlc/reviews/issue-#43/review-1/round-1.meta.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"mode": "pr", "round": 1, "head": head}))
    return path


_FACETS_FINDINGS = [
    {"id": "B1", "reference": "`src/app.py:4`"},
    {"id": "A1", "reference": "issue acceptance criterion #2"},
]


@pytest.mark.asyncio
@pytest.mark.parametrize("findings", [[{"reference": "`a.py`"}], ["B1"], [{"id": "  "}]])
async def test_sdlc_review_facets_should_refuse_malformed_findings(findings):
    """Test a finding without an id is refused.

    Given:
        A finding with no id, a bare string, or a blank id.
    When:
        sdlc_review_facets is called.
    Then:
        It should refuse, naming the expected shape.
    """
    # Act
    with pytest.raises(server.Refusal) as refused:
        await sdlc_review_facets(findings)

    # Assert
    assert refused.value.code == "invalid-findings"


@pytest.mark.asyncio
async def test_sdlc_review_facets_should_resolve_subsystems_with_no_graph(tmp_path):
    """Test everything works with no knowledge graph at all.

    Given:
        No graph, no user config, and a finding in a file and one at an
        issue-level reference.
    When:
        sdlc_review_facets is called with the round's metadata.
    Then:
        It should report the graph absent, give the file's top-level
        directory, report the issue-level finding unresolved, write no
        anchor, and record the absent status in the metadata.
    """
    # Arrange
    metadata = _facets_metadata(tmp_path)

    # Act
    result = await sdlc_review_facets(_FACETS_FINDINGS, str(metadata))

    # Assert
    assert result.splitlines() == [
        "Graph: absent (no .understand-anything/knowledge-graph.json) — treated as absent, no anchor is written",
        "B1: subsystem: src",
        "A1: subsystem: unresolved (the reference names no file)",
        "Unresolved: A1",
    ]
    meta = json.loads(metadata.read_text())
    assert meta["graph"] == {
        "status": "absent", "commit": None, "reason": "no .understand-anything/knowledge-graph.json"
    }
    assert meta["head"] == _FACETS_HEAD


@pytest.mark.asyncio
async def test_sdlc_review_facets_should_record_the_graph_status_for_an_empty_list(tmp_path):
    """Test a round with no finding needing facets still records its graph status.

    Given:
        No graph and the round's metadata.
    When:
        sdlc_review_facets is called with an empty list.
    Then:
        It should report the graph absent and nothing unresolved, and record
        the absent status in the metadata.
    """
    # Arrange
    metadata = _facets_metadata(tmp_path)

    # Act
    result = await sdlc_review_facets([], str(metadata))

    # Assert
    assert result.splitlines()[1:] == ["Unresolved: none"]
    assert json.loads(metadata.read_text())["graph"]["status"] == "absent"


@pytest.mark.asyncio
async def test_sdlc_review_facets_should_read_the_user_subsystems_map(tmp_path):
    """Test the subsystem comes from the live user config's glob map.

    Given:
        A user .sdlc/config.json mapping src/** to `core`.
    When:
        sdlc_review_facets is called for a finding in src/app.py.
    Then:
        It should resolve the finding to `core` and report nothing unresolved.
    """
    # Arrange
    (tmp_path / ".sdlc").mkdir()
    (tmp_path / ".sdlc/config.json").write_text(json.dumps({"subsystems": {"src/**": "core"}}))

    # Act
    result = await sdlc_review_facets([{"id": "B1", "reference": "`src/app.py:4`"}])

    # Assert
    assert result.splitlines()[1:] == ["B1: subsystem: core", "Unresolved: none"]


@pytest.mark.asyncio
async def test_sdlc_review_facets_should_refuse_on_a_malformed_config(tmp_path):
    """Test a config the server cannot load refuses rather than guessing.

    Given:
        A user config whose subsystems map uses the reserved name `unresolved`.
    When:
        sdlc_review_facets is called.
    Then:
        It should return a refusal naming the reserved name.
    """
    # Arrange
    (tmp_path / ".sdlc").mkdir()
    (tmp_path / ".sdlc/config.json").write_text(json.dumps({"subsystems": {"src/**": "unresolved"}}))

    # Act
    result = await sdlc_review_facets([{"id": "B1", "reference": "`src/app.py:4`"}])

    # Assert
    assert result.startswith("Facets not resolved: ")
    assert "'unresolved'" in result


@pytest.mark.asyncio
async def test_sdlc_review_facets_should_anchor_findings_when_the_graph_matches_head(tmp_path):
    """Test a compatible graph at the round's HEAD writes anchors.

    Given:
        A graph at the metadata's head, with a function node covering line 4.
    When:
        sdlc_review_facets is called.
    Then:
        It should report the graph current, anchor B1 to the function at the
        abbreviated commit, anchor nothing for the issue-level finding, and
        record the current status.
    """
    # Arrange
    _facets_graph(tmp_path)
    metadata = _facets_metadata(tmp_path)

    # Act
    result = await sdlc_review_facets(_FACETS_FINDINGS, str(metadata))

    # Assert
    assert result.splitlines()[:3] == [
        "Graph: current at 0123456 — anchors are written",
        "B1: subsystem: src; anchor: `function:src/app.py:run` @ `0123456`",
        "A1: subsystem: unresolved (the reference names no file)",
    ]
    assert json.loads(metadata.read_text())["graph"]["status"] == "current"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("graph", "status"),
    [
        ({"commit": "fedcba9876543210fedcba9876543210fedcba98"}, "stale"),
        ({"nodes": [{"filePath": "src/app.py"}]}, "incompatible"),
    ],
)
async def test_sdlc_review_facets_should_write_no_anchor_for_a_stale_or_incompatible_graph(
    tmp_path, graph, status
):
    """Test a stale or incompatible graph is treated as absent and its status recorded.

    Given:
        A graph at another commit, or one with no node carrying an id and type.
    When:
        sdlc_review_facets is called with the round's metadata.
    Then:
        It should write no anchor and record which of the two the graph was.
    """
    # Arrange
    _facets_graph(tmp_path, **graph)
    metadata = _facets_metadata(tmp_path)

    # Act
    result = await sdlc_review_facets(_FACETS_FINDINGS, str(metadata))

    # Assert
    assert result.startswith(f"Graph: {status} (")
    assert "anchor:" not in result
    assert json.loads(metadata.read_text())["graph"]["status"] == status


@pytest.mark.asyncio
async def test_sdlc_review_facets_should_note_metadata_it_cannot_read(tmp_path):
    """Test a missing metadata file is noted, not fatal, and the graph is then stale.

    Given:
        A graph and a metadata path that does not exist, outside any repository.
    When:
        sdlc_review_facets is called.
    Then:
        It should still resolve the subsystems, treat the graph as stale
        (no HEAD is known), and note the status was not recorded.
    """
    # Arrange
    _facets_graph(tmp_path)
    missing = tmp_path / "nowhere.meta.json"

    # Act
    result = await sdlc_review_facets(_FACETS_FINDINGS, str(missing))

    # Assert
    assert result.startswith("Graph: stale (the round's HEAD is unknown)")
    assert "B1: subsystem: src" in result
    assert result.endswith(f"Note: the graph status was not recorded: no readable metadata at {missing}")
    assert not missing.exists()


@pytest.mark.asyncio
async def test_sdlc_iterate_record_should_refuse_a_graph_refresh_that_is_not_due():
    """Test graph-refreshed is refused when no restore asked for a refresh.

    Given:
        A gated run with no graph config, so nothing was suppressed.
    When:
        sdlc_iterate_record is called with graph-refreshed.
    Then:
        It should refuse, saying no refresh is due.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])

    # Act
    result = await sdlc_iterate_record(40, event="graph-refreshed")

    # Assert
    assert result == "Event not recorded: no knowledge-graph refresh is due."


# --- Phased review disclosure, the round token, refusals and the listing (#53) ---


def _round_token(result):
    """The `Round token:` value a dispatch return carries."""
    return re.search(r"^Round token: ([0-9a-f]{16})$", result, re.M).group(1)


def _record_of(token):
    return json.loads(next(Path(".sdlc/reviews").glob(f"*/review-*/dispatch/{token}/round.json")).read_text())


async def _dispatched(paths=("src/sdlc/server.py",), **kwargs):
    """Dispatch a paths-mode round and return its token."""
    return _round_token(await sdlc_review(paths=list(paths), **kwargs))


async def _registered(token, role="general-purpose"):
    return await sdlc_review_register(token, [{"role": role, "reviewer": f"{role}-1"}])


async def _write_round(tmp_path, *, sealed, paths=("src/sdlc/server.py",)):
    """Run a paths-mode round through all three phases and write its document.

    ``sealed`` writes the round token on the header's `**Round token:**`
    line, as the template asks; without it the round is phased but unsealed.
    """
    token = await _dispatched(paths)
    await _registered(token)
    await sdlc_review_consolidate(token)
    await sdlc_review_finalize(token)
    document = Path(_record_of(token)["document"])
    write_review_doc(tmp_path, document.parent.parent.as_posix(), 1)
    if sealed:
        text = document.read_text()
        document.write_text(text.replace("\n", f"\n\n**Round token:** `{token}`\n", 1))
    return document, token


class TestRefusal:
    def test___init___should_render_a_stable_first_line(self):
        """Test a refusal's text leads with its code and subject.

        Given:
            A code, subject, governing instruction and next call.
        When:
            A Refusal is constructed.
        Then:
            It should be a ValueError whose text is the `Refused (<code>):`
            line, the governing instruction, the next call and the retry
            line, in that order.
        """
        # Act
        refusal = server.Refusal("unknown-token", "round token 'x'", "Tokens are minted.", "call sdlc_review")

        # Assert
        assert isinstance(refusal, ValueError)
        assert str(refusal) == refusal.render()
        assert str(refusal).splitlines() == [
            "Refused (unknown-token): round token 'x'",
            "Tokens are minted.",
            "Next: call sdlc_review",
            "Correct the call and retry once; a second refusal is reported, not retried.",
        ]

    def test___init___should_accept_not_a_control_round_as_an_escalating_code(self):
        """Test the not-a-control-round refusal escalates rather than retries.

        Given:
            The refusal codes.
        When:
            A not-a-control-round refusal is built.
        Then:
            Its code should be known and in ESCALATES.
        """
        # Act
        refusal = server.Refusal("not-a-control-round", "x", "y", "z")

        # Assert
        assert refusal.code in server.Refusal.CODES
        assert refusal.code in server.Refusal.ESCALATES

    def test___init___should_accept_invalid_prose_as_a_retried_argument_code(self):
        """Test invalid-prose is an argument code the loop corrects and retries, not an escalation.

        Given:
            The refusal codes.
        When:
            An invalid-prose refusal is built.
        Then:
            Its code should be known and not in ESCALATES.
        """
        # Act
        refusal = server.Refusal("invalid-prose", "x", "y", "z")

        # Assert
        assert refusal.code in server.Refusal.CODES
        assert refusal.code not in server.Refusal.ESCALATES

    @settings(max_examples=60)
    @given(st.text(min_size=0, max_size=4_000), st.text(min_size=1, max_size=200).filter(lambda s: "\n" not in s))
    def test_render_should_stay_within_the_limit(self, governs, subject):
        """Test a refusal never exceeds its character limit.

        Given:
            Any governing instruction up to 4,000 characters and any one-line
            subject.
        When:
            The refusal is rendered.
        Then:
            It should be at most 1,500 characters, keep its first line, and
            end with the retry instruction.
        """
        # Act
        text = server.Refusal("invalid-arguments", subject, governs, "call it again").render()

        # Assert
        assert len(text) <= server.Refusal.LIMIT == 1_500
        assert text.startswith(f"Refused (invalid-arguments): {subject}\n")
        assert text.endswith("Correct the call and retry once; a second refusal is reported, not retried.")


    @settings(max_examples=60)
    @given(
        st.text(st.characters(blacklist_categories=("Cc", "Cs", "Zl", "Zp")), min_size=1_500, max_size=6_000),
        st.text(max_size=2_000),
    )
    def test_render_should_keep_the_next_call_whatever_the_subject(self, subject, governs):
        """Test a long subject cannot push the next call out of a refusal.

        Given:
            A subject alone longer than the limit, and any governing text.
        When:
            The refusal is rendered.
        Then:
            It should start with its code, end with the whole `Next:` line
            and the retry instruction, and fit the limit, the subject cut
            with an ellipsis.
        """
        # Act
        text = server.Refusal("invalid-reviewers", subject, governs, "sdlc_review_register(t, reviewers=[…])").render()

        # Assert
        assert len(text) <= server.Refusal.LIMIT
        assert text.startswith("Refused (invalid-reviewers): ")
        assert text.endswith(
            "\nNext: sdlc_review_register(t, reviewers=[…])\n"
            "Correct the call and retry once; a second refusal is reported, not retried."
        )
        assert "…" in text.split("\n", 1)[0]

    def test___init___should_reject_a_code_outside_codes(self):
        """Test a refusal cannot carry a code the documented set omits.

        Given:
            A code that is not in `Refusal.CODES`.
        When:
            A Refusal is constructed with it.
        Then:
            It should raise ValueError naming the code.
        """
        # Act & assert
        with pytest.raises(ValueError, match="unknown refusal code 'made-up'"):
            server.Refusal("made-up", "subject", "governs", "next")

    @pytest.mark.parametrize("code", sorted(server.Refusal.ESCALATES))
    def test_render_should_say_an_escalating_refusal_is_not_retried(self, code):
        """Test a refusal that depends on the review on disk does not invite a retry.

        Given:
            A code in `Refusal.ESCALATES`.
        When:
            The refusal is rendered.
        Then:
            Its last line should say retrying does not help, not to retry
            once.
        """
        # Act
        text = server.Refusal(code, "subject", "governs", "stop and tell the user").render()

        # Assert
        assert text.endswith(server.Refusal.ESCALATE)
        assert "retry once" not in text

    def test_unsealed_should_name_the_header_line_for_a_finalized_round(self):
        """Test a finalized round missing only its header line may be stamped by the user.

        Given:
            An UnsealedRound whose round was finalized and lacks only its
            `**Round token:**` line.
        When:
            Refusal.unsealed renders it.
        Then:
            Its next step should leave the edit to the user — stop and tell
            the user, who may add that line with the finalized token, unquoted
            — then the retried call.
        """
        # Arrange
        exc = dispatch_record.UnsealedRound("unsealed", stampable="0123456789abcdef")

        # Act
        refusal = server.Refusal.unsealed(exc, "review-1", "call sdlc_review again")

        # Assert
        assert refusal.code == "unsealed-round"
        assert refusal.next_call.startswith("stop and tell the user, who may add the header line")
        assert "**Round token:** 0123456789abcdef " in refusal.next_call
        assert "`" not in refusal.next_call
        assert refusal.next_call.endswith("then call sdlc_review again")

    def test_unsealed_should_send_a_round_written_outside_the_phases_to_the_user(self):
        """Test a round never finalized is not sealed after the fact.

        Given:
            An UnsealedRound with nothing to stamp.
        When:
            Refusal.unsealed renders it.
        Then:
            Its next step should tell the agent to stop and tell the user,
            and should say neither to write the token nor to remove the
            document.
        """
        # Arrange
        exc = dispatch_record.UnsealedRound("unsealed")

        # Act
        text = server.Refusal.unsealed(exc, "review-1", "call sdlc_review again").render()

        # Assert
        assert "stop and tell the user" in text
        assert "write its token" not in text
        assert "remove the document" not in text
        assert "Round token:** `" not in text


@pytest.mark.asyncio
async def test_call_tool_should_name_a_few_validation_errors_and_count_the_rest():
    """Test a refusal from many validation errors keeps its next call.

    Given:
        sdlc_guides_for called with a hundred non-string paths.
    When:
        It is called through the server's call handler.
    Then:
        The refusal should state the total, list whole problems within the
        subject limit and count the ones not shown, end with the `Next:`
        line and the retry instruction, and fit the limit.
    """
    # Act
    result = await server.mcp.call_tool("sdlc_guides_for", {"paths": [1] * 100, "kind": "test"})

    # Assert
    text = result.content[0].text
    assert result.isError
    assert text.startswith("Refused (invalid-arguments): sdlc_guides_for — ")
    subject = text.splitlines()[0].removeprefix("Refused (invalid-arguments): sdlc_guides_for — ")
    listed, _, rest = subject.removeprefix("100 problem(s): ").rpartition("; … and ")
    assert subject.startswith("100 problem(s): paths.0: ")
    assert rest.endswith(" more")
    assert len(listed.split("; ")) + int(rest.removesuffix(" more")) == 100
    assert "\nNext: call sdlc_guides_for again" in text
    assert text.endswith("Correct the call and retry once; a second refusal is reported, not retried.")
    assert len(text) <= server.Refusal.LIMIT


@pytest.mark.asyncio
async def test_call_tool_should_return_a_refusal_as_a_tool_error():
    """Test a refused call reaches the client as an isError result.

    Given:
        sdlc_review called with no target.
    When:
        It is called through the server's call handler.
    Then:
        It should return an isError result whose text is the refusal, with
        `Refused (one-target):` on its first line and no FastMCP prefix.
    """
    # Act
    result = await server.mcp.call_tool("sdlc_review", {})

    # Assert
    assert result.isError is True
    text = result.content[0].text
    assert text.startswith("Refused (one-target): pr_number or paths\n")
    assert "Error executing tool" not in text
    assert "Next: sdlc_review(pr_number=<PR>)" in text
    assert len(text) <= 1_500


@pytest.mark.asyncio
async def test_call_tool_should_refuse_arguments_that_fail_the_schema():
    """Test a schema-validation failure is a refusal, not a bare error.

    Given:
        sdlc_review_register called with a non-string token and a
        non-list reviewers argument.
    When:
        It is called through the server's call handler.
    Then:
        It should return an isError `Refused (invalid-arguments)` result
        naming both arguments, the tool's purpose and the call to make.
    """
    # Act
    result = await server.mcp.call_tool("sdlc_review_register", {"token": 5, "reviewers": "x"})

    # Assert
    assert result.isError is True
    text = result.content[0].text
    first, purpose, *_ = text.splitlines()
    assert first.startswith("Refused (invalid-arguments): sdlc_review_register — ")
    assert "token:" in first and "reviewers:" in first
    assert purpose == "Record which reviewers a review round dispatches, before any is spawned."
    assert "Next: call sdlc_review_register again" in text
    assert len(text) <= 1_500


@pytest.mark.asyncio
async def test_call_tool_should_propagate_an_error_that_is_not_a_refusal(mocker):
    """Test only refusals are turned into refusal results.

    Given:
        A PR review whose closing-issue lookup fails with an unexpected error.
    When:
        sdlc_review is called through the server's call handler.
    Then:
        It should raise FastMCP's ToolError rather than render a refusal.
    """
    # Arrange
    mocker.patch.object(pr_state, "closing_issue", side_effect=RuntimeError("boom"))

    # Act & assert
    with pytest.raises(ToolError, match="boom"):
        await server.mcp.call_tool("sdlc_review", {"pr_number": 3})


async def _listing():
    """The shipped tools of `tools/list`, as the compact JSON a client receives.

    The #56 spike's release server registers extra tools on this same
    `FastMCP` instance when its tests import it, so the listing is narrowed
    to the tools `sdlc.server` itself defines.
    """
    return [
        t.model_dump(mode="json", by_alias=True, exclude_none=True)
        for t in await server.mcp.list_tools()
        if getattr(getattr(server, t.name, None), "__module__", None) == "sdlc.server"
    ]


@pytest.mark.asyncio
async def test_list_tools_should_keep_descriptions_and_the_listing_within_budget():
    """Test the tool listing a client loads stays small.

    Given:
        The server's registered tools.
    When:
        tools/list is dumped as compact JSON.
    Then:
        Every description should be at most 1,200 characters, averaging at
        most 400, and the whole listing at most 25,300 characters.
    """
    # Act
    tools = await _listing()

    # Assert
    sizes = {t["name"]: len(t["description"]) for t in tools}
    assert max(sizes.values()) <= 1_200, sizes
    assert sum(sizes.values()) / len(sizes) <= 400, sizes
    # 22,800 (measured 22,757) since `sdlc_iterate_lint` and `sdlc_iterate_summary`;
    # 23,150 (measured 23,136) since their docstrings name `base`, `body`,
    # the default prose and each reply; 23,250 (measured 23,236) since
    # `sdlc_iterate_record`'s names the clean finish's residue refusal;
    # 24,100 (measured 24,083) since `sdlc_review_overview`; 24,250 (measured
    # 24,244) since its docstring states its refusal and failure reply;
    # 25,300 (measured 25,288) since hands-off mode and per-run overrides
    # (`auto_accept`, `overrides`, and the `auto-accept` event's arguments).
    assert len(json.dumps(tools, separators=(",", ":"))) <= LISTING_BUDGET


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["sdlc_review", "sdlc_implement"])
async def test_list_tools_should_name_the_flat_layout_refusal_where_a_tool_raises_it(name):
    """Test each tool that refuses a flat-layout target says so in its description.

    Given:
        The server's registered tools.
    When:
        The description of a tool that raises `Refused (flat-layout)` is read.
    Then:
        It should name `flat-layout` among its refusals.
    """
    # Act
    tools = {t["name"]: t for t in await _listing()}

    # Assert
    assert "`flat-layout`" in tools[name]["description"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "reply"),
    [
        ("sdlc_iterate_check", "`AUTO-ACCEPT (scope)`"),
        ("sdlc_iterate_churn", "`AUTO-ACCEPT (churn)`"),
        ("sdlc_iterate_round", "`AUTO-ACCEPT (scope)`"),
        ("sdlc_iterate_round", "`auto-accept-unrecorded`"),
        ("sdlc_iterate_revert", "`AUTO-ACCEPT (revert-conflict)`"),
    ],
)
async def test_list_tools_should_name_each_hands_off_reply_a_tool_returns(name, reply):
    """Test each iterate tool with a hands-off reply names it in its description.

    Given:
        The server's registered tools.
    When:
        The description of a tool that answers differently on a hands-off run is read.
    Then:
        It should name that hands-off reply.
    """
    # Act
    tools = {t["name"]: t for t in await _listing()}

    # Assert
    assert reply in tools[name]["description"]


@pytest.mark.asyncio
async def test_list_tools_should_lead_every_description_with_its_purpose():
    """Test each description says what the tool is for, then when to call it.

    Given:
        The server's registered tools.
    When:
        Each description is read.
    Then:
        Its first paragraph should be one sentence of purpose, its second
        should open with when to call it (`Call` or `Only`), and none should
        carry an `Args:` block.
    """
    # Act
    tools = await _listing()

    # Assert
    for tool in tools:
        purpose, when, *_ = tool["description"].strip().split("\n\n")
        assert "\n" not in purpose and purpose.endswith("."), tool["name"]
        assert when.startswith(("Call ", "Only ")), tool["name"]
        assert "Args:" not in tool["description"], tool["name"]


@pytest.mark.asyncio
async def test_list_tools_should_title_and_annotate_every_tool():
    """Test every tool carries a title and its annotations.

    Given:
        The server's registered tools.
    When:
        tools/list is read.
    Then:
        Every tool should have a title and an annotations object with a
        boolean openWorldHint; prose tools should carry no output schema and
        the list-returning tools keep theirs.
    """
    # Act
    tools = await _listing()

    # Assert
    assert {"sdlc_review_register", "sdlc_review_consolidate", "sdlc_review_finalize"} <= {t["name"] for t in tools}
    for tool in tools:
        assert tool.get("title"), tool["name"]
        assert isinstance(tool["annotations"].get("openWorldHint"), bool), tool["name"]
        returns = inspect.signature(getattr(server, tool["name"])).return_annotation
        if returns is str:
            assert "outputSchema" not in tool, tool["name"]
        else:
            assert "outputSchema" in tool, tool["name"]


@pytest.mark.asyncio
async def test_list_tools_should_mark_the_repo_resolving_stage_tools_open_world():
    """Test every stage tool that resolves the target repo, and the overview tool, is open-world.

    Given:
        The server's registered tools.
    When:
        Their annotations are read.
    Then:
        Each stage tool that resolves the target repo, and
        sdlc_review_overview, which resolves a PR's closing issue with gh,
        should be open-world.
    """
    # Act
    hints = {t["name"]: t["annotations"] for t in await _listing()}

    # Assert
    for name in (
        "sdlc_issue",
        "sdlc_implement",
        "sdlc_test",
        "sdlc_commit",
        "sdlc_pr",
        "sdlc_review",
        "sdlc_review_overview",
    ):
        assert hints[name]["openWorldHint"] is True, name


@pytest.mark.asyncio
async def test_list_tools_should_mark_only_the_record_and_revert_tools_destructive():
    """Test the destructive hint is set where it applies and denied elsewhere.

    Given:
        The server's registered tools.
    When:
        Their annotations are read.
    Then:
        The record and revert tools should be destructive, a read-only tool
        should carry no destructive hint, and every other tool should be
        explicitly not destructive (the MCP default is destructive).
    """
    # Act
    hints = {t["name"]: t["annotations"] for t in await _listing()}

    # Assert
    destructive = ("sdlc_iterate_record", "sdlc_iterate_revert")
    for name, hint in hints.items():
        if name in destructive:
            assert hint.get("destructiveHint") is True, name
        elif hint.get("readOnlyHint"):
            assert hint.get("destructiveHint") is None, name
        else:
            assert hint.get("destructiveHint") is False, name


@pytest.mark.asyncio
async def test_list_tools_should_mark_the_freeze_tool_idempotent():
    """Test the freeze tool is idempotent.

    Given:
        The server's registered tools.
    When:
        Their annotations are read.
    Then:
        sdlc_iterate_freeze should carry the idempotent hint.
    """
    # Act
    hints = {t["name"]: t["annotations"] for t in await _listing()}

    # Assert
    assert hints["sdlc_iterate_freeze"].get("idempotentHint") is True


@pytest.mark.asyncio
async def test_list_tools_should_mark_the_lookup_tools_read_only_and_closed_world():
    """Test the lookup tools are read-only and closed-world.

    Given:
        The server's registered tools.
    When:
        Their annotations are read.
    Then:
        Each lookup tool should be read-only and not open-world.
    """
    # Act
    hints = {t["name"]: t["annotations"] for t in await _listing()}

    # Assert
    for name in ("sdlc_guides_for", "sdlc_roles", "sdlc_role_scope", "sdlc_review_findings", "sdlc_understand_chat"):
        assert hints[name].get("readOnlyHint") is True, name
        assert hints[name]["openWorldHint"] is False, name


@pytest.mark.asyncio
async def test_list_tools_should_be_identical_across_calls():
    """Test the listing is stable, so a client's prompt-cache prefix holds.

    Given:
        The server.
    When:
        tools/list is called twice.
    Then:
        Both listings should be identical and identically ordered.
    """
    # Act
    first = json.dumps(await _listing(), separators=(",", ":"))
    second = json.dumps(await _listing(), separators=(",", ":"))

    # Assert
    assert first == second


@pytest.mark.asyncio
async def test_list_tools_should_declare_no_larger_result_size():
    """Test no tool asks a client for more than its default result size.

    Given:
        The server's registered tools.
    When:
        Their definitions are read.
    Then:
        None should carry `_meta`: every return fits 50,000 characters, the
        `--verify` dispatch included, so none needs a client-specific limit.
    """
    # Act
    tools = {t["name"]: t for t in await _listing()}

    # Assert
    assert [n for n, t in tools.items() if "_meta" in t] == []


def test_instructions_should_describe_phased_delivery_within_the_cap():
    """Test the server instructions fit the client cap and describe phases.

    Given:
        The server instructions.
    When:
        They are read.
    Then:
        They should be under 4,096 characters, lead with the stage names,
        name the three review calls and the refusal shape, and no longer
        say a tool returns the full workflow instructions.
    """
    # Act
    text = server.INSTRUCTIONS

    # Assert
    assert len(text) < 4_096
    assert text.startswith("SDLC pipeline for LLM agents: issue, implement, test, commit, pr, review")
    assert "disclosed in phases" in text
    for call in ("sdlc_review ", "sdlc_review_consolidate", "sdlc_review_finalize"):
        assert call in text, call
    assert "`Refused (<code>): …`" in text
    assert "full workflow" not in text
    assert server.mcp.instructions == text


def test_review_phase_should_raise_when_the_phase_is_unknown():
    """Test only the four phases assemble.

    Given:
        A phase name that is not dispatch, register, consolidate or finalize.
    When:
        review_phase is called.
    Then:
        It should raise ValueError naming the phases.
    """
    # Act & assert
    with pytest.raises(ValueError, match="dispatch"):
        review_phase("verify", rereview=False)


_PHASED_SKILL = (
    "---\nname: review\n---\n\n"
    "shared\n"
    "<!-- phase: dispatch -->\n"
    "dispatch only\n"
    "<!-- pr:begin -->\n"
    "dispatch pr\n"
    "<!-- pr:end -->\n"
    "<!-- paths:begin -->\n"
    "dispatch paths\n"
    "<!-- paths:end -->\n"
    "<!-- phase:end -->\n"
    "<!-- phase: consolidate, finalize -->\n"
    "later phases\n"
    "<!-- rereview:begin -->\n"
    "later rereview\n"
    "<!-- rereview:end -->\n"
    "<!-- phase:end -->\n"
    "tail\n"
)


@pytest.mark.parametrize(
    ("phase", "expected"),
    [
        ("dispatch", "shared\ndispatch only\ndispatch pr\ndispatch paths\ntail\n"),
        ("consolidate", "shared\nlater phases\ntail\n"),
        ("finalize", "shared\nlater phases\ntail\n"),
    ],
)
def test_review_phase_should_keep_shared_text_and_its_own_spans(mocker, tmp_path, phase, expected):
    """Test a phase is the unfenced text plus the spans fenced for it.

    Given:
        A skill with front matter, shared text and spans fenced for dispatch
        and for the two later phases.
    When:
        review_phase assembles each phase as a fresh round in both modes.
    Then:
        It should keep the shared text and that phase's spans, and drop the
        front matter, every fence line and every other phase's span.
    """
    # Arrange
    _synthetic_skill(mocker, tmp_path, _PHASED_SKILL)

    # Act
    text = review_phase(phase, rereview=False)

    # Assert
    assert text == expected


@pytest.mark.parametrize(
    ("mode", "kept", "dropped"),
    [("pr", "dispatch pr", "dispatch paths"), ("paths", "dispatch paths", "dispatch pr")],
)
def test_review_phase_should_drop_the_other_target_modes_blocks(mocker, tmp_path, mode, kept, dropped):
    """Test a target mode is not handed the other mode's whole blocks.

    Given:
        A dispatch span holding a PR-only and a paths-only block.
    When:
        review_phase assembles dispatch for one target mode.
    Then:
        It should keep that mode's block and drop the other's.
    """
    # Arrange
    _synthetic_skill(mocker, tmp_path, _PHASED_SKILL)

    # Act
    text = review_phase("dispatch", rereview=False, mode=mode)

    # Assert
    assert kept in text
    assert dropped not in text


def test_review_phase_should_keep_rereview_spans_inside_a_phase_only_on_rereview(mocker, tmp_path):
    """Test the phase axis composes with the re-review axis.

    Given:
        A re-review span inside the later phases' fence.
    When:
        consolidate is assembled fresh and as a re-review.
    Then:
        The span should appear only in the re-review assembly.
    """
    # Arrange
    _synthetic_skill(mocker, tmp_path, _PHASED_SKILL)

    # Act
    fresh = review_phase("consolidate", rereview=False)
    rereview = review_phase("consolidate", rereview=True)

    # Assert
    assert "later rereview" not in fresh
    assert "later rereview" in rereview


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("<!-- phase: dispatch -->\n<!-- phase: finalize -->\nx\n<!-- phase:end -->\n", "opened inside another"),
        ("x\n<!-- phase:end -->\n", "unbalanced phase fence"),
        ("<!-- phase: dispatch -->\nx\n", "phase fence opened and never closed"),
        ("<!-- phase: verify -->\nx\n<!-- phase:end -->\n", "unknown phase"),
        ("<!-- pr:begin -->\nx\n", "pr fence opened and never closed"),
    ],
)
def test_review_phase_should_raise_when_a_fence_is_malformed(mocker, tmp_path, text, message):
    """Test a malformed fence fails loudly rather than deleting the prompt.

    Given:
        A skill with a nested, unbalanced, unclosed or unknown phase fence,
        or an unclosed mode fence.
    When:
        review_phase is called.
    Then:
        It should raise ValueError naming review.md and the fault.
    """
    # Arrange
    _synthetic_skill(mocker, tmp_path, text)

    # Act & assert
    with pytest.raises(ValueError, match=f"review.md: .*{message}"):
        review_phase("dispatch", rereview=False)


@settings(max_examples=60, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    st.lists(
        st.one_of(
            st.none(),
            st.sets(st.sampled_from(server.PHASES), min_size=1).map(lambda s: tuple(p for p in server.PHASES if p in s)),
        ),
        min_size=1,
        max_size=12,
    )
)
def test_review_phase_should_place_each_line_in_exactly_its_phases(mocker, tmp_path, assignment):
    """Test the phase axis partitions the skill as its fences say.

    Given:
        Any sequence of lines, each unfenced or fenced for a non-empty set of
        phases.
    When:
        Each phase is assembled.
    Then:
        Each line should appear in exactly the phases its fence names, and
        an unfenced line in each phase.
    """
    # Arrange
    source = []
    for n, phases in enumerate(assignment):
        if phases is None:
            source.append(f"line {n}\n")
        else:
            source += [f"<!-- phase: {', '.join(phases)} -->\n", f"line {n}\n", "<!-- phase:end -->\n"]
    _synthetic_skill(mocker, tmp_path, "".join(source))

    # Act
    assembled = {p: review_phase(p, rereview=False).splitlines() for p in server.PHASES}

    # Assert
    for phase, lines in assembled.items():
        assert lines == [
            f"line {n}" for n, phases in enumerate(assignment) if phases is None or phase in phases
        ]


def test_review_phase_should_strand_no_line_of_the_review_skill():
    """Test every line of the review skill reaches some phase.

    Given:
        The review skill assembled whole, with every re-review and iterate
        span kept.
    When:
        Each phase is assembled with the same spans and both modes.
    Then:
        Every line of the whole skill below its front matter should appear
        in at least one phase.
    """
    # Arrange
    whole = review_phase(None, rereview=True, iterate=True).split("\n---\n", 1)[1]

    # Act
    phased = set()
    for phase in server.PHASES:
        phased.update(review_phase(phase, rereview=True, iterate=True).splitlines())

    # Assert
    stranded = [line for line in whole.splitlines() if line.strip() and line not in phased]
    assert stranded == []


@pytest.mark.asyncio
async def test_sdlc_review_should_mint_a_round_token_and_its_dispatch_record():
    """Test a dispatched round is recorded by the server, keyed by a token.

    Given:
        A fresh paths-mode review with two roles.
    When:
        sdlc_review is called.
    Then:
        It should end with a `Round token:` line naming the three later
        calls, and the record on disk should hold the round's mode, target,
        document, metadata path, round, roles and composition, with no
        reviewer registered and no later phase served.
    """
    # Act
    result = await sdlc_review(paths=["src/sdlc/server.py"], roles=["general-purpose", "aie"], subagents=2)

    # Assert
    token = _round_token(result)
    assert f"Next calls: sdlc_review_register({token}, reviewers=[…])" in result
    assert f"sdlc_review_consolidate({token})" in result
    assert f"sdlc_review_finalize({token})" in result
    record = _record_of(token)
    assert record["mode"] == "paths"
    assert record["target"] == ["src/sdlc/server.py"]
    assert record["document"] == ".sdlc/reviews/server/review-1/round-1.md"
    assert record["metadata"] == ".sdlc/reviews/server/review-1/round-1.meta.json"
    assert record["round"] == 1
    assert record["roles"] == ["general-purpose", "aie"]
    assert record["reviewers_per_role"] == 2
    assert record["iterate"] is False
    assert record["reviewers"] == []
    assert record["consolidated_at"] is None and record["finalized_at"] is None


async def _verify_round(tmp_path, mocker, mode, iterate):
    """Dispatch a `--verify` round seeded with round 1's B1, raised by aie; return it, its token and directory."""
    mocker.patch.object(pr_state, "closing_issue", lambda pr_number: 7)
    directory = ".sdlc/reviews/issue-#7" if mode == "pr" else ".sdlc/reviews/server"
    write_review_doc(tmp_path, directory, 1)
    target = {"pr_number": 10} if mode == "pr" else {"paths": ["src/sdlc/server.py"]}
    dispatch = await sdlc_review(**target, verify=1, roles=["aie"], iterate=iterate)
    return dispatch, _round_token(dispatch), directory


_VERIFY_MODES = [
    pytest.param(mode, iterate, id=f"{mode}-{'iterate' if iterate else 'ordinary'}")
    for mode in ("pr", "paths")
    for iterate in (False, True)
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("mode", "iterate"), _VERIFY_MODES)
async def test_sdlc_review_should_carry_the_brief_and_round_directives_on_a_rereview(tmp_path, mocker, mode, iterate):
    """Test a `--verify` dispatch carries the brief and directives but no seeded finding.

    Given:
        A target whose round 1 holds B1, raised by aie, in each target mode,
        ordinary or iterate.
    When:
        sdlc_review is called with `verify=1`.
    Then:
        It should carry the reviewer brief and every round directive, and
        neither the phase-2 message nor B1 below the rule.
    """
    # Arrange
    mocker.patch.object(pr_state, "closing_issue", lambda pr_number: 7)
    directory = ".sdlc/reviews/issue-#7" if mode == "pr" else ".sdlc/reviews/server"
    write_review_doc(tmp_path, directory, 1)
    target = {"pr_number": 10} if mode == "pr" else {"paths": ["src/sdlc/server.py"]}

    # Act
    dispatch = await sdlc_review(**target, verify=1, roles=["aie"], iterate=iterate)

    # Assert
    token = _round_token(dispatch)
    assert "You are a **reviewer** for the SDLC `review` skill" in dispatch
    for directive in ("Re-review: review-1", "Seeded document: ", "Review document: ", "Review round: 2", "Review metadata: ", f"Round token: {token}"):
        assert directive in dispatch, directive
    assert "**Phase 2 — reconcile.**" not in dispatch
    assert "B1" not in dispatch.split("\n---\n", 1)[1]


@pytest.mark.asyncio
@pytest.mark.parametrize(("mode", "iterate"), _VERIFY_MODES)
async def test_sdlc_review_register_should_carry_the_phase_two_message_on_a_rereview(tmp_path, mocker, mode, iterate):
    """Test register carries what the reviewers' second turn needs.

    Given:
        A `--verify` round seeded with B1, raised by aie, in each target
        mode, ordinary or iterate.
    When:
        sdlc_review_register records one aie reviewer.
    Then:
        It should carry the phase-2 message, B1 in the seeded enumeration
        and B1 routed to that reviewer.
    """
    # Arrange
    _, token, _ = await _verify_round(tmp_path, mocker, mode, iterate)

    # Act
    register = await _registered(token, role="aie")

    # Assert
    assert "**Phase 2 — reconcile.**" in register
    assert "- B1 | blocking | aie" in register
    assert "- `aie` (aie-1): B1" in register


@pytest.mark.asyncio
@pytest.mark.parametrize(("mode", "iterate"), _VERIFY_MODES)
async def test_sdlc_review_consolidate_should_carry_step_8_and_the_dispatch_record_on_a_rereview(tmp_path, mocker, mode, iterate):
    """Test consolidate carries step 8 and the record on a `--verify` round.

    Given:
        A registered `--verify` round in each target mode, ordinary or
        iterate.
    When:
        sdlc_review_consolidate is called.
    Then:
        It should carry step 8 and the dispatch record, named by its path.
    """
    # Arrange
    _, token, directory = await _verify_round(tmp_path, mocker, mode, iterate)
    await _registered(token, role="aie")

    # Act
    consolidate = await sdlc_review_consolidate(token)

    # Assert
    assert "### 8. Consolidate the findings" in consolidate
    assert f"Dispatch record ({directory}/review-1/dispatch/{token}/round.json):" in consolidate


@pytest.mark.asyncio
@pytest.mark.parametrize(("mode", "iterate"), _VERIFY_MODES)
async def test_sdlc_review_finalize_should_carry_steps_9_to_11_and_the_template_on_a_rereview(tmp_path, mocker, mode, iterate):
    """Test finalize carries the write and the template on a `--verify` round.

    Given:
        A consolidated `--verify` round in each target mode, ordinary or
        iterate.
    When:
        sdlc_review_finalize is called.
    Then:
        It should carry steps 9, 10 and 11, the next round's write target
        and the template.
    """
    # Arrange
    _, token, directory = await _verify_round(tmp_path, mocker, mode, iterate)
    await _registered(token, role="aie")
    await sdlc_review_consolidate(token)

    # Act
    finalize = await sdlc_review_finalize(token)

    # Assert
    for step in ("### 9. Finalize the consolidated document", "### 10. Write the review document", "### 11. Prompt the user with next steps"):
        assert step in finalize, step
    assert f"Review document: {directory}/review-1/round-2.md" in finalize
    assert "\n\nReview document template:\n\n" in finalize


async def _dispatch_return(mocker, mode):
    """Return a fresh round's dispatch in PR or paths mode."""
    mocker.patch.object(pr_state, "closing_issue", lambda pr_number: 7)
    if mode == "pr":
        return await sdlc_review(pr_number=10)
    return await sdlc_review(paths=["src/sdlc/server.py"])


def _in_order(text, *needles):
    """Whether every needle occurs in ``text``, each after the one before it."""
    at = 0
    for needle in needles:
        at = text.find(needle, at)
        if at == -1:
            return False
        at += len(needle)
    return True


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["pr", "paths"])
async def test_sdlc_review_should_return_no_template_and_no_step_8(mocker, mode):
    """Test phase 1 is dispatch alone.

    Given:
        A fresh review in PR or paths mode.
    When:
        sdlc_review is called.
    Then:
        It should carry neither the review-document template nor step 8.
    """
    # Act
    result = await _dispatch_return(mocker, mode)

    # Assert
    assert "## Tier 1 — Blocking" not in result
    assert "Review document template:" not in result
    assert "### 8. Consolidate the findings" not in result


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["pr", "paths"])
async def test_sdlc_review_should_name_the_three_later_calls(mocker, mode):
    """Test phase 1 names every call that carries the rest of the round.

    Given:
        A fresh review in PR or paths mode.
    When:
        sdlc_review is called.
    Then:
        Register, consolidate and finalize should be named, in that order,
        in the todo sentence and the subagent brief; consolidate and
        finalize in the checklist; and consolidate with register where
        dispatch ends.
    """
    # Act
    result = await _dispatch_return(mocker, mode)

    # Assert
    calls = ("sdlc_review_register", "sdlc_review_consolidate", "sdlc_review_finalize")
    todo = next(line for line in result.splitlines() if "to your todo list now" in line)
    assert _in_order(todo, *calls)
    brief = next(line for line in result.splitlines() if line.startswith("  > 2. Call `sdlc_review"))
    assert _in_order(brief, *calls)
    checklist = result.split("### Checklist", 1)[1].split("\n### ", 1)[0]
    assert "sdlc_review_consolidate(<Round token>)" in checklist
    assert "sdlc_review_finalize(<Round token>)" in checklist
    ending = re.split(r"\*\*\w+ ends here\.\*\*", result, maxsplit=1)[1].split("\n---\n", 1)[0]
    assert "sdlc_review_consolidate(<Round token>)" in ending
    assert "sdlc_review_register" in ending


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["pr", "paths"])
async def test_sdlc_review_should_state_the_consolidation_contract(mocker, mode):
    """Test phase 1 says what each reviewer's return must keep for step 8.

    Given:
        A fresh review in PR or paths mode.
    When:
        sdlc_review is called.
    Then:
        It should carry the consolidation contract.
    """
    # Act
    result = await _dispatch_return(mocker, mode)

    # Assert
    assert "**The consolidation contract.**" in result


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["pr", "paths"])
async def test_sdlc_review_should_strip_the_other_modes_blocks(mocker, mode):
    """Test phase 1 carries only the active target mode's whole blocks.

    Given:
        A fresh review in PR or paths mode.
    When:
        sdlc_review is called.
    Then:
        It should carry its own mode's acquisition block and not the other
        mode's; paths mode should also drop step 1.
    """
    # Act
    result = await _dispatch_return(mocker, mode)

    # Assert
    pr_only = "#### PR mode — fetch the PR metadata, diff, and commit map"
    paths_only = "#### PATHS mode — expand the paths and capture file contents"
    if mode == "pr":
        assert pr_only in result and paths_only not in result
    else:
        assert paths_only in result and pr_only not in result
        assert "### 1. Resolve target repository *(PR mode)*" not in result


@pytest.mark.asyncio
async def test_sdlc_review_should_mint_no_token_when_the_pr_closes_no_issue(mocker):
    """Test a round with no write target is not recorded.

    Given:
        A PR that closes no issue, so no review document is resolved.
    When:
        sdlc_review is called.
    Then:
        It should carry no `Round token:` line and write no dispatch record.
    """
    # Arrange
    mocker.patch.object(pr_state, "closing_issue", lambda pr_number: None)

    # Act
    result = await sdlc_review(pr_number=10)

    # Assert
    assert "Round token:" not in result.split("\n---\n")[-1]
    assert not list(Path(".").glob(".sdlc/reviews/*/dispatch"))


_PHASE_TOOLS = [
    pytest.param(tool, id=tool.__name__)
    for tool in (sdlc_review_register, sdlc_review_consolidate, sdlc_review_finalize)
]


async def _call_phase(tool, token):
    """Call a phase tool with ``token``, registering one reviewer when the tool is register."""
    if tool is sdlc_review_register:
        return await tool(token, [{"role": "general-purpose", "reviewer": "g"}])
    return await tool(token)


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", _PHASE_TOOLS)
async def test_sdlc_review_phase_tool_should_refuse_an_unknown_token(tool):
    """Test a later phase cannot be called without a minted token.

    Given:
        No round dispatched.
    When:
        A phase tool — sdlc_review_register, sdlc_review_consolidate or
        sdlc_review_finalize — is called with a token nobody minted.
    Then:
        It should refuse as `unknown-token`.
    """
    # Act
    with pytest.raises(server.Refusal) as refused:
        await _call_phase(tool, "0123456789abcdef")

    # Assert
    assert refused.value.code == "unknown-token"


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", _PHASE_TOOLS)
async def test_sdlc_review_phase_tool_should_refuse_a_superseded_round(tool):
    """Test a round released by a later one cannot be revived.

    Given:
        A round consolidated for review-1/round-1.md, then a new round dispatched
        for the same document.
    When:
        A phase tool — sdlc_review_register, sdlc_review_consolidate or
        sdlc_review_finalize — is called with the first round's token.
    Then:
        It should refuse as `unknown-token`, saying it was superseded by the
        new round's token.
    """
    # Arrange
    first = await _dispatched()
    await _registered(first)
    await sdlc_review_consolidate(first)
    second = await _dispatched()

    # Act
    with pytest.raises(server.Refusal) as refused:
        await _call_phase(tool, first)

    # Assert
    assert refused.value.code == "unknown-token"
    assert f"superseded ({second})" in refused.value.subject


@pytest.mark.asyncio
async def test_sdlc_review_should_delete_an_abandoned_round_it_replaces():
    """Test a retried round leaves one dispatch record, not one per attempt.

    Given:
        A paths round dispatched and abandoned before consolidation.
    When:
        sdlc_review is called again for the same target.
    Then:
        Only the second round's record should remain.
    """
    # Arrange
    first = await _dispatched()

    # Act
    second = await _dispatched()

    # Assert
    records = sorted(p.parent.name for p in Path(".sdlc/reviews").glob("*/review-*/dispatch/*/round.json"))
    assert records == [second]
    assert first != second


@pytest.mark.asyncio
async def test_sdlc_review_register_should_record_the_reviewers():
    """Test registering writes the dispatch into the server's record.

    Given:
        A dispatched round with two roles.
    When:
        sdlc_review_register is called with a reviewer per role.
    Then:
        The record should list both and the return name them and the
        consolidate call.
    """
    # Arrange
    token = await _dispatched(roles=["general-purpose", "aie"])

    # Act
    result = await sdlc_review_register(
        token,
        [
            {"role": "general-purpose", "reviewer": "general-purpose-1"},
            {"role": "aie", "reviewer": "aie-1"},
        ],
    )

    # Assert
    assert [(r["role"], r["reviewer"]) for r in _record_of(token)["reviewers"]] == [
        ("general-purpose", "general-purpose-1"),
        ("aie", "aie-1"),
    ]
    assert result.startswith(f"Registered 2 reviewer(s) for round {token}: general-purpose-1 (general-purpose), aie-1 (aie).")
    assert f"sdlc_review_consolidate({token})" in result


@pytest.mark.asyncio
async def test_sdlc_review_register_should_refuse_a_role_the_round_does_not_run():
    """Test a reviewer must belong to one of the round's roles.

    Given:
        A dispatched round run under general-purpose only.
    When:
        sdlc_review_register names a reviewer of another role.
    Then:
        It should refuse as `invalid-reviewers`, naming the role, and
        record nothing.
    """
    # Arrange
    token = await _dispatched()

    # Act
    with pytest.raises(server.Refusal) as refused:
        await sdlc_review_register(token, [{"role": "aie", "reviewer": "aie-1"}])

    # Assert
    assert refused.value.code == "invalid-reviewers"
    assert "'aie'" in refused.value.subject
    assert _record_of(token)["reviewers"] == []


@pytest.mark.asyncio
async def test_sdlc_review_register_should_route_the_seeded_ids_and_return_the_rereview_protocol(tmp_path):
    """Test a re-review's register return carries what its dispatch left out.

    Given:
        A re-review, under aie and general-purpose, of a target whose round 1
        holds B1, raised by aie.
    When:
        sdlc_review_register is called with an aie and a general-purpose
        reviewer.
    Then:
        The record should hold the seeded findings parsed at dispatch and
        route B1 to the aie reviewer only, and the return should carry the
        register phase of the skill, the enumeration, the routing and the
        consolidate call, under the return limit.
    """
    # Arrange
    write_review_doc(tmp_path, ".sdlc/reviews/server", 1)
    token = _round_token(
        await sdlc_review(paths=["src/sdlc/server.py"], verify=1, roles=["aie", "general-purpose"])
    )

    # Act
    result = await sdlc_review_register(
        token, [{"role": "aie", "reviewer": "aie-1"}, {"role": "general-purpose", "reviewer": "gp-1"}]
    )

    # Assert
    record = _record_of(token)
    assert record["seeded"] == [{"id": "B1", "severity": "blocking", "roles": ["aie"]}]
    assert {r["reviewer"]: r["seeded_ids"] for r in record["reviewers"]} == {"aie-1": ["B1"], "gp-1": []}
    assert result.startswith(review_phase("register", rereview=True, mode="paths"))
    assert "- B1 | blocking | aie" in result
    assert "- `aie` (aie-1): B1" in result
    assert "- `general-purpose` (gp-1): none" in result
    assert f"sdlc_review_consolidate({token})" in result
    assert len(result) <= 50_000


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "attribution",
    [
        "unused",
        "general-purpose, aie — 2/2 reviewers",
        "general-purpose (2/2), aie (1/2) — independent rediscovery",
    ],
    ids=["title-tail", "trailing-note", "trailing-rediscovery"],
)
async def test_sdlc_review_register_should_route_an_unreadable_attribution_to_every_reviewer(
    tmp_path, attribution
):
    """Test an attribution the parser cannot read in full widens routing.

    Given:
        A re-review, under general-purpose and python, of a round whose
        only finding is an advisory heading ending in an attribution that
        names an unknown stem or carries trailing prose.
    When:
        sdlc_review_register is called with one reviewer of each role.
    Then:
        Both reviewers should be routed the finding.
    """
    # Arrange
    directory = tmp_path / ".sdlc/reviews/server"
    directory.mkdir(parents=True)
    (directory / "review-1").mkdir()
    (directory / "review-1" / "round-1.md").write_text(
        "# PR #10 — Round 1 Review\n\n---\n\n## Tier 1 — Blocking\n\n## Tier 2 — Advisory\n\n"
        f"### A1 — Dead branch — {attribution}\n"
        "**Reference:** `src/sdlc/server.py:64`\n\nProse.\n- [x] Fix it.\n\n"
        "## Cross-cutting decisions\n\nNone.\n"
    )
    token = _round_token(
        await sdlc_review(paths=["src/sdlc/server.py"], verify=1, roles=["general-purpose", "python"])
    )

    # Act
    await sdlc_review_register(
        token, [{"role": "general-purpose", "reviewer": "gp-1"}, {"role": "python", "reviewer": "python-1"}]
    )

    # Assert
    record = _record_of(token)
    assert {r["reviewer"]: r["seeded_ids"] for r in record["reviewers"]} == {"gp-1": ["A1"], "python-1": ["A1"]}


@pytest.mark.asyncio
async def test_sdlc_review_register_should_refuse_seeded_ids_from_the_caller(tmp_path):
    """Test the caller no longer routes seeded ids itself.

    Given:
        A re-review of a target whose round 1 holds B1.
    When:
        sdlc_review_register is called with an entry carrying seeded_ids.
    Then:
        It should refuse as `invalid-reviewers`, saying the server routes
        them.
    """
    # Arrange
    write_review_doc(tmp_path, ".sdlc/reviews/server", 1)
    token = _round_token(await sdlc_review(paths=["src/sdlc/server.py"], verify=1))

    # Act
    with pytest.raises(server.Refusal) as refused:
        await sdlc_review_register(token, [{"role": "general-purpose", "reviewer": "g", "seeded_ids": ["B1"]}])

    # Assert
    assert refused.value.code == "invalid-reviewers"
    assert "routes seeded ids itself" in refused.value.subject


@pytest.mark.asyncio
async def test_sdlc_review_register_should_not_reread_the_seeded_document(tmp_path):
    """Test registration routes from the record, not the file.

    Given:
        A re-review dispatched under aie, whose seeded document is then
        deleted.
    When:
        sdlc_review_register is called.
    Then:
        It should still route B1 to the aie reviewer: the seeded ids were
        parsed once, at dispatch.
    """
    # Arrange
    seeded = write_review_doc(tmp_path, ".sdlc/reviews/server", 1)
    token = _round_token(await sdlc_review(paths=["src/sdlc/server.py"], verify=1, roles=["aie"]))
    seeded.unlink()

    # Act
    await _registered(token, role="aie")

    # Assert
    assert _record_of(token)["reviewers"][0]["seeded_ids"] == ["B1"]


@pytest.mark.asyncio
async def test_sdlc_review_should_carry_no_seeded_finding_text_on_a_verify_dispatch(tmp_path):
    """Test a `--verify` dispatch withholds the seeded set entirely.

    Given:
        A target whose round 1 holds B1, titled "Rename foo to bar".
    When:
        sdlc_review is called with verify=1.
    Then:
        The return should name the seeded document and its finding count
        and point at sdlc_review_register, carry no finding id, title or
        outline marker, and carry no register-phase protocol.
    """
    # Arrange
    write_review_doc(tmp_path, ".sdlc/reviews/server", 1)

    # Act
    result = await sdlc_review(paths=["src/sdlc/server.py"], verify=1)

    # Assert
    token = _round_token(result)
    assert (
        f"Seeded findings: 1 in .sdlc/reviews/server/review-1/round-1.md; their enumeration, routing "
        f"and the re-review dispatch protocol arrive in the return of sdlc_review_register({token}, …)."
    ) in result
    assert "Rename foo to bar" not in result
    assert "body elided" not in result
    assert "### B1" not in result
    assert "# Review Skill — re-review dispatch" not in result


@pytest.mark.asyncio
async def test_sdlc_review_register_should_refuse_after_consolidation():
    """Test a round's dispatch closes once it is consolidated.

    Given:
        A registered round that was consolidated.
    When:
        sdlc_review_register is called again.
    Then:
        It should refuse as `already-consolidated`.
    """
    # Arrange
    token = await _dispatched()
    await _registered(token)
    await sdlc_review_consolidate(token)

    # Act
    with pytest.raises(server.Refusal) as refused:
        await _registered(token)

    # Assert
    assert refused.value.code == "already-consolidated"


@pytest.mark.asyncio
async def test_sdlc_review_consolidate_should_refuse_an_unregistered_round():
    """Test phase 2 needs the server-visible evidence of dispatch.

    Given:
        A dispatched round with no reviewer registered.
    When:
        sdlc_review_consolidate is called.
    Then:
        It should refuse as `unregistered`, naming the register call, and
        mark nothing consolidated.
    """
    # Arrange
    token = await _dispatched()

    # Act
    with pytest.raises(server.Refusal) as refused:
        await sdlc_review_consolidate(token)

    # Assert
    assert refused.value.code == "unregistered"
    assert f"sdlc_review_register({token}" in refused.value.next_call
    assert _record_of(token)["consolidated_at"] is None


@pytest.mark.asyncio
async def test_sdlc_review_consolidate_should_return_step_8_and_the_dispatch_record():
    """Test phase 2 carries step 8 and what the server recorded.

    Given:
        A registered fresh round.
    When:
        sdlc_review_consolidate is called.
    Then:
        It should return the phase-2 intro saying it is not self-contained,
        the document invariants, step 8, the dispatch record, the Nature
        legend and the finalize call, but not steps 9-11 or the template.
    """
    # Arrange
    token = await _dispatched()
    await _registered(token)

    # Act
    result = await sdlc_review_consolidate(token)

    # Assert
    assert result.startswith("The key words MUST")
    assert "# Review Skill — phase 2: consolidate" in result
    assert "**It is not self-contained.**" in result
    assert "MUST be assigned the **highest** severity" in result
    assert "### 8. Consolidate the findings" in result
    assert "### 9." not in result and "### 10. Write the review document" not in result
    assert "## Tier 1 — Blocking" not in result
    assert f"Round token: {token}\nReview document: .sdlc/reviews/server/review-1/round-1.md\nReview round: 1\nReview metadata: .sdlc/reviews/server/review-1/round-1.meta.json\nRoles: " in result
    assert "- `general-purpose` (general-purpose-1): none" in result
    assert "The template's Nature legend, for step 8:" in result
    assert result.endswith(f"Next: sdlc_review_finalize({token}) once step 8 is done.")


@pytest.mark.asyncio
async def test_sdlc_review_consolidate_should_keep_the_first_consolidation_time_when_called_again():
    """Test a second consolidate call does not move the consolidation time.

    Given:
        A registered round consolidated once.
    When:
        sdlc_review_consolidate is called again.
    Then:
        The record's `consolidated_at` should be the first call's.
    """
    # Arrange
    token = await _dispatched()
    await _registered(token)
    await sdlc_review_consolidate(token)
    first = _record_of(token)["consolidated_at"]

    # Act
    await sdlc_review_consolidate(token)

    # Assert
    assert first is not None
    assert _record_of(token)["consolidated_at"] == first


@pytest.mark.asyncio
async def test_sdlc_review_finalize_should_refuse_before_consolidation():
    """Test phase 3 cannot skip phase 2.

    Given:
        A registered round never consolidated.
    When:
        sdlc_review_finalize is called.
    Then:
        It should refuse as `not-consolidated` and mark nothing finalized.
    """
    # Arrange
    token = await _dispatched()
    await _registered(token)

    # Act
    with pytest.raises(server.Refusal) as refused:
        await sdlc_review_finalize(token)

    # Assert
    assert refused.value.code == "not-consolidated"
    assert _record_of(token)["finalized_at"] is None


@pytest.mark.asyncio
async def test_sdlc_review_finalize_should_return_steps_9_to_11_and_the_template():
    """Test phase 3 carries the write and the template.

    Given:
        A consolidated round.
    When:
        sdlc_review_finalize is called.
    Then:
        It should return the phase-3 intro, steps 9, 10 and 11, the write
        directives with the round token, and the template with its
        `**Round token:**` line, but not step 8.
    """
    # Arrange
    token = await _dispatched()
    await _registered(token)
    await sdlc_review_consolidate(token)

    # Act
    result = await sdlc_review_finalize(token)

    # Assert
    assert "# Review Skill — phase 3: finalize" in result
    for step in ("### 9. Finalize the consolidated document", "### 10. Write the review document", "### 11. Prompt the user with next steps"):
        assert step in result, step
    assert "### 8. Consolidate the findings" not in result
    directives = result.split("\n\nReview document template:")[0].rsplit("\n---\n\n", 1)[1].splitlines()
    assert directives == [
        "Review document directory: .sdlc/reviews/server/",
        "Review document: .sdlc/reviews/server/review-1/round-1.md",
        "Review round: 1",
        "Review metadata: .sdlc/reviews/server/review-1/round-1.meta.json",
        f"Round token: {token}",
    ]
    assert "**Round token:** `<Round token>`" in result.split("Review document template:", 1)[1]


@pytest.mark.asyncio
async def test_sdlc_review_finalize_should_mark_the_record_finalized():
    """Test finalize records that the round went through every phase.

    Given:
        A consolidated round.
    When:
        sdlc_review_finalize is called.
    Then:
        The record's `finalized_at` should be set.
    """
    # Arrange
    token = await _dispatched()
    await _registered(token)
    await sdlc_review_consolidate(token)

    # Act
    await sdlc_review_finalize(token)

    # Assert
    assert _record_of(token)["finalized_at"] is not None


@pytest.mark.asyncio
async def test_sdlc_review_finalize_should_record_the_seal_in_the_metadata():
    """Test finalize writes the seal where a lost record can be stood in for.

    Given:
        A consolidated round whose step-2 metadata records its token.
    When:
        sdlc_review_finalize is called.
    Then:
        The metadata should keep its fields and gain `finalized_at`, the
        time the record was finalized.
    """
    # Arrange
    token = await _dispatched()
    await _registered(token)
    await sdlc_review_consolidate(token)
    metadata = Path(_record_of(token)["metadata"])
    metadata.write_text(json.dumps({"pass": 1, "round_token": token}))

    # Act
    await sdlc_review_finalize(token)

    # Assert
    meta = json.loads(metadata.read_text())
    assert meta["pass"] == 1
    assert meta["round_token"] == token
    assert meta["finalized_at"] == _record_of(token)["finalized_at"]


@pytest.mark.asyncio
async def test_sdlc_review_finalize_should_not_create_metadata_step_2_never_wrote():
    """Test finalize writes no metadata file of its own.

    Given:
        A consolidated round with no metadata file.
    When:
        sdlc_review_finalize is called.
    Then:
        No metadata file should exist afterwards.
    """
    # Arrange
    token = await _dispatched()
    await _registered(token)
    await sdlc_review_consolidate(token)

    # Act
    await sdlc_review_finalize(token)

    # Assert
    assert not Path(_record_of(token)["metadata"]).exists()


@pytest.mark.asyncio
async def test_sdlc_review_should_refuse_to_verify_an_unsealed_round(tmp_path):
    """Test a re-review cannot seed from a round written without phases 2-3.

    Given:
        Round 1 of a paths review, dispatched and finalized, but written
        without its round token in the header.
    When:
        sdlc_review is called with verify=1.
    Then:
        It should refuse as `unsealed-round`.
    """
    # Arrange
    await _write_round(tmp_path, sealed=False)

    # Act
    with pytest.raises(server.Refusal) as refused:
        await sdlc_review(paths=["src/sdlc/server.py"], verify=1)

    # Assert
    assert refused.value.code == "unsealed-round"


@pytest.mark.asyncio
async def test_sdlc_review_should_verify_a_sealed_round(tmp_path):
    """Test a sealed round seeds the next one.

    Given:
        Round 1 of a paths review, run through all three phases and written
        with its round token in the header.
    When:
        sdlc_review is called with verify=1.
    Then:
        It should dispatch round 2 with a new token and a record naming the
        seeded document.
    """
    # Arrange
    document, first = await _write_round(tmp_path, sealed=True)

    # Act
    result = await sdlc_review(paths=["src/sdlc/server.py"], verify=1)

    # Assert
    token = _round_token(result)
    assert token != first
    record = _record_of(token)
    assert record["round"] == 2
    assert record["document"] == ".sdlc/reviews/server/review-1/round-2.md"
    assert Path(record["seeded_document"]).name == document.name


@pytest.mark.asyncio
async def test_sdlc_implement_should_refuse_an_unsealed_review(tmp_path):
    """Test the implement loop does not remediate an unsealed round.

    Given:
        Issue 7's review-1/round-1.md, named by a dispatch record but written
        without its token.
    When:
        sdlc_implement(7, review=1) is called.
    Then:
        It should refuse as `unsealed-round`.
    """
    # Arrange
    document = write_review_doc(tmp_path, ".sdlc/reviews/issue-#7", 1)
    dispatch_record.mint(document.parent, at="2026-01-01T00:00:00Z", document=".sdlc/reviews/issue-#7/review-1/round-1.md")

    # Act
    with pytest.raises(server.Refusal) as refused:
        await sdlc_implement(7, review=1)

    # Assert
    assert refused.value.code == "unsealed-round"


@pytest.mark.asyncio
async def test_sdlc_implement_should_refuse_a_review_directory_in_the_flat_layout(tmp_path):
    """Test the implement loop does not read a review directory that was never migrated.

    Given:
        Issue 7's review directory holding a flat review-7.md.
    When:
        sdlc_implement(7) is called.
    Then:
        It should refuse as `flat-layout`, a refusal retrying does not
        clear, naming the migration command.
    """
    # Arrange
    target = tmp_path / ".sdlc/reviews/issue-#7"
    target.mkdir(parents=True)
    (target / "review-7.md").write_text("# a flat round\n")

    # Act
    with pytest.raises(server.Refusal) as refused:
        await sdlc_implement(7)

    # Assert
    assert refused.value.code == "flat-layout"
    assert refused.value.code in server.Refusal.ESCALATES
    assert pr_state.MIGRATE_COMMAND in str(refused.value)


@pytest.mark.asyncio
async def test_sdlc_iterate_round_should_refuse_an_unsealed_round(tmp_path):
    """Test the loop does not record a round written without phases 2-3.

    Given:
        A gated run and a round-1 document that a dispatch record names but
        whose header carries no token.
    When:
        sdlc_iterate_round is called with it.
    Then:
        It should refuse as `unsealed-round` and record no round.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])
    path = write_round(tmp_path, round=1)
    dispatch_record.mint(Path(path).parent, at="2026-01-01T00:00:00Z", document=path)

    # Act
    with pytest.raises(server.Refusal) as refused:
        await sdlc_iterate_round(40, path)

    # Assert
    assert refused.value.code == "unsealed-round"
    assert load_state()["rounds"] == []


_SKILLS = sorted(p.stem for p in server.SKILLS_DIR.glob("*.md"))


@pytest.mark.parametrize("name", _SKILLS)
def test_skills_should_not_claim_to_return_the_complete_workflow(name):
    """Test no skill tells a subagent to execute a whole skill file.

    Given:
        A bundled skill.
    When:
        Its text is read.
    Then:
        It should not say "complete workflow", and its Subagent Execution
        brief, if any, should say to call the stage's tool and execute the
        workflow it returns.
    """
    # Act
    text = (server.SKILLS_DIR / f"{name}.md").read_text()

    # Assert
    assert "complete workflow" not in text
    if "## Subagent Execution" in text and name != "review":
        assert ")` and execute the workflow it returns" in text


@pytest.mark.parametrize("name", [n for n in _SKILLS if "## Subagent Execution" in (server.SKILLS_DIR / f"{n}.md").read_text()])
def test_skills_should_give_the_subagent_brief_an_argument_placeholder(name):
    """Test a Subagent Execution brief carries the arguments the parent fills in.

    Given:
        A bundled skill with a Subagent Execution section.
    When:
        Its brief's call line is read.
    Then:
        The call should carry a `<…>` argument placeholder, and the section
        should tell the parent to replace it before spawning.
    """
    # Act
    text = (server.SKILLS_DIR / f"{name}.md").read_text()

    # Assert
    section = text.split("## Subagent Execution", 1)[1].split("\n## ", 1)[0]
    call = next(line for line in section.splitlines() if line.startswith("  > 2. Call `sdlc_"))
    assert re.search(r"`sdlc_\w+\(<[^>]+>\)`", call), call
    assert "Replace the placeholder" in section


@pytest.mark.parametrize("name", [n for n in _SKILLS if n != "review"])
def test_skills_other_than_review_should_stay_whole(name):
    """Test only the review skill is disclosed in phases.

    Given:
        A bundled skill other than review.
    When:
        Its text is read.
    Then:
        It should carry no phase fence.
    """
    # Act
    text = (server.SKILLS_DIR / f"{name}.md").read_text()

    # Assert
    assert "<!-- phase:" not in text


@pytest.mark.asyncio
async def test_iterate_skill_and_agents_md_should_list_every_refusal_code_the_server_raises():
    """Test the loop can tell every refusal from an escalation, and the doc agrees.

    Given:
        `Refusal.CODES`, the only codes the constructor accepts.
    When:
        The iterate skill's Escalation section and AGENTS.md's refusal list
        are read.
    Then:
        Each should name every code.
    """
    # Arrange
    codes = server.Refusal.CODES

    # Act
    rule = (server.SKILLS_DIR / "iterate.md").read_text().split("## Escalation", 1)[1]
    listed = (await agents_md()).split("`Refusal.CODES`", 1)[1].split("\n", 1)[0]

    # Assert
    assert sorted(c for c in codes if f"`{c}`" not in rule and f"`Refused ({c})`" not in rule) == []
    assert sorted(c for c in codes if f"`{c}`" not in listed) == []


@pytest.mark.asyncio
async def test_instructions_and_iterate_skill_should_name_every_review_phase_tool():
    """Test the two texts that list the review's phases list the same calls.

    Given:
        Every `sdlc_review_<phase>` tool the server registers for a phase
        after dispatch.
    When:
        The server instructions and the iterate skill's escalation rule are
        read.
    Then:
        Each should name every one of those tools.
    """
    # Arrange
    registered = {tool.name for tool in await server.mcp.list_tools()}
    phase_tools = [
        f"sdlc_review_{phase}" for phase in server.PHASES if phase != "dispatch"
    ]

    # Act
    rule = (server.SKILLS_DIR / "iterate.md").read_text().split("## Escalation", 1)[1]

    # Assert
    assert phase_tools and set(phase_tools) <= registered
    assert [t for t in phase_tools if t not in server.INSTRUCTIONS] == []
    assert [t for t in phase_tools if f"`{t}`" not in rule] == []


@pytest.mark.asyncio
async def test_agents_md_should_describe_the_phased_review():
    """Test the canonical doc states the phases, the token and the budgets.

    Given:
        AGENTS.md.
    When:
        It is read.
    Then:
        It should name the three review calls and the register call, the
        round token and dispatch record, the 50,000-character return budget
        and the refusal shape, and no longer say a tool returns its full
        workflow.
    """
    # Act
    text = await agents_md()

    # Assert
    for name in ("`sdlc_review_register`", "`sdlc_review_consolidate`", "`sdlc_review_finalize`"):
        assert name in text, name
    assert "round token" in text.lower()
    assert "dispatch record" in text.lower()
    assert pr_state.RETURN_LIMIT in {int(n.replace(",", "")) for n in re.findall(r"\b\d{1,3}(?:,\d{3})+\b", text)}
    assert "Refused (<code>)" in text
    assert "full workflow instructions" not in text


# ---------------------------------------------------------------------------
# The iterate run's models (#57)
# ---------------------------------------------------------------------------


def _modelled_now(model):
    """Return an assistant record produced by ``model``, made now."""
    return {"type": "assistant", "timestamp": _transcript_now(), "message": {"model": model}}


@pytest.mark.asyncio
async def test_sdlc_iterate_gate_should_record_the_models_and_render_them():
    """Test the gate records the approved models and the session's model.

    Given:
        No state.
    When:
        sdlc_iterate_gate is called with a sonnet reviewer and the agent's
        model named.
    Then:
        The state should record the reviewer sonnet, the default remediator
        and the session's model, and the return render them on a Models
        line that marks the reviewer model passed to each spawn and checked
        against transcripts, and the remediator recorded, not enforced.
    """
    # Act
    result = await sdlc_iterate_gate(
        40, approved_files=["src/**"], models={"reviewer": "sonnet"}, model="claude-opus-5-5"
    )

    # Assert
    state = load_state()
    assert state["models"] == {"reviewer": "sonnet", "remediator": "inherit"}
    assert state["session_model"] == "claude-opus-5-5"
    assert (
        "Models: reviewer sonnet (passed to each reviewer spawn, checked against transcripts), "
        "remediator inherit (recorded, not enforced); session model claude-opus-5-5" in result
    )


@pytest.mark.asyncio
async def test_sdlc_iterate_gate_should_render_an_inherited_reviewer_model_as_not_passed():
    """Test an inherited reviewer model is rendered as passing no model.

    Given:
        No state.
    When:
        sdlc_iterate_gate is called with the reviewer model inherit.
    Then:
        The Models line should say no model is passed and the reviewers run
        on the session's, and not that a model is passed to each spawn.
    """
    # Act
    result = await sdlc_iterate_gate(40, approved_files=["src/**"], models={"reviewer": "inherit"})

    # Assert
    assert "Models: reviewer inherit (no model passed; reviewers run on the session's), " in result
    assert "passed to each reviewer spawn" not in result


@pytest.mark.asyncio
async def test_sdlc_iterate_gate_should_take_the_models_from_the_config():
    """Test the gate's default models are the config's.

    Given:
        A user config setting iterate.models.reviewer to haiku, written after
        the server loaded.
    When:
        sdlc_iterate_gate is called without models.
    Then:
        The state should record the reviewer haiku.
    """
    # Arrange
    _with_iterate_config(models={"reviewer": "haiku"})

    # Act
    await sdlc_iterate_gate(40, approved_files=["src/**"])

    # Assert
    assert load_state()["models"] == {"reviewer": "haiku", "remediator": "inherit"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"models": {"reviewer": "gpt-5"}}, "'models.reviewer' must be one of"),
        ({"models": {"orchestrator": "opus"}}, "'models' has unknown keys: ['orchestrator']"),
        ({"model": "two words"}, "model must name the session's model"),
    ],
)
async def test_sdlc_iterate_gate_should_refuse_a_model_it_does_not_take(kwargs, message):
    """Test an unknown model setting is refused and nothing is recorded.

    Given:
        No state.
    When:
        sdlc_iterate_gate is called with an unknown model, an unknown models
        key or a session model that is no model name.
    Then:
        It should answer Gate not recorded, naming the problem, and write no
        state.
    """
    # Act
    result = await sdlc_iterate_gate(40, approved_files=["src/**"], **kwargs)

    # Assert
    assert result.startswith("Gate not recorded")
    assert message in result
    assert not STATE.exists()


@pytest.mark.asyncio
async def test_sdlc_iterate_gate_should_state_the_session_model_and_an_unenforced_remediator():
    """Test the gate says the remediator setting is recorded, not enforced.

    Given:
        No state and no readable transcript.
    When:
        sdlc_iterate_gate is called with the remediator haiku and the agent's
        model named opus.
    Then:
        It should state the session's model as named, that the remediator is
        recorded and not enforced, that haiku will not take effect and
        remediation runs on opus, and to ask only if that is not the model
        the approved plan stated.
    """
    # Act
    result = await sdlc_iterate_gate(
        40, approved_files=["src/**"], models={"remediator": "haiku"}, model="opus"
    )

    # Assert
    line = next(line for line in result.splitlines() if line.startswith("Session model:"))
    assert line.startswith("Session model: opus (as you named it).")
    assert "The remediator model (haiku) is recorded, not enforced" in line
    assert "Note: remediator haiku will not take effect; remediation runs on opus." in line
    assert "If that is not the model the approved plan stated, tell the user and ask whether to proceed." in line


@pytest.mark.asyncio
async def test_sdlc_iterate_gate_should_read_the_session_model_from_the_transcript():
    """Test the transcript's model wins over a named one.

    Given:
        A session whose transcript records claude-sonnet-5-5.
    When:
        sdlc_iterate_gate is called with that session, the remediator sonnet
        and the model named opus.
    Then:
        It should name the transcript's model, from the transcript, and not
        say the remediator will not take effect.
    """
    # Arrange
    _transcript_append(_gate_call(), _modelled_now("claude-sonnet-5-5"))

    # Act
    result = await sdlc_iterate_gate(
        40,
        approved_files=["src/**"],
        models={"remediator": "sonnet"},
        session_id=_SESSION_ID,
        model="opus",
    )

    # Assert
    assert "Session model: claude-sonnet-5-5 (from the session transcript)." in result
    assert "will not take effect" not in result


@pytest.mark.asyncio
async def test_sdlc_iterate_gate_should_say_when_the_session_model_is_unknown():
    """Test an unknown session model is said, with an inherited remediator not flagged.

    Given:
        No state, no transcript and no model passed.
    When:
        sdlc_iterate_gate is called.
    Then:
        It should say the session's model is unknown and why, and not say
        the remediator will not take effect.
    """
    # Act
    result = await sdlc_iterate_gate(40, approved_files=["src/**"])

    # Assert
    assert "Session model: unknown (no readable transcript and no `model` passed)." in result
    assert "will not take effect" not in result


@pytest.mark.asyncio
async def test_sdlc_iterate_gate_should_not_assert_a_remediator_mismatch_it_cannot_check():
    """Test an unknown session model makes the remediator check unknown, not failed.

    Given:
        No state, no transcript and no model passed.
    When:
        sdlc_iterate_gate is called with the remediator opus.
    Then:
        It should say whether opus takes effect cannot be checked and ask
        for `model=`, and not say it will not take effect.
    """
    # Act
    result = await sdlc_iterate_gate(40, approved_files=["src/**"], models={"remediator": "opus"})

    # Assert
    line = next(line for line in result.splitlines() if line.startswith("Session model:"))
    assert line.startswith("Session model: unknown (no readable transcript and no `model` passed).")
    assert "whether remediator opus takes effect cannot be checked; pass `model=`" in line
    assert "will not take effect" not in line


@pytest.mark.asyncio
async def test_sdlc_iterate_gate_should_amend_the_models_at_a_resume():
    """Test a resume's gate call changes only the model it names.

    Given:
        A run gated with the reviewer sonnet.
    When:
        sdlc_iterate_gate is called again with only the reviewer opus.
    Then:
        The state should record the reviewer opus and keep the approved
        file set.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"], models={"reviewer": "sonnet"})

    # Act
    await sdlc_iterate_gate(40, models={"reviewer": "opus"})

    # Assert
    state = load_state()
    assert state["models"]["reviewer"] == "opus"
    assert state["approved_files"] == ["src/**"]
    assert state["history"][-1]["changed"] == {"reviewer_model": "opus"}


async def _iterate_dispatch(mocker):
    """Dispatch a fresh iterate PR round for issue #40 and return its token."""
    mocker.patch.object(pr_state, "closing_issue", lambda pr_number: 40)
    return _round_token(await sdlc_review(pr_number=45, iterate=True))


@pytest.mark.asyncio
async def test_sdlc_review_register_should_append_the_runs_reviewer_model_in_iterate_mode(mocker):
    """Test registration hands the reviewer model over just before the spawn.

    Given:
        A run gated with the reviewer sonnet, and a fresh iterate round.
    When:
        sdlc_review_register is called.
    Then:
        It should carry the register phase's model rule and a
        `Reviewer model: sonnet` directive after the registration.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"], models={"reviewer": "sonnet"})
    token = await _iterate_dispatch(mocker)

    # Act
    result = await _registered(token)

    # Assert
    assert "Reviewer model: sonnet\n" in result
    assert result.index("Registered 1 reviewer(s)") < result.index("Reviewer model: sonnet\n")
    assert "pass `<m>` as the Agent call's `model` on every reviewer spawn" in result
    assert "<!-- iterate:" not in result and "<!-- rereview:" not in result


@pytest.mark.asyncio
async def test_sdlc_review_register_should_read_the_reviewer_model_from_the_config_without_a_run(mocker):
    """Test a round with no run state takes the config's reviewer model.

    Given:
        A user config setting iterate.models.reviewer to fable, and no state.
    When:
        A fresh iterate round is registered.
    Then:
        It should append `Reviewer model: fable`.
    """
    # Arrange
    _with_iterate_config(models={"reviewer": "fable"})
    token = await _iterate_dispatch(mocker)

    # Act
    result = await _registered(token)

    # Assert
    assert "Reviewer model: fable" in result


@pytest.mark.asyncio
async def test_sdlc_review_register_should_not_name_a_model_outside_iterate_mode():
    """Test an ordinary round's registration is unchanged.

    Given:
        A fresh paths-mode round dispatched without iterate.
    When:
        sdlc_review_register is called.
    Then:
        It should begin with the registration and name no reviewer model.
    """
    # Arrange
    token = await _dispatched()

    # Act
    result = await _registered(token)

    # Assert
    assert result.startswith("Registered 1 reviewer(s)")
    assert "Reviewer model" not in result


@pytest.mark.asyncio
async def test_sdlc_review_register_should_append_the_reviewer_model_on_an_iterate_rereview(tmp_path, mocker):
    """Test an iterate re-review's registration names the model too.

    Given:
        A run gated with the reviewer haiku whose round 1 was recorded, and
        an iterate `--verify` round over it.
    When:
        sdlc_review_register is called.
    Then:
        It should carry `Reviewer model: haiku` and the re-review protocol.
    """
    # Arrange
    mocker.patch.object(pr_state, "closing_issue", lambda pr_number: 40)
    await sdlc_iterate_gate(40, approved_files=["src/**"], models={"reviewer": "haiku"})
    await sdlc_iterate_round(40, write_round(tmp_path, round=1))
    token = _round_token(await sdlc_review(pr_number=45, verify=1, iterate=True))

    # Act
    result = await _registered(token)

    # Assert
    assert "Reviewer model: haiku\n" in result
    assert "the re-review protocol" in result


@pytest.mark.asyncio
async def test_sdlc_review_finalize_should_name_the_reviewer_model_only_in_iterate_mode(mocker):
    """Test the Composition line's model arrives with phase 3, in iterate mode only.

    Given:
        A run gated with the reviewer sonnet, and two PR rounds dispatched
        with and without iterate.
    When:
        Each is registered, consolidated and finalized.
    Then:
        Only the iterate finalize return should carry `Reviewer model:
        sonnet` and the Composition rule's ` on <m>`.
    """
    # Arrange
    mocker.patch.object(pr_state, "closing_issue", lambda pr_number: 40)
    await sdlc_iterate_gate(40, approved_files=["src/**"], models={"reviewer": "sonnet"})

    # Act
    plain = await _finalize(await sdlc_review(pr_number=45))
    looped = await _finalize(await sdlc_review(pr_number=45, iterate=True))

    # Assert
    assert "Reviewer model: sonnet" in looped.splitlines()
    assert "Follow each role stem with ` on <m>`" in looped
    assert "Reviewer model" not in plain
    assert "Follow each role stem with ` on <m>`" not in plain


@pytest.mark.asyncio
async def test_sdlc_review_finalize_should_name_the_reviewer_model_fixed_at_registration(mocker):
    """Test a gate amendment mid-round does not change the model the round records.

    Given:
        A run gated with the reviewer sonnet and a fresh iterate round
        registered under it.
    When:
        The gate is amended to the reviewer opus and the round is
        consolidated and finalized.
    Then:
        The finalize return should name `Reviewer model: sonnet`, the model
        the reviewers were spawned on.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"], models={"reviewer": "sonnet"})
    token = await _iterate_dispatch(mocker)
    await _registered(token)
    await sdlc_iterate_gate(40, models={"reviewer": "opus"})
    await sdlc_review_consolidate(token)

    # Act
    result = await sdlc_review_finalize(token)

    # Assert
    assert "Reviewer model: sonnet" in result.splitlines()
    assert "Reviewer model: opus" not in result


@pytest.mark.asyncio
async def test_sdlc_iterate_round_should_record_the_rounds_models_and_note_a_mismatch(tmp_path):
    """Test a recorded round carries its models, checked against the transcripts.

    Given:
        A run gated in a session whose transcript records claude-opus-5-5
        and whose `general-purpose-1` reviewer subagent ran on
        claude-opus-5-5, and a round-1 document naming `general-purpose` on
        sonnet.
    When:
        sdlc_iterate_round is called with it.
    Then:
        The round should record the reviewer under the opus it ran on, the
        consolidator opus from the transcripts and no remediator, and the
        return should note the reviewer that ran on another model.
    """
    # Arrange
    _transcript_append(_gate_call())
    await sdlc_iterate_gate(40, approved_files=["src/**"], session_id=_SESSION_ID)
    main = _transcript_append(_modelled_now("claude-opus-5-5"))
    subagent = main.with_suffix("") / "subagents" / "agent-a.jsonl"
    subagent.parent.mkdir(parents=True)
    subagent.write_text(json.dumps(_modelled_now("claude-opus-5-5")) + "\n")
    subagent.with_suffix(".meta.json").write_text(json.dumps({"name": "general-purpose-1"}))
    path = write_round(tmp_path, round=1)
    document = Path(path)
    document.write_text(
        document.read_text().replace(
            "Header prose.",
            "Composition: `1` reviewer(s) per role across role(s) `general-purpose` on sonnet (1 total).",
        )
    )

    # Act
    result = await sdlc_iterate_round(40, path, tokens_used=10)

    # Assert
    models = load_state()["rounds"][-1]["models"]
    assert models["reviewers"] == {"general-purpose": "opus"}
    assert (models["consolidator"], models["remediator"], models["source"]) == ("opus", None, "transcripts")
    assert (
        "Note: a general-purpose reviewer ran on claude-opus-5-5, not sonnet: the Agent call's model did not take effect"
        in result.splitlines()
    )


# ---------------------------------------------------------------------------
# Hands-off mode and per-run overrides (#76)
# ---------------------------------------------------------------------------

CFG = guides.load_package_default()["iterate"]["max-remediation-lines"]

_AUTO_ACCEPT_ARGS = dict(kind="unexpected-skill", id="test", decision="resolved", rationale="r")


@pytest.mark.asyncio
async def test_sdlc_iterate_should_show_the_overrides_beside_the_config_on_a_fresh_start():
    """Test a fresh start applies the overrides and shows each beside the config.

    Given:
        No iterate state for the issue.
    When:
        sdlc_iterate is called with a max-remediation-lines override of 400.
    Then:
        It should name the override beside the config value, inject caps
        carrying 400 and the config's other values, and write no state.
    """
    # Act
    result = await sdlc_iterate(40, overrides={"max-remediation-lines": 400})

    # Assert
    expected = (
        f"Iterate overrides: max-remediation-lines 400 (config {CFG}); state them in the "
        "plan, then pass overrides={…} to sdlc_iterate_gate"
    )
    assert expected in result.splitlines()
    caps = json.loads(re.search(r"^Iterate caps: (.*)$", result, re.MULTILINE).group(1))
    assert caps == {**guides.load_package_default()["iterate"], "max-remediation-lines": 400}
    assert not STATE.exists()


@pytest.mark.asyncio
async def test_sdlc_iterate_should_ask_for_the_hands_off_yes_on_a_fresh_start():
    """Test a fresh start asks for the explicit yes hands-off mode needs.

    Given:
        No iterate state for the issue.
    When:
        sdlc_iterate is called with auto_accept=True.
    Then:
        It should carry an `Auto-accept: requested` line naming the gate
        argument, no overrides line, and write no state.
    """
    # Act
    result = await sdlc_iterate(40, auto_accept=True)

    # Assert
    line = re.search(r"^Auto-accept: requested —.*$", result, re.MULTILINE)
    assert line is not None
    assert "auto_accept=True to sdlc_iterate_gate" in line.group(0)
    assert not re.search(r"^Iterate overrides:", result, re.MULTILINE)
    assert not STATE.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "overrides, fragment",
    [
        ({"push": "never"}, "pass push to sdlc_iterate_gate"),
        ({"nope": 1}, "unknown keys: ['nope']"),
    ],
)
async def test_sdlc_iterate_should_refuse_to_start_on_an_invalid_override(overrides, fragment):
    """Test a fresh start refuses an override the config would refuse.

    Given:
        No iterate state, and an override that is a gate answer or unknown.
    When:
        sdlc_iterate is called with it.
    Then:
        It should refuse to start, naming the problem, and write no state.
    """
    # Act
    result = await sdlc_iterate(40, overrides=overrides)

    # Assert
    assert result.startswith("Cannot start an iterate run for #40: overrides:")
    assert fragment in result
    assert not STATE.exists()


@pytest.mark.asyncio
async def test_sdlc_iterate_should_note_that_gate_answers_are_amended_through_the_gate_on_resume():
    """Test a resume does not take auto_accept or overrides itself.

    Given:
        A gated run escalated on max-rounds.
    When:
        sdlc_iterate is called with resume=True, auto_accept=True and a
        max-rounds override.
    Then:
        It should note that both are amended through the gate, and leave
        the state's hands-off flag, overrides and max-rounds cap unchanged.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])
    await sdlc_iterate_record(40, event="escalate", reason="max-rounds", resume_step="remediate")
    before = load_state()["caps"]["max-rounds"]

    # Act
    result = await sdlc_iterate(40, resume=True, auto_accept=True, overrides={"max-rounds": 9})

    # Assert
    assert (
        "Note: auto_accept and overrides are gate answers; at a resume, amend them with sdlc_iterate_gate"
        in result
    )
    state = load_state()
    assert not state.get("auto_accept")
    assert state.get("overrides", {}) == {}
    assert state["caps"]["max-rounds"] == before


@pytest.mark.asyncio
async def test_sdlc_iterate_gate_should_record_hands_off_mode_on_an_explicit_yes():
    """Test the gate records hands-off mode when the user said yes.

    Given:
        No iterate state.
    When:
        sdlc_iterate_gate is called with auto_accept=True.
    Then:
        It should record the gate, show the `Hands-off: on` line, and save
        the flag, an empty decision list and the flag in the gate's
        history entry.
    """
    # Act
    result = await sdlc_iterate_gate(40, approved_files=["src/**"], auto_accept=True)

    # Assert
    assert result.startswith("Gate recorded")
    assert re.search(r"^Hands-off: on \(auto-accept, approved at the gate\)$", result, re.MULTILINE)
    state = load_state()
    assert state["auto_accept"] is True
    assert state["auto_accepted"] == []
    assert state["history"][0]["event"] == "gate"
    assert state["history"][0]["auto_accept"] is True


@pytest.mark.asyncio
async def test_sdlc_iterate_gate_should_show_neither_hands_off_nor_overrides_by_default():
    """Test an ordinary gate carries no hands-off or override trace.

    Given:
        No iterate state.
    When:
        sdlc_iterate_gate is called without auto_accept or overrides.
    Then:
        Neither the `Hands-off:` nor the `Overrides (this run):` line should
        appear, and the state and its gate entry should record neither.
    """
    # Act
    result = await sdlc_iterate_gate(40, approved_files=["src/**"])

    # Assert
    assert not re.search(r"^Hands-off:", result, re.MULTILINE)
    assert not re.search(r"^Overrides \(this run\):", result, re.MULTILINE)
    state = load_state()
    assert not state["auto_accept"]
    assert state["overrides"] == {}
    assert "auto_accept" not in state["history"][0]
    assert "overrides" not in state["history"][0]


@pytest.mark.asyncio
async def test_sdlc_iterate_gate_should_record_the_overrides_and_show_each_beside_the_config():
    """Test the gate applies, records and shows a run's overrides.

    Given:
        No iterate state.
    When:
        sdlc_iterate_gate is called with a max-remediation-lines override of
        400.
    Then:
        It should show the override beside the config value, and the state
        should record it, carry it in its caps beside the config's other
        caps, and record it in the gate's history entry.
    """
    # Act
    result = await sdlc_iterate_gate(
        40, approved_files=["src/**"], overrides={"max-remediation-lines": 400}
    )

    # Assert
    assert re.search(
        rf"^Overrides \(this run\): max-remediation-lines 400 \(config {CFG}\)$", result, re.MULTILINE
    )
    state = load_state()
    config = guides.load_package_default()["iterate"]
    assert state["overrides"] == {"max-remediation-lines": 400}
    assert state["caps"]["max-remediation-lines"] == 400
    for key, value in state["caps"].items():
        if key != "max-remediation-lines" and key in config:
            assert value == config[key], key
    assert state["history"][0]["overrides"] == {"max-remediation-lines": 400}


@pytest.mark.asyncio
@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("bad", [{"push": "never"}, {"max-rounds": 0}])
async def test_sdlc_iterate_gate_should_refuse_an_invalid_override(existing, bad):
    """Test the gate refuses an invalid override and changes nothing.

    Given:
        Either no state or a recorded gate, and an override that is a gate
        answer or out of range.
    When:
        sdlc_iterate_gate is called with it.
    Then:
        It should answer `Gate not recorded: overrides:`, writing no state
        on a first call and leaving an existing state byte for byte.
    """
    # Arrange
    before = None
    if existing:
        await sdlc_iterate_gate(40, approved_files=["src/**"])
        before = STATE.read_text()

    # Act
    result = await sdlc_iterate_gate(
        40, approved_files=None if existing else ["src/**"], overrides=bad
    )

    # Assert
    assert result.startswith("Gate not recorded: overrides:")
    if existing:
        assert STATE.read_text() == before
    else:
        assert not STATE.exists()


@pytest.mark.asyncio
async def test_sdlc_iterate_gate_should_amend_hands_off_mode_at_a_resume():
    """Test a later gate call turns hands-off mode on as an amendment.

    Given:
        A run gated without auto_accept.
    When:
        sdlc_iterate_gate is called with only auto_accept=True.
    Then:
        The state should be hands-off, record an amend event and keep the
        approved files, and the reply should show the `Hands-off: on` line.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])

    # Act
    result = await sdlc_iterate_gate(40, auto_accept=True)

    # Assert
    state = load_state()
    assert state["auto_accept"] is True
    assert state["history"][-1]["event"] == "amend"
    assert state["approved_files"] == ["src/**"]
    assert re.search(r"^Hands-off: on \(auto-accept, approved at the gate\)$", result, re.MULTILINE)


@pytest.mark.asyncio
async def test_sdlc_iterate_gate_should_replace_the_overrides_at_an_amendment():
    """Test an amendment replaces the run's overrides.

    Given:
        A run gated with a max-remediation-lines override of 400.
    When:
        sdlc_iterate_gate is called with an override of 300.
    Then:
        The cap and the recorded overrides should be 300, recorded as an
        amend event.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"], overrides={"max-remediation-lines": 400})

    # Act
    await sdlc_iterate_gate(40, overrides={"max-remediation-lines": 300})

    # Assert
    state = load_state()
    assert state["caps"]["max-remediation-lines"] == 300
    assert state["overrides"] == {"max-remediation-lines": 300}
    assert state["history"][-1]["event"] == "amend"


@pytest.mark.asyncio
async def test_sdlc_iterate_gate_should_fall_back_to_the_config_when_an_override_is_cleared():
    """Test clearing the overrides restores the config's cap.

    Given:
        A run gated with a max-remediation-lines override of 400.
    When:
        sdlc_iterate_gate is called with overrides={}.
    Then:
        The state should record no overrides, its cap should be the
        config's, and the reply should show no overrides line.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"], overrides={"max-remediation-lines": 400})

    # Act
    result = await sdlc_iterate_gate(40, overrides={})

    # Assert
    state = load_state()
    assert state["overrides"] == {}
    assert state["caps"]["max-remediation-lines"] == CFG
    assert not re.search(r"^Overrides \(this run\):", result, re.MULTILINE)


@pytest.mark.asyncio
async def test_sdlc_iterate_should_keep_an_override_across_a_resume_and_not_report_it_changed():
    """Test a config edit does not displace a run's override at a resume.

    Given:
        A run gated with a max-remediation-lines override of 400 and
        escalated, after which the config sets that cap to 250.
    When:
        sdlc_iterate is called with resume=True.
    Then:
        It should not report the cap changed, inject and save 400, and show
        the override beside the config's new value.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"], overrides={"max-remediation-lines": 400})
    await sdlc_iterate_record(40, event="escalate", reason="max-rounds", resume_step="remediate")
    _with_iterate_config(**{"max-remediation-lines": 250})

    # Act
    result = await sdlc_iterate(40, resume=True)

    # Assert
    changed = re.search(r"^Caps changed at this resume:.*$", result, re.MULTILINE)
    assert changed is None or "max-remediation-lines" not in changed.group(0)
    caps = json.loads(re.search(r"^Iterate caps: (.*)$", result, re.MULTILINE).group(1))
    assert caps["max-remediation-lines"] == 400
    assert re.search(
        r"^Overrides \(this run\): max-remediation-lines 400 \(config 250\)$", result, re.MULTILINE
    )
    assert load_state()["caps"]["max-remediation-lines"] == 400


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["kind", "id", "decision", "rationale"])
async def test_sdlc_iterate_record_should_name_every_auto_accept_argument_when_one_is_missing(missing):
    """Test an auto-accept event missing any argument is refused, naming all four.

    Given:
        A hands-off run, and the auto-accept arguments with one left out.
    When:
        sdlc_iterate_record is called with event="auto-accept".
    Then:
        It should refuse as missing-arguments naming kind, id, decision and
        rationale, and leave the state unchanged.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"], auto_accept=True)
    before = STATE.read_bytes()
    kwargs = {k: v for k, v in _AUTO_ACCEPT_ARGS.items() if k != missing}

    # Act
    with pytest.raises(server.Refusal) as refused:
        await sdlc_iterate_record(40, event="auto-accept", **kwargs)

    # Assert
    assert refused.value.code == "missing-arguments"
    assert refused.value.subject == "An auto-accept event needs kind, id, decision and rationale."
    assert STATE.read_bytes() == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind, decision",
    [("frozen-judge", "accepted"), ("max-rounds", "accepted"), ("scope", "applied")],
)
async def test_sdlc_iterate_record_should_refuse_a_cap_or_the_frozen_judge_as_an_auto_accept_kind(
    kind, decision
):
    """Test hands-off mode resolves only its own kinds and decisions.

    Given:
        A hands-off run.
    When:
        sdlc_iterate_record records an auto-accept whose kind is the frozen
        judge or a cap, or whose decision its kind does not take.
    Then:
        It should refuse as invalid-arguments saying the frozen judge and
        the caps are not kinds, and record no decision.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"], auto_accept=True)

    # Act
    with pytest.raises(server.Refusal) as refused:
        await sdlc_iterate_record(
            40, event="auto-accept", kind=kind, id="x", decision=decision, rationale="r"
        )

    # Assert
    assert refused.value.code == "invalid-arguments"
    assert "the frozen judge and the caps are not kinds" in str(refused.value)
    assert load_state()["auto_accepted"] == []


@pytest.mark.asyncio
async def test_sdlc_iterate_record_should_refuse_an_auto_accept_on_a_run_that_is_not_hands_off():
    """Test a run gated without auto_accept records no hands-off decision.

    Given:
        A run gated without auto_accept.
    When:
        sdlc_iterate_record records an unexpected-skill decision.
    Then:
        It should answer `Event not recorded: This run is not hands-off` and
        leave the state unchanged.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])
    before = STATE.read_bytes()

    # Act
    result = await sdlc_iterate_record(40, event="auto-accept", **_AUTO_ACCEPT_ARGS)

    # Assert
    assert result.startswith("Event not recorded: This run is not hands-off")
    assert STATE.read_bytes() == before


@pytest.mark.asyncio
async def test_sdlc_iterate_record_should_refuse_a_blank_rationale():
    """Test a decision with only whitespace for a rationale is refused.

    Given:
        A hands-off run.
    When:
        sdlc_iterate_record records a decision whose rationale is blank.
    Then:
        It should answer that a decision needs an id and a rationale.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"], auto_accept=True)

    # Act
    result = await sdlc_iterate_record(
        40, event="auto-accept", **{**_AUTO_ACCEPT_ARGS, "rationale": "   "}
    )

    # Assert
    assert result.startswith(
        "Event not recorded: An auto-accepted decision needs an id and a rationale."
    )


@pytest.mark.asyncio
async def test_sdlc_iterate_record_should_record_an_unexpected_skill_decision():
    """Test a hands-off run records how it resolved an unexpected skill.

    Given:
        A hands-off run.
    When:
        sdlc_iterate_record records an unexpected-skill decision whose
        rationale has runs of whitespace.
    Then:
        It should record the decision with its normalised rationale, round 0
        and a timestamp, add an auto-accept history entry, and keep the run
        running.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"], auto_accept=True)

    # Act
    result = await sdlc_iterate_record(
        40,
        event="auto-accept",
        kind="unexpected-skill",
        id="test",
        decision="resolved",
        rationale="ran  sdlc_test   instead",
    )

    # Assert
    assert result.startswith("recorded")
    state = load_state()
    entry = state["auto_accepted"][0]
    assert (entry["kind"], entry["id"], entry["decision"]) == ("unexpected-skill", "test", "resolved")
    assert entry["rationale"] == "ran sdlc_test instead"
    assert entry["round"] == 0
    assert entry["at"]
    last = state["history"][-1]
    assert last["event"] == "auto-accept"
    assert (last["kind"], last["id"], last["decision"]) == ("unexpected-skill", "test", "resolved")
    assert state["status"] == "running"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["no-remediation", "no-alternative"])
async def test_sdlc_iterate_record_should_record_a_written_remediation_for_a_gating_finding(tmp_path, kind):
    """Test a hands-off run records its own remediation for a gating finding.

    Given:
        A hands-off run whose round 1 left B1 gating.
    When:
        sdlc_iterate_record records a no-remediation or no-alternative
        decision applying a written remediation to B1.
    Then:
        It should record the decision under round 1.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"], auto_accept=True)
    await sdlc_iterate_round(40, write_round(tmp_path, round=1))

    # Act
    result = await sdlc_iterate_record(
        40,
        event="auto-accept",
        kind=kind,
        id="B1",
        decision="applied",
        rationale="Rename foo to bar via alias",
    )

    # Assert
    assert result.startswith("recorded")
    entry = load_state()["auto_accepted"][-1]
    assert entry["kind"] == kind
    assert entry["round"] == 1


@pytest.mark.asyncio
async def test_sdlc_iterate_round_should_still_stop_on_max_rounds_when_hands_off(tmp_path):
    """Test hands-off mode does not lift the max-rounds cap.

    Given:
        A hands-off run whose max-rounds is 1, and a round-1 document with a
        blocking finding.
    When:
        sdlc_iterate_round is called.
    Then:
        It should answer stop: max-rounds rather than an auto-accept, and
        save the run escalated on max-rounds.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"], auto_accept=True)
    edit_state(caps={**load_state()["caps"], "max-rounds": 1})

    # Act
    result = await sdlc_iterate_round(40, write_round(tmp_path, round=1))

    # Assert
    assert result.startswith("stop: max-rounds")
    assert not result.startswith("AUTO-ACCEPT")
    state = load_state()
    assert state["status"] == "escalated"
    assert state["escalation"]["reason"] == "max-rounds"


# ---------------------------------------------------------------------------
# The residue lint and the rendered summary
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_sdlc_iterate_lint_should_check_a_body_for_ids_and_paths_only(tmp_path):
    """Test the PR body check lists the chain's ids and the run's paths, not phrases.

    Given:
        A run whose round 1 issued B1, and a body naming B1, the run's
        review directory and a listed phrase.
    When:
        sdlc_iterate_lint is called with the body.
    Then:
        It should list the id and the path hits with their lines.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])
    await sdlc_iterate_round(40, write_round(tmp_path, round=1))

    # Act
    result = await sdlc_iterate_lint(40, body="Fixes B1.\nSee .sdlc/reviews/issue-#40/.\nFixed per review.\n")

    # Assert
    assert result.splitlines() == [
        "2 hit(s):",
        "body:1: id `B1` — Fixes B1.",
        "body:2: path `.sdlc/reviews/issue-#40` — See .sdlc/reviews/issue-#40/.",
    ]


@pytest.mark.asyncio
async def test_sdlc_iterate_lint_should_answer_no_hits_for_a_clean_body(tmp_path):
    """Test a body naming no id and no path passes the check.

    Given:
        A run whose round 1 issued B1, and a body naming neither.
    When:
        sdlc_iterate_lint is called with the body.
    Then:
        It should answer "no hits".
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])
    await sdlc_iterate_round(40, write_round(tmp_path, round=1))

    # Act
    result = await sdlc_iterate_lint(40, body="Bounds the sum.\n")

    # Assert
    assert result == "no hits"


@pytest.mark.asyncio
async def test_sdlc_iterate_lint_should_record_nothing_for_a_body(tmp_path):
    """Test a body check leaves the run's state as it was.

    Given:
        A run whose round 1 issued B1, and a body naming B1.
    When:
        sdlc_iterate_lint is called with the body.
    Then:
        The state file should be unchanged.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])
    await sdlc_iterate_round(40, write_round(tmp_path, round=1))
    before = STATE.read_text()

    # Act
    await sdlc_iterate_lint(40, body="Fixes B1.\n")

    # Assert
    assert STATE.read_text() == before


@pytest.mark.asyncio
async def test_sdlc_iterate_lint_should_say_it_could_not_run_without_a_state():
    """Test a lint with no run to read says so rather than answering no hits.

    Given:
        No iterate state.
    When:
        sdlc_iterate_lint is called.
    Then:
        It should answer "Lint could not run:" with the reason.
    """
    # Act
    stateless = await sdlc_iterate_lint(40)

    # Assert
    assert stateless.startswith("Lint could not run: No iterate state")


@pytest.mark.asyncio
async def test_sdlc_iterate_summary_should_render_the_default_prose_from_the_ledger(tmp_path):
    """Test the summary renders every figure when the agent supplies no prose.

    Given:
        A run with one recorded round whose B1 gates.
    When:
        sdlc_iterate_summary is called without prose.
    Then:
        It should render the default prose with one round, one gating, the
        running status with no detail and the round's own line, and leave
        no token.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])
    await sdlc_iterate_round(40, write_round(tmp_path, round=1))

    # Act
    result = await sdlc_iterate_summary(40)

    # Assert
    assert result.startswith("Ended: running (none). Rounds run: 1. Findings closed: 0; rejected: 0.")
    assert "Remaining: 1 gating, 0 advisory debt, 0 incidental." in result
    lines = result.splitlines()
    assert lines[-2] == "Per round:"
    assert lines[-1].startswith("- round 1: 0 regression(s), 0 revert(s), 0 latent;")
    assert "{{" not in result


@pytest.mark.asyncio
async def test_sdlc_iterate_summary_should_render_the_agents_prose_byte_identically(tmp_path):
    """Test the same ledger, state and prose render the same bytes.

    Given:
        A run with one recorded round.
    When:
        sdlc_iterate_summary is called twice with the same prose.
    Then:
        Both answers should be identical and carry the figures.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])
    await sdlc_iterate_round(40, write_round(tmp_path, round=1))
    prose = "The loop ran {{rounds}} rounds and stopped {{condition}} with {{gating}} gating."

    # Act
    first = await sdlc_iterate_summary(40, prose=prose)
    second = await sdlc_iterate_summary(40, prose=prose)

    # Assert
    assert first == second == "The loop ran 1 rounds and stopped running with 1 gating."


@pytest.mark.asyncio
async def test_sdlc_iterate_summary_should_record_nothing(tmp_path):
    """Test rendering the summary leaves the run's state as it was.

    Given:
        A run with one recorded round.
    When:
        sdlc_iterate_summary is called with prose.
    Then:
        The state file should be unchanged.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])
    await sdlc_iterate_round(40, write_round(tmp_path, round=1))
    before = STATE.read_text()

    # Act
    await sdlc_iterate_summary(40, prose="The loop ran {{rounds}} rounds.")

    # Assert
    assert STATE.read_text() == before


@pytest.mark.asyncio
async def test_sdlc_iterate_summary_should_refuse_typed_counts_and_unknown_tokens(tmp_path):
    """Test prose that types a count or names an unknown token is refused, listing each.

    Given:
        A run with one recorded round, and prose typing "closed 12" and
        naming {{passes}}.
    When:
        sdlc_iterate_summary is called with it.
    Then:
        It should raise Refusal invalid-prose naming both, the tokens, and
        a retry call that always passes prose.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])
    await sdlc_iterate_round(40, write_round(tmp_path, round=1))

    # Act
    with pytest.raises(server.Refusal) as refused:
        await sdlc_iterate_summary(40, prose="We closed 12 over {{passes}}.")

    # Assert
    text = str(refused.value)
    assert refused.value.code == "invalid-prose"
    assert "typed count `closed 12`" in text and "unknown token `{{passes}}`" in text
    assert "{{token}}" in text and "advisory_debt" in text
    assert refused.value.next_call == (
        "sdlc_iterate_summary(40, prose=…) with every typed count in "
        "the draft replaced by its token, not only those listed"
    )


@pytest.mark.asyncio
async def test_sdlc_iterate_summary_should_count_every_problem_and_cut_none_mid_text(tmp_path):
    """Test a refusal with more problems than fit states the total and lists only whole problems.

    Given:
        A run with one recorded round, and prose typing thirty counts.
    When:
        sdlc_iterate_summary is called with it.
    Then:
        It should raise Refusal invalid-prose whose subject leads with
        "30 problem(s):", lists whole problems, ends "… and <m> more" with m
        the number not shown, and tells the agent to correct every typed
        count in the draft.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])
    await sdlc_iterate_round(40, write_round(tmp_path, round=1))
    prose = " ".join(f"We closed {n}." for n in range(100, 130))

    # Act
    with pytest.raises(server.Refusal) as refused:
        await sdlc_iterate_summary(40, prose=prose)

    # Assert
    subject = refused.value.subject
    assert len(subject) <= server.Refusal.SUBJECT_LIMIT
    assert subject.startswith("30 problem(s): ")
    listed, _, more = subject.removeprefix("30 problem(s): ").rpartition("; … and ")
    shown = listed.split("; ")
    assert all(re.fullmatch(r"line 1: typed count `closed 1\d\d` — .*", p) for p in shown), shown
    assert more == f"{30 - len(shown)} more"
    assert "every typed count in the draft" in refused.value.next_call


@pytest.mark.asyncio
async def test_sdlc_iterate_summary_should_say_it_was_not_rendered_when_a_round_document_cannot_be_read(tmp_path):
    """Test a summary whose recorded round document is gone states no figure.

    Given:
        A run with one recorded round whose document has been deleted.
    When:
        sdlc_iterate_summary is called.
    Then:
        It should answer "Summary not rendered:" naming the document, with
        no rendered figure.
    """
    # Arrange
    await sdlc_iterate_gate(40, approved_files=["src/**"])
    await sdlc_iterate_round(40, write_round(tmp_path, round=1))
    document = load_state()["rounds"][0]["document"]
    Path(document).unlink()

    # Act
    result = await sdlc_iterate_summary(40)

    # Assert
    assert result == f"Summary not rendered: round document {document} cannot be read"


@pytest.mark.asyncio
async def test_sdlc_iterate_summary_should_say_it_was_not_rendered_without_a_run():
    """Test a summary of no run says so rather than rendering zeros.

    Given:
        No iterate state.
    When:
        sdlc_iterate_summary is called.
    Then:
        It should answer "Summary not rendered:" with the reason.
    """
    # Act
    result = await sdlc_iterate_summary(40)

    # Assert
    assert result.startswith("Summary not rendered: No iterate state")


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["sdlc_iterate_lint", "sdlc_iterate_summary"])
async def test_list_tools_should_list_the_lint_and_the_summary_read_only(name):
    """Test both new loop tools are listed and record nothing.

    Given:
        The server's registered tools.
    When:
        The listing is read.
    Then:
        The tool should be listed with the read-only hint.
    """
    # Act
    hints = {t["name"]: t["annotations"] for t in await _listing()}

    # Assert
    assert hints[name].get("readOnlyHint") is True


# ---------------------------------------------------------------------------
# sdlc_review_overview
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [{}, {"pr_number": 10, "paths": ["src/a.py"]}])
async def test_sdlc_review_overview_should_refuse_anything_but_exactly_one_target(target):
    """Test the overview takes one target, as sdlc_review does.

    Given:
        Neither a PR number nor paths, or both.
    When:
        sdlc_review_overview is called.
    Then:
        It should refuse as `one-target`.
    """
    # Act
    with pytest.raises(server.Refusal) as refused:
        await sdlc_review_overview(**target)

    # Assert
    assert refused.value.code == "one-target"


@pytest.mark.asyncio
async def test_sdlc_review_overview_should_not_render_for_a_pr_that_closes_no_issue(mocker):
    """Test a PR with no review directory is answered, not refused.

    Given:
        closing_issue returns None for PR 10.
    When:
        sdlc_review_overview(pr_number=10) is called.
    Then:
        It should answer `Overview not rendered:` naming the PR.
    """
    # Arrange
    mocker.patch.object(pr_state, "closing_issue", lambda pr_number: None)

    # Act
    result = await sdlc_review_overview(pr_number=10)

    # Assert
    assert result == "Overview not rendered: PR #10 closes no issue, so it has no review directory"


@pytest.mark.asyncio
async def test_sdlc_review_overview_should_not_render_when_gh_is_unavailable(mocker):
    """Test an unreachable gh is reported as gh, not as a property of the PR.

    Given:
        closing_issue raises GhUnavailable.
    When:
        sdlc_review_overview(pr_number=10) is called.
    Then:
        It should answer `Overview not rendered:`, naming the error and the
        gh remedy, and not say the PR closes no issue.
    """
    # Arrange
    def unavailable(pr_number):
        raise GhUnavailable("gh not found")

    mocker.patch.object(pr_state, "closing_issue", unavailable)

    # Act
    result = await sdlc_review_overview(pr_number=10)

    # Assert
    assert result == (
        "Overview not rendered: the closing issue of PR #10 could not be resolved: gh not found "
        "(install or authenticate gh, or pass paths=…)"
    )
    assert "closes no issue" not in result


@pytest.mark.asyncio
async def test_sdlc_review_overview_should_not_render_without_a_review(mocker):
    """Test an issue with no review on disk is answered, not refused.

    Given:
        PR 10 closing issue 7, which has no review document.
    When:
        sdlc_review_overview(pr_number=10) is called.
    Then:
        It should answer `Overview not rendered:` naming the directory.
    """
    # Arrange
    mocker.patch.object(pr_state, "closing_issue", lambda pr_number: 7)

    # Act
    result = await sdlc_review_overview(pr_number=10)

    # Assert
    assert result == "Overview not rendered: no review under .sdlc/reviews/issue-#7/"


@pytest.mark.asyncio
async def test_sdlc_review_overview_should_not_render_a_review_with_no_round(tmp_path, mocker):
    """Test a named review with nothing on disk is answered, not raised.

    Given:
        Issue 7 with review 1 on disk, and review 3 named explicitly.
    When:
        sdlc_review_overview(pr_number=10, review=3) is called.
    Then:
        It should answer `Overview not rendered:` naming review 3, and write
        no page.
    """
    # Arrange
    mocker.patch.object(pr_state, "closing_issue", lambda pr_number: 7)
    write_review_doc(tmp_path, ".sdlc/reviews/issue-#7", 1)

    # Act
    result = await sdlc_review_overview(pr_number=10, review=3)

    # Assert
    assert result.startswith("Overview not rendered: review 3 has no round")
    assert not list((tmp_path / ".sdlc/reviews/issue-#7").rglob("overview.html"))


@pytest.mark.asyncio
async def test_sdlc_review_overview_should_not_render_a_target_in_the_flat_layout(tmp_path, mocker):
    """Test a target still holding a flat-layout review is answered with the migration.

    Given:
        Issue 7's review directory holding a flat review-7.md.
    When:
        sdlc_review_overview(pr_number=10) is called.
    Then:
        It should answer `Overview not rendered:` naming the migration
        command, and write no page.
    """
    # Arrange
    mocker.patch.object(pr_state, "closing_issue", lambda pr_number: 7)
    target = tmp_path / ".sdlc/reviews/issue-#7"
    target.mkdir(parents=True)
    (target / "review-7.md").write_text("# a flat round\n")

    # Act
    result = await sdlc_review_overview(pr_number=10)

    # Assert
    assert result.startswith("Overview not rendered: ")
    assert pr_state.MIGRATE_COMMAND in result
    assert not list(target.rglob("overview.html"))


@pytest.mark.asyncio
async def test_sdlc_review_overview_should_render_the_latest_review_by_default(tmp_path, mocker):
    """Test the review defaults to the latest in the directory.

    Given:
        Issue 7 with reviews 1 and 2, review 2 in two rounds.
    When:
        sdlc_review_overview(pr_number=10) is called with no review.
    Then:
        It should write `review-2/overview.html` and reply with its path and one
        line per round of review 2.
    """
    # Arrange
    mocker.patch.object(pr_state, "closing_issue", lambda pr_number: 7)
    write_review_doc(tmp_path, ".sdlc/reviews/issue-#7", 1)
    write_review_doc(tmp_path, ".sdlc/reviews/issue-#7", 2)
    write_review_doc(tmp_path, ".sdlc/reviews/issue-#7", 2, round=2)

    # Act
    result = await sdlc_review_overview(pr_number=10)

    # Assert
    lines = result.splitlines()
    assert lines[0] == "Overview: .sdlc/reviews/issue-#7/review-2/overview.html"
    assert lines[2] == "Rounds:"
    assert [line.split(":")[0] for line in lines[3:]] == ["- round 1", "- round 2"]
    assert (tmp_path / ".sdlc/reviews/issue-#7/review-2/overview.html").is_file()
    assert not (tmp_path / ".sdlc/reviews/issue-#7/review-1/overview.html").exists()


@pytest.mark.asyncio
async def test_sdlc_review_overview_should_render_a_paths_review_under_its_slug(tmp_path):
    """Test paths mode resolves the directory as sdlc_review does.

    Given:
        A paths-mode review of `src/sdlc/role-guides/aie.md`, written under
        the `aie` slug.
    When:
        sdlc_review_overview(paths=[that path]) is called.
    Then:
        It should write the page under `.sdlc/reviews/aie/` with no issue in
        its title.
    """
    # Arrange
    write_review_doc(tmp_path, ".sdlc/reviews/aie", 1)

    # Act
    result = await sdlc_review_overview(paths=["src/sdlc/role-guides/aie.md"])

    # Assert
    assert result.splitlines()[0] == "Overview: .sdlc/reviews/aie/review-1/overview.html"
    page = (tmp_path / ".sdlc/reviews/aie/review-1/overview.html").read_text()
    assert "<title>Review 1: findings overview</title>" in page


@pytest.mark.asyncio
async def test_sdlc_review_overview_should_not_render_with_an_unreadable_config(tmp_path, mocker):
    """Test a malformed project config is answered, not raised.

    Given:
        A review on disk and a `.sdlc/config.json` that is not JSON.
    When:
        sdlc_review_overview(pr_number=10) is called.
    Then:
        It should answer `Overview not rendered:` with the config error.
    """
    # Arrange
    mocker.patch.object(pr_state, "closing_issue", lambda pr_number: 7)
    write_review_doc(tmp_path, ".sdlc/reviews/issue-#7", 1)
    (tmp_path / ".sdlc/config.json").write_text("{ not json")

    # Act
    result = await sdlc_review_overview(pr_number=10)

    # Assert
    assert result.startswith("Overview not rendered: Malformed JSON")


@pytest.mark.asyncio
async def test_list_tools_should_list_the_overview_as_idempotent():
    """Test the overview tool is listed as a repeatable write.

    Given:
        The server's registered tools.
    When:
        The listing is read.
    Then:
        `sdlc_review_overview` should be listed idempotent and not
        read-only, since it writes the page.
    """
    # Act
    hints = {t["name"]: t["annotations"] for t in await _listing()}

    # Assert
    assert hints["sdlc_review_overview"].get("idempotentHint") is True
    assert hints["sdlc_review_overview"].get("readOnlyHint") is not True
