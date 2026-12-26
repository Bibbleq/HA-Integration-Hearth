"""Room profiles (D78): subentries, the select, the schedules a room follows, the night temperature, learning and skip, repairs."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

from homeassistant.config_entries import ConfigSubentryData
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.hearth.const import DOMAIN, SUBENTRY_PROFILE

from .conftest import ECO_NUMBER, VTHERM, WEATHER, make_entry, seed_store, set_numbers, set_vtherm, setup_room
from .test_forecast_skip import install_weather, local, refresh_forecast
from .test_pause_and_origin import human, toggle
from .test_schedule import tick
from .test_scheduler_source import (  # noqa: F401  (env is a fixture)
    BEDROOM,
    SOURCES,
    WEEKDAY_ATTRS,
    WEEKDAY_ID,
    WEEKEND_ID,
    FakeScheduler,
    act,
    blob,
    env,
    source_options,
)

GUESTS_ID = "switch.schedule_living_room_guests"
SICK_ID = "switch.schedule_living_room_sick"
SELECT = "select.hearth_living_room_profile"
NEXT_BLOCK = "sensor.hearth_living_room_next_block"
PAUSED = "switch.hearth_paused"
ALL_IDS = [WEEKDAY_ID, WEEKEND_ID, GUESTS_ID]

GUEST_ATTRS = {
    "weekdays": ["daily"],
    "timeslots": ["00:00:00 - 06:00:00", "06:00:00 - 22:00:00", "22:00:00 - 00:00:00"],
    "actions": [act("eco"), act("boost"), act("eco")],
    "entities": [VTHERM],
}
GUEST_BLOCKS = [
    {"at": "00:00", "preset": "eco"},
    {"warm_by": "06:00", "preset": "boost"},
    {"at": "22:00", "preset": "eco"},
]


def profile_data(name: str = "Guests", schedules=(GUESTS_ID,), night: float | None = 18.0, learn: bool = False, skip: bool = False) -> dict:
    data = {"name": name, "schedules": list(schedules), "learn_from_manual_changes": learn, "forecast_skip": skip}
    if night is not None:
        data["night_temperature"] = night
    return data


def sub(subentry_id: str, data: dict) -> ConfigSubentryData:
    return ConfigSubentryData(data=data, subentry_type=SUBENTRY_PROFILE, title=data["name"], unique_id=None, subentry_id=subentry_id)


def profile_entry(profiles: list[ConfigSubentryData] | None = None, **options) -> MockConfigEntry:
    base = make_entry(options=source_options(**options))
    return MockConfigEntry(
        domain=DOMAIN,
        title=base.title,
        unique_id=base.unique_id,
        data=dict(base.data),
        options=dict(base.options),
        subentries_data=profiles if profiles is not None else [sub("guests", profile_data())],
    )


async def live_room(hass: HomeAssistant, hass_storage, env: FakeScheduler, freezer, *, profiles=None, hour: int = 12, settings=None, **options):
    """A room driving its Scheduler schedules at `hour` today, with a Guests schedule that is off, as a profile's normally is."""
    env.add(GUESTS_ID, GUEST_ATTRS, state="off")
    today = dt_util.start_of_local_day()
    if today.weekday() > 4:
        # The fixture's weekday and weekend schedules differ (comfort all day at a weekend), and these tests are written
        # for the weekday one: run on a Saturday or Sunday they start from the Friday before.
        today = dt_util.start_of_local_day(today.date() - timedelta(days=today.weekday() - 4))
    freezer.move_to(local(today, hour, 0))
    seed_store(hass_storage, t_rm=10.0, settings={"schedule": True, **(settings or {})})
    set_vtherm(hass, preset="eco", current=18.0)
    set_numbers(hass)
    room = await setup_room(hass, profile_entry(profiles, **options))
    env.clear()
    return room


async def pick(hass: HomeAssistant, option: str) -> None:
    await hass.services.async_call("select", "select_option", {"entity_id": SELECT, "option": option}, blocking=True)
    await hass.async_block_till_done()


def preset_calls(services) -> list[str]:
    return [c.data["preset_mode"] for c in services["set_preset"]]


def eco_writes(services) -> list[float]:
    return [c.data["value"] for c in services["set_value"] if c.data["entity_id"] == ECO_NUMBER]


# ---------------------------------------------------------------- the select


async def test_the_select_offers_normal_and_each_profile(hass: HomeAssistant, hass_storage, env, services, freezer) -> None:
    room = await live_room(
        hass, hass_storage, env, freezer, profiles=[sub("guests", profile_data()), sub("sick", profile_data("Sick day", (SICK_ID,), None))]
    )
    state = hass.states.get(SELECT)
    assert state.state == "Normal"
    assert state.attributes["options"] == ["Normal", "Guests", "Sick day"]
    assert state.attributes["in_force"] is False
    assert room.profile_option == "Normal" and room.active_profile is None


async def test_a_room_with_no_profiles_offers_only_normal_and_follows_its_schedules(hass: HomeAssistant, hass_storage, env, services, freezer) -> None:
    room = await live_room(hass, hass_storage, env, freezer, profiles=[])
    assert hass.states.get(SELECT).attributes["options"] == ["Normal"]
    assert room.source_ids == SOURCES and room.known_source_ids == SOURCES


async def test_an_unknown_option_is_refused(hass: HomeAssistant, hass_storage, env, services, freezer) -> None:
    room = await live_room(hass, hass_storage, env, freezer)
    try:
        await room.async_select_profile("Holiday")
    except ServiceValidationError:
        pass
    else:
        raise AssertionError("an unknown profile name was accepted")
    assert room.profile_option == "Normal"


# ---------------------------------------------------------------- the schedules a room follows


async def test_hearth_keeps_every_known_schedule_off_with_or_without_a_profile(hass: HomeAssistant, hass_storage, env, services, freezer) -> None:
    await live_room(hass, hass_storage, env, freezer)
    for entity_id in ALL_IDS:
        assert hass.states.get(entity_id).state == "off"
    # the Guests schedule was off already, and Hearth switched it off anyway (it keeps all of them off); hand-back is separate
    await pick(hass, "Guests")
    await pick(hass, "Normal")
    assert env.calls_for("turn_on") == []
    for entity_id in ALL_IDS:
        assert hass.states.get(entity_id).state == "off"


async def test_selecting_a_profile_runs_its_schedules_and_applies_the_current_block(
    hass: HomeAssistant, hass_storage, env, services, freezer
) -> None:
    room = await live_room(hass, hass_storage, env, freezer, hour=12)
    assert room.source_ids == SOURCES
    normal_blocks = blob(room)
    services["set_preset"].clear()
    await pick(hass, "Guests")
    assert room.profile_option == "Guests" and room.active_profile is not None
    assert room.source_ids == [GUESTS_ID]
    assert blob(room)["mon"] == GUEST_BLOCKS and blob(room) != normal_blocks
    assert room.schedule_source == "scheduler"
    # 12:00 is inside the guests' 06:00 boost block: applied at once, not at the next boundary
    assert preset_calls(services) == ["boost"]
    # nothing was handed back while Hearth drives the room
    assert env.calls_for("turn_on") == []
    for entity_id in ALL_IDS:
        assert hass.states.get(entity_id).state == "off"
    attrs = hass.states.get(NEXT_BLOCK).attributes
    assert attrs["profile"] == "Guests" and attrs["profile_in_force"] is True and attrs["source_entities"] == [GUESTS_ID]
    assert hass.states.get(SELECT).state == "Guests"


async def test_back_to_normal_restores_the_configured_schedules(hass: HomeAssistant, hass_storage, env, services, freezer) -> None:
    room = await live_room(hass, hass_storage, env, freezer, hour=12)
    normal_blocks = blob(room)
    await pick(hass, "Guests")
    services["set_preset"].clear()
    # set_vtherm: the VTherm now shows what Hearth wrote, so the next switch has something to change
    set_vtherm(hass, preset="boost", current=18.0)
    await hass.async_block_till_done()
    await pick(hass, "Normal")
    assert room.source_ids == SOURCES and blob(room) == normal_blocks
    assert room.profile_option == "Normal"
    assert len(preset_calls(services)) == 1 and preset_calls(services)[0] in ("eco", "comfort")  # the normal current block
    assert env.calls_for("turn_on") == []


async def test_a_profile_switch_clears_a_stand_down_and_applies_the_block(hass: HomeAssistant, hass_storage, env, services, freezer) -> None:
    room = await live_room(hass, hass_storage, env, freezer, hour=12, settings={"learning": True})
    human(hass, preset="comfort", current=18.0)  # a person's change: Hearth stands down
    await hass.async_block_till_done()
    assert room.standdown_active
    services["set_preset"].clear()
    await pick(hass, "Guests")
    assert not room.standdown_active  # compare D46: the new schedule's block applies now
    assert preset_calls(services) == ["boost"]


async def test_a_dormant_room_applies_the_new_block_when_it_resumes(hass: HomeAssistant, hass_storage, env, services, freezer) -> None:
    room = await live_room(hass, hass_storage, env, freezer, hour=12)
    await toggle(hass, PAUSED, True)
    services["set_preset"].clear()
    services["set_value"].clear()
    await pick(hass, "Guests")
    assert room.profile_option == "Guests" and room.source_ids == [GUESTS_ID]
    assert services["set_preset"] == [] and services["set_value"] == []  # nothing is written to a paused room
    await toggle(hass, PAUSED, False)
    assert preset_calls(services) == ["boost"]
    assert eco_writes(services) == [18.0]  # the night temperature too


async def test_a_reload_with_a_profile_on_puts_the_profiles_block_back_after_the_scheduler_fires(
    hass: HomeAssistant, hass_storage, env, services, freezer
) -> None:
    """Unload hands the selected profile's schedule back on (owner ruling 2026-12-07; it used to be the normal schedules)
    and the Scheduler fires its current slot (here a stale eco, D48). The room that takes over holds the persisted applied
    block, so it used to write nothing and the guests stayed on the Scheduler's eco. A subentry edit reloads the room, so
    this is easy to hit."""
    room = await live_room(hass, hass_storage, env, freezer)
    await pick(hass, "Guests")
    assert preset_calls(services)[-1] == "boost"
    set_vtherm(hass, preset="boost", current=18.0, target=22.0)
    await hass.async_block_till_done()
    services["set_preset"].clear()
    env.fire_on_enable(GUESTS_ID, preset="eco", current=18.0, target=15.0)
    freezer.tick(60)
    env.clear()
    await hass.config_entries.async_reload(room.entry.entry_id)
    await hass.async_block_till_done()
    room = hass.data[DOMAIN]["rooms"][room.entry.entry_id]
    assert env.calls_for("turn_on") == [GUESTS_ID]  # the hand-back really did switch the profile's schedule on, and nothing else
    assert room.profile_option == "Guests" and not room.standdown_active
    assert preset_calls(services) == ["boost"], "the guest room was left on the Scheduler's eco"
    assert all(hass.states.get(e).state == "off" for e in ALL_IDS)


async def test_a_reload_with_no_profile_does_not_write_when_the_scheduler_fires_the_same_block(
    hass: HomeAssistant, hass_storage, env, services, freezer
) -> None:
    room = await live_room(hass, hass_storage, env, freezer, hour=12)
    set_vtherm(hass, preset="comfort", current=18.0, target=20.5)  # the block in force at 12:00 is comfort or eco; whatever the Scheduler fires matches
    await hass.async_block_till_done()
    block = room.current_block(dt_util.utcnow())
    set_vtherm(hass, preset=block.preset, current=18.0, target=20.5)
    await hass.async_block_till_done()
    services["set_preset"].clear()
    env.fire_on_enable(WEEKDAY_ID, preset=block.preset, current=18.0, target=20.5)
    env.fire_on_enable(WEEKEND_ID, preset=block.preset, current=18.0, target=20.5)
    await hass.config_entries.async_reload(room.entry.entry_id)
    await hass.async_block_till_done()
    assert preset_calls(services) == []


async def test_a_schedule_switched_back_on_is_switched_off_again(hass: HomeAssistant, hass_storage, env, services, freezer) -> None:
    await live_room(hass, hass_storage, env, freezer)
    env.set_state(GUESTS_ID, "on")  # someone, or an automation that turns every schedule on, while the profile is not in use
    await hass.async_block_till_done()
    assert env.calls_for("turn_off") == [GUESTS_ID]
    assert hass.states.get(GUESTS_ID).state == "off"


# ---------------------------------------------------------------- hand-back (unload and removal)


async def test_unload_hands_the_rooms_schedules_back_but_not_a_profile_schedule_found_off(
    hass: HomeAssistant, hass_storage, env, services, freezer
) -> None:
    room = await live_room(hass, hass_storage, env, freezer)
    entry = room.entry
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert sorted(env.calls_for("turn_on")) == sorted(SOURCES)
    assert hass.states.get(GUESTS_ID).state == "off"  # found off, so left off


async def test_unload_gives_back_a_profile_schedule_that_was_on_when_hearth_took_over(
    hass: HomeAssistant, hass_storage, env, services, freezer
) -> None:
    env.add(GUESTS_ID, GUEST_ATTRS, state="on")
    today = dt_util.start_of_local_day()
    freezer.move_to(local(today, 12, 0))
    seed_store(hass_storage, t_rm=10.0, settings={"schedule": True})
    set_vtherm(hass, preset="eco", current=18.0)
    set_numbers(hass)
    room = await setup_room(hass, profile_entry())
    assert hass.states.get(GUESTS_ID).state == "off"
    env.clear()
    assert await hass.config_entries.async_unload(room.entry.entry_id)
    await hass.async_block_till_done()
    assert sorted(env.calls_for("turn_on")) == sorted(ALL_IDS)


async def test_global_switch_off_hands_back_the_found_on_schedule_and_on_takes_over_again(hass: HomeAssistant, hass_storage, env, services, freezer) -> None:
    env.add(GUESTS_ID, GUEST_ATTRS, state="on")
    today = dt_util.start_of_local_day()
    freezer.move_to(local(today, 12, 0))
    seed_store(hass_storage, t_rm=10.0, settings={"schedule": True})
    set_vtherm(hass, preset="eco", current=18.0)
    set_numbers(hass)
    room = await setup_room(hass, profile_entry())
    env.clear()
    await hass.data[DOMAIN]["global"].async_set_active(False)
    await hass.async_block_till_done()
    assert sorted(env.calls_for("turn_on")) == sorted(ALL_IDS) and not room.took_over
    env.clear()
    await hass.data[DOMAIN]["global"].async_set_active(True)
    await hass.async_block_till_done()
    assert sorted(env.calls_for("turn_off")) == sorted(ALL_IDS) and room.took_over


async def test_the_found_on_memory_survives_a_restart(hass: HomeAssistant, hass_storage, env, services, freezer) -> None:
    # A restart: Scheduler restores the schedule Hearth switched off as off, so it is found off, but the store remembers
    # it was on before Hearth took it over.
    env.add(GUESTS_ID, GUEST_ATTRS, state="off")
    today = dt_util.start_of_local_day()
    freezer.move_to(local(today, 12, 0))
    seed_store(
        hass_storage,
        t_rm=10.0,
        settings={"schedule": True},
        extra={"mechanisms": {"profile": {"found_on": [GUESTS_ID]}}},
    )
    set_vtherm(hass, preset="eco", current=18.0)
    set_numbers(hass)
    room = await setup_room(hass, profile_entry())
    env.clear()
    assert await hass.config_entries.async_unload(room.entry.entry_id)
    await hass.async_block_till_done()
    assert sorted(env.calls_for("turn_on")) == sorted(ALL_IDS)
    assert "found_on" not in hass_storage[room_store_key()]["data"]["mechanisms"].get("profile", {})


async def test_found_on_is_recorded_in_the_store(hass: HomeAssistant, hass_storage, env, services, freezer) -> None:
    env.add(GUESTS_ID, GUEST_ATTRS, state="on")
    today = dt_util.start_of_local_day()
    freezer.move_to(local(today, 12, 0))
    seed_store(hass_storage, t_rm=10.0, settings={"schedule": True})
    set_vtherm(hass, preset="eco", current=18.0)
    set_numbers(hass)
    room = await setup_room(hass, profile_entry())
    await room._store.async_save(room._data_to_save())
    assert hass_storage[room_store_key()]["data"]["mechanisms"]["profile"]["found_on"] == [GUESTS_ID]


async def test_a_missing_profile_schedule_leaves_the_room_empty_and_hands_nothing_back(
    hass: HomeAssistant, hass_storage, env, services, freezer
) -> None:
    room = await live_room(hass, hass_storage, env, freezer)
    hass.states.async_remove(GUESTS_ID)
    await hass.async_block_till_done()
    await pick(hass, "Guests")
    assert room.source_ids == [GUESTS_ID] and room.schedule_model.is_empty  # the normal schedule is not a fallback for a profile
    assert room.took_over and env.calls_for("turn_on") == []
    assert hass.states.get(WEEKDAY_ID).state == "off"


async def test_every_call_the_profile_makes_carries_the_parent_context(hass: HomeAssistant, hass_storage, env, services, freezer) -> None:
    from homeassistant.const import EVENT_CALL_SERVICE
    from pytest_homeassistant_custom_component.common import async_capture_events

    from custom_components.hearth.hearth_call import PARENT_CONTEXT_ID

    events = async_capture_events(hass, EVENT_CALL_SERVICE)
    await live_room(hass, hass_storage, env, freezer)
    await pick(hass, "Guests")
    hass.states.async_set(ECO_NUMBER, "18.0", {"min": 5, "max": 30, "step": 0.5})
    await pick(hass, "Normal")
    ours = [e for e in events if e.data["domain"] in ("number", "climate", "switch") and e.data["service"] != "select_option"]
    assert {e.data["domain"] for e in ours} >= {"number", "climate", "switch"}
    assert all(e.context.parent_id == PARENT_CONTEXT_ID and e.context.user_id is None for e in ours)


def room_store_key() -> str:
    return "hearth.room.climate_living_room"


# ---------------------------------------------------------------- selection persists


async def test_the_selection_survives_a_reload(hass: HomeAssistant, hass_storage, env, services, freezer) -> None:
    room = await live_room(hass, hass_storage, env, freezer)
    await pick(hass, "Guests")
    entry = room.entry
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    reloaded = hass.data[DOMAIN]["rooms"][entry.entry_id]
    assert reloaded is not room
    assert reloaded.profile_option == "Guests" and reloaded.source_ids == [GUESTS_ID]
    assert hass.states.get(SELECT).state == "Guests"
    assert blob(reloaded)["mon"] == GUEST_BLOCKS


async def test_the_selection_is_read_from_the_store_at_startup(hass: HomeAssistant, hass_storage, env, services, freezer) -> None:
    env.add(GUESTS_ID, GUEST_ATTRS, state="off")
    today = dt_util.start_of_local_day()
    freezer.move_to(local(today, 12, 0))
    seed_store(
        hass_storage,
        t_rm=10.0,
        settings={"schedule": True},
        extra={"mechanisms": {"profile": {"selected": "guests", "name": "Guests"}}},
    )
    set_vtherm(hass, preset="eco", current=18.0)
    set_numbers(hass)
    room = await setup_room(hass, profile_entry())
    assert room.profile_option == "Guests" and hass.states.get(SELECT).state == "Guests"
    assert room.source_ids == [GUESTS_ID]


async def test_a_deleted_selected_profile_falls_back_to_normal_and_gives_eco_back(
    hass: HomeAssistant, hass_storage, env, services, freezer
) -> None:
    room = await live_room(hass, hass_storage, env, freezer)
    await pick(hass, "Guests")
    entry = room.entry
    assert room.prof["night"] == {"found": 15.0, "written": 18.0}
    hass.states.async_set(ECO_NUMBER, "18.0", {"min": 5, "max": 30, "step": 0.5})  # what Hearth wrote
    services["set_value"].clear()
    hass.config_entries.async_remove_subentry(entry, "guests")
    await hass.async_block_till_done()
    reloaded = hass.data[DOMAIN]["rooms"][entry.entry_id]
    assert reloaded.profile_option == "Normal" and reloaded.source_ids == SOURCES
    assert hass.states.get(SELECT).state == "Normal" and hass.states.get(SELECT).attributes["options"] == ["Normal"]
    assert eco_writes(services) == [15.0]
    assert "night" not in reloaded.mechanisms.get("profile", {})


async def test_a_renamed_selected_profile_stays_selected(hass: HomeAssistant, hass_storage, env, services, freezer) -> None:
    room = await live_room(hass, hass_storage, env, freezer)
    await pick(hass, "Guests")
    entry = room.entry
    subentry = entry.subentries["guests"]
    hass.config_entries.async_update_subentry(entry, subentry, title="Visitors", data={**subentry.data, "name": "Visitors"})
    await hass.async_block_till_done()
    reloaded = hass.data[DOMAIN]["rooms"][entry.entry_id]
    assert reloaded.profile_option == "Visitors" and reloaded.source_ids == [GUESTS_ID]
    assert hass.states.get(SELECT).state == "Visitors"


# ---------------------------------------------------------------- night temperature


async def test_the_night_temperature_is_written_and_put_back(hass: HomeAssistant, hass_storage, env, services, freezer) -> None:
    room = await live_room(hass, hass_storage, env, freezer)
    assert eco_writes(services) == []
    await pick(hass, "Guests")
    assert eco_writes(services) == [18.0]
    assert room.prof["night"] == {"found": 15.0, "written": 18.0}
    hass.states.async_set(ECO_NUMBER, "18.0", {"min": 5, "max": 30, "step": 0.5})  # the number now holds what Hearth wrote
    await hass.async_block_till_done()
    await hass.services.async_call(DOMAIN, "recompute", {"force": True}, blocking=True)
    assert eco_writes(services) == [18.0]  # nothing more while it stays
    await pick(hass, "Normal")
    assert eco_writes(services) == [18.0, 15.0]
    assert "night" not in room.mechanisms.get("profile", {})


async def test_the_night_temperature_is_left_alone_if_changed_meanwhile(hass: HomeAssistant, hass_storage, env, services, freezer) -> None:
    room = await live_room(hass, hass_storage, env, freezer)
    await pick(hass, "Guests")
    hass.states.async_set(ECO_NUMBER, "17.0", {"min": 5, "max": 30, "step": 0.5})  # a person changed it
    await hass.async_block_till_done()
    await pick(hass, "Normal")
    assert eco_writes(services) == [18.0]  # no restore: their 17 stands
    assert "night" not in room.mechanisms.get("profile", {})


async def test_a_profile_without_a_night_temperature_leaves_eco_alone(hass: HomeAssistant, hass_storage, env, services, freezer) -> None:
    await live_room(hass, hass_storage, env, freezer, profiles=[sub("guests", profile_data(night=None))])
    await pick(hass, "Guests")
    await pick(hass, "Normal")
    assert eco_writes(services) == []


async def test_switching_between_profiles_keeps_the_original_eco(hass: HomeAssistant, hass_storage, env, services, freezer) -> None:
    env.add(SICK_ID, GUEST_ATTRS, state="off")
    room = await live_room(
        hass,
        hass_storage,
        env,
        freezer,
        profiles=[sub("guests", profile_data()), sub("sick", profile_data("Sick day", (SICK_ID,), 17.0))],
    )
    await pick(hass, "Guests")
    hass.states.async_set(ECO_NUMBER, "18.0", {"min": 5, "max": 30, "step": 0.5})
    await hass.async_block_till_done()
    await pick(hass, "Sick day")
    assert eco_writes(services) == [18.0, 17.0]
    assert room.prof["night"] == {"found": 15.0, "written": 17.0}


async def test_the_night_temperature_is_not_written_while_observing_or_not_driving_the_schedule(
    hass: HomeAssistant, hass_storage, env, services, freezer
) -> None:
    await live_room(hass, hass_storage, env, freezer, settings={"schedule": False})
    await pick(hass, "Guests")
    assert eco_writes(services) == []  # the schedule switch is off: Hearth is not driving the room


async def test_the_cold_morning_setback_ends_before_the_night_temperature_is_replaced(
    hass: HomeAssistant, hass_storage, env, services, freezer
) -> None:
    room = await live_room(hass, hass_storage, env, freezer, settings={"setback": True})
    room.setback.update(
        {"active": True, "night_of": dt_util.now().date().isoformat(), "eco_base": 15.0, "eco_target": 16.0, "applied_at": None}
    )
    hass.states.async_set(ECO_NUMBER, "16.0", {"min": 5, "max": 30, "step": 0.5})  # setback raised eco by a degree
    await pick(hass, "Guests")
    assert room.setback["active"] is False and room.setback["restore_reason"].startswith("profile")
    assert eco_writes(services)[0] == 15.0  # setback put eco back first ...
    assert eco_writes(services)[-1] == 18.0  # ... then the profile's value


async def test_the_night_temperature_goes_back_when_the_profile_ends_with_the_setback_active(
    hass: HomeAssistant, hass_storage, env, services, freezer
) -> None:
    """Guests night 18 over a normal 15; the cold-morning setback raises eco 18 -> 19; Normal comes before the morning restore.
    The setback must give eco back first (to the profile's 18), and then the profile's own restore puts 15 back."""
    room = await live_room(hass, hass_storage, env, freezer, settings={"setback": True})
    await pick(hass, "Guests")
    assert eco_writes(services) == [18.0] and room.prof["night"] == {"found": 15.0, "written": 18.0}
    hass.states.async_set(ECO_NUMBER, "18.0", {"min": 5, "max": 30, "step": 0.5})
    await hass.async_block_till_done()
    room.setback.update({"active": True, "night_of": dt_util.now().date().isoformat(), "eco_base": 18.0, "eco_target": 19.0, "applied_at": None})
    hass.states.async_set(ECO_NUMBER, "19.0", {"min": 5, "max": 30, "step": 0.5})  # the setback's raise
    await hass.async_block_till_done()
    await pick(hass, "Normal")
    assert room.setback["active"] is False
    assert eco_writes(services) == [18.0, 18.0, 15.0]  # setback gives back the profile's value, then the profile gives back the normal one
    assert "night" not in room.mechanisms.get("profile", {})


async def test_a_person_changing_eco_during_the_setback_is_still_left_alone_when_the_profile_ends(
    hass: HomeAssistant, hass_storage, env, services, freezer
) -> None:
    room = await live_room(hass, hass_storage, env, freezer, settings={"setback": True})
    await pick(hass, "Guests")
    room.setback.update({"active": True, "night_of": dt_util.now().date().isoformat(), "eco_base": 18.0, "eco_target": 19.0, "applied_at": None})
    hass.states.async_set(ECO_NUMBER, "17.0", {"min": 5, "max": 30, "step": 0.5})  # neither Hearth's 18 nor the setback's 19
    await hass.async_block_till_done()
    await pick(hass, "Normal")
    assert eco_writes(services) == [18.0]
    assert "night" not in room.mechanisms.get("profile", {})


async def test_the_night_temperature_goes_back_when_the_profile_ends_in_a_paused_house(
    hass: HomeAssistant, hass_storage, env, services, freezer
) -> None:
    """The spec says the value goes back when the profile ends. It used to wait for somebody to come home."""
    room = await live_room(hass, hass_storage, env, freezer)
    await pick(hass, "Guests")
    hass.states.async_set(ECO_NUMBER, "18.0", {"min": 5, "max": 30, "step": 0.5})
    await hass.async_block_till_done()
    await toggle(hass, PAUSED, True)
    await pick(hass, "Normal")
    assert room.dormant_reason == "paused"
    assert eco_writes(services) == [18.0, 15.0]
    assert "night" not in room.mechanisms.get("profile", {})


async def test_a_night_temperature_changed_meanwhile_is_not_put_back_in_a_paused_house(
    hass: HomeAssistant, hass_storage, env, services, freezer
) -> None:
    room = await live_room(hass, hass_storage, env, freezer)
    await pick(hass, "Guests")
    hass.states.async_set(ECO_NUMBER, "17.0", {"min": 5, "max": 30, "step": 0.5})
    await hass.async_block_till_done()
    await toggle(hass, PAUSED, True)
    await pick(hass, "Normal")
    assert eco_writes(services) == [18.0]
    assert "night" not in room.mechanisms.get("profile", {})


# ---------------------------------------------------------------- learning and forecast skip


async def test_a_profile_that_does_not_learn_stands_down_but_records_nothing(hass: HomeAssistant, hass_storage, env, services, freezer) -> None:
    today = dt_util.start_of_local_day()
    env.add(GUESTS_ID, GUEST_ATTRS, state="off")
    freezer.move_to(local(today, 15, 0))
    seed_store(hass_storage, t_rm=7.5, settings={"learning": True}, extra={"last_written": {"comfort": 21.0}})
    set_vtherm(hass, preset="comfort", current=19.0, target=21.0)
    set_numbers(hass, comfort=21.0)
    room = await setup_room(hass, profile_entry())
    await pick(hass, "Guests")
    human(hass, preset="boost", current=19.0, target=22.0)  # a guest turns it up
    await hass.async_block_till_done()
    assert room.standdown_active and room.standdown.cause == "manual_preset"
    assert room.ledger.entries == []
    assert room.learning["ignored"][-1]["reason"] == "profile"
    # back to Normal: the same kind of change is learnt from again
    await pick(hass, "Normal")
    human(hass, preset="comfort", current=19.0, target=21.0)
    await hass.async_block_till_done()
    human(hass, preset="boost", current=19.0, target=22.0)
    await hass.async_block_till_done()
    assert len(room.ledger.entries) == 1


async def test_a_profile_that_learns_records_as_normal(hass: HomeAssistant, hass_storage, env, services, freezer) -> None:
    today = dt_util.start_of_local_day()
    env.add(GUESTS_ID, GUEST_ATTRS, state="off")
    freezer.move_to(local(today, 15, 0))
    seed_store(hass_storage, t_rm=7.5, settings={"learning": True}, extra={"last_written": {"comfort": 21.0}})
    set_vtherm(hass, preset="comfort", current=19.0, target=21.0)
    set_numbers(hass, comfort=21.0)
    room = await setup_room(hass, profile_entry([sub("guests", profile_data(learn=True))]))
    await pick(hass, "Guests")
    human(hass, preset="boost", current=19.0, target=22.0)
    await hass.async_block_till_done()
    assert room.standdown_active and len(room.ledger.entries) == 1


async def _skip_room(hass, hass_storage, env, freezer, profiles):
    env.add(GUESTS_ID, GUEST_ATTRS, state="off")
    today = dt_util.start_of_local_day()
    freezer.move_to(local(today, 6, 0))
    seed_store(hass_storage, t_rm=10.0, settings={"skip": True})
    set_vtherm(hass, preset="comfort", current=18.0, outdoor=12.0)
    set_numbers(hass)
    hass.states.async_set(WEATHER, "cloudy")
    room = await setup_room(hass, profile_entry(profiles, weather_entity_id=WEATHER))
    install_weather(hass, high=19.0)
    await refresh_forecast(hass)
    return room, today


async def test_forecast_skip_is_off_in_a_profile_by_default(hass: HomeAssistant, hass_storage, env, services, freezer) -> None:
    room, today = await _skip_room(hass, hass_storage, env, freezer, None)
    await pick(hass, "Guests")
    services["set_preset"].clear()
    await tick(hass, freezer, local(today, 6, 46))  # the skip's decision time, with a forecast that would skip
    assert room.skip["status"] != "active" and "eco" not in preset_calls(services)
    assert not room.skip_enabled()
    assert hass.states.get("sensor.hearth_living_room_skip_status").state != "active"


async def test_forecast_skip_runs_in_a_profile_that_turns_it_on(hass: HomeAssistant, hass_storage, env, services, freezer) -> None:
    room, today = await _skip_room(hass, hass_storage, env, freezer, [sub("guests", profile_data(skip=True))])
    await pick(hass, "Guests")
    services["set_preset"].clear()
    await tick(hass, freezer, local(today, 6, 46))
    assert room.skip["status"] == "active"
    assert preset_calls(services)[-1] == "eco"


async def test_the_skip_is_on_again_under_normal(hass: HomeAssistant, hass_storage, env, services, freezer) -> None:
    room, today = await _skip_room(hass, hass_storage, env, freezer, None)
    await pick(hass, "Guests")
    await pick(hass, "Normal")
    assert room.skip_enabled()
    await tick(hass, freezer, local(today, 6, 46))
    assert room.skip["status"] == "active"


# ---------------------------------------------------------------- repairs raised from the profile's schedules


def issue(hass: HomeAssistant, key: str, subentry_id: str = "guests"):
    return ir.async_get(hass).async_get_issue(DOMAIN, f"{key}_{subentry_id}")


async def test_a_day_conflict_in_a_profile_is_a_repair_and_clears_when_fixed(hass: HomeAssistant, hass_storage, env, services, freezer) -> None:
    env.add(SICK_ID, GUEST_ATTRS, state="off")  # both cover every day
    await live_room(hass, hass_storage, env, freezer, profiles=[sub("guests", profile_data(schedules=(GUESTS_ID, SICK_ID)))])
    found = issue(hass, "profile_day_conflict")
    assert found is not None
    assert found.translation_placeholders["profile"] == "Guests" and GUESTS_ID in found.translation_placeholders["entities"]
    assert hass.states.get(SELECT).state == "Normal"  # raised when saved, not when switched on
    env.update(SICK_ID, weekdays=[])  # an entity with no weekdays is unusable instead
    await hass.async_block_till_done()
    assert issue(hass, "profile_day_conflict") is None
    assert issue(hass, "profile_unsupported_action") is not None
    env.update(SICK_ID, weekdays=["sat"])
    env.update(GUESTS_ID, weekdays=["mon", "tue", "wed", "thu", "fri"])
    await hass.async_block_till_done()
    assert issue(hass, "profile_day_conflict") is None and issue(hass, "profile_unsupported_action") is None


async def test_an_unsupported_action_in_a_profile_is_a_repair(hass: HomeAssistant, hass_storage, env, services, freezer) -> None:
    env.add(GUESTS_ID, {**GUEST_ATTRS, "actions": [act("eco"), {"service": "light.turn_on", "data": {}}, act("eco")]}, state="off")
    today = dt_util.start_of_local_day()
    freezer.move_to(local(today, 12, 0))
    seed_store(hass_storage, t_rm=10.0, settings={"schedule": True})
    set_vtherm(hass, preset="eco", current=18.0)
    set_numbers(hass)
    await setup_room(hass, profile_entry())
    assert issue(hass, "profile_unsupported_action") is not None
    env.update(GUESTS_ID, actions=GUEST_ATTRS["actions"])
    await hass.async_block_till_done()
    assert issue(hass, "profile_unsupported_action") is None


async def test_a_profile_schedule_shared_with_another_climate_is_a_repair_and_is_not_switched_off(
    hass: HomeAssistant, hass_storage, env, services, freezer
) -> None:
    env.add(GUESTS_ID, {**GUEST_ATTRS, "entities": [VTHERM, BEDROOM]}, state="on")
    today = dt_util.start_of_local_day()
    freezer.move_to(local(today, 12, 0))
    seed_store(hass_storage, t_rm=10.0, settings={"schedule": True})
    set_vtherm(hass, preset="eco", current=18.0)
    set_numbers(hass)
    room = await setup_room(hass, profile_entry())
    found = issue(hass, "profile_shared_source")
    assert found is not None and BEDROOM in found.translation_placeholders["detail"]
    # switching it off would stop the bedroom's heating, so Hearth leaves it be, and the room's own schedules are still taken over
    assert hass.states.get(GUESTS_ID).state == "on"
    assert sorted(env.calls_for("turn_off")) == sorted(SOURCES) and room.took_over
    env.update(GUESTS_ID, entities=[VTHERM])
    await hass.async_block_till_done()
    assert issue(hass, "profile_shared_source") is None
    assert hass.states.get(GUESTS_ID).state == "off"  # now safe, so it is kept off too


async def test_profile_repairs_are_cleared_on_unload(hass: HomeAssistant, hass_storage, env, services, freezer) -> None:
    env.add(SICK_ID, GUEST_ATTRS, state="off")
    room = await live_room(hass, hass_storage, env, freezer, profiles=[sub("guests", profile_data(schedules=(GUESTS_ID, SICK_ID)))])
    assert issue(hass, "profile_day_conflict") is not None
    assert await hass.config_entries.async_unload(room.entry.entry_id)
    await hass.async_block_till_done()
    assert issue(hass, "profile_day_conflict") is None


async def test_a_room_on_the_explicit_source_ignores_its_profiles(hass: HomeAssistant, hass_storage, env, services, freezer) -> None:
    env.add(GUESTS_ID, GUEST_ATTRS, state="on")
    today = dt_util.start_of_local_day()
    freezer.move_to(local(today, 12, 0))
    seed_store(hass_storage, t_rm=10.0, settings={"schedule": True})
    set_vtherm(hass, preset="eco", current=18.0)
    set_numbers(hass)
    room = await setup_room(hass, profile_entry(schedule_source="explicit"))
    await pick(hass, "Guests")
    assert room.active_profile is None and room.source_ids == [] and room.known_source_ids == []
    assert hass.states.get(GUESTS_ID).state == "on" and env.calls == []


# ---------------------------------------------------------------- add, edit and remove in the UI


async def start_flow(hass: HomeAssistant, entry: MockConfigEntry, source: str = "user", subentry_id: str | None = None):
    context = {"source": source}
    if subentry_id:
        context["subentry_id"] = subentry_id
    return await hass.config_entries.subentries.async_init((entry.entry_id, SUBENTRY_PROFILE), context=context)


async def test_a_profile_is_added_in_the_ui_and_the_room_reloads_once(hass: HomeAssistant, hass_storage, env, services, freezer) -> None:
    room = await live_room(hass, hass_storage, env, freezer, profiles=[])
    entry = room.entry
    assert hass.states.get(SELECT).attributes["options"] == ["Normal"]
    with patch.object(hass.config_entries, "async_reload", wraps=hass.config_entries.async_reload) as reload:
        result = await start_flow(hass, entry)
        assert result["type"] is FlowResultType.FORM and result["step_id"] == "user"
        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"],
            {"name": "Guests", "schedules": [GUESTS_ID], "night_temperature": 18, "learn_from_manual_changes": False, "forecast_skip": False},
        )
        await hass.async_block_till_done()
        assert reload.call_count == 1
    assert result["type"] is FlowResultType.CREATE_ENTRY and result["title"] == "Guests"
    (created,) = [s for s in entry.subentries.values() if s.subentry_type == SUBENTRY_PROFILE]
    assert dict(created.data) == profile_data()
    assert hass.states.get(SELECT).attributes["options"] == ["Normal", "Guests"]
    assert hass.data[DOMAIN]["rooms"][entry.entry_id].known_source_ids == ALL_IDS


async def test_a_profile_is_edited_in_the_ui(hass: HomeAssistant, hass_storage, env, services, freezer) -> None:
    room = await live_room(hass, hass_storage, env, freezer)
    entry = room.entry
    result = await start_flow(hass, entry, "reconfigure", "guests")
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "reconfigure"
    with patch.object(hass.config_entries, "async_reload", wraps=hass.config_entries.async_reload) as reload:
        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"],
            {"name": "Visitors", "schedules": [GUESTS_ID], "night_temperature": 17.5, "learn_from_manual_changes": True, "forecast_skip": True},
        )
        await hass.async_block_till_done()
        assert reload.call_count == 1
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "reconfigure_successful"
    subentry = entry.subentries["guests"]
    assert subentry.title == "Visitors"
    assert dict(subentry.data) == profile_data("Visitors", night=17.5, learn=True, skip=True)
    assert hass.states.get(SELECT).attributes["options"] == ["Normal", "Visitors"]


async def test_a_profile_is_removed_in_the_ui_and_the_room_reloads_once(hass: HomeAssistant, hass_storage, env, services, freezer) -> None:
    room = await live_room(hass, hass_storage, env, freezer)
    entry = room.entry
    with patch.object(hass.config_entries, "async_reload", wraps=hass.config_entries.async_reload) as reload:
        hass.config_entries.async_remove_subentry(entry, "guests")
        await hass.async_block_till_done()
        assert reload.call_count == 1
    assert hass.states.get(SELECT).attributes["options"] == ["Normal"]
    assert hass.data[DOMAIN]["rooms"][entry.entry_id].known_source_ids == SOURCES


async def test_the_form_refuses_a_bad_profile(hass: HomeAssistant, hass_storage, env, services, freezer) -> None:
    room = await live_room(hass, hass_storage, env, freezer)
    entry = room.entry
    base = {"schedules": [GUESTS_ID], "learn_from_manual_changes": False, "forecast_skip": False}

    async def submit(**changes):
        result = await start_flow(hass, entry)
        return await hass.config_entries.subentries.async_configure(result["flow_id"], {"name": "Holiday", **base, **changes})

    assert (await submit(name="guests"))["errors"] == {"name": "name_duplicate"}
    assert (await submit(name="Normal"))["errors"] == {"name": "name_reserved"}
    assert (await submit(name="  "))["errors"] == {"name": "name_required"}
    assert (await submit(schedules=[]))["errors"] == {"schedules": "no_schedules"}
    assert (await submit(night_temperature=25))["errors"] == {"night_temperature": "night_above_band"}  # the band tops out at 22
    # editing a profile may keep its own name
    result = await start_flow(hass, entry, "reconfigure", "guests")
    result = await hass.config_entries.subentries.async_configure(result["flow_id"], {"name": "Guests", **base})
    assert result["type"] is FlowResultType.ABORT


async def test_a_profile_without_a_night_temperature_saves_without_the_key(hass: HomeAssistant, hass_storage, env, services, freezer) -> None:
    room = await live_room(hass, hass_storage, env, freezer, profiles=[])
    result = await start_flow(hass, room.entry)
    await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"name": "Sick day", "schedules": [SICK_ID], "learn_from_manual_changes": True, "forecast_skip": False}
    )
    await hass.async_block_till_done()
    (created,) = [s for s in room.entry.subentries.values()]
    assert "night_temperature" not in created.data and created.data["learn_from_manual_changes"] is True


async def test_a_room_with_only_a_stored_schedule_follows_a_profile_and_comes_back_to_it(
    hass: HomeAssistant, hass_storage, env, services, freezer
) -> None:
    from .test_schedule import SCHEDULE

    env.add(GUESTS_ID, GUEST_ATTRS, state="on")
    today = dt_util.start_of_local_day()
    freezer.move_to(local(today, 12, 0))
    seed_store(hass_storage, t_rm=10.0, settings={"schedule": True})
    set_vtherm(hass, preset="eco", current=18.0)
    set_numbers(hass)
    base = make_entry(options={"schedule": SCHEDULE})
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=base.title,
        unique_id=base.unique_id,
        data=dict(base.data),
        options=dict(base.options),
        subentries_data=[sub("guests", profile_data())],
    )
    room = await setup_room(hass, entry)
    stored = room.schedule_model.to_dict()
    assert stored and room.schedule_source == "explicit"
    assert hass.states.get(GUESTS_ID).state == "off"  # the profile's schedule is kept off even while it is not in use
    await pick(hass, "Guests")
    assert room.schedule_source == "scheduler" and room.schedule_model.to_dict()["mon"] == GUEST_BLOCKS
    await pick(hass, "Normal")
    assert room.schedule_source == "explicit" and room.schedule_model.to_dict() == stored
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(GUESTS_ID).state == "on"  # found on, so given back on


# ---------------------------------------------------------------- owner rulings 2026-12-07: the night temperature when a room goes away


def eco_state(hass: HomeAssistant, value: str) -> None:
    hass.states.async_set(ECO_NUMBER, value, {"min": 5, "max": 30, "step": 0.5})


async def guests_night(hass, hass_storage, env, services, freezer, **kwargs):
    """A live room on the Guests profile, whose night temperature (18, over a normal 15) is in force and showing on the eco number."""
    room = await live_room(hass, hass_storage, env, freezer, **kwargs)
    await pick(hass, "Guests")
    eco_state(hass, "18.0")
    await hass.async_block_till_done()
    assert eco_writes(services) == [18.0] and room.prof["night"] == {"found": 15.0, "written": 18.0}
    return room


def stored_profile(hass_storage) -> dict:
    return hass_storage[room_store_key()]["data"]["mechanisms"].get("profile", {})


async def test_disabling_a_room_puts_the_night_temperature_back(hass: HomeAssistant, hass_storage, env, services, freezer) -> None:
    from homeassistant.config_entries import ConfigEntryDisabler

    room = await guests_night(hass, hass_storage, env, services, freezer)
    await hass.config_entries.async_set_disabled_by(room.entry.entry_id, ConfigEntryDisabler.USER)
    await hass.async_block_till_done()
    assert eco_writes(services) == [18.0, 15.0]
    assert "night" not in stored_profile(hass_storage) and stored_profile(hass_storage)["selected"] == "guests"  # the choice itself stays


async def test_removing_a_room_puts_the_night_temperature_back(hass: HomeAssistant, hass_storage, env, services, freezer) -> None:
    room = await guests_night(hass, hass_storage, env, services, freezer)
    await hass.config_entries.async_remove(room.entry.entry_id)
    await hass.async_block_till_done()
    assert eco_writes(services) == [18.0, 15.0]
    assert "night" not in stored_profile(hass_storage)


async def test_a_reload_does_not_put_the_night_temperature_back_and_the_record_survives(
    hass: HomeAssistant, hass_storage, env, services, freezer
) -> None:
    room = await guests_night(hass, hass_storage, env, services, freezer)
    entry = room.entry
    await hass.config_entries.async_reload(entry.entry_id)  # what Home Assistant does for any reload
    await hass.async_block_till_done()
    assert eco_writes(services) == [18.0]
    # an options change reloads through the entry's update listener
    hass.config_entries.async_update_entry(entry, options={**entry.options, "arrival_hold_min": 30})
    await hass.async_block_till_done()
    # and so does a change to a profile's subentry
    subentry = entry.subentries["guests"]
    hass.config_entries.async_update_subentry(entry, subentry, title="Visitors", data={**subentry.data, "name": "Visitors"})
    await hass.async_block_till_done()
    reloaded = hass.data[DOMAIN]["rooms"][entry.entry_id]
    assert eco_writes(services) == [18.0], "a reload put the eco temperature back and then wrote the profile's again"
    assert reloaded.prof["night"] == {"found": 15.0, "written": 18.0} and reloaded.profile_option == "Visitors"


async def test_home_assistant_stopping_does_not_put_the_night_temperature_back(
    hass: HomeAssistant, hass_storage, env, services, freezer
) -> None:
    from homeassistant.const import EVENT_HOMEASSISTANT_STOP

    room = await guests_night(hass, hass_storage, env, services, freezer)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()
    assert eco_writes(services) == [18.0] and room.prof["night"] == {"found": 15.0, "written": 18.0}


async def test_a_night_temperature_somebody_changed_is_left_when_the_room_is_disabled_or_removed(
    hass: HomeAssistant, hass_storage, env, services, freezer
) -> None:
    from homeassistant.config_entries import ConfigEntryDisabler

    room = await guests_night(hass, hass_storage, env, services, freezer)
    eco_state(hass, "17.0")  # a person's own value
    await hass.async_block_till_done()
    await hass.config_entries.async_set_disabled_by(room.entry.entry_id, ConfigEntryDisabler.USER)
    await hass.async_block_till_done()
    assert eco_writes(services) == [18.0] and "night" not in stored_profile(hass_storage)  # theirs stands, and the record is dropped


async def test_with_the_eco_number_unavailable_nothing_is_written_and_the_record_is_kept(
    hass: HomeAssistant, hass_storage, env, services, freezer
) -> None:
    """The safe choice: a blind write could clobber a value Hearth cannot see. The record stays in the room's store, so the
    room puts the value back when it next loads, whether re-enabled or added again."""
    from homeassistant.config_entries import ConfigEntryDisabler

    room = await guests_night(hass, hass_storage, env, services, freezer)
    entry = room.entry
    eco_state(hass, "unavailable")
    await hass.async_block_till_done()
    await hass.config_entries.async_set_disabled_by(entry.entry_id, ConfigEntryDisabler.USER)
    await hass.async_block_till_done()
    assert eco_writes(services) == [18.0] and stored_profile(hass_storage)["night"] == {"found": 15.0, "written": 18.0}
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert eco_writes(services) == [18.0] and stored_profile(hass_storage)["night"] == {"found": 15.0, "written": 18.0}


async def test_the_setback_is_ended_first_when_a_room_with_a_night_temperature_is_disabled_or_removed(
    hass: HomeAssistant, hass_storage, env, services, freezer
) -> None:
    from homeassistant.config_entries import ConfigEntryDisabler

    room = await guests_night(hass, hass_storage, env, services, freezer, settings={"setback": True})
    room.setback.update({"active": True, "night_of": dt_util.now().date().isoformat(), "eco_base": 18.0, "eco_target": 19.0, "applied_at": None})
    eco_state(hass, "19.0")  # the setback's raise over the profile's 18
    await hass.async_block_till_done()
    await hass.config_entries.async_set_disabled_by(room.entry.entry_id, ConfigEntryDisabler.USER)
    await hass.async_block_till_done()
    assert eco_writes(services) == [18.0, 18.0, 15.0]  # setback gives back the profile's value, then the profile gives back the normal one


async def test_a_paused_house_still_gets_the_night_temperature_back_when_a_room_is_removed(
    hass: HomeAssistant, hass_storage, env, services, freezer
) -> None:
    room = await guests_night(hass, hass_storage, env, services, freezer)
    await toggle(hass, PAUSED, True)
    await hass.config_entries.async_remove(room.entry.entry_id)
    await hass.async_block_till_done()
    assert eco_writes(services) == [18.0, 15.0]


# ---------------------------------------------------------------- owner ruling 2026-12-07: hand back what the room was running


async def test_unload_hands_back_the_selected_profiles_schedule_and_leaves_the_normal_ones_off(
    hass: HomeAssistant, hass_storage, env, services, freezer
) -> None:
    room = await live_room(hass, hass_storage, env, freezer)
    await pick(hass, "Guests")
    env.clear()
    assert await hass.config_entries.async_unload(room.entry.entry_id)
    await hass.async_block_till_done()
    assert env.calls_for("turn_on") == [GUESTS_ID]
    assert hass.states.get(GUESTS_ID).state == "on"
    assert hass.states.get(WEEKDAY_ID).state == "off" and hass.states.get(WEEKEND_ID).state == "off"


async def test_with_normal_selected_the_global_switch_hands_back_the_normal_schedules_only(
    hass: HomeAssistant, hass_storage, env, services, freezer
) -> None:
    await live_room(hass, hass_storage, env, freezer)
    await hass.data[DOMAIN]["global"].async_set_active(False)
    await hass.async_block_till_done()
    assert sorted(env.calls_for("turn_on")) == sorted(SOURCES)  # as before the ruling
    assert hass.states.get(GUESTS_ID).state == "off"


async def test_the_global_switch_the_schedule_switch_and_observe_hand_back_the_selected_profile(
    hass: HomeAssistant, hass_storage, env, services, freezer
) -> None:
    room = await live_room(hass, hass_storage, env, freezer)
    await pick(hass, "Guests")
    for stop, resume in (
        (lambda: hass.data[DOMAIN]["global"].async_set_active(False), lambda: hass.data[DOMAIN]["global"].async_set_active(True)),
        (lambda: room.async_set_setting("schedule", False), lambda: room.async_set_setting("schedule", True)),
        (lambda: room.async_set_setting("observe", True), lambda: room.async_set_setting("observe", False)),
    ):
        env.clear()
        await stop()
        await hass.async_block_till_done()
        assert env.calls_for("turn_on") == [GUESTS_ID] and not room.took_over
        assert hass.states.get(WEEKDAY_ID).state == "off" and hass.states.get(WEEKEND_ID).state == "off"
        env.clear()
        await resume()  # taking the room back switches them off again, as before
        await hass.async_block_till_done()
        assert sorted(env.calls_for("turn_off")) == sorted(ALL_IDS) and room.took_over
        assert all(hass.states.get(e).state == "off" for e in ALL_IDS)


async def test_a_schedule_handed_back_with_its_profile_is_not_later_given_back_beside_the_normal_ones(
    hass: HomeAssistant, hass_storage, env, services, freezer
) -> None:
    """Hearth switched Guests on itself, so when it takes the room back and later hands it back with Normal selected the Guests
    schedule is not "found on": the found-on safeguard of D78 still keeps two schedules from running side by side."""
    room = await live_room(hass, hass_storage, env, freezer)
    await pick(hass, "Guests")
    await hass.data[DOMAIN]["global"].async_set_active(False)
    await hass.async_block_till_done()
    assert room.profile_handed() == [GUESTS_ID]
    await hass.data[DOMAIN]["global"].async_set_active(True)
    await hass.async_block_till_done()
    assert room.took_over and room.profile_handed() == [] and room.profile_found_on() == []
    await pick(hass, "Normal")
    env.clear()
    await hass.data[DOMAIN]["global"].async_set_active(False)
    await hass.async_block_till_done()
    assert sorted(env.calls_for("turn_on")) == sorted(SOURCES)
    assert hass.states.get(GUESTS_ID).state == "off"


async def test_the_handed_back_mark_is_kept_in_the_store(hass: HomeAssistant, hass_storage, env, services, freezer) -> None:
    room = await live_room(hass, hass_storage, env, freezer)
    await pick(hass, "Guests")
    assert await hass.config_entries.async_unload(room.entry.entry_id)
    await hass.async_block_till_done()
    assert stored_profile(hass_storage)["handed"] == [GUESTS_ID]
    room = await setup_room_again(hass, room.entry)
    assert room.took_over and room.profile_handed() == [] and room.profile_found_on() == []  # not read as "found on"


async def setup_room_again(hass: HomeAssistant, entry):
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return hass.data[DOMAIN]["rooms"][entry.entry_id]


async def test_removing_a_room_with_a_profile_selected_gives_back_the_profiles_schedule_only(
    hass: HomeAssistant, hass_storage, env, services, freezer
) -> None:
    room = await live_room(hass, hass_storage, env, freezer)
    await pick(hass, "Guests")
    env.clear()
    await hass.config_entries.async_remove(room.entry.entry_id)
    await hass.async_block_till_done()
    assert set(env.calls_for("turn_on")) == {GUESTS_ID}
    assert hass.states.get(GUESTS_ID).state == "on"
    assert hass.states.get(WEEKDAY_ID).state == "off" and hass.states.get(WEEKEND_ID).state == "off"


async def test_removing_a_room_with_normal_selected_still_gives_back_the_normal_schedules(
    hass: HomeAssistant, hass_storage, env, services, freezer
) -> None:
    room = await live_room(hass, hass_storage, env, freezer)
    env.clear()
    await hass.config_entries.async_remove(room.entry.entry_id)
    await hass.async_block_till_done()
    assert set(env.calls_for("turn_on")) == set(SOURCES) and hass.states.get(GUESTS_ID).state == "off"


async def test_the_night_temperature_is_not_carried_over_by_a_hand_back(
    hass: HomeAssistant, hass_storage, env, services, freezer
) -> None:
    """The profile's schedule runs on, but eco goes back under the existing rule: only the schedule is handed back."""
    room = await guests_night(hass, hass_storage, env, services, freezer)
    await hass.data[DOMAIN]["global"].async_set_active(False)
    await hass.async_block_till_done()
    assert env.calls_for("turn_on") == [GUESTS_ID] and eco_writes(services) == [18.0, 15.0]
