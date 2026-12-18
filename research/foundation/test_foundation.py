"""Run only on a fresh isolated CI HA. No vehicle or phone connection."""
import sys
import os
import json
import subprocess
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "native_automation"))
from test_native import await_startup, create_owner, expect, make_nonadmin, request, ws_call, await_entity, current_entity
from test_gateway import test_route

FLOW = "/api/config/config_entries/flow"
OPTIONS = "/api/config/config_entries/options/flow"
ENTRIES = "/api/config/config_entries/entry"


def start(token, handler, path=FLOW):
    return expect("POST", path, 200, token=token, body={"handler": handler})


def submit(token, flow, data, path=FLOW):
    return expect("POST", path + "/" + flow["flow_id"], 200, token=token, body=data)


def loaded(token, domain):
    for _ in range(60):
        entries = expect("GET", ENTRIES + "?domain=" + domain, 200, token=token)
        found = [e for e in entries if e.get("state") == "loaded"]
        if found:
            return found
        time.sleep(0.5)
    raise AssertionError("Entry did not load")


def selection(form):
    return next(field for field in form["data_schema"] if field["name"] == "vehicle")["selector"]["select"]["options"]


CONTAINER = "rak-ha-foundation-lab"


def container_python(code):
    result = subprocess.run(["docker", "exec", CONTAINER, "python", "-c", code],
                            check=True, capture_output=True, text=True, timeout=30)
    return result.stdout.strip()


def security_digest():
    return container_python(
        "from pathlib import Path; import json, hashlib, stat; "
        "p=Path('/config/.storage/rak_ha.security'); raw=p.read_bytes(); "
        "d=json.loads(raw); assert d['version']==1; "
        "assert d['data']['clients']=={}; "
        "assert stat.S_IMODE(p.stat().st_mode)&0o077==0; "
        "print(hashlib.sha256(raw).hexdigest())"
    )


def await_restart(token):
    for _ in range(120):
        try:
            status, _ = request("GET", "/api/config", token=token)
            if status == 200:
                return
        except (OSError, TimeoutError):
            pass
        time.sleep(2)
    raise AssertionError("HA restart did not finish")


def test_security_store(admin, entry):
    initial = security_digest()
    assert len(initial) == 64
    expect("POST", ENTRIES + "/" + entry + "/reload", 200, token=admin)
    loaded(admin, "rak_ha")
    assert security_digest() == initial, "Identity changed on entry reload"
    subprocess.run(["docker", "restart", CONTAINER], check=True,
                   capture_output=True, timeout=60)
    await_restart(admin)
    loaded(admin, "rak_ha")
    loaded(admin, "prizrak")  # Source setup can complete after the gateway.
    diag = expect("GET", "/api/diagnostics/config_entry/" + entry, 200, token=admin)
    assert diag["data"]["binding_available"], "Vehicle binding unavailable after HA restart"
    assert security_digest() == initial, "Identity changed on HA restart"
    print("PASS: private security store, empty permissions, identity preserved on reload and restart", flush=True)


def test_interrupted_store(admin, entry):
    # Only the disposable container: simulate interruption after a marker.
    container_python(
        "from pathlib import Path; "
        "p=Path('/config/.storage/rak_ha.execution.pending'); "
        "p.write_bytes(b'synthetic interrupted write'); p.chmod(0o600)"
    )
    status, _ = request("POST", ENTRIES + "/" + entry + "/reload", token=admin)
    assert status in (200, 400, 500, 503)
    for _ in range(30):
        entries = expect("GET", ENTRIES + "?domain=rak_ha", 200, token=admin)
        if any(e["entry_id"] == entry and e.get("state") in ("setup_error", "setup_retry") for e in entries):
            break
        time.sleep(0.5)
    else:
        raise AssertionError("Interrupted execution store did not block setup")
    assert container_python(
        "from pathlib import Path; "
        "print(Path('/config/.storage/rak_ha.execution.pending').exists())"
    ) == "True"
    # Synthetic recovery by the test operator only, not the integration.
    container_python("from pathlib import Path; Path('/config/.storage/rak_ha.execution.pending').unlink()")
    expect("POST", ENTRIES + "/" + entry + "/reload", 200, token=admin)
    loaded(admin, "rak_ha")
    print("PASS: incomplete store transaction blocks reload until explicit test recovery", flush=True)


def test_package_reinstall(admin, entry):
    """Replace component files from a verified CI ZIP in a disposable HA."""
    package = os.environ.get("RAK_TEST_PACKAGE")
    if not package:
        return
    archive = Path(package).resolve(strict=True)
    # The container name/image are fixed to the isolated workflow.
    # No operation against a user's HA, and no integration-driven restart.
    digest_code = (
        "from pathlib import Path; import hashlib,json; "
        "base=Path('/config'); "
        "names=['.storage/rak_ha.security','.storage/rak_ha.execution',"
        "'.storage/rak_ha.scenario_ownership','.storage/rak_ha.security.identity',"
        "'.storage/rak_ha.execution.identity','.storage/rak_ha.scenario_ownership.identity',"
        "'automations.yaml']; "
        "print(json.dumps({n:hashlib.sha256((base/n).read_bytes()).hexdigest() for n in names},sort_keys=True))"
    )
    before = container_python(digest_code)
    assert container_python(
        "from pathlib import Path; import json; b=Path('/config/.storage'); "
        "s=json.loads((b/'rak_ha.security').read_bytes())['data']; "
        "e=json.loads((b/'rak_ha.execution').read_bytes())['data']; "
        "o=json.loads((b/'rak_ha.scenario_ownership').read_bytes())['data']; "
        "print(bool(s['clients']) and bool(e['vehicles']) and bool(o['scenarios']))"
    ) == "True"
    subprocess.run(["docker", "stop", CONTAINER], check=True, capture_output=True, timeout=60)
    # An offline helper container replaces only code. Never mounts or writes
    # to any live HA data directory except the disposable test volume.
    extract = (
        "from pathlib import Path; import shutil,zipfile; "
        "base=Path('/config'); target=base/'custom_components/rak_ha'; "
        "assert target.is_dir() and not target.is_symlink(); "
        "z=zipfile.ZipFile('/tmp/rak_ha.zip'); "
        "assert z.testzip() is None; "
        "assert all(n.startswith('custom_components/rak_ha/') and '..' not in Path(n).parts "
        "and not n.endswith('/') for n in z.namelist()); "
        "shutil.rmtree(target); z.extractall(base); z.close()"
    )
    subprocess.run(["docker", "run", "--rm", "--network", "none",
                    "--volumes-from", CONTAINER, "-v", str(archive)+":/tmp/rak_ha.zip:ro",
                    "--entrypoint", "python",
                    "ghcr.io/home-assistant/home-assistant:2026.12.0", "-c", extract],
                   check=True, capture_output=True, timeout=60)
    subprocess.run(["docker", "start", CONTAINER], check=True, capture_output=True, timeout=60)
    await_restart(admin)
    loaded(admin, "rak_ha")
    loaded(admin, "prizrak")
    assert container_python(digest_code) == before, "Stored data changed on package replacement"
    assert ws_call(admin, type="rak_ha_foundation_lab/ledger", operation="verify")["success"]
    diag = expect("GET", "/api/diagnostics/config_entry/" + entry, 200, token=admin)
    assert diag["data"]["binding_available"]
    assert diag["data"]["api_available"]
    print("PASS: verified ZIP reinstall preserves populated private stores, identity, revocations and limits", flush=True)


def test_corrupt_store(admin, entry):
    # Modify only the isolated test container, preserving the original in memory.
    container_python(
        "from pathlib import Path; "
        "p=Path('/config/.storage/rak_ha.security'); "
        "p.write_bytes(b'{broken synthetic file'); "
        "print('corrupted')"
    )
    status, _ = request("POST", ENTRIES + "/" + entry + "/reload", token=admin)
    assert status in (200, 400, 500, 503)
    for _ in range(30):
        entries = expect("GET", ENTRIES + "?domain=rak_ha", 200, token=admin)
        if any(e["entry_id"] == entry and e.get("state") in ("setup_error", "setup_retry") for e in entries):
            break
        time.sleep(0.5)
    else:
        raise AssertionError("Corrupt security state did not block entry setup")
    assert container_python(
        "from pathlib import Path; "
        "print(Path('/config/.storage/rak_ha.security').read_bytes()==b'{broken synthetic file')"
    ) == "True", "Corrupt security state was overwritten"
    print("PASS: corrupt security store blocks setup without replacement", flush=True)


def menu(admin, entry, step):
    flow = start(admin, entry, OPTIONS)
    assert flow["type"] == "menu"
    return submit(admin, flow, {"next_step_id": step}, OPTIONS)


def test_native_pairing_ui(admin, ordinary, entry):
    expect("POST", OPTIONS, (401, 403), token=ordinary, body={"handler": entry})
    empty = menu(admin, entry, "phones")
    assert empty["type"] == "abort" and empty["reason"] == "no_phones"
    form = menu(admin, entry, "pair")
    assert form["step_id"] == "confirm"
    fields = {f["name"]: f for f in form["data_schema"]}
    qr_text = fields["qr"]["selector"]["qr_code"]["data"]
    assert form["description_placeholders"]["invitation_text"] == qr_text
    assert "invitation_text" not in fields
    qr = json.loads(qr_text)
    expect("GET", OPTIONS + "/" + form["flow_id"], (401, 403), token=ordinary)
    expect("POST", OPTIONS + "/" + form["flow_id"], (401, 403), token=ordinary,
           body={"code": "000000"})
    rejected = submit(admin, form, {"code": "000000"}, OPTIONS)
    assert rejected["errors"]["code"] == "pairing_not_verified"
    proof = ws_call(admin, type="rak_ha_foundation_lab/prove",
                    invitation_id=qr["invitation_id"], invitation=qr["invitation"],
                    server_id=qr["server_id"])
    assert proof["success"], "Synthetic proof failed"
    code = proof["result"]["code"]
    approved = submit(admin, rejected, {"code": code}, OPTIONS)
    assert approved["type"] == "abort" and approved["reason"] == "pairing_complete"
    phones = menu(admin, entry, "phones")
    fields = {f["name"]: f for f in phones["data_schema"]}
    choices = fields["client"]["selector"]["select"]["options"]
    assert len(choices) == 1
    client = choices[0]["value"]
    phone = submit(admin, phones, {"client": client}, OPTIONS)
    permissions = next(f for f in phone["data_schema"] if f["name"] == "permissions")
    assert set(permissions["default"]) == {
        "vehicle_read", "vehicle_history", "vehicle_events", "vehicle_location",
        "command_guard_on", "command_guard_off", "command_start", "command_stop",
        "command_autolaunch_extend", "command_trunk_open", "command_search_on",
        "command_search_off", "command_heater_on", "command_heater_off",
        "command_trunk_close", "command_heater_extend", "command_preheat_on", "command_preheat_off",
        "command_fan_on", "command_fan_off", "command_video_on", "command_video_off",
        "command_comfort_on", "command_comfort_off", "command_alarm_on", "command_alarm_off",
        "command_siren_on", "command_siren_off", "command_autolaunch_combined",
        "scenario_read", "scenario_create", "scenario_delete", "scenario_control",
    }
    changed = submit(admin, phone, {"permissions": ["vehicle_read", "vehicle_history"],
                                    "revoke": False, "confirm": True}, OPTIONS)
    assert changed["reason"] == "phone_saved"
    assert container_python(
        "from pathlib import Path; import json; "
        "d=json.loads(Path('/config/.storage/rak_ha.security').read_bytes()); "
        "c=next(iter(d['data']['clients'].values())); "
        "print(set(c['permissions'])=={'vehicle.read','vehicle.history'} and not c['revoked'])"
    ) == "True"
    expect("POST", ENTRIES + "/" + entry + "/reload", 200, token=admin)
    loaded(admin, "rak_ha")
    phones = menu(admin, entry, "phones")
    phone = submit(admin, phones, {"client": client}, OPTIONS)
    # A legacy/restricted grant remains unchanged after reload. Explicit
    # administrator approval upgrades only the additional manual permissions.
    saved = next(f for f in phone["data_schema"] if f["name"] == "permissions")
    assert set(saved["default"]) == {"vehicle_read", "vehicle_history"}
    upgraded = submit(admin, phone, {"permissions": ["vehicle_read", "vehicle_history"],
                                     "grant_extra": True, "revoke": False, "confirm": True}, OPTIONS)
    assert upgraded["reason"] == "phone_saved"
    assert container_python(
        "from pathlib import Path; import json; "
        "d=json.loads(Path('/config/.storage/rak_ha.security').read_bytes()); "
        "c=next(iter(d['data']['clients'].values())); "
        "print(set(c['permissions'])==set(['vehicle.read','vehicle.history','command.autolaunch_extend','command.trunk_open','command.search_on','command.search_off','command.heater_on','command.heater_off','command.trunk_close','command.heater_extend','command.preheat_on','command.preheat_off','command.fan_on','command.fan_off','command.video_on','command.video_off','command.comfort_on','command.comfort_off','command.alarm_on','command.alarm_off','command.siren_on','command.siren_off','command.autolaunch_combined']) and not c['revoked'])"
    ) == "True"
    phones = menu(admin, entry, "phones")
    phone = submit(admin, phones, {"client": client}, OPTIONS)
    blocked = submit(admin, phone, {"permissions": [], "revoke": True, "confirm": False}, OPTIONS)
    assert blocked["errors"]["confirm"] == "confirmation_required"
    revoked = submit(admin, blocked, {"permissions": [], "revoke": True, "confirm": True}, OPTIONS)
    assert revoked["reason"] == "phone_saved"
    assert menu(admin, entry, "phones")["reason"] == "no_phones"
    assert container_python(
        "from pathlib import Path; import json; "
        "d=json.loads(Path('/config/.storage/rak_ha.security').read_bytes()); "
        "print(next(iter(d['data']['clients'].values()))['revoked'] is True)"
    ) == "True"
    print("PASS: native administrator QR, proof/approval, persisted permissions, reload and revocation", flush=True)


def test_compiled_native(admin, ordinary):
    denied = ws_call(ordinary, type="rak_ha_foundation_lab/native_compile")
    assert not denied["success"]
    compiled = ws_call(admin, type="rak_ha_foundation_lab/native_compile")
    assert compiled["success"]
    config = compiled["result"]
    key = config.pop("id")
    path = "/api/config/automation/config/" + key
    expect("POST", path, 200, token=admin, body=config)
    await_entity(admin, key, present=True)
    saved = expect("GET", path, 200, token=admin)
    assert saved["actions"] == config["actions"]
    assert saved["triggers"] == config["triggers"]
    assert saved["initial_state"] is False
    services = expect("GET", "/api/services", 200, token=admin)
    assert any(item["domain"] == "rak_ha" and "execute_scenario" in item["services"] for item in services)
    # The actual service must reject direct invocation even with an admin.
    expect("POST", "/api/services/rak_ha/execute_scenario", (400, 500), token=admin,
           body={"scenario_id": key.removeprefix("rak_ha_"), "operation": "start"})
    saved["id"] = key
    def ownership(op):
        return ws_call(admin, type="rak_ha_foundation_lab/ownership", operation=op, config=saved)
    assert ownership("check")["result"]["owns"] is False
    assert ownership("ack")["result"]["owns"] is True
    # An identical POST may be a no-op. Test actual Core restart instead.
    entity = current_entity(admin, key)["entity_id"]
    expect("POST", "/api/services/automation/turn_on", 200, token=admin,
           body={"entity_id": entity})
    assert current_entity(admin, key)["state"] == "on"
    subprocess.run(["docker", "restart", CONTAINER], check=True,
                   capture_output=True, timeout=60)
    await_restart(admin)
    loaded(admin, "rak_ha")
    loaded(admin, "prizrak")
    await_entity(admin, key, present=True)
    assert ownership("check")["result"]["owns"] is True
    # Test the normal restore-state path with a genuine HA administrator
    # edit, not an automatic config update made by the integration.
    admin_edit = dict(config)
    admin_edit.pop("initial_state")
    admin_edit["alias"] = "Synthetic native admin edit"
    expect("POST", path, 200, token=admin, body=admin_edit)
    await_entity(admin, key, present=True)
    saved = expect("GET", path, 200, token=admin)
    assert "initial_state" not in saved
    assert ownership("check")["result"]["owns"] is True
    entity = current_entity(admin, key)["entity_id"]
    expect("POST", "/api/services/automation/turn_on", 200, token=admin,
           body={"entity_id": entity})
    assert current_entity(admin, key)["state"] == "on"
    # Change alias so native reload cannot be optimized as a no-op.
    admin_edit["alias"] = "Synthetic native admin edit enabled"
    expect("POST", path, 200, token=admin, body=admin_edit)
    for _ in range(60):
        state = current_entity(admin, key)
        if state and state["state"] == "on" and state["attributes"].get("friendly_name") == admin_edit["alias"]:
            break
        time.sleep(0.5)
    else:
        raise AssertionError("Native reload did not preserve enabled state")
    entity = state["entity_id"]
    expect("POST", "/api/services/automation/turn_off", 200, token=admin,
           body={"entity_id": entity})
    admin_edit["alias"] = "Synthetic native admin edit disabled"
    expect("POST", path, 200, token=admin, body=admin_edit)
    await_entity(admin, key, present=True)
    saved = expect("GET", path, 200, token=admin)
    assert saved["alias"] == admin_edit["alias"]
    assert ownership("check")["result"]["owns"] is True
    print("PASS: native administrator edit without initial_state preserves on/off on targeted reload", flush=True)
    # Delete directly in HA, not through the phone adapter. The registry
    # observer must deny and persist ownership revocation independently.
    expect("DELETE", path, 200, token=admin)
    await_entity(admin, key, present=False)
    assert ownership("check")["result"]["owns"] is False
    identifier = key.removeprefix("rak_ha_")
    for _ in range(30):
        persisted = container_python(
            "from pathlib import Path; import json; "
            "d=json.loads(Path('/config/.storage/rak_ha.scenario_ownership').read_bytes()); "
            "print(d['data']['scenarios'][" + repr(identifier) + "]['status'])")
        if persisted == "revoked":
            break
        time.sleep(0.2)
    else:
        raise AssertionError("Native deletion tombstone was not persisted")
    print("PASS: direct HA deletion persists ownership revocation", flush=True)
    # Native upsert can recreate the ID, but the tombstone is not restored.
    expect("POST", path, 200, token=admin, body=config)
    await_entity(admin, key, present=True)
    assert ownership("check")["result"]["owns"] is False
    assert not ownership("ack")["success"]
    expect("DELETE", path, 200, token=admin)
    await_entity(admin, key, present=False)
    print("PASS: compiled native HA config, disabled creation, native enable, initial_state reload behavior and delete", flush=True)


def test_native_autonomous_start(admin, entry, label):
    """Real HA numeric-state trigger, synthetic button only. No forced run."""
    grant = menu(admin, entry, "autonomous")
    assert submit(admin, grant, {"allow": True, "confirm": True}, OPTIONS)["type"] == "create_entry"
    compiled = ws_call(admin, type="rak_ha_foundation_lab/native_compile")["result"]
    key = compiled["id"]
    path = "/api/config/automation/config/" + key
    rpm = "sensor." + label.replace("-", "_") + "_rpm"
    speed = "sensor." + label.replace("-", "_") + "_speed"
    def set_sensor(entity, value, unit):
        expect("POST", "/api/states/" + entity, 200, token=admin,
               body={"state": str(value), "attributes": {"unit_of_measurement": unit}})
    set_sensor(rpm, 20, "RPM")
    set_sensor(speed, 1, "km/h")
    compiled["triggers"] = [{"trigger": "numeric_state", "entity_id": rpm, "below": 1}]
    compiled["conditions"] = []
    expect("POST", path, 200, token=admin, body=compiled)
    await_entity(admin, key, present=True)
    saved = expect("GET", path, 200, token=admin)
    assert ws_call(admin, type="rak_ha_foundation_lab/ownership", operation="ack", config=saved)["result"]["owns"]
    entity = current_entity(admin, key)["entity_id"]
    expect("POST", "/api/services/automation/turn_on", 200, token=admin, body={"entity_id": entity})
    initial = ws_call(admin, type="rak_ha_foundation_lab/press_counts")["result"]
    # An admin direct call is not a native trigger, even with matching UUID.
    expect("POST", "/api/services/rak_ha/execute_scenario", (400, 500), token=admin,
           body={"scenario_id": key.removeprefix("rak_ha_"), "operation": "start"})
    def status():
        return container_python(
            "from pathlib import Path; import json; "
            "d=json.loads(Path('/config/.storage/rak_ha.execution').read_bytes())['data']; "
            "print(','.join(r['status'] for v in d['vehicles'].values() for r in v['journal'] "
            "if r.get('scenario_id')==" + repr(key.removeprefix("rak_ha_")) + "))")
    def await_status(expected):
        observed = ""
        for _ in range(40):
            observed = status()
            if observed == expected:
                # The durable journal is written before the HA action returns.
                # With native mode=single, a new trigger arriving before the
                # previous run exits is intentionally dropped by HA. Wait for
                # the actual automation to become idle before firing again.
                state = expect("GET", "/api/states/" + entity, 200, token=admin)
                if state["attributes"].get("current") == 0:
                    return
            time.sleep(0.25)
        # Report only closed-set information from the disposable HA.
        # Do not dump trace variables, config, state attributes or logs;
        # these may contain credentials or private data in other contexts.
        _, state = request("GET", "/api/states/" + entity, token=admin)
        state = state if isinstance(state, dict) else {}
        attributes = state.get("attributes", {})
        print("Native action diagnostic: enabled=" + str(state.get("state") == "on")
              + ", last_triggered_present=" + str(bool(attributes.get("last_triggered")))
              + ", current_runs=" + str(attributes.get("current")),
              flush=True)
        logs = subprocess.run(["docker", "logs", "--tail", "300", CONTAINER],
                              capture_output=True, text=True, timeout=30)
        messages = logs.stdout + logs.stderr
        known_errors = (
            "RAK HA scenario unavailable",
            "RAK HA execution blocked: autonomous permission not granted",
            "RAK HA execution blocked: unsupported native configuration",
            "RAK HA execution blocked: operation mismatch",
            "RAK HA execution blocked: native trigger required",
            "RAK HA execution blocked: busy",
            "RAK HA execution blocked: vehicle_moving",
            "RAK HA execution blocked: motion_unknown",
            "RAK HA execution blocked: start limit",
            "RAK HA execution blocked: changed state",
            "RAK HA execution ledger unavailable",
            "RAK HA command outcome unknown",
        )
        for message in known_errors:
            if message in messages:
                print("Native action diagnostic: " + message, flush=True)
        raise AssertionError(
            f"Native action journal mismatch: expected {expected!r}, observed {observed!r}")
    # Real HA trigger fires while moving and is independently vetoed.
    set_sensor(rpm, 0, "RPM")
    await_status("blocked")
    assert ws_call(admin, type="rak_ha_foundation_lab/press_counts")["result"] == initial
    # Native trigger fires again while reported stopped. The real source
    # button is a disposable synthetic counter, never a vehicle.
    set_sensor(speed, 0, "km/h")
    set_sensor(rpm, 20, "RPM")
    set_sensor(rpm, 0, "RPM")
    await_status("blocked,sent")
    result = ws_call(admin, type="rak_ha_foundation_lab/press_counts")["result"]
    expected = dict(initial)
    name = label + ":autolaunch_on"
    expected[name] = expected.get(name, 0) + 1
    assert result == expected
    set_sensor(rpm, 20, "RPM")
    set_sensor(rpm, 0, "RPM")
    await_status("blocked,sent,blocked")
    assert ws_call(admin, type="rak_ha_foundation_lab/press_counts")["result"] == expected
    expect("DELETE", path, 200, token=admin)
    await_entity(admin, key, present=False)
    grant = menu(admin, entry, "autonomous")
    assert submit(admin, grant, {"allow": False, "confirm": True}, OPTIONS)["type"] == "create_entry"
    print("PASS: actual native HA trigger, moving veto, reported zero, one synthetic start, durable limit", flush=True)


def test_native_extended_actions(admin, entry, label):
    """Real isolated HA triggers; only synthetic buttons and a HA notification."""
    grant = menu(admin, entry, "autonomous")
    assert submit(admin, grant, {"allow": True, "confirm": True}, OPTIONS)["type"] == "create_entry"
    stem = label.replace("-", "_")
    battery = "sensor." + stem + "_battery_voltage"
    speed = "sensor." + stem + "_speed"
    old_speed = expect("GET", "/api/states/" + speed, 200, token=admin)
    old_battery = expect("GET", "/api/states/" + battery, 200, token=admin)
    guard = "binary_sensor." + stem + "_guard"
    lock = "binary_sensor." + stem + "_central_lock"
    old_guard = expect("GET", "/api/states/" + guard, 200, token=admin)
    old_lock = expect("GET", "/api/states/" + lock, 200, token=admin)
    def set_state(entity, value, attrs):
        expect("POST", "/api/states/" + entity, 200, token=admin,
               body={"state": str(value), "attributes": attrs})
    # Guard actions retain their agreed separate movement policy, but must
    # not duplicate an already reached state. Start/stop tested separately.
    set_state(speed, 42, {"unit_of_measurement": "km/h"})
    initial = ws_call(admin, type="rak_ha_foundation_lab/press_counts")["result"]
    expected = dict(initial)
    for action in ("guard_on", "guard_off", "notify"):
        set_state(guard, "off" if action == "guard_on" else "on", old_guard["attributes"])
        set_state(lock, "off", old_lock["attributes"])
        set_state(battery, 12.5, {})
        compiled = ws_call(admin, type="rak_ha_foundation_lab/native_compile",
                           operation=action)["result"]
        key = compiled["id"]
        identifier = key.removeprefix("rak_ha_")
        path = "/api/config/automation/config/" + key
        compiled["triggers"] = [{"trigger": "numeric_state", "entity_id": battery, "below": 12}]
        expect("POST", path, 200, token=admin, body=compiled)
        await_entity(admin, key, present=True)
        saved = expect("GET", path, 200, token=admin)
        assert ws_call(admin, type="rak_ha_foundation_lab/ownership", operation="ack",
                       config=saved)["result"]["owns"]
        entity = current_entity(admin, key)["entity_id"]
        expect("POST", "/api/services/automation/turn_on", 200, token=admin,
               body={"entity_id": entity})
        data = {"scenario_id": identifier, "operation": action}
        if action == "notify":
            data["action_params"] = {"title": "Synthetic", "message": "Battery low"}
        expect("POST", "/api/services/rak_ha/execute_scenario", (400, 500), token=admin, body=data)
        set_state(battery, 11.5, {})
        for _ in range(40):
            status = container_python(
                "from pathlib import Path; import json; "
                "d=json.loads(Path('/config/.storage/rak_ha.execution').read_bytes())['data']; "
                "print(','.join(r['status'] for v in d['vehicles'].values() for r in v['journal'] "
                "if r.get('scenario_id')==" + repr(identifier) + "))")
            if status == "sent":
                break
            time.sleep(0.25)
        else:
            raise AssertionError("Native extended action not recorded as sent: " + action)
        if action != "notify":
            name = label + ":" + action
            expected[name] = expected.get(name, 0) + 1
        else:
            notifications = ws_call(admin, type="persistent_notification/get")["result"]
            assert any(n["notification_id"] == key and n["title"] == "Synthetic"
                       and n["message"] == "Battery low" for n in notifications)
            expect("POST", "/api/services/persistent_notification/dismiss", 200,
                   token=admin, body={"notification_id": key})
        assert ws_call(admin, type="rak_ha_foundation_lab/press_counts")["result"] == expected
        expect("DELETE", path, 200, token=admin)
        await_entity(admin, key, present=False)
    set_state(speed, old_speed["state"], old_speed["attributes"])
    set_state(battery, old_battery["state"], old_battery["attributes"])
    set_state(guard, old_guard["state"], old_guard["attributes"])
    set_state(lock, old_lock["state"], old_lock["attributes"])
    grant = menu(admin, entry, "autonomous")
    assert submit(admin, grant, {"allow": False, "confirm": True}, OPTIONS)["type"] == "create_entry"
    print("PASS: actual native guard on/off synthetic counters and HA notification; direct invocation denied", flush=True)


def test_native_autonomous_stop(admin, entry, label):
    """Only HA-native conditions and a disposable cancellation counter."""
    grant = menu(admin, entry, "autonomous")
    assert submit(admin, grant, {"allow": True, "confirm": True}, OPTIONS)["type"] == "create_entry"
    compiled = ws_call(admin, type="rak_ha_foundation_lab/native_compile", operation="stop")["result"]
    key = compiled["id"]
    path = "/api/config/automation/config/" + key
    stem = label.replace("-", "_")
    rpm = "sensor." + stem + "_rpm"
    speed = "sensor." + stem + "_speed"
    guard = "binary_sensor." + stem + "_guard"
    lock = "binary_sensor." + stem + "_central_lock"
    def set_state(entity, value, unit=None):
        attrs = {} if unit is None else {"unit_of_measurement": unit}
        expect("POST", "/api/states/" + entity, 200, token=admin,
               body={"state": str(value), "attributes": attrs})
    set_state(rpm, 20, "RPM")
    set_state(speed, 1, "km/h")
    set_state(guard, "on")
    set_state(lock, "off")
    compiled["triggers"] = [{"trigger": "numeric_state", "entity_id": rpm, "above": 100}]
    expect("POST", path, 200, token=admin, body=compiled)
    await_entity(admin, key, present=True)
    saved = expect("GET", path, 200, token=admin)
    assert ws_call(admin, type="rak_ha_foundation_lab/ownership", operation="ack", config=saved)["result"]["owns"]
    entity = current_entity(admin, key)["entity_id"]
    expect("POST", "/api/services/automation/turn_on", 200, token=admin, body={"entity_id": entity})
    initial = ws_call(admin, type="rak_ha_foundation_lab/press_counts")["result"]
    # A direct action cannot evade native trigger/condition checks.
    expect("POST", "/api/services/rak_ha/execute_scenario", (400, 500), token=admin,
           body={"scenario_id": key.removeprefix("rak_ha_"), "operation": "stop"})
    def trigger():
        set_state(rpm, 20, "RPM")
        set_state(rpm, 500, "RPM")
    def no_press():
        time.sleep(0.5)
        assert ws_call(admin, type="rak_ha_foundation_lab/press_counts")["result"] == initial
    trigger()
    no_press()
    set_state(speed, "unknown", "km/h")
    trigger()
    no_press()
    set_state(speed, 0, "km/h")
    set_state(lock, "on")
    trigger()
    no_press()
    set_state(lock, "off")
    set_state(guard, "off")
    trigger()
    no_press()
    set_state(guard, "on")
    trigger()
    expected = dict(initial)
    name = label + ":autolaunch_off"
    expected[name] = expected.get(name, 0) + 1
    for _ in range(40):
        if ws_call(admin, type="rak_ha_foundation_lab/press_counts")["result"] == expected:
            break
        time.sleep(0.25)
    else:
        raise AssertionError("Native remote-start cancellation did not press its synthetic button")
    for _ in range(40):
        status = container_python(
            "from pathlib import Path; import json; "
            "d=json.loads(Path('/config/.storage/rak_ha.execution').read_bytes())['data']; "
            "print(','.join(r['status'] for v in d['vehicles'].values() for r in v['journal'] "
            "if r.get('scenario_id')==" + repr(key.removeprefix("rak_ha_")) + " and r['action']=='stop'))")
        if status == "sent":
            break
        time.sleep(0.25)
    else:
        raise AssertionError("Cancellation journal did not record sent")
    expect("DELETE", path, 200, token=admin)
    await_entity(admin, key, present=False)
    grant = menu(admin, entry, "autonomous")
    assert submit(admin, grant, {"allow": False, "confirm": True}, OPTIONS)["type"] == "create_entry"
    print("PASS: native HA remote-start cancellation, movement/unknown speed/lock/guard veto, exactly one synthetic button", flush=True)


def test_known_restore_hold(admin, entry):
    """Durable known-restore lock: no production restart or vehicle commands."""
    assert "recovery" not in start(admin, entry, OPTIONS)["menu_options"]
    assert ws_call(admin, type="rak_ha_foundation_lab/hold")["result"]["paused"]
    marker = "/config/.storage/rak_ha.recovery.pending"
    assert container_python("from pathlib import Path; print(Path(" + repr(marker) + ").exists())") == "True"
    def blocked():
        diag = expect("GET", "/api/diagnostics/config_entry/" + entry, 200, token=admin)["data"]
        assert not diag["binding_available"] and not diag["api_available"]
        pair = menu(admin, entry, "pair")
        assert pair["type"] == "abort" and pair["reason"] == "security_unavailable"
        auto = menu(admin, entry, "autonomous")
        assert submit(admin, auto, {"allow": True, "confirm": True}, OPTIONS)["reason"] == "recovery_unavailable"
    blocked()
    expect("POST", ENTRIES + "/" + entry + "/reload", 200, token=admin)
    loaded(admin, "rak_ha")
    blocked()
    subprocess.run(["docker", "restart", CONTAINER], check=True,
                   capture_output=True, timeout=60)
    await_restart(admin)
    loaded(admin, "rak_ha")
    loaded(admin, "prizrak")
    blocked()
    flow = menu(admin, entry, "recovery")
    denied = submit(admin, flow, {"hold": False, "confirm": False}, OPTIONS)
    assert denied["errors"]["confirm"] == "confirmation_required"
    resumed = submit(admin, denied, {"hold": False, "confirm": True}, OPTIONS)
    assert resumed["reason"] == "recovery_resumed"
    assert container_python("from pathlib import Path; print(Path(" + repr(marker) + ").exists())") == "False"
    diag = expect("GET", "/api/diagnostics/config_entry/" + entry, 200, token=admin)["data"]
    assert diag["binding_available"] and diag["api_available"]
    print("PASS: known restore hold, fail closed across reload/restart, explicit admin review and verified resume", flush=True)


def test_simplified_menu(admin, entry):
    options = start(admin, entry, OPTIONS)["menu_options"]
    assert set(options) == {"addresses", "pair", "phones", "autonomous", "download_logs"}
    print("PASS: simplified menu, recovery only during an active hold", flush=True)


def main():
    await_startup()
    admin = create_owner()["access_token"]
    info = expect("GET", "/api/config", 200, token=admin)
    assert info["version"] == "2026.12.0"
    ordinary = make_nonadmin(admin)["access_token"]
    expect("POST", FLOW, (401, 403), token=ordinary, body={"handler": "rak_ha"})
    missing = start(admin, "rak_ha")
    assert missing["type"] == "abort" and missing["reason"] == "no_supported_vehicle"

    source = start(admin, "prizrak")
    assert source["type"] == "create_entry"
    source_entry = loaded(admin, "prizrak")[0]["entry_id"]
    flow = start(admin, "rak_ha")
    choices = selection(flow)
    assert len(choices) == 2, "Two synthetic vehicles expected"
    selected = choices[0]["value"]
    data = {"vehicle": selected, "external_url": "http://example.invalid", "name": "  My first car  "}
    invalid = submit(admin, flow, data)
    assert invalid["type"] == "form" and invalid["errors"]["external_url"] == "invalid_external_url"
    data["external_url"] = "https://example.invalid"
    created = submit(admin, invalid, data)
    assert created["type"] == "create_entry"
    configured = loaded(admin, "rak_ha")[0]
    assert configured["title"] == "My first car"
    entry = configured["entry_id"]

    duplicate = submit(admin, start(admin, "rak_ha"), data)
    assert duplicate["type"] == "abort" and duplicate["reason"] == "already_configured"
    opt = submit(admin, start(admin, entry, OPTIONS), {"next_step_id": "addresses"}, OPTIONS)
    bad = submit(admin, opt, {"external_url": "http://user:pass@example.invalid"}, OPTIONS)
    assert bad["type"] == "form" and bad["errors"]["external_url"] == "invalid_external_url"
    good = submit(admin, bad, {"external_url": "https://example.invalid"}, OPTIONS)
    assert good["type"] == "create_entry"
    opt = submit(admin, start(admin, entry, OPTIONS), {"next_step_id": "addresses"}, OPTIONS)
    fields = {f["name"]: f for f in opt["data_schema"]}
    assert "local_url" not in fields
    assert opt["description_placeholders"]["local_url"].startswith("https://")
    expect("POST", ENTRIES + "/" + entry + "/reload", 200, token=admin)
    loaded(admin, "rak_ha")
    expect("GET", "/api/rak_ha/v1/health", 404, token=admin)
    states = expect("GET", "/api/states", 200, token=admin)
    assert not any(s["entity_id"].startswith("rak_ha.") for s in states)
    diag = expect("GET", "/api/diagnostics/config_entry/" + entry, 200, token=admin)
    assert diag["data"]["stage"] == "api_v2"
    assert diag["data"]["binding_available"] and diag["data"]["pairing_available"]
    assert diag["data"]["api_available"] and diag["data"]["scenarios_available"]
    assert not diag["data"]["commands_available"]
    assert diag["data"]["local_https_available"] and diag["data"]["local_https_port"] >= 1024
    # Master switch defaults to enabled for new installations.
    # The separate management grant menu must not exist.
    settings = start(admin, entry, OPTIONS)
    assert "native_management" not in settings["menu_options"]
    assert "download_logs" in settings["menu_options"]
    log_path = "/api/rak_ha/connection_logs"
    expect("GET", log_path, 401)
    expect("GET", log_path, (401, 403), token=ordinary)
    expect("POST", "/api/rak_ha/v2/session?secret=synthetic-never-export", 403, body={})
    result = submit(admin, settings, {"next_step_id": "download_logs"}, OPTIONS)
    assert result["reason"] == "download_logs"
    signed = result["description_placeholders"]["download_url"]
    assert signed.startswith(log_path + "?authSig=")
    logs = expect("GET", signed, 200)
    assert logs["format"] == 2 and logs["capacity"] == 2000
    assert any(e["stage"] == "network_policy" and e["result"] == "denied_403" for e in logs["events"])
    assert "synthetic-never-export" not in json.dumps(logs)
    print("PASS: administrator-only redacted connection log download and signed menu link", flush=True)
    auto = menu(admin, entry, "autonomous")
    assert next(f for f in auto["data_schema"] if f["name"] == "allow")["default"] is True
    denied_auto = submit(admin, auto, {"allow": True, "confirm": False}, OPTIONS)
    assert denied_auto["errors"]["confirm"] == "confirmation_required"
    granted = submit(admin, denied_auto, {"allow": True, "confirm": True}, OPTIONS)
    assert granted["type"] == "create_entry"
    opt = menu(admin, entry, "addresses")
    assert submit(admin, opt, {"external_url": "https://example.invalid"}, OPTIONS)["type"] == "create_entry"
    expect("POST", ENTRIES + "/" + entry + "/reload", 200, token=admin)
    loaded(admin, "rak_ha")
    auto = menu(admin, entry, "autonomous")
    fields = {f["name"]: f for f in auto["data_schema"]}
    assert fields["allow"]["default"] is True
    assert submit(admin, auto, {"allow": False, "confirm": True}, OPTIONS)["type"] == "create_entry"
    print("PASS: independent autonomous admin permission, address edit, reload, revoke", flush=True)
    test_security_store(admin, entry)
    test_compiled_native(admin, ordinary)
    assert ws_call(admin, type="rak_ha_foundation_lab/ledger", operation="reserve")["success"]
    expect("POST", ENTRIES + "/" + entry + "/reload", 200, token=admin)
    loaded(admin, "rak_ha")
    assert ws_call(admin, type="rak_ha_foundation_lab/ledger", operation="verify")["success"]
    print("PASS: persisted execution journal and limits after reload", flush=True)
    test_native_pairing_ui(admin, ordinary, entry)
    test_route(admin, entry, menu, submit, OPTIONS, ws_call, choices[0]["label"].split(" · ", 1)[0])
    test_native_autonomous_start(admin, entry, choices[0]["label"].split(" · ", 1)[0])
    test_native_autonomous_stop(admin, entry, choices[0]["label"].split(" · ", 1)[0])
    test_native_extended_actions(admin, entry, choices[0]["label"].split(" · ", 1)[0])
    test_package_reinstall(admin, entry)
    test_known_restore_hold(admin, entry)
    test_simplified_menu(admin, entry)
    from test_rak_car_source import test_rak_car_source
    test_rak_car_source(admin, entry, choices[0]["label"].split(" · ", 1)[0])
    expect("GET", "/api/rak_ha/v1/connect", 404, token=admin)
    expect("GET", "/api/rak_ha/v1/connect", 404)
    expect("DELETE", ENTRIES + "/" + source_entry, 200, token=admin)
    diag = expect("GET", "/api/diagnostics/config_entry/" + entry, 200, token=admin)
    assert diag["data"]["binding_available"] is False
    assert loaded(admin, "rak_ha")[0]["entry_id"] == entry
    test_interrupted_store(admin, entry)
    test_corrupt_store(admin, entry)
    expect("DELETE", ENTRIES + "/" + entry, 200, token=admin)
    print("PASS: native config and options flow, authorization, duplicate denial, reload, limited endpoint, redacted diagnostic, missing source and removal", flush=True)


if __name__ == "__main__":
    main()
