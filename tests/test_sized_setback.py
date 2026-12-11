"""0.8.3 (D91): the cold-morning setback sized from each room's warming rate, through HA."""

from __future__ import annotations

import logging
from datetime import timedelta

from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.hearth import _merge_defaults
from custom_components.hearth.const import DEFAULTS, DOMAIN, STORAGE_KEY_GLOBAL

from .conftest import ECO_NUMBER, WEATHER, make_entry, seed_store, set_numbers, set_vtherm, setup_room
from .test_forecast_skip import install_weather, local, refresh_forecast
from .test_house_settings import set_number
from .test_schedule import opts

STATUS = "sensor.hearth_living_room_setback_status"
MAX_RAISE = "number.hearth_largest_setback_raise"


def learnt(rate: float) -> dict:
    """A warming model that gives `rate` C/h at any delta (five clean runs, no slope)."""
    return {"mechanisms": {"warming": {"a": rate, "b": 0.0, "runs": [[20.0, rate]] * 5, "max_runs": 30}}}


async def _night_room(hass, hass_storage, freezer, *, rate: float | None, eco: float = 16.0, morning_low: float = 5.0, **options):
    today = dt_util.start_of_local_day()
    freezer.move_to(local(today, 21, 31))
    seed_store(hass_storage, t_rm=10.0, settings={"setback": True}, extra=learnt(rate) if rate else None)
    set_vtherm(hass, preset="eco", current=18.0)
    set_numbers(hass, comfort=20.5, eco=eco)
    install_weather(hass, high=8.0, morning_low=morning_low)
    room = await setup_room(hass, make_entry(options=opts(**options)))
    await refresh_forecast(hass)
    return today, room


async def test_a_slow_learnt_room_gets_eco_raised_to_the_sized_value_and_restored(
    hass: HomeAssistant, hass_storage, services, freezer
) -> None:
    # comfort 20.5, 2.0 C/h, 120 min, safety 1.15: gap 3.48, start 17.02 -> 17.0. The morning (5 C) is above the
    # cold-morning number (2 C), so the old rule would have done nothing.
    today, room = await _night_room(hass, hass_storage, freezer, rate=2.0)
    assert services["set_value"][-1].data == {"entity_id": ECO_NUMBER, "value": 17.0}
    assert room.setback["active"] and room.setback["reason"] == "recovery_sized"
    attrs = hass.states.get(STATUS).attributes
    assert attrs["rate_used"] == 2.0 and attrs["rate_basis"] == "learned"
    assert attrs["start_needed"] == 17.02 and attrs["eco_chosen"] == 17.0 and attrs["raise_limited"] is False
    assert attrs["max_preheat_min_used"] == 120.0 and attrs["forecast_coldest"] == 5.0 == attrs["coldest_morning_forecast"]
    assert attrs["warm_by_block"] == local(today + timedelta(days=1), 6, 30).isoformat()
    assert attrs["reason"] == "recovery_sized"
    set_numbers(hass, eco=17.0)
    t = local(today + timedelta(days=1), 9, 1)
    freezer.move_to(t)
    async_fire_time_changed(hass, t)
    await hass.async_block_till_done()
    assert services["set_value"][-1].data == {"entity_id": ECO_NUMBER, "value": 16.0}
    assert room.setback["active"] is False and room.setback["restore_reason"] == "morning_recovery"


async def test_a_raise_held_by_the_largest_raise_is_flagged(hass: HomeAssistant, hass_storage, services, freezer) -> None:
    _today, room = await _night_room(hass, hass_storage, freezer, rate=1.0, eco=15.0)  # wants 19.0, limit 15 + 2
    assert services["set_value"][-1].data == {"entity_id": ECO_NUMBER, "value": 17.0}
    assert hass.states.get(STATUS).attributes["raise_limited"] is True
    assert room.setback["reason"] == "recovery_sized"


async def test_a_fast_learnt_room_gets_no_write(hass: HomeAssistant, hass_storage, services, freezer) -> None:
    _today, room = await _night_room(hass, hass_storage, freezer, rate=3.0, morning_low=-5.0)  # start 15.28 against eco 16
    assert services["set_value"] == []
    assert room.setback["active"] is False and room.setback["reason"] == "recovery_fits"
    attrs = hass.states.get(STATUS).attributes
    assert attrs["start_needed"] == 15.28 and attrs["rate_basis"] == "learned" and attrs["eco_chosen"] is None


async def test_an_unlearnt_room_follows_the_old_threshold_rule(hass: HomeAssistant, hass_storage, services, freezer) -> None:
    _today, room = await _night_room(hass, hass_storage, freezer, rate=None, eco=15.0, morning_low=-1.0)
    assert services["set_value"][-1].data == {"entity_id": ECO_NUMBER, "value": 16.0}  # the fixed 1.0 C
    assert room.setback["reason"] == "cold_morning"
    assert hass.states.get(STATUS).attributes["rate_basis"] == "fallback"


async def test_an_unlearnt_room_on_a_mild_morning_is_left_alone(hass: HomeAssistant, hass_storage, services, freezer) -> None:
    _today, room = await _night_room(hass, hass_storage, freezer, rate=None, eco=15.0, morning_low=5.0)
    assert services["set_value"] == [] and room.setback["reason"] == "morning_mild"


async def test_a_learnt_room_with_no_morning_warm_by_block_gets_no_raise(hass: HomeAssistant, hass_storage, services, freezer) -> None:
    _today, room = await _night_room(hass, hass_storage, freezer, rate=1.0, eco=15.0, schedule={})
    assert services["set_value"] == [] and room.setback["reason"] == "no_warm_by_block"


# ------------------------------------------------------------------ the largest raise as a house value, and the old YAML key


async def test_the_largest_raise_is_a_house_value_on_the_device(hass: HomeAssistant, hass_storage, services, freezer) -> None:
    _today, room = await _night_room(hass, hass_storage, freezer, rate=1.0, eco=15.0)
    state = hass.states.get(MAX_RAISE)
    assert state.state == "2.0" and state.attributes["source"] == "default" and state.attributes["unit_of_measurement"] == "°C"
    assert state.attributes["min"] == 0.5 and state.attributes["max"] == 6.0 and state.attributes["step"] == 0.5
    await set_number(hass, MAX_RAISE, 4.0)
    assert room.const("setback_max_raise") == 4.0
    assert hass.states.get(MAX_RAISE).attributes["source"] == "device"
    assert hass_storage[STORAGE_KEY_GLOBAL]["data"]["settings"] == {"setback_max_raise": 4.0}


async def test_the_old_yaml_key_sets_the_largest_raise_and_the_log_says_so(
    hass: HomeAssistant, hass_storage, services, freezer, caplog
) -> None:
    caplog.set_level(logging.WARNING, logger="custom_components.hearth")
    today = dt_util.start_of_local_day()
    freezer.move_to(local(today, 21, 0))
    seed_store(hass_storage, t_rm=10.0, settings={"setback": True})
    set_vtherm(hass, preset="eco", current=18.0)
    set_numbers(hass)
    assert await async_setup_component(hass, DOMAIN, {DOMAIN: {"advanced": {"setback_reduction": 3.5}}})
    room = await setup_room(hass, make_entry(options=opts()))
    assert room.const("setback_max_raise") == 3.5
    assert "setback_reduction is deprecated" in caplog.text
    state = hass.states.get(MAX_RAISE)
    assert state.state == "3.5" and state.attributes["source"] == "yaml"


def test_the_merge_reads_both_keys_and_prefers_the_new_one(caplog) -> None:
    caplog.set_level(logging.WARNING, logger="custom_components.hearth")
    assert _merge_defaults({"setback_reduction": 3})["setback_max_raise"] == 3.0
    assert caplog.text.count("deprecated") == 1
    assert _merge_defaults({"setback_reduction": 3, "setback_max_raise": 1.5})["setback_max_raise"] == 1.5
    assert "setback_reduction" not in DEFAULTS and DEFAULTS["setback_max_raise"] == 2.0
    assert _merge_defaults({})["setback_fallback_raise"] == 1.0
