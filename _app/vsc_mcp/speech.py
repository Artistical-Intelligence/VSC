"""Shared local speech engine for normal VSC workflows and MCP.

Normal program setup prepares the selected model automatically. Model packages
and the speech interpreter are isolated from the main media/OCR environment.
Inference never downloads models or sends audio to an external service.
"""
from __future__ import annotations
from contextlib import contextmanager
import json
import os
from pathlib import Path
import queue
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time

from .common import APP_DIR, atomic_json, config, read_json, state_root
from speech_models import MODELS, validate_model
from . import native_speech as native

SETUP_VERSION = 2


def runtime_root():
    return APP_DIR / 'speech-runtime'


def python_path():
    return runtime_root() / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')


def _model_record(model):
    raw = read_json(runtime_root() / 'ready.json', {}) or {}
    record = (raw.get('installed_models') or {}).get(model)
    if isinstance(record, dict) and record.get('path'):
        path = APP_DIR / record['path']
        if all((path / name).is_file() for name in ('model.bin', 'config.json', 'tokenizer.json')):
            return {**record, 'resolved_path': str(path)}
    # Reuse the first MCP release's Hugging Face cache without a second download.
    if raw.get('model') == model:
        repo = MODELS.get(model, {}).get('repo', '')
        parent = APP_DIR / 'speech-models' / ('models--' + repo.replace('/', '--')) / 'snapshots'
        for path in sorted(parent.glob('*')):
            if all((path / name).is_file() for name in ('model.bin', 'config.json', 'tokenizer.json')):
                return {'path': str(path.relative_to(APP_DIR)), 'resolved_path': str(path), 'legacy': True}
    return None


def ready(model=None):
    model = model or config()['speech_model']
    if model in native.MODELS:
        return native.ready(APP_DIR,model)
    return python_path().is_file() and _model_record(model) is not None


def installed_models():
    return [name for name in MODELS if ready(name)]


def _stop_process(process):
    if process.poll() is not None:
        return
    if os.name == 'nt':
        subprocess.run(['taskkill', '/PID', str(process.pid), '/T', '/F'],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0), timeout=15)
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()


def run_process(command, emit=lambda x: None, stop_event=None, timeout=7200, env=None):
    """Stream progress, retain a bounded error tail, and kill only our process tree."""
    if stop_event is not None and stop_event.is_set():
        raise InterruptedError('Stopped before starting local speech.')
    kwargs = {'creationflags': getattr(subprocess, 'CREATE_NO_WINDOW', 0) |
              getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)} if os.name == 'nt' else {'start_new_session': True}
    process = subprocess.Popen([str(x) for x in command], stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               text=True, encoding='utf-8', errors='replace', bufsize=1,
                               env=env, **kwargs)
    lines = queue.Queue()
    def read():
        try:
            for line in process.stdout:
                lines.put(line.rstrip())
        finally:
            lines.put(None)
    threading.Thread(target=read, daemon=True).start()
    started = time.monotonic()
    tail = []
    try:
        ended = False
        while not ended:
            if stop_event is not None and stop_event.is_set():
                raise InterruptedError('Stopped; completed transcripts and downloaded model files were kept.')
            if time.monotonic() - started > timeout:
                raise TimeoutError('Speech operation timed out; retry to reuse existing downloaded files.')
            try:
                line = lines.get(timeout=0.15)
            except queue.Empty:
                continue
            if line is None:
                ended = True
                continue
            if not line:
                continue
            tail.append(line)
            tail = tail[-14:]
            try:
                item = json.loads(line)
            except ValueError:
                item = {}
            emit(str(item.get('message') or item.get('error') or line)[-800:])
        code = process.wait(timeout=10)
        if code:
            raise RuntimeError('Speech operation failed: ' + '\n'.join(tail)[-2200:])
    except BaseException:
        _stop_process(process)
        raise
    finally:
        if process.stdout:
            process.stdout.close()


@contextmanager
def operation_lock(name, emit=lambda x: None, stop_event=None):
    """Share a lock across GUI, setup and MCP processes; cancellation stays responsive."""
    path = APP_DIR / ('.speech-' + name + '.lock')
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a+b') as f:
        if f.tell() == 0:
            f.write(b'0'); f.flush()
        waiting = False
        while True:
            if stop_event is not None and stop_event.is_set():
                raise InterruptedError('Stopped while waiting for local speech.')
            try:
                f.seek(0)
                if os.name == 'nt':
                    import msvcrt
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except (OSError, BlockingIOError):
                if not waiting:
                    emit('Waiting for another local speech operation…'); waiting = True
                time.sleep(0.15)
        try:
            yield
        finally:
            f.seek(0)
            if os.name == 'nt':
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)


def _environment():
    env = dict(os.environ)
    env.update({'ORT_DISABLE_TELEMETRY': '1', 'HF_HUB_DISABLE_TELEMETRY': '1', 'HF_HUB_DISABLE_SYMLINKS_WARNING': '1',
                'PIP_DISABLE_PIP_VERSION_CHECK': '1', 'PYTHONUNBUFFERED': '1', 'PYTHONIOENCODING': 'utf-8',
                'UV_PYTHON_INSTALL_DIR': str(APP_DIR / 'speech-python'),
                'UV_CACHE_DIR': str(APP_DIR / 'speech-package-cache'),
                'UV_PYTHON_BIN_DIR': str(APP_DIR / 'speech-python-bin'),
                'PIP_CACHE_DIR': str(APP_DIR / 'pip-cache')})
    return env


def _create_runtime(emit, stop_event):
    py = python_path()
    if py.is_file():
        return
    env = _environment()
    if (3, 10) <= sys.version_info[:2] <= (3, 12):
        emit('Preparing the private speech environment…')
        run_process([sys.executable, '-m', 'venv', runtime_root()], emit, stop_event, env=env)
        return
    # Python 3.14 on the main application is not a reason to ask the user to
    # install/downgrade Python manually: obtain a private supported interpreter.
    bootstrap = APP_DIR / 'tools' / 'speech-bootstrap'
    if not (bootstrap / 'uv').is_dir():
        emit('Preparing the automatic Python 3.12 installer…')
        run_process([sys.executable, '-m', 'pip', 'install', '--only-binary=:all:',
                     '--target', bootstrap, 'uv>=0.9,<1'], emit, stop_event, env=env)
    env['PYTHONPATH'] = str(bootstrap)
    emit('Preparing private Python 3.12 for speech (your system Python is unchanged)…')
    run_process([sys.executable, '-m', 'uv', 'venv', '--python', '3.12', '--managed-python',
                 '--seed', '--allow-existing', runtime_root()], emit, stop_event, env=env)
    if not py.is_file():
        raise RuntimeError('The private speech Python interpreter was not created.')


def install(emit=lambda x: None, model=None, stop_event=None, repair=False, *, device=None):
    """Normal startup setup plus model-selection setup; no per-use install checkbox."""
    model = validate_model(model or config()['speech_model'])
    with operation_lock('setup', emit, stop_event):
        if model in native.MODELS:
            device = device or config()['speech_device']
            return native.install(APP_DIR,model,device if device=='vulkan' else 'cpu',emit,stop_event,repair)
        if ready(model) and not repair:
            emit(f'Local speech ready: {model}.')
            return
        free = shutil.disk_usage(APP_DIR).free
        reserve = max(1_500_000_000, int(MODELS[model]['bytes'] * 1.25) + 900_000_000)
        if free < reserve:
            raise RuntimeError(f'Local speech setup needs about {reserve / 1e9:.1f} GB of free working space. Free space and restart VSC to resume.')
        _create_runtime(emit, stop_event)
        py = python_path()
        packages = runtime_root() / 'packages-ready.json'
        package_info = read_json(packages, {}) or {}
        if package_info.get('schema') != SETUP_VERSION or repair:
            emit('Installing speech recognition packages in the private runtime…')
            run_process([py, '-m', 'pip', 'install', '--disable-pip-version-check',
                         '--only-binary=:all:', 'faster-whisper>=1.1,<2'], emit, stop_event, env=_environment())
            atomic_json(packages, {'schema': SETUP_VERSION})
        emit(f"Preparing {model} ({MODELS[model]['size']} model download)…")
        with tempfile.TemporaryDirectory(prefix='vsc-speech-setup-', dir=state_root()) as folder:
            spec = Path(folder) / 'spec.json'
            atomic_json(spec, {'operation': 'install', 'repo': MODELS[model]['repo'],
                               'model_dir': str(APP_DIR / 'speech-models')})
            run_process([py, '-u', Path(__file__).with_name('speech_worker.py'), spec], emit,
                         stop_event, timeout=14400, env=_environment())
            result = read_json(Path(folder) / 'installed.json', {})
            model_path = Path(result.get('path', ''))
            if not model_path.is_dir():
                raise RuntimeError('The speech model did not pass its installation check.')
            record = {'path': str(model_path.relative_to(APP_DIR)), 'repo': MODELS[model]['repo']}
            previous = read_json(runtime_root() / 'ready.json', {}) or {}
            models = previous.get('installed_models', {})
            # Keep the original small/tiny cache recorded too when upgrading.
            old_name = previous.get('model')
            if old_name in MODELS and old_name not in native.MODELS and old_name not in models:
                old = _model_record(old_name)
                if old:
                    models[old_name] = {'path': old['path'], 'repo': MODELS[old_name]['repo']}
            models[model] = record
            atomic_json(runtime_root() / 'ready.json', {'schema': SETUP_VERSION, 'installed_models': models})
        emit(f'Local speech ready: {model}.')


def transcribe(path: Path, language='original', emit=lambda x: None, stop_event=None, *, model=None, prompt=''):
    model = validate_model(model or config()['speech_model'])
    if not ready(model):
        raise RuntimeError('Speech setup is incomplete. Restart VSC to resume setup, or use Retry speech setup on Transcripts.')
    path = Path(path).resolve(strict=True)
    with operation_lock('inference', emit, stop_event):
        with tempfile.TemporaryDirectory(prefix='vsc-asr-', dir=state_root()) as folder:
            spec = Path(folder) / 'spec.json'
            import video_screenshot_compiler as core
            settings = config()
            ffmpeg = core.find_ffmpeg()
            options = dict(path=str(path),language=language,model=model,
                           device=settings['speech_device'],ffmpeg=ffmpeg,
                           vad=settings['speech_vad'],prompt=str(prompt)[:2000],
                           english_only=bool(MODELS[model].get('english_only')))
            probe = shutil.which('ffprobe')
            if probe:
                try:
                    result = subprocess.run([probe,'-v','error','-show_entries','format=duration',
                        '-of','default=nw=1:nk=1',str(path)],stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=10,
                        creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
                    duration = float(result.stdout)
                    if 0 < duration < 1e9:
                        options['duration'] = duration
                except (OSError,ValueError,subprocess.TimeoutExpired):
                    pass
            if model in native.MODELS:
                exe,weights,vad = native.where(APP_DIR,model)
                options.update(cpu_cli=str(exe),model_path=str(weights),vad_path=str(vad))
                if options['device']=='vulkan' and native.ready(APP_DIR,model,True):
                    options['gpu_cli'] = str(native.where(APP_DIR,model,True)[0])
                py = sys.executable
            else:
                options['model_path'] = _model_record(model)['resolved_path']
                if options['device'] != 'cuda':
                    options['device'] = 'cpu'
                py = python_path()
            atomic_json(spec, options)
            env = _environment()
            env['HF_HUB_OFFLINE'] = '1'
            emit(f'Transcribing locally with {model}…')
            run_process([py, '-u', Path(__file__).with_name('speech_worker.py'), spec],
                         emit, stop_event, timeout=24 * 3600, env=env)
            data = read_json(Path(folder) / 'transcript.json')
            if not isinstance(data, dict) or not isinstance(data.get('segments'), list):
                raise RuntimeError('The speech engine did not return a usable transcript.')
            return data


def pack_fallback(source, emit, stop_event=None):
    """Prepare for AI fallback uses already-local media only; no hidden video download."""
    import ai_pack
    import video_screenshot_compiler as core
    if not ai_pack.probe_video(core.find_ffprobe(core.find_ffmpeg()), Path(source), stop_event).get('audio_streams'):
        raise ValueError('This file has no audio track. Use Transcripts with the original URL to retrieve audio only.')
    data = transcribe(Path(source), 'original', lambda x: emit('status', x), stop_event)
    return ([(s['start'], s['end'], s['text']) for s in data['segments']],
            f"Local Whisper transcription ({data['language']}); original spoken language, not a translation.")
