import json
from pathlib import Path
import sys
import threading
import pytest
APP=Path(__file__).resolve().parents[1];sys.path.insert(0,str(APP))
from vsc_mcp.deploy import assert_free_subscriptions,deploy,multipart
from vsc_mcp.common import config,save_config
from vsc_mcp.relay import validated_origin,Relay

@pytest.fixture(autouse=True)
def isolated(tmp_path,monkeypatch):monkeypatch.setenv('VSC_MCP_STATE',str(tmp_path/'state'))

@pytest.mark.parametrize('items',[[],[{'rate_plan':{'id':'workers-free','public_name':'Workers Free'},'price':0}],
    [{'rate_plan':{'id':'workers','public_name':'Workers Paid'},'price':5,'state':'canceled'}],
    [{'rate_plan':{'id':'domain-registration'},'price':10}]])
def test_free_allowed(items):assert_free_subscriptions(items)

@pytest.mark.parametrize('items',[None,{},[{'rate_plan':{'id':'workers','public_name':'Workers Paid'},'price':5}],
    [{'rate_plan':{'id':'workers','public_name':'Unknown'}}],[{'rate_plan':{'public_name':'Durable Objects Paid'}}]])
def test_paid_unknown_refused(items):
    with pytest.raises(RuntimeError):assert_free_subscriptions(items)

def test_deploy_no_paid_endpoints_or_account_choice():
    calls=[]
    class Fake:
        def __init__(self,token):assert token=='private-api-token'
        def call(self,method,path,payload=None,**kw):
            calls.append((method,path,payload,kw))
            if path.endswith('/subscriptions'):return []
            if path.endswith('/workers/subdomain'):return {'subdomain':'owner'}
            if path.endswith('/settings'):return None
            if method in ('POST','PUT'):return {}
            raise AssertionError(path)
    result=deploy('private-api-token','a'*32,True,api_factory=Fake,install=False)
    assert result['origin'].endswith('.owner.workers.dev')
    writes=[x for x in calls if x[0] in ('POST','PUT')];assert len(writes)==2
    upload=writes[0][3]['raw'];assert b'new_sqlite_classes' in upload and b'secret_text' in upload
    assert b'private-api-token' not in upload
    assert config()['web_enabled'] is True

def test_deploy_refuses_paid_before_writes():
    class Fake:
        def __init__(self,t):pass
        def call(self,method,path,**kw):
            assert method=='GET' and path.endswith('/subscriptions')
            return [{'rate_plan':{'public_name':'Workers Paid'}}]
    with pytest.raises(RuntimeError):deploy('token','b'*32,True,api_factory=Fake,install=False)

def test_deploy_does_not_guess_multiple_accounts():
    class Fake:
        def __init__(self,t):pass
        def call(self,*a,**kw):return [{'id':'a'*32},{'id':'b'*32}]
    with pytest.raises(ValueError):deploy('token','',True,api_factory=Fake,install=False)

def test_refuse_unmarked_worker():
    class Fake:
        def __init__(self,t):pass
        def call(self,method,path,**kw):
            assert method=='GET'
            if path.endswith('subscriptions'):return []
            if path.endswith('subdomain'):return {'subdomain':'owner'}
            if path.endswith('settings'):return {'tags':['another-application']}
    with pytest.raises(RuntimeError):deploy('token','a'*32,True,api_factory=Fake,install=False)

@pytest.mark.parametrize('url',['http://x.workers.dev','https://evil.test','https://user:pass@x.workers.dev','https://x.workers.dev/mcp','https://x.workers.dev?token=secret','https://x.workers.dev:444'])
def test_bridge_origin_restricted(url):
    with pytest.raises(ValueError):validated_origin(url)

def test_bridge_response_chunks():
    class W:
        def __init__(self):self.sent=[]
        def send(self,s):self.sent.append(json.loads(s))
    r=Relay('https://vsc-video-test.owner.workers.dev','key',object());w=W()
    try:
        data={'jsonrpc':'2.0','id':1,'result':{'text':'a'*150000}}
        r._send(w,'req',data);assert len(w.sent)==3
        assert json.loads(''.join(x['text'] for x in w.sent))==data
    finally:r.stop()
