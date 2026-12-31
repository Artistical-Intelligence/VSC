"""Authenticated local client and stdio proxy; shares one service with the GUI."""
from __future__ import annotations
import contextlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import urllib.request
import urllib.error

from .common import APP_DIR, MAX_RPC_BYTES, atomic_json, read_json, secret, state_root


def request(path, payload=None, timeout=20):
    server=read_json(state_root()/'server.json',{})
    port=server.get('port')
    if os.environ.get('VSC_USE_BROKER')=='1' and path=='/admin':
        try:port=int(os.environ.get('VSC_BROKER_PORT','0')) or port
        except ValueError:pass
    if not isinstance(port,int) or not 1024<=port<=65535:raise RuntimeError('VSC MCP service is not running.')
    headers={'Authorization':'Bearer '+secret('local_token'),'Accept':'application/json, text/event-stream',
             'MCP-Protocol-Version':'2025-11-25'}
    data=None
    if payload is not None:
        data=json.dumps(payload,ensure_ascii=False,allow_nan=False).encode('utf-8')
        headers['Content-Type']='application/json'
    req=urllib.request.Request(f'http://127.0.0.1:{port}{path}',data=data,headers=headers)
    # Never send the local bearer token through an environment HTTP proxy.
    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req,timeout=timeout) as r:
        data=r.read(8*1024*1024)
    return json.loads(data) if data else None


def alive():
    try:return request('/health',timeout=1).get('name')=='vsc-video-evidence'
    except Exception:return False


@contextlib.contextmanager
def startup_lock():
    path=state_root()/'startup.lock'
    with path.open('a+b') as f:
        if f.tell()==0:f.write(b'0');f.flush()
        f.seek(0)
        if os.name=='nt':
            import msvcrt
            msvcrt.locking(f.fileno(),msvcrt.LK_LOCK,1)
        else:
            import fcntl
            fcntl.flock(f.fileno(),fcntl.LOCK_EX)
        try:yield
        finally:
            f.seek(0)
            if os.name=='nt':msvcrt.locking(f.fileno(),msvcrt.LK_UNLCK,1)
            else:fcntl.flock(f.fileno(),fcntl.LOCK_UN)


def ensure_running():
    if alive():return False
    with startup_lock():
        if alive():return False
        secret('local_token',create=True)
        kwargs={'creationflags':getattr(subprocess,'CREATE_NO_WINDOW',0)} if os.name=='nt' else {'start_new_session':True}
        with (state_root()/'service.log').open('ab') as log:
            p=subprocess.Popen([sys.executable,'-u','-m','vsc_mcp.service'],cwd=APP_DIR,
                stdin=subprocess.DEVNULL,stdout=log,stderr=log,**kwargs)
        for _ in range(80):
            if alive():return True
            if p.poll() is not None:raise RuntimeError('MCP service failed to start. See _app/mcp-state/service.log.')
            time.sleep(.1)
        p.terminate()
        raise RuntimeError('MCP service did not become ready.')


def rpc(name,args):
    return request('/mcp',{'jsonrpc':'2.0','id':1,'method':'tools/call','params':{'name':name,'arguments':args}})


def stdio():
    ensure_running()
    # Encoding is deterministic even on Windows consoles using a legacy code page.
    for stream in (sys.stdin,sys.stdout,sys.stderr):
        if hasattr(stream,'reconfigure'):stream.reconfigure(encoding='utf-8',errors='replace')
    while True:
        line=sys.stdin.buffer.readline(MAX_RPC_BYTES+1)
        if not line:break
        if len(line)>MAX_RPC_BYTES:
            print(json.dumps({'jsonrpc':'2.0','id':None,'error':{'code':-32600,'message':'Request too large'}}),flush=True)
            return 1
        message=None
        try:
            message=json.loads(line)
            result=request('/mcp',message)
        except Exception as exc:
            result={'jsonrpc':'2.0','id':message.get('id') if isinstance(locals().get('message'),dict) else None,
                    'error':{'code':-32603,'message':'Local VSC service unavailable or request invalid.'}}
        if result is not None:print(json.dumps(result,ensure_ascii=False,allow_nan=False),flush=True)
    return 0


def export_configuration(folder:Path):
    folder.mkdir(parents=True,exist_ok=True)
    executable=Path(sys.executable)
    script=APP_DIR/'vsc_mcp_entry.py'
    settings={'mcpServers':{'vsc-video':{'command':str(executable),'args':[str(script),'--stdio']}}}
    atomic_json(folder/'vsc-mcp.json',settings)
    # JSON string syntax also gives valid quoted TOML strings for Windows paths.
    content='[mcp_servers.vsc_video]\ncommand = '+json.dumps(str(executable))+'\nargs = ['+json.dumps(str(script))+', "--stdio"]\n'
    (folder/'codex-mcp.toml').write_text(content,encoding='utf-8')
    return folder
