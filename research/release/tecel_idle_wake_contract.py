"""Native Gateway repeated vehicle.refresh admission -> selected Car one active socket."""
import asyncio
from datetime import datetime, timezone, timedelta
import json
from pathlib import Path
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
        await self._exercise_active_refresh(complete=False)

    async def test_native_gateway_refresh_active_complete(self):
        await self._exercise_active_refresh(complete=True)

    async def _exercise_active_refresh(self, *, complete):
        car_version = json.loads(Path(car.__file__).with_name("manifest.json").read_text(encoding="utf-8"))["version"]
        no_redundant_cache = tuple(map(int, car_version.split("."))) >= (26, 12, 28, 1)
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
            update = {"guard":"SafeGuardOff", "last_device_exchange_time":datetime.now(timezone.utc).isoformat()}
            if complete:
                update["ignition_switch"] = "EngineOffNoKey"
            await client._handle_record({"type":1, "target":"EventObject", "arguments":[{"device_id":42,
                "device_state":update}]})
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
        # Keep the simulation's 30:10:5 real timing ratio. The published
        # 26.12.28.1 change intentionally waits for the selected primary
        # delivery before cache fallback. The old 26.12.25.1 had no wait.
        timing = {"ACTIVE_REFRESH_SECONDS": 1.5, "ACTIVE_REFRESH_CHECK": .01}
        if no_redundant_cache:
            self.assertTrue(hasattr(car, "MANUAL_WATCH_SETUP_WAIT") and hasattr(car, "MANUAL_WATCH_DATA_WAIT"))
            timing.update(MANUAL_WATCH_SETUP_WAIT=.5, MANUAL_WATCH_DATA_WAIT=.25)
        expected_frames = [] if complete and no_redundant_cache else ["RequestCachedState"]
        with patch("custom_components.rak_ha.refresh.active_binding", return_value=True), patch.multiple(car, **timing):
            adapter = VehicleRefresh(self.hass)
            self.assertTrue(adapter.available(auth))
            self.assertEqual(await adapter.request(auth), "accepted")
            async with asyncio.timeout(2):
                while (not aux_targets or (expected_frames and not frames)
                       or not client._active_refreshes[42].acknowledged or client._manual_watch_task is not None):
                    await asyncio.sleep(.01)
            self.assertEqual([frame["target"] for frame in frames], expected_frames)
            self.assertEqual(aux_targets, ["WatchDevice"])
            if no_redundant_cache:
                self.assertEqual(client._active_refreshes[42].status_fields,
                    {"guard", "ignition_switch"} if complete else {"guard"})
            first_deadline = client._active_refreshes[42].deadline
            await asyncio.sleep(.025)
            self.assertTrue(adapter.resets_idle(auth))
            self.assertEqual(await adapter.request(auth), "reused")
            self.assertGreater(client._active_refreshes[42].deadline, first_deadline)
            self.assertEqual(aux_targets, ["WatchDevice"])
            if complete and no_redundant_cache:
                # Wait beyond the simulated delivery deadline; a redundant
                # delayed fallback or second Watch is a regression too.
                await asyncio.sleep(.3)
                self.assertEqual(aux_targets, ["WatchDevice"])
            self.assertEqual([frame["target"] for frame in frames], expected_frames)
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
