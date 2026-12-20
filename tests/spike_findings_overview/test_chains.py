"""Tests for spikes.findings_overview.chains — archived chains and the ledger derived from them.

Every test writes real round documents under a temporary reviews directory.
The directory is no git repository, so the ledger's git-derived fields stay
empty; the spike's own fields are what these tests pin.
"""

from __future__ import annotations

import tempfile
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from sdlc import pr_state
from spikes.findings_overview import chains

from .helpers import document, finding, write_chain


@pytest.fixture
def reviews(tmp_path):
    """An empty ``.sdlc/reviews`` directory."""
    root = tmp_path / ".sdlc/reviews"
    root.mkdir(parents=True)
    return root


@pytest.fixture
def chain(reviews):
    """A three-round chain exercising every inflow and outcome the spike derives."""
    write_chain(
        reviews,
        40,
        1,
        [
            document(
                [
                    finding("B1", "Off by one", "`src/sdlc/pr_state.py:3`"),
                    finding("A1", "Missing docstring", "`src/sdlc/server.py:1`", subsystem="custom", nature="style"),
                    finding("A2", "Unclear name", "`tests/test_app.py:5`"),
                    finding("I1", "Stale comment", "`docs/notes.md:9`"),
                ]
            ),
            document(
                [
                    finding("B1", "Off by one, revised", "`src/sdlc/pr_state.py:3`"),
                    finding("B2", "Broken caller", "`src/sdlc/server.py:7`", origin="regression of B1@1 (1111111)"),
                    finding("A3", "Residue", "`src/sdlc/skills/review.md:4`"),
                    finding("A4", "Old smell", "`src/sdlc/guides.py:2`", origin="latent"),
                    finding("A5", "Unexplained", "`src/sdlc/ledger.py:2`"),
                ],
                closed=["- `A1` — Missing docstring (`src/sdlc/server.py:1`) — closed: added, but raised anew as A3"],
                rejected=["- `A2` — Unclear name — rejected: the name is the guide's"],
            ),
            document(
                [finding("B1", "Off by one, revised", "`src/sdlc/pr_state.py:3`")],
                closed=["- `B2` — Broken caller — closed: fixed", "- `A3` — Residue — closed: fixed"],
                rejected=[
                    "- `A2` — Unclear name — rejected: the name is the guide's",
                    "- `A4` — Old smell — rejected: not a smell",
                ],
            ),
        ],
    )
    return chains.discover(reviews)[0]


@pytest.fixture
def built(chain, reviews):
    """The ledger of the three-round chain, with one agreed nature."""
    return chains.build_ledger(chain, reviews.parent.parent, {"40.1.B1": "correctness", "40.1.A1": "test-gap"})


# ---------------------------------------------------------------------------
# Chain and discovery
# ---------------------------------------------------------------------------


class TestChain:
    def test_key_should_join_the_issue_and_the_review(self):
        """Test a chain's key names its issue and review.

        Given:
            A chain of issue 41, review 2.
        When:
            Its key is read.
        Then:
            It should be `41.2`.
        """
        # Arrange
        chain = chains.Chain(41, 2, ())

        # Act
        key = chain.key

        # Assert
        assert key == "41.2"


def test_discover_should_return_nothing_for_an_empty_reviews_directory(reviews):
    """Test an empty reviews directory holds no chain.

    Given:
        A reviews directory with nothing in it.
    When:
        discover is called.
    Then:
        It should return an empty list.
    """
    # Act
    found = chains.discover(reviews)

    # Assert
    assert found == []


def test_discover_should_order_chains_by_issue_then_review_and_rounds_by_round(reviews):
    """Test chains come out ordered, each holding its rounds in round order.

    Given:
        Issue 42 with review 2 (one round) and review 1 (rounds 1, 2 and 10),
        and issue 9 with review 1.
    When:
        discover is called.
    Then:
        It should return 9.1, 42.1, 42.2, and 42.1's documents should be
        rounds 1, 2 and 10 in that order.
    """
    # Arrange
    write_chain(reviews, 42, 2, [document()])
    write_chain(reviews, 42, 1, [document()] * 10)
    for k in range(3, 10):
        pr_state.round_path(reviews / "issue-#42", 1, k).unlink()
    write_chain(reviews, 9, 1, [document()])

    # Act
    found = chains.discover(reviews)

    # Assert
    assert [c.key for c in found] == ["9.1", "42.1", "42.2"]
    assert [p.name for p in found[1].documents] == ["round-1.md", "round-2.md", "round-10.md"]


def test_discover_should_ignore_other_directories_and_files(reviews):
    """Test only `issue-#<N>` directories and round documents make chains.

    Given:
        A `snapshot-1/` directory and an `issue-#x/` directory each holding a
        round document, and an `issue-#5/` directory holding a round document
        beside its metadata and a notes file.
    When:
        discover is called.
    Then:
        It should return only issue 5's chain, of one document.
    """
    # Arrange
    for name in ("snapshot-1", "issue-#x"):
        pr_state.review_dir(reviews / name, 1).mkdir(parents=True)
        pr_state.round_path(reviews / name, 1, 1).write_text(document())
    write_chain(reviews, 5, 1, [document()], heads=["a" * 40])
    (reviews / "issue-#5" / "notes.md").write_text("notes")

    # Act
    found = chains.discover(reviews)

    # Assert
    assert [(c.key, len(c.documents)) for c in found] == [("5.1", 1)]


def test_parse_should_return_every_round_parsed(chain):
    """Test parse reads each round of a chain.

    Given:
        The three-round chain.
    When:
        parse is called.
    Then:
        It should return three documents with their findings in order.
    """
    # Act
    documents = chains.parse(chain)

    # Assert
    assert [[f.id for f in d.findings] for d in documents] == [
        ["B1", "A1", "A2", "I1"],
        ["B1", "B2", "A3", "A4", "A5"],
        ["B1"],
    ]


def test_distinct_findings_should_return_each_finding_once_as_first_written(chain):
    """Test a finding carried across rounds is returned once, in its first wording.

    Given:
        The three-round chain, where B1 is retitled in round 2.
    When:
        distinct_findings is called.
    Then:
        It should return each of the nine ids once, and B1 with its round-1
        title.
    """
    # Act
    found = chains.distinct_findings(chain)

    # Assert
    assert [f.id for f in found] == ["B1", "A1", "A2", "I1", "B2", "A3", "A4", "A5"]
    assert found[0].title == "Off by one"


# ---------------------------------------------------------------------------
# Stated residues
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("- `A1` — Missing docstring — closed: added, but raised anew as A4 and A5", [("A4", "A1"), ("A5", "A1")]),
        ("| B2 | close | majority | the residue is the new A9 |", [("A9", "B2")]),
        ("- `B3` — closed: the residue in the skill text is `A7`, `A8`", [("A7", "B3"), ("A8", "B3")]),
    ],
    ids=["closed-bullet", "dispositions-row", "residue-in"],
)
def test_stated_residues_should_read_the_residue_a_finding_line_states(line, expected):
    """Test a residue stated on a line about one finding is paired with that finding.

    Given:
        A closed-ledger bullet, a dispositions table row, or a "residue in
        … is" sentence about an earlier finding naming new ids.
    When:
        stated_residues is called on the text.
    Then:
        It should return each new id paired with the finding the line is about.
    """
    # Act
    pairs = chains.stated_residues(f"## Closed this round\n\n{line}\n")

    # Assert
    assert pairs == expected


def test_stated_residues_should_ignore_lines_not_about_one_finding():
    """Test prose that is not a finding's ledger line states no residue.

    Given:
        A paragraph saying a fix was raised anew as A4, and a heading.
    When:
        stated_residues is called.
    Then:
        It should return no pair.
    """
    # Arrange
    text = "The fix was raised anew as A4.\n### B1 — raised anew as A4\n"

    # Act
    pairs = chains.stated_residues(text)

    # Assert
    assert pairs == []


def test_stated_residues_should_drop_a_self_reference_and_a_repeat():
    """Test a finding is never its own residue and a pair is returned once.

    Given:
        A line saying A1 was raised anew as A1 and A2, and a second line
        repeating A2 for A1.
    When:
        stated_residues is called.
    Then:
        It should return only (A2, A1), once.
    """
    # Arrange
    text = "- `A1` — raised anew as A1 and A2\n- `A1` — raised anew as A2\n"

    # Act
    pairs = chains.stated_residues(text)

    # Assert
    assert pairs == [("A2", "A1")]


@given(st.lists(st.sampled_from(["- `A1` — ", "| B2 | ", "raised anew as ", "A3", " and ", "B4", ", ", "\n", "x"])))
@settings(max_examples=200)
def test_stated_residues_should_never_pair_an_id_with_itself_or_repeat_a_pair(parts):
    """Test the residue pairs are distinct and never reflexive.

    Given:
        Any text assembled from ledger-row prefixes, residue phrases and ids.
    When:
        stated_residues is called.
    Then:
        No pair should name the same id twice and no pair should repeat.
    """
    # Act
    pairs = chains.stated_residues("".join(parts))

    # Assert
    assert all(new != of for new, of in pairs)
    assert len(pairs) == len(set(pairs))


# ---------------------------------------------------------------------------
# The ledger
# ---------------------------------------------------------------------------


def test_build_ledger_should_add_each_findings_title_and_reference(built):
    """Test the ledger records what the overview shows for a finding.

    Given:
        The three-round chain's ledger.
    When:
        Round 2's B1 is read.
    Then:
        It should carry the title and reference that round wrote.
    """
    # Act
    facet = built["rounds"][1]["findings"]["B1"]

    # Assert
    assert (facet["title"], facet["reference"]) == ("Off by one, revised", "`src/sdlc/pr_state.py:3`")


@pytest.mark.parametrize(
    ("fid", "expected"),
    [("B1", "parser"), ("A1", "custom"), ("A2", "tests"), ("I1", "docs")],
    ids=["mapped", "written", "glob", "fallback"],
)
def test_build_ledger_should_resolve_a_subsystem_only_when_none_was_written(built, fid, expected):
    """Test the prototype subsystem map fills a missing subsystem and never overrides one.

    Given:
        Round 1 of the chain: B1 on the parser, A1 with a written subsystem,
        A2 under tests/ and I1 under docs/, which the map does not name.
    When:
        Each finding's subsystem is read.
    Then:
        It should be the map's name, the written one, the glob's name, or
        the top-level directory.
    """
    # Act
    subsystem = built["rounds"][0]["findings"][fid]["subsystem"]

    # Assert
    assert subsystem == expected


@pytest.mark.parametrize(
    ("fid", "expected"),
    [("B1", "correctness"), ("A1", "style"), ("A2", pr_state.NATURE_UNASSIGNED)],
    ids=["agreed", "written", "neither"],
)
def test_build_ledger_should_fill_an_unassigned_nature_from_the_agreed_ones(built, fid, expected):
    """Test an agreed nature fills an unassigned one and never overrides a written one.

    Given:
        Agreed natures for B1 and A1, a written nature on A1, and none for A2.
    When:
        Each round-1 finding's nature is read.
    Then:
        B1 should take the agreed value, A1 keep its written one, and A2
        stay unassigned.
    """
    # Act
    nature = built["rounds"][0]["findings"][fid]["nature"]

    # Assert
    assert nature == expected


@pytest.mark.parametrize(
    ("fid", "expected"),
    [("B1", "baseline"), ("B2", "regression"), ("A3", "stated"), ("A4", "latent"), ("A5", "unrecorded")],
)
def test_build_ledger_should_record_where_each_finding_came_from(built, fid, expected):
    """Test every finding gets an inflow, recorded origin first.

    Given:
        Round 2: B1 carried from round 1, B2 with a regression origin, A3
        stated as A1's residue, A4 with a latent origin, A5 with nothing.
    When:
        Each finding's inflow is read.
    Then:
        It should be baseline, regression, stated, latent and unrecorded.
    """
    # Act
    inflow = built["rounds"][1]["findings"][fid]["inflow"]

    # Assert
    assert inflow == expected


def test_build_ledger_should_record_the_ids_a_finding_is_stated_of(built):
    """Test a stated residue names the finding whose remediation left it.

    Given:
        Round 2's closed ledger saying A1 was raised anew as A3.
    When:
        Round 2's findings are read.
    Then:
        A3 should be stated of A1, and B1 of nothing.
    """
    # Act
    findings = built["rounds"][1]["findings"]

    # Assert
    assert findings["A3"]["stated_of"] == ["A1"]
    assert findings["B1"]["stated_of"] == []
    assert built["rounds"][1]["stated_residues"] == [{"id": "A3", "of": "A1"}]


def test_build_ledger_should_derive_what_each_round_did_to_the_findings_before_it(built):
    """Test each open finding of the previous round gets exactly one outcome.

    Given:
        Round 2 carrying B1, closing A1, rejecting A2 and dropping I1 with no
        record; round 3 carrying B1, closing B2 and A3, rejecting A4 and
        dropping A5.
    When:
        The outcomes of rounds 1 to 3 are read.
    Then:
        Round 1 should have none, and rounds 2 and 3 the outcomes above.
    """
    # Act
    outcomes = [record["outcomes"] for record in built["rounds"]]

    # Assert
    assert outcomes == [
        {},
        {"A1": "closed", "A2": "rejected", "B1": "carried", "I1": "vanished"},
        {"A3": "closed", "A4": "rejected", "A5": "vanished", "B1": "carried", "B2": "closed"},
    ]


def test_build_ledger_should_list_only_the_ids_newly_rejected_each_round(built):
    """Test the cumulative rejected ledger is split into the round that rejected each id.

    Given:
        A2 rejected in round 2 and still listed in round 3, A4 rejected in
        round 3.
    When:
        Each round's rejected ids are read.
    Then:
        They should be [], [A2] and [A4].
    """
    # Act
    rejected = [record["rejected"] for record in built["rounds"]]

    # Assert
    assert rejected == [[], ["A2"], ["A4"]]


def test_build_ledger_should_write_repository_relative_document_paths(built):
    """Test the ledger never records the absolute path the chain was read from.

    Given:
        The chain read from a temporary directory.
    When:
        The baseline's and each round's document are read.
    Then:
        Each should be `.sdlc/reviews/issue-#40/review-1/<name>`.
    """
    # Act
    paths = [built["baseline"]["document"], *(r["document"] for r in built["rounds"])]

    # Assert
    assert paths == [
        ".sdlc/reviews/issue-#40/review-1/round-1.md",
        ".sdlc/reviews/issue-#40/review-1/round-1.md",
        ".sdlc/reviews/issue-#40/review-1/round-2.md",
        ".sdlc/reviews/issue-#40/review-1/round-3.md",
    ]


@pytest.mark.parametrize(
    ("natures", "expected"),
    [({"40.1.B1": "correctness"}, "double-blind agreement check"), (None, "unassigned")],
    ids=["agreed", "none"],
)
def test_build_ledger_should_stamp_the_spike_and_where_natures_came_from(chain, reviews, natures, expected):
    """Test the ledger says it is the spike's, with a prototype subsystem map.

    Given:
        The chain, with and without agreed natures.
    When:
        build_ledger is called.
    Then:
        The `spike` stamp should name the chain, the prototype map and the
        source of natures.
    """
    # Act
    built = chains.build_ledger(chain, reviews.parent.parent, natures)

    # Assert
    assert built["spike"] == {
        "chain": "40.1",
        "subsystems": "SPIKE_SUBSYSTEMS (prototype map)",
        "natures": expected,
        "natures_remapped": 0,
    }


def test_build_ledger_should_record_a_nature_outside_the_taxonomy_as_unassigned_and_count_it(chain, reviews):
    """Test an agreed nature the shipped taxonomy lacks is remapped and counted.

    Given:
        Agreed natures holding the retired `contract` for B1 (open in every
        round) and A2, and `correctness` for A3.
    When:
        build_ledger is called.
    Then:
        B1 and A2 should be unassigned in every round, A3 keep its nature,
        and the stamp count the two distinct remapped findings once each.
    """
    # Act
    built = chains.build_ledger(
        chain, reviews.parent.parent, {"40.1.B1": "contract", "40.1.A2": "contract", "40.1.A3": "correctness"}
    )

    # Assert
    assert {r["findings"]["B1"]["nature"] for r in built["rounds"]} == {pr_state.NATURE_UNASSIGNED}
    assert built["rounds"][0]["findings"]["A2"]["nature"] == pr_state.NATURE_UNASSIGNED
    assert built["rounds"][1]["findings"]["A3"]["nature"] == "correctness"
    assert built["spike"]["natures_remapped"] == 2


_IDS = ["B1", "B2", "A1", "A2", "I1"]


@given(st.lists(st.sets(st.sampled_from(_IDS)), min_size=1, max_size=4), st.data())
@settings(max_examples=60, deadline=None)
def test_build_ledger_should_give_each_previously_open_finding_exactly_one_outcome(rounds, data):
    """Test the outcomes of a round cover exactly the findings open before it.

    Given:
        Any chain of up to four rounds over a few ids, where a finding that
        leaves is closed, rejected, or dropped without record.
    When:
        build_ledger is called.
    Then:
        Each round's outcomes should be keyed by exactly the previous round's
        open ids, and an id should be carried exactly when it is open in both.
    """
    # Arrange
    texts = []
    previous: set[str] = set()
    rejected: list[str] = []
    for open_ids in rounds:
        closed = []
        for fid in sorted(previous - open_ids):
            fate = data.draw(st.sampled_from(["closed", "rejected", "vanished"]))
            if fate == "closed":
                closed.append(f"- `{fid}` — closed: fixed")
            elif fate == "rejected" and fid not in rejected:
                rejected.append(fid)
        texts.append(
            document(
                [finding(fid) for fid in sorted(open_ids)],
                closed=closed,
                rejected=[f"- `{fid}` — rejected: no" for fid in rejected],
            )
        )
        previous = open_ids
    with tempfile.TemporaryDirectory() as scratch:
        reviews = Path(scratch)
        write_chain(reviews, 7, 1, texts)
        chain = chains.discover(reviews)[0]

        # Act
        built = chains.build_ledger(chain, reviews)

    # Assert
    for before, record in zip([set(), *rounds], built["rounds"]):
        assert set(record["outcomes"]) == before
        assert {f for f, o in record["outcomes"].items() if o == "carried"} == before & set(record["findings"])
