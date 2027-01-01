"""Per-room performance figures (D87, D89): pure maths, no Home Assistant imports.

How well Hearth heats a room, measured from what it already reads:
- arrival error: how far below (or above) target the room was when a warm-by block started;
- overshoot: how far it went past target in the first stretch after reaching it;
- heat loss rate: how fast it cools per degree of indoor-outdoor difference, from stretches with no heating;
- heating minutes per degree-day: how long the thermostat called for heat, per unit of cold.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from statistics import median
from typing import Any

DEGREE_DAY_BASE = 15.5  # C, the UK convention (and the house's own efficiency row)


def recent(records: list[dict[str, Any]], now: datetime, days: float, key: str) -> list[float]:
    """The `key` values of records whose `at` is within `days` of `now`, skipping records without one."""
    cutoff = now - timedelta(days=days)
    out = []
    for rec in records:
        at = _dt(rec.get("at"))
        value = rec.get(key)
        if at is not None and at >= cutoff and isinstance(value, (int, float)):
            out.append(float(value))
    return out


def mean_or_none(values: list[float]) -> float | None:
    return round(sum(values) / len(values), 3) if values else None


# ------------------------------------------------------------------ early arrivals (D92)


def early_arrival(
    *,
    lead_min: float | None,
    early_min: float | None,
    start_temp: float | None,
    target: float | None,
    base_safety_factor: float,
    min_excess_min: float,
) -> tuple[float, float] | None:
    """How much too early a preheat was: (minutes beyond the safety margin, the degrees those minutes were worth).

    `lead_min` is how long before warm-by the preheat started and `early_min` how long before warm-by the room reached
    target. The base safety factor is meant to get the room there a little early: of a lead of L minutes,
    L x (1 - 1 / safety) is that margin, and only time at target beyond it is an error in the estimate. The excess is
    turned into degrees at the pace the room actually warmed (start to target over the minutes it took), so that an early
    arrival is weighed in the same unit as a late one (degrees short at warm-by). None when the room was not early by
    `min_excess_min`, or when the warm-up cannot be measured.
    """
    if lead_min is None or early_min is None or start_temp is None or target is None:
        return None
    reach_min = lead_min - early_min
    deficit = target - start_temp
    if lead_min <= 0 or reach_min <= 0 or deficit <= 0:
        return None
    margin = lead_min * (1.0 - 1.0 / base_safety_factor) if base_safety_factor > 1.0 else 0.0
    excess = early_min - margin
    if excess < min_excess_min:
        return None
    return round(excess, 1), round(deficit / reach_min * excess, 2)


# ------------------------------------------------------------------ heat loss


@dataclass
class CoolingStretch:
    """A stretch with no heating: the room temperature falls towards outdoor at a rate set by the room's heat loss."""

    started_at: datetime
    t_start: float
    last_at: datetime
    t_last: float
    t_min: float
    t_out_sum: float
    n: int

    @classmethod
    def begin(cls, now: datetime, t_in: float, t_out: float) -> CoolingStretch:
        return cls(now, t_in, now, t_in, t_in, t_out, 1)

    def add(self, now: datetime, t_in: float, t_out: float) -> None:
        self.last_at = now
        self.t_last = t_in
        self.t_min = min(self.t_min, t_in)
        self.t_out_sum += t_out
        self.n += 1

    @property
    def hours(self) -> float:
        return (self.last_at - self.started_at).total_seconds() / 3600.0

    @property
    def t_out(self) -> float:
        return self.t_out_sum / self.n

    def gained_heat(self, tolerance: float) -> bool:
        """The room warmed up again without heating (sun, cooking, people): not a cooling stretch any more."""
        return self.t_last > self.t_min + tolerance

    def result(self, *, min_hours: float, min_delta: float, min_drop: float) -> float | None:
        """k in dT/dt = -k (T_in - T_out), in 1/h, or None if the stretch is too short, too mild or too flat.

        Integrated over the stretch with the mean outdoor temperature: k = ln((T0 - To) / (T1 - To)) / hours.
        """
        hours = self.hours
        if hours < min_hours:
            return None
        start_gap = self.t_start - self.t_out
        end_gap = self.t_last - self.t_out
        if start_gap < min_delta or end_gap <= 0 or self.t_start - self.t_last < min_drop:
            return None
        return math.log(start_gap / end_gap) / hours

    def to_dict(self) -> dict[str, Any]:
        return {
            "started_at": self.started_at.isoformat(),
            "t_start": self.t_start,
            "last_at": self.last_at.isoformat(),
            "t_last": self.t_last,
            "t_min": self.t_min,
            "t_out_sum": self.t_out_sum,
            "n": self.n,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> CoolingStretch | None:
        if not data:
            return None
        started, last = _dt(data.get("started_at")), _dt(data.get("last_at"))
        if started is None or last is None:
            return None
        try:
            return cls(
                started,
                float(data["t_start"]),
                last,
                float(data["t_last"]),
                float(data.get("t_min", data["t_last"])),
                float(data["t_out_sum"]),
                int(data["n"]),
            )
        except (KeyError, TypeError, ValueError):
            return None


def heat_loss_rate(samples: list[dict[str, Any]], last_n: int) -> float | None:
    """The room's heat loss rate: the median of its last `last_n` fitted stretches (robust to an odd night)."""
    values = [float(s["k"]) for s in samples[-last_n:] if isinstance(s.get("k"), (int, float))]
    return round(median(values), 4) if values else None


# ------------------------------------------------------------------ heating minutes per degree-day


@dataclass
class DayTally:
    """One local day's heating minutes and degree-hours, integrated between evaluations."""

    day: str
    heating_min: float = 0.0
    degree_hours: float = 0.0
    covered_min: float = 0.0
    dormant_min: float = 0.0  # minutes Hearth was not running the room (paused, away, off...), D93

    def add(self, minutes: float, heating: bool, t_out: float | None, base: float = DEGREE_DAY_BASE, *, dormant: bool = False) -> None:
        if minutes <= 0:
            return
        if heating:
            self.heating_min += minutes
        if dormant:
            self.dormant_min += minutes
        if t_out is not None:
            self.degree_hours += max(0.0, base - t_out) * minutes / 60.0
            self.covered_min += minutes

    def summary(self, *, min_coverage_min: float, min_degree_days: float, max_dormant_min: float = float("inf")) -> dict[str, Any]:
        """The finished day: minutes, degree-days and minutes per degree-day.

        No figure (None) on a mild or patchy day, or on one Hearth mostly was not running the room (D93): a house on
        frost for a trip heats for next to nothing per degree-day, which says nothing about how the room is heated.
        """
        degree_days = self.degree_hours / 24.0
        per_dd = None
        if self.covered_min >= min_coverage_min and degree_days >= min_degree_days and self.dormant_min <= max_dormant_min:
            per_dd = round(self.heating_min / degree_days, 1)
        return {
            "day": self.day,
            "heating_min": round(self.heating_min, 1),
            "degree_days": round(degree_days, 2),
            "covered_min": round(self.covered_min, 1),
            "dormant_min": round(self.dormant_min, 1),
            "per_degree_day": per_dd,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "day": self.day,
            "heating_min": self.heating_min,
            "degree_hours": self.degree_hours,
            "covered_min": self.covered_min,
            "dormant_min": self.dormant_min,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> DayTally | None:
        if not data or "day" not in data:
            return None
        return cls(
            str(data["day"]),
            float(data.get("heating_min", 0.0)),
            float(data.get("degree_hours", 0.0)),
            float(data.get("covered_min", 0.0)),
            float(data.get("dormant_min", 0.0)),
        )


def _dt(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None
