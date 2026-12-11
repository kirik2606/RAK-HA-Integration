"""Source-specific compatibility, no vehicle, no network."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import TestCase, main
from unittest.mock import patch, Mock

from custom_components.rak_ha.const import source_domain
from custom_components.rak_ha.telemetry import FIELDS, Field, project, resolve_entity
from custom_components.rak_ha.vehicles import Binding, binding_available
from custom_components.rak_ha.commands import automatic_motion_reason
from custom_components.rak_ha.guarded_action import native_trigger_matches
from custom_components.rak_ha.sensor_catalog import definitions, read_catalog, MAX_SENSORS

class Sources(TestCase):
    def test_catalog_declared_types_and_location(self):
        def row(path, kind="number"):
            return ("Sensor", path, kind, "mdi:gauge", True)
        declared = {"future_metric": row("future_metric"),
                    "new_gps": row("geo_ext.gnss_sat_gps"),
                    "secret": row("secret", "text"),
                    "speed": row("speed"),
                    "bad": row("bad", "unsupported"),
                    "bad_key!": row("bad"),
                    "unknown_unit": row("unknown_unit", "percent"),
                    "future_ev": row("ev_battery_level_Kwhr")}
        allowed = definitions(declared, {}, location=False)
        self.assertEqual(set(allowed), {"future_metric", "unknown_unit", "future_ev"})
        self.assertEqual(allowed["unknown_unit"][1].unit, "%")
        self.assertIn("new_gps", definitions(declared, {}, location=True))
        self.assertEqual(read_catalog(None, {}), [])
        self.assertEqual(MAX_SENSORS, 96)

    def test_exact_registry_binding(self):
        for domain in ("prizrak", "rak_car"):
            binding = Binding("device", "entry", "42", domain)
            data = binding.as_data()
            self.assertEqual(source_domain(data), domain)
            self.assertEqual(binding.unique_id, "5:entry:42")
            self.assertEqual("source_domain" in data, domain == "rak_car")
            with patch("custom_components.rak_ha.vehicles.discover",
                       return_value={"device": (binding, "test")}):
                self.assertTrue(binding_available(None, data))
                self.assertFalse(binding_available(None, {**data, "source_entry": "other"}))
                self.assertFalse(binding_available(None, {**data, "source_domain": "unknown"}))
                self.assertFalse(binding_available(None, {**data, "source_domain":
                    "prizrak" if domain == "rak_car" else "rak_car"}))
            for field in (FIELDS["rpm"], Field("button", "autolaunch_on")):
                unique = f"{domain}_42_{field.suffix}"
                item = SimpleNamespace(disabled_by=None, platform=domain,
                    unique_id=unique, device_id="device", config_entry_id="entry", domain=field.domain)
                reg = Mock()
                reg.async_get_entity_id.return_value = field.domain + ".renamed"
                reg.async_get.return_value = item
                with patch("custom_components.rak_ha.telemetry.er.async_get", return_value=reg):
                    self.assertEqual(resolve_entity(None, data, field), field.domain + ".renamed")
                    reg.async_get_entity_id.assert_called_with(field.domain, domain, unique)
                    for key in ("platform", "unique_id", "device_id", "config_entry_id", "domain", "disabled_by"):
                        original = getattr(item, key)
                        setattr(item, key, "wrong")
                        self.assertIsNone(resolve_entity(None, data, field))
                        setattr(item, key, original)

    def state(self, raw="0", seconds=1, **overrides):
        now = datetime.now(timezone.utc)
        attrs = {"unit_of_measurement": "km/h", "quality": "unverified", "last_known": False,
                 "field_observed_at": (now-timedelta(seconds=seconds)).isoformat(),
                 "vehicle_measured_at": None, **overrides}
        return SimpleNamespace(state=raw, last_updated=now, attributes=attrs, entity_id="sensor.rak_speed")

    def test_quality_and_units(self):
        field = FIELDS["speed"]
        state = self.state()
        reading = project(state, field, source="rak_car")
        self.assertEqual(reading["value"], 0)
        self.assertEqual(reading["quality"], "unverified")
        self.assertIsNone(reading["vehicle_measured_at"])
        for bad in (self.state(seconds=121), self.state(seconds=-10),
                    self.state(quality="stale", last_known=True),
                    self.state(field_observed_at=None), self.state(last_known=True)):
            reading = project(bad, field, display=True, source="rak_car")
            self.assertIsNone(reading["value"])
            self.assertEqual(automatic_motion_reason({"fields":{"speed": reading}}), "motion_unknown")
        state = self.state(unit_of_measurement=None)
        self.assertEqual(project(state, field, display=True, source="rak_car")["quality"], "invalid")
        self.assertEqual(project(state, field, display=True, source="prizrak")["value"], 0)
        old = self.state(seconds=1000)
        old.last_updated -= timedelta(seconds=999)
        self.assertEqual(project(old, field, display=True, historical=True, source="rak_car")["value"], 0)
        self.assertIsNone(project(old, field, display=True, source="rak_car")["value"])

    def test_stale_native_threshold_cannot_trigger(self):
        old, new = self.state("0"), self.state("10")
        spec = {"trigger": {"type": "threshold", "field": "speed", "direction": "above", "value": 5}}
        row = Mock()
        row.as_dict.return_value = {"changed_variables": {"this": {"entity_id": "automation.test"},
            "trigger": {"platform": "numeric_state", "entity_id": new.entity_id,
                        "from_state": old, "to_state": new}}}
        trace = {"trigger/0": [row]}
        self.assertTrue(native_trigger_matches(trace, "automation.test", spec, lambda _: new.entity_id, rak_car=True))
        old.attributes["quality"] = "stale"
        self.assertFalse(native_trigger_matches(trace, "automation.test", spec, lambda _: new.entity_id, rak_car=True))

if __name__ == "__main__":
    main()
