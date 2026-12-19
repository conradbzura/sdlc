"""The findings overview and its overlay over real git repositories.

A remediation's diff is `git show` of a real commit, and the nodes a
commit changed are read from its real diff, so these tests commit into a
temporary repository. The tool runs from that repository as the server's
working directory.
"""

from __future__ import annotations

import getpass
import json
import os
import socket

import pytest

from overview_helpers import commit, document, finding, git, graph, init_repo, write_chain
from sdlc import facets, ledger, overlay, overview, pr_state
from sdlc.server import sdlc_review_overview
from skill_text import GIT_ENV

pytestmark = pytest.mark.integration

_APP_1 = "def run():\n    return helper()\n\n\ndef helper():\n    return 1\n"
_APP_2 = "def run():\n    return helper()\n\n\ndef helper():\n    return 2\n"


@pytest.fixture(autouse=True)
def machine(mocker):
    """A fixed git identity, user name and hostname."""
    mocker.patch.dict(os.environ, GIT_ENV)
    mocker.patch.object(getpass, "getuser", return_value="tester")
    mocker.patch.object(socket, "gethostname", return_value="tester-mbp.local")


@pytest.fixture
def repo(tmp_path):
    """A repository whose second commit remediates B1, holding review 1's two rounds of issue 40.

    Round 1 was reviewed at the first commit and round 2 at the second,
    ``fixup! feat: app`` with a ``Remediates: B1`` trailer.
    """
    top = init_repo(tmp_path / "repo")
    first = commit(top, {"src/app.py": _APP_1}, "feat: app")
    second = commit(top, {"src/app.py": _APP_2}, "fixup! feat: app\n\nRemediates: B1")
    directory = top / ".sdlc/reviews/issue-#40"
    write_chain(
        directory,
        1,
        [
            document([finding("B1", "Wrong value", "`src/app.py:6`"), finding("A1", "Naming", "`src/app.py:1`")]),
            document(
                [finding("A1", "Naming", "`src/app.py:1`")],
                closed=["- `B1` — Wrong value (`src/app.py:6`) — closed: fixed, quoting `return 2`"],
            ),
        ],
        heads=[first, second],
    )
    return top


def _heads(top):
    return [json.loads((top / f".sdlc/reviews/issue-#40/review-1/{n}").read_text())["head"] for n in ("round-1.meta.json", "round-2.meta.json")]


def _write_graph(top, head, extra=()):
    nodes = [
        {"id": "file:src/app.py", "type": "file", "filePath": "src/app.py"},
        {"id": "function:src/app.py:run", "type": "function", "filePath": "src/app.py", "lineRange": [1, 2]},
        {"id": "function:src/app.py:helper", "type": "function", "filePath": "src/app.py", "lineRange": [5, 6]},
        *extra,
    ]
    layers = [{"id": "layer:core", "nodeIds": ["file:src/app.py"]}]
    path = top / facets.GRAPH_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(graph(head, nodes, layers=layers)))


def _graph_at(top, head, nodes):
    """Write a graph of ``nodes`` current at ``head`` and return it as loaded."""
    path = top / facets.GRAPH_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(graph(head, nodes)))
    return facets.load_graph(top, head)


# ---------------------------------------------------------------------------
# details: the remediation diffs
# ---------------------------------------------------------------------------


def test_details_should_embed_the_remediation_commits_diff_without_its_author(repo):
    """Test a remediated finding clicks through to its fix.

    Given:
        A derived chain whose round 2 lists the `Remediates: B1` commit read
        from git.
    When:
        details is called.
    Then:
        B1's payload should carry that commit's diff, and no author name or
        email.
    """
    # Arrange
    chain = overview.load(repo / ".sdlc/reviews/issue-#40", 40, 1, repo)

    # Act
    payload = overview.details(chain, repo, 40, 1)

    # Assert
    (sha,) = payload["findings"]["B1"]["shas"]
    entry = payload["diffs"][sha]
    assert sha == _heads(repo)[1] and entry["subject"] == "fixup! feat: app"
    assert "-    return 1\n+    return 2" in entry["diff"]
    assert "test@example.com" not in entry["diff"] and "Test" not in entry["diff"]


def test_details_should_fall_back_to_the_commit_the_autosquash_folded_it_into(repo):
    """Test a remediation commit rewritten away still shows its fix.

    Given:
        A chain whose round lists a remediation commit git no longer has,
        and whose recorded section maps that commit to the commit the
        finalize autosquash folded it into.
    When:
        details is called.
    Then:
        B1's diff should be the folded commit's, saying so.
    """
    # Arrange
    chain = overview.load(repo / ".sdlc/reviews/issue-#40", 40, 1, repo)
    gone, folded = "f" * 40, _heads(repo)[1]
    chain["rounds"][1]["remediation_commits"] = [{"sha": gone, "subject": "fixup! feat: app", "findings": ["B1"]}]
    chain["recorded"] = {"commits": [{"sha": gone, "subject": "fixup! feat: app", "findings": ["B1"], "round": 1, "final": folded}]}

    # Act
    payload = overview.details(chain, repo, 40, 1)

    # Assert
    assert payload["findings"]["B1"]["shas"] == [gone]
    entry = payload["diffs"][gone]
    assert entry["diff"].startswith(f"(folded into {folded[:7]} by the finalize autosquash)\n{folded}")


def test_details_should_cut_a_diff_past_the_limit(repo):
    """Test an oversized remediation diff is bounded.

    Given:
        A remediation commit whose diff is longer than `DIFF_LIMIT`.
    When:
        details is called.
    Then:
        The embedded diff should stop at the limit and say so.
    """
    # Arrange
    big = commit(repo, {"src/big.txt": "x" * (overview.DIFF_LIMIT + 100) + "\n"}, "fixup! feat: app\n\nRemediates: A1")
    chain = overview.load(repo / ".sdlc/reviews/issue-#40", 40, 1, repo)
    chain["rounds"][1]["remediation_commits"].append({"sha": big, "subject": "fixup! feat: app", "findings": ["A1"]})

    # Act
    payload = overview.details(chain, repo, 40, 1)

    # Assert
    diff = payload["diffs"][payload["findings"]["A1"]["shas"][0]]["diff"]
    assert diff.endswith(f"\n… cut at {overview.DIFF_LIMIT:,} characters")
    assert len(diff) == overview.DIFF_LIMIT + len(f"\n… cut at {overview.DIFF_LIMIT:,} characters")


# ---------------------------------------------------------------------------
# The overlay over a real diff
# ---------------------------------------------------------------------------


def test_changed_nodes_should_land_each_changed_line_on_its_innermost_node(repo):
    """Test a commit's changed nodes are read from its own diff.

    Given:
        The remediation commit, which changes line 6 inside `helper`.
    When:
        changed_nodes is called on a graph with `run` and `helper`.
    Then:
        It should return `helper` only.
    """
    # Arrange
    _write_graph(repo, _heads(repo)[1])
    loaded = facets.load_graph(repo, _heads(repo)[1])

    # Act & assert
    assert overlay.changed_nodes(repo, loaded, _heads(repo)[1], _heads(repo)[1]) == ["function:src/app.py:helper"]


def test_changed_nodes_should_anchor_each_changed_line_as_anchor_for_does(repo):
    """Test a changed line lands on the node a finding's reference at that line anchors to.

    Given:
        A graph with nested ranges: a `module` block over lines 1-6 holding
        `helper` over 5-6, and the remediation commit changing line 6.
    When:
        changed_nodes is called.
    Then:
        It should return the node `facets.anchor_for` gives `src/app.py:6`,
        the innermost `helper`.
    """
    # Arrange
    block = {"id": "block:src/app.py:module", "type": "block", "filePath": "src/app.py", "lineRange": [1, 6]}
    _write_graph(repo, _heads(repo)[1], extra=[block])
    loaded = facets.load_graph(repo, _heads(repo)[1])

    # Act
    changed = overlay.changed_nodes(repo, loaded, _heads(repo)[1], _heads(repo)[1])

    # Assert
    assert changed == [facets.anchor_for("src/app.py:6", loaded)] == ["function:src/app.py:helper"]


def test_changed_nodes_should_carry_a_line_a_later_commit_moved_to_where_it_stands_at_the_head(repo):
    """Test a commit's change is anchored where it stands on the head graph, not at its old line.

    Given:
        The remediation commit changing line 6 (`helper`), then a later
        commit inserting four lines at the top of the file, so `helper`
        stands at lines 9-10 at the head, and a graph current at the head
        whose `run` now spans lines 5-6.
    When:
        changed_nodes is called for the remediation commit.
    Then:
        It should return `helper`, the node holding its change at the head,
        not `run`, which now covers line 6.
    """
    # Arrange
    remediation = _heads(repo)[1]
    head = commit(repo, {"src/app.py": "import os\nimport sys\n\n\n" + _APP_2}, "feat: imports")
    nodes = [
        {"id": "file:src/app.py", "type": "file", "filePath": "src/app.py"},
        {"id": "function:src/app.py:run", "type": "function", "filePath": "src/app.py", "lineRange": [5, 6]},
        {"id": "function:src/app.py:helper", "type": "function", "filePath": "src/app.py", "lineRange": [9, 10]},
    ]
    loaded = _graph_at(repo, head, nodes)

    # Act
    changed = overlay.changed_nodes(repo, loaded, remediation, head)

    # Assert
    assert changed == ["function:src/app.py:helper"]


def test_changed_nodes_should_drop_a_line_a_later_commit_changed_and_follow_a_rename(repo):
    """Test a change a later commit replaced names no node, and a renamed file is followed.

    Given:
        The remediation commit changing line 6 of `src/app.py`, then a
        later commit renaming the file to `src/main.py`, and one rewriting
        its line 6.
    When:
        changed_nodes is called for the remediation commit, first against
        the rename's head and then against the rewrite's.
    Then:
        Against the rename it should return `helper` in `src/main.py`;
        against the rewrite, no node, since that code no longer stands.
    """
    # Arrange
    remediation = _heads(repo)[1]
    git(repo, "mv", "src/app.py", "src/main.py")
    git(repo, "commit", "-q", "-m", "refactor: rename")
    renamed = git(repo, "rev-parse", "HEAD")
    rewritten = commit(repo, {"src/main.py": _APP_2.replace("return 2", "return 3")}, "fix: three")
    nodes = [
        {"id": "file:src/main.py", "type": "file", "filePath": "src/main.py"},
        {"id": "function:src/main.py:helper", "type": "function", "filePath": "src/main.py", "lineRange": [5, 6]},
    ]
    at_rename = _graph_at(repo, renamed, nodes)
    at_rewrite = _graph_at(repo, rewritten, nodes)

    # Act
    after_rename = overlay.changed_nodes(repo, at_rename, remediation, renamed)
    after_rewrite = overlay.changed_nodes(repo, at_rewrite, remediation, rewritten)

    # Assert
    assert after_rename == ["function:src/main.py:helper"]
    assert after_rewrite == []


def test_remediates_should_pair_each_remediation_commit_with_the_nodes_it_changed(repo):
    """Test the overlay's `remediates` names what each fix touched.

    Given:
        The derived chain, whose round 2 lists the `Remediates: B1` commit,
        and a graph current at round 2's head.
    When:
        remediates is called.
    Then:
        It should pair that commit with B1 and the `helper` node.
    """
    # Arrange
    _write_graph(repo, _heads(repo)[1])
    loaded = facets.load_graph(repo, _heads(repo)[1])
    chain = overview.load(repo / ".sdlc/reviews/issue-#40", 40, 1, repo)

    # Act
    pairs = overlay.remediates(chain, loaded, repo, _heads(repo)[1])

    # Assert
    assert pairs == [{"commit": _heads(repo)[1], "findings": ["B1"], "nodes": ["function:src/app.py:helper"], "round": 2}]


def test_remediates_should_read_the_nodes_of_the_commit_the_autosquash_folded_it_into(repo):
    """Test a remediation commit rewritten away still names the nodes its fix changed.

    Given:
        A chain whose round lists a remediation commit git no longer has,
        and whose recorded section maps it to the commit the finalize
        autosquash folded it into.
    When:
        remediates is called on a current graph.
    Then:
        The pair should carry the folded commit's changed nodes and name
        the folded commit as `read_from`.
    """
    # Arrange
    _write_graph(repo, _heads(repo)[1])
    loaded = facets.load_graph(repo, _heads(repo)[1])
    chain = overview.load(repo / ".sdlc/reviews/issue-#40", 40, 1, repo)
    gone, folded = "f" * 40, _heads(repo)[1]
    chain["rounds"][1]["remediation_commits"] = [{"sha": gone, "subject": "fixup! feat: app", "findings": ["B1"]}]
    chain["recorded"] = {"commits": [{"sha": gone, "subject": "fixup! feat: app", "findings": ["B1"], "round": 1, "final": folded}]}

    # Act
    pairs = overlay.remediates(chain, loaded, repo, _heads(repo)[1])

    # Assert
    assert pairs == [
        {"commit": gone, "findings": ["B1"], "nodes": ["function:src/app.py:helper"], "round": 2, "read_from": folded}
    ]


def test_write_should_write_the_overlay_only_beside_a_current_graph(repo):
    """Test the overlay is written when the graph is current at the latest round's head.

    Given:
        The two-round review and a graph current at round 2's head.
    When:
        write is called.
    Then:
        It should write the page and `review-1/findings-overlay.json`, with no
        note, the layer view in the page, and the overlay's ledger `null`
        for a derived chain.
    """
    # Arrange
    _write_graph(repo, _heads(repo)[1])
    directory = repo / ".sdlc/reviews/issue-#40"

    # Act
    written, _, note, _ = overview.write(directory, issue_number=40, review=1, top=repo)

    # Assert
    assert written == [directory / "review-1/overview.html", directory / "review-1/findings-overlay.json"]
    assert note == ""
    built = json.loads(written[1].read_text())
    assert built["ledger"] is None and built["graphCommit"] == _heads(repo)[1]
    assert built["nodes"] == {"function:src/app.py:run": [{"id": "A1", "tier": "advisory", "nature": "unassigned"}]}
    assert str(repo) not in written[1].read_text()
    assert "knowledge-graph layer" in written[0].read_text()


def test_write_should_write_no_overlay_beside_a_stale_graph(repo):
    """Test a graph at another commit writes no overlay and says why.

    Given:
        A graph current at round 1's head, not round 2's.
    When:
        write is called.
    Then:
        It should write only the page and note that the graph is stale.
    """
    # Arrange
    _write_graph(repo, _heads(repo)[0])
    directory = repo / ".sdlc/reviews/issue-#40"

    # Act
    written, _, note, _ = overview.write(directory, issue_number=40, review=1, top=repo)

    # Assert
    assert written == [directory / "review-1/overview.html"]
    assert note.startswith("no overlay: the knowledge graph is stale")


def test_write_should_remove_the_overlay_of_an_earlier_render_beside_a_stale_graph(repo):
    """Test an overlay from an earlier render does not survive one whose graph is not current.

    Given:
        A render beside a graph current at round 2's head, then the graph
        moved to round 1's head.
    When:
        write is called again.
    Then:
        No overlay file should remain, and the note should say it was
        removed.
    """
    # Arrange
    directory = repo / ".sdlc/reviews/issue-#40"
    _write_graph(repo, _heads(repo)[1])
    overview.write(directory, issue_number=40, review=1, top=repo)
    _write_graph(repo, _heads(repo)[0])

    # Act
    written, _, note, _ = overview.write(directory, issue_number=40, review=1, top=repo)

    # Assert
    assert written == [directory / "review-1/overview.html"]
    assert not (directory / "review-1/findings-overlay.json").exists()
    assert note.endswith("; removed the overlay of an earlier render")


def test_write_should_name_the_ledger_in_the_overlay_of_a_recorded_chain(repo):
    """Test an overlay drawn from an iterate ledger names it.

    Given:
        A ledger on disk for the review, and a current graph.
    When:
        write is called.
    Then:
        The overlay's `ledger` should be the ledger's repo-relative path.
    """
    # Arrange
    _write_graph(repo, _heads(repo)[1])
    directory = repo / ".sdlc/reviews/issue-#40"
    ledger.write(ledger.ledger_file(directory, 1), overview.derive(directory, 40, 1, repo))

    # Act
    written, _, _, _ = overview.write(directory, issue_number=40, review=1, top=repo)

    # Assert
    assert json.loads(written[1].read_text())["ledger"] == ".sdlc/reviews/issue-#40/review-1/iterate.json"


# ---------------------------------------------------------------------------
# sdlc_review_overview
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sdlc_review_overview_should_render_a_prs_review_from_the_repository(repo, mocker, monkeypatch):
    """Test the tool renders the closing issue's latest review and replies with paths and rounds.

    Given:
        The server running in the repository, PR 12 closing issue 40, and
        review 1's two rounds.
    When:
        sdlc_review_overview(pr_number=12) is called.
    Then:
        It should write `review-1/overview.html`, reply with its repo-relative
        path, the graph's absence and one line per round, and leave the
        round documents unchanged.
    """
    # Arrange
    monkeypatch.chdir(repo)
    mocker.patch.object(pr_state, "closing_issue", lambda pr_number: 40)
    directory = repo / ".sdlc/reviews/issue-#40"
    before = {p.name: p.read_bytes() for p in directory.glob("review-1/round-*")}

    # Act
    reply = await sdlc_review_overview(pr_number=12)

    # Assert
    assert reply.splitlines() == [
        "Overview: .sdlc/reviews/issue-#40/review-1/overview.html",
        "Overlay: no overlay: the knowledge graph is absent (no .understand-anything/knowledge-graph.json)",
        "Rounds:",
        "- round 1: 2 open (1 blocking, 1 advisory), baseline, 0 closed, 0 rejected, 0 carried",
        "- round 2: 1 open (1 advisory), 0 new, 1 closed, 0 rejected, 1 carried",
    ]
    assert {p.name: p.read_bytes() for p in directory.glob("review-1/round-*")} == before


@pytest.mark.asyncio
async def test_sdlc_review_overview_should_reply_with_the_overlay_beside_a_current_graph(repo, mocker, monkeypatch):
    """Test the reply names the overlay when one was written.

    Given:
        The server in the repository and a graph current at round 2's head.
    When:
        sdlc_review_overview(pr_number=12) is called.
    Then:
        Its second line should be the overlay's repo-relative path.
    """
    # Arrange
    monkeypatch.chdir(repo)
    mocker.patch.object(pr_state, "closing_issue", lambda pr_number: 40)
    _write_graph(repo, _heads(repo)[1])

    # Act
    reply = await sdlc_review_overview(pr_number=12)

    # Assert
    assert reply.splitlines()[1] == "Overlay: .sdlc/reviews/issue-#40/review-1/findings-overlay.json"
