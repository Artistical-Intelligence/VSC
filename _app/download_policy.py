"""Pick a transport from ordinary full downloads. No media identifiers or URLs."""
from __future__ import annotations

from contextlib import closing
import json
import math
from pathlib import Path
import sqlite3
import time

ARIA = 'vsc_aria2'
OMM = 'omm_style'
LIMITS = {ARIA: 16, OMM: 4}
LABELS = {ARIA: 'aria2', OMM: 'OMM'}
WEEK = 7 * 86400
MARGIN = 1.15
REVISIT = 12


def bucket(fmt):
    size = int(fmt.get('filesize') or fmt.get('filesize_approx') or 0)
    if size <= 0:
        return 'unknown'
    if size < 32 * 1024**2:
        return 'small'
    return 'medium' if size < 128 * 1024**2 else 'large'


def other(method):
    return OMM if method == ARIA else ARIA


def choose(state, initial=ARIA):
    """Two initial jobs use different engines. Subsequent jobs favor a stable winner."""
    current = state.get('preferred', initial)
    alternative = other(current)
    active = state.get(current, {})
    spare = state.get(alternative, {})
    if active.get('cooldown', 0):
        return alternative
    if spare.get('cooldown', 0):
        return current
    if not active.get('rate'):
        return current
    if not spare.get('rate') or spare.get('idle', 0) >= REVISIT:
        return alternative
    return current


def observe(state, method, rate, failed=()):
    """Update a moving average only for a complete, validated transfer."""
    if method not in LIMITS or not math.isfinite(rate) or rate <= 0:
        raise ValueError('Invalid transfer rate')
    row = state.setdefault(method, {})
    prev = row.get('rate', rate)
    row.update(rate=0.6 * prev + 0.4 * rate, idle=0, cooldown=0)
    alt = other(method)
    spare = state.setdefault(alt, {})
    spare['idle'] = min(REVISIT, spare.get('idle', 0) + 1)
    spare['cooldown'] = max(0, spare.get('cooldown', 0) - 1)
    winner = state.get('preferred', method)
    challenger = other(winner)
    if state[challenger].get('rate', 0) > state[winner].get('rate', 0) * MARGIN:
        winner = challenger
    state['preferred'] = winner
    # A major slowdown warrants trying the other path on the next requested file.
    if rate < 0.5 * prev:
        spare['idle'] = REVISIT
    for loser in failed:
        # Only penalize an engine when another path actually delivered the video.
        state[loser] = {'cooldown': 3}
        state['preferred'] = method
    return state


def _read(db, group, now):
    row = db.execute('SELECT updated, stats FROM speeds WHERE size_class=?', (group,)).fetchone()
    if row and 0 <= now - row[0] < WEEK:
        data = json.loads(row[1])
        if not isinstance(data, dict) or data.get('preferred') not in LIMITS:
            return {}
        for method in LIMITS:
            detail = data.get(method, {})
            if not isinstance(detail, dict):
                return {}
            for key in ('rate', 'cooldown', 'idle'):
                val = detail.get(key, 0)
                if not isinstance(val, (int, float)) or not math.isfinite(val) or val < 0:
                    return {}
        return data
    return {}


def read(path, fmt):
    """Private to this installation, shared between desktop and local service."""
    if not Path(path).is_file():
        return {}
    try:
        with closing(sqlite3.connect(path, timeout=0.25)) as db:
            return _read(db, bucket(fmt), time.time())
    except (ValueError, TypeError, sqlite3.Error):
        return {}


def record(path, fmt, method, rate, failed=()):
    # The desktop and MCP service may finish jobs concurrently. Serialize updates.
    with closing(sqlite3.connect(path, timeout=1)) as db, db:
        db.execute('CREATE TABLE IF NOT EXISTS speeds (size_class TEXT PRIMARY KEY, updated REAL, stats TEXT)')
        db.execute('BEGIN IMMEDIATE')
        now = time.time()
        group = bucket(fmt)
        stats = observe(_read(db, group, now), method, rate, failed)
        db.execute('INSERT OR REPLACE INTO speeds VALUES (?,?,?)', (group, now, json.dumps(stats)))


class Activity:
    """Observe direct transfers even if a child stops emitting console output."""

    def __init__(self, folder, timeout=60):
        self.folder = Path(folder)
        self.timeout = timeout
        self.files = ()
        self.next_check = 0
        self.touch()

    def touch(self):
        self.last = time.monotonic()

    def check(self):
        now = time.monotonic()
        if now < self.next_check:
            return
        self.next_check = now + 1
        try:
            # An OMM file can be preallocated. Check writes as well as size,
            # ignoring aria2 bookkeeping, which can change during a stall.
            files = []
            for path in self.folder.glob('*.part'):
                stat = path.stat()
                files.append((path.name, stat.st_size, stat.st_mtime_ns))
            files = tuple(sorted(files))
        except OSError:
            files = self.files
        if files != self.files:
            self.files = files
            self.touch()
        if now - self.last >= self.timeout:
            raise TimeoutError('The transfer stopped making progress.')
