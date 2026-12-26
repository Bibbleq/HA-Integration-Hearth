"""Expected arrival (D70 to D73) and the plumbing a started room shares with holds (D79).

`hearth.expect_arrival` tells Hearth somebody is on the way. A room that is dormant only because the house is paused
plans as if the pause ended at the ETA and, when its start comes, writes the block's preset (turning the thermostat on
first if it was off). That start is latched like D62, survives the pause ending (the D46 amendment) and, when nobody
arrives, is put back as it was found.

Everything a started arrival or hold needs to write goes through the helpers here (`_capture_restore`,
`_start_driven_preset`, `_restore_driven`), so the two behave the same way: the room is written to only when it starts
and when it is put back, never in between.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from homeassistant.components.climate import HVACMode
from homeassistant.core import CALLBACK_TYPE, callback
from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.util import dt as dt_util

from .const import (
    CONF_ARRIVAL_HOLD_MIN,
    CONF_ARRIVAL_TURN_ON,
    CONF_ARRIVAL_WINDOW_ENDS,
    DOMAIN,
    DORMANT_OFF,
    DORMANT_PAUSED,
    DORMANT_TRANSIENT,
    DORMANT_WINDOW,
    EVENT_ARRIVAL_EXPIRED,
    PRESET_NONE,
    SWITCH_PREHEAT,
    SWITCH_SCHEDULE,
)
from .core.arrival import (
    ACT_START,
    GATE_SKIP,
    ArrivalPlan,
    ArrivalRequest,
    decide_arrival,
    off_thermostat_gate,
    plan_arrival,
    window_ends_warmup,
)
from .core.hold import change_ends_hold
from .core.preheat import warming_rate
from .mech_hold import HoldMixin
from .mech_learning import STANDDOWN_TIMED_PRESET

_LOGGER = logging.getLogger(__name__)

# How long after a start that turned the thermostat on a still-"off" reading is the write landing, not the room being off
_HVAC_SETTLE_S = 120
# How long a start that turned the thermostat on and then failed to set the preset is remembered for the next try (D82)
_PENDING_RESTORE_MIN = 15


class ArrivalMixin(HoldMixin):
    """Arrival latch, the shared start and restore writes, and the wake-up timer for arrivals and holds."""

    arrival_plan: ArrivalPlan | None
    arrival_skipped: bool
    _driver_timer: CALLBACK_TYPE | None
    _driver_timer_at: datetime | None

    def _init_arrival(self) -> None:
        self.arrival_plan = None
        self.arrival_skipped = False  # an expected arrival that left this room alone because its thermostat is off (owner ruling 2026-12-07)
        self._driver_timer = None
        self._driver_timer_at = None
        self._reapply_owed = False  # a put-back of the driven preset that failed (D82)
        self._init_hold()

    # ------------------------------------------------------------- state

    @property
    def arr(self) -> dict[str, Any]:
        return self.mechanisms.setdefault("arrival", {})

    def _load_arrival_state(self) -> None:
        self._load_hold_state()

    def _dump_arrival_state(self) -> None:
        self._dump_hold_state()

    @property
    def arrival_latch(self) -> dict[str, Any] | None:
        return self.arr.get("latch") or None

    @property
    def arrival_preheating(self) -> bool:
        """True while a paused room is being warmed for an arrival (the dormant sensor's `arrival_preheat`)."""
        return self.arrival_latch is not None and self.dormant_reason == DORMANT_PAUSED

    @property
    def driving(self) -> bool:
        """An arrival latch or a started hold is holding the room's preset, so the schedule and the forecast skip stand aside."""
        return self.arrival_latch is not None or self.hold_started

    @property
    def paused_driving(self) -> bool:
        """The house is paused and Hearth is nevertheless acting here for an arrival or a hold (D70, D79)."""
        return self.driving and self.dormant_reason == DORMANT_PAUSED

    @property
    def _learn_dormant(self) -> bool:
        """Dormant as far as heating runs are concerned: a paused room being warmed on purpose is a clean run (D72)."""
        return self.dormant and not self.paused_driving

    def _global(self):
        return self.hass.data[DOMAIN]["global"]

    def _arrival_hold_min(self) -> float:
        return float(self.option(CONF_ARRIVAL_HOLD_MIN))

    @property
    def _turn_on_allowed(self) -> bool:
        """The room's `arrival_turn_on` option: may an arrival (or a hold in a paused house) turn an off thermostat on."""
        return bool(self.option(CONF_ARRIVAL_TURN_ON))

    @property
    def _window_ends_arrival(self) -> bool:
        """The room's `arrival_window_ends` option: does an open window end an arrival warm-up."""
        return bool(self.option(CONF_ARRIVAL_WINDOW_ENDS))

    def arrival_targeted(self, arrival: ArrivalRequest | None) -> bool:
        if arrival is None:
            return False
        if arrival.rooms is None:
            return self.switch(SWITCH_SCHEDULE)
        return self.entry_id in arrival.rooms

    def arrival_expires(self, arrival: ArrivalRequest) -> datetime:
        return arrival.expires_for(self._arrival_hold_min())

    def arrival_minutes_since_eta(self, now: datetime) -> float | None:
        """D72: minutes since the last ETA this room was told about, for attributing a bump just after it to the preheat."""
        eta = _dt(self.arr.get("last_eta"))
        if eta is None or now < eta:
            return None
        return (now - eta).total_seconds() / 60

    # ------------------------------------------------------------- what may be written

    def _underlying_dormancy(self) -> str | None:
        """Why the VTherm itself rules the room out, ignoring the house-wide pause (window, safety, off...)."""
        reason = self.snapshot.dormant_reason
        if reason is not None:
            return reason
        if not self.observing and not self.vtherm.has_preset_numbers(self.affected_presets):
            return "no_preset_entities"
        return None

    def _driver_blocked(
        self,
        *,
        paused: bool,
        starting: bool,
        started_at: datetime | None = None,
        now: datetime | None = None,
        window_wins: bool = False,
        turn_on: bool = True,
    ) -> str | None:
        """The reason an arrival or a hold may not act on the room right now, or None.

        An open window does not stop an arrival (D57: the VTherm keeps the requested preset, as for D62), but it does
        make a hold wait (`window_wins`, D79). A VTherm that is blinking does not end one (D66, though nothing can start
        while it is), and a thermostat that is off is turned on, but only in a paused house, where an away automation is
        the likely reason it is off, and only if the room's option allows it (`turn_on`: owner ruling 2026-12-07). Without
        it an off thermostat blocks the start, and the room waits until somebody turns it on.
        """
        under = self._underlying_dormancy()
        if under is None or (under == DORMANT_WINDOW and not window_wins):
            return None
        if under in DORMANT_TRANSIENT:
            return under if starting else None
        if under == DORMANT_OFF and paused:
            if starting:
                return None if turn_on else under
            if started_at is not None and now is not None and (now - started_at).total_seconds() < _HVAC_SETTLE_S:
                return None
        return under

    @property
    def _arrival_enabled(self) -> bool:
        """Arrival preheat needs the schedule and preheat mechanisms on, Hearth active and the room not observing (as D62)."""
        return self.enabled(SWITCH_SCHEDULE) and self.enabled(SWITCH_PREHEAT)

    # ------------------------------------------------------------- planning

    def _plan_arrival(self, arrival: ArrivalRequest) -> ArrivalPlan | None:
        safety = float(self.const("safety_factor")) * self.learned_safety_factor_multiplier()

        def target_for(inst, warm_by: datetime) -> float | None:
            target = self.preheat_target_for(inst.preset)
            if target is None:
                return None
            discount, _t_out = self._preheat_adjustments(warm_by)
            return target - discount

        def rate_for(target: float, warm_by: datetime) -> float:
            _discount, t_out = self._preheat_adjustments(warm_by)
            return warming_rate(
                self.warming_model,
                target,
                t_out,
                min_runs=int(self.const("min_learning_runs")),
                default_rate=float(self.const("default_rate")),
                rate_min=float(self.const("rate_min")),
                rate_max=float(self.const("rate_max")),
                early_min_runs=int(self.const("early_rate_min_runs")),
            )[0]

        return plan_arrival(
            self.schedule_model,
            arrival.eta,
            self.tz,
            current_temp=self.snapshot.current_temp,
            target_for=target_for,
            rate_for=rate_for,
            safety_factor=safety,
            max_preheat_min=float(self.const("max_preheat_min")),
            arrival_max_preheat_min=float(self.const("arrival_max_preheat_min")),
        )

    # ------------------------------------------------------------- evaluation

    async def _evaluate_drivers(self, now: datetime) -> None:
        """Run before skip, setback and the schedule: they stand aside for whatever this leaves driving the room."""
        self._track_missed_block(now)
        await self._evaluate_hold(now)
        await self._evaluate_arrival(now)
        self._reapply_driven = self._reapply_owed  # asked for once: a room that could not take it is left to the VTherm's own restore (a write that failed is still owed, D82)
        self._reapply_owed = False
        self._arm_driver_timer(now)

    async def _evaluate_arrival(self, now: datetime) -> None:
        arrival = self._global().arrival
        paused = self.dormant_reason == DORMANT_PAUSED
        targeted = self.arrival_targeted(arrival)
        self.arrival_plan = None
        self.arrival_skipped = False
        if arrival is None:
            self.arr.pop("overridden", None)  # a person's change only counts against the arrival it was made during
        if targeted and arrival is not None:
            self.arr["last_eta"] = arrival.eta.isoformat()
            self._global().ensure_arrival_timer()
        if (latch := self.arrival_latch) is not None:
            await self._maintain_arrival_latch(now, arrival, targeted, paused, latch)
            return
        if arrival is None or not targeted or not paused or self.hold_started:
            return
        if self.arr.get("done_for") == arrival.set_at.isoformat():
            return  # this request already ended for the room (a person took over, or it was put back)
        if self.arr.get("overridden"):
            return  # a person took the room over while this arrival was live: the ETA being re-sent does not start it again
        if not self._arrival_enabled:
            return
        plan = self._plan_arrival(arrival)
        expires = self.arrival_expires(arrival)
        decision = decide_arrival(plan, False, now, expires)
        if off_thermostat_gate(decision, self._underlying_dormancy() == DORMANT_OFF, self._turn_on_allowed) == GATE_SKIP:
            self.arrival_skipped = True  # left alone: no plan, no call, no latch. It plans as normal once somebody turns the thermostat on
            return
        self.arrival_plan = plan
        if decision != ACT_START or plan is None:
            return
        blocked = self._driver_blocked(
            paused=True, starting=True, turn_on=self._turn_on_allowed, window_wins=self._window_ends_arrival
        )
        if blocked is not None:
            return
        await self._start_arrival(now, arrival, plan)

    async def _start_arrival(self, now: datetime, arrival: ArrivalRequest, plan: ArrivalPlan) -> None:
        restore = self._capture_restore(now)
        if not await self._start_driven_preset(now, plan.preset, "arrival", restore):
            return
        self.arr["latch"] = {
            "kind": plan.kind,
            "key": plan.block.key,
            "preset": plan.preset,
            "warm_by": plan.warm_by.isoformat(),
            "release_at": plan.release_at.isoformat() if plan.release_at else None,
            "started_at": now.isoformat(),
            "start_temp": self.snapshot.current_temp,
            "target": plan.target,
            "eta": arrival.eta.isoformat(),
            "restore": restore,
        }
        self._mark_settle("preheat", now)
        self._diagnostic(
            "arrival",
            f"Arrival preheat: {plan.preset} by {dt_util.as_local(plan.warm_by):%H:%M} (estimated {plan.lead_min:.0f} min)",
        )
        await self._evaluate_adaptive(now, False)  # the room was out of scope until now: bring the preset temperature up to date

    async def _maintain_arrival_latch(
        self, now: datetime, arrival: ArrivalRequest | None, targeted: bool, paused: bool, latch: dict[str, Any]
    ) -> None:
        reason: str | None = None
        put_back = False
        started = _dt(latch.get("started_at"))
        if self.hold_started:
            reason = "superseded"  # a hold took the room over (and its restore record with it)
        elif not self._arrival_enabled:
            reason = "switched_off"
        elif (blocked := self._driver_blocked(paused=paused, starting=False, started_at=started, now=now)) is not None:
            reason = blocked
        elif window_ends_warmup(self._window_ends_arrival, self.snapshot.window_open, self._put_back_waits()):
            # Owner ruling 2026-12-07: with the option on an open window ends the warm-up. Put back as found while the house
            # is paused (as every other end of a latch); a VTherm that is away never gets here (D66). `done_for` keeps it
            # from starting again for this arrival: only a new expect_arrival call plans it afresh, and `overridden` stays
            # a person's alone.
            reason, put_back = latch.get("ending") or "window", paused
        elif paused:
            ending = latch.get("ending")  # a put-back that is waiting for the VTherm: keeps the reason it began with
            if arrival is None or not targeted:
                reason, put_back = ending or "cancelled", True
            elif now >= self.arrival_expires(arrival):
                reason, put_back = ending or "expired", True
            elif ending:
                latch.pop("ending")  # the ETA was moved later while the VTherm was away: carry on
        elif self.standdown_active and self.standdown.cause != STANDDOWN_TIMED_PRESET:
            reason = "standdown"
        elif self.skip_active:
            reason = "skip"
        elif (release := _dt(latch.get("release_at"))) is not None and now >= release:
            reason = "released"
        if reason is None:
            await self._reassert_driven_preset(now, latch["preset"], "arrival")
            return
        if put_back and self._put_back_waits():
            self._defer_put_back(latch, reason, "arrival")
            return
        await self._end_arrival(now, reason, put_back=put_back, fire=put_back and (reason in ("expired", "window") or "ending" in latch))

    async def _end_arrival(self, now: datetime, reason: str, *, put_back: bool, fire: bool) -> None:
        """End the latch. `put_back` writes the recorded preset back; `fire` announces it (expiry and cancel while paused)."""
        latch = self.arr.pop("latch", None)
        if latch is None:
            return
        arrival = self._global().arrival
        if arrival is not None:
            self.arr["done_for"] = arrival.set_at.isoformat()
        restored = False
        if put_back:
            restored, owed = await self._restore_driven(now, latch["restore"], latch["preset"], "arrival")
            if owed:
                # D82: the put-back did not go through. The latch stays, marked as ending, so the next evaluation tries again
                # (as when the VTherm is away); nothing is announced until the room is back.
                latch.setdefault("ending", reason)
                self.arr["latch"] = latch
                self._schedule_save()
                return
        self.sched.pop("applied_key", None)  # the schedule applies whatever block is current, at once
        self.sched["preheat_changed_at"] = now.isoformat()
        self._mark_settle("preheat", now)
        started = _dt(latch.get("started_at"))
        since = f", running since {dt_util.as_local(started):%H:%M}" if started else ""
        self._diagnostic("arrival", f"Arrival preheat ended: {reason}{since}")
        if fire:
            self._fire_driver_event(reason, "arrival", restored)
        self._schedule_save()

    async def async_release_arrival(self, reason: str) -> None:
        """`hearth.cancel_arrival` (and a changed list of rooms): a started room goes back to what it found when the house is
        still paused, and simply lets go to its schedule when the pause has already ended."""
        if self.arrival_latch is None:
            return
        paused = self.dormant_reason == DORMANT_PAUSED
        if paused and self._put_back_waits():
            self._defer_put_back(self.arrival_latch, reason, "arrival")
            return
        await self._end_arrival(dt_util.utcnow(), reason, put_back=paused, fire=paused and reason == "cancelled")

    def _drop_arrival_latch(self, now: datetime, reason: str) -> None:
        """End the latch without writing anything: a person (or an automation) has taken the room over."""
        latch = self.arr.pop("latch", None)
        if latch is None:
            return
        arrival = self._global().arrival
        if arrival is not None:
            self.arr["done_for"] = arrival.set_at.isoformat()
        if reason == "override":
            self.arr["overridden"] = True  # kept until the arrival ends (no arrival live: see _evaluate_arrival), not just for this call's set_at
        self.sched.pop("applied_key", None)
        self.sched["preheat_changed_at"] = now.isoformat()
        self._mark_settle("preheat", now)
        self._diagnostic("arrival", f"Arrival preheat ended: {reason}")

    # ------------------------------------------------------------- a put-back that has to wait

    def _put_back_waits(self) -> bool:
        """D66: the VTherm is unavailable or not ready (a reload, a dropped connection). Nothing can be written to it, and
        forgetting the latch or hold now would leave the room on the preset Hearth set, for good."""
        return self._underlying_dormancy() in DORMANT_TRANSIENT

    def _defer_put_back(self, record: dict[str, Any], why: str, source: str) -> None:
        """Keep the latch or hold, marked as ending, until the VTherm is back: it is put back and announced then, once.

        The mark is persisted with the record, so a restart in this state carries on. The first reason stands.
        """
        if "ending" in record:
            return
        record["ending"] = why
        self._diagnostic(source, f"Put-back waits for the thermostat to come back ({why})")
        self._schedule_save()

    # ------------------------------------------------------------- shared writes

    def _capture_restore(self, now: datetime) -> dict[str, Any]:
        pending = self.arr.get("pending_restore")
        if pending is not None:
            # A start that turned the thermostat on and then failed to set the preset: what it found is still what to put
            # back. Only while that attempt is recent; after that something else has taken the room (D82).
            at = _dt(pending.get("at"))
            if at is not None and now - at <= timedelta(minutes=_PENDING_RESTORE_MIN):
                return dict(pending)
            self.arr.pop("pending_restore", None)
        snap = self.snapshot
        if snap.preset is None:
            _LOGGER.debug("%s: the thermostat reports no preset: nothing to put back when this ends (target %s)", self.room_name, snap.target_temp)
        return {"preset": snap.preset, "hvac_mode": snap.hvac_mode, "target": snap.target_temp, "at": now.isoformat(), "hvac_set": False}

    async def _start_driven_preset(self, now: datetime, preset: str, reason: str, restore: dict[str, Any]) -> bool:
        """Turn the thermostat on if it was off, then set the preset (the 2026-10-11 incident: a preset on an off VTherm does nothing).

        False means the room is not started and the start is still owed (D82). If the thermostat was turned on and the
        preset then failed, that the thermostat was Hearth's to turn off again is remembered (`pending_restore`) for the
        next try, which finds it already on and would otherwise record it as found that way.
        """
        if self.snapshot.hvac_mode == HVACMode.OFF:
            if not await self.async_set_hvac_mode(HVACMode.HEAT, now, f"{reason}_hvac"):
                return False
            restore["hvac_set"] = True
        if self.snapshot.preset != preset:
            if await self.async_set_preset(preset, now, reason):
                self.arr.pop("pending_restore", None)
                return True
            if restore.get("hvac_set"):
                self.arr["pending_restore"] = dict(restore)
            return False
        self.arr.pop("pending_restore", None)
        return True

    async def _restore_driven(self, now: datetime, restore: dict[str, Any], wrote: str, reason: str) -> tuple[bool, bool]:
        """Put the room back as the arrival or hold found it, but only if it is still as Hearth left it (as setback does).

        Returns (wrote something, something is still owed). Each step is marked in `restore` when it has gone through, so a
        try after a failure does the steps that are left and not the ones that are done (D82).
        """
        snap = self.snapshot
        found = restore.get("preset")
        done = False
        owed = False
        if found and found != wrote and not restore.get("preset_back"):
            if snap.preset == wrote:
                if await self.async_set_preset(found, now, f"{reason}_restore"):
                    restore["preset_back"] = True
                    done = True
                else:
                    owed = True
            else:
                self._diagnostic(reason, f"Left the room as it is ({snap.preset}): not as Hearth set it ({wrote})")
        target = restore.get("target")
        if restore.get("preset_back") and found == PRESET_NONE and target is not None and not restore.get("target_back"):
            # A manual temperature has no preset to bring its target back: say it as well
            if await self.async_set_target(float(target), now, f"{reason}_restore"):
                restore["target_back"] = True
                done = True
            else:
                owed = True
        if restore.get("hvac_set") and restore.get("hvac_mode") == HVACMode.OFF and snap.hvac_mode == HVACMode.HEAT:
            if await self.async_set_hvac_mode(HVACMode.OFF, now, f"{reason}_hvac_restore"):
                restore["hvac_set"] = False
                done = True
            else:
                owed = True
        return done, owed

    def _fire_driver_event(self, reason: str, source: str, restored: bool) -> None:
        """`hearth_arrival_expired`: the room has gone back (or left it as found), so Home Assistant can re-run its away rules."""
        others = any(r is not self and r.driving for r in self.hass.data[DOMAIN]["rooms"].values())
        self.hass.bus.async_fire(
            EVENT_ARRIVAL_EXPIRED,
            {
                "room": self.room_name,
                "entry_id": self.entry_id,
                "vtherm": self.vtherm.entity_id,
                "source": source,
                "reason": reason,
                "restored": restored,
                "last": not others,
            },
        )
        self._global().note_arrival_event()

    # ------------------------------------------------------------- wake-ups

    def _driver_wakes(self, now: datetime) -> list[datetime]:
        wakes: list[datetime] = []
        arrival = self._global().arrival
        paused = self.dormant_reason == DORMANT_PAUSED
        latch = self.arrival_latch
        if latch is not None:
            if paused and arrival is not None:
                wakes.append(self.arrival_expires(arrival))
            elif not paused and (release := _dt(latch.get("release_at"))):
                wakes.append(release)
        elif self.arrival_plan is not None and arrival is not None:
            wakes += [self.arrival_plan.start, self.arrival_expires(arrival)]
        wakes += self._hold_wakes(now)
        return wakes

    def _arm_driver_timer(self, now: datetime) -> None:
        future = [w for w in self._driver_wakes(now) if w > now]
        if not future:
            self._stop_driver_timer()
            return
        at = min(future) + timedelta(seconds=1)
        if self._driver_timer_at == at:
            return
        self._stop_driver_timer()
        self._driver_timer_at = at
        self._driver_timer = async_track_point_in_utc_time(self.hass, self._on_driver_timer, dt_util.as_utc(at))

    def _stop_driver_timer(self) -> None:
        if self._driver_timer is not None:
            self._driver_timer()
            self._driver_timer = None
            self._driver_timer_at = None

    @callback
    def _on_driver_timer(self, _now) -> None:
        self._driver_timer = None
        self._driver_timer_at = None
        self.hass.async_create_task(self.async_evaluate("driver_timer"))

    # ------------------------------------------------------------- a change nobody asked Hearth for

    def _on_driver_external_change(self, now: datetime, origin: str) -> None:
        """A person took the room over while an arrival or a hold had it: they win and the instruction is over.

        Outside a pause any change stands Hearth down, which ends a latch on the next evaluation anyway. In a paused
        house only a person counts: an automation tidying a room the pause left alone is not taking over. A hold that has
        not started yet (waiting for its warm-by time, a window or an off thermostat) is ended by a person's change and by
        nothing else (owner ruling 2026-12-07, `core.hold.change_ends_hold`): their setting and stand-down stand, instead
        of the hold writing its preset over them when it starts.
        """
        hold = self.hold_state
        human = origin == "human"
        if hold is None and not self.driving:
            return
        if self.driving and not (human or not self.dormant):
            return  # in a paused house only a person counts; a waiting hold is never ended by anything else
        self._drop_arrival_latch(now, "override")  # nothing to do without a latch
        if hold is not None and change_ends_hold(self.hold_started, human, self.dormant):
            self._drop_hold(now, "override")


def _dt(value: str | None) -> datetime | None:
    if not value:
        return None
    parsed = dt_util.parse_datetime(value)
    if parsed is not None and parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt_util.UTC)
    return parsed
