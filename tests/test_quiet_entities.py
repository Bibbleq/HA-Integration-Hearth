"""D83: Hearth entities publish only when what they would publish has changed.

A state write fires an event even when nothing changed, and during a flood each one is another event for Home Assistant to
queue. These tests count what actually reaches the state machine.
"""

from __future__ import annotations

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send

from custom_components.hearth.const import SIGNAL_GLOBAL_UPDATE, SIGNAL_ROOM_UPDATE
from custom_components.hearth.entity import publication

from .conftest import make_entry, seed_store, set_numbers, set_vtherm, setup_room
from .test_arrival import EXPECTED, expect
from .test_pause_and_origin import PAUSED, toggle

DORMANT = "binary_sensor.hearth_living_room_dormant"
TTC_MAX = "sensor.hearth_time_to_comfort_max"


class Writes:
    """Every state_changed and state_reported event for a Hearth entity, as (event type, entity id)."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.seen: list[tuple[str, str]] = []

        @callback
        def _on(event) -> None:
            entity_id = event.data.get("entity_id", "")
            if ".hearth_" in entity_id:
                self.seen.append((event.event_type, entity_id))

        hass.bus.async_listen("state_changed", _on)
        hass.bus.async_listen("state_reported", _on, event_filter=callback(lambda data: True))

    def take(self) -> list[tuple[str, str]]:
        seen, self.seen = self.seen, []
        return seen

    def entities(self) -> set[str]:
        return {entity_id for _event, entity_id in self.seen}


async def live_room(hass: HomeAssistant, hass_storage, services):
    seed_store(hass_storage, t_rm=10.0)
    set_vtherm(hass, preset="comfort", current=18.0)
    set_numbers(hass)
    return await setup_room(hass, make_entry())


# ---------------------------------------------------------------- the helper itself


class Stub:
    """What `publication` reads from an entity."""

    def __init__(self, **kwargs) -> None:
        self.available = True
        self.state = "20.5"
        self.icon = "mdi:thermometer"
        self.capability_attributes = None
        self.state_attributes = None
        self.extra_state_attributes = {"a": 1}
        self.__dict__.update(kwargs)


def test_the_same_state_and_attributes_publish_the_same() -> None:
    assert publication(Stub()) == publication(Stub())
    assert publication(Stub(extra_state_attributes={"a": 1, "b": [1.5, {"c": None}]})) == publication(
        Stub(extra_state_attributes={"b": [1.5, {"c": None}], "a": 1})
    )  # the order of the keys is not part of the state


def test_a_changed_state_icon_availability_or_attribute_publishes_differently() -> None:
    base = publication(Stub())
    assert publication(Stub(state="21.0")) != base
    assert publication(Stub(icon="mdi:fire")) != base
    assert publication(Stub(available=False)) != base
    assert publication(Stub(extra_state_attributes={"a": 2})) != base
    assert publication(Stub(extra_state_attributes={"a": 1, "extra": None})) != base
    assert publication(Stub(capability_attributes={"options": ["x"]})) != base


def test_what_python_calls_equal_but_home_assistant_writes_differently_is_a_change() -> None:
    """1, 1.0 and True compare equal in Python and are three different attribute values on the state machine."""
    assert publication(Stub(extra_state_attributes={"a": 1})) != publication(Stub(extra_state_attributes={"a": 1.0}))
    assert publication(Stub(extra_state_attributes={"a": 1})) != publication(Stub(extra_state_attributes={"a": True}))
    assert publication(Stub(extra_state_attributes={"a": [1]})) != publication(Stub(extra_state_attributes={"a": [True]}))
    assert publication(Stub(state=1)) != publication(Stub(state=1.0))


def test_a_value_that_cannot_be_compared_means_write() -> None:
    assert publication(Stub(extra_state_attributes={1: "a", "b": "c"})) is None  # keys that cannot be sorted
    assert publication(Stub(extra_state_attributes={"a": float("nan")})) is not None


# ---------------------------------------------------------------- a room's own entities


async def test_a_room_evaluation_that_changes_nothing_writes_no_hearth_entity(hass: HomeAssistant, hass_storage, services) -> None:
    room = await live_room(hass, hass_storage, services)
    writes = Writes(hass)
    await room.async_evaluate("again")
    await hass.async_block_till_done()
    assert writes.take() == []
    for _ in range(10):
        await room.async_evaluate("again")
    await hass.async_block_till_done()
    assert writes.take() == []  # not one write in ten evaluations, from this room's entities or the house-level ones
    assert services["set_preset"] == [] and services["set_value"] == []


async def test_a_no_change_evaluation_does_not_ask_for_another(hass: HomeAssistant, hass_storage, services, monkeypatch) -> None:
    """No path from an evaluation that changed nothing back into an evaluation."""
    room = await live_room(hass, hass_storage, services)
    runs: list[str] = []
    real = room._async_evaluate

    async def counting(reason, force_write):
        runs.append(reason)
        await real(reason, force_write)

    monkeypatch.setattr(room, "_async_evaluate", counting)
    await room.async_evaluate("probe")
    await hass.async_block_till_done()
    assert runs == ["probe"] and room._retry_unsub is None and not room._pending_evaluate


async def test_an_entity_writes_when_its_state_changes_and_when_only_an_attribute_does(hass: HomeAssistant, hass_storage, services) -> None:
    room = await live_room(hass, hass_storage, services)
    writes = Writes(hass)
    # the state of the dormant sensor flips: one state_changed for it
    set_vtherm(hass, preset="comfort", current=18.0, window="on")
    await hass.async_block_till_done()
    assert hass.states.get(DORMANT).state == "on"
    assert ("state_changed", DORMANT) in writes.take()
    # only an attribute changes (the VTherm's preset shown on it): still published
    set_vtherm(hass, preset="boost", current=18.0, window="on")
    await hass.async_block_till_done()
    assert hass.states.get(DORMANT).attributes["vtherm_preset"] == "boost"
    assert ("state_changed", DORMANT) in writes.take()
    # nothing changes: not published
    await room.async_evaluate("again")
    await hass.async_block_till_done()
    assert DORMANT not in writes.entities()


async def test_the_first_write_after_the_entity_is_added_is_recorded_so_the_next_update_can_be_skipped(
    hass: HomeAssistant, hass_storage, services
) -> None:
    room = await live_room(hass, hass_storage, services)
    for entity_id in (DORMANT, EXPECTED, TTC_MAX):
        assert hass.states.get(entity_id) is not None
    writes = Writes(hass)
    async_dispatcher_send(hass, SIGNAL_ROOM_UPDATE, room.entry_id)
    async_dispatcher_send(hass, SIGNAL_GLOBAL_UPDATE)
    await hass.async_block_till_done()
    assert writes.take() == []


async def test_another_rooms_update_does_not_reach_this_rooms_entities(hass: HomeAssistant, hass_storage, services, monkeypatch) -> None:
    room = await live_room(hass, hass_storage, services)
    from custom_components.hearth import entity as entity_mod

    asked: list[str] = []
    real = entity_mod.PublishOnChange._publish_if_changed

    def spy(self) -> None:
        if getattr(self, "room", None) is room:
            asked.append(self.entity_id)
        real(self)

    monkeypatch.setattr(entity_mod.PublishOnChange, "_publish_if_changed", spy)
    async_dispatcher_send(hass, SIGNAL_ROOM_UPDATE, "some-other-entry")
    await hass.async_block_till_done()
    assert asked == []  # the filter by entry id: none of this room's entities was even asked
    async_dispatcher_send(hass, SIGNAL_ROOM_UPDATE, room.entry_id)
    await hass.async_block_till_done()
    assert DORMANT in asked


# ---------------------------------------------------------------- the house-level entities


async def test_the_house_entities_do_not_write_on_an_unrelated_rooms_update(hass: HomeAssistant, hass_storage, services) -> None:
    room = await live_room(hass, hass_storage, services)
    writes = Writes(hass)
    for _ in range(5):
        async_dispatcher_send(hass, SIGNAL_ROOM_UPDATE, "some-other-entry")
    await hass.async_block_till_done()
    assert writes.take() == []
    # and before D83 they wrote on every update of any room, changed or not
    for _ in range(5):
        async_dispatcher_send(hass, SIGNAL_ROOM_UPDATE, room.entry_id)
    await hass.async_block_till_done()
    assert writes.take() == []


async def test_a_house_entity_writes_when_its_own_value_changes(hass: HomeAssistant, hass_storage, services) -> None:
    await live_room(hass, hass_storage, services)
    await toggle(hass, PAUSED, True)
    writes = Writes(hass)
    await expect(hass, eta_minutes=90)
    seen = writes.take()
    assert ("state_changed", EXPECTED) in seen
    assert hass.states.get(EXPECTED).state == "on"
    assert [e for e in seen if e[1] == EXPECTED] == [("state_changed", EXPECTED)]  # once, not once per room update


async def test_the_global_switches_write_on_a_global_update_only_if_changed(hass: HomeAssistant, hass_storage, services) -> None:
    await live_room(hass, hass_storage, services)
    writes = Writes(hass)
    for _ in range(3):
        async_dispatcher_send(hass, SIGNAL_GLOBAL_UPDATE)
    await hass.async_block_till_done()
    assert writes.take() == []
    await toggle(hass, PAUSED, True)
    assert ("state_changed", PAUSED) in writes.take()
