"""Tests for sdlc.migrate — moving flat-layout reviews into one directory per review."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from hypothesis import assume, given, settings
from hypothesis import strategies as st

from sdlc import migrate, pr_state
from sdlc.migrate import Report, migrate_target, target_of


def _flat_target(root: Path, name: str = "issue-#7") -> Path:
    """Write a target directory holding two flat reviews and every flat artifact kind."""
    target = root / name
    (target / "dispatch" / "abc0123456789def").mkdir(parents=True)
    (target / "snapshot-1").mkdir()
    (target / "snapshot-1" / "meta.json").write_text("{}")
    (target / "review-4.md").write_text("# round 1 of review 4\n")
    (target / "review-4.meta.json").write_text(json.dumps({"head": "aaa"}))
    (target / "review-4.2.md").write_text("# round 2 of review 4\n")
    (target / "review-4.2.meta.json").write_text(json.dumps({"head": "bbb"}))
    (target / "review-5.md").write_text("# round 1 of review 5\n")
    (target / "iterate-4.json").write_text(
        json.dumps({"rounds": [{"document": f".sdlc/reviews/{name}/review-4.2.md"}]})
    )
    (target / "overview-4.html").write_text("<html></html>")
    (target / "findings-overlay-4.json").write_text(json.dumps({"ledger": f".sdlc/reviews/{name}/iterate-4.json"}))
    (target / "dispatch" / "abc0123456789def" / "round.json").write_text(
        json.dumps(
            {
                "document": f".sdlc/reviews/{name}/review-4.2.md",
                "metadata": f".sdlc/reviews/{name}/review-4.2.meta.json",
                "directory": f".sdlc/reviews/{name}/",
                "reviewers": [],
            }
        )
    )
    return target


def _state(iterate_root: Path, name: str, status: str, document: str) -> Path:
    """Write an iterate state for target ``name`` with ``status`` naming ``document``."""
    path = iterate_root / name / "state.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"status": status, "rounds": [{"document": document}]}))
    return path


def _tree(directory: Path) -> dict[str, str]:
    """Return every file under ``directory`` keyed by its relative path."""
    return {p.relative_to(directory).as_posix(): p.read_text() for p in sorted(directory.rglob("*")) if p.is_file()}


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("review-4.md", (4, "round-1.md")),
        ("review-4.3.md", (4, "round-3.md")),
        ("review-12.meta.json", (12, "round-1.meta.json")),
        ("review-4.2.meta.json", (4, "round-2.meta.json")),
        ("iterate-4.json", (4, "iterate.json")),
        ("overview-4.html", (4, "overview.html")),
        ("findings-overlay-4.json", (4, "findings-overlay.json")),
    ],
)
def test_target_of_should_name_the_nested_file_a_flat_artifact_moves_to(name, expected):
    """Test each flat artifact kind maps to its nested name.

    Given:
        The flat name of a round, its metadata, a ledger, an overview or an
        overlay.
    When:
        target_of is called with it.
    Then:
        It should return the review number and the nested file name.
    """
    # Act
    result = target_of(name)

    # Assert
    assert result == expected


@pytest.mark.parametrize(
    "name",
    ["review-4.1.md", "review-4.0.md", "review-4.02.md", "round-1.md", "notes.md", "review-x.md", "iterate.json"],
)
def test_target_of_should_return_none_for_a_name_that_is_not_a_flat_artifact(name):
    """Test names outside the flat layout are not migrated.

    Given:
        A non-canonical round spelling, a nested name or an unrelated file.
    When:
        target_of is called with it.
    Then:
        It should return None.
    """
    # Act
    result = target_of(name)

    # Assert
    assert result is None


@pytest.mark.parametrize("name", ["review-04.md", "review-0.md", "iterate-04.json", "overview-0.html"])
def test_target_of_should_return_none_for_a_review_number_that_is_not_canonical(name):
    """Test a review number with a leading zero, or zero, is no flat artifact.

    Given:
        A flat-looking name whose review number has a leading zero or is 0.
    When:
        target_of is called on it.
    Then:
        It should return None, since no nested review-<#>/ directory spells
        that number.
    """
    # Act
    result = target_of(name)

    # Assert
    assert result is None


@given(review=st.integers(min_value=1, max_value=10_000), k=st.integers(min_value=1, max_value=10_000))
@settings(max_examples=100)
def test_target_of_should_agree_with_the_nested_reader_for_any_round(review, k):
    """Test a migrated round is read back as the same review and round.

    Given:
        Any review number and round number.
    When:
        The flat round name is mapped with target_of and the nested path is
        read back with pr_state.iteration_of.
    Then:
        The nested path should be pr_state.round_path's for that review and
        round, and iteration_of should return the review.
    """
    # Arrange
    flat = f"review-{review}.md" if k == 1 else f"review-{review}.{k}.md"

    # Act
    n, nested = target_of(flat)
    path = Path("t") / f"review-{n}" / nested

    # Assert
    assert path == pr_state.round_path(Path("t"), review, k)
    assert pr_state.iteration_of(path) == review


def _rewrite_pairs() -> list[tuple[str, str]]:
    """Return the path tails migrating review 4's two flat rounds in `issue-#7` rewrites."""
    target = Path("issue-#7")
    moves = [
        (target / "review-4.md", target / "review-4" / "round-1.md"),
        (target / "review-4.2.md", target / "review-4" / "round-2.md"),
    ]
    return migrate.renames(target, moves)


def _path_strings() -> st.SearchStrategy[str]:
    """Return strings joined from path fragments, flat review tails among them."""
    fragment = st.sampled_from(
        [".sdlc", "reviews", "issue-#7", "issue-#8", "review-4.md", "review-4.2.md", "review-4", "x", "a-b", "notes.md"]
    )
    return st.lists(fragment, max_size=6).map("/".join)


def _json_values() -> st.SearchStrategy:
    """Return JSON values whose strings are drawn from path fragments."""
    leaves = st.none() | st.booleans() | st.integers() | _path_strings()
    return st.recursive(
        leaves,
        lambda children: st.lists(children, max_size=4) | st.dictionaries(_path_strings(), children, max_size=4),
        max_leaves=12,
    )


def _shape(value):
    """Return ``value`` with every string replaced by an empty one, keeping types and keys."""
    if isinstance(value, str):
        return ""
    if isinstance(value, list):
        return [_shape(item) for item in value]
    if isinstance(value, dict):
        return {key: _shape(item) for key, item in value.items()}
    return value


@given(value=_json_values())
@settings(max_examples=200)
def test_rewrite_should_keep_a_value_naming_no_moved_tail_unchanged(value):
    """Test a stored value that names no moved path comes back equal.

    Given:
        Any JSON value whose strings contain no flat tail of `issue-#7`.
    When:
        rewrite is called with the tails migrating that target's review 4.
    Then:
        It should return a value equal to the one given.
    """
    # Arrange
    assume("issue-#7/review-4" not in json.dumps(value))

    # Act
    result = migrate.rewrite(value, _rewrite_pairs())

    # Assert
    assert result == value


@given(value=_json_values())
@settings(max_examples=200)
def test_rewrite_should_keep_structure_and_be_idempotent(value):
    """Test a rewrite changes only strings, and a second rewrite changes nothing.

    Given:
        Any JSON value whose strings are drawn from path fragments.
    When:
        rewrite is called once, then again on its result.
    Then:
        The result should have the same types, list lengths and dict keys,
        and rewriting it again should return it unchanged.
    """
    # Arrange
    pairs = _rewrite_pairs()

    # Act
    once = migrate.rewrite(value, pairs)
    twice = migrate.rewrite(once, pairs)

    # Assert
    assert _shape(once) == _shape(value)
    assert twice == once


@given(
    lead=st.sampled_from(["", ".sdlc/reviews/", "/abs/root/", "see "]),
    old=st.sampled_from(["issue-#7/review-4.md", "issue-#7/review-4.2.md"]),
    before=st.sampled_from(["x", "-", ".", "#", "7"]),
    after=st.sampled_from([".bak", "x", "-old", ".meta.json"]),
)
@settings(max_examples=200)
def test_rewrite_should_rewrite_a_whole_tail_and_never_one_inside_a_longer_name(lead, old, before, after):
    """Test only a tail standing as a whole path component sequence is rewritten.

    Given:
        A moved path tail, once standing alone after a separator and once
        embedded in a longer name (a character before it, or a suffix after it).
    When:
        rewrite is called on each.
    Then:
        The standalone tail should become its nested path, and the embedded
        ones should be left exactly as they were.
    """
    # Arrange
    pairs = _rewrite_pairs()
    new = dict(pairs)[old]

    # Act
    whole = migrate.rewrite(f"{lead}{old}", pairs)
    prefixed = migrate.rewrite(f"{lead}{before}{old}", pairs)
    suffixed = migrate.rewrite(f"{lead}{old}{after}", pairs)

    # Assert
    assert whole == f"{lead}{new}"
    assert prefixed == f"{lead}{before}{old}"
    assert suffixed == f"{lead}{old}{after}"


def test_migrate_target_should_move_every_flat_artifact_into_its_review(tmp_path):
    """Test a flat target becomes one directory per review.

    Given:
        A target directory with two flat reviews, their metadata, a ledger,
        an overview, an overlay and a dispatch record.
    When:
        migrate_target is called on it.
    Then:
        Every artifact should sit under its review-<N>/ directory, no flat
        round should remain, and nested discovery should find both reviews
        and both rounds of the first.
    """
    # Arrange
    target = _flat_target(tmp_path / "reviews")

    # Act
    report = migrate_target(target, tmp_path / "iterate")

    # Assert
    assert not report.refused
    assert sorted(_tree(target)) == [
        "review-4/dispatch/abc0123456789def/round.json",
        "review-4/findings-overlay.json",
        "review-4/iterate.json",
        "review-4/overview.html",
        "review-4/round-1.md",
        "review-4/round-1.meta.json",
        "review-4/round-2.md",
        "review-4/round-2.meta.json",
        "review-5/round-1.md",
        "snapshot-1/meta.json",
    ]
    assert pr_state.flat_reviews(target) == []
    assert pr_state.iterations(0, target) == [4, 5]
    assert pr_state.rounds(target, 4) == [1, 2]


def test_migrate_target_should_keep_each_moved_files_contents(tmp_path):
    """Test moving a file the migration does not rewrite leaves it byte for byte.

    Given:
        A flat target directory whose round documents, round metadata and
        overview store no path.
    When:
        migrate_target is called on it.
    Then:
        Each of those nested files should hold exactly what its flat file
        held.
    """
    # Arrange
    target = _flat_target(tmp_path / "reviews")
    moves = {
        "review-4.md": "review-4/round-1.md",
        "review-4.meta.json": "review-4/round-1.meta.json",
        "review-4.2.md": "review-4/round-2.md",
        "review-4.2.meta.json": "review-4/round-2.meta.json",
        "review-5.md": "review-5/round-1.md",
        "overview-4.html": "review-4/overview.html",
    }
    before = {flat: (target / flat).read_bytes() for flat in moves}

    # Act
    migrate_target(target, tmp_path / "iterate")

    # Assert
    assert {flat: (target / nested).read_bytes() for flat, nested in moves.items()} == before


def test_migrate_target_should_rewrite_every_stored_path(tmp_path):
    """Test the paths records, ledgers and the iterate state store follow the move.

    Given:
        A flat target whose dispatch record, ledger and overlay store flat
        paths, and a finished iterate run on its issue naming a flat round.
    When:
        migrate_target is called on it.
    Then:
        Each stored path should name the nested file, and the record's
        directory should still be the target directory.
    """
    # Arrange
    target = _flat_target(tmp_path / "reviews")
    iterate_root = tmp_path / "iterate"
    state = _state(iterate_root, "issue-#7", "finished", ".sdlc/reviews/issue-#7/review-4.2.md")

    # Act
    migrate_target(target, iterate_root)

    # Assert
    record = json.loads((target / "review-4/dispatch/abc0123456789def/round.json").read_text())
    assert record["document"] == ".sdlc/reviews/issue-#7/review-4/round-2.md"
    assert record["metadata"] == ".sdlc/reviews/issue-#7/review-4/round-2.meta.json"
    assert record["directory"] == ".sdlc/reviews/issue-#7/"
    ledger = json.loads((target / "review-4/iterate.json").read_text())
    assert ledger["rounds"][0]["document"] == ".sdlc/reviews/issue-#7/review-4/round-2.md"
    overlay = json.loads((target / "review-4/findings-overlay.json").read_text())
    assert overlay["ledger"] == ".sdlc/reviews/issue-#7/review-4/iterate.json"
    assert json.loads(state.read_text())["rounds"][0]["document"] == ".sdlc/reviews/issue-#7/review-4/round-2.md"


def test_migrate_target_should_rewrite_a_metadata_path_whose_file_was_never_written(tmp_path):
    """Test a record's metadata path follows its round when the metadata file is absent.

    Given:
        A flat target holding one round and a dispatch record naming that
        round's metadata file, which was never written.
    When:
        migrate_target is called on it.
    Then:
        The record's metadata path should name the nested metadata file.
    """
    # Arrange
    target = tmp_path / "reviews" / "issue-#5"
    (target / "dispatch" / "tok").mkdir(parents=True)
    (target / "review-1.md").write_text("# Round 1\n")
    (target / "dispatch" / "tok" / "round.json").write_text(
        json.dumps(
            {
                "document": ".sdlc/reviews/issue-#5/review-1.md",
                "metadata": ".sdlc/reviews/issue-#5/review-1.meta.json",
            }
        )
    )

    # Act
    migrate_target(target, tmp_path / "iterate")

    # Assert
    record = json.loads((target / "review-1/dispatch/tok/round.json").read_text())
    assert record["metadata"] == ".sdlc/reviews/issue-#5/review-1/round-1.meta.json"


def test_migrate_target_should_not_rewrite_a_path_into_another_target(tmp_path):
    """Test a stored path is rewritten only when it names this target.

    Given:
        A flat target whose ledger also names a round of another issue's
        flat review with the same file name.
    When:
        migrate_target is called on it.
    Then:
        The other issue's path should be left as written.
    """
    # Arrange
    target = _flat_target(tmp_path / "reviews")
    ledger = target / "iterate-4.json"
    ledger.write_text(
        json.dumps({"rounds": [{"document": ".sdlc/reviews/issue-#70/review-4.2.md"}]})
    )

    # Act
    migrate_target(target, tmp_path / "iterate")

    # Assert
    moved = json.loads((target / "review-4/iterate.json").read_text())
    assert moved["rounds"][0]["document"] == ".sdlc/reviews/issue-#70/review-4.2.md"


@pytest.mark.parametrize("status", ["running", "escalated"])
def test_migrate_target_should_refuse_a_target_whose_iterate_run_is_unfinished(tmp_path, status):
    """Test an unfinished run's reviews are left untouched.

    Given:
        A flat target whose issue has an iterate run that is running or
        escalated.
    When:
        migrate_target is called on it.
    Then:
        It should report the target refused, naming the status, and move
        and rewrite nothing.
    """
    # Arrange
    target = _flat_target(tmp_path / "reviews")
    iterate_root = tmp_path / "iterate"
    state = _state(iterate_root, "issue-#7", status, ".sdlc/reviews/issue-#7/review-4.2.md")
    before, state_before = _tree(target), state.read_text()

    # Act
    report = migrate_target(target, iterate_root)

    # Assert
    assert report.refused == [(target, f"its iterate run is {status}; finish or end it first")]
    assert _tree(target) == before
    assert state.read_text() == state_before


@pytest.mark.parametrize("text", ['{"status": "running",', "[]"], ids=["truncated", "not-an-object"])
def test_migrate_target_should_refuse_a_target_whose_iterate_state_cannot_be_read(tmp_path, text):
    """Test an unreadable iterate state is not taken for a finished run.

    Given:
        A flat target whose issue has an iterate state file that is
        truncated JSON or not a JSON object.
    When:
        migrate_target is called on it.
    Then:
        It should report the target refused, naming the state file, and
        move and rewrite nothing.
    """
    # Arrange
    target = _flat_target(tmp_path / "reviews")
    state = tmp_path / "iterate" / "issue-#7" / "state.json"
    state.parent.mkdir(parents=True)
    state.write_text(text)
    before = _tree(target)

    # Act
    report = migrate_target(target, tmp_path / "iterate")

    # Assert
    assert [directory for directory, _ in report.refused] == [target]
    assert "its iterate state cannot be read" in report.refused[0][1]
    assert state.as_posix() in report.refused[0][1]
    assert report.moved == []
    assert _tree(target) == before
    assert state.read_text() == text


def test_migrate_target_should_refuse_rather_than_overwrite(tmp_path):
    """Test a destination that already exists stops the target.

    Given:
        A flat target that already holds review-5/round-1.md, the
        destination of its flat review-5.md.
    When:
        migrate_target is called on it.
    Then:
        It should report the conflict and move nothing.
    """
    # Arrange
    target = _flat_target(tmp_path / "reviews")
    (target / "review-5").mkdir()
    (target / "review-5" / "round-1.md").write_text("# already nested\n")
    before = _tree(target)

    # Act
    report = migrate_target(target, tmp_path / "iterate")

    # Assert
    assert len(report.refused) == 1
    assert "review-5/round-1.md" in report.refused[0][1]
    assert _tree(target) == before


def test_migrate_target_should_leave_a_record_naming_no_flat_round(tmp_path):
    """Test a dispatch record whose document is not a flat round stays put.

    Given:
        A flat target with a second dispatch record naming no round and a
        third that cannot be read.
    When:
        migrate_target is called on it.
    Then:
        Both should stay under the target's dispatch/ directory and be
        reported as left.
    """
    # Arrange
    target = _flat_target(tmp_path / "reviews")
    other = target / "dispatch" / "1111111111111111"
    other.mkdir()
    (other / "round.json").write_text(json.dumps({"document": "notes.md", "reviewers": []}))
    broken = target / "dispatch" / "2222222222222222"
    broken.mkdir()
    (broken / "round.json").write_text("{not json")

    # Act
    report = migrate_target(target, tmp_path / "iterate")

    # Assert
    assert (other / "round.json").is_file()
    assert (broken / "round.json").is_file()
    assert {path for path, _ in report.left} == {other, broken}


def test_migrate_should_keep_both_rounds_when_two_names_spell_one_review_number(tmp_path):
    """Test a zero-padded duplicate never overwrites the canonical round.

    Given:
        A target holding review-4.md and review-04.md with different text.
    When:
        migrate is called over its reviews directory.
    Then:
        review-4/round-1.md should hold review-4.md's text and review-04.md
        should stay where it is, unchanged.
    """
    # Arrange
    target = tmp_path / "reviews" / "t"
    target.mkdir(parents=True)
    (target / "review-4.md").write_text("A")
    (target / "review-04.md").write_text("B")

    # Act
    migrate.migrate(tmp_path / "reviews", tmp_path / "iterate")

    # Assert
    assert (target / "review-4" / "round-1.md").read_text() == "A"
    assert (target / "review-04.md").read_text() == "B"


def test_migrate_should_move_nothing_when_run_again(tmp_path):
    """Test the migration is idempotent.

    Given:
        A reviews root already migrated once.
    When:
        migrate is called on it again.
    Then:
        It should move and rewrite nothing, and the tree should be
        unchanged.
    """
    # Arrange
    root = tmp_path / "reviews"
    _flat_target(root)
    migrate.migrate(root, tmp_path / "iterate")
    before = _tree(root)

    # Act
    report = migrate.migrate(root, tmp_path / "iterate")

    # Assert
    assert (report.moved, report.rewritten, report.refused) == ([], [], [])
    assert report.lines() == ["nothing to migrate"]
    assert _tree(root) == before


def test_migrate_should_migrate_each_target_and_skip_a_refused_one(tmp_path):
    """Test one refused target does not stop the others.

    Given:
        A reviews root holding a paths-mode slug target and an issue target
        whose iterate run is running.
    When:
        migrate is called on the root.
    Then:
        The slug target should be migrated and the issue target refused.
    """
    # Arrange
    root = tmp_path / "reviews"
    slug = _flat_target(root, "notes-0a1b2c3d")
    issue = _flat_target(root, "issue-#7")
    _state(tmp_path / "iterate", "issue-#7", "running", "x")

    # Act
    report = migrate.migrate(root, tmp_path / "iterate")

    # Assert
    assert pr_state.flat_reviews(slug) == []
    assert pr_state.flat_reviews(issue) != []
    assert [path for path, _ in report.refused] == [issue]


def test_migrate_should_report_nothing_for_a_missing_root(tmp_path):
    """Test a repository with no reviews migrates nothing.

    Given:
        A reviews root that does not exist.
    When:
        migrate is called on it.
    Then:
        It should return an empty report.
    """
    # Act
    report = migrate.migrate(tmp_path / "absent", tmp_path / "iterate")

    # Assert
    assert report == Report()


@pytest.mark.parametrize(
    "names",
    [
        ["review-1.md", "review-1.1.md"],
        ["review-3.1.md"],
        ["review-1.md", "review-1.01.md", "review-1.0.md"],
        ["review-2.md", "review-2.2.md"],
    ],
)
def test_migrate_should_leave_no_flat_review_the_layout_refusal_names(tmp_path, names):
    """Test the migration clears every round document the flat-layout refusal names.

    Given:
        A target directory holding flat round documents, among them names
        that are not round files (`review-<N>.1.md`, a zero-padded or zero
        round number).
    When:
        migrate is called on the reviews root.
    Then:
        flat_reviews should find nothing left in the target, so the
        flat-layout refusal clears.
    """
    # Arrange
    target = tmp_path / "reviews" / "issue-#1"
    target.mkdir(parents=True)
    for name in names:
        (target / name).write_text("x")

    # Act
    migrate.migrate(tmp_path / "reviews", tmp_path / "iterate")

    # Assert
    assert pr_state.flat_reviews(target) == []


def test_main_should_print_the_report_and_exit_one_when_a_target_was_refused(tmp_path, capsys, monkeypatch):
    """Test the command-line entry point reports and signals a refusal.

    Given:
        A reviews root whose only target has a running iterate run, run
        from a directory whose .sdlc/iterate holds that run.
    When:
        main is called with the root.
    Then:
        It should print the refusal and return 1.
    """
    # Arrange
    root = tmp_path / "reviews"
    _flat_target(root)
    _state(tmp_path / ".sdlc" / "iterate", "issue-#7", "running", "x")

    monkeypatch.chdir(tmp_path)

    # Act
    code = migrate.main([str(root)])

    # Assert
    assert code == 1
    assert "refused" in capsys.readouterr().out


def test_main_should_exit_zero_after_a_clean_migration(tmp_path, capsys, monkeypatch):
    """Test the entry point exits 0 when every target migrated.

    Given:
        A reviews root with one flat target and no iterate run.
    When:
        main is called with the root.
    Then:
        It should print each move and return 0.
    """
    # Arrange
    root = tmp_path / "reviews"
    _flat_target(root)
    monkeypatch.chdir(tmp_path)

    # Act
    code = migrate.main([str(root)])

    # Assert
    assert code == 0
    assert "moved" in capsys.readouterr().out
