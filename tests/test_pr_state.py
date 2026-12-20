"""Tests for sdlc.pr_state — gh wrappers and PR-state dispatch."""

import dataclasses
import json
import re
import shutil
import string
import subprocess
import tempfile
import textwrap
from pathlib import Path

import pytest
from hypothesis import HealthCheck, assume, example, given, settings
from hypothesis import strategies as st

from sdlc import dispatch_record, pr_state
from sdlc.server import REVIEW_TEMPLATE_PATH
from sdlc.pr_state import (
    BASES,
    Finding,
    Findings,
    GhUnavailable,
    RETURN_LIMIT,
    PrContext,
    ReviewFinding,
    ReviewFindings,
    basis_may_gate,
    deferrals,
    finding_gates,
    gates,
    is_deferral,
    may_report_clean,
    parse_review_document,
    render_findings,
    render_outline,
    resolve_repo,
)
from skill_text import taxonomy_block


def _review_document(blocking="", advisory="", incidental=None):
    """Build a minimal review-document markdown body with the given tiers.

    ``blocking``, ``advisory`` and ``incidental`` are pre-rendered finding
    blocks (already dedented); each is dropped under its severity tier
    heading. ``incidental`` defaults to ``None``, which omits the Tier 3
    section entirely — that is the two-tier shape every document written
    before the incidental tier existed carries.
    """
    tier_three = (
        ""
        if incidental is None
        else "## Tier 3 — Incidental\n\n{0}\n\n".format(incidental)
    )
    return textwrap.dedent(
        """\
        # PR #42 — Round 1 Review

        Header prose with branch commit map and severity legend.

        ---

        ## Tier 1 — Blocking

        {blocking}

        ## Tier 2 — Advisory

        {advisory}

        {incidental}## Cross-cutting decisions

        None.
        """
    ).format(blocking=blocking, advisory=advisory, incidental=tier_three)


_BLOCKING_FINDING = textwrap.dedent(
    """\
    ### B1 — Rename foo to bar **(BLOCKING)** — aie (3/10 aie)
    **Reference:** `src/sdlc/server.py:64`

    **Issue:** The symbol `foo` should be `bar` because the convention says so.

    **Remediation:**
    - [x] Rename `foo` to `bar`. *(Recommended — matches the convention.)*
    - [ ] Leave it and add a comment.
    - [ ] Other: ________________________________________________

    **Touched commit:** `abc1234`
    """
)

_ADVISORY_FINDING = textwrap.dedent(
    """\
    ### A1 — Tidy the import block — aie (2/10 aie)
    **Reference:** `src/sdlc/server.py`

    The imports could be grouped more clearly; this is a readability nit.
    - [x] Group stdlib imports first. *(Recommended — readability.)*
    - [ ] Other: ________________________________________________

    **Touched commit:** `def5678`
    """
)

_INCIDENTAL_FINDING = textwrap.dedent(
    """\
    ### I1 — Pre-existing None guard is missing — aie (1/10 aie)
    **Reference:** `src/sdlc/server.py:200`

    The guard predates this PR and no acceptance criterion covers it; recorded as a deferral.
    - [x] File a follow-up issue. *(Recommended — off-issue for this PR.)*
    - [ ] Other: ________________________________________________

    **Touched commit:** `def5678`
    """
)

_ISSUE_LEVEL_FINDING = textwrap.dedent(
    """\
    ### B2 — Acceptance criterion #3 omitted **(BLOCKING)** — aie (1/10 aie)
    **Reference:** issue acceptance criterion #3

    **Issue:** The PR never implements criterion #3 from the issue.

    **Remediation:**
    - [x] Implement criterion #3. *(Recommended — required by the issue.)*
    - [ ] Other: ________________________________________________

    **Touched commit:** `abc1234`
    """
)


def _write_round(directory, review, round, text):
    """Write ``text`` as round ``round`` of review ``review`` and return its path."""
    path = pr_state.round_path(Path(directory), review, round)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def _fake_gh_process(responses):
    """Build a fake ``subprocess.run`` that answers each ``gh`` command from ``responses``.

    ``responses`` maps a tuple of gh args (without ``gh``) to its stdout; an
    unmapped command fails the test.
    """

    def fake(command, **kwargs):
        key = tuple(command[1:])
        if command[0] != "gh" or key not in responses:
            raise AssertionError(f"unexpected command: {command}")
        return subprocess.CompletedProcess(command, 0, stdout=responses[key], stderr="")

    return fake


def _make_fake_run_gh(responses):
    """Build a fake _run_gh that maps argument tuples to canned outputs.

    Each ``responses`` entry maps a tuple of gh args to one of:
      * a string — returned as the canned stdout.
      * ``None`` — simulates a failing gh command (returns ``None`` to
        callers that pass ``allow_failure=True``; otherwise raises
        ``GhUnavailable``).
      * an ``Exception`` instance — raised directly, regardless of
        ``allow_failure``.
    """

    def fake(args, allow_failure=False):
        key = tuple(args)
        if key not in responses:
            raise AssertionError(f"unexpected gh call: {args}")
        response = responses[key]
        if isinstance(response, Exception):
            raise response
        if response is None:
            if allow_failure:
                return None
            raise GhUnavailable(f"gh {' '.join(args)} failed (canned)")
        return response

    return fake


def _make_fake_subprocess_run(responses):
    """Build a fake subprocess.run that answers gh argument tuples with canned stdout."""

    def fake(cmd, *args, **kwargs):
        key = tuple(cmd[1:])
        if cmd[0] != "gh" or key not in responses:
            raise AssertionError(f"unexpected command: {cmd}")
        return subprocess.CompletedProcess(cmd, 0, stdout=responses[key], stderr="")

    return fake


_REPO_VIEW_FIELDS = "owner,name,isFork,parent"
_REPO_NOT_FORK = json.dumps(
    {
        "owner": {"login": "conradbzura"},
        "name": "sdlc",
        "isFork": False,
        "parent": None,
    }
)
_REPO_FORK = json.dumps(
    {
        "owner": {"login": "fork-owner"},
        "name": "sdlc",
        "isFork": True,
        "parent": {"owner": {"login": "upstream"}, "name": "sdlc"},
    }
)
_PR_VIEW_42 = json.dumps(
    {"number": 42, "headRefName": "feature-x", "url": "https://example/pr/42"}
)
_GRAPHQL_QUERY = (
    "query=query($owner: String!, $repo: String!, $pr: Int!) "
    "{ repository(owner: $owner, name: $repo) { pullRequest(number: $pr) "
    "{ reviewThreads(first: 100) { nodes { isResolved comments(first: 1) "
    "{ nodes { body path line author { login } } } } } } } }"
)


def _graphql_payload(threads):
    return json.dumps(
        {
            "data": {
                "repository": {
                    "pullRequest": {
                        "reviewThreads": {"nodes": threads}
                    }
                }
            }
        }
    )


def _reviews_payload(reviews):
    return json.dumps({"reviews": reviews})


def _graphql_args(owner, repo, pr_number):
    return (
        "api", "graphql",
        "-f", _GRAPHQL_QUERY,
        "-f", f"owner={owner}",
        "-f", f"repo={repo}",
        "-F", f"pr={pr_number}",
    )


_CLOSING_QUERY = (
    "query=query($owner: String!, $repo: String!, $pr: Int!) "
    "{ repository(owner: $owner, name: $repo) { pullRequest(number: $pr) "
    "{ closingIssuesReferences(first: 10) { nodes { number } } } } }"
)


def _closing_graphql_args(owner, repo, pr_number):
    return (
        "api", "graphql",
        "-f", _CLOSING_QUERY,
        "-f", f"owner={owner}",
        "-f", f"repo={repo}",
        "-F", f"pr={pr_number}",
    )


def _closing_payload(numbers):
    return json.dumps(
        {
            "data": {
                "repository": {
                    "pullRequest": {
                        "closingIssuesReferences": {
                            "nodes": [{"number": n} for n in numbers]
                        }
                    }
                }
            }
        }
    )


def test_dispatch_with_issue_and_no_linked_pr(tmp_path, monkeypatch, mocker):
    """Test dispatch returns None for a fresh issue with no linked PR.

    Given:
        Number 99 classifies as an issue and no PR closes it.
    When:
        dispatch(99) is called.
    Then:
        It should return None to signal the fresh-implementation flow.
    """
    # Arrange
    monkeypatch.chdir(tmp_path)
    responses = {
        ("repo", "view", "--json", _REPO_VIEW_FIELDS): _REPO_NOT_FORK,
        ("pr", "view", "99", "--json", "number,headRefName,url"): None,
        ("issue", "view", "99"): "issue body",
        (
            "pr", "list", "--search", "Closes #99",
            "--json", "number,headRefName,url", "--jq", ".[0]",
        ): "null\n",
    }
    mocker.patch.object(pr_state, "_run_gh", _make_fake_run_gh(responses))

    # Act
    result = pr_state.dispatch(99)

    # Assert
    assert result is None


def test_dispatch_with_issue_linked_pr_and_no_local_docs(tmp_path, monkeypatch, mocker):
    """Test dispatch returns a PrContext for an issue whose PR has no local docs.

    Given:
        An issue number with no local review document on disk whose linked PR
        is 42.
    When:
        dispatch(99) is called.
    Then:
        It should return a PrContext carrying the linked PR's metadata.
    """
    # Arrange
    monkeypatch.chdir(tmp_path)
    pr_meta = {
        "number": 42,
        "headRefName": "feature-x",
        "url": "https://example/pr/42",
    }
    responses = {
        ("repo", "view", "--json", _REPO_VIEW_FIELDS): _REPO_NOT_FORK,
        ("pr", "view", "99", "--json", "number,headRefName,url"): None,
        ("issue", "view", "99"): "issue body",
        (
            "pr", "list", "--search", "Closes #99",
            "--json", "number,headRefName,url", "--jq", ".[0]",
        ): json.dumps(pr_meta),
    }
    mocker.patch.object(pr_state, "_run_gh", _make_fake_run_gh(responses))

    # Act
    result = pr_state.dispatch(99)

    # Assert
    assert result == PrContext(
        pr_number=42, head_ref="feature-x", url="https://example/pr/42"
    )


def test_dispatch_with_pr_number_and_no_local_docs(tmp_path, monkeypatch, mocker):
    """Test dispatch returns a PrContext for a PR with no local review docs.

    Given:
        Number 42 classifies as a PR whose closing issue 7 has no local review
        document on disk.
    When:
        dispatch(42) is called with the default review selector.
    Then:
        It should return a PrContext carrying the PR's own metadata, with no
        detour through find_linked_pr.
    """
    # Arrange
    monkeypatch.chdir(tmp_path)
    responses = {
        ("repo", "view", "--json", _REPO_VIEW_FIELDS): _REPO_NOT_FORK,
        ("pr", "view", "42", "--json", "number,headRefName,url"): _PR_VIEW_42,
        _closing_graphql_args("conradbzura", "sdlc", 42): _closing_payload([7]),
    }
    mocker.patch.object(pr_state, "_run_gh", _make_fake_run_gh(responses))

    # Act
    result = pr_state.dispatch(42)

    # Assert
    assert result == PrContext(
        pr_number=42, head_ref="feature-x", url="https://example/pr/42"
    )


def test_dispatch_should_load_latest_local_review_for_issue(tmp_path, monkeypatch, mocker):
    """Test dispatch loads the latest local review document for an issue.

    Given:
        Issue 7 has a local review-1/round-1.md with a blocking finding.
    When:
        dispatch(7) is called with the default review selector.
    Then:
        It should return the parsed ReviewFindings without any gh round-trip.
    """
    # Arrange
    monkeypatch.chdir(tmp_path)
    directory = tmp_path / ".sdlc" / "reviews" / "issue-#7"
    directory.mkdir(parents=True)
    _write_round(directory, 1, 1, _review_document(blocking=_BLOCKING_FINDING))

    def fail(args, allow_failure=False):
        raise AssertionError(f"dispatch should not call gh: {args}")

    mocker.patch.object(pr_state, "_run_gh", fail)

    # Act
    result = pr_state.dispatch(7)

    # Assert
    assert isinstance(result, ReviewFindings)
    assert result.issue_number == 7
    assert result.iteration == 1
    assert result.findings[0].id == "B1"


def test_dispatch_should_load_explicit_iteration_when_review_is_int(
    tmp_path, monkeypatch
):
    """Test dispatch loads the given iteration when review is an int.

    Given:
        Issue 7 has review-1/round-1.md and review-2/round-1.md.
    When:
        dispatch(7, review=1) is called.
    Then:
        It should return the iteration-1 ReviewFindings, not the latest.
    """
    # Arrange
    monkeypatch.chdir(tmp_path)
    directory = tmp_path / ".sdlc" / "reviews" / "issue-#7"
    directory.mkdir(parents=True)
    _write_round(directory, 1, 1, _review_document(blocking=_BLOCKING_FINDING))
    second = _BLOCKING_FINDING.replace("### B1", "### B2")
    _write_round(directory, 2, 1, _review_document(blocking=second))

    # Act
    result = pr_state.dispatch(7, review=1)

    # Assert
    assert isinstance(result, ReviewFindings)
    assert result.iteration == 1
    assert result.findings[0].id == "B1"


def test_dispatch_should_raise_when_explicit_iteration_missing(tmp_path, monkeypatch, mocker):
    """Test dispatch raises ValueError for a missing explicit iteration.

    Given:
        Issue 7 has only review-1/round-1.md.
    When:
        dispatch(7, review=9) is called.
    Then:
        It should raise ValueError rather than silently falling back.
    """
    # Arrange
    monkeypatch.chdir(tmp_path)
    directory = tmp_path / ".sdlc" / "reviews" / "issue-#7"
    directory.mkdir(parents=True)
    _write_round(directory, 1, 1, _review_document(blocking=_BLOCKING_FINDING))
    responses = {
        ("repo", "view", "--json", _REPO_VIEW_FIELDS): _REPO_NOT_FORK,
        ("pr", "view", "7", "--json", "number,headRefName,url"): None,
        ("issue", "view", "7"): "issue body",
    }
    mocker.patch.object(pr_state, "_run_gh", _make_fake_run_gh(responses))

    # Act & assert
    with pytest.raises(ValueError, match="iteration 9 not found"):
        pr_state.dispatch(7, review=9)


def test_dispatch_should_convert_when_review_is_a_pr_url(tmp_path, monkeypatch, mocker):
    """Test dispatch converts a PR URL into a local document when review is a str.

    Given:
        A GitHub PR URL whose PR closes issue 7 and carries review feedback.
    When:
        dispatch with review set to that PR URL is called.
    Then:
        It should write and return the converted ReviewFindings.
    """
    # Arrange
    monkeypatch.chdir(tmp_path)
    threads = [
        {
            "isResolved": False,
            "comments": {"nodes": [{
                "body": "rename foo to bar",
                "path": "src/sdlc/server.py",
                "line": 64,
                "author": {"login": "alice"},
            }]},
        },
    ]
    responses = {
        ("repo", "view", "--json", _REPO_VIEW_FIELDS): _REPO_NOT_FORK,
        _closing_graphql_args("conradbzura", "sdlc", 42): _closing_payload([7]),
        _graphql_args("conradbzura", "sdlc", 42): _graphql_payload(threads),
        ("pr", "view", "42", "--json", "reviews"): _reviews_payload([]),
    }
    mocker.patch.object(pr_state, "_run_gh", _make_fake_run_gh(responses))

    # Act
    result = pr_state.dispatch(
        42, review="https://github.com/conradbzura/sdlc/pull/42"
    )

    # Assert
    assert isinstance(result, ReviewFindings)
    assert result.issue_number == 7
    assert (tmp_path / ".sdlc" / "reviews" / "issue-#7" / "review-1" / "round-1.md").is_file()


def test_dispatch_should_raise_for_malformed_pr_url(mocker):
    """Test dispatch raises ValueError when review is a non-PR-URL string.

    Given:
        A numeric string that is not a GitHub PR URL.
    When:
        dispatch(42, review="123") is called.
    Then:
        It should raise ValueError rather than coercing it to an iteration.
    """
    # Arrange
    responses = {
        ("repo", "view", "--json", _REPO_VIEW_FIELDS): _REPO_NOT_FORK,
    }
    mocker.patch.object(pr_state, "_run_gh", _make_fake_run_gh(responses))

    # Act & assert
    with pytest.raises(ValueError, match="not a GitHub PR URL"):
        pr_state.dispatch(42, review="123")


def test_dispatch_with_unknown_number(tmp_path, monkeypatch, mocker):
    """Test dispatch raises when the number does not name an issue or PR.

    Given:
        Number 999 fails both the pr-view and issue-view probes.
    When:
        dispatch(999) is called.
    Then:
        It should raise GhUnavailable.
    """
    # Arrange
    monkeypatch.chdir(tmp_path)
    responses = {
        ("repo", "view", "--json", _REPO_VIEW_FIELDS): _REPO_NOT_FORK,
        ("pr", "view", "999", "--json", "number,headRefName,url"): None,
        ("issue", "view", "999"): None,
    }
    mocker.patch.object(pr_state, "_run_gh", _make_fake_run_gh(responses))

    # Act & assert
    with pytest.raises(GhUnavailable):
        pr_state.dispatch(999)


def test_dispatch_when_repo_view_fails(tmp_path, monkeypatch, mocker):
    """Test dispatch raises GhUnavailable when gh repo view fails.

    Given:
        gh repo view returns a non-zero exit (e.g., gh missing or unauth).
    When:
        dispatch(42) is called.
    Then:
        It should raise GhUnavailable.
    """
    # Arrange
    monkeypatch.chdir(tmp_path)

    def fake(args, allow_failure=False):
        raise GhUnavailable("gh repo view failed (canned)")

    mocker.patch.object(pr_state, "_run_gh", fake)

    # Act & assert
    with pytest.raises(GhUnavailable):
        pr_state.dispatch(42)


def test_dispatch_with_fork_repo(tmp_path, monkeypatch, mocker):
    """Test dispatch routes gh calls to upstream when current repo is a fork.

    Given:
        gh repo view reports the repo is a fork of upstream/sdlc and PR 42
        closes issue 7 with no local review document.
    When:
        dispatch(42) is called.
    Then:
        Subsequent gh commands should include --repo upstream/sdlc and the
        graphql variables should reference the upstream owner/repo.
    """
    # Arrange
    monkeypatch.chdir(tmp_path)
    responses = {
        ("repo", "view", "--json", _REPO_VIEW_FIELDS): _REPO_FORK,
        (
            "pr", "view", "42", "--repo", "upstream/sdlc",
            "--json", "number,headRefName,url",
        ): _PR_VIEW_42,
        _closing_graphql_args("upstream", "sdlc", 42): _closing_payload([7]),
    }
    mocker.patch.object(pr_state, "_run_gh", _make_fake_run_gh(responses))

    # Act
    result = pr_state.dispatch(42)

    # Assert
    assert isinstance(result, PrContext)
    assert result.pr_number == 42


def test_closing_issue_should_resolve_via_closing_references(mocker):
    """Test closing_issue resolves the linked issue from closingIssuesReferences.

    Given:
        PR 42's closingIssuesReferences connection names issue 7.
    When:
        closing_issue(42) is called.
    Then:
        It should return 7 without consulting the PR body.
    """
    # Arrange
    responses = {
        ("repo", "view", "--json", _REPO_VIEW_FIELDS): _REPO_NOT_FORK,
        _closing_graphql_args("conradbzura", "sdlc", 42): _closing_payload([7]),
    }
    mocker.patch.object(pr_state, "_run_gh", _make_fake_run_gh(responses))

    # Act
    result = pr_state.closing_issue(42)

    # Assert
    assert result == 7


def test_closing_issue_should_fall_back_to_body_keyword_when_references_empty(
    mocker,
):
    """Test closing_issue parses the PR body when the connection is empty.

    Given:
        PR 42 has an empty closingIssuesReferences connection but a body that
        says "Closes #7".
    When:
        closing_issue(42) is called.
    Then:
        It should return 7 from the PR-body keyword fallback.
    """
    # Arrange
    responses = {
        ("repo", "view", "--json", _REPO_VIEW_FIELDS): _REPO_NOT_FORK,
        _closing_graphql_args("conradbzura", "sdlc", 42): _closing_payload([]),
        (
            "pr", "view", "42", "--json", "body", "--jq", ".body",
        ): "Implements the widget.\n\nCloses #7\n",
    }
    mocker.patch.object(pr_state, "_run_gh", _make_fake_run_gh(responses))

    # Act
    result = pr_state.closing_issue(42)

    # Assert
    assert result == 7


def test_closing_issue_should_return_none_when_pr_has_no_linked_issue(mocker):
    """Test closing_issue returns None when neither surface names an issue.

    Given:
        PR 42 has an empty closingIssuesReferences connection and a body with
        no closing keyword.
    When:
        closing_issue(42) is called.
    Then:
        It should return None.
    """
    # Arrange
    responses = {
        ("repo", "view", "--json", _REPO_VIEW_FIELDS): _REPO_NOT_FORK,
        _closing_graphql_args("conradbzura", "sdlc", 42): _closing_payload([]),
        (
            "pr", "view", "42", "--json", "body", "--jq", ".body",
        ): "A standalone change with no linked issue.\n",
    }
    mocker.patch.object(pr_state, "_run_gh", _make_fake_run_gh(responses))

    # Act
    result = pr_state.closing_issue(42)

    # Assert
    assert result is None


def test_closing_issue_should_route_to_upstream_when_fork(mocker):
    """Test closing_issue queries upstream when the current repo is a fork.

    Given:
        gh repo view reports the repo is a fork of upstream/sdlc and PR 42's
        connection names issue 7.
    When:
        closing_issue(42) is called.
    Then:
        It should resolve 7 using the upstream owner/repo in the graphql call.
    """
    # Arrange
    responses = {
        ("repo", "view", "--json", _REPO_VIEW_FIELDS): _REPO_FORK,
        _closing_graphql_args("upstream", "sdlc", 42): _closing_payload([7]),
    }
    mocker.patch.object(pr_state, "_run_gh", _make_fake_run_gh(responses))

    # Act
    result = pr_state.closing_issue(42)

    # Assert
    assert result == 7


def test_resolve_repo_should_return_no_flag_when_not_a_fork(mocker):
    """Test resolve_repo signals the current repo when it is not a fork.

    Given:
        gh repo view reports the current repo is not a fork.
    When:
        resolve_repo() is called.
    Then:
        It should return a repo whose repo_flag is None (no --repo needed)
        carrying the current owner and name.
    """
    # Arrange
    responses = {
        ("repo", "view", "--json", _REPO_VIEW_FIELDS): _REPO_NOT_FORK,
    }
    mocker.patch.object(pr_state, "_run_gh", _make_fake_run_gh(responses))

    # Act
    repo = resolve_repo()

    # Assert
    assert repo.repo_flag is None
    assert repo.owner == "conradbzura"
    assert repo.name == "sdlc"


def test_resolve_repo_should_return_upstream_flag_when_a_fork(mocker):
    """Test resolve_repo targets the upstream when the current repo is a fork.

    Given:
        gh repo view reports the current repo is a fork of upstream/sdlc.
    When:
        resolve_repo() is called.
    Then:
        It should return a repo whose repo_flag is the upstream
        "upstream/sdlc" identifier with the upstream owner and name.
    """
    # Arrange
    responses = {
        ("repo", "view", "--json", _REPO_VIEW_FIELDS): _REPO_FORK,
    }
    mocker.patch.object(pr_state, "_run_gh", _make_fake_run_gh(responses))

    # Act
    repo = resolve_repo()

    # Assert
    assert repo.repo_flag == "upstream/sdlc"
    assert repo.owner == "upstream"
    assert repo.name == "sdlc"


def test_resolve_repo_should_raise_when_gh_unavailable(mocker):
    """Test resolve_repo propagates GhUnavailable when gh fails.

    Given:
        gh repo view fails (gh missing or unauthenticated).
    When:
        resolve_repo() is called.
    Then:
        It should raise GhUnavailable.
    """
    # Arrange
    def fake(args, allow_failure=False):
        raise GhUnavailable("gh repo view failed (canned)")

    mocker.patch.object(pr_state, "_run_gh", fake)

    # Act & assert
    with pytest.raises(GhUnavailable):
        resolve_repo()


def test_resolve_repo_should_raise_when_gh_output_is_malformed(mocker):
    """Test resolve_repo raises GhUnavailable when gh returns malformed JSON.

    Given:
        gh repo view exits 0 but emits output that is not valid JSON.
    When:
        resolve_repo() is called.
    Then:
        It should raise GhUnavailable rather than a JSONDecodeError, so the
        graceful-degradation contract holds.
    """
    # Arrange
    responses = {
        ("repo", "view", "--json", _REPO_VIEW_FIELDS): "not json{",
    }
    mocker.patch.object(pr_state, "_run_gh", _make_fake_run_gh(responses))

    # Act & assert
    with pytest.raises(GhUnavailable):
        resolve_repo()


def test_resolve_repo_should_raise_when_fork_parent_is_null(mocker):
    """Test resolve_repo raises GhUnavailable when a fork has a null parent.

    Given:
        gh repo view reports isFork true but the parent field is null (a
        permissions quirk).
    When:
        resolve_repo() is called.
    Then:
        It should raise GhUnavailable rather than a TypeError/KeyError, so the
        graceful-degradation contract holds.
    """
    # Arrange
    fork_without_parent = json.dumps(
        {
            "owner": {"login": "fork-owner"},
            "name": "sdlc",
            "isFork": True,
            "parent": None,
        }
    )
    responses = {
        ("repo", "view", "--json", _REPO_VIEW_FIELDS): fork_without_parent,
    }
    mocker.patch.object(pr_state, "_run_gh", _make_fake_run_gh(responses))

    # Act & assert
    with pytest.raises(GhUnavailable):
        resolve_repo()


class TestFindings:
    def test_format_with_thread_finding(self):
        """Test Findings.format renders thread findings with file:line citations.

        Given:
            Findings holding one review_thread finding.
        When:
            format() is called.
        Then:
            The output should include file:line, body, and author.
        """
        # Arrange
        findings = Findings(
            pr_number=42,
            head_ref="feature-x",
            url="https://example/pr/42",
            findings=[
                Finding(
                    kind="review_thread",
                    path="src/sdlc/server.py",
                    line=64,
                    body="rename foo to bar",
                    author="alice",
                ),
            ],
        )

        # Act
        rendered = findings.format()

        # Assert
        assert "src/sdlc/server.py:64" in rendered
        assert "rename foo to bar" in rendered
        assert "alice" in rendered

    def test_format_with_review_body_finding(self):
        """Test Findings.format renders review-body comments without file/line.

        Given:
            Findings holding one review_body finding (PR-level comment).
        When:
            format() is called.
        Then:
            The output should include the body and author and MUST NOT include
            a None file/line citation.
        """
        # Arrange
        findings = Findings(
            pr_number=42,
            head_ref="feature-x",
            url="https://example/pr/42",
            findings=[
                Finding(
                    kind="review_body",
                    path=None,
                    line=None,
                    body="Please address the doc gap.",
                    author="alice",
                ),
            ],
        )

        # Act
        rendered = findings.format()

        # Assert
        assert "Please address the doc gap." in rendered
        assert "alice" in rendered
        assert "None:None" not in rendered
        assert ":None" not in rendered


class TestReviewFindings:
    def test_enumeration_should_list_every_finding_without_titles_and_name_the_ids(self):
        """Test the overflow rendering keeps every id inline and drops titles and bodies.

        Given:
            ReviewFindings carrying a blocking and an advisory finding, one
            closed id and one rejected id.
        When:
            enumeration() is called.
        Then:
            Each finding should be one tab-separated line of id, severity,
            reference and touched commit, with no title or Issue text; the
            `Ids:` line should name both; and the ledgers' ids should follow.
        """
        # Arrange
        review = ReviewFindings(
            issue_number=42,
            iteration=3,
            path=".sdlc/reviews/issue-#42/review-3.md",
            findings=[
                ReviewFinding(
                    id="B1",
                    title="Rename foo to bar",
                    severity="blocking",
                    reference="`src/a.py:1`",
                    issue="The symbol foo should be bar.",
                    remediation="- [x] Rename.",
                    touched_commit="`abc1234`",
                ),
                ReviewFinding(
                    id="A1",
                    title="Group the imports",
                    severity="advisory",
                    reference="`src/b.py:2`",
                    issue="Imports are mixed.",
                    remediation="- [x] Group.",
                    touched_commit="",
                ),
            ],
            closed=["B2"],
            rejected=["A9"],
        )

        # Act
        rendered = review.enumeration()

        # Assert
        lines = rendered.splitlines()
        b1 = next(line for line in lines if "B1" in line and "\t" in line)
        a1 = next(line for line in lines if "A1" in line and "\t" in line)
        assert b1.split("\t")[1:] == ["blocking", "`src/a.py:1`", "`abc1234`"]
        assert a1.split("\t")[1:] == ["advisory", "`src/b.py:2`", "none"]
        assert "Rename foo to bar" not in rendered and "The symbol foo" not in rendered
        assert any(line.strip().startswith("Ids:") and "B1" in line and "A1" in line for line in lines)
        assert "Closed this round: B2" in rendered
        assert "Rejected in earlier passes: A9" in rendered

    def test_format_should_render_header_and_finding_details(self):
        """Test ReviewFindings.format renders the header and each finding.

        Given:
            ReviewFindings carrying one blocking finding.
        When:
            format() is called.
        Then:
            The output should include the issue/iteration header and the
            finding's id, severity, reference, title, and remediation.
        """
        # Arrange
        review = ReviewFindings(
            issue_number=42,
            iteration=3,
            path=".sdlc/reviews/issue-#42/review-3.md",
            findings=[
                ReviewFinding(
                    id="B1",
                    title="Rename foo to bar",
                    severity="blocking",
                    reference="`src/sdlc/server.py:64`",
                    issue="The symbol foo should be bar.",
                    remediation="- [x] Rename foo to bar. *(Recommended.)*",
                    touched_commit="`abc1234`",
                ),
            ],
        )

        # Act
        rendered = review.format()

        # Assert
        assert "Issue: #42" in rendered
        assert "Iteration: 3" in rendered
        assert "B1" in rendered
        assert "blocking" in rendered
        assert "src/sdlc/server.py:64" in rendered
        assert "Rename foo to bar" in rendered
        assert "- [x] Rename foo to bar" in rendered

    def test_format_should_render_the_basis_and_escalation(self):
        """Test the rendered block states what each finding rests on.

        Given:
            ReviewFindings carrying an escalated blocking finding with a
            judgement basis.
        When:
            format() is called.
        Then:
            The output should carry the basis with its evidence and the
            escalation reason.
        """
        # Arrange
        review = ReviewFindings(
            issue_number=42,
            iteration=1,
            path=".sdlc/reviews/issue-#42/review-1.md",
            findings=[
                ReviewFinding(
                    id="B1",
                    title="Tighten the wording",
                    severity="blocking",
                    reference="`README.md:3`",
                    issue="",
                    remediation="- [x] Reword.",
                    touched_commit=None,
                    basis="judgement",
                    basis_evidence="reads awkwardly",
                    escalated="judgement basis",
                ),
            ],
        )

        # Act
        rendered = review.format()

        # Assert
        assert "Basis: judgement — reads awkwardly" in rendered
        assert "Escalated: judgement basis" in rendered

    def test_format_should_render_an_unrecorded_basis_for_a_legacy_finding(self):
        """Test a legacy finding is rendered as unrecorded, not as no basis.

        Given:
            ReviewFindings carrying a finding constructed without a basis.
        When:
            format() is called.
        Then:
            The output should read `Basis: unrecorded` and carry no
            escalation line.
        """
        # Arrange
        review = ReviewFindings(
            issue_number=42,
            iteration=1,
            path=".sdlc/reviews/issue-#42/review-1.md",
            findings=[
                ReviewFinding(
                    id="B1",
                    title="Rename foo to bar",
                    severity="blocking",
                    reference="`src/sdlc/server.py:64`",
                    issue="The symbol foo should be bar.",
                    remediation="- [x] Rename foo to bar.",
                    touched_commit="`abc1234`",
                ),
            ],
        )

        # Act
        rendered = review.format()

        # Assert
        assert "Basis: unrecorded" in rendered
        assert "Escalated:" not in rendered

    def test_format_should_order_blocking_findings_before_advisory(self):
        """Test ReviewFindings.format emits blocking findings before advisory.

        Given:
            ReviewFindings whose list holds an advisory finding before a
            blocking one.
        When:
            format() is called.
        Then:
            The blocking finding should appear before the advisory finding in
            the rendered output.
        """
        # Arrange
        review = ReviewFindings(
            issue_number=42,
            iteration=1,
            path=".sdlc/reviews/issue-#42/review-1.md",
            findings=[
                ReviewFinding(
                    id="A1",
                    title="Advisory item",
                    severity="advisory",
                    reference="`a.py`",
                    issue="advisory issue",
                    remediation="- [x] tidy",
                    touched_commit=None,
                ),
                ReviewFinding(
                    id="B1",
                    title="Blocking item",
                    severity="blocking",
                    reference="`b.py:1`",
                    issue="blocking issue",
                    remediation="- [x] fix",
                    touched_commit=None,
                ),
            ],
        )

        # Act
        rendered = review.format()

        # Assert
        assert rendered.index("Blocking item") < rendered.index("Advisory item")

    def test_format_should_order_incidental_findings_last(self):
        """Test ReviewFindings.format emits the three tiers in gate order.

        Given:
            ReviewFindings whose list holds an incidental finding first, then
            an advisory one, then a blocking one.
        When:
            format() is called.
        Then:
            The rendered order should be blocking, advisory, incidental — the
            order in which a consumer should spend attention, since only the
            first gates and only the last is a deferral.
        """
        # Arrange
        review = ReviewFindings(
            issue_number=42,
            iteration=1,
            path=".sdlc/reviews/issue-#42/review-1.md",
            findings=[
                ReviewFinding(
                    id="I1",
                    title="Incidental item",
                    severity="incidental",
                    reference="`c.py`",
                    issue="incidental issue",
                    remediation="- [x] defer",
                    touched_commit=None,
                ),
                ReviewFinding(
                    id="A1",
                    title="Advisory item",
                    severity="advisory",
                    reference="`a.py`",
                    issue="advisory issue",
                    remediation="- [x] tidy",
                    touched_commit=None,
                ),
                ReviewFinding(
                    id="B1",
                    title="Blocking item",
                    severity="blocking",
                    reference="`b.py:1`",
                    issue="blocking issue",
                    remediation="- [x] fix",
                    touched_commit=None,
                ),
            ],
        )

        # Act
        rendered = review.format()

        # Assert
        assert (
            rendered.index("Blocking item")
            < rendered.index("Advisory item")
            < rendered.index("Incidental item")
        )
        assert "[incidental] I1" in rendered

    def test_format_should_emit_the_documents_actual_path(self):
        """Test ReviewFindings.format emits self.path verbatim in the header.

        Given:
            ReviewFindings whose path is a paths-mode `<slug>/review-<#>.md`
            that does not match the issue-keyed reconstruction.
        When:
            format() is called.
        Then:
            The header should carry the document's actual path verbatim, not a
            reconstructed `.sdlc/reviews/issue-#<N>/review-<#>.md`.
        """
        # Arrange
        review = ReviewFindings(
            issue_number=7,
            iteration=1,
            path=".sdlc/reviews/server/review-1.md",
            findings=[],
        )

        # Act
        rendered = review.format()

        # Assert
        assert ".sdlc/reviews/server/review-1.md" in rendered
        assert ".sdlc/reviews/issue-#7/review-1.md" not in rendered

    def test_format_should_label_the_header_with_the_document_default(self):
        """Test ReviewFindings.format labels the header line by default.

        Given:
            ReviewFindings and no label argument.
        When:
            format() is called.
        Then:
            The header line should read `Review document: <path>`.
        """
        # Arrange
        review = ReviewFindings(
            issue_number=7,
            iteration=1,
            path=".sdlc/reviews/issue-#7/review-1.md",
            findings=[],
        )

        # Act
        rendered = review.format()

        # Assert
        assert rendered.startswith(
            "Review document: .sdlc/reviews/issue-#7/review-1.md"
        )

    def test_disclose_should_carry_the_enumeration_without_the_bodies(
        self,
        tmp_path, monkeypatch
    ):
        """Test the injected block names every finding and elides every body.

        Given:
            A parsed review document with findings in three tiers.
        When:
            disclose is called, as `sdlc_implement --review` calls it.
        Then:
            It should keep the provenance header, carry every finding's heading
            and reference, and elide the issue text — so the enumeration a pass
            depends on is inline while the bulk is not.
        """
        # Arrange
        monkeypatch.chdir(tmp_path)
        path = _reviews_document(
            tmp_path,
            _review_document(
                blocking=_BLOCKING_FINDING,
                advisory=_ADVISORY_FINDING,
                incidental=_INCIDENTAL_FINDING,
            ),
        )
        parsed = parse_review_document(path, issue_number=42, iteration=1)

        # Act
        block = parsed.disclose()

        # Assert
        assert f"Review document: {path}" in block
        assert "Issue: #42" in block
        assert "Findings (3)" in block
        for heading in ("### B1 —", "### A1 —", "### I1 —"):
            assert heading in block, heading
        assert "**Issue:**" not in block
        assert "The symbol `foo` should be `bar`" not in block
        assert block.count("sdlc_review_findings") >= 3


    def test_disclose_should_carry_what_format_drops(self, tmp_path, monkeypatch):
        """Test the outline block preserves the fields the rendered one loses.

        Given:
            `format` re-renders parsed fields, so role attribution, the ledgers
            and the cross-cutting section never reach a consumer through it.
        When:
            Both renderings of the same document are compared.
        Then:
            disclose should carry the role attribution and the trailing
            sections that format does not — which is what removes the
            read-back obligation, not just the token cost.
        """
        # Arrange
        monkeypatch.chdir(tmp_path)
        path = _reviews_document(tmp_path, _review_document(blocking=_BLOCKING_FINDING))
        parsed = parse_review_document(path, issue_number=42, iteration=1)

        # Act
        block = parsed.disclose()
        rendered = parsed.format()

        # Assert
        assert "aie (3/10 aie)" in block
        assert "aie (3/10 aie)" not in rendered
        assert "## Cross-cutting decisions" in block
        assert "## Cross-cutting decisions" not in rendered


    def test_format_should_render_the_origin(self, tmp_path):
        """Test the rendered feedback block carries each finding's origin.

        Given:
            A parsed document whose finding has an origin.
        When:
            format is called.
        Then:
            It should include an Origin line.
        """
        # Arrange
        result = _parse_one(
            tmp_path,
            _review_document(blocking=_based_finding("**Basis:** defect — `x`", "**Origin:** baseline")),
        )

        # Act
        rendered = result.format()

        # Assert
        assert "Origin: baseline" in rendered

    def test_format_should_render_the_facets(self, tmp_path):
        """Test the rendered feedback block carries each finding's facets.

        Given:
            A parsed document whose finding has a Subsystem, a Nature and an
            Anchor line.
        When:
            format is called.
        Then:
            It should include all three.
        """
        # Arrange
        result = _parse_one(
            tmp_path,
            _review_document(
                blocking=_faceted_finding(
                    "**Subsystem:** server",
                    "**Nature:** maintainability",
                    "**Anchor:** `function:src/sdlc/server.py:run` @ `abc1234`",
                )
            ),
        )

        # Act
        rendered = result.format()

        # Assert
        assert "Subsystem: server" in rendered
        assert "Nature: maintainability" in rendered
        assert "Anchor: function:src/sdlc/server.py:run @ abc1234" in rendered

    def test_format_should_render_no_facets_for_a_legacy_finding(self, tmp_path):
        """Test a finding written before facets renders as it always did.

        Given:
            A parsed document whose finding has no facet lines.
        When:
            format is called.
        Then:
            It should include no Subsystem, Nature or Anchor line.
        """
        # Arrange
        result = _parse_one(tmp_path, _review_document(blocking=_based_finding("**Basis:** defect — `x`")))

        # Act
        rendered = result.format()

        # Assert
        assert "Subsystem:" not in rendered
        assert "Nature:" not in rendered
        assert "Anchor:" not in rendered


def test_parse_review_document_should_extract_a_blocking_finding(tmp_path):
    """Test parse_review_document extracts a blocking finding's fields.

    Given:
        A review document with one blocking finding under Tier 1.
    When:
        parse_review_document is called.
    Then:
        It should return a ReviewFindings whose finding carries the id, title
        (with the BLOCKING marker stripped), blocking severity, reference,
        issue, remediation, and touched commit.
    """
    # Arrange
    path = tmp_path / "review-1.md"
    path.write_text(_review_document(blocking=_BLOCKING_FINDING))

    # Act
    result = parse_review_document(path, issue_number=42, iteration=1)

    # Assert
    assert result.issue_number == 42
    assert result.iteration == 1
    assert result.path == str(path)
    assert len(result.findings) == 1
    finding = result.findings[0]
    assert finding.id == "B1"
    assert finding.title == "Rename foo to bar"
    assert finding.severity == "blocking"
    assert finding.reference == "`src/sdlc/server.py:64`"
    assert "should be `bar`" in finding.issue
    assert "- [x] Rename `foo` to `bar`." in finding.remediation
    assert "- [ ] Other:" in finding.remediation
    assert finding.touched_commit == "`abc1234`"


def test_parse_review_document_should_extract_an_advisory_finding(tmp_path):
    """Test parse_review_document extracts an advisory finding without labels.

    Given:
        A review document whose Tier 2 advisory finding states its issue as a
        bare paragraph (no **Issue:** label) and lists its remediation without
        a **Remediation:** label.
    When:
        parse_review_document is called.
    Then:
        It should classify the finding as advisory and still capture the bare
        issue text and the remediation checklist.
    """
    # Arrange
    path = tmp_path / "review-1.md"
    path.write_text(_review_document(advisory=_ADVISORY_FINDING))

    # Act
    result = parse_review_document(path, issue_number=42, iteration=1)

    # Assert
    assert len(result.findings) == 1
    finding = result.findings[0]
    assert finding.id == "A1"
    assert finding.severity == "advisory"
    assert "readability nit" in finding.issue
    assert "- [x] Group stdlib imports first." in finding.remediation


def test_parse_review_document_should_handle_an_issue_level_reference(tmp_path):
    """Test parse_review_document preserves a line-less issue-level reference.

    Given:
        A blocking finding whose Reference is an issue acceptance criterion
        rather than a file:line citation.
    When:
        parse_review_document is called.
    Then:
        It should preserve the issue-level reference verbatim.
    """
    # Arrange
    path = tmp_path / "review-1.md"
    path.write_text(_review_document(blocking=_ISSUE_LEVEL_FINDING))

    # Act
    result = parse_review_document(path, issue_number=42, iteration=1)

    # Assert
    finding = result.findings[0]
    assert finding.reference == "issue acceptance criterion #3"
    assert finding.severity == "blocking"


def test_parse_review_document_should_group_findings_by_tier(tmp_path):
    """Test parse_review_document assigns severity from the enclosing tier.

    Given:
        A review document with one finding under each of the three severity
        tiers.
    When:
        parse_review_document is called.
    Then:
        It should return every finding with the severity of its tier.
    """
    # Arrange
    path = tmp_path / "review-1.md"
    path.write_text(
        _review_document(
            blocking=_BLOCKING_FINDING,
            advisory=_ADVISORY_FINDING,
            incidental=_INCIDENTAL_FINDING,
        )
    )

    # Act
    result = parse_review_document(path, issue_number=42, iteration=1)

    # Assert
    by_id = {f.id: f.severity for f in result.findings}
    assert by_id == {"B1": "blocking", "A1": "advisory", "I1": "incidental"}


def test_parse_review_document_should_extract_an_incidental_finding(tmp_path):
    """Test parse_review_document extracts a Tier 3 finding's fields.

    Given:
        A review document whose Tier 3 finding states its issue as a bare
        paragraph, in the same shape Tier 2 uses.
    When:
        parse_review_document is called.
    Then:
        It should classify the finding as incidental and capture the bare
        issue text, the remediation checklist and the touched commit.
    """
    # Arrange
    path = tmp_path / "review-1.md"
    path.write_text(_review_document(incidental=_INCIDENTAL_FINDING))

    # Act
    result = parse_review_document(path, issue_number=42, iteration=1)

    # Assert
    assert len(result.findings) == 1
    finding = result.findings[0]
    assert finding.id == "I1"
    assert finding.title == "Pre-existing None guard is missing"
    assert finding.severity == "incidental"
    assert finding.reference == "`src/sdlc/server.py:200`"
    assert "no acceptance criterion covers it" in finding.issue
    assert "- [x] File a follow-up issue." in finding.remediation
    assert finding.touched_commit == "`def5678`"


def test_parse_review_document_should_read_a_two_tier_document_unchanged(tmp_path):
    """Test a document written before the incidental tier still parses.

    Given:
        A review document carrying only Tier 1 and Tier 2 — the shape every
        document written before the incidental tier existed has.
    When:
        parse_review_document is called.
    Then:
        It should return exactly the two findings with their original
        severities, so no migration is required of existing chains.
    """
    # Arrange
    path = tmp_path / "review-1.md"
    document = _review_document(
        blocking=_BLOCKING_FINDING, advisory=_ADVISORY_FINDING
    )
    assert "Tier 3" not in document
    path.write_text(document)

    # Act
    result = parse_review_document(path, issue_number=42, iteration=1)

    # Assert
    assert [(f.id, f.severity) for f in result.findings] == [
        ("B1", "blocking"),
        ("A1", "advisory"),
    ]


def test_parse_review_document_should_promote_a_marked_finding_in_the_incidental_tier(
    tmp_path,
):
    """Test the blocking marker still outranks a Tier 3 section heading.

    Given:
        A finding carrying the BLOCKING marker that sits under Tier 3 —
        a re-tier that moved the finding but not its marker.
    When:
        parse_review_document is called.
    Then:
        It should classify the finding as blocking. The marker override is
        monotone toward blocking, so a stale marker costs a wasted pass
        rather than dropping a finding out of the termination predicate.
    """
    # Arrange
    path = tmp_path / "review-1.md"
    stale = _BLOCKING_FINDING.replace("### B1", "### B4")
    path.write_text(_review_document(incidental=stale))

    # Act
    result = parse_review_document(path, issue_number=42, iteration=1)

    # Assert
    assert result.findings[0].id == "B4"
    assert result.findings[0].severity == "blocking"


def test_parse_review_document_should_separate_adjacent_findings(tmp_path):
    """Test parse_review_document splits two findings joined by a separator.

    Given:
        Two blocking findings under Tier 1 separated by a --- horizontal rule.
    When:
        parse_review_document is called.
    Then:
        It should return both findings, and neither remediation should absorb
        the --- separator.
    """
    # Arrange
    second = _BLOCKING_FINDING.replace("### B1", "### B3").replace(
        "Rename foo to bar", "Tighten the guard"
    )
    blocking = f"{_BLOCKING_FINDING}\n---\n\n{second}"
    path = tmp_path / "review-1.md"
    path.write_text(_review_document(blocking=blocking))

    # Act
    result = parse_review_document(path, issue_number=42, iteration=1)

    # Assert
    assert [f.id for f in result.findings] == ["B1", "B3"]
    for finding in result.findings:
        assert "---" not in finding.remediation


_CONTINUED_REMEDIATION = textwrap.dedent(
    """\
    ### B1 — Replace the blocklist **(BLOCKING)** — aie (1/1 aie)
    **Reference:** `src/sdlc/git_state.py:35`

    **Issue:** The guard enumerates what it rejects.

    **Remediation:**
    - [x] Replace the blocklist with an allowlist. *(Recommended.)*

    **Note that** this rejects names git itself would accept, which is the
    intended trade.

    - [ ] Extend the blocklist by the characters named above.
    - [ ] Other: ________________________________________________

    **Touched commit:** `abc1234`
    """
)


def test_parse_review_document_should_keep_options_after_a_bold_continuation(
    tmp_path,
):
    """Test a bolded continuation does not truncate the remediation checklist.

    Given:
        A finding whose remediation carries a paragraph opening with a bold
        span between its first option and the two below it.
    When:
        parse_review_document is called.
    Then:
        It should return all three options and the Other: slot. Terminating on
        any line opening `**` cannot tell a label from a bolded continuation,
        which is the defect `_FIELD_LABELS` was introduced to close for the
        issue text and had not been applied to the checklist.
    """
    # Arrange
    path = tmp_path / "review-1.md"
    path.write_text(_review_document(blocking=_CONTINUED_REMEDIATION))

    # Act
    result = parse_review_document(path, issue_number=42, iteration=1)

    # Assert
    remediation = result.findings[0].remediation
    assert remediation.count("- [") == 3, remediation
    assert "Other:" in remediation
    assert "Extend the blocklist" in remediation
    assert "**Touched commit:**" not in remediation


_FENCED_FINDING = textwrap.dedent(
    """\
    ### B1 — Quote the guide **(BLOCKING)** — aie (1/1 aie)
    **Reference:** `src/sdlc/style-guides/markdown.md`

    **Issue:** The guide states the rule as:

    ```markdown
    ### Do

        Indented sample.

    ### Don't
    ```

    and a reviewer may quote a whole finding heading to discuss it:

    ```markdown
    ### B9 — Phantom finding **(BLOCKING)** — aie (1/1 aie)
    ## Tier 2 — Advisory
    ```

    which is prose, not structure.

    **Remediation:**
    - [x] Track fenced state while scanning. *(Recommended.)*
    - [ ] Other: ________________________________________________

    **Touched commit:** `abc1234`
    """
)


def test_parse_review_document_should_keep_a_fenced_heading_in_the_issue_text(
    tmp_path,
):
    """Test a `###` line inside a fence stays issue text instead of aborting.

    Given:
        A blocking finding whose Issue quotes a fenced Markdown sample
        containing `### Do` and an indented line.
    When:
        parse_review_document is called.
    Then:
        It should return the finding rather than raising, with the fenced
        sample preserved verbatim including its indentation.
    """
    # Arrange
    path = tmp_path / "review-1.md"
    path.write_text(_review_document(blocking=_FENCED_FINDING))

    # Act
    result = parse_review_document(path, issue_number=42, iteration=1)

    # Assert
    assert [f.id for f in result.findings] == ["B1"]
    issue = result.findings[0].issue
    assert "### Do" in issue
    assert "### Don't" in issue
    assert "    Indented sample." in issue


def test_parse_review_document_should_ignore_a_finding_heading_inside_a_fence(
    tmp_path,
):
    """Test a quoted finding heading does not become a second finding.

    Given:
        A blocking finding whose Issue quotes `### B9 — … **(BLOCKING)**`
        inside a fenced block.
    When:
        parse_review_document is called.
    Then:
        Only the real finding should be returned, and the quoted heading
        should survive as issue text.
    """
    # Arrange
    path = tmp_path / "review-1.md"
    path.write_text(_review_document(blocking=_FENCED_FINDING))

    # Act
    result = parse_review_document(path, issue_number=42, iteration=1)

    # Assert
    assert [f.id for f in result.findings] == ["B1"]
    assert "B9 — Phantom finding" in result.findings[0].issue


def test_parse_review_document_should_ignore_a_tier_heading_inside_a_fence(
    tmp_path,
):
    """Test a fenced tier heading does not end the findings region.

    Given:
        A blocking finding quoting `## Tier 2 — Advisory` inside a fence, and
        a real advisory finding under the real Tier 2 heading below it.
    When:
        parse_review_document is called.
    Then:
        The advisory finding should still be parsed, and be tiered advisory.
    """
    # Arrange
    path = tmp_path / "review-1.md"
    path.write_text(
        _review_document(blocking=_FENCED_FINDING, advisory=_ADVISORY_FINDING)
    )

    # Act
    result = parse_review_document(path, issue_number=42, iteration=1)

    # Assert
    assert [f.id for f in result.findings] == ["B1", "A1"]
    assert result.findings[1].severity == "advisory"


_FENCED_FIELD_FINDING = textwrap.dedent(
    """\
    ### B1 — Quote the template **(BLOCKING)** — aie (1/1 aie)
    **Reference:** `src/sdlc/pr_state.py:331`

    **Issue:** A template-conformant finding carries its fields like this:

    ```markdown
    **Reference:** `made/up.py:999`
    **Touched commit:** `deadbee`
    ```

    which is a sample, not this finding's own attribution.

    **Remediation:**
    - [x] Make the extractor fence-aware. *(Recommended.)*
    - [ ] Other: ________________________________________________

    **Touched commit:** `abc1234`
    """
)


def test_parse_review_document_should_ignore_a_reference_inside_a_fence(
    tmp_path,
):
    """Test a fenced `**Reference:**` sample does not become the reference.

    Given:
        A blocking finding that quotes a fenced template sample carrying its
        own `**Reference:**` line ABOVE the finding's real Reference, so the
        template's usual ordering cannot be what protects the parse.
    When:
        parse_review_document is called.
    Then:
        The finding's reference should be the real one outside the fence, so
        the in-place re-review cannot write a fabricated citation back into
        the document.
    """
    # Arrange
    leading_fence = textwrap.dedent(
        """\
        ### B1 — Quote the template first **(BLOCKING)** — aie (1/1 aie)

        A finding may quote the shape before stating its own:

        ```markdown
        **Reference:** `made/up.py:999`
        ```

        **Reference:** `src/sdlc/pr_state.py:331`

        **Issue:** The extractor took the leftmost match.

        **Remediation:**
        - [x] Make the extractor fence-aware. *(Recommended.)*
        - [ ] Other: ________________________________________________

        **Touched commit:** `abc1234`
        """
    )
    path = tmp_path / "review-1.md"
    path.write_text(_review_document(blocking=leading_fence))

    # Act
    result = parse_review_document(path, issue_number=42, iteration=1)

    # Assert
    assert result.findings[0].reference == "`src/sdlc/pr_state.py:331`"


def test_parse_review_document_should_ignore_a_touched_commit_inside_a_fence(
    tmp_path,
):
    """Test a fenced `**Touched commit:**` sample does not become the sha.

    Given:
        A blocking finding whose Issue quotes a fenced template sample
        carrying its own `**Touched commit:**` line above the real trailing
        one.
    When:
        parse_review_document is called.
    Then:
        The finding's touched commit should be the real trailing sha, since
        the value drives `git commit --fixup` through the fixup mapping.
    """
    # Arrange
    path = tmp_path / "review-1.md"
    path.write_text(_review_document(blocking=_FENCED_FIELD_FINDING))

    # Act
    result = parse_review_document(path, issue_number=42, iteration=1)

    # Assert
    assert result.findings[0].touched_commit == "`abc1234`"


def test_parse_review_document_should_raise_when_a_fence_is_never_closed(
    tmp_path,
):
    """Test an unbalanced fence is reported instead of swallowing findings.

    Given:
        A two-finding document whose first finding quotes a fenced block that
        is never closed, so every later line reads as fenced.
    When:
        parse_review_document is called.
    Then:
        It should raise, naming the line the fence was opened on, rather than
        returning a short enumeration the in-place rewrite would then delete
        the missing findings from.
    """
    # Arrange
    unclosed = _BLOCKING_FINDING.replace(
        "**Issue:** The symbol `foo` should be `bar` because the convention "
        "says so.",
        "**Issue:** Consider:\n\n```python\ndef f():\n    pass\n",
    )
    path = tmp_path / "review-1.md"
    path.write_text(
        _review_document(blocking=unclosed, advisory=_ADVISORY_FINDING)
    )

    # Act & assert
    with pytest.raises(ValueError, match="unclosed code fence opened at line"):
        parse_review_document(path, issue_number=42, iteration=1)


def test_parse_review_document_should_keep_an_em_dash_inside_a_blocking_title(
    tmp_path,
):
    """Test a blocking title containing an em dash is not truncated.

    Given:
        A blocking heading whose title itself contains ` — ` ahead of the
        `**(BLOCKING)**` marker and the role attribution.
    When:
        parse_review_document is called.
    Then:
        The whole title should survive and the attribution should be dropped.
    """
    # Arrange
    heading = (
        "### B1 — Empty patch claim is false — the usual case "
        "**(BLOCKING)** — aie (1/5 aie)"
    )
    blocking = _BLOCKING_FINDING.replace(
        "### B1 — Rename foo to bar **(BLOCKING)** — aie (3/10 aie)", heading
    )
    path = tmp_path / "review-1.md"
    path.write_text(_review_document(blocking=blocking))

    # Act
    result = parse_review_document(path, issue_number=42, iteration=1)

    # Assert
    assert result.findings[0].title == (
        "Empty patch claim is false — the usual case"
    )


def test_render_outline_should_keep_the_enumeration_and_drop_the_bodies(tmp_path):
    """Test the outline carries every finding but none of their prose.

    Given:
        A review document with a finding in each severity tier.
    When:
        render_outline is called.
    Then:
        It should keep every heading and single-line labelled field and drop
        every Issue paragraph and remediation checkbox, so the finding-set
        enumeration survives while the bulk does not.
    """
    # Arrange
    path = tmp_path / "review-1.md"
    path.write_text(
        _review_document(
            blocking=_BLOCKING_FINDING,
            advisory=_ADVISORY_FINDING,
            incidental=_INCIDENTAL_FINDING,
        )
    )

    # Act
    outline = render_outline(path)

    # Assert
    for heading in ("### B1 —", "### A1 —", "### I1 —"):
        assert heading in outline, heading
    assert outline.count("**Reference:**") == 3
    assert outline.count("**Touched commit:**") == 3
    assert "**Issue:**" not in outline
    assert "- [x]" not in outline
    assert "The symbol `foo` should be `bar`" not in outline


def test_render_outline_should_mark_each_elided_body_once(tmp_path):
    """Test a removed body leaves a visible, countable gap.

    Given:
        Three findings whose bodies are elided.
    When:
        render_outline is called.
    Then:
        It should emit exactly one marker per finding, naming the fetch. A
        silent gap is what would let a consumer work from the outline and
        invent a body it never read.
    """
    # Arrange
    path = tmp_path / "review-1.md"
    path.write_text(
        _review_document(
            blocking=_BLOCKING_FINDING,
            advisory=_ADVISORY_FINDING,
            incidental=_INCIDENTAL_FINDING,
        )
    )

    # Act
    outline = render_outline(path)

    # Assert
    assert outline.count("sdlc_review_findings") == 3


def test_render_outline_should_pass_the_non_finding_sections_through(tmp_path):
    """Test the ledgers and cross-cutting decisions survive verbatim.

    Given:
        A document whose header and trailing sections carry the state a
        re-review must preserve across an in-place rewrite.
    When:
        render_outline is called.
    Then:
        Those regions should appear byte-for-byte, since the outline exists
        partly to stop a consumer having to read them back from disk.
    """
    # Arrange
    path = tmp_path / "review-1.md"
    document = _review_document(blocking=_BLOCKING_FINDING)
    path.write_text(document)
    header = document.split("## Tier 1")[0]

    # Act
    outline = render_outline(path)

    # Assert
    assert outline.startswith(header)
    assert "## Cross-cutting decisions" in outline
    assert "## Tier 1 — Blocking" in outline
    assert "## Tier 2 — Advisory" in outline


def test_render_outline_should_round_trip_as_a_review_document(tmp_path):
    """Test the outline is itself parseable, with the same enumeration.

    Given:
        A review document with three findings.
    When:
        The outline is parsed as a review document in its own right.
    Then:
        It should yield the same ids, severities, references and titles with
        empty issues AND empty remediations — the property every consumer of
        the outline depends on, since a lost id is a finding deleted with no
        disposition, and a marker captured as issue text is a body a consumer
        can mistake for one it has read.
    """
    # Arrange
    path = tmp_path / "review-1.md"
    path.write_text(
        _review_document(
            blocking=_BLOCKING_FINDING,
            advisory=_ADVISORY_FINDING,
            incidental=_INCIDENTAL_FINDING,
        )
    )
    outline_path = tmp_path / "outline.md"
    outline_path.write_text(render_outline(path))

    # Act
    original = parse_review_document(path, issue_number=42, iteration=1)
    echoed = parse_review_document(outline_path, issue_number=42, iteration=1)

    # Assert
    fields = lambda r: [
        (f.id, f.severity, f.reference, f.title, f.touched_commit) for f in r.findings
    ]
    assert fields(echoed) == fields(original)
    assert all(not f.remediation.strip() for f in echoed.findings)
    assert all(not f.issue.strip() for f in echoed.findings)


def test_render_outline_should_mark_an_elided_body_that_is_entirely_fenced(tmp_path):
    """Test a body with nothing outside a fence still announces its elision.

    Given:
        A finding whose whole body is a fenced sample, with no unfenced prose
        and no remediation checklist to stand in for one.
    When:
        The outline is rendered.
    Then:
        It should still carry exactly one marker for that finding. The marker
        is the mechanism: a body dropped without one reads as a finding that
        simply has no body, so nothing tells a consumer to fetch it.
    """
    # Arrange
    fenced = (
        "### A1 — a fenced-only body — reviewer (1/1)\n"
        "**Reference:** `b.py:2`\n"
        "\n"
        "```python\n"
        'offending = "code"\n'
        "```\n"
        "\n"
        "**Touched commit:** `def5678`\n"
    )
    path = tmp_path / "review-1.md"
    path.write_text(_review_document(blocking=_BLOCKING_FINDING, advisory=fenced))

    # Act
    outline = render_outline(path)

    # Assert
    parsed = parse_review_document(path, issue_number=42, iteration=1)
    assert outline.count("body elided") == len(parsed.findings)
    assert 'offending = "code"' not in outline


def test_parse_review_document_should_keep_a_body_opening_with_a_bold_span(tmp_path):
    """Test prose that begins in bold is not mistaken for a field label.

    Given:
        A finding whose body opens with `**Criterion #15**` and continues in
        a later paragraph opening `**(a) …**` — ordinary emphasis, not a
        labelled field.
    When:
        The document is parsed.
    Then:
        The whole body should survive. Terminating on any bold-leading line
        drops evidence out of the body that the mandatory fetch serves, and
        it does so silently.
    """
    # Arrange
    bold = (
        "### A1 — a body that opens in bold — reviewer (1/1)\n"
        "**Reference:** `b.py:2`\n"
        "\n"
        "**Criterion #15** says the non-repository case writes a null base.\n"
        "\n"
        "**(a) The third door.** The gate names two dispositions, not three.\n"
        "\n"
        "- [x] Emit `null` for the absent fields.\n"
        "\n"
        "**Touched commit:** `def5678`\n"
    )
    path = tmp_path / "review-1.md"
    path.write_text(_review_document(blocking=_BLOCKING_FINDING, advisory=bold))

    # Act
    parsed = parse_review_document(path, issue_number=42, iteration=1)

    # Assert
    issue = next(f.issue for f in parsed.findings if f.id == "A1")
    assert "Criterion #15" in issue
    assert "The third door" in issue


def test_render_outline_should_ignore_a_finding_heading_inside_a_fence(tmp_path):
    """Test a quoted heading is not treated as a finding to elide.

    Given:
        A finding whose Issue text quotes a heading in a fenced block — which
        this project's own review documents routinely do, since the artifacts
        under review are review documents.
    When:
        render_outline is called.
    Then:
        It should elide the whole body including the fence, and emit one
        marker rather than treating the quoted heading as a second finding.
    """
    # Arrange
    finding = textwrap.dedent(
        """\
        ### B1 — Quoting a heading **(BLOCKING)** — aie (1/10 aie)
        **Reference:** `src/sdlc/server.py:64`

        **Issue:** The document renders this:

        ```
        ### B9 — A quoted finding **(BLOCKING)** — aie
        **Reference:** `nowhere.py:1`
        ```

        **Remediation:**
        - [x] Fence it. *(Recommended — the parser skips fenced headings.)*
        - [ ] Other: ________________________________________________

        **Touched commit:** `abc1234`
        """
    )
    path = tmp_path / "review-1.md"
    path.write_text(_review_document(blocking=finding))

    # Act
    outline = render_outline(path)

    # Assert
    assert outline.count("sdlc_review_findings") == 1
    assert "### B9" not in outline
    assert "`nowhere.py:1`" not in outline
    assert outline.count("**Reference:**") == 1


def _reviews_document(tmp_path, body):
    """Write a review document at the containment-approved location."""
    directory = tmp_path / ".sdlc" / "reviews" / "issue-#42"
    directory.mkdir(parents=True)
    path = directory / "review-1.md"
    path.write_text(body)
    return path


def test_render_findings_should_return_only_the_requested_bodies(
    tmp_path, monkeypatch
):
    """Test a fetch serves the named findings and nothing else.

    Given:
        A document with three findings and a request for one of them.
    When:
        render_findings is called with that id.
    Then:
        It should return that finding's full body and omit the others, so a
        consumer pays only for what it asked for.
    """
    # Arrange
    monkeypatch.chdir(tmp_path)
    path = _reviews_document(
        tmp_path,
        _review_document(
            blocking=_BLOCKING_FINDING,
            advisory=_ADVISORY_FINDING,
            incidental=_INCIDENTAL_FINDING,
        ),
    )

    # Act
    result = render_findings(path, ["A1"])

    # Assert
    assert "A1" in result
    assert "readability nit" in result
    assert "Group stdlib imports first." in result
    assert "B1" not in result
    assert "I1" not in result


def test_render_findings_should_order_the_result_by_severity(tmp_path, monkeypatch):
    """Test a batch fetch comes back in the order a consumer spends attention.

    Given:
        A request naming an incidental finding before a blocking one.
    When:
        render_findings is called.
    Then:
        The blocking finding should come first, matching the order the
        seeded block and the implement walk both use.
    """
    # Arrange
    monkeypatch.chdir(tmp_path)
    path = _reviews_document(
        tmp_path,
        _review_document(
            blocking=_BLOCKING_FINDING,
            advisory=_ADVISORY_FINDING,
            incidental=_INCIDENTAL_FINDING,
        ),
    )

    # Act
    result = render_findings(path, ["I1", "A1", "B1"])

    # Assert
    assert result.index("B1") < result.index("A1") < result.index("I1")


def test_render_findings_should_name_an_id_it_could_not_find(tmp_path, monkeypatch):
    """Test an unknown id is reported rather than silently dropped.

    Given:
        A request naming a finding that is not in the document.
    When:
        render_findings is called.
    Then:
        It should name the missing id in the result. Silently returning a
        short answer is how a consumer ends up dispositioning a finding it
        was never shown.
    """
    # Arrange
    monkeypatch.chdir(tmp_path)
    path = _reviews_document(tmp_path, _review_document(blocking=_BLOCKING_FINDING))

    # Act
    result = render_findings(path, ["B1", "B9"])

    # Assert
    assert "B9" in result
    assert "not found" in result.lower()


def _sized_finding(finding_id, size):
    """Render a finding block whose Issue paragraph is ``size`` characters long."""
    marker = " **(BLOCKING)**" if finding_id.startswith("B") else ""
    return (
        f"### {finding_id} — Finding {finding_id}{marker} — general-purpose (1/1)\n"
        f"**Reference:** `src/m_{finding_id}.py:1`\n\n"
        f"**Issue:** {'x' * size}\n\n"
        "**Remediation:**\n- [x] Fix it.\n- [ ] Other: ___\n"
    )


def _sized_document(tmp_path, blocking_sizes, advisory_sizes):
    """Write a document of blocking then advisory findings with the given Issue sizes."""
    blocking = "\n---\n\n".join(_sized_finding(f"B{n}", size) for n, size in enumerate(blocking_sizes, 1))
    advisory = "\n---\n\n".join(_sized_finding(f"A{n}", size) for n, size in enumerate(advisory_sizes, 1))
    return _reviews_document(tmp_path, _review_document(blocking=blocking, advisory=advisory))


_FETCHED = re.compile(r"^  \d+\. \[\w+\] (\S+) — ", re.M)
_REST = re.compile(r"^  Not rendered \(return limit\): .*sdlc_review_findings\('[^']+', \[([^\]]*)\]\)", re.M)


def _fetch_all(path, ids):
    """Follow each `Not rendered` line to exhaustion; return every result."""
    results = [render_findings(path, ids)]
    while (rest := _REST.search(results[-1])) and len(results) <= len(ids) + 1:
        results.append(render_findings(path, re.findall(r'"([^"]+)"', rest[1])))
    return results


_SIZES = st.lists(st.integers(min_value=0, max_value=70_000), max_size=4)


# The working directory is set once per test and every example rewrites the
# same document under it, so sharing the function-scoped fixtures is safe.
@settings(max_examples=40, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(blocking=_SIZES, advisory=_SIZES, data=st.data())
def test_render_findings_should_page_any_request_within_the_return_limit(blocking, advisory, data, tmp_path, monkeypatch):
    """Test the paging loop bounds every return and loses no finding.

    Given:
        A document of up to four blocking and four advisory findings, each
        Issue between empty and longer than the return limit, and a request
        of existing and unknown ids in any order, repeats included.
    When:
        render_findings is called, then called again with each `Not
        rendered` line's ids until none is named.
    Then:
        Every return rendering more than one body should be within
        RETURN_LIMIT, every return should render at least one body when any
        requested id exists, and the returns together should render each
        requested existing id exactly once, in severity order.
    """
    # Arrange
    assume(blocking or advisory)
    monkeypatch.chdir(tmp_path)
    shutil.rmtree(tmp_path / ".sdlc", ignore_errors=True)
    path = _sized_document(tmp_path, blocking, advisory)
    existing = [f"B{n}" for n in range(1, len(blocking) + 1)] + [f"A{n}" for n in range(1, len(advisory) + 1)]
    ids = data.draw(st.lists(st.sampled_from(existing + ["Z1", "Z2"]), min_size=1, max_size=10))

    # Act
    results = _fetch_all(path, ids)

    # Assert
    fetched = [_FETCHED.findall(result) for result in results]
    for result, rendered in zip(results, fetched):
        if len(rendered) > 1:
            assert len(result) <= RETURN_LIMIT
        if set(ids) & set(existing):
            assert rendered
    assert [i for batch in fetched for i in batch] == [i for i in existing if i in ids]


def test_render_findings_should_render_one_oversized_finding_and_name_the_rest(tmp_path, monkeypatch):
    """Test a finding larger than the limit is still served, alone.

    Given:
        A blocking finding whose Issue alone exceeds RETURN_LIMIT, and a
        small advisory finding.
    When:
        render_findings is called with both ids.
    Then:
        It should render the oversized finding and name the other on its
        `Not rendered` line.
    """
    # Arrange
    monkeypatch.chdir(tmp_path)
    path = _sized_document(tmp_path, [RETURN_LIMIT + 1_000], [10])

    # Act
    result = render_findings(path, ["B1", "A1"])

    # Assert
    assert _FETCHED.findall(result) == ["B1"]
    assert re.findall(r'"([^"]+)"', _REST.search(result)[1]) == ["A1"]


def test_render_findings_should_refuse_a_path_outside_the_reviews_directory(
    tmp_path, monkeypatch
):
    """Test the fetch cannot be pointed at an arbitrary file.

    Given:
        A path outside `.sdlc/reviews/`, which is where every review
        document lives.
    When:
        render_findings is called with it.
    Then:
        It should raise, naming the path. The argument reaches the
        filesystem and arrives from a prompt, so the location is checked
        rather than assumed.
    """
    # Arrange
    monkeypatch.chdir(tmp_path)
    outside = tmp_path / "secrets.md"
    outside.write_text(_review_document(blocking=_BLOCKING_FINDING))

    # Act & assert
    with pytest.raises(ValueError, match="secrets.md"):
        render_findings(outside, ["B1"])


def test_render_findings_should_match_the_full_render_for_the_same_finding(
    tmp_path, monkeypatch
):
    """Test a fetched body is the body the full render would have carried.

    Given:
        The same document rendered in full and fetched one finding at a
        time.
    When:
        Both renderings of a finding are compared.
    Then:
        The fetched text should carry the same issue and remediation, so
        disclosure changes when a consumer reads a body and never what it
        reads.
    """
    # Arrange
    monkeypatch.chdir(tmp_path)
    path = _reviews_document(
        tmp_path, _review_document(blocking=_BLOCKING_FINDING, advisory=_ADVISORY_FINDING)
    )
    parsed = parse_review_document(path, issue_number=42, iteration=1)
    expected = next(f for f in parsed.findings if f.id == "B1")

    # Act
    result = render_findings(path, ["B1"])

    # Assert
    assert expected.issue in result
    for line in expected.remediation.splitlines():
        assert line in result


def test_the_bundled_template_should_head_cross_cutting_sections_with_a_pass(
    tmp_path,
):
    """Test a document built from the shipped template can be elided.

    Given:
        The template is appended verbatim to every review prompt and the
        skill tells the consolidator to follow it exactly, so its heading is
        the one an agent copies.
    When:
        A two-pass document is built using that heading and rendered.
    Then:
        The superseded section's body should go and the operative one should
        stay. An unnumbered heading matches nothing, so no section is ever
        elided and they accumulate for the life of the chain — while three
        documents claim the opposite.
    """
    # Arrange
    template = (REVIEW_TEMPLATE_PATH).read_text()
    heading = next(
        line
        for line in template.splitlines()
        if line.startswith("## ") and "cross-cutting" in line.lower()
    )
    path = tmp_path / "review-1.md"
    document = _review_document(blocking=_BLOCKING_FINDING).replace(
        "# PR #42 — Round 1 Review\n",
        "# PR #42 — Round 1 Review\n\n**Pass 2** — 1 blocking, 0 advisory, 0 incidental open.\n",
        1,
    )
    path.write_text(
        document
        + f"\n{heading.replace('<k>', '1')}\n\nSuperseded reasoning.\n"
        + f"\n{heading.replace('<k>', '2')}\n\nOperative reasoning.\n"
    )

    # Act
    outline = render_outline(path)

    # Assert
    assert "Superseded reasoning." not in outline
    assert "Operative reasoning." in outline


def test_render_outline_should_elide_a_superseded_cross_cutting_section(tmp_path):
    """Test a past pass's decisions do not ride along on every later pass.

    Given:
        A pass-4 document carrying its own cross-cutting section and those
        of passes 2 and 3, which accumulate and roughly double each round.
    When:
        render_outline is called.
    Then:
        It should keep the current pass's section and elide the earlier
        numbered ones, naming the document to read them in. Only the
        current pass's decisions are operative; the rest are history.
    """
    # Arrange
    path = tmp_path / "review-1.md"
    path.write_text(
        _review_document(blocking=_BLOCKING_FINDING).replace(
            "## Cross-cutting decisions\n\nNone.",
            "## Cross-cutting decisions\n\nThe original theme.\n\n"
            "## Pass 2 — cross-cutting decisions\n\nSuperseded theme two.\n\n"
            "## Pass 3 — cross-cutting decisions\n\nSuperseded theme three.\n\n"
            "## Pass 4 — cross-cutting decisions\n\nThe operative theme.",
        ).replace("# PR #42 — Round 1 Review", "# PR #42 — Round 1 Review\n\n**Pass 4** — 1 blocking open."),
    )

    # Act
    outline = render_outline(path)

    # Assert
    assert "The operative theme." in outline
    assert "Superseded theme two." not in outline
    assert "Superseded theme three." not in outline
    # The headings stay, so the elision is visible and the history findable.
    assert "## Pass 2 — cross-cutting decisions" in outline
    assert "## Pass 3 — cross-cutting decisions" in outline
    assert outline.count("superseded") >= 2


def test_render_outline_should_keep_an_unnumbered_cross_cutting_section(tmp_path):
    """Test only a section that names an earlier pass is treated as history.

    Given:
        A document whose cross-cutting section carries no pass number, so
        nothing establishes that a later pass superseded it.
    When:
        render_outline is called.
    Then:
        It should keep the section. Eliding by position would drop an
        operative section on any document that orders them differently.
    """
    # Arrange
    path = tmp_path / "review-1.md"
    path.write_text(
        _review_document(blocking=_BLOCKING_FINDING).replace(
            "None.", "A theme with no pass number."
        )
    )

    # Act
    outline = render_outline(path)

    # Assert
    assert "A theme with no pass number." in outline


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("review-3/round-1.md", 3),
        (".sdlc/reviews/issue-#40/review-3/round-2.md", 3),
        ("review-3/round-1.meta.json", None),
        ("review-3/overview.html", None),
        ("review-3/notes.md", None),
        ("round-1.md", None),
        ("review-x/round-1.md", None),
    ],
)
def test_iteration_of_should_name_the_review_a_round_document_belongs_to(name, expected):
    """Test the round-file naming is read in one place.

    Given:
        A round-1 path, a later-round path, a metadata file, another file in a
        review directory, a round name outside one, and a non-numeric review
        directory.
    When:
        iteration_of is called.
    Then:
        It should return the review number for round documents and None
        otherwise.
    """
    # Act
    result = pr_state.iteration_of(name)

    # Assert
    assert result == expected


# Directory prefixes of zero or more path segments, as a review path may carry.
_directory_prefixes = st.lists(
    st.from_regex(r"[A-Za-z0-9_#.-]{1,8}", fullmatch=True).filter(
        lambda segment: segment not in (".", "..")
    ),
    max_size=4,
).map(lambda segments: "".join(f"{segment}/" for segment in segments))


@given(
    review=st.integers(min_value=1),
    round=st.integers(min_value=1),
    prefix=_directory_prefixes,
)
@settings(max_examples=100)
def test_iteration_of_should_recover_the_review_number_from_any_round_document_name(
    review, round, prefix
):
    """Test every round document's path yields the review it belongs to.

    Given:
        Any review number N >= 1, any round k >= 1, and any directory prefix.
    When:
        iteration_of is called on `<prefix>review-N/round-k.md`.
    Then:
        It should return N.
    """
    # Arrange
    name = f"review-{review}/round-{round}.md"

    # Act
    result = pr_state.iteration_of(prefix + name)

    # Assert
    assert result == review


@given(
    review=st.integers(min_value=1),
    round=st.integers(min_value=1),
    prefix=_directory_prefixes,
    ending=st.sampled_from([".meta.json", ".bak", ".md.bak", ".x.md", ".1.2.md"]),
)
@settings(max_examples=100)
def test_iteration_of_should_return_none_for_any_other_ending_of_a_round_stem(
    review, round, prefix, ending
):
    """Test a name that only begins like a round document is not one.

    Given:
        Any round document stem `review-N/round-k`, under any directory
        prefix, ending in something other than `.md`: a metadata suffix, a
        backup suffix, or an extra dot segment.
    When:
        iteration_of is called on it.
    Then:
        It should return None.
    """
    # Arrange
    stem = f"review-{review}/round-{round}"
    # Act
    result = pr_state.iteration_of(prefix + stem + ending)

    # Assert
    assert result is None


def test_iterations_should_be_empty_when_the_directory_is_missing(tmp_path):
    """Test a review directory that does not exist holds no review.

    Given:
        A path with no directory at it.
    When:
        iterations is called with that directory.
    Then:
        It should return an empty list.
    """
    # Act
    found = pr_state.iterations(7, tmp_path / "absent")

    # Assert
    assert found == []


def test_iterations_should_count_each_review_once_across_its_round_files(tmp_path):
    """Test a review's later rounds contribute its number once, and other files nothing.

    Given:
        review-1/round-1.md, review-3/round-1.md, review-3/round-2.md and
        review-3/round-10.md, plus review-5/round-2.md with no round 1,
        review-x/round-1.md and notes.md.
    When:
        iterations is called with that directory.
    Then:
        It should return [1, 3]: a review directory without round 1 is not a
        review.
    """
    # Arrange
    for name in [
        "review-1/round-1.md",
        "review-3/round-1.md",
        "review-3/round-2.md",
        "review-3/round-10.md",
        "review-5/round-2.md",
        "review-x/round-1.md",
        "notes.md",
    ]:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# Review\n")

    # Act
    found = pr_state.iterations(7, tmp_path)

    # Assert
    assert found == [1, 3]


def test_iterations_should_not_count_a_review_directory_holding_only_a_dispatch_record(tmp_path):
    """Test an interrupted round's directory consumes no review number.

    Given:
        review-1/round-1.md, and a review-2/ holding only a dispatch record.
    When:
        iterations is called with that directory.
    Then:
        It should return [1].
    """
    # Arrange
    _write_round(tmp_path, 1, 1, "# Review\n")
    dispatch_record.mint(
        pr_state.review_dir(tmp_path, 2),
        at=_AT,
        document=pr_state.round_path(tmp_path, 2, 1).as_posix(),
    )

    # Act
    found = pr_state.iterations(7, tmp_path)

    # Assert
    assert found == [1]


# Sets of (review, round) pairs; `_write_round` writes each as its round file.
_review_rounds = st.sets(st.tuples(st.integers(1, 30), st.integers(1, 12)), max_size=12)


@given(_review_rounds)
@settings(max_examples=100)
def test_iterations_should_return_the_sorted_unique_reviews_of_any_round_files(pairs):
    """Test the iteration numbers are exactly the reviews with a round 1, sorted, each once.

    Given:
        Any set of `review-<n>/round-<k>.md` files.
    When:
        iterations is called on a directory holding them.
    Then:
        It should return the sorted, distinct `<n>` whose round 1 is present.
    """
    # Arrange
    with tempfile.TemporaryDirectory() as raw:
        directory = Path(raw)
        for review, round in pairs:
            _write_round(directory, review, round, "# Review\n")

        # Act
        found = pr_state.iterations(7, directory)

    # Assert
    assert found == sorted({review for review, round in pairs if round == 1})


def test_rounds_should_be_empty_when_the_directory_is_missing(tmp_path):
    """Test a review directory that does not exist holds no round.

    Given:
        A path with no directory at it.
    When:
        rounds is called for review 1.
    Then:
        It should return an empty list.
    """
    # Act
    found = pr_state.rounds(tmp_path / "absent", 1)

    # Assert
    assert found == []


def test_rounds_should_list_only_canonical_round_names_of_the_review(tmp_path):
    """Test a round is round-<k>.md alone; round-0.md, round-02.md and other reviews' files are not rounds.

    Given:
        review-2/ holding round-1.md, round-0.md, round-02.md, round-3.md,
        round-3.meta.json and notes.md, plus review-20/round-2.md and
        review-1/round-4.md.
    When:
        rounds is called for review 2.
    Then:
        It should return [1, 3].
    """
    # Arrange
    for name in [
        "review-2/round-1.md",
        "review-2/round-0.md",
        "review-2/round-02.md",
        "review-2/round-3.md",
        "review-2/round-3.meta.json",
        "review-2/notes.md",
        "review-20/round-2.md",
        "review-1/round-4.md",
    ]:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# Review\n")

    # Act
    found = pr_state.rounds(tmp_path, 2)

    # Assert
    assert found == [1, 3]


def test_rounds_should_omit_round_one_when_its_file_is_absent(tmp_path):
    """Test a later round without round-1.md does not imply round 1.

    Given:
        review-2/round-2.md only.
    When:
        rounds is called for review 2.
    Then:
        It should return [2].
    """
    # Arrange
    _write_round(tmp_path, 2, 2, "# Review\n")

    # Act
    found = pr_state.rounds(tmp_path, 2)

    # Assert
    assert found == [2]


@given(_review_rounds, st.integers(1, 30))
@settings(max_examples=100)
def test_rounds_should_return_the_sorted_unique_rounds_of_one_review(pairs, review):
    """Test the rounds are exactly that review's round files, sorted, each once.

    Given:
        Any set of (n, k) pairs, k from 1 to 12, each written as
        `review-<n>/round-<k>.md`, and any review number.
    When:
        rounds is called on a directory holding them.
    Then:
        It should return the sorted rounds of that review's files alone.
    """
    # Arrange
    with tempfile.TemporaryDirectory() as raw:
        directory = Path(raw)
        for n, k in pairs:
            _write_round(directory, n, k, "# Review\n")

        # Act
        found = pr_state.rounds(directory, review)

    # Assert
    assert found == sorted(k for n, k in pairs if n == review)


def test_load_review_findings_should_raise_when_no_review_dir(tmp_path, monkeypatch):
    """Test loading findings fails clearly when no review dir exists.

    Given:
        A working directory with no .sdlc/reviews/issue-#7 directory.
    When:
        load_review_findings(7) is called.
    Then:
        It should raise ValueError naming the missing directory.
    """
    # Arrange
    monkeypatch.chdir(tmp_path)

    # Act & assert
    with pytest.raises(ValueError, match="does not exist"):
        pr_state.load_review_findings(7)


_AT = "2026-01-01T00:00:00Z"


def _phased_round(directory, *, finalized, sealed):
    """Write review 1's round 1 as a phased round: a dispatch record names it.

    ``finalized`` marks the record's finalize phase served; ``sealed``
    writes its token on the header's `**Round token:**` line.
    """
    document = pr_state.round_path(directory, 1, 1)
    document.parent.mkdir(parents=True, exist_ok=True)
    token = dispatch_record.mint(document.parent, at=_AT, document=document.as_posix())
    if finalized:
        path = dispatch_record.record_path(document.parent, token)
        dispatch_record.advance(path, dispatch_record.load(path), "finalized", at=_AT)
    body = _review_document(blocking=_BLOCKING_FINDING)
    if sealed:
        body = body.replace("\n", f"\n\n**Round token:** `{token}`\n", 1)
    document.write_text(body)
    return document, token


def test_parse_review_document_should_parse_a_document_written_before_phases(tmp_path):
    """Test a round with no dispatch record and no metadata token reads as before.

    Given:
        A review-1.md no dispatch record names and with no metadata.
    When:
        parse_review_document is called with the seal checked.
    Then:
        It should return what the unsealed read returns.
    """
    # Arrange
    document = tmp_path / "review-1.md"
    document.write_text(_review_document(blocking=_BLOCKING_FINDING))

    # Act
    result = parse_review_document(document, 7, 1)

    # Assert
    assert result == parse_review_document(document, 7, 1, sealed=False)


@pytest.mark.parametrize("finalized", [False, True])
def test_parse_review_document_should_raise_when_a_phased_round_lacks_its_token(tmp_path, finalized):
    """Test a phased round written without its finalized token is refused.

    Given:
        A round-1.md that a dispatch record names, whose header carries no
        token, the record finalized or not.
    When:
        parse_review_document is called.
    Then:
        It should raise UnsealedRound.
    """
    # Arrange
    document, _ = _phased_round(tmp_path, finalized=finalized, sealed=False)

    # Act & assert
    with pytest.raises(dispatch_record.UnsealedRound):
        pr_state.parse_review_document(document, 7, 1)


def test_parse_review_document_should_raise_when_the_sealing_token_was_never_finalized(tmp_path):
    """Test a header token is a seal only once its round was finalized.

    Given:
        A phased round-1.md whose header carries its token, but whose
        record was never finalized.
    When:
        parse_review_document is called.
    Then:
        It should raise UnsealedRound.
    """
    # Arrange
    document, _ = _phased_round(tmp_path, finalized=False, sealed=True)

    # Act & assert
    with pytest.raises(dispatch_record.UnsealedRound):
        pr_state.parse_review_document(document, 7, 1)


def test_parse_review_document_should_parse_a_sealed_round(tmp_path):
    """Test a sealed phased round parses.

    Given:
        A phased round-1.md sealed by its finalized token, with metadata
        recording the same token.
    When:
        parse_review_document is called.
    Then:
        It should return the document's findings.
    """
    # Arrange
    document, token = _phased_round(tmp_path, finalized=True, sealed=True)
    Path(pr_state.metadata_path(document)).write_text(json.dumps({"round_token": token}))

    # Act
    result = pr_state.parse_review_document(document, 7, 1)

    # Assert
    assert [f.id for f in result.findings] == ["B1"]


def test_parse_review_document_should_parse_a_finalized_round_whose_records_were_lost(tmp_path):
    """Test finalized metadata stands in for a dispatch record that was not kept.

    Given:
        A sealed phased round-1.md whose metadata records its token and
        `finalized_at`, and whose `dispatch/` directory is then removed.
    When:
        parse_review_document is called.
    Then:
        It should return the document's findings.
    """
    # Arrange
    document, token = _phased_round(tmp_path, finalized=True, sealed=True)
    Path(pr_state.metadata_path(document)).write_text(
        json.dumps({"round_token": token, "finalized_at": _AT})
    )
    shutil.rmtree(document.parent / dispatch_record.DISPATCH_DIR)

    # Act
    result = pr_state.parse_review_document(document, 7, 1)

    # Assert
    assert [f.id for f in result.findings] == ["B1"]


def test_parse_review_document_should_refuse_a_round_whose_record_is_unreadable(tmp_path):
    """Test a corrupted dispatch record fails closed rather than unphasing its round.

    Given:
        A sealed phased round-1.md whose round.json is then truncated, and
        no metadata recording a round token.
    When:
        parse_review_document is called.
    Then:
        It should raise UnsealedRound naming the record as unreadable,
        rather than parse the document as a round written before phases.
    """
    # Arrange
    document, token = _phased_round(tmp_path, finalized=True, sealed=True)
    path = dispatch_record.record_path(document.parent, token)
    path.write_text(path.read_text()[:20])

    # Act & assert
    with pytest.raises(dispatch_record.UnsealedRound, match=re.escape(f"{token}/round.json (unreadable)")):
        pr_state.parse_review_document(document, 7, 1)


def test_parse_review_document_should_refuse_a_lost_record_without_finalized_metadata(tmp_path):
    """Test metadata that only proves dispatch does not stand in for a lost record.

    Given:
        A sealed phased round-1.md whose metadata records its token but no
        `finalized_at`, and whose `dispatch/` directory is then removed.
    When:
        parse_review_document is called.
    Then:
        It should raise UnsealedRound.
    """
    # Arrange
    document, token = _phased_round(tmp_path, finalized=True, sealed=True)
    Path(pr_state.metadata_path(document)).write_text(json.dumps({"round_token": token}))
    shutil.rmtree(document.parent / dispatch_record.DISPATCH_DIR)

    # Act & assert
    with pytest.raises(dispatch_record.UnsealedRound):
        pr_state.parse_review_document(document, 7, 1)


def test_parse_review_document_should_let_a_live_unfinalized_record_decide(tmp_path):
    """Test finalized metadata does not override a record that exists.

    Given:
        A sealed phased round-1.md whose record was never finalized, but
        whose metadata claims `finalized_at`.
    When:
        parse_review_document is called.
    Then:
        It should raise UnsealedRound.
    """
    # Arrange
    document, token = _phased_round(tmp_path, finalized=False, sealed=True)
    Path(pr_state.metadata_path(document)).write_text(
        json.dumps({"round_token": token, "finalized_at": _AT})
    )

    # Act & assert
    with pytest.raises(dispatch_record.UnsealedRound):
        pr_state.parse_review_document(document, 7, 1)


def test_parse_review_document_should_raise_when_only_the_metadata_records_a_token(tmp_path):
    """Test the metadata alone marks a round as phased.

    Given:
        A review-1.md no record names, whose metadata records a round token
        and whose header carries none.
    When:
        parse_review_document is called.
    Then:
        It should raise UnsealedRound.
    """
    # Arrange
    document = tmp_path / "review-1.md"
    document.write_text(_review_document(blocking=_BLOCKING_FINDING))
    Path(pr_state.metadata_path(document)).write_text(json.dumps({"round_token": "0123456789abcdef"}))

    # Act & assert
    with pytest.raises(dispatch_record.UnsealedRound):
        pr_state.parse_review_document(document, 7, 1)


def test_parse_review_document_should_read_an_unsealed_round_when_not_sealed(tmp_path):
    """Test a reader that only shows a document can read an unsealed round.

    Given:
        A phased round-1.md whose header lacks its token.
    When:
        parse_review_document is called with sealed=False.
    Then:
        It should return the document's findings.
    """
    # Arrange
    document, _ = _phased_round(tmp_path, finalized=False, sealed=False)

    # Act
    result = parse_review_document(document, 7, 1, sealed=False)

    # Assert
    assert [f.id for f in result.findings] == ["B1"]


def test_parse_review_document_should_name_the_record_that_made_a_round_phased(tmp_path):
    """Test the unsealed refusal says where the claim on the document lives.

    Given:
        A round-1.md an unfinalized dispatch record names, with no token.
    When:
        parse_review_document is called.
    Then:
        The UnsealedRound message should name that record's path.
    """
    # Arrange
    document, token = _phased_round(tmp_path, finalized=False, sealed=False)

    # Act & assert
    with pytest.raises(dispatch_record.UnsealedRound, match=re.escape(f"dispatch/{token}/round.json")):
        parse_review_document(document, 7, 1)


@pytest.mark.parametrize(
    ("heading", "roles"),
    [
        ("### B1 — A title **(BLOCKING)** — general-purpose (3/3 reviewers; 2 rated blocking, 1 advisory), python (1/3)", ("general-purpose", "python")),
        ("### B1 — A title — with a dash **(BLOCKING)** — `aie` (1/1)", ("aie",)),
        ("### B1 — A title with no attribution **(BLOCKING)**", ()),
        ("### B1 — A title **(BLOCKING)** — general-purpose, aie — 2/2 reviewers", ()),
        ("### B1 — A title **(BLOCKING)** — general-purpose (2/2), aie (1/2) — independent rediscovery", ()),
    ],
)
def test_parse_review_document_should_read_the_roles_a_heading_records(tmp_path, heading, roles):
    """Test a finding's role attribution is parsed off its heading.

    Given:
        A blocking finding whose heading carries an attribution with
        parenthesised agreement (commas inside), a backticked stem, none,
        or trailing prose after the roles.
    When:
        parse_review_document is called.
    Then:
        The finding's roles should be the stems in order, or none when any
        part of the attribution is not a stem, and its title should not
        include them.
    """
    # Arrange
    document = tmp_path / "review-1.md"
    document.write_text(_review_document(blocking=_BLOCKING_FINDING.replace(_BLOCKING_FINDING.splitlines()[0], heading, 1)))

    # Act
    finding = parse_review_document(document, 7, 1).findings[0]

    # Assert
    assert finding.roles == roles
    assert not set(roles) & set(finding.title.split())


def test_parse_review_document_should_read_the_roles_of_an_advisory_heading(tmp_path):
    """Test an advisory finding's roles come after the last separator.

    Given:
        An advisory heading whose title itself contains ` — `.
    When:
        parse_review_document is called.
    Then:
        Its roles should be read from the attribution after the last
        separator only.
    """
    # Arrange
    document = tmp_path / "review-1.md"
    document.write_text(_review_document(advisory="### A1 — Split — on a dash — docs (2/3), qa (1/3)\n**Reference:** `a.md`\n\nProse.\n- [x] Fix it.\n"))

    # Act
    finding = parse_review_document(document, 7, 1).findings[0]

    # Assert
    assert finding.roles == ("docs", "qa")
    assert finding.title == "Split — on a dash"


_STEMS = st.text(alphabet=string.ascii_lowercase + string.digits + "-_.", min_size=1, max_size=12).filter(
    lambda stem: stem[0].isalnum()
)
_AGREEMENT = st.text(alphabet=string.ascii_letters + string.digits + " /;,-", max_size=24).filter(
    lambda text: "—" not in text
)


@st.composite
def _attributions(draw):
    """Draw stems and an attribution naming them, each with an optional parenthetical."""
    stems = draw(st.lists(_STEMS, min_size=1, max_size=5))
    parts = []
    for stem in stems:
        part = f"`{stem}`" if draw(st.booleans()) else stem
        if draw(st.booleans()):
            inner = draw(_AGREEMENT)
            nested = f" ({draw(_AGREEMENT)})" if draw(st.booleans()) else ""
            part += f" ({inner}{nested})"
        parts.append(part)
    return stems, ", ".join(parts)


def _parse_heading(directory, attribution):
    """Parse a one-finding document whose blocking heading carries ``attribution``."""
    heading = f"### B1 — A title **(BLOCKING)** — {attribution}"
    document = directory / "review-1.md"
    document.write_text(_review_document(blocking=_BLOCKING_FINDING.replace(_BLOCKING_FINDING.splitlines()[0], heading, 1)))
    return parse_review_document(document, 7, 1).findings[0]


@settings(max_examples=100, deadline=None)
@given(attribution=_attributions())
def test_parse_review_document_should_read_any_attribution_of_stems_and_parentheticals(attribution, tmp_path_factory):
    """Test any attribution built from stems and parentheticals parses to its stems.

    Given:
        An attribution of one to five role stems, each optionally
        backticked and followed by an agreement parenthetical that may hold
        commas and one nested pair, joined with `, `.
    When:
        parse_review_document reads a heading carrying it.
    Then:
        The finding's roles should be exactly those stems, deduplicated in
        first-seen order.
    """
    # Arrange
    stems, text = attribution

    # Act
    finding = _parse_heading(tmp_path_factory.mktemp("roles"), text)

    # Assert
    assert finding.roles == tuple(dict.fromkeys(stems))


@settings(max_examples=100, deadline=None)
@given(attribution=_attributions(), segment=st.sampled_from(["two words", "a!b", "x?", "independent rediscovery"]))
def test_parse_review_document_should_read_no_roles_from_an_attribution_with_a_segment_that_is_not_a_stem(
    attribution, segment, tmp_path_factory
):
    """Test one unreadable segment makes the whole attribution unreadable.

    Given:
        An attribution of stems and parentheticals, with a segment holding a
        space or punctuation appended.
    When:
        parse_review_document reads a heading carrying it.
    Then:
        The finding should record no roles.
    """
    # Arrange
    _, text = attribution

    # Act
    finding = _parse_heading(tmp_path_factory.mktemp("roles"), f"{text}, {segment}")

    # Assert
    assert finding.roles == ()


def test_load_review_findings_should_raise_when_the_latest_round_is_unsealed(tmp_path, monkeypatch):
    """Test the reader every consumer loads through refuses an unsealed round.

    Given:
        Issue 7's review-1/round-1.md is a phased round whose header lacks its token.
    When:
        load_review_findings(7) is called.
    Then:
        It should raise UnsealedRound.
    """
    # Arrange
    monkeypatch.chdir(tmp_path)
    _phased_round(tmp_path / ".sdlc" / "reviews" / "issue-#7", finalized=True, sealed=False)

    # Act & assert
    with pytest.raises(dispatch_record.UnsealedRound):
        pr_state.load_review_findings(7)


def test_load_review_findings_should_load_the_latest_iteration(tmp_path, monkeypatch):
    """Test load_review_findings loads the highest iteration when none is given.

    Given:
        Issue 7 has review-1/round-1.md and review-2/round-1.md, the latter
        naming finding B2.
    When:
        load_review_findings(7) is called with no explicit iteration.
    Then:
        It should load review 2 (the latest) and report iteration 2.
    """
    # Arrange
    monkeypatch.chdir(tmp_path)
    directory = tmp_path / ".sdlc" / "reviews" / "issue-#7"
    directory.mkdir(parents=True)
    _write_round(directory, 1, 1, _review_document(blocking=_BLOCKING_FINDING))
    second = _BLOCKING_FINDING.replace("### B1", "### B2")
    _write_round(directory, 2, 1, _review_document(blocking=second))

    # Act
    result = pr_state.load_review_findings(7)

    # Assert
    assert result.iteration == 2
    assert result.findings[0].id == "B2"


def test_load_review_findings_should_load_the_latest_round(tmp_path, monkeypatch):
    """Test load_review_findings loads a review's highest round.

    Given:
        Issue 7 has review-1/ holding round-1.md, round-2.md and round-3.md,
        each naming a different finding.
    When:
        load_review_findings(7, iteration=1) is called.
    Then:
        It should load review-1/round-3.md and report iteration 1, round 3.
    """
    # Arrange
    monkeypatch.chdir(tmp_path)
    directory = tmp_path / ".sdlc" / "reviews" / "issue-#7"
    directory.mkdir(parents=True)
    _write_round(directory, 1, 1, _review_document(blocking=_BLOCKING_FINDING))
    for round in (2, 3):
        body = _BLOCKING_FINDING.replace("### B1", f"### B{round}")
        _write_round(directory, 1, round, _review_document(blocking=body))

    # Act
    result = pr_state.load_review_findings(7, iteration=1)

    # Assert
    assert (result.iteration, result.round) == (1, 3)
    assert result.findings[0].id == "B3"
    assert result.path.endswith("review-1/round-3.md")


def test_load_review_findings_should_report_round_one_for_an_unversioned_document(
    tmp_path, monkeypatch
):
    """Test round 1's document is read as round 1 whatever its pass line says.

    Given:
        Issue 7 has only review-1/round-1.md, whose pass line says a later
        pass.
    When:
        load_review_findings(7) is called.
    Then:
        It should report round 1, taking the round from the filename rather
        than from the pass line.
    """
    # Arrange
    monkeypatch.chdir(tmp_path)
    directory = tmp_path / ".sdlc" / "reviews" / "issue-#7"
    directory.mkdir(parents=True)
    document = _review_document(blocking=_BLOCKING_FINDING).replace(
        "## Tier 1", "**Pass 4** — 1 blocking open.\n\n## Tier 1", 1
    )
    _write_round(directory, 1, 1, document)

    # Act
    result = pr_state.load_review_findings(7)

    # Assert
    assert result.round == 1


def test_load_review_findings_should_take_the_latest_round_of_the_latest_review(
    tmp_path, monkeypatch
):
    """Test the default load picks the latest review, then its latest round.

    Given:
        Issue 7 has review 1 with a third round, and review 2 with a second
        round naming finding B9.
    When:
        load_review_findings(7) is called with no iteration.
    Then:
        It should load review-2/round-2.md.
    """
    # Arrange
    monkeypatch.chdir(tmp_path)
    directory = tmp_path / ".sdlc" / "reviews" / "issue-#7"
    directory.mkdir(parents=True)
    plain = _review_document(blocking=_BLOCKING_FINDING)
    for review, round in ((1, 1), (1, 3), (2, 1)):
        _write_round(directory, review, round, plain)
    _write_round(
        directory, 2, 2, _review_document(blocking=_BLOCKING_FINDING.replace("### B1", "### B9"))
    )

    # Act
    result = pr_state.load_review_findings(7)

    # Assert
    assert (result.iteration, result.round) == (2, 2)
    assert result.findings[0].id == "B9"


def test_next_iteration_should_ignore_later_rounds(tmp_path, monkeypatch):
    """Test a later round does not advance the review number.

    Given:
        Issue 7 has review-1/round-1.md and review-1/round-2.md and no
        review 2.
    When:
        _next_iteration(7) is called.
    Then:
        It should return 2.
    """
    # Arrange
    monkeypatch.chdir(tmp_path)
    directory = tmp_path / ".sdlc" / "reviews" / "issue-#7"
    directory.mkdir(parents=True)
    for round in (1, 2):
        _write_round(directory, 1, round, _review_document(blocking=_BLOCKING_FINDING))

    # Act
    result = pr_state._next_iteration(7)

    # Assert
    assert result == 2


@pytest.mark.parametrize(
    ("round", "expected"),
    [(1, "review-3/round-1.md"), (2, "review-3/round-2.md"), (11, "review-3/round-11.md")],
)
def test_round_path_should_name_the_file_for_a_round(tmp_path, round, expected):
    """Test round_path maps a round to its file inside the review's directory.

    Given:
        A target directory, review number 3 and a round.
    When:
        round_path is called.
    Then:
        It should name review-3/round-<round>.md, round 1 included.
    """
    # Act
    result = pr_state.round_path(tmp_path, 3, round)

    # Assert
    assert result == tmp_path / expected


@pytest.mark.parametrize(
    ("document", "expected"),
    [
        (".sdlc/reviews/issue-#40/review-1/round-1.md", ".sdlc/reviews/issue-#40/review-1/round-1.meta.json"),
        (".sdlc/reviews/issue-#40/review-1/round-3.md", ".sdlc/reviews/issue-#40/review-1/round-3.meta.json"),
    ],
)
def test_metadata_path_should_sit_beside_the_round_document(document, expected):
    """Test the one rule for naming a round's metadata file.

    Given:
        A round-1 and a later-round document path.
    When:
        metadata_path is called, with a string and with a Path.
    Then:
        It should replace the .md suffix with .meta.json either way.
    """
    # Act & assert
    assert pr_state.metadata_path(document) == expected
    assert pr_state.metadata_path(Path(document)) == expected


def test_severities_should_list_the_tiers_in_gate_order():
    """Test the public severity vocabulary is the parser's own.

    Given:
        The parser's severity alias.
    When:
        SEVERITIES is read.
    Then:
        It should list blocking, advisory and incidental, in that order.
    """
    # Assert
    assert pr_state.SEVERITIES == ("blocking", "advisory", "incidental")


def test_round_path_should_raise_when_the_round_is_not_positive(tmp_path):
    """Test round_path rejects a round below 1.

    Given:
        A review directory and round 0.
    When:
        round_path is called.
    Then:
        It should raise ValueError.
    """
    # Act & assert
    with pytest.raises(ValueError, match="round must be 1 or greater"):
        pr_state.round_path(tmp_path, 3, 0)


def test_latest_round_should_order_rounds_numerically(tmp_path):
    """Test latest_round compares rounds as numbers, not as strings.

    Given:
        Review 1 with rounds 1, 2, 9 and 10 on disk, plus a stray
        review-1/round-011.md and another review's round 50.
    When:
        latest_round is called for review 1.
    Then:
        It should return 10.
    """
    # Arrange
    for name in (
        "review-1/round-1.md",
        "review-1/round-2.md",
        "review-1/round-9.md",
        "review-1/round-10.md",
        "review-1/round-011.md",
        "review-11/round-50.md",
    ):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("")

    # Act
    result = pr_state.latest_round(tmp_path, 1)

    # Assert
    assert result == 10


def test_latest_round_should_be_none_when_the_review_is_absent(tmp_path):
    """Test latest_round reports no rounds for a review that is not on disk.

    Given:
        A directory holding only review 2.
    When:
        latest_round is called for review 1.
    Then:
        It should return None.
    """
    # Arrange
    _write_round(tmp_path, 2, 1, "")

    # Act
    result = pr_state.latest_round(tmp_path, 1)

    # Assert
    assert result is None


@given(rounds=st.sets(st.integers(min_value=2, max_value=60), max_size=8))
def test_latest_round_should_return_the_maximum_round_written(rounds):
    """Test latest_round agrees with the maximum over any set of rounds.

    Given:
        A review whose round 1 and an arbitrary set of later rounds exist.
    When:
        latest_round is called.
    Then:
        It should return the highest round, and round_path of that round
        should be a file that exists.
    """
    # Arrange
    with tempfile.TemporaryDirectory() as raw:
        directory = Path(raw)
        for round in {1} | rounds:
            _write_round(directory, 4, round, "")

        # Act
        result = pr_state.latest_round(directory, 4)

        # Assert
        assert result == max({1} | rounds)
        assert pr_state.round_path(directory, 4, result).is_file()


def test_load_review_findings_should_load_an_explicit_iteration(tmp_path, monkeypatch):
    """Test load_review_findings loads the exact iteration requested.

    Given:
        Issue 7 has review-1/round-1.md and review-2/round-1.md.
    When:
        load_review_findings(7, iteration=1) is called.
    Then:
        It should load review 1 regardless of the later iteration.
    """
    # Arrange
    monkeypatch.chdir(tmp_path)
    directory = tmp_path / ".sdlc" / "reviews" / "issue-#7"
    directory.mkdir(parents=True)
    _write_round(directory, 1, 1, _review_document(blocking=_BLOCKING_FINDING))
    second = _BLOCKING_FINDING.replace("### B1", "### B2")
    _write_round(directory, 2, 1, _review_document(blocking=second))

    # Act
    result = pr_state.load_review_findings(7, iteration=1)

    # Assert
    assert result.iteration == 1
    assert result.findings[0].id == "B1"


def test_load_review_findings_should_raise_when_explicit_iteration_missing(
    tmp_path, monkeypatch
):
    """Test load_review_findings raises when the requested iteration is absent.

    Given:
        Issue 7 has only review-1/round-1.md.
    When:
        load_review_findings(7, iteration=5) is called.
    Then:
        It should raise ValueError naming the missing iteration.
    """
    # Arrange
    monkeypatch.chdir(tmp_path)
    directory = tmp_path / ".sdlc" / "reviews" / "issue-#7"
    directory.mkdir(parents=True)
    _write_round(directory, 1, 1, _review_document(blocking=_BLOCKING_FINDING))

    # Act & assert
    with pytest.raises(ValueError, match="iteration 5 not found"):
        pr_state.load_review_findings(7, iteration=5)


def test_load_review_findings_should_raise_when_dir_has_no_reviews(
    tmp_path, monkeypatch
):
    """Test load_review_findings raises when the dir holds no review files.

    Given:
        Issue 7's review directory exists but contains no review-<n>/round-1.md.
    When:
        load_review_findings(7) is called.
    Then:
        It should raise ValueError noting the directory has no review document.
    """
    # Arrange
    monkeypatch.chdir(tmp_path)
    directory = tmp_path / ".sdlc" / "reviews" / "issue-#7"
    directory.mkdir(parents=True)
    (directory / "notes.txt").write_text("not a review")

    # Act & assert
    with pytest.raises(ValueError, match=re.escape("no review-<#>/round-1.md")):
        pr_state.load_review_findings(7)


def test_flat_reviews_should_list_only_flat_round_documents(tmp_path):
    """Test flat_reviews finds flat round documents and nothing nested or unrelated.

    Given:
        A target directory holding review-7.md, review-7.2.md,
        review-7.meta.json, notes.md and a nested review-1/round-1.md.
    When:
        flat_reviews is called on it.
    Then:
        It should return the two flat round documents, sorted.
    """
    # Arrange
    for name in ("review-7.md", "review-7.2.md", "review-7.meta.json", "notes.md"):
        (tmp_path / name).write_text("")
    _write_round(tmp_path, 1, 1, "")

    # Act
    found = pr_state.flat_reviews(tmp_path)

    # Assert
    assert found == [tmp_path / "review-7.2.md", tmp_path / "review-7.md"]


def test_require_nested_should_pass_a_nested_or_missing_directory(tmp_path):
    """Test require_nested is silent for a directory with no flat review.

    Given:
        A nested target directory, a missing one, and None.
    When:
        require_nested is called on each.
    Then:
        It should raise nothing.
    """
    # Arrange
    _write_round(tmp_path, 1, 1, "")

    # Act & assert
    pr_state.require_nested(tmp_path)
    pr_state.require_nested(tmp_path / "absent")
    pr_state.require_nested(None)


def test_load_review_findings_should_raise_flat_layout_when_a_flat_review_remains(
    tmp_path, monkeypatch
):
    """Test a directory still holding a flat-layout review is refused, not misread.

    Given:
        Issue 7's review directory holding review-1/round-1.md and a flat
        review-7.md beside it.
    When:
        load_review_findings(7) is called.
    Then:
        It should raise FlatLayout, a ValueError, naming the flat file and the
        migration command.
    """
    # Arrange
    monkeypatch.chdir(tmp_path)
    directory = tmp_path / ".sdlc" / "reviews" / "issue-#7"
    _write_round(directory, 1, 1, _review_document(blocking=_BLOCKING_FINDING))
    (directory / "review-7.md").write_text(_review_document(blocking=_BLOCKING_FINDING))

    # Act & assert
    with pytest.raises(pr_state.FlatLayout) as raised:
        pr_state.load_review_findings(7)
    assert isinstance(raised.value, ValueError)
    assert "review-7.md" in str(raised.value)
    assert pr_state.MIGRATE_COMMAND in str(raised.value)


def test_load_review_findings_should_load_from_an_explicit_directory(
    tmp_path, monkeypatch
):
    """Test load_review_findings reads from an explicit directory when given.

    Given:
        A slug directory `.sdlc/reviews/server/` holding review-1/round-1.md, with no
        issue-#7 directory present.
    When:
        load_review_findings(7, directory=<slug dir>) is called.
    Then:
        It should load review 1 from the explicit directory and carry that
        directory's path in the result.
    """
    # Arrange
    monkeypatch.chdir(tmp_path)
    directory = tmp_path / ".sdlc" / "reviews" / "server"
    directory.mkdir(parents=True)
    _write_round(directory, 1, 1, _review_document(blocking=_BLOCKING_FINDING))

    # Act
    result = pr_state.load_review_findings(7, directory=directory)

    # Assert
    assert result.findings[0].id == "B1"
    assert result.path == str(pr_state.round_path(directory, 1, 1))


def test_load_review_findings_should_load_an_explicit_iteration_from_directory(
    tmp_path, monkeypatch
):
    """Test load_review_findings reads an explicit iteration from a directory.

    Given:
        A slug directory holding review-1/round-1.md and review-2/round-1.md.
    When:
        load_review_findings(7, iteration=1, directory=<slug dir>) is called.
    Then:
        It should load review 1 from the explicit directory regardless of
        the later iteration.
    """
    # Arrange
    monkeypatch.chdir(tmp_path)
    directory = tmp_path / ".sdlc" / "reviews" / "server"
    directory.mkdir(parents=True)
    _write_round(directory, 1, 1, _review_document(blocking=_BLOCKING_FINDING))
    second = _BLOCKING_FINDING.replace("### B1", "### B2")
    _write_round(directory, 2, 1, _review_document(blocking=second))

    # Act
    result = pr_state.load_review_findings(7, iteration=1, directory=directory)

    # Assert
    assert result.iteration == 1
    assert result.findings[0].id == "B1"


def test_load_review_findings_should_load_latest_from_directory(
    tmp_path, monkeypatch
):
    """Test load_review_findings reads the latest iteration from a directory.

    Given:
        A slug directory holding review-1/round-1.md and review-2/round-1.md, the latter naming
        finding B2.
    When:
        load_review_findings(7, directory=<slug dir>) is called with no explicit
        iteration.
    Then:
        It should load review 2 (the latest) and report iteration 2.
    """
    # Arrange
    monkeypatch.chdir(tmp_path)
    directory = tmp_path / ".sdlc" / "reviews" / "server"
    directory.mkdir(parents=True)
    _write_round(directory, 1, 1, _review_document(blocking=_BLOCKING_FINDING))
    second = _BLOCKING_FINDING.replace("### B1", "### B2")
    _write_round(directory, 2, 1, _review_document(blocking=second))

    # Act
    result = pr_state.load_review_findings(7, directory=directory)

    # Assert
    assert result.iteration == 2
    assert result.findings[0].id == "B2"


def test_load_review_findings_should_raise_when_directory_missing(
    tmp_path, monkeypatch
):
    """Test load_review_findings raises when the explicit directory is absent.

    Given:
        A slug directory that does not exist on disk.
    When:
        load_review_findings(7, directory=<missing dir>) is called.
    Then:
        It should raise ValueError naming the missing directory.
    """
    # Arrange
    monkeypatch.chdir(tmp_path)
    directory = tmp_path / ".sdlc" / "reviews" / "server"

    # Act & assert
    with pytest.raises(ValueError, match="server"):
        pr_state.load_review_findings(7, directory=directory)


def test_load_review_findings_should_raise_when_iteration_missing_in_directory(
    tmp_path, monkeypatch
):
    """Test load_review_findings raises when an iteration is absent in the dir.

    Given:
        A slug directory holding only review-1/round-1.md.
    When:
        load_review_findings(7, iteration=5, directory=<slug dir>) is called.
    Then:
        It should raise ValueError naming the missing iteration.
    """
    # Arrange
    monkeypatch.chdir(tmp_path)
    directory = tmp_path / ".sdlc" / "reviews" / "server"
    directory.mkdir(parents=True)
    _write_round(directory, 1, 1, _review_document(blocking=_BLOCKING_FINDING))

    # Act & assert
    with pytest.raises(ValueError, match="iteration 5 not found"):
        pr_state.load_review_findings(7, iteration=5, directory=directory)


def test_convert_pr_review_to_document_should_write_and_round_trip(
    tmp_path, monkeypatch, mocker
):
    """Test convert_pr_review_to_document writes a doc and parses it back.

    Given:
        A GitHub PR URL whose review feedback resolves to one thread and one
        review-body comment, and whose closing issue is 7.
    When:
        convert_pr_review_to_document is called.
    Then:
        It should write review-1/round-1.md under issue-#7 and return ReviewFindings
        carrying both converted findings, each parsed as `basis: unrecorded`
        with no escalation.
    """
    # Arrange
    monkeypatch.chdir(tmp_path)
    threads = [
        {
            "isResolved": False,
            "comments": {"nodes": [{
                "body": "rename foo to bar",
                "path": "src/sdlc/server.py",
                "line": 64,
                "author": {"login": "alice"},
            }]},
        },
    ]
    reviews = [{"author": {"login": "bob"}, "body": "Fix the doc gap."}]
    responses = {
        _closing_graphql_args("conradbzura", "sdlc", 42): _closing_payload([7]),
        _graphql_args("conradbzura", "sdlc", 42): _graphql_payload(threads),
        ("pr", "view", "42", "--json", "reviews"): _reviews_payload(reviews),
    }
    mocker.patch.object(pr_state, "_run_gh", _make_fake_run_gh(responses))
    repo = pr_state.Repo(owner="conradbzura", name="sdlc", repo_flag=None)

    # Act
    result = pr_state.convert_pr_review_to_document(
        "https://github.com/conradbzura/sdlc/pull/42", repo=repo
    )

    # Assert
    written = pr_state.round_path(tmp_path / ".sdlc" / "reviews" / "issue-#7", 1, 1)
    assert written.is_file()
    assert result.issue_number == 7
    assert result.iteration == 1
    bodies = " ".join(f.issue for f in result.findings)
    assert "rename foo to bar" in bodies
    assert "Fix the doc gap." in bodies
    assert all(
        f.basis == "unrecorded" and f.escalated is None for f in result.findings
    )


def test_convert_pr_review_to_document_should_release_an_abandoned_rounds_claim(
    tmp_path, monkeypatch, mocker
):
    """Test a conversion takes a path an abandoned dispatch still names.

    Given:
        Issue 7's review directory, where a round was dispatched for
        review-1/round-1.md and abandoned before consolidation: its
        unfinalized dispatch record names that document and step 2's
        metadata records its token, but no document was written.
    When:
        A PR's review feedback is converted, which writes review-1/round-1.md.
    Then:
        The abandoned record should be deleted, the metadata should no
        longer record a round token, and the converted document should be
        read by the sealed reader the implement loop uses.
    """
    # Arrange
    monkeypatch.chdir(tmp_path)
    document = pr_state.round_path(Path(".sdlc/reviews/issue-#7"), 1, 1)
    document.parent.mkdir(parents=True)
    token = dispatch_record.mint(document.parent, at=_AT, document=document.as_posix())
    Path(pr_state.metadata_path(document)).write_text(
        json.dumps({"round_token": token, "pass": 1})
    )
    reviews = [{"author": {"login": "bob"}, "body": "Fix the doc gap."}]
    responses = {
        _closing_graphql_args("conradbzura", "sdlc", 42): _closing_payload([7]),
        _graphql_args("conradbzura", "sdlc", 42): _graphql_payload([]),
        ("pr", "view", "42", "--json", "reviews"): _reviews_payload(reviews),
    }
    mocker.patch.object(subprocess, "run", _make_fake_subprocess_run(responses))
    repo = pr_state.Repo(owner="conradbzura", name="sdlc", repo_flag=None)

    # Act
    pr_state.convert_pr_review_to_document("https://github.com/conradbzura/sdlc/pull/42", repo=repo)
    result = pr_state.load_review_findings(7)

    # Assert
    assert len(result.findings) == 1
    assert not dispatch_record.record_path(document.parent, token).exists()
    assert pr_state.read_metadata(pr_state.metadata_path(document)) == {"pass": 1}


def test_convert_pr_review_to_document_should_carry_the_header_a_rereview_reads(
    tmp_path, monkeypatch, mocker
):
    """Test a converted document carries the three load-bearing header lines.

    Given:
        A GitHub PR URL whose review feedback converts into a local document.
    When:
        convert_pr_review_to_document is called.
    Then:
        The written document should carry a pass line, a Retired ids line and
        a Composition line naming at least one role. It is a first-class
        `review-<iteration>/round-1.md` that `sdlc_review --verify` will seed from,
        and without these three step 2 cannot read `<k>`, step 10(c) has
        nothing to bump, `max(retired ∪ open) + 1` has half its input, and the
        role inheritance falls back without saying so. Nothing raises on their
        absence, so the document would degrade silently.
    """
    # Arrange
    monkeypatch.chdir(tmp_path)
    threads = [
        {
            "isResolved": False,
            "comments": {"nodes": [{
                "body": "rename foo to bar",
                "path": "src/sdlc/server.py",
                "line": 64,
                "author": {"login": "alice"},
            }]},
        },
    ]
    responses = {
        _closing_graphql_args("conradbzura", "sdlc", 42): _closing_payload([7]),
        _graphql_args("conradbzura", "sdlc", 42): _graphql_payload(threads),
        ("pr", "view", "42", "--json", "reviews"): _reviews_payload([]),
    }
    mocker.patch.object(pr_state, "_run_gh", _make_fake_run_gh(responses))
    repo = pr_state.Repo(owner="conradbzura", name="sdlc", repo_flag=None)

    # Act
    pr_state.convert_pr_review_to_document(
        "https://github.com/conradbzura/sdlc/pull/42", repo=repo
    )

    # Assert
    written = pr_state.round_path(tmp_path / ".sdlc" / "reviews" / "issue-#7", 1, 1)
    document = written.read_text()
    assert "**Pass 1** — 1 blocking," in document
    assert "**Retired ids** — none." in document
    assert list(pr_state.parse_composition_models(written)) == ["general-purpose"]


def test_convert_pr_review_to_document_should_carry_an_empty_incidental_tier(
    tmp_path, monkeypatch, mocker
):
    """Test a converted document carries all three tier sections.

    Given:
        A GitHub PR URL whose review feedback converts into a local document.
    When:
        convert_pr_review_to_document is called.
    Then:
        The written document should carry an empty Tier 3 section, so a later
        re-review can re-tier a finding into it without hand-editing the
        document into a shape the parser has to guess at.
    """
    # Arrange
    monkeypatch.chdir(tmp_path)
    reviews = [{"author": {"login": "bob"}, "body": "Fix the doc gap."}]
    responses = {
        _closing_graphql_args("conradbzura", "sdlc", 42): _closing_payload([7]),
        _graphql_args("conradbzura", "sdlc", 42): _graphql_payload([]),
        ("pr", "view", "42", "--json", "reviews"): _reviews_payload(reviews),
    }
    mocker.patch.object(pr_state, "_run_gh", _make_fake_run_gh(responses))
    repo = pr_state.Repo(owner="conradbzura", name="sdlc", repo_flag=None)

    # Act
    pr_state.convert_pr_review_to_document(
        "https://github.com/conradbzura/sdlc/pull/42", repo=repo
    )

    # Assert
    written = pr_state.round_path(tmp_path / ".sdlc" / "reviews" / "issue-#7", 1, 1)
    text = written.read_text()
    assert "## Tier 2 — Advisory" in text
    assert "## Tier 3 — Incidental" in text
    assert text.index("## Tier 2 — Advisory") < text.index("## Tier 3 — Incidental")


def test_convert_pr_review_to_document_should_use_the_next_iteration(
    tmp_path, monkeypatch, mocker
):
    """Test convert_pr_review_to_document writes the next iteration, never over.

    Given:
        Issue 7 already has review-1/round-1.md, and PR 42 (closing issue 7)
        has review feedback.
    When:
        convert_pr_review_to_document is called.
    Then:
        It should write review-2/round-1.md and leave review 1 untouched.
    """
    # Arrange
    monkeypatch.chdir(tmp_path)
    directory = tmp_path / ".sdlc" / "reviews" / "issue-#7"
    directory.mkdir(parents=True)
    _write_round(directory, 1, 1, "existing round one")
    responses = {
        _closing_graphql_args("conradbzura", "sdlc", 42): _closing_payload([7]),
        _graphql_args("conradbzura", "sdlc", 42): _graphql_payload([]),
        ("pr", "view", "42", "--json", "reviews"): _reviews_payload([]),
    }
    mocker.patch.object(pr_state, "_run_gh", _make_fake_run_gh(responses))
    repo = pr_state.Repo(owner="conradbzura", name="sdlc", repo_flag=None)

    # Act
    result = pr_state.convert_pr_review_to_document(
        "https://github.com/conradbzura/sdlc/pull/42", repo=repo
    )

    # Assert
    assert result.iteration == 2
    assert pr_state.round_path(directory, 2, 1).is_file()
    assert pr_state.round_path(directory, 1, 1).read_text() == "existing round one"


def test_convert_pr_review_to_document_should_refuse_a_target_in_the_flat_layout(
    tmp_path, monkeypatch, mocker
):
    """Test a conversion never writes a nested review beside flat ones.

    Given:
        Issue 7's directory still holds a flat-layout review-7.md, and PR 42
        (closing issue 7) has review feedback.
    When:
        convert_pr_review_to_document is called.
    Then:
        It should raise FlatLayout naming the migration, and create no
        review-<#>/ directory.
    """
    # Arrange
    monkeypatch.chdir(tmp_path)
    directory = tmp_path / ".sdlc" / "reviews" / "issue-#7"
    directory.mkdir(parents=True)
    (directory / "review-7.md").write_text("a flat round one")
    responses = {
        _closing_graphql_args("conradbzura", "sdlc", 42): _closing_payload([7]),
        _graphql_args("conradbzura", "sdlc", 42): _graphql_payload([]),
        ("pr", "view", "42", "--json", "reviews"): _reviews_payload([]),
    }
    mocker.patch.object(pr_state.subprocess, "run", _fake_gh_process(responses))
    repo = pr_state.Repo(owner="conradbzura", name="sdlc", repo_flag=None)

    # Act
    with pytest.raises(pr_state.FlatLayout) as raised:
        pr_state.convert_pr_review_to_document(
            "https://github.com/conradbzura/sdlc/pull/42", repo=repo
        )

    # Assert
    assert pr_state.MIGRATE_COMMAND in str(raised.value)
    assert not list(directory.glob("review-*/"))


def test_next_iteration_should_be_one_for_empty_issue_directory(tmp_path, monkeypatch):
    """Test _next_iteration returns 1 when the issue directory has no rounds.

    Given:
        A working directory with no .sdlc/reviews/issue-#7 directory.
    When:
        _next_iteration(7) is called.
    Then:
        It should return 1 — the first, unused iteration.
    """
    # Arrange
    monkeypatch.chdir(tmp_path)

    # Act
    result = pr_state._next_iteration(7)

    # Assert
    assert result == 1


def test_next_iteration_should_follow_the_highest_issue_round(tmp_path, monkeypatch):
    """Test _next_iteration returns max + 1 over an issue directory's rounds.

    Given:
        Issue 7 already has review-1/round-1.md and review-2/round-1.md.
    When:
        _next_iteration(7) is called.
    Then:
        It should return 3 — one past the highest existing round.
    """
    # Arrange
    monkeypatch.chdir(tmp_path)
    directory = tmp_path / ".sdlc" / "reviews" / "issue-#7"
    directory.mkdir(parents=True)
    _write_round(directory, 1, 1, "round one")
    _write_round(directory, 2, 1, "round two")

    # Act
    result = pr_state._next_iteration(7)

    # Assert
    assert result == 3


def test_next_iteration_should_be_one_for_empty_explicit_directory(
    tmp_path, monkeypatch
):
    """Test _next_iteration returns 1 for an empty explicit slug directory.

    Given:
        An explicit slug directory that does not yet exist.
    When:
        _next_iteration(0, directory=<slug dir>) is called.
    Then:
        It should return 1 — the first, unused iteration for that directory.
    """
    # Arrange
    monkeypatch.chdir(tmp_path)
    directory = tmp_path / ".sdlc" / "reviews" / "server"

    # Act
    result = pr_state._next_iteration(0, directory=directory)

    # Assert
    assert result == 1


def test_next_iteration_should_follow_the_highest_explicit_directory_round(
    tmp_path, monkeypatch
):
    """Test _next_iteration returns max + 1 over an explicit slug directory.

    Given:
        A slug directory that already holds review-1/round-1.md and
        review-2/round-1.md.
    When:
        _next_iteration(0, directory=<slug dir>) is called.
    Then:
        It should return 3, scanning the explicit directory rather than the
        issue-keyed location for issue 0.
    """
    # Arrange
    monkeypatch.chdir(tmp_path)
    directory = tmp_path / ".sdlc" / "reviews" / "server"
    directory.mkdir(parents=True)
    _write_round(directory, 1, 1, "round one")
    _write_round(directory, 2, 1, "round two")

    # Act
    result = pr_state._next_iteration(0, directory=directory)

    # Assert
    assert result == 3


def test_convert_pr_review_to_document_should_raise_for_non_pr_url(monkeypatch):
    """Test convert_pr_review_to_document rejects a non-PR-URL argument.

    Given:
        A string that is not a GitHub PR URL.
    When:
        convert_pr_review_to_document is called with it.
    Then:
        It should raise ValueError without touching gh.
    """
    # Arrange
    repo = pr_state.Repo(owner="conradbzura", name="sdlc", repo_flag=None)

    # Act & assert
    with pytest.raises(ValueError, match="not a GitHub PR URL"):
        pr_state.convert_pr_review_to_document("not-a-url", repo=repo)


def test_convert_pr_review_to_document_should_not_leak_separators(
    tmp_path, monkeypatch, mocker
):
    """Test the converted document's remediation excludes the tier separator.

    Given:
        A PR with two review-thread findings whose rendered document separates
        each finding block with a horizontal rule.
    When:
        convert_pr_review_to_document parses the document back.
    Then:
        No finding's remediation should capture the trailing --- separator.
    """
    # Arrange
    monkeypatch.chdir(tmp_path)
    threads = [
        {
            "isResolved": False,
            "comments": {"nodes": [{
                "body": "first comment",
                "path": "a.py",
                "line": 1,
                "author": {"login": "alice"},
            }]},
        },
        {
            "isResolved": False,
            "comments": {"nodes": [{
                "body": "second comment",
                "path": "b.py",
                "line": 2,
                "author": {"login": "bob"},
            }]},
        },
    ]
    responses = {
        _closing_graphql_args("conradbzura", "sdlc", 42): _closing_payload([7]),
        _graphql_args("conradbzura", "sdlc", 42): _graphql_payload(threads),
        ("pr", "view", "42", "--json", "reviews"): _reviews_payload([]),
    }
    mocker.patch.object(pr_state, "_run_gh", _make_fake_run_gh(responses))
    repo = pr_state.Repo(owner="conradbzura", name="sdlc", repo_flag=None)

    # Act
    result = pr_state.convert_pr_review_to_document(
        "https://github.com/conradbzura/sdlc/pull/42", repo=repo
    )

    # Assert
    assert len(result.findings) == 2
    for finding in result.findings:
        assert "---" not in finding.remediation


def test_convert_pr_review_to_document_should_round_trip_a_fenced_heading(
    tmp_path, monkeypatch, mocker
):
    """Test a reviewer comment quoting a Markdown heading still converts.

    Given:
        A GitHub review comment whose body quotes a fenced block containing
        `### Do`, which is ordinary prose in a style-guide discussion.
    When:
        convert_pr_review_to_document is called.
    Then:
        It should return the converted findings rather than raising on its own
        read-back, since the document has already been written to disk by then
        and a retry would only advance the iteration and fail again.
    """
    # Arrange
    monkeypatch.chdir(tmp_path)
    threads = [
        {
            "isResolved": False,
            "comments": {"nodes": [{
                "body": "The guide says:\n\n```markdown\n### Do\n```\n\nFollow it.",
                "path": "src/sdlc/server.py",
                "line": 64,
                "author": {"login": "alice"},
            }]},
        },
    ]
    responses = {
        _closing_graphql_args("conradbzura", "sdlc", 42): _closing_payload([7]),
        _graphql_args("conradbzura", "sdlc", 42): _graphql_payload(threads),
        ("pr", "view", "42", "--json", "reviews"): _reviews_payload([]),
    }
    mocker.patch.object(pr_state, "_run_gh", _make_fake_run_gh(responses))
    repo = pr_state.Repo(owner="conradbzura", name="sdlc", repo_flag=None)

    # Act
    result = pr_state.convert_pr_review_to_document(
        "https://github.com/conradbzura/sdlc/pull/42", repo=repo
    )

    # Assert
    assert len(result.findings) == 1
    assert "### Do" in result.findings[0].issue


def test_parse_composition_models_should_ignore_a_finding_that_quotes_the_literal(
    tmp_path,
):
    """Test a finding body quoting `role(s)` cannot shadow the header.

    Given:
        A review document whose header line is malformed, followed by a
        finding whose prose quotes the literal `role(s)` with a backticked
        stem — the shape any review discussing this contract produces.
    When:
        parse_composition_models is called on it.
    Then:
        It should return an empty mapping rather than the quoted stem, so the
        caller emits its coverage warning instead of dispatching a role the
        round never ran.
    """
    # Arrange
    document = tmp_path / "review-1.md"
    document.write_text(
        "# PR #1 — Round 1 Review\n\n"
        "Composition: 5 reviewer(s) per role across roles `aie`.\n\n"
        "## Tier 1 — Blocking\n\n"
        "### B1 — The contract **(BLOCKING)** — aie (1/1 aie)\n"
        "**Reference:** `src/sdlc/AGENTS.md:1`\n\n"
        "**Issue:** The stems are read after the literal role(s) `wrong-role` "
        "up to the first parenthesis.\n"
    )

    # Act
    result = pr_state.parse_composition_models(document)

    # Assert
    assert result == {}


def test_parse_composition_models_should_return_empty_when_the_line_ends_at_the_literal(
    tmp_path,
):
    """Test a Composition line truncated at `role(s)` names nothing.

    Given:
        A review document whose Composition line ends exactly at the literal
        `role(s)`, with no stems after it.
    When:
        parse_composition_models is called on it.
    Then:
        It should return an empty mapping, which the caller reports as a
        coverage warning rather than inheriting a role.
    """
    # Arrange
    document = tmp_path / "review-1.md"
    document.write_text(
        "# PR #1 — Round 1 Review\n\n"
        "Composition: 1 reviewer(s) per role across role(s)\n"
    )

    # Act
    result = pr_state.parse_composition_models(document)

    # Assert
    assert result == {}


def test_convert_pr_review_to_document_should_round_trip_an_unfenced_heading(
    tmp_path, monkeypatch, mocker
):
    """Test a reviewer comment containing a bare Markdown heading converts.

    Given:
        A GitHub review comment whose body contains an unfenced `### Do` line
        and a line shaped like a finding heading — ordinary prose in a
        style-guide discussion, and text this package did not write.
    When:
        convert_pr_review_to_document is called.
    Then:
        It should return exactly the converted finding, neither raising on its
        own read-back nor admitting the quoted heading as a second finding.
    """
    # Arrange
    monkeypatch.chdir(tmp_path)
    threads = [
        {
            "isResolved": False,
            "comments": {"nodes": [{
                "body": (
                    "The guide says:\n\n### Do\n\nUse long lines.\n\n"
                    "### C9 — Phantom **(BLOCKING)** — @bob"
                ),
                "path": "src/sdlc/server.py",
                "line": 64,
                "author": {"login": "alice"},
            }]},
        },
    ]
    responses = {
        _closing_graphql_args("conradbzura", "sdlc", 42): _closing_payload([7]),
        _graphql_args("conradbzura", "sdlc", 42): _graphql_payload(threads),
        ("pr", "view", "42", "--json", "reviews"): _reviews_payload([]),
    }
    mocker.patch.object(pr_state, "_run_gh", _make_fake_run_gh(responses))
    repo = pr_state.Repo(owner="conradbzura", name="sdlc", repo_flag=None)

    # Act
    result = pr_state.convert_pr_review_to_document(
        "https://github.com/conradbzura/sdlc/pull/42", repo=repo
    )

    # Assert
    assert [f.id for f in result.findings] == ["C1"]
    assert "### Do" in result.findings[0].issue
    assert "C9 — Phantom" in result.findings[0].issue


def test_parse_composition_models_should_return_the_documented_roles(tmp_path):
    """Test the roles a round ran under are recovered from the header.

    Given:
        A review document whose Composition line names two roles.
    When:
        parse_composition_models is called on it.
    Then:
        It should return both stems as its keys, in order.
    """
    # Arrange
    document = tmp_path / "review-1.md"
    document.write_text(
        "# PR #1 — Round 1 Review\n\n"
        "Generated from a `5`-reviewer review. Composition: 5 reviewer(s) "
        "per role across role(s) `aie`, `architect` (5 × 2 = 10 reviewer "
        "subagents total). Findings are deduped.\n"
    )

    # Act
    result = pr_state.parse_composition_models(document)

    # Assert
    assert list(result) == ["aie", "architect"]


def test_parse_composition_models_should_return_each_roles_model(tmp_path):
    """Test an iterate round's reviewer models are recovered from the header.

    Given:
        A review document whose Composition line follows each role stem with
        ` on <model>`, one of them `inherit`.
    When:
        parse_composition_models is called on it.
    Then:
        It should map each role to its model as written, and
        its keys should be both stems in order.
    """
    # Arrange
    document = tmp_path / "review-1.md"
    document.write_text(
        "# PR #1 — Round 1 Review\n\n"
        "Composition: `2` reviewer(s) per role across role(s) `general-purpose` on sonnet, "
        "`python` on inherit (2 × 2 = 4 reviewer subagents total).\n"
    )

    # Act
    result = pr_state.parse_composition_models(document)

    # Assert
    assert result == {"general-purpose": "sonnet", "python": "inherit"}
    assert list(result) == ["general-purpose", "python"]


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        (
            "Composition: `2` reviewer(s) per role across role(s) `general-purpose`, `python` (4 total).\n",
            {"general-purpose": None, "python": None},
        ),
        ("No composition here.\n", {}),
    ],
    ids=["no-models", "no-line"],
)
def test_parse_composition_models_should_record_no_model_without_one(tmp_path, header, expected):
    """Test a document written outside iterate mode, or before models, names no model.

    Given:
        A review document whose Composition line names roles with no
        ` on <model>`, or that has no Composition line.
    When:
        parse_composition_models is called on it.
    Then:
        It should map each role to None, or return an empty dict without
        the line, rather than raising.
    """
    # Arrange
    document = tmp_path / "review-1.md"
    document.write_text("# PR #1 — Round 1 Review\n\n" + header)

    # Act
    result = pr_state.parse_composition_models(document)

    # Assert
    assert result == expected


def test_parse_composition_models_should_map_a_role_without_a_model_to_none(tmp_path):
    """Test a role named with no model is recorded as unknown, not guessed.

    Given:
        A Composition line where only the second role carries ` on <model>`.
    When:
        parse_composition_models is called on it.
    Then:
        It should map both roles in order, the first to None.
    """
    # Arrange
    document = tmp_path / "review-1.md"
    document.write_text(
        "# Review\n\nComposition: `1` reviewer(s) per role across role(s) `docs`, `qa` on haiku (2 total).\n"
    )

    # Act
    result = pr_state.parse_composition_models(document)

    # Assert
    assert list(result.items()) == [("docs", None), ("qa", "haiku")]


_STEMS = st.text(alphabet=string.ascii_lowercase + "-", min_size=1, max_size=12).filter(
    lambda s: s[0] != "-"
)


@settings(max_examples=100, deadline=None)
@given(
    pairs=st.lists(
        st.tuples(_STEMS, st.sampled_from(["opus", "sonnet", "haiku", "fable", "inherit", "claude-opus-5-5"])),
        min_size=1,
        max_size=4,
        unique_by=lambda pair: pair[0],
    )
)
def test_parse_composition_models_should_round_trip_any_rendered_line(pairs):
    """Test the Composition line's model record parses back without disturbing the roles.

    Given:
        Any list of distinct role stems, each with a model name, rendered as
        the review skill asks: backticked stems, ` on <model>` after each,
        comma-separated, then a parenthesis.
    When:
        parse_composition_models reads it.
    Then:
        The models should map back to the rendered pairs, and the roles
        should be the stems in order.
    """
    # Arrange
    rendered = ", ".join(f"`{role}` on {model}" for role, model in pairs)
    with tempfile.TemporaryDirectory() as root:
        document = Path(root) / "review-1.md"
        document.write_text(
            f"# Review\n\nComposition: `1` reviewer(s) per role across role(s) {rendered} (total).\n"
        )

        # Act
        models = pr_state.parse_composition_models(document)

    # Assert
    assert models == dict(pairs)
    assert list(models) == [role for role, _ in pairs]


def test_parse_composition_models_should_return_empty_when_unbackticked(tmp_path):
    """Test a paraphrased Composition line names no roles.

    Given:
        A review document whose Composition line names its roles in prose,
        with no backticked stems for the parser to collect.
    When:
        parse_composition_models is called on it.
    Then:
        It should return an empty mapping. The caller treats that as nothing
        to inherit, so this is the branch a re-review's silent fallback to
        general-purpose runs through.
    """
    # Arrange
    document = tmp_path / "review-1.md"
    document.write_text(
        "# PR #1 — Round 1 Review\n\n"
        "Composition: 3 reviewer(s) per role across role(s) aie and "
        "general-purpose, six reviewers in total.\n"
    )

    # Act
    result = pr_state.parse_composition_models(document)

    # Assert
    assert result == {}


def _titles_document(heading: str) -> str:
    return (
        "# PR #1 — Round 1 Review\n\n"
        "## Tier 2 — Advisory\n\n"
        f"### {heading}\n"
        "**Reference:** `src/a.py:1`\n\n"
        "Something is off.\n\n"
        "**Remediation:**\n"
        "- [x] Fix it. *(Recommended.)*\n"
    )


def test_parse_review_document_should_keep_an_em_dash_inside_a_title(tmp_path):
    """Test only the trailing attribution is stripped from a title.

    Given:
        An advisory finding whose own title contains a spaced em dash,
        followed by the usual role attribution.
    When:
        The document is parsed.
    Then:
        The full title should survive, since the parsed title is written
        back to the document on the next in-place re-review.
    """
    # Arrange
    document = tmp_path / "review-1.md"
    document.write_text(
        _titles_document("A1 — Empty patch claim is false — the usual case — aie (1/5)")
    )

    # Act
    result = pr_state.parse_review_document(document, 1, 1)

    # Assert
    assert result.findings[0].title == (
        "Empty patch claim is false — the usual case"
    )

def test_parse_review_document_should_raise_on_an_unparsed_heading(tmp_path):
    """Test a malformed finding heading is surfaced, not silently dropped.

    Given:
        A finding heading using a hyphen where the em dash belongs.
    When:
        The document is parsed.
    Then:
        It should raise, because a dropped finding is deleted from the
        document with no disposition on the next in-place re-review.
    """
    # Arrange
    document = tmp_path / "review-1.md"
    document.write_text(_titles_document("A1 - Hyphen where an em dash belongs"))

    # Act & assert
    with pytest.raises(ValueError, match="unparsed finding heading"):
        pr_state.parse_review_document(document, 1, 1)


def test_parse_review_document_should_refuse_a_duplicate_finding_id(tmp_path):
    """Test two findings sharing an id are refused rather than both returned.

    Given:
        Two findings under Tier 1 whose headings carry the same id.
    When:
        The document is parsed.
    Then:
        It should raise, naming the id and both line numbers. Ids are cited in
        earlier rounds and by `sdlc_implement --review <#>`, and a repeat
        lets one reviewer disposition remove whichever entry a `{f.id: f}`
        collapse happened to keep.
    """
    # Arrange
    second = _BLOCKING_FINDING.replace("Rename foo to bar", "Tighten the guard")
    document = tmp_path / "review-1.md"
    document.write_text(
        _review_document(blocking=f"{_BLOCKING_FINDING}\n---\n\n{second}")
    )

    # Act & assert
    with pytest.raises(ValueError, match="duplicate finding id 'B1'"):
        pr_state.parse_review_document(document, 1, 1)


def test_parse_review_document_should_report_a_heading_outside_every_tier(
    tmp_path,
):
    """Test a finding heading below the tiers is reported rather than dropped.

    Given:
        A document carrying a well-formed finding heading under a non-tier
        section, where the parser's severity is None.
    When:
        The document is parsed.
    Then:
        It should keep it out of `findings`, since it has no severity and so
        nothing to disposition, and name it on `orphaned_ids`. Silently
        skipping it is what made step 7(0) compare this parser against itself:
        the heading was absent from both sides, so the gate could never fire
        on the one failure it exists for, and an in-place re-review then
        rewrites the document without it.
    """
    # Arrange
    document = tmp_path / "review-1.md"
    document.write_text(
        _review_document(blocking=_BLOCKING_FINDING)
        + "\n### B9 — Drifted below the tiers — aie (1/3)\n"
        "**Reference:** `src/mod.py:9`\n\n**Issue:** Nobody will see this.\n"
    )

    # Act
    result = pr_state.parse_review_document(document, 1, 1)

    # Assert
    assert [f.id for f in result.findings] == ["B1"]
    assert result.orphaned_ids == ["B9"]


# --- Property-based coverage for the outline ------------------------------
#
# `render_outline` is all three cases the test guide names a MUST for property
# testing: it states invariants, it round-trips, and its input domain is
# arbitrary Markdown. Every defect this module has carried was found by
# reading rather than by a test — a body terminated on ANY line opening `**`,
# costing 6 of 36 findings on a real document; an elision marker skipped when
# a body opened with a fence; a stray tier heading that made a document's
# visible structure disagree with its parse. Fixed examples missed all three.

_ID_PREFIX = {"blocking": "B", "advisory": "A", "incidental": "I"}


@st.composite
def _review_documents(draw):
    """Draw a review document over the shapes that have actually broken it."""
    counts = {
        tier: draw(st.integers(min_value=0, max_value=3))
        for tier in ("blocking", "advisory", "incidental")
    }
    assume(sum(counts.values()) > 0)

    bodies = []
    for tier, count in counts.items():
        rendered = []
        for index in range(1, count + 1):
            finding_id = f"{_ID_PREFIX[tier]}{index}"
            # A blocking marker may appear on any tier's finding; on a
            # non-blocking tier it re-tiers the finding, which is legal and is
            # how a re-tier is recorded.
            marker = " **(BLOCKING)**" if draw(st.booleans()) else ""
            issue = draw(
                st.sampled_from(
                    [
                        "Plain prose that says what is wrong.",
                        "**Reference:** is a label, this is prose opening bold.",
                        "Quoting a sample:\n\n```markdown\n### B99 — Phantom\n```",
                        "The template heads findings like this:\n\n"
                        "````markdown\n```\n### B98 — Nested phantom\n```\n````",
                    ]
                )
            )
            commit = draw(st.sampled_from(["`abc1234`", "(no commit — omission)"]))
            # A checklist is not a contiguous run of checkboxes in practice: a
            # consolidator routinely writes a note between two options, and a
            # note routinely opens with a bold span. That shape is what a
            # `**`-prefix terminator could not tell from a field label.
            note = draw(
                st.sampled_from(
                    [
                        "",
                        "\n**Note that** this changes behaviour for callers.\n",
                        "\n*Weaker, and it is a second rule.*\n",
                        "\n**Measured:** 6 of 36 findings on a real document.\n",
                    ]
                )
            )
            # The evidence fields a gate is judged on. They are single-line
            # labels like `**Reference:**`, and they were reachable through
            # neither the outline nor the fetch until `_OUTLINE_KEEP` grew.
            evidence = draw(
                st.sampled_from(
                    [
                        "",
                        "**Corroboration:** two reviewers closed independently.\n\n",
                        "**Severity dissent:** general-purpose rated this advisory.\n\n",
                        "**Relevance dissent:** aie read this as off-issue.\n\n",
                    ]
                )
            )
            # What the finding rests on and, when escalated, why. Both are
            # single-line fields beside the Reference; a legacy finding has
            # neither and must parse exactly as it did before they existed.
            basis = draw(
                st.sampled_from(
                    [
                        "",
                        "**Basis:** defect — `tests/test_mod.py::test_x`\n",
                        "**Basis:** criterion — \"Docs parse.\" — they do not\n",
                        "**Basis:** rule — \"MUST X\" (`sdlc://guides/style/python`)\n",
                        "**Basis:** judgement — reads awkwardly\n",
                    ]
                )
            )
            escalated = draw(
                st.sampled_from(["", "**Escalated:** judgement basis\n"])
            )
            # The facets, written after the basis lines. Each is optional, so
            # a legacy finding has none; the shapes include the reserved word,
            # a legal name that begins with it, an off-taxonomy nature and a
            # malformed anchor, which must all survive the outline as parsed.
            subsystem = draw(
                st.sampled_from(
                    [
                        "",
                        "**Subsystem:** server\n",
                        "**Subsystem:** `src/sdlc`\n",
                        "**Subsystem:** unresolved (the reference names no file)\n",
                        "**Subsystem:** unresolved-legacy\n",
                        "**Subsystem:** unresolved/\n",
                    ]
                )
            )
            nature = draw(
                st.sampled_from(
                    [
                        "",
                        "**Nature:** maintainability\n",
                        "**Nature:** none — no category fits\n",
                        "**Nature:** bug\n",
                    ]
                )
            )
            anchor = draw(
                st.sampled_from(
                    [
                        "",
                        "**Anchor:** `function:src/mod.py:f` @ `abc1234`\n",
                        "**Anchor:** malformed\n",
                    ]
                )
            )
            # The stated residue relation, a single-line field after the
            # facets; it must survive the outline like them.
            residue = draw(
                st.sampled_from(["", "**Residue of:** A1\n", "**Residue of:** B2, A1, B2\n"])
            )
            rendered.append(
                f"### {finding_id} — Title {index}{marker} — aie (1/3)\n"
                f"**Reference:** `src/mod.py:{index}`\n"
                f"{basis}{escalated}{subsystem}{nature}{anchor}{residue}\n"
                f"{evidence}"
                f"**Issue:** {issue}\n\n"
                f"**Remediation:**\n- [x] Fix it.\n"
                f"{note}"
                f"- [ ] Do it the other way.\n"
                f"- [ ] Other: ____\n\n"
                f"**Touched commit:** {commit}\n"
            )
        bodies.append("\n".join(rendered))

    return _review_document(
        blocking=bodies[0],
        advisory=bodies[1],
        incidental=bodies[2] if counts["incidental"] else None,
    )


@settings(max_examples=75, deadline=None)
@given(document=_review_documents())
def test_render_outline_should_preserve_every_finding_identity(
    document, tmp_path_factory
):
    """Test the outline enumerates exactly what the document does.

    Given:
        Any review document over the shapes that have broken this parser —
        fenced bodies, nested fences, paragraphs opening with a bold span,
        blocking markers on any tier, an absent incidental tier, and present,
        absent, reserved, off-taxonomy or malformed facet lines, and a
        present or absent Residue line.
    When:
        The document is rendered as an outline and both are parsed.
    Then:
        Each finding's identity tuple — basis, escalation and facets included — should
        be unchanged. The outline is what every endpoint injects, so a finding
        it drops or re-tiers is a finding the consumer never learns exists,
        and a basis it drops is a gating decision the consumer cannot make.
    """
    # Arrange
    directory = tmp_path_factory.mktemp("outline")
    source = directory / "review-1.md"
    source.write_text(document)

    # Act
    outline = directory / "outline.md"
    outline.write_text(render_outline(source))

    # Assert
    def identity(path):
        return [
            (
                f.id,
                f.severity,
                f.reference,
                f.title,
                f.touched_commit,
                f.basis,
                f.basis_evidence,
                f.escalated,
                f.subsystem,
                f.nature,
                f.anchor,
                f.anchor_commit,
                f.residue_of,
            )
            for f in parse_review_document(path, issue_number=1, iteration=1).findings
        ]

    assert identity(outline) == identity(source)


@settings(max_examples=75, deadline=None)
@given(document=_review_documents())
def test_render_outline_should_leave_every_body_empty(document, tmp_path_factory):
    """Test the outline holds back every body it claims to hold back.

    Given:
        Any review document over the same generated domain.
    When:
        The outline is parsed.
    Then:
        Every finding should carry an empty issue and an empty remediation. A
        body that survives is the saving silently not taken; one that survives
        PARTLY is worse, because the consumer cannot tell it is reading a
        fragment.
    """
    # Arrange
    directory = tmp_path_factory.mktemp("outline")
    source = directory / "review-1.md"
    source.write_text(document)

    # Act
    outline = directory / "outline.md"
    outline.write_text(render_outline(source))

    # Assert
    parsed = parse_review_document(outline, issue_number=1, iteration=1)
    assert parsed.findings
    for finding in parsed.findings:
        assert not finding.issue.strip(), finding.id
        assert not finding.remediation.strip(), finding.id


@settings(max_examples=50, deadline=None)
@given(
    document=_review_documents(),
    tier=st.sampled_from(
        ["## Tier 1 — Blocking", "## Tier 2 — Advisory", "## Tier 3 — Incidental"]
    ),
)
def test_parse_review_document_should_refuse_a_duplicate_tier_heading(
    document, tier, tmp_path_factory
):
    """Test a second heading for one tier is refused rather than absorbed.

    Given:
        Any review document, with one tier heading appended a second time.
    When:
        It is parsed.
    Then:
        It should raise. A stray second heading files its findings under the
        wrong tier for every human reader while this parser, which prefers the
        `**(BLOCKING)**` marker, reports them correctly — so no check that
        goes through the parser can see the divergence. A real pass shipped 6
        blocking findings under an Advisory heading this way.
    """
    # Arrange
    assume(tier in document)
    directory = tmp_path_factory.mktemp("dup")
    source = directory / "review-1.md"
    source.write_text(document + f"\n\n{tier}\n\n")

    # Act & assert
    with pytest.raises(ValueError, match="duplicate tier heading"):
        parse_review_document(source, issue_number=1, iteration=1)


@settings(max_examples=75, deadline=None)
@given(document=_review_documents())
def test_parse_review_document_should_keep_every_remediation_option(
    document, tmp_path_factory
):
    """Test no remediation loses an option, whatever precedes or follows it.

    Given:
        Any review document, whose findings carry a three-option checklist
        that may be interrupted by a note opening with a bold span.
    When:
        It is parsed.
    Then:
        Every finding should return all three options and its Other: slot, and
        none should absorb the `**Touched commit:**` label below it. The
        checklist is what a remediation is judged against and the fetch that
        serves it is mandatory, so a truncated one is evidence the consumer
        never learns is missing.
    """
    # Arrange
    directory = tmp_path_factory.mktemp("options")
    source = directory / "review-1.md"
    source.write_text(document)

    # Act
    result = parse_review_document(source, issue_number=1, iteration=1)

    # Assert
    for finding in result.findings:
        assert finding.remediation.count("- [") == 3, finding.remediation
        assert "Other:" in finding.remediation
        assert "**Touched commit:**" not in finding.remediation


@settings(max_examples=50, deadline=None)
@given(document=_review_documents())
def test_parse_review_document_should_refuse_any_repeated_id(
    document, tmp_path_factory
):
    """Test a repeated id is refused wherever in a tier the repeat falls.

    Given:
        Any review document, with its first finding heading duplicated
        immediately below itself — inside the tier, where the parser reads it
        as a finding rather than skipping it.
    When:
        It is parsed.
    Then:
        It should raise. Appending the repeat at the end of the document would
        land it after `## Cross-cutting decisions`, where no finding parses at
        all and the assertion would hold vacuously.
    """
    # Arrange
    assume(document.count("### ") >= 1)
    lines = document.splitlines()
    index = next(i for i, line in enumerate(lines) if line.startswith("### "))
    lines.insert(index + 1, lines[index])
    directory = tmp_path_factory.mktemp("dupid")
    source = directory / "review-1.md"
    source.write_text("\n".join(lines))

    # Act & assert
    with pytest.raises(ValueError, match="duplicate finding id"):
        parse_review_document(source, issue_number=1, iteration=1)


# --- Basis, escalation and the pending-confirmation ledger ----------------
#
# Every finding records what it rests on, and gating follows that basis. A
# document written before the field existed — and every PR-URL conversion —
# must parse exactly as it did, with each finding `unrecorded`.


def _based_finding(basis_line="", escalated_line="", finding_id="B1"):
    """A blocking finding carrying the given Basis and Escalated lines."""
    extra = "".join(line + "\n" for line in (basis_line, escalated_line) if line)
    return (
        f"### {finding_id} — Rename foo to bar **(BLOCKING)** — aie (1/3)\n"
        "**Reference:** `src/sdlc/server.py:64`\n"
        f"{extra}\n"
        "**Issue:** The symbol `foo` should be `bar`.\n\n"
        "**Remediation:**\n"
        "- [x] Rename `foo` to `bar`.\n"
        "- [ ] Other: ____\n\n"
        "**Touched commit:** `abc1234`\n"
    )


def _parse_one(tmp_path, document):
    path = tmp_path / "review-1.md"
    path.write_text(document)
    return parse_review_document(path, issue_number=42, iteration=1)


@pytest.mark.parametrize(
    "line, kind, evidence",
    [
        (
            "**Basis:** defect — `tests/test_x.py::test_y`",
            "defect",
            "`tests/test_x.py::test_y`",
        ),
        (
            '**Basis:** criterion — "Docs parse." — they raise',
            "criterion",
            '"Docs parse." — they raise',
        ),
        (
            '**Basis:** `rule` — "MUST X" (`sdlc://guides/style/python`)',
            "rule",
            '"MUST X" (`sdlc://guides/style/python`)',
        ),
        ("**Basis:** Judgement: reads awkwardly", "judgement", "reads awkwardly"),
    ],
)
def test_parse_review_document_should_read_each_basis_kind(
    tmp_path, line, kind, evidence
):
    """Test each of the four basis kinds is split from its evidence.

    Given:
        A blocking finding whose Basis line names one of the four kinds, in
        the plain, backticked or capitalised spellings a consolidator writes.
    When:
        parse_review_document is called.
    Then:
        It should read the kind into `basis` and everything after it into
        `basis_evidence`, leaving the finding blocking.
    """
    # Act
    result = _parse_one(tmp_path, _review_document(blocking=_based_finding(line)))

    # Assert
    finding = result.findings[0]
    assert finding.basis == kind
    assert finding.basis_evidence == evidence
    assert finding.severity == "blocking"


def test_parse_review_document_should_read_a_legacy_finding_as_unrecorded(tmp_path):
    """Test a document written before the field existed parses unchanged.

    Given:
        A blocking finding with no Basis and no Escalated line — the shape of
        every legacy document and every PR-URL conversion.
    When:
        parse_review_document is called.
    Then:
        It should read `basis: unrecorded` with no evidence and no escalation,
        and keep the finding blocking.
    """
    # Act
    result = _parse_one(tmp_path, _review_document(blocking=_BLOCKING_FINDING))

    # Assert
    finding = result.findings[0]
    assert finding.basis == "unrecorded"
    assert finding.basis_evidence == ""
    assert finding.escalated is None
    assert finding.severity == "blocking"


def test_parse_review_document_should_keep_an_unclassifiable_basis_as_evidence(
    tmp_path,
):
    """Test a basis the parser cannot classify is reported, not lost.

    Given:
        A Basis line whose first word is none of the four kinds.
    When:
        parse_review_document is called.
    Then:
        It should read `basis: unrecorded` and keep the whole value as the
        evidence, so the malformed basis stays visible to the escalation that
        exists to surface it.
    """
    # Act
    result = _parse_one(
        tmp_path,
        _review_document(blocking=_based_finding("**Basis:** hunch — feels off")),
    )

    # Assert
    finding = result.findings[0]
    assert finding.basis == "unrecorded"
    assert finding.basis_evidence == "hunch — feels off"


_DECORATIONS = ("", "`", "*", "**", "_", "__")


_SEPARATORS = (" — ", " – ", ": ", " - ", " ")


@st.composite
def _basis_values(draw):
    """Draw a Basis value and the (kind, evidence) the parser should read."""
    evidence = draw(st.from_regex(r"[A-Za-z0-9][A-Za-z0-9 .,()/]{0,30}[A-Za-z0-9)]", fullmatch=True))
    separator = draw(st.sampled_from(_SEPARATORS))
    if draw(st.booleans()):
        kind = draw(st.sampled_from(BASES))
        spelled = draw(st.sampled_from([kind, kind.capitalize(), kind.upper()]))
        mark = draw(st.sampled_from(_DECORATIONS))
        return f"{mark}{spelled}{mark}{separator}{evidence}", (kind, evidence)
    word = draw(st.from_regex(r"[a-z]{1,10}", fullmatch=True).filter(lambda w: w not in BASES))
    value = f"{word}{separator}{evidence}"
    return value, ("unrecorded", value)


@settings(max_examples=100, deadline=None)
@given(case=_basis_values())
@example(case=("rule-based approach", ("unrecorded", "rule-based approach")))
@example(case=("rule_x", ("unrecorded", "rule_x")))
@example(case=("_rule_ — x", ("rule", "x")))
@example(case=("_defect_: y", ("defect", "y")))
@example(case=("__rule__ x", ("rule", "x")))
def test_parse_review_document_should_split_any_basis_value(case, tmp_path_factory):
    """Test the Basis line parser over its whole input domain.

    Given:
        A Basis value built from a kind in any spelling (lower, capitalised
        or upper case), wrapped in any decoration (backticks, asterisks or
        underscores), followed by any separator (dash, colon or space) and
        evidence — or opening with a word that is not one of the four kinds,
        including a kind glued to a hyphen or an underscore and more letters.
    When:
        parse_review_document is called.
    Then:
        A recognised kind should be read into `basis` with the evidence after
        it; any other first word should read `unrecorded` with the whole
        value kept as the evidence.
    """
    # Arrange
    value, (kind, evidence) = case
    directory = tmp_path_factory.mktemp("basis")

    # Act
    result = _parse_one(
        directory, _review_document(blocking=_based_finding(f"**Basis:** {value}"))
    )

    # Assert
    finding = result.findings[0]
    assert finding.basis == kind
    assert finding.basis_evidence == evidence


def test_parse_review_document_should_read_an_escalation(tmp_path):
    """Test an escalated finding carries its reason and keeps its tier.

    Given:
        A blocking finding with a judgement basis and an Escalated line.
    When:
        parse_review_document is called.
    Then:
        It should read the escalation reason and leave the finding blocking,
        since escalation never moves a finding between tiers.
    """
    # Act
    result = _parse_one(
        tmp_path,
        _review_document(
            blocking=_based_finding(
                "**Basis:** judgement — reads awkwardly",
                "**Escalated:** judgement basis",
            )
        ),
    )

    # Assert
    finding = result.findings[0]
    assert finding.escalated == "judgement basis"
    assert finding.basis == "judgement"
    assert finding.severity == "blocking"


def test_parse_review_document_should_ignore_a_basis_inside_a_fence(tmp_path):
    """Test a quoted sample's Basis line is not read as the finding's.

    Given:
        A finding with no Basis line of its own whose issue quotes a fenced
        template sample carrying `**Basis:** defect`.
    When:
        parse_review_document is called.
    Then:
        It should read the finding as `unrecorded`; a sample must never
        supply a basis that would let a finding gate.
    """
    # Arrange
    finding = _BLOCKING_FINDING.replace(
        "**Issue:** The symbol",
        "**Issue:** The template reads:\n\n```markdown\n"
        "**Basis:** defect — `tests/fake.py`\n```\n\nThe symbol",
    )

    # Act
    result = _parse_one(tmp_path, _review_document(blocking=finding))

    # Assert
    assert result.findings[0].basis == "unrecorded"


def test_parse_review_document_should_read_an_advisory_issue_after_a_basis_line(
    tmp_path,
):
    """Test the new fields do not swallow an advisory finding's bare issue.

    Given:
        An advisory finding whose bare issue paragraph follows a Basis and an
        Escalated line beneath the Reference.
    When:
        parse_review_document is called.
    Then:
        It should still capture the paragraph as the issue, without the
        Basis line in it.
    """
    # Arrange
    finding = _ADVISORY_FINDING.replace(
        "**Reference:** `src/sdlc/server.py`\n",
        "**Reference:** `src/sdlc/server.py`\n"
        "**Basis:** judgement — grouping is taste\n"
        "**Escalated:** judgement basis\n",
    )

    # Act
    result = _parse_one(tmp_path, _review_document(advisory=finding))

    # Assert
    parsed = result.findings[0]
    assert "readability nit" in parsed.issue
    assert "**Basis:**" not in parsed.issue
    assert parsed.basis == "judgement"


def test_parse_review_document_should_not_read_remediation_prose_as_the_issue(
    tmp_path,
):
    """Test a finding with no issue paragraph parses with an empty issue.

    Given:
        An advisory finding whose Reference is followed directly by its
        Touched commit and a Remediation label with prose under it, and no
        issue paragraph.
    When:
        parse_review_document is called.
    Then:
        It should read an empty issue rather than the Remediation prose; only
        Basis and Escalated may precede the paragraph.
    """
    # Arrange
    finding = (
        "### A1 — Tidy the import block — aie (1/3)\n"
        "**Reference:** `src/sdlc/server.py`\n\n"
        "**Touched commit:** `def5678`\n\n"
        "**Remediation:**\n"
        "Just fix it by hand.\n"
        "- [x] Group stdlib imports first.\n"
    )

    # Act
    result = _parse_one(tmp_path, _review_document(advisory=finding))

    # Assert
    assert result.findings[0].issue == ""


_PENDING_SECTIONS = textwrap.dedent(
    """\

    ## Closed this round

    - `B7` — Closed earlier — closed by pin

    ## Pending confirmation

    - `B1` — close — one reviewer, no pin
    - `A2` — escalated — judgement basis

    ## Rejected in earlier passes

    - `B9` — Rejected claim — pass 1 — rule not in the guide
    """
)


def test_parse_review_document_should_collect_pending_confirmation_ids(tmp_path):
    """Test the ledger the batched confirmation answers is read whole.

    Given:
        A document whose Pending confirmation section lists two ids, between
        a Closed and a Rejected ledger that list ids of their own.
    When:
        parse_review_document is called.
    Then:
        It should collect exactly the two pending ids, in order, and none
        from the neighbouring ledgers.
    """
    # Act
    result = _parse_one(
        tmp_path, _review_document(blocking=_BLOCKING_FINDING) + _PENDING_SECTIONS
    )

    # Assert
    assert result.pending_confirmation == ["B1", "A2"]


def test_parse_review_document_should_report_no_pending_confirmation_when_absent(
    tmp_path,
):
    """Test a document without the ledger has nothing pending.

    Given:
        An ordinary review document with no Pending confirmation section.
    When:
        parse_review_document is called.
    Then:
        It should report an empty pending list.
    """
    # Act
    result = _parse_one(tmp_path, _review_document(blocking=_BLOCKING_FINDING))

    # Assert
    assert result.pending_confirmation == []


def test_parse_review_document_should_collect_every_ledger_and_each_pending_kind(
    tmp_path,
):
    """Test the closed, rejected and pending ledgers are read with each pending kind.

    Given:
        A document with a Closed this round, a Pending confirmation and a
        Rejected in earlier passes ledger.
    When:
        parse_review_document is called.
    Then:
        It should collect each ledger's ids into its own field, and map each
        pending id to the kind its entry records.
    """
    # Act
    result = _parse_one(
        tmp_path, _review_document(blocking=_BLOCKING_FINDING) + _PENDING_SECTIONS
    )

    # Assert
    assert result.closed == ["B7"]
    assert result.rejected == ["B9"]
    assert result.pending_kinds == {"B1": "close", "A2": "escalated"}


def test_parse_review_document_should_not_read_a_fenced_ledger_sample(tmp_path):
    """Test a ledger quoted inside a fenced block in a finding is not a ledger.

    Given:
        A blocking finding whose body quotes, in a fenced block, a Closed this
        round and a Pending confirmation section each listing an entry.
    When:
        parse_review_document is called.
    Then:
        It should collect no closed id and no pending id, and keep the finding.
    """
    # Arrange
    finding = _BLOCKING_FINDING.replace(
        "**Remediation:**",
        "```markdown\n"
        "## Closed this round\n\n"
        "- `B9` — sample\n\n"
        "## Pending confirmation\n\n"
        "- `B8` — close — sample\n"
        "```\n\n"
        "**Remediation:**",
    )

    # Act
    result = _parse_one(tmp_path, _review_document(blocking=finding))

    # Assert
    assert result.closed == []
    assert result.pending_confirmation == []
    assert result.pending_kinds == {}
    assert [f.id for f in result.findings] == ["B1"]


def test_render_outline_should_keep_the_basis_and_escalation_lines(tmp_path):
    """Test the outline keeps what a consumer gates on without a fetch.

    Given:
        A blocking finding with a Basis and an Escalated line.
    When:
        render_outline is called.
    Then:
        Both lines should survive verbatim while the body is elided.
    """
    # Arrange
    path = tmp_path / "review-1.md"
    basis = "**Basis:** judgement — reads awkwardly"
    escalated = "**Escalated:** judgement basis"
    path.write_text(_review_document(blocking=_based_finding(basis, escalated)))

    # Act
    outline = render_outline(path)

    # Assert
    assert basis in outline
    assert escalated in outline
    assert "**Issue:**" not in outline


def test_render_outline_should_pass_the_pending_confirmation_ledger_through(
    tmp_path,
):
    """Test the outline carries the ledger the next round must copy forward.

    Given:
        A document with a Pending confirmation ledger.
    When:
        The outline is rendered and parsed as a document in its own right.
    Then:
        It should yield the same pending ids as the source.
    """
    # Arrange
    path = tmp_path / "review-1.md"
    path.write_text(_review_document(blocking=_BLOCKING_FINDING) + _PENDING_SECTIONS)
    outline = tmp_path / "outline.md"

    # Act
    outline.write_text(render_outline(path))

    # Assert
    echoed = parse_review_document(outline, issue_number=42, iteration=1)
    assert echoed.pending_confirmation == ["B1", "A2"]


def test_render_findings_should_carry_the_basis_of_a_fetched_finding(
    tmp_path, monkeypatch
):
    """Test a fetched finding states what it rests on.

    Given:
        A document whose blocking finding has a defect basis.
    When:
        render_findings fetches it.
    Then:
        The rendering should carry the basis and its artifact, since a
        remediation of a defect finding must leave a pin for that artifact.
    """
    # Arrange
    monkeypatch.chdir(tmp_path)
    path = _reviews_document(
        tmp_path,
        _review_document(
            blocking=_based_finding("**Basis:** defect — `tests/test_x.py::test_y`")
        ),
    )

    # Act
    result = render_findings(path, ["B1"])

    # Assert
    assert "Basis: defect — `tests/test_x.py::test_y`" in result


def _finding(severity="blocking", basis="unrecorded", finding_id="B1", escalated=None):
    return ReviewFinding(
        id=finding_id,
        title="A finding",
        severity=severity,
        reference="`src/mod.py:1`",
        issue="",
        remediation="",
        touched_commit=None,
        basis=basis,
        escalated=escalated,
    )


def _document(findings=(), pending=()):
    return ReviewFindings(
        issue_number=42,
        iteration=1,
        path=".sdlc/reviews/issue-#42/review-1.md",
        findings=list(findings),
        pending_confirmation=list(pending),
    )


def test_bases_should_name_the_four_writable_kinds():
    """Test the kinds a writer may record are exactly the issue's four.

    Given:
        The module's BASES constant.
    When:
        It is read.
    Then:
        It should hold defect, criterion, rule and judgement — and not
        `unrecorded`, which is what a document without the field parses as
        rather than a basis anyone chooses.
    """
    # Act & assert
    assert BASES == ("defect", "criterion", "rule", "judgement")


@pytest.mark.parametrize("basis", ["defect", "criterion"])
@pytest.mark.parametrize("iterate", [False, True])
@pytest.mark.parametrize("rule_gates", [False, True])
def test_basis_may_gate_should_always_allow_defect_and_criterion(
    basis, iterate, rule_gates
):
    """Test evidence a second reader can check may always gate.

    Given:
        A defect or criterion basis, in either mode and under either role
        policy for rule findings.
    When:
        basis_may_gate is called.
    Then:
        It should return True: no role policy keeps such a finding out of the
        gating set.
    """
    # Act & assert
    assert basis_may_gate(basis, iterate=iterate, rule_gates=rule_gates) is True


@pytest.mark.parametrize("iterate", [False, True])
def test_basis_may_gate_should_follow_the_role_policy_for_rule(iterate):
    """Test a rule finding gates as the raising role's policy says.

    Given:
        A rule basis, in either mode.
    When:
        basis_may_gate is called with the role policy allowing rule findings
        to gate, and again with it declaring them advisory-only.
    Then:
        It should follow the policy: True, then False.
    """
    # Act
    gating = basis_may_gate("rule", iterate=iterate, rule_gates=True)
    advisory_only = basis_may_gate("rule", iterate=iterate, rule_gates=False)

    # Assert
    assert gating is True
    assert advisory_only is False


def test_basis_may_gate_should_bar_judgement_only_in_iterate_mode():
    """Test a judgement finding never holds an iterate run open.

    Given:
        A judgement basis.
    When:
        basis_may_gate is called in and out of iterate mode.
    Then:
        It should return False in iterate mode, and True outside it, where a
        blocking judgement finding is escalated rather than demoted.
    """
    # Act & assert
    assert basis_may_gate("judgement", iterate=True) is False
    assert basis_may_gate("judgement", iterate=False) is True


@pytest.mark.parametrize("iterate", [False, True])
def test_basis_may_gate_should_let_unrecorded_gate_as_before(iterate):
    """Test a legacy finding keeps today's gating.

    Given:
        An unrecorded basis — a legacy or converted document.
    When:
        basis_may_gate is called in either mode.
    Then:
        It should return True.
    """
    # Act & assert
    assert basis_may_gate("unrecorded", iterate=iterate) is True


_AFTER_REPAIR = (
    "unconfirmed after repair — pytest tests/test_x.py passed at abc1234",
    "artifact not found after repair — tests/test_gone.py, then pytest -k x passed at abc1234",
)


@pytest.mark.parametrize(
    "escalated, expected",
    [
        ("unconfirmed after repair — pytest x passed at abc1234", True),
        ("artifact not found after repair — tests/x.py", True),
        ("Unconfirmed After Repair — pytest x errored (exit 2) at abc1234", True),
        ("`unconfirmed after repair` — pytest x passed at abc1234", True),
        ("**artifact not found after repair** — tests/x.py", True),
        ("unconfirmed — pytest x passed at abc1234", False),
        ("unconfirmed — pytest x errored (exit 2) at abc1234", False),
        ("artifact not found", False),
        ("judgement basis", False),
        ("no basis — unconfirmed after repair", False),
        ("unconfirmed after repairs were made", False),
        ("", False),
        (None, False),
        (True, False),
        (False, False),
    ],
)
def test_is_deferral_should_recognise_only_the_after_repair_reasons(escalated, expected):
    """Test the deferral is read from the escalation's reason, and only there.

    Given:
        An Escalated reason: either after-repair reason (in any case, behind
        leading backticks or emphasis), an unrepaired reason, another
        escalation, a reason that only mentions the phrase later, or a bool,
        which carries no reason.
    When:
        is_deferral is called.
    Then:
        It should be true exactly for a reason that opens with an after-repair
        phrase.
    """
    # Act & assert
    assert is_deferral(escalated, basis="defect") is expected


@pytest.mark.parametrize("basis", ["criterion", "rule", "judgement", "unrecorded"])
def test_is_deferral_should_require_a_defect_basis(basis):
    """Test only a defect, which has an artifact to repair, is a deferral.

    Given:
        An after-repair reason on a finding whose basis is not defect.
    When:
        is_deferral is called.
    Then:
        It should be false.
    """
    # Act & assert
    assert is_deferral(_AFTER_REPAIR[0], basis=basis) is False


def test_is_deferral_should_yield_to_a_confirmed_by_user_line():
    """Test the user's confirmation outranks a leftover after-repair line.

    Given:
        A defect carrying both an after-repair reason and a Confirmed by user
        round.
    When:
        is_deferral is called.
    Then:
        It should be false.
    """
    # Act & assert
    assert is_deferral(_AFTER_REPAIR[0], basis="defect", confirmed_by_user="2") is False


_REASON_CASES = st.sampled_from([str.lower, str.upper, str.title, str.swapcase])
_REASON_SUFFIXES = st.tuples(
    st.sampled_from(["", " — ", ": ", ".", " (", "` — ", "** — "]),
    st.text(alphabet=string.printable, max_size=30),
).map(lambda parts: parts[0] + parts[1] if parts[0] else "")


@settings(max_examples=200)
@given(
    lead=st.text(alphabet="`* ", max_size=5),
    reason=st.sampled_from(["unconfirmed after repair", "artifact not found after repair"]),
    case=_REASON_CASES,
    suffix=_REASON_SUFFIXES,
    basis=st.sampled_from(["defect", "criterion", "rule", "judgement", "unrecorded"]),
    confirmed_by_user=st.one_of(st.none(), st.just(""), st.sampled_from(["1", "2", "applied"])),
)
def test_is_deferral_should_hold_for_any_after_repair_reason_on_an_unconfirmed_defect(
    lead, reason, case, suffix, basis, confirmed_by_user
):
    """Test the deferral predicate over the reasons a consolidator may write.

    Given:
        Any run of backticks, asterisks and spaces, an after-repair reason in
        any case, any suffix after a word boundary, any basis, and any
        Confirmed by user value or none.
    When:
        is_deferral is called.
    Then:
        It should be true exactly when the basis is defect and no Confirmed
        by user value is set.
    """
    # Arrange
    escalated = lead + case(reason) + suffix

    # Act
    result = is_deferral(escalated, basis=basis, confirmed_by_user=confirmed_by_user)

    # Assert
    assert result is (basis == "defect" and not confirmed_by_user)


def test_deferrals_should_list_only_the_deferred_findings_in_order():
    """Test the one projection both the round summary and the ledger read.

    Given:
        A document holding a deferral, a confirmed deferral that kept its
        after-repair line, a criterion finding with an after-repair reason,
        and a second deferral.
    When:
        deferrals is called on its findings.
    Then:
        It should list the two deferrals, in document order.
    """
    # Arrange
    findings = [
        _finding(basis="defect", finding_id="B1", escalated=_AFTER_REPAIR[0]),
        dataclasses.replace(
            _finding(basis="defect", finding_id="B2", escalated=_AFTER_REPAIR[0]), confirmed_by_user="2"
        ),
        _finding(basis="criterion", finding_id="B3", escalated=_AFTER_REPAIR[0]),
        _finding("advisory", "defect", "A1", _AFTER_REPAIR[1]),
    ]

    # Act
    result = deferrals(findings)

    # Assert
    assert result == ["B1", "A1"]


def test_gates_should_not_release_a_criterion_finding_on_an_after_repair_reason():
    """Test the deferral release requires a defect basis.

    Given:
        A blocking criterion finding carrying an after-repair reason.
    When:
        gates is called in iterate mode.
    Then:
        It should gate.
    """
    # Act & assert
    assert gates("blocking", "criterion", escalated=_AFTER_REPAIR[0], iterate=True) is True


def test_gates_should_gate_a_confirmed_advisory_past_the_advisory_cap():
    """Test the user's confirmation outranks the advisory-gates cap.

    Given:
        An advisory defect carrying a Confirmed by user round, with the
        advisory-gates cap passed.
    When:
        gates is called in iterate mode.
    Then:
        It should gate.
    """
    # Act & assert
    assert gates(
        "advisory",
        "defect",
        escalated=None,
        iterate=True,
        advisory_gates=False,
        confirmed_by_user="2",
    ) is True


def test_finding_gates_should_gate_a_confirmed_deferral_that_kept_its_escalated_line():
    """Test the user's confirmation takes effect without the line edit.

    Given:
        A blocking defect carrying both an after-repair Escalated line and a
        Confirmed by user round.
    When:
        finding_gates is called in iterate mode.
    Then:
        It should gate.
    """
    # Arrange
    finding = dataclasses.replace(
        _finding(basis="defect", escalated=_AFTER_REPAIR[0]), confirmed_by_user="2"
    )

    # Act & assert
    assert finding_gates(finding, iterate=True) is True


@pytest.mark.parametrize("severity", ["blocking", "advisory"])
@pytest.mark.parametrize("escalated", _AFTER_REPAIR)
def test_gates_should_release_a_deferral_only_in_iterate_mode(severity, escalated):
    """Test gates reads the escalation's reason, not just its presence.

    Given:
        A blocking or advisory defect with either after-repair reason.
    When:
        gates is called in iterate mode, and for the blocking one outside it.
    Then:
        It should not gate in iterate mode, and a blocking one should gate
        outside it.
    """
    # Act
    in_loop = gates(severity, "defect", escalated=escalated, iterate=True)
    outside = gates(severity, "defect", escalated=escalated, iterate=False)

    # Assert
    assert in_loop is False
    assert outside is (severity == "blocking")


@pytest.mark.parametrize("severity", ["blocking", "advisory"])
@pytest.mark.parametrize(
    "escalated",
    [True, "unconfirmed — pytest x passed at abc1234", "artifact not found"],
)
def test_gates_should_keep_gating_an_unrepaired_or_legacy_defect_escalation(severity, escalated):
    """Test an escalation without the failed repair still gates.

    Given:
        A blocking or advisory defect escalated as unconfirmed or artifact not
        found, or recorded as a bare True by a state file written before the
        reason was kept.
    When:
        gates is called in iterate mode.
    Then:
        It should gate.
    """
    # Act & assert
    assert gates(severity, "defect", escalated=escalated, iterate=True) is True


@pytest.mark.parametrize("iterate", [False, True])
def test_may_report_clean_should_refuse_while_confirmation_is_pending(iterate):
    """Test a run cannot report clean on an unconfirmed removal.

    Given:
        A round whose only blocking finding was closed by one reviewer with
        no pin: removed from the tiers provisionally, its id recorded in the
        Pending confirmation ledger, so no gating finding remains open.
    When:
        may_report_clean is called.
    Then:
        It should return False — neither corroboration nor the batched
        confirmation has settled the removal.
    """
    # Arrange
    document = _document(findings=[], pending=["B1"])

    # Act & assert
    assert may_report_clean(document, iterate=iterate) is False


@pytest.mark.parametrize("iterate", [False, True])
def test_may_report_clean_should_report_clean_once_the_ledger_is_empty(iterate):
    """Test the batched confirmation is what releases the run.

    Given:
        An empty Pending confirmation ledger and only an incidental
        finding.
    When:
        may_report_clean is called.
    Then:
        It should return True.
    """
    # Arrange
    document = _document(findings=[_finding("incidental", "judgement", "I1")])

    # Act & assert
    assert may_report_clean(document, iterate=iterate) is True


@pytest.mark.parametrize("basis", ["defect", "criterion", "rule", "judgement", "unrecorded"])
def test_may_report_clean_should_refuse_an_open_blocking_finding_outside_iterate_mode(
    basis,
):
    """Test an ordinary review terminates only with no blocking finding.

    Given:
        An open blocking finding of any basis, outside iterate mode.
    When:
        may_report_clean is called.
    Then:
        It should return False, as it always has.
    """
    # Arrange
    document = _document(findings=[_finding("blocking", basis)])

    # Act & assert
    assert may_report_clean(document, iterate=False) is False


def test_may_report_clean_should_ignore_advisory_findings_outside_iterate_mode():
    """Test advisories never gate an ordinary review.

    Given:
        Open advisory findings with gating bases, outside iterate mode.
    When:
        may_report_clean is called.
    Then:
        It should return True.
    """
    # Arrange
    document = _document(
        findings=[_finding("advisory", "defect", "A1"), _finding("advisory", "rule", "A2")]
    )

    # Act & assert
    assert may_report_clean(document, iterate=False) is True


@pytest.mark.parametrize("basis", ["defect", "criterion"])
def test_may_report_clean_should_gate_an_advisory_with_a_gating_basis_in_iterate_mode(
    basis,
):
    """Test the loop cannot empty its predicate by leaving work advisory.

    Given:
        An open advisory finding with a defect or criterion basis, in iterate
        mode.
    When:
        may_report_clean is called.
    Then:
        It should return False.
    """
    # Arrange
    document = _document(findings=[_finding("advisory", basis, "A1")])

    # Act & assert
    assert may_report_clean(document, iterate=True) is False


@pytest.mark.parametrize("basis", ["rule", "unrecorded"])
def test_may_report_clean_should_not_gate_an_advisory_rule_or_unrecorded_finding_in_iterate_mode(
    basis,
):
    """Test an advisory the role's policy placed below blocking does not gate.

    Given:
        An open advisory finding with a rule basis (one its role's Blocking
        policy made advisory) or an unrecorded basis (an advisory never
        gated), in iterate mode.
    When:
        may_report_clean is called.
    Then:
        It should return True.
    """
    # Arrange
    document = _document(findings=[_finding("advisory", basis, "A1")])

    # Act & assert
    assert may_report_clean(document, iterate=True) is True


def test_may_report_clean_should_not_gate_an_advisory_judgement_finding_in_iterate_mode():
    """Test a matter of taste left advisory cannot hold the loop open.

    Given:
        An open advisory judgement finding in iterate mode, with an empty
        ledger.
    When:
        may_report_clean is called.
    Then:
        It should return True.
    """
    # Arrange
    document = _document(findings=[_finding("advisory", "judgement", "A1")])

    # Act & assert
    assert may_report_clean(document, iterate=True) is True


def test_may_report_clean_should_release_an_escalated_blocking_judgement_finding():
    """Test an escalated judgement finding is held by the ledger, not by itself.

    Given:
        An open blocking judgement finding carrying an Escalated line, in
        iterate mode, with an empty ledger — the state after the batched
        confirmation kept it.
    When:
        may_report_clean is called.
    Then:
        It should return True.
    """
    # Arrange
    finding = _finding("blocking", "judgement", escalated="judgement basis")
    document = _document(findings=[finding])

    # Act & assert
    assert may_report_clean(document, iterate=True) is True


def test_may_report_clean_should_hold_an_unescalated_blocking_judgement_finding():
    """Test a blocking judgement finding cannot leave the predicate silently.

    Given:
        An open blocking judgement finding with no Escalated line, in iterate
        mode, with an empty ledger.
    When:
        may_report_clean is called.
    Then:
        It should return False; nothing recorded its escalation, so dropping
        it would be the silent demotion the escalation rule forbids.
    """
    # Arrange
    document = _document(findings=[_finding("blocking", "judgement")])

    # Act & assert
    assert may_report_clean(document, iterate=True) is False


@pytest.mark.parametrize("severity", ["blocking", "advisory"])
@pytest.mark.parametrize(
    "escalated",
    ["unconfirmed — pytest tests/test_x.py passed at abc1234", "artifact not found"],
)
def test_may_report_clean_should_hold_an_escalated_defect_finding(severity, escalated):
    """Test an escalation does not by itself release a defect finding.

    Given:
        An open blocking or advisory defect finding whose artifact did not
        confirm it at HEAD, so it carries an unconfirmed or artifact-not-found
        Escalated line, in iterate mode, with an empty ledger.
    When:
        may_report_clean is called.
    Then:
        It should return False; an unrepaired escalation still gates, and
        only the failed repair attempt makes it a deferral.
    """
    # Arrange
    document = _document(findings=[_finding(severity, "defect", escalated=escalated)])

    # Act & assert
    assert may_report_clean(document, iterate=True) is False


@pytest.mark.parametrize("severity", ["blocking", "advisory"])
@pytest.mark.parametrize("escalated", _AFTER_REPAIR)
def test_may_report_clean_should_release_a_deferral_in_either_tier(severity, escalated):
    """Test a defect still unconfirmed after its repair stops gating in place.

    Given:
        An open blocking or advisory defect finding whose Escalated line reads
        unconfirmed after repair or artifact not found after repair, in
        iterate mode, with an empty ledger.
    When:
        may_report_clean is called.
    Then:
        It should return True: a deferral does not gate in Tier 1 or Tier 2,
        and only its pending ledger entry holds the round open.
    """
    # Arrange
    document = _document(findings=[_finding(severity, "defect", escalated=escalated)])

    # Act & assert
    assert may_report_clean(document, iterate=True) is True


def test_may_report_clean_should_hold_a_deferral_while_its_entry_is_pending():
    """Test a deferral never reports clean while it waits for the user.

    Given:
        A blocking deferral with its deferred entry in the Pending
        confirmation ledger, in iterate mode.
    When:
        may_report_clean is called.
    Then:
        It should return False.
    """
    # Arrange
    finding = _finding("blocking", "defect", escalated=_AFTER_REPAIR[0])
    document = _document(findings=[finding], pending=["B1"])

    # Act & assert
    assert may_report_clean(document, iterate=True) is False


def test_may_report_clean_should_hold_a_blocking_deferral_outside_iterate_mode():
    """Test the deferral release is iterate-only.

    Given:
        A blocking deferral and an empty ledger, outside iterate mode.
    When:
        may_report_clean is called.
    Then:
        It should return False: outside iterate mode every blocking finding
        gates.
    """
    # Arrange
    document = _document(findings=[_finding("blocking", "defect", escalated=_AFTER_REPAIR[0])])

    # Act & assert
    assert may_report_clean(document, iterate=False) is False


@pytest.mark.parametrize("severity", ["blocking", "advisory"])
def test_may_report_clean_should_gate_a_deferral_the_user_confirmed(severity):
    """Test a confirmed deferral gates again.

    Given:
        A blocking or advisory defect finding whose Escalated line the next
        round replaced with Confirmed by user, with an empty ledger, in
        iterate mode.
    When:
        may_report_clean is called.
    Then:
        It should return False; its basis stays defect, so it is not released
        the way PR #52's judgement restatement was.
    """
    # Arrange
    finding = dataclasses.replace(_finding(severity, "defect"), confirmed_by_user="3")
    document = _document(findings=[finding])

    # Act & assert
    assert may_report_clean(document, iterate=True) is False


def test_parse_review_document_should_read_a_confirmed_by_user_line(tmp_path):
    """Test a confirmed deferral's answer is parsed off its finding.

    Given:
        A blocking defect finding carrying a Confirmed by user line and no
        Escalated line.
    When:
        parse_review_document is called.
    Then:
        It should read the round into confirmed_by_user, leave escalated
        unset, and keep the basis defect.
    """
    # Act
    result = _parse_one(
        tmp_path,
        _review_document(
            blocking=_based_finding(
                "**Basis:** defect — `tests/test_x.py::test_y`",
                "**Confirmed by user:** 3",
            )
        ),
    )

    # Assert
    finding = result.findings[0]
    assert finding.confirmed_by_user == "3"
    assert finding.escalated is None
    assert finding.basis == "defect"


def test_parse_review_document_should_default_confirmed_by_user_to_none(tmp_path):
    """Test a finding without the line has no confirmation.

    Given:
        A blocking finding with a deferral's Escalated line.
    When:
        parse_review_document is called.
    Then:
        confirmed_by_user should be None and the finding a deferral.
    """
    # Act
    result = _parse_one(
        tmp_path,
        _review_document(
            blocking=_based_finding(
                "**Basis:** defect — `tests/test_x.py::test_y`",
                f"**Escalated:** {_AFTER_REPAIR[0]}",
            )
        ),
    )

    # Assert
    finding = result.findings[0]
    assert finding.confirmed_by_user is None
    assert is_deferral(finding.escalated, basis=finding.basis) is True


def test_render_outline_should_keep_the_confirmed_by_user_line(tmp_path):
    """Test the outline keeps what makes a confirmed deferral gate.

    Given:
        A blocking finding with a Confirmed by user line.
    When:
        render_outline is called and the outline parsed back.
    Then:
        The line should survive verbatim and parse to the same value, while
        the body is elided.
    """
    # Arrange
    path = tmp_path / "review-1.md"
    confirmed = "**Confirmed by user:** 3"
    path.write_text(
        _review_document(blocking=_based_finding("**Basis:** defect — `tests/test_x.py::test_y`", confirmed))
    )
    outline_path = tmp_path / "outline.md"

    # Act
    outline = render_outline(path)
    outline_path.write_text(outline)

    # Assert
    assert confirmed in outline
    assert "**Issue:**" not in outline
    echoed = parse_review_document(outline_path, issue_number=42, iteration=1)
    assert echoed.findings[0].confirmed_by_user == "3"


def test_render_findings_should_carry_the_confirmed_by_user_line(tmp_path, monkeypatch):
    """Test a fetched confirmed deferral says it was confirmed.

    Given:
        A document whose blocking defect finding carries Confirmed by user.
    When:
        render_findings fetches it.
    Then:
        The rendering should carry the confirmation round.
    """
    # Arrange
    monkeypatch.chdir(tmp_path)
    path = _reviews_document(
        tmp_path,
        _review_document(
            blocking=_based_finding(
                "**Basis:** defect — `tests/test_x.py::test_y`", "**Confirmed by user:** 3"
            )
        ),
    )

    # Act
    result = render_findings(path, ["B1"])

    # Assert
    assert "Confirmed by user: 3" in result


@pytest.mark.parametrize("iterate", [False, True])
def test_may_report_clean_should_never_gate_an_incidental_finding(iterate):
    """Test a deferral never holds a run open.

    Given:
        An open incidental finding with a defect basis.
    When:
        may_report_clean is called in either mode.
    Then:
        It should return True.
    """
    # Arrange
    document = _document(findings=[_finding("incidental", "defect", "I1")])

    # Act & assert
    assert may_report_clean(document, iterate=iterate) is True


_SEVERITIES = st.sampled_from(["blocking", "advisory", "incidental"])
_ALL_BASES = st.sampled_from(["defect", "criterion", "rule", "judgement", "unrecorded"])
_ESCALATIONS = st.sampled_from(
    [
        None,
        "judgement basis",
        "unconfirmed — pytest x passed at abc1234",
        "unconfirmed after repair — pytest x passed at abc1234",
        "artifact not found after repair — tests/x.py",
    ]
)
_FINDING_SETS = st.lists(
    st.tuples(_SEVERITIES, _ALL_BASES, _ESCALATIONS), max_size=6
).map(
    lambda triples: [
        _finding(severity, basis, f"X{index}", escalated)
        for index, (severity, basis, escalated) in enumerate(triples)
    ]
)


@settings(max_examples=100, deadline=None)
@given(
    findings=_FINDING_SETS,
    pending=st.lists(st.from_regex(r"[BAI][1-9]", fullmatch=True), min_size=1),
    iterate=st.booleans(),
)
def test_may_report_clean_should_be_false_whenever_confirmation_is_pending(
    findings, pending, iterate
):
    """Test no finding set clears a run while the ledger holds an entry.

    Given:
        Any set of open findings, any non-empty Pending confirmation ledger,
        and either mode.
    When:
        may_report_clean is called.
    Then:
        It should return False.
    """
    # Act & assert
    assert may_report_clean(_document(findings, pending), iterate=iterate) is False


@settings(max_examples=100, deadline=None)
@given(findings=_FINDING_SETS, iterate=st.booleans())
def test_may_report_clean_should_match_the_gating_predicate(findings, iterate):
    """Test clean means exactly that no finding gates.

    Given:
        Any set of open findings, an empty ledger, and either mode.
    When:
        may_report_clean is called.
    Then:
        It should be True exactly when no finding gates: outside iterate mode
        no blocking finding is open; in iterate mode no finding is open that
        is neither a deferral (a defect escalated unconfirmed or artifact not
        found after repair) nor, if blocking, an escalated judgement one, nor, if
        advisory, one without a defect or criterion basis.
    """
    # Arrange
    # The oracle is the issue's table, stated without the unit's helper: in
    # iterate mode a deferral (a defect only) never gates, a blocking finding gates unless it
    # is an escalated judgement, and an advisory gates only on a defect or
    # criterion basis.
    def deferral(f):
        return f.basis == "defect" and bool(f.escalated) and f.escalated.startswith(
            ("unconfirmed after repair", "artifact not found after repair")
        )

    if iterate:
        gating = any(
            not deferral(f)
            and (
                (f.severity == "blocking" and not (f.basis == "judgement" and f.escalated))
                or (f.severity == "advisory" and f.basis in ("defect", "criterion"))
            )
            for f in findings
        )
    else:
        gating = any(f.severity == "blocking" for f in findings)

    # Act
    clean = may_report_clean(_document(findings), iterate=iterate)

    # Assert
    assert clean is (not gating)


@settings(max_examples=100, deadline=None)
@given(
    findings=_FINDING_SETS,
    iterate=st.booleans(),
    advisory_gates=st.booleans(),
)
def test_finding_gates_should_agree_with_may_report_clean(findings, iterate, advisory_gates):
    """Test the per-finding predicate is exactly the round predicate's half.

    Given:
        Any set of open findings, an empty ledger, either mode, and advisories
        gating or not.
    When:
        finding_gates is called on each finding and may_report_clean on the
        document.
    Then:
        The round should be clean exactly when no finding gates.
    """
    # Act
    gating = [
        finding_gates(f, iterate=iterate, advisory_gates=advisory_gates) for f in findings
    ]
    clean = may_report_clean(
        _document(findings), iterate=iterate, advisory_gates=advisory_gates
    )

    # Assert
    assert clean is (not any(gating))


@pytest.mark.parametrize("basis", ["defect", "criterion"])
def test_finding_gates_should_release_a_gating_advisory_once_advisories_stop_gating(basis):
    """Test advisory-gates-for-rounds turns advisory gating off.

    Given:
        An advisory finding on a gating basis, in iterate mode.
    When:
        finding_gates is called with advisory_gates True, then False.
    Then:
        It should gate, then not gate.
    """
    # Arrange
    finding = _finding("advisory", basis, "A1")

    # Act & assert
    assert finding_gates(finding, iterate=True, advisory_gates=True) is True
    assert finding_gates(finding, iterate=True, advisory_gates=False) is False


@pytest.mark.parametrize("iterate", [False, True])
def test_finding_gates_should_keep_blocking_findings_gating_when_advisories_stop(iterate):
    """Test the advisory cap never releases a blocking finding.

    Given:
        An open blocking defect finding.
    When:
        finding_gates is called with advisory_gates False in either mode.
    Then:
        It should still gate.
    """
    # Act & assert
    assert finding_gates(
        _finding("blocking", "defect"), iterate=iterate, advisory_gates=False
    ) is True


def test_may_report_clean_should_report_an_advisory_only_round_clean_past_the_cap():
    """Test a round holding only gating advisories is clean once they stop gating.

    Given:
        An iterate round whose only open finding is an advisory criterion one.
    When:
        may_report_clean is called with advisory_gates True, then False.
    Then:
        It should refuse, then report clean.
    """
    # Arrange
    document = _document([_finding("advisory", "criterion", "A1")])

    # Act & assert
    assert may_report_clean(document, iterate=True) is False
    assert may_report_clean(document, iterate=True, advisory_gates=False) is True


def test_may_report_clean_should_still_refuse_a_pending_ledger_past_the_advisory_cap():
    """Test the advisory cap does not bypass the batched confirmation.

    Given:
        An iterate round with no open finding and one pending entry.
    When:
        may_report_clean is called with advisory_gates False.
    Then:
        It should return False.
    """
    # Act & assert
    assert may_report_clean(_document([], ["B1"]), iterate=True, advisory_gates=False) is False


@settings(max_examples=100, deadline=None)
@given(
    finding=_FINDING_SETS.filter(len).map(lambda findings: findings[0]),
    iterate=st.booleans(),
    advisory_gates=st.booleans(),
)
def test_gates_should_agree_with_finding_gates(finding, iterate, advisory_gates):
    """Test the three-field core decides exactly as the per-finding predicate.

    Given:
        Any open finding, either mode, and advisories gating or not.
    When:
        gates is called with the finding's severity, basis and escalation
        reason.
    Then:
        It should return what finding_gates returns for that finding.
    """
    # Act
    core = gates(
        finding.severity,
        finding.basis,
        escalated=finding.escalated,
        iterate=iterate,
        advisory_gates=advisory_gates,
    )

    # Assert
    assert core is finding_gates(finding, iterate=iterate, advisory_gates=advisory_gates)


def test_fetch_issue_body_should_return_the_issue_body(mocker):
    """Test the issue body is fetched through gh against the resolved repo.

    Given:
        A repository that is not a fork and an issue whose body gh returns.
    When:
        fetch_issue_body is called.
    Then:
        It should return that body.
    """
    # Arrange
    responses = {
        ("repo", "view", "--json", _REPO_VIEW_FIELDS): _REPO_NOT_FORK,
        ("issue", "view", "40", "--json", "body", "--jq", ".body"): "## Expected Outcome\n- x\n",
    }
    mocker.patch.object(subprocess, "run", _make_fake_subprocess_run(responses))

    # Act
    body = pr_state.fetch_issue_body(40)

    # Assert
    assert body == "## Expected Outcome\n- x\n"


def test_fetch_issue_body_should_address_the_upstream_of_a_fork(mocker):
    """Test a fork's issue is read from the upstream repository.

    Given:
        A Repo whose repo_flag names the upstream, and an empty body.
    When:
        fetch_issue_body is called with that Repo.
    Then:
        It should pass --repo with the upstream and return an empty string.
    """
    # Arrange
    repo = pr_state.Repo(owner="up", name="sdlc", repo_flag="up/sdlc")
    responses = {
        ("issue", "view", "40", "--json", "body", "--jq", ".body", "--repo", "up/sdlc"): "",
    }
    mocker.patch.object(subprocess, "run", _make_fake_subprocess_run(responses))

    # Act
    body = pr_state.fetch_issue_body(40, repo)

    # Assert
    assert body == ""


# ---------------------------------------------------------------------------
# Origin and the dispositions section (iterate rounds)
# ---------------------------------------------------------------------------


def test_parse_review_document_should_read_a_findings_origin(tmp_path):
    """Test an iterate round's Origin line is read onto the finding.

    Given:
        A blocking finding with a Basis line and an Origin naming a regression.
    When:
        parse_review_document is called.
    Then:
        It should read the whole origin value and keep the basis.
    """
    # Act
    result = _parse_one(
        tmp_path,
        _review_document(
            blocking=_based_finding(
                "**Basis:** defect — `pytest tests/test_x.py`",
                "**Origin:** regression of B3@2 (abc1234)",
            )
        ),
    )

    # Assert
    finding = result.findings[0]
    assert finding.origin == "regression of B3@2 (abc1234)"
    assert finding.basis == "defect"


def test_parse_review_document_should_read_no_origin_outside_iterate(tmp_path):
    """Test a finding with no Origin line has none.

    Given:
        A blocking finding without an Origin line.
    When:
        parse_review_document is called.
    Then:
        Its origin should be None.
    """
    # Act
    result = _parse_one(tmp_path, _review_document(blocking=_based_finding("**Basis:** judgement — taste")))

    # Assert
    assert result.findings[0].origin is None


def test_parse_review_document_should_read_an_advisory_issue_after_an_origin_line(tmp_path):
    """Test an Origin line between the Reference and an advisory's bare paragraph is skipped.

    Given:
        An advisory finding whose bare issue follows a Basis and an Origin line.
    When:
        parse_review_document is called.
    Then:
        It should capture the paragraph as the issue, without the Origin line.
    """
    # Arrange
    finding = _ADVISORY_FINDING.replace(
        "**Reference:** `src/sdlc/server.py`\n",
        "**Reference:** `src/sdlc/server.py`\n"
        "**Basis:** criterion — \"Grouped.\" — not grouped\n"
        "**Origin:** latent\n",
    )

    # Act
    result = _parse_one(tmp_path, _review_document(advisory=finding))

    # Assert
    parsed = result.findings[0]
    assert "readability nit" in parsed.issue
    assert "**Origin:**" not in parsed.issue
    assert parsed.origin == "latent"


def test_parse_review_document_should_read_the_dispositions_section(tmp_path):
    """Test the per-round dispositions parse with agreement and applied answers.

    Given:
        A document whose Dispositions this round section has a carry, a
        capitalised close, an unexamined entry and one with no applied field.
    When:
        parse_review_document is called.
    Then:
        It should read each into disposition, agreement and applied, lower-cased,
        an absent applied as —, and list no disposition as a closed id.
    """
    # Arrange
    document = _review_document(blocking=_BLOCKING_FINDING).replace(
        "## Cross-cutting decisions",
        "## Dispositions this round\n\n"
        "- `B1` — carry — majority — applied yes\n"
        "- `B2` — Close — Unanimous — applied Yes\n"
        "- `A3` — unexamined — missing — applied —\n"
        "- `A4` — reject — split\n\n"
        "## Cross-cutting decisions",
    )

    # Act
    result = _parse_one(tmp_path, document)

    # Assert
    assert result.dispositions == {
        "B1": {"disposition": "carry", "agreement": "majority", "applied": "yes"},
        "B2": {"disposition": "close", "agreement": "unanimous", "applied": "yes"},
        "A3": {"disposition": "unexamined", "agreement": "missing", "applied": "—"},
        "A4": {"disposition": "reject", "agreement": "split", "applied": "—"},
    }
    assert result.closed == []


def test_parse_review_document_should_not_read_applied_as_the_agreement(tmp_path):
    """Test an entry that omits its agreement keeps its applied answer.

    Given:
        A dispositions section whose entries omit the agreement field.
    When:
        parse_review_document is called.
    Then:
        Each should read an empty agreement and the applied answer as written.
    """
    # Arrange
    document = _review_document(blocking=_BLOCKING_FINDING).replace(
        "## Cross-cutting decisions",
        "## Dispositions this round\n\n"
        "- `B1` — carry — applied yes\n"
        "- `B2` — close — applied —\n\n"
        "## Cross-cutting decisions",
    )

    # Act
    result = _parse_one(tmp_path, document)

    # Assert
    assert result.dispositions == {
        "B1": {"disposition": "carry", "agreement": "", "applied": "yes"},
        "B2": {"disposition": "close", "agreement": "", "applied": "—"},
    }


def test_parse_review_document_should_read_no_dispositions_without_the_section(tmp_path):
    """Test a document without the iterate section has no dispositions.

    Given:
        An ordinary review document.
    When:
        parse_review_document is called.
    Then:
        Its dispositions should be empty.
    """
    # Act
    result = _parse_one(tmp_path, _review_document(blocking=_BLOCKING_FINDING))

    # Assert
    assert result.dispositions == {}


def test_parse_reviewers_per_role_should_read_the_composition_line(tmp_path):
    """Test the baseline's reviewers per role come from its Composition line.

    Given:
        A document whose fenced sample says 5 reviewers and whose header says 2.
    When:
        parse_reviewers_per_role is called.
    Then:
        It should return 2, ignoring the fenced sample.
    """
    # Arrange
    path = tmp_path / "review-1.md"
    path.write_text(
        "# Review\n\n```markdown\nComposition: `5` reviewer(s) per role\n```\n\n"
        "Header. Composition: `2` reviewer(s) per role across role(s) `aie`.\n"
    )

    # Act & assert
    assert pr_state.parse_reviewers_per_role(path) == 2


def test_parse_reviewers_per_role_should_not_let_a_finding_body_stand_in_for_the_header(tmp_path):
    """Test a Composition line quoted in a finding body never overrides the header.

    Given:
        A header stating 3 reviewers per role, and a finding body below it
        quoting "Composition: 1 reviewer(s) per role across role(s)".
    When:
        parse_reviewers_per_role is called.
    Then:
        It should return 3.
    """
    # Arrange
    path = tmp_path / "review-1.md"
    path.write_text(
        "# Review\n\nComposition: `3` reviewer(s) per role across role(s) `python`.\n\n"
        "## Tier 1 — Blocking\n\nThe body quotes Composition: 1 reviewer(s) per role across role(s) `aie`.\n"
    )

    # Act & assert
    assert pr_state.parse_reviewers_per_role(path) == 3


def test_parse_reviewers_per_role_should_return_none_for_a_malformed_header(tmp_path):
    """Test the first anchored Composition line decides, even when it states no number.

    Given:
        A header Composition line naming its roles but no reviewer count, and
        a finding body quoting a well-formed Composition line.
    When:
        parse_reviewers_per_role is called.
    Then:
        It should return None rather than the body's number.
    """
    # Arrange
    path = tmp_path / "review-1.md"
    path.write_text(
        "# Review\n\nComposition: several reviewers across role(s) `python`.\n\n"
        "The body quotes Composition: `1` reviewer(s) per role across role(s) `aie`.\n"
    )

    # Act & assert
    assert pr_state.parse_reviewers_per_role(path) is None


def test_parse_reviewers_per_role_should_return_none_without_a_number(tmp_path):
    """Test a document with no readable Composition line yields None.

    Given:
        A document with no Composition line.
    When:
        parse_reviewers_per_role is called.
    Then:
        It should return None.
    """
    # Arrange
    path = tmp_path / "review-1.md"
    path.write_text("# Review\n\nNo composition here.\n")

    # Act & assert
    assert pr_state.parse_reviewers_per_role(path) is None


def test_render_outline_should_keep_the_origin_line(tmp_path):
    """Test the outline the implement loop and phase 2 read keeps each origin.

    Given:
        A finding carrying an Origin line.
    When:
        render_outline is called.
    Then:
        The Origin line should survive while the Issue body is elided.
    """
    # Arrange
    path = tmp_path / "review-1.md"
    path.write_text(
        _review_document(
            blocking=_based_finding("**Basis:** defect — `x`", "**Origin:** latent")
        )
    )

    # Act
    outline = render_outline(path)

    # Assert
    assert "**Origin:** latent" in outline
    assert "**Issue:**" not in outline


# ---------------------------------------------------------------------------
# Facets: subsystem, nature and the graph anchor
# ---------------------------------------------------------------------------


def _faceted_finding(*lines, finding_id="B1"):
    """A blocking finding with a Basis line followed by the given facet lines."""
    return _based_finding("**Basis:** defect — `x`", "\n".join(lines), finding_id=finding_id)


KEPT_NATURES = (
    "correctness",
    "error-handling",
    "test-gap",
    "docs-drift",
    "security",
    "performance",
    "maintainability",
    "style",
)


def test_natures_should_be_the_taxonomy_the_agreement_check_kept():
    """Test the parser's vocabulary is the taxonomy the agreement check kept, in order.

    Given:
        pr_state.NATURES, parsed from nature-taxonomy.md at import.
    When:
        It is read.
    Then:
        It should be the eight taxonomy values, without `none` or `unassigned`.
    """
    # Act
    natures = pr_state.NATURES

    # Assert
    assert natures == KEPT_NATURES
    assert pr_state.NATURE_NONE not in natures
    assert pr_state.NATURE_UNASSIGNED not in natures


def test_nature_values_should_read_a_candidate_taxonomy_file_without_none(tmp_path):
    """Test the vocabulary parser reads any taxonomy file, in order, leaving out `none`.

    Given:
        A candidate taxonomy listing `alpha`, `none` and `beta`, and a line
        that is not a legend entry.
    When:
        nature_values is called with its path.
    Then:
        It should return alpha and beta, in that order.
    """
    # Arrange
    path = tmp_path / "taxonomy.md"
    path.write_text("Intro.\n\n- `alpha` — the first.\n- `none` — nothing fits.\n- `beta` — the second.\n- plain bullet\n")

    # Act
    values = pr_state.nature_values(path)

    # Assert
    assert values == ("alpha", "beta")


def test_natures_should_list_every_value_the_block_defines():
    """Test every bulleted value of the block is either a nature or `none`.

    Given:
        The canonical taxonomy block.
    When:
        Its bulleted values are collected.
    Then:
        They should be NATURES followed by `none`, so a value added to the
        text cannot be missed by the parser.
    """
    # Act
    values = re.findall(r"^- `([a-z-]+)` — ", taxonomy_block(), flags=re.MULTILINE)

    # Assert
    assert tuple(values) == (*pr_state.NATURES, pr_state.NATURE_NONE)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("correctness", "correctness"),
        ("`maintainability`", "maintainability"),
        ("Docs-Drift — the skill disagrees", "docs-drift"),
        ("none — the finding is a question, not a problem", "none"),
        ("`none` — no category fits", "none"),
        (None, "unassigned"),
        ("", "unassigned"),
        ("naming", "unassigned"),
        ("— dangling", "unassigned"),
    ],
)
def test_parse_nature_should_read_the_first_word(value, expected):
    """Test a Nature value reads as a taxonomy value, `none` or `unassigned`.

    Given:
        A taxonomy value (bare, backticked or capitalised, with or without a
        trailing reason), `none` with its reason, a missing value, or a word
        outside the taxonomy.
    When:
        parse_nature is called.
    Then:
        It should return the value, `none`, or `unassigned` for anything not
        assigned from the taxonomy.
    """
    # Act
    result = pr_state.parse_nature(value)

    # Assert
    assert result == expected


@pytest.mark.parametrize("value", ["contract", "intent-mismatch", "`contract` — breaks the schema"])
def test_parse_nature_should_read_a_retired_value_as_unassigned(value):
    """Test a value the agreement check retired is not mapped onto a kept one.

    Given:
        `contract` or `intent-mismatch`, values the taxonomy no longer holds,
        bare or with a reason.
    When:
        parse_nature is called.
    Then:
        It should return `unassigned`, not `correctness`: nobody assigned
        the finding a kept value.
    """
    # Act
    result = pr_state.parse_nature(value)

    # Assert
    assert result == pr_state.NATURE_UNASSIGNED


@settings(max_examples=200)
@given(st.text(max_size=40))
def test_parse_nature_should_return_a_known_value_for_any_text(value):
    """Test parse_nature is total over its closed vocabulary.

    Given:
        Any text.
    When:
        parse_nature is called.
    Then:
        It should return a nature, `none` or `unassigned`, never anything else.
    """
    # Act
    result = pr_state.parse_nature(value)

    # Assert
    assert result in (*pr_state.NATURES, "none", "unassigned")


@settings(max_examples=100)
@given(st.sampled_from(KEPT_NATURES), st.sampled_from(["", " — why", "`", " (x)"]))
def test_parse_nature_should_round_trip_every_taxonomy_value(nature, suffix):
    """Test a written taxonomy value always reads back as itself.

    Given:
        Any taxonomy value followed by a reason, a backtick or nothing.
    When:
        parse_nature is called on it.
    Then:
        It should return the value.
    """
    # Act
    result = pr_state.parse_nature(f"{nature}{suffix}")

    # Assert
    assert result == nature


def test_parse_review_document_should_read_a_findings_facets(tmp_path):
    """Test the Subsystem, Nature and Anchor lines are read onto the finding.

    Given:
        A blocking finding with all three facet lines.
    When:
        parse_review_document is called.
    Then:
        It should read the subsystem, the nature, the anchor node and the
        graph commit, and keep the basis.
    """
    # Act
    result = _parse_one(
        tmp_path,
        _review_document(
            blocking=_faceted_finding(
                "**Subsystem:** `skills`",
                "**Nature:** docs-drift",
                "**Anchor:** `function:src/sdlc/server.py:App.run` @ `abc1234`",
            )
        ),
    )

    # Assert
    finding = result.findings[0]
    assert finding.subsystem == "skills"
    assert finding.nature == "docs-drift"
    assert (finding.anchor, finding.anchor_commit) == ("function:src/sdlc/server.py:App.run", "abc1234")
    assert finding.basis == "defect"


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("**Nature:** none — the finding is a question", "none"),
        ("**Nature:** naming", "unassigned"),
        ("", "unassigned"),
    ],
)
def test_parse_review_document_should_keep_none_apart_from_unassigned(tmp_path, line, expected):
    """Test "no category fits" and "not assigned" are distinct values.

    Given:
        A finding whose Nature is `none — <why>`, a word outside the
        taxonomy, or absent.
    When:
        parse_review_document is called.
    Then:
        Its nature should be `none` for the first and `unassigned` for the others.
    """
    # Act
    result = _parse_one(tmp_path, _review_document(blocking=_faceted_finding(line)))

    # Assert
    assert result.findings[0].nature == expected


def test_parse_review_document_should_read_an_unresolved_subsystem(tmp_path):
    """Test an unresolved subsystem reads as `unresolved`, without its reason.

    Given:
        A finding whose Subsystem line is `unresolved (the reference names no file)`.
    When:
        parse_review_document is called.
    Then:
        Its subsystem should be `unresolved`.
    """
    # Act
    result = _parse_one(
        tmp_path,
        _review_document(blocking=_faceted_finding("**Subsystem:** unresolved (the reference names no file)")),
    )

    # Assert
    assert result.findings[0].subsystem == "unresolved"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("unresolved-legacy", "unresolved-legacy"),
        ("`unresolved_cases`", "unresolved_cases"),
        ("unresolvedish", "unresolvedish"),
        ("Unresolved", "unresolved"),
        ("unresolved(no file)", "unresolved"),
        ("unresolved/", "unresolved/"),
        ("Unresolved/", "Unresolved/"),
    ],
)
def test_parse_review_document_should_read_only_the_reserved_word_as_unresolved(tmp_path, value, expected):
    """Test a subsystem name that merely begins with the reserved word reads as written.

    Given:
        A finding whose Subsystem line is a legal name starting with
        `unresolved` (including a top-level directory spelled as the
        reserved word, which resolve_subsystem writes with a trailing slash),
        or the reserved word itself, alone or with a reason.
    When:
        parse_review_document is called.
    Then:
        Only the reserved word (any case, optionally followed by a
        parenthetical) should read as `unresolved`; every other name should
        round-trip unchanged.
    """
    # Act
    result = _parse_one(tmp_path, _review_document(blocking=_faceted_finding(f"**Subsystem:** {value}")))

    # Assert
    assert result.findings[0].subsystem == expected


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (None, {}),
        ("{bad", {}),
        ("[1, 2]", {}),
        ('{"head": "abc", "graph": {"status": "absent"}}', {"head": "abc", "graph": {"status": "absent"}}),
    ],
    ids=["absent", "not-json", "not-an-object", "object"],
)
def test_read_metadata_should_return_the_object_or_empty(tmp_path, content, expected):
    """Test the one tolerant reader of a round's metadata.

    Given:
        A round's metadata path that is missing, not JSON, a JSON array, or
        a JSON object.
    When:
        read_metadata is called on it.
    Then:
        It should return the object, and an empty dict in every other case.
    """
    # Arrange
    path = tmp_path / "review-1.meta.json"
    if content is not None:
        path.write_text(content)

    # Act
    result = pr_state.read_metadata(path)

    # Assert
    assert result == expected


def test_write_metadata_should_round_trip_through_read_metadata(tmp_path):
    """Test a round's metadata reads back as it was written.

    Given:
        A metadata object with a nested graph status, written over an
        existing file.
    When:
        write_metadata is called and read_metadata reads the path.
    Then:
        It should return the object written, and no temporary file should
        be left beside it.
    """
    # Arrange
    path = tmp_path / "review-1.meta.json"
    path.write_text('{"old": true}')
    metadata = {"head": "abc", "round_token": "0123456789abcdef", "graph": {"status": "absent"}}

    # Act
    pr_state.write_metadata(path, metadata)

    # Assert
    assert pr_state.read_metadata(path) == metadata
    assert [p.name for p in tmp_path.iterdir()] == ["review-1.meta.json"]


_JSON_VALUES = st.recursive(
    st.none() | st.booleans() | st.integers() | st.text(max_size=12),
    lambda children: st.lists(children, max_size=3) | st.dictionaries(st.text(max_size=8), children, max_size=3),
    max_leaves=12,
)


@settings(max_examples=60, deadline=None)
@given(metadata=st.dictionaries(st.text(max_size=8), _JSON_VALUES, max_size=6))
def test_write_metadata_should_round_trip_any_json_object(metadata, tmp_path_factory):
    """Test any JSON object written as metadata reads back equal.

    Given:
        Any JSON object of nulls, booleans, integers, strings, lists and
        nested objects.
    When:
        write_metadata writes it and read_metadata reads it back.
    Then:
        The two should be equal.
    """
    # Arrange
    path = tmp_path_factory.mktemp("meta") / "review-1.meta.json"

    # Act
    pr_state.write_metadata(path, metadata)

    # Assert
    assert pr_state.read_metadata(path) == metadata


@pytest.mark.parametrize("line", ["**Anchor:** `function:a.py:f`", "**Anchor:**  @ `abc1234`", "**Anchor:** `n` @ "])
def test_parse_review_document_should_ignore_a_malformed_anchor(tmp_path, line):
    """Test an Anchor line missing its node or its commit records no anchor.

    Given:
        An Anchor line with no commit, no node, or an empty commit.
    When:
        parse_review_document is called.
    Then:
        The finding's anchor and anchor commit should both be None.
    """
    # Act
    result = _parse_one(tmp_path, _review_document(blocking=_faceted_finding(line)))

    # Assert
    assert (result.findings[0].anchor, result.findings[0].anchor_commit) == (None, None)


def test_parse_review_document_should_parse_a_document_without_facets(tmp_path):
    """Test a document written before facets still parses, with the defaults.

    Given:
        A document whose blocking and advisory findings carry no facet lines.
    When:
        parse_review_document is called.
    Then:
        Every finding should have no subsystem, an unassigned nature and no anchor.
    """
    # Act
    result = _parse_one(tmp_path, _review_document(blocking=_BLOCKING_FINDING, advisory=_ADVISORY_FINDING))

    # Assert
    assert [(f.subsystem, f.nature, f.anchor, f.anchor_commit) for f in result.findings] == [
        (None, "unassigned", None, None)
    ] * 2


def test_parse_review_document_should_read_an_advisory_issue_after_facet_lines(tmp_path):
    """Test facet lines between the Reference and an advisory's bare paragraph are skipped.

    Given:
        An advisory finding whose bare issue follows Basis, Subsystem, Nature
        and Anchor lines.
    When:
        parse_review_document is called.
    Then:
        It should capture the paragraph as the issue, without any facet line,
        and read the facets.
    """
    # Arrange
    finding = _ADVISORY_FINDING.replace(
        "**Reference:** `src/sdlc/server.py`\n",
        "**Reference:** `src/sdlc/server.py`\n"
        "**Basis:** judgement — reads poorly\n"
        "**Subsystem:** src\n"
        "**Nature:** style\n"
        "**Anchor:** `file:src/sdlc/server.py` @ `abc1234`\n",
    )

    # Act
    result = _parse_one(tmp_path, _review_document(advisory=finding))

    # Assert
    parsed = result.findings[0]
    assert "readability nit" in parsed.issue
    assert all(label not in parsed.issue for label in ("**Subsystem:**", "**Nature:**", "**Anchor:**"))
    assert (parsed.subsystem, parsed.nature, parsed.anchor) == ("src", "style", "file:src/sdlc/server.py")


def test_render_outline_should_keep_the_facet_lines(tmp_path):
    """Test the outline the implement loop and phase 2 read keeps every facet.

    Given:
        A finding carrying Basis, Origin, Subsystem, Nature and Anchor lines.
    When:
        render_outline is called.
    Then:
        Every one of those lines should survive while the Issue body is elided.
    """
    # Arrange
    lines = (
        "**Origin:** latent",
        "**Subsystem:** server",
        "**Nature:** correctness",
        "**Anchor:** `function:src/sdlc/server.py:run` @ `abc1234`",
    )
    path = tmp_path / "review-1.md"
    path.write_text(_review_document(blocking=_faceted_finding(*lines)))

    # Act
    outline = render_outline(path)

    # Assert
    assert all(line in outline for line in ("**Basis:** defect — `x`", *lines))
    assert "**Issue:**" not in outline


def test_render_outline_should_round_trip_the_facets(tmp_path):
    """Test parsing the outline yields the same facets as parsing the document.

    Given:
        A document whose finding carries all three facets.
    When:
        The outline is rendered and parsed.
    Then:
        Its finding should carry the same subsystem, nature and anchor.
    """
    # Arrange
    path = tmp_path / "review-1.md"
    path.write_text(
        _review_document(
            blocking=_faceted_finding(
                "**Subsystem:** server", "**Nature:** maintainability", "**Anchor:** `file:a.py` @ `abc1234`"
            )
        )
    )
    outline_path = tmp_path / "review-2.md"
    outline_path.write_text(render_outline(path))

    # Act
    original = parse_review_document(path, issue_number=42, iteration=1).findings[0]
    echoed = parse_review_document(outline_path, issue_number=42, iteration=2).findings[0]

    # Assert
    assert (echoed.subsystem, echoed.nature, echoed.anchor, echoed.anchor_commit) == (
        original.subsystem,
        original.nature,
        original.anchor,
        original.anchor_commit,
    )


# ---------------------------------------------------------------------------
# The stated residue relation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value, expected",
    [
        (None, ()),
        ("", ()),
        ("B1", ("B1",)),
        ("`A4`, B1 and A4", ("A4", "B1")),
        ("B1 (the closed one), I12", ("B1", "I12")),
        ("none", ()),
        ("AB1, B1x", ()),
    ],
)
def test_parse_residue_of_should_return_the_ids_in_order_once_each(value, expected):
    """Test a Residue value yields the finding ids it names.

    Given:
        A Residue value with no id, one id, repeated or backticked ids, a
        parenthetical, or tokens that only contain an id.
    When:
        parse_residue_of is called.
    Then:
        It should return the whole-word ids in order, once each.
    """
    # Act & assert
    assert pr_state.parse_residue_of(value) == expected


@settings(max_examples=200, deadline=None)
@given(
    ids=st.lists(st.from_regex(r"[BAI][1-9][0-9]{0,2}", fullmatch=True), max_size=6),
    separator=st.sampled_from([", ", " and ", "; ", " "]),
)
def test_parse_residue_of_should_round_trip_any_id_list(ids, separator):
    """Test the ids a consolidator writes are the ids the parser reads.

    Given:
        Any list of finding ids, possibly repeated, joined by any separator.
    When:
        parse_residue_of is called on the joined text.
    Then:
        It should return the distinct ids in first-seen order.
    """
    # Act
    parsed = pr_state.parse_residue_of(separator.join(ids))

    # Assert
    assert parsed == tuple(dict.fromkeys(ids))


def test_parse_review_document_should_read_the_residue_line_apart_from_the_issue(tmp_path):
    """Test a Residue line is a field, not part of the finding's text.

    Given:
        A finding with a Residue line after its facets.
    When:
        The document is parsed.
    Then:
        The finding should carry the ids, and its issue should not hold the
        line.
    """
    # Act
    result = _parse_one(tmp_path, _review_document(blocking=_faceted_finding("**Nature:** correctness", "**Residue of:** A1, B3")))

    # Assert
    (finding,) = result.findings
    assert finding.residue_of == ("A1", "B3")
    assert "Residue" not in finding.issue


def test_parse_review_document_should_read_the_residue_line_before_a_bare_advisory_paragraph(tmp_path):
    """Test a Residue line precedes an advisory's paragraph rather than ending it.

    Given:
        An advisory finding whose bare paragraph follows a Residue line.
    When:
        The document is parsed.
    Then:
        The finding should carry the residue and the paragraph as its issue.
    """
    # Arrange
    advisory = (
        "### A2 — Left behind — aie (1/3)\n"
        "**Reference:** `src/sdlc/server.py:70`\n"
        "**Residue of:** B1\n\n"
        "The rename left a stale alias.\n\n"
        "**Remediation:**\n- [x] Drop it.\n"
    )

    # Act
    result = _parse_one(tmp_path, _review_document(advisory=advisory))

    # Assert
    (finding,) = result.findings
    assert finding.residue_of == ("B1",)
    assert finding.issue.strip() == "The rename left a stale alias."


def test_render_finding_should_render_one_finding_as_the_findings_tool_does(tmp_path):
    """Test the overview's body is the findings tool's rendering of the finding.

    Given:
        A parsed finding with a Residue line.
    When:
        render_finding is called.
    Then:
        It should equal that finding's block in the document's full
        rendering, residue line included.
    """
    # Arrange
    result = _parse_one(tmp_path, _review_document(blocking=_faceted_finding("**Residue of:** A1")))
    (finding,) = result.findings

    # Act
    rendered = "\n".join(pr_state.render_finding(1, finding))

    # Assert
    assert "     Residue of: A1" in rendered
    assert rendered in result.format()


def test_format_should_render_no_residue_line_for_a_finding_without_one(tmp_path):
    """Test the Residue line is rendered only when the finding states one.

    Given:
        A finding with no Residue line.
    When:
        It is rendered.
    Then:
        No Residue line should appear.
    """
    # Arrange
    result = _parse_one(tmp_path, _review_document(blocking=_faceted_finding("**Nature:** correctness")))

    # Act & assert
    assert "Residue of" not in result.format()
