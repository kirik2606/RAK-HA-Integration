"""Disposable HA route experiment; no real phone, car or production endpoint."""
import base64
import hashlib
import json
import ssl
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import time
from test_native import expect, request

import urllib.request
import urllib.error

URL = None
PRODUCTION_URL = None

def b64(data):
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")

class LabClient:
    def __init__(self, url, certificate):
        self.url = url
        self.ctx = ssl.create_default_context(cadata=certificate)
        self.ctx.minimum_version = ssl.TLSVersion.TLSv1_3
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                                 urllib.request.HTTPSHandler(context=self.ctx))
        self.rid = 0
        self.token = None
        status, data = self.post("session", {})
        assert status == 201 and data["api_version"] == 2, status
        self.token = data["session"]

    def post(self, op, body, *, headers=None, suffix=""):
        h = {"Content-Type": "application/json"}
        if self.token:
            h["X-RAK-Session"] = self.token
        h.update(headers or {})
        req = urllib.request.Request(self.url + "/" + op + suffix,
                                     data=json.dumps(body).encode(), headers=h, method="POST")
        try:
            with self.opener.open(req, timeout=35) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read())

    def call(self, op, **args):
        self.rid += 1
        status, response = self.post(op, {"id": self.rid, "op": op, **args})
        assert status == 200 and response["id"] == self.rid, (op, status)
        if op == "session.close":
            self.token = None
        return response

    def close(self):
        if self.token:
            try:
                self.call("session.close")
            except (OSError, AssertionError, ValueError):
                pass
            self.token = None

@contextmanager
def channel(certificate, qr, url=None):
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization
    cert = x509.load_pem_x509_certificate(certificate.encode("ascii"))
    public = cert.public_key().public_bytes(serialization.Encoding.DER,
                                           serialization.PublicFormat.SubjectPublicKeyInfo)
    assert b64(public) == qr["server_public_key"]
    c = LabClient(url or URL, certificate)
    try:
        yield c
    finally:
        c.close()

def test_admission(certificate, qr):
    with channel(certificate, qr, PRODUCTION_URL) as c:
        for headers in ({"Origin": "https://example.invalid"}, {"Authorization": "Bearer synthetic"},
                        {"Cookie": "synthetic=ignored"}):
            status, _ = c.post("server.info", {"id": 1, "op": "server.info"}, headers=headers)
            assert status == 400
        status, _ = c.post("server.info", {"id": 1, "op": "server.info"}, suffix="?test=1")
        assert status == 400
        status, _ = c.post("server.info", {"id": 1, "op": "server.info"},
                           headers={"X-RAK-Session": "A"*43})
        assert status == 403
        assert c.call("server.info")["ok"]
        assert not c.call("vehicle.state")["ok"]
    print("PASS: actual HTTPS rejects unauthorized headers/query/session and unauthenticated read", flush=True)

def test_route(admin, entry, menu, submit, options, ws_call, selected_label):
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    global URL, PRODUCTION_URL
    from uuid import uuid4
    own = ws_call(admin, type="rak_ha_foundation_lab/journal", source=selected_label)["result"]
    foreign = ws_call(admin, type="rak_ha_foundation_lab/journal", source="synthetic-b" if selected_label == "synthetic-a" else "synthetic-a")["result"]
    start = datetime.now(timezone.utc) - timedelta(minutes=5)
    sensor = "sensor." + selected_label.replace("-", "_") + "_speed"
    expected_speed = 0 if selected_label == "synthetic-a" else 42
    expect("POST", "/api/states/" + sensor, (200, 201), token=admin,
           body={"state": str(expected_speed + 1), "attributes": {}})
    expect("POST", "/api/states/" + sensor, (200, 201), token=admin,
           body={"state": str(expected_speed), "attributes": {"unit_of_measurement": "km/h", "synthetic_private_attribute": "never-export"}})
    time.sleep(3)  # Recorder commit interval in disposable HA is one second.
    end = datetime.now(timezone.utc)
    query = {"field": "speed", "start": start.isoformat(), "end": end.isoformat()}
    form = menu(admin, entry, "pair")
    assert form["step_id"] == "confirm"
    qr = json.loads(next(f for f in form["data_schema"] if f["name"] == "qr")["selector"]["qr_code"]["data"])
    assert qr["pairing_version"] == 2 and qr["local_url"].startswith("https://")
    certificates = ws_call(admin, type="rak_ha_foundation_lab/certificate")["result"]
    certificate = certificates["certificate"]
    production_certificate = certificates["production_certificate"]
    URL = f"https://127.0.0.1:{certificates['lab_port']}/api/rak_ha/v2"
    PRODUCTION_URL = qr["local_url"] + "/api/rak_ha/v2"
    assert PRODUCTION_URL.endswith(f":{certificates['production_port']}/api/rak_ha/v2")
    test_admission(production_certificate, qr)
    private = ec.generate_private_key(ec.SECP256R1())
    public = private.public_key().public_bytes(serialization.Encoding.DER,
                                               serialization.PublicFormat.SubjectPublicKeyInfo)
    def sign(fields):
        value = json.dumps(fields, separators=(",", ":"), ensure_ascii=True).encode("ascii")
        return b64(private.sign(value, ec.ECDSA(hashes.SHA256())))
    def login(c, client):
        challenge = c.call("auth.challenge", client_id=client)["result"]
        return c.call("auth.prove", signature=sign(["RAK-HA-auth-lab-v1",
            challenge["server_id"], client, challenge["connection_id"], challenge["nonce"]]))
    with channel(production_certificate, qr, PRODUCTION_URL) as c:
        assert c.call("server.info")["result"] == {"api_version": 2, "server_id": qr["server_id"]}
        assert not c.call("vehicle.state")["ok"]
        begin = c.call("pair.begin", invitation_id=qr["invitation_id"],
                       invitation=qr["invitation"], public_key=b64(public))["result"]
        signature = sign(["RAK-HA-pairing-lab-v1", qr["server_id"], qr["invitation_id"],
                          begin["challenge"], begin["channel"], b64(hashlib.sha256(public).digest())])
        proof = c.call("pair.prove", invitation_id=qr["invitation_id"], signature=signature)["result"]
        client = proof["client_id"]
        assert not login(c, client)["ok"]
    assert request("GET", "/api/rak_ha/v1/connect")[0] == 404
    assert request("POST", "/api/rak_ha/v2/session", body={})[0] == 403
    approved = submit(admin, form, {"code": proof["code"]}, options)
    assert approved["reason"] == "pairing_complete"
    from test_external_https import external_proxy
    with external_proxy() as (external_url, external_cert):
        external = LabClient(external_url, external_cert)
        try:
            assert login(external, client)["ok"]
            assert external.call("capabilities")["ok"]
            with channel(production_certificate, qr, PRODUCTION_URL) as local:
                assert login(local, client)["ok"]
                status, _ = external.post("capabilities", {"id": 100, "op": "capabilities"},
                                          headers={"X-RAK-Session": local.token})
                assert status == 403
                status, _ = local.post("capabilities", {"id": 100, "op": "capabilities"},
                                       headers={"X-RAK-Session": external.token})
                assert status == 403
                assert local.call("vehicle.state")["ok"]
            assert external.call("vehicle.state")["ok"]
            status, _ = external.post("capabilities", {"id": external.rid, "op": "capabilities"})
            assert status == 400  # duplicate request id closes session
        finally:
            external.close()
    print("PASS: actual trusted external HTTPS route, route-bound sessions and replay denial", flush=True)
    with channel(production_certificate, qr, PRODUCTION_URL) as c:
        assert login(c, client)["ok"]
        state = c.call("vehicle.state")["result"]["fields"]
        assert state["speed"]["value"] == expected_speed
        assert state["battery_voltage"]["value"] == 12.5
        assert state["battery_voltage"]["unit"] == "V"
        assert state["battery_voltage"]["quality"] == "unverified"
        caps = c.call("capabilities")["result"]
        assert set(caps["permissions"]) == {
            "vehicle.read", "vehicle.history", "vehicle.events", "vehicle.location",
            "command.guard_on", "command.guard_off", "command.start", "command.stop",
            "command.autolaunch_extend", "command.trunk_open", "command.search_on",
            "command.search_off", "command.heater_on", "command.heater_off",
            "command.trunk_close", "command.heater_extend", "command.preheat_on", "command.preheat_off",
            "command.fan_on", "command.fan_off", "command.video_on", "command.video_off",
            "command.comfort_on", "command.comfort_off", "command.alarm_on", "command.alarm_off",
            "command.siren_on", "command.siren_off", "command.autolaunch_combined",
            "scenario.read", "scenario.create", "scenario.delete", "scenario.control",
        } and caps["scenario_management_available"]
        assert caps["additional_action_catalog_version"] == 1
        # The legacy fixture cannot expose extra actions merely by granting permissions.
        assert caps["additional_actions"] == []
        for action in ("autolaunch_extend", "trunk_open", "search_on", "search_off", "heater_on", "heater_off"):
            assert not c.call("command.check", action=action)["result"]["available"]
            assert not c.call("command.prepare", action=action)["ok"]
        assert c.call("scenario.list")["ok"]
        assert caps["scenario_schema_version"] == 1
        catalog = c.call("scenario.schema")["result"]
        assert catalog["schema_version"] == 1
        assert {a["id"] for a in catalog["actions"] if a["available"]} == {
            "start", "stop", "guard_on", "guard_off", "notify"}
        assert {t["id"] for t in catalog["triggers"]} == {"time", "interval", "transition", "threshold"}
        assert any(f["id"] == "battery_voltage" and f["available"] and f["unit"] == "V"
                   for f in catalog["fields"])
        for action in ("guard_on", "guard_off", "notify"):
            spec = {"name": "Synthetic dynamic " + action,
                    "trigger": {"type": "time", "at": "08:00", "weekdays": [0]},
                    "conditions": None, "action": action}
            if action == "notify":
                spec["action_params"] = {"title": "Synthetic", "message": "Low battery"}
            assert not c.call("scenario.create", spec=spec)["ok"]
            result = c.call("scenario.create_dynamic", spec=spec)["result"]
            sid = result["scenario_id"]
            assert result["enabled"] is False
            assert not c.call("scenario.get", scenario_id=sid)["result"]["supported"]
            assert c.call("scenario.get_dynamic", scenario_id=sid)["result"]["spec"] == spec
            assert not c.call("scenario.enable", scenario_id=sid)["ok"]
            assert c.call("scenario.delete", scenario_id=sid, confirm=True)["ok"]
        print("PASS: dynamic catalog and five action compatibility, new native scenarios disabled", flush=True)
        # Exercise every supported sensor through the production endpoint.
        stem = selected_label.replace("-", "_")
        overrides = (
            ("sensor", "fuel_level", "35", {}, "nan", {"unit_of_measurement": "L"}),
            ("sensor", "odometer", "12345", {}, "99", {"unit_of_measurement": "unexpected"}),
            ("binary_sensor", "guard", "on", {}, "unknown", {}),
            ("binary_sensor", "central_lock", "off", {}, "unknown", {}),
            ("binary_sensor", "hood", "off", {}, "unavailable", {}),
        )
        for domain, key, raw, attrs, _, _old_attrs in overrides:
            expect("POST", "/api/states/" + domain + "." + stem + "_" + key,
                   200, token=admin, body={"state": raw, "attributes": attrs})
        expected = {
            "speed": (expected_speed, "km/h"), "rpm": (0 if selected_label == "synthetic-a" else 1200, "RPM"),
            "battery_voltage": (12.5, "V"), "fuel_level": (35, "L"),
            "temperature": (20, "°C"), "outside_temperature": (-8, "°C"),
            "engine_temperature": (80, "°C"), "odometer": (12345, "km"),
            "gsm_level": (55, "%"), "ignition": (False, None),
            "connection": (True, None), "guard": (True, None), "alarm": (False, None),
            "driver_door": (False, None), "front_pass_door": (True, None),
            "rear_left_door": (False, None), "rear_right_door": (False, None),
            "trunk": (False, None), "hood": (False, None),
            "central_lock": (False, None), "parking_brake": (True, None),
            "serial_no": ("SYNTHETIC-" + selected_label, None),
            "last_update": ("2026-01-01T07:00:00+00:00", None),
            "last_device_exchange_time": ("2026-01-01T06:59:00+00:00", None),
            "sim_vendor": ("Synthetic operator", None), "sim_balance": (-12.5, None),
            **{key: ("On" if key == "driver_seat_heating" else "Off", None)
                for key in ("driver_seat_heating", "front_pass_seat_heating",
                            "rear_left_seat_heating", "rear_right_seat_heating",
                            "front_window_heating", "rear_window_heating",
                            "mirror_heating", "wheel_heating")},
        }
        geo = {"latitude": (52 if selected_label == "synthetic-a" else 48, "°"),
               "longitude": (4, "°"), "gps": (True, None), "gnss_speed": (41, "km/h"),
               "altitude": (30, "m"), "satellites": (13, None), "azimuth": (180, "°")}
        for operation, expected_fields in (("vehicle.state", expected), ("vehicle.location", geo)):
            result = c.call(operation)["result"]
            assert set(result["fields"]) == set(expected_fields)
            assert result["safety_evidence_available"] is False
            for key, (value, unit) in expected_fields.items():
                field = result["fields"][key]
                assert field["value"] == value and field["unit"] == unit, key
                assert isinstance(field["value"], bool) == isinstance(value, bool), key
                assert field["quality"] == "unverified" and field["vehicle_measured_at"] is None, key
                assert field["ha_observed_at"], key
        for domain, key, _, _attrs, raw, attrs in overrides:
            expect("POST", "/api/states/" + domain + "." + stem + "_" + key,
                   200, token=admin, body={"state": raw, "attributes": attrs})
        print("PASS: all 41 source sensors via production read-only API", flush=True)
        phones = menu(admin, entry, "phones")
        phone = submit(admin, phones, {"client": client}, options)
        assert submit(admin, phone, {"permissions": ["vehicle_read"], "revoke": False,
                                     "confirm": True}, options)["reason"] == "phone_saved"
        assert not c.call("scenario.list")["ok"]
        assert not c.call("scenario.schema")["ok"]
        assert not c.call("vehicle.location")["ok"]
        assert c.call("session.close")["ok"]
    events = expect("GET", "/api/rak_ha/connection_logs", 200, token=admin)["events"]
    for stage, result in (("session", "created_201"), ("network_policy", "accepted"),
                          ("server.info", "ok"), ("auth.prove", "ok"),
                          ("auth.prove", "forbidden"), ("capabilities", "ok")):
        assert any(e["stage"] == stage and e["result"] == result for e in events), stage
    for secret in (qr["invitation"], qr["server_public_key"], client):
        assert secret not in json.dumps(events)
    assert all(set(e) == {"utc", "attempt", "elapsed_ms", "route", "scheme", "stage", "result"}
               for e in events)
    print("PASS: actual component endpoint pair/auth/read and scope checks; redacted connection stages", flush=True)
    with channel(certificate, qr) as c:
        assert login(c, client)["ok"]
        assert c.call("capabilities")["result"]["permissions"] == ["vehicle.read"]
        state = c.call("vehicle.state")["result"]
        fields = state["fields"]
        assert fields["speed"]["value"] == (0 if selected_label == "synthetic-a" else 42)
        assert fields["speed"]["quality"] == "unverified"
        assert fields["speed"]["vehicle_measured_at"] is None
        assert fields["ignition"]["value"] is False
        assert fields["ignition"]["quality"] == "unverified"
        assert fields["temperature"]["value"] == 20
        assert fields["fuel_level"]["quality"] == "invalid"
        assert fields["odometer"]["quality"] == "invalid"
        assert fields["guard"]["quality"] == "unknown"
        assert fields["hood"]["quality"] == "unavailable"
        assert "latitude" not in fields and "longitude" not in fields
        assert "never-export" not in json.dumps(state)
        assert not state["safety_evidence_available"]
        assert not c.call("vehicle.location")["ok"]
        assert not c.call("vehicle.history", **query)["ok"]
        assert not c.call("scenario.results", before="")["ok"]
        assert not c.call("command.status", action="start", attempt_id=own["manual"])["ok"]
        assert not c.call("command.check", action="start")["ok"]
        assert not c.call("command.prepare", action="start")["ok"]
        assert not c.call("vehicle.subscribe", scope="state")["ok"]
        assert not c.call("scenario.list")["ok"]
        phones = menu(admin, entry, "phones")
        phone = submit(admin, phones, {"client": client}, options)
        changed = submit(admin, phone, {"permissions": ["vehicle_read", "vehicle_events"],
                                         "revoke": False, "confirm": True}, options)
        assert changed["reason"] == "phone_saved"
        initial = c.call("vehicle.subscribe", scope="state")["result"]
        assert initial["kind"] == "snapshot" and initial["sequence"] == 0
        assert initial["fields"]["speed"]["value"] == expected_speed
        other = "sensor.synthetic_b_speed" if selected_label == "synthetic-a" else "sensor.synthetic_a_speed"
        expect("POST", "/api/states/" + other, (200, 201), token=admin,
               body={"state": "77", "attributes": {"unit_of_measurement": "km/h"}})
        idle = c.call("vehicle.events")["result"]
        assert idle == {"sequence": 0, "kind": "idle", "scope": "state"}
        expect("POST", "/api/states/" + sensor, (200, 201), token=admin,
               body={"state": str(expected_speed + 2), "attributes": {}})
        delta = c.call("vehicle.events")["result"]
        assert delta["sequence"] == 1 and delta["kind"] == "delta"
        assert delta["fields"]["speed"]["value"] == expected_speed + 2
        assert delta["fields"]["speed"]["unit"] == "km/h"
        assert delta["fields"]["speed"]["quality"] == "unverified"
        assert "latitude" not in delta["fields"] and "longitude" not in delta["fields"]
        assert c.call("vehicle.unsubscribe")["ok"]
        assert not c.call("vehicle.events")["ok"]
        assert not c.call("vehicle.subscribe", scope="location")["ok"]
        assert c.call("vehicle.subscribe", scope="state")["ok"]
        phones = menu(admin, entry, "phones")
        phone = submit(admin, phones, {"client": client}, options)
        changed = submit(admin, phone, {"permissions": ["vehicle_location", "vehicle_history", "vehicle_events", "scenario_read", "scenario_create", "scenario_delete", "scenario_control", "command_start"],
                                         "revoke": False, "confirm": True}, options)
        assert changed["reason"] == "phone_saved"
        assert not c.call("vehicle.state")["ok"]
        assert not c.call("vehicle.events")["ok"]  # existing state subscription lost its read grant
        location = c.call("vehicle.location")["result"]["fields"]
        assert location["latitude"]["value"] == (52 if selected_label == "synthetic-a" else 48)
        assert location["longitude"]["value"] == 4
        assert "speed" not in location and "battery_voltage" not in location
        initial = c.call("vehicle.subscribe", scope="location")["result"]
        assert "latitude" in initial["fields"] and "speed" not in initial["fields"]
        journal = c.call("scenario.results", before="")["result"]
        assert [row["attempt_id"] for row in journal["rows"]] == [own["automatic"]]
        assert not c.call("scenario.results", before=foreign["automatic"])["ok"]
        assert c.call("command.status", action="start", attempt_id=own["manual"])["result"]["status"] == "blocked"
        check = c.call("command.check", action="start")["result"]
        assert check == {"action": "start", "available": True,
                         "reason": "manual_confirmation_required", "execution_available": True}
        assert not c.call("command.check", action="stop")["ok"]
        assert not c.call("command.check", action="button.press")["ok"]
        assert c.call("capabilities")["result"]["commands_available"]
        assert not c.call("command.status", action="start", attempt_id=foreign["manual"])["ok"]
        assert not c.call("command.status", action="start", attempt_id=own["automatic"])["ok"]
        # Real native HA endpoint through explicitly delegated administrator
        # session, over the authenticated phone's experimental channel.
        assert not c.call("scenario.list")["ok"]
        assert ws_call(admin, type="rak_ha_foundation_lab/native_grant", entry_id=entry,
                       allow=True)["result"]["granted"]
        assert c.call("scenario.list")["result"]["scenarios"] == []
        spec = {"name": "Synthetic phone scenario", "trigger": {"type": "time",
                "at": "08:00", "weekdays": [0]}, "conditions": None, "action": "start"}
        created = c.call("scenario.create", spec=spec)
        assert created["ok"], "Delegated native creation failed"
        identifier = created["result"]["scenario_id"]
        key = "rak_ha_" + identifier
        native_path = "/api/config/automation/config/"
        saved = expect("GET", native_path + key, 200, token=admin)
        assert "initial_state" not in saved
        listing = c.call("scenario.list")["result"]["scenarios"]
        assert listing == [{"scenario_id": identifier, "name": spec["name"],
                            "enabled": False, "execution_available": False}]
        detail = c.call("scenario.get", scenario_id=identifier)["result"]
        assert detail["supported"] and detail["spec"] == spec
        copied = c.call("scenario.copy", scenario_id=identifier, name="Synthetic copy")
        assert copied["ok"], "Native copy failed"
        copy_id = copied["result"]["scenario_id"]
        assert copy_id != identifier and copied["result"]["enabled"] is False
        copy_key = "rak_ha_" + copy_id
        copy_config = expect("GET", native_path + copy_key, 200, token=admin)
        assert "initial_state" not in copy_config
        assert copy_config["actions"][0]["data"]["scenario_id"] == copy_id
        assert c.call("scenario.delete", scenario_id=copy_id, confirm=True)["ok"]
        expect("GET", native_path + copy_key, 404, token=admin)
        assert c.call("scenario.enable", scenario_id=identifier)["result"]["enabled"] is True
        assert c.call("scenario.disable", scenario_id=identifier)["result"]["enabled"] is False
        assert not c.call("scenario.delete", scenario_id=identifier, confirm=False)["ok"]
        unrelated = str(uuid4())
        unrelated_key = "rak_ha_" + unrelated
        expect("POST", native_path + unrelated_key, 200, token=admin,
               body={"alias": "Synthetic unrelated", "triggers": [], "conditions": [],
                     "actions": [], "mode": "single", "initial_state": False})
        assert not c.call("scenario.delete", scenario_id=unrelated, confirm=True)["ok"]
        expect("GET", native_path + unrelated_key, 200, token=admin)
        assert c.call("scenario.delete", scenario_id=identifier, confirm=True)["ok"]
        expect("GET", native_path + key, 404, token=admin)
        assert c.call("scenario.list")["result"]["scenarios"] == []
        expect("DELETE", native_path + unrelated_key, 200, token=admin)
        assert ws_call(admin, type="rak_ha_foundation_lab/native_grant", entry_id=entry,
                       allow=False)["result"]["granted"] is False
        assert not c.call("scenario.create", spec=spec)["ok"]
        print("PASS: real native scenario create/list/disable/delete, distinct grants, foreign ID denial and delegation revocation", flush=True)
        history = c.call("vehicle.history", **query)
        assert history["ok"], "Native Recorder unavailable"
        points = history["result"]["points"]
        assert any(p["value"] == expected_speed + 1 for p in points), "Recorded change missing"
        assert all(p["quality"] == "unverified" for p in points)
        assert all(p["vehicle_measured_at"] is None for p in points)
        assert "never-export" not in json.dumps(history)
        assert not c.call("vehicle.history", **{**query, "field": "sensor.other_car"})["ok"]
        assert not c.call("vehicle.history", **{**query, "start": "2020-01-01T00:00:00+00:00"})["ok"]
    with channel(production_certificate, qr, PRODUCTION_URL) as c:
        assert login(c, client)["ok"]
        assert c.call("capabilities")["result"]["scenario_management_available"]
        assert c.call("scenario.list")["result"]["scenarios"] == []
        created = c.call("scenario.create", spec=spec)["result"]
        identifier = created["scenario_id"]
        assert created["enabled"] is False
        assert c.call("scenario.get", scenario_id=identifier)["result"]["spec"] == spec
        enabled = c.call("scenario.enable", scenario_id=identifier)["result"]
        assert enabled["enabled"] is True and enabled["execution_available"] is False
        expect("POST", "/api/services/automation/reload", 200, token=admin, body={})
        assert c.call("scenario.get", scenario_id=identifier)["result"]["enabled"] is True
        assert not c.call("capabilities")["result"]["scenarios_available"]
        autonomous = menu(admin, entry, "autonomous")
        assert submit(admin, autonomous, {"allow": True, "confirm": True}, options)["type"] == "create_entry"
        assert c.call("capabilities")["result"]["scenarios_available"]
        assert c.call("scenario.get", scenario_id=identifier)["result"]["execution_available"] is True
        autonomous = menu(admin, entry, "autonomous")
        assert submit(admin, autonomous, {"allow": False, "confirm": True}, options)["type"] == "create_entry"
        assert not c.call("capabilities")["result"]["scenarios_available"]
        assert c.call("scenario.disable", scenario_id=identifier)["result"]["enabled"] is False
        expect("POST", "/api/services/automation/reload", 200, token=admin, body={})
        assert c.call("scenario.get", scenario_id=identifier)["result"]["enabled"] is False
        assert c.call("scenario.delete", scenario_id=identifier, confirm=True)["ok"]
    # Regression: source battery_voltage has no HA unit attribute.
    # All operations below create disabled native automations only.
    with channel(production_certificate, qr, PRODUCTION_URL) as c:
        assert login(c, client)["ok"]
        for field in ("battery_voltage", "outside_temperature", "engine_temperature"):
            threshold = {"name": "Synthetic unitless " + field,
                         "trigger": {"type": "threshold", "field": field,
                                     "direction": "below", "value": 11.8, "hold_seconds": 5},
                         "conditions": {"field": field, "operator": "gt", "value": -40},
                         "action": "start"}
            created = c.call("scenario.create", spec=threshold)
            assert created["ok"], "Known unitless numeric sensor rejected: " + field
            sid = created["result"]["scenario_id"]
            assert created["result"]["enabled"] is False
            detail = c.call("scenario.get", scenario_id=sid)["result"]
            assert detail["supported"] and detail["spec"] == threshold
            assert c.call("scenario.delete", scenario_id=sid, confirm=True)["ok"]
        for field in ("temperature", "odometer"):
            # Explicit Fahrenheit or invalid unit must not be interpreted
            # as a canonical Celsius/km threshold.
            bad = {"name": "Synthetic incompatible unit", "trigger": {
                "type": "threshold", "field": field, "direction": "below",
                "value": 10, "hold_seconds": 0}, "conditions": None, "action": "start"}
            assert not c.call("scenario.create", spec=bad)["ok"]
        assert c.call("scenario.list")["result"]["scenarios"] == []
    print("PASS: native unitless numeric scenarios, roundtrip, disabled creation and incompatible-unit denial", flush=True)
    # Simulate the prior 1.0.0 persisted normal admin delegation and migrate.
    # A revoked phone and a restricted active phone already exist.
    before = ws_call(admin, type="rak_ha_foundation_lab/management_migration",
                     entry_id=entry, legacy=False)["result"]
    assert before["system"] and before["accounts"] == 1
    old = ws_call(admin, type="rak_ha_foundation_lab/management_migration",
                  entry_id=entry, legacy=True)["result"]
    assert not old["system"] and old["accounts"] == 0
    assert old["clients_digest"] == before["clients_digest"]
    expect("POST", "/api/config/config_entries/entry/" + entry + "/reload", 200, token=admin)
    for _ in range(60):
        entries = expect("GET", "/api/config/config_entries/entry?domain=rak_ha", 200, token=admin)
        if any(e["entry_id"] == entry and e["state"] == "loaded" for e in entries):
            break
        time.sleep(0.5)
    else:
        raise AssertionError("Entry did not reload")
    migrated = ws_call(admin, type="rak_ha_foundation_lab/management_migration",
                       entry_id=entry, legacy=False)["result"]
    assert migrated == before, "Legacy migration changed phone permissions or duplicated system accounts"
    print("PASS: persisted legacy admin delegation migration, unchanged restricted/revoked phones", flush=True)
    # HA recreates the local HTTPS certificate on runtime reload.
    # The long-term SPKI remains pinned to the original QR in channel().
    production_certificate = ws_call(
        admin, type="rak_ha_foundation_lab/certificate")["result"]["production_certificate"]
    with channel(production_certificate, qr, PRODUCTION_URL) as c:
        assert login(c, client)["ok"]
        assert c.call("capabilities")["result"]["scenario_management_available"]
        assert c.call("scenario.list")["result"]["scenarios"] == []
        phones = menu(admin, entry, "phones")
        phone = submit(admin, phones, {"client": client}, options)
        assert submit(admin, phone, {"permissions": ["command_start"], "revoke": False,
                                     "confirm": True}, options)["reason"] == "phone_saved"
        assert not c.call("scenario.list")["ok"]
        assert not c.call("capabilities")["result"]["scenario_management_available"]
        print("PASS: real component persistent native management and per-phone revocation", flush=True)
        assert not c.call("command.prepare", action="stop")["ok"]
        assert not c.call("command.prepare", action="button.press")["ok"]
        prepared = c.call("command.prepare", action="start")["result"]
        offer = prepared["offer_id"]
        assert not c.call("command.execute", offer_id=offer, confirm=False)["ok"]
        sent = c.call("command.execute", offer_id=offer, confirm=True)["result"]
        assert sent["status"] == "sent"
        assert not c.call("command.execute", offer_id=offer, confirm=True)["ok"]
        assert c.call("command.status", action="start", attempt_id=sent["attempt_id"])["result"]["status"] == "sent"
        counts = ws_call(admin, type="rak_ha_foundation_lab/press_counts")["result"]
        assert counts == {selected_label + ":autolaunch_on": 1}
        pending = c.call("command.prepare", action="start")["result"]["offer_id"]
        phones = menu(admin, entry, "phones")
        phone = submit(admin, phones, {"client": client}, options)
        revoked = submit(admin, phone, {"permissions": [], "revoke": True, "confirm": True}, options)
        assert revoked["reason"] == "phone_saved"
        try:
            assert not c.call("command.execute", offer_id=pending, confirm=True)["ok"]
        except (EOFError, ssl.SSLError, OSError):
            pass  # The server may close a connection during a permissions write.
    with channel(production_certificate, qr, PRODUCTION_URL) as c:
        assert not login(c, client)["ok"]
    assert ws_call(admin, type="rak_ha_foundation_lab/press_counts")["result"] == {selected_label + ":autolaunch_on": 1}
    print("PASS: actual HA route, manual button exactly once, scope, confirmation, revocation", flush=True)
    from test_android_client import test_android
    test_android(admin, entry, menu, submit, options, expected_speed + 2)
    # Subsequent native execution tests retain strict typed speed evidence.
    expect("POST", "/api/states/" + sensor, (200, 201), token=admin,
           body={"state": str(expected_speed + 2), "attributes": {"unit_of_measurement": "km/h"}})
