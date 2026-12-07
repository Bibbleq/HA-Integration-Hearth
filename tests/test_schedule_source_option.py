"""D75: the per-room `schedule_source` option (scheduler or explicit), its migration default and the options form."""

from __future__ import annotations

import pytest
from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ServiceValidationError
from homeassistant.setup import async_setup_component

from custom_components.hearth.const import (
    CONF_AFFECTED_PRESETS,
    CONF_ARRIVAL_HOLD_MIN,
    CONF_ARRIVAL_TURN_ON,
    CONF_ARRIVAL_WINDOW_ENDS,
    CONF_BAND_MAX,
    CONF_BAND_MIN,
    CONF_BASE_TEMP,
    CONF_BEDTIME_DECISION_TIME,
    CONF_BOOST_BASE_TEMP,
    CONF_OUTDOOR_SENSOR,
    CONF_SCHEDULE,
    CONF_SCHEDULE_SOURCE,
    CONF_SCHEDULER_ENTITIES,
    CONF_SKIP_DECISION_TIME,
    CONF_SKIP_END_TIME,
    CONF_SKIPPABLE_FIRST_MORNING,
    CONF_SOLAR_GAIN,
    CONF_VTHERM,
    CONF_WARM_BY_PRESETS,
    CONF_WEATHER,
    CONF_WORKDAY,
    DOMAIN,
    SCHEDULE_SOURCES,
)

from .conftest import VTHERM, WEATHER, make_entry, set_numbers, set_vtherm, setup_room
from .test_schedule import SCHEDULE
from .test_scheduler_source import (
    SOURCES,
    WEEKDAY_ATTRS,
    WEEKDAY_BLOCKS,
    WEEKDAY_ID,
    WEEKEND_ATTRS,
    WEEKEND_ID,
    FakeScheduler,
    blob,
)

NEXT_BLOCK = "sensor.hearth_living_room_next_block"


@pytest.fixture
async def env(hass: HomeAssistant, services) -> FakeScheduler:
    assert await async_setup_component(hass, "switch", {})
    scheduler = FakeScheduler(hass)
    scheduler.add(WEEKDAY_ID, WEEKDAY_ATTRS)
    scheduler.add(WEEKEND_ID, WEEKEND_ATTRS)
    set_vtherm(hass, preset="eco", current=18.0)
    set_numbers(hass)
    return scheduler


def form_values(**extra) -> dict:
    """Every field of the settings form, as the frontend would submit it."""
    return {
        CONF_WEATHER: WEATHER,
        CONF_OUTDOOR_SENSOR: "sensor.garden_temperature",
        CONF_WORKDAY: "binary_sensor.workday",
        CONF_SCHEDULER_ENTITIES: list(SOURCES),
        CONF_WARM_BY_PRESETS: ["comfort"],
        CONF_SKIPPABLE_FIRST_MORNING: False,
        CONF_BASE_TEMP: 21.0,
        CONF_BAND_MIN: 17.5,
        CONF_BAND_MAX: 22.5,
        CONF_AFFECTED_PRESETS: ["comfort", "boost"],
        CONF_BOOST_BASE_TEMP: 23.0,
        CONF_SOLAR_GAIN: True,
        CONF_SKIP_DECISION_TIME: "06:50:00",
        CONF_SKIP_END_TIME: "16:00:00",
        CONF_BEDTIME_DECISION_TIME: "21:45:00",
        CONF_ARRIVAL_HOLD_MIN: 45.0,
        CONF_ARRIVAL_TURN_ON: True,  # both new options are saved away from their defaults, so a form that dropped one would show
        CONF_ARRIVAL_WINDOW_ENDS: True,
        **extra,
    }


async def save_options(hass: HomeAssistant, entry, user_input: dict) -> None:
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], user_input)
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY, result


# ---------------------------------------------------------------- migration: no setting means scheduler


async def test_a_room_from_before_the_setting_reads_as_scheduler_and_behaves_as_before(hass: HomeAssistant, env) -> None:
    entry = make_entry(options={CONF_SCHEDULER_ENTITIES: list(SOURCES)})
    assert CONF_SCHEDULE_SOURCE not in entry.options
    room = await setup_room(hass, entry)
    assert room.configured_schedule_source == "scheduler" and room.schedule_source == "scheduler"
    assert room.source_ids == SOURCES and blob(room)["mon"] == WEEKDAY_BLOCKS
    assert hass.states.get(NEXT_BLOCK).attributes["schedule_source"] == "scheduler"


async def test_a_room_with_only_a_stored_blob_is_unchanged(hass: HomeAssistant, env) -> None:
    room = await setup_room(hass, make_entry(options={CONF_SCHEDULE: SCHEDULE}))
    assert room.configured_schedule_source == "scheduler"  # the default setting...
    assert room.schedule_source == "explicit" and room.source_ids == []  # ...with no Scheduler entities picked: as always


async def test_an_unknown_stored_value_reads_as_the_default(hass: HomeAssistant, env) -> None:
    room = await setup_room(hass, make_entry(options={CONF_SCHEDULER_ENTITIES: list(SOURCES), CONF_SCHEDULE_SOURCE: "chauffage_editor"}))
    assert room.configured_schedule_source == "scheduler" and room.schedule_source == "scheduler"


# ---------------------------------------------------------------- explicit


async def test_explicit_ignores_scheduler_entities_and_follows_the_blob(hass: HomeAssistant, env) -> None:
    entry = make_entry(options={CONF_SCHEDULER_ENTITIES: list(SOURCES), CONF_SCHEDULE_SOURCE: "explicit", CONF_SCHEDULE: SCHEDULE})
    room = await setup_room(hass, entry)
    await room.async_set_setting("schedule", True)
    assert room.schedule_source == "explicit" and room.source_ids == [] and not room.took_over
    assert env.calls == []  # nothing switched off
    assert hass.states.get(WEEKDAY_ID).state == "on"
    assert room.schedule_model.to_dict()["mon"][0] == {"warm_by": "06:30", "preset": "comfort", "skippable": True}
    attrs = hass.states.get(NEXT_BLOCK).attributes
    assert attrs["schedule_source"] == "explicit" and attrs["source_entities"] == []
    assert room.source_diagnostics()["configured_source"] == "explicit"


async def test_explicit_allows_set_schedule_even_with_entities_stored(hass: HomeAssistant, env) -> None:
    entry = make_entry(options={CONF_SCHEDULER_ENTITIES: list(SOURCES), CONF_SCHEDULE_SOURCE: "explicit"})
    await setup_room(hass, entry)
    await hass.services.async_call(
        DOMAIN, "set_schedule", {"vtherm_entity_id": VTHERM, "schedule": {"mon": [{"at": "07:00", "preset": "comfort"}]}}, blocking=True
    )
    await hass.async_block_till_done()
    assert entry.options[CONF_SCHEDULE] == {"mon": [{"at": "07:00", "preset": "comfort"}]}
    assert entry.options[CONF_SCHEDULER_ENTITIES] == SOURCES  # kept, so switching back is one click


async def test_scheduler_source_still_refuses_set_schedule(hass: HomeAssistant, env) -> None:
    await setup_room(hass, make_entry(options={CONF_SCHEDULER_ENTITIES: list(SOURCES), CONF_SCHEDULE_SOURCE: "scheduler"}))
    with pytest.raises(ServiceValidationError, match="explicit"):
        await hass.services.async_call(
            DOMAIN, "set_schedule", {"vtherm_entity_id": VTHERM, "schedule": {"mon": [{"at": "07:00", "preset": "comfort"}]}}, blocking=True
        )


async def test_moving_a_taken_over_room_to_explicit_hands_the_schedules_back(hass: HomeAssistant, env) -> None:
    entry = make_entry(options={CONF_SCHEDULER_ENTITIES: list(SOURCES), CONF_SCHEDULE: SCHEDULE})
    room = await setup_room(hass, entry)
    await room.async_set_setting("schedule", True)
    assert room.took_over and hass.states.get(WEEKDAY_ID).state == "off"
    env.clear()
    await save_options(hass, entry, form_values(**{CONF_SCHEDULE_SOURCE: "explicit"}))
    room = hass.data[DOMAIN]["rooms"][entry.entry_id]
    assert sorted(env.calls_for("turn_on")) == sorted(SOURCES)  # Scheduler has them back although the option no longer names them
    assert hass.states.get(WEEKDAY_ID).state == "on" and hass.states.get(WEEKEND_ID).state == "on"
    assert room.schedule_source == "explicit" and not room.took_over
    # ...and back to scheduler takes them over again
    env.clear()
    await save_options(hass, entry, form_values(**{CONF_SCHEDULE_SOURCE: "scheduler"}))
    room = hass.data[DOMAIN]["rooms"][entry.entry_id]
    assert room.schedule_source == "scheduler" and room.took_over
    assert sorted(env.calls_for("turn_off")) == sorted(SOURCES)


# ---------------------------------------------------------------- the form


async def test_the_form_offers_only_scheduler_and_explicit(hass: HomeAssistant, env) -> None:
    assert SCHEDULE_SOURCES == ("scheduler", "explicit")
    entry = make_entry()
    await setup_room(hass, entry)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    schema = {str(k): v for k, v in result["data_schema"].schema.items()}
    selector_config = schema[CONF_SCHEDULE_SOURCE].config
    assert selector_config["options"] == ["scheduler", "explicit"]
    assert selector_config["translation_key"] == "schedule_source"
    key = next(k for k in result["data_schema"].schema if str(k) == CONF_SCHEDULE_SOURCE)
    assert key.default() == "scheduler"


async def test_saving_options_preserves_every_existing_option(hass: HomeAssistant, env) -> None:
    existing = {
        **form_values(**{CONF_SCHEDULE_SOURCE: "explicit"}),
        CONF_SKIP_DECISION_TIME: "06:50",
        CONF_SKIP_END_TIME: "16:00",
        CONF_BEDTIME_DECISION_TIME: "21:45",
        CONF_SCHEDULE: SCHEDULE,  # not on the form: only hearth.set_schedule writes it
        "future_option_not_on_the_form": {"kept": True},
    }
    entry = make_entry(options=dict(existing))
    await setup_room(hass, entry)
    # Submit exactly what the form was pre-filled with
    await save_options(hass, entry, form_values(**{CONF_SCHEDULE_SOURCE: "explicit"}))
    assert dict(entry.options) == existing


async def test_saving_without_the_setting_keeps_the_current_one(hass: HomeAssistant, env) -> None:
    entry = make_entry(options={CONF_SCHEDULE_SOURCE: "explicit", CONF_SCHEDULE: SCHEDULE})
    await setup_room(hass, entry)
    await save_options(hass, entry, {CONF_WARM_BY_PRESETS: ["comfort"], CONF_BASE_TEMP: 20.5, CONF_BAND_MIN: 18.0, CONF_BAND_MAX: 22.0, CONF_AFFECTED_PRESETS: ["comfort"]})
    assert entry.options[CONF_SCHEDULE_SOURCE] == "explicit" and entry.options[CONF_SCHEDULE] == SCHEDULE


async def test_the_new_field_does_not_change_which_optional_fields_clearing_drops(hass: HomeAssistant, env) -> None:
    """Existing behaviour, unchanged: an optional entity field left out of the submission is cleared; nothing else is."""
    entry = make_entry(options={**form_values(), CONF_SCHEDULE: SCHEDULE, CONF_SCHEDULE_SOURCE: "scheduler"})
    await setup_room(hass, entry)
    submitted = form_values()
    for key in (CONF_WEATHER, CONF_OUTDOOR_SENSOR, CONF_WORKDAY, CONF_SCHEDULER_ENTITIES):
        submitted.pop(key)
    await save_options(hass, entry, submitted)
    for key in (CONF_WEATHER, CONF_OUTDOOR_SENSOR, CONF_WORKDAY, CONF_SCHEDULER_ENTITIES):
        assert key not in entry.options
    assert entry.options[CONF_SCHEDULE] == SCHEDULE and entry.options[CONF_SCHEDULE_SOURCE] == "scheduler"
    assert entry.options[CONF_BASE_TEMP] == 21.0 and entry.options[CONF_SOLAR_GAIN] is True


async def test_the_config_flow_stores_the_default_setting(hass: HomeAssistant, services) -> None:
    set_vtherm(hass)
    set_numbers(hass)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_VTHERM: VTHERM})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_BASE_TEMP: 20.5, CONF_BAND_MIN: 18.0, CONF_BAND_MAX: 22.0, CONF_AFFECTED_PRESETS: ["comfort"]}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["options"][CONF_SCHEDULE_SOURCE] == "scheduler"
    await hass.async_block_till_done()


async def test_removing_an_explicit_room_does_not_switch_stored_schedules_on(hass: HomeAssistant, env) -> None:
    entry = make_entry(options={CONF_SCHEDULER_ENTITIES: list(SOURCES), CONF_SCHEDULE_SOURCE: "explicit"})
    await setup_room(hass, entry)
    hass.states.async_set(WEEKDAY_ID, "off", WEEKDAY_ATTRS)  # somebody switched it off themselves
    env.clear()
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert env.calls == []


# ---------------------------------------------------------------- the stay-warm time (D70)


async def test_the_form_defaults_the_stay_warm_time_to_60(hass: HomeAssistant, env) -> None:
    entry = make_entry()
    await setup_room(hass, entry)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    key = next(k for k in result["data_schema"].schema if str(k) == CONF_ARRIVAL_HOLD_MIN)
    assert key.default() == 60


async def test_saving_without_the_stay_warm_time_keeps_the_current_one(hass: HomeAssistant, env) -> None:
    entry = make_entry(options={CONF_ARRIVAL_HOLD_MIN: 45.0, CONF_SCHEDULE: SCHEDULE})
    await setup_room(hass, entry)
    await save_options(hass, entry, {CONF_WARM_BY_PRESETS: ["comfort"], CONF_BASE_TEMP: 20.5, CONF_BAND_MIN: 18.0, CONF_BAND_MAX: 22.0, CONF_AFFECTED_PRESETS: ["comfort"]})
    assert entry.options[CONF_ARRIVAL_HOLD_MIN] == 45.0
    fresh = make_entry(options={CONF_SCHEDULE: SCHEDULE})
    assert fresh.options.get(CONF_ARRIVAL_HOLD_MIN) is None  # an untouched room reads the default (60) until it is saved


# ---------------------------------------------------------------- the two arrival options (owner rulings 2026-12-07)


async def test_the_form_defaults_both_arrival_options_to_off(hass: HomeAssistant, env) -> None:
    entry = make_entry()
    await setup_room(hass, entry)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    for conf in (CONF_ARRIVAL_TURN_ON, CONF_ARRIVAL_WINDOW_ENDS):
        key = next(k for k in result["data_schema"].schema if str(k) == conf)
        assert key.default() is False
        assert hass.data[DOMAIN]["rooms"][entry.entry_id].option(conf) is False  # an untouched room reads the same default


async def test_saving_without_the_arrival_options_keeps_the_current_ones(hass: HomeAssistant, env) -> None:
    entry = make_entry(options={CONF_ARRIVAL_TURN_ON: True, CONF_ARRIVAL_WINDOW_ENDS: True, CONF_SCHEDULE: SCHEDULE})
    await setup_room(hass, entry)
    await save_options(hass, entry, {CONF_WARM_BY_PRESETS: ["comfort"], CONF_BASE_TEMP: 20.5, CONF_BAND_MIN: 18.0, CONF_BAND_MAX: 22.0, CONF_AFFECTED_PRESETS: ["comfort"]})
    assert entry.options[CONF_ARRIVAL_TURN_ON] is True and entry.options[CONF_ARRIVAL_WINDOW_ENDS] is True


async def test_the_arrival_options_can_be_switched_on_and_off_from_the_form(hass: HomeAssistant, env) -> None:
    entry = make_entry(options={CONF_SCHEDULE: SCHEDULE})
    await setup_room(hass, entry)
    await save_options(hass, entry, form_values())  # both on
    assert entry.options[CONF_ARRIVAL_TURN_ON] is True and entry.options[CONF_ARRIVAL_WINDOW_ENDS] is True
    await save_options(hass, entry, form_values(**{CONF_ARRIVAL_TURN_ON: False, CONF_ARRIVAL_WINDOW_ENDS: False}))
    assert entry.options[CONF_ARRIVAL_TURN_ON] is False and entry.options[CONF_ARRIVAL_WINDOW_ENDS] is False
    room = hass.data[DOMAIN]["rooms"][entry.entry_id]
    assert room.option(CONF_ARRIVAL_TURN_ON) is False


async def test_the_strings_carry_both_arrival_options() -> None:
    import json
    import pathlib

    base = pathlib.Path(__file__).parent.parent / "custom_components" / "hearth"
    for name in ("strings.json", "translations/en.json"):
        init = json.loads((base / name).read_text(encoding="utf-8"))["options"]["step"]["init"]
        for key in (CONF_ARRIVAL_TURN_ON, CONF_ARRIVAL_WINDOW_ENDS):
            assert init["data"][key] and init["data_description"][key]
        assert init["data"][CONF_ARRIVAL_TURN_ON] == "Arrival turns the thermostat on if it is off"
        assert init["data"][CONF_ARRIVAL_WINDOW_ENDS] == "An open window ends an arrival warm-up"
