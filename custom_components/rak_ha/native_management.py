"""Native management delegated by a live, explicitly consenting HA administrator.

Store only the reference to HA's own existing normal refresh session, in
the private RAK HA security store. No access/refresh token material is
persisted or returned to the phone. Every request revalidates the session,
vehicle binding, phone permission and grant revision.
"""
from . import SCENARIO_RUNTIME, SECURITY_RUNTIME, EXECUTION_RUNTIME, active_binding, binding_generation
from .const import CONF_AUTONOMOUS_ALLOWED, DOMAIN
from .native_adapter import NativeScenarioAdapter
from .native_scenarios import native_entity
from .native_transport import NativeGrant, LoopbackNativeTransport, native_base
from .scenario_ownership import OwnershipError
from .security_store import SecurityStorageError
from .sessions import SessionError


async def grant_management(hass, entry_id, user, refresh_id):
    if binding_generation(hass, entry_id) is None:
        raise OwnershipError("Native authorization unavailable")
    runtime = hass.data.get(SECURITY_RUNTIME)
    if runtime is None or not runtime.ready:
        raise OwnershipError("Native authorization unavailable")
    native_base(hass)
    grant = NativeGrant.from_admin(hass, entry_id, user, refresh_id, persistent=True)
    await runtime.async_set_native_grant(entry_id, grant.admin_id, grant.refresh_id)


async def revoke_management(hass, entry_id):
    runtime = hass.data.get(SECURITY_RUNTIME)
    if runtime is None or not runtime.ready:
        raise OwnershipError("Native authorization unavailable")
    await runtime.async_set_native_grant(entry_id)


def autonomous_ready(hass, entry_id):
    """Configured execution path, not an assertion that current conditions pass."""
    from .guarded_action import SERVICE
    ledger = hass.data.get(EXECUTION_RUNTIME)
    ownership = hass.data.get(SCENARIO_RUNTIME)
    entry = hass.config_entries.async_get_entry(entry_id)
    return bool(active_binding(hass, entry_id) and entry is not None
                and entry.options.get(CONF_AUTONOMOUS_ALLOWED) is True
                and ledger is not None and ledger.ready and ownership is not None and ownership.ready
                and hass.services.has_service(DOMAIN, SERVICE)
                and hass.services.has_service("button", "press"))


def scenario_execution_ready(hass, binding, identifier, config, enabled):
    from .guarded_action import native_definition
    from .native_scenarios import logical_spec
    from .scenarios import InvalidScenario
    from .source_commands import resolve_command
    from .telemetry import TelemetryUnavailable
    if enabled is not True or not autonomous_ready(hass, binding["entry_id"]):
        return False
    try:
        loaded = native_definition(hass, identifier)
        if loaded is None or loaded[1] != config:
            return False
        spec = logical_spec(config, identifier, lambda field: native_entity(hass, binding, field))
        entity = resolve_command(hass, binding["entry_id"], spec["action"])
        state = hass.states.get(entity) if entity else None
        return state is not None and state.state != "unavailable"
    except (InvalidScenario, TelemetryUnavailable):
        return False


def session_autonomous_ready(hass, session):
    for permission in ("scenario.read", "scenario.create", "scenario.delete", "scenario.control"):
        if session.permits(permission):
            return autonomous_ready(hass, session.authorized_entry(permission))
    return False


def management_adapter(hass, session, permission):
    try:
        entry_id = session.authorized_entry(permission)
        runtime = hass.data.get(SECURITY_RUNTIME)
        ownership = hass.data.get(SCENARIO_RUNTIME)
        generation = binding_generation(hass, entry_id)
        record = runtime.native_grant(entry_id) if runtime is not None else None
        if record is None or ownership is None or not ownership.ready or generation is None:
            return None
        _grant_id, admin_id, refresh_id = record
        grant = NativeGrant(entry_id, admin_id, refresh_id, None)

        def live():
            return (hass.data.get(SECURITY_RUNTIME) is runtime
                    and runtime.native_grant(entry_id) == record
                    and hass.data.get(SCENARIO_RUNTIME) is ownership
                    and ownership.ready
                    and binding_generation(hass, entry_id) is generation
                    and session.permits(permission))

        if not live():
            return None
        grant.refresh(hass)

        def binding_for(candidate):
            if candidate != entry_id or not live():
                return None
            entry = hass.config_entries.async_get_entry(candidate)
            return {**entry.data, "entry_id": candidate}

        return NativeScenarioAdapter(ownership, LoopbackNativeTransport(hass, grant, live),
                                     binding_for,
                                     lambda binding, field: native_entity(hass, binding, field),
                                     lambda *args: scenario_execution_ready(hass, *args))
    except (SessionError, OwnershipError, SecurityStorageError):
        return None
