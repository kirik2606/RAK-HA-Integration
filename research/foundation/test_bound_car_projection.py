"""Read-only interoperability with exact RAK Car source and HA entity classes."""
from datetime import datetime, timezone, timedelta
from os import environ
from time import time
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, main
from unittest.mock import patch

from homeassistant.core import HomeAssistant
from custom_components.rak_car.binary_sensor import RakCarBinarySensor
from custom_components.rak_car.sensor import RakCarSensor
from custom_components.rak_car.client import RakCarClient
from custom_components.rak_car.const import BINARY_SENSOR_TYPES, SENSOR_TYPES
from custom_components.rak_car.coordinator import RakCarDataUpdateCoordinator
from custom_components.rak_car.entity_discovery import provider_supports_field
from custom_components.rak_car.provider_clients import PandoraClient, StarlineClient, ZontClient
from custom_components.rak_car.provider_model import (
    pandora_state, starline_status, starline_timer_sample, zont_state,
)
from custom_components.rak_ha.events import Subscription
from custom_components.rak_ha.telemetry import Telemetry
from custom_components.rak_ha.vehicles import Binding


class SourceProjection(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.hass = HomeAssistant("/tmp")
        self.registry = {}
        self.cfg = SimpleNamespace(data=None)
        self.hass.config_entries = SimpleNamespace(async_get_entry=lambda _: self.cfg,
                                                   async_entries=lambda *_: ())
        self.coordinator = None
        self.telemetry = Telemetry(self.hass)
        registry = SimpleNamespace(
            async_get=self.registry.get,
            async_get_entity_id=lambda domain, platform, unique_id:
                next((key for key, row in self.registry.items()
                      if (row.domain, row.platform, row.unique_id) == (domain, platform, unique_id)), None))
        for target, result in (
            ("custom_components.rak_ha.telemetry.active_binding", True),
            ("custom_components.rak_ha.telemetry.er.async_get", registry),
            ("custom_components.rak_car.provider_clients.async_get_clientsession", None),
        ):
            replacement = patch(target, return_value=result)
            replacement.start()
            self.addCleanup(replacement.stop)

    def bind(self, client, key, *, minutes=False):
        self.registry.clear()
        self.cfg.data = Binding("device", "source", str(key), "rak_car").as_data()
        self.coordinator = RakCarDataUpdateCoordinator(self.hass, client)
        if minutes:
            self.coordinator._tecel_minutes_vehicles = frozenset({str(key)})
        self.coordinator.handle_catalog([{"device_id": key}])
        self.hass.data["rak_car"] = {"source": self.coordinator}

    def state(self, key):
        # Real Car entity value+availability+observation attrs. Only registry
        # identity is disposable; HA's state machine timestamps the rows.
        for domain, cls, fields in (
            ("sensor", RakCarSensor, SENSOR_TYPES), ("binary_sensor", RakCarBinarySensor, BINARY_SENSOR_TYPES),
        ):
            for field, info in fields.items():
                if field not in {"latitude", "longitude", "connection", "ignition", "engine_running", "guard", "remote_start", "remote_start_phase",
                                 "program_neutral", "remote_start_readiness", "remote_start_reason",
                                 "remote_start_until", "remote_start_remaining_seconds",
                                 "remote_start_remaining_minutes"}:
                    continue
                path = info[-2] if domain == "sensor" else info[-1]
                if not provider_supports_field(self.coordinator, key, path):
                    continue
                entity = cls(self.coordinator, key, "Test vehicle", "Synthetic", field, *info)
                if domain == "sensor":
                    value = entity.native_value
                    if isinstance(value, datetime):
                        value = value.isoformat()
                else:
                    value = {True: "on", False: "off", None: "unknown"}[entity.is_on]
                attrs = entity.extra_state_attributes
                if domain == "sensor" and entity.native_unit_of_measurement is not None:
                    attrs["unit_of_measurement"] = entity.native_unit_of_measurement
                self.hass.states.async_set(entity.entity_id,
                    ("unavailable" if not entity.available else "unknown" if value is None else str(value)), attrs)
                self.registry[entity.entity_id] = SimpleNamespace(
                    domain=domain, platform="rak_car", unique_id=entity.unique_id, disabled_by=None,
                    device_id="device", config_entry_id="source")
        return self.telemetry.snapshot("gateway", display=True)["fields"]

    def external(self, cls, provider, source="17"):
        client = cls(self.hass, {"provider": provider, "_account": "42"},
                     lambda key, data: self.coordinator.handle_device_update(key, data))
        key = client.device_key(source)
        self.bind(client, key)
        return client, key

    def publish(self, client, key, raw_state, source="17", provider_record=None):
        device, record = client.record(source, "Test vehicle", "Synthetic", raw_state,
                                       {"AutolaunchOn", "AutolaunchOff"}, provider_record or source)
        self.assertEqual(device, key)
        client._publish_one(device, record)
        return self.state(device)

    async def asyncTearDown(self):
        if self.coordinator is not None:
            self.coordinator.handle_disconnect()

    async def test_tecel_event_literal_to_phase_same_observation_and_calibrated_timer(self):
        self.coordinator = None
        client = RakCarClient("no-vehicle@example.invalid", "synthetic",
                              lambda key, data: self.coordinator.handle_device_update(key, data),
                              allow_commands=False)
        client.devices = [{"device_id": 42, "possible_commands": ["AutolaunchOn", "AutolaunchOff"]}]
        client._session_discovered = client.watch_confirmed = True
        self.bind(client, 42, minutes=True)
        for literal, engine, expected, binary in (
            ("EnabledNormalStop", "EngineOff", "off", False),
            ("EnabledStarting", "EngineOn", "starting", None),
            ("EnabledStarted", "EngineStarted", "on", True),
        ):
            patch = {"autolaunch": literal, "ignition_switch": engine, "connection_state": "Connected",
                     "rpm": 1200 if engine == "EngineStarted" else 0}
            if binary:
                patch["autolaunch_remaining_time"] = 19
            client.handle_event_object([{"device_id": 42, "device_state": patch}])
            fields = self.state(42)
            if environ.get("RAK_CAR_OLD_SOURCE") == "1":
                self.assertNotIn("remote_start_phase", fields)
                self.assertIsNone(fields["remote_start_session"]["value"])
                continue
            self.assertEqual(fields["remote_start_phase"]["value"], expected)
            self.assertIs(fields["remote_start_session"]["value"], binary)
            self.assertEqual(fields["remote_start_session"]["ha_observed_at"],
                             fields["remote_start_phase"]["ha_observed_at"])
            self.assertIs(fields["engine_running"]["value"], engine == "EngineStarted")
            self.assertEqual(fields["remote_start_remaining_minutes"]["value"], 19 if binary else None)
        if environ.get("RAK_CAR_OLD_SOURCE") != "1":
            client.handle_event_object([{"device_id": 42, "device_state": {"autolaunch": "UnknownSchema"}}])
            self.assertIsNone(self.state(42)["remote_start_phase"]["value"])

    async def test_manual_tecel_from_gateway_to_provider_frame_without_vehicle_state_read(self):
        import json
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, Mock
        from custom_components.rak_ha import EXECUTION_RUNTIME
        from custom_components.rak_ha.protocol import Protocol
        from custom_components.rak_ha.source_commands import CommandInspection
        from custom_components.rak_ha.sessions import SessionError

        client = RakCarClient("fixture@example.invalid", "synthetic",
                              lambda key, data: self.coordinator.handle_device_update(key, data),
                              allow_commands=True)
        client.devices = [{"device_id": 42, "permissions": {"Control": True}, "possible_commands": {
            "autolaunchOnSettings": False, "autolaunchOffSettings": True, "autolaunchProlongate": True}}]
        client._session_discovered = client.watch_confirmed = True
        frames = []
        ack = True
        async def fake_send(raw):
            frame = json.loads(raw.rstrip("\x1e"))
            frames.append(frame)
            # Fake transport ACK. The real Car/Gateway handling must not treat it as engine state.
            await client._handle_record({"type":3, "invocationId":frame["invocationId"], "result":ack})
        client.websocket = SimpleNamespace(send=fake_send, close=AsyncMock())
        client._schedule_command_refresh = Mock()  # Never run post-dispatch provider traffic in this harness.
        self.bind(client, 42)
        def event(**fields):
            client.handle_event_object([{"device_id":42, "device_state":fields}])
        event(autolaunch="EnabledNormalStop")
        event(ignition_switch="EngineOffNoKey", rpm=0, connection_state="ConnectFailed", connected=True)
        self.state(42)
        entity = "button.rak_car_42_autolaunch_on"
        self.registry[entity] = SimpleNamespace(domain="button", platform="rak_car", unique_id="rak_car_42_autolaunch_on",
                                                disabled_by=None, device_id="device", config_entry_id="source")
        self.hass.states.async_set(entity, "unavailable")
        self.enterContext(patch("custom_components.rak_ha.source_commands.active_binding", return_value=True))
        self.hass.data[EXECUTION_RUNTIME] = SimpleNamespace(ready=True, async_reserve_manual=AsyncMock(return_value="attempt"),
                                                            async_finish=AsyncMock())
        grants = {"vehicle.read","command.start"}
        def authorize(permission):
            if permission not in grants:
                raise SessionError("denied")
            return "gateway"
        protocol = Protocol(None, None, lambda _:True, telemetry=self.telemetry,
                            command_inspection=CommandInspection(self.hass))
        protocol.session = SimpleNamespace(authorized_entry=authorize, permits=grants.__contains__,
                                           capabilities=lambda:{"permissions":sorted(grants)}, connection_id="session")
        async def read(op, **args):
            result = await protocol.dispatch(json.dumps(dict(id=protocol.last_id+1, op=op, **args)).encode())
            return result
        async def marker():
            return (await read("capabilities"))["result"].get("native_manual_tecel_start")
        offer = await marker()
        if not hasattr(client, "manual_tecel_start_generation"):
            self.assertNotEqual(environ.get("RAK_CAR_MANUAL_START_EXPECTED"), "1")
            self.assertIsNone(offer)
            self.assertEqual(frames, [])
            return
        self.assertIsNotNone(offer)
        event(ignition_switch="EngineStarted")
        event(ignition_switch="unknown")
        self.assertIsNone(await marker())  # unreliable replacement never clears the running veto
        event(ignition_switch="EngineOffNoKey")
        offer2 = await marker()
        self.assertNotEqual(offer2["proof_generation"], offer["proof_generation"])
        self.assertEqual(frames, [])
        self.state(42)
        state_before = dict(client.field_observed_at[42])
        wire_before = (await read("vehicle.state"))["result"]["fields"]
        self.assertIs(wire_before["engine_running"]["value"], False)
        result = await read("command.prepare", action="start", authorization_basis=offer2["basis"],
                            proof_generation=offer2["proof_generation"])
        prepared = result["result"]
        self.assertEqual(frames, [])
        result = await read("command.execute", offer_id=prepared["offer_id"], confirm=True)
        self.assertEqual(result["result"]["status"], "sent")
        self.assertFalse((await read("command.execute", offer_id=prepared["offer_id"], confirm=True))["ok"])
        self.assertEqual([(frame["target"],frame["arguments"]) for frame in frames], [("AutolaunchOn",[{"device_id":42}])])
        self.assertEqual(state_before, client.field_observed_at[42])
        ack_only = (await read("vehicle.state"))["result"]["fields"]
        self.assertEqual(ack_only["engine_running"], wire_before["engine_running"])
        self.assertEqual(ack_only["remote_start_session"], wire_before["remote_start_session"])
        self.assertIsNone(await marker())
        # Only the later source EventObject establishes physical running state.
        event(autolaunch="EnabledStarted", ignition_switch="EngineStarted", rpm=1200)
        self.state(42)
        actual = (await read("vehicle.state"))["result"]["fields"]
        self.assertIs(actual["engine_running"]["value"],True)
        self.assertIs(actual["remote_start_session"]["value"],True)
        stop_entity = "button.rak_car_42_autolaunch_off"
        self.registry[stop_entity]=SimpleNamespace(domain="button",platform="rak_car",unique_id="rak_car_42_autolaunch_off",
                                                 disabled_by=None,device_id="device",config_entry_id="source")
        self.hass.states.async_set(stop_entity,"unknown")
        async def reject_button_fallback(_call):
            raise AssertionError("Native command unexpectedly used the HA button")
        self.hass.services.async_register("button","press",reject_button_fallback)
        grants.add("command.stop")
        ack=False
        response = await read("command.prepare",action="stop")
        self.assertTrue(response["ok"],response)
        failure = await read("command.execute",offer_id=response["result"]["offer_id"],confirm=True)
        self.assertEqual(failure["result"]["status"],"unknown")
        self.assertFalse((await read("command.execute",offer_id=response["result"]["offer_id"],confirm=True))["ok"])
        self.assertEqual([frame["target"] for frame in frames],["AutolaunchOn","AutolaunchOff"])
        no_stop_state=(await read("vehicle.state"))["result"]["fields"]
        self.assertEqual(no_stop_state["engine_running"],actual["engine_running"])
        self.assertEqual(no_stop_state["remote_start_session"],actual["remote_start_session"])
        await client._disconnect()

    async def test_starline_wire_keeps_legacy_alias_and_exact_seconds(self):
        client, key = self.external(StarlineClient, "starline")
        now = int(time())
        status = starline_status({"run": False, "ign": True, "r_start": True, "neutral": False})
        seconds = starline_timer_sample({"data": {"device_id": 17, "state": {
            "r_start": True, "r_start_timer": 520, "ts": now}}}, 17, now)[1]
        fields = self.publish(client, key, dict(status, connection_state="Connected",
                                                remote_start_remaining_seconds=seconds))
        self.assertNotIn("remote_start_phase", fields)
        self.assertEqual(fields["remote_start_session"], fields["remote_start"])
        self.assertIs(fields["ignition"]["value"], False)
        self.assertIs(fields["engine_running"]["value"], True)
        self.assertEqual((fields["remote_start_remaining_seconds"]["value"],
                          fields["remote_start_remaining_seconds"]["unit"]), (520, "s"))

    async def test_starline_only_exact_car_state_packet_clock_can_witness_after_dispatch(self):
        import sys
        from unittest.mock import AsyncMock
        client,key=self.external(StarlineClient,"starline","12")
        if not callable(getattr(client,"packet_provenance",None)):
            self.assertNotEqual(environ.get("RAK_CAR_PACKET_CLOCK_EXPECTED"), "1")
            self.skipTest("Legacy StarLine source does not expose per-packet provenance")
        client._renew=AsyncMock()
        base=int(time())
        sent=datetime.fromtimestamp(base-20,timezone.utc)
        class Device:
            name=typename="Synthetic"
            position=mileage=balance=fuel=gsm_level_percent=None
            def update(self,row):
                self.online=row["status"]==1
                self.car_state=row["car_state"]
                self.battery_level=row["synthetic_voltage"]
        async def projection(activity,car_state):
            raw={"device_id":12,"status":1,"functions":[],
                 "car_state":car_state,"synthetic_voltage":13.0}
            if activity is not None:
                raw["ts_activity"]=activity
            client._request=AsyncMock(return_value={"devices":[raw],"shared_devices":[]})
            with patch.dict(sys.modules,{"starline":SimpleNamespace(StarlineDevice=Device)}):
                records=await client.refresh()
            client.publish(records,fresh=client.fresh_paths)
            self.coordinator._flush(key)
            return self.state(key)["guard"]
        first=await projection(base-50,{"arm":False,"ts":base-50})
        self.assertIs(first["value"],False)
        self.assertEqual(first["source_packet_at"],datetime.fromtimestamp(base-50,timezone.utc).isoformat())
        delayed=await projection(base-10,{"arm":True,"ts":base-30})
        self.assertIs(delayed["value"],True)
        # Car can expose a conservative observation date; verify the true
        # packet receipt was after dispatch while the reported source event
        # was before it, and that Gateway projected the source date intact.
        entity=self.hass.states.get(f"binary_sensor.rak_car_{key}_guard")
        self.assertGreater(datetime.fromisoformat(entity.attributes["field_received_at"]),sent)
        self.assertEqual(delayed["ha_observed_at"],entity.attributes["field_observed_at"])
        self.assertLess(datetime.fromisoformat(delayed["source_packet_at"]),sent)
        self.assertIsNone(delayed["vehicle_measured_at"])
        activity_only=await projection(base-8,{"arm":False})
        self.assertIs(activity_only["value"],False)
        self.assertIn("source_packet_at",activity_only)
        self.assertIsNone(activity_only["source_packet_at"])
        self.assertIsNone(activity_only["vehicle_measured_at"])
        fresh=await projection(base-2,{"arm":True,"ts":base-4})
        self.assertIs(fresh["value"],True)
        self.assertGreater(datetime.fromisoformat(fresh["source_packet_at"]),sent)
        self.assertEqual(fresh["source_packet_at"],datetime.fromtimestamp(base-4,timezone.utc).isoformat())
        self.assertIsNone(fresh["vehicle_measured_at"])
        exact_without_activity=await projection(None,{"arm":False,"ts":base-1})
        self.assertIs(exact_without_activity["value"],False)
        self.assertEqual(exact_without_activity["source_packet_at"],datetime.fromtimestamp(base-1,timezone.utc).isoformat())
        self.assertIsNone(exact_without_activity["vehicle_measured_at"])

    async def test_pandora_location_never_joins_two_known_different_measurements(self):
        client, key = self.external(PandoraClient, "pandora")
        stamp = int(time()) - 60
        state = SimpleNamespace(is_online=True, latitude=51.0, longitude=4.0, fuel=None,
                                bit_state=None, last_updated={"latitude": stamp, "longitude": stamp})
        provider = SimpleNamespace(state=state)

        def coordinates():
            self.publish(client, key, pandora_state(provider, None), provider_record=provider)
            self.coordinator._flush(key)  # Simulate the end of HA's slow-field coalescing interval.
            self.state(key)
            fields = self.telemetry.snapshot("gateway", display=True, location=True)["fields"]
            return [fields[k] for k in ("latitude", "longitude")]

        pair = coordinates()
        self.assertEqual([r["value"] for r in pair], [51.0, 4.0])
        self.assertIsNotNone(pair[0]["vehicle_measured_at"])
        binding_patch = patch("custom_components.rak_ha.events.active_binding", return_value=True)
        binding_patch.start()
        self.addCleanup(binding_patch.stop)
        subscription = Subscription(self.hass, self.telemetry,
                                    SimpleNamespace(authorized_entry=lambda _: "gateway"), "location")
        self.addCleanup(subscription.close)
        state.latitude = 52.0
        state.last_updated["latitude"] += 30
        pair = coordinates()
        self.assertNotEqual(pair[0]["vehicle_measured_at"], pair[1]["vehicle_measured_at"])
        self.assertEqual([r["value"] for r in pair], [None, None])
        self.assertEqual([r["quality"] for r in pair], ["unavailable", "unavailable"])
        await self.hass.async_block_till_done()
        delta = await subscription.next()
        self.assertEqual((delta["kind"], delta["sequence"]), ("delta", 1))
        self.assertEqual([delta["fields"][k]["value"] for k in ("latitude", "longitude")], [None, None])
        state.longitude = 5.0
        state.last_updated["longitude"] = state.last_updated["latitude"]
        coherent = coordinates()
        self.assertEqual([r["value"] for r in coherent], [52.0, 5.0])
        await self.hass.async_block_till_done()
        delta = await subscription.next()
        self.assertEqual((delta["kind"], delta["sequence"]), ("delta", 2))
        self.assertEqual([delta["fields"][k]["value"] for k in ("latitude", "longitude")], [52.0, 5.0])
        # One axis changes without a measurement clock while the other
        # still has a precise source fix. Neither may leak as a map point.
        state.longitude = 5.5
        del state.last_updated["longitude"]
        pair = coordinates()
        await self.hass.async_block_till_done()
        ordered_source = hasattr(self.coordinator, "packet_clocks")
        if ordered_source:
            # The new source retains the last complete physical fix when
            # only an unversioned coordinate was rejected. Equal values
            # alone are insufficient: both clocks must remain unchanged.
            self.assertEqual(pair, coherent)
            self.assertEqual((await subscription.next())["kind"], "idle")
        else:
            self.assertEqual([r["value"] for r in pair], [None, None])
            delta = await subscription.next()
            self.assertEqual([delta["fields"][k]["value"] for k in ("latitude", "longitude")], [None, None])
        subscription.close()
        state.latitude, state.longitude = 53.0, 6.0
        state.last_updated.clear()
        pair = coordinates()
        if ordered_source:
            self.assertEqual(pair, coherent)
        else:
            self.assertEqual([r["vehicle_measured_at"] for r in pair], [None, None])
            self.assertEqual([r["value"] for r in pair], [53.0, 6.0])
        # A new source session without any known measurements remains usable
        # on legacy devices which genuinely don't supply a physical clock.
        client._lost()
        self.coordinator.handle_disconnect()
        pair = coordinates()
        self.assertEqual([r["vehicle_measured_at"] for r in pair], [None, None])
        self.assertEqual([r["value"] for r in pair], [53.0, 6.0])

    async def test_pandora_partial_fix_cannot_attach_new_clock_to_retained_coordinate(self):
        client, key = self.external(PandoraClient, "pandora")
        stamp = int(time())-60
        state = SimpleNamespace(is_online=True,latitude=51.0,longitude=4.0,fuel=None,bit_state=None,
                                last_updated={"latitude":stamp,"longitude":stamp})
        provider = SimpleNamespace(state=state)
        def report():
            self.publish(client,key,pandora_state(provider,None),provider_record=provider)
            self.coordinator._flush(key)
            self.state(key)
            actual = [self.hass.states.get(f"sensor.rak_car_{key}_{axis}") for axis in ("latitude","longitude")]
            projected=self.telemetry.snapshot("gateway",location=True,display=True)["fields"]
            return actual,[projected[axis] for axis in ("latitude","longitude")]
        original, _ = report()
        state.latitude=52.0
        state.longitude=5.0
        state.last_updated={"latitude":stamp+30}
        actual,pair=report()
        self.assertEqual(float(actual[0].state),52)
        self.assertEqual(actual[0].attributes["vehicle_measured_at"],
                         datetime.fromtimestamp(stamp+30,timezone.utc).isoformat())
        self.assertEqual([r["value"] for r in pair],[None,None])
        if hasattr(self.coordinator, "packet_clocks"):
            # A rejected sibling cannot suppress a valid independent field
            # or be rebound to that field's more recent measurement.
            self.assertEqual(float(actual[1].state),4)
            for clock in ("vehicle_measured_at","field_observed_at"):
                self.assertEqual(actual[1].attributes[clock],original[1].attributes[clock])
        state.last_updated["longitude"]=stamp+30
        actual,pair=report()
        self.assertEqual([float(item.state) for item in actual],[52,5])
        self.assertEqual([r["value"] for r in pair],[52,5])

    async def test_native_tecel_packet_clocks_preserve_sensors_and_never_mix_map_fix(self):
        client = RakCarClient("synthetic@example.invalid", "synthetic",
                              lambda key, data: self.coordinator.handle_device_update(key, data))
        client.devices = [{"device_id":42}]
        client._session_discovered = client.watch_confirmed = True
        self.bind(client,42)
        if not hasattr(self.coordinator, "packet_clocks"):
            self.assertNotEqual(environ.get("RAK_CAR_PACKET_CLOCK_EXPECTED"), "1")
            self.skipTest("Legacy Car has no native packet-order metadata")
        base = datetime.now(timezone.utc) - timedelta(seconds=20)
        def pair(fields, stamp=None):
            packet={"geo":fields}
            if stamp is not None:
                packet["last_device_exchange_time"]=stamp.isoformat()
            client.handle_event_object([{"device_id":42,"device_state":packet}])
            self.coordinator._flush(42)
            self.state(42)
            projected=self.telemetry.snapshot("gateway",location=True,display=True)["fields"]
            return [projected[key]["value"] for key in ("latitude","longitude")]
        self.assertEqual(pair({"lat":51,"lon":4},base),[51,4])
        self.assertEqual(pair({"lat":52},base+timedelta(seconds=1)),[None,None])
        self.assertEqual(float(self.hass.states.get("sensor.rak_car_42_latitude").state),52)
        self.assertEqual(float(self.hass.states.get("sensor.rak_car_42_longitude").state),4)
        self.assertEqual(pair({"lon":5},base+timedelta(seconds=1)),[52,5])
        self.assertIsNone(self.hass.states.get("sensor.rak_car_42_latitude").attributes["vehicle_measured_at"])
        await client._disconnect()
        self.coordinator.handle_disconnect()
        client.devices=[{"device_id":42}]
        client._session_discovered=client.watch_confirmed=True
        self.assertEqual(pair({"lat":53,"lon":6}),[53,6])
        self.assertEqual(pair({"lat":54}),[None,None])
        self.assertEqual(pair({"lon":7}),[None,None])
        self.assertEqual(pair({"lat":55,"lon":8}),[55,8])

    async def test_pandora_wire_never_treats_minutes_as_seconds(self):
        client, key = self.external(PandoraClient, "pandora")
        flags = SimpleNamespace(AUTOSTART_ACTIVE=16, ENGINE_RUNNING=4, IGNITION=8,
            LOCKED=1, ALARM=2, DOOR_DRIVER_OPEN=0, DOOR_PASSENGER_OPEN=0,
            DOOR_BACK_LEFT_OPEN=0, DOOR_BACK_RIGHT_OPEN=0, HOOD_OPEN=0, TRUNK_OPEN=0)
        sample = int(time())-1
        provider = SimpleNamespace(state=SimpleNamespace(
            is_online=True, latitude=None, longitude=None, fuel=None, bit_state=28,
            engine_remains=7, last_updated={"bit_state": sample, "engine_remains": sample}))
        fields = self.publish(client, key, pandora_state(provider, flags), provider_record=provider)
        self.assertNotIn("remote_start", fields)
        self.assertNotIn("remote_start_phase", fields)
        self.assertIs(fields["remote_start_session"]["value"], True)
        self.assertIs(fields["engine_running"]["value"], True)
        self.assertEqual((fields["remote_start_remaining_minutes"]["value"],
                          fields["remote_start_remaining_minutes"]["unit"]), (7, "min"))
        self.assertNotIn("remote_start_remaining_seconds", fields)

    async def test_native_vehicle_presence_exact_bound_and_legacy_source(self):
        client, key = self.external(ZontClient, "zont")
        fields = self.publish(client, key, zont_state({"io": {}}, False))
        connection = fields["connection"]
        self.assertIs(connection["value"], False)
        if environ.get("RAK_CAR_PRESENCE_EXPECTED") != "1":
            self.assertNotIn("vehicle_presence", connection)
            return
        self.assertEqual(connection["vehicle_presence"], {
            "online": False, "basis": "zont_status", "observed_at": connection["ha_observed_at"]})
        repeated = self.state(key)["connection"]
        self.assertEqual(repeated["vehicle_presence"], connection["vehicle_presence"])
        recovery = self.publish(client, key, zont_state({"io": {}}, True))["connection"]
        self.assertIs(recovery["vehicle_presence"]["online"], True)
        self.assertGreaterEqual(datetime.fromisoformat(recovery["vehicle_presence"]["observed_at"]),
                                datetime.fromisoformat(connection["vehicle_presence"]["observed_at"]))

    async def test_zont_real_deadline_and_additive_phase(self):
        client, key = self.external(ZontClient, "zont")
        deadline = int(time()) + 600
        for state, enabled, expected, binary in (
            ("disabled", False, "off", False), ("enabling", True, "starting", None),
            ("enabled", True, "on", True),
        ):
            raw = {"io": {"engine-state": state == "enabled", "auto-ignition": {
                "state": state, "available": True, "current_mode": {"engine": enabled},
                "configuration": {"engine": True}, "until": deadline}}}
            fields = self.publish(client, key, zont_state(raw, True))
            self.assertNotIn("remote_start", fields)
            if environ.get("RAK_CAR_OLD_SOURCE") == "1":
                self.assertNotIn("remote_start_phase", fields)
            else:
                self.assertEqual(fields["remote_start_phase"]["value"], expected)
                self.assertIs(fields["remote_start_session"]["value"], binary)
            if state == "enabled":
                result = datetime.fromisoformat(fields["remote_start_until"]["value"])
                self.assertEqual(result, datetime.fromtimestamp(deadline, timezone.utc))
        if environ.get("RAK_CAR_OLD_SOURCE") != "1":
            raw = {"io": {"engine-state": False, "auto-ignition": {
                "state": "disabled", "available": True, "configuration": {"engine": False}}}}
            fields = self.publish(client, key, zont_state(raw, True))
            self.assertEqual(fields["remote_start_readiness"]["value"], "blocked")
            self.assertEqual(fields["remote_start_reason"]["value"], "engine_start_not_configured")


if __name__ == "__main__":
    main()

