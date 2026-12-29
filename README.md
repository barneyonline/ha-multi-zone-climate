# Dynamic Multi-Zone Climate Schedule

Home Assistant blueprints for coordinating one HVAC head unit across multiple
zones and distinguishing scheduled changes from manual climate control.

## Import

### Multi-zone schedule

[![Import the schedule blueprint](https://my.home-assistant.io/badges/blueprint_import.svg)](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fraw.githubusercontent.com%2Fbarneyonline%2Fha-multi-zone-climate%2Fmain%2Fblueprints%2Fautomation%2Fmulti_zone_climate.yaml)

The schedule selects heating, cooling, or dry mode from zone demand, controls
dampers, respects occupancy and manual override, and shuts down safely when its
active window has no demand.

### Climate change classifier

[![Import the classifier blueprint](https://my.home-assistant.io/badges/blueprint_import.svg)](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fraw.githubusercontent.com%2Fbarneyonline%2Fha-multi-zone-climate%2Fmain%2Fblueprints%2Fautomation%2Fclimate_change_classifier.yaml)

Use the classifier with the schedule's manual-override helper. It watches the
head unit, zone climate entities, and dampers. Schedule markers and a dedicated
guard `input_boolean` and `timer` prevent scheduled writes from being mistaken
for UI, HomeKit, or physical-device changes. A bounded post-schedule restore
window filters the root-context `off` to `on` damper rebound reported by some
controllers after shutdown. Later HomeKit and physical-device changes still
enable manual override; set the restore window to zero to disable the filter.

If several writes restart the guard, select a dedicated `input_datetime`
with both date and time in **Last Guard Start** on the classifier. When the
timer finishes, the classifier records when it first became active. This lets
it recognise a damper that closed before the final timer restart. Without a
fresh snapshot it checks only the last configured hold interval, as before.
Use a separate helper for each classifier. Direct user-context changes still
take precedence.

If Energy Planner shares the guard flag and timer, keep those same helpers.
The classifier extends short holds, preserves longer active holds and leaves
paused timers paused. The guard identifies automated changes. It does not
prevent two automations from issuing commands at the same time.

## Setup

Create an automation from the schedule blueprint and select:

- Schedule times/days, occupancy entities, enable flag, and manual override.
- The head-unit climate entity and temperature/humidity setpoint helpers.
- Up to eight zones, each with a damper, sensors, and optional enable flag or
  threshold overrides. Overrides may be numbers or `input_number` entities.
- For controllers such as Daikin AirBase that reject an all-zones-off state,
  enable **Keep One Damper Open** and optionally select a preferred spill
  damper. With no demand, the schedule otherwise retains a currently open zone.
- Optional zone climate entities for direct temperature synchronization.

Zone climate targets use independent offsets: `head target + heat offset` in
heat mode and `head target - cool offset` in cool mode. Targets outside an
entity's advertised range are skipped. Increase the zone settle delay if the
controller needs extra time after a mode or head-unit setpoint change. Zone
temperature writes run sequentially because zones can share one controller.
Before each write, the schedule rechecks manual override, the head/zone mode,
temperature support, the current range and step, and whether the target
temperature still needs changing. Range checks happen after the head-unit
updates and settle delay because a zone's accepted range can move with the
head-unit setpoint. An invalid target is skipped while later zones continue.

```yaml
zones:
  - name: Living Room
    damper_switch: switch.living_room_damper
    enabled_flag: input_boolean.living_room_enabled
    temp_sensors: sensor.living_room_temperature
    humidity_sensors: sensor.living_room_humidity
  - name: Bedrooms
    damper_switch: switch.bedrooms_damper
    temp_sensors:
      - sensor.bedroom_one_temperature
      - sensor.bedroom_two_temperature
```

The watchdog interval is a fallback. Add recalculation entities only when you
want selected sensors or helpers to trigger immediate runs. Person triggers
react only to actual home/away state changes, not GPS attribute updates.

Each schedule runs one command sequence at a time. It skips ordinary triggers
while busy. A single queue slot lets an external controller hand back control
while a service call is still finishing.

### Tune cooling and humidity demand

If a bedroom repeatedly restarts cooling just above its high threshold, try
**Cooling Start Margin** on the overnight schedule. With a 23°C threshold,
a 0.3°C margin and 0.5°C **Cool Hysteresis**, a zone starts calling for
cooling above 23.3°C. Once its damper is open and the head is cooling, it
stops calling at or below 22.5°C. Increasing hysteresis alone would lower
the stop temperature. The margin leaves the stop temperature and setpoint
unchanged. Its default is 0°C.

**Dry Mode Demand Weight** scales the humidity score only when dry competes
with heating or cooling. At the default of 1, each percentage point of excess
humidity counts as one degree of temperature demand. At 0.2, five percentage
points count as one degree. Set it to 0 to use dry only when there is no
heating or cooling demand. **Allow Dry Mode** and the dry temperature and
humidity thresholds still apply.

### Limit scheduled cycling

All three limits default to zero minutes. They use the time since Home
Assistant last saw the head unit change mode, including changes made by
another schedule or Energy Planner. They cannot measure compressor runtime.

| Input | Effect |
| --- | --- |
| Minimum Run Time | Hold heat, cool or dry before stopping for lack of demand or switching directly to another mode. |
| Minimum Off Time | Defer startup while the head has been off for less than this interval. |
| Minimum Time Before Switching Modes | For direct heat, cool or dry changes, apply the longer of this interval and Minimum Run Time. This setting alone allows immediate shutdown. |

During a hold, zones still requesting the current mode can receive airflow.
If none do, the schedule leaves the head and dampers alone until reevaluation.
A long hold can therefore keep conditioning a room after demand ends.
Leaving home, disabling the schedule or disabling every zone bypasses these
limits. Manual override and external ownership still take precedence.

Home Assistant checks fresh demand when a configured interval expires.
Normal triggers also check elapsed time. A reload can clear pending state
timers, so keep the watchdog enabled. Use consistent settings across
schedules if the same limits should apply at each handover.

### Coordinate with Energy Planner

In **each schedule** that shares the HVAC, optionally set **External Climate
Control Active** to Energy Planner's **Climate control active** binary sensor.
For example, add this under `use_blueprint.input`:

```yaml
external_climate_control_active: binary_sensor.energy_planner_climate_control_active
```

Use the ownership sensor. The climate control switch only indicates that
Planner is allowed to operate. Keep your existing manual override, classifier
guard and Planner automation restoration settings. You don't need to add the
sensor to recalculation entities.

- Leave the input empty to operate independently.
- With a sensor selected, only `off` permits scheduled writes. While Planner
  owns or restores the HVAC, the schedule defers all commands, including
  shutdown and spill damper changes. A missing, unknown or unavailable sensor
  also pauses control. Check the entity ID if the schedule stays paused.
- Takeover interrupts settling delays. A command already sent can finish.
  The schedule discards the old plan even if control returns during that call.
- When the sensor returns to `off`, an enabled automation immediately
  reevaluates the current window, override, occupancy and zone demand without
  waiting for the trigger delay or watchdog. If the automation itself was
  disabled during that transition, the next normal trigger or watchdog
  evaluates the current state.

### Startup and sensor failures

With damper control enabled, the schedule opens requested zones first. It
waits up to 10 seconds for at least one requested switch to report on before
starting the head unit. If none does, it leaves the previous zone open and
retries on the next trigger. A switch state confirms the controller's report,
not physical airflow. Head-only schedules do not require a damper response.

The schedule rechecks occupancy, enablement, manual override and the schedule
end after waits. With damper control enabled, the availability entity also
gates startup and temperature changes. The head unit can still shut down
when the damper controller is offline. Add the availability entity to the
recalculation list for prompt recovery.

Only numeric sensor readings contribute to averages. If no enabled zone
has a valid temperature, an occupied, enabled schedule leaves the head
unit and dampers alone. Leaving home, disabling the schedule, or explicitly
disabling every configured zone still requests shutdown within the active
window. **Keep One Damper Open** still applies during shutdown.

## Existing automations

Existing schedule and classifier inputs remain compatible. **Last Guard Start**
is optional and requires no changes to individual schedules. The old
`temperature_sync_script` input is ignored and can be removed; zone temperature
synchronization is built into the blueprint.

After updating an imported blueprint, reload automations in Home Assistant.

## Troubleshooting

- AirBase `get_zone_setting` or `set_zone_setting` timeouts indicate a controller
  or network problem. Configure a controller availability entity and avoid a
  watchdog interval shorter than a worst-case automation run. Zone writes are
  serialized to avoid concurrent requests from this automation. A raw Daikin
  `TimeoutError` can still abort the run on older Home Assistant versions despite
  `continue_on_error`. The next watchdog run reevaluates outstanding changes;
  persistent timeouts require investigating the controller/network.
- If a zone temperature is skipped, check its current min/max range and step.
  Daikin AirBase zone targets must stay within 2°C of the head-unit setpoint,
  so use zone offsets of at most 2°C. Increase the zone settle delay if the
  controller needs more time to report its updated range.
- If the controller turns a zone back on after every all-zones-off request,
  enable **Keep One Damper Open**. Opening a preferred spill zone is ordered
  before closing the previous zone, which is closed only after another planned
  airflow damper is confirmed open.
- Use the automation trace to confirm which trigger and condition stopped a run.
