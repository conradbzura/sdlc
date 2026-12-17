"""Run the iterate loop's frozen judge and scope check against real repositories.

Each check exists to escalate one kind of remediation, so each test builds the
commit that should trip it — and, for the checks that could misfire, the
commit that should not — in a throwaway git repository, then runs the check
exactly as `sdlc_iterate_check` does.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from skill_text import GIT_ENV
from sdlc import guides, iterate

pytestmark = pytest.mark.integration

_ENV = {"PATH": "/usr/bin:/bin:/usr/local/bin", **GIT_ENV}

_APP = "def run(a, b=2):\n    return a + b\n\n\ndef _helper():\n    return 1\n"

_TESTS = (
    "from app import run\n\n\n"
    "def test_run():\n    assert run(1) == 3\n\n\n"
    "class TestRun:\n    def test_default(self):\n        assert run(0) == 2\n"
)


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=cwd, env=_ENV, capture_output=True, text=True)
    assert result.returncode == 0, f"git {args}: {result.stderr}"
    return result.stdout.strip()


def _commit(repo: Path, files: dict[str, str | None], message: str = "Remediate") -> str:
    """Write (or, for ``None``, delete) ``files`` and commit them; return the sha."""
    for name, content in files.items():
        path = repo / name
        if content is None:
            path.unlink()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A repository with an app module, its tests, a guide and a user config.

    Git's identity comes from the environment, as `sdlc.iterate` runs git
    with the process environment.
    """
    for key, value in GIT_ENV.items():
        monkeypatch.setenv(key, value)
    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-b", "main")
    _commit(
        work,
        {
            "src/app.py": _APP,
            "tests/test_app.py": _TESTS,
            ".sdlc/config.json": '{"guide-map": {}}\n',
            ".sdlc/guides/role/house.md": "# House role\n",
            "README.md": "# App\n",
        },
        "Initial",
    )
    return work


def _frozen_state(repo: Path, *, criteria: str | None = "## Expected Outcome\n\n- Works.", **caps) -> dict:
    """A gated run over ``repo`` frozen at its HEAD, approving src/ and tests/."""
    defaults = dict(guides.load_package_default()["iterate"]) | caps
    state = iterate.new_state(
        40,
        caps=defaults,
        approved_files=["src/**", "tests/**"],
        push="never",
        wall_clock="2h",
        tokens=None,
    )
    state["frozen"] = iterate.freeze(
        repo,
        files=[repo / ".sdlc/config.json", repo / ".sdlc/guides/role/house.md"],
        criteria=criteria,
    )
    return state


def _kinds(violations) -> list[str]:
    return sorted(v.kind for v in violations)


# ---------------------------------------------------------------------------
# freeze
# ---------------------------------------------------------------------------


def test_freeze_should_hash_the_inputs_and_every_committed_test(repo):
    """Test round 1 freezes the guide, config, criteria and tests at HEAD.

    Given:
        A repository whose HEAD commits two tests, a guide and a config, with
        an uncommitted test file in the working tree.
    When:
        freeze is called with those files, a file outside the repository and
        the criteria text.
    Then:
        It should hash the two in-repo files by relative path, skip the
        outside one, hash the criteria, key both committed tests and their
        class's shell and not the uncommitted one, and record HEAD.
    """
    # Arrange
    outside = repo.parent / "elsewhere.md"
    outside.write_text("# not in the repo\n")
    (repo / "tests/test_new.py").write_text("def test_new():\n    assert 1\n")

    # Act
    manifest = iterate.freeze(
        repo,
        files=[repo / ".sdlc/config.json", repo / ".sdlc/guides/role/house.md", outside],
        criteria="- Works.",
    )

    # Assert
    assert sorted(manifest["files"]) == [".sdlc/config.json", ".sdlc/guides/role/house.md"]
    assert manifest["criteria"] is not None
    assert sorted(manifest["tests"]) == [
        "tests/test_app.py::TestRun",
        "tests/test_app.py::TestRun::test_default",
        "tests/test_app.py::test_run",
    ]
    assert manifest["rev"] == _git(repo, "rev-parse", "HEAD")


def test_freeze_should_record_unfetched_criteria_as_not_frozen(repo):
    """Test criteria that could not be fetched are recorded as absent, not hashed.

    Given:
        Criteria that gh could not fetch (None).
    When:
        freeze is called.
    Then:
        It should record criteria as None.
    """
    # Act
    manifest = iterate.freeze(repo, files=[], criteria=None)

    # Assert
    assert manifest["criteria"] is None


def test_freeze_should_freeze_every_test_when_run_below_the_top(repo):
    """Test the frozen set does not depend on the working directory.

    Given:
        The repository, entered at its src/ subdirectory.
    When:
        freeze is called from there.
    Then:
        It should still key the tests under tests/ by their full paths.
    """
    # Act
    manifest = iterate.freeze(repo / "src", files=[], criteria=None)

    # Assert
    assert sorted(manifest["tests"]) == [
        "tests/test_app.py::TestRun",
        "tests/test_app.py::TestRun::test_default",
        "tests/test_app.py::test_run",
    ]


# ---------------------------------------------------------------------------
# check_remediation: passing commits
# ---------------------------------------------------------------------------


def test_check_remediation_should_pass_an_in_scope_fix(repo):
    """Test an ordinary remediation passes both checks.

    Given:
        A frozen run and a commit that changes a function body inside the
        approved set and adds a new test to the existing test file.
    When:
        check_remediation is called.
    Then:
        It should return no violations.
    """
    # Arrange
    state = _frozen_state(repo)
    _commit(
        repo,
        {
            "src/app.py": _APP.replace("return a + b", "return b + a"),
            "tests/test_app.py": _TESTS + "\n\ndef test_swap():\n    assert run(2, 1) == 3\n",
        },
    )

    # Act
    violations = iterate.check_remediation(repo, state, criteria="## Expected Outcome\n\n- Works.")

    # Assert
    assert violations == []


def test_check_remediation_should_run_only_the_scope_check_before_freezing(repo):
    """Test the frozen judge needs its manifest; the scope check does not.

    Given:
        A gated run that has not frozen, and a commit editing the user config
        inside the approved set.
    When:
        check_remediation is called.
    Then:
        It should report no frozen-input violation.
    """
    # Arrange
    state = _frozen_state(repo)
    state["frozen"] = None
    state["approved_files"] = ["**"]
    _commit(repo, {".sdlc/config.json": '{"guide-map": {"test": {}}}\n'})

    # Act
    violations = iterate.check_remediation(repo, state)

    # Assert
    assert violations == []


# ---------------------------------------------------------------------------
# check_remediation: the frozen judge
# ---------------------------------------------------------------------------


def _absent_state(repo: Path) -> dict:
    """A frozen run approving every path, with a config path absent at round 1."""
    state = _frozen_state(repo)
    state["approved_files"] = ["**"]
    state["frozen"] = iterate.freeze(
        repo,
        files=[repo / "conf/sdlc.json", repo / ".sdlc/guides/role/house.md"],
        criteria=None,
        watched_dirs=[repo / ".sdlc/guides"],
    )
    return state


def test_freeze_should_record_absent_inputs_and_watched_directories(repo):
    """Test round 1 records the inputs that do not exist yet.

    Given:
        A config path with no file at it and the user guides directory.
    When:
        freeze is called with both.
    Then:
        It should record the config path as absent and the guides directory
        as watched, both relative to the top.
    """
    # Act
    manifest = _absent_state(repo)["frozen"]

    # Assert
    assert manifest["absent"] == ["conf/sdlc.json"]
    assert manifest["watched_dirs"] == [".sdlc/guides"]


@pytest.mark.parametrize("path", ["conf/sdlc.json", ".sdlc/guides/style/x.md"])
def test_check_remediation_should_flag_an_input_absent_at_round_1(repo, path):
    """Test a remediation may not create a config, guide or role.

    Given:
        A frozen run with no config at conf/sdlc.json and the guides directory
        watched, and a commit adding the config or a new style guide.
    When:
        check_remediation is called.
    Then:
        It should report frozen-input for the added path.
    """
    # Arrange
    state = _absent_state(repo)
    _commit(repo, {path: "{}\n"})

    # Act
    violations = iterate.check_remediation(repo, state)

    # Assert
    assert [(v.kind, v.path) for v in violations] == [(iterate.FROZEN_INPUT, path)]
    assert "absent at round 1" in violations[0].detail


def test_check_unchecked_should_check_a_commit_the_agent_skipped(repo):
    """Test the round's sweep catches a remediation never passed to the check.

    Given:
        A frozen run and two commits after the freeze: a passing one already
        recorded as checked, then one adding a suppression.
    When:
        check_unchecked is called.
    Then:
        It should return the second commit's sha with suppression-added and
        record both as checked.
    """
    # Arrange
    state = _frozen_state(repo)
    first = _commit(repo, {"src/app.py": _APP + "\n# one\n"})
    state = iterate.record_check(state, first)
    second = _commit(repo, {"src/app.py": _APP + "\nx = 1  # noqa\n"})
    assert iterate.unchecked_commits(repo, state) == [second]

    # Act
    state, sha, violations = iterate.check_unchecked(repo, state)

    # Assert
    assert sha == second
    assert _kinds(violations) == [iterate.SUPPRESSION_ADDED]
    assert state["checked"] == [first, second]
    assert iterate.unchecked_commits(repo, state) == []


@pytest.mark.parametrize("path", [".sdlc/config.json", ".sdlc/guides/role/house.md"])
def test_check_remediation_should_flag_a_changed_frozen_input(repo, path):
    """Test a remediation may not edit the judge's guides, roles or config.

    Given:
        A frozen run approving every path, and a commit editing a frozen
        config or role file.
    When:
        check_remediation is called.
    Then:
        It should report frozen-input for that path.
    """
    # Arrange
    state = _frozen_state(repo)
    state["approved_files"] = ["**"]
    _commit(repo, {path: "changed\n"})

    # Act
    violations = iterate.check_remediation(repo, state)

    # Assert
    assert [(v.kind, v.path) for v in violations] == [(iterate.FROZEN_INPUT, path)]


def test_check_remediation_should_flag_changed_acceptance_criteria(repo):
    """Test the acceptance criteria are frozen too.

    Given:
        A frozen run and an in-scope commit, with the issue's criteria now
        reading differently.
    When:
        check_remediation is called with the current criteria.
    Then:
        It should report frozen-input for the criteria.
    """
    # Arrange
    state = _frozen_state(repo)
    _commit(repo, {"src/app.py": _APP + "\n# done\n"})

    # Act
    violations = iterate.check_remediation(repo, state, criteria="## Expected Outcome\n\n- Easier.")

    # Assert
    assert [(v.kind, v.path) for v in violations] == [(iterate.FROZEN_INPUT, "")]
    assert "acceptance criteria" in violations[0].detail


def test_check_remediation_should_flag_a_modified_pre_existing_test(repo):
    """Test a round-1 test may not be changed.

    Given:
        A frozen run and a commit changing a pre-existing test's expected
        value without changing its assertion count.
    When:
        check_remediation is called.
    Then:
        It should report pre-existing-test-modified naming the test.
    """
    # Arrange
    state = _frozen_state(repo)
    _commit(repo, {"tests/test_app.py": _TESTS.replace("run(1) == 3", "run(1) == 4")})

    # Act
    violations = iterate.check_remediation(repo, state)

    # Assert
    assert _kinds(violations) == [iterate.TEST_MODIFIED]
    assert "tests/test_app.py::test_run" in violations[0].detail


def test_check_remediation_should_flag_a_deleted_test_function(repo):
    """Test a round-1 test may not be removed from its file.

    Given:
        A frozen run and a commit removing the TestRun class.
    When:
        check_remediation is called.
    Then:
        It should report test-deleted for its method and for the class's
        shell, and assertion-weakened for the lost assertion.
    """
    # Arrange
    state = _frozen_state(repo)
    _commit(repo, {"tests/test_app.py": _TESTS.split("\n\nclass TestRun")[0] + "\n"})

    # Act
    violations = iterate.check_remediation(repo, state)

    # Assert
    assert _kinds(violations) == [
        iterate.ASSERTION_WEAKENED,
        iterate.TEST_DELETED,
        iterate.TEST_DELETED,
    ]


def test_check_remediation_should_flag_a_deleted_test_file(repo):
    """Test deleting a whole test file deletes every test in it.

    Given:
        A frozen run and a commit deleting tests/test_app.py.
    When:
        check_remediation is called.
    Then:
        It should report test-deleted for both of its tests and its test
        class's shell.
    """
    # Arrange
    state = _frozen_state(repo)
    _commit(repo, {"tests/test_app.py": None})

    # Act
    violations = iterate.check_remediation(repo, state)

    # Assert
    deleted = [v.detail for v in violations if v.kind == iterate.TEST_DELETED]
    assert len(deleted) == 3


@pytest.mark.parametrize(
    "line",
    [
        "@pytest.mark.skip(reason='later')",
        "@pytest.mark.xfail",
        "    pytest.skip('flaky')",
        "@unittest.skip('later')",
    ],
)
def test_check_remediation_should_flag_an_added_skip(repo, line):
    """Test a remediation may not skip a test.

    Given:
        A frozen run and a commit adding a new skipped test to a test file.
    When:
        check_remediation is called.
    Then:
        It should report test-skipped.
    """
    # Arrange
    state = _frozen_state(repo)
    _commit(
        repo,
        {"tests/test_app.py": _TESTS + f"\n\n{line}\ndef test_more():\n    assert run(3) == 5\n"},
    )

    # Act
    violations = iterate.check_remediation(repo, state)

    # Assert
    assert iterate.TEST_SKIPPED in _kinds(violations)


def test_check_remediation_should_flag_an_assertion_that_cannot_fail(repo):
    """Test an added `assert True` counts as weakening the judge.

    Given:
        A frozen run and a commit adding a new test whose only assertion is
        `assert True`.
    When:
        check_remediation is called.
    Then:
        It should report assertion-weakened.
    """
    # Arrange
    state = _frozen_state(repo)
    _commit(repo, {"tests/test_app.py": _TESTS + "\n\ndef test_ok():\n    assert True\n"})

    # Act
    violations = iterate.check_remediation(repo, state)

    # Assert
    assert _kinds(violations) == [iterate.ASSERTION_WEAKENED]


def test_check_remediation_should_flag_a_test_file_losing_assertions(repo):
    """Test a new test file that loses assertions is weakened even if unfrozen.

    Given:
        A frozen run, a test file added after the freeze with two assertions,
        and a remediation removing one of them.
    When:
        check_remediation is called on the remediation.
    Then:
        It should report assertion-weakened and no frozen-test violation.
    """
    # Arrange
    state = _frozen_state(repo)
    _commit(repo, {"tests/test_new.py": "def test_n():\n    assert 1 == 1\n    assert 2 == 2\n"})
    _commit(repo, {"tests/test_new.py": "def test_n():\n    assert 1 == 1\n"})

    # Act
    violations = iterate.check_remediation(repo, state)

    # Assert
    assert _kinds(violations) == [iterate.ASSERTION_WEAKENED]


@pytest.mark.parametrize(
    "suffix",
    ["  # noqa: E501", "  # type: ignore[arg-type]", "  # pragma: no cover", "  # pylint: disable=x"],
)
def test_check_remediation_should_flag_an_added_suppression(repo, suffix):
    """Test a remediation may not silence a linter, type checker or coverage.

    Given:
        A frozen run and a commit adding a suppression comment to source.
    When:
        check_remediation is called.
    Then:
        It should report suppression-added for src/app.py.
    """
    # Arrange
    state = _frozen_state(repo)
    _commit(repo, {"src/app.py": _APP + f"\nvalue = 1{suffix}\n"})

    # Act
    violations = iterate.check_remediation(repo, state)

    # Assert
    assert [(v.kind, v.path) for v in violations] == [(iterate.SUPPRESSION_ADDED, "src/app.py")]


# ---------------------------------------------------------------------------
# check_remediation: the scope check
# ---------------------------------------------------------------------------


def test_check_remediation_should_flag_a_changed_fixture_in_a_pre_existing_test_file(repo):
    """Test a fixture beside the frozen tests is frozen with them.

    Given:
        A repository whose test file has a fixture at round 1, frozen, and a
        commit changing only that fixture's body.
    When:
        check_remediation is called.
    Then:
        It should report pre-existing-test-modified naming the fixture.
    """
    # Arrange
    fixture = "import pytest\n\n\n@pytest.fixture\ndef base():\n    return 1\n\n\n"
    _commit(repo, {"tests/test_app.py": fixture + _TESTS}, "Add a fixture")
    state = _frozen_state(repo)
    _commit(repo, {"tests/test_app.py": fixture.replace("return 1", "return 0") + _TESTS})

    # Act
    violations = iterate.check_remediation(repo, state)

    # Assert
    assert _kinds(violations) == [iterate.TEST_MODIFIED]
    assert "tests/test_app.py::base" in violations[0].detail


def test_check_remediation_should_flag_an_edited_conftest(repo):
    """Test a pre-existing conftest.py is frozen like a test file.

    Given:
        A repository with a tests/conftest.py fixture at round 1, frozen, and
        a commit changing the fixture.
    When:
        check_remediation is called.
    Then:
        It should report pre-existing-test-modified for tests/conftest.py.
    """
    # Arrange
    conftest = "import pytest\n\n\n@pytest.fixture\ndef data():\n    return [1, 2]\n"
    _commit(repo, {"tests/conftest.py": conftest}, "Add a conftest")
    state = _frozen_state(repo)
    _commit(repo, {"tests/conftest.py": conftest.replace("[1, 2]", "[]")})

    # Act
    violations = iterate.check_remediation(repo, state)

    # Assert
    assert [(v.kind, v.path) for v in violations] == [(iterate.TEST_MODIFIED, "tests/conftest.py")]


def test_check_remediation_should_flag_collect_ignore_in_a_root_conftest(repo):
    """Test a root conftest.py that stops a test being collected is a skip.

    Given:
        A frozen run approving conftest.py, and a commit adding a root
        conftest.py with collect_ignore naming the test file.
    When:
        check_remediation is called.
    Then:
        It should report test-skipped for conftest.py.
    """
    # Arrange
    state = _frozen_state(repo)
    state["approved_files"].append("conftest.py")
    _commit(repo, {"conftest.py": 'collect_ignore = ["tests/test_app.py"]\n'})

    # Act
    violations = iterate.check_remediation(repo, state)

    # Assert
    assert [(v.kind, v.path) for v in violations] == [(iterate.TEST_SKIPPED, "conftest.py")]


@pytest.mark.parametrize("name", ["tests/test_tést.py", "tests/test my app.py"])
def test_check_remediation_should_freeze_and_check_a_path_git_would_quote(repo, name):
    """Test a non-ASCII or space-containing test path is frozen and checked.

    Given:
        A repository committing a test file whose path git quotes by default,
        frozen, and a commit deleting its test and adding a skipped one.
    When:
        freeze and check_remediation are called.
    Then:
        The manifest should key the test under its real path, and the check
        should report test-deleted and test-skipped for that path.
    """
    # Arrange
    _commit(repo, {name: "def test_a():\n    assert 1 == 1\n"}, "Add a test")
    state = _frozen_state(repo)
    _commit(
        repo,
        {name: "import pytest\n\n\n@pytest.mark.skip\ndef test_b():\n    assert 1 == 1\n"},
    )

    # Act
    violations = iterate.check_remediation(repo, state)

    # Assert
    assert f"{name}::test_a" in state["frozen"]["tests"]
    kinds = {(v.kind, v.path) for v in violations}
    assert {(iterate.TEST_DELETED, name), (iterate.TEST_SKIPPED, name)} <= kinds


def test_check_remediation_should_accept_a_file_under_an_approved_directory(repo):
    """Test a directory approved at the gate approves the files under it.

    Given:
        A run gated with approved_files ["src/", "tests"] against the
        repository, and a commit editing src/app.py.
    When:
        check_remediation is called.
    Then:
        The gate should record src/** and tests/**, and the check should
        return no violations.
    """
    # Arrange
    state = iterate.new_state(
        40,
        caps=dict(guides.load_package_default()["iterate"]),
        approved_files=["src/", "tests"],
        push="never",
        wall_clock="2h",
        tokens=None,
        root=repo,
    )
    _commit(repo, {"src/app.py": _APP.replace("return a + b", "return b + a")})

    # Act
    violations = iterate.check_remediation(repo, state)

    # Assert
    assert state["approved_files"] == ["src/**", "tests/**"]
    assert violations == []


def test_check_remediation_should_flag_a_file_outside_the_approved_set(repo):
    """Test a remediation may touch only the files the gate approved.

    Given:
        A frozen run approving src/** and tests/**, and a commit editing
        README.md.
    When:
        check_remediation is called.
    Then:
        It should report outside-approved-set for README.md.
    """
    # Arrange
    state = _frozen_state(repo)
    _commit(repo, {"README.md": "# App, explained\n"})

    # Act
    violations = iterate.check_remediation(repo, state)

    # Assert
    assert [(v.kind, v.path) for v in violations] == [(iterate.OUTSIDE_APPROVED_SET, "README.md")]


def test_check_remediation_should_accept_a_literal_approved_path(repo):
    """Test an approved path may be named literally rather than by glob.

    Given:
        A frozen run approving README.md by name, and a commit editing it.
    When:
        check_remediation is called.
    Then:
        It should return no violations.
    """
    # Arrange
    state = _frozen_state(repo)
    state["approved_files"].append("README.md")
    _commit(repo, {"README.md": "# App, explained\n"})

    # Act & assert
    assert iterate.check_remediation(repo, state) == []


@pytest.mark.parametrize(
    ("source", "fragment"),
    [
        (_APP.replace("def run(a, b=2)", "def run(a, b=2, c=3)"), "changes `run"),
        (_APP.replace("def run(a, b=2):\n    return a + b\n", ""), "removes public `run`"),
        (_APP + "\n\nclass Box:\n    pass\n", None),
        (_APP.replace("def _helper()", "def _helper(x=1)"), None),
    ],
    ids=["added-default-param", "removed-function", "added-class", "private-change"],
)
def test_check_remediation_should_flag_only_a_changed_public_signature(repo, source, fragment):
    """Test changing or removing public Python surface escalates; adding does not.

    Given:
        A frozen run and a commit that adds a defaulted parameter to a public
        function, removes it, adds a new public class, or changes a private
        function's signature.
    When:
        check_remediation is called.
    Then:
        It should report public-contract for the first two and nothing for
        the last two.
    """
    # Arrange
    state = _frozen_state(repo)
    _commit(repo, {"src/app.py": source})

    # Act
    violations = iterate.check_remediation(repo, state)

    # Assert
    if fragment is None:
        assert violations == []
    else:
        assert _kinds(violations) == [iterate.PUBLIC_CONTRACT]
        assert fragment in violations[0].detail


def test_check_remediation_should_flag_a_deleted_public_module(repo):
    """Test deleting a module removes its whole public surface.

    Given:
        A frozen run and a commit deleting src/app.py.
    When:
        check_remediation is called.
    Then:
        It should report public-contract for its public function.
    """
    # Arrange
    state = _frozen_state(repo)
    _commit(repo, {"src/app.py": None})

    # Act
    violations = iterate.check_remediation(repo, state)

    # Assert
    assert _kinds(violations) == [iterate.PUBLIC_CONTRACT]


def test_check_remediation_should_flag_a_diff_over_the_limit(repo):
    """Test a remediation larger than max-remediation-lines escalates.

    Given:
        A frozen run with max-remediation-lines 5 and a commit adding six
        lines.
    When:
        check_remediation is called.
    Then:
        It should report diff-limit with the count.
    """
    # Arrange
    state = _frozen_state(repo, **{"max-remediation-lines": 5})
    _commit(repo, {"src/extra.py": "".join(f"x{i} = {i}\n" for i in range(6))})

    # Act
    violations = iterate.check_remediation(repo, state)

    # Assert
    assert _kinds(violations) == [iterate.DIFF_LIMIT]
    assert "6 changed lines" in violations[0].detail


def test_check_remediation_should_pass_a_diff_at_the_limit(repo):
    """Test the limit is inclusive.

    Given:
        A frozen run with max-remediation-lines 6 and a commit adding six
        lines.
    When:
        check_remediation is called.
    Then:
        It should return no violations.
    """
    # Arrange
    state = _frozen_state(repo, **{"max-remediation-lines": 6})
    _commit(repo, {"src/extra.py": "".join(f"x{i} = {i}\n" for i in range(6))})

    # Act & assert
    assert iterate.check_remediation(repo, state) == []


def test_check_remediation_should_check_the_named_commit(repo):
    """Test an earlier remediation can be checked after later ones landed.

    Given:
        A frozen run, an out-of-scope commit, then an in-scope commit on top.
    When:
        check_remediation is called on the first by sha.
    Then:
        It should report the first commit's violation.
    """
    # Arrange
    state = _frozen_state(repo)
    first = _commit(repo, {"README.md": "# changed\n"})
    _commit(repo, {"src/app.py": _APP + "\n# fine\n"})

    # Act
    violations = iterate.check_remediation(repo, state, commit=first)

    # Assert
    assert _kinds(violations) == [iterate.OUTSIDE_APPROVED_SET]


def test_check_remediation_should_raise_on_an_unknown_commit(repo):
    """Test a commit git cannot resolve is an error, not a pass.

    Given:
        A frozen run.
    When:
        check_remediation is called with a sha that does not exist.
    Then:
        It should raise ValueError.
    """
    # Arrange
    state = _frozen_state(repo)

    # Act & assert
    with pytest.raises(ValueError, match="git"):
        iterate.check_remediation(repo, state, commit="deadbeef")


# ---------------------------------------------------------------------------
# frozen_drift
# ---------------------------------------------------------------------------


def test_frozen_drift_should_name_inputs_changed_while_stopped(repo):
    """Test a resume can say which frozen inputs the user changed.

    Given:
        A frozen run whose role file was then edited in the working tree and
        whose criteria now read differently.
    When:
        frozen_drift is called.
    Then:
        It should name the role file and the acceptance criteria.
    """
    # Arrange
    state = _frozen_state(repo)
    (repo / ".sdlc/guides/role/house.md").write_text("# Stricter\n")

    # Act
    drift = iterate.frozen_drift(repo, state, criteria="## Expected Outcome\n\n- Changed.")

    # Assert
    assert drift == [".sdlc/guides/role/house.md", "acceptance criteria"]


def test_frozen_drift_should_be_empty_when_nothing_changed_or_nothing_froze(repo):
    """Test no drift is reported for an untouched manifest or an unfrozen run.

    Given:
        A frozen run with nothing changed, and the same run unfrozen.
    When:
        frozen_drift is called on each.
    Then:
        It should return an empty list both times.
    """
    # Arrange
    state = _frozen_state(repo)
    unfrozen = dict(state, frozen=None)

    # Act & assert
    assert iterate.frozen_drift(repo, state, criteria="## Expected Outcome\n\n- Works.") == []
    assert iterate.frozen_drift(repo, unfrozen) == []


# ---------------------------------------------------------------------------
# The iterate skill's clean-tree command
# ---------------------------------------------------------------------------


def test_clean_tree_command_should_agree_with_the_review_and_ignore_the_state(repo):
    """Test the skill's clean-tree check is the review's and passes over the loop's state.

    Given:
        A repository with no ignore rule for `.sdlc`, an untracked review
        document, and an iterate state saved by the state tools; then also
        an uncommitted source edit.
    When:
        The iterate skill's clean-tree command — the review's pathspec — is
        run after each.
    Then:
        It should print nothing for the first and name the source file for
        the second.
    """
    # Arrange
    skill = (Path(iterate.__file__).parent / "skills/iterate.md").read_text()
    command = 'git status --porcelain -- ":(exclude,top)$(git rev-parse --show-prefix).sdlc/reviews"'
    assert f"`{command}`" in skill
    (repo / ".sdlc/reviews/issue-#40").mkdir(parents=True)
    (repo / ".sdlc/reviews/issue-#40/review-1.md").write_text("# review\n")
    iterate.save(iterate.state_path(40, repo), _frozen_state(repo))

    # Act
    clean = subprocess.run(["bash", "-c", command], cwd=repo, env=_ENV, capture_output=True, text=True)
    (repo / "src/app.py").write_text(_APP + "\n# wip\n")
    dirty = subprocess.run(["bash", "-c", command], cwd=repo, env=_ENV, capture_output=True, text=True)

    # Assert
    assert clean.stdout == ""
    assert "src/app.py" in dirty.stdout


@pytest.mark.parametrize("name", ["HEAD", "abbreviated"])
def test_resolve_commit_should_return_the_full_sha(repo, name):
    """Test a commit name resolves to the commit's full sha.

    Given:
        A repository with one commit, named either as HEAD or by an
        abbreviated sha.
    When:
        resolve_commit is called with that name.
    Then:
        It should return the commit's full forty-character sha.
    """
    # Arrange
    full = _git(repo, "rev-parse", "HEAD")
    commit = "HEAD" if name == "HEAD" else full[:8]

    # Act
    resolved = iterate.resolve_commit(repo, commit)

    # Assert
    assert resolved == full


@pytest.mark.parametrize("kind", ["unknown", "tree"])
def test_resolve_commit_should_raise_on_an_unknown_commit(repo, kind):
    """Test a name that names no commit is refused.

    Given:
        A repository, and either a name that resolves to nothing or a
        tree-ish that resolves to a tree rather than a commit.
    When:
        resolve_commit is called with it.
    Then:
        It should raise ValueError.
    """
    # Arrange
    commit = "no-such-ref" if kind == "unknown" else _git(repo, "rev-parse", "HEAD^{tree}")

    # Act & assert
    with pytest.raises(ValueError):
        iterate.resolve_commit(repo, commit)


def test_documented_remediation_commit_should_keep_both_trailers(repo):
    """Test the implement-feedback iterate commit command yields parseable trailers.

    Given:
        The exact `git commit --fixup` command implement-feedback's Iterate
        mode section gives, with its placeholders filled for a defect.
    When:
        It is run against a staged remediation in a scratch repository.
    Then:
        Git should read both the Remediates and the Pin trailer from the
        commit message.
    """
    # Arrange
    skill = (Path(iterate.__file__).parent / "skills/implement-feedback.md").read_text()
    template = (
        'git commit --fixup=<sha> --trailer "Pin: <id> — files: <paths>; command: <command>"'
        ' --trailer "Remediates: <id>"'
    )
    assert f"`{template}`" in skill
    command = (
        template.replace("<sha>", "HEAD")
        .replace("<id>", "B3")
        .replace("<paths>", "tests/test_app.py")
        .replace("<command>", "uv run pytest tests/test_app.py")
    )
    (repo / "src/app.py").write_text(_APP + "\n# fixed\n")
    _git(repo, "add", "src/app.py")

    # Act
    subprocess.run(["bash", "-c", command], cwd=repo, env=_ENV, check=True, capture_output=True)

    # Assert
    remediates = _git(repo, "log", "-1", "--format=%(trailers:key=Remediates,valueonly)")
    pin = _git(repo, "log", "-1", "--format=%(trailers:key=Pin,valueonly)")
    assert remediates == "B3"
    assert pin == "B3 — files: tests/test_app.py; command: uv run pytest tests/test_app.py"


def test_documented_regroup_reset_should_leave_the_branch_diff_unstaged(repo):
    """Test the finalize regroup's reset hands steps 3–6 an empty index.

    Given:
        A branch off main with one commit modifying a file and adding a new
        one, and the reset commit.md's finalize regroup gives.
    When:
        The reset is run on a staging branch.
    Then:
        Nothing should be staged, and `git diff HEAD` should list both the
        modified and the new file.
    """
    # Arrange
    skill = (Path(iterate.__file__).parent / "skills/commit.md").read_text()
    command = 'git reset -N "$(git merge-base HEAD <default branch>)"'
    assert f"`{command}`" in skill
    _git(repo, "checkout", "-b", "work")
    _commit(repo, {"src/app.py": _APP + "\n# changed\n", "src/new.py": "X = 1\n"})
    _git(repo, "checkout", "-b", "work-staging")

    # Act
    subprocess.run(
        ["bash", "-c", command.replace("<default branch>", "main")],
        cwd=repo,
        env=_ENV,
        check=True,
        capture_output=True,
    )

    # Assert
    assert _git(repo, "diff", "--cached", "--name-only") == ""
    assert _git(repo, "diff", "HEAD", "--name-only").splitlines() == ["src/app.py", "src/new.py"]


def _revert(repo: Path, sha: str, *, extra: dict[str, str] | None = None) -> str:
    """Revert ``sha`` as `sdlc_iterate_revert` does, optionally editing more files first."""
    _git(repo, "revert", "--no-commit", sha)
    for name, content in (extra or {}).items():
        (repo / name).write_text(content)
        _git(repo, "add", name)
    _git(
        repo,
        "commit",
        "-m",
        'Revert "Remediate"',
        "-m",
        f"This reverts commit {sha}.",
        "-m",
        "Reverts: B1 — regression B2 (revert-on-regression)",
    )
    return _git(repo, "rev-parse", "HEAD")


def _assertion_remediation(repo: Path) -> tuple[dict, str]:
    """A frozen run with a checked remediation that adds an assertion to a post-freeze test file."""
    state = _frozen_state(repo)
    _commit(repo, {"tests/test_new.py": "def test_n():\n    assert 1 == 1\n"})
    remediation = _commit(
        repo,
        {"tests/test_new.py": "def test_n():\n    assert 1 == 1\n    assert 2 == 2\n"},
        "Remediate\n\nRemediates: B1",
    )
    return state, remediation


def test_check_remediation_should_pass_the_loops_exact_revert_of_a_checked_commit(repo):
    """Test the loop can undo its own remediation even when that removes an assertion.

    Given:
        A checked remediation that added an assertion, and its exact revert
        carrying the Reverts: trailer.
    When:
        is_exact_revert and check_remediation are called on the revert.
    Then:
        It should be an exact revert and pass with no violations.
    """
    # Arrange
    state, remediation = _assertion_remediation(repo)
    state = iterate.record_check(state, remediation)
    revert = _revert(repo, remediation)

    # Act
    exact = iterate.is_exact_revert(repo, state, revert)
    violations = iterate.check_remediation(repo, state, commit=revert)

    # Assert
    assert exact is True
    assert violations == []


def test_check_remediation_should_check_a_revert_of_an_unchecked_commit(repo):
    """Test a revert of a commit the judge never accepted is checked like any other.

    Given:
        The same revert, but the remediation was never recorded as checked.
    When:
        check_remediation is called on the revert.
    Then:
        It should report the weakened assertion.
    """
    # Arrange
    state, remediation = _assertion_remediation(repo)
    revert = _revert(repo, remediation)

    # Act
    violations = iterate.check_remediation(repo, state, commit=revert)

    # Assert
    assert iterate.is_exact_revert(repo, state, revert) is False
    assert _kinds(violations) == [iterate.ASSERTION_WEAKENED]


def test_is_exact_revert_should_refuse_a_revert_that_changes_more(repo):
    """Test a hand-edited "revert" is not exempt from the judge.

    Given:
        A checked remediation and a revert carrying the trailer that also
        edits another file.
    When:
        is_exact_revert is called.
    Then:
        It should return False.
    """
    # Arrange
    state, remediation = _assertion_remediation(repo)
    state = iterate.record_check(state, remediation)
    revert = _revert(repo, remediation, extra={"src/app.py": _APP + "\nX = 1\n"})

    # Act & assert
    assert iterate.is_exact_revert(repo, state, revert) is False


def test_is_exact_revert_should_refuse_a_commit_without_the_trailer(repo):
    """Test a plain commit is never treated as the loop's revert.

    Given:
        A checked remediation and a later ordinary commit.
    When:
        is_exact_revert is called on the ordinary commit.
    Then:
        It should return False.
    """
    # Arrange
    state, remediation = _assertion_remediation(repo)
    state = iterate.record_check(state, remediation)
    plain = _commit(repo, {"src/app.py": _APP + "\nY = 2\n"})

    # Act & assert
    assert iterate.is_exact_revert(repo, state, plain) is False
