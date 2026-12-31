"""One-time, explicitly owner-initiated deployment. Never selects a paid plan."""
from __future__ import annotations
import json
import re
import secrets
import subprocess
import sys
import urllib.request
import urllib.error

from .common import APP_DIR, config, save_config, secret

API='https://api.cloudflare.com/client/v4'


class AccountChoiceRequired(ValueError):
    def __init__(self, accounts):
        self.accounts = [{'id': str(a.get('id', '')), 'name': str(a.get('name', 'Cloudflare account'))}
                         for a in accounts if isinstance(a, dict)]
        super().__init__('Select the intended Cloudflare account from the list, then run setup again.')



class Cloudflare:
    def __init__(self,token):
        token=token.strip()
        if not token or '\n' in token or '\r' in token:raise ValueError('Enter a Cloudflare API token in the private local field.')
        self.token=token
    def call(self,method,path,payload=None,raw=None,content_type=None,allow_missing=False):
        if not path.startswith('/accounts'):raise ValueError('Unsupported deployment route')
        data=raw if raw is not None else (json.dumps(payload).encode() if payload is not None else None)
        req=urllib.request.Request(API+path,data=data,method=method,headers={
            'Authorization':'Bearer '+self.token,'Content-Type':content_type or 'application/json','Accept':'application/json'})
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self,*args,**kwargs):return None
        try:
            with urllib.request.build_opener(NoRedirect()).open(req,timeout=40) as r:
                parsed=json.loads(r.read(4*1024*1024))
        except urllib.error.HTTPError as e:
            if allow_missing and e.code==404:return None
            try:details=json.loads(e.read(65536));codes=[str(x.get('code','')) for x in details.get('errors',[])]
            except Exception:codes=[]
            raise RuntimeError(f'Cloudflare HTTP {e.code}'+(' (code '+', '.join(codes)+')' if codes else '')+
                '. Check API permissions, Account ID, and the free-plan status in your Cloudflare dashboard.') from None
        except urllib.error.URLError:
            raise RuntimeError('Cannot reach Cloudflare. Check this PC’s network connection; no deployment was confirmed.') from None
        if not parsed.get('success',False):
            codes=', '.join(str(x.get('code','')) for x in parsed.get('errors',[]))
            raise RuntimeError('Cloudflare rejected the request'+(' (code '+codes+')' if codes else '')+'. No paid service was enabled.')
        return parsed.get('result')


def assert_free_subscriptions(value):
    """Fail closed for Workers subscriptions other than an explicitly free item."""
    if not isinstance(value,list):raise RuntimeError('Could not verify account billing. Deployment stopped.')
    for item in value:
        if not isinstance(item,dict):raise RuntimeError('Unrecognized billing response. Deployment stopped.')
        rate=item.get('rate_plan') or {}
        desc=' '.join(str(x) for x in (item.get('product'),item.get('name'),rate.get('id'),rate.get('public_name'))).lower()
        if not any(word in desc for word in ('worker','durable','bundled','unbound')):continue
        if item.get('state') in ('canceled','cancelled','expired'):continue
        # Free accounts usually have no Workers subscription. A reported Workers
        # subscription is only accepted when explicitly labelled free, zero-priced.
        price=item.get('price',0)
        if 'free' not in desc or price not in (0,0.0,'0','0.00',None):
            raise RuntimeError('This account has a paid or unverified Workers subscription. VSC refuses deployment to prevent usage charges. Use a Workers Free account.')


def multipart(metadata,script):
    boundary='vsc_'+secrets.token_hex(16)
    def part(name,content,ctype,filename=None):
        disp=f'Content-Disposition: form-data; name="{name}"'+(f'; filename="{filename}"' if filename else '')
        return (f'--{boundary}\r\n{disp}\r\nContent-Type: {ctype}\r\n\r\n'.encode()+content+b'\r\n')
    data=part('metadata',json.dumps(metadata).encode(),'application/json')
    data+=part('worker.mjs',script,'application/javascript+module','worker.mjs')
    data+=f'--{boundary}--\r\n'.encode()
    return data,'multipart/form-data; boundary='+boundary


def install_bridge_dependency(emit=lambda x:None):
    try:import websocket;return
    except ImportError:pass
    emit('Installing the small WebSocket client in VSC’s private Python environment…')
    result=subprocess.run([sys.executable,'-m','pip','install','--disable-pip-version-check','websocket-client>=1.8,<2'],
        stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,encoding='utf-8',errors='replace',timeout=240,
        creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
    if result.returncode:raise RuntimeError('WebSocket dependency could not be installed. Retry after checking the network. Existing VSC workflows are unchanged.')


def deploy(token,account_id='',confirmed_free=False,emit=lambda x:None,api_factory=Cloudflare,install=True):
    if not confirmed_free:raise ValueError('Confirm the account is on Workers Free before deploying.')
    cf=api_factory(token)
    account_id=account_id.strip() or config().get('cloudflare_account_id','')
    if not account_id:
        accounts=cf.call('GET','/accounts?per_page=50')
        if not isinstance(accounts,list) or not accounts:
            raise ValueError('No accessible Cloudflare account was returned. Check token permissions and account access.')
        page = 1
        batch = accounts
        while len(batch) == 50:
            page += 1
            if page > 20:
                raise ValueError('Many accounts are available. Enter the intended Account ID in the account field.')
            batch = cf.call('GET', f'/accounts?per_page=50&page={page}')
            if not isinstance(batch,list):raise RuntimeError('Could not read the complete account list.')
            accounts.extend(batch)
        if len(accounts)!=1:
            raise AccountChoiceRequired(accounts)
        account_id=accounts[0]['id']
        emit('Cloudflare account detected automatically.')
    if not re.fullmatch(r'[0-9a-fA-F]{32}',account_id):raise ValueError('Cloudflare Account ID must contain 32 hexadecimal characters.')
    prefix='/accounts/'+account_id
    emit('Verifying Workers Free billing (read-only)…')
    assert_free_subscriptions(cf.call('GET',prefix+'/subscriptions'))
    sub=cf.call('GET',prefix+'/workers/subdomain',allow_missing=True)
    subdomain=sub.get('subdomain') if isinstance(sub,dict) else ''
    if not subdomain:
        pending=config().get('workers_subdomain_pending') or ('vsc-'+secrets.token_hex(8))
        if not re.fullmatch(r'vsc-[0-9a-f]{16}',pending):
            raise ValueError('The saved subdomain request is invalid. No account subdomain was changed.')
        save_config({'workers_subdomain_pending':pending})
        emit('Creating this account’s free workers.dev subdomain automatically…')
        # Never rename an existing account subdomain. This is only reached when
        # the account reports no subdomain. Reuse the same name after a retry.
        cf.call('PUT',prefix+'/workers/subdomain',{'subdomain':pending})
        sub=cf.call('GET',prefix+'/workers/subdomain')
        subdomain=sub.get('subdomain') if isinstance(sub,dict) else ''
    if not subdomain or not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,62}',subdomain):
        raise RuntimeError('Cloudflare did not confirm a usable workers.dev subdomain. Complete any account onboarding in the browser, then retry.')
    c=config();name=c.get('worker_name')
    if not name:
        name='vsc-video-'+secrets.token_hex(6)
        # Save the identity first so a retry cannot create duplicate billable resources.
        save_config({'worker_name':name})
    if not re.fullmatch(r'vsc-video-[0-9a-f]{12}',name):raise ValueError('Unexpected saved Worker identity; refusing to overwrite another project.')
    origin=f'https://{name}.{subdomain}.workers.dev'
    if c.get('worker_url') and c['worker_url']!=origin:
        raise ValueError('This installation is already assigned to another Cloudflare account. Use that account or explicitly reset the bridge configuration first.')
    if install:install_bridge_dependency(emit)
    device_key=secret('device_key',create=True)
    settings=cf.call('GET',prefix+'/workers/scripts/'+name+'/settings',allow_missing=True)
    if settings is not None:
        tags=settings.get('tags',[]) if isinstance(settings,dict) else []
        if 'vsc-private-video-bridge' not in tags:
            raise RuntimeError('A Worker with this name exists but is not marked as this VSC bridge. Refusing to overwrite it.')
    metadata={'main_module':'worker.mjs','compatibility_date':'2026-10-01',
        'tags':['vsc-private-video-bridge'],
        'bindings':[{'name':'BRIDGE','type':'durable_object_namespace','class_name':'VscBridge'},
            {'name':'DEVICE_KEY','type':'secret_text','text':device_key},
            {'name':'PUBLIC_ORIGIN','type':'plain_text','text':origin}]}
    if settings is None:
        metadata['migrations']={'new_tag':'v1','new_sqlite_classes':['VscBridge']}
    script=(APP_DIR/'web_bridge'/'worker.mjs').read_bytes()
    raw,ctype=multipart(metadata,script)
    emit('Deploying the free Worker and SQLite Durable Object…')
    cf.call('PUT',prefix+'/workers/scripts/'+name,raw=raw,content_type=ctype)
    cf.call('POST',prefix+'/workers/scripts/'+name+'/subdomain',{'enabled':True,'previews_enabled':False})
    save_config({'worker_url':origin,'web_enabled':True,'cloudflare_account_id':account_id})
    emit('Bridge deployed. Connecting the PC; the Cloudflare API token was not saved.')
    return {'origin':origin,'mcp_url':origin+'/mcp','worker_name':name,'account_id':account_id}
