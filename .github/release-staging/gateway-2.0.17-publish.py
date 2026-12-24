"""Publish the already validated 2.0.17 package; no rebuild or tag overwrite."""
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
SOURCE = "e812808e99f7a09bdc150a50e03c07ebd45d9f75"
TREE = "f9557ef12896b599617a7960b103ef8433a12f85"
BRANCH = "release/tecel-idle-wake-2.0.17"
RELEASE_BRANCH = "promotion/gateway-2.0.17-verified-package"
RUN = int("51650438887")
TAG = "v2.0.17"
VERSION = "2.0.17"
EXPECTED = {"validated-package", "marketplace-validation", "Exact Car 2.0.20 with Gateway 2.0.17", "Exact Car 2.0.19 with Gateway 2.0.17", "Exact Car 2.0.9 with Gateway 2.0.17"}
FILES = {"rak_ha-2.0.17.zip", "rak_ha-2.0.17.zip.sha256"}

def need(ok, message):
    if not ok:
        raise RuntimeError("REFUSED: " + message)

def gh(path, *, opt=(), data=None):
    return subprocess.check_output(["gh", "api", *opt, f"repos/{REPO}/{path}"], input=data)

def get(path):
    return json.loads(gh(path))

def sha(b):
    return hashlib.sha256(b).hexdigest()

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
         {(".github/release-staging/gateway-2.0.17-publish.py", "added"),
          (".github/workflows/publish-verified-gateway-2.0.17.yml", "added")}, "promotion tree scope")
    need(get("git/ref/heads/" + BRANCH)["object"]["sha"] == SOURCE, "candidate head")
    need(get("git/commits/" + SOURCE)["tree"]["sha"] == TREE, "exact candidate tree")
    run = get(f"actions/runs/{RUN}")
    need((run["path"], run["event"], run["head_sha"], run["head_branch"], run["status"], run["conclusion"])
         == (".github/workflows/validate-stable-2.0.17.yml", "push", SOURCE, BRANCH, "completed", "success"),
         "exact successful CI")
    attempt = run["run_attempt"]
    jobs = get(f"actions/runs/{RUN}/attempts/{attempt}/jobs?per_page=100")
    need(jobs["total_count"] == 5 and {x["name"] for x in jobs["jobs"]} == EXPECTED
         and all(x["head_sha"] == SOURCE and x["status"] == "completed" and x["conclusion"] == "success"
                 for x in jobs["jobs"]), "all five expected jobs green")
    # The ordinary candidate Android/real HA transport workflow must also
    # have succeeded on the exact same source, not a later or other-branch run.
    ordinary_run = int("51650438906")
    ordinary = get(f"actions/runs/{ordinary_run}")
    need((ordinary["path"], ordinary["event"], ordinary["head_sha"], ordinary["head_branch"], ordinary["status"], ordinary["conclusion"])
         == (".github/workflows/android-compatibility.yml", "push", SOURCE, BRANCH, "completed", "success"),
         "exact successful ordinary transport CI")
    ordinary_jobs = get(f"actions/runs/{ordinary_run}/attempts/{ordinary['run_attempt']}/jobs?per_page=100")
    need(ordinary_jobs["total_count"] == 3 and {x["name"] for x in ordinary_jobs["jobs"]}
         == {"build", "emulator (35)", "emulator (29)"}
         and all(x["head_sha"] == SOURCE and x["status"] == "completed" and x["conclusion"] == "success"
                 for x in ordinary_jobs["jobs"]), "all three ordinary expected jobs green")
    artifacts = get(f"actions/runs/{RUN}/artifacts?name=rak-gateway-217-candidate-{SOURCE}")["artifacts"]
    need(len(artifacts) == 1, "unique package")
    a = artifacts[0]
    need(a["id"] == int("17795015844") and a["digest"] == "sha256:19704cad50018c090db3e816380b88d45ee4156b00ca35a06a3a817b7d29b908" and a["size_in_bytes"] == int("112098"), "independently verified immutable artifact")
    need(a["name"] == f"rak-gateway-217-candidate-{SOURCE}" and not a["expired"]
         and a["workflow_run"]["id"] == RUN and a["workflow_run"]["head_sha"] == SOURCE
         and a["workflow_run"]["head_branch"] == BRANCH, "package provenance")
    raw = gh(f"actions/artifacts/{a['id']}/zip")
    need(a["digest"] == "sha256:" + sha(raw) and a["size_in_bytes"] == len(raw), "archive bytes")
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        need(len(z.namelist()) == 3 and set(z.namelist()) == FILES | {"source-sha"} and z.testzip() is None,
             "archived files")
        need(z.read("source-sha").decode().strip() == SOURCE, "source marker")
        values = {n: z.read(n) for n in FILES}
    need(values["rak_ha-2.0.17.zip.sha256"].decode().split() == [sha(values["rak_ha-2.0.17.zip"]), "rak_ha-2.0.17.zip"], "sidecar")
    need(len(values["rak_ha-2.0.17.zip"]) == int("118214") and
         sha(values["rak_ha-2.0.17.zip"]) == "55be42fc737b941a18cf89d33a92e94425c46dbd9fb9bdef8437a952e8eca1b1",
         "independently verified release ZIP bytes")
    need(len(values["rak_ha-2.0.17.zip.sha256"]) == int("84") and
         sha(values["rak_ha-2.0.17.zip.sha256"]) == "6170eb62e1dbb215c25202ba4f46309b2b4d2082466cc9f645aeb913c3acc33c",
         "independently verified sidecar bytes")
    with zipfile.ZipFile(io.BytesIO(values["rak_ha-2.0.17.zip"])) as z:
        need(z.testzip() is None and len(z.namelist()) == len(set(z.namelist())), "component integrity")
        m = json.loads(z.read("custom_components/rak_ha/manifest.json"))
        need((m["domain"], m["version"]) == ("rak_ha", VERSION), "component version")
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
    # Keep the last published release and its assets immutable throughout promotion.
    previous = get("releases/latest")
    need(previous["id"] == 496443831
         and previous["tag_name"] == "v2.0.16"
         and previous["target_commitish"] == "bfd851a1ce24d7f95431eb32658a9b69bc2db67a"
         and previous["draft"] is False and previous["prerelease"] is False
         and get("commits/v2.0.16")["sha"] == "bfd851a1ce24d7f95431eb32658a9b69bc2db67a",
         "previous stable release identity")
    expected = {
        ("rak_ha-2.0.16.zip", 935957460, 117919,
         "sha256:fe659b39e92ad0b2129bf669d76658982d4fb0cc3d158578c390afd965ff65aa", "uploaded"),
        ("rak_ha-2.0.16.zip.sha256", 935957359, 84,
         "sha256:d985821bd1fcf16ef5e6284ad385b48ca15103199ffb6d4e959a0aefcb0fd604", "uploaded"),
    }
    need(len(previous["assets"]) == 2 and
         {(a["name"], a["id"], a["size"], a["digest"], a["state"]) for a in previous["assets"]} == expected,
         "previous stable assets unchanged")


def main():
    values = verified_package()
    verify_previous_latest()
    result = subprocess.run(["git", "ls-remote", "--exit-code", f"https://github.com/{REPO}.git", f"refs/tags/{TAG}"],
                            capture_output=True, timeout=30)
    need(result.returncode == 2 and not result.stdout, "new tag already exists or could not verify absence")
    matches = gh("releases?per_page=100", opt=("--paginate", "--jq", f'.[] | select(.tag_name=="{TAG}") | .id')).strip()
    need(not matches, "matching draft/release already exists; inspect instead of overwriting")
    # Verify the compatible Car release already published from the tested exact commit.
    peer = json.loads(subprocess.check_output(["gh","api","repos/kirik2606/RAK-Car-Integration/releases/tags/v2.0.20"]))
    peer_commit = json.loads(subprocess.check_output(["gh","api","repos/kirik2606/RAK-Car-Integration/commits/v2.0.20"]))
    need(peer["draft"] is False and peer["prerelease"] is False and peer_commit["sha"] == "935c026f02adcdb6130a08f4bc0e335cd7bd29a7", "exact published Car")
    notes = subprocess.check_output(["git","show","HEAD:docs/RELEASE_2.0.17.md"],text=True)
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
    peer = json.loads(subprocess.check_output(["gh","api","repos/kirik2606/RAK-Car-Integration/releases/tags/v2.0.20"]))
    peer_commit = json.loads(subprocess.check_output(["gh","api","repos/kirik2606/RAK-Car-Integration/commits/v2.0.20"]))
    need(peer["draft"] is False and peer["prerelease"] is False and peer_commit["sha"] == "935c026f02adcdb6130a08f4bc0e335cd7bd29a7", "exact published Car before promotion")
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
