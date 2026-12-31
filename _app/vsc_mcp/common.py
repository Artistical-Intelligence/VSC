from __future__ import annotations

import base64
from contextlib import contextmanager
import ctypes
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import sqlite3
import time
from urllib.parse import urlparse, parse_qs

APP_DIR = Path(__file__).resolve().parents[1]
APP_ROOT = APP_DIR.parent
VIDEO_EXTS = {'.mp4', '.mkv', '.webm', '.mov', '.m4v', '.avi', '.ts', '.m2ts', '.wmv'}
AUDIO_EXTS = {'.mp3', '.m4a', '.wav', '.ogg', '.flac', '.opus', '.aac'}
MAX_RPC_BYTES = 128 * 1024
MAX_RESULT_BYTES = 6 * 1024 * 1024
DEFAULTS = {
    'autostart': True, 'browser_provider': 'ChatGPT', 'quick_enabled': False, 'web_enabled': False, 'worker_url': '', 'worker_name': '',
    'workers': 2, 'max_pending': 40, 'max_video_seconds': 604800,
    'ai_output_root': '', 'max_auto_full_mb': 512, 'max_auto_full_seconds': 1800,
    'range_workers': 2, 'cache_idle_days': 30,
    'media_cache_gb': 20, 'download_height': 1080,
    'allow_url_downloads': True, 'transcription_enabled': True,
    'speech_model': 'small-q8', 'speech_choice': '', 'speech_vad': True, 'speech_device': 'cpu', 'watch_pack_speech': True,
    'speech_setup_version': 0, 'cloudflare_account_id': '', 'workers_subdomain_pending': '',
    'output_roots': [], 'share_output_library': False,
}


def state_root() -> Path:
    # An override supports portable installs and isolated tests; never accepted over MCP.
    p = Path(os.environ.get('VSC_MCP_STATE', str(APP_DIR / 'mcp-state'))).expanduser().resolve()
    p.mkdir(parents=True, exist_ok=True)
    if os.name != 'nt':
        p.chmod(0o700)
    return p


def atomic_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.' + secrets.token_hex(6) + '.tmp')
    try:
        with tmp.open('x', encoding='utf-8') as f:
            if os.name != 'nt':
                os.chmod(tmp, 0o600)
            json.dump(value, f, ensure_ascii=False, indent=2, allow_nan=False)
            f.write('\n')
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding='utf-8-sig'))
    except (OSError, ValueError):
        return default


def config() -> dict:
    value = dict(DEFAULTS)
    raw = read_json(state_root() / 'config.json', {})
    if isinstance(raw, dict):
        value.update({k: v for k, v in raw.items() if k in DEFAULTS})
    ranges = {'workers':(1,4), 'max_pending':(1,100), 'max_video_seconds':(60,604800),
              'media_cache_gb':(1,500), 'download_height':(240,2160),
              'max_auto_full_mb':(16,8192), 'max_auto_full_seconds':(30,7200),
              'range_workers':(1,4), 'cache_idle_days':(1,365)}
    for key, (lo,hi) in ranges.items():
        try:value[key] = max(lo, min(hi, int(value[key])))
        except (TypeError,ValueError,OverflowError):value[key] = DEFAULTS[key]
    for key in ('autostart','quick_enabled','web_enabled','allow_url_downloads','transcription_enabled','share_output_library','watch_pack_speech'):
        if not isinstance(value[key],bool):value[key]=DEFAULTS[key]
    if not isinstance(value['output_roots'],list):value['output_roots']=[]
    value['output_roots']=[str(x) for x in value['output_roots'] if isinstance(x,str)][:20]
    from speech_models import MODELS
    if not isinstance(value['speech_model'],str) or value['speech_model'] not in MODELS:value['speech_model']='small-q8'
    if not isinstance(value['speech_setup_version'],int):value['speech_setup_version']=0
    if value['speech_choice'] not in ('manual','automatic','default','existing'): value['speech_choice']=''
    if not isinstance(value['speech_vad'],bool): value['speech_vad']=True
    if value['speech_device'] not in ('cpu','cuda','vulkan'):value['speech_device']='cpu'
    for key in ('worker_name','worker_url','cloudflare_account_id','workers_subdomain_pending','ai_output_root'):
        if not isinstance(value[key],str):value[key]='' 
    return value


def save_config(changes: dict) -> dict:
    c = config()
    c.update({k: v for k, v in changes.items() if k in DEFAULTS})
    atomic_json(state_root() / 'config.json', c)
    return c


def _dpapi(data: bytes, decrypt: bool = False) -> bytes:
    from ctypes import wintypes
    class Blob(ctypes.Structure):
        _fields_ = [('cbData', wintypes.DWORD), ('pbData', ctypes.POINTER(ctypes.c_ubyte))]
    buf = ctypes.create_string_buffer(data)
    src = Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte)))
    dst = Blob()
    crypt = ctypes.windll.crypt32
    # CRYPTPROTECT_UI_FORBIDDEN; Windows binds the result to this user's logon.
    func = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    if not func(ctypes.byref(src), None, None, None, None, 1, ctypes.byref(dst)):
        raise OSError('Windows could not protect/unprotect the connection secret.')
    try:
        return ctypes.string_at(dst.pbData, dst.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(dst.pbData)


def store_secret(name: str, value: str) -> None:
    if not re.fullmatch(r'[a-z_]{1,32}', name):
        raise ValueError('Invalid secret identifier')
    data = value.encode('utf-8')
    kind = 'dpapi' if os.name == 'nt' else 'private-file'
    if kind == 'dpapi':
        data = _dpapi(data)
    atomic_json(state_root() / (name + '.secret'), {'kind': kind, 'data': base64.b64encode(data).decode()})


def secret(name: str, create: bool = False) -> str:
    if not re.fullmatch(r'[a-z_]{1,32}', name):
        raise ValueError('Invalid secret identifier')
    p = state_root() / (name + '.secret')
    raw = read_json(p)
    if raw:
        data = base64.b64decode(raw['data'])
        if raw['kind'] == 'dpapi':
            if os.name != 'nt':
                raise RuntimeError('This secret belongs to the original Windows account. Reconnect on this PC.')
            data = _dpapi(data, True)
        return data.decode('utf-8')
    if create:
        value = secrets.token_urlsafe(32)
        store_secret(name, value)
        return value
    return ''


def canonical_source(source: str) -> str:
    if not isinstance(source, str) or not source.strip() or len(source) > 4096:
        raise ValueError('Provide a YouTube URL or a video ID from search_video_library.')
    source = source.strip()
    if re.fullmatch(r'v_[0-9a-f]{24}', source):
        return source
    if re.fullmatch(r'[A-Za-z0-9_-]{11}', source):
        return 'https://www.youtube.com/watch?v=' + source
    u = urlparse(source)
    if u.scheme not in ('https', 'http') or u.username or u.password or u.port not in (None, 80, 443):
        raise ValueError('MCP cannot open arbitrary local paths. Share local files in VSC, then use their video_id.')
    host = (u.hostname or '').lower()
    if host in ('youtube.com', 'www.youtube.com', 'm.youtube.com', 'music.youtube.com'):
        ident = (parse_qs(u.query).get('v') or [''])[0] if u.path == '/watch' else ''
        if not ident and u.path.split('/')[1:2] in (['shorts'], ['live'], ['embed']):
            ident = u.path.split('/')[2] if len(u.path.split('/')) > 2 else ''
    elif host == 'youtu.be':
        ident = u.path.strip('/')
    else:
        raise ValueError('Remote URLs are limited to YouTube. Load other media in VSC and explicitly share it.')
    if not re.fullmatch(r'[A-Za-z0-9_-]{11}', ident):
        raise ValueError('Use one video URL, not a playlist, channel, or malformed video ID.')
    return 'https://www.youtube.com/watch?v=' + ident


def media_id(source: str) -> str:
    return 'v_' + hashlib.sha256(source.encode('utf-8')).hexdigest()[:24]


def fingerprint(path: Path) -> str:
    s = path.stat()
    return hashlib.sha256(f'{path.resolve()}\0{s.st_size}\0{s.st_mtime_ns}'.encode()).hexdigest()


def seconds(value) -> float:
    if isinstance(value, bool):
        raise ValueError('A timestamp must be seconds or HH:MM:SS, not a boolean.')
    if isinstance(value, str) and ':' in value:
        fields = value.split(':')
        if len(fields) not in (2, 3):
            raise ValueError('Use SS, MM:SS or HH:MM:SS.')
        nums = [float(x) for x in fields]
        if any(x < 0 for x in nums) or any(x >= 60 for x in nums[1:]):
            raise ValueError('Invalid timestamp.')
        result = sum(x * (60 ** i) for i, x in enumerate(reversed(nums)))
    else:
        result = float(value)
    if not math.isfinite(result) or result < 0 or result > 604800:
        raise ValueError('Timestamp is outside the supported range.')
    return result


def public_error(exc) -> str:
    text = str(exc).strip() or type(exc).__name__
    text = re.sub(r'https?://[^\s"<>]+', '[remote URL]', text)
    text = re.sub(r'(?i)(bearer\s+|token[=:]\s*)\S+', r'\1[redacted]', text)
    for root in (str(APP_ROOT), str(state_root()), str(Path.home())):
        if len(root) > 2:
            text = text.replace(root, '[local]')
    return text[-1200:]


class Catalog:
    def __init__(self):
        self.path = state_root() / 'catalog.sqlite3'
        with self.connect() as c:
            c.executescript('''
            CREATE TABLE IF NOT EXISTS media(id TEXT PRIMARY KEY, source TEXT UNIQUE NOT NULL,
              title TEXT NOT NULL DEFAULT '', path TEXT NOT NULL DEFAULT '', shared INTEGER NOT NULL DEFAULT 0,
              meta TEXT NOT NULL DEFAULT '{}', updated REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS transcripts(video_id TEXT, language TEXT, stamp TEXT,
              data TEXT NOT NULL, updated REAL NOT NULL, PRIMARY KEY(video_id,language));
            CREATE TABLE IF NOT EXISTS frames(id TEXT PRIMARY KEY, video_id TEXT, stamp TEXT,
              at REAL, path TEXT NOT NULL, width INTEGER, height INTEGER, created REAL);
            CREATE TABLE IF NOT EXISTS frame_details(id TEXT PRIMARY KEY, data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY, operation TEXT NOT NULL,
              args TEXT NOT NULL, status TEXT NOT NULL, message TEXT NOT NULL DEFAULT '',
              created REAL NOT NULL, updated REAL NOT NULL, request_key TEXT);
            CREATE INDEX IF NOT EXISTS jobs_created ON jobs(created DESC);
            ''')

    @contextmanager
    def connect(self):
        c = sqlite3.connect(self.path, timeout=20)
        c.row_factory = sqlite3.Row
        c.execute('PRAGMA journal_mode=WAL')
        c.execute('PRAGMA busy_timeout=20000')
        try:
            with c:
                yield c
        finally:
            c.close()

    def get(self, ident: str) -> dict | None:
        with self.connect() as c:
            r = c.execute('SELECT * FROM media WHERE id=?', (ident,)).fetchone()
        if r is None:
            return None
        item = dict(r)
        item['meta'] = json.loads(item['meta'])
        return item

    def upsert(self, source: str, *, title=None, path=None, meta=None, shared=None) -> dict:
        ident = media_id(source)
        with self.connect() as c:
            c.execute('INSERT OR IGNORE INTO media(id,source,updated) VALUES(?,?,?)', (ident, source, time.time()))
            changes = {'updated': time.time()}
            if title is not None: changes['title'] = str(title)
            if path is not None: changes['path'] = str(Path(path).resolve())
            if meta is not None: changes['meta'] = json.dumps(meta, ensure_ascii=False)
            if shared is not None: changes['shared'] = int(bool(shared))
            c.execute('UPDATE media SET ' + ','.join(k + '=?' for k in changes) + ' WHERE id=?',
                      [*changes.values(), ident])
        return self.get(ident)

    def share(self, path: str, *, url: str = '', title: str = '') -> dict:
        p = Path(path).expanduser().resolve(strict=True)
        if not p.is_file() or p.suffix.lower() not in VIDEO_EXTS | AUDIO_EXTS:
            raise ValueError('Only a video or audio file can be shared.')
        source = canonical_source(url) if url else 'local:' + str(p)
        return self.upsert(source, title=title or p.stem, path=p, shared=True)

    def unshare(self, ident: str):
        with self.connect() as c:
            c.execute('UPDATE media SET shared=-1 WHERE id=?', (ident,))

    def allowed(self, item: dict) -> bool:
        if item.get('shared', 0) < 0:
            return False
        if item['source'].startswith('local:'):
            return bool(item['shared'])
        return True

    def resolve(self, source: str) -> dict:
        source = canonical_source(source)
        if source.startswith('v_'):
            item = self.get(source)
            if not item or not self.allowed(item):
                raise ValueError('Video is unknown or no longer shared.')
            return item
        item = self.upsert(source)
        if not self.allowed(item):
            raise PermissionError('This source has been revoked by the owner.')
        return item

    def checked_path(self, item: dict) -> Path:
        if not self.allowed(item) or not item.get('path'):
            raise ValueError('No shared local file is available for this video.')
        p = Path(item['path'])
        # Resolve must still match the exact registered destination, not a changed symlink.
        resolved = p.resolve(strict=True)
        if str(resolved) != str(p) or not resolved.is_file() or resolved.suffix.lower() not in VIDEO_EXTS | AUDIO_EXTS:
            raise ValueError('The shared media file changed location or is no longer a regular video/audio file.')
        if item['source'].startswith('local:') and not item['shared']:
            raise PermissionError('This file is no longer shared.')
        return resolved

    def public(self, item: dict) -> dict:
        m = item.get('meta') or {}
        return {'video_id': item['id'], 'title': item['title'] or m.get('title') or 'Untitled',
                'url': item['source'] if item['source'].startswith('https:') else None,
                'local_file_shared': item['shared'] > 0, 'media_cached': bool(item['path']),
                **{k: (str(m[k])[:6000] if k == 'description' else m[k]) for k in ('duration', 'channel', 'description', 'chapters', 'caption_tracks') if k in m}}

    def library(self, query: str = '', limit: int = 20, offset: int = 0) -> dict:
        with self.connect() as c:
            rows = c.execute("SELECT * FROM media WHERE shared>=0 AND (source NOT LIKE 'local:%' OR shared=1) "
                             "AND (title LIKE ? ESCAPE '\\' OR source LIKE ? ESCAPE '\\') ORDER BY updated DESC LIMIT ? OFFSET ?",
                             (self._like(query), self._like(query), limit + 1, offset)).fetchall()
        items = []
        for r in rows[:limit]:
            d = dict(r); d['meta'] = json.loads(d['meta'])
            public=self.public(d)
            items.append({k:public[k] for k in ('video_id','title','url','local_file_shared','media_cached','duration','channel') if k in public})
        return {'videos': items, 'next_offset': offset + limit if len(rows) > limit else None}

    @staticmethod
    def _like(s):
        return '%' + s.replace('\\','\\\\').replace('%','\\%').replace('_','\\_') + '%'

    def put_transcript(self, ident, language, stamp, data):
        with self.connect() as c:
            c.execute('INSERT OR REPLACE INTO transcripts VALUES(?,?,?,?,?)',
                      (ident, language, stamp, json.dumps(data, ensure_ascii=False), time.time()))

    def get_transcript(self, ident, language, stamp):
        with self.connect() as c:
            r = c.execute('SELECT * FROM transcripts WHERE video_id=? AND language=? AND stamp=?',
                          (ident, language, stamp)).fetchone()
        return json.loads(r['data']) if r else None

    def frame(self, ident: str) -> dict:
        if not re.fullmatch(r'f_[a-f0-9]{32}', ident):
            raise ValueError('Invalid frame ID.')
        with self.connect() as c:
            r = c.execute('SELECT * FROM frames WHERE id=?', (ident,)).fetchone()
            details = c.execute('SELECT data FROM frame_details WHERE id=?',(ident,)).fetchone()
        if not r:
            raise ValueError('Frame does not exist in this library.')
        item = self.get(r['video_id'])
        if not item or not self.allowed(item):
            raise PermissionError('The source of this frame is no longer shared.')
        p = Path(r['path']).resolve(strict=True)
        if not p.is_relative_to((state_root() / 'frames').resolve()) or p.suffix != '.jpg':
            raise PermissionError('Frame is outside the managed frame cache.')
        result=dict(r)
        if details:
            result['decoded_seconds']=json.loads(details['data']).get('decoded_seconds')
        return result
