"""D90: house values on the Hearth device (numbers and a switch), over `hearth: advanced:` and under a room's own option."""

from __future__ import annotations

import logging

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from custom_components.hearth.const import DOMAIN, STORAGE_KEY_GLOBAL

from .conftest import make_entry, seed_store, set_numbers, set_vtherm, setup_room
from .test_forecast_skip import local
from .test_preheat_and_performance import ALL, NEXT, _room_at_4
from .test_schedule import opts, tick

LONGEST = "number.hearth_longest_preheat"
FASTEST = "number.hearth_fastest_warming_rate"
STANDDOWN_LEN = "number.hearth_stand_down_length"
TODAY_WEIGHT = "number.hearth_today_s_outdoor_weight"
LEARN_AUTO = "switch.hearth_learn_from_automations"


async def set_number(hass: HomeAssistant, entity_id: str, value: float) -> None:
    """Through the entity itself: the `services` fixture mocks number.set_value (the VTherm write channel)."""
    entity = hass.data["number"].get_entity(entity_id)
    await entity.async_set_native_value(value)
    await hass.async_block_till_done()


def seed_global(hass_storage: dict, settings: dict) -> None:
    hass_storage[STORAGE_KEY_GLOBAL] = {
        "version": 1,
        "key": STORAGE_KEY_GLOBAL,
        "data": {"active": True, "paused": False, "settings": settings},
    }


async def test_the_house_values_are_on_the_hearth_device_with_their_defaults(hass: HomeAssistant, hass_storage, services, freezer) -> None:
    await _room_at_4(hass, hass_storage, freezer, current=19.0)
    expected = {LONGEST: "120.0", FASTEST: "3.0", STANDDOWN_LEN: "180.0", TODAY_WEIGHT: "0.4", LEARN_AUTO: "off"}
    for entity_id, value in expected.items():
        state = hass.states.get(entity_id)
        assert state is not None, entity_id
        assert state.state == value, entity_id
        assert state.attributes["source"] == "default" and state.attributes["yaml_value"] is None
        assert "description" in state.attributes
    assert hass.states.get(LONGEST).attributes["unit_of_measurement"] == "min"


async def test_a_house_value_set_on_the_device_reaches_every_room_at_once_and_is_saved(
    hass: HomeAssistant, hass_storage, services, freezer
) -> None:
    _today, room = await _room_at_4(hass, hass_storage, freezer, current=17.0)
    assert room.preheat_plan.capped and room.preheat_plan.max_preheat_min == 120
    await set_number(hass, LONGEST, 300)
    assert room.const("max_preheat_min") == 300.0
    assert not room.preheat_plan.capped and room.preheat_plan.max_preheat_min == 300  # re-evaluated, not at the next poll
    assert hass.states.get(NEXT).attributes["preheat_max_min"] == 300
    state = hass.states.get(LONGEST)
    assert state.state == "300.0" and state.attributes["source"] == "device"
    saved = hass_storage[STORAGE_KEY_GLOBAL]["data"]
    assert saved["settings"] == {"max_preheat_min": 300}


async def test_a_rooms_own_value_still_wins_over_the_house_value(hass: HomeAssistant, hass_storage, services, freezer) -> None:
    _today, room = await _room_at_4(hass, hass_storage, freezer, current=17.0, max_preheat_min=200)
    await set_number(hass, LONGEST, 300)
    assert room.const("max_preheat_min") == 200


async def test_the_device_value_wins_over_the_yaml_and_the_log_says_so(
    hass: HomeAssistant, hass_storage, services, freezer, caplog
) -> None:
    today = dt_util.start_of_local_day()
    await tick(hass, freezer, local(today, 4, 0))
    seed_global(hass_storage, {"max_preheat_min": 240, "learn_from_automations": True})
    seed_store(hass_storage, t_rm=10.0, settings=ALL)
    set_vtherm(hass, preset="eco", current=19.0, target=15.0, outdoor=5.0)
    set_numbers(hass, comfort=20.5)
    caplog.set_level(logging.INFO, logger="custom_components.hearth")
    assert await async_setup_component(hass, DOMAIN, {DOMAIN: {"advanced": {"max_preheat_min": 180, "rate_max": 6}}})
    room = await setup_room(hass, make_entry(options=opts()))
    assert room.const("max_preheat_min") == 240  # the device value
    assert room.const("rate_max") == 6.0  # YAML, nothing set on the device
    assert room.const("learn_from_automations") is True
    assert "max_preheat_min is 180 in the YAML but 240 is set on the Hearth device" in caplog.text
    longest, fastest = hass.states.get(LONGEST), hass.states.get(FASTEST)
    assert longest.state == "240.0" and longest.attributes["source"] == "device" and longest.attributes["yaml_value"] == 180
    assert fastest.state == "6.0" and fastest.attributes["source"] == "yaml" and fastest.attributes["yaml_value"] == 6.0
    assert hass.states.get(LEARN_AUTO).state == "on"


async def test_an_invalid_stored_house_value_is_dropped(hass: HomeAssistant, hass_storage, services, freezer, caplog) -> None:
    seed_global(hass_storage, {"max_preheat_min": "lots", "not_a_house_value": 1})
    _today, room = await _room_at_4(hass, hass_storage, freezer, current=19.0)
    assert room.const("max_preheat_min") == 120
    assert "stored house value 'lots' for max_preheat_min is invalid" in caplog.text
    assert hass.data[DOMAIN]["global"].settings == {}


async def test_the_learn_from_automations_switch_changes_what_is_learnt(hass: HomeAssistant, hass_storage, services, freezer) -> None:
    _today, room = await _room_at_4(hass, hass_storage, freezer, current=19.0)
    await hass.services.async_call("switch", "turn_on", {"entity_id": LEARN_AUTO}, blocking=True)
    await hass.async_block_till_done()
    assert room.const("learn_from_automations") is True
    assert hass.states.get(LEARN_AUTO).state == "on"
    await hass.services.async_call("switch", "turn_off", {"entity_id": LEARN_AUTO}, blocking=True)
    await hass.async_block_till_done()
    assert room.const("learn_from_automations") is False
    assert hass_storage[STORAGE_KEY_GLOBAL]["data"]["settings"] == {"learn_from_automations": False}


async def test_a_new_stand_down_length_applies_to_the_next_stand_down_only(hass: HomeAssistant, hass_storage, services, freezer) -> None:
    today, room = await _room_at_4(hass, hass_storage, freezer, current=19.0)
    room._start_standdown(local(today, 4, 0), "test")
    until = room.standdown.until
    await set_number(hass, STANDDOWN_LEN, 60)
    assert room.standdown.until == until  # the running one keeps its end
    room._start_standdown(local(today, 4, 1), "test")
    assert room.standdown.until == local(today, 5, 1)


async def test_a_new_todays_weight_applies_without_waiting_for_the_refresh(hass: HomeAssistant, hass_storage, services, freezer) -> None:
    today, room = await _room_at_4(hass, hass_storage, freezer, current=19.0)
    now = local(today, 4, 0)
    first = room.comfort_running_mean(now)
    await set_number(hass, TODAY_WEIGHT, 0)
    assert room._trm_effective[2][2] == 0.0
    assert room.comfort_running_mean(now) == pytest.approx(room.running_mean.t_rm)
    assert first is not None
