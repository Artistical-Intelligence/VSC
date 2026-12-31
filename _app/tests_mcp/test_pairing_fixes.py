"""Regressions for browser-origin handling, duplicate controls and service evidence."""
import http.client
import json
from pathlib import Path
import shutil
import sys
import threading
import time
from types import SimpleNamespace
from urllib.parse import urlencode, urlsplit
import pytest
APP=Path(__file__).resolve().parents[1];sys.path.insert(0,str(APP))
from vsc_mcp.quick_connect import Auth, Gateway, digest, HTTPError
from vsc_mcp.diagnostics import describe

O='https://vsc-regression.trycloudflare.com'
CALLBACKS={'ChatGPT':'https://chatgpt.com/connector_platform_oauth_redirect','Claude':'https://claude.ai/api/mcp/auth_callback'}

def params(auth, provider='ChatGPT'):
    callback=CALLBACKS[provider]
    client=auth.register({'redirect_uris':[callback]})
    return {'client_id':client['client_id'],'redirect_uri':callback,'response_type':'code',
            'code_challenge_method':'S256','code_challenge':digest('v'*43),'state':'state123'},client


def grant(auth, provider):
    p,c=params(auth,provider);flow,_=auth.begin(p);code=auth.pairing(flow)['code']
    from urllib.parse import parse_qs
    location=auth.approve({'flow':flow,'pairing_code':code})
    auth_code=parse_qs(urlsplit(location).query)['code'][0]
    tokens=auth.exchange({'client_id':c['client_id'],'redirect_uri':p['redirect_uri'],
                         'grant_type':'authorization_code','code':auth_code,'code_verifier':'v'*43})
    return tokens


def test_simultaneous_chatgpt_and_claude_pairing_codes_do_not_replace_each_other():
    a=Auth();a.activate(O)
    p,_=params(a);f,_=a.begin(p);x=a.pairing(f)['code']
    q,_=params(a,'Claude');g,_=a.begin(q);y=a.pairing(g)['code']
    assert a.approve({'flow':f,'pairing_code':x}).startswith(CALLBACKS['ChatGPT'])
    assert a.approve({'flow':g,'pairing_code':y}).startswith(CALLBACKS['Claude'])


def test_pairing_does_not_falsely_report_a_working_service():
    a=Auth();a.activate(O);p,_=params(a);f,_=a.begin(p);a.pairing(f)
    assert not a.services()['ChatGPT']['authorized']
    assert 'Not authorized' == describe(a.services()['ChatGPT'])
    t=grant(a,'Claude');status=a.services()
    assert status['Claude']['authorized'] and not status['ChatGPT']['authorized']
    assert describe(status['Claude'])=='Authorized; awaiting MCP request'
    a.revoke();assert not a.services()['Claude']['authorized']


def test_activity_age_is_preserved_not_claimed_live():
    assert describe({'authorized':True,'last_tool_at':100},now=400)=='Tool call succeeded · 5m ago'
    assert describe({'authorized':True,'tools_discovered_at':100},now=100)=='Tools discovered · just now'


class RPC:
    def handle(self,message,origin=""):
        if message.get('method')=='unknown':return {'jsonrpc':'2.0','id':message.get('id'),'error':{'code':-32601}}
        return {'jsonrpc':'2.0','id':message.get('id'),'result':{'tools':[]}}

@pytest.fixture
def gateway():
    a=Auth();a.activate(O);server=Gateway(RPC(),a)
    worker=threading.Thread(target=server.serve_forever,daemon=True);worker.start()
    yield server
    server.shutdown();server.server_close();worker.join(2)


def request(server,path,body=None,headers=None,method=None):
    c=http.client.HTTPConnection('127.0.0.1',server.server_port,timeout=5)
    h={'Host':urlsplit(O).netloc,**(headers or {})}
    c.request(method or ('POST' if body is not None else 'GET'),path,body=body,headers=h)
    r=c.getresponse();status=r.status;hs=dict(r.getheaders());data=r.read();c.close()
    return status,hs,data


def test_authenticated_provider_requests_advance_separate_stages(gateway):
    t=grant(gateway.auth,'ChatGPT')
    for i,method in enumerate(['initialize','tools/list','tools/call']):
        status,_,_=request(gateway,'/mcp',json.dumps({'jsonrpc':'2.0','id':i,'method':method}),
            {'Authorization':'Bearer '+t['access_token'],'Content-Type':'application/json'})
        assert status==200
    s=gateway.auth.services()
    assert s['ChatGPT']['initialized_at'] and s['ChatGPT']['tools_discovered_at'] and s['ChatGPT']['last_tool_at']
    assert not s['Claude']['authorized']


def test_origin_remains_strict(gateway):
    p,_=params(gateway.auth);path='/authorize?'+urlencode(p)
    status,headers,_=request(gateway,path)
    assert status==200 and headers['Referrer-Policy']=='same-origin'
    assert "form-action 'self' "+p['redirect_uri'] in headers['Content-Security-Policy']
    for origin in ['null','https://evil.example','https://vsc-regression.trycloudflare.com.evil.example']:
        status,hs,data=request(gateway,'/authorize','flow=f&pairing_code=x',
            {'Content-Type':'application/x-www-form-urlencoded','Origin':origin})
        assert status==403
        assert 'text/html' in hs['Content-Type'] and b'No access was granted' in data


@pytest.mark.parametrize('old_policy,expected_status',[(False,303),(True,403)])
def test_chromium_approval_origin_and_redirect(gateway,monkeypatch,old_policy,expected_status):
    pw=pytest.importorskip('playwright.sync_api');binary=shutil.which('chromium')
    if not binary:pytest.skip('Chromium unavailable')
    # Use an actual loopback HTTP origin. Provider navigation is intentionally not
    # performed in this managed browser. The returned callback is checked exactly.
    from vsc_mcp.quick_connect import GatewayHandler
    original=GatewayHandler.respond
    if old_policy:
        def old(self,status,value=None,headers=None,mime='application/json'):
            if mime.startswith('text/html') and self.command=='GET':
                headers={**(headers or {}),'Referrer-Policy':'no-referrer'}
            return original(self,status,value,headers,mime)
        monkeypatch.setattr(GatewayHandler,'respond',old)
    origin='http://127.0.0.1:'+str(gateway.server_port)
    gateway.auth.allowed_origin=origin;gateway.auth.activate(origin)
    p,_=params(gateway.auth);url=origin+'/authorize?'+urlencode(p);posted=[]
    with pw.sync_playwright() as runtime:
        browser=runtime.chromium.launch(executable_path=binary,headless=True,args=['--no-sandbox'])
        page=browser.new_page()
        page.on('request',lambda r:posted.append(r.headers.get('origin')) if r.method=='POST' else None)
        try: page.goto(url)
        except Exception as exc:
            if 'ERR_BLOCKED_BY_ADMINISTRATOR' in str(exc):
                browser.close();pytest.skip('Managed Chromium blocks URL navigation, including loopback; HTTP and DOM tests remain active.')
            raise
        f=page.locator('[name=flow]').input_value();code=gateway.auth.pairing(f)['code']
        page.locator('[name=pairing_code]').fill(code)
        with page.expect_response(lambda r:r.request.method=='POST' and r.url==origin+'/authorize') as response:
            page.evaluate('document.querySelector("form").requestSubmit()')
        result=response.value
        assert result.status==expected_status
        assert posted==['null' if old_policy else origin]
        if not old_policy:
            assert result.headers['location'].startswith(CALLBACKS['ChatGPT']+'?code=')
        browser.close()
