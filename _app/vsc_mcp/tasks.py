"""Persistent task organization and actual operation telemetry, shared by GUI and MCP.

Only locally configured directories are used. Model-supplied names are labels,
never paths. Existing state/jobs and user outputs are neither moved nor removed.
"""
from __future__ import annotations
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import time
from .common import APP_ROOT, Catalog, atomic_json, config, read_json, public_error

ACTIVE = {'queued','running','waiting','retrying'}


def ai_output_root() -> Path:
    value = config().get('ai_output_root')
    if value:return Path(value).expanduser().resolve()
    if os.environ.get('VSC_MCP_STATE'):
        return Path(os.environ['VSC_MCP_STATE']).expanduser().resolve().parent / 'AI output'
    return APP_ROOT / 'AI output'


def elapsed_text(seconds):
    seconds = max(0, int(float(seconds or 0)))
    h, rest = divmod(seconds, 3600); m, s = divmod(rest, 60)
    return f'{h:d}:{m:02d}:{s:02d}' if h else f'{m:02d}:{s:02d}'


def safe_label(value):
    from batch_support import safe_name
    return safe_name(str(value or 'Task'), 'Task', 60)


class Tasks:
    def __init__(self, catalog=None):
        self.catalog = catalog or Catalog()
        with self.catalog.connect() as c:
            c.executescript('''
            CREATE TABLE IF NOT EXISTS tasks(id TEXT PRIMARY KEY, name TEXT NOT NULL, folder TEXT NOT NULL,
              created REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS operations(id TEXT PRIMARY KEY, task_id TEXT NOT NULL, origin TEXT NOT NULL,
              kind TEXT NOT NULL, title TEXT NOT NULL, folder TEXT NOT NULL, status TEXT NOT NULL,
              created REAL NOT NULL, started REAL, ended REAL, updated REAL NOT NULL,
              revision INTEGER NOT NULL DEFAULT 0, data TEXT NOT NULL DEFAULT '{}');
            CREATE INDEX IF NOT EXISTS task_operations ON operations(task_id,created);
            CREATE TABLE IF NOT EXISTS job_videos(job_id TEXT NOT NULL, video_key TEXT NOT NULL,
              ordinal INTEGER NOT NULL, data TEXT NOT NULL, PRIMARY KEY(job_id,video_key));
            ''')

    def create(self, name='Task'):
        ident='t_'+secrets.token_hex(12); now=time.time()
        folder=ai_output_root()/'jobs'/(time.strftime('%Y%m%d-%H%M%S',time.localtime(now))+' '+safe_label(name)+' '+ident[-6:])
        folder.mkdir(parents=True,exist_ok=False)
        with self.catalog.connect() as c:
            c.execute('INSERT INTO tasks VALUES(?,?,?,?)',(ident,str(name or 'Task')[:200],str(folder),now))
        atomic_json(folder/'task.json',{'task_id':ident,'name':str(name or 'Task')[:200], 'created':now,'schema':1})
        return {'task_id':ident,'name':name,'folder':str(folder)}

    def task(self, ident):
        if not isinstance(ident,str) or not re.fullmatch(r't_[a-f0-9]{24}',ident):raise ValueError('Invalid task_id.')
        with self.catalog.connect() as c:r=c.execute('SELECT * FROM tasks WHERE id=?',(ident,)).fetchone()
        if not r:raise ValueError('Unknown task_id. Start a new task or use the ID returned by a previous operation.')
        return dict(r)

    def begin(self, ident, kind, *, task_id=None, name=None, origin='MCP', title=''):
        if not re.fullmatch(r'[jl]_[a-f0-9]{32}',ident):raise ValueError('Invalid operation identifier.')
        with self.catalog.connect() as c:old=c.execute('SELECT * FROM operations WHERE id=?',(ident,)).fetchone()
        if old:return dict(old)
        task=self.task(task_id) if task_id else self.create(name or title or kind.replace('_',' ').title())
        tid=task.get('task_id') or task['id']
        folder=Path(task['folder'])/'operations'/(safe_label(kind)+' '+ident[-8:])
        folder.mkdir(parents=True,exist_ok=True);now=time.time()
        with self.catalog.connect() as c:
            c.execute('INSERT INTO operations(id,task_id,origin,kind,title,folder,status,created,updated) VALUES(?,?,?,?,?,?,?,?,?)',
                      (ident,tid,origin,kind,str(title or kind.replace('_',' ').title())[:300],str(folder),'queued',now,now))
        self.checkpoint(ident)
        return self.get(ident)

    def get(self, ident):
        with self.catalog.connect() as c:r=c.execute('SELECT * FROM operations WHERE id=?',(ident,)).fetchone()
        if not r:return None
        r=dict(r);r['data']=json.loads(r['data']);return r

    def update(self, ident, status=None, message=None, **fields):
        now=time.time()
        with self.catalog.connect() as c:
            c.execute('BEGIN IMMEDIATE')
            old=c.execute('SELECT * FROM operations WHERE id=?',(ident,)).fetchone()
            if not old:return
            data=json.loads(old['data']); phase=fields.pop('phase',None)
            unchanged=(status is None or status==old['status']) and (message is None or str(message)[:500]==data.get('message')) and (not phase or phase==data.get('phase')) and all(v is None or data.get(k)==v for k,v in fields.items())
            if unchanged:return
            if message is not None:data['message']=str(message)[:500]
            if phase and phase!=data.get('phase'):
                previous=data.get('phase');began=data.get('phase_started')
                if previous and began:
                    durations=data.setdefault('phase_seconds',{})
                    durations[previous]=durations.get(previous,0)+max(0,now-began)
                data['phase']=phase;data['phase_started']=now
            # These are measurements, never estimates disguised as completed work.
            for k,v in fields.items():
                if v is not None:
                    if k=='first_frame_seconds' and data.get(k) is not None:data[k]=min(data[k],v)
                    else:data[k]=v
            started=old['started'];ended=old['ended'];status=status or old['status']
            if status in ACTIVE and status!='queued' and started is None:started=now
            if status in ACTIVE:ended=None
            elif ended is None:
                ended=now
                if data.get('phase_started') and data.get('phase'):
                    d=data.setdefault('phase_seconds',{});p=data['phase']
                    d[p]=d.get(p,0)+max(0,now-data.pop('phase_started'))
            c.execute('UPDATE operations SET status=?,started=?,ended=?,updated=?,revision=revision+1,data=? WHERE id=?',
                      (status,started,ended,now,json.dumps(data,ensure_ascii=False,allow_nan=False),ident))

    def video(self, ident, key, ordinal, **updates):
        now=time.time()
        with self.catalog.connect() as c:
            c.execute('BEGIN IMMEDIATE')
            row=c.execute('SELECT data FROM job_videos WHERE job_id=? AND video_key=?',(ident,key)).fetchone()
            data=json.loads(row[0]) if row else {'started':now,'video_key':key,'ordinal':ordinal}
            meaningful={k:v for k,v in updates.items() if v is not None}
            if row and all(data.get(k)==v for k,v in meaningful.items()):return data
            data.update(meaningful);data['updated']=now
            if data.get('status') in ('completed','failed','cancelled','unavailable') and not data.get('ended'):data['ended']=now
            c.execute('INSERT OR REPLACE INTO job_videos VALUES(?,?,?,?)',(ident,key,ordinal,json.dumps(data,ensure_ascii=False)))
            c.execute('UPDATE operations SET updated=?,revision=revision+1 WHERE id=?',(now,ident))
        return data

    def videos(self, ident):
        with self.catalog.connect() as c:rows=c.execute('SELECT data FROM job_videos WHERE job_id=? ORDER BY ordinal,video_key',(ident,)).fetchall()
        return [json.loads(r[0]) for r in rows]

    def summary(self, ident, local=False):
        row=self.get(ident)
        if not row:return {}
        now=time.time();data=dict(row['data']);start=row['started']
        result={k:row[k] for k in ('task_id','origin','kind','title','status','created','started','ended','revision')}
        result.update(data);result['job_id']=ident
        result['queue_seconds']=max(0,(start or row['ended'] or now)-row['created'])
        result['elapsed_seconds']=max(0,(row['ended'] or now)-(start or row['created']))
        result['phase_elapsed_seconds']=max(0,now-data['phase_started']) if data.get('phase_started') and row['status'] in ACTIVE else 0
        result['poll_after_seconds']=2 if data.get('frames_ready',0) and row['status'] in ACTIVE else (4 if row['status'] in ACTIVE else 0)
        result['videos']=self.videos(ident)
        for video in result['videos']:
            video['elapsed_seconds']=max(0,(video.get('ended') or now)-video.get('started',now))
        if local:
            result['folder']=row['folder'];result['task_folder']=self.task(row['task_id'])['folder']
        return result

    def checkpoint(self, ident, result=None):
        row=self.get(ident)
        if not row:return
        folder=Path(row['folder']);folder.mkdir(parents=True,exist_ok=True)
        summary=self.summary(ident)
        # Do not turn task files into a credential store.
        atomic_json(folder/'operation.json',summary)
        if result is not None:atomic_json(folder/'result.json',result)

    def materialize_frames(self,ident,frames):
        row=self.get(ident)
        if not row:return
        dest=Path(row['folder'])/'frames';dest.mkdir(exist_ok=True)
        manifest=[]
        for frame in frames:
            try:
                record=self.catalog.frame(frame['frame_id']);source=Path(record['path'])
                name=frame['frame_id']+'.jpg';target=dest/name
                if not target.exists():
                    try:os.link(source,target)
                    except OSError:shutil.copy2(source,target)
                manifest.append({**frame,'filename':name})
            except (ValueError,PermissionError,FileNotFoundError):continue
        atomic_json(dest/'manifest.json',{'frames':manifest,'schema':1})

    def list_local(self, limit=200):
        with self.catalog.connect() as c:rows=c.execute('SELECT id FROM operations ORDER BY created DESC LIMIT ?',(limit,)).fetchall()
        return [self.summary(r[0],True) for r in rows]


class LocalOperation:
    """Recorder for normal desktop work; never grants MCP access to a local file."""
    def __init__(self,kind,title,task_id=None,name=None):
        self.store=Tasks();self.id='l_'+secrets.token_hex(16)
        self.record=self.store.begin(self.id,kind,task_id=task_id,name=name,origin='Local',title=title)
        self.folder=Path(self.record['folder']);self._last=0
    def update(self,message='',**fields):
        self.store.update(self.id,'running',message,**fields)
    def finish(self,status='completed',result=None,message=''):
        self.store.update(self.id,status,message,phase='finished')
        self.store.checkpoint(self.id,result)
