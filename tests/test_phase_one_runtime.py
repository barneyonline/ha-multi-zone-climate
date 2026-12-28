"""Exercise expanded blueprints with real HA templates and simulated hardware."""

import tempfile
import unittest
from datetime import timedelta
from types import SimpleNamespace

from scripts import ha_blueprint_validate as validator
from homeassistant.core import Context, Event, State
from homeassistant.util import dt as dt_util

HEAD = "climate.validation_head_unit"
MAIN = "switch.validation_main_damper"
BED = "switch.validation_bedrooms_damper"
ZONE = "climate.validation_main_temperature"
PERSON = "person.validation_one"
OVERRIDE = "input_boolean.validation_manual_override"
ENABLED = "input_boolean.validation_schedule_enabled"
ONLINE = "binary_sensor.controller"
FLAG = "input_boolean.validation_schedule_guard"
TIMER = "timer.validation_schedule_guard"
STAMP = "input_datetime.guard_start"
DAMPER = "switch.validation_damper"


class BlueprintRuntime(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.hass = validator.HomeAssistant(directory.name)
        validator.loader.async_setup(self.hass)
        validator.frame.async_setup(self.hass)
        self.set = self.hass.states.async_set
        self.calls = []
        self.markers = []
        self.after = lambda: None
        self.confirm = True
        self.hass.bus.async_listen(
            "multi_zone_climate_scheduled_control",
            lambda event: self.markers.append(event.data["entity_id"]),
        )
        for domain, services in {
            "climate": ["set_temperature", "set_hvac_mode"],
            "switch": ["turn_on", "turn_off"],
            "input_boolean": ["turn_on", "turn_off"],
            "timer": ["start"],
            "input_datetime": ["set_datetime"],
        }.items():
            for service in services:
                self.hass.services.async_register(domain, service, self.handle)
        for entity, value in {
            HEAD: "off",
            MAIN: "off",
            BED: "on",
            ENABLED: "on",
            ONLINE: "on",
            OVERRIDE: "off",
            PERSON: "home",
            TIMER: "idle",
            FLAG: "off",
            "input_boolean.validation_main_zone": "on",
            "input_boolean.validation_bedrooms_zone": "on",
            "sensor.validation_living_temperature": "28",
            "sensor.validation_bedroom_temperature": "22",
            "sensor.validation_living_humidity": "invalid",
        }.items():
            self.set(entity, value)

    async def handle(self, call):
        ids = call.data["entity_id"]
        entity = ids if isinstance(ids, str) else ids[0]
        service = call.service
        self.calls.append((entity, service))
        if service == "set_hvac_mode":
            self.set(entity, call.data["hvac_mode"], {"temperature": 21})
            self.set(
                ZONE,
                "cool",
                {
                    "temperature": 24,
                    "supported_features": 1,
                    "min_temp": 23,
                    "max_temp": 27,
                    "target_temp_step": 1,
                },
            )
        elif service == "set_temperature":
            self.set(entity, "cool", {"temperature": call.data["temperature"]})
        elif service == "start":
            self.set(entity, "active")
        elif service == "set_datetime":
            self.set(
                entity, "2026-01-01 00:00:00", {"timestamp": call.data["timestamp"]}
            )
        elif self.confirm or service != "turn_on":
            self.set(entity, service.removeprefix("turn_"))
        self.after()

    async def execute(self, name, trigger, **options):
        key = f"blueprints/automation/{name}.yaml"
        source = validator.yaml_util.load_yaml(validator._REPOSITORY_ROOT / key)
        args = (
            {"schema": validator.BLUEPRINT_SCHEMA} if validator._SUPPORTS_SCHEMA else {}
        )
        blueprint = validator.Blueprint(source, path=key, **args)
        inputs = validator._load_validation_inputs()[key] | options
        instance = validator.BlueprintInputs(
            blueprint, {"use_blueprint": {"path": key, "input": inputs}}
        )
        instance.validate()
        actions = validator.PLATFORM_SCHEMA(instance.async_substitute())[
            validator.CONF_ACTIONS
        ]
        runner = validator.script.Script(self.hass, actions, name, "automation")
        await runner.async_run(
            {"trigger": trigger, "persons": inputs.get("persons", [])},
            context=Context(),
        )
        await self.hass.async_block_till_done()

    async def schedule(self, **options):
        now = dt_util.now()
        settings = dict(
            start_time=(now - timedelta(hours=1)).strftime("%H:%M:%S"),
            end_time=(now + timedelta(hours=1)).strftime("%H:%M:%S"),
            damper_delay=0,
            zone_temperature_settle_delay=0,
            zone_temperature_entities=[],
            damper_controller_available=ONLINE,
            cool_set=25,
            high_temp=24,
            low_temp=19,
        )
        await self.execute(
            "multi_zone_climate", {"platform": "time_pattern"}, **(settings | options)
        )
        self.assertEqual(self.markers, [entity for entity, _ in self.calls])

    async def test_open_then_start_then_sync_then_close(self):
        await self.schedule(
            zone_temperature_entities=[ZONE], zone_cool_temperature_offset=2
        )
        self.assertEqual(
            self.calls,
            [
                (MAIN, "turn_on"),
                (HEAD, "set_hvac_mode"),
                (HEAD, "set_temperature"),
                (ZONE, "set_temperature"),
                (BED, "turn_off"),
            ],
        )
        self.assertEqual(self.hass.states.get(ZONE).attributes["temperature"], 23)

    async def test_invalid_readings_hold_even_without_spill(self):
        self.set(HEAD, "heat")
        self.set("sensor.validation_living_temperature", "NaN")
        self.set("sensor.validation_bedroom_temperature", "unknown")
        await self.schedule(keep_one_damper_open=False)
        self.assertEqual(self.calls, [])

    async def test_good_sensor_survives_bad_peer(self):
        self.set("sensor.bad", "broken")
        await self.schedule(
            zones=[
                {
                    "damper_switch": MAIN,
                    "temp_sensors": [
                        "sensor.bad",
                        "sensor.validation_living_temperature",
                    ],
                }
            ]
        )
        self.assertEqual(self.calls[0], (MAIN, "turn_on"))

    async def test_disabled_zones_are_not_an_outage(self):
        self.set(HEAD, "cool")
        for zone in ("main", "bedrooms"):
            self.set(f"input_boolean.validation_{zone}_zone", "off")
        await self.schedule()
        self.assertEqual(
            self.calls, [(HEAD, "set_hvac_mode"), (MAIN, "turn_on"), (BED, "turn_off")]
        )
        self.assertEqual(self.hass.states.get(HEAD).state, "off")

    async def test_away_shutdown_keeps_old_spill_if_open_fails(self):
        self.set(PERSON, "not_home")
        self.set(HEAD, "heat")
        self.confirm = False
        await self.schedule()
        self.assertEqual(self.calls, [(HEAD, "set_hvac_mode"), (MAIN, "turn_on")])

    async def test_failed_open_blocks_start_and_close(self):
        self.confirm = False
        await self.schedule()
        self.assertEqual(self.calls, [(MAIN, "turn_on")])

    async def test_offline_controller_prevents_start(self):
        self.set(ONLINE, "off")
        await self.schedule()
        self.assertEqual(self.calls, [])

    async def test_head_only_does_not_require_controller(self):
        self.set(ONLINE, "off")
        await self.schedule(control_dampers=False, persons=[])
        self.assertEqual(
            self.calls, [(HEAD, "set_hvac_mode"), (HEAD, "set_temperature")]
        )

    async def test_occupancy_lost_during_open(self):
        self.after = lambda: self.set(PERSON, "not_home")
        await self.schedule()
        self.assertEqual(self.calls, [(MAIN, "turn_on")])

    async def test_controller_lost_after_mode_write(self):
        self.after = lambda: self.set(ONLINE, "off") if len(self.calls) == 2 else None
        await self.schedule()
        self.assertEqual(self.calls, [(MAIN, "turn_on"), (HEAD, "set_hvac_mode")])

    async def test_manual_takeover_during_open(self):
        self.after = lambda: self.set(OVERRIDE, "on")
        await self.schedule()
        self.assertEqual(self.calls, [(MAIN, "turn_on")])

    async def classify(self, trigger, **options):
        await self.execute(
            "climate_change_classifier", trigger, state_settle_seconds=0, **options
        )

    async def marker(self):
        await self.classify(
            SimpleNamespace(
                platform="event",
                id="scheduled_control",
                event=Event(
                    "multi_zone_climate_scheduled_control", {"entity_id": HEAD}
                ),
            )
        )

    async def test_preserve_planner_lease(self):
        self.set(
            TIMER,
            "active",
            {"finishes_at": (dt_util.utcnow() + timedelta(minutes=3)).isoformat()},
        )
        await self.marker()
        self.assertEqual(self.calls, [(FLAG, "turn_on")])

    async def test_paused_timer_untouched(self):
        self.set(TIMER, "paused")
        await self.marker()
        self.assertEqual(self.calls, [])

    async def test_legacy_guard_starts(self):
        await self.marker()
        self.assertEqual(self.calls, [(TIMER, "start"), (FLAG, "turn_on")])

    async def rebound(self, age, elapsed=2, user=None, **options):
        end = self.hass.states.get(TIMER).last_changed
        self.set(DAMPER, "on")
        await self.classify(
            SimpleNamespace(
                platform="state",
                id="damper",
                entity_id=DAMPER,
                from_state=State(
                    DAMPER, "off", last_changed=end - timedelta(seconds=age)
                ),
                to_state=State(
                    DAMPER,
                    "on",
                    last_changed=end + timedelta(seconds=elapsed),
                    context=Context(user_id=user),
                ),
            ),
            **options,
        )

    async def test_restarted_guard_uses_actual_start(self):
        self.set(STAMP, "2025-01-01 00:00:00", {"has_date": True, "has_time": True})
        end = self.hass.states.get(TIMER)
        await self.classify(
            SimpleNamespace(
                platform="state",
                id="schedule_guard_idle",
                entity_id=TIMER,
                from_state=State(
                    TIMER,
                    "active",
                    last_changed=end.last_changed - timedelta(seconds=60),
                ),
                to_state=end,
            ),
            guard_started_helper=STAMP,
        )
        self.assertEqual(self.calls, [(STAMP, "set_datetime"), (FLAG, "turn_off")])
        self.calls.clear()
        await self.rebound(35, guard_started_helper=STAMP)
        self.assertEqual(self.calls, [])
        await self.rebound(65, guard_started_helper=STAMP)
        self.assertEqual(self.calls, [(OVERRIDE, "turn_on")])

    async def test_legacy_rebound_window(self):
        await self.rebound(25)
        self.assertEqual(self.calls, [])
        await self.rebound(25, elapsed=151)
        self.assertEqual(self.calls, [(OVERRIDE, "turn_on")])

    async def test_explicit_user_change_wins(self):
        await self.rebound(15, user="user")
        self.assertEqual(self.calls, [(OVERRIDE, "turn_on")])

    async def test_active_no_demand_keeps_preferred_spill(self):
        self.set(HEAD, "cool")
        self.set("sensor.validation_living_temperature", "22")
        await self.schedule()
        self.assertEqual(
            self.calls, [(HEAD, "set_hvac_mode"), (MAIN, "turn_on"), (BED, "turn_off")]
        )

    async def test_away_shutdown_rechecks_return_home(self):
        self.set(PERSON, "not_home")
        self.set(HEAD, "cool")
        self.after = lambda: self.set(PERSON, "home")
        await self.schedule()
        self.assertEqual(self.calls, [(HEAD, "set_hvac_mode")])

    async def test_unavailable_zone_flag_is_not_deliberate_shutdown(self):
        self.set(HEAD, "cool")
        self.set("input_boolean.validation_main_zone", "off")
        self.set("input_boolean.validation_bedrooms_zone", "unavailable")
        await self.schedule()
        self.assertEqual(self.calls, [])

    async def test_disabled_schedule_still_stops_with_invalid_readings(self):
        self.set(ENABLED, "off")
        self.set(HEAD, "heat")
        self.set("sensor.validation_living_temperature", "unavailable")
        self.set("sensor.validation_bedroom_temperature", "broken")
        await self.schedule(keep_one_damper_open=False)
        self.assertEqual(self.calls, [(HEAD, "set_hvac_mode"), (BED, "turn_off")])

    async def test_unconfigured_availability_and_presence(self):
        self.set(ONLINE, "off")
        self.set(PERSON, "not_home")
        await self.schedule(damper_controller_available="", persons=[])
        self.assertEqual(self.calls[0], (MAIN, "turn_on"))
        self.assertEqual(self.calls[-1], (BED, "turn_off"))

    async def test_lost_airflow_blocks_closing_old_zone(self):
        self.after = lambda: self.set(MAIN, "off") if len(self.calls) == 3 else None
        await self.schedule()
        self.assertEqual(self.hass.states.get(BED).state, "on")

    async def test_short_shared_guard_extended_by_automation_service(self):
        self.set(
            TIMER,
            "active",
            {"finishes_at": (dt_util.utcnow() + timedelta(seconds=5)).isoformat()},
        )
        await self.classify(
            SimpleNamespace(
                platform="event",
                id="svc_climate_mode",
                event=Event(
                    "call_service",
                    {
                        "domain": "climate",
                        "service": "set_hvac_mode",
                        "service_data": {"entity_id": [HEAD]},
                    },
                    context=Context(parent_id="planner"),
                ),
            )
        )
        self.assertEqual(self.calls, [(TIMER, "start"), (FLAG, "turn_on")])

    async def test_legacy_guard_without_snapshot_does_not_hide_old_closure(self):
        await self.rebound(35)
        self.assertEqual(self.calls, [(OVERRIDE, "turn_on")])

    async def test_rebound_filter_can_be_disabled(self):
        await self.rebound(15, damper_restore_window_seconds=0)
        self.assertEqual(self.calls, [(OVERRIDE, "turn_on")])

    async def test_setpoint_restored_by_mode_change_is_rechecked(self):
        self.set(HEAD, "off", {"temperature": 25})
        await self.schedule()
        self.assertIn((HEAD, "set_temperature"), self.calls)
        self.assertEqual(self.hass.states.get(HEAD).attributes["temperature"], 25)

    async def test_noop_run_does_not_arm_guard(self):
        self.set(MAIN, "on")
        self.set(BED, "off")
        self.set(HEAD, "cool", {"temperature": 25})
        await self.schedule()
        self.assertEqual(self.calls, [])

    async def test_legacy_out_of_range_offset_skipped_after_start(self):
        await self.schedule(zone_temperature_entities=[ZONE])
        self.assertNotIn((ZONE, "set_temperature"), self.calls)
        self.assertEqual(self.calls[-1], (BED, "turn_off"))

    async def test_restarted_guard_does_not_clear_active_flag(self):
        self.set(FLAG, "on")
        self.set(TIMER, "active")
        await self.classify(
            SimpleNamespace(
                platform="event",
                id="schedule_guard_finished",
                event=Event("timer.finished", {"entity_id": TIMER}),
            )
        )
        self.assertEqual(self.calls, [])
