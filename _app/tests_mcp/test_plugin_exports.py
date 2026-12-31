"""Private browser-plugin exports; no provider account or internet required."""
from __future__ import annotations
import hashlib
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import zipfile

import pytest
APP=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(APP))
from vsc_mcp import plugin_exports as p, diagnostics
from vsc_mcp.common import save_config, config, state_root, atomic_json
from vsc_mcp.service import AppServer


@pytest.fixture
def setup(tmp_path,monkeypatch):
    monkeypatch.setenv('VSC_MCP_STATE',str(tmp_path/'state'))
    save_config({'autostart':False,'quick_enabled':False})
    monkeypatch.setattr(p,'output_folder',lambda:tmp_path/'exported')
    data={'state':'ready','endpoint':'https://vsc-fixture.trycloudflare.com/mcp'}
    q=SimpleNamespace(status=lambda:dict(data),gateway=SimpleNamespace(connection_id='instance'))
    s=SimpleNamespace(quick=q,bridge=None)
    monkeypatch.setattr(diagnostics,'snapshot',lambda *a,**kw:{'routes':{'quick':{'reachable':True},'stable':{'reachable':True}}})
    return s,data,tmp_path


def contents(result):
    with zipfile.ZipFile(result['path']) as z:
        assert z.testzip() is None
        return {n:z.read(n) for n in z.namelist()}


@pytest.mark.parametrize('provider',['ChatGPT','Claude'])
def test_provider_formats(setup,provider):
    s,data,tmp=setup
    result=p.export_plugin(s,provider,'quick'); files=contents(result)
    assert result['installed'] is False and result['authorization_required'] is True
    assert result['version']=='1.0.0'
    assert 'skills/video-evidence/SKILL.md' in files
    text=files['skills/video-evidence/SKILL.md'].decode()
    assert p.GUIDANCE.read_text().strip() in text
    assert 'search_video_library' in text
    assert not any(n.endswith(('.py','.exe','.bat')) for n in files)
    if provider=='ChatGPT':
        manifest=json.loads(files['plugin.json']);mcp=json.loads(files['mcp.json'])
        assert manifest['$schema']==p.PLUGIN_SCHEMA
        assert mcp['$schema']==p.MCP_SCHEMA
        meta=manifest['extensions']['com.openai']['interface']
        assert len(meta['shortDescription'])<=30 and meta['displayName']==p.DISPLAY
        assert meta['logo'].removeprefix('./') in files
        entry=mcp['mcpServers'][p.NAME]
        assert entry['type']=='streamable-http'
        assert entry['extensions']['com.openai']['auth']=={'type':'oauth','client':{'mode':'dcr'},'defaultScopes':['video.read','offline_access']}
        assert '.claude-plugin/plugin.json' not in files
    else:
        manifest=json.loads(files['.claude-plugin/plugin.json']);mcp=json.loads(files['.mcp.json'])
        entry=mcp['mcpServers'][p.NAME]
        assert entry['type']=='http'
        assert set(entry)=={'type','url'}
        assert 'plugin.json' not in files and 'mcp.json' not in files
    assert manifest['name']==p.NAME and manifest['version']=='1.0.0'
    assert entry['url']==data['endpoint']
    assert hashlib.sha256(Path(result['path']).read_bytes()).hexdigest()==result['sha256']


def test_existing_config_and_credentials_untouched(setup):
    s,_,tmp=setup
    sentinel=state_root()/'device_key.secret';sentinel.write_text('secret-sentinel-123')
    before=config();record=state_root()/'auto-reconnect.json';record.write_text('{"keep":"exact"}')
    for provider in ['ChatGPT','Claude']:
        out=contents(p.export_plugin(s,provider,'quick'))
        assert not any(b'secret-sentinel-123' in value for value in out.values())
        assert not any(b'local_token' in value or b'pairing_code' in value for value in out.values())
    assert before==config() and sentinel.read_text()=='secret-sentinel-123'
    assert record.read_text()=='{"keep":"exact"}'


@pytest.mark.parametrize('provider',['ChatGPT','Claude'])
def test_versions_stable_for_identical_and_increase_for_new_endpoint(setup,provider):
    s,data,_=setup
    a=p.export_plugin(s,provider,'quick');b=p.export_plugin(s,provider,'quick')
    assert a['version']==b['version'] and a['sha256']==b['sha256'] and b['reused_version']
    assert p.status(s)['providers'][provider]['state']=='current'
    data['endpoint']='https://vsc-new-fixture.trycloudflare.com/mcp'
    assert p.status(s)['providers'][provider]['state']=='outdated'
    c=p.export_plugin(s,provider,'quick')
    assert c['version']=='1.0.1' and c['path']!=a['path']
    assert Path(a['path']).is_file() and Path(c['path']).is_file()
    assert p.status(s)['providers'][provider]['state']=='current'


def test_content_change_increments_version(setup,tmp_path,monkeypatch):
    s,_,_=setup;p.export_plugin(s,'ChatGPT','quick')
    guide=tmp_path/'guide.md';guide.write_text(p.GUIDANCE.read_text()+'\nNew guidance\n')
    monkeypatch.setattr(p,'GUIDANCE',guide)
    assert p.export_plugin(s,'ChatGPT','quick')['version']=='1.0.1'


def test_independent_provider_revisions(setup):
    s,d,_=setup
    assert p.export_plugin(s,'Claude','quick')['version']=='1.0.0'
    d['endpoint']='https://vsc-new-fixture.trycloudflare.com/mcp'
    assert p.export_plugin(s,'Claude','quick')['version']=='1.0.1'
    assert p.export_plugin(s,'ChatGPT','quick')['version']=='1.0.0'


@pytest.mark.parametrize('state',['starting','off','error'])
def test_no_export_when_tunnel_not_ready(setup,state):
    s,d,_=setup;d['state']=state
    with pytest.raises(ValueError,match='Start Quick Tunnel'):p.export_plugin(s,'ChatGPT','quick')
    assert not p.output_folder().exists()


def test_public_verification_failure_does_not_write(setup,monkeypatch):
    s,_,_=setup
    monkeypatch.setattr(diagnostics,'snapshot',lambda *a,**k:{'routes':{'quick':{'reachable':False}}})
    with pytest.raises(ValueError,match='could not be verified'):p.export_plugin(s,'ChatGPT','quick')
    assert not p.output_folder().exists()


def test_endpoint_race_prevents_export(setup,monkeypatch):
    s,d,_=setup
    def changed(*a,**k):
        d['endpoint']='https://changed-fixture.trycloudflare.com/mcp'
        return {'routes':{'quick':{'reachable':True}}}
    monkeypatch.setattr(diagnostics,'snapshot',changed)
    with pytest.raises(ValueError,match='changed during'):p.export_plugin(s,'Claude','quick')
    assert not p.output_folder().exists()


@pytest.mark.parametrize('provider',['ChatGPT','Claude'])
def test_stable_export(setup,provider):
    s,_,_=setup
    save_config({'web_enabled':True,'worker_url':'https://vsc-fixture.example.workers.dev'})
    s.bridge=SimpleNamespace(status=lambda:{'state':'connected','origin':'https://vsc-fixture.example.workers.dev'})
    r=p.export_plugin(s,provider,'stable')
    assert r['endpoint']=='https://vsc-fixture.example.workers.dev/mcp'
    assert p.status(s)['providers'][provider]['state']=='current'


def test_status_when_connection_off_or_zip_missing(setup):
    s,d,_=setup;r=p.export_plugin(s,'Claude','quick');d['state']='off'
    assert p.status(s)['providers']['Claude']['state']=='not_ready'
    Path(r['path']).unlink()
    assert p.status(s)['providers']['Claude']['state']=='missing'


@pytest.mark.parametrize('payload',[
 {'action':'export_plugin','provider':'Claude','route':'quick','path':'/private'},
 {'action':'export_plugin','provider':'Claude','route':'quick','token':'secret'},
 {'action':'export_plugin','provider':'Claude','route':'quick','endpoint':'https://fake/mcp'},
 {'action':'plugin_exports','token':'secret'},
 {'action':'export_plugin'}, {'action':'other'},
])
def test_admin_accepts_no_untrusted_export_paths_or_credentials(setup,payload):
    with pytest.raises(ValueError):p.admin_action(setup[0],payload)


def test_admin_dispatch_and_no_new_remote_tool(setup):
    s,_,_=setup
    out=AppServer.admin(s,{'action':'export_plugin','provider':'ChatGPT','route':'quick'})
    assert out['installed'] is False
    result=AppServer.admin(s,{'action':'plugin_exports'})
    assert result['providers']['ChatGPT']['state']=='current'
    from vsc_mcp.schema import BY_NAME
    assert 'export_plugin' not in BY_NAME and 'plugin_exports' not in BY_NAME


@pytest.mark.parametrize('text',['invalid','[]','{"format":1,"providers":{"Claude":{"revision":-1}}}'])
def test_broken_registry_not_overwritten(setup,text):
    s,_,_=setup
    path=state_root()/'plugin-exports.json';path.write_text(text)
    with pytest.raises(ValueError):p.export_plugin(s,'Claude','quick')
    assert path.read_text()==text


def test_failed_archive_write_retains_previous_file(setup,monkeypatch):
    s,d,_=setup;old=p.export_plugin(s,'Claude','quick')
    d['endpoint']='https://another-fixture.trycloudflare.com/mcp'
    monkeypatch.setattr(p,'_bundle',lambda _:(_ for _ in ()).throw(ValueError('Failed ZIP')))
    with pytest.raises(ValueError):p.export_plugin(s,'Claude','quick')
    assert hashlib.sha256(Path(old['path']).read_bytes()).hexdigest()==old['sha256']


def test_no_credentials_even_with_state_folder_as_export_target(setup,monkeypatch):
    s,_,_=setup
    monkeypatch.setattr(p,'output_folder',lambda:state_root())
    for name in ['config.json','private-key.pem','state.db']:
        (state_root()/name).write_text('SHOULD-NOT-BE-INCLUDED')
    f=contents(p.export_plugin(s,'ChatGPT','quick'))
    assert all(b'SHOULD-NOT-BE-INCLUDED' not in value for value in f.values())


def test_export_dialog_retains_filename_after_return(monkeypatch):
    import tkinter as tk
    from tkinter import ttk
    from vsc_mcp.gui import ConnectionPage
    import gc
    try:root=tk.Tk()
    except tk.TclError:pytest.skip('A display is required')
    try:
        root.withdraw()
        page=ConnectionPage.__new__(ConnectionPage);page.app=root
        page.show_plugin_export({'provider':'Claude','version':'1.0.0','path':'/tmp/VSC-Claude.zip','folder':'/tmp','upload_url':'https://claude.ai/customize/plugins'})
        gc.collect();root.update()
        win=next(w for w in root.winfo_children() if isinstance(w,tk.Toplevel))
        assert win.zip_path.get()=='/tmp/VSC-Claude.zip'
        frame=win.winfo_children()[0]
        entry=next(w for w in frame.winfo_children() if isinstance(w,ttk.Entry))
        assert entry.get()=='/tmp/VSC-Claude.zip'
    finally:root.destroy()
