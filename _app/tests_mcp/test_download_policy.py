"""Controlled transfer tests. Use temporary files and never reach a video host."""
from pathlib import Path
import hashlib
import threading
import pytest

import download_policy as policy
import video_screenshot_compiler as core
from vsc_mcp.schema import BY_NAME, validate

A, B = policy.ARIA, policy.OMM


def test_switch_margin_slowdown_revisit_and_failure():
    state = {}
    assert policy.choose(state) == A
    policy.observe(state, A, 100)
    assert policy.choose(state) == B
    policy.observe(state, B, 112)
    assert policy.choose(state) == A
    policy.observe(state, B, 150)
    assert policy.choose(state) == B
    for _ in range(policy.REVISIT):
        policy.observe(state, B, 140)
    assert policy.choose(state) == A
    policy.observe(state, A, 100)
    policy.observe(state, B, 60)
    assert policy.choose(state) == A
    policy.observe(state, A, 90, [B])
    for _ in range(3):
        assert policy.choose(state) == A
        policy.observe(state, A, 100)
    assert policy.choose(state) == B


def test_profiles_are_private_separate_and_expire(tmp_path, monkeypatch):
    store = tmp_path/'rates.sqlite3'
    fmt = dict(url='https://example.org/unpublished', filesize=256*1024**2)
    policy.record(store, fmt, A, 128000)
    assert policy.choose(policy.read(store, fmt)) == B
    assert policy.read(store, {'filesize':12*1024**2}) == {}
    assert b'unpublished' not in store.read_bytes()
    now = policy.time.time()
    monkeypatch.setattr(policy.time,'time',lambda:now+policy.WEEK+1)
    assert not policy.read(store, fmt)


def test_activity_watchdog(tmp_path, monkeypatch):
    clock = [0]
    monkeypatch.setattr(policy.time,'monotonic',lambda:clock[0])
    active = policy.Activity(tmp_path)
    active.check()
    clock[0] = 59
    (tmp_path/'source.mp4.part').write_bytes(b'partial')
    active.check()
    clock[0] += 59
    active.check()
    (tmp_path/'source.mp4.part.aria2').write_bytes(b'bookkeeping')
    clock[0] += 2
    with pytest.raises(TimeoutError):
        active.check()


@pytest.fixture
def transport(tmp_path, monkeypatch):
    monkeypatch.setattr(core,'PERFORMANCE_FILE',tmp_path/'history.json')
    monkeypatch.setattr(core,'find_aria2c',lambda:'aria2c')
    monkeypatch.setattr(core,'find_ffmpeg',lambda:'ffmpeg')
    monkeypatch.setattr(core,'inspect_video',lambda exe,p:(p.read_bytes()==b'data',''))
    fmt=dict(height=720,format_id='test',filesize=4,ext='mp4',url='https://example.org/mock',
             protocol='https',vcodec='avc1',acodec='none')
    calls, results = [], {}
    def write(which, count, path):
        calls.append((which,count))
        data=results.get(which,b'data')
        if isinstance(data,Exception):
            raise data
        path.write_bytes(data)
        return path
    def ordinary(url,root,extra,**kw):
        which='native' if kw['force_native'] else A
        return write(which,kw.get('connection_count'),Path(root)/'source.mp4')
    def ranged(info,fmt,dest,**kw):
        count=kw['connection_count']
        write(B,count,dest)
        return {'connections':count}
    monkeypatch.setattr(core,'_run_video_download_once',ordinary)
    monkeypatch.setattr(core,'omm_style_download_isolated',ranged)
    def get(**kwargs):
        return core.download_best_video('https://www.youtube.com/watch?v=VSC_TEST_01',
                                        tmp_path,[],info={'formats':[fmt]},**kwargs)
    return get, calls, results


def test_learns_without_repeating_a_success(transport):
    get,calls,results=transport
    get()
    get()
    assert calls==[(A,16),(B,4)]


@pytest.mark.parametrize('bad',[b'bad',b'junk',TimeoutError(),RuntimeError()])
def test_incomplete_corrupt_stalled_or_failed_switch_once(transport,bad):
    get,calls,results=transport
    results[A]=bad
    report={}
    assert get(transfer=report).read_bytes()==b'data'
    assert calls==[(A,16),(B,4)]
    assert report['fallback'] and report['failed_methods']==['aria2']
    assert report['downloader']=='omm' and report['file_bytes']==4
    get()
    assert calls[-1]==(B,4)


def test_automatic_reverse_switch_and_last_resort(transport):
    get,calls,results=transport
    get()
    results[B]=RuntimeError()
    get()
    assert calls==[(A,16),(B,4),(A,16)]
    results[A]=RuntimeError()
    report={}
    get(transfer=report)
    assert calls[-3:]==[(A,16),(B,4),('native',None)]
    assert report['downloader']=='yt-dlp' and report['fallback']


def test_stop_and_disk_errors_do_not_retry_or_replace(transport,tmp_path):
    get,calls,results=transport
    old=tmp_path/'source.mp4'
    old.write_bytes(b'original')
    for exc in (InterruptedError(), PermissionError()):
        results[A]=exc
        with pytest.raises(type(exc)):
            get()
    cancelled=threading.Event()
    cancelled.set()
    with pytest.raises(InterruptedError):
        get(stop_event=cancelled)
    assert calls==[(A,16),(A,16)]
    assert old.read_bytes()==b'original' and not core.transfer_store().exists()


@pytest.mark.parametrize('engine,n,label',[('aria2',8,A),('omm',16,B),('auto',4,B),('auto',12,A)])
def test_explicit_requests_never_train_or_fall_back(transport,engine,n,label):
    get,calls,results=transport
    report={}
    get(downloader=engine,connections=n,transfer=report)
    assert calls==[(label,n)] and not core.transfer_store().exists()
    assert report['sha256']==hashlib.sha256(b'data').hexdigest()
    assert report['configured_connections']==n and report['elapsed_seconds']>0
    results[label]=RuntimeError('private URL')
    with pytest.raises(RuntimeError,match='No fallback'):
        get(downloader=engine,connections=n)
    assert calls==[(label,n)]*2


@pytest.mark.parametrize('opts',[{'connections':0},{'connections':17},{'connections':True},
    {'downloader':'invalid'},{'downloader':'aria2','acquisition':'segments'},
    {'fresh_download':True},{'fresh_download':True,'acquisition':'full'}])
def test_invalid_overrides_rejected_before_submission(opts):
    with pytest.raises(ValueError):
        validate(dict(source='VSC_TEST_01',**opts),BY_NAME['watch_video']['inputSchema'])
