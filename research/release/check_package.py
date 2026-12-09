"""Preflight only: assemble and verify the component ZIP in a temporary directory.

No publication, version bump, installation or HA restart. CI is the caller.
"""
import ast
import hashlib
import json
from pathlib import Path
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[2]
COMPONENT = ROOT / "custom_components" / "rak_ha"


def main():
    manifest = json.loads((COMPONENT / "manifest.json").read_text(encoding="utf-8"))
    catalog = json.loads((ROOT / "hacs.json").read_text(encoding="utf-8"))
    assert manifest["domain"] == "rak_ha"
    assert catalog["name"] == manifest["name"]
    assert catalog["homeassistant"] == "2026.12.0"
    assert manifest["version"] == "0.0.0", "Internal preflight must not publish a release"
    files = []
    for path in sorted(COMPONENT.rglob("*")):
        assert not path.is_symlink(), "Symlink in package"
        if path.is_dir():
            continue
        rel = path.relative_to(COMPONENT)
        assert not any(part.startswith(".") or part == "__pycache__" for part in rel.parts)
        assert path.suffix in (".py", ".json", ".yaml", ".yml", ".md"), str(rel)
        if path.suffix == ".py":
            ast.parse(path.read_text(encoding="utf-8"), filename=str(rel))
        elif path.suffix == ".json":
            json.loads(path.read_text(encoding="utf-8"))
        files.append(path)
    names = {path.relative_to(ROOT).as_posix() for path in files}
    for required in ("__init__.py", "manifest.json", "config_flow.py",
                     "strings.json", "translations/ru.json", "translations/en.json"):
        assert "custom_components/rak_ha/" + required in names
    with tempfile.TemporaryDirectory() as directory:
        archive = Path(directory) / "rak_ha-preflight.zip"
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as out:
            for path in files:
                out.write(path, path.relative_to(ROOT).as_posix())
        with zipfile.ZipFile(archive) as check:
            assert check.testzip() is None
            assert set(check.namelist()) == names
            for path in files:
                assert check.read(path.relative_to(ROOT).as_posix()) == path.read_bytes()
        print("PASS: component-only archive, syntax, manifests, translations and CRC")
        print("Preflight SHA256:", hashlib.sha256(archive.read_bytes()).hexdigest())


if __name__ == "__main__":
    main()
