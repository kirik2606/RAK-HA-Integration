"""Strict operation dispatcher shared by HTTPS sessions."""
import base64
import binascii
import json
import re
import secrets

from .pairing import PairingError, b64
from .security_store import SecurityStorageError, canonical_uuid
from .sessions import ConnectionSession, SessionError
from .telemetry import TelemetryUnavailable, LOCATION
from .events import Subscription
from .execution import ExecutionError
from .commands import CommandDenied
from .const import NATIVE_CACHED_AUTOSTART, NATIVE_MANUAL_TECEL_START, NATIVE_RETAINED_START
from .scenario_ownership import OwnershipError
from .scenario_catalog import SCHEMA_VERSION
from .sensor_catalog import VERSION as SENSOR_CATALOG_VERSION

MAX_REQUEST_BYTES = 8192
MAX_REQUESTS = 64
MAX_AUTH_ATTEMPTS = 6

_OPERATIONS = {
    "server.info": set(),
    "pair.begin": {"invitation_id", "invitation", "public_key"},
    "pair.prove": {"invitation_id", "signature"},
    "auth.challenge": {"client_id"},
    "auth.prove": {"signature"},
    "capabilities": set(),
    "vehicle.state": set(),
    "vehicle.state_extended": set(),
    "vehicle.refresh": set(),
    "vehicle.location": set(),
    "vehicle.history": {"field", "start", "end"},
    "vehicle.subscribe": {"scope"},
    "vehicle.events": set(),
    "vehicle.unsubscribe": set(),
    "command.status": {"action", "attempt_id"},
    "command.check": {"action"},
    "command.prepare": {"action"},
    "command.execute": {"offer_id", "confirm"},
    "scenario.results": {"before"},
    "scenario.list": set(),
    "scenario.create": {"spec"},
    "scenario.get": {"scenario_id"},
    "scenario.copy": {"scenario_id", "name"},
    "scenario.delete": {"scenario_id", "confirm"},
    "scenario.disable": {"scenario_id"},
    "scenario.enable": {"scenario_id"},
    "scenario.schema": set(),
    "scenario.create_dynamic": {"spec"},
    "scenario.get_dynamic": {"scenario_id"},
    "scenario.copy_dynamic": {"scenario_id", "name"},
    "scenario.enable_dynamic": {"scenario_id"},
    "session.close": set(),
}


class ProtocolError(Exception):
    """Malformed or unsupported request."""


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ProtocolError("Duplicate field")
        result[key] = value
    return result


def _reject_constant(_value):
    raise ProtocolError("Invalid constant")


def valid_argument(key, value):
    if key == "spec":
        return type(value) is dict
    if key == "confirm":
        return type(value) is bool
    return isinstance(value, str) and len(value) <= 512


def decode_request(raw):
    if not isinstance(raw, bytes) or not 0 < len(raw) <= MAX_REQUEST_BYTES:
        raise ProtocolError("Invalid request size")
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_pairs,
                           parse_constant=_reject_constant)
        if not isinstance(value, dict):
            raise ValueError
        op = value.get("op")
        rid = value.get("id")
        has_basis = "authorization_basis" in value
        exact_basis = (op == "command.prepare"
                       and value.get("authorization_basis") == NATIVE_CACHED_AUTOSTART)
        generation_basis = (op == "command.prepare" and value.get("action") == "start"
                          and value.get("authorization_basis") in (NATIVE_RETAINED_START, NATIVE_MANUAL_TECEL_START)
                          and isinstance(value.get("proof_generation"), str)
                          and re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}",
                                           value["proof_generation"]) is not None)
        if (not isinstance(op, str) or op not in _OPERATIONS
                or type(rid) is not int or not 1 <= rid <= 2147483647
                or (has_basis and not (exact_basis or generation_basis))
                or set(value) != {"id", "op"} | _OPERATIONS[op]
                    | ({"authorization_basis", "proof_generation"} if generation_basis
                       else {"authorization_basis"} if exact_basis else set())
                or any(not valid_argument(k, value[k]) for k in _OPERATIONS[op])):
            raise ValueError
        return value
    except (ValueError, TypeError, RecursionError, UnicodeError) as error:
        raise ProtocolError("Invalid request") from None


def decode_b64(value, max_length):
    if not value or not re.fullmatch(r"[A-Za-z0-9_-]+", value):
        raise ProtocolError("Invalid encoding")
    try:
        raw = base64.b64decode(value + "=" * (-len(value) % 4),
                               altchars=b"-_", validate=True)
    except (ValueError, binascii.Error):
        raise ProtocolError("Invalid encoding") from None
    if not 0 < len(raw) <= max_length or b64(raw) != value:
        raise ProtocolError("Invalid encoding")
    return raw


class Protocol:
    def __init__(self, pairing, store, binding_valid, telemetry=None, history=None, journal=None, scenarios=lambda session, permission: None, command_inspection=None, generation=None, autonomous_available=lambda session: False, vehicle_refresh=None):
        self.pairing = pairing
        self.telemetry = telemetry
        self.vehicle_refresh = vehicle_refresh
        self.history = history
        self.journal = journal
        self.scenarios = scenarios
        self.autonomous_available = autonomous_available
        self.command_inspection = command_inspection
        self.store = store
        self.session = ConnectionSession(store, binding_valid, generation=generation)
        self.channel = secrets.token_bytes(32)
        self.last_id = 0
        self.attempts = 0
        self.closed = False
        self.invitation_id = None
        self.subscription = None

    def _unsubscribe(self):
        if self.subscription is not None:
            self.subscription.close()
            self.subscription = None

    def close(self):
        self._unsubscribe()
        if self.command_inspection is not None:
            self.command_inspection.reset()
        self.session.close()
        self.closed = True

    def _count_attempt(self):
        self.attempts += 1
        if self.attempts > MAX_AUTH_ATTEMPTS:
            self.close()
            raise ProtocolError("Attempt limit")

    async def dispatch(self, raw):
        if self.closed:
            raise ProtocolError("Connection closed")
        request = decode_request(raw)
        rid, op = request["id"], request["op"]
        if rid <= self.last_id:
            self.close()
            raise ProtocolError("Request ID must increase")
        self.last_id = rid
        try:
            if op == "server.info":
                result = {"api_version": 2, "server_id": self.store.identity()[0]}
            elif op == "pair.begin":
                self._count_attempt()
                if self.invitation_id is not None:
                    raise ProtocolError("One pairing per connection")
                key = canonical_uuid(request["invitation_id"])
                public = decode_b64(request["public_key"], 256)
                challenge = await self.pairing.begin(key, request["invitation"], public, self.channel)
                self.invitation_id = key
                result = {"challenge": challenge, "channel": b64(self.channel)}
            elif op == "pair.prove":
                key = canonical_uuid(request["invitation_id"])
                if key != self.invitation_id:
                    raise ProtocolError("Pairing mismatch")
                code = await self.pairing.prove(key, decode_b64(request["signature"], 80), self.channel)
                candidate = await self.pairing.verified_client_id(key, self.channel)
                result = {"code": code, "client_id": candidate, "approval_required": True}
            elif op == "auth.challenge":
                self._unsubscribe()
                if self.command_inspection is not None:
                    self.command_inspection.reset()
                self._count_attempt()
                result = self.session.challenge(request["client_id"])
            elif op == "auth.prove":
                self._unsubscribe()
                if self.command_inspection is not None:
                    self.command_inspection.reset()
                self.session.authenticate(decode_b64(request["signature"], 80))
                result = {"authenticated": True, "expires_in": 900}
            elif op == "capabilities":
                result = self.session.capabilities()
                result["vehicle_data_available"] = (
                    self.telemetry is not None and self.session.permits("vehicle.read"))
                result["scenario_management_available"] = any(
                    self.scenarios(self.session, permission) is not None
                    for permission in ("scenario.read", "scenario.create", "scenario.delete", "scenario.control")
                    if self.session.permits(permission))
                result["vehicle_refresh_available"] = (
                    self.vehicle_refresh is not None and self.session.permits("vehicle.read")
                    and self.vehicle_refresh.available(self.session))
                reset_idle = getattr(self.vehicle_refresh, "resets_idle", None)
                result["vehicle_refresh_resets_idle"] = bool(
                    result["vehicle_refresh_available"] and callable(reset_idle)
                    and reset_idle(self.session) is True)
                result["sensor_catalog_version"] = SENSOR_CATALOG_VERSION if result["vehicle_data_available"] else 0
                result["scenario_schema_version"] = SCHEMA_VERSION
                result["scenarios_available"] = self.autonomous_available(self.session)
                result["commands_available"] = (self.command_inspection is not None
                    and self.command_inspection.available(self.session))
                if self.command_inspection is not None:
                    result["additional_action_catalog_version"] = 1
                    result["additional_actions"] = self.command_inspection.additional_catalog(self.session)
                    result["manual_session_actions"] = self.command_inspection.manual_session_actions(self.session)
                    result["manual_command_actions"] = self.command_inspection.manual_command_actions(self.session)
                    result["tecel_session_closed"] = self.command_inspection.session_closed(self.session)
                    result["tecel_session_independent"] = self.command_inspection.tecel_session_independent(self.session)
                    result["native_cached_autostart_actions"] = self.command_inspection.native_cached_autostart_actions(self.session)
                    retained_offer = getattr(self.command_inspection, "native_retained_start_offer", None)
                    if callable(retained_offer):
                        retained = retained_offer(self.session)
                        if retained is not None:
                            result["native_retained_start"] = retained
                    manual_offer = getattr(self.command_inspection, "native_manual_tecel_start_offer", None)
                    if callable(manual_offer):
                        manual = manual_offer(self.session)
                        if manual is not None:
                            result["native_manual_tecel_start"] = manual
                result["events_available"] = (
                    self.telemetry is not None and self.session.permits("vehicle.events")
                    and (self.session.permits("vehicle.read") or self.session.permits("vehicle.location")))
                result["history_available"] = (
                    self.history is not None and self.history.available()
                    and self.session.permits("vehicle.history"))
                result["location_available"] = (
                    self.telemetry is not None and self.session.permits("vehicle.location"))
            elif op in ("vehicle.state", "vehicle.location"):
                permission = "vehicle.read" if op == "vehicle.state" else "vehicle.location"
                entry_id = self.session.authorized_entry(permission)
                if self.telemetry is None:
                    raise TelemetryUnavailable
                result = self.telemetry.snapshot(entry_id, location=op == "vehicle.location", display=True)
                self.session.authorized_entry(permission)
            elif op == "vehicle.state_extended":
                entry_id = self.session.authorized_entry("vehicle.read")
                if self.telemetry is None:
                    raise TelemetryUnavailable
                location = self.session.permits("vehicle.location")
                if location:
                    self.session.authorized_entry("vehicle.location")
                result = self.telemetry.extended_snapshot(entry_id, location_allowed=location)
                self.session.authorized_entry("vehicle.read")
                if location:
                    self.session.authorized_entry("vehicle.location")
            elif op == "vehicle.refresh":
                self.session.authorized_entry("vehicle.read")
                status = (await self.vehicle_refresh.request(self.session)
                          if self.vehicle_refresh is not None else "unavailable")
                result = {"status": status}
            elif op == "vehicle.history":
                entry_id = self.session.authorized_entry("vehicle.history")
                key = request["field"]
                if key in LOCATION:
                    self.session.authorized_entry("vehicle.location")
                if self.history is None:
                    raise TelemetryUnavailable
                result = await self.history.read(entry_id, key, request["start"], request["end"])
                self.session.authorized_entry("vehicle.history")
                if key in LOCATION:
                    self.session.authorized_entry("vehicle.location")
            elif op == "vehicle.subscribe":
                self._unsubscribe()
                if self.telemetry is None:
                    raise TelemetryUnavailable
                self.subscription = Subscription(
                    self.telemetry.hass, self.telemetry, self.session, request["scope"])
                result = self.subscription.initial()
            elif op == "vehicle.events":
                if self.subscription is None:
                    raise SessionError("Subscription required")
                result = await self.subscription.next()
            elif op == "vehicle.unsubscribe":
                self._unsubscribe()
                result = {"closed": True}
            elif op == "command.check":
                if self.command_inspection is None:
                    raise TelemetryUnavailable
                result = self.command_inspection.check(self.session, request["action"])
            elif op == "command.prepare":
                if self.command_inspection is None:
                    raise TelemetryUnavailable
                wait = getattr(self.command_inspection, "wait_for_ledger", None)
                if callable(wait):
                    await wait(self.session, request["action"])
                if request.get("authorization_basis") == NATIVE_CACHED_AUTOSTART:
                    result = self.command_inspection.prepare(self.session, request["action"], native_cached=True)
                elif request.get("authorization_basis") == NATIVE_MANUAL_TECEL_START:
                    prepare = getattr(self.command_inspection, "prepare_manual_tecel_start", None)
                    if not callable(prepare):
                        raise CommandDenied
                    result = prepare(self.session, request["proof_generation"])
                elif request.get("authorization_basis") == NATIVE_RETAINED_START:
                    result = self.command_inspection.prepare(self.session, request["action"], native_retained=True,
                                                             proof_generation=request["proof_generation"])
                else:
                    result = self.command_inspection.prepare(self.session, request["action"])
            elif op == "command.execute":
                if self.command_inspection is None or request["confirm"] is not True:
                    raise SessionError("Confirmation required")
                result = await self.command_inspection.execute(self.session, request["offer_id"])
            elif op == "command.status":
                if self.journal is None:
                    raise TelemetryUnavailable
                result = self.journal.command_status(self.session, request["action"], request["attempt_id"])
            elif op == "scenario.schema":
                permission = "scenario.create" if self.session.permits("scenario.create") else "scenario.read"
                self.session.authorized_entry(permission)
                adapter = self.scenarios(self.session, permission)
                if adapter is None:
                    raise OwnershipError("Native scenario management unavailable")
                result = adapter.schema(self.session, permission)
            elif op in ("scenario.list", "scenario.create", "scenario.get", "scenario.copy", "scenario.delete",
                        "scenario.disable", "scenario.enable", "scenario.create_dynamic",
                        "scenario.get_dynamic", "scenario.copy_dynamic", "scenario.enable_dynamic"):
                extended = op.endswith("_dynamic")
                if extended:
                    op = op.removesuffix("_dynamic")
                # The provider is supplied by trusted server code only.
                permission = {"scenario.list": "scenario.read", "scenario.get": "scenario.read",
                              "scenario.copy": "scenario.create", "scenario.create": "scenario.create",
                              "scenario.delete": "scenario.delete", "scenario.disable": "scenario.control",
                              "scenario.enable": "scenario.control"}[op]
                self.session.authorized_entry(permission)
                adapter = self.scenarios(self.session, permission)
                if adapter is None:
                    raise OwnershipError("Native scenario management unavailable")
                if op == "scenario.list":
                    result = {"scenarios": await adapter.list(self.session)}
                elif op == "scenario.create":
                    result = await adapter.create(self.session, request["spec"], extended=True) if extended else await adapter.create(self.session, request["spec"])
                elif op == "scenario.get":
                    result = await adapter.get(self.session, request["scenario_id"], extended=True) if extended else await adapter.get(self.session, request["scenario_id"])
                elif op == "scenario.copy":
                    result = await adapter.copy(self.session, request["scenario_id"], request["name"], extended=True) if extended else await adapter.copy(self.session, request["scenario_id"], request["name"])
                elif op == "scenario.delete":
                    if request["confirm"] is not True:
                        raise SessionError("Confirmation required")
                    result = await adapter.delete(self.session, request["scenario_id"])
                else:
                    if extended:
                        result = await adapter.control(self.session, request["scenario_id"], True, extended=True)
                    else:
                        result = await adapter.control(self.session, request["scenario_id"], op == "scenario.enable")
            elif op == "scenario.results":
                if self.journal is None:
                    raise TelemetryUnavailable
                result = self.journal.scenario_results(self.session, request["before"])
            elif op == "session.close":
                self.close()
                result = {"closed": True}
            else:
                raise ProtocolError("Unsupported operation")
        except (PairingError, SessionError, CommandDenied, ValueError, TypeError):
            return {"id": rid, "ok": False, "error": "forbidden"}
        except (TelemetryUnavailable, ExecutionError, OwnershipError):
            return {"id": rid, "ok": False, "error": "unavailable"}
        except SecurityStorageError:
            self.close()
            return {"id": rid, "ok": False, "error": "unavailable"}
        return {"id": rid, "ok": True, "result": result}

