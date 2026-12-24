"""Manual command executor and mandatory autonomous command boundary."""
import asyncio
from dataclasses import dataclass
from time import monotonic
from datetime import datetime, timezone
from math import isfinite
from uuid import uuid4

from .execution import MANUAL_ACTIONS, ExecutionError, vehicle_scope

OFFER_TTL = 30
MAX_OFFERS = 32


class CommandDenied(Exception):
    """No command was authorized."""


@dataclass(frozen=True, slots=True)
class Offer:
    owner: str
    scope: str
    action: str
    deadline: float


class CommandExecutor:
    def __init__(self, ledger, authorize, evidence, send, *, clock=monotonic, ack_timeout=10):
        self.ledger = ledger
        self.authorize = authorize
        self.evidence = evidence
        self.send = send
        self.clock = clock
        self.ack_timeout = ack_timeout
        self.offers = {}
        self.busy = set()

    def _allowed(self, owner, scope, action):
        # The evidence callback is a trusted internal policy, not a phone flag.
        return (self.ledger.ready and self.authorize(owner, scope, action) is True
                and self.evidence(scope, action) is True)

    def offer(self, owner, scope, action):
        now = self.clock()
        self.offers = {key: value for key, value in self.offers.items()
                       if value.deadline > now}
        if (action not in MANUAL_ACTIONS or len(self.offers) >= MAX_OFFERS
                or scope in self.busy or not self._allowed(owner, scope, action)):
            raise CommandDenied
        key = str(uuid4())
        self.offers[key] = Offer(owner, scope, action, now + OFFER_TTL)
        return key

    async def execute(self, owner, offer_id):
        # An offer is consumed once, before any await. The chosen command is
        # immutable and no client-supplied service/entity/action is accepted.
        offer = self.offers.get(offer_id)
        if offer is None or offer.owner != owner:
            raise CommandDenied
        del self.offers[offer_id]
        scope, action = offer.scope, offer.action
        if offer.deadline <= self.clock() or scope in self.busy:
            raise CommandDenied
        self.busy.add(scope)
        try:
            if getattr(self.ledger, "writing", False) is True:
                # A disjoint car may currently be persisting a reservation. Never
                # dispatch from a previous snapshot or extend the original offer.
                try:
                    async with asyncio.timeout(max(0, offer.deadline - self.clock())):
                        await self.ledger.async_wait_for_commit()
                except TimeoutError:
                    raise CommandDenied from None
            if offer.deadline <= self.clock() or not self._allowed(owner, scope, action):
                raise CommandDenied
            attempt = await self.ledger.async_reserve_manual(scope, action)
            if offer.deadline <= self.clock() or not self._allowed(owner, scope, action):
                await self.ledger.async_finish(scope, attempt, "blocked")
                return {"attempt_id": attempt, "status": "blocked"}
            # Exactly one adapter invocation. Cancellation/timeout or any
            # uncertain failure must never trigger a retry or claim success.
            try:
                async with asyncio.timeout(self.ack_timeout):
                    accepted = await self.send(scope, action)
            except Exception:
                return {"attempt_id": attempt, "status": "unknown"}
            if accepted is not True:
                return {"attempt_id": attempt, "status": "unknown"}
            try:
                await self.ledger.async_finish(scope, attempt, "sent")
            except ExecutionError:
                return {"attempt_id": attempt, "status": "unknown"}
            return {"attempt_id": attempt, "status": "sent"}
        finally:
            self.busy.discard(scope)


def automatic_motion_reason(snapshot):
    """Use the source's available speed; do not claim physical freshness.

    A missing/invalid reading is never zero. The owner explicitly chose
    not to require a per-field physical timestamp from the existing HA
    source. This is a best-effort movement veto, not proof of parking.
    """
    fields = snapshot.get("fields", {}) if isinstance(snapshot, dict) else {}
    speed = fields.get("speed")
    if not isinstance(speed, dict):
        return "motion_unknown"
    value = speed.get("value")
    if type(value) not in (int, float) or not isfinite(value) or value < 0:
        return "motion_unknown"
    if value > 0:
        return "vehicle_moving"
    if speed.get("quality") not in ("valid", "unverified"):
        return "motion_unknown"
    return None


def automatic_source_reason(snapshot, action, *, session_independent=False):
    fields = snapshot.get("fields", {}) if isinstance(snapshot, dict) else {}

    def reported(key):
        row = fields.get(key)
        if isinstance(row, dict) and row.get("quality") in ("valid", "unverified"):
            return row.get("value")
        return None

    if action in ("guard_on", "guard_off"):
        guard = reported("guard")
        if type(guard) is not bool:
            return "guard_state_unknown"
        if action == "guard_off" and (guard is False or reported("central_lock") is True):
            return "already_open"
        if action == "guard_on" and guard is True:
            return "already_guarded"
        return None
    reason = automatic_motion_reason(snapshot)
    if reason is not None:
        return reason
    if not session_independent and reported("connection") is not True:
        return "connection_unavailable"
    rpm, ignition = reported("rpm"), reported("ignition")
    if type(rpm) not in (int, float) or not isfinite(rpm) or rpm < 0 or type(ignition) is not bool:
        return "engine_state_unknown"
    if action == "start":
        if rpm != 0 or ignition:
            return "engine_already_on"
        # This is the explicitly configured remote-start command, not a
        # declaration that the car is parked in a safe environment.
        return None
    if action == "stop":
        # The owner confirms that the source's dedicated remote-start
        # cancellation does not stop a vehicle under driver control.
        # Independently require the agreed observed HA conditions. Do not
        # claim these observations prove physical parking or lock state.
        if rpm <= 0:
            return "engine_not_running"
        if reported("central_lock") is not False or fields["central_lock"].get("assumed_state") is True:
            return "vehicle_not_locked"
        if reported("guard") is not True:
            return "guard_not_enabled"
        return None
    return "unsupported_action"


def current_source_safety(snapshot, action, *, automatic=False):
    return automatic and automatic_source_reason(snapshot, action) is None
