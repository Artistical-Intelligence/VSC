"""Selective visual acquisition, with source-clock-preserving stream copies.

The public MCP accepts YouTube URLs, never direct media URLs. Only yt-dlp-resolved
public YouTube CDN URLs reach FFmpeg. A segment is not registered as a full video.
Native timestamps survive stream copying; frame requests stay on the source clock.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
from functools import lru_cache
import json
import math
from pathlib import Path
import re
import shutil
import tempfile
import time
from urllib.parse import urlparse

import ai_pack
from .common import atomic_json, fingerprint, read_json, state_root

EPS = 1e-5


def merge_intervals(intervals, gap=0.0):
    """Sorted half-open intervals, rejecting non-finite or inverted bounds."""
    values = []
    for start, end in intervals:
        start, end = float(start), float(end)
        if not math.isfinite(start + end) or start < 0 or end <= start:
            raise ValueError('Use nonempty, finite video intervals.')
        values.append((start, end))
    out = []
    for start, end in sorted(values):
        if out and start <= out[-1][1] + gap + EPS:
            out[-1] = (out[-1][0], max(end, out[-1][1]))
        else:
            out.append((start, end))
    return out


def subtract_intervals(wanted, covered):
    remaining = merge_intervals(wanted)
    for left, right in merge_intervals(covered):
        out = []
        for start, end in remaining:
            if right <= start + EPS or left >= end - EPS:
                out.append((start, end))
            else:
                if left > start + EPS: out.append((start, left))
                if right < end - EPS: out.append((right, end))
        remaining = out
    return remaining


def request_windows(times, duration, padding=3.0):
    """A little context is reusable for subsequent visual questions."""
    return merge_intervals([(max(0.0, t-padding), min(duration, t+padding+1.0))
                            for t in times], gap=2.0)


def split_windows(intervals, maximum=300.0):
    result = []
    for start, end in intervals:
        while end-start > maximum + EPS:
            result.append((start, start+maximum))
            start += maximum
        if end > start + EPS: result.append((start, end))
    return result


def choose_acquisition(wanted, covered, duration, mode='auto', total_bytes=None, performance=None, limits=None):
    """Cost the missing material. Never promote a long sparse request to full.

    Throughput is only an estimate unless a saved transfer rate is available.
    Unknown size does not grant permission for a large full-source download.
    """
    if mode not in ('auto','segments','full'):raise ValueError('Choose auto, segments, or full acquisition.')
    duration=float(duration)
    if not math.isfinite(duration) or duration<=0:raise ValueError('A finite source duration is required.')
    missing=subtract_intervals(wanted,covered);seconds_missing=sum(b-a for a,b in missing)
    try:size=max(0,int(total_bytes or 0))
    except (ValueError,TypeError,OverflowError):size=0
    perf=performance or {};limits=limits or {}
    rate=max(64*1024,float(perf.get('full_bytes_per_second') or 8*1024**2))
    range_rate=max(64*1024,float(perf.get('range_bytes_per_second') or rate*.65))
    overhead=max(.1,float(perf.get('request_overhead_seconds') or 2.0))
    bytes_per_second=size/duration if size else 256*1024
    # Bounded coalescing: don't cross a huge gap or reacquire most cached material.
    gap=min(6.0,overhead*range_rate/max(1,bytes_per_second))
    requests=split_windows(merge_intervals(missing,gap=gap),120.0)
    payload=sum(b-a for a,b in requests)*bytes_per_second
    partial_time=payload/range_rate+overhead*len(requests)
    full_time=(size if size else duration*bytes_per_second)/rate+overhead
    bounded=(duration<=float(limits.get('max_seconds',1800)) and
             (size<=int(limits.get('max_bytes',512*1024**2)) if size else duration<=120))
    whole_requested=(seconds_missing>=duration*.80 and duration<=float(limits.get('max_seconds',1800))
                     and (size if size else duration*bytes_per_second)<=int(limits.get('max_bytes',512*1024**2)))
    expansion_ok=not covered or seconds_missing>=duration*.20
    if not missing:method,reason='cache','Requested coverage is already cached at sufficient resolution.'
    elif mode=='full':method,reason='full','Full source explicitly requested.'
    elif mode=='auto' and expansion_ok and (bounded or whole_requested) and partial_time>=full_time*.95:
        method,reason='full','A bounded full source is estimated to finish sooner than the missing range requests.'
    else:method,reason='segments','Retrieve only missing ranges; source-size and scope safeguards favor bounded acquisition.'
    return {'method':method,'reason':reason,'missing':requests,'missing_seconds':seconds_missing,
            'estimated_request_overhead_seconds':overhead*len(requests),'estimated_full_bytes':size or None,
            'estimated_segment_payload_bytes':int(size*seconds_missing/duration) if size else None,
            'estimated_full_seconds':round(full_time,3),'estimated_segment_seconds':round(partial_time,3),
            'estimate_source':perf.get('source','conservative first-run heuristic'),
            'full_auto_bounded':bounded,'estimate_note':'Estimates exclude uncertain server overhead; cached file size is not network bytes.'}


@lru_cache(maxsize=16)
def http_seek_options(ffmpeg):
    """Probe the installed executable, not online docs for a different version."""
    try:
        r=ai_pack.run_cmd([ffmpeg,'-hide_banner','-h','protocol=http'],timeout=15)
        text=(r.stdout or '')+(r.stderr or '')
        if r.returncode:return []
        options=[]
        for name,value in [('multiple_requests','1'),('request_size','1048576'),
                           ('initial_request_size','1048576'),('short_seek_size','1048576')]:
            if re.search(r'(?m)^\s*-'+name+r'\s',text):options.extend(['-'+name,value])
        return options
    except Exception:return []


def compatible_performance(fmt):
    """Read saved transfer rates from older versions for full downloads only."""
    try:
        import video_screenshot_compiler as core
        state=core.policy.read(core.transfer_store(),fmt)
        if state:
            rate=state.get(core.policy.choose(state),{}).get('rate')
            if rate and 0<float(rate)<1e11:
                return {'full_bytes_per_second':float(rate),'source':'recent full transfers of similar size'}
        history=core.load_performance_history();profiles=history.get('download_profiles') or {}
        for key in core.download_profile_keys(fmt):
            row=profiles.get(key,{})
            rate=(row.get('preferred_configuration') or {})
            # Older files have configuration as a string, not a metric object.
            measured=row.get('avg_bps') or (rate.get('avg_bps') if isinstance(rate,dict) else (row.get('configurations',{}).get(str(rate),{}).get('ema_bps')))
            if measured and 0<float(measured)<1e11:
                return {'full_bytes_per_second':float(measured),'source':'saved full-transfer rate; range estimate remains conservative'}
    except (TypeError,ValueError,KeyError,AttributeError):pass
    return {}


def _public_media_url(url):
    """Do not let an untrusted metadata field turn FFmpeg into a local-file reader."""
    u = urlparse(str(url))
    host = (u.hostname or '').lower()
    if (u.scheme != 'https' or u.username or u.password or u.port not in (None,443)
        or not any(host == d or host.endswith('.'+d) for d in ('googlevideo.com','youtube.com','youtube-nocookie.com'))):
        raise ValueError('The resolved media is not on an approved public YouTube media host.')
    return str(url)


def select_format(info, width, max_height):
    candidates = []
    for fmt in info.get('formats') or []:
        if not isinstance(fmt,dict) or not fmt.get('url') or fmt.get('vcodec') in (None,'none'):
            continue
        if fmt.get('has_drm') or fmt.get('protocol') not in ('https','http','m3u8_native','m3u8','http_dash_segments',None):
            continue
        try:
            w,h = int(fmt.get('width') or 0), int(fmt.get('height') or 0)
            _public_media_url(fmt['url'])
        except (ValueError,TypeError): continue
        if w <= 0 or h <= 0 or h > max_height: continue
        candidates.append(fmt)
    if not candidates:
        raise RuntimeError('No directly seekable public video format is available within the resolution limit. '
                           'A full-video request may work with this source.')
    satisfying = [f for f in candidates if int(f['width']) >= width]
    pool = satisfying or candidates
    def key(f):
        pixels = int(f['width'])*int(f['height'])
        # Prefer a smaller adequate representation; H.264 reduces software decode
        # overhead when spatial resolution is equal. Never upscale a poor source.
        codec = 0 if str(f.get('vcodec','')).startswith(('avc','h264')) else 1
        return (pixels if satisfying else -pixels, 0 if f.get('acodec') in ('none',None) else 1, codec, float(f.get('tbr') or 1e9))
    return min(pool,key=key)


def range_command(ffmpeg, source, start, end, out, headers=None, byte_limit=None, network=True):
    """Stream-copy a bounded interval; retain its original, normalized PTS.

    With copyts, -to is an absolute OUTPUT clock endpoint. Using -t=end-start
    would incorrectly truncate an interval late in the source. -start_at_zero
    normalizes a non-zero source origin without resetting the requested range.
    """
    start,end = float(start),float(end)
    if not math.isfinite(start+end) or not 0 <= start < end:
        raise ValueError('Invalid video download interval.')
    command = [ffmpeg,'-hide_banner','-loglevel','error','-nostdin','-y']
    if network:
        source = _public_media_url(source)
        command += ['-rw_timeout','20000000','-protocol_whitelist','https,tls,tcp,crypto',
                    '-tls_verify','1'] + http_seek_options(ffmpeg)
        safe_headers = []
        for k,v in (headers or {}).items():
            if k.lower() in ('user-agent','referer','origin','accept','accept-language'):
                if '\r' in str(v) or '\n' in str(v): raise ValueError('Invalid media request header.')
                safe_headers.append(f'{k}: {v}\r\n')
        if safe_headers: command += ['-headers',''.join(safe_headers)]
    command += ['-copyts','-start_at_zero','-ss',f'{start:.6f}','-i',str(source),
                '-to',f'{end:.6f}','-map','0:V:0','-an','-sn','-dn',
                '-c:v','copy','-avoid_negative_ts','disabled','-map_metadata','-1']
    if byte_limit is not None: command += ['-fs',str(max(1,int(byte_limit)))]
    command += ['-f','matroska',str(out)]
    return command


def packet_clock(ffprobe, path):
    """Read actual presentation bounds, not Matroska's absolute duration field."""
    r = ai_pack.run_cmd([ffprobe,'-v','error','-select_streams','v:0','-show_entries',
        'packet=pts_time,duration_time:stream=width,height:format=start_time',
        '-of','json',str(path)],timeout=180)
    if r.returncode: raise RuntimeError('Downloaded interval is not readable video.')
    try:
        data = json.loads(r.stdout)
        frames = [(float(p['pts_time']),float(p.get('duration_time') or 0))
                  for p in data.get('packets',[]) if p.get('pts_time') is not None]
        frames = [(t,d) for t,d in frames if math.isfinite(t+d)]
        stream = data['streams'][0]
        origin = float((data.get('format') or {}).get('start_time') or min(t for t,d in frames))
        if not frames or not math.isfinite(origin): raise ValueError()
    except (ValueError,KeyError,IndexError,TypeError):
        raise RuntimeError('The interval has no verifiable source timestamps.')
    pts=sorted(set(t for t,d in frames))
    steps=[b-a for a,b in zip(pts,pts[1:]) if b>a]
    inferred=min(steps) if steps else 0.0
    return {'origin':origin,'first':min(t for t,d in frames),
            'last':max(t for t,d in frames),'end':max(t+(d if d>0 else inferred) for t,d in frames),
            'width':int(stream.get('width') or 0),'height':int(stream.get('height') or 0)}


@dataclass(frozen=True)
class MediaSlice:
    path: Path
    start: float
    end: float
    origin: float = 0.0  # Source time corresponding to input demuxer's start_time.
    width: int = 0
    height: int = 0
    partial: bool = False

    def includes(self, at):
        return self.start-EPS <= at < self.end


class Segments:
    """Validated per-range cache. No whole-video lock during network operations."""
    def __init__(self, engine, item, duration, token):
        self.engine,self.item,self.duration,self.token = engine,item,float(duration),token
        self.folder = state_root()/'media'/item['id']/'sections'

    def cached(self, width, height_limit):
        values=[]
        if not self.folder.exists(): return values
        if self.folder.is_symlink(): raise ValueError('Managed segment folder was replaced by a link.')
        for manifest in self.folder.glob('*.json'):
            try:
                raw=read_json(manifest,{})
                p=manifest.with_suffix('.mkv')
                if (raw.get('source_token') != self.token or raw.get('schema') != 1 or not p.is_file()
                    or p.is_symlink() or p.resolve().parent != self.folder.resolve()
                    or fingerprint(p) != raw.get('fingerprint')): continue
                # A source that cannot satisfy width may still be the best available
                # at the owner's configured ceiling. Record that explicitly.
                quality_ok = raw['width']>=width or (raw.get('best_at_limit') and raw.get('height_limit')==height_limit)
                if not quality_ok: continue
                if not 0<=raw['start']<raw['end']<=self.duration+.1: continue
                values.append(MediaSlice(p,raw['start'],raw['end'],raw['origin'],raw['width'],raw['height'],True))
                if time.time()-raw.get('last_used',raw.get('created',0))>3600:
                    raw['last_used']=time.time();atomic_json(manifest,raw)
            except (OSError,ValueError,TypeError,KeyError): continue
        return values

    def acquire(self,wanted,width,mode='auto',on_ready=None,options=None):
        height_limit=int(self.engine.settings['download_height'])
        cached=[] if (options or {}).get('fresh_download') else self.cached(width,height_limit)
        covered=[(a.start,a.end) for a in cached]
        limits={'max_bytes':self.engine.settings.get('max_auto_full_mb',512)*1024**2,
                'max_seconds':self.engine.settings.get('max_auto_full_seconds',1800)}
        preliminary=choose_acquisition(wanted,covered,self.duration,mode,limits=limits)
        if cached and on_ready:on_ready(cached)
        if preliminary['method']=='cache':return cached,preliminary
        if not self.engine.settings['allow_url_downloads']:raise ValueError('Requested visuals are not cached and remote downloads are disabled by the owner.')
        self.engine._check_quota();item,info=self.engine.inspect(self.item['id'])
        if not info:raise RuntimeError('Public metadata is required to retrieve missing video intervals.')
        try:fmt=select_format(info,width,height_limit)
        except RuntimeError:
            if preliminary['method']!='full':raise
            fmt=None
        size=(fmt.get('filesize') or fmt.get('filesize_approx')) if fmt else None
        if not size and fmt and fmt.get('tbr'):size=float(fmt['tbr'])*1000*self.duration/8
        plan=choose_acquisition(wanted,covered,self.duration,mode,size,compatible_performance(fmt or {}),limits)
        if plan['method']=='full':
            transfer={}
            item,p=self.engine.local_media(item['id'],max_height=int(fmt['height']) if fmt else height_limit,
                                           options=options,transfer=transfer)
            if transfer.get('downloader')=='cache':
                plan.update(method='cache', reason='Reused a saved full video.')
            elif transfer:
                plan['transfer']=transfer
            probe=self.engine.probe(p)
            full=MediaSlice(p,0,self.duration,0,int(probe.get('width') or 0),int(probe.get('height') or 0))
            if on_ready:on_ready([full])
            return [full],plan
        import os
        if os.environ.get('VSC_JOB_ID') and os.environ.get('VSC_USE_BROKER')=='1' and not os.environ.get('VSC_NO_BROKER'):
            return self._shared(wanted,width,plan,cached,on_ready)
        self.folder.mkdir(parents=True,exist_ok=True);acquired=[];started=time.monotonic()
        # Recheck completed coverage just before each transfer, including cache
        # entries another consumer published since this plan was made.
        for index,(left,right) in enumerate(plan['missing']):
            current=self.cached(width,height_limit)
            missing=subtract_intervals([(left,right)],[(a.start,a.end) for a in current])
            if on_ready and current:on_ready(current)
            for a,b in missing:
                asset=self._download_range(fmt,info,max(0,a-.25),min(self.duration,b+.25),width,index+1,len(plan['missing']))
                acquired.append(asset)
                if on_ready:on_ready([asset])
        assets=self.cached(width,height_limit)
        plan.update(downloaded_intervals=[[a.start,a.end] for a in acquired],
                    cached_file_bytes=sum(a.path.stat().st_size for a in acquired),
                    acquisition_seconds=round(time.monotonic()-started,3),network_bytes=None,
                    quality={'requested_width':width,'source_width':int(fmt['width']),'source_height':int(fmt['height'])},
                    note='Stream-copied requested ranges. Network bytes unknown unless measured by the transport.')
        return assets,plan

    def _shared(self,wanted,width,plan,cached,on_ready):
        from . import client
        owner=__import__('os').environ['VSC_JOB_ID']
        todo=list(plan['missing']);pending=set();failures=[];started=time.monotonic();seen=set();completed=0
        # Keep bounded outstanding requests, even for a deliberately broad scan.
        # Newly completed cache coverage is reconsidered before each batch.
        while todo or pending:
            if len(pending)<4 and todo:
                current=self.cached(width,int(self.engine.settings['download_height']))
                coverage=[(a.start,a.end) for a in current]
                batch=todo[:4];todo=todo[4:]
                missing=subtract_intervals(batch,coverage)
                if current and on_ready:on_ready(current)
                if missing:
                    response=client.request('/admin',{'action':'acquire_ranges','owner':owner,'source':self.item['id'],
                       'duration':self.duration,'token':self.token,'width':width,'windows':missing},timeout=20)
                    pending.update(response['tickets'])
            if not pending:continue
            rows=client.request('/admin',{'action':'acquisition_status','owner':owner,'tickets':list(pending)},timeout=20)['acquisitions']
            working=[]
            for row in rows:
                if row['status']=='completed':
                    pending.remove(row['id']);completed+=1
                    assets=self.cached(width,int(self.engine.settings['download_height']))
                    fresh=[a for a in assets if str(a.path) not in seen]
                    seen.update(str(a.path) for a in fresh)
                    if fresh and on_ready:on_ready(fresh)
                elif row['status'] in ('failed','cancelled'):
                    pending.remove(row['id']);failures.append(row['message'])
                else:working.append(row)
            if working:
                shared=any(row['shared_consumers']>1 for row in working)
                dependencies=','.join(sorted(row['id'] for row in working))
                self.engine.progress('Waiting for shared video intervals.' if shared else 'Retrieving requested intervals.',
                     phase='waiting' if shared else 'acquisition',dependency=dependencies,
                     intervals_ready=completed,intervals_total=completed+len(pending)+len(todo))
            if pending:time.sleep(.35)
        if failures:raise RuntimeError('One or more intervals failed; completed evidence remains available. '+failures[0])
        assets=self.cached(width,int(self.engine.settings['download_height']))
        if subtract_intervals(wanted,[(a.start,a.end) for a in assets]):raise RuntimeError('Some requested source coverage is unavailable; completed frames were retained.')
        plan.update(shared_acquisition=True,acquisition_seconds=round(time.monotonic()-started,3),network_bytes=None)
        return assets,plan

    def _download_range(self,fmt,info,start,end,width,index,total):
        from .backend import media_lock
        key=f"range:{self.token}:{fmt.get('format_id')}:{start:.6f}:{end:.6f}"
        with media_lock(key):
            complete=[a for a in self.cached(width,int(self.engine.settings['download_height'])) if a.start<=start+EPS and a.end>=end-EPS]
            if complete:return min(complete,key=lambda a:a.end-a.start)
            return self._download_range_owned(fmt,info,start,end,width,index,total)

    def _download_range_owned(self,fmt,info,start,end,width,index,total):
        from .cache import managed_bytes
        self.engine._check_quota()
        self.engine.progress(f'Retrieving interval {index}/{total}: {start:.1f}–{end:.1f}s',phase='acquisition',
                             intervals_ready=index-1,intervals_total=total,backend='ffmpeg range stream-copy',protocol=fmt.get('protocol'))
        name=hashlib.sha256(f'{self.token}:{fmt.get("format_id")}:{start:.6f}:{end:.6f}'.encode()).hexdigest()[:32]
        out=self.folder/(name+'.mkv');remaining=min(int(self.engine.settings['media_cache_gb']*1024**3)-managed_bytes(),shutil.disk_usage(state_root()).free-512*1024**2)
        if remaining<=0:raise ValueError('No space remains in the managed video cache.')
        with tempfile.TemporaryDirectory(prefix='pending-',dir=self.folder) as tmp:
            target=Path(tmp)/'range.mkv'
            error=None
            for attempt in range(2):
                if attempt:
                    self.engine.progress('Retrying this interval; completed intervals remain cached.',phase='retrying')
                    time.sleep(.35)
                    # Refresh a possibly expired signed URL only after a failed transfer.
                    _,fresh=self.engine.inspect(self.item['id'],True)
                    if fresh:info=fresh;fmt=select_format(fresh,width,int(self.engine.settings['download_height']))
                cmd=range_command(self.engine.ffmpeg(),fmt['url'],start,end,target,
                                  fmt.get('http_headers') or info.get('http_headers'),remaining)
                try:
                    r=ai_pack.run_cmd(cmd,timeout=max(180,min(1800,(end-start)*8)))
                    if r.returncode or not target.exists():raise RuntimeError('Range transfer failed')
                    clock=packet_clock(self.engine.ffprobe(),target)
                    if clock['first']>start+.12 or clock['end']<end-.12 or clock['last']<start:
                        raise RuntimeError('The retrieved interval is incomplete or its source clock could not be verified.')
                    error=None;break
                except (RuntimeError,TimeoutError) as exc:error=exc;target.unlink(missing_ok=True)
            if error:raise RuntimeError('Selective video retrieval failed. No full-video fallback was started. Completed intervals were retained.') from error
            target.replace(out)
            record={'schema':1,'source_token':self.token,'start':start,'end':min(end,clock['end']),
                    'origin':clock['origin'],'width':clock['width'],'height':clock['height'],
                    'height_limit':int(self.engine.settings['download_height']),'best_at_limit':int(fmt['width'])<width,
                    'format_id':str(fmt.get('format_id','')),'fingerprint':fingerprint(out),
                    'bytes':out.stat().st_size,'created':time.time(),'last_used':time.time()}
            atomic_json(out.with_suffix('.json'),record)
            return MediaSlice(out,record['start'],record['end'],clock['origin'],clock['width'],clock['height'],True)


_SHOW_TIME=re.compile(r'\bn:\s*\d+\s+pts:.*?\bpts_time:\s*(-?[0-9.]+(?:e[-+]?\d+)?)')


def show_times(stderr):
    if isinstance(stderr,bytes): stderr=stderr.decode('utf-8','replace')
    return [float(m.group(1)) for m in _SHOW_TIME.finditer(stderr or '')]


def group_times(times, max_gap=8.0, max_span=30.0, max_count=20):
    groups=[]
    for at in sorted(set(times)):
        if not groups or at-groups[-1][-1]>max_gap or at-groups[-1][0]>max_span or len(groups[-1])>=max_count:
            groups.append([at])
        else: groups[-1].append(at)
    return groups


def decode_frames(ffmpeg, asset, times, width, output, stop_event=None, scale_filter=None):
    """One decoder per nearby timestamp group, not one process per screenshot.

    Returns requested/source-decoded timestamp pairs. Several sub-frame requests
    can legitimately map to the same decoded picture. No intermediate video.
    """
    output.mkdir(parents=True,exist_ok=True)
    values=[]
    for gi,group in enumerate(group_times(times)):
        ai_pack.check_stop(stop_event)
        first=group[0];seek=max(0,first-asset.origin)
        deltas=[t-first for t in group[1:]]
        expr='gte(t,0)*(isnan(prev_selected_t)'+''.join(
            f'+gte(t,{d:.9f})*lt(prev_selected_t,{d:.9f})' for d in deltas)+')'
        pattern=output/f'g{gi}_%04d.jpg'
        span=max(.25,min(asset.end-first+1,group[-1]-first+1.5))
        scale=scale_filter or f"scale=w='min({int(width)},iw)':h=-2"
        cmd=[ffmpeg,'-hide_banner','-loglevel','info','-nostdin','-y',
             '-ss',f'{seek:.6f}','-i',str(asset.path),'-t',f'{span:.6f}','-map','0:V:0',
             '-vf',f"select='{expr}',"+scale+",showinfo",
             *ai_pack._sync_args(ffmpeg),'-frames:v',str(len(group)),'-q:v','2',str(pattern)]
        r=ai_pack.run_cmd(cmd,stop_event,timeout=300)
        files=sorted(output.glob(f'g{gi}_*.jpg'))
        pts=show_times(r.stderr)
        if (files or pts) and (r.returncode or len(files)!=len(pts)):
            raise RuntimeError('Batched frame extraction failed.')
        decoded=[(first+t,p) for t,p in zip(pts,files)]
        for requested in group:
            found=next(((at,p) for at,p in decoded if at>=requested-1e-5),None)
            if not found:
                # The request may be inside the last frame's display interval.
                # Extract the final decoded image and label its earlier source PTS.
                tail=max(asset.start,requested-2.0)
                tail_path=output/f'tail-{gi}-{len(values)}.jpg'
                rr=ai_pack.run_cmd([ffmpeg,'-hide_banner','-loglevel','info','-nostdin','-y',
                    '-ss',f'{max(0,tail-asset.origin):.6f}','-i',str(asset.path),
                    '-t',f'{max(.05,asset.end-tail):.6f}','-map','0:V:0',
                    '-vf',scale+",showinfo",'-q:v','2',
                    '-update','1',str(tail_path)],stop_event,timeout=300)
                tail_pts=show_times(rr.stderr)
                if rr.returncode or not tail_pts or not tail_path.exists():
                    raise RuntimeError('No decodable image is available at the requested timestamp.')
                found=(tail+tail_pts[-1],tail_path)
                if abs(found[0]-requested)>1.0:
                    raise RuntimeError('The nearest decoded frame is too far from the requested timestamp.')
            values.append((requested,found[0],found[1]))
    return values


def scan_range(ffmpeg, asset, start, end, folder, interval, keyframes=False):
    """Scan source frames in-place; never write a re-encoded range.mkv."""
    folder.mkdir(parents=True,exist_ok=True)
    seek=max(0,start-asset.origin)
    interval=max(.25,float(interval))
    command=[ffmpeg,'-hide_banner','-loglevel','info','-nostdin','-y',
             '-ss',f'{seek:.6f}']
    if keyframes: command+=['-skip_frame','nokey']
    command+=['-i',str(asset.path),'-t',f'{end-start:.6f}','-map','0:V:0']
    # select instead of fps: preserve actual source PTS, including VFR videos.
    # Throttle even keyframe-only sources: an all-intra video must not hit the
    # output cap early and silently lose the latter part of a long interval.
    interval=max(interval,(end-start)/1000)
    filt=f"select='gte(t,0)*(isnan(prev_selected_t)+gte(t-prev_selected_t,{interval:.9f}))'"
    command+=['-vf',f'trim=duration={end-start:.9f},'+filt+','+ai_pack._scale_filter(ai_pack.SCAN_LONG_SIDE)+',showinfo',
              *ai_pack._sync_args(ffmpeg),'-frames:v','1200','-q:v','4',str(folder/'c_%06d.jpg')]
    r=ai_pack.run_cmd(command,timeout=1800)
    paths=sorted(folder.glob('c_*.jpg'));pts=show_times(r.stderr)
    if r.returncode or len(paths)!=len(pts):
        if keyframes: return []
        raise RuntimeError('Could not inspect the selected video interval.')
    return [ai_pack.Candidate(start+t,p) for t,p in zip(pts,paths) if start-EPS<=start+t<end-EPS]
