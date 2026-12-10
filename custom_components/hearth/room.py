"""Per-room controller: the HA glue that drives the core maths.

One `HearthRoom` per config entry. Everything it does is recompute-from-state
(spec 10): `async_evaluate` can run any number of times and only writes to
VTherm when the desired value has changed since the last write Hearth made.
"""

from __future__ import annotations

import logging
from datetime import datetime, time, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CALLBACK_TYPE, CoreState, Event, HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import (
    EventStateChangedData,
    async_call_later,
    async_track_state_change_event,
    async_track_time_change,
    async_track_time_interval,
)
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from homeassistant.util import slugify

from .const import (
    CONF_AFFECTED_PRESETS,
    CONF_BAND_MAX,
    CONF_BAND_MIN,
    CONF_BASE_TEMP,
    CONF_BEDTIME_DECISION_TIME,
    CONF_BOOST_BASE_TEMP,
    CONF_OUTDOOR_SENSOR,
    CONF_ROOM_NAME,
    CONF_SKIP_DECISION_TIME,
    CONF_SKIP_END_TIME,
    CONF_VTHERM,
    CONF_WEATHER,
    ROOM_CONST_OPTIONS,
    DEFAULT_COLD_MORNING_THRESHOLD,
    DEFAULT_MAX_OFFSET,
    DEFAULT_MIN_INDOOR_FLOOR,
    DEFAULT_SKIP_THRESHOLD,
    DEFAULT_SLOPE,
    DOMAIN,
    DORMANT_DISABLED,
    DORMANT_NO_PRESET_ENTITIES,
    DORMANT_PAUSED,
    EVENT_DIAGNOSTIC,
    ISSUE_NO_PRESET_ENTITIES,
    NUMBER_COLD_MORNING,
    NUMBER_MAX_OFFSET,
    NUMBER_MIN_INDOOR_FLOOR,
    NUMBER_SKIP_THRESHOLD,
    NUMBER_SLOPE,
    PRESET_BOOST,
    PRESET_COMFORT,
    SIGNAL_ROOM_UPDATE,
    STORAGE_KEY_ROOM,
    STORAGE_VERSION,
    SWITCH_ADAPTIVE,
    SWITCH_DEFAULTS,
    SWITCH_OBSERVE,
    SWITCH_SCHEDULE,
    TIER2_DEFAULTS,
)
from .core.comfort import ComfortResult, RunningMeanState, RunningMeanTracker, comfort_target, effective_running_mean, seed_running_mean
from .core.override import WriteLog, WriteRecord
from .core.retry import LOG_AGAIN, LOG_FIRST, WriteFailures, retry_delay
from .mech_arrival import ArrivalMixin
from .mech_learning import LearningMixin
from .mech_performance import PerformanceMixin
from .mech_profile import ProfileMixin
from .mech_schedule import ScheduleMixin
from .mech_setback import SetbackMixin
from .mech_skip import SkipMixin
from .mech_source import SchedulerSourceMixin
from .mech_transfer import TransferMixin
from .seed import async_daily_means
from .vtherm import ClampViolation, VThermAdapter, VThermSnapshot

_LOGGER = logging.getLogger(__name__)

NUMBER_DEFAULTS = {
    NUMBER_SLOPE: DEFAULT_SLOPE,
    NUMBER_SKIP_THRESHOLD: DEFAULT_SKIP_THRESHOLD,
    NUMBER_MAX_OFFSET: DEFAULT_MAX_OFFSET,
    NUMBER_MIN_INDOOR_FLOOR: DEFAULT_MIN_INDOOR_FLOOR,
    NUMBER_COLD_MORNING: DEFAULT_COLD_MORNING_THRESHOLD,
}


def parse_hhmm(value: str, fallback: str) -> time:
    for candidate in (value, fallback):
        try:
            hh, mm = str(candidate).split(":")
            return time(int(hh), int(mm))
        except (ValueError, AttributeError):
            continue
    return time(0, 0)


class HearthRoom(
    PerformanceMixin, ProfileMixin, SchedulerSourceMixin, TransferMixin, LearningMixin, ArrivalMixin, ScheduleMixin, SkipMixin, SetbackMixin
):
    """Controller for one VTherm.

    Mixin order matters: a later phase's mixin overrides the hooks of an earlier one.
    """

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.vtherm = VThermAdapter(hass, entry.data[CONF_VTHERM])
        self._store = Store(hass, STORAGE_VERSION, f"{STORAGE_KEY_ROOM}.{slugify(entry.data[CONF_VTHERM])}")
        self._unsubs: list[CALLBACK_TYPE] = []
        self._evaluating = False
        self._pending_evaluate = False
        # D82: a write that failed is owed. In memory only: a restart evaluates afresh and finds it still owed.
        self._write_failures = WriteFailures()
        self._retry_unsub: CALLBACK_TYPE | None = None
        self._retry_attempt = 0  # retries scheduled since an evaluation last got everything written
        self._eval_write_failed = False
        self._no_retry = False  # the room is unloading or was never set up: nothing is re-evaluated for it
        self._write_failure_transient = False  # the last preset-number write failed in the service call (worth trying again), not by refusal

        # Persistent state
        self.settings: dict[str, Any] = {}
        self.running_mean = RunningMeanState()
        self.tracker = RunningMeanTracker(self.running_mean)
        self.write_log = WriteLog()
        self.last_written: dict[str, float] = {}
        self.last_outdoor_sample_at: datetime | None = None
        self.last_outdoor_seen_at: datetime | None = None
        self.last_outdoor: float | None = None
        self.mechanisms: dict[str, Any] = {}  # per-mechanism state blobs (skip, setback, schedule, learning)

        # Derived, in-memory
        self.snapshot: VThermSnapshot = self.vtherm.snapshot()
        self.comfort: ComfortResult | None = None
        self.dormant_reason: str | None = None
        self.last_evaluated: datetime | None = None
        self.last_write: dict[str, Any] | None = None
        self.preset_entities_ok = True
        self.last_external_change_at: datetime | None = None
        self.last_external_change: dict[str, Any] | None = None
        self._outdoor_frozen_reported = False
        self._missing_presets_reported = False
        self.new_room = False
        self._resume_pending = False  # the pause just ended: re-apply the current schedule block once the room is in scope
        self._trm_effective: tuple[datetime, float | None, tuple] | None = None  # D88: (computed at, value), in memory only
        self._init_schedule()
        self._init_profile()
        self._init_source()
        self._init_learning()
        self._init_transfer()
        self._init_arrival()
        self._init_performance()

    # ------------------------------------------------------------- config access

    @property
    def entry_id(self) -> str:
        return self.entry.entry_id

    @property
    def room_name(self) -> str:
        return self.entry.data.get(CONF_ROOM_NAME) or self.vtherm.friendly_name

    def option(self, key: str, default: Any = None) -> Any:
        if key in self.entry.options:
            return self.entry.options[key]
        if key in self.entry.data:
            return self.entry.data[key]
        return TIER2_DEFAULTS.get(key, default)

    def const(self, key: str) -> Any:
        """Tier 3 constant: the room's own value where the room settings have one (D85), else the house value
        (`hearth: advanced:` overrides, then DEFAULTS)."""
        if key in ROOM_CONST_OPTIONS and (own := self.entry.options.get(key)) not in (None, ""):
            try:
                return float(own)
            except (TypeError, ValueError):
                pass
        return self.hass.data[DOMAIN]["defaults"][key]

    @property
    def weather_entity_id(self) -> str | None:
        return self.hass.data[DOMAIN]["resolve_weather"](self.option(CONF_WEATHER))

    @property
    def affected_presets(self) -> list[str]:
        presets = self.option(CONF_AFFECTED_PRESETS) or [PRESET_COMFORT]
        return [p for p in presets if p in (PRESET_COMFORT, PRESET_BOOST)]

    @property
    def band(self) -> tuple[float, float]:
        lo = float(self.option(CONF_BAND_MIN))
        hi = float(self.option(CONF_BAND_MAX))
        return (lo, hi) if lo <= hi else (hi, hi)

    def switch(self, key: str) -> bool:
        return bool(self.settings.get(key, SWITCH_DEFAULTS[key]))

    def number(self, key: str) -> float:
        return float(self.settings.get(key, NUMBER_DEFAULTS[key]))

    @property
    def global_active(self) -> bool:
        return bool(self.hass.data[DOMAIN]["global"].active)

    @property
    def global_paused(self) -> bool:
        return bool(self.hass.data[DOMAIN]["global"].paused)

    @property
    def observing(self) -> bool:
        """D49: the room learns but Hearth writes nothing to it."""
        return self.switch(SWITCH_OBSERVE)

    def wants(self, key: str) -> bool:
        """The mechanism switch as configured, whether or not observing is holding it back (for showing what Hearth would do)."""
        return self.global_active and self.switch(key)

    def enabled(self, key: str) -> bool:
        """The mechanism may act: its switch is on, Hearth is active, and the room is not observe-only (D49)."""
        return self.wants(key) and (key == SWITCH_OBSERVE or not self.observing)

    async def async_set_setting(self, key: str, value: Any) -> None:
        self.settings[key] = value
        self._schedule_save()
        if key == SWITCH_OBSERVE:
            await self._store.async_save(self._data_to_save())  # going live or stepping back is not left to the 30 s save
            self._diagnostic(
                "observe", "Observe only: Hearth writes nothing to this room" if value else "Observe off: Hearth is in control of this room"
            )
        await self.async_evaluate("setting")
        if key in (SWITCH_SCHEDULE, SWITCH_OBSERVE):
            await self._reconcile_peers()  # rooms sharing a Scheduler source depend on these switches

    # ------------------------------------------------------------- lifecycle

    async def async_setup(self) -> None:
        await self._async_load()
        if self.new_room:
            self._diagnostic(
                "observe", "New room: observing only, so it learns before Hearth controls it. Turn the Observe switch off to go live"
            )
            self._schedule_save()
        self.hass.data[DOMAIN]["forecast"].subscribe(self.weather_entity_id)
        await self._async_seed_if_needed()
        self._arm_startup_grace()
        self._unsubs.append(async_track_state_change_event(self.hass, [self.vtherm.entity_id], self._on_vtherm_event))
        if outdoor := self.option(CONF_OUTDOOR_SENSOR):
            self._unsubs.append(async_track_state_change_event(self.hass, [outdoor], self._on_outdoor_event))
        poll = timedelta(minutes=float(self.const("poll_interval_min")))
        self._unsubs.append(async_track_time_interval(self.hass, self._on_tick, poll, cancel_on_shutdown=True))
        roll = parse_hhmm(self.const("daily_recompute_time"), "00:10")
        self._unsubs.append(self._track_time(self._on_tick, roll.hour, roll.minute, 0))
        self._register_time_triggers()
        self._subscribe_sources()
        await self.async_evaluate("setup")
        self.ready = True
        await self._reconcile_peers()

    def _arm_startup_grace(self) -> None:
        """D55: while Home Assistant is starting, and for `startup_grace_s` after it has started, VTherm changes are
        restores. A reload on a running system gets no window: only the not-ready rule applies then."""
        if self.hass.state is CoreState.running:
            self._startup_grace_until = None
            return
        grace = timedelta(seconds=float(self.const("startup_grace_s")))
        self._startup_grace_until = dt_util.utcnow() + timedelta(days=1)  # until HA reports started
        fired = False

        @callback
        def _on_started(_event) -> None:
            nonlocal fired
            fired = True
            self._startup_grace_until = dt_util.utcnow() + grace

        unsub = self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, _on_started)

        def _cancel() -> None:
            if not fired:
                unsub()

        self._unsubs.append(_cancel)

    def _register_time_triggers(self) -> None:
        """Exact-time triggers for decision times, plus forecast prefetch 15 min before each."""
        lead = timedelta(minutes=float(self.const("forecast_prefetch_lead_min")))
        decision_times = [
            parse_hhmm(self.option(CONF_SKIP_DECISION_TIME), TIER2_DEFAULTS[CONF_SKIP_DECISION_TIME]),
            parse_hhmm(self.option(CONF_BEDTIME_DECISION_TIME), TIER2_DEFAULTS[CONF_BEDTIME_DECISION_TIME]),
        ]
        other_times = [
            parse_hhmm(self.option(CONF_SKIP_END_TIME), TIER2_DEFAULTS[CONF_SKIP_END_TIME]),
            parse_hhmm(self.const("skip_recheck_time"), "11:00"),
            parse_hhmm(self.const("setback_restore_time"), "09:00"),
            parse_hhmm(self.const("skip_preview_time"), "21:00"),
        ]
        for t in decision_times + other_times:
            self._unsubs.append(async_track_time_change(self.hass, self._on_tick, hour=t.hour, minute=t.minute, second=5))
        for t in decision_times:
            prefetch = (datetime.combine(datetime(2000, 1, 1), t) - lead).time()
            self._unsubs.append(async_track_time_change(self.hass, self._on_prefetch, hour=prefetch.hour, minute=prefetch.minute, second=0))
        self._unsubs.append(self.hass.data[DOMAIN]["forecast"].add_listener(self._on_forecast_update))

    def _track_time(self, action, hour: int, minute: int, second: int) -> CALLBACK_TYPE:
        return async_track_time_change(self.hass, action, hour=hour, minute=minute, second=second)

    @callback
    def _on_prefetch(self, _now) -> None:
        self.hass.async_create_task(self._async_prefetch())

    async def _async_prefetch(self) -> None:
        await self.hass.data[DOMAIN]["forecast"].async_refresh(self.weather_entity_id)
        await self.async_evaluate("prefetch")

    @callback
    def _on_forecast_update(self) -> None:
        self.hass.async_create_task(self.async_evaluate("forecast"))

    async def async_unload(self, *, restore_night: bool = False) -> None:
        """`restore_night` is for a room that is being disabled (D78, owner ruling 2026-12-07); a reload keeps the profile."""
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        self._stop_schedule_timer()
        self._stop_driver_timer()
        self._cancel_coalesce_timer()
        self._no_retry = True
        self._cancel_write_retry()
        if restore_night:
            await self.async_restore_night_on_leaving(dt_util.utcnow(), "disabled")
        await self.async_source_unload()
        self.clear_profile_issues()
        await self._store.async_save(self._data_to_save())

    # ------------------------------------------------------------- persistence

    async def _async_load(self) -> None:
        stored = await self._store.async_load()
        # D49: a room with nothing stored yet is new and starts observing. Every store written before 0.7.0 has its
        # settings (possibly empty), so an upgrade leaves a live room live.
        self.new_room = stored is None or "settings" not in stored
        data = stored or {}
        self.settings = dict(data["settings"]) if not self.new_room else {SWITCH_OBSERVE: True}
        self.running_mean = RunningMeanState.from_dict(data.get("running_mean"))
        self.tracker = RunningMeanTracker(self.running_mean, alpha=float(self.const("alpha")))
        self.write_log = WriteLog.from_list(data.get("write_log"), int(self.const("write_log_len")))
        self.last_written = {k: float(v) for k, v in data.get("last_written", {}).items()}
        self.last_outdoor_sample_at = _dt(data.get("last_outdoor_sample_at"))
        self.last_outdoor_seen_at = _dt(data.get("last_outdoor_seen_at"))
        self.last_outdoor = data.get("last_outdoor")
        self.mechanisms = dict(data.get("mechanisms", {}))
        self.last_external_change_at = _dt(data.get("last_external_change_at"))
        self.last_external_change = data.get("last_external_change")
        self._load_mechanisms()
        self._load_transfer_state(data.get("last_reset"))
        self.settings_loaded = True

    def _load_mechanisms(self) -> None:
        self._load_schedule_state()
        self._load_profile_state()
        self._load_source_state()
        self._load_learning_state()
        self._load_arrival_state()
        self._load_performance_state()

    def _dump_mechanisms(self) -> dict:
        self._dump_schedule_state()
        self._dump_profile_state()
        self._dump_source_state()
        self._dump_learning_state()
        self._dump_arrival_state()
        self._dump_performance_state()
        return dict(self.mechanisms)

    def _data_to_save(self) -> dict:
        return {
            "vtherm": self.vtherm.entity_id,
            "settings": self.settings,
            "running_mean": self.running_mean.to_dict(),
            "write_log": self.write_log.to_list(),
            "last_written": self.last_written,
            "last_outdoor_sample_at": _iso(self.last_outdoor_sample_at),
            "last_outdoor_seen_at": _iso(self.last_outdoor_seen_at),
            "last_outdoor": self.last_outdoor,
            "mechanisms": self._dump_mechanisms(),
            "last_external_change_at": _iso(self.last_external_change_at),
            "last_external_change": self.last_external_change,
            "last_reset": self.last_reset,
        }

    def _schedule_save(self) -> None:
        # VTherm entities are chatty; coalesce saves so the store is not rewritten on every attribute change.
        self._store.async_delay_save(self._data_to_save, 30)

    # ------------------------------------------------------------- inputs

    def outdoor_temperature(self, snap: VThermSnapshot | None = None) -> float | None:
        """Outdoor temperature from the configured override sensor, else the VTherm's own."""
        if entity_id := self.option(CONF_OUTDOOR_SENSOR):
            state = self.hass.states.get(entity_id)
            if state is not None:
                try:
                    return float(state.state)
                except (TypeError, ValueError):
                    return None
            return None
        snap = snap or self.snapshot
        return snap.outdoor_temp

    async def _async_seed_if_needed(self) -> None:
        if self.running_mean.t_rm is not None:
            return
        now = dt_util.utcnow()
        today = dt_util.as_local(now).date()
        means: list[float] = []
        if entity_id := self.option(CONF_OUTDOOR_SENSOR):
            means = await async_daily_means(self.hass, entity_id, int(self.const("seed_history_days")))
        current = self.outdoor_temperature()
        seed = seed_running_mean(means, float(self.const("alpha")), fallback=current)
        if seed is None:
            _LOGGER.info("%s: no outdoor reading yet, T_rm seeding deferred", self.room_name)
            return
        self.tracker.seed(float(seed), today, now.isoformat())
        source = "recorder" if means else "current"
        _LOGGER.info("%s: seeded running mean at %.2f C from %s", self.room_name, seed, source)
        self._diagnostic("seed", f"T_rm seeded at {seed:.2f} C from {source}")
        self._schedule_save()

    def _sample_outdoor(self, now: datetime) -> None:
        value = self.outdoor_temperature()
        if value is None:
            stale_after = timedelta(minutes=float(self.const("outdoor_stale_min")))
            if self.last_outdoor_seen_at is None or now - self.last_outdoor_seen_at > stale_after:
                if not self.running_mean.frozen:
                    self.tracker.freeze()
                if not self._outdoor_frozen_reported:
                    self._outdoor_frozen_reported = True
                    self._diagnostic("outdoor_unavailable", "Outdoor temperature unavailable; running mean frozen")
            return
        self.last_outdoor = value
        self.last_outdoor_seen_at = now
        self._outdoor_frozen_reported = False
        if self.running_mean.t_rm is None:
            self.tracker.seed(value, dt_util.as_local(now).date(), now.isoformat())
            self._diagnostic("seed", f"T_rm seeded at {value:.2f} C from current reading")
        interval = timedelta(minutes=float(self.const("outdoor_sample_interval_min")))
        if self.last_outdoor_sample_at is not None and now - self.last_outdoor_sample_at < interval:
            return
        self.last_outdoor_sample_at = now
        self.tracker.add_sample(value, dt_util.as_local(now).date())

    def _maybe_roll(self, now: datetime) -> bool:
        local = dt_util.as_local(now)
        roll_at = parse_hhmm(self.const("daily_recompute_time"), "00:10")
        if local.time() < roll_at:
            return False
        return self.tracker.roll(local.date())

    @property
    def seed_hold_active(self) -> bool:
        seeded = _dt(self.running_mean.seeded_at)
        if seeded is None:
            return True
        return dt_util.utcnow() - seeded < timedelta(hours=float(self.const("seed_hold_hours")))

    # ------------------------------------------------------------- events

    @callback
    def _on_tick(self, _now) -> None:
        self.hass.async_create_task(self.async_evaluate("tick"))

    @callback
    def _on_outdoor_event(self, _event: Event[EventStateChangedData]) -> None:
        self.hass.async_create_task(self.async_evaluate("outdoor"))

    @callback
    def _on_vtherm_event(self, event: Event[EventStateChangedData]) -> None:
        old = event.data.get("old_state")
        new = event.data.get("new_state")
        self._on_vtherm_change(old, new)
        self.hass.async_create_task(self.async_evaluate("vtherm"))

    # ------------------------------------------------------------- evaluate

    async def async_evaluate(self, reason: str = "manual", *, force_write: bool = False) -> None:
        """Recompute everything from state and apply any writes that are due."""
        if self._evaluating:
            self._pending_evaluate = True
            return
        self._evaluating = True
        try:
            await self._async_evaluate(reason, force_write)
        finally:
            self._evaluating = False
        if self._pending_evaluate:
            self._pending_evaluate = False
            await self.async_evaluate("pending")

    async def _async_evaluate(self, reason: str, force_write: bool) -> None:
        now = dt_util.utcnow()
        self._eval_write_failed = False
        self.snapshot = self.vtherm.snapshot()
        self._sample_outdoor(now)
        self._maybe_roll(now)
        self._maybe_restore_boost_temp(now)  # a boost restore that failed (D82) is due again; otherwise nothing until the boost ends
        self._update_dormant()
        self._handle_resume()
        await self._reconcile_source(now)
        await self._reconcile_profile(now)
        await self._evaluate_adaptive(now, force_write)
        await self._evaluate_mechanisms(now, reason)
        if not self._eval_write_failed:
            self._retry_attempt = 0  # everything owed went through (or nothing was): the next failure starts the backoff afresh
        self.last_evaluated = now
        self._schedule_save()
        async_dispatcher_send(self.hass, SIGNAL_ROOM_UPDATE, self.entry_id)

    async def _evaluate_mechanisms(self, now: datetime, reason: str) -> None:
        await self._evaluate_drivers(now)  # D70, D79: whatever an arrival or a hold has started, the others stand aside for
        await self._evaluate_skip(now)
        await self._evaluate_setback(now)
        await self._evaluate_schedule(now)
        self._evaluate_performance(now)  # D89

    def _update_dormant(self) -> None:
        reason = self._compute_dormant()
        if self.dormant_reason == DORMANT_PAUSED and reason != DORMANT_PAUSED:
            self._resume_pending = True  # D46: leaving the pause is a fresh start, handled in _handle_resume
        if (reason is None) != (self.dormant_reason is None):
            self._mark_settle("dormant", dt_util.utcnow())  # D64: the room is about to be written to or let go
        self.dormant_reason = reason

    def _compute_dormant(self) -> str | None:
        if not self.global_active:
            return DORMANT_DISABLED  # hearth_active off wins over the pause: rooms are handed back
        if self.global_paused:
            return DORMANT_PAUSED
        reason = self.snapshot.dormant_reason
        if reason is not None:
            return reason
        # The preset numbers only matter for writing, so an observing room does not need them (D52).
        if self.observing or self.vtherm.has_preset_numbers(self.affected_presets):
            self._missing_presets_reported = False
            self._set_issue(ISSUE_NO_PRESET_ENTITIES, None)
            return None
        if not self._missing_presets_reported:
            self._missing_presets_reported = True
            self._diagnostic(
                "no_preset_entities",
                "VTherm preset temperature number entities not found. Untick 'use central configuration' "
                "for preset temperatures on this VTherm so it exposes number.<vtherm>_preset_comfort_temp.",
            )
        self._set_issue(ISSUE_NO_PRESET_ENTITIES, {"room": self.room_name, "vtherm": self.vtherm.entity_id})
        return DORMANT_NO_PRESET_ENTITIES

    def _handle_resume(self) -> None:
        """D46: the pause ended and the room is in scope again.

        Forget the stand-down and the "applied block" memory so this evaluation applies the CURRENT schedule block
        at once (the schedule's usual "a manual change stands until the next block" rule would otherwise keep
        whatever the occupancy automations set while Hearth was paused). Adaptive, skip, setback and preheat then
        follow their normal rules in the same evaluation. Other dormancy (a window, away...) is not a fresh start.
        """
        if not self._resume_pending or self.dormant:
            return
        self._resume_pending = False
        if self.standdown_active:
            self.standdown.clear()
        self.sched.pop("applied_key", None)
        if self.driving:
            # D71 (amends D46): an arrival preheat or a hold carries on through the pause ending; the schedule takes
            # over when its latch lets go or the hold ends
            self._diagnostic("resumed", "Pause ended: keeping the arrival preheat or hold until it ends")
            return
        self._diagnostic("resumed", "Pause ended: applying the current schedule block")

    @property
    def dormant(self) -> bool:
        return self.dormant_reason is not None

    def comfort_running_mean(self, now: datetime) -> float | None:
        """D88: the running mean the comfort offset uses: T_rm with today's outdoor so far blended in, refreshed every
        `trm_today_refresh_min` (and whenever T_rm itself moves) so the target does not chase each sample."""
        rm = self.running_mean
        cached = self._trm_effective
        refresh = timedelta(minutes=float(self.const("trm_today_refresh_min")))
        weight = float(self.const("trm_today_weight"))
        key = (rm.t_rm, rm.t_rm_day, weight)  # a new weight set on the Hearth device (D90) applies at once
        if cached is not None and now - cached[0] < refresh and cached[2] == key:
            return cached[1]
        cur = rm.current
        value = effective_running_mean(
            rm.t_rm,
            cur.mean if cur is not None else None,
            cur.count if cur is not None else 0,
            weight,
            int(self.const("trm_today_full_samples")),
        )
        self._trm_effective = (now, value, key)
        return value

    async def _evaluate_adaptive(self, now: datetime, force_write: bool) -> None:
        lo, hi = self.band
        hold = self.seed_hold_active or self.running_mean.frozen
        t_rm = self.comfort_running_mean(now)
        self.comfort = comfort_target(
            float(self.option(CONF_BASE_TEMP)),
            self.number(NUMBER_SLOPE),
            t_rm,
            float(self.const("t_ref")),
            lo,
            hi,
            self.number(NUMBER_MAX_OFFSET),
            float(self.const("quantise_step")),
            hold=hold,
            extra_offset=self.learned_target_offset(),
        )
        if not self.enabled(SWITCH_ADAPTIVE) or (self.dormant and not self.paused_driving) or (self.standdown_active and not self.paused_driving):
            return  # a paused room being warmed for an arrival or a hold still gets its preset temperature kept up to date (D70)
        for preset in self.affected_presets:
            base = float(self.option(CONF_BASE_TEMP)) if preset == PRESET_COMFORT else float(self.option(CONF_BOOST_BASE_TEMP))
            result = (
                self.comfort
                if preset == PRESET_COMFORT
                else comfort_target(
                    base,
                    self.number(NUMBER_SLOPE),
                    t_rm,
                    float(self.const("t_ref")),
                    lo,
                    hi,
                    self.number(NUMBER_MAX_OFFSET),
                    float(self.const("quantise_step")),
                    hold=hold,
                    extra_offset=self.learned_target_offset(),
                )
            )
            await self._maybe_write_preset_temp(preset, result.quantised, lo, hi, now, force_write)

    async def _maybe_write_preset_temp(self, preset: str, desired: float, lo: float, hi: float, now: datetime, force: bool) -> bool:
        """Write only when the desired quantised value changed since our last write (idempotent)."""
        current = self.vtherm.preset_temp(preset)
        if current is None:
            return False
        last = self.last_written.get(preset)
        if not force:
            if last is not None and abs(last - desired) < 0.01:
                return False  # nothing new to say; a manual edit since then stands
            if abs(current - desired) < 0.01:
                self.last_written[preset] = desired
                return False  # already there (restart, or someone set it for us)
        return await self.async_write_preset_temp(preset, desired, lo, hi, now, "adaptive")

    async def async_write_preset_temp(self, preset: str, value: float, lo: float, hi: float, now: datetime, reason: str) -> bool:
        """The single write path for preset temperatures.

        The write is logged before the call, because the VTherm's state change can reach `_on_vtherm_change` before the
        call returns and must be read as ours. If the call then fails the record is taken back (D82): it says Hearth
        wrote something it did not, and a later change by somebody else to the same value would pass for ours. Returns
        False when nothing was written; `_write_failure_transient` says whether it is worth trying again (the service
        raised) or not (refused: no entity, outside the band).
        """
        key = f"preset_temp:{preset}"
        record: WriteRecord | None = None
        self._write_failure_transient = False
        try:
            entity_id = self.vtherm.preset_number_entity(preset)
            if entity_id is None:
                raise ClampViolation(f"no number entity for preset {preset}")
            record = self.write_log.record(entity_id, value, now, reason)
            await self.vtherm.write_preset_temp(preset, value, lo, hi)
        except ClampViolation as err:
            self._take_back(record)
            _LOGGER.error("%s: write refused: %s", self.room_name, err)
            self._diagnostic("clamp_violation", str(err))
            return False
        except Exception as err:  # noqa: BLE001 - a failed service call must never take the controller down
            self._take_back(record)
            self._write_failure_transient = True
            self.note_write_failed(key, f"writing {preset}={value}", err)
            return False
        self.note_write_ok(key, f"writing {preset}={value}")
        self.last_written[preset] = value
        self.last_write = {"preset": preset, "value": value, "at": now.isoformat(), "reason": reason}
        _LOGGER.info("%s: wrote %s preset temp %.1f C (%s)", self.room_name, preset, value, reason)
        return True

    async def async_set_preset(self, preset: str, now: datetime, reason: str) -> bool:
        """The single write path for preset switches. Logged before the call and taken back if it fails (D82)."""
        record = self.write_log.record(self.vtherm.entity_id, preset, now, reason)
        try:
            await self.vtherm.set_preset(preset)
        except Exception as err:  # noqa: BLE001
            self._take_back(record)
            self.note_write_failed("preset", f"setting preset {preset}", err)
            return False
        self.note_write_ok("preset", f"setting preset {preset}")
        self.last_write = {"preset": preset, "value": preset, "at": now.isoformat(), "reason": reason}
        _LOGGER.info("%s: switched preset to %s (%s)", self.room_name, preset, reason)
        return True

    async def async_set_target(self, target: float, now: datetime, reason: str) -> bool:
        """Put a manual setpoint back (the room was found on preset none). Logged before the call, taken back if it fails (D82)."""
        record = self.write_log.record(self.vtherm.entity_id, target, now, reason)
        try:
            await self.vtherm.set_temperature(target)
        except Exception as err:  # noqa: BLE001
            self._take_back(record)
            self.note_write_failed("target", f"setting the target {target}", err)
            return False
        self.note_write_ok("target", f"setting the target {target}")
        self.last_write = {"preset": None, "value": target, "at": now.isoformat(), "reason": reason}
        _LOGGER.info("%s: set the target to %s (%s)", self.room_name, target, reason)
        return True

    async def async_set_hvac_mode(self, hvac_mode: str, now: datetime, reason: str) -> bool:
        """Turn the thermostat on or back off (an arrival or a hold). Logged before the call, taken back if it fails (D82)."""
        record = self.write_log.record(self.vtherm.entity_id, f"hvac_{hvac_mode}", now, reason)
        try:
            await self.vtherm.set_hvac_mode(hvac_mode)
        except Exception as err:  # noqa: BLE001
            self._take_back(record)
            self.note_write_failed("hvac_mode", f"turning the thermostat {hvac_mode}", err)
            return False
        self.note_write_ok("hvac_mode", f"turning the thermostat {hvac_mode}")
        return True

    # ------------------------------------------------------------- failed writes (D82)

    def _take_back(self, record: WriteRecord | None) -> None:
        if record is not None:
            self.write_log.discard(record)

    def note_write_failed(self, key: str, what: str, err: Exception | str | None = None) -> None:
        """A call to the outside world failed. The caller has left its own state saying the write is still owed; this logs
        it sparingly (the first failure, then at most once per `write_failure_log_min`) and arms the one short retry."""
        self._eval_write_failed = True
        now = dt_util.utcnow()
        verdict, failure = self._write_failures.failed(key, now, timedelta(minutes=float(self.const("write_failure_log_min"))))
        if verdict == LOG_FIRST:
            _LOGGER.warning("%s: %s failed, will try again: %s", self.room_name, what, err)
        elif verdict == LOG_AGAIN:
            _LOGGER.warning(
                "%s: %s is still failing (%d attempts since %s): %s",
                self.room_name,
                what,
                failure.count,
                dt_util.as_local(failure.first_at).strftime("%H:%M"),
                err,
            )
        else:
            _LOGGER.debug("%s: %s failed again (%d attempts): %s", self.room_name, what, failure.count, err)
        self._arm_write_retry()

    def note_write_ok(self, key: str, what: str) -> None:
        """A write went through. If it had been failing, say so once."""
        if (failure := self._write_failures.succeeded(key)) is not None:
            _LOGGER.info("%s: %s went through after %d failed attempts", self.room_name, what, failure.count)

    def _arm_write_retry(self) -> None:
        """One re-evaluation after a short delay, never more than one pending. It is the periodic tick's job to carry on
        after that, so a write that keeps failing costs one evaluation per delay (30 s, doubling to the poll interval)."""
        if self._retry_unsub is not None or self._no_retry:
            return
        base = float(self.const("write_retry_s"))
        cap = float(self.const("poll_interval_min")) * 60
        delay = retry_delay(self._retry_attempt, base, cap)
        self._retry_attempt += 1
        self._retry_unsub = async_call_later(self.hass, delay, self._on_write_retry)

    def _cancel_write_retry(self) -> None:
        if self._retry_unsub is not None:
            self._retry_unsub()
            self._retry_unsub = None

    @callback
    def _on_write_retry(self, _now) -> None:
        self._retry_unsub = None
        self.hass.async_create_task(self.async_evaluate("write_retry"))

    # ------------------------------------------------------------- services

    # ------------------------------------------------------------- diagnostics

    def _diagnostic(self, kind: str, message: str) -> None:
        _LOGGER.info("%s: [%s] %s", self.room_name, kind, message)
        self.hass.bus.async_fire(
            EVENT_DIAGNOSTIC,
            {"entry_id": self.entry_id, "room": self.room_name, "vtherm": self.vtherm.entity_id, "kind": kind, "message": message},
        )

    def diagnostics(self) -> dict:
        return {
            "room": self.room_name,
            "vtherm": self.vtherm.entity_id,
            "dormant_reason": self.dormant_reason,
            "global_paused": self.global_paused,
            "settings": self.settings,
            "running_mean": self.running_mean.to_dict(),
            "comfort": self.comfort.__dict__ if self.comfort else None,
            "last_written": self.last_written,
            "last_write": self.last_write,
            "write_log": self.write_log.to_list()[-20:],
            "writes_owed": self._write_failures.to_dict(),
            "mechanisms": self._dump_mechanisms(),
            "last_external_change": self.last_external_change,
            "forecast_fresh": self.forecast_fresh(dt_util.utcnow()),
            "standdown": self.standdown.to_dict(),
            "ledger": self.ledger.to_dict(),
            "scheduler_source": self.source_diagnostics(),
            "profile": self.profile_diagnostics(),
            "last_reset": self.last_reset,
        }


async def async_restore_night_on_removal(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """A room was removed (owner ruling 2026-12-07): put its profile's night temperature back.

    Home Assistant unloads the entry first, then deletes it, then calls `async_remove_entry`, so by now the room is gone
    and only its store remains. A short-lived room is built from the store to apply the same rule a live room does.
    """
    if DOMAIN not in hass.data or entry.entry_id in hass.data[DOMAIN]["rooms"]:
        return
    room = HearthRoom(hass, entry)
    room._no_retry = True  # short-lived: a failed write is logged, not retried
    await room._async_load()
    if room._profile_state().get("night") is None:
        return
    await room.async_restore_night_on_leaving(dt_util.utcnow(), "removed")
    await room._store.async_save(room._data_to_save())


def _dt(value: str | None) -> datetime | None:
    if not value:
        return None
    parsed = dt_util.parse_datetime(value)
    if parsed is not None and parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt_util.UTC)
    return parsed


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None
