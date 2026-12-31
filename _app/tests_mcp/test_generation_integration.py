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

def app(images=True,transcript=False,valid=True,selected=True,transcript_ok=True):
    calls=[]
    def validate():
        calls.append('validate')
        if not valid: raise ValueError('Invalid screenshot schedule')
    a=SimpleNamespace(generate_images=Var(images),generate_transcripts=Var(transcript),screenshot_status=Var(),benchmark_running=False)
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
