"""Tests for core.hold (D79): the window of a hold, its start, and which schedule blocks it stands in for."""

from datetime import UTC, datetime, timedelta

import pytest

from custom_components.hearth.core.hold import HoldWindow, block_after_hold, blocks_skipped, change_ends_hold, hold_start, resolve_hold
from custom_components.hearth.core.schedule import Schedule

MON = datetime(2026, 1, 12, tzinfo=UTC)
WEEKDAY = [
    {"warm_by": "06:30", "preset": "comfort"},
    {"at": "09:00", "preset": "eco"},
    {"warm_by": "17:00", "preset": "comfort"},
    {"at": "22:30", "preset": "eco"},
]
SCHEDULE = Schedule.parse({d: WEEKDAY for d in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")})


def at(hh: int, mm: int = 0) -> datetime:
    return MON + timedelta(hours=hh, minutes=mm)


def test_until_or_minutes_one_of_them_is_required() -> None:
    now = at(20, 0)
    assert resolve_hold(now, until=at(22, 15)) == HoldWindow(until=at(22, 15), warm_by=None)
    assert resolve_hold(now, minutes=60).until == at(21, 0)
    with pytest.raises(ValueError):
        resolve_hold(now)
    with pytest.raises(ValueError):
        resolve_hold(now, until=at(22, 0), minutes=30)


def test_minutes_count_from_the_warm_by_time_when_there_is_one() -> None:
    now = at(17, 0)
    window = resolve_hold(now, minutes=60, warm_by=at(21, 10))
    assert window.warm_by == at(21, 10) and window.until == at(22, 10)
    assert resolve_hold(now, minutes=60).until == at(18, 0)  # no warm-by: from now


def test_a_hold_may_not_end_before_it_starts() -> None:
    now = at(20, 0)
    with pytest.raises(ValueError):
        resolve_hold(now, until=at(19, 0))
    with pytest.raises(ValueError):
        resolve_hold(now, until=at(21, 0), warm_by=at(22, 0))
    with pytest.raises(ValueError):
        resolve_hold(now, minutes=0)


def test_start_is_the_warm_by_time_less_the_rooms_own_lead() -> None:
    now = at(17, 0)
    window = resolve_hold(now, minutes=60, warm_by=at(21, 10))
    assert hold_start(window, 120.0, now) == at(19, 10)  # Jessica's room, a slow one
    assert hold_start(window, 70.0, now) == at(20, 0)  # Daniel's, a fast one
    assert hold_start(window, 0.0, now) == at(21, 10)
    assert hold_start(window, 600.0, now) == now  # a lead that reaches back past now: start now
    assert hold_start(resolve_hold(now, minutes=30), 90.0, now) == now  # no warm-by: start now


def test_blocks_that_begin_inside_the_hold_are_the_ones_it_skips() -> None:
    inside = blocks_skipped(SCHEDULE, UTC, at(16, 0), at(23, 0))
    assert [(b.preset, b.start) for b in inside] == [("comfort", at(17, 0)), ("eco", at(22, 30))]
    assert blocks_skipped(SCHEDULE, UTC, at(10, 0), at(12, 0)) == []


def test_at_the_end_the_room_applies_whatever_block_is_current_then() -> None:
    assert block_after_hold(SCHEDULE, UTC, at(23, 0)).preset == "eco"  # the 22:30 block, not the one the hold began in
    assert block_after_hold(SCHEDULE, UTC, at(18, 0)).preset == "comfort"


# ---------------------------------------------------------------- what a change nobody asked Hearth for does to a hold (owner ruling 2026-12-07)


@pytest.mark.parametrize("dormant", [False, True])
@pytest.mark.parametrize("started", [False, True])
def test_a_persons_change_always_ends_a_hold(started: bool, dormant: bool) -> None:
    assert change_ends_hold(started, human=True, dormant=dormant) is True


@pytest.mark.parametrize("dormant", [False, True])
def test_an_automations_change_never_ends_a_hold_that_is_waiting(dormant: bool) -> None:
    assert change_ends_hold(False, human=False, dormant=dormant) is False


def test_an_automations_change_ends_a_started_hold_only_outside_a_pause() -> None:
    assert change_ends_hold(True, human=False, dormant=False) is True
    assert change_ends_hold(True, human=False, dormant=True) is False
