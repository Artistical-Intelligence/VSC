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
                    ('_app/notices/','_app/tools/','_app/python/')):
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
from vsc_mcp import BUILD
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
window=core.App()
window.update_idletasks()
assert hasattr(window,'transcript_page') and hasattr(window,'mcp_page')
window.destroy()
print('Windows app, private runtime, tools and screenshot passed',flush=True)
"""
    subprocess.run([py,'-c',script],cwd=app,env=env,check=True,timeout=130)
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
