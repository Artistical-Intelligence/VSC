"""Runs only inside the private speech environment; communicates using JSON lines."""
from __future__ import annotations
import json
import os
from pathlib import Path
import sys


def emit(**values):
    print(json.dumps(values, ensure_ascii=False), flush=True)


def main():
    spec_path = Path(sys.argv[1])
    spec = json.loads(spec_path.read_text(encoding='utf-8'))
    if spec.get('operation') == 'install':
        from faster_whisper import WhisperModel
        from huggingface_hub import snapshot_download
        emit(message='Downloading speech model; existing cached files are reused.')
        path = snapshot_download(spec['repo'], cache_dir=spec['model_dir'],
                                 allow_patterns=['config.json', 'model.bin', 'tokenizer.json',
                                                 'vocabulary.*', 'preprocessor_config.json'])
        emit(message='Checking model load and local speech recognition…')
        model = WhisperModel(path, device='cpu', compute_type='int8', local_files_only=True,
                             cpu_threads=max(1, min(4, (os.cpu_count() or 2) - 1)))
        # Exercise inference, not merely model-file existence. Silence is not
        # user media and is never uploaded. This also checks package compatibility.
        import numpy as np
        segments, _ = model.transcribe(np.zeros(16000, dtype=np.float32), language='en',
                                       beam_size=1, vad_filter=False)
        list(segments)
        # Also check the packaged voice-activity detector used for actual jobs.
        vad_segments, _ = model.transcribe(np.zeros(16000, dtype=np.float32), language='en',
                                           beam_size=1, vad_filter=True)
        list(vad_segments)
        spec_path.with_name('installed.json').write_text(json.dumps({'path': path}), encoding='utf-8')
        emit(message='Speech model checked and ready.')
        return
    from speech_chunks import run
    threads = max(1, min(8, (os.cpu_count() or 2) - 1))
    output = run(spec,spec_path.parent,emit,threads)
    target = spec_path.with_name('transcript.json')
    temp = target.with_suffix('.tmp')
    temp.write_text(json.dumps(output, ensure_ascii=False), encoding='utf-8')
    temp.replace(target)
    emit(message='Transcription complete.', progress=100)


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        emit(error=str(exc))
        sys.exit(1)
