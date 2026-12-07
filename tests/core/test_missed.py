"""Tests for core.missed (D80): the warm-by block that ended while the house was paused."""

from datetime import UTC, datetime, timedelta

from custom_components.hearth.core.missed import MissedBlock, blocks_ended_between, update_missed
from custom_components.hearth.core.schedule import Schedule

MON = datetime(2026, 1, 12, tzinfo=UTC)
EVENING = [
    {"warm_by": "06:30", "preset": "comfort"},
    {"at": "09:00", "preset": "eco"},
    {"warm_by": "17:00", "preset": "comfort"},
    {"at": "20:45", "preset": "eco"},
]
SCHEDULE = Schedule.parse({d: EVENING for d in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")})


def at(hh: int, mm: int = 0, day: int = 0) -> datetime:
    return MON + timedelta(days=day, hours=hh, minutes=mm)


def look(previous, checked_to, now, paused):
    return update_missed(previous, SCHEDULE, UTC, checked_to=checked_to, now=now, paused=paused)


def test_a_warm_by_block_that_ends_while_paused_is_missed() -> None:
    missed = look(None, at(19, 0), at(21, 10), True)  # the 17:00 block ended at 20:45, nobody home
    assert missed == MissedBlock("comfort", at(17, 0), at(20, 45))
    assert missed.to_dict() == {"preset": "comfort", "started": at(17, 0).isoformat(), "ended": at(20, 45).isoformat()}
    assert MissedBlock.from_dict(missed.to_dict()) == missed


def test_a_block_that_ends_with_the_house_occupied_is_not() -> None:
    assert look(None, at(19, 0), at(21, 10), False) is None


def test_a_stretch_that_does_not_cross_an_end_records_nothing() -> None:
    assert look(None, at(18, 0), at(20, 0), True) is None  # the block is still running
    assert look(None, at(21, 0), at(22, 0), True) is None  # it ended before the stretch began


def test_only_warm_by_blocks_count() -> None:
    assert look(None, at(8, 0), at(10, 0), True) == MissedBlock("comfort", at(6, 30), at(9, 0))
    assert look(None, at(21, 0), at(23, 59), True) is None  # the eco block that began at 20:45 is not a warm-by block


def test_it_stays_until_the_next_warm_by_block_starts() -> None:
    missed = MissedBlock("comfort", at(17, 0), at(20, 45))
    assert look(missed, at(21, 10), at(23, 0), False) == missed
    assert look(missed, at(5, 0, 1), at(6, 29, 1), False) == missed
    assert look(missed, at(6, 29, 1), at(6, 31, 1), False) is None  # tomorrow's 06:30 block started: cleared


def test_a_later_missed_block_replaces_an_earlier_one() -> None:
    earlier = MissedBlock("comfort", at(6, 30), at(9, 0))
    assert look(earlier, at(12, 0), at(21, 0), True) == MissedBlock("comfort", at(17, 0), at(20, 45))  # 17:00 began after 09:00 too


def test_blocks_ended_between_lists_each_one_in_order() -> None:
    found = blocks_ended_between(SCHEDULE, UTC, at(8, 0), at(21, 0))
    assert [(m.started, m.ended) for m in found] == [(at(6, 30), at(9, 0)), (at(17, 0), at(20, 45))]
