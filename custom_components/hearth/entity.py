"""Base entities for Hearth.

Every Hearth entity publishes only when what it would publish has changed (D83): `PublishOnChange` is the one place that
decides, and the room entities and the house-level ones all use it.
"""

from __future__ import annotations

import json

from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import Entity

from .const import DOMAIN, SIGNAL_GLOBAL_UPDATE, SIGNAL_ROOM_UPDATE
from .room import HearthRoom


def publication(entity: Entity) -> str | None:
    """Everything the entity would write to the state machine, as one string, or None if it cannot be worked out.

    JSON text rather than the values themselves: Home Assistant stores a `1` and a `1.0` (and a `True`) as different
    attribute values, and Python's `==` calls them equal, so comparing the values would skip a write that changes what
    is shown. Keys are sorted (their order is not part of the state), a datetime or other non-JSON value is compared by its
    text, and a value that cannot be written out at all means "unknown": the caller then writes, as it would have before.
    """
    try:
        return json.dumps(
            [
                entity.available,
                entity.state,
                entity.icon,
                entity.capability_attributes,
                entity.state_attributes,
                entity.extra_state_attributes,
            ],
            sort_keys=True,
            default=str,
        )
    except (TypeError, ValueError):
        return None


class PublishOnChange:
    """Mixin for an entity that is told "something changed" far more often than its own state does.

    A state write fires an event even when nothing changed (`state_reported`), and each of those is a message every
    listener in Home Assistant has to handle. `_publish_if_changed` is the call to make from an update signal: it writes
    only if the state, availability, icon or any attribute differs from what the entity last wrote. Every write, from
    whatever caller (Home Assistant's own first write, a switch or select handler), records what it wrote, so the
    comparison is always against what is on screen. Put it before the platform's entity class in the bases.
    """

    _last_published: str | None = None

    @callback
    def _publish_if_changed(self) -> None:
        current = publication(self)
        if current is not None and current == self._last_published:
            return
        self.async_write_ha_state()

    @callback
    def async_write_ha_state(self) -> None:
        current = publication(self)
        try:
            super().async_write_ha_state()  # type: ignore[misc]
        except Exception:
            # D84: a refused write (Home Assistant's event-loop guard in a startup flood) is not published. Forget what
            # was last written so the next update writes again instead of matching a value that never went out.
            self._last_published = None
            raise
        self._last_published = current


class HearthEntity(PublishOnChange, Entity):
    """An entity attached to one room's device."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, room: HearthRoom, key: str) -> None:
        self.room = room
        self._key = key
        self._attr_unique_id = f"{room.entry_id}_{key}"
        self._attr_translation_key = key
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, room.entry_id)},
            name=f"Hearth {room.room_name}",
            manufacturer="Hearth",
            model="Adaptive heating controller",
            configuration_url="https://github.com/Bibbleq/HA-Integration-Hearth",
        )

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(async_dispatcher_connect(self.hass, SIGNAL_ROOM_UPDATE, self._on_room_update))
        self.async_on_remove(async_dispatcher_connect(self.hass, SIGNAL_GLOBAL_UPDATE, self._on_global_update))

    @callback
    def _on_room_update(self, entry_id: str) -> None:
        if entry_id == self.room.entry_id:  # another room's update is none of this entity's business
            self._publish_if_changed()

    @callback
    def _on_global_update(self) -> None:
        self._publish_if_changed()
