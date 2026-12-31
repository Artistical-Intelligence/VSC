"""Outbound-only private bridge. No port forwarding and no media-hosting service."""
from __future__ import annotations
from concurrent.futures import ThreadPoolExecutor
import json
import math
import random
import secrets
import threading
import time
import urllib.request
import urllib.error
from urllib.parse import urlparse

from .common import MAX_RESULT_BYTES, MAX_RPC_BYTES, public_error


def validated_origin(value: str) -> str:
    u = urlparse(value)
    if (u.scheme != 'https' or not u.hostname or not u.hostname.endswith('.workers.dev')
        or u.username or u.password or u.port not in (None,443)
        or u.path not in ('','/') or u.params or u.query or u.fragment):
        raise ValueError('Use the HTTPS workers.dev origin created by the free-bridge setup, without /mcp.')
    return 'https://' + u.hostname


def device_request(origin, key, path, data=None):
    origin = validated_origin(origin)
    if path not in ('/device/pair','/device/revoke','/device/status'):
        raise ValueError('Unknown device operation')
    raw = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(origin + path, data=raw, headers={
        'Authorization':'Bearer ' + key, 'Content-Type':'application/json', 'Accept':'application/json'})
    # Do not follow redirects carrying the private device credential.
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self,*a,**k): return None
    try:
        with urllib.request.build_opener(NoRedirect()).open(req, timeout=20) as response:
            return json.loads(response.read(128*1024))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f'Bridge returned HTTP {exc.code}. Check the saved connection and account limits.') from None


def pairing_code(origin, key):
    code = secrets.token_urlsafe(18)
    result = device_request(origin,key,'/device/pair',{'code':code})
    return code, int(result.get('expires_in',600))


class Relay:
    def __init__(self, origin, key, rpc):
        self.origin=validated_origin(origin)
        if not key: raise RuntimeError('No private device key. Complete free-bridge setup first.')
        self.key=key; self.rpc=rpc; self.closed=threading.Event(); self.ws=None
        self.pool=ThreadPoolExecutor(max_workers=4,thread_name_prefix='vsc-bridge-call')
        self.slots=threading.BoundedSemaphore(12); self.send_lock=threading.Lock()
        self._state='starting'; self._message='Connecting'; self._last=0

    def status(self):
        return {'state':self._state,'message':self._message,'origin':self.origin,'last_connected':self._last}

    def start(self):
        self.thread=threading.Thread(target=self._loop,daemon=True,name='vsc-outbound-bridge');self.thread.start()

    def stop(self):
        self.closed.set()
        if self.ws:
            try:self.ws.close()
            except Exception:pass
        self.pool.shutdown(wait=False,cancel_futures=True)
        self._state='off';self._message='Stopped'

    def _loop(self):
        try:import websocket
        except ImportError:
            self._state='error';self._message='Bridge dependency missing. Open AI connection and run free-bridge setup.';return
        delay=1
        while not self.closed.is_set():
            self._state='connecting'; self._message='Connecting to private bridge'
            connected=threading.Event()
            def opened(ws):
                connected.set();self._state='connected';self._message='Ready for ChatGPT and Claude';self._last=time.time()
            def failed(ws,error):
                self._state='reconnecting';self._message=public_error(error)
            def received(ws, message):
                if message=='pong':return
                if not isinstance(message,str) or len(message.encode('utf-8')) > MAX_RPC_BYTES+2048:return
                try:
                    envelope=json.loads(message)
                    ident=envelope['id']; payload=envelope['message']
                    if not isinstance(ident,str) or len(ident)>128 or not isinstance(payload,dict):return
                except (ValueError,KeyError,TypeError):return
                if not self.slots.acquire(blocking=False):
                    self._send(ws,ident,{'jsonrpc':'2.0','id':payload.get('id'),'error':{'code':-32000,'message':'VSC connection is busy'}});return
                try:self.pool.submit(self._process,ws,ident,payload)
                except RuntimeError:self.slots.release()
            try:
                self.ws=websocket.create_connection(self.origin.replace('https:','wss:',1)+'/device',
                    header={'Authorization':'Bearer '+self.key}, timeout=30,
                    suppress_origin=True, redirect_limit=0)
                opened(self.ws)
                last_seen=time.monotonic()
                while not self.closed.is_set():
                    try:
                        message=self.ws.recv()
                        if not message:break
                        last_seen=time.monotonic();received(self.ws,message)
                    except websocket.WebSocketTimeoutException:
                        if time.monotonic()-last_seen>95:
                            raise RuntimeError('Bridge heartbeat timed out; reconnecting')
                        with self.send_lock:self.ws.send('ping')
            except Exception as exc:
                failed(self.ws,exc)
            finally:
                if self.ws:
                    try:self.ws.close()
                    except Exception:pass
            if self.closed.is_set():break
            self._state='reconnecting'
            delay=1 if connected.is_set() else min(60,delay*2)
            self.closed.wait(delay + random.random())

    def _process(self,ws,ident,payload):
        try:
            if payload.get('method')=='_vsc_revoke_exports':
                from .exports import revoke_all
                revoke_all();return
            if payload.get('method')=='_vsc_export_download':
                params=payload.get('params',{})
                data=self.rpc.exports.range_payload(params['id'],params['name'],params['expires'],params['signature'],self.origin,params.get('range'))
                response={'jsonrpc':'2.0','id':payload.get('id'),'result':data}
            else:response=self.rpc.handle(payload,origin=self.origin)
            if response is not None:self._send(ws,ident,response)
        except Exception:
            self._send(ws,ident,{'jsonrpc':'2.0','id':payload.get('id'),'error':{'code':-32603,'message':'Local processing failed'}})
        finally:self.slots.release()

    def _send(self,ws,ident,response):
        raw=json.dumps(response,ensure_ascii=True,allow_nan=False,separators=(',',':'))
        if len(raw.encode())>MAX_RESULT_BYTES:
            raw=json.dumps({'jsonrpc':'2.0','id':response.get('id'),'error':{'code':-32000,'message':'Response too large. Request a smaller page or fewer images.'}})
        size=60000;total=max(1,math.ceil(len(raw)/size))
        with self.send_lock:
            try:
                for i in range(total):
                    if self.closed.is_set():return
                    ws.send(json.dumps({'id':ident,'type':'part','index':i,'total':total,'text':raw[i*size:(i+1)*size]},separators=(',',':')))
            except Exception:
                # Never replay a request automatically: it might already have created a job.
                pass
