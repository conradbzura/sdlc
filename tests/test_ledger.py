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
import tempfile
from datetime import UTC, datetime
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from sdlc import ledger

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
    directory = root / ".sdlc/reviews/issue-#40"
    directory.mkdir(parents=True)
    paths = []
    for name, text, head in (("review-1.md", _ROUND_1, "a" * 40), ("review-1.2.md", _ROUND_2, "b" * 40)):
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
        It should return iterate-1.json and iterate-2.json in the issue's review directory.
    """
    # Act
    first = ledger.ledger_path(40, 1, Path("/repo"))
    second = ledger.ledger_path(40, 2, Path("/repo"))

    # Assert
    assert first == Path("/repo/.sdlc/reviews/issue-#40/iterate-1.json")
    assert second == Path("/repo/.sdlc/reviews/issue-#40/iterate-2.json")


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
    path = tmp_path / "iterate-1.json"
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
    assert ledger.SCHEMA_VERSION == 5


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
    other = tmp_path / ".sdlc/reviews/issue-#40/review-2.md"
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
    assert ledger.parse_round(str(tmp_path / "review-1.md"), 40, 1) is None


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
    path = tmp_path / "review-1.md"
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
        directory = root / ".sdlc/reviews/issue-#40"
        directory.mkdir(parents=True)
        summaries = []
        previous: dict = {}
        for index, open_findings in enumerate(rounds):
            name = "review-1.md" if index == 0 else f"review-1.{index + 1}.md"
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
    path = tmp_path / "issue-#40/iterate-1.json"

    # Act
    ledger.write(path, {"schema": 1})

    # Assert
    assert [p.name for p in path.parent.iterdir()] == ["iterate-1.json"]
    assert json.loads(path.read_text()) == {"schema": 1}


def test_write_should_raise_and_leave_no_temporary_file_for_unserialisable_data(tmp_path):
    """Test a failed ledger write leaves nothing behind in the reviews directory.

    Given:
        A ledger holding a value json cannot serialise.
    When:
        write is called.
    Then:
        It should raise TypeError and leave the directory empty.
    """
    # Arrange
    path = tmp_path / "issue-#40/iterate-1.json"

    # Act & assert
    with pytest.raises(TypeError):
        ledger.write(path, {"schema": 1, "bad": object()})
    assert list(path.parent.iterdir()) == []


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
    path = tmp_path / "iterate-1.json"

    # Act
    ledger.update_recorded(path, _recorded())
    created = json.loads(path.read_text())
    ledger.write(path, dict(created, rounds=["kept"]))
    ledger.update_recorded(path, ledger.empty_recorded())
    replaced = json.loads(path.read_text())

    # Assert
    assert created["schema"] == 5 and created["producer"] == ledger.producer()
    assert created["recorded"] == _recorded()
    assert replaced["rounds"] == ["kept"] and replaced["recorded"] == ledger.empty_recorded()


def test_reviews_of_should_list_each_review_the_rounds_belong_to():
    """Test the run's rounds name the ledgers to write, in order, once each.

    Given:
        Rounds of review 1, 1 and 2.
    When:
        reviews_of and current_review are called.
    Then:
        It should return [1, 2], and the current review 2.
    """
    # Arrange
    state = {"rounds": [{"document": "d/review-1.md"}, {"document": "d/review-1.2.md"}, {"document": "d/review-2.md"}]}

    # Act & assert
    assert ledger.reviews_of(state) == [1, 2]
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
    directory = tmp_path / ".sdlc/reviews/issue-#40"
    directory.mkdir(parents=True)
    (directory / "review-1.md").write_text(_FACETED)
    (directory / "review-1.meta.json").write_text(json.dumps({"head": "a" * 40, "graph": _GRAPH_STATUS}))
    state = _state([str(directory / "review-1.md")] * 2)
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
    findings = faceted["rounds"][0]["findings"]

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
    directory = tmp_path / ".sdlc/reviews/issue-#40"
    directory.mkdir(parents=True)
    (directory / "review-1.md").write_text(_FACETED.replace("**Subsystem:** core", "**Subsystem:** unresolved-legacy"))
    state = _state([str(directory / "review-1.md")] * 2)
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
    directory = tmp_path / ".sdlc/reviews/issue-#40"
    directory.mkdir(parents=True)
    text = _ROUND_1.replace(
        "**Basis:** defect — `pytest tests/test_app.py` — 1 failed\n",
        "**Basis:** defect — `pytest tests/test_app.py` — 1 failed\n"
        "**Escalated:** unconfirmed after repair — pytest tests/test_app.py passed at abc1234\n",
        1,
    )
    (directory / "review-1.md").write_text(text)
    (directory / "review-1.meta.json").write_text(json.dumps({"head": "a" * 40}))
    state = _state([str(directory / "review-1.md")] * 2)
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
    directory = tmp_path / ".sdlc/reviews/issue-#40"
    directory.mkdir(parents=True)
    paths = []
    for name, text, head in (
        ("review-1.md", _ROUND_1, "a" * 40),
        ("review-1.2.md", _ROUND_1, "a" * 40),
        ("review-1.3.md", _ROUND_2, "b" * 40),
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
