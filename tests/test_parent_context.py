"""D74: every service call Hearth makes carries a parent context, and Hearth's own classification of changes is unchanged."""

from __future__ import annotations

from homeassistant.const import EVENT_CALL_SERVICE
from homeassistant.core import Context, Event, HomeAssistant, ServiceCall
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_capture_events, async_mock_service

from custom_components.hearth.const import CONF_SCHEDULER_ENTITIES, CONF_WEATHER, DOMAIN
from custom_components.hearth.hearth_call import PARENT_CONTEXT_ID, async_call_service, hearth_context

from .conftest import VTHERM, make_entry, seed_store, set_numbers, set_vtherm, setup_room, vtherm_attrs
from .test_forecast_skip import install_weather, local
from .test_pause_and_origin import automation, human
from .test_schedule import install_workday, opts, tick
from .test_scheduler_source import SOURCES, WEEKDAY_ATTRS, WEEKDAY_ID, WEEKEND_ATTRS, WEEKEND_ID, FakeScheduler


def has_parent(context: Context) -> bool:
    return context.parent_id == PARENT_CONTEXT_ID and context.user_id is None


def hearth_events(events: list[Event], domain: str, service: str) -> list[Event]:
    return [e for e in events if e.data["domain"] == domain and e.data["service"] == service]


# ---------------------------------------------------------------- the helper


def test_hearth_context_has_a_parent_a_fresh_id_and_no_user() -> None:
    first, second = hearth_context(), hearth_context()
    assert first.parent_id == second.parent_id == PARENT_CONTEXT_ID
    assert first.user_id is None and second.user_id is None
    assert first.id != second.id != PARENT_CONTEXT_ID


async def test_helper_passes_the_context_response_and_blocking_through(hass: HomeAssistant) -> None:
    seen: list[ServiceCall] = []

    async def handler(call: ServiceCall):
        seen.append(call)
        return {"ok": call.data["x"]}

    from homeassistant.core import SupportsResponse

    hass.services.async_register("test", "echo", handler, supports_response=SupportsResponse.ONLY)
    result = await async_call_service(hass, "test", "echo", {"x": 3}, return_response=True)
    assert result == {"ok": 3}
    assert has_parent(seen[0].context)


# ---------------------------------------------------------------- every kind of call Hearth makes


async def test_preset_and_number_writes_carry_the_parent_context(hass: HomeAssistant, hass_storage, services, freezer) -> None:
    today = dt_util.start_of_local_day()
    await tick(hass, freezer, local(today, 5, 0))
    seed_store(hass_storage, t_rm=10.0, settings={"schedule": True})
    set_vtherm(hass, preset="eco", current=18.0)
    set_numbers(hass, comfort=19.0)
    await setup_room(hass, make_entry(options=opts()))
    await tick(hass, freezer, local(today, 6, 30, 3))  # the 06:30 block: climate.set_preset_mode
    assert services["set_preset"], "the schedule wrote a preset"
    assert services["set_value"], "the adaptive comfort wrote a preset temperature"
    for call in services["set_preset"] + services["set_value"]:
        assert has_parent(call.context)


async def test_timed_preset_call_carries_the_parent_context(hass: HomeAssistant, hass_storage, services, freezer) -> None:
    timed = async_mock_service(hass, "versatile_thermostat", "set_timed_preset")
    await tick(hass, freezer, local(dt_util.start_of_local_day(), 18, 0))
    seed_store(hass_storage, t_rm=14.0, settings={"learning": True}, extra={"last_written": {"comfort": 20.5}})
    set_numbers(hass, comfort=20.5)
    set_vtherm(hass, preset="comfort", current=20.5, target=20.5)
    await setup_room(hass, make_entry(options=opts()))
    await hass.services.async_call(DOMAIN, "boost", {"vtherm_entity_id": VTHERM, "minutes": 30, "temperature": 21.5}, blocking=True)
    await hass.async_block_till_done()
    assert timed and all(has_parent(c.context) for c in timed)
    assert services["set_value"] and all(has_parent(c.context) for c in services["set_value"])  # the chosen boost temperature


async def test_scheduler_switch_calls_carry_the_parent_context(hass: HomeAssistant, services) -> None:
    assert await async_setup_component(hass, "switch", {})
    scheduler = FakeScheduler(hass)
    scheduler.add(WEEKDAY_ID, WEEKDAY_ATTRS)
    scheduler.add(WEEKEND_ID, WEEKEND_ATTRS)
    set_vtherm(hass, preset="eco", current=18.0)
    set_numbers(hass)
    events = async_capture_events(hass, EVENT_CALL_SERVICE)
    entry = make_entry(options={CONF_SCHEDULER_ENTITIES: list(SOURCES)})
    room = await setup_room(hass, entry)
    await room.async_set_setting("schedule", True)  # take over: switch.turn_off
    off = [e for e in hearth_events(events, "switch", "turn_off") if e.data["service_data"].get("entity_id") in SOURCES]
    assert len(off) == 2 and all(has_parent(e.context) for e in off)
    # a source switched back on is switched off again
    scheduler.set_state(WEEKDAY_ID, "on")
    await hass.async_block_till_done()
    again = [e for e in hearth_events(events, "switch", "turn_off") if e.data["service_data"].get("entity_id") == WEEKDAY_ID]
    assert len(again) >= 2 and all(has_parent(e.context) for e in again)
    # hand back: switch.turn_on
    await room.async_set_setting("schedule", False)
    on = hearth_events(events, "switch", "turn_on")
    on = [e for e in on if e.data["service_data"].get("entity_id") in SOURCES]
    assert len(on) == 2 and all(has_parent(e.context) for e in on)
    # removing the room gives the sources back too
    await room.async_set_setting("schedule", True)
    scheduler.clear()
    events.clear()
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    removed = [e for e in hearth_events(events, "switch", "turn_on") if e.data["service_data"].get("entity_id") in SOURCES]
    assert removed and all(has_parent(e.context) for e in removed)


async def test_forecast_and_workday_lookups_carry_the_parent_context(hass: HomeAssistant, hass_storage, services, freezer) -> None:
    await tick(hass, freezer, local(dt_util.start_of_local_day(), 5, 0))
    install_weather(hass)
    install_workday(hass, set())
    events = async_capture_events(hass, EVENT_CALL_SERVICE)
    seed_store(hass_storage, t_rm=10.0)
    set_vtherm(hass)
    set_numbers(hass)
    await setup_room(hass, make_entry(options=opts(workday_entity_id="binary_sensor.workday", **{CONF_WEATHER: "weather.home"})))
    await hass.services.async_call(DOMAIN, "refresh_forecast", {}, blocking=True)
    await hass.async_block_till_done()
    forecasts = hearth_events(events, "weather", "get_forecasts")
    workdays = hearth_events(events, "workday", "check_date")
    assert forecasts and workdays
    assert all(has_parent(e.context) for e in forecasts + workdays)


async def test_no_service_call_hearth_makes_lacks_a_parent_context(hass: HomeAssistant, hass_storage, services, freezer) -> None:
    """Everything Hearth does on its own, in one run: any call whose context has no parent is a gap in the routing."""
    today = dt_util.start_of_local_day()
    await tick(hass, freezer, local(today, 5, 0))
    install_weather(hass)
    install_workday(hass, set())
    events = async_capture_events(hass, EVENT_CALL_SERVICE)
    seed_store(hass_storage, t_rm=10.0, settings={"schedule": True, "skip": True})
    set_vtherm(hass, preset="eco", current=18.0)
    set_numbers(hass)
    await setup_room(hass, make_entry(options=opts(workday_entity_id="binary_sensor.workday", **{CONF_WEATHER: "weather.home"})))
    await tick(hass, freezer, local(today, 6, 30, 3))
    await hass.services.async_call(DOMAIN, "recompute", {"force": True}, blocking=True)
    await hass.async_block_till_done()
    hearths_own = [e for e in events if e.data["domain"] != DOMAIN]  # the test's own calls into hearth.* are excluded
    assert hearths_own
    assert all(has_parent(e.context) for e in hearths_own), [(e.data["domain"], e.data["service"]) for e in hearths_own if not has_parent(e.context)]


# ---------------------------------------------------------------- D47 is unchanged


async def test_hearths_own_writes_still_read_as_its_own_with_the_real_context(
    hass: HomeAssistant, hass_storage, services, freezer
) -> None:
    """The VTherm's state change carries the call's context (parent set, no user): still not an override of any kind."""
    today = dt_util.start_of_local_day()
    await tick(hass, freezer, local(today, 5, 0))
    seed_store(hass_storage, t_rm=10.0, settings={"schedule": True, "learning": True})
    automation(hass, preset="eco", current=18.0, target=15.0)
    set_numbers(hass)

    async def climate_handler(call: ServiceCall) -> None:
        hass.states.async_set(VTHERM, "heat", vtherm_attrs(preset=call.data["preset_mode"], current=18.0), context=call.context)

    room = await setup_room(hass, make_entry(options=opts()))
    hass.services.async_register("climate", "set_preset_mode", climate_handler)
    await tick(hass, freezer, local(today, 6, 30, 3))
    assert hass.states.get(VTHERM).attributes["preset_mode"] == "comfort"
    assert hass.states.get(VTHERM).context.parent_id == PARENT_CONTEXT_ID
    assert not room.standdown_active and room.ledger.entries == [] and room.learning["ignored"] == []
    assert room.last_external_change is None


async def test_a_persons_and_an_automations_change_classify_as_before(hass: HomeAssistant, hass_storage, services, freezer) -> None:
    today = dt_util.start_of_local_day()
    await tick(hass, freezer, local(today, 15, 0))
    seed_store(hass_storage, t_rm=7.5, settings={"learning": True}, extra={"last_written": {"comfort": 21.0}})
    automation(hass, preset="comfort", current=19.0, target=21.0)
    set_numbers(hass, comfort=21.0)
    room = await setup_room(hass, make_entry())
    # an automation's own parent context is still an automation's
    hass.states.async_set(VTHERM, "heat", vtherm_attrs(preset="boost", current=19.0, target=22.0), context=Context(parent_id="some-run"))
    await hass.async_block_till_done()
    assert room.last_external_change["origin"] == "automation" and room.ledger.entries == []
    room.standdown.clear()
    freezer.tick(60)
    human(hass, preset="comfort", current=19.0, target=21.0)
    await hass.async_block_till_done()
    freezer.tick(600)
    human(hass, preset="boost", current=19.0, target=22.0)
    await hass.async_block_till_done()
    assert room.last_external_change["origin"] == "human"
    # a person who acts through a script that carries both a user and a parent is still a person (user wins)
    assert room._change_origin(type("S", (), {"context": Context(user_id="ben", parent_id="run")})()) == "human"
