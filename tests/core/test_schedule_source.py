"""Tests for core.schedule_source (D75)."""

from custom_components.hearth.core.schedule_source import (
    DEFAULT_SCHEDULE_SOURCE,
    SCHEDULE_SOURCES,
    SOURCE_EXPLICIT,
    SOURCE_NONE,
    SOURCE_SCHEDULER,
    effective_schedule_source,
    normalise_schedule_source,
)

IDS = ["switch.schedule_a"]


def test_the_offered_sources_in_0_8_0() -> None:
    assert SCHEDULE_SOURCES == (SOURCE_SCHEDULER, SOURCE_EXPLICIT)
    assert DEFAULT_SCHEDULE_SOURCE == SOURCE_SCHEDULER


def test_normalise_falls_back_to_the_default() -> None:
    assert normalise_schedule_source("explicit") == "explicit"
    assert normalise_schedule_source("scheduler") == "scheduler"
    for value in (None, "", "chauffage_editor", 3, ["scheduler"]):
        assert normalise_schedule_source(value) == "scheduler"


def test_scheduler_source_with_entities_is_scheduler() -> None:
    assert effective_schedule_source("scheduler", IDS, True) == SOURCE_SCHEDULER
    assert effective_schedule_source(None, IDS, False) == SOURCE_SCHEDULER  # a room from before the setting existed


def test_scheduler_source_without_entities_behaves_as_before_the_setting() -> None:
    assert effective_schedule_source("scheduler", [], True) == SOURCE_EXPLICIT
    assert effective_schedule_source("scheduler", [], False) == SOURCE_NONE


def test_explicit_ignores_stored_scheduler_entities() -> None:
    assert effective_schedule_source("explicit", IDS, True) == SOURCE_EXPLICIT
    assert effective_schedule_source("explicit", IDS, False) == SOURCE_NONE
