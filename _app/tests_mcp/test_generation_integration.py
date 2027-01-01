"""Generation routing: no external services or model downloads."""
from pathlib import Path
from types import SimpleNamespace
import sys
import pytest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from video_screenshot_compiler import App
from transcript_gui import TranscriptPage

class Var:
    def __init__(self,v=None): self.v=v
    def get(self): return self.v
    def set(self,v): self.v=v

def app(images=True,transcript=False,valid=True,selected=True,transcript_ok=True,packs=False):
    calls=[]
    def validate():
        calls.append('validate')
        if not valid: raise ValueError('Invalid screenshot schedule')
    a=SimpleNamespace(generate_images=Var(images),generate_transcripts=Var(transcript),screenshot_status=Var())
    a.generate_packs=Var(packs)
    a.capture_running=images
    a.capture_pending_ids=set()
    a.generation_pack_ids=set()
    a.validate_pack_options=lambda: {'frames':True}
    a.make_ai_packs=lambda **args:calls.append(('packs',args['selected'][0]['id'],args['options']))
    a.selected_ready_items=lambda: [{'id':'one','session':{'source':'local.mp4'}}] if selected else []
    a.editor_options=validate
    a.generate_screenshots=lambda:calls.append('screenshots')
    a.stop_capture_btn=SimpleNamespace(configure=lambda **kw:calls.append('stop-enabled'))
    a.transcript_page=SimpleNamespace(status=Var('Transcript validation failed'),tree=SimpleNamespace(selection=lambda:[]),busy=False)
    def start(items):calls.append('transcript');return transcript_ok
    a.transcript_page.start_for_items=start
    return a,calls

def test_screenshot_only_preserves_pipeline():
    a,c=app();App.generate_outputs(a);assert c==['validate','screenshots','stop-enabled']

def test_transcript_only_does_not_validate_screenshot_options():
    a,c=app(False,True,valid=False);App.generate_outputs(a)
    assert c==['transcript','stop-enabled'] and 'Screenshots are off' in a.screenshot_status.get()

def test_both_launch_without_waiting_for_transcript_completion():
    a,c=app(True,True);App.generate_outputs(a)
    assert c==['validate','transcript','screenshots','stop-enabled']

def test_invalid_screenshot_settings_prevent_partial_combined_launch():
    a,c=app(True,True,valid=False);App.generate_outputs(a)
    assert c==['validate'] and 'Invalid screenshot' in a.screenshot_status.get()

def test_transcript_preflight_failure_does_not_launch_screenshots():
    a,c=app(True,True,transcript_ok=False);App.generate_outputs(a)
    assert c==['validate','transcript'] and a.screenshot_status.get()=='Transcript validation failed'

def test_unchecked_outputs_do_not_start_jobs():
    a,c=app(False,False);App.generate_outputs(a)
    assert not c and 'Select Screenshots' in a.screenshot_status.get()

def test_no_sources_does_not_start_jobs():
    a,c=app(True,True,selected=False);App.generate_outputs(a)
    assert not c and 'Select videos' in a.screenshot_status.get()

def test_transcript_queue_accepts_audio_without_video_selection():
    a,c=app(False,True,selected=False)
    a.transcript_page.tree.selection=lambda:['audio']
    a.transcript_page.start=lambda flag:c.append(('standalone',flag))
    App.generate_outputs(a);assert c==[('standalone',False)]

def test_stop_generation_cancels_both_channels():
    a,c=app(True,True);a.request_capture_stop=lambda:c.append('capture-stop')
    a.transcript_page.busy=True;a.transcript_page.stop=lambda:c.append('transcript-stop')
    App.stop_generation(a);assert c==['capture-stop','transcript-stop']

def test_busy_transcription_does_not_mutate_queue():
    page=SimpleNamespace(busy=True,status=Var())
    assert TranscriptPage.start_for_items(page,[{'id':'one'}]) is False
    assert 'already running' in page.status.get()

def test_selected_items_reuse_local_media_and_original_url():
    added=[];started=[]
    p=SimpleNamespace(busy=False)
    p.add=lambda *args:added.append(args) or 'same-id'
    p.start=lambda all_items,ids:started.append(ids) or True
    assert TranscriptPage.start_for_items(p,[{'title':'Example','session':{'url':'https://example.com/video','source':'local.mp4'}}])
    assert added==[('https://example.com/video','Example','local.mp4')] and started==[['same-id']]


@pytest.mark.parametrize('images,transcripts', [(False,False),(True,False),(False,True),(True,True)])
def test_packs_use_create_files_selection_and_checked_outputs(images,transcripts):
    a,c=app(images,transcripts,valid=images,packs=True)
    a.selected_ai_items=lambda: pytest.fail("Watch packs selection leaked into generation")
    App.generate_outputs(a)
    expected=['validate'] if images else []
    if transcripts: expected.append('transcript')
    if images: expected.append('screenshots')
    assert c==expected+[('packs','one',{'frames':True}),'stop-enabled']


def test_missing_formats_block_combined_run_but_allow_transcript_only_pack(tmp_path):
    a,c=app(True,True,packs=True)
    options=dict(detail='Standard',claude_pdf=False,chatgpt=False,frames=False)
    a.ai_options=lambda: options
    a.ai_output_root=lambda: tmp_path
    a.validate_pack_options=lambda: App.validate_pack_options(a)
    App.generate_outputs(a)
    assert c==['validate'] and 'pack format' in a.screenshot_status.get()
    options['detail']='Transcript only'
    App.generate_outputs(a)
    assert c[2:]==['transcript','screenshots',('packs','one',options),'stop-enabled']


def test_pack_generation_does_not_fall_back_to_audio_queue_or_other_tab():
    a,c=app(False,True,selected=False,packs=True)
    a.transcript_page.tree.selection=lambda:['audio']
    App.generate_outputs(a)
    assert not c and 'Select videos' in a.screenshot_status.get()


def test_stopping_packs_leaves_independent_watch_queue_alone(monkeypatch):
    import ai_pack, threading
    a,c=app(False,False,packs=True)
    a.generation_pack_ids={'one'}
    a.ai_stop_requested=threading.Event()
    a.generation_pack_stop=previous=threading.Event()
    a.ai_status=Var()
    a.stop_generation_packs=lambda: App.stop_generation_packs(a)
    monkeypatch.setattr(ai_pack,'stop_all',lambda scope:c.append(scope))
    App.stop_generation(a)
    assert previous.is_set() and not a.generation_pack_stop.is_set()
    assert not a.ai_stop_requested.is_set() and c==['create_files']


def test_queue_snapshots_pack_options_and_deduplicates(tmp_path,monkeypatch):
    import queue, threading
    monkeypatch.setenv('VSC_MCP_STATE',str(tmp_path/'state'))
    source=tmp_path/'video.mp4'
    source.touch()
    item=dict(id='one',source=str(source),session={'source':str(source)})
    a=SimpleNamespace(ai_pending_ids=set(),generation_pack_ids=set(),ai_requests=queue.Queue(),
                      generation_pack_stop=threading.Event(),ai_stop_requested=threading.Event())
    options={'frames':True}
    assert App.enqueue_ai_item(a,item,options,generation=True)
    options['frames']=False
    assert not App.enqueue_ai_item(a,item,options)
    job=a.ai_requests.get_nowait()
    assert job['options']['frames'] and job['stop'] is a.generation_pack_stop
    assert a.generation_pack_ids==a.ai_pending_ids=={'one'}
