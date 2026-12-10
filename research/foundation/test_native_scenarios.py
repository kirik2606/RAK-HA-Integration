"""Pure candidate compiler checks; real HA config roundtrip is separate."""
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4
from custom_components.rak_ha.native_scenarios import compile_native, action_matches, logical_spec
from custom_components.rak_ha.scenarios import InvalidScenario, NUMERIC_FIELDS
from custom_components.rak_ha.native_scenarios import native_entity, native_unit_matches
from custom_components.rak_ha.telemetry import FIELDS, project


class NativeTests(unittest.TestCase):
    def spec(self):
        return {"name": "Synthetic", "trigger": {"type": "time", "at": "08:00", "weekdays": [0]},
                "conditions": {"group": "and", "children": [
                    {"field": "rpm", "operator": "gt", "value": 0},
                    {"field": "ignition", "operator": "ne", "value": True}]},
                "action": "start"}

    def resolve(self, field):
        return ("binary_sensor." if field in ("ignition", "guard", "central_lock") else "sensor.") + "synthetic_" + field

    def test_known_missing_native_units_without_relaxing_safety_snapshot(self):
        for key in sorted(NUMERIC_FIELDS):
            field = FIELDS[key]
            for attrs in ({}, {"unit_of_measurement": field.unit}):
                state = SimpleNamespace(attributes=attrs)
                hass = SimpleNamespace(states=SimpleNamespace(get=lambda entity: state))
                with patch("custom_components.rak_ha.native_scenarios.resolve_entity",
                           return_value="sensor.synthetic_" + key):
                    self.assertEqual(native_entity(hass, {}, key), "sensor.synthetic_" + key)
                self.assertTrue(native_unit_matches(state, key))
            for attrs in ({"unit_of_measurement": "unexpected"}, {"unit_of_measurement": ""}):
                self.assertFalse(native_unit_matches(SimpleNamespace(attributes=attrs), key))
            self.assertFalse(native_unit_matches(None, key))
        from datetime import datetime, timezone
        for key in ("speed", "rpm"):
            state = SimpleNamespace(attributes={}, state="0", last_updated=datetime.now(timezone.utc))
            self.assertEqual(project(state, FIELDS[key])["quality"], "invalid")
        self.assertFalse(native_unit_matches(SimpleNamespace(attributes={}), "sim_balance"))

    def test_dynamic_actions_roundtrip(self):
        for action in ("guard_on", "guard_off", "notify"):
            spec = self.spec()
            spec["conditions"] = None
            spec["action"] = action
            if action == "notify":
                spec["action_params"] = {"title": "Synthetic", "message": "Battery low"}
            identifier = str(uuid4())
            config = compile_native(spec, identifier, 0, self.resolve)
            self.assertFalse(config["initial_state"])
            self.assertEqual(config["conditions"], [])
            self.assertEqual(logical_spec(config, identifier, self.resolve), spec)
            config["actions"][0]["data"]["extra"] = "forbidden"
            self.assertFalse(action_matches(config, identifier))

    def test_native_shape(self):
        key = str(uuid4())
        config = compile_native(self.spec(), key, 0, self.resolve)
        self.assertFalse(config["initial_state"])
        self.assertEqual(config["triggers"][0]["weekday"], ["mon"])
        self.assertEqual(config["conditions"][0]["conditions"][1]["state"], "off")
        self.assertTrue(action_matches(config, key))
        config["actions"].append({"action": "button.press"})
        self.assertFalse(action_matches(config, key))

    def test_no_lossy_translation(self):
        spec = self.spec()
        spec["conditions"]["children"][0]["operator"] = "eq"
        with self.assertRaises(InvalidScenario):
            compile_native(spec, str(uuid4()), 0, self.resolve)
        spec = self.spec()
        spec["trigger"] = {"type": "interval", "minutes": 7,
                           "start": "22:00", "end": "06:00", "weekdays": [0]}
        # An arbitrary seven-minute interval is now exactly represented
        # by a single native time trigger with a fixed set of slots.
        key = str(uuid4())
        spec["conditions"] = None
        config = compile_native(spec, key, 0, self.resolve)
        self.assertEqual(config["triggers"][0]["at"][:3], ["22:00:00", "22:07:00", "22:14:00"])
        self.assertIn("00:06:00", config["triggers"][0]["at"])
        self.assertEqual(logical_spec(config, key, self.resolve), spec)
        config["conditions"][0]["value_template"] = "{{ true }}"
        with self.assertRaises(InvalidScenario):
            logical_spec(config, key, self.resolve)

    def test_stop_conditions_are_mandatory_and_outside_user_tree(self):
        spec = self.spec()
        spec["action"] = "stop"
        # The reverse compiler canonicalizes boolean ne true to eq false.
        spec["conditions"]["children"][1] = {
            "field": "ignition", "operator": "eq", "value": False}
        spec["conditions"]["group"] = "or"
        key = str(uuid4())
        config = compile_native(spec, key, 0, self.resolve)
        mandatory = config["conditions"][0]
        self.assertEqual(mandatory["condition"], "and")
        self.assertEqual(mandatory["conditions"][0], {
            "condition": "numeric_state", "entity_id": "sensor.synthetic_rpm", "above": 0})
        self.assertEqual(mandatory["conditions"][1]["state"], "off")
        self.assertEqual(mandatory["conditions"][2]["state"], "on")
        self.assertIn("float(default=none) == 0",
                      mandatory["conditions"][3]["value_template"])
        self.assertEqual(config["conditions"][1]["condition"], "or")
        self.assertEqual(logical_spec(config, key, self.resolve), spec)
        config["conditions"][0]["conditions"][2]["state"] = "off"
        with self.assertRaises(InvalidScenario):
            logical_spec(config, key, self.resolve)
        config = compile_native(spec, key, 0, self.resolve)
        config["conditions"].pop(0)
        with self.assertRaises(InvalidScenario):
            logical_spec(config, key, self.resolve)

    def test_stop_interval_roundtrip(self):
        spec = self.spec()
        spec["action"] = "stop"
        # The reverse compiler canonicalizes boolean ne true to eq false.
        spec["conditions"]["children"][1] = {
            "field": "ignition", "operator": "eq", "value": False}
        spec["trigger"] = {"type": "interval", "minutes": 10,
                           "start": "22:00", "end": "06:00", "weekdays": [0]}
        key = str(uuid4())
        config = compile_native(spec, key, 0, self.resolve)
        self.assertEqual(len(config["conditions"]), 3)
        self.assertEqual(logical_spec(config, key, self.resolve), spec)

    def test_native_state_and_numeric_triggers(self):
        for trigger in (
            {"type": "transition", "field": "ignition", "from": False, "to": True, "hold_seconds": 10},
            {"type": "threshold", "field": "rpm", "direction": "above", "value": 100, "hold_seconds": 10},
        ):
            spec = self.spec()
            spec["trigger"] = trigger
            config = compile_native(spec, str(uuid4()), 0, self.resolve)
            self.assertEqual(config["triggers"][0]["for"], {"seconds": 10})


if __name__ == "__main__":
    unittest.main(verbosity=2)
