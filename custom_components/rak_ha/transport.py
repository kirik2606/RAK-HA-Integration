"""Bounded inner TLS 1.3 transport. Not registered as an HTTP route.

Caller owns the websocket and must close it on every error. Exactly one
coroutine owns a tunnel. No application bytes are accepted before handshake.
"""
import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
import ssl
import struct
from tempfile import TemporaryDirectory

from aiohttp import WSMsgType
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

HOSTNAME = "rak-ha.internal"
MAX_MESSAGE = 65536
MAX_FRAME = 16384
WS_MAX_MSG_SIZE = MAX_FRAME + 1  # aiohttp rejects at its configured boundary
MAX_WIRE = 512 * 1024
MAX_FRAMES = 256
TIMEOUT = 10


class TransportError(Exception):
    """Transport closed or invalid."""


def server_context(private_pem):
    """Run in executor. Create certificate from the existing identity key.

    Temporary files are in a private directory and removed before return.
    The certificate is not a public CA certificate. The client must establish
    trust using the QR public key before sending any application data.
    """
    key = serialization.load_pem_private_key(private_pem.encode("ascii"), None)
    if not isinstance(key, ec.EllipticCurvePrivateKey) or not isinstance(key.curve, ec.SECP256R1):
        raise TransportError("Invalid identity")
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, HOSTNAME)])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=5))
            .not_valid_after(now + timedelta(days=30))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(HOSTNAME)]), critical=False)
            .sign(key, hashes.SHA256()))
    pem = cert.public_bytes(serialization.Encoding.PEM)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = context.maximum_version = ssl.TLSVersion.TLSv1_3
    context.num_tickets = 0
    with TemporaryDirectory(prefix="rak-ha-") as directory:
        cert_path = Path(directory) / "cert.pem"
        key_path = Path(directory) / "key.pem"
        cert_path.write_bytes(pem)
        with key_path.open("xb") as stream:
            key_path.chmod(0o600)
            stream.write(private_pem.encode("ascii"))
        context.load_cert_chain(cert_path, key_path)
    return context, pem


class Tunnel:
    def __init__(self, ws, context, *, server=True):
        self.ws = ws
        self.incoming, self.outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
        self.tls = context.wrap_bio(self.incoming, self.outgoing,
                                    server_side=server,
                                    server_hostname=None if server else HOSTNAME)
        self.ready = False
        self.failed = False
        self._wire = 0
        self._frames = 0

    def _count(self, data):
        self._wire += len(data)
        self._frames += 1
        if self._wire > MAX_WIRE or self._frames > MAX_FRAMES:
            raise TransportError("Transport budget exceeded")

    async def _flush(self):
        while self.outgoing.pending:
            chunk = self.outgoing.read(MAX_FRAME)
            self._count(chunk)
            await self.ws.send_bytes(chunk)

    async def _perform(self, operation):
        while True:
            try:
                value = operation()
            except ssl.SSLWantReadError:
                await self._flush()
                frame = await self.ws.receive()
                if (frame.type != WSMsgType.BINARY or not frame.data
                        or len(frame.data) > MAX_FRAME):
                    raise TransportError("Invalid transport frame")
                self._count(frame.data)
                self.incoming.write(frame.data)
            except ssl.SSLWantWriteError:
                await self._flush()
            else:
                await self._flush()
                return value

    async def _bounded(self, operation):
        if self.failed:
            raise TransportError("Transport unavailable")
        self._wire = self._frames = 0
        try:
            async with asyncio.timeout(TIMEOUT):
                return await operation()
        except BaseException:
            self.failed = True
            self.ready = False
            raise

    async def handshake(self):
        if self.ready or self.failed:
            raise TransportError("Invalid transport state")
        async def run():
            await self._perform(self.tls.do_handshake)
            if self.tls.version() != "TLSv1.3":
                raise TransportError("Invalid TLS version")
        await self._bounded(run)
        self.ready = True

    async def _exact(self, size):
        result = bytearray()
        while len(result) < size:
            data = await self._perform(lambda: self.tls.read(size - len(result)))
            if not data:
                raise TransportError("Transport closed")
            result.extend(data)
        return bytes(result)

    async def receive(self):
        if not self.ready:
            raise TransportError("Handshake required")
        async def run():
            size = struct.unpack("!I", await self._exact(4))[0]
            if not 0 < size <= MAX_MESSAGE:
                raise TransportError("Invalid message size")
            return await self._exact(size)
        return await self._bounded(run)

    async def send(self, data):
        if not self.ready:
            raise TransportError("Handshake required")
        if not isinstance(data, bytes) or not 0 < len(data) <= MAX_MESSAGE:
            raise TransportError("Invalid message size")
        async def run():
            payload = struct.pack("!I", len(data)) + data
            offset = 0
            while offset < len(payload):
                written = await self._perform(lambda: self.tls.write(payload[offset:]))
                if written <= 0:
                    raise TransportError("Transport closed")
                offset += written
        await self._bounded(run)
