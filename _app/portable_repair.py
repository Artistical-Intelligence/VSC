"""Repair a portable Windows installation without touching user files or contacting
any server on a complete installation. Only the missing dependency is fetched.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import tarfile
import tempfile
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
import zipfile


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def fetch(item, target):
    url = urlsplit(item['url'])
    if url.scheme != 'https' or url.hostname not in {
            'github.com', 'huggingface.co', 'files.pythonhosted.org', 'raw.githubusercontent.com'}:
        raise ValueError('Unknown download source')
    print('Restoring missing files from', item['name'], flush=True)
    with urlopen(Request(item['url'], headers={'User-Agent':'VSC-portable-repair'}), timeout=75) as response:
        if not response.geturl().startswith('https://'):
            raise ValueError('Expected HTTPS')
        with target.open('wb') as dst:
            shutil.copyfileobj(response, dst, 1024*1024)


def destination(base, name):
    parts = PurePosixPath(name).parts
    if (not parts or parts[0] != '_app' or '..' in parts or ':' in name or '\\' in name
            or parts[1:2] in [('notices',), ('mcp-state',), ('transcript-state',)]):
        raise ValueError('Invalid repair path')
    return base / name


def restore(base, path, record, stream):
    """Stage a verified copy before replacing a truncated or missing file."""
    dest = destination(base, path)
    if not dest.resolve().is_relative_to((base / '_app').resolve()):
        raise ValueError('Repair path outside the app')
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=dest.parent, delete=False) as temp:
        stage = Path(temp.name)
    try:
        with stage.open('wb') as out:
            shutil.copyfileobj(stream, out, 1024*1024)
        if digest(stage) != record[3]:
            raise ValueError('Incorrect file contents')
        if not dest.is_file() or dest.stat().st_size != record[2]:
            stage.replace(dest)
    finally:
        stage.unlink(missing_ok=True)


def restore_package(base, item, missing, download):
    with tempfile.TemporaryDirectory(dir=base / '_app') as work:
        tmp = Path(work) / 'package'
        download(item, tmp)
        if digest(tmp) != item['sha256']:
            raise ValueError('Incorrect package checksum')
        name = item['name']
        if name.endswith('.tar.gz'):
            with tarfile.open(tmp, 'r:gz') as archive:
                for path, record in missing:
                    with archive.extractfile(record[1]) as stream:
                        restore(base, path, record, stream)
        elif name.endswith(('.whl', '.zip')):
            with zipfile.ZipFile(tmp) as archive:
                for path, record in missing:
                    with archive.open(record[1]) as stream:
                        restore(base, path, record, stream)
        elif name.endswith('.bin'):
            for path, record in missing:
                with tmp.open('rb') as stream:
                    restore(base, path, record, stream)
        else:
            raise ValueError('Unknown file type')


def repair(base, download=fetch):
    base = Path(base).resolve()
    app = base / '_app'
    notices = app / 'notices'
    plan = json.loads((notices / 'portable-files.json').read_bytes())
    files = plan['files']
    missing = {}
    # A quick size check avoids hashing hundreds of MB on every launch.
    for path, record in files.items():
        dest = destination(base, path)
        try:
            if dest.stat().st_size == record[2]:
                continue
        except FileNotFoundError:
            pass
        missing[path] = record
    if not missing:
        return
    # Windows Extract All normally leaves the original archive two levels up.
    for parent in (base.parent, base.parent.parent, base):
        local = parent / plan['archive']
        if not local.is_file():
            continue
        try:
            with zipfile.ZipFile(local) as archive:
                for path, record in list(missing.items()):
                    try:
                        with archive.open('VSC/' + path) as stream:
                            restore(base, path, record, stream)
                        del missing[path]
                    except (KeyError, ValueError, zipfile.BadZipFile):
                        continue
        except (OSError, zipfile.BadZipFile):
            continue
        if not missing:
            return
    packages = {x['name']: x for x in json.loads((notices / 'dependencies.json').read_bytes())}
    groups = {}
    for path, record in missing.items():
        if record[0] == 'marker':
            import io
            restore(base, path, record, io.BytesIO(record[1].encode('ascii')))
        elif record[0] == 'app':
            raise RuntimeError('Missing program file. Extract the complete ZIP again.')
        else:
            groups.setdefault(record[0], []).append((path, record))
    for name, records in groups.items():
        restore_package(base, packages[name], records, download)


if __name__ == '__main__':
    try:
        repair(Path(__file__).resolve().parents[1])
    except Exception as exc:
        print('Repair did not finish.', str(exc)[:200], flush=True)
        print('Put the original ZIP beside the extracted folder or extract a fresh copy.')
        raise SystemExit(1)
