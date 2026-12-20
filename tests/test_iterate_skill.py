"""Pin the rules the `sdlc_iterate` loop's skills must state.

The loop is an instruction document plus a few state tools, so the skill's
prose is its contract: an agent running it has no way to discover a rule the
text omits. These tests assert the rules the issue requires — the main-thread
execution model, the one up-front gate, the commit discipline, the escalation
list, the finalize pass and the summary — and that each stage skill's waivers
are fenced so they reach only a loop's call.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from sdlc import guides, iterate, ledger, server
from server_helpers import LISTING_BUDGET

ROOT = Path(__file__).resolve().parents[1]
SKILLS = ROOT / "src/sdlc/skills"
ITERATE = SKILLS / "iterate.md"
AGENTS = ROOT / "src/sdlc/AGENTS.md"
README = ROOT / "README.md"

# The stage skills whose approval rules the loop waives.
WAIVING_SKILLS = ["implement", "implement-feedback", "test", "commit", "pr"]

# The stops hands-off mode never resolves: the caps and the origin-based stops.
HANDS_OFF_STOPS = ["`max-rounds`", "`budget`", "`stall-rounds`", "`max-attempts-per-finding`", "`max-stage-attempts`", "regression trip", "displaced-problem"]


def _text() -> str:
    return ITERATE.read_text()


def _section(text: str, heading: str) -> str:
    """Return the body of the section introduced by `heading`, to the next of its level."""
    start = text.index(heading)
    level = "\n" + heading.split(" ", 1)[0] + " "
    nxt = text.find(level, start + len(heading))
    return text[start : nxt if nxt != -1 else len(text)]


def _line(text: str, prefix: str) -> str:
    """Return the single line starting with ``prefix``; Markdown prose here is never hard-wrapped."""
    return next(line for line in text.splitlines() if line.startswith(prefix))


_UNITS = "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split()
_TENS = "_ _ twenty thirty forty fifty sixty seventy eighty ninety".split()


def _number_word(n: int) -> str:
    """Spell a number below one hundred as the README does (``twenty-eight``)."""
    if n < 20:
        return _UNITS[n]
    tens, units = divmod(n, 10)
    return _TENS[tens] + (f"-{_UNITS[units]}" if units else "")


def _tool_list_line(text: str) -> str:
    """Return the README line that counts the tools `sdlc.server` registers.

    Counted from the server module's `_tool` decorators rather than the live
    registry, which spikes extend in the same test session.
    """
    count = len(re.findall(r"^@_tool\(", Path(server.__file__).read_text(), re.MULTILINE))
    return _line(text, f"You now have {_number_word(count)} tools available")


def _waiver(name: str) -> tuple[str, str]:
    """Return ``(fenced Iterate mode span, the rest of the skill)`` for a stage skill."""
    text = (SKILLS / f"{name}.md").read_text()
    start = text.index("<!-- iterate:begin -->\n## Iterate mode")
    end = text.index("<!-- iterate:end -->", start)
    return text[start:end], text[:start] + text[end:]


# ---------------------------------------------------------------------------
# Execution model
# ---------------------------------------------------------------------------


def test_iterate_skill_should_run_in_the_main_thread():
    """Test the loop runs inline and never hands a stage to a subagent.

    Given:
        The review stage must dispatch its own reviewers and keep phase 1
        blind by messaging each one twice.
    When:
        The execution model is read.
    Then:
        It should require the main thread, forbid any stage's Subagent
        Execution brief, say why, and forbid reimplementing a stage.
    """
    # Arrange
    model = _section(_text(), "## Execution model")

    # Act & assert
    assert "MUST run in the **main thread**" in model
    assert "MUST NOT use any stage's \"Subagent Execution\" brief" in model
    assert "`SendMessage`" in model
    assert "MUST NOT reimplement a stage" in model


def test_iterate_skill_should_give_the_present_reason_the_review_stays_in_the_main_thread():
    """Test the execution model states why the review stays here, as present fact.

    Given:
        The spike measured on the CLI that a subagent receives each phase-2
        reply only at its next tool call, and the review skill does not
        wait for it.
    When:
        The execution model is read.
    Then:
        It should give that reason bounded to the CLI, name no pending
        follow-up, and no longer claim a review run inside a subagent
        cannot do it.
    """
    # Arrange
    model = _section(_text(), "## Execution model")

    # Act & assert
    assert "on the CLI" in model
    assert "only at its next tool call" in model
    assert "loses it if it returns first" in model
    assert "does not wait for the replies" in model
    assert "until a follow-up" not in model
    assert "cannot do that" not in model


def test_agents_md_should_give_the_reason_the_review_stays_in_the_main_thread():
    """Test AGENTS.md's loop paragraph gives the same reason as the skill.

    Given:
        AGENTS.md's iterate loop paragraph.
    When:
        It is read.
    Then:
        It should keep the review in the main thread because a subagent
        receives each phase-2 reply only at its next tool call and the
        review skill does not wait, naming no pending follow-up.
    """
    # Arrange
    loop = _line(AGENTS.read_text(), "`sdlc_iterate <issue#> [--resume]` returns")

    # Act & assert
    assert "the review stays in the main thread" in loop
    assert "only at its next tool call" in loop
    assert "does not wait for the replies" in loop
    assert "until a follow-up" not in loop
    assert "cannot do that" not in loop


def test_agents_md_should_bound_the_measured_premise_to_session_spawned_subagents():
    """Test AGENTS.md states the measured premise no broader than measured.

    Given:
        The spike measured nested dispatch on the CLI from a subagent the
        session spawned; a workflow step's subagent has no Agent tool.
    When:
        The loop paragraph is read.
    Then:
        It should say a session-spawned subagent on the CLI can message
        each reviewer twice, and exclude workflow-step subagents.
    """
    # Arrange
    loop = _line(AGENTS.read_text(), "`sdlc_iterate <issue#> [--resume]` returns")

    # Act & assert
    assert "on the Claude Code CLI a subagent spawned by the session" in loop
    assert "not by a workflow step, which has no Agent tool" in loop
    assert "message each one twice" in loop


def test_agents_md_should_point_to_the_spike_for_the_version_and_untried_entry_points():
    """Test AGENTS.md leaves the run-bound details one hop away.

    Given:
        The spike's README records the version measured and the entry
        points not tried.
    When:
        The loop paragraph is read.
    Then:
        It should name the spike and point to its README's Environment
        section for both.
    """
    # Arrange
    loop = _line(AGENTS.read_text(), "`sdlc_iterate <issue#> [--resume]` returns")

    # Act & assert
    assert "`spikes/iterate_orchestrator/` measured a fresh orchestrator per round" in loop
    assert "README's Environment section" in loop
    assert "entry points not tried" in loop


def test_agents_md_should_list_the_spike_as_unpackaged_in_the_layout():
    """Test the directory layout lists the spike and marks it unpackaged.

    Given:
        AGENTS.md's directory layout block.
    When:
        It is read.
    Then:
        It should list `spikes/iterate_orchestrator/` as a spike that is
        not packaged.
    """
    # Act & assert
    assert re.search(r"^├── spikes/iterate_orchestrator/ +← Spike: .*\(not packaged\)$", AGENTS.read_text(), re.MULTILINE)


def test_iterate_skill_should_declare_no_subagent_support():
    """Test the skill's own front matter rules out running it in a subagent.

    Given:
        The skill's front matter.
    When:
        Its subagent support is read.
    Then:
        It should be none.
    """
    # Act & assert
    assert re.search(r"^subagent:\n  support: none$", _text(), re.MULTILINE)


def test_iterate_skill_should_call_every_stage_in_iterate_mode():
    """Test each stage is invoked with the flag that injects its waivers.

    Given:
        The workflow.
    When:
        Its stage calls are read.
    Then:
        Each of implement, test, commit, pr and review should be called with
        iterate=True.
    """
    # Arrange
    text = _text()

    # Act & assert
    for call in (
        "sdlc_implement(<N>, iterate=True)",
        "sdlc_test(<N>, iterate=True)",
        "sdlc_commit(iterate=True)",
        "sdlc_pr(<N>, iterate=True)",
        "sdlc_review(pr_number=<PR>, roles=[…], iterate=True)",
        "sdlc_review(pr_number=<PR>, verify=<review #>, iterate=True)",
    ):
        assert call in text, call


# ---------------------------------------------------------------------------
# The up-front gate
# ---------------------------------------------------------------------------


def test_iterate_skill_should_ask_for_one_up_front_approval_of_the_plans_terms():
    """Test the gate approves the plan's terms together.

    Given:
        The implement step.
    When:
        Its gate is read.
    Then:
        It should name the approved file set, the testing strategy, an
        existing branch, the iteration budget and the push policy as one
        answer, record them with sdlc_iterate_gate before any code, and allow
        uncapped only on an explicit yes.
    """
    # Arrange
    step = _section(_text(), "### 2. Implement, with the up-front gate")

    # Act & assert
    assert "**one up-front gate**" in step
    assert "the **approved file set**" in step
    assert "the **testing strategy**" in step
    assert "an **existing branch**" in step
    assert "the **iteration budget**" in step
    assert "the **push policy**" in step
    assert "for approval in the same answer" in step
    assert "before writing any code" in step
    assert "Pass `token_counts=True` only if you will supply `tokens_used` at every round, and `uncapped=True` only on that explicit yes" in step


def test_iterate_skill_should_ask_the_user_only_at_the_gate_and_the_confirmation():
    """Test nothing else stops for the user: it escalates instead.

    Given:
        The invariants.
    When:
        The approval rule is read.
    Then:
        It should stop for the user at exactly two points, the gate and the
        batched confirmation, and make every other stop an escalation.
    """
    # Arrange
    invariants = _section(_text(), "## Invariants")

    # Act & assert
    rule = next(line for line in invariants.splitlines() if "exactly two points" in line)
    assert "MUST stop for the user" in rule
    assert "up-front gate (step 2)" in rule
    assert "batched confirmation (step 8)" in rule
    assert "**escalation**" in rule


# ---------------------------------------------------------------------------
# Commit discipline and committed state
# ---------------------------------------------------------------------------


def test_iterate_skill_should_keep_every_remediation_a_separate_trailered_commit():
    """Test remediations stay separate commits until the finalize pass.

    Given:
        Attribution reads each remediation's sha.
    When:
        The invariants are read.
    Then:
        They should require one commit per remediation with a Remediates
        trailer, a check after each, and no amend, rebase, squash or force
        push before the finalize pass.
    """
    # Arrange
    invariants = _section(_text(), "## Invariants")

    # Act & assert
    assert "`Remediates: <id>[, <id>…]` trailer" in invariants
    assert any(
        "`sdlc_iterate_check`" in bullet and "MUST" in bullet
        for bullet in invariants.split("\n- ")
    )
    assert "MUST NOT amend, rebase, squash or force-push before the finalize pass" in invariants


def test_iterate_skill_should_autosquash_only_in_the_finalize_pass():
    """Test the deferred autosquash appears once, in step 9.

    Given:
        The whole skill.
    When:
        Its autosquash commands are found.
    Then:
        There should be exactly one, inside the finalize pass, described with
        the regroup as the run's only history rewrites.
    """
    # Arrange
    text = _text()
    finalize = _section(text, "### 9. Finalize pass")

    # Act & assert
    assert text.count("--autosquash") == 1
    assert "--autosquash" in finalize
    assert "the run's only history rewrites" in finalize


def test_iterate_skill_should_review_committed_state_only():
    """Test every round reviews a clean tree.

    Given:
        The invariants and the round-1 step.
    When:
        They are read.
    Then:
        They should require a clean tree at every review by the review's own
        pathspec, so the loop and the review agree on what clean means, and
        both clean checks should refer to it.
    """
    # Arrange
    text = _text()

    # Act & assert
    assert "the working tree MUST be clean at every review, by the review's own test" in text
    assert '`git status --porcelain -- ":(exclude,top)$(git rev-parse --show-prefix).sdlc/reviews"`' in text
    assert "':!.sdlc'" not in text
    assert "Confirm the tree is clean (the Invariants' test)" in _section(text, "### 6. Round 1")
    assert "Confirm the tree is clean (the Invariants' test)" in _section(text, "### 7. Remediation rounds")


def test_iterate_skill_should_state_both_push_policies_and_never_merge():
    """Test the push policy decides every push after the PR opens, and nothing merges.

    Given:
        The PR step and the invariants.
    When:
        They are read.
    Then:
        They should describe never (head mismatch expected, no pr re-run) and
        each-round, and forbid merging or marking the PR ready.
    """
    # Arrange
    text = _text()
    step = _section(text, "### 5. Open the draft PR")

    # Act & assert
    assert "`never` — rounds review the local HEAD" in step
    assert "`head_matches_target: false`, which is expected and recorded as expected" in step
    assert "The `pr` stage does not run again" in step
    assert "`each-round` — after each round's commits, `git push`" in step
    assert "MUST NOT merge the PR or mark it ready for review" in text


def test_iterate_skill_should_freeze_the_judge_before_any_remediation():
    """Test round 1 freezes the judge's inputs, which then stay read-only.

    Given:
        The round-1 step and the invariants.
    When:
        They are read.
    Then:
        The freeze should run before any remediation, and the frozen inputs
        should be named as not editable.
    """
    # Arrange
    text = _text()
    step = _section(text, "### 6. Round 1: review and freeze")

    # Act & assert
    assert "before any remediation, call `sdlc_iterate_freeze(<N>)`" in step
    rule = next(line for line in text.splitlines() if "MUST NOT edit a frozen input" in line)
    for item in ("guides", "role documents", "`.sdlc/config.json`", "acceptance criteria", "test", "fixture", "helper", "`conftest.py`"):
        assert item in rule, item


# ---------------------------------------------------------------------------
# Escalation, termination and the finalize pass
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "trigger",
    [
        "a finding has no pre-selected `[x]` remediation, or only `Other`;",
        "a stage returns another skill than the one the loop expects (`unexpected-skill`",
        "`sdlc_iterate_check` or `sdlc_iterate_round` returns `ESCALATE`",
        "`sdlc_iterate_round` returns `stop: <condition>`;",
        "`sdlc_iterate_record(event=\"stage\")` returns `escalate`",
        "`Refused (verify-target)`, `Refused (unsealed-round)`, `Refused (not-a-control-round)` or `Refused (flat-layout)`: the cause is the round on disk, a target directory still holding flat-layout reviews (the user runs the migration the refusal names), or a `control=True` the run does not allow",
    ],
)
def test_iterate_skill_should_list_each_escalation_trigger(trigger):
    """Test each condition the issue says escalates is in the escalation list.

    Given:
        The Escalation section.
    When:
        Its list is read.
    Then:
        It should name the trigger.
    """
    # Act & assert
    assert trigger in _section(_text(), "## Escalation")


def test_iterate_skill_should_end_an_escalated_run_resumably_without_finalizing():
    """Test an escalation stops the run, keeps its shas and points at --resume.

    Given:
        The Escalation section.
    When:
        It is read.
    Then:
        It should say an escalation ends the run rather than blocking, that
        `--resume` continues it, and that it does not finalize.
    """
    # Arrange
    section = _section(_text(), "## Escalation")

    # Act & assert
    assert "An escalation ends the run; it does not block waiting for an answer." in section
    assert "`sdlc_iterate <N> --resume`" in section
    assert "**Escalation does not finalize.**" in section


def test_iterate_skill_should_map_every_resume_step():
    """Test every resume step a tool records maps back to a workflow step.

    Given:
        The resume steps the tools record: the stage names, remediate, the
        remediation check, confirm and finalize.
    When:
        The resume mapping is read.
    Then:
        Each should be mapped.
    """
    # Arrange
    start = _section(_text(), "### 1. Start or resume")

    # Act & assert
    for step in ("implement", "test", "commit", "pr", "review", "remediate", "confirm", "finalize"):
        assert f"`{step}` →" in start, step
    assert "`remediation-check <sha>` →" in start


def test_iterate_skill_should_batch_the_confirmation_into_one_message():
    """Test the batched confirmation asks once, for every entry together.

    Given:
        Step 8.
    When:
        It is read.
    Then:
        It should present every Confirm line in one message and record the
        answers through the confirm event.
    """
    # Arrange
    step = _section(_text(), "### 8. Batched confirmation")

    # Act & assert
    assert "in **one** message" in step
    assert 'sdlc_iterate_record(<N>, event="confirm", confirmed=[…], declined=[…])' in step


@pytest.mark.parametrize(
    "item",
    [
        "1. **Strip residue**",
        "2. **The deferred autosquash.**",
        "3. **Run the full test suite.**",
        "4. **Push**",
    ],
)
def test_iterate_skill_should_finalize_in_four_steps(item):
    """Test the finalize pass strips residue, autosquashes, tests and pushes.

    Given:
        Step 9.
    When:
        Its list is read.
    Then:
        It should carry the item.
    """
    # Act & assert
    assert item in _section(_text(), "### 9. Finalize pass")


def test_iterate_skill_should_regroup_through_the_commit_skill_in_iterate_mode():
    """Test the finalize regroup reaches commit.md's waivers through its endpoint.

    Given:
        Step 9's autosquash item, which regroups a history that mixes kinds.
    When:
        It is read.
    Then:
        It should call sdlc_commit(iterate=True), so the regroup does not stop
        for commit.md's approvals, and name commit.md's finalize regroup
        procedure so the skill knows which path it is on.
    """
    # Arrange
    step = _section(_text(), "### 9. Finalize pass")
    item = step[step.index("2. **The deferred autosquash.**") : step.index("3. **Run the full test suite.**")]

    # Act & assert
    assert "`sdlc_commit(iterate=True)`" in item
    assert "**finalize regroup**" in item


def test_iterate_skill_should_say_a_resume_refreshes_the_caps():
    """Test step 1 tells the agent how a cap stop is resolved.

    Given:
        Step 1.
    When:
        It is read.
    Then:
        It should say a resume re-reads the config's caps from disk and keeps
        the recorded rounds and attempts.
    """
    # Arrange
    step = _section(_text(), "### 1. Start or resume")

    # Act & assert
    assert "A resume re-reads the config's caps from disk and keeps the recorded rounds and attempts" in step


def test_iterate_skill_should_escalate_when_a_state_tool_refuses():
    """Test a refused or failed state tool still leaves a step to resume from.

    Given:
        The Escalation section.
    When:
        It is read.
    Then:
        It should make any reply other than a tool's success shape an
        escalation recorded with the tool's message and a resume-map step,
        naming each success shape — `Already frozen at` among them — and
        step 6 should treat either freeze reply as frozen and escalate any
        other.
    """
    # Arrange
    text = _text()
    section = _section(text, "## Escalation")
    step = _section(text, "### 6. Round 1")

    # Act & assert
    assert "other than its success shape" in section
    assert "the tool's message as the detail" in section
    assert "resume-map" in section and "`resume_step`" in section
    shapes = ("Gate recorded", "Frozen at", "Already frozen at", "PASS", "ok", "retry", "escalated", "clean", "continue", "finished")
    for shape in shapes:
        assert f"`{shape}`" in section, shape
    assert "`Frozen at` or `Already frozen at`" in step
    assert "unless the recorded state already has a manifest" in step


def test_iterate_skill_should_not_re_record_an_escalation_a_tool_recorded():
    """Test the stage event's own escalation is in the self-recorded exception.

    Given:
        The Escalation section.
    When:
        Its exception for replies a tool recorded itself is read.
    Then:
        It should name `ESCALATE`, `stop:` and the stage event's `escalate`,
        and the parenthetical should credit the stage tool too.
    """
    # Arrange
    section = _section(_text(), "## Escalation")
    exception = section[section.index("unless the tool recorded it itself") :]

    # Act & assert
    assert "`ESCALATE`" in exception.split(")")[0]
    assert "`stop:`" in exception.split(")")[0]
    assert "stage event's `escalate`" in exception.split(")")[0]
    assert "the check, round and stage tools record their own" in section


def test_iterate_skill_should_retry_a_correctable_refusal_once():
    """Test argument refusals and gate refusals do not end the run outright.

    Given:
        The Escalation section.
    When:
        Its exceptions are read.
    Then:
        It should retry an argument refusal once before escalating, and
        resolve a `Gate not recorded:` reply inside the gate without
        recording it.
    """
    # Arrange
    section = _section(_text(), "## Escalation")

    # Act & assert
    assert "`Refused (<code>): …`" in section
    assert "`missing-arguments`" in section
    assert "retry once" in section
    assert "`Gate not recorded:`" in section
    assert "not recorded" in section.split("`Gate not recorded:`", 1)[1]


def test_iterate_skill_should_abort_a_conflicted_autosquash():
    """Test the deferred autosquash captures its head and escapes a conflict.

    Given:
        Step 9's autosquash item.
    When:
        It is read.
    Then:
        It should note the head before the rebase, abort and escalate on a
        conflict, and reset to that head when the trees differ.
    """
    # Arrange
    finalize = _section(_text(), "### 9. Finalize pass")

    # Act & assert
    assert "`pre=$(git rev-parse HEAD)`" in finalize
    assert "`git rebase --abort`" in finalize
    assert '`git diff "$pre" HEAD`' in finalize
    assert '`git reset --hard "$pre"`' in finalize


def test_iterate_skill_should_remediate_only_the_gating_findings():
    """Test step 7.1 limits the walk to the verdict's gating ids.

    Given:
        Step 7's remediation item.
    When:
        It is read.
    Then:
        It should carry in the `Gating:` ids, report the other findings as
        debt, and allow a new commit for an omission.
    """
    # Arrange
    step = _section(_text(), "### 7. Remediation rounds")

    # Act & assert
    assert "`Gating:` line" in step
    assert "as debt" in step
    assert "a new commit for an omission" in step


def test_iterate_skill_should_escalate_when_remediation_finds_no_review_document():
    """Test step 7.1 says what a non-feedback result means.

    Given:
        Step 7.
    When:
        Its remediate item is read.
    Then:
        It should escalate with `unexpected-skill` when implement returns any
        skill other than implement-feedback.
    """
    # Arrange
    step = _section(_text(), "### 7. Remediation rounds")

    # Act & assert
    assert "if it returns any other skill" in step
    assert "escalate with reason `unexpected-skill`" in step


def test_iterate_skill_should_name_every_id_in_the_confirmation():
    """Test step 8 says an incomplete answer is refused.

    Given:
        Step 8.
    When:
        It is read.
    Then:
        It should say to name every id and that an incomplete answer is refused.
    """
    # Arrange
    step = _section(_text(), "### 8. Batched confirmation")

    # Act & assert
    assert "naming every id; an incomplete answer is refused" in step


def test_iterate_skill_should_say_the_server_enforces_a_token_cap_from_the_transcripts():
    """Test step 2 says where an enforceable token cap is counted from.

    Given:
        Step 2.
    When:
        It is read.
    Then:
        It should say the server enforces a token cap from the session's
        transcripts, and otherwise only from reported counts, passing
        token_counts to the gate.
    """
    # Arrange
    step = _section(_text(), "### 2. Implement, with the up-front gate")

    # Act & assert
    assert "from the session's Claude Code transcripts" in step
    assert "only from counts it reports" in step
    assert "token_counts=" in step


def test_iterate_skill_should_summarise_the_ending_condition_and_the_rules_prompt():
    """Test the summary names what ended the loop and blames the rules on rejection.

    Given:
        Step 10.
    When:
        It is read.
    Then:
        It should name the ending condition first and, on a clean ending,
        prompt the user to file a rule, role or guide follow-up rather than
        re-run the loop.
    """
    # Arrange
    step = _section(_text(), "### 10. Summary")

    # Act & assert
    assert "**names the condition that ended the loop** first" in step
    assert "`unexpected-skill`" in step
    assert "the rules failed, not the code" in step
    assert "File a follow-up against the rule, role or guide rather than re-running the loop" in step


# ---------------------------------------------------------------------------
# The stage skills' waivers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", WAIVING_SKILLS)
def test_stage_skill_should_fence_its_iterate_mode_section(name):
    """Test each stage's waivers sit inside one iterate fence.

    Given:
        A stage skill the loop calls.
    When:
        Its source is read.
    Then:
        It should hold exactly one Iterate mode section, inside an iterate
        fence, saying exactly which rules it waives when the directive is
        present.
    """
    # Arrange
    text = (SKILLS / f"{name}.md").read_text()

    # Act
    section, _ = _waiver(name)

    # Assert
    assert text.count("## Iterate mode") == 1
    assert "When an `Iterate mode:` directive is present" in section
    assert "exactly these rules are waived" in section


@pytest.mark.parametrize("name", WAIVING_SKILLS)
def test_stage_skill_should_waive_only_rules_it_states(name):
    """Test every rule a waiver quotes is a rule the skill actually states.

    Given:
        A stage skill's Iterate mode section, whose bold spans quote the rules
        it waives.
    When:
        Each quoted rule is looked up in the rest of the skill.
    Then:
        It should be found verbatim: a waiver of a rule the skill does not
        state names nothing, and a paraphrase would leave the real rule
        standing.
    """
    # Arrange
    section, rest = _waiver(name)
    quoted = [q for bold in re.findall(r"\*\*(.+?)\*\*", section) for q in re.findall(r'"(.+?)"', bold)]

    # Act & assert
    assert quoted, "the section quotes no rule"
    for rule in quoted:
        assert rule in rest, rule


def test_implement_skill_should_keep_the_planning_approval_as_the_gate():
    """Test the implement waiver leaves the plan approval standing.

    Given:
        The implement skill's Iterate mode section.
    When:
        It is read.
    Then:
        It should say the planning-phase approval is not waived and must
        carry the approved file set, testing strategy, budget and push
        policy.
    """
    # Arrange
    section, _ = _waiver("implement")

    # Act & assert
    assert "The planning-phase approval is **not** waived" in section
    for term in ("the approved file set", "the testing strategy", "the iteration budget", "the push policy"):
        assert term in section, term


def test_implement_feedback_skill_should_escalate_a_finding_without_a_selection():
    """Test the feedback waiver applies only a pre-selected remediation.

    Given:
        The implement-feedback skill's Iterate mode section.
    When:
        It is read.
    Then:
        It should walk only the gating findings, applying each `[x]`
        remediation without asking and reporting the rest as debt, escalate
        a gating finding with none or only Other, and commit each
        remediation with a Remediates trailer.
    """
    # Arrange
    section, _ = _waiver("implement-feedback")

    # Act & assert
    assert "`Gating:` line" in section
    assert "pre-selected `[x]` remediation without asking" in section
    assert "as debt" in section
    assert "A gating finding with no `[x]`, or with only `Other` checked, is not applied: escalate." in section
    assert '--trailer "Remediates: <id>"' in section


def test_implement_feedback_skill_should_commit_an_omission_without_a_fixup():
    """Test the iterate commit command has a form for an omission finding.

    Given:
        The implement-feedback skill's Iterate mode section.
    When:
        Its commit commands are read.
    Then:
        It should give the `--fixup` form for a finding with an owning
        commit and an ordinary `git commit -m` form, with the Remediates
        trailer, for an omission.
    """
    # Arrange
    section, _ = _waiver("implement-feedback")
    omission = section[section.index("for an omission") :]

    # Act & assert
    assert "git commit --fixup=<sha>" in section
    assert 'git commit -m "<type>: <subject>"' in omission
    assert '--trailer "Remediates: <id>"' in omission.split("never a `--fixup`")[0]


def test_test_skill_should_pass_a_guideless_change_the_strategy_left_untested():
    """Test the test-guide stop yields to an approved no-tests strategy.

    Given:
        The test skill's Iterate mode section.
    When:
        It is read.
    Then:
        It should waive the no-test-guide stop only when the approved
        testing strategy says no tests, passing the stage, and escalate
        otherwise.
    """
    # Arrange
    section, _ = _waiver("test")
    bullet = section[section.index("**The test-guide stop**") :]

    # Act & assert
    assert "approved testing strategy says the change needs no tests" in bullet
    assert "records the stage as passed" in bullet
    assert "Otherwise it escalates" in bullet


def test_commit_skill_should_forbid_rewriting_history_in_iterate_mode():
    """Test the commit waiver keeps fixups separate until the finalize pass.

    Given:
        The commit skill's Iterate mode section.
    When:
        It is read.
    Then:
        It should forbid amend, squash, rebase and autosquash.
    """
    # Arrange
    section, _ = _waiver("commit")

    # Act & assert
    assert "MUST NOT amend, squash, rebase or autosquash" in section


def test_commit_skill_should_except_the_finalize_regroup_from_its_waivers():
    """Test the finalize regroup can be performed as the iterate skill asks.

    Given:
        The commit skill's Iterate mode section, which otherwise waives the
        staging branch and bans rewriting history.
    When:
        It is read.
    Then:
        It should name the finalize regroup as the exception, give its
        procedure over a clean tree — a mixed intent-to-add reset of a
        staging branch onto the merge-base, steps 3–6 as written, a clean
        and tree-equality check and a hard reset of the working branch —
        and waive only the approval prompts.
    """
    # Arrange
    section, _ = _waiver("commit")

    # Act & assert
    assert "**The finalize regroup is the exception.**" in section
    assert "the amend and rebase ban does not apply" in section
    assert "git checkout -b {branch}-staging" in section
    assert 'git reset -N "$(git merge-base HEAD <default branch>)"' in section
    assert "git reset --soft" not in section
    assert "Step 1's clean-tree stop does not apply" in section
    assert "`git diff --cached` in place of `git diff HEAD`" not in section
    assert "`git status --porcelain`" in section
    assert '`git diff "$orig" HEAD`' in section
    assert "git reset --hard {branch}-staging" in section
    assert "Only the approval prompts" in section


def test_commit_skill_should_state_the_remediates_trailer_outside_any_fence():
    """Test the Remediates trailer is a footer rule every commit run can read.

    Given:
        The commit skill's footer rules.
    When:
        The trailer rule is looked up.
    Then:
        It should be outside the iterate fence and say finding ids are not
        the forbidden issue references.
    """
    # Arrange
    _, rest = _waiver("commit")

    # Act
    rule = next(line for line in rest.splitlines() if "`Remediates: <id>[, <id>…]` trailer" in line)

    # Assert
    assert rule.startswith("- A commit that remediates review findings MUST carry")
    assert "final trailer block" in rule
    assert "Finding ids are not issue references" in rule


def test_pr_skill_should_keep_the_pr_a_draft_in_iterate_mode():
    """Test the pr waiver does not reach the ready or push rules.

    Given:
        The pr skill's Iterate mode section.
    When:
        It is read.
    Then:
        It should keep the PR a draft and defer pushes to the push policy.
    """
    # Arrange
    section, _ = _waiver("pr")

    # Act & assert
    assert "The PR is still a draft and is never marked ready." in section
    assert "Push only when the loop's push policy allows it" in section


def test_pr_skill_should_list_auto_accepted_decisions_only_in_its_iterate_span():
    """Test the pr skill renders a hands-off run's decisions only in iterate mode.

    Given:
        The pr skill's fenced Iterate mode section and the rest of the skill.
    When:
        Both are read.
    Then:
        The fenced span should name `{{auto_accepted}}` under `Hands-off: on`,
        and the rest should not mention auto-accepted decisions.
    """
    # Arrange
    fenced, rest = _waiver("pr")

    # Act & assert
    assert "{{auto_accepted}}" in fenced
    assert "Hands-off: on" in fenced
    assert "auto_accepted" not in rest


def test_review_skill_should_fence_the_clean_tree_rule():
    """Test the review's iterate rules are fenced so ordinary reviews never see them.

    Given:
        The review skill's source.
    When:
        The clean-tree rule and the hand-back are located.
    Then:
        Each should sit inside an iterate fence.
    """
    # Arrange
    text = (SKILLS / "review.md").read_text()
    spans = re.findall(r"<!-- iterate:begin -->\n(.*?)<!-- iterate:end -->", text, re.DOTALL)

    # Act & assert
    assert any("delete the metadata file and STOP before dispatching any reviewer" in s for s in spans)
    assert any('"head_mismatch_expected": true' in s for s in spans)
    assert any("hand the `Review document:` path back to the `iterate` skill" in s for s in spans)


# ---------------------------------------------------------------------------
# Documentation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "tool",
    [
        "sdlc_iterate",
        "sdlc_iterate_gate",
        "sdlc_iterate_freeze",
        "sdlc_iterate_check",
        "sdlc_iterate_round",
        "sdlc_iterate_record",
        "sdlc_iterate_origin",
        "sdlc_iterate_churn",
        "sdlc_iterate_revert",
        "sdlc_iterate_lint",
        "sdlc_iterate_summary",
    ],
)
def test_agents_md_should_list_each_iterate_tool(tool):
    """Test AGENTS.md's tool table carries the loop and its state tools.

    Given:
        AGENTS.md, the canonical statement of pipeline behaviour.
    When:
        Its tool table is read.
    Then:
        It should carry a row for the tool.
    """
    # Act & assert
    assert re.search(rf"^\| `{tool}` \|", AGENTS.read_text(), re.MULTILINE)


def test_agents_md_should_reference_the_loop_in_the_pipeline_references():
    """Test the pipeline references name the loop.

    Given:
        AGENTS.md's Pipeline References.
    When:
        They are read.
    Then:
        They should give the loop's sequence.
    """
    # Act & assert
    assert "The loop is referenced as: `sdlc_iterate` =" in AGENTS.read_text()


def test_readme_should_describe_sdlc_iterate():
    """Test the README tells a user the loop exists and how to resume it.

    Given:
        The README.
    When:
        It is read.
    Then:
        It should list sdlc_iterate in its tool table and describe --resume.
    """
    # Arrange
    text = README.read_text()

    # Act & assert
    assert re.search(r"^\| `sdlc_iterate` \|", text, re.MULTILINE)
    assert "--resume" in text


def _caps_block() -> str:
    text = AGENTS.read_text()
    start = text.index("**Caps** — the")
    end = text.index("\n\n**", start)
    return text[start:end]


def test_agents_md_should_describe_per_run_overrides_under_caps():
    """Test AGENTS.md's caps list states how a run overrides a cap.

    Given:
        AGENTS.md's Caps block.
    When:
        Its Per-run overrides bullet is read.
    Then:
        It should name the `overrides=` argument, the key list and validator,
        that an override does not trip the frozen judge, and the gate-only
        keys it refuses.
    """
    # Arrange
    block = _caps_block()

    # Act
    bullet = _line(block, "- **Per-run overrides**")

    # Assert
    for token in ("overrides=", "guides.ITERATE_OVERRIDE_KEYS", "guides.validate_overrides", "frozen judge", "`budget`", "`push`", "`models`", "`control-round`"):
        assert token in bullet, token


@pytest.mark.parametrize("key", guides.ITERATE_OVERRIDE_KEYS)
def test_agents_md_should_document_every_overridable_cap(key):
    """Test every cap a run may override is documented in the caps block.

    Given:
        An overridable cap key and AGENTS.md's Caps block.
    When:
        The block is read.
    Then:
        It should name the key.
    """
    # Arrange
    block = _caps_block()

    # Act & assert
    assert f"`{key}`" in block


@pytest.mark.parametrize("token", ["--auto-accept", "auto_accept=True", "`iterate.AUTO_ACCEPT_DECISIONS`", "`Hands-off: on`", "frozen judge", *HANDS_OFF_STOPS])
def test_agents_md_should_describe_hands_off_mode(token):
    """Test AGENTS.md's hands-off paragraph names its entry, its kinds and what stays a stop.

    Given:
        AGENTS.md's Hands-off mode paragraph.
    When:
        It is read.
    Then:
        It should contain the token.
    """
    # Arrange
    paragraph = _line(AGENTS.read_text(), "**Hands-off mode.**")

    # Act & assert
    assert token in paragraph


def test_agents_md_should_name_hands_off_mode_in_escalation_the_ledger_and_the_summary():
    """Test AGENTS.md carries hands-off mode into escalation, the ledger and the summary.

    Given:
        AGENTS.md's escalation, ledger and summary-counts paragraphs.
    When:
        They are read.
    Then:
        Escalation should name hands-off mode, the ledger should record its
        fields at schema 9, and the summary should render `{{auto_accepted}}`.
    """
    # Arrange
    text = AGENTS.read_text()

    # Act
    escalation = _line(text, "**Escalation ends the run")
    ledger_line = _line(text, "**The ledger.**")
    summary = _line(text, "**The summary's counts.**")

    # Assert
    assert "**Hands-off mode**" in escalation
    for token in ("schema 9", "`auto_accept`", "`overrides`", "`auto_accepted`"):
        assert token in ledger_line, token
    assert "{{auto_accepted}}" in summary


def test_readme_should_describe_hands_off_mode_and_per_run_overrides():
    """Test the README tells a user about hands-off mode and per-run overrides.

    Given:
        The README.
    When:
        It is read.
    Then:
        It should name `--auto-accept`, `overrides={`, hands-off mode and the
        frozen judge.
    """
    # Arrange
    text = README.read_text()

    # Act & assert
    for token in ("--auto-accept", "overrides={", "hands-off mode", "frozen judge"):
        assert token in text, token


def test_iterate_skill_should_escalate_when_step_2_returns_another_skill():
    """Test step 2 has a route when the implement endpoint finds an existing PR.

    Given:
        Step 2 of the iterate skill.
    When:
        It is read.
    Then:
        It should escalate with reason `unexpected-skill` when sdlc_implement
        returns a skill other than `implement`.
    """
    # Arrange
    step = _section(_text(), "### 2. Implement, with the up-front gate")

    # Act & assert
    assert "if it returns another skill (a PR already exists), escalate with reason `unexpected-skill`" in step


def test_iterate_skill_should_leave_the_clean_ending_to_finish():
    """Test step 8 says the confirmation does not end the run.

    Given:
        Step 8 of the iterate skill.
    When:
        It is read.
    Then:
        It should say only step 9's finish ends the run, and that the
        endpoint passes the answers to the next round.
    """
    # Arrange
    step = _section(_text(), "### 8. Batched confirmation")

    # Act & assert
    assert "Only step 9's `finish` ends the run." in step
    assert "`Confirmation answers:`" in step


def test_commit_skill_should_exempt_the_loops_artifacts_in_iterate_mode():
    """Test the commit skill neither commits nor reports the loop's own files.

    Given:
        commit.md's fenced Iterate mode section.
    When:
        It is read.
    Then:
        It should name `.sdlc/reviews/**` and `.sdlc/iterate/**` as neither
        committed nor reported.
    """
    # Arrange
    span, _ = _waiver("commit")

    # Act & assert
    assert "`.sdlc/reviews/**` and `.sdlc/iterate/**` are neither committed nor reported" in span


def test_review_skill_should_apply_the_confirmation_answers_inside_the_iterate_fence():
    """Test the consolidator is told to apply the confirmation answers, in iterate mode only.

    Given:
        review.md.
    When:
        Its iterate spans are read.
    Then:
        The sentence consuming `Confirmation answers:` should sit inside an
        iterate fence.
    """
    # Arrange
    text = (SKILLS / "review.md").read_text()
    spans = re.findall(r"<!-- iterate:begin -->(.*?)<!-- iterate:end -->", text, re.DOTALL)

    # Act
    inside = [span for span in spans if "`Confirmation answers:` directive" in span]

    # Assert
    assert inside
    assert "every answered id leaves the section" in inside[0]
    assert text.count("Confirmation answers:") == sum(span.count("Confirmation answers:") for span in spans)


def test_review_skill_should_take_an_iterate_rounds_diff_from_local_committed_state():
    """Test an iterate round reviews the local HEAD rather than the remote PR diff.

    Given:
        The review skill assembled for an iterate re-review and for an
        ordinary re-review.
    When:
        The PR-mode acquisition is read.
    Then:
        Only the iterate assembly should take the diff from a local git diff
        ending at HEAD and skip the PR-head checkout.
    """
    # Arrange
    from sdlc.server import review_phase

    local = 'git diff "$(git merge-base HEAD <remote>/<baseRefName>)" HEAD'
    skip = "Skip the checkout and the warning"

    # Act
    looped = review_phase(None, rereview=True, iterate=True)
    plain = review_phase(None, rereview=True, iterate=False)

    # Assert
    assert local in looped
    assert skip in looped
    assert local not in plain
    assert skip not in plain


def test_implement_feedback_skill_should_name_what_the_loops_check_escalates_on():
    """Test the remediator is told what the frozen judge and scope check trip on.

    Given:
        The implement-feedback skill's Iterate mode section.
    When:
        It is read.
    Then:
        It should name pre-existing tests and fixtures, suppressions and
        public signatures, and say such a remediation is reported rather
        than committed.
    """
    # Arrange
    section, _ = _waiver("implement-feedback")

    # Act & assert
    for item in ("existed at round 1", "fixture", "`noqa`", "`type: ignore`", "public Python signature", "`max-remediation-lines`"):
        assert item in section, item
    assert "is not committed: name it in your report instead" in section


def test_iterate_skill_should_route_a_user_ending_at_a_resume_to_finalize():
    """Test step 1 says how a run the user ends at a resume is finished.

    Given:
        Step 1.
    When:
        It is read.
    Then:
        It should send the run to step 9 and finish it with
        `condition="ended-by-user"`, never `clean`.
    """
    # Arrange
    step = _section(_text(), "### 1. Start or resume")

    # Act & assert
    assert 'go to step 9 and finish with `condition="ended-by-user"`' in step
    assert "never `clean`" in step


def test_iterate_skill_should_choose_round_1_roles_through_the_role_tools():
    """Test round 1's roles come from the role tools over the PR's files.

    Given:
        Step 6.
    When:
        It is read.
    Then:
        It should name `sdlc_roles` and `sdlc_role_scope` and pass every role
        with a non-empty scope.
    """
    # Arrange
    step = _section(_text(), "### 6. Round 1: review and freeze")

    # Act & assert
    assert "`sdlc_roles`" in step
    assert "`sdlc_role_scope`" in step
    assert "every role whose scope is non-empty" in step


def test_iterate_skill_should_forbid_estimating_token_use():
    """Test a token cap is fed only harness-reported counts.

    Given:
        Steps 2 and 6.
    When:
        They are read.
    Then:
        Step 2 should say a client with no transcripts enforces a token cap
        only from counts it reports, and step 6 should forbid an estimate.
    """
    # Arrange
    text = _text()

    # Act & assert
    assert "only from counts it reports" in _section(text, "### 2. Implement, with the up-front gate")
    assert "never an estimate" in _section(text, "### 6. Round 1: review and freeze")
    assert "estimate, if known" not in text


def test_iterate_skill_should_hand_off_the_push_under_never():
    """Test the summary gives the exact hand-off for a run that never pushed.

    Given:
        Step 10.
    When:
        It is read.
    Then:
        Under `never` it should name a force-with-lease push and a
        description refresh.
    """
    # Arrange
    step = _section(_text(), "### 10. Summary")

    # Act & assert
    assert "`git push --force-with-lease`" in step
    assert "`sdlc_pr <N>`" in step


def test_iterate_skill_should_keep_the_closure_rule_out_of_the_escalation_list():
    """Test a gated removal that fails the closure rules is not listed as an escalation.

    Given:
        The Escalation section.
    When:
        Its list and the sentence after it are read.
    Then:
        No list item should name the closure rules, and a sentence should
        say such a removal does not escalate.
    """
    # Arrange
    section = _section(_text(), "## Escalation")

    # Act
    items = [line for line in section.splitlines() if line.startswith("- ")]

    # Assert
    assert not any("closure rules" in item for item in items)
    assert "A gated removal that fails the closure rules does not escalate" in section


# ---------------------------------------------------------------------------
# Attribution, reverts, churn and the ledger
# ---------------------------------------------------------------------------


def test_iterate_skill_should_revert_before_remediating():
    """Test a planned revert is carried out before the next remediation.

    Given:
        Step 7 of the iterate skill.
    When:
        It is read.
    Then:
        A Revert step should come before Remediate, call sdlc_iterate_revert
        and name both guards.
    """
    # Arrange
    step = _section(_text(), "### 7. Remediation rounds")

    # Act & assert
    revert = step.index("0. **Revert.**")
    assert revert < step.index("1. **Remediate.**")
    assert "`sdlc_iterate_revert(<N>)`" in step
    assert "the balloon guard" in step


def test_iterate_skill_should_retry_each_reverted_finding_where_it_gates():
    """Test a reverted finding is retried in the round it gates, from injected data.

    Given:
        Step 7's Revert step.
    When:
        It is read.
    Then:
        A revert-on-regression finding should be retried by step 1 through
        the `Reverted remediations:` directive, and a balloon-reverted
        finding once the next review restores it.
    """
    # Arrange
    revert = _line(_section(_text(), "### 7. Remediation rounds"), "0. **Revert.**")

    # Act & assert
    assert "step 1" in revert
    assert "`Reverted remediations:`" in revert
    assert "balloon-reverted finding" in revert
    assert "the next review restores it" in revert


def test_iterate_skill_should_record_a_hypothesis_and_check_churn_before_each_commit():
    """Test each remediation is preceded by its hypothesis and checked for churn.

    Given:
        Step 7's Remediate step.
    When:
        It is read.
    Then:
        It should record a hypothesis before each remediation and run
        sdlc_iterate_churn before each commit, routing its three answers.
    """
    # Arrange
    remediate = _line(_section(_text(), "### 7. Remediation rounds"), "1. **Remediate.**")

    # Act & assert
    assert 'records a one-line hypothesis (`sdlc_iterate_record(event="hypothesis")`)' in remediate
    assert "with the files staged, runs `sdlc_iterate_churn`" in remediate
    assert "`PASS` or `ADMIT` → commit; `ESCALATE` → step 10, committing nothing" in remediate


def test_iterate_skill_should_check_churn_before_committing_the_rest():
    """Test step 7.2's leftover remediations are churn-checked before their commit.

    Given:
        Step 7's Commit-the-rest step.
    When:
        It is read.
    Then:
        It should call sdlc_iterate_churn before sdlc_commit(iterate=True).
    """
    # Arrange
    rest = _line(_section(_text(), "### 7. Remediation rounds"), "2. **Commit the rest.**")

    # Act & assert
    assert rest.index("sdlc_iterate_churn") < rest.index("sdlc_commit(iterate=True)")


def test_iterate_skill_invariants_should_churn_check_every_remediation_commit():
    """Test the Invariants require a churn check before each remediation commit.

    Given:
        The Invariants section.
    When:
        Its commit rule is read.
    Then:
        It should name sdlc_iterate_churn beside the `Remediates:` trailer.
    """
    # Arrange
    rule = _line(_section(_text(), "## Invariants"), "- MUST commit every remediation")

    # Act & assert
    assert "`Remediates:" in rule
    assert "sdlc_iterate_churn" in rule


def test_iterate_skill_should_name_the_origin_based_stop_conditions():
    """Test the caps paragraph states the regression trip and the displaced problem.

    Given:
        Step 7's statement of the caps the round tool enforces.
    When:
        It is read.
    Then:
        It should give the regression trip's formula over two rounds and the
        displaced-problem condition.
    """
    # Arrange
    caps = _line(_section(_text(), "### 7. Remediation rounds"), "The round tool enforces the caps:")

    # Act & assert
    assert "`regression-trip` (regressions ≥ `max(regression-floor, regression-budget × closed)` two rounds running)" in caps
    assert "`displaced-problem`" in caps
    assert "a regression of its remediated finding's nature at a new reference" in caps


@pytest.mark.parametrize("reason", ["`churn`", "`revert-failed`", "`no-alternative`", "`regression-trip`", "`displaced-problem`"])
def test_iterate_skill_should_name_each_new_ending_in_the_summary(reason):
    """Test the summary can name every new reason the loop ends on.

    Given:
        Step 10's list of ending conditions.
    When:
        It is read.
    Then:
        It should name the reason.
    """
    # Arrange
    ending = _line(_section(_text(), "### 10. Summary"), "- **names the condition that ended the loop**")

    # Act & assert
    assert reason in ending


def test_iterate_skill_should_escalate_on_churn_and_a_failed_revert():
    """Test the escalation list covers the new tools' escalations.

    Given:
        The Escalation section.
    When:
        It is read.
    Then:
        It should name churn, a failed revert and no alternative.
    """
    # Arrange
    section = _section(_text(), "## Escalation")

    # Act & assert
    for token in ("`ESCALATE (churn)`", "`ESCALATE (revert-failed)`", "`no-alternative`"):
        assert token in section, token


@pytest.mark.parametrize("shape", ["`ADMIT`", "`Reverted`", "`Nothing to revert.`", "`recorded`", "`<id>: origin:`", "`<id>: check:`"])
def test_iterate_skill_should_accept_the_new_tools_success_shapes(shape):
    """Test a new tool's success reply is not mistaken for an escalation.

    Given:
        The Escalation section's list of success shapes.
    When:
        It is read.
    Then:
        It should list the shape.
    """
    # Arrange
    section = _section(_text(), "## Escalation")

    # Act & assert
    assert shape in section


def test_implement_feedback_skill_should_name_the_auto_accept_directive_only_in_its_iterate_span():
    """Test the Auto-accept directive is named only where iterate mode reaches.

    Given:
        The implement-feedback skill's fenced Iterate mode section and the rest.
    When:
        Both are read.
    Then:
        The fenced span should name `Auto-accept: on`, and the rest should not
        mention Auto-accept at all.
    """
    # Arrange
    fenced, rest = _waiver("implement-feedback")

    # Act & assert
    assert "Auto-accept: on" in fenced
    assert "Auto-accept" not in rest


def test_iterate_skill_should_retry_a_refused_origin_request_once():
    """Test a refused origin request is corrected and retried, not escalated at once.

    Given:
        The Escalation section.
    When:
        Its retry exception is read.
    Then:
        It should name the origin tool's refusal code among the refusals
        retried once.
    """
    # Arrange
    retry = _line(_section(_text(), "## Escalation"), "An escalation ends the run")

    # Act & assert
    exception = retry[retry.index("Except:"):]
    assert "`invalid-findings`" in exception
    assert "retry once" in exception


@pytest.mark.parametrize("code", ["verify-target", "unsealed-round", "flat-layout"])
def test_iterate_skill_should_escalate_a_refusal_that_depends_on_the_review_on_disk(code):
    """Test a refusal a corrected call cannot clear is escalated, not retried.

    Given:
        The Escalation section.
    When:
        Its retry exception and its escalation list are read.
    Then:
        The exception should not name the code, and the list should, with
        a resume step.
    """
    # Arrange
    section = _section(_text(), "## Escalation")
    retry = _line(section, "An escalation ends the run")
    exception = retry[retry.index("Except:"):]

    # Act
    escalation = next(
        (line for line in section.splitlines() if line.startswith("- ") and f"`Refused ({code})`" in line), ""
    )

    # Assert
    assert f"`{code}`" not in exception
    assert escalation
    assert 'resume_step="review"' in escalation


def test_iterate_skill_should_map_the_shas_after_the_autosquash_and_the_regroup():
    """Test the finalize event runs once the history is final.

    Given:
        Step 9's autosquash item.
    When:
        It is read.
    Then:
        The finalize event should follow the autosquash's diff check and the
        regroup, so the map never names a commit the regroup dissolved.
    """
    # Arrange
    item = _line(_section(_text(), "### 9. Finalize pass"), "2. **The deferred autosquash.**")

    # Act
    finalize = item.index('sdlc_iterate_record(<N>, event="finalize", base=<that merge-base>)')

    # Assert
    assert item.index('`git diff "$pre" HEAD` MUST print nothing') < item.index("regroup it") < finalize


def test_iterate_skill_should_read_the_ledger_into_the_summary():
    """Test the summary reports attribution from the ledger.

    Given:
        Step 10.
    When:
        It is read.
    Then:
        It should read review-<#>/iterate.json for regressions, reverts, the three
        outcomes and latent findings as recall, not progress.
    """
    # Arrange
    summary = _section(_text(), "### 10. Summary")

    # Act & assert
    assert "`.sdlc/reviews/issue-#<N>/review-<#>/iterate.json`" in summary
    for outcome in ("strategy-right", "strategy-wrong", "execution-poor"):
        assert outcome in summary, outcome
    assert "recall, not progress" in summary


def test_iterate_skill_should_say_the_regression_caps_are_consumed():
    """Test the caps directive no longer says the regression caps are unused.

    Given:
        The Arguments section's caps directive.
    When:
        It is read.
    Then:
        It should say the regression caps set the trip and churn-share the
        churn check, and not that they are not consumed.
    """
    # Arrange
    directive = _line(_section(_text(), "## Arguments"), "- `Iterate caps: {…}`")

    # Act & assert
    assert "`regression-floor` and `regression-budget` set the regression trip; `churn-share` the churn check" in directive
    assert "not consumed yet" not in directive


def test_iterate_skill_should_ask_for_one_graph_refresh_at_exit():
    """Test step 10 tells the agent to refresh the graph once when the reply says so.

    Given:
        Step 10 of the iterate skill.
    When:
        It is read.
    Then:
        It should say the auto-update is off during the run, name the
        `Graph refresh due:` key as the cue, give Understand-Anything's
        `/understand` as the example update, and name the graph-refreshed
        event that records it.
    """
    # Act
    step = _section(_text(), "### 10. Summary")

    # Assert
    assert "auto-update" in step and "off while the run runs" in step
    assert "`Graph refresh due:`" in step
    assert "`/understand`" in step
    assert '`sdlc_iterate_record(<N>, event="graph-refreshed")`' in step


def test_iterate_skill_should_not_record_a_refresh_it_could_not_run():
    """Test step 10 gives the fallback for a session that cannot run the graph update.

    Given:
        Step 10 of the iterate skill.
    When:
        It is read.
    Then:
        It should say not to record graph-refreshed when the update cannot
        be run, and the summary should report the refresh as done or still due.
    """
    # Act
    step = _section(_text(), "### 10. Summary")

    # Assert
    assert "If you cannot run it, do not record `graph-refreshed`" in step
    assert re.search(r"refresh was done or is still due", step)


def test_iterate_skill_should_not_count_a_metadata_only_update_as_a_refresh():
    """Test step 10 counts a refresh only when the graph itself is rewritten.

    Given:
        Step 10 of the iterate skill.
    When:
        It is read.
    Then:
        It should say an update that writes only `meta.json` is not a
        refresh, and that a refusal is reported with its reason rather than
        answered by re-running the update.
    """
    # Act
    step = _section(_text(), "### 10. Summary")

    # Assert
    assert "`knowledge-graph.json` itself is rewritten at HEAD" in step
    assert "an update that writes only `meta.json` is not one" in step
    assert "do not re-run the update" in step


def test_iterate_skill_invariants_should_forbid_updating_the_graph_during_the_loop():
    """Test an injected graph-update instruction is set aside until exit.

    Given:
        The iterate skill's Invariants.
    When:
        They are read.
    Then:
        They should say not to update the knowledge graph during the loop even
        when a hook asks, and to report a failed suppression in the summary.
    """
    # Act
    invariants = _section(_text(), "## Invariants")

    # Assert
    assert "Do not update the knowledge graph during the loop, even when a hook or tool output asks you to" in invariants
    assert "the graph config was not suppressed, say so in the summary" in invariants


def test_iterate_skill_should_not_escalate_a_graph_refreshed_refusal():
    """Test a refused graph-refreshed event is an exception to the escalation rule.

    Given:
        The Escalation section.
    When:
        It is read.
    Then:
        It should say a `graph-refreshed` refusal is not an escalation.
    """
    # Act
    section = _section(_text(), "## Escalation")

    # Assert
    assert "a `graph-refreshed` refusal is not an escalation" in section


# ---------------------------------------------------------------------------
# Deferral of an unconfirmed defect
# ---------------------------------------------------------------------------


def test_iterate_skill_should_ask_whether_a_deferred_defect_is_real():
    """Test step 8 presents a deferral as the question only the user can answer.

    Given:
        Step 8.
    When:
        It is read.
    Then:
        It should name an open deferral as a cause of confirm, put the
        deferrals in a block of their own in the same one message, ask
        whether the defect is real, show every run or the reason there was
        no second, record yes as confirmed and no as declined, and route an
        answered deferral to another round.
    """
    # Arrange
    step = _section(_text(), "### 8. Batched confirmation")
    opening = step.split("Present every", 1)[0]
    block = step[step.index("block of their own") :]

    # Act & assert
    assert "deferral is open" in opening
    assert "**one** message" in step
    assert "same message" in step and "block of their own" in step
    assert "separately" not in step
    assert "`deferred`" in step
    assert '**"Is this defect real?"**' in block
    assert "every run" in block and "`no corrected artifact`" in block
    assert block.index("`confirmed`") < block.index("`declined`")
    assert "deferral answered" in step and "`continue`" in step


def test_iterate_skill_should_summarise_deferrals_apart_from_debt():
    """Test step 10 lists deferrals on their own with the user's answer.

    Given:
        Step 10.
    When:
        Its remaining-work bullet is read.
    Then:
        It should list each deferral after advisory debt and incidental
        deferrals, sourced from the ledger rounds' deferred lists rather than
        the round tool's Deferred line, with the user's answer.
    """
    # Arrange
    bullet = _line(_section(_text(), "### 10. Summary"), "- gives the rounds run")
    apart = bullet[bullet.index("apart") :]

    # Act & assert
    assert bullet.index("advisory debt") < bullet.index("incidental deferrals") < bullet.index("apart")
    assert "ledger" in apart and "`deferred`" in apart
    assert "`Deferred` line" not in apart
    assert "answer" in apart and "unanswered" in apart


def test_agents_md_should_describe_the_deferral_and_why_it_is_not_a_re_tier():
    """Test AGENTS.md states the deferral and drops PR #52's restatement.

    Given:
        AGENTS.md.
    When:
        It is read.
    Then:
        It should describe the one repair attempt and the deferral, say why
        it is not a re-tier to Tier 3, exclude a confirmed deferral from
        churn's auto-admission, record deferrals in the ledger, and no
        longer say confirming a defect escalation restates it as judgement.
    """
    # Arrange
    text = AGENTS.read_text()

    # Act & assert
    assert "**Deferral of an unconfirmed defect.**" in text
    assert "**one repair attempt**" in text
    assert "*Why a deferral and not a re-tier to Tier 3.*" in text
    assert "**Incidental means off-issue**" in text
    assert "**A re-tier to incidental is a gated removal**" in text
    assert "`deferred`" in text and "schema 3" in text
    assert "churn does not auto-admit it" in text
    assert "as phase 2 does" in text
    assert "restates its basis as `judgement`" not in text


def test_readme_should_put_deferrals_in_the_batched_confirmation():
    """Test the README's loop description names the deferral.

    Given:
        The README's sdlc_iterate section.
    When:
        It is read.
    Then:
        It should list deferrals among what the batched confirmation asks.
    """
    # Arrange
    paragraph = _line(README.read_text(), "Once you trust the gates, `sdlc_iterate")

    # Act & assert
    assert "every deferral" in paragraph[paragraph.index("in one batch") :]


def test_implement_feedback_skill_should_report_a_deferral_rather_than_remediate_it():
    """Test the loop's remediator leaves a deferral to the user.

    Given:
        A deferral is never on the Gating line.
    When:
        implement-feedback's fenced Iterate mode section is read.
    Then:
        It should report a deferral as awaiting the user's confirmation among
        the findings it does not walk.
    """
    # Arrange
    span, _ = _waiver("implement-feedback")

    # Act & assert
    assert "deferred defect" in span and "after repair" in span
    assert "awaiting the user's confirmation" in span


def test_implement_feedback_skill_should_keep_the_tier_3_deferral_rules_off_a_confirmed_defect():
    """Test the incidental-deferral report does not swallow a gating finding.

    Given:
        implement-feedback's report of the Tier 3 deferrals after the walk.
    When:
        The paragraph that follows it is read.
    Then:
        It should be iterate-fenced, limit those rules to Tier 3, and walk a
        Confirmed by user finding like any gating one.
    """
    # Arrange
    text = (SKILLS / "implement-feedback.md").read_text()
    report = text.index("**After the walk — report the deferrals.**")

    # Act
    following = text[text.index("\n", report) + 1 :].splitlines()[:3]

    # Assert
    assert following[0] == "<!-- iterate:begin -->"
    assert following[1].startswith("**(iterate)** These rules are for Tier 3 only.")
    assert "Confirmed by user" in following[1]
    assert "walked like any gating finding" in following[1]
    assert following[2] == "<!-- iterate:end -->"


def test_iterate_skill_should_exempt_a_confirmed_deferral_from_the_pin_line():
    """Test the loop's commit rule agrees with implement-feedback's pin waiver.

    Given:
        Step 7's remediation item, which names the Pin line for a defect.
    When:
        It is read.
    Then:
        It should exempt a defect carrying a Confirmed by user line.
    """
    # Arrange
    item = _line(_text(), "1. **Remediate.**")

    # Act & assert
    assert "for a `defect` not carrying `**Confirmed by user:**`, its `Pin:` line" in item


# ---------------------------------------------------------------------------
# The control round
# ---------------------------------------------------------------------------


def test_iterate_skill_should_offer_the_control_round_at_the_gate():
    """Test the gate presents the control round as part of the budget.

    Given:
        The implement step's up-front gate.
    When:
        It is read.
    Then:
        It should offer the control round directly under the iteration
        budget, as part of it, stating that it spends wall clock and tokens
        but not max-rounds, defaulting to the config, and pass the answer to
        sdlc_iterate_gate as control_round.
    """
    # Arrange
    step = _section(_text(), "### 2. Implement, with the up-front gate")
    items = [line for line in step.splitlines() if line.startswith("- the **")]

    # Act
    item = _line(step, "- the **control round**")

    # Assert
    assert items.index(item) == items.index(_line(step, "- the **iteration budget**")) + 1
    assert "part of the budget" in item
    assert "not `max-rounds`" in item
    assert "`control-round` in `Iterate caps`" in item
    assert 'control_round=…, session_id=…, models={"reviewer": …, "remediator": …}, model=…)` before writing any code' in step


def test_iterate_skill_should_run_the_control_round_after_the_freeze_and_before_remediation():
    """Test step 6 runs the control round over the same HEAD and records it as one.

    Given:
        Step 6, round 1's review and freeze.
    When:
        Its control-round paragraph is read.
    Then:
        It should run a verify review with round 1's roles and reviewers per
        role over the same HEAD before any remediation, record it with
        control=True, and say it is recorded but not counted.
    """
    # Arrange
    step = _section(_text(), "### 6. Round 1: review and freeze")

    # Act
    paragraph = _line(step, "**Control round.**")

    # Assert
    assert "before any remediation" in paragraph
    assert "sdlc_review(pr_number=<PR>, verify=<review #>, iterate=True)" in paragraph
    assert "round 1's roles and the same `Reviewers per role`" in paragraph
    assert "over the same HEAD" in paragraph
    assert 'sdlc_iterate_round(<N>, "<its path>", control=True)' in paragraph
    assert "recorded but not counted" in paragraph
    assert step.index("sdlc_iterate_freeze") < step.index("**Control round.**")


def test_iterate_skill_should_route_the_control_round_from_step_6s_verdict_map():
    """Test step 6's verdict map reaches the control round and its own verdict.

    Given:
        Step 6's list of first-line verdicts.
    When:
        Its continue and control entries are read.
    Then:
        The continue entry should name the control round, and a control entry
        should lead to step 7, remediate its Gating: line, and say where to go
        with none.
    """
    # Arrange
    step = _section(_text(), "### 6. Round 1: review and freeze")

    # Act
    proceed = _line(step, "- `continue` →")
    control = _line(step, "- `control` →")

    # Assert
    assert "**Control round**" in proceed
    assert "step 7" in control
    assert "remediate its `Gating:` line" in control
    assert "item 4" in control


def test_iterate_skill_should_resume_into_the_control_round_only_when_the_state_shows_it_due():
    """Test step 1's resume map keys the control round on the state's due marker.

    Given:
        Step 1's map from resume steps to stages.
    When:
        Its review entry is read.
    Then:
        It should send the resume to the control round only when the state
        shows it due and the escalation was not not-a-control-round.
    """
    # Arrange
    step = _section(_text(), "### 1. Start or resume")

    # Act
    resume = _line(step, "Resume steps map to stages:")

    # Assert
    assert "step 6's **Control round** when the state shows it `due`" in resume
    assert "not `not-a-control-round`" in resume


def test_iterate_skill_should_name_the_recovery_from_a_not_a_control_round_escalation():
    """Test the escalation names the user's two ways out of not-a-control-round.

    Given:
        The Escalation section's list of escalating refusals.
    When:
        Its not-a-control-round entry is read.
    Then:
        It should name turning the control round off at the gate and recording
        the round as a counted one, or re-running the control review.
    """
    # Arrange
    section = _section(_text(), "## Escalation")

    # Act
    entry = _line(section, "- `Refused (verify-target)`")

    # Assert
    assert "sdlc_iterate_gate(<N>, control_round=False)" in entry
    assert "without `control=True`" in entry
    assert "re-run the control review" in entry


def test_iterate_skill_should_label_a_control_round_removal_at_the_batched_confirmation():
    """Test step 8 says a control-round removal was made on unchanged code.

    Given:
        Step 8, the batched confirmation.
    When:
        It is read.
    Then:
        It should tell the agent to say a control round removal was made on
        unchanged code.
    """
    # Act
    step = _section(_text(), "### 8. Batched confirmation")

    # Assert
    assert "`control round` removal was made on unchanged code" in step


def test_iterate_skill_should_state_the_noise_calibrated_stall_rule():
    """Test step 7 says how a noise floor changes what counts as progress.

    Given:
        Step 7's statement of the caps the round tool enforces.
    When:
        It is read.
    Then:
        It should say that with a noise floor only a pin close or more
        closures than its close flips count.
    """
    # Act
    caps = _line(_section(_text(), "### 7. Remediation rounds"), "The round tool enforces the caps")

    # Assert
    for token in ("`stall-rounds`", "noise floor", "pin", "`close` flips"):
        assert token in caps


def test_iterate_skill_should_report_the_noise_marks_in_the_summary():
    """Test the summary reports each round's latents against the floor.

    Given:
        Step 10, the summary.
    When:
        It is read.
    Then:
        It should report each round's recorded noise mark, within noise or
        above noise, and the ledger's noise floor.
    """
    # Act
    summary = _section(_text(), "### 10. Summary")

    # Assert
    for token in ("`noise`", "`within noise`", "`above noise`", "`noise_floor`"):
        assert token in summary


@pytest.mark.parametrize(
    ("paragraph", "tokens"),
    [
        ("**Control round.**", ("`control=True`", "`not-a-control-round`", "recorded but not counted", "**noise floor**")),
        ("- `latent-release-from-round`", ("control round",)),
        ("- `control-round`", ("control round",)),
        ("**Attribution.**", ("`latent-release-from-round`",)),
        ("**The ledger.**", ("`control`", "`noise_floor`", "`within noise`", "`above noise`")),
    ],
    ids=["control-round", "release-cap", "control-cap", "attribution", "ledger"],
)
def test_agents_md_should_describe_the_control_round_and_the_calibration(paragraph, tokens):
    """Test AGENTS.md states the control round under Caps, Attribution and The ledger.

    Given:
        AGENTS.md, the canonical statement of pipeline behaviour.
    When:
        The paragraph or caps entry is read.
    Then:
        It should carry each of the rule's tokens.
    """
    # Act
    text = _line(AGENTS.read_text(), paragraph)

    # Assert
    for token in tokens:
        assert token in text


# ---------------------------------------------------------------------------
# Token spend from the Claude Code transcripts
# ---------------------------------------------------------------------------


def _agents_paragraph(prefix: str) -> str:
    return _line(AGENTS.read_text(), prefix)


def test_iterate_skill_should_pass_the_shells_session_id_to_the_gate():
    """Test the gate records the session the agent reads from its own shell.

    Given:
        The iterate skill's up-front gate step.
    When:
        It is read.
    Then:
        It should pass session_id to sdlc_iterate_gate, read with
        `echo "$CLAUDE_CODE_SESSION_ID"`, and omit it when empty.
    """
    # Arrange
    step = _section(_text(), "### 2. Implement, with the up-front gate")

    # Act & assert
    assert 'control_round=…, session_id=…, models={"reviewer": …, "remediator": …}, model=…)` before writing any code' in step
    assert '`echo "$CLAUDE_CODE_SESSION_ID"`' in step
    assert "omit it when empty" in step


def test_iterate_skill_should_pass_the_session_id_on_a_resume():
    """Test a resume records the session that resumed the run.

    Given:
        The iterate skill's start-or-resume step.
    When:
        It is read.
    Then:
        Every resume should record its own model through the gate, adding
        the shell's session id unless the resume passed session_id, so the
        gate's fallback names this session's model, without asking the
        user, an id already recorded being ignored.
    """
    # Arrange
    step = _section(_text(), "### 1. Start or resume")

    # Act
    sentence = _line(step, "On a fresh start")

    # Assert
    assert "On `--resume`, call `sdlc_iterate_gate(<N>, model=…)` with your own model" in sentence
    assert "adding `session_id=…`" in sentence
    assert '`echo "$CLAUDE_CODE_SESSION_ID"`' in sentence
    assert "unless you passed it to `sdlc_iterate`" in sentence
    assert "no user approval" in sentence
    assert "already recorded is ignored" in sentence


def test_iterate_skill_should_list_the_session_line_among_the_resume_directives():
    """Test the Arguments section names the resume's Session: line.

    Given:
        The iterate skill's Arguments section.
    When:
        Its --resume directives are read.
    Then:
        They should name the `Session:` line and tell it apart from the
        state's `Sessions:` list.
    """
    # Arrange
    resume = _line(_section(_text(), "## Arguments"), "- **On `--resume` only:**")

    # Act & assert
    assert "`Session:`" in resume
    assert "`Sessions:`" in resume


def test_iterate_skill_should_name_the_remedy_for_an_unavailable_token_count():
    """Test a budget stop for an unavailable count is not met by raising the cap.

    Given:
        The iterate skill's start-or-resume step.
    When:
        It is read.
    Then:
        It should name the `token count unavailable` stop, record the
        session as its remedy when none is recorded, and when a recorded
        session's transcript is missing or unreadable turn to another cap.
    """
    # Arrange
    step = _section(_text(), "### 1. Start or resume")

    # Act
    sentence = _line(step, "On a fresh start")

    # Assert
    stop = sentence.index("token count unavailable")
    remedy = sentence[stop:]
    assert "not resolved by raising the cap" in remedy
    assert "session_id=" in sentence
    assert "no session is recorded" in remedy
    assert "missing or unreadable" in remedy
    assert "recording does not help" in remedy
    assert "`token_counts=True`" in remedy[remedy.index("recording does not help") :]


def test_iterate_skill_should_resolve_a_refused_gate_call_at_a_resume_inside_the_gate():
    """Test a gate refusal at step 1 is not read as an escalation.

    Given:
        The Escalation section.
    When:
        Its `Gate not recorded:` carve-out is read.
    Then:
        It should cover step 1, where a resume records the session, as
        well as step 2.
    """
    # Arrange
    section = _section(_text(), "## Escalation")

    # Act
    carve_out = section[: section.index("`Gate not recorded:`")].rsplit(";", 1)[1]

    # Assert
    assert "step 1 or 2" in carve_out


def test_iterate_skill_should_state_the_transcript_counts_weights():
    """Test the gate step tells the user how a token cap is counted.

    Given:
        The iterate skill's up-front gate step.
    When:
        It is read.
    Then:
        It should say the server enforces the cap from the transcripts and
        give each usage field's weight.
    """
    # Arrange
    step = _section(_text(), "### 2. Implement, with the up-front gate")

    # Act & assert
    assert "token cap" in step
    assert "Claude Code transcripts" in step
    assert "input 1, cache write 1.25, cache read 0.05, output 5" in step


def test_iterate_skill_should_let_the_round_tool_count_when_no_tokens_are_supplied():
    """Test step 6 leaves the count to the tool unless the agent supplies one.

    Given:
        The iterate skill's round 1 step.
    When:
        It is read.
    Then:
        It should pass tokens_used only when the gate recorded
        token_counts=True, weighted and never an estimate, and otherwise say
        the tool counts the transcripts and names the source.
    """
    # Arrange
    step = _section(_text(), "### 6. Round 1: review and freeze")

    # Act
    clause = step[step.index("`tokens_used=`") : step.index("and act on its first line")]

    # Assert
    assert "`token_counts=True`" in clause
    assert "weighted" in clause
    assert "never an estimate" in clause
    assert "the tool counts the transcripts" in clause
    assert "`tokens:`" in clause


def test_iterate_skill_should_not_wait_for_the_harness_to_report_token_use():
    """Test no text still says a token cap needs the harness to report usage.

    Given:
        The iterate skill and AGENTS.md.
    When:
        They are read.
    Then:
        Neither should say the harness reports the run's token use.
    """
    # Act & assert
    for text in (_text(), AGENTS.read_text()):
        assert "harness reports" not in text
        assert "only when the harness" not in text


def test_agents_md_should_describe_the_transcript_count():
    """Test AGENTS.md's Token spend section states the count's cross-cutting rules.

    Given:
        AGENTS.md's Token spend paragraphs.
    When:
        They are read.
    Then:
        They should name the source line and the supplied-count fallback,
        defer the counting rules to iterate.token_spend, and name the
        transcript locations, the weights, rebuilds, the roles, and an
        unavailable count as never zero.
    """
    # Arrange
    text = AGENTS.read_text()
    start = text.index("**Token spend.**")
    section = text[start : text.index("\n\n**", start)]

    # Act & assert
    assert "a supplied count still wins" in section
    assert "`tokens: <n> weighted (transcripts)`" in section
    assert "`tokens: <n> (reported)`" in section
    assert "`iterate.token_spend`" in section
    assert "`$CLAUDE_CONFIG_DIR/projects`" in section
    assert "`~/.claude/projects`" in section
    assert "`<session>/subagents/`" in section
    assert "`input_tokens` 1" in section
    assert "`cache_creation_input_tokens` 1.25" in section
    assert "`cache_read_input_tokens` 0.05" in section
    assert "`output_tokens` 5" in section
    assert "**rebuilds**" in section
    assert "`main`" in section and "`reviewers`" in section and "`other`" in section
    assert "heuristic" in section
    assert "**unavailable, never zero**" in section


def test_agents_md_should_check_the_token_cap_against_the_weighted_spend():
    """Test the caps say a token budget is checked against the weighted total.

    Given:
        AGENTS.md's `budget` cap entry.
    When:
        It is read.
    Then:
        It should name the weighted spend and why an unweighted sum is not used.
    """
    # Arrange
    entry = _agents_paragraph("- `budget` — the defaults offered at the up-front gate.")

    # Act & assert
    assert "checked against the run's **weighted** token spend" in entry
    assert "unweighted" in entry
    assert "cache reads" in entry


def test_agents_md_should_make_a_tokens_only_budget_enforceable_from_transcripts():
    """Test the up-front gate paragraph states when a tokens-only budget is enforceable.

    Given:
        AGENTS.md's One up-front gate paragraph.
    When:
        It is read.
    Then:
        It should say a readable transcript (`transcripts`) or reported
        counts make it enforceable, and the run's sessions paragraph
        should record the sessions list with the agent's id first.
    """
    # Arrange
    paragraph = _agents_paragraph("**One up-front gate.**")
    sessions = _agents_paragraph("**The run's sessions.**")

    # Act & assert
    assert "`transcripts`" in paragraph
    assert "enforceable" in paragraph
    assert "with neither it counts as uncapped" in paragraph
    assert "`sessions`" in sessions
    assert "`sdlc_iterate(resume=True, session_id=…)` adds the new one" in sessions
    assert "The agent's id comes first" in sessions


def test_agents_md_should_list_the_ledgers_schema_5_budget_fields():
    """Test the ledger paragraph names the budget fields schema 5 adds.

    Given:
        AGENTS.md's ledger paragraph.
    When:
        It is read.
    Then:
        It should name tokens_source, tokens_weighted, tokens_raw, rebuilds
        and by_role under schema 5.
    """
    # Arrange
    paragraph = _agents_paragraph("**The ledger.**")

    # Act & assert
    assert "schema 5, `tokens_source`" in paragraph
    for field in ("`tokens_weighted`", "`tokens_raw`", "`rebuilds`", "`by_role`"):
        assert field in paragraph


# ---------------------------------------------------------------------------
# The reviewer and remediator models (#57)
# ---------------------------------------------------------------------------


def test_iterate_skill_should_offer_the_models_at_the_gate():
    """Test the up-front gate offers both models and states the remediator's limit.

    Given:
        The iterate skill's up-front gate step.
    When:
        It is read.
    Then:
        It should offer `reviewer` and `remediator` with the Agent tool's
        models and `inherit`, defaulting to the caps; have the agent state
        its own model; say `remediator` is recorded, not enforced, since
        remediation runs inline; and ask whether to proceed when it names
        another model.
    """
    # Arrange
    step = _section(_text(), "### 2. Implement, with the up-front gate")
    item = _line(step, "- the **models**")

    # Act & assert
    assert "`reviewer` and `remediator`, each `opus`, `sonnet`, `haiku`, `fable` or `inherit`" in item
    assert "(default: `models` in `Iterate caps`)" in item
    assert "State your own model" in item
    assert "recorded, not enforced" in item
    assert "will not take effect" in item


def test_iterate_skill_should_pass_the_models_and_its_own_model_to_the_gate():
    """Test the gate call records the models and the agent's own model.

    Given:
        The iterate skill's up-front gate step.
    When:
        Its gate call is read.
    Then:
        It should pass `models` with both keys and `model`, described as the
        agent's own model that rounds record when no transcript names it.
    """
    # Arrange
    step = _section(_text(), "### 2. Implement, with the up-front gate")

    # Act & assert
    assert 'models={"reviewer": …, "remediator": …}, model=…)' in step
    assert "`model` your own model, which the rounds record when no transcript names it" in step


def test_iterate_skill_should_ask_after_the_gate_only_when_its_note_contradicts_the_plan():
    """Test the gate's remediator note is answered by the plan unless it names another model.

    Given:
        The iterate skill's up-front gate step.
    When:
        The text after its gate call is read.
    Then:
        It should ask the user only when the gate's Note: names another
        session model than the plan stated, recording a change through the
        gate's models argument.
    """
    # Arrange
    step = _section(_text(), "### 2. Implement, with the up-front gate")

    # Act
    after = step.split("before writing any code", 1)[1]

    # Assert
    assert "If the gate's `Note:` names another session model than the plan stated, ask the user" in after
    assert "`sdlc_iterate_gate(<N>, models=…)`" in after


def test_iterate_skill_should_end_the_run_when_the_user_declines_after_the_gate():
    """Test a no to the post-gate model question ends the run as ended-by-user.

    Given:
        The iterate skill's up-front gate step.
    When:
        The text after its gate call is read.
    Then:
        A no to the question the gate's Note: raises should send the agent
        to step 9 with condition ended-by-user.
    """
    # Arrange
    step = _section(_text(), "### 2. Implement, with the up-front gate")

    # Act
    after = step.split("before writing any code", 1)[1]

    # Assert
    assert 'on a no, go to step 9 and finish with `condition="ended-by-user"`' in after


def test_iterate_skill_should_ask_at_a_resume_only_when_the_session_model_changed():
    """Test a resume's remediator note is answered against the resumed state's session model.

    Given:
        The iterate skill's start-or-resume step.
    When:
        It is read.
    Then:
        It should ask the user about the gate's remediator note only when
        the session model it names differs from the one the resume's Models:
        line showed.
    """
    # Act
    step = _section(_text(), "### 1. Start or resume")

    # Assert
    assert "If its `Note:` says the remediator will not take effect, ask the user only when" in step
    assert "differs from the `session model` the resume's `Models:` line showed" in step


def test_iterate_skill_should_record_a_models_change_at_a_resume():
    """Test a resume records a model change through the gate.

    Given:
        The iterate skill's start-or-resume step and its directives.
    When:
        They are read.
    Then:
        The resume should name `models=` among the changes recorded with
        sdlc_iterate_gate, and the caps directive should name `models` as the
        gate's default.
    """
    # Arrange
    text = _text()
    step = _section(text, "### 1. Start or resume")
    caps = _line(text, "- `Iterate caps: {…}`")

    # Act & assert
    assert "or the models (`models=`), record it with `sdlc_iterate_gate`" in step
    assert "`models` the gate's default models (step 2)" in caps


def test_iterate_skill_should_report_each_rounds_models_in_the_summary():
    """Test the summary reads each round's models from the ledger.

    Given:
        The iterate skill's summary step.
    When:
        Its ledger bullet is read.
    Then:
        It should name each round's `models` and any note that a reviewer
        ran on another model.
    """
    # Arrange
    bullet = _line(_section(_text(), "### 10. Summary"), "- gives the attribution as `{{per_round}}`")

    # Act & assert
    assert "each round's `models`, with any note that a reviewer ran on another model" in bullet


def test_agents_md_should_describe_the_models_cap():
    """Test AGENTS.md's Caps describe the models setting and its limits.

    Given:
        AGENTS.md's `models` caps bullet and its merge semantics.
    When:
        They are read.
    Then:
        They should name the model choices, the refusal of unknown values,
        the Reviewer model directive and Composition record, that the
        remediator is recorded, not enforced, that a resume keeps the gate's
        models, and that models merge one level down.
    """
    # Arrange
    bullet = _agents_paragraph("- `models` —")
    merge = _agents_paragraph("- **`iterate`:** key by key")

    # Act & assert
    assert "`opus`, `sonnet`, `haiku` or `fable`, or `inherit`" in bullet
    assert "an unknown key or model name is refused" in bullet
    assert "append a `Reviewer model: <m>` directive" in bullet
    assert "`pr_state.parse_composition_models`" in bullet
    assert "`remediator` is **recorded, not enforced**" in bullet
    assert "a resume keeps them unless the user changes them" in bullet
    assert "`iterate.models`" in merge
    assert "one level down" in merge


def test_agents_md_should_describe_the_ledgers_models_and_the_comparison():
    """Test AGENTS.md's ledger sections describe the per-round models and compare_models.

    Given:
        AGENTS.md's **The ledger**, **Models per round** and **Comparing
        models** paragraphs.
    When:
        They are read.
    Then:
        The ledger should name schema 6's round `models` and the top-level
        `model_settings`; the round paragraph where each model comes from and
        the transcript check; the comparison its metrics and `unrecorded`.
    """
    # Arrange
    ledger = _agents_paragraph("**The ledger.**")
    per_round = _agents_paragraph("**Models per round.**")
    comparing = _agents_paragraph("**Comparing models.**")

    # Act & assert
    assert "schema 6: `reviewers` by role, `consolidator` and `remediator`" in ledger
    assert "(`model_settings`:" in ledger
    assert "`iterate.round_models`" in per_round
    assert "Composition line" in per_round
    assert "`message.model`" in per_round
    assert "`ledger.compare_models(ledgers)`" in comparing
    for metric in ("`latent`", "`strategy-right`", "`strategy-wrong`", "`execution-poor`", "tokens per round"):
        assert metric in comparing, metric
    assert "`unrecorded`" in comparing


# ---------------------------------------------------------------------------
# The residue lint and the rendered summary
# ---------------------------------------------------------------------------


def test_iterate_skill_should_strip_only_residue_hits_and_leave_the_rest_for_finish():
    """Test step 9.1 strips the lint's residue hits once and leaves a legitimate hit to escalate.

    Given:
        The finalize pass's first step.
    When:
        It is read.
    Then:
        It should call sdlc_iterate_lint(<N>), strip only the hits that are
        loop residue, leave a legitimate hit for `finish`, lint once more,
        and not require `no hits`.
    """
    # Arrange
    step = _line(_section(_text(), "### 9. Finalize pass"), "1. **Strip residue**")

    # Act & assert
    assert "`sdlc_iterate_lint(<N>)`" in step
    assert "loop residue" in step and "legitimate" in step and "`finish`" in step
    assert "Lint once more" in step
    assert "until it answers `no hits`" not in step


def test_iterate_skill_should_reword_a_message_hit_with_a_non_interactive_amend_commit():
    """Test step 9.1 rewords a message hit with an amend! commit that needs no editor.

    Given:
        The finalize pass's first step.
    When:
        It is read.
    Then:
        It should name the `git commit --allow-empty -m "amend! …"` form and
        not the editor-opening `--fixup=amend:` form.
    """
    # Arrange
    step = _line(_section(_text(), "### 9. Finalize pass"), "1. **Strip residue**")

    # Act
    form = 'git commit --allow-empty -m "amend! <its subject>" -m "<the reworded message, trailers kept>"'

    # Assert
    assert form in step
    assert "--fixup=amend" not in _text()


def test_iterate_skill_should_lint_after_the_regroup_and_before_the_push():
    """Test step 9 lints the regrouped messages before anything is pushed.

    Given:
        The finalize pass's autosquash and push steps.
    When:
        They are read.
    Then:
        Step 9.2 should call sdlc_iterate_lint(<N>) after sdlc_commit's
        regroup and before the finalize event, and 9.4 push only when it
        answered no hits, sending a legitimate hit to finish unpushed.
    """
    # Arrange
    section = _section(_text(), "### 9. Finalize pass")
    autosquash = _line(section, "2. **The deferred autosquash.**")
    push = _line(section, "4. **Push**")

    # Act
    lint = autosquash.index("`sdlc_iterate_lint(<N>)`")

    # Assert
    assert autosquash.index("`sdlc_commit(iterate=True)`") < lint < autosquash.index('event="finalize"')
    assert "only when 9.2's lint answered `no hits`" in push
    assert "skip the push and `sdlc_pr` and go to `finish`" in push


def test_iterate_skill_should_escalate_a_clean_finish_refused_for_residue():
    """Test the finish names the residue refusal and its resume step, and lets another ending through.

    Given:
        The finalize pass's closing paragraph.
    When:
        It is read.
    Then:
        It should say a clean finish is refused while the lint finds residue,
        escalating with reason residue and resume_step finalize, and that
        another condition's Residue: block goes in the summary.
    """
    # Arrange
    finish = _line(_section(_text(), "### 9. Finalize pass"), "Then call `sdlc_iterate_record(<N>, event=\"finish\"")

    # Act & assert
    assert "A `clean` finish is refused" in finish and 'resume_step="finalize"' in finish
    assert "reason `residue`" in finish
    assert "`Residue:`" in finish


def test_iterate_skill_should_say_how_a_residue_escalation_is_settled():
    """Test step 10 names the residue reason and the user's exits from it.

    Given:
        The summary step's condition and escalation bullets.
    When:
        They are read.
    Then:
        `residue` should be among the reasons, and the escalation bullet
        should let the user strip the hits or end the run ended-by-user,
        and forbid the agent stripping a legitimate hit to reach clean.
    """
    # Arrange
    summary = _section(_text(), "### 10. Summary")

    # Act
    escalation = _line(summary, "- on an escalation")

    # Assert
    assert "`residue`" in _line(summary, "- **names the condition")
    assert "on `residue`, lists the hits" in escalation
    assert 'condition="ended-by-user"' in escalation
    assert "never strips a legitimate hit to reach `clean`" in escalation


def test_iterate_skill_should_print_the_finish_residue_block_outside_the_prose():
    """Test step 10 prints a non-clean finish's Residue block verbatim, outside the prose.

    Given:
        The summary step.
    When:
        Its bullets are read.
    Then:
        One should print the finish reply's Residue block after the rendered
        summary, outside prose.
    """
    # Arrange
    summary = _section(_text(), "### 10. Summary")

    # Act
    bullet = _line(summary, "- on an ending other than `clean`")

    # Assert
    assert "`Residue` block verbatim after the rendered summary" in bullet
    assert "outside `prose`" in bullet


def test_iterate_skill_should_lint_and_render_the_never_hand_offs_description():
    """Test step 10's `never` hand-off carries the body lint and the rendered counts.

    Given:
        The summary step's hand-off bullet.
    When:
        It is read.
    Then:
        It should name sdlc_iterate_lint with body= and sdlc_iterate_summary
        for the description sdlc_pr writes after the loop.
    """
    # Arrange
    handoff = _line(_section(_text(), "### 10. Summary"), "- names the PR and the head")

    # Act
    after = handoff[handoff.index("`sdlc_pr <N>`") :]

    # Assert
    assert "`sdlc_iterate_lint(<N>, body=…)`" in after
    assert "`sdlc_iterate_summary(<N>, prose=…)`" in after and "no `{{condition}}`" in after


def test_iterate_skill_should_list_the_auto_accepted_decisions_in_the_never_hand_offs_description():
    """Test step 10's `never` hand-off has a hands-off run's description list its decisions.

    Given:
        The summary step's hand-off bullet.
    When:
        The text after the hand-off's `sdlc_pr <N>` is read.
    Then:
        It should name `{{auto_accepted}}` for a hands-off run's description.
    """
    # Arrange
    handoff = _line(_section(_text(), "### 10. Summary"), "- names the PR and the head")

    # Act
    after = handoff[handoff.index("`sdlc_pr <N>`") :]

    # Assert
    assert "on a hands-off run its decisions as `{{auto_accepted}}`" in after


def test_iterate_skill_should_print_the_summarys_counts_from_the_renderer():
    """Test step 10's counts are rendered by sdlc_iterate_summary, never typed, and no round is named by number.

    Given:
        The summary step.
    When:
        It is read.
    Then:
        It should print sdlc_iterate_summary(<N>, prose=…) with each count a
        {{token}}, name no round by number, and give the condition's detail
        and the per-round attribution as {{detail}} and {{per_round}}.
    """
    # Arrange
    summary = _section(_text(), "### 10. Summary")

    # Act & assert
    assert "`sdlc_iterate_summary(<N>, prose=…)`" in summary and "`{{token}}`" in summary
    assert "naming no round by number" in summary
    assert "with its detail, `{{detail}}`" in _line(summary, "- **names the condition")
    assert _line(summary, "- gives the attribution as `{{per_round}}`")


def test_iterate_skill_should_list_every_summary_token_in_step_10():
    """Test step 10 lists exactly the tokens the renderer knows.

    Given:
        The summary step's opening paragraph, and ledger.SUMMARY_TOKENS.
    When:
        The backticked {{token}} run is read.
    Then:
        It should be the tokens of ledger.SUMMARY_TOKENS, in order.
    """
    # Arrange
    opening = _line(_section(_text(), "### 10. Summary"), "End every run")

    # Act
    listed = re.search(r"`\{\{token\}\}` — ((?:`\{\{\w+\}\}`, )*`\{\{\w+\}\}`) —", opening).group(1)

    # Assert
    assert re.findall(r"\{\{(\w+)\}\}", listed) == list(ledger.SUMMARY_TOKENS)


def test_iterate_skill_should_stop_without_escalating_when_the_summary_cannot_be_rendered():
    """Test step 10 ends a run whose summary cannot be rendered without another escalation.

    Given:
        The summary step's opening paragraph.
    When:
        It is read.
    Then:
        On `Summary not rendered:` or a second `invalid-prose` it should
        record no escalation, print the reply or the default rendering,
        state no count, and stop, and the Escalation section should list
        that as an exception to its general rule.
    """
    # Arrange
    opening = _line(_section(_text(), "### 10. Summary"), "End every run")

    rules = _line(_section(_text(), "## Escalation"), "An escalation ends the run")

    # Act
    rule = opening[opening.index("If it answers `Summary not rendered:`") :]
    exceptions = rules[rules.index("Except:") :]

    # Assert
    assert "a second time, record no escalation" in rule
    assert "`prose` omitted" in rule and "state no count, and stop" in rule
    assert "at step 10, `Summary not rendered:` or a second `invalid-prose` is not an escalation" in exceptions


def test_iterate_skill_should_list_the_lints_success_and_the_prose_refusal():
    """Test the escalation rules read the lint's replies as success and retry an invalid-prose refusal.

    Given:
        The Escalation section's opening paragraph.
    When:
        Its success shapes and argument codes are read.
    Then:
        `no hits`, the lint's `<n> hit(s):` listing and the summary's prose
        should be success shapes, a legitimate hit left for `finish` rather
        than never escalated, and `invalid-prose` an argument code.
    """
    # Arrange
    rules = _line(_section(_text(), "## Escalation"), "An escalation ends the run")
    shapes = rules[rules.index("success shape (") : rules.index(") is an escalation")]
    codes = rules[rules.index("argument codes") : rules.index("; order codes")]

    # Act & assert
    assert "`no hits`" in shapes and "the summary's prose" in shapes
    assert "`<n> hit(s):`" in shapes and "left for `finish`" in shapes
    assert "never escalated" not in shapes
    assert "`invalid-prose`" in codes


def test_pr_skill_should_take_loop_counts_from_the_renderer_and_lint_the_body():
    """Test the PR description types no loop count and is linted before it is written.

    Given:
        pr.md's fenced Iterate mode, and the rest of the skill.
    When:
        They are read.
    Then:
        The fenced span should take counts from sdlc_iterate_summary with
        step 10's tokens and pass the body to sdlc_iterate_lint(<N>, body=…),
        and the rest of the skill mention neither.
    """
    # Arrange
    fenced, rest = _waiver("pr")

    # Act & assert
    assert "`sdlc_iterate_summary(<N>, prose=…)`" in fenced and "step-10 tokens" in fenced
    assert "`sdlc_iterate_lint(<N>, body=…)`" in fenced
    assert "sdlc_iterate_lint" not in rest and "sdlc_iterate_summary" not in rest


def test_pr_skill_should_state_no_condition_before_the_run_ends():
    """Test the PR description renders no `{{condition}}` and never the default prose.

    Given:
        pr.md's fenced Iterate mode.
    When:
        It is read.
    Then:
        It should say the prose states no {{condition}} and is never omitted
        for the default, since the run has not ended, and that after a second
        invalid-prose the description states no loop count.
    """
    # Arrange
    fenced, _ = _waiver("pr")

    # Act & assert
    assert "states no `{{condition}}`" in fenced and "never omitted for the default" in fenced
    assert "After a second `invalid-prose`, the description states no loop count." in fenced


def test_agents_md_should_call_the_lint_in_the_finalize_pass():
    """Test AGENTS.md's Finalize pass names the lint and closes on the rejected-result sentence.

    Given:
        AGENTS.md's Finalize pass paragraph and the summary counts paragraph.
    When:
        They are read.
    Then:
        The Finalize pass should call sdlc_iterate_lint(<N>) and carry the
        rules-failed sentence, which falls before the next paragraph's
        heading and which the summary counts paragraph no longer carries.
    """
    # Arrange
    text = AGENTS.read_text()
    finalize = _line(text, "**Finalize pass.**")

    # Act
    start = text.index("**Finalize pass.**")

    # Assert
    assert "`sdlc_iterate_lint(<N>)`" in finalize and "the rules failed" in finalize
    assert start < text.index("the rules failed", start) < text.index("**The residue lint.**")
    assert "the rules failed" not in _line(text, "**The summary's counts.**")


def test_agents_md_should_describe_the_residue_lint():
    """Test AGENTS.md states the lint's hit kinds, exemptions, tool forms and finish rule.

    Given:
        AGENTS.md's residue lint paragraphs, up to the summary counts.
    When:
        They are read.
    Then:
        It should name every phrase, the exempt trailers, the excluded
        artifact directories, the functions holding the message and base
        rules, the tool's base and body arguments, the amend! reword form,
        the residue-only strip, the clean-only refusal's reason and resume
        step, the user's ended-by-user exit, and the Residue block printed
        outside the prose.
    """
    # Arrange
    text = AGENTS.read_text()
    lint = text[text.index("**The residue lint.**") : text.index("**The summary's counts.**")]

    # Act & assert
    for phrase in iterate.RESIDUE_PHRASES:
        assert f"`{phrase}`" in lint, phrase
    for trailer in iterate.RESIDUE_TRAILERS:
        assert f"`{trailer}`" in lint, trailer
    assert "`.sdlc/reviews`" in lint and "`.sdlc/iterate`" in lint
    assert "`iterate.residue`" in lint and "`iterate.resolve_base`" in lint
    assert "`base=`" in lint and "`body=…`" in lint
    assert 'git commit --allow-empty -m "amend! <its subject>"' in lint
    assert "legitimate content" in lint
    assert '`condition="clean"` is refused' in lint and 'resume_step="finalize"' in lint
    assert "reason `residue`" in lint and '`condition="ended-by-user"`' in lint
    assert "outside `prose`" in lint


def test_agents_md_should_describe_the_rendered_summary_counts():
    """Test AGENTS.md names every summary token, the count words, the refusal and the default prose.

    Given:
        AGENTS.md's summary counts paragraph, and the ledger's token list.
    When:
        It is read.
    Then:
        It should name every token, every count word, the invalid-prose
        refusal and the default prose, say the rendering is
        byte-identical, and lint the never hand-off's description.
    """
    # Arrange
    counts = _line(AGENTS.read_text(), "**The summary's counts.**")

    # Act & assert
    for token in ledger.SUMMARY_TOKENS:
        assert f"`{{{{{token}}}}}`" in counts, token
    for word in ledger.COUNT_WORDS:
        assert f"`{word}`" in counts or f"`{word.removesuffix('s')}`" in counts, word
    assert "as `invalid-prose`" in counts
    assert "`ledger.DEFAULT_SUMMARY_PROSE`" in counts
    assert "same bytes" in counts and "`sdlc_iterate_summary(<N>, prose=…)`" in counts
    assert "`sdlc_iterate_lint(<N>, body=…)`" in counts and "hand-off" in counts


@pytest.mark.parametrize("tool", ["sdlc_iterate_lint", "sdlc_iterate_summary"])
def test_readme_should_list_the_lint_and_the_summary(tool):
    """Test the README's tool table and tool count include the new loop tools.

    Given:
        The README.
    When:
        It is read.
    Then:
        Its tool table should carry the tool and its tool list name it.
    """
    # Arrange
    text = README.read_text()

    # Act & assert
    assert re.search(rf"^\| `{tool}` \|", text, re.MULTILINE)
    assert f"`{tool}`" in _tool_list_line(text)


# ---------------------------------------------------------------------------
# The findings overview
# ---------------------------------------------------------------------------


def test_summary_step_should_link_the_overview():
    """Test the iterate summary renders the overview and links it.

    Given:
        Step 10 of the iterate skill.
    When:
        Its overview bullet is read.
    Then:
        It should call `sdlc_review_overview`, give each `Overview:` path,
        and note an `Overview not rendered:` reply without escalating.
    """
    # Arrange
    summary = _section(_text(), "### 10. Summary")

    # Act
    line = _line(summary, "- links the overview:")

    # Assert
    assert "`sdlc_review_overview(pr_number=<PR>, review=<review #>)`" in line
    assert "`Overview:`" in line
    assert "`Overview not rendered:`" in line and "not escalated" in line


def test_summary_step_should_print_the_overview_note_and_rounds_lines_outside_prose():
    """Test the overview's `Note:` and `Rounds:` lines are printed outside the summary's prose.

    Given:
        Step 10's overview bullet.
    When:
        It is read.
    Then:
        It should print the `Overlay:` and `Note:` lines, the `Rounds:`
        header and every `- ` line under it verbatim, outside `prose`.
    """
    # Arrange
    summary = _section(_text(), "### 10. Summary")

    # Act
    line = _line(summary, "- links the overview:")

    # Assert
    assert "`Overlay:`" in line and "`Note:`" in line and "`Rounds:`" in line
    assert "every `- ` line" in line
    assert "verbatim" in line and "outside `prose`" in line


def test_review_step_should_allow_rendering_the_overview_after_each_verdict():
    """Test step 6 lets the agent render the overview after a round's verdict.

    Given:
        Step 6 of the iterate skill, whose verdict list later rounds act on.
    When:
        It is read.
    Then:
        It should say the agent MAY call `sdlc_review_overview` after a
        verdict and give its `Overview:` path, noting an `Overview not
        rendered:` reply without escalating.
    """
    # Arrange
    step = _section(_text(), "### 6. Round 1: review and freeze")

    # Act
    line = _line(step, "After a verdict")

    # Assert
    assert "MAY" in line and "`sdlc_review_overview(pr_number=<PR>, review=<review #>)`" in line
    assert "`Overview:`" in line
    assert "`Overview not rendered:`" in line and "never escalated" in line


def test_readme_should_list_the_overview_tool():
    """Test the README's tool table and tool count include the overview.

    Given:
        The README.
    When:
        It is read.
    Then:
        Its tool table should carry `sdlc_review_overview` and its tool
        list name it.
    """
    # Arrange
    text = README.read_text()

    # Act & assert
    assert re.search(r"^\| `sdlc_review_overview` \|", text, re.MULTILINE)
    assert "`sdlc_review_overview`" in _tool_list_line(text)


def test_agents_should_state_the_listing_budget_the_server_test_enforces():
    """Test AGENTS.md states the `tools/list` cap the server test enforces.

    Given:
        AGENTS.md and the listing budget the server test asserts against.
    When:
        The **Tool listing and refusals** paragraph's figure is read.
    Then:
        It should equal the budget.
    """
    # Arrange
    paragraph = _line(AGENTS.read_text(), "The listing is part of every session's context")

    # Act
    stated = re.search(r"whole `tools/list` at most ([\d,]+) characters", paragraph)

    # Assert
    assert int(stated.group(1).replace(",", "")) == LISTING_BUDGET


def test_agents_should_list_the_overview_tool():
    """Test AGENTS.md's tool table lists the overview tool.

    Given:
        AGENTS.md.
    When:
        Its tool table is read.
    Then:
        It should carry a `sdlc_review_overview` row.
    """
    # Arrange
    text = AGENTS.read_text()

    # Act & assert
    assert re.search(r"^\| `sdlc_review_overview` \|", text, re.MULTILINE)


def test_agents_should_describe_the_current_ledger_schema():
    """Test AGENTS.md's ledger paragraph names the current schema, its fields and outcomes.

    Given:
        AGENTS.md.
    When:
        Its ledger paragraph is read.
    Then:
        It should name `ledger.SCHEMA_VERSION`, every field the overview draws
        and every round outcome.
    """
    # Arrange
    text = AGENTS.read_text()

    # Act
    paragraph = _line(text, "**The ledger.**")

    # Assert
    assert f"schema {ledger.SCHEMA_VERSION}" in paragraph
    for field in ("`title`", "`reference`", "`residue_of`", "`outcomes`", "`rejected_this_round`", "`tokens_spent`", "`composition`"):
        assert field in paragraph, field
    for outcome in ledger.ROUND_OUTCOMES:
        assert f"`{outcome}`" in paragraph, outcome


def test_agents_should_describe_the_findings_overview():
    """Test AGENTS.md's overview paragraph states the derived chain, the unfinished round and the sanitizing.

    Given:
        AGENTS.md.
    When:
        Its findings-overview paragraph is read.
    Then:
        It should state the chain derived from the documents, the unfinished
        round, the sanitizing, and that the causal graph draws no remediating
        column.
    """
    # Arrange
    text = AGENTS.read_text()

    # Act
    paragraph = _line(text, "**The findings overview.**")

    # Assert
    assert "`overview.derive`" in paragraph and "`--verify` chain renders too" in paragraph
    assert "unfinished round" in paragraph
    assert "`overview.sanitize`" in paragraph and "`~`" in paragraph
    sentence = next(part for part in paragraph.split(". ") if "remediating column appears on" in part)
    assert "the causal graph shows only recorded rounds" in sentence


# ---------------------------------------------------------------------------
# Hands-off mode and per-run overrides
# ---------------------------------------------------------------------------


def _hands_off() -> str:
    return _section(_text(), "## Hands-off mode")


@pytest.mark.parametrize("kind", sorted(iterate.AUTO_ACCEPT_DECISIONS))
def test_iterate_skill_should_name_each_auto_accept_kind_and_its_decisions(kind):
    """Test the Hands-off section names every kind the record tool accepts.

    Given:
        An auto-accept kind and the iterate skill's Hands-off mode section.
    When:
        The section is read.
    Then:
        It should name the kind and each decision the kind allows.
    """
    # Arrange
    section = _hands_off()

    # Act & assert
    assert f"`{kind}`" in section
    for decision in iterate.AUTO_ACCEPT_DECISIONS[kind]:
        assert f"`{decision}`" in section, decision


def test_iterate_skill_should_record_each_hands_off_decision_before_acting():
    """Test each hands-off decision is recorded through the record tool.

    Given:
        The iterate skill's Hands-off mode section.
    When:
        It is read.
    Then:
        It should name the auto-accept record call with its rationale, the
        `Hands-off: on` state line and the unrecorded-churn escalation.
    """
    # Arrange
    section = _hands_off()

    # Act & assert
    for token in ("sdlc_iterate_record(", 'event="auto-accept"', "rationale=", "`Hands-off: on`", "`auto-accept-unrecorded`"):
        assert token in section, token


@pytest.mark.parametrize("stop", HANDS_OFF_STOPS)
def test_iterate_skill_should_keep_the_frozen_judge_and_each_cap_escalating_under_hands_off_mode(stop):
    """Test hands-off mode never resolves the frozen judge or a cap.

    Given:
        A stop condition and the Hands-off section's frozen-judge paragraph.
    When:
        The paragraph is read.
    Then:
        It should name the stop and say it still escalates.
    """
    # Arrange
    section = _hands_off()

    # Act
    paragraph = next(p for p in section.split("\n\n") if "frozen judge" in p)

    # Assert
    assert stop in paragraph
    assert "still escalate" in paragraph


def test_iterate_skill_should_hold_a_clean_finish_until_a_later_round_reviews_a_code_changing_decision():
    """Test a code-changing decision must be reviewed before a clean finish.

    Given:
        The Hands-off section's paragraph naming the `Auto-accepted:` line.
    When:
        It is read.
    Then:
        It should require a later round before a `clean` finish.
    """
    # Arrange
    section = _hands_off()

    # Act
    paragraph = next(p for p in section.split("\n\n") if "`Auto-accepted:`" in p)

    # Assert
    assert "later round" in paragraph
    assert "`clean`" in paragraph


def test_iterate_skill_should_take_overrides_and_auto_accept_at_the_gate():
    """Test the arguments and the gate step carry overrides and hands-off mode.

    Given:
        The iterate skill's Arguments section and its step 2.
    When:
        Both are read.
    Then:
        Arguments should name the overrides and auto-accept directives, and
        step 2 should pass `overrides=` and `auto_accept=True` on an explicit yes.
    """
    # Arrange
    text = _text()

    # Act
    arguments = _section(text, "## Arguments")
    step = _section(text, "### 2. Implement, with the up-front gate")

    # Assert
    assert "`Iterate overrides:`" in arguments
    assert "`Auto-accept: requested`" in arguments
    for token in ("overrides={…}", "auto_accept=True", "explicit"):
        assert token in step, token


def test_iterate_skill_should_list_the_auto_accepted_decisions_in_the_summary():
    """Test the summary renders a hands-off run's decisions.

    Given:
        The iterate skill's step 10.
    When:
        It is read.
    Then:
        It should name the `{{auto_accepted}}` token.
    """
    # Arrange
    section = _section(_text(), "### 10. Summary")

    # Act & assert
    assert "{{auto_accepted}}" in section


def test_iterate_skill_should_not_resolve_an_escalate_or_stop_reply_under_hands_off_mode():
    """Test hands-off mode leaves a tool-recorded escalation alone.

    Given:
        The Escalation section's hands-off line.
    When:
        It is read.
    Then:
        It should exempt `ESCALATE` and `stop:` replies from resolution.
    """
    # Arrange
    section = _section(_text(), "## Escalation")

    # Act
    line = _line(section, "Under **Hands-off mode**")

    # Assert
    assert "`ESCALATE`" in line
    assert "`stop:`" in line


def test_iterate_skill_should_accept_auto_accept_as_a_success_shape():
    """Test an AUTO-ACCEPT reply is not mistaken for an escalation.

    Given:
        The Escalation section's list of success shapes.
    When:
        It is read.
    Then:
        It should list `AUTO-ACCEPT (<kind>)`.
    """
    # Arrange
    section = _section(_text(), "## Escalation")

    # Act & assert
    assert "`AUTO-ACCEPT (<kind>)`" in section


def test_review_skill_should_name_the_auto_accepted_directive():
    """Test the review skill tells its reviewers to check auto-accepted decisions.

    Given:
        The review skill.
    When:
        It is read.
    Then:
        It should name the `Auto-accepted:` directive.
    """
    # Arrange
    text = (SKILLS / "review.md").read_text()

    # Act & assert
    assert "`Auto-accepted:`" in text
