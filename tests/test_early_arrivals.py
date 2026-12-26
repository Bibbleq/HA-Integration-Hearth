"""0.8.4: early arrivals learnt (D92), blocks Hearth was not running left out of the figures (D93), the limit for an
arrival's or a hold's warm-up (D94), and a profile's learning setting no longer stops Hearth learning from its own
arrivals (D95)."""

from __future__ import annotations

from datetime import timedelta

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.hearth.core.override import BUCKET_PREHEAT
from custom_components.hearth.core.performance import DayTally, early_arrival

from .conftest import make_entry, seed_store, set_numbers, set_vtherm, setup_room
from .test_arrival import expect, hvac, paused_room, presets  # noqa: F401  (hvac is a fixture)
from .test_forecast_skip import local
from .test_hold import hold
from .test_hold import live_room as unpaused_room
from .test_pause_and_origin import PAUSED, human, toggle
from .test_preheat_and_performance import ALL, ARRIVAL, PER_DD, _preheat_until_warm_by, _room_at_4
from .test_schedule import tick

ARRIVAL_LIMIT = "number.hearth_longest_arrival_warm_up"


# ------------------------------------------------------------------ D92: early arrivals


def test_an_early_arrival_is_measured_beyond_the_safety_margin() -> None:
    room = {"start_temp": 19.0, "target": 20.5, "base_safety_factor": 1.15, "min_excess_min": 5.0}
    # a 103.5-minute lead with the room at target 30 minutes ahead: 13.5 of those are the margin the safety factor is
    # there to give, 16.5 are the estimate's error, and 1.5 C took the other 73.5 minutes
    excess, degrees = early_arrival(lead_min=103.5, early_min=30.0, **room)
    assert excess == 16.5 and degrees == pytest.approx(1.5 / 73.5 * 16.5, abs=0.006)
    assert early_arrival(lead_min=103.5, early_min=18.0, **room) is None  # 4.5 past the margin: under the threshold
    assert early_arrival(lead_min=103.5, early_min=None, **room) is None  # never reached target before the block
    assert early_arrival(lead_min=None, early_min=30.0, **room) is None  # no preheat ran
    assert early_arrival(lead_min=30.0, early_min=30.0, **room) is None  # at target as it started: nothing to measure
    assert early_arrival(lead_min=103.5, early_min=30.0, **{**room, "start_temp": 20.6}) is None
    assert early_arrival(lead_min=103.5, early_min=30.0, **{**room, "start_temp": None}) is None


async def test_a_room_at_target_well_before_warm_by_is_learnt_as_an_early_arrival(hass: HomeAssistant, hass_storage, services, freezer) -> None:
    today, room = await _room_at_4(hass, hass_storage, freezer, current=19.0)  # lead 103.5 min: starts 04:46:30
    await _preheat_until_warm_by(hass, freezer, today, room, start=(4, 47), temp_at_warm_by=20.4)  # there from 06:00
    record = room.perf["arrivals"][-1]
    assert record["error"] == pytest.approx(0.1) and record["early_min"] == 30.0
    assert record["early_excess_min"] == 16.6 and record["learned"] is True
    entry = room.ledger.entries[-1]
    assert entry.bucket == BUCKET_PREHEAT and entry.kind == "early_arrival"
    assert entry.direction == -1 and entry.weight == 0.5
    assert entry.magnitude == pytest.approx(1.5 / 73 * 16.57, abs=0.01)  # 1.5 C in 73 minutes, 16.6 minutes too soon
    attrs = hass.states.get(ARRIVAL).attributes
    assert attrs["early_7d"] == 1 and attrs["late_7d"] == 0 and attrs["early_threshold_min"] == 5


async def test_early_arrivals_bring_the_safety_factor_back_down(hass: HomeAssistant, hass_storage, services, freezer) -> None:
    _today, room = await _room_at_4(hass, hass_storage, freezer, current=19.0, settings={**ALL, "apply_learning": True})
    assert room.learned_safety_factor_multiplier() == 1.0
    now = dt_util.utcnow()
    ctx = room._override_context(now, "comfort")
    for _ in range(6):  # six at half weight: three events' worth of evidence pointing one way
        room._add_ledger_entry(now, ctx, -1, 0.6, BUCKET_PREHEAT, 0.5, "early_arrival", "comfort")
    assert room.learned_safety_factor_multiplier() == pytest.approx(1 - 0.6 * 0.25)
    # a warm-up a boost handed over already warm (D63) was not the estimate's doing; nor is a block with no preheat
    record = {"lead_min": 100.0, "early_min": 60.0, "target": 20.5}
    assert room._early_arrival(record, {"why": "plan", "start_temp": 19.0}) is not None
    assert room._early_arrival(record, {"why": "boost_ended", "start_temp": 19.0}) is None
    assert room._early_arrival(record, None) is None


async def test_an_early_arrival_is_not_learnt_with_learning_off(hass: HomeAssistant, hass_storage, services, freezer) -> None:
    today, room = await _room_at_4(hass, hass_storage, freezer, current=19.0, settings={**ALL, "learning": False})
    await _preheat_until_warm_by(hass, freezer, today, room, start=(4, 47), temp_at_warm_by=20.4)
    record = room.perf["arrivals"][-1]
    assert record["early_excess_min"] == 16.6 and record["not_learned"] == "learning_off"
    assert room.ledger.entries == []
    assert hass.states.get(ARRIVAL).attributes["early_7d"] == 1  # still counted on the sensor


async def test_a_person_turning_the_room_down_after_an_early_arrival_is_still_learnt(hass: HomeAssistant, hass_storage, services, freezer) -> None:
    """An early arrival Hearth noted for itself does not open the storm window."""
    today, room = await _room_at_4(hass, hass_storage, freezer, current=19.0)
    await _preheat_until_warm_by(hass, freezer, today, room, start=(4, 47), temp_at_warm_by=20.4)
    assert room.ledger.entries[-1].kind == "early_arrival"
    await tick(hass, freezer, local(today, 7, 30))
    human(hass, preset="eco", current=20.5, target=15.0, outdoor=5.0)
    await hass.async_block_till_done()
    assert len(room.ledger.entries) == 2
    assert room.ledger.entries[-1].kind != "early_arrival" and room.ledger.entries[-1].direction == -1


async def test_a_bump_after_a_late_arrival_is_still_the_same_shortfall(hass: HomeAssistant, hass_storage, services, freezer) -> None:
    today, room = await _room_at_4(hass, hass_storage, freezer, current=19.0)
    await _preheat_until_warm_by(hass, freezer, today, room, start=(4, 47), temp_at_warm_by=19.8)
    assert room.ledger.entries[-1].kind == "late_arrival"
    await tick(hass, freezer, local(today, 7, 30))
    human(hass, preset="boost", current=19.9, target=22.0, outdoor=5.0)
    await hass.async_block_till_done()
    assert len(room.ledger.entries) == 1 and room.learning["ignored"][-1]["reason"] == "storm"


# ------------------------------------------------------------------ D93: blocks Hearth was not running


async def test_a_block_that_starts_while_the_house_is_paused_is_recorded_but_not_judged(hass: HomeAssistant, hass_storage, services, freezer) -> None:
    today, room = await _room_at_4(hass, hass_storage, freezer, current=16.0)
    await toggle(hass, PAUSED, True)
    await tick(hass, freezer, local(today, 6, 30, 3))
    record = room.perf["arrivals"][-1]
    assert record["dormant"] == "paused" and record["error"] == 4.5 and "learned" not in record
    assert not room.perf.get("tracking") and room.ledger.entries == []
    state = hass.states.get(ARRIVAL)
    assert state.state == "unknown"
    assert state.attributes["blocks_7d"] == 0 and state.attributes["late_7d"] == 0 and state.attributes["mean_7d"] is None
    assert state.attributes["not_judged_7d"] == 1 and state.attributes["recent"] == []


async def test_a_block_that_starts_under_an_open_window_is_not_judged(hass: HomeAssistant, hass_storage, services, freezer) -> None:
    today, room = await _room_at_4(hass, hass_storage, freezer, current=19.0)
    set_vtherm(hass, preset="eco", current=17.0, target=15.0, outdoor=5.0, window="on")
    await hass.async_block_till_done()
    await tick(hass, freezer, local(today, 6, 30, 3))
    assert room.perf["arrivals"][-1]["dormant"] == "window"
    assert hass.states.get(ARRIVAL).attributes["blocks_7d"] == 0


async def test_a_judged_block_after_a_paused_one_is_what_the_sensor_shows(hass: HomeAssistant, hass_storage, services, freezer) -> None:
    today, room = await _room_at_4(hass, hass_storage, freezer, current=19.0)
    await _preheat_until_warm_by(hass, freezer, today, room, start=(4, 47), temp_at_warm_by=19.8)
    assert float(hass.states.get(ARRIVAL).state) == 0.7
    await toggle(hass, PAUSED, True)
    set_vtherm(hass, preset="frost", current=16.0, target=7.0, outdoor=5.0)
    await tick(hass, freezer, local(today, 17, 0, 3))  # the evening block starts with the house empty
    assert room.perf["arrivals"][-1]["dormant"] == "paused"
    state = hass.states.get(ARRIVAL)
    assert float(state.state) == 0.7 and state.attributes["blocks_7d"] == 1 and state.attributes["not_judged_7d"] == 1


def test_a_day_hearth_mostly_was_not_running_the_room_has_no_per_degree_day_figure() -> None:
    limits = {"min_coverage_min": 1080, "min_degree_days": 0.5, "max_dormant_min": 720}
    trip = DayTally("2026-12-24")
    trip.add(24 * 60, False, 3.5, dormant=True)  # on frost all day: 12 degree-days and no heating
    summary = trip.summary(**limits)
    assert summary["degree_days"] == 12.0 and summary["dormant_min"] == 1440.0 and summary["per_degree_day"] is None
    out = DayTally("2026-12-20")  # out for five hours: still a day's figure
    out.add(19 * 60, True, 3.5)
    out.add(5 * 60, False, 3.5, dormant=True)
    assert out.summary(**limits)["per_degree_day"] == 95.0
    assert DayTally.from_dict(trip.to_dict()).dormant_min == 1440.0
    assert DayTally.from_dict({"day": "2026-12-01"}).dormant_min == 0.0  # stored before 0.8.4


async def test_paused_minutes_are_counted_towards_the_day(hass: HomeAssistant, hass_storage, services, freezer) -> None:
    today = dt_util.start_of_local_day()
    await tick(hass, freezer, local(today, 20, 0))
    seed_store(hass_storage, t_rm=10.0, settings={"adaptive": False})
    set_vtherm(hass, preset="eco", current=19.0, target=15.0, outdoor=3.5)
    set_numbers(hass)
    room = await setup_room(hass, make_entry())
    for step in range(1, 4):  # 15 minutes with Hearth running the room
        await tick(hass, freezer, local(today, 20, 0) + timedelta(minutes=5 * step))
    await toggle(hass, PAUSED, True)
    for step in range(4, 10):  # 30 minutes paused
        await tick(hass, freezer, local(today, 20, 0) + timedelta(minutes=5 * step))
    assert room._tally.dormant_min == pytest.approx(30, abs=0.1) and room._tally.covered_min == pytest.approx(45, abs=0.1)
    assert hass.states.get(PER_DD) is not None


# ------------------------------------------------------------------ D94: the arrival and hold limit


async def test_an_arrival_into_a_cold_house_may_start_before_the_daily_limit(hass: HomeAssistant, hass_storage, services, hvac, freezer) -> None:  # noqa: F811
    """ETA 20:00 in the 17:00 comfort block, room at 15: 5.5 C at 1 C/h with the safety factor wants 379.5 minutes and is
    held to the 360-minute arrival limit, not the 120-minute daily one."""
    today, room = await paused_room(hass, hass_storage, services, freezer, at=(13, 0), current=15.0)
    assert hass.states.get(ARRIVAL_LIMIT).state == "360.0"
    assert room.const("max_preheat_min") == 120
    await expect(hass, eta_minutes=420)
    plan = room.arrival_plan
    assert plan.kind == "at_eta" and plan.lead_min == 360 and plan.start == local(today, 14, 0)
    await tick(hass, freezer, local(today, 13, 59))
    assert presets(services) == []
    await tick(hass, freezer, local(today, 14, 0, 10))
    assert presets(services) == ["comfort"]


async def test_a_holds_warm_by_time_uses_the_longer_limit_too(hass: HomeAssistant, hass_storage, services, hvac, freezer) -> None:  # noqa: F811
    """2.5 C at the default rate with the safety factor is 172.5 minutes: warm by 17:00 means start 14:07:30."""
    today, _room = await unpaused_room(hass, hass_storage, services, freezer, at=(11, 0))
    await hold(hass, preset="comfort", warm_by=local(today, 17, 0).isoformat(), until=local(today, 19, 0).isoformat())
    await tick(hass, freezer, local(today, 14, 7))
    assert presets(services) == []
    await tick(hass, freezer, local(today, 14, 8))
    assert presets(services) == ["comfort"]


# ------------------------------------------------------------------ D95: a profile's learning setting


async def test_a_profile_that_does_not_learn_still_learns_from_hearths_own_arrivals(
    hass: HomeAssistant, hass_storage, services, freezer, monkeypatch
) -> None:
    today, room = await _room_at_4(hass, hass_storage, freezer, current=19.0)
    monkeypatch.setattr(type(room), "profile_learns", property(lambda self: False))
    await _preheat_until_warm_by(hass, freezer, today, room, start=(4, 47), temp_at_warm_by=19.8)
    record = room.perf["arrivals"][-1]
    assert record["learned"] is True and room.ledger.entries[-1].kind == "late_arrival"
