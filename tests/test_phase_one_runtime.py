"""Exercise expanded blueprints with real HA templates and simulated hardware."""

import asyncio
import tempfile
import unittest
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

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
OWNER = "binary_sensor.energy_planner_climate_control_active"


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

    def expand(self, name, options):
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
        config = validator.PLATFORM_SCHEMA(instance.async_substitute())
        runner = validator.script.Script(
            self.hass,
            config[validator.CONF_ACTIONS],
            name,
            "automation",
            script_mode=config["mode"],
            max_runs=config.get("max", 10),
        )
        variables = config.get("variables")
        return (
            config,
            runner,
            variables.async_render(self.hass, {}) if variables else {},
        )

    async def execute(self, name, trigger, **options):
        _, runner, variables = self.expand(name, options)
        await runner.async_run(
            {"trigger": trigger, **variables},
            context=Context(),
        )
        await self.hass.async_block_till_done()

    def settings(self, **options):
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
        return settings | options

    async def schedule(self, **options):
        await self.execute(
            "multi_zone_climate",
            {"platform": "time_pattern"},
            **self.settings(**options),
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

    async def test_external_ownership_blocks_start_and_shutdown(self):
        for state in (None, "unknown", "unavailable", "on"):
            if state:
                self.set(OWNER, state)
            with self.subTest(state=state):
                self.set(PERSON, "home")
                self.set(HEAD, "off")
                await self.schedule(external_climate_control_active=OWNER)
                self.set(HEAD, "cool")
                self.set(PERSON, "not_home")
                await self.schedule(external_climate_control_active=OWNER)
                self.assertEqual(self.calls, [])

    async def test_unconfigured_schedule_ignores_external_control(self):
        self.set(OWNER, "on")
        await self.schedule()
        self.assertEqual(self.calls[0], (MAIN, "turn_on"))

    async def test_takeover_during_open_interrupts_confirmation(self):
        self.set(OWNER, "off")
        self.confirm = False
        self.after = lambda: self.set(OWNER, "on")
        async with asyncio.timeout(3):
            await self.schedule(external_climate_control_active=OWNER)
        self.assertEqual(self.calls, [(MAIN, "turn_on")])

    async def test_takeover_during_settle_blocks_zone_and_close(self):
        self.set(OWNER, "off")

        def take_over():
            if self.calls[-1] == (HEAD, "set_temperature"):
                self.hass.loop.call_later(0.1, self.set, OWNER, "on")

        self.after = take_over
        async with asyncio.timeout(3):
            await self.schedule(
                external_climate_control_active=OWNER,
                zone_temperature_entities=[ZONE],
                zone_cool_temperature_offset=2,
                zone_temperature_settle_delay=60,
                damper_delay=60,
            )
        self.assertEqual(
            self.calls,
            [(MAIN, "turn_on"), (HEAD, "set_hvac_mode"), (HEAD, "set_temperature")],
        )

    async def test_takeover_during_shutdown_leaves_dampers_alone(self):
        self.set(OWNER, "off")
        self.set(HEAD, "cool")
        self.set(ENABLED, "off")
        self.after = lambda: self.set(OWNER, "on")
        await self.schedule(external_climate_control_active=OWNER)
        self.assertEqual(self.calls, [(HEAD, "set_hvac_mode")])

    async def test_short_takeover_still_invalidates_old_plan(self):
        self.set(OWNER, "off")

        def cycle():
            self.set(OWNER, "on")
            self.set(OWNER, "off")

        self.after = cycle
        await self.schedule(external_climate_control_active=OWNER)
        self.assertEqual(self.calls, [(MAIN, "turn_on")])

    async def attach_release(self, **options):
        """Use HA's state trigger and the expanded schedule's actual queue."""
        config, runner, schedule_vars = self.expand(
            "multi_zone_climate",
            self.settings(
                external_climate_control_active=OWNER, trigger_delay=60, **options
            ),
        )
        if setup := getattr(validator.trigger, "async_setup", None):
            await setup(self.hass)
        triggers = await validator.async_validate_trigger_config(
            self.hass,
            [
                t
                for t in config[validator.CONF_TRIGGERS]
                if t.get("id") in ("external_release", "recalculation_state")
            ],
        )
        gate = config[validator.CONF_CONDITIONS][0]["value_template"]
        gate.hass = self.hass

        async def dispatch(variables, context=None):
            current = {"attributes": {"current": runner.runs}}
            if gate.async_render({"this": current, **schedule_vars, **variables}):
                await runner.async_run(
                    {**schedule_vars, **variables},
                    context=context or Context(),
                )

        remove = await validator.trigger.async_initialize_triggers(
            self.hass,
            triggers,
            dispatch,
            "automation",
            "release",
            lambda *args: None,
        )
        self.assertIsNotNone(remove)
        self.addCleanup(remove)
        return runner, dispatch

    async def test_release_recalculates_without_watchdog_or_debounce(self):
        self.set(OWNER, "on")
        await self.attach_release()
        async with asyncio.timeout(3):
            self.set(OWNER, "off")
            await self.hass.async_block_till_done()
        self.assertEqual(self.calls[0], (MAIN, "turn_on"))
        self.assertEqual(self.calls[-1], (BED, "turn_off"))

    async def test_release_respects_manual_override(self):
        self.set(OWNER, "on")
        self.set(OVERRIDE, "on")
        await self.attach_release()
        self.set(OWNER, "off")
        await self.hass.async_block_till_done()
        self.assertEqual(self.calls, [])

    async def test_release_queues_fresh_demand_during_slow_service(self):
        self.set(OWNER, "off")
        runner, dispatch = await self.attach_release()
        opening = asyncio.Event()
        confirmed = asyncio.Event()

        async def slow_open(call):
            self.calls.append((MAIN, "turn_on"))
            opening.set()
            await confirmed.wait()
            self.set(MAIN, "on")

        self.hass.services.async_register("switch", "turn_on", slow_open)
        async with asyncio.timeout(3):
            ordinary = {"trigger": {"platform": "time_pattern", "id": "2"}}
            task = asyncio.create_task(dispatch(ordinary))
            await opening.wait()
            await dispatch(ordinary)
            self.assertEqual(runner.runs, 1)
            # Planner changes ownership independently of the outstanding service.
            self.set(OWNER, "on")
            self.set("sensor.validation_living_temperature", "22")
            self.set("sensor.validation_bedroom_temperature", "28")
            self.set(OWNER, "off")
            while runner.runs != 2:
                await asyncio.sleep(0)
            self.assertEqual(self.calls, [(MAIN, "turn_on")])
            confirmed.set()
            await task
            await self.hass.async_block_till_done()
        self.assertEqual(
            self.calls,
            [
                (MAIN, "turn_on"),
                (HEAD, "set_hvac_mode"),
                (HEAD, "set_temperature"),
                (MAIN, "turn_off"),
            ],
        )

    async def test_release_outside_window_does_nothing(self):
        self.set(OWNER, "on")
        await self.attach_release(start_time="00:00:00", end_time="00:00:00")
        self.set(OWNER, "off")
        await self.hass.async_block_till_done()
        self.assertEqual(self.calls, [])

    async def test_recovery_recalculates_even_if_also_listed_for_recalculation(self):
        self.set(OWNER, "unavailable")
        await self.attach_release(recalculation_entities=[OWNER])
        async with asyncio.timeout(3):
            self.set(OWNER, "off")
            await self.hass.async_block_till_done()
        self.assertEqual(self.calls[0], (MAIN, "turn_on"))
        self.assertEqual(len(self.calls), 4)

    async def test_release_attribute_updates_do_not_trigger(self):
        self.set(OWNER, "off")
        await self.attach_release()
        self.set(OWNER, "off", {"phase": None})
        await self.hass.async_block_till_done()
        self.assertEqual(self.calls, [])

    def head_for(self, mode, minutes, temperature=25):
        """Give the head a real state transition with a known age."""
        self.set(HEAD, "unavailable")
        self.set(
            HEAD,
            mode,
            {"temperature": temperature},
            timestamp=dt_util.utcnow().timestamp() - 60 * minutes,
        )

    async def test_cooling_start_margin_preserves_stop_threshold(self):
        self.set(MAIN, "on")
        self.set(BED, "off")
        self.set("sensor.validation_living_temperature", "24.17")
        await self.schedule(cool_start_margin=0.3)
        self.assertEqual(self.calls, [])
        self.set("sensor.validation_living_temperature", "24.31")
        await self.schedule(cool_start_margin=0.3)
        self.assertEqual(self.hass.states.get(HEAD).state, "cool")
        self.calls.clear()
        self.markers.clear()
        self.set("sensor.validation_living_temperature", "23.6")
        await self.schedule(cool_start_margin=0.3, cool_hysteresis=0.5)
        self.assertEqual(self.calls, [])
        self.set("sensor.validation_living_temperature", "23.5")
        await self.schedule(cool_start_margin=0.3, cool_hysteresis=0.5)
        self.assertEqual(self.hass.states.get(HEAD).state, "off")

    async def test_margin_respects_zone_helper_and_open_damper(self):
        self.set("input_number.validation_bedrooms_cool_threshold", "23")
        self.set("sensor.validation_bedroom_temperature", "23.17")
        self.set("input_boolean.validation_main_zone", "off")
        await self.schedule(cool_start_margin=0.3, keep_one_damper_open=False)
        self.assertEqual(self.hass.states.get(HEAD).state, "off")
        self.assertNotIn((HEAD, "set_hvac_mode"), self.calls)

    async def test_default_margin_retains_small_cooling_demand(self):
        self.set("sensor.validation_living_temperature", "24.03")
        await self.schedule()
        self.assertEqual(self.hass.states.get(HEAD).state, "cool")

    async def test_default_humidity_priority(self):
        self.set("sensor.validation_living_humidity", "70")
        await self.schedule(hum_high=60)
        self.assertEqual(self.hass.states.get(HEAD).state, "dry")

    async def test_weighted_humidity_changes_winner_and_damper_routing(self):
        self.set("sensor.validation_bedroom_temperature", "23")
        self.set("sensor.validation_bedroom_humidity", "70")
        await self.schedule(hum_high=60, dry_demand_weight=0.2)
        self.assertEqual(self.hass.states.get(HEAD).state, "cool")
        self.assertEqual(self.hass.states.get(BED).state, "off")
        self.assertEqual(self.hass.states.get(MAIN).state, "on")

    async def test_zero_weight_keeps_dry_as_fallback(self):
        self.set("sensor.validation_living_temperature", "23")
        self.set("sensor.validation_living_humidity", "70")
        await self.schedule(hum_high=60, dry_demand_weight=0)
        self.assertEqual(self.hass.states.get(HEAD).state, "dry")
        self.assertEqual(self.hass.states.get(MAIN).state, "on")

    async def test_zero_weight_prioritises_heat(self):
        self.set("sensor.validation_bedroom_temperature", "18")
        self.set("sensor.validation_living_temperature", "23")
        self.set("sensor.validation_living_humidity", "90")
        await self.schedule(hum_high=60, dry_demand_weight=0)
        self.assertEqual(self.hass.states.get(HEAD).state, "heat")

    async def test_run_hold_keeps_airflow_until_expiry(self):
        self.set("sensor.validation_living_temperature", "22")
        self.head_for("cool", 4)
        await self.schedule(minimum_run_minutes=5, keep_one_damper_open=False)
        self.assertEqual(self.calls, [])
        self.head_for("cool", 5)
        await self.schedule(minimum_run_minutes=5, keep_one_damper_open=False)
        self.assertEqual(self.calls, [(HEAD, "set_hvac_mode"), (BED, "turn_off")])

    async def test_off_hold_defers_all_startup_work(self):
        self.head_for("off", 4)
        await self.schedule(minimum_off_minutes=5)
        self.assertEqual(self.calls, [])
        self.head_for("off", 6)
        self.set(HEAD, "off", {"temperature": 24})
        await self.schedule(minimum_off_minutes=5)
        self.assertEqual(self.calls[0], (MAIN, "turn_on"))
        self.assertEqual(self.hass.states.get(HEAD).state, "cool")

    async def test_direct_switch_obeys_longer_limit(self):
        for run, change in ((5, 10), (10, 5)):
            self.head_for("heat", 6)
            await self.schedule(minimum_run_minutes=run, minimum_mode_minutes=change)
            self.assertEqual(self.calls, [])
        self.head_for("heat", 11)
        await self.schedule(minimum_run_minutes=5, minimum_mode_minutes=10)
        self.assertEqual(self.hass.states.get(HEAD).state, "cool")

    async def test_mode_hold_routes_remaining_current_demand(self):
        self.head_for("heat", 2, 21)
        self.set("sensor.validation_bedroom_temperature", "18")
        self.set(BED, "off")
        self.set(MAIN, "on")
        await self.schedule(minimum_mode_minutes=10, heat_set=21)
        self.assertEqual(self.calls, [(BED, "turn_on"), (MAIN, "turn_off")])

    async def test_mode_limit_does_not_delay_stop(self):
        self.head_for("dry", 1)
        self.set("sensor.validation_living_temperature", "22")
        await self.schedule(minimum_mode_minutes=20)
        self.assertEqual(self.hass.states.get(HEAD).state, "off")

    async def test_away_shutdown_bypasses_minimum_run(self):
        self.set(PERSON, "not_home")
        self.head_for("cool", 1)
        await self.schedule(minimum_run_minutes=20)
        self.assertEqual(self.hass.states.get(HEAD).state, "off")

    async def test_explicit_zone_shutdown_bypasses_minimum_run(self):
        for zone in ("main", "bedrooms"):
            self.set(f"input_boolean.validation_{zone}_zone", "off")
        self.head_for("cool", 1)
        await self.schedule(minimum_run_minutes=20)
        self.assertEqual(self.hass.states.get(HEAD).state, "off")

    async def test_damper_only_control_ignores_head_timers(self):
        await self.schedule(control_head_unit=False, minimum_off_minutes=20)
        self.assertEqual(self.calls, [(MAIN, "turn_on"), (BED, "turn_off")])

    async def test_timed_plan_invalidated_during_open(self):
        self.head_for("heat", 20)
        self.after = lambda: self.set(HEAD, "off")
        await self.schedule(minimum_off_minutes=5)
        self.assertEqual(self.calls, [(MAIN, "turn_on")])

    async def test_planner_release_observes_remaining_off_time(self):
        self.set(OWNER, "on")
        self.head_for("off", 2)
        await self.attach_release(minimum_off_minutes=5)
        self.set(OWNER, "off")
        await self.hass.async_block_till_done()
        self.assertEqual(self.calls, [])

    async def attach_expiry(self, **options):
        config, runner, variables = self.expand(
            "multi_zone_climate", self.settings(trigger_delay=60, **options)
        )
        if setup := getattr(validator.trigger, "async_setup", None):
            await setup(self.hass)
        triggers = await validator.async_validate_trigger_config(
            self.hass,
            [
                t
                for t in config[validator.CONF_TRIGGERS]
                if t.get("id", "").endswith("_elapsed")
            ],
        )
        trigger_vars = config["trigger_variables"].async_render(
            self.hass, {}, limited=True
        )

        async def dispatch(data, context=None):
            await runner.async_run({**variables, **data}, context=context or Context())

        remove = await validator.trigger.async_initialize_triggers(
            self.hass,
            triggers,
            dispatch,
            "automation",
            "expiry",
            lambda *args: None,
            variables=trigger_vars,
        )
        if remove:
            self.addCleanup(remove)

    async def test_expiry_recalculates_fresh_demand_without_debounce(self):
        await self.attach_expiry(
            minimum_run_minutes=5, minimum_mode_minutes=10, minimum_off_minutes=3
        )
        timers = {}

        def capture(hass, period, action, *args, **kwargs):
            timers[period.total_seconds()] = action
            return lambda: None

        with patch(
            "homeassistant.components.homeassistant.triggers.state.async_track_same_state",
            capture,
        ):
            self.head_for("cool", 6)
            await self.hass.async_block_till_done()
            self.assertEqual(set(timers), {300, 600})
            self.set("sensor.validation_living_temperature", "22")
            async with asyncio.timeout(3):
                timers[300]()
                await self.hass.async_block_till_done()
            self.assertEqual(self.hass.states.get(HEAD).state, "off")
            self.assertIn(180, timers)

    async def test_default_timing_attaches_no_expiry_listeners(self):
        await self.attach_expiry()
        with patch(
            "homeassistant.components.homeassistant.triggers.state.async_track_same_state"
        ) as track:
            self.set(HEAD, "heat")
            self.set(HEAD, "off")
            await self.hass.async_block_till_done()
            track.assert_not_called()

    async def test_timing_requires_known_mode(self):
        self.set(HEAD, "unavailable")
        await self.schedule(minimum_off_minutes=5)
        self.assertEqual(self.calls, [])

    async def test_timing_does_not_keep_disallowed_mode_running(self):
        self.head_for("heat", 1)
        self.set("sensor.validation_living_temperature", "22")
        await self.schedule(minimum_run_minutes=20, allow_heat=False)
        self.assertEqual(self.hass.states.get(HEAD).state, "off")

    async def test_timing_expiry_defers_to_external_owner(self):
        self.head_for("off", 10)
        self.set(OWNER, "on")
        await self.execute(
            "multi_zone_climate",
            {"platform": "state", "id": "off_elapsed"},
            **self.settings(
                minimum_off_minutes=5, external_climate_control_active=OWNER
            ),
        )
        self.assertEqual(self.calls, [])
