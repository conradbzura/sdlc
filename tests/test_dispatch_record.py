"""Tests for sdlc.dispatch_record — round tokens, dispatch records and seals."""

from __future__ import annotations

import json
import re
import tempfile
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from sdlc import dispatch_record
from sdlc.dispatch_record import (
    UnsealedRound,
    advance,
    check_sealed,
    header_token,
    load,
    locate,
    mint,
    record_path,
    records_for,
    register,
    release,
    render,
    render_routing,
    route,
    save,
    unrouted,
    write_json,
    write_text,
)

_AT = "2026-01-01T00:00:00Z"


def _record(**overrides):
    record = {
        "token": "0123456789abcdef",
        "document": ".sdlc/reviews/issue-#7/review-1.md",
        "metadata": ".sdlc/reviews/issue-#7/review-1.meta.json",
        "round": 1,
        "roles": ["general-purpose", "python"],
        "reviewers_per_role": 1,
        "reviewers": [],
        "consolidated_at": None,
        "finalized_at": None,
    }
    record.update(overrides)
    return record


def _document(directory: Path, name: str = "review-1.md", token: str | None = None) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    header = f"**Round token:** `{token}`\n\n" if token else ""
    path = directory / name
    path.write_text(f"# Review\n\n{header}## Tier 1 — Blocking\n\n## Tier 2 — Advisory\n")
    return path


def _minted(directory: Path, document: Path, finalized: bool = False) -> str:
    token = mint(directory, at=_AT, document=document.as_posix())
    if finalized:
        path = record_path(directory, token)
        advance(path, load(path), "finalized", at=_AT)
    return token


_ROLES = ["general-purpose", "python", "docs"]
_free = st.text(max_size=40)
_seeded_entry = st.fixed_dictionaries(
    {
        "id": st.from_regex(r"[BAI][1-9][0-9]?", fullmatch=True),
        "severity": st.sampled_from(["blocking", "advisory", "incidental"]),
        "roles": st.lists(st.sampled_from(_ROLES), unique=True, max_size=3),
    }
)
_reviewer_entry = st.fixed_dictionaries(
    {
        "role": st.sampled_from(_ROLES),
        "reviewer": _free,
        "seeded_ids": st.lists(st.from_regex(r"[BA][1-9]", fullmatch=True), max_size=4),
        "registered_at": st.just(_AT),
    }
)
_records = st.fixed_dictionaries(
    {
        "token": st.from_regex(r"[0-9a-f]{16}", fullmatch=True),
        "document": _free,
        "metadata": _free,
        "round": st.integers(min_value=1, max_value=20),
        "roles": st.lists(st.sampled_from(_ROLES), unique=True, min_size=1),
        "reviewers_per_role": st.integers(min_value=1, max_value=5),
        "reviewers": st.lists(_reviewer_entry, max_size=6),
        "consolidated_at": st.none() | st.just(_AT),
        "finalized_at": st.none() | st.just(_AT),
    },
    optional={
        "seeded": st.lists(_seeded_entry, max_size=6),
        "seeded_document": _free,
        "superseded_by": st.from_regex(r"[0-9a-f]{16}", fullmatch=True) | st.just("conversion"),
    },
)


_SEEDED = [
    {"id": "B1", "severity": "blocking", "roles": ["python"]},
    {"id": "B2", "severity": "blocking", "roles": ["general-purpose", "python"]},
    {"id": "A1", "severity": "advisory", "roles": []},
    {"id": "A2", "severity": "advisory", "roles": ["docs"]},
]


def test_record_path_should_nest_the_record_under_the_token():
    """Test where a token's dispatch record lives.

    Given:
        A review directory and a token.
    When:
        record_path is called.
    Then:
        It should return `<dir>/dispatch/<token>/round.json`.
    """
    # Act
    path = record_path(Path(".sdlc/reviews/issue-#7"), "0123456789abcdef")

    # Assert
    assert path == Path(".sdlc/reviews/issue-#7/dispatch/0123456789abcdef/round.json")


def test_write_text_should_write_the_text_and_leave_no_temporary_file(tmp_path):
    """Test text is written atomically under a unique temporary name.

    Given:
        A path in a directory that does not exist yet.
    When:
        write_text writes to it twice.
    Then:
        The path should hold the second text, and no temporary file
        should remain.
    """
    # Arrange
    path = tmp_path / "out" / "page.html"

    # Act
    write_text(path, "<p>old</p>", prefix=".page.", suffix=".html.tmp")
    write_text(path, "<p>new</p>", prefix=".page.", suffix=".html.tmp")

    # Assert
    assert path.read_text() == "<p>new</p>"
    assert list(path.parent.iterdir()) == [path]


def test_write_text_should_open_its_temporary_file_as_utf_8(tmp_path, mocker):
    """Test non-ASCII text is written as UTF-8, the charset the page declares.

    Given:
        Text holding non-ASCII characters.
    When:
        write_text writes it.
    Then:
        It should open the temporary file with the UTF-8 encoding, asserted
        at the open rather than the locale's, and the bytes should decode as
        UTF-8 to the text.
    """
    # Arrange
    path = tmp_path / "page.html"
    opened = mocker.spy(dispatch_record.os, "fdopen")

    # Act
    write_text(path, "round 1 → 2 × 3 — …", prefix=".page.", suffix=".html.tmp")

    # Assert
    assert opened.call_args.kwargs["encoding"] == "utf-8"
    assert path.read_bytes().decode("utf-8") == "round 1 → 2 × 3 — …"


def test_write_text_should_remove_its_temporary_file_when_the_replace_fails(tmp_path, mocker):
    """Test a failed atomic write leaves the old file and no temporary one.

    Given:
        An existing file, and os.replace failing.
    When:
        write_text writes to it.
    Then:
        It should raise, keep the old text and leave no temporary file.
    """
    # Arrange
    path = tmp_path / "page.html"
    path.write_text("old")
    mocker.patch.object(dispatch_record.os, "replace", side_effect=OSError("disk full"))

    # Act & assert
    with pytest.raises(OSError, match="disk full"):
        write_text(path, "new", prefix=".page.", suffix=".html.tmp")
    assert path.read_text() == "old"
    assert list(tmp_path.iterdir()) == [path]


def test_write_json_should_replace_an_existing_file_atomically(tmp_path):
    """Test a successful write creates the directory and replaces the file.

    Given:
        A path whose directory does not exist yet.
    When:
        write_json writes to it twice.
    Then:
        The file should hold the second value as sorted, indented JSON with
        a trailing newline, and no temporary file should be left beside it.
    """
    # Arrange
    path = tmp_path / "out" / "data.json"
    write_json(path, {"old": 1}, prefix=".tmp.")

    # Act
    write_json(path, {"b": 2, "a": 1}, prefix=".tmp.")

    # Assert
    assert path.read_text() == '{\n  "a": 1,\n  "b": 2\n}\n'
    assert list(path.parent.iterdir()) == [path]


def test_write_json_should_leave_no_temporary_file_when_the_data_cannot_be_serialised(tmp_path):
    """Test a failed atomic write raises and cleans up after itself.

    Given:
        Data holding a value json cannot serialise.
    When:
        write_json writes it.
    Then:
        It should raise TypeError before creating anything: no directory,
        no file and no temporary file.
    """
    # Arrange
    path = tmp_path / "out" / "data.json"

    # Act & assert
    with pytest.raises(TypeError):
        write_json(path, {"bad": object()}, prefix=".tmp.")
    assert not path.parent.exists()


def test_save_should_round_trip_through_load(tmp_path):
    """Test a saved record reads back unchanged.

    Given:
        A minted record with a reviewer added.
    When:
        It is saved and loaded again.
    Then:
        It should equal what was saved.
    """
    # Arrange
    token = mint(tmp_path, at=_AT, document="d.md", roles=["python"])
    path = record_path(tmp_path, token)
    record = register(load(path), [{"role": "python", "reviewer": "python-1"}], at=_AT)

    # Act
    save(path, record)

    # Assert
    assert load(path) == record


@settings(max_examples=60)
@given(_records)
def test_save_should_round_trip_any_record_through_load(record):
    """Test any valid record reads back unchanged.

    Given:
        Any record of the dispatch record's shape: reviewer and seeded lists
        of any length, the optional `seeded`, `seeded_document` and
        `superseded_by` keys present or absent, and free text, non-ASCII
        included, in its strings.
    When:
        It is saved and loaded again.
    Then:
        It should equal what was saved.
    """
    with tempfile.TemporaryDirectory() as directory:
        # Arrange
        path = Path(directory) / "dispatch" / record["token"] / "round.json"

        # Act
        save(path, record)

        # Assert
        assert load(path) == record


@pytest.mark.parametrize("content", ["not json", "[]", '{"token": "x"}', '{"reviewers": "x"}'])
def test_load_should_raise_when_the_file_is_not_a_record(tmp_path, content):
    """Test an unreadable or malformed record is refused.

    Given:
        A file that is not JSON, not an object, or lacks a reviewers list.
    When:
        load is called.
    Then:
        It should raise ValueError naming the path.
    """
    # Arrange
    path = tmp_path / "round.json"
    path.write_text(content)

    # Act & assert
    with pytest.raises(ValueError, match="round.json"):
        load(path)


def test_load_should_raise_when_the_file_is_missing(tmp_path):
    """Test a missing record is refused rather than read as empty.

    Given:
        A path with no file.
    When:
        load is called.
    Then:
        It should raise ValueError.
    """
    # Act & assert
    with pytest.raises(ValueError, match="cannot be read"):
        load(tmp_path / "round.json")


def test_mint_should_write_a_record_with_no_reviewers_and_no_phase_served(tmp_path):
    """Test minting a round token writes its dispatch record.

    Given:
        A review directory and the round's fields.
    When:
        mint is called.
    Then:
        It should return a 16-hex token whose record holds the fields, no
        reviewers and no consolidate or finalize time.
    """
    # Act
    token = mint(tmp_path, at=_AT, document="d.md", round=2, roles=["python"])

    # Assert
    assert re.fullmatch(r"[0-9a-f]{16}", token)
    record = json.loads(record_path(tmp_path, token).read_text())
    assert record["token"] == token
    assert record["document"] == "d.md"
    assert record["round"] == 2
    assert record["roles"] == ["python"]
    assert record["reviewers"] == []
    assert record["consolidated_at"] is None
    assert record["finalized_at"] is None
    assert record["created_at"] == _AT


def test_mint_should_issue_a_distinct_token_per_round(tmp_path):
    """Test two rounds never share a token.

    Given:
        A review directory.
    When:
        mint is called for two documents.
    Then:
        It should return two different tokens, each with its own record.
    """
    # Act
    first = mint(tmp_path, at=_AT, document="d.md")
    second = mint(tmp_path, at=_AT, document="e.md")

    # Assert
    assert first != second
    assert record_path(tmp_path, first).is_file()
    assert record_path(tmp_path, second).is_file()


def test_mint_should_release_an_abandoned_round_for_the_same_document(tmp_path):
    """Test minting a round for a path releases the rounds that claimed it.

    Given:
        Two earlier rounds for review-1.md, abandoned before consolidation
        and after it, neither of which wrote the document.
    When:
        A new round is minted for review-1.md.
    Then:
        The unconsolidated record should be deleted, the consolidated one
        kept and marked superseded by the new token, and only the new
        record should name the document.
    """
    # Arrange
    document = tmp_path / "review-1.md"
    abandoned = mint(tmp_path, at=_AT, document=document.as_posix())
    consolidated = mint(tmp_path, at=_AT, document="other.md")
    path = record_path(tmp_path, consolidated)
    save(path, {**advance(path, load(path), "consolidated", at=_AT), "document": document.as_posix()})

    # Act
    token = mint(tmp_path, at=_AT, document=document.as_posix())

    # Assert
    assert not record_path(tmp_path, abandoned).parent.exists()
    assert load(path)["superseded_by"] == token
    assert [r["token"] for _, r in records_for(document)] == [token]


def test_locate_should_find_a_record_under_any_review_directory(tmp_path):
    """Test a token is found without knowing its target or review directory.

    Given:
        A token minted under review 3 of one target directory of a root.
    When:
        locate is called with the token and the reviews root, and with the
        token and the target directory.
    Then:
        It should return that record's path either way.
    """
    # Arrange
    review = tmp_path / "issue-#7" / "review-3"
    token = mint(review, at=_AT, document=(review / "round-1.md").as_posix())

    # Act
    from_root = locate(token, tmp_path)
    from_target = locate(token, tmp_path / "issue-#7")

    # Assert
    assert from_root == record_path(review, token)
    assert from_target == record_path(review, token)


def test_locate_should_not_find_a_record_outside_a_review_directory(tmp_path):
    """Test a record minted directly under a target directory is not located.

    Given:
        A token minted under a target directory rather than a review-<N>/
        directory inside it.
    When:
        locate is called with the token and the reviews root.
    Then:
        It should return None.
    """
    # Arrange
    token = mint(tmp_path / "issue-#7", at=_AT, document="d.md")

    # Act
    found = locate(token, tmp_path)

    # Assert
    assert found is None


@pytest.mark.parametrize("token", ["", "XYZ", "0123456789ABCDEF", "../../etc", "*", 5, "fedcba9876543210"])
def test_locate_should_return_none_when_the_token_is_malformed_or_unknown(tmp_path, token):
    """Test only a well-formed, minted token locates a record.

    Given:
        A root holding one minted record.
    When:
        locate is called with a malformed, globbing or unminted token.
    Then:
        It should return None.
    """
    # Arrange
    mint(tmp_path / "issue-#7" / "review-1", at=_AT, document="d.md")

    # Act & assert
    assert locate(token, tmp_path) is None


def test_register_should_add_each_reviewer_without_mutating_the_record():
    """Test registering reviewers returns a new record with them added.

    Given:
        A fresh round's record.
    When:
        register is called with one reviewer per role.
    Then:
        It should return a record listing both with a registration time,
        and leave the original record's reviewers empty.
    """
    # Arrange
    record = _record()

    # Act
    updated = register(
        record,
        [
            {"role": "general-purpose", "reviewer": "general-purpose-1"},
            {"role": "python", "reviewer": 2},
        ],
        at=_AT,
    )

    # Assert
    assert [(r["role"], r["reviewer"], r["seeded_ids"]) for r in updated["reviewers"]] == [
        ("general-purpose", "general-purpose-1", []),
        ("python", "2", []),
    ]
    assert all(r["registered_at"] == _AT for r in updated["reviewers"])
    assert record["reviewers"] == []


@pytest.mark.parametrize(
    ("reviewers", "message"),
    [
        ([], "non-empty list"),
        ("gp-1", "non-empty list"),
        (["gp-1"], r"reviewers\[0\] is not an object"),
        ([{"role": "python", "reviewer": "p", "model": "x"}], "unknown key"),
        ([{"role": "docs", "reviewer": "d"}], "is not one of this round's roles"),
        ([{"reviewer": "d"}], "is not one of this round's roles"),
        ([{"role": "python", "reviewer": "  "}], "must name the reviewer"),
        ([{"role": "python"}], "must name the reviewer"),
        ([{"role": "python", "reviewer": "p", "seeded_ids": ["B1"]}], "routes seeded ids itself"),
        ([{"role": "python", "reviewer": "p"}, {"role": "python", "reviewer": "p"}], "'p' is named twice"),
    ],
)
def test_register_should_raise_when_an_entry_is_malformed(reviewers, message):
    """Test a malformed registration is refused, naming the entry.

    Given:
        A fresh round's record.
    When:
        register is called with an empty list, a non-object, an unknown key,
        a role the round does not run, no reviewer name, one name twice or
        seeded ids, which the server routes itself.
    Then:
        It should raise ValueError saying what is wrong.
    """
    # Act & assert
    with pytest.raises(ValueError, match=message):
        register(_record(), reviewers, at=_AT)


def test_register_should_route_each_seeded_id_to_every_reviewer_of_a_recorded_role():
    """Test the server routes a re-review's seeded findings by recorded role.

    Given:
        A re-review whose seeded findings record python, both roles, no
        role, and a role the round does not run.
    When:
        register is called with one reviewer per role.
    Then:
        Each reviewer should be routed the ids recording its role plus the
        one recording none, in document order, and only the id whose role
        no reviewer runs should be unrouted.
    """
    # Act
    record = register(
        _record(seeded=_SEEDED),
        [{"role": "python", "reviewer": "p-1"}, {"role": "general-purpose", "reviewer": "gp-1"}],
        at=_AT,
    )

    # Assert
    assert {r["reviewer"]: r["seeded_ids"] for r in record["reviewers"]} == {
        "p-1": ["B1", "B2", "A1"],
        "gp-1": ["B2", "A1"],
    }


@settings(max_examples=60)
@given(
    st.lists(
        st.dictionaries(
            st.sampled_from(["r1", "r2", "r3"]),
            st.sampled_from(["general-purpose", "python"]),
            min_size=1,
        ).map(lambda batch: list(batch.items())),
        min_size=1,
        max_size=5,
    )
)
def test_register_should_keep_one_entry_per_reviewer_name(batches):
    """Test re-registering a reviewer replaces it rather than duplicating it.

    Given:
        Any sequence of registration batches, each naming a reviewer at most
        once, over a small pool of reviewer names and roles.
    When:
        Each batch is registered in turn.
    Then:
        The record should hold each name once, with the role of its last
        registration.
    """
    # Arrange
    record = _record()
    last = {}

    # Act
    for batch in batches:
        record = register(record, [{"role": role, "reviewer": name} for name, role in batch], at=_AT)
        last.update({name: role for name, role in batch})

    # Assert
    names = [r["reviewer"] for r in record["reviewers"]]
    assert len(names) == len(set(names))
    assert {r["reviewer"]: r["role"] for r in record["reviewers"]} == last


def test_route_should_send_a_roleless_finding_to_every_role():
    """Test a seeded finding that records no role is examined by every role.

    Given:
        A re-review's seeded set in which A1 records no role.
    When:
        route is called for each of the round's roles and for a role no
        seeded finding records.
    Then:
        Every call should include A1, each in document order.
    """
    # Arrange
    record = _record(seeded=_SEEDED)

    # Act
    routed = {role: route(record, role) for role in ("python", "general-purpose", "qa")}

    # Assert
    assert routed == {
        "python": ["B1", "B2", "A1"],
        "general-purpose": ["B2", "A1"],
        "qa": ["A1"],
    }


def test_route_should_return_nothing_for_a_round_with_no_seeded_set():
    """Test a fresh round routes nothing.

    Given:
        A record with no `seeded` key.
    When:
        route is called.
    Then:
        It should return an empty list.
    """
    # Act & assert
    assert route(_record(), "python") == []


@settings(max_examples=80)
@given(
    st.lists(
        st.lists(st.sampled_from(["general-purpose", "python", "docs", "qa"]), unique=True, max_size=3),
        max_size=8,
    ),
    st.lists(st.sampled_from(["general-purpose", "python"]), unique=True, min_size=1),
)
def test_route_should_send_every_seeded_id_to_a_registered_role_or_list_it_unrouted(seeded_roles, registered):
    """Test the routing invariant over any seeded set and any registered roles.

    Given:
        Any seeded set, each finding recording any roles or none, and a
        reviewer registered for any non-empty subset of the round's roles.
    When:
        The reviewers are registered and route and unrouted are read.
    Then:
        Each role should be routed, in document order, exactly the ids whose
        roles include it or are empty, and every id should be either routed
        to a registered reviewer or listed by unrouted, never both.
    """
    # Arrange
    seeded = [{"id": f"A{n}", "severity": "advisory", "roles": roles} for n, roles in enumerate(seeded_roles, 1)]
    record = _record(seeded=seeded)

    # Act
    record = register(record, [{"role": role, "reviewer": f"{role}-1"} for role in registered], at=_AT)

    # Assert
    for role in registered:
        assert route(record, role) == [f["id"] for f in seeded if not f["roles"] or role in f["roles"]]
    routed = {i for r in record["reviewers"] for i in r["seeded_ids"]}
    missing = unrouted(record)
    assert routed.isdisjoint(missing)
    assert routed | set(missing) == {f["id"] for f in seeded}


def test_unrouted_should_list_ids_no_reviewer_received():
    """Test the seeded ids no registered reviewer was dispatched.

    Given:
        A re-review whose python and general-purpose reviewers are
        registered, and a seeded finding recording only docs.
    When:
        unrouted is called.
    Then:
        It should list only that finding's id.
    """
    # Arrange
    record = register(
        _record(seeded=_SEEDED),
        [{"role": "python", "reviewer": "p-1"}, {"role": "general-purpose", "reviewer": "gp-1"}],
        at=_AT,
    )

    # Act & assert
    assert unrouted(record) == ["A2"]


def test_advance_should_keep_the_first_time_a_phase_was_served(tmp_path):
    """Test serving a phase twice keeps its first time and writes the record.

    Given:
        A record never consolidated.
    When:
        advance is called for consolidated, and again on the result with a
        later time.
    Then:
        It should set consolidated_at once, write it to disk, and return
        the second call's record unchanged.
    """
    # Arrange
    record = _record()
    path = tmp_path / "round.json"

    # Act
    first = advance(path, record, "consolidated", at=_AT)
    second = advance(path, {**first}, "consolidated", at="2099-01-01T00:00:00Z")

    # Assert
    assert first["consolidated_at"] == _AT
    assert record["consolidated_at"] is None
    assert second == first
    assert load(path)["consolidated_at"] == _AT


@pytest.mark.parametrize("event", ["consolidate", "finalize", "registered", ""])
def test_advance_should_raise_for_an_unknown_event(tmp_path, event):
    """Test advance accepts only the record's past-tense events.

    Given:
        A record and a name that is not one of `EVENTS`, such as a phase
        name.
    When:
        advance is called with it.
    Then:
        It should raise ValueError and write nothing.
    """
    # Arrange
    path = tmp_path / "round.json"

    # Act & assert
    with pytest.raises(ValueError, match="unknown dispatch event"):
        advance(path, _record(), event, at=_AT)
    assert not path.exists()


def test_render_routing_should_enumerate_the_seeded_set_and_each_reviewers_ids():
    """Test the enumeration and routing a re-review's register return carries.

    Given:
        A re-review record with one python reviewer registered.
    When:
        render_routing is called.
    Then:
        It should list every seeded id with its severity and roles, the
        python role's reviewer with its routed ids, and the unrouted ids.
    """
    # Arrange
    record = register(_record(seeded=_SEEDED), [{"role": "python", "reviewer": "p-1"}], at=_AT)

    # Act
    text = render_routing(record)

    # Assert
    lines = text.splitlines()
    assert lines[0].startswith("Seeded findings (4)")
    assert "- B2 | blocking | general-purpose, python" in lines
    assert "- A1 | advisory | none recorded" in lines
    assert "- `python` (p-1): B1, B2, A1" in lines
    assert lines[-1].startswith("Unrouted") and lines[-1].endswith("A2")


def test_render_routing_should_print_each_roles_ids_once_whatever_the_reviewer_count():
    """Test the routing does not grow with the number of reviewers per role.

    Given:
        A re-review record with one python reviewer, and the same record
        with six.
    When:
        render_routing and render are called on each.
    Then:
        The seeded ids should appear on one line for the role in both, and
        the six-reviewer return should be longer only by the reviewer names.
    """
    # Arrange
    one = register(_record(seeded=_SEEDED, reviewers_per_role=6), [{"role": "python", "reviewer": "p-1"}], at=_AT)
    six = register(
        _record(seeded=_SEEDED, reviewers_per_role=6),
        [{"role": "python", "reviewer": f"p-{n}"} for n in range(1, 7)],
        at=_AT,
    )

    # Act
    texts = {name: (render_routing(r), render(r)) for name, r in (("one", one), ("six", six))}

    # Assert
    for routing, rendered in texts.values():
        assert routing.count("B1, B2, A1") == 1
        assert rendered.count("B1, B2, A1") == 1
    names = len(", p-2, p-3, p-4, p-5, p-6")
    assert len(texts["six"][0]) - len(texts["one"][0]) == names
    assert len(texts["six"][1]) - len(texts["one"][1]) == names


def test_render_routing_should_name_a_reviewer_routed_differently_from_its_role():
    """Test a reviewer whose recorded ids differ from its role's is listed.

    Given:
        A record whose python reviewer's recorded ids were edited to differ
        from what its role is routed.
    When:
        render_routing is called.
    Then:
        It should print the role's line and a line for that reviewer.
    """
    # Arrange
    record = register(_record(seeded=_SEEDED), [{"role": "python", "reviewer": "p-1"}], at=_AT)
    record["reviewers"][0]["seeded_ids"] = ["B1"]

    # Act
    lines = render_routing(record).splitlines()

    # Assert
    assert "- `python` (p-1): B1, B2, A1" in lines
    assert "- p-1 (`python`), routed differently: B1" in lines


def test_render_should_list_the_composition_and_every_registered_reviewer():
    """Test the record as the consolidate phase carries it.

    Given:
        A re-review record with two reviewers, one routed seeded ids.
    When:
        render is called.
    Then:
        It should name the roles, the seeded document and, per role, its
        reviewers and their ids, leaving the round directives to the server.
    """
    # Arrange
    record = _record(
        seeded_document=".sdlc/reviews/issue-#7/review-1.md",
        round=2,
        seeded=[{"id": "B1", "severity": "blocking", "roles": ["python"]}, {"id": "A2", "severity": "advisory", "roles": ["python"]}],
    )
    record = register(
        record,
        [
            {"role": "python", "reviewer": "python-1"},
            {"role": "general-purpose", "reviewer": "general-purpose-1"},
        ],
        at=_AT,
    )

    # Act
    text = render(record)

    # Assert
    lines = text.splitlines()
    assert lines[0] == "Roles: general-purpose, python"
    assert not any(
        line.startswith(("Round token:", "Review document:", "Review metadata:", "Review round:"))
        for line in lines
    )
    assert "Seeded document: .sdlc/reviews/issue-#7/review-1.md" in lines
    assert lines[lines.index("Seeded document: .sdlc/reviews/issue-#7/review-1.md") + 1].startswith(
        "Registered reviewers (2), per role"
    )
    assert "- `python` (python-1): B1, A2" in lines
    assert "- `general-purpose` (general-purpose-1): none" in lines
    assert not any(line.startswith("Dispatch shortfall") for line in lines)


@pytest.mark.parametrize(
    ("record", "shortfall"),
    [
        (
            register(_record(reviewers_per_role=1), [{"role": "python", "reviewer": "p-1"}], at=_AT),
            "no reviewer registered for role(s) general-purpose; 1 reviewer(s) registered of the 1 × 2 = 2",
        ),
        (
            register(
                _record(reviewers_per_role=2, seeded=[{"id": "B4", "severity": "blocking", "roles": ["docs"]}]),
                [
                    {"role": "python", "reviewer": "p-1"},
                    {"role": "python", "reviewer": "p-2"},
                    {"role": "general-purpose", "reviewer": "gp-1"},
                    {"role": "general-purpose", "reviewer": "gp-2"},
                ],
                at=_AT,
            ),
            "seeded id(s) B4 were dispatched to no reviewer",
        ),
    ],
    ids=["missing-role", "unrouted-id"],
)
def test_render_should_report_a_dispatch_shortfall(record, shortfall):
    """Test a round short of its composition says so where step 8 reads it.

    Given:
        A two-role record with one reviewer registered, or a full one whose
        seeded id records a role nobody runs.
    When:
        render is called.
    Then:
        Its last line should be a Dispatch shortfall line naming the gap.
    """
    # Act
    last = render(record).splitlines()[-1]

    # Assert
    assert last.startswith("Dispatch shortfall:")
    assert shortfall in last


@pytest.mark.parametrize("line", ["**Round token:** `0123456789abcdef`", "**Round token:** 0123456789abcdef"])
def test_header_token_should_read_the_header_line(tmp_path, line):
    """Test the round token is read from the document header.

    Given:
        A document whose header carries the token line, backticked or not.
    When:
        header_token is called.
    Then:
        It should return the token.
    """
    # Arrange
    path = tmp_path / "review-1.md"
    path.write_text(f"# Review\n\n{line}\n\n## Tier 1 — Blocking\n")

    # Act & assert
    assert header_token(path) == "0123456789abcdef"


def test_header_token_should_ignore_a_token_line_below_the_tiers(tmp_path):
    """Test only the header can seal a round.

    Given:
        A document whose only token line sits inside Tier 1, as a finding
        quoting the template would carry it.
    When:
        header_token is called.
    Then:
        It should return None.
    """
    # Arrange
    path = tmp_path / "review-1.md"
    path.write_text("# Review\n\n## Tier 1 — Blocking\n\n**Round token:** `0123456789abcdef`\n")

    # Act & assert
    assert header_token(path) is None


def test_header_token_should_return_none_when_the_document_is_missing(tmp_path):
    """Test a missing document has no token.

    Given:
        A path with no file.
    When:
        header_token is called.
    Then:
        It should return None.
    """
    # Act & assert
    assert header_token(tmp_path / "review-1.md") is None


@settings(max_examples=50)
@given(st.text(alphabet="0123456789abcdef", min_size=16, max_size=16))
def test_header_token_should_read_back_the_template_line(token):
    """Test the template's header line round-trips any token.

    Given:
        Any 16-hex token.
    When:
        It is written on the template's `**Round token:**` line and read.
    Then:
        It should read back the same token.
    """
    with tempfile.TemporaryDirectory() as directory:
        # Arrange
        path = Path(directory) / "review-1.md"
        path.write_text(f"# Review\n\n**Round token:** `{token}`\n\n## Tier 1 — Blocking\n")

        # Act & assert
        assert header_token(path) == token


def test_records_for_should_return_an_unreadable_record_only_when_asked(tmp_path):
    """Test an unreadable record is a claim for the seal check only.

    Given:
        A dispatch directory holding one truncated round.json.
    When:
        records_for is called with and without ``unreadable``.
    Then:
        Only the ``unreadable`` call should return it, with an empty record.
    """
    # Arrange
    document = tmp_path / "review-1.md"
    path = tmp_path / "dispatch" / "0123456789abcdef" / "round.json"
    path.parent.mkdir(parents=True)
    path.write_text('{"token": "0123')

    # Act
    skipped = dispatch_record.records_for(document)
    claimed = dispatch_record.records_for(document, unreadable=True)

    # Assert
    assert skipped == []
    assert claimed == [(path, {})]


def test_records_for_should_return_only_the_records_naming_the_document(tmp_path):
    """Test which dispatch records belong to a round document.

    Given:
        Records beside the document for it and for another round, and an
        unreadable record.
    When:
        records_for is called with the document.
    Then:
        It should return only the record naming it.
    """
    # Arrange
    document = _document(tmp_path)
    mine = mint(tmp_path, at=_AT, document=document.as_posix())
    mint(tmp_path, at=_AT, document=(tmp_path / "review-1.2.md").as_posix())
    broken = record_path(tmp_path, "ffffffffffffffff")
    broken.parent.mkdir(parents=True)
    broken.write_text("not json")

    # Act
    found = records_for(document)

    # Assert
    assert [r["token"] for _, r in found] == [mine]
    assert [path for path, _ in found] == [record_path(tmp_path, mine)]


def test_release_should_leave_an_unreadable_record_on_disk(tmp_path):
    """Test release does not delete a record it cannot read.

    Given:
        A dispatch directory holding one truncated round.json.
    When:
        release is called for a document.
    Then:
        It should release nothing and leave the file on disk, since an
        unreadable record may name a different document.
    """
    # Arrange
    document = tmp_path / "review-1.md"
    path = tmp_path / "dispatch" / "0123456789abcdef" / "round.json"
    path.parent.mkdir(parents=True)
    path.write_text('{"token": "0123')

    # Act
    released = dispatch_record.release(document, by="conversion")

    # Assert
    assert released == []
    assert path.exists()


def test_release_should_return_the_released_paths_and_free_the_document(tmp_path):
    """Test releasing a path for a conversion.

    Given:
        An unfinalized round naming review-1.md.
    When:
        release is called for review-1.md by a conversion.
    Then:
        It should return the record's path, delete it, and a token-less
        document at that path should then pass check_sealed.
    """
    # Arrange
    document = _document(tmp_path)
    token = mint(tmp_path, at=_AT, document=document.as_posix())

    # Act
    released = release(document, by="conversion")

    # Assert
    assert released == [record_path(tmp_path, token)]
    assert records_for(document) == []
    check_sealed(document, {})


def test_release_should_leave_another_reviews_records_alone(tmp_path):
    """Test releasing one review's round never touches another review's records.

    Given:
        Review 1 and review 2 of one target, each with an unfinalized record
        for its own round-1.md, the same file name in different review
        directories.
    When:
        release is called for review 2's round-1.md.
    Then:
        Only review 2's record should be released; review 1's should still
        name its document.
    """
    # Arrange
    target = tmp_path / "issue-#7"
    first = target / "review-1" / "round-1.md"
    second = target / "review-2" / "round-1.md"
    kept = mint(first.parent, at=_AT, document=first.as_posix())
    dropped = mint(second.parent, at=_AT, document=second.as_posix())

    # Act
    released = release(second, by="conversion")

    # Assert
    assert released == [record_path(second.parent, dropped)]
    assert record_path(first.parent, kept).is_file()
    assert [path for path, _ in records_for(first)] == [record_path(first.parent, kept)]


def test_check_sealed_should_pass_a_round_minted_after_an_abandoned_one(tmp_path):
    """Test a round that re-takes an abandoned path seals as usual.

    Given:
        An abandoned round for review-1.md, then a new round minted for it,
        finalized, and the document written with the new round's token.
    When:
        check_sealed is called.
    Then:
        It should pass: the abandoned record no longer claims the document.
    """
    # Arrange
    document = tmp_path / "review-1.md"
    mint(tmp_path, at=_AT, document=document.as_posix())
    token = _minted(tmp_path, document, finalized=True)
    _document(tmp_path, token=token)

    # Act & assert
    check_sealed(document, {"round_token": token})


def test_check_sealed_should_pass_a_document_written_before_phases(tmp_path):
    """Test a round with no record and no metadata token reads as before.

    Given:
        A document no dispatch record names, with metadata lacking a token.
    When:
        check_sealed is called.
    Then:
        It should return without raising.
    """
    # Arrange
    document = _document(tmp_path)

    # Act & assert
    check_sealed(document, {"pass": 1})


def test_check_sealed_should_raise_when_the_header_has_no_token(tmp_path):
    """Test a phased round without its token line is refused.

    Given:
        A finalized dispatch record naming the document, and a header with
        no token line.
    When:
        check_sealed is called.
    Then:
        It should raise UnsealedRound saying the header has no token line.
    """
    # Arrange
    document = _document(tmp_path)
    _minted(tmp_path, document, finalized=True)

    # Act & assert
    with pytest.raises(UnsealedRound, match="has no `\\*\\*Round token:\\*\\*` line"):
        check_sealed(document, {})


def test_check_sealed_should_raise_when_the_token_was_never_finalized(tmp_path):
    """Test a round written without its finalize phase is refused.

    Given:
        A document whose header names a token whose record was consolidated
        at most, never finalized.
    When:
        check_sealed is called.
    Then:
        It should raise UnsealedRound naming the token.
    """
    # Arrange
    _document(tmp_path)
    token = _minted(tmp_path, tmp_path / "review-1.md")
    document = _document(tmp_path, token=token)

    # Act & assert
    with pytest.raises(UnsealedRound, match=f"{token} names no finalized dispatch record"):
        check_sealed(document, {})


def test_check_sealed_should_pass_a_sealed_round(tmp_path):
    """Test a round sealed by its finalized token reads.

    Given:
        A document whose header carries a finalized token for it, and
        metadata recording the same token.
    When:
        check_sealed is called.
    Then:
        It should return without raising.
    """
    # Arrange
    token = _minted(tmp_path, tmp_path / "review-1.md", finalized=True)
    document = _document(tmp_path, token=token)

    # Act & assert
    check_sealed(document, {"round_token": token})


def test_check_sealed_should_raise_when_the_metadata_token_differs(tmp_path):
    """Test the header and the metadata must agree on the round.

    Given:
        A document sealed by a finalized token, with metadata recording a
        different token.
    When:
        check_sealed is called.
    Then:
        It should raise UnsealedRound naming the mismatch.
    """
    # Arrange
    token = _minted(tmp_path, tmp_path / "review-1.md", finalized=True)
    document = _document(tmp_path, token=token)

    # Act & assert
    with pytest.raises(UnsealedRound, match="does not match the metadata's round_token"):
        check_sealed(document, {"round_token": "aaaaaaaaaaaaaaaa"})


def test_check_sealed_should_raise_when_only_the_metadata_records_a_token(tmp_path):
    """Test metadata alone marks a round as phased.

    Given:
        A document no record names, whose metadata records a round token,
        and whose header has none.
    When:
        check_sealed is called.
    Then:
        It should raise UnsealedRound.
    """
    # Arrange
    document = _document(tmp_path)

    # Act & assert
    with pytest.raises(UnsealedRound):
        check_sealed(document, {"round_token": "0123456789abcdef"})


def test_check_sealed_should_offer_the_finalized_token_when_only_the_header_line_is_missing(tmp_path):
    """Test a round that went through every phase may have its line added.

    Given:
        A finalized dispatch record naming the document, metadata recording
        its token, and a header with no token line.
    When:
        check_sealed is called.
    Then:
        The UnsealedRound it raises should carry that token as stampable.
    """
    # Arrange
    document = _document(tmp_path)
    token = _minted(tmp_path, document, finalized=True)

    # Act
    with pytest.raises(UnsealedRound) as raised:
        check_sealed(document, {"round_token": token})

    # Assert
    assert raised.value.stampable == token


@pytest.mark.parametrize("header", [False, True], ids=["no-header-line", "unfinalized-token"])
def test_check_sealed_should_offer_no_token_when_the_round_was_never_finalized(tmp_path, header):
    """Test a round written outside phases 2-3 cannot be stamped.

    Given:
        A dispatch record naming the document that was never finalized,
        and a header with no token line or with that record's token.
    When:
        check_sealed is called.
    Then:
        The UnsealedRound it raises should carry no stampable token.
    """
    # Arrange
    _document(tmp_path)
    token = _minted(tmp_path, tmp_path / "review-1.md")
    document = _document(tmp_path, token=token if header else None)

    # Act
    with pytest.raises(UnsealedRound) as raised:
        check_sealed(document, {})

    # Assert
    assert raised.value.stampable is None
