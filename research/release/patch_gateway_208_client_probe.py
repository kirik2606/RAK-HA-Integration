"""Inject only test compatibility assertions into disposable legacy client trees."""
import sys
import subprocess
from pathlib import Path


OLD = "2.0.7"
NEW = "2.0.8"
HERE = Path(__file__).resolve().parent


def change_versions(path, token, *, expected=None):
    text = path.read_text(encoding="utf-8")
    if expected is not None:
        assert text.count(token) == expected, path
    else:
        assert token in text, path
    path.write_text(text.replace(token, token.replace(OLD, NEW)), encoding="utf-8")


stage, path_arg, client, *provider = sys.argv[1:]
path = Path(path_arg)
assert stage in {"android-build", "runner", "fixture"}
assert client in {"5.4.4", "5.4.5", "5.4.6"}
if client != "5.4.6":
    subprocess.run([sys.executable, HERE / "patch_autostart_client_probe.py", stage, path,
                    provider[0] if stage == "fixture" else client], check=True)
    if stage == "android-build":
        tests = path / "app/src/androidTest/java/ru/rak/ha"
        change_versions(tests / "RakSensorChecks.java", f'"{OLD}".equals(expectedServer)', expected=1)
        if client == "5.4.5":
            change_versions(tests / "RakCarReadProbe.java", f'"{OLD}".equals(server)', expected=1)
    if stage == "runner":
        change_versions(path / "tests/test_rak_api_android.py", f'server in ("{OLD}",', expected=2)
        if client == "5.4.5":
            change_versions(path / "tests/run_android_api_ci.sh", f'== {OLD}', expected=1)
elif stage == "android-build":
    tests = path / "app/src/androidTest/java/ru/rak/ha"
    change_versions(tests / "RakSensorChecks.java", f'"{OLD}".equals(expectedServer)', expected=1)
    change_versions(tests / "RakCarReadProbe.java", f'"{OLD}".equals(server)')
elif stage == "runner":
    target = path / "tests/test_rak_api_android.py"
    change_versions(target, f'server in ("{OLD}",', expected=2)
    change_versions(target, f'if server == "{OLD}":', expected=1)
else:
    # v5.4.6 matrix expects its exact, checked-in disposable StarLine fixture.
    assert provider == ["starline"]
    subprocess.run([sys.executable, Path("tests/patch_autostart_gateway_fixture.py"), path], check=True)

