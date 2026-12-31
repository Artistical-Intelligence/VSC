"""Pinned Windows x64 whisper.cpp downloads. Only called during explicit setup."""
from __future__ import annotations
import hashlib
import os
from pathlib import Path
import shutil
import tempfile
import subprocess
from urllib.request import Request, urlopen
import zipfile

MODELS = {
    'small-q8': ('ggml-small-q8_0.bin', 264464607, '49c8fb02b65e6049d5fa6c04f81f53b867b5ec9540406812c643f177317f779f'),
    'turbo-q5': ('ggml-large-v3-turbo-q5_0.bin', 574041195, '394221709cd5ad1f40c46e6031ca61bce88931e6e088c188294c6d5a55ffa7e2'),
}
VAD = ('ggml-silero-v6.2.0.bin', 885098, '2aa269b785eeb53a82983a20501ddf7c1d9c48e33ab63a41391ac6c9f7fb6987')
CPU = ('cpu-b5907', 'https://github.com/ggml-org/whisper.cpp/releases/download/b5907/whisper-bin-x64.zip',
       9168428, 'ecca07b277d943e9b9f4712856a144b857271a6b333104e511e1988e80db582b')
VK = ('vulkan-domoticx-1', 'https://github.com/DomoticX/whisper.cpp-windows-vulkan/releases/download/v1.0/whisper.cpp-windows-vulkan.zip',
      18243443, 'b40e4284f9dcebb27f35e8685c60291b6e3c643df431a0933044bd6b4bd7090a')


def where(app, model, gpu=False):
    root = app / 'whisper-native'
    return (root / (VK if gpu else CPU)[0] / 'whisper-cli.exe',
            root / MODELS[model][0], root / VAD[0])


def ready(app, model, gpu=False):
    exe, weights, vad = where(app, model, gpu)
    try:
        return (exe.is_file() and (exe.parent / 'whisper.dll').is_file()
                and (exe.parent / '.complete').is_file()
                and weights.stat().st_size == MODELS[model][1] and vad.stat().st_size == VAD[1])
    except OSError:
        return False


def _check(stop):
    if stop is not None and stop.is_set():
        raise InterruptedError('Speech setup stopped.')


def _download(dest, url, length, expected, emit, stop, repair):
    _check(stop)
    if dest.is_file() and dest.stat().st_size == length:
        with dest.open('rb') as f:
            h = hashlib.sha256()
            for block in iter(lambda: f.read(1024*1024), b''):
                _check(stop)
                h.update(block)
        if h.hexdigest() == expected:
            return
    part = dest.with_suffix(dest.suffix + '.part')
    start = part.stat().st_size if part.is_file() else 0
    if start >= length or repair:
        start = 0
    headers = {'User-Agent':'VideoScreenshotCompiler/2026.12'}
    if start:
        headers['Range'] = f'bytes={start}-'
    emit('Downloading ' + dest.name)
    with urlopen(Request(url, headers=headers), timeout=45) as response:
        if not response.geturl().startswith('https://'):
            raise RuntimeError('Speech file redirected away from HTTPS.')
        if response.status == 200:
            start = 0
        elif response.status != 206 or not response.headers.get('Content-Range','').startswith(f'bytes {start}-'):
            part.unlink(missing_ok=True)
            raise RuntimeError('Unexpected download range. Retry setup.')
        total = start
        with part.open('ab' if start else 'wb') as f:
            while True:
                _check(stop)
                data = response.read(1024*1024)
                if not data:
                    break
                total += len(data)
                if total > length:
                    raise RuntimeError('Unexpected speech download length.')
                f.write(data)
                emit(f'{dest.name}  {100 * total / length:.0f}%')
    if total != length:
        raise RuntimeError('Incomplete speech download. Retry to resume.')
    h = hashlib.sha256()
    with part.open('rb') as f:
        for block in iter(lambda: f.read(1024*1024), b''):
            _check(stop)
            h.update(block)
    if h.hexdigest() != expected:
        part.unlink(missing_ok=True)
        raise RuntimeError('Speech file verification failed. Retry setup.')
    part.replace(dest)


def _engine(root, package, emit, stop, repair):
    name, url, length, digest = package
    dest = root / name
    if not repair and all((dest/p).is_file() for p in ('.complete','whisper-cli.exe','whisper.dll')):
        return
    archive = root / (name + '.zip')
    _download(archive, url, length, digest, emit, stop, repair)
    with tempfile.TemporaryDirectory(dir=root) as stage:
        with zipfile.ZipFile(archive) as z:
            for entry in z.namelist():
                filename = Path(entry).name
                if filename in ('whisper-cli.exe','whisper.dll') or (filename.startswith('ggml') and filename.endswith('.dll')):
                    (Path(stage) / filename).write_bytes(z.read(entry))
        if not (Path(stage)/'whisper-cli.exe').is_file():
            raise RuntimeError('Missing speech executable.')
        _check(stop)
        dest.mkdir(exist_ok=True)
        (dest/'.complete').unlink(missing_ok=True)
        for p in Path(stage).iterdir():
            p.replace(dest/p.name)
        (dest/'.complete').write_text(digest)
    archive.unlink(missing_ok=True)


def _check_engine(directory):
    # Check that the runtime starts without loading weights or timing inference.
    executable = directory / 'whisper-cli.exe'
    try:
        result = subprocess.run([str(executable), '--help'], cwd=directory,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            timeout=20, creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
    except (OSError,subprocess.TimeoutExpired) as exc:
        (directory / '.complete').unlink(missing_ok=True)
        raise RuntimeError('Could not start the Windows speech engine. ' + str(exc)) from exc
    if result.returncode or b'--vad' not in result.stdout:
        (directory / '.complete').unlink(missing_ok=True)
        raise RuntimeError('Speech runtime check failed. Check the Microsoft Visual C++ x64 Redistributable and retry.')


def install(app, model, device, emit, stop, repair=False):
    gpu = device == 'vulkan'
    if not repair and ready(app, model) and (not gpu or ready(app, model, True)):
        return device
    if os.name != 'nt':
        raise RuntimeError('Native setup requires Windows x64.')
    root = app / 'whisper-native'
    root.mkdir(parents=True, exist_ok=True)
    required = sum(n for filename,n,_ in (MODELS[model],VAD) if not (root/filename).is_file())
    if shutil.disk_usage(root).free < required + 150_000_000:
        raise RuntimeError('Free at least %.1f GB for local speech.' % ((required+150_000_000)/1e9))
    _engine(root, CPU, emit, stop, repair)
    _check_engine(root / CPU[0])
    for item, repo in ((VAD,'ggml-org/whisper-vad'),(MODELS[model],'ggerganov/whisper.cpp')):
        filename, length, checksum = item
        _download(root/filename, f'https://huggingface.co/{repo}/resolve/main/{filename}', length, checksum, emit, stop, repair)
    if gpu:
        try:
            _engine(root, VK, emit, stop, repair)
            _check_engine(root / VK[0])
        except InterruptedError:
            raise
        except Exception as error:
            emit('Graphics setup unavailable. Using the CPU with the same model. ' + str(error)[:100])
            return 'cpu'
    return device
