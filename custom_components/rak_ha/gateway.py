"""Candidate HA HTTP view. NOT registered by the production integration.

Only the isolated CI fixture registers a subclass at a laboratory URL.
Direct local HTTP only for this experiment; WSS/proxy and Android pinning
are release blockers. No HA authentication credentials cross this view.
"""
import asyncio
from collections import Counter, deque
from ipaddress import ip_address, ip_network
import ssl
from time import monotonic

from aiohttp import web
from homeassistant.helpers.http import HomeAssistantView

from . import PAIRING_RUNTIME, SECURITY_RUNTIME, active_binding
from .const import DOMAIN
from .protocol import ProtocolError, serve_encrypted
from .security_store import SecurityStorageError
from .transport import TransportError, Tunnel, WS_MAX_MSG_SIZE
from .telemetry import Telemetry
from .history import History
from .journal import Journal
from .source_commands import CommandInspection

LOCAL_NETWORKS = tuple(ip_network(value) for value in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8",
    "::1/128", "fc00::/7",
))
MAX_CONNECTIONS = 8
MAX_PER_PEER = 2
MAX_STARTS = 30
START_WINDOW = 60
CERT_REFRESH = 24 * 60 * 60


def local_peer(value):
    try:
        addr = ip_address(value)
        if getattr(addr, "ipv4_mapped", None):
            addr = addr.ipv4_mapped
        if any(addr in network for network in LOCAL_NETWORKS):
            return str(addr)
    except (ValueError, TypeError):
        pass
    return None


class Admission:
    """Bound active peers and connection starts on the HA event loop."""

    def __init__(self, clock=monotonic):
        self.clock = clock
        self.active = Counter()
        self.starts = deque()

    def acquire(self, peer):
        now = self.clock()
        while self.starts and self.starts[0] <= now - START_WINDOW:
            self.starts.popleft()
        if (len(self.starts) >= MAX_STARTS
                or sum(self.active.values()) >= MAX_CONNECTIONS
                or self.active[peer] >= MAX_PER_PEER):
            return False
        self.starts.append(now)
        self.active[peer] += 1
        return True

    def release(self, peer):
        if self.active[peer] > 1:
            self.active[peer] -= 1
        else:
            self.active.pop(peer, None)


class GatewayView(HomeAssistantView):
    """No registration side effect; experimental direct-local route only."""

    url = "/api/rak_ha/v1/connect"
    name = "api:rak_ha:connect"
    requires_auth = False
    cors_allowed = False

    def __init__(self, hass):
        self.hass = hass
        self.admission = Admission()
        self._cert_lock = asyncio.Lock()
        self._certificate = None

    def live(self, store, pairing):
        return bool(self.hass.data.get(SECURITY_RUNTIME) is store
                    and self.hass.data.get(PAIRING_RUNTIME) is pairing
                    and self.hass.data.get(DOMAIN)
                    and store.ready)

    def scenario_adapter(self):
        # Only the disposable lab subclass supplies a native transport.
        return None

    async def tls_context(self, store):
        async with self._cert_lock:
            identity = store.identity()[0]
            current = self._certificate
            if (current is None or current[0] is not store
                    or current[1] != identity or monotonic() >= current[2]):
                context, pem = await store.async_tls_context()
                current = (store, identity, monotonic() + CERT_REFRESH, context, pem)
                self._certificate = current
            return current[3], current[4]

    async def get(self, request):
        # No forwarded traffic in this lab. Do not infer the original scheme
        # of an external reverse proxy from a private peer address.
        if (request.query_string or request.can_read_body
                or any(name in request.headers for name in (
                    "Origin", "Cookie", "Authorization", "Forwarded",
                    "X-Forwarded-For", "X-Forwarded-Proto", "X-Forwarded-Host",
                ))):
            return web.Response(status=403)
        peer = local_peer(request.remote)
        if peer is None:
            return web.Response(status=403)
        ws = web.WebSocketResponse(max_msg_size=WS_MAX_MSG_SIZE, compress=False)
        if not ws.can_prepare(request).ok:
            return web.Response(status=400)
        store = self.hass.data.get(SECURITY_RUNTIME)
        pairing = self.hass.data.get(PAIRING_RUNTIME)
        if store is None or pairing is None or not self.live(store, pairing):
            return web.Response(status=503)
        if not self.admission.acquire(peer):
            return web.Response(status=429)
        try:
            try:
                context, _pem = await self.tls_context(store)
            except SecurityStorageError:
                return web.Response(status=503)
            if not self.live(store, pairing):
                return web.Response(status=503)
            await ws.prepare(request)
            try:
                async with asyncio.timeout(300):
                    await serve_encrypted(
                        Tunnel(ws, context), pairing, store,
                        lambda entry: self.live(store, pairing) and active_binding(self.hass, entry),
                        live=lambda: self.live(store, pairing),
                        telemetry=Telemetry(self.hass),
                        history=History(self.hass),
                        journal=Journal(self.hass),
                        scenarios=self.scenario_adapter,
                        command_inspection=CommandInspection(self.hass),
                    )
            except (ProtocolError, TransportError, ssl.SSLError, TimeoutError,
                    ConnectionError):
                # No payloads or credential values in logs/errors.
                pass
            finally:
                await ws.close()
            return ws
        finally:
            self.admission.release(peer)
