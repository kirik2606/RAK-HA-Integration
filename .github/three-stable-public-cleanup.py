import hashlib,json,os,subprocess,tarfile,tempfile,re,urllib.request
from pathlib import Path
C=json.loads(Path(".github/three-stable-public-snapshot.json").read_text())
repo=C["repo"]; assert os.environ["GITHUB_REPOSITORY"]==repo and repo in {"kirik2606/RAK-HA","kirik2606/RAK-Car-Integration","kirik2606/RAK-HA-Integration"}
assert os.environ["GITHUB_REF"]=="refs/heads/maintenance/three-stable-backup-20261222" and os.environ["GITHUB_EVENT_NAME"]=="push"
P="repos/"+repo+"/"; ADD="recovery-5.4.15-private-20261222"
def gh(args,**kw): return subprocess.check_output(["gh",*args],**kw)
def api(path): return json.loads(gh(["api","-H","Cache-Control: no-cache",P+path]))
def digest(f):
    with open(f,"rb") as h:return "sha256:"+hashlib.file_digest(h,"sha256").hexdigest()
def signature(r): return sorted([a["id"],a["name"],a["size"],a["digest"]] for a in r["assets"])
def tagref(t):return api("git/ref/tags/"+t)["object"]["sha"]
def metadata(r):return {k:r.get(k) for k in ("id","tag_name","name","body","prerelease","draft","created_at","published_at")}
def public():
    pages=json.loads(gh(["api","--paginate","--slurp",P+"releases?per_page=100"]))
    return {r["id"]:r for page in pages for r in page if not r["draft"]}
def initial():
    rows=C["current"]+C["targets"]; ls=public()
    assert set(ls)=={x[0] for x in rows}
    assert api("releases/latest")["id"]==rows[0][0]
    for id,t,pre,sha,assets in rows:
        r=ls[id];assert r["tag_name"]==t and r["prerelease"]==pre and not r.get("immutable",False) and signature(r)==sorted(assets) and tagref(t)==sha, t
    return ls
def original_archive():
    val=C["archive"];d=api("releases/"+str(val["id"]))
    assert d["draft"] and d["tag_name"]==val["tag"] and signature(d)==sorted([a[3],a[0],a[2],a[1]] for a in val["a"])
    return d
def confirm_backup(val):
    d=api("releases/"+str(val["id"]))
    assert d["draft"] and d["tag_name"]==val["tag"] and signature(d)==sorted([a[3],a[0],a[2],a[1]] for a in val["a"])
    return d
def public_gate(repository,route):
    req=urllib.request.Request("https://api.github.com/repos/kirik2606/"+repository+"/"+route,headers={"Accept":"application/vnd.github+json","User-Agent":"RAK-public-catalog-check","Cache-Control":"no-cache"})
    with urllib.request.urlopen(req,timeout=25) as f:return json.load(f)
def global_gates():
    for item in C["preflight"]:
        name,num,sha=item
        v=public_gate(name,"actions/runs/"+str(num))
        assert v["head_sha"]==sha and v["name"]=="Verify three-stable retention backups" and v["status"]=="completed" and v["conclusion"]=="success"
    for name,num,sha,main_commit in C["doc_changes"]:
        pr=public_gate(name,"pulls/"+str(num))
        assert pr["merged"] and pr["head"]["sha"]==sha and pr["merge_commit_sha"]==main_commit
        assert public_gate(name,"branches/main")["commit"]["sha"]==main_commit
    for name,run,sha in C["doc_checks"]:
        v=public_gate(name,"actions/runs/"+str(run));assert v["event"]=="pull_request" and v["head_sha"]==sha and v["status"]=="completed" and v["conclusion"]=="success"
    assert api("releases/latest")["id"]==C["current"][0][0]
current=initial()
assert len(C["current"])==3 and all(not row[2] for row in C["current"])
allowed={"kirik2606/RAK-HA":{491051981,490827807,490382038,490230084,487687131,487423750,486828863,483039997,480657796,479780877,478295423,476762458,476569884,471943633},"kirik2606/RAK-Car-Integration":{490824364,490224805,487984326,487554167,487023136,479734327,478345106,477794993},"kirik2606/RAK-HA-Integration":{490226094,487521575,486971569,478276976,476572400,476434543}}[repo]
assert {row[0] for row in C["targets"]}==allowed and not allowed.intersection(row[0] for row in C["current"])
global_gates()
old=[x for x in C["targets"] if repo!="kirik2606/RAK-HA" or x[1]!="v5.4.15"]
rest=[x for x in C["targets"] if x not in old]
# Preflight full archive readback is pinned above. Recheck exact draft digests, not another archive copy.
original_archive()
if rest:
    assert len(rest)==1
    confirm_backup(C["additional"])
for i,r in current.items(): assert hashlib.sha256(json.dumps(metadata(r),ensure_ascii=False,sort_keys=True,separators=(",",":")).encode()).hexdigest()==C["metadata"][str(i)]
global_gates()
assert set(initial())==set(current)
print("VERIFIED_BEFORE_DELETE", len(allowed),sum(len(x[4]) for x in C["targets"]),flush=True)
for rid,t,pre,sha,assets in C["targets"]:
    assert rid in allowed and tagref(t)==sha and api("releases/latest")["id"]==C["current"][0][0]
    original_archive()
    if rest:confirm_backup(C["additional"])
    v=api("releases/"+str(rid));assert not v.get("immutable",False) and not v["draft"] and metadata(v)==metadata(current[rid]) and signature(v)==sorted(assets)
    # The sole mutation is DELETE /releases/<numeric ID> using the pre-approved fixed allowlist.
    gh(["api","-X","DELETE",P+"releases/"+str(rid)])
    assert tagref(t)==sha
    print("REMOVED_RELEASE_PRESERVED_TAG",rid,t,flush=True)
after=public()
assert set(after)==set(current)-allowed and len(after)==3
for rid in after:
    assert metadata(after[rid])==metadata(current[rid]) and signature(after[rid])==signature(current[rid])
for rid,t,pre,sha,assets in C["current"]+C["targets"]:assert tagref(t)==sha
global_gates();original_archive()
if rest:confirm_backup(C["additional"])
print("VERIFIED_RETAINED",[(r["tag_name"],rid) for rid,r in after.items()],flush=True)
