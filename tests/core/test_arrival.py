"""Tests for core.arrival (D70, D71): what a paused room does for an expected arrival, and when."""

from datetime import UTC, datetime, timedelta

import pytest

from custom_components.hearth.core.arrival import (
    ACT_HOLD,
    ACT_NONE,
    ACT_START,
    ACT_WAIT,
    GATE_GO,
    GATE_SKIP,
    KIND_AT_ETA,
    KIND_NEXT_BLOCK,
    ArrivalRequest,
    decide_arrival,
    off_thermostat_gate,
    plan_arrival,
    resolve_eta,
    resolve_moment,
    window_ends_warmup,
)
from custom_components.hearth.core.schedule import Schedule

TZ = UTC
MON = datetime(2026, 1, 12, tzinfo=UTC)  # a Monday

WEEKDAY = [
    {"warm_by": "06:30", "preset": "comfort"},
    {"at": "09:00", "preset": "eco"},
    {"warm_by": "17:00", "preset": "comfort"},
    {"at": "22:30", "preset": "eco"},
]
SCHEDULE = Schedule.parse({d: WEEKDAY for d in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")})


def at(hh: int, mm: int = 0, day: int = 0) -> datetime:
    return MON + timedelta(days=day, hours=hh, minutes=mm)


def plan(eta, *, schedule=SCHEDULE, current=18.0, target=21.0, rate=1.0, safety=1.0, cap=120.0, arrival_cap=None):
    return plan_arrival(
        schedule,
        eta,
        TZ,
        current_temp=current,
        target_for=lambda block, warm_by: target,
        rate_for=lambda t, warm_by: rate,
        safety_factor=safety,
        max_preheat_min=cap,
        arrival_max_preheat_min=arrival_cap,
    )


# ---------------------------------------------------------------- what the room does


def test_a_comfort_block_at_the_eta_warms_by_the_eta() -> None:
    p = plan(at(20, 0))  # the 17:00 comfort block is in force at 20:00
    assert p.kind == KIND_AT_ETA and p.preset == "comfort" and p.block.start == at(17, 0)
    assert p.warm_by == at(20, 0)
    assert p.deficit == 3.0 and p.lead_min == 120.0  # 3 C at 1 C/h is 3 h; held to the preheat cap
    assert p.start == at(20, 0) - timedelta(minutes=p.lead_min)
    assert p.release_at == at(22, 30)  # once the pause has ended the latch lets go at the next block


def test_lead_comes_from_the_rooms_rate_and_is_capped() -> None:
    fast = plan(at(20, 0), rate=3.0)  # 3 C at 3 C/h = 60 min
    assert fast.lead_min == pytest.approx(60.0) and fast.start == at(19, 0)
    slow = plan(at(20, 0), rate=0.5, cap=120.0)  # 6 h uncapped
    assert slow.lead_min == 120.0 and slow.start == at(18, 0)
    safe = plan(at(20, 0), rate=3.0, safety=1.5)
    assert safe.lead_min == pytest.approx(90.0)


def test_a_warm_up_for_the_eta_itself_may_run_to_the_arrival_limit() -> None:
    """D94: a house that has been empty is colder than a room coming off its night temperature."""
    cold = plan(at(20, 0), current=15.0, arrival_cap=360.0)  # 6 C at 1 C/h: exactly the limit
    assert cold.lead_min == 360.0 and cold.start == at(14, 0)
    colder = plan(at(20, 0), current=12.0, arrival_cap=360.0)  # 9 h wanted: held to the arrival limit
    assert colder.lead_min == 360.0
    mild = plan(at(20, 0), current=18.0, arrival_cap=360.0)  # 3 h: no longer held to the 120-minute daily limit
    assert mild.lead_min == 180.0
    assert plan(at(20, 0), current=12.0, cap=480.0, arrival_cap=360.0).lead_min == 480.0  # the longer of the two


def test_a_block_that_follows_the_eta_keeps_the_ordinary_limit() -> None:
    p = plan(at(12, 0), current=15.0, arrival_cap=360.0)  # eco at the ETA: the 17:00 block, as normal preheat would
    assert p.kind == KIND_NEXT_BLOCK and p.lead_min == 120.0 and p.start == at(15, 0)


def test_an_eco_block_at_the_eta_with_a_warm_by_block_following_plans_that_block() -> None:
    p = plan(at(12, 0))  # eco since 09:00, comfort by 17:00 follows
    assert p.kind == KIND_NEXT_BLOCK and p.block.start == at(17, 0) and p.preset == "comfort"
    assert p.warm_by == at(17, 0) and p.release_at == at(17, 0)
    late = plan(at(23, 0))  # eco since 22:30: tomorrow's 06:30
    assert late.kind == KIND_NEXT_BLOCK and late.warm_by == at(6, 30, day=1)


def test_neither_means_the_room_does_nothing() -> None:
    eco_only = Schedule.parse({"mon": [{"at": "00:00", "preset": "eco"}], "tue": [{"at": "00:00", "preset": "eco"}]})
    assert plan(at(12, 0), schedule=eco_only) is None
    assert plan(at(12, 0), schedule=Schedule({})) is None


def test_a_room_with_no_reading_or_no_preset_number_does_nothing() -> None:
    assert plan(at(20, 0), current=None) is None
    assert (
        plan_arrival(
            SCHEDULE,
            at(20, 0),
            TZ,
            current_temp=18.0,
            target_for=lambda block, warm_by: None,
            rate_for=lambda t, w: 1.0,
            safety_factor=1.0,
            max_preheat_min=120.0,
        )
        is None
    )


def test_a_room_already_warm_has_no_lead_and_starts_at_the_warm_by_time() -> None:
    p = plan(at(20, 0), current=21.5)
    assert p.lead_min == 0.0 and p.start == at(20, 0)


def test_a_boost_block_at_the_eta_counts_as_warm_by() -> None:
    boost = Schedule.parse({d: [{"at": "18:00", "preset": "boost"}, {"at": "23:00", "preset": "eco"}] for d in ("mon", "tue", "sun")})
    p = plan(at(20, 0), schedule=boost)
    assert p.kind == KIND_AT_ETA and p.preset == "boost"


# ---------------------------------------------------------------- when


def test_start_is_decided_from_the_plan_and_the_clock() -> None:
    p = plan(at(20, 0), rate=1.0, safety=1.0, cap=120.0)  # starts 18:00
    expires = at(21, 0)
    assert decide_arrival(p, False, at(17, 59), expires) == ACT_WAIT
    assert decide_arrival(p, False, at(18, 0), expires) == ACT_START
    assert decide_arrival(p, False, at(19, 30), expires) == ACT_START  # a start already past means start now
    assert decide_arrival(p, False, at(21, 0), expires) == ACT_NONE  # too late: the stay-warm time has run out
    assert decide_arrival(None, False, at(18, 0), expires) == ACT_NONE


def test_a_later_eta_does_not_un_start_a_room() -> None:
    first = plan(at(20, 0))
    later = plan(at(22, 0))
    assert later.start > first.start
    now = first.start + timedelta(minutes=5)
    assert decide_arrival(first, False, now, at(23, 0)) == ACT_START
    assert decide_arrival(later, False, now, at(23, 0)) == ACT_WAIT  # a room not yet started waits for the later start
    assert decide_arrival(later, True, now, at(23, 0)) == ACT_HOLD  # a started one carries on


def test_an_earlier_eta_starts_rooms_sooner() -> None:
    later, earlier = plan(at(20, 0)), plan(at(19, 0))
    assert earlier.start == later.start - timedelta(hours=1)
    now = later.start - timedelta(minutes=30)
    assert decide_arrival(later, False, now, at(21, 0)) == ACT_WAIT
    assert decide_arrival(earlier, False, now, at(21, 0)) == ACT_START


# ---------------------------------------------------------------- the request


def test_expiry_is_the_latest_eta_plus_the_rooms_own_time_unless_the_call_overrides_it() -> None:
    req = ArrivalRequest(eta=at(21, 0), set_at=at(15, 0))
    assert req.expires_for(60) == at(22, 0) and req.expires_for(20) == at(21, 20)
    fixed = ArrivalRequest(eta=at(21, 0), set_at=at(15, 0), hold_minutes=10)
    assert fixed.expires_for(60) == at(21, 10)


def test_request_round_trips_through_storage() -> None:
    req = ArrivalRequest(eta=at(21, 0), set_at=at(15, 0), source="eta", rooms=("a", "b"), hold_minutes=30)
    assert ArrivalRequest.from_dict(req.to_dict()) == req
    plain = ArrivalRequest(eta=at(21, 0), set_at=at(15, 0))
    assert ArrivalRequest.from_dict(plain.to_dict()) == plain
    assert ArrivalRequest.from_dict(None) is None and ArrivalRequest.from_dict({}) is None


def test_eta_comes_from_minutes_or_a_time_and_never_both() -> None:
    now = at(15, 0)
    assert resolve_eta(now, eta_minutes=90) == at(16, 30)
    assert resolve_eta(now, arrive_at=at(21, 0)) == at(21, 0)
    with pytest.raises(ValueError):
        resolve_eta(now)
    with pytest.raises(ValueError):
        resolve_eta(now, eta_minutes=5, arrive_at=at(21, 0))


def test_a_time_of_day_means_the_next_time_the_clock_reads_it() -> None:
    from datetime import time

    now = at(15, 0)
    assert resolve_moment(time(21, 0), now, TZ) == at(21, 0)
    assert resolve_moment(time(9, 0), now, TZ) == at(9, 0, day=1)
    assert resolve_moment(datetime(2026, 1, 12, 21, 0), now, TZ) == at(21, 0)  # naive: local


# ---------------------------------------------------------------- an off thermostat and an open window (owner rulings 2026-12-07)


@pytest.mark.parametrize("decision", [ACT_WAIT, ACT_START])
def test_an_off_thermostat_is_skipped_unless_the_room_may_turn_it_on(decision: str) -> None:
    assert off_thermostat_gate(decision, thermostat_off=True, turn_on=False) == GATE_SKIP
    assert off_thermostat_gate(decision, thermostat_off=True, turn_on=True) == GATE_GO
    assert off_thermostat_gate(decision, thermostat_off=False, turn_on=False) == GATE_GO


@pytest.mark.parametrize("decision", [ACT_NONE, ACT_HOLD])
def test_a_room_with_nothing_to_do_or_already_started_is_never_listed_as_skipped(decision: str) -> None:
    assert off_thermostat_gate(decision, thermostat_off=True, turn_on=False) == GATE_GO


def test_a_window_ends_a_warm_up_only_when_the_option_is_on() -> None:
    assert window_ends_warmup(True, window_open=True, vtherm_away=False) is True
    assert window_ends_warmup(False, window_open=True, vtherm_away=False) is False  # the default: the warm-up carries on
    assert window_ends_warmup(True, window_open=False, vtherm_away=False) is False


def test_a_thermostat_that_is_away_never_ends_a_warm_up_in_either_setting() -> None:
    for option in (True, False):
        assert window_ends_warmup(option, window_open=True, vtherm_away=True) is False
