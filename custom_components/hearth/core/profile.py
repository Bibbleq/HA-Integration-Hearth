"""Room profiles (D78): the pure parts. No Home Assistant imports.

A profile is a named, temporary way of using a room: which Scheduler schedules it follows, an optional night (eco)
temperature, and whether Hearth learns from manual changes and runs the forecast skip while it is on. The glue reads the
profiles from the room's config subentries and hands plain data to the functions here.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

NORMAL = "Normal"  # the select option that means "no profile"

# Repair keys for a profile's schedules. They mirror the room-level Scheduler keys, with the profile named in the text.
ISSUE_PROFILE_DAY_CONFLICT = "profile_day_conflict"
ISSUE_PROFILE_SHARED_SOURCE = "profile_shared_source"
ISSUE_PROFILE_UNSUPPORTED_ACTION = "profile_unsupported_action"
PROFILE_ISSUES = (ISSUE_PROFILE_DAY_CONFLICT, ISSUE_PROFILE_SHARED_SOURCE, ISSUE_PROFILE_UNSUPPORTED_ACTION)
_ROOM_TO_PROFILE_ISSUE = {
    "scheduler_day_conflict": ISSUE_PROFILE_DAY_CONFLICT,
    "scheduler_shared_source": ISSUE_PROFILE_SHARED_SOURCE,
    "scheduler_unsupported_action": ISSUE_PROFILE_UNSUPPORTED_ACTION,
}

NAME_OK = None
NAME_EMPTY = "name_required"
NAME_RESERVED = "name_reserved"
NAME_DUPLICATE = "name_duplicate"


@dataclass(frozen=True)
class Profile:
    """One profile, as saved in its config subentry."""

    id: str
    name: str
    schedules: tuple[str, ...]
    night_temp: float | None = None
    learning: bool = False
    forecast_skip: bool = False


def _clean_ids(raw: Any) -> tuple[str, ...]:
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        return ()
    return tuple(dict.fromkeys(str(e) for e in raw if e))


def _float_or_none(value: Any) -> float | None:
    try:
        return None if value in (None, "") else float(value)
    except (TypeError, ValueError):
        return None


def profile_from_data(subentry_id: str, title: str, data: Mapping[str, Any]) -> Profile:
    """Read a stored subentry. Missing or odd fields read as their defaults, so an older or hand-edited store never raises."""
    name = str(data.get("name") or title or "").strip()
    return Profile(
        id=subentry_id,
        name=name,
        schedules=_clean_ids(data.get("schedules")),
        night_temp=_float_or_none(data.get("night_temperature")),
        learning=bool(data.get("learn_from_manual_changes", False)),
        forecast_skip=bool(data.get("forecast_skip", False)),
    )


def profile_options(profiles: Sequence[Profile]) -> list[str]:
    """What the select offers: Normal first, then each profile by name."""
    return [NORMAL, *(p.name for p in profiles)]


def profile_by_option(profiles: Sequence[Profile], option: str | None) -> Profile | None:
    """The profile a select option names. None for Normal and for a name that is not (or no longer) a profile."""
    if option is None:
        return None
    wanted = option.strip().casefold()
    return next((p for p in profiles if p.name.casefold() == wanted), None)


def profile_by_id(profiles: Sequence[Profile], profile_id: str | None) -> Profile | None:
    if not profile_id:
        return None
    return next((p for p in profiles if p.id == profile_id), None)


def validate_name(name: str, others: Iterable[str]) -> str | None:
    """None when the name can be used; else the form error key. Names are compared ignoring case, and Normal is taken."""
    cleaned = (name or "").strip()
    if not cleaned:
        return NAME_EMPTY
    if cleaned.casefold() == NORMAL.casefold():
        return NAME_RESERVED
    if cleaned.casefold() in {o.strip().casefold() for o in others}:
        return NAME_DUPLICATE
    return NAME_OK


def known_schedule_ids(normal: Sequence[str], profiles: Sequence[Profile]) -> list[str]:
    """Every Scheduler schedule Hearth knows for the room, de-duplicated: the normal ones first, then each profile's."""
    return list(dict.fromkeys([*normal, *(s for p in profiles for s in p.schedules)]))


def active_schedule_ids(normal: Sequence[str], profile: Profile | None) -> list[str]:
    """The schedules the room runs now: the profile's while one is on, else the room's own."""
    return list(profile.schedules) if profile is not None else list(dict.fromkeys(normal))


def profile_only_ids(normal: Sequence[str], profiles: Sequence[Profile]) -> list[str]:
    """Schedules that belong to a profile and are not one of the room's own. These are handed back only if Hearth found them on."""
    own = set(normal)
    return [s for s in known_schedule_ids([], profiles) if s not in own]


def handback_ids(taken: Sequence[str], managed: Sequence[str], profile: Profile | None) -> list[str]:
    """The Scheduler schedules Hearth switches back on when it stops driving a room (owner ruling 2026-12-07, D78).

    With Normal selected (`profile` None) it is what it always was: `taken`, the room's own schedules plus any profile
    schedule Hearth found on. With a profile selected it hands back what the room was running: that profile's schedules,
    and the room's own stay off. A profile's schedule is normally off, so the "found on" rule does not apply to the
    selected profile; the "safe to switch" rule does: only a schedule Hearth actually holds off (`managed`) is handed back,
    so one that also drives another climate entity, which Hearth never switched off, is left alone.
    """
    if profile is None:
        return list(dict.fromkeys(taken))
    held = set(managed)
    return [s for s in dict.fromkeys(profile.schedules) if s in held]


def profile_issue_key(room_key: str) -> str | None:
    """The profile repair that goes with a room-level Scheduler repair key, or None for a key that has no profile form."""
    return _ROOM_TO_PROFILE_ISSUE.get(room_key)


# ------------------------------------------------------------- night temperature (D61 rule)

_TOL = 0.01


@dataclass(frozen=True)
class NightPlan:
    """What to do about the eco preset temperature this evaluation.

    action: `none`, `write` (set `value`), `restore` (set `value`, the temperature found before the profile), `leave`
    (the profile is over but eco was changed since Hearth wrote it, so the new value stands) or `wait` (eco unreadable).
    `record` is what to keep afterwards: {"found": ..., "written": ...} while a night temperature is in force, else None.
    """

    action: str
    value: float | None = None
    record: dict[str, float] | None = None


def plan_night(wanted: float | None, record: Mapping[str, Any] | None, current: float | None) -> NightPlan:
    """Decide the eco write for a profile's night temperature.

    `wanted` is the night temperature to hold now (None when no profile with one is in force), `record` what Hearth
    recorded when it last wrote (found = the value before, written = the value it set), `current` the eco number now.
    Leaving restores the found value only while eco still equals what Hearth wrote (D61); a changed value stands.
    """
    kept = {"found": float(record["found"]), "written": float(record["written"])} if record else None
    if current is None:
        return NightPlan("wait", record=kept)
    if kept is None:
        if wanted is None:
            return NightPlan("none")
        if abs(current - wanted) < _TOL:
            return NightPlan("none", record={"found": current, "written": wanted})  # already there: nothing to put back later
        return NightPlan("write", wanted, {"found": current, "written": wanted})
    unchanged = abs(current - kept["written"]) < _TOL
    if wanted is None:
        if unchanged:
            if abs(kept["found"] - current) < _TOL:
                return NightPlan("none")  # it was already at the normal value; nothing to put back
            return NightPlan("restore", kept["found"])
        return NightPlan("leave")
    if abs(wanted - kept["written"]) < _TOL:
        return NightPlan("none", record=kept)  # in force already; a change made since stands
    found = kept["found"] if unchanged else current  # a profile-to-profile switch keeps the original; an edited eco is the new normal
    return NightPlan("write", wanted, {"found": found, "written": wanted})
