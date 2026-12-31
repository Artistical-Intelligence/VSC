"""Selective acquisition regressions. Synthetic media only; no provider credentials."""
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time

import pytest

APP=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(APP))
import ai_pack
from vsc_mcp import backend, selective, schema
from vsc_mcp.common import Catalog, atomic_json, fingerprint, save_config, state_root


@pytest.fixture(autouse=True)
def isolation(tmp_path,monkeypatch):
    monkeypatch.setenv('VSC_MCP_STATE',str(tmp_path/'state'))
    save_config({'autostart':False})


@pytest.fixture(scope='module')
def clip(tmp_path_factory):
    if not shutil.which('ffmpeg') or not shutil.which('ffprobe'):pytest.skip('FFmpeg required')
    p=tmp_path_factory.mktemp('range-media')/'source.mp4'
    subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','testsrc2=size=320x180:rate=10:duration=30',
        '-c:v','libx264','-g','40','-keyint_min','40','-sc_threshold','0','-pix_fmt','yuv420p',str(p)],check=True)
    return p


def test_merge_and_subtract():
    assert selective.merge_intervals([(3,5),(1,3),(8,10)])==[(1,5),(8,10)]
    assert selective.subtract_intervals([(1,10)],[(2,3),(5,7)])==[(1,2),(3,5),(7,10)]
    assert selective.subtract_intervals([(1,3),(7,10)],[(0,12)])==[]


@pytest.mark.parametrize('ranges',[[(2,1)],[(0,0)],[(0,float('inf'))],[(-1,2)],[(float('nan'),3)]])
def test_bad_intervals(ranges):
    with pytest.raises(ValueError):selective.merge_intervals(ranges)


def test_planner_uses_missing_not_entire_requested_range():
    p=selective.choose_acquisition([(0,1000)],[(0,980)],1000,total_bytes=100000)
    assert p['method']=='segments' and p['missing_seconds']==20 and p['estimated_segment_payload_bytes']==2000
    assert selective.choose_acquisition([(0,1000)],[],1000)['method']=='full'
    assert selective.choose_acquisition([(0,1000)],[],1000,'segments')['method']=='segments'
    assert selective.choose_acquisition([(10,11)],[],1000,'full')['method']=='full'
    assert selective.choose_acquisition([(10,11)],[(0,20)],1000)['method']=='cache'


def test_neighbor_windows_and_bounded_batches():
    assert selective.request_windows([10,12],100)==[(7,16)]
    assert len(selective.split_windows([(0,1000)]))==4
    assert selective.group_times([0,.1,.2,20,20.5,60])==[[0,.1,.2],[20,20.5],[60]]


def formats():
    return {'formats':[{'format_id':str(w),'url':f'https://r1.googlevideo.com/videoplayback?format={w}',
                        'protocol':'https','vcodec':'avc1','width':w,'height':h,'tbr':500}
                       for w,h in [(640,360),(1280,720),(1920,1080)]]}


def test_preview_and_detail_choose_real_source_resolution():
    info=formats()
    assert selective.select_format(info,640,1080)['width']==640
    assert selective.select_format(info,768,1080)['width']==1280
    assert selective.select_format(info,1600,1080)['width']==1920
    assert selective.select_format(info,2560,720)['width']==1280


@pytest.mark.parametrize('url',['file:///etc/passwd','http://r1.googlevideo.com/video',
    'https://127.0.0.1/video','https://googlevideo.com.evil.test/video',
    'https://u:p@r1.googlevideo.com/video','https://r1.googlevideo.com:8080/video'])
def test_no_untrusted_media_destinations(url):
    with pytest.raises(ValueError):selective._public_media_url(url)


def test_range_command_preserves_clock_and_never_encodes(tmp_path):
    cmd=selective.range_command('ffmpeg','https://r1.googlevideo.com/video',100.5,108.5,tmp_path/'x.mkv',
                                headers={'User-Agent':'VSC','Authorization':'Do not forward'})
    assert '-copyts' in cmd and '-start_at_zero' in cmd and '-to' in cmd and '-t' not in cmd
    assert cmd[cmd.index('-c:v')+1]=='copy' and '-an' in cmd and '-vf' not in cmd
    assert not any('Do not forward' in x for x in cmd)
    assert cmd[cmd.index('-tls_verify')+1]=='1'
    with pytest.raises(ValueError):
        selective.range_command('ffmpeg','https://r1.googlevideo.com/v',1,2,tmp_path/'x.mkv',headers={'Referer':'ok\r\nInjected: header'})


@pytest.mark.parametrize('shifted',[False,True])
def test_real_partial_frames_match_full_source_and_clocks(clip,tmp_path,shifted):
    source=clip
    if shifted:
        source=tmp_path/'shifted.mkv'
        subprocess.run(['ffmpeg','-v','error','-itsoffset','100','-i',str(clip),'-c','copy',str(source)],check=True)
    part=tmp_path/'part.mkv'
    cmd=selective.range_command('ffmpeg',source,10.5,15.5,part,network=False)
    subprocess.run(cmd,check=True)
    clock=selective.packet_clock('ffprobe',part)
    assert clock['origin']==8 and clock['first']<=10.5 and clock['end']>=15.5
    assets=[selective.MediaSlice(source,0,30,0,320,180),
            selective.MediaSlice(part,10.5,15.5,clock['origin'],320,180,True)]
    outputs=[selective.decode_frames('ffmpeg',a,[10.5,10.52,11.1,13.27],640,tmp_path/str(i)) for i,a in enumerate(assets)]
    for a,b in zip(*outputs):
        assert a[:2]==b[:2]
        assert hashlib.sha256(a[2].read_bytes()).digest()==hashlib.sha256(b[2].read_bytes()).digest()
    assert outputs[0][1][1]==10.6


def remote_engine(clip,monkeypatch):
    e=backend.Evidence();item=e.catalog.resolve('VSC_TEST_01')
    item=e.catalog.upsert(item['source'],title='Synthetic source',meta={'duration':30})
    info={'duration':30,'formats':[{'format_id':'test','url':'https://r1.googlevideo.com/video',
                'protocol':'https','vcodec':'avc1','width':320,'height':180,'filesize':clip.stat().st_size}]}
    monkeypatch.setattr(e,'inspect',lambda *a,**k:(e.catalog.get(item['id']),info))
    calls=[];original=selective.range_command
    def command(ffmpeg,url,start,end,out,headers=None,byte_limit=None,network=True):
        calls.append((start,end))
        return original(ffmpeg,clip,start,end,out,byte_limit=byte_limit,network=False)
    monkeypatch.setattr(selective,'range_command',command)
    return e,item,calls


def test_partial_cache_overlap_and_frame_cache(clip,monkeypatch):
    e,item,calls=remote_engine(clip,monkeypatch)
    v=e.exact_frames({'source':item['id'],'timestamps':[5],'width':320,'acquisition':'segments'})['videos'][0]
    assert v['acquisition']['method']=='segments' and len(calls)==1
    assert not e.catalog.get(item['id'])['path'] # A range never masquerades as a full video.
    first=calls[0]
    again=e.exact_frames({'source':item['id'],'timestamps':[5],'width':320})['videos'][0]
    assert again['acquisition']['method']=='cache' and len(calls)==1 and again['frames'][0]['cached']
    v=e.exact_frames({'source':item['id'],'timestamps':[10],'width':320,'acquisition':'segments'})['videos'][0]
    assert len(calls)==2 and calls[1][0]>=first[1]-.251
    assert calls[1][1]<=14.26
    # Lower-resolution follow-up reuses already produced high-resolution evidence.
    monkeypatch.setattr(e,'inspect',lambda *a,**k:pytest.fail('cached image should not fetch metadata'))
    assert e.exact_frames({'source':item['id'],'timestamps':[10],'width':320})['videos'][0]['frames'][0]['cached']


def test_no_silent_full_fallback(clip,monkeypatch):
    e,item,calls=remote_engine(clip,monkeypatch)
    def failed(*a,**k): return subprocess.CompletedProcess(a,1,'','failed')
    monkeypatch.setattr(selective.ai_pack,'run_cmd',failed)
    monkeypatch.setattr(e,'local_media',lambda *a,**k:pytest.fail('silent full download'))
    with pytest.raises(RuntimeError,match='No full-video fallback'):
        e.exact_frames({'source':item['id'],'timestamps':[8],'width':320,'acquisition':'segments'})
    assert not list((state_root()/'media').rglob('*.json'))


def test_partial_download_permission(clip,monkeypatch):
    e,item,calls=remote_engine(clip,monkeypatch)
    e.settings['allow_url_downloads']=False
    with pytest.raises(ValueError,match='disabled'):
        e.exact_frames({'source':item['id'],'timestamps':[8],'width':320,'acquisition':'segments'})
    assert calls==[]


def test_full_path_works_when_direct_range_formats_unavailable(clip,monkeypatch):
    e,item,calls=remote_engine(clip,monkeypatch)
    monkeypatch.setattr(e,'inspect',lambda *a:(item,{'duration':30,'formats':[]}))
    monkeypatch.setattr(e,'local_media',lambda *a,**k:(item,clip))
    v=e.exact_frames({'source':item['id'],'timestamps':[8],'width':320,'acquisition':'full'})['videos'][0]
    assert v['acquisition']['method']=='full' and calls==[]


def test_frame_cache_reuse_no_decode(clip,monkeypatch):
    item=Catalog().share(clip);e=backend.Evidence()
    first=e.exact_frames({'source':item['id'],'timestamps':[4,4.1,4.3],'width':320})['videos'][0]
    monkeypatch.setattr(selective,'decode_frames',lambda *a,**k:pytest.fail('duplicate decode'))
    second=e.exact_frames({'source':item['id'],'timestamps':[4,4.1,4.3],'width':320})['videos'][0]
    assert [f['frame_id'] for f in first['frames']]==[f['frame_id'] for f in second['frames']]
    assert all(f['cached'] for f in second['frames'])


def test_nearby_frames_single_decode_process(clip,tmp_path,monkeypatch):
    calls=[];original=selective.ai_pack.run_cmd
    def run(cmd,*a,**k):
        if str(cmd[0]).endswith('ffmpeg'):calls.append(cmd)
        return original(cmd,*a,**k)
    # Probe the helper before counting: capability probing is not a decode pass.
    ai_pack.ffmpeg_caps('ffmpeg')
    monkeypatch.setattr(selective.ai_pack,'run_cmd',run)
    result=selective.decode_frames('ffmpeg',selective.MediaSlice(clip,0,30,0,320,180),
                                   [4,4.01,4.02,4.2,4.4,4.6],320,tmp_path/'frames')
    assert len(result)==6 and len(calls)==1
    assert result[1][1]==result[2][1]==4.1


def test_watch_multiple_intervals_and_no_range_encoding(clip,monkeypatch):
    item=Catalog().share(clip);e=backend.Evidence()
    original=selective.ai_pack.run_cmd;commands=[]
    def run(cmd,*a,**k):commands.append(cmd);return original(cmd,*a,**k)
    monkeypatch.setattr(selective.ai_pack,'run_cmd',run)
    v=e.watch({'source':item['id'],'intervals':[{'start':3,'end':6},{'start':20,'end':23}],
               'timestamps':[4.5,21.2],'max_frames':6,'width':320})['videos'][0]
    times=[f['requested_seconds'] for f in v['frames']]
    assert 4.5 in times and 21.2 in times and len(times)<=6
    assert all(3<=t<6 or 20<=t<23 for t in times)
    assert not any('libx264' in cmd for cmd in commands)
    assert not any(any('range.mkv' in str(x) for x in cmd) for cmd in commands)


def test_pin_only_budget(clip):
    item=Catalog().share(clip);e=backend.Evidence()
    v=e.watch({'source':item['id'],'start':3,'end':6,'timestamps':[4.5],'max_frames':1,'sampling':'overview'})['videos'][0]
    assert len(v['frames'])==1 and v['frames'][0]['requested_seconds']==4.5


def test_multiple_interval_budget_requires_representation(clip):
    item=Catalog().share(clip);e=backend.Evidence()
    with pytest.raises(ValueError,match='all pins'):
        e.watch({'source':item['id'],'intervals':[{'start':0,'end':5},{'start':10,'end':15}],
                 'timestamps':[1,2],'max_frames':2})


def test_sparse_overview_reports_limits(clip):
    item=Catalog().share(clip)
    v=backend.Evidence().watch({'source':item['id'],'sampling':'overview','max_frames':4})['videos'][0]
    assert v['sampling']=='overview' and 'not systematically inspected' in v['sampling_note']
    assert len(v['frames'])==4


def test_schema_has_progressive_controls():
    schema.validate({'source':'VSC_TEST_01','intervals':[{'start':'1:00','end':'1:10'}],
                     'acquisition':'segments','sampling':'overview'},schema.BY_NAME['watch_video']['inputSchema'])
    assert schema.BY_NAME['watch_video']['inputSchema']['properties']['width']['default']==768


def test_cache_clear_removes_derived_interval_files_not_original(clip,monkeypatch):
    from vsc_mcp.cache import clear_derived
    e,item,calls=remote_engine(clip,monkeypatch)
    e.exact_frames({'source':item['id'],'timestamps':[8],'width':320,'acquisition':'segments'})
    assert list((state_root()/'media').rglob('*.mkv'))
    clear_derived(e.catalog)
    assert clip.exists() and not list((state_root()/'media').rglob('*.mkv'))
    with e.catalog.connect() as c:assert c.execute('SELECT count(*) FROM frame_details').fetchone()[0]==0


def test_revocation_blocks_cached_remote_intervals(clip,monkeypatch):
    e,item,calls=remote_engine(clip,monkeypatch)
    e.exact_frames({'source':item['id'],'timestamps':[8],'width':320,'acquisition':'segments'})
    e.catalog.unshare(item['id'])
    with pytest.raises(ValueError):e.exact_frames({'source':item['id'],'timestamps':[8]})


def test_range_http_transfer(clip,tmp_path):
    """Exercise real FFmpeg HTTP byte-range seeking against a local origin."""
    large=tmp_path/'http.mp4'
    subprocess.run(['ffmpeg','-v','error','-stream_loop','5','-i',str(clip),'-c','copy',
                    '-movflags','+faststart',str(large)],check=True)
    class Origin(BaseHTTPRequestHandler):
        sent=0
        ranges=[]
        def log_message(self,*a):pass
        def do_GET(self):
            size=large.stat().st_size
            match=re.match(r'bytes=(\d+)-(\d*)',self.headers.get('Range',''))
            start=int(match[1]) if match else 0
            end=min(size-1,int(match[2])) if match and match[2] else size-1
            type(self).ranges.append((start,end))
            self.send_response(206 if match else 200)
            self.send_header('Content-Type','video/mp4');self.send_header('Accept-Ranges','bytes')
            self.send_header('Content-Length',str(end-start+1))
            if match:self.send_header('Content-Range',f'bytes {start}-{end}/{size}')
            self.end_headers()
            try:
                with large.open('rb') as stream:
                    stream.seek(start);remaining=end-start+1
                    while remaining:
                        chunk=stream.read(min(4096,remaining))
                        if not chunk:break
                        self.wfile.write(chunk);self.wfile.flush()
                        type(self).sent+=len(chunk);remaining-=len(chunk)
                        time.sleep(.001)
            except (BrokenPipeError,ConnectionResetError):pass
    server=ThreadingHTTPServer(('127.0.0.1',0),Origin)
    t=threading.Thread(target=server.serve_forever,daemon=True);t.start()
    try:
        url=f'http://127.0.0.1:{server.server_port}/video'
        out=tmp_path/'part.mkv'
        cmd=selective.range_command('ffmpeg',url,120.5,125.5,out,network=False)
        subprocess.run(cmd,check=True,timeout=20)
        clock=selective.packet_clock('ffprobe',out)
        assert clock['first']<=120.5 and clock['end']>=125.5
        assert any(a>0 for a,b in Origin.ranges)
        assert 0<Origin.sent<large.stat().st_size
    finally:server.shutdown();server.server_close();t.join(timeout=2)


def test_repeat_focused_review_reuses_scene_selection(clip,monkeypatch):
    i=Catalog().share(clip);e=backend.Evidence()
    args={'source':i['id'],'start':8,'end':12,'max_frames':3,'width':320}
    first=e.watch(args)['videos'][0]
    monkeypatch.setattr(selective,'scan_range',lambda *a,**k:pytest.fail('repeat scan'))
    monkeypatch.setattr(selective,'decode_frames',lambda *a,**k:pytest.fail('repeat decode'))
    second=e.watch(args)['videos'][0]
    assert second['acquisition']['reused_visual_selection'] is True
    assert [f['frame_id'] for f in first['frames']]==[f['frame_id'] for f in second['frames']]


def test_probe_is_reused_within_request(clip,monkeypatch):
    original=ai_pack.probe_video;calls=[]
    def probe(*a,**k):calls.append(1);return original(*a,**k)
    monkeypatch.setattr(ai_pack,'probe_video',probe)
    e=backend.Evidence();e.probe(clip);e.probe(clip)
    assert len(calls)==1


def test_explicit_transfer_reuse_and_refresh(clip,monkeypatch):
    import shutil
    e,item,calls=remote_engine(clip,monkeypatch)
    def download(url, folder, extra, **kw):
        calls.append((kw['downloader'],kw['connections']))
        kw['transfer'].clear()
        kw['transfer'].update(downloader=kw['downloader'], configured_connections=kw['connections'])
        path=folder/'source.mp4'
        shutil.copyfile(clip,path)
        return path
    monkeypatch.setattr(backend.core,'download_best_video',download)
    request=dict(source=item['id'],timestamps=[3],width=320,acquisition='full',downloader='omm',connections=4)
    v=e.exact_frames(request)['videos'][0]
    assert v['acquisition']['transfer']['downloader']=='omm'
    again=e.exact_frames(request)['videos'][0]
    assert again['acquisition']['method']=='cache' and calls==[('omm',4)]
    v=e.watch(dict(source=item['id'],max_frames=2,width=320,acquisition='full',
                   sampling='overview',downloader='aria2',connections=8,fresh_download=True))['videos'][0]
    assert v['acquisition']['transfer']['configured_connections']==8
    assert calls==[('omm',4),('aria2',8)]
    e.settings['allow_url_downloads']=False
    with pytest.raises(ValueError,match='disabled'):
        e.exact_frames(dict(request,fresh_download=True))
    assert len(calls)==2
