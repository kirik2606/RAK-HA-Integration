"""Preflight only: assemble and verify the component ZIP in a temporary directory.

No publication, version bump, installation or HA restart. CI is the caller.
"""
from release_versions import LEGACY, stable
import argparse
import ast
import hashlib
import json
import re
from pathlib import Path
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[2]
COMPONENT = ROOT / "custom_components" / "rak_ha"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, help="CI-only preflight archive path")
    parser.add_argument("--version", help="Require an exact manifest version for release")
    args = parser.parse_args()
    manifest = json.loads((COMPONENT / "manifest.json").read_text(encoding="utf-8"))
    catalog = json.loads((ROOT / "hacs.json").read_text(encoding="utf-8"))
    assert manifest["domain"] == "rak_ha"
    assert catalog["name"] == manifest["name"]
    assert catalog["homeassistant"] == "2026.12.0"
    assert stable(manifest["version"]) or re.fullmatch(rf"{LEGACY}rc[1-9][0-9]*", manifest["version"])
    if args.version is not None:
        assert manifest["version"] == args.version
    # The component-only ZIP also distributes code; carry the MIT license
    # and independent-project notices, and verify they match the repo copies.
    for root_name, packaged_name in (("LICENSE", "LICENSE.md"),
                                      ("DISCLAIMER.md", "DISCLAIMER.md"),
                                      ("THIRD_PARTY_NOTICES.md", "THIRD_PARTY_NOTICES.md")):
        expected = (ROOT / root_name).read_text(encoding="utf-8")
        expected = expected.replace("](LICENSE)", "](LICENSE.md)")
        for linked in ("PRIVACY.md", "SECURITY.md"):
            expected = expected.replace("](" + linked + ")",
                "](https://github.com/kirik2606/RAK-HA-Integration/blob/main/" + linked + ")")
        assert (COMPONENT / packaged_name).read_text(encoding="utf-8") == expected, packaged_name
    files = []
    for path in sorted(COMPONENT.rglob("*")):
        assert not path.is_symlink(), "Symlink in package"
        if path.is_dir():
            continue
        rel = path.relative_to(COMPONENT)
        assert not any(part.startswith(".") or part == "__pycache__" for part in rel.parts)
        assert path.suffix in (".py", ".json", ".yaml", ".yml", ".md", ".png"), str(rel)
        if path.suffix == ".png":
            raw = path.read_bytes()
            assert rel.as_posix() == "brand/icon.png"
            assert raw[:8] == b"\x89PNG\r\n\x1a\n" and raw[12:16] == b"IHDR"
            assert int.from_bytes(raw[16:20], "big") == int.from_bytes(raw[20:24], "big") == 256
        if path.suffix == ".py":
            ast.parse(path.read_text(encoding="utf-8"), filename=str(rel))
        elif path.suffix == ".json":
            json.loads(path.read_text(encoding="utf-8"))
        files.append(path)
    names = {path.relative_to(ROOT).as_posix() for path in files}
    for required in ("__init__.py", "manifest.json", "config_flow.py",
                     "strings.json", "translations/ru.json", "translations/en.json", "brand/icon.png",
                     "LICENSE.md", "DISCLAIMER.md", "THIRD_PARTY_NOTICES.md"):
        assert "custom_components/rak_ha/" + required in names
    with tempfile.TemporaryDirectory() as directory:
        archive = Path(directory) / "rak_ha-preflight.zip"
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as out:
            for path in files:
                info = zipfile.ZipInfo(path.relative_to(ROOT).as_posix(), date_time=(2020, 1, 1, 0, 0, 0))
                info.external_attr = (0o100644 << 16)
                info.compress_type = zipfile.ZIP_DEFLATED
                out.writestr(info, path.read_bytes())
        with zipfile.ZipFile(archive) as check:
            assert check.testzip() is None
            assert set(check.namelist()) == names
            for path in files:
                assert check.read(path.relative_to(ROOT).as_posix()) == path.read_bytes()
        print("PASS: component-only archive, syntax, manifests, translations and CRC")
        print("Preflight SHA256:", hashlib.sha256(archive.read_bytes()).hexdigest())
        if args.output is not None:
            with args.output.open("xb") as target:
                target.write(archive.read_bytes())


if __name__ == "__main__":
    main()
