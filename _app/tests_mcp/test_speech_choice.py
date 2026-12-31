"""No model downloads, network, desktop session, or hardware probing during tests."""
from pathlib import Path
from types import SimpleNamespace
import hashlib
import io
import os
import queue
import sys
import subprocess
import threading
import time
import wave
import pytest

APP=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(APP))
import speech_choice as choice
import transcript_gui as gui
from vsc_mcp import native_speech as native,speech,speech_chunks as chunks
from vsc_mcp.common import config,save_config

@pytest.fixture(autouse=True)
def isolate(monkeypatch,tmp_path):
    monkeypatch.setenv('VSC_MCP_STATE',str(tmp_path/'private'))
    monkeypatch.setattr(speech,'APP_DIR',tmp_path)
    monkeypatch.setattr(gui,'APP_DIR',tmp_path)

@pytest.mark.parametrize('cpu,gpu,ram,model,device',[
    ('Example mobile CPU','Intel Iris Xe',16,'small-q8','vulkan'),
    ('Intel Core Ultra 7 258V','Intel Arc 140V',32,'turbo-q5','vulkan'),
    ('Intel Core Ultra 7 256V','Intel Arc 140V',15.7,'turbo-q5','vulkan'),
    ('Intel(R) Core(TM) Ultra 7 355','Intel(R) Graphics',32,'turbo-q5','vulkan'),
    ('Intel Core Ultra 7 258V','',32,'small-q8','cpu'),
    ('i9','NVIDIA GeForce RTX 4070',32,'turbo-q5','vulkan'),
    ('unknown','unknown',0,'small-q8','cpu'),
    ('laptop','Intel Arc',8,'small-q8','cpu'),
])
def test_recommendations(cpu,gpu,ram,model,device):
    assert choice.recommend(dict(cpu=cpu,gpu=gpu,ram=ram))[:2]==(model,device)

def test_launcher_defers_before_first_choice(monkeypatch,tmp_path):
    import setup_ai
    from vsc_mcp import deploy,autofill
    monkeypatch.setattr(setup_ai,'APP_DIR',tmp_path)
    monkeypatch.setattr(setup_ai.client,'export_configuration',lambda *a:None)
    monkeypatch.setattr(deploy,'install_bridge_dependency',lambda *a:None)
    monkeypatch.setattr(autofill,'register_native_host',lambda:None)
    monkeypatch.setattr(choice,'detect_windows',lambda:pytest.fail('No permission'))
    monkeypatch.setattr(speech,'install',lambda *a:pytest.fail('No choice'))
    assert setup_ai.run(lambda m:None)
    assert (config()['speech_model'],config()['speech_choice'])==('small-q8','')

class Var:
    def __init__(self,*a,value=None,**k):self.val=value
    def get(self):return self.val
    def set(self,v):self.val=v

@pytest.mark.parametrize('mode',('decline','later','detect','failure','override','existing','manual'))
def test_chooser_buttons(mode,monkeypatch):
    import tkinter as tk
    from tkinter import ttk
    actions, pending, scans = {},[],[]
    class Control:
        def __init__(self,parent,*a,**k):
            self.opts=k
            if k.get('command'):actions[k.get('text','')]=self
        def configure(self,**k):self.opts.update(k)
        def __getattr__(self,k):return lambda *a,**kw: 600
        def after(self,delay,fn):pending.append(fn)
        def click(self):
            if 'value' in self.opts:self.opts['variable'].set(self.opts['value'])
            self.opts['command']()
    for item in ['Frame','Label','LabelFrame','Button','Radiobutton','Checkbutton','Separator']:
        monkeypatch.setattr(ttk,item,Control)
    monkeypatch.setattr(tk,'Toplevel',Control)
    monkeypatch.setattr(tk,'StringVar',Var)
    monkeypatch.setattr(tk,'BooleanVar',Var)
    def scan():
        scans.append(1)
        if mode=='failure':raise RuntimeError
        return dict(model='Example laptop',cpu='Core Ultra 7 258V',gpu='Intel Arc 140V',ram=32)
    monkeypatch.setattr(choice,'detect_windows',scan)
    def wait(win):
        if mode=='later':
            actions['Later'].click()
            return
        if mode in ('detect','override','failure'):
            actions['Detect and recommend'].click()
            while pending:
                time.sleep(.002)
                pending.pop(0)()
        if mode in ('manual','override'):
            prefix='Low memory' if mode=='override' else 'High accuracy'
            next(v for k,v in actions.items() if k.startswith(prefix)).click()
        actions['Use this choice'].click()
    if mode=='existing':save_config({'speech_model':'medium'})
    result=choice.choose(SimpleNamespace(wait_window=wait),config(),lambda name:name=='medium')
    assert len(scans)==int(mode in ('detect','override','failure'))
    if mode=='later':
        assert result is None
        return
    assert result['speech_model']=={'manual':'turbo-q5','detect':'turbo-q5','existing':'medium'}.get(mode,'small-q8')
    if mode=='detect':assert result['speech_choice']=='automatic'
    if mode=='override':assert result['speech_choice']=='manual'
    if mode=='decline':assert result['speech_device']=='cpu'

@pytest.mark.parametrize('success',[True,False])
def test_override_saved_only_when_installed(success,monkeypatch):
    save_config({'speech_model':'turbo-q5','speech_choice':'automatic','speech_device':'vulkan'})
    page=gui.TranscriptPage.__new__(gui.TranscriptPage)
    page.busy=False;page.stop_event=threading.Event();page.requested=None
    page.events=queue.Queue();page.status=Var();page.setup_status=Var()
    def setup(emit,model,stop,device):
        assert model=='small-q8' and device=='cpu'
        if not success:raise RuntimeError('offline')
        return device
    monkeypatch.setattr(speech,'install',setup)
    page.prepare_speech(dict(speech_model='small-q8',speech_choice='manual',speech_device='cpu'))
    assert page.events.get(timeout=3)[0]==('setup_done' if success else 'setup_error')
    assert config()['speech_model']==('small-q8' if success else 'turbo-q5')
    assert config()['speech_choice']==('manual' if success else 'automatic')
    monkeypatch.delenv('VSC_TESTING',raising=False)
    monkeypatch.setattr(speech,'ready',lambda:True)
    monkeypatch.setattr(choice,'choose',lambda *a:pytest.fail('prompt repeated'))
    page.busy=False;page.closed=False;page.auto_prepare()

@pytest.mark.parametrize('duration,expected',[(3,[0]),(5,[0]),(6,[0,4]),(9,[0,4]),(10,[0,4,8])])
def test_exact_and_partial_windows(tmp_path,duration,expected):
    source=tmp_path/'sound.wav'
    with wave.open(str(source),'wb') as f:
        f.setparams((1,2,16000,0,'NONE','not compressed'))
        f.writeframes(b''.join(i.to_bytes(2,'little')*16000 for i in range(duration)))
    starts=[]
    for p,t,d in chunks.windows(source,tmp_path,'ffmpeg',seconds=5,overlap=1):
        with wave.open(str(p),'rb') as f:
            starts.append(t)
            assert f.getnframes()==int(min(duration-t,5)*16000)
            assert int.from_bytes(f.readframes(1),'little')==t
    assert starts==expected and t+d==duration and not p.exists()

def row(a,b,s):return dict(start=a,end=b,text=s)

def test_join_sentence_once_and_keep_later_repeats():
    result=[row(583,588,'Hello'),row(593,596,'The next chapter.')]
    chunks.merge(result,[row(5,8,'The next chapter.'),row(9,12,'Hello'),row(14,18,'Hello')],588,22)
    assert [r['text'] for r in result]==['Hello','The next chapter.','Hello','Hello']
    assert result[-1]['start']==602

def test_overlap_silence_does_not_discard_dialogue():
    out=[row(597,599,'Quiet voice')]
    chunks.merge(out,[],588,25)
    assert out==[row(597,599,'Quiet voice')]

def test_duplicate_words():
    out=[row(587,595,'we are running now')]
    chunks.merge(out,[row(5,12,'running now past it')],588,22)
    assert ' '.join(i['text'] for i in out)=='we are running now past it'
    assert out[1]['start']==595

def test_graphics_error_retries_same_audio(monkeypatch,tmp_path):
    monkeypatch.setattr(chunks,'windows',lambda *a:[('one',0,600),('two',588,52)])
    calls=[]
    def recognize(spec,file,lang,gpu,threads):
        calls.append((file,gpu))
        if gpu:raise OSError('missing driver')
        return [row(3,5,file)],'en',None
    monkeypatch.setattr(chunks,'recognize_cpp',recognize)
    result=chunks.run(dict(model='turbo-q5',path='test',cpu_cli='cpu',gpu_cli='gpu',ffmpeg='ffmpeg'),tmp_path,lambda **x:None,7)
    assert calls==[('one',True),('one',False),('two',False)]
    assert result['device']=='cpu' and result['segments'][-1]['start']==591

def test_checksum_before_activation(tmp_path,monkeypatch):
    class Reply(io.BytesIO):
        status=200
        def geturl(self):return 'https://example.com'
    monkeypatch.setattr(native,'urlopen',lambda *a,**k:Reply(b'bad'))
    dest=tmp_path/'model.bin'
    with pytest.raises(RuntimeError,match='verification'):
        native._download(dest,'https://example.com',3,hashlib.sha256(b'xyz').hexdigest(),lambda x:None,None,False)
    assert not dest.exists()


@pytest.mark.parametrize('previous', ['tiny','base','small'])
def test_retired_models_are_not_selected_for_upgrade(previous,monkeypatch):
    save_config({'speech_model':previous})
    # A new speech selection will be requested before installing anything.
    assert not config()['speech_choice']
    page=gui.TranscriptPage.__new__(gui.TranscriptPage)
    page.closed=page.busy=False
    called=[]
    page.choose_model=lambda:called.append(True)
    monkeypatch.delenv('VSC_TESTING',raising=False)
    page.auto_prepare()
    assert called==[True]

@pytest.mark.parametrize('code,help_text',[(1,b''),(0,b'--other'),(0,b'--vad')])
def test_engine_check_only_loads_help(tmp_path,monkeypatch,code,help_text):
    def launch(args,**kwargs):
        assert args==[str(tmp_path/'whisper-cli.exe'),'--help']
        return SimpleNamespace(returncode=code,stdout=help_text)
    monkeypatch.setattr(native.subprocess,'run',launch)
    if code or b'--vad' not in help_text:
        with pytest.raises(RuntimeError):
            native._check_engine(tmp_path)
    else:
        native._check_engine(tmp_path)

def test_unsupported_graphics_runtime_never_activates(tmp_path,monkeypatch):
    marker=tmp_path/'.complete'
    marker.write_text('digest')
    monkeypatch.setattr(native.subprocess,'run',lambda *a,**k:SimpleNamespace(returncode=1,stdout=b''))
    with pytest.raises(RuntimeError):
        native._check_engine(tmp_path)
    assert not marker.exists()
