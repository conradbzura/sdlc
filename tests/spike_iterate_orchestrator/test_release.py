"""Tests for spikes.iterate_orchestrator.release — the server-mediated release of a seeded set.

The release's whole claim is an ordering: a reviewer receives its seeded
findings only in the reply to its own phase-1 submission, and its
dispositions are refused until that submission is on record. These tests
run it over the spike's real fixture repository and its seeded round-1
document, and pin that ordering with property tests over any routing and
any call order.
"""

from __future__ import annotations

import hashlib
import json
import os
import re

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from spikes.iterate_orchestrator import release
from spikes.iterate_orchestrator.release import Refused, Registry

from .helpers import NEXT_ROUND, SEEDED_RELATIVE, TITLES, make_fixture, reviewers

_FIXTURE_SETTINGS = settings(max_examples=25, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])


@pytest.fixture
def root(tmp_path, monkeypatch, mocker):
    """The spike's fixture repository with its seeded round-1 document, as the cwd."""
    return make_fixture(tmp_path, monkeypatch, mocker)


@pytest.fixture
def registry(root):
    """A registry rooted at the seeded document's review directory."""
    return Registry(SEEDED_RELATIVE.parent)


@pytest.fixture
def token(registry):
    """A registered re-review round: r1 gets B1 and A1, r2 gets B2, r3 gets nothing."""
    return registry.register(NEXT_ROUND, str(SEEDED_RELATIVE), reviewers(r1=["B1", "A1"], r2=["B2"], r3=[]))


def _dispatch_dir(registry, token):
    return registry.review_dir / "dispatch" / token


def _ledger_seeded():
    seeded = SEEDED_RELATIVE.with_name("round-2.md")
    seeded.write_text(
        SEEDED_RELATIVE.read_text().replace(
            "## Rejected in earlier passes\n\nnone", "## Rejected in earlier passes\n\n- `B9` — rejected in pass 1: not a defect"
        )
    )
    return seeded

_IDS = sorted(TITLES)


# ---------------------------------------------------------------------------
# phase2_message / rejected_ledger
# ---------------------------------------------------------------------------


def test_phase2_message_should_return_the_shipped_phase2_block_unquoted():
    """Test the released phase-2 text is the review skill's own block.

    Given:
        The shipped review.md.
    When:
        phase2_message is called with its default skill.
    Then:
        It should return the phase-2 block without its quote markers,
        naming close, reject and carry and both placeholders the release
        replaces.
    """
    # Act
    message = release.phase2_message()

    # Assert
    assert message.startswith("- **Phase 2 — reconcile.**")
    assert not any(line.startswith(">") for line in message.splitlines())
    for disposition in ("**close**", "**reject**", "**carry**"):
        assert disposition in message
    assert "`<the findings routed to this reviewer, as sdlc_review_findings returned them>`" in message
    assert "`<the Rejected in earlier passes ledger, read from the Seeded document file>`" in message


def test_phase2_message_should_stop_at_the_first_blank_line_after_the_block(tmp_path):
    """Test only the quoted block after the marker is returned.

    Given:
        A skill with prose, the phase-2 marker, a quoted block (one line
        quoted without a space), a blank line, then more quoted text.
    When:
        phase2_message is called on it.
    Then:
        It should return the block's lines with `> ` or `>` stripped and
        nothing after the blank line.
    """
    # Arrange
    skill = tmp_path / "review.md"
    skill.write_text(
        "> before\n"
        "The phase-2 message to each reviewer:\n"
        "\n"
        "> first\n"
        ">second\n"
        "> third\n"
        "\n"
        "> after\n"
    )

    # Act
    message = release.phase2_message(skill)

    # Assert
    assert message == "first\nsecond\nthird"


@pytest.mark.parametrize(
    ("ledger", "expected"),
    [
        ("## Rejected in earlier passes\n\n- B9 — rejected: wrong symbol\n\n## Pass 2\n", "- B9 — rejected: wrong symbol"),
        ("## Rejected in earlier passes\n\n## Pass 2\n", "none"),
        ("## Pass 2\n\nnothing\n", "none"),
    ],
    ids=["ledger", "empty-ledger", "no-ledger"],
)
def test_rejected_ledger_should_return_the_section_body_or_none(tmp_path, ledger, expected):
    """Test the rejected ledger a reviewer is released is the document's own.

    Given:
        A document with a populated ledger, an empty one, or none.
    When:
        rejected_ledger is called.
    Then:
        It should return the ledger's body, or `none` when it is empty or
        absent.
    """
    # Arrange
    document = tmp_path / "round-1.md"
    document.write_text(f"# Review\n\n{ledger}")

    # Act
    result = release.rejected_ledger(document)

    # Assert
    assert result == expected


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------


class TestRegistry:
    """Tests for `Registry`'s register, submit, dispose and dispatch."""

    def test_register_should_write_the_round_record_and_return_a_token(self, registry):
        """Test registering a round records who is routed what.

        Given:
            The seeded round-1 document.
        When:
            register is called with two reviewers.
        Then:
            It should return a 16-hex-digit token and write round.json with
            the document, the seeded document, a timestamp and each
            reviewer's role and seeded ids.
        """
        # Act
        token = registry.register(NEXT_ROUND, str(SEEDED_RELATIVE), reviewers(r1=["B1"], r2=[]))

        # Assert
        assert re.fullmatch(r"[0-9a-f]{16}", token)
        record = json.loads((_dispatch_dir(registry, token) / "round.json").read_text())
        assert record["token"] == token
        assert record["document"] == NEXT_ROUND
        assert record["seeded_document"] == str(SEEDED_RELATIVE)
        assert record["registered_at"]
        assert record["reviewers"] == reviewers(r1=["B1"], r2=[])

    def test_register_should_refuse_when_reviewer_ids_repeat(self, registry):
        """Test two reviewers cannot share an id.

        Given:
            A reviewer list naming r1 twice.
        When:
            register is called.
        Then:
            It should refuse (reviewers) and register nothing.
        """
        # Arrange
        routes = reviewers(r1=["B1"]) + reviewers(r1=["B2"])

        # Act & assert
        with pytest.raises(Refused, match=r"Refused \(reviewers\)"):
            registry.register(NEXT_ROUND, str(SEEDED_RELATIVE), routes)
        assert not (registry.review_dir / "dispatch").exists()

    @pytest.mark.parametrize("name", ["../x", "a/b", "", ".hidden"])
    def test_register_should_refuse_a_reviewer_id_that_is_not_a_plain_file_name(self, registry, name):
        """Test a reviewer id cannot steer its record out of the round directory.

        Given:
            A reviewer id with a path separator, an empty one, or one starting
            with a dot.
        When:
            register is called.
        Then:
            It should refuse (reviewers), naming the id, and register nothing.
        """
        # Arrange
        expected = f"Refused (reviewers): reviewer ids must match [A-Za-z0-9][A-Za-z0-9._-]*: {name!r}"

        # Act & assert
        with pytest.raises(Refused, match=re.escape(expected)):
            registry.register(NEXT_ROUND, None, reviewers(**{name: []}))
        assert not (registry.review_dir / "dispatch").exists()

    def test_register_should_refuse_when_a_fresh_round_routes_seeded_ids(self, registry):
        """Test a fresh round has nothing to release.

        Given:
            No seeded document and a reviewer routed B1.
        When:
            register is called.
        Then:
            It should refuse (seeded_ids).
        """
        # Act & assert
        with pytest.raises(Refused, match=r"Refused \(seeded_ids\): a fresh round"):
            registry.register(NEXT_ROUND, None, reviewers(r1=["B1"]))

    def test_register_should_refuse_when_seeded_ids_are_not_in_the_seeded_document(self, registry):
        """Test a routed id must name a seeded finding.

        Given:
            Reviewers routed B1, B7 and A9; the seeded document has B1, B2, A1.
        When:
            register is called.
        Then:
            It should refuse (seeded_ids), naming B7 and A9 sorted.
        """
        # Act & assert
        with pytest.raises(Refused, match=r"Refused \(seeded_ids\): not in .*: A9, B7$"):
            registry.register(NEXT_ROUND, str(SEEDED_RELATIVE), reviewers(r1=["B1", "B7"], r2=["A9"]))

    @pytest.mark.parametrize(
        ("routes", "match"),
        [
            ([], r"Refused \(reviewers\): a round needs at least one reviewer"),
            ([{"reviewer": "r1"}], r"Refused \(reviewers\): every entry needs a `reviewer` and a `role`; entries 0 lack one"),
            (
                [{"reviewer": "r1", "role": "general-purpose"}, {"role": "general-purpose"}],
                r"Refused \(reviewers\): every entry needs .*; entries 1 lack one",
            ),
        ],
        ids=["no-reviewers", "no-role", "no-reviewer"],
    )
    def test_register_should_refuse_a_malformed_reviewer_list_and_write_nothing(self, registry, routes, match):
        """Test a malformed reviewer list is a refusal with nothing on disk.

        Given:
            An empty reviewer list, an entry lacking `role`, or one lacking
            `reviewer`.
        When:
            register is called.
        Then:
            It should refuse (reviewers) and leave no dispatch directory.
        """
        # Act & assert
        with pytest.raises(Refused, match=match):
            registry.register(NEXT_ROUND, str(SEEDED_RELATIVE), routes)
        assert not (registry.review_dir / "dispatch").exists()

    @pytest.mark.parametrize("where", ["outside", "missing", "reviews-root"])
    def test_register_should_refuse_a_seeded_document_the_release_cannot_serve(self, registry, root, where):
        """Test a seeded document is checked at registration, not at the first submit.

        Given:
            A copy of the seeded document outside `.sdlc/reviews`, a path in
            the review directory that does not exist, or a copy in a
            `review-1/` directly under `.sdlc/reviews`, with no target
            directory.
        When:
            register is called with it.
        Then:
            It should refuse (seeded_document), naming it, and leave no
            dispatch directory.
        """
        # Arrange
        seeded = {
            "outside": root / "elsewhere" / "review-1" / "round-1.md",
            "missing": SEEDED_RELATIVE.with_name("round-9.md"),
            "reviews-root": root / ".sdlc" / "reviews" / "review-1" / "round-1.md",
        }[where]
        if where != "missing":
            seeded.parent.mkdir(parents=True, exist_ok=True)
            seeded.write_text(SEEDED_RELATIVE.read_text())

        # Act & assert
        with pytest.raises(Refused, match=r"Refused \(seeded_document\): " + re.escape(str(seeded))):
            registry.register(NEXT_ROUND, str(seeded), reviewers(r1=["B1"]))
        assert not (registry.review_dir / "dispatch").exists()

    @pytest.mark.parametrize(
        ("seeded", "routes"),
        [
            (None, [{"reviewer": "r1", "role": "general-purpose", "seeded_ids": None}]),
            (str(SEEDED_RELATIVE), [{"reviewer": "r1", "role": "general-purpose", "seeded_ids": None}]),
            (str(SEEDED_RELATIVE), [{"reviewer": "r1", "role": "general-purpose", "seeded_ids": "B1"}]),
            (str(SEEDED_RELATIVE), [{"reviewer": "r1", "role": "general-purpose", "seeded_ids": ["B1", "B1"]}]),
            (str(SEEDED_RELATIVE), [{"reviewer": "r1", "role": "general-purpose", "seeded_ids": ["B1", 1]}]),
            (str(SEEDED_RELATIVE), [{"reviewer": "r1", "role": None, "seeded_ids": ["B1"]}]),
        ],
        ids=["null-ids-fresh", "null-ids-seeded", "string-ids", "repeated-id", "non-string-id", "null-role"],
    )
    def test_register_should_refuse_malformed_seeded_ids_or_role_and_write_nothing(self, registry, seeded, routes):
        """Test each entry's `seeded_ids` and `role` are validated before the token is minted.

        Given:
            An entry whose `seeded_ids` is `null` (on a fresh or a seeded
            round), a bare string, a list repeating an id or holding a
            non-string, or whose `role` is `null`.
        When:
            register is called.
        Then:
            It should refuse (reviewers), naming entry 0, and leave no
            dispatch directory.
        """
        # Act & assert
        with pytest.raises(Refused, match=r"Refused \(reviewers\): .*entries 0 are not"):
            registry.register(NEXT_ROUND, seeded, routes)
        assert not (registry.review_dir / "dispatch").exists()

    def test_submit_should_record_phase1_and_release_only_this_reviewers_seeded_subset(self, registry, token):
        """Test the seeded subset is released in reply to the phase-1 submission.

        Given:
            A round routing B1 and A1 to r1 and B2 to r2.
        When:
            r1 submits its phase-1 findings.
        Then:
            It should record the findings with their SHA-256 and a timestamp,
            and reply with the receipt, the phase-2 text with both
            placeholders replaced, B1 and A1's bodies, not B2's, and the
            rejected ledger.
        """
        # Arrange
        findings = "N1 — `remove` swallows every exception"

        # Act
        reply = registry.submit(token, "r1", findings)

        # Assert
        stamp = json.loads((_dispatch_dir(registry, token) / "r1.phase1.json").read_text())
        digest = hashlib.sha256(findings.encode()).hexdigest()
        assert stamp["findings"] == findings
        assert stamp["sha256"] == digest
        assert stamp["submitted_at"]
        assert reply.startswith(f"Phase 1 recorded: r1 sha256:{digest[:16]} at {stamp['submitted_at']}")
        assert "- **Phase 2 — reconcile.**" in reply
        assert "the findings under **Seeded findings** below" in reply
        assert "the ledger under **Rejected in earlier passes** below" in reply
        assert "`<the findings routed to this reviewer, as sdlc_review_findings returned them>`" not in reply
        assert TITLES["B1"] in reply and TITLES["A1"] in reply
        assert TITLES["B2"] not in reply
        assert "sdlc_review_dispose(token, reviewer, dispositions)" in reply
        assert reply.rstrip().endswith("## Rejected in earlier passes\n\nnone")

    @pytest.mark.parametrize("fresh", [False, True], ids=["no-seeded-ids", "fresh-round"])
    def test_submit_should_release_nothing_when_no_seeded_ids_are_routed(self, registry, token, fresh):
        """Test a reviewer with nothing routed to it is told its review is complete.

        Given:
            Reviewer r3 routed no ids on a re-review, or a reviewer on a
            fresh round.
        When:
            It submits phase 1.
        Then:
            It should record phase 1 and reply that nothing is routed, with
            no seeded title and no phase-2 text.
        """
        # Arrange
        if fresh:
            token = registry.register(NEXT_ROUND, None, reviewers(r3=[]))

        # Act
        reply = registry.submit(token, "r3", "none")

        # Assert
        assert (_dispatch_dir(registry, token) / "r3.phase1.json").exists()
        assert "No seeded findings are routed to you." in reply
        assert "Phase 2" not in reply
        assert not any(title in reply for title in TITLES.values())

    def test_submit_should_refuse_a_second_submission_with_different_findings(self, registry, token):
        """Test phase 1 is recorded once.

        Given:
            r1's phase 1 on record.
        When:
            r1 submits different findings.
        Then:
            It should refuse (phase1-recorded) and keep the first record.
        """
        # Arrange
        registry.submit(token, "r1", "first")
        before = (_dispatch_dir(registry, token) / "r1.phase1.json").read_text()

        # Act & assert
        with pytest.raises(Refused, match=r"Refused \(phase1-recorded\)"):
            registry.submit(token, "r1", "second")
        assert (_dispatch_dir(registry, token) / "r1.phase1.json").read_text() == before

    def test_submit_should_return_the_same_release_when_the_same_findings_are_resubmitted(self, registry, token):
        """Test a retry recovers a release whose reply was lost.

        Given:
            r1's phase 1 on record.
        When:
            r1 submits the same findings again.
        Then:
            It should return the first reply unchanged and keep the first
            record.
        """
        # Arrange
        first = registry.submit(token, "r1", "N1 — a finding")
        before = (_dispatch_dir(registry, token) / "r1.phase1.json").read_text()

        # Act
        second = registry.submit(token, "r1", "N1 — a finding")

        # Assert
        assert second == first
        assert (_dispatch_dir(registry, token) / "r1.phase1.json").read_text() == before

    def test_submit_should_leave_no_record_when_the_release_cannot_be_built(self, registry, token, mocker, tmp_path):
        """Test a failure building the release does not lock the reviewer out.

        Given:
            A review skill whose phase-2 marker is missing (its wording moved).
        When:
            r1 submits.
        Then:
            It should raise ValueError and record no phase 1.
        """
        # Arrange
        broken = tmp_path / "review.md"
        broken.write_text("> a skill without the phase-2 marker\n")
        mocker.patch.object(release, "SKILL", broken)

        # Act & assert
        with pytest.raises(ValueError):
            registry.submit(token, "r1", "none")
        assert not (_dispatch_dir(registry, token) / "r1.phase1.json").exists()

    def test_submit_should_release_on_a_retry_after_the_release_could_not_be_built(self, registry, token, mocker, tmp_path):
        """Test a reviewer whose first submission failed can submit again.

        Given:
            A first submission that failed because the skill's phase-2 marker
            was missing, and the shipped skill then restored.
        When:
            r1 submits again.
        Then:
            It should record phase 1 and release r1's subset.
        """
        # Arrange
        shipped = release.SKILL
        broken = tmp_path / "review.md"
        broken.write_text("> a skill without the phase-2 marker\n")
        mocker.patch.object(release, "SKILL", broken)
        with pytest.raises(ValueError):
            registry.submit(token, "r1", "none")
        mocker.patch.object(release, "SKILL", shipped)

        # Act
        reply = registry.submit(token, "r1", "none")

        # Assert
        assert TITLES["B1"] in reply
        assert (_dispatch_dir(registry, token) / "r1.phase1.json").exists()

    def test_submit_should_leave_no_temporary_file_or_record_when_the_write_fails(self, registry, token, mocker):
        """Test a failed phase-1 write leaves the round directory as it was.

        Given:
            A registered round, and `os.link` patched to raise OSError, so
            the write fails after the temporary file is written.
        When:
            r1 submits its phase-1 findings.
        Then:
            It should raise the OSError and leave only `round.json`: no phase-1
            record and no `.tmp` file.
        """
        # Arrange
        mocker.patch.object(release.os, "link", side_effect=OSError("no hard links"))

        # Act & assert
        with pytest.raises(OSError, match="no hard links"):
            registry.submit(token, "r1", "none")
        names = [p.name for p in _dispatch_dir(registry, token).iterdir()]
        assert names == ["round.json"]
        assert not any(name.endswith(".tmp") for name in names)

    def test_submit_should_return_the_recorded_release_when_a_racing_identical_submission_wins(
        self, registry, token, mocker
    ):
        """Test a submission that loses the publish race returns the winner's release.

        Given:
            A registered round, and `os.link` patched so that a racing
            identical submission publishes r1's phase-1 record first.
        When:
            r1 submits its phase-1 findings.
        Then:
            It should return the same release as the recorded submission.
        """
        # Arrange
        link = os.link

        def lose_the_race(source, target):
            link(source, target)
            raise FileExistsError(target)

        mocker.patch.object(release.os, "link", side_effect=lose_the_race)

        # Act
        reply = registry.submit(token, "r1", "none")

        # Assert
        assert reply == registry.submit(token, "r1", "none")
        assert TITLES["B1"] in reply

    def test_submit_should_refuse_an_empty_submission(self, registry, token):
        """Test an empty phase 1 is not a submission.

        Given:
            A registered round.
        When:
            r1 submits whitespace.
        Then:
            It should refuse (findings) and record nothing.
        """
        # Act & assert
        with pytest.raises(Refused, match=r"Refused \(findings\)"):
            registry.submit(token, "r1", "  \n")
        assert not (_dispatch_dir(registry, token) / "r1.phase1.json").exists()

    @pytest.mark.parametrize(
        ("bad_token", "reviewer", "match"),
        [
            ("../../etc", "r1", r"Refused \(token\): .* is not a round token"),
            ("0123456789abcdef", "r1", r"Refused \(token\): no round is registered"),
            (None, "r9", r"Refused \(reviewer\): 'r9' is not registered"),
        ],
        ids=["malformed-token", "unknown-token", "unknown-reviewer"],
    )
    def test_submit_should_refuse_when_the_token_or_reviewer_is_unknown(self, registry, token, bad_token, reviewer, match):
        """Test a submission must name a registered round and reviewer.

        Given:
            A malformed token, a well-formed unregistered token, or an
            unregistered reviewer.
        When:
            submit is called.
        Then:
            It should refuse with the matching reason.
        """
        # Act & assert
        with pytest.raises(Refused, match=match):
            registry.submit(bad_token or token, reviewer, "none")

    @_FIXTURE_SETTINGS
    @given(
        routes=st.lists(st.sets(st.sampled_from(_IDS)), min_size=1, max_size=4),
        order=st.randoms(use_true_random=False),
    )
    def test_submit_should_release_a_seeded_title_only_to_its_own_reviewers_after_phase1(self, registry, routes, order):
        """Test phase-1 blindness holds for any routing and any call order.

        Given:
            Any number of reviewers, each routed any subset of the seeded ids,
            each first attempting a dispose, then submitting, in any order.
        When:
            Every reply is collected.
        Then:
            Every early dispose should be refused, and each submit reply
            should carry exactly the titles of the ids routed to that
            reviewer.
        """
        # Arrange
        names = [f"r{n}" for n in range(len(routes))]
        token = registry.register(
            NEXT_ROUND, str(SEEDED_RELATIVE), reviewers(**{n: sorted(r) for n, r in zip(names, routes)})
        )
        sequence = list(zip(names, routes))
        order.shuffle(sequence)

        for name, routed in sequence:
            # Act
            with pytest.raises(Refused, match=r"phase1-missing"):
                registry.dispose(token, name, "B1 | carry | no | — | x")
            reply = registry.submit(token, name, "none")

            # Assert
            shown = {fid for fid, title in TITLES.items() if title in reply}
            assert shown == routed

    @_FIXTURE_SETTINGS
    @given(findings=st.text(min_size=1).filter(str.strip))
    def test_submit_should_record_the_hash_of_exactly_the_submitted_text(self, registry, findings):
        """Test the recorded hash is the submission's hash.

        Given:
            Any non-blank findings text.
        When:
            A reviewer submits it.
        Then:
            The record should hold the text and its SHA-256, and the receipt
            should carry the hash's first 16 digits.
        """
        # Arrange
        token = registry.register(NEXT_ROUND, None, reviewers(r1=[]))

        # Act
        reply = registry.submit(token, "r1", findings)

        # Assert
        stamp = json.loads((_dispatch_dir(registry, token) / "r1.phase1.json").read_text())
        digest = hashlib.sha256(findings.encode()).hexdigest()
        assert stamp["findings"] == findings
        assert stamp["sha256"] == digest
        assert f"sha256:{digest[:16]}" in reply

    def test_dispose_should_refuse_until_phase1_is_on_record(self, registry, token):
        """Test dispositions before phase 1 are refused.

        Given:
            r1 has submitted nothing.
        When:
            r1 disposes.
        Then:
            It should refuse (phase1-missing), pointing at sdlc_review_submit,
            and write no phase-2 record.
        """
        # Act & assert
        with pytest.raises(Refused, match=r"Refused \(phase1-missing\).*sdlc_review_submit"):
            registry.dispose(token, "r1", "B1 | carry | no | — | still there")
        assert not (_dispatch_dir(registry, token) / "r1.phase2.json").exists()

    def test_dispose_should_refuse_a_block_missing_a_routed_id(self, registry, token):
        """Test an incomplete block is refused unrecorded.

        Given:
            r1's phase 1 on record, routed B1 and A1.
        When:
            r1 disposes B1 only.
        Then:
            It should be refused (missing), naming A1, with no record.
        """
        # Arrange
        registry.submit(token, "r1", "none")

        # Act & assert
        with pytest.raises(Refused, match=r"Refused \(missing\): no line for A1; nothing was recorded"):
            registry.dispose(token, "r1", "B1 | close | yes | — | the slice is start + size")
        assert not (_dispatch_dir(registry, token) / "r1.phase2.json").exists()

    def test_dispose_should_refuse_a_duplicated_id(self, registry, token):
        """Test a block naming an id twice is refused unrecorded.

        Given:
            r1's phase 1 on record, routed B1 and A1.
        When:
            r1 disposes a block with B1 twice (close, then reject).
        Then:
            It should be refused (dispositions) naming B1, with no record.
        """
        # Arrange
        registry.submit(token, "r1", "none")
        duplicated = "B1 | close | yes | — | fixed\nA1 | carry | no | — | shared\nB1 | reject | — | — | wrong"

        # Act & assert
        with pytest.raises(Refused, match=r"Refused \(dispositions\): more than one line for B1; nothing was recorded"):
            registry.dispose(token, "r1", duplicated)
        assert not (_dispatch_dir(registry, token) / "r1.phase2.json").exists()

    def test_dispose_should_accept_a_resubmission_after_a_refusal(self, registry, token):
        """Test a refused block leaves the reviewer free to submit the corrected one.

        Given:
            r1's phase 1 on record, routed B1 and A1, and a first block refused
            for lacking A1.
        When:
            r1 disposes the whole block.
        Then:
            It should be recorded with its hash and reply 2/2.
        """
        # Arrange
        registry.submit(token, "r1", "none")
        partial = "B1 | close | yes | — | the slice is start + size\nevidence prose"
        block = partial + "\nA1 | carry | no | rediscovered | items={} is still shared"
        with pytest.raises(Refused):
            registry.dispose(token, "r1", partial)

        # Act
        reply = registry.dispose(token, "r1", block)

        # Assert
        stamp = json.loads((_dispatch_dir(registry, token) / "r1.phase2.json").read_text())
        assert stamp == {"submitted_at": stamp["submitted_at"], "sha256": hashlib.sha256(block.encode()).hexdigest(), "dispositions": block}
        assert reply == "Dispositions recorded: r1 (2/2)"

    @pytest.mark.parametrize(
        "block",
        [
            "- B1 | close | yes | — | fixed\n- A1 | carry | no | — | still shared",
            "`B1 | close | yes | — | fixed`\n`A1 | carry | no | — | still shared`",
            "```\nB1 | close | yes | — | fixed\nA1 | carry | no | — | still shared\n```\n\nB1: `sort | uniq` shows one",
        ],
        ids=["bulleted", "backticked", "fenced-with-piped-evidence"],
    )
    def test_dispose_should_read_only_disposition_lines(self, registry, token, block):
        """Test markup around the block and pipes in evidence do not change the ids read.

        Given:
            r1's phase 1 on record, routed B1 and A1, and a block that is
            bulleted, backticked, or fenced and followed by evidence quoting a
            shell pipe.
        When:
            r1 disposes.
        Then:
            It should record the block as covering both ids.
        """
        # Arrange
        registry.submit(token, "r1", "none")

        # Act
        reply = registry.dispose(token, "r1", block)

        # Assert
        assert reply == "Dispositions recorded: r1 (2/2)"

    @pytest.mark.parametrize(
        ("block", "match"),
        [
            ("", r"Refused \(dispositions\): no disposition line"),
            ("all fine, nothing to say", r"Refused \(dispositions\): no disposition line"),
            ("B1 | maybe | — | — | x\nA1 | carry | no | — | y", r"Refused \(dispositions\): not one of close, reject, carry, reopen: B1 'maybe'"),
        ],
        ids=["empty", "prose-only", "invalid-word"],
    )
    def test_dispose_should_refuse_a_block_without_valid_disposition_lines(self, registry, token, block, match):
        """Test an empty block or an unknown disposition word is refused unrecorded.

        Given:
            r1's phase 1 on record.
        When:
            r1 disposes an empty block, prose with no disposition line, or a
            line whose disposition word is not close, reject, carry or reopen.
        Then:
            It should refuse (dispositions) and write no phase-2 record.
        """
        # Arrange
        registry.submit(token, "r1", "none")

        # Act & assert
        with pytest.raises(Refused, match=match):
            registry.dispose(token, "r1", block)
        assert not (_dispatch_dir(registry, token) / "r1.phase2.json").exists()

    def test_dispose_should_refuse_a_second_block(self, registry, token):
        """Test dispositions are recorded once.

        Given:
            r2's phase 1 and dispositions on record.
        When:
            r2 disposes again.
        Then:
            It should refuse (phase2-recorded).
        """
        # Arrange
        registry.submit(token, "r2", "none")
        assert registry.dispose(token, "r2", "B2 | carry | no | — | still divides") == "Dispositions recorded: r2 (1/1)"

        # Act & assert
        with pytest.raises(Refused, match=r"Refused \(phase2-recorded\)"):
            registry.dispose(token, "r2", "B2 | close | yes | — | guarded")

    def test_dispose_should_refuse_an_id_routed_to_another_reviewer_or_to_none(self, registry, token):
        """Test a line for an id outside the reviewer's routed set is refused.

        Given:
            r1's phase 1 on record, routed B1 and A1; B2 is routed to r2, and
            Z9 to nobody.
        When:
            r1 disposes B1, A1, B2 and Z9.
        Then:
            It should refuse (dispositions) naming B2 and Z9 as not routed to
            r1, and record nothing.
        """
        # Arrange
        registry.submit(token, "r1", "none")
        block = "B1 | close | yes | — | x\nA1 | carry | no | — | y\nB2 | carry | no | — | z\nZ9 | carry | no | — | w"

        # Act & assert
        with pytest.raises(Refused, match=r"Refused \(dispositions\): not routed to r1: B2, Z9; nothing was recorded"):
            registry.dispose(token, "r1", block)
        assert not (_dispatch_dir(registry, token) / "r1.phase2.json").exists()

    def test_dispose_should_accept_a_reopen_of_an_id_in_the_rejected_ledger(self, registry, root):
        """Test a ledger id is not routed, so a reopen of one is accepted.

        Given:
            A seeded document whose `Rejected in earlier passes` ledger holds
            B9, and r1 routed B1 with its phase 1 on record.
        When:
            r1 disposes B1 and a `reopen` of B9.
        Then:
            r1's block should be recorded with a 1/1 reply.
        """
        # Arrange
        token = registry.register(
            ".sdlc/reviews/inventory/review-1/round-3.md", str(_ledger_seeded()), reviewers(r1=["B1"], r2=["B2"])
        )
        registry.submit(token, "r1", "none")

        # Act
        reply = registry.dispose(token, "r1", "B1 | close | yes | — | fixed\nB9 | reopen | — | — | it is a defect")

        # Assert
        assert reply == "Dispositions recorded: r1 (1/1)"

    def test_dispose_should_refuse_a_carry_of_an_id_in_the_rejected_ledger(self, registry, root):
        """Test only a reopen may name a ledger id.

        Given:
            A seeded document whose `Rejected in earlier passes` ledger holds
            B9, and r2 routed B2 with its phase 1 on record.
        When:
            r2 disposes B2 and a `carry` of B9.
        Then:
            It should refuse B9 as not routed to r2 and record nothing.
        """
        # Arrange
        token = registry.register(
            ".sdlc/reviews/inventory/review-1/round-3.md", str(_ledger_seeded()), reviewers(r1=["B1"], r2=["B2"])
        )
        registry.submit(token, "r2", "none")

        # Act & assert
        with pytest.raises(Refused, match=r"not routed to r2: B9"):
            registry.dispose(token, "r2", "B2 | carry | no | — | x\nB9 | carry | no | — | y")
        assert not (_dispatch_dir(registry, token) / "r2.phase2.json").exists()

    def test_dispose_should_leave_no_temporary_file_or_record_when_the_write_fails(self, registry, token, mocker):
        """Test a failed phase-2 write leaves the round directory as it was.

        Given:
            r1's phase 1 on record, and `os.link` then patched to raise
            OSError, so the write fails after the temporary file is written.
        When:
            r1 disposes a complete block.
        Then:
            It should raise the OSError and leave only `round.json` and r1's
            phase-1 record: no phase-2 record and no `.tmp` file.
        """
        # Arrange
        registry.submit(token, "r1", "none")
        mocker.patch.object(release.os, "link", side_effect=OSError("no hard links"))

        # Act & assert
        with pytest.raises(OSError, match="no hard links"):
            registry.dispose(token, "r1", "B1 | close | yes | — | fixed\nA1 | carry | no | — | shared")
        names = sorted(p.name for p in _dispatch_dir(registry, token).iterdir())
        assert names == ["r1.phase1.json", "round.json"]
        assert not any(name.endswith(".tmp") for name in names)

    def test_dispose_should_refuse_when_a_racing_block_is_recorded_first(self, registry, token, mocker):
        """Test a block that loses the publish race is refused as already recorded.

        Given:
            r1's phase 1 on record, and `os.link` then patched so that a
            racing block publishes r1's phase-2 record first.
        When:
            r1 disposes a complete block.
        Then:
            It should refuse (phase2-recorded).
        """
        # Arrange
        registry.submit(token, "r1", "none")
        link = os.link

        def lose_the_race(source, target):
            link(source, target)
            raise FileExistsError(target)

        mocker.patch.object(release.os, "link", side_effect=lose_the_race)

        # Act & assert
        with pytest.raises(Refused, match=r"Refused \(phase2-recorded\)"):
            registry.dispose(token, "r1", "B1 | close | yes | — | fixed\nA1 | carry | no | — | shared")

    @_FIXTURE_SETTINGS
    @given(routed=st.sets(st.sampled_from(_IDS), min_size=1), answered=st.sets(st.sampled_from(_IDS), min_size=1))
    def test_dispose_should_record_only_a_block_answering_exactly_the_routed_ids(self, registry, routed, answered):
        """Test a block is recorded exactly when it answers the routed ids and no others.

        Given:
            Any non-empty routed set and any non-empty set of ids answered in
            the block.
        When:
            The reviewer disposes after its phase 1.
        Then:
            It should be refused naming the answered ids not routed to it, when
            there are any; otherwise refused naming the routed ids left
            unanswered, when there are any; and recorded otherwise, with no
            record left by a refusal.
        """
        # Arrange
        token = registry.register(NEXT_ROUND, str(SEEDED_RELATIVE), reviewers(r1=sorted(routed)))
        registry.submit(token, "r1", "none")
        block = "\n".join(f"{fid} | carry | no | — | still there" for fid in sorted(answered))
        unrouted = sorted(answered - routed)
        missing = sorted(routed - answered)
        target = _dispatch_dir(registry, token) / "r1.phase2.json"

        # Act & assert
        if unrouted:
            with pytest.raises(Refused, match=re.escape(f"not routed to r1: {', '.join(unrouted)};")):
                registry.dispose(token, "r1", block)
            assert not target.exists()
        elif missing:
            with pytest.raises(Refused, match=re.escape(f"no line for {', '.join(missing)};")):
                registry.dispose(token, "r1", block)
            assert not target.exists()
        else:
            registry.dispose(token, "r1", block)
            assert json.loads(target.read_text())["dispositions"] == block

    def test_dispatch_should_withhold_texts_and_the_seeded_document_until_every_phase1_is_recorded(self, registry, token):
        """Test a reviewer still in phase 1 cannot read its siblings through the record.

        Given:
            r2 through both phases, r1 and r3 through neither.
        When:
            dispatch is called.
        Then:
            It should carry each reviewer's routes and r2's stamps, but no
            phase text and no seeded document, and say phase 1 is incomplete.
        """
        # Arrange
        registry.submit(token, "r2", "N1 — something")
        registry.dispose(token, "r2", "B2 | carry | no | — | still divides")

        # Act
        record = registry.dispatch(token)

        # Assert
        entries = {e["reviewer"]: e for e in record["reviewers"]}
        assert record["phase1_complete"] is False
        assert "seeded_document" not in record
        assert not any(key.endswith("_text") for entry in entries.values() for key in entry)
        assert entries["r2"]["seeded_ids"] == ["B2"]
        assert set(entries["r2"]["phase1"]) == {"submitted_at", "sha256"}
        assert set(entries["r2"]["phase2"]) == {"submitted_at", "sha256"}
        assert entries["r1"]["phase1"] is None and entries["r1"]["phase2"] is None

    def test_dispatch_should_report_each_reviewers_phase_stamps_and_texts_once_phase1_is_complete(self, registry, token):
        """Test the consolidator's record says who was sent what and when each phase landed.

        Given:
            Every reviewer's phase 1 on record, and r2's dispositions.
        When:
            dispatch is called.
        Then:
            It should carry the seeded document, each phase's stamp (timestamp
            and hash; no text inside the stamp) and texts, and None for r1's
            phase 2.
        """
        # Arrange
        registry.submit(token, "r1", "none")
        registry.submit(token, "r2", "N1 — something")
        registry.submit(token, "r3", "none")
        registry.dispose(token, "r2", "B2 | carry | no | — | still divides")

        # Act
        record = registry.dispatch(token)

        # Assert
        entries = {e["reviewer"]: e for e in record["reviewers"]}
        assert record["phase1_complete"] is True
        assert record["seeded_document"] == str(SEEDED_RELATIVE)
        assert set(entries["r2"]["phase1"]) == {"submitted_at", "sha256"}
        assert set(entries["r2"]["phase2"]) == {"submitted_at", "sha256"}
        assert entries["r2"]["phase1_text"] == "N1 — something"
        assert entries["r2"]["phase2_text"] == "B2 | carry | no | — | still divides"
        assert entries["r1"]["phase1_text"] == "none"
        assert entries["r1"]["phase2"] is None

    @pytest.mark.parametrize("fresh", [False, True], ids=["no-seeded-ids", "fresh-round"])
    def test_dispatch_should_report_phase2_null_as_the_end_state_of_a_reviewer_routed_nothing(self, registry, token, fresh):
        """Test a reviewer routed nothing finishes with phase 1 on record and phase 2 absent.

        Given:
            Reviewer r3 routed no ids on a re-review, or a reviewer on a
            fresh round, whose phase 1 is submitted.
        When:
            It tries to dispose an empty block and dispatch is read.
        Then:
            The empty block should be refused, and dispatch should report
            r3's phase 1 set and its phase 2 `None`, its documented end state.
        """
        # Arrange
        if fresh:
            token = registry.register(NEXT_ROUND, None, reviewers(r3=[]))
        else:
            registry.submit(token, "r1", "none")
            registry.submit(token, "r2", "none")
        registry.submit(token, "r3", "none")

        # Act
        with pytest.raises(Refused, match=r"Refused \(dispositions\)"):
            registry.dispose(token, "r3", "")
        entry = {e["reviewer"]: e for e in registry.dispatch(token)["reviewers"]}["r3"]

        # Assert
        assert entry["phase1"] is not None
        assert entry["phase2"] is None
