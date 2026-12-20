"""Tests for sdlc.ledger — the per-review iterate ledger.

The ledger is derived from round documents on disk, the run's state and git,
plus a recorded section only it holds. These tests write real round
documents into a temporary directory and build the ledger from a constructed
state; the directory is no git repository, so the remediation commits come
from the recorded section. `map_squashed`, which reads a rewritten history,
is exercised in `tests/integration/test_ledger.py`.
"""

from __future__ import annotations

import json
import re
import tempfile
from datetime import UTC, datetime
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from sdlc import iterate, ledger

T0 = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)

_ROUND_1 = """# Review

Generated from a 1-reviewer review of PR #45 at HEAD `abc`. Composition: `1` reviewer(s) per role across role(s) `general-purpose`.

## Tier 1 — Blocking

### B1 — Off by one **(BLOCKING)** — general-purpose
**Reference:** `src/app.py:3`
**Basis:** defect — `pytest tests/test_app.py` — 1 failed
**Origin:** baseline

**Issue:** Off by one.

**Remediation:**
- [x] Fix it.

## Tier 2 — Advisory

### A1 — Missing docstring — general-purpose
**Reference:** `src/app.py:1`
**Basis:** criterion — "Documented." — no docstring
**Origin:** baseline

The function has no docstring.

**Remediation:**
- [x] Add one.

## Tier 3 — Incidental

### I1 — Stale comment — general-purpose
**Reference:** `src/other.py:9`
**Basis:** judgement — reads stale
**Origin:** baseline

A comment is stale.

**Remediation:**
- [x] Defer.

## Cross-cutting decisions

None.
"""

_ROUND_2 = """# Review

Composition: `1` reviewer(s) per role across role(s) `general-purpose`.

## Tier 1 — Blocking

### B1 — Off by one **(BLOCKING)** — general-purpose
**Reference:** `src/app.py:3`
**Basis:** defect — `pytest tests/test_app.py` — 1 failed
**Origin:** baseline

**Issue:** Still off by one.

**Remediation:**
- [x] Fix it.

### B2 — Broken caller **(BLOCKING)** — general-purpose
**Reference:** `src/caller.py:7`
**Basis:** defect — `pytest tests/test_caller.py` — 1 failed
**Origin:** regression of B1@1 (1111111)

**Issue:** The caller broke.

**Remediation:**
- [x] Fix the caller.

## Tier 2 — Advisory

### A2 — Unclear name — general-purpose
**Reference:** `src/app.py:5`
**Basis:** criterion — "Clear names." — `x`
**Origin:** latent

The name is unclear.

**Remediation:**
- [x] Rename.

## Tier 3 — Incidental

### I1 — Stale comment — general-purpose
**Reference:** `src/other.py:9`
**Basis:** judgement — reads stale
**Origin:** baseline

A comment is stale.

**Remediation:**
- [x] Defer.

## Closed this round

- `A1` — Missing docstring (`src/app.py:1`) — closed: added, quoting `\"\"\"Run.\"\"\"` at `src/app.py:1`

## Dispositions this round

- `B1` — carry — majority — applied yes
- `A1` — close — unanimous — applied yes
- `I1` — unexamined — missing — applied —

## Cross-cutting decisions

None.
"""

_FROZEN = {
    "rev": "f" * 40,
    "captured_at": "2026-01-01T12:00:00Z",
    "files": {".sdlc/config.json": "h1"},
    "criteria": "h2",
    "tests": {"tests/test_app.py::test_run": "h3"},
}


def _write_rounds(root: Path) -> list[str]:
    directory = root / ".sdlc/reviews/issue-#40/review-1"
    directory.mkdir(parents=True)
    paths = []
    for name, text, head in (("round-1.md", _ROUND_1, "a" * 40), ("round-2.md", _ROUND_2, "b" * 40)):
        (directory / name).write_text(text)
        (directory / name.replace(".md", ".meta.json")).write_text(json.dumps({"head": head}))
        paths.append(str(directory / name))
    return paths


def _state(paths: list[str]) -> dict:
    return {
        "status": "running",
        "escalation": None,
        "ended": None,
        "frozen": dict(_FROZEN),
        "pending_reverts": [{"commit": "1111111", "finding": "B1", "regressions": ["B2"], "guard": "revert-on-regression"}],
        "reverts": [
            {"commit": "1" * 40, "revert_commit": "3" * 40, "finding": "B1", "regressions": ["B2"],
             "guard": "revert-on-regression", "round": 2, "at": "2026-01-01T13:00:00Z"}
        ],
        "churn": [{"commit": "2" * 40, "finding": "A1", "admitted": False, "share": 0.75}],
        "rounds": [
            {"document": paths[0], "round": 1, "loop_round": 1, "elapsed": 60, "tokens_used": None,
             "verdict": {"verdict": "continue"}},
            {"document": paths[1], "round": 2, "loop_round": 2, "elapsed": 120, "tokens_used": 5_000,
             "verdict": {"verdict": "stop", "condition": "max-rounds", "detail": "2 rounds"}},
        ],
    }


def _recorded() -> dict:
    recorded = ledger.empty_recorded()
    recorded = ledger.record_hypothesis(recorded, finding="B1", hypothesis="Fix the bound; the test passes.", round=1, now=T0)
    recorded = ledger.record_hypothesis(recorded, finding="A1", hypothesis="Add a docstring.", round=1, now=T0)
    recorded = ledger.record_commit(recorded, sha="1" * 40, subject="fixup! feat: app", findings=["B1"], round=1)
    return ledger.record_commit(recorded, sha="2" * 40, subject="fixup! feat: app", findings=["A1"], round=1)


@pytest.fixture
def built(tmp_path):
    """The ledger of review 1 built from two round documents and a constructed state."""
    paths = _write_rounds(tmp_path)
    return ledger.build(
        _state(paths), issue_number=40, review=1, repo=tmp_path, recorded=_recorded(), state_path="state.json"
    )


# ---------------------------------------------------------------------------
# Paths and the recorded section
# ---------------------------------------------------------------------------


def test_producer_should_name_the_package():
    """Test every record is stamped with the producing package.

    Given:
        The installed package.
    When:
        producer is called.
    Then:
        It should return `sdlc <version>`.
    """
    # Act & assert
    assert ledger.producer().startswith("sdlc ")


def test_ledger_path_should_key_the_ledger_by_review_not_by_issue():
    """Test one issue directory holds a ledger per review number.

    Given:
        Issue 40, reviews 1 and 2.
    When:
        ledger_path is called for each.
    Then:
        It should return `iterate.json` in each review's own `review-<#>/` directory of the issue's review directory.
    """
    # Act
    first = ledger.ledger_path(40, 1, Path("/repo"))
    second = ledger.ledger_path(40, 2, Path("/repo"))

    # Assert
    assert first == Path("/repo/.sdlc/reviews/issue-#40/review-1/iterate.json")
    assert second == Path("/repo/.sdlc/reviews/issue-#40/review-2/iterate.json")


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        pytest.param(None, None, id="absent"),
        pytest.param("not json", None, id="not JSON"),
        pytest.param("[]", None, id="not an object"),
        pytest.param('{"rounds": [], "schema": 8}', {"rounds": [], "schema": 8}, id="object"),
    ],
)
def test_load_should_return_the_ledger_object_or_none(tmp_path, content, expected):
    """Test the tolerant read every ledger reader shares.

    Given:
        No file, unparseable JSON, a JSON non-object, or a JSON object.
    When:
        load is called.
    Then:
        It should return the object, and ``None`` for anything else.
    """
    # Arrange
    path = tmp_path / "iterate.json"
    if content is not None:
        path.write_text(content)

    # Act & assert
    assert ledger.load(path) == expected


def test_update_recorded_should_replace_a_ledger_that_is_not_an_object(tmp_path):
    """Test a non-object ledger is replaced by a stamped one rather than raising.

    Given:
        An `iterate.json` holding a JSON list.
    When:
        update_recorded is called.
    Then:
        The file should hold a stamped ledger with the new recorded section.
    """
    # Arrange
    path = tmp_path / "iterate.json"
    path.write_text("[]")
    recorded = {"hypotheses": [], "commits": []}

    # Act
    ledger.update_recorded(path, recorded)

    # Assert
    data = json.loads(path.read_text())
    assert data["recorded"] == recorded and data["schema"] == ledger.SCHEMA_VERSION


@pytest.mark.parametrize("content", [None, "not json", "[]", '{"recorded": "x"}'])
def test_load_recorded_should_return_an_empty_section_without_one(tmp_path, content):
    """Test a missing or malformed ledger yields an empty recorded section.

    Given:
        No file, unparseable JSON, a non-object, or a malformed section.
    When:
        load_recorded is called.
    Then:
        It should return the empty section.
    """
    # Arrange
    path = tmp_path / "iterate.json"
    if content is not None:
        path.write_text(content)

    # Act & assert
    assert ledger.load_recorded(path) == ledger.empty_recorded() == {"hypotheses": [], "commits": []}


def test_record_hypothesis_should_append_without_mutating():
    """Test a hypothesis is added to a copy of the section.

    Given:
        An empty recorded section.
    When:
        record_hypothesis is called.
    Then:
        It should return a section with the hypothesis, round and time, and
        leave the original empty.
    """
    # Arrange
    recorded = ledger.empty_recorded()

    # Act
    result = ledger.record_hypothesis(recorded, finding="B1", hypothesis="Fix it.", round=2, now=T0)

    # Assert
    assert result["hypotheses"] == [
        {"finding": "B1", "hypothesis": "Fix it.", "round": 2, "at": "2026-01-01T12:00:00Z"}
    ]
    assert recorded["hypotheses"] == []


def test_record_commit_should_record_each_sha_once():
    """Test the finding → sha map is idempotent per sha.

    Given:
        A commit recorded once.
    When:
        record_commit is called again for the same sha.
    Then:
        It should hold one entry, with no final commit yet.
    """
    # Arrange
    once = ledger.record_commit(ledger.empty_recorded(), sha="1" * 40, subject="fixup! x", findings=["B1"], round=1)

    # Act
    twice = ledger.record_commit(once, sha="1" * 40, subject="fixup! x", findings=["B1"], round=1)

    # Assert
    assert twice["commits"] == [
        {"sha": "1" * 40, "subject": "fixup! x", "findings": ["B1"], "round": 1, "final": None}
    ]


# ---------------------------------------------------------------------------
# Outcomes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("applied", "closed", "regressions", "expected"),
    [
        ("yes", True, [], "strategy-right"),
        ("yes", False, [], "strategy-wrong"),
        ("no", False, [], "execution-poor"),
        ("yes", True, ["B9"], "execution-poor"),
        ("yes", False, ["B9"], "execution-poor"),
        (None, False, [], "pending"),
        (None, True, [], "strategy-right"),
        ("maybe", False, [], "pending"),
    ],
)
def test_outcome_should_split_each_attempt_three_ways(applied, closed, regressions, expected):
    """Test the three-way split, regressions marking execution poor even when closed.

    Given:
        Each combination of applied, closed and regressions caused.
    When:
        outcome is called.
    Then:
        It should label strategy right, strategy wrong, execution poor or pending.
    """
    # Act & assert
    assert ledger.outcome(applied, closed, regressions) == expected


@settings(max_examples=100)
@given(
    applied=st.sampled_from(["yes", "no", None]),
    closed=st.booleans(),
    regressions=st.lists(st.from_regex(r"B[1-9]", fullmatch=True), max_size=3),
)
def test_outcome_should_give_every_attempt_exactly_one_label(applied, closed, regressions):
    """Test the outcome is a partition, and any regression makes execution poor.

    Given:
        Any applied answer, closure and list of regressions caused.
    When:
        outcome is called.
    Then:
        It should return one of the four labels, execution-poor whenever a
        regression was caused or the remediation was not applied.
    """
    # Act
    label = ledger.outcome(applied, closed, regressions)

    # Assert
    assert label in ("strategy-right", "strategy-wrong", "execution-poor", "pending")
    if regressions or applied == "no":
        assert label == "execution-poor"


# ---------------------------------------------------------------------------
# build
# ---------------------------------------------------------------------------


def test_build_should_stamp_the_file_and_every_round(built):
    """Test the schema version and producer are on the file and each round record.

    Given:
        A ledger built from two rounds.
    When:
        Its stamps are read.
    Then:
        The file and both rounds should carry schema 1 and the producer.
    """
    # Act
    stamps = [(r["schema"], r["producer"]) for r in [built, *built["rounds"]]]

    # Assert
    assert stamps == [(ledger.SCHEMA_VERSION, ledger.producer())] * 3
    assert ledger.SCHEMA_VERSION == 9


def test_build_should_record_the_baseline_and_flag_an_under_powered_one(built):
    """Test the baseline is round 1 of the review, with its reviewers per role.

    Given:
        A round 1 whose Composition line records one reviewer per role.
    When:
        The ledger is built.
    Then:
        It should name round 1's findings, one reviewer per role, and flag
        the baseline under-powered.
    """
    # Act
    baseline = built["baseline"]

    # Assert
    assert baseline["findings"] == ["B1", "A1", "I1"]
    assert baseline["reviewers_per_role"] == 1
    assert baseline["under_powered"] is True


def test_build_should_count_open_findings_by_tier_and_origin(built):
    """Test each round's open counts are split by tier × origin.

    Given:
        Round 2 with a baseline and a regression blocking finding, a latent
        advisory and a baseline incidental.
    When:
        The ledger is built.
    Then:
        Its counts should place each finding in its tier and origin.
    """
    # Act
    counts = built["rounds"][1]["open"]

    # Assert
    assert {tier: {k: v for k, v in row.items() if v} for tier, row in counts.items()} == {
        "blocking": {"baseline": 1, "regression": 1},
        "advisory": {"latent": 1},
        "incidental": {"baseline": 1},
    }


def test_build_should_list_new_latent_and_regression_findings(built):
    """Test the round's new findings are split into recall noise and regressions.

    Given:
        Round 2 adding B2 (a regression of B1) and A2 (latent).
    When:
        The ledger is built.
    Then:
        Round 1 should list nothing new; round 2 should list both, A2 as
        latent and B2 as a regression naming B1, round 1 and the commit.
    """
    # Act
    first, second = built["rounds"]

    # Assert
    assert first["new"] == [] and first["latent"] == [] and first["regressions"] == []
    assert second["new"] == ["B2", "A2"]
    assert second["latent"] == ["A2"]
    assert second["regressions"] == [{"id": "B2", "of": ["B1"], "round": 1, "commit": "1111111"}]


@pytest.mark.parametrize(
    ("nature_line", "expected"),
    [("", ["B2"]), ("**Nature:** doc-drift\n", ["B2"]), ("**Nature:** correctness\n", [])],
    ids=["absent", "misspelled", "taxonomy"],
)
def test_build_should_list_regressions_whose_nature_is_unassigned(tmp_path, nature_line, expected):
    """Test a regression the displaced-problem check had to skip is named in the round.

    Given:
        Round 2 adding regression B2 of B1 with no Nature line, a misspelled
        one (`doc-drift`), or a taxonomy value, and latent A2 with none.
    When:
        The ledger is built.
    Then:
        Round 2's unassigned_natures should name B2 for the absent and
        misspelled natures and nothing for the taxonomy value; the latent A2
        is never listed.
    """
    # Arrange
    paths = _write_rounds(tmp_path)
    origin = "**Origin:** regression of B1@1 (1111111)\n"
    Path(paths[1]).write_text(_ROUND_2.replace(origin, origin + nature_line))

    # Act
    built = ledger.build(
        _state(paths), issue_number=40, review=1, repo=tmp_path, recorded=_recorded(), state_path="state.json"
    )

    # Assert
    assert built["rounds"][0]["unassigned_natures"] == []
    assert built["rounds"][1]["unassigned_natures"] == expected


def test_build_should_keep_carried_unexamined_apart_from_carried(built):
    """Test dispositions keep their agreement level and unexamined is separate.

    Given:
        Round 2's dispositions: B1 carry (majority), A1 close (unanimous),
        I1 unexamined (missing).
    When:
        The ledger is built.
    Then:
        B1 and A1 should be dispositions with their agreement, and I1 only
        in carried_unexamined.
    """
    # Act
    second = built["rounds"][1]

    # Assert
    assert second["dispositions"] == {
        "B1": {"disposition": "carry", "agreement": "majority", "applied": "yes"},
        "A1": {"disposition": "close", "agreement": "unanimous", "applied": "yes"},
    }
    assert second["carried_unexamined"] == ["I1"]
    assert second["closed"] == ["A1"]


def test_build_should_derive_each_attempts_outcome(built):
    """Test every remediation attempt carries its hypothesis, evidence and outcome.

    Given:
        Hypotheses and commits recorded for B1 and A1 in round 1; round 2
        carries B1 (applied, and its commit caused B2, then reverted) and closes A1.
    When:
        The ledger is built.
    Then:
        B1 should be execution-poor with B2 and reverted; A1 strategy-right.
    """
    # Act
    attempts = {a["finding"]: a for a in built["rounds"][1]["attempts"]}

    # Assert
    assert attempts["B1"] == {
        "finding": "B1",
        "hypothesis": "Fix the bound; the test passes.",
        "commits": ["1" * 40],
        "applied": "yes",
        "closed": False,
        "regressions": ["B2"],
        "reverted": True,
        "outcome": "execution-poor",
    }
    assert attempts["A1"]["outcome"] == "strategy-right"
    assert attempts["A1"]["hypothesis"] == "Add a docstring."
    assert built["rounds"][0]["attempts"] == []


def test_build_should_read_an_unanswered_applied_with_a_commit_as_applied(tmp_path):
    """Test a Remediates: commit stands for an applied remediation when the round gave no answer.

    Given:
        A commit recorded for I1 in round 1, and round 2 carrying I1 with
        "applied —".
    When:
        The ledger is built.
    Then:
        I1's attempt should be applied and strategy-wrong, not pending.
    """
    # Arrange
    paths = _write_rounds(tmp_path)
    document = Path(paths[1])
    document.write_text(
        document.read_text().replace("- `I1` — unexamined — missing — applied —", "- `I1` — carry — majority — applied —")
    )
    recorded = ledger.record_commit(_recorded(), sha="4" * 40, subject="fixup! docs", findings=["I1"], round=1)

    # Act
    built = ledger.build(
        _state(paths), issue_number=40, review=1, repo=tmp_path, recorded=recorded, state_path="state.json"
    )

    # Assert
    attempt = next(a for a in built["rounds"][1]["attempts"] if a["finding"] == "I1")
    assert (attempt["applied"], attempt["outcome"]) == ("yes", "strategy-wrong")


def test_build_should_record_heads_reverts_frozen_inputs_budget_and_stop(built):
    """Test the per-round facts the issue lists are present.

    Given:
        Rounds with recorded heads, a revert in round 2, a frozen manifest,
        elapsed time and tokens, and a stop in round 2.
    When:
        The ledger is built.
    Then:
        Each round should carry its head, budget and verdict; round 2 the
        revert and the stop; both the frozen digest, rev and test count.
    """
    # Act
    first, second = built["rounds"]

    # Assert
    assert (first["head"], second["head"]) == ("a" * 40, "b" * 40)
    assert first["reverts"] == [] and [r["guard"] for r in second["reverts"]] == ["revert-on-regression"]
    assert second["budget"] == {
        "elapsed": 120,
        "tokens_used": 5_000,
        "tokens_source": None,
        "tokens_weighted": None,
        "tokens_raw": None,
        "rebuilds": None,
        "by_role": None,
    }
    assert first["stop"] is None
    assert second["stop"] == {"condition": "max-rounds", "detail": "2 rounds"}
    assert first["frozen"]["rev"] == "f" * 40 and first["frozen"]["tests"] == 1
    assert len(first["frozen"]["digest"]) == 64


def test_build_should_record_a_transcript_counts_breakdown_in_the_rounds_budget(tmp_path):
    """Test a round counted from the transcripts carries its breakdown into the ledger.

    Given:
        A state whose round 2 summary records a transcript count: its source,
        weighted total, raw totals per usage field, rebuilds and per-role totals.
    When:
        The ledger is built.
    Then:
        Round 2's budget should carry each of them, and round 1's should
        carry them as null.
    """
    # Arrange
    paths = _write_rounds(tmp_path)
    state = _state(paths)
    raw = {"input_tokens": 10, "cache_creation_input_tokens": 20, "cache_read_input_tokens": 300, "output_tokens": 4}
    by_role = {"main": 40, "reviewers": 30, "other": 0}
    state["rounds"][1].update(
        tokens_used=70, tokens_source="transcripts", tokens_weighted=70, tokens_raw=raw, rebuilds=2, by_role=by_role
    )

    # Act
    built = ledger.build(state, issue_number=40, review=1, repo=tmp_path, recorded=_recorded(), state_path="state.json")

    # Assert
    first, second = built["rounds"]
    assert second["budget"] == {
        "elapsed": 120,
        "tokens_used": 70,
        "tokens_source": "transcripts",
        "tokens_weighted": 70,
        "tokens_raw": raw,
        "rebuilds": 2,
        "by_role": by_role,
    }
    assert [first["budget"][k] for k in ("tokens_source", "tokens_weighted", "tokens_raw", "rebuilds", "by_role")] == [None] * 5


def test_build_should_carry_the_resume_state_and_churn(built):
    """Test the resume state --resume continues from is in the ledger.

    Given:
        A running state with a planned revert and a churn flag.
    When:
        The ledger is built.
    Then:
        The resume section should name the state file, status and planned
        reverts, and the churn flag should be carried.
    """
    # Act
    resume = built["resume"]

    # Assert
    assert resume["state"] == "state.json"
    assert resume["status"] == "running"
    assert [p["commit"] for p in resume["pending_reverts"]] == ["1111111"]
    assert [c["finding"] for c in built["churn"]] == ["A1"]


def test_build_should_ignore_another_reviews_rounds(tmp_path):
    """Test a ledger holds only its own review's rounds.

    Given:
        A state with rounds of review 1 and one round of review 2.
    When:
        The ledger of review 2 is built.
    Then:
        It should hold one round, and its baseline should be review 2's round 1.
    """
    # Arrange
    paths = _write_rounds(tmp_path)
    other = tmp_path / ".sdlc/reviews/issue-#40/review-2/round-1.md"
    other.parent.mkdir()
    other.write_text(_ROUND_1)
    state = _state(paths)
    state["rounds"].append({"document": str(other), "round": 1, "loop_round": 3, "verdict": {}})

    # Act
    built = ledger.build(state, issue_number=40, review=2, repo=tmp_path)

    # Assert
    assert [r["document"] for r in built["rounds"]] == [str(other)]
    assert built["baseline"]["document"] == str(other)


def test_build_should_rebuild_everything_but_the_recorded_fields(tmp_path):
    """Test a deleted ledger rebuilds the same, except the hypotheses and sha map.

    Given:
        A ledger written with a recorded section, then deleted.
    When:
        write_all rebuilds it from the documents and the state.
    Then:
        It should equal the original with an empty recorded section and the
        attempts those fields fed changed; written again over a ledger that
        holds the section, it should carry the section over.
    """
    # Arrange
    paths = _write_rounds(tmp_path)
    state = _state(paths)
    path = ledger.ledger_path(40, 1, tmp_path)
    ledger.update_recorded(path, _recorded())
    ledger.write_all(state, issue_number=40, repo=tmp_path, root=tmp_path)
    original = json.loads(path.read_text())
    path.unlink()

    # Act
    ledger.write_all(state, issue_number=40, repo=tmp_path, root=tmp_path)
    rebuilt = json.loads(path.read_text())
    ledger.update_recorded(path, _recorded())
    ledger.write_all(state, issue_number=40, repo=tmp_path, root=tmp_path)
    restored = json.loads(path.read_text())

    # Assert
    assert rebuilt["recorded"] == ledger.empty_recorded()
    derived = ("recorded", "rounds")
    assert {k: v for k, v in rebuilt.items() if k not in derived} == {
        k: v for k, v in original.items() if k not in derived
    }
    assert [r["open"] for r in rebuilt["rounds"]] == [r["open"] for r in original["rounds"]]
    assert [r["dispositions"] for r in rebuilt["rounds"]] == [r["dispositions"] for r in original["rounds"]]
    assert restored == original


def test_build_all_should_return_what_write_all_writes_and_write_nothing(tmp_path):
    """Test build_all is write_all's derivation, without the write.

    Given:
        A run's rounds and a ledger holding a recorded section.
    When:
        build_all builds the ledgers, then write_all writes them.
    Then:
        build_all should write nothing, and return each ledger's path with
        exactly the ledger write_all then writes there.
    """
    # Arrange
    paths = _write_rounds(tmp_path)
    state = _state(paths)
    path = ledger.ledger_path(40, 1, tmp_path)
    ledger.update_recorded(path, _recorded())
    before = path.read_text()

    # Act
    built = ledger.build_all(state, issue_number=40, repo=tmp_path, root=tmp_path)
    unchanged = path.read_text()
    written = ledger.write_all(state, issue_number=40, repo=tmp_path, root=tmp_path)

    # Assert
    assert unchanged == before
    assert [p for p, _ in built] == written == [path]
    assert built[0][1] == json.loads(path.read_text())


def test_parse_round_should_return_the_documents_findings(tmp_path):
    """Test a readable round document parses to its findings.

    Given:
        Round 1 of review 1 on disk.
    When:
        parse_round is called.
    Then:
        It should return the document's findings in order.
    """
    # Arrange
    paths = _write_rounds(tmp_path)

    # Act
    document = ledger.parse_round(paths[0], 40, 1)

    # Assert
    assert [f.id for f in document.findings] == ["B1", "A1", "I1"]


def test_parse_round_should_return_none_when_the_document_is_missing(tmp_path):
    """Test a missing round document is nothing, not an error.

    Given:
        A path with no file.
    When:
        parse_round is called.
    Then:
        It should return None.
    """
    # Act & assert
    assert ledger.parse_round(str(tmp_path / "review-1/round-1.md"), 40, 1) is None


def test_parse_round_should_return_none_when_the_document_is_malformed(tmp_path):
    """Test a document the parser rejects is nothing, not an error.

    Given:
        A round document with a code fence left unclosed.
    When:
        parse_round is called.
    Then:
        It should return None.
    """
    # Arrange
    path = tmp_path / "review-1/round-1.md"
    path.parent.mkdir()
    path.write_text("# Review\n\n## Tier 1 — Blocking\n\n```\nunclosed\n")

    # Act & assert
    assert ledger.parse_round(str(path), 40, 1) is None


_POOL = ("B1", "B2", "A1", "A2", "I1")
_TIERS = {"B": "Tier 1 — Blocking", "A": "Tier 2 — Advisory", "I": "Tier 3 — Incidental"}
_ORIGINS = ("baseline", "latent", "regression of B1@1 (1111111)", "undetermined (no line and no artifact)")

_ROUND = st.dictionaries(st.sampled_from(_POOL), st.sampled_from(_ORIGINS), max_size=len(_POOL))
_DISPOSITION = st.tuples(
    st.sampled_from(("carry", "close", "reject", "unexamined")),
    st.sampled_from(("unanimous", "majority", "split", "missing")),
    st.sampled_from(("yes", "no", "—")),
)


def _render_round(open_findings: dict, closed: list[str], dispositions: dict) -> str:
    sections = []
    for prefix, heading in _TIERS.items():
        body = "".join(
            f"### {fid} — Finding {fid}{' **(BLOCKING)**' if prefix == 'B' else ''} — general-purpose\n"
            f"**Reference:** `src/app.py:{index + 1}`\n**Basis:** judgement — reads wrong\n"
            f"**Origin:** {origin}\n\n**Issue:** Wrong.\n\n**Remediation:**\n- [x] Fix it.\n\n"
            for index, (fid, origin) in enumerate(sorted(open_findings.items()))
            if fid.startswith(prefix)
        )
        sections.append(f"## {heading}\n\n{body}")
    ledgers = ""
    if closed:
        ledgers += "## Closed this round\n\n" + "".join(
            f"- `{fid}` — Finding {fid} (`src/app.py:1`) — closed: fixed\n" for fid in closed
        ) + "\n"
    if dispositions:
        ledgers += "## Dispositions this round\n\n" + "".join(
            f"- `{fid}` — {d} — {agreement} — applied {applied}\n"
            for fid, (d, agreement, applied) in dispositions.items()
        ) + "\n"
    return (
        "# Review\n\nComposition: `1` reviewer(s) per role across role(s) `general-purpose`.\n\n"
        + "".join(sections)
        + ledgers
        + "## Cross-cutting decisions\n\nNone.\n"
    )


@settings(max_examples=25, deadline=None)
@given(
    rounds=st.lists(_ROUND, min_size=1, max_size=3),
    dispositions=st.lists(st.dictionaries(st.sampled_from(_POOL), _DISPOSITION), min_size=3, max_size=3),
    hypotheses=st.lists(st.sampled_from(_POOL), max_size=3),
)
def test_build_should_rebuild_any_history_but_the_recorded_fields(rounds, dispositions, hypotheses):
    """Test any history rebuilds the same ledger outside the recorded section.

    Given:
        Any short sequence of round documents (findings with tiers and
        origins, closures and dispositions) and a ledger written with a
        recorded section of hypotheses, then deleted.
    When:
        write_all rebuilds it, and builds again once the section is restored.
    Then:
        The rebuild should equal the original outside the recorded section
        and the attempts it feeds, with an empty recorded section; the build
        over the restored section should equal the original exactly.
    """
    with tempfile.TemporaryDirectory() as scratch:
        # Arrange
        root = Path(scratch)
        directory = root / ".sdlc/reviews/issue-#40/review-1"
        directory.mkdir(parents=True)
        summaries = []
        previous: dict = {}
        for index, open_findings in enumerate(rounds):
            name = f"round-{index + 1}.md"
            closed = sorted(set(previous) - set(open_findings)) if index else []
            seeded = {f: d for f, d in dispositions[index].items() if f in previous} if index else {}
            (directory / name).write_text(_render_round(open_findings, closed, seeded))
            (directory / name.replace(".md", ".meta.json")).write_text(json.dumps({"head": f"{index:x}" * 40}))
            summaries.append({"document": str(directory / name), "round": index + 1, "loop_round": index + 1,
                              "elapsed": 60 * index, "tokens_used": None, "verdict": {"verdict": "continue"}})
            previous = open_findings
        state = {"status": "running", "escalation": None, "ended": None, "frozen": dict(_FROZEN),
                 "pending_reverts": [], "reverts": [], "churn": [], "rounds": summaries}
        recorded = ledger.empty_recorded()
        for finding in hypotheses:
            recorded = ledger.record_hypothesis(recorded, finding=finding, hypothesis="Fix it.", round=1, now=T0)
        path = ledger.ledger_path(40, 1, root)
        ledger.update_recorded(path, recorded)
        ledger.write_all(state, issue_number=40, repo=root, root=root)
        original = json.loads(path.read_text())
        path.unlink()

        # Act
        ledger.write_all(state, issue_number=40, repo=root, root=root)
        rebuilt = json.loads(path.read_text())
        ledger.update_recorded(path, recorded)
        ledger.write_all(state, issue_number=40, repo=root, root=root)
        restored = json.loads(path.read_text())

        # Assert
        assert rebuilt["recorded"] == ledger.empty_recorded()
        assert {k: v for k, v in rebuilt.items() if k not in ("recorded", "rounds")} == {
            k: v for k, v in original.items() if k not in ("recorded", "rounds")
        }
        assert [{k: v for k, v in r.items() if k != "attempts"} for r in rebuilt["rounds"]] == [
            {k: v for k, v in r.items() if k != "attempts"} for r in original["rounds"]
        ]
        assert restored == original


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------


def test_write_should_leave_only_the_ledger(tmp_path):
    """Test the write is atomic and leaves no temporary file.

    Given:
        A ledger and a directory that does not exist.
    When:
        write is called.
    Then:
        The directory should hold only the ledger, which reads back equal.
    """
    # Arrange
    path = tmp_path / "issue-#40/review-1/iterate.json"

    # Act
    ledger.write(path, {"schema": 1})

    # Assert
    assert [p.name for p in path.parent.iterdir()] == ["iterate.json"]
    assert json.loads(path.read_text()) == {"schema": 1}


def test_write_should_raise_and_leave_no_temporary_file_for_unserialisable_data(tmp_path):
    """Test a failed ledger write leaves nothing behind in the reviews directory.

    Given:
        A ledger holding a value json cannot serialise.
    When:
        write is called.
    Then:
        It should raise TypeError and create no directory, so nothing is
        left behind.
    """
    # Arrange
    path = tmp_path / "issue-#40/review-1/iterate.json"

    # Act & assert
    with pytest.raises(TypeError):
        ledger.write(path, {"schema": 1, "bad": object()})
    assert not path.parent.exists()


def test_update_recorded_should_create_a_stamped_ledger_or_replace_the_section(tmp_path):
    """Test the recorded section can be written before any round is.

    Given:
        No ledger, then one holding other fields.
    When:
        update_recorded is called on each.
    Then:
        It should create a stamped file, then replace only the section.
    """
    # Arrange
    path = tmp_path / "iterate.json"

    # Act
    ledger.update_recorded(path, _recorded())
    created = json.loads(path.read_text())
    ledger.write(path, dict(created, rounds=["kept"]))
    ledger.update_recorded(path, ledger.empty_recorded())
    replaced = json.loads(path.read_text())

    # Assert
    assert created["schema"] == 9 and created["producer"] == ledger.producer()
    assert created["recorded"] == _recorded()
    assert replaced["rounds"] == ["kept"] and replaced["recorded"] == ledger.empty_recorded()


def test_current_review_should_name_the_last_rounds_review_or_none():
    """Test the current review is the one the run's last round belongs to.

    Given:
        Rounds of review 1, 1 and 2, and a run with no rounds.
    When:
        current_review is called.
    Then:
        It should return 2, and None for the run with no rounds.
    """
    # Arrange
    state = {
        "rounds": [
            {"document": "d/review-1/round-1.md"},
            {"document": "d/review-1/round-2.md"},
            {"document": "d/review-2/round-1.md"},
        ]
    }

    # Act & assert
    assert ledger.current_review(state) == 2
    assert ledger.current_review({"rounds": []}) is None


# ---------------------------------------------------------------------------
# Facets and the knowledge graph
# ---------------------------------------------------------------------------


_FACETED = """# Review

Composition: `2` reviewer(s) per role across role(s) `general-purpose`.

## Tier 1 — Blocking

### B1 — Off by one **(BLOCKING)** — general-purpose
**Reference:** `src/app.py:3`
**Basis:** defect — `pytest tests/test_app.py` — 1 failed
**Origin:** baseline
**Subsystem:** core
**Nature:** correctness
**Anchor:** `function:src/app.py:run` @ `abc1234`

**Issue:** Off by one.

**Remediation:**
- [x] Fix it.

## Tier 2 — Advisory

### A1 — Criterion unmet — general-purpose
**Reference:** issue acceptance criterion #2
**Basis:** criterion — "Documented." — no docstring
**Origin:** baseline
**Subsystem:** unresolved (the reference names no file)
**Nature:** none — a question, not a defect

Unmet.

**Remediation:**
- [x] Add one.

### A2 — Legacy — general-purpose
**Reference:** `src/app.py:1`

Written before facets.

**Remediation:**
- [x] Defer.

## Cross-cutting decisions

None.
"""

_GRAPH_STATUS = {"status": "stale", "commit": "c" * 40, "reason": "graph at ccccccc, round HEAD aaaaaaa"}


@pytest.fixture
def faceted(tmp_path):
    """The ledger of a one-round review whose findings carry facets and whose metadata records the graph."""
    directory = tmp_path / ".sdlc/reviews/issue-#40/review-1"
    directory.mkdir(parents=True)
    (directory / "round-1.md").write_text(_FACETED)
    (directory / "round-1.meta.json").write_text(json.dumps({"head": "a" * 40, "graph": _GRAPH_STATUS}))
    state = _state([str(directory / "round-1.md")] * 2)
    state["rounds"] = state["rounds"][:1]
    state["graph"] = {
        "auto_update": "suppressed",
        "config": ".understand-anything/config.json",
        "active": False,
        "original": '{"autoUpdate": true}',
        "tracked": False,
        "refresh": "due",
    }
    return ledger.build(state, issue_number=40, review=1, repo=tmp_path, recorded=_recorded(), state_path="s.json")


def test_build_should_record_every_findings_facets(faceted):
    """Test each round records every open finding's severity, basis, origin and facets.

    Given:
        A round with a fully faceted blocking finding, an advisory with an
        unresolved subsystem and nature `none`, and a legacy advisory.
    When:
        The ledger is built.
    Then:
        Its findings map should carry each one's facets, the anchor as node
        and commit, and the legacy one's defaults.
    """
    # Act
    keys = ("severity", "basis", "origin", "subsystem", "nature", "anchor")
    findings = {i: {k: f[k] for k in keys} for i, f in faceted["rounds"][0]["findings"].items()}

    # Assert
    assert findings == {
        "B1": {"severity": "blocking", "basis": "defect", "origin": "baseline", "subsystem": "core",
               "nature": "correctness", "anchor": {"node": "function:src/app.py:run", "commit": "abc1234"}},
        "A1": {"severity": "advisory", "basis": "criterion", "origin": "baseline", "subsystem": "unresolved",
               "nature": "none", "anchor": None},
        "A2": {"severity": "advisory", "basis": "unrecorded", "origin": None, "subsystem": None,
               "nature": "unassigned", "anchor": None},
    }


def test_build_should_list_the_unresolved_subsystems(faceted):
    """Test a finding whose subsystem could not be resolved is reported, not dropped.

    Given:
        A round where A1's reference names no file.
    When:
        The ledger is built.
    Then:
        The round's unresolved_subsystems should name A1 only.
    """
    # Act
    unresolved = faceted["rounds"][0]["unresolved_subsystems"]

    # Assert
    assert unresolved == ["A1"]


def test_build_should_not_list_a_name_that_only_begins_with_the_reserved_word(tmp_path):
    """Test a resolved subsystem named like the reserved word is not reported unresolved.

    Given:
        A round whose B1 resolved to the subsystem `unresolved-legacy`.
    When:
        The ledger is built.
    Then:
        B1 should keep that subsystem, and only A1 (whose reference names no
        file) should be listed as unresolved.
    """
    # Arrange
    directory = tmp_path / ".sdlc/reviews/issue-#40/review-1"
    directory.mkdir(parents=True)
    (directory / "round-1.md").write_text(_FACETED.replace("**Subsystem:** core", "**Subsystem:** unresolved-legacy"))
    state = _state([str(directory / "round-1.md")] * 2)
    state["rounds"] = state["rounds"][:1]

    # Act
    built = ledger.build(state, issue_number=40, review=1, repo=tmp_path, recorded=_recorded(), state_path="s.json")

    # Assert
    assert built["rounds"][0]["findings"]["B1"]["subsystem"] == "unresolved-legacy"
    assert built["rounds"][0]["unresolved_subsystems"] == ["A1"]


def test_build_should_copy_the_rounds_graph_status_from_its_metadata(faceted):
    """Test the round records which of absent, incompatible or stale the graph was.

    Given:
        A round whose metadata recorded a stale graph.
    When:
        The ledger is built.
    Then:
        The round's graph should be that status.
    """
    # Assert
    assert faceted["rounds"][0]["graph"] == _GRAPH_STATUS


def test_build_should_record_no_graph_status_for_a_round_without_one(built):
    """Test a round whose metadata predates the graph status records none.

    Given:
        Rounds whose metadata carries only a head.
    When:
        The ledger is built.
    Then:
        Each round's graph should be None and no subsystem unresolved.
    """
    # Assert
    assert [r["graph"] for r in built["rounds"]] == [None, None]
    assert [r["unresolved_subsystems"] for r in built["rounds"]] == [[], []]


def test_build_should_record_the_auto_update_without_the_stored_config(faceted):
    """Test the ledger says what the run did to the graph's auto-update, minus the config text.

    Given:
        A run whose state recorded a suppressed auto-update with its original
        config text and a refresh due.
    When:
        The ledger is built.
    Then:
        The ledger's graph should carry the record without the original text.
    """
    # Assert
    assert faceted["graph"] == {
        "auto_update": "suppressed",
        "config": ".understand-anything/config.json",
        "active": False,
        "tracked": False,
        "refresh": "due",
    }


def test_build_should_record_no_auto_update_before_the_first_save(built):
    """Test a state that never recorded the auto-update gives the ledger none.

    Given:
        A state with no graph record.
    When:
        The ledger is built.
    Then:
        The ledger's graph should be None.
    """
    # Assert
    assert built["graph"] is None


def test_build_should_record_no_deferral_for_rounds_without_one(built):
    """Test the deferred list is present and empty when nothing is deferred.

    Given:
        Two rounds with no after-repair escalation.
    When:
        The ledger is built.
    Then:
        Every round should record an empty deferred list.
    """
    # Act
    deferred = [r["deferred"] for r in built["rounds"]]

    # Assert
    assert deferred == [[], []]


def test_build_should_list_a_rounds_deferrals_apart_from_its_open_counts(tmp_path):
    """Test a deferral is listed on its own and keeps its tier in the counts.

    Given:
        A one-round review whose blocking B1 is a deferral, beside an
        advisory and an incidental finding.
    When:
        The ledger is built.
    Then:
        The round should list B1, and only B1, as deferred, while B1 is still
        counted open in its tier and the advisory and incidental findings are
        not deferred.
    """
    # Arrange
    directory = tmp_path / ".sdlc/reviews/issue-#40/review-1"
    directory.mkdir(parents=True)
    text = _ROUND_1.replace(
        "**Basis:** defect — `pytest tests/test_app.py` — 1 failed\n",
        "**Basis:** defect — `pytest tests/test_app.py` — 1 failed\n"
        "**Escalated:** unconfirmed after repair — pytest tests/test_app.py passed at abc1234\n",
        1,
    )
    (directory / "round-1.md").write_text(text)
    (directory / "round-1.meta.json").write_text(json.dumps({"head": "a" * 40}))
    state = _state([str(directory / "round-1.md")] * 2)
    state["rounds"] = state["rounds"][:1]

    # Act
    data = ledger.build(state, issue_number=40, review=1, repo=tmp_path, recorded=_recorded(), state_path="s.json")

    # Assert
    round_1 = data["rounds"][0]
    assert round_1["deferred"] == ["B1"]
    assert round_1["open"]["blocking"]["baseline"] == 1
    assert round_1["findings"]["B1"]["severity"] == "blocking"


def test_build_should_keep_a_regression_origin_deferral_in_the_origin_lists(tmp_path):
    """Test the ledger's regression lists record origin, not gating.

    Given:
        Round 2 whose new B2, of origin regression of B1, is a deferral with
        no Nature line.
    When:
        The ledger is built.
    Then:
        Round 2 should list B2 as deferred and also in regressions and
        unassigned_natures, which record origin.
    """
    # Arrange
    paths = _write_rounds(tmp_path)
    origin = "**Origin:** regression of B1@1 (1111111)\n"
    escalated = "**Escalated:** unconfirmed after repair — pytest tests/test_caller.py passed at abc1234\n"
    Path(paths[1]).write_text(_ROUND_2.replace(origin, escalated + origin))

    # Act
    built = ledger.build(
        _state(paths), issue_number=40, review=1, repo=tmp_path, recorded=_recorded(), state_path="state.json"
    )

    # Assert
    second = built["rounds"][1]
    assert second["deferred"] == ["B2"]
    assert [r["id"] for r in second["regressions"]] == ["B2"]
    assert second["unassigned_natures"] == ["B2"]


# ---------------------------------------------------------------------------
# The control round and the noise floor
# ---------------------------------------------------------------------------


_FLOOR = {
    "new": {"advisory": {"judgement": 1}},
    "flipped": {"close": {"blocking": {"defect": 1}}, "reject": {}, "re-tier": {}},
    "disagreement": 1,
    "reviewers_per_role": 1,
    "roles": ["general-purpose"],
}


@pytest.fixture
def controlled(tmp_path):
    """The ledger of a review whose round 1 was followed by a control round over the same head, then round 2."""
    directory = tmp_path / ".sdlc/reviews/issue-#40/review-1"
    directory.mkdir(parents=True)
    paths = []
    for name, text, head in (
        ("round-1.md", _ROUND_1, "a" * 40),
        ("round-2.md", _ROUND_1, "a" * 40),
        ("round-3.md", _ROUND_2, "b" * 40),
    ):
        (directory / name).write_text(text)
        (directory / name.replace(".md", ".meta.json")).write_text(json.dumps({"head": head}))
        paths.append(str(directory / name))
    state = _state(paths)
    state["reverts"].append(dict(state["reverts"][0], round=1))
    state["rounds"] = [
        dict(state["rounds"][0], control=False, noise=None),
        {"document": paths[1], "round": 2, "loop_round": 1, "control": True, "noise_floor": _FLOOR,
         "noise": None, "elapsed": 90, "tokens_used": None, "verdict": {"verdict": "control"}},
        dict(state["rounds"][1], document=paths[2], round=3, control=False, noise="within noise"),
    ]
    return ledger.build(state, issue_number=40, review=1, repo=tmp_path, recorded=_recorded(), state_path="s.json")


def test_build_should_record_the_noise_floor_of_a_control_round(controlled):
    """Test the ledger carries the control round's noise floor at the top.

    Given:
        A review whose round 1 is followed by a control round at the same
        head with a measured floor.
    When:
        The ledger is built.
    Then:
        noise_floor should hold the floor's measurements plus the control
        round's document and head.
    """
    # Act
    floor = controlled["noise_floor"]

    # Assert
    assert floor == {
        **_FLOOR,
        "document": controlled["rounds"][1]["document"],
        "head": "a" * 40,
    }


def test_build_should_mark_the_control_round_and_record_no_commits_attempts_or_reverts(controlled):
    """Test the control round is listed, marked, and answers no remediation.

    Given:
        A control round at loop round 1, with a recorded commit and a revert
        of loop round 1.
    When:
        The ledger is built.
    Then:
        Only the control round should be marked control, keep loop round 1,
        and list no remediation commits, attempts or reverts, while round 1
        keeps its revert and round 2 its commits.
    """
    # Act
    first, control, second = controlled["rounds"]

    # Assert
    assert [r["control"] for r in controlled["rounds"]] == [False, True, False]
    assert [r["loop_round"] for r in controlled["rounds"]] == [1, 1, 2]
    assert control["remediation_commits"] == [] and control["attempts"] == [] and control["reverts"] == []
    assert len(first["reverts"]) == 1
    assert second["remediation_commits"] and second["attempts"]


def test_build_should_mark_a_later_rounds_noise_against_the_control_round(controlled):
    """Test the ledger carries each round's recorded noise mark.

    Given:
        A control round followed by round 2, whose new latents were marked
        within noise.
    When:
        The ledger is built.
    Then:
        The control round should carry no noise mark and round 2 its
        within noise mark.
    """
    # Act
    _, control, second = controlled["rounds"]

    # Assert
    assert (control["noise"], second["noise"]) == (None, "within noise")


def test_build_should_record_no_noise_floor_without_a_control_round(built):
    """Test a run without a control round builds as before.

    Given:
        A review of two counted rounds and no control round.
    When:
        The ledger is built.
    Then:
        It should have no noise_floor key, and every round should be marked
        not control with no noise mark.
    """
    # Act & assert
    assert "noise_floor" not in built
    assert [(r["control"], r["noise"]) for r in built["rounds"]] == [(False, None), (False, None)]


# ---------------------------------------------------------------------------
# Models per round and the comparison by model
# ---------------------------------------------------------------------------


def test_build_should_record_each_rounds_models_and_the_gates_settings(tmp_path):
    """Test the ledger carries the models behind each round and the gate's answer.

    Given:
        A state whose round 2 summary records its models and whose gate
        approved a sonnet reviewer, and whose round 1 records none.
    When:
        The ledger is built.
    Then:
        Round 2 should carry its reviewers by role, consolidator,
        remediator, source and notes; round 1 None; and the ledger the
        gate's model settings.
    """
    # Arrange
    paths = _write_rounds(tmp_path)
    state = _state(paths)
    models = {
        "reviewers": {"general-purpose": "sonnet"},
        "consolidator": "opus",
        "remediator": "opus",
        "source": "transcripts",
        "notes": ["a general-purpose reviewer ran on claude-opus-5-5, not sonnet"],
    }
    state["rounds"][1]["models"] = models
    state["models"] = {"reviewer": "sonnet", "remediator": "inherit"}

    # Act
    built = ledger.build(state, issue_number=40, review=1, repo=tmp_path, recorded=_recorded(), state_path="state.json")

    # Assert
    first, second = built["rounds"]
    assert first["models"] is None
    assert second["models"] == models
    assert built["model_settings"] == {"reviewer": "sonnet", "remediator": "inherit"}


def test_build_should_record_no_model_settings_for_a_state_without_them(built):
    """Test a run gated before models were recorded has none in its ledger.

    Given:
        A state with no models.
    When:
        The ledger is built.
    Then:
        model_settings should be None.
    """
    # Act & assert
    assert built["model_settings"] is None


# ---------------------------------------------------------------------------
# Schema 9: hands-off mode and overrides
# ---------------------------------------------------------------------------


def _auto_decision(kind: str, id: str, decision: str, review: int | None, rationale: str = "Needed.") -> dict:
    return {"kind": kind, "id": id, "decision": decision, "rationale": rationale, "round": 1, "review": review,
            "at": "2026-01-01T12:30:00Z"}


def test_build_should_record_the_gates_hands_off_mode_and_overrides(tmp_path):
    """Test the ledger records the gate's hands-off mode and per-run overrides (schema 9).

    Given:
        A state approved in hands-off mode with a max-remediation-lines
        override.
    When:
        The ledger is built.
    Then:
        auto_accept should be True and overrides should equal the state's,
        as a copy that does not alias the state.
    """
    # Arrange
    state = _state(_write_rounds(tmp_path))
    state["auto_accept"] = True
    state["overrides"] = {"max-remediation-lines": 400}

    # Act
    built = ledger.build(state, issue_number=40, review=1, repo=tmp_path, recorded=_recorded(), state_path="state.json")

    # Assert
    assert built["auto_accept"] is True
    assert built["overrides"] == {"max-remediation-lines": 400}
    built["overrides"]["max-rounds"] = 9
    assert state["overrides"] == {"max-remediation-lines": 400}


def test_build_should_record_no_hands_off_mode_overrides_or_decisions_for_a_state_without_them(built):
    """Test a run gated without hands-off mode records none of its fields' values.

    Given:
        A state with no auto_accept, overrides or auto_accepted keys.
    When:
        The ledger is built.
    Then:
        auto_accept should be False, overrides empty and auto_accepted
        empty.
    """
    # Act & assert
    assert built["auto_accept"] is False
    assert built["overrides"] == {}
    assert built["auto_accepted"] == []


def test_build_should_record_only_the_decisions_made_on_its_review(tmp_path):
    """Test a review's ledger records only its own hands-off decisions.

    Given:
        Decisions made on review 1, on review 2, and before any round
        (naming no review).
    When:
        Review 1's ledger is built.
    Then:
        It should hold the review-1 decision and the one naming no review,
        in the order made, as copies that do not alias the state.
    """
    # Arrange
    state = _state(_write_rounds(tmp_path))
    first = _auto_decision("scope", "abc1234", "accepted", 1)
    second = _auto_decision("confirm", "A2", "confirmed", 2)
    third = _auto_decision("unexpected-skill", "implement", "resolved", None)
    state["auto_accepted"] = [first, second, third]

    # Act
    built = ledger.build(state, issue_number=40, review=1, repo=tmp_path, recorded=_recorded(), state_path="state.json")

    # Assert
    assert built["auto_accepted"] == [first, third]
    built["auto_accepted"][0]["decision"] = "reverted"
    assert state["auto_accepted"][0]["decision"] == "accepted"


def _round_entry(
    *, reviewers=None, remediator=None, latent=(), attempts=(), tokens=None, verdict="continue", loop_round=1,
    recorded=True, control=False,
):
    """Return a ledger round as compare_models reads it."""
    entry = {
        "loop_round": loop_round,
        "control": control,
        "latent": list(latent),
        "attempts": [{"outcome": outcome} for outcome in attempts],
        "budget": {"tokens_weighted": tokens},
        "verdict": verdict,
    }
    if recorded:
        entry["models"] = {"reviewers": dict(reviewers or {}), "remediator": remediator}
    return entry


def _ledger(*rounds, per_role=2, ended=None):
    run = {"baseline": {"reviewers_per_role": per_role}, "rounds": list(rounds)}
    if ended is not None:
        run["resume"] = {"ended": ended}
    return run


def _two_model_ledgers():
    """Return a clean sonnet-reviewer ledger and a clean opus-reviewer one, two reviewers per role."""
    sonnet = _ledger(
        _round_entry(reviewers={"general-purpose": "sonnet"}, tokens=1_000, loop_round=1),
        _round_entry(reviewers={"general-purpose": "sonnet"}, remediator="opus", latent=["A2", "A3"],
                     attempts=["strategy-right", "strategy-wrong"], tokens=1_300, loop_round=2),
        _round_entry(reviewers={"general-purpose": "sonnet"}, remediator="opus", attempts=["strategy-right"],
                     tokens=1_500, verdict="clean", loop_round=3),
    )
    opus = _ledger(
        _round_entry(reviewers={"general-purpose": "claude-opus-5-5", "python": "opus"}, tokens=5_000, loop_round=1),
        _round_entry(reviewers={"general-purpose": "opus", "python": "opus"}, remediator="opus",
                     latent=["A9"], attempts=["execution-poor"], tokens=6_000, verdict="clean", loop_round=2),
    )
    return [sonnet, opus]


def test_compare_models_should_group_rounds_by_reviewer_model():
    """Test the reviewer grouping keys each model and counts its ledgers and rounds.

    Given:
        Two clean ledgers, one wholly on sonnet reviewers and one wholly on
        opus, two reviewers per role, with latents, attempts and running
        token totals per round.
    When:
        compare_models is called.
    Then:
        Each reviewer model should be a key, counting its ledgers and
        rounds.
    """
    # Arrange
    ledgers = _two_model_ledgers()

    # Act
    result = ledger.compare_models(ledgers)["reviewer"]

    # Assert
    assert set(result) == {"sonnet", "opus"}
    assert result["sonnet"]["ledgers"] == 1 and result["sonnet"]["rounds"] == 3
    assert result["opus"]["ledgers"] == 1 and result["opus"]["rounds"] == 2


def test_compare_models_should_normalise_latents_per_reviewer():
    """Test each model's latents are counted over the rounds after the first and normalised per reviewer.

    Given:
        Two clean ledgers, one wholly on sonnet reviewers and one wholly on
        opus, two reviewers per role, with latents, attempts and running
        token totals per round.
    When:
        compare_models is called.
    Then:
        Each model should count its latents over the rounds after the
        first, and divide them per round per reviewer.
    """
    # Arrange
    ledgers = _two_model_ledgers()

    # Act
    result = ledger.compare_models(ledgers)["reviewer"]

    # Assert
    assert result["sonnet"]["latent_rounds"] == 2 and result["sonnet"]["latents"] == 2
    assert result["sonnet"]["latents_per_reviewer"] == 2 / (2 * 2)
    assert result["opus"]["latents_per_reviewer"] == 1 / (2 * 2)


def test_compare_models_should_share_outcomes_per_model():
    """Test each model counts its attempts and each outcome's share of them.

    Given:
        Two clean ledgers, one wholly on sonnet reviewers and one wholly on
        opus, two reviewers per role, with latents, attempts and running
        token totals per round.
    When:
        compare_models is called.
    Then:
        Each model should count its attempts and give each outcome's
        share of them.
    """
    # Arrange
    ledgers = _two_model_ledgers()

    # Act
    result = ledger.compare_models(ledgers)["reviewer"]

    # Assert
    assert result["sonnet"]["attempts"] == 3
    assert result["sonnet"]["strategy-right"] == 2 / 3
    assert result["sonnet"]["strategy-wrong"] == 1 / 3
    assert result["sonnet"]["execution-poor"] == 0
    assert result["opus"]["execution-poor"] == 1


def test_compare_models_should_list_rounds_to_clean():
    """Test each model lists the loop rounds its ledgers took to come clean.

    Given:
        Two clean ledgers, one wholly on sonnet reviewers and one wholly on
        opus, two reviewers per role, with latents, attempts and running
        token totals per round.
    When:
        compare_models is called.
    Then:
        Each model should list its ledgers' loop rounds to clean.
    """
    # Arrange
    ledgers = _two_model_ledgers()

    # Act
    result = ledger.compare_models(ledgers)["reviewer"]

    # Assert
    assert result["sonnet"]["rounds_to_clean"] == [3]
    assert result["opus"]["rounds_to_clean"] == [2]


def test_compare_models_should_average_tokens_per_round():
    """Test each model averages the tokens its rounds spent, from the running totals.

    Given:
        Two clean ledgers, one wholly on sonnet reviewers and one wholly on
        opus, two reviewers per role, with latents, attempts and running
        token totals per round.
    When:
        compare_models is called.
    Then:
        Each model should average the tokens per round, taken as the
        differences of the running totals.
    """
    # Arrange
    ledgers = _two_model_ledgers()

    # Act
    result = ledger.compare_models(ledgers)["reviewer"]

    # Assert
    assert result["sonnet"]["tokens_per_round"] == (300 + 200) / 2
    assert result["opus"]["tokens_per_round"] == 1_000


def test_compare_models_should_group_a_ledger_without_models_as_unrecorded():
    """Test a ledger written before schema 6 still counts, as unrecorded.

    Given:
        A ledger whose rounds carry no models field, with an attempt.
    When:
        compare_models is called.
    Then:
        Both groupings should hold its rounds under `unrecorded`.
    """
    # Arrange
    old = _ledger(
        _round_entry(recorded=False),
        _round_entry(recorded=False, attempts=["strategy-right"], loop_round=2, verdict="clean"),
    )

    # Act
    result = ledger.compare_models([old])

    # Assert
    assert list(result["reviewer"]) == [ledger.UNRECORDED_MODEL]
    assert list(result["remediator"]) == [ledger.UNRECORDED_MODEL]
    assert result["reviewer"]["unrecorded"]["rounds"] == 2
    assert result["reviewer"]["unrecorded"]["strategy-right"] == 1
    assert result["reviewer"]["unrecorded"]["rounds_to_clean"] == [2]


def test_compare_models_should_leave_a_round_without_a_remediator_out_of_the_remediator_grouping():
    """Test loop round 1 and the control round say nothing about a remediator.

    Given:
        A ledger whose first round records models with no remediator and
        whose second records the remediator sonnet.
    When:
        compare_models is called.
    Then:
        The remediator grouping should count only the second round, under
        sonnet, and no unrecorded group.
    """
    # Arrange
    run = _ledger(
        _round_entry(reviewers={"general-purpose": "opus"}),
        _round_entry(reviewers={"general-purpose": "opus"}, remediator="claude-sonnet-5-5", loop_round=2),
    )

    # Act
    result = ledger.compare_models([run])["remediator"]

    # Assert
    assert list(result) == ["sonnet"]
    assert result["sonnet"]["rounds"] == 1


def test_compare_models_should_group_a_later_round_with_an_unknown_remediator_as_unrecorded():
    """Test a remediated round whose remediator is unknown is counted, not dropped.

    Given:
        A ledger whose loop round 1 and control round record no remediator,
        as no remediation precedes them, and whose loop round 2 records
        models with a null remediator and an attempt.
    When:
        compare_models is called.
    Then:
        The remediator grouping should count loop round 2 and its attempt
        under `unrecorded`, and neither loop round 1 nor the control round.
    """
    # Arrange
    run = _ledger(
        _round_entry(reviewers={"general-purpose": "opus"}),
        _round_entry(reviewers={"general-purpose": "opus"}, loop_round=2, attempts=["strategy-right"]),
        _round_entry(reviewers={"general-purpose": "opus"}, loop_round=2, control=True),
    )

    # Act
    result = ledger.compare_models([run])["remediator"]

    # Assert
    assert list(result) == [ledger.UNRECORDED_MODEL]
    assert result["unrecorded"]["rounds"] == 1
    assert result["unrecorded"]["attempts"] == 1


def test_compare_models_should_join_a_rounds_mixed_reviewer_models():
    """Test a round whose roles ran on different models is its own group.

    Given:
        A round whose general-purpose reviewers ran on sonnet and python
        reviewers on opus.
    When:
        compare_models is called.
    Then:
        The round should fall in the `opus+sonnet` reviewer group.
    """
    # Arrange
    run = _ledger(_round_entry(reviewers={"general-purpose": "sonnet", "python": "opus"}))

    # Act
    result = ledger.compare_models([run])["reviewer"]

    # Assert
    assert list(result) == ["opus+sonnet"]


def test_compare_models_should_count_a_run_that_ended_clean_after_a_batched_confirmation():
    """Test the recorded ending, not the last verdict, decides a clean run.

    Given:
        A ledger whose last round's verdict is confirm and whose recorded
        ending is clean.
    When:
        compare_models is called.
    Then:
        Its loop rounds should count toward rounds to clean.
    """
    # Arrange
    run = _ledger(
        _round_entry(reviewers={"general-purpose": "opus"}),
        _round_entry(reviewers={"general-purpose": "opus"}, remediator="opus", loop_round=2, verdict="confirm"),
        ended={"condition": "clean", "at": "2026-01-01T00:00:00+00:00"},
    )

    # Act
    result = ledger.compare_models([run])["reviewer"]

    # Assert
    assert result["opus"]["rounds_to_clean"] == [2]


@pytest.mark.parametrize(
    ("verdict", "ended"),
    [
        ("clean", {"condition": "stop", "at": "2026-01-01T00:00:00+00:00"}),
        ("confirm", None),
    ],
    ids=["ended-stop", "running-at-confirm"],
)
def test_compare_models_should_not_count_a_run_that_did_not_end_clean(verdict, ended):
    """Test a stopped run, or one still awaiting its confirmation, has no rounds to clean.

    Given:
        A ledger that ended on a stop, or one with no recorded ending whose
        last round's verdict is confirm.
    When:
        compare_models is called.
    Then:
        Its reviewer group should list no rounds to clean.
    """
    # Arrange
    run = _ledger(
        _round_entry(reviewers={"general-purpose": "opus"}),
        _round_entry(reviewers={"general-purpose": "opus"}, remediator="opus", loop_round=2, verdict=verdict),
        ended=ended,
    )

    # Act
    result = ledger.compare_models([run])["reviewer"]

    # Assert
    assert result["opus"]["rounds_to_clean"] == []


def test_compare_models_should_count_a_round_without_models_as_one_role():
    """Test an unrecorded round's latents are normalised by one role, an upper bound.

    Given:
        A ledger before schema 6, two reviewers per role, whose second
        round found four latents.
    When:
        compare_models is called.
    Then:
        The unrecorded group's latents per reviewer should be the latents
        over the reviewers per role alone.
    """
    # Arrange
    old = _ledger(
        _round_entry(recorded=False),
        _round_entry(recorded=False, latent=["A1", "A2", "A3", "A4"], loop_round=2),
        per_role=2,
    )

    # Act
    metrics = ledger.compare_models([old])["reviewer"][ledger.UNRECORDED_MODEL]

    # Assert
    assert metrics["reviewer_rounds"] == 2
    assert metrics["latents_per_reviewer"] == 4 / 2


def test_compare_models_should_split_a_roles_joined_models():
    """Test a role recorded under two models joins both rather than the first alias its value names.

    Given:
        A round whose only role, general-purpose, ran reviewers on sonnet
        and opus, recorded as sonnet+opus.
    When:
        compare_models is called.
    Then:
        The round should fall in the opus+sonnet reviewer group, joining
        both models, and not under the first alias the value names.
    """
    # Arrange
    run = _ledger(_round_entry(reviewers={"general-purpose": "sonnet+opus"}))

    # Act
    result = ledger.compare_models([run])["reviewer"]

    # Assert
    assert list(result) == ["opus+sonnet"]


def test_compare_models_should_not_count_rounds_to_clean_for_a_ledger_across_groups():
    """Test a run that changed reviewer model mid-run credits neither model with its ending.

    Given:
        A clean ledger whose first round ran sonnet reviewers and second
        opus.
    When:
        compare_models is called.
    Then:
        Neither reviewer group should list rounds to clean, while each
        counts the ledger.
    """
    # Arrange
    run = _ledger(
        _round_entry(reviewers={"general-purpose": "sonnet"}),
        _round_entry(reviewers={"general-purpose": "opus"}, remediator="opus", loop_round=2, verdict="clean"),
    )

    # Act
    result = ledger.compare_models([run])["reviewer"]

    # Assert
    assert result["sonnet"]["rounds_to_clean"] == [] and result["opus"]["rounds_to_clean"] == []
    assert result["sonnet"]["ledgers"] == 1 and result["opus"]["ledgers"] == 1


def test_compare_models_should_return_none_rates_without_their_counts():
    """Test a rate with nothing under it is None, not zero.

    Given:
        A one-round ledger with no attempts, no latent round and no token
        count.
    When:
        compare_models is called.
    Then:
        Its latents per reviewer, outcome shares and tokens per round
        should be None.
    """
    # Arrange
    run = _ledger(_round_entry(reviewers={"general-purpose": "haiku"}))

    # Act
    metrics = ledger.compare_models([run])["reviewer"]["haiku"]

    # Assert
    assert metrics["latents_per_reviewer"] is None
    assert [metrics[o] for o in ledger.OUTCOMES] == [None, None, None]
    assert metrics["tokens_per_round"] is None


def test_compare_models_should_return_empty_groupings_without_ledgers():
    """Test comparing no ledgers yields both groupings, each empty.

    Given:
        No ledgers.
    When:
        compare_models is called.
    Then:
        It should return an empty reviewer and an empty remediator grouping.
    """
    # Act
    result = ledger.compare_models([])

    # Assert
    assert result == {"reviewer": {}, "remediator": {}}


_MODEL_NAMES = st.sampled_from(["opus", "sonnet", "haiku", "claude-opus-5-5", None])

_ROUNDS = st.lists(
    st.builds(
        lambda reviewer, remediator, outcomes, latent, recorded: _round_entry(
            reviewers={"general-purpose": reviewer} if reviewer else {},
            remediator=remediator,
            attempts=outcomes,
            latent=[f"A{i}" for i in range(latent)],
            recorded=recorded,
        ),
        _MODEL_NAMES,
        _MODEL_NAMES,
        st.lists(st.sampled_from(ledger.OUTCOMES), max_size=3),
        st.integers(0, 3),
        st.booleans(),
    ),
    min_size=1,
    max_size=5,
)


@settings(max_examples=150, deadline=None)
@given(ledgers=st.lists(_ROUNDS.map(lambda rounds: _ledger(*rounds)), min_size=1, max_size=3))
def test_compare_models_should_account_for_every_round_and_attempt(ledgers):
    """Test the reviewer grouping partitions the rounds and the outcome shares are shares.

    Given:
        Any ledgers of rounds with or without recorded models, any reviewer
        and remediator models, attempts of any outcome and any latents.
    When:
        compare_models is called.
    Then:
        The reviewer groups' rounds, attempts and latents should sum to the
        ledgers' totals, and each group with attempts should have outcome
        shares that sum to 1.
    """
    # Arrange
    rounds = [r for led in ledgers for r in led["rounds"]]

    # Act
    result = ledger.compare_models(ledgers)["reviewer"]

    # Assert
    assert sum(m["rounds"] for m in result.values()) == len(rounds)
    assert sum(m["attempts"] for m in result.values()) == sum(len(r["attempts"]) for r in rounds)
    assert sum(m["latents"] for m in result.values()) == sum(
        len(r["latent"]) for led in ledgers for r in led["rounds"][1:]
    )
    for metrics in result.values():
        if metrics["attempts"]:
            assert sum(metrics[o] for o in ledger.OUTCOMES) == pytest.approx(1)


# ---------------------------------------------------------------------------
# The summary's counts
# ---------------------------------------------------------------------------


def _summary_state(paths: list[str], **changes) -> dict:
    """A run's state over ``paths`` with two batched confirmations, its last round gating B1 and B2, and ``changes`` applied."""
    state = _state(paths)
    state["history"] = [
        {"at": "2026-01-01T12:00:00Z", "event": "gate"},
        {"at": "2026-01-01T13:00:00Z", "event": "confirm", "confirmed": ["B1", "A2"], "declined": ["I1"]},
        {"at": "2026-01-01T14:00:00Z", "event": "confirm", "confirmed": ["B2"], "declined": []},
    ]
    state["rounds"][-1]["gating"] = ["B1", "B2"]
    state.update(changes)
    return state


def _counts_ledger(*rounds: dict) -> dict:
    """A ledger of hand-built rounds, each defaulting every field summary_counts reads to empty."""
    empty = {"closed": [], "rejected": [], "regressions": [], "latent": [], "attempts": [], "findings": {}}
    return {"rounds": [empty | r for r in rounds]}


def test_build_should_record_each_rounds_rejected_ids(tmp_path):
    """Test a ledger round records the ids of its Rejected in earlier passes ledger (schema 7).

    Given:
        Review 1's round 2 listing A1 under Rejected in earlier passes.
    When:
        The ledger is built.
    Then:
        Round 1 should record no rejected ids and round 2 should record A1.
    """
    # Arrange
    paths = _write_rounds(tmp_path)
    Path(paths[1]).write_text(
        _ROUND_2.replace("## Dispositions this round", "## Rejected in earlier passes\n\n- `A1` — rejected\n\n## Dispositions this round")
    )

    # Act
    built = ledger.build(_state(paths), issue_number=40, review=1, repo=tmp_path, recorded=_recorded())

    # Assert
    assert [r["rejected"] for r in built["rounds"]] == [[], ["A1"]]


def test_summary_counts_should_derive_every_token_from_the_ledger_and_state(built):
    """Test each figure the summary states comes from the ledger or the run's state.

    Given:
        The two-round ledger of review 1 (A1 closed, B2 a regression, A2
        latent and advisory, I1 incidental, B1 execution-poor, A1
        strategy-right, one revert) and a state whose last round gates B1
        and B2 and whose two confirmations confirmed three and declined one.
    When:
        summary_counts is called.
    Then:
        It should return each token's figure, the condition being the
        running run's status.
    """
    # Arrange
    state = _summary_state([r["document"] for r in built["rounds"]])

    # Act
    counts = ledger.summary_counts(state, [built])

    # Assert
    assert counts == {
        "rounds": 2,
        "closed": 1,
        "rejected": 0,
        "confirmed": 3,
        "declined": 1,
        "gating": 2,
        "advisory_debt": 1,
        "incidental": 1,
        "regressions": 1,
        "reverts": 1,
        "latent": 1,
        "strategy_right": 1,
        "strategy_wrong": 0,
        "execution_poor": 1,
        "condition": "running",
        "detail": "none",
        "per_round": (
            "- round 1: 0 regression(s), 0 revert(s), 0 latent; remediations 0 strategy-right, 0 strategy-wrong, 0 execution-poor\n"
            "- round 2: 1 regression(s), 1 revert(s), 1 latent; remediations 1 strategy-right, 0 strategy-wrong, 1 execution-poor"
        ),
        "auto_accepted": "none",
    }
    assert list(counts) == list(ledger.SUMMARY_TOKENS)


def test_summary_counts_should_sum_over_reviews_and_count_only_rejections_still_closed():
    """Test sums run over every ledger and rejected counts each review's last round's rejections not reopened.

    Given:
        Two ledgers: review 1's last round rejecting A1 and A2 with A2 open
        again, and review 2's rejecting A3; a closure, a regression and a
        latent in each, and a state with three rounds, one of them control.
    When:
        summary_counts is called.
    Then:
        rejected should be 2 (A1, A3), closed, regressions and latent 2
        each, and rounds 2 (the control round excluded).
    """
    # Arrange
    first = _counts_ledger(
        {"closed": ["B1"], "regressions": [{"id": "B2"}], "latent": ["A9"], "rejected": ["A1"]},
        {"rejected": ["A1", "A2"], "findings": {"A2": {"severity": "advisory"}}},
    )
    second = _counts_ledger({"closed": ["B7"], "regressions": [{"id": "B8"}], "latent": ["A8"], "rejected": ["A3"]})
    state = {
        "status": "running", "ended": None, "escalation": None, "history": [], "reverts": [],
        "rounds": [
            {"document": "review-1/round-1.md"},
            {"document": "review-1/round-2.md", "control": True},
            {"document": "review-2/round-1.md", "gating": []},
        ],
    }

    # Act
    counts = ledger.summary_counts(state, [first, second])

    # Assert
    assert (counts["rejected"], counts["closed"], counts["regressions"], counts["latent"], counts["rounds"]) == (2, 2, 2, 2, 2)


def test_summary_counts_should_not_count_a_gating_advisory_as_debt():
    """Test an advisory finding that gates is counted as gating, not as advisory debt.

    Given:
        A last round with advisories A1 (gating, as an unconfirmed deferral)
        and A2, and incidental I1.
    When:
        summary_counts is called.
    Then:
        gating should be 1, advisory_debt 1 and incidental 1.
    """
    # Arrange
    findings = {"A1": {"severity": "advisory"}, "A2": {"severity": "advisory"}, "I1": {"severity": "incidental"}}
    state = {"status": "running", "ended": None, "escalation": None, "history": [], "rounds": [{"document": "review-1/round-1.md", "gating": ["A1"]}]}

    # Act
    counts = ledger.summary_counts(state, [_counts_ledger({"findings": findings})])

    # Assert
    assert (counts["gating"], counts["advisory_debt"], counts["incidental"]) == (1, 1, 1)


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        (
            {"ended": {"condition": "clean"}, "escalation": {"reason": "scope", "detail": "x"}, "status": "finished"},
            ("clean", "none"),
        ),
        (
            {"ended": None, "escalation": {"reason": "stall-rounds", "detail": "no finding closed in the last 3 round(s)"}, "status": "escalated"},
            ("stall-rounds", "no finding closed in the last 3 round(s)"),
        ),
        ({"ended": None, "escalation": {"reason": "regression-trip", "detail": ""}, "status": "escalated"}, ("regression-trip", "none")),
        ({"ended": None, "escalation": None, "status": "running"}, ("running", "none")),
    ],
)
def test_summary_counts_should_name_the_ending_else_the_escalation_else_the_status(changes, expected):
    """Test the condition and detail tokens name how the run ended, falling back in order.

    Given:
        A run that ended, one escalated with or without a detail, or one
        still running.
    When:
        summary_counts is called with no ledgers.
    Then:
        condition should be the ended condition, the escalation's reason, or
        the status; detail the escalation's detail verbatim on an
        escalation, else none; and per_round none.
    """
    # Arrange
    state = {"history": [], "rounds": []} | changes

    # Act
    counts = ledger.summary_counts(state, [])

    # Assert
    assert (counts["condition"], counts["detail"]) == expected
    assert counts["per_round"] == "none"
    assert counts["auto_accepted"] == "none"
    assert all(
        counts[t] == 0
        for t in ledger.SUMMARY_TOKENS
        if t not in ("condition", "detail", "per_round", "auto_accepted")
    )


def _auto_summary(tmp_path: Path) -> tuple[dict, dict]:
    """A hands-off run's state with two decisions whose rationales name ids and paths, and its review-1 ledger."""
    paths = _write_rounds(tmp_path)
    built = ledger.build(
        _state(paths), issue_number=40, review=1, repo=tmp_path, recorded=_recorded(), state_path="state.json"
    )
    state = _summary_state(
        paths,
        issue=40,
        auto_accept=True,
        auto_accepted=[
            {"kind": "scope", "id": "abc1234", "decision": "accepted",
             "rationale": "The fix for B2 needs the caller's new argument.", "round": 2, "review": 1,
             "at": "2026-01-01T13:30:00Z"},
            {"kind": "confirm", "id": "A2", "decision": "declined",
             "rationale": "Notes at .sdlc/reviews/issue-#40/review-1/round-2.md show the name is current.",
             "round": 2, "review": 2, "at": "2026-01-01T14:30:00Z"},
        ],
    )
    return state, built


def test_summary_counts_should_list_each_auto_accepted_decision_without_its_id(tmp_path):
    """Test the auto_accepted token lists each decision with ids and artifact paths scrubbed.

    Given:
        A hands-off run with a scope decision whose rationale names B2 and
        a confirm decision whose rationale names a round document's path.
    When:
        summary_counts is called.
    Then:
        auto_accepted should hold one "- <kind>, <decision>: " line per
        decision, with no finding id, commit id or artifact path left, and
        the rest of each rationale kept.
    """
    # Arrange
    state, built = _auto_summary(tmp_path)

    # Act
    counts = ledger.summary_counts(state, [built])

    # Assert
    lines = counts["auto_accepted"].splitlines()
    assert len(lines) == 2
    assert lines[0].startswith("- scope, accepted: ")
    assert lines[1].startswith("- confirm, declined: ")
    for line in lines:
        assert "abc1234" not in line and ".sdlc/" not in line and "review-1/" not in line
        assert not re.search(r"\bB2\b", line) and not re.search(r"\bA2\b", line)
    assert "needs the caller's new argument" in lines[0]
    assert "show the name is current" in lines[1]


def test_summary_counts_should_render_decisions_a_pr_body_lint_passes(tmp_path):
    """Test the default summary's auto-accepted block passes the PR-body lint.

    Given:
        A hands-off run whose decisions' rationales name a finding id and
        an artifact path.
    When:
        The default summary prose is rendered from summary_counts.
    Then:
        The body should hold the Auto-accepted block and residue_in_text
        should find no id or path in it, though it finds one in the raw
        rationale.
    """
    # Arrange
    state, built = _auto_summary(tmp_path)

    # Act
    body = ledger.render_summary(ledger.DEFAULT_SUMMARY_PROSE, ledger.summary_counts(state, [built]))

    # Assert
    assert iterate.residue_in_text(body, state, kinds=("id", "path")) == []
    assert "Auto-accepted:\n- scope, accepted: " in body
    assert iterate.residue_in_text(state["auto_accepted"][1]["rationale"], state, kinds=("id", "path")) != []


def test_round_lines_should_give_each_counted_rounds_attribution_noise_and_models():
    """Test each counted round renders one line with its figures, noise mark and models.

    Given:
        A ledger with a control round, a round with a regression, a revert,
        a latent, a strategy-wrong attempt, an above-noise mark and recorded
        models with a note, and a noise floor measured by the control round.
    When:
        round_lines is called.
    Then:
        It should skip the control round and return the counted round's line,
        then the noise floor's line.
    """
    # Arrange
    models = {"reviewers": {"qa": "sonnet", "docs": "opus"}, "consolidator": "opus", "remediator": None, "notes": ["qa ran on haiku"]}
    entry = _counts_ledger(
        {"loop_round": 1, "control": True},
        {
            "loop_round": 2,
            "regressions": [{"id": "B2"}],
            "reverts": [{"sha": "abc"}],
            "latent": ["A3"],
            "attempts": [{"outcome": ledger.STRATEGY_WRONG}],
            "noise": "above noise",
            "models": models,
        },
    ) | {"noise_floor": {"document": "d/review-1/round-2.md"}}

    # Act
    lines = ledger.round_lines([entry])

    # Assert
    assert lines == [
        "- round 2: 1 regression(s), 1 revert(s), 1 latent; remediations 0 strategy-right, 1 strategy-wrong, "
        "0 execution-poor; above noise; models docs opus, qa sonnet, consolidator opus (qa ran on haiku)",
        "- noise floor: measured by the control round",
    ]


def test_render_summary_should_render_the_per_round_lines_and_the_detail_from_the_counts(built, tmp_path):
    """Test {{per_round}} and {{detail}} render the ledger's per-round block and the escalation's detail verbatim.

    Given:
        The two-round ledger of review 1 and a state escalated with a detail.
    When:
        summary_counts feeds render_summary a prose using both tokens, twice.
    Then:
        Both renderings should be the same bytes, the detail verbatim and one
        line per round.
    """
    # Arrange
    detail = "no finding closed in the last 3 round(s)"
    state = _summary_state(
        [r["document"] for r in built["rounds"]],
        status="escalated",
        escalation={"reason": "stall-rounds", "detail": detail},
    )
    prose = "Ended: {{condition}} ({{detail}}).\n{{per_round}}"

    # Act
    first = ledger.render_summary(prose, ledger.summary_counts(state, [built]))
    second = ledger.render_summary(prose, ledger.summary_counts(state, [built]))

    # Assert
    assert first.encode() == second.encode()
    lines = first.splitlines()
    assert lines[0] == f"Ended: stall-rounds ({detail})."
    assert [line.split(":", 1)[0] for line in lines[1:]] == ["- round 1", "- round 2"]


@pytest.mark.parametrize(
    "prose",
    [
        "Closed 12 findings.",
        "12 findings were closed.",
        "3 advisory findings remain.",
        "We ran four rounds.",
        "Rounds: 4.",
        "Rounds run: 4.",
        "rejected=2",
        "Round 3 was clean.",
        "2 regressions and 1 revert.",
        "Twenty attempts.",
        "latent: 0",
        "attempts 5",
        "Findings (12) closed.",
        "Rounds [3] ran.",
        "rejected ( 2 )",
    ],
)
def test_prose_problems_should_refuse_a_count_typed_next_to_a_count_word(prose):
    """Test a number within one word of a count word, either side, is refused.

    Given:
        Prose typing a count in digits or words before or after a count
        word, possibly with one word, a colon or an opening parenthesis or
        bracket between.
    When:
        prose_problems is called.
    Then:
        It should name a typed count on line 1.
    """
    # Act
    problems = ledger.prose_problems(prose)

    # Assert
    assert problems and all(p.startswith("line 1: typed count `") for p in problems)


@pytest.mark.parametrize(
    "prose",
    [
        "Closed {{closed}} findings over {{rounds}} rounds.",
        "Rounds run: {{rounds}}; findings rejected: {{ rejected }}.",
        "B4 closed; see #3 findings thread and commit abc1234 reverted.",
        "The 2nd round was clean.",
        "Python 3.13 runs it; 4 tests passed.",
        "Ended: {{condition}} ({{detail}}). Per round:\n{{per_round}}",
    ],
)
def test_prose_problems_should_accept_tokens_ids_and_numbers_away_from_count_words(prose):
    """Test tokens, finding ids, issue numbers, ordinals and unrelated numbers pass.

    Given:
        Prose writing counts as tokens and naming other numbers that are not counts.
    When:
        prose_problems is called.
    Then:
        It should return nothing.
    """
    # Act & assert
    assert ledger.prose_problems(prose) == []


def test_prose_problems_should_list_every_problem_with_its_line():
    """Test each unknown token and typed count is listed, in order, by line.

    Given:
        Two lines: the first with an unknown token and a typed count, the
        second with an empty token.
    When:
        prose_problems is called.
    Then:
        It should list all three, the first two on line 1 and the last on line 2.
    """
    # Arrange
    prose = "Ran {{passes}} and closed 12.\nLeft {{}}."

    # Act
    problems = ledger.prose_problems(prose)

    # Assert
    assert problems == [
        "line 1: unknown token `{{passes}}`",
        "line 1: typed count `closed 12` — write its {{token}}",
        "line 2: unknown token `{{}}`",
    ]


@pytest.mark.parametrize(
    "line",
    [
        "round 1: 1 open (1 blocking), baseline, 0 closed, 0 rejected, 0 carried",
        "round 2: 1 open (1 blocking), 0 new, 2 closed, 0 rejected, 1 carried",
    ],
)
def test_prose_problems_should_refuse_an_overview_rounds_line(line):
    """Test a line of the overview's `Rounds:` form is refused as typed counts.

    Given:
        A round line as the overview renders it, with `baseline` or with
        closed and carried counts.
    When:
        prose_problems is called on it.
    Then:
        It should report a typed count.
    """
    # Act
    problems = ledger.prose_problems(line)

    # Assert
    assert any("typed count" in p for p in problems)


def test_default_summary_prose_should_use_every_token_and_type_no_count():
    """Test the prose rendered when the agent gives none states every figure and is valid.

    Given:
        DEFAULT_SUMMARY_PROSE.
    When:
        Its tokens and problems are read.
    Then:
        It should name every SUMMARY_TOKENS token and have no problems.
    """
    # Act
    tokens = set(re.findall(r"\{\{(\w+)\}\}", ledger.DEFAULT_SUMMARY_PROSE))

    # Assert
    assert tokens == set(ledger.SUMMARY_TOKENS)
    assert ledger.prose_problems(ledger.DEFAULT_SUMMARY_PROSE) == []


def test_render_summary_should_put_each_figure_in_place_of_its_token():
    """Test the renderer substitutes every token, spaced or not, and nothing else.

    Given:
        Prose with {{rounds}}, {{ closed }} and {{condition}}, and counts for them.
    When:
        render_summary is called.
    Then:
        It should return the prose with the figures in place.
    """
    # Arrange
    counts = dict.fromkeys(ledger.SUMMARY_TOKENS, 0) | {"rounds": 3, "closed": 11, "condition": "clean"}

    # Act
    rendered = ledger.render_summary("Ended {{condition}} after {{rounds}} rounds; {{ closed }} closed.", counts)

    # Assert
    assert rendered == "Ended clean after 3 rounds; 11 closed."


def test_render_summary_should_raise_listing_every_problem():
    """Test the renderer refuses invalid prose with every problem, not the first.

    Given:
        Prose with a typed count and an unknown token.
    When:
        render_summary is called.
    Then:
        It should raise ValueError whose lines are prose_problems' lines.
    """
    # Arrange
    prose = "12 findings closed; {{bogus}}."

    # Act & assert
    with pytest.raises(ValueError) as raised:
        ledger.render_summary(prose, dict.fromkeys(ledger.SUMMARY_TOKENS, 0))
    assert str(raised.value).splitlines() == ledger.prose_problems(prose)


def test_render_summary_should_render_a_token_broken_across_lines_as_plain_text():
    """Test a `{{…}}` split over two lines is neither a token nor an error.

    Given:
        Prose holding an unknown name in braces broken across a line, and
        a known token broken the same way.
    When:
        prose_problems and render_summary are called.
    Then:
        prose_problems should report nothing, and render_summary should
        return the prose unchanged rather than raise.
    """
    # Arrange
    prose = "x {{foo\nbar}} y {{closed\n}}"

    # Act
    problems = ledger.prose_problems(prose)
    rendered = ledger.render_summary(prose, dict.fromkeys(ledger.SUMMARY_TOKENS, 0))

    # Assert
    assert problems == []
    assert rendered == prose


_TEXT_TOKENS = {
    "condition": st.sampled_from(["clean", "max-rounds", "running"]),
    "detail": st.sampled_from(["none", "no finding closed in the last 3 round(s)"]),
    "per_round": st.sampled_from(["none", "- round 1: 0 regression(s), 0 revert(s), 0 latent; remediations 0 strategy-right, 0 strategy-wrong, 0 execution-poor"]),
}
_COUNTS = st.fixed_dictionaries({t: _TEXT_TOKENS.get(t, st.integers(0, 999)) for t in ledger.SUMMARY_TOKENS})
_PROSE = st.lists(
    st.one_of(st.sampled_from([f"{{{{{t}}}}}" for t in ledger.SUMMARY_TOKENS]), st.sampled_from(["Ended:", "and", "the", ";", "remain", "\n"])),
    max_size=30,
).map(" ".join)


@settings(max_examples=150, deadline=None)
@given(prose=_PROSE, counts=_COUNTS)
def test_render_summary_should_be_byte_identical_for_the_same_prose_and_counts(prose, counts):
    """Test the rendering is a function of its inputs and leaves no token behind.

    Given:
        Any prose made of known tokens and plain words, and any counts.
    When:
        render_summary is called twice.
    Then:
        Both renderings should be the same bytes, carry no token, and carry
        each token's figure.
    """
    # Act
    first = ledger.render_summary(prose, counts)
    second = ledger.render_summary(prose, dict(counts))

    # Assert
    assert first.encode() == second.encode()
    assert "{{" not in first
    for token in re.findall(r"\{\{(\w+)\}\}", prose):
        assert str(counts[token]) in first


@settings(max_examples=150, deadline=None)
@given(
    number=st.integers(0, 10_000),
    word=st.sampled_from(ledger.COUNT_WORDS),
    before=st.booleans(),
    filler=st.sampled_from(["", "advisory ", "more "]),
)
def test_prose_problems_should_refuse_any_number_next_to_any_count_word(number, word, before, filler):
    """Test the typed-count rule holds for every count word, every number and either order.

    Given:
        Any number, any form COUNT_WORDS lists, either order and at most one
        word between.
    When:
        prose_problems is called on the sentence.
    Then:
        It should report a typed count.
    """
    # Arrange
    prose = f"So {number} {filler}{word} today." if before else f"So {word} {filler}{number} today."

    # Act & assert
    assert any("typed count" in p for p in ledger.prose_problems(prose))


# ---------------------------------------------------------------------------
# Schema 8: what the findings overview draws
# ---------------------------------------------------------------------------


def test_ledger_path_should_name_the_ledger_file_of_the_issues_review_directory(tmp_path):
    """Test the issue-keyed ledger path and the directory-keyed one agree.

    Given:
        Issue 40's review directory under a root.
    When:
        ledger_path and ledger_file are called for review 2.
    Then:
        Both should name `iterate.json` in that directory's `review-2/` directory.
    """
    # Act
    by_issue = ledger.ledger_path(40, 2, tmp_path)
    by_directory = ledger.ledger_file(tmp_path / ".sdlc/reviews/issue-#40", 2)

    # Assert
    assert by_issue == by_directory == tmp_path / ".sdlc/reviews/issue-#40/review-2/iterate.json"


def test_id_order_should_sort_by_prefix_then_number():
    """Test finding ids sort by prefix, then numerically.

    Given:
        Ids whose string order puts `A10` before `A2`.
    When:
        They are sorted by id_order.
    Then:
        `A2` should come before `A10`, and every `A` before every `B`.
    """
    # Act
    ordered = sorted(["B1", "A10", "A2", "A1"], key=ledger.id_order)

    # Assert
    assert ordered == ["A1", "A2", "A10", "B1"]


@settings(max_examples=200, deadline=None)
@given(ids=st.lists(st.tuples(st.sampled_from("ABI"), st.integers(min_value=0, max_value=10_000)), unique=True))
def test_id_order_should_sort_ids_as_their_prefix_and_integer_number(ids):
    """Test sorting by id_order equals sorting by the prefix and the number as an integer.

    Given:
        Any set of ids with a tier prefix and a number, numbers past 9
        included.
    When:
        They are sorted by id_order.
    Then:
        The order should be that of `(prefix, int(number))`.
    """
    # Arrange
    findings = [f"{prefix}{number}" for prefix, number in ids]

    # Act
    ordered = sorted(findings, key=ledger.id_order)

    # Assert
    assert ordered == [f"{prefix}{number}" for prefix, number in sorted(ids)]


def test_round_outcomes_should_rank_a_revert_over_a_closure_over_a_rejection():
    """Test what a round did to each finding open in the round before.

    Given:
        Five previously open findings: one still open, one reverted and
        closed, one closed and rejected, one rejected, one in no ledger.
    When:
        round_outcomes is called.
    Then:
        It should give `carried`, `reverted`, `closed`, `rejected` and
        `vanished`, in id order.
    """
    # Act
    outcomes = ledger.round_outcomes(
        {"B1", "B2", "A1", "A10", "I1"},
        {"B1", "A9"},
        closed={"B2", "A1"},
        rejected={"A1", "A10"},
        reverted={"B2"},
    )

    # Assert
    assert outcomes == {"A1": "closed", "A10": "rejected", "B1": "carried", "B2": "reverted", "I1": "vanished"}
    assert list(outcomes) == ["A1", "A10", "B1", "B2", "I1"]


_IDS = st.sets(st.sampled_from([f"{p}{n}" for p in "BAI" for n in range(1, 6)]))


@settings(max_examples=200, deadline=None)
@given(previous=_IDS, current=_IDS, closed=_IDS, rejected=_IDS, reverted=_IDS)
def test_round_outcomes_should_give_every_previously_open_finding_exactly_one_outcome(
    previous, current, closed, rejected, reverted
):
    """Test the outcomes partition the previous round's open findings.

    Given:
        Any previous and current open sets and any closed, rejected and
        reverted sets.
    When:
        round_outcomes is called.
    Then:
        Its keys should be exactly the previous open ids, each with one of
        `ROUND_OUTCOMES`, `carried` exactly for those still open, and a
        departed id's outcome the highest-ranked ledger that names it.
    """
    # Act
    outcomes = ledger.round_outcomes(previous, current, closed=closed, rejected=rejected, reverted=reverted)

    # Assert
    assert set(outcomes) == previous
    assert set(outcomes.values()) <= set(ledger.ROUND_OUTCOMES)
    for finding, outcome in outcomes.items():
        assert (outcome == "carried") == (finding in current)
        if finding not in current:
            ranked = [name for name, ids in (("reverted", reverted), ("closed", closed), ("rejected", rejected)) if finding in ids]
            assert outcome == (ranked[0] if ranked else "vanished")


@pytest.mark.parametrize(
    "previous, current, expected",
    [
        ((1_000, "reported"), (4_500, "reported"), 3_500),
        ((1_000, "transcripts"), (4_500, "reported"), None),
        ((None, None), (4_500, "reported"), None),
        ((1_000, "reported"), (None, None), None),
    ],
)
def test_tokens_spent_should_subtract_only_counts_from_the_same_source(previous, current, expected):
    """Test a round's own spend is known only when both totals share a source.

    Given:
        Two running totals, from the same source, different sources, or
        one unknown.
    When:
        tokens_spent is called.
    Then:
        It should return the difference only for the same source.
    """
    # Act & assert
    assert ledger.tokens_spent(previous, current) == expected


@settings(max_examples=100, deadline=None)
@given(
    before=st.integers(0, 10**9),
    spent=st.integers(0, 10**9),
    source=st.sampled_from(["reported", "transcripts"]),
)
def test_tokens_spent_should_recover_the_spend_added_to_a_running_total(before, spent, source):
    """Test the round's spend round-trips through the running total.

    Given:
        Any running total, any spend added to it, and one source for both.
    When:
        tokens_spent is called on the two totals.
    Then:
        It should return the spend.
    """
    # Act & assert
    assert ledger.tokens_spent((before, source), (before + spent, source)) == spent


def test_build_should_record_each_findings_title_reference_and_residue(built):
    """Test the overview reads a finding's title and reference from the ledger alone.

    Given:
        The two-round ledger.
    When:
        Round 2's findings are read.
    Then:
        Each should carry its title, its reference and an empty residue.
    """
    # Act
    b2 = built["rounds"][1]["findings"]["B2"]

    # Assert
    assert (b2["title"], b2["reference"], b2["residue_of"]) == ("Broken caller", "`src/caller.py:7`", [])


def test_build_should_record_a_stated_residue(tmp_path):
    """Test a `**Residue of:**` line reaches the ledger.

    Given:
        A second round whose new finding A2 states it is the residue of B1.
    When:
        The ledger is built.
    Then:
        A2's facets should carry `residue_of: ["B1"]`.
    """
    # Arrange
    paths = _write_rounds(tmp_path)
    second = Path(paths[1])
    second.write_text(second.read_text().replace("**Origin:** latent\n", "**Origin:** latent\n**Residue of:** B1\n"))

    # Act
    data = ledger.build(_state(paths), issue_number=40, review=1, repo=tmp_path, recorded=_recorded())

    # Assert
    assert data["rounds"][1]["findings"]["A2"]["residue_of"] == ["B1"]


def test_build_should_record_what_each_round_did_to_the_previous_rounds_findings(built):
    """Test each round's outcomes cover every finding open in the round before.

    Given:
        The two-round ledger, whose round 2 closed A1 and carried B1 and I1.
    When:
        The rounds' outcomes are read.
    Then:
        Round 1 should record none and round 2 one per finding of round 1.
    """
    # Act
    outcomes = [r["outcomes"] for r in built["rounds"]]

    # Assert
    assert outcomes == [{}, {"A1": "closed", "B1": "carried", "I1": "carried"}]


def test_build_should_record_a_rounds_revert_as_the_outcome_of_a_departed_finding(tmp_path):
    """Test a finding whose remediation the round reverted reads as reverted, not closed.

    Given:
        A run state recording a round-2 revert of A1's remediation, whose
        round 2 also closed A1.
    When:
        The ledger is built.
    Then:
        Round 2's outcome for A1 should be `reverted`.
    """
    # Arrange
    paths = _write_rounds(tmp_path)
    state = _state(paths)
    state["reverts"][0]["finding"] = "A1"

    # Act
    data = ledger.build(state, issue_number=40, review=1, repo=tmp_path, recorded=_recorded())

    # Assert
    assert data["rounds"][1]["outcomes"]["A1"] == "reverted"


@pytest.mark.parametrize("kind, expected", [("close", "closed"), ("reject", "rejected")])
def test_build_should_record_a_provisional_removal_awaiting_confirmation_by_its_kind(tmp_path, kind, expected):
    """Test a finding removed pending the batched confirmation does not read as vanished.

    Given:
        Round 2 dropping I1 from the tiers and listing it under `## Pending
        confirmation` as a provisional close or reject.
    When:
        The ledger is built.
    Then:
        Round 2's outcome for I1 should be `closed` for a close and
        `rejected` for a reject, as the attempt record reads a pending
        close.
    """
    # Arrange
    paths = _write_rounds(tmp_path)
    second = Path(paths[1])
    text = second.read_text()
    tier3 = text[text.index("## Tier 3") : text.index("## Closed this round")]
    pending = f"## Pending confirmation\n\n- `I1` — {kind} — two reviewers disagree\n\n"
    second.write_text(text.replace(tier3, "## Tier 3 — Incidental\n\n" + pending))

    # Act
    data = ledger.build(_state(paths), issue_number=40, review=1, repo=tmp_path, recorded=_recorded())

    # Assert
    assert data["rounds"][1]["outcomes"]["I1"] == expected


def test_build_should_record_only_the_ids_a_round_newly_rejected(tmp_path):
    """Test `rejected_this_round` is the round's own rejections and `rejected` stays cumulative.

    Given:
        Rounds 2 and 3 both carrying I1 in their `Rejected in earlier
        passes` ledger, I1 having left the tiers in round 2.
    When:
        The ledger is built.
    Then:
        Round 2 should record I1 as rejected this round and as I1's outcome,
        and round 3 should keep it in `rejected` but not reject it again.
    """
    # Arrange
    paths = _write_rounds(tmp_path)
    rejected = "## Rejected in earlier passes\n\n- `I1` — Stale comment (`src/other.py:9`) — rejected pass 2: current\n\n"
    second = Path(paths[1])
    text = second.read_text()
    tier3 = text[text.index("## Tier 3") : text.index("## Closed this round")]
    second.write_text(text.replace(tier3, "## Tier 3 — Incidental\n\n").replace("## Cross-cutting", rejected + "## Cross-cutting"))
    third = second.with_name("round-3.md")
    third.write_text(second.read_text())
    state = _state(paths + [str(third)])
    state["rounds"].append({"document": str(third), "round": 3, "loop_round": 3, "verdict": {"verdict": "continue"}})

    # Act
    data = ledger.build(state, issue_number=40, review=1, repo=tmp_path, recorded=_recorded())

    # Assert
    second_round, third_round = data["rounds"][1], data["rounds"][2]
    assert second_round["rejected_this_round"] == ["I1"] and second_round["outcomes"]["I1"] == "rejected"
    assert third_round["rejected"] == ["I1"] and third_round["rejected_this_round"] == []


def test_build_should_record_each_rounds_token_spend_when_known(tmp_path):
    """Test a round's own spend is recorded from the running totals.

    Given:
        Rounds whose running totals are unknown, then 5,000 and 7,500 from
        the same source.
    When:
        The ledger is built over three rounds.
    Then:
        Round 1 and 2 should record no spend and round 3 2,500.
    """
    # Arrange
    paths = _write_rounds(tmp_path)
    third = Path(paths[1]).with_name("round-3.md")
    third.write_text(Path(paths[1]).read_text())
    state = _state(paths + [str(third)])
    state["rounds"][1]["tokens_source"] = "reported"
    state["rounds"].append(
        {"document": str(third), "round": 3, "loop_round": 3, "tokens_used": 7_500, "tokens_source": "reported",
         "verdict": {"verdict": "continue"}}
    )

    # Act
    data = ledger.build(state, issue_number=40, review=1, repo=tmp_path, recorded=_recorded())

    # Assert
    assert [r["tokens_spent"] for r in data["rounds"]] == [None, None, 2_500]


def test_build_should_record_each_rounds_reviewer_composition(built):
    """Test the boundaries the overview draws are read from the ledger.

    Given:
        Two rounds whose Composition lines name one reviewer per role
        across `general-purpose`.
    When:
        The rounds' compositions are read.
    Then:
        Each should record the roles and reviewers per role.
    """
    # Act & assert
    assert [r["composition"] for r in built["rounds"]] == [{"roles": ["general-purpose"], "reviewers_per_role": 1}] * 2
