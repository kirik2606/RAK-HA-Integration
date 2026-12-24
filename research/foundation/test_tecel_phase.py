"""Gateway Tecel phase: exact registry evidence and legacy command compatibility."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, main
from unittest.mock import AsyncMock, Mock, patch

from custom_components.rak_ha import EXECUTION_RUNTIME
from custom_components.rak_ha.commands import CommandDenied
from custom_components.rak_ha.sessions import SessionError
from custom_components.rak_ha.source_commands import CommandInspection
from custom_components.rak_ha.telemetry import Telemetry
from custom_components.rak_ha.vehicles import Binding


class TecelPhaseGateway(IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = datetime.now(timezone.utc)
        self.binding = Binding("device", "entry", "42", "rak_car").as_data()
        self.client = SimpleNamespace(provider="prizrak", command_session_independent=True,
                                      manual_command_available=Mock(return_value=True),
                                      send_manual_command=AsyncMock(return_value=True))
        self.coordinator = SimpleNamespace(client=self.client, catalog=[{"device_id": 42}])
        self.ledger = SimpleNamespace(ready=True, async_reserve_manual=AsyncMock(return_value="attempt"),
                                      async_finish=AsyncMock())
        self.hass = SimpleNamespace(data={"rak_car": {"entry": self.coordinator}, EXECUTION_RUNTIME: self.ledger},
                                    config_entries=Mock(), states=Mock(), services=Mock(async_call=AsyncMock()))
        self.hass.config_entries.async_get_entry.return_value = SimpleNamespace(data=self.binding)
        self.hass.services.has_service.return_value = True
        self.entries = {}
        self.states = {}
        self._entry("binary_sensor.mode", "remote_start")
        self._entry("sensor.phase", "remote_start_phase")
        self._entry("sensor.minutes", "remote_start_remaining_minutes")
        self._entry("button.start", "autolaunch_on")
        self._entry("button.stop", "autolaunch_off")
        self.states["button.start"] = SimpleNamespace(state="2026-01-01")
        self.states["button.stop"] = SimpleNamespace(state="2026-01-01")
        self.states["sensor.minutes"] = self._state("19", unit_of_measurement="min")
        self.hass.states.get.side_effect = self.states.get
        registry = SimpleNamespace(async_get=self.entries.get,
                                   async_get_entity_id=self._get_entity_id)
        for target, result in (
            ("custom_components.rak_ha.telemetry.active_binding", True),
            ("custom_components.rak_ha.source_commands.active_binding", True),
            ("custom_components.rak_ha.telemetry.er.async_get", registry),
        ):
            replacement = patch(target, return_value=result)
            replacement.start()
            self.addCleanup(replacement.stop)
        self.grants = {"vehicle.read", "command.start", "command.stop"}
        self.session = SimpleNamespace(authorized_entry=self._authorized_entry,
                                       permits=self.grants.__contains__, connection_id="session")
        self.telemetry = Telemetry(self.hass)
        self.inspection = CommandInspection(self.hass)

    def _authorized_entry(self, permission):
        if permission not in self.grants:
            raise SessionError("denied")
        return "gateway"

    def _entry(self, entity_id, suffix):
        self.entries[entity_id] = SimpleNamespace(
            disabled_by=None, platform="rak_car", domain=entity_id.split(".")[0],
            unique_id=f"rak_car_42_{suffix}", device_id="device", config_entry_id="entry")

    def _get_entity_id(self, domain, platform, unique_id):
        return next((entity_id for entity_id, entry in self.entries.items()
                     if (entry.domain, entry.platform, entry.unique_id) == (domain, platform, unique_id)), None)

    def _state(self, raw, *, age=1, **overrides):
        return SimpleNamespace(state=raw, last_updated=self.now, attributes={
            "field_observed_at": (self.now - timedelta(seconds=age)).isoformat(),
            "quality": "unverified", "last_known": False, **overrides})

    def _phase(self, phase, mode, *, age=1):
        self.states["sensor.phase"] = self._state(phase, age=age)
        self.states["binary_sensor.mode"] = self._state(mode, age=age)

    def _fields(self):
        return self.telemetry.snapshot("gateway", display=True)["fields"]

    def test_quiet_native_phase_keeps_only_exact_ticking_timer_without_restoring_stop(self):
        self._phase("on", "on", age=180)
        timer = self.states["sensor.minutes"]
        observed = datetime.fromisoformat(timer.attributes["field_observed_at"])
        self.assertIsNone(self._fields()["remote_start_remaining_minutes"]["value"])
        self.client.active_timer_sample = lambda vehicle: (19, observed) if vehicle == 42 else None
        self.client.active_timer_reference = lambda vehicle: (observed-timedelta(seconds=70),1) if vehicle == 42 else None
        fields = self._fields()
        self.assertTrue(fields["remote_start_remaining_minutes"]["tecel_active_timer"])
        self.assertEqual(fields["remote_start_remaining_minutes"]["value"], 19)
        self.assertIsNone(fields["remote_start_phase"]["value"])
        self.assertIsNone(fields["remote_start_session"]["value"])
        self.client.active_timer_sample = lambda _: (19, observed-timedelta(seconds=1))
        self.assertIsNone(self._fields()["remote_start_remaining_minutes"]["value"])
        self.client.active_timer_sample = lambda _: (19, observed)
        self._phase("off", "off", age=300)
        self.assertIsNone(self._fields()["remote_start_remaining_minutes"]["value"])
        self._phase("on", "on", age=180)
        self.coordinator.catalog += [{"device_id": "42"}]
        self.assertNotIn("tecel_active_timer",self._fields().get("remote_start_remaining_minutes",{}))

    def test_source_age_can_expire_before_ha_receipt_and_does_not_change_phase(self):
        self._phase("on","on")
        self.states["sensor.minutes"] = self._state("2",unit_of_measurement="min")
        observed = datetime.fromisoformat(self.states["sensor.minutes"].attributes["field_observed_at"])
        self.client.active_timer_sample = lambda vehicle: (2,observed)
        self.client.active_timer_reference = lambda vehicle: (observed-timedelta(seconds=70),1)
        fields=self._fields()
        row=fields["remote_start_remaining_minutes"]
        self.assertEqual(row["tecel_timer_reference_at"], (observed-timedelta(seconds=70)).isoformat())
        self.assertEqual(row["ha_observed_at"],observed.isoformat())
        self.assertIsNone(row["vehicle_measured_at"])
        self.client.active_timer_reference = lambda vehicle: (observed-timedelta(seconds=121),1)
        fields=self._fields()
        self.assertIsNone(fields["remote_start_remaining_minutes"]["value"])
        self.assertEqual(fields["remote_start_phase"]["value"],"on")

    def test_exact_native_phase_and_same_sample_mode(self):
        for phase, raw, expected in (("off", "off", False), ("starting", "unknown", None), ("on", "on", True)):
            with self.subTest(phase=phase):
                self._phase(phase, raw)
                fields = self._fields()
                self.assertEqual(fields["remote_start_phase"]["value"], phase)
                self.assertIs(fields["remote_start_session"]["value"], expected)
                self.assertEqual(fields["remote_start_phase"]["ha_observed_at"],
                                 fields["remote_start_session"]["ha_observed_at"])
                self.assertNotIn("remote_start", fields)
                self.assertEqual(fields["remote_start_remaining_minutes"]["value"],
                                 19 if phase == "on" else None)
        self.assertNotIn("remote_start_phase", self.telemetry.snapshot("gateway")["fields"])
        self.assertNotIn("remote_start_phase", self.telemetry.snapshot("gateway", location=True)["fields"])

    def test_conflict_and_expiry_do_not_leave_old_client_with_active_state(self):
        for phase, raw, age in (("starting", "on", 1), ("off", "on", 1), ("bogus", "on", 1),
                                ("on", "on", 121), ("on", "on", -1)):
            with self.subTest(phase=phase, raw=raw, age=age):
                self._phase(phase, raw, age=age)
                fields = self._fields()
                self.assertIsNone(fields["remote_start_phase"]["value"])
                self.assertIsNone(fields["remote_start_session"]["value"])
                self.assertIsNone(fields["remote_start_remaining_minutes"]["value"])
        self._phase("on", "on")
        self.states["binary_sensor.mode"] = self._state("on", age=2)
        self.assertIsNone(self._fields()["remote_start_phase"]["value"])
        self._phase("starting", "unknown")
        self.states["binary_sensor.mode"].attributes.update(last_known=True, quality="stale")
        self.assertIsNone(self._fields()["remote_start_phase"]["value"])

    def test_other_sources_and_foreign_registry_never_gain_phase(self):
        self._phase("on", "on")
        for provider in ("starline", "pandora", "fixture"):
            with self.subTest(provider=provider):
                self.client.provider = provider
                fields = self._fields()
                self.assertNotIn("remote_start_phase", fields)
                self.assertIs(fields["remote_start_session"]["value"], True)
                self.assertEqual("remote_start" in fields, provider == "starline")
        self.client.provider = "prizrak"
        self.entries["sensor.phase"].device_id = "foreign"
        self.assertNotIn("remote_start_phase", self._fields())
        self.entries["sensor.phase"].device_id = "device"
        self.coordinator.catalog += [{"device_id": "42"}]
        self.assertNotIn("remote_start_phase", self._fields())
        self.coordinator.catalog = [{"device_id": 42}]
        self.binding["source_domain"] = "prizrak"
        self.assertNotIn("remote_start_phase", self._fields())

    def test_zont_independent_future_deadline_and_native_stop_after_quiet_phase(self):
        self.client.provider="zont"
        self._entry("sensor.until","remote_start_until")
        deadline=(self.now+timedelta(minutes=4)).isoformat()
        self.states["sensor.until"]=self._state(deadline)
        self._phase("on","on",age=121)
        self.client.command_available=lambda device,command: device==42 and command=="AutolaunchOff"
        fields=self._fields()
        self.assertEqual(fields["remote_start_until"]["value"], deadline)
        self.assertIsNone(fields["remote_start_phase"]["value"])
        self.assertTrue(self.inspection.check(self.session,"stop")["available"])
        self.assertFalse(self.inspection.check(self.session,"start")["available"])
        self.client.command_available=lambda *args:False
        self.assertFalse(self.inspection.check(self.session,"stop")["available"])
        # Independent display information never authorizes a command.
        self.assertEqual(self._fields()["remote_start_until"]["value"],deadline)
        self._phase("on","on")
        self.client.supports_command = lambda *args: False
        self.assertFalse(self.inspection.check(self.session,"stop")["available"])
        # A momentary native I/O lock is not a permanent capability denial.
        self.client.supports_command = lambda *args: True
        self.assertTrue(self.inspection.check(self.session,"stop")["available"])
        self._phase("off","off")
        self.assertIsNone(self._fields()["remote_start_until"]["value"])
        self.assertFalse(self.inspection.check(self.session,"stop")["available"])

    async def test_starline_long_ack_is_not_cancelled_at_ten_seconds(self):
        import asyncio
        # Scale the clock, not the result: the existing 10s timeout cuts this
        # reply off, a budget that covers StarLine's 15s loop accepts it once.
        from unittest.mock import patch
        native_timeout=asyncio.timeout
        budgets=[]
        def scaled(seconds):
            budgets.append(seconds)
            return native_timeout(seconds/100)
        self.client.provider="starline"
        async def delayed(*_,**kwargs):
            await asyncio.sleep(0.13)
        self.hass.services.async_call.side_effect=delayed
        offer=self.inspection.prepare(self.session,"stop")["offer_id"]
        with patch("custom_components.rak_ha.commands.asyncio.timeout",side_effect=scaled):
            result=await self.inspection.execute(self.session,offer)
        self.assertEqual(result["status"],"sent")
        self.assertTrue(15 < max(budgets) < 30)
        self.hass.services.async_call.assert_awaited_once()

    def test_exact_zont_phase_and_readiness_restrict_existing_button(self):
        self.client.provider = "zont"
        self._entry("sensor.readiness", "remote_start_readiness")
        self._entry("sensor.reason", "remote_start_reason")
        self._entry("sensor.until", "remote_start_until")
        deadline = (self.now + timedelta(minutes=10)).isoformat()
        self.states["sensor.until"] = self._state(deadline)
        self._phase("starting", "unknown")
        fields = self._fields()
        self.assertIn("remote_start_phase", fields)
        self.assertEqual(fields["remote_start_phase"]["value"], "starting")
        self.assertIsNone(fields["remote_start_until"]["value"])
        self.assertIsNone(fields["remote_start_remaining_minutes"]["value"])
        self.assertFalse(self.inspection.check(self.session, "start")["available"])
        self.assertFalse(self.inspection.check(self.session, "stop")["available"])
        self._phase("on", "on")
        self.assertEqual(self._fields()["remote_start_until"]["value"], deadline)
        self.assertTrue(self.inspection.check(self.session, "stop")["available"])
        self.assertFalse(self.inspection.check(self.session, "start")["available"])
        self._phase("off", "off")
        self.states["sensor.readiness"] = self._state("blocked")
        self.states["sensor.reason"] = self._state("engine_start_not_configured")
        self.assertEqual(self._fields()["remote_start_readiness"]["value"], "blocked")
        self.assertFalse(self.inspection.check(self.session, "start")["available"])
        self.states["sensor.readiness"] = self._state("blocked", age=121)
        self.assertTrue(self.inspection.check(self.session, "start")["available"])

    async def test_zont_start_available_without_positive_stop_evidence(self):
        """Use the exact available native button, not missing/stale telemetry as a veto."""
        self.client.provider = "zont"
        for case in ("missing", "unknown", "quiet_off", "split_off"):
            with self.subTest(case=case):
                self.states.pop("sensor.phase", None)
                self.states.pop("binary_sensor.mode", None)
                if case == "unknown":
                    self._phase("unknown", "unknown")
                elif case == "quiet_off":
                    self._phase("off", "off", age=600)
                    for key in ("sensor.phase", "binary_sensor.mode"):
                        self.states[key].attributes.update(quality="stale", last_known=True)
                elif case == "split_off":
                    self.states["binary_sensor.mode"] = self._state("off")
                self.assertTrue(self.inspection.check(self.session, "start")["available"])
                self.assertFalse(self.inspection.check(self.session, "stop")["available"])
        offer = self.inspection.prepare(self.session, "start")["offer_id"]
        self._phase("on", "on")
        with self.assertRaises(CommandDenied):
            await self.inspection.execute(self.session, offer)
        self.hass.services.async_call.assert_not_called()
        self._phase("off", "off")
        offer = self.inspection.prepare(self.session, "start")["offer_id"]
        self.assertEqual((await self.inspection.execute(self.session, offer))["status"], "sent")
        with self.assertRaises(CommandDenied):
            await self.inspection.execute(self.session, offer)
        self.hass.services.async_call.assert_awaited_once_with(
            "button", "press", {"entity_id": "button.start"}, blocking=True)
        self.client.send_manual_command.assert_not_awaited()

    def test_external_start_available_does_not_replace_authority(self):
        for provider in ("starline", "pandora", "zont"):
            with self.subTest(provider=provider):
                self.client.provider = provider
                self.states.pop("sensor.phase", None)
                self.states.pop("binary_sensor.mode", None)
                self.assertTrue(self.inspection.check(self.session, "start")["available"])
                self.states["button.start"].state = "unavailable"
                self.assertFalse(self.inspection.check(self.session, "start")["available"])
                self.states["button.start"].state = "2026-01-01"
                self.grants.remove("command.start")
                with self.assertRaises(SessionError):
                    self.inspection.check(self.session, "start")
                self.grants.add("command.start")
                self.entries["button.start"].device_id = "foreign"
                self.assertFalse(self.inspection.check(self.session, "start")["available"])
                self.entries["button.start"].device_id = "device"

    def test_zont_known_veto_survives_quiet_telemetry_until_explicit_correction(self):
        self.client.provider = "zont"
        self._entry("binary_sensor.engine", "engine_running")
        self._phase("on", "on", age=600)
        for key in ("sensor.phase", "binary_sensor.mode"):
            self.states[key].attributes.update(quality="stale", last_known=True)
        self.assertFalse(self.inspection.check(self.session, "start")["available"])
        self.states["binary_sensor.mode"] = self._state("off")
        self.assertTrue(self.inspection.check(self.session, "start")["available"])
        self.states["binary_sensor.engine"] = self._state("on", age=600, quality="stale", last_known=True)
        self.assertFalse(self.inspection.check(self.session, "start")["available"])
        self.states["binary_sensor.engine"] = self._state("off")
        self.assertTrue(self.inspection.check(self.session, "start")["available"])
        # Explicit provider denial remains a veto after the receipt ages.
        self._entry("sensor.readiness", "remote_start_readiness")
        self._entry("sensor.reason", "remote_start_reason")
        self.states["sensor.readiness"] = self._state("blocked", age=600, quality="stale", last_known=True)
        self.states["sensor.reason"] = self._state("provider_disabled", age=600, quality="stale", last_known=True)
        self.assertFalse(self.inspection.check(self.session, "start")["available"])
        self.states.pop("sensor.readiness")
        self.states.pop("sensor.reason")
        self.assertTrue(self.inspection.check(self.session, "start")["available"])
        self.coordinator.catalog += [{"device_id": "42"}]
        self.assertFalse(self.inspection.check(self.session, "start")["available"])

    async def test_old_client_cannot_reuse_start_offer_during_transition(self):
        self._phase("off", "off")
        self.assertTrue(self.inspection.check(self.session, "start")["available"])
        offer = self.inspection.prepare(self.session, "start")["offer_id"]
        # The published older Android wire has no phase-specific command.
        self._phase("starting", "unknown")
        self.assertFalse(self.inspection.check(self.session, "start")["available"])
        with self.assertRaises(CommandDenied):
            await self.inspection.execute(self.session, offer)
        with self.assertRaises(CommandDenied):
            self.inspection.prepare(self.session, "start")
        self.client.send_manual_command.assert_not_awaited()
        self.hass.services.async_call.assert_not_called()

    async def test_no_button_fallback_when_exact_adapter_or_stop_evidence_denies(self):
        self._phase("on", "on")
        self.assertFalse(self.inspection.check(self.session, "start")["available"])
        self.client.manual_command_available.return_value = False
        self.assertFalse(self.inspection.check(self.session, "stop")["available"])
        self.client.manual_command_available.return_value = True
        offer = self.inspection.prepare(self.session, "stop")["offer_id"]
        result = await self.inspection.execute(self.session, offer)
        self.assertEqual(result["status"], "sent")
        self.client.send_manual_command.assert_awaited_once_with(42, "AutolaunchOff")
        self.hass.services.async_call.assert_not_called()
        self._phase("on", "on", age=121)
        self.assertFalse(self.inspection.check(self.session, "stop")["available"])
        self.assertFalse(self.inspection.check(self.session, "start")["available"])

    def test_new_adapter_is_authoritative_even_before_registry_and_no_button_fallback(self):
        self.client.tecel_autostart_phase_supported = True
        del self.client.provider  # Native Car's Tecel path has no generic provider identifier.
        del self.entries["sensor.phase"]
        self.assertTrue(self.inspection.check(self.session, "start")["available"])
        self.assertFalse(self.inspection.check(self.session, "stop")["available"])
        self.client.manual_command_available.return_value = False
        self.assertFalse(self.inspection.check(self.session, "start")["available"])
        self.client.manual_command_available.return_value = True
        self.coordinator.catalog += [{"device_id": "42"}]
        self.assertFalse(self.inspection.check(self.session, "start")["available"])

    def test_only_stale_known_off_or_absent_mode_may_preserve_adapter_start(self):
        self._phase("off", "off", age=121)
        self.assertIsNone(self._fields()["remote_start_phase"]["value"])
        self.assertTrue(self.inspection.check(self.session, "start")["available"])
        self._phase("off", "on", age=121)
        self.assertFalse(self.inspection.check(self.session, "start")["available"])
        self._phase("off", "off", age=-1)
        self.assertFalse(self.inspection.check(self.session, "start")["available"])
        self._phase("unknown", "unknown")
        self.assertFalse(self.inspection.check(self.session, "start")["available"])
        self._phase("unavailable", "unknown")
        self.assertFalse(self.inspection.check(self.session, "start")["available"])
        del self.entries["sensor.phase"]
        self.assertTrue(self.inspection.check(self.session, "start")["available"])

    def test_native_cached_prepare_is_only_additive_fixed_wire(self):
        from custom_components.rak_ha.protocol import decode_request, ProtocolError
        import json
        def read(op="command.prepare", **change):
            return decode_request(json.dumps(dict(id=1, op=op, action="start", **change)).encode())
        self.assertEqual(read()["action"], "start")
        self.assertEqual(read(authorization_basis="native_cached_autostart_v1")["authorization_basis"],
                         "native_cached_autostart_v1")
        for op, value in (("command.prepare", True), ("command.prepare", "anything"),
                          ("command.check", "native_cached_autostart_v1"), ("vehicle.state", "native_cached_autostart_v1")):
            with self.subTest(op=op, value=value), self.assertRaises(ProtocolError):
                read(op, authorization_basis=value)

    def test_native_cached_offer_requires_exact_scoped_adapter_and_no_torn_phase(self):
        self.client.tecel_autostart_phase_supported = True
        self._phase("off", "off")
        self.assertEqual(self.inspection.native_cached_autostart_actions(self.session), ["start"])
        offer = self.inspection.prepare(self.session, "start", native_cached=True)
        self.assertEqual(offer["authorization_basis"], "native_cached_autostart_v1")
        self.assertNotIn("authorization_basis", self.inspection.prepare(self.session, "start"))
        for changes in ("torn", "provider", "foreign", "permission", "adapter"):
            self._phase("off", "off")
            self.client.provider, self.client.tecel_autostart_phase_supported = "prizrak", True
            self.coordinator.catalog = [{"device_id": 42}]
            self.grants.add("vehicle.read")
            if changes == "torn":
                self.states["binary_sensor.mode"] = self._state("off", age=2)
            elif changes == "provider":
                self.client.provider = "zont"
            elif changes == "foreign":
                self.coordinator.catalog += [{"device_id": "42"}]
            elif changes == "permission":
                self.grants.remove("vehicle.read")
            else:
                self.client.tecel_autostart_phase_supported = False
            with self.subTest(changes=changes):
                self.assertEqual(self.inspection.native_cached_autostart_actions(self.session), [])
                with self.assertRaises((CommandDenied, SessionError)):
                    self.inspection.prepare(self.session, "start", native_cached=True)
        self.client.send_manual_command.assert_not_awaited()
        self.hass.services.async_call.assert_not_called()

    async def test_native_cached_offer_rechecks_after_ledger_reservation_and_never_redispatches(self):
        self.client.tecel_autostart_phase_supported = True
        self._phase("on", "on")
        self.assertEqual(self.inspection.native_cached_autostart_actions(self.session), ["stop"])
        offer = self.inspection.prepare(self.session, "stop", native_cached=True)["offer_id"]
        old_reserve = self.ledger.async_reserve_manual
        async def revoke_during_reservation(*args):
            self.grants.remove("vehicle.read")
            return "blocking-test-attempt"
        self.ledger.async_reserve_manual = AsyncMock(side_effect=revoke_during_reservation)
        result = await self.inspection.execute(self.session, offer)
        self.assertEqual(result["status"], "blocked")
        self.ledger.async_finish.assert_awaited_once()
        with self.assertRaises(CommandDenied):
            await self.inspection.execute(self.session, offer)
        self.client.send_manual_command.assert_not_awaited()
        self.grants.add("vehicle.read")
        self.ledger.async_reserve_manual = old_reserve
        offer = self.inspection.prepare(self.session, "stop", native_cached=True)["offer_id"]
        # Exact native offer admits one synthetic adapter call. No physical target exists.
        result = await self.inspection.execute(self.session, offer)
        self.assertEqual(result["status"], "sent")
        self.client.send_manual_command.assert_awaited_once_with(42, "AutolaunchOff")
        with self.assertRaises(CommandDenied):
            await self.inspection.execute(self.session, offer)
        self.client.send_manual_command.assert_awaited_once()
        self.hass.services.async_call.assert_not_called()

    def _manual_lane(self):
        import json
        from custom_components.rak_ha.protocol import Protocol
        self.client.tecel_autostart_phase_supported = True
        self.client.manual_command_available.return_value = False
        token = "b49fb0c7-21e0-4370-94c5-398496f943ab"
        self.client.manual_tecel_start_generation = Mock(return_value=token)
        async def submit(device, generation, gateway_authorized):
            return gateway_authorized() is True
        self.client.send_manual_tecel_start = AsyncMock(side_effect=submit)
        self.states["button.start"] = self._state("unavailable")
        self.session.capabilities = lambda: {"permissions": sorted(self.grants)}
        protocol = Protocol(None, None, lambda _: True, command_inspection=self.inspection)
        protocol.session = self.session
        async def request(op, **args):
            return await protocol.dispatch(json.dumps(dict(id=protocol.last_id + 1, op=op, **args)).encode())
        return request, {"action": "start", "authorization_basis": "native_manual_tecel_start_v1",
                         "proof_generation": token}

    async def test_manual_tecel_prepared_start_ignores_missing_or_torn_telemetry_not_permissions(self):
        request, args = self._manual_lane()
        for phase, mode in (("unknown", "unknown"), ("off", "unknown"), ("invalid", "off")):
            with self.subTest(phase=phase):
                self._phase(phase, mode, age=900)
                caps = (await request("capabilities"))["result"]
                self.assertEqual(caps.get("native_manual_tecel_start"), {
                    "basis": args["authorization_basis"], "action": "start",
                    "proof_generation": args["proof_generation"]})
                self.assertNotIn("start", caps["manual_command_actions"])
                self.assertNotIn("native_retained_start", caps)
                self.assertFalse((await request("command.prepare", action="start"))["ok"])
                with patch("custom_components.rak_ha.source_commands.phase_command",
                           side_effect=AssertionError("manual Start requested phase")):
                    offered = (await request("command.prepare", **args))["result"]
                    self.assertEqual({k:offered[k] for k in args}, args)
                    self.assertEqual((await request("command.execute", offer_id=offered["offer_id"],
                                                    confirm=True))["result"]["status"], "sent")
                    self.assertFalse((await request("command.execute", offer_id=offered["offer_id"],
                                                    confirm=True))["ok"])
        self.assertEqual(self.client.send_manual_tecel_start.await_count, 3)
        self.client.send_manual_command.assert_not_awaited()
        self.hass.services.async_call.assert_not_called()

    async def test_manual_tecel_negotiated_generation_cannot_transfer_or_downgrade(self):
        from custom_components.rak_ha.protocol import ProtocolError
        request, args = self._manual_lane()
        self.assertFalse((await request("command.prepare", **args))["ok"])
        self.assertIn("native_manual_tecel_start", (await request("capabilities"))["result"])
        for change in ({"action":"stop"}, {"proof_generation":"n/a"}, {"device_id":"foreign"},
                       {"authorization_basis":"typo"}):
            with self.subTest(change=change), self.assertRaises(ProtocolError):
                await request("command.prepare", **(args | change))
        for change in ("revoked", "replaced", "foreign", "disabled", "permissions", "ambiguous",
                       "starline", "pandora", "zont", "oldcar", "reauth"):
            current = self.coordinator.client
            self.assertIn("native_manual_tecel_start", (await request("capabilities"))["result"])
            if change == "revoked":
                self.client.manual_tecel_start_generation.return_value = None
            elif change == "replaced":
                self.coordinator.client = SimpleNamespace(**vars(current))
            elif change == "foreign":
                self.entries["button.start"].device_id = "other"
            elif change == "disabled":
                self.entries["button.start"].disabled_by = "user"
            elif change == "permissions":
                self.grants.remove("vehicle.read")
            elif change == "ambiguous":
                self.coordinator.catalog += [{"device_id":"42"}]
            elif change == "oldcar":
                self.client.send_manual_tecel_start = None
            elif change == "reauth":
                self.inspection.reset()
            else:
                self.client.provider = change
            with self.subTest(change=change):
                self.assertFalse((await request("command.prepare", **args))["ok"])
                if change not in ("replaced","reauth"):
                    self.assertNotIn("native_manual_tecel_start", (await request("capabilities"))["result"])
            self.coordinator.client = current
            self.client.manual_tecel_start_generation.return_value = args["proof_generation"]
            self.coordinator.catalog = [{"device_id":42}]
            self.entries["button.start"].device_id = "device"
            self.entries["button.start"].disabled_by = None
            self.grants.add("vehicle.read")
            self.client.provider = "prizrak"
            if change == "oldcar":
                self.client.send_manual_tecel_start = AsyncMock(return_value=True)
        self.client.send_manual_command.assert_not_awaited()
        self.hass.services.async_call.assert_not_called()

    async def test_manual_tecel_rechecks_ledger_and_locked_dispatch(self):
        request, args = self._manual_lane()
        async def revoke(*args):
            self.grants.remove("command.start")
            return "attempt"
        for where in ("ledger", "under_lock"):
            self.grants.add("command.start")
            self.assertIn("native_manual_tecel_start", (await request("capabilities"))["result"])
            offer = (await request("command.prepare", **args))["result"]
            fired = []
            async def submit(device, generation, allowed):
                self.grants.remove("command.start")
                if allowed():
                    fired.append(device)
                return False
            self.client.send_manual_tecel_start.side_effect = submit
            self.ledger.async_reserve_manual.side_effect = revoke if where == "ledger" else None
            result = await request("command.execute", offer_id=offer["offer_id"], confirm=True)
            self.assertNotEqual(result.get("result", {}).get("status"), "sent")
            self.assertEqual(fired, [])
            self.assertFalse((await request("command.execute", offer_id=offer["offer_id"], confirm=True))["ok"])
        self.client.send_manual_tecel_start.assert_awaited_once()
        self.client.send_manual_command.assert_not_awaited()
        self.hass.services.async_call.assert_not_called()


if __name__ == "__main__":
    main()

