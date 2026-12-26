"""Holds (D79) and the missed-block signal (D80).

`hearth.hold` keeps rooms on a preset until a set time, optionally warm by a set time. Hearth follows the instruction and
forgets it: it is never learnt from, schedule blocks that would start inside it are skipped, and it acts in a paused house
and survives the pause ending. A boost, by contrast, stays a signal Hearth learns from (D60).

The missed block is the one thing the pause leaves behind that an automation may want: the warm-by block that ended while
nobody was home. Hearth reports it and does nothing about it.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from homeassistant.exceptions import ServiceValidationError
from homeassistant.util import dt as dt_util

from .const import DORMANT_PAUSED, DORMANT_WINDOW, EVENT_HOLD_ENDED
from .core.hold import HoldWindow, hold_start, resolve_hold
from .core.missed import MissedBlock, update_missed
from .core.preheat import lead_minutes, warming_rate
from .core.schedule import VALID_PRESETS
from .mech_learning import STANDDOWN_TIMED_PRESET

_LOGGER = logging.getLogger(__name__)


class HoldMixin:
    """The hold, and the missed block. Mixed into HearthRoom through ArrivalMixin."""

    missed_block: MissedBlock | None
    _reapply_driven: bool
    _reapply_owed: bool

    def _init_hold(self) -> None:
        self.missed_block = None
        self._reapply_driven = False  # set when Hearth must put back what it is driving (the Scheduler or a VTherm restore wrote over it)

    # ------------------------------------------------------------- state

    @property
    def hold_state(self) -> dict[str, Any] | None:
        return self.mechanisms.get("hold") or None

    @property
    def hold_started(self) -> bool:
        hold = self.hold_state
        return bool(hold and hold.get("started_at"))

    @property
    def missed_state(self) -> dict[str, Any]:
        return self.mechanisms.setdefault("missed", {})

    def _load_hold_state(self) -> None:
        self.missed_block = MissedBlock.from_dict(self.mechanisms.get("missed", {}).get("block"))

    def _dump_hold_state(self) -> None:
        state = self.mechanisms.setdefault("missed", {})
        state["block"] = self.missed_block.to_dict() if self.missed_block else None
        if self.mechanisms.get("hold") is None:
            self.mechanisms.pop("hold", None)

    def hold_attributes(self) -> dict[str, Any] | None:
        hold = self.hold_state
        if hold is None:
            return None
        return {
            "preset": hold["preset"],
            "warm_by": hold.get("warm_by"),
            "until": hold["until"],
            "reason": hold.get("reason"),
            "started": bool(hold.get("started_at")),
        }

    def _hold_window(self, hold: dict[str, Any]) -> HoldWindow:
        return HoldWindow(until=_dt(hold["until"]), warm_by=_dt(hold.get("warm_by")))

    # ------------------------------------------------------------- evaluation

    async def _evaluate_hold(self, now: datetime) -> None:
        hold = self.hold_state
        if hold is None:
            return
        window = self._hold_window(hold)
        paused = self.dormant_reason == DORMANT_PAUSED
        started = bool(hold.get("started_at"))
        if now >= window.until or hold.get("ending"):  # "ending": cleared or run out while the VTherm was away; the put-back goes now if it can
            await self._end_hold(now, "expired")
            return
        if not self.global_active or self.observing:
            return  # Hearth is not in charge of the room: the hold waits and still ends at its own time
        began = _dt(hold.get("started_at"))
        blocked = self._driver_blocked(
            paused=paused, starting=not started, started_at=began, now=now, window_wins=True, turn_on=self._turn_on_allowed
        )
        if started:
            if not paused and self.standdown_active and self.standdown.cause != STANDDOWN_TIMED_PRESET:
                self._drop_hold(now, "override")  # somebody (or an automation) changed the room: it is theirs
            elif blocked is not None:
                hold["suspended"] = True
            elif hold.get("suspended"):
                # back from safety or a window: the preset it had to give up. Still suspended, and so still owed, if the write fails (D82)
                if self.snapshot.preset == hold["preset"] or await self.async_set_preset(hold["preset"], now, "hold"):
                    hold.pop("suspended", None)
            else:
                await self._reassert_driven_preset(now, hold["preset"], "hold")
            return
        if blocked is not None:
            return
        lead = self._hold_lead_min(hold["preset"], window)
        if now >= hold_start(window, lead, now):
            await self._start_hold(now, hold)

    def _hold_lead_min(self, preset: str, window: HoldWindow) -> float:
        """The room's own lead to the hold's preset, as preheat works it out. 0 when the hold starts at once."""
        if window.warm_by is None:
            return 0.0
        target = self.preheat_target_for(preset)
        current = self.snapshot.current_temp
        if target is None or current is None:
            return 0.0
        discount, t_out = self._preheat_adjustments(window.warm_by)
        target -= discount
        rate, _learned = warming_rate(
            self.warming_model,
            target,
            t_out,
            min_runs=int(self.const("min_learning_runs")),
            default_rate=float(self.const("default_rate")),
            rate_min=float(self.const("rate_min")),
            rate_max=float(self.const("rate_max")),
            early_min_runs=int(self.const("early_rate_min_runs")),
        )
        safety = float(self.const("safety_factor")) * self.learned_safety_factor_multiplier()
        # D94: a hold's warm-by time is a one-off, known ahead, like an arrival: the longer of the two limits
        limit = max(float(self.const("max_preheat_min")), float(self.const("arrival_max_preheat_min")))
        return lead_minutes(target - current, rate, safety_factor=safety, max_preheat_min=limit)

    async def _start_hold(self, now: datetime, hold: dict[str, Any]) -> None:
        restore = hold.get("restore")
        latch = self.arrival_latch
        if latch is not None:
            restore = latch["restore"]  # the arrival found the room first; that is what to put back
        if restore is None:
            restore = self._capture_restore(now)
        if not await self._start_driven_preset(now, hold["preset"], "hold", restore):
            return  # owed (D82): the arrival's latch, if any, still has the room and the hold starts on a later evaluation
        if latch is not None:
            self._drop_arrival_latch(now, "superseded")
        self.standdown.clear()  # an explicit instruction: an earlier stand-down does not outrank it
        if self.skip_active:
            # An explicit instruction outranks the forecast skip. Left running, the schedule would stand aside for it when the hold
            # ends (the room stuck on the hold's preset) and its own end would write the block's preset over an eco hold.
            await self._end_skip(now, "hold", restore=False)
        hold.pop("carried_preset", None)
        hold.update({"started_at": now.isoformat(), "restore": restore, "suspended": False})
        self.sched["applied_key"] = f"hold:{hold['set_at']}"
        self._mark_settle("preheat", now)
        self._diagnostic("hold", f"Hold started: {hold['preset']} until {dt_util.as_local(_dt(hold['until'])):%H:%M}")
        await self._evaluate_adaptive(now, False)

    async def _reassert_driven_preset(self, now: datetime, preset: str, reason: str) -> None:
        """Put the preset an arrival or a hold is driving back after something that is not a person wrote over it.

        `_reapply_driven` is set by the paths that already read a change as not anyone's decision (a Scheduler slot firing
        under D48, a VTherm restoring itself under D55, a boost ending): the schedule does the same for its own block by
        forgetting `applied_key`, but it stands aside while a room is driving, so the room would stay on the wrong preset
        while `next_block` still reported the hold. A person's change never gets here: it ends the hold or latch first (D47).
        """
        if not self._reapply_driven or self.snapshot.preset == preset:
            return
        under = self._underlying_dormancy()
        if (under is not None and under != DORMANT_WINDOW) or (self.dormant and self.dormant_reason not in (DORMANT_PAUSED, DORMANT_WINDOW)):
            return  # unavailable, off, safety...: nothing to write to, and the VTherm's own restore (D55) asks again when it is back
        if not await self.async_set_preset(preset, now, reason):
            self._reapply_owed = True  # D82: asked for again on the next evaluation, not given up after one try

    # ------------------------------------------------------------- ending

    def _drop_hold(self, now: datetime, why: str) -> None:
        """End the hold without writing anything (a person took the room over, or a new hold carries on from it)."""
        hold = self.mechanisms.pop("hold", None)
        if hold is None:
            return
        self.sched.pop("applied_key", None)
        self._mark_settle("preheat", now)
        self._diagnostic("hold", f"Hold ended: {why}")
        self._fire_hold_ended(why)

    async def _end_hold(self, now: datetime, why: str) -> None:
        """expired or cleared: while the house is still paused the room goes back to what the hold found and Home
        Assistant is told; otherwise the schedule applies whatever block is current."""
        hold = self.hold_state
        if hold is None:
            return
        paused = self.dormant_reason == DORMANT_PAUSED
        if paused and hold.get("restore") is not None and self._put_back_waits() and not self.observing and self.global_active:
            if hold.get("started_at") or hold.get("carried_preset") is not None:
                self._defer_put_back(hold, why, "hold")  # the VTherm is away: keep the hold until it can be put back
                return
        why = hold.get("ending") or why
        self.mechanisms.pop("hold", None)
        restored = False
        # What Hearth left the room on: this hold's preset once it has started, else the preset of the hold it replaced
        # (a replacement that is still waiting carries that hold's restore record, and the room is still on its preset).
        wrote = hold["preset"] if hold.get("started_at") else hold.get("carried_preset")
        put_back = paused and hold.get("restore") is not None and wrote is not None
        if put_back and self._driver_blocked(paused=True, starting=False, window_wins=True) is None and not self.observing and self.global_active:
            restored, owed = await self._restore_driven(now, hold["restore"], wrote, "hold")
            if owed:
                # D82: the put-back did not go through. The hold stays, marked as ending, and goes again on the next evaluation.
                hold["ending"] = why
                self.mechanisms["hold"] = hold
                self._schedule_save()
                return
        self.sched.pop("applied_key", None)
        self._mark_settle("preheat", now)
        self._diagnostic("hold", f"Hold ended: {why}")
        self._fire_hold_ended(why)
        if put_back:
            self._fire_driver_event(why, "hold", restored)
        self._schedule_save()

    def _fire_hold_ended(self, why: str) -> None:
        self.hass.bus.async_fire(
            EVENT_HOLD_ENDED,
            {"room": self.room_name, "entry_id": self.entry_id, "vtherm": self.vtherm.entity_id, "why": why},
        )

    def _hold_wakes(self, now: datetime) -> list[datetime]:
        hold = self.hold_state
        if hold is None:
            return []
        window = self._hold_window(hold)
        wakes = [window.until]
        if not hold.get("started_at") and window.warm_by is not None:
            wakes.append(hold_start(window, self._hold_lead_min(hold["preset"], window), now))
        return wakes

    # ------------------------------------------------------------- services

    async def async_service_hold(
        self,
        preset: str,
        until: datetime | None,
        minutes: float | None,
        warm_by: datetime | None,
        reason: str | None,
    ) -> None:
        now = dt_util.utcnow()
        if self.observing:
            self._diagnostic("hold", "Observe only: no hold made, Hearth is not controlling this room")
            return
        if preset not in VALID_PRESETS:
            raise ServiceValidationError(f"Unknown preset {preset!r}; expected one of {', '.join(VALID_PRESETS)}")
        try:
            window = resolve_hold(now, until=until, minutes=minutes, warm_by=warm_by)
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err
        new = {
            "preset": preset,
            "until": window.until.isoformat(),
            "warm_by": window.warm_by.isoformat() if window.warm_by else None,
            "reason": reason,
            "set_at": now.isoformat(),
            "started_at": None,
            "restore": None,
        }
        old = self.hold_state
        if old is not None:
            carried = old["preset"] if old.get("started_at") else old.get("carried_preset")  # what the room is still on from an earlier call
            if carried is not None and old.get("restore") is not None and self.dormant_reason == DORMANT_PAUSED:
                new["restore"] = old["restore"]  # still what the room looked like before any hold: keep it for the new one
                new["carried_preset"] = carried  # and the room stays on this until the new hold starts or ends
            self._drop_hold(now, "replaced")
        self.mechanisms["hold"] = new
        self._schedule_save()
        await self.async_evaluate("hold")

    async def async_service_clear_hold(self) -> None:
        if self.hold_state is None:
            return
        await self._end_hold(dt_util.utcnow(), "cleared")
        await self.async_evaluate("hold_cleared")

    # ------------------------------------------------------------- missed block (D80)

    def _track_missed_block(self, now: datetime) -> None:
        """Watch the stretch between evaluations: a warm-by block that ends while the house is paused is the missed block."""
        state = self.missed_state
        paused = self.global_active and self.global_paused
        checked = _dt(state.get("checked_to"))
        schedule = self.schedule_model
        if schedule.is_empty:
            state["checked_to"] = now.isoformat() if paused else None
            self.missed_block = None
            return
        if paused:
            self.missed_block = update_missed(self.missed_block, schedule, self.tz, checked_to=checked or now, now=now, paused=True)
            state["checked_to"] = now.isoformat()
        elif checked is not None:  # the pause has just ended: look at the stretch up to now
            self.missed_block = update_missed(self.missed_block, schedule, self.tz, checked_to=checked, now=now, paused=True)
            state["checked_to"] = None
        else:
            self.missed_block = update_missed(self.missed_block, schedule, self.tz, checked_to=now, now=now, paused=False)

    def missed_block_attributes(self) -> dict[str, Any] | None:
        return self.missed_block.to_dict() if self.missed_block else None


def _dt(value: str | None) -> datetime | None:
    if not value:
        return None
    parsed = dt_util.parse_datetime(value)
    if parsed is not None and parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt_util.UTC)
    return parsed
