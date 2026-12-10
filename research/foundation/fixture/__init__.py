"""Synthetic registry source for disposable HA only; never install on real HA."""
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.components import websocket_api
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
import secrets
import probatio

async def async_setup_entry(hass, entry):
    registry = dr.async_get(hass)
    for value in ("synthetic-a", "synthetic-b"):
        device = registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={("prizrak", value)},
            name=value,
        )
        entities = er.async_get(hass)
        readings = (
            ("sensor", "speed", "0" if value == "synthetic-a" else "42", "km/h"),
            ("sensor", "rpm", "0" if value == "synthetic-a" else "1200", "RPM"),
            ("sensor", "battery_voltage", "12.5", None),
            ("sensor", "temperature", "68", "°F"),
            ("sensor", "fuel_level", "nan", "L"),
            ("sensor", "odometer", "99", "unexpected"),
            ("sensor", "latitude", "52" if value == "synthetic-a" else "48", None),
            ("sensor", "longitude", "4", "°"),
            ("binary_sensor", "ignition", "off", None),
            ("binary_sensor", "connection", "on", None),
            ("binary_sensor", "guard", "unknown", None),
            ("binary_sensor", "central_lock", "unknown", None),
            ("sensor", "outside_temperature", "-8", None),
            ("sensor", "engine_temperature", "80", None),
            ("sensor", "gsm_level", "55", None),
            ("sensor", "gnss_speed", "41", None),
            ("sensor", "altitude", "30", None),
            ("sensor", "satellites", "13", None),
            ("sensor", "azimuth", "180", None),
            ("binary_sensor", "gps", "on", None),
            ("binary_sensor", "alarm", "off", None),
            ("binary_sensor", "driver_door", "off", None),
            ("binary_sensor", "front_pass_door", "on", None),
            ("binary_sensor", "rear_left_door", "off", None),
            ("binary_sensor", "rear_right_door", "off", None),
            ("binary_sensor", "trunk", "off", None),
            ("binary_sensor", "hood", "unavailable", None),
            ("binary_sensor", "parking_brake", "on", None),
            ("sensor", "serial_no", "SYNTHETIC-" + value, None),
            ("sensor", "last_update", "2026-01-01T10:00:00+03:00", None),
            ("sensor", "last_device_exchange_time", "2026-01-01T09:59:00+03:00", None),
            ("sensor", "sim_vendor", "Synthetic operator", None),
            ("sensor", "sim_balance", "-12.5", None),
            *(( "sensor", key, "On" if key == "driver_seat_heating" else "Off", None)
                for key in ("driver_seat_heating", "front_pass_seat_heating",
                            "rear_left_seat_heating", "rear_right_seat_heating",
                            "front_window_heating", "rear_window_heating",
                            "mirror_heating", "wheel_heating")),
        )
        for domain, suffix, state, unit in readings:
            entity = entities.async_get_or_create(
                domain, "prizrak", f"prizrak_{value}_{suffix}",
                config_entry=entry, device_id=device.id,
                suggested_object_id=f"{value.replace('-', '_')}_{suffix}",
            )
            attrs = {"synthetic_private_attribute": "never-export"}
            if unit is not None:
                attrs["unit_of_measurement"] = unit
            hass.states.async_set(entity.entity_id, state, attrs)
    await hass.config_entries.async_forward_entry_setups(entry, ["button"])
    websocket_api.async_register_command(hass, lab_prove)
    # This route exists only in the synthetic CI source component.
    from custom_components.rak_ha.gateway import RestGateway
    if "rak_ha_foundation_lab.gateway" not in hass.data:
        class LabGateway(RestGateway):
            def scenario_adapter(self, session, permission):
                return lab_scenario_adapter(self.hass)
        gateway = LabGateway(hass, port_key="rak_ha_foundation_lab.https_port")
        hass.data["rak_ha_foundation_lab.gateway"] = gateway
        from homeassistant.const import EVENT_HOMEASSISTANT_STOP
        async def stop_lab(_event):
            await gateway.stop()
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, stop_lab)
        websocket_api.async_register_command(hass, lab_certificate)
        websocket_api.async_register_command(hass, lab_hold)
        websocket_api.async_register_command(hass, lab_ledger)
        websocket_api.async_register_command(hass, lab_journal)
        websocket_api.async_register_command(hass, lab_native_compile)
        websocket_api.async_register_command(hass, lab_ownership)
        websocket_api.async_register_command(hass, lab_native_grant)
        websocket_api.async_register_command(hass, lab_management_migration)
        websocket_api.async_register_command(hass, lab_press_counts)
    return True

async def async_unload_entry(hass, entry):
    return await hass.config_entries.async_unload_platforms(entry, ["button"])

@websocket_api.websocket_command({
    "type": "rak_ha_foundation_lab/prove",
    "invitation_id": str,
    "invitation": str,
    "server_id": str,
})
@websocket_api.require_admin
@websocket_api.async_response
async def lab_prove(hass, connection, msg):
    """Simulate a phone only in disposable CI; no production API."""
    from custom_components.rak_ha import PAIRING_RUNTIME
    from custom_components.rak_ha.pairing import proof_message, PairingError
    pairing = hass.data[PAIRING_RUNTIME]
    private = ec.generate_private_key(ec.SECP256R1())
    public = private.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    channel = secrets.token_bytes(32)
    key = msg["invitation_id"]
    try:
        challenge = await pairing.begin(key, msg["invitation"], public, channel)
        signature = private.sign(proof_message(msg["server_id"], key, challenge, channel, public),
                                 ec.ECDSA(hashes.SHA256()))
        code = await pairing.prove(key, signature, channel)
    except PairingError:
        connection.send_error(msg["id"], "denied", "Synthetic proof refused")
        return
    connection.send_result(msg["id"], {"code": code})

@websocket_api.websocket_command({"type": "rak_ha_foundation_lab/certificate"})
@websocket_api.require_admin
@websocket_api.async_response
async def lab_certificate(hass, connection, msg):
    """Public test certificate for a Python client; never a production API."""
    from custom_components.rak_ha import SECURITY_RUNTIME, GATEWAY_RUNTIME
    store = hass.data[SECURITY_RUNTIME]
    gateway = hass.data["rak_ha_foundation_lab.gateway"]
    if gateway.listener.identity != store.identity():
        await gateway.stop()
    await gateway.start(store)
    production = hass.data[GATEWAY_RUNTIME].listener
    connection.send_result(msg["id"], {"certificate": gateway.listener.certificate_pem.decode("ascii"),
                                       "lab_port": gateway.listener.port,
                                       "production_certificate": production.certificate_pem.decode("ascii"),
                                       "production_port": production.port})

@websocket_api.websocket_command({"type": "rak_ha_foundation_lab/ledger", "operation": str})
@websocket_api.require_admin
@websocket_api.async_response
async def lab_ledger(hass, connection, msg):
    """Only CI, synthetic timestamps and vehicle scope. No command execution."""
    from datetime import datetime, timedelta, timezone
    from custom_components.rak_ha import EXECUTION_RUNTIME
    from custom_components.rak_ha.execution import LimitDenied, vehicle_scope
    ledger = hass.data[EXECUTION_RUNTIME]
    scope = vehicle_scope("ci-ledger-only")
    now = datetime.now(timezone.utc)
    # Choose a fixed earlier day, away from midnight in every normal timezone.
    base = now.replace(hour=12, minute=0, second=0, microsecond=0) - timedelta(days=1)
    operation = msg["operation"]
    if operation == "reserve":
        await ledger.async_reserve_auto_start(scope, now=base)
        await ledger.async_reserve_auto_start(scope, now=base + timedelta(hours=1))
        await ledger.async_record_blocked(scope, "start", "automatic", now=base + timedelta(hours=2))
    elif operation == "verify":
        try:
            await ledger.async_reserve_auto_start(scope, now=base + timedelta(hours=3))
        except LimitDenied:
            pass
        else:
            connection.send_error(msg["id"], "failure", "Persisted limit lost")
            return
        rows = ledger.journal(scope)
        if [row["status"] for row in rows] != ["unknown", "unknown", "blocked"]:
            connection.send_error(msg["id"], "failure", "Persisted journal lost")
            return
    else:
        connection.send_error(msg["id"], "failure", "Unsupported lab operation")
        return
    connection.send_result(msg["id"], {"ok": True})

@websocket_api.websocket_command({"type": "rak_ha_foundation_lab/journal", "source": str})
@websocket_api.require_admin
@websocket_api.async_response
async def lab_journal(hass, connection, msg):
    """Populate only synthetic journal rows for the isolation test."""
    from custom_components.rak_ha import EXECUTION_RUNTIME
    from custom_components.rak_ha.execution import vehicle_scope
    if msg["source"] not in ("synthetic-a", "synthetic-b"):
        connection.send_error(msg["id"], "denied", "Not synthetic")
        return
    ledger = hass.data[EXECUTION_RUNTIME]
    scope = vehicle_scope(msg["source"])
    manual = await ledger.async_record_blocked(scope, "start", "manual")
    automatic = await ledger.async_record_blocked(scope, "start", "automatic")
    connection.send_result(msg["id"], {"manual": manual, "automatic": automatic})

@websocket_api.websocket_command({
    "type": "rak_ha_foundation_lab/native_compile",
    probatio.Optional("operation", default="start"): probatio.In(("start", "stop", "guard_on", "guard_off", "notify")),
})
@websocket_api.require_admin
@websocket_api.async_response
async def lab_native_compile(hass, connection, msg):
    """Generate only a synthetic configuration. No service is executed."""
    from custom_components.rak_ha import active_binding, SCENARIO_RUNTIME
    from custom_components.rak_ha.native_scenarios import compile_native, native_entity
    entries = [e for e in hass.config_entries.async_entries("rak_ha")
               if active_binding(hass, e.entry_id)]
    if len(entries) != 1:
        connection.send_error(msg["id"], "denied", "Synthetic binding unavailable")
        return
    spec = {"name": "RAK HA synthetic native test",
            "trigger": {"type": "time", "at": "08:00", "weekdays": [0, 1]},
            "conditions": {"field": "ignition", "operator": "eq", "value": False},
            "action": msg["operation"]}
    if msg["operation"] != "start":
        spec["conditions"] = None
    if msg["operation"] == "notify":
        spec["action_params"] = {"title": "Synthetic", "message": "Battery low"}
    entry = entries[0]
    binding = {**entry.data, "entry_id": entry.entry_id}
    scenario_id = await hass.data[SCENARIO_RUNTIME].reserve(binding)
    result = compile_native(spec, scenario_id, 0,
                            lambda field: native_entity(hass, entry.data, field))
    connection.send_result(msg["id"], result)

@websocket_api.websocket_command({
    "type": "rak_ha_foundation_lab/ownership", "operation": str, "config": dict,
})
@websocket_api.require_admin
@websocket_api.async_response
async def lab_ownership(hass, connection, msg):
    """CI-only metadata test, no native write or vehicle action."""
    from custom_components.rak_ha import active_binding, SCENARIO_RUNTIME
    from custom_components.rak_ha.scenario_ownership import OwnershipError
    entries = [e for e in hass.config_entries.async_entries("rak_ha")
               if active_binding(hass, e.entry_id)]
    if len(entries) != 1:
        connection.send_error(msg["id"], "denied", "Synthetic binding unavailable")
        return
    entry = entries[0]
    binding = {**entry.data, "entry_id": entry.entry_id}
    config = msg["config"]
    identifier = config["id"].removeprefix("rak_ha_")
    store = hass.data[SCENARIO_RUNTIME]
    try:
        if msg["operation"] == "ack":
            await store.acknowledge_created(identifier, binding, config)
        elif msg["operation"] == "revoke":
            await store.revoke(identifier, binding)
        elif msg["operation"] != "check":
            raise OwnershipError
    except (OwnershipError, ValueError):
        connection.send_error(msg["id"], "denied", "Synthetic ownership denied")
        return
    connection.send_result(msg["id"], {"owns": store.owns(identifier, binding, config)})

NATIVE_GRANT = "rak_ha_foundation_lab.native_grant"


@websocket_api.websocket_command({
    "type": "rak_ha_foundation_lab/native_grant", "entry_id": str, "allow": bool,
})
@websocket_api.require_admin
@websocket_api.async_response
async def lab_native_grant(hass, connection, msg):
    """Explicit, temporary lab-only delegation from the real HA session."""
    from custom_components.rak_ha import active_binding
    from custom_components.rak_ha.native_transport import NativeGrant
    from custom_components.rak_ha.scenario_ownership import OwnershipError
    if not msg["allow"]:
        hass.data.pop(NATIVE_GRANT, None)
        connection.send_result(msg["id"], {"granted": False})
        return
    if not active_binding(hass, msg["entry_id"]):
        connection.send_error(msg["id"], "denied", "Synthetic binding unavailable")
        return
    try:
        grant = NativeGrant.from_admin(hass, msg["entry_id"], connection.user,
                                       connection.refresh_token_id)
    except OwnershipError:
        connection.send_error(msg["id"], "denied", "Native grant unavailable")
        return
    hass.data[NATIVE_GRANT] = grant
    connection.send_result(msg["id"], {"granted": True})


@websocket_api.websocket_command({
    "type": "rak_ha_foundation_lab/management_migration", "entry_id": str, "legacy": bool,
})
@websocket_api.require_admin
@websocket_api.async_response
async def lab_management_migration(hass, connection, msg):
    """Simulate 1.0.0 persisted delegation, only in the disposable fixture."""
    from hashlib import sha256
    import json
    from homeassistant.auth.models import TOKEN_TYPE_SYSTEM
    from custom_components.rak_ha import SECURITY_RUNTIME, active_binding
    from custom_components.rak_ha.native_management import remove_management
    from custom_components.rak_ha.native_transport import system_user_matches
    entry_id = msg["entry_id"]
    runtime = hass.data[SECURITY_RUNTIME]
    if not active_binding(hass, entry_id):
        connection.send_error(msg["id"], "denied", "Synthetic binding unavailable")
        return
    if msg["legacy"]:
        await remove_management(hass, entry_id)
        await runtime.async_set_native_grant(entry_id, connection.user.id, connection.refresh_token_id)
    row = runtime.native_grant(entry_id)
    refresh = hass.auth.async_get_refresh_token(row[2]) if row else None
    clients_digest = sha256(json.dumps(runtime._data["clients"], sort_keys=True).encode()).hexdigest()
    system = bool(refresh and refresh.token_type == TOKEN_TYPE_SYSTEM
                  and system_user_matches(refresh.user, entry_id)
                  and refresh.user.is_admin and refresh.user.is_active
                  and refresh.expire_at is None)
    count = sum(system_user_matches(user, entry_id) for user in await hass.auth.async_get_users())
    connection.send_result(msg["id"], {"clients_digest": clients_digest,
                                        "system": system, "accounts": count})


def lab_scenario_adapter(hass):
    from custom_components.rak_ha import active_binding, SCENARIO_RUNTIME
    from custom_components.rak_ha.native_adapter import NativeScenarioAdapter
    from custom_components.rak_ha.native_scenarios import native_entity
    from custom_components.rak_ha.native_transport import LoopbackNativeTransport
    from custom_components.rak_ha.scenario_ownership import OwnershipError
    grant = hass.data.get(NATIVE_GRANT)
    ownership = hass.data.get(SCENARIO_RUNTIME)
    if grant is None or ownership is None or not ownership.ready:
        return None

    def live():
        return (hass.data.get(NATIVE_GRANT) is grant
                and hass.data.get(SCENARIO_RUNTIME) is ownership
                and active_binding(hass, grant.entry_id))

    try:
        grant.refresh(hass)
        if not live():
            return None
    except OwnershipError:
        return None

    def binding_for(entry_id):
        if entry_id != grant.entry_id or not live():
            return None
        entry = hass.config_entries.async_get_entry(entry_id)
        return {**entry.data, "entry_id": entry_id}

    return NativeScenarioAdapter(ownership, LoopbackNativeTransport(hass, grant, live),
                                 binding_for, lambda binding, field: native_entity(hass, binding, field))

@websocket_api.websocket_command({"type": "rak_ha_foundation_lab/press_counts"})
@websocket_api.require_admin
@websocket_api.async_response
async def lab_press_counts(hass, connection, msg):
    connection.send_result(msg["id"], dict(hass.data.get("rak_ha_foundation_lab.presses", {})))

@websocket_api.websocket_command({"type": "rak_ha_foundation_lab/hold"})
@websocket_api.require_admin
@websocket_api.async_response
async def lab_hold(hass, connection, msg):
    from custom_components.rak_ha import RECOVERY_RUNTIME
    await hass.data[RECOVERY_RUNTIME].async_pause()
    connection.send_result(msg["id"], {"paused": True})
