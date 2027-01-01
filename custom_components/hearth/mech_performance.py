"""Per-room performance figures and learning from late and early arrivals (D87, D89, D92, D93)."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from homeassistant.util import dt as dt_util

from .const import DORMANT_WINDOW, SWITCH_LEARNING, SWITCH_PREHEAT, SWITCH_SCHEDULE
from .core.override import BUCKET_PREHEAT
from .core.performance import CoolingStretch, DayTally, early_arrival, heat_loss_rate, mean_or_none, recent
from .core.schedule import BlockInstance

ARRIVALS_KEPT = 30
HEAT_LOSS_KEPT = 20
DAYS_KEPT = 14


class PerformanceMixin:
    """Arrival error, overshoot, heat loss rate and heating minutes per degree-day. Mixed into HearthRoom."""

    _cooling: CoolingStretch | None
    _tally: DayTally | None

    def _init_performance(self) -> None:
        self._cooling = None
        self._tally = None

    @property
    def perf(self) -> dict[str, Any]:
        return self.mechanisms.setdefault("performance", {})

    def _load_performance_state(self) -> None:
        self._cooling = CoolingStretch.from_dict(self.perf.get("cooling"))
        self._tally = DayTally.from_dict(self.perf.get("tally"))

    def _dump_performance_state(self) -> None:
        self.perf["cooling"] = self._cooling.to_dict() if self._cooling else None
        self.perf["tally"] = self._tally.to_dict() if self._tally else None

    # ------------------------------------------------------------- warm-by arrivals (D87, D89, D92, D93)

    @property
    def _not_running(self) -> bool:
        """Hearth is not running the room: dormant for any reason, unless it is warming a paused room on purpose (D70)."""
        return self.dormant and not self.paused_driving

    def _track_preheat_reach(self, now: datetime) -> None:
        """D92: note when a room being preheated first reaches its target, so warm-by can tell how early that was."""
        latch = self.sched.get("preheat")
        temp = self.snapshot.current_temp
        if not latch or latch.get("reached_at") or temp is None or latch.get("target") is None:
            return
        if temp >= float(latch["target"]) - float(self.const("learn_reach_tolerance")):
            latch["reached_at"] = now.isoformat()

    def _observe_warm_by(self, now: datetime, current: BlockInstance | None) -> None:
        """Called by the schedule as a block becomes current, before the preheat latch for it lets go.

        A warm-by block that has just started is an arrival: record how far the room is from target. A room that is
        short and that nobody did anything about teaches the preheat bucket (D87): before, only a person's reaction did.
        So does one that was at target well before the block (D92). A block that starts while Hearth is not running the
        room (paused for an empty house, a window open, the thermostat off) is recorded but not judged (D93).
        """
        if current is None or not current.block.warm_by:
            return
        perf = self.perf
        if perf.get("last_warm_by_key") == current.key:
            return
        perf["last_warm_by_key"] = current.key
        if now - current.start > timedelta(minutes=float(self.const("arrival_observe_window_min"))):
            return  # the block started while Home Assistant was down: the room's state then is not known
        temp = self.snapshot.current_temp
        latch = self.sched.get("preheat")
        latched = bool(latch) and latch.get("key") == current.key
        target = float(latch["target"]) if latched and latch.get("target") is not None else self.preheat_target_for(current.preset)
        if temp is None or target is None:
            return
        reached = _dt(latch.get("reached_at")) if latched else None
        record = {
            "at": now.isoformat(),
            "key": current.key,
            "preset": current.preset,
            "target": round(target, 2),
            "temp": round(temp, 2),
            "error": round(target - temp, 2),  # positive = short of target
            "latched": latched,
            "capped": bool(latch.get("capped")) if latched else False,
            "lead_min": _minutes(_dt(latch.get("started_at")), current.start) if latched else None,
            # D92: minutes before the block that the preheat had the room at target (None: it had not, or no preheat ran)
            "early_min": _minutes(reached, current.start) if reached is not None and reached < current.start else None,
            "observing": self.observing,
            # D93: why Hearth was not running the room as the block started (None: it was). Left out of the sensors
            "dormant": self.dormant_reason if self._not_running else None,
            "reached_min": 0.0 if temp >= target - float(self.const("learn_reach_tolerance")) else None,
            "overshoot": None,
        }
        arrivals = perf.setdefault("arrivals", [])
        arrivals.append(record)
        del arrivals[:-ARRIVALS_KEPT]
        if record["dormant"] is not None:
            return  # nothing Hearth did put the room where it is: no overshoot to follow, nothing to learn
        perf["tracking"] = {"key": current.key, "start": current.start.isoformat(), "target": target, "reached_at": now.isoformat() if record["reached_min"] == 0.0 else None, "peak": temp}
        self._learn_from_arrival(now, record, latch if latched else None)

    def _early_arrival(self, record: dict[str, Any], latch: dict[str, Any] | None) -> tuple[float, float] | None:
        """D92: (minutes, degrees) the preheat had the room at target too soon, or None when it was not early."""
        if latch is None or latch.get("why") != "plan":
            return None  # a boost handed the room over already warm (D63): that is not the estimate's doing
        return early_arrival(
            lead_min=record["lead_min"],
            early_min=record["early_min"],
            start_temp=latch.get("start_temp"),
            target=record["target"],
            base_safety_factor=float(self.const("safety_factor")),
            min_excess_min=float(self.const("self_early_min_min")),
        )

    def _learn_from_arrival(self, now: datetime, record: dict[str, Any], latch: dict[str, Any] | None = None) -> None:
        """What a warm-by arrival nobody reacted to teaches the preheat bucket.

        D87: a room short of target is a preheat shortfall Hearth saw for itself. D92: a room the preheat had at target
        well before the block is the same thing the other way, so the bucket can come back down. A profile's learning
        setting is about what people do to the room and does not switch this off (D95).
        """
        shortfall = float(record["error"])
        late = shortfall >= float(self.const("self_shortfall_min_c"))
        early = None if late else self._early_arrival(record, latch)
        if early is not None:
            record["early_excess_min"] = early[0]
        if not late and early is None:
            return
        reason = None
        if not self.enabled(SWITCH_LEARNING):
            reason = "learning_off"
        elif not (self.enabled(SWITCH_SCHEDULE) and self.enabled(SWITCH_PREHEAT)):
            reason = "preheat_off"  # observing, or Hearth was not planning the warm-up: the shortfall is not its own
        elif self.dormant and self.dormant_reason != DORMANT_WINDOW:
            reason = "dormant"
        elif self.dormant_reason == DORMANT_WINDOW:
            reason = "window"
        elif self.standdown_active or self.skip_active or self.driving:
            reason = "not_hearths"
        elif (changed := self.last_external_change_at) is not None and now - changed < timedelta(minutes=float(self.const("learn_max_run_min"))):
            reason = "manual_change"  # someone changed the room during the warm-up: their override says what they wanted
        elif late and record["capped"]:
            # The longest preheat, not the warming rate, made the room late: a bigger safety factor would not start it
            # any earlier. Shown on the arrival error sensor; the fix is the room's longest-preheat setting (D85).
            reason = "capped"
        if reason is not None:
            record["learned"] = False
            record["not_learned"] = reason
            if reason == "capped":
                self._diagnostic(
                    "late_arrival",
                    f"{shortfall:.1f} C short at warm-by; preheat started at its {self.const('max_preheat_min'):.0f}-minute limit, "
                    "so this is not learnt. Raise the room's longest preheat if it keeps happening",
                )
            return
        ctx = self._override_context(now, record["preset"])
        weight = float(self.const("self_shortfall_weight"))
        if late:
            self._add_ledger_entry(now, ctx, 1, shortfall, BUCKET_PREHEAT, weight, "late_arrival", record["preset"], raw_magnitude=shortfall)
        else:
            self._add_ledger_entry(now, ctx, -1, early[1], BUCKET_PREHEAT, weight, "early_arrival", record["preset"], raw_magnitude=early[1])
        record["learned"] = True

    def _track_arrival(self, now: datetime, current: BlockInstance | None) -> None:
        """After a warm-by block starts: when did the room reach target, and how far past it did it go."""
        tracking = self.perf.get("tracking")
        if not tracking:
            return
        record = self._arrival_record(tracking["key"])
        temp = self.snapshot.current_temp
        still_on = current is not None and current.key == tracking["key"]
        reached = _dt(tracking.get("reached_at"))
        window = timedelta(minutes=float(self.const("overshoot_window_min")))
        if still_on and temp is not None:
            target = float(tracking["target"])
            if reached is None and temp >= target - float(self.const("learn_reach_tolerance")):
                reached = now
                tracking["reached_at"] = now.isoformat()
                tracking["peak"] = temp
                if record is not None:
                    record["reached_min"] = _minutes(_dt(tracking["start"]), now)
            elif reached is not None:
                tracking["peak"] = max(float(tracking.get("peak") or temp), temp)
            if reached is None or now - reached < window:
                return
        # the window is over, or the block ended
        if record is not None and reached is not None:
            record["overshoot"] = round(max(0.0, float(tracking.get("peak") or 0.0) - float(tracking["target"])), 2)
        self.perf["tracking"] = None

    def _arrival_record(self, key: str) -> dict[str, Any] | None:
        for rec in reversed(self.perf.get("arrivals", [])):
            if rec.get("key") == key:
                return rec
        return None

    # ------------------------------------------------------------- heat loss and heating time (D89)

    def _evaluate_performance(self, now: datetime) -> None:
        snap = self.snapshot
        t_out = self.outdoor_temperature()
        self._tally_heating(now, snap.heating if snap.available else False, t_out)
        self._track_cooling(now, t_out)
        if snap.heating:
            self.perf["last_heating_at"] = now.isoformat()

    def _tally_heating(self, now: datetime, heating: bool, t_out: float | None) -> None:
        """Integrate heating minutes and degree-hours since the last evaluation, by local day.

        The span since the last evaluation is credited with what was true at its start (left Riemann sum), is capped at
        `tally_max_gap_min` (a restart does not count hours nobody saw) and is split at local midnight.
        """
        last = _dt(self.perf.get("tally_at"))
        prev_heating = bool(self.perf.get("tally_heating"))
        prev_out = self.perf.get("tally_out")
        prev_dormant = bool(self.perf.get("tally_dormant"))
        # D93: an open window is part of an ordinary day; a house paused for a trip, or a thermostat that is off, is not
        dormant = self._not_running and self.dormant_reason != DORMANT_WINDOW
        self.perf.update({"tally_at": now.isoformat(), "tally_heating": heating, "tally_out": t_out, "tally_dormant": dormant})
        today = dt_util.as_local(now).date().isoformat()
        if last is not None and now > last:
            minutes = min((now - last).total_seconds() / 60.0, float(self.const("tally_max_gap_min")))
            seg_start = now - timedelta(minutes=minutes)
            while seg_start < now:
                local_start = dt_util.as_local(seg_start)
                self._tally_day(local_start.date().isoformat())
                next_midnight = dt_util.start_of_local_day(local_start) + timedelta(days=1)
                seg_end = min(now, next_midnight)
                self._tally.add((seg_end - seg_start).total_seconds() / 60.0, prev_heating, prev_out, dormant=prev_dormant)
                seg_start = seg_end
        self._tally_day(today)

    def _tally_day(self, day: str) -> None:
        """Make `day` the day being tallied, finishing the one before."""
        if self._tally is not None and self._tally.day == day:
            return
        if self._tally is not None:
            self._finish_day()
        self._tally = DayTally(day)

    def _finish_day(self) -> None:
        if self._tally is None:
            return
        summary = self._tally.summary(
            min_coverage_min=float(self.const("tally_min_coverage_min")),
            min_degree_days=float(self.const("tally_min_degree_days")),
            max_dormant_min=float(self.const("tally_max_dormant_min")),
        )
        days = self.perf.setdefault("days", [])
        days[:] = [d for d in days if d.get("day") != summary["day"]]
        days.append(summary)
        del days[:-DAYS_KEPT]

    def _track_cooling(self, now: datetime, t_out: float | None) -> None:
        """Follow a stretch with no heating; when it ends, fit the room's heat loss rate from it."""
        snap = self.snapshot
        temp = snap.current_temp
        last_heat = _dt(self.perf.get("last_heating_at"))
        settle = timedelta(minutes=float(self.const("cooling_settle_min")))
        qualifies = (
            snap.available
            and not snap.heating
            and not snap.window_open
            and temp is not None
            and t_out is not None
            and (last_heat is None or now - last_heat >= settle)  # the radiator is still giving off heat just after
        )
        stretch = self._cooling
        if stretch is not None and qualifies and now - stretch.last_at <= timedelta(minutes=float(self.const("tally_max_gap_min"))):
            stretch.add(now, temp, t_out)
            if not stretch.gained_heat(float(self.const("cooling_gain_tolerance_c"))):
                return
        if stretch is not None:
            self._finish_cooling(stretch)
            self._cooling = None
        if qualifies:
            self._cooling = CoolingStretch.begin(now, temp, t_out)

    def _finish_cooling(self, stretch: CoolingStretch) -> None:
        k = stretch.result(
            min_hours=float(self.const("cooling_min_hours")),
            min_delta=float(self.const("cooling_min_delta_c")),
            min_drop=float(self.const("cooling_min_drop_c")),
        )
        if k is None or k <= 0:
            return
        samples = self.perf.setdefault("heat_loss", [])
        samples.append(
            {
                "at": stretch.last_at.isoformat(),
                "k": round(k, 5),
                "hours": round(stretch.hours, 2),
                "t_start": round(stretch.t_start, 2),
                "t_end": round(stretch.t_last, 2),
                "t_out": round(stretch.t_out, 2),
            }
        )
        del samples[:-HEAT_LOSS_KEPT]

    # ------------------------------------------------------------- read by the sensors

    def _judged_arrivals(self) -> list[dict[str, Any]]:
        """The warm-by blocks the sensors count: Hearth was running the room (D93) and was not only observing it (D89)."""
        return [a for a in self.perf.get("arrivals", []) if not a.get("observing") and not a.get("dormant")]

    def arrival_error(self) -> float | None:
        arrivals = self._judged_arrivals()
        return arrivals[-1]["error"] if arrivals else None

    def arrival_attrs(self) -> dict[str, Any]:
        now = dt_util.utcnow()
        arrivals = self._judged_arrivals()
        errors = recent(arrivals, now, 7, "error")
        tol = float(self.const("self_shortfall_min_c"))
        left_out = [a for a in self.perf.get("arrivals", []) if a.get("dormant") and not a.get("observing")]
        return {
            "mean_7d": mean_or_none(errors),
            "late_7d": sum(1 for e in errors if e >= tol),
            "early_7d": len(recent(arrivals, now, 7, "early_excess_min")),
            "blocks_7d": len(errors),
            "capped_7d": len([a for a in arrivals if a.get("capped") and recent([a], now, 7, "error")]),
            # D93: blocks that started while Hearth was not running the room (paused, window open, thermostat off)
            "not_judged_7d": len(recent(left_out, now, 7, "error")),
            "minutes_to_reach_7d": mean_or_none(recent(arrivals, now, 7, "reached_min")),
            "late_threshold": tol,
            "early_threshold_min": self.const("self_early_min_min"),
            "recent": arrivals[-10:],
        }

    def overshoot(self) -> float | None:
        values = [a for a in self._judged_arrivals() if a.get("overshoot") is not None]
        return values[-1]["overshoot"] if values else None

    def overshoot_attrs(self) -> dict[str, Any]:
        now = dt_util.utcnow()
        arrivals = self._judged_arrivals()
        return {
            "mean_7d": mean_or_none(recent(arrivals, now, 7, "overshoot")),
            "max_7d": max(recent(arrivals, now, 7, "overshoot"), default=None),
            "window_min": self.const("overshoot_window_min"),
            "tracking_block": (self.perf.get("tracking") or {}).get("key"),
            "tracking_reached_at": (self.perf.get("tracking") or {}).get("reached_at"),
        }

    def heat_loss(self) -> float | None:
        return heat_loss_rate(self.perf.get("heat_loss", []), int(self.const("heat_loss_median_of")))

    def heat_loss_attrs(self) -> dict[str, Any]:
        k = self.heat_loss()
        samples = self.perf.get("heat_loss", [])
        return {
            # the same figure in plainer units: degrees lost per hour with the room 20 C warmer than outside
            "c_per_hour_at_20c_difference": round(k * 20, 2) if k is not None else None,
            "samples": len(samples),
            "median_of": self.const("heat_loss_median_of"),
            "recent": samples[-5:],
            # only when the stretch began: its running values would rewrite the entity every evaluation (D83)
            "stretch_started_at": self._cooling.started_at.isoformat() if self._cooling else None,
        }

    def heating_per_degree_day(self) -> float | None:
        days = self.perf.get("days", [])
        return days[-1].get("per_degree_day") if days else None

    def heating_per_degree_day_attrs(self) -> dict[str, Any]:
        days = self.perf.get("days", [])
        values = [d["per_degree_day"] for d in days[-7:] if d.get("per_degree_day") is not None]
        return {
            "day": days[-1]["day"] if days else None,
            "mean_7d": mean_or_none(values),
            # finished days only: today's running totals would rewrite the entity every evaluation (D83)
            "degree_day_base": 15.5,
            "days": days[-7:],
        }


def _dt(value: Any) -> datetime | None:
    if not value:
        return None
    parsed = dt_util.parse_datetime(str(value))
    if parsed is not None and parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt_util.UTC)
    return parsed


def _minutes(start: datetime | None, end: datetime | None) -> float | None:
    if start is None or end is None:
        return None
    return round((end - start).total_seconds() / 60.0, 1)
