import unittest
"""Internal command and logical scenario tests. No HA command or automation service."""
import asyncio
from copy import deepcopy
from unittest import IsolatedAsyncioTestCase, TestCase, main
from unittest.mock import AsyncMock
from uuid import uuid4

from custom_components.rak_ha.commands import CommandDenied, CommandExecutor, current_source_safety, automatic_motion_reason, automatic_source_reason
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from custom_components.rak_ha.guarded_action import native_trigger_matches, plain_native_config, run_native_start
from custom_components.rak_ha.native_scenarios import action_matches
from homeassistant.util.yaml.loader import parse_yaml
from custom_components.rak_ha.execution import ExecutionLedger, ExecutionError, vehicle_scope
from custom_components.rak_ha.scenarios import InvalidScenario, validate_scenario, conditions_met


class Commands(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.ledger = ExecutionLedger.__new__(ExecutionLedger)
        self.ledger.lock = asyncio.Lock()
        self.ledger._data = {"server_id": str(uuid4()), "vehicles": {}}
        self.ledger._save = AsyncMock()
        self.scope = vehicle_scope("synthetic")
        self.allowed = True
        self.safe = True
        self.sender = AsyncMock(return_value=True)
        self.now = 0
        self.executor = CommandExecutor(self.ledger, lambda owner, scope, action: self.allowed,
            lambda scope, action: self.safe, self.sender, clock=lambda: self.now)

    def offer(self):
        return self.executor.offer("owner", self.scope, "start")

    async def test_reserve_then_send_once(self):
        key = self.offer()
        result = await self.executor.execute("owner", key)
        self.assertEqual(result["status"], "sent")
        self.assertEqual(self.ledger.journal(self.scope)[0]["status"], "sent")
        self.sender.assert_awaited_once_with(self.scope, "start")
        with self.assertRaises(CommandDenied):
            await self.executor.execute("owner", key)

    async def test_wrong_owner_and_expiry(self):
        key = self.offer()
        with self.assertRaises(CommandDenied):
            await self.executor.execute("other", key)
        self.now = 31
        with self.assertRaises(CommandDenied):
            await self.executor.execute("owner", key)
        self.sender.assert_not_awaited()

    async def test_revocation_while_writing(self):
        key = self.offer()
        async def change(data):
            self.allowed = False
        self.ledger._save.side_effect = change
        result = await self.executor.execute("owner", key)
        self.assertEqual(result["status"], "blocked")
        self.sender.assert_not_awaited()

    async def test_write_failure(self):
        key = self.offer()
        self.ledger._save.side_effect = ExecutionError("synthetic")
        with self.assertRaises(ExecutionError):
            await self.executor.execute("owner", key)
        self.sender.assert_not_awaited()

    async def test_unknown_and_no_retry(self):
        key = self.offer()
        self.sender.side_effect = TimeoutError
        result = await self.executor.execute("owner", key)
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(self.ledger.journal(self.scope)[0]["status"], "unknown")
        with self.assertRaises(CommandDenied):
            await self.executor.execute("owner", key)
        self.sender.assert_awaited_once()

    async def test_disjoint_prepared_command_during_ledger_commit(self):
        # The second vehicle already had its own offer. An in-progress write
        # is not permission to send; B can wait for durable storage and recheck.
        other = vehicle_scope("other")
        first = self.offer()
        second = self.executor.offer("owner", other, "start")
        entered, release = asyncio.Event(), asyncio.Event()
        async def hold_first(_):
            if not entered.is_set():
                entered.set()
                await release.wait()
        self.ledger._save.side_effect = hold_first
        a = asyncio.create_task(self.executor.execute("owner", first))
        await entered.wait()
        b = asyncio.create_task(self.executor.execute("owner", second))
        try:
            await asyncio.sleep(0)
            self.sender.assert_not_awaited()
        finally:
            release.set()
        result = await asyncio.gather(a,b,return_exceptions=True)
        self.assertEqual([r.get("status") if isinstance(r,dict) else type(r).__name__
                          for r in result], ["sent","sent"])
        self.assertEqual(self.sender.await_count, 2)

    async def test_parallel_no_queue(self):
        first, second = self.offer(), self.offer()
        entered, release = asyncio.Event(), asyncio.Event()
        async def send(scope, action):
            entered.set()
            await release.wait()
            return True
        self.sender.side_effect = send
        task = asyncio.create_task(self.executor.execute("owner", first))
        await entered.wait()
        with self.assertRaises(CommandDenied):
            await self.executor.execute("owner", second)
        release.set()
        await task
        self.sender.assert_awaited_once()

    async def test_automatic_motion_interlock(self):
        reading = {"value": 0, "quality": "unverified", "vehicle_measured_at": None}
        def reason(**changes):
            return automatic_motion_reason({"fields": {"speed": {**reading, **changes}}})
        self.assertIsNone(reason())
        self.assertEqual(reason(value=0.1), "vehicle_moving")
        self.assertEqual(reason(value=42, quality="unverified"), "vehicle_moving")
        self.assertEqual(reason(value=None), "motion_unknown")
        self.assertEqual(reason(value=float("nan")), "motion_unknown")
        self.assertEqual(reason(quality="unknown"), "motion_unknown")
        fields = {"speed": reading, "rpm": {"value": 0, "quality": "unverified"},
                  "ignition": {"value": False, "quality": "unverified"},
                  "connection": {"value": True, "quality": "unverified"}}
        self.assertIsNone(automatic_source_reason({"fields": fields}, "start"))
        self.assertEqual(automatic_source_reason({"fields": fields}, "stop"), "engine_not_running")
        fields["rpm"]["value"] = 500
        self.assertEqual(automatic_source_reason({"fields": fields}, "stop"), "vehicle_not_locked")
        fields["central_lock"] = {"value": False, "quality": "unverified"}
        self.assertEqual(automatic_source_reason({"fields": fields}, "stop"), "guard_not_enabled")
        fields["guard"] = {"value": True, "quality": "unverified"}
        self.assertIsNone(automatic_source_reason({"fields": fields}, "stop"))
        for field, bad in (("rpm", 0), ("speed", 1), ("speed", None),
                           ("central_lock", True), ("central_lock", None), ("guard", False),
                           ("guard", None), ("connection", False)):
            changed = deepcopy(fields)
            changed[field]["value"] = bad
            self.assertIsNotNone(automatic_source_reason({"fields": changed}, "stop"))
        fields["rpm"]["value"] = 0
        fields["connection"]["value"] = False
        self.assertEqual(automatic_source_reason({"fields": fields}, "start"), "connection_unavailable")
        self.assertIsNone(automatic_source_reason({"fields": fields}, "start", session_independent=True))
        fields["speed"]["value"] = 1
        self.assertEqual(automatic_source_reason({"fields": fields}, "start", session_independent=True), "vehicle_moving")
        fields["speed"]["value"] = None
        self.assertEqual(automatic_source_reason({"fields": fields}, "start", session_independent=True), "motion_unknown")

    async def test_native_dispatch_reserves_and_rechecks(self):
        self.ledger.hass = SimpleNamespace(config=SimpleNamespace(time_zone="UTC"))
        hass = SimpleNamespace(data={}, services=SimpleNamespace(async_call=AsyncMock()))
        identifier = str(uuid4())
        spec = {"action": "start", "trigger": {"type": "time"}}
        await run_native_start(hass, self.ledger, self.scope, identifier, spec,
                               lambda: (None, "button.synthetic"))
        hass.services.async_call.assert_awaited_once_with("button", "press",
            {"entity_id": "button.synthetic"}, blocking=True)
        self.assertEqual(self.ledger.journal(self.scope)[0]["status"], "sent")
        # A second native action cannot bypass the persisted shared limit.
        with self.assertRaises(Exception):
            await run_native_start(hass, self.ledger, self.scope, identifier, spec,
                                   lambda: (None, "button.synthetic"))
        hass.services.async_call.assert_awaited_once()
        self.assertEqual(self.ledger.journal(self.scope)[-1]["status"], "blocked")

    async def test_native_stop_reservation_does_not_consume_start_quota(self):
        self.ledger.hass = SimpleNamespace(config=SimpleNamespace(time_zone="UTC"))
        hass = SimpleNamespace(data={}, services=SimpleNamespace(async_call=AsyncMock()))
        identifier = str(uuid4())
        spec = {"action": "stop", "trigger": {"type": "time"}}
        await run_native_start(hass, self.ledger, self.scope, identifier, spec,
                               lambda: (None, "button.synthetic_cancel"))
        hass.services.async_call.assert_awaited_once_with("button", "press",
            {"entity_id": "button.synthetic_cancel"}, blocking=True)
        self.assertEqual(self.ledger._data["vehicles"][self.scope]["starts"], [])
        row = self.ledger.journal(self.scope)[0]
        self.assertEqual((row["action"], row["origin"], row["status"], row["scenario_id"]),
                         ("stop", "automatic", "sent", identifier))
        await self.ledger.async_reserve_auto_start(self.scope)
        self.assertEqual(len(self.ledger._data["vehicles"][self.scope]["starts"]), 1)

    async def test_native_stop_rechecks_after_durable_reservation(self):
        self.ledger.hass = SimpleNamespace(config=SimpleNamespace(time_zone="UTC"))
        hass = SimpleNamespace(data={}, services=SimpleNamespace(async_call=AsyncMock()))
        checks = iter([(None, "button.synthetic_cancel"), ("vehicle_moving", None)])
        with self.assertRaises(Exception):
            await run_native_start(hass, self.ledger, self.scope, str(uuid4()),
                {"action": "stop", "trigger": {"type": "time"}}, lambda: next(checks))
        hass.services.async_call.assert_not_awaited()
        self.assertEqual(self.ledger.journal(self.scope)[0]["status"], "blocked")

    async def test_native_stop_interval_once_per_window(self):
        self.ledger.hass = SimpleNamespace(config=SimpleNamespace(time_zone="UTC"))
        from custom_components.rak_ha.execution import LimitDenied
        now = datetime(2026, 12, 9, 12, tzinfo=timezone.utc)
        identifier = str(uuid4())
        rule = {"type": "interval", "minutes": 5, "start": "10:00", "end": "14:00",
                "weekdays": [now.weekday()]}
        await self.ledger.async_reserve_auto_stop(self.scope, scenario_id=identifier,
                                                  trigger=rule, now=now)
        with self.assertRaises(LimitDenied):
            await self.ledger.async_reserve_auto_stop(self.scope, scenario_id=identifier,
                trigger=rule, now=now + timedelta(minutes=5))

    async def test_new_native_actions_use_only_fixed_service_and_journal(self):
        self.ledger.hass = SimpleNamespace(config=SimpleNamespace(time_zone="UTC"))
        hass = SimpleNamespace(data={}, services=SimpleNamespace(async_call=AsyncMock()))
        for action in ("guard_on", "guard_off", "notify"):
            identifier = str(uuid4())
            spec = {"action": action, "trigger": {"type": "time"}}
            target = "button.synthetic_" + action
            if action == "notify":
                spec["action_params"] = {"title": "Synthetic", "message": "Battery low"}
                target = "persistent_notification.create"
            await run_native_start(hass, self.ledger, self.scope, identifier, spec,
                                   lambda: (None, target))
            if action == "notify":
                hass.services.async_call.assert_awaited_with("persistent_notification", "create",
                    {"title": "Synthetic", "message": "Battery low",
                     "notification_id": "rak_ha_" + identifier}, blocking=True)
            else:
                hass.services.async_call.assert_awaited_with("button", "press",
                    {"entity_id": target}, blocking=True)
            row = self.ledger.journal(self.scope)[-1]
            self.assertEqual((row["action"], row["status"], row["scenario_id"]), (action, "sent", identifier))
        self.assertEqual(hass.services.async_call.await_count, 3)
        self.assertEqual(self.ledger._data["vehicles"][self.scope]["starts"], [])

    async def test_native_movement_blocks_without_reservation(self):
        self.ledger.hass = SimpleNamespace(config=SimpleNamespace(time_zone="UTC"))
        hass = SimpleNamespace(data={}, services=SimpleNamespace(async_call=AsyncMock()))
        with self.assertRaises(Exception):
            await run_native_start(hass, self.ledger, self.scope, str(uuid4()),
                {"action": "start", "trigger": {"type": "time"}}, lambda: ("vehicle_moving", None))
        hass.services.async_call.assert_not_awaited()
        self.assertEqual(self.ledger.journal(self.scope)[0]["status"], "blocked")

    async def test_loaded_yaml_normalizes_without_relaxing_ownership(self):
        identifier = str(uuid4())
        config = parse_yaml(f"""
id: rak_ha_{identifier}
alias: Synthetic automation
triggers:
  - trigger: time
    at: "08:00:00"
    weekday: [mon]
conditions: []
actions:
  - action: rak_ha.execute_scenario
    data:
      scenario_id: {identifier}
      operation: start
mode: single
""")
        plain = plain_native_config(config)
        self.assertIs(type(plain), dict)
        self.assertIs(type(plain["actions"]), list)
        self.assertIs(type(plain["actions"][0]), dict)
        self.assertTrue(action_matches(plain, identifier))
        self.assertFalse(action_matches(plain, str(uuid4())))
        plain["actions"][0]["data"]["extra"] = True
        self.assertFalse(action_matches(plain, identifier))
        self.assertIsNone(plain_native_config({"a": {1: "not a string key"}}))
        self.assertIsNone(plain_native_config({"a": float("nan")}))

    async def test_native_trace_denies_forced_run(self):
        entity = "automation.synthetic"
        spec = {"trigger": {"type": "time"}}
        def trace(platform):
            return {"trigger/0": [SimpleNamespace(as_dict=lambda: {
                "changed_variables": {"this": {"entity_id": entity}, "trigger": {"platform": platform}}})]}
        self.assertTrue(native_trigger_matches(trace("time"), entity, spec, lambda field: None))
        self.assertFalse(native_trigger_matches(trace(None), entity, spec, lambda field: None))
        self.assertFalse(native_trigger_matches(None, entity, spec, lambda field: None))

    async def test_source_never_claims_safety(self):
        snapshot = {"speed": 0, "rpm": 0, "ignition": False}
        for action in ("start", "stop", "guard_on", "guard_off"):
            self.assertFalse(current_source_safety(snapshot, action))
            self.assertFalse(current_source_safety(snapshot, action, automatic=True))


class Scenarios(TestCase):
    def spec(self):
        return {"name": "Synthetic", "trigger": {"type": "interval", "minutes": 5,
                "start": "22:00", "end": "06:00", "weekdays": [0, 6]},
                "conditions": {"group": "and", "children": [
                    {"field": "rpm", "operator": "eq", "value": 0},
                    {"group": "or", "children": [{"field": "temperature", "operator": "lt", "value": -5},
                      {"field": "ignition", "operator": "eq", "value": False}]}]},
                "action": "start"}

    def test_valid_but_disabled(self):
        self.assertEqual(validate_scenario(self.spec(), 9),
                         {"valid": True, "enabled": False, "execution_available": False})

    def test_reject_limits_and_arbitrary_actions(self):
        for count in (10, -1):
            with self.assertRaises(InvalidScenario):
                validate_scenario(self.spec(), count)
        for action in ("button.press", "sms", "notify"):
            spec = self.spec()
            spec["action"] = action
            with self.assertRaises(InvalidScenario):
                validate_scenario(spec, 0)
        spec = self.spec()
        spec["trigger"]["minutes"] = 4
        with self.assertRaises(InvalidScenario):
            validate_scenario(spec, 0)
        spec = self.spec()
        spec["conditions"]["children"] *= 6
        with self.assertRaises(InvalidScenario):
            validate_scenario(spec, 0)

    def test_notification_plain_text_and_closed_parameters(self):
        spec = self.spec()
        spec["action"] = "notify"
        spec["action_params"] = {"title": "Synthetic", "message": "Low battery"}
        self.assertTrue(validate_scenario(spec, 0)["valid"])
        for bad in ({"title": "x", "message": "{{ states('sensor.secret') }}"},
                    {"title": "x", "message": "{% set a=1 %}"},
                    {"title": "x", "message": "x", "service": "button.press"},
                    {"title": "x", "message": "x" * 1001}):
            spec["action_params"] = bad
            with self.assertRaises(InvalidScenario):
                validate_scenario(spec, 0)

    def test_depth_and_unknown_values(self):
        spec = self.spec()
        conditions = spec["conditions"]
        fields = {"rpm": {"quality": "valid", "value": 0},
                  "ignition": {"quality": "unverified", "value": False}}
        self.assertFalse(conditions_met(conditions, fields))
        fields["temperature"] = {"quality": "valid", "value": -10}
        self.assertTrue(conditions_met(conditions, fields))
        spec["conditions"] = {"group": "and", "children": [conditions]}
        with self.assertRaises(InvalidScenario):
            validate_scenario(spec, 0)

    def test_transition_and_threshold(self):
        for trigger in (
            {"type": "transition", "field": "ignition", "from": False, "to": True, "hold_seconds": 0},
            {"type": "threshold", "field": "rpm", "direction": "above", "value": 1000, "hold_seconds": 5},
            {"type": "time", "at": "08:00", "weekdays": [1]},
        ):
            spec = self.spec()
            spec["trigger"] = trigger
            self.assertTrue(validate_scenario(spec, 0)["valid"])


if __name__ == "__main__":
    main(verbosity=2)


class KnownGuardTests(unittest.TestCase):
    def test_no_duplicate_guard_operations(self):
        fields = {"guard": {"value": False, "quality": "unverified"}}
        self.assertEqual(automatic_source_reason({"fields": fields}, "guard_off"), "already_open")
        self.assertIsNone(automatic_source_reason({"fields": fields}, "guard_on"))
        fields["guard"]["value"] = True
        self.assertEqual(automatic_source_reason({"fields": fields}, "guard_on"), "already_guarded")
        self.assertIsNone(automatic_source_reason({"fields": fields}, "guard_off"))
        fields["central_lock"] = {"value": True, "quality": "unverified"}
        self.assertEqual(automatic_source_reason({"fields": fields}, "guard_off"), "already_open")
