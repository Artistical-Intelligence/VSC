from pathlib import Path
import json
import os
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest
APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP))
import transcript_support as ts
from vsc_mcp import speech
from vsc_mcp.common import config, save_config, atomic_json
from speech_models import MODELS, validate_model, description


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv('VSC_MCP_STATE', str(tmp_path/'state'))
    monkeypatch.setattr(ts, 'APP_DIR', tmp_path/'app')
    monkeypatch.setattr(speech, 'APP_DIR', tmp_path/'app')
    (tmp_path/'app').mkdir()


@pytest.fixture
def audio(tmp_path):
    path = tmp_path/'Voice.wav'
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'sine=frequency=440:duration=1',
                    '-y', str(path)], check=True)
    return path


def fake_transcribe(path, language, emit, stop, **kwargs):
    return {'model':kwargs['model'], 'language':'en', 'segments':[{'start':0.125,'end':0.75,'text':'Example speech.'}]}


@pytest.mark.parametrize('name', list(MODELS))
def test_models_supported(name):
    assert validate_model(name) == name
    assert MODELS[name]['size'] in description(name)
    save_config({'speech_model':name})
    assert config()['speech_model'] == name


def test_unknown_model_not_allowed():
    with pytest.raises(ValueError): validate_model('../secret')


def test_source_file_and_url(audio):
    assert ts.parse_source(audio)[1] == audio
    assert ts.parse_source('https://www.youtube.com/watch?v=VSC_TEST_01')[1] is None
    with pytest.raises(ValueError): ts.parse_source('https://user:secret@example.com/movie')


def test_sidecar_captions_only_never_calls_asr_or_network(audio, monkeypatch):
    audio.with_suffix('.srt').write_text('1\n00:00:00,125 --> 00:00:00,750\nCaption evidence.\n')
    monkeypatch.setattr(speech, 'transcribe', lambda *a, **k: pytest.fail('ASR should not run'))
    monkeypatch.setattr(ts.ai_pack, 'run_cmd', lambda *a, **k: pytest.fail('No media/network call needed'))
    data = ts.create_transcript(audio, mode='Captions only')
    assert data['segments'][0]['text'] == 'Caption evidence.'
    assert data['provenance']['kind'] == 'sidecar'


def test_force_whisper_ignores_sidecar(audio, monkeypatch):
    audio.with_suffix('.srt').write_text('1\n00:00:00,125 --> 00:00:00,750\nOld subtitle.\n')
    monkeypatch.setattr(speech, 'transcribe', fake_transcribe)
    data = ts.create_transcript(audio, mode='Whisper from audio', language='en')
    assert data['segments'][0]['text'] == 'Example speech.'
    assert data['provenance']['kind'] == 'local_whisper'


def test_captionless_local_whisper_and_cache(audio, monkeypatch):
    calls=[]
    def run(*args,**kwargs): calls.append(args); return fake_transcribe(*args,**kwargs)
    monkeypatch.setattr(speech,'transcribe',run)
    first=ts.create_transcript(audio)
    second=ts.create_transcript(audio)
    assert len(calls)==1 and second['cached']
    third=ts.create_transcript(audio,refresh=True)
    assert len(calls)==2 and not third['cached']
    assert not (Path(os.environ['VSC_MCP_STATE'])/'catalog.sqlite3').exists()


def test_cache_changes_with_language_model_prompt(audio):
    a=ts._cache_key(str(audio),audio,ts.MODES[0],'small','original','')
    for model,lang,prompt in [('base','original',''),('small','en',''),('small','original','NumPy')]:
        assert a!=ts._cache_key(str(audio),audio,ts.MODES[0],model,lang,prompt)


def test_caption_only_without_captions_never_runs_asr(audio,monkeypatch):
    monkeypatch.setattr(speech,'transcribe',lambda *a,**k:pytest.fail('ASR should not run'))
    with pytest.raises(ValueError,match='No matching captions'):
        ts.create_transcript(audio,mode='Captions only')


def test_exports_all_formats_and_milliseconds(tmp_path):
    data={'source':'local-test','title':'A / test','segments':[{'start':59.9996,'end':61.25,'text':'Hello 世界'}]}
    result=ts.export_transcript(data,tmp_path)
    folder=Path(result['folder'])
    assert len(result['files'])==4
    assert '[00:01:00.000] Hello' in (folder/'transcript.txt').read_text()
    assert '00:01:00,000 --> 00:01:01,250' in (folder/'transcript.srt').read_text()
    assert (folder/'transcript.vtt').read_text().startswith('WEBVTT\n')
    assert json.loads((folder/'transcript.json').read_text())['segments'][0]['text']=='Hello 世界'
    with pytest.raises(ValueError):ts.export_transcript(data,tmp_path,())


@pytest.mark.parametrize('value',[float('nan'),float('inf'),-1])
def test_bad_timestamps_rejected(value):
    with pytest.raises(ValueError):ts.timestamp(value)


def test_url_audio_download_is_audio_only(tmp_path,monkeypatch):
    commands=[]
    def run(cmd,*a,**k):
        commands.append(cmd)
        if '--dump-single-json' in cmd:
            return SimpleNamespace(returncode=0,stdout=json.dumps({'title':'Remote sample','id':'x'}),stderr='')
        assert '-f' in cmd and cmd[cmd.index('-f')+1]=='bestaudio'
        output=Path(cmd[cmd.index('-o')+1].replace('%(ext)s','m4a'))
        output.write_bytes(b'fake audio')
        return SimpleNamespace(returncode=0,stdout='',stderr='')
    monkeypatch.setattr(ts.ai_pack,'run_cmd',run)
    monkeypatch.setattr(speech,'transcribe',fake_transcribe)
    result=ts.create_transcript('https://www.youtube.com/watch?v=VSC_TEST_01')
    assert result['provenance']['kind']=='local_whisper'
    assert len(commands)==2
    assert not list((ts.APP_DIR/'transcript-state'/'work').glob('job-*'))


def test_caption_network_error_not_treated_as_absent(monkeypatch):
    monkeypatch.setattr(ts.ai_pack,'run_cmd',lambda *a,**k:SimpleNamespace(returncode=1,stdout='',stderr='network error'))
    monkeypatch.setattr(speech,'transcribe',lambda *a,**k:pytest.fail('unexpected inference'))
    with pytest.raises(RuntimeError,match='No audio fallback'):
        ts.create_transcript('https://www.youtube.com/watch?v=VSC_TEST_01')


def test_advertised_subtitle_error_does_not_run_asr(monkeypatch):
    info={'title':'x','subtitles':{'en':[{'url':'caption'}]},'language':'en'}
    monkeypatch.setattr(ts.ai_pack,'run_cmd',lambda *a,**k:SimpleNamespace(returncode=0,stdout=json.dumps(info),stderr=''))
    monkeypatch.setattr(ts.ai_pack,'download_caption',lambda *a,**k:None)
    monkeypatch.setattr(speech,'transcribe',lambda *a,**k:pytest.fail('unexpected inference'))
    with pytest.raises(RuntimeError,match='not started'):
        ts.create_transcript('https://www.youtube.com/watch?v=VSC_TEST_01')


def test_silent_audio_is_not_fabricated(audio,monkeypatch):
    monkeypatch.setattr(speech,'transcribe',lambda *a,**k:{'segments':[],'model':'small','language':'en'})
    assert ts.create_transcript(audio)['status']=='no_speech'


def mark_model(name):
    py=speech.python_path();py.parent.mkdir(parents=True,exist_ok=True);py.write_text('test interpreter marker')
    model=speech.APP_DIR/'speech-models'/name;model.mkdir(parents=True,exist_ok=True)
    for file in ('model.bin','config.json','tokenizer.json'):(model/file).write_text('test')
    marker=speech.runtime_root()/'ready.json'
    previous=json.loads(marker.read_text()) if marker.exists() else {'installed_models':{}}
    previous['installed_models'][name]={'path':str(model.relative_to(speech.APP_DIR))}
    atomic_json(marker,previous)
    return model


def test_ready_checks_files_and_supports_multiple_models():
    first=mark_model('small');mark_model('base')
    assert speech.ready('small') and speech.ready('base')
    assert not speech.ready('medium')
    (first/'model.bin').unlink()
    assert not speech.ready('small') and speech.ready('base')


def test_setup_reuses_installed_model_without_network(monkeypatch):
    mark_model('small')
    monkeypatch.setattr(speech,'run_process',lambda *a,**k:pytest.fail('No download needed'))
    speech.install(model='small')


def test_install_does_not_mark_failure_ready(monkeypatch):
    monkeypatch.setattr(speech,'_create_runtime',lambda *a:None)
    monkeypatch.setattr(speech,'run_process',lambda *a,**k:(_ for _ in ()).throw(RuntimeError('offline')))
    with pytest.raises(RuntimeError,match='offline'):speech.install(model='small')
    assert not speech.ready('small')


def test_cancelled_process_does_not_start(monkeypatch):
    stop=threading.Event();stop.set()
    monkeypatch.setattr(subprocess,'Popen',lambda *a,**k:pytest.fail('must not launch'))
    with pytest.raises(InterruptedError):speech.run_process([sys.executable,'-c','pass'],stop_event=stop)


def test_running_process_cancels_promptly():
    stop=threading.Event();threading.Timer(.3,stop.set).start()
    start=time.monotonic()
    with pytest.raises(InterruptedError):speech.run_process([sys.executable,'-c','import time;time.sleep(30)'],stop_event=stop)
    assert time.monotonic()-start < 5


def test_process_json_progress():
    messages=[]
    speech.run_process([sys.executable,'-c','print(\'{"message":"Working","progress":50}\')'],messages.append)
    assert messages==['Working']


def test_process_error_is_not_success():
    with pytest.raises(RuntimeError,match='bad test'):
        speech.run_process([sys.executable,'-c','import sys;print("bad test");sys.exit(2)'])


def test_inference_is_offline_and_uses_selected_model(audio,monkeypatch):
    save_config({'speech_model':'small'})  # Explicitly select the existing Faster-Whisper cache.
    mark_model('small')
    def run(command,emit,stop,**kwargs):
        assert kwargs['env']['HF_HUB_OFFLINE']=='1'
        spec=Path(command[-1]);data=json.loads(spec.read_text())
        assert data['model']=='small' and data['language']=='ja'
        atomic_json(spec.with_name('transcript.json'),{'segments':[],'language':'ja'})
    monkeypatch.setattr(speech,'run_process',run)
    assert speech.transcribe(audio,'ja')['language']=='ja'


def test_automatic_setup_after_selection_preserves_later_choices(tmp_path,monkeypatch):
    import setup_ai
    monkeypatch.setattr(setup_ai,'APP_DIR',tmp_path/'app')
    monkeypatch.setattr(setup_ai.client,'export_configuration',lambda *a:None)
    from vsc_mcp import deploy
    monkeypatch.setattr(deploy,'install_bridge_dependency',lambda *a:None)
    called=[];monkeypatch.setattr(speech,'install',lambda emit:called.append(True))
    save_config({'transcription_enabled':False,'watch_pack_speech':False,'speech_choice':'manual'})
    assert setup_ai.run(lambda x:None)
    assert called and config()['transcription_enabled'] and config()['watch_pack_speech']
    save_config({'transcription_enabled':False})
    setup_ai.run(lambda x:None)
    assert config()['transcription_enabled'] is False


def test_docs_removed_and_launcher_automatic():
    guide=(APP/'MCP_GUIDE.html').read_text()
    for text in ('No vidIQ credits','This does not create free ChatGPT usage','Verification scope',
                 'Developer checks (optional)','Not live-verified here','Documentation checked against'):
        assert text not in guide
    launcher=(APP.parent/'Run Video Screenshot Compiler.bat').read_text()
    assert 'setup_ai.py' in launcher


def test_watch_pack_stop_does_not_cancel_transcript_scope(monkeypatch):
    import ai_pack
    class Proc: pass
    a,b=Proc(),Proc()
    with ai_pack.process_scope('transcripts'):ai_pack._register(a)
    ai_pack._register(b)
    killed=[];monkeypatch.setattr(ai_pack,'kill_tree',killed.append)
    try:
        ai_pack.stop_all()
        assert killed==[b]
    finally:
        ai_pack._unregister(a);ai_pack._unregister(b)


def test_local_client_config_preserves_settings_and_backs_up(tmp_path):
    from vsc_mcp.local_connections import install_detected,NAME,BEGIN
    home=tmp_path/'home';codex=home/'.codex'/'config.toml';codex.parent.mkdir(parents=True)
    original='model = "example-model"\n[mcp_servers.existing]\ncommand = "keep-me"\n'
    codex.write_text(original)
    results=install_detected(home=home)
    assert results and 'configured' in results[0]
    text=codex.read_text()
    assert original.strip() in text and NAME in text
    assert list(codex.parent.glob('config.toml.vsc-backup-*'))[0].read_text()==original
    install_detected(home=home)
    assert codex.read_text().count(BEGIN)==1


def test_local_client_conflict_not_overwritten(tmp_path):
    from vsc_mcp.local_connections import install_detected,NAME
    home=tmp_path/'home';p=home/'.codex'/'config.toml';p.parent.mkdir(parents=True)
    original=f'[mcp_servers.{NAME}]\ncommand = "other-program"\n';p.write_text(original)
    result=install_detected(home=home)
    assert 'no change' in result[0].lower() and p.read_text()==original


def test_cloudflare_auto_account_and_subdomain():
    from vsc_mcp.deploy import deploy
    calls=[];created=[False]
    class API:
        def __init__(self,token):pass
        def call(self,method,path,payload=None,**kw):
            calls.append((method,path,payload))
            if path.startswith('/accounts?'):return [{'id':'c'*32,'name':'Mine'}]
            if path.endswith('/subscriptions'):return []
            if path.endswith('/workers/subdomain'):
                if method=='PUT':created[0]=payload['subdomain'];return {'subdomain':created[0]}
                return {'subdomain':created[0]} if created[0] else None
            if path.endswith('/settings'):return None
            if method in ('POST','PUT'):return {}
            raise AssertionError(path)
    result=deploy('token','',True,api_factory=API,install=False)
    assert created[0].startswith('vsc-') and result['account_id']=='c'*32
    assert config()['cloudflare_account_id']=='c'*32
    assert sum(method=='PUT' and path.endswith('/workers/subdomain') for method,path,_ in calls)==1


def test_cloudflare_account_choice_is_explicit():
    from vsc_mcp.deploy import deploy,AccountChoiceRequired
    class API:
        def __init__(self,token):pass
        def call(self,*args,**kw):return [{'id':'a'*32,'name':'A'},{'id':'b'*32,'name':'B'}]
    with pytest.raises(AccountChoiceRequired) as error:deploy('token','',True,api_factory=API,install=False)
    assert len(error.value.accounts)==2 and not config()['cloudflare_account_id']
