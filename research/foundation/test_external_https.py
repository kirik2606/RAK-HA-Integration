"""Disposable HTTPS reverse proxy to the actual HA API v2 route."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address
from pathlib import Path
import ssl
from tempfile import TemporaryDirectory
from threading import Thread

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID


@contextmanager
def external_proxy():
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
    class Proxy(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass
        def do_POST(self):
            # Fixed upstream and replaced forwarding metadata. Never log tokens.
            size = int(self.headers["Content-Length"])
            body = self.rfile.read(size)
            headers = {"Content-Type": "application/json",
                       "X-Forwarded-For": "203.0.113.10", "X-Forwarded-Proto": "https"}
            if "X-RAK-Session" in self.headers:
                headers["X-RAK-Session"] = self.headers["X-RAK-Session"]
            conn = HTTPConnection("127.0.0.1", 8123, timeout=35,
                                  source_address=("127.0.0.2", 0))
            try:
                conn.request("POST", self.path, body, headers)
                result = conn.getresponse()
                data = result.read()
                self.send_response(result.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            finally:
                conn.close()
    with TemporaryDirectory() as directory:
        cp, kp = Path(directory)/"cert.pem", Path(directory)/"key.pem"
        cp.write_bytes(pem)
        kp.write_bytes(key.private_bytes(serialization.Encoding.PEM,
                          serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        kp.chmod(0o600)
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.minimum_version = ssl.TLSVersion.TLSv1_3
        tls.load_cert_chain(cp, kp)
        server = ThreadingHTTPServer(("127.0.0.1", 0), Proxy)
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"https://127.0.0.1:{server.server_port}/api/rak_ha/v2", pem.decode("ascii")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
