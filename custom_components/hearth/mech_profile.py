"""Room profiles (D78): named alternative ways of using a room, switched by `select.hearth_<room>_profile`.

A profile is a config subentry on the room's entry (name, Scheduler schedules, optional night temperature, learning and
forecast-skip flags). Which one is on is a single persisted choice, made by the select and by nothing else: Hearth runs no
timers for it and offers no per-use override.

While a profile is on:
  * the room follows the profile's schedules (`source_ids` answers with them; mech_source does the rest) and Hearth keeps
    every schedule it knows for the room switched off;
  * the profile's night temperature, if any, is the eco preset temperature, put back only if it still holds what Hearth
    wrote (D61);
  * learning from manual changes and the forecast skip run only if the profile turns them on.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import issue_registry as ir

from .const import (
    CONF_WARM_BY_PRESETS,
    DOMAIN,
    DORMANT_DISABLED,
    DORMANT_PAUSED,
    PRESET_ECO,
    SUBENTRY_PROFILE,
    SWITCH_SCHEDULE,
)
from .core.profile import (
    NORMAL,
    PROFILE_ISSUES,
    Profile,
    active_schedule_ids,
    known_schedule_ids,
    plan_night,
    profile_by_id,
    profile_by_option,
    profile_from_data,
    profile_issue_key,
    profile_options,
)
from .core.schedule_source import SOURCE_SCHEDULER
from .core.scheduler_source import ISSUE_SHARED_SOURCE, SourceInput, derive_schedule
from .mech_source import SHARED_BLOCKED

_LOGGER = logging.getLogger(__name__)


def _profile_issue_id(key: str, subentry_id: str) -> str:
    return f"{key}_{subentry_id}"


class ProfileMixin:
    """The profile choice, its night temperature and its repairs. Mixed into HearthRoom, ahead of the source mixin."""

    def _init_profile(self) -> None:
        self._profile_issue_state: dict[tuple[str, str], dict[str, str]] = {}
        self._night_refused: float | None = None

    def _profile_state(self) -> dict[str, Any]:
        """The persisted state, read-only: unlike `prof` it does not create the entry."""
        raw = self.mechanisms.get("profile")
        return raw if isinstance(raw, dict) else {}

    # ------------------------------------------------------------- what the room has

    @property
    def prof(self) -> dict[str, Any]:
        """Persisted state: `selected` (subentry id), `name`, `night` ({found, written}), `found_on` (schedules)."""
        return self.mechanisms.setdefault("profile", {})

    @property
    def profiles(self) -> list[Profile]:
        return [
            profile_from_data(sub.subentry_id, sub.title, sub.data)
            for sub in self.entry.subentries.values()
            if sub.subentry_type == SUBENTRY_PROFILE
        ]

    @property
    def selected_profile(self) -> Profile | None:
        """The profile the select shows, whether or not it can take effect."""
        return profile_by_id(self.profiles, self._profile_state().get("selected"))

    @property
    def active_profile(self) -> Profile | None:
        """The profile the room is following. Profiles name Scheduler schedules, so a room on the `explicit` source has none."""
        if self.configured_schedule_source != SOURCE_SCHEDULER:
            return None
        return self.selected_profile

    @property
    def profile_option(self) -> str:
        selected = self.selected_profile
        return selected.name if selected else NORMAL

    @property
    def profile_options(self) -> list[str]:
        return profile_options(self.profiles)

    @property
    def profile_learns(self) -> bool:
        """False while a profile that does not learn is on. The room's own learning switch still has its say."""
        profile = self.active_profile
        return True if profile is None else profile.learning

    @property
    def profile_skips(self) -> bool:
        """False while a profile that does not run the forecast skip is on. The room's own skip switch still has its say."""
        profile = self.active_profile
        return True if profile is None else profile.forecast_skip

    def profile_schedule_ids(self, normal: list[str]) -> list[str]:
        return active_schedule_ids(normal, self.active_profile)

    def profile_known_ids(self, normal: list[str]) -> list[str]:
        return known_schedule_ids(normal, self.profiles)

    # ------------------------------------------------------------- persistence

    def _load_profile_state(self) -> None:
        """Restore the choice. A profile that was deleted since is gone: back to Normal. A renamed one is still the same profile."""
        prof = self.mechanisms.get("profile")
        if not isinstance(prof, dict):
            self.mechanisms.pop("profile", None)
            return
        selected = prof.get("selected")
        if selected and profile_by_id(self.profiles, selected) is None:
            name = prof.pop("name", None) or str(selected)
            prof.pop("selected", None)
            self._diagnostic("profile_removed", f"Profile {name} no longer exists: the room is back on its normal schedules")
        if not prof:
            self.mechanisms.pop("profile", None)

    def _dump_profile_state(self) -> None:
        prof = self.mechanisms.get("profile")
        if isinstance(prof, dict):
            selected = self.selected_profile
            if selected is not None:
                prof["name"] = selected.name
            if not prof:
                self.mechanisms.pop("profile", None)

    def profile_found_on(self) -> list[str]:
        return [str(e) for e in self._profile_state().get("found_on", [])]

    def profile_remember_found_on(self, ids: list[str]) -> None:
        if ids:
            self.prof["found_on"] = list(dict.fromkeys(ids))
        elif "profile" in self.mechanisms:
            self.mechanisms["profile"].pop("found_on", None)

    def profile_handed(self) -> list[str]:
        """Profile schedules Hearth itself switched on when it last handed the room back (owner ruling 2026-12-07)."""
        return [str(e) for e in self._profile_state().get("handed", [])]

    def profile_note_handed(self, ids: list[str]) -> None:
        """Remember them, so that taking the room over again does not read them as "found on" and give them back beside the room's own."""
        if ids:
            self.prof["handed"] = list(dict.fromkeys(ids))
        elif "profile" in self.mechanisms:
            self.mechanisms["profile"].pop("handed", None)

    # ------------------------------------------------------------- choosing

    async def async_select_profile(self, option: str) -> None:
        """The select was set. Normal, or a profile of this room by name."""
        if option.strip().casefold() == NORMAL.casefold():
            wanted: Profile | None = None
        else:
            wanted = profile_by_option(self.profiles, option)
            if wanted is None:
                raise ServiceValidationError(f"{self.room_name} has no profile called {option!r}")
        current = self.selected_profile
        if (wanted.id if wanted else None) == (current.id if current else None):
            return
        if wanted is None:
            self.prof.pop("selected", None)
            self.prof.pop("name", None)
        else:
            self.prof["selected"] = wanted.id
            self.prof["name"] = wanted.name
        self._diagnostic("profile", f"Profile {wanted.name}" if wanted else "Profile off: the room follows its normal schedules")
        if self.active_profile is None and wanted is not None:
            self._diagnostic(
                "profile_inactive", f"{wanted.name} cannot take effect: profiles need the Scheduler schedule source (the room uses explicit)"
            )
        await self._async_profile_changed()

    async def _async_profile_changed(self) -> None:
        """Follow the new schedules and apply the current block under them at once (compare D46). A dormant room does it when it resumes."""
        self._refresh_source("profile")
        if self.standdown_active:
            self.standdown.clear()
        self.sched.pop("applied_key", None)
        self.preheat_plan = None
        await self._store.async_save(self._data_to_save())  # the choice must survive a restart that comes before the 30 s save
        await self.async_evaluate("profile")

    # ------------------------------------------------------------- evaluation

    async def _reconcile_profile(self, now: datetime) -> None:
        await self._reconcile_night(now)
        self._sync_profile_issues()

    def _night_wanted(self) -> float | None:
        profile = self.active_profile
        if profile is None or profile.night_temp is None:
            return None
        if not (self.global_active and not self.observing and self.enabled(SWITCH_SCHEDULE)):
            return None
        return profile.night_temp

    def _eco_without_setback(self, current: float | None) -> float | None:
        """The eco number as it would be without the cold-morning setback: the value the setback raised it from.

        The night temperature is judged on this, not on the raised value: a setback that is active when a profile ends
        has moved eco off what Hearth wrote, which would otherwise read as somebody's edit and drop the record.
        """
        sb = self.setback
        if current is not None and sb.get("active") and sb.get("eco_base") is not None and sb.get("eco_target") is not None:
            if abs(current - float(sb["eco_target"])) < 0.01:
                return float(sb["eco_base"])
        return current

    async def async_restore_night_on_leaving(self, now: datetime, why: str) -> None:
        """The room is being disabled or removed (owner ruling 2026-12-07): put the profile's night temperature back.

        Same rule as when a profile ends: only if eco still holds what Hearth wrote, and the cold-morning setback is
        ended first. Dormancy does not matter, because there will be no later evaluation to do it. If the eco number is
        unavailable now nothing is written (a blind write could clobber a value Hearth cannot see) and the record is kept,
        so the room puts it back when it next loads. Not used for a reload, which keeps the profile and its record.
        """
        if self._profile_state().get("night") is None:
            return
        self.snapshot = self.vtherm.snapshot()
        await self._reconcile_night(now, leaving=True)
        if self._profile_state().get("night") is not None:
            self._diagnostic("profile_night", f"Eco could not be put back as the room was {why}; the record is kept for next time")

    async def _reconcile_night(self, now: datetime, *, leaving: bool = False) -> None:
        """Write the profile's night temperature to the eco preset number, and put the old value back when it ends.

        Nothing is written to a dormant room (it is done when the room resumes). Two dormancies still let the old value
        go back, because the profile has ended and the spec says the value goes back then: a global switch that is off
        (that hands the room back) and a paused house (the value is Hearth's to undo, whoever is home). `leaving` is a room
        being disabled or removed: no night temperature is wanted any more and dormancy does not hold the restore back.
        """
        if not leaving and self.dormant and self.dormant_reason not in (DORMANT_DISABLED, DORMANT_PAUSED):
            return
        wanted = None if leaving else self._night_wanted()
        if self.dormant_reason == DORMANT_PAUSED and wanted is not None:
            return  # a profile that is still on writes nothing to a paused room
        record = self._profile_state().get("night")
        if wanted is None and record is None:
            return
        current = self.vtherm.preset_temp(PRESET_ECO)
        plan = plan_night(wanted, record, self._eco_without_setback(current))
        if plan.action in ("write", "restore") and self.setback.get("active"):
            # The cold-morning setback raised eco from the value being replaced: end it first so it does not put a stale
            # value back over the one this writes.
            seen = self._eco_without_setback(current)
            if await self._restore_setback(now, "profile"):
                current = seen  # what the setback's restore wrote
            else:
                current = self.vtherm.preset_temp(PRESET_ECO)
            plan = plan_night(wanted, record, current)
        if plan.action == "wait":
            return
        if plan.action in ("write", "restore"):
            value = float(plan.value)
            if plan.action == "write" and self._night_refused == value:
                return
            lo = min(value, current if current is not None else value)
            hi = max(self.band[1], value) if plan.action == "restore" else self.band[1]
            reason = "profile_night" if plan.action == "write" else "profile_night_restore"
            if not await self.async_write_preset_temp(PRESET_ECO, value, lo, hi, now, reason):
                if plan.action == "write" and not self._write_failure_transient:
                    self._night_refused = value  # refused, not retried on every evaluation; a new value or a reload tries again
                return  # a write that failed in the call (D82) leaves the record alone and is tried again on the next evaluation
            self._night_refused = None
            self._diagnostic(
                "profile_night",
                f"Eco {plan.record['found']} -> {value}" if plan.action == "write" and plan.record else f"Eco put back to {value}",
            )
        elif plan.action == "leave":
            self._diagnostic("profile_night", "Eco was changed since the profile set it; leaving it as it is")
        if plan.record is None:
            if "profile" in self.mechanisms:
                self.mechanisms["profile"].pop("night", None)
        else:
            self.prof["night"] = plan.record

    # ------------------------------------------------------------- checks, raised as repairs

    def _profile_findings(self, profile: Profile) -> dict[str, tuple[tuple[str, ...], str]]:
        """What is wrong with a profile's schedules, as {profile repair key: (entities, detail)}.

        The same checks as for the room's own schedules (day conflict, unsupported action, shared with a climate entity that
        is not a Hearth room with its schedule on), run for every profile whether or not it is on. A schedule that is
        missing or unavailable is not judged: it is not saved wrong, it is not there yet.
        """
        found: dict[str, tuple[tuple[str, ...], str]] = {}
        inputs: list[SourceInput] = []
        for entity_id in profile.schedules:
            state = self.hass.states.get(entity_id)
            attrs = state.attributes if state is not None else {}
            if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN) or attrs.get("timeslots") is None:
                continue
            inputs.append(SourceInput(entity_id, attrs.get("weekdays"), attrs.get("timeslots"), attrs.get("actions")))
        for issue in derive_schedule(inputs, warm_by_presets=self.option(CONF_WARM_BY_PRESETS) or []).issues:
            if key := profile_issue_key(issue.key):
                found[key] = (issue.entity_ids, issue.detail)
        verdict, offenders = self._shared_check(list(profile.schedules))
        if verdict == SHARED_BLOCKED:
            found[profile_issue_key(ISSUE_SHARED_SOURCE)] = (profile.schedules, ", ".join(offenders))
        return found

    def _sync_profile_issues(self) -> None:
        wanted: dict[tuple[str, str], dict[str, str]] = {}
        for profile in self.profiles:
            for key, (entities, detail) in self._profile_findings(profile).items():
                wanted[(key, profile.id)] = {
                    "room": self.room_name,
                    "profile": profile.name,
                    "entities": ", ".join(entities),
                    "detail": detail,
                }
        for slot in [s for s in self._profile_issue_state if s not in wanted]:
            ir.async_delete_issue(self.hass, DOMAIN, _profile_issue_id(slot[0], slot[1]))
            del self._profile_issue_state[slot]
        for slot, placeholders in wanted.items():
            if self._profile_issue_state.get(slot) == placeholders:
                continue
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                _profile_issue_id(*slot),
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=slot[0],
                translation_placeholders=placeholders,
            )
            self._profile_issue_state[slot] = placeholders

    def clear_profile_issues(self) -> None:
        for slot in list(self._profile_issue_state):
            ir.async_delete_issue(self.hass, DOMAIN, _profile_issue_id(*slot))
        self._profile_issue_state.clear()

    # ------------------------------------------------------------- diagnostics

    def profile_diagnostics(self) -> dict[str, Any]:
        selected = self.selected_profile
        return {
            "selected": selected.name if selected else NORMAL,
            "in_force": self.active_profile is not None,
            "profiles": [
                {
                    "name": p.name,
                    "schedules": list(p.schedules),
                    "night_temperature": p.night_temp,
                    "learn_from_manual_changes": p.learning,
                    "forecast_skip": p.forecast_skip,
                }
                for p in self.profiles
            ],
            "night": self._profile_state().get("night"),
            "issues": sorted(f"{key}:{pid}" for key, pid in self._profile_issue_state),
        }


__all__ = ["ProfileMixin", "PROFILE_ISSUES"]
