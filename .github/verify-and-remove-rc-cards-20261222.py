"""Delete only the explicitly selected historical prerelease cards; never delete a Git ref."""
import hashlib, json, os, re, subprocess, tarfile, tempfile
from pathlib import Path
C = json.loads(Path(".github/release-card-review-20261222.json").read_text())
repo = os.environ["GITHUB_REPOSITORY"]
assert repo == C["repository"] and repo in {"kirik2606/RAK-HA", "kirik2606/RAK-HA-Integration"}
assert os.environ["GITHUB_REF"] == "refs/heads/maintenance/archived-rc-cards-20261222"
assert os.environ["GITHUB_EVENT_NAME"] == "push"
prefix = "repos/" + repo + "/"
def api(path, *opts):
    return json.loads(subprocess.check_output(["gh","api","-H","Cache-Control: no-cache",*opts,prefix+path]))
def sig(v):
    return sorted([[a["id"],a["size"],a["digest"]] for a in v["assets"]])
def catalog():
    pages=api("releases?per_page=100","--paginate","--slurp")
    return {r["id"]:r for page in pages for r in page if not r["draft"]}
def ref(tag):
    return api("git/ref/tags/"+tag)["object"]["sha"]
def latest():
    o=api("releases/latest"); assert o["id"]==C["latest_id"] and o["tag_name"]==C["latest_tag"] and not o["prerelease"] and not o["draft"]
    assert ref(C["latest_tag"])==C["latest_sha"]
def archive():
    a=api("releases/"+str(C["backup_id"]));assert a["draft"] and a["tag_name"]=="release-archive-2026-12-21" and sig(a)==C["backup_assets"];return a
def match(o,x):
    assert [o["id"],o["tag_name"],o["prerelease"],o.get("immutable",False),sig(o)]==x, x[1]
def compare_meta(now,then):
    for k in ("id","tag_name","name","body","prerelease","draft","created_at","published_at"):
        assert now.get(k)==then.get(k), (now["tag_name"],k)
    assert sig(now)==sig(then)
expected={x[0]:x for x in C["snapshot"]}
targets={int(i):t for i,t in C["targets"]}
limit={"kirik2606/RAK-HA":{"v5.4.2-rc."+str(i) for i in [1,2,3,4,5,6,7,8,9,10,11,13,19]},"kirik2606/RAK-HA-Integration":{"v2.0.4rc5","v2.0.4rc6"}}[repo]
assert len(targets)==len(limit) and set(targets.values())==limit and C["latest_id"] not in targets
assert len(expected)==(30 if repo.endswith("/RAK-HA") else 11)
before=catalog(); assert set(before)==set(expected)
for i,r in before.items():match(r,expected[i])
for i,t in targets.items():assert before[i]["tag_name"]==t and before[i]["prerelease"] and not before[i].get("immutable",False)
tags={i:ref(r["tag_name"]) for i,r in before.items()}
a=archive();latest()
# Match both the ordinary downloadable backup bytes and the original metadata/bytes for every single approved candidate before ANY delete.
asset=next(v for v in a["assets"] if v["name"].endswith(".tar"))
with tempfile.TemporaryDirectory() as td:
    dest=Path(td)/"recovery.tar"
    with dest.open("wb") as fd:
        subprocess.run(["gh","api","-H","Accept: application/octet-stream",prefix+"releases/assets/"+str(asset["id"])],stdout=fd,check=True)
    with dest.open("rb") as fd:
        assert dest.stat().st_size==asset["size"] and "sha256:"+hashlib.file_digest(fd,"sha256").hexdigest()==asset["digest"]
    with tarfile.open(dest,mode="r:") as tf:
        def load(name): return json.loads(tf.extractfile(name).read())
        manifest=load("manifest.json");assert manifest["repository"]==repo and tf.getmember("RESTORE.txt").size>20
        me={x["id"]:x for x in manifest["assets"]}
        for i,t in targets.items():
            assert i in manifest["release_ids"] and tags[i]==manifest["tags"][t]["object"]["sha"]
            snap=load(t+"/release.json");compare_meta(before[i],snap)
            for x in snap["assets"]:
                row=me[x["id"]];assert row["tag"]==t and row["name"]==x["name"] and row["size"]==x["size"] and "sha256:"+row["sha256"]==x["digest"]
                ent=tf.getmember(t+"/assets/"+x["name"]); assert ent.isfile() and ent.size==x["size"]
                assert hashlib.file_digest(tf.extractfile(ent),"sha256").hexdigest()==row["sha256"]
print("VERIFIED_ARCHIVE_AND_CANDIDATES",len(targets),sum(len(before[i]["assets"]) for i in targets),flush=True)
for i,t in targets.items():
    latest();archive();o=api("releases/"+str(i));match(o,expected[i]);compare_meta(o,before[i]);assert o["prerelease"] and ref(t)==tags[i]
    # Explicit release API only. No git ref, branch, tag or retained release is mutated.
    subprocess.run(["gh","api","-X","DELETE",prefix+"releases/"+str(i)],check=True,stdout=subprocess.DEVNULL)
    assert ref(t)==tags[i];print("REMOVED_CARD_PRESERVED_TAG",t,i,flush=True)
after=catalog();assert set(after)==set(expected)-set(targets)
for i,r in after.items():match(r,expected[i]);compare_meta(r,before[i])
for i,r in before.items():assert ref(r["tag_name"])==tags[i]
latest();archive();print("VERIFIED_ALL",len(targets),len(after),len(tags),flush=True)
