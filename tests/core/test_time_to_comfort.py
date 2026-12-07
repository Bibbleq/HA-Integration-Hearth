"""Tests for core.preheat.time_to_comfort and slowest_room (D69)."""

import pytest

from custom_components.hearth.core.preheat import (
    WarmingModel,
    lead_minutes,
    rate_basis,
    slowest_room,
    time_to_comfort,
    warming_rate,
)


def model(*rates: float) -> WarmingModel:
    m = WarmingModel()
    for rate in rates:
        m.add_run(12.0, rate)
    return m


def test_uncapped_estimate_beats_the_preheat_cap() -> None:
    # 3 C short at 1.0 C/h with the 1.15 safety factor: 207 min, well past the 120 min preheat cap
    result = time_to_comfort(WarmingModel(), 21.0, 18.0, 5.0, safety_factor=1.15, max_preheat_min=120.0, default_rate=1.0)
    assert result is not None
    assert result.minutes == pytest.approx(207.0)
    assert result.capped_lead == 120.0
    assert result.deficit == pytest.approx(3.0) and result.target == 21.0 and result.rate == 1.0 and result.basis == "default"


def test_reuses_the_preheat_functions() -> None:
    m = model(1.0, 2.0, 3.0)
    result = time_to_comfort(m, 21.0, 19.0, 6.0, safety_factor=1.2, max_preheat_min=60.0)
    rate, learned = warming_rate(m, 21.0, 6.0)
    assert result.rate == rate and learned
    assert result.minutes == pytest.approx(lead_minutes(2.0, rate, safety_factor=1.2, max_preheat_min=float("inf")))
    assert result.capped_lead == pytest.approx(lead_minutes(2.0, rate, safety_factor=1.2, max_preheat_min=60.0))


def test_at_or_above_target_is_zero() -> None:
    for current in (21.0, 22.5):
        result = time_to_comfort(WarmingModel(), 21.0, current, 5.0)
        assert result.minutes == 0.0 and result.capped_lead == 0.0
    assert time_to_comfort(WarmingModel(), 21.0, 22.5, 5.0).deficit == pytest.approx(-1.5)


def test_unknown_inputs_give_none() -> None:
    assert time_to_comfort(WarmingModel(), None, 18.0, 5.0) is None
    assert time_to_comfort(WarmingModel(), 21.0, None, 5.0) is None
    # no outdoor reading is not an unknown: the median or default rate applies
    assert time_to_comfort(WarmingModel(), 21.0, 18.0, None) is not None


def test_basis_follows_the_evidence() -> None:
    assert rate_basis(WarmingModel(), False) == "default"
    assert time_to_comfort(model(1.0), 21.0, 18.0, 5.0).basis == "default"
    assert time_to_comfort(model(1.0, 1.4), 21.0, 18.0, 5.0).basis == "median"
    assert time_to_comfort(model(1.0, 1.2, 1.4, 1.6, 1.8), 21.0, 18.0, 5.0, min_runs=5).basis == "fit"
    # the fit needs an outdoor reading; without one the median applies
    assert time_to_comfort(model(1.0, 1.2, 1.4, 1.6, 1.8), 21.0, 18.0, None, min_runs=5).basis == "median"


def test_rate_is_clamped_like_preheat() -> None:
    assert time_to_comfort(model(9.0, 9.0), 21.0, 18.0, 5.0, rate_max=3.0).rate == 3.0
    assert time_to_comfort(model(0.01, 0.01), 21.0, 18.0, 5.0, rate_min=0.3).rate == 0.3


def test_slowest_room() -> None:
    assert slowest_room({}) is None
    assert slowest_room({"a": None, "b": None}) is None
    assert slowest_room({"a": 30, "b": 95, "c": None, "d": 60}) == ("b", 95)
    assert slowest_room({"a": 0, "b": 0}) == ("a", 0)  # all at target: the max is 0, not unknown
    assert slowest_room({"a": 40, "b": 40}) == ("a", 40)
