"""D82: a write that fails is owed, not applied. The state that says "done" does not move, the write log does not claim a write
that did not happen, one short retry is armed, and a write that keeps failing neither spins nor floods the log.

The failure played here is the one from the live house: the service call raises (Home Assistant refusing events while its
queue is over the guard), before anything reaches the VTherm.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.hearth.const import DOMAIN

from .conftest import COMFORT_NUMBER, ECO_NUMBER, VTHERM, make_entry, seed_store, set_numbers, set_vtherm, setup_room
from .test_arrival import TURN_ON, expect, hvac, paused_room, presets  # noqa: F401  (hvac is a fixture)
from .test_forecast_skip import install_weather, local, refresh_forecast
from .test_hold import hold
from .test_schedule import opts, tick
from .test_scheduler_source import SOURCES, env, source_options  # noqa: F401  (env is a fixture)

GUARD = "Event call_service not fired: more than 10000 events were queued by event listeners while dispatching a single event"


def failing(hass: HomeAssistant, domain: str, service: str) -> dict:
    """Replace a service with one that raises while `fail` is true. Every call is kept in `calls`."""
    state: dict = {"fail": True, "calls": []}

    async def handler(call) -> None:
        state["calls"].append(call)
        if state["fail"]:
            raise HomeAssistantError(GUARD)

    hass.services.async_register(domain, service, handler)
    return state


async def advance(hass: HomeAssistant, freezer, seconds: float) -> datetime:
    at = dt_util.utcnow() + timedelta(seconds=seconds)
    freezer.move_to(at)
    async_fire_time_changed(hass, at)
    await hass.async_block_till_done()
    return at


def written(room, entity_id: str, value) -> bool:
    """Does the write log say Hearth wrote `value` to `entity_id`?"""
    want = f"{float(value):.2f}" if isinstance(value, (int, float)) else value
    return any(r.entity_id == entity_id and r.value == want for r in room.write_log.records)


async def comfort_block_room(hass, hass_storage, services, freezer, **extra):
    """05:00 on eco, the 06:30 block wants comfort. Returns the day's start and the room."""
    today = dt_util.start_of_local_day()
    await tick(hass, freezer, local(today, 5, 0))
    seed_store(hass_storage, t_rm=10.0, settings={"schedule": True, **extra})
    set_vtherm(hass, preset="eco", current=18.0)
    set_numbers(hass)
    room = await setup_room(hass, make_entry(options=opts()))
    return today, room


# ---------------------------------------------------------------- the preset write


async def test_a_preset_write_that_fails_is_not_recorded_as_applied_and_is_retried(
    hass: HomeAssistant, hass_storage, services, freezer, caplog
) -> None:
    today, room = await comfort_block_room(hass, hass_storage, services, freezer)
    eco_key, eco_at = room.sched["applied_key"], room.sched["applied_at"]
    assert eco_key.endswith("|eco")
    boom = failing(hass, "climate", "set_preset_mode")
    with caplog.at_level(logging.WARNING):
        await tick(hass, freezer, local(today, 6, 30, 3))
    assert {c.data["preset_mode"] for c in boom["calls"]} == {"comfort"}
    # Each trigger that falls in this instant (the poll tick, the decision-time tick, the block timer) runs its own
    # evaluation and tries once, so how many attempts there are depends on which of them line up: a few, never a spin (D83).
    first = len(boom["calls"])
    assert 1 <= first <= 5
    # nothing says it happened
    assert room.sched["applied_key"] == eco_key and room.sched["applied_at"] == eco_at
    assert not written(room, VTHERM, "comfort")
    assert room.last_write is None
    assert room.diagnostics()["writes_owed"].keys() == {"preset"}
    assert "setting preset comfort failed" in caplog.text
    # and it does not go round again by itself
    await hass.async_block_till_done()
    assert len(boom["calls"]) == first
    # the call works again: the one retry writes it
    boom["fail"] = False
    await advance(hass, freezer, 31)
    assert len(boom["calls"]) == first + 1
    assert room.sched["applied_key"].endswith("|comfort") and room.sched["applied_by"] == "schedule"
    assert written(room, VTHERM, "comfort")
    assert room.last_write["preset"] == "comfort"
    assert room.diagnostics()["writes_owed"] == {}
    assert "went through after" in caplog.text


async def test_a_write_that_keeps_failing_does_not_spin_and_logs_sparingly(
    hass: HomeAssistant, hass_storage, services, freezer, caplog
) -> None:
    today, room = await comfort_block_room(hass, hass_storage, services, freezer)
    boom = failing(hass, "climate", "set_preset_mode")
    with caplog.at_level(logging.WARNING):
        await tick(hass, freezer, local(today, 6, 30, 3))
        first = len(boom["calls"])
        # no time passes: no further attempt, however long the loop is left to settle
        for _ in range(5):
            await hass.async_block_till_done()
        assert len(boom["calls"]) == first
        assert room._retry_unsub is not None  # exactly one retry pending
        # ten minutes of it: the retries back off (30 s, 60 s, 120 s, ...), so far fewer than one a minute
        for _ in range(10):
            await advance(hass, freezer, 60)
            assert room._retry_unsub is not None
        attempts = len(boom["calls"])
        assert first + 3 <= attempts <= 12
        assert caplog.text.count("setting preset comfort failed") == 1  # said once
        # past the quiet period it says so again, with the count
        for _ in range(4):
            await advance(hass, freezer, 301)
    assert caplog.text.count("setting preset comfort failed") == 1
    assert 1 <= caplog.text.count("setting preset comfort is still failing") <= 2
    assert room.sched["applied_key"].endswith("|eco") and not written(room, VTHERM, "comfort")
    # recovery is said once, and the retry timer is gone afterwards
    boom["fail"] = False
    await advance(hass, freezer, 301)
    assert room.sched["applied_key"].endswith("|comfort")
    assert caplog.text.count("went through after") == 1
    await advance(hass, freezer, 301)
    assert room._retry_unsub is None


async def test_an_external_change_after_a_failed_write_is_not_mistaken_for_hearths_own(
    hass: HomeAssistant, hass_storage, services, freezer
) -> None:
    today, room = await comfort_block_room(hass, hass_storage, services, freezer)
    failing(hass, "climate", "set_preset_mode")
    await tick(hass, freezer, local(today, 6, 30, 3))
    assert not room.write_log.made_by_us(VTHERM, "comfort", dt_util.utcnow(), timedelta(minutes=3))
    # somebody sets comfort by hand a few seconds later: before D82 the record of the failed write made this look like Hearth's
    freezer.move_to(local(today, 6, 30, 20))
    set_vtherm(hass, preset="comfort", current=18.0, user_id="someone")
    await hass.async_block_till_done()
    assert room.last_external_change["to"] == "comfort"
    assert room.last_external_change["origin"] == "human"


# ---------------------------------------------------------------- the preset number


async def test_a_preset_temperature_write_that_fails_is_not_recorded_and_is_retried(
    hass: HomeAssistant, hass_storage, services, freezer, caplog
) -> None:
    seed_store(hass_storage, t_rm=10.0)
    set_vtherm(hass, preset="comfort", current=18.0)
    set_numbers(hass, comfort=19.0)  # the adaptive target is not 19
    boom = failing(hass, "number", "set_value")
    room = await setup_room(hass, make_entry())
    assert [c.data["entity_id"] for c in boom["calls"]] == [COMFORT_NUMBER]
    assert room.last_written == {} and room.last_write is None
    assert not written(room, COMFORT_NUMBER, boom["calls"][0].data["value"])
    assert room.diagnostics()["writes_owed"].keys() == {"preset_temp:comfort"}
    await hass.async_block_till_done()
    assert len(boom["calls"]) == 1
    boom["fail"] = False
    await advance(hass, freezer, 31)
    assert len(boom["calls"]) == 2
    assert room.last_written["comfort"] == boom["calls"][1].data["value"]
    assert written(room, COMFORT_NUMBER, room.last_written["comfort"])
    assert room.last_write["preset"] == "comfort"
    assert room.diagnostics()["writes_owed"] == {}


async def test_a_preset_temperature_that_keeps_failing_is_one_attempt_per_backoff_not_a_loop(
    hass: HomeAssistant, hass_storage, services, freezer, caplog
) -> None:
    seed_store(hass_storage, t_rm=10.0)
    set_vtherm(hass, preset="comfort", current=18.0)
    set_numbers(hass, comfort=19.0)
    boom = failing(hass, "number", "set_value")
    with caplog.at_level(logging.WARNING):
        room = await setup_room(hass, make_entry())
        for _ in range(6):
            await hass.async_block_till_done()
        assert len(boom["calls"]) == 1
        for _ in range(8):
            await advance(hass, freezer, 120)
    assert 3 <= len(boom["calls"]) <= 14
    assert room._retry_unsub is not None
    assert caplog.text.count("writing comfort=") <= 2


# ---------------------------------------------------------------- the Scheduler switch


async def test_a_scheduler_switch_off_that_fails_leaves_the_take_over_owed_and_says_so_once(hass: HomeAssistant, hass_storage, env, caplog) -> None:
    seed_store(hass_storage, t_rm=10.0, settings={"schedule": True})
    flaky = failing(hass, "switch", "turn_off")
    env.entities, live = set(), env.entities  # while the call raises the fake Scheduler does not see it
    with caplog.at_level(logging.WARNING):
        room = await setup_room(hass, make_entry(options=source_options()))
        for _ in range(3):
            await hass.async_block_till_done()
    assert len(flaky["calls"]) >= 1
    assert not room.took_over and room._managed_ids == set() and room._taken_ids == []
    assert hass.states.get(SOURCES[0]).state == "on"
    assert any(k.startswith("switch.turn_off:") for k in room.diagnostics()["writes_owed"])
    assert caplog.text.count(f"switch.turn_off on {SOURCES[0]} failed") == 1
    calls_before = len(flaky["calls"])
    await hass.async_block_till_done()
    assert len(flaky["calls"]) == calls_before  # not spinning


async def test_a_scheduler_switch_off_that_fails_is_retried_after_the_short_delay(hass: HomeAssistant, hass_storage, env, freezer) -> None:
    seed_store(hass_storage, t_rm=10.0, settings={"schedule": True})
    flaky = failing(hass, "switch", "turn_off")
    env.entities, live = set(), env.entities
    room = await setup_room(hass, make_entry(options=source_options()))
    await hass.async_block_till_done()
    assert not room.took_over
    flaky["fail"] = False
    env.entities = live
    await advance(hass, freezer, 31)
    assert room.took_over
    assert room._managed_ids == set(SOURCES) and sorted(room._taken_ids) == sorted(SOURCES)
    assert hass.states.get(SOURCES[0]).state == "off"
    assert room.diagnostics()["writes_owed"] == {}


async def test_a_hand_back_that_fails_keeps_the_room_owning_the_sources_until_it_works(hass: HomeAssistant, hass_storage, env, freezer) -> None:
    seed_store(hass_storage, t_rm=10.0, settings={"schedule": True})
    room = await setup_room(hass, make_entry(options=source_options()))
    assert room.took_over
    flaky = failing(hass, "switch", "turn_on")
    env.entities, live = set(), env.entities
    await room.async_set_setting("schedule", False)
    await hass.async_block_till_done()
    assert len(flaky["calls"]) >= 1
    assert room.took_over and room._managed_ids == set(SOURCES) and sorted(room._taken_ids) == sorted(SOURCES)
    flaky["fail"] = False
    env.entities = live
    await advance(hass, freezer, 31)
    assert not room.took_over and room._managed_ids == set()
    assert hass.states.get(SOURCES[0]).state == "on"


# ---------------------------------------------------------------- arrival and hold


async def test_an_arrival_start_whose_preset_write_fails_does_not_start_and_is_retried(
    hass: HomeAssistant, hass_storage, services, hvac, freezer, caplog  # noqa: F811
) -> None:
    today, room = await paused_room(hass, hass_storage, services, freezer, settings={"adaptive": False})
    log_before, last_before = room.write_log.to_list(), room.last_write  # the room preheated for the 17:00 block before it was paused
    boom = failing(hass, "climate", "set_preset_mode")
    await expect(hass, eta_minutes=360, source="eta")
    await tick(hass, freezer, local(today, 19, 0, 10))
    assert {c.data["preset_mode"] for c in boom["calls"]} == {"comfort"}
    first = len(boom["calls"])
    assert room.arrival_latch is None
    assert room.write_log.to_list() == log_before and room.last_write == last_before  # the failed attempt left no trace
    assert room.diagnostics()["writes_owed"].keys() == {"preset"}
    await hass.async_block_till_done()
    assert len(boom["calls"]) == first
    boom["fail"] = False
    await advance(hass, freezer, 31)
    assert len(boom["calls"]) == first + 1 and room.arrival_latch is not None
    assert room.write_log.to_list() != log_before and room.last_write["preset"] == "comfort" and room.last_write != last_before


async def test_a_hold_that_cannot_turn_the_thermostat_on_does_not_start_and_is_retried(
    hass: HomeAssistant, hass_storage, services, hvac, freezer  # noqa: F811
) -> None:
    today, room = await paused_room(hass, hass_storage, services, freezer, at=(12, 0), state="off", entry_options=TURN_ON)
    boom = failing(hass, "climate", "set_hvac_mode")
    await hold(hass, preset="comfort", minutes=120)
    assert [c.data["hvac_mode"] for c in boom["calls"]] == ["heat"]
    assert room.hold_state is not None and not room.hold_started
    assert presets(services) == []  # the preset is not set on a thermostat that is still off
    assert not written(room, VTHERM, "hvac_heat")
    assert room.diagnostics()["writes_owed"].keys() == {"hvac_mode"}
    await hass.async_block_till_done()
    assert len(boom["calls"]) == 1
    boom["fail"] = False
    await advance(hass, freezer, 31)
    assert len(boom["calls"]) == 2 and room.hold_started
    assert room.hold_state["restore"]["hvac_set"] is True and room.hold_state["restore"]["hvac_mode"] == "off"
    assert written(room, VTHERM, "hvac_heat")


async def test_a_hold_whose_preset_fails_after_the_thermostat_came_on_still_puts_it_back_off(
    hass: HomeAssistant, hass_storage, services, hvac, freezer  # noqa: F811
) -> None:
    today, room = await paused_room(hass, hass_storage, services, freezer, at=(12, 0), state="off", entry_options=TURN_ON)
    boom = failing(hass, "climate", "set_preset_mode")
    await hold(hass, preset="comfort", minutes=120)
    assert len(hvac) == 1 and not room.hold_started  # on, but no preset yet
    set_vtherm(hass, "heat", preset="eco", current=18.0, target=15.0, outdoor=5.0)  # the VTherm is on now
    await hass.async_block_till_done()
    boom["fail"] = False
    await advance(hass, freezer, 31)
    assert room.hold_started
    assert len(hvac) == 1  # not turned on a second time
    assert room.hold_state["restore"]["hvac_set"] is True and room.hold_state["restore"]["hvac_mode"] == "off"


async def test_a_hold_put_back_that_fails_is_kept_and_retried(hass: HomeAssistant, hass_storage, services, hvac, freezer) -> None:  # noqa: F811
    today, room = await paused_room(hass, hass_storage, services, freezer, at=(12, 0))
    await hold(hass, preset="comfort", minutes=60)
    set_vtherm(hass, preset="comfort", current=18.5, target=20.5, outdoor=5.0)
    await hass.async_block_till_done()
    boom = failing(hass, "climate", "set_preset_mode")
    await tick(hass, freezer, local(today, 13, 1))
    assert [c.data["preset_mode"] for c in boom["calls"]] == ["eco"]
    assert room.hold_state is not None and room.hold_state["ending"] == "expired"
    assert not written(room, VTHERM, "eco")
    await hass.async_block_till_done()
    assert len(boom["calls"]) == 1
    boom["fail"] = False
    await advance(hass, freezer, 31)
    assert room.hold_state is None and len(boom["calls"]) == 2
    assert written(room, VTHERM, "eco")


# ---------------------------------------------------------------- skip and setback


async def test_a_skip_whose_eco_write_fails_has_not_started_and_decides_again(hass: HomeAssistant, hass_storage, services, freezer) -> None:
    today = dt_util.start_of_local_day()
    freezer.move_to(local(today, 6, 0))
    seed_store(hass_storage, t_rm=10.0, settings={"skip": True})
    set_vtherm(hass, preset="comfort", current=18.0, outdoor=12.0)
    set_numbers(hass)
    from .conftest import WEATHER

    hass.states.async_set(WEATHER, "cloudy")
    room = await setup_room(hass, make_entry(options={"weather_entity_id": WEATHER}))
    install_weather(hass, high=19.0)
    await refresh_forecast(hass)
    boom = failing(hass, "climate", "set_preset_mode")
    await tick(hass, freezer, local(today, 6, 46))
    assert {c.data["preset_mode"] for c in boom["calls"]} == {"eco"}
    assert room.skip["status"] != "active" and room.skip.get("decided_date") != today.isoformat()
    assert not written(room, VTHERM, "eco")
    boom["fail"] = False
    await advance(hass, freezer, 31)
    assert room.skip["status"] == "active" and room.skip["previous_preset"] == "comfort"
    assert written(room, VTHERM, "eco")
    # and the end: the restore fails, the skip stays active, then it goes back
    set_vtherm(hass, preset="eco", current=18.0, outdoor=12.0)
    await hass.async_block_till_done()
    boom["fail"] = True
    await tick(hass, freezer, local(today, 16, 31))
    assert boom["calls"][-1].data["preset_mode"] == "comfort"
    assert room.skip["status"] == "active" and room.skip["ending"]["reason"] == "ended"
    assert not written(room, VTHERM, "comfort")
    boom["fail"] = False
    await advance(hass, freezer, 61)
    assert room.skip["status"] == "idle" and room.skip["end_reason"] == "ended" and "ending" not in room.skip
    assert written(room, VTHERM, "comfort")


async def test_a_setback_whose_eco_write_fails_is_not_decided_and_a_restore_that_fails_leaves_it_active(
    hass: HomeAssistant, hass_storage, services, freezer
) -> None:
    from .conftest import WEATHER

    today = dt_util.start_of_local_day()
    freezer.move_to(local(today, 21, 0))
    seed_store(hass_storage, t_rm=10.0, settings={"setback": True})
    set_vtherm(hass, preset="eco", current=18.0)
    set_numbers(hass, eco=15.0)
    install_weather(hass, high=8.0, morning_low=-1.0)
    room = await setup_room(hass, make_entry(options={"weather_entity_id": WEATHER}))
    await refresh_forecast(hass)
    boom = failing(hass, "number", "set_value")
    await tick(hass, freezer, local(today, 21, 31))
    assert {c.data["entity_id"] for c in boom["calls"]} == {ECO_NUMBER}
    assert room.setback["active"] is False and "decided_date" not in room.setback and room.setback["pending_reason"] == "write_failed"
    assert not written(room, ECO_NUMBER, 16.0)
    boom["fail"] = False
    await advance(hass, freezer, 31)
    assert room.setback["active"] is True and room.setback["decided_date"] == dt_util.as_local(today).date().isoformat()
    assert written(room, ECO_NUMBER, 16.0)
    # morning: the restore fails, the setback stays active, then eco goes back
    set_numbers(hass, eco=16.0)
    boom["fail"] = True
    await tick(hass, freezer, local(today + timedelta(days=1), 9, 1))
    assert boom["calls"][-1].data == {"entity_id": ECO_NUMBER, "value": 15.0}
    assert room.setback["active"] is True and room.setback.get("restored_at") is None
    boom["fail"] = False
    await advance(hass, freezer, 61)
    assert room.setback["active"] is False and room.setback["restore_reason"] == "morning_recovery"
    assert written(room, ECO_NUMBER, 15.0)


# ---------------------------------------------------------------- the retry is cleaned up


async def test_the_retry_is_cancelled_when_the_room_unloads(hass: HomeAssistant, hass_storage, services, freezer) -> None:
    today, room = await comfort_block_room(hass, hass_storage, services, freezer)
    failing(hass, "climate", "set_preset_mode")
    await tick(hass, freezer, local(today, 6, 30, 3))
    assert room._retry_unsub is not None
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert room._retry_unsub is None


async def test_a_write_that_went_through_is_still_read_as_hearths_own(hass: HomeAssistant, hass_storage, services, freezer) -> None:
    """The write log still does its job for writes that went through."""
    today, room = await comfort_block_room(hass, hass_storage, services, freezer)
    await tick(hass, freezer, local(today, 6, 30, 3))
    assert written(room, VTHERM, "comfort")
    set_vtherm(hass, preset="comfort", current=18.0)
    await hass.async_block_till_done()
    assert room.last_external_change is None
