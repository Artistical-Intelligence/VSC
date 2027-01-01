"""Evidence operations run in isolated child processes; GUI media logic remains shared.

No model API, no browser cookie probing, no OCR unless explicitly requested.
"""
from __future__ import annotations
import contextlib
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import replace

from .schema import transfer_options
from .common import (APP_DIR, Catalog, atomic_json, config, fingerprint, public_error,
                     read_json, seconds, state_root)

# Reuse the actual shipped application functions, without constructing its GUI.
import ai_pack
import video_screenshot_compiler as core

_original_base = core.base_ytdlp_args

def safe_ytdlp():
    return [x for x in _original_base() if x != '--no-check-certificates'] + ['--socket-timeout', '20']

# Isolated worker only: remote MCP must not trigger legacy browser-cookie probing
# or the older GUI path's disabled TLS verification.
core.base_ytdlp_args = safe_ytdlp


def emit(message: str, **extra):
    print(json.dumps({'message': str(message)[:300], **extra}), flush=True)


@contextlib.contextmanager
def media_lock(ident: str):
    p = state_root() / 'locks' / (hashlib.sha256(str(ident).encode()).hexdigest() + '.lock')
    p.parent.mkdir(exist_ok=True)
    with p.open('a+b') as f:
        if f.tell() == 0: f.write(b'0'); f.flush()
        deadline = time.monotonic() + 7200
        while True:
            try:
                f.seek(0)
                if os.name == 'nt':
                    import msvcrt
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except (BlockingIOError, OSError):
                if time.monotonic() > deadline: raise TimeoutError('Another job is still using this video.')
                time.sleep(.15)
        try:
            yield
        finally:
            f.seek(0)
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)


def resolve_public(url, *, stop_event=None):
    # A caption-only metadata request: playable video formats are NOT required.
    result = ai_pack.run_cmd(safe_ytdlp() + ['--dump-single-json', '--skip-download', url],
                            stop_event, timeout=180)
    if result.returncode or not result.stdout.strip():
        msg = (result.stderr or result.stdout or 'yt-dlp failed').strip().splitlines()[-1:]
        raise RuntimeError('YouTube retrieval failed. No browser cookies were used. ' + ' '.join(msg))
    info = json.loads(result.stdout)
    if info.get('_type') in ('playlist', 'multi_video'):
        raise ValueError('Only individual videos are supported by this tool.')
    return info, [], 'public, verified TLS'

core.resolve_metadata = resolve_public


class Evidence:
    def __init__(self):
        self.catalog = Catalog()
        self.settings = config()
        self._ffmpeg = None
        self._probes = {}
        self.progress = self._progress
        self.job_id=os.environ.get('VSC_JOB_ID')
        self.task_folder=Path(os.environ['VSC_TASK_DIR']) if os.environ.get('VSC_TASK_DIR') else None
        self.started=time.monotonic();self._partial={};self._video_ordinals={}

    def _progress(self,message,**extra):
        current=getattr(self,'_current_video',None)
        if current and 'video' not in extra:
            row=self._partial.get(current,{})
            extra['video']={'video_key':current,'video_id':current,'ordinal':self._video_ordinals.get(current,0),
                           'title':row.get('title','Video'),'status':'running','phase':extra.get('phase',row.get('phase','processing'))}
        emit(message,**extra)

    def publish(self,item,frames=None,status='running',**fields):
        """Publish usable evidence immediately, independently of remaining ranges."""
        key=item.get('id') or item.get('video_id') or 'video'
        if key not in self._video_ordinals:self._video_ordinals[key]=len(self._video_ordinals)
        self._current_video=key
        previous=self._partial.get(key,{})
        data={**previous,**self.catalog.public(item),**fields,'status':status}
        if frames is not None:
            # Append-only publication order keeps result offsets stable while
            # independent intervals complete out of source-time order.
            merged={f['frame_id']:dict(f) for f in previous.get('frames',[])}
            for frame in frames:merged[frame['frame_id']]=dict(frame)
            data['frames']=[{**f,'publication_index':i} for i,f in enumerate(merged.values())]
            data['frame_order']='publication order; requested_seconds retains source-time order'
        self._partial[key]=data
        if self.job_id:
            atomic_json(state_root()/'jobs'/self.job_id/'partial-result.json',{'ok':True,'data':{'videos':list(self._partial.values()),'partial':True}})
        count=len(data.get('frames',[]));total=data.get('frames_total')
        self.progress('Evidence available' if count else data.get('phase','Processing'),
             phase=data.get('phase','processing'),frames_ready=count,frames_total=total,
             first_frame_seconds=round(time.monotonic()-self.started,3) if count and not previous.get('frames') else None,
             video={'video_key':key,'video_id':key,'ordinal':self._video_ordinals[key],
                    'title':data.get('title','Video'),'status':status,'frames_ready':count,
                    'frames_total':total,'phase':data.get('phase','processing')})
        return data

    def ffmpeg(self):
        if not self._ffmpeg: self._ffmpeg = core.find_ffmpeg()
        return self._ffmpeg

    def ffprobe(self):
        return core.find_ffprobe(self.ffmpeg())

    def probe(self, path):
        try:
            stamp=fingerprint(Path(path))
            if stamp not in self._probes:
                self._probes[stamp]=ai_pack.probe_video(self.ffprobe(),path)
            return dict(self._probes[stamp])
        except RuntimeError as exc:
            raise RuntimeError('Media probing needs FFprobe. Run the normal VSC launcher to repair dependencies. ' + str(exc)) from exc

    def inspect(self, source: str, refresh: bool = False):
        ident=self.catalog.resolve(source)['id']
        with media_lock('metadata:'+ident):
            return self._inspect(source,refresh)

    def _inspect(self, source: str, refresh: bool = False):
        item = self.catalog.resolve(source)
        if item.get('path'):
            try:
                p = self.catalog.checked_path(item)
                stamp = fingerprint(p)
            except (OSError, ValueError):
                if item['source'].startswith('local:'): raise
                p, stamp = None, ''
        else:
            p, stamp = None, ''
        if p is not None and item['source'].startswith('local:'):
            if not refresh and item['meta'].get('file_fingerprint') == stamp:
                return item, None
            probe = self.probe(p)
            meta = ai_pack.summarize_local(probe)
            meta['file_fingerprint'] = stamp
            item = self.catalog.upsert(item['source'], title=item['title'] or p.stem, meta=meta)
            return item, None
        cache = state_root() / 'metadata' / (item['id'] + '.json')
        raw = read_json(cache)
        if not refresh and raw and time.time() - raw.get('fetched', 0) < 600 and self._metadata_valid(raw.get('info',{})):
            return item, raw['info']
        self.progress('Reading video details',phase='resolution')
        info, _, _ = resolve_public(item['source'])
        duration = float(info.get('duration') or 0)
        if info.get('is_live') or info.get('live_status') == 'is_upcoming':
            raise ValueError('Live or scheduled streams are not supported. Use a completed video.')
        if duration > float(self.settings['max_video_seconds']):
            raise ValueError('Video exceeds the owner-configured duration limit.')
        meta = ai_pack.summarize_info(info, item['source'])
        meta['caption_tracks'] = {
            'manual': sorted((info.get('subtitles') or {}).keys()),
            'automatic': sorted((info.get('automatic_captions') or {}).keys()),
        }
        item = self.catalog.upsert(item['source'], title=info.get('title') or 'Video', meta=meta)
        atomic_json(cache, {'fetched': time.time(), 'info': info})
        return item, info

    @staticmethod
    def _metadata_valid(info):
        # Signed format URLs must remain usable for the next bounded operation.
        from urllib.parse import urlparse,parse_qs
        expiries=[]
        for fmt in info.get('formats') or []:
            try:
                value=parse_qs(urlparse(fmt.get('url','')).query).get('expire',[])
                if value:expiries.append(float(value[0]))
            except (ValueError,TypeError):continue
        return not expiries or min(expiries)>time.time()+90

    def info(self, args):
        item, _ = self.inspect(args['source'], args.get('refresh', False))
        return {'videos': [self.catalog.public(item)]}

    def _caption_track(self, info, language):
        if language == 'original':
            return ai_pack.choose_caption_track(info, 'Original language')
        # Explicit requested language NEVER silently falls back to another language.
        for kind, field in (('manual', 'subtitles'), ('automatic', 'automatic_captions')):
            tracks = info.get(field) or {}
            candidates = [key for key in tracks if key.casefold() in (language.casefold(), language.casefold() + '-orig')]
            if candidates:
                key = sorted(candidates, key=lambda k: not k.endswith('-orig'))[0]
                original = info.get('language') or next((k[:-5] for k in tracks if k.endswith('-orig')), None)
                return {'key': key, 'kind': kind, 'language': language, 'name': language,
                        'original_language': original,
                        'translated': bool(original and original.split('-')[0] != language.split('-')[0])}
        return None

    def _local_captions(self, item, p, language):
        # Same parsers as AI → Watch packs. Scope sidecars to this exact shared file; do not
        # follow subtitle symlinks to unrelated files.
        sides = sorted((q for q in p.parent.iterdir() if q.suffix.lower() in {'.srt', '.vtt', '.json3'}
                        and (q.stem == p.stem or q.name.startswith(p.stem + '.'))
                        and q.is_file() and not q.is_symlink()), key=lambda q: (q.stem != p.stem, len(q.name)))
        if language != 'original':
            sides = [q for q in sides if q.stem.casefold().endswith('.' + language.casefold())]
        for q in sides:
            if q.stat().st_size > 32 * 1024 * 1024: continue
            cues = ai_pack.parse_caption_file(q)
            if cues:
                return cues, {'kind': 'sidecar', 'language': language if language != 'original' else 'unknown',
                              'description': 'Local subtitle file; not a visual observation.'}
        probe = self.probe(p)
        for stream in probe.get('subtitle_streams', []):
            lang = (stream.get('tags') or {}).get('language') or 'unknown'
            if language != 'original' and lang.casefold() != language.casefold(): continue
            if str(stream.get('codec_name', '')).lower() not in ai_pack._TEXT_SUB_CODECS: continue
            r = ai_pack.run_cmd([self.ffmpeg(), '-nostdin', '-v', 'error', '-i', str(p), '-map',
                                f"0:{int(stream['index'])}", '-f', 'srt', 'pipe:1'], timeout=300)
            if r.returncode == 0:
                cues = ai_pack.tidy_cues(ai_pack.parse_srt(r.stdout))
                if cues: return cues, {'kind': 'embedded', 'language': lang, 'description': 'Embedded text subtitles.'}
        return [], {}

    def _stamp(self, item):
        if item.get('path'):
            p = self.catalog.checked_path(item)
            parts = [fingerprint(p)]
            for q in sorted(p.parent.iterdir()):
                if q.suffix.lower() in {'.srt', '.vtt', '.json3'} and q.is_file() and not q.is_symlink():
                    if q.stem == p.stem or q.name.startswith(p.stem + '.'):
                        parts.append(fingerprint(q))
            return hashlib.sha256('|'.join(parts).encode()).hexdigest()
        return 'public-captions-v1'

    def transcript_one(self, source, language='original', allow_transcribe=False, refresh=False):
        item = self.catalog.resolve(source)
        stamp = self._stamp(item)
        cached = self.catalog.get_transcript(item['id'], language, stamp)
        if cached and not refresh:
            provenance = cached.get('provenance') or {}
            prefs = config()
            if (provenance.get('kind') != 'local_asr' or
                (provenance.get('model') == prefs['speech_model'] and
                 provenance.get('speech_vad', True) == prefs['speech_vad'])):
                cached['cached'] = True
                return cached
        item, info = self.inspect(source, refresh)
        cues, provenance, warning = [], {}, None
        if info:
            track = self._caption_track(info, language)
            if track:
                try:
                    emit('Downloading captions only — no video download')
                    with tempfile.TemporaryDirectory(prefix='vsc-captions-', dir=state_root()) as folder:
                        cap = ai_pack.download_caption(info, track, safe_ytdlp(), Path(folder))
                        cues = ai_pack.parse_caption_file(cap)
                    provenance = {**track, 'description': ai_pack.describe_track(track)}
                except Exception as exc:
                    # Access/network errors must not cause a costly audio download.
                    raise RuntimeError('Caption retrieval failed; audio fallback was not attempted. ' + public_error(exc)) from exc
        if not cues and item.get('path'):
            cues, provenance = self._local_captions(item, self.catalog.checked_path(item), language)
        if not cues and allow_transcribe:
            if not self.settings['transcription_enabled']:
                raise ValueError('Speech fallback permission is disabled in AI → Shared media.')
            from .speech import transcribe, ready
            if not ready():
                raise ValueError('Local speech setup is incomplete. Restart VSC or use Retry speech setup on Transcripts.')
            cached_audio = self.catalog.checked_path(item) if item.get('path') else None
            if cached_audio is not None and not self.probe(cached_audio).get('audio_streams'):
                if item['source'].startswith('local:'):
                    raise ValueError('This shared file has no audio stream to transcribe.')
                # VSC downloads may deliberately omit audio; obtain audio only
                # when local speech was explicitly authorized for the public URL.
                cached_audio = None
            if cached_audio is not None:
                audio = cached_audio
                cleanup = None
            else:
                self._check_quota()
                cleanup = tempfile.TemporaryDirectory(prefix='vsc-audio-', dir=state_root())
                audio_dir = Path(cleanup.name)
                emit('Captions absent; downloading audio only for the requested local transcription')
                r = ai_pack.run_cmd(safe_ytdlp() + ['-f', 'bestaudio/best', '--max-filesize', '2G',
                    '-o', str(audio_dir / 'audio.%(ext)s'), item['source']], timeout=1800)
                paths = [q for q in audio_dir.iterdir() if q.is_file() and q.suffix not in ('.part', '.ytdl')]
                if r.returncode or len(paths) != 1:
                    cleanup.cleanup()
                    raise RuntimeError('Could not acquire a complete audio file for transcription.')
                audio = paths[0]
            try:
                data = transcribe(audio, language, emit)
                cues = [(s['start'], s['end'], s['text']) for s in data['segments']]
                provenance = {'kind': 'local_asr', 'language': data['language'], 'model': data['model'], 'speech_vad': config()['speech_vad'],
                              'description': 'Machine-transcribed locally. Wording and timestamps may contain errors.'}
            finally:
                if cleanup: cleanup.cleanup()
        result = {**self.catalog.public(item), 'cached': False, 'provenance': provenance,
                  'segments': [{'start': float(a), 'end': float(b), 'text': str(t)} for a,b,t in cues],
                  'evidence': 'transcript_only', 'visuals_inspected': False,
                  'status': 'available' if cues else 'unavailable',
                  'note': warning or (None if cues else 'No matching captions found. No video or audio was downloaded.')}
        if cues:
            self.catalog.put_transcript(item['id'], language, self._stamp(item), result)
        return result

    def transcripts(self, args):
        values = []
        for i, source in enumerate(args['sources']):
            self.progress(f'Reading transcript {i+1} of {len(args["sources"])}',phase='transcript')
            try:
                item=self.catalog.resolve(source);self.publish(item,phase='transcript')
                value=self.transcript_one(source, args.get('language','original'),
                    args.get('allow_transcribe',False), args.get('refresh',False))
                values.append(value);self.publish(self.catalog.get(item['id']),status='completed',**{k:v for k,v in value.items() if k not in ('video_id','status')})
            except Exception as exc:
                value={'source':source,'status':'error','error':public_error(exc)}
                values.append(value)
                try:self.publish(self.catalog.resolve(source),status='failed',error=value['error'],phase='failed')
                except Exception:pass
        return {'videos': values, 'partial_failure': any(x.get('status')=='error' for x in values)}

    def _check_quota(self):
        folder = state_root() / 'media'
        size = sum(p.stat().st_size for p in folder.rglob('*') if p.is_file()) if folder.exists() else 0
        limit = int(float(self.settings['media_cache_gb']) * 1024**3)
        if size >= limit:
            from .cache import prune_idle
            prune_idle(self.catalog)
            size=sum(p.stat().st_size for p in folder.rglob('*') if p.is_file()) if folder.exists() else 0
            if size>=limit:raise ValueError('Managed media cache limit reached. Use AI → Jobs → Clear cache. Original videos and task outputs are preserved.')
        if shutil.disk_usage(state_root()).free < 2 * 1024**3:
            raise ValueError('Less than 2 GiB free disk space. Free space before downloading media.')

    def existing_media(self, item):
        if item.get('path'):
            try:
                return item, self.catalog.checked_path(item)
            except (OSError, ValueError):
                if item['source'].startswith('local:') or item.get('shared'):
                    raise
                with self.catalog.connect() as c:
                    c.execute('UPDATE media SET path=? WHERE id=?', ('',item['id']))
                item = self.catalog.get(item['id'])
        # Reuse existing VSC downloads only in folders approved locally by the owner.
        if self.settings.get('share_output_library'):
            for root in self.settings['output_roots']:
                root = Path(root).expanduser().resolve()
                for meta in root.glob('*/download.json'):
                    data = read_json(meta, {})
                    if data.get('url') == item['source'] or data.get('id') == item['source'].split('v=')[-1]:
                        videos = [p for p in meta.parent.iterdir() if p.suffix.lower() in core.VIDEO_EXTS
                                  and p.is_file() and not p.is_symlink()]
                        if videos:
                            p = max(videos, key=lambda q:q.stat().st_size).resolve()
                            if not p.is_relative_to(root): continue
                            item = self.catalog.upsert(item['source'], path=p, shared=True)
                            return item, p
        return item, None

    def local_media(self, source, max_height=None, *, options=None, transfer=None):
        ident=self.catalog.resolve(source)['id']
        with media_lock('full:'+ident):
            return self._full_media(ident,max_height,dict(options or {}),transfer)

    def _full_media(self, source, max_height, options, transfer):
        fresh=options.pop('fresh_download',False)
        item, existing = self.existing_media(self.catalog.resolve(source))
        if fresh and (item.get('shared') or not core.is_youtube_url(item['source'])):
            raise ValueError('Fresh downloads are limited to public YouTube sources outside shared folders.')
        if transfer is not None:
            transfer.update(downloader='cache',file_bytes=None,elapsed_seconds=None)
        if existing is not None and not fresh:
            if max_height is None or item['source'].startswith('local:') or item.get('shared'):
                return item, existing
            if int(self.probe(existing).get('height') or 0) >= max_height:
                return item, existing
        if not self.settings['allow_url_downloads']:
            raise ValueError('Remote video downloads are disabled by the owner.')
        self._check_quota()
        item, info = self.inspect(source,refresh=True) if fresh else self.inspect(source)
        folder = state_root() / 'media' / item['id'] / ('full-' + str(max_height or int(self.settings['download_height'])))
        folder.mkdir(parents=True, exist_ok=True)
        emit('Acquiring video for explicitly requested visual evidence')
        p = core.download_best_video(item['source'], folder, [], info=info, scanned_at=time.time(), transfer=transfer, **options,
              max_height=int(max_height or self.settings['download_height']), file_stem=core.source_file_stem(item['title']),
              progress_cb=lambda *x: emit('Downloading video', progress=float(x[0] or 0)))
        self.probe(p)  # do not register incomplete or invalid output
        item = self.catalog.upsert(item['source'], path=p)
        return item, p

    def _visual_context(self, source):
        """Reuse local files and known public metadata before making network calls."""
        item, p = self.existing_media(self.catalog.resolve(source))
        if p is not None:
            probe = self.probe(p)
            duration = float(probe.get('duration') or 0)
            if not probe.get('width'):
                raise ValueError('This media has no video stream. Use video_transcript for audio.')
            if item['source'].startswith('local:'):
                item, _ = self.inspect(item['id'])
        else:
            duration = float(item['meta'].get('duration') or 0)
            if not duration:
                item, _ = self.inspect(item['id'])
                duration = float(item['meta'].get('duration') or 0)
        if not duration or duration > self.settings['max_video_seconds']:
            raise ValueError('Video duration is unknown or exceeds the owner-configured limit.')
        token = (fingerprint(p) if p is not None and
                 (item['source'].startswith('local:') or item.get('shared')) else
                 hashlib.sha256(f"public-visual-v2:{item['source']}:{duration:.6f}".encode()).hexdigest())
        return item, p, duration, token

    def _assets(self, item, existing, duration, token, windows, width, mode, on_ready=None, options=None):
        from .selective import MediaSlice, Segments, select_format
        if existing is not None and not (options or {}).get("fresh_download"):
            probe = self.probe(existing)
            usable = int(probe.get('width') or 0) >= width or item.get('shared') or item['source'].startswith('local:')
            if not usable:
                # Don't reacquire a source that has no better allowed representation.
                _, info = self.inspect(item['id'])
                usable = int(select_format(info,width,int(self.settings['download_height']))['width']) <= int(probe.get('width') or 0)
            if usable:
                assets=[MediaSlice(existing,0,duration,0,int(probe.get('width') or 0),int(probe.get('height') or 0))]
                if on_ready:on_ready(assets)
                return assets, {
                    'method':'cache','reason':'Reusing the complete local source; no media download.'}
        return Segments(self,item,duration,token).acquire(windows,width,mode,on_ready=on_ready,options=options)

    def _cached_frame(self, item, token, at, width):
        with self.catalog.connect() as c:
            rows = c.execute('SELECT * FROM frames WHERE video_id=? AND stamp=? AND abs(at-?)<0.000001 ORDER BY width DESC',
                             (item['id'],token,at)).fetchall()
            for row in rows:
                detail = c.execute('SELECT data FROM frame_details WHERE id=?',(row['id'],)).fetchone()
                if not detail: continue
                data = json.loads(detail['data'])
                if row['width'] < width and data.get('requested_width',0) < width: continue
                if data.get('height_limit',0) < int(self.settings['download_height']) and row['width'] < width: continue
                path=Path(row['path'])
                if path.is_symlink() or not path.is_file() or path.parent.resolve()!=(state_root()/'frames').resolve(): continue
                if data.get('fingerprint') != fingerprint(path): continue
                return self._frame_public(item,row['id'],at,row['width'],row['height'],data,True)
        return None

    def _frame_public(self,item,ident,at,w,h,data,cached=False):
        return {'frame_id':ident,'requested_seconds':at,'decoded_seconds':data.get('decoded_seconds'),
                'timestamp_note':'Decoded source timestamp is reported separately from the requested time.',
                'uri':'vsc://frame/'+ident,'width':w,'height':h,'cached':cached,
                'source_width':data.get('source_width'),'quality_note':data.get('quality_note'),
                'url':ai_pack.time_link(item['source'],at) if item['source'].startswith('https:') else None}

    def _render_frames(self,item,token,assets,times,width,on_frame=None):
        from PIL import Image
        from .selective import decode_frames
        folder=state_root()/'frames';folder.mkdir(exist_ok=True)
        values={};groups={}
        for at in sorted(set(round(seconds(t),6) for t in times)):
            cached=self._cached_frame(item,token,at,width)
            if cached:
                values[at]=cached
                if on_frame:on_frame(cached)
                continue
            choices=[a for a in assets if a.includes(at)]
            if not choices: raise RuntimeError('A requested timestamp is outside the verified cached intervals.')
            # Prefer an adequate high-quality range, then the smallest seekable asset.
            asset=min(choices,key=lambda a:(a.width<width, -a.width, a.end-a.start))
            groups.setdefault(asset,[]).append(at)
        with tempfile.TemporaryDirectory(prefix='vsc-frame-batch-',dir=state_root()) as tmp:
            for index,(asset,requested) in enumerate(groups.items()):
                self.progress(f'Extracting {len(requested)} frames',phase='extracting')
                decoded=decode_frames(self.ffmpeg(),asset,requested,width,Path(tmp)/str(index))
                for at,actual,image in decoded:
                    ident='f_'+hashlib.sha256(f'v2:{token}:{at:.6f}:{width}'.encode()).hexdigest()[:32]
                    out=folder/(ident+'.jpg')
                    fd,tmpfile=tempfile.mkstemp(prefix=ident+'-',suffix='.tmp',dir=folder)
                    os.close(fd)
                    shutil.copyfile(image,tmpfile);Path(tmpfile).replace(out)
                    with Image.open(out) as im:w,h=im.size
                    detail={'decoded_seconds':round(actual,6),'requested_width':width,
                            'height_limit':int(self.settings['download_height']),
                            'source_width':asset.width,'fingerprint':fingerprint(out),
                            'quality_note':('Source/owner resolution limit is below the requested width; no artificial upscaling.'
                                            if w<width else None)}
                    with self.catalog.connect() as c:
                        c.execute('INSERT OR REPLACE INTO frames VALUES(?,?,?,?,?,?,?,?)',
                                  (ident,item['id'],token,at,str(out),w,h,time.time()))
                        c.execute('INSERT OR REPLACE INTO frame_details VALUES(?,?)',(ident,json.dumps(detail)))
                    values[at]=self._frame_public(item,ident,at,w,h,detail)
                    if on_frame:on_frame(values[at])
        return [values[t] for t in sorted(values)]

    def _frames(self,item,p,times,width=1600):
        # Compatibility helper used by older local integrations.
        from .selective import MediaSlice
        probe=self.probe(p);duration=float(probe['duration'])
        token=fingerprint(p)
        normalized=sorted(set(round(seconds(t),6) for t in times))
        if any(t>=duration for t in normalized): raise ValueError('A timestamp is at or beyond the video duration.')
        asset=MediaSlice(p,0,duration,0,int(probe['width']),int(probe['height']))
        return self._render_frames(item,token,[asset],normalized,width)

    def exact_frames(self,args):
        from .selective import request_windows
        options=transfer_options(args)
        item,p,duration,token=self._visual_context(args['source'])
        times=sorted(set(round(seconds(t),6) for t in args['timestamps']))
        if any(t>=duration for t in times):raise ValueError('A timestamp is at or beyond the video duration.')
        width=int(args.get('width',1600));values={}
        self.publish(item,frames=[],frames_total=len(times),phase='checking_cache')
        def found(frame):
            values[frame['requested_seconds']]=frame
            frames=[values[t] for t in sorted(values)]
            self.publish(item,frames=frames,frames_total=len(times),phase='extracting')
            self.progress(f"{len(values)}/{len(times)} frames available",frames_ready=len(values),frames_total=len(times),
                          frames_generated=sum(not f['cached'] for f in frames),frames_reused=sum(f['cached'] for f in frames))
        for t in times:
            frame=None if options.get('fresh_download') else self._cached_frame(item,token,t,width)
            if frame:found(frame)
        missing=[t for t in times if t not in values]
        if missing:
            def ready(assets):
                selected=[t for t in times if t not in values and any(a.includes(t) for a in assets)]
                if selected:self._render_frames(item,token,assets,selected,width,on_frame=found)
            assets,plan=self._assets(item,p,duration,token,request_windows(missing,duration),width,args.get('acquisition','auto'),ready,options=options)
            ready(assets)
            if len(values)!=len(times):raise RuntimeError('Some requested frames are unavailable; completed frames remain accessible.')
        else:plan={'method':'cache','reason':'All requested frame images already exist; no media acquisition or decoding.'}
        frames=[values[t] for t in sorted(values)]
        if self.job_id:
            from .tasks import Tasks
            Tasks(self.catalog).materialize_frames(self.job_id,frames)
        result={**self.catalog.public(item),'frames':frames,'frames_total':len(times),'evidence':'requested_frames',
                'visuals_inspected':False,'acquisition':plan}
        self.publish(item,frames=frames,status='running' if args.get('_nested') else 'completed',acquisition=plan,phase='selecting' if args.get('_nested') else 'finished')
        return {'videos':[result]}

    def watch(self,args):
        from .selective import merge_intervals, request_windows, scan_range
        options=transfer_options(args)
        item,p,duration,token=self._visual_context(args['source'])
        if args.get('intervals'):
            if 'start' in args or 'end' in args: raise ValueError('Use intervals or start/end, not both.')
            intervals=merge_intervals([(seconds(x['start']),seconds(x['end'])) for x in args['intervals']])
        else:
            intervals=merge_intervals([(seconds(args.get('start',0)),seconds(args['end']) if args.get('end') is not None else duration)])
        if any(b>duration+.00001 for a,b in intervals): raise ValueError('Choose intervals inside the video duration.')
        budget=int(args.get('max_frames',24));width=int(args.get('width',768))
        pins=sorted(set(round(seconds(t),6) for t in args.get('timestamps',[])))
        if any(not any(a<=t<b for a,b in intervals) for t in pins): raise ValueError('Pinned timestamps must lie inside requested intervals.')
        if len(pins)>budget: raise ValueError('Pinned timestamps exceed max_frames.')
        if len(intervals)>budget: raise ValueError('Increase max_frames to include each requested interval.')
        focused=bool(args.get('intervals') or 'start' in args or 'end' in args)
        sampling=args.get('sampling','auto')
        if sampling=='auto':sampling='scenes' if focused or duration<=120 or args.get('detail')=='thorough' else 'overview'
        mode=args.get('acquisition','auto')
        span=sum(b-a for a,b in intervals)
        # Reserve all explicit pins first. Distribute remaining anchors over the
        # selected intervals (not the gaps) and cover each interval when possible.
        mandatory=list(pins)
        for a,b in intervals:
            if not any(a<=t<b for t in mandatory): mandatory.append(a)
        if len(mandatory)>budget:
            raise ValueError('Increase max_frames to include all pins and at least one frame per interval.')
        times=list(mandatory)
        for j in range(budget*3):
            pos=(span-min(.05,span/10))*j/max(1,budget*3-1)
            for a,b in intervals:
                if pos < b-a:
                    t=a+pos;break
                pos-=b-a
            else:t=intervals[-1][1]-min(.05,span/10)
            if all(abs(t-q)>min(.25,span/(budget*3)) for q in times): times.append(t)
        # Evenly spread extras instead of filling the beginning of the video first.
        extra=sorted(t for t in times if t not in mandatory)
        spare=max(0,budget-len(mandatory))
        extra=[extra[i] for i in ai_pack._even_pick(list(range(len(extra))),spare)] if spare else []
        times=sorted(set(mandatory+extra))
        selection_key=hashlib.sha256(json.dumps([token,intervals,pins,budget,width,
            args.get('detail','balanced'),sampling,'selection-v1'],sort_keys=True).encode()).hexdigest()
        selection_file=state_root()/'indexes'/'visual-selections'/(selection_key+'.json')
        saved_selection=read_json(selection_file,{})
        saved_times=saved_selection.get('times') if isinstance(saved_selection,dict) else None
        if isinstance(saved_times,list):
            try:
                saved_times=[seconds(t) for t in saved_times]
                if not 0<len(saved_times)<=budget or any(not any(a<=t<b for a,b in intervals) for t in saved_times):
                    saved_times=None
                elif any(not any(abs(p-t)<1e-5 for t in saved_times) for p in pins):saved_times=None
            except (ValueError,TypeError,OverflowError):saved_times=None
        else:saved_times=None
        if saved_times:
            result=self.exact_frames({'source':item['id'],'timestamps':saved_times,'width':width,'acquisition':mode,'_nested':True,**options})['videos'][0]
            frames,plan=result['frames'],result['acquisition']
            plan['reused_visual_selection']=True
            scan_note=saved_selection.get('note','Previously selected representative frames; not exhaustive coverage.')
        elif sampling=='overview':
            result=self.exact_frames({'source':item['id'],'timestamps':times,'width':width,'acquisition':mode,'_nested':True,**options})['videos'][0]
            frames,plan=result['frames'],result['acquisition']
            scan_note='Sparse overview samples; intervals between these samples were not systematically inspected.'
        else:
            early={}
            self.publish(item,frames=[],frames_total=None,phase='checking_cache')
            def early_frame(frame):
                early[frame['requested_seconds']]=frame
                self.publish(item,frames=[early[t] for t in sorted(early)],phase='extracting')
            def ready(available):
                requested=[t for t in mandatory if t not in early and any(a.includes(t) for a in available)]
                if requested:self._render_frames(item,token,available,requested,width,on_frame=early_frame)
            assets,plan=self._assets(item,p,duration,token,intervals,width,mode,ready,options=options)
            detail={'efficient':'Light','balanced':'Standard','thorough':'Detailed'}[args.get('detail','balanced')]
            chosen=[]
            with tempfile.TemporaryDirectory(prefix='vsc-scene-scan-',dir=state_root()) as tmp:
                n=0
                for left,right in intervals:
                    cursor=left
                    while cursor < right-1e-5:
                        options=[a for a in assets if a.includes(cursor) and a.end>cursor+1e-5]
                        if not options: raise RuntimeError('A scan interval is not fully covered by cached media.')
                        asset=max(options,key=lambda a:a.end)
                        stop=min(right,asset.end)
                        scan=Path(tmp)/str(n);n+=1
                        interval=max(ai_pack.DETAIL_PLANS[detail].interval,span/1000)
                        cands=scan_range(self.ffmpeg(),asset,cursor,stop,scan,interval,
                                         keyframes=ai_pack.DETAIL_PLANS[detail].scan=='keyframes')
                        # Keyframes cannot represent a nearly static/code recording
                        # reliably when their cadence is sparse. Fall back in-range.
                        if len(cands)<2 or max([cands[0].t-cursor]+[b.t-a.t for a,b in zip(cands,cands[1:])]+[stop-cands[-1].t])>max(20,interval*3):
                            scan=Path(tmp)/(str(n)+'-uniform');n+=1
                            cands=scan_range(self.ffmpeg(),asset,cursor,stop,scan,interval)
                        ai_pack.add_thumbnails(cands)
                        local=[replace(c,t=c.t-cursor) for c in cands]
                        local_plan=replace(ai_pack.DETAIL_PLANS[detail],cap_min=1,cap_max=budget,
                                           min_gap=min(1.0,(stop-cursor)/max(2,budget)),
                                           max_gap=max(.25,(stop-cursor)/max(1,budget-1)))
                        kept,_=ai_pack.select_frames_info(local,stop-cursor,local_plan)
                        chosen.extend(cands[i].t for i in kept)
                        cursor=stop
                extra=sorted(set(round(t,6) for t in chosen if all(abs(t-q)>.25 for q in mandatory)))
                spare=budget-len(mandatory)
                if len(extra)>spare:extra=[extra[i] for i in ai_pack._even_pick(list(range(len(extra))),spare)] if spare else []
                selected=sorted(mandatory+extra)
                # Uniform anchors retain coverage on static scenes; not exhaustive.
                for t in times:
                    if len(selected)>=budget:break
                    if all(abs(t-q)>.001 for q in selected):selected.append(t)
                frames=self._render_frames(item,token,assets,selected or [intervals[0][0]],width,on_frame=early_frame)
            scan_note='Representative scene/key frames from requested intervals; brief actions and code changes can be missed.'
        atomic_json(selection_file,{'times':[f['requested_seconds'] for f in frames],
                                    'note':scan_note,'source_token':token})
        speech={'status':'not_requested','segments':[],'note':None}
        if args.get('include_transcript',False):
            try:
                speech=self.transcript_one(item['id'],args.get('language','original'),False)
                speech['segments']=[s for s in speech.get('segments',[]) if any(s['end']>=a and s['start']<b for a,b in intervals)]
            except Exception as exc:
                speech={'status':'unavailable','segments':[],'note':public_error(exc)}
        value={**self.catalog.public(item),'frames':frames,'segments':speech.get('segments',[]),
             'provenance':speech.get('provenance',{}),'transcript_status':speech.get('status'),
             'transcript_note':speech.get('note'),'start':intervals[0][0],'end':intervals[-1][1],
             'intervals':[{'start':a,'end':b} for a,b in intervals], 'sampling':sampling,'acquisition':plan,
             'evidence':'sampled_frames_and_captions' if speech.get('segments') else 'sampled_frames','visuals_inspected':False,'sampling_note':scan_note,
             'next_step':'Inspect get_frame images; request more detail or context only where needed.'}
        if self.job_id:
            from .tasks import Tasks
            Tasks(self.catalog).materialize_frames(self.job_id,frames)
        self.publish(item,frames=frames,status='completed',acquisition=plan,frames_total=len(frames),phase='finished',segments=value['segments'],transcript_status=value['transcript_status'])
        return {'videos':[value]}

    def find(self,args):
        import screen_text
        transfers=[]
        sources=args.get('sources',[])
        selected=[self.catalog.resolve(s) for s in sources]
        roots=[state_root()/'indexes'] + ([Path(r) for r in self.settings['output_roots']] if self.settings['share_output_library'] else [])
        if args.get('build_index',False):
            if not selected: raise ValueError('Specify sources before requesting new OCR indexing.')
            if screen_text.missing_modules():
                raise ValueError('OCR dependencies are missing. Run the normal launcher to repair Search in Video.')
            videos=[]
            for item in selected:
                detail={}
                item,p=self.local_media(item['id'],options=transfer_options(args),transfer=detail)
                transfers.append({'video_id':item['id'], **detail})
                videos.append({'item_id':item['id'],'path':str(p),'title':item['title'],'url':item['source'] if item['source'].startswith('https:') else ''})
            run=screen_text.ReadRun(videos,roots[0],args.get('interval',1.0),self.ffmpeg(),core.find_ffprobe(self.ffmpeg()),
                 lambda k,v: emit(str(v) if k=='status' else 'Reading on-screen text'), threading.Event(),
                 workers=1, use_gpu=False)
            run.run()
            if run.failed_videos: raise RuntimeError('OCR could not finish one or more selected videos; completed indexes remain reusable.')
        indexes=[]
        store=screen_text.IndexStore()
        # Only search locally shared/managed media, never expose an entire GUI OCR
        # index merely because it resides under an output root.
        with self.catalog.connect() as c:
            media=[self.catalog.get(r[0]) for r in c.execute('SELECT id FROM media')]
        allowed={str(Path(m['path']).resolve()):m for m in media if m and m['path'] and self.catalog.allowed(m)}
        selected_ids={x['id'] for x in selected}
        for root in roots:
            for ix in store.load_all(root):
                item=allowed.get(str(Path(ix.video).resolve()))
                if item and (not selected_ids or item['id'] in selected_ids):
                    indexes.append(ix)
        hits,notes=screen_text.search(indexes,args['queries'],fuzzy=args.get('fuzzy',False),combine=True)
        results=[]
        for hit in hits[:args.get('limit',30)]:
            item=allowed[str(Path(hit.index.video).resolve())]
            results.append({'video_id':item['id'],'title':item['title'],'timestamp':hit.time,'text':hit.context,
                'query':hit.term,'score':hit.score,'url':ai_pack.time_link(item['source'],hit.time) if item['source'].startswith('https:') else None,
                'note':'OCR match, not independently verified screen content.'})
        return {'videos':[{'matches':results,'indexed_videos':len(indexes),'total_matches':len(hits),'warnings':notes,
                          'transfers':transfers,'note':None if indexes else 'No shared OCR indexes found. Set build_index=true only when OCR is wanted.'}]}


def run(operation,args):
    engine=Evidence()
    if operation=='_acquire_interval':
        from .selective import Segments
        item=engine.catalog.resolve(args['source'])
        assets,plan=Segments(engine,item,args['duration'],args['token']).acquire([(args['start'],args['end'])],args['width'],'segments')
        return {'available':[[max(a.start,args['start']),min(a.end,args['end'])] for a in assets if a.end>args['start'] and a.start<args['end']], 'plan':plan}
    # Locks are scoped to actual cache writes/acquisitions, not an entire batch/video.
    return {'video_info':engine.info,'video_transcript':engine.transcripts,
            'get_video_frames':engine.exact_frames,'watch_video':engine.watch,
            'find_on_screen':engine.find}[operation](args)


def main(spec_file):
    spec=read_json(Path(spec_file))
    result=Path(spec_file).with_name('result.json')
    try:
        value=run(spec['operation'],spec['args'])
        atomic_json(result,{'ok':True,'data':value})
        return 0
    except BaseException as exc:
        atomic_json(result,{'ok':False,'error':public_error(exc)})
        return 1

if __name__=='__main__':
    raise SystemExit(main(sys.argv[1]))
