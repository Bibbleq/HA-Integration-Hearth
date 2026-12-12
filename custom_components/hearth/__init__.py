"""Hearth: adaptive comfort and forecast-aware heating control for Versatile Thermostat."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED, EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.helpers.storage import Store
from homeassistant.helpers.typing import ConfigType
from homeassistant.util import dt as dt_util

from .const import (
    CONF_WEATHER,
    DEFAULTS,
    DOMAIN,
    EVENT_ARRIVAL_EXPIRED,
    HOUSE_SETTINGS,
    SIGNAL_GLOBAL_UPDATE,
    STORAGE_KEY_GLOBAL,
    STORAGE_VERSION,
)
from .core.arrival import ArrivalRequest
from .forecast import ForecastManager
from .mech_source import async_remove_source_entry
from .room import HearthRoom, async_restore_night_on_removal
from .services import async_setup_services, async_unload_services

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.SWITCH, Platform.NUMBER, Platform.SENSOR, Platform.BINARY_SENSOR, Platform.SELECT]

CONFIG_SCHEMA = vol.Schema(
    {
        DOMAIN: vol.Schema(
            {
                vol.Optional("advanced", default={}): vol.Schema({cv.string: vol.Any(cv.string, vol.Coerce(float), bool, int)}),
            }
        )
    },
    extra=vol.ALLOW_EXTRA,
)


class GlobalState:
    """The global kill switch and pause switch, persisted independently of any room."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._store = Store(hass, STORAGE_VERSION, STORAGE_KEY_GLOBAL)
        self.active = True
        self.paused = False
        self.owner_entry_id: str | None = None
        self.settings: dict[str, Any] = {}  # D90: house values set on the Hearth device, by key
        self.arrival: ArrivalRequest | None = None  # D70: somebody is expected; saved only while there is one
        self._arrival_timer: CALLBACK_TYPE | None = None
        self._arrival_timer_at: datetime | None = None
        self._arrival_events = 0  # rooms that have announced the end of this arrival (D71)

    async def async_load(self) -> None:
        data = await self._store.async_load() or {}
        self.active = bool(data.get("active", True))
        self.paused = bool(data.get("paused", False))  # a 0.6.x store has no "paused": off
        self.arrival = ArrivalRequest.from_dict(data.get("arrival"))
        stored = data.get("settings") or {}
        self.settings = {key: stored[key] for key in HOUSE_SETTINGS if key in stored}

    async def _async_changed(self, reason: str) -> None:
        saved: dict[str, Any] = {"active": self.active, "paused": self.paused}
        if self.settings:
            saved["settings"] = dict(self.settings)
        if self.arrival is not None:
            saved["arrival"] = self.arrival.to_dict()
        await self._store.async_save(saved)
        async_dispatcher_send(self.hass, SIGNAL_GLOBAL_UPDATE)
        for room in list(self.hass.data[DOMAIN]["rooms"].values()):
            await room.async_evaluate(reason)

    async def async_set_active(self, active: bool) -> None:
        self.active = active
        await self._async_changed("global_switch")

    async def async_set_house_setting(self, key: str, value: Any) -> None:
        """D90: a house value set on the Hearth device. Every room reads it from the next evaluation; a stand-down or
        preheat already running keeps what it was started with."""
        value = _coerce(key, value)
        self.settings[key] = value
        self.hass.data[DOMAIN]["defaults"][key] = value
        await self._async_changed("house_setting")

    async def async_set_paused(self, paused: bool) -> None:
        """D45: every room goes dormant (or comes back) without handing any Scheduler source back."""
        if paused == self.paused:
            return
        self.paused = paused
        if not paused:
            self._clear_arrival()  # D71: the house is home. Rooms already started for it keep going (the D46 amendment)
        await self._async_changed("pause_switch")

    # ------------------------------------------------------------- expected arrival (D70 to D73)

    def arrival_expires(self) -> datetime | None:
        """When the last room that took part lets go if nobody has come."""
        arrival = self.arrival
        if arrival is None:
            return None
        rooms = [r for r in self.hass.data[DOMAIN]["rooms"].values() if r.arrival_targeted(arrival)]
        if not rooms:
            return arrival.expires_for(60.0 if arrival.hold_minutes is None else arrival.hold_minutes)
        return max(arrival.expires_for(r._arrival_hold_min()) for r in rooms)

    def ensure_arrival_timer(self) -> None:
        """One timer for the whole arrival, a second after its last room is due to let go."""
        expires = self.arrival_expires()
        if expires is None:
            self._cancel_arrival_timer()
            return
        at = expires + timedelta(seconds=1)
        if self._arrival_timer_at == at:
            return
        self._cancel_arrival_timer()
        self._arrival_timer_at = at
        self._arrival_timer = async_track_point_in_utc_time(self.hass, self._on_arrival_timer, dt_util.as_utc(at))

    def _cancel_arrival_timer(self) -> None:
        if self._arrival_timer is not None:
            self._arrival_timer()
            self._arrival_timer = None
        self._arrival_timer_at = None

    async def async_shutdown(self) -> None:
        self._cancel_arrival_timer()

    @callback
    def _on_arrival_timer(self, _now) -> None:
        self._arrival_timer = None
        self._arrival_timer_at = None
        self.hass.async_create_task(self._async_arrival_due())

    async def _async_arrival_due(self) -> None:
        arrival = self.arrival
        if arrival is None:
            return
        for room in list(self.hass.data[DOMAIN]["rooms"].values()):
            await room.async_evaluate("arrival_expiry")  # each started room puts itself back and says so
        expires = self.arrival_expires()
        if self.arrival is arrival and expires is not None and dt_util.utcnow() >= expires:
            self._announce_when_nobody_started("expired")
            self._clear_arrival()
            await self._async_changed("arrival_expired")

    def note_arrival_event(self) -> None:
        self._arrival_events += 1

    def _announce_when_nobody_started(self, reason: str) -> None:
        """Home Assistant's own away rules listen for `hearth_arrival_expired`, whether or not a Hearth room had started."""
        rooms = self.hass.data[DOMAIN]["rooms"].values()
        if self._arrival_events == 0 and self.paused and not any(r.arrival_latch is not None for r in rooms):  # a room waiting for its VTherm announces it
            self.hass.bus.async_fire(
                EVENT_ARRIVAL_EXPIRED,
                {"room": None, "entry_id": None, "vtherm": None, "source": "arrival", "reason": reason, "restored": False, "last": True},
            )

    def _clear_arrival(self) -> None:
        self.arrival = None
        self._arrival_events = 0
        self._cancel_arrival_timer()

    async def async_expect_arrival(self, request: ArrivalRequest) -> None:
        """A second call replaces the first. A started room stays started whatever the new ETA says; a room the new call no
        longer names lets go and is put back."""
        previous, self.arrival = self.arrival, request
        self.ensure_arrival_timer()
        for room in list(self.hass.data[DOMAIN]["rooms"].values()):
            if previous is not None and room.arrival_targeted(previous) and not room.arrival_targeted(request):
                await room.async_release_arrival("replaced")
        await self._async_changed("arrival")

    async def async_cancel_arrival(self) -> None:
        if self.arrival is None:
            return
        self.arrival = None
        self._cancel_arrival_timer()
        for room in list(self.hass.data[DOMAIN]["rooms"].values()):
            await room.async_release_arrival("cancelled")
        self._announce_when_nobody_started("cancelled")
        self._arrival_events = 0
        await self._async_changed("arrival_cancelled")


def _coerce(key: str, value: Any) -> Any:
    """`value` in the type of DEFAULTS[key]. Raises ValueError, TypeError or vol.Invalid if it cannot be."""
    default = DEFAULTS[key]
    if isinstance(default, bool):
        return value if isinstance(value, bool) else cv.boolean(value)
    if isinstance(default, int):
        return int(value)
    if isinstance(default, float):
        return float(value)
    return str(value)


def _merge_defaults(advanced: dict[str, Any]) -> dict[str, Any]:
    merged = dict(DEFAULTS)
    if "setback_reduction" in (advanced or {}):
        # D91: the old key is now the upper limit on a sized raise. Read it once, say so, and let the new key win if both are set.
        _LOGGER.warning("hearth.advanced: setback_reduction is deprecated; it is now read as setback_max_raise (D91). Rename it")
        advanced = {k: v for k, v in advanced.items() if k != "setback_reduction"} | (
            {} if "setback_max_raise" in advanced else {"setback_max_raise": advanced["setback_reduction"]}
        )
    for key, value in (advanced or {}).items():
        if key not in DEFAULTS:
            _LOGGER.warning("hearth.advanced: unknown key %r ignored", key)
            continue
        try:
            merged[key] = _coerce(key, value)
        except (ValueError, TypeError, vol.Invalid):
            _LOGGER.warning("hearth.advanced: invalid value %r for %s; keeping default %r", value, key, DEFAULTS[key])
    return merged


def _apply_house_settings(defaults: dict[str, Any], advanced: dict[str, Any], settings: dict[str, Any]) -> None:
    """D90: values set on the Hearth device win over `hearth: advanced:`. Say so once at startup, so a YAML edit that
    seems to do nothing is explained in the log."""
    for key, value in list(settings.items()):
        try:
            value = _coerce(key, value)
        except (ValueError, TypeError, vol.Invalid):
            _LOGGER.warning("Hearth: stored house value %r for %s is invalid; ignored", value, key)
            settings.pop(key)
            continue
        settings[key] = value
        if key in (advanced or {}) and defaults[key] != value:
            _LOGGER.info(
                "hearth.advanced: %s is %r in the YAML but %r is set on the Hearth device; the device value is used",
                key,
                defaults[key],
                value,
            )
        defaults[key] = value


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up shared state from YAML (Tier 3 overrides) and register services."""
    advanced = (config.get(DOMAIN) or {}).get("advanced", {})
    defaults = _merge_defaults(advanced)
    forecast = ForecastManager(hass, timedelta(minutes=float(defaults["forecast_refresh_interval_min"])))
    global_state = GlobalState(hass)
    await global_state.async_load()
    yaml_defaults = dict(defaults)
    _apply_house_settings(defaults, advanced, global_state.settings)

    def resolve_weather(configured: str | None) -> str | None:
        """Per-room weather entity, else any other room's, else the first weather entity."""
        if configured:
            return configured
        for room in hass.data[DOMAIN]["rooms"].values():
            if candidate := room.option(CONF_WEATHER):
                return candidate
        for state in hass.states.async_all("weather"):
            return state.entity_id
        return None

    hass.data[DOMAIN] = {
        "defaults": defaults,
        "yaml_defaults": yaml_defaults,  # D90: before the house values set on the device, for their attributes
        "forecast": forecast,
        "global": global_state,
        "rooms": {},
        "resolve_weather": resolve_weather,
    }
    await forecast.async_load()

    async def _on_started(_event) -> None:
        await forecast.async_refresh_all()
        forecast.async_start()

    if hass.is_running:
        hass.async_create_task(_on_started(None))
    else:
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, _on_started)

    @callback
    def _on_stop(_event) -> None:
        forecast.async_stop()

    hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _on_stop)

    async_setup_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up one room."""
    if DOMAIN not in hass.data:
        await async_setup(hass, {})
    async_setup_services(hass)  # idempotent; unloading the last room removes them, so a reload must put them back
    room = HearthRoom(hass, entry)
    hass.data[DOMAIN]["rooms"][entry.entry_id] = room
    global_state: GlobalState = hass.data[DOMAIN]["global"]
    if global_state.owner_entry_id is None:
        global_state.owner_entry_id = entry.entry_id
    await room.async_setup()
    global_state.ensure_arrival_timer()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    return True


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload one room."""
    ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if ok:
        room: HearthRoom | None = hass.data[DOMAIN]["rooms"].pop(entry.entry_id, None)
        if room is not None:
            # A disabled entry has `disabled_by` set before it is unloaded; a reload, an options or subentry change and a
            # Home Assistant stop do not. A removal is not visible here at all: it unloads like a reload, and
            # `async_remove_entry` below, which Home Assistant calls after the entry is deleted, does its part.
            await room.async_unload(restore_night=entry.disabled_by is not None)
        global_state: GlobalState = hass.data[DOMAIN]["global"]
        if global_state.owner_entry_id == entry.entry_id:
            global_state.owner_entry_id = None
        if not hass.data[DOMAIN]["rooms"]:
            async_unload_services(hass)
            hass.data[DOMAIN]["forecast"].async_stop()
            await global_state.async_shutdown()
    return ok


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Room deleted: put the profile's night temperature back and give the Scheduler schedules back to Scheduler."""
    await async_restore_night_on_removal(hass, entry)
    await async_remove_source_entry(hass, entry)


@callback
def get_room(hass: HomeAssistant, entry_id: str) -> HearthRoom:
    return hass.data[DOMAIN]["rooms"][entry_id]
