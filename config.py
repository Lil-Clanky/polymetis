"""Polymetis settings, read from plugins.entries.polymetis.settings in the profile's config.yaml."""

import datetime
from dataclasses import dataclass, field
from typing import Any, Callable

LEVELS = ("none", "lean", "full")
FEATURES = ("tips", "local_tools")
DEFAULT_LOCAL_TOOLS = ("clarify", "memory", "read_file", "search_files", "terminal", "web_search", "write_file")


@dataclass(frozen=True)
class Settings:
    apply: frozenset[str] = frozenset()  # empty: shadow mode, decide and log only
    log: bool = True
    min_score: float = 5.0  # from evals/: few wrong tips at 44 to 185 skills
    max_tips: int = 2
    pin: tuple[str, ...] = ()
    block: frozenset[str] = frozenset()
    platform_levels: dict[str, str] = field(default_factory=dict)
    local_tools: tuple[str, ...] = DEFAULT_LOCAL_TOOLS
    ablation_share: float = 0.0
    ablation_until: datetime.date | None = None

    def ablation_active(self, today: datetime.date | None = None) -> bool:
        today = today or datetime.date.today()
        return self.ablation_share > 0 and (self.ablation_until is None or today <= self.ablation_until)

    def to_mapping(self) -> dict:
        """The settings as config.yaml holds them, in JSON types: what ``parse_mapping`` reads back."""
        until = self.ablation_until.isoformat() if self.ablation_until else None
        return {"apply": sorted(self.apply), "log": self.log, "min_score": self.min_score, "max_tips": self.max_tips,
                "pin": list(self.pin), "block": sorted(self.block), "platform_levels": dict(self.platform_levels),
                "local_tools": list(self.local_tools), "ablation": {"share": self.ablation_share, "until": until}}


class _Bad(ValueError):
    pass


def _names(value: Any, key: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        raise _Bad(f"{key}: expected a list of names")
    return tuple(dict.fromkeys(value))


def _number(value: Any, key: str, low: float, high: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
        raise _Bad(f"{key}: expected a number from {low:g} to {high:g}")
    return float(value)


def _whole(value: Any, key: str, low: int, high: int) -> int:
    number = _number(value, key, low, high)
    if not number.is_integer():
        raise _Bad(f"{key}: expected a whole number from {low} to {high}")
    return int(number)


def _apply(value: Any) -> frozenset[str]:
    names = _names(value, "apply")
    if not set(names) <= set(FEATURES):
        raise _Bad(f"apply: expected names from {', '.join(FEATURES)}")
    return frozenset(names)


def _levels(value: Any) -> dict[str, str]:
    if not isinstance(value, dict) or not all(isinstance(k, str) and v in LEVELS for k, v in value.items()):
        raise _Bad(f"platform_levels: expected platform names mapped to {', '.join(LEVELS)}")
    return {k.lower(): v for k, v in value.items()}  # Hermes names its platforms in lower case


def _date(value: Any) -> datetime.date | None:
    if value in (None, ""):
        return None
    if isinstance(value, datetime.datetime):  # YAML reads 2026-12-01 23:59:00 as a timestamp
        return value.date()
    if isinstance(value, datetime.date):  # YAML reads an unquoted 2026-12-01 as a date
        return value
    try:
        return datetime.date.fromisoformat(str(value))
    except ValueError:
        raise _Bad("ablation.until: expected a date such as 2026-12-01; no ablation runs") from None


def _flag(value: Any, key: str) -> bool:
    if not isinstance(value, bool):
        raise _Bad(f"{key}: expected true or false")
    return value


_PARSERS: dict[str, Callable[[Any], Any]] = {
    "apply": _apply,
    "log": lambda v: _flag(v, "log"),
    "min_score": lambda v: _number(v, "min_score", 0, 1000),
    "max_tips": lambda v: _whole(v, "max_tips", 0, 5),
    "pin": lambda v: _names(v, "pin"),
    "block": lambda v: frozenset(_names(v, "block")),
    "platform_levels": _levels,
    "local_tools": lambda v: _names(v, "local_tools"),
    "ablation.share": lambda v: _number(v, "ablation.share", 0, 1),
    "ablation.until": _date,
}
_FIELDS = {"ablation.share": "ablation_share", "ablation.until": "ablation_until"}
KEYS = tuple(dict.fromkeys(key.partition(".")[0] for key in _PARSERS))  # the keys of the settings mapping


def _read(get: Callable[[str, Any], Any], key: str) -> Any:
    try:
        return get(key, None)
    except Exception:  # Hermes rejected the key or could not read config.yaml
        return None


def parse_settings(get: Callable[[str, Any], Any]) -> tuple[Settings, list[str]]:
    """Read every key through ``get(key, default)``. A bad value keeps that key's default and adds a
    problem that names the key, never the value, which may hold a secret. An ablation with a problem
    does not run, because a mistyped end date or key would leave it running without an end."""
    values, problems = {}, []
    ablation = _read(get, "ablation")
    if ablation is not None and not (isinstance(ablation, dict) and set(ablation) <= {"share", "until"}):
        problems.append('ablation: expected share and until under it, as in {share: 0.25, until: "2026-12-31"}; '
                        "no ablation runs")
    for key, parse in _PARSERS.items():
        raw = _read(get, key)
        if raw is None:
            continue
        try:
            values[_FIELDS.get(key, key)] = parse(raw)
        except _Bad as e:
            problems.append(str(e))
    if any(p.startswith("ablation") for p in problems):
        values.pop("ablation_share", None)
    if isinstance(_read(get, "ablation.until"), datetime.date):  # YAML reads an unquoted 2026-12-31 as a date
        problems.append('ablation.until: put the date in quotes, as in "2026-12-31": Hermes copies its config through '
                        "JSON for every new session, and a date without quotes makes every new session fail")
    return Settings(**values), problems


def parse_mapping(values: Any) -> tuple[Settings, list[str]]:
    """``parse_settings`` over the mapping that config.yaml holds under plugins.entries.polymetis.settings, for a
    panel that reads config.yaml itself. It also names the keys that Polymetis does not read, such as a misspelled
    ``min_scroe``: Hermes hands Polymetis only the keys it asks for, so Polymetis itself never sees them."""
    if values is None:
        values = {}
    if not isinstance(values, dict):
        return Settings(), ["settings: expected a mapping of setting names to values"]

    def get(key: str, default: Any = None) -> Any:  # a dotted key walks the nesting, as Hermes's ctx.get_config does
        node = values
        for part in key.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node
    settings, problems = parse_settings(get)
    return settings, problems + [f"{key}: not a Polymetis setting" for key in values if key not in KEYS]
