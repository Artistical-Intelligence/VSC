"""Offline contract checks for the accountless browser connection; no live tunnel."""
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import secrets
import sys
import threading
import time
from urllib.parse import parse_qs, urlencode, urlsplit
import urllib.request
import urllib.error

import pytest
APP=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(APP))
from vsc_mcp.common import Catalog, atomic_json, save_config, state_root
from vsc_mcp.quick_connect import Auth, Gateway, HTTPError, binary_asset, byte_range, digest, install_binary, safe_redirect, RELEASE, ASSET_BASE
from vsc_mcp.service import Jobs, Rpc

ORIGIN='https://example-private-test.trycloudflare.com'
CALLBACK='https://chatgpt.com/connector_platform_oauth_redirect'

@pytest.fixture(autouse=True)
def isolation(tmp_path,monkeypatch):
    monkeypatch.setenv('VSC_MCP_STATE',str(tmp_path/'state'))
    save_config({'autostart':False,'quick_enabled':False})


def flow(auth,method='none'):
    client=auth.register({'redirect_uris':[CALLBACK],'token_endpoint_auth_method':method,'client_name':'Test client'})
    verifier=secrets.token_urlsafe(48)
    params={'client_id':client['client_id'],'redirect_uri':CALLBACK,'response_type':'code',
            'code_challenge':digest(verifier),'code_challenge_method':'S256','resource':auth.origin+'/mcp',
            'scope':'video.read offline_access','state':'kept-state'}
    ident,_=auth.begin(params)
    location=auth.approve({'flow':ident,'pairing_code':auth.pairing()['code']})
    query=parse_qs(urlsplit(location).query)
    assert query['state']==['kept-state'] and query['iss']==[auth.origin]
    request={'grant_type':'authorization_code','client_id':client['client_id'],'redirect_uri':CALLBACK,
             'code':query['code'][0],'code_verifier':verifier,'resource':auth.origin+'/mcp'}
    if client.get('client_secret'):request['client_secret']=client['client_secret']
    return client,request

@pytest.fixture
def auth():
    a=Auth();a.activate(ORIGIN);return a

@pytest.mark.parametrize('url',[CALLBACK,'https://chatgpt.com/connector/oauth/abc-123_456'])
def test_redirect_allowed(url):assert safe_redirect(url)

@pytest.mark.parametrize('url',['http://chatgpt.com/connector_platform_oauth_redirect',
 'https://chatgpt.com.evil.test/connector_platform_oauth_redirect','https://chatgpt.com@evil.test/connector/oauth/x',
 'https://chatgpt.com/other','https://chatgpt.com/connector/oauth/x?next=evil','https://chatgpt.com:443/connector/oauth/x',
 'https://chatgpt.com/connector/oauth/x#code','file:///tmp/code'])
def test_redirect_denied(url):assert not safe_redirect(url)

@pytest.mark.parametrize('system,machine,asset',[
 ('Windows','AMD64','cloudflared-windows-amd64.exe'),('Linux','x86_64','cloudflared-linux-amd64'),
 ('Linux','aarch64','cloudflared-linux-arm64'),('Darwin','arm64','cloudflared-darwin-arm64.tgz')])
def test_platform_asset(system,machine,asset):assert binary_asset(system,machine)==asset

@pytest.mark.parametrize('system,machine',[('Windows','arm64'),('Linux','i386'),('Other','x86_64')])
def test_unsupported_platform(system,machine):
    with pytest.raises(ValueError):binary_asset(system,machine)

@pytest.mark.parametrize('value',['https://evil.test','http://example.trycloudflare.com',ORIGIN+'/path',ORIGIN+':443',ORIGIN+'?x=1'])
def test_origin_rejected(auth,value):
    with pytest.raises(ValueError):auth.activate(value)


def test_pkce_refresh_revoke_and_audience(auth):
    client,p=flow(auth)
    wrong=dict(p,code_verifier='x'*43)
    with pytest.raises(HTTPError):auth.exchange(wrong)
    wrong=dict(p,resource='https://elsewhere.test/mcp')
    with pytest.raises(HTTPError):auth.exchange(wrong)
    token=auth.exchange(p)
    auth.check('Bearer '+token['access_token'])
    with pytest.raises(HTTPError):auth.exchange(p)
    refresh={'grant_type':'refresh_token','client_id':client['client_id'],'refresh_token':token['refresh_token']}
    newer=auth.exchange(refresh);auth.check('Bearer '+newer['access_token'])
    with pytest.raises(HTTPError):auth.exchange(refresh)
    auth.revoke()
    with pytest.raises(HTTPError):auth.check('Bearer '+newer['access_token'])


def test_pair_is_one_time(auth):
    client=auth.register({'redirect_uris':[CALLBACK]})
    p={'client_id':client['client_id'],'redirect_uri':CALLBACK,'response_type':'code','code_challenge_method':'S256','code_challenge':digest('v'*50)}
    first,_=auth.begin(p);second,_=auth.begin(p)
    code=auth.pairing()['code'];auth.approve({'flow':first,'pairing_code':code})
    with pytest.raises(HTTPError):auth.approve({'flow':second,'pairing_code':code})


def test_expiry(auth):
    client,p=flow(auth)
    key='code:'+digest(p['code']);expiry,record=auth.records[key];auth.records[key]=(time.time()-1,record)
    with pytest.raises(HTTPError):auth.exchange(p)


def test_same_origin_reconnect_and_new_origin_invalidation(auth):
    client,p=flow(auth);token=auth.exchange(p)['access_token']
    auth.activate(ORIGIN);auth.check('Bearer '+token)
    auth.activate('https://new-address.trycloudflare.com')
    with pytest.raises(HTTPError):auth.check('Bearer '+token)


def test_basic_client_auth(auth):
    client,p=flow(auth,'client_secret_basic')
    with pytest.raises(HTTPError):auth.exchange(p)
    basic=base64.b64encode((client['client_id']+':'+client['client_secret']).encode()).decode()
    assert auth.exchange(p,'Basic '+basic)['access_token']


def test_post_client_auth(auth):
    client,p=flow(auth,'client_secret_post')
    with pytest.raises(HTTPError):auth.exchange(dict(p,client_secret='wrong'))
    assert auth.exchange(p)['access_token']


def test_rate_limit(auth):
    for _ in range(3):auth.limit('test',3,60)
    with pytest.raises(HTTPError) as e:auth.limit('test',3,60)
    assert e.value.status==429

@pytest.mark.parametrize('header,expected',[
 (None,(0,99,False)),('bytes=10-19',(10,19,True)),('bytes=90-',(90,99,True)),
 ('bytes=-10',(90,99,True)),('bytes=90-200',(90,99,True)),('bytes=-1000',(0,99,True))])
def test_ranges(header,expected):assert byte_range(header,100)==expected

@pytest.mark.parametrize('header',['bytes=100-','bytes=10-9','bytes=-0','bytes=','bytes=0-1,3-4','bytes=-','garbage'])
def test_invalid_ranges(header):
    with pytest.raises(HTTPError) as e:byte_range(header,100)
    assert e.value.status==416

@pytest.fixture
def gateway():
    jobs=Jobs(Catalog());g=Gateway(Rpc(jobs));g.auth.activate(ORIGIN)
    thread=threading.Thread(target=g.serve_forever,daemon=True);thread.start()
    yield g
    g.shutdown();g.server_close();jobs.close();thread.join(timeout=2)


def request(g,path,body=None,token=None,headers=None,method=None):
    h={'Host':urlsplit(ORIGIN).netloc,**(headers or {})}
    if token:h['Authorization']='Bearer '+token
    if isinstance(body,dict):body=json.dumps(body).encode();h.setdefault('Content-Type','application/json')
    req=urllib.request.Request('http://127.0.0.1:'+str(g.server_port)+path,data=body,headers=h,method=method)
    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return opener.open(req,timeout=5)


def test_discovery_and_private_admin_not_exposed(gateway):
    g=gateway
    with request(g,'/.well-known/oauth-authorization-server') as r:
        result=json.load(r);assert result['issuer']==ORIGIN and result['authorization_response_iss_parameter_supported']
    with request(g,'/.well-known/oauth-protected-resource/mcp') as r:
        assert json.load(r)['resource']==ORIGIN+'/mcp'
    with pytest.raises(urllib.error.HTTPError) as e:request(g,'/mcp',{'jsonrpc':'2.0','id':1,'method':'tools/list'})
    assert e.value.code==401 and 'resource_metadata=' in e.value.headers['WWW-Authenticate']
    client,p=flow(g.auth);token=g.auth.exchange(p)['access_token']
    with pytest.raises(urllib.error.HTTPError) as e:request(g,'/admin',{'action':'shutdown'},token)
    assert e.value.code==404
    with request(g,'/mcp',{'jsonrpc':'2.0','id':1,'method':'tools/list'},token) as r:
        assert any(t['name']=='resume_job' for t in json.load(r)['result']['tools'])
    with pytest.raises(urllib.error.HTTPError) as e:request(g,'/mcp',token=token)
    assert e.value.code==405


def test_http_host_origin_csrf_and_protocol(gateway):
    g=gateway;client,p=flow(g.auth);token=g.auth.exchange(p)['access_token']
    for headers in ({'Host':'evil.test'},{'Origin':'https://evil.test'}):
        with pytest.raises(urllib.error.HTTPError) as e:request(g,'/health',headers=headers)
        assert e.value.code==403
    with pytest.raises(urllib.error.HTTPError) as e:
        request(g,'/mcp',{'jsonrpc':'2.0','id':1,'method':'ping'},token,{'MCP-Protocol-Version':'wrong'})
    assert e.value.code==400
    with request(g,'/mcp',{'jsonrpc':'2.0','method':'notifications/initialized'},token) as r:
        assert r.status==202 and not r.read()


def test_ranged_frame_reads_permissions_and_etag(gateway,tmp_path):
    from PIL import Image
    g=gateway;client,p=flow(g.auth);token=g.auth.exchange(p)['access_token']
    source=tmp_path/'example.mp4';source.write_bytes(b'test source')
    video=g.rpc.catalog.share(source)
    file=state_root()/'frames'/'test.jpg';file.parent.mkdir(exist_ok=True);Image.new('RGB',(30,30),'white').save(file)
    ident='f_'+'a'*32
    with g.rpc.catalog.connect() as c:
        c.execute('INSERT INTO frames VALUES(?,?,?,?,?,?,?,?)',(ident,video['id'],'test',1,str(file),30,30,time.time()))
    all_bytes=file.read_bytes()
    with request(g,'/frames/'+ident+'.jpg',token=token,headers={'Range':'bytes=20-39'}) as r:
        assert r.status==206 and r.read()==all_bytes[20:40]
        etag=r.headers['ETag'];assert 'sha256-' in etag
    with request(g,'/frames/'+ident+'.jpg',token=token,headers={'Range':'bytes=40-','If-Range':etag}) as r:
        assert r.status==206 and r.read()==all_bytes[40:]
    with request(g,'/frames/'+ident+'.jpg',token=token,headers={'Range':'bytes=40-','If-Range':'"changed"'}) as r:
        assert r.status==200 and r.read()==all_bytes
    g.rpc.catalog.unshare(video['id'])
    with pytest.raises(urllib.error.HTTPError) as e:request(g,'/frames/'+ident+'.jpg',token=token)
    assert e.value.code==403


def test_installer_integrity_and_reuse(monkeypatch):
    import vsc_mcp.quick_connect as q
    monkeypatch.setattr(q,'binary_asset',lambda:'cloudflared-linux-amd64')
    binary=b'not executed test fixture'
    asset={'name':'cloudflared-linux-amd64','digest':'sha256:'+hashlib.sha256(binary).hexdigest(),
           'size':len(binary),'browser_download_url':ASSET_BASE+'cloudflared-linux-amd64'}
    metadata=json.dumps({'tag_name':RELEASE,'assets':[asset]}).encode()
    responses=[metadata,binary]
    monkeypatch.setattr(q.urllib.request,'urlopen',lambda *a,**k:io.BytesIO(responses.pop(0)))
    target=install_binary();assert target.read_bytes()==binary and responses==[]
    assert install_binary()==target
    target.write_bytes(b'tampered')
    responses.extend([metadata,b'wrong'])
    with pytest.raises(ValueError):install_binary()
    assert target.read_bytes()==b'tampered' # no unverified replacement


def test_installer_refuses_missing_digest(monkeypatch):
    import vsc_mcp.quick_connect as q
    monkeypatch.setattr(q,'binary_asset',lambda:'cloudflared-linux-amd64')
    data={'tag_name':RELEASE,'assets':[{'name':'cloudflared-linux-amd64','size':10,'browser_download_url':ASSET_BASE+'cloudflared-linux-amd64'}]}
    monkeypatch.setattr(q.urllib.request,'urlopen',lambda *a,**k:io.BytesIO(json.dumps(data).encode()))
    with pytest.raises(ValueError):install_binary()


def test_persistent_request_identity_and_resume(monkeypatch):
    jobs=Jobs(Catalog())
    monkeypatch.setattr(jobs.pool,'submit',lambda *a,**k:None)
    args={'source':'https://youtu.be/VSC_TEST_01','request_id':'unique_request_123'}
    first=jobs.submit('video_info',args)
    ident=first['job_id']
    assert jobs.submit('video_info',args)['job_id']==ident
    with pytest.raises(ValueError):jobs.submit('video_info',{**args,'source':'https://youtu.be/VSC_TEST_02'})
    jobs.stops.clear();jobs._update(ident,'completed','done')
    assert jobs.submit('video_info',args)['job_id']==ident
    jobs.close()
    again=Jobs(Catalog());monkeypatch.setattr(again.pool,'submit',lambda *a,**k:None)
    assert again.submit('video_info',args)['job_id']==ident
    again._update(ident,'interrupted','fixture restart')
    assert again.resume(ident)['resumed']
    assert again.resume(ident)['changed'] is False
    assert any(x['job_id']==ident for x in again.list_public({})['jobs'])
    again.close()


def test_resume_checks_revoked_sources(tmp_path,monkeypatch):
    jobs=Jobs(Catalog());monkeypatch.setattr(jobs.pool,'submit',lambda *a,**k:None)
    p=tmp_path/'shared.mp4';p.write_bytes(b'x');video=jobs.catalog.share(p)
    job=jobs.submit('video_info',{'source':video['id']})['job_id']
    jobs.stops.clear();jobs._update(job,'interrupted','test')
    jobs.catalog.unshare(video['id'])
    with pytest.raises(ValueError):jobs.resume(job)
    jobs.close()

@pytest.mark.skipif(os.name=='nt',reason='POSIX executable fixture; real Windows tunnel remains a live test')
def test_tunnel_lifecycle_without_cloud_network(tmp_path,monkeypatch):
    from vsc_mcp.quick_connect import QuickConnection
    program=tmp_path/'fake-cloudflared'
    program.write_text('#!'+sys.executable+'\nimport time\nprint("https://lifecycle-test.trycloudflare.com",flush=True)\ntime.sleep(60)\n')
    program.chmod(0o700)
    jobs=Jobs(Catalog());monkeypatch.setattr(jobs.pool,'submit',lambda *a,**k:None)
    pending=jobs.submit('video_info',{'source':'https://youtu.be/VSC_TEST_01'})['job_id']
    manager=QuickConnection(Rpc(jobs),installer=lambda emit,stop:program)
    try:
        manager.start();deadline=time.time()+5
        while manager.status()['state']!='ready' and time.time()<deadline:time.sleep(.05)
        assert manager.status()['endpoint']=='https://lifecycle-test.trycloudflare.com/mcp'
        assert manager.pairing()['code']
        manager.stop()
        assert manager.status()['state']=='off'
        assert jobs.status({'job_id':pending})['status']=='queued'
        assert manager.proc is None
    finally:
        manager.stop();jobs.close()


def test_existing_connection_metadata_not_mistaken_for_new_auth(auth):
    # A prior endpoint in the saved profile is not proof the new endpoint is authorized.
    from vsc_mcp.quick_connect import QuickConnection
    atomic_json(state_root()/'quick-tunnel'/'session.json',{'origin':ORIGIN,'connected_origin':ORIGIN})
    jobs=Jobs(Catalog());manager=QuickConnection(Rpc(jobs))
    manager.origin='https://other.trycloudflare.com'
    manager.endpoint_changed=True;manager.state='ready'
    try:
        status=manager.status()
        assert status['reconnect_required'] and status['endpoint_changed']
    finally:jobs.close()
