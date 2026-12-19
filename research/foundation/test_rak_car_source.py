"""Real HA registry and HTTPS with two disposable synthetic sources."""
import hashlib
import json
import time
from datetime import datetime, timedelta, timezone
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from test_gateway import channel, b64

def test_rak_car_source(admin, legacy_entry, legacy_label):
    # Imported lazily to avoid the main script's circular module import.
    from test_foundation import start, loaded, selection, submit, menu, ws_call, expect, OPTIONS, ENTRIES
    assert start(admin, "rak_car")["type"] == "create_entry"
    source_entry = loaded(admin, "rak_car")[0]["entry_id"]
    flow = start(admin, "rak_ha")
    choices = selection(flow)
    assert len(choices) == 5
    assert all(c["label"].endswith("RAK Car Integration") for c in choices[:3])
    duplicate = next(c for c in choices if c["label"] == legacy_label + " · RAK Car Integration")
    assert submit(admin, flow, {"vehicle": duplicate["value"], "external_url": ""})["reason"] == "already_configured"
    choice = next(c for c in choices if c["label"] == "rak-only · RAK Car Integration")
    assert submit(admin, start(admin, "rak_ha"),
                  {"vehicle": choice["value"], "external_url": ""})["type"] == "create_entry"
    for _ in range(60):
        entries = [e for e in loaded(admin, "rak_ha") if e["entry_id"] != legacy_entry]
        if entries:
            entry = entries[0]["entry_id"]
            break
        time.sleep(0.5)
    else:
        raise AssertionError("RAK Car gateway entry did not load")
    assert expect("GET", "/api/diagnostics/config_entry/" + entry, 200, token=admin)["data"]["binding_available"]
    assert expect("GET", "/api/diagnostics/config_entry/" + legacy_entry, 200, token=admin)["data"]["binding_available"]
    # A refused alternative source cannot disturb the existing legacy gateway.
    assert len(loaded(admin, "rak_ha")) == 2
    titles = {e["entry_id"]: e["title"] for e in loaded(admin, "rak_ha")}
    assert titles[legacy_entry] == "My first car"
    assert titles[entry] == choice["label"]
    assert submit(admin, start(admin, "rak_ha"),
                  {"vehicle": duplicate["value"], "external_url": ""})["reason"] == "already_configured"
    form = menu(admin, entry, "pair")
    qr = json.loads(next(f for f in form["data_schema"] if f["name"] == "qr")["selector"]["qr_code"]["data"])
    certificate = ws_call(admin, type="rak_ha_foundation_lab/certificate")["result"]["production_certificate"]
    private = ec.generate_private_key(ec.SECP256R1())
    public = private.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    def sign(fields):
        value = json.dumps(fields, separators=(",", ":"), ensure_ascii=True).encode("ascii")
        return b64(private.sign(value, ec.ECDSA(hashes.SHA256())))
    url = qr["local_url"] + "/api/rak_ha/v2"
    with channel(certificate, qr, url) as c:
        begin = c.call("pair.begin", invitation_id=qr["invitation_id"],
                       invitation=qr["invitation"], public_key=b64(public))["result"]
        proof = c.call("pair.prove", invitation_id=qr["invitation_id"],
                       signature=sign(["RAK-HA-pairing-lab-v1", qr["server_id"],
                           qr["invitation_id"], begin["challenge"], begin["channel"],
                           b64(hashlib.sha256(public).digest())]))["result"]
    assert submit(admin, form, {"code": proof["code"]}, OPTIONS)["reason"] == "pairing_complete"
    with channel(certificate, qr, url) as c:
        client = proof["client_id"]
        challenge = c.call("auth.challenge", client_id=client)["result"]
        assert c.call("auth.prove", signature=sign(["RAK-HA-auth-lab-v1",
            challenge["server_id"], client, challenge["connection_id"], challenge["nonce"]]))["ok"]
        fields = c.call("vehicle.state")["result"]["fields"]
        assert fields["battery_voltage"]["value"] == 13.1
        assert fields["battery_voltage"]["quality"] == "unverified"
        assert fields["battery_voltage"]["vehicle_measured_at"] is None
        assert fields["remote_start_session"]["value"] is False
        assert fields["program_neutral"]["value"] is False
        assert fields["remote_start_readiness"]["value"] == "blocked"
        assert fields["remote_start_reason"]["value"] == "program_neutral_required"
        assert fields["remote_start_remaining_seconds"]["value"] == 0
        assert "remote_start" not in fields  # preserve legacy non-StarLine behavior
        assert "remote_start_remaining_minutes" not in fields  # other bound vehicle only
        assert "remote_start_until" not in fields
        # A separate engine transition must reach the client even when RPM has not changed.
        engine_path = "/api/states/binary_sensor.rak_car_rak_only_engine_running"
        engine = expect("GET", engine_path, 200, token=admin)
        assert fields["engine_running"]["value"] is False
        rpm_before = fields["rpm"]
        attrs = {**engine["attributes"], "field_observed_at": datetime.now(timezone.utc).isoformat()}
        expect("POST", engine_path, 200, token=admin, body={"state": "on", "attributes": attrs})
        updated = c.call("vehicle.state")["result"]["fields"]
        assert updated["engine_running"]["value"] is True
        assert updated["engine_running"]["ha_observed_at"] == attrs["field_observed_at"]
        assert updated["rpm"] == rpm_before
        fields = updated
        assert c.call("capabilities")["result"]["sensor_catalog_version"] == 1
        extended = c.call("vehicle.state_extended")["result"]
        assert extended["sensor_catalog_version"] == 1
        assert extended["fields"] == fields
        extras = {r["id"]: r for r in extended["sensors"]}
        custom = "custom_" + "a" * 32
        assert set(extras) == {"future_metric", "heater_state", "gps_satellites", "battery_percent_new", "sim2_balance", custom}, set(extras)
        assert extras[custom]["value"] == 25
        assert extras[custom]["unit"] == "L"
        assert extras[custom]["name"] == "Free fuel capacity"
        assert extras[custom]["quality"] == "unverified"
        assert custom not in fields
        assert "custom_" + "b" * 32 not in extras
        custom_path = "/api/states/sensor.rak_custom_" + "a" * 32
        custom_state = expect("GET", custom_path, 200, token=admin)
        assert datetime.fromisoformat(extras[custom]["ha_observed_at"]) == datetime.fromisoformat(custom_state["last_updated"])
        expect("POST", custom_path, 200, token=admin, body={"state": "20", "attributes": {"unit_of_measurement": "L"}})
        assert next(row for row in c.call("vehicle.state_extended")["result"]["sensors"] if row["id"] == custom)["value"] == 20
        expect("POST", custom_path, 200, token=admin, body={"state": "unavailable", "attributes": {"unit_of_measurement": "L"}})
        unavailable = next(row for row in c.call("vehicle.state_extended")["result"]["sensors"] if row["id"] == custom)
        assert unavailable["value"] is None and unavailable["quality"] == "unavailable"
        expect("POST", custom_path, 200, token=admin, body={"state": "25", "attributes": {"unit_of_measurement": "L"}})
        assert extras["future_metric"]["value"] == 42
        extra_state = expect("GET", "/api/states/sensor.rak_car_rak_only_future_metric", 200, token=admin)
        assert datetime.fromisoformat(extras["future_metric"]["ha_observed_at"]) == datetime.fromisoformat(extra_state["attributes"]["field_observed_at"])
        assert extras["heater_state"]["value"] == "Off"
        assert extras["battery_percent_new"]["unit"] == "%"
        assert extras["sim2_balance"]["value"] == -12.5
        assert all(r["category"] == "other" and r["vehicle_measured_at"] is None for r in extras.values())
        assert "synthetic-never-export" not in json.dumps(extended)
        assert not c.call("vehicle.history", field="future_metric",
                          start=(datetime.now(timezone.utc)-timedelta(minutes=1)).isoformat(),
                          end=datetime.now(timezone.utc).isoformat())["ok"]
        entity = "sensor.rak_car_rak_only_battery_voltage"
        ha_state = expect("GET", "/api/states/" + entity, 200, token=admin)
        receipt = ha_state["attributes"]["field_observed_at"]
        assert datetime.fromisoformat(fields["battery_voltage"]["ha_observed_at"]) == datetime.fromisoformat(receipt)
        assert c.call("vehicle.subscribe", scope="state")["ok"]
        # Updating unrelated HA attributes must not fabricate a new receipt
        # or a mobile event that could falsely confirm a command.
        expect("POST", "/api/states/" + entity, 200, token=admin,
               body={"state": "13.1", "attributes": {**ha_state["attributes"], "synthetic_label": "changed"}})
        assert c.call("vehicle.events")["result"]["kind"] == "idle"
        unchanged = c.call("vehicle.state")["result"]["fields"]["battery_voltage"]
        assert unchanged == fields["battery_voltage"]
        # A new receipt with the same value is a real observation.
        newer = datetime.now(timezone.utc).isoformat()
        expect("POST", "/api/states/" + entity, 200, token=admin,
               body={"state": "13.1", "attributes": {**ha_state["attributes"], "field_observed_at": newer}})
        receipt_delta = c.call("vehicle.events")["result"]
        assert receipt_delta["kind"] == "delta"
        assert receipt_delta["fields"]["battery_voltage"]["ha_observed_at"] == newer
        assert receipt_delta["fields"]["battery_voltage"]["value"] == 13.1
        stale = {"unit_of_measurement": "V", "quality": "stale", "last_known": True,
                 "field_observed_at": (datetime.now(timezone.utc)-timedelta(seconds=150)).isoformat(),
                 "vehicle_measured_at": None}
        expect("POST", "/api/states/" + entity, 200, token=admin,
               body={"state": "13.1", "attributes": stale})
        expect("POST", "/api/states/sensor.rak_car_rak_only_future_metric", 200, token=admin,
               body={"state": "42", "attributes": {k:v for k,v in stale.items() if k != "unit_of_measurement"}})
        extras = {r["id"]: r for r in c.call("vehicle.state_extended")["result"]["sensors"]}
        assert extras["future_metric"]["quality"] == "unverified"
        assert extras["future_metric"]["value"] == 42
        assert "last_known_value" not in extras["future_metric"]
        display_battery = c.call("vehicle.state_extended")["result"]["fields"]["battery_voltage"]
        assert display_battery["value"] == 13.1 and display_battery["quality"] == "unverified"
        assert "last_known_value" not in display_battery
        delta = c.call("vehicle.events")["result"]
        assert delta["fields"]["battery_voltage"]["value"] == 13.1
        assert delta["fields"]["battery_voltage"]["ha_observed_at"] == stale["field_observed_at"]
        assert c.call("vehicle.state")["result"]["fields"]["battery_voltage"]["quality"] == "unverified"

        # Real gateway registry and event projection, synthetic source only.
        # The timer can tick without a new vehicle measurement timestamp.
        session_path = "/api/states/binary_sensor.rak_car_rak_only_remote_start"
        seconds_path = "/api/states/sensor.rak_car_rak_only_remote_start_remaining_seconds"
        base_session = expect("GET", session_path, 200, token=admin)["attributes"]
        base_seconds = expect("GET", seconds_path, 200, token=admin)["attributes"]
        observed = datetime.now(timezone.utc).isoformat()
        expect("POST", session_path, 200, token=admin,
               body={"state": "on", "attributes": {**base_session, "field_observed_at": observed}})
        expect("POST", seconds_path, 200, token=admin,
               body={"state": "520", "attributes": {**base_seconds, "field_observed_at": observed}})
        autostart = c.call("vehicle.events")["result"]
        assert autostart["kind"] == "delta"
        assert autostart["fields"]["remote_start_session"]["value"] is True
        assert autostart["fields"]["remote_start_remaining_seconds"]["value"] == 520
        assert "engine_running" not in autostart["fields"]
        assert "rpm" not in autostart["fields"]
        observed = datetime.now(timezone.utc).isoformat()
        expect("POST", seconds_path, 200, token=admin,
               body={"state": "496", "attributes": {**base_seconds, "field_observed_at": observed}})
        tick = c.call("vehicle.events")["result"]
        assert tick["sequence"] == autostart["sequence"] + 1
        assert tick["fields"] == {"remote_start_remaining_seconds": {
            "value": 496, "unit": "s", "quality": "unverified",
            "ha_observed_at": observed, "vehicle_measured_at": None}}
        # Cache publication or unrelated HA attributes do not renew it.
        expect("POST", seconds_path, 200, token=admin,
               body={"state": "496", "attributes": {**base_seconds, "field_observed_at": observed,
                                                      "synthetic_other": True}})
        assert c.call("vehicle.events")["result"]["kind"] == "idle"
        expect("POST", seconds_path, 200, token=admin,
               body={"state": "496", "attributes": {**base_seconds, "field_observed_at": observed,
                                                      "quality": "stale", "last_known": True}})
        stale_timer = c.call("vehicle.events")["result"]["fields"]["remote_start_remaining_seconds"]
        assert stale_timer["ha_observed_at"] == observed and stale_timer["quality"] == "stale"
        expect("POST", seconds_path, 200, token=admin,
               body={"state": "unavailable", "attributes": {**base_seconds, "field_observed_at": observed}})
        unavailable_timer = c.call("vehicle.events")["result"]["fields"]["remote_start_remaining_seconds"]
        assert unavailable_timer["value"] is None and unavailable_timer["quality"] == "unavailable"
        assert c.call("vehicle.state")["result"]["fields"]["remote_start_remaining_seconds"] == unavailable_timer
        assert not c.call("vehicle.history", field="remote_start_remaining_seconds",
                          start=(datetime.now(timezone.utc)-timedelta(minutes=1)).isoformat(),
                          end=datetime.now(timezone.utc).isoformat())["ok"]

        spec = {"name": "Synthetic RAK Car", "trigger": {"type": "time", "at": "08:00", "weekdays": [0]},
                "conditions": {"field": "battery_voltage", "operator": "gt", "value": 12},
                "action": "guard_on"}
        created = c.call("scenario.create_dynamic", spec=spec)["result"]
        assert created["enabled"] is False
        assert c.call("scenario.get_dynamic", scenario_id=created["scenario_id"])["result"]["spec"] == spec
        assert c.call("scenario.delete", scenario_id=created["scenario_id"], confirm=True)["ok"]
        before = ws_call(admin, type="rak_ha_foundation_lab/press_counts")["result"]
        assert c.call("command.check", action="start")["result"]["available"]
        offer = c.call("command.prepare", action="start")["result"]["offer_id"]
        assert c.call("command.execute", offer_id=offer, confirm=True)["result"]["status"] == "sent"
        assert not c.call("command.execute", offer_id=offer, confirm=True)["ok"]
        after = ws_call(admin, type="rak_ha_foundation_lab/press_counts")["result"]
        assert after == {**before, "rak-only:autolaunch_on": 1}
        caps = c.call("capabilities")["result"]
        assert caps["additional_action_catalog_version"] == 1
        assert caps["additional_actions"] == [
            {"id": "autolaunch_extend", "available": False},
            {"id": "trunk_open", "available": True},
        ], caps["additional_actions"]
        assert not c.call("command.prepare", action="autolaunch_extend")["ok"]
        assert not c.call("command.prepare", action="search_off")["ok"]
        # The same registered button remains present as engine evidence changes.
        rpm_path = "/api/states/sensor.rak_car_rak_only_rpm"
        rpm = expect("GET", rpm_path, 200, token=admin)
        expect("POST", rpm_path, 200, token=admin, body={"state": "850", "attributes": rpm["attributes"]})
        assert c.call("command.check", action="autolaunch_extend")["result"]["available"]
        offer = c.call("command.prepare", action="autolaunch_extend")["result"]["offer_id"]
        expect("POST", rpm_path, 200, token=admin, body={"state": "0", "attributes": rpm["attributes"]})
        assert not c.call("command.execute", offer_id=offer, confirm=True)["ok"]
        assert ws_call(admin, type="rak_ha_foundation_lab/press_counts")["result"] == after
        expect("POST", rpm_path, 200, token=admin, body={"state": "850", "attributes": rpm["attributes"]})
        offer = c.call("command.prepare", action="autolaunch_extend")["result"]["offer_id"]
        assert c.call("command.execute", offer_id=offer, confirm=True)["result"]["status"] == "sent"
        assert not c.call("command.execute", offer_id=offer, confirm=True)["ok"]
        assert ws_call(admin, type="rak_ha_foundation_lab/press_counts")["result"] == {
            **after, "rak-only:gateway_extension": 1}
        expect("POST", rpm_path, 200, token=admin, body={"state": "0", "attributes": rpm["attributes"]})
        assert c.call("capabilities")["result"]["vehicle_refresh_available"] is True
        stable_fields = c.call("vehicle.state")["result"]["fields"]
        before_refresh = ws_call(admin, type="rak_ha_foundation_lab/press_counts")["result"]
        assert c.call("vehicle.refresh")["result"] == {"status": "accepted"}
        assert c.call("vehicle.refresh")["result"] == {"status": "deferred"}
        assert c.call("vehicle.state")["result"]["fields"] == stable_fields
        assert ws_call(admin, type="rak_ha_foundation_lab/press_counts")["result"] == {
            **before_refresh, "rak-only:telemetry_refresh": 1}
        print("PASS: exact scoped telemetry refresh, one adapter call and no fake freshness", flush=True)
    expect("DELETE", ENTRIES + "/" + source_entry, 200, token=admin)
    assert not expect("GET", "/api/diagnostics/config_entry/" + entry, 200, token=admin)["data"]["binding_available"]
    assert expect("GET", "/api/diagnostics/config_entry/" + legacy_entry, 200, token=admin)["data"]["binding_available"]
    expect("DELETE", ENTRIES + "/" + entry, 200, token=admin)
    print("PASS: real HA dual-source selection, collision denial, HTTPS pairing, stale delta, one synthetic command and no fallback", flush=True)
