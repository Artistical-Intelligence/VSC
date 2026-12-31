"""Task-directed evidence, progressive results, shared ranges, real export bytes.

Local synthetic media only. Tests do not assert live-provider/tunnel compatibility.
"""
from pathlib import Path
from types import SimpleNamespace
import base64
import hashlib
import io
import json
import os
import secrets
import subprocess
import sys
import threading
import time
import urllib.request
import urllib.error
from urllib.parse import urlsplit,parse_qs
import zipfile

import pytest
APP=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(APP))
from vsc_mcp.common import Catalog,atomic_json,config,save_config,state_root,fingerprint,seconds
from vsc_mcp.tasks import Tasks,LocalOperation,elapsed_text,ai_output_root
from vsc_mcp.service import Jobs,Rpc,AppServer,INSTRUCTIONS
from vsc_mcp.backend import Evidence
from vsc_mcp.selective import choose_acquisition,MediaSlice,Segments,http_seek_options,compatible_performance
from vsc_mcp.exports import Exports,revoke_all
from vsc_mcp.acquisitions import AcquisitionBroker
from vsc_mcp.quick_connect import Gateway

ORIGIN='https://vsc-export-test.trycloudflare.com'

@pytest.fixture(autouse=True)
def isolated(tmp_path,monkeypatch):
    monkeypatch.setenv('VSC_MCP_STATE',str(tmp_path/'state'))
    for key in ('VSC_JOB_ID','VSC_TASK_DIR','VSC_USE_BROKER','VSC_NO_BROKER'):
        monkeypatch.delenv(key,raising=False)
    save_config({'autostart':False,'quick_enabled':False})

@pytest.fixture(scope='module')
def clip(tmp_path_factory):
    path=tmp_path_factory.mktemp('tasks-media')/'source.mp4'
    subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','testsrc2=size=320x180:rate=10:duration=12',
      '-c:v','libx264','-g','20','-pix_fmt','yuv420p',str(path)],check=True,timeout=30)
    return path

@pytest.fixture
def frames(clip):
    e=Evidence();item=e.catalog.share(clip)
    result=e.exact_frames({'source':item['id'],'timestamps':[1,3],'width':320})['videos'][0]
    return e,item,result['frames']


def register_job(jobs,kind='get_video_frames',status='running',args=None):
    ident='j_'+secrets.token_hex(16);now=time.time()
    with jobs.catalog.connect() as c:
        c.execute('INSERT INTO jobs VALUES(?,?,?,?,?,?,?,?)',(ident,kind,json.dumps(args or {}),status,'Testing',now,now,ident))
    op=jobs.tasks.begin(ident,kind);jobs.tasks.update(ident,status,'Testing',phase='extracting')
    folder=state_root()/'jobs'/ident;folder.mkdir(parents=True)
    return ident,op,folder


def test_guidance_is_user_text_not_blanket_transcript_first():
    assert 'Video Screenshot Compiler — Task-Directed Evidence Use' in INSTRUCTIONS
    assert 'A retrieval plan is provisional.' in INSTRUCTIONS
    assert 'Do not continue merely to finish a previously planned sequence.' in INSTRUCTIONS
    assert 'Wait only for results that still matter.' in INSTRUCTIONS
    assert 'First use video_info' not in INSTRUCTIONS


def test_tasks_folder_groups_local_and_mcp_preserves_existing(tmp_path):
    store=Tasks();task=store.create('Controller / explanation')
    local=LocalOperation('watch_pack','Video A',task_id=task['task_id'])
    ident='j_'+secrets.token_hex(16);mcp=store.begin(ident,'get_video_frames',task_id=task['task_id'])
    assert Path(local.folder).is_relative_to(Path(task['folder'])/'operations')
    assert Path(mcp['folder']).is_relative_to(Path(task['folder'])/'operations')
    assert len(store.list_local())==2
    assert Path(task['folder']).is_relative_to(ai_output_root()/'jobs')
    old=Path(task['folder']);save_config({'ai_output_root':str(tmp_path/'elsewhere')})
    newer=store.create('New task');assert Path(newer['folder']).is_relative_to(tmp_path/'elsewhere')
    assert old.exists() and store.task(task['task_id'])['folder']==str(old)


def test_elapsed_does_not_wrap_at_24_hours():
    assert elapsed_text(144003)=='40:00:03'
    assert seconds('40:00:03')==144003


def test_unknown_total_is_not_invented_and_revision_changes_only_on_changes():
    op=LocalOperation('watch_pack','Example');op.update('Selecting frames',phase='selecting')
    a=op.store.summary(op.id);assert a.get('frames_total') is None
    op.update('Selecting frames',phase='selecting');assert op.store.summary(op.id)['revision']==a['revision']
    op.update('Frames ready',frames_ready=4,frames_total=12)
    assert op.store.summary(op.id)['revision']>a['revision']
    op.finish();r=op.store.summary(op.id);assert r['ended'] and r['status']=='completed'
    before=r['elapsed_seconds'];time.sleep(.01);assert op.store.summary(op.id)['elapsed_seconds']==before


def test_task_paths_are_not_public():
    op=LocalOperation('transcript','Private file')
    assert 'folder' in op.store.summary(op.id,True)
    assert 'folder' not in op.store.summary(op.id)
    assert 'task_folder' not in op.store.summary(op.id)


@pytest.mark.parametrize('size',[None,512*1024**3])
def test_three_minutes_of_forty_hours_never_promotes_to_full(size):
    plan=choose_acquisition([(139000,139180)],[],144000,total_bytes=size)
    assert plan['method']=='segments'
    assert sum(b-a for a,b in plan['missing'])<=181
    assert min(a for a,b in plan['missing'])==139000


def test_oversize_short_source_not_auto_full():
    p=choose_acquisition([(0,1000)],[],1000,total_bytes=4*1024**3)
    assert p['method']=='segments'
    assert choose_acquisition([(0,1000)],[],1000,'full',4*1024**3)['method']=='full'


def test_remote_gaps_not_combined_to_entire_video():
    p=choose_acquisition([(0,5),(10000,10005)],[],144000)
    assert p['method']=='segments' and len(p['missing'])==2
    assert sum(b-a for a,b in p['missing'])==10


def test_existing_download_profile_supplies_transfer_rate(monkeypatch):
    import video_screenshot_compiler as core
    monkeypatch.setattr(core,'load_performance_history',lambda:{'download_profiles':{'x':{
      'preferred_configuration':'vsc-8','preferred_method':'vsc','configurations':{'vsc-8':{'ema_bps':1234567}}}}})
    monkeypatch.setattr(core,'download_profile_keys',lambda _:['x'])
    value=compatible_performance({})
    assert value['full_bytes_per_second']==1234567
    assert 'range estimate remains conservative' in value['source']


def test_http_capabilities_not_assumed(monkeypatch):
    import ai_pack
    http_seek_options.cache_clear()
    monkeypatch.setattr(ai_pack,'run_cmd',lambda *a,**k:SimpleNamespace(returncode=0,stdout='  -multiple_requests <boolean> x\n  -request_size <int> x\n',stderr=''))
    assert http_seek_options('stub-ffmpeg')==['-multiple_requests','1','-request_size','1048576']
    http_seek_options.cache_clear()


def test_visual_work_does_not_implicitly_request_caption_or_speech(clip,monkeypatch):
    e=Evidence();item=e.catalog.share(clip)
    monkeypatch.setattr(e,'transcript_one',lambda *a,**k:pytest.fail('Unrequested transcript'))
    data=e.watch({'source':item['id'],'start':1,'end':5,'sampling':'overview','max_frames':2,'width':320})['videos'][0]
    assert data['transcript_status']=='not_requested' and not data['segments']
    assert data['evidence']=='sampled_frames' and len(data['frames'])==2


def test_explicit_caption_combination_still_supported(clip,monkeypatch):
    e=Evidence();item=e.catalog.share(clip)
    monkeypatch.setattr(e,'transcript_one',lambda *a,**k:{'status':'available','segments':[{'start':1,'end':2,'text':'Example'}]})
    data=e.watch({'source':item['id'],'start':1,'end':5,'sampling':'overview','max_frames':1,'width':320,'include_transcript':True})['videos'][0]
    assert data['segments'][0]['text']=='Example'


def test_completed_frame_visible_before_other_interval_finishes(clip,monkeypatch):
    jobs=Jobs(Catalog());ident,op,folder=register_job(jobs)
    monkeypatch.setenv('VSC_JOB_ID',ident);monkeypatch.setenv('VSC_TASK_DIR',op['folder'])
    e=Evidence();item=e.catalog.share(clip);stages=[]
    def assets(item,existing,duration,token,windows,width,mode,on_ready=None,options=None):
        early=MediaSlice(clip,0,4,0,320,180);later=MediaSlice(clip,7,12,0,320,180)
        on_ready([early])
        result=jobs.status({'job_id':ident,'collection':'frames'})
        assert result['partial'] is True and result['status']=='running'
        assert result['available_frames']==1 and len(result['result']['frames'])==1
        frame=result['result']['frames'][0]
        assert jobs.catalog.frame(frame['frame_id'])
        # A real export can be made while the parent evidence job is running.
        export=Exports(jobs.catalog).create([frame['frame_id']],task_id=op['task_id'])
        assert Exports(jobs.catalog).file(export,'frames.zip')[0].is_file()
        stages.append('early exported')
        on_ready([later]);return [early,later],{'method':'segments'}
    monkeypatch.setattr(e,'_assets',assets)
    result=e.exact_frames({'source':item['id'],'timestamps':[1,9],'width':320})
    assert len(result['videos'][0]['frames'])==2 and stages==['early exported']
    assert (Path(op['folder'])/'frames'/'manifest.json').is_file()
    jobs.close()


def test_status_compact_and_independent_pagination():
    jobs=Jobs(Catalog());ident,op,folder=register_job(jobs)
    video=jobs.catalog.resolve('VSC_TEST_01');jobs.tasks.update(ident,frames_ready=2,frames_total=4)
    atomic_json(folder/'partial-result.json',{'ok':True,'data':{'videos':[{'video_id':video['id'],'title':'Test',
       'frames':[{'frame_id':'one'},{'frame_id':'two'}], 'segments':[{'text':str(i)} for i in range(8)],'description':'x'*5000}]}})
    p=jobs.status({'job_id':ident,'mode':'compact'})
    assert p['available_frames']==2 and 'result' not in p
    unchanged=jobs.status({'job_id':ident,'mode':'compact','since_revision':p['revision']})
    assert unchanged['unchanged'] and len(json.dumps(unchanged))<250
    page=jobs.status({'job_id':ident,'collection':'segments','include_metadata':False,'limit':2})
    assert len(page['result']['segments'])==2 and page['next_offset']==2
    assert 'frames' not in page['result'] and 'description' not in page['result']
    page=jobs.status({'job_id':ident,'collection':'frames','include_metadata':False,'limit':1})
    assert len(page['result']['frames'])==1 and 'segments' not in page['result']
    jobs.close()


def test_invalid_task_cannot_leave_queued_orphan():
    jobs=Jobs(Catalog())
    with pytest.raises(ValueError):jobs.submit('video_info',{'source':'VSC_TEST_01','task_id':'t_'+'f'*24})
    with jobs.catalog.connect() as c:assert c.execute('SELECT count(*) FROM jobs').fetchone()[0]==0
    jobs.close()


def test_sharing_same_range_and_releasing_one_owner_does_not_cancel(monkeypatch):
    broker=AcquisitionBroker(Catalog())
    # Keep synthetic tickets queued; no external acquisition.
    broker.pool.shutdown(wait=True)
    broker.pool=SimpleNamespace(submit=lambda *a,**k:None,shutdown=lambda **k:None)
    source=broker.catalog.resolve('VSC_TEST_01');a='j_'+'1'*32;b='j_'+'2'*32
    req={'source':source['id'],'token':'source-version','duration':100,'width':640,'windows':[[20,30]],'owner':a}
    first=broker.request(req)['tickets'];second=broker.request({**req,'owner':b})['tickets']
    assert first==second and len(first)==1
    broker.release_owner(a)
    status=broker.status(second,b)['acquisitions'][0]
    assert status['status']=='queued' and status['shared_consumers']==1
    broker.release_owner(b);assert broker.tickets[first[0]]['status']=='cancelled'
    broker.close()


def test_overlap_requests_only_missing_dependencies():
    broker=AcquisitionBroker(Catalog());broker.pool.shutdown(wait=True)
    broker.pool=SimpleNamespace(submit=lambda *a,**k:None,shutdown=lambda **k:None)
    source=broker.catalog.resolve('VSC_TEST_01')
    req={'source':source['id'],'token':'same','duration':100,'width':640,'windows':[[20,30]],'owner':'j_'+'1'*32}
    first=broker.request(req)['tickets']
    other=broker.request({**req,'windows':[[25,35]],'owner':'j_'+'2'*32})['tickets']
    assert first[0] in other and len(other)==2
    new=next(broker.tickets[i] for i in other if i!=first[0]);assert new['start']==30 and new['end']==35
    broker.close()


def test_shared_request_does_not_reuse_inferior_quality():
    broker=AcquisitionBroker(Catalog());broker.pool.shutdown(wait=True)
    broker.pool=SimpleNamespace(submit=lambda *a,**k:None,shutdown=lambda **k:None)
    req={'source':'VSC_TEST_01','token':'same','duration':100,'width':640,'windows':[[20,30]],'owner':'j_'+'1'*32}
    first=broker.request(req)['tickets'];refine=broker.request({**req,'width':1600,'owner':'j_'+'2'*32})['tickets']
    assert not set(first)&set(refine)
    broker.close()


def test_export_preserves_actual_image_bytes_and_manifest(frames):
    e,item,images=frames;mgr=Exports(e.catalog);ident=mgr.create([f['frame_id'] for f in images])
    path,meta=mgr.file(ident,'frames.zip')
    with zipfile.ZipFile(path) as z:
        manifest=json.loads(z.read('manifest.json'));assert len(manifest['frames'])==2
        for f in manifest['frames']:
            raw=z.read(f['filename']);assert hashlib.sha256(raw).hexdigest()==f['sha256']
            assert raw==Path(e.catalog.frame(f['frame_id'])['path']).read_bytes()
            assert f['decoded_seconds'] is not None and f['source_url'] is None
    assert meta['bytes']==path.stat().st_size


def test_export_permission_revocation_and_expiration(frames):
    e,item,images=frames;mgr=Exports(e.catalog);ident=mgr.create([images[0]['frame_id']])
    url=mgr.link(ident,'frames.zip',ORIGIN);u=urlsplit(url);q=parse_qs(u.query)
    assert mgr.authorized_file(ident,'frames.zip',q['expires'][0],q['signature'][0],ORIGIN)
    for name,ex,sig,origin in [('../private',q['expires'][0],q['signature'][0],ORIGIN),
          ('frames.zip',str(int(time.time())-10),q['signature'][0],ORIGIN),
          ('frames.zip',q['expires'][0],'0'*64,ORIGIN),
          ('frames.zip',q['expires'][0],q['signature'][0],'https://new.trycloudflare.com')]:
        with pytest.raises((PermissionError,ValueError)):mgr.authorized_file(ident,name,ex,sig,origin)
    revoke_all()
    with pytest.raises(PermissionError):mgr.authorized_file(ident,'frames.zip',q['expires'][0],q['signature'][0],ORIGIN)
    renewed=urlsplit(mgr.link(ident,'frames.zip',ORIGIN));q=parse_qs(renewed.query)
    e.catalog.unshare(item['id'])
    with pytest.raises(PermissionError):mgr.authorized_file(ident,'frames.zip',q['expires'][0],q['signature'][0],ORIGIN)


def test_export_can_be_opened_over_quick_gateway_and_resumed(frames,tmp_path):
    e,item,images=frames;jobs=Jobs(e.catalog);rpc=Rpc(jobs);g=Gateway(rpc);g.auth.activate(ORIGIN)
    thread=threading.Thread(target=g.serve_forever,daemon=True);thread.start()
    try:
        result=rpc.call('export_video_frames',{'frame_ids':[f['frame_id'] for f in images]},origin=ORIGIN)
        data=result['structuredContent'];entry=next(x for x in data['files'] if x['name']=='frames.zip')
        u=urlsplit(entry['download_url']);path=u.path+'?'+u.query
        def read(range=None,method=None):
            headers={'Host':urlsplit(ORIGIN).netloc}
            if range:headers['Range']=range
            return urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
                urllib.request.Request('http://127.0.0.1:'+str(g.server_port)+path,headers=headers,method=method),timeout=5)
        with read('bytes=0-99') as response:assert response.status==206;part=response.read()
        with read('bytes=100-') as response:part+=response.read()
        assert hashlib.sha256(part).hexdigest()==entry['sha256']
        with read(method='HEAD') as response:assert not response.read() and int(response.headers['Content-Length'])==len(part)
        # This is a real byte transfer, then open/inspect an actual exported image.
        with zipfile.ZipFile(io.BytesIO(part)) as z:
            manifest=json.loads(z.read('manifest.json'));picture=z.read(manifest['frames'][0]['filename'])
            from PIL import Image
            with Image.open(io.BytesIO(picture)) as image:assert image.size==(320,180)
        (tmp_path/'retrieved-frame.jpg').write_bytes(picture)
        assert result['content'][1]['type']=='resource_link'
    finally:g.shutdown();g.server_close();jobs.close();thread.join(timeout=2)


def test_export_links_follow_current_origin_without_reacquisition(frames):
    e,item,images=frames;jobs=Jobs(e.catalog);rpc=Rpc(jobs)
    first=rpc.call('export_video_frames',{'frame_ids':[images[0]['frame_id']]},origin=ORIGIN)['structuredContent']
    other=rpc.call('get_export_links',{'export_id':first['export_id']},origin='https://new-address.trycloudflare.com')['structuredContent']
    assert first['files'][0]['sha256']==other['files'][0]['sha256']
    assert all(f['download_url'].startswith('https://new-address.trycloudflare.com/') for f in other['files'])
    jobs.close()


def test_exports_do_not_accept_arbitrary_file_paths(frames):
    e,item,images=frames;mgr=Exports(e.catalog);ident=mgr.create([images[0]['frame_id']])
    with pytest.raises(ValueError):mgr.file(ident,'../../config.json')
    with pytest.raises(ValueError):mgr.create(['/etc/passwd'])
    with pytest.raises(ValueError):mgr.file('../escape','manifest.json')


def test_export_resource_read_contains_real_bytes(frames):
    e,item,images=frames;mgr=Exports(e.catalog);ident=mgr.create([images[0]['frame_id']])
    resource=mgr.resource(ident,'manifest.json')
    assert resource['mimeType']=='application/json'
    assert json.loads(base64.b64decode(resource['blob']))['frames'][0]['frame_id']==images[0]['frame_id']


def test_frame_pagination_stable_when_final_result_sorted_differently(frames):
    e,item,images=frames;jobs=Jobs(e.catalog);ident,op,folder=register_job(jobs)
    later,earlier=images[1],images[0]
    atomic_json(folder/'partial-result.json',{'ok':True,'data':{'videos':[{'video_id':item['id'],'frames':[later,earlier]}]}})
    first=jobs.status({'job_id':ident,'collection':'frames','limit':1})
    assert first['result']['frames'][0]['frame_id']==later['frame_id']
    atomic_json(folder/'result.json',{'ok':True,'data':{'videos':[{'video_id':item['id'],'frames':[earlier,later]}]}})
    jobs._update(ident,'completed','Done')
    second=jobs.status({'job_id':ident,'collection':'frames','offset':first['next_offset'],'limit':1})
    assert second['result']['frames'][0]['frame_id']==earlier['frame_id']
    assert second['next_offset'] is None
    jobs.close()


def test_job_recovery_lists_task_and_revision():
    jobs=Jobs(Catalog());ident,op,folder=register_job(jobs)
    value=jobs.list_public({'limit':10})['jobs'][0]
    assert value['task_id']==op['task_id'] and value['revision']>=1
    assert 'folder' not in value
    jobs.close()


def test_export_into_document_contains_exact_retrieved_frame(frames,tmp_path):
    docx=pytest.importorskip('docx')
    e,item,images=frames;exports=Exports(e.catalog);export=exports.create([images[0]['frame_id']])
    descriptor=exports.describe(export)
    image=next(f for f in descriptor['files'] if f['mime_type']=='image/jpeg')
    retrieved=base64.b64decode(exports.resource(export,image['name'])['blob'])
    document=docx.Document();document.add_heading('Source-frame export check',level=1)
    document.add_paragraph('Synthetic local video; requested timestamp '+str(images[0].get('requested_seconds')))
    document.add_picture(io.BytesIO(retrieved),width=docx.shared.Inches(5))
    target=tmp_path/'inserted.docx';document.save(target)
    with zipfile.ZipFile(target) as z:
        media=[n for n in z.namelist() if n.startswith('word/media/')]
        assert len(media)==1 and z.read(media[0])==retrieved


def test_local_watch_pack_uses_real_grouped_decoder(clip,tmp_path):
    import ai_pack
    from PIL import Image
    times=[0.2,0.4,0.6,0.8,1.0,1.2]
    output=tmp_path/'pack';output.mkdir()
    files=[output/f'{i}.jpg' for i in range(len(times))];progress=[]
    ai_pack.extract_full_frames('ffmpeg',clip,times,files,progress=progress.append,workers=2)
    assert len(files)==6 and all(p.is_file() for p in files)
    assert progress[-1]==1.0
    assert all(Image.open(p).size==(320,180) for p in files)


def test_local_watch_pack_cancellation_stops_before_decode(clip,tmp_path):
    import ai_pack
    stop=threading.Event();stop.set()
    with pytest.raises(InterruptedError):
        ai_pack.extract_full_frames('ffmpeg',clip,[1],[tmp_path/'cancel.jpg'],stop_event=stop)
    assert not (tmp_path/'cancel.jpg').exists()
