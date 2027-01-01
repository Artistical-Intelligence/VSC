"""Verify an untouched release ZIP, then exercise it in an isolated extraction."""
from pathlib import Path
import hashlib
import json
import os
import subprocess
import tempfile
import zipfile
from build import LAUNCHER, META, TARGET, digest, safe


def inspect_bundle():
    value = hashlib.sha256()
    seen = set()
    with zipfile.ZipFile(TARGET) as archive:
        for item in archive.infolist():
            name = item.filename
            safe(name)
            if not name.startswith('VSC/') or name.casefold() in seen or item.comment or item.extra:
                raise ValueError(name)
            seen.add(name.casefold())
            relative = name[4:]
            if relative not in META['source'] and relative not in ('START HERE.txt', LAUNCHER.name) and not relative.startswith(
                    ('_app/notices/','_app/tools/','_app/python/','_app/whisper-native/')):
                raise ValueError('Unexpected application file '+name)
            data = hashlib.sha256()
            with archive.open(item) as src:
                while block := src.read(1024*1024):
                    data.update(block)
            if relative in META['source'] and META['source'][relative] != data.hexdigest():
                raise ValueError('Unexpected source hash '+relative)
            if relative == LAUNCHER.name:
                if data.hexdigest() != digest(LAUNCHER):
                    raise ValueError('Unexpected executable in release')
                continue
            value.update(relative.encode('utf8')+b'\0'+data.digest())
        for name in ['python.exe','DLLs/_tkinter.pyd','tcl/tk8.6/tk.tcl','tcl/tcl8.6/init.tcl',
                     'msvcp140.dll','vcomp140.dll','Lib/site-packages/onnxruntime/capi/DirectML.dll',
                     'Lib/site-packages/rapidocr/models/PP-OCRv6_det_small.onnx',
                     'Lib/site-packages/rapidocr/models/PP-OCRv6_rec_small.onnx']:
            archive.getinfo('VSC/_app/python/'+name)
        for name in ['ggml-small-q8_0.bin','ggml-silero-v6.2.0.bin','cpu-b5907/whisper-cli.exe',
                     'cpu-b5907/whisper.dll','cpu-b5907/ggml.dll','cpu-b5907/ggml-base.dll','cpu-b5907/.complete']:
            archive.getinfo('VSC/_app/whisper-native/'+name)
        archive.getinfo('VSC/_app/notices/portable-files.json')
        archive.getinfo('VSC/VSC.exe')
        if any(name.endswith('.bat') and name.count('/') == 1 for name in seen):
            raise ValueError('Unexpected batch launcher')
        if archive.comment or value.hexdigest() != META['payload_sha256']:
            raise ValueError('Release payload mismatch')
    print('Payload and CRC checks passed for', len(seen),'entries',flush=True)


def windows_test(directory):
    with zipfile.ZipFile(TARGET) as archive:
        archive.extractall(directory)
    folder = directory/'VSC'
    app = folder/'_app'
    system = Path(os.environ['SystemRoot'])
    py = app/'python'/'python.exe'
    bare = {k:v for k,v in os.environ.items() if k.upper() in {
        'SYSTEMROOT','WINDIR','TEMP','TMP','LOCALAPPDATA','APPDATA','USERPROFILE','PROGRAMDATA',
        'COMSPEC','PATHEXT','PROCESSOR_ARCHITECTURE','NUMBER_OF_PROCESSORS','SYSTEMDRIVE'}}
    bare.update(PATH=os.pathsep.join(map(str,[system/'System32',system])),
                ORT_DISABLE_TELEMETRY='1', PIP_NO_INDEX='1', PYTHONNOUSERSITE='1',
                VSC_MCP_STATE=str(directory/'state'),PYTHONUTF8='1')
    state = directory/'state'
    state.mkdir()
    (state/'config.json').write_text('{"autostart":false,"watch_pack_speech":false}')
    env = dict(bare, PATH=str(py.parent)+';'+str(app/'tools')+';'+bare['PATH'],
               VSC_PORTABLE='1',VSC_TESTING='1',TCL_LIBRARY=str(py.parent/'tcl/tcl8.6'),
               TK_LIBRARY=str(py.parent/'tcl/tk8.6'))
    script = """
from pathlib import Path
import importlib.metadata as md,sys,subprocess,ctypes
import cv2,numpy,shapely,pyclipper,yaml,PIL,rapidfuzz,fpdf,websocket,yt_dlp,curl_cffi
import video_screenshot_compiler as core
from vsc_mcp import BUILD, native_speech as native
from speech_models import DEFAULT_MODEL
import portable_repair
def reject_download(*args,**kwargs):
    raise AssertionError('Unexpected network request during offline checks')
root = Path.cwd()
portable_repair.repair(root.parent, reject_download)
native.urlopen = reject_download
assert DEFAULT_MODEL == 'small-q8'
assert native.ready(root, DEFAULT_MODEL)
assert native.install(root, DEFAULT_MODEL, 'cpu', print, None) == 'cpu'
exe, model, vad = native.where(root, DEFAULT_MODEL)
native._check_engine(exe.parent)
subprocess.run([core.find_ffmpeg(),'-loglevel','error','-f','lavfi','-i','anullsrc=r=16000:cl=mono',
                '-t','2','-c:a','pcm_s16le','quiet.wav'],check=True)
subprocess.run([exe,'-m',model,'-f','quiet.wav','-l','en','-ng','-t','2','-oj','-of','quiet'],
               check=True,timeout=70)
assert (root/'quiet.json').is_file()
from vsc_mcp.speech_chunks import recognize_cpp
segments,_,_=recognize_cpp(dict(cpu_cli=str(exe), model_path=str(model), vad_path=str(vad)),
                           root/'quiet.wav', 'en', False, 2)
assert not segments, 'The default speech filter should leave silence empty'
print('Bundled CPU model processed local audio and the default filter suppressed silence.',flush=True)
assert md.version('rapidocr') == '3.10.0'
assert md.version('onnxruntime-directml') == '1.24.4'
assert sys.version_info[:2] == (3,12)
assert core.APP_BUILD == BUILD
for exe in [core.find_ffmpeg(),core.find_ffprobe(),core.find_deno()]:
    expected=Path.cwd()/'tools'/Path(exe).name
    if not Path(exe).samefile(expected):
        raise AssertionError('Not using the bundled tool: '+Path(exe).name)
    print('Confirmed bundled',Path(exe).name,flush=True)
ctypes.WinDLL(str(Path(sys.executable).parent/'Lib/site-packages/onnxruntime/capi/onnxruntime.dll'))
subprocess.run([*core.ytdlp_cmd(),'--version'],check=True)
subprocess.run([core.find_ffmpeg(),'-loglevel','error','-f','lavfi','-i','color=c=blue:s=320x240:d=1','-c:v','mpeg4','check.mp4'],check=True)
detail=core.probe_source_details(core.find_ffprobe(),Path('check.mp4'))
assert detail['width']==320 and detail['height']==240
subprocess.run([core.find_ffmpeg(),'-loglevel','error','-i','check.mp4','-frames:v','1','sample.png'],check=True)
assert cv2.imread('sample.png').shape[:2] == (240,320)
# Use the same schedule engine as Generate selected, including timestamp selection.
shots = Path('scheduled')
shots.mkdir()
subprocess.run([core.find_ffmpeg(),'-loglevel','error','-f','lavfi','-i',
                'testsrc2=size=96x64:rate=2:duration=528','-c:v','mpeg4','schedule.mp4'],check=True)
plan = core.normalize_schedules([{'value':9}, {'value':300,'offset':1}])
frames, targets, actual, _ = core.run_scheduled_screenshot_capture(
    core.find_ffmpeg(), Path('schedule.mp4'), shots, {'duration':528,'fps':2,'frame_count':1056},
    plan, core.ScreenshotProgress(lambda *_: None,61), 1, 1)
assert len(frames)==61 and all(f.stat().st_size for f in frames)
assert targets==actual==sorted([*range(0,528,9),1,301])
print('Bundled FFmpeg produced 61 scheduled screenshots at the expected timestamps.',flush=True)
# Only generated local video bytes are used. No provider, sign-in or live link.
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading, re, hashlib
from vsc_mcp.schema import BY_NAME, validate
payload = Path('check.mp4').read_bytes()
class Fixture(BaseHTTPRequestHandler):
    def log_message(self,*args): pass
    def do_GET(self):
        m=re.fullmatch(r'bytes=([0-9]+)-([0-9]*)',self.headers.get('Range',''))
        first=int(m[1]) if m else 0
        last=int(m[2]) if m and m[2] else len(payload)-1
        last=min(len(payload)-1,last)
        self.send_response(206 if m else 200)
        self.send_header('Content-Type','video/mp4')
        self.send_header('Content-Length',str(last-first+1))
        self.send_header('Accept-Ranges','bytes')
        if m: self.send_header('Content-Range',f'bytes {first}-{last}/{len(payload)}')
        self.end_headers()
        self.wfile.write(payload[first:last+1])
with ThreadingHTTPServer(('127.0.0.1',0),Fixture) as server:
    thread=threading.Thread(target=server.serve_forever,daemon=True)
    thread.start()
    try:
        url='https://www.youtube.com/watch?v=VSC_TEST_01'
        fmt=dict(format_id='137',url=f'http://127.0.0.1:{server.server_port}/check.mp4',
                 protocol='http',height=240,width=320,ext='mp4',vcodec='mp4v',acodec='none',filesize=len(payload))
        info=dict(id='VSC_TEST_01',webpage_url=url,extractor='generic',extractor_key='Generic',title='Fixture',formats=[fmt])
        folder=Path('transfer-check').resolve()
        folder.mkdir()
        for method in ('aria2','omm'):
            args=dict(source=url,acquisition='full',downloader=method,connections=4,fresh_download=True)
            validate(args,BY_NAME['watch_video']['inputSchema'])
            result={}
            output=core.download_best_video(url,folder,[],info=info,downloader=method,connections=4,transfer=result)
            assert output.read_bytes()==payload and result['sha256']==hashlib.sha256(payload).hexdigest()
            assert result['downloader']==method and result['configured_connections']==4 and not result['fallback']
            assert not core.transfer_store().exists()
            output.unlink()
        print('Packaged transfer controls and content checks passed.',flush=True)
    finally:
        server.shutdown()
        thread.join(timeout=5)
window=core.App()
window.update_idletasks()
assert hasattr(window,'transcript_page') and hasattr(window,'mcp_page')
assert [b.cget('text') for b in (window.step1_nav,window.step2_nav,window.step3_nav,window.ai_nav)] == [
    'Download','Create Files','Search in Video','AI']
assert window.download_all_btn.cget('text') == 'Download All'
assert window.notebook.index('end') == 4
assert [window.ai_sections.tab(tab,'text') for tab in window.ai_sections.tabs()] == [
    'Watch packs','Jobs','Shared media','Connection setup']
assert window.mcp_page.holder.master is window.ai_sections
assert not window.generate_packs.get() and not window.pack_options.winfo_manager()
failures = []
def record_error(kind, value, tb):
    import traceback
    failures.append(''.join(traceback.format_exception(kind,value,tb)))
window.report_callback_exception = record_error
import time
window.geometry('840x620')
window.update()
buttons = [window.step1_nav, window.step2_nav, window.step3_nav, window.ai_nav]
for number in (4,2,3,1):
    buttons[number-1].invoke()
    # Win32 delivers window geometry and mapping through the normal event queue.
    deadline = time.monotonic() + 3
    while True:
        window.update()
        sizes = [(b.winfo_x(), b.winfo_width(), b.winfo_reqwidth()) for b in buttons]
        if all(b.winfo_ismapped() and w >= req and x+w <= window.navbar.winfo_width()
               for b,(x,w,req) in zip(buttons,sizes)):
            break
        if time.monotonic() >= deadline:
            raise AssertionError(('Navigation clipped', window.winfo_geometry(), window.navbar.winfo_geometry(), sizes))
        time.sleep(0.05)
    assert window.notebook.index('current') == number-1
print('Navigation widths at minimum window size',sizes,flush=True)
assert window.ai_nav.winfo_x() + window.ai_nav.winfo_width() >= window.navbar.winfo_width() - 15
window.mcp_page.show()
window.update()
assert window.notebook.select()==str(window.ai_holder)
assert window.ai_sections.select()==str(window.mcp_page.holder)
window.step2_nav.invoke()
window.pack_toggle.invoke()
window.update()
assert window.pack_options.winfo_ismapped()
assert [box.cget('text') for box in window.pack_formats]==['Claude PDF','ChatGPT images + transcript','Full-size frames']
assert all(str(box).startswith(str(window.screenshot_tab)+'.') and box.winfo_ismapped()
           and box.winfo_rootx()+box.winfo_reqwidth()<=window.winfo_rootx()+window.winfo_width()
           for box in window.pack_formats)
window.ai_detail.set('Transcript only')
assert all(box.instate(['disabled']) for box in window.pack_formats)
window.ai_detail.set('Standard')
window.generate_images.set(False)
window.toggle_screenshot_options()
# No AI connection or download. Select only one of two rows in Create Files.
src = str(Path('check.mp4').resolve())
window.items = [dict(id=name,source=src,title=name,screenshot_only=True,
                     session=dict(source=src,details=detail,title=name,local_source=True))
                for name in ('first','second')]
window.refresh_screenshot_tree()
window.screenshot_tree.selection_set('second')
window.generate_btn.invoke()
assert window.generation_pack_ids=={'second'}, (failures,window.screenshot_status.get(),window.ai_status.get())
deadline=time.monotonic()+40
while window.ai_pending_ids and time.monotonic()<deadline:
    window.update()
    time.sleep(.025)
assert not window.ai_pending_ids and 'ai_result' not in window.items[0]
pack = window.items[1].get('ai_result')
assert pack, (failures,window.ai_status.get())
assert pack['pdfs'] and Path(pack['pdfs'][0]).is_file()
assert pack['chatgpt_folders'] and any(Path(pack['chatgpt_folders'][0]).glob('*.jpg'))
assert pack['frames_folder'] and any(Path(pack['frames_folder']).glob('*.jpg'))
assert not failures, failures
print('Step 2 generated all three AI pack formats for the selected video only.',flush=True)
window.destroy()
print('Windows app, private runtime, tools and screenshot passed',flush=True)
"""
    subprocess.run([py,'-c',script],cwd=app,env=env,check=True,timeout=175)
    # Exercise restoration from a nearby release ZIP before the real first launch.
    tool = app/'tools'/'aria2c.exe'
    before = digest(tool)
    tool.unlink()
    copy = folder.parent / TARGET.name
    try:
        os.link(TARGET, copy)
    except OSError:
        import shutil
        shutil.copyfile(TARGET, copy)
    try:
        subprocess.run([py,'-I','-S',app/'portable_repair.py'],cwd=app,env=env,check=True,timeout=60)
        assert digest(tool) == before
    finally:
        copy.unlink()
    print('Recovered missing downloader from the original archive.',flush=True)
    # Check the Windows GUI subsystem and start outside the installation folder.
    launcher = folder/'VSC.exe'
    exe = launcher.read_bytes()
    pe = int.from_bytes(exe[60:64], 'little')
    assert exe[:2] == b'MZ' and exe[pe:pe+4] == b'PE\0\0'
    assert int.from_bytes(exe[pe+24+68:pe+24+70], 'little') == 2
    process = subprocess.Popen([launcher],cwd=directory,env=bare,stdin=subprocess.DEVNULL)
    try:
        import ctypes
        import time
        user = ctypes.windll.user32
        user.FindWindowW.restype=ctypes.c_void_p
        deadline=time.monotonic()+75
        while time.monotonic()<deadline and process.poll() is None:
            if user.FindWindowW(None,'Speech recognition') and user.FindWindowW(None,
                    'Video Screenshot Compiler '+chr(8212)+' '+META['version']):
                print('VSC.exe reached the first speech choice.',flush=True)
                break
            time.sleep(0.5)
        else:
            raise RuntimeError('First-run windows did not appear')
    finally:
        if process.poll() is None:
            subprocess.run([system/'System32/taskkill.exe','/F','/T','/PID',str(process.pid)],check=True)
            process.wait(timeout=15)


if __name__ == '__main__':
    if digest(Path(__file__)) != META['smoke_sha256']:
        raise ValueError('Unexpected release test script')
    inspect_bundle()
    if os.name != 'nt':
        raise SystemExit('Windows required for launch checks')
    with tempfile.TemporaryDirectory(prefix='VSC test ') as tmp:
        windows_test(Path(tmp))
    print('Windows ZIP verified:',digest(TARGET))
