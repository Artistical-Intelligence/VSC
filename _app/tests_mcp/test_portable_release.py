import hashlib
import importlib.util
import json
from pathlib import Path
import struct
import zipfile

import pytest
import portable_repair as portable
import screen_text


def test_old_indexes_stay_searchable(tmp_path):
    current = tmp_path/'Search in Video'
    assert screen_text.find_root(tmp_path) == current
    old = tmp_path/'Find on Screen'/'Index'/'Lecture [test]'
    old.mkdir(parents=True)
    assert screen_text.find_index_dir(tmp_path, 'test', fresh=True) == old
    current.mkdir()
    assert screen_text.find_root(tmp_path) == current


def test_only_missing_dependencies_are_restored(tmp_path):
    base = tmp_path/'VSC'
    notices = base/'_app/notices'
    notices.mkdir(parents=True)
    tools = base/'_app/tools'
    tools.mkdir()
    private = base/'_app/settings.json'
    private.write_text('private')
    asset = tmp_path/'tools.zip'
    with zipfile.ZipFile(asset, 'w') as archive:
        archive.writestr('bin/tool.exe', b'tool')
        archive.writestr('unrelated.txt', b'unused')
    one, two = '_app/tools/tool.exe', '_app/whisper-native/small.bin'
    weight = b'speech'
    sha = lambda data: hashlib.sha256(data).hexdigest()
    plan = {'archive':'VSC-test.zip', 'files':{
        one:['tools.zip','bin/tool.exe',4,sha(b'tool')],
        two:['small.bin','',len(weight),sha(weight)]}}
    (notices/'portable-files.json').write_text(json.dumps(plan))
    (notices/'dependencies.json').write_text(json.dumps([
        {'name':'tools.zip','sha256':portable.digest(asset)},
        {'name':'small.bin','sha256':sha(weight)}]))
    seen = []
    def fetch(item, stage):
        seen.append(item['name'])
        stage.write_bytes(asset.read_bytes() if item['name']=='tools.zip' else weight)

    with zipfile.ZipFile(tmp_path/'VSC-test.zip','w') as z:
        z.writestr('VSC/'+two, weight)
    portable.repair(base, fetch)
    assert seen == ['tools.zip']
    assert (base/one).read_bytes() == b'tool' and (base/two).read_bytes() == weight
    assert not list(base.rglob('unrelated.txt'))
    (tmp_path/'VSC-test.zip').unlink()
    portable.repair(base, fetch)
    assert seen == ['tools.zip']
    (base/two).unlink()
    portable.repair(base, fetch)
    assert seen == ['tools.zip','small.bin']
    (base/one).write_bytes(b'x')
    with pytest.raises(ValueError, match='checksum'):
        portable.repair(base, lambda item, stage: stage.write_bytes(b'wrong'))
    assert (base/one).read_bytes() == b'x'
    assert private.read_text() == 'private'
    assert not list(base.rglob('*.part'))


@pytest.mark.parametrize('name', ['../outside', '_app/../outside', 'C:/temp', '_app/mcp-state/config.json'])
def test_repair_rejects_unexpected_targets(tmp_path, name):
    with pytest.raises(ValueError):
        portable.destination(tmp_path, name)


def load_builder():
    script = Path(__file__).resolve().parents[2] / 'packaging/build.py'
    spec = importlib.util.spec_from_file_location('vsc_package_builder', script)
    builder = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(builder)
    return builder


def test_launcher_build_pins_runtime_and_packages_existing_icons(tmp_path, monkeypatch):
    builder = load_builder()
    inputs = json.loads((builder.PACK / 'inputs.json').read_bytes())
    python, = [item for item in inputs if item['name'].startswith('cpython-')]
    assert not any(name.lower().endswith('.bat') for name in builder.META['source'])
    monkeypatch.setenv('SystemRoot', str(tmp_path / 'Windows'))
    monkeypatch.setattr(builder, 'DIST', tmp_path)
    monkeypatch.setattr(builder, 'LAUNCHER', tmp_path / 'VSC.exe')

    def compile_launcher(args, *, cwd, check):
        assert check and args[0].name == 'csc.exe'
        assert '/target:winexe' in args and '/platform:x64' in args
        assert args[-1] == builder.PACK / 'launcher.cs'
        assert (cwd / 'python-pin.txt').read_text().splitlines() == [python['url'], python['sha256']]
        icon = (cwd / 'VSC.ico').read_bytes()
        assert struct.unpack_from('<HHH', icon) == (0, 1, 3)
        for index, size in enumerate([16, 48, 128]):
            width, height, _, _, _, _, length, offset = struct.unpack_from('<BBBBHHII', icon, 6 + 16 * index)
            assert width == height == size
            original = builder.ROOT / f'_app/browser-helper/extension/icons/{size}.png'
            assert icon[offset:offset + length] == original.read_bytes()
        (cwd / 'VSC.exe').write_bytes(b'compiled')

    monkeypatch.setattr(builder.subprocess, 'run', compile_launcher)
    builder.build_launcher(inputs)
    assert builder.LAUNCHER.read_bytes() == b'compiled'
    assert list(tmp_path.iterdir()) == [builder.LAUNCHER]


def test_launcher_build_rejects_unreviewed_source_or_bad_runtime():
    builder = load_builder()
    with pytest.raises(ValueError, match='recovery pin'):
        builder.build_launcher([dict(name='cpython-test.tar.gz', url='http://invalid/', sha256='bad')])
    builder.META['launcher_sha256'] = '0' * 64
    with pytest.raises(ValueError, match='Unreviewed Windows launcher'):
        builder.build_launcher([])
