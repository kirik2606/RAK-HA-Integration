import hashlib,json,os,subprocess,tarfile,tempfile,re
from pathlib import Path
C=json.loads(Path(".github/three-stable-snapshot.json").read_text())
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
def download(asset,path):
    with open(path,"wb") as fd:
        subprocess.run(["gh","api","-H","Accept: application/octet-stream",P+"releases/assets/"+str(asset["id"])],stdout=fd,check=True)
    assert path.stat().st_size==asset["size"] and digest(path)==asset["digest"]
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
def verify(d,targets,path):
    tar=next(a for a in d["assets"] if a["name"].endswith(".tar"))
    download(tar,path)
    sums=next(a for a in d["assets"] if a["name"]==tar["name"]+".sha256"); sp=path.with_suffix(".sha256");download(sums,sp)
    assert sp.read_text().split()==[tar["digest"][7:],tar["name"]]
    with tarfile.open(path,"r:") as tf:
        def load(p):return json.load(tf.extractfile(p))
        m=load("manifest.json");assert m["repository"]==repo and tf.getmember("RESTORE.txt").size>20
        rows={a["id"]:a for a in m["assets"]}
        for rid,t,pre,ref,assets in targets:
            assert rid in m["release_ids"] and m["tags"][t]["object"]["sha"]==ref
            arch=load(t+"/release.json");assert metadata(arch)==metadata(current[rid]) and signature(arch)==sorted(assets),t
            for aid,n,size,ds in assets:
                a=rows[aid]; assert [a["tag"],a["name"],a["size"],"sha256:"+a["sha256"]]==[t,n,size,ds]
                member=tf.getmember(t+"/assets/"+n);assert member.isfile() and member.size==size and "sha256:"+hashlib.file_digest(tf.extractfile(member),"sha256").hexdigest()==ds
    print("READ_BACK_AND_VERIFIED", d["id"], [(x[1],len(x[4])) for x in targets], flush=True)
current=initial(); old=[x for x in C["targets"] if repo!="kirik2606/RAK-HA" or x[1]!="v5.4.15"]
rest=[x for x in C["targets"] if x not in old]
with tempfile.TemporaryDirectory() as dt:
    td=Path(dt)
    verify(original_archive(),old,td/"old.tar")
    assert not rest
assert set(initial())==set(current)
print("COMPLETE_PREFLIGHT",repo,len(C["targets"]),sum(len(x[4]) for x in C["targets"]),flush=True)
