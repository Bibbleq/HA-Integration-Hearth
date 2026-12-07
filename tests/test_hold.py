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

from .conftest import make_entry, seed_store, set_numbers, set_vtherm, setup_room
from .test_arrival import DORMANT, LIVE, NEXT, paused_room, presets, same
from .test_forecast_skip import local
from .test_pause_and_origin import PAUSED, human, toggle
from .test_schedule import opts, tick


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


async def test_an_open_window_makes_the_hold_wait(hass: HomeAssistant, hass_storage, services, hvac, freezer) -> None:
    today, room = await live_room(hass, hass_storage, services, freezer, window="on")
    await hold(hass, preset="comfort", minutes=180)
    assert presets(services) == [] and hass.states.get(NEXT).attributes["hold"]["started"] is False
    set_vtherm(hass, preset="eco", current=18.0, target=15.0, outdoor=5.0, window="off")
    await tick(hass, freezer, local(today, 12, 5))
    assert presets(services) == ["comfort"]


# ---------------------------------------------------------------- timing


async def test_warm_by_starts_the_hold_with_the_rooms_own_lead(hass: HomeAssistant, hass_storage, services, hvac, freezer) -> None:
    """2.5 C at the default rate is held to the 120 minute cap: warm by 17:00 means start 15:00."""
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
    today, room = await paused_room(hass, hass_storage, services, freezer, at=(12, 0), state="off")
    events = async_capture_events(hass, EVENT_CALL_SERVICE)
    await hold(hass, preset="comfort", minutes=60)
    own = [e for e in events if e.data["domain"] == "climate"]
    assert {e.data["service"] for e in own} >= {"set_hvac_mode", "set_preset_mode"}
    assert all(e.context.parent_id == PARENT_CONTEXT_ID and e.context.user_id is None for e in own)


async def test_a_hold_is_never_learnt_from(hass: HomeAssistant, hass_storage, services, hvac, freezer) -> None:
    today, room = await paused_room(hass, hass_storage, services, freezer, at=(12, 0), settings={"learning": True})
    await hold(hass, preset="boost", minutes=60)
    set_vtherm(hass, preset="boost", current=18.5, target=22.0, outdoor=5.0)
    await hass.async_block_till_done()
    assert room.ledger.entries == [] and not room.standdown_active and room.learning.get("boost_events") is None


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
