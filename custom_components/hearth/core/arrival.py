"""Expected arrival: what a paused room does for somebody who is on the way (D70 to D73).

Pure decision logic, no Home Assistant. The glue (`mech_arrival.py`) gives it the room's schedule, the ETA and the room's own
numbers and writes whatever it decides.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from .preheat import lead_minutes, preheat_start
from .schedule import BlockInstance, Schedule

# The block current at the ETA drives the room only when its preset is a warming one
WARM_PRESETS = ("comfort", "boost")

KIND_AT_ETA = "at_eta"  # the block in force at the ETA is comfort or boost: warm by the ETA
KIND_NEXT_BLOCK = "next_block"  # eco or frost at the ETA, a warm-by block follows: that block, as normal preheat would

# What `decide_arrival` says to do with a room
ACT_NONE = "none"  # the schedule has nothing for this arrival
ACT_WAIT = "wait"  # a plan exists, its start is still ahead
ACT_START = "start"  # begin the warm-up now
ACT_HOLD = "hold"  # already started: keep going, whatever the ETA does now

# What `off_thermostat_gate` says about a room whose plan is ready to act
GATE_GO = "go"  # carry on: plan, wait or start as normal
GATE_SKIP = "skip"  # the thermostat is off and the room's option does not allow turning it on: leave the room out


@dataclass(frozen=True)
class ArrivalRequest:
    """One `hearth.expect_arrival` call. A second call replaces the first."""

    eta: datetime
    set_at: datetime
    source: str | None = None
    rooms: tuple[str, ...] | None = None  # config entry ids; None = every room whose schedule switch is on
    hold_minutes: float | None = None  # None = each room's own `arrival_hold_min`

    def expires_for(self, room_hold_min: float) -> datetime:
        """When a room that started for this arrival lets go if nobody has come: the latest ETA plus its stay-warm time."""
        minutes = self.hold_minutes if self.hold_minutes is not None else room_hold_min
        return self.eta + timedelta(minutes=float(minutes))

    def to_dict(self) -> dict:
        return {
            "eta": self.eta.isoformat(),
            "set_at": self.set_at.isoformat(),
            "source": self.source,
            "rooms": list(self.rooms) if self.rooms is not None else None,
            "hold_minutes": self.hold_minutes,
        }

    @classmethod
    def from_dict(cls, data: dict | None) -> ArrivalRequest | None:
        if not data or not data.get("eta"):
            return None
        rooms = data.get("rooms")
        hold = data.get("hold_minutes")
        return cls(
            eta=datetime.fromisoformat(data["eta"]),
            set_at=datetime.fromisoformat(data.get("set_at") or data["eta"]),
            source=data.get("source"),
            rooms=tuple(rooms) if rooms is not None else None,
            hold_minutes=float(hold) if hold is not None else None,
        )


@dataclass(frozen=True)
class ArrivalPlan:
    """What a room would do for an arrival, and when it would start."""

    kind: str
    block: BlockInstance  # the block whose preset is applied
    preset: str
    warm_by: datetime  # when the room should be at temperature: the ETA, or the following block's start
    target: float
    deficit: float
    rate: float
    lead_min: float
    start: datetime  # warm_by - lead; may be in the past, which means start now
    release_at: datetime | None  # once the pause has ended, when the latch lets go to the schedule


def plan_arrival(
    schedule: Schedule,
    eta: datetime,
    tzinfo,
    *,
    current_temp: float | None,
    target_for: Callable[[BlockInstance, datetime], float | None],
    rate_for: Callable[[float, datetime], float],
    safety_factor: float,
    max_preheat_min: float,
    arrival_max_preheat_min: float | None = None,
) -> ArrivalPlan | None:
    """D70: plan a paused room as if the pause ended at `eta`.

    - The block in force at the ETA is comfort or boost: warm by the ETA.
    - It is eco or frost and a warm-by block follows: plan that block exactly as normal preheat would.
    - Neither: None. The schedule says the room is empty at that hour; a room wanted warm anyway is the caller's to
      ask for with a hold.

    `target_for(block, warm_by)` gives the preset's temperature (None when the room has no number for it) and
    `rate_for(target, warm_by)` the room's own warming rate in C/h. A following block's lead is capped at
    `max_preheat_min`, as its normal preheat would be. A warm-up for the ETA itself is capped at
    `arrival_max_preheat_min` when that is the longer of the two (D94): the daily limit is sized for a room coming off
    its night temperature, and a house that has been empty is colder than that. A start that is already past is returned
    as it is, for the caller to read as "start now".
    """
    if current_temp is None or schedule.is_empty:
        return None
    block = schedule.current(eta, tzinfo)
    if block is not None and block.preset in WARM_PRESETS:
        kind, warm_by = KIND_AT_ETA, eta
        following = schedule.next(block.start, tzinfo)
        release_at = following.start if following is not None else None
        if arrival_max_preheat_min is not None:
            max_preheat_min = max(max_preheat_min, arrival_max_preheat_min)
    else:
        following = schedule.next_warm_by(eta, tzinfo)
        if following is None:
            return None
        kind, block, warm_by = KIND_NEXT_BLOCK, following, following.start
        release_at = following.start
    target = target_for(block, warm_by)
    if target is None:
        return None
    deficit = target - current_temp
    rate = rate_for(target, warm_by)
    lead = lead_minutes(deficit, rate, safety_factor=safety_factor, max_preheat_min=max_preheat_min)
    return ArrivalPlan(kind, block, block.preset, warm_by, target, deficit, rate, lead, preheat_start(warm_by, lead), release_at)


def decide_arrival(plan: ArrivalPlan | None, latched: bool, now: datetime, expires: datetime) -> str:
    """D71: start, keep waiting, keep going or do nothing.

    A started room keeps going whatever the ETA does (a later ETA never un-starts it). A room not yet started starts
    when its plan's start has come, unless the stay-warm time after the ETA has already run out.
    """
    if latched:
        return ACT_HOLD
    if plan is None or now >= expires:
        return ACT_NONE
    return ACT_START if now >= plan.start else ACT_WAIT


def off_thermostat_gate(decision: str, thermostat_off: bool, turn_on: bool) -> str:
    """Owner ruling 2026-12-07 (D70): an arrival turns an off thermostat on only if the room's option says so.

    `decision` is what `decide_arrival` said. A room with nothing to do (ACT_NONE) or already started (ACT_HOLD) is not
    "skipped": only a room that would have waited for, or started, a warm-up is. Once somebody turns the thermostat on the
    gate opens by itself, because the caller asks again on every evaluation.
    """
    if decision in (ACT_WAIT, ACT_START) and thermostat_off and not turn_on:
        return GATE_SKIP
    return GATE_GO


def window_ends_warmup(option_on: bool, window_open: bool, vtherm_away: bool) -> bool:
    """Owner ruling 2026-12-07 (D71): with the room's option on, an open window ends a started warm-up.

    `vtherm_away` is a thermostat that is unavailable or not ready (D66): that is a transient dormancy and never ends it,
    in either setting, so it wins over a window reading that may just be stale.
    """
    return option_on and window_open and not vtherm_away


def resolve_eta(
    now: datetime,
    *,
    eta_minutes: float | None = None,
    arrive_at: datetime | None = None,
) -> datetime:
    """The absolute ETA from exactly one of the two ways of saying it."""
    if (eta_minutes is None) == (arrive_at is None):
        raise ValueError("Give exactly one of eta_minutes or arrive_at")
    if eta_minutes is not None:
        return now + timedelta(minutes=float(eta_minutes))
    return arrive_at  # type: ignore[return-value]


def resolve_moment(value, now: datetime, tzinfo) -> datetime:
    """A moment given as a datetime (naive means local) or a time of day (the next time the clock reads it)."""
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=tzinfo)
    local_now = now.astimezone(tzinfo)
    moment = datetime.combine(local_now.date(), value, tzinfo=tzinfo)
    return moment if moment >= local_now else moment + timedelta(days=1)
