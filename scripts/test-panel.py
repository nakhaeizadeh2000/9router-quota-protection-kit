#!/usr/bin/env python3
"""Verify panel delivery, real dashboard auth, saves and persistence in isolated containers."""

import argparse
import json
import os
import secrets
import socket
import subprocess as sp
import sys
import tempfile
import time
from pathlib import Path


SRC = Path(__file__).resolve().parents[1] / 'src'
sys.path.insert(0,str(SRC))
from host import request, smoke
from nginx_config import API_ROOT, HTTP_MAPS, render
from verify import boot, docker, require


def port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1',0))
        return sock.getsockname()[1]


def start_guard(data, directory, router, guard_port, origin):
    return sp.Popen([sys.executable,'-B',str(SRC/'quota_guard.py')],env=os.environ | {
        'ROUTER_URL':router.base_url,'ROUTER_DATA_DIR':str(data),'QUOTA_PORT':str(guard_port),
        'DASHBOARD_ORIGIN':origin,'STATE_DIRECTORY':str(directory),
    })


def wait_for(endpoint):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        try:
            if request(endpoint)[0] == 401:
                return
        except OSError:
            pass
        time.sleep(0.25)
    raise RuntimeError('Test settings endpoint did not become ready.')


def test(directory, image, nginx, browser):
    directory.chmod(0o755)
    data = directory/'data'
    data.mkdir(mode=0o700)
    auth = data/'auth'
    auth.mkdir(mode=0o700)
    for path in (data/'machine-id',auth/'cli-secret'):
        path.write_text(secrets.token_hex(32))
        path.chmod(0o600)
        os.chown(path,1000,1000)
    for path in (auth,data):
        os.chown(path,1000,1000)
    password = secrets.token_urlsafe(24)
    name = directory.name
    router = boot(image,name,data,environment=('INITIAL_PASSWORD='+password,))
    guard_port, nginx_port = port(),port()
    origin = f'https://127.0.0.1:{nginx_port}'
    certificate,key = directory/'cert.pem',directory/'key.pem'
    sp.run(['openssl','req','-x509','-newkey','rsa:2048','-nodes','-days','1','-subj','/CN=localhost',
            '-addext','subjectAltName=IP:127.0.0.1','-keyout',key,'-out',certificate],check=True,capture_output=True)
    key.chmod(0o644)
    nginx_file = directory/'nginx.conf'
    upstream = int(router.base_url.rsplit(':',1)[1])
    site = f'''server {{
    listen 127.0.0.1:{nginx_port} ssl;
    ssl_certificate {certificate};
    ssl_certificate_key {key};
    add_header X-Frame-Options DENY always;
    location / {{
        proxy_set_header Host $http_host;
        proxy_set_header X-Forwarded-Proto https;
        proxy_pass http://127.0.0.1:{upstream};
    }}
}}
'''
    patched,snippet,locations = render(site,upstream,guard_port,directory)
    require(render(patched,upstream,guard_port,directory) == (patched,snippet,locations),'Repeated Nginx rendering changed the configuration.')
    (directory/'nginx-dashboard.conf').write_text(snippet)
    (directory/'nginx-locations.conf').write_text(locations)
    for asset in ('panel.js','panel.css'):
        (directory/asset).write_bytes((SRC/asset).read_bytes())
    nginx_file.write_text(f'''pid /tmp/quota-test.pid;
error_log stderr;
events {{}}
http {{
    access_log off;
    client_body_temp_path /tmp/client;
    proxy_temp_path /tmp/proxy;
    fastcgi_temp_path /tmp/fastcgi;
    uwsgi_temp_path /tmp/uwsgi;
    scgi_temp_path /tmp/scgi;
    {HTTP_MAPS}
    {patched}
}}
''')
    os.environ['SSL_CERT_FILE'] = str(certificate)
    args = ['--network','host','--volume',f'{directory}:{directory}:ro','--entrypoint','nginx',nginx,'-c',str(nginx_file)]
    docker('run','--rm',*args,'-t')
    docker('run','-d','--name',name+'-nginx',*args,'-g','daemon off;')
    guard = start_guard(data,directory,router,guard_port,origin)
    endpoint = origin+API_ROOT+'/settings'
    try:
        wait_for(endpoint)
        smoke({'origin':origin})
        require(request(origin+'/login')[1]['X-Frame-Options'] == 'DENY','The Nginx vhost security header was lost.')
        status,headers,body = request(origin+'/api/auth/login',{'Content-Type':'application/json'},'POST',json.dumps({'password':password}).encode())
        require(status == 200 and json.loads(body)['success'],'Could not authenticate to the isolated 9Router.')
        cookie = headers.get('Set-Cookie','').split(';',1)[0]
        require(cookie.startswith('auth_token='),'9Router login did not issue a dashboard session.')
        auth_headers = {'Cookie':cookie, 'Content-Type':'application/json','Origin':origin}
        require(request(origin+'/dashboard/quota',auth_headers)[0] == 200,'Authenticated Quota Tracker did not load.')
        require(request(endpoint,{'Cookie':'auth_token=invalid'})[0] == 401,'Invalid session was accepted.')
        status,_,body = request(endpoint,auth_headers)
        initial = json.loads(body)
        require(status == 200 and initial['settings'] == {
            'enabled': False, 'session': 2, 'weekly': 1, 'accountOverrides': {}
        } and initial.get('version'), 'Initial settings did not match defaults.')
        settings = {'enabled':True,'session':5,'weekly':3,'accountOverrides': {}}
        payload = json.dumps(settings).encode()
        require(request(endpoint,auth_headers | {'Origin':'https://example.invalid'},'PUT',payload)[0] == 403,'Cross-origin save was accepted.')
        require(request(endpoint,auth_headers,'PUT',json.dumps(settings | {'weekly':0}).encode())[0] == 400,'Invalid thresholds were accepted.')
        require(request(endpoint,auth_headers,'PUT',payload)[0] == 200,'Authenticated settings save failed.')
        guard.terminate()
        guard.wait(timeout=5)
        guard = start_guard(data,directory,router,guard_port,origin)
        wait_for(endpoint)
        status,_,body = request(endpoint,auth_headers)
        require(status == 200 and json.loads(body)['settings'] == settings,'Settings were lost when the guard restarted.')
        print('Dashboard login, Quota Tracker, invalid cookie, Origin and validation, save and restart persistence passed.')
        if browser:
            env = os.environ | {'QG_TEST_ORIGIN': origin, 'QG_TEST_COOKIE': cookie}
            sp.run(['node', str(Path(__file__).with_name('browser-test.cjs'))], env=env, check=True)
    finally:
        guard.terminate()
        guard.wait(timeout=5)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--image',default='decolua/9router@sha256:7a64df2a3ab1bade7a2177c368b4c2d3e3f3f41f2896d207a7f89bde446210ea')
    parser.add_argument('--nginx',default='ghcr.io/nginx/nginx-unprivileged:1.28-alpine')
    parser.add_argument('--browser', action='store_true', help='Also exercise the actual panel in Chromium with Playwright Core')
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='quota-panel-',dir='/var/tmp') as temp:
        directory = Path(temp)
        try:
            test(directory,args.image,args.nginx,args.browser)
        finally:
            sp.run(['docker','rm','-f',directory.name+'-nginx',directory.name],capture_output=True,check=False)


if __name__ == '__main__':
    main()
