"""The missed-block signal (D80): a warm-by block that ended while the house was paused. Pure, no Home Assistant.

Hearth only reports it. An automation reads it when the house comes back and decides whether to ask for a hold.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from .schedule import Schedule


@dataclass(frozen=True)
class MissedBlock:
    preset: str
    started: datetime
    ended: datetime

    def to_dict(self) -> dict:
        return {"preset": self.preset, "started": self.started.isoformat(), "ended": self.ended.isoformat()}

    @classmethod
    def from_dict(cls, data: dict | None) -> MissedBlock | None:
        if not data or not data.get("ended"):
            return None
        return cls(data["preset"], datetime.fromisoformat(data["started"]), datetime.fromisoformat(data["ended"]))


def blocks_ended_between(schedule: Schedule, tzinfo, start: datetime, end: datetime, *, lookback_days: int = 3) -> list[MissedBlock]:
    """Warm-by blocks whose end (the start of the block after them) lies in the window `start < ended <= end`."""
    instances = schedule.instances_between(start - timedelta(days=lookback_days), end + timedelta(days=lookback_days), tzinfo)
    found: list[MissedBlock] = []
    for index, inst in enumerate(instances[:-1]):
        ended = instances[index + 1].start
        if inst.block.warm_by and start < ended <= end:
            found.append(MissedBlock(inst.preset, inst.start, ended))
    return found


def update_missed(
    previous: MissedBlock | None, schedule: Schedule, tzinfo, *, checked_to: datetime, now: datetime, paused: bool
) -> MissedBlock | None:
    """The missed block after looking at the stretch `checked_to` to `now`.

    While paused, the latest warm-by block that ended in the stretch becomes the missed block. A warm-by block that
    starts (at or after the missed block's end) clears it. A stretch with the house occupied records nothing.
    """
    missed = previous
    if paused:
        found = blocks_ended_between(schedule, tzinfo, checked_to, now)
        if found:
            missed = found[-1]
    if missed is not None and next_warm_by_started(schedule, tzinfo, missed.ended, now):
        missed = None
    return missed


def next_warm_by_started(schedule: Schedule, tzinfo, after: datetime, now: datetime) -> bool:
    """True when a warm-by block has started at or after `after` and no later than `now`."""
    return any(i.block.warm_by for i in schedule.instances_between(after, now + timedelta(seconds=1), tzinfo))
