"""Android emulator end-to-end harness; all values synthetic, no vehicle."""
import base64
import json
import os
import subprocess

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec


def run_probe(mode, **args):
    cmd = ["adb", "shell", "am", "instrument", "-w", "-e", "mode", mode]
    for key, value in args.items():
        cmd.extend(["-e", key, str(value)])
    cmd.append("ru.rak.ha.lab/.ProbeInstrumentation")
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
    fields = {}
    for line in result.stdout.splitlines():
        if line.startswith("INSTRUMENTATION_RESULT: ") and "=" in line:
            key, value = line[len("INSTRUMENTATION_RESULT: "):].split("=", 1)
            fields[key] = value
    assert result.returncode == 0 and fields.get("probe") == "PASS", (
        "Android probe failed: " + mode + " " + fields.get("probe", "no result"))
    assert "INSTRUMENTATION_CODE: -1" in result.stdout
    return fields


def encoded(qr):
    return base64.urlsafe_b64encode(json.dumps(qr, separators=(",", ":")).encode()).decode().rstrip("=")


def test_android(admin, entry, menu, submit, options, speed):
    if os.environ.get("RAK_ANDROID_TEST") != "1":
        return
    form = menu(admin, entry, "pair")
    qr = json.loads(next(f for f in form["data_schema"] if f["name"] == "qr")["selector"]["qr_code"]["data"])
    wrong = ec.generate_private_key(ec.SECP256R1()).public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    run_probe("wrong_pin", qr=encoded({**qr, "server_public_key": base64.urlsafe_b64encode(wrong).decode().rstrip("=")}))
    proof = run_probe("pair", qr=encoded(qr))
    approved = submit(admin, form, {"code": proof["code"]}, options)
    assert approved["reason"] == "pairing_complete"
    run_probe("full", speed=speed)
    phones = menu(admin, entry, "phones")
    phone = submit(admin, phones, {"client": proof["client_id"]}, options)
    assert submit(admin, phone, {"permissions": ["vehicle_read"], "revoke": False,
                                 "confirm": True}, options)["reason"] == "phone_saved"
    run_probe("read", speed=speed)
    phones = menu(admin, entry, "phones")
    phone = submit(admin, phones, {"client": proof["client_id"]}, options)
    revoked = submit(admin, phone, {"permissions": [], "revoke": True, "confirm": True}, options)
    assert revoked["reason"] == "phone_saved"
    run_probe("revoked")
    print("PASS: real Android Keystore, QR SPKI TLS 1.3, HA approval, read, wrong key and revoke", flush=True)
