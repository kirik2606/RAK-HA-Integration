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
from custom_components.rak_ha.sensor_catalog import definitions, read_catalog, custom_rows, MAX_SENSORS
from custom_components.rak_ha.events import Subscription

class Sources(TestCase):
    def test_extra_action_catalog_exact_binding_and_permission(self):
        from custom_components.rak_ha.source_commands import CommandInspection, extra_source_ready
        from custom_components.rak_ha import EXECUTION_RUNTIME
        binding = Binding("device", "entry", "42", "rak_car").as_data()
        client = SimpleNamespace(provider="starline", additional_command_ready=Mock(return_value=True),
                                 send_gateway_extension=Mock())
        coordinator = SimpleNamespace(client=client, catalog=[{"device_id": 42}])
        hass = SimpleNamespace(data={"rak_car": {"entry": coordinator},
                                    EXECUTION_RUNTIME: SimpleNamespace(ready=True)},
                               config_entries=Mock(), states=Mock(), services=Mock())
        hass.config_entries.async_get_entry.return_value = SimpleNamespace(data=binding)
        hass.states.get.return_value = SimpleNamespace(state="2026-01-01")
        hass.services.has_service.return_value = True
        grants = {"vehicle.read", "command.autolaunch_extend", "command.trunk_open"}
        session = SimpleNamespace(permits=lambda scope: scope in grants,
                                  authorized_entry=lambda scope: "gateway")
        inspection = CommandInspection(hass)
        def resolve(hass, entry, action):
            return "button.extension" if action == "autolaunch_extend" else None
        with patch("custom_components.rak_ha.source_commands.resolve_command", side_effect=resolve):
            self.assertEqual(inspection.additional_catalog(session),
                             [{"id": "autolaunch_extend", "available": True}])
            client.additional_command_ready.assert_called_with(42, "AutolaunchExtend")
            client.additional_command_ready.return_value = False
            self.assertEqual(inspection.additional_catalog(session),
                             [{"id": "autolaunch_extend", "available": False}])
            grants.remove("vehicle.read")
            self.assertEqual(inspection.additional_catalog(session), [])
            self.assertFalse(inspection.check(session, "autolaunch_extend")["available"])
            grants.add("vehicle.read")
            grants.remove("command.autolaunch_extend")
            self.assertEqual(inspection.additional_catalog(session), [])
        client.additional_command_ready.return_value = True
        self.assertFalse(extra_source_ready(hass, {**binding, "source_id": "43"}, "trunk_open"))
        self.assertFalse(extra_source_ready(hass, {**binding, "source_domain": "prizrak"}, "trunk_open"))
        self.assertFalse(extra_source_ready(hass, binding, "start"))
        coordinator.catalog.append({"device_id": "42"})
        self.assertFalse(extra_source_ready(hass, binding, "trunk_open"))

    def test_extra_permissions_update_and_catalog_parity(self):
        from custom_components.rak_ha.config_flow import selected_permissions
        from custom_components.rak_ha.execution import ACTIONS, EXTRA_ACTIONS
        from custom_components.rak_ha.security_store import PERMISSIONS
        from custom_components.rak_ha.source_commands import COMMAND_FIELDS, EXTRA_PROVIDER_COMMANDS, CommandInspection
        from custom_components.rak_ha import EXECUTION_RUNTIME
        self.assertEqual(set(EXTRA_PROVIDER_COMMANDS), EXTRA_ACTIONS)
        self.assertEqual(set(COMMAND_FIELDS) - ACTIONS, EXTRA_ACTIONS)
        self.assertTrue({"command." + key for key in EXTRA_ACTIONS} <= PERMISSIONS)
        legacy = ["vehicle_read", "command_guard_on"]
        self.assertEqual(set(selected_permissions(legacy)), {"vehicle.read", "command.guard_on"})
        grants = set(selected_permissions(legacy, grant_extra=True))
        self.assertEqual(grants, {"vehicle.read", "command.guard_on"} |
                         {"command." + key for key in EXTRA_ACTIONS})
        self.assertNotIn("command.guard_off", grants)
        self.assertNotIn("vehicle.location", grants)
        actions = {"siren_on": "SirenOn", "siren_off": "SirenOff",
                   "autolaunch_combined": "AutolaunchCombined"}
        binding = Binding("device", "entry", "42", "rak_car").as_data()
        client = SimpleNamespace(provider="zont", additional_command_ready=Mock(return_value=True))
        coordinator = SimpleNamespace(client=client, catalog=[{"device_id": 42}])
        hass = SimpleNamespace(data={"rak_car": {"entry": coordinator},
                                    EXECUTION_RUNTIME: SimpleNamespace(ready=True)},
                               config_entries=Mock(), states=Mock(), services=Mock())
        hass.config_entries.async_get_entry.return_value = SimpleNamespace(data=binding)
        hass.states.get.return_value = SimpleNamespace(state="2026-01-01")
        hass.services.has_service.return_value = True
        session = SimpleNamespace(permits=lambda scope: scope in grants,
                                  authorized_entry=lambda scope: "gateway")
        inspection = CommandInspection(hass)
        with patch("custom_components.rak_ha.source_commands.resolve_command",
                   side_effect=lambda h, e, a: "button." + a if a in actions else None):
            self.assertEqual(inspection.additional_catalog(session),
                             [{"id": a, "available": True} for a in sorted(actions)])
            for command in actions.values():
                client.additional_command_ready.assert_any_call(42, command)
            grants.remove("command.siren_off")
            self.assertEqual(inspection.additional_catalog(session),
                             [{"id": a, "available": True} for a in sorted(actions) if a != "siren_off"])
            client.additional_command_ready.return_value = False
            self.assertTrue(all(not row["available"] for row in inspection.additional_catalog(session)))
            grants.remove("vehicle.read")
            self.assertEqual(inspection.additional_catalog(session), [])

    def test_explicit_closed_session_adapter_is_source_bound(self):
        from custom_components.rak_ha.source_commands import manual_session_target, closed_session_device, explicit_command_target
        client = SimpleNamespace(provider="prizrak", device_states={42: {"connection_state": "Disconnected"}},
                                 manual_command_available=Mock(return_value=True), send_manual_command=Mock())
        coordinator = SimpleNamespace(client=client, catalog=[{"device_id": 42}])
        hass = SimpleNamespace(data={"rak_car": {"entry": coordinator}})
        binding = Binding("device", "entry", "42", "rak_car").as_data()
        self.assertEqual(manual_session_target(hass, binding, "guard_on"), (client, 42, "GuardOn"))
        client.manual_command_available.assert_called_with(42, "GuardOn")
        before = explicit_command_target(hass, binding, "guard_on")
        client.device_states[42]["connection_state"] = "Connected"
        self.assertEqual(explicit_command_target(hass, binding, "guard_on"), before)
        self.assertIsNone(manual_session_target(hass, binding, "guard_on"))
        client.device_states[42]["connection_state"] = "Disconnected"
        for bad in ({**binding, "source_id": "43"}, {**binding, "source_entry": "other"},
                    {**binding, "source_domain": "prizrak"}):
            self.assertIsNone(manual_session_target(hass, bad, "guard_on"))
        for state in ("ConnectFailed", "WaitingForConnect", "Connected", None):
            client.device_states[42]["connection_state"] = state
            self.assertIsNone(manual_session_target(hass, binding, "guard_on"))
            self.assertEqual(explicit_command_target(hass, binding, "guard_on"), before)
        client.device_states[42]["connection_state"] = "Disconnected"
        client.manual_command_available.return_value = False
        self.assertEqual(closed_session_device(hass, binding), (client, 42))
        self.assertIsNone(manual_session_target(hass, binding, "guard_on"))
        client.manual_command_available.return_value = True
        coordinator.catalog = []
        self.assertIsNone(manual_session_target(hass, binding, "guard_on"))
        client.send_manual_command.assert_not_called()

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
                    "future_ev": row("ev_battery_level_Kwhr"),
                    "remote_start_remaining_seconds": row("arbitrary_source_path"),
                    "remote_start_reason": row("arbitrary_source_text", "text")}
        allowed = definitions(declared, {}, location=False)
        self.assertEqual(set(allowed), {"future_metric", "unknown_unit", "future_ev"})
        self.assertEqual(allowed["unknown_unit"][1].unit, "%")
        self.assertIn("new_gps", definitions(declared, {}, location=True))
        self.assertEqual(read_catalog(None, {}), [])
        self.assertEqual(MAX_SENSORS, 96)

    def test_custom_sensor_catalog(self):
        uid = "a" * 32
        foreign = "b" * 32
        key = f"custom_{uid}"
        unique_id = f"rak_car_custom_entry_{uid}"
        data = Binding("device", "entry", "42", "rak_car").as_data()
        definition = {"name": "Free tank capacity", "device_id": "42",
                      "unit": "L", "template": "{{ 60 - 35 }}"}
        configured = {uid: definition, foreign: {**definition, "device_id": "43"}}
        entry = SimpleNamespace(domain="rak_car", state=ConfigEntryState.LOADED,
                                options={"custom_sensors": configured})
        item = SimpleNamespace(platform="rak_car", domain="sensor",
                               unique_id=unique_id, config_entry_id="entry",
                               device_id="device", disabled_by=None)
        registry = Mock()
        registry.async_get_entity_id.return_value = "sensor.custom_renamed"
        registry.async_get.return_value = item
        state = self.state("25", unit_of_measurement="L")
        state.attributes = {"unit_of_measurement": "L"}
        hass = SimpleNamespace(config_entries=Mock(), states=Mock())
        hass.config_entries.async_get_entry.return_value = entry
        hass.states.get.return_value = state
        with patch("custom_components.rak_ha.sensor_catalog.er.async_get", return_value=registry), patch(
                "custom_components.rak_ha.sensor_catalog.resolve_entity", return_value=None):
            def rows():
                return read_catalog(hass, data, location=True)
            result = rows()
            self.assertEqual(len(result), 1)
            self.assertEqual(result[0], {"id": key, "name": definition["name"],
                "kind": "number", "category": "other", "value": 25.0,
                "unit": "L", "quality": "unverified",
                "ha_observed_at": state.last_updated.isoformat(), "vehicle_measured_at": None})
            registry.async_get_entity_id.assert_called_with("sensor", "rak_car", unique_id)
            self.assertEqual(list(custom_rows(hass, data, location=False)), [])
            self.assertEqual(read_catalog(hass, data, location=False), [])
            self.assertEqual(read_catalog(hass, {**data, "source_domain": "prizrak"}, location=True), [])
            for attr in ("platform", "domain", "device_id", "config_entry_id", "unique_id", "disabled_by"):
                previous = getattr(item, attr)
                setattr(item, attr, "wrong")
                self.assertEqual(rows(), [])
                setattr(item, attr, previous)
            for raw, quality in (("0", "unverified"), ("-1.5", "unverified"),
                                 ("unknown", "unknown"), ("unavailable", "unavailable"),
                                 ("nan", "invalid"), ("inf", "invalid"), ("bad", "invalid")):
                state.state = raw
                result = rows()[0]
                self.assertEqual(result["quality"], quality)
                self.assertEqual(result["value"], float(raw) if quality == "unverified" else None)
            state.state = "12"
            state.attributes = {"unit_of_measurement": "V"}
            self.assertEqual(rows()[0]["quality"], "invalid")
            state.attributes = {"unit_of_measurement": "L"}
            definition["name"] = "Renamed"
            self.assertEqual(rows()[0]["id"], key)
            self.assertEqual(rows()[0]["name"], "Renamed")
            self.assertEqual(rows()[0]["value"], 12)
            entry.state = ConfigEntryState.NOT_LOADED
            self.assertEqual(rows(), [])
            entry.state = ConfigEntryState.LOADED
            del configured[uid]
            self.assertEqual(rows(), [])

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
        self.assertEqual(stale["value"], 0)
        self.assertEqual(stale["quality"], "unverified")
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

    def test_explicit_vehicle_presence_only_exact_native_contract(self):
        from custom_components.rak_ha.telemetry import project_vehicle_presence
        state=self.state('off', seconds=10)
        source_at=(state.last_updated-timedelta(seconds=20)).isoformat()
        state.attributes.update(vehicle_presence_online=False,
            vehicle_presence_basis='pandora_status', vehicle_presence_observed_at=source_at, vehicle_measured_at=source_at)
        result=project_vehicle_presence(state, 'pandora')
        self.assertEqual(result, {'online':False, 'basis':'pandora_status','observed_at':source_at})
        state.last_updated += timedelta(seconds=1)
        self.assertEqual(project_vehicle_presence(state, 'pandora'),result)
        self.assertIsNone(project_vehicle_presence(state, None))
        self.assertIsNone(project_vehicle_presence(state, 'prizrak'))
        self.assertIsNone(project_vehicle_presence(state, 'zont'))
        for raw in ('unknown','unavailable','on'):
            state.state=raw
            self.assertIsNone(project_vehicle_presence(state, 'pandora'))
        state.state='off'; state.attributes.pop('vehicle_presence_observed_at')
        self.assertIsNone(project_vehicle_presence(state, 'pandora'))

    def test_measured_observation_is_separate_from_receipt(self):
        field = EXTRA["engine_running"]
        state = self.state("on", seconds=10)
        measured = state.last_updated - timedelta(seconds=20)
        state.attributes["vehicle_measured_at"] = measured.isoformat()
        live = project(state, field, display=True, source="rak_car")
        self.assertIs(live["value"], True)
        self.assertEqual(live["ha_observed_at"], state.attributes["field_observed_at"])
        self.assertEqual(live["vehicle_measured_at"], measured.isoformat())
        self.assertIsNone(project(state, field, display=True, source="prizrak")["vehicle_measured_at"])
        self.assertIsNone(project(state, field, display=True, source="rak_car",
                                  historical=True)["vehicle_measured_at"])
        for invalid in ("bad", "2026-01-01T10:00:00", state.last_updated.isoformat()):
            state.attributes["vehicle_measured_at"] = invalid
            self.assertIsNone(project(state, field, display=True, source="rak_car")["vehicle_measured_at"])
            self.assertIs(project(state, field, display=True, source="rak_car")["value"], True)

    def test_starline_wire_observes_remote_start_without_claiming_engine_status(self):
        from custom_components.rak_ha.telemetry import Telemetry
        binding = Binding("device", "entry", "starline_abcd", "rak_car").as_data()
        client = SimpleNamespace(provider="starline")
        coordinator = SimpleNamespace(client=client, catalog=[{"device_id": "starline_abcd"}])
        hass = SimpleNamespace(data={"rak_car": {"entry": coordinator}},
                               config_entries=Mock(), states=Mock())
        hass.config_entries.async_get_entry.return_value = SimpleNamespace(data=binding)
        hass.states.get.return_value = self.state("on")
        telemetry = Telemetry(hass)
        with patch("custom_components.rak_ha.telemetry.active_binding", return_value=True), \
                patch("custom_components.rak_ha.telemetry.er.async_get", return_value=Mock()), \
                patch("custom_components.rak_ha.telemetry.resolve_entity",
                      side_effect=lambda _hass, _binding, field: "binary_sensor.remote" if field.suffix == "remote_start" else None):
            fields = telemetry.snapshot("gateway", display=True)["fields"]
            self.assertIs(fields["remote_start"]["value"], True)
            self.assertNotIn("engine_running", fields)
            self.assertNotIn("remote_start", telemetry.snapshot("gateway")["fields"])
            hass.states.get.return_value = None
            self.assertIsNone(telemetry.snapshot("gateway", display=True)["fields"]["remote_start"]["value"])
            client.provider = "zont"
            self.assertNotIn("remote_start", telemetry.snapshot("gateway", display=True)["fields"])
            client.provider = "starline"
            coordinator.catalog = [{"device_id": "starline_different"}]
            self.assertNotIn("remote_start", telemetry.snapshot("gateway", display=True)["fields"])


    def test_autostart_registry_projection_and_legacy_alias(self):
        from custom_components.rak_ha.telemetry import Telemetry

        binding = Binding("device", "entry", "42", "rak_car").as_data()
        client = SimpleNamespace(provider="zont")
        coordinator = SimpleNamespace(client=client, catalog=[{"device_id": "42"}])
        hass = SimpleNamespace(data={"rak_car": {"entry": coordinator}}, config_entries=Mock(), states=Mock())
        hass.config_entries.async_get_entry.return_value = SimpleNamespace(data=binding)
        session = self.state("on", unit_of_measurement=None)
        deadline = self.state("2026-01-01T04:05:06+03:00", unit_of_measurement=None)
        foreign = self.state("off", unit_of_measurement=None)
        entries = {
            "binary_sensor.session": SimpleNamespace(disabled_by=None, platform="rak_car", domain="binary_sensor",
                unique_id="rak_car_42_remote_start", device_id="device", config_entry_id="entry"),
            "sensor.deadline": SimpleNamespace(disabled_by=None, platform="rak_car", domain="sensor",
                unique_id="rak_car_42_remote_start_until", device_id="device", config_entry_id="entry"),
            "binary_sensor.foreign": SimpleNamespace(disabled_by=None, platform="rak_car", domain="binary_sensor",
                unique_id="rak_car_42_program_neutral", device_id="wrong-device", config_entry_id="entry"),
        }
        reg = SimpleNamespace(async_get=entries.get, async_get_entity_id=lambda domain, platform, unique_id:
            next((key for key, entry in entries.items()
                  if (entry.domain, entry.platform, entry.unique_id) == (domain, platform, unique_id)), None))
        hass.states.get.side_effect = {
            "binary_sensor.session": session, "sensor.deadline": deadline, "binary_sensor.foreign": foreign,
        }.get
        with patch("custom_components.rak_ha.telemetry.active_binding", return_value=True), \
                patch("custom_components.rak_ha.telemetry.er.async_get", return_value=reg):
            telemetry = Telemetry(hass)
            fields = telemetry.snapshot("gateway", display=True)["fields"]
            self.assertIs(fields["remote_start_session"]["value"], True)
            self.assertEqual(fields["remote_start_until"]["value"], "2026-01-01T01:05:06+00:00")
            self.assertNotIn("remote_start", fields)  # v5.4.5 legacy behavior only on StarLine
            self.assertNotIn("program_neutral", fields)
            self.assertNotIn("remote_start_readiness", fields)
            self.assertNotIn("remote_start_session", telemetry.snapshot("gateway")["fields"])
            self.assertNotIn("remote_start_session", telemetry.snapshot("gateway", location=True)["fields"])
            session.state = "unavailable"
            unavailable = telemetry.snapshot("gateway", display=True)["fields"]["remote_start_session"]
            self.assertIsNone(unavailable["value"])
            self.assertEqual(unavailable["quality"], "unavailable")
            entries["binary_sensor.session"].disabled_by = "user"
            disabled = telemetry.snapshot("gateway", display=True)["fields"]["remote_start_session"]
            self.assertIsNone(disabled["value"])
            self.assertIsNone(disabled["ha_observed_at"])
            session.state = "off"
            entries["binary_sensor.session"].disabled_by = None
            client.provider = "starline"
            fields = telemetry.snapshot("gateway", display=True)["fields"]
            self.assertIs(fields["remote_start"]["value"], False)
            self.assertEqual(fields["remote_start_session"], fields["remote_start"])
            entries["binary_sensor.session"].device_id = "foreign"
            fields = telemetry.snapshot("gateway", display=True)["fields"]
            self.assertNotIn("remote_start_session", fields)
            self.assertIsNone(fields["remote_start"]["value"])  # legacy placeholder, never foreign data

    def test_autostart_fields_keep_quality_units_and_distinct_receipt(self):
        from custom_components.rak_ha.telemetry import AUTOSTART_DISPLAY_FIELDS

        seconds = AUTOSTART_DISPLAY_FIELDS["remote_start_remaining_seconds"]
        minutes = AUTOSTART_DISPLAY_FIELDS["remote_start_remaining_minutes"]
        first = self.state("520", unit_of_measurement="s")
        # A provider session timestamp can stay fixed while its countdown changes.
        # The source supplies a new receipt, but no per-field physical timestamp.
        second = self.state("496", unit_of_measurement="s")
        for raw, state in ((520, first), (496, second)):
            read = project(state, seconds, display=True, source="rak_car")
            self.assertEqual(read["value"], raw)
            self.assertIs(type(read["value"]), int)
            self.assertEqual(read["unit"], "s")
            self.assertEqual(read["ha_observed_at"], state.attributes["field_observed_at"])
            self.assertIsNone(read["vehicle_measured_at"])
        first.last_updated += timedelta(seconds=1)
        self.assertEqual(project(first, seconds, display=True, source="rak_car")["ha_observed_at"],
                         first.attributes["field_observed_at"])
        second.attributes.update(quality="stale", last_known=True)
        self.assertEqual(project(second, seconds, display=True, source="rak_car")["quality"], "stale")
        self.assertEqual(project(second, seconds, display=True, source="rak_car")["value"], 496)
        read = project(self.state("19", unit_of_measurement="min"), minutes, display=True, source="rak_car")
        self.assertEqual((read["value"], read["unit"]), (19, "min"))
        for raw, unit in (("19", "min"), ("23", None), ("19.5", "s"), ("-1", "s"), ("86401", "s")):
            reading = project(self.state(raw, unit_of_measurement=unit), seconds, display=True, source="rak_car")
            self.assertEqual(reading["quality"], "invalid")
            self.assertIsNone(reading["value"])
        for raw, key in (("Park", "remote_start_readiness"), ("synthetic-private-text", "remote_start_reason"),
                         ("2026-01-01T00:00:00", "remote_start_until")):
            reading = project(self.state(raw), AUTOSTART_DISPLAY_FIELDS[key], display=True, source="rak_car")
            self.assertEqual(reading["quality"], "invalid")
            self.assertIsNone(reading["value"])
        readiness = AUTOSTART_DISPLAY_FIELDS["remote_start_readiness"]
        self.assertEqual(project(self.state("blocked"), readiness, display=True, source="rak_car")["value"],
                         "blocked")
        self.assertIsNone(project(self.state("unknown"), readiness, display=True, source="rak_car")["value"])
        self.assertIsNone(project(first, seconds, display=True, source="prizrak")["value"])
        self.assertIsNone(project(first, seconds, display=True, source="rak_car", historical=True)["value"])

    def test_fuel_percent_is_distinct_from_litres_and_bounded(self):
        field = EXTRA["fuel_percent"]
        state = self.state("42", unit_of_measurement="%")
        reading = project(state, field, display=True, source="rak_car")
        self.assertEqual((reading["value"], reading["unit"]), (42, "%"))
        self.assertIsNone(project(state, FIELDS["fuel_level"], display=True, source="rak_car")["value"])
        state.state = "101"
        self.assertIsNone(project(state, field, display=True, source="rak_car")["value"])

    def test_known_values_do_not_expire(self):
        field = FIELDS["speed"]
        for state in (self.state("12", seconds=121), self.state("12", seconds=86400),
                      self.state("12", quality="stale", last_known=True)):
            strict = project(state, field, display=True, source="rak_car")
            extended = project(state, field, display=True, source="rak_car", include_last_known=True)
            self.assertEqual(strict, extended)
            self.assertEqual(strict["value"], 12)
            self.assertEqual(strict["quality"], "unverified")
            self.assertNotIn("last_known_value", strict)
            self.assertEqual(automatic_motion_reason({"fields":{"speed": strict}}), "vehicle_moving")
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
        for bad in (self.state(seconds=-10),
                    self.state(quality="stale", last_known=False),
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
        self.assertEqual(project(old, field, display=True, source="rak_car")["value"], 0)

    def test_known_native_threshold_ignores_age(self):
        old, new = self.state("0"), self.state("10")
        spec = {"trigger": {"type": "threshold", "field": "speed", "direction": "above", "value": 5}}
        row = Mock()
        row.as_dict.return_value = {"changed_variables": {"this": {"entity_id": "automation.test"},
            "trigger": {"platform": "numeric_state", "entity_id": new.entity_id,
                        "from_state": old, "to_state": new}}}
        trace = {"trigger/0": [row]}
        self.assertTrue(native_trigger_matches(trace, "automation.test", spec, lambda _: new.entity_id, rak_car=True))
        old.attributes["quality"] = "stale"
        old.attributes["last_known"] = True
        self.assertTrue(native_trigger_matches(trace, "automation.test", spec, lambda _: new.entity_id, rak_car=True))

class SubscriptionExpiry(IsolatedAsyncioTestCase):
    async def test_one_mapping_scan_per_delivery_and_reject_registry_change(self):
        from homeassistant.core import HomeAssistant
        from custom_components.rak_ha.telemetry import Telemetry, TelemetryUnavailable
        from unittest.mock import call

        hass = HomeAssistant("/tmp")
        binding = Binding("device", "source", "42").as_data()
        hass.config_entries = SimpleNamespace(async_get_entry=lambda _: SimpleNamespace(data=binding))
        rows = {f"sensor.{axis}": SimpleNamespace(
            domain="sensor", platform="prizrak", unique_id=f"prizrak_42_{axis}",
            device_id="device", config_entry_id="source", disabled_by=None)
            for axis in ("latitude", "longitude")}
        lookup = Mock(side_effect=lambda d, p, u: next((key for key, row in rows.items()
                      if (row.domain, row.platform, row.unique_id) == (d, p, u)), None))
        registry = SimpleNamespace(async_get=rows.get, async_get_entity_id=lookup)
        session = SimpleNamespace(authorized_entry=lambda _: "gateway")
        unit = {"unit_of_measurement": "°"}
        hass.states.async_set("sensor.latitude", "51", unit)
        hass.states.async_set("sensor.longitude", "4", unit)
        with (patch("custom_components.rak_ha.telemetry.active_binding", return_value=True),
              patch("custom_components.rak_ha.events.active_binding", return_value=True),
              patch("custom_components.rak_ha.telemetry.er.async_get", return_value=registry)):
            sub = Subscription(hass, Telemetry(hass), session, "location")
            self.addCleanup(sub.close)
            self.assertEqual(sub.initial()["fields"]["latitude"]["value"], 51)
            for value in (52, 53):
                hass.states.async_set("sensor.latitude", str(value), unit)
            await hass.async_block_till_done()
            latitude_lookup = call("sensor", "prizrak", "prizrak_42_latitude")
            lookup.reset_mock()
            delta = await sub.next()
            self.assertEqual((delta["kind"], delta["sequence"], delta["fields"]["latitude"]["value"]),
                             ("delta", 1, 53))
            # One current registry check, one scoped projection, no replay of the scan.
            self.assertEqual(lookup.call_args_list.count(latitude_lookup), 2)
            with patch("custom_components.rak_ha.events.WAIT_SECONDS", 0):
                lookup.reset_mock()
                self.assertEqual((await sub.next())["kind"], "idle")
                self.assertEqual(lookup.call_args_list.count(latitude_lookup), 2)
                rows["sensor.latitude"].device_id = "other"
                with self.assertRaises(TelemetryUnavailable):
                    await sub.next()
                self.assertTrue(sub.closed)

    async def test_timeout_does_not_expire_known_fields(self):
        state = Sources().state("0", seconds=1)
        field = FIELDS["speed"]
        original = project(state, field, source="rak_car", display=True)
        self.assertEqual(original["value"], 0)
        subscription = Subscription.__new__(Subscription)
        subscription.session = SimpleNamespace(authorization_write_pending=lambda: False)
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
                self.assertEqual(result["kind"], "idle")
                self.assertEqual((await subscription.next())["kind"], "idle")
        subscription.close()


class GatewayExtension(IsolatedAsyncioTestCase):
    def setUp(self):
        from unittest.mock import AsyncMock
        from custom_components.rak_ha import EXECUTION_RUNTIME
        from custom_components.rak_ha.sessions import SessionError
        from custom_components.rak_ha.source_commands import CommandInspection
        self.grants = {"vehicle.read", "command.autolaunch_extend", "command.trunk_open"}
        self.client = SimpleNamespace(provider="starline",
                                      additional_command_ready=Mock(return_value=True))
        self.coordinator = SimpleNamespace(client=self.client, catalog=[{"device_id": 42}])
        self.ledger = SimpleNamespace(ready=True, async_reserve_manual=AsyncMock(return_value="attempt"),
                                      async_finish=AsyncMock())
        self.hass = SimpleNamespace(data={"rak_car": {"entry": self.coordinator}, EXECUTION_RUNTIME: self.ledger},
                                    config_entries=Mock(), states=Mock(), services=Mock(async_call=AsyncMock()))
        self.hass.config_entries.async_get_entry.return_value = SimpleNamespace(
            data=Binding("device", "entry", "42", "rak_car").as_data())
        self.hass.states.get.return_value = SimpleNamespace(state="2026-01-01")
        self.hass.services.has_service.return_value = True

        def allowed(permission):
            if permission not in self.grants:
                raise SessionError("denied")
            return "gateway"

        self.session = SimpleNamespace(permits=lambda permission: permission in self.grants,
                                       authorized_entry=allowed, connection_id="session")
        self.inspection = CommandInspection(self.hass)
        resolver = patch("custom_components.rak_ha.source_commands.resolve_command",
                         side_effect=lambda hass, entry, action: "button." + action)
        resolver.start()
        self.addCleanup(resolver.stop)

    def test_old_car_extension_has_no_native_fallback(self):
        result = self.inspection.check(self.session, "autolaunch_extend")
        self.assertFalse(result["available"])
        self.assertTrue(self.inspection.check(self.session, "trunk_open")["available"])

    async def test_exact_extension_uses_single_adapter_never_native_button(self):
        from unittest.mock import AsyncMock
        from custom_components.rak_ha.commands import CommandDenied

        async def send(device, authorize):
            self.assertEqual(device, 42)
            # A cached preflight predicate may read false once provider lock is held.
            self.client.additional_command_ready.return_value = False
            self.assertIs(authorize(), True)
            return True

        self.client.send_gateway_extension = AsyncMock(side_effect=send)
        offer = self.inspection.prepare(self.session, "autolaunch_extend")["offer_id"]
        result = await self.inspection.execute(self.session, offer)
        self.assertEqual(result["status"], "sent")
        self.client.send_gateway_extension.assert_awaited_once()
        self.hass.services.async_call.assert_not_called()
        with self.assertRaises(CommandDenied):
            await self.inspection.execute(self.session, offer)

    async def test_waiting_adapter_revalidates_exact_grant_and_binding(self):
        from unittest.mock import AsyncMock
        from custom_components.rak_ha.commands import CommandDenied
        for change in ("grant", "device", "replacement", "unavailable"):
            with self.subTest(change=change):
                bound = self.client
                checked = []

                async def send(device, authorize):
                    await asyncio.sleep(0)
                    if change == "grant":
                        self.grants.remove("vehicle.read")
                    elif change == "device":
                        self.coordinator.catalog = [{"device_id": 43}]
                    elif change == "replacement":
                        self.coordinator.client = SimpleNamespace(**vars(bound))
                    else:
                        self.hass.states.get.return_value.state = "unavailable"
                    checked.append(authorize())
                    return False

                self.client.send_gateway_extension = AsyncMock(side_effect=send)
                offer = self.inspection.prepare(self.session, "autolaunch_extend")["offer_id"]
                result = await self.inspection.execute(self.session, offer)
                self.assertEqual(result["status"], "unknown")
                self.assertEqual(checked, [False])
                self.client.send_gateway_extension.assert_awaited_once()
                self.hass.services.async_call.assert_not_called()
                with self.assertRaises(CommandDenied):
                    await self.inspection.execute(self.session, offer)
                self.grants.add("vehicle.read")
                self.coordinator.catalog = [{"device_id": 42}]
                self.coordinator.client = bound
                self.hass.states.get.return_value.state = "2026-01-01"


class GatewayRefresh(IsolatedAsyncioTestCase):
    def setUp(self):
        from unittest.mock import AsyncMock
        from custom_components.rak_ha.refresh import VehicleRefresh
        self.AsyncMock = AsyncMock
        self.allowed = {"a": True, "b": True}
        self.bindings = {"a": Binding("device-a", "entry-a", "42", "rak_car").as_data(),
                         "b": Binding("device-b", "entry-b", "43", "rak_car").as_data()}
        self.coordinators = {
            "entry-a": SimpleNamespace(catalog=[{"device_id": 42}, {"device_id": 99}],
                                       vehicle_refresh_supported=Mock(return_value=True)),
            "entry-b": SimpleNamespace(catalog=[{"device_id": 43}],
                                       vehicle_refresh_supported=Mock(return_value=True)),
        }
        self.reads = []

        async def accepted(device, authorize):
            if authorize() is not True:
                return "unavailable"
            self.reads.append(device)
            return "accepted"

        for coordinator in self.coordinators.values():
            coordinator.async_request_vehicle_refresh = AsyncMock(side_effect=accepted)
        self.hass = SimpleNamespace(
            data={"rak_car": self.coordinators},
            config_entries=SimpleNamespace(async_get_entry=lambda key: SimpleNamespace(data=self.bindings[key])))
        valid = patch("custom_components.rak_ha.refresh.active_binding",
                      side_effect=lambda hass, key: self.allowed[key])
        valid.start()
        self.addCleanup(valid.stop)
        self.now = 10
        self.refresh = VehicleRefresh(self.hass, clock=lambda: self.now)

    def session(self, key, *, grants=None):
        from custom_components.rak_ha.sessions import SessionError
        grants = {"vehicle.read"} if grants is None else grants

        def authorized(permission):
            if permission not in grants:
                raise SessionError("denied")
            return key

        return SimpleNamespace(authorized_entry=authorized)

    async def test_old_source_and_other_scope_do_not_call_any_adapter(self):
        from custom_components.rak_ha.sessions import SessionError
        with self.assertRaises(SessionError):
            await self.refresh.request(self.session("a", grants={"vehicle.location", "command.start"}))
        self.assertFalse(self.refresh.available(self.session("a", grants={"vehicle.location"})))
        del self.coordinators["entry-a"].async_request_vehicle_refresh
        self.assertFalse(self.refresh.available(self.session("a")))
        self.assertEqual(await self.refresh.request(self.session("a")), "unavailable")
        self.coordinators["entry-b"].async_request_vehicle_refresh.assert_not_called()
        self.assertEqual(self.reads, [])

    async def test_cross_session_throttle_only_targets_its_own_vehicle(self):
        seen, release = asyncio.Event(), asyncio.Event()

        async def hold(device, authorize):
            seen.set()
            await release.wait()
            self.assertIs(authorize(), True)
            self.reads.append(device)
            return "accepted"

        adapter = self.coordinators["entry-a"].async_request_vehicle_refresh
        adapter.side_effect = hold
        first = asyncio.create_task(self.refresh.request(self.session("a")))
        try:
            await asyncio.wait_for(seen.wait(), 1)
            self.assertEqual(await self.refresh.request(self.session("a")), "deferred")
            self.assertEqual(await self.refresh.request(self.session("b")), "accepted")
        finally:
            release.set()
            self.assertEqual(await first, "accepted")
        self.assertEqual(await self.refresh.request(self.session("a")), "deferred")
        self.assertEqual(self.reads, [43, 42])
        adapter.assert_awaited_once()
        self.now += 60
        adapter.side_effect = None
        adapter.return_value = "reused"
        self.assertEqual(await self.refresh.request(self.session("a")), "reused")

    async def test_native_tecel_explicit_wake_reaches_source_at_every_distinct_request(self):
        coord = self.coordinators["entry-a"]
        coord.client = SimpleNamespace(tecel_autostart_phase_supported=True, vehicle_refresh_resets_idle=True)
        seen, release = asyncio.Event(), asyncio.Event()
        wake = {}

        async def hold(device, authorize):
            self.assertTrue(authorize())
            wake[device] = self.now + 30
            first_attempt = not self.reads
            self.reads.append(device)
            if first_attempt:
                seen.set()
                await release.wait()
            return "accepted" if first_attempt else "reused"

        coord.async_request_vehicle_refresh.side_effect = hold
        first = asyncio.create_task(self.refresh.request(self.session("a")))
        try:
            await asyncio.wait_for(seen.wait(), 1)
            self.assertEqual(wake[42], 40)
            self.now = 12
            # A second authorized phone's request, while first admission is awaiting.
            self.assertEqual(await self.refresh.request(self.session("a")), "reused")
            self.assertEqual(wake[42], 42)
        finally:
            release.set()
            self.assertEqual(await first, "accepted")
        self.now = 16
        self.assertEqual(await self.refresh.request(self.session("a")), "reused")
        self.assertEqual(wake[42], 46)
        self.now = 25
        self.assertTrue(self.refresh.available(self.session("a")))  # capabilities/state polling
        self.assertIs(self.refresh.resets_idle(self.session("a")), True)
        self.assertEqual(wake[42], 46)
        self.assertEqual(self.reads, [42, 42, 42])
        self.assertEqual(coord.async_request_vehicle_refresh.await_count, 3)
        self.coordinators["entry-b"].async_request_vehicle_refresh.assert_not_called()
        # A real source timeout/throttle is returned, not silently retried by Gateway.
        coord.async_request_vehicle_refresh.side_effect = None
        coord.async_request_vehicle_refresh.return_value = "deferred"
        self.assertEqual(await self.refresh.request(self.session("a")), "deferred")
        await asyncio.sleep(0)
        self.assertEqual(coord.async_request_vehicle_refresh.await_count, 4)
        self.assertEqual(wake[42], 46)

    async def test_native_tecel_capability_never_bypasses_read_authority_or_adapter_rotation(self):
        from custom_components.rak_ha.sessions import SessionError
        coord = self.coordinators["entry-a"]
        current = SimpleNamespace(tecel_autostart_phase_supported=True, vehicle_refresh_resets_idle=True)
        coord.client = current
        callbacks = []
        async def captured(device, authorize):
            callbacks.append(authorize)
            return "accepted"
        coord.async_request_vehicle_refresh.side_effect = captured
        grants = {"vehicle.read"}
        self.assertEqual(await self.refresh.request(self.session("a", grants=grants)), "accepted")
        check = callbacks[0]
        self.assertIs(self.refresh.resets_idle(self.session("a", grants=grants)), True)
        self.assertIs(check(), True)
        coord.client = SimpleNamespace(**vars(current))
        self.assertIs(check(), False)
        coord.client = current
        grants.clear()
        self.assertIs(self.refresh.resets_idle(self.session("a", grants=grants)), False)
        self.assertIs(check(), False)
        with self.assertRaises(SessionError):
            await self.refresh.request(self.session("a", grants=grants))
        self.assertEqual(len(callbacks), 1)
        self.coordinators["entry-b"].async_request_vehicle_refresh.assert_not_called()
        # A still-authorized phone may not start a new window on a stopped Gateway.
        self.refresh.running = lambda: False
        grants.add("vehicle.read")
        self.assertEqual(await self.refresh.request(self.session("a", grants=grants)), "unavailable")
        self.assertEqual(len(callbacks), 1)

    async def test_legacy_or_non_tecel_refresh_does_not_opt_in_to_window(self):
        # Both the native provider marker and the explicit new contract are required.
        adapters = (
            SimpleNamespace(tecel_autostart_phase_supported=True),
            SimpleNamespace(tecel_autostart_phase_supported=True, vehicle_refresh_resets_idle=1),
            SimpleNamespace(provider="starline", vehicle_refresh_resets_idle=True),
            SimpleNamespace(provider="pandora", tecel_autostart_phase_supported=True, vehicle_refresh_resets_idle=True),
        )
        coord = self.coordinators["entry-a"]
        for client in adapters:
            with self.subTest(client=client):
                coord.client = client
                self.assertIs(self.refresh.resets_idle(self.session("a")), False)
                self.assertEqual(await self.refresh.request(self.session("a")), "accepted")
                self.now += 1
                self.assertEqual(await self.refresh.request(self.session("a")), "deferred")
                self.now += 20
        self.assertEqual(coord.async_request_vehicle_refresh.await_count, len(adapters))

    async def test_accepted_task_cannot_read_after_local_authority_changes(self):
        coordinator = self.coordinators["entry-a"]
        for reason in ("revoke", "rebind", "replace"):
            with self.subTest(reason=reason):
                grants = {"vehicle.read"}
                callbacks = []

                async def schedule(device, authorize):
                    self.assertEqual(device, 42)
                    callbacks.append(authorize)
                    return "accepted"

                coordinator.async_request_vehicle_refresh.side_effect = schedule
                self.assertEqual(await self.refresh.request(self.session("a", grants=grants)), "accepted")
                authorize, = callbacks
                self.assertIs(authorize(), True)
                if reason == "revoke":
                    grants.clear()
                elif reason == "rebind":
                    self.bindings["a"] = Binding("device-b", "entry-b", "43", "rak_car").as_data()
                else:
                    self.coordinators["entry-a"] = SimpleNamespace(**vars(coordinator))
                self.assertIs(authorize(), False)
                self.bindings["a"] = Binding("device-a", "entry-a", "42", "rak_car").as_data()
                self.coordinators["entry-a"] = coordinator
                self.now += 60

    async def test_ambiguous_source_and_raw_provider_failures_are_not_exported(self):
        coordinator = self.coordinators["entry-a"]
        coordinator.catalog.append({"device_id": "42"})
        self.assertEqual(await self.refresh.request(self.session("a")), "unavailable")
        coordinator.async_request_vehicle_refresh.assert_not_called()
        coordinator.catalog.pop()
        coordinator.async_request_vehicle_refresh.side_effect = RuntimeError("opaque provider response")
        self.assertEqual(await self.refresh.request(self.session("a")), "unavailable")
        self.now += 60
        coordinator.async_request_vehicle_refresh.side_effect = None
        coordinator.async_request_vehicle_refresh.return_value = "private_provider_html"
        self.assertEqual(await self.refresh.request(self.session("a")), "unavailable")

if __name__ == "__main__":
    main()
