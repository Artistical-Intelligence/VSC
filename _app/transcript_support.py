"""Normal desktop transcription, independent of MCP sharing and connections."""
from __future__ import annotations
import hashlib
import json
import math
from pathlib import Path
import re
import tempfile
from urllib.parse import urlparse

import ai_pack
from speech_models import validate_model
from vsc_mcp import speech
from vsc_mcp.common import APP_DIR, atomic_json, fingerprint, read_json, config

ISO3 = {'en':'eng','es':'spa','fr':'fra','de':'deu','it':'ita','pt':'por','ja':'jpn','ko':'kor','zh':'zho','ar':'ara','ru':'rus','hi':'hin'}

MODES = ('Captions first, then Whisper', 'Whisper from audio', 'Captions only')
FORMATS = ('txt', 'srt', 'vtt', 'json')
MEDIA_EXTENSIONS = '.mp4 .mkv .webm .mov .m4v .avi .ts .m2ts .wmv .mp3 .m4a .wav .ogg .flac .opus .aac .aiff .wma'


def _core():
    import video_screenshot_compiler
    return video_screenshot_compiler


def _args():
    return [x for x in _core().base_ytdlp_args() if x != '--no-check-certificates'] + ['--socket-timeout', '20', '--no-playlist']


def parse_source(value):
    value = str(value).strip().strip('"')
    if not value:
        raise ValueError('Enter a media file or video URL.')
    if value.lower().startswith(('https://', 'http://')):
        u = urlparse(value)
        if not u.hostname or u.username or u.password:
            raise ValueError('Use a public media URL without embedded credentials.')
        return value, None
    path = Path(value).expanduser().resolve(strict=True)
    if not path.is_file():
        raise ValueError('Select a media file, not a folder.')
    return str(path), path


def _check(stop):
    if stop is not None and stop.is_set():
        raise InterruptedError('Transcription stopped.')


def _language(value):
    if value in ('', 'auto', 'original'):
        return 'original'
    if not re.fullmatch(r'[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*', value):
        raise ValueError('Use auto or a language code such as en, es, ja or pt-BR.')
    return value.lower()


def _track(info, language):
    if language == 'original':
        return ai_pack.choose_caption_track(info)
    base = language.split('-')[0]
    for field, kind in (('subtitles', 'manual'), ('automatic_captions', 'automatic')):
        tracks = info.get(field) or {}
        candidates = [x for x in tracks if x.split('-')[0].lower() == base and tracks[x]]
        for key in sorted(candidates, key=lambda x: (x != language, not x.endswith('-orig'), len(x))):
            original = str(info.get('language') or '').split('-')[0].lower()
            return {'key': key, 'kind': kind, 'language': base, 'name': key,
                    'translated': bool(original and original != base and kind == 'automatic'),
                    'original_language': original or None}
    return None


def _sidecars(path, language):
    choices = []
    for ext in ('.vtt', '.srt', '.ass', '.json3'):
        choices.extend(path.parent.glob(path.stem + '*' + ext))
    # Never accidentally treat a different video with a common filename prefix as a sidecar.
    choices = [p for p in choices if p.stem == path.stem or p.stem.startswith(path.stem + '.')]
    if language != 'original':
        base = language.split('-')[0]
        choices = [p for p in choices if p.stem[len(path.stem):].lstrip('.').split('-')[0] == base]
    return sorted(set(choices), key=lambda p: (p.stem != path.stem, len(p.name), p.name))


def _probe(path, stop):
    core = _core()
    return ai_pack.probe_video(core.find_ffprobe(core.find_ffmpeg()), path, stop)


def _local_captions(path, language, stop, folder):
    for candidate in _sidecars(path, language):
        _check(stop)
        cues = ai_pack.parse_caption_file(candidate)
        if cues:
            return cues, {'kind': 'sidecar', 'file': candidate.name, 'language': language}
    details = _probe(path, stop)
    for stream in details.get('subtitle_streams', []):
        lang = str((stream.get('tags') or {}).get('language') or '')
        if language != 'original':
            base = language.split('-')[0]
            if lang.lower() not in (base, ISO3.get(base)):
                continue
        target = folder / 'embedded.vtt'
        result = ai_pack.run_cmd([_core().find_ffmpeg(), '-v', 'error', '-i', str(path),
                                 '-map', f"0:{int(stream['index'])}", '-c:s', 'webvtt', '-y', str(target)], stop, timeout=300)
        if result.returncode == 0 and target.exists():
            cues = ai_pack.parse_caption_file(target)
            if cues:
                return cues, {'kind': 'embedded', 'language': lang or 'unknown'}
    return [], {}


def _cache_key(source, path, mode, model, language, prompt):
    settings = config()
    parts = [source, mode, model, language, prompt, 'transcripts-v3', str(settings['speech_vad']), settings['speech_device']]
    if path:
        parts.append(fingerprint(path))
        for p in _sidecars(path, language):
            parts.append(fingerprint(p))
    return hashlib.sha256('\0'.join(parts).encode()).hexdigest()


@ai_pack.scoped_processes("transcripts")
def create_transcript(source, *, mode=MODES[0], model=None, language='original', prompt='',
                      cached_path=None, refresh=False, emit=lambda x: None, stop_event=None):
    """No MCP catalog is touched: ordinary local media stays private."""
    if mode not in MODES:
        raise ValueError('Invalid transcript mode.')
    model = validate_model(model or config()['speech_model'])
    language = _language(language)
    source, local = parse_source(source)
    if cached_path and Path(cached_path).is_file() and local is None:
        local = Path(cached_path).resolve()
    key = _cache_key(source, local, mode, model, language, prompt)
    cache = APP_DIR / 'transcript-state' / 'cache' / (key + '.json')
    cached = read_json(cache)
    if cached and not refresh:
        emit('Reusing the completed transcript cache.')
        return {**cached, 'cached': True}
    _check(stop_event)
    info = None
    title = local.stem if local else 'Video'
    # Only fetch metadata when necessary. A supplied local audio-containing file
    # can be transcribed without touching the network even if its URL is known.
    if local is None or (mode != 'Whisper from audio' and source.startswith(('http://', 'https://'))):
        emit('Reading caption availability and video details…')
        r = ai_pack.run_cmd(_args() + ['--dump-single-json', '--skip-download', source], stop_event, timeout=180)
        if r.returncode:
            raise RuntimeError('Could not retrieve video details. No audio fallback was started. ' + r.stderr[-700:])
        info = json.loads(r.stdout)
        if info.get('_type') in ('playlist', 'multi_video') or info.get('is_live') or info.get('live_status') == 'is_upcoming':
            raise ValueError('Use completed individual videos. Expand playlists in Download first.')
        title = info.get('title') or title
    work_root = APP_DIR / 'transcript-state' / 'work'
    work_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='job-', dir=work_root) as tmp:
        folder = Path(tmp)
        cues, provenance = [], {}
        if mode != 'Whisper from audio':
            if info:
                track = _track(info, language)
                if track:
                    emit('Retrieving captions without downloading video or audio…')
                    subtitle = ai_pack.download_caption(info, track, _args(), folder, stop_event)
                    if subtitle is None:
                        raise RuntimeError('The advertised captions could not be downloaded. Audio fallback was not started.')
                    cues = ai_pack.parse_caption_file(subtitle)
                    provenance = {**track, 'description': ai_pack.describe_track(track)}
            if not cues and local:
                cues, provenance = _local_captions(local, language, stop_event, folder)
        if cues:
            data = {'segments': [{'start': a, 'end': b, 'text': text} for a, b, text in cues],
                    'language': provenance.get('language', language)}
        elif mode == 'Captions only':
            raise ValueError('No matching captions were found. Captions-only mode did not download audio.')
        else:
            _check(stop_event)
            audio = local
            if audio is not None and not _probe(audio, stop_event).get('audio_streams'):
                if source.startswith(('https://', 'http://')):
                    audio = None
                else:
                    raise ValueError('This media file has no audio stream. Add its original URL to obtain audio.')
            if audio is None:
                emit('Downloading audio only for Whisper; the video is not downloaded…')
                r = ai_pack.run_cmd(_args() + ['-f', 'bestaudio', '--max-filesize', '2G',
                    '-o', str(folder / 'audio.%(ext)s'), source], stop_event, timeout=7200)
                candidates = [p for p in folder.glob('audio.*') if p.suffix not in ('.part', '.ytdl', '.tmp')]
                if r.returncode or len(candidates) != 1:
                    raise RuntimeError('Could not acquire a complete audio-only stream. ' + r.stderr[-500:])
                audio = candidates[0]
            data = speech.transcribe(audio, language, emit, stop_event, model=model, prompt=prompt)
            provenance = {'kind': 'local_whisper', 'model': model, 'language': data.get('language'),
                          'description': 'Locally recognized speech; not a translation.'}
        _check(stop_event)
        result = {**data, 'source': source, 'title': str(title), 'provenance': provenance,
                  'cached': False, 'cache_key': key, 'mode': mode,
                  'status': 'available' if data.get('segments') else 'no_speech'}
        atomic_json(cache, result)
        return result


def timestamp(seconds, separator='.'):
    if not isinstance(seconds, (int, float)) or not math.isfinite(seconds) or seconds < 0:
        raise ValueError('Transcript timestamps must be finite and nonnegative.')
    millis = round(seconds * 1000)
    sec, ms = divmod(millis, 1000)
    minute, sec = divmod(sec, 60)
    hour, minute = divmod(minute, 60)
    return f'{hour:02d}:{minute:02d}:{sec:02d}{separator}{ms:03d}'


def export_transcript(data, output_root, formats=FORMATS):
    formats = tuple(formats)
    if not formats or any(f not in FORMATS for f in formats):
        raise ValueError('Select at least one transcript export format.')
    core = _core()
    identity = hashlib.sha256(str(data['source']).encode()).hexdigest()[:8]
    folder = Path(output_root) / 'Transcripts' / (core.safe_name(data['title'], max_len=70) + ' [' + identity + ']')
    folder.mkdir(parents=True, exist_ok=True)
    segments = data.get('segments', [])
    txt, srt, vtt = [], [], ['WEBVTT\n']
    for i, row in enumerate(segments, 1):
        start, end = float(row['start']), float(row['end'])
        if end < start:
            raise ValueError('A transcript segment ends before it starts.')
        text = str(row['text']).strip().replace('\r', '')
        txt.append(f'[{timestamp(start)}] {text}')
        srt.append(f"{i}\n{timestamp(start, ',')} --> {timestamp(end, ',')}\n{text}\n")
        vtt.append(f'{timestamp(start)} --> {timestamp(end)}\n{text}\n')
    values = {'txt': '\n'.join(txt) + '\n', 'srt': '\n'.join(srt), 'vtt': '\n'.join(vtt),
              'json': json.dumps(data, ensure_ascii=False, indent=2) + '\n'}
    paths = []
    for kind in formats:
        target = folder / ('transcript.' + kind)
        temp = target.with_suffix(target.suffix + '.tmp')
        temp.write_text(values[kind], encoding='utf-8')
        temp.replace(target)
        paths.append(str(target))
    return {'folder': str(folder), 'files': paths, 'segments': len(segments)}
