"""Provider-neutral OAuth and the supported connection routes; no external services."""
import base64
import json
from pathlib import Path
import secrets
import sys
from urllib.parse import parse_qs, urlsplit
import pytest
APP=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(APP))
from vsc_mcp.common import save_config
from vsc_mcp.providers import safe_redirect, provider_for_redirect, CONNECTION_OPTIONS
from vsc_mcp.quick_connect import Auth, HTTPError, digest, Gateway

@pytest.fixture(autouse=True)
def isolated(tmp_path,monkeypatch):
    monkeypatch.setenv('VSC_MCP_STATE',str(tmp_path/'state'))
    save_config({'autostart':False,'quick_enabled':False})

@pytest.mark.parametrize('host',['claude.ai','claude.com'])
def test_claude_callback_allowed(host):
    callback=f'https://{host}/api/mcp/auth_callback'
    assert safe_redirect(callback) and provider_for_redirect(callback)=='Claude'

@pytest.mark.parametrize('callback',[
 'https://claude.ai.evil.test/api/mcp/auth_callback',
 'https://claude.ai@evil.test/api/mcp/auth_callback',
 'https://claude.ai/api/mcp/auth_callback?redirect=https://evil.test',
 'https://claude.ai/api/mcp/auth_callback#x',
 'https://claude.ai/api/mcp/auth_callback/',
 'http://claude.ai/api/mcp/auth_callback',
 'https://claude.ai/other',
 'https://claude.ai:443/api/mcp/auth_callback',None,12,
])
def test_claude_callback_rejects_lookalikes(callback):
    assert not safe_redirect(callback)

def grant(auth,callback,method='none'):
    c=auth.register({'redirect_uris':[callback],'token_endpoint_auth_method':method})
    v=secrets.token_urlsafe(40)
    flow,client=auth.begin({'client_id':c['client_id'],'redirect_uri':callback,'response_type':'code',
        'code_challenge_method':'S256','code_challenge':digest(v),'scope':'video.read offline_access'})
    loc=auth.approve({'flow':flow,'pairing_code':auth.pairing()['code']})
    code=parse_qs(urlsplit(loc).query)['code'][0]
    params={'grant_type':'authorization_code','client_id':c['client_id'],'redirect_uri':callback,'code':code,'code_verifier':v}
    header=''
    if method=='client_secret_post':params['client_secret']=c['client_secret']
    if method=='client_secret_basic':header='Basic '+base64.b64encode((c['client_id']+':'+c['client_secret']).encode()).decode()
    t=auth.exchange(params,header)
    return c,t

@pytest.mark.parametrize('host',['claude.ai','claude.com','chatgpt.com'])
@pytest.mark.parametrize('method',['none','client_secret_post','client_secret_basic'])
def test_all_provider_pkce_flows(host,method):
    callback=f'https://{host}'+('/connector/oauth/example_123' if host=='chatgpt.com' else '/api/mcp/auth_callback')
    a=Auth();a.activate('https://vsc-test.trycloudflare.com')
    c,t=grant(a,callback,method)
    assert a.check('Bearer '+t['access_token'])['client_id']==c['client_id']
    a.revoke()
    with pytest.raises(HTTPError):a.check('Bearer '+t['access_token'])

def test_separate_clients_share_service_not_grants():
    a=Auth();a.activate('https://vsc-test.trycloudflare.com')
    chat,ct=grant(a,'https://chatgpt.com/connector/oauth/abc')
    claude,at=grant(a,'https://claude.ai/api/mcp/auth_callback')
    assert chat['client_id']!=claude['client_id'] and ct['access_token']!=at['access_token']
    with pytest.raises(HTTPError):
        a.exchange({'grant_type':'refresh_token','client_id':chat['client_id'],'refresh_token':at['refresh_token']})
    assert a.check('Bearer '+at['access_token'])['client_id']==claude['client_id']

def test_origin_bound_auth_restart_and_revoke():
    origin='https://video.example.com'
    a=Auth(allowed_origin=origin,persistent_name='test_oauth');a.activate(origin)
    c,t=grant(a,'https://claude.ai/api/mcp/auth_callback')
    b=Auth(allowed_origin=origin,persistent_name='test_oauth');b.activate(origin)
    assert b.check('Bearer '+t['access_token'])['client_id']==c['client_id']
    b.revoke()
    d=Auth(allowed_origin=origin,persistent_name='test_oauth');d.activate(origin)
    with pytest.raises(HTTPError):d.check('Bearer '+t['access_token'])

def test_origin_bound_auth_cannot_change_origin():
    a=Auth(allowed_origin='https://video.example.com');a.activate('https://video.example.com')
    with pytest.raises(ValueError):a.activate('https://evil.example.com')

def test_connection_options_disclose_desktop_and_both_cloud_clients():
    assert [x[0] for x in CONNECTION_OPTIONS] == ['Local MCP', 'Quick Tunnel', 'Cloudflare Stable']
    assert 'Does not connect ordinary browser chats' in CONNECTION_OPTIONS[0][2]
    assert 'no account' in CONNECTION_OPTIONS[1][2]
    assert 'Temporary address' in CONNECTION_OPTIONS[1][2]
    for option in CONNECTION_OPTIONS[1:]:
        assert 'ChatGPT' in option[2] and 'Claude' in option[2]

@pytest.mark.parametrize('callback',['https://claude.ai/api/mcp/auth_callback','https://claude.com/api/mcp/auth_callback'])
def test_claude_authenticated_http_tool_discovery(callback):
    import threading, urllib.request, urllib.error
    from vsc_mcp.common import Catalog
    from vsc_mcp.service import Jobs,Rpc
    jobs=Jobs(Catalog());g=Gateway(Rpc(jobs));origin='https://vsc-test.trycloudflare.com';g.auth.activate(origin)
    thread=threading.Thread(target=g.serve_forever,daemon=True);thread.start()
    try:
        c,t=grant(g.auth,callback)
        data=json.dumps({'jsonrpc':'2.0','id':1,'method':'tools/list'}).encode()
        req=urllib.request.Request(f'http://127.0.0.1:{g.server_port}/mcp',data=data,headers={
            'Host':urlsplit(origin).netloc,'Content-Type':'application/json','Authorization':'Bearer '+t['access_token'],
            'Origin':'https://'+urlsplit(callback).netloc})
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req,timeout=5) as result:
            tools=json.load(result)['result']['tools']
        assert any(tool['name']=='search_video_library' for tool in tools)
        g.auth.revoke()
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req,timeout=5)
        assert exc.value.code==401
    finally:g.shutdown();g.server_close();thread.join(timeout=2);jobs.close()


def test_legacy_connection_flags_cannot_enable_any_removed_transport():
    from vsc_mcp.common import atomic_json, config, read_json, state_root
    old = state_root() / 'config.json'
    atomic_json(old, {'ssh_enabled': True, 'quick_enabled': False, 'web_enabled': False,
                      'autostart': False, 'speech_model': 'medium'})
    profile = state_root() / 'ssh-tunnel' / 'profile.json'
    atomic_json(profile, {'host': 'saved.example.test', 'key_file': 'user-key'})
    before = profile.read_bytes()
    c = config()
    assert 'ssh_enabled' not in c
    assert not c['quick_enabled'] and not c['web_enabled']
    assert c['speech_model'] == 'medium'
    save_config({'browser_provider': 'Claude', 'ssh_enabled': True})
    saved = read_json(old)
    assert 'ssh_enabled' not in saved
    assert saved['speech_model'] == 'medium'
    assert saved['browser_provider'] == 'Claude'
    assert not saved['quick_enabled'] and not saved['web_enabled']
    assert profile.read_bytes() == before


@pytest.mark.parametrize('name', ['SSHConnection', 'build_command', 'save_profile',
                                 'scan_host_keys', 'server_template', 'endpoint_ready'])
def test_old_module_is_an_inert_overwrite_marker(name):
    import vsc_mcp.ssh_connect as retired
    assert retired.REMOVED is True
    with pytest.raises(AttributeError, match='removed'):
        getattr(retired, name)


@pytest.mark.parametrize('action', ['ssh_start', 'ssh_stop', 'ssh_pair', 'ssh_revoke'])
def test_service_rejects_removed_transport_actions(action):
    from vsc_mcp.service import AppServer
    server = AppServer()
    try:
        assert not hasattr(server, 'ssh')
        state = server.admin({'action': 'status'})
        assert 'quick' in state and 'web' in state and 'ssh' not in state
        with pytest.raises(ValueError, match='Unknown local admin action'):
            server.admin({'action': action})
    finally:
        server.quick.stop()
        server.jobs.close()
        server.server_close()


def test_runtime_does_not_import_retired_transport():
    import ast
    for file in ['gui.py', 'service.py', 'common.py', 'providers.py']:
        source = (APP / 'vsc_mcp' / file).read_text(encoding='utf-8')
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                assert node.module != 'ssh_connect'
        assert 'ssh_enabled' not in source


def test_build_identifiers_match():
    import re
    from vsc_mcp import BUILD
    source = (APP / 'video_screenshot_compiler.py').read_text(encoding='utf-8')
    assert re.search(r'APP_BUILD = "([^"]+)"', source).group(1) == BUILD
    assert ('Build: ' + BUILD) in (APP.parent / 'README.txt').read_text(encoding='utf-8')
