"""Single-pass audio decoder. Keep just one window and the tail needed for its successor."""
from __future__ import annotations
import json
import math
import os
from pathlib import Path
import re
import subprocess
import wave

RATE = 16000
WINDOW = 600
OVERLAP = 12


def windows(source, folder, ffmpeg, seconds=WINDOW, overlap=OVERLAP):
    """Yield one reusable WAV, source offset and duration. FFmpeg cannot read ahead past its pipe."""
    if not 0 < overlap < seconds:
        raise ValueError('Bad audio window.')
    target = folder / 'part.wav'
    command = [ffmpeg, '-nostdin', '-loglevel', 'error', '-i', str(source), '-map', '0:a:0',
               '-ac', '1', '-ar', str(RATE), '-f', 's16le', 'pipe:1']
    with (folder / 'audio-error.txt').open('w+b') as log:
        proc = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=log, stdin=subprocess.DEVNULL,
                                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        try:
            offset, tail = 0, b''
            while True:
                seen = len(tail)
                with wave.open(str(target), 'wb') as wav:
                    wav.setparams((1,2,RATE,0,'NONE','not compressed'))
                    wav.writeframesraw(tail)
                    while seen < seconds * RATE * 2:
                        data = proc.stdout.read(min(262144, seconds * RATE * 2 - seen))
                        if not data:
                            break
                        if len(data) % 2:
                            raise ValueError('Incomplete audio sample.')
                        seen += len(data)
                        wav.writeframesraw(data)
                        tail = (tail + data)[-overlap*RATE*2:]
                if seen <= (len(tail) if offset else 0):
                    break
                yield target, offset, seen / (RATE * 2)
                if seen < seconds * RATE * 2:
                    break
                offset += seconds - overlap
            if proc.wait(timeout=20):
                log.seek(max(0, log.tell()-800))
                raise RuntimeError('Audio decode failed. ' + log.read().decode(errors='replace'))
            if not offset and not seen:
                raise ValueError('No decodable audio samples.')
        finally:
            proc.stdout.close()
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            target.unlink(missing_ok=True)


def _norm(text):
    return ''.join(c for c in text.casefold() if c.isalnum())


def _append(output, row, boundary):
    # Remove repeated words only when the two time spans cover the same speech.
    if output and boundary and row['start'] < output[-1]['end']:
        old = output[-1]
        words = row['text'].split()
        prev = old['text'].split()
        if _norm(old['text']) == _norm(row['text']):
            old['end'] = max(old['end'], row['end'])
            return
        for count in range(min(len(prev),len(words),50),1,-1):
            if _norm(' '.join(prev[-count:])) == _norm(' '.join(words[:count])):
                row['text'] = ' '.join(words[count:])
                if not row['text']:
                    old['end'] = max(old['end'],row['end'])
                    return
                break
    if output:
        row['start'] = max(output[-1]['end'],row['start'])
    if row['end'] > row['start']:
        output.append(row)


def merge(output, local, offset, duration, overlap=OVERLAP):
    """Retain the better-context side of the overlap and restore source time."""
    incoming = []
    for item in local:
        a, b = float(item['start']), float(item['end'])
        if not math.isfinite(a) or not math.isfinite(b) or b < a:
            raise ValueError('The recognizer returned invalid timestamps.')
        text = item['text'].strip()
        if text and min(duration,b) > max(a,0):
            incoming.append(dict(start=offset+max(0,a), end=offset+min(duration,b), text=text))
    if not incoming:
        return
    if not offset or not output or output[-1]['end'] <= offset:
        for row in incoming:
            _append(output,row,False)
        return
    seam = offset + overlap / 2
    # Look first for a common pause between segments in both transcriptions.
    times = [seam]
    for rows in (incoming, reversed(output)):
        for row in rows:
            if row['end'] < offset or row['start'] > offset+overlap:
                break
            times.extend([row['start'], row['end']])
    # Limit comparisons to the overlap.
    start = len(output)
    while start and output[start-1]['end'] > offset:
        start -= 1
    tail = output[start:]
    lead = [r for r in incoming if r['start'] < offset+overlap]
    for t in sorted(times,key=lambda x:abs(seam-x)):
        if offset+1 <= t <= offset+overlap-1 and not any(r['start'] < t < r['end'] for r in tail+lead):
            seam = t
            break
    # If one recognizer alone heard a line in the overlap, retain that line.
    def touches(r, rows):
        return any(min(r['end'],x['end']) > max(r['start'],x['start']) for x in rows)
    keep = [r for r in tail if (r['start']+r['end'])/2 < seam or not touches(r,lead)]
    chosen = [r for r in incoming if (r['start']+r['end'])/2 >= seam or not touches(r,keep)]
    del output[start:]
    for row in sorted(keep+chosen, key=lambda r:r['start']):
        _append(output,row,row['start'] < offset+overlap)


def recognize_cpp(spec, audio, language, use_gpu, threads):
    exe = spec['gpu_cli'] if use_gpu else spec['cpu_cli']
    target = audio.with_suffix('.json')
    target.unlink(missing_ok=True)
    args = [exe,'-m',spec['model_path'],'-f',str(audio),'-of',str(target.with_suffix('')),
            '-oj','-t',str(threads),'-bs','5','-l',language or 'auto']
    if spec.get('vad',True):
        args += ['--vad','-vm',spec['vad_path'],'-vsd','2000','-vp','400','-vspd','100']
    if not use_gpu:
        args.append('-ng')
    if spec.get('prompt'):
        args += ['--prompt',spec['prompt']]
    with audio.with_suffix('.log').open('w+b') as log:
        result = subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=log,
                                cwd=Path(exe).parent, creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        if result.returncode or not target.exists():
            log.seek(max(0,log.tell()-480))
            raise RuntimeError('whisper.cpp failed (%s). %s' % (result.returncode,log.read().decode(errors='replace')))
    data = json.loads(target.read_text(encoding='utf-8-sig'))
    rows = [dict(start=x['offsets']['from']/1000, end=x['offsets']['to']/1000, text=x['text'])
            for x in data['transcription']]
    return rows, data.get('result',{}).get('language'), None


def run(spec,folder,emit,threads):
    language = spec.get('language','original')
    language = None if language in ('original','auto','') else language.split('-')[0].lower()
    if spec.get('english_only'):
        if language not in (None,'en'):
            raise ValueError('This speech model supports English only.')
        language='en'
    native = bool(spec.get('cpu_cli'))
    gpu = bool(spec.get('gpu_cli'))
    device = spec.get('device','cpu')
    model = None
    confidence = None
    segments = []
    duration = 0
    approx = spec.get('duration') or 0
    for index,(audio,start,seconds) in enumerate(windows(spec['path'],folder,spec['ffmpeg']),1):
        duration = start + seconds
        emit(message=f'Transcribing section {index} from {int(start)//60}m {int(start)%60}s…')
        if native:
            try:
                rows, lang, prob = recognize_cpp(spec,audio,language,gpu,threads)
            except (OSError,RuntimeError,ValueError,KeyError,TypeError):
                if not gpu:
                    raise
                gpu = False
                emit(message='Graphics processing failed. Retrying this section on the CPU with the same model.')
                rows, lang, prob = recognize_cpp(spec,audio,language,False,threads)
        else:
            from faster_whisper import WhisperModel
            while True:
                try:
                    if model is None:
                        model = WhisperModel(spec['model_path'], device=device,
                            compute_type='int8' if device=='cpu' else 'int8_float16',
                            local_files_only=True,cpu_threads=threads,num_workers=1)
                    stream,info = model.transcribe(str(audio),language=language,task='transcribe',
                        beam_size=5,vad_filter=spec.get('vad',True),condition_on_previous_text=False,
                        initial_prompt=spec.get('prompt') or None)
                    rows = [dict(start=x.start,end=x.end,text=x.text) for x in stream]
                    lang,prob = info.language,info.language_probability
                    del stream,info
                    break
                except (RuntimeError,ValueError,OSError):
                    if device!='cuda':
                        raise
                    model = None
                    device = 'cpu'
                    emit(message='CUDA unavailable. Retrying this section on the CPU.')
        if rows and language is None and lang and lang!='auto':
            language,confidence=lang,prob
        merge(segments,rows,start,seconds)
        if approx:
            pct=min(99.9,100*duration/approx)
            emit(message=f'Transcribing: {pct:.1f}% · {round(duration)}s',progress=pct)
    return dict(model=spec['model'],language=language or 'unknown',language_probability=confidence,
                duration=duration,segments=segments,
                device=('vulkan' if gpu else 'cpu') if native else device)
