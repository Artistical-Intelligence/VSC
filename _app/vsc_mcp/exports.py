"""Explicit evidence export with expiring, resource-scoped download capabilities.

Only exported cached images/manifest/bundle can be read. No local paths from
clients. A signed URL works over the current Quick Tunnel; a new hostname needs
fresh links, not re-acquisition. Revoked sources and revoked exports fail closed.
"""
from __future__ import annotations
import base64
import hashlib
import hmac
import io
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import time
from urllib.parse import quote, urlsplit
import zipfile
from .common import Catalog, atomic_json, read_json, secret, state_root, fingerprint

MAX_EXPORT_BYTES=128*1024*1024
MAX_READ_BYTES=3*1024*1024


def epoch():return int(read_json(state_root()/'export-epoch.json',{}).get('epoch',0))


def revoke_all():atomic_json(state_root()/'export-epoch.json',{'epoch':epoch()+1})


class Exports:
    def __init__(self,catalog=None):
        self.catalog=catalog or Catalog()
        secret('export_key',create=True)  # Created before serving concurrent download requests.
        with self.catalog.connect() as c:
            c.execute('CREATE TABLE IF NOT EXISTS exports(id TEXT PRIMARY KEY, folder TEXT NOT NULL, manifest TEXT NOT NULL, created REAL NOT NULL, task_id TEXT, revoked INTEGER NOT NULL DEFAULT 0)')

    def create(self,frame_ids,*,task_id=None):
        from .tasks import Tasks
        frames=[];total=0
        for ident in dict.fromkeys(frame_ids):
            record=self.catalog.frame(ident);p=Path(record['path']);total+=p.stat().st_size
            if total>MAX_EXPORT_BYTES:raise ValueError('Export exceeds 128 MiB. Split the requested image set into smaller exports.')
            frames.append(record)
        if not frames:raise ValueError('Choose at least one cached frame.')
        tasks=Tasks(self.catalog);op=tasks.begin('l_'+secrets.token_hex(16),'frame_export',task_id=task_id,name='Frame export',origin='MCP',title=f'{len(frames)} source frames')
        ident='e_'+secrets.token_hex(16);folder=Path(op['folder'])/'exports'/ident;folder.mkdir(parents=True)
        tasks.update(op['id'],'running','Exporting cached images',phase='exporting')
        manifest={'schema':1,'export_id':ident,'task_id':op['task_id'],'created':time.time(),
                  'note':'Actual cached source frames. No regenerated illustration and no new source download.', 'frames':[]}
        try:
            for i,record in enumerate(frames):
                media=self.catalog.get(record['video_id']);source=Path(record['path'])
                name=f'{i+1:04d}_{record["id"]}.jpg';target=folder/name
                try:os.link(source,target)
                except OSError:shutil.copy2(source,target)
                manifest['frames'].append({'filename':name,'frame_id':record['id'],'video_id':record['video_id'],
                    'title':media.get('title'),'source_url':media['source'] if media['source'].startswith('https:') else None,
                    'requested_seconds':record['at'],'decoded_seconds':record.get('decoded_seconds'),
                    'width':record['width'],'height':record['height'],'crop':None,'resize':'As originally requested for the cached frame; export does not resize.',
                    'bytes':target.stat().st_size,'sha256':hashlib.sha256(target.read_bytes()).hexdigest()})
            atomic_json(folder/'manifest.json',manifest)
            with zipfile.ZipFile(folder/'frames.zip','w',compression=zipfile.ZIP_STORED) as archive:
                archive.write(folder/'manifest.json','manifest.json')
                for f in manifest['frames']:archive.write(folder/f['filename'],f['filename'])
            files=[]
            for p in sorted(folder.iterdir()):
                files.append({'name':p.name,'bytes':p.stat().st_size,'sha256':hashlib.sha256(p.read_bytes()).hexdigest(),
                              'mime_type':'application/zip' if p.suffix=='.zip' else 'application/json' if p.suffix=='.json' else 'image/jpeg'})
            record={'manifest':manifest,'files':files,'video_ids':sorted({f['video_id'] for f in manifest['frames']}),'operation_id':op['id']}
            with self.catalog.connect() as c:c.execute('INSERT INTO exports VALUES(?,?,?,?,?,0)',(ident,str(folder),json.dumps(record),time.time(),op['task_id']))
            tasks.update(op['id'],'completed','Export ready',phase='finished',frames_ready=len(frames),frames_total=len(frames))
            tasks.checkpoint(op['id'],{'export_id':ident,'files':files})
            return ident
        except Exception:
            tasks.update(op['id'],'failed','Export failed',phase='finished');raise

    def record(self,ident):
        if not re.fullmatch(r'e_[a-f0-9]{32}',str(ident)):raise ValueError('Invalid export ID.')
        with self.catalog.connect() as c:row=c.execute('SELECT * FROM exports WHERE id=?',(ident,)).fetchone()
        if not row or row['revoked']:raise PermissionError('Export unavailable or revoked.')
        data=json.loads(row['manifest'])
        for video_id in data['video_ids']:
            item=self.catalog.get(video_id)
            if not item or not self.catalog.allowed(item):raise PermissionError('An exported source is no longer shared.')
        return dict(row),data

    def file(self,ident,name):
        row,data=self.record(ident)
        item=next((x for x in data['files'] if x['name']==name),None)
        if not item:raise ValueError('Unknown export file.')
        folder=Path(row['folder']);p=folder/name
        if p.is_symlink() or folder.is_symlink() or not p.is_file() or p.resolve().parent!=folder.resolve():raise PermissionError('Export file changed location.')
        if p.stat().st_size!=item['bytes']:raise ValueError('Export file changed. Create a new export.')
        # Validate exact bytes once per fingerprint; range requests can then resume
        # without hashing the whole ZIP on every chunk.
        stamp=fingerprint(p);cached=getattr(self,'_verified',{})
        if cached.get(str(p))!=stamp:
            h=hashlib.sha256()
            with p.open('rb') as f:
                for block in iter(lambda:f.read(1024**2),b''):h.update(block)
            if h.hexdigest()!=item['sha256']:raise ValueError('Export bytes changed.')
            cached[str(p)]=stamp;self._verified=cached
        return p,item

    def signature(self,ident,name,expiry,origin):
        value=json.dumps([ident,name,int(expiry),origin,epoch()],separators=(',',':')).encode()
        return hmac.new(secret('export_key',create=True).encode(),value,hashlib.sha256).hexdigest()

    def link(self,ident,name,origin,ttl=600):
        u=urlsplit(origin)
        if u.scheme!='https' or not u.hostname or u.path not in ('','/') or u.username or u.password or u.query or u.fragment:raise ValueError('A verified HTTPS connection is needed for download links.')
        origin=origin.rstrip('/');expiry=int(time.time())+min(3600,max(60,int(ttl)))
        sig=self.signature(ident,name,expiry,origin)
        return origin+'/exports/'+ident+'/'+quote(name,safe='')+'?expires='+str(expiry)+'&signature='+sig

    def authorized_file(self,ident,name,expires,signature,origin):
        try:expires=int(expires)
        except (ValueError,TypeError):raise PermissionError('Invalid download capability.')
        if expires<int(time.time()) or expires>int(time.time())+3600:raise PermissionError('Download link expired; request fresh export links.')
        if not hmac.compare_digest(str(signature),self.signature(ident,name,expires,origin)):raise PermissionError('Invalid download capability.')
        return self.file(ident,name)

    def describe(self,ident,origin='',ttl=600):
        row,data=self.record(ident);files=[]
        for entry in data['files']:
            item=dict(entry);item['uri']='vsc://export/'+ident+'/'+item['name']
            if origin:item['download_url']=self.link(ident,item['name'],origin,ttl)
            files.append(item)
        return {'export_id':ident,'task_id':row['task_id'],'frame_count':len(data['manifest']['frames']),'files':files,
                'max_download_chunk_bytes':MAX_READ_BYTES if origin and urlsplit(origin).hostname.endswith('.workers.dev') else None,
                'download_expires_in':min(3600,max(60,int(ttl))) if origin else None,
                'transfer_note':('Download via the supplied expiring HTTPS link, then verify SHA-256. After a tunnel address changes, request fresh links. '
                  'A returned link is not proof the artifact environment retrieved it. Stable-bridge downloads larger than 3 MiB require Range chunks of at most 3 MiB; Quick Tunnel supports the complete bundle.' if origin else
                  'No active web origin on this call. Use resources/read from a supporting local client, or request links through the active browser MCP connection. A local path alone is not a transfer.')}

    def resource(self,ident,name):
        p,meta=self.file(ident,name)
        if p.stat().st_size>MAX_READ_BYTES:raise ValueError('Resource exceeds inline limit; retrieve the download_url or individual frame resources.')
        return {'uri':'vsc://export/'+ident+'/'+name,'mimeType':meta['mime_type'],'blob':base64.b64encode(p.read_bytes()).decode()}

    def range_payload(self,ident,name,expires,signature,origin,range_header=None):
        from .quick_connect import byte_range
        p,meta=self.authorized_file(ident,name,expires,signature,origin)
        a,b,partial=byte_range(range_header,p.stat().st_size)
        if b-a+1>MAX_READ_BYTES:raise ValueError('Use Range requests of at most 3 MiB for the stable bridge, or individual frame files.')
        with p.open('rb') as f:f.seek(a);raw=f.read(b-a+1)
        headers={'Content-Type':meta['mime_type'],'Content-Disposition':'attachment; filename="'+name+'"',
                 'ETag':'"sha256-'+meta['sha256']+'"','Accept-Ranges':'bytes','Cache-Control':'no-store'}
        if partial:headers['Content-Range']=f'bytes {a}-{b}/{meta["bytes"]}'
        return {'status':206 if partial else 200,'headers':headers,'body':base64.b64encode(raw).decode()}
