"""Verify the exact 2.0.7 gateway against pinned older Android source trees.

Only test files in the disposable checkout and synthetic HA fixture are changed.
"""
import argparse
from pathlib import Path


def replace(path, anchor, value):
    src = path.read_text(encoding="utf-8")
    assert src.count(anchor) == 1, (path, anchor)
    path.write_text(src.replace(anchor, value), encoding="utf-8")


def android_build(base, client):
    tests = base / "app/src/androidTest/java/ru/rak/ha"
    sensor = tests / "RakSensorChecks.java"
    prior = "2.0.5" if client == "5.4.4" else "2.0.6"
    anchor = f'require("{prior}".equals(expectedServer)||'
    replace(sensor, anchor, f'require("2.0.7".equals(expectedServer)||"{prior}".equals(expectedServer)||')
    probe = tests / "RakCarReadProbe.java"
    anchor = "            JSONObject summary=RakTelemetrySummary.of(caps,fields,new JSONObject(),reply);"
    checks = """            require(RakSensorCatalog.parse(reply).stream().anyMatch(x->x.id.equals("sensor.rak_extra_custom_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa")&&x.unit.equals("L")&&Double.parseDouble(x.value)==25),"custom calculated sensor decoded");
            require(fields.getJSONObject("remote_start_session").get("value") instanceof Boolean&&!RakApiVehicle.knownField("remote_start_session"),"new session field tolerated by older Android");
            require(fields.getJSONObject("remote_start_remaining_seconds").getInt("value")==0&&!RakApiVehicle.knownField("remote_start_remaining_seconds"),"new timer field tolerated by older Android");
            if(fields.has("remote_start")){
                require(fields.getJSONObject("remote_start").getBoolean("value"),"legacy StarLine alias preserved");
                require(fields.getJSONObject("fuel_percent").getDouble("value")==42,"legacy percentage preserved");
            }else{
                require(!fields.getJSONObject("remote_start_session").getBoolean("value"),"no legacy alias over other providers");
            }
"""
    replace(probe, anchor, checks + anchor)
    if client == "5.4.5":
        replace(probe, 'if("2.0.6rc1".equals(server)||"2.0.6".equals(server)){',
                'if("2.0.6rc1".equals(server)||"2.0.6".equals(server)||'
                '("2.0.7".equals(server)&&fields.has("remote_start"))){')
    if client == "5.4.4":
        # Old ready flag precedes asynchronous location in this disposable probe.
        path = tests / "RakPresentationProbe.java"
        anchor = "a.cloud.connectionHelp!=null&&a.cloud.connectionHelp.getVisibility()==View.GONE));"
        assert 'coords[0]==52.0&&coords[1]==4.0' in path.read_text(encoding="utf-8")
        replace(path, anchor,
                "a.cloud.connectionHelp!=null&&a.cloud.connectionHelp.getVisibility()==View.GONE&&a.cloud.mapCoordinates()!=null));")


def runner(base, client):
    path = base / "tests/test_rak_api_android.py"
    text = path.read_text(encoding="utf-8")
    prior = "2.0.5" if client == "5.4.4" else "2.0.6"
    anchor = f'server in ("{prior}",'
    assert text.count(anchor) == 2, (path, anchor)
    path.write_text(text.replace(anchor, f'server in ("2.0.7", "{prior}",'), encoding="utf-8")
    if client == "5.4.5":
        run_script = base / "tests/run_android_api_ci.sh"
        old = 'if [[ "${RAK_SERVER_VERSION:-}" == 2.0.6rc1 || "${RAK_SERVER_VERSION:-}" == 2.0.6 ]]; then'
        replace(run_script, old, old.replace(" ]]; then", ' || "${RAK_SERVER_VERSION:-}" == 2.0.7 ]]; then'))


def fixture(path, provider):
    if provider != "starline":
        return
    replace(path, 'provider="fixture"', 'provider="starline"')
    anchor = '                ("binary_sensor", "remote_start", "off", None),'
    replace(path, anchor, '                ("binary_sensor", "remote_start", "on", None),\n'
                         '                ("sensor", "fuel_percent", "42", "%"),')
    anchor = '            if unit is not None:\n'
    replace(path, anchor, '            if suffix == "rpm":\n'
                         '                attrs["vehicle_measured_at"] = "2026-01-01T00:00:00+00:00"\n'
                         + anchor)


if __name__ == "__main__":
    cli = argparse.ArgumentParser()
    cli.add_argument("step", choices=("android-build", "runner", "fixture"))
    cli.add_argument("path", type=Path)
    cli.add_argument("mode")
    args = cli.parse_args()
    modes = ("other", "starline") if args.step == "fixture" else ("5.4.4", "5.4.5")
    assert args.mode in modes
    {"android-build": android_build, "runner": runner, "fixture": fixture}[args.step](args.path, args.mode)
