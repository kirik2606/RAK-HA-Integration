"""Extend only the pinned Android test harness and its disposable HA fixture."""
import argparse
import os
from pathlib import Path

VER = os.environ.get("RAK_SERVER_VERSION", "2.0.6rc1")
if VER not in {"2.0.6rc1", "2.0.6"}:
    raise ValueError("Unsupported gateway revision for the telemetry probe")


def replace(path, anchor, value):
    src = path.read_text(encoding="utf-8")
    assert src.count(anchor) == 1, (path, anchor)
    path.write_text(src.replace(anchor, value), encoding="utf-8")


def android_build(base):
    tests = base / "app/src/androidTest/java/ru/rak/ha"
    sensor = tests / "RakSensorChecks.java"
    anchor = 'require("2.0.5".equals(expectedServer)||'
    replace(sensor, anchor, f'require("{VER}".equals(expectedServer)||"2.0.5".equals(expectedServer)||')
    probe = tests / "RakCarReadProbe.java"
    anchor = "            JSONObject summary=RakTelemetrySummary.of(caps,fields,new JSONObject(),reply);"
    checks = """            require(RakSensorCatalog.parse(reply).stream().anyMatch(x->x.id.equals("sensor.rak_extra_custom_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa")&&x.unit.equals("L")&&Double.parseDouble(x.value)==25),"custom calculated sensor decoded");
            require(RakSensorCatalog.parse(reply).stream().noneMatch(x->x.id.equals("sensor.rak_extra_custom_bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb")),"foreign custom sensor isolated");
            require(fields.getJSONObject("remote_start").getBoolean("value")&&!RakApiVehicle.knownField("remote_start"),"new autostart field tolerated by stable Android");
            require(fields.getJSONObject("fuel_percent").getDouble("value")==42&&!RakApiVehicle.knownField("fuel_percent"),"new percentage field tolerated by stable Android");
            require(fields.getJSONObject("rpm").getString("vehicle_measured_at").equals("2026-01-01T00:00:00+00:00"),"new measured timestamp preserved");
"""
    replace(probe, anchor, checks + anchor)
    anchor = '                require(cloud.slotValue(extra,false).startsWith("42")&&"Off".equals(cloud.slotValue(text,true)),"typed extra formatting");'
    replace(probe, anchor, anchor + '\n                require(cloud.slotOptions().contains("sensor.rak_extra_custom_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa")&&cloud.slotValue("sensor.rak_extra_custom_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",false).startsWith("25"),"custom sensor selectable in dashboard");')


def runner(base):
    path = base / "tests/test_rak_api_android.py"
    for versions in ('"2.0.5", "2.0.4", "2.0.4rc5", "2.0.4rc6", "2.0.4rc7"',
                     '"2.0.5", "2.0.4", "2.0.4rc6", "2.0.4rc7"'):
        replace(path, "server in (" + versions + ")", "server in (" + f'"{VER}", ' + versions + ")")


def fixture(path):
    replace(path, 'provider="fixture"', 'provider="starline"')
    anchor = '            ("sensor", "rpm", "0", "RPM"),'
    replace(path, anchor, anchor + '\n            ("sensor", "fuel_percent", "42", "%"),\n            ("binary_sensor", "remote_start", "on", None),')
    anchor = '            if unit is not None:\n'
    replace(path, anchor, '            if suffix == "rpm":\n                attrs["vehicle_measured_at"] = "2026-01-01T00:00:00+00:00"\n' + anchor)


if __name__ == "__main__":
    cli = argparse.ArgumentParser()
    cli.add_argument("step", choices=("android-build", "runner", "fixture"))
    cli.add_argument("path", type=Path)
    args = cli.parse_args()
    {"android-build": android_build, "runner": runner, "fixture": fixture}[args.step](args.path)
