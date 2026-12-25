"""Bound Gateway projections and coalescing subscriptions, offline only."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import Mock, patch

from custom_components.rak_ha.events import Subscription
from custom_components.rak_ha.sessions import SessionError
from custom_components.rak_ha.telemetry import FIELDS, Telemetry, TelemetryUnavailable, project
from custom_components.rak_ha.vehicles import Binding


class BoundConsistency(IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = datetime.now(timezone.utc)
        self.received = self.now - timedelta(seconds=5)
        self.measured = self.now - timedelta(seconds=15)
        self.states = {}
        self.rows = {}
        self.binding = Binding("device", "source", "42", "rak_car").as_data()
        self.client = SimpleNamespace(provider="prizrak", command_session_independent=True)
        self.coordinator = SimpleNamespace(client=self.client, catalog=[{"device_id": 42}])
        self.hass = SimpleNamespace(states=SimpleNamespace(get=self.states.get),
                                    config_entries=SimpleNamespace(async_get_entry=lambda _: SimpleNamespace(data=self.binding)),
                                    data={"rak_car": {"source": self.coordinator}})
        registry = SimpleNamespace(async_get=self.rows.get,
            async_get_entity_id=lambda domain, platform, unique_id: next(
                (k for k, row in self.rows.items()
                 if (row.domain, row.platform, row.unique_id) == (domain, platform, unique_id)), None))
        self.remove = Mock()
        for target, result in (
                ("custom_components.rak_ha.telemetry.active_binding", True),
                ("custom_components.rak_ha.events.active_binding", True),
                ("custom_components.rak_ha.telemetry.er.async_get", registry),
                ("custom_components.rak_ha.events.async_track_state_change_event", self.remove)):
            replacement = patch(target, return_value=result)
            replacement.start()
            self.addCleanup(replacement.stop)
        self.telemetry = Telemetry(self.hass)
        self.permitted = {"vehicle.read", "vehicle.location", "vehicle.events"}
        def authorize(permission):
            if permission not in self.permitted:
                raise SessionError("Not permitted")
            return "gateway"
        self.session = SimpleNamespace(authorized_entry=authorize)

    def state(self, suffix, raw, *, domain="sensor", unit=None, observed=None, measured=None,
              quality="unverified", last_known=False):
        entity = f"{domain}.{suffix}"
        self.rows[entity] = SimpleNamespace(domain=domain, platform="rak_car", unique_id=f"rak_car_42_{suffix}",
                                           device_id="device", config_entry_id="source", disabled_by=None)
        self.states[entity] = SimpleNamespace(state=raw, last_updated=self.now, attributes={
            "unit_of_measurement": unit,
            "field_observed_at": (observed or self.received).isoformat(),
            "vehicle_measured_at": measured.isoformat() if isinstance(measured, datetime) else measured,
            "quality": quality, "last_known": last_known})
        return self.states[entity]

    def coordinates(self):
        rows = self.telemetry.snapshot("gateway", display=True, location=True)["fields"]
        return rows["latitude"], rows["longitude"]

    def coords(self, lat_stamp, lon_stamp):
        self.state("latitude", "55", unit="°", measured=lat_stamp)
        self.state("longitude", "37", unit="°", measured=lon_stamp)
        return self.coordinates()

    def subscription(self, scope="state"):
        sub = Subscription(self.hass, self.telemetry, self.session, scope)
        self.addCleanup(sub.close)
        return sub

    async def test_ha_display_converts_units_without_expanding_automatic_policy(self):
        for suffix,unit,raw,converted in (("speed","m/s","2.5",9),("battery_voltage","mV","13800",13.8),
                                          ("temperature","K","293.15",20)):
            with self.subTest(suffix=suffix):
                state=self.state(suffix, raw, unit=unit)
                row=project(state,FIELDS[suffix],source="rak_car",display=True)
                self.assertEqual(row["quality"],"unverified")
                self.assertAlmostEqual(row["value"],converted)
                self.assertEqual(project(state,FIELDS[suffix],source="rak_car")["quality"],"invalid")
        for raw,unit in (("nan","mV"),("-2","mV"),("230","W")):
            state=self.state("battery_voltage",raw,unit=unit)
            self.assertEqual(project(state,FIELDS["battery_voltage"],source="rak_car",display=True)["quality"],"invalid")

        wrong = self.state("battery_voltage", "12000", unit="mV")
        wrong.attributes["device_class"] = "duration"
        self.assertEqual(project(wrong, FIELDS["battery_voltage"], source="rak_car", display=True)["quality"], "invalid")
        wrong.attributes["device_class"] = "voltage"
        self.assertEqual(project(wrong, FIELDS["battery_voltage"], source="rak_car", display=True)["value"], 12)

    async def test_equivalent_distance_and_temperature_display(self):
        from custom_components.rak_ha.telemetry import LOCATION
        for field,canonical,kind,values in (
            (FIELDS["odometer"], 160.9344, "distance",
             (("km", "160.9344"), ("mi", "100"), ("m", "160934.4"))),
            (LOCATION["altitude"], 30.48, "distance",
             (("m", "30.48"), ("ft", "100"), ("km", "0.03048"))),
            (FIELDS["odometer"], 0.1609344, "distance",
             (("mi", "0.1"), ("m", "160.9344"))),
            (LOCATION["altitude"], 0.03048, "distance",
             (("ft", "0.1"), ("km", "0.00003048"))),
            (FIELDS["temperature"], 20.15, "temperature",
             (("°C", "20.15"), ("°F", "68.27"), ("K", "293.30"))),
            (FIELDS["outside_temperature"], -10.85, "temperature",
             (("°C", "-10.85"), ("°F", "12.47"), ("K", "262.30"))),
        ):
            for unit, raw in values:
                with self.subTest(field=field.suffix, unit=unit):
                    state = self.state(field.suffix, raw, unit=unit, measured=self.measured)
                    state.attributes.update(device_class=kind, source_packet_at=self.received.isoformat())
                    row = project(state, field, source="rak_car", display=True)
                    self.assertEqual(row["value"], canonical)
                    self.assertEqual(row["vehicle_measured_at"], self.measured.isoformat())
                    self.assertEqual(row["source_packet_at"], self.received.isoformat())
                    self.assertEqual(row["ha_observed_at"], self.received.isoformat())
                    self.assertEqual(project(state,field,source="rak_car",display=True,historical=True)["value"], canonical)
        for field,unit in ((FIELDS["odometer"],"m"), (LOCATION["altitude"],"km")):
            state = self.state(field.suffix, "0", unit=unit)
            self.assertEqual(project(state, field, source="rak_car")["quality"], "invalid")
            self.assertEqual(project(state,field,source="rak_car",display=True)["value"], 0)
            state.attributes["device_class"] = "duration"
            self.assertEqual(project(state,field,source="rak_car",display=True)["quality"], "invalid")
            state.state = "unknown"
            self.assertIsNone(project(state,field,source="rak_car",display=True)["value"])

    async def test_ordinary_readout_quality_details_do_not_change_evidence(self):
        from custom_components.rak_ha.telemetry import EXTRA
        engine = EXTRA["engine_running"]
        row = self.state("engine_running", "unknown", domain="binary_sensor", quality="unknown")
        for marker in (True, False, None, "true", 1):
            row.attributes["measurement_conflict"] = marker
            cell = project(row, engine, source="rak_car", display=True)
            self.assertEqual((cell["quality"],cell["value"]), ("unknown",None))
            self.assertEqual("measurement_conflict" in cell, marker is True)
            self.assertNotIn("measurement_conflict",project(row,engine,source="rak_car",display=True,historical=True))
        row.attributes["measurement_conflict"] = True
        self.assertNotIn("measurement_conflict",project(row,FIELDS["guard"],source="rak_car",display=True))
        self.assertNotIn("measurement_conflict",project(row,engine,display=True))
        self.assertNotIn("measurement_conflict",project(row,engine,source="rak_car"))
        row.state = "unavailable"
        self.assertNotIn("measurement_conflict",project(row,engine,source="rak_car",display=True))
        odo = self.state("odometer","12",unit="km",quality="stale",last_known=True)
        reading = project(odo,FIELDS["odometer"],source="rak_car",display=True)
        self.assertIs(reading.get("last_known"),True)
        self.assertEqual((reading["quality"], reading["value"],reading["vehicle_measured_at"]),("unverified",12,None))
        self.assertNotIn("last_known",project(odo,FIELDS["odometer"],source="rak_car"))
        self.assertNotIn("last_known",project(odo,FIELDS["odometer"],source="rak_car",display=True,historical=True))
        odo.attributes.update(quality="unverified",last_known=False)
        self.assertNotIn("last_known",project(odo,FIELDS["odometer"],source="rak_car",display=True))

    async def test_conflict_hint_uses_packet_not_arrival_or_measured_clock(self):
        from custom_components.rak_ha.telemetry import EXTRA
        engine = EXTRA["engine_running"]
        packet = self.now - timedelta(seconds=30)
        physical = packet - timedelta(seconds=7)
        row = self.state("engine_running", "unknown", domain="binary_sensor", quality="unknown",
                         observed=self.received, measured=physical)
        row.attributes.update(measurement_conflict=True, measurement_conflict_at=packet.isoformat(),
                              source_packet_at=packet.isoformat())
        reading = project(row, engine, source="rak_car", display=True)
        self.assertEqual(reading.get("measurement_conflict_at"), packet.isoformat())
        self.assertIsNone(reading["vehicle_measured_at"])
        self.assertEqual(reading["ha_observed_at"], self.received.isoformat())
        rpm = self.state("rpm", "800", unit="RPM", observed=packet + timedelta(seconds=11))
        rpm.attributes["source_packet_at"] = (packet + timedelta(seconds=10)).isoformat()
        newer = project(rpm, FIELDS["rpm"], source="rak_car", display=True)
        self.assertGreater(newer["source_packet_at"], reading["measurement_conflict_at"])
        self.assertLess(newer["ha_observed_at"], reading["ha_observed_at"])
        for attr, value in (("measurement_conflict_at", "invalid"),
                            ("measurement_conflict_at", physical.isoformat()),
                            ("source_packet_at", None), ("field_observed_at", None)):
            saved = dict(row.attributes)
            row.attributes[attr] = value
            self.assertNotIn("measurement_conflict_at", project(row, engine, source="rak_car", display=True))
            row.attributes = saved

    async def test_native_zont_ordinary_estimated_deadline(self):
        self.client.provider = "zont"
        age = self.now - timedelta(seconds=160)
        def snapshot(phase="on", mode="on", until=None):
            self.state("remote_start_phase",phase,observed=age)
            self.state("remote_start",mode,domain="binary_sensor",observed=age)
            self.state("remote_start_until",until or (self.now + timedelta(minutes=3)).isoformat(),observed=age)
            return self.telemetry.snapshot("gateway",display=True)["fields"]
        data = snapshot()
        self.assertIs(data["remote_start_until"].get("zont_active_deadline"),True)
        self.assertIsNone(data["remote_start_session"]["value"])
        self.assertIsNone(data["remote_start_phase"]["value"])
        self.assertEqual(data["remote_start_until"]["ha_observed_at"],age.isoformat())
        for fields in (snapshot("off","off"),snapshot("on","off"),snapshot(until=age.isoformat())):
            self.assertNotIn("zont_active_deadline",fields["remote_start_until"])
            self.assertIsNone(fields["remote_start_until"]["value"])
        self.client.provider = "starline"
        self.assertNotIn("zont_active_deadline",snapshot()["remote_start_until"])

    async def test_lock_projection_exposes_only_known_native_source(self):
        state=self.state("central_lock","off",domain="binary_sensor")
        for origin,assumed in (("derived_from_guard",True),("provider",False)):
            state.attributes.update(state_source=origin,assumed_state=assumed)
            row=project(state,FIELDS["central_lock"],source="rak_car",display=True)
            self.assertEqual((row.get("state_source"),row.get("assumed_state")), (origin,assumed))
            self.assertNotIn("state_source",project(state,FIELDS["central_lock"],source="rak_car"))
        state.attributes.update(state_source="untrusted extra",assumed_state=False)
        self.assertNotIn("state_source",project(state,FIELDS["central_lock"],source="rak_car",display=True))

    async def test_derived_lock_is_not_independent_for_automatic_stop(self):
        from custom_components.rak_ha.commands import automatic_source_reason
        self.state("speed", "0", unit="km/h")
        self.state("rpm", "1100", unit="RPM")
        self.state("ignition", "on", domain="binary_sensor")
        self.state("connection", "on", domain="binary_sensor")
        self.state("guard", "on", domain="binary_sensor")
        lock = self.state("central_lock", "off", domain="binary_sensor")
        for attrs, expected in (({}, None), ({"state_source":"provider","assumed_state":False}, None),
                                ({"state_source":"derived_from_guard","assumed_state":True}, "vehicle_not_locked")):
            lock.attributes.update(attrs)
            snapshot = self.telemetry.snapshot("gateway")
            self.assertEqual(automatic_source_reason(snapshot, "stop"), expected)

    async def test_bound_native_aggregate_read_only_fields(self):
        self.client.provider="zont"
        self.state("doors","on",domain="binary_sensor")
        self.state("siren","off",domain="binary_sensor")
        rows=self.telemetry.snapshot("gateway",display=True)["fields"]
        self.assertEqual((rows.get("doors",{}).get("value"),rows.get("siren",{}).get("value")),(True,False))
        self.assertIsNone(rows["driver_door"]["value"])
        self.assertNotIn("doors",self.telemetry.snapshot("gateway")["fields"])
        self.client.provider="starline"
        self.assertNotIn("siren", self.telemetry.snapshot("gateway",display=True)["fields"])
        self.rows["binary_sensor.doors"].device_id="other"
        self.assertNotIn("doors",self.telemetry.snapshot("gateway",display=True)["fields"])

    async def test_event_and_wait_during_ordinary_security_commit_do_not_close_subscription(self):
        import asyncio
        # The production session denies permissions while the security store has
        # no durable snapshot. A dirty bit is not user data; deliver nothing
        # until the same principal is authorized again.
        store = SimpleNamespace(writing=False)
        self.session.store = store
        self.state("battery_voltage", "12", unit="V")
        sub = self.subscription()
        self.session.authorization_write_pending = lambda: store.writing
        store.writing = True
        self.permitted.remove("vehicle.read")
        self.state("battery_voltage", "13", unit="V")
        sub._changed(None)
        waiting = asyncio.create_task(sub.next())
        await asyncio.sleep(.01)
        self.assertFalse(sub.closed)
        self.assertFalse(waiting.done())
        self.permitted.add("vehicle.read")
        store.writing = False
        result = await waiting
        self.assertEqual(result["fields"]["battery_voltage"]["value"], 13)
        self.assertFalse(sub.closed)

    async def test_normalized_rows_never_manufacture_command_measurement(self):
        self.state("remote_start", "on", domain="binary_sensor")
        self.state("remote_start_phase", "on")
        self.state("engine_running", "on", domain="binary_sensor")
        keys = {"binary_sensor.remote_start": "remote_start_session",
                "sensor.remote_start_phase": "remote_start_phase",
                "binary_sensor.engine_running": "engine_running"}
        for entity in keys:
            self.states[entity].attributes["source_packet_at"] = self.measured.isoformat()
        fields = self.telemetry.snapshot("gateway", display=True)["fields"]
        for key in keys.values():
            self.assertEqual(fields[key]["source_packet_at"], self.measured.isoformat())
            self.assertEqual(fields[key]["ha_observed_at"], self.received.isoformat())
            self.assertIsNone(fields[key]["vehicle_measured_at"])
        self.states["binary_sensor.engine_running"].attributes["source_packet_at"] = None
        self.assertIsNone(self.telemetry.snapshot("gateway", display=True)["fields"]["engine_running"]["source_packet_at"])

    async def test_native_location_rejects_mixed_known_and_unknown_fix_coordinates(self):
        expected = [55, 37]
        self.assertEqual([r["value"] for r in self.coords(None, None)], expected)
        self.assertEqual([r["value"] for r in self.coords(self.measured, self.measured)], expected)
        for a,b in (
                (self.measured,None), (None,self.measured), (self.measured,"malformed"),
                ("malformed","malformed"), (self.measured,self.now + timedelta(seconds=1)),
                (self.measured,self.measured+timedelta(seconds=1))):
            with self.subTest(lat=a,lon=b):
                pair=self.coords(a,b)
                self.assertEqual([r["value"] for r in pair],[None,None])
                self.assertEqual([r["quality"] for r in pair],["unavailable","unavailable"])

    async def test_native_packet_order_is_distinct_from_physical_measurement(self):
        for lat,lon,valid in (
                (None,None,True), (self.measured,self.measured,True),
                (self.measured,None,False), (None,self.measured,False),
                (self.measured,self.measured+timedelta(seconds=1),False),
                ("invalid","invalid",False),
                (self.now+timedelta(seconds=1),self.now+timedelta(seconds=1),False)):
            with self.subTest(lat=lat,lon=lon):
                self.coords(None,None)
                for suffix,stamp in (("latitude",lat),("longitude",lon)):
                    self.states["sensor."+suffix].attributes["source_packet_at"] = (
                        stamp.isoformat() if isinstance(stamp,datetime) else stamp)
                pair=self.coordinates()
                self.assertEqual([r["value"] for r in pair],[55,37] if valid else [None,None])
                self.assertEqual([r["vehicle_measured_at"] for r in pair],[None,None])
                self.assertTrue(all("source_packet_at" in r for r in pair))
                for row,sample in zip(pair,(lat,lon)):
                    expected = sample.isoformat() if isinstance(sample,datetime) and sample <= self.received else None
                    self.assertEqual(row["source_packet_at"],expected)

    async def test_native_unstamped_pair_uses_actual_receipt_not_presentation_clock(self):
        for lat,lon,valid in (
                (None,None,True), (self.now,self.now,True),
                (self.now,None,False), (None,self.now,False),
                (self.now,self.now-timedelta(seconds=1),False),
                ("invalid","invalid",False)):
            with self.subTest(lat=lat,lon=lon):
                self.coords(None,None)
                for suffix,stamp in (("latitude",lat),("longitude",lon)):
                    self.states["sensor."+suffix].attributes["field_received_at"] = (
                        stamp.isoformat() if isinstance(stamp,datetime) else stamp)
                pair=self.coordinates()
                self.assertEqual([r["value"] for r in pair],[55,37] if valid else [None,None])
                self.assertEqual([r["ha_observed_at"] for r in pair],[self.received.isoformat()]*2)
                self.assertEqual([r["vehicle_measured_at"] for r in pair],[None,None])

    async def test_equal_precise_fix_does_not_require_same_local_receipt(self):
        self.coords(self.measured,self.measured)
        self.states["sensor.latitude"].attributes["field_received_at"]=self.received.isoformat()
        self.states["sensor.longitude"].attributes["field_received_at"]=self.now.isoformat()
        pair=self.coordinates()
        self.assertEqual([r["value"] for r in pair],[55,37])
        self.assertEqual([r["vehicle_measured_at"] for r in pair],[self.measured.isoformat()]*2)

    async def test_location_delta_clears_and_restores_entire_pair(self):
        self.coords(self.measured,self.measured)
        sub = self.subscription("location")
        self.coords(self.measured+timedelta(seconds=1),None)
        sub._changed(None)
        update = await sub.next()
        self.assertEqual((update["kind"],update["sequence"]),("delta",1))
        self.assertEqual([update["fields"][k]["value"] for k in ("latitude","longitude")],[None,None])
        self.assertNotIn("engine_running",update["fields"])
        self.coords(self.measured+timedelta(seconds=1),self.measured+timedelta(seconds=1))
        sub._changed(None)
        update = await sub.next()
        self.assertEqual([update["fields"][k]["value"] for k in ("latitude","longitude")],[55,37])

    async def test_independent_fields_keep_receipts_and_explicit_unknown_clears_state(self):
        old = self.now - timedelta(minutes=5)
        self.state("battery_voltage","12.2",unit="V",observed=old,quality="stale",last_known=True)
        self.state("engine_running","off",domain="binary_sensor")
        sub = self.subscription()
        initial = sub.initial()["fields"]
        self.assertEqual(initial["battery_voltage"]["ha_observed_at"],old.isoformat())
        self.assertEqual(initial["battery_voltage"]["value"],12.2)
        self.state("engine_running","on",domain="binary_sensor",observed=self.received+timedelta(seconds=1))
        sub._changed(None)
        update=await sub.next()
        self.assertEqual(set(update["fields"]),{"engine_running"})
        self.assertTrue(update["fields"]["engine_running"]["value"])
        self.assertEqual(self.telemetry.snapshot("gateway",display=True)["fields"]["battery_voltage"],
                         initial["battery_voltage"])
        self.state("battery_voltage","unknown",unit="V",observed=old,quality="unknown")
        sub._changed(None)
        update=await sub.next()
        self.assertIsNone(update["fields"]["battery_voltage"]["value"])
        self.assertEqual(update["fields"]["battery_voltage"]["quality"],"unknown")
        self.assertNotIn("engine_running",update["fields"])

    async def test_registry_and_revocation_terminate_subscription_without_leaking_other_vehicle(self):
        self.state("battery_voltage","12.2",unit="V")
        sub=self.subscription()
        self.rows["sensor.battery_voltage"].device_id="foreign"
        sub._changed(None)
        with self.assertRaises(TelemetryUnavailable):
            await sub.next()
        self.assertTrue(sub.closed)
        self.assertIsNone(self.telemetry.snapshot("gateway",display=True)["fields"]["battery_voltage"]["value"])
        sub=self.subscription()
        self.permitted.remove("vehicle.read")
        with self.assertRaises(SessionError):
            await sub.next()
        self.assertTrue(sub.closed)

    async def test_torn_phase_does_not_invalidate_independent_engine_field(self):
        self.state("remote_start","on",domain="binary_sensor")
        self.state("remote_start_phase","off")
        self.state("engine_running","on",domain="binary_sensor")
        self.state("battery_voltage","14.1",unit="V")
        fields=self.telemetry.snapshot("gateway",display=True)["fields"]
        self.assertIsNone(fields["remote_start_session"]["value"])
        self.assertIsNone(fields["remote_start_phase"]["value"])
        self.assertTrue(fields["engine_running"]["value"])
        self.assertEqual(fields["battery_voltage"]["value"],14.1)

    async def test_source_packet_witness_separate_from_receipt_and_physical_measurement(self):
        dispatch=self.now-timedelta(seconds=10)
        before=self.now-timedelta(seconds=20)
        stale=self.state("guard","on",domain="binary_sensor",observed=self.received)
        stale.attributes["source_packet_at"]=before.isoformat()
        sub=self.subscription()
        row=sub.initial()["fields"]["guard"]
        self.assertIs(row["value"],True)
        self.assertGreater(datetime.fromisoformat(row["ha_observed_at"]),dispatch)
        self.assertLess(datetime.fromisoformat(row["source_packet_at"]),dispatch)
        self.assertIsNone(row["vehicle_measured_at"])
        # A later HA serialization of the same packet cannot turn it into
        # evidence from after dispatch. Only changed original packet time can.
        stale.last_updated=self.now+timedelta(seconds=1)
        self.assertEqual(self.telemetry.snapshot("gateway",display=True)["fields"]["guard"],row)
        actual=self.state("guard","on",domain="binary_sensor",observed=self.now-timedelta(seconds=1))
        actual.attributes["source_packet_at"]=(self.now-timedelta(seconds=2)).isoformat()
        sub._changed(None)
        update=await sub.next()
        fresh=update["fields"]["guard"]
        self.assertGreater(datetime.fromisoformat(fresh["source_packet_at"]),dispatch)
        self.assertIsNone(fresh["vehicle_measured_at"])
        self.assertEqual(fresh["ha_observed_at"],actual.attributes["field_observed_at"])
        self.assertNotIn("battery_voltage",update["fields"])
        for invalid in (None,"bad","2026-01-01T10:00:00",
                        (self.now+timedelta(seconds=5)).isoformat()):
            actual.attributes["source_packet_at"]=invalid
            unusable=self.telemetry.snapshot("gateway",display=True)["fields"]["guard"]
            self.assertIn("source_packet_at",unusable)
            self.assertIsNone(unusable["source_packet_at"])
            self.assertEqual(unusable["ha_observed_at"],fresh["ha_observed_at"])
        actual.attributes.pop("source_packet_at")
        legacy=self.telemetry.snapshot("gateway",display=True)["fields"]["guard"]
        self.assertNotIn("source_packet_at",legacy)
        self.assertNotIn("source_packet_at",project(actual,FIELDS["guard"],display=True,
                                                 source="rak_car",historical=True))

    async def test_history_keeps_recorder_order_while_live_keeps_field_observation(self):
        state=self.state("battery_voltage","12.2",unit="V")
        live=project(state,FIELDS["battery_voltage"],display=True,source="rak_car")
        history=project(state,FIELDS["battery_voltage"],display=True,source="rak_car",historical=True)
        self.assertEqual(live["ha_observed_at"],self.received.isoformat())
        self.assertEqual(history["ha_observed_at"],self.now.isoformat())
        self.assertEqual((live["value"],history["value"]),(12.2,12.2))
