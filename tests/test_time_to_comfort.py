"""D69: sensor.hearth_<room>_time_to_comfort and sensor.hearth_time_to_comfort_max."""

from __future__ import annotations

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from custom_components.hearth.const import CONF_ROOM_NAME, CONF_VTHERM, DOMAIN

from .conftest import VTHERM, make_entry, seed_store, set_numbers, set_vtherm, setup_room, vtherm_attrs
from .test_forecast_skip import local
from .test_pause_and_origin import PAUSED, toggle
from .test_schedule import tick

ROOM = "sensor.hearth_living_room_time_to_comfort"
HOUSE = "sensor.hearth_time_to_comfort_max"
LIVE = {"adaptive": False}  # keep the comfort number where the test put it


async def live_room(hass: HomeAssistant, hass_storage, *, current: float = 18.0, comfort: float = 21.0, **vtherm):
    seed_store(hass_storage, t_rm=10.0, settings=LIVE)
    set_vtherm(hass, preset="eco", current=current, target=15.0, outdoor=5.0, **vtherm)
    set_numbers(hass, comfort=comfort)
    return await setup_room(hass, make_entry())


async def test_room_sensor_reports_the_uncapped_estimate_with_its_attributes(hass: HomeAssistant, hass_storage, services) -> None:
    await live_room(hass, hass_storage)
    state = hass.states.get(ROOM)
    # 3 C short, default 1.0 C/h, safety factor 1.15: 207 minutes, past the 120 minute preheat cap
    assert state.state == "207"
    assert state.attributes["unit_of_measurement"] == "min"
    assert state.attributes["target"] == 21.0 and state.attributes["deficit"] == 3.0
    assert state.attributes["rate"] == 1.0 and state.attributes["basis"] == "default"
    assert state.attributes["capped_lead"] == 120.0


async def test_room_sensor_uses_the_learnt_rate(hass: HomeAssistant, hass_storage, services) -> None:
    seed_store(
        hass_storage,
        t_rm=10.0,
        settings=LIVE,
        extra={"mechanisms": {"warming": {"a": 2.0, "b": 0.0, "runs": [[10.0, 2.0], [12.0, 2.0], [14.0, 2.0]], "max_runs": 30}}},
    )
    set_vtherm(hass, preset="eco", current=19.0, target=15.0, outdoor=5.0)
    set_numbers(hass, comfort=21.0)
    await setup_room(hass, make_entry())
    state = hass.states.get(ROOM)
    assert state.attributes["basis"] == "median" and state.attributes["rate"] == 2.0
    assert state.state == "69"  # 2 C at 2.0 C/h with the 1.15 factor is 69 minutes
    assert state.attributes["capped_lead"] == 69.0


async def test_room_sensor_is_zero_at_or_above_target(hass: HomeAssistant, hass_storage, services) -> None:
    await live_room(hass, hass_storage, current=21.4)
    state = hass.states.get(ROOM)
    assert state.state == "0" and state.attributes["capped_lead"] == 0.0
    assert state.attributes["deficit"] == -0.4


async def test_room_sensor_is_unknown_without_a_reading(hass: HomeAssistant, hass_storage, services) -> None:
    await live_room(hass, hass_storage)
    hass.states.async_set(VTHERM, "unavailable")
    await hass.async_block_till_done()
    state = hass.states.get(ROOM)
    assert state.state == "unknown" and state.attributes["target"] is None and state.attributes["basis"] is None
    set_vtherm(hass, preset="eco", current=19.0, target=15.0, outdoor=5.0)
    await hass.async_block_till_done()
    assert hass.states.get(ROOM).state == "138"


async def test_sensors_keep_updating_while_the_house_is_paused_and_write_nothing(
    hass: HomeAssistant, hass_storage, services, freezer
) -> None:
    today = dt_util.start_of_local_day()
    await tick(hass, freezer, local(today, 17, 0))
    room = await live_room(hass, hass_storage)
    services["set_value"].clear()
    await toggle(hass, PAUSED, True)
    assert room.dormant_reason == "paused"
    assert hass.states.get(ROOM).state == "207" and hass.states.get(HOUSE).state == "207"
    set_vtherm(hass, preset="eco", current=19.4, target=15.0, outdoor=5.0)  # the house warms up while nobody is in
    await hass.async_block_till_done()
    assert hass.states.get(ROOM).state == "110" and hass.states.get(HOUSE).state == "110"
    set_numbers(hass, comfort=22.0)  # the comfort target moves
    await tick(hass, freezer, local(today, 17, 6))
    assert hass.states.get(ROOM).state == "179" and hass.states.get(ROOM).attributes["target"] == 22.0
    assert services["set_preset"] == [] and services["set_value"] == []


async def test_comfort_target_falls_back_to_the_adaptive_target_without_a_number(hass: HomeAssistant, hass_storage, services) -> None:
    seed_store(hass_storage, t_rm=10.0, settings={"observe": True})  # an observing room needs no preset numbers
    set_vtherm(hass, preset="eco", current=18.0, target=15.0, outdoor=5.0)
    room = await setup_room(hass, make_entry())
    assert room.vtherm.preset_temp("comfort") is None
    state = hass.states.get(ROOM)
    assert state.attributes["target"] == room.comfort.quantised and state.state != "unknown"


# ---------------------------------------------------------------- the house sensor


BEDROOM = "climate.bedroom"
BEDROOM_STORE = "hearth.room.climate_bedroom"


async def two_rooms(hass: HomeAssistant, hass_storage, *, bedroom_settings: dict | None = None):
    hass_storage[BEDROOM_STORE] = {"version": 1, "key": BEDROOM_STORE, "data": {"settings": bedroom_settings or {}}}
    await live_room(hass, hass_storage)  # Living Room: 3 C short, 207 min
    hass.states.async_set(BEDROOM, "heat", {**vtherm_attrs(preset="eco", current=15.0, target=15.0, outdoor=5.0), "friendly_name": "Bedroom"})
    for preset, value in (("comfort", 21.0), ("eco", 15.0), ("boost", 22.0)):
        hass.states.async_set(f"number.bedroom_preset_{preset}_temp", str(value), {"min": 5, "max": 30, "step": 0.5})
    from .conftest import MockConfigEntry  # noqa: PLC0415

    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=BEDROOM,
        data={CONF_VTHERM: BEDROOM, CONF_ROOM_NAME: "Bedroom"},
        options={"base_comfort_temp": 20.5, "band_min": 18.0, "band_max": 22.0},
    )
    await setup_room(hass, entry)
    return entry


async def test_house_sensor_names_the_slowest_room(hass: HomeAssistant, hass_storage, services) -> None:
    await two_rooms(hass, hass_storage, bedroom_settings=LIVE)
    assert hass.states.get("sensor.hearth_bedroom_time_to_comfort").state == "414"  # 6 C short
    state = hass.states.get(HOUSE)
    assert state.state == "414" and state.attributes["room"] == "Bedroom"
    set_vtherm(hass, preset="eco", current=10.0, target=15.0, outdoor=5.0)  # the living room goes colder than the bedroom
    await hass.async_block_till_done()
    state = hass.states.get(HOUSE)
    assert state.state == "759" and state.attributes["room"] == "Living Room"


async def test_house_sensor_is_created_once_and_survives_a_reload(hass: HomeAssistant, hass_storage, services) -> None:
    entry = await two_rooms(hass, hass_storage, bedroom_settings=LIVE)
    registry = er.async_get(hass)
    houses = [e for e in registry.entities.values() if e.unique_id == f"{DOMAIN}_global_time_to_comfort_max"]
    assert len(houses) == 1 and houses[0].entity_id == HOUSE
    assert hass.states.get(HOUSE).state == "414"
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert len([e for e in registry.entities.values() if e.unique_id == f"{DOMAIN}_global_time_to_comfort_max"]) == 1
    assert hass.states.get(HOUSE).state == "414"


async def test_house_sensor_leaves_out_observing_rooms(hass: HomeAssistant, hass_storage, services) -> None:
    # The bedroom's settings are empty and it starts observing... make it observe explicitly
    await two_rooms(hass, hass_storage, bedroom_settings={**LIVE, "observe": True})
    assert hass.states.get("sensor.hearth_bedroom_time_to_comfort").state == "414"  # its own sensor still reports
    state = hass.states.get(HOUSE)
    assert state.state == "207" and state.attributes["room"] == "Living Room"


async def test_house_sensor_is_unknown_when_no_room_has_a_value(hass: HomeAssistant, hass_storage, services) -> None:
    await live_room(hass, hass_storage)
    hass.states.async_set(VTHERM, "unavailable")
    await hass.async_block_till_done()
    state = hass.states.get(HOUSE)
    assert state.state == "unknown" and state.attributes["room"] is None


async def test_the_pause_does_not_freeze_the_house_sensor_when_other_rooms_move(hass: HomeAssistant, hass_storage, services) -> None:
    await two_rooms(hass, hass_storage, bedroom_settings=LIVE)
    await toggle(hass, PAUSED, True)
    hass.states.async_set(
        BEDROOM, "heat", {**vtherm_attrs(preset="eco", current=20.0, target=15.0, outdoor=5.0), "friendly_name": "Bedroom"}
    )
    await hass.async_block_till_done()
    state = hass.states.get(HOUSE)
    assert state.state == "207" and state.attributes["room"] == "Living Room"
