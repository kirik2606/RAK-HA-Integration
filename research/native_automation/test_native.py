"""Native HA endpoint smoke test, only for a newly created isolated CI instance.

Do not run against a real Home Assistant installation. No vehicle actions.
"""
import base64
import concurrent.futures
import hashlib
import json
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from uuid import uuid4

from websockets.sync.client import connect

BASE = "http://127.0.0.1:8123"
CLIENT_ID = BASE + "/"
PATH = "/api/config/automation/config/"
PREFIX = "rak_ha_lab_"


def request(method, path, *, token=None, body=None, form=None):
    if not path.startswith("/") or path.startswith("//"):
        raise ValueError("relative path required")
    headers = {}
    payload = None
    if token:
        headers["Authorization"] = "Bearer " + token
    if body is not None:
        headers["Content-Type"] = "application/json"
        payload = json.dumps(body).encode()
    if form is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        payload = urllib.parse.urlencode(form).encode()
    req = urllib.request.Request(BASE + path, data=payload, headers=headers,
                                 method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as response:
            status, data = response.status, response.read()
    except urllib.error.HTTPError as error:
        status, data = error.code, error.read()
    try:
        return status, json.loads(data)
    except ValueError:
        return status, None


def expect(method, path, status, **kwargs):
    actual, data = request(method, path, **kwargs)
    if actual not in (status if isinstance(status, tuple) else (status,)):
        # Never include response bodies or tokens in CI output.
        raise AssertionError(f"{method} {path}: expected {status}, got {actual}")
    return data


def await_startup():
    for _ in range(120):
        try:
            status, data = request("GET", "/api/onboarding")
            if status == 200 and isinstance(data, list):
                # Prevent use on any already-onboarded HA.
                if any(step.get("step") == "user" and not step.get("done")
                       for step in data):
                    return
                raise RuntimeError("Not a fresh test installation")
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            pass
        time.sleep(2)
    raise RuntimeError("HA did not start")


def exchange(code, verifier=None):
    fields = {"grant_type": "authorization_code", "code": code,
              "client_id": CLIENT_ID}
    if verifier:
        fields["code_verifier"] = verifier
    return expect("POST", "/auth/token", 200, form=fields)


def create_owner():
    user = expect("POST", "/api/onboarding/users", 200, body={
        "name": "CI owner", "username": "ci_owner",
        "password": secrets.token_urlsafe(32),
        "client_id": CLIENT_ID, "language": "en",
    })
    return exchange(user["auth_code"])


def make_nonadmin(admin):
    password = secrets.token_urlsafe(32)
    with connect("ws://127.0.0.1:8123/api/websocket", proxy=None,
                 open_timeout=10) as ws:
        assert json.loads(ws.recv(timeout=10))["type"] == "auth_required"
        ws.send(json.dumps({"type": "auth", "access_token": admin}))
        assert json.loads(ws.recv(timeout=10))["type"] == "auth_ok"
        def command(number, **data):
            ws.send(json.dumps({"id": number, **data}))
            result = json.loads(ws.recv(timeout=15))
            assert result["id"] == number and result["success"], "WS command failed"
            return result.get("result")
        result = command(1, type="config/auth/create", name="CI ordinary user",
                         group_ids=["system-users"])
        command(2, type="config/auth_provider/homeassistant/create",
                user_id=result["user"]["id"], username="ci_ordinary",
                password=password)
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    flow = expect("POST", "/auth/login_flow", 200, body={
        "client_id": CLIENT_ID, "redirect_uri": CLIENT_ID,
        "handler": ["homeassistant", None],
        "code_challenge": challenge, "code_challenge_method": "S256",
    })
    result = expect("POST", "/auth/login_flow/" + flow["flow_id"], 200, body={
        "client_id": CLIENT_ID, "username": "ci_ordinary", "password": password,
    })
    assert result["type"] == "create_entry", "Login did not finish"
    return exchange(result["result"], verifier)


def config(alias):
    # No trigger and no action; this cannot affect a device.
    return {"alias": alias, "triggers": [], "conditions": [],
            "actions": [], "mode": "single", "initial_state": False}


def current_entity(token, key):
    states = expect("GET", "/api/states", 200, token=token)
    return next((state for state in states
                 if state["entity_id"].startswith("automation.")
                 and state["attributes"].get("id") == key), None)


def await_entity(token, key, *, present):
    for _ in range(60):
        state = current_entity(token, key)
        if present and state and state["state"] == "off":
            return
        if not present and state is None:
            return
        time.sleep(0.5)
    raise AssertionError("Native automation reload did not converge")


def ws_call(token, **message):
    with connect("ws://127.0.0.1:8123/api/websocket", proxy=None,
                 open_timeout=10) as ws:
        assert json.loads(ws.recv(timeout=10))["type"] == "auth_required"
        ws.send(json.dumps({"type": "auth", "access_token": token}))
        assert json.loads(ws.recv(timeout=10))["type"] == "auth_ok"
        ws.send(json.dumps({"id": 1, **message}))
        response = json.loads(ws.recv(timeout=15))
        assert response["id"] == 1
        return response


def test_explicit_delegation(owner, admin, ordinary):
    identity = ws_call(ordinary, type="auth/current_user")
    assert identity["success"]
    user_id = identity["result"]["id"]
    denied = ws_call(ordinary, type="rak_ha_lab/mutate", operation="create")
    assert not denied["success"]
    denied = ws_call(ordinary, type="rak_ha_lab/grant", user_id=user_id)
    assert not denied["success"]
    approved = ws_call(admin, type="rak_ha_lab/grant", user_id=user_id)
    assert approved["success"]
    rejected = ws_call(ordinary, type="rak_ha_lab/mutate", operation="update")
    assert not rejected["success"]

    created = ws_call(ordinary, type="rak_ha_lab/mutate", operation="create")
    assert created["success"], "Delegated native create failed"
    assert set(created["result"]) == {"id"}, "Credential or unexpected result"
    key = created["result"]["id"]
    assert key.startswith(PREFIX)
    expect("GET", PATH + key, 200, token=admin)
    await_entity(admin, key, present=True)
    deleted = ws_call(ordinary, type="rak_ha_lab/mutate", operation="delete")
    assert deleted["success"] and deleted["result"] == {"id": key}
    expect("GET", PATH + key, 404, token=admin)
    await_entity(admin, key, present=False)
    print("PASS: explicit admin grant, native create/delete from ordinary lab client",
          flush=True)

    # Revoke the real HA session through the native revocation API.
    expect("POST", "/auth/revoke", 200, form={"token": owner["refresh_token"]})
    expect("GET", "/api/config", (401, 403), token=admin)
    denied = ws_call(ordinary, type="rak_ha_lab/mutate", operation="create")
    assert not denied["success"]
    print("PASS: revoking the real admin session disables delegation", flush=True)


def main():
    await_startup()
    owner = create_owner()
    admin = owner["access_token"]
    # Verify exact runtime baseline, not just image tag.
    info = expect("GET", "/api/config", 200, token=admin)
    assert info["version"] == "2026.12.0", "Unexpected HA version"
    print("HA runtime: 2026.12.0", flush=True)
    ordinary = make_nonadmin(admin)["access_token"]
    keys = [PREFIX + uuid4().hex for _ in range(3)]
    first, second, unrelated = keys

    # Native API only, using normal administrator authentication.
    expect("POST", PATH + unrelated, 200, token=admin,
           body=config("RAK HA lab unrelated"))
    await_entity(admin, unrelated, present=True)

    # Unauthenticated and non-admin callers must not create or delete.
    for token in (None, ordinary):
        expect("POST", PATH + first, (401, 403), token=token,
               body=config("RAK HA lab denied"))
        expect("DELETE", PATH + unrelated, (401, 403), token=token)
    expect("GET", PATH + first, 404, token=admin)
    expect("GET", PATH + unrelated, 200, token=admin)
    print("PASS: native administrative authorization", flush=True)

    # Two distinct editor writes use the same native HA writer.
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(expect, "POST", PATH + key, 200, token=admin,
                        body=config(alias))
            for key, alias in ((first, "RAK HA lab one"), (second, "RAK HA lab two"))
        ]
        for future in futures:
            future.result()
    for key in keys:
        expect("GET", PATH + key, 200, token=admin)
        await_entity(admin, key, present=True)
    print("PASS: create, native reload, default off and distinct concurrent writes",
          flush=True)

    # Native administrator edits one while another removes a distinct object.
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        delete = pool.submit(expect, "DELETE", PATH + first, 200, token=admin)
        edit = pool.submit(expect, "POST", PATH + second, 200, token=admin,
                           body=config("RAK HA lab edited"))
        delete.result()
        edit.result()
    expect("GET", PATH + first, 404, token=admin)
    await_entity(admin, first, present=False)
    assert expect("GET", PATH + second, 200, token=admin)["alias"] == "RAK HA lab edited"
    expect("GET", PATH + unrelated, 200, token=admin)
    print("PASS: delete and concurrent native edit preserve unrelated automation",
          flush=True)

    # Standard refresh, not a long-lived access token.
    refreshed = expect("POST", "/auth/token", 200, form={
        "grant_type": "refresh_token", "client_id": CLIENT_ID,
        "refresh_token": owner["refresh_token"],
    })["access_token"]
    expect("DELETE", PATH + second, 200, token=refreshed)
    expect("GET", PATH + second, 404, token=refreshed)
    await_entity(refreshed, second, present=False)
    expect("DELETE", PATH + unrelated, 200, token=refreshed)
    await_entity(refreshed, unrelated, present=False)
    print("PASS: short-lived admin access token refresh and cleanup", flush=True)
    test_explicit_delegation(owner, refreshed, ordinary)
    print("Native endpoint and in-memory delegation lab complete.", flush=True)


if __name__ == "__main__":
    main()
