# Hearth

[![CI](https://github.com/Bibbleq/HA-Integration-Hearth/actions/workflows/ci.yml/badge.svg)](https://github.com/Bibbleq/HA-Integration-Hearth/actions/workflows/ci.yml)
[![hacs](https://img.shields.io/badge/HACS-custom-orange.svg)](https://hacs.xyz)

Adaptive comfort and forecast-aware heating control for
[Versatile Thermostat](https://github.com/jmcollin78/versatile_thermostat) (VTherm),
as a Home Assistant custom integration.

Hearth sits *outside* VTherm and drives it through public entities only:
it writes the per-preset temperature numbers (`number.<vtherm>_preset_comfort_temp`
and friends) and switches presets with `climate.set_preset_mode`. It never writes a
raw setpoint. Disable Hearth and VTherm carries on with the last preset temperatures.

Four mechanisms, delivered as four phases, each behind its own switch:

| Phase | Mechanism | Default |
|---|---|---|
| 1 | **Adaptive comfort offset**: the comfort target follows a running mean of outdoor temperature (EN 16798 running mean), warmer inside when it has been colder outside (D65) | on |
| 2 | **Forecast skip** and **setback depth**: skip the morning heat when the day will do it for free; an overnight setback raised just enough before a cold morning for the room to warm up in time | off |
| 3 | **Warm-by schedule** with **learned preheat**: blocks say when a room should *be* warm; Hearth learns how fast each room warms and starts early enough | off |
| 4 | **Override learning**: manual changes are recorded in a correction ledger (record-only; application is a separate flag, off) | off |

> **Status: early.** All four mechanisms are implemented and covered by tests against a simulated
> VTherm, but Hearth has not yet completed a heating season on a live system. Start with phase 1 on one
> room and keep an eye on it. Hearth is an independent project, not affiliated with Versatile Thermostat.

See [DECISIONS.md](DECISIONS.md) for what was chosen where the design left options open, and
[BUILD-REPORT.md](BUILD-REPORT.md) for what is done, untested and worth checking on a live system.

## Install

**HACS (custom repository)**

1. HACS > Integrations > three dots > *Custom repositories*
2. Add `https://github.com/Bibbleq/HA-Integration-Hearth`, category *Integration*
3. Install *Hearth*, restart Home Assistant

**Manual**: copy `custom_components/hearth` into your `config/custom_components/` and restart.

Then *Settings > Devices & services > Add integration > Hearth*. One Hearth room per VTherm.

### VTherm prerequisites

- VTherm 8.0 or newer (built and verified against 10.4).
- The VTherm must expose its own preset temperature numbers. In the VTherm's config, **untick
  "use central configuration" for preset temperatures**; otherwise `number.<vtherm>_preset_comfort_temp`
  does not exist and Hearth reports the room as dormant (`no_preset_entities`, with a Repair). The numbers are only
  needed to write, so a room that is observing does not need them.
- Presence, window, safety and overpowering stay VTherm's job. Hearth is dormant while any of them is active.
- The TRV side must be a plain actuator with no early-start or smart schedule of its own (on a Tado estate: flat
  temperatures in the Tado app, Early Start off). Hearth's preheat must be the only warm-up brain.

## Configuration tiers

**Tier 1, runtime entities** (per room unless noted): change them from the UI at any time.

| Entity | Default | Purpose |
|---|---|---|
| `switch.hearth_active` | on | Global kill switch (one for the whole integration). Off hands every room back: Scheduler schedules Hearth switched off are switched back on |
| `switch.hearth_paused` | off | Global pause (one for the whole integration). On makes every room dormant (`paused`) but keeps ownership: Scheduler schedules Hearth switched off **stay off**. Off puts each room straight back on its current schedule block. See [Working with occupancy / home-away automations](#working-with-occupancy--home-away-automations) |
| `switch.hearth_<room>_observe` | off (on for a new room) | Observe only: the room learns but Hearth writes nothing to it. See [Observing a room before taking it over](#observing-a-room-before-taking-it-over) |
| `switch.hearth_<room>_adaptive_comfort` | on | Phase 1 |
| `switch.hearth_<room>_forecast_skip` | off | Phase 2 |
| `switch.hearth_<room>_setback_depth` | off | Phase 2 |
| `switch.hearth_<room>_schedule` | off | Phase 3: Hearth owns preset switching for this room |
| `switch.hearth_<room>_preheat` | off | Phase 3: warm-by blocks start early (needs schedule on) |
| `switch.hearth_<room>_override_learning` | off | Phase 4: record overrides in the ledger |
| `switch.hearth_<room>_apply_learned_corrections` | off | Phase 4: apply bounded corrections from the ledger |
| `select.hearth_<room>_profile` | Normal | Room profile (D78): `Normal` or one of the room's profiles. See [Room profiles](#room-profiles) |
| `number.hearth_<room>_adaptive_slope` | 0.15 | C of comfort added per C the running mean is below 10 C (taken off per C above it, D65) |
| `number.hearth_<room>_skip_threshold` | 18 C | Forecast high at or above which the morning heat is skipped |
| `number.hearth_<room>_max_offset` | 1.5 C | Cap on the total adaptive offset |
| `number.hearth_<room>_min_indoor_floor` | 16 C | Below this, no skip starts and any active skip aborts |
| `number.hearth_<room>_cold_morning_threshold` | 2 C | Coldest 06:00-09:00 forecast hour below which a room with no learnt warming rate gets the fixed 1.0 C setback raise. Rooms with a learnt rate ignore it (D91) |

**Tier 2, config entry options** (*Configure* on the integration): target VTherm, room name, weather
entity, outdoor sensor override, workday sensor, baseline comfort temperature, comfort band min/max (the hard clamps),
affected presets, baseline boost temperature, solar-gain flag, skip decision / skip end / bedtime decision
times. The schedule (phase 3) is also stored here, edited via the `hearth.set_schedule` service, or taken from
HA Scheduler entities instead (`scheduler_entity_ids`, `warm_by_presets`, `skippable_first_morning`; see
[Using the Scheduler card as the schedule source](#using-the-scheduler-card-as-the-schedule-source)).

**Schedule source** (`schedule_source`, D75) says where a room's weekly schedule comes from. *Scheduler schedules*
(`scheduler`, the default, and what every room saved before the option existed reads as) follows the Scheduler
entities picked in the same form; with none picked it follows the schedule stored with `hearth.set_schedule`, exactly
as before. *Explicit* (`explicit`) follows the stored schedule only: any Scheduler schedules still picked are ignored
(and handed back to Scheduler if Hearth had switched them off), and are kept in the options so you can switch back.

**Arrival options** (per room, both off by default). *Arrival turns the thermostat on if it is off*
(`arrival_turn_on`): off, an expected arrival leaves a room whose thermostat is off alone and lists it under
`rooms_skipped`; on, Hearth turns the thermostat on to warm the room. `hearth.hold` in a paused house follows the same
setting. *An open window ends an arrival warm-up* (`arrival_window_ends`): off, a started warm-up carries on through an
open window; on, a window opening ends the room's warm-up and puts the room back as found. The stay-warm time
(`arrival_hold_min`, default 60 minutes) is the third arrival option. See
[Expecting somebody home](#expecting-somebody-home).

**Cold-morning setback** (D91). At the bedtime decision (21:30) Hearth works out whether tomorrow's first warm-by block
could be reached within the room's longest preheat from its eco temperature, at the coldest forecast temperature for
06:00-09:00 and the room's learnt warming rate. If it could, eco is left alone (`recovery_fits`). If not, eco goes up by
just the shortfall, rounded up to 0.5 C and held by *Largest setback raise* and the eco ceiling (`recovery_sized`), and
goes back at 09:00. A longer preheat limit means smaller raises. A room with no learnt rate yet keeps the old rule: a fixed
1.0 C raise when the morning is below its cold-morning number.

**Preheat limits** (per room, blank by default, D85). *Longest preheat* (`max_preheat_min`) is the earliest a warm-up may
start before its block; *Fastest warming rate* (`rate_max`) is the fastest rate Hearth will believe from the room's own
warm-ups. Blank uses the house value (below), else 120 minutes and 3.0 C/h. A room that falls a long
way on a cold night needs a longer preheat (the next-block sensor says `(capped)` when the limit held a start back); a
small room with a big radiator whose warm-ups really run at 5 C/h needs a higher rate, or Hearth starts it too early.

**House values** (on the *Hearth* device, D90). Seven values every room shares unless it has its own, changed on the fly:

| Entity | Default | Meaning |
|---|---|---|
| `number.hearth_longest_preheat` | 120 min | The house *Longest preheat* (a room's own setting wins) |
| `number.hearth_longest_arrival_warm_up` | 360 min | The longest warm-up for an expected arrival or a hold with a warm-by time, used when it is longer than the room's longest preheat (D94) |
| `number.hearth_fastest_warming_rate` | 3.0 C/h | The house *Fastest warming rate* (a room's own setting wins) |
| `number.hearth_stand_down_length` | 180 min | How long a room is left alone after a change Hearth did not make (or until the next block) |
| `number.hearth_today_s_outdoor_weight` | 0.4 | How much today's outdoor so far counts towards the comfort offset (D88); 0 is off |
| `number.hearth_largest_setback_raise` | 2.0 C | The most the cold-morning setback may raise a room's eco (D91); the raise itself is sized per room |
| `switch.hearth_learn_from_automations` | off | Learn from automations', scripts' and the Scheduler's changes as well as people's |

A value set here wins over the same key under `hearth: advanced:` (the log says so at startup); a key never set here keeps
following the YAML. Each entity's `source` attribute says which applies.

**Tier 3, constants**: everything else lives in one `DEFAULTS` dict in `const.py`. Any key can be
overridden from `configuration.yaml`:

```yaml
hearth:
  advanced:
    alpha: 0.8                 # running-mean weight
    t_ref: 10.0                # C, running mean at which no offset applies
    standdown_timeout_min: 180
    max_forecast_age_hours: 3
    safety_factor: 1.15
    max_preheat_min: 120       # the house value; number.hearth_longest_preheat and a room's own setting win (D85, D90)
    arrival_max_preheat_min: 360   # the longest warm-up for an arrival or a hold's warm-by; number.hearth_longest_arrival_warm_up wins (D94)
    trm_today_weight: 0.4      # how much today's outdoor so far counts towards the comfort offset; 0 = off (D88)
    setback_max_raise: 2.0     # C, the most the sized cold-morning setback may raise eco; number.hearth_largest_setback_raise wins (D91; was setback_reduction)
    learn_from_automations: false   # true: learn from automation-made changes too
    source_reenable_grace_s: 15     # a preset change this soon after a Scheduler source comes on is the Scheduler's
```

Unknown keys are ignored with a warning. Nothing in Tier 3 is required for sane behaviour.

## Entities

Each room is a device named *Hearth \<Room\>*. Diagnostics (read-only):

| Entity | Meaning |
|---|---|
| `sensor.hearth_<room>_running_mean_outdoor` | T_rm in C, with today's partial mean, sample count and recent daily means. `t_rm_effective` is what the comfort offset uses: T_rm with today's outdoor so far blended in by up to `trm_today_weight` (0.4), refreshed every two hours (D88) |
| `sensor.hearth_<room>_comfort_target` | Computed comfort target (pre-quantise) with the applied offset, quantised value and last write |
| `sensor.hearth_<room>_skip_status` | idle / preview / active / aborted, with reason, threshold and forecast basis |
| `sensor.hearth_<room>_skip_preview` | Today until the decision time, then tomorrow: likely / unlikely / unknown, with the forecast basis |
| `sensor.hearth_<room>_setback_status` | idle / active, with the reason (`recovery_fits`, `recovery_sized`, `no_warm_by_block`, ...), the rate and start temperature it sized from, the eco it chose, the coldest-morning forecast, eco base and target, restore time |
| `sensor.hearth_<room>_warming_rate` | C/h at the current outdoor temperature, with model constants and run count |
| `sensor.hearth_<room>_time_to_comfort` | Minutes the room would take to reach its comfort target from now, at its own learnt warming rate (D69). An uncapped estimate (preheat's `max_preheat_min` does not apply), rounded to whole minutes, 0 at or above target, unknown while the target or the room temperature is. Attributes: `target`, `deficit`, `rate`, `basis` (`fit` / `median` / `default`) and `capped_lead` (what preheat would use). Updates while the house is paused or the room is dormant, because it only reads |
| `sensor.hearth_time_to_comfort_max` | The largest `time_to_comfort` of the rooms Hearth is driving (observing rooms are left out), with the room's name in the `room` attribute. Unknown when no room has a value. One for the house, on the *Hearth* device. For an outside automation: "how long would the house take", read while nobody is home |
| `sensor.hearth_<room>_next_block` | Phase 3: "comfort by 06:30, preheat est. 05:52", then "comfort by 06:30, preheating since 05:52" once preheat has started (D62; attribute `preheat_running`). "(capped)" after the estimate means the longest preheat set the start, not the room (D86). Attributes explain the plan: `preheat_deficit`, `preheat_rate` and `preheat_rate_basis`, `preheat_safety_factor`, `preheat_lead_min` and `preheat_lead_min_uncapped`, `preheat_capped`, `preheat_max_min`, `preheat_rate_max`, `comfort_target`. Also `schedule_source` (`scheduler` / `explicit` / `none`), `source_entities`, `source_blocked_reason` and `derived_at` |
| `sensor.hearth_<room>_stand_down` | none / until (local timestamp), with cause and the last external change |
| `sensor.hearth_<room>_learning_<bucket>` | Phase 4: decayed mean bias in C per bucket (`preheat_shortfall`, `slope_error`, `skip_failure`, `baseline_error`) with evidence count and the correction that would apply. `preheat_shortfall` also takes a room that was 0.3 C or more short at warm-by with nobody reacting, at half the weight of a person's override, unless the preheat was held at its limit (D87). A room the preheat had at target well before warm-by (5 minutes or more beyond the margin the safety factor is there to give) counts the other way at the same weight, so a correction that late mornings built up can come back down (D92). Neither is switched off by a profile that does not learn from manual changes (D95) |
| `sensor.hearth_<room>_arrival_error` | How far short of target (positive) or over it (negative) the room was when its last warm-by block started, in C (D89). Attributes: `mean_7d`, `late_7d` (blocks 0.3 C or more short), `early_7d` (blocks the preheat had at target too soon, D92), `capped_7d` (late with the preheat held at its limit), `minutes_to_reach_7d` and the last ten blocks. Observing rooms are left out, and so are blocks that started while Hearth was not running the room (paused, away, a window open, the thermostat off): `not_judged_7d` counts those (D93) |
| `sensor.hearth_<room>_overshoot` | How far past target the room went in the 90 minutes after first reaching it in a warm-by block, in C, with `mean_7d` and `max_7d`. Blocks that started while Hearth was not running the room are left out (D93) |
| `sensor.hearth_<room>_heat_loss_rate` | How fast the room cools with no heating, per degree of indoor-outdoor difference (k in 1/h, the median of its last ten stretches of an hour or more). `c_per_hour_at_20c_difference` gives the same figure as degrees lost per hour with the room 20 C warmer than outside |
| `sensor.hearth_<room>_heating_per_degree_day` | Yesterday's minutes the thermostat reported heating, per degree-day (base 15.5 C). A share of boiler time, not energy; none on a mild day, a day with patchy outdoor readings, or a day Hearth was not running the room for more than 12 hours (paused for a trip, the thermostat off; D93). `days` lists the last week |
| `binary_sensor.hearth_<room>_dormant` | On when Hearth is leaving the room alone, with reason (away / central_frost / window / safety / overpowering / off / unavailable / disabled / paused / no_preset_entities). Observe-only is not a dormant reason; the sensor, the comfort-target sensor and the next-block sensor carry an `observe_only` attribute |

Hearth also fires `hearth_diagnostic` events (seeding, outdoor sensor loss, refused writes, learning imports and
undos) and provides a config-entry diagnostics download. The warming-rate sensor and the four `learning_<bucket>`
sensors carry `last_reset_at` and `last_reset_bucket` while a reset can still be undone.

## Services

| Service | Fields | What it does |
|---|---|---|
| `hearth.override` | room, `duration` | Stand Hearth down deliberately ("heat normally for 3 h"). Ends an active skip and restores the preset. Works whether or not override learning is on |
| `hearth.recompute` | room (optional), `force` | Force an adaptive recompute and write |
| `hearth.refresh_forecast` | room (optional) | Fetch the forecast now |
| `hearth.set_schedule` | room, `schedule` | Replace a room's warm-by schedule (phase 3). Refused for a room whose schedule source is Scheduler schedules with entities picked |
| `hearth.reset_learning` | room, `bucket` (optional) | Clear the ledger, or one bucket (phase 4). `bucket: warming_rate` instead clears the learned warming rate and any run in progress, back to the 1.0 C/h default; do this after changing the VTherm's temperature sensor. An empty bucket never touches the warming rate. What is cleared is kept so `hearth.undo_reset` can bring it back |
| `hearth.export_learning` | room (optional), `parts` (optional) | Return a room's learnt values as response data: `warming_rate`, `ledger`, `running_mean`. Name one room for its data directly, none for every room under `rooms`. Writes nothing to disk |
| `hearth.import_learning` | room, `data`, `parts` (optional) | Replace a room's learnt values with data from `export_learning`. Everything is checked before anything is applied |
| `hearth.undo_reset` | room | Put back what the last `reset_learning` cleared in that room |
| `hearth.expect_arrival` | `eta_minutes` or `arrive_at`, `rooms`, `source`, `hold_minutes` (all optional but the ETA) | Somebody is on the way: rooms in a paused house warm up in time, each by its own lead. A second call replaces the first. See [Expecting somebody home](#expecting-somebody-home) |
| `hearth.cancel_arrival` | none | End the expected arrival; rooms Hearth started go back to what it found |
| `hearth.hold` | `rooms`, `preset`, `until` or `minutes`, `warm_by`, `reason` | Hold rooms on a preset until a time, even in a paused house. See [Holding rooms](#holding-rooms) |
| `hearth.clear_hold` | `rooms` | End a hold early |

`room` is either `entry_id` (config entry selector) or `vtherm_entity_id` (the climate entity the room drives).

## Backing up and moving learning

What Hearth learns lives in one small file per room (`.storage/hearth.room.climate_living_room` for `climate.living_room`): the **warming rate**
(how fast the room warms, from clean heating runs), the **override ledger** (your manual corrections) and the
**running mean** of outdoor temperature. A normal Home Assistant backup already includes it, but restoring a
backup is all or nothing: it rolls back everything else in Home Assistant too. Hearth adds a way to take the
learnt values out, put them back, and undo a reset, per room.

- **Diagnostics download** (the room's device page, *Download diagnostics*) contains the learnt values for
  reading: `room.mechanisms.warming`, `room.ledger` and `room.running_mean`, plus `room.last_reset` while a reset
  can be undone. It is a snapshot to look at or keep, not something to feed back in as it stands, though its
  three parts have the same shape as the export (see the last example below).
- **`hearth.export_learning`** returns the values as action response data. Nothing is written to disk. With a
  room named (`entry_id` or `vtherm_entity_id`) the response is that room's data:

  ```json
  {"format": "hearth.learning", "version": 1, "exported_at": "2026-10-22T07:30:00+00:00", "hearth_version": "0.7.0",
   "room": "Living Room", "vtherm": "climate.living_room",
   "parts": {"warming_rate": {...}, "ledger": {...}, "running_mean": {...}}}
  ```

  With no room named you get every room: `{"rooms": {"climate.living_room": {...}, "climate.bedroom": {...}}}`.
  `parts` (a list of `warming_rate`, `ledger`, `running_mean`) limits what is exported; the default is all
  three. A part with nothing learnt yet is left out.
- **`hearth.import_learning`** takes a room and `data` (the object above), and optionally `parts` (default: every
  part the data holds). The whole object is checked first (format, version, every selected part) and nothing is
  applied unless all of it is good. Each imported part then *replaces* the room's current one. Importing a
  warming rate also drops a heating run in progress. An imported running mean keeps its own seeding time, so it
  does not start another 48 h hold. Data exported from a different VTherm is allowed (that is how you restore a
  rebuilt room) but logs a warning. The room is saved at once and recomputed.
- **`hearth.reset_learning`** now keeps what it is about to clear, and **`hearth.undo_reset`** puts it back.
  Only the latest reset is kept, and it is gone once undone. Undoing a single-bucket reset restores just that
  bucket; anything learnt since the reset is kept alongside it. A reset that clears nothing leaves the previous
  undo in place.

Try it in *Developer Tools > Actions* (YAML mode shows the response):

```yaml
action: hearth.export_learning
data:
  vtherm_entity_id: climate.living_room
```

To restore, paste the response's object under `data:`; `parts` is optional:

```yaml
action: hearth.import_learning
data:
  vtherm_entity_id: climate.living_room
  parts: [warming_rate]
  data:
    format: hearth.learning
    version: 1
    parts:
      warming_rate:
        a: 2.1
        b: 0.05
        runs: [[10.0, 1.6], [14.0, 1.4], [18.0, 1.2]]
        max_runs: 30
```

The export is far too large for an `input_text` helper (255 characters), so do not try to keep it there. In
a script, take it with `response_variable` and hand it to whatever should keep it:

```yaml
script:
  hearth_backup_living_room:
    sequence:
      - action: hearth.export_learning
        data:
          vtherm_entity_id: climate.living_room
        response_variable: learning
      - action: persistent_notification.create
        data:
          title: Hearth learning, Living Room
          message: "{{ learning | to_json }}"
```

A `notify` action, or any integration that writes a file, can take `{{ learning | to_json }}` in the same way
if you want the backup somewhere that survives a restart. To use the diagnostics download instead, wrap its three
parts: `data: {format: hearth.learning, version: 1, parts: {warming_rate: <room.mechanisms.warming>,
ledger: <room.ledger>, running_mean: <room.running_mean>}}`.

## Observing a room before taking it over

A room can be added to Hearth and left to learn before Hearth controls it. While **observe only**
(`switch.hearth_<room>_observe`) is on, Hearth writes nothing to the room: no adaptive comfort write, no skip,
setback, schedule or preheat switching, no applied corrections, no stand-downs and no ledger entries (an external
change is still noted as the last external change for diagnostics), and it never takes over Scheduler schedules, so
whatever drives the room today keeps driving it. The room keeps learning: the warming-rate learner, the outdoor running
mean, the Scheduler schedule derivation and the forecast fetches all carry on, and the comfort-target sensor and the
next-block sensor (with its preheat plan) show what Hearth would do. Observe is not dormancy; a window, presence,
safety and the other VTherm reasons still apply and still discard heating runs.

**Which rooms observe.** A room whose store has no settings yet, which is every room added from this release on,
starts with observe on. A room that was set up before 0.7.0 keeps its settings, which have no observe value, so it
stays live; an upgrade changes nothing. (Removing a room and adding it back keeps its stored settings, learning and
observe switch, as it always kept its learning.)

1. **Add the room.** Add the VTherm as a Hearth room. It starts observing. Nothing about the room changes.
2. **Attach the Scheduler schedules** (`scheduler_entity_ids` in the room options) and turn the room's schedule
   switch on, plus any other mechanisms you want. Nothing is taken over while observing; the switches keep their values
   for later.
3. **Watch it.** `sensor.hearth_<room>_next_block` shows the derived schedule and the preheat Hearth would run.
   `sensor.hearth_<room>_warming_rate` shows `learned` and `evidence_count` against `min_runs`: the warming rate is
   learnt from the heating runs the Scheduler's own preset changes start, and is ready when `learned` is true.
4. **Fix the preset numbers.** Observing needs no preset temperature numbers, but going live does. Untick "use
   central configuration" for preset temperatures in the VTherm; it then creates the numbers at 7 C, so set them to the
   room's real preset temperatures. Without them a live room is dormant (`no_preset_entities`) and a Repair says so.
5. **Switch observe off.** That is going live: the room takes over its Scheduler schedules (if its schedule switch is
   on and the shared-source guard allows it), applies the current block and writes as configured. Switching observe on
   again for a taken-over room hands the schedules back.

A caveat for step 3: if the VTherm reads its temperature from a radiator valve, the first runs overstate how fast the
room warms. Give the VTherm a room sensor before trusting `evidence_count`, and if the sensor changes afterwards, clear
what was learnt with `hearth.reset_learning` and `bucket: warming_rate` (it can be undone with `hearth.undo_reset`).

Precedence: `switch.hearth_active` off (the room reads `disabled`, and it is handed back) beats the pause (`paused`),
which beats observe. Switching observe on while a skip or setback is active ends it the way switching that mechanism off
would, which restores what it had changed; after that nothing is written.

## Working with occupancy / home-away automations

Hearth predicts: it moves comfort and presets from the weather, the schedule and what it has learnt. Whether
anyone is home is something you know, so it is better left to your own automations, which should decide
*whether Hearth acts*, not fight it. The pattern:

- **Away / Holiday branch:** `switch.turn_on` on `switch.hearth_paused`, then do what the away mode needs (a
  temperature cap, a deep setback, the eco preset). Hearth is dormant while paused: it writes nothing, learns
  nothing, ignores the changes you make, and keeps its Scheduler schedules switched off.
- **Home / Guest branch:** `switch.turn_off` on `switch.hearth_paused`. Each room goes back to its current schedule
  block at once (even if a pre-arrival warm-up had set comfort), and the adaptive comfort recompute runs. Do not
  turn on the Scheduler schedules of rooms Hearth owns; if an automation does it anyway Hearth switches them off
  again and puts its own block back.

```yaml
- choose:
    - conditions: "{{ is_state('input_select.home_mode', ['Away', 'Holiday']) }}"
      sequence:
        - action: switch.turn_on
          target: {entity_id: switch.hearth_paused}
        # ...away temperature cap, deep setback...
  default:
    - action: switch.turn_off
      target: {entity_id: switch.hearth_paused}
```

Pausing is not the kill switch. `switch.hearth_active` off hands every room back (Scheduler schedules come on), so
use it when you want Hearth out of the picture; `switch.hearth_paused` on keeps ownership and leaves them off. With
both set, `switch.hearth_active` off wins. The pause is remembered across restarts.

Unpausing ends any stand-down (it is a fresh start) and applies the current schedule block of every room whose
schedule switch is on; a skip, setback or preheat starts only by its usual rules. Leaving other kinds of dormancy
(a window closing, a presence change) is unchanged: whatever was set meanwhile stands until the next block.

## Expecting somebody home

While the house is paused Hearth writes nothing. `hearth.expect_arrival` lets one thing through: **preheat** for somebody
who is on the way. Each room plans as if the pause ended at the ETA. If the block in force then is comfort or boost it
warms by the ETA; if it is eco and a warm-by block follows, it plans that block as normal preheat would; if the
schedule has nothing for that hour it does nothing (use a hold for a room wanted warm anyway). Every room has its own
lead, so a cold bedroom starts earlier than a warm one.

A house that has been empty is colder than a room coming off its night temperature, so a warm-up for the ETA itself is
not held to the daily *Longest preheat*. It may run as long as *Longest arrival warm-up*
(`number.hearth_longest_arrival_warm_up`, 360 minutes), or the room's own longest preheat if that is longer (D94). A
block that follows the ETA keeps the ordinary limit. `sensor.hearth_time_to_comfort_max` says how long the slowest room
would take from where it is now, for an automation deciding when to call.

**A thermostat that is off** is left alone by default: the room is skipped (no call, no preset, nothing latched) and listed
under `rooms_skipped` on `binary_sensor.hearth_arrival_expected`. If somebody turns the thermostat on while the arrival
is still live, the room plans as normal from then. Switch on the room option *Arrival turns the thermostat on if it is
off* (`arrival_turn_on`) and Hearth turns it to heat first, then sets the preset, and turns it off again if nobody comes.

**An open window** does not end a warm-up by default: the warm-up carries on and the VTherm keeps the requested preset
(D57). Switch on the room option *An open window ends an arrival warm-up* (`arrival_window_ends`) and a window opening
ends that room's warm-up and puts the room back as Hearth found it (while the house is paused; once the house is home the
schedule simply takes the room). The room does not start again for the same arrival, even when the window closes; a new
`hearth.expect_arrival` call plans it afresh. With the option on, a window that is already open at the start time makes the
room wait instead. A thermostat that is unavailable or still starting never ends a warm-up, in either setting.

When the pause ends the started rooms keep warming: Hearth no longer drops them to the current block at the moment
somebody walks in. If nobody comes, each started room lets go `arrival_hold_min` minutes (room option, default 60)
after the latest ETA, goes back to what Hearth found and fires `hearth_arrival_expired`, with `last: true` on the final
room, so your own away rules can run again. `binary_sensor.hearth_arrival_expected` shows whether an arrival is live and
which rooms have started (`rooms_started`), are waiting (`rooms_waiting`) or were skipped (`rooms_skipped`);
`sensor.hearth_<room>_next_block` reads "arrival preheat since HH:MM" while a room is warming.

```yaml
# Re-send the ETA as the estimate moves; a later ETA never un-starts a room
- alias: Tell Hearth when Ben is on the way
  triggers:
    - trigger: state
      entity_id: sensor.ben_travel_time_home
  conditions:
    - condition: state
      entity_id: switch.hearth_paused
      state: "on"
    - condition: template
      value_template: "{{ states('sensor.ben_travel_time_home') | is_number }}"
  actions:
    - action: hearth.expect_arrival
      data:
        eta_minutes: "{{ states('sensor.ben_travel_time_home') | float }}"
        source: travel time

# Nobody came: run the away rules again
- alias: Back to away when the arrival lapses
  triggers:
    - trigger: event
      event_type: hearth_arrival_expired
      event_data:
        last: true
  actions:
    - action: script.turn_on
      target:
        entity_id: script.away_rules
```

## Holding rooms

`hearth.hold` is an instruction Hearth follows and forgets. It keeps the named rooms on a preset until `until` (or for
`minutes`, counted from `warm_by` when one is given, otherwise from now). With `warm_by` the room starts at warm-by
minus its own lead (up to *Longest arrival warm-up*, as an arrival, D94); without it, at once. Schedule blocks that would start inside the hold are skipped, and at the end the
room applies whatever block is current. A hold is never learnt from, it works in a paused house, and it survives the
pause ending. If the house is still paused when it ends, the room goes back to what Hearth found. A person changing the
room ends the hold (`hearth_hold_ended`, `why: override`), and so does a person's change while a hold with `warm_by` is
still waiting to start: their setting stands and the hold does not write over it later. An automation's change does not
cancel a waiting hold. A new call replaces the old hold, so an automation can re-send it, and a call made after a hold was
ended is a fresh instruction. In a paused house a hold turns an off thermostat on only if the room's
`arrival_turn_on` option is on; otherwise it waits until somebody turns the thermostat on. `sensor.hearth_<room>_next_block` carries a `hold` attribute and reads "comfort until 22:15 (hold)".

Hearth does not decide who is home or how late is too late; that is your automation's call. It gives you the signal for
the one case the pause leaves behind: `missed_block` on the same sensor is the last warm-by block that ended while the
house was paused (preset, started, ended). It clears when the room's next warm-by block starts.

```yaml
# Home late, with the evening comfort block already missed: warm the living room and kitchen for three hours
- alias: Warm the downstairs rooms on a late return
  triggers:
    - trigger: state
      entity_id: switch.hearth_paused
      to: "off"
  conditions:
    - condition: template
      value_template: >
        {{ state_attr('sensor.hearth_living_room_next_block', 'missed_block') is not none }}
  actions:
    - action: hearth.hold
      data:
        rooms: [Living Room, Kitchen]
        preset: comfort
        minutes: 180
        reason: late return

# A guest is staying: Guest Room comfortable from 17:00 to 23:00 tomorrow
- alias: Guest room for the visitor
  triggers:
    - trigger: state
      entity_id: input_boolean.guest_staying
      to: "on"
  actions:
    - action: hearth.hold
      data:
        rooms: [Guest Room]
        preset: comfort
        warm_by: "17:00:00"
        until: "23:00:00"
        reason: guest
```

## Enabling each phase

Phases are meant to soak for a few weeks each. Everything is per room.

1. **Adaptive comfort** is on from install. For the first 48 h after seeding the offset is held at zero.
   Watch `sensor.hearth_<room>_comfort_target` against the VTherm's comfort number.
2. **Forecast skip / setback**: configure a weather entity (options), then turn on
   `switch.hearth_<room>_forecast_skip` and/or `switch.hearth_<room>_setback_depth`. Your existing
   HA Scheduler entries stay in charge of presets; a Scheduler slot firing mid-skip ends the skip.
   Check `sensor.hearth_<room>_skip_preview` in the evening and `skip_status` in the morning.
3. **Schedule and preheat**: give the room a schedule, then turn on `switch.hearth_<room>_schedule`. Either set an
   explicit schedule with `hearth.set_schedule` and disable that room's HA Scheduler entries yourself, or point the
   room at its Scheduler schedules (`scheduler_entity_ids` in the room options) and let Hearth do the hand-over: turn
   the schedule switch on and Hearth switches the source schedules off itself; turn it off and it switches them back
   on. Once the preset switching looks right, turn on `switch.hearth_<room>_preheat`. The warming-rate model uses a
   conservative 1.0 C/h until it has two clean heating runs, the median of its runs until it has five, and the
   outdoor-aware fit after that (`sensor.hearth_<room>_warming_rate` says which, under `basis`). A run lasts from the start of the comfort block's
   heating until the room sensor reaches target, whatever the valve reports in between; a block that ends first
   discards it.
4. **Boosting a room**: use VTherm's timed preset (`versatile_thermostat.set_timed_preset`, `preset: boost`,
   `duration_minutes`). Hearth stands down for exactly that long, hands the room back when VTherm restores the previous
   preset, and learns from it by when it happened (D60): a boost in comfort says comfort or the warm-up was short, a
   boost while the schedule had the room on eco or frost is collected on `sensor.hearth_<room>_schedule_hint`, which
   suggests a comfort block once the same hour on the same kind of day has been boosted three times in four weeks.
   `hearth.boost` does the same with an optional `temperature` and `source` (D61): use it from automations that act
   for a person, such as turning a knob turn at a radiator valve into a boost on the room sensor.
5. **Override learning**: turn on `switch.hearth_<room>_override_learning`. From then on a manual preset
   or temperature change stands Hearth down for that room (until the next schedule block or 180 min) and is
   recorded in the ledger. The `learning_*` sensors show the biases and the correction each bucket would
   apply. `apply_learned_corrections` is a second-winter flag: bounded corrections (+/- 1 C on targets,
   +/- 25 % on the preheat safety factor) after three consistent events, always inside the band clamps.
   **Only a person's changes are learnt from.** A change counts as a person's when the state change carries a
   user (`context.user_id`: the dashboard, the app, voice). A change with no user (an automation, a script,
   Scheduler, another integration) still stands Hearth down for the room, so Hearth does not fight it, but it
   is not recorded in the ledger; it appears in the stand-down sensor's `recent_ignored_overrides` with reason
   `automation`, and `last_origin` on that sensor says `human` or `automation`. Turn on
   `switch.hearth_learn_from_automations` (or set `learn_from_automations: true` under `hearth: advanced:`) to learn from
   both, as before 0.7.0. Hearth's own writes are never either.

### Schedule format

```yaml
service: hearth.set_schedule
data:
  vtherm_entity_id: climate.living_room
  schedule:
    mon: &weekday
      - { warm_by: "06:30", preset: comfort, skippable: true }
      - { at: "09:00", preset: eco }
      - { warm_by: "17:00", preset: comfort }
      - { at: "22:30", preset: eco }
    tue: *weekday
    wed: *weekday
    thu: *weekday
    fri: *weekday
    sat: &weekend
      - { warm_by: "08:30", preset: comfort, skippable: true }
      - { at: "22:00", preset: eco }
    sun: *weekend
    # non_workday: optional, see below
```

`warm_by` blocks get preheat; `at` blocks fire at the stated time. `skippable` marks blocks the forecast
skip may suppress. Presets: `frost`, `eco`, `comfort`, `boost`. One year-round schedule per room; the
adaptive offset, skip and preheat handle the seasons.

**Bank holidays.** Set a Workday integration sensor in the room options. A Monday to Friday that the
sensor says is not a workday uses the schedule's `non_workday` blocks if it has them, otherwise
Saturday's. Without a workday sensor every date follows its weekday.

**Frost in a schedule is normal.** Hearth stays active through frost blocks it applied, and a frost
preset set by hand stands until the next block like any other manual change. Only VTherm's central
"Frost protection" mode (holiday) makes Hearth dormant. Eco is the better resting state between
comfort blocks: recovering from frost can take longer than the 120 minute preheat cap allows.

## Using the Scheduler card as the schedule source

If you already manage heating schedules in the HACS [Scheduler](https://github.com/nielsfaber/scheduler-component)
component and its card, Hearth can read them instead of keeping a second copy. In the room's options, set
**Scheduler schedules** (`scheduler_entity_ids`) to the `switch.schedule_*` entities that drive that room.

**What Hearth reads.** Each Scheduler entity carries its whole week in its attributes whether it is on or off:
`weekdays`, `timeslots` and `actions`. Hearth turns every timeslot start into one block at that time, with the
preset from the matching action. The slot's stop time is ignored; the next block ends the previous one.

- Every action must be **Set preset** (`climate.set_preset_mode`) with `frost`, `eco`, `comfort` or `boost`.
  Anything else, and sunrise/sunset slots, make that schedule unusable (see Repairs below).
- Weekdays can be explicit (`mon`..`sun`) or the Scheduler shorthands `daily`, `workday` and `weekend`.
- Slots whose preset is in **Presets that count as warm-by** (`warm_by_presets`, default comfort and boost) become
  `warm_by` blocks, so they get preheat. All other slots are plain `at` blocks.
- With **First morning block is skippable** (`skippable_first_morning`, default on) the first warm-by block of each
  day that falls before 12:00 (`morning_cutoff`) is marked `skippable` for the forecast skip.
- A schedule that covers exactly Saturday and Sunday (or `weekend`) also supplies the `non_workday` blocks used on
  bank holidays (see Bank holidays under Schedule format).
- Each day must belong to exactly one schedule. A day no schedule covers has no blocks, so the previous day's last
  preset carries over.

The Living Room example: `switch.schedule_living_room_weekday` (Mon to Fri: eco, comfort from 06:30, eco from 09:00,
comfort from 16:00, eco from 22:00) plus `switch.schedule_living_room_weekend` (Sat and Sun) gives a full week, and
the weekend schedule doubles as the bank-holiday schedule.

**Live updates.** Hearth re-reads the entities on every state or attribute change, so editing a schedule in the
Scheduler card takes effect immediately, even while Hearth owns the room. If a source goes unavailable or is
missing, Hearth keeps the last good schedule (it is remembered across restarts) and fires a `hearth_diagnostic`
event of kind `scheduler_source_missing`. With sources configured, the derived schedule always replaces any stored
blob, and `hearth.set_schedule` is refused for that room. Clear the option to use an explicit schedule again.

**Hand-over and fallback.** While the room's schedule switch is off, nothing changes: Scheduler keeps running the
heating and you can read the derived schedule in `sensor.hearth_<room>_next_block` to check it.

- Turning `switch.hearth_<room>_schedule` on (with `switch.hearth_active` on) makes Hearth call `switch.turn_off` on
  every source schedule. It does the same at startup if the switch was already on.
- Turning the schedule switch off, turning `switch.hearth_active` off, reloading or unloading the integration, or
  deleting the room makes Hearth call `switch.turn_on` on every source schedule, so Scheduler is the fallback. With a
  room profile selected it hands back what the room was running: the selected profile's schedules, with the room's own
  left off (see [Room profiles](#room-profiles)).
  Dormancy (window, away, frost, safety), the global pause (`switch.hearth_paused`) and a stand-down are temporary and do
  not hand back.
- If a source is switched back on while Hearth owns the room (an automation that turns all schedules on, a tap in
  the Scheduler card, a Scheduler reload), Hearth calls `switch.turn_off` on it again straight away, whether or not
  it is paused. The Scheduler fires its current slot the moment it is enabled; a preset change within
  `source_reenable_grace_s` (15 s) of a source coming on is put down to the Scheduler: no stand-down, no ledger
  entry (ignored with reason `scheduler_source`), and Hearth puts its own current block back (unless paused or
  dormant). This holds whichever arrives first, the switch event or the preset write.
- Hearth will not take over a schedule that also drives other climate entities unless each of them is a Hearth
  room with its schedule switch on, because switching it off would stop those rooms. It also will not take over when
  it has no usable schedule yet. Hearth cannot hand back if the integration files are deleted while it owns a room;
  turn the schedules back on in the Scheduler card in that case.

**Repairs.** Hearth raises these in *Settings > Repairs* and clears them when the cause goes away. A missing or
unavailable source is only a diagnostic event and a log line.

| Repair | Meaning |
|---|---|
| `scheduler_day_conflict` | Two source schedules cover the same day. Hearth does not apply the change and keeps the last good schedule |
| `scheduler_shared_source` | A source also drives climate entities that are not Hearth rooms with the schedule switch on. Hearth does not take it over or apply it |
| `scheduler_unsupported_action` | A slot is not a preset change (or has a sunrise/sunset time). That schedule is unusable and the change is not applied |
| `no_preset_entities` | The room is live (not observing) but its VTherm has no per-room preset temperature numbers, so Hearth leaves it alone. Untick "use central configuration" for preset temperatures in the VTherm; it then creates the numbers at 7 C, so set them before Hearth takes over |
| `scheduler_source_enabled` | A source schedule is still on two minutes after Hearth took the room over or switched it off again, so two systems may be changing presets (Hearth's own `switch.turn_off` is not working). Turn it off, or hand the room back |

## Room profiles

A **room profile** is a named, temporary way of using a room outside its normal pattern: guests in the Office, a child
home sick, a room being decorated (D78). Hearth holds the profiles; an automation decides when one is on. A profile has:

| Field | Meaning |
|---|---|
| Name | Shown in the select, for example *Guests*. Not `Normal`; unique in the room |
| Schedules | The Scheduler schedules (`switch.schedule_*`) the room follows while the profile is on, instead of its normal ones |
| Night temperature | Optional. The eco preset temperature while the profile is on. Empty: the room's normal eco |
| Learn from manual changes | Default off. A guest turning the dial does not teach Hearth the room's normal comfort. A manual change still stands Hearth down |
| Forecast skip | Default off. The profile's schedule is followed as written, first morning included |

**Set up** in *Settings > Devices & services > Hearth*, on the room's entry: *Add profile*; edit or delete a profile from
its own menu. Profiles are defined only there, never by an automation. They apply to rooms on the *Scheduler schedules*
source.

**Switched** by `select.hearth_<room>_profile`: `Normal` plus each profile's name. The choice survives a restart and a
reload. Hearth runs no timers for it and nothing reverts it; set it back when the profile should end. Deleting the
selected profile puts the room back on `Normal`; renaming it keeps it selected.

**While a profile is on:**

- The room follows the profile's schedules, and the current block of that schedule is applied at once. A room that is
  paused or otherwise dormant applies it when it resumes.
- Hearth keeps **every** schedule it knows for the room switched off: the normal ones and every profile's. Nothing is
  handed back while Hearth drives the room. When Hearth stops driving the room (the global switch or the room's schedule
  switch off, observe only, unloading or deleting the room) it hands back **whatever the room was running**: with a
  profile selected, that profile's schedules are switched on and the room's own stay off; with `Normal` selected the
  room's own schedules are switched on as always, and a profile's schedule is only switched on if Hearth found it on.
  Taking the room back switches them off again. The night temperature is not carried over: eco goes back as below.
- With a night temperature set, Hearth writes the eco preset number and puts the old value back when the profile ends,
  only if the number still holds what Hearth wrote. It does the same when the room is **disabled or removed**. A reload
  (options or profile change, a Home Assistant restart) keeps the profile and its record. If the eco number is
  unavailable at that moment nothing is written and the record is kept, so the value goes back when the room next loads.
- Manual changes still stand Hearth down, but are only learnt from if the profile says so. Warm-up runs always feed the
  warming rate, and a late or early arrival at warm-by is still learnt from (D95): that is Hearth's reading of its own
  warm-up, not a manual change.
- The checks for Scheduler schedules (two schedules claiming a day, an action that is not a preset change, a schedule that
  also drives other rooms) run for every profile and raise *Repairs* when the profile is saved:
  `profile_day_conflict`, `profile_unsupported_action`, `profile_shared_source`.

`sensor.hearth_<room>_next_block` shows `profile` and `profile_in_force`.

**Worked example: Guests in the Office.** The Office has its weekday and weekend schedules. Add a Scheduler schedule
`switch.schedule_office_guests` that covers every day (for example comfort 08:00 to 22:00), leave it switched off, then
add a profile to the Office's Hearth entry:

| Field | Value |
|---|---|
| Name | Guests |
| Schedules | `switch.schedule_office_guests` |
| Night temperature | 18 |
| Learn from manual changes | off |
| Forecast skip | off |

A calendar automation sets the profile when an event named *Guests - Office* starts and clears it when the event ends:

```yaml
automation:
  - alias: Office guests profile
    mode: queued
    triggers:
      - trigger: calendar
        entity_id: calendar.house_exceptions
        event: start
        offset: "0:00:00"
      - trigger: calendar
        entity_id: calendar.house_exceptions
        event: end
        offset: "0:00:00"
    conditions:
      - condition: template
        value_template: "{{ trigger.calendar_event.summary == 'Guests - Office' }}"
    actions:
      - action: select.select_option
        target:
          entity_id: select.hearth_office_profile
        data:
          option: "{{ 'Guests' if trigger.event == 'start' else 'Normal' }}"
```

While *Guests* is selected the Office follows the guests schedule with eco at 18 C, a guest's changes to the dial stand
Hearth down but are not learnt from, and the weekday and weekend schedules stay off. Selecting *Normal* puts the weekday
and weekend blocks back, applies the current one and restores eco if nobody has changed it. To have the room warm on
arrival, start the calendar event earlier: Hearth applies the profile when the select changes and has no lead time of its
own for it.

## Hearth's own writes

Every service call Hearth makes (preset and preset temperature writes, the timed preset behind `hearth.boost`, the
Scheduler switches, the forecast and workday lookups) carries a context with a `parent_id` and no user (D74). Home
Assistant treats that as an automation's doing, so another integration watching the thermostat can tell a Hearth write
from a person's. Hearth recognises its own writes by its write log, as before; nothing about how it tells a person's
change from an automation's (D47) depends on this.

## Safety behaviour

- Every preset temperature write goes through one clamped writer. Comfort and boost never leave
  `[band_min, band_max]`; eco is never lowered by Hearth and never raised above `band_max` or the comfort target.
- A stale forecast (older than 3 h) disables skip and setback decisions; heating proceeds normally.
- Outdoor sensor loss freezes the running mean and holds the offset.
- VTherm presence away, central frost protection, window, safety or overpowering makes Hearth dormant for that room.
- `min_indoor_floor` breach cancels any Hearth-originated eco state immediately.
- Restart is recompute-from-state: Hearth never re-fires actions blindly.

## Development

Pure maths lives in `custom_components/hearth/core/` with no Home Assistant imports and runs under plain
`pytest`. The HA glue tests need `pytest-homeassistant-custom-component` (see `requirements_test.txt`).
On Windows, run `pytest -p tests.winsock`: the HA test plugin's socket block otherwise stops asyncio's event loop.
CI runs pytest, hassfest and HACS validation on every push.
