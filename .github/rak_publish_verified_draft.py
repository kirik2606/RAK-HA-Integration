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


def has_unpinned(value):
    """Unrendered local templates must fail before any GitHub call."""
    if value is None or isinstance(value, str) and "__PIN_" in value:
        return True
    if isinstance(value, dict):
        return any(has_unpinned(item) for item in value.values())
    if isinstance(value, list):
        return any(has_unpinned(item) for item in value)
    return False


def public_env():
    return {key:value for key,value in os.environ.items()
            if key not in ('GH_TOKEN', 'GITHUB_TOKEN', 'GH_ENTERPRISE_TOKEN')}


class GitHub:
    def __init__(self, repos, token, release_repo, draft_id):
        self.repos = frozenset(repos)
        self.token = token
        self.release_repo = release_repo
        self.release_path = f'/releases/{draft_id}'

    def call(self, repo, path, *, auth=True, accept='application/vnd.github+json',
             payload=None, statuses=(200,), download=False):
        require(repo in self.repos and path.startswith('/'), 'Unexpected API destination')
        if auth:
            require(repo == self.release_repo and not download,
                    'Never send release credentials outside the current repository API')
        if payload is not None:
            require(auth and path == self.release_path,
                    'Refuse mutation outside the exact approved release ID')
        host = 'github.com' if download else 'api.github.com/repos'
        url = f'https://{host}/{repo}{path}'
        with tempfile.TemporaryDirectory(prefix='rak-publish-readback-') as tmp:
            output=Path(tmp)/'response'
            args=['curl','--silent','--show-error','--max-time','40',
                  '--proto','=https','--proto-redir','=https','--output',str(output),
                  '--write-out','%{http_code}','-H',f'Accept: {accept}',
                  '-H','X-GitHub-Api-Version: 2022-11-28']
            headers=None
            if payload is None:
                args.append('--location')  # GET only; never replay a mutating redirect.
            if auth:
                require(bool(self.token) and all(ch.isascii() and not ch.isspace() for ch in self.token),
                        'Invalid release credential')
                args+=['--header','@-']
                headers=f'Authorization: Bearer {self.token}\n'.encode('ascii')
            if payload is not None:
                args+=['--request','PATCH','-H','Content-Type: application/json',
                       '--data-binary',json.dumps(payload,separators=(',',':'))]
            # Curl's normal redirect policy strips auth when the destination host changes.
            result=subprocess.run(args+[url], input=headers, env=public_env(),
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
            result_code=result.stdout.decode()
            require(result.returncode==0 and result_code.isdecimal() and int(result_code) in statuses,
                    f'Unexpected HTTP status {result_code!r}, exit {result.returncode}: {repo}{path}')
            return int(result_code),output.read_bytes()

    def get(self, repo, path, *, auth=True):
        return json.loads(self.call(repo,path,auth=auth)[1])

    def verify_public_latest(self, repo, tag):
        require(repo in self.repos,'Unexpected public GitHub repository')
        base='https://github.com/'+repo
        result=subprocess.run(['curl','--silent','--show-error','--location','--max-time','35',
                               '--proto','=https','--proto-redir','=https','--output','/dev/null',
                               '--write-out','%{http_code} %{url_effective}',base+'/releases/latest'],
                              capture_output=True,check=False,env=public_env())
        require(result.returncode==0 and result.stdout.decode()==f'200 {base}/releases/tag/{tag}',
                'Official public GitHub Latest does not resolve to the pinned release')

    def public_git_tag(self, repo, tag, *, absent_ok=False):
        require(repo in self.repos,'Unexpected public GitHub repository')
        prefix='refs/tags/'+tag
        env={**public_env(),'GIT_TERMINAL_PROMPT':'0'}
        result=subprocess.run(['git','-c','credential.helper=','ls-remote','--exit-code','--tags',
                               f'https://github.com/{repo}.git',prefix,prefix+'^{}'],
                              env=env,capture_output=True,check=False,timeout=35)
        if result.returncode==2 and absent_ok and not result.stdout:
            return None
        require(result.returncode==0,'Pinned public Git tag could not be resolved')
        lines=[line.split('\t') for line in result.stdout.decode().splitlines()]
        require(all(len(row)==2 and row[1] in (prefix,prefix+'^{}') for row in lines),'Unexpected Git refs')
        refs={ref:sha for sha,ref in lines}
        require(len(lines)==len(refs) and prefix in refs,'Public Git tag is ambiguous')
        return refs.get(prefix+'^{}',refs[prefix])


def release_shape(release, opts):
    require(release['id']==opts['draft_id'] and release['tag_name']==opts['tag'] and
            release['target_commitish']==opts['head_sha'] and release['name']==opts['title'] and
            release['prerelease'] is False and release['body']==opts['release_notes'],
            'Release ID, tag, target, title, notes or stability does not match')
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
    # Anonymous GitHub REST can hit shared rate limits from a cross-repo runner.
    # Independently pin the official public Latest, Git object, and actual asset
    # bytes; no credential leaves the current repository and no errors are ignored.
    repo,tag = dep['repo'],dep['tag']
    api.verify_public_latest(repo,tag)
    require(api.public_git_tag(repo,tag)==dep['head_sha'],
            'Car exact public predecessor is not yet verified; leave Gateway private')
    for asset in dep['assets']:
        _,blob=api.call(repo,f'/releases/download/{tag}/{asset["name"]}',auth=False,
                        accept='application/octet-stream',download=True)
        require(len(blob)==asset['size'] and sha256(blob)==asset['sha256'],
                'Car public asset bytes differ; leave Gateway private')


def public_readback(api, opts):
    # Authenticated same-repo read pins the immutable numeric release and full
    # metadata; public view, ref, and assets are independently anonymous.
    repo,tag=opts['repo'],opts['tag']
    published=api.get(repo,f"/releases/{opts['draft_id']}")
    release_shape(published,opts)
    require(published['draft'] is False and published['published_at'] is not None,
            'Release is not published')
    api.verify_public_latest(repo,tag)
    require(api.public_git_tag(repo,tag)==opts['head_sha'],'Public tag points to another commit')
    verify_assets(api,opts,public=True)
    print(f"PUBLIC-VERIFIED repo={repo} release={opts['draft_id']} tag={tag} "
          f"target={opts['head_sha']} sha256={opts['asset_sha256']} latest=true",flush=True)


def verify_public_absence_and_prior_latest(api, opts):
    repo,tag=opts['repo'],opts['tag']
    require(api.public_git_tag(repo,tag,absent_ok=True) is None,'Target tag unexpectedly exists')
    api.call(repo,'/releases/tag/'+tag,auth=False,accept='text/html',download=True,statuses=(404,))
    api.verify_public_latest(repo,opts['prior_latest'])
    require(api.public_git_tag(repo,opts['prior_latest'])==opts['prior_sha'],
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
        current=api.public_git_tag(opts['repo'],opts['tag'],absent_ok=True)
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
    for attempt in range(12):
        try:
            public_readback(api,opts)
            return
        except ValueError:
            if attempt==11:
                raise
            time.sleep(min(2**attempt,15))  # Only readback can retry; PATCH never repeats in one job.


def main():
    cli=argparse.ArgumentParser()
    cli.add_argument('mode',choices=['verify','publish'])
    cli.add_argument('manifest')
    args=cli.parse_args()
    opts=json.loads(Path(args.manifest).read_text())
    require(not has_unpinned(opts), 'Unrendered release evidence; stop before contacting GitHub')
    require(os.environ['GITHUB_REPOSITORY']==opts['repo'] and
            os.environ['GITHUB_REF']=='refs/heads/'+opts['launcher_branch'],'Wrong runner repository or branch')
    if args.mode=='publish':
        require(os.environ.get('RAK_COORDINATED_RELEASE_GO')==opts['release_gate'],'No explicit coordinated launcher gate')
    repos=[opts['repo']]+([opts['requires_public']['repo']] if 'requires_public' in opts else [])
    run(GitHub(repos,os.environ['GH_TOKEN'],opts['repo'],opts['draft_id']),opts,args.mode)


if __name__=='__main__':
    main()
