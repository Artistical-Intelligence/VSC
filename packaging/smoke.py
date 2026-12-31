"""Verify an untouched release ZIP, then exercise it in an isolated extraction."""
from pathlib import Path
import hashlib
import json
import os
import subprocess
import tempfile
import zipfile
from build import META, TARGET, digest, safe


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
            if relative not in META['source'] and relative!='START HERE.txt' and not relative.startswith(
                    ('_app/notices/','_app/tools/','_app/python/','_app/whisper-native/')):
                raise ValueError('Unexpected application file '+name)
            data = hashlib.sha256()
            with archive.open(item) as src:
                while block := src.read(1024*1024):
                    data.update(block)
            if relative in META['source'] and META['source'][relative] != data.hexdigest():
                raise ValueError('Unexpected source hash '+relative)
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
    (state/'config.json').write_text('{"autostart":false}')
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
assert [b.cget('text') for b in (window.step1_nav,window.step2_nav,window.step3_nav,window.step4_nav)] == [
    'Download','Create Files','Prepare for AI','Search in Video']
assert window.download_all_btn.cget('text') == 'Download All'
import time
window.geometry('840x620')
window.update()
buttons = [window.step1_nav, window.step2_nav, window.step3_nav, window.step4_nav]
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
    # Use the real batch entry point with only Windows on PATH. The first model
    # choice dialog proves that the launcher reached a live application window.
    launcher = folder/'Run Video Screenshot Compiler.bat'
    cmd = str(system/'System32/cmd.exe')
    process = subprocess.Popen([cmd,'/d','/c','call',launcher.name],cwd=folder,
        env=bare,stdin=subprocess.DEVNULL)
    try:
        import ctypes
        import time
        user = ctypes.windll.user32
        user.FindWindowW.restype=ctypes.c_void_p
        deadline=time.monotonic()+75
        while time.monotonic()<deadline and process.poll() is None:
            if user.FindWindowW(None,'Speech recognition') and user.FindWindowW(None,
                    'Video Screenshot Compiler '+chr(8212)+' '+META['version']):
                print('Actual batch launcher reached the first speech choice.',flush=True)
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
