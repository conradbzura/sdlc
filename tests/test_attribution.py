"""Tests for sdlc.attribution — the pure parsers, the bisection and the stop conditions.

The functions that read a git repository or run an artifact (`attribute`,
`churn`, `blame_commit`, `deleting_commits`, `materialize`, `run_artifact`)
are exercised against real repositories in
`tests/integration/test_attribution.py`; everything here is pure.
"""

from __future__ import annotations

import json

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from sdlc import attribution
from sdlc.attribution import Origin

# ---------------------------------------------------------------------------
# Origins
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("baseline", Origin("baseline")),
        ("`latent`", Origin("latent")),
        (
            "regression of B3@2 (abc1234)",
            Origin("regression", of=("B3",), round=2, commit="abc1234"),
        ),
        (
            "regression of `B3`, A7@4 (`abcdef0123`)",
            Origin("regression", of=("B3", "A7"), round=4, commit="abcdef0123"),
        ),
        ("regression of B1@1", Origin("regression", of=("B1",), round=1)),
        ("undetermined (dirty tree)", Origin("undetermined", reason="dirty tree")),
        ("undetermined", Origin("undetermined")),
        (None, Origin("unrecorded")),
        ("", Origin("unrecorded")),
        ("guess", Origin("unrecorded", reason="guess")),
        ("latently wrong", Origin("unrecorded", reason="latently wrong")),
        ("baselines", Origin("unrecorded", reason="baselines")),
        ("baseline — round 1", Origin("baseline")),
        ('latent — held at abc1234: "return x + 1"', Origin("latent")),
        (
            'regression of B3@2 (abc1234) — absent at def5678: "return x"',
            Origin("regression", of=("B3",), round=2, commit="abc1234"),
        ),
    ],
)
def test_parse_origin_should_read_every_kind(text, expected):
    """Test each origin value reads into its kind and parts.

    Given:
        An `**Origin:**` value of each kind, or none, or an unknown word.
    When:
        parse_origin is called.
    Then:
        It should return the kind with the regression's ids, round and
        commit or the undetermined reason, and `unrecorded` otherwise,
        including for a word that merely begins with an origin's name.
    """
    # Act
    origin = attribution.parse_origin(text)

    # Assert
    assert origin == expected


@settings(max_examples=100)
@given(
    ids=st.lists(st.from_regex(r"[BAI][1-9][0-9]?", fullmatch=True), min_size=1, max_size=4, unique=True),
    round=st.integers(min_value=1, max_value=50),
    sha=st.from_regex(r"[0-9a-f]{40}", fullmatch=True),
)
def test_format_regression_should_round_trip_through_parse_origin(ids, round, sha):
    """Test a formatted regression reads back to the same ids, round and commit.

    Given:
        Any finding ids, round and full commit sha.
    When:
        format_regression's value is read by parse_origin.
    Then:
        It should name the same ids and round, and the sha's first seven characters.
    """
    # Act
    origin = attribution.parse_origin(attribution.format_regression(ids, round, sha))

    # Assert
    assert origin == Origin("regression", of=tuple(ids), round=round, commit=sha[:7])


@pytest.mark.parametrize(
    ("reference", "expected"),
    [
        ("`src/sdlc/server.py:64`", ("src/sdlc/server.py", 64)),
        ("src/app.py:10-14", ("src/app.py", 10)),
        ("`src/app.py`", ("src/app.py", None)),
        ("README.md — file-level", ("README.md", None)),
        ("issue acceptance criterion #2", (None, None)),
        ("(cross-cutting — no single line)", (None, None)),
        ("", (None, None)),
        ("`src/a.py:12`, `src/b.py:5`", ("src/a.py", 12)),
        ("src/a.py:12, 14", ("src/a.py", 12)),
        ("src/a.py:12; src/b.py:5", ("src/a.py", 12)),
        ("`src/sdlc/attribution.py:subsystem`", ("src/sdlc/attribution.py", None)),
        ("tests/t.py::test_x", ("tests/t.py", None)),
        ("`tests/t.py::TestA::test_b[1-2]`", ("tests/t.py", None)),
        ("`src/a.py:10:5`", ("src/a.py", 10)),
    ],
)
def test_parse_reference_should_read_the_path_and_line(reference, expected):
    """Test a reference yields its file and line when it names them.

    Given:
        A line, range, line-and-column, file-level, issue-level,
        cross-cutting, several-location, file-and-symbol or pytest node id
        reference.
    When:
        parse_reference is called.
    Then:
        It should return the path and the line (a range's start, the first
        of several locations), or None for what the reference does not name
        (a symbol or a node id names no line).
    """
    # Act
    result = attribution.parse_reference(reference)

    # Assert
    assert result == expected


@pytest.mark.parametrize(
    ("reference", "expected"),
    [
        ("`src/sdlc/server.py:64`", "src/sdlc"),
        ("README.md", "."),
        ("issue acceptance criterion #1", ""),
    ],
)
def test_subsystem_should_be_the_reference_files_directory(reference, expected):
    """Test the stand-in subsystem is the reference file's parent directory.

    Given:
        A reference in a package, at the top, and an issue-level one.
    When:
        subsystem is called.
    Then:
        It should return the parent directory, and "" without a file.
    """
    # Act
    result = attribution.subsystem(reference)

    # Assert
    assert result == expected


def test_remediates_should_collect_every_trailer_once():
    """Test the finding ids come from every Remediates: trailer, deduplicated.

    Given:
        A message with two Remediates: trailers, a comma list and backticks,
        naming one id twice.
    When:
        remediates is called.
    Then:
        It should return each id once, in order.
    """
    # Arrange
    message = "fixup! feat: x\n\nPin: B1 — files: a\nRemediates: `B1`, A2\nRemediates: B3, B1\n"

    # Act
    ids = attribution.remediates(message)

    # Assert
    assert ids == ["B1", "A2", "B3"]


@pytest.mark.parametrize(
    ("message", "expected"),
    [("fixup! feat\n\nRemediates: B1\n", "fixup! feat"), ("", "")],
)
def test_subject_should_return_a_messages_first_line(message, expected):
    """Test a commit's subject is read from its message without a git call.

    Given:
        A full commit message, and an empty one.
    When:
        subject is called.
    Then:
        It should return the first line, or an empty string.
    """
    # Act & assert
    assert attribution.subject(message) == expected


def test_remediates_should_return_nothing_without_a_trailer():
    """Test a commit with no trailer remediates nothing.

    Given:
        A plain commit message.
    When:
        remediates is called.
    Then:
        It should return an empty list.
    """
    # Act & assert
    assert attribution.remediates("feat: Add a thing\n\nBody.\n") == []


def test_reverts_should_read_the_loops_revert():
    """Test a revert the loop made yields the reverted sha and its trailer.

    Given:
        A message with `This reverts commit <sha>.` and a Reverts: trailer.
    When:
        reverts is called.
    Then:
        It should return the sha and the trailer's value.
    """
    # Arrange
    sha = "a" * 40
    message = f'Revert "x"\n\nThis reverts commit {sha}.\n\nReverts: B1 — regression B4 (balloon)\n'

    # Act
    record = attribution.reverts(message)

    # Assert
    assert record == {"commit": sha, "value": "B1 — regression B4 (balloon)"}


def test_reverts_should_ignore_a_revert_without_the_trailer():
    """Test a plain git revert is not one of the loop's.

    Given:
        A `git revert` message with no Reverts: trailer.
    When:
        reverts is called.
    Then:
        It should return None.
    """
    # Act & assert
    assert attribution.reverts(f'Revert "x"\n\nThis reverts commit {"b" * 40}.\n') is None


def test_round_head_should_read_the_metadata_beside_the_document(tmp_path):
    """Test a round's head comes from the metadata file named after it.

    Given:
        review-1.2.md and review-1.2.meta.json recording a head.
    When:
        round_head is called with the document's path.
    Then:
        It should return the head.
    """
    # Arrange
    (tmp_path / "review-1.2.meta.json").write_text(json.dumps({"head": "c" * 40}))

    # Act
    head = attribution.round_head(tmp_path / "review-1.2.md")

    # Assert
    assert head == "c" * 40


@pytest.mark.parametrize("content", [None, "not json", "[]", '{"head": ""}', '{"head": 3}'])
def test_round_head_should_return_none_without_a_recorded_head(tmp_path, content):
    """Test a missing, malformed or empty head reads as none.

    Given:
        No metadata, unparseable metadata, or metadata without a usable head.
    When:
        round_head is called.
    Then:
        It should return None.
    """
    # Arrange
    if content is not None:
        (tmp_path / "review-1.meta.json").write_text(content)

    # Act & assert
    assert attribution.round_head(str(tmp_path / "review-1.md")) is None


_DIFF_LINE = st.one_of(
    st.text(st.characters(min_codepoint=32, max_codepoint=126), max_size=12),
    st.sampled_from(["+++ x", "--- y", "++ b/z.py", "-- a/z.py", "@@ -1 +1 @@", "diff --git a/q b/q"]),
)


@pytest.mark.parametrize(
    ("diff", "expected"),
    [
        pytest.param(
            "diff --git a/old.py b/new.py\nsimilarity index 100%\nrename from old.py\nrename to new.py\n",
            [("old.py", "new.py", [])],
            id="pure rename",
        ),
        pytest.param(
            "diff --git a/gone.py b/gone.py\ndeleted file mode 100644\n--- a/gone.py\n+++ /dev/null\n"
            "@@ -1,2 +0,0 @@\n-a\n-b\n",
            [("gone.py", None, [(1, 2, 0, 0)])],
            id="deleted file",
        ),
        pytest.param(
            "diff --git a/new.py b/new.py\nnew file mode 100644\n--- /dev/null\n+++ b/new.py\n@@ -0,0 +1 @@\n+a\n",
            [(None, "new.py", [(0, 0, 1, 1)])],
            id="new file",
        ),
        pytest.param(
            "diff --git a/my file.py b/my file.py\n--- a/my file.py\t\n+++ b/my file.py\t\n"
            "@@ -2 +2,2 @@\n-old\n+new\n+more\n@@ -9,0 +11 @@ def f():\n+tail\n",
            [("my file.py", "my file.py", [(2, 1, 2, 2), (9, 0, 11, 1)])],
            id="path with a space",
        ),
        pytest.param(
            "diff --git a/a.py b/b.py\nsimilarity index 80%\nrename from a.py\nrename to b.py\n"
            "--- a/a.py\n+++ b/b.py\n@@ -3 +3 @@\n-x\n+y\n",
            [("a.py", "b.py", [(3, 1, 3, 1)])],
            id="rename with an edit",
        ),
    ],
)
def test_diff_files_should_yield_each_files_paths_and_hunk_ranges(diff, expected):
    """Test the per-file walker reads both paths and every hunk's ranges.

    Given:
        A -U0 diff of a pure rename, a deleted file, a new file, a path
        holding a space (its header ending in a tab) or a rename with an edit.
    When:
        diff_files is called.
    Then:
        It should yield the old and new paths (``None`` for /dev/null,
        following ``rename from`` / ``rename to``) and each hunk's old start
        and count and new start and count, an omitted count read as 1.
    """
    # Act
    files = list(attribution.diff_files(diff))

    # Assert
    assert [
        (f.old, f.new, [(h.old_start, h.old_count, h.new_start, h.new_count) for h in f.hunks]) for f in files
    ] == expected


def test_diff_files_should_keep_each_hunks_body_lines_and_not_read_a_removed_dash_line_as_a_header():
    """Test a hunk keeps its body lines, a removed ``--`` line among them.

    Given:
        A -U0 diff whose one hunk removes a line that begins ``--``.
    When:
        diff_files is called.
    Then:
        The hunk should hold the removed and added lines with their signs,
        and the file's paths should be its header's.
    """
    # Arrange
    diff = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n--- not a header\n+new\n"

    # Act
    (file,) = attribution.diff_files(diff)

    # Assert
    assert (file.old, file.new) == ("a.py", "a.py")
    assert file.hunks[0].lines == ["--- not a header", "+new"]


def test_diff_hunks_should_number_each_line_on_the_new_side_across_hunks():
    """Test the walker yields every changed line with its new-side line number.

    Given:
        A -U0 diff of a file whose name has a space (its header path ending
        in a tab), with two hunks, and a second file with one.
    When:
        diff_hunks is called.
    Then:
        It should yield each line's path, sign, new-side line number and
        text in order, numbering added lines from each hunk's start and a
        removed line at the position it was removed from.
    """
    # Arrange
    diff = (
        "diff --git a/my file.py b/my file.py\n--- a/my file.py\t\n+++ b/my file.py\t\n"
        "@@ -2 +2,2 @@\n-old\n+new\n+more\n"
        "@@ -9,0 +11 @@ def f():\n+tail\n"
        "diff --git a/b.py b/b.py\n--- a/b.py\n+++ b/b.py\n@@ -4,2 +3,0 @@\n-x\n-y\n"
    )

    # Act
    lines = list(attribution.diff_hunks(diff))

    # Assert
    assert lines == [
        ("my file.py", "-", 2, "old"),
        ("my file.py", "+", 2, "new"),
        ("my file.py", "+", 3, "more"),
        ("my file.py", "+", 11, "tail"),
        ("b.py", "-", 3, "x"),
        ("b.py", "-", 3, "y"),
    ]


@settings(max_examples=60, deadline=None)
@given(
    st.dictionaries(
        st.from_regex(r"[a-z]{1,6}(/[a-z]{1,6})?\.py", fullmatch=True),
        st.tuples(
            st.integers(1, 500),
            st.lists(_DIFF_LINE, max_size=5),
            st.lists(_DIFF_LINE, max_size=5),
        ).filter(lambda hunk: hunk[1] or hunk[2]),
        max_size=4,
    )
)
def test_diff_hunks_should_agree_with_diff_lines_and_number_added_lines_consecutively_for_any_diff(changes):
    """Test the walker's lines group into diff_lines' result and its added lines count up from the hunk's start.

    Given:
        Any set of files, each with one hunk starting at any new-side line
        and holding added and removed lines, some of which look like diff
        headers, rendered as a git -U0 unified diff.
    When:
        diff_hunks is called.
    Then:
        Grouping its lines by path and sign should reproduce diff_lines of
        the same diff, and each file's added lines should be numbered
        consecutively from its hunk's start.
    """
    # Arrange
    diff = "".join(
        f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
        f"@@ -1,{len(removed)} +{start},{len(added)} @@\n"
        + "".join(f"-{line}\n" for line in removed)
        + "".join(f"+{line}\n" for line in added)
        for path, (start, added, removed) in changes.items()
    )

    # Act
    lines = list(attribution.diff_hunks(diff))

    # Assert
    grouped: dict[str, tuple[list[str], list[str]]] = {}
    for path, sign, _, text in lines:
        grouped.setdefault(path, ([], []))[0 if sign == "+" else 1].append(text)
    assert grouped == attribution.diff_lines(diff)
    for path, (start, added, _) in changes.items():
        numbers = [number for p, sign, number, _ in lines if p == path and sign == "+"]
        assert numbers == list(range(start, start + len(added)))


def test_diff_lines_should_split_each_files_added_and_removed_lines():
    """Test a -U0 diff reads into per-file added and removed lines.

    Given:
        A diff modifying one file (removing a line that starts with `--`)
        and creating another.
    When:
        diff_lines is called.
    Then:
        It should return each file's lines, the `--` line as removed.
    """
    # Arrange
    diff = (
        "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n"
        "--- not a header\n+new\n"
        "diff --git a/b.py b/b.py\nnew file mode 100644\n--- /dev/null\n+++ b/b.py\n@@ -0,0 +1 @@\n+b\n"
    )

    # Act
    files = attribution.diff_lines(diff)

    # Assert
    assert files == {"a.py": (["new"], ["-- not a header"]), "b.py": (["b"], [])}


@settings(max_examples=60, deadline=None)
@given(
    st.dictionaries(
        st.from_regex(r"[a-z]{1,6}(/[a-z]{1,6})?\.py", fullmatch=True),
        st.tuples(st.lists(_DIFF_LINE, max_size=5), st.lists(_DIFF_LINE, max_size=5)).filter(
            lambda lines: lines[0] or lines[1]
        ),
        max_size=4,
    )
)
def test_diff_lines_should_recover_every_added_and_removed_line_of_any_diff(changes):
    """Test diff_lines returns each body line exactly once and no header line.

    Given:
        Any set of files, each with added and removed lines, some of which
        look like diff headers, rendered as a git -U0 unified diff.
    When:
        diff_lines is called.
    Then:
        It should return exactly each file's added and removed lists.
    """
    # Arrange
    diff = "".join(
        f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
        f"@@ -1,{len(removed)} +1,{len(added)} @@\n"
        + "".join(f"-{line}\n" for line in removed)
        + "".join(f"+{line}\n" for line in added)
        for path, (added, removed) in changes.items()
    )

    # Act
    files = attribution.diff_lines(diff)

    # Assert
    assert files == changes


# ---------------------------------------------------------------------------
# Bisection
# ---------------------------------------------------------------------------


def test_next_probe_should_find_the_commit_between_adjacent_answers():
    """Test the first holding commit is found once its predecessor does not hold.

    Given:
        Five commits, the finding not holding at 2 and holding at 3.
    When:
        next_probe is called.
    Then:
        It should return found at 3.
    """
    # Act & assert
    assert attribution.next_probe(5, {2: False, 3: True}, []) == ("found", 3)


def test_next_probe_should_find_the_only_commit():
    """Test one commit since the previous head is the responsible one.

    Given:
        One commit and no answers.
    When:
        next_probe is called.
    Then:
        It should return found at 1 without probing.
    """
    # Act & assert
    assert attribution.next_probe(1, {}, []) == ("found", 1)


def test_next_probe_should_probe_a_hint_and_the_commit_before_it_first():
    """Test hinted commits are probed before the midpoint.

    Given:
        Eight commits and a hint at commit 7.
    When:
        next_probe is called with no answers, then with 7 answered.
    Then:
        It should probe 7 first, then 6.
    """
    # Act
    first = attribution.next_probe(8, {}, [7])
    second = attribution.next_probe(8, {7: True}, [7])

    # Assert
    assert first == ("probe", 7)
    assert second == ("probe", 6)


def test_next_probe_should_bisect_at_the_midpoint_without_hints():
    """Test the probe falls back to the midpoint.

    Given:
        Eight commits, no hints and no answers.
    When:
        next_probe is called.
    Then:
        It should probe position 4.
    """
    # Act & assert
    assert attribution.next_probe(8, {}, []) == ("probe", 4)


def test_next_probe_should_report_answers_no_single_change_explains():
    """Test answers that hold before they stop holding are inconsistent.

    Given:
        Six commits, the finding holding at 2 but not at 4.
    When:
        next_probe is called.
    Then:
        It should return inconsistent.
    """
    # Act & assert
    assert attribution.next_probe(6, {2: True, 4: False}, []) == ("inconsistent", None)


@settings(max_examples=200)
@given(data=st.data())
def test_next_probe_should_find_the_change_for_any_truthful_answers(data):
    """Test bisection always names the responsible commit.

    Given:
        Any number of commits, any responsible commit among them, and any
        hints, with every probe answered truthfully (held from that commit on).
    When:
        next_probe is called repeatedly, adding each answer.
    Then:
        It should end in found at the responsible commit within n probes.
    """
    # Arrange
    n = data.draw(st.integers(min_value=1, max_value=40))
    change = data.draw(st.integers(min_value=1, max_value=n))
    hints = data.draw(st.lists(st.integers(min_value=-2, max_value=n + 2), max_size=5))
    answers: dict[int, bool] = {}

    # Act
    for _ in range(n + 1):
        step, position = attribution.next_probe(n, answers, hints)
        if step != "probe":
            break
        assert position not in answers
        answers[position] = position >= change

    # Assert
    assert (step, position) == ("found", change)


# ---------------------------------------------------------------------------
# The regression trip
# ---------------------------------------------------------------------------


def _summary(regressions=0, closures=0):
    return {
        "regressions": [f"B{i}" for i in range(regressions)],
        "closures": [f"C{i}" for i in range(closures)],
    }


@pytest.mark.parametrize(
    ("floor", "budget", "closed", "expected"),
    [(2, 1.0, 0, 2), (2, 1.0, 5, 5.0), (3, 0.5, 4, 3), (1, 0.0, 9, 1)],
)
def test_regression_threshold_should_be_the_larger_of_floor_and_share(floor, budget, closed, expected):
    """Test the threshold is max(floor, budget × closed).

    Given:
        Floors, budgets and closure counts, including closed = 0 and budget 0.
    When:
        regression_threshold is called.
    Then:
        It should return the larger of the floor and budget × closed.
    """
    # Act & assert
    assert attribution.regression_threshold(floor, budget, closed) == expected


@pytest.mark.parametrize(
    ("rounds", "tripped"),
    [
        # Zero regressions never trip, with or without closures.
        ([_summary(0, 0), _summary(0, 0)], False),
        ([_summary(0, 3), _summary(0, 3)], False),
        # closed = 0: the threshold is the floor (2).
        ([_summary(2, 0), _summary(2, 0)], True),
        ([_summary(1, 0), _summary(1, 0)], False),
        # One tripping round is not two consecutive ones.
        ([_summary(2, 0)], False),
        ([_summary(2, 0), _summary(1, 0)], False),
        ([_summary(1, 0), _summary(2, 0)], False),
        # Closures raise the threshold above the floor.
        ([_summary(3, 4), _summary(3, 4)], False),
        ([_summary(4, 4), _summary(5, 4)], True),
        # Only the last two rounds count.
        ([_summary(0, 0), _summary(2, 0), _summary(2, 1)], True),
        ([], False),
    ],
)
def test_regression_tripped_should_trip_on_two_consecutive_rounds_at_the_threshold(rounds, tripped):
    """Test the regression trip fires only on two consecutive rounds at the threshold.

    Given:
        Round summaries covering zero regressions, zero closures, a single
        tripping round, and closures above the floor (floor 2, budget 1.0).
    When:
        regression_tripped is called.
    Then:
        It should return a detail exactly when each of the last two rounds
        reached max(floor, budget × closed).
    """
    # Act
    detail = attribution.regression_tripped(rounds, floor=2, budget=1.0)

    # Assert
    assert (detail is not None) is tripped
    if tripped:
        assert detail.startswith("regressions in 2 consecutive rounds: ")


@settings(max_examples=100)
@given(
    floor=st.integers(min_value=1, max_value=10),
    budget=st.floats(min_value=0, max_value=5, allow_nan=False),
    closures=st.lists(st.integers(min_value=0, max_value=20), min_size=2, max_size=6),
)
def test_regression_tripped_should_never_trip_without_regressions(floor, budget, closures):
    """Test rounds with no regressions never trip, whatever they closed.

    Given:
        Any positive floor, non-negative budget and closure counts, and no
        regression in any round.
    When:
        regression_tripped is called.
    Then:
        It should return None.
    """
    # Arrange
    rounds = [_summary(0, c) for c in closures]

    # Act & assert
    assert attribution.regression_tripped(rounds, floor=floor, budget=budget) is None


@settings(max_examples=100)
@given(
    floor=st.integers(min_value=1, max_value=10),
    budget=st.floats(min_value=0, max_value=5, allow_nan=False),
    closed=st.integers(min_value=0, max_value=50),
    more=st.integers(min_value=0, max_value=50),
)
def test_regression_threshold_should_never_fall_below_the_floor_and_grow_with_closures(
    floor, budget, closed, more
):
    """Test the threshold's invariants over the whole numeric domain.

    Given:
        Any positive floor, non-negative budget and closure counts.
    When:
        regression_threshold is called.
    Then:
        It should never fall below the floor, equal the floor when nothing
        closed, and never decrease as closures grow.
    """
    # Act
    threshold = attribution.regression_threshold(floor, budget, closed)

    # Assert
    assert threshold >= floor
    assert attribution.regression_threshold(floor, budget, 0) == floor
    assert attribution.regression_threshold(floor, budget, closed + more) >= threshold


@settings(max_examples=100)
@given(
    floor=st.integers(min_value=1, max_value=6),
    budget=st.floats(min_value=0, max_value=3, allow_nan=False),
    rounds=st.lists(
        st.tuples(st.integers(min_value=0, max_value=10), st.integers(min_value=0, max_value=10)),
        max_size=5,
    ),
)
def test_regression_tripped_should_trip_exactly_when_two_rounds_meet_the_threshold(floor, budget, rounds):
    """Test the trip fires iff each of the last two rounds meets max(floor, budget × closed).

    Given:
        Any positive floor, non-negative budget and sequence of rounds, each
        with a regression and a closure count.
    When:
        regression_tripped is called.
    Then:
        It should return a detail exactly when there are two or more rounds
        and each of the last two has regressions ≥ max(floor, budget × closed).
    """
    # Arrange
    summaries = [_summary(regressions, closures) for regressions, closures in rounds]
    expected = len(rounds) >= 2 and all(
        regressions >= max(floor, budget * closures) for regressions, closures in rounds[-2:]
    )

    # Act
    detail = attribution.regression_tripped(summaries, floor=floor, budget=budget)

    # Assert
    assert (detail is not None) is expected


# ---------------------------------------------------------------------------
# The displaced-problem check
# ---------------------------------------------------------------------------


def _open(reference, nature=None, origin=None, severity="blocking"):
    return {"reference": reference, "nature": nature, "origin": origin, "severity": severity}


def _displacement(nature_before, nature_after, reference_after="`src/b.py:3`"):
    earlier = {"open": {"B1": _open("`src/a.py:1`", nature_before)}, "regressions": []}
    current = {
        "open": {"B2": _open(reference_after, nature_after, "regression of B1@1 (abc1234)")},
        "regressions": ["B2"],
    }
    return [earlier, current]


def test_displaced_problem_should_stay_inactive_without_a_nature():
    """Test the check never fires while findings record no nature.

    Given:
        A regression of B1 at a new reference, both natures None (a summary written before facets).
    When:
        displaced_problem is called.
    Then:
        It should return None.
    """
    # Act & assert
    assert attribution.displaced_problem(_displacement(None, None)) is None


def test_displaced_problem_should_fire_on_the_same_nature_at_a_new_reference():
    """Test a regression of its remediated finding's nature elsewhere is displacement.

    Given:
        B1 of nature `correctness` at src/a.py, and a new regression B2 of B1
        with nature `correctness` at src/b.py.
    When:
        displaced_problem is called.
    Then:
        It should name B2, its nature and both references.
    """
    # Act
    detail = attribution.displaced_problem(_displacement("correctness", "correctness"))

    # Assert
    assert detail == "B2 (correctness) at `src/b.py:3` displaces B1 at `src/a.py:1`"


@pytest.mark.parametrize(
    ("before", "after", "reference"),
    [("correctness", "naming", "`src/b.py:3`"), ("correctness", "correctness", "`src/a.py:1`")],
)
def test_displaced_problem_should_ignore_another_nature_or_the_same_reference(before, after, reference):
    """Test a different nature, or the same reference, is not displacement.

    Given:
        A regression of another nature, or of the same nature at B1's own reference.
    When:
        displaced_problem is called.
    Then:
        It should return None.
    """
    # Act & assert
    assert attribution.displaced_problem(_displacement(before, after, reference)) is None


@pytest.mark.parametrize("nature", ["none", "unassigned"])
def test_displaced_problem_should_never_match_a_finding_outside_the_taxonomy(nature):
    """Test `none` and `unassigned` are never the same problem as each other.

    Given:
        A regression of B1 at a new reference where both findings' nature
        is `none` (no category fits) or `unassigned`.
    When:
        displaced_problem is called.
    Then:
        It should return None.
    """
    # Act
    result = attribution.displaced_problem(_displacement(nature, nature))

    # Assert
    assert result is None


@pytest.mark.parametrize(
    ("here", "there", "expected"),
    [
        # Both facets resolved: the facets are compared.
        ({"subsystem": "skills", "reference": "`src/a/x.py:1`"}, {"subsystem": "server", "reference": "`src/a/y.py:1`"},
         ("skills", "server")),
        # One side has no facet: both fall back to the parent directory.
        ({"subsystem": "skills", "reference": "`src/a/x.py:1`"}, {"reference": "`src/b/y.py:1`"},
         ("src/a", "src/b")),
        # An unresolved facet is not a name: both fall back.
        ({"subsystem": "unresolved", "reference": "`src/a/x.py:1`"}, {"subsystem": "server", "reference": "`src/b/y.py:1`"},
         ("src/a", "src/b")),
        # A reference naming no file has no subsystem either way.
        ({"subsystem": None, "reference": "issue acceptance criterion #1"}, {"subsystem": None, "reference": "`src/b/y.py:1`"},
         ("", "src/b")),
    ],
)
def test_subsystems_of_should_compare_on_one_scheme(here, there, expected):
    """Test two entries are compared facet to facet, or directory to directory, never mixed.

    Given:
        Pairs of summary entries where both, one or neither records a
        resolved subsystem facet.
    When:
        subsystems_of is called.
    Then:
        It should return both facets when both are resolved, else both
        parent directories.
    """
    # Act
    result = attribution.subsystems_of(here, there)

    # Assert
    assert result == expected


# ---------------------------------------------------------------------------
# Revert planning
# ---------------------------------------------------------------------------


def _round(open_, regressions=()):
    return {"open": open_, "regressions": list(regressions)}


def test_plan_reverts_should_revert_when_the_remediated_finding_is_still_open():
    """Test revert on regression: the remediation failed and broke something.

    Given:
        B1 open in both rounds, and a new regression B2 caused by the commit
        that remediated B1.
    When:
        plan_reverts is called.
    Then:
        It should plan one revert-on-regression of that commit for B1.
    """
    # Arrange
    previous = _round({"B1": _open("`src/a.py:1`")})
    current = _round(
        {"B1": _open("`src/a.py:1`"), "B2": _open("`src/a.py:9`", origin="regression of B1@1 (abc1234)")},
        ["B2"],
    )

    # Act
    plans = attribution.plan_reverts(previous, current)

    # Assert
    assert plans == [
        {"commit": "abc1234", "finding": "B1", "regressions": ["B2"], "guard": "revert-on-regression"}
    ]


def test_plan_reverts_should_apply_the_balloon_guard_across_subsystems():
    """Test the balloon guard: fewer open findings, but a blocking regression elsewhere.

    Given:
        Three findings open, then B1 closed and B3 closed while a blocking
        regression B4 of B1's commit appears in another directory.
    When:
        plan_reverts is called.
    Then:
        It should plan one balloon revert of that commit.
    """
    # Arrange
    previous = _round(
        {"B1": _open("`src/a/x.py:1`"), "B2": _open("`src/a/y.py:1`"), "B3": _open("`src/a/z.py:1`")}
    )
    current = _round(
        {"B2": _open("`src/a/y.py:1`"), "B4": _open("`src/b/w.py:2`", origin="regression of B1@1 (abc1234)")},
        ["B4"],
    )

    # Act
    plans = attribution.plan_reverts(previous, current)

    # Assert
    assert plans == [{"commit": "abc1234", "finding": "B1", "regressions": ["B4"], "guard": "balloon"}]


@pytest.mark.parametrize(
    ("regression", "extra_open"),
    [
        # Same subsystem as the finding it remediated.
        (_open("`src/a/q.py:2`", origin="regression of B1@1 (abc1234)"), {}),
        # Advisory, not blocking.
        (_open("`src/b/w.py:2`", origin="regression of B1@1 (abc1234)", severity="advisory"), {}),
        # The open count did not fall.
        (
            _open("`src/b/w.py:2`", origin="regression of B1@1 (abc1234)"),
            {"B5": _open("`src/a/k.py:1`"), "B6": _open("`src/a/m.py:1`")},
        ),
        # No commit named.
        (_open("`src/b/w.py:2`", origin="regression of B1@1"), {}),
        # A reference naming no file: the subsystem is unknown.
        (_open("issue acceptance criterion #2", origin="regression of B1@1 (abc1234)"), {}),
    ],
)
def test_plan_reverts_should_plan_nothing_outside_both_guards(regression, extra_open):
    """Test a regression that meets neither guard plans no revert.

    Given:
        B1 closed, and a regression of it in the same subsystem, advisory,
        in a round whose open count did not fall, naming no commit, or with
        a reference that names no file (an unknown subsystem).
    When:
        plan_reverts is called.
    Then:
        It should plan nothing.
    """
    # Arrange
    previous = _round({"B1": _open("`src/a/x.py:1`"), "B2": _open("`src/a/y.py:1`")})
    current = _round({"B4": regression, **extra_open}, ["B4"])

    # Act & assert
    assert attribution.plan_reverts(previous, current) == []


def test_plan_reverts_should_count_an_incidental_regression():
    """Test revert on regression reads no tier: an incidental regression counts.

    Given:
        B1 still open and a new incidental regression I1 of the commit that
        remediated it.
    When:
        plan_reverts and regression_tripped are called.
    Then:
        It should plan a revert-on-regression for B1, and the trip should
        count I1 as a regression.
    """
    # Arrange
    previous = _round({"B1": _open("`src/a.py:1`")})
    current = _round(
        {
            "B1": _open("`src/a.py:1`"),
            "I1": _open("`src/a.py:9`", origin="regression of B1@1 (abc1234)", severity="incidental"),
        },
        ["I1"],
    )
    rounds = [{"regressions": ["I1"], "closures": []}, {"regressions": ["I1"], "closures": []}]

    # Act
    plans = attribution.plan_reverts(previous, current)
    tripped = attribution.regression_tripped(rounds, floor=1, budget=1.0)

    # Assert
    assert plans == [
        {"commit": "abc1234", "finding": "B1", "regressions": ["I1"], "guard": "revert-on-regression"}
    ]
    assert tripped is not None


def test_plan_reverts_should_plan_one_revert_per_commit():
    """Test two regressions of one commit plan a single revert naming both.

    Given:
        B1 still open and two new regressions of the commit that remediated it.
    When:
        plan_reverts is called.
    Then:
        It should plan one revert listing both regressions.
    """
    # Arrange
    previous = _round({"B1": _open("`src/a.py:1`")})
    origin = "regression of B1@1 (abc1234)"
    current = _round(
        {"B1": _open("`src/a.py:1`"), "B2": _open("`src/a.py:5`", origin=origin), "B3": _open("`src/a.py:7`", origin=origin)},
        ["B2", "B3"],
    )

    # Act
    plans = attribution.plan_reverts(previous, current)

    # Assert
    assert [(p["commit"], p["regressions"]) for p in plans] == [("abc1234", ["B2", "B3"])]


def _faceted(reference, subsystem, origin=None):
    return {**_open(reference, origin=origin), "subsystem": subsystem}


@pytest.mark.parametrize(
    ("regression_subsystem", "regression_reference", "expected"),
    [
        # Same directory, different facets: a cross-subsystem effect.
        ("server", "`src/a/w.py:2`", ["balloon"]),
        # Different directories, same facet: not one.
        ("skills", "`src/b/w.py:2`", []),
    ],
)
def test_plan_reverts_should_read_the_recorded_subsystems_for_the_balloon_guard(
    regression_subsystem, regression_reference, expected
):
    """Test the balloon guard compares recorded subsystem facets over directories.

    Given:
        Three faceted findings open, then B1 and B3 closed while a blocking
        regression B4 of B1's commit appears with a facet that differs from
        B1's in the same directory, or matches it in another directory.
    When:
        plan_reverts is called.
    Then:
        It should plan a balloon revert only where the facets differ.
    """
    # Arrange
    previous = _round(
        {
            "B1": _faceted("`src/a/x.py:1`", "skills"),
            "B2": _faceted("`src/a/y.py:1`", "skills"),
            "B3": _faceted("`src/a/z.py:1`", "skills"),
        }
    )
    current = _round(
        {
            "B2": _faceted("`src/a/y.py:1`", "skills"),
            "B4": _faceted(regression_reference, regression_subsystem, "regression of B1@1 (abc1234)"),
        },
        ["B4"],
    )

    # Act
    plans = attribution.plan_reverts(previous, current)

    # Assert
    assert [p["guard"] for p in plans] == expected
