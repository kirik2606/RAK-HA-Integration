"""Production native management with explicit, short-lived HA delegation.

No autonomous execution grant, no independent configuration writer, no HA
credential persisted by RAK HA or returned to a phone. Scope the grant to
one existing entry and verify the actual authenticated admin session.
"""
from . import SCENARIO_RUNTIME, active_binding, binding_generation
from .native_adapter import NativeScenarioAdapter
from .native_scenarios import native_entity
from .native_transport import NativeGrant, LoopbackNativeTransport, native_base
from .scenario_ownership import OwnershipError
from .sessions import SessionError

GRANTS = "rak_ha.native_grants"


def grant_management(hass, entry_id, user, refresh_id):
    generation = binding_generation(hass, entry_id)
    if generation is None:
        raise OwnershipError("Native authorization unavailable")
    native_base(hass)
    grant = NativeGrant.from_admin(hass, entry_id, user, refresh_id)
    hass.data.setdefault(GRANTS, {})[entry_id] = (grant, generation)


def revoke_management(hass, entry_id):
    hass.data.get(GRANTS, {}).pop(entry_id, None)


def management_adapter(hass, session, permission):
    try:
        entry_id = session.authorized_entry(permission)
        record = hass.data.get(GRANTS, {}).get(entry_id)
        ownership = hass.data.get(SCENARIO_RUNTIME)
        if record is None or ownership is None or not ownership.ready:
            return None
        grant, generation = record

        def live():
            return (hass.data.get(GRANTS, {}).get(entry_id) is record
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
    except (SessionError, OwnershipError):
        return None
