"""Isolated lab only: no HA, vehicle, credentials or production endpoints."""
import base64
import ssl
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path

from websockets.sync.client import connect
from websockets.sync.server import serve


class Tunnel:
    """Minimal test transport; NOT a production protocol implementation."""

    def __init__(self, ws, context, server=False):
        self.ws = ws
        self.incoming, self.outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
        self.tls = context.wrap_bio(self.incoming, self.outgoing,
                                    server_side=server,
                                    server_hostname=None if server else "localhost")

    def flush(self):
        while self.outgoing.pending:
            data = self.outgoing.read()
            for i in range(0, len(data), 97):
                self.ws.send(data[i:i + 97])

    def perform(self, operation):
        while True:
            try:
                value = operation()
            except ssl.SSLWantReadError:
                self.flush()
                frame = self.ws.recv(timeout=5)
                if not isinstance(frame, bytes):
                    raise ValueError("binary frames required")
                self.incoming.write(frame)
            except ssl.SSLWantWriteError:
                self.flush()
            else:
                self.flush()
                return value

    def read_exact(self, size):
        data = bytearray()
        while len(data) < size:
            chunk = self.perform(lambda: self.tls.read(size - len(data)))
            if not chunk:
                raise EOFError("TLS closed")
            data.extend(chunk)
        return bytes(data)


class TransportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.cert = Path(cls.tmp.name) / "lab.pem"
        cls.key = Path(cls.tmp.name) / "lab.key"
        subprocess.run([
            "openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt",
            "ec_paramgen_curve:prime256v1", "-nodes", "-days", "1",
            "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost",
            "-keyout", str(cls.key), "-out", str(cls.cert),
        ], check=True, capture_output=True)
        cls.server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        cls.server_context.minimum_version = ssl.TLSVersion.TLSv1_3
        cls.server_context.maximum_version = ssl.TLSVersion.TLSv1_3
        cls.server_context.load_cert_chain(cls.cert, cls.key)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def client_context(self, trusted=True):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.minimum_version = ssl.TLSVersion.TLSv1_3
        context.maximum_version = ssl.TLSVersion.TLSv1_3
        if trusted:
            context.load_verify_locations(cafile=self.cert)
        return context

    def exchange(self, client, expected):
        results = []
        completed = threading.Event()

        def handler(ws):
            try:
                tunnel = Tunnel(ws, self.server_context, server=True)
                tunnel.perform(tunnel.tls.do_handshake)
                data = tunnel.read_exact(4)
                results.append((tunnel.tls.version(), data))
                tunnel.perform(lambda: tunnel.tls.write(b"pong"))
            except Exception as error:
                results.append(type(error).__name__)
            finally:
                completed.set()

        with serve(handler, "127.0.0.1", 0, compression=None) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                port = server.socket.getsockname()[1]
                with connect(f"ws://127.0.0.1:{port}", proxy=None,
                             compression=None, open_timeout=5, close_timeout=1) as ws:
                    client(ws)
                self.assertTrue(completed.wait(5))
            finally:
                server.shutdown()
                thread.join(5)
        self.assertEqual(results, expected)

    def test_tls13_fragmented_websocket(self):
        def client(ws):
            tunnel = Tunnel(ws, self.client_context())
            tunnel.perform(tunnel.tls.do_handshake)
            self.assertEqual(tunnel.tls.version(), "TLSv1.3")
            tunnel.perform(lambda: tunnel.tls.write(b"ping"))
            self.assertEqual(tunnel.read_exact(4), b"pong")
        self.exchange(client, [("TLSv1.3", b"ping")])

    @unittest.skipUnless(shutil.which("java"), "JVM not installed")
    def test_java_sslengine(self):
        results = []

        def handler(ws):
            tunnel = Tunnel(ws, self.server_context, server=True)
            tunnel.perform(tunnel.tls.do_handshake)
            results.append((tunnel.tls.version(), tunnel.read_exact(4)))
            tunnel.perform(lambda: tunnel.tls.write(b"pong"))

        with serve(handler, "127.0.0.1", 0, compression=None) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                port = server.socket.getsockname()[1]
                result = subprocess.run([
                    "java", str(Path(__file__).with_name("TlsLabClient.java")),
                    f"ws://127.0.0.1:{port}", str(self.cert),
                ], capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("TLSv1.3 JVM round trip OK", result.stdout)
            finally:
                server.shutdown()
                thread.join(5)
        self.assertEqual(results, [("TLSv1.3", b"ping")])

    @unittest.skipUnless(shutil.which("java"), "JVM not installed")
    def test_qr_spki_pin_reissue_and_wrong_key(self):
        # Reissue the certificate with the original key, then attempt a
        # second handshake with a different QR pin. No certificate delivered
        # to Java; it receives only the SPKI bytes as in the actual QR.
        public = subprocess.check_output(["openssl", "pkey", "-in", str(self.key), "-pubout", "-outform", "DER"])
        pin = base64.urlsafe_b64encode(public).decode().rstrip("=")
        renewed = Path(self.tmp.name) / "renewed.pem"
        subprocess.run(["openssl", "req", "-new", "-x509", "-key", str(self.key),
                        "-days", "1", "-subj", "/CN=localhost",
                        "-addext", "subjectAltName=DNS:localhost",
                        "-addext", "basicConstraints=critical,CA:FALSE", "-out", str(renewed)],
                       check=True, capture_output=True)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = context.maximum_version = ssl.TLSVersion.TLSv1_3
        context.load_cert_chain(renewed, self.key)
        wrong = Path(self.tmp.name) / "wrong.key"
        subprocess.run(["openssl", "genpkey", "-algorithm", "EC", "-pkeyopt",
                        "ec_paramgen_curve:prime256v1", "-out", str(wrong)],
                       check=True, capture_output=True)
        wrong_public = subprocess.check_output(["openssl", "pkey", "-in", str(wrong), "-pubout", "-outform", "DER"])
        wrong_pin = base64.urlsafe_b64encode(wrong_public).decode().rstrip("=")
        received = []

        def handler(ws):
            try:
                tunnel = Tunnel(ws, context, server=True)
                tunnel.perform(tunnel.tls.do_handshake)
                received.append(tunnel.read_exact(4))
                tunnel.perform(lambda: tunnel.tls.write(b"pong"))
            except Exception:
                pass

        with serve(handler, "127.0.0.1", 0, compression=None) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                url = f"ws://127.0.0.1:{server.socket.getsockname()[1]}"
                command = ["java", str(Path(__file__).with_name("TlsLabClient.java")), url]
                good = subprocess.run(command + [pin, "pin"], capture_output=True, text=True, timeout=30)
                self.assertEqual(good.returncode, 0, good.stderr)
                bad = subprocess.run(command + [wrong_pin, "pin"], capture_output=True, text=True, timeout=30)
                self.assertNotEqual(bad.returncode, 0)
                self.assertEqual(received, [b"ping"])
            finally:
                server.shutdown()
                thread.join(5)

    def test_untrusted_certificate(self):
        def client(ws):
            tunnel = Tunnel(ws, self.client_context(trusted=False))
            with self.assertRaises(ssl.SSLCertVerificationError):
                tunnel.perform(tunnel.tls.do_handshake)
            # Flush TLS alert; do not send any application bytes.
            tunnel.flush()
        self.exchange(client, ["SSLError"])

    def test_plaintext_rejected(self):
        self.exchange(lambda ws: ws.send(b"plaintext request"), ["SSLError"])

    def test_text_frame_rejected(self):
        self.exchange(lambda ws: ws.send("plaintext request"), ["ValueError"])


# Synthetic quality model only; not evidence of actual vehicle freshness.
def may_act(fields, now, max_age, safe_context=False):
    if not safe_context:
        return False
    for name in ("speed", "rpm", "ignition"):
        value, measured = fields.get(name, (None, None))
        if measured is None or not 0 <= now - measured <= max_age:
            return False
        if name == "ignition":
            if value is not False:
                return False
        elif type(value) not in (int, float) or value != 0:
            return False
    return True


class QualityTests(unittest.TestCase):
    def setUp(self):
        self.fields = {"speed": (0, 100), "rpm": (0, 100),
                       "ignition": (False, 100)}

    def test_zeros_not_safe_context(self):
        self.assertFalse(may_act(self.fields, 101, 5))

    def test_partial_update_not_fresh(self):
        self.fields["temperature"] = (-5, 120)
        self.assertFalse(may_act(self.fields, 120, 5, True))

    def test_missing_ignition(self):
        self.fields["ignition"] = (False, None)
        self.assertFalse(may_act(self.fields, 101, 5, True))

    def test_moving(self):
        self.fields["speed"] = (1, 100)
        self.assertFalse(may_act(self.fields, 101, 5, True))

    def test_reconnect_clears_evidence(self):
        self.assertFalse(may_act({}, 101, 5, True))

    def test_future_timestamp(self):
        self.assertFalse(may_act(self.fields, 99, 5, True))


if __name__ == "__main__":
    unittest.main(verbosity=2)
