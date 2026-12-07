"""Adapter over a Versatile Thermostat climate entity.

This is the only module that touches VTherm entities. Reads come from state
attributes; writes go through two channels (spec section 2): the per-preset `number`
entities and `climate.set_preset_mode`. Every preset temperature write passes
through `write_preset_temp`, which applies the hard clamp. An arrival or a hold
that starts a room also turns it on (`set_hvac_mode`) and, putting a room back
that was found on a manual temperature, sets that temperature (`set_temperature`).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from homeassistant.components.climate import (
    ATTR_HVAC_MODE,
    ATTR_PRESET_MODE,
    SERVICE_SET_HVAC_MODE,
    SERVICE_SET_PRESET_MODE,
    SERVICE_SET_TEMPERATURE,
    HVACAction,
    HVACMode,
)
from homeassistant.components.climate import (
    DOMAIN as CLIMATE_DOMAIN,
)
from homeassistant.components.number import ATTR_VALUE, SERVICE_SET_VALUE
from homeassistant.components.number import DOMAIN as NUMBER_DOMAIN
from homeassistant.const import ATTR_ENTITY_ID, ATTR_TEMPERATURE, STATE_NOT_HOME, STATE_OFF, STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import entity_registry as er
from homeassistant.util import slugify

from .const import (
    DORMANT_AWAY,
    DORMANT_CENTRAL_FROST,
    DORMANT_OFF,
    DORMANT_OVERPOWERING,
    DORMANT_SAFETY,
    DORMANT_UNAVAILABLE,
    DORMANT_WINDOW,
    PRESET_POWER,
    PRESET_SAFETY,
    VT_ATTR_CENTRAL_MODE,
    VT_ATTR_CURRENT_TEMP,
    VT_ATTR_EXT_TEMP,
    VT_ATTR_HVAC_ACTION,
    VT_ATTR_OVERPOWERING_STATE,
    VT_ATTR_PRESENCE_STATE,
    VT_ATTR_PRESET,
    VT_ATTR_READY,
    VT_ATTR_SAFETY_STATE,
    VT_ATTR_SLOPE,
    VT_ATTR_TARGET_TEMP,
    VT_ATTR_WINDOW_BYPASS,
    VT_ATTR_WINDOW_STATE,
    VT_CENTRAL_MODE_FROST,
    VT_POWER_MANAGER,
    VT_PRESENCE_MANAGER,
    VT_PRESET_NUMBER_SUFFIX,
    VT_SAFETY_MANAGER,
    VT_SPECIFIC_STATES,
    VT_WINDOW_MANAGER,
)
from .hearth_call import async_call_service

_LOGGER = logging.getLogger(__name__)


class ClampViolation(RuntimeError):
    """Raised when a write would land outside the allowed band. Never caught silently."""


def _float(value: Any) -> float | None:
    try:
        if value is None or value in (STATE_UNAVAILABLE, STATE_UNKNOWN, ""):
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _nested(attrs: dict, section: str, key: str) -> Any:
    """Read attrs[section][key], falling back to a root-level key for older VTherm layouts."""
    sec = attrs.get(section)
    if isinstance(sec, dict) and key in sec:
        return sec.get(key)
    return attrs.get(key)


@dataclass(frozen=True)
class VThermSnapshot:
    """A point-in-time read of everything Hearth needs from a VTherm."""

    available: bool
    hvac_mode: str | None
    hvac_action: str | None
    preset: str | None
    current_temp: float | None
    target_temp: float | None
    outdoor_temp: float | None
    slope: float | None
    window_open: bool
    safety_on: bool
    overpowering: bool
    away: bool
    central_mode: str | None = None
    ready: bool = True  # VTherm `is_ready`: False while it initialises after a reload or restart (D66)

    @property
    def heating(self) -> bool:
        return self.hvac_action == HVACAction.HEATING

    @property
    def dormant_reason(self) -> str | None:
        """Why Hearth must leave this room alone, or None when it is in scope (spec 2, 5)."""
        if not self.available or not self.ready:
            return DORMANT_UNAVAILABLE
        if self.hvac_mode == HVACMode.OFF or self.hvac_mode is None:
            return DORMANT_OFF
        if self.safety_on or self.preset == PRESET_SAFETY:
            return DORMANT_SAFETY
        if self.overpowering or self.preset == PRESET_POWER:
            return DORMANT_OVERPOWERING
        if self.window_open:
            return DORMANT_WINDOW
        if self.away:
            return DORMANT_AWAY
        if self.central_mode == VT_CENTRAL_MODE_FROST:
            # Holiday / "frost protect all" from VTherm's central configuration.
            # A frost preset on its own is not dormant: Hearth's schedule applies frost blocks,
            # and a hand-set frost is a manual change that stands until the next block.
            return DORMANT_CENTRAL_FROST
        return None


def snapshot_from_state(state: State | None) -> VThermSnapshot:
    """Build a snapshot from a climate state. Missing attributes read as 'not active'."""
    if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
        return VThermSnapshot(False, None, None, None, None, None, None, None, False, False, False, False)
    a = state.attributes
    preset = a.get(VT_ATTR_PRESET)
    window_state = _nested(a, VT_WINDOW_MANAGER, VT_ATTR_WINDOW_STATE)
    window_bypass = _nested(a, VT_WINDOW_MANAGER, VT_ATTR_WINDOW_BYPASS) is True  # D59: VTherm heats through a bypassed window
    safety_state = _nested(a, VT_SAFETY_MANAGER, VT_ATTR_SAFETY_STATE)
    overpowering_state = _nested(a, VT_POWER_MANAGER, VT_ATTR_OVERPOWERING_STATE)
    presence_state = _nested(a, VT_PRESENCE_MANAGER, VT_ATTR_PRESENCE_STATE)
    return VThermSnapshot(
        available=True,
        hvac_mode=state.state,
        hvac_action=a.get(VT_ATTR_HVAC_ACTION),
        preset=str(preset) if preset is not None else None,
        current_temp=_float(a.get(VT_ATTR_CURRENT_TEMP)),
        target_temp=_float(a.get(VT_ATTR_TARGET_TEMP)),
        outdoor_temp=_float(_nested(a, VT_SPECIFIC_STATES, VT_ATTR_EXT_TEMP)),
        slope=_float(_nested(a, VT_SPECIFIC_STATES, VT_ATTR_SLOPE)),
        window_open=window_state == STATE_ON and not window_bypass,
        safety_on=safety_state == STATE_ON,
        overpowering=overpowering_state == STATE_ON,
        away=presence_state in (STATE_OFF, STATE_NOT_HOME),
        central_mode=_nested(a, VT_SPECIFIC_STATES, VT_ATTR_CENTRAL_MODE),
        ready=a.get(VT_ATTR_READY) is not False,
    )


class VThermAdapter:
    """Reads from and writes to one VTherm."""

    def __init__(self, hass: HomeAssistant, climate_entity_id: str) -> None:
        self.hass = hass
        self.entity_id = climate_entity_id
        self._preset_numbers: dict[str, str] = {}

    # ---------------------------------------------------------------- reads

    def snapshot(self) -> VThermSnapshot:
        return snapshot_from_state(self.hass.states.get(self.entity_id))

    @property
    def friendly_name(self) -> str:
        state = self.hass.states.get(self.entity_id)
        if state and state.name:
            return state.name
        return self.entity_id.split(".", 1)[1].replace("_", " ").title()

    def preset_number_entity(self, preset: str) -> str | None:
        """Entity id of `number.<vtherm>_preset_<preset>_temp`, resolved via the registry."""
        if preset in self._preset_numbers:
            return self._preset_numbers[preset]
        entity_id = self._resolve_preset_number(preset)
        if entity_id:
            self._preset_numbers[preset] = entity_id
        return entity_id

    def _resolve_preset_number(self, preset: str) -> str | None:
        registry = er.async_get(self.hass)
        climate_entry = registry.async_get(self.entity_id)
        suffix = f"_preset_{preset}{VT_PRESET_NUMBER_SUFFIX}"
        if climate_entry is not None and climate_entry.config_entry_id:
            for entry in er.async_entries_for_config_entry(registry, climate_entry.config_entry_id):
                if entry.domain == NUMBER_DOMAIN and entry.unique_id and str(entry.unique_id).endswith(suffix):
                    return entry.entity_id
        # Fallback: VTherm names the number after the thermostat name.
        candidates = [f"{NUMBER_DOMAIN}.{self.entity_id.split('.', 1)[1]}{suffix}"]
        if climate_entry is not None and climate_entry.original_name:
            candidates.append(f"{NUMBER_DOMAIN}.{slugify(climate_entry.original_name)}{suffix}")
        state = self.hass.states.get(self.entity_id)
        if state is not None and state.name:
            candidates.append(f"{NUMBER_DOMAIN}.{slugify(state.name)}{suffix}")
        for candidate in candidates:
            if self.hass.states.get(candidate) is not None:
                return candidate
        return None

    def preset_temp(self, preset: str) -> float | None:
        entity_id = self.preset_number_entity(preset)
        if entity_id is None:
            return None
        return _float(self.hass.states.get(entity_id).state if self.hass.states.get(entity_id) else None)

    def has_preset_numbers(self, presets: list[str]) -> bool:
        return all(self.preset_number_entity(p) is not None for p in presets)

    # ---------------------------------------------------------------- writes

    async def write_preset_temp(self, preset: str, value: float, lo: float, hi: float) -> str:
        """Write a preset temperature. Refuses anything outside [lo, hi]. Returns the entity id."""
        if lo > hi:
            raise ClampViolation(f"{self.entity_id}: inverted band [{lo}, {hi}]")
        if not (lo <= value <= hi):
            raise ClampViolation(f"{self.entity_id}: refusing to write {value} to {preset} outside [{lo}, {hi}]")
        entity_id = self.preset_number_entity(preset)
        if entity_id is None:
            raise ClampViolation(f"{self.entity_id}: no preset number entity for {preset}")
        await async_call_service(
            self.hass,
            NUMBER_DOMAIN,
            SERVICE_SET_VALUE,
            {ATTR_ENTITY_ID: entity_id, ATTR_VALUE: value},
        )
        return entity_id

    async def set_preset(self, preset: str) -> None:
        await async_call_service(
            self.hass,
            CLIMATE_DOMAIN,
            SERVICE_SET_PRESET_MODE,
            {ATTR_ENTITY_ID: self.entity_id, ATTR_PRESET_MODE: preset},
        )

    async def set_temperature(self, temperature: float) -> None:
        """Put a manual setpoint back. Used only when an arrival or a hold ends and the room was found on a manual
        temperature (preset `none`): it is the person's own value, recorded before Hearth's first write, so it is not
        clamped to the band."""
        await async_call_service(
            self.hass,
            CLIMATE_DOMAIN,
            SERVICE_SET_TEMPERATURE,
            {ATTR_ENTITY_ID: self.entity_id, ATTR_TEMPERATURE: temperature},
        )

    async def set_hvac_mode(self, hvac_mode: str) -> None:
        """Turn the thermostat on or back off. Used only when an arrival or a hold starts a room that was off (D70)."""
        await async_call_service(
            self.hass,
            CLIMATE_DOMAIN,
            SERVICE_SET_HVAC_MODE,
            {ATTR_ENTITY_ID: self.entity_id, ATTR_HVAC_MODE: hvac_mode},
        )
