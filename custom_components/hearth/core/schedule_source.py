"""Which schedule tool a room follows (D75): the values, and the one place that answers "what is my schedule".

0.8.0 offers two sources. A later release adds ha-chauffage values to SCHEDULE_SOURCES and a branch to
`effective_schedule_source`; nothing else has to ask the question.
"""

from __future__ import annotations

SOURCE_SCHEDULER = "scheduler"  # Scheduler component entities, as built in 0.6.0 (the default)
SOURCE_EXPLICIT = "explicit"  # the hearth.set_schedule blob
SOURCE_NONE = "none"  # reported when nothing is configured (not a setting)

# What the options form offers, in order. The first is the default.
SCHEDULE_SOURCES: tuple[str, ...] = (SOURCE_SCHEDULER, SOURCE_EXPLICIT)
DEFAULT_SCHEDULE_SOURCE = SOURCE_SCHEDULER


def normalise_schedule_source(value: object) -> str:
    """The configured value, or the default for a missing or unknown one (a store from a newer or older release)."""
    return value if isinstance(value, str) and value in SCHEDULE_SOURCES else DEFAULT_SCHEDULE_SOURCE


def effective_schedule_source(configured: object, scheduler_ids: list[str], has_blob: bool) -> str:
    """What the room really follows, given the setting and what is configured.

    `scheduler` with no Scheduler entities picked behaves as before the setting existed: the explicit blob if there is
    one, else nothing. `explicit` ignores any Scheduler entities that are still stored.
    """
    if normalise_schedule_source(configured) == SOURCE_SCHEDULER and scheduler_ids:
        return SOURCE_SCHEDULER
    return SOURCE_EXPLICIT if has_blob else SOURCE_NONE
