"""Private, provider-specific browser plugin ZIPs; never deploy or change connections.

Only the authenticated local owner API calls this module. Packages contain a
remote MCP configuration and evidence guidance, not the local processing runtime.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import io
import json
from pathlib import Path
import re
import threading
import zipfile

from . import BUILD
from .common import APP_DIR, atomic_json, read_json, state_root

NAME = 'video-screenshot-compiler'
DISPLAY = 'Video Screenshot Compiler'
PLUGIN_SCHEMA = 'https://agent-plugins.org/schemas/1.0.0/plugin.schema.json'
MCP_SCHEMA = 'https://agent-plugins.org/schemas/1.0.0/mcp.schema.json'
GUIDANCE = Path(__file__).with_name('EVIDENCE_GUIDANCE.md')
_LOCK = threading.RLock()
UPLOAD_PAGES = {
    'ChatGPT': 'https://chatgpt.com/plugins',
    # The documented Customize > Plugins landing page. Do not invent a modal URL.
    'Claude': 'https://claude.ai/customize/plugins',
}


def output_folder() -> Path:
    return APP_DIR / 'ai-connection' / 'plugins'


def _registry() -> dict:
    path = state_root() / 'plugin-exports.json'
    if not path.exists():
        return {'format': 1, 'providers': {}}
    value = read_json(path)
    if (not isinstance(value, dict) or value.get('format') != 1 or
            not isinstance(value.get('providers'), dict)):
        raise ValueError('Plugin export history is unreadable. Existing ZIPs were not changed.')
    for provider, record in value['providers'].items():
        if (provider not in UPLOAD_PAGES or not isinstance(record, dict) or
                not isinstance(record.get('revision'), int) or isinstance(record['revision'], bool) or
                record['revision'] < 0):
            raise ValueError('Plugin export history is invalid. Existing ZIPs were not changed.')
    return value


def _json(value) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + '\n').encode('utf-8')


def components(provider: str, endpoint: str, version: str) -> dict[str, bytes]:
    """Explicit allowlist only. No copying state directories or environment data."""
    from .autofill import endpoint_origin
    origin = endpoint_origin(endpoint)
    if provider not in UPLOAD_PAGES or not re.fullmatch(r'\d+\.\d+\.\d+', version):
        raise ValueError('Invalid plugin provider or version.')
    if not origin or origin.endswith('.local') or origin == 'https://localhost':
        raise ValueError('Browser plugin ZIPs need the running Quick Tunnel or Stable address.')
    description = 'Retrieve transcripts, source-video frames and exports from your running Video Screenshot Compiler.'
    skill = ('---\nname: video-evidence\ndescription: '
             'Use Video Screenshot Compiler for task-directed transcripts, source frames, '
             'on-screen evidence and image exports from shared videos.\n---\n\n' +
             GUIDANCE.read_text(encoding='utf-8').strip() + '\n\n'
             'Connection\n'
             '- Use the Video Screenshot Compiler MCP tools supplied by this plugin. '
             'The desktop application must be running and its connection authorized.\n'
             '- A plugin upload is not proof of connectivity. Use a harmless '
             'search_video_library request to verify available tools; an empty library is valid.\n'
             '- Do not launch a second local server from this browser package. '
             'If the endpoint has changed, ask the user to export an updated package from VSC.\n')
    files = {'skills/video-evidence/SKILL.md': skill.encode('utf-8')}
    if provider == 'ChatGPT':
        files['plugin.json'] = _json({
            '$schema': PLUGIN_SCHEMA, 'name': NAME, 'version': version,
            'description': description, 'author': {'name': 'Video Screenshot Compiler'},
            'extensions': {'com.openai': {'interface': {
                'displayName': DISPLAY, 'shortDescription': 'Video evidence and transcripts',
                'longDescription': description + ' Uses your existing authorized remote connection.',
                'developerName': DISPLAY, 'category': 'Productivity',
                'capabilities': [], 'logo': './assets/icon.png',
                'defaultPrompt': 'Use Video Screenshot Compiler to inspect the video evidence needed for my request.'
            }}}
        })
        files['mcp.json'] = _json({'$schema': MCP_SCHEMA, 'mcpServers': {
            NAME: {'type': 'streamable-http', 'url': endpoint,
                   'extensions': {'com.openai': {'auth': {
                       'type': 'oauth', 'client': {'mode': 'dcr'},
                       'defaultScopes': ['video.read', 'offline_access']
                   }}}}
        }})
        files['assets/icon.png'] = (APP_DIR / 'browser-helper/extension/icons/128.png').read_bytes()
    else:
        # Native Claude format, not an OpenAI manifest renamed for Claude.
        files['.claude-plugin/plugin.json'] = _json({
            'name': NAME, 'displayName': DISPLAY, 'version': version, 'description': description,
            'author': {'name': DISPLAY}
        })
        files['.mcp.json'] = _json({'mcpServers': {NAME: {'type': 'http', 'url': endpoint}}})
    files['README.md'] = (
        '# Video Screenshot Compiler\n\n'
        f'{provider} browser plugin · version {version}\n\n'
        'Upload this ZIP in the provider\'s Plugins page, then authorize VSC. '
        'Keep Video Screenshot Compiler and the selected connection running. '
        'Local MCP, manual setup, the browser helper and autoreconnect remain available.\n\n'
        'This archive contains instructions and a remote MCP connection. It does not '
        'install the desktop video-processing program on the provider\'s servers.\n\n'
        f'Server: {endpoint}\n\n'
        'If a Quick Tunnel address changes, generate a new ZIP. Update the existing '
        'plugin where supported and authorize again if prompted. Do not install '
        'multiple copies just to test whether a previous upload finished.\n\n'
        'No credentials, pairing codes, videos or speech models are included.\n'
    ).encode('utf-8')
    return files


def _bundle(files: dict[str, bytes]) -> bytes:
    """One plugin directly at archive root, including hidden Claude manifest files."""
    out = io.BytesIO()
    with zipfile.ZipFile(out, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for name, value in sorted(files.items()):
            if name.startswith('/') or '..' in Path(name).parts or '\\' in name:
                raise ValueError('Unsafe package member.')
            item = zipfile.ZipInfo(name, (2026, 1, 1, 0, 0, 0))
            item.compress_type = zipfile.ZIP_DEFLATED
            item.external_attr = 0o100644 << 16
            z.writestr(item, value)
    data = out.getvalue()
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        if z.testzip() or set(z.namelist()) != set(files):
            raise ValueError('Plugin archive failed validation.')
        for name in files:
            if name.endswith('.json'):
                json.loads(z.read(name))
        if len(data) > 1024 * 1024:
            raise ValueError('Plugin archive is unexpectedly large.')
    return data


def _fingerprint(files: dict[str, bytes]) -> str:
    h = hashlib.sha256()
    for name, value in sorted(files.items()):
        h.update(name.encode() + b'\0' + value + b'\0')
    return h.hexdigest()


def export_plugin(server, provider: str, route: str) -> dict:
    from .autofill import details
    from .diagnostics import snapshot
    # Use the same current-route checks as autofill, then verify this PC's endpoint.
    current = details(server, route, provider)
    check = snapshot(server, check_public=True)['routes'].get(route, {})
    if check.get('reachable') is not True:
        raise ValueError('The public VSC connection could not be verified. '
                         'Start or reconnect it and retry; no plugin was exported.')
    if details(server, route, provider)['endpoint'] != current['endpoint']:
        raise ValueError('The connection changed during verification. Retry the export.')
    with _LOCK:
        registry = _registry()
        old = registry['providers'].get(provider, {})
        # A constant template version makes equivalent exports keep their identity/version.
        digest = _fingerprint(components(provider, current['endpoint'], '1.0.0'))
        unchanged = old.get('fingerprint') == digest
        revision = old['revision'] if unchanged else old.get('revision', -1) + 1
        version = f'1.0.{revision}'
        data = _bundle(components(provider, current['endpoint'], version))
        # Check a second time after reading templates and preparing the archive.
        if details(server, route, provider)['endpoint'] != current['endpoint']:
            raise ValueError('The connection changed while preparing the ZIP. Retry the export.')
        folder = output_folder(); folder.mkdir(parents=True, exist_ok=True)
        filename = f'Video Screenshot Compiler - {provider} - {version}.zip'
        path = folder / filename
        temp = folder / (filename + '.tmp')
        try:
            temp.write_bytes(data)
            with zipfile.ZipFile(temp) as z:
                if z.testzip(): raise ValueError('Plugin archive could not be read back.')
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)
        record = {
            'revision': revision, 'version': version, 'route': route,
            'endpoint': current['endpoint'], 'fingerprint': digest,
            'filename': filename, 'sha256': hashlib.sha256(data).hexdigest(),
            'build': BUILD, 'created_at': datetime.now(timezone.utc).isoformat(),
        }
        registry['providers'][provider] = record
        atomic_json(state_root() / 'plugin-exports.json', registry)
        return {'provider': provider, 'route': route, 'path': str(path), 'folder': str(folder),
                'version': version, 'endpoint': current['endpoint'], 'sha256': record['sha256'],
                'upload_url': UPLOAD_PAGES[provider], 'reused_version': unchanged,
                'authorization_required': True, 'installed': False}


def status(server) -> dict:
    """Local-only export status; no public HTTP request, no change to live connectors."""
    from .autofill import details
    result = {'folder': str(output_folder()), 'providers': {}}
    with _LOCK:
        registry = _registry()
        for provider, record in registry['providers'].items():
            # Derive the filename; never trust a registry path for a filesystem action.
            filename = f'Video Screenshot Compiler - {provider} - 1.0.{record["revision"]}.zip'
            state = 'not_ready'
            try:
                current = details(server, record['route'], provider)
                state = 'current' if current['endpoint'] == record['endpoint'] else 'outdated'
            except ValueError:
                pass
            path = output_folder() / filename
            if not path.is_file(): state = 'missing'
            result['providers'][provider] = {
                'state': state, 'version': f'1.0.{record["revision"]}',
                'route': record.get('route'), 'path': str(path),
            }
    return result


def admin_action(server, data) -> dict:
    if not isinstance(data, dict): raise ValueError('Invalid plugin export request.')
    action = data.get('action')
    if action == 'export_plugin':
        if set(data) != {'action', 'provider', 'route'}:
            raise ValueError('Select a provider and connection for the plugin export.')
        return export_plugin(server, data['provider'], data['route'])
    if action == 'plugin_exports' and set(data) == {'action'}:
        return status(server)
    raise ValueError('Unsupported plugin export request.')
