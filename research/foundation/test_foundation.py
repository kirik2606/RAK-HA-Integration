"""Run only on a fresh isolated CI HA. No vehicle or phone connection."""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "native_automation"))
from test_native import await_startup, create_owner, expect, make_nonadmin, request

FLOW = "/api/config/config_entries/flow"
OPTIONS = "/api/config/config_entries/options/flow"
ENTRIES = "/api/config/config_entries/entry"


def start(token, handler, path=FLOW):
    return expect("POST", path, 200, token=token, body={"handler": handler})


def submit(token, flow, data, path=FLOW):
    return expect("POST", path + "/" + flow["flow_id"], 200, token=token, body=data)


def loaded(token, domain):
    for _ in range(60):
        entries = expect("GET", ENTRIES + "?domain=" + domain, 200, token=token)
        found = [e for e in entries if e.get("state") == "loaded"]
        if found:
            return found
        time.sleep(0.5)
    raise AssertionError("Entry did not load")


def selection(form):
    return next(field for field in form["data_schema"] if field["name"] == "vehicle")["selector"]["select"]["options"]


def main():
    await_startup()
    admin = create_owner()["access_token"]
    info = expect("GET", "/api/config", 200, token=admin)
    assert info["version"] == "2026.12.0"
    ordinary = make_nonadmin(admin)["access_token"]
    expect("POST", FLOW, (401, 403), token=ordinary, body={"handler": "rak_ha"})
    missing = start(admin, "rak_ha")
    assert missing["type"] == "abort" and missing["reason"] == "no_supported_vehicle"

    source = start(admin, "prizrak")
    assert source["type"] == "create_entry"
    source_entry = loaded(admin, "prizrak")[0]["entry_id"]
    flow = start(admin, "rak_ha")
    choices = selection(flow)
    assert len(choices) == 2, "Two synthetic vehicles expected"
    selected = choices[0]["value"]
    data = {"vehicle": selected, "local_url": "http://127.0.0.1:8123",
            "external_url": "http://example.invalid"}
    invalid = submit(admin, flow, data)
    assert invalid["type"] == "form" and invalid["errors"]["external_url"] == "invalid_external_url"
    data["external_url"] = "https://example.invalid"
    created = submit(admin, invalid, data)
    assert created["type"] == "create_entry"
    entry = loaded(admin, "rak_ha")[0]["entry_id"]

    duplicate = submit(admin, start(admin, "rak_ha"), data)
    assert duplicate["type"] == "abort" and duplicate["reason"] == "already_configured"
    opt = start(admin, entry, OPTIONS)
    bad = submit(admin, opt, {"local_url": "http://user:pass@example.invalid",
                               "external_url": ""}, OPTIONS)
    assert bad["type"] == "form" and bad["errors"]["local_url"] == "invalid_local_url"
    good = submit(admin, bad, {"local_url": "http://192.0.2.1:8123",
                              "external_url": "https://example.invalid"}, OPTIONS)
    assert good["type"] == "create_entry"
    opt = start(admin, entry, OPTIONS)
    fields = {f["name"]: f for f in opt["data_schema"]}
    assert fields["local_url"]["default"] == "http://192.0.2.1:8123"
    expect("POST", ENTRIES + "/" + entry + "/reload", 200, token=admin)
    loaded(admin, "rak_ha")
    expect("GET", "/api/rak_ha/v1/health", 404, token=admin)
    states = expect("GET", "/api/states", 200, token=admin)
    assert not any(s["entity_id"].startswith("rak_ha.") for s in states)
    diag = expect("GET", "/api/diagnostics/config_entry/" + entry, 200, token=admin)
    assert diag["data"] == {
        "stage": "foundation", "binding_available": True, "pairing_available": False,
        "api_available": False, "commands_available": False, "scenarios_available": False,
    }
    expect("DELETE", ENTRIES + "/" + source_entry, 200, token=admin)
    diag = expect("GET", "/api/diagnostics/config_entry/" + entry, 200, token=admin)
    assert diag["data"]["binding_available"] is False
    assert loaded(admin, "rak_ha")[0]["entry_id"] == entry
    expect("DELETE", ENTRIES + "/" + entry, 200, token=admin)
    print("PASS: native config and options flow, authorization, duplicate denial, reload, no endpoints, redacted diagnostic, missing source and removal", flush=True)


if __name__ == "__main__":
    main()
