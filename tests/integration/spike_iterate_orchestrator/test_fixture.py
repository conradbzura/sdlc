"""Tests for spikes.iterate_orchestrator.fixture over real git repositories.

The fixture is what both hosting arms of the cost comparison ran against, so
these tests pin that it builds the same repository every time, that each
scripted remediation commits with its trailer, and that the gate records the
run's state inside the fixture.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

from spike_iterate_orchestrator.helpers import git_env
from spikes.iterate_orchestrator import fixture

pytestmark = pytest.mark.integration


def _git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True).stdout


@pytest.fixture
def root(tmp_path, mocker):
    """A freshly built fixture repository."""
    git_env(mocker)
    path = tmp_path / "fixture"
    fixture.build(path)
    return path


def _load(path):
    spec = importlib.util.spec_from_file_location("inventory_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.Inventory


def test_build_should_commit_the_planted_source_and_the_role_config(tmp_path, mocker):
    """Test the built repository.

    Given:
        An empty path.
    When:
        build is called.
    Then:
        It should create a clean repository on `main` with one commit
        holding inventory.py, a config mapping every file to
        general-purpose, and an ignore rule for the reviews directory.
    """
    # Arrange
    git_env(mocker)
    root = tmp_path / "fixture"

    # Act
    fixture.build(root)

    # Assert
    assert _git(root, "branch", "--show-current").strip() == "main"
    assert _git(root, "log", "--format=%s").splitlines() == ["feat: Add the inventory"]
    assert _git(root, "status", "--porcelain") == ""
    assert (root / "inventory.py").read_text() == fixture.INVENTORY
    assert json.loads((root / ".sdlc" / "config.json").read_text()) == {"guide-map": {"role": {"**/*": ["general-purpose"]}}}
    assert (root / ".gitignore").read_text() == ".sdlc/reviews/\n"


def test_build_should_refuse_an_existing_path(root):
    """Test build never writes over a fixture.

    Given:
        A built fixture.
    When:
        build is called on the same path.
    Then:
        It should raise FileExistsError.
    """
    # Act & assert
    with pytest.raises(FileExistsError):
        fixture.build(root)


def test_seed_should_write_the_round_1_document_where_paths_mode_puts_it(root):
    """Test the seeded document's location is the one a paths-mode review of inventory.py uses.

    Given:
        A built fixture.
    When:
        seed is called.
    Then:
        It should write the seeded document at
        `.sdlc/reviews/inventory/review-1/round-1.md`, ignored by git.
    """
    # Act
    path = fixture.seed(root)

    # Assert
    assert path == root / ".sdlc" / "reviews" / "inventory" / "review-1" / "round-1.md"
    assert path.read_text() == fixture.SEEDED
    assert _git(root, "status", "--porcelain") == ""


def test_main_should_commit_a_patch_with_its_remediates_trailer(root):
    """Test the command line's patch commits the scripted remediation.

    Given:
        A built fixture.
    When:
        main is called with `patch <dir> 1 --remediates B1,B2`.
    Then:
        It should fix the slice and commit with a `Remediates: B1, B2`
        trailer.
    """
    # Act
    fixture.main(["patch", str(root), "1", "--remediates", "B1,B2"])

    # Assert
    assert "return names[start : start + size]\n" in (root / "inventory.py").read_text()
    message = _git(root, "log", "-1", "--format=%B")
    assert message.startswith("fix: Apply scripted remediation 1\n")
    assert "Remediates: B1, B2" in message


def test_patch_should_exit_when_its_text_is_missing(root):
    """Test a patch applied twice fails rather than committing nothing.

    Given:
        Patch 1 already applied.
    When:
        patch 1 is applied again.
    Then:
        It should exit naming the text it could not find.
    """
    # Arrange
    fixture.patch(root, 1)

    # Act & assert
    with pytest.raises(SystemExit, match="patch 1: .* not found"):
        fixture.patch(root, 1)


def test_patch_should_remediate_the_three_seeded_defects(root):
    """Test the scripted remediations fix what the seeded findings name.

    Given:
        Both patches applied.
    When:
        The patched Inventory is exercised.
    Then:
        A page should hold `size` names, an empty inventory's average
        should be 0.0, and two default inventories should share nothing.
    """
    # Arrange
    fixture.patch(root, 1)
    fixture.patch(root, 2)
    inventory = _load(root / "inventory.py")

    # Act
    full = inventory()
    for n in range(5):
        full.add(f"item{n}", 1)
    other = inventory()

    # Assert
    assert full.page(0, size=2) == ["item0", "item1"]
    assert other.average() == 0.0
    assert other.items == {}


def test_inventory_should_carry_the_seeded_defects_before_any_patch(root):
    """Test the planted defects are real before remediation.

    Given:
        The unpatched inventory.
    When:
        It is exercised as the seeded findings describe.
    Then:
        A page should hold `size + 1` names, an empty average should raise
        ZeroDivisionError, and default inventories should share one dict.
    """
    # Arrange
    inventory = _load(root / "inventory.py")
    full = inventory()
    for n in range(5):
        full.add(f"item{n}", 1)

    # Act & assert
    assert len(full.page(0, size=2)) == 3
    assert inventory().items is full.items
    with pytest.raises(ZeroDivisionError):
        inventory({}).average()


def test_gate_should_record_issue_1s_gate_inside_the_fixture(root):
    """Test the main thread's gate, recorded in the fixture.

    Given:
        A built fixture, and a working directory outside it.
    When:
        gate is called.
    Then:
        It should record the gate for issue #1 under the fixture's
        `.sdlc/iterate`, with inventory.py approved and a 2h clock, and
        leave the caller's working directory unchanged.
    """
    # Arrange
    before = Path.cwd()

    # Act
    reply = fixture.gate(root)

    # Assert
    assert reply.startswith("Gate recorded at")
    state = json.loads((root / ".sdlc" / "iterate" / "issue-#1" / "state.json").read_text())
    assert state["approved_files"] == ["inventory.py"]
    assert state["budget"]["wall-clock"] == "2h"
    assert Path.cwd() == before


@pytest.mark.parametrize(
    "argv",
    [
        ["patch", "{root}", "1", "--remediates"],
        ["patch", "{root}", "1", "--remediates", ""],
        ["patch", "{root}", "1", "--remediates", "B1,"],
        ["patch"],
        ["patch", "{root}", "9"],
        [],
    ],
    ids=["remediates-without-value", "remediates-empty", "remediates-blank-item", "no-root", "unknown-patch", "no-command"],
)
def test_main_should_exit_with_a_usage_error_on_malformed_arguments(root, argv, capsys):
    """Test a malformed command line is a usage error, not a silent or crashing run.

    Given:
        `--remediates` with no value, an empty value or a blank id,
        `patch` with no directory, a patch number that does not exist, or
        no command.
    When:
        main is called.
    Then:
        It should exit with code 2 and commit nothing.
    """
    # Arrange
    before = _git(root, "rev-parse", "HEAD")

    # Act & assert
    with pytest.raises(SystemExit) as exited:
        fixture.main([arg.format(root=root) for arg in argv])
    assert exited.value.code == 2
    assert "usage:" in capsys.readouterr().err
    assert _git(root, "rev-parse", "HEAD") == before
