"""Diagnostic sensors per room (spec section 7)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorEntityDescription, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfTemperature, UnitOfTime
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from .const import DOMAIN, SIGNAL_GLOBAL_UPDATE, SIGNAL_ROOM_UPDATE
from .core.preheat import rate_basis, slowest_room
from .entity import HearthEntity, PublishOnChange
from .room import HearthRoom


@dataclass(frozen=True, kw_only=True)
class HearthSensorDescription(SensorEntityDescription):
    value_fn: Callable[[HearthRoom], Any]
    attrs_fn: Callable[[HearthRoom], dict[str, Any]] | None = None


def _running_mean_attrs(room: HearthRoom) -> dict[str, Any]:
    rm = room.running_mean
    return {
        "t_rm_day": rm.t_rm_day,
        # D88: what the comfort offset uses (today's outdoor so far blended in); the state stays the day-by-day T_rm
        "t_rm_effective": round(v, 3) if (v := room.comfort_running_mean(dt_util.utcnow())) is not None else None,
        "seeded_at": rm.seeded_at,
        "seed_hold_active": room.seed_hold_active,
        "frozen": rm.frozen,
        "today_mean_so_far": round(rm.current.mean, 2) if rm.current and rm.current.mean is not None else None,
        "today_samples": rm.current.count if rm.current else 0,
        "daily_means": rm.history,
        "last_outdoor": room.last_outdoor,
        "outdoor_source": room.option("outdoor_sensor_entity_id") or room.vtherm.entity_id,
    }


def _comfort_attrs(room: HearthRoom) -> dict[str, Any]:
    c = room.comfort
    if c is None:
        return {}
    lo, hi = room.band
    return {
        "quantised": c.quantised,
        "offset_requested": round(c.offset_requested, 3),
        "offset_applied": round(c.offset_applied, 3),
        "raw_target": round(c.raw_target, 3),
        "held": c.held,
        "base_temp": room.option("base_comfort_temp"),
        "band_min": lo,
        "band_max": hi,
        "slope": room.number("adaptive_slope"),
        "max_offset": room.number("max_offset"),
        "t_ref": room.const("t_ref"),
        "affected_presets": room.affected_presets,
        "last_written": room.last_written,
        "last_write": room.last_write,
        "vtherm_comfort_temp": room.vtherm.preset_temp("comfort"),
        "adaptive_enabled": room.enabled("adaptive"),
        "observe_only": room.observing,
    }


PHASE1_SENSORS: tuple[HearthSensorDescription, ...] = (
    HearthSensorDescription(
        key="running_mean_outdoor",
        translation_key="running_mean_outdoor",
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        suggested_display_precision=2,
        icon="mdi:weather-partly-cloudy",
        value_fn=lambda r: r.running_mean.t_rm,
        attrs_fn=_running_mean_attrs,
    ),
    HearthSensorDescription(
        key="comfort_target",
        translation_key="comfort_target",
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        suggested_display_precision=2,
        icon="mdi:home-thermometer",
        value_fn=lambda r: r.comfort.target if r.comfort else None,
        attrs_fn=_comfort_attrs,
    ),
)


def _skip_status_attrs(room: HearthRoom) -> dict[str, Any]:
    skip = room.skip
    cache = room.forecast_cache()
    return {
        "reason": skip.get("aborted_reason") or skip.get("end_reason") or skip.get("reason") or skip.get("pending_reason"),
        "decided_date": skip.get("decided_date"),
        "decided_at": skip.get("decided_at"),
        "threshold": skip.get("threshold"),
        "forecast_high": skip.get("forecast_high"),
        "condition": skip.get("condition"),
        "previous_preset": skip.get("previous_preset"),
        "started_at": skip.get("started_at"),
        "ends_at": skip.get("ends_at"),
        "ended_at": skip.get("ended_at"),
        "indoor_at_start": skip.get("indoor_at_start"),
        "skip_enabled": room.enabled("skip"),
        "effective_threshold": room.effective_skip_threshold(),
        "forecast_fresh": room.forecast_fresh(dt_util.utcnow()),
        "forecast_fetched_at": cache.fetched_at.isoformat() if cache.fetched_at else None,
        "weather_entity": room.weather_entity_id,
    }


def _skip_preview_attrs(room: HearthRoom) -> dict[str, Any]:
    return dict(room.preview)


def _setback_attrs(room: HearthRoom) -> dict[str, Any]:
    sb = room.setback
    due = room.setback_restore_due_at
    return {
        "reason": sb.get("reason") or sb.get("pending_reason"),
        "decided_date": sb.get("decided_date"),
        "decided_at": sb.get("decided_at"),
        "coldest_morning_forecast": sb.get("coldest"),
        "forecast_coldest": sb.get("coldest"),
        "rate_used": sb.get("rate_used"),
        "rate_basis": sb.get("rate_basis"),
        "start_needed": sb.get("start_needed"),
        "warm_by_block": sb.get("warm_by_block"),
        "eco_chosen": sb.get("eco_chosen"),
        "raise_limited": sb.get("raise_limited"),
        "max_preheat_min_used": sb.get("max_preheat_min_used"),
        "cold_morning_threshold": room.number("cold_morning_threshold"),
        "eco_base": sb.get("eco_base"),
        "eco_target": sb.get("eco_target"),
        "applied_at": sb.get("applied_at"),
        "restore_due_at": due.isoformat() if due else None,
        "restored_at": sb.get("restored_at"),
        "restore_reason": sb.get("restore_reason"),
        "setback_enabled": room.enabled("setback"),
        "vtherm_eco_temp": room.vtherm.preset_temp("eco"),
    }


def _preview_state(room: HearthRoom) -> str:
    likely = room.preview.get("likely")
    if likely is None:
        return "unknown"
    return "likely" if likely else "unlikely"


PHASE2_SENSORS: tuple[HearthSensorDescription, ...] = (
    HearthSensorDescription(
        key="skip_status",
        translation_key="skip_status",
        device_class=SensorDeviceClass.ENUM,
        options=["idle", "preview", "active", "aborted"],
        icon="mdi:weather-sunny",
        value_fn=lambda r: r.skip_status,
        attrs_fn=_skip_status_attrs,
    ),
    HearthSensorDescription(
        key="skip_preview",
        translation_key="skip_preview",
        device_class=SensorDeviceClass.ENUM,
        options=["likely", "unlikely", "unknown"],
        icon="mdi:crystal-ball",
        value_fn=_preview_state,
        attrs_fn=_skip_preview_attrs,
    ),
    HearthSensorDescription(
        key="setback_status",
        translation_key="setback_status",
        device_class=SensorDeviceClass.ENUM,
        options=["idle", "active"],
        icon="mdi:weather-night",
        value_fn=lambda r: r.setback_status,
        attrs_fn=_setback_attrs,
    ),
)


def _warming_rate_attrs(room: HearthRoom) -> dict[str, Any]:
    model = room.warming_model
    rate, learned = room.current_warming_rate()
    run = room.heating_run
    min_runs = int(room.const("min_learning_runs"))
    return {
        "learned": learned,
        # D68: "fit" = the delta-aware model (min_runs or more), "median" = the observed rates alone, "default" = 1.0 C/h
        "basis": rate_basis(model, learned, min_runs),
        "a": model.a,
        "b": model.b,
        "evidence_count": model.n_runs,
        "min_runs": room.const("min_learning_runs"),
        "early_min_runs": room.const("early_rate_min_runs"),
        "default_rate": room.const("default_rate"),
        "rate_min": room.const("rate_min"),
        "rate_max": room.const("rate_max"),
        "outdoor": room.outdoor_temperature(),
        "vtherm_temperature_slope": room.snapshot.slope,
        "run_in_progress": run is not None,
        "run_started_at": run.started_at.isoformat() if run else None,
        "run_tainted": run.taint_reason if run and run.tainted else None,
        "recent_runs": [list(r) for r in model.runs[-5:]],
        **room.last_reset_attrs(),
    }


def _next_block_state(room: HearthRoom) -> str | None:
    now = dt_util.utcnow()
    if (hold := room.hold_attributes()) is not None and hold["started"]:
        return f"{hold['preset']} until {dt_util.as_local(dt_util.parse_datetime(hold['until'])):%H:%M} (hold)"  # D79
    if (latch := room.arrival_latch) is not None:
        return f"arrival preheat since {dt_util.as_local(dt_util.parse_datetime(latch['started_at'])):%H:%M}"  # D73
    nxt = room.next_block(now)
    if nxt is None:
        return None
    local_start = dt_util.as_local(nxt.start)
    when = local_start.strftime("%H:%M") if local_start.date() == dt_util.now().date() else local_start.strftime("%a %H:%M")
    plan = room.preheat_plan
    if nxt.block.warm_by and room.wants("preheat") and plan is not None and plan.block.key == nxt.key and plan.lead_min > 0:
        est = dt_util.as_local(plan.start).strftime("%H:%M")
        if plan.latched:
            return f"{nxt.preset} by {when}, preheating since {est}"
        return f"{nxt.preset} by {when}, preheat est. {est}{' (capped)' if plan.capped else ''}"
    if nxt.block.warm_by:
        return f"{nxt.preset} by {when}"
    return f"{nxt.preset} at {when}"


def _next_block_attrs(room: HearthRoom) -> dict[str, Any]:
    now = dt_util.utcnow()
    cur = room.current_block(now)
    nxt = room.next_block(now)
    plan = room.preheat_plan
    return {
        "observe_only": room.observing,
        "schedule_enabled": room.enabled("schedule"),
        "preheat_enabled": room.enabled("preheat"),
        "schedule_empty": room.schedule_model.is_empty,
        "current_preset": cur.preset if cur else None,
        "current_block_start": cur.start.isoformat() if cur else None,
        "current_block_skippable": cur.block.skippable if cur else None,
        "next_preset": nxt.preset if nxt else None,
        "next_block_at": nxt.start.isoformat() if nxt else None,
        "next_block_warm_by": nxt.block.warm_by if nxt else None,
        "next_block_skippable": nxt.block.skippable if nxt else None,
        "preheat_start": plan.start.isoformat() if plan else None,
        "preheat_running": room.preheat_latched,
        "preheat_changed_at": room.sched.get("preheat_changed_at"),  # last preheat start or end (D64, knob-boost automation)
        "preheat_lead_min": round(plan.lead_min, 1) if plan else None,
        "preheat_target": plan.target if plan else None,
        "preheat_deficit": round(plan.deficit, 2) if plan else None,
        "preheat_rate": round(plan.rate, 2) if plan else None,
        "preheat_rate_learned": plan.learned if plan else None,
        "preheat_outdoor_forecast": plan.t_out if plan else None,
        "preheat_solar_discount": plan.solar_discount if plan else None,
        # D86: why the lead is what it is
        "preheat_lead_min_uncapped": round(plan.lead_min_uncapped, 1) if plan else None,
        "preheat_capped": plan.capped if plan else None,
        "preheat_max_min": plan.max_preheat_min if plan else room.const("max_preheat_min"),
        "preheat_safety_factor": round(plan.safety_factor, 3) if plan else None,
        "preheat_rate_basis": rate_basis(room.warming_model, plan.learned, int(room.const("min_learning_runs"))) if plan else None,
        "preheat_rate_max": room.const("rate_max"),
        "preheat_latch_capped": (room.preheat_latch() or {}).get("capped"),
        "comfort_target": room.comfort.quantised if room.comfort else None,
        "applied_block": room.sched.get("applied_key"),
        "applied_by": room.sched.get("applied_by"),
        "schedule": room.schedule_model.to_dict(),
        "schedule_source": room.schedule_source,
        "source_entities": room.source_ids,
        "profile": room.profile_option,
        "profile_in_force": room.active_profile is not None,
        "source_blocked_reason": room.source_blocked_reason,
        "derived_at": room.derived_at.isoformat() if room.derived_at else None,
        **_arrival_attrs(room),
        "hold": room.hold_attributes(),  # D79
        "missed_block": room.missed_block_attributes(),  # D80
    }


def _arrival_attrs(room: HearthRoom) -> dict[str, Any]:
    """D73: the expected arrival as this room sees it."""
    arrival = room.hass.data[DOMAIN]["global"].arrival
    latch = room.arrival_latch
    plan = room.arrival_plan
    targeted = room.arrival_targeted(arrival)
    return {
        "arrival_eta": arrival.eta.isoformat() if arrival is not None and (targeted or latch) else None,
        "arrival_start": (latch["started_at"] if latch else (plan.start.isoformat() if plan else None)),
        "arrival_latched": latch is not None,
    }


PHASE3_SENSORS: tuple[HearthSensorDescription, ...] = (
    HearthSensorDescription(
        key="warming_rate",
        translation_key="warming_rate",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement="°C/h",
        suggested_display_precision=2,
        icon="mdi:speedometer",
        value_fn=lambda r: r.current_warming_rate()[0],
        attrs_fn=_warming_rate_attrs,
    ),
    HearthSensorDescription(
        key="next_block",
        translation_key="next_block",
        icon="mdi:calendar-clock",
        value_fn=_next_block_state,
        attrs_fn=_next_block_attrs,
    ),
)


def _standdown_state(room: HearthRoom) -> str:
    if room.standdown_active:
        return dt_util.as_local(room.standdown.until).isoformat()
    return "none"


def _standdown_attrs(room: HearthRoom) -> dict[str, Any]:
    sd = room.standdown
    active = room.standdown_active
    return {
        "active": active,
        "cause": sd.cause if active else None,
        "started_at": sd.started_at.isoformat() if active and sd.started_at else None,
        "until": sd.until.isoformat() if active and sd.until else None,
        "last_cause": sd.cause,
        "last_external_change": room.last_external_change,
        "last_origin": (room.last_external_change or {}).get("origin"),
        "learning_enabled": room.enabled("learning"),
        "timeout_min": room.const("standdown_timeout_min"),
        "recent_ignored_overrides": room.learning.get("ignored", [])[-5:],
        "last_override": room.learning.get("last_override"),
    }


def _learning_sensor(bucket: str) -> HearthSensorDescription:
    return HearthSensorDescription(
        key=f"learning_{bucket}",
        translation_key=f"learning_{bucket}",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
        icon="mdi:school-outline",
        value_fn=lambda r, b=bucket: round(r.ledger.buckets[b].mean, 3) if b in r.ledger.buckets else 0.0,
        attrs_fn=lambda r, b=bucket: r.learning_summary(b),
    )


def _schedule_hint_attrs(room: HearthRoom) -> dict[str, Any]:
    return {
        "suggestions": room.boost_suggestions(dt_util.utcnow()),
        "recent_boosts": room.learning.get("boost_events", [])[-10:],
        "window_days": room.const("boost_pattern_window_days"),
        "min_events": room.const("boost_pattern_min_events"),
    }


PHASE4_SENSORS: tuple[HearthSensorDescription, ...] = (
    HearthSensorDescription(
        key="standdown",
        translation_key="standdown",
        icon="mdi:hand-back-left",
        value_fn=_standdown_state,
        attrs_fn=_standdown_attrs,
    ),
    HearthSensorDescription(
        key="schedule_hint",
        translation_key="schedule_hint",
        icon="mdi:calendar-alert",
        value_fn=lambda r: len(r.boost_suggestions(dt_util.utcnow())),
        attrs_fn=_schedule_hint_attrs,
    ),
    _learning_sensor("preheat_shortfall"),
    _learning_sensor("slope_error"),
    _learning_sensor("skip_failure"),
    _learning_sensor("baseline_error"),
)


# D89: how well Hearth heats the room. Measurements with long-term statistics, so a week's trend is one graph.
PERFORMANCE_SENSORS: tuple[HearthSensorDescription, ...] = (
    HearthSensorDescription(
        key="arrival_error",
        translation_key="arrival_error",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        suggested_display_precision=1,
        icon="mdi:clock-alert-outline",
        value_fn=lambda r: r.arrival_error(),
        attrs_fn=lambda r: r.arrival_attrs(),
    ),
    HearthSensorDescription(
        key="overshoot",
        translation_key="overshoot",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        suggested_display_precision=1,
        icon="mdi:thermometer-chevron-up",
        value_fn=lambda r: r.overshoot(),
        attrs_fn=lambda r: r.overshoot_attrs(),
    ),
    HearthSensorDescription(
        key="heat_loss_rate",
        translation_key="heat_loss_rate",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement="1/h",
        suggested_display_precision=3,
        icon="mdi:home-thermometer-outline",
        value_fn=lambda r: r.heat_loss(),
        attrs_fn=lambda r: r.heat_loss_attrs(),
    ),
    HearthSensorDescription(
        key="heating_per_degree_day",
        translation_key="heating_per_degree_day",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement="min/DD",
        suggested_display_precision=0,
        icon="mdi:fire-circle",
        value_fn=lambda r: r.heating_per_degree_day(),
        attrs_fn=lambda r: r.heating_per_degree_day_attrs(),
    ),
)


def all_descriptions() -> tuple[HearthSensorDescription, ...]:
    return PHASE1_SENSORS + PHASE2_SENSORS + PHASE3_SENSORS + PHASE4_SENSORS + PERFORMANCE_SENSORS


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    room: HearthRoom = hass.data[DOMAIN]["rooms"][entry.entry_id]
    entities: list[SensorEntity] = [HearthSensor(room, description) for description in all_descriptions()]
    entities.append(TimeToComfortSensor(room))
    if hass.data[DOMAIN]["global"].owner_entry_id == entry.entry_id:
        entities.append(TimeToComfortMaxSensor(hass))  # one per house, owned like the global switches
    async_add_entities(entities)


class HearthSensor(HearthEntity, SensorEntity):
    """A read-only diagnostic."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    entity_description: HearthSensorDescription

    def __init__(self, room: HearthRoom, description: HearthSensorDescription) -> None:
        super().__init__(room, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> Any:
        return self.entity_description.value_fn(self.room)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if self.entity_description.attrs_fn is None:
            return None
        return self.entity_description.attrs_fn(self.room)


class TimeToComfortSensor(HearthEntity, SensorEntity):
    """sensor.hearth_<room>_time_to_comfort (D69): minutes until the room reaches its comfort target, at its own warming rate.

    The estimate is not capped at the preheat limit and is kept up to date while the house is paused or the room is
    dormant: it reads the room, it never writes to it.
    """

    _attr_device_class = SensorDeviceClass.DURATION
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfTime.MINUTES
    _attr_icon = "mdi:timer-sand"

    def __init__(self, room: HearthRoom) -> None:
        super().__init__(room, "time_to_comfort")

    @property
    def native_value(self) -> int | None:
        estimate = self.room.time_to_comfort()
        return None if estimate is None else round(estimate.minutes)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        estimate = self.room.time_to_comfort()
        if estimate is None:
            return {"target": None, "deficit": None, "rate": None, "basis": None, "capped_lead": None}
        return {
            "target": round(estimate.target, 2),
            "deficit": round(estimate.deficit, 2),
            "rate": round(estimate.rate, 2),
            "basis": estimate.basis,
            "capped_lead": round(estimate.capped_lead, 1),
        }


class TimeToComfortMaxSensor(PublishOnChange, SensorEntity):
    """sensor.hearth_time_to_comfort_max (D69): the largest time to comfort over the rooms Hearth drives, naming the room.

    Observing rooms are left out (Hearth is not heating them). One per house: the entry that owns the global switches
    adds it.
    """

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "time_to_comfort_max"
    _attr_unique_id = f"{DOMAIN}_global_time_to_comfort_max"
    _attr_device_class = SensorDeviceClass.DURATION
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfTime.MINUTES
    _attr_icon = "mdi:timer-sand"

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, "global")},
            name="Hearth",
            manufacturer="Hearth",
            model="Global controls",
        )

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(async_dispatcher_connect(self.hass, SIGNAL_ROOM_UPDATE, self._on_update))
        self.async_on_remove(async_dispatcher_connect(self.hass, SIGNAL_GLOBAL_UPDATE, self._on_update))

    @callback
    def _on_update(self, *_args: Any) -> None:
        self._publish_if_changed()  # every room's update comes here; it writes only if what it shows has changed (D83)

    def _slowest(self) -> tuple[str, float] | None:
        values: dict[str, float | None] = {}
        for room in self.hass.data[DOMAIN]["rooms"].values():
            if room.observing:
                continue
            estimate = room.time_to_comfort()
            values[room.room_name] = None if estimate is None else round(estimate.minutes)
        return slowest_room(values)

    @property
    def native_value(self) -> int | None:
        slowest = self._slowest()
        return None if slowest is None else int(slowest[1])

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        slowest = self._slowest()
        return {"room": slowest[0] if slowest else None}
