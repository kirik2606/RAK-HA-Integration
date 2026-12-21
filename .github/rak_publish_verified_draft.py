"""Publish only a pinned, byte-verified private draft after coordinated launcher GO."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


class GitHub:
    def __init__(self, repos, token):
        self.repos = frozenset(repos)
        self.token = token

    def call(self, repo, path, *, auth=True, accept='application/vnd.github+json',
             payload=None, statuses=(200,), download=False):
        require(repo in self.repos and path.startswith('/'), 'Unexpected API destination')
        if payload is not None:
            require(auth and path.startswith('/releases/') and path.removeprefix('/releases/').isdecimal(),
                    'Refuse mutation outside the pinned release API')
        host = 'github.com' if download else 'api.github.com/repos'
        url = f'https://{host}/{repo}{path}'
        with tempfile.TemporaryDirectory(prefix='rak-publish-readback-') as tmp:
            output=Path(tmp)/'response'
            args=['curl','--silent','--show-error','--location','--max-time','40',
                  '--proto','=https','--proto-redir','=https','--output',str(output),
                  '--write-out','%{http_code}','-H',f'Accept: {accept}',
                  '-H','X-GitHub-Api-Version: 2022-11-28']
            if auth:
                args+=['-H',f'Authorization: Bearer {self.token}']
            if payload is not None:
                args+=['--request','PATCH','-H','Content-Type: application/json',
                       '--data-binary',json.dumps(payload,separators=(',',':'))]
            # Curl's normal redirect policy strips auth when the destination host changes.
            result=subprocess.run(args+[url], stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
            result_code=result.stdout.decode()
            require(result.returncode==0 and result_code.isdecimal() and int(result_code) in statuses,
                    f'Unexpected HTTP status {result_code!r}, exit {result.returncode}: {repo}{path}')
            return int(result_code),output.read_bytes()

    def get(self, repo, path, *, auth=True):
        return json.loads(self.call(repo,path,auth=auth)[1])


def read_tag(api, repo, tag, *, absent_ok=False):
    code,data=api.call(repo,f'/git/ref/tags/{tag}',auth=False,statuses=(200,404) if absent_ok else (200,))
    if code==404:
        return None
    ref=json.loads(data)
    require(ref['ref']==f'refs/tags/{tag}','Wrong tag reference')
    obj=ref['object']
    # Github normally creates a lightweight tag here; still verify annotated tags exactly.
    for _ in range(4):
        if obj['type']=='commit':
            return obj['sha']
        require(obj['type']=='tag','Tag points to unexpected object kind')
        obj=api.get(repo,f'/git/tags/{obj["sha"]}',auth=False)['object']
    raise ValueError('Tag did not resolve to a commit')


def release_shape(release, opts):
    require(release['id']==opts['draft_id'] and release['tag_name']==opts['tag'] and
            release['target_commitish']==opts['head_sha'] and release['name']==opts['title'] and
            release['prerelease'] is False, 'Release ID, tag, target, title or stability does not match')
    assets=release['assets']
    require(len(assets)==len(opts['assets']), 'Unexpected number of release assets')
    by_id={asset['id']:asset for asset in assets}
    for expected in opts['assets']:
        a=by_id.get(expected['id'])
        require(a is not None and a['name']==expected['name'] and a['digest']=='sha256:'+expected['sha256'] and
                a['state']=='uploaded' and a['size']==expected['size'], 'Wrong asset ID, name, size, state or digest')


def verify_assets(api, opts, *, public):
    repo,tag=opts['repo'],opts['tag']
    for expected in opts['assets']:
        path=f'/releases/download/{tag}/{expected["name"]}' if public else f'/releases/assets/{expected["id"]}'
        _,blob=api.call(repo,path,auth=not public,accept='application/octet-stream',download=public)
        require(len(blob)==expected['size'] and sha256(blob)==expected['sha256'],
                f'Actual asset bytes differ: {expected["name"]}')
        if expected['name']==opts['asset']+'.sha256':
            require(blob.decode().split()==[opts['asset_sha256'],opts['asset']],'Wrong checksum sidecar bytes')


def verify_source_runs(api, opts):
    repo=opts['repo']
    for gate in opts['gates']:
        rid=gate['id']
        run=api.get(repo,f'/actions/runs/{rid}')
        require(run['id']==rid and run['head_repository']['full_name']==repo and
                run['head_sha']==gate['sha'] and run['head_branch']==gate['branch'] and
                run['workflow_id']==gate['workflow_id'] and run['event']=='push' and run['status']=='completed' and
                run['conclusion']=='success' and run['run_attempt']==1, f'CI evidence changed: {rid}')
        data=api.get(repo,f'/actions/runs/{rid}/attempts/1/jobs?per_page=100')['jobs']
        names=[j['name'] for j in data if j['conclusion']=='success']
        require(all(names.count(j)==1 for j in gate['jobs']),f'CI job not clean: {rid}')
    ref=api.get(repo,'/git/ref/heads/'+opts['branch'])
    require(ref['object']['sha']==opts['head_sha'],'Exact validated branch moved')


def verify_dependency(api, dep):
    repo,tag = dep['repo'],dep['tag']
    release=api.get(repo,'/releases/latest',auth=False)
    require((release['id'],release['tag_name'],release['draft'],release['prerelease'])==
            (dep['draft_id'],tag,False,False) and release['published_at'] is not None and
            release['target_commitish']==dep['head_sha'] and read_tag(api,repo,tag)==dep['head_sha'],
            'Car exact public predecessor is not yet verified; leave Gateway private')
    actual={a['id']:(a['name'],a.get('digest'),a['size']) for a in release['assets']}
    expected={a['id']:(a['name'],'sha256:'+a['sha256'],a['size']) for a in dep['assets']}
    require(actual==expected,'Car public asset metadata changed; leave Gateway private')


def public_readback(api, opts):
    latest=api.get(opts['repo'],'/releases/latest',auth=False)
    by_tag=api.get(opts['repo'],'/releases/tags/'+opts['tag'],auth=False)
    for release in (latest,by_tag):
        release_shape(release,opts)
        require(release['draft'] is False and release['published_at'] is not None,'Release is not publicly published')
    require(read_tag(api,opts['repo'],opts['tag'])==opts['head_sha'],'Public tag points to another commit')
    verify_assets(api,opts,public=True)
    print(f"PUBLIC-VERIFIED repo={opts['repo']} release={opts['draft_id']} tag={opts['tag']} "
          f"target={opts['head_sha']} sha256={opts['asset_sha256']} latest=true",flush=True)


def verify_public_absence_and_prior_latest(api, opts):
    require(read_tag(api,opts['repo'],opts['tag'],absent_ok=True) is None,'Target tag unexpectedly exists')
    api.call(opts['repo'],'/releases/tags/'+opts['tag'],auth=False,statuses=(404,))
    latest=api.get(opts['repo'],'/releases/latest',auth=False)
    require((latest['tag_name'],latest['draft'],latest['prerelease'])==(opts['prior_latest'],False,False) and
            latest['published_at'] is not None and read_tag(api,opts['repo'],opts['prior_latest'])==opts['prior_sha'],
            'Prior latest stable or its tag has changed')


def inspect_current(api, opts):
    path=f"/releases/{opts['draft_id']}"
    release=api.get(opts['repo'],path)
    release_shape(release,opts)
    if release['draft'] is False:
        public_readback(api,opts)
        return 'public'
    require(release['draft'] is True and release['published_at'] is None,'Invalid draft state')
    verify_public_absence_and_prior_latest(api,opts)
    return 'draft'


def run(api, opts, mode):
    verify_source_runs(api,opts)
    if 'requires_public' in opts:
        verify_dependency(api,opts['requires_public'])
    if mode=='verify':
        # GitHub requires repository write/push access even to read a private
        # draft. Do not grant the preflight write access: check source/stage
        # evidence and public absence here, then reverify private bytes in the
        # only write-scoped job before the single exact PATCH.
        current=read_tag(api,opts['repo'],opts['tag'],absent_ok=True)
        if current is None:
            verify_public_absence_and_prior_latest(api,opts)
            print(f"PUBLIC-PREFLIGHT-PASSED repo={opts['repo']} tag={opts['tag']}",flush=True)
        else:
            require(current==opts['head_sha'],'Public tag points to another commit')
            public_readback(api,opts)
        return
    require(mode=='publish','Unrecognized mode')
    if inspect_current(api,opts)=='public':
        return  # Idempotent exact replay, no PATCH.
    verify_assets(api,opts,public=False)
    print(f"DRAFT-VERIFIED repo={opts['repo']} release={opts['draft_id']} tag={opts['tag']} "
          f"target={opts['head_sha']} sha256={opts['asset_sha256']}",flush=True)
    if inspect_current(api,opts)=='public':
        return  # Another authorized coordinator may have published while we read bytes.
    # No creation, asset upload, ref patch, main push or automatic deletion is supported.
    path=f"/releases/{opts['draft_id']}"
    _,body=api.call(opts['repo'],path,payload={'draft':False,'prerelease':False,'make_latest':'true'})
    published=json.loads(body)
    release_shape(published,opts)
    require(published['draft'] is False and published['published_at'] is not None,'PATCH did not publish expected draft')
    for attempt in range(7):
        try:
            public_readback(api,opts)
            return
        except ValueError:
            if attempt==6:
                raise
            time.sleep(min(2**attempt,8))  # Only readback can retry; PATCH never repeats in one job.


def main():
    cli=argparse.ArgumentParser()
    cli.add_argument('mode',choices=['verify','publish'])
    cli.add_argument('manifest')
    args=cli.parse_args()
    opts=json.loads(Path(args.manifest).read_text())
    require(os.environ['GITHUB_REPOSITORY']==opts['repo'] and
            os.environ['GITHUB_REF']=='refs/heads/'+opts['launcher_branch'],'Wrong runner repository or branch')
    if args.mode=='publish':
        require(os.environ.get('RAK_COORDINATED_RELEASE_GO')==opts['release_gate'],'No explicit coordinated launcher gate')
    repos=[opts['repo']]+([opts['requires_public']['repo']] if 'requires_public' in opts else [])
    run(GitHub(repos,os.environ['GH_TOKEN']),opts,args.mode)


if __name__=='__main__':
    main()
