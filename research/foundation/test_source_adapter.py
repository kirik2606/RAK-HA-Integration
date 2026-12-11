"""Source-specific compatibility, no vehicle, no network."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import asyncio
from unittest import TestCase, IsolatedAsyncioTestCase, main
from unittest.mock import patch, Mock

from custom_components.rak_ha.const import source_domain
from custom_components.rak_ha.telemetry import FIELDS, EXTRA, Field, project, resolve_entity, source_observation_usable
from custom_components.rak_ha.vehicles import Binding, binding_available, source_conflict
from custom_components.rak_ha import active_binding, RECOVERY_RUNTIME
from homeassistant.config_entries import ConfigEntryState
from custom_components.rak_ha.commands import automatic_motion_reason
from custom_components.rak_ha.guarded_action import native_trigger_matches
from custom_components.rak_ha.sensor_catalog import definitions, read_catalog, MAX_SENSORS
from custom_components.rak_ha.events import Subscription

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

    def test_single_gateway_reserves_id_and_runtime_conflicts(self):
        old = Binding("old", "old-source", "42", "prizrak").as_data()
        new = Binding("new", "new-source", "42", "rak_car").as_data()
        other = Binding("other", "other-source", "43", "rak_car").as_data()
        same_domain = Binding("duplicate", "restored-source", "42", "prizrak").as_data()
        def gateway(entry_id, data, loaded=True):
            return SimpleNamespace(entry_id=entry_id, data=data, domain="rak_ha",
                                   state=ConfigEntryState.LOADED if loaded else ConfigEntryState.NOT_LOADED)
        old_entry, new_entry = gateway("old-gateway", old), gateway("new-gateway", new)
        entries = [old_entry]
        config = SimpleNamespace(async_entries=lambda domain: entries if domain == "rak_ha" else [],
                                 async_get_entry=lambda key: next((e for e in entries if e.entry_id == key), None))
        hass = SimpleNamespace(config_entries=config, data={RECOVERY_RUNTIME: SimpleNamespace(
            initialized=True, paused=False), "rak_ha": {"old-gateway": object(), "new-gateway": object()}})
        self.assertTrue(source_conflict(hass, new))
        self.assertTrue(source_conflict(hass, same_domain))
        self.assertFalse(source_conflict(hass, other))
        self.assertFalse(source_conflict(hass, old, entry_id="old-gateway"))
        self.assertTrue(source_conflict(hass, {}))
        with patch("custom_components.rak_ha.binding_available", return_value=True):
            self.assertTrue(active_binding(hass, "old-gateway"))
            entries.append(new_entry)
            self.assertFalse(active_binding(hass, "old-gateway"))
            self.assertFalse(active_binding(hass, "new-gateway"))
            entries[:] = [old_entry, gateway("restored", same_domain, loaded=False)]
            self.assertFalse(active_binding(hass, "old-gateway"))
            entries[:] = [old_entry]
            self.assertTrue(active_binding(hass, "old-gateway"))
            self.assertFalse(active_binding(hass, "new-gateway"))

    def test_live_receipt_and_history_timestamp_are_distinct(self):
        state = self.state("0", seconds=10)
        field = FIELDS["speed"]
        received = state.attributes["field_observed_at"]
        ha_time = state.last_updated.isoformat()
        live = project(state, field, display=True, source="rak_car")
        self.assertEqual(live["ha_observed_at"], received)
        self.assertEqual(live["value"], 0)
        self.assertIsNone(live["vehicle_measured_at"])
        self.assertEqual(project(state, field, display=True, historical=True,
                                 source="rak_car")["ha_observed_at"], ha_time)
        self.assertEqual(project(state, field, display=True, source="prizrak")["ha_observed_at"], ha_time)
        state.last_updated += timedelta(seconds=1)
        self.assertEqual(project(state, field, display=True, source="rak_car"), live)
        state.attributes["quality"] = "stale"
        state.attributes["last_known"] = True
        stale = project(state, field, display=True, source="rak_car")
        self.assertEqual(stale["ha_observed_at"], received)
        self.assertIsNone(stale["value"])
        self.assertEqual(stale["quality"], "unavailable")
        for raw in (None, "bad", "2026-01-01T00:00:00", 123, "x" * 65,
                    (datetime.now(timezone.utc)+timedelta(seconds=30)).isoformat()):
            bad = self.state(field_observed_at=raw)
            result = project(bad, field, display=True, source="rak_car")
            self.assertIsNone(result["ha_observed_at"])
            self.assertIsNone(result["value"])
            self.assertFalse(source_observation_usable(bad))
        # Even a receipt before wall-clock time cannot postdate its own HA state.
        bad = self.state(seconds=1)
        bad.last_updated -= timedelta(seconds=2)
        self.assertIsNone(project(bad, field, source="rak_car")["ha_observed_at"])
        self.assertFalse(source_observation_usable(bad))
        # Display-only synthetic/identity fields retain HA publication time.
        metadata = self.state("synthetic", field_observed_at=None, unit_of_measurement=None)
        result = project(metadata, EXTRA["serial_no"], display=True, source="rak_car")
        self.assertEqual(result["ha_observed_at"], metadata.last_updated.isoformat())
        self.assertEqual(result["value"], "synthetic")

    def test_extended_last_known_is_not_live_evidence(self):
        field = FIELDS["speed"]
        for state in (self.state("12", seconds=121), self.state("12", quality="stale", last_known=True)):
            strict = project(state, field, display=True, source="rak_car")
            extended = project(state, field, display=True, source="rak_car", include_last_known=True)
            self.assertIsNone(strict["value"])
            self.assertNotIn("last_known_value", strict)
            self.assertIsNone(extended["value"])
            self.assertEqual(extended["quality"], "unavailable")
            self.assertEqual(extended["last_known_value"], 12)
            self.assertEqual(automatic_motion_reason({"fields":{"speed": extended}}), "motion_unknown")
        fresh = project(self.state("12", seconds=119), field, display=True, source="rak_car", include_last_known=True)
        self.assertEqual(fresh["value"], 12)
        self.assertNotIn("last_known_value", fresh)
        for state in (self.state("12", field_observed_at=None), self.state("12", seconds=-5),
                      self.state("12", last_known=True), self.state("unknown", seconds=150),
                      self.state("12", seconds=150, unit_of_measurement="V")):
            reading = project(state, field, display=True, source="rak_car", include_last_known=True)
            self.assertIsNone(reading["value"])
            self.assertNotIn("last_known_value", reading)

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

class SubscriptionExpiry(IsolatedAsyncioTestCase):
    async def test_timeout_projects_expiry_without_ha_event(self):
        state = Sources().state("0", seconds=1)
        field = FIELDS["speed"]
        original = project(state, field, source="rak_car", display=True)
        self.assertEqual(original["value"], 0)
        subscription = Subscription.__new__(Subscription)
        subscription.closed = False
        subscription.scope = "state"
        subscription.sequence = 0
        subscription.dirty = asyncio.Event()
        subscription.mapping = {"speed": "sensor.synthetic"}
        subscription._mapping = lambda: subscription.mapping
        subscription._authorize = Mock()
        subscription.remove_listener = Mock()
        subscription.previous = {"fields": {"speed": original}}
        subscription._snapshot = lambda: {"fields": {"speed": project(
            state, field, source="rak_car", display=True)}}
        # Simulate the passage of time, without any update or dirty event.
        future = datetime.now(timezone.utc) + timedelta(seconds=121)
        with patch("custom_components.rak_ha.telemetry.datetime", wraps=datetime) as clock:
            clock.now.return_value = future
            with patch("custom_components.rak_ha.events.WAIT_SECONDS", 0):
                result = await subscription.next()
                self.assertEqual(result["kind"], "delta")
                self.assertEqual(result["fields"]["speed"]["quality"], "unavailable")
                self.assertIsNone(result["fields"]["speed"]["value"])
                self.assertEqual(result["fields"]["speed"]["ha_observed_at"], original["ha_observed_at"])
                self.assertEqual((await subscription.next())["kind"], "idle")
        subscription.close()

if __name__ == "__main__":
    main()
