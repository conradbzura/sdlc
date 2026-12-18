"""Tests for spikes.iterate_orchestrator.transcripts — reading a run's persisted transcripts.

Every test writes transcripts in the shape Claude Code persists them under
a temporary run directory: the blindness evidence and the cost table of the
spike's README are computed by exactly these functions.
"""

from __future__ import annotations

import sys

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from spikes.iterate_orchestrator import fixture, transcripts

from .helpers import TITLES, assistant, queued, usage, user, write_jsonl, write_subagent


def _round_call(call_id, stamp):
    return assistant(
        f"call-{call_id}",
        stamp,
        usage(),
        content=[{"type": "tool_use", "id": call_id, "name": "mcp__sdlc__sdlc_iterate_round"}],
    )


def _round_result(call_id, stamp):
    return user([{"type": "tool_result", "tool_use_id": call_id, "content": "continue"}], stamp)


@pytest.fixture
def run(tmp_path):
    """A run: a main thread (one duplicated request id, one sidechain record) and a depth-2 reviewer.

    The reviewer's spawn prompt is clean; its second input (a queued agent
    message) carries B1's title, then a tool result carries A1's.
    """
    directory = tmp_path / "run"
    write_jsonl(
        directory / "session.jsonl",
        [
            user("Run the round.", "2026-01-01T00:00:00Z"),
            assistant("m1", "2026-01-01T00:00:01Z", usage(input_tokens=10, write_5m=1000, output=50)),
            assistant("m1", "2026-01-01T00:00:02Z", usage(input_tokens=99, output=99)),
            assistant("side", "2026-01-01T00:00:03Z", usage(input_tokens=5000), isSidechain=True),
            assistant("m2", "2026-01-01T00:00:04Z", usage(input_tokens=10, read=1000, write_5m=200, output=20)),
            assistant("m3", "2026-01-01T00:00:05Z", usage(input_tokens=10, write_1h=1500, output=10)),
        ],
    )
    write_subagent(
        directory,
        "a1",
        [
            user("Review inventory.py.", "2026-01-01T00:01:00Z"),
            assistant("r1", "2026-01-01T00:01:01Z", usage(input_tokens=100, output=10)),
            queued(f"Phase 2: {TITLES['B1']}", "2026-01-01T00:01:02Z"),
            user([{"type": "tool_result", "content": [{"type": "text", "text": TITLES["A1"]}]}], "2026-01-01T00:01:03Z"),
        ],
        name="reviewer-1",
        depth=2,
        parent="orchestrator",
    )
    return directory


# ---------------------------------------------------------------------------
# weigh
# ---------------------------------------------------------------------------


def test_weigh_should_apply_auto_optimizes_weights():
    """Test one request's weighted tokens.

    Given:
        A usage block with every column populated.
    When:
        weigh is called.
    Then:
        It should split the cache write into its 5-minute and 1-hour
        parts and weigh input 1, write 1.25 / 2, read 0.1, output 5.
    """
    # Act
    row = transcripts.weigh(usage(input_tokens=10, write_5m=100, write_1h=200, read=1000, output=4))

    # Assert
    assert row == {
        "input": 10,
        "write_5m": 100,
        "write_1h": 200,
        "read": 1000,
        "output": 4,
        "weighted": 10 + 125 + 400 + 100 + 20,
        "context": 1310,
    }


def test_weigh_should_count_a_legacy_cache_write_as_5_minute():
    """Test a usage block without the cache_creation breakdown.

    Given:
        Only `cache_creation_input_tokens`.
    When:
        weigh is called.
    Then:
        It should count the whole write at the 5-minute weight.
    """
    # Act
    row = transcripts.weigh({"cache_creation_input_tokens": 80})

    # Assert
    assert (row["write_5m"], row["write_1h"], row["weighted"]) == (80, 0, 100.0)


@settings(max_examples=100, deadline=None)
@given(
    counts=st.fixed_dictionaries(
        {k: st.integers(min_value=0, max_value=10**7) for k in ("input_tokens", "write_5m", "write_1h", "read", "output")}
    )
)
def test_weigh_should_be_the_weighted_sum_of_its_columns(counts):
    """Test weigh's two derived figures for any counts.

    Given:
        Any non-negative token counts.
    When:
        weigh is called.
    Then:
        Weighted should be the weighted sum of the columns and context the
        sum of input, both writes and read.
    """
    # Act
    row = transcripts.weigh(usage(**counts))

    # Assert
    assert row["weighted"] == pytest.approx(sum(transcripts.WEIGHTS[k] * row[k] for k in transcripts.WEIGHTS))
    assert row["context"] == row["input"] + row["write_5m"] + row["write_1h"] + row["read"]


# ---------------------------------------------------------------------------
# agents / timeline
# ---------------------------------------------------------------------------


def test_agents_should_read_the_main_thread_and_every_subagent(run):
    """Test the run's agents and their deduplicated requests.

    Given:
        A main thread with a duplicated request id, a sidechain record and
        a malformed line, and a depth-2 subagent.
    When:
        agents is called.
    Then:
        It should return main (depth 0) with m1..m3, keeping the first
        record of m1 and skipping the sidechain, and the subagent with its
        name, depth and parent from its meta file.
    """
    # Act
    found = transcripts.agents(run)

    # Assert
    main, reviewer = found
    assert (main.name, main.depth, main.parent) == ("main", 0, None)
    assert list(main.requests) == ["m1", "m2", "m3"]
    assert main.requests["m1"]["output_tokens"] == 99
    assert main.stamps["m1"] == "2026-01-01T00:00:01Z"
    assert (reviewer.name, reviewer.depth, reviewer.parent) == ("reviewer-1", 2, "orchestrator")
    assert list(reviewer.requests) == ["r1"]


def test_agents_should_name_an_unnamed_subagent_after_its_file(tmp_path):
    """Test a subagent whose meta carries no name.

    Given:
        A subagent meta with no `name`.
    When:
        agents is called.
    Then:
        It should name it after its transcript's stem.
    """
    # Arrange
    write_subagent(tmp_path, "x9", [], name=None, depth=1, parent=None)

    # Act
    (agent,) = transcripts.agents(tmp_path)

    # Assert
    assert (agent.name, agent.depth) == ("agent-x9", 1)


def test_timeline_should_flag_the_first_input_carrying_a_marker(run):
    """Test the blindness evidence: which input first carried seeded text.

    Given:
        A reviewer whose spawn prompt is clean and whose queued second
        input carries B1's title.
    When:
        timeline is called with B1's and A1's titles as markers.
    Then:
        It should flag input 2 as the first seeded text, list the later
        tool result unflagged, and report input 2 as first; the main thread
        carries none.
    """
    # Act
    text = transcripts.timeline(run, [TITLES["B1"], TITLES["A1"]])

    # Assert
    main, reviewer = text.split("== reviewer-1")
    assert "first input carrying a marker: none" in main
    lines = reviewer.splitlines()
    flagged = [line for line in lines if "<-- first seeded text" in line]
    assert len(flagged) == 1 and "  2 " in flagged[0] and "queued" in flagged[0]
    assert any("tool_result" in line and TITLES["A1"][:20] in line for line in lines)
    assert lines[-1] == "  first input carrying a marker: 2"


# ---------------------------------------------------------------------------
# cost / per_round
# ---------------------------------------------------------------------------


def test_cost_should_total_weighted_tokens_peak_context_and_rebuilds(run):
    """Test the cost table's figures.

    Given:
        Main requests whose third reads nothing from the cache after the
        second's context of 1210 (a prefix miss), and one reviewer request.
    When:
        cost is called.
    Then:
        It should report each agent's weighted tokens, the main thread's
        peak context, one rebuild, and the run's total.
    """
    # Act
    report = transcripts.cost(run)

    # Assert
    main, reviewer = report["agents"]
    main_weighted = (99 + 99 * 5) + (10 + 250 + 100 + 100) + (10 + 3000 + 50)
    assert main == {
        "name": "main",
        "depth": 0,
        "requests": 3,
        "weighted": main_weighted,
        "peak_context": 1510,
        "cache_written": 1700,
        "rebuilds": 1,
    }
    assert reviewer["weighted"] == 150
    assert report["weighted_total"] == main_weighted + 150
    assert (report["main_peak_context"], report["main_rebuilds"], report["main_weighted"]) == (1510, 1, main_weighted)


def test_cost_should_report_the_runs_usd_and_duration_from_its_streams_result_event(run):
    """Test the list cost and wall clock come from the stream beside the run directory.

    Given:
        A run directory and, beside it, the stream `run.jsonl` ending with a
        `result` event.
    When:
        cost is called.
    Then:
        It should report the event's `total_cost_usd` and `duration_ms`.
    """
    # Arrange
    write_jsonl(
        run.parent / "run.jsonl",
        [{"type": "system", "session_id": "s"}, {"type": "result", "total_cost_usd": 1.44, "duration_ms": 259507}],
    )

    # Act
    report = transcripts.cost(run)

    # Assert
    assert (report["usd"], report["duration_ms"]) == (1.44, 259507)


def test_cost_should_report_no_usd_or_duration_without_a_result_event(run):
    """Test a killed run, whose stream has no result event, reports null.

    Given:
        A run with no stream beside it, then one whose stream has no
        `result` event.
    When:
        cost is called on each.
    Then:
        Both should report `usd` and `duration_ms` as None.
    """
    # Act
    missing = transcripts.cost(run)
    write_jsonl(run.parent / "run.jsonl", [{"type": "system", "session_id": "s"}, {"type": "killed"}])
    killed = transcripts.cost(run)

    # Assert
    assert (missing["usd"], missing["duration_ms"]) == (None, None)
    assert (killed["usd"], killed["duration_ms"]) == (None, None)


@pytest.fixture
def rounds_run(tmp_path):
    """A main thread with two `sdlc_iterate_round` results and requests before, between and after them, and a subagent request in round 2."""
    write_jsonl(
        tmp_path / "session.jsonl",
        [
            assistant("a", "2026-01-01T00:00:01Z", usage(input_tokens=10)),
            _round_call("t1", "2026-01-01T00:00:02Z"),
            _round_result("t1", "2026-01-01T00:00:03Z"),
            assistant("b", "2026-01-01T00:00:04Z", usage(input_tokens=20)),
            _round_call("t2", "2026-01-01T00:00:05Z"),
            _round_result("t2", "2026-01-01T00:00:06Z"),
            assistant("c", "2026-01-01T00:00:07Z", usage(output=1)),
        ],
    )
    write_subagent(
        tmp_path, "o1", [assistant("s", "2026-01-01T00:00:04Z", usage(input_tokens=7))], name="orch", depth=1, parent=None
    )
    return tmp_path


def test_round_boundaries_should_find_each_round_call_in_order(rounds_run):
    """Test the round boundaries are the main thread's round-tool results.

    Given:
        A main thread with two `sdlc_iterate_round` results.
    When:
        round_boundaries is called.
    Then:
        It should return both results' timestamps, in order.
    """
    # Act
    bounds = transcripts.round_boundaries(transcripts.agents(rounds_run))

    # Assert
    assert bounds == ["2026-01-01T00:00:03Z", "2026-01-01T00:00:06Z"]


def test_per_round_should_charge_each_request_to_the_round_its_round_call_closes(rounds_run):
    """Test weighted tokens per round, split between the main thread and subagents.

    Given:
        A main thread with requests before, between and after two round
        results, and a subagent request in round 2.
    When:
        per_round is called.
    Then:
        It should charge three buckets, each with the main thread's peak
        context in it (the subagent's larger request not counted).
    """
    # Act
    report = transcripts.per_round(rounds_run)

    # Assert
    assert report["rounds"] == [
        {"main": 10, "subagents": 0, "total": 10, "main_peak_context": 10},
        {"main": 20, "subagents": 7, "total": 27, "main_peak_context": 20},
        {"main": 5, "subagents": 0, "total": 5, "main_peak_context": 0},
    ]


@settings(max_examples=100, deadline=None)
@given(
    boundaries=st.lists(st.integers(min_value=1, max_value=58), max_size=4, unique=True),
    requests=st.lists(
        st.tuples(
            st.one_of(st.none(), st.integers(min_value=0, max_value=59)),
            st.integers(min_value=0, max_value=10_000),
            st.integers(min_value=0, max_value=1_000),
            st.integers(min_value=0, max_value=1_000),
        ),
        max_size=12,
    ),
)
def test_per_round_should_charge_every_request_to_exactly_one_round(tmp_path_factory, boundaries, requests):
    """Test the per-round rows partition the run's weighted total.

    Given:
        Any `sdlc_iterate_round` boundaries and any main-thread requests,
        some unstamped and some stamped exactly at a boundary.
    When:
        per_round is called.
    Then:
        It should report one more round than there are boundaries, and the
        rounds' totals should sum to the run's weighted total within one per
        round (each row is rounded on its own).
    """
    # Arrange
    run = tmp_path_factory.mktemp("run")
    records = []
    for n, second in enumerate(sorted(boundaries)):
        records.append(_round_call(f"t{n}", f"2026-01-01T00:00:{second:02d}Z"))
        records.append(_round_result(f"t{n}", f"2026-01-01T00:00:{second:02d}Z"))
    for n, (second, input_tokens, write_5m, output) in enumerate(requests):
        stamp = "" if second is None else f"2026-01-01T00:00:{second:02d}Z"
        records.append(assistant(f"q{n}", stamp, usage(input_tokens=input_tokens, write_5m=write_5m, output=output)))
    write_jsonl(run / "session.jsonl", records)
    weighted = transcripts.cost(run)["weighted_total"]

    # Act
    report = transcripts.per_round(run)

    # Assert
    rows = report["rounds"]
    assert len(rows) == len(boundaries) + 1
    assert abs(sum(row["total"] for row in rows) - weighted) <= len(rows)


# ---------------------------------------------------------------------------
# seeded_titles / blindness / main
# ---------------------------------------------------------------------------


def test_seeded_titles_should_strip_the_marker_and_role_and_truncate(tmp_path):
    """Test the markers blindness searches for.

    Given:
        The fixture's seeded document.
    When:
        seeded_titles is called.
    Then:
        It should return its three titles without the BLOCKING marker or
        role suffix, truncated to 50 characters.
    """
    # Arrange
    document = tmp_path / "review-1.md"
    document.write_text(fixture.SEEDED)

    # Act
    titles = transcripts.seeded_titles([document])

    # Assert
    assert titles == set(TITLES.values())


def test_blindness_should_report_a_clean_spawn_prompt_and_where_seeded_text_first_arrived(run, tmp_path):
    """Test the per-subagent blindness verdict, clean and leaked.

    Given:
        A reviewer first seeing a title in its second input, and a second
        reviewer whose spawn prompt carries one.
    When:
        blindness is called with the seeded document.
    Then:
        It should report the first as clean, first seen at input 2
        (queued), and the second as carrying a title from input 1.
    """
    # Arrange
    document = tmp_path / "review-1.md"
    document.write_text(fixture.SEEDED)
    write_subagent(
        run, "a2", [user(f"Review; also judge {TITLES['B2']}", "2026-01-01T00:02:00Z")], name="leaky", depth=2, parent="o"
    )

    # Act
    text = transcripts.blindness(run, [document])

    # Assert
    assert text.splitlines()[0] == "run: 3 seeded titles"
    assert "  reviewer-1 (depth 2): spawn prompt carries a seeded title: False; first seen: input 2 (queued)" in text
    assert "  leaky (depth 2): spawn prompt carries a seeded title: True; first seen: input 1 (prompt)" in text
    assert "main" not in text


def test_blindness_should_fail_when_no_seeded_document_is_named(run):
    """Test a blindness report cannot pass without markers to search for.

    Given:
        A run and no seeded document.
    When:
        blindness is called.
    Then:
        It should raise ValueError naming `--seeded`.
    """
    # Act & assert
    with pytest.raises(ValueError, match="--seeded"):
        transcripts.blindness(run, [])


def test_blindness_should_fail_when_a_seeded_document_has_no_finding_titles(run, tmp_path):
    """Test a document the parser finds no findings in is reported, not read as clean.

    Given:
        The fixture's seeded document and a second document with no
        finding headings.
    When:
        blindness is called with both.
    Then:
        It should raise ValueError naming the second document.
    """
    # Arrange
    seeded = tmp_path / "review-1.md"
    seeded.write_text(fixture.SEEDED)
    empty = tmp_path / "review-2.md"
    empty.write_text("# A round\n\n## Tier 1 — Blocking\n\nNone open.\n")

    # Act & assert
    with pytest.raises(ValueError, match=r"review-2\.md: no finding titles"):
        transcripts.blindness(run, [seeded, empty])


def test_main_should_exit_with_a_usage_error_when_blindness_measures_nothing(run, mocker, capsys):
    """Test the command line exits non-zero rather than print a clean report.

    Given:
        `blindness` with no `--seeded` document.
    When:
        main is called.
    Then:
        It should exit with code 2 and print no report.
    """
    # Arrange
    mocker.patch.object(sys, "argv", ["transcripts", "blindness", str(run)])

    # Act & assert
    with pytest.raises(SystemExit) as exited:
        transcripts.main()
    assert exited.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "--seeded" in captured.err


@pytest.mark.parametrize("command", ["timeline", "cost", "rounds", "blindness"])
def test_main_should_dispatch_each_subcommand(run, tmp_path, mocker, capsys, command):
    """Test the command line prints the matching report.

    Given:
        A run directory and the seeded document.
    When:
        main is called with each subcommand.
    Then:
        It should print that subcommand's report, recognised by a literal
        only that report prints, and none of the others'.
    """
    # Arrange
    document = tmp_path / "review-1.md"
    document.write_text(fixture.SEEDED)
    mocker.patch.object(sys, "argv", ["transcripts", command, str(run), "--seeded", str(document), "--marker", "x"])

    # Act
    transcripts.main()

    # Assert
    out = capsys.readouterr().out
    literals = {
        "timeline": "first input carrying a marker:",
        "cost": '"weighted_total"',
        "rounds": '"subagents"',
        "blindness": "spawn prompt carries a seeded title",
    }
    assert literals[command] in out
    assert not [literal for other, literal in literals.items() if other != command and literal in out]
