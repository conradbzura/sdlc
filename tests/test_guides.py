"""Tests for sdlc.guides — config loading, merging, discovery, and resolution."""

import json
import os
import re
import tempfile
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from sdlc.guides import (
    ITERATE_GATE_PARAMETERS,
    ITERATE_KEYS,
    ITERATE_MODEL_KEYS,
    ITERATE_OVERRIDE_KEYS,
    MODEL_CHOICES,
    discover_guides,
    files_for_role,
    globs_for_role,
    list_roles,
    load_config,
    load_package_default,
    load_state,
    load_user_config,
    merge_configs,
    parse_duration,
    read_guide,
    resolve_guides,
    user_config_path,
    user_guides_dir,
    validate_overrides,
)


def test_load_package_default_should_return_shipped_config():
    """Test the shipped src/sdlc/config.json is loaded with expected structure.

    Given:
        The package ships src/sdlc/config.json with a default guide-map.
    When:
        load_package_default() is called with no arguments.
    Then:
        It should return a dict with kebab-case 'guide-map' covering test, style, and role.
    """
    # Act
    result = load_package_default()

    # Assert
    assert "guide-map" in result
    assert result["guide-map"]["test"]["**/*.py"] == ["python"]
    assert result["guide-map"]["style"]["**/*.md"] == ["markdown"]
    assert result["guide-map"]["role"]["**/*"] == ["general-purpose"]


def test_load_user_config_should_return_none_when_file_and_env_missing(tmp_path, mocker):
    """Test no user config is found when the conventional file is missing.

    Given:
        No .sdlc/config.json exists under cwd, no SDLC_CONFIG env var.
    When:
        load_user_config(cwd) is called.
    Then:
        It should return None.
    """
    # Arrange
    mocker.patch.dict(os.environ)
    os.environ.pop("SDLC_CONFIG", None)

    # Act
    result = load_user_config(tmp_path)

    # Assert
    assert result is None


def test_load_user_config_should_read_file_when_at_default_path(tmp_path, mocker):
    """Test the conventional .sdlc/config.json path is read with its parent dir.

    Given:
        A valid .sdlc/config.json under cwd.
    When:
        load_user_config(cwd) is called.
    Then:
        It should return the parsed config and the .sdlc/ directory.
    """
    # Arrange
    mocker.patch.dict(os.environ)
    os.environ.pop("SDLC_CONFIG", None)
    sdlc_dir = tmp_path / ".sdlc"
    sdlc_dir.mkdir()
    (sdlc_dir / "config.json").write_text('{"guides-dir": "guides"}')

    # Act
    result = load_user_config(tmp_path)

    # Assert
    assert result is not None
    config, config_dir = result
    assert config == {"guides-dir": "guides"}
    assert config_dir == sdlc_dir


def test_load_user_config_should_honor_env_var_when_set(tmp_path, mocker):
    """Test SDLC_CONFIG env var takes precedence over the conventional path.

    Given:
        SDLC_CONFIG points to a custom file and a conventional .sdlc/config.json
        also exists.
    When:
        load_user_config(cwd) is called.
    Then:
        It should read the env-pointed file and return its parent directory.
    """
    # Arrange
    custom_dir = tmp_path / "custom"
    custom_dir.mkdir()
    custom_path = custom_dir / "sdlc.json"
    custom_path.write_text('{"guides-dir": "elsewhere"}')
    mocker.patch.dict(os.environ, {"SDLC_CONFIG": str(custom_path)})
    sdlc_dir = tmp_path / ".sdlc"
    sdlc_dir.mkdir()
    (sdlc_dir / "config.json").write_text('{"guides-dir": "ignored"}')

    # Act
    result = load_user_config(tmp_path)

    # Assert
    assert result is not None
    config, config_dir = result
    assert config["guides-dir"] == "elsewhere"
    assert config_dir == custom_dir


def test_load_user_config_should_raise_when_env_var_points_to_missing_file(tmp_path, mocker):
    """Test SDLC_CONFIG pointing to a nonexistent file raises ValueError.

    Given:
        SDLC_CONFIG is set to a path that does not exist.
    When:
        load_user_config(cwd) is called.
    Then:
        It should raise ValueError naming SDLC_CONFIG.
    """
    # Arrange
    mocker.patch.dict(os.environ, {"SDLC_CONFIG": str(tmp_path / "no-such-file.json")})

    # Act & assert
    with pytest.raises(ValueError, match="SDLC_CONFIG"):
        load_user_config(tmp_path)


def test_load_user_config_should_raise_when_json_malformed(tmp_path, mocker):
    """Test malformed JSON surfaces a clear error.

    Given:
        A .sdlc/config.json with invalid JSON syntax.
    When:
        load_user_config(cwd) is called.
    Then:
        It should raise ValueError mentioning the file.
    """
    # Arrange
    mocker.patch.dict(os.environ)
    os.environ.pop("SDLC_CONFIG", None)
    sdlc_dir = tmp_path / ".sdlc"
    sdlc_dir.mkdir()
    (sdlc_dir / "config.json").write_text("{ not valid json")

    # Act & assert
    with pytest.raises(ValueError, match="Malformed JSON"):
        load_user_config(tmp_path)


def test_load_user_config_should_raise_when_top_level_key_unknown(tmp_path, mocker):
    """Test unknown top-level keys are rejected.

    Given:
        A .sdlc/config.json with an unrecognized top-level key.
    When:
        load_user_config(cwd) is called.
    Then:
        It should raise ValueError naming the bad key.
    """
    # Arrange
    mocker.patch.dict(os.environ)
    os.environ.pop("SDLC_CONFIG", None)
    sdlc_dir = tmp_path / ".sdlc"
    sdlc_dir.mkdir()
    (sdlc_dir / "config.json").write_text('{"unknown": "value"}')

    # Act & assert
    with pytest.raises(ValueError, match="unknown"):
        load_user_config(tmp_path)


def test_load_user_config_should_hint_kebab_case_when_key_is_camel_case(tmp_path, mocker):
    """Test camelCase key variants are rejected with a helpful kebab-case hint.

    Given:
        A .sdlc/config.json using 'guidesDir' (camelCase).
    When:
        load_user_config(cwd) is called.
    Then:
        It should raise ValueError suggesting 'guides-dir'.
    """
    # Arrange
    mocker.patch.dict(os.environ)
    os.environ.pop("SDLC_CONFIG", None)
    sdlc_dir = tmp_path / ".sdlc"
    sdlc_dir.mkdir()
    (sdlc_dir / "config.json").write_text('{"guidesDir": "guides"}')

    # Act & assert
    with pytest.raises(ValueError, match="guides-dir"):
        load_user_config(tmp_path)


def test_load_user_config_should_hint_kebab_case_when_mixed_unknown_keys(tmp_path, mocker):
    """Test a camelCase hint is surfaced even when accompanied by other unknown keys.

    Given:
        A .sdlc/config.json with both 'guidesDir' (camelCase) and an unrelated
        unknown key 'foobar'.
    When:
        load_user_config(cwd) is called.
    Then:
        It should raise ValueError suggesting 'guides-dir', regardless of set
        iteration order over the unknown keys.
    """
    # Arrange
    mocker.patch.dict(os.environ)
    os.environ.pop("SDLC_CONFIG", None)
    sdlc_dir = tmp_path / ".sdlc"
    sdlc_dir.mkdir()
    (sdlc_dir / "config.json").write_text(
        '{"guidesDir": "guides", "foobar": 1}'
    )

    # Act & assert
    with pytest.raises(ValueError, match="guides-dir"):
        load_user_config(tmp_path)


def test_load_user_config_should_raise_when_guides_dir_not_string(tmp_path, mocker):
    """Test guides-dir must be a string.

    Given:
        A config with 'guides-dir' set to a non-string value.
    When:
        load_user_config(cwd) is called.
    Then:
        It should raise ValueError mentioning 'guides-dir'.
    """
    # Arrange
    mocker.patch.dict(os.environ)
    os.environ.pop("SDLC_CONFIG", None)
    sdlc_dir = tmp_path / ".sdlc"
    sdlc_dir.mkdir()
    (sdlc_dir / "config.json").write_text('{"guides-dir": 42}')

    # Act & assert
    with pytest.raises(ValueError, match="guides-dir"):
        load_user_config(tmp_path)


def test_load_user_config_should_raise_when_guide_map_kind_unknown(tmp_path, mocker):
    """Test guide-map can only contain 'test' or 'style' kinds.

    Given:
        A guide-map with an unknown namespace 'docs'.
    When:
        load_user_config(cwd) is called.
    Then:
        It should raise ValueError naming the bad kind.
    """
    # Arrange
    mocker.patch.dict(os.environ)
    os.environ.pop("SDLC_CONFIG", None)
    sdlc_dir = tmp_path / ".sdlc"
    sdlc_dir.mkdir()
    (sdlc_dir / "config.json").write_text(
        '{"guide-map": {"docs": {"**/*.py": ["python"]}}}'
    )

    # Act & assert
    with pytest.raises(ValueError, match="docs"):
        load_user_config(tmp_path)


def test_load_user_config_should_accept_guide_map_role_kind(tmp_path, mocker):
    """Test guide-map accepts the 'role' kind as a first-class namespace.

    Given:
        A guide-map declaring a 'role' namespace.
    When:
        load_user_config(cwd) is called.
    Then:
        It should return the parsed config with the role namespace intact.
    """
    # Arrange
    mocker.patch.dict(os.environ)
    os.environ.pop("SDLC_CONFIG", None)
    sdlc_dir = tmp_path / ".sdlc"
    sdlc_dir.mkdir()
    (sdlc_dir / "config.json").write_text(
        '{"guide-map": {"role": {"src/**/*.py": ["architect"]}}}'
    )

    # Act
    result = load_user_config(tmp_path)

    # Assert
    assert result is not None
    config, _ = result
    assert config["guide-map"]["role"]["src/**/*.py"] == ["architect"]


def test_load_user_config_should_raise_when_top_level_not_object(tmp_path, mocker):
    """Test valid JSON whose top-level value is not an object is rejected.

    Given:
        A .sdlc/config.json containing a JSON array (valid JSON, wrong shape).
    When:
        load_user_config(cwd) is called.
    Then:
        It should raise ValueError mentioning 'top-level'.
    """
    # Arrange
    mocker.patch.dict(os.environ)
    os.environ.pop("SDLC_CONFIG", None)
    sdlc_dir = tmp_path / ".sdlc"
    sdlc_dir.mkdir()
    (sdlc_dir / "config.json").write_text('["guides-dir", "guides"]')

    # Act & assert
    with pytest.raises(ValueError, match="top-level"):
        load_user_config(tmp_path)


def test_load_user_config_should_raise_when_stems_not_a_list(tmp_path, mocker):
    """Test pattern values must be lists of strings.

    Given:
        A guide-map where a pattern maps to a string instead of a list.
    When:
        load_user_config(cwd) is called.
    Then:
        It should raise ValueError mentioning the offending pattern.
    """
    # Arrange
    mocker.patch.dict(os.environ)
    os.environ.pop("SDLC_CONFIG", None)
    sdlc_dir = tmp_path / ".sdlc"
    sdlc_dir.mkdir()
    (sdlc_dir / "config.json").write_text(
        '{"guide-map": {"test": {"**/*.py": "python"}}}'
    )

    # Act & assert
    with pytest.raises(ValueError, match=r"\*\*/\*\.py"):
        load_user_config(tmp_path)


def test_merge_configs_should_return_default_copy_when_user_is_none():
    """Test None user yields a value equal to the default config.

    Given:
        A default config and no user config.
    When:
        merge_configs(default, None) is called.
    Then:
        It should return a dict equal to the default.
    """
    # Arrange
    default = {"guide-map": {"test": {"**/*.py": ["python"]}}}

    # Act
    result = merge_configs(default, None)

    # Assert
    assert result == default


def test_merge_configs_should_not_mutate_default():
    """Test the merge does not mutate the input default dict.

    Given:
        A default config and a user config that adds a pattern.
    When:
        merge_configs(default, user) is called.
    Then:
        The original default dict is unchanged.
    """
    # Arrange
    default = {"guide-map": {"test": {"**/*.py": ["python"]}}}
    user = {"guide-map": {"test": {"tests/**/*.py": ["pytest"]}}}

    # Act
    merge_configs(default, user)

    # Assert
    assert default == {"guide-map": {"test": {"**/*.py": ["python"]}}}


def test_merge_configs_should_override_guides_dir_when_user_provides_it():
    """Test guides-dir from user replaces the default value.

    Given:
        Default has guides-dir 'a' and user has guides-dir 'b'.
    When:
        merge_configs(default, user) is called.
    Then:
        Result has guides-dir 'b'.
    """
    # Arrange
    default = {"guides-dir": "a"}
    user = {"guides-dir": "b"}

    # Act
    result = merge_configs(default, user)

    # Assert
    assert result["guides-dir"] == "b"


def test_merge_configs_should_add_user_pattern_to_existing_namespace():
    """Test user pattern is added alongside default patterns in same namespace.

    Given:
        Default test namespace has '**/*.py' and user adds 'tests/**/*.py'.
    When:
        merge_configs is called.
    Then:
        Both patterns are present in the merged test namespace.
    """
    # Arrange
    default = {"guide-map": {"test": {"**/*.py": ["python"]}}}
    user = {"guide-map": {"test": {"tests/**/*.py": ["pytest"]}}}

    # Act
    result = merge_configs(default, user)

    # Assert
    assert result["guide-map"]["test"] == {
        "**/*.py": ["python"],
        "tests/**/*.py": ["pytest"],
    }


def test_merge_configs_should_replace_default_when_user_pattern_key_matches():
    """Test same pattern key in user replaces the default value.

    Given:
        Default has '**/*.py' → ['python'] and user has '**/*.py' → ['custom'].
    When:
        merge_configs is called.
    Then:
        Result has '**/*.py' → ['custom'].
    """
    # Arrange
    default = {"guide-map": {"test": {"**/*.py": ["python"]}}}
    user = {"guide-map": {"test": {"**/*.py": ["custom"]}}}

    # Act
    result = merge_configs(default, user)

    # Assert
    assert result["guide-map"]["test"]["**/*.py"] == ["custom"]


def test_merge_configs_should_preserve_default_namespace_when_user_omits_it():
    """Test default namespaces not mentioned in user config are preserved.

    Given:
        Default has both 'test' and 'style' namespaces; user only sets 'test'.
    When:
        merge_configs is called.
    Then:
        The 'style' namespace is preserved from the default.
    """
    # Arrange
    default = {
        "guide-map": {
            "test": {"**/*.py": ["python"]},
            "style": {"**/*.md": ["markdown"]},
        }
    }
    user = {"guide-map": {"test": {"**/*.rs": ["rust"]}}}

    # Act
    result = merge_configs(default, user)

    # Assert
    assert result["guide-map"]["style"] == {"**/*.md": ["markdown"]}


def test_merge_configs_should_disable_pattern_when_user_stems_empty():
    """Test user setting a pattern to [] disables guides for that pattern.

    Given:
        Default has '**/*.py' → ['python'] and user sets '**/*.py' → [].
    When:
        merge_configs is called.
    Then:
        Result has '**/*.py' → [].
    """
    # Arrange
    default = {"guide-map": {"test": {"**/*.py": ["python"]}}}
    user = {"guide-map": {"test": {"**/*.py": []}}}

    # Act
    result = merge_configs(default, user)

    # Assert
    assert result["guide-map"]["test"]["**/*.py"] == []


def test_merge_configs_should_add_namespace_when_user_introduces_it():
    """Test user introducing a namespace absent from default is included.

    Given:
        Default has only 'test' and user adds a 'style' namespace.
    When:
        merge_configs is called.
    Then:
        Result has both namespaces.
    """
    # Arrange
    default = {"guide-map": {"test": {"**/*.py": ["python"]}}}
    user = {"guide-map": {"style": {"**/*.md": ["markdown"]}}}

    # Act
    result = merge_configs(default, user)

    # Assert
    assert result["guide-map"]["style"] == {"**/*.md": ["markdown"]}


def test_discover_guides_should_find_bundled_only_when_no_user_dir(tmp_path):
    """Test bundled guides are discovered when no user dir exists.

    Given:
        A package dir with test-guides/python.md, no user guides dir.
    When:
        discover_guides is called.
    Then:
        Only the bundled guide is discovered.
    """
    # Arrange
    pkg = tmp_path / "pkg"
    (pkg / "test-guides").mkdir(parents=True)
    (pkg / "test-guides" / "python.md").write_text("# Python guide")
    cwd = tmp_path / "proj"
    cwd.mkdir()
    config = {"guide-map": {}}

    # Act
    result = discover_guides(config, pkg, cwd, None)

    # Assert
    assert result[("test", "python")] == pkg / "test-guides" / "python.md"


def test_discover_guides_should_merge_user_guides_at_convention_path(tmp_path):
    """Test user guides at the default .sdlc/guides/ convention path are discovered.

    Given:
        Bundled python guide and user pytest-patterns guide at .sdlc/guides/test/.
    When:
        discover_guides is called with no user_config_dir.
    Then:
        Both bundled and user guides are present.
    """
    # Arrange
    pkg = tmp_path / "pkg"
    (pkg / "test-guides").mkdir(parents=True)
    (pkg / "test-guides" / "python.md").write_text("# Python")
    cwd = tmp_path / "proj"
    (cwd / ".sdlc" / "guides" / "test").mkdir(parents=True)
    (cwd / ".sdlc" / "guides" / "test" / "pytest-patterns.md").write_text("# PP")
    config = {"guide-map": {}}

    # Act
    result = discover_guides(config, pkg, cwd, None)

    # Assert
    assert ("test", "python") in result
    assert ("test", "pytest-patterns") in result


def test_discover_guides_should_prefer_user_when_stems_collide(tmp_path):
    """Test a user guide with the same stem replaces the bundled one.

    Given:
        Bundled and user 'test/python' guides both exist.
    When:
        discover_guides is called.
    Then:
        The discovered path for ('test', 'python') is the user file.
    """
    # Arrange
    pkg = tmp_path / "pkg"
    (pkg / "test-guides").mkdir(parents=True)
    (pkg / "test-guides" / "python.md").write_text("bundled")
    cwd = tmp_path / "proj"
    user_guides = cwd / ".sdlc" / "guides" / "test"
    user_guides.mkdir(parents=True)
    (user_guides / "python.md").write_text("user")
    config = {"guide-map": {}}

    # Act
    result = discover_guides(config, pkg, cwd, None)

    # Assert
    assert result[("test", "python")].read_text() == "user"


def test_discover_guides_should_resolve_guides_dir_relative_to_config_dir(tmp_path):
    """Test guides-dir is resolved relative to user_config_dir, not cwd.

    Given:
        Config provides guides-dir='guides' and is loaded from custom_dir.
    When:
        discover_guides is called with user_config_dir=custom_dir.
    Then:
        Guides at custom_dir/guides/test/ are discovered.
    """
    # Arrange
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    cwd = tmp_path / "proj"
    cwd.mkdir()
    custom = tmp_path / "custom"
    guides_dir = custom / "guides" / "test"
    guides_dir.mkdir(parents=True)
    (guides_dir / "python.md").write_text("custom location")
    config = {"guides-dir": "guides", "guide-map": {}}

    # Act
    result = discover_guides(config, pkg, cwd, custom)

    # Assert
    assert result[("test", "python")].read_text() == "custom location"


def test_discover_guides_should_warn_when_guides_dir_missing(tmp_path, recwarn):
    """Test a missing configured guides-dir surfaces a warning.

    Given:
        Config provides guides-dir pointing to a nonexistent directory.
    When:
        discover_guides is called.
    Then:
        A warning is emitted naming the missing path.
    """
    # Arrange
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    cwd = tmp_path / "proj"
    cwd.mkdir()
    config = {"guides-dir": "nope", "guide-map": {}}

    # Act
    discover_guides(config, pkg, cwd, cwd)

    # Assert
    assert any("nope" in str(w.message) for w in recwarn)


def test_discover_guides_should_find_bundled_role_when_role_guides_present(tmp_path):
    """Test bundled role guides are discovered under role-guides/.

    Given:
        A package dir with role-guides/general-purpose.md and no user dir.
    When:
        discover_guides is called.
    Then:
        The bundled role is discovered as ('role', 'general-purpose').
    """
    # Arrange
    pkg = tmp_path / "pkg"
    (pkg / "role-guides").mkdir(parents=True)
    (pkg / "role-guides" / "general-purpose.md").write_text("# Role")
    cwd = tmp_path / "proj"
    cwd.mkdir()
    config = {"guide-map": {}}

    # Act
    result = discover_guides(config, pkg, cwd, None)

    # Assert
    assert result[("role", "general-purpose")] == (
        pkg / "role-guides" / "general-purpose.md"
    )


def test_discover_guides_should_find_bundled_aie_role_when_role_guides_present(tmp_path):
    """Test the bundled aie role is discovered alongside general-purpose.

    Given:
        A package dir bundling both role-guides/general-purpose.md and
        role-guides/aie.md, and no user dir.
    When:
        discover_guides is called.
    Then:
        Both ('role', 'general-purpose') and ('role', 'aie') are discovered.
    """
    # Arrange
    pkg = tmp_path / "pkg"
    (pkg / "role-guides").mkdir(parents=True)
    (pkg / "role-guides" / "general-purpose.md").write_text("# GP")
    (pkg / "role-guides" / "aie.md").write_text("# AIE")
    cwd = tmp_path / "proj"
    cwd.mkdir()
    config = {"guide-map": {}}

    # Act
    result = discover_guides(config, pkg, cwd, None)

    # Assert
    assert result[("role", "general-purpose")] == (
        pkg / "role-guides" / "general-purpose.md"
    )
    assert result[("role", "aie")] == pkg / "role-guides" / "aie.md"


def test_discover_guides_should_merge_user_role_at_convention_path(tmp_path):
    """Test user role guides at .sdlc/guides/role/ are discovered.

    Given:
        A bundled role and a user role at .sdlc/guides/role/architect.md.
    When:
        discover_guides is called with no user_config_dir.
    Then:
        Both the bundled and user roles are present.
    """
    # Arrange
    pkg = tmp_path / "pkg"
    (pkg / "role-guides").mkdir(parents=True)
    (pkg / "role-guides" / "general-purpose.md").write_text("# GP")
    cwd = tmp_path / "proj"
    (cwd / ".sdlc" / "guides" / "role").mkdir(parents=True)
    (cwd / ".sdlc" / "guides" / "role" / "architect.md").write_text("# Arch")
    config = {"guide-map": {}}

    # Act
    result = discover_guides(config, pkg, cwd, None)

    # Assert
    assert ("role", "general-purpose") in result
    assert ("role", "architect") in result


def test_discover_guides_should_prefer_user_role_when_stems_collide(tmp_path):
    """Test a user role with the same stem replaces the bundled one.

    Given:
        Bundled and user 'role/general-purpose' guides both exist.
    When:
        discover_guides is called.
    Then:
        The discovered path for ('role', 'general-purpose') is the user file.
    """
    # Arrange
    pkg = tmp_path / "pkg"
    (pkg / "role-guides").mkdir(parents=True)
    (pkg / "role-guides" / "general-purpose.md").write_text("bundled")
    cwd = tmp_path / "proj"
    user_roles = cwd / ".sdlc" / "guides" / "role"
    user_roles.mkdir(parents=True)
    (user_roles / "general-purpose.md").write_text("user")
    config = {"guide-map": {}}

    # Act
    result = discover_guides(config, pkg, cwd, None)

    # Assert
    assert result[("role", "general-purpose")].read_text() == "user"


def test_resolve_guides_should_return_stems_when_single_pattern_matches(tmp_path):
    """Test a single matching pattern returns its mapped stems.

    Given:
        A guide-map mapping '**/*.py' to ['python'] and one matching path.
    When:
        resolve_guides is called.
    Then:
        ['python'] is returned.
    """
    # Arrange
    guide_map = {"test": {"**/*.py": ["python"]}}
    discovered = {("test", "python"): tmp_path / "x.md"}

    # Act
    result = resolve_guides(["foo.py"], "test", guide_map, discovered)

    # Assert
    assert result == ["python"]


def test_resolve_guides_should_union_stems_when_multiple_patterns_match(tmp_path):
    """Test multiple matching patterns union their stems with no duplicates.

    Given:
        Two patterns both match 'tests/foo.py' with overlapping stems.
    When:
        resolve_guides is called.
    Then:
        The de-duplicated union of stems is returned.
    """
    # Arrange
    guide_map = {
        "test": {
            "**/*.py": ["python"],
            "tests/**/*.py": ["python", "pytest"],
        }
    }
    discovered = {
        ("test", "python"): tmp_path / "p.md",
        ("test", "pytest"): tmp_path / "pt.md",
    }

    # Act
    result = resolve_guides(["tests/foo.py"], "test", guide_map, discovered)

    # Assert
    assert sorted(result) == ["pytest", "python"]


def test_resolve_guides_should_return_empty_when_no_pattern_matches(tmp_path):
    """Test no matching pattern yields an empty list.

    Given:
        A guide-map for Python files and a non-Python path.
    When:
        resolve_guides is called.
    Then:
        An empty list is returned.
    """
    # Arrange
    guide_map = {"test": {"**/*.py": ["python"]}}
    discovered = {("test", "python"): tmp_path / "p.md"}

    # Act
    result = resolve_guides(["README.md"], "test", guide_map, discovered)

    # Assert
    assert result == []


def test_resolve_guides_should_skip_undiscovered_stems(tmp_path):
    """Test stems referenced in the map but missing from discovered are skipped.

    Given:
        A pattern maps to ['python', 'ghost'] but only 'python' is discovered.
    When:
        resolve_guides is called.
    Then:
        Only 'python' is returned.
    """
    # Arrange
    guide_map = {"test": {"**/*.py": ["python", "ghost"]}}
    discovered = {("test", "python"): tmp_path / "p.md"}

    # Act
    result = resolve_guides(["foo.py"], "test", guide_map, discovered)

    # Assert
    assert result == ["python"]


def test_resolve_guides_should_match_extensionless_filenames(tmp_path):
    """Test patterns can match files without extensions.

    Given:
        A pattern 'Dockerfile' and a path 'Dockerfile'.
    When:
        resolve_guides is called.
    Then:
        The mapped stem is returned.
    """
    # Arrange
    guide_map = {"style": {"Dockerfile": ["docker"]}}
    discovered = {("style", "docker"): tmp_path / "d.md"}

    # Act
    result = resolve_guides(["Dockerfile"], "style", guide_map, discovered)

    # Assert
    assert result == ["docker"]


def test_resolve_guides_should_scope_matches_to_directory_patterns(tmp_path):
    """Test directory-scoped patterns match only paths under that directory.

    Given:
        A pattern 'tests/**/*.py' and both an in-tests and out-of-tests path.
    When:
        resolve_guides is called for each path separately.
    Then:
        Only the in-tests path resolves to the stem.
    """
    # Arrange
    guide_map = {"test": {"tests/**/*.py": ["pytest"]}}
    discovered = {("test", "pytest"): tmp_path / "p.md"}

    # Act
    in_tests = resolve_guides(["tests/foo.py"], "test", guide_map, discovered)
    out_of_tests = resolve_guides(["src/foo.py"], "test", guide_map, discovered)

    # Assert
    assert in_tests == ["pytest"]
    assert out_of_tests == []


def test_resolve_guides_should_return_empty_when_kind_unknown(tmp_path):
    """Test querying an unknown kind yields an empty list.

    Given:
        A guide-map with only 'test' and a query for 'style'.
    When:
        resolve_guides is called with kind='style'.
    Then:
        An empty list is returned.
    """
    # Arrange
    guide_map = {"test": {"**/*.py": ["python"]}}
    discovered = {("test", "python"): tmp_path / "p.md"}

    # Act
    result = resolve_guides(["foo.py"], "style", guide_map, discovered)

    # Assert
    assert result == []


def test_resolve_guides_should_return_empty_when_stems_list_empty(tmp_path):
    """Test a pattern mapped to [] yields no stems even on match.

    Given:
        A pattern '**/*.py' mapped to [] (disabled by user).
    When:
        resolve_guides is called for a Python path.
    Then:
        An empty list is returned.
    """
    # Arrange
    guide_map = {"test": {"**/*.py": []}}
    discovered = {("test", "python"): tmp_path / "p.md"}

    # Act
    result = resolve_guides(["foo.py"], "test", guide_map, discovered)

    # Assert
    assert result == []


def test_resolve_guides_should_union_matches_across_multiple_paths(tmp_path):
    """Test the path argument is treated as a union — any matching path counts.

    Given:
        A guide-map where 'tests/**/*.py' adds a stem and the input includes
        both src/foo.py and tests/bar.py.
    When:
        resolve_guides is called with both paths.
    Then:
        The union covers stems from both '**/*.py' and 'tests/**/*.py'.
    """
    # Arrange
    guide_map = {
        "test": {
            "**/*.py": ["python"],
            "tests/**/*.py": ["pytest"],
        }
    }
    discovered = {
        ("test", "python"): tmp_path / "p.md",
        ("test", "pytest"): tmp_path / "pt.md",
    }

    # Act
    result = resolve_guides(
        ["src/foo.py", "tests/bar.py"], "test", guide_map, discovered
    )

    # Assert
    assert sorted(result) == ["pytest", "python"]


def test_read_guide_should_return_file_content_when_stem_known(tmp_path):
    """Test a discovered guide returns its file content.

    Given:
        A discovered guide path with known content.
    When:
        read_guide is called for that (kind, stem).
    Then:
        The file content is returned.
    """
    # Arrange
    guide_path = tmp_path / "guide.md"
    guide_path.write_text("# Hello")
    discovered = {("test", "python"): guide_path}

    # Act
    result = read_guide("test", "python", discovered)

    # Assert
    assert result == "# Hello"


def test_read_guide_should_return_error_when_stem_unknown():
    """Test an unknown (kind, stem) returns an error message.

    Given:
        An empty discovered map.
    When:
        read_guide is called for a stem not present.
    Then:
        An error message mentioning the stem is returned.
    """
    # Act
    result = read_guide("test", "missing", {})

    # Assert
    assert "missing" in result
    assert "not found" in result.lower()


def test_list_roles_should_return_sorted_role_stems(tmp_path):
    """Test list_roles returns only role stems, sorted, ignoring other kinds.

    Given:
        A discovered map with several role stems plus test and style entries.
    When:
        list_roles is called.
    Then:
        Only the role stems are returned, in sorted order.
    """
    # Arrange
    discovered = {
        ("role", "security"): tmp_path / "s.md",
        ("role", "architect"): tmp_path / "a.md",
        ("test", "python"): tmp_path / "p.md",
        ("style", "markdown"): tmp_path / "m.md",
    }

    # Act
    result = list_roles(discovered)

    # Assert
    assert result == ["architect", "security"]


def test_list_roles_should_return_empty_when_no_roles(tmp_path):
    """Test list_roles returns an empty list when no role guides are discovered.

    Given:
        A discovered map containing only test and style guides.
    When:
        list_roles is called.
    Then:
        An empty list is returned.
    """
    # Arrange
    discovered = {
        ("test", "python"): tmp_path / "p.md",
        ("style", "markdown"): tmp_path / "m.md",
    }

    # Act
    result = list_roles(discovered)

    # Assert
    assert result == []


def test_globs_for_role_should_return_patterns_mapped_to_role():
    """Test the reverse lookup returns every glob mapped to the role.

    Given:
        A guide-map.role mapping two globs to 'architect'.
    When:
        globs_for_role('architect', guide_map) is called.
    Then:
        Both globs are returned in map order.
    """
    # Arrange
    guide_map = {
        "role": {
            "src/**/*.py": ["architect"],
            "lib/**/*.py": ["architect"],
        }
    }

    # Act
    result = globs_for_role("architect", guide_map)

    # Assert
    assert result == ["src/**/*.py", "lib/**/*.py"]


def test_globs_for_role_should_return_only_patterns_listing_the_role():
    """Test the reverse lookup ignores globs that do not list the role.

    Given:
        A guide-map.role where one glob lists 'architect' and another lists
        only 'security'.
    When:
        globs_for_role('architect', guide_map) is called.
    Then:
        Only the glob that lists 'architect' is returned.
    """
    # Arrange
    guide_map = {
        "role": {
            "src/**/*.py": ["architect"],
            "tests/**/*.py": ["security"],
        }
    }

    # Act
    result = globs_for_role("architect", guide_map)

    # Assert
    assert result == ["src/**/*.py"]


def test_globs_for_role_should_match_role_among_multiple_stems():
    """Test the reverse lookup matches a role sharing a glob with other roles.

    Given:
        A glob mapped to a list containing 'architect' alongside another role.
    When:
        globs_for_role('architect', guide_map) is called.
    Then:
        The shared glob is returned.
    """
    # Arrange
    guide_map = {"role": {"src/**/*.py": ["architect", "security"]}}

    # Act
    result = globs_for_role("architect", guide_map)

    # Assert
    assert result == ["src/**/*.py"]


def test_globs_for_role_should_return_empty_when_role_unmapped():
    """Test the reverse lookup returns an empty list for an unmapped role.

    Given:
        A guide-map.role with no glob listing the requested role.
    When:
        globs_for_role('ghost', guide_map) is called.
    Then:
        An empty list is returned.
    """
    # Arrange
    guide_map = {"role": {"src/**/*.py": ["architect"]}}

    # Act
    result = globs_for_role("ghost", guide_map)

    # Assert
    assert result == []


def test_globs_for_role_should_return_empty_when_role_namespace_absent():
    """Test the reverse lookup returns an empty list when no role namespace exists.

    Given:
        A guide-map with only test and style namespaces.
    When:
        globs_for_role('architect', guide_map) is called.
    Then:
        An empty list is returned.
    """
    # Arrange
    guide_map = {"test": {"**/*.py": ["python"]}}

    # Act
    result = globs_for_role("architect", guide_map)

    # Assert
    assert result == []


def test_globs_for_role_should_return_whole_diff_glob_for_general_purpose():
    """Test the bundled general-purpose role maps to the whole-diff glob.

    Given:
        The shipped default config's guide-map.
    When:
        globs_for_role('general-purpose', guide_map) is called for the default map.
    Then:
        The '**/*' whole-diff glob is returned.
    """
    # Arrange
    guide_map = load_package_default()["guide-map"]

    # Act
    result = globs_for_role("general-purpose", guide_map)

    # Assert
    assert result == ["**/*"]


def test_files_for_role_should_return_paths_matching_the_role_globs():
    """Test the scope lookup returns only paths matching the role's globs.

    Given:
        A guide-map.role mapping 'src/**/*.py' to 'architect' and a mix of
        in-scope and out-of-scope paths.
    When:
        files_for_role(paths, 'architect', guide_map) is called.
    Then:
        Only the paths under src/ that match the glob are returned.
    """
    # Arrange
    guide_map = {"role": {"src/**/*.py": ["architect"]}}
    paths = ["src/foo.py", "tests/bar.py", "README.md"]

    # Act
    result = files_for_role(paths, "architect", guide_map)

    # Assert
    assert result == ["src/foo.py"]


def test_files_for_role_should_union_matches_across_multiple_globs():
    """Test the scope lookup unions matches from every glob mapped to the role.

    Given:
        Two globs both mapped to 'architect' and paths matching each.
    When:
        files_for_role(paths, 'architect', guide_map) is called.
    Then:
        Paths matching either glob are returned, in input order.
    """
    # Arrange
    guide_map = {
        "role": {
            "src/**/*.py": ["architect"],
            "lib/**/*.py": ["architect"],
        }
    }
    paths = ["src/foo.py", "lib/bar.py", "docs/x.md"]

    # Act
    result = files_for_role(paths, "architect", guide_map)

    # Assert
    assert result == ["src/foo.py", "lib/bar.py"]


def test_files_for_role_should_preserve_input_order_and_dedupe():
    """Test the scope lookup preserves input order and drops duplicate paths.

    Given:
        An input list containing a duplicate in-scope path.
    When:
        files_for_role(paths, 'architect', guide_map) is called.
    Then:
        The path appears once, in its first-seen position.
    """
    # Arrange
    guide_map = {"role": {"src/**/*.py": ["architect"]}}
    paths = ["src/b.py", "src/a.py", "src/b.py"]

    # Act
    result = files_for_role(paths, "architect", guide_map)

    # Assert
    assert result == ["src/b.py", "src/a.py"]


def test_files_for_role_should_return_empty_when_role_unmapped():
    """Test the scope lookup returns an empty list for a role with no globs.

    Given:
        A guide-map.role with no glob listing the requested role.
    When:
        files_for_role(paths, 'ghost', guide_map) is called.
    Then:
        An empty list is returned even though paths are supplied.
    """
    # Arrange
    guide_map = {"role": {"src/**/*.py": ["architect"]}}
    paths = ["src/foo.py", "tests/bar.py"]

    # Act
    result = files_for_role(paths, "ghost", guide_map)

    # Assert
    assert result == []


def test_files_for_role_should_return_all_paths_for_general_purpose():
    """Test the general-purpose role scopes the whole diff via its '**/*' glob.

    Given:
        The shipped default config's guide-map and arbitrary changed paths.
    When:
        files_for_role(paths, 'general-purpose', guide_map) is called.
    Then:
        Every input path is returned, since '**/*' matches the whole diff.
    """
    # Arrange
    guide_map = load_package_default()["guide-map"]
    paths = ["src/foo.py", "README.md", "Dockerfile"]

    # Act
    result = files_for_role(paths, "general-purpose", guide_map)

    # Assert
    assert result == paths


def test_load_state_should_use_package_default_when_no_user_config(tmp_path, mocker):
    """Test load_state with no user config falls back to the package default map.

    Given:
        A working directory with no .sdlc/config.json and no SDLC_CONFIG.
    When:
        load_state is called.
    Then:
        The state's guide_map mirrors the shipped default.
    """
    # Arrange
    mocker.patch.dict(os.environ)
    os.environ.pop("SDLC_CONFIG", None)

    # Act
    state = load_state(cwd=tmp_path)

    # Assert
    assert state.guide_map["test"]["**/*.py"] == ["python"]
    assert state.guide_map["style"]["**/*.md"] == ["markdown"]


def test_load_state_should_merge_user_config_into_default(tmp_path, mocker):
    """Test load_state merges user config on top of package default.

    Given:
        A user .sdlc/config.json adding a tests/**/*.py pattern.
    When:
        load_state is called.
    Then:
        Both the default '**/*.py' and the user's 'tests/**/*.py' are present.
    """
    # Arrange
    mocker.patch.dict(os.environ)
    os.environ.pop("SDLC_CONFIG", None)
    sdlc_dir = tmp_path / ".sdlc"
    sdlc_dir.mkdir()
    (sdlc_dir / "config.json").write_text(
        json.dumps(
            {"guide-map": {"test": {"tests/**/*.py": ["pytest-patterns"]}}}
        )
    )

    # Act
    state = load_state(cwd=tmp_path)

    # Assert
    assert state.guide_map["test"]["**/*.py"] == ["python"]
    assert state.guide_map["test"]["tests/**/*.py"] == ["pytest-patterns"]


def test_load_config_should_merge_the_user_config_and_return_its_directory(tmp_path, mocker):
    """Test load_config returns the merged config and where the user config lives.

    Given:
        A user .sdlc/config.json setting iterate.max-rounds to 9.
    When:
        load_config is called.
    Then:
        It should return the default merged with max-rounds 9, and the
        .sdlc directory.
    """
    # Arrange
    mocker.patch.dict(os.environ)
    os.environ.pop("SDLC_CONFIG", None)
    (tmp_path / ".sdlc").mkdir()
    (tmp_path / ".sdlc/config.json").write_text(json.dumps({"iterate": {"max-rounds": 9}}))

    # Act
    config, directory = load_config(tmp_path)

    # Assert
    assert config["iterate"]["max-rounds"] == 9
    assert config["iterate"]["push"] == load_package_default()["iterate"]["push"]
    assert directory == tmp_path / ".sdlc"


def test_load_config_should_return_the_default_and_no_directory_without_a_user_config(
    tmp_path, mocker
):
    """Test load_config with no user config is the package default.

    Given:
        A working directory with no user config and no SDLC_CONFIG.
    When:
        load_config is called.
    Then:
        It should return the package default and None, and load_state should
        carry the same config.
    """
    # Arrange
    mocker.patch.dict(os.environ)
    os.environ.pop("SDLC_CONFIG", None)

    # Act
    config, directory = load_config(tmp_path)

    # Assert
    assert config == load_package_default()
    assert directory is None
    assert load_state(cwd=tmp_path).config == config


def test_user_guides_dir_should_resolve_guides_dir_against_the_given_directory(tmp_path):
    """Test the guides directory is resolved against the directory load_config returned.

    Given:
        A config naming guides-dir "docs/guides" and a user config directory.
    When:
        user_guides_dir is called with and without that directory.
    Then:
        It should resolve against the directory when given, and fall back
        to the convention path otherwise.
    """
    # Arrange
    config_dir = tmp_path / "conf"

    # Act
    named = user_guides_dir({"guides-dir": "docs/guides"}, tmp_path, config_dir)
    convention = user_guides_dir({}, tmp_path, None)

    # Assert
    assert named == (config_dir / "docs/guides").resolve()
    assert convention == (tmp_path / ".sdlc/guides").resolve()


def test_load_state_should_discover_bundled_guides(tmp_path, mocker):
    """Test the state's discovered map includes the package-bundled guides.

    Given:
        A clean working directory with no user guides.
    When:
        load_state is called.
    Then:
        Bundled python and markdown guides are present in discovered.
    """
    # Arrange
    mocker.patch.dict(os.environ)
    os.environ.pop("SDLC_CONFIG", None)

    # Act
    state = load_state(cwd=tmp_path)

    # Assert
    assert ("test", "python") in state.discovered
    assert ("style", "markdown") in state.discovered


def test_load_state_should_discover_bundled_general_purpose_role(tmp_path, mocker):
    """Test the state's discovered map includes the bundled general-purpose role.

    Given:
        A clean working directory with no user guides.
    When:
        load_state is called.
    Then:
        The bundled ('role', 'general-purpose') guide is present in discovered.
    """
    # Arrange
    mocker.patch.dict(os.environ)
    os.environ.pop("SDLC_CONFIG", None)

    # Act
    state = load_state(cwd=tmp_path)

    # Assert
    assert ("role", "general-purpose") in state.discovered


def test_load_state_should_discover_bundled_aie_role(tmp_path, mocker):
    """Test the state's discovered map includes the bundled aie role.

    Given:
        A clean working directory with no user guides.
    When:
        load_state is called.
    Then:
        The bundled ('role', 'aie') guide is present in discovered, alongside
        ('role', 'general-purpose').
    """
    # Arrange
    mocker.patch.dict(os.environ)
    os.environ.pop("SDLC_CONFIG", None)

    # Act
    state = load_state(cwd=tmp_path)

    # Assert
    assert ("role", "aie") in state.discovered
    assert ("role", "general-purpose") in state.discovered


def test_load_state_should_honor_custom_package_dir(tmp_path, mocker):
    """Test load_state uses the provided package_dir for defaults and bundled guides.

    Given:
        A custom package directory with its own config.json and bundled guide.
    When:
        load_state is called with package_dir pointing to the custom directory.
    Then:
        The returned state reflects the custom package's config and discovered
        guides rather than the installed package's.
    """
    # Arrange
    mocker.patch.dict(os.environ)
    os.environ.pop("SDLC_CONFIG", None)
    custom_pkg = tmp_path / "custom_pkg"
    custom_pkg.mkdir()
    (custom_pkg / "config.json").write_text(
        json.dumps({"guide-map": {"test": {"**/*.rs": ["rust"]}}})
    )
    (custom_pkg / "test-guides").mkdir()
    (custom_pkg / "test-guides" / "rust.md").write_text("# Rust guide")

    # Act
    state = load_state(cwd=tmp_path, package_dir=custom_pkg)

    # Assert
    assert state.guide_map == {"test": {"**/*.rs": ["rust"]}}
    assert ("test", "rust") in state.discovered
    assert ("test", "python") not in state.discovered


# ---------------------------------------------------------------------------
# The iterate section
# ---------------------------------------------------------------------------


def _write_user_config(tmp_path, mocker, data):
    mocker.patch.dict(os.environ)
    os.environ.pop("SDLC_CONFIG", None)
    sdlc_dir = tmp_path / ".sdlc"
    sdlc_dir.mkdir()
    (sdlc_dir / "config.json").write_text(json.dumps(data))


@pytest.mark.parametrize(
    ("value", "seconds"),
    [("2h", 7_200), ("90m", 5_400), ("1h30m", 5_400), ("1d", 86_400), ("45s", 45), (" 2h ", 7_200)],
)
def test_parse_duration_should_return_seconds(value, seconds):
    """Test the wall-clock budget's duration syntax.

    Given:
        A duration in d, h, m and s units.
    When:
        parse_duration is called.
    Then:
        It should return its length in seconds.
    """
    # Act & assert
    assert parse_duration(value) == seconds


@pytest.mark.parametrize("value", ["", "2", "h", "2x", "30m1h", "0h", "0m0s", 7200, None])
def test_parse_duration_should_raise_on_an_invalid_duration(value):
    """Test an empty, zero, misordered or non-string duration is refused.

    Given:
        A value that is not a positive duration in the documented units.
    When:
        parse_duration is called.
    Then:
        It should raise ValueError: a budget of nothing is a typo, not a cap.
    """
    # Act & assert
    with pytest.raises(ValueError, match="invalid duration"):
        parse_duration(value)


@settings(max_examples=100, deadline=None)
@given(
    parts=st.tuples(*(st.integers(0, 99) for _ in range(4))).filter(any),
)
def test_parse_duration_should_sum_its_units(parts):
    """Test any well-formed duration is the weighted sum of its units.

    Given:
        Any non-zero day, hour, minute and second counts, zero counts omitted.
    When:
        They are written largest unit first and parsed.
    Then:
        It should return days*86400 + hours*3600 + minutes*60 + seconds.
    """
    # Arrange
    text = "".join(f"{n}{unit}" for n, unit in zip(parts, "dhms") if n)

    # Act
    seconds = parse_duration(text)

    # Assert
    assert seconds == parts[0] * 86_400 + parts[1] * 3_600 + parts[2] * 60 + parts[3]


def test_load_package_default_should_ship_the_iterate_defaults():
    """Test the shipped config carries the loop's default caps.

    Given:
        The package's config.json.
    When:
        load_package_default is called.
    Then:
        It should carry the iterate section the issue specifies, plus
        max-stage-attempts, churn-share, latent-release-from-round,
        control-round and models, and validate against the iterate schema.
    """
    # Act
    section = load_package_default()["iterate"]

    # Assert
    assert section == {
        "max-rounds": 5,
        "max-attempts-per-finding": 2,
        "advisory-gates-for-rounds": 3,
        "stall-rounds": 2,
        "regression-floor": 2,
        "regression-budget": 1.0,
        "churn-share": 0.5,
        "max-remediation-lines": 200,
        "max-stage-attempts": 3,
        "latent-release-from-round": 3,
        "control-round": False,
        "models": {"reviewer": "inherit", "remediator": "inherit"},
        "budget": {"wall-clock": "2h", "tokens": None},
        "push": "never",
    }
    assert set(section) == ITERATE_KEYS


def test_load_user_config_should_accept_an_iterate_section(tmp_path, mocker):
    """Test a user config with a full iterate section loads.

    Given:
        A .sdlc/config.json setting every iterate key.
    When:
        load_user_config is called.
    Then:
        It should return the section unchanged.
    """
    # Arrange
    section = {
        "max-rounds": 3,
        "max-attempts-per-finding": 1,
        "advisory-gates-for-rounds": 2,
        "stall-rounds": 1,
        "regression-floor": 4,
        "regression-budget": 0,
        "churn-share": 1,
        "max-remediation-lines": 50,
        "max-stage-attempts": 2,
        "latent-release-from-round": 2,
        "control-round": True,
        "models": {"reviewer": "sonnet", "remediator": "opus"},
        "budget": {"wall-clock": "30m", "tokens": 100_000},
        "push": "each-round",
    }
    _write_user_config(tmp_path, mocker, {"iterate": section})

    # Act
    config, _ = load_user_config(tmp_path)

    # Assert
    assert config == {"iterate": section}


@pytest.mark.parametrize(
    ("section", "match"),
    [
        ([], "'iterate' must be an object"),
        ({"max-round": 3}, "unknown keys: \\['max-round'\\]"),
        ({"max-rounds": 0}, "'iterate.max-rounds' must be a positive integer"),
        ({"stall-rounds": True}, "'iterate.stall-rounds' must be a positive integer"),
        ({"max-remediation-lines": 1.5}, "'iterate.max-remediation-lines' must be"),
        ({"regression-budget": -0.5}, "regression-budget' must be a non-negative number"),
        ({"regression-budget": False}, "regression-budget' must be a non-negative number"),
        ({"churn-share": 0}, "'iterate.churn-share' must be a number greater than 0 and at most 1"),
        ({"churn-share": 1.5}, "'iterate.churn-share' must be a number greater than 0 and at most 1"),
        ({"churn-share": True}, "'iterate.churn-share' must be a number greater than 0 and at most 1"),
        ({"churn-share": "half"}, "'iterate.churn-share' must be a number greater than 0 and at most 1"),
        ({"push": "always"}, "'iterate.push' must be one of"),
        ({"control-round": "yes"}, "'iterate.control-round' must be true or false"),
        ({"control-round": 1}, "'iterate.control-round' must be true or false"),
        ({"control-round": None}, "'iterate.control-round' must be true or false"),
        ({"latent-release-from-round": 0}, "'iterate.latent-release-from-round' must be a positive integer"),
        ({"latent-release-from-round": True}, "'iterate.latent-release-from-round' must be a positive integer"),
        ({"control-rounds": True}, "unknown keys: \\['control-rounds'\\]"),
        ({"budget": "2h"}, "'iterate.budget' must be an object"),
        ({"budget": {"time": "2h"}}, "'iterate.budget' has unknown keys"),
        ({"budget": {"wall-clock": "soon"}}, "iterate.budget.wall-clock"),
        ({"budget": {"tokens": 0}}, "'iterate.budget.tokens' must be a positive integer or null"),
        ({"models": "sonnet"}, "'iterate.models' must be an object"),
        ({"models": {"consolidator": "opus"}}, "'iterate.models' has unknown keys: \\['consolidator'\\]"),
        ({"models": {"reviewer": "gpt-5"}}, "'iterate.models.reviewer' must be one of"),
        ({"models": {"remediator": "claude-opus-5-5"}}, "'iterate.models.remediator' must be one of"),
        ({"models": {"reviewer": None}}, "'iterate.models.reviewer' must be one of"),
    ],
)
def test_load_user_config_should_raise_on_a_malformed_iterate_section(
    tmp_path, mocker, section, match
):
    """Test each malformed iterate value is rejected at load, naming the key.

    Given:
        An iterate section that is not an object, carries an unknown key at
        either level, or has a value of the wrong type or range.
    When:
        load_user_config is called.
    Then:
        It should raise ValueError naming the offending key.
    """
    # Arrange
    _write_user_config(tmp_path, mocker, {"iterate": section})

    # Act & assert
    with pytest.raises(ValueError, match=match):
        load_user_config(tmp_path)


def test_load_user_config_should_accept_null_budget_caps(tmp_path, mocker):
    """Test either budget cap may be null.

    Given:
        An iterate budget whose wall-clock and tokens are both null.
    When:
        load_user_config is called.
    Then:
        It should load; the uncapped refusal belongs to the gate, not the config.
    """
    # Arrange
    _write_user_config(
        tmp_path, mocker, {"iterate": {"budget": {"wall-clock": None, "tokens": None}}}
    )

    # Act
    config, _ = load_user_config(tmp_path)

    # Assert
    assert config["iterate"]["budget"] == {"wall-clock": None, "tokens": None}


def test_load_user_config_should_still_reject_unknown_top_level_keys_beside_iterate(
    tmp_path, mocker
):
    """Test allowing iterate did not loosen the top-level check.

    Given:
        A config with a valid iterate section and an unknown top-level key.
    When:
        load_user_config is called.
    Then:
        It should raise ValueError naming the unknown key.
    """
    # Arrange
    _write_user_config(tmp_path, mocker, {"iterate": {}, "iterates": {}})

    # Act & assert
    with pytest.raises(ValueError, match="iterates"):
        load_user_config(tmp_path)


def test_user_config_path_should_honour_sdlc_config(tmp_path, mocker):
    """Test $SDLC_CONFIG names the user config wherever it points.

    Given:
        SDLC_CONFIG set to a path outside the working directory.
    When:
        user_config_path is called.
    Then:
        It should return that path.
    """
    # Arrange
    target = tmp_path / "elsewhere/sdlc.json"
    mocker.patch.dict(os.environ, {"SDLC_CONFIG": str(target)})

    # Act
    path = user_config_path(tmp_path / "work")

    # Assert
    assert path == target


@pytest.mark.parametrize("present", [True, False])
def test_user_config_path_should_return_the_convention_path(tmp_path, mocker, present):
    """Test the convention path is returned whether or not a file is there.

    Given:
        No SDLC_CONFIG, and a working directory with or without
        .sdlc/config.json.
    When:
        user_config_path is called.
    Then:
        It should return <cwd>/.sdlc/config.json either way.
    """
    # Arrange
    mocker.patch.dict(os.environ)
    os.environ.pop("SDLC_CONFIG", None)
    if present:
        (tmp_path / ".sdlc").mkdir()
        (tmp_path / ".sdlc/config.json").write_text("{}\n")

    # Act
    path = user_config_path(tmp_path)

    # Assert
    assert path == tmp_path / ".sdlc" / "config.json"


def test_merge_configs_should_merge_iterate_key_by_key():
    """Test a user iterate key replaces only the default's same key.

    Given:
        The package default and a user config setting max-rounds and push.
    When:
        merge_configs is called.
    Then:
        It should take those two from the user and keep every other default.
    """
    # Arrange
    default = load_package_default()

    # Act
    merged = merge_configs(default, {"iterate": {"max-rounds": 9, "push": "each-round"}})

    # Assert
    expected = dict(default["iterate"], **{"max-rounds": 9, "push": "each-round"})
    assert merged["iterate"] == expected


def test_merge_configs_should_merge_the_budget_one_level_down():
    """Test setting one budget cap keeps the other default.

    Given:
        The package default and a user config setting only budget.tokens.
    When:
        merge_configs is called.
    Then:
        It should keep the default wall-clock beside the user's tokens, and
        leave the default config unmutated.
    """
    # Arrange
    default = load_package_default()

    # Act
    merged = merge_configs(default, {"iterate": {"budget": {"tokens": 5_000}}})

    # Assert
    assert merged["iterate"]["budget"] == {"wall-clock": "2h", "tokens": 5_000}
    assert default["iterate"]["budget"] == {"wall-clock": "2h", "tokens": None}


def test_merge_configs_should_merge_the_models_one_level_down():
    """Test setting one model keeps the other default.

    Given:
        The package default and a user config setting only
        iterate.models.reviewer.
    When:
        merge_configs is called.
    Then:
        It should keep the default remediator beside the user's reviewer,
        and leave the default config unmutated.
    """
    # Arrange
    default = load_package_default()

    # Act
    merged = merge_configs(default, {"iterate": {"models": {"reviewer": "sonnet"}}})

    # Assert
    assert merged["iterate"]["models"] == {"reviewer": "sonnet", "remediator": "inherit"}
    assert default["iterate"]["models"] == {"reviewer": "inherit", "remediator": "inherit"}


@settings(max_examples=60, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    key=st.sampled_from(ITERATE_MODEL_KEYS),
    value=st.sampled_from(MODEL_CHOICES) | st.text(max_size=12),
)
def test_load_user_config_should_accept_exactly_the_model_choices(mocker, key, value):
    """Test the model names a config may give.

    Given:
        Any iterate.models key the config takes, and as its value either a
        model choice or any short string.
    When:
        load_user_config is called on a config setting it.
    Then:
        It should load exactly when the value is one of MODEL_CHOICES, and
        raise ValueError naming the key otherwise.
    """
    # Arrange
    mocker.patch.dict(os.environ)
    os.environ.pop("SDLC_CONFIG", None)
    with tempfile.TemporaryDirectory() as root:
        path = Path(root) / ".sdlc/config.json"
        path.parent.mkdir()
        path.write_text(json.dumps({"iterate": {"models": {key: value}}}))

        # Act & assert
        if value in MODEL_CHOICES:
            config, _ = load_user_config(Path(root))
            assert config["iterate"]["models"] == {key: value}
        else:
            with pytest.raises(ValueError, match=f"'iterate.models.{key}' must be one of"):
                load_user_config(Path(root))


def test_merge_configs_should_merge_the_control_round_keys_key_by_key():
    """Test the control-round keys merge like the other iterate keys.

    Given:
        The package default and a user config turning control-round on.
    When:
        merge_configs is called.
    Then:
        It should take control-round from the user and keep the default
        latent-release-from-round of 3.
    """
    # Arrange
    default = load_package_default()

    # Act
    merged = merge_configs(default, {"iterate": {"control-round": True}})

    # Assert
    assert merged["iterate"]["control-round"] is True
    assert merged["iterate"]["latent-release-from-round"] == 3
    assert default["iterate"]["control-round"] is False


_ITERATE_USER_SECTIONS = st.fixed_dictionaries(
    {},
    optional={
        "max-rounds": st.integers(min_value=1, max_value=50),
        "stall-rounds": st.integers(min_value=1, max_value=50),
        "max-remediation-lines": st.integers(min_value=1, max_value=5_000),
        "latent-release-from-round": st.integers(min_value=1, max_value=50),
        "control-round": st.booleans(),
        "push": st.sampled_from(["never", "each-round"]),
        "models": st.fixed_dictionaries(
            {},
            optional={key: st.sampled_from(MODEL_CHOICES) for key in ITERATE_MODEL_KEYS},
        ),
        "budget": st.fixed_dictionaries(
            {},
            optional={
                "wall-clock": st.sampled_from(["30m", "2h", None]),
                "tokens": st.none() | st.integers(min_value=1, max_value=10**7),
            },
        ),
    },
)


@settings(max_examples=100, deadline=None)
@given(section=_ITERATE_USER_SECTIONS)
def test_merge_configs_should_let_every_user_iterate_key_win(section):
    """Test the iterate merge over any subset of keys and budget caps.

    Given:
        The package default and a user iterate section holding any subset of
        top-level iterate keys and of the budget's two caps, with any valid
        values.
    When:
        merge_configs is called.
    Then:
        Every user key (and budget cap) should win, every default key the
        user did not mention should survive, and the default should be left
        unmutated.
    """
    # Arrange
    default = load_package_default()
    before = json.loads(json.dumps(default))

    # Act
    merged = merge_configs(default, {"iterate": section})["iterate"]

    # Assert
    for key, value in default["iterate"].items():
        if key in ("budget", "models"):
            assert merged[key] == dict(value, **section.get(key, {}))
        else:
            assert merged[key] == section.get(key, value)
    assert set(merged) == set(default["iterate"]) | set(section)
    assert default == before


def test_merge_configs_should_add_iterate_when_the_default_lacks_it():
    """Test a user iterate section lands even on a default without one.

    Given:
        A default with no iterate section and a user config with one.
    When:
        merge_configs is called.
    Then:
        It should carry the user's section.
    """
    # Act
    merged = merge_configs({"guide-map": {}}, {"iterate": {"budget": {"tokens": 1}}})

    # Assert
    assert merged["iterate"] == {"budget": {"tokens": 1}}


def test_load_state_should_merge_a_user_iterate_section(tmp_path, mocker):
    """Test the server's config carries the user's caps over the defaults.

    Given:
        A user config setting iterate.stall-rounds.
    When:
        load_state is called from that directory.
    Then:
        Its merged config should carry the user's stall-rounds and the
        default max-rounds.
    """
    # Arrange
    _write_user_config(tmp_path, mocker, {"iterate": {"stall-rounds": 4}})

    # Act
    state = load_state(cwd=tmp_path)

    # Assert
    assert state.config["iterate"]["stall-rounds"] == 4
    assert state.config["iterate"]["max-rounds"] == 5


# ---------------------------------------------------------------------------
# Per-run cap overrides
# ---------------------------------------------------------------------------


_VALID_OVERRIDES = {
    **{key: 1 for key in ITERATE_OVERRIDE_KEYS},
    "regression-budget": 0,
    "churn-share": 1,
}


def _override_value(key: str) -> st.SearchStrategy:
    if key == "regression-budget":
        return st.floats(min_value=0, max_value=5, allow_nan=False)
    if key == "churn-share":
        return st.floats(min_value=0.01, max_value=1, allow_nan=False)
    return st.integers(min_value=1, max_value=500)


def test_ITERATE_OVERRIDE_KEYS_should_partition_the_iterate_keys_with_the_gate_parameters():
    """Test every iterate key is either an override or a gate answer, never both.

    Given:
        The override keys and the gate parameters.
    When:
        They are compared as sets.
    Then:
        Their union should be the iterate keys and they should be disjoint.
    """
    # Act
    overrides = set(ITERATE_OVERRIDE_KEYS)
    gate = set(ITERATE_GATE_PARAMETERS)

    # Assert
    assert overrides | gate == ITERATE_KEYS
    assert not overrides & gate


@pytest.mark.parametrize("overrides", [_VALID_OVERRIDES, {}], ids=["every-cap", "empty"])
def test_validate_overrides_should_accept_every_overridable_cap(overrides):
    """Test a valid value for every overridable cap is accepted.

    Given:
        Overrides setting every cap to a valid value, or no overrides.
    When:
        validate_overrides is called.
    Then:
        It should return None.
    """
    # Act
    result = validate_overrides(overrides)

    # Assert
    assert result is None


@settings(max_examples=100, deadline=None)
@given(
    overrides=st.fixed_dictionaries(
        {}, optional={key: _override_value(key) for key in ITERATE_OVERRIDE_KEYS}
    )
)
def test_validate_overrides_should_accept_any_valid_subset_of_caps(overrides):
    """Test any subset of caps with valid values is accepted.

    Given:
        Any subset of the overridable caps, each with a valid value.
    When:
        validate_overrides is called.
    Then:
        It should not raise.
    """
    # Act
    result = validate_overrides(overrides)

    # Assert
    assert result is None


@pytest.mark.parametrize("overrides", [[], None, "max-rounds=3", 3])
def test_validate_overrides_should_refuse_a_value_that_is_not_an_object(overrides):
    """Test overrides that are not a mapping are refused.

    Given:
        Overrides that are a list, None, a string or a number.
    When:
        validate_overrides is called.
    Then:
        It should raise ValueError saying they must be an object of caps.
    """
    # Act / Assert
    with pytest.raises(ValueError, match="overrides: must be an object of iterate caps"):
        validate_overrides(overrides)


_GATE_VALUES = {
    "budget": {"wall-clock": "1h"},
    "push": "never",
    "models": {},
    "control-round": True,
}


@pytest.mark.parametrize(("key", "param"), list(ITERATE_GATE_PARAMETERS.items()))
def test_validate_overrides_should_name_the_gate_parameter_for_a_gate_answer(key, param):
    """Test a gate answer passed as an override names its own gate parameter.

    Given:
        An override setting a key that is a gate answer.
    When:
        validate_overrides is called.
    Then:
        It should raise ValueError calling it a gate answer and naming the
        sdlc_iterate_gate parameter that sets it.
    """
    # Act / Assert
    with pytest.raises(ValueError, match=re.escape(f"pass {param} to sdlc_iterate_gate")) as exc:
        validate_overrides({key: _GATE_VALUES[key]})
    assert "is a gate answer, not a cap" in str(exc.value)


def test_validate_overrides_should_refuse_an_unknown_key():
    """Test a key that is neither a cap nor a gate answer is refused as unknown.

    Given:
        An override with a misspelled key.
    When:
        validate_overrides is called.
    Then:
        It should raise ValueError listing the unknown key.
    """
    # Act / Assert
    with pytest.raises(ValueError, match=r"overrides: unknown keys: \['max-round'\]"):
        validate_overrides({"max-round": 3})


def test_validate_overrides_should_name_the_gate_parameter_before_an_unknown_key():
    """Test a gate answer is reported ahead of an unknown key.

    Given:
        Overrides holding a gate answer and an unknown key.
    When:
        validate_overrides is called.
    Then:
        It should raise naming the push parameter, not the unknown key.
    """
    # Act / Assert
    with pytest.raises(ValueError, match="pass push to sdlc_iterate_gate") as exc:
        validate_overrides({"push": "never", "bogus": 1})
    assert "unknown keys" not in str(exc.value)


@pytest.mark.parametrize(
    "overrides",
    [
        {"max-rounds": 0},
        {"stall-rounds": True},
        {"max-remediation-lines": 1.5},
        {"regression-budget": -0.5},
        {"churn-share": 0},
        {"churn-share": 1.5},
    ],
)
def test_validate_overrides_should_refuse_a_malformed_cap_as_the_config_does(overrides):
    """Test a malformed cap value is refused with the config's message.

    Given:
        An override whose value the config's iterate section would refuse.
    When:
        validate_overrides is called.
    Then:
        It should raise ValueError naming the cap under overrides.
    """
    # Arrange
    (key,) = overrides

    # Act / Assert
    with pytest.raises(ValueError, match=re.escape(f"overrides: 'iterate.{key}' must be")):
        validate_overrides(overrides)


# ---------------------------------------------------------------------------
# The subsystems section
# ---------------------------------------------------------------------------


def test_load_package_default_should_ship_no_subsystems():
    """Test no subsystem map ships by default, so every file falls back to its directory.

    Given:
        The shipped config.json.
    When:
        load_package_default is called.
    Then:
        It should carry no subsystems section.
    """
    # Act
    config = load_package_default()

    # Assert
    assert "subsystems" not in config


def test_load_user_config_should_accept_a_subsystems_map(tmp_path, mocker):
    """Test a user config with a subsystems glob map loads unchanged.

    Given:
        A .sdlc/config.json mapping two globs to subsystem names.
    When:
        load_user_config is called.
    Then:
        It should return the map in its declared order.
    """
    # Arrange
    section = {"src/sdlc/skills/**": "skills", "tests/**": "tests"}
    _write_user_config(tmp_path, mocker, {"subsystems": section})

    # Act
    config, _ = load_user_config(tmp_path)

    # Assert
    assert list(config["subsystems"].items()) == list(section.items())


@pytest.mark.parametrize(
    ("section", "match"),
    [
        (["src/**"], "'subsystems' must be an object"),
        ({"src/**": ""}, "must be a non-empty string"),
        ({"src/**": "  "}, "must be a non-empty string"),
        ({"src/**": 3}, "must be a non-empty string"),
        ({"src/**": "unresolved"}, "may not be 'unresolved'"),
        ({"src/**": " Unresolved "}, "may not be 'unresolved'"),
        ({"src/**": "unresolved (legacy)"}, "may not be 'unresolved'"),
        ({"src/**": "Unresolved(x)"}, "may not be 'unresolved'"),
    ],
)
def test_load_user_config_should_raise_on_a_malformed_subsystems_map(
    tmp_path, mocker, section, match
):
    """Test a malformed subsystems map is rejected at load, naming the pattern.

    Given:
        A subsystems section that is not an object, maps a pattern to an
        empty or non-string name, or uses the reserved name `unresolved` in
        any case, alone or followed by a parenthetical reason.
    When:
        load_user_config is called.
    Then:
        It should raise ValueError saying what is wrong.
    """
    # Arrange
    _write_user_config(tmp_path, mocker, {"subsystems": section})

    # Act & assert
    with pytest.raises(ValueError, match=match):
        load_user_config(tmp_path)


def test_load_user_config_should_still_reject_unknown_top_level_keys_beside_subsystems(
    tmp_path, mocker
):
    """Test allowing subsystems did not loosen the top-level check.

    Given:
        A config with a valid subsystems map and an unknown key `subsystem`.
    When:
        load_user_config is called.
    Then:
        It should raise ValueError naming the unknown key.
    """
    # Arrange
    _write_user_config(
        tmp_path, mocker, {"subsystems": {"src/**": "core"}, "subsystem": {"x/**": "x"}}
    )

    # Act & assert
    with pytest.raises(ValueError, match=r"unknown top-level keys: \['subsystem'\]"):
        load_user_config(tmp_path)


def test_merge_configs_should_merge_subsystems_shallowly():
    """Test the user's subsystem patterns merge onto the default's like a guide-map namespace.

    Given:
        A default with two subsystem patterns and a user config replacing one
        and adding another.
    When:
        merge_configs is called.
    Then:
        The replaced pattern should take the user's name in its original
        position, the other default pattern should stay, and the user's new
        pattern should follow them.
    """
    # Arrange
    default = {"subsystems": {"src/**": "core", "docs/**": "docs"}}
    user = {"subsystems": {"src/**": "engine", "tests/**": "tests"}}

    # Act
    merged = merge_configs(default, user)

    # Assert
    assert list(merged["subsystems"].items()) == [
        ("src/**", "engine"),
        ("docs/**", "docs"),
        ("tests/**", "tests"),
    ]
    assert default == {"subsystems": {"src/**": "core", "docs/**": "docs"}}


def test_load_config_should_carry_the_user_subsystems_into_the_merged_config(tmp_path, mocker):
    """Test the merged config the facets tool reads holds the user's map.

    Given:
        A user .sdlc/config.json with a subsystems map.
    When:
        load_config is called.
    Then:
        The merged config should carry that map beside the default sections.
    """
    # Arrange
    _write_user_config(tmp_path, mocker, {"subsystems": {"src/**": "core"}})

    # Act
    config, _ = load_config(tmp_path)

    # Assert
    assert config["subsystems"] == {"src/**": "core"}
    assert "guide-map" in config and "iterate" in config
