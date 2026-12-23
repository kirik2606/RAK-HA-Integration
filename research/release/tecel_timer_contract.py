"""Offline contract: native Car event -> HA entities -> Gateway state/catalog -> guarded wire.
Run with exact Car and Gateway checkouts on PYTHONPATH, using HA Core; never a live vehicle.
"""
import asyncio
import json
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
import sys
import time
from unittest.mock import patch
from homeassistant.core import HomeAssistant
from homeassistant.config_entries import ConfigEntry
from types import MappingProxyType
from custom_components.rak_car import client as car
from custom_components.rak_car.coordinator import RakCarDataUpdateCoordinator
from custom_components.rak_car.sensor import RakCarSensor
from custom_components.rak_car.binary_sensor import RakCarBinarySensor

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"foundation"))
from test_tecel_phase import TecelPhaseGateway
from custom_components.rak_ha.commands import CommandDenied


async def run():
    fixture=TecelPhaseGateway()
    fixture.setUp()
    clock=datetime.now(timezone.utc)-timedelta(seconds=361)
    mono=1000.0  # Synthetic anchor independent of the runner's uptime.
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock if tz else clock.replace(tzinfo=None)
    calls=[]
    class Socket:
        async def send(self,data):
            frame=json.loads(data.rstrip("\x1e"))
            calls.append(frame)
            asyncio.get_running_loop().call_soon(asyncio.create_task,client._handle_record(
                {"type":3,"invocationId":frame["invocationId"],"result":{"success":True}}))
        async def close(self):
            pass  # The fixture has no real socket.
    with tempfile.TemporaryDirectory() as temp, patch.object(car,"datetime",Clock), patch.object(
            car,"time",SimpleNamespace(monotonic=lambda:mono,time=time.time)):
        hass=HomeAssistant(temp)
        entry=ConfigEntry(data={},options={},discovery_keys=MappingProxyType({}),domain="rak_car",
            minor_version=1,source="user",subentries_data=None,title="Synthetic timer",unique_id=None,version=1)
        client=car.RakCarClient("synthetic@example.invalid","test",lambda d,s: co.handle_device_update(d,s),
                                allow_commands=True)
        client.devices=[{"device_id":42,"permissions":{"Control":True},"possible_commands":{"autolaunchProlongate":True}}]
        client._session_discovered=client.watch_confirmed=True
        client.websocket=Socket()
        co=RakCarDataUpdateCoordinator(hass,client,entry)
        fixture.coordinator.client=client
        fixture.grants.add("command.autolaunch_extend")
        fixture._entry("button.extend","autolaunch_extend")
        fixture.states["button.extend"]=SimpleNamespace(state="unknown")
        fixtures=[
            ("sensor.minutes",RakCarSensor(co,42,"Synthetic","Test","remote_start_remaining_minutes","Remaining","min",None,None,"remote_start_remaining_minutes",None)),
            ("sensor.phase",RakCarSensor(co,42,"Synthetic","Test","remote_start_phase","Phase",None,None,None,"remote_start_phase",None)),
            ("binary_sensor.mode",RakCarBinarySensor(co,42,"Synthetic","Test","remote_start","Mode",None,"remote_start")),
        ]
        for n in (19,18,17,16):
            delta={"autolaunch_remaining_time":float(n)}
            if n==19: delta["autolaunch"]="EnabledStarted"
            else: mono+=60; clock+=timedelta(seconds=60)
            client.handle_event_object([{"device_id":42,"device_state":delta}])
            co._flush(42)
            for entity,native in fixtures:
                attrs=native.extra_state_attributes.copy()
                if entity=="sensor.minutes": attrs["unit_of_measurement"]=native.native_unit_of_measurement
                value=("on" if native.is_on else "off") if entity.startswith("binary_") else str(native.native_value)
                fixture.states[entity]=SimpleNamespace(state=value,attributes=attrs,last_updated=clock)
            fields=fixture.telemetry.snapshot("gateway",display=True)["fields"]
            if n==16:
                assert fields["remote_start_phase"]["value"] is None
                assert fields["remote_start_remaining_minutes"]["tecel_active_timer"] is True
                assert fields["remote_start_remaining_minutes"]["value"]==n, fields
            assert not calls
        # No packet at all for three more minutes. Elapsed time decreases the
        # estimate locally; the wire still conveys the original 16 + receipt.
        mono+=180
        clock+=timedelta(seconds=180)
        with patch("custom_components.rak_car.coordinator.monotonic",return_value=mono):
            co._recompute_stale()
        for entity,native in fixtures:
            attrs=native.extra_state_attributes.copy()
            if entity=="sensor.minutes": attrs["unit_of_measurement"]=native.native_unit_of_measurement
            value=("on" if native.is_on else "off") if entity.startswith("binary_") else str(native.native_value)
            fixture.states[entity]=SimpleNamespace(state=value if native.available else "unavailable",attributes=attrs,last_updated=clock)
        fields=fixture.telemetry.snapshot("gateway",display=True)["fields"]
        assert fields["remote_start_phase"]["value"] is None
        row=fields["remote_start_remaining_minutes"]
        assert (row["value"],row["quality"],row["tecel_active_timer"])==(16,"stale",True),row
        age=(clock-datetime.fromisoformat(row["ha_observed_at"])).total_seconds()
        assert 16-int(age//60)==13
        action="autolaunch_extend"
        rows=fixture.inspection.additional_catalog(fixture.session)
        assert {"id":action,"available":True} in rows, rows
        offer=fixture.inspection.prepare(fixture.session,action)["offer_id"]
        result=await fixture.inspection.execute(fixture.session,offer)
        assert result["status"]=="sent" and len(calls)==1
        assert calls[0]["target"]=="AutolaunchProlongate" and calls[0]["arguments"]==[{"device_id":42}]
        try: await fixture.inspection.execute(fixture.session,offer)
        except CommandDenied: pass
        else: raise AssertionError("offer was reusable")
        assert len(calls)==1
        client.handle_event_object([{"device_id":42,"device_state":{"autolaunch":"EnabledNormalStop"}}])
        assert not fixture.inspection.check(fixture.session,action)["available"]
        # Let both legacy and modern adapters clear their own pending
        # refresh tasks/handles. No dependency on retired internal fields.
        await client._disconnect()
        co.handle_disconnect()
        fixture.doCleanups()
        await hass.async_stop()
    print("TECEL_CAR_HA_GATEWAY_REAL_ENTITY_EXACT_COMMAND_OK (synthetic transport, no car)")

if __name__=="__main__":
    asyncio.run(run())
