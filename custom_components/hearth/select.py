"""The room profile select (D78): `select.hearth_<room>_profile`, Normal plus each profile of the room."""

from __future__ import annotations

from typing import Any

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .entity import HearthEntity
from .room import HearthRoom


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    room: HearthRoom = hass.data[DOMAIN]["rooms"][entry.entry_id]
    async_add_entities([RoomProfileSelect(room)])


class RoomProfileSelect(HearthEntity, SelectEntity):
    """The one control for profiles: an automation sets it and the dashboard shows it. The choice is kept in the room's store.

    Hearth runs no timers for it: a profile is on from the moment this changes until it changes back.
    """

    _attr_icon = "mdi:account-switch"

    def __init__(self, room: HearthRoom) -> None:
        super().__init__(room, "profile")

    @property
    def options(self) -> list[str]:
        return self.room.profile_options

    @property
    def current_option(self) -> str:
        return self.room.profile_option

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        profile = self.room.active_profile
        return {
            "in_force": profile is not None,
            "schedules": list(profile.schedules) if profile else self.room.source_ids,
            "night_temperature": profile.night_temp if profile else None,
            "learn_from_manual_changes": profile.learning if profile else None,
            "forecast_skip": profile.forecast_skip if profile else None,
        }

    async def async_select_option(self, option: str) -> None:
        await self.room.async_select_profile(option)
        self.async_write_ha_state()
