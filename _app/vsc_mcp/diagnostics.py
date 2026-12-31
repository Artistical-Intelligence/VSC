"""Owner-only connection checks with explicit evidence stages."""
from __future__ import annotations
import json
import time
import urllib.request
from . import BUILD
from .common import config, secret, public_error


def describe(events, now=None):
    now = time.time() if now is None else now
    if not events.get('authorized'):
        if events.get('token_received_at'): return 'Authorization expired; reconnect'
        return 'Not authorized' if not events.get('approved_at') else 'Approval received; awaiting token exchange'
    for key, label in [('last_tool_at', 'Tool call succeeded'), ('tools_discovered_at', 'Tools discovered'),
                       ('initialized_at', 'MCP initialized')]:
        if events.get(key):
            seconds = max(0, int(now-events[key]))
            age = 'just now' if seconds < 10 else str(seconds)+'s ago' if seconds < 120 else str(seconds//60)+'m ago'
            return label+' · '+age
    return 'Authorized; awaiting MCP request'


def snapshot(server, check_public=False):
    quick = server.quick.status()
    stable = server.bridge.status() if server.bridge else {'state': 'off'}
    result = {'build': BUILD, 'quick': quick.get('state', 'off'), 'stable': stable.get('state', 'off'),
              'routes': {}, 'checked_at': time.time()}
    for route, state in [('quick', quick), ('stable', stable)]:
        services = state.get('services', {})
        item = {'state': state.get('state', 'off'), 'reachable': None,
                'services': {p: {**services.get(p, {}), 'summary': describe(services.get(p, {}))}
                             for p in ('ChatGPT', 'Claude')}}
        if check_public and route == 'quick' and state.get('endpoint') and getattr(server.quick.gateway, 'connection_id', None):
            # No credentials and no redirects. A matching instance ID prevents a stale
            # tunnel or different server being reported as this installation.
            class NoRedirect(urllib.request.HTTPRedirectHandler):
                def redirect_request(self, *args, **kwargs): return None
            try:
                url = state['endpoint'].removesuffix('/mcp')+'/health'
                with urllib.request.build_opener(NoRedirect()).open(url, timeout=7) as r:
                    data = json.loads(r.read(16384))
                item['reachable'] = data.get('connection_id') == server.quick.gateway.connection_id
                if not item['reachable']: item['error'] = 'Endpoint belongs to a different VSC instance.'
            except Exception as exc:
                item['reachable'] = False; item['error'] = public_error(exc)
        if check_public and route == 'stable' and state.get('state') == 'connected':
            from .relay import device_request
            try:
                data = device_request(config()['worker_url'], secret('device_key'), '/device/status')
                item['reachable'] = bool(data.get('connected'))
                for p in ('ChatGPT', 'Claude'):
                    events = data.get('services', {}).get(p, {})
                    item['services'][p] = {**events, 'summary': describe(events)}
                if 'services' not in data: item['note'] = 'Update the deployed bridge to enable provider checks.'
            except Exception as exc:
                item['reachable'] = False; item['error'] = public_error(exc)
        result['routes'][route] = item
    server.connection_diagnostics = result
    return result
