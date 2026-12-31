"""Owner-only cache maintenance. Never removes registered originals or GUI outputs."""
from __future__ import annotations
from pathlib import Path
from .common import Catalog, state_root

CACHE_DIRS=('media','frames','indexes')


def managed_bytes():
    total=0
    for name in CACHE_DIRS:
        folder=state_root()/name
        if folder.is_symlink():continue
        for p in folder.rglob('*'):
            try:
                if p.is_file() and not p.is_symlink():total+=p.stat().st_size
            except OSError:pass
    return total


def clear_derived(catalog:Catalog):
    root=state_root().resolve()
    for name in CACHE_DIRS:
        if (root/name).is_symlink():
            raise RuntimeError('Refusing to clear a cache folder replaced by a symlink.')
    before=managed_bytes()
    # The service holds the Jobs lock and checks no active jobs exist.
    protected=set()
    with catalog.connect() as c:
        rows=c.execute('SELECT id,path,source,shared FROM media WHERE path!=?',('',)).fetchall()
        for row in rows:
            p=Path(row['path'])
            if row['source'].startswith('local:') or row['shared']>0:
                protected.add(p)
                # Protect sidecars too if an owner intentionally registered a
                # local original inside a directory otherwise used for cache.
                if p.parent.is_dir():
                    protected.update(q for q in p.parent.iterdir() if
                        q.suffix.lower() in {'.srt','.vtt','.json3'} and
                        (q.stem==p.stem or q.name.startswith(p.stem+'.')))
            elif p.is_relative_to(root/'media'):
                c.execute('UPDATE media SET path=? WHERE id=?',('',row['id']))
        c.execute('DELETE FROM frames')
        c.execute('DELETE FROM frame_details')
    for name in CACHE_DIRS:
        folder=root/name
        if not folder.exists():continue
        for p in sorted(folder.rglob('*'),key=lambda q:len(q.parts),reverse=True):
            if p in protected:continue
            if p.is_symlink() or p.is_file():p.unlink(missing_ok=True)
            elif p.is_dir():
                try:p.rmdir()
                except OSError:pass # retained original or sidecar underneath
        try:folder.rmdir()
        except OSError:pass
    return {'cleared_bytes':max(0,before-managed_bytes()),
            'preserved':'Original files, GUI outputs, captions, settings, secrets, and job history were not deleted.'}


def prune_idle(catalog: Catalog, days=None):
    """Remove only validated, stale managed intervals, never frames/task exports.

    Active source dependencies and explicitly shared/local paths are protected.
    Partial downloads without a completed manifest are not eligible here.
    """
    import json,time
    from .common import config,read_json,fingerprint
    cutoff=time.time()-86400*int(days or config()['cache_idle_days'])
    protected_paths=set();active=set()
    with catalog.connect() as c:
        for row in c.execute('SELECT id,path,source,shared FROM media'):
            if row['source'].startswith('local:') or row['shared']>0:
                active.add(row['id'])
                if row['path']:protected_paths.add(Path(row['path']).resolve())
        for row in c.execute("SELECT args FROM jobs WHERE status IN ('queued','running')"):
            args=json.loads(row['args'])
            for source in args.get('sources') or ([args['source']] if args.get('source') else []):
                try:active.add(catalog.resolve(source)['id'])
                except (ValueError,PermissionError):pass
    root=state_root()/'media';removed=0;files=0
    if root.is_symlink():raise ValueError('Managed cache root is a link.')
    for manifest in root.glob('*/sections/*.json'):
        if manifest.parent.parent.name in active or manifest.is_symlink() or manifest.parent.is_symlink():continue
        raw=read_json(manifest,{})
        if not isinstance(raw,dict) or raw.get('schema')!=1 or raw.get('last_used',raw.get('created',time.time()))>=cutoff:continue
        p=manifest.with_suffix('.mkv')
        try:
            if p.resolve() in protected_paths or p.is_symlink() or not p.is_file() or fingerprint(p)!=raw.get('fingerprint'):continue
            if not p.resolve().is_relative_to(root.resolve()):continue
            size=p.stat().st_size;p.unlink();manifest.unlink();removed+=size;files+=1
        except OSError:continue
    return {'cleared_bytes':removed,'intervals_removed':files,'preserved':'Active sources, originals, completed frames, task artifacts and exports.'}
