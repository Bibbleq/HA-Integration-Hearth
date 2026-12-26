# Hearth - build decisions

Decisions taken during the build where the design spec left a choice open,
needed an assumption, or where the implementation deviates from the spec.
Numbered in the order they were taken. Spec section references in brackets.

## D1. VTherm attribute names (spec 12.1)

Verified against Versatile Thermostat 10.4.0 (`custom_components/versatile_thermostat/base_thermostat.py`
and the feature managers). Hearth reads the climate entity's state attributes:

| Need | Attribute path | Values |
|---|---|---|
| Preset | `preset_mode` | `none`, `frost`, `eco`, `comfort`, `boost`, `safety`, `power`, `activity` |
| Indoor temp | `current_temperature` | float |
| Outdoor temp | `specific_states.ext_current_temperature` | float or None |
| Temperature slope | `specific_states.temperature_slope` | C/h, **only populated when VTherm's automatic window detection is configured** (it comes from the window auto-detect algorithm) |
| Window | `window_manager.window_state` | `on` / `off` (block only present when window detection is configured) |
| Safety | `safety_manager.safety_state` | `on` / `off` |
| Overpowering | `power_manager.overpowering_state` | `on` / `off` / `unknown` |
| Presence | `presence_manager.presence_state` | `on` / `off` / `home` / `not_home` |

The adapter (`vtherm.py`) reads each nested block and falls back to a root-level key of the same name, so
older VTherm layouts still work. A missing block reads as "not active".

Because `temperature_slope` is only available with window auto-detection on, **Hearth computes its own warming
rate from `current_temperature` samples during heating runs** (D12) rather than depending on that attribute. It
is still exposed in diagnostics when present.

VTherm events (`versatile_thermostat_preset_event` etc.) are not used; Hearth subscribes to state changes of
the climate entity, which carries everything needed and is version-stable.

## D2. Preset temperature entities

VTherm creates `number.<vtherm_slug>_preset_<preset>_temp` (unique_id `<device>_preset_<preset>_temp`) **only
when the VTherm does not inherit preset temperatures from the central configuration**. Hearth resolves them
through the entity registry (same config entry as the climate entity, unique_id suffix match) and falls back
to the naming convention. If the comfort number does not exist the room is dormant with reason
`no_preset_entities` and a diagnostic event fires. On the live estate this means unticking "use central
configuration" for preset temperatures on each VTherm Hearth should drive.

## D3. Global switch ownership

`switch.hearth_active` has to belong to some config entry. It is created by the first Hearth entry that loads
and its state lives in a separate store (`hearth.global`) so it survives that entry being removed. If the
owning entry is removed, the switch reappears under whichever entry loads first next time; the stored state
is unaffected.

## D4. Entity naming

Each room is an HA device named `Hearth <Room>`, entities use `has_entity_name`, so ids come out as
`sensor.hearth_living_room_running_mean_outdoor`, `switch.hearth_living_room_adaptive_comfort` and so on.
The spec's `sensor.<room>_...` shape would collide with VTherm's own per-room entities; the `hearth_`
namespace keeps them apart and groups them in the UI.

## D5. Tier 1 values persist in the room store, not RestoreEntity

Switches and numbers write their values into the room's `Store` and the controller reads them from there.
That keeps the controller usable before the entity platforms have loaded and makes the values part of the
diagnostics dump. Defaults: adaptive on, every other mechanism off, apply-learning off.

## D6. "Write only when the quantised value changes" means since Hearth's last write

The controller compares the desired quantised value against `last_written[preset]` (persisted). It writes when
that differs, or when there is no record yet and the entity does not already show the value. It does **not**
re-assert a value the user changed by hand: a manual edit of the comfort number stands until the computed
target moves. `hearth.recompute` with `force: true` re-asserts. This is what makes restart idempotent (spec 10)
and stops Hearth fighting manual changes before phase 4's stand-down exists.

## D7. Daily mean accumulator

Outdoor samples are taken every `outdoor_sample_interval_min` (15) from the controller tick. The tracker keeps
the current day's accumulator and one completed day; the roll at `daily_recompute_time` (00:10 local) folds the
completed day into T_rm exactly once. If HA was down across midnight the first tick after 00:10 rolls the
partial day that was captured. Days with no samples at all are not folded (T_rm holds).

## D8. Seeding

Seed from recorder long-term statistics (daily means) of the configured outdoor sensor, else raw history,
else the current reading. When the outdoor source is the VTherm attribute there is no entity to query, so it
seeds from the current reading. The 48 h hold (`seed_hold_hours`) applies in every case.

## D9. Boost as an affected preset

When boost is in the affected presets, its target is `base_boost_temp` (Tier 2, default 22.0) plus the same
adaptive offset, under the same clamps. Comfort-only remains the default.

## D10. Clamp rules for eco writes (setback depth)

`band_min`/`band_max` are the comfort clamps. Eco sits below `band_min` by design, so eco writes use the rule:
never below the eco value Hearth read before touching it, never above `band_max`, and never above the current
comfort target. The writer refuses anything else. No path writes outside `[band_min, band_max]` for comfort or
boost.

## D11. Weather entity default (spec 12.3)

Per room, optional. When empty, Hearth uses any other room's configured weather entity, else the first
`weather.*` entity in HA. So one configured room effectively sets the shared default.

## D12. Warming-rate learner input

Own computation from `current_temperature` sampled at each tick while `hvac_action == heating`, in an affected
preset, with the room in scope and no override. Runs shorter than 20 min or with a rise under 0.3 C are
discarded, as is any run touched by a window/safety/overpowering/away transition or a manual change.
Rate = rise / hours; delta = target - mean outdoor during the run. Fit is ordinary least squares with `b`
forced non-negative. Recorded in `WarmingModel`, capped at 30 runs.

## D13. Skip mechanism and HA Scheduler (spec 12.2)

Preset switch to eco, as preferred. HA Scheduler only fires at slot boundaries, so it does not re-assert
comfort mid-skip; when it does fire (e.g. a 16:00 comfort slot before a 16:30 skip end) Hearth sees an
external preset change, treats it as manual intervention and ends the skip without restoring. That is the
spec's "override logic takes over" behaviour and needs no temp-write fallback.

## D14. Decisions use catch-up windows

Decision times (skip 06:45, bedtime 21:30, preview 21:00, setback restore 09:00) are evaluated from state on
every tick with a "decided for date" marker, so a restart shortly after a decision time still makes the
decision. A missed skip or setback decision is made late only within `*_late_decision_window_min` (120 min);
after that the day is marked decided with reason `missed`.

## D15. Stand-down boundary without a Hearth schedule

Before phase 3 owns the schedule, there is no known next block, so a stand-down runs for the full
`standdown_timeout_min` (180). With the schedule switch on it ends at the next block or the timeout, whichever
is sooner.

## D16. Learning application (flag off)

When `apply_learning` is on: baseline and slope buckets add a bounded (+/- 1.0 C) correction into the adaptive
offset, which then goes through the same offset cap and band clamp as everything else; the skip bucket raises
the skip threshold by its bounded correction; the preheat bucket scales the safety factor by at most 25 %.
Corrections need 3+ decayed same-direction events and a mean pointing the same way. Nothing can escape
`band_min`/`band_max` because the writer refuses it.

## D17. CI Python

Home Assistant 2026.9.3 requires Python 3.14.2; CI uses `actions/setup-python` 3.14 with
`pytest-homeassistant-custom-component==0.13.366`. Core tests are Python 3.11+ and run without HA.

## D18. HACS validation

`hacs/action` fetches `manifest.json` and `hacs.json` anonymously from raw.githubusercontent.com, which
returns nothing for a private repository. While the repo was private the job ran with `continue-on-error`
and `ignore: brands`. Both were removed when the repo went public: the brand check is satisfied by the
local `custom_components/hearth/brand/` assets, and the topics check needs GitHub repository topics.

## D19. Licence and brand assets

MIT licence added (the spec did not name one; the HACS licence check needs a file). Simple generated brand
PNGs live in `custom_components/hearth/brand/` so HACS can show an icon without a brands-repo submission.

## D20. Skip preview is continuous

Rather than a single 21:00 computation, the preview is recomputed on every tick from the current cache: for
today until the decision time, then for tomorrow. The spec's "computed the prior evening, re-confirmed at
decision time" is a subset of that. Before the decision time, when today's forecast looks warm and the skip
switch is on, `skip_status` reads `preview`.

## D21. Setback restore rule

The eco preset is restored at `setback_restore_time` (09:00 next day). If the eco number no longer shows the
value Hearth wrote (someone edited it overnight) Hearth leaves it alone and records `left_as_is`.

## D22. Manual intervention during a skip

A preset change that Hearth's write log did not produce (within `write_match_window_s`) ends the skip with
`manual_intervention` and no restore. Every other abort restores the previous preset. Phase 4 builds
override detection on the same signal.

## D23. Schedule ownership and manual changes

With the schedule switch on, Hearth applies a block once per instance (keyed by its start time and
preset) and remembers which instance it applied. It never re-applies within the same block, so a manual
preset change stands until the next block boundary, and a restart never re-fires a block that was already
applied (or that a person has since changed). Exact timing comes from a one-shot timer armed for the next
block start or preheat start, with the 5 min tick as a safety net.

## D24. Preheat is a plan recomputed every tick

The next warm-by block within `preheat_lookahead_hours` (12) gets a plan: target = that preset's VTherm
number (minus `solar_gain_discount` on sunny mornings for solar rooms), deficit from the current indoor
temperature, outdoor from the hourly forecast an hour before warm-by (else the current reading), rate from
the learned model (D68: 1.0 C/h with fewer than two clean runs, the median of the runs until five, then the fit),
lead capped at `max_preheat_min`. When now passes the
planned start, the block's preset is applied early. Preheat requires the schedule switch; the plan and
estimate are always visible in `sensor.<room>_next_block` attributes, the state string only shows
"preheat est." when preheat is enabled.

## D25. Skip and schedule interplay

While a skip is active the schedule does not apply blocks. A non-skippable block with a non-eco preset
starting after the skip began ends the skip (`non_skippable_block`) and applies. When a skip ends for any
other reason with the schedule on, the restore target is the current block's preset rather than the preset
captured at skip start.

## D26. What counts as an override, and what stands the room down

Stand-down and the ledger sit behind the `override_learning` switch (phase 4 is off until enabled); the
`hearth.override` service stands a room down regardless. A change stands the room down when the room is in
scope (not dormant) and either the preset it left is an affected preset or it switched into one. Storm and
stale-forecast exclusions apply to the ledger only: the second change of an evening still stands the room
down, it just is not recorded. Changes while dormant (window open, frost, away...) do neither.

Three change kinds are detected from the climate entity's state: a preset switch Hearth did not make
(`preset`), a preset switch to `none` with a target change (`setpoint`, VTherm's manual-temperature
behaviour), and a target change within the same preset that does not match one of Hearth's own number
writes (`temp`, a hand edit of the preset number). From 0.7.0 only a person's change is also learnt from (D47).

## D27. Ledger magnitude for preset switches

A preset switch's magnitude is the difference between the two preset temperatures, which can be 5 C or more
and would swamp a mean correction. Ledger magnitudes are capped at twice `learning_target_bound` (2.0 C);
the raw value is kept in the stand-down sensor's `last_override` attribute.

## D28. Detection judges the new state

Override detection runs from the climate state-change listener before the controller re-evaluates, so it
snapshots the *new* state for dormancy and preset context rather than the last evaluated snapshot.

## D29. Frost is not dormancy; VTherm central frost is (supersedes the frost part of spec section 5)

The spec made any frost preset dormant. With Hearth owning the schedule that stalls it: the first frost
block Hearth applies would make the room dormant and no later block would ever apply. Agreed replacement:

1. Frost applied by Hearth's schedule is a normal state; Hearth stays active.
2. VTherm's central mode "Frost protection" (read from `specific_states.last_central_mode`) is the
   holiday switch and makes the room dormant with reason `central_frost`.
3. Frost set by hand on one room is a manual change. The schedule leaves it until the next block
   boundary (D23); with override learning on it also stands the room down. Frost is not an affected
   preset, so it is not learned from unless it replaces comfort/boost.

A skip never starts while the room is in frost (reason `in_frost`): switching frost to eco would add heat.
Eco rather than frost is the recommended resting state between comfort blocks (recovery from frost can
exceed the preheat cap, and setback depth only acts on eco); frost stays available per block.

## D30. Bank holidays via the Workday integration

Optional Tier 2 `workday_entity_id`. Each evaluation Hearth asks `workday.check_date` about yesterday to
two days ahead (cached per date in the room store). A Mon-Fri date that is not a workday uses the
schedule's `non_workday` blocks, or Saturday's when there are none. Weekends always use their own blocks.
A failed lookup is not cached and is retried next tick; today falls back to the sensor's state; anything
else unknown follows its weekday.

## D31. Scheduler entities as a room's schedule source (0.6.0)

Ben keeps his heating schedules in the HACS Scheduler component, so a room can take its schedule from those
`switch.schedule_*` entities instead of a blob stored by `hearth.set_schedule`. Three Tier 2 options, in
`_tier2_schema`, so both the config flow `settings` step and the options flow `init` step offer them:

| Option | Selector | Default |
|---|---|---|
| `scheduler_entity_ids` | entity, domain `switch`, integration `scheduler`, multiple | none (feature off) |
| `warm_by_presets` | select, multiple, frost / eco / comfort / boost | `[comfort, boost]` |
| `skippable_first_morning` | boolean | true |

Tier 3 gains `morning_cutoff: "12:00"`. Hearth reads the entities' state attributes, which carry the whole
week whether the switch is on or off (verified against scheduler-component v3.3.8, `switch.py`
`state_attributes`): `weekdays`, `timeslots` (`"HH:MM:SS - HH:MM:SS"`, or `"HH:MM:SS"` with no stop) and
`actions` (aligned 1:1 with the timeslots). The `current_slot`, `next_slot` and `next_trigger` attributes are
not used; they are None while the switch is off. The derivation is pure logic in `core/scheduler_source.py`.

## D32. Derivation rules

1. Weekday shorthands expand: `daily` is all seven days, `workday` is Mon-Fri, `weekend` is Sat+Sun.
2. Each timeslot start becomes one block at that HH:MM; the stop time is ignored (the next block ends the
   previous one). Blocks are sorted by time within a day. `"00:00:00 - 00:00:00"` and
   `"22:00:00 - 00:00:00"` need no special case: they are blocks at 00:00 and 22:00.
3. The preset comes from the aligned action, which must be `climate.set_preset_mode` with a preset in
   frost / eco / comfort / boost (the action data key may be `data` or `service_data`). Any other action makes
   the entity unusable.
4. A block whose preset is in `warm_by_presets` is a `warm_by` block, all others are `at` blocks. With
   `skippable_first_morning`, the first warm-by block of each day is `skippable` when its time is before
   `morning_cutoff` (so a day whose first warm-by block is 13:00 has no skippable block).
5. An entity whose expanded weekday set is exactly {sat, sun} (including the `weekend` shorthand) also supplies
   the `non_workday` blocks that 0.5.0 already uses for bank holidays. Without one, the existing fallback to
   Saturday applies.
6. Two entities covering the same day is a conflict. The conflicted days are left out and the derivation is
   not applied. An entity listing the same day twice (`["mon", "daily"]`) is not a conflict.
7. A day no entity covers has no blocks, so the previous day's last preset carries over (existing model).

Decided beyond the brief, all reported as `scheduler_unsupported_action` with a detail line rather than adding
repair keys: unrecognised weekday names, empty or misaligned `timeslots`/`actions`, two slots starting at the
same time (the Schedule model forbids duplicate block times), and slots that start at sunrise or sunset
(Hearth needs a fixed clock time). Consecutive slots with the same preset are kept as separate blocks, literally
one block per slot.

## D33. Precedence, live updates and keeping the last good schedule

When `scheduler_entity_ids` is non-empty the derived schedule replaces the stored `schedule` option, on entry
setup and whenever any source's state or attributes change (`async_track_state_change_event`). It is held in
memory and in the room store, never written to the config entry options: an options write would trigger the
update listener and reload the entry on every Scheduler edit.

- A source that is unavailable, unknown, missing or not yet carrying attributes leaves the last good schedule
  in force and fires a `scheduler_source_missing` diagnostic event once per outage. The last good schedule is
  also kept in the room store (keyed to the source list), so a restart while Scheduler is not up still has a
  schedule. A source that appears later is picked up on its first state event.
- A derivation that fails (`scheduler_day_conflict`, `scheduler_unsupported_action`) is not applied; the last
  good schedule stays in force and the repair explains why. With no last good schedule the room's schedule is
  empty.
- `hearth.set_schedule` on a room with sources raises `ServiceValidationError` naming the room and its
  Scheduler entities. Rooms without sources are unchanged.
- `scheduler` is added to manifest `after_dependencies` so the entities exist before Hearth parses at startup.
  Hearth copes if they do not.

## D34. Take-over and fallback

Ownership is "the room's schedule switch is on and the global `switch.hearth_active` is on", the existing
`enabled(SWITCH_SCHEDULE)`. It is reconciled on every evaluation as a transition on an in-memory flag, so
nothing is re-asserted every tick. (0.6.0 only flagged a source that was turned back on, with a repair. From 0.7.0 Hearth
switches it off again, see D48; the repair is now the fallback for a switch-off that does not stick.)

- Not owned to owned: `switch.turn_off` on every source that exists. This also runs at entry setup when the
  switch was already on, which makes the sources off idempotently after a restart.
- Owned to not owned (schedule switch off, global switch off), entry unload, and entry removal:
  `switch.turn_on` on every source. Dormancy and stand-down are temporary states the schedule already handles
  by not writing, so they never hand back.
- Hearth does not take over until it has a usable schedule (a good derivation exists). Switching the sources
  off with nothing to replace them would leave the room with no schedule.
- On unload Hearth hands back only if it took over in this session; a source the user had deliberately turned off
  while Hearth never owned the room is left alone. On entry removal it turns the sources on regardless, because
  Hearth is gone and the Scheduler schedules are the fallback. An options change reloads the entry, so it hands
  back and then takes over again.
- One service call per entity. A failed call is logged and retried at the next evaluation.
- Hearth cannot hand back when the integration files are deleted while it owns a room (documented in the README).

## D35. Shared-source guard

Before taking over, Hearth reads each source's `entities` attribute. Every `climate.*` entity in it other than
the room's own VTherm must be a Hearth room whose schedule switch is effectively on (`enabled`). Otherwise the
room does not take over, does not apply the derived schedule (its schedule is empty), and raises
`scheduler_shared_source`. If the guard starts failing after a take-over (another room is added to the schedule
in the card, or a peer room's schedule switch goes off) Hearth hands back, because the other room needs the
schedule.

- A peer Hearth room that has not finished loading (config entry not loaded, loading or unloading) is "pending":
  no take-over yet, but no repair either. Each room re-evaluates the other source-driven rooms when it finishes
  setting up and when its schedule switch changes, so the order rooms load in does not matter.
- A source whose `entities` attribute does not include the room's VTherm is logged as a warning and used anyway.
- The guard only applies while the room wants to take over. With the switch off the derived schedule is shown
  (to check it) and nothing is touched.

## D36. Repairs

Four issues via `homeassistant.helpers.issue_registry`, warning severity, not fixable, id `<key>_<entry_id>`,
strings in `strings.json` and `translations/en.json` under `issues`, created and deleted as the condition comes
and goes, and all cleared on unload and removal:

- `scheduler_day_conflict`: placeholders `room`, `entities`, `detail` (the conflicting days).
- `scheduler_shared_source`: `entities` are the sources, `detail` the other climate entities.
- `scheduler_unsupported_action`: `entities` is the unusable schedule, `detail` says why.
- `scheduler_source_enabled`: a source is still on `scheduler_enabled_check_s` (Tier 3, default 120) seconds
  after Hearth took over, or (0.7.0, D48) after it last switched a re-enabled source off. Checked by a one-shot timer and on every source state change; `entities` lists every
  offender. One issue per room, with all entity ids in the description. It clears when the source goes off or
  the room is handed back.

No repair for a missing or unavailable source: that is a diagnostic event and a log line, as elsewhere.

## D37. Next-block sensor attributes

`sensor.hearth_<room>_next_block` gains `schedule_source` (`scheduler` when sources are configured, otherwise
`explicit` when a stored schedule exists, otherwise `none`), `source_entities`, `source_blocked_reason` and
`derived_at`. `source_blocked_reason` is None or one of `scheduler_shared_source`, `scheduler_unsupported_action`
and `scheduler_day_conflict` in that priority order; `scheduler_source_enabled` does not block anything, so it
is not reported there. `derived_at` is the ISO time of the last successful derivation, and is restored from the
room store after a restart. The room diagnostics download includes a `scheduler_source` block.

## D38. Resetting the warming-rate model

`hearth.reset_learning` takes `bucket: warming_rate`, which clears the warming-rate model (all runs and the
fit), drops a heating run in progress and the cached preheat plan, and leaves the override ledger alone. Found
on the first live day: the pilot room's VTherm read its temperature from the radiator valve, the first clean run
measured about 7 C/h, and swapping in a room sensor left that run in the model with no way to remove it short
of deleting the room. An empty `bucket` keeps meaning "every ledger bucket" and does not touch the warming rate,
so existing calls behave as before and a ledger reset never costs a winter of learned preheat. No automatic reset
on a sensor change: Hearth does not see the VTherm's configuration, only its reported temperature.

## D39. What "learning" is, and the export blob

Learning is three parts, each a stable JSON shape taken straight from an existing `to_dict()`:

- `warming_rate`: the `WarmingModel` (`a`, `b`, `runs` as `[delta, rate]` pairs, `max_runs`).
- `ledger`: the override `Ledger` (every entry, every bucket's statistics, `max_entries`).
- `running_mean`: the outdoor `RunningMeanState` (`t_rm`, `t_rm_day`, `seeded_at`, `frozen`, today's and the
  completed day's accumulators, recent daily means).

Everything else is transient and deliberately left out: the write log, stand-down, skip and setback state, the
forecast cache, the heating run in progress, the preheat plan, the Scheduler-derived schedule, the settings
switches and numbers. The blob is `{"format": "hearth.learning", "version": 1, "exported_at", "hearth_version",
"room", "vtherm", "parts": {...}}`, and a part is present only if it has content (a warming model with no runs and
no fit, an empty ledger and an unseeded running mean are left out). Because each part is the model's own
`to_dict()`, the diagnostics download holds the same three shapes (`room.mechanisms.warming`, `room.ledger`,
`room.running_mean`) and can be wrapped into a blob by hand. Parsing, validation, the content tests and the merge
helpers are pure and live in `core/learning_io.py`; `mech_transfer.py` is the mixin that applies them to a room.

## D40. `hearth.export_learning`

Room selector as the other actions, plus `parts` (list; empty or missing means all three; an unknown name raises
`ServiceValidationError`). Registered with `SupportsResponse.ONLY`. The response shape depends on the call, not on
how many rooms happen to be installed, so scripts do not break when a second room is added: a call that names a
room (`entry_id` or `vtherm_entity_id`) gets that room's bare blob; a call that names none gets
`{"rooms": {"<vtherm entity id>": blob, ...}}`, even with one room. The integration writes nothing to disk. The
blob is built from copies (`to_dict()`), so editing a response cannot reach live state.

## D41. `hearth.import_learning`

Needs exactly one room. `data` is the blob (an object); `parts` defaults to every part the blob holds, and asking
for a part the blob lacks is an error. Validation happens in two passes and never half-applies: the blob's
structure (format, version, part names) is always checked, and the shape of each *selected* part is checked in
full (types, finite numbers, ISO times with an offset, bucket names, non-negative `b`, `t_rm` present with a
`seeded_at`) into fresh model objects; only when every selected part parsed are any of them swapped in. A part
that is not selected is not validated, so a good part can be taken from a blob whose other part is damaged.
Any failure is a `ServiceValidationError` that names the field.

Applying replaces the part wholesale. The warming model is clamped to the room's `max_learning_runs` (refitted
only if runs had to be dropped); after it the heating run in progress and the preheat plan are dropped, as in D38.
The running mean is replaced together with its tracker and does *not* start a new 48 h seed hold, because the
imported state carries its own `seeded_at` (which is why a running mean without one is refused: `seed_hold_active`
treats a missing `seeded_at` as "just seeded"). Importing into a room whose VTherm differs from the blob's
`vtherm` is allowed, since that is the "room rebuilt" case, but logs a warning and names the source VTherm in the
`import_learning` diagnostic event, which also names the parts. The store is saved immediately (not the 30 s
coalesced save) and the room is re-evaluated with reason `import_learning`.

## D42. Reversible reset: the `last_reset` stash

Before `hearth.reset_learning` clears anything it stores, in the room store under `last_reset`,
`{"at": ISO, "bucket": <bucket or null>, "blob": <export blob>}`. For `bucket: warming_rate` the blob holds the
`warming_rate` part; for a ledger bucket, or an empty bucket (every ledger bucket), it holds the `ledger` part.
Only the latest reset is kept. A reset that would clear nothing (an empty model or ledger, or an empty bucket) does
not overwrite an earlier stash, so a stray second click on reset cannot destroy the way back. The reset itself now
saves at once as well, so the stash is on disk before the next restart. `hearth.undo_reset` takes only a room,
raises `ServiceValidationError` when nothing is stashed, applies the stash, clears `last_reset`, saves, and emits an
`undo_reset` diagnostic.

## D43. Undoing a single-bucket reset restores that bucket, and merges

The stash for a ledger reset is the whole ledger as it was, so the blob stays a valid export that
`import_learning` accepts. Undo does not import it wholesale, though: it restores only the reset bucket (or all
four after an empty-bucket reset) and keeps everything else in the live ledger. Replacing the whole ledger would
silently throw away overrides recorded in the other buckets between the reset and the undo, which is exactly when
someone notices the reset was a mistake. The same reasoning applies to the warming rate: runs learnt since the
reset are appended to the stashed runs and the model refitted. Entries recorded in a restored bucket since the
reset are replayed onto the stashed statistics with the update the ledger uses when it records them, so the decay
and weighting stay right. When nothing was learnt since the reset the result is exactly the pre-reset state,
down to the fitted constants and the statistics. This diverges from the brief's "undo imports `last_reset.blob`"
only where data would otherwise be lost.

## D44. Persistence and visibility

`last_reset` is a new top-level key in the room store. A key that is absent (any 0.6.x store) loads as "nothing to
undo"; a stash that is damaged or does not parse as a blob is dropped with a warning. No store migration was
needed, so `STORAGE_VERSION` stays at 1. `sensor.hearth_<room>_warming_rate` and the four
`sensor.hearth_<room>_learning_<bucket>` sensors gain `last_reset_at` and `last_reset_bucket` (both None when
nothing can be undone; the blob is never put in an attribute). The diagnostics download gains `room.last_reset`
with the time, the bucket and the blob. The actions are `hearth.export_learning`, `hearth.import_learning` and
`hearth.undo_reset`, with descriptions in `services.yaml`, `strings.json` and `translations/en.json`.

Found while testing undo across a reload: unloading the last room removed the services and nothing put them
back, because a config-entry reload runs `async_setup_entry` but not `async_setup`. After any options change on a
single-room install every Hearth action disappeared until the next restart. `async_setup_entry` now calls the
idempotent `async_setup_services`, with a regression test.

## D45. Global pause: `switch.hearth_paused`

A second global switch, created beside `switch.hearth_active` by the same config entry and under the same ownership
rule (D3). Its state is saved with the other in the `hearth.global` store (`{"active": ..., "paused": ...}`; a store
without `paused` loads as off), so a restart keeps it, and it defaults to off. Turning it on or off evaluates every
room with reason `pause_switch`.

While paused every room is dormant with reason `paused` (the dormant binary sensor's `reason`, its new
`global_paused` attribute, the diagnostics' `dormant_reason` and `global_paused`). Dormancy already means no adaptive,
skip, setback, schedule or preheat writes, heating runs tainted (and so discarded), and external changes ignored
(ignored list reason `dormant`, no stand-down, no ledger); all of that is tested for `paused`.

The whole difference from `switch.hearth_active` off is that **pause does not hand back**: ownership of Scheduler
sources is decided by `enabled(SWITCH_SCHEDULE)` (schedule switch and `hearth_active`), which the pause does not touch,
so the sources stay off. Precedence: `hearth_active` off wins, the room reads `disabled` and is handed back; with
`hearth_active` on the pause wins over every VTherm-derived dormant reason (window, away...). Both switches carry a
`description` attribute saying this plainly (entity translations have no description field, so strings.json only
carries the names).

## D46. Leaving the pause goes straight back to normal

What happened on leaving dormancy before: nothing special. The schedule applies a block once (`applied_key`), a change
made by somebody since the block started stands until the next block, and a stand-down lasts its time, so a room that
left dormancy mid-block kept whatever had been set meanwhile and only the next boundary corrected it. That is right
for a window closing and is unchanged for every dormant reason except `paused`.

Leaving `paused` (the room's reason was `paused` and is now something else) sets a resume flag, and the first
evaluation in which the room is not dormant (so unpausing with a window open waits for the window) runs
`_handle_resume`: it ends any stand-down (unpausing is a fresh start, and a stand-down left over from before the
pause would otherwise defeat the point) and forgets the applied block, so the same evaluation applies the CURRENT block's
preset, for rooms whose schedule switch is on, even if a warm-up had set comfort. The adaptive comfort recompute runs in the
same evaluation under its usual rules (it writes if the target differs from Hearth's last write), and skip, setback and
preheat follow their existing rules; nothing new was invented for them.

Amended by D71: a room that is driving (an arrival latch or a started hold) keeps what it is doing when the pause ends
and does not apply the current block; see D71 and D79.

## D47. A person's change, an automation's change

Each external change to the VTherm (the ones the override detector already treats as manual, D26) is classified by the
new state's context: **human** if `context.user_id` is not None, otherwise **automation** (automations, scripts,
Scheduler, integrations, VTherm itself after a restart). A same-preset target change is also human when the preset
number was edited by a person in the last 10 s, because VTherm moves its own target afterwards without the person's context.

- Human: exactly the behaviour of 0.6: stand-down (cause `manual_<kind>`) and a ledger entry when override learning is on.
- Automation: Hearth still stands down (cause `automation_<kind>`, same rules: next block or the timeout, and the
  stand-down still sits behind the override-learning switch as in D26), the heating run is tainted as before, but there is
  no ledger entry. The change is added to the ignored list with reason `automation`. `last_external_change` gains
  `origin` (`human` / `automation`) and the stand-down sensor exposes it as `last_origin`.
- Tier 3 `learn_from_automations: false`. True classifies everything as human (the 0.6 behaviour, including the
  `manual_` cause).
- Hearth's own writes are recognised first, by the write log, before any classification, and are neither.

## D48. A source switched back on is switched off again (supersedes the flag-only part of D34)

When a source Scheduler entity turns on while the room is taken over and `hearth_active` is on (paused or not), Hearth
calls `switch.turn_off` on it straight away and, once it is off, re-applies its own current block (unless paused or
dormant, in which case the unpause or the end of the dormancy does it). A call that fails is retried on later evaluations
(not within 5 s of the first attempt). The `scheduler_source_enabled` repair stays, for a source that is still on
`scheduler_enabled_check_s` (120 s) after the take-over or after the last re-enable.

The Scheduler fires its current slot the moment it is enabled, so the preset write races Hearth's reaction. A preset
change within `source_reenable_grace_s` (Tier 3, default 15 s) of a source coming on is attributed to the Scheduler: no
stand-down, no ledger entry, ignored with reason `scheduler_source`, `last_external_change` untouched. Both orders are
handled. Write after the switch event: the re-enable time is remembered. Write before it (or with the switch state
committed but its event not yet handled): the live source state is checked (on, and changed within the grace window); if
neither saw it, the change is handled as usual and the source event then takes it back, restoring the stand-down, the ledger,
`last_override` and `last_external_change` that the change altered, which are captured for that purpose before every
external change. A real person's change within 15 s of a re-enable can be misread as the Scheduler's; that is the price
of the window.

Amended (0.8 review): "its own current block" includes what a hold or an arrival latch is driving. The schedule stands
aside while a room is driving, so forgetting the applied block was not enough: the paths that read a change as nobody's
decision (a source switched back on, a VTherm restoring itself under D55, a boost ending) now also ask the driver to put
its preset back, and a started hold or latch that finds the VTherm on another preset writes its own again, once, when it
can be written to (not while the VTherm is unavailable, off or in safety; D55 asks again when it is back). A person's
change never gets there: it ends the hold or latch first (D47, D71, D79). Taking a room over finds the same thing after a
reload: a source that is on when Hearth switches it off has just fired its slot (the hand-back of the room that was
unloaded), so the applied block is forgotten and what the room is driving, the profile's block included, is put back.

## D49. Observe only: a per-room switch, and which rooms start in it

`switch.hearth_<room>_observe` is a Tier 1 setting like the mechanism switches, stored in the room's `settings`
under `observe`. Its default is OFF, so a store written before 0.7.0 (which always has its `settings` key, possibly
empty) reads as live and an upgrade changes nothing: the Living Room and Office stay in control. A room created after
this release starts observing, implemented as "a room whose store has no settings yet": `_async_load` finds no store
(or one with no `settings` key), marks the room `new_room`, starts it with `{"observe": True}` and saves. No config-flow
field was added: the rule needs nothing the user has to answer, and a field would only have a second default to keep
in step. Consequences worth knowing: re-adding a removed room keeps its stored settings (it is not new), and a crash
before the first save simply starts the room observing again, which is the safe direction. The entity name is
`Observe`, so the id is `switch.hearth_<room>_observe`; `SWITCH_OBSERVE` is in `ROOM_SWITCHES`.

## D50. What observe stops and what it keeps

One choke point. `enabled(key)` (the "may act" test every writer already uses) is now false for every mechanism key
while the room is observing; the new `wants(key)` is the switch as configured. Nothing is written to the stored
switches, so switching observe off restores exactly what was set. Consequently, while observing: no adaptive write
(the comfort target is still computed and shown), no skip, setback, schedule or preheat writes, no stand-down and no
ledger entry (override handling is behind `enabled(learning)`; the change is still stored as `last_external_change`),
no applied corrections (`learned_*` use `wants`, so the shown comfort target includes the correction that would apply),
and the room never takes over Scheduler sources. `hearth.override` starts no stand-down on an observing room (it logs a
diagnostic) because a stand-down would also taint learning runs. Observing a taken-over room hands the sources back by
the existing path (`enabled(schedule)` goes false); switching observe off with the schedule switch on takes over by
the existing path, shared-source guard included. The D48 re-assert only runs for taken-over rooms, so it does not run
while observing. A room that is observing counts as not owning its schedule for the shared-source guard of its peers.
Kept running: the warming-rate learner, the outdoor running mean, the Scheduler derivation, the forecast fetches, the
skip preview, and the preheat plan and next-block sensor, which use `wants` so they show what Hearth would do.
Turning observe on while a skip or setback is active ends it through the usual "mechanism switched off" restore; that is
the one write, and it undoes Hearth's own earlier change. `observe_only` is an attribute of the next-block,
comfort-target and dormant sensors.

## D51. The learning gate, and the Scheduler's own preset change

A run is clean only if the room was not dormant, had no stand-down and saw no external or target change after the run
started (unchanged, D12). In observe mode the Scheduler's preset change is the source of the data, so the order
matters: the external change is stamped when the VTherm state changes, the run starts at the first evaluation that sees
heating on the affected preset (its start time and target are taken then), and the taint test is
`last_external_change_at > run.started_at`, strictly. A change that begins the block is therefore earlier than the run
it begins and does not taint it, and a change after the run started does. Tested in that order.

## D52. Preset numbers are only needed to write

The `no_preset_entities` dormant check no longer applies while observing, because the numbers matter only for writing,
and dormancy would taint every run. With observe off and the numbers missing the room is dormant as before and, new, a
Repair `no_preset_entities` (per entry, warning, not fixable, placeholders `room` and `vtherm`) explains that the VTherm
must untick "use central configuration" for preset temperatures, that VTherm then creates the numbers at 7 C, and that
they must be set before Hearth takes over. It clears when the numbers appear, when the room starts observing, and on
unload or removal. The `ISSUE_NO_PRESET_ENTITIES` constant is in `const.py` and joins `ALL_ISSUES` for cleanup.

## D53. Precedence

`hearth_active` off (`disabled`) beats `paused`, which beats observe. Observe is not a dormant reason: an observing
room is not dormant and keeps learning, and the VTherm-derived reasons (window, away, safety, off, unavailable, central
frost) still apply to it and still taint runs. A paused observing room reads `paused`.

## D54. A warm-up ends when the room reaches target, not when the valve goes idle

Until 0.7.1 a heating run closed on the first sample where the VTherm was not `heating`. On the live system (Tado
smart radiator thermostats under VTherm over_climate) the valve reports `idle` while it is still part-open, once its
own radiator-side reading nears its setpoint: the Main Bedroom on 2026-10-23 went `idle` 19 min 17 s into a warm-up
with the valve 41 % open and the room still rising 1 C every 8 minutes. Every warm-up in a single-valve room was
chopped into fragments under `learn_min_run_min` and discarded; only the three-valve Kitchen learnt anything.

A run now starts as before (comfort-type preset, heating, not dormant or stood down, room below target) and then
ignores the heating flag. It is counted when the room sensor comes within `learn_reach_tolerance` (0.1 C) of the
target, using the time from start to that sample. It is discarded, with a `discarded_run` diagnostic, when the block
ends first (`block_ended`: a room that never got there, such as a zone that cannot fire the boiler), when it runs
past `learn_max_run_min` (240), or on the existing taints (dormant, stand-down, manual change, target change). A
door that opens after the room has reached target no longer costs the run, because the run is already closed.

This measures what preheat needs: the time from switching to comfort until the room sensor reads target, including
any minutes the valve spends idle. `learn_min_run_min` and `learn_min_rise` still apply, so a small deficit reached
in a few minutes is not learnt from.

## D55. A VTherm restoring itself at startup is not an override

On a Home Assistant restart every VTherm reports `off`, no preset and `is_ready: false`, then restores its preset about
20 s later. The restore carries no user, so 0.7.1 read it as an automation's preset change and stood live rooms down
for 180 minutes (Living Room and Office on 2026-10-23); a room that restored to an unaffected preset escaped.

A change is now a restore when the old state was `unavailable`/`unknown` or had `is_ready` false, or when it arrives
while Home Assistant is starting or within `startup_grace_s` (180) of `homeassistant_started`. A restore is recorded in
the ignored list with reason `startup`, does not set `last_external_change` (so it does not taint a heating run) and
asks for Hearth's current block to be put back. A change with a person's context is never a restore. A config-entry
reload on a running system gets no time window, only the not-ready rule.

## D56. Entities write only what changed

Every VTherm state change (about every 20 s per VTherm) dispatches a room update, and every Hearth entity of that
room used to write its state each time: 26 writes per update, which multiplied the Tado Hijack startup event storm and
tripped Home Assistant's runaway-event guard. Each entity now fingerprints its availability, state, icon and
attributes, records the fingerprint on every write (including switch and number handlers and Home Assistant's first
write) and skips a room update that would write the same thing. `skip_preview.computed_at` changed on every
evaluation, so it now moves only when the preview's content changes.

## D57. An open window does not stop the schedule

Until 0.7.3 every dormant reason held the schedule, so a block boundary that fell while a window was open was never
applied: on 2026-10-23 the conservatory door opened at 08:04, the 08:15 eco block was skipped, and the Living Room sat
on the 07:00 comfort preset all day underneath window frost. VTherm keeps the requested preset under its window
action and returns to it when the window closes, so Hearth now applies schedule blocks (and preheat) while the only
dormant reason is `window`. Every other dormant reason (paused, disabled, away, safety, off, unavailable, central frost,
missing preset numbers) still holds the schedule, and a window still taints heating runs and stops adaptive, skip and
setback writes.

## D58. A VTherm putting its own preset temperature back is not an override

When a window closes, when a VTherm's options are reloaded, and sometimes after Hearth's own preset write, the VTherm
moves its target to the current preset's temperature with no user on the context. 0.7.2 read that as an automation
setpoint change and stood the room down to the next block boundary (the Living Room twice on 2026-10-23). A target
change on the same, non-`none` preset to exactly that preset's number value is now ignored as `vtherm_reapply`,
unless the preset number itself changed within `write_match_window_s`: a number edit (Hearth's own, or a person's,
D47) keeps its existing handling. A manual setpoint switches VTherm to preset `none`, so it is never caught here.

## D59. A bypassed window is not dormant

VTherm's window bypass (`versatile_thermostat.set_window_bypass`) heats through an open window. Hearth read
`window_state` alone and went dormant anyway. The snapshot now treats a window as open only when it is open and not
bypassed, so a future automation can bypass the conservatory door while the conservatory is warm.

## D60. A boost is a signal, read by when it happened

A boost is VTherm's timed preset (`versatile_thermostat.set_timed_preset`, `timed_preset_manager` in its attributes).
Until 0.7.3 Hearth saw it as a plain preset change: from comfort it stood the room down to the next boundary or for
180 minutes (longer than the boost) and learnt the boost preset's size as the person's correction, then stood down
again when VTherm restored the original preset; from eco it was ignored entirely.

Now a boost stands Hearth down until its own end time, never beyond, and the VTherm restoring the original preset is
the boost ending, not an override. What a person's boost teaches depends on when it happened:

- comfort, room at target: comfort is too cold (baseline, or slope on a cold running mean, by the usual attribution);
- comfort, room more than 0.3 C below target: the warm-up was late (`preheat_shortfall`), not comfort;
- during or just after a forecast skip: the skip was wrong (`skip_failure`, weight 2 as for any skip override);
- eco or frost: somebody was using a room the schedule had empty. Recorded by day type (workday / non-workday) and local
  hour; three in the same slot within 28 days is a schedule hint on `sensor.hearth_<room>_schedule_hint`.

The ledger magnitude of a boost is a fixed 0.5 C in the warming direction: the boost preset's temperature says nothing
about how much warmer the person wanted it. Decay and the three-event minimum before any correction keep one-offs
(coming in from the cold, illness, a guest) from moving anything. Hearth never edits a schedule; the Scheduler card
stays the place to change it. Boost events are not part of the learning export (they are short-lived evidence).

## D61. hearth.boost: a timed boost at a chosen temperature, on a person's behalf

Knob turns at a Tado valve reach Home Assistant through the setpoint keeper, an automation, so a timed preset it
starts carries no user and D60 would not learn from it; and a knob turn chooses a temperature, which a timed preset
(fixed boost temperature) cannot carry. `hearth.boost` runs the VTherm timed preset itself: with a `temperature` it
first writes the room's boost preset number (the one preset Hearth never otherwise touches unless it is an affected
preset) and restores it when the boost ends, or on the first VTherm update after the boost's end if HA restarted. A
`source` of person, dashboard, valve or voice makes the boost a person's for learning; without a source, a call with a
user is a person's and one without is an automation's.

With a chosen temperature the ledger magnitude is the person's own: temperature minus the original preset's
temperature, either direction, capped like any override. A turn-down in eco or frost says nothing and is ignored; a
turn-up there joins the schedule pattern (D60). The keeper converts the knob value into room terms first (knob minus
the valve-reading-minus-room-reading gap) so the boost runs on the room sensor, not the radiator.

Dashboard boosts can keep calling `versatile_thermostat.set_timed_preset` directly: D60 recognises them, and the
person's user on the call is enough.

## D62. Preheat holds once it has started

The preheat plan is recomputed on every evaluation from the room's current temperature. As the room warms the deficit
shrinks, the lead shrinks and the planned start moves past "now", and up to 0.7.3 that sent the room back to the
current block (eco) until the start caught up again: Living Room on 24 Oct switched on and off five times between 05:00
and 06:39, and every fall back to eco discarded the warm-up as `block_ended`, so the live rooms learnt almost nothing.

A preheat that has started is latched in the schedule state (`preheat`: block key, block start, started at, start
temperature, target) and holds the warm-by block's preset until that block starts. It ends early only when the
schedule no longer has that block, when preheat or the schedule is switched off (or observe is on), when the room goes
dormant for anything but an open window (D57), when Hearth stands down for anything but a timed boost, or when a
forecast skip takes over. Reaching the target early is not an exit: the VTherm idles at target on comfort, while
dropping back to eco would only start another warm-up before the block (a second comfort write). A room already at
target never starts a preheat (no deficit, no lead). The latch is persisted, so a restart mid-preheat carries on.
While latched the plan's `start` is the latch's start (`latched: true`), and the next-block sensor says "preheating
since HH:MM".

## D63. A boost ending close to a warm-by block hands over to it

A timed boost keeps the preheat latch (the stand-down it starts is `timed_preset`), so a boost in the middle of a
warm-up ends back in that warm-up. A boost that ends with no preheat running, within `boost_end_bridge_min` (45) of a
warm-by block, starts the block's preset straight away (latch reason `boost_ended`), even when the boost left the room
warm enough that a fresh plan has nothing to preheat for. Further from a block the room goes back to its current
block, as before. Main Bedroom on 24 Oct: the boost ended 06:28 and the room sat in eco until the 07:00 comfort block.

## D64. Hearth does not learn while the house is settling

For `learning_settle_min` (10) after Hearth writes a preset or a temperature, after the room wakes from (or goes into)
dormancy, after a preheat starts or ends, and after a timed boost ends, the VTherm re-sends setpoints and the Tado
valves catch up over HomeKit. A change seen then is too often the house settling rather than a person: both weekend
ledger entries were (Main Bedroom 24 Oct 05:28, a "knob" turn to 25 C that was the valve reporting the high setpoint
VTherm had just sent after preheat came back on, learnt as +2 C preheat_shortfall; Living Room 13:14, the valve not yet
caught up eight minutes after waking from Away, learnt as -0.5 C baseline_error). Inside the window the stand-down
still happens (Hearth keeps out of the way) but there is no ledger entry or boost pattern; the ignored list says
`settling_<what>`. Hearth's own writes for `hearth.boost` (reason `boost`, `boost_restore`) do not count, or no boost
could be learnt. The Tado knob-boost automation applies the same rule before it calls `hearth.boost`.

A boost still short of target is a late warm-up (`preheat_shortfall`) only once the warm-by time has passed; during a
running preheat it says nothing yet and is ignored (`before_warm_by`).

## D65. Adaptive comfort: colder outside means warmer inside

Up to 0.7.3 the offset was slope x (t_rm - t_ref), the EN 16798 adaptive-comfort direction for free-running
buildings: a cold spell lowered comfort (t_rm 7.5 gave 20.0 C against a 20.5 C base). In a heated house the
opposite is wanted: colder outside, colder walls and windows, so the same air temperature feels cooler. The offset is
now slope x (t_ref - t_rm), still capped at +/- max_offset and clamped to band_min..band_max, then quantised: t_rm 7.5
gives 20.875 C, written as 21.0 C; t_rm 0 gives +1.5 C, 22.0 C at the default band. The running mean itself is
unchanged.

The slope_error bucket still means what it did: overrides while the running mean is more than
`slope_error_cold_margin` below t_ref, applied as an additive correction in cold weather only. It now corrects the
residual on top of a warmer cold-weather comfort rather than the inverted slope; no room had slope_error evidence when
the sign changed, so nothing learnt under the old sign carries over.

## D66. A VTherm blinking is not the house letting go of the room

On 25 Oct at 18:46 a central-configuration change reloaded every VTherm while the Main Bedroom was preheating. The
VTherm went `unavailable`, then `off` with `is_ready` false, then came back on comfort. `unavailable` is a dormant
reason, dormancy other than a window ended the preheat latch (D62), and when the VTherm came back Hearth applied the
current block: an eco write 16 ms after the restore. VTherm's own start-up then put comfort back 0.9 s later, with no
user and outside D55's not-ready rule, so Hearth read it as an automation's preset change and stood the room down until
the 20:15 block. The heating run was discarded as `unavailable` as well.

Two changes. `unavailable`, and a VTherm reporting `is_ready` false (now the same dormant reason), are transient
(`DORMANT_TRANSIENT`): the preheat latch holds through them (nothing is written while they last, as before) and a
heating run in progress waits rather than dying. Every other dormancy (away, central frost, safety, overpowering, off,
disabled, paused, no preset entities) still ends the latch and taints the run. And for `reload_grace_s` (60) after a
VTherm comes back from unavailable or not ready, a change without a person's context is its restore (D55's `startup`
reason), with Hearth's current block put back afterwards as before; a person's change in that window still counts.
D55's "a reload on a running system gets no time window" is superseded: it gets this one.

## D67. A person's stepped change is one override

On 26 Oct at 09:22 the Office was turned down from 21 to 19 by dragging a thermostat slider: 21 target writes in 0.1 C
steps over six seconds, each with the person's context. The first step was recorded as a -0.1 C `baseline_error`, the
other twenty were excluded as a storm, and each restarted the stand-down: 21 "Standing down until 12:22" log lines, 21
stand-down state writes, and a ledger that said -0.1 where the person said -2.0. The storm rule exists to stop two
separate changes an hour apart counting twice; it was never meant for one change arriving in pieces.

A person's target change (`temp`, or a manual `setpoint` that drops the preset to none) opens a pending override. A
further target change by a person within `override_coalesce_s` (15) of the previous step is folded into it rather than
judged on its own: the ledger entry the first step made is amended to the net change from the first step's starting
target (bucket and direction re-attributed from the same context), `last_external_change` carries the whole change with
a step count, the stand-down the first step started is left alone, and `last_override` shows the net with `steps`. A
drag back to where it started removes the entry (nothing was said); one that carries on past the start puts it back. If
the first step was not learnt (settling, a storm, learning off) the later steps are not either, but they no longer
restart the stand-down. When the steps stop, one summary line is logged ("Override settled: temp -2.0 C ->
baseline_error (20 steps over 6 s)") and the room is saved. A preset tap is still judged on its own and ends any
pending change. Amending keeps the bucket statistics exact: the replacement carries the original timestamp, so in the
same bucket it goes back without further decay; a different bucket sees the event for the first time.

Also found here: a person dragging the target back onto the preset's own temperature matched D58's "VTherm reapplying
its preset temperature" and was ignored. D58 now applies only to changes with no user behind them.

## D68. The warming rate uses the evidence it has

Preheat lead came from a two-parameter fit of rate against indoor-outdoor delta, trusted only from
`min_learning_runs` (5) clean runs; until then a flat 1.0 C/h. The gate was right about the fit (the Main Bedroom's
four-run fit read 36 - 2.85 x delta, negative at a delta of 13) and wrong about the evidence: on 26 Oct the three live
rooms each had two to four runs of 1.2 to 2.6 C/h, all preheated on the 120-minute cap, all reached comfort an hour
early, and the boiler ran from 04:50 to 08:00 with the Living Room tripping the running-long alert.

From `early_rate_min_runs` (2) clean runs the median of the observed rates is used, flat, until the fit takes over at
`min_learning_runs`. One run alone still falls back to the default (the Living Room's first-ever run read 7 C/h off
the radiator). The median rather than the mean, so one wild run moves nothing. The same rule applies when the outdoor
temperature is missing: the fit needs it, the median does not. `sensor.hearth_<room>_warming_rate` shows the rate in use
with `basis`: `fit`, `median` or `default`, plus `early_min_runs`. On the day: Living Room 1.47 (105 min for 2.2 C
instead of 120), Office 1.80 (90 min for 2.4 C), Main Bedroom 1.32 (unchanged at the cap for 2.5 C).

## D69. Time to comfort: one number per room and one for the house

Anything outside Hearth that needs "how long would the house take to warm up" (the pre-arrival warm-up automation, an
ETA sensor) carried its own flat figure of minutes per degree. Hearth already holds each room's learnt warming rate, so
it now publishes the answer.

`sensor.hearth_<room>_time_to_comfort` is the minutes the room would take to go from its current temperature to its
comfort target: `lead_minutes(target - current, warming_rate(...), safety_factor)`, the same two functions the preheat
plan uses, without the `max_preheat_min` cap, so the number is the real estimate. The target is the VTherm's comfort
preset temperature (the adaptive target when the VTherm has no preset number), the outdoor temperature is the room's own
reading, and the safety factor is the preheat's, learnt multiplier included. Rounded to whole minutes. 0 when the room
is at or above target. Unknown when the target or the room temperature is (a VTherm that is unavailable). Attributes:
`target`, `deficit`, `rate`, `basis` (`fit` / `median` / `default`, as on the warming-rate sensor) and `capped_lead`,
the value preheat would use. The calculation is `core.preheat.time_to_comfort`, tested without Home Assistant.

`sensor.hearth_time_to_comfort_max` is the largest of the rooms' values, with the room's name in `room`. Rooms that are
observing are left out (Hearth is not heating them); unknown when no room has a value. One per house: the config entry
that owns the global switches creates it.

Both read the room, they never write to it, so they keep updating while `switch.hearth_paused` is on, while a room is
dormant for any reason, and for an observing room. That is their whole use: an automation reads them while nobody is
home.

## D74. Every Hearth service call carries a parent context

Every service call Hearth makes (preset and preset-temperature writes, the timed preset behind `hearth.boost`, the
Scheduler switches it takes over and hands back, the forecast and workday lookups) goes through
`hearth_call.async_call_service`, which gives the call a context with `parent_id` set and no `user_id`. Home Assistant
reads a context with a parent as an automation's doing. Integrations that watch the thermostat and treat a change with
neither user nor parent as a change on the device (ha-chauffage starts an override on one) leave Hearth's writes alone.
No effect on a Scheduler room. The parent id is one constant for the process; each call gets a fresh context pointing at
it.

Nothing in Hearth reads this context. Its own writes are recognised by the write log (D47), and a change is a person's
only when its context carries a user, which these never do, so the classification is unchanged: tests cover that the VTherm
state a Hearth write produces, carrying the call's context, is still neither an override nor learnt from, and that a
person's change and an automation's (a context with its own parent) still classify as before. A test also runs the
whole of a room's own activity and fails if any call it makes lacks the parent, so a new call added outside the helper
is caught.

## D75. Schedule source is a per-room option

`schedule_source` in the room's options says where the room's weekly schedule comes from. 0.8.0 offers two values:
`scheduler` (the default: the Scheduler component schedules picked in `scheduler_entity_ids`, as built in 0.6.0, D31 to
D37) and `explicit` (the schedule set with `hearth.set_schedule`, as before any source was picked). Later releases add
the ha-chauffage values; the list lives in `core.schedule_source.SCHEDULE_SOURCES`, and `HearthRoom.schedule_source` is
the one place that answers "what is my schedule" (`scheduler`, `explicit` or `none`, as `next_block` already reports).

An entry with no setting reads as `scheduler`, so nothing migrates and nothing changes: a room with Scheduler entities
follows them, and a room with none and a stored schedule is still on the stored schedule. `scheduler` with no entities
picked is the same as before the option existed. An unknown stored value reads as the default.

`explicit` ignores any Scheduler entities still stored in the options, and keeps them stored, so moving back is one
change. `hearth.set_schedule` is accepted for an `explicit` room and refused for a `scheduler` room that has entities
(the message now says how to change the source). Changing the source reloads the room as any option change does, and
the reload hands the schedules back to Scheduler: the hand-back works from the list of schedules Hearth actually
switched off when it took the room over, not from the options (which by then name the new source). Before this a room
whose Scheduler entities were cleared in the options was reloaded with those schedules left off.

Saving the options form keeps every option it does not carry (the stored schedule, anything a later release adds), and
a submission that leaves the setting out keeps the current one, because the field defaults to it. The existing rule that
an optional entity field (weather, outdoor sensor, workday, Scheduler entities) left out of a submission is cleared is
untouched.


## D70. An expected arrival lets preheat act in a paused room

`hearth.expect_arrival` (`eta_minutes` or `arrive_at`, optional `rooms`, `source`, `hold_minutes`) tells Hearth somebody is
on the way. A room that is dormant with reason `paused` then plans as if the pause ended at the ETA, using the same
numbers normal preheat uses (the room's own warming rate, the forecast outdoor temperature, the safety factor, the
`max_preheat_min` cap). The rule is in `core.arrival.plan_arrival`:

- The block in force at the ETA is comfort or boost: warm by the ETA, start = ETA minus lead. A start already past means
  start now.
- The block at the ETA is eco or frost and a warm-by block follows: plan that block exactly as normal preheat would.
- Neither: the room does nothing. The schedule says the room is empty at that hour. A room that should be warm anyway
  is the automation's call, made with `hearth.hold` (D79). A bedroom on eco with nothing due on a daytime arrival
  stays on eco.

Only preheat acts. Adaptive comfort keeps writing the target of the preset it started; skip, setback and the schedule's
own block changes stay dormant, the dormant reason stays `paused` and any other reason (window, safety, central frost)
still wins, except that an open window does not stop an arrival from starting (the same ruling as D62). Starting a room
means `climate.set_hvac_mode heat` first if the thermostat is off (a paused house is the only place an off thermostat is
started), then the preset, both through `hearth_call.async_call_service` (D74). Rooms start at different times because
each has its own lead.

**Owner ruling 2026-12-07: turning an off thermostat on is a per-room option, default off.** The sentence above is now
true only with the room option `arrival_turn_on` (default false, "Arrival turns the thermostat on if it is off") on. With
it off, an expected arrival skips a room whose thermostat `hvac_mode` is off: no `climate.set_hvac_mode`, no preset, no
latch, and the room is listed under `rooms_skipped` on `binary_sensor.hearth_arrival_expected` (D73) in place of
`rooms_waiting`. The decision is `core.arrival.off_thermostat_gate`; only a room that would have waited or started is
"skipped", so a room with nothing planned is not. Nothing is remembered: if somebody turns the thermostat on while the
arrival is live, the next evaluation plans the room as normal. `hearth.hold` (D79) follows the same option, since it
shared the code that turned the thermostat on: in a paused house a hold on an off thermostat waits, and starts when
somebody turns it on (with the option on it turns it on, as before).

A second `expect_arrival` replaces the first, so an ETA sensor can keep calling as its estimate moves; `cancel_arrival`
ends it. `arrival_hold_min` (Tier 2, default 60, per room, on the options form) is how long a started room stays warm
after the latest ETA with nobody home. `hold_minutes` on the call overrides it for that call. An arrival can be told
before the pause begins; the rooms plan for it once the pause is on, and a house that is not paused ignores it.

## D71. Arrival preheat latches, survives the pause ending, and restores what it found

A started arrival is latched like D62 (kind, preset, block key, started at, start temperature, target) and persisted with
the room's state. The latch does not flap as the room warms or as the ETA is re-sent. An ETA that moves later does not
un-start a room; one that moves earlier can start rooms sooner (`core.arrival.decide_arrival`).

**D46 amended: arrival.** When the pause ends, a room with a latch keeps it and `_handle_resume` returns without applying
the current block, so the drop to eco at the moment somebody walks in is gone. The latch ends when its block starts (for an
arrival at a comfort block, the block after it), the same as D62; the block current at that moment is already on. A room
without a latch applies the current block exactly as D46 always did. Holds (D79) are covered by the same amendment.

**Nobody arrives.** Each started room lets go at its own expiry: the latest ETA plus its stay-warm time. It is put back
to the preset and target (and `hvac_mode`, when Hearth turned it on) it recorded before its first arrival write, but
only if the thermostat is still as Hearth left it. A room found on a preset gets that preset back, which brings its own
target; a room found on preset `none` (a manual temperature) gets preset `none` and then `climate.set_temperature` to the
recorded target, the person's own value, so not clamped to the band. A room found with no preset attribute has nothing
recorded to put back and says so in the debug log (holds restore the same way); if somebody or something else has changed it, nothing is written and the event
says `restored: false`. `hearth.cancel_arrival` does the same at once. Either way each room fires `hearth_arrival_expired`
(room, entry_id, vtherm, reason `expired` or `cancelled`, `restored`, `last`), with `last: true` on the final one, and
one event with `room: null` and `last: true` when the arrival ends with no room started, so Home Assistant can re-run its
own away rules. Deep setback stays the single owner of the eco decision.

**A VTherm that is away when it is due (D66).** Expiry, `cancel_arrival` and a room dropped from a new call all need to
write to the thermostat. If it is unavailable or not ready at that moment the latch is kept, marked `ending` with the
reason, and nothing is written or announced; when the VTherm is back the room is put back (as found, only if still as
Hearth left it) and `hearth_arrival_expired` fires once, with that reason. The mark is persisted, so a restart in that
state carries on, and the house-wide "nobody started" event waits for the rooms that are still to be put back. An ETA that
moves later in the meantime cancels the put-back and the latch carries on. A hold does the same (D79).

**Owner ruling 2026-12-07: a window ending the warm-up is a per-room option, default off.** The room option
`arrival_window_ends` ("An open window ends an arrival warm-up", default false) keeps D57 as built: with it off a window
opening never ends a latch, and the warm-up carries on when the window closes. With it on, a window-open reading ends that
room's latch (`core.arrival.window_ends_warmup`): while the house is paused the room is put back as found under the same
rules as an expiry and `hearth_arrival_expired` fires with `reason: window`; once the pause has ended the latch simply ends
and the schedule takes the room, as for any other end. The room is marked done for that request (`done_for`), so it does not
restart when the window closes; only a new `hearth.expect_arrival` call, which is a new request, plans it afresh. This is
not the `overridden` flag, which stays a person's change alone. With the option on, a window that is already open at the
start time makes the room wait rather than start and end at once (the reading chosen; the ruling names only a started
latch). In both settings a VTherm that is unavailable or not ready (D66) never ends a latch, and its window reading is
ignored while it is.

The global kill switch, a room's schedule or preheat switch turned off, observe on, a person's change, or any dormancy
other than `paused` ends the latch without restoring. A person's change holds for as long as that arrival is live: an
ETA sensor that calls `expect_arrival` again (a new request, same arrival) does not start the room over their change.
The room forgets it when the arrival ends (expired, cancelled or the pause over), so the next arrival is a fresh one. The arrival itself is held by the global state and persisted, so a
restart carries on and a reload does not write twice.

## D72. Arrival warm-ups feed the warming rate

An arrival warm-up is a clean heating run: the largest deficits the house sees under full load, which is the evidence the
warming-rate fit is short of. A paused room's run used to be tainted by dormancy; a driving room's is not, and it carries
on through the pause ending. The arrival itself writes no ledger entry, no boost event, no schedule hint and no
stand-down. A person's change after arriving follows the normal override rules, and the last ETA the room was told about counts
as a warm-by time when attributing a bump (up to six hours after it), so a bump just after the ETA is a
`preheat_shortfall` as after any warm-by time. A human change while the room is driving
under a pause ends the latch and stands the room down as an override; an automation's change under a pause is ignored,
as every change under a pause is.

## D73. Arrival state is visible on a house sensor and on each room

`binary_sensor.hearth_arrival_expected` (owner entry only): on while an arrival is live; attributes `eta`, `source`,
`expires`, `rooms_started`, `rooms_waiting` (each with its start time) and `rooms_skipped` (rooms left alone because
their thermostat is off and `arrival_turn_on` is off, D70). `sensor.hearth_<room>_next_block` gains
`arrival_eta`, `arrival_start`, `arrival_latched` and reads "arrival preheat since HH:MM" while latched. The dormant
binary sensor keeps reason `paused` and gains `arrival_preheat: true`. All times are UTC ISO strings, as every Hearth
attribute.

## D79. `hearth.hold`: an instruction Hearth follows and forgets

Hearth does not carry the rules for every scenario: it provides the mechanism and the signals and the away automation
decides who, when and whether. `hearth.hold` (`rooms`, `preset` default comfort, `until` or `minutes`, optional `warm_by`
and `reason`) keeps rooms on a preset until a set time. `minutes` counts from `warm_by` when one is given, otherwise from
now (`core.hold.resolve_hold`). With `warm_by` the room starts at warm-by minus its own lead (the same lead normal
preheat would use for that preset); without it, at once. `hearth.clear_hold` ends one early.

- Blocks that would start inside the hold are skipped, and preheat, skip and setback do not drive the room. At the end the
  room applies whatever block is current then.
- A hold that starts while a forecast skip is active ends the skip (`end_reason: hold`, nothing written for it): an explicit
  instruction outranks the skip, and the room goes back to the schedule's current block when the hold ends (D25).
- It is never learnt from: no ledger entry, no boost event, no stand-down. Heating runs inside it still feed the
  warming rate. A boost stays a signal Hearth learns from (D60 unchanged).
- It acts in a paused house (preset and adaptive writes only) and survives the pause ending (D46 amended by D71). A hold
  that ends while the house is still paused puts the room back to what it found, as an arrival does, and fires
  `hearth_arrival_expired` as well as `hearth_hold_ended`; otherwise the schedule applies the current block.
- A hold that runs out or is cleared in a paused house while the VTherm is unavailable or not ready is kept, marked
  `ending`, until the VTherm is back; then it is put back and both events fire once (see D71, D66). Survives a restart.
- An open window, safety or central frost make a hold wait, and it still ends at its own time. A person's change (or an
  automation's change on a room that is not paused) during a started hold ends it as an override (`why: override`)
  and is learnt as a normal override.
- **Owner ruling 2026-12-07: a person's change also ends a hold that is still waiting.** A hold that has not started
  (waiting for its `warm_by` start, a window, or an off thermostat) used to ignore a change made meanwhile, and at its
  start wrote its preset over the person's setting and cleared their stand-down. Now a change classified as a person's by
  D47 (user-attributed; not an automation's, not Hearth's own write, not the Scheduler's) ends it with
  `hearth_hold_ended` reason `override`, in a paused house or a home one, and the hold record is persisted so this holds
  across a restart during the wait. An automation's change never ends a waiting hold. A `hearth.hold` call afterwards is a
  fresh instruction. The rule is `core.hold.change_ends_hold`. A person's boost (`hearth.boost` or VTherm's timed preset)
  does not go through this path, and does not end a started hold either.
- **Owner ruling 2026-12-07: a hold turns an off thermostat on only if the room's `arrival_turn_on` option is on (D70).**
  In a paused house a hold on an off thermostat waits, with nothing written, and starts when somebody turns the thermostat
  on; with the option on it turns it on first, as it always did.
- One hold per room. A new call replaces the old one (`why: replaced`); if the old one had started in a paused house the
  new one carries its restore record (and the preset the room is still on), so the room still goes back to what it was
  before any hold, even if the new one is still waiting for its start when it is cleared or runs out, or is itself
  replaced. Persisted across restarts. Observe-only rooms make no hold.
- `next_block` gains `hold` (preset, warm_by, until, reason, started) and reads "comfort until 22:15 (hold)" once started.
  `hearth_hold_ended` carries room, entry_id, vtherm and `why` (expired, override, cleared, replaced).

## D80. The missed block

`sensor.hearth_<room>_next_block` gains `missed_block` (preset, started, ended): the most recent warm-by block that
ended while the house was paused (`core.missed.update_missed`). It stays set when the pause ends, so an automation that
sees the house come back can read it and decide whether to ask for a hold, and it clears when the room's next warm-by
block starts. Hearth reports it and never acts on it. A block that ends with the house home is not missed. It is
persisted with the room's state.
## D78. Room profiles: a named alternative way of using a room

A room can be used outside its normal pattern for a while: guests in the Office, a child home sick, a room being
decorated. Before this the swap was an automation changing the room's Scheduler entities, the eco temperature and the
learning switch one at a time, which could half-apply, and a schedule Hearth did not know about could be switched back
on behind it (5 and 6 December). A **profile** is Hearth's own, saved with the room: a name, the Scheduler schedules the
room follows while it is on, an optional night temperature, and whether Hearth learns from manual changes and runs the
forecast skip meanwhile. Hearth decides what a profile is; an automation decides when it is on.

**Defined in the UI, one config subentry per profile** on the room's entry (add, edit and remove from the room's
*Profiles* list). Name (not empty, not `Normal`, unique in the room ignoring case), Schedules (Scheduler `switch`
entities, at least one), Night temperature (optional, not above the room's comfort band maximum), Learn from manual
changes (default off) and Forecast skip (default off). Nothing else edits a profile, and an automation cannot. A change
to a subentry reloads the room through the entry's existing update listener, once.

**Switched by `select.hearth_<room>_profile`**: options `Normal` plus each profile's name. The select is the only way a
profile becomes active. Hearth runs no timer for a profile, offers no per-use override (a different night temperature is
a change to the profile, or another profile) and never reverts one by itself; the select stays where it was put until
something sets it. The choice is stored in the room's store by the profile's subentry id, so it survives a restart and a
reload, and a renamed profile stays selected under its new name. A profile that has been deleted is gone: the room reads
as `Normal` after the reload (the spec says nothing else, so no other fallback), and a night temperature it wrote is put
back as below.

**What the room follows.** `HearthRoom.source_ids` is the one seam: the selected profile's schedules while one is on, the
room's own otherwise. `known_source_ids` is every schedule Hearth knows for the room (its own and every profile's). Hearth
keeps all of the known ones switched off while it drives the room, so a profile's schedules are off before the profile is
ever selected, and a profile schedule switched on by anyone is switched off again (D48 applies to every one Hearth keeps
off). A schedule that also drives a climate entity that is not a Hearth room with its schedule switch on is not switched
off while it is not the one in use, because that would stop the other room (the repair below says so). Selecting a profile
re-derives the schedule from its entities at once; the schedule that was derived from the old ones is not a fallback for
the new, so a profile whose schedule is missing leaves the room with no schedule, not the normal one, and nothing is
handed back. A room on the `explicit` schedule source has no Scheduler schedules to swap: its profiles do nothing, and
the select says so in the diagnostics. A room with only a stored schedule and a profile follows the profile's schedules
while it is on and its stored schedule again after `Normal`.

**Hand-back.** On unload, removal, the global switch going off, the room's schedule switch going off or observe going
on, the room's own schedules are handed back on exactly as before (D31 to D37, D75) while `Normal` is selected. A schedule
that belongs only to a profile is handed back **only if Hearth found it on** when it took it over; it is normally off, and
switching it on beside the room's own would start two schedules. The list of those is kept in the room's store, so a
restart between the take-over and the hand-back does not lose it.

**Owner ruling 2026-12-07: with a profile selected, Hearth hands back whatever the room was running.** The selected
profile's schedules are switched on and the room's own stay off (`core.profile.handback_ids`); taking the room back
switches them off again as before. The "found on" rule does not apply to the selected profile (its schedules are normally
off, and are what the room was running), but "safe to switch" does: only a schedule Hearth actually holds off is handed
back, so one it never switched off because it also drives another climate entity is left alone. So that the schedule Hearth
itself switched on is not read as "found on" when it takes the room back, and later handed back beside the room's own under
`Normal`, the handed-back ones are remembered (`profile.handed` in the room's store) and ignored by the found-on check at the
next take-over. Removing a room hands back the selected profile's schedules too (read from the room's store, as the room is
gone by then), leaving out any that also drive another climate entity: the unload before it knew whether Hearth held those
off. The night temperature is not carried over by a hand-back; eco goes back under the rule below.

**Switching.** Selecting a profile, or `Normal`, clears the stand-down and the applied-block memory, so the current block
of the new schedule is applied in the same evaluation (compare D46); preheat for the next warm-by block runs as normal. A
dormant room (paused, away, safety...) writes nothing: it applies the block, and the night temperature, when it resumes
(D46 already makes a resume apply the current block).

**Night temperature.** While a profile with one is on, Hearth writes it to the VTherm's eco preset number and records
what was there (`found`) and what it wrote (`written`). When the profile ends it puts `found` back only if the number
still holds `written` (the D61 rule); if someone changed it meanwhile theirs stands. Moving from one profile straight to
another keeps the original `found`; an eco edited between the two becomes the new normal. It is written only when Hearth
drives the room (global switch on, not observing, schedule switch on) and the room is not dormant; the global switch off
and a paused house are the two dormancies that still let the old value go back, because the profile has ended and the spec
says the value goes back then (a profile still on writes nothing to a paused room). If the cold-morning setback is
active when the value changes or goes back, it is ended first (so it does not put a stale value back); eco is judged
as it was before the setback raised it, so a setback that is active as the profile ends neither hides the record nor
leaves the profile's value as the new normal; the setback's own bedtime decision then works from the profile's value,
as the spec asks. **Owner ruling 2026-12-07 (this replaces "unloading the room does not restore eco"):** when a room's
config entry is **disabled or removed** while a night temperature is in force, eco is put back under the same rule (only if
it still equals what Hearth wrote, the setback ended first), whatever the room's dormancy; an ordinary reload (an options or
subentry change, Home Assistant restarting or stopping) does not restore, and the profile and its record survive it, as
before. Home Assistant sets `entry.disabled_by` before it unloads a disabled entry, so `async_unload_entry` restores
when `disabled_by` is set; a removal unloads like a reload and is only visible afterwards, when Home Assistant has deleted
the entry and calls `async_remove_entry`, so the restore for a removal is made there, by a short-lived room built from the
saved store. If the eco number is unavailable at that moment nothing is written (a blind write could clobber a value
Hearth cannot see) and the record is kept in the store, so it goes back the next time the room loads. The clamp is the room's comfort band maximum; a value above it
(the band was lowered after the profile was saved) is refused, logged once and tried again on the next reload.

**Learning.** With a profile on whose "learn from manual changes" is off, a manual change or boost still stands Hearth
down exactly as usual, but writes no ledger entry, no boost event and no schedule hint (ignored with reason `profile`).
The room's own override-learning switch keeps its existing meaning (off: no stand-down either) and is checked first.
Warming-rate runs are not affected: warm-ups always feed the model. **Forecast skip** runs only if both the room's skip
switch and the profile say so, and a profile's schedule marks its first morning block skippable only if the profile turns
the skip on, so by default a profile's first morning is followed as written.

**Checks, raised as repairs when the profile is saved.** The three checks the room's own schedules have, run for every
profile whether or not it is on (an evaluation, so also when the schedules change or a peer room's switch changes, and
the repair clears when the cause is fixed): two of a profile's schedules claim the same day
(`profile_day_conflict`), a slot that is not a preset change or has a sunrise/sunset time
(`profile_unsupported_action`), and a schedule that also drives a climate entity that is not a Hearth room with its
schedule switch on (`profile_shared_source`). Issue ids are `<key>_<subentry id>`; they carry the profile's name. A
schedule that is missing or unavailable is not judged. The entity pickers in the form only offer Scheduler `switch`
entities, so "not a Scheduler entity" cannot be saved; "does not exist" and "targets a different climate" are read as
"unavailable" and "shared source".

**Where it shows.** `select.hearth_<room>_profile` (attributes `in_force`, `schedules`, `night_temperature`,
`learn_from_manual_changes`, `forecast_skip`), `sensor.hearth_<room>_next_block` (attributes `profile`,
`profile_in_force`; `source_entities` is the schedules in use), the config-entry diagnostics (`profile`) and
`hearth_diagnostic` events of kind `profile`, `profile_night`, `profile_removed` and `profile_inactive`.

Not built here: profiles in an ha-chauffage room (a later release; the schedule is the only part that is a pointer, and
`source_ids` is where it would change), and the Home Assistant automation that drives the select (README example).


## D82. A write that fails is owed, not applied

On 2026-12-07 Home Assistant refused further events while an automation was setting 13 thermostats' HVAC modes at start
(its "more than 10000 events were queued" guard). Hearth's preset write to the Office raised, and the room's state
afterwards said the eco block had been applied, with a write-log entry for it. Nothing retried it and the room stayed on
the wrong preset until corrected by hand.

**Rule.** A call to the outside world that fails (the service raised, or the wrapper returned False) leaves Hearth's state
saying the write is still owed. `applied_key`, `applied_at`, `last_written`, `last_write`, restore records, the arrival
latch, a hold's `started_at`, a skip's or setback's active flag, `_managed_ids` and `_taken_ids` do not advance. The
decision that led to the write is made again on the next evaluation, which finds it still wanted and writes it.

**The write log.** The log is written before the call, because the VTherm's state change can reach `_on_vtherm_change`
before the call returns and has to be read as Hearth's. If the call then fails the record is taken back
(`WriteLog.discard`, by identity). The alternative, recording only after success, would let that early state change read
as a person's. A record left behind by a write that did not happen is worse: a person setting the same preset within
`write_match_window_s` would pass for Hearth. The cost of taking it back is the call that raised after the change had
landed anyway, which now reads as a change by somebody else; the failure seen in the house is raised before anything is
sent, and a change Hearth did not expect is the safer error.

**The retry.** A failure arms one re-evaluation of the room after `write_retry_s` (Tier 3, default 30 s), never more than
one pending per room, cancelled when the room unloads. A retry that fails again waits twice as long as the last, up to
`poll_interval_min`, and the counter starts over when an evaluation gets everything written (`core.retry.retry_delay`).
Nothing re-evaluates at once after a failure: a write that keeps failing costs one attempt per delay, plus whatever the
room's other triggers (VTherm events, the poll) ask for anyway. The log says the first failure of each write, then at most
once per `write_failure_log_min` (Tier 3, default 15) with the number of attempts, then once when it goes through
(`core.retry.WriteFailures`). `diagnostics` lists what is owed (`writes_owed`).

**Paths.** The schedule block (`applied_key`), preset and preset-number writes, the arrival and hold start (and the thermostat
turned on before them), the put-back at the end of an arrival or hold (the latch or hold stays, marked `ending`, and goes
again; each step is marked done so a retry does the steps that are left), a hold that comes back from a window or safety,
the forecast skip's start and end, the setback's decision and restore, the profile's night temperature, the Scheduler
switches at take-over, hand-back and re-assert, and the restore of a `hearth.boost` temperature. A start that turned the
thermostat on and then failed to set the preset remembers that for 15 minutes (`pending_restore`), so the retry, which finds
the thermostat on, still turns it off again when it ends. A write that is refused rather than failed (outside the band, no
number entity) is not retried: asking again is refused again.

**Not covered.** The hand-back on unload, and a room's removal: there is no later evaluation, so a switch-on that fails is
logged and the schedules are left off.

## D83. Entities publish only when something changed

D56 gave each room entity a fingerprint so a room update that changed nothing wrote nothing. Two things were left. The three
house-level entities (`binary_sensor.hearth_arrival_expected`, `sensor.hearth_time_to_comfort_max` and the two global
switches) wrote on every update of every room, and a state write fires `state_reported` even when nothing changed, so each
room evaluation added one write per house entity, per room. And the fingerprint compared Python values: `1`, `1.0` and `True`
are equal in Python and three different attribute values in Home Assistant, so a change from one to another would have been
skipped.

`entity.PublishOnChange` is the one place that decides. `publication(entity)` is the entity's availability, state, icon,
capability attributes, state attributes and extra attributes as sorted-key JSON text (a non-JSON value by its text), so it
compares what Home Assistant would write. `_publish_if_changed()` is what an update signal calls; it writes only if that
text differs from the last write. `async_write_ha_state` is overridden to record what it wrote, whoever calls it (Home
Assistant's first write, a switch or select handler), so the comparison is always with what is on screen. A value that cannot
be written out as text means "unknown" and is written. `HearthEntity` (every room entity, including the profile select)
and the house-level entities use it; a room entity ignores another room's update by entry id before it gets that far.
Entities that read the clock still update, because they are compared on each update and a different value is a write; they
are not woken by the clock itself, as before.

A room evaluation that changes nothing now writes no Hearth entity at all (before: the two house entities, once each).
The user handlers (switch, number, select) publish only if their entity has not already been published by the evaluation
they triggered.

Looking for a self-sustaining evaluation, none was found: a VTherm state change asks for one evaluation, and an evaluation
that changes nothing writes nothing to the VTherm, so it asks for none. The only evaluation that asks for another is a
failed write (D82), and that is delayed and backs off. Coalescing the evaluations that several triggers ask for at the same
moment (the poll, a decision-time tick and a block timer) was considered and not built: it would delay a write.

## D84. A refused entity write is not published

D83 recorded what an entity wrote before the write. When Home Assistant refused the write (its guard against more than
10,000 events queued while one event dispatches, seen at the house's start on 2026-12-08), the record still said the value
was out, so the next update with the same value skipped the write and the entity kept its old value until the value next
changed. `PublishOnChange.async_write_ha_state` now records only after the write returns; a write that raises forgets the
last record, so the next update writes again. The exception still propagates, as before.

## D85. A room's own longest preheat and fastest warming rate

`max_preheat_min` (120) and `rate_max` (3.0 C/h) were house-wide Tier 3 constants. On 4 Dec 2026 (outdoor low -3.9 C) the
Living Room fell to 17.6 C overnight, wanted about 2 h 20 to reach 21.0 and got the 120-minute limit: it was about 20.5 C at
its 07:00 block and reached comfort around 07:30-08:00. In the same week the Main Bedroom and Daniel learnt warm-ups of 3-7
C/h that the 3.0 cap flattened, so their preheat started early and they overshot. Rooms differ, so both are now per-room
options (*Longest preheat*, *Fastest warming rate*), blank by default. `HearthRoom.const` returns the room's value when it
has one and the house value (`hearth: advanced:`, then `DEFAULTS`) when blank, so every reader (preheat, arrival, hold,
time-to-comfort, the warming-rate sensor) follows without its own change. A blank field is removed from the options, so
clearing it goes back to the house value.

## D86. The preheat plan says why

`PreheatPlan` carries `lead_min_uncapped`, `max_preheat_min` and `safety_factor`, and `capped` is true when the cap, not
the room, set the lead. The next-block state adds "(capped)" to the estimate, and its attributes add the uncapped lead,
`preheat_capped`, the cap, the safety factor, the rate basis, `rate_max` and the comfort target. The preheat latch records
whether its start was capped (`capped`, `lead_min_uncapped`), for D87. Diagnosing the 4 Dec morning took a history
query; the state now says it.

## D87. Late arrivals teach the preheat bucket

Preheat shortfall was learnt only from a person's reaction after warm-by (a turn-up, boost or knob turn). A room that was
late with nobody home, or with nobody bothering, taught nothing: on 4 Dec the Living Room was 0.5 C short and
`learning_preheat_shortfall` stayed 0. As each warm-by block starts, Hearth records the room's temperature against the
preheat target (the latch's target, which carries any solar discount, else the preset's). Short by `self_shortfall_min_c`
(0.3 C) or more, it adds a `late_arrival` entry to the preheat bucket at `self_shortfall_weight` (0.5, half a person's
override: Hearth's own reading of its own result), which through the existing bounded multiplier lengthens future leads.
Not learnt: learning off (and, until D95, a profile that does not learn); schedule or preheat not acting (observing, switched off);
dormant or a window open; a stand-down, skip, arrival or hold; a change from outside in the last `learn_max_run_min`
(240), whose own entry says what was wanted. **Not learnt when the start was capped:** the limit, not the warming
estimate, made the room late, and a bigger safety factor would not start it any earlier (once the limit is raised it would
overshoot instead). Such a block is recorded, counted on the arrival-error sensor (`capped_7d`) and sent as a
`late_arrival` diagnostic pointing at the room's longest-preheat setting. This changes issue #13's suggestion of a
heavier weight for capped starts, for that reason. Early arrivals were not learnt here; D92 adds them. Overshoot after the
block starts is measured (D89) but does not feed a bucket.

## D88. Today's outdoor temperature reaches the comfort offset the same day

The running mean (T_rm) moves when a finished day is folded in at 00:10. From 1 to 4 Dec 2026 the mild 1 Dec (13.5 C mean)
lifted T_rm from 5.0 to 6.8 during the two coldest days, so the D65 offset lowered comfort (21.25 to 20.99) just as it
turned cold, and peaked on 5 Dec after it had warmed up. The comfort offset now uses
`T_eff = (1 - w) T_rm + w * today_so_far`, with `w = trm_today_weight * min(1, samples / trm_today_full_samples)`
(0.4 and 48, i.e. full weight after twelve hours of 15-minute samples; 0 turns it off). T_rm itself, its daily fold,
learning contexts and the skip threshold are unchanged. The blended value is recomputed every `trm_today_refresh_min`
(120) or when T_rm moves, so the comfort target does not follow every sample across a rounding boundary. Shown as
`t_rm_effective` on the running-mean sensor. Two tests sat exactly on the 21.25 rounding boundary at T_rm 7.5 and moved to
7.0.

## D89. Per-room performance figures

Four sensors per room, all `state_class: measurement` so Home Assistant keeps long-term statistics:

- **Arrival error** (C): target minus room temperature as each warm-by block starts (D87 records it). Blocks that started
  more than `arrival_observe_window_min` (10) ago when first seen (Home Assistant was down) are not judged. Observing
  rooms are recorded but left out of the sensor, and so are blocks that start while Hearth is not running the room (D93).
- **Overshoot** (C): from the start of a warm-by block, when the room first reaches target (within
  `learn_reach_tolerance`) the peak over the next `overshoot_window_min` (90) is followed; overshoot is the peak above target.
  The block ending first closes it. Minutes to reach target are kept on the record.
- **Heat loss rate** (1/h): k in dT/dt = -k (T_in - T_out), fitted over each stretch with no heating, as
  `ln((T0 - To) / (T1 - To)) / hours` with the stretch's mean outdoor temperature. A stretch starts `cooling_settle_min` (30)
  after heating last ran (the radiator is still warm), ends when heating starts, the window opens, readings stop for more
  than 15 minutes, or the room warms `cooling_gain_tolerance_c` (0.2) above its lowest (sun, cooking, people); it counts if
  it lasted an hour, started 5 C or more above outdoor and fell 0.3 C or more. The sensor is the median of the last 10.
- **Heating minutes per degree-day**: minutes the VTherm reported `heating`, per degree-day (base 15.5 C, as on the house's
  efficiency row), for yesterday. Integrated between evaluations (left Riemann, gaps capped at 15 minutes, split at local
  midnight). None on a day under 0.5 degree-days or with under 18 hours of outdoor readings. A share of boiler time, not
  energy: Tado valves report idle while part-open, and a non-calling zone heats on another zone's call.

No combined score: it would hide which figure moved. To keep D83, the attributes carry only settled values (finished days,
fitted stretches, the start of a stretch in progress), never running totals. State lives in `mechanisms.performance`
and survives restarts.

## D90. House values on the Hearth device

Five Tier 3 values a person tunes after watching a week of heating are entities on the *Hearth* house device, next to
`switch.hearth_active` and `switch.hearth_paused`, so they change without editing YAML or restarting:

| Entity | Key | Default | Range |
|---|---|---|---|
| `number.hearth_longest_preheat` | `max_preheat_min` | 120 min | 15-480, step 5 |
| `number.hearth_fastest_warming_rate` | `rate_max` | 3.0 C/h | 0.5-15, step 0.1 |
| `number.hearth_stand_down_length` | `standdown_timeout_min` | 180 min | 15-720, step 15 |
| `number.hearth_today_s_outdoor_weight` | `trm_today_weight` | 0.4 | 0-1, step 0.05 |
| `switch.hearth_learn_from_automations` | `learn_from_automations` | off | |

Precedence: a room's own option (D85, the first two only), then a value set on the device, then `hearth: advanced:`, then
`DEFAULTS`. Only values set on the device are stored (`hearth.global`, `settings`), so a key never touched keeps following
the YAML. When both are set the device wins and the log says so once at startup, so a YAML edit that seems to do nothing is
explained. Each entity's `source` attribute says where its value came from (`device`, `yaml` or `default`), with the
`default` and the `yaml_value`.

A change reaches every room at once (the global update re-evaluates them). A stand-down already running keeps the end it was
given; a preheat already latched keeps its start. The today's-weight change bypasses the two-hour refresh of the blended
running mean (D88), whose cache is keyed on the weight.

Left YAML-only on purpose: `safety_factor` (the preheat learning already moves it by up to 25%, so a second hand on it
would make neither readable), `t_ref` (slope and offset are already per-room numbers; the pivot moves every room at once),
and the timing, guard, learning and performance internals. (`setback_reduction` was left off this list because issue #19 was
going to replace it. D91 did, and its upper limit, `setback_max_raise`, is the sixth house number.)

## D91. The cold-morning setback is sized from each room's warming rate

Found reviewing 1-9 Dec 2026: no room ever cooled to its eco temperature (eco 15 C, rooms bottomed out at 17-19 C), so the
fixed +1.0 C raise on a cold night (15 to 16) changed nothing, while the slow rooms still arrived short at warm-by (the
Living Room's 120-minute warm-up on 4 Dec). Owner ruling, 2026-12-11: eco is not set higher than it needs to be. A raise
happens only on a night the room could not otherwise warm up within its preheat limit, and only by as much as needed.

At the bedtime decision, for a room with a learnt warming rate:

1. Take tomorrow's first warm-by block before the morning cutoff, and its target (`preheat_target_for`, less the solar
   discount, as preheat does). No such block: no raise, reason `no_warm_by_block`.
2. Take the rate from the same `warming_rate` call and bounds as preheat, at the coldest 06:00-09:00 forecast temperature.
3. `gap = rate x max_preheat_min / 60 / safety`, with the safety factor and its learning multiplier that preheat uses.
   `start_needed = target - gap`.
4. If eco is already at or above `start_needed`: no raise, reason `recovery_fits`. The cold-morning number does not gate a
   learnt room; this check replaces it.
5. Otherwise eco goes to `start_needed` rounded up to the 0.5 C setpoint step, held to eco plus `setback_max_raise` and to
   the eco ceiling (band maximum, never above comfort). Reason `recovery_sized`; `raise_limited` is true when the maximum
   raise was what held it. A target at or below eco after the caps is `no_headroom`.

Rounding tolerates 0.05 C: a start of 17.52 C is 17.5, not 18.0. A hundredth of a degree is not worth half a degree of
wasted eco, and the safety factor covers it many times over.

Rooms with no learnt rate (fewer than two clean runs) keep the old rule: the cold-morning threshold, then a fixed raise of
`setback_fallback_raise` (1.0 C, a Tier 3 value). A stale or missing forecast changes nothing and retries inside the late
window, as before. The restore at 09:00, the D82 write-failure handling and the late-decision window are unchanged.

`setback_reduction` is renamed `setback_max_raise` and is now only the upper limit on a sized raise (default 2.0 C). It is
a house value on the Hearth device, `number.hearth_largest_setback_raise` (0.5-6.0 C, step 0.5), with the D90 precedence:
device, then `hearth: advanced:`, then the default. The old YAML key `setback_reduction` is still read as `setback_max_raise`
with a one-time deprecation warning in the log; the new key wins if both are set. A change on the device re-evaluates the
rooms, but a setback already applied keeps the eco it wrote until its restore.

It shares one budget with `max_preheat_min` (D85): a longer preheat limit closes more of the gap by heating, so the raise is
smaller or none. Raising the limit from 120 to 180 minutes at 1.5 C/h and a 21.0 C target lowers the start needed from
18.4 C to 16.7 C.

The setback sensor gains `rate_used`, `rate_basis` (`learned` or `fallback`), `start_needed`, `warm_by_block`,
`forecast_coldest` (alongside `coldest_morning_forecast`), `eco_chosen`, `raise_limited` and `max_preheat_min_used`. They are
kept in the setback state, so they survive a restart.

Not in scope: using the heat loss rate (D89) to predict whether the room would cool to eco overnight at all.

## D92. Early arrivals bring the preheat bucket back down

D87 learnt one way only: a room short at warm-by lengthened future leads, and nothing ever shortened them. In the week
before 23 Dec 2026 the Main Bedroom was at target long before its blocks and 1.2 to 2.6 C over at warm-by, Daniel's 0.9 C
and Jessica's 0.6 C, and the preheat bucket for each stayed where the last late morning had left it. A correction that can
only grow is a ratchet, so an early arrival is now the same evidence the other way.

**Measuring it.** While a preheat latch holds, Hearth notes the first evaluation at which the room is within
`learn_reach_tolerance` of the latch's target (`reached_at` on the latch). As the block starts, `early_min` on the arrival
record is how many minutes before warm-by that was. Some of that is meant: the safety factor exists to get the room there a
little ahead. Of a lead of L minutes, `L x (1 - 1 / safety_factor)` is that margin (13.5 minutes of a 103.5-minute lead at
1.15), and only time at target beyond it is the estimate's error. The margin uses the base safety factor, not the learnt
multiplier: otherwise a lead lengthened by late arrivals would widen its own allowance and never be called early.

**Learning from it.** Beyond the margin by `self_early_min_min` (5 minutes) or more, the block is an `early_arrival` entry
in the preheat bucket, direction down, at `self_shortfall_weight` (0.5, as a late arrival). Its magnitude is in degrees so
that it weighs against late arrivals in the same unit: the excess minutes at the pace the room really warmed (start
temperature to target over the minutes it took). 1.5 C in 73.5 minutes, 16.5 minutes too soon, is 0.34 C. The bucket's
existing rules do the rest: three events' worth of evidence pointing one way before any correction (six at half weight), a
multiplier bounded at 25% either side, applied only with `apply_learned_corrections` on.

The refusals are D87's (learning off, schedule or preheat not acting, a stand-down, skip, arrival or hold, a change from
outside during the warm-up), with two differences. A capped start is still learnt when it arrives early: the limit did not
cause that, the estimate did. And only a latch the plan started counts (`why: plan`): a warm-up a boost handed over already
warm (D63) says nothing about the estimate. A block that is short at warm-by is late, whatever happened before it; late
and early are never both recorded.

**The storm window.** A late arrival starts the storm window, so that a person's bump soon after is not the same shortfall
counted twice. An early arrival does not: a person turning the room down on a morning it arrived early was learnt from
before 0.8.4 and still is. `Ledger.last_entry_at` takes the kinds to skip.

On the arrival-error sensor: `early_7d` counts the blocks (whether or not they were learnt from) and
`early_threshold_min` is the 5 minutes. Each record carries `early_min` and, when early, `early_excess_min`.

Not in scope: correcting the warming-rate fit itself from these blocks, and learning from overshoot after the block has
started (a different cause: the valve and the radiator's stored heat, not when the warm-up began).

## D93. The figures leave out blocks and days Hearth was not running the room

Found on 26 Dec 2026, three days into a trip with the house paused and most rooms on frost: the Living Room's arrival
error read 5.0 C, `mean_7d` 1.95 and `late_7d` 5 of 8. Every one of those was a morning block starting in an empty house
Hearth had been told to leave alone. Nothing was learnt from them (D87 already refused a dormant room), but the D89 sensors
judged them, so the figures meant to say how well the warm-ups are going said how cold an unheated house is.

- **Arrivals.** A block that starts while the room is dormant for any reason (paused, away, a window open, the thermostat
  off or unavailable, central frost) is still recorded, with `dormant` set to the reason, and is left out of the arrival
  error and overshoot sensors and their 7-day figures. `not_judged_7d` counts them. No overshoot is followed for it.
  A paused room Hearth is warming on purpose (an arrival or a hold, D70) is judged as before.
- **Heating per degree-day.** The day's tally counts the minutes Hearth was not running the room (`dormant_min`). A day
  with more than `tally_max_dormant_min` (720) has no per-degree-day figure: a house on frost heats for next to nothing
  per degree-day, which would read as a very efficient day. An open window is not counted here. It is part of an ordinary
  day, and the heating it wastes belongs in the figure.
- **Heat loss rate** is unchanged: a stretch with no heating is a fair measurement whoever caused it.

Records written before 0.8.4 carry no flag and cannot be told apart afterwards, so the blocks and days already stored from
a pause stay in the 7-day figures until they are a week old.

## D94. An arrival or a hold may warm up for longer than the daily limit

*Longest preheat* (D85, D90) is sized for a room coming off its night temperature: 120 minutes for the house, more for the
slow rooms. `hearth.expect_arrival` and a hold with `warm_by` used the same limit, and a house that has been empty for a
week is much colder than that. On 26 Dec 2026, with the house on its trip settings, the En Suite's time to comfort read 296
minutes against a 180-minute limit and the Kitchen's 213 against 150: an arrival planned from those would have started on
time by its own rules and been cold at the ETA.

`arrival_max_preheat_min` (360) is the limit for a warm-up Hearth is told about ahead of time: an arrival planned for the
ETA itself (`at_eta`) and a hold's warm-by. The limit used is the longer of it and the room's longest preheat, so a room
given a longer daily limit of its own is never shortened by it. A block that follows the ETA (`next_block`) keeps the
ordinary limit, because it is planned as normal preheat would plan it. It is the seventh house value on the Hearth device,
`number.hearth_longest_arrival_warm_up` (30-720 minutes, step 15), with the D90 precedence: device, then
`hearth: advanced:`, then the default. There is no per-room option: the daily limit already has one, and the larger wins.

Six hours on a preset is the cost of being wrong about an arrival that never comes, and `arrival_hold_min` already bounds
that from the other side. `sensor.hearth_time_to_comfort_max` stays uncapped, for an automation deciding when to call.

## D95. A profile's learning setting does not stop Hearth learning from its own arrivals

A profile's option is *Learn from manual changes* (D78): a guest turning the dial should not teach Hearth the room's normal
comfort. D87 read the same flag, so with the holiday profiles on (learning off, because the family's days are different)
every late arrival was marked `learning_off`. A late or early arrival is not a manual change. It is Hearth's own reading of
its own warm-up, and the room's radiator warms it no differently under another profile's schedule. Arrival learning (D87,
D92) now follows the room's override-learning switch only. A person's changes under such a profile are still ignored with
reason `profile`, exactly as before.
