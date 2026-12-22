"""Optional, non-secret settings read from Airflow's own configuration.

    [dagwick]
    seasonal_moods = auto        # auto (default) | off | comma-separated mood ids
    disabled_checks = file_name, naming       # check ids left out of every score
    weights = retries:20, tags:2              # check id:points (positive whole numbers)
    grades = A:90, B:75, C:60, D:40           # lowest score for each grade
    reliability = reliable_success:98, unreliable_success:90, reliable_retry_rate:2,
                  quiet_days:7, min_runs:10   # Run reliability level (never scored)
    reliability_cache_seconds = 600           # how long task retry counts are kept; 0: off

Each value can also be set with an env var, for example AIRFLOW__DAGWICK__WEIGHTS.
Every setting is optional. An invalid value is logged and ignored: it never
breaks the plugin.
"""

from __future__ import annotations

import configparser
import itertools
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger(__name__)

# Must match SEASON_ORDER in ui/src/season.ts.
SEASONAL_MOODS = (
    "newroz",
    "eid",
    "language-day",
    "carsema-sor",
    "lunar-new-year",
    "christmas",
    "new-year",
    "birthday",
    "diwali",
    "halloween",
    "ramadan",
)
# Mood ids that were renamed, so an older airflow.cfg keeps working.
RENAMED_MOODS = {"lantern-festival": "lunar-new-year"}  # renamed after 0.3.0


def parse_seasonal_moods(raw: str | None) -> str | list[str]:
    """Return "auto", "off", or the list of known mood ids (unknown ids are ignored).

    Moods are on by default, so anything unset or empty means "auto".
    """
    value = (raw or "").strip().lower() or "auto"
    if value in ("auto", "on", "true"):
        return "auto"
    if value in ("off", "none", "false"):
        return "off"
    wanted = [part.strip() for part in value.split(",") if part.strip()]
    wanted = [RENAMED_MOODS.get(m, m) for m in wanted]
    unknown = [m for m in wanted if m not in SEASONAL_MOODS]
    if unknown:
        log.warning("dagwick: ignoring unknown seasonal_moods %s", unknown)
    known = [m for m in wanted if m in SEASONAL_MOODS]
    return known or "off"


def seasonal_moods() -> str | list[str]:
    try:
        from airflow.configuration import conf

        raw = conf.get("dagwick", "seasonal_moods", fallback="auto")
    except Exception:  # never let a config problem break the page
        log.exception("dagwick: could not read [dagwick] seasonal_moods; using off")
        raw = "off"
    return parse_seasonal_moods(raw)


DEFAULT_GRADES: tuple[tuple[str, float], ...] = (("A", 90), ("B", 75), ("C", 60), ("D", 40))
GRADE_LETTERS = tuple(letter for letter, _ in DEFAULT_GRADES)


@dataclass(frozen=True)
class Scoring:
    """How DAGs are scored: which checks count, their weights, and the grade thresholds."""

    disabled: frozenset[str] = frozenset()
    weights: dict[str, int] = field(default_factory=dict)
    grades: tuple[tuple[str, float], ...] = DEFAULT_GRADES

    @property
    def key(self) -> str:
        """Stable fingerprint, for caches of scores computed with these settings."""
        return "|".join(
            (
                ",".join(sorted(self.disabled)),
                ",".join(f"{k}:{v}" for k, v in sorted(self.weights.items())),
                ",".join(f"{g}:{t:g}" for g, t in self.grades),
            )
        )


def _pairs(raw: str | None, name: str) -> list[tuple[str, str]]:
    """Split "a:1, b:2" into [("a", "1"), ("b", "2")]; malformed entries are logged."""
    pairs = []
    for part in (raw or "").split(","):
        part = part.strip()
        if not part:
            continue
        key, sep, value = part.partition(":")
        if not sep or not key.strip() or not value.strip():
            log.warning("dagwick: ignoring %s entry %r (expected name:number)", name, part)
            continue
        pairs.append((key.strip(), value.strip()))
    return pairs


def parse_disabled_checks(raw: str | None) -> frozenset[str]:
    return frozenset(part.strip() for part in (raw or "").split(",") if part.strip())


def parse_weights(raw: str | None) -> dict[str, int]:
    weights: dict[str, int] = {}
    for check_id, value in _pairs(raw, "weights"):
        try:
            weight = int(value)
        except ValueError:
            weight = 0
        if weight <= 0:
            log.warning(
                "dagwick: ignoring weight %r for %s (use a positive whole number, "
                "or disabled_checks to turn a check off)",
                value,
                check_id,
            )
            continue
        weights[check_id] = weight
    return weights


def parse_grades(raw: str | None) -> tuple[tuple[str, float], ...]:
    """Grade thresholds; letters not given keep their default.

    The result must go A > B > C > D within 0..100, otherwise every threshold
    falls back to the default.
    """
    thresholds = dict(DEFAULT_GRADES)
    for letter, value in _pairs(raw, "grades"):
        letter = letter.upper()
        if letter not in thresholds:
            log.warning("dagwick: ignoring grade %r (grades are A, B, C and D)", letter)
            continue
        try:
            thresholds[letter] = float(value)
        except ValueError:
            log.warning("dagwick: ignoring grade %s:%r (not a number)", letter, value)
    values = [thresholds[letter] for letter in GRADE_LETTERS]
    in_range = all(0 <= v <= 100 for v in values)
    descending = all(a > b for a, b in itertools.pairwise(values))
    if not (in_range and descending):
        log.warning(
            "dagwick: ignoring grades %r (need A > B > C > D, each from 0 to 100); "
            "using the defaults",
            raw,
        )
        return DEFAULT_GRADES
    return tuple((letter, thresholds[letter]) for letter in GRADE_LETTERS)


def _read(option: str) -> str | None:
    try:
        from airflow.configuration import conf

        return conf.get("dagwick", option, fallback=None)
    except Exception:  # never let a config problem break scoring
        log.exception("dagwick: could not read [dagwick] %s; using the default", option)
        return None


def scoring() -> Scoring:
    """The scoring settings from Airflow's configuration (defaults when unset)."""
    return Scoring(
        disabled=parse_disabled_checks(_read("disabled_checks")),
        weights=parse_weights(_read("weights")),
        grades=parse_grades(_read("grades")),
    )


# Static mode (dagwick check --static) never imports Airflow, so it reads [dagwick]
# straight from an airflow.cfg file instead of airflow.configuration.

SCORING_OPTIONS = ("disabled_checks", "weights", "grades")


def default_config_path() -> Path | None:
    """``$AIRFLOW_HOME/airflow.cfg`` (``~/airflow`` without AIRFLOW_HOME), if it exists."""
    home = os.environ.get("AIRFLOW_HOME") or os.path.join("~", "airflow")
    path = Path(home).expanduser() / "airflow.cfg"
    return path if path.is_file() else None


def read_config_file(path: Path | None) -> dict[str, str | None]:
    """The scoring options of ``[dagwick]`` in ``path``, then ``AIRFLOW__DAGWICK__*``.

    Like Airflow, an environment variable wins over the file. Values are read as
    written (no interpolation). Raises ``OSError`` or ``configparser.Error`` when the
    file can't be read.
    """
    values: dict[str, str | None] = dict.fromkeys(SCORING_OPTIONS)
    if path is not None:
        parser = configparser.ConfigParser(interpolation=None, strict=False)
        with path.open(encoding="utf-8") as f:
            parser.read_file(f)
        if parser.has_section("dagwick"):
            for option in SCORING_OPTIONS:
                values[option] = parser.get("dagwick", option, fallback=None)
    for option in SCORING_OPTIONS:
        env = os.environ.get(f"AIRFLOW__DAGWICK__{option.upper()}")
        if env is not None:
            values[option] = env
    return values


def scoring_from_file(path: Path | None) -> Scoring:
    """The scoring settings from an airflow.cfg file, without importing Airflow."""
    values = read_config_file(path)
    return Scoring(
        disabled=parse_disabled_checks(values["disabled_checks"]),
        weights=parse_weights(values["weights"]),
        grades=parse_grades(values["grades"]),
    )


# The Run reliability level (#169): never part of the score.
DEFAULT_RELIABILITY: dict[str, float] = {
    "reliable_success": 98.0,  # reliable at or above this success rate (%)
    "unreliable_success": 90.0,  # unreliable below this success rate (%)
    "reliable_retry_rate": 2.0,  # reliable only below this share of retried tasks (%)
    "quiet_days": 7,  # reliable only with no failed run in this many days
    "min_runs": 10,  # fewer finished runs than this: not enough runs for a level
}
_PERCENTS = ("reliable_success", "unreliable_success", "reliable_retry_rate")


def parse_reliability(raw: str | None) -> dict[str, float]:
    """Reliability thresholds; names not given keep their default.

    Percentages must be from 0 to 100 and ``quiet_days`` / ``min_runs`` positive whole
    numbers; anything else is logged and ignored. When ``unreliable_success`` ends up
    above ``reliable_success``, both success thresholds fall back to the default.
    """
    result = dict(DEFAULT_RELIABILITY)
    for name, value in _pairs(raw, "reliability"):
        if name not in result:
            log.warning("dagwick: ignoring reliability %r (known: %s)", name, ", ".join(result))
            continue
        try:
            number = float(value)
        except ValueError:
            number = float("nan")
        percent = name in _PERCENTS
        valid = 0 <= number <= 100 if percent else number >= 1 and number.is_integer()
        if not valid:
            what = "0 to 100" if percent else "a positive whole number"
            log.warning("dagwick: ignoring reliability %s:%r (use %s)", name, value, what)
            continue
        result[name] = number if percent else int(number)
    if result["unreliable_success"] > result["reliable_success"]:
        log.warning(
            "dagwick: ignoring reliability success thresholds %r (need unreliable_success "
            "<= reliable_success); using the defaults",
            raw,
        )
        for name in ("reliable_success", "unreliable_success"):
            result[name] = DEFAULT_RELIABILITY[name]
    return result


def reliability() -> dict[str, float]:
    """The reliability thresholds from Airflow's configuration (defaults when unset)."""
    return parse_reliability(_read("reliability"))


# Counting a busy DAG's retried tasks reads every task instance of 30 days.
DEFAULT_RELIABILITY_CACHE_SECONDS = 600


def parse_reliability_cache_seconds(raw: str | None) -> int:
    """How long task retry counts are kept, in whole seconds; 0 counts every time."""
    value = (raw or "").strip()
    if not value:
        return DEFAULT_RELIABILITY_CACHE_SECONDS
    try:
        seconds = int(value)
    except ValueError:
        seconds = -1
    if seconds < 0:
        log.warning(
            "dagwick: ignoring reliability_cache_seconds %r (use a whole number of seconds, "
            "0 to turn the cache off)",
            raw,
        )
        return DEFAULT_RELIABILITY_CACHE_SECONDS
    return seconds


def reliability_cache_seconds() -> int:
    return parse_reliability_cache_seconds(_read("reliability_cache_seconds"))
