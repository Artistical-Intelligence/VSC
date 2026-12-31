"""Owner-invoked local-client registration; preserve unrelated settings and backups."""
from __future__ import annotations
import json
import os
from pathlib import Path
import re
import shutil
import sys
import time

from .common import APP_DIR, atomic_json

NAME = 'video_screenshot_compiler'
BEGIN = '# BEGIN Video Screenshot Compiler managed MCP'
END = '# END Video Screenshot Compiler managed MCP'


def discover(home=None):
    home = Path(home or Path.home())
    result = []
    codex = home / '.codex' / 'config.toml'
    if codex.exists() or codex.parent.is_dir():
        result.append(('Codex', codex))
    if os.name == 'nt':
        claude = Path(os.environ.get('APPDATA', home / 'AppData' / 'Roaming')) / 'Claude' / 'claude_desktop_config.json'
    elif sys.platform == 'darwin':
        claude = home / 'Library' / 'Application Support' / 'Claude' / 'claude_desktop_config.json'
    else:
        claude = home / '.config' / 'Claude' / 'claude_desktop_config.json'
    if claude.exists() or claude.parent.is_dir():
        result.append(('Claude Desktop', claude))
    return result


def _backup(path):
    if path.exists():
        backup = path.with_name(path.name + '.vsc-backup-' + str(time.time_ns()))
        shutil.copy2(path, backup)


def install_detected(emit=lambda message: None, home=None):
    clients = discover(home)
    if not clients:
        return ['No supported local client configuration was detected. Generated files are in _app/ai-connection.']
    entry = {'command': str(Path(sys.executable)), 'args': [str(APP_DIR / 'vsc_mcp_entry.py'), '--stdio']}
    results = []
    for name, path in clients:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            if name == 'Codex':
                text = path.read_text(encoding='utf-8-sig') if path.exists() else ''
                if BEGIN in text:
                    if text.count(BEGIN) != 1 or text.count(END) != 1:
                        raise ValueError('Unrecognized managed block; configuration was not changed.')
                    text = re.sub(re.escape(BEGIN) + r'.*?' + re.escape(END) + r'\n?', '', text, flags=re.S)
                # Never overwrite a manually configured server with the same name.
                if re.search(r'\[mcp_servers\.' + re.escape(NAME) + r'(?:\]|\.)', text):
                    raise ValueError('A manually configured server with this name exists; no change was made.')
                block = (BEGIN + '\n[mcp_servers.' + NAME + ']\ncommand = ' + json.dumps(entry['command']) +
                         '\nargs = ' + json.dumps(entry['args']) + '\n' + END + '\n')
                updated = text.rstrip() + '\n\n' + block
                # TOML validation is available in supported Python versions.
                import tomllib
                tomllib.loads(updated)
                _backup(path)
                temp = path.with_name(path.name + '.vsc-tmp')
                temp.write_text(updated, encoding='utf-8'); temp.replace(path)
            else:
                data = json.loads(path.read_text(encoding='utf-8-sig')) if path.exists() else {}
                if not isinstance(data, dict) or not isinstance(data.get('mcpServers', {}), dict):
                    raise ValueError('Unrecognized client configuration; no change was made.')
                servers = data.setdefault('mcpServers', {})
                existing = servers.get(NAME)
                if existing and existing != entry:
                    previous_args = existing.get('args', []) if isinstance(existing, dict) else []
                    if not any(Path(str(x)).name == 'vsc_mcp_entry.py' for x in previous_args):
                        raise ValueError('A different server uses this name; no change was made.')
                servers[NAME] = entry
                _backup(path); atomic_json(path, data)
            message = name + ': configured. Restart the client to load Video Screenshot Compiler.'
            emit(message); results.append(message)
        except Exception as exc:
            message = name + ': ' + str(exc)
            emit(message); results.append(message)
    return results
