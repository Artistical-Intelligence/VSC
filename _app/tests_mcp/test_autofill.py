"""Connection helper backend tests. No cloud calls or browser credentials."""
import base64
import io
import json
from pathlib import Path
import secrets
import struct
import sys
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest
APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))
from vsc_mcp import autofill
from vsc_mcp.autofill_identity import EXTENSION_ID, HOST_NAME
from vsc_mcp.common import save_config, config
from vsc_mcp.quick_connect import Auth, HTTPError, digest
from vsc_mcp.providers import PROVIDERS

@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv('VSC_MCP_STATE', str(tmp_path / 'state'))
    save_config({'autostart':False, 'quick_enabled':False})

@pytest.fixture
def server():
    a=Auth();a.activate('https://vsc-fixture.trycloudflare.com')
    quick=SimpleNamespace(status=lambda:{'state':'ready','endpoint':a.origin+'/mcp'},gateway=SimpleNamespace(auth=a))
    return SimpleNamespace(quick=quick,bridge=None)

def flow(server, provider='ChatGPT'):
    a=server.quick.gateway.auth
    callback='https://chatgpt.com/connector/oauth/fixture' if provider=='ChatGPT' else 'https://claude.ai/api/mcp/auth_callback'
    c=a.register({'redirect_uris':[callback]})
    p={'client_id':c['client_id'],'redirect_uri':callback,'response_type':'code','code_challenge_method':'S256',
       'code_challenge':digest(secrets.token_urlsafe(40))}
    ident,_=a.begin(p)
    return a.origin+'/authorize?'+urlencode(p),ident


def test_identity_matches_public_key():
    assert autofill.extension_id()==EXTENSION_ID
    m=json.loads((autofill.EXTENSION_DIR/'manifest.json').read_text())
    assert set(m['permissions'])=={'activeTab','scripting','nativeMessaging','storage','alarms'}
    assert not any(k in m for k in ('host_permissions','content_scripts','externally_connectable'))
    assert m['optional_host_permissions']==['https://*.trycloudflare.com/*','https://*.workers.dev/*','https://chatgpt.com/*','https://claude.ai/*']
    assert m['background']=={'service_worker':'background.js'}


def test_provider_link_corrected():
    assert PROVIDERS['Claude']['url']=='https://claude.ai/new?modal=add-custom-connector#customize/connectors'
    assert 'Server URL' in PROVIDERS['ChatGPT']['steps']
    assert 'MCP server URL' in PROVIDERS['Claude']['steps']

@pytest.mark.parametrize('provider',['ChatGPT','Claude'])
def test_live_details_only(server,provider):
    d=autofill.details(server,'quick',provider)
    assert d['provider']==provider and d['endpoint'].endswith('/mcp') and d['authentication']=='OAuth'
    assert d['acknowledge_risk'] is True
    assert not {'token','device_key','local_token','pairing_code','jobs','port'} & d.keys()


def test_not_ready_does_not_start_tunnel(server):
    server.quick.status=lambda:{'state':'starting','endpoint':''}
    with pytest.raises(ValueError,match='Start Quick'):autofill.details(server,'quick','ChatGPT')

@pytest.mark.parametrize('value',['http://a/mcp','https://a/mcp?x=y','https://a:443/mcp','https://u:p@a/mcp','https://a/mcp#x',None,'https://a/'])
def test_bad_endpoint(value):
    with pytest.raises(ValueError):autofill.endpoint_origin(value)

@pytest.mark.parametrize('provider',['ChatGPT','Claude'])
def test_pairing_bound_to_current_live_flow(server,provider):
    url,f=flow(server,provider)
    result=autofill.pair(server,'quick',provider,url,f)
    assert result['flow']==f and result['approval_required'] and result['expires_in']==600
    target=server.quick.gateway.auth.approve({'flow':f,'pairing_code':result['pairing_code']})
    assert target.startswith('https://chatgpt.com' if provider=='ChatGPT' else 'https://claude.ai')
    with pytest.raises(ValueError):autofill.pair(server,'quick',provider,url,f)


def test_code_cannot_approve_other_flow(server):
    url,f=flow(server);_,other=flow(server)
    result=autofill.pair(server,'quick','ChatGPT',url,f)
    with pytest.raises(HTTPError,match='different authorization'):
        server.quick.gateway.auth.approve({'flow':other,'pairing_code':result['pairing_code']})
    assert server.quick.gateway.auth.approve({'flow':f,'pairing_code':result['pairing_code']})

@pytest.mark.parametrize('mutation',['origin','path','provider','client','flow','duplicate','port','fragment'])
def test_pair_rejects_mismatch(server,mutation):
    url,f=flow(server);provider='ChatGPT'
    if mutation=='origin':url=url.replace('vsc-fixture.trycloudflare.com','vsc-other.trycloudflare.com')
    if mutation=='path':url=url.replace('/authorize?','/other?')
    if mutation=='provider':provider='Claude'
    if mutation=='client':url=url.replace('client_id=','client_id=wrong')
    if mutation=='flow':f='x'*32
    if mutation=='duplicate':url+='&client_id=again'
    if mutation=='port':url=url.replace('.com/','.com:443/')
    if mutation=='fragment':url+='#foo'
    with pytest.raises(ValueError):autofill.pair(server,'quick',provider,url,f)


def test_old_tunnel_page_rejected(server):
    url,f=flow(server)
    server.quick.gateway.auth.activate('https://vsc-new.trycloudflare.com')
    server.quick.status=lambda:{'state':'ready','endpoint':'https://vsc-new.trycloudflare.com/mcp'}
    with pytest.raises(ValueError,match='not the current'):autofill.pair(server,'quick','ChatGPT',url,f)


def test_stable_requires_matching_connected_origin(server):
    save_config({'web_enabled':True,'worker_url':'https://vsc.test.workers.dev'})
    server.bridge=SimpleNamespace(status=lambda:{'state':'connected','origin':'https://vsc.test.workers.dev'})
    assert autofill.details(server,'stable','Claude')['endpoint']=='https://vsc.test.workers.dev/mcp'
    server.bridge=SimpleNamespace(status=lambda:{'state':'connected','origin':'https://wrong.test.workers.dev'})
    with pytest.raises(ValueError,match='changed'):autofill.details(server,'stable','Claude')


def test_stable_old_worker_not_reported_as_secure(server,monkeypatch):
    from vsc_mcp import relay
    save_config({'web_enabled':True,'worker_url':'https://vsc.test.workers.dev'})
    server.bridge=SimpleNamespace(status=lambda:{'state':'connected','origin':'https://vsc.test.workers.dev'})
    monkeypatch.setattr(relay,'device_request',lambda *a:{'expires_in':600})
    url='https://vsc.test.workers.dev/authorize?redirect_uri=https%3A%2F%2Fclaude.ai%2Fapi%2Fmcp%2Fauth_callback&client_id=abc'
    with pytest.raises(ValueError,match='Update Cloudflare Stable'):autofill.pair(server,'stable','Claude',url,'x'*32)


def test_narrow_native_operations(server):
    def request(path,data):
        assert path=='/admin'
        return autofill.admin_action(server,data)
    d=autofill.native_dispatch({'op':'details','route':'quick','provider':'ChatGPT'},request)
    assert d['name']=='Video Screenshot Compiler'
    for message in ({'op':'shutdown'},{'op':'details','route':'quick','provider':'ChatGPT','action':'shutdown'},
                    {'op':'pair','route':'quick','provider':'ChatGPT','shell':'bad'},{'op':'status','extra':1},[]):
        with pytest.raises(ValueError):autofill.native_dispatch(message,request)


def wire(value):
    data=json.dumps(value).encode();return struct.pack('=I',len(data))+data

def unpack(value):
    n=struct.unpack('=I',value[:4])[0];return json.loads(value[4:4+n])


def test_native_binary_protocol_and_valid_origin():
    inp=io.BytesIO(wire({'op':'status'}));out=io.BytesIO()
    code=autofill.native_main(['chrome-extension://'+EXTENSION_ID+'/'],inp,out,
                             lambda *a:{'build':'test','quick':{'state':'ready'},'web':{'state':'off'},'secret':'not returned'})
    assert code==0
    answer=unpack(out.getvalue());assert answer['ok'] and answer['value']['build']=='test'
    assert b'not returned' not in out.getvalue()

@pytest.mark.parametrize('argv',[[],['https://chatgpt.com'],['chrome-extension://'+'a'*32+'/']])
def test_invalid_origin_does_not_invoke_native(argv):
    out=io.BytesIO()
    assert autofill.native_main(argv,io.BytesIO(wire({'op':'status'})),out,lambda *a:pytest.fail('must not call'))==2
    assert out.getvalue()==b''

@pytest.mark.parametrize('raw',[b'\x01',struct.pack('=I',0),struct.pack('=I',100000000),struct.pack('=I',4)+b'{}'])
def test_malformed_native_messages_bounded(raw):
    assert autofill.native_main(['chrome-extension://'+EXTENSION_ID+'/'],io.BytesIO(raw),io.BytesIO())==2


def test_native_protocol_continues_after_bad_request():
    out=io.BytesIO()
    autofill.native_main(['chrome-extension://'+EXTENSION_ID+'/'],io.BytesIO(wire({'op':'bad'})+wire({'op':'status'})),out,
                        lambda *a:{'build':'test'})
    first=unpack(out.getvalue());assert not first['ok']
    start=4+struct.unpack('=I',out.getvalue()[:4])[0]
    assert unpack(out.getvalue()[start:])['ok']


def test_register_uses_user_paths_and_fixed_origin(tmp_path,monkeypatch):
    if sys.platform=='win32':pytest.skip('Linux/macOS registration fixture')
    monkeypatch.setattr(Path,'home',lambda:tmp_path/'home')
    app=tmp_path/'app with spaces'/'_app';app.mkdir(parents=True)
    monkeypatch.setattr(autofill,'APP_DIR',app)
    result=autofill.register_native_host()
    assert result['extension_id']==EXTENSION_ID
    manifest=json.loads((app/'browser-helper/native'/f'{HOST_NAME}.json').read_text())
    assert manifest['allowed_origins']==['chrome-extension://'+EXTENSION_ID+'/']
    assert Path(manifest['path']).is_file()
    assert '"$@"' in Path(manifest['path']).read_text()
    assert list((tmp_path/'home').rglob(HOST_NAME+'.json'))


def test_admin_actions_not_exposed_as_mcp(server):
    from vsc_mcp.schema import BY_NAME
    assert 'helper_pair' not in BY_NAME and 'helper_details' not in BY_NAME
    with pytest.raises(ValueError):autofill.admin_action(server,{'action':'helper_details','route':'quick','provider':'ChatGPT','execute':'anything'})


def test_real_native_process_to_authenticated_service(tmp_path,monkeypatch):
    """Actual binary stdio and HTTP to a real local service, without a public tunnel."""
    import subprocess,threading
    from vsc_mcp.service import AppServer
    from vsc_mcp.common import atomic_json,state_root
    service=AppServer()
    a=Auth();a.activate('https://vsc-fixture.trycloudflare.com')
    service.quick=SimpleNamespace(status=lambda:{'state':'ready','endpoint':a.origin+'/mcp'},gateway=SimpleNamespace(auth=a))
    atomic_json(state_root()/'server.json',{'port':service.port})
    thread=threading.Thread(target=service.serve_forever,daemon=True);thread.start()
    try:
        url,f=flow(service,'Claude')
        requests=[{'op':'status'},{'op':'details','route':'quick','provider':'Claude'},
                  {'op':'pair','route':'quick','provider':'Claude','page_url':url,'flow':f}]
        p=subprocess.run([sys.executable,str(APP/'vsc_autofill_host.py'),'chrome-extension://'+EXTENSION_ID+'/'],
                         input=b''.join(wire(r) for r in requests),capture_output=True,timeout=10)
        assert p.returncode==0 and p.stderr==b''
        raw=p.stdout;results=[]
        while raw:
            n=struct.unpack('=I',raw[:4])[0];results.append(json.loads(raw[4:4+n]));raw=raw[4+n:]
        assert len(results)==3 and all(x['ok'] for x in results)
        assert results[1]['value']['provider']=='Claude'
        assert a.approve({'flow':f,'pairing_code':results[2]['value']['pairing_code']}).startswith('https://claude.ai/')
    finally:
        service.shutdown();service.server_close();service.jobs.close();thread.join(3)
