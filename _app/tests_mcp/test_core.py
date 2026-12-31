import base64
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import urllib.error

import pytest

APP=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(APP))
from vsc_mcp.common import Catalog, canonical_source, seconds, state_root, save_config, config, atomic_json, secret
from vsc_mcp import schema
from vsc_mcp import backend
from vsc_mcp.service import AppServer, Jobs, Rpc, kill_owned_tree

@pytest.fixture(autouse=True)
def isolated(tmp_path,monkeypatch):
    monkeypatch.setenv('VSC_MCP_STATE',str(tmp_path/'state'))
    save_config({'autostart':False})

@pytest.fixture
def media(tmp_path):
    if not __import__('shutil').which('ffmpeg') or not __import__('shutil').which('ffprobe'):
        pytest.skip('FFmpeg and FFprobe are required for media tests')
    p=tmp_path/'example [01].mp4'
    subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','testsrc2=size=320x180:rate=12:duration=4',
        '-f','lavfi','-i','sine=frequency=440:duration=4','-c:v','libx264','-pix_fmt','yuv420p','-c:a','aac','-shortest',str(p)],check=True)
    p.with_suffix('.srt').write_text('1\n00:00:00,000 --> 00:00:01,500\nRead the emulator pixels.\n\n2\n00:00:01,500 --> 00:00:03,000\nSend controller inputs.\n\n3\n00:00:03,000 --> 00:00:04,000\nVerify the game moves.\n',encoding='utf-8')
    return p

@pytest.mark.parametrize('url',[
 'https://youtube.com/watch?v=VSC_TEST_01&t=20','https://youtu.be/VSC_TEST_01',
 'https://m.youtube.com/shorts/VSC_TEST_01','http://www.youtube.com/watch?v=VSC_TEST_01','VSC_TEST_01'])
def test_url_canonical(url):assert canonical_source(url)=='https://www.youtube.com/watch?v=VSC_TEST_01'

@pytest.mark.parametrize('url',['file:///etc/passwd','https://127.0.0.1/private','https://youtube.com.evil.test/watch?v=VSC_TEST_01',
 'https://youtube.com@evil.test/watch?v=VSC_TEST_01','https://user:pass@youtube.com/watch?v=VSC_TEST_01',
 'https://youtube.com:8080/watch?v=VSC_TEST_01','https://youtube.com/playlist?list=abc','../video.mp4','C:\\secret.mp4'])
def test_url_reject(url):
    with pytest.raises(ValueError):canonical_source(url)

@pytest.mark.parametrize('value,expected',[(0,0),('1:23.5',83.5),('2:03:04',7384),('25.4',25.4)])
def test_time(value,expected):assert seconds(value)==expected

@pytest.mark.parametrize('value',[True,-1,'-2:40','1:60','nan',float('inf'),'a'])
def test_bad_time(value):
    with pytest.raises(ValueError):seconds(value)

@pytest.mark.parametrize('name,args',[
 ('watch_video',{'source':'VSC_TEST_01','max_frames':True}),
 ('video_transcript',{'sources':[]}),('get_frame',{'frame_ids':['../x']}),
 ('video_info',{'source':'x','shell':'cmd'}),('get_video_frames',{'source':'x','timestamps':[float('nan')]}),
 ('find_on_screen',{'queries':['x'],'interval':0})])
def test_schema_reject(name,args):
    with pytest.raises(ValueError):schema.validate(args,schema.BY_NAME[name]['inputSchema'])

def test_config_invalid():
    atomic_json(state_root()/'config.json',{'workers':'bad','media_cache_gb':None,'output_roots':42,'web_enabled':'yes'})
    c=config();assert c['workers']==2 and c['media_cache_gb']==20 and c['output_roots']==[] and c['web_enabled'] is False

def test_secret_private_roundtrip():
    t=secret('local_token',True);assert len(t)>30 and secret('local_token')==t
    if os.name!='nt':assert (state_root()/'local_token.secret').stat().st_mode & 0o077==0

def test_share_permissions(media):
    cat=Catalog();i=cat.share(media);assert cat.checked_path(cat.resolve(i['id']))==media
    assert cat.library()['videos'][0]['video_id']==i['id']
    cat.unshare(i['id'])
    with pytest.raises(ValueError):cat.resolve(i['id'])
    assert not cat.library()['videos']
    cat.share(media);assert cat.resolve(i['id'])['shared']==1

def test_local_path_rejected(media):
    with pytest.raises(ValueError):Catalog().resolve(str(media))

def test_changed_symlink_rejected(media,tmp_path):
    if os.name=='nt':pytest.skip('Symlink fixture requires Windows developer mode; checked on Linux')
    c=Catalog();i=c.share(media);destination=tmp_path/'moved.mp4';media.rename(destination);media.symlink_to(destination)
    with pytest.raises(ValueError):c.checked_path(i)

def test_caption_cache_and_provenance(media):
    c=Catalog();i=c.share(media);e=backend.Evidence();r=e.transcript_one(i['id'])
    assert r['status']=='available' and len(r['segments'])==3 and r['visuals_inspected'] is False
    assert r['provenance']['kind']=='sidecar'
    assert e.transcript_one(i['id'])['cached'] is True
    media.with_suffix('.srt').write_text('1\n00:00:00,000 --> 00:00:01,000\nChanged caption.\n')
    r=e.transcript_one(i['id']);assert r['cached'] is False and r['segments'][0]['text']=='Changed caption.'

def test_explicit_language_never_silently_substitutes(media,monkeypatch):
    c=Catalog();i=c.share(media);e=backend.Evidence()
    monkeypatch.setattr(e,'local_media',lambda *x:pytest.fail('download not allowed'))
    r=e.transcript_one(i['id'],'de');assert r['status']=='unavailable' and r['segments']==[]

def test_caption_transcript_no_media_remote(monkeypatch,tmp_path):
    c=Catalog();i=c.resolve('VSC_TEST_01');e=backend.Evidence()
    info={'id':'VSC_TEST_01','language':'en','subtitles':{'en':[{'ext':'srt','url':'https://example.invalid'}]}}
    monkeypatch.setattr(e,'inspect',lambda *a:(i,info))
    seen=[]
    def download(info,track,args,work):
        assert '--no-check-certificates' not in args
        seen.append(track);p=work/'subs.srt';p.write_text('1\n00:00:00,000 --> 00:00:01,000\nHello.\n');return p
    monkeypatch.setattr(backend.ai_pack,'download_caption',download)
    monkeypatch.setattr(e,'local_media',lambda *a:pytest.fail('No video download'))
    r=e.transcript_one(i['id']);assert r['segments'][0]['text']=='Hello.' and seen

def test_caption_network_failure_does_not_trigger_speech(monkeypatch):
    c=Catalog();i=c.resolve('VSC_TEST_01');e=backend.Evidence()
    info={'id':'VSC_TEST_01','language':'en','subtitles':{'en':[{}]}}
    monkeypatch.setattr(e,'inspect',lambda *a:(i,info))
    monkeypatch.setattr(backend.ai_pack,'download_caption',lambda *a:(_ for _ in ()).throw(RuntimeError('Network failed')))
    from vsc_mcp import speech
    monkeypatch.setattr(speech,'transcribe',lambda *a:pytest.fail('Unexpected speech fallback'))
    with pytest.raises(RuntimeError,match='audio fallback was not attempted'):
        e.transcript_one(i['id'],allow_transcribe=True)

def test_batch_partial_failure(monkeypatch):
    e=backend.Evidence()
    def one(source,*a):
        if source=='bad':raise RuntimeError('Denied')
        return {'status':'available','segments':[]}
    monkeypatch.setattr(e,'transcript_one',one)
    r=e.transcripts({'sources':['good','bad']});assert r['partial_failure'] and len(r['videos'])==2

def test_real_frame_images_and_revocation(media):
    from PIL import Image
    c=Catalog();i=c.share(media);e=backend.Evidence()
    rows=e.exact_frames({'source':i['id'],'timestamps':[0,1.2,3.5],'width':640})['videos'][0]['frames']
    assert len(rows)==3 and [r['requested_seconds'] for r in rows]==[0,1.2,3.5]
    jobs=Jobs(c)
    try:
        response=Rpc(jobs).call('get_frame',{'frame_ids':[r['frame_id'] for r in rows]})
        images=[x for x in response['content'] if x['type']=='image'];assert len(images)==3
        for x in images:
            with Image.open(io.BytesIO(base64.b64decode(x['data']))) as im:assert im.size==(320,180)
        c.unshare(i['id'])
        with pytest.raises(PermissionError):Rpc(jobs).frames({'frame_ids':[rows[0]['frame_id']]})
    finally:jobs.close()

def test_out_of_range_frames(media):
    i=Catalog().share(media)
    with pytest.raises(ValueError):backend.Evidence().exact_frames({'source':i['id'],'timestamps':[500]})

@pytest.mark.parametrize('start,end,pin',[(0,4,1.2),(1,3,1.5)])
def test_watch_budget_and_pins(media,start,end,pin):
    i=Catalog().share(media)
    v=backend.Evidence().watch({'source':i['id'],'start':start,'end':end,'timestamps':[pin],'max_frames':3,'detail':'efficient'})['videos'][0]
    times=[x['requested_seconds'] for x in v['frames']]
    assert pin in times and 1<len(times)<=3 and all(start<=t<end for t in times)
    assert v['visuals_inspected'] is False

def test_ocr_not_implicitly_run(monkeypatch):
    import screen_text
    monkeypatch.setattr(screen_text,'ReadRun',lambda *a,**k:pytest.fail('OCR not requested'))
    r=backend.Evidence().find({'queries':['controller']})
    assert r['videos'][0]['matches']==[]

def test_job_result_paging_revocation(media):
    c=Catalog();i=c.share(media);jobs=Jobs(c)
    try:
        ident='j_'+'a'*32;folder=state_root()/'jobs'/ident;folder.mkdir(parents=True)
        with c.connect() as db:db.execute('INSERT INTO jobs VALUES(?,?,?,?,?,?,?,?)',(ident,'video_transcript','{}','completed','Done',time.time(),time.time(),'test'))
        atomic_json(folder/'result.json',{'ok':True,'data':{'videos':[{'video_id':i['id'],'title':'Private','segments':[{'text':str(n)} for n in range(250)]}]}})
        r=jobs.status({'job_id':ident,'limit':100});assert len(r['result']['segments'])==100 and r['next_offset']==100
        c.unshare(i['id'])
        with pytest.raises(PermissionError):jobs.status({'job_id':ident})
    finally:jobs.close()

def test_old_ocr_result_does_not_leak_after_revocation(media):
    c=Catalog();i=c.share(media);jobs=Jobs(c)
    try:
        ident='j_'+'b'*32;folder=state_root()/'jobs'/ident;folder.mkdir(parents=True)
        with c.connect() as db:db.execute('INSERT INTO jobs VALUES(?,?,?,?,?,?,?,?)',(ident,'find_on_screen','{}','completed','Done',time.time(),time.time(),'test'))
        atomic_json(folder/'result.json',{'ok':True,'data':{'videos':[{'matches':[{'video_id':i['id'],'text':'secret'}]}]}})
        c.unshare(i['id']);assert jobs.status({'job_id':ident})['result']['matches']==[]
    finally:jobs.close()

@pytest.fixture
def http_server():
    server=AppServer();thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    yield server
    server.shutdown();server.server_close();server.jobs.close();thread.join(timeout=2)

def req(server,path='/mcp',payload=None,headers=None):
    h={'Authorization':'Bearer '+server.token,'Content-Type':'application/json','Accept':'application/json'};h.update(headers or {})
    raw=json.dumps(payload).encode() if payload is not None else None
    return urllib.request.urlopen(urllib.request.Request(f'http://127.0.0.1:{server.port}'+path,data=raw,headers=h),timeout=10)

def test_http_protocol_and_jobs(http_server,media):
    s=http_server;i=s.catalog.share(media)
    with req(s,payload={'jsonrpc':'2.0','id':1,'method':'initialize','params':{'protocolVersion':'2025-11-25'}}) as r:
        assert json.load(r)['result']['protocolVersion']=='2025-11-25'
    with req(s,payload={'jsonrpc':'2.0','method':'notifications/initialized'}) as r:assert r.status==202 and not r.read()
    with req(s,payload={'jsonrpc':'2.0','id':2,'method':'tools/list'}) as r:assert len(json.load(r)['result']['tools'])==len(schema.TOOLS)
    with req(s,payload={'jsonrpc':'2.0','id':3,'method':'tools/call','params':{'name':'video_transcript','arguments':{'sources':[i['id']]}}}) as r:
        ident=json.load(r)['result']['structuredContent']['job_id']
    deadline=time.monotonic()+20
    while time.monotonic()<deadline:
        status=s.jobs.status({'job_id':ident})
        if status['status'] not in ('queued','running'):break
        time.sleep(.1)
    assert status['status']=='completed',status
    assert len(status['result']['segments'])==3

@pytest.mark.parametrize('headers,code',[({'Authorization':'Bearer fake'},401),({'Origin':'https://evil.test'},403),({'Host':'evil.test'},403),({'MCP-Protocol-Version':'2999-01-01'},400),({'Content-Type':'text/plain'},415)])
def test_http_auth(http_server,headers,code):
    with pytest.raises(urllib.error.HTTPError) as e:req(http_server,payload={'jsonrpc':'2.0','id':1,'method':'ping'},headers=headers)
    assert e.value.code==code

def test_transport_get_not_sse(http_server):
    with pytest.raises(urllib.error.HTTPError) as e:req(http_server)
    assert e.value.code==405

def test_rpc_rejects_batch_and_unknown():
    j=Jobs(Catalog())
    try:
        rpc=Rpc(j)
        assert rpc.handle([])['error']['code']==-32600
        assert rpc.handle({'jsonrpc':'2.0','id':1,'method':'shell/exec'})['error']['code']==-32601
        assert rpc.handle({'jsonrpc':'2.0','id':1,'method':'tools/call','params':{'name':'video_info','arguments':{'source':'/etc/passwd'}}})['result']['isError'] is True
    finally:j.close()

def test_restart_interruption():
    c=Catalog()
    with c.connect() as db:db.execute('INSERT INTO jobs VALUES(?,?,?,?,?,?,?,?)',('j_'+'c'*32,'video_info','{}','running','',1,1,'x'))
    j=Jobs(c)
    try:assert j.status({'job_id':'j_'+'c'*32})['status']=='interrupted'
    finally:j.close()

def test_cancellation_kills_owned_child_not_unrelated(tmp_path):
    other=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)'])
    marker=tmp_path/'child.pid'
    code=f'import subprocess,sys,time;from pathlib import Path;p=subprocess.Popen([sys.executable,"-c","import time;time.sleep(60)"],start_new_session=True);Path({str(marker)!r}).write_text(str(p.pid));time.sleep(60)'
    p=subprocess.Popen([sys.executable,'-c',code],start_new_session=True)
    try:
        # Startup of a fresh Python fixture can be slow on a loaded CI host.
        # This readiness timeout is separate from the cancellation being tested.
        deadline=time.monotonic()+15
        while not marker.exists() and time.monotonic()<deadline:
            assert p.poll() is None, "Fixture parent exited before creating its child"
            time.sleep(.03)
        assert marker.exists(), "Fixture did not become ready within 15 seconds"
        child=int(marker.read_text());kill_owned_tree(p)
        assert p.poll() is not None and other.poll() is None
        stat=Path('/proc')/str(child)/'stat'
        if stat.exists():assert stat.read_text().split(')')[1].split()[0]=='Z'
    finally:
        kill_owned_tree(p);other.kill();other.wait()

def test_stdio_protocol_only_and_invalid_json(tmp_path):
    from vsc_mcp import client
    data='\n'.join([json.dumps({'jsonrpc':'2.0','id':9,'method':'ping'}),'not-json',json.dumps({'jsonrpc':'2.0','method':'notifications/initialized'})])+'\n'
    try:
        r=subprocess.run([sys.executable,str(APP/'vsc_mcp_entry.py'),'--stdio'],input=data,capture_output=True,text=True,timeout=20)
        lines=[json.loads(x) for x in r.stdout.splitlines()]
        assert r.returncode==0 and len(lines)==2 and lines[0]['id']==9 and lines[1]['id'] is None
    finally:
        if client.alive():client.request('/admin',{'action':'shutdown'})

def test_final_display_interval_returns_frame(media):
    i=Catalog().share(media)
    r=backend.Evidence().exact_frames({'source':i['id'],'timestamps':[3.99]})
    assert len(r['videos'][0]['frames'])==1

def test_cache_clear_preserves_originals_and_transcripts(media):
    from vsc_mcp.cache import clear_derived
    c=Catalog();i=c.share(media);e=backend.Evidence();e.transcript_one(i['id'])
    e.exact_frames({'source':i['id'],'timestamps':[0]})
    folder=state_root()/'media'/'example';folder.mkdir(parents=True);cached=folder/'download.mp4';cached.write_bytes(b'cache')
    public=c.resolve('VSC_TEST_01');c.upsert(public['source'],path=cached)
    clear_derived(c)
    assert media.exists() and media.with_suffix('.srt').exists() and not cached.exists()
    assert c.get(public['id'])['path']=='' and e.transcript_one(i['id'])['cached'] is True

def test_gui_pack_optional_speech_callback(media,tmp_path):
    import ai_pack
    media.with_suffix('.srt').unlink();called=[]
    def fallback(source,emit,stop):
        assert source==media;called.append(True)
        return [(0,1,'Locally transcribed test line.')],'Local test speech'
    result=ai_pack.build_pack({'title':'Test pack','video_id':'test','source':str(media),'url':None,'duration':4,
        'packs_root':tmp_path/'packs','options':{'detail':'Transcript only'},'ffmpeg':'ffmpeg','ffprobe':'ffprobe','speech_fallback':fallback})
    assert called and Path(result['folder']).is_dir()
    assert any('Locally transcribed test line.' in p.read_text() for p in Path(result['folder']).glob('*.txt'))

def test_gui_pack_transcript_only_never_downloads_missing_audio(tmp_path):
    import ai_pack
    def resolve(*args):return {'title':'Captionless public example','duration':4,'id':'VSC_TEST_01'},[]
    result=ai_pack.build_pack({'title':'Test','video_id':'x','source':None,'url':'https://www.youtube.com/watch?v=VSC_TEST_01',
        'duration':4,'packs_root':tmp_path/'packs','options':{'detail':'Transcript only'},'ffmpeg':'ffmpeg','ffprobe':'ffprobe',
        'resolve':resolve,'ytdlp_args':lambda _:[], 'speech_fallback':lambda *a:pytest.fail('No source; no speech')})
    assert any('no local media' in w for w in result['warnings'])

def test_cache_clear_keeps_explicit_original_even_inside_cache(media):
    import shutil
    from vsc_mcp.cache import clear_derived
    folder=state_root()/'media'/'owner';folder.mkdir(parents=True)
    original=folder/'my-original.mp4';shutil.copy2(media,original)
    side=original.with_suffix('.srt');side.write_text('Original subtitle')
    cat=Catalog();item=cat.share(original)
    clear_derived(cat)
    assert original.exists() and side.read_text()=='Original subtitle'
    assert cat.checked_path(cat.get(item['id']))==original
