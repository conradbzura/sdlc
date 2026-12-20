"""Guide config loading, discovery, and resolution.

Guides are markdown files served as MCP resources. The ``test``, ``style``,
and ``role`` namespaces are all configured through ``guide-map`` (glob ->
stems) and discovered by stem. ``test`` and ``style`` guides are resolved
from changed file paths; ``role`` guides are selected by name, and their
``guide-map`` entries scope where a selected role's findings apply. Bundled
guides ship with the package; user guides extend or override them via a
``.sdlc/config.json`` file (path overridable via the ``SDLC_CONFIG``
environment variable).
"""

from __future__ import annotations

import copy
import json
import os
import re
import warnings
from dataclasses import dataclass
from pathlib import Path, PurePath

PACKAGE_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = PACKAGE_DIR / "config.json"

KINDS = ("test", "style", "role")
ALLOWED_TOP_LEVEL_KEYS = {"guides-dir", "guide-map", "iterate", "subsystems"}
CAMEL_CASE_HINTS = {"guidesDir": "guides-dir", "guideMap": "guide-map"}

# The subsystem name a finding whose reference names no file is given; the
# `subsystems` map may not use it.
RESERVED_SUBSYSTEM = "unresolved"
# How the reserved value is written and read: the bare word, or the word
# followed by a parenthetical reason, `unresolved (<why>)`. The validator
# and the round-document parser share it, so a configured name can never
# read back as the reserved value.
RESERVED_SUBSYSTEM_VALUE = re.compile(
    rf"{re.escape(RESERVED_SUBSYSTEM)}(\s*\(.*\))?", re.IGNORECASE
)

# The `iterate` section's positive-integer keys. `regression-budget` (a
# non-negative number), `churn-share` (a share in (0, 1]) and `control-round`
# (a bool) are validated separately.
ITERATE_INT_KEYS = (
    "max-rounds",
    "max-attempts-per-finding",
    "advisory-gates-for-rounds",
    "stall-rounds",
    "regression-floor",
    "max-remediation-lines",
    "max-stage-attempts",
    "latent-release-from-round",
)
ITERATE_KEYS = set(ITERATE_INT_KEYS) | {
    "regression-budget",
    "churn-share",
    "budget",
    "push",
    "control-round",
    "models",
}
ITERATE_BUDGET_KEYS = {"wall-clock", "tokens"}
# The caps one run may override at the gate, `sdlc_iterate_gate(overrides=…)`.
# The other `iterate` keys are gate answers with parameters of their own,
# named here so a refusal can point at the right one.
ITERATE_OVERRIDE_KEYS = (*ITERATE_INT_KEYS, "regression-budget", "churn-share")
ITERATE_GATE_PARAMETERS = {
    "budget": "wall_clock / tokens",
    "push": "push",
    "models": "models",
    "control-round": "control_round",
}
PUSH_POLICIES = ("never", "each-round")
# `iterate.models`: who each model setting applies to, and the values the
# Agent tool's `model` takes, plus `inherit` — no `model`, so the agent runs
# on the session's.
ITERATE_MODEL_KEYS = ("reviewer", "remediator")
MODEL_ALIASES = ("opus", "sonnet", "haiku", "fable")
MODEL_CHOICES = (*MODEL_ALIASES, "inherit")


@dataclass(frozen=True)
class GuidesState:
    """Effective state needed to serve guides at runtime.

    ``discovered`` maps ``(kind, stem)`` to the absolute path of each guide
    file. ``guide_map`` is the merged glob-to-stems map keyed by kind. ``config``
    is the full merged config (default + user) for inspection.
    """

    discovered: dict[tuple[str, str], Path]
    guide_map: dict[str, dict[str, list[str]]]
    config: dict


def load_package_default(package_dir: Path | None = None) -> dict:
    """Load and validate the default config shipped with the package."""
    path = (package_dir or PACKAGE_DIR) / "config.json"
    return _load_json(path)


def user_config_path(cwd: Path) -> Path:
    """Return where the user config is read from, whether or not it exists.

    ``$SDLC_CONFIG`` if set, otherwise ``<cwd>/.sdlc/config.json`` — the one
    statement of the resolution order.
    """
    env_path = os.environ.get("SDLC_CONFIG")
    return Path(env_path) if env_path else cwd / ".sdlc" / "config.json"


def load_user_config(cwd: Path) -> tuple[dict, Path] | None:
    """Resolve and load the user config, returning ``(config, config_dir)`` or ``None``.

    Resolution order: ``$SDLC_CONFIG`` if set, then ``<cwd>/.sdlc/config.json``,
    then ``None``. A missing env-pointed file raises ``ValueError``.
    """
    path = user_config_path(cwd)
    if path.is_file():
        return _load_json(path), path.parent
    if os.environ.get("SDLC_CONFIG"):
        raise ValueError(f"SDLC_CONFIG points to non-existent file: {path}")
    return None


def user_guides_dir(config: dict, cwd: Path, user_config_dir: Path | None) -> Path:
    """Return the user guides directory ``config`` names, whether or not it exists.

    The same resolution `discover_guides` uses: ``guides-dir`` against
    ``user_config_dir`` (the user config's directory, as `load_config`
    returns it) when there is one, else the convention path.
    """
    return _resolve_user_guides_dir(config, cwd, user_config_dir)[0]


def merge_configs(default: dict, user: dict | None) -> dict:
    """Deep-merge user config onto default through ``guide-map.{test,style}``.

    Top level: ``guides-dir`` from user replaces default if present.
    ``guide-map``: per-namespace deep merge — user's namespace dict updates
    default's. Inside a namespace, pattern keys are merged shallowly so a user
    pattern key replaces the default's same-pattern entry while disjoint keys
    coexist. ``iterate``: key by key — a user key replaces the default's, and
    ``iterate.budget`` and ``iterate.models`` merge the same way one level
    down, so a user who sets only ``tokens`` keeps the default
    ``wall-clock``. ``subsystems``: pattern
    keys merged shallowly, as inside a ``guide-map`` namespace.
    """
    merged = copy.deepcopy(default)
    if user is None:
        return merged
    if "guides-dir" in user:
        merged["guides-dir"] = user["guides-dir"]
    if "guide-map" in user:
        merged_map = merged.setdefault("guide-map", {})
        for kind, user_patterns in user["guide-map"].items():
            merged_map.setdefault(kind, {}).update(user_patterns)
    if "subsystems" in user:
        merged.setdefault("subsystems", {}).update(user["subsystems"])
    if "iterate" in user:
        merged_iterate = merged.setdefault("iterate", {})
        for key, value in user["iterate"].items():
            if key in ("budget", "models"):
                merged_iterate.setdefault(key, {}).update(value)
            else:
                merged_iterate[key] = value
    return merged


def discover_guides(
    config: dict,
    package_dir: Path,
    cwd: Path,
    user_config_dir: Path | None,
) -> dict[tuple[str, str], Path]:
    """Walk bundled and user guide directories, returning ``(kind, stem)`` paths.

    User guides take precedence on stem collision within a kind. The user
    directory is ``config['guides-dir']`` resolved against the config's parent
    directory if set, otherwise the convention path ``<cwd>/.sdlc/guides``.
    """
    discovered: dict[tuple[str, str], Path] = {}
    for kind in KINDS:
        bundled_dir = package_dir / f"{kind}-guides"
        if bundled_dir.is_dir():
            for guide in sorted(bundled_dir.glob("*.md")):
                discovered[(kind, guide.stem)] = guide
    user_dir, explicitly_configured = _resolve_user_guides_dir(
        config, cwd, user_config_dir
    )
    if user_dir.is_dir():
        for kind in KINDS:
            kind_dir = user_dir / kind
            if kind_dir.is_dir():
                for guide in sorted(kind_dir.glob("*.md")):
                    discovered[(kind, guide.stem)] = guide
    elif explicitly_configured:
        warnings.warn(
            f"guides-dir '{config['guides-dir']}' not found at {user_dir}",
            stacklevel=2,
        )
    return discovered


def resolve_guides(
    paths: list[str],
    kind: str,
    guide_map: dict[str, dict[str, list[str]]],
    discovered: dict[tuple[str, str], Path],
) -> list[str]:
    """Return the de-duplicated, ordered stems whose patterns match any of ``paths``.

    Stems referenced in the map but missing from ``discovered`` are silently
    skipped — only guides that exist as files are returned.
    """
    namespace = guide_map.get(kind, {})
    seen: set[str] = set()
    result: list[str] = []
    for pattern, stems in namespace.items():
        if not any(PurePath(p).full_match(pattern) for p in paths):
            continue
        for stem in stems:
            if (kind, stem) in discovered and stem not in seen:
                seen.add(stem)
                result.append(stem)
    return result


def read_guide(
    kind: str,
    stem: str,
    discovered: dict[tuple[str, str], Path],
) -> str:
    """Return the content of a discovered guide, or an error message if absent."""
    path = discovered.get((kind, stem))
    if path is None:
        return f"Error: guide '{kind}/{stem}' not found"
    return path.read_text()


def list_roles(discovered: dict[tuple[str, str], Path]) -> list[str]:
    """Return the sorted stems of all discovered role guides."""
    return sorted(stem for (kind, stem) in discovered if kind == "role")


def globs_for_role(
    role: str,
    guide_map: dict[str, dict[str, list[str]]],
) -> list[str]:
    """Return the glob patterns scoping ``role`` under ``guide-map.role``.

    This is the reverse of :func:`resolve_guides`: instead of mapping a path to
    the stems whose patterns match it, it maps a role stem to every pattern that
    lists it in the ``role`` namespace. A reviewer assigned ``role`` confines its
    findings to files matching the returned patterns (any file may still be read
    for context). Patterns preserve their order of appearance in the map and are
    de-duplicated. Returns an empty list when no pattern maps to ``role``.
    """
    namespace = guide_map.get("role", {})
    seen: set[str] = set()
    result: list[str] = []
    for pattern, stems in namespace.items():
        if role in stems and pattern not in seen:
            seen.add(pattern)
            result.append(pattern)
    return result


def files_for_role(
    paths: list[str],
    role: str,
    guide_map: dict[str, dict[str, list[str]]],
) -> list[str]:
    """Return the subset of ``paths`` scoped to ``role`` under ``guide-map.role``.

    Composes :func:`globs_for_role` (the role-to-globs reverse lookup over the
    already-merged ``guide-map.role``) with the same ``PurePath.full_match``
    matching :func:`resolve_guides` uses, so a reviewer's in-scope file set is
    computed from ground truth rather than re-derived from prose. A path is
    in scope when it matches any glob mapped to ``role``. Input order is
    preserved and paths are de-duplicated. Returns an empty list when no glob
    maps to ``role`` or no path matches.
    """
    patterns = globs_for_role(role, guide_map)
    seen: set[str] = set()
    result: list[str] = []
    for path in paths:
        if path in seen:
            continue
        if any(PurePath(path).full_match(pattern) for pattern in patterns):
            seen.add(path)
            result.append(path)
    return result


def load_config(cwd: Path, package_dir: Path | None = None) -> tuple[dict, Path | None]:
    """Return the effective config and the user config's directory.

    The package default with the user config merged onto it, read from disk
    on every call and validated as at startup (a malformed config raises
    ``ValueError``); the directory is ``None`` when there is no user config.
    """
    default = load_package_default(package_dir or PACKAGE_DIR)
    loaded = load_user_config(cwd)
    if loaded is None:
        return merge_configs(default, None), None
    user_config, user_config_dir = loaded
    return merge_configs(default, user_config), user_config_dir


def load_state(
    cwd: Path | None = None,
    package_dir: Path | None = None,
) -> GuidesState:
    """Build the runtime guides state from the package default and user config."""
    cwd = cwd or Path.cwd()
    package_dir = package_dir or PACKAGE_DIR
    merged, user_config_dir = load_config(cwd, package_dir)
    discovered = discover_guides(merged, package_dir, cwd, user_config_dir)
    return GuidesState(
        discovered=discovered,
        guide_map=merged.get("guide-map", {}),
        config=merged,
    )


_DURATION = re.compile(r"(?:(?P<d>\d+)d)?(?:(?P<h>\d+)h)?(?:(?P<m>\d+)m)?(?:(?P<s>\d+)s)?")
_DURATION_SECONDS = {"d": 86_400, "h": 3_600, "m": 60, "s": 1}


def parse_duration(value: str) -> int:
    """Return the seconds in a duration such as ``"2h"``, ``"90m"`` or ``"1h30m"``.

    Units are ``d``, ``h``, ``m`` and ``s``, largest first, each at most once.
    Raises ``ValueError`` on anything else, including an empty or zero
    duration: a wall-clock budget of nothing is a typo, not a cap.
    """
    match = _DURATION.fullmatch(value.strip()) if isinstance(value, str) else None
    if match is None or not any(match.groupdict().values()):
        raise ValueError(
            f"invalid duration {value!r}: use units d, h, m, s, e.g. '2h' or '1h30m'"
        )
    seconds = sum(
        int(amount) * _DURATION_SECONDS[unit]
        for unit, amount in match.groupdict().items()
        if amount
    )
    if seconds <= 0:
        raise ValueError(f"invalid duration {value!r}: it must be longer than zero")
    return seconds


def models_problem(models: object, field: str = "iterate.models") -> str | None:
    """Return what is wrong with a models setting, ``None`` when nothing is.

    The setting must be an object of `ITERATE_MODEL_KEYS` keys only, each
    value a `MODEL_CHOICES` name. ``field`` names the setting in the
    message: ``iterate.models`` in the config, ``models`` at the gate.
    """
    if not isinstance(models, dict):
        return f"'{field}' must be an object"
    unknown = set(models) - set(ITERATE_MODEL_KEYS)
    if unknown:
        return f"'{field}' has unknown keys: {sorted(unknown)} (allowed: {sorted(ITERATE_MODEL_KEYS)})"
    for key, value in models.items():
        if value not in MODEL_CHOICES:
            return f"'{field}.{key}' must be one of {list(MODEL_CHOICES)}, not {value!r}"
    return None


def _resolve_user_guides_dir(
    config: dict,
    cwd: Path,
    user_config_dir: Path | None,
) -> tuple[Path, bool]:
    guides_dir = config.get("guides-dir")
    if guides_dir is not None:
        base = user_config_dir if user_config_dir is not None else cwd
        return (base / guides_dir).resolve(), True
    return (cwd / ".sdlc" / "guides").resolve(), False


def _load_json(path: Path) -> dict:
    try:
        with path.open() as fh:
            data = json.load(fh)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Malformed JSON in {path}: {exc}") from exc
    _validate_schema(data, path)
    return data


def _validate_schema(data: object, path: Path) -> None:
    if not isinstance(data, dict):
        raise ValueError(f"{path}: top-level must be a JSON object")
    unknown = set(data.keys()) - ALLOWED_TOP_LEVEL_KEYS
    if unknown:
        hint_matches = sorted(unknown & CAMEL_CASE_HINTS.keys())
        if hint_matches:
            bad = hint_matches[0]
            raise ValueError(
                f"{path}: unknown key '{bad}' — did you mean "
                f"'{CAMEL_CASE_HINTS[bad]}'? (config uses kebab-case)"
            )
        raise ValueError(
            f"{path}: unknown top-level keys: {sorted(unknown)} "
            f"(allowed: {sorted(ALLOWED_TOP_LEVEL_KEYS)})"
        )
    if "guides-dir" in data and not isinstance(data["guides-dir"], str):
        raise ValueError(f"{path}: 'guides-dir' must be a string")
    if "guide-map" in data:
        guide_map = data["guide-map"]
        if not isinstance(guide_map, dict):
            raise ValueError(f"{path}: 'guide-map' must be an object")
        unknown_kinds = set(guide_map.keys()) - set(KINDS)
        if unknown_kinds:
            raise ValueError(
                f"{path}: 'guide-map' has unknown kinds: "
                f"{sorted(unknown_kinds)} (allowed: {list(KINDS)})"
            )
        for kind, patterns in guide_map.items():
            if not isinstance(patterns, dict):
                raise ValueError(
                    f"{path}: 'guide-map.{kind}' must be an object"
                )
            for pattern, stems in patterns.items():
                if not isinstance(stems, list) or not all(
                    isinstance(s, str) for s in stems
                ):
                    raise ValueError(
                        f"{path}: 'guide-map.{kind}[{pattern!r}]' must be "
                        f"a list of strings"
                    )
    if "iterate" in data:
        _validate_iterate(data["iterate"], path)
    if "subsystems" in data:
        _validate_subsystems(data["subsystems"], path)


def _validate_subsystems(section: object, path: Path) -> None:
    """Validate the ``subsystems`` glob map: each pattern names one subsystem."""
    if not isinstance(section, dict):
        raise ValueError(f"{path}: 'subsystems' must be an object")
    for pattern, name in section.items():
        if not isinstance(name, str) or not name.strip():
            raise ValueError(
                f"{path}: 'subsystems[{pattern!r}]' must be a non-empty string"
            )
        if RESERVED_SUBSYSTEM_VALUE.fullmatch(name.strip()):
            raise ValueError(
                f"{path}: 'subsystems[{pattern!r}]' may not be "
                f"{RESERVED_SUBSYSTEM!r} or {RESERVED_SUBSYSTEM + ' (<why>)'!r}, "
                "which mark a finding with no file"
            )


def _positive_int(value: object) -> bool:
    # `bool` is an `int` subclass, and `true` is not a round count.
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def validate_overrides(overrides: object) -> None:
    """Validate one run's cap overrides exactly as the config's ``iterate`` section is.

    Only `ITERATE_OVERRIDE_KEYS` may be overridden; a key that is a gate
    answer of its own is refused with the gate parameter that sets it, and
    any other key is refused as unknown. Raises ``ValueError``.
    """
    if not isinstance(overrides, dict):
        raise ValueError("overrides: must be an object of iterate caps")
    for key in overrides:
        if key in ITERATE_GATE_PARAMETERS:
            raise ValueError(
                f"overrides: {key!r} is a gate answer, not a cap: pass "
                f"{ITERATE_GATE_PARAMETERS[key]} to sdlc_iterate_gate instead"
            )
    unknown = set(overrides) - set(ITERATE_OVERRIDE_KEYS)
    if unknown:
        raise ValueError(
            f"overrides: unknown keys: {sorted(unknown)} "
            f"(allowed: {sorted(ITERATE_OVERRIDE_KEYS)})"
        )
    _validate_iterate(overrides, "overrides")


def _validate_iterate(section: object, path: Path | str) -> None:
    """Validate the ``iterate`` section, rejecting unknown keys as the top level does.

    The config loads at import, so a section this function lets through with
    the wrong type would fail later, inside the loop, on every ``sdlc_*``
    call; and an unknown key is almost always a misspelt cap that would
    otherwise be silently ignored, leaving the loop on its default.
    """
    if not isinstance(section, dict):
        raise ValueError(f"{path}: 'iterate' must be an object")
    unknown = set(section) - ITERATE_KEYS
    if unknown:
        raise ValueError(
            f"{path}: 'iterate' has unknown keys: {sorted(unknown)} "
            f"(allowed: {sorted(ITERATE_KEYS)})"
        )
    for key in ITERATE_INT_KEYS:
        if key in section and not _positive_int(section[key]):
            raise ValueError(f"{path}: 'iterate.{key}' must be a positive integer")
    if "regression-budget" in section:
        value = section["regression-budget"]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
            raise ValueError(
                f"{path}: 'iterate.regression-budget' must be a non-negative number"
            )
    if "churn-share" in section:
        value = section["churn-share"]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value <= 1:
            raise ValueError(
                f"{path}: 'iterate.churn-share' must be a number greater than 0 and at most 1"
            )
    if "control-round" in section and not isinstance(section["control-round"], bool):
        raise ValueError(f"{path}: 'iterate.control-round' must be true or false")
    if "push" in section and section["push"] not in PUSH_POLICIES:
        raise ValueError(
            f"{path}: 'iterate.push' must be one of {list(PUSH_POLICIES)}"
        )
    if "models" in section and (problem := models_problem(section["models"])) is not None:
        raise ValueError(f"{path}: {problem}")
    if "budget" in section:
        budget = section["budget"]
        if not isinstance(budget, dict):
            raise ValueError(f"{path}: 'iterate.budget' must be an object")
        unknown = set(budget) - ITERATE_BUDGET_KEYS
        if unknown:
            raise ValueError(
                f"{path}: 'iterate.budget' has unknown keys: {sorted(unknown)} "
                f"(allowed: {sorted(ITERATE_BUDGET_KEYS)})"
            )
        wall_clock = budget.get("wall-clock")
        if wall_clock is not None:
            try:
                parse_duration(wall_clock)
            except ValueError as exc:
                raise ValueError(f"{path}: 'iterate.budget.wall-clock': {exc}") from exc
        tokens = budget.get("tokens")
        if tokens is not None and not _positive_int(tokens):
            raise ValueError(
                f"{path}: 'iterate.budget.tokens' must be a positive integer or null"
            )
