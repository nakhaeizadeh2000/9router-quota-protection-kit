from __future__ import annotations
"""Verify an official platform image and replace only the selected Compose service."""
import copy
import json
import os
import re
import shutil
import sqlite3
import subprocess as sp
import sys
import tempfile
import time
from pathlib import Path

from host import UNIT, STATE, SOURCE, backup, config, image_digest, live_target, require, run, smoke, version, wait_service, atomic
from quota_guard import MARKER, Router


DIGEST = re.compile(r'sha256:[0-9a-f]{64}')
RELEASE = re.compile(r'[0-9]+\.[0-9]+\.[0-9]+')
REPOSITORY = 'decolua/9router'


def candidate(info, release, requested_digest):
    require(release and RELEASE.fullmatch(release), 'Provide --version X.Y.Z.')
    platform = json.loads(run('docker', 'image', 'inspect', info['Image']))[0]
    architecture = platform['Architecture']
    require(platform['Os'] == 'linux' and architecture in ('amd64','arm64'), 'Expected a Linux amd64 or arm64 9Router image.')
    index = json.loads(run('docker','buildx','imagetools','inspect',f'{REPOSITORY}:{release}','--raw'))
    manifests = [entry['digest'] for entry in index.get('manifests', [])
                 if entry.get('platform', {}).get('os') == 'linux' and entry['platform'].get('architecture') == architecture]
    require(len(manifests) == 1 and DIGEST.fullmatch(manifests[0]), 'Could not verify the official versioned platform manifest.')
    digest = manifests[0]
    require(requested_digest in (None,digest), 'The specified digest differs from the official release platform digest.')
    image = f'{REPOSITORY}@{digest}'
    print(f'Official {release} linux/{architecture}: {image}',flush=True)
    run('docker','pull','--platform',f'linux/{architecture}',image)
    return image


def fixture(info, image, release):
    sp.run([sys.executable,'-B',str(SOURCE/'verify.py'),'--version',release,'--from-image',image_digest(info),'--to-image',image],check=True)


def compose_command(info, path):
    labels = info['Config']['Labels']
    return ('docker','compose','--project-directory',labels['com.docker.compose.project.working_dir'],
            '--project-name',info['_qg']['project'],'--file',path)


def compose_edit(info, image, staged):
    labels = info['Config']['Labels']
    path = Path(info['_qg']['compose_file'])
    require(labels['com.docker.compose.project.config_files'] == str(path) and not path.is_symlink(),
            'Managed upgrades require a single regular Compose file.')
    service = info['_qg']['service']
    previous = info['Config']['Image']
    compose = compose_command(info,path)
    require(run(*compose,'ps','-q',service) == info['Id'], 'Docker Compose did not resolve exactly the running target container.')
    require(run('docker','image','inspect','--format','{{.Id}}',previous) == info['Image'],
            'The original Image tag no longer points to the running image. Resolve it before a managed upgrade.')
    current = json.loads(run(*compose,'config','--format','json'))
    require(current['services'][service]['image'] == previous, 'The running Image differs from the Compose file.')
    pattern = r'(?m)^([ \t]+image:[ \t]+)([\'\"]?)' + re.escape(previous) + r'\2([ \t]*(?:#[^\n]*)?)$'
    text, count = re.subn(pattern,lambda m: m[1]+m[2]+image+m[2]+m[3],path.read_text())
    require(count == 1, 'The original Image must appear once as a literal image field in the Compose file.')
    staged.write_text(text)
    desired = copy.deepcopy(current)
    desired['services'][service]['image'] = image
    actual = json.loads(run(*compose_command(info,staged),'config','--format','json'))
    require(actual == desired,'The Compose candidate changed more than the selected Image field.')
    return compose,service,path,text


def db_state(data):
    db_path = (data/'db/data.sqlite').as_uri()+'?mode=ro'
    with sqlite3.connect(db_path,uri=True,timeout=5) as db:
        require(db.execute('PRAGMA quick_check').fetchall() == [('ok',)], 'SQLite quick_check failed.')
        providers = [(key,active,(json.loads(payload).get('providerSpecificData') or {}).get(MARKER) is True)
                     for key,active,payload in db.execute('SELECT id,isActive,data FROM providerConnections ORDER BY id')]
        keys = db.execute('SELECT id,key,isActive FROM apiKeys ORDER BY id').fetchall()
    return providers,keys


def ready(cfg, release):
    until = time.monotonic() + 85
    while time.monotonic() < until:
        try:
            info = live_target(cfg)
            if info['State'].get('Health', {}).get('Status', 'healthy') == 'healthy':
                router = Router(cfg['url'],Path(cfg['data']))
                if router.request('/api/health',cookie='',timeout=3).get('ok') and version(cfg) == release:
                    return
        except (RuntimeError, ValueError, KeyError, OSError):
            pass
        time.sleep(2)
    raise RuntimeError(f'Router did not become healthy on version {release}.')


def restore_tree(data, saved):
    failed = Path(tempfile.mkdtemp(prefix='failed-data-',dir=saved))
    require(data.is_dir() and not data.is_symlink(), 'Could not locate current /app/data for rollback.')
    # Keep the mount root intact for named volumes and bind-mounted directories.
    run('cp','-a',str(data)+'/.',failed)
    for child in data.iterdir():
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()
    run('cp','-a',str(saved/'data')+'/.',data)


def replace(cfg, info, image, release):
    data = Path(cfg['data'])
    current = Path(cfg['compose_file'])
    old_version = version(cfg)
    with tempfile.NamedTemporaryFile(prefix='.quota-guard-',suffix='.yaml',dir=current.parent) as temp:
        compose,service,path,text = compose_edit(info,image,Path(temp.name))
    require(run('systemctl','is-active','--quiet',UNIT,probe=True), 'Quota Guard service must be active before upgrading.')
    smoke(cfg)
    saved = backup(f'upgrade-{old_version}')
    shutil.copy2(path,saved/'compose.yaml')
    print(f'Upgrade backup: {saved}',flush=True)
    replaced = False
    try:
        run('systemctl','stop',UNIT)
        run(*compose,'stop','-t','15',service)
        run('cp','-a',data,saved/'data')
        if STATE.is_dir():
            run('cp','-a',STATE,saved/'guard-state')
        before = db_state(data)
        replaced = True
        atomic(path,text)
        run(*compose,'up','-d','--no-deps','--pull','never',service)
        ready(cfg,release)
        require(db_state(data) == before,'Provider states, pause markers or API keys changed during the upgrade.')
        run('systemctl','start',UNIT)
        wait_service(cfg)
        smoke(cfg)
    except BaseException:
        print(f'Upgrade failed. Restoring from {saved}.',file=sys.stderr,flush=True)
        if replaced:
            run('systemctl','stop',UNIT)
            run(*compose,'stop','-t','15',service)
            atomic(path,(saved/'compose.yaml').read_bytes())
            restore_tree(data,saved)
        run(*compose,'up','-d','--no-deps','--pull','never',service)
        ready(cfg,old_version)
        run('systemctl','start',UNIT)
        wait_service(cfg)
        raise
    print(f'9Router {old_version} → {release}: healthy, SQLite verified, providers and API keys preserved.',flush=True)


def upgrade(args):
    cfg = config()
    info = live_target(cfg)
    image = candidate(info,args.version,args.digest)
    fixture(info,image,args.version)
    if args.command == 'upgrade':
        if info['Image'] == run('docker','image','inspect','--format','{{.Id}}', image) and info['Config']['Image'].endswith(image.split('@',1)[1]):
            print('The verified target digest is already running.')
        else:
            replace(cfg,info,image,args.version)
