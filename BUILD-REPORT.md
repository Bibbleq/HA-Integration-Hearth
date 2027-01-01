# Hearth - build report

Built 2026-09-19 from the design spec (draft 1.0, August 2026). All four phases are implemented and
pushed to `main`, each as its own commit. CI (GitHub Actions) runs pytest on Home Assistant 2026.9.3 /
Python 3.14, hassfest, and HACS validation.

| Check | State |
|---|---|
| pytest (859 tests at 0.8.4) | green locally; CI to confirm |
| hassfest | green |
| HACS validation | strict since the repo went public (see D18) |

## What is done

**Phase 1, adaptive comfort offset (on by default).** EN 16798 running mean from outdoor samples every
15 min, daily roll at 00:10 with restart catch-up, seeding from recorder statistics / history / current
reading with a 48 h hold, comfort target with slope, reference, max-offset cap and hard band clamp,
quantised to 0.5 C within the band, written to `number.<vtherm>_preset_comfort_temp` only when the
quantised value changes since Hearth's last write. Boost optional as a second affected preset.

**Phase 2, forecast skip and setback depth (off by default).** Shared forecast manager (hourly + daily
via `weather.get_forecasts`, on start, hourly, 15 min before decision times, persisted, 3 h staleness).
Skip decision at the configured time with indoor floor, solar discount, optional T_rm-derived threshold and
hourly mode, late-decision window, eco preset switch, per-tick abort supervision (floor, manual change,
dormant, 11:00 forecast shortfall), restore at skip end. Continuous preview sensor. Bedtime setback
decision from tomorrow's 06:00-09:00 forecast, eco raised under a ceiling of band_max and the comfort
target, restored at 09:00 unless edited.

**Phase 3, warm-by schedule and learned preheat (off by default).** Per-room weekly schedule in the config
entry, `hearth.set_schedule` with validation, block application once per instance with exact one-shot
timers, manual changes standing until the next block, restart never re-firing. Preheat plan per tick from
the learned warming rate (own computation from `current_temperature` during clean heating runs, least-squares
fit of `a - b * (T_target - T_out)`, clamped; 1.0 C/h below two runs, the median of the runs until five, D68), safety factor, max
preheat cap, solar discount, early preset switch. Skip and schedule interplay (skippable blocks deferred,
non-skippable block ends a skip, restore to the schedule's preset).

**Phase 4, override detection, stand-down and ledger (off by default, record-only).** Detection of preset,
manual-setpoint and preset-temp changes not in Hearth's write log; stand-down to the next block or 180 min;
ledger with the four attribution buckets, weights, exclusions (dormant, stale forecast during skips, storms,
unaffected presets), exponentially decayed means with evidence counts; `hearth.reset_learning`;
`hearth.override`. Application behind the separate `apply_learned_corrections` switch: bounded target
correction through the same clamps, skip-threshold offset, safety-factor multiplier.

**Cross-cutting.** Global `switch.hearth_active`, per-mechanism switches, five Tier 1 numbers, Tier 2
config/options flow, Tier 3 `DEFAULTS` dict with `hearth: advanced:` YAML overrides, dormant binary
sensor with reason, `hearth_diagnostic` events, config-entry diagnostics download, README, DECISIONS.md.

## What is untested

Everything below has unit or HA-harness coverage against a simulated VTherm, but has never run against a
real Versatile Thermostat or a real weather integration:

- **VTherm attribute layout in the wild.** The adapter reads the nested `specific_states`, `window_manager`,
  `safety_manager`, `power_manager` and `presence_manager` blocks (verified in VTherm 10.4 source) with a
  root-level fallback. The simulated entity in tests uses that layout; a different VTherm release could move
  a key.
- **Preset number entity resolution** through the entity registry (tests use the naming fallback because the
  simulated numbers have no registry entries).
- **Recorder seeding** (`seed.py`): the statistics and history calls are exercised only by the fallback path
  in tests. If the outdoor sensor has no long-term statistics, the history path runs; if that fails too,
  seeding uses the current reading.
- **`weather.get_forecasts` response shapes** from real providers (Met Office, OpenWeatherMap...). The
  normaliser tolerates missing `templow`/`condition` and ISO or datetime `datetime` values.
- **VTherm's reaction to manual setpoints**: the detector assumes a manual `climate.set_temperature`
  surfaces as preset `none` plus a target change (VTherm's documented behaviour).
- **Long-running timing**: DST transitions for schedule blocks are unit-tested in the core; the
  `async_track_time_change` triggers rely on HA's local-time handling.
- **Learning application** has synthetic-ledger tests only; real ledgers take weeks to accumulate.
- Tier 3 YAML overrides are parsed and type-coerced but only the defaults are exercised end to end.

## What to verify on the live HA first

1. **Preset temperature numbers exist per VTherm.** For each room you want Hearth to drive, the VTherm must
   expose `number.<vtherm>_preset_comfort_temp` (and `_eco_temp` for setback). On the current estate preset
   temps inherit from the central configuration, so untick that per VTherm. Until then the room shows
   `binary_sensor.hearth_<room>_dormant` on with reason `no_preset_entities`.
2. **Outdoor temperature source.** Check `sensor.hearth_<room>_running_mean_outdoor` attributes:
   `outdoor_source` and `last_outdoor`. If the VTherm has no outdoor sensor configured, set the outdoor
   sensor override in the room options (this also enables recorder seeding).
3. **Seeding and the 48 h hold.** After install the comfort target sensor shows `held: true` for 48 h and
   no write happens. Confirm `sensor.hearth_<room>_comfort_target` attributes look sane (offset, band) before
   the hold ends. `hearth.recompute` with `force: true` writes immediately if you want to see a write.
4. **First real write.** Watch the VTherm comfort number and the VTherm target after the first adaptive
   write; confirm VTherm picks up the number change without switching preset, and that the change shows in
   `sensor.hearth_<room>_comfort_target` under `last_write`.
5. **Dormant reasons.** Open a window, set presence away, set VTherm central mode to frost protection: the dormant sensor should follow
   with the right reason each time. If one does not, dump the VTherm's attributes and compare with D1.
6. **Forecast cache.** Set a weather entity, call `hearth.refresh_forecast`, and check
   `sensor.hearth_<room>_skip_status` attributes `forecast_fresh` and `forecast_fetched_at`, and the
   diagnostics download for the normalised cache (hourly count, daily highs, conditions).
7. **Chattiness.** The room store is written at most every 30 s while VTherm attributes change. Watch
   `.storage/hearth.room.*` size and consider recorder excludes for the Hearth diagnostic sensors if the
   attributes are noisy in history.
8. **Before phase 3 on a room**: either set the schedule with `hearth.set_schedule` and disable that room's HA
   Scheduler entries yourself, or (0.6.0) point the room at its Scheduler entities and let Hearth switch them off
   when the schedule switch goes on (Tado is already a flat-temperature actuator with no early start, so nothing
   to change there). Then check `sensor.hearth_<room>_next_block`.
9. **HACS install path**: add the repo in HACS as a custom repository (category Integration), or copy
   `custom_components/hearth` manually.

## Changes after the first build

- **0.8.4**: early arrivals, figures that leave out a paused house, and a longer limit for arrivals (D92-D95). Found on
  26 Dec 2026 with the house paused for a trip: the arrival-error sensors were judging blocks that started in an empty
  house, the rooms that had been arriving early before the trip had no way to shorten their leads, and an arrival planned
  from frost would have been held to the daily preheat limit.
  - D92: a room the preheat had at target before warm-by, by 5 minutes or more beyond the safety factor's margin, is an
    `early_arrival` entry in the preheat bucket (down, weight 0.5, in degrees at the pace the room warmed). It does not
    start the storm window. `early_7d` on the arrival-error sensor.
  - D93: a warm-by block that starts while the room is dormant is recorded with the reason and left out of the arrival
    error and overshoot sensors (`not_judged_7d`). A day with more than 12 hours dormant has no heating-per-degree-day
    figure.
  - D94: `arrival_max_preheat_min` (360), `number.hearth_longest_arrival_warm_up` on the Hearth device, is the limit for
    an arrival planned for its ETA and for a hold's warm-by, when it is longer than the room's longest preheat.
  - D95: late and early arrivals are learnt under a profile whose *Learn from manual changes* is off.
  - Tests: `tests/test_early_arrivals.py` (14) and 2 new in `tests/core/test_arrival.py`. The Scheduler fixture's rooms
    (`tests/test_profiles.py::live_room`) now start from a weekday: four tests written against the weekday schedule
    failed when run on a Saturday or Sunday, on `main` as well (the red CI run on the 0.8.3 merge, 12 Dec).
  - `requirements_test.txt` pins `habluetooth==7.3.0`: nothing held its version, habluetooth 10 dropped a function
    Home Assistant 2026.9.3's test fixtures patch, and every HA test failed in setup on CI.
  - To verify live, after the restart:
    1. `number.hearth_longest_arrival_warm_up` is on the Hearth device at 360, `source: default`.
    2. With the house still paused, a room's morning block adds a record with `dormant: paused` (in the room's
       diagnostics download) and `not_judged_7d` goes up by one; `blocks_7d` and the state do not move. The blocks already
       stored from the pause stay in `mean_7d` and `late_7d` until they are a week old.
    3. The day after a fully paused day, `sensor.hearth_<room>_heating_per_degree_day` is unknown and that day's entry
       in `days` has `dormant_min` near 1440 and `per_degree_day: null`.
    4. `hearth.expect_arrival` into the cold house: `binary_sensor.hearth_arrival_expected` shows the slow rooms
       (En Suite, Kitchen) starting earlier than their daily longest preheat would allow, none earlier than 360 minutes
       before the ETA.
    5. Back home, a room that reaches target well before its block (the Main Bedroom) shows `early_7d` counting up and,
       with override learning on, `early_arrival` entries in its ledger; `sensor.hearth_<room>_learning_preheat_shortfall`
       moves down once there is enough evidence. With `apply_learned_corrections` on, `preheat_safety_factor` on the
       next-block sensor drops below 1.15 and the lead shortens.
    6. A late arrival with a holiday profile selected is `learned: true`, no longer `not_learned: learning_off`.
- **0.8.3**: the cold-morning setback is sized from each room's warming rate (D91, issue #19). A room with a learnt rate
  gets eco raised only when tomorrow's first warm-by could not otherwise be reached within its longest preheat, and only
  by the shortfall, rounded up to 0.5 C and held by `setback_max_raise` (default 2.0 C) and the eco ceiling. Rooms with no
  learnt rate keep the threshold and a fixed 1.0 C raise (`setback_fallback_raise`). `setback_reduction` is now
  `setback_max_raise` (the old YAML key still works, with a deprecation warning) and is `number.hearth_largest_setback_raise`
  on the Hearth device. Tests: `tests/test_sized_setback.py` (9) and 9 new in `tests/core/test_forecast.py`.
  - To verify live: at 21:30 on a cold night, a slow room (the Living Room) shows `reason: recovery_sized` on
    `sensor.hearth_<room>_setback_status` with `start_needed`, `eco_chosen` and `rate_used`, and its eco number is raised
    to `eco_chosen`; a fast room (Main Bedroom, Daniel's) shows `recovery_fits` and no eco write. At 09:00 eco goes back.
  - A room whose warm-up the maximum raise cannot cover shows `raise_limited: true`; if that is every cold night, raise
    `number.hearth_largest_setback_raise` or the longest preheat.
  - A room with no learnt rate yet shows `rate_basis: fallback` and the old reasons (`cold_morning`, `morning_mild`).
  - A weekend with no morning comfort block shows `no_warm_by_block`.
  - If `hearth: advanced:` still has `setback_reduction`, the log carries one deprecation warning at startup.
- **0.8.2**: preheat limits per room and performance figures (D84-D89, issues #12-#17). Found reviewing the 1-4 Dec 2026
  cold snap on the house: the Living Room's 07:00 warm-up held at the 120-minute limit on 4 Dec and arrived about 0.5 C short,
  nothing was learnt from it, and the comfort offset ran a day behind the weather.
  - D84 (#14): a refused entity write is not recorded as published, so the next update writes it again.
  - D85 (#12): *Longest preheat* and *Fastest warming rate* are per-room options; blank = the house value.
  - D86 (#16): the next-block sensor says "(capped)" and its attributes explain the lead.
  - D87 (#13): a warm-by block that starts 0.3 C or more short, with nobody reacting, is a `late_arrival` entry in the
    preheat bucket at weight 0.5; not when the start was capped (the limit was the cause).
  - D88 (#15): the comfort offset blends today's outdoor so far into T_rm, up to 0.4, refreshed two-hourly.
  - D89 (#17): sensors `arrival_error`, `overshoot`, `heat_loss_rate`, `heating_per_degree_day` per room.
  - D90: house values on the Hearth device: `number.hearth_longest_preheat`, `number.hearth_fastest_warming_rate`,
    `number.hearth_stand_down_length`, `number.hearth_today_s_outdoor_weight`, `switch.hearth_learn_from_automations`.
    Set there, they win over `hearth: advanced:`; only set values are stored. Tests: `tests/test_house_settings.py` (8).
  - Tests: `tests/test_preheat_and_performance.py` (19). `test_failed_writes.py::test_a_hold_put_back_that_fails_is_kept_and_retried`
    fails about one run in three under `-n auto` on 0.8.1 too (seen 2026-12-09); not changed here.
  - To verify live: after a cold night the Living Room's arrival record (`sensor.hearth_living_room_arrival_error`
    attribute `recent`) and, if the house limit is 180 (`hearth: advanced:`), no "(capped)" on its next block; the heat
    loss rate fills after the first night without heating; heating per degree-day after the first full day.
- **0.8.1**: a failed write is owed, not applied (D82), and Hearth entities publish only when something changed (D83). Found on
  the house on 2026-12-07: at start an automation set 13 thermostats' HVAC modes at once, Home Assistant's runaway-event guard
  tripped and refused events, Hearth's eco write to the Office raised, and the room's state said it had been applied.
  - Failed writes: every write Hearth makes that then records it as done now records it only after the call went through
    (preset, preset number, set_temperature, set_hvac_mode, the schedule's `applied_key`, arrival and hold start and
    put-back, a hold coming back from a window, the skip's start and end, the setback's decision and restore, the profile
    night temperature, the Scheduler switch-off at take-over and switch-on at hand-back, the boost restore). A write-log entry
    for a call that failed is taken back (`WriteLog.discard`), so a later change by somebody else is not read as Hearth's.
    One re-evaluation is armed `write_retry_s` (30 s, Tier 3) after a failure, never more than one per room, doubling while
    it keeps failing up to `poll_interval_min`, cancelled on unload. The log says the first failure, then at most once per
    `write_failure_log_min` (15), then the recovery. `diagnostics` gains `writes_owed`. Pure logic in `core/retry.py`.
  - Entities: `entity.PublishOnChange` (one mixin) compares what Home Assistant would write (sorted-key JSON, so `1`, `1.0`
    and `True` differ) and skips the write when it is the same. The house-level binary sensor, time-to-comfort-max sensor
    and the two global switches use it as the room entities do; they used to write on every update of every room. A room
    evaluation that changes nothing now writes no Hearth entity (measured 2 `state_reported` before, 0 after).
  - No self-sustaining evaluation was found (see D83); no coalescing was built.
  - Tests: `tests/test_failed_writes.py` (16), `tests/test_quiet_entities.py` (12), `tests/core/test_retry.py` (9) and one
    in `tests/core/test_override.py`. No existing test was changed.
  - Verify on the live system: on a quiet evening nothing in the log says a write failed; if Home Assistant ever logs the
    event-queue guard again, Hearth's log shows one "failed, will try again" line per failing write and one "went through"
    line after, and `hearth` diagnostics show `writes_owed` clearing.
- **0.8.0**: arrival preheat, holds, room profiles, time-to-comfort sensors and the schedule source option (D69 to D75, D78 to D80).
  - Time-to-comfort sensors (D69): `sensor.hearth_<room>_time_to_comfort` per room and `sensor.hearth_time_to_comfort_max`
    for the house. Calculation in `core.preheat.time_to_comfort`; kept up to date while the house is paused.
  - Parent context on every service call (D74): one helper, `hearth_call.async_call_service`; Hearth's own override
    classification (D47) is unchanged.
  - `schedule_source` room option (D75): `scheduler` (default, what existing rooms read as) or `explicit`. A
    scheduler-to-explicit change hands the Scheduler schedules back from the list Hearth took over.
  - Expected arrival (D70 to D73): `hearth.expect_arrival` / `hearth.cancel_arrival`; per-room `arrival_hold_min`
    option (default 60); `binary_sensor.hearth_arrival_expected`; `arrival_eta`, `arrival_start`, `arrival_latched` on
    `next_block`; `arrival_preheat` on the dormant sensor; `hearth_arrival_expired` (`last: true` on the final room).
    D46 is amended: a room with an arrival latch keeps it when the pause ends. Planning in `core.arrival`, glue in
    `mech_arrival.py`.
  - Holds and the missed block (D79, D80): `hearth.hold` / `hearth.clear_hold`, `hearth_hold_ended`, `hold` and
    `missed_block` on `next_block`. Planning in `core.hold` and `core.missed`, glue in `mech_hold.py`.
  - Verify on the live system:
    1. `sensor.hearth_<room>_time_to_comfort` reads a sane number for each room (compare with `sensor.hearth_<room>_warming_rate`
       and the room's deficit), and `sensor.hearth_time_to_comfort_max` names the slowest live room. Turn the pause on
       and check both keep moving as the rooms cool.
    2. A Hearth write shows a context with a `parent_id` in the logbook / event data (for instance a preset change
       made at a block boundary), and the following VTherm state change is not read as an override.
    3. Open the room options: *Schedule source* is *Scheduler schedules* for every existing room, and saving the form
       unchanged changes no option.
    4. Pause the house, call `hearth.expect_arrival` with an ETA a few hours out and check each room's `arrival_start`
       differs by its own lead, then wait for one room to start: preset set, `arrival preheat since HH:MM` on
       `next_block`, `binary_sensor.hearth_arrival_expected` on. Unpause and check the room keeps its preset.
    5. Call `hearth.cancel_arrival` and check started rooms return to eco and `hearth_arrival_expired` fires with
       `last: true` once.
    6. `hearth.hold` on one room for 30 minutes in a paused house: preset written, `hold` attribute set; wait for
       the end and check it goes back and `hearth_hold_ended` fires.
    7. Save the room options form unchanged: `arrival_hold_min` reads 60 and nothing else changes.

  - Room profiles (D78): one config subentry per profile on the room's entry (name, Scheduler schedules, optional night
    temperature, learn from manual changes and forecast skip, both off by default), switched by
    `select.hearth_<room>_profile`. The room follows the selected profile's schedules (`source_ids`), keeps every
    schedule it knows switched off, hands a profile-only schedule back on only if it found it on, writes the night
    temperature to eco and restores it only if unchanged (D61), and learns and skips only if the profile says so. The
    three Scheduler checks run for every profile and raise repairs (`profile_day_conflict`, `profile_shared_source`,
    `profile_unsupported_action`). New: `mech_profile.py`, `core/profile.py`, `select.py`.
  - Verify on the live system (profiles):
    1. On the Office entry add a *Guests* profile (`switch.schedule_office_guests`, night temperature 18, learning off).
       The form saves and the room reloads once; `select.hearth_office_profile` offers *Normal* and *Guests*.
    2. With the room live, `switch.schedule_office_guests` is off after the reload (Hearth keeps it off). Select *Guests*:
       the Office applies the guests schedule's current block, eco becomes 18, and the weekday and weekend schedules are
       still off. Select *Normal*: eco returns to its old value and the normal block is applied.
    3. Turn a schedule on by hand while Hearth drives the room: it is switched off again within seconds.
    4. Restart Home Assistant with *Guests* selected: the select still reads *Guests* and the room follows its schedule.
    5. Unload the Hearth entry: the weekday and weekend schedules come back on and the guests schedule stays off.

  - Review fixes on the 0.8 branch (no version bump):
    - A profile that ends while the cold-morning setback is active now gives eco back: the night temperature is judged on
      eco as it was before the setback raised it, so the setback is ended first and eco returns to the normal value
      instead of staying at the profile's (`mech_profile._reconcile_night`; D78).
    - The night temperature goes back when the profile ends in a paused house, as the spec says, not when somebody comes
      home; a profile still on writes nothing to a paused room (D78).
    - A room that takes over after a reload no longer stays on the Scheduler's preset: the unloaded room's hand-back
      switches the normal schedules on and the Scheduler fires its slot, so a source found on at take-over forgets the
      applied block and the profile's block (or the hold or arrival under it) is put back (`mech_source._take_over`; D48).
    - A started hold or arrival latch is put back when the Scheduler or a VTherm restore writes over it, not just the
      schedule's own block: `request_reapply` now also asks the driver (`mech_hold._reassert_driven_preset`). A person's
      change still ends the hold or latch and is not fought (D47). Tests: `FakeScheduler.fire_on_enable` plays the real
      Scheduler firing its slot when switched on.
    - A re-sent ETA no longer starts the arrival preheat again over a person's change: the room remembers the override for
      as long as the arrival is live (`mech_arrival._drop_arrival_latch`, `_evaluate_arrival`; D71).
    - A started hold replaced by one that has not started yet, then cleared or run out in a paused house, now puts the room
      back and fires `hearth_arrival_expired`: the waiting hold carries the preset the room is still on
      (`mech_hold.async_service_hold`, `_end_hold`; D79).
    - Expiry or cancel of an arrival latch or a hold while the VTherm is unavailable or not ready no longer forgets it without
      restoring: it is kept, marked `ending` (persisted), and put back with its event once the VTherm is back
      (`mech_arrival._defer_put_back`, `mech_hold._end_hold`; D66, D71, D79).
    - The recorded target is now put back as well as the preset: a room found on a manual temperature (preset `none`) gets
      `none` and then `climate.set_temperature` to that target when an arrival or a hold ends (`mech_arrival._restore_driven`,
      `vtherm.set_temperature`, `room.async_set_target`); the VTherm following that write is not read as an override. A room
      found with no preset attribute is logged at debug (D71).
    - A hold that starts during an active forecast skip ends the skip, so the room is not left on the hold's preset when the
      hold ends and the skip's own end does not write the block's preset over an eco hold (`mech_hold._start_hold`; D79).
    - Tests strengthened: `test_a_hold_is_never_learnt_from` now runs in a live room with automations counted as people, so only
      Hearth recognising its own write explains the absence of a ledger entry; the restart mid-arrival and mid-hold cases now
      also run with a Scheduler source that fires its slot on hand-back, and with the VTherm not ready at the reload.
    - The profile subentry's Edit button now has a label (`config_subentries.profile.initiate_flow.reconfigure`, a key Home
      Assistant's schema supports, as core integrations such as Anthropic use it), in `strings.json` and `translations/en.json`.
  - Owner rulings (2026-12-07), no version bump:
    1. **Disabling or removing a room puts the profile's night temperature back** (D78, replaces "unload never restores
       eco"). Home Assistant sets `entry.disabled_by` before it unloads a disabled entry (`config_entries.async_set_disabled_by`
       then `async_reload`), so `__init__.async_unload_entry` passes `restore_night` to `HearthRoom.async_unload`; a removal
       unloads exactly like a reload and only afterwards, once the entry is deleted, calls `async_remove_entry`, so
       `room.async_restore_night_on_removal` builds a short-lived room from the saved store there. Both use
       `mech_profile.async_restore_night_on_leaving` (the `_reconcile_night` rule, setback ended first, dormancy ignored). A
       reload, options or subentry change and a Home Assistant stop do not restore. Eco unavailable at that moment: nothing is
       written and the record is kept in the store, so it goes back when the room next loads.
    2. **Hand-back hands back what the room was running** (D78). `mech_source._hand_back` uses `core.profile.handback_ids`:
       with a profile selected, the selected profile's schedules go on (only those Hearth holds off) and the room's own stay
       off; with Normal, unchanged. The handed-back ones are remembered (`profile.handed`) so a later take-over does not read
       them as found on. `async_remove_source_entry` does the same for a removed room. The reload test with `FakeScheduler`
       `fires` still ends on the profile's block (it now fires the profile's schedule).
    3. **Arrival turning an off thermostat on is a per-room option, default off** (`arrival_turn_on`, D70, D73). Off: the
       room is skipped and listed in the new `rooms_skipped` attribute (`core.arrival.off_thermostat_gate`,
       `mech_arrival._evaluate_arrival`, `binary_sensor.py`). `hearth.hold` shared the code that turned the thermostat on, so it
       follows the same option: in a paused house a hold on an off thermostat waits until somebody turns it on.
    4. **An open window ending an arrival warm-up is a per-room option, default off** (`arrival_window_ends`, D71).
       On: the latch ends and the room is put back as found (`reason: window`); it does not restart for the same arrival
       (`done_for`), and `overridden` is not set. Unavailable or not-ready VTherm never ends it (`core.arrival.window_ends_warmup`).
    5. **A person's change cancels a waiting hold** (D79, `core.hold.change_ends_hold`, `mech_arrival._on_driver_external_change`):
       `hearth_hold_ended` reason `override`; an automation's change does not.
    Existing tests changed: the two arrival tests and one hold test that turn an off thermostat on now set
    `arrival_turn_on` (the default changed); the profile reload test now fires the profile's schedule, since that is what
    the hand-back switches on; the options "preserves every existing option" test gained the two new options. New tests:
    `tests/core` (arrival, hold, profile) and the HA-level files for arrivals, holds, profiles and the options form.
- **0.7.5**: three faults from the night of 2026-10-25/26, the first morning on 0.7.4 (which otherwise held: one comfort
  write per preheat, no eco flaps, one warming run learnt per live room).
  - A VTherm reload mid-preheat (D66): `unavailable` and `is_ready: false` are transient dormancy. The preheat latch and
    a heating run hold through them, and for `reload_grace_s` (60) after the VTherm is back its user-less changes are
    restores (`startup`), not overrides. Main Bedroom 25 Oct 18:46: the central-config change reloaded every VTherm,
    Hearth wrote eco on the restore, VTherm put comfort back, stand-down until 20:15.
  - A person's stepped change is one override (D67): target changes by a person within `override_coalesce_s` (15) of
    each other fold into one ledger entry carrying the net change, one stand-down and one summary log line. Office 26 Oct
    09:22: a 21 -> 19 slider drag was learnt as -0.1 and restarted the stand-down 21 times. Dragging back onto the
    preset's own temperature is no longer mistaken for a VTherm reapply (D58 needs no user on the change).
  - The warming rate uses the evidence it has (D68): from two clean runs the median of the observed rates drives the
    preheat lead; the delta-aware fit still waits for five. `sensor.hearth_<room>_warming_rate` gains `basis`
    (`fit` / `median` / `default`) and `early_min_runs`. All three live rooms preheated on the 120-minute cap that
    morning with two to four runs of 1.2 to 2.6 C/h in hand.
  Verify after installing:
  1. `sensor.hearth_<room>_warming_rate` on the live rooms: state = the median of `recent_runs`, `basis: median`,
     `learned: true`; `sensor.hearth_<room>_next_block` estimates earlier than the 120-minute lead. Next morning each
     room reaches comfort closer to its warm-by time.
  2. Reload a live VTherm (or change the VT central configuration) during a preheat: the next-block sensor keeps
     "preheating since HH:MM", `sensor.hearth_<room>_stand_down` stays `none`, the VTherm's history shows no eco write,
     `recent_ignored_overrides` gains `startup` entries, and `warming_rate` `run_in_progress` stays true.
  3. Drag a live room's target down by a degree or more on the thermostat card: one `Standing down` line and one
     `Override recorded` line in the log, then `Override settled: temp -N.N C -> <bucket> (k steps over s s)` about
     15 s after the last step; the learning sensor for that bucket moves by the whole change; `stand_down`
     `last_override.steps` = k.

- **0.7.4**: four faults from the house on the weekend of 2026-10-24/25.
  - Preheat holds once started (D62). The plan's start moved later as the room warmed, so preheat fell back to eco and
    came back on (Living Room on 24 Oct: on 05:00, eco 05:13, on 05:51, eco 05:59, on 06:04, eco 06:17, on 06:18,
    eco 06:32, on 06:39; Main Bedroom on 25 Oct in eco 05:24-06:32). The flaps also discarded every warm-up as
    `block_ended`, which is why the live rooms had 0-2 learnt runs and the observing rooms 3-4. Latched, the warm-up is
    one run. The next-block sensor shows "preheating since HH:MM" instead of an estimate.
  - A boost ending close to a warm-by block hands over to it (D63): within `boost_end_bridge_min` (45) of the block the
    room goes to the block's preset, and a preheat running when the boost started carries on (Main Bedroom on 24 Oct:
    boost ended 06:28, eco until 07:00).
  - Settle window (D64): no ledger entry or boost pattern within `learning_settle_min` (10) of Hearth's own writes, a
    wake from dormancy, a preheat start or end, or a boost end; a boost still short of target is a preheat shortfall
    only once the warm-by time has passed. Both of the weekend's ledger entries were the house settling (Main Bedroom
    05:28 +2.0 preheat_shortfall, Living Room 13:14 -0.5 baseline_error).
  - Adaptive comfort sign (D65): offset = slope x (t_ref - t_rm), so a cold running mean raises comfort. At t_rm 7.5
    the target is 20.875, written as 21.0 (it was 20.0); at t_rm 0 it is capped at base +1.5 within the band.
  Verify after installing:
  1. Next morning, history of each live room's VTherm: one switch to comfort per warm-by block, no eco in between;
     `sensor.hearth_<room>_warming_rate` `evidence_count` up by one per clean warm-up.
  2. `sensor.hearth_<room>_comfort_target` attributes: `offset_requested` positive while `t_rm` is below 10.
  3. During a preheat: `sensor.hearth_<room>_next_block` reads "... preheating since HH:MM" and the time does not move.

- **0.7.3**: three gaps found on the Living Room on 2026-10-23. Schedule blocks are applied while the room is dormant
  for an open window (D57); a VTherm moving its target back to its preset's own temperature is not an override (D58);
  a bypassed window (`window_manager.is_window_bypass`) is not dormant (D59). New ignored-override reason
  `vtherm_reapply`. Verify on the live system:
  1. With a window/door open over a block boundary, `sensor.hearth_<room>_next_block` `applied_block` moves to the new
     block and the VTherm's `preset_mode` changes while its target stays on the window temperature; when the window
     closes the room is on the new block's preset.
  2. Closing a window, or reloading a VTherm's options, leaves `sensor.hearth_<room>_stand_down` at `none` and adds a
     `vtherm_reapply` entry to `recent_ignored_overrides`.
  3. `versatile_thermostat.set_window_bypass` on with the window open: `binary_sensor.hearth_<room>_dormant` goes off.

  Also in 0.7.3, boosts (D60): a VTherm timed preset (`versatile_thermostat.set_timed_preset`) stands Hearth down until
  the boost's own end time (cause `timed_preset`), the VTherm restoring the original preset afterwards is ignored
  (`boost_ended`) and hands the room straight back, and a person's boost is learnt by when it happened: in comfort at
  target it is a +0.5 C baseline/slope entry, still below target a `preheat_shortfall` entry, during or just after a skip
  a `skip_failure` entry, and in eco or frost it is recorded by day type and hour. Three boosts in the same hour on the
  same kind of day within 28 days raise `sensor.hearth_<room>_schedule_hint` (new) and a `schedule_hint` diagnostic;
  Hearth never edits the schedule. Verify:
  4. `versatile_thermostat.set_timed_preset` with `preset: boost`, `duration_minutes: 30` from the dashboard on a live
     room in comfort: the stand-down sensor shows cause `timed_preset` until the boost's end, `last_override` shows
     `kind: boost`; after 30 minutes the stand-down clears with a `boost_ended` ignored entry and no second stand-down.
  5. Check the person's `user_id` reaches the VTherm state written by the timed preset (otherwise boosts read as
     automation and are not learnt; look at `last_origin`).
  6. Boost the same room in an eco block at the same hour on three workdays: `schedule_hint` reads 1 with the slot.

  Also in 0.7.3, `hearth.boost` (D61): `minutes` (default 60), optional `temperature`, optional `source`
  (`person`, `dashboard`, `valve`, `voice` are a person's request; `automation` is not; default: a person when the call
  has a user). With a temperature it sets the room's boost preset number (clamped 10-25 C), runs the VTherm timed preset
  and puts the boost number back when the boost ends (also after a restart); the boost is learnt at its real size
  (temperature minus the original preset's), in either direction. Built for the Tado setpoint keeper to turn a knob
  turn into a room-sensor boost. Verify:
  7. `hearth.boost` with `temperature: 21.5`, `source: valve`, `minutes: 5` on a live room in comfort: the boost number
     reads 21.5 during the boost and its old value afterwards; `last_override` shows `magnitude: 1.0`.
- **0.7.2**: a restart no longer stands rooms down (D55), and unchanged entities are not rewritten (D56).
  A VTherm change out of an unavailable or initialising state (`is_ready` false), or any change without a person's
  context while Home Assistant is starting and for `startup_grace_s` (180) after it has started, is a restore: it is
  listed in `recent_ignored_overrides` with reason `startup` and Hearth puts its current block back. A person's change
  in that window still counts. Hearth entities now write state only when their state, icon or attributes change, and
  `skip_preview`'s `computed_at` moves only when the preview changes. Also fixes two tests 0.7.1 left failing on CI
  (a hard-coded version, and a run that ended on idle) and adds `tests/winsock.py` for local runs on Windows
  (`pytest -p tests.winsock`). Verify on the live system:
  1. Restart Home Assistant: no `sensor.hearth_<room>_stand_down` shows a cause afterwards; each shows a `startup`
     entry in `recent_ignored_overrides`.
  2. Change a live room's preset from the dashboard within three minutes of a restart: it still stands the room down
     with cause `manual_preset`.
  3. Watch a `sensor.hearth_<room>_*` entity in Developer Tools > States for a few minutes with nothing happening:
     its last-updated time no longer moves every 20 seconds.
- **0.7.1**: warming runs end when the room reaches target instead of when the valve reports idle (D54), so
  single-valve Tado rooms learn. New constants `learn_reach_tolerance` (0.1 C) and `learn_max_run_min` (240);
  new diagnostic kind `discarded_run` with the reason. No store change. Verify on the live system:
  1. After a comfort block's warm-up, `hearth_diagnostic` shows `learned_run` once the room sensor reaches target,
     even if the valve went idle first, and `evidence_count` on `sensor.hearth_<room>_warming_rate` goes up.
  2. A room whose block ends before it gets to target (Office before it joined the boiler circuit) shows
     `discarded_run` with `block_ended` and learns nothing.
  3. A door opened after the room reached target does not discard the run.
- **0.5.0**: a frost preset no longer makes a room dormant (only VTherm central frost protection does,
  D29), so schedules with frost blocks keep running; skips never start from frost; optional workday
  sensor for bank holidays (D30). Verify on the live system that `specific_states.last_central_mode`
  reads `Frost protection` when you set central frost, and that the workday sensor's `check_date`
  service answers for future dates.
- **0.7.0**: learnt values can be exported, imported and restored per room, and a reset is reversible
  (D39-D44). New actions `hearth.export_learning` (response data, `parts`), `hearth.import_learning` (`data`,
  `parts`; validates everything before applying) and `hearth.undo_reset`; `hearth.reset_learning` now stashes what
  it clears as `last_reset` in the room store (no store migration; 0.6.x stores load unchanged); `last_reset_at` and
  `last_reset_bucket` on the warming-rate and `learning_<bucket>` sensors and `room.last_reset` in the diagnostics
  download. Also fixes the Hearth actions disappearing after a reload of the only room. Tests: 435 (was 290).
  Verify on the live system:
  1. Developer Tools > Actions, YAML mode: `hearth.export_learning` with `vtherm_entity_id` returns the room's
     blob (`format`, `version`, `parts`) and with no room returns `rooms`; the response is readable and complete
     (a full ledger is tens of kilobytes, check the UI shows all of it).
  2. `reset_learning` with `bucket: warming_rate` on a room with runs, then `undo_reset`: `sensor.hearth_<room>_warming_rate`
     `evidence_count` and constants come back, and `last_reset_at` is set while stashed and empty afterwards.
  3. Restart Home Assistant between a reset and its undo: `last_reset_at` survives and the undo still works.
  4. Reload the integration (change an option on the only room) and check the actions are still listed.
  5. Import an export into a room after deleting and re-adding it: the warning about a different VTherm appears
     only when the VTherm entity differs, and the seed hold does not restart (`seed_hold_active` stays false).
  6. A deliberately broken `data` (wrong `version`, a bad second part) is refused with a readable message and the
     room is unchanged.
  7. The `script` example in the README with `persistent_notification.create`: check how long a real export is in
     a notification before relying on it as a backup.

  Also in 0.7.0, from the first live day of the Scheduler take-over (D45-D48): `switch.hearth_paused`, changes
  made by automations no longer learnt from, and a re-enabled Scheduler source switched off again. Verify:
  8. `switch.hearth_paused` on: every `binary_sensor.hearth_<room>_dormant` reads on with reason `paused`, nothing is
     written to VTherm, the owned Scheduler schedules stay off (check the Scheduler card), and it survives a restart.
     `switch.hearth_active` off while paused still switches the schedules back on.
  9. Home Mode automation, Away branch pauses, Home branch unpauses: on unpause every room whose schedule switch is on
     switches to the preset of its current block within seconds, even after a pre-arrival warm-up set comfort, and
     `hearth_diagnostic` shows kind `resumed`.
  10. Turn a Hearth-owned Scheduler schedule on by hand: it goes off again within a second, a `hearth_diagnostic` of
      kind `scheduler_source_reenabled` appears, the room is not stood down, nothing lands in the ledger (the
      stand-down sensor's `recent_ignored_overrides` shows `scheduler_source`) and Hearth's block is back. Do it with
      the pause on and off. If you can make `switch.turn_off` fail, the repair appears two minutes later.
  11. Change a preset from the dashboard (a person) and from an automation: the first stands the room down and lands in
      the ledger; the second stands it down (`cause` `automation_preset`, `last_origin` `automation`) but adds only an
      `automation` entry to `recent_ignored_overrides`. Check that a person's edit of a preset temperature number is
      still learnt (VTherm moves its own target afterwards without the person's context, which Hearth bridges via the
      number's own state; confirm on the live system).
  12. Check the context of the Scheduler's own preset writes: the grace window assumes they carry no user.

  Observe-only rooms (D49-D53):
  13. Upgrade: the Living Room and Office have `switch.hearth_<room>_observe` off and behave exactly as before. Add a
      new test room: it starts with observe on, and a restart keeps whichever state you left it in.
  14. Observing: change the room's adaptive slope, wait for a Scheduler preset change, and confirm nothing is written to
      VTherm (compare the comfort-target sensor, which still moves, with the preset number, which does not) and no
      stand-down or ledger entry appears; `last_external_change` is still set. The Scheduler schedules stay on.
  15. Leave an observing room for a few days on its Scheduler schedules: `evidence_count` on the warming-rate sensor
      grows from the runs the Scheduler's preset changes start (the first run after each comfort block must not be
      tainted by the change that began it; if runs never count, look at the order of the preset and heating events on
      the live VTherm).
  16. A VTherm with no preset numbers: observing shows no dormancy; switching observe off shows `no_preset_entities`
      and the Repair, and the Repair clears when the numbers exist.
  17. Switch observe off with the schedule switch on: the Scheduler schedules go off, the current block is applied, and
      `next_block` shows `observe_only: false`. Switch it back on: the schedules come back on.
- **0.6.1**: `hearth.reset_learning` with `bucket: warming_rate` clears the learned warming rate (D38). Use it
  after pointing a VTherm at a different temperature sensor.
- **0.6.0**: Scheduler entities as a room's schedule source, with automatic take-over and fallback
  (D31-D37). New Tier 2 options `scheduler_entity_ids`, `warm_by_presets`, `skippable_first_morning`; four
  Repairs (`scheduler_day_conflict`, `scheduler_shared_source`, `scheduler_unsupported_action`,
  `scheduler_source_enabled`); new `next_block` attributes. Tests: 289 (was 185): 62 new pure-core and 42 new
  HA-level. Verify on the live system:
  1. Set `scheduler_entity_ids` on one room to its `switch.schedule_*` entities (schedule switch still off) and
     read `sensor.hearth_<room>_next_block`: `schedule_source` is `scheduler`, `source_blocked_reason` is empty
     and the `schedule` attribute matches the Scheduler card, with the first morning block `skippable`. Check
     the weekend schedule also appears as `non_workday`.
  2. Real Scheduler attribute shape: confirm `actions` entries read `service` / `data.preset_mode` for these
     entities (the derivation also accepts `service_data`), and that a slot with a single-time `timeslots`
     string (no stop) behaves.
  3. Turn the room's schedule switch on: both source switches go off within a second and no Repair appears
     after two minutes. Turn it off: both come back on. Do the same with `switch.hearth_active`.
  4. Edit a slot in the Scheduler card while Hearth owns the room: the schedule updates without a reload and
     the sources stay off.
  5. A source that also targets a non-Hearth climate entity raises `scheduler_shared_source` and is left on.
  6. Restart Home Assistant with the schedule switch on: the sources are off again after startup, and a
     restart with Scheduler not yet loaded keeps using the last derived schedule.
  7. Removing the Hearth room (or unloading the integration) turns the source schedules back on.
  8. hassfest and HACS validation accept `scheduler` (a custom integration, not core) in `after_dependencies`.

## Known gaps and follow-ups

- The options flow does not edit the schedule (by design in v1); `hearth.set_schedule` and YAML are the
  editors. A schedule editor UI would be a later addition.
- `switch.hearth_active` belongs to the first-loaded config entry (D3).
- Repairs are raised only for the Scheduler source (0.6.0). Everything else is `hearth_diagnostic` events
  and log lines; a repair for the missing preset numbers would be a natural addition.
- Local development: HA 2026.9 needs Python 3.14.2. The core tests run under any Python 3.11+. A
  Python 3.13 venv with `pytest-homeassistant-custom-component==0.13.316` (HA 2026.2) was used for local
  runs during the build and behaved identically except for the lingering-timer check, which is stricter in
  2026.9 and is now handled.
