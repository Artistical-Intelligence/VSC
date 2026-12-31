import hashlib
import json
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
