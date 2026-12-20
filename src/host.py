from __future__ import annotations
#!/usr/bin/env python3
"""Manage a host-side Quota Guard for one 9Router deployment."""
import argparse
import fcntl
import json
import os
import re
import shutil
import socket
import subprocess as sp
import sys
import tempfile
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener

from nginx_config import API_ROOT, HTTP_MAPS, active_files, inherited_http_headers, matches, render
from quota_guard import NoRedirect, Router

NAME = '9router-quota-protection'
SOURCE = Path(__file__).resolve().parent
BASE = Path('/opt') / NAME
STATE = Path('/var/lib') / NAME
CONFIG = Path('/etc') / NAME / 'instance.json'
UNIT = NAME + '.service'
UNIT_FILE = Path('/etc/systemd/system') / UNIT
MAP_FILE = Path('/etc/nginx/conf.d') / (NAME + '.conf')
BACKUPS = Path('/var/backups') / NAME
OFFICIAL = re.compile(r'(?:docker\.io/)?decolua/9router(?::[\w][\w.-]*|@sha256:[0-9a-f]{64})?')


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def run(*args, probe=False):
    result = sp.run([str(x) for x in args], capture_output=True, text=True)
    if probe:
        return result.returncode == 0
    if result.returncode:
        raise RuntimeError(f'{Path(str(args[0])).name} {args[1]} failed (exit {result.returncode})')
    return result.stdout.strip()


def inspect(target):
    if not target:
        targets = [name for row in run('docker','ps','--format','{{.Names}}\t{{.Image}}').splitlines()
                   for name,image in [row.split('\t',1)] if OFFICIAL.fullmatch(image)]
        require(len(targets) == 1, 'Select one running official 9Router with --container.')
        target = targets[0]
    info = json.loads(run('docker','inspect','--type','container','--',target))[0]
    require(info['State']['Running'] and OFFICIAL.fullmatch(info['Config']['Image']), 'The selected official 9Router container is not running.')
    mounts = [m for m in info['Mounts'] if m['Destination'] == '/app/data']
    require(len(mounts) == 1 and mounts[0]['Type'] in ('bind','volume'), '9Router needs a persistent /app/data mount.')
    data = Path(mounts[0]['Source'])
    require(data.is_dir() and (data/'machine-id').is_file(), '9Router data must be readable from the host.')
    env = dict(x.split('=',1) for x in info['Config']['Env'] if '=' in x)
    bindings = info['NetworkSettings']['Ports'].get(env.get('PORT','20128')+'/tcp') or []
    ports = {int(x['HostPort']) for x in bindings if x['HostIp'] in ('127.0.0.1','0.0.0.0')}
    require(len(ports) == 1, '9Router HTTP must be reachable on IPv4 loopback on this host.')
    labels = info['Config'].get('Labels') or {}
    config_files = labels.get('com.docker.compose.project.config_files', '')
    compose_file = config_files.split(',', 1)[0] if config_files else ''
    require(compose_file and Path(compose_file).is_file(), 'Could not locate the Compose file recorded by Docker.')
    cfg = {'project': labels.get('com.docker.compose.project', ''), 'service': labels.get('com.docker.compose.service', ''), 'compose_file': compose_file}
    require(cfg['project'] and cfg['service'], 'The selected container is not Compose-managed.')
    info['_qg'] = cfg
    return info, data, ports.pop()


def request(url, headers=None, method='GET', body=None):
    opener = build_opener(ProxyHandler({}), NoRedirect())
    try:
        response = opener.open(Request(url, headers=headers or {}, method=method, data=body), timeout=12)
    except HTTPError as exc:
        response = exc
    with response:
        return response.code, response.headers, response.read(4_000_000)


def origin(value):
    u = urlsplit(value)
    require(u.scheme == 'https' and u.hostname and not u.username and not u.password and u.path in ('','/') and not u.query and not u.fragment,
            'Provide the public HTTPS dashboard origin, for example https://router.example.com.')
    hostname = u.hostname.encode('idna').decode()
    require(re.fullmatch(r'[A-Za-z0-9.:-]+', hostname), 'Invalid origin hostname.')
    if ':' in hostname:
        hostname = '[' + hostname + ']'
    return 'https://' + hostname + (f':{u.port}' if u.port not in (None,443) else '')


def config():
    require(CONFIG.is_file(), 'Quota Guard is not installed.')
    return json.loads(CONFIG.read_text())


def backup(name):
    BACKUPS.mkdir(mode=0o700,parents=True,exist_ok=True)
    return Path(tempfile.mkdtemp(prefix=name+'-',dir=BACKUPS))


def atomic(path, content, mode=None):
    path.parent.mkdir(parents=True,exist_ok=True)
    before = path.stat() if path.exists() else None
    with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as file:
        temp = Path(file.name)
        try:
            file.write(content.encode() if isinstance(content,str) else content)
            file.flush()
            os.fsync(file.fileno())
            if before:
                os.fchown(file.fileno(), before.st_uid, before.st_gid)
            os.fchmod(file.fileno(), mode if mode is not None else (before.st_mode & 0o7777 if before else 0o644))
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


def live_target(cfg):
    info,data,port = inspect(cfg['container'])
    require(str(data) == cfg['data'] and port == cfg['router_port'], '9Router persistent data mount or published port changed.')
    return info


def version(cfg):
    return Router(cfg['url'],Path(cfg['data'])).request('/api/version',cookie='')['currentVersion']


def image_digest(info):
    refs = json.loads(run('docker','image','inspect',info['Image']))[0]['RepoDigests'] or []
    refs = [ref for ref in refs if OFFICIAL.fullmatch(ref) and '@sha256:' in ref]
    require(bool(refs), 'Current official image has no repository digest.')
    return refs[0]


def unit_text(cfg):
    require(not any(c in cfg['data'] for c in '"\\%\n\r'), 'Unsupported characters in the data path.')
    return f'''[Unit]
Description=Automatic Codex quota protection for 9Router
After=network.target docker.service
[Service]
User={cfg['uid']}
Group={cfg['gid']}
UMask=0077
Environment="ROUTER_URL={cfg['url']}"
Environment="ROUTER_DATA_DIR={cfg['data']}"
Environment="QUOTA_PORT={cfg['guard_port']}"
Environment="DASHBOARD_ORIGIN={cfg['origin']}"
ExecStart=/usr/bin/python3 -B {BASE}/quota_guard.py
StateDirectory={NAME}
StateDirectoryMode=0700
NoNewPrivileges=yes
CapabilityBoundingSet=
ProtectSystem=strict
ProtectHome=read-only
PrivateTmp=yes
PrivateDevices=yes
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6
Restart=always
RestartSec=3
[Install]
WantedBy=multi-user.target
'''


def smoke(cfg):
    url = cfg['origin']
    last_error = 'HTTPS smoke test failed.'
    for _ in range(5):
        try:
            require(request(url+API_ROOT+'/settings')[0] == 401, 'Guard HTTPS settings endpoint did not return 401.')
            for ext,signature in [('js',b'Automatic quota protection'),('css',b'#nine-router-quota-protection')]:
                status,_,body = request(f'{url}{API_ROOT}/panel.{ext}')
                require(status == 200 and signature in body, f'Panel {ext} was not served over HTTPS.')
            # Keep the smoke body inspectable. Nginx may gzip its own response after sub_filter.
            status,headers,html = request(url+'/login', {'Accept-Encoding':''})
            require(status == 200 and (API_ROOT+'/panel.js').encode() in html and 'no-store' in headers.get('Cache-Control',''),
                    'Nginx did not inject the panel with no-store into the login page.')
            break
        except (RuntimeError, OSError) as error:
            last_error = str(error)
            time.sleep(.5)
    else:
        raise RuntimeError(last_error)
    status,headers,_ = request(url+'/dashboard/quota')
    require(status in (301,302,303,307,308) and 'no-store' in headers.get('Cache-Control',''),
            'The public Quota Tracker did not redirect the signed-out request with no-store.')
    print('HTTPS, HTML injection, panel assets, no-store and unauthenticated settings passed.',flush=True)


def wait_service(cfg):
    for _ in range(20):
        try:
            if request(f"http://127.0.0.1:{cfg['guard_port']}{API_ROOT}/settings")[0] == 401 and run('systemctl','is-active','--quiet',UNIT,probe=True):
                return
        except OSError:
            pass
        time.sleep(0.5)
    raise RuntimeError('Quota Guard service failed to start.')


def install(args):
    old = config() if CONFIG.exists() else None
    info,data,port = inspect(args.container or (old and old['container']))
    target_origin = origin(args.origin or (old and old['origin']) or '')
    url = f'http://127.0.0.1:{port}'
    nginx_files = active_files(run('nginx','-T'))
    sites = {file:body for file,body in nginx_files.items() if list(matches(body,port))}
    explicit = args.site or (old and old['site'])
    if explicit:
        site = Path(explicit).resolve()
        require(site in sites,'Specified file is not an active direct Nginx proxy to this 9Router.')
    else:
        require(len(sites) == 1,'Select the active direct Nginx file with --site.')
        site = next(iter(sites))
    cfg = dict(container=info['Name'].lstrip('/'),data=str(data),router_port=port,url=url,site=str(site),origin=target_origin, **info['_qg'])
    if old:
        require(all(cfg[k] == old[k] for k in cfg), 'This host already has Quota Guard for a different target.')
        cfg['guard_port'] = old['guard_port']
    else:
        require(not any(p.exists() for p in (UNIT_FILE, MAP_FILE, STATE/'settings.json')),
                'Existing Guard files need inspection before fresh installation.')
        with socket.socket() as sock:
            sock.bind(('127.0.0.1',0))
            cfg['guard_port'] = sock.getsockname()[1]
    require(request(target_origin+'/login')[0] == 200, 'The dashboard login is unavailable over verified TLS.')
    parsed_origin = urlsplit(target_origin)
    selected_port = parsed_origin.port or (443 if parsed_origin.scheme == 'https' else 80)
    patched,dashboard,locations = render(site.read_text(),port,cfg['guard_port'],BASE,
                                          inherited_http_headers(nginx_files), parsed_origin.hostname, selected_port)
    if not (data/'auth/cli-secret').is_file():
        require(request(url+'/api/providers',{'x-9r-cli-token':'quota-guard-initialize'})[0] == 401,'Could not initialize the router CLI credential.')
    router = Router(url,data)
    require(isinstance(router.request('/api/providers')['connections'],list),'Incompatible provider API.')
    require(router.request('/api/auth/status',cookie='').get('requireLogin') is True,'Enable dashboard login before installing.')
    credential = (data/'auth/cli-secret').stat()
    cfg.update(uid=credential.st_uid,gid=credential.st_gid)
    ver = version(cfg)
    if not args.skip_fixture:
        sp.run([sys.executable,'-B',str(SOURCE/'verify.py'),'--version',ver,'--from-image',image_digest(info),'--to-image',image_digest(info)],check=True)
    files = {site:patched,BASE/'nginx-dashboard.conf':dashboard,BASE/'nginx-locations.conf':locations,MAP_FILE:HTTP_MAPS,UNIT_FILE:unit_text(cfg),CONFIG:json.dumps(cfg,indent=2)+'\n'}
    for name in ('panel.js','panel.css','quota_guard.py','verify.py','host.py','nginx_config.py','upgrade.py'):
        files[BASE/name] = (SOURCE/name).read_bytes()
    active = run('systemctl','is-active','--quiet',UNIT,probe=True)
    enabled = run('systemctl','is-enabled','--quiet',UNIT,probe=True)
    saved = backup('install')
    print(f'Target {cfg["container"]}, 9Router {ver}. Installation backup: {saved}',flush=True)
    for index,path in enumerate(files):
        if path.exists():
            shutil.copy2(path,saved/str(index))
    atomic(saved/'files.json',json.dumps([str(p) for p in files]),0o600)
    changed = []
    try:
        for path,content in files.items():
            encoded = content.encode() if isinstance(content,str) else content
            if path.exists() and path.read_bytes() == encoded:
                continue
            atomic(path,encoded,0o600 if path == CONFIG else None)
            changed.append(path)
        run('nginx','-t')
        run('systemctl','daemon-reload')
        run('systemctl','enable',UNIT)
        run('systemctl','restart' if changed else 'start',UNIT)
        wait_service(cfg)
        if changed:
            run('systemctl','reload','nginx')
        smoke(cfg)
    except BaseException:
        print(f'Installation failed. Restoring managed files from {saved}.',file=sys.stderr,flush=True)
        run('systemctl','stop',UNIT,probe=True)
        for index,path in enumerate(files):
            if path not in changed:
                continue
            old_file = saved/str(index)
            if old_file.exists():
                atomic(path,old_file.read_bytes(),old_file.stat().st_mode & 0o7777)
            else:
                path.unlink(missing_ok=True)
        run('systemctl','daemon-reload',probe=True)
        run('systemctl','enable' if enabled else 'disable',UNIT,probe=True)
        run('systemctl','restart' if active else 'stop',UNIT,probe=True)
        if run('nginx','-t',probe=True):
            run('systemctl','reload','nginx',probe=True)
        raise
    return cfg


def check(args):
    cfg = config()
    live_target(cfg)
    wait_service(cfg)
    smoke(cfg)
    result = sp.run([sys.executable,'-B',str(SOURCE/'verify.py'),'--live','--version',version(cfg),
                     '--live-url',cfg['url'],'--data-dir',cfg['data']])
    raise SystemExit(result.returncode)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('command', choices=['deploy','install','check','inspect','verify-upgrade','upgrade'])
    p.add_argument('--container',default=os.getenv('QG_CONTAINER'))
    p.add_argument('--site',default=os.getenv('QG_NGINX_SITE'))
    p.add_argument('--origin',default=os.getenv('QG_ORIGIN'))
    p.add_argument('--version'); p.add_argument('--digest')
    p.add_argument('--skip-fixture', action='store_true',help='Only when the identical running image has already passed the isolated fixture test.')
    args = p.parse_args()
    require(os.geteuid() == 0, 'Run the host harness as root.')
    if args.command == 'inspect':
        info,data,port = inspect(args.container)
        print(json.dumps(dict(container=info['Name'].lstrip('/'), image=info['Config']['Image'], data=str(data),router_port=port),indent=2))
        return
    with open('/run/lock/9router-quota-protection.lock','a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        if args.command in ('deploy','install'):
            install(args)
            if args.command == 'deploy':
                check(args)
        elif args.command == 'check':
            check(args)
        else:
            from upgrade import upgrade
            upgrade(args)
            if args.command == 'upgrade':
                check(args)

if __name__ == '__main__':
    try:
        main()
    except (RuntimeError, ValueError, OSError, sp.CalledProcessError) as exc:
        sys.exit(f'Quota Guard: {exc}')
