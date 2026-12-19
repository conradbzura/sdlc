"""Tests for spikes.findings_overview.natures — the double-blind agreement check on `nature`.

The graders are headless CLI runs; `grade` is tested with `subprocess.run`
replaced (the system boundary; the project has no pytest-mock). Everything else is pure.
"""

from __future__ import annotations

import json
import subprocess

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from sdlc import pr_state
from spikes.findings_overview import chains, natures

from .helpers import document, finding, write_chain

_TAXONOMY = """<!-- nature-taxonomy:begin -->
**Nature legend** — a test legend:

- `alpha` — the first.
- `none` — no category fits.
- `beta` — the second.
<!-- nature-taxonomy:end -->
"""


@pytest.fixture
def taxonomy(tmp_path):
    """A two-value taxonomy file with `none` listed between them."""
    path = tmp_path / "taxonomy.md"
    path.write_text(_TAXONOMY)
    return path


@pytest.fixture
def batch(tmp_path):
    """Grading items for a two-round chain of three distinct findings."""
    write_chain(
        tmp_path,
        40,
        1,
        [
            document([finding("B1", "First"), finding("A1", "Second", issue="x" * 2000)]),
            document([finding("B1", "First, again"), finding("A2", "Third")]),
        ],
    )
    return natures.items(chains.discover(tmp_path))


# ---------------------------------------------------------------------------
# The legend and its values
# ---------------------------------------------------------------------------


def test_legend_should_return_the_block_between_its_markers(taxonomy):
    """Test the legend handed to a grader is the taxonomy block without its markers.

    Given:
        A taxonomy file between its begin and end markers.
    When:
        legend is called.
    Then:
        It should start at the legend's heading, end at its last value, and
        hold neither marker.
    """
    # Act
    text = natures.legend(taxonomy)

    # Assert
    assert text.startswith("**Nature legend**")
    assert text.endswith("- `beta` — the second.")
    assert "nature-taxonomy" not in text


def test_values_should_be_the_parsers_vocabulary_then_none_for_the_shipped_taxonomy():
    """Test a grader is allowed exactly the values the parser accepts.

    Given:
        The shipped nature taxonomy.
    When:
        values is called with no argument.
    Then:
        It should be pr_state.NATURES followed by `none`.
    """
    # Act
    allowed = natures.values()

    # Assert
    assert allowed == (*pr_state.NATURES, pr_state.NATURE_NONE)


def test_values_should_list_none_last_for_a_custom_taxonomy(taxonomy):
    """Test a custom taxonomy's values are read in order with `none` moved last.

    Given:
        A taxonomy listing alpha, none, beta.
    When:
        values is called with it.
    Then:
        It should be (alpha, beta, none).
    """
    # Act
    allowed = natures.values(taxonomy)

    # Assert
    assert allowed == ("alpha", "beta", "none")


# ---------------------------------------------------------------------------
# Grading items and the prompt
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("remediation", "expected"),
    [
        ("- [ ] Leave it.\n- [x] Fix it.\n  - [X] Test it.\n- [ ] Other: ___", "- [x] Fix it.\n- [X] Test it."),
        ("- [ ] Leave it.\n- [ ] Fix it.\n", "- [ ] Leave it.\n- [ ] Fix it."),
    ],
    ids=["selected", "none-selected"],
)
def test_selected_remediation_should_return_the_selected_options_else_the_checklist(remediation, expected):
    """Test a grader sees the remediation the consolidator chose.

    Given:
        A checklist with selected options, and one with none selected.
    When:
        selected_remediation is called.
    Then:
        It should return the selected lines, or the whole checklist.
    """
    # Act
    selected = natures.selected_remediation(remediation)

    # Assert
    assert selected == expected


def test_items_should_return_one_keyed_item_per_distinct_finding(batch):
    """Test every distinct finding of a chain is graded once.

    Given:
        A two-round chain whose findings are B1 and A1, then B1 again and A2.
    When:
        items is called.
    Then:
        It should return three items keyed `40.1.<id>`, B1 with its first
        title and the fields a grader reads.
    """
    # Act
    keys = [item["key"] for item in batch]

    # Assert
    assert keys == ["40.1.B1", "40.1.A1", "40.1.A2"]
    assert batch[0] == {
        "key": "40.1.B1",
        "title": "First",
        "severity": "blocking",
        "reference": "`src/sdlc/app.py:3`",
        "issue": "It is wrong.",
        "remediation": "- [x] Fix it.",
    }


def test_items_should_truncate_a_long_issue(batch):
    """Test a long issue paragraph is cut so one finding cannot swamp the prompt.

    Given:
        A1, whose issue is 2,000 characters.
    When:
        items is called.
    Then:
        A1's issue should be its first 1,500 characters.
    """
    # Act
    issue = batch[1]["issue"]

    # Assert
    assert issue == "x" * 1500


def test_prompt_should_hold_the_legend_and_every_finding(batch, taxonomy):
    """Test a grader's prompt carries the legend and every item.

    Given:
        Three grading items and a taxonomy.
    When:
        prompt is called.
    Then:
        It should contain the legend and a heading per item key.
    """
    # Act
    text = natures.prompt(batch, 1, taxonomy)

    # Assert
    assert natures.legend(taxonomy) in text
    assert all(f"### {item['key']}\n" in text for item in batch)


def test_prompt_should_shuffle_deterministically_by_seed():
    """Test two graders see the same findings in their own orders.

    Given:
        Twenty grading items.
    When:
        prompt is called twice with one seed and once with another.
    Then:
        The same seed should give the same prompt, and the other seed a
        different order of the same keys.
    """
    # Arrange
    batch = [
        {"key": f"1.1.A{i}", "title": "t", "severity": "advisory", "reference": "r", "issue": "i", "remediation": "m"}
        for i in range(20)
    ]

    # Act
    first, again, other = natures.prompt(batch, 1), natures.prompt(batch, 1), natures.prompt(batch, 2)

    # Assert
    def order(text):
        return [line for line in text.splitlines() if line.startswith("### ")]

    assert first == again
    assert order(first) != order(other)
    assert sorted(order(first)) == sorted(order(other))


# ---------------------------------------------------------------------------
# Answers and grading
# ---------------------------------------------------------------------------


def test_parse_answer_should_read_the_json_object_inside_prose():
    """Test a grader's answer is read even when wrapped in prose, normalised.

    Given:
        Prose around a JSON object whose values use backticks and capitals.
    When:
        parse_answer is called with the allowed values.
    Then:
        Each key should map to its normalised value.
    """
    # Arrange
    text = 'Here you go:\n{"k1": "`Alpha`", "k2": " beta "}\nDone.'

    # Act
    answer = natures.parse_answer(text, ["k1", "k2"], ("alpha", "beta", "none"))

    # Assert
    assert answer == {"k1": "alpha", "k2": "beta"}


def test_parse_answer_should_read_a_missing_or_unknown_value_as_missing():
    """Test a key left out or answered outside the taxonomy is `missing`.

    Given:
        An answer that omits k2 and answers k1 with a retired value.
    When:
        parse_answer is called with the shipped taxonomy's values.
    Then:
        Both keys should read `missing`.
    """
    # Arrange
    text = json.dumps({"k1": "contract", "extra": "correctness"})

    # Act
    answer = natures.parse_answer(text, ["k1", "k2"])

    # Assert
    assert answer == {"k1": "missing", "k2": "missing"}


def test_parse_answer_should_read_every_key_as_missing_without_a_json_object():
    """Test an answer with no JSON object answers nothing.

    Given:
        A grader reply with no braces.
    When:
        parse_answer is called.
    Then:
        Every key should read `missing`.
    """
    # Act
    answer = natures.parse_answer("I cannot do this.", ["k1", "k2"])

    # Assert
    assert answer == {"k1": "missing", "k2": "missing"}


def test_parse_answer_should_read_every_key_as_missing_when_the_json_is_invalid():
    """Test an answer whose braces enclose invalid JSON answers nothing instead of raising.

    Given:
        A grader reply whose outermost braces hold no valid JSON.
    When:
        parse_answer is called.
    Then:
        Every key should read `missing`.
    """
    # Act
    answer = natures.parse_answer("{not json}", ["k1", "k2"])

    # Assert
    assert answer == {"k1": "missing", "k2": "missing"}


_json_value = st.recursive(
    st.none() | st.booleans() | st.integers() | st.text(),
    lambda inner: st.lists(inner, max_size=3) | st.dictionaries(st.text(), inner, max_size=3),
    max_leaves=8,
)


_prose = st.text(alphabet=st.characters(blacklist_characters="{}"))


@st.composite
def _reply(draw):
    keys = draw(st.lists(st.text(), max_size=5))
    unkeyed = st.one_of(
        st.text(),
        _json_value.map(json.dumps),
        st.tuples(st.text(), _json_value.map(json.dumps), st.text()).map("".join),
    )
    if not keys:
        return draw(unkeyed), keys
    value = st.one_of(
        st.sampled_from(natures.values()),
        st.sampled_from([v.upper() for v in natures.values()]),
        _json_value,
    )
    keyed = st.dictionaries(st.sampled_from(keys), value, max_size=5).map(json.dumps)
    keyed = keyed | st.tuples(_prose, keyed, _prose).map("".join)
    return draw(unkeyed | keyed), keys


@given(_reply())
@settings(max_examples=200)
def test_parse_answer_should_return_every_key_with_an_allowed_value_for_any_text(reply):
    """Test any grader reply yields every key asked for, each answered with a taxonomy value or `missing`.

    Given:
        Up to five arbitrary keys, and a reply that is any text: arbitrary
        characters, any JSON value (objects, arrays, nested and non-string
        values), JSON wrapped in arbitrary prose, or a JSON object over the
        drawn keys whose values are taxonomy values, upper-cased taxonomy
        values or arbitrary JSON, optionally wrapped in prose.
    When:
        parse_answer is called with the shipped taxonomy's values.
    Then:
        It should not raise, return exactly the keys asked for, and give
        each a taxonomy value or `missing`.
    """
    # Arrange
    text, keys = reply

    # Act
    answer = natures.parse_answer(text, keys)

    # Assert
    assert set(answer) == set(keys)
    assert set(answer.values()) <= set(natures.values()) | {"missing"}


def test_grade_should_run_a_toolless_headless_grader_from_the_given_directory(mocker, batch, tmp_path):
    """Test a grader is a headless CLI run with no built-in tools, launched from the given directory.

    Given:
        subprocess.run replaced by a recorder returning a JSON answer.
    When:
        grade is called with a model and a scratch directory.
    Then:
        It should run `claude -p --model <model> --tools ""` there with the
        seeded prompt on stdin, and return the run's stdout.
    """
    # Arrange
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0, stdout='{"a": "b"}', stderr="")

    mocker.patch.object(subprocess, "run", run)

    # Act
    answer = natures.grade(batch, 7, model="sonnet", cwd=tmp_path)

    # Assert
    assert answer == '{"a": "b"}'
    [(command, kwargs)] = calls
    assert command == ["claude", "-p", "--model", "sonnet", "--tools", ""]
    assert kwargs["input"] == natures.prompt(batch, 7)
    assert kwargs["cwd"] == tmp_path
    assert kwargs["check"] is True


# ---------------------------------------------------------------------------
# Agreement
# ---------------------------------------------------------------------------

_CATEGORIES = ("alpha", "beta", "gamma", "none")


def test_agreement_should_measure_positive_specific_agreement_per_category():
    """Test each category's agreement is 2·both / (a + b), with its support.

    Given:
        Grader a: alpha ×3, beta ×1; grader b: alpha ×2, beta ×2; agreeing
        on two alphas and one beta.
    When:
        agreement is called.
    Then:
        alpha should be 4/5 and beta 2/3, both unmeasured (support below 6),
        and gamma None.
    """
    # Arrange
    a = {"1": "alpha", "2": "alpha", "3": "alpha", "4": "beta"}
    b = {"1": "alpha", "2": "alpha", "3": "beta", "4": "beta"}

    # Act
    stats = natures.agreement(a, b, _CATEGORIES)

    # Assert
    per = stats["per_category"]
    assert per["alpha"] == {"a": 3, "b": 2, "both": 2, "psa": 0.8, "measured": False}
    assert per["beta"]["psa"] == pytest.approx(2 / 3)
    assert per["gamma"]["psa"] is None
    assert stats["n"] == 4
    assert stats["observed"] == 0.75


def test_agreement_should_mark_a_category_measured_from_six_assignments():
    """Test a category is measured once both graders assigned it six times between them.

    Given:
        Both graders assigning alpha to the same three keys.
    When:
        agreement is called.
    Then:
        alpha should be measured with agreement 1.0.
    """
    # Arrange
    a = {str(i): "alpha" for i in range(3)}

    # Act
    stats = natures.agreement(a, dict(a), _CATEGORIES)

    # Assert
    assert stats["per_category"]["alpha"]["measured"] is True
    assert stats["per_category"]["alpha"]["psa"] == 1.0


def test_agreement_should_compute_cohens_kappa():
    """Test kappa corrects the observed agreement for chance.

    Given:
        Four keys: both graders agree on alpha, alpha, beta and split on one.
    When:
        agreement is called.
    Then:
        Kappa should be (po − pe) / (1 − pe) with po 0.75 and pe from the
        graders' marginals.
    """
    # Arrange
    a = {"1": "alpha", "2": "alpha", "3": "beta", "4": "alpha"}
    b = {"1": "alpha", "2": "alpha", "3": "beta", "4": "beta"}
    expected_pe = (3 * 2 + 1 * 2) / 16

    # Act
    stats = natures.agreement(a, b, _CATEGORIES)

    # Assert
    assert stats["kappa"] == pytest.approx((0.75 - expected_pe) / (1 - expected_pe))


def test_agreement_should_level_each_key_and_ignore_keys_only_one_grader_answered():
    """Test each common key is unanimous, split or missing.

    Given:
        Keys answered alike, differently, `missing` by one grader, and one
        key only grader a answered.
    When:
        agreement is called.
    Then:
        The three common keys should be levelled and the extra key left
        out, and the missing key counted as unanswered rather than in n.
    """
    # Arrange
    a = {"1": "alpha", "2": "alpha", "3": "missing", "only-a": "beta"}
    b = {"1": "alpha", "2": "beta", "3": "alpha"}

    # Act
    stats = natures.agreement(a, b, _CATEGORIES)

    # Assert
    assert stats["levels"] == {"1": "unanimous", "2": "split", "3": "missing"}
    assert (stats["n"], stats["unanswered"]) == (2, 1)


def test_agreement_should_not_count_a_key_both_graders_left_unanswered():
    """Test a key neither grader answered raises neither observed agreement nor n.

    Given:
        One key both graders answered alike, one they split on, and one
        both left `missing`.
    When:
        agreement is called.
    Then:
        n should be 2 with one unanswered key, observed agreement 0.5, and
        kappa computed from the two answered keys alone.
    """
    # Arrange
    a = {"1": "alpha", "2": "alpha", "3": "missing"}
    b = {"1": "alpha", "2": "beta", "3": "missing"}
    expected_pe = (2 * 1) / 4

    # Act
    stats = natures.agreement(a, b, _CATEGORIES)

    # Assert
    assert (stats["n"], stats["unanswered"]) == (2, 1)
    assert stats["observed"] == 0.5
    assert stats["kappa"] == pytest.approx((0.5 - expected_pe) / (1 - expected_pe))


_answers = st.dictionaries(st.sampled_from([str(i) for i in range(12)]), st.sampled_from([*_CATEGORIES, "missing"]))


@given(_answers.filter(lambda a: any(v != "missing" for v in a.values())))
@settings(max_examples=100)
def test_agreement_should_be_perfect_for_identical_graders(a):
    """Test a grader agrees perfectly with itself.

    Given:
        Any set of answers with at least one key answered.
    When:
        agreement is called with the answers twice.
    Then:
        Observed agreement and kappa should be 1, and every assigned
        category's agreement 1.
    """
    # Act
    stats = natures.agreement(a, dict(a), _CATEGORIES)

    # Assert
    assert stats["observed"] == 1.0
    assert stats["kappa"] == pytest.approx(1.0)
    assert all(row["psa"] in (None, 1.0) for row in stats["per_category"].values())


@given(_answers, _answers)
@settings(max_examples=100)
def test_agreement_should_be_symmetric_and_bounded(a, b):
    """Test the statistics do not depend on which grader is first and stay in range.

    Given:
        Any two sets of answers.
    When:
        agreement is called in both orders.
    Then:
        Observed agreement, kappa and every category's agreement should be
        the same both ways, and every agreement should lie in [0, 1].
    """
    # Act
    forward, backward = natures.agreement(a, b, _CATEGORIES), natures.agreement(b, a, _CATEGORIES)

    # Assert
    assert forward["observed"] == backward["observed"]
    assert forward["kappa"] == pytest.approx(backward["kappa"])
    for category in _CATEGORIES:
        assert forward["per_category"][category]["psa"] == backward["per_category"][category]["psa"]
        psa = forward["per_category"][category]["psa"]
        assert psa is None or 0.0 <= psa <= 1.0


def test_dropped_should_return_only_measured_categories_below_the_threshold():
    """Test the drop rule withdraws an unreliable category and nothing else.

    Given:
        Statistics where alpha is measured at 0.7, beta measured at 0.9,
        gamma unmeasured at 0.5, and `none` measured at 0.4.
    When:
        dropped is called.
    Then:
        Only alpha should be dropped.
    """
    # Arrange
    stats = {
        "per_category": {
            "alpha": {"psa": 0.7, "measured": True},
            "beta": {"psa": 0.9, "measured": True},
            "gamma": {"psa": 0.5, "measured": False},
            "none": {"psa": 0.4, "measured": True},
        }
    }

    # Act
    gone = natures.dropped(stats)

    # Assert
    assert gone == ["alpha"]


def test_confusions_should_count_unordered_disagreements_most_frequent_first():
    """Test a disagreement pair is counted whichever grader gave which value.

    Given:
        Two alpha/beta disagreements in opposite directions, one beta/gamma,
        and one agreement.
    When:
        confusions is called.
    Then:
        It should return (alpha, beta, 2) then (beta, gamma, 1).
    """
    # Arrange
    a = {"1": "alpha", "2": "beta", "3": "beta", "4": "alpha"}
    b = {"1": "beta", "2": "alpha", "3": "gamma", "4": "alpha"}

    # Act
    pairs = natures.confusions(a, b)

    # Assert
    assert pairs == [("alpha", "beta", 2), ("beta", "gamma", 1)]


def test_reconciled_should_keep_an_agreed_value_and_unassign_the_rest():
    """Test only a nature both graders gave is kept.

    Given:
        Keys answered alike, differently, and `missing` by both.
    When:
        reconciled is called.
    Then:
        The agreed key should keep its value and the others be unassigned.
    """
    # Arrange
    a = {"1": "alpha", "2": "alpha", "3": "missing"}
    b = {"1": "alpha", "2": "beta", "3": "missing"}

    # Act
    agreed = natures.reconciled(a, b)

    # Assert
    assert agreed == {"1": "alpha", "2": pr_state.NATURE_UNASSIGNED, "3": pr_state.NATURE_UNASSIGNED}


def test_grade_should_isolate_the_grader_from_user_configuration_when_asked(mocker, batch, tmp_path):
    """Test an isolated grader runs with `--bare` and `--strict-mcp-config`.

    Given:
        subprocess.run replaced by a recorder.
    When:
        grade is called with `isolated=True`.
    Then:
        The command should carry both flags before the model, so no
        user-level instructions, memory, hooks or MCP servers reach it.
    """
    # Arrange
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, stdout="{}", stderr="")

    mocker.patch.object(subprocess, "run", run)

    # Act
    natures.grade(batch, 7, model="sonnet", cwd=tmp_path, isolated=True)

    # Assert
    assert calls == [["claude", "-p", "--bare", "--strict-mcp-config", "--model", "sonnet", "--tools", ""]]


# ---------------------------------------------------------------------------
# The cross-model re-measure
# ---------------------------------------------------------------------------


def test_assigned_should_return_only_the_natures_a_consolidator_wrote(tmp_path):
    """Test the re-measure's first grader is the consolidators' own assignments.

    Given:
        A chain where B1 carries `**Nature:** correctness` in both rounds,
        A1 none, and A2 `docs-drift`.
    When:
        assigned is called.
    Then:
        It should key B1 and A2 by chain and id with their natures, and
        leave A1 out.
    """
    # Arrange
    write_chain(
        tmp_path,
        40,
        1,
        [
            document([finding("B1", nature="correctness"), finding("A1")]),
            document([finding("B1", nature="correctness"), finding("A2", nature="docs-drift")]),
        ],
    )

    # Act
    found = natures.assigned(chains.discover(tmp_path))

    # Assert
    assert found == {"40.1.B1": "correctness", "40.1.A2": "docs-drift"}


def test_displaced_matches_should_count_new_findings_sharing_a_closed_findings_nature(tmp_path):
    """Test how often the displaced-problem check's nature test would match.

    Given:
        A round that closes B1 (`correctness`, `src/a.py:1`) and opens B2
        (`correctness`, elsewhere), A2 (`style`) and A3 (no nature), and a
        round 1 whose findings are never new.
    When:
        displaced_matches is called.
    Then:
        It should count two new findings with a nature, one match, on
        `correctness`.
    """
    # Arrange
    write_chain(
        tmp_path,
        40,
        1,
        [
            document([finding("B1", reference="`src/a.py:1`", nature="correctness")]),
            document(
                [
                    finding("B2", reference="`src/b.py:4`", nature="correctness"),
                    finding("A2", reference="`src/c.py:1`", nature="style"),
                    finding("A3", reference="`src/d.py:1`"),
                ],
                closed=["- `B1` — A problem (`src/a.py:1`) — closed: fixed"],
            ),
        ],
    )

    # Act
    found = natures.displaced_matches(chains.discover(tmp_path))

    # Assert
    assert found == {"new": 2, "matched": 1, "rate": 0.5, "by_nature": {"correctness": 1}}


def test_displaced_matches_should_not_count_a_none_nature_the_check_never_matches(tmp_path):
    """Test a `none` nature is outside the check's test, so it is neither counted nor matched.

    Given:
        A round that closes B1 (`none`, `src/a.py:1`) and opens B2 (`none`,
        at another reference).
    When:
        displaced_matches is called.
    Then:
        It should count no new finding and no match, as
        `attribution.displaced_problem` never matches a `none` nature.
    """
    # Arrange
    write_chain(
        tmp_path,
        40,
        1,
        [
            document([finding("B1", reference="`src/a.py:1`", nature="none — no category fits")]),
            document(
                [finding("B2", reference="`src/b.py:4`", nature="none — no category fits")],
                closed=["- `B1` — A problem (`src/a.py:1`) — closed: fixed"],
            ),
        ],
    )

    # Act
    found = natures.displaced_matches(chains.discover(tmp_path))

    # Assert
    assert found == {"new": 0, "matched": 0, "rate": None, "by_nature": {}}


def test_displaced_matches_should_not_match_a_new_finding_at_the_closed_findings_reference(tmp_path):
    """Test a finding raised again at the same reference is not a displaced problem.

    Given:
        A round that closes B1 and opens B2 of the same nature at B1's
        reference.
    When:
        displaced_matches is called.
    Then:
        It should count one new finding and no match.
    """
    # Arrange
    write_chain(
        tmp_path,
        40,
        1,
        [
            document([finding("B1", reference="`src/a.py:1`", nature="correctness")]),
            document(
                [finding("B2", reference="`src/a.py:1`", nature="correctness")],
                closed=["- `B1` — A problem (`src/a.py:1`) — closed: fixed"],
            ),
        ],
    )

    # Act
    found = natures.displaced_matches(chains.discover(tmp_path))

    # Assert
    assert found["new"] == 1 and found["matched"] == 0


def test_displaced_matches_should_return_no_rate_for_an_empty_corpus():
    """Test an empty corpus has no displaced-match rate.

    Given:
        No chains.
    When:
        displaced_matches is called.
    Then:
        It should count no new finding and return no rate.
    """
    # Act
    found = natures.displaced_matches([])

    # Assert
    assert found["rate"] is None
    assert found["new"] == 0
