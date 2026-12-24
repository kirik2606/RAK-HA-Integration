"""Internal connection-bound sessions, with no network endpoint.

The server supplies a fresh connection ID for each completed inner TLS
handshake. The caller must keep the Session on that connection, never
accept a session or connection ID from a request as proof of identity.
"""
from base64 import urlsafe_b64encode
from dataclasses import dataclass
import json
import secrets
from time import monotonic

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from .security_store import canonical_uuid

CHALLENGE_TTL = 30
SESSION_TTL = 900


class SessionError(Exception):
    """Authentication refused."""


def encode(value):
    return urlsafe_b64encode(value).decode("ascii").rstrip("=")


def auth_message(server_id, client_id, connection_id, nonce):
    return json.dumps(
        ["RAK-HA-auth-lab-v1", server_id, client_id, connection_id, nonce],
        separators=(",", ":"), ensure_ascii=True,
    ).encode("ascii")


@dataclass(frozen=True, slots=True)
class Challenge:
    client_id: str
    server_id: str
    nonce: str
    deadline: float


class ConnectionSession:
    """One instance per encrypted connection, owned by a single coroutine."""

    def __init__(self, store, binding_valid, clock=monotonic, *, generation=None):
        self.store = store
        self.binding_valid = binding_valid
        self.generation = generation or (lambda entry: True if binding_valid(entry) else None)
        self.clock = clock
        self.connection_id = secrets.token_urlsafe(32)
        self._challenge = None
        self._client = None
        self._entry = None
        self._generation = None
        self._deadline = 0
        self._closed = False

    def _reset(self):
        self._challenge = None
        self._client = self._entry = None
        self._generation = None
        self._deadline = 0

    def close(self):
        self._reset()
        self._closed = True

    def challenge(self, client_id):
        # Reauthentication invalidates the previous grant immediately.
        self._reset()
        if self._closed or not self.store.ready:
            raise SessionError("Authentication unavailable")
        try:
            canonical_uuid(client_id)
        except (ValueError, TypeError, AttributeError):
            raise SessionError("Authentication unavailable") from None
        server_id, _ = self.store.identity()
        nonce = secrets.token_urlsafe(32)
        self._challenge = Challenge(client_id, server_id, nonce,
                                    self.clock() + CHALLENGE_TTL)
        # Do not distinguish an unknown ID from a known ID at challenge time.
        return {"server_id": server_id, "client_id": client_id,
                "connection_id": self.connection_id, "nonce": nonce}

    def authenticate(self, signature):
        attempt = self._challenge
        self._reset()
        if (self._closed or attempt is None or self.clock() >= attempt.deadline
                or not isinstance(signature, bytes) or len(signature) > 80):
            raise SessionError("Authentication refused")
        identity = self.store.client_identity(attempt.client_id)
        if identity is None or not self.binding_valid(identity[0]):
            raise SessionError("Authentication refused")
        entry, pem = identity
        if not self.store.ready or self.store.identity()[0] != attempt.server_id:
            raise SessionError("Authentication refused")
        try:
            key = serialization.load_pem_public_key(pem.encode("ascii"))
            key.verify(signature, auth_message(attempt.server_id, attempt.client_id,
                       self.connection_id, attempt.nonce), ec.ECDSA(hashes.SHA256()))
        except (InvalidSignature, ValueError, TypeError):
            raise SessionError("Authentication refused") from None
        generation = self.generation(entry)
        if generation is None:
            raise SessionError("Authentication refused")
        self._generation = generation
        self._client, self._entry = attempt.client_id, entry
        self._deadline = self.clock() + SESSION_TTL

    def authorization_write_pending(self):
        return (not self._closed and self._client is not None
                and getattr(self.store, "writing", False) is True and self.clock() < self._deadline
                and self.binding_valid(self._entry) and self.generation(self._entry) is self._generation)

    def _active(self):
        if self._closed or self._client is None:
            return False
        if self.authorization_write_pending():
            return False  # keep authentication, never old grants, during an atomic save
        if (self.clock() >= self._deadline
                or not self.store.ready or not self.binding_valid(self._entry)
                or self.generation(self._entry) is not self._generation
                or self.store.client_identity(self._client) is None):
            self._reset()
            return False
        return True

    def authenticated(self):
        return self._active()

    def permits(self, permission):
        if not self._active():
            return False
        return self.store.permits(self._client, self._entry, permission)

    def authorized_entry(self, permission):
        if not self.permits(permission):
            raise SessionError("Permission denied")
        return self._entry

    def admitted_vehicle_read(self):
        """Read-only predicate for ONE already submitted bounded vehicle refresh.

        A transport close does not revoke a grant. This predicate cannot mint
        credentials, authorize other operations, or extend the original TTL.
        """
        entry = self.authorized_entry("vehicle.read")
        client, generation, store = self._client, self._generation, self.store
        epoch = store.read_epoch(client)
        deadline = min(self._deadline, self.clock() + 90)
        def allowed():
            return (self.clock() < deadline and store.ready and self.binding_valid(entry)
                    and self.generation(entry) is generation and store.permits(client, entry, "vehicle.read")
                    and store.read_epoch(client) is epoch)
        return allowed

    def capabilities(self):
        """Report current scoped permissions, without returning HA identifiers."""
        from .security_store import PERMISSIONS

        if not self._active():
            raise SessionError("Authentication required")
        return {"permissions": sorted(p for p in PERMISSIONS if self.permits(p)),
                "vehicle_data_available": False, "commands_available": False,
                "scenarios_available": False}
