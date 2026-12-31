"""Local-only, durable coordination for the opt-in browser reconnect helper.

The browser extension uses its own signed-in profile. No browser passwords,
provider cookies, model APIs or generic execution surface are involved here.
An interrupted mutating attempt is never silently repeated.
"""
from __future__ import annotations
import re
import secrets
import threading
import time
from pathlib import Path
from .common import atomic_json, read_json, state_root

PROVIDERS = ('ChatGPT', 'Claude')
STAGES = ('opening', 'removing', 'creating', 'approving', 'verifying')
MESSAGES = {
    'waiting': 'Waiting for an address change.',
    'pending': 'Address changed; waiting for the browser helper.',
    'opening': 'Opening connector settings.',
    'removing': 'Replacing the matching old VSC connector.',
    'creating': 'Adding the new VSC address.',
    'approving': 'Approving this VSC connection.',
    'verifying': 'Waiting for the provider token exchange.',
    'authorized': 'Authorized; waiting for an MCP request.',
    'verified': 'MCP tools discovered.',
    'disabled': 'Automatic reconnection is off.',
    'manual': 'Stopped; review the connector in your browser.',
}

def valid_owner(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-]{24,80}', value):
        raise ValueError('Invalid browser-helper identity.')
    return value


class AutoReconnect:
    def __init__(self, quick, folder=None, clock=time.time):
        self.quick, self.clock = quick, clock
        self.path = Path(folder or state_root() / 'quick-tunnel') / 'auto_reconnect.json'
        self.lock = threading.RLock()
        saved = read_json(self.path, {})
        self.rows = {p: r for p, r in saved.get('providers', {}).items()
                     if p in PROVIDERS and isinstance(r, dict)}
        # A lost browser/service may already have removed or created a connector.
        # Require reconciliation, not another destructive attempt after a restart.
        for row in self.rows.values():
            if row.get('state') == 'running':
                row.update(state='manual', stage='manual', note='Interrupted. Check connector settings before retrying.')
        if self.rows:
            self._save()

    def _save(self):
        atomic_json(self.path, {'version': 1, 'providers': self.rows})

    def _current(self):
        state = self.quick.status()
        return (state.get('endpoint', '') if state.get('state') in ('ready', 'connected') else ''), state

    def _refresh(self):
        endpoint, current = self._current()
        changed = False
        for provider, row in self.rows.items():
            if not row.get('enabled'):
                continue
            observed = current.get('services', {}).get(provider, {})
            if row.get('state') == 'running' and endpoint and endpoint != row.get('target'):
                row.update(state='manual', stage='manual', note='Tunnel changed during reconnection. Check connector settings before retrying.')
                changed = True
            if row.get('state') == 'running' and self.clock() > row.get('deadline', 0):
                row.update(state='manual', stage='manual', note='Browser attempt expired. Check connector settings before retrying.')
                changed = True
            # Reconcile real OAuth activity even when the browser reply was lost.
            fresh = observed.get('token_received_at', 0) >= row.get('started_at', float('inf'))
            if (row.get('state') in ('running', 'verifying', 'manual') and endpoint == row.get('target')
                    and observed.get('authorized') and fresh):
                stage = 'verified' if observed.get('tools_discovered_at') else 'authorized'
                row.update(state='waiting', stage=stage, endpoint=endpoint, note=MESSAGES[stage], at=self.clock())
                changed = True
            if row.get('state') == 'waiting' and endpoint and endpoint != row.get('endpoint'):
                row.update(state='pending', stage='pending', target=endpoint, note=MESSAGES['pending'], at=self.clock())
                changed = True
            if row.get('state') == 'pending' and endpoint and endpoint != row.get('target'):
                row.update(target=endpoint, at=self.clock())
                changed = True
        if changed:
            self._save()
        return endpoint, current

    def ready(self, origin):
        # Called outside the tunnel's lock. Polling is also authoritative, so a
        # temporarily unavailable extension cannot cause a lost readiness event.
        with self.lock:
            self._refresh()

    def status(self, owner=None):
        with self.lock:
            endpoint, _ = self._refresh()
            providers = {}
            for provider in PROVIDERS:
                row = self.rows.get(provider, {})
                mine = owner is not None and row.get('owner') == owner
                providers[provider] = {
                    'enabled': bool(row.get('enabled')), 'this_browser': mine,
                    'state': row.get('state', 'disabled'), 'stage': row.get('stage', 'disabled'),
                    'message': row.get('note', MESSAGES['disabled']),
                    'at': row.get('at'),
                }
                if mine:
                    providers[provider].update(endpoint=row.get('endpoint', ''), target=row.get('target', ''))
            return {'endpoint': endpoint, 'providers': providers}

    def configure(self, owner, provider, enabled):
        valid_owner(owner)
        if provider not in PROVIDERS or type(enabled) is not bool:
            raise ValueError('Choose ChatGPT or Claude and an explicit enabled setting.')
        with self.lock:
            endpoint, current = self._refresh()
            row = self.rows.get(provider, {})
            if row.get('enabled') and row.get('owner') != owner:
                raise ValueError('Auto-reconnect is enabled in another browser profile. Disable it there or in VSC first.')
            if not enabled:
                self.rows[provider] = {**row, 'enabled': False, 'state': 'disabled', 'stage': 'disabled',
                                      'note': MESSAGES['disabled'], 'at': self.clock()}
            elif not row.get('enabled'):
                if not endpoint or not current.get('services', {}).get(provider, {}).get('authorized'):
                    raise ValueError('Connect '+provider+' to the current Quick Tunnel once, then enable automatic reconnection.')
                self.rows[provider] = {'enabled': True, 'owner': owner, 'endpoint': endpoint,
                    'state': 'waiting', 'stage': 'waiting', 'note': MESSAGES['waiting'], 'at': self.clock()}
            self._save()
            return self.status(owner)

    def disable_all(self):
        with self.lock:
            for row in self.rows.values():
                row.update(enabled=False, state='disabled', stage='disabled', note=MESSAGES['disabled'], at=self.clock())
            self._save()
            return self.status()

    def claim(self, owner, provider):
        valid_owner(owner)
        with self.lock:
            endpoint, _ = self._refresh()
            row = self.rows.get(provider, {})
            if not row.get('enabled') or row.get('owner') != owner or row.get('state') != 'pending' or not endpoint:
                return {'claimed': False}
            # The extension must preflight public health before issuing any mutation.
            run_id = secrets.token_urlsafe(24)
            row.update(state='running', stage='opening', run_id=run_id, target=endpoint,
                       started_at=self.clock(), deadline=self.clock()+240, at=self.clock(), note=MESSAGES['opening'])
            self._save()
            return {'claimed': True, 'run_id': run_id, 'provider': provider, 'endpoint': endpoint,
                    'previous_endpoint': row['endpoint'], 'started_at': row['started_at'],
                    'connection_id': getattr(self.quick.gateway, 'connection_id', None)}

    def check(self, owner, provider, run_id, stage=None):
        valid_owner(owner)
        with self.lock:
            endpoint, _ = self._refresh()
            row = self.rows.get(provider, {})
            if (not row.get('enabled') or row.get('owner') != owner or row.get('run_id') != run_id
                    or row.get('state') not in ('running', 'verifying', 'waiting')
                    or not endpoint or endpoint != row.get('target')):
                raise ValueError('Reconnection is no longer active for this browser and address.')
            if stage is not None:
                if stage not in STAGES:
                    raise ValueError('Unknown reconnection stage.')
                if row.get('state') == 'waiting':
                    return {'active': False, 'confirmed': True, 'endpoint': endpoint}
                row.update(stage=stage, note=MESSAGES[stage], at=self.clock())
                if stage == 'verifying':
                    row['state'] = 'verifying'
                self._save()
            return {'active': row.get('state') != 'waiting', 'confirmed': row.get('state') == 'waiting', 'endpoint': endpoint}

    def failed(self, owner, provider, run_id, reason='manual'):
        valid_owner(owner)
        notes = {
            'manual': 'Stopped; review the connector in your browser.',
            'changed': 'Tunnel changed. Check connector settings before retrying.',
            'permission': 'Enable browser access for automatic reconnection.',
            'interrupted': 'Browser attempt interrupted. Check connector settings before retrying.',
            'unverified': 'Approval sent; provider token exchange not confirmed. Check the provider setup page.',
            'unreachable': 'New tunnel could not be reached; the old connector was not changed.',
        }
        if reason not in notes:
            raise ValueError('Unknown reconnection failure.')
        with self.lock:
            self._refresh()
            row = self.rows.get(provider, {})
            if row.get('owner') == owner and row.get('run_id') == run_id and row.get('enabled'):
                if row.get('state') != 'waiting':
                    row.update(state='manual', stage='manual', note=notes[reason], at=self.clock())
                    self._save()
            return self.status(owner)

    def dispatch(self, data):
        owner = valid_owner(data.get('owner'))
        op = data.get('operation')
        fields = {'action','operation','owner'}
        extra = {'status': set(), 'configure': {'provider','enabled'}, 'claim': {'provider'},
                 'check': {'provider','run_id','stage'}, 'failed': {'provider','run_id','reason'}}
        if op not in extra or set(data)-fields-extra[op]:
            raise ValueError('Unsupported reconnect operation or fields.')
        if op == 'status': return self.status(owner)
        if op == 'configure': return self.configure(owner, data.get('provider'), data.get('enabled'))
        if op == 'claim': return self.claim(owner, data.get('provider'))
        if op == 'check': return self.check(owner, data.get('provider'), data.get('run_id'), data.get('stage'))
        return self.failed(owner, data.get('provider'), data.get('run_id'), data.get('reason', 'manual'))
