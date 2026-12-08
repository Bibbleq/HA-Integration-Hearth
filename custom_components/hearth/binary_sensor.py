"""binary_sensor.<room>_hearth_dormant."""

from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, SIGNAL_GLOBAL_UPDATE, SIGNAL_ROOM_UPDATE
from .entity import HearthEntity, PublishOnChange
from .room import HearthRoom


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    room: HearthRoom = hass.data[DOMAIN]["rooms"][entry.entry_id]
    entities: list[BinarySensorEntity] = [DormantBinarySensor(room)]
    if hass.data[DOMAIN]["global"].owner_entry_id == entry.entry_id:
        entities.append(ArrivalExpectedBinarySensor(hass))  # one per house, owned like the global switches
    async_add_entities(entities)


class DormantBinarySensor(HearthEntity, BinarySensorEntity):
    """On when Hearth is leaving the room alone, with the reason as an attribute."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:sleep"

    def __init__(self, room: HearthRoom) -> None:
        super().__init__(room, "dormant")

    @property
    def is_on(self) -> bool:
        return self.room.dormant

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        snap = self.room.snapshot
        return {
            "reason": self.room.dormant_reason,
            "vtherm": self.room.vtherm.entity_id,
            "vtherm_preset": snap.preset,
            "vtherm_hvac_mode": snap.hvac_mode,
            "window_open": snap.window_open,
            "safety": snap.safety_on,
            "overpowering": snap.overpowering,
            "away": snap.away,
            "global_active": self.room.global_active,
            "global_paused": self.room.global_paused,
            "observe_only": self.room.observing,
            "arrival_preheat": self.room.arrival_preheating,  # D73: a paused room being warmed for an arrival
        }


class ArrivalExpectedBinarySensor(PublishOnChange, BinarySensorEntity):
    """binary_sensor.hearth_arrival_expected (D73): on while somebody is expected, with what each room is doing about it."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "arrival_expected"
    _attr_unique_id = f"{DOMAIN}_global_arrival_expected"
    _attr_icon = "mdi:home-import-outline"

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, "global")},
            name="Hearth",
            manufacturer="Hearth",
            model="Global controls",
        )

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(async_dispatcher_connect(self.hass, SIGNAL_ROOM_UPDATE, self._on_update))
        self.async_on_remove(async_dispatcher_connect(self.hass, SIGNAL_GLOBAL_UPDATE, self._on_update))

    @callback
    def _on_update(self, *_args: Any) -> None:
        self._publish_if_changed()  # every room's update comes here; it writes only if what it shows has changed (D83)

    @property
    def is_on(self) -> bool:
        return self.hass.data[DOMAIN]["global"].arrival is not None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        state = self.hass.data[DOMAIN]["global"]
        arrival = state.arrival
        if arrival is None:
            return {"eta": None, "source": None, "expires": None, "rooms_started": [], "rooms_waiting": [], "rooms_skipped": []}
        started: list[str] = []
        waiting: list[dict[str, Any]] = []
        skipped: list[str] = []
        for room in self.hass.data[DOMAIN]["rooms"].values():
            if room.arrival_latch is not None:
                started.append(room.room_name)
            elif room.arrival_targeted(arrival) and room.arrival_plan is not None:
                waiting.append({"room": room.room_name, "start": room.arrival_plan.start.isoformat()})
            elif room.arrival_targeted(arrival) and room.arrival_skipped:
                skipped.append(room.room_name)  # its thermostat is off and the room's option does not let an arrival turn it on
        expires = state.arrival_expires()
        return {
            "eta": arrival.eta.isoformat(),
            "source": arrival.source,
            "expires": expires.isoformat() if expires else None,
            "rooms_started": sorted(started),
            "rooms_waiting": sorted(waiting, key=lambda w: w["start"]),
            "rooms_skipped": sorted(skipped),
        }
