"""TEST FIXTURE ONLY. Never install on a real HA or distribute as RAK HA.

Experiments with explicit delegation from an authenticated administrator.
Uses the actual HA auth manager and native HTTP config API on loopback.
No credentials, authorization state or vehicle controls are persisted.
"""
from uuid import uuid4

from aiohttp import ClientTimeout
from homeassistant.components import websocket_api
from homeassistant.helpers.aiohttp_client import async_get_clientsession

NATIVE = "http://127.0.0.1:8123/api/config/automation/config/"


async def async_setup(hass, config):
    # This fixture is intentionally not an installable production integration.
    # Only one synthetic object and one explicit in-memory grant.
    grant = None
    key = "rak_ha_lab_" + uuid4().hex

    @websocket_api.websocket_command({
        "type": "rak_ha_lab/grant",
        "user_id": str,
    })
    @websocket_api.require_admin
    @websocket_api.async_response
    async def authorize(hass, connection, msg):
        nonlocal grant
        user = await hass.auth.async_get_user(msg["user_id"])
        refresh_id = connection.refresh_token_id
        if not user or not user.is_active or not refresh_id or not connection.user.is_admin:
            connection.send_error(msg["id"], "forbidden", "Grant denied")
            return
        refresh = hass.auth.async_get_refresh_token(refresh_id)
        if refresh is None or refresh.user.id != connection.user.id:
            connection.send_error(msg["id"], "forbidden", "Grant denied")
            return
        # The administrator explicitly delegates to exactly this synthetic user.
        # Save only a reference to the real, existing HA session in memory.
        grant = (connection.user.id, refresh_id, user.id)
        connection.send_result(msg["id"], {"granted": True})

    @websocket_api.websocket_command({
        "type": "rak_ha_lab/mutate",
        "operation": str,
    })
    @websocket_api.async_response
    async def mutate(hass, connection, msg):
        operation = msg["operation"]
        if (grant is None or connection.user.id != grant[2]
                or not connection.user.is_active
                or operation not in ("create", "delete")):
            connection.send_error(msg["id"], "forbidden", "Operation denied")
            return
        admin = await hass.auth.async_get_user(grant[0])
        refresh = hass.auth.async_get_refresh_token(grant[1])
        if (admin is None or not admin.is_active or not admin.is_admin
                or refresh is None or refresh.user.id != admin.id):
            connection.send_error(msg["id"], "forbidden", "Grant no longer valid")
            return

        # No spoofed request/user, no direct YAML write, no new refresh token.
        # The native HA auth manager issues a normal short-lived access token.
        # It is never returned to the calling client.
        try:
            token = hass.auth.async_create_access_token(refresh, "127.0.0.1")
        except Exception:
            connection.send_error(msg["id"], "forbidden", "Grant no longer valid")
            return
        session = async_get_clientsession(hass)
        method = "POST" if operation == "create" else "DELETE"
        body = {"alias": "RAK HA lab delegated", "triggers": [],
                "conditions": [], "actions": [], "mode": "single",
                "initial_state": False} if operation == "create" else None
        try:
            async with session.request(
                method, NATIVE + key,
                json=body,
                headers={"Authorization": "Bearer " + token},
                allow_redirects=False, timeout=ClientTimeout(total=10),
            ) as response:
                if response.status != 200:
                    connection.send_error(msg["id"], "native_error", "Native operation failed")
                    return
                result = await response.json()
                if result != {"result": "ok"}:
                    connection.send_error(msg["id"], "native_error", "Unexpected native response")
                    return
        except Exception:
            connection.send_error(msg["id"], "native_error", "Native operation unavailable")
            return
        connection.send_result(msg["id"], {"id": key})

    websocket_api.async_register_command(hass, authorize)
    websocket_api.async_register_command(hass, mutate)
    return True
