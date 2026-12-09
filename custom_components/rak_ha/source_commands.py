"""Fixed source button mapping and explicit manual requests; no automatic sending."""
from . import active_binding, EXECUTION_RUNTIME
from .const import CONF_SOURCE_ID
from .commands import CommandExecutor, CommandDenied
from .execution import vehicle_scope
from .sessions import SessionError
from .telemetry import Field, TelemetryUnavailable, resolve_entity

COMMAND_FIELDS = {
    "guard_on": Field("button", "guard_on"),
    "guard_off": Field("button", "guard_off"),
    "start": Field("button", "autolaunch_on"),
    "stop": Field("button", "autolaunch_off"),
}


def resolve_command(hass, entry_id, action):
    if not isinstance(action, str) or action not in COMMAND_FIELDS:
        raise ValueError("Unsupported command")
    if not active_binding(hass, entry_id):
        raise TelemetryUnavailable
    entry = hass.config_entries.async_get_entry(entry_id)
    return resolve_entity(hass, entry.data, COMMAND_FIELDS[action])


class CommandInspection:
    """One instance per connection; all connections share a per-car busy set."""

    def __init__(self, hass):
        self.hass = hass
        self.executor = None
        self.session = None

    def reset(self):
        if self.executor is not None:
            self.executor.offers.clear()
        self.executor = None
        self.session = None

    def _target(self, session, action):
        if action not in COMMAND_FIELDS:
            raise ValueError("Unsupported command")
        entry_id = session.authorized_entry("command." + action)
        entry = self.hass.config_entries.async_get_entry(entry_id)
        scope = vehicle_scope(entry.data[CONF_SOURCE_ID])
        entity_id = resolve_command(self.hass, entry_id, action)
        state = self.hass.states.get(entity_id) if entity_id else None
        if (state is None or state.state == "unavailable"
                or not self.hass.services.has_service("button", "press")):
            raise CommandDenied("Command entity unavailable")
        return scope, entity_id

    def _ledger(self):
        ledger = self.hass.data.get(EXECUTION_RUNTIME)
        if ledger is None or not ledger.ready:
            raise CommandDenied("Ledger unavailable")
        return ledger

    def check(self, session, action):
        session.authorized_entry("command." + action)
        try:
            self._target(session, action)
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

    def prepare(self, session, action):
        scope, _ = self._target(session, action)
        ledger = self._ledger()
        # A new explicit preparation invalidates older outstanding offers.
        self.reset()
        self.session = session

        def authorize(owner, expected_scope, operation):
            try:
                current_scope, _ = self._target(session, operation)
                return (owner == session.connection_id and current_scope == expected_scope
                        and self.hass.data.get(EXECUTION_RUNTIME) is ledger and ledger.ready)
            except (CommandDenied, SessionError, TelemetryUnavailable, ValueError):
                return False

        async def send(expected_scope, operation):
            if not authorize(session.connection_id, expected_scope, operation):
                raise CommandDenied
            current_scope, entity_id = self._target(session, operation)
            if current_scope != expected_scope:
                raise CommandDenied
            # Fixed HA service, exact registry-verified entity, one call.
            # The phone cannot provide a service name or entity_id.
            await self.hass.services.async_call(
                "button", "press", {"entity_id": entity_id}, blocking=True)
            return True

        executor = CommandExecutor(ledger, authorize, lambda scope, action: True, send)
        executor.busy = self.hass.data.setdefault("rak_ha.manual_command_busy", set())
        offer = executor.offer(session.connection_id, scope, action)
        self.executor = executor
        return {"offer_id": offer, "action": action, "expires_in": 30}

    async def execute(self, session, offer_id):
        if self.executor is None or self.session is not session:
            raise CommandDenied
        return await self.executor.execute(session.connection_id, offer_id)
