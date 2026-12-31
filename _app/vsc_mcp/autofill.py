"""Connection-form helper. No tools, downloads, shell commands or library access.

Browser -> length-prefixed native messages -> local authenticated admin service.
The native component never returns local/device/OAuth access credentials.
"""
from __future__ import annotations
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import struct
import sys
from urllib.parse import parse_qs, urlsplit

from .autofill_identity import EXTENSION_ID, HOST_NAME
from .common import APP_DIR, atomic_json, config, read_json, secret, state_root
from .providers import PROVIDERS, provider_for_redirect, safe_redirect

EXTENSION_DIR = APP_DIR / 'browser-helper' / 'extension'
DESCRIPTION = 'Local video transcripts, screenshots and targeted video evidence from Video Screenshot Compiler.'
MAX_MESSAGE = 16 * 1024


def endpoint_origin(endpoint):
    if not isinstance(endpoint, str):
        raise ValueError('VSC has no current browser address.')
    u = urlsplit(endpoint)
    if (u.scheme != 'https' or u.username or u.password or u.port is not None or
            u.path != '/mcp' or u.query or u.fragment or not u.hostname or
            not re.fullmatch(r'[a-z0-9.-]+', u.hostname)):
        raise ValueError('VSC reported an invalid browser address.')
    return 'https://' + u.hostname


def details(server, route, provider):
    if route not in ('quick', 'stable') or provider not in PROVIDERS:
        raise ValueError('Select Quick Tunnel or Cloudflare Stable and ChatGPT or Claude.')
    if route == 'quick':
        status = server.quick.status()
        if status.get('state') not in ('ready', 'connected'):
            raise ValueError('Start Quick Tunnel in VSC and wait for its address to be ready.')
        endpoint = status.get('endpoint', '')
        origin = endpoint_origin(endpoint)
        if not re.fullmatch(r'https://[a-z0-9]+(?:-[a-z0-9]+)*\.trycloudflare\.com', origin):
            raise ValueError('The Quick Tunnel address is not recognized.')
    else:
        c = config()
        status = server.bridge.status() if server.bridge else {}
        if not c['web_enabled'] or status.get('state') != 'connected':
            raise ValueError('Enable Cloudflare Stable in VSC and wait for the PC connection.')
        from .relay import validated_origin
        origin = validated_origin(c['worker_url'])
        if status.get('origin') != origin:
            raise ValueError('The stable connection changed. Reconnect it in VSC first.')
        endpoint = origin + '/mcp'
    return {'name': 'Video Screenshot Compiler', 'description': DESCRIPTION,
            'route': route, 'provider': provider, 'endpoint': endpoint, 'origin': origin,
            'authentication': 'OAuth', 'oauth_client': 'Register automatically',
            'setup_url': PROVIDERS[provider]['url'], 'acknowledge_risk': True,
            'connection_state': status.get('state'), 'form_filled_is_not_connected': True}


def pair(server, route, provider, page_url, flow):
    current = details(server, route, provider)
    if not isinstance(page_url, str) or len(page_url) > 8192:
        raise ValueError('Invalid authorization page.')
    u = urlsplit(page_url)
    if (u.scheme != 'https' or u.netloc != urlsplit(current['origin']).netloc or
            u.path != '/authorize' or u.fragment or u.username or u.password):
        raise ValueError('This is not the current VSC authorization page. Do not paste a code here.')
    if not isinstance(flow, str) or not re.fullmatch(r'[A-Za-z0-9_-]{20,100}', flow):
        raise ValueError('No valid pairing request was found on the page.')
    values = parse_qs(u.query, keep_blank_values=True, max_num_fields=30)
    if any(len(v) != 1 for v in values.values()):
        raise ValueError('Ambiguous authorization parameters.')
    values = {k: v[0] for k, v in values.items()}
    callback = values.get('redirect_uri', '')
    if not safe_redirect(callback) or provider_for_redirect(callback) != provider:
        raise ValueError('The authorization page belongs to a different or unsupported client.')
    if route == 'quick':
        auth = server.quick.gateway.auth
        with auth.lock:
            record = auth.get('flow:' + flow)
            if (auth.origin != current['origin'] or not record or
                    record.get('redirect_uri') != callback or
                    record.get('client_id') != values.get('client_id')):
                raise ValueError('This pairing page is expired or does not match VSC. Restart the provider connection.')
            result = auth.pairing(flow=flow)
    else:
        from .relay import device_request
        import secrets
        code = secrets.token_urlsafe(18)
        result = device_request(current['origin'], secret('device_key'), '/device/pair',
                                {'code': code, 'flow': flow, 'client_id': values.get('client_id'),
                                 'redirect_uri': callback})
        if result.get('flow_verified') is not True:
            raise ValueError('Update Cloudflare Stable in VSC once to enable secure pairing autofill. Manual pairing still works.')
        result = {'code': code, 'expires_in': int(result['expires_in'])}
    return {**current, 'pairing_code': result['code'], 'expires_in': result['expires_in'],
            'flow': flow, 'approval_required': True}


def admin_action(server, data):
    # Only called behind the local service bearer-token check, never via MCP.
    action = data.get('action')
    allowed = {'action', 'route', 'provider'}
    if action == 'helper_pair':
        allowed |= {'page_url', 'flow'}
    if set(data) - allowed:
        raise ValueError('Unexpected autofill request field.')
    if action == 'helper_details':
        return details(server, data.get('route'), data.get('provider'))
    if action == 'helper_pair':
        result = pair(server, data.get('route'), data.get('provider'), data.get('page_url'), data.get('flow'))
        import time
        server.helper_pairing = {'at': time.time(), 'route': data['route'], 'provider': data['provider']}
        return result
    raise ValueError('Unsupported autofill operation.')


def native_dispatch(message, requester=None):
    if requester is None:
        from .client import request
        from functools import partial
        requester = partial(request, timeout=35)
    if not isinstance(message, dict) or not isinstance(message.get('op'), str):
        raise ValueError('Expected a connection-helper request.')
    op = message['op']
    if op == 'reconnect':
        from .auto_reconnect import valid_owner
        valid_owner(message.get('owner'))
        permitted = {'op','owner','operation','provider','enabled','run_id','stage','reason'}
        if set(message)-permitted:
            raise ValueError('Unexpected reconnect field.')
        return requester('/admin', {'action':'helper_reconnect', **{k:v for k,v in message.items() if k!='op'}})
    if op == 'status':
        if set(message) != {'op'}:
            raise ValueError('Unexpected status field.')
        data = requester('/admin', {'action': 'check_connections'})
        # Explicit projection: never return credentials, local paths or arbitrary
        # admin fields through native messaging, even if that API later grows.
        out = {k: data.get(k) for k in ('build', 'checked_at')}
        out['quick'] = data.get('quick', 'off'); out['stable'] = data.get('stable', 'off')
        if not isinstance(out['quick'], str): out['quick'] = out['quick'].get('state', 'off')
        if not isinstance(out['stable'], str): out['stable'] = 'off'
        out['routes'] = {}
        for route in ('quick', 'stable'):
            source = data.get('routes', {}).get(route, {})
            value = {k: source.get(k) for k in ('state', 'reachable', 'error', 'note') if k in source}
            value['services'] = {}
            for provider in ('ChatGPT', 'Claude'):
                events = source.get('services', {}).get(provider, {})
                value['services'][provider] = {k: events[k] for k in (
                    'authorized', 'summary', 'authorization_started_at', 'approved_at',
                    'token_received_at', 'initialized_at', 'tools_discovered_at',
                    'last_request_at', 'last_tool_at') if k in events}
            out['routes'][route] = value
        return out
    if op not in ('details', 'pair'):
        raise ValueError('Only status, connection details and pairing are supported.')
    permitted = {'op', 'route', 'provider'} | ({'page_url', 'flow'} if op == 'pair' else set())
    if set(message) - permitted:
        raise ValueError('Unexpected request field.')
    return requester('/admin', {'action': 'helper_' + op, **{k: v for k, v in message.items() if k != 'op'}})


def read_exact(stream, size):
    parts = []
    while size:
        part = stream.read(size)
        if not part:
            raise EOFError('Incomplete native message.')
        parts.append(part); size -= len(part)
    return b''.join(parts)


def native_main(argv=None, stdin=None, stdout=None, requester=None):
    argv = sys.argv[1:] if argv is None else argv
    # Explicitly reject invocations from any other extension ID.
    if not argv or argv[0] != 'chrome-extension://' + EXTENSION_ID + '/':
        return 2
    if os.name == 'nt' and stdin is None:
        import msvcrt
        msvcrt.setmode(sys.stdin.fileno(), os.O_BINARY)
        msvcrt.setmode(sys.stdout.fileno(), os.O_BINARY)
    stdin = stdin or sys.stdin.buffer; stdout = stdout or sys.stdout.buffer
    while True:
        head = stdin.read(4)
        if not head:
            return 0
        if len(head) < 4:
            try: head += read_exact(stdin, 4 - len(head))
            except EOFError: return 2
        size = struct.unpack('=I', head)[0]
        if not 0 < size <= MAX_MESSAGE:
            return 2
        try:
            raw = read_exact(stdin, size)
        except EOFError:
            return 2
        try:
            message = json.loads(raw.decode('utf-8'))
            value = native_dispatch(message, requester)
            reply = {'ok': True, 'value': value}
            import time
            atomic_json(state_root() / 'autofill-seen.json', {'at': time.time(), 'version': '1.3.0'})
        except Exception as exc:
            # Local HTTP responses have bounded, public messages. Do not serialize arbitrary URLs/tokens.
            from urllib.error import HTTPError
            if isinstance(exc, HTTPError):
                try:
                    data = json.loads(exc.read(MAX_MESSAGE))
                    text = data.get('error', 'VSC rejected this connection request.')
                    if text == 'Unknown local admin action': text = 'Restart VSC after installing this update, then retry the helper.'
                except Exception: text = 'VSC rejected this connection request. Restart VSC after updating.'
            elif isinstance(exc, (ValueError, RuntimeError)):
                text = str(exc)
            else:
                text = 'VSC is not reachable. Keep VSC open, start its local service, and try again.'
            reply = {'ok': False, 'error': str(text)[:1000]}
        encoded = json.dumps(reply, ensure_ascii=False, allow_nan=False).encode('utf-8')
        if len(encoded) > 32 * 1024:
            return 2
        stdout.write(struct.pack('=I', len(encoded)) + encoded); stdout.flush()


def extension_id():
    manifest = json.loads((EXTENSION_DIR / 'manifest.json').read_text())
    der = base64.b64decode(manifest['key'], validate=True)
    digest = hashlib.sha256(der).hexdigest()[:32]
    calculated = ''.join(chr(ord('a') + int(x, 16)) for x in digest)
    if calculated != EXTENSION_ID:
        raise ValueError('Connection helper identity check failed. Restore the complete program update.')
    return calculated


def _write_if_changed(path, text, executable=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists() or path.read_text(encoding='utf-8') != text:
        temp = path.with_suffix(path.suffix + '.new')
        temp.write_text(text, encoding='utf-8', newline='')
        temp.replace(path)
    if os.name != 'nt': path.chmod(0o700 if executable else 0o600)


def register_native_host():
    """Register in the current user's account only. Never installs a browser extension silently."""
    ident = extension_id()
    directory = APP_DIR / 'browser-helper' / 'native'
    directory.mkdir(parents=True, exist_ok=True)
    entry = APP_DIR / 'vsc_autofill_host.py'
    # Keep the installation's private runtime. The bridge never invokes 'python' from an untrusted PATH.
    executable = Path(sys.executable).resolve()
    if os.name == 'nt':
        launcher = directory / 'vsc-autofill-host.cmd'
        def quoted(p):
            s = str(p)
            if any(x in s for x in ('"', '\r', '\n')): raise ValueError('Unsupported installation path.')
            return '"' + s.replace('%', '%%') + '"'
        launch = '@echo off\r\nsetlocal DisableDelayedExpansion\r\n' + quoted(executable) + ' -u ' + quoted(entry) + ' %*\r\n'
    else:
        launcher = directory / 'vsc-autofill-host'
        launch = '#!/bin/sh\nexec ' + shlex.quote(str(executable)) + ' -u ' + shlex.quote(str(entry)) + ' "$@"\n'
    _write_if_changed(launcher, launch, True)
    manifest = {'name': HOST_NAME, 'description': 'Video Screenshot Compiler connection setup only',
                'path': str(launcher), 'type': 'stdio', 'allowed_origins': ['chrome-extension://' + ident + '/']}
    manifest_path = directory / (HOST_NAME + '.json')
    _write_if_changed(manifest_path, json.dumps(manifest, indent=2) + '\n')
    registered = []
    if os.name == 'nt':
        import winreg
        for browser, key in [('Chrome', 'Software\\Google\\Chrome\\NativeMessagingHosts\\'),
                             ('Edge', 'Software\\Microsoft\\Edge\\NativeMessagingHosts\\')]:
            # Both lookup views point at the same manifest. No browser policies or global registry changes.
            for view in (winreg.KEY_WOW64_32KEY, winreg.KEY_WOW64_64KEY):
                with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, key + HOST_NAME, 0, winreg.KEY_WRITE | view) as handle:
                    winreg.SetValueEx(handle, '', 0, winreg.REG_SZ, str(manifest_path))
            registered.append(browser)
    else:
        home = Path.home()
        if sys.platform == 'darwin':
            paths = {'Chrome': home / 'Library/Application Support/Google/Chrome/NativeMessagingHosts',
                     'Edge': home / 'Library/Application Support/Microsoft Edge/NativeMessagingHosts'}
        else:
            paths = {'Chrome': home / '.config/google-chrome/NativeMessagingHosts',
                     'Edge': home / '.config/microsoft-edge/NativeMessagingHosts',
                     'Chromium': home / '.config/chromium/NativeMessagingHosts'}
        for browser, path in paths.items():
            _write_if_changed(path / manifest_path.name, json.dumps(manifest, indent=2) + '\n')
            registered.append(browser)
    return {'registered_browsers': registered, 'extension_id': ident, 'folder': str(EXTENSION_DIR),
            'status': 'Native connection registered; load the extension once in your browser.'}


def extensions_page_url(browser):
    """The browser's own manager, also used by the clipboard fallback."""
    urls = {'Chrome': 'chrome://extensions', 'Edge': 'edge://extensions'}
    if browser not in urls:
        raise ValueError('Choose Chrome or Edge.')
    return urls[browser]


def open_extensions_page(browser):
    """Open the chosen installed browser's own Extensions manager; no profile scraping."""
    import shutil
    import subprocess
    url = extensions_page_url(browser)
    if os.name == 'nt':
        name = 'chrome.exe' if browser == 'Chrome' else 'msedge.exe'
        relative = ('Google/Chrome/Application/' if browser == 'Chrome' else 'Microsoft/Edge/Application/') + name
        candidates = [Path(os.environ.get(key, '')) / relative for key in ('PROGRAMFILES', 'PROGRAMFILES(X86)', 'LOCALAPPDATA') if os.environ.get(key)]
        try:
            import winreg
            for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
                for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
                    try:
                        with winreg.OpenKey(hive, 'Software\\Microsoft\\Windows\\CurrentVersion\\App Paths\\' + name, 0, winreg.KEY_READ | view) as key:
                            value, _ = winreg.QueryValueEx(key, '')
                            path = Path(os.path.expandvars(value.strip('"')))
                            if path.name.lower() == name: candidates.insert(0, path)
                    except OSError: pass
        except ImportError: pass
        exe = next((str(p) for p in candidates if p.is_file()), None)
        command = [exe, url] if exe else None
    elif sys.platform == 'darwin':
        app = 'Google Chrome' if browser == 'Chrome' else 'Microsoft Edge'
        command = ['open', '-a', app, url] if shutil.which('open') else None
    else:
        names = ('google-chrome', 'google-chrome-stable', 'chromium') if browser == 'Chrome' else ('microsoft-edge', 'microsoft-edge-stable')
        exe = next((shutil.which(x) for x in names if shutil.which(x)), None)
        command = [exe, url] if exe else None
    if not command:
        raise ValueError(browser + ' was not found. Open ' + url + ' manually in that browser.')
    subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     **({'creationflags': getattr(subprocess, 'CREATE_NO_WINDOW', 0)} if os.name == 'nt' else {}))
    return url
