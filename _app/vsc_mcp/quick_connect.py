"""Accountless, authenticated Quick Tunnel. Separate from the private admin server.

Only OAuth endpoints, MCP JSON requests and permitted frame range reads are exposed.
A tunnel loss does not cancel evidence jobs. Creating a new tunnel changes its origin
and requires the user to update/reconnect the remote MCP entry.
"""
from __future__ import annotations

import base64
from collections import deque
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import html
import io
import json
import os
from pathlib import Path
import platform
import re
import secrets
import subprocess
import tarfile
import threading
import time
from urllib.parse import parse_qs, urlencode, urlsplit
import urllib.request

from .common import MAX_RPC_BYTES, MAX_RESULT_BYTES, atomic_json, public_error, read_json, state_root

RELEASE = '2026.10.3'
ASSET_BASE = 'https://github.com/cloudflare/cloudflared/releases/download/' + RELEASE + '/'
RELEASE_API = 'https://api.github.com/repos/cloudflare/cloudflared/releases/tags/' + RELEASE
ORIGIN_RE = re.compile(r'https://[a-z0-9]+(?:-[a-z0-9]+)*\.trycloudflare\.com')
SCOPE = 'video.read offline_access'


def digest(value: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(value.encode()).digest()).decode().rstrip('=')


from .providers import safe_redirect, provider_for_redirect


def binary_asset(system=None, machine=None):
    system = system or platform.system()
    machine = (machine or platform.machine()).lower()
    arch = 'arm64' if machine in ('arm64', 'aarch64') else 'amd64' if machine in ('amd64', 'x86_64') else ''
    if not arch:
        raise ValueError('Automatic browser connection needs a supported 64-bit PC.')
    if system == 'Windows':
        # Cloudflare publishes an x64 Windows executable; Windows ARM emulation is not assumed.
        if arch != 'amd64':
            raise ValueError('Automatic cloudflared installation is not verified for Windows ARM.')
        return 'cloudflared-windows-amd64.exe'
    if system == 'Linux':
        return 'cloudflared-linux-' + arch
    if system == 'Darwin':
        return 'cloudflared-darwin-' + arch + '.tgz'
    raise ValueError('Unsupported operating system for automatic tunnel setup.')


def hash_file(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as f:
        for block in iter(lambda: f.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def install_binary(emit=lambda text: None, stop=None):
    """Pinned official release, verified using the release asset SHA-256.

    No system PATH changes, account tokens, external shell commands or updater.
    A failed download never replaces an existing verified binary.
    """
    stop = stop or threading.Event()
    name = binary_asset()
    folder = state_root() / 'quick-tunnel' / 'bin'
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / ('cloudflared.exe' if os.name == 'nt' else 'cloudflared')
    receipt = read_json(folder / 'installed.json', {})
    if target.is_file() and receipt.get('release') == RELEASE and receipt.get('asset') == name:
        if hash_file(target) == receipt.get('binary_sha256'):
            return target
    emit('Preparing the official Cloudflare tunnel component (no account required).')
    req = urllib.request.Request(RELEASE_API, headers={'User-Agent': 'Video-Screenshot-Compiler', 'Accept': 'application/vnd.github+json'})
    with urllib.request.urlopen(req, timeout=30) as r:
        raw = r.read(2 * 1024 * 1024 + 1)
    if len(raw) > 2 * 1024 * 1024:
        raise ValueError('Unexpectedly large release metadata.')
    release = json.loads(raw)
    if release.get('tag_name') != RELEASE or release.get('draft') or release.get('prerelease'):
        raise ValueError('The expected stable tunnel release could not be verified.')
    asset = next((x for x in release.get('assets', []) if x.get('name') == name), None)
    if not asset:
        raise ValueError('The official tunnel release does not contain this platform.')
    expected = asset.get('digest', '')
    if not re.fullmatch(r'sha256:[a-f0-9]{64}', expected):
        raise ValueError('The release has no verifiable SHA-256; installation stopped.')
    url = asset.get('browser_download_url')
    if url != ASSET_BASE + name or not 0 < asset.get('size', 0) <= 150 * 1024 * 1024:
        raise ValueError('Unexpected tunnel download location or size.')
    download = folder / (name + '.download')
    try:
        h = hashlib.sha256(); count = 0
        with urllib.request.urlopen(urllib.request.Request(url, headers={'User-Agent': 'Video-Screenshot-Compiler'}), timeout=30) as response, download.open('wb') as f:
            while True:
                if stop.is_set():
                    raise InterruptedError('Connection setup cancelled.')
                block = response.read(1024 * 1024)
                if not block:
                    break
                count += len(block)
                if count > asset['size']:
                    raise ValueError('Tunnel download exceeds the verified release size.')
                f.write(block); h.update(block)
                emit(f'Downloading connection component: {count / 1024**2:.1f} / {asset["size"] / 1024**2:.1f} MiB')
        if count != asset['size'] or h.hexdigest() != expected.split(':')[1]:
            raise ValueError('Tunnel download failed integrity verification; it was not installed.')
        if name.endswith('.tgz'):
            with tarfile.open(download, 'r:gz') as archive:
                members = [m for m in archive.getmembers() if m.isfile() and Path(m.name).name == 'cloudflared']
                if len(members) != 1 or members[0].size > 150 * 1024 * 1024:
                    raise ValueError('Unexpected tunnel archive layout.')
                data = archive.extractfile(members[0]).read(150 * 1024 * 1024 + 1)
            download.write_bytes(data)
        if os.name != 'nt':
            download.chmod(0o700)
        if stop.is_set():
            raise InterruptedError('Connection setup cancelled.')
        os.replace(download, target)
        atomic_json(folder / 'installed.json', {'release': RELEASE, 'asset': name,
                    'asset_sha256': expected.split(':')[1], 'binary_sha256': hash_file(target)})
        return target
    finally:
        download.unlink(missing_ok=True)


class HTTPError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message); self.status = status


class Auth:
    """Per-origin single-owner OAuth state; keys stay in private process memory."""
    def __init__(self, allowed_origin=None, persistent_name=None):
        self.allowed_origin = allowed_origin
        self.persistent_name = persistent_name
        self.lock = threading.RLock()
        self.origin = ''
        self.records = {}
        self.rates = {}
        self.last_tool_at = None
        self.provider_events = {}

    def activate(self, origin):
        if not (origin == self.allowed_origin if self.allowed_origin else ORIGIN_RE.fullmatch(origin)):
            raise ValueError('Unexpected public gateway hostname.')
        with self.lock:
            if self.origin != origin:
                self.records.clear(); self.rates.clear(); self.last_tool_at = None; self.provider_events.clear()
            self.origin = origin
            if self.persistent_name and not self.records:
                from .common import secret
                saved = secret(self.persistent_name)
                if saved:
                    data = json.loads(saved)
                    if data.get('origin') == origin:
                        self.records = {k: tuple(v) for k, v in data.get('records', {}).items()
                                        if k.startswith(('client:', 'access:', 'refresh:')) and v[0] > time.time()}

    def persist(self):
        if self.persistent_name:
            from .common import store_secret
            records = {k: v for k, v in self.records.items()
                       if k.startswith(('client:', 'access:', 'refresh:')) and v[0] > time.time()}
            store_secret(self.persistent_name, json.dumps({'origin': self.origin, 'records': records}))

    def put(self, key, value, ttl):
        now = time.time()
        self.records = {k: v for k, v in self.records.items() if v[0] > now}
        if len(self.records) >= 2048:
            raise HTTPError('Too many pending connections. Retry later.', 429)
        self.records[key] = (now + ttl, value)
        if key.startswith(('client:', 'access:', 'refresh:')): self.persist()

    def get(self, key):
        row = self.records.get(key)
        return row[1] if row and row[0] > time.time() else None

    def limit(self, group, maximum=120, seconds=60):
        now = time.monotonic()
        values = self.rates.setdefault(group, deque())
        while values and values[0] < now - seconds:
            values.popleft()
        if len(values) >= maximum:
            raise HTTPError('Rate limit reached. Retry later.', 429)
        values.append(now)

    def pairing(self, flow=None):
        with self.lock:
            if flow is not None and not self.get('flow:' + flow):
                raise ValueError('The authorization request expired. Restart the connection.')
            if not self.origin:
                raise ValueError('Start the browser connection first.')
            code = secrets.token_urlsafe(18)
            if flow is not None:
                self.put('pair_for:' + flow, digest(code), 600)
            else:
                self.put('pair', digest(code), 600)
                self.records.pop('pair_flow', None)
            return {'code': code, 'expires_in': 600}

    def revoke(self):
        with self.lock:
            self.records.clear(); self.last_tool_at = None; self.provider_events.clear()
            self.persist()

    def record_event(self, provider, event):
        """Observed provider traffic only; never infer a connection from form filling."""
        if provider not in ('ChatGPT', 'Claude'):
            return
        with self.lock:
            self.provider_events.setdefault(provider, {})[event] = time.time()

    def services(self):
        with self.lock:
            result = {}
            for provider in ('ChatGPT', 'Claude'):
                events = dict(self.provider_events.get(provider, {}))
                active = any(k.startswith(('access:', 'refresh:')) and exp > time.time() and
                    provider_for_redirect(value.get('redirect_uri', '')) == provider
                    for k, (exp, value) in self.records.items() if isinstance(value, dict))
                result[provider] = {**events, 'authorized': active}
            return result

    def register(self, p):
        with self.lock:
            self.limit('register', 10, 600)
            urls = p.get('redirect_uris')
            if not isinstance(urls, list) or not 1 <= len(urls) <= 5 or not all(safe_redirect(x) for x in urls):
                raise HTTPError('Only exact HTTPS ChatGPT or Claude OAuth callback addresses are accepted.')
            method = p.get('token_endpoint_auth_method', 'none')
            if method not in ('none', 'client_secret_post', 'client_secret_basic'):
                raise HTTPError('Unsupported client authentication.')
            ident = secrets.token_urlsafe(24)
            key = secrets.token_urlsafe(32) if method != 'none' else None
            result = {'client_id': ident, 'redirect_uris': urls, 'token_endpoint_auth_method': method,
                      'grant_types': ['authorization_code', 'refresh_token'], 'response_types': ['code'],
                      'client_id_issued_at': int(time.time()), 'client_secret_expires_at': 0}
            self.put('client:' + ident, {**result, 'name': str(p.get('client_name', provider_for_redirect(urls[0])))[:80],
                                        'secret_hash': digest(key) if key else None}, 30 * 86400)
            if key:
                result['client_secret'] = key
            return result

    def begin(self, p):
        with self.lock:
            self.limit('authorize', 30, 600)
            client = self.get('client:' + p.get('client_id', ''))
            if not client or p.get('redirect_uri') not in client['redirect_uris']:
                raise HTTPError('Unregistered client or redirect URI.')
            if p.get('response_type') != 'code' or p.get('code_challenge_method') != 'S256' or not re.fullmatch(r'[A-Za-z0-9_-]{43}', p.get('code_challenge', '')):
                raise HTTPError('Authorization Code with PKCE S256 is required.')
            resource = p.get('resource') or self.origin + '/mcp'
            if resource != self.origin + '/mcp':
                raise HTTPError('Invalid resource audience.')
            scopes = p.get('scope', SCOPE).split()
            if 'video.read' not in scopes or set(scopes) - {'video.read', 'offline_access'}:
                raise HTTPError('Invalid scopes.')
            if len(p.get('state', '')) > 2048:
                raise HTTPError('Invalid state.')
            flow = secrets.token_urlsafe(32)
            self.put('flow:' + flow, {'client_id': p['client_id'], 'redirect_uri': p['redirect_uri'],
                'challenge': p['code_challenge'], 'state': p.get('state', ''), 'resource': resource,
                'scope': ' '.join(scopes), 'origin': self.origin}, 600)
            self.record_event(provider_for_redirect(p['redirect_uri']), 'authorization_started_at')
            return flow, client

    def approve(self, p):
        with self.lock:
            self.limit('approve', 10, 600)
            flow = self.get('flow:' + p.get('flow', ''))
            if not flow or flow['origin'] != self.origin:
                raise HTTPError('Connection request expired.')
            pair_key = 'pair_for:' + p.get('flow', '')
            expected = self.get(pair_key)
            supplied = digest(p.get('pairing_code', ''))
            if not expected or not secrets.compare_digest(expected, supplied):
                pair_key = 'pair'
                expected = self.get(pair_key)
            if not expected or not secrets.compare_digest(expected, supplied):
                raise HTTPError('Invalid or expired pairing code (or a different authorization request).', 403)
            self.records.pop(pair_key, None)
            self.records.pop('pair_for:' + p['flow'], None)
            self.records.pop('flow:' + p['flow'], None)
            self.record_event(provider_for_redirect(flow['redirect_uri']), 'approved_at')
            code = secrets.token_urlsafe(32)
            self.put('code:' + digest(code), flow, 120)
            query = {'code': code, 'iss': self.origin}
            if flow['state']:
                query['state'] = flow['state']
            return flow['redirect_uri'] + '?' + urlencode(query)

    def exchange(self, p, authorization=''):
        with self.lock:
            self.limit('token', 120)
            ident, supplied = p.get('client_id', ''), p.get('client_secret', '')
            if authorization.startswith('Basic '):
                try:
                    from urllib.parse import unquote
                    raw = base64.b64decode(authorization[6:], validate=True).decode()
                    ident, supplied = (unquote(x) for x in raw.split(':', 1))
                except (ValueError, UnicodeError):
                    raise HTTPError('Invalid client authentication.', 401)
            client = self.get('client:' + ident)
            if not client or (client['secret_hash'] and not secrets.compare_digest(client['secret_hash'], digest(supplied))):
                raise HTTPError('Invalid client.', 401)
            method = client['token_endpoint_auth_method']
            if method == 'client_secret_basic' and not authorization.startswith('Basic '):
                raise HTTPError('Client authentication method mismatch.', 401)
            if method == 'client_secret_post' and authorization.startswith('Basic '):
                raise HTTPError('Client authentication method mismatch.', 401)
            resource = p.get('resource') or self.origin + '/mcp'
            if resource != self.origin + '/mcp':
                raise HTTPError('Invalid resource audience.')
            if p.get('grant_type') == 'authorization_code':
                verifier = p.get('code_verifier', '')
                if not re.fullmatch(r'[A-Za-z0-9._~-]{43,128}', verifier):
                    raise HTTPError('Invalid PKCE verifier.')
                key = 'code:' + digest(p.get('code', ''))
                grant = self.get(key)
                valid = grant and grant['redirect_uri'] == p.get('redirect_uri') and secrets.compare_digest(grant['challenge'], digest(verifier))
            elif p.get('grant_type') == 'refresh_token':
                key = 'refresh:' + digest(p.get('refresh_token', ''))
                grant = self.get(key); valid = grant
            else:
                raise HTTPError('Unsupported grant type.')
            if not valid or grant['client_id'] != ident or grant['resource'] != resource or grant['origin'] != self.origin:
                raise HTTPError('Invalid or expired grant.')
            self.records.pop(key, None)
            access = secrets.token_urlsafe(32)
            self.put('access:' + digest(access), grant, 3600)
            result = {'access_token': access, 'token_type': 'Bearer', 'expires_in': 3600, 'scope': grant['scope']}
            if 'offline_access' in grant['scope'].split():
                refresh = secrets.token_urlsafe(32)
                self.put('refresh:' + digest(refresh), grant, 30 * 86400)
                result['refresh_token'] = refresh
            self.record_event(provider_for_redirect(grant['redirect_uri']), 'token_received_at')
            return result

    def check(self, authorization):
        with self.lock:
            if not authorization.startswith('Bearer '):
                raise HTTPError('Authorization required.', 401)
            grant = self.get('access:' + digest(authorization[7:]))
            if not grant or grant['origin'] != self.origin or grant['resource'] != self.origin + '/mcp' or 'video.read' not in grant['scope'].split():
                raise HTTPError('Authorization required.', 401)
            self.limit('mcp', 240)
            return grant


def byte_range(header, size):
    """One HTTP byte range, suitable for verified resumable evidence reads."""
    if not header:
        return 0, size - 1, False
    match = re.fullmatch(r'bytes=(\d*)-(\d*)', header)
    if not match or not any(match.groups()) or size <= 0:
        raise HTTPError('Invalid byte range.', 416)
    a, b = match.groups()
    if not a:
        length = int(b)
        if length <= 0:
            raise HTTPError('Invalid byte range.', 416)
        start, end = max(0, size - length), size - 1
    else:
        start, end = int(a), min(int(b), size - 1) if b else size - 1
    if start >= size or end < start:
        raise HTTPError('Unsatisfiable byte range.', 416)
    return start, end, True


class Gateway(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False
    def __init__(self, rpc, auth=None, temporary=True):
        self.rpc = rpc; self.auth = auth or Auth()
        self.temporary = temporary
        self.connection_id = secrets.token_urlsafe(18)
        self.slots = threading.BoundedSemaphore(12)
        super().__init__(('127.0.0.1', 0), GatewayHandler)
    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request); return
        try:
            super().process_request(request, client_address)
        except Exception:
            self.slots.release(); raise
    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


class GatewayHandler(BaseHTTPRequestHandler):
    server_version = 'VSC'; sys_version = ''
    def setup(self):
        super().setup(); self.connection.settimeout(15)
    def log_message(self, *args):
        pass
    def respond(self, status, value=None, headers=None, mime='application/json'):
        if value is None:
            body = b''
        elif isinstance(value, bytes):
            body = value
        elif mime.startswith('text/'):
            body = value.encode()
        else:
            body = json.dumps(value, ensure_ascii=False, allow_nan=False).encode()
        self.send_response(status)
        for k, v in {'Content-Type': mime, 'Content-Length': str(len(body)), 'Cache-Control': 'no-store',
                     'Referrer-Policy': 'no-referrer', 'X-Content-Type-Options': 'nosniff',
                     'X-Frame-Options': 'DENY', **(headers or {})}.items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != 'HEAD':
            try: self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError): pass
    def guard(self):
        origin = self.server.auth.origin
        if not origin:
            raise HTTPError('Browser connection is starting.', 503)
        hosts = {urlsplit(origin).netloc, '127.0.0.1:' + str(self.server.server_port)}
        if self.headers.get('Host', '') not in hosts:
            raise HTTPError('Invalid Host.', 403)
        allowed_origins = (None, origin) if urlsplit(self.path).path == '/authorize' else (None, origin, 'https://chatgpt.com', 'https://chat.openai.com', 'https://claude.ai', 'https://claude.com')
        if self.headers.get('Origin') not in allowed_origins:
            raise HTTPError('Invalid Origin.', 403)
        if len(self.path) > 8192:
            raise HTTPError('Request URI too long.', 414)
    def body(self, form=False):
        if self.headers.get('Transfer-Encoding'):
            raise HTTPError('Transfer-Encoding is not accepted.')
        expected = 'application/x-www-form-urlencoded' if form else 'application/json'
        if self.headers.get('Content-Type', '').split(';')[0] != expected:
            raise HTTPError('Unexpected content type.', 415)
        try: size = int(self.headers.get('Content-Length', '-1'))
        except ValueError: size = -1
        if not 0 < size <= MAX_RPC_BYTES:
            raise HTTPError('Invalid body size.', 413)
        data = self.rfile.read(size)
        if len(data) != size:
            raise HTTPError('Incomplete body.')
        if form:
            values = parse_qs(data.decode(), keep_blank_values=True, max_num_fields=30)
            if any(len(v) != 1 for v in values.values()):
                raise HTTPError('Repeated parameters are not accepted.')
            p = {k: v[0] for k, v in values.items()}
        else:
            p = json.loads(data)
        if not isinstance(p, dict):
            raise HTTPError('Expected an object.')
        return p
    def dispatch(self):
        self.guard()
        origin = self.server.auth.origin
        path = urlsplit(self.path).path
        if self.command in ('GET', 'HEAD'):
            if path in ('/.well-known/oauth-protected-resource', '/.well-known/oauth-protected-resource/mcp'):
                return self.respond(200, {'resource': origin + '/mcp', 'authorization_servers': [origin],
                    'scopes_supported': ['video.read', 'offline_access'], 'bearer_methods_supported': ['header']})
            if path == '/.well-known/oauth-authorization-server':
                return self.respond(200, {'issuer': origin, 'authorization_endpoint': origin + '/authorize',
                    'token_endpoint': origin + '/token', 'registration_endpoint': origin + '/register',
                    'response_types_supported': ['code'], 'grant_types_supported': ['authorization_code', 'refresh_token'],
                    'token_endpoint_auth_methods_supported': ['none', 'client_secret_post', 'client_secret_basic'],
                    'scopes_supported': ['video.read', 'offline_access'], 'code_challenge_methods_supported': ['S256'],
                    'authorization_response_iss_parameter_supported': True})
            if path in ('/', '/health'):
                return self.respond(200, {'name': 'Video Screenshot Compiler', 'authorization': 'OAuth with local pairing',
                                        'transport': 'JSON Streamable HTTP', 'temporary_address': self.server.temporary, 'connection_id': self.server.connection_id})
            if path == '/authorize':
                values = parse_qs(urlsplit(self.path).query, keep_blank_values=True, max_num_fields=30)
                if any(len(v) != 1 for v in values.values()):
                    raise HTTPError('Repeated authorization parameters.')
                flow, client = self.server.auth.begin({k: v[0] for k, v in values.items()})
                page = '''<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width"><title>Connect VSC</title>
<style>body{font:16px system-ui;max-width:540px;margin:6vh auto;padding:24px;line-height:1.5;color:#172635}h1{font-size:26px}input,button{box-sizing:border-box;width:100%;font:inherit;padding:11px;margin:10px 0;border:1px solid #a7b4c5;border-radius:7px}button{background:#174f87;color:white;cursor:pointer}small{display:block;color:#526176}</style>
<h1>Connect Video Screenshot Compiler</h1><p><b>CLIENT</b> can access shared videos and requested processing. Other files remain private.</p>
<form method="post" action="/authorize"><input type="hidden" name="flow" value="FLOW"><label>Pairing code<input name="pairing_code" type="password" autocomplete="off" maxlength="64" required></label><small id="vsc-pair-status">The VSC helper fills this code. Otherwise, copy it from AI → Connection setup.</small><button>Approve connection</button></form>
<small>Only approve a connection you started. Revoke access in VSC.</small></html>'''
                callback = values['redirect_uri'][0]
                page = page.replace('CLIENT', html.escape(provider_for_redirect(callback))).replace('FLOW', html.escape(flow))
                return self.respond(200, page, {'Referrer-Policy': 'same-origin',
                    'Content-Security-Policy': "default-src 'none'; style-src 'unsafe-inline'; form-action 'self' " + callback + "; frame-ancestors 'none'; base-uri 'none'"}, 'text/html; charset=utf-8')
            if path.startswith('/exports/'):
                parts=path.split('/')
                if len(parts)!=4:raise HTTPError('Invalid export path.',400)
                query=parse_qs(urlsplit(self.path).query,keep_blank_values=True)
                if set(query)!={'expires','signature'} or any(len(v)!=1 for v in query.values()):raise HTTPError('Invalid export capability.',403)
                try:
                    p,meta=self.server.rpc.exports.authorized_file(parts[2],parts[3],query['expires'][0],query['signature'][0],origin)
                except (ValueError,PermissionError,FileNotFoundError) as exc:raise HTTPError(str(exc),403)
                size=p.stat().st_size;tag='"sha256-'+meta['sha256']+'"'
                requested=self.headers.get('Range') if self.headers.get('If-Range') in (None,tag) else None
                try:a,b,partial=byte_range(requested,size)
                except HTTPError:return self.respond(416,{'error':'Range unavailable.'},{'Content-Range':f'bytes */{size}'})
                self.send_response(206 if partial else 200)
                headers={'Content-Type':meta['mime_type'],'Content-Length':str(b-a+1),'ETag':tag,'Accept-Ranges':'bytes',
                    'Content-Disposition':'attachment; filename="'+parts[3]+'"','Cache-Control':'no-store',
                    'Referrer-Policy':'no-referrer','X-Content-Type-Options':'nosniff'}
                if partial:headers['Content-Range']=f'bytes {a}-{b}/{size}'
                for k,v in headers.items():self.send_header(k,v)
                self.end_headers()
                if self.command!='HEAD':
                    try:
                        with p.open('rb') as f:
                            f.seek(a);remaining=b-a+1
                            while remaining:
                                block=f.read(min(256*1024,remaining))
                                if not block:break
                                self.wfile.write(block);remaining-=len(block)
                    except (BrokenPipeError,ConnectionResetError):pass
                return
            if path == '/mcp' or path.startswith('/frames/'):
                self.server.auth.check(self.headers.get('Authorization', ''))
                if path == '/mcp':
                    return self.respond(405, {'error': 'Use a JSON POST; no SSE required.'}, {'Allow': 'POST'})
                ident = path.removeprefix('/frames/').removesuffix('.jpg')
                record = self.server.rpc.catalog.frame(ident)
                p = Path(record['path'])
                if p.stat().st_size > 32 * 1024 * 1024:
                    raise HTTPError('Frame is too large; request a smaller get_frame image.', 413)
                content = p.read_bytes()
                tag = '"sha256-' + hashlib.sha256(content).hexdigest() + '"'
                requested = self.headers.get('Range')
                if self.headers.get('If-Range') not in (None, tag):
                    requested = None
                try: a, b, partial = byte_range(requested, len(content))
                except HTTPError:
                    return self.respond(416, {'error': 'Range unavailable.'}, {'Content-Range': f'bytes */{len(content)}'})
                headers = {'ETag': tag, 'Accept-Ranges': 'bytes'}
                if partial: headers['Content-Range'] = f'bytes {a}-{b}/{len(content)}'
                return self.respond(206 if partial else 200, content[a:b+1], headers, 'image/jpeg')
        elif self.command == 'POST':
            if path == '/register':
                return self.respond(201, self.server.auth.register(self.body()))
            if path == '/authorize':
                target = self.server.auth.approve(self.body(True))
                return self.respond(303, None, {'Location': target})
            if path == '/token':
                return self.respond(200, self.server.auth.exchange(self.body(True), self.headers.get('Authorization', '')))
            if path == '/mcp':
                grant = self.server.auth.check(self.headers.get('Authorization', ''))
                from .service import PROTOCOLS
                version = self.headers.get('MCP-Protocol-Version')
                if version and version not in PROTOCOLS:
                    raise HTTPError('Unsupported MCP version.')
                message = self.body()
                result = self.server.rpc.handle(message, origin=origin)
                if result is not None and len(json.dumps(result).encode()) > MAX_RESULT_BYTES:
                    raise HTTPError('Result too large; request a smaller page.', 413)
                self.server.auth.last_tool_at = time.time()
                provider = provider_for_redirect(grant['redirect_uri'])
                self.server.auth.record_event(provider, 'last_request_at')
                if result is not None and 'error' not in result:
                    stage = {'initialize': 'initialized_at', 'tools/list': 'tools_discovered_at',
                             'tools/call': 'last_tool_at'}.get(message.get('method'))
                    if stage and not (isinstance(result.get('result'), dict) and result['result'].get('isError')):
                        self.server.auth.record_event(provider, stage)
                return self.respond(202 if result is None else 200, result)
        elif self.command == 'DELETE' and path == '/mcp':
            self.server.auth.check(self.headers.get('Authorization', ''))
            return self.respond(405, {'error': 'Stateless transport.'}, {'Allow': 'POST'})
        raise HTTPError('Not found.', 404)
    def handle_request(self):
        try:
            self.dispatch()
        except HTTPError as exc:
            headers = {}
            if exc.status == 401 and self.server.auth.origin:
                headers['WWW-Authenticate'] = 'Bearer resource_metadata="' + self.server.auth.origin + '/.well-known/oauth-protected-resource/mcp"'
            if exc.status == 429:
                headers['Retry-After'] = '60'
            if self.command == 'POST' and urlsplit(self.path).path == '/authorize':
                message = 'This page is out of date. Restart the connection from VSC.' if 'Origin' in str(exc) else str(exc)
                self.respond(exc.status, '<!doctype html><meta charset="utf-8"><title>VSC connection</title><main style="font:17px system-ui;max-width:560px;margin:8vh auto;padding:24px"><h1>Connection not completed</h1><p>' + html.escape(message) + '</p><p>Open the VSC helper and restart pairing. No access was granted.</p></main>', headers, 'text/html; charset=utf-8')
            else:
                self.respond(exc.status, {'error': str(exc)}, headers)
        except (ValueError, TypeError, KeyError, UnicodeError):
            self.respond(400, {'error': 'Invalid request.'})
        except PermissionError:
            self.respond(403, {'error': 'This evidence is no longer shared.'})
        except Exception:
            self.respond(500, {'error': 'VSC could not process this request.'})
    do_GET = do_POST = do_HEAD = do_DELETE = handle_request


class QuickConnection:
    def __init__(self, rpc, installer=install_binary):
        self.rpc = rpc; self.installer = installer
        self.lock = threading.RLock(); self.stop_event = threading.Event()
        self.proc = None; self.gateway = None; self.thread = None
        self.state = 'off'; self.message = ''; self.origin = ''; self.previous_origin = ''
        self.endpoint_changed = False; self.last_connected_origin = ''
        self.on_ready = None
        self.record = state_root() / 'quick-tunnel' / 'session.json'
        prior = read_json(self.record, {})
        self.previous_origin = prior.get('origin', '')
        self.last_connected_origin = prior.get('connected_origin', '')
    def update(self, state, message):
        with self.lock:
            self.state = state; self.message = message
    def status(self):
        with self.lock:
            confirmed = bool(self.gateway and self.gateway.auth.last_tool_at)
            if confirmed and self.origin != self.last_connected_origin:
                self.last_connected_origin = self.origin
                atomic_json(self.record, {'origin': self.origin, 'connected_origin': self.origin})
            return {'state': 'connected' if confirmed and self.state == 'ready' else self.state,
                    'message': self.message, 'endpoint': self.origin + '/mcp' if self.origin else '',
                    'endpoint_changed': self.endpoint_changed,
                    'reconnect_required': bool(self.origin and self.last_connected_origin != self.origin),
                    'last_request_at': self.gateway.auth.last_tool_at if self.gateway else None,
                    'services': self.gateway.auth.services() if self.gateway else {}}
    def start(self):
        with self.lock:
            if self.thread and self.thread.is_alive():
                return self.status()
            self.stop_event.clear(); self.update('starting', 'Starting authenticated browser connection.')
            self.thread = threading.Thread(target=self.run, daemon=True, name='vsc-quick-tunnel')
            self.thread.start()
            return self.status()
    def pairing(self):
        with self.lock:
            if not self.gateway or self.state != 'ready':
                raise ValueError('Wait until the browser connection address is ready.')
            return self.gateway.auth.pairing()
    def revoke(self):
        with self.lock:
            if self.gateway: self.gateway.auth.revoke()
            self.last_connected_origin = ''
    def run(self):
        gateway = None
        try:
            binary = self.installer(lambda m: self.update('preparing', m), self.stop_event)
            if self.stop_event.is_set(): return
            gateway = Gateway(self.rpc)
            self.gateway = gateway
            thread = threading.Thread(target=gateway.serve_forever, kwargs={'poll_interval': .2}, daemon=True)
            thread.start()
            folder = state_root() / 'quick-tunnel'
            folder.mkdir(parents=True, exist_ok=True)
            empty_config = folder / 'isolated.yml'
            empty_config.write_text('{}\n', encoding='utf-8')
            environment = {k: v for k, v in os.environ.items()
                           if not k.startswith(('TUNNEL_', 'CLOUDFLARE_'))}
            failures = 0
            while not self.stop_event.is_set():
                command = [str(binary), 'tunnel', '--config', str(empty_config), '--no-autoupdate',
                           '--url', 'http://127.0.0.1:' + str(gateway.server_port)]
                kwargs = {'creationflags': getattr(subprocess, 'CREATE_NO_WINDOW', 0)} if os.name == 'nt' else {'start_new_session': True}
                self.update('connecting', 'Opening a temporary HTTPS address; no Cloudflare login or token needed.')
                with self.lock:
                    if self.stop_event.is_set(): break
                    proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT, text=True, encoding='utf-8', errors='replace',
                        env=environment, cwd=folder, **kwargs)
                    self.proc = proc
                found = threading.Event()
                def reader(process=proc):
                    while True:
                        line = process.stdout.readline(16385)
                        if not line: break
                        if len(line) > 16384: continue
                        match = re.search(r'https://[a-z0-9-]+\.trycloudflare\.com(?=[\s/|]|$)', line)
                        if match:
                            origin = match.group(0)
                            with self.lock:
                                if self.stop_event.is_set() or self.proc is not process: return
                                gateway.auth.activate(origin)
                                self.endpoint_changed = bool(self.previous_origin and origin != self.previous_origin)
                                self.origin = origin; self.previous_origin = origin
                                atomic_json(self.record, {'origin': origin, 'connected_origin': self.last_connected_origin})
                                self.update('ready', 'Address ready. Choose Connect ChatGPT or Connect Claude below. The pairing code is used on the later VSC approval page, not in the server URL field.')
                                first_ready = not found.is_set()
                                found.set()
                            if first_ready and self.on_ready:
                                try: self.on_ready(origin)
                                except Exception: pass  # local status polling also reconciles readiness
                reader_thread = threading.Thread(target=reader, daemon=True); reader_thread.start()
                started = time.monotonic()
                while proc.poll() is None and not self.stop_event.wait(.25):
                    if not found.is_set() and time.monotonic() - started > 90:
                        proc.terminate(); break
                if proc.poll() is None:
                    proc.terminate()
                    try: proc.wait(timeout=5)
                    except subprocess.TimeoutExpired: proc.kill(); proc.wait(timeout=5)
                reader_thread.join(timeout=2)
                with self.lock:
                    gateway.auth.revoke(); self.origin = ''; self.proc = None
                if self.stop_event.is_set(): break
                failures = failures + 1 if not found.is_set() else 1
                if failures >= 6:
                    raise RuntimeError('The free tunnel could not remain available. Local jobs are retained. Click Connect to retry.')
                delay = min(60, 2 ** failures)
                self.update('reconnecting', 'Tunnel disconnected; local work continues. A new address requires reconnecting each linked assistant.')
                if self.stop_event.wait(delay): break
        except Exception as exc:
            if not self.stop_event.is_set(): self.update('error', public_error(exc))
        finally:
            process = self.proc
            if process and process.poll() is None:
                try:
                    process.terminate(); process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill(); process.wait(timeout=5)
                except OSError:
                    pass
            if gateway:
                gateway.auth.revoke(); gateway.shutdown(); gateway.server_close()
            with self.lock:
                self.gateway = None; self.proc = None; self.origin = ''
                if self.stop_event.is_set(): self.update('off', 'Browser access stopped. Local jobs and cached evidence are retained.')
    def stop(self):
        self.stop_event.set()
        with self.lock:
            proc = self.proc
            if self.gateway: self.gateway.auth.revoke()
        if proc and proc.poll() is None:
            try: proc.terminate()
            except OSError: pass
        if self.thread and self.thread is not threading.current_thread():
            self.thread.join(timeout=8)
        self.update('off', 'Browser access stopped. Local jobs and cached evidence are retained.')
