"""Service-owned, bounded range acquisition. Consumers can leave independently.

Each ticket covers a bounded interval rather than a parent video job. Media is
published only by the validated segment cache. Completed coverage survives the
broker, service restarts, and changes to a public tunnel URL.
"""
from __future__ import annotations
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import threading
import time
from .common import APP_DIR, atomic_json, config, read_json, state_root, public_error


class AcquisitionBroker:
    def __init__(self,catalog):
        self.catalog=catalog;self.lock=threading.RLock();self.closed=False;self.tickets={}
        self.pool=ThreadPoolExecutor(max_workers=config()['range_workers'],thread_name_prefix='vsc-ranges')

    def request(self,data):
        from .selective import subtract_intervals, split_windows
        owner=data['owner'];item=self.catalog.resolve(data['source'])
        if not isinstance(owner,str) or not owner.startswith('j_'):raise ValueError('Invalid acquisition owner.')
        width=int(data['width']);duration=float(data['duration']);token=str(data['token'])
        if not 320<=width<=2560 or not 0<duration<=604800 or len(token)>100:raise ValueError('Invalid acquisition parameters.')
        windows=[]
        for a,b in data['windows']:
            if not 0<=float(a)<float(b)<=duration+.01:raise ValueError('Acquisition interval is outside its source.')
            windows.append((float(a),float(b)))
        ids=[]
        with self.lock:
            if self.closed:raise RuntimeError('Acquisition broker is stopping.')
            covered=[]
            for ident,t in self.tickets.items():
                if (t['source']==item['id'] and t['token']==token and t['width']>=width
                    and t['height_limit']==config()['download_height'] and t['status'] in ('queued','running')
                    and any(a<t['end'] and b>t['start'] for a,b in windows)):
                    t['owners'].add(owner);ids.append(ident);covered.append((t['start'],t['end']))
            for a,b in split_windows(subtract_intervals(windows,covered),120):
                ident='a_'+secrets.token_hex(16)
                t={'id':ident,'source':item['id'],'duration':duration,'token':token,'width':width,
                   'height_limit':config()['download_height'],'start':a,'end':b,'owners':{owner},
                   'status':'queued','created':time.time(),'message':'Queued range','proc':None,'result':None}
                self.tickets[ident]=t;ids.append(ident);self.pool.submit(self._run,ident)
        return {'tickets':ids,'poll_after_seconds':1}

    def _run(self,ident):
        from .service import kill_owned_tree
        with self.lock:
            t=self.tickets[ident]
            if self.closed or not t['owners']:t['status']='cancelled';return
            t['status']='running';t['started']=time.time();t['message']='Acquiring interval'
        folder=state_root()/'acquisitions'/ident;folder.mkdir(parents=True,exist_ok=True)
        spec={'operation':'_acquire_interval','args':{k:t[k] for k in ('source','duration','token','width','start','end')}}
        atomic_json(folder/'spec.json',spec)
        env=dict(os.environ,VSC_NO_BROKER='1');env.pop('VSC_JOB_ID',None);env.pop('VSC_TASK_DIR',None)
        kw={'creationflags':getattr(subprocess,'CREATE_NO_WINDOW',0)|getattr(subprocess,'CREATE_NEW_PROCESS_GROUP',0)} if os.name=='nt' else {'start_new_session':True}
        proc=None
        try:
            with (folder/'worker.log').open('w',encoding='utf-8') as err:
                with self.lock:
                    if not t['owners']:t['status']='cancelled';return
                    proc=subprocess.Popen([sys.executable,'-u','-m','vsc_mcp.backend',str(folder/'spec.json')],
                          cwd=APP_DIR,env=env,stdout=subprocess.PIPE,stderr=err,text=True,encoding='utf-8',errors='replace',**kw)
                    t['proc']=proc
                def read():
                    for line in proc.stdout:
                        try:event=json.loads(line)
                        except (ValueError,TypeError):continue
                        with self.lock:
                            t['message']=public_error(event.get('message','Acquiring interval'))
                            if event.get('phase'):t['phase']=event['phase']
                reader=threading.Thread(target=read,daemon=True);reader.start();deadline=time.monotonic()+3600
                while proc.poll() is None:
                    with self.lock:cancel=self.closed or not t['owners']
                    if cancel or time.monotonic()>deadline:
                        kill_owned_tree(proc);break
                    time.sleep(.1)
                reader.join(timeout=2)
            result=read_json(folder/'result.json',{})
            with self.lock:
                if not t['owners'] or self.closed:t['status']='cancelled'
                elif proc.returncode==0 and result.get('ok'):
                    t['status']='completed';t['result']=result['data'];t['message']='Interval available'
                else:
                    t['status']='failed';t['message']=result.get('error','Interval acquisition failed')
                t['ended']=time.time()
        except Exception as exc:
            with self.lock:t['status']='failed';t['message']=public_error(exc);t['ended']=time.time()
        finally:
            if proc and proc.poll() is None:kill_owned_tree(proc)
            with self.lock:t['proc']=None

    def status(self,ids,owner):
        with self.lock:
            results=[]
            for ident in ids:
                t=self.tickets.get(ident)
                if not t or owner not in t['owners']:raise ValueError('Unknown or released acquisition dependency.')
                item={k:t[k] for k in ('id','status','message','start','end')}
                item['shared_consumers']=len(t['owners'])
                if t['status']=='completed':item['result']=t['result']
                results.append(item)
            return {'acquisitions':results,'poll_after_seconds':1}

    def release_owner(self,owner):
        from .service import kill_owned_tree
        stop=[]
        with self.lock:
            for t in self.tickets.values():
                t['owners'].discard(owner)
                if not t['owners'] and t['status'] in ('queued','running'):
                    t['status']='cancelled'
                    if t['proc']:stop.append(t['proc'])
        for p in stop:kill_owned_tree(p)

    def close(self):
        with self.lock:self.closed=True;owners=set().union(*(t['owners'] for t in self.tickets.values())) if self.tickets else set()
        for owner in owners:self.release_owner(owner)
        self.pool.shutdown(wait=False,cancel_futures=True)
