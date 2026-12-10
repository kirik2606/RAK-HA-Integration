"""Limited authenticated gateway on the existing HA HTTP listener.

Manual commands and explicitly delegated native scenario management are scoped.
No HA authentication credentials cross this view. Not a released API.
"""
import asyncio
from collections import Counter, deque
import ssl
from time import monotonic

from aiohttp import web
from hass_nabucasa import remote
from homeassistant.helpers.http import HomeAssistantView

from . import PAIRING_RUNTIME, SECURITY_RUNTIME, active_binding, binding_generation
from .const import DOMAIN
from .protocol import ProtocolError, serve_encrypted
from .security_store import SecurityStorageError
from .transport import TransportError, Tunnel, WS_MAX_MSG_SIZE
from .telemetry import Telemetry
from .history import History
from .journal import Journal
from .source_commands import CommandInspection
from .network_policy import network_peer
from .connection_log import ConnectionLog

MAX_CONNECTIONS = 8
MAX_PER_PEER = 2
MAX_STARTS = 30
START_WINDOW = 60
CERT_REFRESH = 24 * 60 * 60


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
    """Scoped inner TLS endpoint; no general HA proxy."""

    url = "/api/rak_ha/v1/connect"
    name = "api:rak_ha:connect"
    requires_auth = False
    cors_allowed = False

    def __init__(self, hass):
        self.hass = hass
        self.admission = Admission()
        self.connection_log = ConnectionLog()
        self._cert_lock = asyncio.Lock()
        self._certificate = None

    def live(self, store, pairing):
        return bool(self.hass.data.get(SECURITY_RUNTIME) is store
                    and self.hass.data.get(PAIRING_RUNTIME) is pairing
                    and self.hass.data.get(DOMAIN)
                    and store.ready)

    def scenario_adapter(self, session, permission):
        from .native_management import management_adapter
        return management_adapter(self.hass, session, permission)

    def autonomous_available(self, session):
        from .native_management import session_autonomous_ready
        return session_autonomous_ready(self.hass, session)

    async def tls_context(self, store):
        async with self._cert_lock:
            identity = store.identity()
            current = self._certificate
            if (current is None or current[0] is not store
                    or current[1] != identity or monotonic() >= current[2]):
                context, pem = await store.async_tls_context()
                current = (store, identity, monotonic() + CERT_REFRESH, context, pem)
                self._certificate = current
            return current[3], current[4]

    async def get(self, request):
        cloud = remote.is_cloud_request.get()
        record = self.connection_log.begin(request, cloud)
        peer = network_peer(request, self.hass.http.trusted_proxies,
                            cloud=cloud, mobile=True)
        if peer is None:
            record("network_policy", "denied_403")
            return web.Response(status=403, text="RAK HA: network policy denied")
        record("network_policy", "accepted")
        ws = web.WebSocketResponse(max_msg_size=WS_MAX_MSG_SIZE, compress=False)
        if not ws.can_prepare(request).ok:
            record("websocket_upgrade", "required_400")
            return web.Response(status=400, text="RAK HA: WebSocket upgrade required")
        # Ignore URL query and cookies completely. Neither is used for
        # authentication. Browser-origin upgrades, HA bearer credentials,
        # request bodies and forwarded metadata are still rejected.
        if request.can_read_body or any(name in request.headers for name in (
                "Origin", "Authorization", "Forwarded")):
            record("websocket_upgrade", "unsupported_headers_or_body_403")
            return web.Response(status=403, text="RAK HA: unsupported WebSocket request")
        store = self.hass.data.get(SECURITY_RUNTIME)
        pairing = self.hass.data.get(PAIRING_RUNTIME)
        if store is None or pairing is None or not self.live(store, pairing):
            record("runtime", "unavailable_503")
            return web.Response(status=503)
        if not self.admission.acquire(peer):
            record("admission", "limited_429")
            return web.Response(status=429)
        record("admission", "accepted")
        try:
            try:
                identity = store.identity()
                context, _pem = await self.tls_context(store)
            except SecurityStorageError:
                record("certificate", "unavailable_503")
                return web.Response(status=503)
            record("certificate", "ready")

            def live_connection():
                # A rotated key must invalidate even an idle, unpaired
                # connection established under the previous certificate.
                return self.live(store, pairing) and store.identity() == identity

            if not live_connection():
                record("runtime", "changed_503")
                return web.Response(status=503)
            try:
                await ws.prepare(request)
            except Exception:
                record("websocket_upgrade", "failed")
                raise
            record("websocket_upgrade", "accepted_101")
            try:
                async with asyncio.timeout(300):
                    await serve_encrypted(
                        Tunnel(ws, context), pairing, store,
                        lambda entry: live_connection() and active_binding(self.hass, entry),
                        live=live_connection,
                        telemetry=Telemetry(self.hass),
                        history=History(self.hass),
                        journal=Journal(self.hass),
                        scenarios=self.scenario_adapter,
                        command_inspection=CommandInspection(self.hass),
                        generation=lambda entry: binding_generation(self.hass, entry),
                        autonomous_available=self.autonomous_available,
                        diagnostic=record,
                    )
            except (ProtocolError, TransportError, ssl.SSLError, TimeoutError,
                    ConnectionError) as error:
                # Fixed classifications, not exception messages.
                reason = ("tls_error" if isinstance(error, ssl.SSLError)
                          else "timeout" if isinstance(error, TimeoutError)
                          else "protocol_error" if isinstance(error, ProtocolError)
                          else "transport_error" if isinstance(error, TransportError)
                          else "connection_error")
                record("connection", reason)
            finally:
                await ws.close()
                record("connection", "closed")
            return ws
        finally:
            self.admission.release(peer)
