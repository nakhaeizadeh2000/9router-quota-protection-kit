from __future__ import annotations
"""Locate a direct Nginx proxy and add the Quota Guard includes."""
import re
from dataclasses import dataclass
from pathlib import Path

API_ROOT = '/_9router-quota-protection'
TOKEN = re.compile(r'''\s+|\#[^\n]*|'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*"|[{};]|(?:\$\{[^}]+\}|\\.|[^\s{};"'\\])+''')

@dataclass
class Directive:
    words: list
    start: int
    end: int
    children: list | None

    @property
    def name(self):
        return self.words[0]


def parse(config):
    tokens = iter(match for match in TOKEN.finditer(config) if not match[0].isspace() and not match[0].startswith('#'))
    def scope(nested=False):
        result, parts = [], []
        for token in tokens:
            if token[0] == '}':
                if nested and not parts:
                    return result
                break
            if token[0] not in ('{', ';'):
                parts.append(token)
                continue
            if not parts:
                break
            words = [part[0].strip('\'"') for part in parts]
            children = scope(True) if token[0] == '{' else None
            result.append(Directive(words, parts[0].start(), token.end(), children))
            parts.clear()
        else:
            if not nested and not parts:
                return result
        raise ValueError('Could not parse Nginx structure.')
    return scope()


def matches(config, port, server_name=None, listen=None):
    upstreams = {f'http://{host}:{port}{suffix}' for host in ('127.0.0.1', 'localhost') for suffix in ('', '/')}
    for server in parse(config):
        if server.words != ['server'] or server.children is None:
            continue
        if server_name is not None:
            names = {word for directive in server.children if directive.name == 'server_name' for word in directive.words[1:]}
            if server_name not in names:
                continue
        if listen is not None:
            listens = {directive.words[1] for directive in server.children if directive.name == 'listen' and len(directive.words) > 1}
            if str(listen) not in listens:
                continue
        for location in server.children:
            if location.words != ['location', '/'] or location.children is None:
                continue
            if any(d.name == 'proxy_pass' and len(d.words) == 2 and d.words[1] in upstreams for d in location.children):
                yield server, location


def active_files(dump):
    markers = list(re.finditer(r'^# configuration file (/.+):\s*$', dump, re.M))
    return {Path(m[1]).resolve(): dump[m.end():markers[i+1].start() if i+1 < len(markers) else len(dump)] for i,m in enumerate(markers)}


def inherited_http_headers(files):
    """Return proxy headers declared by active HTTP-level files."""
    values = []
    for path, content in files.items():
        for directive in parse(content):
            if directive.name == 'proxy_set_header' and len(directive.words) >= 3:
                values.append(content[directive.start:directive.end])
    return values


def render(site, port, guard_port, base, http_headers=(), server_name=None, listen=None):
    targets = list(matches(site, port, server_name, listen))
    if len(targets) != 1:
        raise ValueError('Expected exactly one root proxy location for this 9Router in the selected file.')
    server, location = targets[0]
    location_include = f'{base}/nginx-locations.conf'
    dashboard_include = f'{base}/nginx-dashboard.conf'
    server_lines = [d for d in server.children if d.words != ['include', location_include]]
    location_lines = [d for d in location.children if d.words != ['include', dashboard_include]]
    if any(d.name in {'sub_filter', 'proxy_hide_header', 'expires'} for d in location_lines):
        raise ValueError('Existing response filters in the router proxy require a tailored Nginx integration.')
    if any(d.name in {'auth_request', 'auth_basic', 'allow', 'deny', 'satisfy', 'limit_except'} for d in location_lines):
        raise ValueError('Location access controls must also protect the Quota Guard routes.')
    if any(d.name == 'include' for d in location_lines):
        raise ValueError('Inspect the included proxy settings before integrating Quota Guard.')
    proxy_headers = [d for d in location_lines if d.name == 'proxy_set_header']
    if not proxy_headers:
        if any(d.name == 'include' for d in server_lines):
            raise ValueError('Inspect inherited proxy headers and server includes before integrating Quota Guard.')
        proxy_headers = [d for d in server_lines if d.name == 'proxy_set_header']
        inherited = [site[d.start:d.end] for d in proxy_headers]
        if not inherited:
            inherited = list(http_headers)
    else:
        inherited = []
    if any(d.words[1].lower() in {'accept-encoding','if-none-match','if-modified-since'} for d in proxy_headers):
        raise ValueError('The proxy already rewrites a request header required for HTML injection.')
    if any(d.name == 'location' and any(API_ROOT in arg for arg in d.words[1:]) for d in server_lines):
        raise ValueError('Quota Guard routes already exist in the selected vhost.')
    # Preserve Nginx's inherited response headers when adding Cache-Control.
    headers = [d for d in location_lines if d.name == 'add_header']
    inherited_response = []
    if not headers:
        headers = [d for d in server_lines if d.name == 'add_header']
        inherited_response = [site[d.start:d.end] for d in headers]
    if any(d.words[1].lower() == 'cache-control' for d in headers):
        raise ValueError('An existing Cache-Control header needs a tailored Nginx integration.')
    # Insert after the opening braces, from the later location to the server.
    if not any(d.words == ['include',dashboard_include] for d in location.children):
        site = site[:location.end] + f'\n        include {dashboard_include};\n' + site[location.end:]
    if not any(d.words == ['include',location_include] for d in server.children):
        site = site[:server.end] + f'\n    include {location_include};\n' + site[server.end:]
    dashboard = '\n'.join([*inherited, *inherited_response, f'''proxy_set_header Accept-Encoding $qg_accept_encoding;
proxy_set_header If-None-Match $qg_if_none_match;
proxy_set_header If-Modified-Since $qg_if_modified_since;
proxy_hide_header Cache-Control;
add_header Cache-Control $qg_cache_control always;
sub_filter '</body>' '<link rel="stylesheet" href="{API_ROOT}/panel.css"><script src="{API_ROOT}/panel.js" defer></script></body>';
'''])
    locations = f'''location = {API_ROOT}/settings {{
    client_max_body_size 2k;
    proxy_pass http://127.0.0.1:{guard_port};
    proxy_read_timeout 15s;
    proxy_cache off;
}}
location = {API_ROOT}/panel.js {{
    alias {base}/panel.js;
    default_type application/javascript;
    expires -1;
}}
location = {API_ROOT}/panel.css {{
    alias {base}/panel.css;
    default_type text/css;
    expires -1;
}}
'''
    return site, dashboard, locations


HTTP_MAPS = '''map $uri $qg_dashboard {
    ~^/(dashboard|login)(/|$) 1;
    default 0;
}
map $qg_dashboard $qg_accept_encoding { 1 ""; default $http_accept_encoding; }
map $qg_dashboard $qg_if_none_match { 1 ""; default $http_if_none_match; }
map $qg_dashboard $qg_if_modified_since { 1 ""; default $http_if_modified_since; }
map $qg_dashboard $qg_cache_control { 1 "private, no-store"; default $upstream_http_cache_control; }
'''
