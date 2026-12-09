"""Native management delegated by a live, explicitly consenting HA administrator.

Store only the reference to HA's own existing normal refresh session, in
the private RAK HA security store. No access/refresh token material is
persisted or returned to the phone. Every request revalidates the session,
vehicle binding, phone permission and grant revision.
"""
from . import SCENARIO_RUNTIME, SECURITY_RUNTIME, binding_generation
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
                                     lambda binding, field: native_entity(hass, binding, field))
    except (SessionError, OwnershipError, SecurityStorageError):
        return None
