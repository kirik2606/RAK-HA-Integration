"""Synthetic registry source for disposable HA only; never install on real HA."""
from homeassistant.helpers import device_registry as dr
from homeassistant.components import websocket_api
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
import secrets

async def async_setup_entry(hass, entry):
    registry = dr.async_get(hass)
    for value in ("synthetic-a", "synthetic-b"):
        registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={("prizrak", value)},
            name=value,
        )
    websocket_api.async_register_command(hass, lab_prove)
    return True

async def async_unload_entry(hass, entry):
    return True

@websocket_api.websocket_command({
    "type": "rak_ha_foundation_lab/prove",
    "invitation_id": str,
    "invitation": str,
    "server_id": str,
})
@websocket_api.require_admin
@websocket_api.async_response
async def lab_prove(hass, connection, msg):
    """Simulate a phone only in disposable CI; no production API."""
    from custom_components.rak_ha import PAIRING_RUNTIME
    from custom_components.rak_ha.pairing import proof_message, PairingError
    pairing = hass.data[PAIRING_RUNTIME]
    private = ec.generate_private_key(ec.SECP256R1())
    public = private.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    channel = secrets.token_bytes(32)
    key = msg["invitation_id"]
    try:
        challenge = await pairing.begin(key, msg["invitation"], public, channel)
        signature = private.sign(proof_message(msg["server_id"], key, challenge, channel, public),
                                 ec.ECDSA(hashes.SHA256()))
        code = await pairing.prove(key, signature, channel)
    except PairingError:
        connection.send_error(msg["id"], "denied", "Synthetic proof refused")
        return
    connection.send_result(msg["id"], {"code": code})
