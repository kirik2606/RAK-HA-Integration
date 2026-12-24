"""HTTPS JSON operation API; no RAK HA WebSocket or nested TLS."""
import asyncio
from collections import Counter, deque
from dataclasses import dataclass, field
import json
import re
import secrets
from time import monotonic

from aiohttp import web
from hass_nabucasa import remote
from homeassistant.helpers.http import HomeAssistantView
from homeassistant.helpers.event import async_track_time_interval
from datetime import timedelta

from . import PAIRING_RUNTIME, SECURITY_RUNTIME, active_binding, binding_generation
from .const import DOMAIN
from .protocol import Protocol, ProtocolError, decode_request, MAX_REQUEST_BYTES, MAX_REQUESTS
from .telemetry import Telemetry
from .refresh import VehicleRefresh
from .history import History
from .journal import Journal
from .source_commands import CommandInspection
from .network_policy import network_peer, local_peer
from .connection_log import ConnectionLog
from .https_listener import LocalHttps

PATH = "/api/rak_ha/v2/{operation}"
SESSION_HEADER = "X-RAK-Session"
MAX_SESSIONS = 64
MAX_PER_PEER = 8
MAX_STARTS = 60
MAX_PEER_STARTS = 24
START_WINDOW = 60
SESSION_TTL = 900
PENDING_TTL = 60
REQUEST_TIMEOUT = 30


@dataclass(slots=True)
class ApiSession:
    protocol: Protocol
    peer: str
    route: str
    store: object
    identity: tuple
    deadline: float
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    count: int = 0


class RestGateway(HomeAssistantView):
    url = PATH
    name = "api:rak_ha:v2"
    requires_auth = False
    cors_allowed = False

    def __init__(self, hass, *, port_key=None):
        self.hass = hass
        self.connection_log = ConnectionLog()
        self.vehicle_refresh = VehicleRefresh(hass, running=lambda: self.running)
        self.listener = LocalHttps(hass, self.local_post, **({'port_key': port_key} if port_key else {}))
        self.sessions = {}
        self.starts = deque()
        self._sweep_cancel = None
        self.running = False
        self._next_refresh = 0

    async def start(self, store):
        self.running = True
        await self.listener.start(store)
        if self._sweep_cancel is None:
            self._sweep_cancel = async_track_time_interval(
                self.hass, self._sweep, timedelta(seconds=30))

    async def _sweep(self, _now):
        self.prune()
        store = self.hass.data.get(SECURITY_RUNTIME)
        if store is not None and monotonic() >= self._next_refresh:
            self._next_refresh = monotonic() + 1800
            await self.listener.refresh(store)

    async def stop(self):
        self.running = False
        if self._sweep_cancel is not None:
            self._sweep_cancel()
            self._sweep_cancel = None
        await self.listener.stop()
        for token, session in list(self.sessions.items()):
            # Never close a dispatcher underneath an in-flight mutation.
            if not session.lock.locked():
                self.drop(token)

    def live(self, session):
        store = self.hass.data.get(SECURITY_RUNTIME)
        return bool(self.running and store is session.store and store.ready
                    and self.hass.data.get(DOMAIN)
                    and store.identity() == session.identity
                    and monotonic() < session.deadline
                    and not session.protocol.closed)

    def waiting_for_store(self, session):
        """Keep transport only. Authorization/data are unusable until durable."""
        store = self.hass.data.get(SECURITY_RUNTIME)
        return bool(self.running and store is session.store and getattr(store, "writing", False) is True
                    and self.hass.data.get(DOMAIN) and monotonic() < session.deadline
                    and not session.protocol.closed)

    def drop(self, token):
        session = self.sessions.pop(token, None)
        if session is not None:
            session.protocol.close()

    def prune(self):
        for token, session in list(self.sessions.items()):
            if not session.lock.locked() and not self.live(session) and not self.waiting_for_store(session):
                self.drop(token)
        now = monotonic()
        while self.starts and self.starts[0][0] <= now - START_WINDOW:
            self.starts.popleft()

    def scenario_adapter(self, session, permission):
        from .native_management import management_adapter
        return management_adapter(self.hass, session, permission)

    def autonomous_available(self, session):
        from .native_management import session_autonomous_ready
        return session_autonomous_ready(self.hass, session)

    def new_session(self, peer, route):
        self.prune()
        store = self.hass.data.get(SECURITY_RUNTIME)
        pairing = self.hass.data.get(PAIRING_RUNTIME)
        if not self.running or store is None or not store.ready or pairing is None or not self.hass.data.get(DOMAIN):
            return 503, None
        active = Counter(s.peer for s in self.sessions.values())
        if (len(self.sessions) >= MAX_SESSIONS or active[peer] >= MAX_PER_PEER
                or len(self.starts) >= MAX_STARTS
                or sum(p == peer for _, p in self.starts) >= MAX_PEER_STARTS):
            return 429, None
        self.starts.append((monotonic(), peer))
        token = secrets.token_urlsafe(32)
        protocol = Protocol(pairing, store, lambda entry: active_binding(self.hass, entry),
                            Telemetry(self.hass), History(self.hass), Journal(self.hass),
                            self.scenario_adapter, CommandInspection(self.hass),
                            lambda entry: binding_generation(self.hass, entry),
                            self.autonomous_available, vehicle_refresh=self.vehicle_refresh)
        self.sessions[token] = ApiSession(protocol, peer, route, store, store.identity(),
                                          monotonic() + PENDING_TTL)
        return 201, {"api_version": 2, "session": token, "expires_in": PENDING_TTL}

    @staticmethod
    def response(status, data=None):
        return web.json_response(data if data is not None else {"error": {
            400: "invalid_request", 403: "forbidden", 404: "not_found",
            409: "busy", 413: "too_large", 429: "limited", 503: "unavailable"
        }.get(status, "unavailable")}, status=status,
            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})

    async def local_post(self, request):
        return await self.handle(request, request.match_info["operation"], local=True)

    async def post(self, request, operation):
        return await self.handle(request, operation, local=False)

    async def handle(self, request, operation, *, local):
        cloud = False if local else remote.is_cloud_request.get()
        record = self.connection_log.begin(request, cloud)
        if local:
            # This socket is always TLS. Never accept forwarding claims on it.
            peer = (local_peer(request.remote) if request.secure and request.transport is not None
                    and request.transport.get_extra_info("ssl_object") is not None
                    and not any(k in request.headers for k in ("Forwarded", "X-Forwarded-For",
                    "X-Forwarded-Proto", "X-Forwarded-Host")) else None)
        else:
            peer = (network_peer(request, self.hass.http.trusted_proxies, cloud=cloud)
                    if request.scheme == "https" else None)
        if peer is None:
            record("network_policy", "denied_403")
            return self.response(403)
        record("network_policy", "accepted")
        if (request.query_string or any(k in request.headers for k in
                ("Origin", "Cookie", "Authorization", "Content-Encoding", "Transfer-Encoding"))
                or request.content_type != "application/json"):
            record("http_request", "invalid_400")
            return self.response(400)
        size = request.content_length
        if size is None or size <= 0 or size > MAX_REQUEST_BYTES:
            return self.response(413 if size is not None and size > MAX_REQUEST_BYTES else 400)
        try:
            async with asyncio.timeout(10):
                raw = await request.read()
        except (TimeoutError, ConnectionError, web.HTTPRequestEntityTooLarge):
            return self.response(400)
        if len(raw) != size:
            return self.response(400)
        route = "local" if local else "external"
        if operation == "session":
            if raw.strip() != b"{}" or SESSION_HEADER in request.headers:
                return self.response(400)
            status, data = self.new_session(peer, route)
            record("session", "created_201" if status == 201 else "denied")
            return self.response(status, data)
        try:
            parsed = decode_request(raw)
            if parsed["op"] != operation:
                raise ProtocolError
        except ProtocolError:
            record("http_request", "invalid_400")
            return self.response(400)
        self.prune()
        token = request.headers.get(SESSION_HEADER, "")
        if len(request.headers.getall(SESSION_HEADER, [])) != 1 or not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
            return self.response(403)
        session = self.sessions.get(token)
        if (session is not None and session.peer == peer and session.route == route
                and self.waiting_for_store(session)):
            return self.response(503)
        if session is None or session.peer != peer or session.route != route or not self.live(session):
            record("session", "denied_403")
            return self.response(403)
        if session.lock.locked():
            return self.response(409)
        async with session.lock:
            try:
                if not self.live(session) or session.count >= MAX_REQUESTS:
                    return self.response(403)
                session.count += 1
                stage = (operation if operation in ("server.info", "auth.challenge", "auth.prove",
                    "pair.begin", "pair.prove", "capabilities", "session.close") else "authenticated_api")
                record(stage, "received")
                async with asyncio.timeout(REQUEST_TIMEOUT):
                    result = await session.protocol.dispatch(raw)
                record(stage, "ok" if result["ok"] else result["error"])
                if operation == "auth.prove" and result["ok"]:
                    session.deadline = monotonic() + SESSION_TTL
                elif operation == "auth.challenge":
                    # Reauthentication resets the previous authenticated grant.
                    session.deadline = monotonic() + PENDING_TTL
                return self.response(200, result)
            except ProtocolError:
                session.protocol.close()
                record("http_request", "protocol_error")
                return self.response(400)
            except asyncio.CancelledError:
                session.protocol.close()
                raise
            except (TimeoutError, ConnectionError):
                session.protocol.close()
                record("http_request", "interrupted")
                # A mutation may already have run. The client must not retry.
                return self.response(503)
            finally:
                if (not self.live(session) and not self.waiting_for_store(session)
                        or session.count >= MAX_REQUESTS):
                    self.drop(token)
