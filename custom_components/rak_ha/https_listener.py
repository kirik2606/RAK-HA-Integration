"""One independently encrypted local HTTP listener per HA process."""
import asyncio
from ipaddress import ip_address
import socket
from urllib.parse import urlsplit
from time import monotonic

from aiohttp import web
from homeassistant.components import network
from homeassistant.helpers.storage import Store

from .network_policy import local_peer

PORT_KEY = "rak_ha.https_port"
PORTS = tuple(range(8443, 8454))
HOST = "0.0.0.0"


def choose_socket(saved=None):
    """Bind the socket itself, not a check followed by a racing bind."""
    candidates = ([saved] if type(saved) is int and 1024 <= saved <= 65535 else [])
    candidates += [p for p in PORTS if p not in candidates]
    candidates.append(0)  # OS-selected ephemeral port, saved on success.
    for port in candidates:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((HOST, port))
            sock.listen(64)
            sock.setblocking(False)
            return sock
        except OSError:
            sock.close()
    raise OSError("No available HTTPS socket")


def eligible_ip(value):
    try:
        addr = ip_address(value)
        return str(addr) if addr.version == 4 and local_peer(str(addr)) and not addr.is_loopback else None
    except (ValueError, TypeError):
        return None


async def discover_addresses(hass):
    """HA-selected adapters and default source; never guess an Internet host."""
    adapters = await network.async_get_adapters(hass)
    addresses = []
    for adapter in adapters:
        if adapter["enabled"]:
            for item in adapter["ipv4"]:
                if (addr := eligible_ip(item["address"])) and addr not in addresses:
                    addresses.append(addr)
    try:
        preferred = eligible_ip(await network.async_get_source_ip(hass))
    except Exception:
        preferred = None
    if preferred in addresses:
        addresses.remove(preferred)
        addresses.insert(0, preferred)
    return addresses


class LocalHttps:
    def __init__(self, hass, handler, *, port_key=PORT_KEY):
        self.hass = hass
        self.handler = handler
        self.store = Store(hass, 1, port_key, private=True, atomic_writes=True)
        self.runner = None
        self.port = None
        self.addresses = []
        self.failure = None
        self.context = None
        self.identity = None
        self.refresh_at = 0
        self.certificate_pem = None
        self.lock = asyncio.Lock()

    def origin(self, hint=""):
        if self.port is None or not self.addresses or self.failure is not None:
            return ""
        # Preserve a known configured HA interface as a routing hint, never
        # its old HTTP port. Otherwise prefer HA's default enabled adapter.
        try:
            host = urlsplit(hint).hostname
        except ValueError:
            host = None
        addr = host if host in self.addresses else self.addresses[0]
        return f"https://{addr}:{self.port}"

    async def start(self, security):
        async with self.lock:
            if self.runner is not None:
                return
            sock = None
            runner = None
            try:
                self.addresses = await discover_addresses(self.hass)
                context, pem = await security.async_tls_context(("127.0.0.1", *self.addresses))
                self.context = context
                self.certificate_pem = pem
                self.identity = security.identity()
                self.refresh_at = monotonic() + 86400
                # New handshakes select the current renewed context. Existing
                # TLS connections are unaffected. The callback also runs for
                # IP literals without a DNS SNI name.
                def select_context(ssl_object, _name, _initial_context):
                    if self.context is not None:
                        ssl_object.context = self.context
                context.sni_callback = select_context
                previous = await self.store.async_load()
                saved = previous.get("port") if isinstance(previous, dict) else None
                sock = choose_socket(saved)
                port = sock.getsockname()[1]
                app = web.Application(client_max_size=8192)
                app.router.add_post("/api/rak_ha/v2/{operation}", self.handler)
                runner = web.AppRunner(app, access_log=None, shutdown_timeout=10)
                await runner.setup()
                await web.SockSite(runner, sock, ssl_context=context).start()
                if saved != port:
                    await self.store.async_save({"port": port})
                self.runner, self.port = runner, port
                self.failure = None if self.addresses else "no_enabled_lan_ipv4"
            except asyncio.CancelledError:
                if runner is not None:
                    await runner.cleanup()
                if sock is not None:
                    sock.close()
                raise
            except Exception:
                if runner is not None:
                    await runner.cleanup()
                if sock is not None:
                    sock.close()
                self.failure = "listener_start_failed"

    async def refresh(self, security, *, force=False):
        async with self.lock:
            if self.runner is None or not security.ready:
                return
            try:
                addresses = await discover_addresses(self.hass)
                if (force or addresses != self.addresses or security.identity() != self.identity
                        or monotonic() >= self.refresh_at):
                    context, pem = await security.async_tls_context(("127.0.0.1", *addresses))
                    self.context = context
                    self.certificate_pem = pem
                    self.identity = security.identity()
                    self.addresses = addresses
                    self.refresh_at = monotonic() + 86400
                self.failure = None if self.addresses else "no_enabled_lan_ipv4"
            except Exception:
                # The currently installed certificate remains active.
                self.failure = "listener_refresh_failed"

    async def stop(self):
        async with self.lock:
            runner, self.runner = self.runner, None
            self.port = None
            self.addresses = []
            if runner is not None:
                await runner.cleanup()
            self.context = self.identity = self.certificate_pem = None
