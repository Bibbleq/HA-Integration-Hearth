"""Tier 1 numbers: the runtime tuning knobs per room."""

from __future__ import annotations

from dataclasses import dataclass

from homeassistant.components.number import NumberDeviceClass, NumberEntity, NumberEntityDescription, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfTemperature, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (
    DEFAULT_COLD_MORNING_THRESHOLD,
    DEFAULT_MAX_OFFSET,
    DEFAULT_MIN_INDOOR_FLOOR,
    DEFAULT_SKIP_THRESHOLD,
    DEFAULT_SLOPE,
    DOMAIN,
    NUMBER_COLD_MORNING,
    NUMBER_MAX_OFFSET,
    NUMBER_MIN_INDOOR_FLOOR,
    NUMBER_SKIP_THRESHOLD,
    NUMBER_SLOPE,
)
from .entity import HearthEntity, HouseSettingEntity
from .room import HearthRoom


@dataclass(frozen=True, kw_only=True)
class HearthNumberDescription(NumberEntityDescription):
    default: float


DESCRIPTIONS: tuple[HearthNumberDescription, ...] = (
    HearthNumberDescription(
        key=NUMBER_SLOPE,
        translation_key=NUMBER_SLOPE,
        default=DEFAULT_SLOPE,
        native_min_value=0.0,
        native_max_value=0.5,
        native_step=0.01,
        icon="mdi:chart-line",
        mode=NumberMode.BOX,
    ),
    HearthNumberDescription(
        key=NUMBER_SKIP_THRESHOLD,
        translation_key=NUMBER_SKIP_THRESHOLD,
        default=DEFAULT_SKIP_THRESHOLD,
        native_min_value=5.0,
        native_max_value=30.0,
        native_step=0.5,
        device_class=NumberDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        icon="mdi:weather-sunny-alert",
        mode=NumberMode.BOX,
    ),
    HearthNumberDescription(
        key=NUMBER_MAX_OFFSET,
        translation_key=NUMBER_MAX_OFFSET,
        default=DEFAULT_MAX_OFFSET,
        native_min_value=0.0,
        native_max_value=5.0,
        native_step=0.5,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        icon="mdi:arrow-expand-vertical",
        mode=NumberMode.BOX,
    ),
    HearthNumberDescription(
        key=NUMBER_MIN_INDOOR_FLOOR,
        translation_key=NUMBER_MIN_INDOOR_FLOOR,
        default=DEFAULT_MIN_INDOOR_FLOOR,
        native_min_value=5.0,
        native_max_value=25.0,
        native_step=0.5,
        device_class=NumberDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        icon="mdi:thermometer-low",
        mode=NumberMode.BOX,
    ),
    HearthNumberDescription(
        key=NUMBER_COLD_MORNING,
        translation_key=NUMBER_COLD_MORNING,
        default=DEFAULT_COLD_MORNING_THRESHOLD,
        native_min_value=-15.0,
        native_max_value=15.0,
        native_step=0.5,
        device_class=NumberDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        icon="mdi:snowflake-thermometer",
        mode=NumberMode.BOX,
    ),
)


@dataclass(frozen=True, kw_only=True)
class HouseNumberDescription(NumberEntityDescription):
    description: str


# D90: the house values (HOUSE_NUMBERS) on the Hearth device. Ranges match the room options where there is one (D85).
HOUSE_DESCRIPTIONS: tuple[HouseNumberDescription, ...] = (
    HouseNumberDescription(
        key="max_preheat_min",
        native_min_value=15,
        native_max_value=480,
        native_step=5,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        icon="mdi:timer-sand",
        mode=NumberMode.BOX,
        description="The longest a preheat may start before a warm-by block. A warm-up that would need longer starts at "
        "this limit and is shown as capped. A room with its own Longest preheat uses that instead.",
    ),
    HouseNumberDescription(
        key="rate_max",
        native_min_value=0.5,
        native_max_value=15.0,
        native_step=0.1,
        native_unit_of_measurement="°C/h",
        icon="mdi:speedometer",
        mode=NumberMode.BOX,
        description="The fastest warming rate preheat believes. A room measured warming faster is planned at this rate, "
        "so it starts early. A room with its own Fastest warming rate uses that instead.",
    ),
    HouseNumberDescription(
        key="standdown_timeout_min",
        native_min_value=15,
        native_max_value=720,
        native_step=15,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        icon="mdi:hand-back-left",
        mode=NumberMode.BOX,
        description="How long Hearth leaves a room alone after a change it did not make, unless the next schedule block "
        "comes first. A stand-down already running keeps the end it was given.",
    ),
    HouseNumberDescription(
        key="trm_today_weight",
        native_min_value=0.0,
        native_max_value=1.0,
        native_step=0.05,
        icon="mdi:scale-balance",
        mode=NumberMode.BOX,
        description="The most today's outdoor temperature so far counts towards the comfort offset, against the running "
        "mean (reached after 12 hours of readings). 0 turns it off.",
    ),
    HouseNumberDescription(
        key="setback_max_raise",
        native_min_value=0.5,
        native_max_value=6.0,
        native_step=0.5,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        icon="mdi:thermometer-chevron-up",
        mode=NumberMode.BOX,
        description="The most the overnight setback may raise a room's eco temperature above its usual value. The raise "
        "itself is sized from the room's warming rate; this is only the limit. Rooms that need no raise get none.",
    ),
    HouseNumberDescription(
        key="arrival_max_preheat_min",
        native_min_value=30,
        native_max_value=720,
        native_step=15,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        icon="mdi:home-clock",
        mode=NumberMode.BOX,
        description="The longest warm-up for an expected arrival, or for a hold with a warm-by time. Used instead of "
        "Longest preheat when it is the longer of the two: a house that has been empty is colder than a room coming off "
        "its night temperature. A block that follows the arrival keeps the ordinary limit.",
    ),
)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    room: HearthRoom = hass.data[DOMAIN]["rooms"][entry.entry_id]
    entities: list[NumberEntity] = [HearthNumber(room, description) for description in DESCRIPTIONS]
    if hass.data[DOMAIN]["global"].owner_entry_id == entry.entry_id:
        entities.extend(HouseNumber(hass, description) for description in HOUSE_DESCRIPTIONS)
    async_add_entities(entities)


class HearthNumber(HearthEntity, NumberEntity):
    """A Tier 1 knob, persisted in the room store."""

    _attr_entity_category = EntityCategory.CONFIG
    entity_description: HearthNumberDescription

    def __init__(self, room: HearthRoom, description: HearthNumberDescription) -> None:
        super().__init__(room, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> float:
        return self.room.number(self._key)

    async def async_set_native_value(self, value: float) -> None:
        await self.room.async_set_setting(self._key, float(value))
        self._publish_if_changed()


class HouseNumber(HouseSettingEntity, NumberEntity):
    """A house value (D90), e.g. number.hearth_longest_preheat."""

    entity_description: HouseNumberDescription

    def __init__(self, hass: HomeAssistant, description: HouseNumberDescription) -> None:
        super().__init__(hass, description.key)
        self.entity_description = description
        self._description = description.description

    @property
    def native_value(self) -> float:
        return float(self.house_value)

    async def async_set_native_value(self, value: float) -> None:
        await self._async_set(value)
