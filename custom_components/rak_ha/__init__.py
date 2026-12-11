"""Development build: persistent security and limited authenticated read API."""
import logging

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryError

from .const import DOMAIN
from .pairing import Pairing
from .execution import ExecutionLedger, ExecutionError, MARKER as EXECUTION_MARKER
from .scenario_ownership import ScenarioOwnership, OwnershipError, MARKER as SCENARIO_MARKER
from .vehicles import binding_available, source_conflict
from .security_store import MARKER, SecurityStore, SecurityStorageError

SECURITY_RUNTIME = "rak_ha.security_runtime"
PAIRING_RUNTIME = "rak_ha.pairing_runtime"
EXECUTION_RUNTIME = "rak_ha.execution_runtime"
SCENARIO_RUNTIME = "rak_ha.scenario_runtime"
SCENARIO_OBSERVER = "rak_ha.scenario_observer"
GATEWAY_RUNTIME = "rak_ha.gateway_runtime"
RECOVERY_RUNTIME = "rak_ha.recovery_runtime"
_LOGGER = logging.getLogger(__name__)


def active_binding(hass, entry_id):
    gate = hass.data.get(RECOVERY_RUNTIME)
    if gate is None or not gate.initialized or gate.paused:
        return False
    entry = hass.config_entries.async_get_entry(entry_id)
    return bool(entry and entry.domain == DOMAIN
                and entry.state is ConfigEntryState.LOADED
                and entry_id in hass.data.get(DOMAIN, {})
                and binding_available(hass, entry.data)
                and not source_conflict(hass, entry.data, entry_id=entry_id))


def binding_generation(hass, entry_id):
    if not active_binding(hass, entry_id):
        return None
    return hass.data[DOMAIN][entry_id]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    from .recovery import RecoveryGate
    gate = hass.data.get(RECOVERY_RUNTIME)
    if gate is None:
        gate = hass.data[RECOVERY_RUNTIME] = RecoveryGate(hass)
    await gate.async_initialize()
    runtime = hass.data.get(SECURITY_RUNTIME)
    if runtime is None:
        runtime = hass.data[SECURITY_RUNTIME] = SecurityStore(hass)
    try:
        server_id = await runtime.async_initialize()
    except SecurityStorageError:
        raise ConfigEntryError("RAK HA security storage requires recovery") from None
    ledger = hass.data.get(EXECUTION_RUNTIME)
    if ledger is None:
        ledger = hass.data[EXECUTION_RUNTIME] = ExecutionLedger(hass)
    try:
        await ledger.async_initialize(server_id)
    except ExecutionError:
        raise ConfigEntryError("RAK HA execution ledger requires recovery") from None
    scenarios = hass.data.get(SCENARIO_RUNTIME)
    if scenarios is None:
        scenarios = hass.data[SCENARIO_RUNTIME] = ScenarioOwnership(hass)
    try:
        await scenarios.async_initialize(server_id)
    except OwnershipError:
        raise ConfigEntryError("RAK HA scenario metadata requires recovery") from None
    if any(key not in entry.data for key in (MARKER, EXECUTION_MARKER, SCENARIO_MARKER)):
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, MARKER: server_id, EXECUTION_MARKER: server_id,
                         SCENARIO_MARKER: server_id})
    if SCENARIO_OBSERVER not in hass.data:
        from .native_lifecycle import NativeDeletionObserver
        hass.data[SCENARIO_OBSERVER] = NativeDeletionObserver(hass, scenarios)
    if PAIRING_RUNTIME not in hass.data:
        hass.data[PAIRING_RUNTIME] = Pairing(runtime, lambda entry_id: active_binding(hass, entry_id))
    from .guarded_action import SERVICE, register_guarded_action
    if not hass.services.has_service(DOMAIN, SERVICE):
        register_guarded_action(hass)
    # Local TLS listener is independent of HA's HTTP server. The HA
    # view is for the verified external HTTPS proxy route only.
    if GATEWAY_RUNTIME not in hass.data:
        from homeassistant.const import EVENT_HOMEASSISTANT_STOP
        from .gateway import RestGateway
        from .connection_log import DownloadConnectionLogView
        gateway = RestGateway(hass)
        hass.http.register_view(gateway)
        hass.http.register_view(DownloadConnectionLogView)
        hass.data[GATEWAY_RUNTIME] = gateway
        async def stop_gateway(_event):
            await gateway.stop()
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, stop_gateway)
    gateway = hass.data[GATEWAY_RUNTIME]
    await gateway.start(runtime)
    # HA setup, never a phone request, provisions the restricted server identity.
    if not gate.paused:
        from .native_management import ensure_management
        try:
            await ensure_management(hass, entry.entry_id)
        except (OwnershipError, SecurityStorageError, ValueError):
            _LOGGER.warning("RAK HA native scenario management unavailable")
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = object()
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    entries = hass.data.get(DOMAIN)
    if entries is not None:
        entries.pop(entry.entry_id, None)
        # Unload invalidates live adapters by binding generation. The
        # integration-owned system authorization persists through a reload.
        pairing = hass.data.get(PAIRING_RUNTIME)
        if pairing is not None:
            await pairing.cancel_entry(entry.entry_id)
        if not entries:
            gateway = hass.data.get(GATEWAY_RUNTIME)
            if gateway is not None:
                await gateway.stop()
            from .guarded_action import SERVICE
            hass.services.async_remove(DOMAIN, SERVICE)
            hass.data.pop(DOMAIN, None)
            hass.data.pop(PAIRING_RUNTIME, None)
            hass.data.pop(SECURITY_RUNTIME, None)
            hass.data.pop(EXECUTION_RUNTIME, None)
            observer = hass.data.pop(SCENARIO_OBSERVER, None)
            if observer is not None:
                await observer.close()
            hass.data.pop(SCENARIO_RUNTIME, None)
    return True


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove the dedicated system account and entry's authorization reference."""
    from .native_management import remove_management
    await remove_management(hass, entry.entry_id)
    runtime = hass.data.get(SECURITY_RUNTIME)
    if runtime is None:
        runtime = SecurityStore(hass)
        try:
            await runtime.async_initialize()
        except SecurityStorageError:
            return
    try:
        await runtime.async_set_native_grant(entry.entry_id)
    except SecurityStorageError:
        # A failed store remains closed; the removed entry cannot authorize
        # any request. Preserve the recovery evidence rather than reset it.
        return
