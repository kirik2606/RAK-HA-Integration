import hashlib,json,os,subprocess,urllib.request
from pathlib import Path
C=json.loads(Path(".github/recovery-drafts-final-snapshot.json").read_text())
repo=C["repo"]; assert os.environ["GITHUB_REPOSITORY"]==repo and os.environ["GITHUB_EVENT_NAME"]=="push"
assert os.environ["GITHUB_REF"]=="refs/heads/maintenance/three-stable-backup-20261222"
def gh(args):return subprocess.check_output(["gh",*args])
def api(scope,path):return json.loads(gh(["api","-H","Cache-Control: no-cache","repos/"+scope+"/"+path]))
def list_releases():
    return {r["id"]:r for page in json.loads(gh(["api","--paginate","--slurp","repos/"+repo+"/releases?per_page=100"])) for r in page}
def sig(r):return sorted([a["id"],a["name"],a["size"],a["digest"]] for a in r["assets"])
def tags(r):return api(repo,"git/ref/tags/"+r[1])["object"]["sha"]
def public_api(scope,path):
    req=urllib.request.Request("https://api.github.com/repos/"+scope+"/"+path,headers={"User-Agent":"RAK-public-draft-cleanup-check","Cache-Control":"no-cache"})
    with urllib.request.urlopen(req,timeout=25) as f:return json.load(f)
def stable():
    for scope,run,sha,expected in C["all"]:
        v=public_api(scope,"actions/runs/"+str(run));assert v["status"]=="completed" and v["conclusion"]=="success" and v["head_sha"]==sha and v["name"]=="Remove exactly authorized archived release cards"
        ls={r["id"]:r for r in public_api(scope,"releases?per_page=100") if not r["draft"]}
        assert set(ls)=={r[0] for r in expected} and len(ls)==3
        assert public_api(scope,"releases/latest")["id"]==expected[0][0]
        for rid,t,pre,sha,assets in expected:
            assert not ls[rid]["prerelease"] and ls[rid]["tag_name"]==t and sig(ls[rid])==sorted(assets)
            assert public_api(scope,"git/ref/tags/"+t)["object"]["sha"]==sha
def match(d,case):
    assert d["id"]==case["id"] and d["tag_name"]==case["tag"] and d["draft"] and not d["prerelease"] and not d.get("immutable",False)
    assert sig(d)==sorted([a[3],a[0],a[2],a[1]] for a in case["a"]) and len(d["assets"])==2 and all(a["state"]=="uploaded" for a in d["assets"])
    assert sorted(a["name"].split(".tar")[-1] for a in d["assets"])==["",".sha256"]
allowed={"kirik2606/RAK-HA":{490866253,492761856},"kirik2606/RAK-Car-Integration":{490865787},"kirik2606/RAK-HA-Integration":{490865553}}[repo]
assert {d["id"] for d in C["recovery"]}==allowed
stable(); before=list_releases()
for case in C["recovery"]:match(before[case["id"]],case)
for r in C["rows"]: assert tags(r)==r[3]
for case in C["recovery"]:
    rid=case["id"]; assert rid in allowed and rid not in {r[0] for r in C["rows"]}
    match(api(repo,"releases/"+str(rid)),case)
    # The only mutable endpoint: DELETE the exact authorized private recovery draft ID.
    gh(["api","-X","DELETE","repos/"+repo+"/releases/"+str(rid)])
    print("REMOVED_RECOVERY_ONLY",rid,case["tag"],flush=True)
after=list_releases();assert set(after)==set(before)-allowed
for rid,obj in after.items():
    for k in ("id","tag_name","body","name","draft","prerelease"): assert obj[k]==before[rid][k]
    assert sig(obj)==sig(before[rid])
for r in C["rows"]:assert tags(r)==r[3]
stable(); print("VALIDATED_AFTER_RECOVERY_REMOVAL",repo,"drafts",[(r["id"],r["tag_name"]) for r in after.values() if r["draft"]],"public",len([r for r in after.values() if not r["draft"]]),flush=True)
