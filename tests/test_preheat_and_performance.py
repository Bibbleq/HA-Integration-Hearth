"""0.8.2: the room's longest preheat and fastest warming rate (D85), the preheat plan explained (D86), late arrivals
learnt (D87), today's outdoor in the comfort offset (D88), per-room performance figures (D89), and a refused entity
write is not taken as published (D84)."""

from __future__ import annotations

import math
from datetime import timedelta

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from custom_components.hearth.const import DOMAIN
from custom_components.hearth.core.comfort import effective_running_mean
from custom_components.hearth.core.override import BUCKET_PREHEAT
from custom_components.hearth.core.performance import CoolingStretch, DayTally, heat_loss_rate
from custom_components.hearth.entity import PublishOnChange

from .conftest import make_entry, seed_store, set_numbers, set_vtherm, setup_room
from .test_config_flow import SETTINGS
from .test_forecast_skip import local
from .test_schedule import opts, tick

NEXT = "sensor.hearth_living_room_next_block"
ARRIVAL = "sensor.hearth_living_room_arrival_error"
OVERSHOOT = "sensor.hearth_living_room_overshoot"
HEAT_LOSS = "sensor.hearth_living_room_heat_loss_rate"
PER_DD = "sensor.hearth_living_room_heating_per_degree_day"
ALL = {"schedule": True, "preheat": True, "learning": True, "adaptive": False}


async def _room_at_4(hass: HomeAssistant, hass_storage, freezer, *, current: float, settings=None, **options):
    """04:00, eco, comfort 20.5 by 06:30, default rate 1.0 C/h and safety 1.15."""
    today = dt_util.start_of_local_day()
    await tick(hass, freezer, local(today, 4, 0))
    seed_store(hass_storage, t_rm=10.0, settings=settings or ALL)
    set_vtherm(hass, preset="eco", current=current, target=15.0, outdoor=5.0)
    set_numbers(hass, comfort=20.5)
    room = await setup_room(hass, make_entry(options=opts(**options)))
    return today, room


async def _preheat_until_warm_by(
    hass, freezer, today, room, *, start: tuple[int, int], temp_at_warm_by: float, there_from: tuple[int, int] = (6, 0)
) -> None:
    """Let preheat start, warm a little, then reach the 06:30 block at `temp_at_warm_by`, held from `there_from`."""
    await tick(hass, freezer, local(today, *start))
    assert room.preheat_latched
    set_vtherm(hass, preset="comfort", current=temp_at_warm_by - 0.3, target=20.5, outdoor=5.0, hvac_action="heating")
    await hass.async_block_till_done()
    await tick(hass, freezer, local(today, *there_from))
    set_vtherm(hass, preset="comfort", current=temp_at_warm_by, target=20.5, outdoor=5.0, hvac_action="heating")
    await hass.async_block_till_done()
    await tick(hass, freezer, local(today, 6, 30, 3))


# ------------------------------------------------------------------ D85, D86: the cap, per room, and shown


async def test_a_long_warm_up_is_held_at_the_house_limit_and_says_so(hass: HomeAssistant, hass_storage, services, freezer) -> None:
    today, room = await _room_at_4(hass, hass_storage, freezer, current=17.0)
    plan = room.preheat_plan
    assert plan.lead_min_uncapped == pytest.approx(3.5 * 1.15 * 60)  # 241.5 min wanted
    assert plan.lead_min == 120 and plan.capped and plan.max_preheat_min == 120
    assert plan.start == local(today, 4, 30)
    state = hass.states.get(NEXT)
    assert state.state == "comfort by 06:30, preheat est. 04:30 (capped)"
    assert state.attributes["preheat_capped"] is True
    assert state.attributes["preheat_lead_min_uncapped"] == 241.5
    assert state.attributes["preheat_max_min"] == 120
    assert state.attributes["preheat_safety_factor"] == 1.15
    assert state.attributes["preheat_rate_basis"] == "default"


async def test_a_rooms_own_longest_preheat_lifts_the_cap(hass: HomeAssistant, hass_storage, services, freezer) -> None:
    today, room = await _room_at_4(hass, hass_storage, freezer, current=17.0, max_preheat_min=300)
    plan = room.preheat_plan
    assert plan.lead_min_uncapped == pytest.approx(241.5) and not plan.capped and plan.max_preheat_min == 300
    # 241.5 min before 06:30 is already past at 04:00: preheat starts at once, with no cap on the reason
    assert room.preheat_latched and room.sched["preheat"]["capped"] is False
    assert hass.states.get(NEXT).state == "comfort by 06:30, preheating since 04:00"
    # time-to-comfort uses the same cap
    assert room.time_to_comfort() is not None


async def test_the_room_value_falls_back_to_the_house_value_when_blank(hass: HomeAssistant, hass_storage, services, freezer) -> None:
    _today, room = await _room_at_4(hass, hass_storage, freezer, current=19.0, rate_max=6.0, max_preheat_min="")
    assert room.const("rate_max") == 6.0
    assert room.const("max_preheat_min") == 120  # blank = the house value
    hass.data[DOMAIN]["defaults"]["max_preheat_min"] = 180  # as `hearth: advanced:` would set it
    assert room.const("max_preheat_min") == 180


async def test_the_options_flow_stores_and_clears_the_room_values(hass: HomeAssistant, services) -> None:
    set_vtherm(hass)
    set_numbers(hass)
    entry = make_entry()
    await setup_room(hass, entry)
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(flow["flow_id"], {**SETTINGS, "max_preheat_min": 180, "rate_max": 5.5})
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["max_preheat_min"] == 180 and entry.options["rate_max"] == 5.5
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    await hass.config_entries.options.async_configure(flow["flow_id"], {**SETTINGS})  # both left blank
    await hass.async_block_till_done()
    assert "max_preheat_min" not in entry.options and "rate_max" not in entry.options


# ------------------------------------------------------------------ D87, D89: arrivals


async def test_a_late_arrival_nobody_reacts_to_is_learnt_as_a_preheat_shortfall(hass: HomeAssistant, hass_storage, services, freezer) -> None:
    today, room = await _room_at_4(hass, hass_storage, freezer, current=19.0)  # lead 103.5 min: starts 04:46:30
    await _preheat_until_warm_by(hass, freezer, today, room, start=(4, 47), temp_at_warm_by=19.8)
    record = room.perf["arrivals"][-1]
    assert record["error"] == 0.7 and record["latched"] and not record["capped"] and record["learned"]
    entry = room.ledger.entries[-1]
    assert entry.bucket == BUCKET_PREHEAT and entry.kind == "late_arrival"
    assert entry.magnitude == pytest.approx(0.7) and entry.weight == 0.5 and entry.direction == 1
    assert float(hass.states.get(ARRIVAL).state) == 0.7
    assert hass.states.get(ARRIVAL).attributes["late_7d"] == 1


async def test_a_late_arrival_held_back_by_the_cap_is_shown_but_not_learnt(hass: HomeAssistant, hass_storage, services, freezer) -> None:
    today, room = await _room_at_4(hass, hass_storage, freezer, current=16.5)  # wants 276 min, gets 120: starts 04:30
    diagnostics = []
    hass.bus.async_listen("hearth_diagnostic", lambda e: diagnostics.append(e.data))
    await _preheat_until_warm_by(hass, freezer, today, room, start=(4, 31), temp_at_warm_by=19.0)
    record = room.perf["arrivals"][-1]
    assert record["capped"] and record["error"] == 1.5
    assert record["learned"] is False and record["not_learned"] == "capped"
    assert room.ledger.entries == []
    assert any(d["kind"] == "late_arrival" and "limit" in d["message"] for d in diagnostics)
    assert hass.states.get(ARRIVAL).attributes["capped_7d"] == 1


async def test_a_late_arrival_is_not_learnt_with_learning_off(hass: HomeAssistant, hass_storage, services, freezer) -> None:
    today, room = await _room_at_4(hass, hass_storage, freezer, current=19.0, settings={**ALL, "learning": False})
    await _preheat_until_warm_by(hass, freezer, today, room, start=(4, 47), temp_at_warm_by=19.8)
    assert room.perf["arrivals"][-1]["not_learned"] == "learning_off"
    assert room.ledger.entries == []


async def test_an_on_time_arrival_learns_nothing_and_its_overshoot_is_measured(hass: HomeAssistant, hass_storage, services, freezer) -> None:
    today, room = await _room_at_4(hass, hass_storage, freezer, current=19.0)
    await _preheat_until_warm_by(hass, freezer, today, room, start=(4, 47), temp_at_warm_by=20.0)  # 0.5 short: late
    assert room.perf["arrivals"][-1]["learned"]
    entries = len(room.ledger.entries)
    # reaches target at 06:40, peaks at 21.3, the 90-minute window closes at 08:10
    for at, temp in (((6, 40), 20.5), ((7, 0), 21.3), ((7, 30), 21.0)):
        freezer.move_to(local(today, *at))
        set_vtherm(hass, preset="comfort", current=temp, target=20.5, outdoor=5.0, hvac_action="idle")
        await hass.async_block_till_done()
    record = room.perf["arrivals"][-1]
    assert record["reached_min"] == 10.0 and record["overshoot"] is None
    await tick(hass, freezer, local(today, 8, 15))
    assert record["overshoot"] == 0.8
    assert float(hass.states.get(OVERSHOOT).state) == 0.8
    assert len(room.ledger.entries) == entries  # the overshoot itself teaches nothing


async def test_the_next_days_on_time_arrival_is_not_late(hass: HomeAssistant, hass_storage, services, freezer) -> None:
    today, room = await _room_at_4(hass, hass_storage, freezer, current=19.0)
    # within 0.3 of target, and there five minutes ahead: inside the safety margin, so not early either (D92)
    await _preheat_until_warm_by(hass, freezer, today, room, start=(4, 47), temp_at_warm_by=20.4, there_from=(6, 25))
    record = room.perf["arrivals"][-1]
    assert record["error"] == pytest.approx(0.1) and "learned" not in record and "early_excess_min" not in record
    assert room.ledger.entries == []


# ------------------------------------------------------------------ D89: heat loss and heating time


def test_a_cooling_stretch_fits_newtons_law() -> None:
    t0 = dt_util.utcnow()
    stretch = CoolingStretch.begin(t0, 20.0, 0.0)
    stretch.add(t0 + timedelta(hours=1), 19.0, 0.0)
    stretch.add(t0 + timedelta(hours=2), 18.0, 0.0)
    assert stretch.result(min_hours=1, min_delta=5, min_drop=0.3) == pytest.approx(math.log(20 / 18) / 2)
    assert stretch.result(min_hours=3, min_delta=5, min_drop=0.3) is None  # too short
    assert stretch.result(min_hours=1, min_delta=25, min_drop=0.3) is None  # too mild
    stretch.add(t0 + timedelta(hours=2, minutes=15), 18.3, 0.0)
    assert stretch.gained_heat(0.2)  # warmed without heating: the stretch ends there


def test_the_heat_loss_rate_is_a_median() -> None:
    samples = [{"k": k} for k in (0.03, 0.031, 0.5, 0.029, 0.03)]
    assert heat_loss_rate(samples, 10) == 0.03
    assert heat_loss_rate([], 10) is None


def test_a_mild_or_patchy_day_has_no_per_degree_day_figure() -> None:
    day = DayTally("2026-12-04")
    day.add(24 * 60, False, 3.5)  # 12 C below the base for 24 hours: 12 degree-days
    day.heating_min = 360
    summary = day.summary(min_coverage_min=1080, min_degree_days=0.5)
    assert summary["degree_days"] == 12.0 and summary["per_degree_day"] == 30.0
    mild = DayTally("2026-12-05")
    mild.add(24 * 60, True, 15.2)
    assert mild.summary(min_coverage_min=1080, min_degree_days=0.5)["per_degree_day"] is None  # 0.3 degree-days
    patchy = DayTally("2026-12-06")
    patchy.add(6 * 60, True, 0.0)
    assert patchy.summary(min_coverage_min=1080, min_degree_days=0.5)["per_degree_day"] is None


async def test_a_night_without_heating_gives_a_heat_loss_rate(hass: HomeAssistant, hass_storage, services, freezer) -> None:
    today = dt_util.start_of_local_day()
    await tick(hass, freezer, local(today, 22, 0))
    seed_store(hass_storage, t_rm=10.0, settings={"adaptive": False})
    set_vtherm(hass, preset="eco", current=21.0, target=15.0, outdoor=1.0)
    set_numbers(hass)
    room = await setup_room(hass, make_entry())
    temp = 21.0
    for step in range(1, 13):  # three hours in 15-minute steps, losing 0.25 C each
        temp -= 0.25
        freezer.move_to(local(today, 22, 0) + timedelta(minutes=15 * step))
        set_vtherm(hass, preset="eco", current=temp, target=15.0, outdoor=1.0)
        await hass.async_block_till_done()
    assert room.heat_loss() is None  # still cooling: nothing fitted yet
    freezer.move_to(local(today, 22, 0) + timedelta(minutes=185))
    set_vtherm(hass, preset="eco", current=temp, target=15.0, outdoor=1.0, hvac_action="heating")
    await hass.async_block_till_done()
    expected = math.log((21.0 - 1.0) / (18.0 - 1.0)) / 3.0
    assert room.heat_loss() == pytest.approx(expected, abs=1e-4)
    state = hass.states.get(HEAT_LOSS)
    assert float(state.state) == pytest.approx(expected, abs=1e-3)
    assert state.attributes["samples"] == 1


async def test_heating_time_is_tallied_by_day(hass: HomeAssistant, hass_storage, services, freezer) -> None:
    today = dt_util.start_of_local_day()
    await tick(hass, freezer, local(today, 22, 0))
    seed_store(hass_storage, t_rm=10.0, settings={"adaptive": False})
    set_vtherm(hass, preset="comfort", current=19.0, target=20.5, outdoor=3.5, hvac_action="heating")
    set_numbers(hass)
    room = await setup_room(hass, make_entry())
    for step in range(1, 30):  # 22:00 to 00:25 in 5-minute ticks, heating throughout
        await tick(hass, freezer, local(today, 22, 0) + timedelta(minutes=5 * step))
    day = room.perf["days"][-1]
    assert day["day"] == today.date().isoformat()
    assert day["heating_min"] == pytest.approx(120, abs=0.1)
    assert day["degree_days"] == pytest.approx(12 * 2 / 24, abs=0.01)
    assert day["per_degree_day"] is None  # two hours seen: not a day's figure
    assert room._tally.heating_min == pytest.approx(25, abs=0.1)


async def test_the_performance_figures_survive_a_restart(hass: HomeAssistant, hass_storage, services, freezer) -> None:
    today, room = await _room_at_4(hass, hass_storage, freezer, current=19.0)
    await _preheat_until_warm_by(hass, freezer, today, room, start=(4, 47), temp_at_warm_by=19.8)
    await room.async_unload()
    stored = hass_storage["hearth.room.climate_living_room"]["data"]["mechanisms"]["performance"]
    assert stored["arrivals"][-1]["error"] == 0.7 and stored["tally"]["day"] == today.date().isoformat()


# ------------------------------------------------------------------ D88: today's outdoor in the comfort offset


def test_todays_outdoor_pulls_the_running_mean_by_up_to_its_weight() -> None:
    assert effective_running_mean(6.8, 3.0, 0, 0.4, 48) == 6.8  # no samples yet
    assert effective_running_mean(6.8, 3.0, 24, 0.4, 48) == pytest.approx(6.8 - 0.2 * 3.8)
    assert effective_running_mean(6.8, 3.0, 96, 0.4, 48) == pytest.approx(6.8 - 0.4 * 3.8)  # never past the weight
    assert effective_running_mean(6.8, 3.0, 48, 0.0, 48) == 6.8  # 0 turns it off
    assert effective_running_mean(None, 3.0, 48, 0.4, 48) is None


async def test_a_cold_day_raises_comfort_the_same_day(hass: HomeAssistant, hass_storage, services, freezer) -> None:
    """1-4 Dec 2026: T_rm 6.8 after a mild day while it was -3 C outside."""
    today = dt_util.start_of_local_day()
    await tick(hass, freezer, local(today, 0, 30))
    seed_store(hass_storage, t_rm=6.8, settings={"adaptive": True})
    set_vtherm(hass, preset="comfort", current=20.0, outdoor=-3.0)
    set_numbers(hass)
    room = await setup_room(hass, make_entry())
    before = room.comfort.target
    for step in range(1, 49):  # twelve hours of -3 C samples, one each 15 minutes
        await tick(hass, freezer, local(today, 0, 30) + timedelta(minutes=15 * step))
    effective = room.comfort_running_mean(dt_util.utcnow())
    assert effective == pytest.approx(6.8 - 0.4 * (6.8 + 3.0), abs=0.05)
    assert room.running_mean.t_rm == 6.8  # the day-by-day value is untouched
    assert room.comfort.target > before
    attrs = hass.states.get("sensor.hearth_living_room_running_mean_outdoor").attributes
    assert attrs["t_rm_effective"] == pytest.approx(effective, abs=0.001)


async def test_the_blend_only_moves_every_refresh(hass: HomeAssistant, hass_storage, services, freezer) -> None:
    today = dt_util.start_of_local_day()
    await tick(hass, freezer, local(today, 6, 0))
    seed_store(hass_storage, t_rm=6.8, settings={"adaptive": True})
    set_vtherm(hass, preset="comfort", current=20.0, outdoor=-3.0)
    set_numbers(hass)
    room = await setup_room(hass, make_entry())
    first = room.comfort_running_mean(dt_util.utcnow())
    await tick(hass, freezer, local(today, 7, 0))  # four more samples, inside the 120-minute refresh
    assert room.comfort_running_mean(dt_util.utcnow()) == first
    await tick(hass, freezer, local(today, 8, 5))
    assert room.comfort_running_mean(dt_util.utcnow()) < first


# ------------------------------------------------------------------ D84: a refused write


class _Base:
    def __init__(self) -> None:
        self.fail = False
        self.writes = 0

    def async_write_ha_state(self) -> None:
        if self.fail:
            raise HomeAssistantError("Event state_changed not fired: more than 10000 events were queued")
        self.writes += 1


class _Entity(PublishOnChange, _Base):
    available = True
    icon = None
    capability_attributes = None
    state_attributes = None
    extra_state_attributes = None

    def __init__(self) -> None:
        super().__init__()
        self.state = "on"


def test_a_refused_write_is_written_again_on_the_next_update() -> None:
    entity = _Entity()
    entity._publish_if_changed()
    assert entity.writes == 1
    entity._publish_if_changed()
    assert entity.writes == 1  # unchanged: skipped (D83)
    entity.state = "off"
    entity.fail = True
    with pytest.raises(HomeAssistantError):
        entity._publish_if_changed()
    entity.fail = False
    entity._publish_if_changed()  # the same value again: before D84 this was skipped and the entity stayed stale
    assert entity.writes == 2
    entity._publish_if_changed()
    assert entity.writes == 2
