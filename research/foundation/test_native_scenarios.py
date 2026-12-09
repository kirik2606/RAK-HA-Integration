"""Pure candidate compiler checks; real HA config roundtrip is separate."""
import unittest
from uuid import uuid4
from custom_components.rak_ha.native_scenarios import compile_native, action_matches, logical_spec
from custom_components.rak_ha.scenarios import InvalidScenario


class NativeTests(unittest.TestCase):
    def spec(self):
        return {"name": "Synthetic", "trigger": {"type": "time", "at": "08:00", "weekdays": [0]},
                "conditions": {"group": "and", "children": [
                    {"field": "rpm", "operator": "gt", "value": 0},
                    {"field": "ignition", "operator": "ne", "value": True}]},
                "action": "start"}

    def resolve(self, field):
        return ("binary_sensor." if field == "ignition" else "sensor.") + "synthetic_" + field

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
