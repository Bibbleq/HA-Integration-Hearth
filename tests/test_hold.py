"""D79 and D80: holds and the missed block. A hold is an instruction Hearth follows and forgets: it acts in a paused house,
survives the pause ending, is never learnt from, and ends at its own time or when a person changes the room."""

from __future__ import annotations

from datetime import timedelta

import pytest
from homeassistant.const import EVENT_CALL_SERVICE
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_capture_events, async_mock_service

from custom_components.hearth.const import DOMAIN
from custom_components.hearth.hearth_call import PARENT_CONTEXT_ID

from .conftest import VTHERM, make_entry, seed_store, set_numbers, set_vtherm, setup_room
from .test_arrival import DORMANT, LIVE, NEXT, TURN_ON, paused_room, presets, same, temps  # noqa: F401  (temps is a fixture)
from .test_forecast_skip import install_weather, local, refresh_forecast
from .test_house_settings import seed_global
from .test_pause_and_origin import PAUSED, automation, human, toggle
from .test_profiles import live_room as scheduler_room
from .test_profiles import preset_calls
from .test_schedule import opts, tick
from .test_scheduler_source import WEEKDAY_ID, WEEKEND_ID, env  # noqa: F401  (env is a fixture)
from .test_startup import initialising


async def hold(hass: HomeAssistant, **data) -> None:
    data.setdefault("rooms", ["Living Room"])
    await hass.services.async_call(DOMAIN, "hold", data, blocking=True)
    await hass.async_block_till_done()


async def clear(hass: HomeAssistant) -> None:
    await hass.services.async_call(DOMAIN, "clear_hold", {"rooms": ["Living Room"]}, blocking=True)
    await hass.async_block_till_done()


@pytest.fixture
def hvac(hass: HomeAssistant, services):
    return async_mock_service(hass, "climate", "set_hvac_mode")


async def live_room(hass, hass_storage, services, freezer, *, at=(12, 0), settings=None, **vtherm):
    """An unpaused room."""
    today = dt_util.start_of_local_day()
    await tick(hass, freezer, local(today, *at))
    seed_store(hass_storage, t_rm=10.0, settings={**LIVE, **(settings or {})})
    set_vtherm(hass, **{"preset": "eco", "current": 18.0, "target": 15.0, "outdoor": 5.0, **vtherm})
    set_numbers(hass)
    room = await setup_room(hass, make_entry(options=opts()))
    services["set_preset"].clear()
    return today, room


# ---------------------------------------------------------------- in a paused house


async def test_a_hold_in_a_paused_room_acts_at_once_and_survives_the_pause_ending(hass: HomeAssistant, hass_storage, services, hvac, freezer) -> None:
    today, room = await paused_room(hass, hass_storage, services, freezer, at=(12, 0))
    await hold(hass, preset="comfort", minutes=180, reason="guest arriving")
    assert presets(services) == ["comfort"] and room.dormant_reason == "paused"
    attrs = hass.states.get(NEXT).attributes
    assert attrs["hold"]["preset"] == "comfort" and attrs["hold"]["started"] is True and attrs["hold"]["reason"] == "guest arriving"
    assert same(attrs["hold"]["until"], local(today, 15, 0))
    assert hass.states.get(NEXT).state == "comfort until 15:00 (hold)"
    set_vtherm(hass, preset="comfort", current=18.5, target=20.5, outdoor=5.0)
    await hass.async_block_till_done()
    await toggle(hass, PAUSED, False)  # the house comes home: the 09:00 eco block would be written without the hold
    assert presets(services) == ["comfort"] and room.hold_state is not None
    await tick(hass, freezer, local(today, 14, 30))
    assert presets(services) == ["comfort"]


async def test_a_hold_that_ends_while_paused_restores_and_says_so(hass: HomeAssistant, hass_storage, services, hvac, freezer) -> None:
    today, room = await paused_room(hass, hass_storage, services, freezer, at=(12, 0))
    ended = async_capture_events(hass, "hearth_hold_ended")
    expired = async_capture_events(hass, "hearth_arrival_expired")
    await hold(hass, preset="comfort", minutes=60)
    set_vtherm(hass, preset="comfort", current=18.5, target=20.5, outdoor=5.0)
    await hass.async_block_till_done()
    await tick(hass, freezer, local(today, 13, 1))
    assert presets(services) == ["comfort", "eco"] and room.hold_state is None
    assert [e.data["why"] for e in ended] == ["expired"] and ended[0].data["room"] == "Living Room"
    assert len(expired) == 1 and expired[0].data["restored"] is True and expired[0].data["reason"] == "expired"
    assert hass.states.get(NEXT).attributes["hold"] is None


async def test_clear_hold_restores_in_a_paused_house_and_applies_the_schedule_otherwise(hass: HomeAssistant, hass_storage, services, hvac, freezer) -> None:
    today, room = await paused_room(hass, hass_storage, services, freezer, at=(12, 0))
    ended = async_capture_events(hass, "hearth_hold_ended")
    await hold(hass, preset="comfort", minutes=120)
    set_vtherm(hass, preset="comfort", current=18.5, target=20.5, outdoor=5.0)
    await hass.async_block_till_done()
    await clear(hass)
    assert presets(services) == ["comfort", "eco"] and [e.data["why"] for e in ended] == ["cleared"]
    await clear(hass)  # nothing to clear: quiet
    assert len(ended) == 1


async def test_clearing_a_hold_in_a_home_room_applies_the_current_block(hass: HomeAssistant, hass_storage, services, hvac, freezer) -> None:
    today, room = await live_room(hass, hass_storage, services, freezer, at=(10, 0))
    await hold(hass, preset="comfort", minutes=120)
    assert presets(services) == ["comfort"]
    set_vtherm(hass, preset="comfort", current=18.5, target=20.5, outdoor=5.0)
    await hass.async_block_till_done()
    await clear(hass)
    assert presets(services) == ["comfort", "eco"]  # the 09:00 eco block


# ---------------------------------------------------------------- a person, a replacement, a window


async def test_a_persons_change_ends_the_hold_and_is_learnt_as_an_override(hass: HomeAssistant, hass_storage, services, hvac, freezer) -> None:
    today, room = await live_room(hass, hass_storage, services, freezer, settings={"learning": True})
    ended = async_capture_events(hass, "hearth_hold_ended")
    await hold(hass, preset="comfort", minutes=180)
    set_vtherm(hass, preset="comfort", current=18.5, target=20.5, outdoor=5.0)
    await hass.async_block_till_done()
    freezer.move_to(local(today, 12, 30))
    human(hass, preset="boost", current=18.5, target=22.0, outdoor=5.0)
    await hass.async_block_till_done()
    assert room.hold_state is None and [e.data["why"] for e in ended] == ["override"]
    assert room.ledger.entries or room.standdown_active  # a normal override: learnt from, and the room is theirs
    await tick(hass, freezer, local(today, 15, 5))
    assert presets(services) == ["comfort"]  # nothing is put back


async def test_a_new_call_replaces_the_old_hold(hass: HomeAssistant, hass_storage, services, hvac, freezer) -> None:
    today, room = await paused_room(hass, hass_storage, services, freezer, at=(12, 0))
    ended = async_capture_events(hass, "hearth_hold_ended")
    await hold(hass, preset="comfort", minutes=60)
    set_vtherm(hass, preset="comfort", current=18.5, target=20.5, outdoor=5.0)
    await hass.async_block_till_done()
    await hold(hass, preset="boost", minutes=120)
    assert [e.data["why"] for e in ended] == ["replaced"]
    assert presets(services) == ["comfort", "boost"]
    assert room.hold_state["preset"] == "boost" and same(hass.states.get(NEXT).attributes["hold"]["until"], local(today, 14, 0))
    # still paused: when the second ends the room goes back to what the FIRST found
    set_vtherm(hass, preset="boost", current=19.0, target=22.0, outdoor=5.0)
    await hass.async_block_till_done()
    await tick(hass, freezer, local(today, 14, 1))
    assert presets(services) == ["comfort", "boost", "eco"]


async def test_a_started_hold_replaced_by_one_that_waits_and_then_cleared_puts_the_room_back(
    hass: HomeAssistant, hass_storage, services, hvac, freezer
) -> None:
    """The return moved later: a new call with `warm_by` replaces the started hold and waits for its start. The room is still on
    the first hold's preset, so clearing the second still has to restore what the room was found on, and say so."""
    today, room = await paused_room(hass, hass_storage, services, freezer, at=(12, 0))
    ended = async_capture_events(hass, "hearth_hold_ended")
    expired = async_capture_events(hass, "hearth_arrival_expired")
    await hold(hass, preset="comfort", minutes=180)
    assert presets(services) == ["comfort"]
    set_vtherm(hass, preset="comfort", current=18.5, target=20.5, outdoor=5.0)
    await hass.async_block_till_done()
    freezer.move_to(local(today, 12, 10))
    await hold(hass, preset="boost", warm_by=local(today, 20, 0), minutes=60)
    assert room.hold_state is not None and not room.hold_started
    freezer.move_to(local(today, 12, 20))
    await clear(hass)  # the trip was cancelled
    assert presets(services) == ["comfort", "eco"], "room left on the first hold's comfort in a paused house"
    assert [e.data["why"] for e in ended] == ["replaced", "cleared"]
    assert len(expired) == 1 and expired[0].data["restored"] is True and expired[0].data["reason"] == "cleared"


async def test_a_chain_of_replacements_that_runs_out_still_puts_the_room_back(hass: HomeAssistant, hass_storage, services, hvac, freezer) -> None:
    today, room = await paused_room(hass, hass_storage, services, freezer, at=(12, 0))
    expired = async_capture_events(hass, "hearth_arrival_expired")
    await hold(hass, preset="comfort", minutes=60)
    set_vtherm(hass, preset="comfort", current=18.5, target=20.5, outdoor=5.0)
    await hass.async_block_till_done()
    await hold(hass, preset="comfort", warm_by=local(today, 20, 0), minutes=30)  # until 20:30; its start is hours away
    await tick(hass, freezer, local(today, 12, 5))
    assert room.hold_state is not None and not room.hold_started
    await hold(hass, preset="comfort", until=local(today, 12, 30))  # a third call replaces the waiting one, and is short enough to run out
    await tick(hass, freezer, local(today, 12, 31))
    assert presets(services)[-1] == "eco" and room.hold_state is None
    assert len(expired) == 1


async def _started_hold(hass, hass_storage, services, freezer):
    today, room = await paused_room(hass, hass_storage, services, freezer, at=(12, 0))
    await hold(hass, preset="comfort", minutes=60)
    set_vtherm(hass, preset="comfort", current=18.5, target=20.5, outdoor=5.0)
    await hass.async_block_till_done()
    assert presets(services) == ["comfort"]
    return today, room


async def test_a_hold_that_runs_out_while_the_vtherm_is_away_is_put_back_when_it_returns(
    hass: HomeAssistant, hass_storage, services, hvac, freezer
) -> None:
    today, room = await _started_hold(hass, hass_storage, services, freezer)
    ended = async_capture_events(hass, "hearth_hold_ended")
    expired = async_capture_events(hass, "hearth_arrival_expired")
    freezer.move_to(local(today, 12, 58))
    hass.states.async_set(VTHERM, "unavailable", {})
    await hass.async_block_till_done()
    await tick(hass, freezer, local(today, 13, 1))
    assert room.hold_state is not None and room.hold_started and presets(services) == ["comfort"]
    assert ended == [] and expired == []
    set_vtherm(hass, preset="comfort", current=18.5, target=20.5, outdoor=5.0)
    await hass.async_block_till_done()
    assert presets(services) == ["comfort", "eco"] and room.hold_state is None
    assert [e.data["why"] for e in ended] == ["expired"]
    assert len(expired) == 1 and expired[0].data["restored"] is True and expired[0].data["source"] == "hold"


async def test_a_hold_cleared_while_the_vtherm_is_away_waits_for_it_and_survives_a_restart(
    hass: HomeAssistant, hass_storage, services, hvac, freezer
) -> None:
    today, room = await _started_hold(hass, hass_storage, services, freezer)
    entry = room.entry
    ended = async_capture_events(hass, "hearth_hold_ended")
    expired = async_capture_events(hass, "hearth_arrival_expired")
    freezer.move_to(local(today, 12, 20))
    hass.states.async_set(VTHERM, "unavailable", {})
    await hass.async_block_till_done()
    await clear(hass)
    assert room.hold_state is not None and room.hold_state["ending"] == "cleared" and ended == []
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    room = hass.data[DOMAIN]["rooms"][entry.entry_id]
    assert room.hold_state is not None and presets(services) == ["comfort"]
    set_vtherm(hass, preset="comfort", current=18.5, target=20.5, outdoor=5.0)
    await hass.async_block_till_done()
    assert presets(services) == ["comfort", "eco"] and room.hold_state is None
    assert [e.data["why"] for e in ended] == ["cleared"] and len(expired) == 1 and expired[0].data["reason"] == "cleared"


async def test_a_hold_that_ends_puts_a_manual_temperature_back_too(hass: HomeAssistant, hass_storage, services, hvac, temps, freezer) -> None:
    today, room = await paused_room(hass, hass_storage, services, freezer, at=(12, 0), preset="none", target=18.0)
    await hold(hass, preset="comfort", minutes=60)
    set_vtherm(hass, preset="comfort", current=18.5, target=20.5, outdoor=5.0)
    await hass.async_block_till_done()
    await tick(hass, freezer, local(today, 13, 1))
    assert presets(services) == ["comfort", "none"]
    assert [c.data["temperature"] for c in temps] == [18.0]


async def test_an_open_window_makes_the_hold_wait(hass: HomeAssistant, hass_storage, services, hvac, freezer) -> None:
    today, room = await live_room(hass, hass_storage, services, freezer, window="on")
    await hold(hass, preset="comfort", minutes=180)
    assert presets(services) == [] and hass.states.get(NEXT).attributes["hold"]["started"] is False
    set_vtherm(hass, preset="eco", current=18.0, target=15.0, outdoor=5.0, window="off")
    await tick(hass, freezer, local(today, 12, 5))
    assert presets(services) == ["comfort"]


# ---------------------------------------------------------------- timing


async def test_warm_by_starts_the_hold_with_the_rooms_own_lead(hass: HomeAssistant, hass_storage, services, hvac, freezer) -> None:
    """2.5 C at the default rate is held to the cap, with the arrival limit (D94) set down to the ordinary 120 minutes:
    warm by 17:00 means start 15:00."""
    seed_global(hass_storage, {"arrival_max_preheat_min": 120})
    today, room = await live_room(hass, hass_storage, services, freezer, at=(11, 0))
    await hold(hass, preset="comfort", warm_by=local(today, 17, 0).isoformat(), until=local(today, 19, 0).isoformat())
    assert presets(services) == [] and hass.states.get(NEXT).attributes["hold"]["started"] is False
    await tick(hass, freezer, local(today, 14, 59))
    assert presets(services) == []
    await tick(hass, freezer, local(today, 15, 0, 10))
    assert presets(services) == ["comfort"]
    assert hass.states.get(NEXT).state == "comfort until 19:00 (hold)"


async def test_minutes_are_counted_from_warm_by(hass: HomeAssistant, hass_storage, services, hvac, freezer) -> None:
    today, room = await live_room(hass, hass_storage, services, freezer, at=(11, 0))
    await hold(hass, preset="comfort", warm_by=local(today, 17, 0).isoformat(), minutes=60)
    assert same(hass.states.get(NEXT).attributes["hold"]["until"], local(today, 18, 0))
    assert same(hass.states.get(NEXT).attributes["hold"]["warm_by"], local(today, 17, 0))


async def test_bad_calls_are_refused(hass: HomeAssistant, hass_storage, services, hvac, freezer) -> None:
    today, room = await live_room(hass, hass_storage, services, freezer)
    with pytest.raises(ServiceValidationError):
        await hold(hass, preset="comfort")  # neither until nor minutes
    with pytest.raises(ServiceValidationError):
        await hold(hass, preset="comfort", until=local(today, 11, 0).isoformat())  # in the past
    with pytest.raises(ServiceValidationError):
        await hold(hass, preset="comfort", minutes=30, rooms=["Nowhere"])
    assert room.hold_state is None


async def test_blocks_inside_a_hold_are_skipped_and_the_current_block_applies_at_the_end(hass: HomeAssistant, hass_storage, services, hvac, freezer) -> None:
    today, room = await live_room(hass, hass_storage, services, freezer, at=(16, 0))
    await hold(hass, preset="eco", until=local(today, 18, 0).isoformat())
    assert presets(services) == []  # already eco
    await tick(hass, freezer, local(today, 17, 0, 5))  # the 17:00 comfort block would apply (and 15:00 preheat would have driven it)
    assert presets(services) == []
    await tick(hass, freezer, local(today, 18, 0, 5))
    assert presets(services) == ["comfort"]  # the block current at the end of the hold
    assert room.hold_state is None


async def test_a_restart_mid_hold_carries_on(hass: HomeAssistant, hass_storage, services, hvac, freezer) -> None:
    today, room = await paused_room(hass, hass_storage, services, freezer, at=(12, 0))
    entry = room.entry
    await hold(hass, preset="comfort", minutes=120)
    set_vtherm(hass, preset="comfort", current=18.5, target=20.5, outdoor=5.0)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    room = hass.data[DOMAIN]["rooms"][entry.entry_id]
    assert room.hold_state is not None and room.hold_started and presets(services) == ["comfort"]
    await tick(hass, freezer, local(today, 14, 1))
    assert presets(services) == ["comfort", "eco"] and room.hold_state is None


async def test_every_hold_write_carries_the_parent_context(hass: HomeAssistant, hass_storage, services, hvac, freezer) -> None:
    today, room = await paused_room(hass, hass_storage, services, freezer, at=(12, 0), state="off", entry_options=TURN_ON)
    events = async_capture_events(hass, EVENT_CALL_SERVICE)
    await hold(hass, preset="comfort", minutes=60)
    own = [e for e in events if e.data["domain"] == "climate"]
    assert {e.data["service"] for e in own} >= {"set_hvac_mode", "set_preset_mode"}
    assert all(e.context.parent_id == PARENT_CONTEXT_ID and e.context.user_id is None for e in own)


async def test_a_hold_is_never_learnt_from(hass: HomeAssistant, hass_storage, services, hvac, freezer) -> None:
    """In a live room, where a change would be learnt (a paused room learns nothing anyway), with automations counted as people
    so that only Hearth recognising its own hold write can explain the absence of a ledger entry or a stand-down."""
    today, room = await live_room(hass, hass_storage, services, freezer, settings={"learning": True})
    hass.data[DOMAIN]["defaults"]["learn_from_automations"] = True
    await hold(hass, preset="boost", minutes=60)
    set_vtherm(hass, preset="boost", current=18.5, target=22.0, outdoor=5.0)
    await hass.async_block_till_done()
    assert room.hold_started and room.dormant_reason is None
    assert room.ledger.entries == [] and not room.standdown_active and room.learning.get("boost_events") is None
    # the control: the same change made by somebody else, with no hold to explain it, is learnt in this room
    await clear(hass)
    freezer.tick(60)
    human(hass, preset="comfort", current=18.5, target=20.5, outdoor=5.0)
    await hass.async_block_till_done()
    assert room.standdown_active


# ---------------------------------------------------------------- the missed block (D80)


async def test_the_missed_block_is_set_kept_and_cleared_by_the_next_warm_by_block(hass: HomeAssistant, hass_storage, services, hvac, freezer) -> None:
    today, room = await paused_room(hass, hass_storage, services, freezer, at=(21, 0))
    assert hass.states.get(NEXT).attributes["missed_block"] is None
    await tick(hass, freezer, local(today, 22, 31))  # the 17:00 comfort block ended at 22:30 with nobody home
    missed = hass.states.get(NEXT).attributes["missed_block"]
    assert missed["preset"] == "comfort" and same(missed["started"], local(today, 17, 0)) and same(missed["ended"], local(today, 22, 30))
    await toggle(hass, PAUSED, False)  # the house comes back: kept, for an automation to read
    assert hass.states.get(NEXT).attributes["missed_block"]["preset"] == "comfort"
    await tick(hass, freezer, local(today + timedelta(days=1), 6, 31))
    assert hass.states.get(NEXT).attributes["missed_block"] is None


async def test_a_block_that_ends_with_the_house_home_is_not_missed(hass: HomeAssistant, hass_storage, services, hvac, freezer) -> None:
    today, room = await live_room(hass, hass_storage, services, freezer, at=(21, 0))
    await tick(hass, freezer, local(today, 22, 31))
    assert hass.states.get(NEXT).attributes["missed_block"] is None


async def test_the_missed_block_survives_a_restart(hass: HomeAssistant, hass_storage, services, hvac, freezer) -> None:
    today, room = await paused_room(hass, hass_storage, services, freezer, at=(21, 0))
    entry = room.entry
    await tick(hass, freezer, local(today, 22, 31))
    await toggle(hass, PAUSED, False)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(NEXT).attributes["missed_block"]["preset"] == "comfort"


# ---------------------------------------------------------------- a Scheduler writes over a hold (D48, D55)


async def switch_on(hass: HomeAssistant, entity_id: str) -> None:
    """What the Home Mode automation does to a schedule Hearth keeps off."""
    await hass.services.async_call("switch", "turn_on", {"entity_id": entity_id}, blocking=True)
    await hass.async_block_till_done()


async def test_a_hold_is_put_back_after_a_scheduler_slot_writes_over_it(hass: HomeAssistant, hass_storage, env, services, freezer) -> None:
    """The source is switched off again and the schedule puts its own block back (D48). A hold's block is not the
    schedule's, and the schedule stands aside while the room is driving, so the hold has to put its own preset back."""
    room = await scheduler_room(hass, hass_storage, env, freezer)
    await hold(hass, preset="comfort", minutes=180)
    assert preset_calls(services) == ["comfort"]
    set_vtherm(hass, preset="comfort", current=18.0, target=20.5)
    await hass.async_block_till_done()
    freezer.tick(600)
    env.fire_on_enable(WEEKDAY_ID, preset="eco", current=18.0, target=15.0)
    await switch_on(hass, WEEKDAY_ID)
    assert hass.states.get(WEEKDAY_ID).state == "off"
    after = preset_calls(services)[1:]
    assert after and set(after) == {"comfort"}, "the hold's preset was not put back"  # (the mocked service does not move the VTherm, so a second evaluation may repeat it)
    assert room.hold_started and not room.standdown_active  # the Scheduler's write was nobody's override


async def test_a_schedule_switched_on_outside_a_hold_still_gets_its_block_back(hass: HomeAssistant, hass_storage, env, services, freezer) -> None:
    """Control for the test above: with no hold the room's own block goes back, as before."""
    room = await scheduler_room(hass, hass_storage, env, freezer, hour=17)
    block = room.current_block(dt_util.utcnow())
    assert block.preset == "comfort"
    set_vtherm(hass, preset="comfort", current=18.0, target=20.5)
    await hass.async_block_till_done()
    services["set_preset"].clear()
    freezer.tick(600)
    env.fire_on_enable(WEEKDAY_ID, preset="eco", current=18.0, target=15.0)
    await switch_on(hass, WEEKDAY_ID)
    calls = preset_calls(services)
    assert calls and set(calls) == {"comfort"}


async def test_a_persons_change_after_the_hold_was_put_back_is_not_fought(hass: HomeAssistant, hass_storage, env, services, freezer) -> None:
    """The D47 distinction still decides: only writes that are nobody's decision are put back, a person's ends the hold."""
    room = await scheduler_room(hass, hass_storage, env, freezer)
    await hold(hass, preset="comfort", minutes=180)
    set_vtherm(hass, preset="comfort", current=18.0, target=20.5)
    await hass.async_block_till_done()
    freezer.tick(600)
    env.fire_on_enable(WEEKDAY_ID, preset="eco", current=18.0, target=15.0)
    await switch_on(hass, WEEKDAY_ID)
    assert set(preset_calls(services)[1:]) == {"comfort"}
    set_vtherm(hass, preset="comfort", current=18.0, target=20.5)  # the put-back lands
    await hass.async_block_till_done()
    written = len(preset_calls(services))
    freezer.tick(600)
    human(hass, preset="eco", current=18.0, target=15.0)  # somebody turns the room down
    await hass.async_block_till_done()
    assert room.hold_state is None
    assert len(preset_calls(services)) == written  # nothing written back over them


async def test_a_person_cannot_be_overruled_by_a_reapply_still_pending(hass: HomeAssistant, hass_storage, env, services, freezer) -> None:
    """A put-back is only ever asked for by the paths that read a change as not anyone's decision. An automation that turns a
    room down outside a pause is an override that ends the hold (D79), and nothing is written over it."""
    room = await scheduler_room(hass, hass_storage, env, freezer)
    await hold(hass, preset="comfort", minutes=180)
    set_vtherm(hass, preset="comfort", current=18.0, target=20.5)
    await hass.async_block_till_done()
    freezer.tick(600)
    set_vtherm(hass, preset="eco", current=18.0, target=15.0)  # an automation, with no Scheduler involved
    await hass.async_block_till_done()
    assert room.hold_state is None and preset_calls(services) == ["comfort"]


async def test_a_restart_mid_hold_with_a_scheduler_source_puts_the_hold_back(hass: HomeAssistant, hass_storage, env, services, freezer) -> None:
    """Unload hands the schedules back on and the Scheduler fires its slot; the hold that carries on must not be left on it."""
    room = await scheduler_room(hass, hass_storage, env, freezer)
    entry = room.entry
    await toggle(hass, PAUSED, True)
    services["set_preset"].clear()
    await hold(hass, preset="comfort", minutes=120)
    set_vtherm(hass, preset="comfort", current=18.5, target=20.5, outdoor=5.0)
    await hass.async_block_till_done()
    assert preset_calls(services) == ["comfort"]
    env.fire_on_enable(WEEKDAY_ID, preset="eco", current=18.5, target=15.0, outdoor=5.0)
    env.fire_on_enable(WEEKEND_ID, preset="eco", current=18.5, target=15.0, outdoor=5.0)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    room = hass.data[DOMAIN]["rooms"][entry.entry_id]
    assert room.hold_started and room.dormant_reason == "paused"
    assert preset_calls(services)[0] == "comfort" and set(preset_calls(services)) == {"comfort"} and len(preset_calls(services)) >= 2
    set_vtherm(hass, preset="comfort", current=18.5, target=20.5, outdoor=5.0)
    await hass.async_block_till_done()
    await tick(hass, freezer, dt_util.utcnow() + timedelta(minutes=121))
    assert preset_calls(services)[-1] == "eco" and room.hold_state is None  # and it still ends and restores


async def test_a_restart_mid_hold_with_the_vtherm_not_ready_puts_the_hold_back_when_it_returns(
    hass: HomeAssistant, hass_storage, env, services, freezer
) -> None:
    room = await scheduler_room(hass, hass_storage, env, freezer)
    entry = room.entry
    await toggle(hass, PAUSED, True)
    services["set_preset"].clear()
    await hold(hass, preset="comfort", minutes=120)
    set_vtherm(hass, preset="comfort", current=18.5, target=20.5, outdoor=5.0)
    await hass.async_block_till_done()
    initialising(hass)  # the VTherm is reloading as well, so the Scheduler's slot on hand-back reaches nothing
    await hass.async_block_till_done()
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    room = hass.data[DOMAIN]["rooms"][entry.entry_id]
    assert room.hold_started and preset_calls(services) == ["comfort"]  # nothing is written to a VTherm that is not ready
    freezer.tick(timedelta(milliseconds=300))
    set_vtherm(hass, preset="eco", current=18.5, target=15.0, outdoor=5.0)  # it comes back on the Scheduler's preset: no user, not what the hold asked for
    await hass.async_block_till_done()
    await hass.async_block_till_done()
    assert room.hold_started and not room.standdown_active
    after = preset_calls(services)[1:]
    assert after and set(after) == {"comfort"}


# ---------------------------------------------------------------- a hold and the forecast skip


async def skipping_room(hass, hass_storage, services, freezer):
    """A live room at 06:50 on a warm forecast day: the skip has started (eco, previous comfort)."""
    today = dt_util.start_of_local_day()
    freezer.move_to(local(today, 6, 50))
    seed_store(hass_storage, t_rm=10.0, settings={**LIVE, "skip": True})
    set_vtherm(hass, preset="comfort", current=18.0, target=20.5, outdoor=12.0)
    set_numbers(hass)
    install_weather(hass, high=25.0)
    room = await setup_room(hass, make_entry(options=opts()))
    await refresh_forecast(hass)
    assert room.skip_active and presets(services) == ["eco"]
    set_vtherm(hass, preset="eco", current=18.0, target=15.0, outdoor=12.0)
    await hass.async_block_till_done()
    services["set_preset"].clear()
    return today, room


async def test_a_hold_that_ends_during_a_skip_leaves_the_room_on_the_schedule_not_on_the_hold(
    hass: HomeAssistant, hass_storage, services, hvac, freezer
) -> None:
    """An explicit hold outranks the forecast skip, so the skip ends when the hold starts. Otherwise the schedule stands
    aside for the skip when the hold ends and the room stays on the hold's preset until the skip's own end time."""
    today, room = await skipping_room(hass, hass_storage, services, freezer)
    freezer.move_to(local(today, 7, 0))
    await hold(hass, preset="boost", minutes=60)
    assert presets(services) == ["boost"] and not room.skip_active and room.skip["end_reason"] == "hold"
    set_vtherm(hass, preset="boost", current=18.5, target=22.0, outdoor=12.0)
    await hass.async_block_till_done()
    await tick(hass, freezer, local(today, 8, 1))
    assert room.hold_state is None
    assert presets(services) == ["boost", "comfort"], "the room was left on the hold's preset"  # the 06:30 block is current until 09:00


async def test_an_eco_hold_during_a_skip_is_not_overwritten_when_the_skip_would_have_ended(
    hass: HomeAssistant, hass_storage, services, hvac, freezer
) -> None:
    """The skip ends on the 17:00 comfort block, and used to write that block's comfort over a hold on eco."""
    today, room = await skipping_room(hass, hass_storage, services, freezer)
    freezer.move_to(local(today, 7, 0))
    await hold(hass, preset="eco", until=local(today, 18, 0))
    assert room.hold_started and not room.skip_active
    set_vtherm(hass, preset="eco", current=18.0, target=15.0, outdoor=12.0)
    await hass.async_block_till_done()
    await tick(hass, freezer, local(today, 17, 1))  # the 17:00 block that would have ended the skip
    assert presets(services) == [] and room.hold_started


# ---------------------------------------------------------------- owner ruling 2026-12-07: a hold and an off thermostat


async def test_by_default_a_hold_does_not_turn_an_off_thermostat_on_it_waits_for_somebody_to(
    hass: HomeAssistant, hass_storage, services, hvac, freezer
) -> None:
    today, room = await paused_room(hass, hass_storage, services, freezer, at=(12, 0), state="off")
    await hold(hass, preset="comfort", minutes=120)
    assert not hvac and presets(services) == [] and room.hold_state is not None and not room.hold_started
    set_vtherm(hass, "heat", preset="eco", current=18.0, target=15.0, outdoor=5.0)  # somebody turns it on
    await hass.async_block_till_done()
    assert presets(services) == ["comfort"] and room.hold_started and not hvac


async def test_with_the_arrival_option_on_a_hold_turns_an_off_thermostat_on(hass: HomeAssistant, hass_storage, services, hvac, freezer) -> None:
    today, room = await paused_room(hass, hass_storage, services, freezer, at=(12, 0), state="off", entry_options=TURN_ON)
    await hold(hass, preset="comfort", minutes=120)
    assert [c.data["hvac_mode"] for c in hvac] == ["heat"] and presets(services) == ["comfort"] and room.hold_started


# ---------------------------------------------------------------- owner ruling 2026-12-07: a person's change cancels a waiting hold


async def _waiting_hold(hass, hass_storage, services, freezer, *, paused: bool, settings=None):
    """A hold with warm_by eight hours ahead, so it is certain not to have started; `paused` is the house."""
    if paused:
        today, room = await paused_room(hass, hass_storage, services, freezer, at=(12, 0), settings=settings)
    else:
        today, room = await live_room(hass, hass_storage, services, freezer, at=(12, 0), settings=settings)
    await hold(hass, preset="boost", warm_by=local(today, 20, 0), minutes=60)  # boost: no block of the schedule sets it
    assert room.hold_state is not None and not room.hold_started
    services["set_preset"].clear()
    return today, room


@pytest.mark.parametrize("paused", [True, False])
async def test_a_persons_change_ends_a_waiting_hold_and_their_setting_stands(
    hass: HomeAssistant, hass_storage, services, hvac, freezer, paused: bool
) -> None:
    today, room = await _waiting_hold(hass, hass_storage, services, freezer, paused=paused, settings={"learning": True})
    ended = async_capture_events(hass, "hearth_hold_ended")
    freezer.move_to(local(today, 12, 30))
    human(hass, preset="comfort", current=18.0, target=20.5, outdoor=5.0)
    await hass.async_block_till_done()
    assert room.hold_state is None and [e.data["why"] for e in ended] == ["override"]
    assert ended[0].data["room"] == "Living Room"
    if not paused:
        assert room.standdown_active  # theirs stands: nothing is left to clear it when the hold would have started
    await tick(hass, freezer, local(today, 16, 30))
    assert presets(services) == []
    await tick(hass, freezer, local(today, 19, 0))  # where the hold would have started, and a good deal after
    await tick(hass, freezer, local(today, 20, 5))
    assert "boost" not in presets(services), "the hold wrote its preset over the person's setting"


@pytest.mark.parametrize("paused", [True, False])
async def test_an_automations_change_does_not_cancel_a_waiting_hold(
    hass: HomeAssistant, hass_storage, services, hvac, freezer, paused: bool
) -> None:
    today, room = await _waiting_hold(hass, hass_storage, services, freezer, paused=paused, settings={"learning": True})
    ended = async_capture_events(hass, "hearth_hold_ended")
    freezer.move_to(local(today, 12, 30))
    automation(hass, preset="comfort", current=18.0, target=20.5, outdoor=5.0)  # no user on the context
    await hass.async_block_till_done()
    assert room.hold_state is not None and ended == []
    await tick(hass, freezer, local(today, 20, 5))
    assert presets(services)[-1] == "boost" and room.hold_started  # the hold still starts, as asked


async def test_a_hold_called_after_a_persons_change_is_a_fresh_instruction(hass: HomeAssistant, hass_storage, services, hvac, freezer) -> None:
    today, room = await _waiting_hold(hass, hass_storage, services, freezer, paused=True)
    freezer.move_to(local(today, 12, 30))
    human(hass, preset="comfort", current=18.0, target=20.5, outdoor=5.0)
    await hass.async_block_till_done()
    assert room.hold_state is None
    await hold(hass, preset="boost", minutes=60)
    assert room.hold_started and presets(services) == ["boost"]


async def test_a_persons_change_cancels_a_waiting_hold_across_a_restart(hass: HomeAssistant, hass_storage, services, hvac, freezer) -> None:
    today, room = await _waiting_hold(hass, hass_storage, services, freezer, paused=True)
    entry = room.entry
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    room = hass.data[DOMAIN]["rooms"][entry.entry_id]
    assert room.hold_state is not None and not room.hold_started  # persisted, still waiting
    ended = async_capture_events(hass, "hearth_hold_ended")
    # an automation's change after the restart leaves it alone ...
    freezer.move_to(local(today, 12, 20))
    automation(hass, preset="eco", current=18.0, target=15.5, outdoor=5.0)
    await hass.async_block_till_done()
    assert room.hold_state is not None and ended == []
    # ... a person's ends it
    freezer.move_to(local(today, 12, 40))
    human(hass, preset="comfort", current=18.0, target=20.5, outdoor=5.0)
    await hass.async_block_till_done()
    assert room.hold_state is None and [e.data["why"] for e in ended] == ["override"]
    await tick(hass, freezer, local(today, 20, 5))
    assert "boost" not in presets(services)


async def test_a_persons_change_still_ends_a_started_hold_and_an_automations_change_in_a_paused_house_does_not(
    hass: HomeAssistant, hass_storage, services, hvac, freezer
) -> None:
    """D79 as it was: unchanged for a hold that has started."""
    today, room = await _started_hold(hass, hass_storage, services, freezer)
    freezer.move_to(local(today, 12, 20))
    automation(hass, preset="boost", current=18.5, target=22.0, outdoor=5.0)
    await hass.async_block_till_done()
    assert room.hold_started
    freezer.move_to(local(today, 12, 30))
    human(hass, preset="eco", current=18.5, target=15.0, outdoor=5.0)
    await hass.async_block_till_done()
    assert room.hold_state is None
