"""Config and options flow for Hearth (Tier 2 settings)."""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    OptionsFlow,
    SubentryFlowResult,
)
from homeassistant.core import callback
from homeassistant.helpers import selector

from .const import (
    AFFECTABLE_PRESETS,
    CONF_AFFECTED_PRESETS,
    CONF_ARRIVAL_HOLD_MIN,
    CONF_ARRIVAL_TURN_ON,
    CONF_ARRIVAL_WINDOW_ENDS,
    CONF_BAND_MAX,
    CONF_BAND_MIN,
    CONF_BASE_TEMP,
    CONF_BEDTIME_DECISION_TIME,
    CONF_BOOST_BASE_TEMP,
    CONF_MAX_PREHEAT,
    CONF_RATE_MAX,
    CONF_OUTDOOR_SENSOR,
    CONF_PROFILE_LEARNING,
    CONF_PROFILE_NAME,
    CONF_PROFILE_NIGHT_TEMP,
    CONF_PROFILE_SCHEDULES,
    CONF_PROFILE_SKIP,
    CONF_ROOM_NAME,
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
    SCHEDULE_PRESETS,
    SCHEDULE_SOURCES,
    SUBENTRY_PROFILE,
    TIER2_DEFAULTS,
)
from .core.profile import NAME_OK, validate_name
from .core.schedule_source import normalise_schedule_source


def _time_default(value: str) -> str:
    return f"{value}:00" if value.count(":") == 1 else value


def _time_store(value: str) -> str:
    parts = str(value).split(":")
    return f"{int(parts[0]):02d}:{int(parts[1]):02d}"


def _tier2_schema(current: dict[str, Any]) -> vol.Schema:
    def get(key):
        return current.get(key, TIER2_DEFAULTS.get(key))

    return vol.Schema(
        {
            vol.Optional(CONF_WEATHER, description={"suggested_value": current.get(CONF_WEATHER)}): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="weather")
            ),
            vol.Optional(CONF_OUTDOOR_SENSOR, description={"suggested_value": current.get(CONF_OUTDOOR_SENSOR)}): selector.EntitySelector(
                selector.EntitySelectorConfig(domain=["sensor", "input_number"])
            ),
            vol.Optional(CONF_WORKDAY, description={"suggested_value": current.get(CONF_WORKDAY)}): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="binary_sensor", integration="workday")
            ),
            vol.Required(CONF_SCHEDULE_SOURCE, default=normalise_schedule_source(get(CONF_SCHEDULE_SOURCE))): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=list(SCHEDULE_SOURCES),
                    translation_key="schedule_source",
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Optional(
                CONF_SCHEDULER_ENTITIES, description={"suggested_value": current.get(CONF_SCHEDULER_ENTITIES)}
            ): selector.EntitySelector(selector.EntitySelectorConfig(domain="switch", integration="scheduler", multiple=True)),
            vol.Required(CONF_WARM_BY_PRESETS, default=list(get(CONF_WARM_BY_PRESETS))): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=list(SCHEDULE_PRESETS),
                    multiple=True,
                    translation_key="warm_by_presets",
                    mode=selector.SelectSelectorMode.LIST,
                )
            ),
            vol.Required(CONF_SKIPPABLE_FIRST_MORNING, default=bool(get(CONF_SKIPPABLE_FIRST_MORNING))): selector.BooleanSelector(),
            vol.Required(CONF_ARRIVAL_HOLD_MIN, default=get(CONF_ARRIVAL_HOLD_MIN)): selector.NumberSelector(
                selector.NumberSelectorConfig(min=0, max=480, step=5, unit_of_measurement="min", mode=selector.NumberSelectorMode.BOX)
            ),
            vol.Required(CONF_ARRIVAL_TURN_ON, default=bool(get(CONF_ARRIVAL_TURN_ON))): selector.BooleanSelector(),
            vol.Required(CONF_ARRIVAL_WINDOW_ENDS, default=bool(get(CONF_ARRIVAL_WINDOW_ENDS))): selector.BooleanSelector(),
            vol.Required(CONF_BASE_TEMP, default=get(CONF_BASE_TEMP)): selector.NumberSelector(
                selector.NumberSelectorConfig(min=10, max=30, step=0.5, unit_of_measurement="°C", mode=selector.NumberSelectorMode.BOX)
            ),
            vol.Required(CONF_BAND_MIN, default=get(CONF_BAND_MIN)): selector.NumberSelector(
                selector.NumberSelectorConfig(min=5, max=30, step=0.5, unit_of_measurement="°C", mode=selector.NumberSelectorMode.BOX)
            ),
            vol.Required(CONF_BAND_MAX, default=get(CONF_BAND_MAX)): selector.NumberSelector(
                selector.NumberSelectorConfig(min=5, max=30, step=0.5, unit_of_measurement="°C", mode=selector.NumberSelectorMode.BOX)
            ),
            vol.Required(CONF_AFFECTED_PRESETS, default=list(get(CONF_AFFECTED_PRESETS))): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=list(AFFECTABLE_PRESETS),
                    multiple=True,
                    translation_key="affected_presets",
                    mode=selector.SelectSelectorMode.LIST,
                )
            ),
            vol.Required(CONF_BOOST_BASE_TEMP, default=get(CONF_BOOST_BASE_TEMP)): selector.NumberSelector(
                selector.NumberSelectorConfig(min=10, max=30, step=0.5, unit_of_measurement="°C", mode=selector.NumberSelectorMode.BOX)
            ),
            vol.Required(CONF_SOLAR_GAIN, default=bool(get(CONF_SOLAR_GAIN))): selector.BooleanSelector(),
            vol.Required(CONF_SKIP_DECISION_TIME, default=_time_default(get(CONF_SKIP_DECISION_TIME))): selector.TimeSelector(),
            vol.Required(CONF_SKIP_END_TIME, default=_time_default(get(CONF_SKIP_END_TIME))): selector.TimeSelector(),
            vol.Required(CONF_BEDTIME_DECISION_TIME, default=_time_default(get(CONF_BEDTIME_DECISION_TIME))): selector.TimeSelector(),
            # D85: blank means the house value
            vol.Optional(CONF_MAX_PREHEAT, description={"suggested_value": current.get(CONF_MAX_PREHEAT)}): selector.NumberSelector(
                selector.NumberSelectorConfig(min=15, max=480, step=5, unit_of_measurement="min", mode=selector.NumberSelectorMode.BOX)
            ),
            vol.Optional(CONF_RATE_MAX, description={"suggested_value": current.get(CONF_RATE_MAX)}): selector.NumberSelector(
                selector.NumberSelectorConfig(min=0.5, max=15, step=0.1, unit_of_measurement="°C/h", mode=selector.NumberSelectorMode.BOX)
            ),
        }
    )


def _validate(user_input: dict[str, Any]) -> dict[str, str]:
    errors: dict[str, str] = {}
    lo, hi, base = user_input.get(CONF_BAND_MIN), user_input.get(CONF_BAND_MAX), user_input.get(CONF_BASE_TEMP)
    if lo is not None and hi is not None and lo > hi:
        errors[CONF_BAND_MAX] = "band_inverted"
    elif base is not None and lo is not None and hi is not None and not (lo <= base <= hi):
        errors[CONF_BASE_TEMP] = "base_outside_band"
    if not user_input.get(CONF_AFFECTED_PRESETS):
        errors[CONF_AFFECTED_PRESETS] = "no_presets"
    return errors


def _normalise(user_input: dict[str, Any]) -> dict[str, Any]:
    out = dict(user_input)
    for key in (CONF_SKIP_DECISION_TIME, CONF_SKIP_END_TIME, CONF_BEDTIME_DECISION_TIME):
        if key in out:
            out[key] = _time_store(out[key])
    for key in (CONF_WEATHER, CONF_OUTDOOR_SENSOR, CONF_WORKDAY, CONF_SCHEDULER_ENTITIES, CONF_MAX_PREHEAT, CONF_RATE_MAX):
        if key in out and out[key] in (None, "", []):
            out.pop(key)
    return out


class HearthConfigFlow(ConfigFlow, domain=DOMAIN):
    """Two steps: pick the VTherm, then the Tier 2 settings."""

    VERSION = 1

    def __init__(self) -> None:
        self._data: dict[str, Any] = {}

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            await self.async_set_unique_id(user_input[CONF_VTHERM])
            self._abort_if_unique_id_configured()
            self._data = {CONF_VTHERM: user_input[CONF_VTHERM]}
            if name := user_input.get(CONF_ROOM_NAME):
                self._data[CONF_ROOM_NAME] = name
            return await self.async_step_settings()
        schema = vol.Schema(
            {
                vol.Required(CONF_VTHERM): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="climate", integration="versatile_thermostat")
                ),
                vol.Optional(CONF_ROOM_NAME): selector.TextSelector(),
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    async def async_step_settings(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = _validate(user_input)
            if not errors:
                options = _normalise(user_input)
                state = self.hass.states.get(self._data[CONF_VTHERM])
                title = self._data.get(CONF_ROOM_NAME) or (state.name if state else self._data[CONF_VTHERM])
                return self.async_create_entry(title=f"Hearth {title}", data=self._data, options=options)
        return self.async_show_form(step_id="settings", data_schema=_tier2_schema(user_input or {}), errors=errors)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> HearthOptionsFlow:
        return HearthOptionsFlow()

    @classmethod
    @callback
    def async_get_supported_subentry_types(cls, config_entry: ConfigEntry) -> dict[str, type[ConfigSubentryFlow]]:
        """D78: a room's profiles are subentries, added, edited and removed in the UI."""
        return {SUBENTRY_PROFILE: ProfileSubentryFlow}


class HearthOptionsFlow(OptionsFlow):
    """Edit Tier 2 settings. The schedule (phase 3) is kept as-is; it is edited via hearth.set_schedule."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = _validate(user_input)
            if not errors:
                options = {**self.config_entry.options, **_normalise(user_input)}
                for key in (CONF_WEATHER, CONF_OUTDOOR_SENSOR, CONF_WORKDAY, CONF_SCHEDULER_ENTITIES, CONF_MAX_PREHEAT, CONF_RATE_MAX):
                    if key not in user_input or user_input.get(key) in (None, "", []):
                        options.pop(key, None)
                return self.async_create_entry(title="", data=options)
        return self.async_show_form(step_id="init", data_schema=_tier2_schema(user_input or dict(self.config_entry.options)), errors=errors)


def _profile_schema(current: dict[str, Any]) -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(CONF_PROFILE_NAME, default=current.get(CONF_PROFILE_NAME, "")): selector.TextSelector(),
            vol.Required(CONF_PROFILE_SCHEDULES, default=list(current.get(CONF_PROFILE_SCHEDULES) or [])): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="switch", integration="scheduler", multiple=True)
            ),
            vol.Optional(CONF_PROFILE_NIGHT_TEMP, description={"suggested_value": current.get(CONF_PROFILE_NIGHT_TEMP)}): selector.NumberSelector(
                selector.NumberSelectorConfig(min=5, max=30, step=0.5, unit_of_measurement="°C", mode=selector.NumberSelectorMode.BOX)
            ),
            vol.Required(CONF_PROFILE_LEARNING, default=bool(current.get(CONF_PROFILE_LEARNING, False))): selector.BooleanSelector(),
            vol.Required(CONF_PROFILE_SKIP, default=bool(current.get(CONF_PROFILE_SKIP, False))): selector.BooleanSelector(),
        }
    )


class ProfileSubentryFlow(ConfigSubentryFlow):
    """Add or edit one room profile (D78). Removing it is the subentry's own delete in the UI."""

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        return await self._async_profile_step("user", user_input)

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        return await self._async_profile_step("reconfigure", user_input)

    async def _async_profile_step(self, step_id: str, user_input: dict[str, Any] | None) -> SubentryFlowResult:
        entry = self._get_entry()
        editing = self._get_reconfigure_subentry() if step_id == "reconfigure" else None
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = self._validate(entry, editing.subentry_id if editing else None, user_input)
            if not errors:
                data = {
                    CONF_PROFILE_NAME: user_input[CONF_PROFILE_NAME].strip(),
                    CONF_PROFILE_SCHEDULES: list(dict.fromkeys(user_input[CONF_PROFILE_SCHEDULES])),
                    CONF_PROFILE_LEARNING: bool(user_input.get(CONF_PROFILE_LEARNING, False)),
                    CONF_PROFILE_SKIP: bool(user_input.get(CONF_PROFILE_SKIP, False)),
                }
                if user_input.get(CONF_PROFILE_NIGHT_TEMP) is not None:
                    data[CONF_PROFILE_NIGHT_TEMP] = float(user_input[CONF_PROFILE_NIGHT_TEMP])
                if editing is not None:
                    return self.async_update_and_abort(entry, editing, title=data[CONF_PROFILE_NAME], data=data)
                return self.async_create_entry(title=data[CONF_PROFILE_NAME], data=data)
        current = user_input if user_input is not None else (dict(editing.data) if editing else {})
        return self.async_show_form(step_id=step_id, data_schema=_profile_schema(current), errors=errors)

    @staticmethod
    def _validate(entry: ConfigEntry, editing_id: str | None, user_input: dict[str, Any]) -> dict[str, str]:
        errors: dict[str, str] = {}
        others = [
            sub.title for sub in entry.subentries.values() if sub.subentry_type == SUBENTRY_PROFILE and sub.subentry_id != editing_id
        ]
        if (problem := validate_name(user_input.get(CONF_PROFILE_NAME, ""), others)) is not NAME_OK:
            errors[CONF_PROFILE_NAME] = problem
        if not user_input.get(CONF_PROFILE_SCHEDULES):
            errors[CONF_PROFILE_SCHEDULES] = "no_schedules"
        night = user_input.get(CONF_PROFILE_NIGHT_TEMP)
        band_max = entry.options.get(CONF_BAND_MAX, TIER2_DEFAULTS.get(CONF_BAND_MAX))
        if night is not None and band_max is not None and float(night) > float(band_max):
            errors[CONF_PROFILE_NIGHT_TEMP] = "night_above_band"
        return errors
