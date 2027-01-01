"""D70 to D73: expected arrival. A paused room plans as if the pause ended at the ETA, starts in time, keeps its start
through the pause ending, and goes back to what it found when nobody arrives."""

from __future__ import annotations

import logging
from datetime import timedelta

import pytest
from homeassistant.const import EVENT_CALL_SERVICE
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_capture_events, async_mock_service

from custom_components.hearth.const import CONF_ARRIVAL_HOLD_MIN, CONF_ARRIVAL_TURN_ON, CONF_ARRIVAL_WINDOW_ENDS, DOMAIN
from custom_components.hearth.hearth_call import PARENT_CONTEXT_ID

from .conftest import ECO_NUMBER, VTHERM, make_entry, seed_store, set_numbers, set_vtherm, setup_room, vtherm_attrs
from .test_forecast_skip import local
from .test_house_settings import seed_global
from .test_pause_and_origin import PAUSED, human, toggle
from .test_profiles import live_room as scheduler_room
from .test_profiles import preset_calls
from .test_schedule import opts, tick
from .test_scheduler_source import WEEKDAY_ID, WEEKEND_ID, env  # noqa: F401  (env is a fixture)
from .test_startup import initialising

NEXT = "sensor.hearth_living_room_next_block"
DORMANT = "binary_sensor.hearth_living_room_dormant"
EXPECTED = "binary_sensor.hearth_arrival_expected"
BEDROOM = "climate.bedroom"
LIVE = {"schedule": True, "preheat": True, "adaptive": False}
TURN_ON = {CONF_ARRIVAL_TURN_ON: True}  # the per-room option that lets an arrival (or a hold) turn an off thermostat on


def same(attr, moment) -> bool:
    """A state attribute holds an ISO string (UTC): compare it as a moment."""
    return attr is not None and dt_util.parse_datetime(attr) == moment


def presets(services, entity: str = VTHERM) -> list[str]:
    return [c.data["preset_mode"] for c in services["set_preset"] if c.data["entity_id"] == entity]


async def expect(hass: HomeAssistant, **data) -> None:
    await hass.services.async_call(DOMAIN, "expect_arrival", data, blocking=True)
    await hass.async_block_till_done()


async def cancel(hass: HomeAssistant) -> None:
    await hass.services.async_call(DOMAIN, "cancel_arrival", {}, blocking=True)
    await hass.async_block_till_done()


@pytest.fixture
def hvac(hass: HomeAssistant, services):
    """climate.set_hvac_mode as well, recorded in the same list as the preset calls so order can be checked."""
    return async_mock_service(hass, "climate", "set_hvac_mode")


@pytest.fixture
def temps(hass: HomeAssistant, services):
    """climate.set_temperature: what putting a manual setpoint back calls."""
    return async_mock_service(hass, "climate", "set_temperature")


async def paused_room(
    hass, hass_storage, services, freezer, *, at=(15, 0), settings=None, state="heat", comfort=20.5, entry_options=None, **vtherm
):
    today = dt_util.start_of_local_day()
    await tick(hass, freezer, local(today, *at))
    seed_store(hass_storage, t_rm=10.0, settings={**LIVE, **(settings or {})})
    set_vtherm(hass, state, **{"preset": "eco", "current": 18.0, "target": 15.0, "outdoor": 5.0, **vtherm})
    set_numbers(hass, comfort=comfort)
    room = await setup_room(hass, make_entry(options={**opts(), **(entry_options or {})}))
    await toggle(hass, PAUSED, True)
    services["set_preset"].clear()
    services["set_value"].clear()
    return today, room


# ---------------------------------------------------------------- a paused room with an arrival


async def test_a_paused_room_starts_for_an_arrival_in_time_and_writes_only_preset_and_adaptive(
    hass: HomeAssistant, hass_storage, services, hvac, freezer
) -> None:
    """ETA 21:00 sits in the 17:00 comfort block: warm by 21:00. 2.5 C at the default 1 C/h is held to the cap, with the
    arrival limit (D94) set down to the ordinary 120 minutes."""
    seed_global(hass_storage, {"arrival_max_preheat_min": 120})
    today, room = await paused_room(hass, hass_storage, services, freezer, settings={"adaptive": True, "skip": True, "setback": True}, comfort=20.0)
    room.last_written.clear()  # the adaptive target moved while the room was paused: it is written once the room is started
    await expect(hass, eta_minutes=360, source="eta")
    assert hass.states.get(EXPECTED).state == "on"
    assert room.arrival_plan.start == local(today, 19, 0) and room.arrival_plan.kind == "at_eta"
    attrs = hass.states.get(NEXT).attributes
    assert same(attrs["arrival_eta"], local(today, 21, 0)) and same(attrs["arrival_start"], local(today, 19, 0))
    assert attrs["arrival_latched"] is False
    waiting = hass.states.get(EXPECTED).attributes
    assert waiting["rooms_started"] == [] and [w["room"] for w in waiting["rooms_waiting"]] == ["Living Room"]
    assert same(waiting["rooms_waiting"][0]["start"], local(today, 19, 0))
    assert same(waiting["eta"], local(today, 21, 0)) and waiting["source"] == "eta"
    assert same(waiting["expires"], local(today, 22, 0))
    await tick(hass, freezer, local(today, 18, 59))
    assert services["set_preset"] == [] and services["set_value"] == []  # paused: nothing until the start
    await tick(hass, freezer, local(today, 19, 0, 10))
    assert presets(services) == ["comfort"]
    assert [c.data["entity_id"] for c in services["set_value"]] == ["number.living_room_preset_comfort_temp"]  # adaptive keeps up
    assert not hvac  # it was already on
    assert room.dormant_reason == "paused" and room.arrival_latch["kind"] == "at_eta"
    attrs = hass.states.get(NEXT).attributes
    assert attrs["arrival_latched"] is True and same(attrs["arrival_start"], local(today, 19, 0, 10))
    assert hass.states.get(NEXT).state == "arrival preheat since 19:00"
    assert hass.states.get(DORMANT).state == "on" and hass.states.get(DORMANT).attributes["arrival_preheat"] is True
    assert hass.states.get(DORMANT).attributes["reason"] == "paused"
    started = hass.states.get(EXPECTED).attributes
    assert started["rooms_started"] == ["Living Room"] and started["rooms_waiting"] == []
    # skip, setback and the schedule's own writes stay dormant right through the evening
    set_vtherm(hass, preset="comfort", current=19.0, target=20.5, outdoor=5.0)
    await tick(hass, freezer, local(today, 21, 35))  # past the 21:30 bedtime decision
    assert presets(services) == ["comfort"]
    assert ECO_NUMBER not in [c.data["entity_id"] for c in services["set_value"]]
    assert room.setback["active"] is False and room.skip_status == "idle"


async def test_an_eco_eta_before_a_warm_by_block_preheats_for_that_block(hass: HomeAssistant, hass_storage, services, hvac, freezer) -> None:
    """ETA 15:30 is in the 09:00 eco block and the 17:00 comfort block follows: planned as normal preheat would, start 15:00."""
    today, room = await paused_room(hass, hass_storage, services, freezer, at=(10, 0))
    await expect(hass, eta_minutes=330)
    assert room.arrival_plan.kind == "next_block" and room.arrival_plan.start == local(today, 15, 0)
    await tick(hass, freezer, local(today, 14, 59))
    assert presets(services) == []
    await tick(hass, freezer, local(today, 15, 0, 10))
    assert presets(services) == ["comfort"]  # a pre-warm for the 17:00 block, as if the house were occupied


async def test_a_start_that_would_come_after_the_stay_warm_time_never_happens(hass: HomeAssistant, hass_storage, services, hvac, freezer) -> None:
    """ETA 11:30 with nobody there by 12:30: the 17:00 block's preheat (15:00) is the normal schedule's, not the arrival's."""
    today, room = await paused_room(hass, hass_storage, services, freezer, at=(10, 0))
    await expect(hass, eta_minutes=90)
    await tick(hass, freezer, local(today, 15, 0, 10))
    assert presets(services) == [] and room.arrival_latch is None


async def test_an_eta_with_no_warm_by_block_in_reach_does_nothing(hass: HomeAssistant, hass_storage, services, hvac, freezer) -> None:
    today = dt_util.start_of_local_day()
    await tick(hass, freezer, local(today, 12, 0))
    seed_store(hass_storage, t_rm=10.0, settings=LIVE)
    set_vtherm(hass, preset="eco", current=18.0, target=15.0, outdoor=5.0)
    set_numbers(hass)
    eco_only = {d: [{"at": "00:00", "preset": "eco"}] for d in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")}
    room = await setup_room(hass, make_entry(options={"schedule": eco_only}))
    await toggle(hass, PAUSED, True)
    await expect(hass, eta_minutes=30)
    assert room.arrival_plan is None and services["set_preset"] == []
    await tick(hass, freezer, local(today, 13, 0))
    assert services["set_preset"] == [] and room.arrival_latch is None


async def test_an_off_thermostat_is_turned_on_before_the_preset(hass: HomeAssistant, hass_storage, services, hvac, freezer) -> None:
    today, room = await paused_room(hass, hass_storage, services, freezer, state="off", entry_options=TURN_ON)
    order: list[str] = []
    hass.services.async_register("climate", "set_hvac_mode", lambda call: order.append("hvac:" + call.data["hvac_mode"]))
    hass.services.async_register("climate", "set_preset_mode", lambda call: order.append("preset:" + call.data["preset_mode"]))
    await expect(hass, eta_minutes=60)  # 16:00: 17:00 block is next; starts 15:00 straight away
    await tick(hass, freezer, local(today, 15, 1))
    assert order == ["hvac:heat", "preset:comfort"]
    assert room.arrival_latch["restore"]["hvac_set"] is True and room.arrival_latch["restore"]["hvac_mode"] == "off"


# ---------------------------------------------------------------- the pause ends


async def _preheating_for(hass, hass_storage, services, hvac, freezer, **kwargs):
    today, room = await paused_room(hass, hass_storage, services, freezer, at=(14, 0), **kwargs)
    await expect(hass, eta_minutes=120)  # ETA 16:00 in the eco block; the 17:00 comfort block follows; start 15:00
    await tick(hass, freezer, local(today, 15, 0, 10))
    assert presets(services) == ["comfort"]
    set_vtherm(hass, preset="comfort", current=18.5, target=20.5, outdoor=5.0, hvac_action="heating")
    await hass.async_block_till_done()
    return today, room


async def test_the_pause_ending_keeps_the_latch_and_writes_no_eco(hass: HomeAssistant, hass_storage, services, hvac, freezer) -> None:
    """D71 amends D46: at 16:00 the current block is eco, and without the amendment Hearth would write eco."""
    today, room = await _preheating_for(hass, hass_storage, services, hvac, freezer)
    await tick(hass, freezer, local(today, 16, 0))
    await toggle(hass, PAUSED, False)
    assert not room.dormant and room.arrival_latch is not None and presets(services) == ["comfort"]
    assert hass.states.get(EXPECTED).state == "off"  # the house is home: the arrival is done
    assert hass.states.get(NEXT).state == "arrival preheat since 15:00"
    await tick(hass, freezer, local(today, 16, 40))
    assert presets(services) == ["comfort"]
    # the 17:00 block starts: the latch lets go, the schedule's current block is the one already on
    await tick(hass, freezer, local(today, 17, 0, 5))
    assert room.arrival_latch is None and presets(services) == ["comfort"]
    assert room.sched["applied_key"].endswith("|comfort")
    assert "arrival preheat" not in hass.states.get(NEXT).state


async def test_without_a_latch_the_current_block_is_applied_as_before(hass: HomeAssistant, hass_storage, services, hvac, freezer) -> None:
    today, room = await paused_room(hass, hass_storage, services, freezer, at=(14, 0), preset="comfort", target=20.5)
    await expect(hass, eta_minutes=600)  # far off: this room has not started
    assert room.arrival_latch is None
    await toggle(hass, PAUSED, False)
    assert presets(services) == ["eco"]  # 09:00 eco block applied at once, exactly as D46 always did


async def test_a_pause_ending_while_a_room_is_still_waiting_is_a_normal_resume(hass: HomeAssistant, hass_storage, services, hvac, freezer) -> None:
    today, room = await paused_room(hass, hass_storage, services, freezer, at=(10, 0), preset="comfort", target=20.5)
    await expect(hass, eta_minutes=300)  # 15:00, eco; 17:00 block's start would be 15:00 as well
    assert room.arrival_latch is None
    await toggle(hass, PAUSED, False)
    assert presets(services) == ["eco"] and hass.states.get(EXPECTED).state == "off"


# ---------------------------------------------------------------- nobody arrives


async def test_expiry_puts_the_room_back_and_says_so(hass: HomeAssistant, hass_storage, services, hvac, freezer) -> None:
    today, room = await paused_room(hass, hass_storage, services, freezer)
    events = async_capture_events(hass, "hearth_arrival_expired")
    await expect(hass, eta_minutes=360)
    await tick(hass, freezer, local(today, 19, 0, 10))
    set_vtherm(hass, preset="comfort", current=19.0, target=20.5, outdoor=5.0)
    await hass.async_block_till_done()
    assert presets(services) == ["comfort"]
    await tick(hass, freezer, local(today, 21, 59))
    assert presets(services) == ["comfort"] and events == []
    await tick(hass, freezer, local(today, 22, 1))  # ETA 21:00 + the room's 60 min
    assert presets(services) == ["comfort", "eco"]
    assert room.arrival_latch is None
    assert len(events) == 1 and events[0].data["room"] == "Living Room" and events[0].data["last"] is True
    assert events[0].data["reason"] == "expired" and events[0].data["restored"] is True
    assert hass.states.get(EXPECTED).state == "off"
    # and nothing starts it again for the same request
    await tick(hass, freezer, local(today, 22, 20))
    assert presets(services) == ["comfort", "eco"]


async def test_expiry_leaves_a_room_somebody_else_has_changed(hass: HomeAssistant, hass_storage, services, hvac, freezer) -> None:
    today, room = await paused_room(hass, hass_storage, services, freezer)
    events = async_capture_events(hass, "hearth_arrival_expired")
    await expect(hass, eta_minutes=360)
    await tick(hass, freezer, local(today, 19, 0, 10))
    set_vtherm(hass, preset="boost", current=19.0, target=22.0, outdoor=5.0)  # an automation, while paused: ignored, not Hearth's to undo
    await hass.async_block_till_done()
    await tick(hass, freezer, local(today, 22, 1))
    assert presets(services) == ["comfort"]  # no eco: not as Hearth left it
    assert len(events) == 1 and events[0].data["restored"] is False


async def test_a_cancel_restores_and_fires_the_event(hass: HomeAssistant, hass_storage, services, hvac, freezer) -> None:
    today, room = await paused_room(hass, hass_storage, services, freezer)
    events = async_capture_events(hass, "hearth_arrival_expired")
    await expect(hass, eta_minutes=360)
    await tick(hass, freezer, local(today, 19, 30))
    assert room.arrival_latch is not None
    set_vtherm(hass, preset="comfort", current=19.0, target=20.5, outdoor=5.0)  # the VTherm takes Hearth's preset
    await hass.async_block_till_done()
    await cancel(hass)
    assert presets(services) == ["comfort", "eco"] and room.arrival_latch is None
    assert [e.data["reason"] for e in events] == ["cancelled"] and events[0].data["last"] is True
    assert hass.states.get(EXPECTED).state == "off"


async def test_a_cancel_with_nobody_started_still_tells_home_assistant(hass: HomeAssistant, hass_storage, services, hvac, freezer) -> None:
    today, room = await paused_room(hass, hass_storage, services, freezer)
    events = async_capture_events(hass, "hearth_arrival_expired")
    await expect(hass, eta_minutes=360)
    await cancel(hass)
    assert services["set_preset"] == []
    assert len(events) == 1 and events[0].data["room"] is None and events[0].data["last"] is True


async def test_an_arrival_that_runs_out_with_nobody_started_still_ends(hass: HomeAssistant, hass_storage, services, hvac, freezer) -> None:
    today, room = await paused_room(hass, hass_storage, services, freezer, at=(10, 0), preset="comfort", target=20.5)
    events = async_capture_events(hass, "hearth_arrival_expired")
    await expect(hass, eta_minutes=30, hold_minutes=10)  # 10:30, no start: 10:40
    assert hass.states.get(EXPECTED).state == "on"
    await tick(hass, freezer, local(today, 10, 41))
    assert hass.states.get(EXPECTED).state == "off"
    assert len(events) == 1 and events[0].data["room"] is None and events[0].data["reason"] == "expired"


async def test_a_call_that_drops_a_room_puts_it_back(hass: HomeAssistant, hass_storage, services, hvac, freezer) -> None:
    today, room = await paused_room(hass, hass_storage, services, freezer)
    events = async_capture_events(hass, "hearth_arrival_expired")
    await expect(hass, eta_minutes=360)
    await tick(hass, freezer, local(today, 19, 30))
    assert room.arrival_latch is not None
    await expect(hass, eta_minutes=300, rooms=["Living Room"])  # still this room: a later ETA does not un-start it
    assert room.arrival_latch is not None and presets(services) == ["comfort"]


async def test_two_rooms_with_different_stay_warm_times_let_go_separately(hass: HomeAssistant, hass_storage, services, hvac, freezer) -> None:
    today = dt_util.start_of_local_day()
    await tick(hass, freezer, local(today, 12, 0))
    seed_store(hass_storage, t_rm=10.0, settings=LIVE)
    hass_storage["hearth.room.climate_bedroom"] = {"version": 1, "key": "hearth.room.climate_bedroom", "data": {"settings": LIVE}}
    set_vtherm(hass, preset="eco", current=18.0, target=15.0, outdoor=5.0)
    set_numbers(hass)
    hass.states.async_set(BEDROOM, "heat", {**vtherm_attrs(preset="eco", current=18.0, target=15.0, outdoor=5.0), "friendly_name": "Bedroom"})
    for preset, value in (("comfort", 20.5), ("eco", 15.0), ("boost", 22.0)):
        hass.states.async_set(f"number.bedroom_preset_{preset}_temp", str(value), {"min": 5, "max": 30, "step": 0.5})
    living = await setup_room(hass, make_entry(options=opts()))
    from .conftest import MockConfigEntry

    bedroom_entry = MockConfigEntry(
        domain=DOMAIN,
        title="Hearth Bedroom",
        unique_id=BEDROOM,
        data={"vtherm_entity_id": BEDROOM, "room_name": "Bedroom"},
        options={"base_comfort_temp": 20.5, "band_min": 18.0, "band_max": 22.0, **opts(), CONF_ARRIVAL_HOLD_MIN: 20},
    )
    bedroom = await setup_room(hass, bedroom_entry)
    await toggle(hass, PAUSED, True)
    events = async_capture_events(hass, "hearth_arrival_expired")
    await expect(hass, eta_minutes=540)
    await tick(hass, freezer, local(today, 19, 0, 10))
    assert living.arrival_latch and bedroom.arrival_latch
    set_vtherm(hass, preset="comfort", current=19.0, target=20.5, outdoor=5.0)
    hass.states.async_set(BEDROOM, "heat", {**vtherm_attrs(preset="comfort", current=19.0, target=20.5, outdoor=5.0), "friendly_name": "Bedroom"})
    await hass.async_block_till_done()
    assert sorted(hass.states.get(EXPECTED).attributes["rooms_started"]) == ["Bedroom", "Living Room"]
    assert same(hass.states.get(EXPECTED).attributes["expires"], local(today, 22, 0))  # the latest of the two
    await tick(hass, freezer, local(today, 21, 21))  # the bedroom's own 20 minutes
    assert presets(services, BEDROOM) == ["comfort", "eco"] and presets(services, VTHERM) == ["comfort"]
    assert [(e.data["room"], e.data["last"]) for e in events] == [("Bedroom", False)]
    await tick(hass, freezer, local(today, 22, 1))
    assert presets(services, VTHERM) == ["comfort", "eco"]
    assert [(e.data["room"], e.data["last"]) for e in events] == [("Bedroom", False), ("Living Room", True)]


# ---------------------------------------------------------------- what the arrival teaches (D72)


async def test_an_arrival_run_feeds_the_warming_rate_and_nothing_else(hass: HomeAssistant, hass_storage, services, hvac, freezer) -> None:
    today, room = await paused_room(hass, hass_storage, services, freezer, at=(18, 0), settings={"learning": True})
    await expect(hass, arrive_at=local(today, 21, 0).isoformat())
    await tick(hass, freezer, local(today, 19, 0, 10))
    assert presets(services) == ["comfort"]
    set_vtherm(hass, preset="comfort", current=18.0, target=20.5, outdoor=5.0, hvac_action="heating")  # the room starts to heat, still paused
    await hass.async_block_till_done()
    assert room.heating_run is not None and not room.heating_run.tainted
    await tick(hass, freezer, local(today, 19, 30))
    set_vtherm(hass, preset="comfort", current=19.2, target=20.5, outdoor=5.0, hvac_action="heating")
    await hass.async_block_till_done()
    await tick(hass, freezer, local(today, 20, 30))  # the house comes home early: the pause ends mid-run
    await toggle(hass, PAUSED, False)
    assert room.heating_run is not None and not room.heating_run.tainted
    await tick(hass, freezer, local(today, 20, 50))
    set_vtherm(hass, preset="comfort", current=20.5, target=20.5, outdoor=5.0, hvac_action="idle")
    await hass.async_block_till_done()
    assert room.warming_model.n_runs == 1
    assert room.ledger.entries == [] and not room.standdown_active and room.learning.get("boost_events") is None
    assert room.last_external_change is None and room.learning["ignored"] == []


async def test_a_bump_just_after_the_eta_is_a_preheat_shortfall(hass: HomeAssistant, hass_storage, services, hvac, freezer) -> None:
    today, room = await paused_room(hass, hass_storage, services, freezer, at=(18, 0), settings={"learning": True})
    await expect(hass, arrive_at=local(today, 21, 0).isoformat())
    await tick(hass, freezer, local(today, 19, 0, 10))
    set_vtherm(hass, preset="comfort", current=19.5, target=20.5, outdoor=5.0, hvac_action="heating")
    await hass.async_block_till_done()
    await tick(hass, freezer, local(today, 21, 0, 30))
    await toggle(hass, PAUSED, False)
    freezer.move_to(local(today, 21, 20))  # clear of the 10 minute settle window
    human(hass, preset="boost", current=19.9, target=22.0, outdoor=5.0)
    await hass.async_block_till_done()
    assert room.ledger.entries and room.ledger.entries[-1].bucket == "preheat_shortfall"


# ---------------------------------------------------------------- calls, restarts, switches


async def test_every_write_an_arrival_makes_carries_the_parent_context(hass: HomeAssistant, hass_storage, services, hvac, freezer) -> None:
    today, room = await paused_room(hass, hass_storage, services, freezer, state="off", entry_options=TURN_ON)
    events = async_capture_events(hass, EVENT_CALL_SERVICE)
    await expect(hass, eta_minutes=60)
    await tick(hass, freezer, local(today, 15, 1))
    await cancel(hass)
    own = [e for e in events if e.data["domain"] in ("climate", "number")]
    assert {e.data["service"] for e in own} >= {"set_hvac_mode", "set_preset_mode"}
    assert all(e.context.parent_id == PARENT_CONTEXT_ID and e.context.user_id is None for e in own)


async def test_a_restart_mid_arrival_carries_on(hass: HomeAssistant, hass_storage, services, hvac, freezer) -> None:
    today, room = await paused_room(hass, hass_storage, services, freezer)
    entry = room.entry
    await expect(hass, eta_minutes=360)
    await tick(hass, freezer, local(today, 19, 0, 10))
    assert presets(services) == ["comfort"]
    set_vtherm(hass, preset="comfort", current=19.0, target=20.5, outdoor=5.0)
    await hass.async_block_till_done()
    assert same(hass_storage["hearth.global"]["data"]["arrival"]["eta"], local(today, 21, 0))
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    room = hass.data[DOMAIN]["rooms"][entry.entry_id]
    assert room.arrival_latch is not None and hass.states.get(EXPECTED).state == "on"
    assert presets(services) == ["comfort"]  # no second write for the restart
    await tick(hass, freezer, local(today, 22, 1))
    assert presets(services) == ["comfort", "eco"]
    assert room.arrival_latch is None


async def test_a_restart_mid_arrival_with_a_scheduler_source_puts_the_latch_back(
    hass: HomeAssistant, hass_storage, env, services, hvac, freezer
) -> None:
    """Unload hands the schedules back on and the Scheduler fires its slot (eco); the latch that carries on must not be left on it."""
    room = await scheduler_room(hass, hass_storage, env, freezer, settings={"preheat": True, "adaptive": False})
    entry = room.entry
    today = dt_util.start_of_local_day()
    await toggle(hass, PAUSED, True)
    services["set_preset"].clear()
    await expect(hass, eta_minutes=480)  # 20:00, inside a comfort block on either schedule
    await tick(hass, freezer, local(today, 18, 0, 10))
    assert room.arrival_latch is not None and preset_calls(services) == ["comfort"]
    set_vtherm(hass, preset="comfort", current=19.0, target=20.5, outdoor=5.0)
    await hass.async_block_till_done()
    env.fire_on_enable(WEEKDAY_ID, preset="eco", current=19.0, target=15.0, outdoor=5.0)
    env.fire_on_enable(WEEKEND_ID, preset="eco", current=19.0, target=15.0, outdoor=5.0)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    room = hass.data[DOMAIN]["rooms"][entry.entry_id]
    assert room.arrival_latch is not None and not room.standdown_active
    calls = preset_calls(services)
    assert len(calls) >= 2 and set(calls) == {"comfort"}, "the latch was left on the Scheduler's eco"
    set_vtherm(hass, preset="comfort", current=19.0, target=20.5, outdoor=5.0)  # the put-back lands
    await hass.async_block_till_done()
    await tick(hass, freezer, local(today, 21, 1))
    assert preset_calls(services)[-1] == "eco" and room.arrival_latch is None  # and it still lets go and restores


async def test_a_restart_mid_arrival_with_the_vtherm_not_ready_puts_the_latch_back_when_it_returns(
    hass: HomeAssistant, hass_storage, env, services, hvac, freezer
) -> None:
    room = await scheduler_room(hass, hass_storage, env, freezer, settings={"preheat": True, "adaptive": False})
    entry = room.entry
    today = dt_util.start_of_local_day()
    await toggle(hass, PAUSED, True)
    services["set_preset"].clear()
    await expect(hass, eta_minutes=480)
    await tick(hass, freezer, local(today, 18, 0, 10))
    set_vtherm(hass, preset="comfort", current=19.0, target=20.5, outdoor=5.0)
    await hass.async_block_till_done()
    assert preset_calls(services) == ["comfort"]
    initialising(hass)  # the VTherm reloads with the room, so the Scheduler's slot on hand-back reaches nothing
    await hass.async_block_till_done()
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    room = hass.data[DOMAIN]["rooms"][entry.entry_id]
    assert room.arrival_latch is not None and preset_calls(services) == ["comfort"]  # nothing written to a VTherm that is not ready
    freezer.tick(timedelta(milliseconds=300))
    set_vtherm(hass, preset="eco", current=19.0, target=15.0, outdoor=5.0)  # it comes back on the Scheduler's preset, with no user
    await hass.async_block_till_done()
    await hass.async_block_till_done()
    assert room.arrival_latch is not None and not room.standdown_active
    after = preset_calls(services)[1:]
    assert after and set(after) == {"comfort"}


async def test_an_arrival_latch_is_put_back_after_a_scheduler_slot_writes_over_it(
    hass: HomeAssistant, hass_storage, env, services, hvac, freezer
) -> None:
    room = await scheduler_room(hass, hass_storage, env, freezer, settings={"preheat": True, "adaptive": False})
    today = dt_util.start_of_local_day()
    await toggle(hass, PAUSED, True)
    services["set_preset"].clear()
    await expect(hass, eta_minutes=480)
    await tick(hass, freezer, local(today, 18, 0, 10))
    set_vtherm(hass, preset="comfort", current=19.0, target=20.5, outdoor=5.0)
    await hass.async_block_till_done()
    written = len(preset_calls(services))
    freezer.tick(600)
    env.fire_on_enable(WEEKDAY_ID, preset="eco", current=19.0, target=15.0, outdoor=5.0)
    await hass.services.async_call("switch", "turn_on", {"entity_id": WEEKDAY_ID}, blocking=True)  # the Home Mode automation
    await hass.async_block_till_done()
    after = preset_calls(services)[written:]
    assert room.arrival_latch is not None and not room.standdown_active
    assert after and set(after) == {"comfort"}, "the latch's preset was not put back"


async def _started_room(hass, hass_storage, services, freezer):
    """A paused room whose arrival preheat has started and whose VTherm has taken the comfort preset."""
    today, room = await paused_room(hass, hass_storage, services, freezer)
    await expect(hass, eta_minutes=360)
    await tick(hass, freezer, local(today, 19, 0, 10))
    set_vtherm(hass, preset="comfort", current=19.0, target=20.5, outdoor=5.0)
    await hass.async_block_till_done()
    assert presets(services) == ["comfort"] and room.arrival_latch is not None
    return today, room


async def test_an_arrival_that_expires_while_the_vtherm_is_away_is_put_back_when_it_returns(
    hass: HomeAssistant, hass_storage, services, hvac, freezer
) -> None:
    """Expiry used to forget the latch with nothing written and no event, leaving a paused house on comfort for good."""
    today, room = await _started_room(hass, hass_storage, services, freezer)
    expired = async_capture_events(hass, "hearth_arrival_expired")
    freezer.move_to(local(today, 21, 58))
    hass.states.async_set(VTHERM, "unavailable", {})
    await hass.async_block_till_done()
    await tick(hass, freezer, local(today, 22, 1))  # past the stay-warm time
    assert room.arrival_latch is not None and room.arrival_latch["ending"] == "expired"
    assert presets(services) == ["comfort"] and expired == []  # nothing can be written, nothing is announced yet
    set_vtherm(hass, preset="comfort", current=19.0, target=20.5, outdoor=5.0)  # back, with the preset it had
    await hass.async_block_till_done()
    assert presets(services) == ["comfort", "eco"] and room.arrival_latch is None
    assert len(expired) == 1 and expired[0].data["reason"] == "expired" and expired[0].data["restored"] is True and expired[0].data["last"] is True
    await tick(hass, freezer, local(today, 22, 30))
    assert presets(services) == ["comfort", "eco"] and len(expired) == 1  # once


async def test_a_cancelled_arrival_waits_for_the_vtherm_too(hass: HomeAssistant, hass_storage, services, hvac, freezer) -> None:
    today, room = await _started_room(hass, hass_storage, services, freezer)
    expired = async_capture_events(hass, "hearth_arrival_expired")
    hass.states.async_set(VTHERM, "unavailable", {})
    await hass.async_block_till_done()
    await cancel(hass)
    assert room.arrival_latch is not None and presets(services) == ["comfort"]
    assert expired == []  # no early "last": the room is not back yet
    set_vtherm(hass, preset="comfort", current=19.0, target=20.5, outdoor=5.0)
    await hass.async_block_till_done()
    assert presets(services) == ["comfort", "eco"] and room.arrival_latch is None
    assert len(expired) == 1 and expired[0].data["reason"] == "cancelled" and expired[0].data["restored"] is True and expired[0].data["room"] == "Living Room"


async def test_a_put_back_that_is_waiting_for_the_vtherm_survives_a_restart(hass: HomeAssistant, hass_storage, services, hvac, freezer) -> None:
    today, room = await _started_room(hass, hass_storage, services, freezer)
    entry = room.entry
    expired = async_capture_events(hass, "hearth_arrival_expired")
    hass.states.async_set(VTHERM, "unavailable", {})
    await hass.async_block_till_done()
    await tick(hass, freezer, local(today, 22, 1))
    assert room.arrival_latch["ending"] == "expired"
    assert await hass.config_entries.async_reload(entry.entry_id)  # the whole thing restarts with the VTherm still away
    await hass.async_block_till_done()
    room = hass.data[DOMAIN]["rooms"][entry.entry_id]
    assert room.arrival_latch is not None and presets(services) == ["comfort"] and expired == []
    set_vtherm(hass, preset="comfort", current=19.0, target=20.5, outdoor=5.0)
    await hass.async_block_till_done()
    assert presets(services) == ["comfort", "eco"] and room.arrival_latch is None
    assert len(expired) == 1 and expired[0].data["reason"] == "expired"


async def test_an_arrival_moved_later_while_the_vtherm_was_away_carries_on(hass: HomeAssistant, hass_storage, services, hvac, freezer) -> None:
    today, room = await _started_room(hass, hass_storage, services, freezer)
    hass.states.async_set(VTHERM, "unavailable", {})
    await hass.async_block_till_done()
    await tick(hass, freezer, local(today, 22, 1))
    assert room.arrival_latch["ending"] == "expired"
    await expect(hass, eta_minutes=120)  # the ETA moves later: 00:01
    assert "ending" not in room.arrival_latch
    set_vtherm(hass, preset="comfort", current=19.0, target=20.5, outdoor=5.0)
    await hass.async_block_till_done()
    assert room.arrival_latch is not None and presets(services) == ["comfort"]


# ---------------------------------------------------------------- putting back the target as well as the preset (D71)


async def test_a_room_found_on_a_manual_temperature_gets_preset_none_and_the_target_back(
    hass: HomeAssistant, hass_storage, services, hvac, temps, freezer
) -> None:
    """Found on preset none at 18.0 (a person's setpoint). Restoring only the preset would leave whatever target `none` last had."""
    today, room = await paused_room(hass, hass_storage, services, freezer, preset="none", target=18.0)
    calls = async_capture_events(hass, EVENT_CALL_SERVICE)
    expired = async_capture_events(hass, "hearth_arrival_expired")
    await expect(hass, eta_minutes=360)
    await tick(hass, freezer, local(today, 19, 0, 10))
    assert room.arrival_latch["restore"]["preset"] == "none" and room.arrival_latch["restore"]["target"] == 18.0
    set_vtherm(hass, preset="comfort", current=19.0, target=20.5, outdoor=5.0)
    await hass.async_block_till_done()
    await tick(hass, freezer, local(today, 22, 1))
    assert presets(services) == ["comfort", "none"]
    assert [(c.data["entity_id"], c.data["temperature"]) for c in temps] == [(VTHERM, 18.0)]
    order = [e.data["service"] for e in calls if e.data["domain"] == "climate"]
    assert order.index("set_preset_mode", order.index("set_preset_mode") + 1) < order.index("set_temperature")  # the preset first, then the setpoint
    assert len(expired) == 1 and expired[0].data["restored"] is True
    # the VTherm following those two calls is Hearth's own doing, not somebody changing the room
    set_vtherm(hass, preset="none", current=19.0, target=20.5, outdoor=5.0)
    await hass.async_block_till_done()
    set_vtherm(hass, preset="none", current=19.0, target=18.0, outdoor=5.0)
    await hass.async_block_till_done()
    assert room.last_external_change is None and not room.standdown_active


async def test_a_room_found_on_a_preset_gets_no_setpoint_written(hass: HomeAssistant, hass_storage, services, hvac, temps, freezer) -> None:
    today, room = await paused_room(hass, hass_storage, services, freezer)
    await expect(hass, eta_minutes=360)
    await tick(hass, freezer, local(today, 19, 0, 10))
    set_vtherm(hass, preset="comfort", current=19.0, target=20.5, outdoor=5.0)
    await hass.async_block_till_done()
    await tick(hass, freezer, local(today, 22, 1))
    assert presets(services) == ["comfort", "eco"] and temps == []  # eco brings its own target


async def test_a_manual_temperature_is_not_put_back_over_somebody_who_changed_the_room(
    hass: HomeAssistant, hass_storage, services, hvac, temps, freezer
) -> None:
    today, room = await paused_room(hass, hass_storage, services, freezer, preset="none", target=18.0)
    await expect(hass, eta_minutes=360)
    await tick(hass, freezer, local(today, 19, 0, 10))
    set_vtherm(hass, preset="boost", current=19.0, target=22.0, outdoor=5.0)  # not what Hearth left (comfort)
    await hass.async_block_till_done()
    await tick(hass, freezer, local(today, 22, 1))
    assert presets(services) == ["comfort"] and temps == []


async def test_a_room_with_no_preset_attribute_is_logged_and_not_put_back(
    hass: HomeAssistant, hass_storage, services, hvac, temps, freezer, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="custom_components.hearth.mech_arrival")
    today, room = await paused_room(hass, hass_storage, services, freezer, preset=None, target=18.0)
    await expect(hass, eta_minutes=360)
    await tick(hass, freezer, local(today, 19, 0, 10))
    assert any("reports no preset" in r.message for r in caplog.records)
    await tick(hass, freezer, local(today, 22, 1))
    assert room.arrival_latch is None and temps == []


async def test_switching_preheat_off_ends_the_latch_without_restoring(hass: HomeAssistant, hass_storage, services, hvac, freezer) -> None:
    today, room = await paused_room(hass, hass_storage, services, freezer)
    await expect(hass, eta_minutes=360)
    await tick(hass, freezer, local(today, 19, 0, 10))
    await room.async_set_setting("preheat", False)
    assert room.arrival_latch is None and presets(services) == ["comfort"]


async def test_a_persons_change_ends_the_latch_and_stands_down(hass: HomeAssistant, hass_storage, services, hvac, freezer) -> None:
    today, room = await paused_room(hass, hass_storage, services, freezer, settings={"learning": True})
    await expect(hass, eta_minutes=360)
    await tick(hass, freezer, local(today, 19, 0, 10))
    set_vtherm(hass, preset="comfort", current=19.0, target=20.5, outdoor=5.0)
    await hass.async_block_till_done()
    freezer.move_to(local(today, 19, 30))
    human(hass, preset="boost", current=19.0, target=22.0, outdoor=5.0)
    await hass.async_block_till_done()
    assert room.arrival_latch is None and room.standdown_active
    await tick(hass, freezer, local(today, 22, 5))
    assert presets(services) == ["comfort"]  # a person had it: nothing is put back


async def test_a_resent_eta_does_not_start_a_room_over_a_persons_change(hass: HomeAssistant, hass_storage, services, hvac, freezer) -> None:
    """An ETA sensor keeps calling `expect_arrival` as its estimate moves. A person who has turned a started room down has the
    room for as long as the arrival is live: the new call (a new `set_at`) must not run the preheat again over them."""
    today, room = await paused_room(hass, hass_storage, services, freezer, settings={"learning": True})
    await expect(hass, eta_minutes=360)
    await tick(hass, freezer, local(today, 19, 0, 10))
    set_vtherm(hass, preset="comfort", current=19.0, target=20.5, outdoor=5.0)
    await hass.async_block_till_done()
    freezer.move_to(local(today, 19, 30))
    human(hass, preset="eco", current=19.0, target=15.0, outdoor=5.0)
    await hass.async_block_till_done()
    assert room.arrival_latch is None and room.standdown_active
    freezer.move_to(local(today, 19, 35))
    await expect(hass, eta_minutes=90)  # the estimate moved: the same arrival, a new call
    await tick(hass, freezer, local(today, 19, 40))
    assert room.arrival_latch is None and presets(services) == ["comfort"], "Hearth wrote comfort over the person's eco"
    await tick(hass, freezer, local(today, 21, 10))  # the ETA (21:05) has come and gone, still nobody home: the room is theirs, nothing is put back
    assert presets(services) == ["comfort"]


async def test_a_persons_change_only_counts_against_the_arrival_it_was_made_during(
    hass: HomeAssistant, hass_storage, services, hvac, freezer
) -> None:
    today, room = await paused_room(hass, hass_storage, services, freezer, settings={"learning": True})
    await expect(hass, eta_minutes=360)
    await tick(hass, freezer, local(today, 19, 0, 10))
    set_vtherm(hass, preset="comfort", current=19.0, target=20.5, outdoor=5.0)
    await hass.async_block_till_done()
    human(hass, preset="eco", current=19.0, target=15.0, outdoor=5.0)
    await hass.async_block_till_done()
    assert room.arrival_latch is None
    await cancel(hass)  # that arrival is over
    freezer.move_to(local(today, 19, 45))
    await expect(hass, eta_minutes=60)  # a new one: the room starts for it again
    assert presets(services) == ["comfort", "comfort"] and room.arrival_latch is not None


async def test_the_kill_switch_ends_the_latch(hass: HomeAssistant, hass_storage, services, hvac, freezer) -> None:
    today, room = await paused_room(hass, hass_storage, services, freezer)
    await expect(hass, eta_minutes=360)
    await tick(hass, freezer, local(today, 19, 0, 10))
    await toggle(hass, "switch.hearth_active", False)
    assert room.arrival_latch is None


async def test_arrival_does_nothing_in_a_room_that_is_not_paused(hass: HomeAssistant, hass_storage, services, hvac, freezer) -> None:
    today = dt_util.start_of_local_day()
    await tick(hass, freezer, local(today, 14, 0))
    seed_store(hass_storage, t_rm=10.0, settings=LIVE)
    set_vtherm(hass, preset="eco", current=18.0, target=15.0, outdoor=5.0)
    set_numbers(hass)
    room = await setup_room(hass, make_entry(options=opts()))
    await expect(hass, eta_minutes=60)
    assert room.arrival_plan is None and room.arrival_latch is None
    assert hass.states.get(EXPECTED).state == "on"  # an arrival can be told before the pause starts
    await toggle(hass, PAUSED, True)
    assert room.arrival_plan is not None  # and the room plans for it once the pause begins


async def test_the_options_form_carries_the_stay_warm_time(hass: HomeAssistant, hass_storage, services) -> None:
    seed_store(hass_storage, t_rm=10.0)
    set_vtherm(hass)
    set_numbers(hass)
    entry = make_entry()
    room = await setup_room(hass, entry)
    assert room.option(CONF_ARRIVAL_HOLD_MIN) == 60


# ---------------------------------------------------------------- owner ruling 2026-12-07: an off thermostat is left alone unless the room says otherwise


async def test_by_default_an_arrival_skips_a_room_whose_thermostat_is_off(hass: HomeAssistant, hass_storage, services, hvac, freezer) -> None:
    today, room = await paused_room(hass, hass_storage, services, freezer, state="off")
    assert room.option(CONF_ARRIVAL_TURN_ON) is False
    await expect(hass, eta_minutes=60)
    await tick(hass, freezer, local(today, 15, 1))  # past the start the room would have had
    assert not hvac and services["set_preset"] == [] and room.arrival_latch is None
    attrs = hass.states.get(EXPECTED).attributes
    assert hass.states.get(EXPECTED).state == "on"
    assert attrs["rooms_skipped"] == ["Living Room"] and attrs["rooms_started"] == [] and attrs["rooms_waiting"] == []
    assert room.arrival_plan is None and room.arrival_skipped is True


async def test_a_skipped_room_plans_normally_once_somebody_turns_the_thermostat_on(
    hass: HomeAssistant, hass_storage, services, hvac, freezer
) -> None:
    today, room = await paused_room(hass, hass_storage, services, freezer, state="off")
    await expect(hass, eta_minutes=360)  # ETA 21:00: starts 19:00
    assert hass.states.get(EXPECTED).attributes["rooms_skipped"] == ["Living Room"]
    set_vtherm(hass, "heat", preset="eco", current=18.0, target=15.0, outdoor=5.0)  # somebody turns it on
    await hass.async_block_till_done()
    attrs = hass.states.get(EXPECTED).attributes
    assert attrs["rooms_skipped"] == [] and [w["room"] for w in attrs["rooms_waiting"]] == ["Living Room"]
    await tick(hass, freezer, local(today, 19, 0, 10))
    assert presets(services) == ["comfort"] and not hvac  # it was on, so no hvac call
    assert room.arrival_latch is not None and hass.states.get(EXPECTED).attributes["rooms_started"] == ["Living Room"]


async def test_a_room_with_nothing_planned_is_not_listed_as_skipped(hass: HomeAssistant, hass_storage, services, hvac, freezer) -> None:
    """An eco-only schedule has nothing to start for an arrival, thermostat on or off: it is not "skipped", it is just not wanted."""
    today = dt_util.start_of_local_day()
    await tick(hass, freezer, local(today, 12, 0))
    seed_store(hass_storage, t_rm=10.0, settings=LIVE)
    set_vtherm(hass, "off", preset="eco", current=18.0, target=15.0, outdoor=5.0)
    set_numbers(hass)
    eco_only = {d: [{"at": "00:00", "preset": "eco"}] for d in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")}
    room = await setup_room(hass, make_entry(options={"schedule": eco_only}))
    await toggle(hass, PAUSED, True)
    await expect(hass, eta_minutes=30)
    assert room.arrival_plan is None and room.arrival_skipped is False
    assert hass.states.get(EXPECTED).attributes["rooms_skipped"] == []


async def test_a_skipped_room_does_not_hold_back_a_neighbour_that_is_on(hass: HomeAssistant, hass_storage, services, hvac, freezer) -> None:
    """Two rooms, one thermostat off: the one that is on starts as always, and only the other is listed as skipped."""
    from .conftest import MockConfigEntry

    today = dt_util.start_of_local_day()
    await tick(hass, freezer, local(today, 15, 0))
    seed_store(hass_storage, t_rm=10.0, settings=LIVE)
    hass_storage["hearth.room.climate_bedroom"] = {"version": 1, "key": "hearth.room.climate_bedroom", "data": {"settings": LIVE}}
    set_vtherm(hass, preset="eco", current=18.0, target=15.0, outdoor=5.0)
    set_numbers(hass)
    hass.states.async_set(BEDROOM, "off", {**vtherm_attrs(preset="eco", current=18.0, target=15.0, outdoor=5.0), "friendly_name": "Bedroom"})
    for preset, value in (("comfort", 20.5), ("eco", 15.0), ("boost", 22.0)):
        hass.states.async_set(f"number.bedroom_preset_{preset}_temp", str(value), {"min": 5, "max": 30, "step": 0.5})
    living = await setup_room(hass, make_entry(options=opts()))
    bedroom = await setup_room(
        hass,
        MockConfigEntry(
            domain=DOMAIN,
            title="Hearth Bedroom",
            unique_id=BEDROOM,
            data={"vtherm_entity_id": BEDROOM, "room_name": "Bedroom"},
            options={"base_comfort_temp": 20.5, "band_min": 18.0, "band_max": 22.0, **opts()},
        ),
    )
    await toggle(hass, PAUSED, True)
    services["set_preset"].clear()
    await expect(hass, eta_minutes=60)
    await tick(hass, freezer, local(today, 15, 1))
    assert presets(services, VTHERM) == ["comfort"] and living.arrival_latch is not None
    assert bedroom.arrival_latch is None and presets(services, BEDROOM) == [] and not hvac
    attrs = hass.states.get(EXPECTED).attributes
    assert attrs["rooms_started"] == ["Living Room"] and attrs["rooms_skipped"] == ["Bedroom"]


async def test_with_the_option_on_an_off_thermostat_is_turned_on_and_put_back_off_when_nobody_comes(
    hass: HomeAssistant, hass_storage, services, hvac, freezer
) -> None:
    today, room = await paused_room(hass, hass_storage, services, freezer, state="off", entry_options=TURN_ON)
    await expect(hass, eta_minutes=60)
    assert hass.states.get(EXPECTED).attributes["rooms_skipped"] == []
    await tick(hass, freezer, local(today, 15, 1))
    assert [c.data["hvac_mode"] for c in hvac] == ["heat"] and presets(services) == ["comfort"]
    set_vtherm(hass, "heat", preset="comfort", current=18.0, target=20.5, outdoor=5.0)
    await hass.async_block_till_done()
    await tick(hass, freezer, local(today, 17, 2))  # past ETA 16:00 plus the 60 minute stay-warm time
    assert [c.data["hvac_mode"] for c in hvac] == ["heat", "off"] and room.arrival_latch is None


# ---------------------------------------------------------------- owner ruling 2026-12-07: an open window ending a warm-up


async def _window_room(hass, hass_storage, services, freezer, **options):
    today, room = await paused_room(hass, hass_storage, services, freezer, entry_options=options)
    await expect(hass, eta_minutes=360)
    await tick(hass, freezer, local(today, 19, 0, 10))
    set_vtherm(hass, preset="comfort", current=19.0, target=20.5, outdoor=5.0)
    await hass.async_block_till_done()
    assert presets(services) == ["comfort"] and room.arrival_latch is not None
    return today, room


def window(hass: HomeAssistant, state: str, **extra) -> None:
    set_vtherm(hass, preset=extra.pop("preset", "comfort"), current=19.0, target=20.5, outdoor=5.0, window=state, **extra)


async def test_by_default_an_open_window_does_not_end_the_warm_up(hass: HomeAssistant, hass_storage, services, hvac, freezer) -> None:
    today, room = await _window_room(hass, hass_storage, services, freezer)
    assert room.option(CONF_ARRIVAL_WINDOW_ENDS) is False
    window(hass, "on")
    await hass.async_block_till_done()
    await tick(hass, freezer, local(today, 19, 30))
    assert room.arrival_latch is not None and presets(services) == ["comfort"]  # D57: carries on
    window(hass, "off")
    await hass.async_block_till_done()
    assert room.arrival_latch is not None and presets(services) == ["comfort"]


async def test_with_the_option_on_an_open_window_ends_the_warm_up_and_puts_the_room_back(
    hass: HomeAssistant, hass_storage, services, hvac, freezer
) -> None:
    today, room = await _window_room(hass, hass_storage, services, freezer, **{CONF_ARRIVAL_WINDOW_ENDS: True})
    expired = async_capture_events(hass, "hearth_arrival_expired")
    window(hass, "on")
    await hass.async_block_till_done()
    assert room.arrival_latch is None
    assert presets(services) == ["comfort", "eco"]  # as found
    assert len(expired) == 1 and expired[0].data["reason"] == "window" and expired[0].data["restored"] is True
    assert room.arr.get("overridden") is None  # a window is not a person's change
    assert hass.states.get(EXPECTED).state == "on" and hass.states.get(EXPECTED).attributes["rooms_started"] == []


async def test_a_room_whose_warm_up_a_window_ended_does_not_restart_for_the_same_arrival(
    hass: HomeAssistant, hass_storage, services, hvac, freezer
) -> None:
    today, room = await _window_room(hass, hass_storage, services, freezer, **{CONF_ARRIVAL_WINDOW_ENDS: True})
    window(hass, "on")
    await hass.async_block_till_done()
    set_vtherm(hass, preset="eco", current=19.0, target=15.0, outdoor=5.0, window="on")
    await hass.async_block_till_done()
    window(hass, "off", preset="eco")  # the window closes
    await hass.async_block_till_done()
    await tick(hass, freezer, local(today, 19, 45))
    await tick(hass, freezer, local(today, 20, 30))
    assert room.arrival_latch is None and presets(services) == ["comfort", "eco"]
    assert hass.states.get(EXPECTED).attributes["rooms_started"] == []


async def test_a_new_expect_arrival_call_plans_the_room_afresh_after_a_window_ended_it(
    hass: HomeAssistant, hass_storage, services, hvac, freezer
) -> None:
    today, room = await _window_room(hass, hass_storage, services, freezer, **{CONF_ARRIVAL_WINDOW_ENDS: True})
    window(hass, "on")
    await hass.async_block_till_done()
    set_vtherm(hass, preset="eco", current=19.0, target=15.0, outdoor=5.0, window="off")
    await hass.async_block_till_done()
    assert room.arrival_latch is None
    freezer.move_to(local(today, 19, 20))
    await expect(hass, eta_minutes=30)
    assert room.arrival_latch is not None and presets(services) == ["comfort", "eco", "comfort"]


@pytest.mark.parametrize("option", [True, False])
async def test_a_vtherm_that_is_away_never_ends_the_warm_up(
    hass: HomeAssistant, hass_storage, services, hvac, freezer, option: bool
) -> None:
    today, room = await _window_room(hass, hass_storage, services, freezer, **{CONF_ARRIVAL_WINDOW_ENDS: option})
    expired = async_capture_events(hass, "hearth_arrival_expired")
    hass.states.async_set(VTHERM, "unavailable", {})
    await hass.async_block_till_done()
    assert room.arrival_latch is not None
    # initialising (a reload): is_ready false, and the window reading in it is not to be trusted either
    hass.states.async_set(VTHERM, "off", {**vtherm_attrs(window="on"), "is_ready": False, "temperature": None})
    await hass.async_block_till_done()
    await tick(hass, freezer, local(today, 19, 30))
    assert room.arrival_latch is not None and expired == [] and presets(services) == ["comfort"]
    set_vtherm(hass, preset="comfort", current=19.0, target=20.5, outdoor=5.0)  # back, window closed
    await hass.async_block_till_done()
    assert room.arrival_latch is not None and presets(services) == ["comfort"] and expired == []


async def test_with_the_option_on_a_window_that_is_open_at_the_start_makes_the_room_wait(
    hass: HomeAssistant, hass_storage, services, hvac, freezer
) -> None:
    today, room = await paused_room(hass, hass_storage, services, freezer, entry_options={CONF_ARRIVAL_WINDOW_ENDS: True}, window="on")
    await expect(hass, eta_minutes=360)
    await tick(hass, freezer, local(today, 19, 30))
    assert room.arrival_latch is None and presets(services) == []  # not started, so there is nothing to end and nothing flaps
    set_vtherm(hass, preset="eco", current=18.0, target=15.0, outdoor=5.0, window="off")
    await hass.async_block_till_done()
    assert presets(services) == ["comfort"] and room.arrival_latch is not None


async def test_with_the_option_on_a_window_ends_the_warm_up_after_the_pause_has_ended_too(
    hass: HomeAssistant, hass_storage, services, hvac, freezer
) -> None:
    today, room = await _window_room(hass, hass_storage, services, freezer, **{CONF_ARRIVAL_WINDOW_ENDS: True})
    await toggle(hass, PAUSED, False)
    assert room.arrival_latch is not None  # D71: the latch survives the pause ending
    expired = async_capture_events(hass, "hearth_arrival_expired")
    window(hass, "on")
    await hass.async_block_till_done()
    assert room.arrival_latch is None and expired == []  # nothing to put back once the house is home: the schedule has the room
