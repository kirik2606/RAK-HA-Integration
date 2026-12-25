"""Publish the already validated 26.12.25.1 package; no rebuild or tag overwrite."""
import hashlib
import io
import json
import os
import subprocess
import time
import urllib.error
import urllib.request
import zipfile

REPO = "kirik2606/RAK-HA-Integration"
SOURCE = "358a2c1c6d0acdab4a100d6fb1988eeaa20037fc"
TREE = "9282387432914105c22fbd6e7dcb11c03ae513e8"
BRANCH = "release/calver-26.12.25.1"
RELEASE_BRANCH = "promotion/gateway-26.12.25.1-verified-package"
RUN = 51731490773
TAG = "v26.12.25.1"
VERSION = "26.12.25.1"
EXPECTED = {"validated-package", "marketplace-validation", "Exact Car 26.12.25.1 with Gateway 26.12.25.1", "Exact Car 2.0.20 with Gateway 26.12.25.1", "Exact Car 2.0.9 with Gateway 26.12.25.1"}
FILES = {"rak_ha-26.12.25.1.zip", "rak_ha-26.12.25.1.zip.sha256"}

def need(ok, message):
    if not ok:
        raise RuntimeError("REFUSED: " + message)

def gh(path, *, opt=(), data=None):
    return subprocess.check_output(["gh", "api", *opt, f"repos/{REPO}/{path}"], input=data)

def get(path):
    return json.loads(gh(path))

def sha(b):
    return hashlib.sha256(b).hexdigest()

def require_other_run(run_id, workflow_id, path, expected):
    run = get(f"actions/runs/{run_id}")
    need((run["path"],run["workflow_id"],run["event"],run["head_sha"],run["head_branch"],
          run["run_attempt"],run["status"],run["conclusion"]) ==
         (path,workflow_id,"push",SOURCE,BRANCH,1,"completed","success"), "exact mandatory additional CI")
    jobs = get(f"actions/runs/{run_id}/attempts/1/jobs?per_page=100")
    need(jobs["total_count"] == len(expected) and
         {x["name"]: (x["id"],x["conclusion"]) for x in jobs["jobs"]} == expected and
         all(x["head_sha"] == SOURCE and x["status"] == "completed" for x in jobs["jobs"]),
         "exact additional workflow job evidence")


def verified_package():
    e = os.environ
    # Template placeholders are never valid commit/digest values.
    need(len(SOURCE) == len(TREE) == 40
         and all(c in "0123456789abcdef" for c in SOURCE + TREE), "filled exact source/tree pins")
    need(e["GITHUB_REPOSITORY"] == REPO and e["GITHUB_REF"] == "refs/heads/" + RELEASE_BRANCH
         and e["GITHUB_ACTOR"] == e["GITHUB_TRIGGERING_ACTOR"] == "kirik2606"
         and e["GITHUB_EVENT_NAME"] == "push" and e["GITHUB_RUN_ATTEMPT"] == "1", "run context")
    need(get("git/ref/heads/" + RELEASE_BRANCH)["object"]["sha"] == e["GITHUB_SHA"], "promotion head")
    commit = get("commits/" + e["GITHUB_SHA"])
    need([p["sha"] for p in commit["parents"]] == [SOURCE], "promotion parent")
    need({(f["filename"], f["status"]) for f in commit["files"]} ==
         {(".github/release-staging/gateway-26.12.25.1-publish.py", "added"),
          (".github/workflows/publish-verified-gateway-26.12.25.1.yml", "added")}, "promotion tree scope")
    need(get("git/ref/heads/" + BRANCH)["object"]["sha"] == SOURCE, "candidate head")
    c = get("git/commits/" + SOURCE)
    need(c["tree"]["sha"] == TREE and [p["sha"] for p in c["parents"]] == ['1b98c061f585ee7a02694e5707d2bc6e3600ae6f'], "exact candidate tree and lineage")
    need(get("compare/e812808e99f7a09bdc150a50e03c07ebd45d9f75..."+SOURCE)["merge_base_commit"]["sha"] == "e812808e99f7a09bdc150a50e03c07ebd45d9f75", "exact reviewed previous main ancestry")
    run = get(f"actions/runs/{RUN}")
    need((run["path"], run["event"], run["head_sha"], run["head_branch"], run["status"], run["conclusion"])
         == (".github/workflows/validate-stable-26.12.25.1.yml", "push", SOURCE, BRANCH, "completed", "success"),
         "exact successful CI")
    attempt = run["run_attempt"]
    need(attempt == 1 and run["workflow_id"] == 467669068, "exact reviewed run attempt and workflow")
    jobs = get(f"actions/runs/{RUN}/attempts/{attempt}/jobs?per_page=100")
    need(jobs["total_count"] == 5 and {x["name"] for x in jobs["jobs"]} == EXPECTED
         and {x["name"]: x["id"] for x in jobs["jobs"]} == {"validated-package": 159921336899, "marketplace-validation": 159921336376, "Exact Car 26.12.25.1 with Gateway 26.12.25.1": 159921337053, "Exact Car 2.0.20 with Gateway 26.12.25.1": 159921336803, "Exact Car 2.0.9 with Gateway 26.12.25.1": 159921336766}
         and all(x["head_sha"] == SOURCE and x["status"] == "completed" and x["conclusion"] == "success"
                 for x in jobs["jobs"]), "all five expected jobs green")
    # The ordinary candidate Android/real HA transport workflow must also
    # have succeeded on the exact same source, not a later or other-branch run.
    ordinary_run = 51731490901
    ordinary = get(f"actions/runs/{ordinary_run}")
    need((ordinary["path"], ordinary["event"], ordinary["head_sha"], ordinary["head_branch"], ordinary["status"], ordinary["conclusion"])
         == (".github/workflows/android-compatibility.yml", "push", SOURCE, BRANCH, "completed", "success"),
         "exact successful ordinary transport CI")
    need(ordinary["workflow_id"] == 446913189 and ordinary["run_attempt"] == 1, "exact reviewed ordinary transport run")
    ordinary_jobs = get(f"actions/runs/{ordinary_run}/attempts/{ordinary['run_attempt']}/jobs?per_page=100")
    need(ordinary_jobs["total_count"] == 3 and {x["name"] for x in ordinary_jobs["jobs"]}
         == {"build", "emulator (35)", "emulator (29)"}
         and {x["name"]: x["id"] for x in ordinary_jobs["jobs"]} == {"build": 159921337460, "emulator (35)": 159921724523, "emulator (29)": 159921724543}
         and all(x["head_sha"] == SOURCE and x["status"] == "completed" and x["conclusion"] == "success"
                 for x in ordinary_jobs["jobs"]), "all three ordinary expected jobs green")
    # Also retain the exact already-existing repository/foundation evidence.
    # Older repository-validation's conditional HACS job is intentionally skipped on this branch:
    # actual Marketplace/HACS above must be green.
    require_other_run(51731490676,447056752,".github/workflows/validate.yml",
                      {"hassfest": (159921335684,"success"), "hacs": (159921338434,"skipped")})
    require_other_run(51731490757,446771087,".github/workflows/foundation.yml",
                      {"foundation": (159921336104,"success")})
    artifacts = get(f"actions/runs/{RUN}/artifacts?name=rak-gateway-2612251-candidate-{SOURCE}")["artifacts"]
    need(len(artifacts) == 1, "unique package")
    a = artifacts[0]
    need(a["id"] == 17827526405 and a["digest"] == "sha256:fb16db9ee63b74af847fc9559a33a8a2a86d308c40a071b6e6e5644a6444d4ae" and a["size_in_bytes"] == 112758, "independently verified immutable artifact")
    need(a["name"] == f"rak-gateway-2612251-candidate-{SOURCE}" and not a["expired"]
         and a["workflow_run"]["id"] == RUN and a["workflow_run"]["head_sha"] == SOURCE
         and a["workflow_run"]["head_branch"] == BRANCH, "package provenance")
    raw = gh(f"actions/artifacts/{a['id']}/zip")
    need(a["digest"] == "sha256:" + sha(raw) and a["size_in_bytes"] == len(raw), "archive bytes")
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        need(len(z.namelist()) == 3 and set(z.namelist()) == FILES | {"source-sha"} and z.testzip() is None,
             "archived files")
        need(z.read("source-sha").decode().strip() == SOURCE, "source marker")
        values = {n: z.read(n) for n in FILES}
    need(values["rak_ha-26.12.25.1.zip.sha256"].decode().split() == [sha(values["rak_ha-26.12.25.1.zip"]), "rak_ha-26.12.25.1.zip"], "sidecar")
    need(len(values["rak_ha-26.12.25.1.zip"]) == 118831 and
         sha(values["rak_ha-26.12.25.1.zip"]) == "9b91d117086375853aad50c5343c5c406d01d005c5583948fd886921b5affd07",
         "independently verified release ZIP bytes")
    need(len(values["rak_ha-26.12.25.1.zip.sha256"]) == 88 and
         sha(values["rak_ha-26.12.25.1.zip.sha256"]) == "e58b98b3b6fbc5f07cfc23e65c69822e1a0dc4b931429b523b58b8255703947a",
         "independently verified sidecar bytes")
    with zipfile.ZipFile(io.BytesIO(values["rak_ha-26.12.25.1.zip"])) as z:
        need(z.testzip() is None and len(z.namelist()) == len(set(z.namelist())), "component integrity")
        m = json.loads(z.read("custom_components/rak_ha/manifest.json"))
        need((m["domain"], m["version"]) == ("rak_ha", VERSION), "component version")
        need(len(z.namelist()) == 46, "reviewed component inventory")
    print("EIGHT_JOBS_AND_EXACT_PACKAGE_VERIFIED", RUN, a["id"], [(n, len(b), sha(b)) for n,b in values.items()], flush=True)
    return values

def metadata(r, draft, values):
    need(r["tag_name"] == TAG and r["target_commitish"] == SOURCE and r["draft"] is draft
         and r["prerelease"] is False, "release identity")
    need(len(r["assets"]) == 2 and {a["name"] for a in r["assets"]} == FILES, "exact release assets")
    for a in r["assets"]:
        b = values[a["name"]]
        need(a["state"] == "uploaded" and a["size"] == len(b) and a["digest"] == "sha256:" + sha(b),
             "asset metadata")
    return r["assets"]

def verify_previous_latest():
    # Bound to prior published metadata and public bytes, before and after draft readback.
    prior = get("releases/latest")
    need(prior["id"] == 496559789 and prior["tag_name"] == 'v2.0.17'
         and prior["target_commitish"] == 'e812808e99f7a09bdc150a50e03c07ebd45d9f75'
         and get("commits/" + 'v2.0.17')["sha"] == 'e812808e99f7a09bdc150a50e03c07ebd45d9f75'
         and not prior["draft"] and not prior["prerelease"], "previous Latest changed")
    old_assets = {a["name"]: a for a in prior["assets"]}
    expected = {'rak_ha-2.0.17.zip': (936512029, 118214, '55be42fc737b941a18cf89d33a92e94425c46dbd9fb9bdef8437a952e8eca1b1'), 'rak_ha-2.0.17.zip.sha256': (936511988, 84, '6170eb62e1dbb215c25202ba4f46309b2b4d2082466cc9f645aeb913c3acc33c')}
    need(len(prior["assets"]) == 2 and set(old_assets) == set(expected), "previous Latest asset inventory")
    for n, (asset_id, size, digest) in expected.items():
        a = old_assets[n]
        need(a["id"] == asset_id and a["state"] == "uploaded" and a["size"] == size
             and a["digest"] == "sha256:" + digest, "previous Latest asset identity changed")
        url = f"https://github.com/{REPO}/releases/download/{prior['tag_name']}/{n}"
        need(a["browser_download_url"] == url, "previous public URL")
        with urllib.request.urlopen(url, timeout=60) as response:
            raw = response.read(size + 1)
        need(len(raw) == size and sha(raw) == digest, "previous Latest public asset readback")


def verify_public_car():
    peer_repo = "kirik2606/RAK-Car-Integration"
    peer = json.loads(subprocess.check_output(["gh","api",f"repos/{peer_repo}/releases/latest"]))
    peer_commit = json.loads(subprocess.check_output(["gh","api",f"repos/{peer_repo}/commits/v26.12.25.1"]))
    need(peer["tag_name"] == "v26.12.25.1" and peer["draft"] is False and peer["prerelease"] is False
         and peer["target_commitish"] == "5143efde2331ccbbd66496f5319b40624817b59a"
         and peer_commit["sha"] == "5143efde2331ccbbd66496f5319b40624817b59a", "exact published Car")
    expected = {
        "rak_car.zip": (159632,"0ba0739708cc5f1039e784812b2b28fcaf5c4b63189f6b6b9cab407326fb3825"),
        "rak_car.zip.sha256": (78,"ce50a5de9ed9391a8a7e6e17421e88c9bd55b11a7109b770854f4257aed8149e"),
    }
    need(len(peer["assets"]) == 2 and {a["name"] for a in peer["assets"]} == set(expected),
         "exact published Car asset set")
    for asset in peer["assets"]:
        n = asset["name"]
        size, digest = expected[n]
        url = f"https://github.com/{peer_repo}/releases/download/v26.12.25.1/{n}"
        need(asset["state"] == "uploaded" and asset["size"] == size and asset["digest"] == "sha256:" + digest
             and asset["browser_download_url"] == url, "exact published Car asset")
        with urllib.request.urlopen(url, timeout=60) as response:
            b = response.read(size + 1)
        need(len(b) == size and sha(b) == digest, "public Car package readback")


def main():
    values = verified_package()
    verify_previous_latest()
    result = subprocess.run(["git", "ls-remote", "--exit-code", f"https://github.com/{REPO}.git", f"refs/tags/{TAG}"],
                            capture_output=True, timeout=30)
    need(result.returncode == 2 and not result.stdout, "new tag already exists or could not verify absence")
    matches = gh("releases?per_page=100", opt=("--paginate", "--jq", f'.[] | select(.tag_name=="{TAG}") | .id')).strip()
    need(not matches, "matching draft/release already exists; inspect instead of overwriting")
    verify_public_car()
    # Notes reviewed in this two-file promotion commit, not a source change.
    notes = 'Новый календарный номер выпуска — 26.12.25.1.\n\n- Исправлена нормализация единиц расстояния и температуры при передаче показаний в приложение.\n- Для сохранённого пробега, конфликтующих показаний двигателя и расчётного таймера ZONT передаются дополнительные признаки достоверности и источника данных.\n- Исправления сохраняют существующие права, привязки и протокол API v2; обычное обновление не требует повторного сопряжения.\n\nОбновление через HACS. Совместимый RAK Car Integration — 26.12.25.1. Минимальный Home Assistant — 2026.12.0.\n'
    need(bool(notes.strip()), "release notes")
    r = json.loads(gh("releases", opt=("--method", "POST", "--input", "-"), data=json.dumps({
        "tag_name": TAG, "target_commitish": SOURCE, "name": f"RAK HA Integration {VERSION}",
        "body": notes, "draft": True, "prerelease": False, "make_latest": "false"}).encode()))
    rid = r["id"]
    need(r["draft"] and r["tag_name"] == TAG and r["target_commitish"] == SOURCE and not r["assets"], "new private draft")
    print("DRAFT_CREATED", rid, flush=True)
    for n, b in values.items():
        req = urllib.request.Request(f"https://uploads.github.com/repos/{REPO}/releases/{rid}/assets?name={n}",
            data=b, method="POST", headers={"Authorization": "Bearer " + os.environ["GH_TOKEN"],
                                           "Content-Type": "application/octet-stream"})
        with urllib.request.urlopen(req, timeout=60) as response:
            a = json.load(response)
        need(a["name"] == n and a["size"] == len(b) and a["digest"] == "sha256:" + sha(b), "upload receipt")
    assets = metadata(get(f"releases/{rid}"), True, values)
    for a in assets:
        need(gh(f"releases/assets/{a['id']}", opt=("-H", "Accept: application/octet-stream")) == values[a["name"]],
             "draft asset byte readback")
    verify_previous_latest()
    need(get("git/ref/heads/" + BRANCH)["object"]["sha"] == SOURCE, "candidate head changed during preparation")
    verify_public_car()
    r = json.loads(gh(f"releases/{rid}", opt=("--method", "PATCH", "--input", "-"),
                      data=json.dumps({"draft": False, "prerelease": False, "make_latest": "true"}).encode()))
    metadata(r, False, values)
    print("PROMOTED", rid, flush=True)
    for attempt in range(10):
        try:
            latest = get("releases/latest")
            need(latest["id"] == rid and get(f"commits/{TAG}")["sha"] == SOURCE, "latest/tag")
            for a in metadata(latest, False, values):
                url = f"https://github.com/{REPO}/releases/download/{TAG}/{a['name']}"
                need(a["browser_download_url"] == url, "public asset URL")
                with urllib.request.urlopen(url, timeout=60) as response:
                    need(response.read(len(values[a["name"]]) + 1) == values[a["name"]], "public asset byte readback")
            print("PUBLIC_STABLE_VERIFIED", rid, TAG, SOURCE, flush=True)
            return
        except (RuntimeError, urllib.error.URLError, TimeoutError):
            if attempt == 9:
                raise
            time.sleep(3)

if __name__ == "__main__":
    main()
