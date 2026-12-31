from __future__ import annotations
import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import secrets
import signal
import subprocess
import sys
import threading
import time
from urllib.parse import urlparse

from . import BUILD, VERSION
from .common import (APP_DIR, Catalog, MAX_RPC_BYTES, MAX_RESULT_BYTES, atomic_json, config,
                     public_error, read_json, secret, state_root)
from .schema import BY_NAME, TOOLS, validate

PROTOCOLS=('2025-11-25','2025-06-18','2025-03-26','2024-11-05')
INSTRUCTIONS = (Path(__file__).with_name('EVIDENCE_GUIDANCE.md')).read_text(encoding='utf-8')


def kill_owned_tree(proc):
    if proc is None or proc.poll() is not None:return
    if os.name=='nt':
        subprocess.run(['taskkill','/PID',str(proc.pid),'/T','/F'],stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0),timeout=15)
    else:
        # Child media tools may start their own sessions. A process-group-only kill
        # would leave those running, so follow the actual parent tree first.
        parents={}
        try:
            if Path('/proc').exists():
                for p in Path('/proc').iterdir():
                    if p.name.isdigit():
                        try:
                            tail=(p/'stat').read_text().rsplit(')',1)[1].split()
                            parents[int(p.name)]=int(tail[1])
                        except (OSError,ValueError,IndexError):pass
            else:
                r=subprocess.run(['ps','-axo','pid=,ppid='],capture_output=True,text=True,timeout=5)
                for line in r.stdout.splitlines():
                    a,b=line.split();parents[int(a)]=int(b)
        except Exception:pass
        descendants=[]
        frontier=[proc.pid]
        while frontier:
            nxt=[pid for pid,ppid in parents.items() if ppid in frontier and pid not in descendants]
            descendants.extend(nxt);frontier=nxt
        for pid in reversed(descendants):
            try:os.kill(pid,signal.SIGKILL)
            except ProcessLookupError:pass
        try:proc.kill()
        except ProcessLookupError:pass
    try:proc.wait(timeout=5)
    except subprocess.TimeoutExpired:pass


class Jobs:
    def __init__(self,catalog):
        self.catalog=catalog
        from .tasks import Tasks
        self.tasks=Tasks(catalog)
        self.lock=threading.RLock()
        self.running={}
        self.stops={}
        self.closing=False
        self.pool=ThreadPoolExecutor(max_workers=config()['workers'],thread_name_prefix='vsc-mcp-job')
        from .acquisitions import AcquisitionBroker
        self.acquisitions=AcquisitionBroker(catalog)
        # Do not silently resume downloads or OCR following a crash/restart.
        with catalog.connect() as c:
            c.execute('CREATE TABLE IF NOT EXISTS request_receipts(id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, job_id TEXT NOT NULL, created REAL NOT NULL)')
            c.execute("UPDATE jobs SET status='interrupted',message='Service restarted; resubmit explicitly.',updated=? WHERE status IN ('queued','running')",(time.time(),))

        with catalog.connect() as c:
            legacy=c.execute("SELECT * FROM jobs WHERE id NOT IN (SELECT id FROM operations) ORDER BY created").fetchall()
            stale=c.execute("SELECT o.id,j.status,j.message FROM operations o JOIN jobs j ON o.id=j.id WHERE j.status='interrupted'").fetchall()
        for old in legacy:
            self.tasks.begin(old['id'],old['operation'],name='Previous '+old['operation'].replace('_',' '))
            with catalog.connect() as c:
                c.execute('UPDATE operations SET created=?,started=?,ended=? WHERE id=?',
                          (old['created'],old['created'],old['updated'],old['id']))
            self.tasks.update(old['id'],old['status'],old['message'])
            self.tasks.checkpoint(old['id'])
        for old in stale:self.tasks.update(old['id'],old['status'],old['message'])

    def submit(self,operation,args):
        args=dict(args)
        if args.get('task_id'):self.tasks.task(args['task_id'])
        request_id=args.pop('request_id',None)
        key=hashlib.sha256(json.dumps([operation,args],sort_keys=True,ensure_ascii=False).encode()).hexdigest()
        with self.lock:
            if self.closing:raise RuntimeError('Service is shutting down.')
            with self.catalog.connect() as c:
                if request_id:
                    receipt=c.execute('SELECT fingerprint,job_id FROM request_receipts WHERE id=?',(request_id,)).fetchone()
                    if receipt:
                        if receipt['fingerprint']!=key:raise ValueError('request_id was already used for different arguments. Use a new ID for new work.')
                        found=c.execute('SELECT status FROM jobs WHERE id=?',(receipt['job_id'],)).fetchone()
                        if found:return {'job_id':receipt['job_id'],'task_id':(self.tasks.get(receipt['job_id']) or {}).get('task_id'),'status':found['status'],'reused_request':True,'next':'job_status'}
                old=c.execute("SELECT id,status FROM jobs WHERE request_key=? AND status IN ('queued','running')",(key,)).fetchone()
                if old:
                    if request_id:c.execute('INSERT OR REPLACE INTO request_receipts VALUES(?,?,?,?)',(request_id,key,old['id'],time.time()))
                    return {'job_id':old['id'],'task_id':(self.tasks.get(old['id']) or {}).get('task_id'),'status':old['status'],'reused_in_progress':True,'next':'job_status'}
                n=c.execute("SELECT count(*) FROM jobs WHERE status IN ('queued','running')").fetchone()[0]
                if n>=config()['max_pending']:raise ValueError('Job queue is full. Finish or cancel existing jobs first.')
                ident='j_'+secrets.token_hex(16)
                now=time.time()
                c.execute('INSERT INTO jobs VALUES(?,?,?,?,?,?,?,?)',(ident,operation,json.dumps(args),
                    'queued','Queued',now,now,key))
                if request_id:c.execute('INSERT INTO request_receipts VALUES(?,?,?,?)',(request_id,key,ident,now))
            record=self.tasks.begin(ident,operation,task_id=args.get('task_id'),name=args.get('task_name'))
            stop=threading.Event();self.stops[ident]=stop
            self.pool.submit(self._run,ident,operation,args,stop)
        return {'job_id':ident,'task_id':record['task_id'],'status':'queued','next':'job_status','poll_after_seconds':2}

    def _update(self,ident,status,message):
        if status=='running' and self.stops.get(ident) and self.stops[ident].is_set():return
        self.tasks.update(ident,status,message)
        if status in ('failed','cancelled','interrupted'):
            for video in self.tasks.videos(ident):
                if video.get('status') in ('queued','running','waiting','retrying'):
                    self.tasks.video(ident,video['video_key'],video.get('ordinal',0),status=status,phase=status)
        with self.catalog.connect() as c:
            c.execute('UPDATE jobs SET status=?,message=?,updated=? WHERE id=?',(status,str(message)[:500],time.time(),ident))

    def _run(self,ident,operation,args,stop):
        if stop.is_set():
            with self.lock:self.stops.pop(ident,None)
            return
        folder=state_root()/'jobs'/ident
        folder.mkdir(parents=True,exist_ok=True)
        op=self.tasks.get(ident) or self.tasks.begin(ident,operation,task_id=args.get('task_id'),name=args.get('task_name'))
        atomic_json(folder/'spec.json',{'operation':operation,'args':args})
        atomic_json(Path(op['folder'])/'request.json',{'operation':operation,'args':args})
        proc=None
        try:
            self._update(ident,'running','Starting evidence operation')
            command=[sys.executable,'-u','-m','vsc_mcp.backend',str(folder/'spec.json')]
            kwargs={'creationflags':getattr(subprocess,'CREATE_NO_WINDOW',0)|getattr(subprocess,'CREATE_NEW_PROCESS_GROUP',0)} if os.name=='nt' else {'start_new_session':True}
            with (folder/'worker.log').open('w',encoding='utf-8') as log:
                with self.lock:
                    if stop.is_set():return
                    env=dict(os.environ,VSC_JOB_ID=ident,VSC_TASK_DIR=op['folder'],VSC_USE_BROKER='1' if getattr(self,'broker_available',False) else '0',VSC_BROKER_PORT=str(getattr(self,'broker_port',0)))
                    proc=subprocess.Popen(command,cwd=APP_DIR,env=env,stdout=subprocess.PIPE,stderr=log,text=True,
                        encoding='utf-8',errors='replace',**kwargs)
                    self.running[ident]=proc
                deadline=time.monotonic()+6*3600
                next_space_check=0.0
                resource_error=None
                # Read lines in a helper so a silent blocked tool is still cancellable.
                def reader():
                    last=0.0
                    for line in proc.stdout:
                        if len(line)>65536:continue
                        try:event=json.loads(line)
                        except (ValueError,AttributeError):continue
                        if not isinstance(event,dict) or stop.is_set():continue
                        self.record_progress(ident,event)
                        message=event.get('message')
                        if message and time.monotonic()-last>.3:
                            self._update(ident,'running',public_error(message));last=time.monotonic()
                thread=threading.Thread(target=reader,daemon=True);thread.start()
                while proc.poll() is None:
                    if time.monotonic()>=next_space_check and operation in ('watch_video','get_video_frames','find_on_screen','video_transcript'):
                        import shutil
                        from .cache import managed_bytes
                        next_space_check=time.monotonic()+10
                        if shutil.disk_usage(state_root()).free < 512*1024**2:
                            resource_error='Stopped: less than 512 MiB free disk space. Original files are untouched.'
                        elif managed_bytes() > config()['media_cache_gb']*1024**3:
                            resource_error='Stopped: managed media cache exceeds its limit. Clear the derived cache from AI connection.'
                        if resource_error:
                            stop.set();kill_owned_tree(proc);break
                    if stop.wait(.15) or time.monotonic()>deadline:
                        stop.set();kill_owned_tree(proc);break
                thread.join(timeout=2)
            if resource_error:
                self._update(ident,'failed',resource_error)
            elif stop.is_set():
                self._update(ident,'cancelled','Cancelled; existing source media and completed caches retained.')
            else:
                result=read_json(folder/'result.json',{})
                if proc.returncode==0 and result.get('ok'):
                    self._update(ident,'completed','Evidence ready')
                else:
                    self._update(ident,'failed',result.get('error') or 'Evidence worker exited without a usable result. See local job log.')
        except Exception as exc:
            if proc:kill_owned_tree(proc)
            self._update(ident,'cancelled' if stop.is_set() else 'failed',public_error(exc))
        finally:
            self.acquisitions.release_owner(ident)
            self.tasks.checkpoint(ident,read_json(folder/'result.json',{}))
            with self.lock:self.running.pop(ident,None);self.stops.pop(ident,None)

    def cancel(self,ident):
        with self.lock:
            with self.catalog.connect() as c:
                row=c.execute('SELECT status FROM jobs WHERE id=?',(ident,)).fetchone()
            if not row:raise ValueError('Unknown job ID')
            if row['status'] not in ('queued','running'):return {'job_id':ident,'status':row['status'],'changed':False}
            if ident in self.stops:self.stops[ident].set()
            proc=self.running.get(ident)
            self._update(ident,'cancelled','Cancellation requested')
        self.acquisitions.release_owner(ident)
        kill_owned_tree(proc)
        self.tasks.checkpoint(ident)
        return {'job_id':ident,'status':'cancelled','changed':True}

    def record_progress(self, ident, event):
        allowed=('phase','frames_ready','frames_total','frames_generated','frames_reused',
                 'bytes_received','transfer_bytes_known','intervals_ready','intervals_total',
                 'dependency','percent','first_frame_seconds','backend','protocol','source_seconds')
        fields={k:event[k] for k in allowed if k in event}
        self.tasks.update(ident,message=public_error(event.get('message','')),**fields)
        if isinstance(event.get('video'),dict):
            v=dict(event['video']);key=str(v.pop('video_key',v.get('video_id','video')))
            ordinal=int(v.pop('ordinal',0))
            self.tasks.video(ident,key,ordinal,**v)

    def status(self,args):
        ident=args['job_id']
        with self.catalog.connect() as c:
            row=c.execute('SELECT id,operation,status,message,created,updated FROM jobs WHERE id=?',(ident,)).fetchone()
        if not row:raise ValueError('Unknown job ID')
        response=dict(row);response['job_id']=response.pop('id')
        detail=self.tasks.summary(ident)
        response.update({k:v for k,v in detail.items() if k not in ('videos','status','message','job_id')})
        revision=detail.get('revision',0);response['revision']=revision
        response['poll_after_seconds']=detail.get('poll_after_seconds',4 if row['status'] in ('queued','running') else 0)
        since=args.get('since_revision')
        if args.get('mode')=='compact' and since==revision:
            return {'job_id':ident,'status':row['status'],'revision':revision,'unchanged':True,
                    'poll_after_seconds':max(4,response['poll_after_seconds']) if row['status'] in ('queued','running') else 0,
                    'elapsed_seconds':detail.get('elapsed_seconds',0)}
        response['video_progress']=detail.get('videos',[])
        folder=state_root()/'jobs'/ident
        raw=read_json(folder/'result.json',{})
        if not raw.get('ok'):raw=read_json(folder/'partial-result.json',{})
        data=raw.get('data',{});videos=data.get('videos',[])
        if (folder/'result.json').is_file():
            partials=read_json(folder/'partial-result.json',{}).get('data',{}).get('videos',[])
            by_video={v.get('video_id'):v for v in partials}
            for v in videos:
                if v.get('frames') and v.get('video_id') in by_video:
                    ranks={f['frame_id']:i for i,f in enumerate(by_video[v['video_id']].get('frames',[]))}
                    v['frames']=sorted(v['frames'],key=lambda f:ranks.get(f['frame_id'],len(ranks)))
                    v['frame_order']='publication order; requested_seconds retains source-time order'
        response['partial']=row['status']!='completed'
        response['video_count']=len(videos)
        response['available_frames']=sum(len(v.get('frames',[])) for v in videos)
        response['partial_failure']=data.get('partial_failure',False)
        def authorized(v):
            if not v.get('video_id'):return True
            item=self.catalog.get(v['video_id']);return bool(item and self.catalog.allowed(item))
        # Do not reveal per-video metadata after a local share is revoked.
        response['video_progress']=[v if authorized(v) else {'status':'revoked'} for v in response['video_progress']]
        if args.get('mode')=='compact':return response
        response['videos']=[({k:v[k] for k in ('video_id','title','status','error') if k in v}
                             if authorized(v) else {'status':'revoked'}) for v in videos]
        if not videos:return response
        index=args.get('video_index',0)
        if not 0<=index<len(videos):raise ValueError('video_index is outside this batch.')
        video=dict(videos[index])
        if not authorized(video):raise PermissionError('This result is no longer shared.')
        collection=args.get('collection','auto')
        field=('matches' if 'matches' in video else 'segments') if collection=='auto' else collection
        if field not in ('segments','matches','frames'):raise ValueError('Unknown result collection.')
        values=video.pop(field,[])
        if field=='matches':values=[v for v in values if authorized(v)]
        if 'transfers' in video:
            video['transfers']=[v for v in video['transfers'] if authorized(v)]
        if collection!='auto':
            for other in ('segments','matches','frames'):
                if other!=field:
                    response[other+'_count']=len(video.pop(other,[]))
        if not args.get('include_metadata',True):
            video={k:v for k,v in video.items() if k in ('video_id','title','status','error','evidence','acquisition')}
        offset=args.get('offset',0);limit=args.get('limit',100);page=values[offset:offset+limit]
        while len(json.dumps(page,ensure_ascii=False))>90000 and len(page)>1:page=page[:max(1,len(page)//2)]
        video[field]=page
        response.update({'result':video,'collection':field,'video_index':index,'offset':offset,'total_items':len(values),
                         'next_offset':offset+len(page) if offset+len(page)<len(values) else None,
                         'next_video_index':index+1 if index+1<len(videos) else None})
        return response

    def resume(self,ident):
        from .schema import BY_NAME, validate
        with self.lock:
            if self.closing:raise RuntimeError('Service is shutting down.')
            with self.catalog.connect() as c:
                row=c.execute('SELECT * FROM jobs WHERE id=?',(ident,)).fetchone()
                if not row:raise ValueError('Unknown job ID')
                if row['status'] in ('queued','running','completed'):
                    return {'job_id':ident,'status':row['status'],'changed':False,'next':'job_status'}
                if ident in self.stops:raise ValueError('The previous attempt is still stopping; retry shortly.')
                operation=row['operation'];args=json.loads(row['args'])
                if operation not in ('video_info','video_transcript','watch_video','get_video_frames','find_on_screen'):
                    raise ValueError('This job cannot be resumed.')
                validate(args,BY_NAME[operation]['inputSchema'])
                for source in args.get('sources') or ([args['source']] if 'source' in args else []):
                    self.catalog.resolve(source)
                n=c.execute("SELECT count(*) FROM jobs WHERE status IN ('queued','running')").fetchone()[0]
                if n>=config()['max_pending']:raise ValueError('Job queue is full.')
                c.execute("UPDATE jobs SET status='queued',message='Explicit resume; retained cache will be reused',updated=? WHERE id=?",(time.time(),ident))
            stop=threading.Event();self.stops[ident]=stop
            self.pool.submit(self._run,ident,operation,args,stop)
            return {'job_id':ident,'status':'queued','resumed':True,'next':'job_status'}

    def list_public(self,args):
        limit=args.get('limit',30);offset=args.get('offset',0)
        with self.catalog.connect() as c:
            rows=c.execute('SELECT id,operation,status,message,created,updated FROM jobs ORDER BY created DESC LIMIT ? OFFSET ?',(limit+1,offset)).fetchall()
        jobs=[]
        for row in rows[:limit]:
            item=dict(row);item['job_id']=item.pop('id')
            detail=self.tasks.summary(item['job_id'])
            item.update({k:detail[k] for k in ('task_id','revision','phase','elapsed_seconds','frames_ready','frames_total','poll_after_seconds') if k in detail})
            jobs.append(item)
        return {'jobs':jobs,'next_offset':offset+limit if len(rows)>limit else None}

    def list_local(self):
        return self.tasks.list_local()

    def close(self):
        with self.lock:
            self.closing=True
            ids=list(self.stops)
        for ident in ids:self.cancel(ident)
        self.pool.shutdown(wait=False,cancel_futures=True)
        self.acquisitions.close()


def text_result(data,is_error=False):
    return {'content':[{'type':'text','text':json.dumps(data,ensure_ascii=False,allow_nan=False)}],
            'structuredContent':data,'isError':is_error}


class Rpc:
    def __init__(self,jobs):
        self.jobs=jobs;self.catalog=jobs.catalog
        from .exports import Exports
        self.exports=Exports(self.catalog)
        self.export_origin=lambda:'' 

    def frames(self,args):
        from PIL import Image
        content=[]
        total=0
        for ident in args['frame_ids']:
            record=self.catalog.frame(ident)
            p=Path(record['path'])
            with Image.open(p) as image:
                image=image.convert('RGB')
                image.thumbnail((args.get('max_width',1600),args.get('max_width',1600)))
                for quality in (90,80,65,45):
                    out=io.BytesIO();image.save(out,format='JPEG',quality=quality)
                    data=out.getvalue()
                    if len(data)<600*1024:break
                if len(data)>600*1024:
                    image.thumbnail((1024,1024));out=io.BytesIO();image.save(out,format='JPEG',quality=60);data=out.getvalue()
                total+=len(data)*4//3
                if total>MAX_RESULT_BYTES-32768:raise ValueError('Too many large frames; request fewer per call.')
                actual=record.get('decoded_seconds')
                clock=f"; decoded source timestamp {actual:.6f} s" if isinstance(actual,(int,float)) else ''
                content.append({'type':'text','text':f"Frame {ident}; requested timestamp {record['at']:.6f} s{clock}; image {image.width} × {image.height}."})
                content.append({'type':'image','mimeType':'image/jpeg','data':base64.b64encode(data).decode()})
        return {'content':content,'isError':False}

    def call(self,name,args,origin=''):
        if name not in BY_NAME:raise ValueError('Unknown tool')
        validate(args,BY_NAME[name]['inputSchema'])
        if name in ('export_video_frames','get_export_links'):
            ident=self.exports.create(args['frame_ids'],task_id=args.get('task_id')) if name=='export_video_frames' else args['export_id']
            value=self.exports.describe(ident,origin or self.export_origin(),args.get('ttl_seconds',600))
            result=text_result(value)
            for item in value['files']:
                result['content'].append({'type':'resource_link','uri':item.get('download_url',item['uri']),
                    'name':item['name'],'mimeType':item['mime_type'],'size':item['bytes']})
            return result
        if name=='get_frame':return self.frames(args)
        if name=='list_video_jobs':return text_result(self.jobs.list_public(args))
        if name=='resume_job':return text_result(self.jobs.resume(args['job_id']))
        if name=='job_status':return text_result(self.jobs.status(args))
        if name=='cancel_job':return text_result(self.jobs.cancel(args['job_id']))
        if name=='search_video_library':return text_result(self.catalog.library(args.get('query',''),args.get('limit',20),args.get('offset',0)))
        # Reject path injection before creating a job; workers revalidate on use.
        sources=args.get('sources') or ([args['source']] if 'source' in args else [])
        for source in sources:self.catalog.resolve(source)
        return text_result(self.jobs.submit(name,args))

    def handle(self,message,origin=''):
        ident=message.get('id') if isinstance(message,dict) else None
        def error(code,text):return {'jsonrpc':'2.0','id':ident,'error':{'code':code,'message':text}}
        if not isinstance(message,dict) or message.get('jsonrpc')!='2.0':return error(-32600,'Invalid JSON-RPC request')
        method=message.get('method')
        if method is None:
            return None if ('result' in message or 'error' in message) else error(-32600,'Missing method')
        if not isinstance(method,str):return error(-32600,'Invalid method')
        if 'id' not in message:
            return None  # notifications, including initialized; job cancellation is explicit
        if not isinstance(ident,(str,int)) or isinstance(ident,bool):return error(-32600,'Invalid request ID')
        params=message.get('params',{})
        if not isinstance(params,dict):return error(-32602,'params must be an object')
        try:
            if method=='initialize':
                version=params.get('protocolVersion')
                result={'protocolVersion':version if version in PROTOCOLS else PROTOCOLS[0],
                    'capabilities':{'tools':{},'resources':{},'prompts':{}},
                    'serverInfo':{'name':'vsc-video-evidence','version':VERSION},'instructions':INSTRUCTIONS}
            elif method=='ping':result={}
            elif method=='tools/list':result={'tools':TOOLS}
            elif method=='tools/call':
                try:result=self.call(params.get('name'),params.get('arguments',{}),origin)
                except Exception as exc:result=text_result({'error':public_error(exc)},True)
            elif method=='resources/list':result={'resources':[]}
            elif method=='resources/templates/list':result={'resourceTemplates':[{'uriTemplate':'vsc://frame/{frame_id}',
                'name':'Video frame','description':'Previously extracted, permitted frame','mimeType':'image/jpeg'}]}
            elif method=='resources/read':
                uri=params.get('uri','')
                if uri.startswith('vsc://export/'):
                    parts=uri.removeprefix('vsc://export/').split('/')
                    if len(parts)!=2:return error(-32602,'Invalid resource')
                    return {'jsonrpc':'2.0','id':ident,'result':{'contents':[self.exports.resource(*parts)]}}
                if not uri.startswith('vsc://frame/'):return error(-32002,'Unknown resource')
                blocks=self.frames({'frame_ids':[uri.removeprefix('vsc://frame/')],'max_width':1600})['content']
                result={'contents':[{'uri':uri,'mimeType':'image/jpeg','blob':blocks[1]['data']}]}
            elif method=='prompts/list':result={'prompts':[{'name':'review-video','description':'Evidence-grounded technical video review',
                'arguments':[{'name':'source','description':'YouTube URL or shared video ID','required':True}]}]}
            elif method=='prompts/get':
                if params.get('name')!='review-video':return error(-32602,'Unknown prompt')
                source=(params.get('arguments') or {}).get('source','')
                self.catalog.resolve(source)
                result={'messages':[{'role':'user','content':{'type':'text','text':
                    'Review this video for my current request: '+source+'. '+INSTRUCTIONS}}]}
            else:return error(-32601,'Method not found')
            return {'jsonrpc':'2.0','id':ident,'result':result}
        except Exception as exc:return error(-32602,public_error(exc))


class AppServer(ThreadingHTTPServer):
    daemon_threads=True
    allow_reuse_address=False

    def __init__(self):
        self.token=secret('local_token',create=True)
        self.catalog=Catalog();self.jobs=Jobs(self.catalog);self.rpc=Rpc(self.jobs)
        self.bridge=None
        from .quick_connect import QuickConnection
        self.quick=QuickConnection(self.rpc)
        from .auto_reconnect import AutoReconnect
        self.auto_reconnect=AutoReconnect(self.quick)
        self.quick.on_ready=self.auto_reconnect.ready
        self.rpc.export_origin=lambda: self.quick.origin if self.quick.origin else (self.bridge.origin if self.bridge and self.bridge.status()['state']=='connected' else '')
        super().__init__(('127.0.0.1',0),Handler)
        self.port=self.server_address[1]
        self.jobs.broker_available=True;self.jobs.broker_port=self.port

    def admin(self,data):
        action=data.get('action')
        if action in ('export_plugin', 'plugin_exports'):
            from .plugin_exports import admin_action
            return admin_action(self, data)
        if action == 'helper_reconnect':
            return self.auto_reconnect.dispatch(data)
        if action == 'reconnect_disable':
            return self.auto_reconnect.disable_all()
        if action == 'check_connections':
            from .diagnostics import snapshot
            return snapshot(self, check_public=True)
        if action in ('helper_details','helper_pair'):
            from .autofill import admin_action
            return admin_action(self,data)
        if action=='jobs':return {'jobs':self.jobs.list_local()}
        if action=='acquire_ranges':return self.jobs.acquisitions.request(data)
        if action=='acquisition_status':return self.jobs.acquisitions.status(data['tickets'],data['owner'])
        if action=='release_ranges':self.jobs.acquisitions.release_owner(data['owner']);return {'ok':True}
        if action=='status':return {'build':BUILD,'port':self.port,'web':self.bridge.status() if self.bridge else {'state':'off'},'quick':self.quick.status(),'helper_pairing':getattr(self,'helper_pairing',{}),'connections':getattr(self,'connection_diagnostics',{}),'auto_reconnect':self.auto_reconnect.status()}
        if action=='quick_start':return self.quick.start()
        if action=='quick_stop':self.quick.stop();return {'ok':True}
        if action=='quick_pair':return self.quick.pairing()
        if action=='quick_revoke':
            from .exports import revoke_all
            revoke_all();self.auto_reconnect.disable_all();self.quick.revoke();return {'ok':True}
        if action=='revoke_exports':
            from .exports import revoke_all
            revoke_all();return {'ok':True}
        if action=='trim_cache':
            from .cache import prune_idle
            return prune_idle(self.catalog)
        if action=='clear_cache':
            from .cache import clear_derived
            with self.jobs.lock:
                if self.jobs.stops:raise ValueError('Finish or cancel MCP jobs before clearing derived cache.')
                return clear_derived(self.catalog)
        if action=='reload_bridge':
            if self.bridge:self.bridge.stop()
            self.bridge=None
            c=config()
            if c['web_enabled'] and c['worker_url']:
                from .relay import Relay
                self.bridge=Relay(c['worker_url'],secret('device_key'),self.rpc)
                self.bridge.start()
            return {'ok':True}
        if action=='shutdown':
            threading.Thread(target=self.shutdown,daemon=True).start()
            return {'ok':True}
        raise ValueError('Unknown local admin action')


class Handler(BaseHTTPRequestHandler):
    server_version='VSC'
    sys_version=''

    def setup(self):
        super().setup();self.connection.settimeout(15)

    def log_message(self,*args):pass # URLs/credentials do not belong in logs

    def send_data(self,status,data=None,headers=None):
        body=json.dumps(data,ensure_ascii=False,allow_nan=False).encode() if data is not None else b''
        self.send_response(status)
        self.send_header('Content-Type','application/json')
        self.send_header('Content-Length',str(len(body)))
        self.send_header('Cache-Control','no-store')
        self.send_header('X-Content-Type-Options','nosniff')
        for k,v in (headers or {}).items():self.send_header(k,v)
        self.end_headers()
        if body:
            try:self.wfile.write(body)
            except (BrokenPipeError,ConnectionResetError):pass

    def auth(self):
        expected={'127.0.0.1:'+str(self.server.port),'localhost:'+str(self.server.port)}
        if self.headers.get('Host','').lower() not in expected:
            self.send_data(403,{'error':'Invalid Host'});return False
        origin=self.headers.get('Origin')
        if origin and origin not in {'http://'+x for x in expected}:
            self.send_data(403,{'error':'Invalid Origin'});return False
        given=self.headers.get('Authorization','')
        if not secrets.compare_digest(given,'Bearer '+self.server.token):
            self.send_data(401,{'error':'Authentication required'},{'WWW-Authenticate':'Bearer'});return False
        return True

    def do_GET(self):
        if not self.auth():return
        if self.path=='/health':self.send_data(200,{'name':'vsc-video-evidence','build':BUILD,'pid':os.getpid()})
        else:self.send_data(405,{'error':'Use a JSON POST request'},{'Allow':'POST'})

    def do_DELETE(self):
        if self.auth():self.send_data(405,{'error':'Stateless MCP; no sessions to delete'},{'Allow':'POST'})

    def do_POST(self):
        if not self.auth():return
        if self.path not in ('/mcp','/admin'):self.send_data(404,{'error':'Not found'});return
        if self.headers.get('Content-Type','').split(';')[0]!='application/json':
            self.send_data(415,{'error':'application/json required'});return
        if self.headers.get('Transfer-Encoding'):
            self.send_data(400,{'error':'Chunked requests are not supported'});return
        try:size=int(self.headers.get('Content-Length','-1'))
        except ValueError:size=-1
        if not 0<size<=MAX_RPC_BYTES:self.send_data(413,{'error':'Invalid request size'});return
        protocol=self.headers.get('MCP-Protocol-Version')
        if protocol and protocol not in PROTOCOLS:self.send_data(400,{'error':'Unsupported MCP version'});return
        try:
            body=json.loads(self.rfile.read(size))
            if self.path=='/admin':
                if not isinstance(body,dict):raise ValueError('Expected object')
                response=self.server.admin(body)
            else:
                response=self.server.rpc.handle(body)
            self.send_data(202 if response is None else 200,response)
        except (ValueError,TypeError) as exc:self.send_data(400,{'error':public_error(exc)})
        except Exception as exc:self.send_data(500,{'error':public_error(exc)})


def main():
    server=AppServer()
    record=state_root()/'server.json'
    atomic_json(record,{'port':server.port,'pid':os.getpid(),'build':BUILD,'started':time.time()})
    server.admin({'action':'reload_bridge'})
    if config()['quick_enabled']:server.quick.start()
    try:server.serve_forever(poll_interval=.2)
    finally:
        server.quick.stop()
        if server.bridge:server.bridge.stop()
        server.jobs.close();server.server_close()
        if (read_json(record,{}) or {}).get('pid')==os.getpid():record.unlink(missing_ok=True)

if __name__=='__main__':main()
