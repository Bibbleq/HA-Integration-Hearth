"""Setback depth (spec 4.3): shallower overnight eco before very cold mornings."""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from typing import Any

from homeassistant.util import dt as dt_util

from .const import (
    CONF_BAND_MAX,
    CONF_BEDTIME_DECISION_TIME,
    NUMBER_COLD_MORNING,
    PRESET_COMFORT,
    PRESET_ECO,
    SWITCH_SETBACK,
    TIER2_DEFAULTS,
)
from .core.forecast import decide_setback
from .core.preheat import warming_rate
from .mech_skip import _dt, local_at

_LOGGER = logging.getLogger(__name__)


class SetbackMixin:
    """Bedtime decision and morning restore. Mixed into HearthRoom."""

    @property
    def setback(self) -> dict[str, Any]:
        return self.mechanisms.setdefault("setback", {"active": False})

    def bedtime_decision_time(self, day: date) -> datetime:
        return local_at(day, self.option(CONF_BEDTIME_DECISION_TIME), TIER2_DEFAULTS[CONF_BEDTIME_DECISION_TIME])

    def setback_restore_time(self, night_of: date) -> datetime:
        return local_at(night_of + timedelta(days=1), self.const("setback_restore_time"), "09:00")

    def eco_ceiling(self) -> float:
        """Eco may never exceed band_max or the current comfort target."""
        ceiling = float(self.option(CONF_BAND_MAX))
        if self.comfort is not None:
            ceiling = min(ceiling, self.comfort.quantised)
        return ceiling

    async def _evaluate_setback(self, now: datetime) -> None:
        today = dt_util.as_local(now).date()
        sb = self.setback
        if sb.get("active"):
            await self._supervise_setback(now)
        elif sb.get("decided_date") != today.isoformat() and now >= self.bedtime_decision_time(today):
            await self._decide_setback(now, today)

    async def _decide_setback(self, now: datetime, today: date) -> None:
        sb = self.setback
        bedtime = self.bedtime_decision_time(today)
        late_window = timedelta(minutes=float(self.const("setback_late_decision_window_min")))
        if now > bedtime + late_window:
            sb.update({"decided_date": today.isoformat(), "decided_at": now.isoformat(), "reason": "missed"})
            return
        if not self.enabled(SWITCH_SETBACK) or self.dormant or self.standdown_active:
            reason = "disabled" if not self.enabled(SWITCH_SETBACK) else ("dormant" if self.dormant else "standdown")
            sb.update({"decided_date": today.isoformat(), "decided_at": now.isoformat(), "reason": reason})
            return
        tomorrow = today + timedelta(days=1)
        cache = self.forecast_cache()
        coldest = cache.coldest_between(
            local_at(tomorrow, self.const("forecast_morning_start"), "06:00"),
            local_at(tomorrow, self.const("forecast_morning_end"), "09:00"),
        )
        eco_base = self.vtherm.preset_temp(PRESET_ECO)
        sizing = self._setback_sizing(tomorrow, coldest)
        decision = decide_setback(
            forecast_fresh=self.forecast_fresh(now),
            coldest_morning=coldest,
            cold_morning_threshold=self.number(NUMBER_COLD_MORNING),
            eco_base=eco_base,
            max_raise=float(self.const("setback_max_raise")),
            fallback_raise=float(self.const("setback_fallback_raise")),
            ceiling=self.eco_ceiling(),
            step=float(self.const("quantise_step")),
            **sizing,
        )
        if decision.reason == "forecast_stale":
            sb["pending_reason"] = "forecast_stale"  # retry within the late window
            return
        decided = {
            "decided_date": today.isoformat(),
            "decided_at": now.isoformat(),
            "reason": decision.reason,
            "coldest": decision.coldest,
            "pending_reason": None,
            "rate_used": decision.rate_used,
            "rate_basis": decision.rate_basis,
            "start_needed": decision.start_needed,
            "warm_by_block": decision.warm_by_block,
            "eco_chosen": decision.eco_target,
            "raise_limited": decision.raise_limited,
            "max_preheat_min_used": decision.max_preheat_min_used,
        }
        if not decision.reduce:
            sb.update(decided)
            return
        lo = min(float(eco_base), self.eco_ceiling())
        wrote = await self.async_write_preset_temp(PRESET_ECO, decision.eco_target, lo, self.eco_ceiling(), now, "setback")
        if not wrote and self._write_failure_transient:
            # D82: not decided until the write has gone through, so the next evaluation inside the late window decides again.
            # A write that was refused (outside the band, no number) is decided as before: asking again would be refused again.
            sb["pending_reason"] = "write_failed"
            return
        sb.update(decided)
        if not wrote:
            return
        sb.update(
            {
                "active": True,
                "night_of": today.isoformat(),
                "eco_base": eco_base,
                "eco_target": decision.eco_target,
                "applied_at": now.isoformat(),
                "restored_at": None,
                "restore_reason": None,
            }
        )
        self._diagnostic("setback_start", f"Cold morning ({decision.coldest} C): eco raised {eco_base} -> {decision.eco_target}")

    def _setback_sizing(self, tomorrow: date, coldest: float | None) -> dict[str, Any]:
        """The inputs `decide_setback` sizes a raise from, built the way `_plan_preheat` builds a warm-up (D91): tomorrow's
        first warm-by block before the morning cutoff, its target less the solar discount, and the warming rate at the
        coldest forecast morning temperature. `learned` False means the fixed rule applies."""
        start = local_at(tomorrow, "00:00", "00:00")
        cutoff = datetime.combine(tomorrow, self._morning_cutoff(), tzinfo=self.tz)
        block = next((i for i in self.schedule_model.instances_between(start, cutoff, self.tz) if i.block.warm_by), None)
        target = self.preheat_target_for(block.preset) if block else None
        discount = 0.0
        if block is not None and target is not None:
            discount, _ = self._preheat_adjustments(block.start)
            target -= discount
        rate, learned = warming_rate(
            self.warming_model,
            target if target is not None else (self.preheat_target_for(PRESET_COMFORT) or 20.0),
            coldest,
            min_runs=int(self.const("min_learning_runs")),
            default_rate=float(self.const("default_rate")),
            rate_min=float(self.const("rate_min")),
            rate_max=float(self.const("rate_max")),
            early_min_runs=int(self.const("early_rate_min_runs")),
        )
        return {
            "learned": learned,
            "target": target if block is not None else None,
            "warm_by": block.start.isoformat() if block is not None else None,
            "rate": rate,
            "safety_factor": float(self.const("safety_factor")) * self.learned_safety_factor_multiplier(),
            "max_preheat_min": float(self.const("max_preheat_min")),
        }

    async def _supervise_setback(self, now: datetime) -> None:
        sb = self.setback
        night_of = date.fromisoformat(sb["night_of"])
        restore_at = self.setback_restore_time(night_of)
        if now >= restore_at:
            await self._restore_setback(now, "morning_recovery")
        elif not self.enabled(SWITCH_SETBACK):
            await self._restore_setback(now, "disabled")

    async def _restore_setback(self, now: datetime, reason: str) -> bool:
        """End the setback. True when it wrote the eco number back (False: someone changed eco since, or the write was refused; a write that failed leaves the setback active to try again)."""
        sb = self.setback
        wrote = False
        current = self.vtherm.preset_temp(PRESET_ECO)
        eco_base = sb.get("eco_base")
        eco_target = sb.get("eco_target")
        if current is not None and eco_base is not None and eco_target is not None and abs(current - float(eco_target)) < 0.01:
            lo = min(float(eco_base), self.eco_ceiling())
            wrote = await self.async_write_preset_temp(
                PRESET_ECO, float(eco_base), lo, max(lo, float(eco_target)), now, f"setback_restore_{reason}"
            )
            if not wrote and self._write_failure_transient:
                return False  # D82: the setback is not over while eco is still raised; the next evaluation restores it again
        else:
            reason = f"{reason}_left_as_is"  # someone changed eco since; leave theirs
        sb.update({"active": False, "restored_at": now.isoformat(), "restore_reason": reason})
        self._diagnostic("setback_end", f"Setback restored: {reason}")
        return wrote

    @property
    def setback_status(self) -> str:
        return "active" if self.setback.get("active") else "idle"

    @property
    def setback_restore_due_at(self) -> datetime | None:
        sb = self.setback
        if not sb.get("active"):
            return None
        return self.setback_restore_time(date.fromisoformat(sb["night_of"]))


__all__ = ["SetbackMixin", "_dt"]
