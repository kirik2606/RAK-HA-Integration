"""Verify already-built bytes and stage an unpublished GitHub draft only."""
import argparse
import hashlib
import io
import json
import os
import re
from pathlib import Path
import subprocess
import tempfile
import zipfile


def digest(data):
    return hashlib.sha256(data).hexdigest()


def confirm(check, message):
    if not check:
        raise SystemExit(message)


def has_unpinned(value):
    """Unrendered local templates must fail before any GitHub call."""
    if value is None or isinstance(value, str) and "__PIN_" in value:
        return True
    if isinstance(value, dict):
        return any(has_unpinned(item) for item in value.values())
    if isinstance(value, list):
        return any(has_unpinned(item) for item in value)
    return False


def main():
    cli = argparse.ArgumentParser()
    cli.add_argument('mode', choices=['verify', 'draft'])
    cli.add_argument('metadata')
    args = cli.parse_args()
    opts = json.loads(Path(args.metadata).read_text())
    confirm(not has_unpinned(opts), 'Unrendered release evidence; stop before contacting GitHub')
    repo, tag, sha = (opts[k] for k in ('repo', 'tag', 'head_sha'))
    confirm(os.environ['GITHUB_REPOSITORY'] == repo, 'Wrong repository')
    confirm(os.environ['GITHUB_REF'] == f"refs/heads/{opts['draft_branch']}", 'Wrong launcher branch')
    api = f'https://api.github.com/repos/{repo}'
    current_branch = opts['branch']
    notes = subprocess.check_output(['git', 'show', f"{sha}:{opts['notes_at_candidate']}"], text=True)
    verify_targets = [(opts['run_id'], opts['required_jobs']), *opts.get('parallel_gates', [])]

    with tempfile.TemporaryDirectory(prefix='rak-draft-') as tmp:
        directory = Path(tmp)
        wire = directory / 'api'

        def request(url, *, method='GET', accept='application/vnd.github+json', payload=None, binary=None, expect=200, auth=True):
            upload_base = f'https://uploads.github.com/repos/{repo}/'
            confirm(url.startswith((api+'/', upload_base)), 'Unexpected API endpoint')
            if method != 'GET':
                valid_upload = (url.startswith(upload_base) and re.fullmatch(
                    r'releases/[1-9][0-9]*/assets\?name=rak_ha-2\.0\.13\.zip(?:\.sha256)?',
                    url.removeprefix(upload_base)))
                confirm(args.mode == 'draft' and auth and method == 'POST'
                        and (url == api+'/releases' or valid_upload),
                        'Refuse writes outside the private draft upload scope')
            options = ['curl', '--silent', '--show-error', '--max-time', '45',
                       '--proto', '=https', '--proto-redir', '=https', '--output', str(wire),
                       '--write-out', '%{http_code}', '--request', method,
                       '-H', 'X-GitHub-Api-Version: 2022-11-28', '-H', f'Accept: {accept}']
            headers = None
            if method == 'GET':
                options.append('--location')  # Never follow a mutating redirect.
            if auth:
                token = os.environ['GH_TOKEN']
                confirm(bool(token) and all(ch.isascii() and not ch.isspace() for ch in token),
                        'Invalid release credential')
                options += ['--header', '@-']
                headers = f"Authorization: Bearer {token}\n".encode('ascii')
            if payload is not None:
                options += ['-H', 'Content-Type: application/json', '--data-binary', json.dumps(payload)]
            if binary is not None:
                options += ['-H', 'Content-Type: application/octet-stream', '--data-binary', f'@{binary}']
            # Curl with --location does not forward the Authorization header to a new host.
            child_env = {key: value for key, value in os.environ.items()
                         if key not in ('GH_TOKEN', 'GITHUB_TOKEN', 'GH_ENTERPRISE_TOKEN')}
            result = subprocess.run(options+[url], input=headers, env=child_env,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
            status = result.stdout.decode()
            confirm(result.returncode == 0 and status == str(expect),
                    f'Unexpected HTTP status {status!r} ({result.returncode}): {method} {url.split("?")[0]}')
            return wire.read_bytes() if expect != 404 else b''

        def get(path):
            return json.loads(request(api+path))

        def no_public_tag_or_change():
            request(api+f'/git/ref/tags/{tag}', expect=404)
            # Authenticated release inventory includes drafts; validate the visibility
            # bit explicitly. Anonymous requests from shared runners may be rate limited.
            # Exact tag-ref absence is checked separately above.
            visible = draft_candidates()
            confirm(len(visible) <= 1 and all(r['draft'] is True and r['published_at'] is None
                    and r['tag_name'] == tag and r['target_commitish'] == sha for r in visible),
                    'A non-draft or foreign same-version release exists')
            latest = get('/releases/latest')
            confirm((latest['tag_name'], latest['draft'], latest['prerelease']) ==
                    (opts['prior_latest'], False, False), 'Latest changed')
            prior = get('/commits/' + opts['prior_latest'])
            confirm(prior['sha'] == opts['prior_sha'], 'Prior exact stable tag moved')

        def check_gates():
            for run_id, required in verify_targets:
                run = get(f'/actions/runs/{run_id}')
                confirm(run['head_sha']==sha and run['head_branch']==current_branch and
                        run['head_repository']['full_name']==repo and run['event']=='push' and
                        run['conclusion']=='success' and run['status']=='completed', f'Unverified CI run {run_id}')
                if run_id==opts['run_id']:
                    confirm(run['workflow_id']==opts['workflow_id'] and run['run_attempt']==1 and
                            run['path']=='.github/workflows/'+opts['workflow_file'], 'Unexpected candidate workflow or attempt')
                jobs=get(f'/actions/runs/{run_id}/attempts/{run["run_attempt"]}/jobs?per_page=100')['jobs']
                for name in required:
                    matches=[job for job in jobs if job['name']==name]
                    confirm(len(matches)==1 and matches[0]['conclusion']=='success', f'CI job not green: {name}')
            branch=get('/git/ref/heads/'+current_branch)
            confirm(branch['object']['sha']==sha, 'Validated branch moved')
            parents=get('/commits/'+sha)['parents']
            confirm([p['sha'] for p in parents]==opts['expected_parents'], 'Candidate parents changed')

        def verify_artifact():
            art_id=opts['artifact_id']
            metadata=get(f'/actions/artifacts/{art_id}')
            art_run=metadata['workflow_run']
            confirm(metadata['id']==art_id and not metadata['expired'] and metadata['name']==opts['artifact_name'] and
                    metadata['digest']=='sha256:'+opts['outer_zip_sha256'] and art_run['id']==opts['run_id'] and
                    art_run['head_sha']==sha and art_run['head_branch']==current_branch, 'Artifact provenance mismatch')
            outer=request(api+f'/actions/artifacts/{art_id}/zip')
            confirm(digest(outer)==opts['outer_zip_sha256'], 'Runner artifact digest mismatch')
            name=opts['asset']
            checksums=name+'.sha256'
            with zipfile.ZipFile(io.BytesIO(outer)) as z:
                confirm(sorted(z.namelist())==sorted([name, checksums, 'source-sha']), 'Unexpected artifact members')
                archive, sidecar = z.read(name), z.read(checksums)
                confirm(z.read('source-sha').decode().strip()==sha, 'Artifact commit mismatch')
            confirm(len(archive)==opts['asset_size'] and digest(archive)==opts['asset_sha256'] and
                    sidecar.decode().split()==[opts['asset_sha256'],name], 'Inner ZIP or sidecar mismatch')
            with zipfile.ZipFile(io.BytesIO(archive)) as z:
                m=json.loads(z.read(opts['manifest_in_asset']))
                confirm((m['version'],m['domain'])==(opts['version'],opts['domain']) and z.testzip() is None,
                        'Package manifest or CRC mismatch')
            for n, data in [(name, archive), (checksums, sidecar)]:
                (directory/n).write_bytes(data)
            return {name:archive, checksums:sidecar}

        def draft_candidates():
            found=[]
            for page in range(1,11):
                rows=get(f'/releases?per_page=100&page={page}')
                found.extend(r for r in rows if r['tag_name']==tag or (r['draft'] and r['name']==opts['title']))
                if len(rows)<100:
                    return found
            raise SystemExit('Release pagination exceeded; refuse ambiguous draft creation')

        def verify_draft(release):
            confirm(release['draft'] is True and release['published_at'] is None and release['prerelease'] is False and
                    release['tag_name']==tag and release['name']==opts['title'] and release['target_commitish']==sha and
                    release['body']==notes, 'Draft does not match the authorized tag, SHA, title or notes')

        check_gates()
        no_public_tag_or_change()
        assets=verify_artifact()
        print(f"Validated {repo} {tag}: {opts['asset_sha256']}")
        if args.mode=='verify':
            return
        existing=draft_candidates()
        confirm(len(existing)<=1,'Ambiguous same-version draft')
        if existing:
            release=existing[0]
        else:
            release=json.loads(request(api+'/releases',method='POST',expect=201,payload={
                'tag_name':tag,'target_commitish':sha,'name':opts['title'],'body':notes,
                'draft':True,'prerelease':False,'make_latest':'false'}))
        verify_draft(release)
        ident=release['id']
        # Stop on any public side effect before uploading anything.
        no_public_tag_or_change()
        print(f'Private draft ID: {ident}',flush=True)
        for asset in release['assets']:
            confirm(asset['name'] in assets and asset['digest']=='sha256:'+digest(assets[asset['name']]),
                    'Existing draft contains unverified asset')
        for name,data in assets.items():
            if name not in {a['name'] for a in release['assets']}:
                url=f'https://uploads.github.com/repos/{repo}/releases/{ident}/assets?name={name}'
                new=json.loads(request(url,method='POST',expect=201,binary=directory/name))
                confirm(new['name']==name and new['digest']=='sha256:'+digest(data),'Uploaded draft asset metadata mismatch')
        remote=get(f'/releases/{ident}')
        verify_draft(remote)
        listed=remote['assets']
        confirm(sorted(a['name'] for a in listed)==sorted(assets),'Draft asset set changed')
        for asset in listed:
            a_id, name=asset['id'],asset['name']
            actual=request(api+f'/releases/assets/{a_id}',accept='application/octet-stream')
            confirm(actual==assets[name] and asset['digest']=='sha256:'+digest(actual),'Draft asset download mismatch')
            print(f'Draft asset {a_id}: {name} sha256={digest(actual)}')
        no_public_tag_or_change()
        print(f'DRAFT-VERIFIED repo={repo} id={ident} tag={tag} target={sha} public-tag=absent')


if __name__=='__main__':
    main()
