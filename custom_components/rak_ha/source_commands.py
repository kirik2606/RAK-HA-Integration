"""Fixed source button mapping and explicit manual requests; no automatic sending."""
from dataclasses import dataclass, field

from . import active_binding, EXECUTION_RUNTIME
from .const import (CONF_SOURCE_ID, CONF_SOURCE_ENTRY, NATIVE_CACHED_AUTOSTART,
                    NATIVE_MANUAL_TECEL_START, NATIVE_RETAINED_START, CONF_DEVICE_ID, PRIMARY_SOURCE_DOMAIN, source_domain)
from .telemetry import exact_native_provider
from .commands import CommandExecutor, CommandDenied
from .execution import EXTRA_ACTIONS, vehicle_scope
from .security_store import canonical_uuid
from .sessions import SessionError
from .telemetry import (Field, TelemetryUnavailable, exact_phase_source, native_cached_phase_current,
                        phase_car_client, phase_command, phase_provider, phase_registered, resolve_entity,
                       retained_start_proof)

COMMAND_FIELDS = {
    "guard_on": Field("button", "guard_on"),
    "guard_off": Field("button", "guard_off"),
    "start": Field("button", "autolaunch_on"),
    "stop": Field("button", "autolaunch_off"),
    **{action: Field("button", action) for action in EXTRA_ACTIONS},
}


def resolve_command(hass, entry_id, action):
    if not isinstance(action, str) or action not in COMMAND_FIELDS:
        raise ValueError("Unsupported command")
    if not active_binding(hass, entry_id):
        raise TelemetryUnavailable
    entry = hass.config_entries.async_get_entry(entry_id)
    if action in EXTRA_ACTIONS and source_domain(entry.data) != PRIMARY_SOURCE_DOMAIN:
        return None
    return resolve_entity(hass, entry.data, COMMAND_FIELDS[action])


PROVIDER_COMMANDS = {"guard_on": "GuardOn", "guard_off": "GuardOff",
                     "start": "AutolaunchOn", "stop": "AutolaunchOff"}


EXTRA_PROVIDER_COMMANDS = {"autolaunch_extend": "AutolaunchExtend", "trunk_open": "TrunkOpen",
                           "search_on": "SearchOn", "search_off": "SearchOff",
                           "heater_on": "HeaterOn", "heater_off": "HeaterOff",
                           "trunk_close": "TrunkClose", "heater_extend": "HeaterProlongate", "preheat_on": "PreHeatOn", "preheat_off": "PreHeatOff", "fan_on": "FanOn", "fan_off": "FanOff", "video_on": "VideoRecorderOn", "video_off": "VideoRecorderOff", "comfort_on": "SeasonalComfortOn", "comfort_off": "SeasonalComfortOff", "alarm_on": "AlarmOn", "alarm_off": "AlarmOff", "siren_on": "SirenOn", "siren_off": "SirenOff", "autolaunch_combined": "AutolaunchCombined"}


def extra_source_ready(hass, binding, action):
    """Only the exact bound RAK Car source can advertise additional readiness."""
    if source_domain(binding) != PRIMARY_SOURCE_DOMAIN or action not in EXTRA_PROVIDER_COMMANDS:
        return False
    coordinator = hass.data.get(PRIMARY_SOURCE_DOMAIN, {}).get(binding[CONF_SOURCE_ENTRY])
    client = getattr(coordinator, "client", None)
    ready = getattr(client, "additional_command_ready", None)
    if not callable(ready):
        return False
    devices = [d["device_id"] for d in getattr(coordinator, "catalog", ())
               if str(d.get("device_id")) == binding[CONF_SOURCE_ID]]
    return len(devices) == 1 and ready(devices[0], EXTRA_PROVIDER_COMMANDS[action]) is True


def _gateway_extension_target(hass, binding):
    """Existing registered Extend action only, routed into the bound provider lock."""
    if source_domain(binding) != PRIMARY_SOURCE_DOMAIN:
        return None
    coordinator = hass.data.get(PRIMARY_SOURCE_DOMAIN, {}).get(binding[CONF_SOURCE_ENTRY])
    client = getattr(coordinator, "client", None)
    send = getattr(client, "send_gateway_extension", None)
    if not callable(send):
        return None
    devices = [d["device_id"] for d in getattr(coordinator, "catalog", ())
               if str(d.get("device_id")) == binding[CONF_SOURCE_ID]]
    # Capture client identity as well as the callable (which might be shared).
    return (id(client), devices[0], send) if len(devices) == 1 else None


def explicit_session_device(hass, binding):
    """Resolve the same explicit manual route across Connected/Disconnected."""
    if source_domain(binding) != PRIMARY_SOURCE_DOMAIN:
        return None
    coordinator = hass.data.get(PRIMARY_SOURCE_DOMAIN, {}).get(binding[CONF_SOURCE_ENTRY])
    client = getattr(coordinator, "client", None)
    if client is None or getattr(client, "provider", "prizrak") != "prizrak":
        return None
    available = getattr(client, "manual_command_available", None)
    send = getattr(client, "send_manual_command", None)
    if not callable(available) or not callable(send):
        return None
    # Catalog is filtered by the source entry (including hidden devices).
    devices = [d["device_id"] for d in getattr(coordinator, "catalog", ())
               if str(d.get("device_id")) == binding[CONF_SOURCE_ID]]
    if len(devices) != 1:
        return None
    device = devices[0]
    return client, device


def command_session_independent(hass, binding):
    """Only the bound source may declare its own command transport policy."""
    target = explicit_session_device(hass, binding)
    return target is not None and getattr(target[0], "command_session_independent", False) is True


def closed_session_device(hass, binding):
    target = explicit_session_device(hass, binding)
    if target is None:
        return None
    client, device = target
    return target if getattr(client, "device_states", {}).get(device, {}).get("connection_state") == "Disconnected" else None


def explicit_command_target(hass, binding, action):
    if action not in PROVIDER_COMMANDS:
        return None
    target = explicit_session_device(hass, binding)
    if target is None:
        return None
    client, device = target
    command = PROVIDER_COMMANDS[action]
    return (client, device, command) if client.manual_command_available(device, command) is True else None


def manual_session_target(hass, binding, action):
    """Opt-in adapter on the exact bound RAK Car source, never a scenario path."""
    if action not in PROVIDER_COMMANDS:
        return None
    target = closed_session_device(hass, binding)
    if target is None:
        return None
    client, device = target
    command = PROVIDER_COMMANDS[action]
    return (client, device, command) if client.manual_command_available(device, command) is True else None


@dataclass(frozen=True, slots=True)
class _ManualTecelRoute:
    """Local identity, held strongly until confirmation, never sent to the phone."""
    entry: str
    source_entry: str
    registry_device: str
    scope: str
    entity: str
    device_type: type
    device: int | str
    client_id: int
    client: object = field(compare=False)


class CommandInspection:
    """One instance per connection; all connections share a per-car busy set."""

    def __init__(self, hass):
        self.hass = hass
        self.executor = None
        self.session = None
        self._negotiated_manual_start = None

    def reset(self):
        if self.executor is not None:
            self.executor.offers.clear()
        self.executor = None
        self.session = None
        self._negotiated_manual_start = None

    def _target(self, session, action, *, extension_readiness=True, native_cached=False, native_retained=False, proof_generation=None):
        if action not in COMMAND_FIELDS:
            raise ValueError("Unsupported command")
        entry_id = session.authorized_entry("command." + action)
        if native_retained and (native_cached or action != "start"):
            raise CommandDenied("Retained start basis unavailable")
        if (native_cached or native_retained) and (action not in {"start", "stop"} or not session.permits("vehicle.read")
                              or session.authorized_entry("vehicle.read") != entry_id):
            raise CommandDenied("Native cached-action read scope unavailable")
        if action in EXTRA_ACTIONS and (not session.permits("vehicle.read") or session.authorized_entry("vehicle.read") != entry_id):
            raise CommandDenied("Additional command read scope unavailable")
        entry = self.hass.config_entries.async_get_entry(entry_id)
        scope = vehicle_scope(entry.data[CONF_SOURCE_ID])
        entity_id = resolve_command(self.hass, entry_id, action)
        state = self.hass.states.get(entity_id) if entity_id else None
        if state is None or not self.hass.services.has_service("button", "press"):
            raise CommandDenied("Command entity unavailable")
        if (action in EXTRA_ACTIONS and (action != "autolaunch_extend" or extension_readiness)
                and not extra_source_ready(self.hass, entry.data, action)):
            raise CommandDenied("Additional command unavailable")
        if action == "autolaunch_extend":
            manual = _gateway_extension_target(self.hass, entry.data)
            # Older RAK Car versions do not have the guarded adapter. Never
            # fall back to their native HA button for an Android Extend.
            if manual is None or state.state == "unavailable":
                raise CommandDenied("Guarded extension unavailable")
        else:
            if native_retained:
                target = exact_phase_source(self.hass, entry.data)
                proof = retained_start_proof(self.hass, entry.data)
                if (proof is None or target is None
                        or proof_generation is not None and proof.get("proof_generation") != proof_generation
                        or not callable(getattr(target[0], "send_retained_manual_start", None))):
                    raise CommandDenied("Retained start not authorized")
                manual = (*target, proof["proof_generation"])
            else:
                manual = explicit_command_target(self.hass, entry.data, action)
            if action in ("start", "stop"):
                native = phase_car_client(self.hass, entry.data)
                provider = phase_provider(native)
                tecel_adapter = getattr(native, "tecel_autostart_phase_supported", False) is True
                typed = native is not None and phase_registered(self.hass, entry.data)
                if tecel_adapter or typed or provider == "zont":
                    if (provider == "prizrak" and manual is None
                            or not phase_command(self.hass, entry.data, action, tecel_adapter=tecel_adapter)):
                        # Do not bypass explicit Tecel provider denial via HA's native button.
                        raise CommandDenied("Remote-start phase unavailable")
            if state.state == "unavailable" and manual is None:
                raise CommandDenied("Command entity unavailable")
        if native_cached:
            # This exact native adapter owns current cached readiness and repeats
            # it at dispatch. Never downgrade to the HA button or a legacy route.
            target = exact_phase_source(self.hass, entry.data)
            if (manual is None or target is None or manual[0] is not target[0]
                    or type(manual[1]) is not type(target[1]) or manual[1] != target[1]
                    or phase_provider(target[0]) != "prizrak"
                    or getattr(target[0], "tecel_autostart_phase_supported", False) is not True
                    or getattr(target[0], "command_session_independent", False) is not True
                    or not native_cached_phase_current(self.hass, entry.data, action)):
                raise CommandDenied("Native cached action unavailable")
        return scope, entity_id, manual

    def _ledger(self):
        ledger = self.hass.data.get(EXECUTION_RUNTIME)
        if ledger is None or not ledger.ready:
            raise CommandDenied("Ledger unavailable")
        return ledger

    async def wait_for_ledger(self, session, action):
        # Wait only for an ordinary contention once, not for damaged storage.
        session.authorized_entry("command." + action)
        ledger = self.hass.data.get(EXECUTION_RUNTIME)
        if getattr(ledger, "writing", False) is True:
            await ledger.async_wait_for_commit()

    def check(self, session, action):
        session.authorized_entry("command." + action)
        try:
            self._target(session, action)
            if getattr(self.hass.data.get(EXECUTION_RUNTIME), "writing", False) is True:
                return {"action": action, "available": False,
                        "reason": "temporarily_busy", "execution_available": False}
            self._ledger()
        except (CommandDenied, TelemetryUnavailable):
            return {"action": action, "available": False,
                    "reason": "command_entity_unavailable", "execution_available": False}
        return {"action": action, "available": True,
                "reason": "manual_confirmation_required", "execution_available": True}

    def available(self, session):
        for action in COMMAND_FIELDS:
            if session.permits("command." + action) and self.check(session, action)["available"]:
                return True
        return False

    def additional_catalog(self, session):
        """Stable logical IDs only; read and each command permission are required."""
        if not session.permits("vehicle.read"):
            return []
        rows = []
        for action in sorted(EXTRA_ACTIONS):
            if not session.permits("command." + action):
                continue
            try:
                entry_id = session.authorized_entry("command." + action)
                if session.authorized_entry("vehicle.read") != entry_id:
                    continue
                if resolve_command(self.hass, entry_id, action) is None:
                    continue
                rows.append({"id": action, "available": self.check(session, action)["available"]})
            except (CommandDenied, TelemetryUnavailable, SessionError, ValueError):
                continue
        return rows

    def tecel_session_independent(self, session):
        if not session.permits("vehicle.read"):
            return False
        try:
            entry_id = session.authorized_entry("vehicle.read")
            if not active_binding(self.hass, entry_id):
                return False
            entry = self.hass.config_entries.async_get_entry(entry_id)
            return command_session_independent(self.hass, entry.data)
        except (SessionError, TelemetryUnavailable, ValueError):
            return False

    def session_closed(self, session):
        if not session.permits("vehicle.read"):
            return False
        try:
            entry_id = session.authorized_entry("vehicle.read")
            if not active_binding(self.hass, entry_id):
                return False
            entry = self.hass.config_entries.async_get_entry(entry_id)
            entity = resolve_entity(self.hass, entry.data, Field("binary_sensor", "connection"))
            state = self.hass.states.get(entity) if entity else None
            return (state is not None and state.state == "off"
                    and closed_session_device(self.hass, entry.data) is not None)
        except (SessionError, TelemetryUnavailable, ValueError):
            return False

    def manual_command_actions(self, session):
        """Explicit authenticated actions independent of vehicle session enum."""
        actions = []
        for action in COMMAND_FIELDS:
            if not session.permits("command." + action):
                continue
            try:
                self._ledger()
                if self._target(session, action)[2] is not None:
                    actions.append(action)
            except (CommandDenied, TelemetryUnavailable, SessionError, ValueError):
                continue
        return actions

    def native_cached_autostart_actions(self, session):
        """Opt-in, exact current Start/Stop offers, never a new provider read."""
        actions = []
        for action in ("start", "stop"):
            if not session.permits("command." + action):
                continue
            try:
                self._ledger()
                scope, _, _ = self._target(session, action, native_cached=True)
                if scope not in self.hass.data.get("rak_ha.manual_command_busy", ()):
                    actions.append(action)
            except (CommandDenied, SessionError, TelemetryUnavailable, ValueError):
                continue
        return actions

    def _manual_tecel_route(self, session):
        """Resolve only a registered, enabled command on this authorized Car binding."""
        entry_id = session.authorized_entry("command.start")
        if session.authorized_entry("vehicle.read") != entry_id or not active_binding(self.hass, entry_id):
            raise CommandDenied
        entry = self.hass.config_entries.async_get_entry(entry_id)
        if entry is None:
            raise CommandDenied
        data = entry.data
        target = exact_phase_source(self.hass, data)
        entity = resolve_entity(self.hass, data, COMMAND_FIELDS["start"])
        if target is None or entity is None:
            raise CommandDenied
        client, device = target
        if (phase_provider(client) != "prizrak" or not command_session_independent(self.hass, data)
                or not callable(getattr(client, "manual_tecel_start_generation", None))
                or not callable(getattr(client, "send_manual_tecel_start", None))):
            raise CommandDenied
        return _ManualTecelRoute(entry_id, data[CONF_SOURCE_ENTRY], data[CONF_DEVICE_ID],
            vehicle_scope(data[CONF_SOURCE_ID]), entity, type(device), device, id(client), client)

    @staticmethod
    def _manual_generation(route):
        # Adapter owns actual provider authority, explicit vetoes and source-session
        # lifecycle. A token is not evidence that the physical engine is off.
        return canonical_uuid(route.client.manual_tecel_start_generation(route.device))

    def native_manual_tecel_start_offer(self, session):
        self._negotiated_manual_start = None
        try:
            ledger = self._ledger()
            route = self._manual_tecel_route(session)
            if route.scope in self.hass.data.get("rak_ha.manual_command_busy", ()):
                return None
            generation = self._manual_generation(route)
            self._negotiated_manual_start = (session, route, ledger, generation)
            return {"basis": NATIVE_MANUAL_TECEL_START, "action": "start",
                    "proof_generation": generation}
        except (CommandDenied, SessionError, TelemetryUnavailable, ValueError):
            return None

    def prepare_manual_tecel_start(self, session, generation):
        negotiated = self._negotiated_manual_start
        if negotiated is None or negotiated[0] is not session or negotiated[3] != generation:
            raise CommandDenied
        _, route, ledger, _ = negotiated

        def bound():
            try:
                return (self.session is session and self.executor is executor and self._ledger() is ledger
                        and self._manual_tecel_route(session) == route)
            except (CommandDenied, SessionError, TelemetryUnavailable, ValueError):
                return False

        def authorize(owner, scope, action):
            if owner != session.connection_id or scope != route.scope or action != "start" or not bound():
                return False
            try:
                return self._manual_generation(route) == generation
            except (CommandDenied, SessionError, TelemetryUnavailable, ValueError):
                return False

        async def send(scope, action):
            if not authorize(session.connection_id, scope, action):
                raise CommandDenied
            # The adapter repeats its provider/vehicle checks under its I/O lock,
            # then calls bound() there to catch concurrent HA revocation/rebinding.
            return await route.client.send_manual_tecel_start(route.device, generation, bound) is True

        self.reset()
        executor = CommandExecutor(ledger, authorize, lambda scope, action: True, send)
        executor.busy = self.hass.data.setdefault("rak_ha.manual_command_busy", set())
        self.session, self.executor = session, executor
        offer = executor.offer(session.connection_id, route.scope, "start")
        return {"action": "start", "offer_id": offer, "expires_in": 30,
                "authorization_basis": NATIVE_MANUAL_TECEL_START, "proof_generation": generation}

    def native_retained_start_offer(self, session):
        try:
            self._ledger()
            scope, _, _ = self._target(session, "start", native_retained=True)
            if scope in self.hass.data.get("rak_ha.manual_command_busy", ()):
                return None
            entry = self.hass.config_entries.async_get_entry(session.authorized_entry("command.start"))
            proof = retained_start_proof(self.hass, entry.data)
            if proof is not None:
                return {"basis": NATIVE_RETAINED_START, "action": "start", **proof}
        except (CommandDenied, SessionError, TelemetryUnavailable, ValueError):
            return None
        return None

    def manual_session_actions(self, session):
        actions = []
        for action in COMMAND_FIELDS:
            if not session.permits("command." + action):
                continue
            try:
                self._ledger()
                entry = self.hass.config_entries.async_get_entry(session.authorized_entry("command." + action))
                if (closed_session_device(self.hass, entry.data) is not None
                        and self._target(session, action)[2] is not None):
                    actions.append(action)
            except (CommandDenied, TelemetryUnavailable, SessionError, ValueError):
                continue
        return actions

    def prepare(self, session, action, *, native_cached=False, native_retained=False, proof_generation=None):
        if native_retained and (not isinstance(proof_generation, str) or not proof_generation):
            raise CommandDenied("Retained start proof required")
        scope, entity, manual = self._target(session, action, native_cached=native_cached,
                                             native_retained=native_retained, proof_generation=proof_generation)
        ledger = self._ledger()
        # A new explicit preparation invalidates older outstanding offers.
        self.reset()
        self.session = session

        def authorize(owner, expected_scope, operation, *, extension_readiness=True):
            try:
                current_scope, current_entity, current_manual = self._target(
                    session, operation, extension_readiness=extension_readiness,
                    native_cached=native_cached, native_retained=native_retained, proof_generation=proof_generation)
                return (owner == session.connection_id and current_scope == expected_scope
                        and current_entity == entity and current_manual == manual
                        and self.hass.data.get(EXECUTION_RUNTIME) is ledger and ledger.ready)
            except (CommandDenied, SessionError, TelemetryUnavailable, ValueError):
                return False

        async def send(expected_scope, operation):
            if not authorize(session.connection_id, expected_scope, operation):
                raise CommandDenied
            current_scope, entity_id, current_manual = self._target(
                session, operation, native_cached=native_cached, native_retained=native_retained, proof_generation=proof_generation)
            if current_scope != expected_scope or entity_id != entity or current_manual != manual:
                raise CommandDenied
            if operation == "autolaunch_extend":
                _client_identity, device, extension = current_manual

                def locked_authorize():
                    # Car owns the live timing predicate under its I/O lock.
                    # Reassert only exact local authority/identity here, not
                    # lock-sensitive provider readiness and not another I/O.
                    return (self.session is session and authorize(
                        session.connection_id, expected_scope, operation,
                        extension_readiness=False))

                return await extension(device, locked_authorize) is True
            if current_manual is not None:
                client, device, command = current_manual
                if native_retained:
                    return await client.send_retained_manual_start(device, command) is True
                return await client.send_manual_command(device, command) is True
            # Fixed HA service, exact registry-verified entity, one call.
            # The phone cannot provide a service name or entity_id.
            await self.hass.services.async_call(
                "button", "press", {"entity_id": entity_id}, blocking=True)
            return True

        entry = self.hass.config_entries.async_get_entry(session.authorized_entry("command." + action))
        # StarLine's native adapter can spend 15s polling its original ACK.
        # This is one actuator call, not a second attempt or physical confirmation.
        timeout = 20 if exact_native_provider(self.hass, entry.data) == "starline" else 10
        executor = CommandExecutor(ledger, authorize, lambda scope, action: True, send, ack_timeout=timeout)
        executor.busy = self.hass.data.setdefault("rak_ha.manual_command_busy", set())
        offer = executor.offer(session.connection_id, scope, action)
        self.executor = executor
        result = {"offer_id": offer, "action": action, "expires_in": 30}
        if native_cached:
            result["authorization_basis"] = NATIVE_CACHED_AUTOSTART
        if native_retained:
            result["authorization_basis"] = NATIVE_RETAINED_START
            result["proof_generation"] = proof_generation
        return result

    async def execute(self, session, offer_id):
        if self.executor is None or self.session is not session:
            raise CommandDenied
        return await self.executor.execute(session.connection_id, offer_id)
