"""Holds: a room kept on a preset until a set time (D79). Pure decision logic, no Home Assistant."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from .schedule import BlockInstance, Schedule


@dataclass(frozen=True)
class HoldWindow:
    """When a hold wants the room warm and when it lets go."""

    until: datetime
    warm_by: datetime | None  # None: start now


def resolve_hold(
    now: datetime,
    *,
    until: datetime | None = None,
    minutes: float | None = None,
    warm_by: datetime | None = None,
) -> HoldWindow:
    """The window for one `hearth.hold` call.

    Exactly one of `until` and `minutes` is required. `minutes` counts from the warm-by time when one is given,
    otherwise from now. The end must lie after the warm-by time, or after now when there is none.
    """
    if (until is None) == (minutes is None):
        raise ValueError("Give exactly one of until or minutes")
    if minutes is not None:
        if minutes <= 0:
            raise ValueError("minutes must be more than zero")
        end = (warm_by if warm_by is not None else now) + timedelta(minutes=float(minutes))
    else:
        end = until  # type: ignore[assignment]
    floor = warm_by if warm_by is not None and warm_by > now else now
    if end <= floor:
        raise ValueError("The hold would end before it starts")
    return HoldWindow(until=end, warm_by=warm_by)


def hold_start(window: HoldWindow, lead_min: float, now: datetime) -> datetime:
    """When the room starts: the warm-by time less the room's own lead, or now when there is no warm-by time."""
    if window.warm_by is None:
        return now
    return min(max(window.warm_by - timedelta(minutes=lead_min), now), window.until)


def blocks_skipped(schedule: Schedule, tzinfo, start: datetime, until: datetime) -> list[BlockInstance]:
    """The schedule blocks that would have begun inside the hold (those the hold stands in for)."""
    return schedule.instances_between(start, until, tzinfo)


def block_after_hold(schedule: Schedule, tzinfo, until: datetime) -> BlockInstance | None:
    """The block the room goes to when the hold ends: whatever is current then."""
    return schedule.current(until, tzinfo)


def change_ends_hold(started: bool, human: bool, dormant: bool) -> bool:
    """Does a change nobody asked Hearth for end the room's hold? (D79, owner ruling 2026-12-07.)

    A person's change always ends it, started or not: their setting stands, and a hold still waiting for its start does
    not write its preset over it later. An automation's change ends a started hold when the room is not dormant (outside
    a pause any change stands Hearth down), and never ends one that is still waiting: it is the automation's call to
    clear a hold it made. `dormant` is the room's own dormancy, so in a paused house only a person counts (D71).
    """
    if human:
        return True
    return started and not dormant
