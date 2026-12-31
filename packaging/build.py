"""Build a Windows x64 distribution from a closed list of reviewed files."""
from __future__ import annotations
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import tarfile
import time
from urllib.request import Request, urlopen
from urllib.parse import urlsplit
import zipfile

ROOT = Path(__file__).resolve().parents[1]
PACK = ROOT / 'packaging'
DIST = ROOT / 'dist'
CACHE = Path(os.environ.get('VSC_BUILD_CACHE', ROOT / '.release-cache'))
META = json.loads((PACK/'release.json').read_bytes())
VERSION = META['version']
if not re.fullmatch(r'\d{4}\.\d{2}\.\d{2}\.\d+', VERSION):
    raise ValueError('Bad release name')
TARGET = DIST / f'VSC-{VERSION}-Windows-x64.zip'
ALLOWED_HOSTS = {'files.pythonhosted.org', 'github.com', 'raw.githubusercontent.com', 'huggingface.co'}
PY = '_app/python/'
LIB = PY + 'Lib/site-packages/'


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def download(item):
    name = item['name']
    src = urlsplit(item['url'])
    if src.scheme != 'https' or src.hostname not in ALLOWED_HOSTS or Path(name).name != name:
        raise ValueError('Unknown input')
    output = CACHE / name
    if not output.exists() or digest(output) != item['sha256']:
        for attempt in range(3):
            temp = CACHE / (name+'.partial')
            try:
                with urlopen(Request(item['url'], headers={'User-Agent':'VSC-portable-builder'}),timeout=120) as r:
                    if not r.geturl().startswith('https://'):
                        raise ValueError('Insecure redirect')
                    with temp.open('wb') as f:
                        while block := r.read(1024*1024):
                            f.write(block)
                if digest(temp) != item['sha256']:
                    raise ValueError('Unexpected file digest for '+name)
                temp.replace(output)
                break
            except OSError:
                if attempt == 2:
                    raise
                time.sleep(3+attempt)
            finally:
                temp.unlink(missing_ok=True)
    print('Verified', name, flush=True)
    return output


def safe(path):
    if not path or '\\' in path or ':' in path or any(part in ('', '..', '.') for part in path.split('/')):
        raise ValueError('Invalid path '+path)
    if PurePosixPath(path).is_absolute():
        raise ValueError(path)


def package():
    CACHE.mkdir(exist_ok=True,parents=True)
    DIST.mkdir(exist_ok=True)
    if digest(PACK/'inputs.json') != META['inputs_sha256']:
        raise ValueError('Unreviewed download list')
    inputs = json.loads((PACK/'inputs.json').read_bytes())
    with ThreadPoolExecutor(max_workers=5) as pool:
        files = list(pool.map(download, inputs))
    seen = set()
    hashes = hashlib.sha256()
    partial = TARGET.with_suffix('.partial')
    with zipfile.ZipFile(partial,'w',compression=zipfile.ZIP_DEFLATED,compresslevel=6) as bundle:
        repair_files = {}

        def put(path, data, package='app', member=''):
            safe(path)
            if '__pycache__' in path.split('/') or path.endswith(('.pyc','.pyo','.pdb')):
                return
            if path.casefold() in seen:
                raise ValueError('Duplicate in distribution '+path)
            seen.add(path.casefold())
            value = hashlib.sha256(data)
            hashes.update(path.encode('utf8')+b'\0'+value.digest())
            if path.startswith('_app/') and not path.startswith('_app/notices/'):
                repair_files[path] = [package, member, len(data), value.hexdigest()]
            z = zipfile.ZipInfo('VSC/'+path, (2026,12,31,0,0,0))
            z.create_system = 3
            z.external_attr = 0o100644 << 16
            bundle.writestr(z,data,compress_type=zipfile.ZIP_DEFLATED,compresslevel=5)

        # Never walk an installed application, a runner profile or a developer workspace.
        for name, expected in sorted(META['source'].items()):
            safe(name)
            path = ROOT / name
            if path.is_symlink() or not path.resolve().is_relative_to(ROOT) or digest(path) != expected:
                raise ValueError('File changed after review: '+name)
            put(name, path.read_bytes())
        put('START HERE.txt', (
            'Video Screenshot Compiler '+VERSION+' for Windows x64\r\n\r\n'
            'Extract the entire ZIP first. Open the VSC folder and double-click\r\n'
            'Run Video Screenshot Compiler.bat. Keep the _app folder next to it.\r\n'
            'Python, video tools, screen text reading and Small Q8 speech recognition\r\n'
            'are included. Keep Small Q8 selected and click Use this choice to work\r\n'
            'offline, or select Later. Larger models and graphics support are optional.\r\n\r\n'
            '1. In Download, add a video link and click Download All, or load a file.\r\n'
            '2. Choose Create Files, Prepare for AI or Search in Video. You can also\r\n'
            '   open a local file directly in Create Files or Search in Video.\r\n\r\n'
            'Keep the ZIP nearby for offline repair. Missing dependencies can also\r\n'
            'be restored online. Online videos and external services need internet.\r\n\r\n'
            'Keep your working folder private and share only the original ZIP.\r\n'
            'See README.txt for full instructions.\r\n').encode('utf8'))
        put('_app/notices/dependencies.json',(PACK/'inputs.json').read_bytes())
        put('_app/notices/SOURCES.txt',(
            'The original dependency archives and hashes are in dependencies.json.\n'
            'Python and Python package licenses are preserved beside the libraries.\n'
            'FFmpeg and FFprobe are distributed as separate, unmodified programs.\n'
            'Build details and GPL terms are in the ffmpeg folder.\n'
            'https://github.com/GyanD/codexffmpeg/releases/tag/9.1\n'
            'https://github.com/FFmpeg/FFmpeg/tree/74e4393595\n'
            'aria2 source, libraries and build instructions are listed in the aria2 folder.\n'
            'https://github.com/aria2/aria2/releases/tag/release-1.37.0\n'
            'https://github.com/denoland/deno/tree/v2.9.10\n').encode())
        speech = '_app/whisper-native/'
        cpu = speech + 'cpu-b5907/'
        for item, file in zip(inputs, files, strict=True):
            if file.name.endswith('-LICENSE.txt'):
                put('_app/notices/speech/' + file.name, file.read_bytes())
                continue
            if file.name in ('ggml-small-q8_0.bin', 'ggml-silero-v6.2.0.bin'):
                put(speech + file.name, file.read_bytes(), file.name)
                continue
            if file.name == 'whisper-bin-x64.zip':
                put(cpu + '.complete', item['sha256'].encode('ascii'), 'marker', item['sha256'])
            if file.name.endswith('.tar.gz'):
                with tarfile.open(file,'r|gz') as tar:
                    for member in tar:
                        if not member.isfile() or not member.name.startswith('python/'):
                            raise ValueError(member.name)
                        put('_app/'+member.name,tar.extractfile(member).read(),file.name,member.name)
                continue
            if file.name=='deno-LICENSE.md':
                put('_app/notices/deno/LICENSE.md',file.read_bytes())
                continue
            with zipfile.ZipFile(file) as archive:
                for info in archive.infolist():
                    if info.is_dir():
                        continue
                    name = info.filename
                    safe(name)
                    leaf = name.rsplit('/',1)[-1]
                    if file.name.endswith('.whl'):
                        if '.data/data/' in name:
                            target = PY+name.split('.data/data/',1)[1]
                        elif '.data/' in name:
                            raise ValueError('Unknown wheel layout '+name)
                        else:
                            target = LIB+name
                    elif file.name == 'whisper-bin-x64.zip':
                        if leaf not in ('whisper-cli.exe', 'whisper.dll') and not (leaf.startswith('ggml') and leaf.endswith('.dll')):
                            continue
                        target = cpu + leaf
                    elif leaf in ('ffmpeg.exe','ffprobe.exe','aria2c.exe','deno.exe'):
                        target = '_app/tools/'+leaf
                    elif file.name.startswith('ffmpeg-') and leaf in ('README.txt','LICENSE'):
                        target = '_app/notices/ffmpeg/'+leaf
                    elif file.name.startswith('aria2-'):
                        target = '_app/notices/aria2/'+leaf
                    else:
                        continue
                    put(target,archive.read(info),file.name,name)
        plan = dict(archive=TARGET.name, files=repair_files)
        put('_app/notices/portable-files.json', json.dumps(plan, sort_keys=True, separators=(',', ':')).encode())
    fingerprint = hashes.hexdigest()
    print('Files:',len(seen),'Payload SHA256:',fingerprint,flush=True)
    if META.get('payload_sha256') != fingerprint:
        raise ValueError('Unreviewed package contents')
    partial.replace(TARGET)
    value = digest(TARGET)
    TARGET.with_suffix('.zip.sha256').write_bytes(f'{value}  {TARGET.name}\n'.encode('ascii'))
    print('ZIP:',TARGET.name,TARGET.stat().st_size,value,flush=True)


if __name__=='__main__':
    package()
