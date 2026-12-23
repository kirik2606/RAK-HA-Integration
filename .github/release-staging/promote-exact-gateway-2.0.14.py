"""Promote just the authorized, immutable private draft. No rebuild or asset writes."""
import hashlib
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

REPO="kirik2606/RAK-HA-Integration"
SOURCE="979adcd4bd32a0731dcc4b51bf61a19993c11366"
TREE="806ee128a183ea8196f29caf37cd89db1adc3917"
CANDIDATE="release/gateway-field-consistency-2.0.14"
PROMOTION="promotion/gateway-2.0.14-exact-existing-draft"
DRAFT_BRANCH="drafting/gateway-2.0.14-verified-package"
DRAFT_SHA="1758c9fbde9e37388241d81be38b47482ff148b9"
RID=495012208
TAG="v2.0.14"
FILES={
 "rak_ha-2.0.14.zip":(929604820,114544,"1afea9ae85ab9d5c6e9ff32fd628da5011b0e319f57ef858358aba896bdf9119"),
 "rak_ha-2.0.14.zip.sha256":(929604968,84,"c7bb70abb6866e62a0fe6f2b4c6bdf989240c2b780f7c5390a5e073a275f7f94")}
CI=((51399841446,465810407,SOURCE,CANDIDATE,".github/workflows/validate-stable-2.0.14.yml", {
     "validated-package":(158816008290,"success"), "Exact Car 2.0.14 with Gateway 2.0.14":(158816008966,"success"),
     "marketplace-validation":(158816009021,"success"), "Exact Car 2.0.9 with Gateway 2.0.14":(158816009091,"success"),
     "Exact Car 2.0.13 with Gateway 2.0.14":(158816009220,"success")}),
    (51399841588,446913189,SOURCE,CANDIDATE,".github/workflows/android-compatibility.yml", {
     "build":(158816051486,"success"), "emulator (29)":(158816524075,"success"), "emulator (35)":(158816524096,"success")}),
    (51399841421,446771087,SOURCE,CANDIDATE,".github/workflows/foundation.yml", {"foundation":(158816007404,"success")}),
    (51399841431,447056752,SOURCE,CANDIDATE,".github/workflows/validate.yml", {
     "hassfest":(158816011980,"success"),"hacs":(158816010800,"skipped")}), # old general job intentionally skipped; dedicated marketplace HACS passed
    (51401830457,465821283,DRAFT_SHA,DRAFT_BRANCH,".github/workflows/draft-exact-gateway-v2014.yml", {
     "verify":(158822894801,"success"),"private-draft":(158824304536,"success")}))
def need(ok,label):
 if not ok: raise RuntimeError(label)
def gh(path, *, opt=(), data=None):
 return subprocess.check_output(["gh","api",*opt,f"repos/{REPO}/{path}"],input=data)
def get(path):return json.loads(gh(path))
def sha(b):return hashlib.sha256(b).hexdigest()
def public(path,status,repo=REPO):
 url="https://api.github.com/repos/"+repo+"/"+path+"?check="+os.environ["GITHUB_RUN_ID"]+"-"+str(time.time_ns())
 try:
  with urllib.request.urlopen(urllib.request.Request(url,headers={"Cache-Control":"no-cache","Accept":"application/vnd.github+json"}),timeout=30) as reply:
   code,data=reply.status,json.load(reply)
 except urllib.error.HTTPError as error:
  code,data=error.code,json.loads(error.read())
 need(code==status,"public API "+repo+"/"+path+" HTTP "+str(code))
 if status==404:need(data.get("message")=="Not Found","unexpected 404")
 return data

def car_public():
 repo="kirik2606/RAK-Car-Integration"; source="134a837cae35c762d6879c0a59e394295e2e1a0a"
 car=public("releases/latest",200,repo)
 need((car["id"],car["tag_name"],car["target_commitish"],car["draft"],car["prerelease"])==(495005040,TAG,source,False,False) and bool(car["published_at"]),"Car 2.0.14 not publicly Latest")
 need({(a["id"],a["name"],a["size"],a["digest"]) for a in car["assets"]}=={
 (929576911,"rak_car.zip",147018,"sha256:409ac2433a0cbef561816701c7f12e2bafb3b104e7c56f888e3201844d034a94"),
 (929577028,"rak_car.zip.sha256",78,"sha256:ac799ab04fee24495f2a7dc5bd7be938c00608c36e5e0b467fe0d1c4bbb46f03")},"Car asset changed")
 need(public("git/ref/tags/"+TAG,200,repo)["object"]=={"sha":source,"type":"commit","url":"https://api.github.com/repos/"+repo+"/git/commits/"+source},"Car tag wrong")

def metadata(release,want_draft):
 need(release["id"]==RID and release["tag_name"]==TAG and release["target_commitish"]==SOURCE
     and release["draft"] is want_draft and release["prerelease"] is False
     and bool(release["published_at"]) is not want_draft,"unexpected release identity or publication state")
 assets=release["assets"]
 need(len(assets)==len(FILES) and {a["name"] for a in assets}==set(FILES),"unexpected asset set")
 for a in assets:
  aid,size,digest=FILES[a["name"]]
  need(a["state"]=="uploaded" and (a["id"],a["size"],a["digest"])==(aid,size,"sha256:"+digest),"unexpected asset metadata "+a["name"])
 return assets
def verify_bytes(b,n):
 _,size,digest=FILES[n];need(len(b)==size and sha(b)==digest,"unexpected asset bytes "+n)
 if n.endswith(".sha256"):need(b.decode().split()==[FILES["rak_ha-2.0.14.zip"][2],"rak_ha-2.0.14.zip"],"sidecar")
def preflight():
 e=os.environ;head=e["GITHUB_SHA"]
 need(e["GITHUB_REPOSITORY"]==REPO and e["GITHUB_REF"]=="refs/heads/"+PROMOTION and e["GITHUB_EVENT_NAME"]=="push"
      and e["GITHUB_ACTOR"]==e["GITHUB_TRIGGERING_ACTOR"]=="kirik2606" and e["GITHUB_RUN_ATTEMPT"]=="1","run context")
 for branch,commit in ((PROMOTION,head),(CANDIDATE,SOURCE),(DRAFT_BRANCH,DRAFT_SHA)):
  need(get("git/ref/heads/"+branch)["object"]["sha"]==commit,"moved branch "+branch)
 c=get("commits/"+head)
 need([p["sha"] for p in c["parents"]]==[SOURCE] and {(f["filename"],f["status"]) for f in c["files"]}
      =={(".github/workflows/promote-exact-gateway-2.0.14.yml","added"),(".github/release-staging/promote-exact-gateway-2.0.14.py","added")},"unexpected promotion commit")
 need(get("git/commits/"+SOURCE)["tree"]["sha"]==TREE,"unexpected candidate tree")
 for run,workflow,commit,branch,path,jobs in CI:
  r=get("actions/runs/"+str(run))
  need((r["workflow_id"],r["path"],r["run_attempt"],r["head_sha"],r["head_branch"],r["status"],r["conclusion"],r["event"])
      ==(workflow,path,1,commit,branch,"completed","success","push"),"CI run "+str(run))
  j=get(f"actions/runs/{run}/attempts/1/jobs?per_page=100")
  need(j["total_count"]==len(jobs) and {row["name"]:(row["id"],row["conclusion"]) for row in j["jobs"]}==jobs
      and all(row["status"]=="completed" and row["head_sha"]==commit for row in j["jobs"]),"CI jobs "+str(run))
 car_public()
 public("git/ref/tags/"+TAG,404);public("releases/tags/"+TAG,404)
 old=public("releases/latest",200)
 need((old["id"],old["tag_name"],old["draft"],old["prerelease"])==(492389409,"v2.0.13",False,False)
      and {a["id"] for a in old["assets"]}=={920122529,920122606},"unexpected previous latest")
 print("PUBLIC_AND_CI_GATE_VERIFIED",SOURCE,flush=True)

def verify_private():
 r=get("releases/"+str(RID))
 for a in metadata(r,True):
  verify_bytes(gh("releases/assets/"+str(a["id"]),opt=("-H","Accept: application/octet-stream")),a["name"])
 print("EXACT_PRIVATE_DRAFT_VERIFIED",RID,flush=True)
def verify_public():
 ref=public("git/ref/tags/"+TAG,200)["object"]
 need(ref["sha"]==SOURCE and ref["type"]=="commit","public tag points to another commit")
 r=public("releases/latest",200); assets=metadata(r,False)
 by_tag=metadata(public("releases/tags/"+TAG,200),False)
 need({a["id"] for a in by_tag}=={a["id"] for a in assets},"public stable identity changed")
 for a in assets:
  url="https://github.com/"+REPO+"/releases/download/"+TAG+"/"+a["name"]
  need(a["browser_download_url"]==url,"public asset URL")
 print("EXACT_STABLE_PUBLIC",RID,TAG,SOURCE,[(a["id"],a["name"],a["digest"]) for a in assets],flush=True)
def run(mode):
 need(mode in ("verify","publish"),"unexpected mode")
 preflight()
 if mode=="verify":return
 verify_private()
 # Only publication can create this public tag. No tag/rematerialize/update assets calls.
 response=json.loads(gh("releases/"+str(RID),opt=("--method","PATCH","--input","-"),
      data=json.dumps({"draft":False,"prerelease":False,"make_latest":"true"}).encode()))
 metadata(response,False);print("PROMOTED_EXISTING_RELEASE",RID,flush=True)
 for attempt in range(12):
  try:verify_public();return
  except (RuntimeError,urllib.error.URLError,TimeoutError) as err:
   if attempt==11:raise
   time.sleep(4)
if __name__=="__main__":run(sys.argv[1])
