"""Tests for sdlc.overview — the findings overview page.

The chains are real round documents written under a temporary review
directory, which is no git repository, so every remediation diff falls back
to its note; `tests/integration/test_overview.py` renders over real
repositories. The machine's user name and hostname are patched to fixed
values, since `sanitize` reads them.
"""

from __future__ import annotations

import getpass
import html
import json
import re
import socket
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from overview_helpers import document, finding, graph, three_rounds, write_chain
from sdlc import facets, ledger, overview, pr_state

_USER = "tester"
_HOST = "tester-mbp.local"


@pytest.fixture(autouse=True)
def machine(mocker):
    """A fixed user name and hostname for `sanitize`."""
    mocker.patch.object(getpass, "getuser", return_value=_USER)
    mocker.patch.object(socket, "gethostname", return_value=_HOST)


@pytest.fixture
def reviews(tmp_path):
    """The review directory of issue 40, holding review 1's three rounds."""
    directory = tmp_path / ".sdlc/reviews/issue-#40"
    write_chain(directory, 1, three_rounds())
    return directory


@pytest.fixture
def chain(reviews, tmp_path):
    """Review 1's chain as `load` reads it with no ledger on disk."""
    return overview.load(reviews, 40, 1, tmp_path)


def _ledger_on_disk(reviews, tmp_path, rounds=None, **top):
    """Write the derived ledger, cut to ``rounds`` rounds and updated with ``top``, as `review-1/iterate.json`."""
    data = overview.derive(reviews, 40, 1, tmp_path)
    if rounds is not None:
        data["rounds"] = data["rounds"][:rounds]
    data.update(top)
    ledger.ledger_file(reviews, 1).write_text(json.dumps(data))
    return data


def _marks(page: str) -> list[str]:
    """Return every id any clickable mark on ``page`` names."""
    return [i for ids in re.findall(r'data-ids="([^"]*)"', page) for i in ids.split()]


def _decision(id, round, kind="churn", decision="accepted", rationale="The hunk is needed."):
    return {"kind": kind, "id": id, "decision": decision, "rationale": rationale,
            "round": round, "review": 1, "at": "2026-01-01T12:00:00Z"}


# ---------------------------------------------------------------------------
# derive and load
# ---------------------------------------------------------------------------


def test_derive_should_return_the_ledger_an_iterate_run_would_build_from_the_documents(reviews, tmp_path):
    """Test a review with no iterate run gets the ledger `ledger.build` writes.

    Given:
        Review 1's three round documents and no iterate state.
    When:
        derive is called.
    Then:
        It should return a schema-8 ledger with one round per document, in
        order, naming each document.
    """
    # Act
    derived = overview.derive(reviews, 40, 1, tmp_path)

    # Assert
    assert derived["schema"] == ledger.SCHEMA_VERSION == 9
    assert [r["round"] for r in derived["rounds"]] == [1, 2, 3]
    assert [Path(r["document"]).name for r in derived["rounds"]] == ["round-1.md", "round-2.md", "round-3.md"]


def test_load_should_derive_the_chain_from_the_documents_without_a_ledger(reviews, tmp_path):
    """Test a manual `--verify` chain renders from its round documents.

    Given:
        Review 1's rounds and no `review-1/iterate.json`.
    When:
        load is called.
    Then:
        It should mark the chain as drawn from the documents, with no round
        unfinished and nothing pending.
    """
    # Act
    chain = overview.load(reviews, 40, 1, tmp_path)

    # Assert
    assert chain["source"] == "documents"
    assert not any(r.get("unfinished") for r in chain["rounds"])
    assert "pending" not in chain


def test_load_should_raise_when_the_review_has_no_round(tmp_path):
    """Test a review with nothing on disk is refused rather than drawn empty.

    Given:
        An empty review directory and no ledger.
    When:
        load is called for review 1.
    Then:
        It should raise ValueError naming the review.
    """
    # Arrange
    directory = tmp_path / ".sdlc/reviews/issue-#40"
    directory.mkdir(parents=True)

    # Act & assert
    with pytest.raises(ValueError, match="review 1 has no round"):
        overview.load(directory, 40, 1, tmp_path)


def test_load_should_read_the_ledger_on_disk_when_there_is_one(reviews, tmp_path):
    """Test a recorded ledger is what the page draws.

    Given:
        A ledger on disk for all three rounds whose round 2 records a
        verdict the documents cannot.
    When:
        load is called.
    Then:
        It should mark the chain as drawn from the ledger and keep the
        recorded verdict.
    """
    # Arrange
    data = overview.derive(reviews, 40, 1, tmp_path)
    data["rounds"][1]["verdict"] = "continue"
    ledger.ledger_file(reviews, 1).write_text(json.dumps(data))

    # Act
    chain = overview.load(reviews, 40, 1, tmp_path)

    # Assert
    assert chain["source"] == "ledger"
    assert chain["rounds"][1]["verdict"] == "continue"


@pytest.mark.parametrize("content", ["not json", "[]", '{"rounds": []}'])
def test_load_should_derive_the_chain_when_the_ledger_is_unusable(reviews, tmp_path, content):
    """Test an unreadable or empty ledger falls back to the documents.

    Given:
        An `review-1/iterate.json` that is not JSON, not an object, or holds no
        round.
    When:
        load is called.
    Then:
        It should draw the chain from the documents.
    """
    # Arrange
    ledger.ledger_file(reviews, 1).write_text(content)

    # Act
    chain = overview.load(reviews, 40, 1, tmp_path)

    # Assert
    assert chain["source"] == "documents"
    assert len(chain["rounds"]) == 3


@pytest.mark.parametrize("content", ["not json", "[]", '{"rounds": "none"}'])
def test_write_should_say_the_ledger_could_not_be_read_when_it_is_corrupt(reviews, tmp_path, content):
    """Test a ledger that exists but cannot be read is not reported as absent.

    Given:
        An `review-1/iterate.json` that is not JSON, not an object, or whose rounds
        are not a list, beside review 1's round documents.
    When:
        write is called.
    Then:
        The page should be drawn from the round documents and say the
        ledger could not be read, and the notices should say so too.
    """
    # Arrange
    ledger.ledger_file(reviews, 1).write_text(content)

    # Act
    written, _, _, notices = overview.write(reviews, issue_number=40, review=1, top=tmp_path)

    # Assert
    page = written[0].read_text()
    assert "drawn from its round documents (the iterate ledger review-1/iterate.json could not be read)" in page
    assert notices == ["drawn from the round documents: the iterate ledger review-1/iterate.json could not be read"]


@pytest.mark.parametrize("ledger_text", [None, '{"rounds": []}'])
def test_write_should_not_call_an_absent_or_roundless_ledger_unreadable(reviews, tmp_path, ledger_text):
    """Test no ledger, or one holding no round yet, keeps the plain documents source.

    Given:
        Review 1's round documents with no `review-1/iterate.json`, or one that
        records no round.
    When:
        write is called.
    Then:
        The page should say it was drawn from the round documents with no
        iterate ledger, and there should be no notice.
    """
    # Arrange
    if ledger_text is not None:
        ledger.ledger_file(reviews, 1).write_text(ledger_text)

    # Act
    written, _, _, notices = overview.write(reviews, issue_number=40, review=1, top=tmp_path)

    # Assert
    assert "drawn from its round documents (no iterate ledger)" in written[0].read_text()
    assert notices == []


def test_write_should_disclose_how_often_an_ordinary_word_hostname_was_redacted(tmp_path, mocker):
    """Test the page and the notices say when the machine name rewrote ordinary text.

    Given:
        The hostname `main`, and a finding whose issue says `main` twice.
    When:
        write is called.
    Then:
        The finding's text should read `[host]`, and the page and the
        notices should say how many times the machine name was redacted.
    """
    # Arrange
    mocker.patch.object(socket, "gethostname", return_value="main")
    directory = tmp_path / ".sdlc/reviews/issue-#40"
    write_chain(directory, 1, [document([finding("B1", "Wrong value", issue="Merge main into main.")])])

    # Act
    written, _, _, notices = overview.write(directory, issue_number=40, review=1, top=tmp_path)

    # Assert
    page = written[0].read_text()
    (notice,) = notices
    count = int(re.search(r"redacted (\d+) times", notice).group(1))
    assert count >= 2
    assert notice == f'the machine name "[host]" was redacted {count} times; text matching it was replaced'
    assert f"{html.escape(notice)}." in page
    assert "Merge [host] into [host]." in page


def test_load_should_fill_what_an_older_schema_ledger_lacks_without_overwriting_it(reviews, tmp_path):
    """Test a ledger written before schema 8 still draws every view.

    Given:
        A ledger on disk whose rounds lack `outcomes`, `composition` and the
        findings' `title` / `reference` / `residue_of`, and whose round 2
        records a `new` list the documents would not give.
    When:
        load is called.
    Then:
        It should fill each missing field from the derived round of the
        same document and keep the recorded `new`.
    """
    # Arrange
    data = overview.derive(reviews, 40, 1, tmp_path)
    for record in data["rounds"]:
        for key in ("outcomes", "composition", "tokens_spent", "rejected_this_round"):
            record.pop(key)
        for facet in record["findings"].values():
            for key in ("title", "reference", "residue_of"):
                facet.pop(key)
    data["rounds"][1]["new"] = ["A2"]
    ledger.ledger_file(reviews, 1).write_text(json.dumps(data))

    # Act
    chain = overview.load(reviews, 40, 1, tmp_path)

    # Assert
    second = chain["rounds"][1]
    assert second["outcomes"] == {"A1": "carried", "B1": "closed", "I1": "rejected"}
    assert second["composition"] == {"roles": ["general-purpose", "python"], "reviewers_per_role": 1}
    assert second["findings"]["A2"]["residue_of"] == ["B1"]
    assert second["findings"]["A2"]["title"] == "Left behind"
    assert second["new"] == ["A2"]


def test_load_should_append_a_round_the_ledger_has_not_recorded_as_unfinished(reviews, tmp_path):
    """Test a review written but not yet folded into the ledger is drawn, marked unfinished.

    Given:
        A ledger on disk recording rounds 1 and 2, and round 3's document
        already written.
    When:
        load is called.
    Then:
        It should append round 3 with `unfinished: "unrecorded"` and leave
        the recorded rounds as they were.
    """
    # Arrange
    _ledger_on_disk(reviews, tmp_path, rounds=2)

    # Act
    chain = overview.load(reviews, 40, 1, tmp_path)

    # Assert
    assert [(r["round"], r.get("unfinished")) for r in chain["rounds"]] == [(1, None), (2, None), (3, "unrecorded")]


@pytest.mark.parametrize(
    "status, verdict, expected",
    [("running", "continue", "remediating"), ("finished", "continue", None), ("running", "stop", None)],
)
def test_load_should_mark_a_running_loop_remediating_only_after_a_continue(reviews, tmp_path, status, verdict, expected):
    """Test a remediation in progress is marked as a pending round.

    Given:
        A ledger recording all three rounds, with the run's status and the
        last round's verdict varied.
    When:
        load is called.
    Then:
        It should set `pending: "remediating"` only for a running loop whose
        last verdict is `continue`.
    """
    # Arrange
    data = overview.derive(reviews, 40, 1, tmp_path)
    data["rounds"][-1]["verdict"] = verdict
    data["resume"] = {"status": status}
    ledger.ledger_file(reviews, 1).write_text(json.dumps(data))

    # Act
    chain = overview.load(reviews, 40, 1, tmp_path)

    # Assert
    assert chain.get("pending") == expected


def test_load_should_not_mark_a_remediation_pending_behind_an_unrecorded_round(reviews, tmp_path):
    """Test an unfinished round takes precedence over a pending remediation.

    Given:
        A running ledger whose last recorded round (2) ended `continue`, and
        round 3's document already written.
    When:
        load is called.
    Then:
        Round 3 should be drawn unfinished and no further round pending.
    """
    # Arrange
    data = overview.derive(reviews, 40, 1, tmp_path)
    data["rounds"] = data["rounds"][:2]
    data["rounds"][-1]["verdict"] = "continue"
    data["resume"] = {"status": "running"}
    ledger.ledger_file(reviews, 1).write_text(json.dumps(data))

    # Act
    chain = overview.load(reviews, 40, 1, tmp_path)

    # Assert
    assert chain["rounds"][-1]["unfinished"] == "unrecorded"
    assert "pending" not in chain


def test_load_should_resolve_a_missing_subsystem_from_the_config_map(reviews, tmp_path):
    """Test a finding with no Subsystem line is grouped by the config's `subsystems` map.

    Given:
        Findings written with no Subsystem line, and a map sending
        `src/app.py` to `engine`.
    When:
        load is called with that map.
    Then:
        Findings on `src/app.py` should be `engine`, others fall back to
        their top-level directory.
    """
    # Act
    chain = overview.load(reviews, 40, 1, tmp_path, {"src/app.py": "engine"})

    # Assert
    findings = chain["rounds"][1]["findings"]
    assert findings["A1"]["subsystem"] == "engine"
    assert findings["B2"]["subsystem"] == "src"


def test_load_should_keep_a_subsystem_the_finding_was_written_with(tmp_path):
    """Test a written Subsystem line is not overridden by the config map.

    Given:
        A one-round review whose finding carries `**Subsystem:** parser`.
    When:
        load is called with a map that would resolve it otherwise.
    Then:
        It should keep `parser`.
    """
    # Arrange
    directory = tmp_path / "r"
    write_chain(directory, 1, [document([finding("B1", subsystem="parser")])])

    # Act
    chain = overview.load(directory, 40, 1, tmp_path, {"src/**": "engine"})

    # Assert
    assert chain["rounds"][0]["findings"]["B1"]["subsystem"] == "parser"


# ---------------------------------------------------------------------------
# inflow, boundaries, summary_lines
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "facet, first_round, expected",
    [
        ({"origin": "regression of B1@1 (abc)", "residue_of": ["B1"]}, False, "regression"),
        ({"origin": "latent"}, False, "latent"),
        ({"origin": "undetermined"}, False, "undetermined"),
        ({"origin": None}, True, "baseline"),
        ({"origin": "latent"}, True, "latent"),
        ({"origin": None, "residue_of": ["B1"]}, False, "stated"),
        ({"origin": None, "residue_of": []}, False, "unrecorded"),
        ({}, False, "unrecorded"),
    ],
)
def test_inflow_should_prefer_an_established_origin_to_a_stated_residue(facet, first_round, expected):
    """Test where a new finding came from, with the established relation ahead of the stated one.

    Given:
        A finding's facets with or without an origin and a residue, in round
        1 or a later round.
    When:
        inflow is called.
    Then:
        It should return the established origin when there is one, else
        `baseline` in round 1, `stated` for a residue, and `unrecorded`.
    """
    # Act & assert
    assert overview.inflow(facet, first_round) == expected


@settings(max_examples=200, deadline=None)
@given(origin=st.none() | st.text(), residue=st.lists(st.text()), first=st.booleans())
def test_inflow_should_always_return_one_of_the_inflows(origin, residue, first):
    """Test every facet reads as a known inflow.

    Given:
        Any origin text or none, any residue list, in round 1 or later.
    When:
        inflow is called.
    Then:
        It should return a member of `INFLOWS`.
    """
    # Act
    found = overview.inflow({"origin": origin, "residue_of": residue}, first)

    # Assert
    assert found in overview.INFLOWS


def test_boundaries_should_fall_where_roles_changed(chain):
    """Test a change of roles between rounds is a boundary.

    Given:
        The three-round chain, whose round 2 adds the `python` role.
    When:
        boundaries is called.
    Then:
        It should place one boundary before round 2 naming both role lists.
    """
    # Act
    edges = overview.boundaries(chain)

    # Assert
    assert edges == {1: ["roles general-purpose → general-purpose, python"]}


def _composed(*compositions, reverts=()):
    rounds = [
        {"round": k, "findings": {}, "composition": c, "reverts": []} for k, c in enumerate(compositions, start=1)
    ]
    for index, finding_id in reverts:
        rounds[index]["reverts"].append({"finding": finding_id, "commit": "1" * 40})
    return {"rounds": rounds}


def test_boundaries_should_fall_where_reviewers_per_role_changed_and_after_a_revert():
    """Test a change of reviewers per role and a revert are each a boundary.

    Given:
        Three rounds whose reviewers per role go 1 → 3, and whose round 2
        recorded a revert of B1's remediation.
    When:
        boundaries is called.
    Then:
        It should place a boundary before round 2 for the reviewers and
        before round 3, the round that reviews the reverted code, for the
        revert.
    """
    # Arrange
    chain = _composed(
        {"roles": ["a"], "reviewers_per_role": 1},
        {"roles": ["a"], "reviewers_per_role": 3},
        {"roles": ["a"], "reviewers_per_role": 3},
        reverts=[(1, "B1")],
    )

    # Act
    edges = overview.boundaries(chain)

    # Assert
    assert edges == {1: ["reviewers per role 1 → 3"], 2: ["reverted the remediation of B1"]}


def test_boundaries_should_key_a_revert_on_the_last_round_before_the_round_to_come():
    """Test a revert recorded on the last round of a running chain is still a boundary.

    Given:
        Two rounds, the second recording a revert of B1's remediation.
    When:
        boundaries is called, and the page is rendered.
    Then:
        The boundary should be keyed past the last round, and the page's
        boundary note should list it before round 3.
    """
    # Arrange
    chain = _composed({"roles": ["a"], "reviewers_per_role": 1}, {"roles": ["a"], "reviewers_per_role": 1}, reverts=[(1, "B1")])
    chain["review"] = 1

    # Act
    edges = overview.boundaries(chain)
    page = overview.render(chain)

    # Assert
    assert edges == {2: ["reverted the remediation of B1"]}
    assert "<li>Before round 3: reverted the remediation of B1</li>" in page


@pytest.mark.parametrize(
    "before, after",
    [
        ({"roles": [], "reviewers_per_role": None}, {"roles": ["a"], "reviewers_per_role": 3}),
        ({}, {"roles": ["a"], "reviewers_per_role": 3}),
        ({"roles": ["b", "a"], "reviewers_per_role": 2}, {"roles": ["a", "b"], "reviewers_per_role": 2}),
    ],
)
def test_boundaries_should_draw_none_when_a_side_is_unknown_or_nothing_changed(before, after):
    """Test only a change both rounds record is a boundary.

    Given:
        Two rounds where one side's composition is unknown, or the roles
        differ only in order.
    When:
        boundaries is called.
    Then:
        It should return no boundary.
    """
    # Act & assert
    assert overview.boundaries(_composed(before, after)) == {}


def test_boundaries_should_fall_before_a_control_round(chain):
    """Test a same-code control round is set apart from the round before it.

    Given:
        The chain whose round 3 is a control round.
    When:
        boundaries is called.
    Then:
        A boundary should fall before round 3, giving the control reason.
    """
    # Arrange
    chain["rounds"][2]["control"] = True

    # Act
    edges = overview.boundaries(chain)

    # Assert
    assert edges[2] == [overview.CONTROL_REASON]


def test_summary_lines_should_give_one_line_per_round(chain):
    """Test the tool's reply carries one line per round with its counts.

    Given:
        The three-round chain.
    When:
        summary_lines is called.
    Then:
        It should give each round's open counts by tier and what it did.
    """
    # Act
    lines = overview.summary_lines(chain)

    # Assert
    assert lines == [
        "round 1: 3 open (1 blocking, 1 advisory, 1 incidental), baseline, 0 closed, 0 rejected, 0 carried",
        "round 2: 3 open (1 blocking, 2 advisory), 2 new, 1 closed, 1 rejected, 1 carried",
        "round 3: 1 open (1 advisory), 0 new, 2 closed, 0 rejected, 1 carried",
    ]


def test_summary_lines_should_name_reverts_vanished_tokens_and_unfinished_rounds(chain):
    """Test the optional parts of a round's line appear only when there is something to say.

    Given:
        The chain with round 3 reverting A2, a finding vanishing, a known
        token spend, round 3 unfinished and a remediation pending.
    When:
        summary_lines is called.
    Then:
        Round 3's line should name the revert, the vanished finding, the
        tokens and that it is unfinished, and a last line the pending
        round.
    """
    # Arrange
    third = chain["rounds"][2]
    third["outcomes"] = {"A1": "carried", "A2": "reverted", "B2": "vanished"}
    third["tokens_spent"] = 12_345
    third["unfinished"] = "unrecorded"
    chain["pending"] = "remediating"

    # Act
    lines = overview.summary_lines(chain)

    # Assert
    assert lines[2] == (
        "round 3: 1 open (1 advisory), 0 new, 0 closed, 0 rejected, 1 carried, 1 reverted, 1 vanished, "
        "12,345 tokens (unfinished: not yet recorded by the loop)"
    )
    assert lines[3] == "round 4: remediation in progress (unfinished)"


def test_summary_lines_should_name_a_control_round(chain):
    """Test a control round's line says it reviewed the same code again.

    Given:
        The chain whose round 3, which closes A2 and B2, is a control round.
    When:
        summary_lines is called.
    Then:
        Round 3's line should name it a control round.
    """
    # Arrange
    chain["rounds"][2]["control"] = True

    # Act
    lines = overview.summary_lines(chain)

    # Assert
    assert lines[2].startswith("round 3 (control: the same code reviewed again): ")


def test_auto_accepted_at_should_return_the_decisions_made_after_a_records_loop_round(chain):
    """Test a round's hands-off decisions are those made after its loop round.

    Given:
        Decisions made after loop rounds 1, 2 and 2.
    When:
        auto_accepted_at is called with round 2's record and with a record
        naming only its round.
    Then:
        Both should return the two round-2 decisions, in the order made.
    """
    # Arrange
    chain["auto_accepted"] = [_decision("A1", 1), _decision("B2", 2), _decision("A1", 2)]

    # Act
    from_record = overview.auto_accepted_at(chain, chain["rounds"][1])
    from_round = overview.auto_accepted_at(chain, {"round": 2})

    # Assert
    assert from_record == chain["auto_accepted"][1:]
    assert from_round == chain["auto_accepted"][1:]


@pytest.mark.parametrize("flag", [("control", True), ("unfinished", "unrecorded")])
def test_auto_accepted_at_should_return_none_for_a_control_or_unfinished_round(chain, flag):
    """Test a control or unfinished round carries no hands-off decision.

    Given:
        Decisions made after loop rounds 1 and 2, and round 2 marked a
        control round or unfinished.
    When:
        auto_accepted_at is called with round 2's record.
    Then:
        It should return no decision.
    """
    # Arrange
    chain["auto_accepted"] = [_decision("A1", 1), _decision("B2", 2), _decision("A1", 2)]
    key, value = flag
    chain["rounds"][1][key] = value

    # Act
    decided = overview.auto_accepted_at(chain, chain["rounds"][1])

    # Assert
    assert decided == []


def test_summary_lines_should_count_each_rounds_auto_accepted_decisions(chain):
    """Test a round's summary line counts the hands-off decisions made after it.

    Given:
        One decision made after round 1 and two after round 2.
    When:
        summary_lines is called, then again with round 2 unfinished.
    Then:
        Rounds 1 and 2 should end with their counts and round 3 name none;
        the unfinished round 2 should name no count and end with its
        unfinished tail.
    """
    # Arrange
    chain["auto_accepted"] = [_decision("A1", 1), _decision("B2", 2), _decision("A1", 2)]

    # Act
    lines = overview.summary_lines(chain)
    chain["rounds"][1]["unfinished"] = "unrecorded"
    unfinished = overview.summary_lines(chain)

    # Assert
    assert lines[0].endswith(", 1 auto-accepted")
    assert lines[1].endswith(", 2 auto-accepted")
    assert "auto-accepted" not in lines[2]
    assert "auto-accepted" not in unfinished[1]
    assert unfinished[1].endswith(" (unfinished: not yet recorded by the loop)")


def test_summary_lines_should_return_lines_the_prose_check_refuses():
    """Test a `summary_lines` line cannot be typed into the summary's prose.

    Given:
        A two-round chain.
    When:
        summary_lines is called and each line is checked with
        `ledger.prose_problems`.
    Then:
        Every line should be refused as typing a count, which is why the
        iterate skill prints them outside `prose`.
    """
    # Arrange
    finding = {"severity": "blocking"}
    chain = {
        "rounds": [
            {"round": 1, "findings": {"B1": finding}, "new": [], "outcomes": {}},
            {"round": 2, "findings": {"B1": finding}, "new": [], "outcomes": {"B1": "carried"}},
        ]
    }

    # Act
    lines = overview.summary_lines(chain)
    problems = [ledger.prose_problems(line) for line in lines]

    # Assert
    assert len(lines) == 2
    assert all(problems)


# ---------------------------------------------------------------------------
# The views
# ---------------------------------------------------------------------------


def test_alluvial_should_draw_every_flow_with_its_findings(chain):
    """Test the alluvial chart links each finding from its tier to its fate.

    Given:
        The three-round chain.
    When:
        alluvial is called.
    Then:
        Every finding of the chain should be clickable, every mark should
        carry hover detail, and the closed, rejected and inflow nodes
        should be labelled.
    """
    # Act
    svg = overview.alluvial(chain)

    # Assert
    assert set(_marks(svg)) == {"B1", "A1", "I1", "A2", "B2"}
    assert svg.count("<path") == svg.count("</title></path>")
    for label in ("closed", "rejected", "regression", "stated"):
        assert f">{label} " in svg


def test_alluvial_should_draw_a_flow_carrying_an_uncertain_disposition_as_uncertain(chain):
    """Test a closure that rested on a split is visibly weaker than a unanimous one.

    Given:
        The chain, whose round 2 closed B1 on a split and round 3 closed A2
        unanimously.
    When:
        alluvial is called.
    Then:
        The flow carrying B1 should be `uncertain` and name the agreement;
        the one carrying only A2 should not.
    """
    # Act
    svg = overview.alluvial(chain)

    # Assert
    flows = {m.group(2): m.group(1) for m in re.finditer(r'<path class="([^"]+)"[^>]*data-ids="([^"]+)"', svg)}
    assert flows["B1"] == "link uncertain"
    assert flows["A2"] == "link"
    assert "disposition agreement: B1 split" in svg


def test_alluvial_should_split_a_band_into_its_unanimous_and_its_uncertain_share():
    """Test the uncertainty mark sits on the dispositions it describes, not the whole band.

    Given:
        A band of two closures from round 1's blocking tier, B1 closed
        unanimously and B2 on a split.
    When:
        alluvial is called.
    Then:
        The band should be drawn as two paths, only B2's `uncertain`.
    """
    # Arrange
    facet = {"severity": "blocking"}
    chain = {
        "rounds": [
            {"round": 1, "findings": {"B1": dict(facet), "B2": dict(facet)}},
            {
                "round": 2,
                "findings": {},
                "new": [],
                "outcomes": {"B1": "closed", "B2": "closed"},
                "dispositions": {"B1": {"agreement": "unanimous"}, "B2": {"agreement": "split"}},
            },
        ]
    }

    # Act
    svg = overview.alluvial(chain)

    # Assert
    flows = re.findall(r'<path class="([^"]+)"[^>]*data-ids="([^"]+)"', svg)
    assert flows == [("link", "B1"), ("link uncertain", "B2")]


def test_alluvial_should_draw_a_column_for_a_remediation_in_progress(chain):
    """Test the headline chart marks a running round, as the other per-round views do.

    Given:
        The chain with a remediation pending.
    When:
        alluvial is called.
    Then:
        It should label a trailing round 4 as remediating and draw it
        `unfinished`.
    """
    # Arrange
    chain["pending"] = "remediating"

    # Act
    svg = overview.alluvial(chain, overview.boundaries(chain))

    # Assert
    assert "Round 4 (remediation in progress)" in svg
    assert '<rect class="unfinished"' in svg


def test_alluvial_should_draw_the_boundaries_and_label_an_unfinished_round(chain):
    """Test the chart carries the boundary and the unfinished mark.

    Given:
        The chain with its boundary before round 2 and round 3 unfinished.
    When:
        alluvial is called with the boundaries.
    Then:
        It should draw a dashed boundary titled with its reason, label round
        3 unfinished and draw its nodes `unfinished`.
    """
    # Arrange
    chain["rounds"][2]["unfinished"] = "unrecorded"

    # Act
    svg = overview.alluvial(chain, overview.boundaries(chain))

    # Assert
    assert re.search(r'<line class="boundary"[^>]*><title>roles general-purpose → general-purpose, python</title></line>', svg)
    assert "Round 3 (unfinished)" in svg
    assert '<rect class="unfinished"' in svg


def test_alluvial_should_say_so_when_there_are_no_findings():
    """Test an empty chain draws a sentence, not an empty chart.

    Given:
        A one-round chain with no finding.
    When:
        alluvial is called.
    Then:
        It should say there are no findings.
    """
    # Act & assert
    assert overview.alluvial({"rounds": [{"round": 1, "findings": {}}]}) == "<p>No findings.</p>"


def _reopened_chain() -> dict:
    """Three rounds in which B1 is open, closed, then open again."""
    facet = {"severity": "blocking"}
    return {
        "rounds": [
            {"round": 1, "findings": {"B1": dict(facet)}},
            {"round": 2, "findings": {}, "new": [], "outcomes": {"B1": "closed"}},
            {"round": 3, "findings": {"B1": dict(facet)}, "new": [], "outcomes": {}},
        ]
    }


def test_alluvial_should_draw_a_reopened_finding_from_a_reopened_inflow():
    """Test a finding open again after a round it was closed in has a source band.

    Given:
        Rounds in which B1 is open, closed, then open again under its old
        id, so it is not new in round 3.
    When:
        alluvial is called.
    Then:
        Round 3's blocking node should be fed by a `reopened` band holding
        B1.
    """
    # Act
    svg = overview.alluvial(_reopened_chain())

    # Assert
    assert re.search(r'<path class="link"[^>]*data-ids="B1"><title>reopened → blocking: 1 \(B1\)</title>', svg)


def test_origin_bars_should_stack_each_rounds_findings_by_origin(chain):
    """Test the stacked bars split each round's open findings by where they came from.

    Given:
        The three-round chain.
    When:
        origin_bars is called.
    Then:
        Round 2 should stack one regression, one stated and one baseline
        finding, each clickable and titled.
    """
    # Act
    svg = overview.origin_bars(chain)

    # Assert
    assert "Round 2: 1 regression (B2)" in svg
    assert "Round 2: 1 stated (A2)" in svg
    assert "Round 2: 1 baseline (A1)" in svg


def test_origin_bars_should_draw_a_pending_round_and_the_boundaries(chain):
    """Test the bars show a remediation in progress and where the reviewers changed.

    Given:
        The chain with a remediation pending.
    When:
        origin_bars is called with the boundaries.
    Then:
        It should draw an unfinished R4 column and a boundary titled with
        its reason.
    """
    # Arrange
    chain["pending"] = "remediating"

    # Act
    svg = overview.origin_bars(chain, overview.boundaries(chain))

    # Assert
    assert "Round 4: remediation in progress" in svg and "R4…" in svg
    assert re.search(r'<line class="boundary"[^>]*><title>roles general-purpose → general-purpose, python</title></line>', svg)


def test_origin_bars_should_stack_a_reopened_finding_as_reopened():
    """Test the bars stack a reopened finding by the inflow it last entered by.

    Given:
        Rounds in which B1 is open, closed, then open again.
    When:
        origin_bars is called.
    Then:
        Round 1 should stack B1 as baseline and round 3 as reopened.
    """
    # Act
    svg = overview.origin_bars(_reopened_chain())

    # Assert
    assert "Round 1: 1 baseline (B1)" in svg
    assert "Round 3: 1 reopened (B1)" in svg


def test_distinct_should_return_each_finding_once_with_its_last_facets(chain):
    """Test the chain's distinct findings are keyed once, with their latest facets.

    Given:
        The three-round chain, where A1 is open in every round.
    When:
        distinct is called.
    Then:
        It should return the five findings, A1 with round 3's facets.
    """
    # Act
    found = overview.distinct(chain)

    # Assert
    assert sorted(found) == ["A1", "A2", "B1", "B2", "I1"]
    assert found["A1"] is chain["rounds"][2]["findings"]["A1"]


def test_heatmap_should_count_distinct_findings_by_subsystem_and_nature(chain):
    """Test each heatmap cell counts the chain's distinct findings once.

    Given:
        The three-round chain, with three `correctness` findings under
        `src` and one `docs-drift` under `docs`.
    When:
        heatmap is called.
    Then:
        It should title the `src` × `correctness` cell with its three ids
        and the empty cells with zero.
    """
    # Act
    svg = overview.heatmap(chain)

    # Assert
    assert "src × correctness: 3 (B1, B2, A2)" in svg
    assert "docs × docs-drift: 1 (I1)" in svg
    assert "docs × correctness: 0" in svg


def test_heatmap_should_let_the_pointer_through_its_numerals(chain):
    """Test a heatmap numeral never hides the hover of the cell beneath it.

    Given:
        The three-round chain.
    When:
        heatmap is called.
    Then:
        Every numeral should let the pointer through to its titled cell.
    """
    # Act
    heat = overview.heatmap(chain)

    # Assert
    numerals = re.findall(r"<text x=[^>]*>\d+</text>", heat)
    assert numerals and all("pointer-events:none" in n for n in numerals)


def test_causal_edges_should_return_established_then_stated_edges(chain):
    """Test the causal graph's edges carry their basis.

    Given:
        The chain, where B2 is an established regression of B1 and A2 a
        stated residue of B1.
    When:
        causal_edges is called.
    Then:
        It should return the established edge first, then the stated one.
    """
    # Act & assert
    assert overview.causal_edges(chain) == [("B1", "B2", "established"), ("B1", "A2", "stated")]


def test_causal_graph_should_draw_stated_edges_dashed_and_established_ones_solid(chain):
    """Test the two relations are drawn differently.

    Given:
        The chain with one established and one stated edge.
    When:
        causal_graph is called.
    Then:
        The stated edge should be dashed and the established one not.
    """
    # Act
    svg = overview.causal_graph(chain)

    # Assert
    edges = re.findall(r"<path d=[^>]*>", svg)
    stated = next(e for e in edges if 'data-ids="B1 A2"' in e)
    established = next(e for e in edges if 'data-ids="B1 B2"' in e)
    assert "stroke-dasharray" in stated
    assert "stroke-dasharray" not in established


def test_causal_graph_should_draw_the_boundaries_between_its_round_columns(chain):
    """Test the causal graph, laid out per round, carries the boundaries.

    Given:
        The chain, whose roles change before round 2.
    When:
        causal_graph is called with the boundaries.
    Then:
        It should draw a dashed boundary titled with the reason.
    """
    # Act
    svg = overview.causal_graph(chain, overview.boundaries(chain))

    # Assert
    assert re.search(r'<line class="boundary"[^>]*><title>roles general-purpose → general-purpose, python</title></line>', svg)


def test_causal_graph_should_title_every_node_label(chain):
    """Test a causal-graph node label carries its own hover detail.

    Given:
        The three-round chain, whose B2 is a regression of B1.
    When:
        causal_graph is called.
    Then:
        Every node label should carry a title.
    """
    # Act
    causal = overview.causal_graph(chain)

    # Assert
    labels = re.findall(r"<text x=[^>]*data-ids=[^>]*>.*?</text>", causal)
    assert labels and all("<title>" in label for label in labels)


def test_causal_graph_should_draw_no_remediating_column(chain):
    """Test the causal graph shows only the recorded rounds of a running chain.

    Given:
        The three-round chain with a remediation pending.
    When:
        causal_graph is called.
    Then:
        It should draw a column for each recorded round and none for the
        remediation in progress.
    """
    # Arrange
    chain["pending"] = "remediating"

    # Act
    svg = overview.causal_graph(chain)

    # Assert
    assert "Round 3" in svg
    assert "Round 4" not in svg and "R4" not in svg


def test_causal_graph_should_say_so_when_no_edge_exists(tmp_path):
    """Test a chain with no regression draws a sentence.

    Given:
        A one-round chain.
    When:
        causal_graph is called.
    Then:
        It should say no edge was established or stated.
    """
    # Arrange
    directory = tmp_path / "r"
    write_chain(directory, 1, [document([finding("B1")])])
    chain = overview.load(directory, 40, 1, tmp_path)

    # Act & assert
    assert "No remediation → regression edge" in overview.causal_graph(chain)


def test_timeline_should_show_each_findings_tier_and_fate_per_round(chain):
    """Test the timeline table holds a row per finding and a cell per round.

    Given:
        The three-round chain.
    When:
        timeline is called.
    Then:
        B1's row should be blocking in round 1 and closed in round 2; I1's
        rejected in round 2; every row should name the finding's origin.
    """
    # Act
    table = overview.timeline(chain)

    # Assert
    b1 = re.search(r'<tr data-ids="B1">.*?</tr>', table).group(0)
    i1 = re.search(r'<tr data-ids="I1">.*?</tr>', table).group(0)
    b2 = re.search(r'<tr data-ids="B2">.*?</tr>', table).group(0)
    assert 'title="Round 1: blocking"' in b1 and "Round 2: closed" in b1
    assert "Round 2: rejected" in i1
    assert '<td title="origin">regression</td>' in b2


@pytest.mark.parametrize(
    "finding_id, round_label, mark",
    [("B1", "Round 2: closed", "?"), ("A1", "Round 2: advisory", "~"), ("B2", "Round 3: closed", "!")],
)
def test_timeline_should_mark_a_disposition_the_reviewers_did_not_agree_on(chain, finding_id, round_label, mark):
    """Test a majority, split or missing agreement is outlined and marked.

    Given:
        The chain, whose dispositions are split (B1), majority (A1) and
        missing (B2).
    When:
        timeline is called.
    Then:
        Each such cell should carry its agreement class and superscript
        mark.
    """
    # Act
    table = overview.timeline(chain)

    # Assert
    cell = re.search(rf'<td class="([^"]*)"[^>]*data-ids="{finding_id}" title="{round_label}[^"]*">[^<]*(<sup>.</sup>)?', table)
    assert cell is not None
    assert "agree-" in cell.group(1)
    assert cell.group(2) == f"<sup>{mark}</sup>"


def test_timeline_should_draw_no_mark_for_a_unanimous_disposition(chain):
    """Test a unanimous disposition draws nothing.

    Given:
        The chain, whose round 3 closed A2 unanimously.
    When:
        timeline is called.
    Then:
        A2's round-3 cell should have no agreement class and no mark.
    """
    # Act
    table = overview.timeline(chain)

    # Assert
    cell = re.search(r'<td class="([^"]*)" data-ids="A2" title="Round 3: closed[^"]*">([^<]*)</td>', table)
    assert cell is not None and "agree-" not in cell.group(1)
    assert "agreement unanimous" in table


def test_timeline_should_carry_the_boundary_the_unfinished_round_and_the_pending_column(chain):
    """Test the table view carries everything the charts mark per round.

    Given:
        The chain with round 3 unfinished and a remediation pending.
    When:
        timeline is called with the boundaries.
    Then:
        Round 2's header should be a boundary, round 3's marked unfinished,
        and a pending R4 column added.
    """
    # Arrange
    chain["rounds"][2]["unfinished"] = "unrecorded"
    chain["pending"] = "remediating"

    # Act
    table = overview.timeline(chain, overview.boundaries(chain))

    # Assert
    assert '<th class="boundary" title="Round 2: roles' in table
    assert '<th class="unfinished" title="Round 3 (unfinished: not yet recorded by the loop)">R3*</th>' in table
    assert "R4…" in table


def test_timeline_should_label_a_control_round_column(chain):
    """Test a control round's column header names it a control round.

    Given:
        The chain whose round 3 is a control round.
    When:
        timeline is called with the boundaries.
    Then:
        Round 3's header should be a boundary titled and labelled as a
        control round.
    """
    # Arrange
    chain["rounds"][2]["control"] = True

    # Act
    table = overview.timeline(chain, overview.boundaries(chain))

    # Assert
    assert re.search(r'<th class="boundary" title="Round 3: [^"]*control round[^"]*">R3 ctl</th>', table)


def test_timeline_should_mark_a_cell_a_decision_was_made_on(chain):
    """Test the cell of a finding a hands-off decision was made on is marked.

    Given:
        A churn decision on A1 made after round 1.
    When:
        timeline is called.
    Then:
        A1's round-1 cell should carry the auto class, the decision and its
        rationale in its title and the <sup>A</sup> mark, and no other cell
        the mark.
    """
    # Arrange
    chain["auto_accepted"] = [_decision("A1", 1, rationale="Needed for the fix.")]

    # Act
    table = overview.timeline(chain)

    # Assert
    assert re.search(
        r'<td class="[^"]*\bauto\b[^"]*"[^>]*data-ids="A1" title="Round 1: advisory[^"]*'
        r'auto-accepted churn: accepted — Needed for the fix\.[^"]*">A<sup>A</sup></td>',
        table,
    )
    assert table.count("<sup>A</sup>") == 1


def test_timeline_should_mark_an_outcome_cell_after_any_agreement_mark(chain):
    """Test the hands-off mark follows a cell's disagreement mark.

    Given:
        A confirm decision on B1, which round 2 closed on a split, made
        after round 2.
    When:
        timeline is called.
    Then:
        B1's round-2 cell should read closed, the split mark, then the
        hands-off mark, and its title name the decision.
    """
    # Arrange
    chain["auto_accepted"] = [_decision("B1", 2, kind="confirm", decision="confirmed")]

    # Act
    table = overview.timeline(chain)

    # Assert
    cell = re.search(r'<td [^>]*data-ids="B1" title="Round 2: ([^"]*)">([^<]*(?:<sup>[^<]*</sup>)*)</td>', table)
    assert cell is not None
    assert cell.group(2) == "closed<sup>?</sup><sup>A</sup>"
    assert "auto-accepted confirm: confirmed" in cell.group(1)


@pytest.mark.parametrize("decisions", [None, [_decision("abc1234", 1, kind="scope")]])
def test_timeline_should_draw_no_auto_accept_mark_without_a_decision(chain, decisions):
    """Test the timeline marks nothing when no decision names a finding.

    Given:
        A chain without decisions, or one whose only decision names a
        commit rather than a finding.
    When:
        timeline is called.
    Then:
        No cell should carry the hands-off mark or the auto class.
    """
    # Arrange
    if decisions is not None:
        chain["auto_accepted"] = decisions

    # Act
    table = overview.timeline(chain)

    # Assert
    assert "<sup>A</sup>" not in table
    assert not any(re.search(r"\bauto\b", c) for c in re.findall(r'<td class="([^"]*)"', table))


def test_timeline_should_escape_a_decisions_rationale_in_its_tooltip(chain):
    """Test a decision's rationale cannot inject markup through a cell's title.

    Given:
        A decision on A1 whose rationale is an HTML tag with an attribute.
    When:
        timeline is called.
    Then:
        The raw tag should be absent and its escaped form present.
    """
    # Arrange
    chain["auto_accepted"] = [_decision("A1", 1, rationale='<b onmouseover="x">')]

    # Act
    table = overview.timeline(chain)

    # Assert
    assert "<b onmouseover" not in table
    assert "&lt;b onmouseover=&quot;x&quot;&gt;" in table


def test_layer_table_should_count_open_findings_per_layer_and_round(chain):
    """Test the layer view counts each round's open findings by layer.

    Given:
        The chain and per-round layer tallies.
    When:
        layer_table is called.
    Then:
        It should give a row per layer with each round's count, the ids in
        its hover title, and the `layer:` prefix dropped.
    """
    # Arrange
    layers = [{"layer:core": ["B1", "A1"], "unanchored": ["I1"]}, {"layer:core": ["A1"]}, {}]

    # Act
    table = overview.layer_table(chain, layers)

    # Assert
    assert "<th>core</th>" in table and "<th>unanchored</th>" in table
    assert 'title="B1, A1">2</td>' in table
    assert 'title="0"' in table


def test_layer_table_should_add_an_unfinished_column_for_a_remediation_in_progress(chain):
    """Test the layer view marks a running round, as the other per-round views do.

    Given:
        The chain with a remediation pending and per-round layer tallies.
    When:
        layer_table is called.
    Then:
        It should add an unfinished R4 header and an unfinished cell per
        row.
    """
    # Arrange
    chain["pending"] = "remediating"
    layers = [{"layer:core": ["B1"]}, {"layer:core": ["A1"]}, {}]

    # Act
    table = overview.layer_table(chain, layers)

    # Assert
    assert '<th class="unfinished" title="remediation in progress">R4…</th>' in table
    assert table.count('<td class="unfinished" title="remediation in progress"></td>') == 1


def test_layer_rounds_should_group_each_rounds_findings_by_the_layer_of_their_anchor(tmp_path):
    """Test each round's open findings are tallied by the layer their anchor sits in.

    Given:
        A current graph with a `core` and a `docs` layer, and two rounds
        whose findings anchor in each layer or name no file.
    When:
        layer_rounds is called.
    Then:
        Each round should map every layer to its findings, with a finding
        that has no anchor under `unanchored`.
    """
    # Arrange
    head = "c" * 40
    nodes = [
        {"id": "file:src/app.py", "type": "file", "filePath": "src/app.py"},
        {"id": "file:docs/notes.md", "type": "file", "filePath": "docs/notes.md"},
    ]
    layers = [
        {"id": "layer:core", "nodeIds": ["file:src/app.py"]},
        {"id": "layer:docs", "nodeIds": ["file:docs/notes.md"]},
    ]
    path = tmp_path / facets.GRAPH_PATH
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(graph(head, nodes, layers=layers)))
    chain = {
        "rounds": [
            {
                "round": 1,
                "findings": {
                    "B1": {"reference": "`src/app.py:3`"},
                    "A1": {"reference": "`docs/notes.md:1`"},
                    "I1": {"reference": "the whole PR"},
                },
            },
            {"round": 2, "findings": {"A1": {"reference": "`docs/notes.md:1`"}}},
        ]
    }

    # Act
    tally = overview.layer_rounds(chain, facets.load_graph(tmp_path, head))

    # Assert
    assert tally == [
        {"layer:core": ["B1"], "layer:docs": ["A1"], "unanchored": ["I1"]},
        {"layer:docs": ["A1"]},
    ]


# ---------------------------------------------------------------------------
# render and details
# ---------------------------------------------------------------------------


def test_render_should_be_self_contained_with_both_colour_schemes(chain):
    """Test the page needs no network and reads in light and dark mode.

    Given:
        The three-round chain.
    When:
        render is called.
    Then:
        It should load nothing from a URL, declare both colour schemes and
        switch its palette on `prefers-color-scheme: dark`.
    """
    # Act
    page = overview.render(chain)

    # Assert
    assert page.startswith("<!DOCTYPE html>")
    assert not re.search(r"https?://|\bsrc=", page)
    assert '<meta name="color-scheme" content="light dark">' in page
    assert "@media (prefers-color-scheme: dark)" in page


def test_render_should_give_every_svg_mark_hover_detail(chain):
    """Test every drawn mark carries a hover title.

    Given:
        The three-round chain with round 3 unfinished and a remediation
        pending, and layer tallies.
    When:
        render is called.
    Then:
        Every SVG rect, circle, path and line outside `<defs>` should hold a
        `<title>`, but the origin chart's baseline, which draws no data.
    """
    # Arrange
    chain["rounds"][2]["unfinished"] = "unrecorded"
    chain["pending"] = "remediating"

    # Act
    page = overview.render(chain, layers=[{}, {}, {}])

    # Assert
    charts = [re.sub(r"<defs>.*?</defs>", "", svg, flags=re.S) for svg in re.findall(r"<svg\b.*?</svg>", page, re.S)]
    marks = [
        mark
        for svg in charts
        for mark in re.finditer(r"<(rect|circle|path|line)\b([^>]*?)(?:/>|>(.*?)</\1>)", svg, re.S)
        if 'class="grid"' not in mark.group(2)
    ]
    assert {mark.group(1) for mark in marks} == {"rect", "circle", "path", "line"}
    assert all((mark.group(3) or "").startswith("<title>") for mark in marks)


def test_render_should_draw_the_layer_view_only_when_layers_are_given(chain):
    """Test the knowledge-graph view is optional.

    Given:
        The chain.
    When:
        render is called without and with layer tallies.
    Then:
        Only the second should carry the layer section.
    """
    # Act
    without = overview.render(chain)
    with_layers = overview.render(chain, layers=[{}, {}, {}])

    # Assert
    assert "knowledge-graph layer" not in without
    assert "knowledge-graph layer" in with_layers


def test_render_should_list_the_auto_accepted_decisions_only_when_there_are_any(chain):
    """Test the page lists the hands-off decisions before the timeline, and only when there are some.

    Given:
        The chain without decisions, then with a churn decision after round
        1 and a reverted scope decision after round 2.
    When:
        render is called on each, and auto_accepted_table on the second.
    Then:
        The first page should have no decisions section; the second should
        place it before the findings timeline, with a row per decision, the
        second naming the commit and its decision.
    """
    # Arrange
    decided = dict(chain, auto_accepted=[_decision("A1", 1), _decision("abc1234", 2, kind="scope", decision="reverted")])

    # Act
    without = overview.render(chain)
    with_decisions = overview.render(decided)
    table = overview.auto_accepted_table(decided)

    # Assert
    assert "Auto-accepted decisions" not in without
    assert with_decisions.index("<h2>Auto-accepted decisions</h2>") < with_decisions.index("<h2>Findings timeline</h2>")
    assert table.count("<tr><td>") == 2
    second = table.split("<tr><td>")[2]
    assert "abc1234" in second and "reverted" in second


def test_auto_accepted_table_should_not_claim_a_finalize_pass_decision_was_checked(chain):
    """Test the decisions note excepts the finalize pass's decisions from the next round's check.

    Given:
        A chain whose one decision is an accepted residue hit, made in the
        finalize pass.
    When:
        auto_accepted_table is called.
    Then:
        It should list the decision and say the finalize pass's decisions
        are only listed, no round following them.
    """
    # Arrange
    chain["auto_accepted"] = [_decision("src/a.py:3", 1, kind="residue")]

    # Act
    table = overview.auto_accepted_table(chain)

    # Assert
    assert "src/a.py:3" in table and "residue" in table
    assert "except those made in the finalize pass" in table
    assert "which no round follows and which are only listed" in table


def test_auto_accepted_table_should_escape_every_field(chain):
    """Test a decision's fields cannot inject markup into the decisions table.

    Given:
        A decision whose id and rationale are a script tag.
    When:
        auto_accepted_table is called.
    Then:
        No raw script tag should appear, and its escaped form should.
    """
    # Arrange
    chain["auto_accepted"] = [
        _decision("<script>alert(1)</script>", 1, rationale="<script>alert(1)</script>")
    ]

    # Act
    table = overview.auto_accepted_table(chain)

    # Assert
    assert "<script>" not in table
    assert "&lt;script&gt;" in table


def test_load_should_carry_the_ledgers_auto_accepted_decisions_into_the_page(reviews, tmp_path):
    """Test a ledger's hands-off decisions reach the chain and the page.

    Given:
        A ledger on disk recording a decision on A1 after round 1.
    When:
        load is called and the chain rendered.
    Then:
        The chain should carry the decision, the page the decisions
        section, and the timeline the hands-off mark.
    """
    # Arrange
    _ledger_on_disk(reviews, tmp_path, auto_accepted=[_decision("A1", 1)])

    # Act
    chain = overview.load(reviews, 40, 1, tmp_path)
    page = overview.render(chain)

    # Assert
    assert chain["auto_accepted"] == [_decision("A1", 1)]
    assert "<h2>Auto-accepted decisions</h2>" in page
    assert "<sup>A</sup>" in overview.timeline(chain)


def test_render_should_name_the_boundaries_and_the_source(chain):
    """Test the page says what it was drawn from and lists its boundaries.

    Given:
        The chain derived from its documents.
    When:
        render is called.
    Then:
        It should say it was drawn from the round documents and list the
        boundary before round 2.
    """
    # Act
    page = overview.render(chain)

    # Assert
    assert "drawn from its round documents (no iterate ledger)" in page
    assert "<li>Before round 2: roles general-purpose → general-purpose, python</li>" in page


def test_render_should_escape_finding_text(tmp_path):
    """Test a finding's title cannot inject markup into the page.

    Given:
        A one-round chain whose finding title is a script element.
    When:
        render is called.
    Then:
        The title should appear escaped and never as markup.
    """
    # Arrange
    directory = tmp_path / "r"
    write_chain(directory, 1, [document([finding("B1", "<script>alert(1)</script>")])])
    chain = overview.load(directory, 40, 1, tmp_path)

    # Act
    page = overview.render(chain)

    # Assert
    assert "<script>alert(1)</script>" not in page
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page


def test_render_should_embed_the_payload_as_json_no_markup_can_break_out_of(chain):
    """Test the embedded click-through data cannot close its script element.

    Given:
        A payload whose body holds `</script>` and an ampersand.
    When:
        render is called with it.
    Then:
        The data block should hold no `<`, `>` or `&` and parse back to the
        payload.
    """
    # Arrange
    payload = {"findings": {"B1": {"title": "T", "body": "</script><b>&amp;", "shas": []}}, "diffs": {}}

    # Act
    page = overview.render(chain, findings=payload)

    # Assert
    block = re.search(r'<script type="application/json" id="findings-data">(.*?)</script>', page, re.S).group(1)
    assert not re.search(r"[<>&]", block)
    assert json.loads(block) == payload


def test_details_should_embed_each_findings_body_as_sdlc_review_findings_renders_it(chain, tmp_path):
    """Test the click-through body is the finding as the findings tool returns it.

    Given:
        The three-round chain.
    When:
        details is called.
    Then:
        Every finding of the chain should have a payload, and A2's body
        should equal `pr_state.render_finding` of its parsed finding,
        residue line included.
    """
    # Act
    details = overview.details(chain, tmp_path, 40, 1)

    # Assert
    findings = details["findings"]
    assert sorted(findings) == ["A1", "A2", "B1", "B2", "I1"]
    parsed = ledger.parse_round(chain["rounds"][1]["document"], 40, 1)
    a2 = next(f for f in parsed.findings if f.id == "A2")
    assert findings["A2"]["body"] == "\n".join(pr_state.render_finding(1, a2)).strip("\n")
    assert "Residue of: B1" in findings["A2"]["body"]
    assert findings["A2"]["title"] == "Left behind"


def test_details_should_name_a_body_no_round_document_holds(chain, tmp_path):
    """Test a finding whose document is gone still opens, saying why it is empty.

    Given:
        The chain whose round 1 document was removed after loading.
    When:
        details is called.
    Then:
        I1, open only in round 1, should carry its recorded title and a
        note in place of its body.
    """
    # Arrange
    Path(chain["rounds"][0]["document"]).unlink()

    # Act
    payload = overview.details(chain, tmp_path, 40, 1)

    # Assert
    assert payload["findings"]["I1"]["title"] == "Stale comment"
    assert payload["findings"]["I1"]["body"] == "The finding's body is not in any readable round document."


def test_details_should_note_a_remediation_commit_git_cannot_read(chain, tmp_path):
    """Test a remediation commit outside any repository is noted rather than failing the page.

    Given:
        The chain whose round 2 lists a remediation commit for B1, outside
        any git repository.
    When:
        details is called.
    Then:
        B1 should name the commit, and the commit's one diff entry should
        say git cannot read it.
    """
    # Arrange
    chain["rounds"][1]["remediation_commits"] = [{"sha": "a" * 40, "subject": "fixup! feat: app", "findings": ["B1"]}]

    # Act
    payload = overview.details(chain, tmp_path, 40, 1)

    # Assert
    assert payload["findings"]["B1"]["shas"] == ["a" * 40]
    assert payload["diffs"] == {
        "a" * 40: {
            "subject": "fixup! feat: app",
            "diff": "The diff of aaaaaaa is not available: git cannot read the commit here.",
        }
    }
    assert payload["findings"]["A1"]["shas"] == []


def test_details_should_hold_a_commit_remediating_two_findings_once(chain, tmp_path):
    """Test a diff is embedded once however many findings its commit remediates.

    Given:
        The chain whose round 2 lists one remediation commit for B1 and I1.
    When:
        details is called.
    Then:
        Both findings should name the commit, and the payload should hold
        its diff once.
    """
    # Arrange
    chain["rounds"][1]["remediation_commits"] = [{"sha": "b" * 40, "subject": "fix: both", "findings": ["B1", "I1"]}]

    # Act
    payload = overview.details(chain, tmp_path, 40, 1)

    # Assert
    assert payload["findings"]["B1"]["shas"] == payload["findings"]["I1"]["shas"] == ["b" * 40]
    assert list(payload["diffs"]) == ["b" * 40]
    assert json.dumps(payload).count("is not available") == 1


def test_render_should_make_every_mark_click_through_to_an_embedded_finding(chain, tmp_path):
    """Test no mark on the page names a finding the payload lacks.

    Given:
        The three-round chain and its details payload.
    When:
        render is called with it.
    Then:
        Every id any `data-ids` names should be a key of the embedded
        payload.
    """
    # Arrange
    payload = overview.details(chain, tmp_path, 40, 1)

    # Act
    page = overview.render(chain, findings=payload)

    # Assert
    block = re.search(r'id="findings-data">(.*?)</script>', page, re.S).group(1)
    assert set(_marks(page)) <= set(json.loads(block)["findings"])


# ---------------------------------------------------------------------------
# sanitize and write
# ---------------------------------------------------------------------------

_HOME = Path("/Users/tester")
_TOP = _HOME / "projects/repo"


@pytest.fixture
def home(mocker):
    """A home directory of `/Users/tester` holding the repository `projects/repo`."""
    mocker.patch.object(Path, "home", return_value=_HOME)
    return _HOME


@pytest.mark.parametrize(
    "text, expected",
    [
        (f"{_TOP}/src/app.py:3", "src/app.py:3"),
        (f"cd {_TOP} && ls", "cd . && ls"),
        (f"It ran in {_TOP}.", "It ran in .."),
        (f"{_TOP}.bak/x", "~/projects/repo.bak/x"),
        (f"{_HOME}/.claude/settings.json", "~/.claude/settings.json"),
        (f"{_HOME}x/proj", "~/proj"),
        ("/home/someone/x and /Users/other/y", "~/x and ~/y"),
        (f"{_USER}@{_HOST}:~", "[user]@[host]:~"),
        ("ssh tester-mbp to build", "ssh [host] to build"),
        ("the localhost name and testerfoo@x", "the localhost name and testerfoo@x"),
    ],
)
def test_sanitize_should_remove_absolute_paths_the_user_and_the_host(home, text, expected):
    """Test what makes a page unshareable is rewritten.

    Given:
        Text naming the repository top, the home directory, another home,
        the user at the host, and the host's short name.
    When:
        sanitize is called.
    Then:
        Paths should be repo-relative or under `~`, and the user and host
        replaced, leaving a longer name that merely starts with the user's
        alone.
    """
    # Act & assert
    assert overview.sanitize(text, _TOP) == expected


def test_sanitize_should_not_corrupt_a_sibling_of_the_repository_top(home):
    """Test a path sharing the top's prefix is not read as inside the repository.

    Given:
        A worktree beside the repository, `<top>-wt/50`.
    When:
        sanitize is called.
    Then:
        It should be written under `~`, not as `.-wt/50`.
    """
    # Act
    result = overview.sanitize(f"{_TOP}-wt/50/src and {_TOP}/src", _TOP)

    # Assert
    assert result == "~/projects/repo-wt/50/src and src"


_SEPARATORS = st.sampled_from([" ", "\n", "(", ")", ", ", ": ", "'", '"', "`"])
_FRAGMENTS = st.sampled_from(
    [
        f"{_TOP}/src/app.py",
        str(_TOP),
        f"{_HOME}/notes.md",
        "/Users/other/x",
        "/home/other/y",
        f"{_USER}@{_HOST}",
        _HOST,
        "tester-mbp",
        f"{_TOP}-wt/50",
        "plain words",
        "src/app.py:3",
    ]
)


@settings(max_examples=200, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(parts=st.lists(st.tuples(_FRAGMENTS, _SEPARATORS), max_size=12))
def test_sanitize_should_leave_no_home_path_user_or_host_in_any_text(home, parts):
    """Test the shareability invariant over any mix of identifying text.

    Given:
        Any sequence of absolute paths under the home directory and other
        homes, the user at the host, the host's names and plain text,
        separated by punctuation.
    When:
        sanitize is called.
    Then:
        The result should hold no home-directory path, no `/Users/` or
        `/home/` prefix, no `<user>@` and no hostname.
    """
    # Arrange
    text = "".join(fragment + separator for fragment, separator in parts)

    # Act
    result = overview.sanitize(text, _TOP)

    # Assert
    assert str(_HOME) not in result
    assert "/Users/" not in result and "/home/" not in result
    assert f"{_USER}@" not in result
    assert "tester-mbp" not in result


def test_sanitized_should_rewrite_every_string_value_and_keep_the_keys(home):
    """Test the payload is sanitized through every container, its keys untouched.

    Given:
        A dict keyed by an absolute path, holding a tuple of a path and an
        int, a nested list and a None.
    When:
        sanitized is called.
    Then:
        Every string value should be rewritten, the key kept, the tuple
        returned as a list, and the int and None passed through.
    """
    # Arrange
    key = f"{_TOP}/src/app.py"
    value = {key: (f"{_TOP}/src/app.py:3", 7), "nested": [{"path": f"{_HOME}/notes"}, None]}

    # Act
    result = overview.sanitized(value, _TOP)

    # Assert
    assert result == {key: ["src/app.py:3", 7], "nested": [{"path": "~/notes"}, None]}


def test_write_should_render_a_chain_under_a_home_directory_with_no_identifying_text(tmp_path, mocker):
    """Test the page and the reply are shareable as files.

    Given:
        A repository under a (patched) home directory, holding a review
        whose findings quote absolute paths to the repository and the home
        directory, the user at the host, and the hostname.
    When:
        write is called.
    Then:
        The page and the round lines should hold no absolute path to the
        home directory or the repository, no user name before `@`, and no
        hostname; and the repository path should read repo-relative and
        the home path as `~`.
    """
    # Arrange
    home = tmp_path / "Users" / _USER
    top = home / "projects/repo"
    mocker.patch.object(Path, "home", return_value=home)
    directory = top / ".sdlc/reviews/issue-#40"
    issue = (
        f"Opened `{top}/src/app.py` and `{home}/.claude/settings.json` "
        f"on {_HOST} as {_USER}@{_HOST}."
    )
    write_chain(directory, 1, [document([finding("B1", issue=issue)]), document([finding("B1", issue=issue)])])

    # Act
    written, lines, _, _ = overview.write(directory, issue_number=40, review=1, top=top)

    # Assert
    page = written[0].read_text()
    for text in (page, "\n".join(lines)):
        assert str(home) not in text and str(tmp_path) not in text
        assert _HOST not in text and "tester-mbp" not in text
        assert f"{_USER}@" not in text
    assert "`src/app.py`" in page and "~/.claude/settings.json" in page


def test_write_should_say_how_often_the_machine_name_was_redacted_in_the_page_and_reply(tmp_path):
    """Test a redacted hostname is reported once, in the notices and on the page.

    Given:
        A review whose finding names the hostname.
    When:
        write is called.
    Then:
        It should return one notice counting the redactions, and the page
        should carry the same notice.
    """
    # Arrange
    directory = tmp_path / ".sdlc/reviews/issue-#40"
    issue = f"It ran on {_HOST} as {_USER}@{_HOST}."
    write_chain(directory, 1, [document([finding("B1", issue=issue)])])

    # Act
    written, _, _, notices = overview.write(directory, issue_number=40, review=1, top=tmp_path)

    # Assert
    (notice,) = notices
    assert re.fullmatch(r'the machine name "\[host\]" was redacted \d+ times; text matching it was replaced', notice)
    assert f"{html.escape(notice)}." in written[0].read_text()


def test_write_should_keep_the_markup_and_the_payload_keys_when_the_hostname_is_a_markup_word(tmp_path, mocker):
    """Test sanitizing rewrites the data, never the page's tags, attributes or JSON keys.

    Given:
        The hostname `title`, and a review whose finding's issue names it.
    When:
        write is called.
    Then:
        The finding's text should read `[host]`, while every finding in the
        embedded payload keeps its `title` key and title, and the timeline
        keeps its `title` attributes.
    """
    # Arrange
    mocker.patch.object(socket, "gethostname", return_value="title")
    directory = tmp_path / ".sdlc/reviews/issue-#40"
    write_chain(directory, 1, [document([finding("B1", "Wrong value", issue="It ran on title.")])])

    # Act
    written, _, _, _ = overview.write(directory, issue_number=40, review=1, top=tmp_path)

    # Assert
    page = written[0].read_text()
    block = re.search(r'id="findings-data">(.*?)</script>', page, re.S).group(1)
    payload = json.loads(block)
    assert payload["findings"]["B1"]["title"] == "Wrong value"
    assert "It ran on [host]." in payload["findings"]["B1"]["body"]
    assert '<td title="subsystem">' in page
    assert "[host]=" not in page


def test_write_should_never_modify_a_round_document(reviews, tmp_path):
    """Test rendering leaves every round document byte for byte as it was.

    Given:
        Review 1's three rounds.
    When:
        write is called.
    Then:
        Every round document should be unchanged, and the page and nothing
        else should be added beside them.
    """
    # Arrange
    before = {str(p.relative_to(reviews)): p.read_bytes() for p in reviews.rglob("*") if p.is_file()}

    # Act
    overview.write(reviews, issue_number=40, review=1, top=tmp_path)

    # Assert
    after = {str(p.relative_to(reviews)): p.read_bytes() for p in reviews.rglob("*") if p.is_file()}
    assert set(after) - set(before) == {"review-1/overview.html"}
    assert {name: after[name] for name in before} == before


def test_write_should_raise_when_the_review_has_no_round(tmp_path):
    """Test a review with nothing to draw writes nothing.

    Given:
        An empty review directory.
    When:
        write is called.
    Then:
        It should raise ValueError and write no page.
    """
    # Arrange
    directory = tmp_path / "r"
    directory.mkdir()

    # Act & assert
    with pytest.raises(ValueError):
        overview.write(directory, issue_number=40, review=1, top=tmp_path)
    assert list(directory.iterdir()) == []


def test_write_should_return_the_round_lines_summary_lines_gives(reviews, tmp_path):
    """Test the reply's round lines are the chain's summary.

    Given:
        Review 1's three rounds.
    When:
        write is called.
    Then:
        The lines returned should be `summary_lines` of the loaded chain.
    """
    # Arrange
    expected = overview.summary_lines(overview.load(reviews, 40, 1, tmp_path))

    # Act
    _, lines, _, _ = overview.write(reviews, issue_number=40, review=1, top=tmp_path)

    # Assert
    assert lines == expected


def test_load_should_not_mutate_the_ledger_on_disk(reviews, tmp_path):
    """Test filling an older ledger happens on a copy.

    Given:
        A two-round ledger on disk and a third round document.
    When:
        load is called and its result changed.
    Then:
        The ledger file should be unchanged.
    """
    # Arrange
    _ledger_on_disk(reviews, tmp_path, rounds=2)
    before = ledger.ledger_file(reviews, 1).read_text()

    # Act
    chain = overview.load(reviews, 40, 1, tmp_path)
    chain["rounds"][0]["findings"].clear()

    # Assert
    assert ledger.ledger_file(reviews, 1).read_text() == before
