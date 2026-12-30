"""Publish the already validated 26.12.30.1 package; no rebuild or tag overwrite."""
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
SOURCE = "8e1a26d86a8dbb97151100719ef02069da6040f5"
TREE = "547a5c922ac719bd5eb13f9e806723c6a1d2b187"
BRANCH = "release/calver-26.12.30.1"
RELEASE_BRANCH = "promotion/gateway-26.12.30.1-verified-package"
RUN = 52708526237
TAG = "v26.12.30.1"
VERSION = "26.12.30.1"
EXPECTED = {"validated-package", "marketplace-validation", "Exact Car 26.12.30.1 with Gateway 26.12.30.1", "Exact Car 26.12.28.1 with Gateway 26.12.30.1", "Exact Car 26.12.25.1 with Gateway 26.12.30.1", "Exact Car 2.0.20 with Gateway 26.12.30.1", "Exact Car 2.0.9 with Gateway 26.12.30.1"}
FILES = {"rak_ha-26.12.30.1.zip", "rak_ha-26.12.30.1.zip.sha256"}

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
         {(".github/release-staging/gateway-26.12.30.1-publish.py", "added"),
          (".github/workflows/publish-verified-gateway-26.12.30.1.yml", "added")}, "promotion tree scope")
    need(get("git/ref/heads/" + BRANCH)["object"]["sha"] == SOURCE, "candidate head")
    need(get("git/ref/heads/main")["object"]["sha"] == SOURCE, "exact main head")
    c = get("git/commits/" + SOURCE)
    need(c["tree"]["sha"] == TREE and [p["sha"] for p in c["parents"]] == ['c460b173df25ed0f236f7e56f902617b439f175e'], "exact candidate tree and lineage")
    need(get("compare/5467a8a3e28cd09f9e57a8df661d3b65533e93d5..."+SOURCE)["merge_base_commit"]["sha"] == "5467a8a3e28cd09f9e57a8df661d3b65533e93d5", "exact reviewed previous main ancestry")
    run = get(f"actions/runs/{RUN}")
    need((run["path"], run["event"], run["head_sha"], run["head_branch"], run["status"], run["conclusion"])
         == (".github/workflows/validate-stable-26.12.30.1.yml", "push", SOURCE, BRANCH, "completed", "success"),
         "exact successful CI")
    attempt = run["run_attempt"]
    need(attempt == 1 and run["workflow_id"] == 474057942, "exact reviewed run attempt and workflow")
    jobs = get(f"actions/runs/{RUN}/attempts/{attempt}/jobs?per_page=100")
    need(jobs["total_count"] == 7 and {x["name"] for x in jobs["jobs"]} == EXPECTED
         and {x["name"]: x["id"] for x in jobs["jobs"]} == {"validated-package":163124745709,"marketplace-validation":163124745277,"Exact Car 26.12.30.1 with Gateway 26.12.30.1":163124745689,"Exact Car 26.12.28.1 with Gateway 26.12.30.1":163124745675,"Exact Car 26.12.25.1 with Gateway 26.12.30.1":163124745659,"Exact Car 2.0.20 with Gateway 26.12.30.1":163124745664,"Exact Car 2.0.9 with Gateway 26.12.30.1":163124745625}
         and all(x["head_sha"] == SOURCE and x["status"] == "completed" and x["conclusion"] == "success"
                 for x in jobs["jobs"]), "all seven expected jobs green")
    # The ordinary candidate Android/real HA transport workflow must also
    # have succeeded on the exact same source, not a later or other-branch run.
    ordinary_run = 52708526229
    ordinary = get(f"actions/runs/{ordinary_run}")
    need((ordinary["path"], ordinary["event"], ordinary["head_sha"], ordinary["head_branch"], ordinary["status"], ordinary["conclusion"])
         == (".github/workflows/android-compatibility.yml", "push", SOURCE, BRANCH, "completed", "success"),
         "exact successful ordinary transport CI")
    need(ordinary["workflow_id"] == 446913189 and ordinary["run_attempt"] == 1, "exact reviewed ordinary transport run")
    ordinary_jobs = get(f"actions/runs/{ordinary_run}/attempts/{ordinary['run_attempt']}/jobs?per_page=100")
    need(ordinary_jobs["total_count"] == 3 and {x["name"] for x in ordinary_jobs["jobs"]}
         == {"build", "emulator (35)", "emulator (29)"}
         and {x["name"]: x["id"] for x in ordinary_jobs["jobs"]} == {"build": 163124745099, "emulator (35)": 163125079150, "emulator (29)": 163125079187}
         and all(x["head_sha"] == SOURCE and x["status"] == "completed" and x["conclusion"] == "success"
                 for x in ordinary_jobs["jobs"]), "all three ordinary expected jobs green")
    # Also retain the exact already-existing repository/foundation evidence.
    # Older repository-validation's conditional HACS job is intentionally skipped on this branch:
    # actual Marketplace/HACS above must be green.
    require_other_run(52708526241,447056752,".github/workflows/validate.yml",
                      {"hassfest": (163124744648,"success"), "hacs": (163124747283,"skipped")})
    require_other_run(52708526245,446771087,".github/workflows/foundation.yml",
                      {"foundation": (163124745182,"success")})
    artifacts = get(f"actions/runs/{RUN}/artifacts?name=rak-gateway-2612301-candidate-{SOURCE}")["artifacts"]
    need(len(artifacts) == 1, "unique package")
    a = artifacts[0]
    need(a["id"] == 18223665417 and a["digest"] == "sha256:97800d32e79b1163e2afe07245a740b4045f914bd10787cd41cbecaadaa30b1c" and a["size_in_bytes"] == 113140, "independently verified immutable artifact")
    need(a["name"] == f"rak-gateway-2612301-candidate-{SOURCE}" and not a["expired"]
         and a["workflow_run"]["id"] == RUN and a["workflow_run"]["head_sha"] == SOURCE
         and a["workflow_run"]["head_branch"] == BRANCH, "package provenance")
    raw = gh(f"actions/artifacts/{a['id']}/zip")
    need(a["digest"] == "sha256:" + sha(raw) and a["size_in_bytes"] == len(raw), "archive bytes")
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        need(len(z.namelist()) == 3 and set(z.namelist()) == FILES | {"source-sha"} and z.testzip() is None,
             "archived files")
        need(z.read("source-sha").decode().strip() == SOURCE, "source marker")
        values = {n: z.read(n) for n in FILES}
    need(values["rak_ha-26.12.30.1.zip.sha256"].decode().split() == [sha(values["rak_ha-26.12.30.1.zip"]), "rak_ha-26.12.30.1.zip"], "sidecar")
    need(len(values["rak_ha-26.12.30.1.zip"]) == 119214 and
         sha(values["rak_ha-26.12.30.1.zip"]) == "1698ea06876cad2d8813366259d08d5bbec24d88a7bd20457f664b11aceaa6ec",
         "independently verified release ZIP bytes")
    need(len(values["rak_ha-26.12.30.1.zip.sha256"]) == 88 and
         sha(values["rak_ha-26.12.30.1.zip.sha256"]) == "9137549bdb99fac1c6bcbe67464925205d2a1724220668aa9585bb736bbe88ed",
         "independently verified sidecar bytes")
    with zipfile.ZipFile(io.BytesIO(values["rak_ha-26.12.30.1.zip"])) as z:
        need(z.testzip() is None and len(z.namelist()) == len(set(z.namelist())), "component integrity")
        m = json.loads(z.read("custom_components/rak_ha/manifest.json"))
        need((m["domain"], m["version"]) == ("rak_ha", VERSION), "component version")
        need(len(z.namelist()) == 46, "reviewed component inventory")
    print("ALL_EXACT_CI_AND_PACKAGE_VERIFIED", RUN, a["id"], [(n, len(b), sha(b)) for n,b in values.items()], flush=True)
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
    need(prior["id"] == 496973089 and prior["tag_name"] == 'v26.12.25.1'
         and prior["target_commitish"] == '358a2c1c6d0acdab4a100d6fb1988eeaa20037fc'
         and get("commits/" + 'v26.12.25.1')["sha"] == '358a2c1c6d0acdab4a100d6fb1988eeaa20037fc'
         and not prior["draft"] and not prior["prerelease"], "previous Latest changed")
    old_assets = {a["name"]: a for a in prior["assets"]}
    expected = {'rak_ha-26.12.25.1.zip': (938749195, 118831, '9b91d117086375853aad50c5343c5c406d01d005c5583948fd886921b5affd07'), 'rak_ha-26.12.25.1.zip.sha256': (938749234, 88, 'e58b98b3b6fbc5f07cfc23e65c69822e1a0dc4b931429b523b58b8255703947a')}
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
    peer_commit = json.loads(subprocess.check_output(["gh","api",f"repos/{peer_repo}/commits/v26.12.30.1"]))
    need(peer["id"] == 503652178 and peer["tag_name"] == "v26.12.30.1" and peer["draft"] is False and peer["prerelease"] is False
         and peer["target_commitish"] == "c31e5fad0e7496ccc212e65f2c7acc3fe5ca887a"
         and peer_commit["sha"] == "c31e5fad0e7496ccc212e65f2c7acc3fe5ca887a", "exact published Car")
    expected = {
        "rak_car.zip": (970513265,161858,"8c10ce5817fad344f444b6e25cd5ad7c1ee821415c6007022b937258a954f7a7"),
        "rak_car.zip.sha256": (970513264,78,"6ad342e32e59eb8035e98735fe3edc68b0cd5f334f76f3006b6046a241bf86d2"),
    }
    need(len(peer["assets"]) == 2 and {a["name"] for a in peer["assets"]} == set(expected),
         "exact published Car asset set")
    for asset in peer["assets"]:
        n = asset["name"]
        asset_id, size, digest = expected[n]
        url = f"https://github.com/{peer_repo}/releases/download/v26.12.30.1/{n}"
        need(asset["id"] == asset_id and asset["state"] == "uploaded" and asset["size"] == size and asset["digest"] == "sha256:" + digest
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
    notes = "# RAK HA Integration 26.12.30.1\n\nШлюз теперь может передавать необязательный `connection.vehicle_presence` из точно привязанного RAK Car. Это явный статус машины поставщика с исходным временем: для StarLine метка активности передаётся отдельно как прокси порядка. Повтор старого снимка HA не делает его новым, а транспортные ошибки, неизвестное состояние и недоступность сущности не означают offline. Tecel и старые/непроверенные источники не синтезируют этот признак.\n\nПоддержка новой индикации через телефон требует совместимых версий RAK Car Integration и Android. Старые клиенты/источники продолжают использовать прежнюю схему. Набор прав, маршруты, сценарии и команды не изменены; ACK не подтверждает физическое исполнение, неизвестная ошибка не означает offline. См. [GW-03 и GW-06](PRODUCT_SPEC.md#gw-03).\n\nОбновите через HA Marketplace/HACS; при необходимости сохраните резервную копию и откатитесь на предыдущую стабильную версию 26.12.25.1. Пакет и контрольная сумма будут опубликованы после успешной проверки точного SHA. Физические автомобили не проверялись.\n"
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
    need(get("git/ref/heads/main")["object"]["sha"] == SOURCE, "main changed during preparation")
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
