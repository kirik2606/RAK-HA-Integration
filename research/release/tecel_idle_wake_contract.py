"""Native Gateway repeated vehicle.refresh admission -> selected Car one active socket."""
import asyncio
from datetime import datetime, timezone, timedelta
import json
from types import SimpleNamespace
from unittest import main
from unittest.mock import patch

from test_bound_car_projection import SourceProjection
from custom_components.rak_car import client as car
from custom_components.rak_car.binary_sensor import RakCarBinarySensor
from custom_components.rak_car.const import BINARY_SENSOR_TYPES
from custom_components.rak_ha.refresh import VehicleRefresh


class TecelRefreshGateway(SourceProjection):
    async def test_native_gateway_refresh_active_fallback(self):
        frames = []
        client = car.RakCarClient("fixture@example.invalid", "synthetic",
                                  lambda key, data: self.coordinator.handle_device_update(key, data))
        self.bind(client, 42)
        client.devices = [{"device_id": 42}]
        client._session_discovered = client.watch_confirmed = client.running = True
        old = (datetime.now(timezone.utc) - timedelta(seconds=10)).isoformat()

        def event(**fields):
            client.handle_event_object([{"device_id": 42, "device_state": fields}])

        async def primary_send(raw):
            frame = json.loads(raw.rstrip("\x1e"))
            frames.append(frame)
            if frame["target"] == "RequestCachedState":
                event(guard="SafeGuardOn", last_device_exchange_time=old)
            else:
                raise AssertionError(frame["target"])

        async def close():
            pass

        inbox = asyncio.Queue()
        aux_targets = []
        async def auxiliary_send(raw):
            frame = json.loads(raw.rstrip("\x1e"))
            if "protocol" in frame:
                inbox.put_nowait("{}\x1e")
                return
            assert frame["target"] == "WatchDevice" and frame["arguments"] == [{"device_ids":[42],"keep_offline":False}]
            aux_targets.append(frame["target"])
            inbox.put_nowait(json.dumps({"type":3, "invocationId":frame["invocationId"]}) + "\x1e")
            # Trusted data travels only on the primary; wake emits no state here.
            await client._handle_record({"type":1, "target":"EventObject", "arguments":[{"device_id":42,
                "device_state":{"guard":"SafeGuardOff", "last_device_exchange_time":datetime.now(timezone.utc).isoformat()}}]})
        async def negotiate(*args, **kwargs):
            return {"connectionToken":"gw-synthetic"}, {}
        async def connect(*args, **kwargs):
            return SimpleNamespace(send=auxiliary_send, recv=inbox.get, close=close)
        client.http.request, client.http.connect = negotiate, connect
        client.websocket = SimpleNamespace(send=primary_send, close=close)
        event(guard="SafeGuardOn", ignition_switch="EngineOffNoKey", connection_state="Connected",
              last_device_exchange_time=old)
        self.state(42)
        auth = SimpleNamespace(authorized_entry=lambda name: "gateway")
        with patch("custom_components.rak_ha.refresh.active_binding", return_value=True), patch.multiple(
                car, ACTIVE_REFRESH_SECONDS=1.5, ACTIVE_REFRESH_CHECK=.01):
            adapter = VehicleRefresh(self.hass)
            self.assertTrue(adapter.available(auth))
            self.assertEqual(await adapter.request(auth), "accepted")
            async with asyncio.timeout(2):
                while not aux_targets or not frames or not client._active_refreshes[42].acknowledged:
                    await asyncio.sleep(.01)
            self.assertEqual([frame["target"] for frame in frames], ["RequestCachedState"])
            self.assertEqual(aux_targets, ["WatchDevice"])
            first_deadline = client._active_refreshes[42].deadline
            await asyncio.sleep(.025)
            self.assertTrue(adapter.resets_idle(auth))
            self.assertEqual(await adapter.request(auth), "reused")
            self.assertGreater(client._active_refreshes[42].deadline, first_deadline)
            self.assertEqual(aux_targets, ["WatchDevice"])
            self.assertEqual([frame["target"] for frame in frames], ["RequestCachedState"])
            # Older Gateway's shared SourceProjection fixture does not register
            # guard at all. Register the real Car entity explicitly on both.
            guard = RakCarBinarySensor(self.coordinator, 42, "Test vehicle", "Synthetic",
                                       "guard", *BINARY_SENSOR_TYPES["guard"])
            self.assertIs(guard.is_on, False)
            self.assertTrue(guard.available)
            self.hass.states.async_set(guard.entity_id, "off", guard.extra_state_attributes)
            self.registry[guard.entity_id] = SimpleNamespace(
                domain="binary_sensor", platform="rak_car", unique_id=guard.unique_id,
                disabled_by=None, device_id="device", config_entry_id="source")
            fields = self.state(42)
            self.assertIs(fields["guard"]["value"], False)
            first = fields["guard"]["ha_observed_at"]
            untouched = client.field_observed_at[42]["ignition_switch"]
            # The next packet actually contains the same guard value with a
            # later source stamp. Gateway must expose that renewed receipt,
            # without renewing the omitted ignition field.
            event(guard="SafeGuardOff", last_device_exchange_time=datetime.now(timezone.utc).isoformat())
            self.hass.states.async_set(guard.entity_id, "off", guard.extra_state_attributes)
            fields = self.state(42)
            self.assertIs(fields["guard"]["value"], False)
            self.assertGreater(fields["guard"]["ha_observed_at"], first)
            self.assertEqual(client.field_observed_at[42]["ignition_switch"], untouched)
        client.running = False
        await client._disconnect()


if __name__ == "__main__":
    main()
