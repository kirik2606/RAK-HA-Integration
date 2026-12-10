"""Persistent HA-native management under an integration-owned local account.

Only HA's auth store contains the system credential. RAK HA stores references,
never exposes HA credentials or arbitrary HA access to a phone.
"""
from asyncio import Lock
from datetime import timedelta

from homeassistant.auth.const import GROUP_ID_ADMIN
from homeassistant.auth.models import TOKEN_TYPE_SYSTEM
from . import SCENARIO_RUNTIME, SECURITY_RUNTIME, EXECUTION_RUNTIME, active_binding, binding_generation
from .const import CONF_AUTONOMOUS_ALLOWED, DOMAIN
from .native_adapter import NativeScenarioAdapter
from .native_scenarios import native_entity
from .native_transport import (NativeGrant, LoopbackNativeTransport,
                               SYSTEM_USER_PREFIX, system_user_matches)
from .scenario_ownership import OwnershipError
from .security_store import SecurityStorageError
from .sessions import SessionError


AUTH_LOCK = "rak_ha.native_auth_lock"


async def ensure_management(hass, entry_id):
    """Provision on trusted HA setup/admin pairing, not on a phone request."""
    async with hass.data.setdefault(AUTH_LOCK, Lock()):
        runtime = hass.data.get(SECURITY_RUNTIME)
        if runtime is None or not runtime.ready:
            raise OwnershipError("Native authorization unavailable")
        record = runtime.native_grant(entry_id)
        if record:
            _revision, admin_id, refresh_id = record
            refresh = hass.auth.async_get_refresh_token(refresh_id)
            if refresh is not None and refresh.token_type == TOKEN_TYPE_SYSTEM:
                # A disabled/demoted service account is never silently repaired.
                NativeGrant(entry_id, admin_id, refresh_id, None, system=True).refresh(hass)
                return
        users = [user for user in await hass.auth.async_get_users()
                 if user.name == SYSTEM_USER_PREFIX + entry_id]
        if len(users) > 1 or (users and not system_user_matches(users[0], entry_id)):
            raise OwnershipError("Native authorization unavailable")
        if users:
            user = users[0]
            if not user.is_active or not user.is_admin:
                raise OwnershipError("Native authorization unavailable")
        else:
            user = await hass.auth.async_create_system_user(
                SYSTEM_USER_PREFIX + entry_id, group_ids=[GROUP_ID_ADMIN], local_only=True)
        tokens = list(user.refresh_tokens.values())
        if any(token.token_type != TOKEN_TYPE_SYSTEM for token in tokens) or len(tokens) > 1:
            raise OwnershipError("Native authorization unavailable")
        if tokens:
            refresh = tokens[0]
        else:
            refresh = await hass.auth.async_create_refresh_token(
                user, access_token_expiration=timedelta(seconds=30))
        NativeGrant(entry_id, user.id, refresh.id, None, system=True).refresh(hass)
        await runtime.async_set_native_grant(entry_id, user.id, refresh.id)


async def remove_management(hass, entry_id):
    """Remove only the dedicated HA system account, never a human admin."""
    async with hass.data.setdefault(AUTH_LOCK, Lock()):
        for user in await hass.auth.async_get_users():
            if system_user_matches(user, entry_id):
                await hass.auth.async_remove_user(user)


def autonomous_ready(hass, entry_id):
    """Configured execution path, not an assertion that current conditions pass."""
    from .guarded_action import SERVICE
    ledger = hass.data.get(EXECUTION_RUNTIME)
    ownership = hass.data.get(SCENARIO_RUNTIME)
    entry = hass.config_entries.async_get_entry(entry_id)
    return bool(active_binding(hass, entry_id) and entry is not None
                and entry.options.get(CONF_AUTONOMOUS_ALLOWED) is True
                and ledger is not None and ledger.ready and ownership is not None and ownership.ready
                and hass.services.has_service(DOMAIN, SERVICE))


def scenario_action_available(hass, binding, action):
    from .source_commands import resolve_command
    from .telemetry import TelemetryUnavailable
    if action == "notify":
        return hass.services.has_service("persistent_notification", "create")
    try:
        entity = resolve_command(hass, binding["entry_id"], action)
        state = hass.states.get(entity) if entity else None
        return bool(state is not None and state.state != "unavailable"
                    and hass.services.has_service("button", "press"))
    except (ValueError, TelemetryUnavailable):
        return False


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
        return scenario_action_available(hass, binding, spec["action"])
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
        grant = NativeGrant(entry_id, admin_id, refresh_id, None, system=True)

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
                                     lambda *args: scenario_execution_ready(hass, *args),
                                     lambda binding, action: scenario_action_available(hass, binding, action))
    except (SessionError, OwnershipError, SecurityStorageError):
        return None
