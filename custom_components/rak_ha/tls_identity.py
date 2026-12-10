"""Private pinned TLS identity for the standalone HTTPS listener."""
from datetime import datetime, timedelta, timezone
from ipaddress import ip_address
from pathlib import Path
import ssl
from tempfile import TemporaryDirectory
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

HOSTNAME = "rak-ha.internal"

def server_context(private_pem, addresses=()):
    """Run in executor. Create certificate from the existing identity key.

    Temporary files are in a private directory and removed before return.
    The certificate is not a public CA certificate. The client must establish
    trust using the QR public key before sending any application data.
    """
    key = serialization.load_pem_private_key(private_pem.encode("ascii"), None)
    if not isinstance(key, ec.EllipticCurvePrivateKey) or not isinstance(key.curve, ec.SECP256R1):
        raise ValueError("Invalid identity")
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, HOSTNAME)])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=5))
            .not_valid_after(now + timedelta(days=365))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(HOSTNAME), *(x509.IPAddress(ip_address(a)) for a in addresses)]), critical=False)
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

