"""Internal command executor candidate; no registered HA service or route.

All inputs originate from trusted server-side code. There is deliberately no
real button sender and no automatic execution path. The sender injected by
CI is a synthetic coroutine. Manual policy is deny-by-default until the
existing client semantics and reliable source evidence are verified.
"""
import asyncio
from dataclasses import dataclass
from time import monotonic
from uuid import uuid4

from .execution import ACTIONS, ExecutionError, vehicle_scope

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
    def __init__(self, ledger, authorize, evidence, send, *, clock=monotonic):
        self.ledger = ledger
        self.authorize = authorize
        self.evidence = evidence
        self.send = send
        self.clock = clock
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
        if (action not in ACTIONS or len(self.offers) >= MAX_OFFERS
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
        if (offer.deadline <= self.clock() or scope in self.busy
                or not self._allowed(owner, scope, action)):
            raise CommandDenied
        self.busy.add(scope)
        try:
            attempt = await self.ledger.async_reserve_manual(scope, action)
            if not self._allowed(owner, scope, action):
                await self.ledger.async_finish(scope, attempt, "blocked")
                return {"attempt_id": attempt, "status": "blocked"}
            # Exactly one adapter invocation. Cancellation/timeout or any
            # uncertain failure must never trigger a retry or claim success.
            try:
                async with asyncio.timeout(10):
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


def current_source_safety(_snapshot, _action, *, automatic=False):
    """Production source cannot establish sufficient evidence today.

    HA state timestamps and a zero speed/RPM are not proof of safe parking,
    source freshness, remote-start mode or absence of driver control.
    This conservative predicate does not invent mandatory new sensors.
    """
    return False
