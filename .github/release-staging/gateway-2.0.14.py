"""One fixed private draft; no tag, latest update, artifact rebuild or promotion."""
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import urllib.error
import urllib.request
import zipfile

REPO = "kirik2606/RAK-HA-Integration"
SOURCE = "979adcd4bd32a0731dcc4b51bf61a19993c11366"
TREE = "806ee128a183ea8196f29caf37cd89db1adc3917"
BRANCH = "release/gateway-field-consistency-2.0.14"
DRAFT_BRANCH = "drafting/gateway-2.0.14-verified-package"
RUN, ARTIFACT = 51399841446, 17690449278
ARCHIVE = "f320da1e297cce3d02c1f8fd732b8e7ce65eb3874fa0712cdf8c4a9d09503129"
# Exact workflow/attempt/job identities and conclusions. The old general
# validation workflow intentionally skips HACS on this branch; dedicated
# stable-candidate marketplace-validation runs hassfest and HACS successfully.
RUNS = {
    51399841446: (465810407, ".github/workflows/validate-stable-2.0.14.yml", {
        "validated-package": (158816008290, "success"),
        "Exact Car 2.0.14 with Gateway 2.0.14": (158816008966, "success"),
        "marketplace-validation": (158816009021, "success"),
        "Exact Car 2.0.9 with Gateway 2.0.14": (158816009091, "success"),
        "Exact Car 2.0.13 with Gateway 2.0.14": (158816009220, "success"),
    }),
    51399841588: (446913189, ".github/workflows/android-compatibility.yml", {
        "build": (158816051486, "success"), "emulator (29)": (158816524075, "success"),
        "emulator (35)": (158816524096, "success"),
    }),
    51399841421: (446771087, ".github/workflows/foundation.yml", {
        "foundation": (158816007404, "success"),
    }),
    51399841431: (447056752, ".github/workflows/validate.yml", {
        "hassfest": (158816011980, "success"), "hacs": (158816010800, "skipped"),
    }),
}
EXACT = {"rak_ha-2.0.14.zip": (114544, "1afea9ae85ab9d5c6e9ff32fd628da5011b0e319f57ef858358aba896bdf9119"),
         "rak_ha-2.0.14.zip.sha256": (84, "c7bb70abb6866e62a0fe6f2b4c6bdf989240c2b780f7c5390a5e073a275f7f94")}
TAG = "v2.0.14"
NOTES_DIGEST = "68b595fd91385032c60e67a39b7925bfef514f5f5ccd9d8d19ed11f4cbfca2c9"
def require(ok, label):
    if not ok:
        raise SystemExit("REFUSED: "+label)
def gh(path, *, opt=(), data=None):
    cmd=["gh","api",*opt,f"repos/{REPO}/{path}"]
    return subprocess.check_output(cmd,input=data)
def get(path):
    return json.loads(gh(path))
def digest(b):
    return hashlib.sha256(b).hexdigest()
def public(path, status):
    url="https://api.github.com/repos/"+REPO+"/"+path+"?check="+os.environ["GITHUB_RUN_ID"]
    try:
        with urllib.request.urlopen(urllib.request.Request(url,headers={"Cache-Control":"no-cache"}),timeout=30) as reply:
            code, data = reply.status, json.load(reply)
    except urllib.error.HTTPError as error:
        code, data = error.code, json.loads(error.read())
    require(code==status,"public read "+path)
    if status==404: require(data.get("message")=="Not Found","unexpected 404")
    return data
def visibility():
    for path in ["git/ref/tags/"+TAG,"releases/tags/"+TAG]: public(path,404)
    old=public("releases/latest",200)
    require((old["id"],old["tag_name"],old["draft"],old["prerelease"])==(492389409,"v2.0.13",False,False)
            and {x["id"] for x in old["assets"]}=={920122529,920122606},"expected previous public Latest")
def provenance():
    e=os.environ; sha=e["GITHUB_SHA"]
    require(e["GITHUB_REPOSITORY"]==REPO and e["GITHUB_EVENT_NAME"]=="push" and e["GITHUB_REF"]=="refs/heads/"+DRAFT_BRANCH
            and e["GITHUB_ACTOR"]==e["GITHUB_TRIGGERING_ACTOR"]=="kirik2606" and e["GITHUB_RUN_ATTEMPT"]=="1","run context")
    require(get("git/ref/heads/"+DRAFT_BRANCH)["object"]["sha"]==sha and get("git/ref/heads/"+BRANCH)["object"]["sha"]==SOURCE,"heads changed")
    tip=get("git/commits/"+sha); require([p["sha"] for p in tip["parents"]]==[SOURCE],"unexpected draft parent")
    require(get("git/commits/"+SOURCE)["tree"]["sha"]==TREE,"tested source tree")
    for run_id,(workflow_id,path,expected) in RUNS.items():
        run=get("actions/runs/"+str(run_id))
        require((run["workflow_id"],run["path"],run["run_attempt"],run["status"],run["conclusion"],run["event"],run["head_sha"],run["head_branch"])
                ==(workflow_id,path,1,"completed","success","push",SOURCE,BRANCH),"validated run "+str(run_id))
        jobs=get(f"actions/runs/{run_id}/attempts/1/jobs?per_page=100")
        require(jobs["total_count"]==len(expected) and {j["name"]:(j["id"],j["conclusion"]) for j in jobs["jobs"]}==expected
                and all(j["status"]=="completed" and j["head_sha"]==SOURCE for j in jobs["jobs"]),"exact job results "+str(run_id))
    a=get("actions/artifacts/"+str(ARTIFACT))
    require(a["id"]==ARTIFACT and not a["expired"] and a["name"]=="rak-gateway-214-candidate-979adcd4bd32a0731dcc4b51bf61a19993c11366"
            and a["digest"]=="sha256:"+ARCHIVE and a["size_in_bytes"]==108406
            and a["workflow_run"]["id"]==RUN and a["workflow_run"]["head_sha"]==SOURCE and a["workflow_run"]["head_branch"]==BRANCH,"artifact metadata")
    raw=gh(f"actions/artifacts/{ARTIFACT}/zip"); require(digest(raw)==ARCHIVE,"immutable workflow artifact")
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        require(len(z.namelist())==3 and set(z.namelist())==set(EXACT)|{"source-sha"} and z.testzip() is None,"outer package")
        require(z.read("source-sha").decode().strip()==SOURCE,"source marker")
        values={n:z.read(n) for n in EXACT}
    for n,b in values.items(): require((len(b),digest(b))==EXACT[n],n)
    require(values["rak_ha-2.0.14.zip.sha256"].decode().split()==[EXACT["rak_ha-2.0.14.zip"][1],"rak_ha-2.0.14.zip"],"sidecar")
    with zipfile.ZipFile(io.BytesIO(values["rak_ha-2.0.14.zip"])) as z:
        require(len(z.namelist())==46 and all(n.startswith("custom_components/rak_ha/") for n in z.namelist()) and z.testzip() is None,"component contents")
        m=json.loads(z.read("custom_components/rak_ha/manifest.json")); require((m["domain"],m["version"])==("rak_ha","2.0.14"),"component version")
    return values
def still_draft(r):
    require(r["draft"] is True and not r["prerelease"] and r["published_at"] is None
            and r["tag_name"]==TAG and r["target_commitish"]==SOURCE and type(r["id"]) is int,"not exact unpublished draft")
def run(mode):
    require(mode in ("verify","draft"),"unsupported mode")
    values=provenance(); visibility()
    matches=gh("releases?per_page=100",opt=("--paginate","--jq",'.[] | select(.tag_name=="v2.0.14") | .id')).strip()
    require(not matches,"there is already a matching release or draft; not overwriting")
    if mode=="verify":
        print("Verified official ZIP/sidecar, provenance, all four successful workflows and exact jobs, old Latest and absence of public tag; no writes.");return
    notes=Path(".github/release-staging/gateway-2.0.14-notes.md").read_text()
    require(digest(notes.encode())==NOTES_DIGEST,"exact release notes")
    body={"tag_name":TAG,"target_commitish":SOURCE,"name":"RAK HA Integration 2.0.14","body":notes,"draft":True,"prerelease":False,"make_latest":"false"}
    r=json.loads(gh("releases",opt=("--method","POST","--input","-"),data=json.dumps(body).encode()))
    still_draft(r); rid=r["id"]; require(not r["assets"],"unexpected prepopulated assets")
    print("DRAFT_CREATED_ONLY",rid,flush=True)
    visibility()  # Stop before asset upload if the draft unexpectedly made a tag public.
    for n,b in values.items():
        still_draft(get(f"releases/{rid}"))
        req=urllib.request.Request(f"https://uploads.github.com/repos/{REPO}/releases/{rid}/assets?name={n}",data=b,method="POST",
                        headers={"Authorization":"Bearer "+os.environ["GH_TOKEN"],"Content-Type":"application/zip" if n.endswith(".zip") else "text/plain"})
        with urllib.request.urlopen(req,timeout=60) as res: a=json.load(res)
        require(a["name"]==n and a["state"]=="uploaded" and a["digest"]=="sha256:"+EXACT[n][1] and a["size"]==len(b),"asset integrity")
    r=get(f"releases/{rid}"); still_draft(r)
    require(len(r["assets"])==len(EXACT) and {x["name"] for x in r["assets"]}==set(EXACT),"asset set")
    for a in r["assets"]:
        n=a["name"]; downloaded=gh(f'releases/assets/{a["id"]}',opt=("-H","Accept: application/octet-stream"))
        require(downloaded==values[n] and a["digest"]=="sha256:"+EXACT[n][1],"private asset readback")
    visibility()
    print("DRAFT_READY",rid,[(a["id"],a["name"],a["digest"],a["size"]) for a in r["assets"]],flush=True)

if __name__=="__main__": run(sys.argv[1])
