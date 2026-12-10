"""Actual nested TLS/WSS and HA's native forwarding middleware in isolation."""
import asyncio
from datetime import datetime, timedelta, timezone
from ipaddress import ip_address, ip_network
from pathlib import Path
import ssl
from tempfile import TemporaryDirectory
import unittest

from aiohttp import ClientSession, TCPConnector, WSMsgType, WSServerHandshakeError, ClientConnectorCertificateError, web
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from homeassistant.components.http.forwarded import async_setup_forwarded

from custom_components.rak_ha.network_policy import network_peer, trusted_admin_context
from custom_components.rak_ha.security_store import generate
from custom_components.rak_ha.transport import Tunnel, TransportError, WS_MAX_MSG_SIZE, server_context

TRUSTED = [ip_network("127.0.0.1/32")]


def outer_tls(directory):
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=5)).not_valid_after(now + timedelta(hours=1))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ip_address("127.0.0.1"))]), False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), True)
            .sign(key, hashes.SHA256()))
    pem = cert.public_bytes(serialization.Encoding.PEM)
    cert_path, key_path = Path(directory) / "outer.pem", Path(directory) / "outer-key.pem"
    cert_path.write_bytes(pem)
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM,
                          serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    key_path.chmod(0o600)
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(cert_path, key_path)
    client = ssl.create_default_context(cadata=pem.decode("ascii"))
    return server, client


class NetworkTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = TemporaryDirectory()
        self.outer_server, self.outer_client = outer_tls(self.temp.name)
        identity = generate()
        self.inner_server, self.inner_pem = server_context(identity["private_key"])
        self.received = []
        self.peers = []
        self.runners = []
        self.client = ClientSession(connector=TCPConnector(local_addr=("127.0.0.2", 0)))
        self.upstream = ClientSession(connector=TCPConnector(local_addr=("127.0.0.1", 0)))
        backend = web.Application()
        async_setup_forwarded(backend, True, TRUSTED)
        backend.router.add_get("/connect", self.backend)
        self.backend_url, runner = await self.start(backend)
        self.direct_tls = await self.site(runner, self.outer_server)
        proxy = web.Application()
        proxy.router.add_get("/connect", self.proxy)
        self.proxy_url, runner = await self.start(proxy, self.outer_server)
        self.plain_proxy = await self.site(runner)

    async def asyncTearDown(self):
        await self.client.close()
        await self.upstream.close()
        for runner in reversed(self.runners):
            await runner.cleanup()
        self.temp.cleanup()

    async def start(self, app, tls=None):
        runner = web.AppRunner(app)
        await runner.setup()
        self.runners.append(runner)
        return await self.site(runner, tls), runner

    async def site(self, runner, tls=None):
        site = web.TCPSite(runner, "127.0.0.1", 0, ssl_context=tls)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        return ("wss" if tls else "ws") + f"://127.0.0.1:{port}/connect"

    async def backend(self, request):
        peer = network_peer(request, TRUSTED)
        if peer is None:
            return web.Response(status=403)
        self.peers.append(peer)
        ws = web.WebSocketResponse(max_msg_size=WS_MAX_MSG_SIZE, compress=False)
        await ws.prepare(request)
        try:
            tunnel = Tunnel(ws, self.inner_server)
            await tunnel.handshake()
            data = await tunnel.receive()
            self.received.append(data)
            await tunnel.send(data)
        except (TransportError, ssl.SSLError, ConnectionError, TimeoutError):
            pass
        finally:
            await ws.close()
        return ws

    async def proxy(self, request):
        # This is a disposable test proxy, not part of the component. It
        # replaces, rather than relays, any client-supplied forwarding data.
        try:
            upstream = await self.upstream.ws_connect(
                self.backend_url, compress=0,
                headers={"X-Forwarded-For": "203.0.113.10",
                         "X-Forwarded-Proto": "https" if request.secure else "http"})
        except WSServerHandshakeError as err:
            return web.Response(status=err.status)
        ws = web.WebSocketResponse(compress=False, max_msg_size=WS_MAX_MSG_SIZE)
        await ws.prepare(request)

        async def relay(source, target):
            async for message in source:
                if message.type != WSMsgType.BINARY:
                    break
                await target.send_bytes(message.data)

        tasks = [asyncio.create_task(relay(ws, upstream)),
                 asyncio.create_task(relay(upstream, ws))]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await upstream.close()
            await ws.close()
        return ws

    def inner_trust(self, valid=True):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.minimum_version = ctx.maximum_version = ssl.TLSVersion.TLSv1_3
        if valid:
            ctx.load_verify_locations(cadata=self.inner_pem.decode("ascii"))
        return ctx

    async def echo(self, url, *, outer=None):
        kwargs = {"ssl": outer} if outer else {}
        async with self.client.ws_connect(url, compress=0, **kwargs) as ws:
            tunnel = Tunnel(ws, self.inner_trust(), server=False)
            await tunnel.handshake()
            await tunnel.send(b"synthetic-payload")
            self.assertEqual(await tunnel.receive(), b"synthetic-payload")

    async def test_direct_and_proxy(self):
        await self.echo(self.backend_url)
        await self.echo(self.direct_tls, outer=self.outer_client)
        await self.echo(self.proxy_url, outer=self.outer_client)
        self.assertEqual(self.peers, ["127.0.0.2", "127.0.0.2", "203.0.113.10"])
        self.assertEqual(len(self.received), 3)

    async def test_mobile_direct_peer_in_broad_trusted_subnet(self):
        # Actual socket, native forwarded middleware, independent inner TLS.
        trusted = [ip_network("127.0.0.0/24"), ip_network("127.0.0.1/32")]
        async def handler(request):
            peer = network_peer(request, trusted, mobile=True)
            if peer is None:
                return web.Response(status=403)
            ws = web.WebSocketResponse(max_msg_size=WS_MAX_MSG_SIZE, compress=False)
            await ws.prepare(request)
            try:
                tunnel = Tunnel(ws, self.inner_server)
                await tunnel.handshake()
                await tunnel.send(await tunnel.receive())
            finally:
                await ws.close()
            return ws
        app = web.Application()
        async_setup_forwarded(app, True, trusted)
        app.router.add_get("/connect", handler)
        url, _runner = await self.start(app)
        await self.echo(url)
        for headers in ({}, {"X-Forwarded-For": "203.0.113.10", "X-Forwarded-Proto": "http"}):
            with self.assertRaises(WSServerHandshakeError) as err:
                await self.upstream.ws_connect(url, headers=headers)
            self.assertEqual(err.exception.status, 403)

    async def test_native_config_tls_pin_and_no_fallback(self):
        from types import SimpleNamespace
        from uuid import uuid4
        from custom_components.rak_ha.native_transport import LoopbackNativeTransport
        from custom_components.rak_ha.scenario_ownership import OwnershipError
        key = "rak_ha_" + str(uuid4())
        seen = []
        async def handler(request):
            seen.append(request.headers.get("Authorization"))
            return web.json_response({"id": key})
        app = web.Application()
        app.router.add_get("/api/config/automation/config/" + key, handler)
        url, _runner = await self.start(app, self.outer_server)
        port = int(url.split(":")[2].split("/")[0])
        http = SimpleNamespace(server_host=["127.0.0.1"], server_port=port,
                               context=self.outer_server,
                               ssl_certificate=str(Path(self.temp.name) / "outer.pem"))
        hass = SimpleNamespace(http=http, async_add_executor_job=asyncio.to_thread,
                               auth=SimpleNamespace(async_create_access_token=lambda *a: "synthetic-token"))
        grant = SimpleNamespace(refresh=lambda _hass: object())
        transport = LoopbackNativeTransport(hass, grant, lambda: True)
        self.assertEqual(await transport.get(key), {"id": key})
        self.assertEqual(seen, ["Bearer synthetic-token"])
        with TemporaryDirectory() as wrong:
            outer_tls(wrong)
            http.ssl_certificate = str(Path(wrong) / "outer.pem")
            with self.assertRaises(OwnershipError):
                await transport.get(key)
        self.assertEqual(seen, ["Bearer synthetic-token"])

    async def test_untrusted_or_missing_forwarded_data(self):
        for session, headers, expected in (
            (self.client, {"X-Forwarded-For": "203.0.113.10", "X-Forwarded-Proto": "https"}, 400),
            (self.client, {"X-Forwarded-Proto": "https"}, 403),
            (self.upstream, {}, 403),
        ):
            with self.assertRaises(WSServerHandshakeError) as error:
                await session.ws_connect(self.backend_url, headers=headers)
            self.assertEqual(error.exception.status, expected)
        with self.assertRaises(WSServerHandshakeError) as error:
            await self.client.ws_connect(self.plain_proxy)
        self.assertEqual(error.exception.status, 403)
        self.assertEqual(self.peers, [])

    async def test_admin_context_local_http_and_remote_https_only(self):
        from unittest.mock import Mock
        from multidict import CIMultiDict
        req = Mock()
        req.headers = CIMultiDict()
        req.scheme = "http"
        req.remote = "192.168.1.7"
        req.transport.get_extra_info.side_effect = lambda name: (
            ("192.168.1.7", 1234) if name == "peername" else None)
        self.assertEqual(network_peer(req, []), "192.168.1.7")
        self.assertTrue(trusted_admin_context(req, []))
        self.assertFalse(trusted_admin_context(req, [], cloud=True))
        broad = [ip_network("192.168.1.0/24")]
        self.assertFalse(trusted_admin_context(req, broad))
        self.assertEqual(network_peer(req, broad, mobile=True), "192.168.1.7")
        self.assertIsNone(network_peer(req, broad + [ip_network("192.168.1.7/32")], mobile=True))
        self.assertIsNone(network_peer(req, broad, mobile=True, cloud=True))
        # Public peers and forwarded plaintext remain forbidden.
        req.remote = "203.0.113.10"
        req.transport.get_extra_info.side_effect = lambda name: (
            ("203.0.113.10", 1234) if name == "peername" else None)
        self.assertFalse(trusted_admin_context(req, []))
        req.headers = CIMultiDict({"X-Forwarded-For": "192.168.1.7", "X-Forwarded-Proto": "http"})
        req.transport.get_extra_info.side_effect = lambda name: (
            ("127.0.0.1", 1234) if name == "peername" else None)
        req.remote = "192.168.1.7"
        self.assertFalse(trusted_admin_context(req, TRUSTED))
        req.headers = CIMultiDict()
        req.remote = "127.0.0.2"
        req.transport.get_extra_info.side_effect = lambda name: (
            ("127.0.0.2", 1234) if name == "peername" else None)
        self.assertTrue(trusted_admin_context(req, []))
        req.scheme = "https"
        req.remote = "203.0.113.10"
        req.headers = CIMultiDict({"X-Forwarded-For": "203.0.113.10", "X-Forwarded-Proto": "https"})
        req.transport.get_extra_info.side_effect = lambda name: (
            ("127.0.0.1", 1234) if name == "peername" else None)
        self.assertTrue(trusted_admin_context(req, TRUSTED))
        self.assertFalse(trusted_admin_context(req, []))
        self.assertFalse(trusted_admin_context(req, TRUSTED, cloud=True))

    def test_prizrak_missing_units_display_only(self):
        from types import SimpleNamespace
        from custom_components.rak_ha.telemetry import ALL_FIELDS, project
        examples = {"speed": "42", "rpm": "1200", "battery_voltage": "12.5",
                    "temperature": "-5", "outside_temperature": "-8",
                    "engine_temperature": "80", "odometer": "12345",
                    "fuel_level": "35", "gsm_level": "55", "latitude": "52",
                    "longitude": "4", "gnss_speed": "41", "altitude": "30",
                    "azimuth": "180"}
        for name, raw in examples.items():
            field = ALL_FIELDS[name]
            state = SimpleNamespace(state=raw, attributes={}, last_updated=datetime.now(timezone.utc))
            value = project(state, field, display=True)
            self.assertEqual(value["value"], float(raw), name)
            self.assertEqual(value["unit"], field.unit)
            self.assertEqual(value["quality"], "unverified")
            self.assertIsNone(value["vehicle_measured_at"])
            self.assertEqual(project(state, field)["quality"], "invalid")
            state.attributes = {"unit_of_measurement": "unexpected"}
            self.assertEqual(project(state, field, display=True)["quality"], "invalid")
            state.attributes = {}
            for raw_bad, expected in (("nan", "invalid"), ("inf", "invalid"),
                                      ("unknown", "unknown"), ("unavailable", "unavailable")):
                state.state = raw_bad
                self.assertEqual(project(state, field, display=True)["quality"], expected)
                self.assertIsNone(project(state, field, display=True)["value"])
        for name, raw in (("latitude", "91"), ("longitude", "181"), ("speed", "-1"), ("gsm_level", "101")):
            state = SimpleNamespace(state=raw, attributes={}, last_updated=datetime.now(timezone.utc))
            self.assertEqual(project(state, ALL_FIELDS[name], display=True)["quality"], "invalid")

    async def test_independent_outer_and_inner_trust(self):
        with self.assertRaises(ClientConnectorCertificateError):
            await self.client.ws_connect(self.proxy_url)
        self.assertEqual(self.peers, [])
        async with self.client.ws_connect(self.proxy_url, ssl=self.outer_client) as ws:
            tunnel = Tunnel(ws, self.inner_trust(False), server=False)
            with self.assertRaises(ssl.SSLCertVerificationError):
                await tunnel.handshake()
        self.assertEqual(self.received, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
