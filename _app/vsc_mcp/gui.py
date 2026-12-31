"""Connection setup plus shared AI job/library views."""
from __future__ import annotations
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import ttk, filedialog, messagebox
import webbrowser

from . import client
from .providers import PROVIDERS, CONNECTION_OPTIONS
from .common import APP_DIR, Catalog, config, save_config, public_error, secret, state_root


class ConnectionPage:
    def __init__(self,app,scroller_class):
        self.app=app;self.events=queue.Queue();self.busy=False;self.closed=False;self._pending_token="";self._accounts={}
        self.catalog=Catalog();self.status=tk.StringVar(value='Local service: checking…')
        self.detail=tk.StringVar(value='Choose a connection. Use the helper to fill its setup form.')
        self.web=tk.StringVar(value='Web bridge: not enabled')
        self.quick_status=tk.StringVar(value='Browser connection: off')
        self.reconnect_status=tk.StringVar(value='Auto-reconnect: enable in the browser helper after connecting once.')
        self.quick_url=tk.StringVar();self.quick_pair=tk.StringVar();self._quick_requested=False
        self.provider=tk.StringVar(value=config().get('browser_provider','ChatGPT'))
        if self.provider.get() not in PROVIDERS:self.provider.set('ChatGPT')
        self.pair=tk.StringVar(value='');self.endpoint=tk.StringVar(value=(config()['worker_url']+'/mcp') if config()['worker_url'] else '')
        strip=app.navbar; self.strip=strip
        setup=ttk.Button(strip,text='AI connection setup',command=self.show)
        setup.grid(row=1,column=6,sticky='e',padx=(6,0))
        app.add_tooltip(setup, 'Optional. Connect an assistant to VSC and review its permissions. You can make files and search videos without connecting an account.')
        holder=ttk.Frame(app.notebook);app.notebook.add(holder,text='AI connection setup')
        self.holder=holder
        scroll=scroller_class(holder);scroll.pack(fill='both',expand=True);root=scroll.content
        root.columnconfigure(0,weight=1)
        def reflow(event):
            def walk(widget):
                for child in widget.winfo_children():
                    if isinstance(child,ttk.Label) and str(child.cget('wraplength')) not in ('','0'):
                        child.configure(wraplength=max(240,event.width-105))
                    walk(child)
            walk(root)
        root.bind('<Configure>',reflow,add='+')
        self.build_plugin_exports(root,0)
        self.build_helper(root,1)
        self.routes=ttk.Notebook(root);self.routes.grid(row=2,column=0,sticky='nsew',padx=12,pady=7)
        self.route_frames=[]
        for title in ('Local MCP · desktop', 'Quick Tunnel · temporary', 'Cloudflare Stable · account'):
            frame=ttk.Frame(self.routes);frame.columnconfigure(0,weight=1)
            self.route_frames.append(frame);self.routes.add(frame,text=title)
        self.build_local(self.route_frames[0],0)
        self.build_quick(self.route_frames[1],0)
        self.build_web(self.route_frames[2],0)
        self.routes.select(self.route_frames[1])
        self.routes.bind('<<NotebookTabChanged>>',lambda e:self.refresh() if hasattr(self,'provider_status') else None)
        state=ttk.LabelFrame(root,text='Connection status',padding=10)
        state.grid(row=3,column=0,sticky='ew',padx=12,pady=7);state.columnconfigure(0,weight=1)
        ttk.Label(state,textvariable=self.status).grid(row=0,column=0,sticky='w')
        self.provider_status={p:tk.StringVar(value=p+': not checked') for p in PROVIDERS}
        for i,p in enumerate(PROVIDERS,1):
            ttk.Label(state,textvariable=self.provider_status[p],wraplength=760).grid(row=i,column=0,sticky='w',pady=2)
        ttk.Button(state,text='Check connections',command=self.check_connections).grid(row=0,column=1,rowspan=2,padx=8)
        ttk.Label(root,textvariable=self.detail,wraplength=850).grid(row=4,column=0,sticky='we',padx=12,pady=8)
        self.jobs_holder=ttk.Frame(app.ai_sections);self.jobs_holder.columnconfigure(0,weight=1);self.jobs_holder.rowconfigure(0,weight=1)
        app.ai_sections.add(self.jobs_holder,text='Jobs');self.build_jobs(self.jobs_holder,0)
        self.library_holder=ttk.Frame(app.ai_sections)
        app.ai_sections.add(self.library_holder,text='Shared media')
        shared_scroll=scroller_class(self.library_holder);shared_scroll.pack(fill='both',expand=True)
        shared_scroll.content.columnconfigure(0,weight=1)
        self.build_library(shared_scroll.content,0);self.build_permissions(shared_scroll.content,1)
        self.app.after(150,self.pump)
        client.export_configuration(APP_DIR/'ai-connection')
        if config()['autostart']:self.background(lambda:client.ensure_running(),lambda _:self.refresh(),quiet=True)
        else:self.status.set('Local service: off')
        self.refresh_library();self.app.after(2500,self.periodic)

    def show(self):
        self.app.notebook.select(self.holder)
        for name in ('step1_nav','step2_nav','step3_nav','step4_nav'):
            getattr(self.app,name).configure(state='normal')
        self.refresh();self.refresh_library()

    def group(self,root,text,row):
        f=ttk.LabelFrame(root,text=text,padding=10);f.grid(row=row,column=0,sticky='nsew',padx=12,pady=7);f.columnconfigure(0,weight=1);return f

    def build_quick(self,root,row):
        f=self.group(root,'Quick Tunnel',row)
        ttk.Label(f,text='Browser ChatGPT and Claude. Free, no account. Address may change after restart.',wraplength=900).grid(row=0,column=0,columnspan=3,sticky='w')
        bar=ttk.Frame(f);bar.grid(row=1,column=0,columnspan=3,sticky='w',pady=8)
        ttk.Button(bar,text='Connect Quick Tunnel',command=self.start_quick).pack(side='left')
        ttk.Button(bar,text='Stop browser sharing',command=self.stop_quick).pack(side='left',padx=5)
        ttk.Button(bar,text='Revoke access',command=self.revoke_quick).pack(side='left',padx=5)
        self.quick_auto=tk.BooleanVar(value=config()['quick_enabled'])
        ttk.Checkbutton(f,text='Start this connection when VSC starts',variable=self.quick_auto,
                        command=lambda:save_config({'quick_enabled':self.quick_auto.get()})).grid(row=2,column=0,columnspan=3,sticky='w')
        ttk.Label(f,textvariable=self.quick_status,wraplength=900).grid(row=3,column=0,columnspan=3,sticky='w',pady=7)
        ttk.Label(f,text='Server URL:').grid(row=4,column=0,sticky='w')
        ttk.Entry(f,textvariable=self.quick_url,state='readonly',width=52).grid(row=4,column=1,sticky='we',padx=6)
        ttk.Button(f,text='Copy server URL',command=lambda:self.copy(self.quick_url.get())).grid(row=4,column=2)
        ttk.Label(f,text='Pairing code:').grid(row=5,column=0,sticky='w')
        ttk.Entry(f,textvariable=self.quick_pair,state='readonly',width=52).grid(row=5,column=1,sticky='we',padx=6,pady=5)
        ttk.Button(f,text='Copy pairing code',command=self.copy_quick_pair).grid(row=5,column=2)
        links=ttk.Frame(f);links.grid(row=6,column=0,columnspan=2,sticky='w')
        ttk.Button(links,text='Connect ChatGPT',command=lambda:self.open_provider('quick','ChatGPT')).pack(side='left')
        ttk.Button(links,text='Connect Claude',command=lambda:self.open_provider('quick','Claude')).pack(side='left',padx=5)
        ttk.Button(f,text='New pairing code',command=self.new_quick_pair).grid(row=6,column=2)
        ttk.Label(f,text='Open a service → use the helper → submit → approve. Keep VSC running.',wraplength=900).grid(row=7,column=0,columnspan=3,sticky='w',pady=(8,0))
        f.columnconfigure(1,weight=1)
        self.manual_buttons(f,8,'quick')
        ttk.Label(f,textvariable=self.reconnect_status,wraplength=900).grid(row=9,column=0,columnspan=3,sticky='w',pady=(8,0))
        ttk.Button(f,text='Stop automatic reconnect',command=lambda:self.background(
            lambda:client.request('/admin',{'action':'reconnect_disable'}),lambda _:self.refresh())).grid(row=10,column=0,columnspan=3,sticky='w',pady=4)

    def start_quick(self):
        self._quick_requested=False
        save_config({'quick_enabled':True});self.quick_auto.set(True)
        def work():client.ensure_running();return client.request('/admin',{'action':'quick_start'})
        self.background(work,lambda _:self.refresh())

    def stop_quick(self):
        self._quick_requested=False;self.quick_pair.set('');self.quick_url.set('')
        self.quick_auto.set(False);save_config({'quick_enabled':False})
        self.background(lambda:client.request('/admin',{'action':'quick_stop'},timeout=20) if client.alive() else None,
                        lambda _:self.detail.set('Browser access stopped. Local evidence jobs are not cancelled.'))

    def new_quick_pair(self):
        def done(value):
            code=value['code'];self.quick_pair.set(code)
            self.detail.set('Pairing code is ready for one approval. Copy it only into the VSC approval page opened by your selected assistant.')
            self.app.after(value['expires_in']*1000,lambda:self.quick_pair.set('') if self.quick_pair.get()==code else None)
        self.background(lambda:client.request('/admin',{'action':'quick_pair'}),done)

    def copy_quick_pair(self):
        if self.quick_pair.get():self.copy(self.quick_pair.get())
        else:self.new_quick_pair()

    def open_quick_chatgpt(self):
        self.open_provider('quick','ChatGPT')

    def open_provider(self, route, provider):
        if provider not in PROVIDERS:return
        endpoint={'quick':self.quick_url,'stable':self.endpoint}[route].get()
        if not endpoint:
            self.detail.set('Start and verify this connection first.');return
        self.provider.set(provider);save_config({'browser_provider':provider})
        def work():
            if route=='stable':
                from .relay import pairing_code
                code,ttl=pairing_code(config()['worker_url'],secret('device_key'))
                return {'code':code,'expires_in':ttl}
            return client.request('/admin',{'action':route+'_pair'})
        def done(value):
            code=value['code'];var={'quick':self.quick_pair,'stable':self.pair}[route]
            var.set(code);self.copy(endpoint);webbrowser.open(PROVIDERS[provider]['url'])
            self.detail.set(provider+': URL copied. Use the helper to fill the form.')
            # Manual instructions open only when explicitly requested.
            self.app.after(value['expires_in']*1000,lambda:var.set('') if var.get()==code else None)
        self.background(work,done)

    def revoke_quick(self):
        self.quick_pair.set('')
        self.background(lambda:client.request('/admin',{'action':'quick_revoke'}),
                        lambda _:self.detail.set('All quick-connection grants revoked. New pairing approval is required.'))

    def build_local(self,root,row):
        f=self.group(root,'Local MCP',row)
        ttk.Label(f,text='Desktop/CLI clients only. No tunnel; not for ordinary browser chats.',wraplength=820).grid(row=0,column=0,sticky='w')
        bar=ttk.Frame(f);bar.grid(row=1,column=0,sticky='w',pady=8)
        for text,action in [('Start service',lambda:self.background(client.ensure_running,lambda _:self.refresh())),
                            ('Stop service',self.stop),('Connect local apps',self.connect_local),('Export settings',self.export)]:
            ttk.Button(bar,text=text,command=action).pack(side='left',padx=(0,6))
        self.auto=tk.BooleanVar(value=config()['autostart'])
        ttk.Checkbutton(f,text='Start service with VSC',variable=self.auto,
                        command=lambda:save_config({'autostart':self.auto.get()})).grid(row=2,column=0,sticky='w')
        ttk.Label(f,text='Restart your AI app after setup.',wraplength=820).grid(row=3,column=0,sticky='w',pady=5)

    def build_permissions(self,root,row):
        f=self.group(root,'Processing permissions',row);c=config()
        self.download=tk.BooleanVar(value=c['allow_url_downloads']);self.reuse=tk.BooleanVar(value=c['share_output_library'])
        self.asr=tk.BooleanVar(value=c['transcription_enabled'])
        for i,(text,var,fn) in enumerate([
            ('Allow requested video downloads',self.download,lambda:save_config({'allow_url_downloads':self.download.get()})),
            ('Reuse approved output folders',self.reuse,self.reuse_changed),
            ('Allow requested Whisper transcription',self.asr,lambda:save_config({'transcription_enabled':self.asr.get()}))]):
            ttk.Checkbutton(f,text=text,variable=var,command=fn).grid(row=i,column=0,sticky='w',pady=4)

    def refresh_local_jobs(self):
        # All persistent desktop and MCP operations use the same task registry.
        from .tasks import Tasks
        self.render_jobs(Tasks(self.catalog).list_local())

    def check_connections(self):
        def work():
            client.ensure_running()
            return client.request('/admin',{'action':'check_connections'},timeout=30)
        def done(result):
            route='stable' if self.routes.index(self.routes.select())==2 else 'quick'
            data=result.get('routes',{}).get(route,{})
            for provider,var in self.provider_status.items():
                var.set(provider+': '+data.get('services',{}).get(provider,{}).get('summary','Not checked'))
            if data.get('reachable') is False:self.detail.set(data.get('error','Endpoint unreachable.'))
            elif data.get('reachable'):self.detail.set('Endpoint reached. Service status reflects actual authenticated requests.')
            else:self.detail.set('Start a browser connection to test its endpoint.')
        self.background(work,done)

    def manual_buttons(self,frame,row,route):
        bar=ttk.Frame(frame);bar.grid(row=row,column=0,columnspan=3,sticky='w',pady=(8,0))
        ttk.Button(bar,text='Manual setup: ChatGPT',command=lambda:self.manual_setup(route,'ChatGPT')).pack(side='left')
        ttk.Button(bar,text='Manual setup: Claude',command=lambda:self.manual_setup(route,'Claude')).pack(side='left',padx=5)

    def manual_setup(self,route,provider):
        existing=getattr(self,'_manual_window',None)
        if existing and existing.winfo_exists():existing.destroy()
        win=tk.Toplevel(self.app);self._manual_window=win
        win.title('Connect Video Screenshot Compiler — '+provider);win.geometry('720x650');win.minsize(560,560)
        frame=ttk.Frame(win,padding=18);frame.pack(fill='both',expand=True);frame.columnconfigure(1,weight=1)
        def rewrap(event):
            for child in frame.winfo_children():
                if isinstance(child,ttk.Label) and str(child.cget('wraplength')) not in ('','0'):
                    child.configure(wraplength=max(320,event.width-45))
        frame.bind('<Configure>',rewrap)
        ttk.Label(frame,text=provider+' connection — match these fields',font=('Segoe UI',13,'bold')).grid(row=0,column=0,columnspan=3,sticky='w',pady=(0,12))
        name=tk.StringVar(value='Video Screenshot Compiler')
        url=self.quick_url if route=='quick' else self.endpoint
        pairing=self.quick_pair if route=='quick' else self.pair
        rows=[('Name',name),('Server URL' if provider=='ChatGPT' else 'MCP server URL',url)]
        for i,(label,var) in enumerate(rows,1):
            ttk.Label(frame,text=label).grid(row=i,column=0,sticky='w',padx=(0,8),pady=5)
            ttk.Entry(frame,textvariable=var,state='readonly').grid(row=i,column=1,sticky='ew')
            ttk.Button(frame,text='Copy',command=lambda v=var:self.copy(v.get())).grid(row=i,column=2,padx=(7,0))
        ttk.Button(frame,text='Open '+provider+' connection page',command=lambda:webbrowser.open(PROVIDERS[provider]['url'])).grid(row=3,column=0,columnspan=3,sticky='w',pady=10)
        if provider=='ChatGPT':
            steps=('1. In Plugins, click + → Add custom MCP server.\n'
                   '2. Name: use the value above. Description and icon can be left blank.\n'
                   '3. Connection: select Server URL, NOT Tunnel. Paste the address into Server URL.\n'
                   '4. Authentication: OAuth. Leave Advanced OAuth settings on discovery.\n'
                   '5. Check I understand and want to continue. Click Create as a plugin.\n'
                   '6. On the VSC page that opens, enter the pairing code below and click Approve this connection.')
        else:
            steps=('1. Click Open Claude connection page. Add custom connector opens directly.\n'
                   '2. In Add custom connector, fill Name and MCP server URL using the values above. Click Continue.\n'
                   '3. Review detected authentication. If shown, choose Sign in now; under OAuth client choose Register automatically.\n'
                   '4. Click Continue or Add as shown. Click Connect beside VSC if Claude asks you to connect afterward.\n'
                   '5. On the VSC approval page, use the pairing code below, then Approve this connection.')
        ttk.Label(frame,text=steps,wraplength=670,justify='left').grid(row=4,column=0,columnspan=3,sticky='ew',pady=8)
        ttk.Separator(frame).grid(row=5,column=0,columnspan=3,sticky='ew',pady=10)
        ttk.Label(frame,text='Later: One-time pairing code (VSC approval page only)',wraplength=670,font=('Segoe UI',10,'bold')).grid(row=6,column=0,columnspan=3,sticky='w')
        ttk.Entry(frame,textvariable=pairing,state='readonly').grid(row=7,column=0,columnspan=2,sticky='ew',pady=6)
        ttk.Button(frame,text='Copy code',command=lambda:self.copy(pairing.get()) if pairing.get() else self.detail.set('Generate a pairing code first.')).grid(row=7,column=2,padx=7)
        ttk.Button(frame,text='New pairing code',command=self.new_quick_pair if route=='quick' else self.pairing).grid(row=8,column=0,sticky='w')
        ttk.Label(frame,text='The code expires and is used once. A blank code is not the server address. The autofill extension can obtain a fresh code on the approval page. Fill each assistant separately.',wraplength=670).grid(row=9,column=0,columnspan=3,sticky='ew',pady=8)
        ttk.Label(frame,text='After approval, enable VSC in a conversation and ask it to run search_video_library. A filled form alone is not a verified connection.',wraplength=670).grid(row=10,column=0,columnspan=3,sticky='ew',pady=6)
        ttk.Button(frame,text='Close guide',command=win.destroy).grid(row=11,column=2,sticky='e',pady=6)

    def build_plugin_exports(self,root,row):
        f=self.group(root,'Plugin ZIP setup · browser ChatGPT / Claude',row)
        ttk.Label(f,text='Start a connection below → create ZIP → upload → authorize.',wraplength=820).grid(row=0,column=0,sticky='w')
        top=ttk.Frame(f);top.grid(row=1,column=0,sticky='w',pady=(7,0))
        ttk.Label(top,text='Connection:').pack(side='left')
        self.plugin_route=tk.StringVar(value='Quick Tunnel')
        ttk.Combobox(top,textvariable=self.plugin_route,values=('Quick Tunnel','Cloudflare Stable'),state='readonly',width=20).pack(side='left',padx=6)
        bar=ttk.Frame(f);bar.grid(row=2,column=0,sticky='w',pady=7)
        ttk.Button(bar,text='Create ChatGPT ZIP',command=lambda:self.create_plugin_zip('ChatGPT')).pack(side='left')
        ttk.Button(bar,text='Create Claude ZIP',command=lambda:self.create_plugin_zip('Claude')).pack(side='left',padx=6)
        ttk.Button(bar,text='Open ZIP folder',command=self.open_plugin_folder).pack(side='left')
        self.plugin_status=tk.StringVar(value='Existing setup options stay available. No extension is needed to create a ZIP.')
        ttk.Label(f,textvariable=self.plugin_status,wraplength=820).grid(row=3,column=0,sticky='w')

    def open_plugin_folder(self):
        from .plugin_exports import output_folder
        folder=output_folder();folder.mkdir(parents=True,exist_ok=True);self.open_path(folder)

    def create_plugin_zip(self,provider):
        route='stable' if self.plugin_route.get()=='Cloudflare Stable' else 'quick'
        def work():
            client.ensure_running()
            return client.request('/admin',{'action':'export_plugin','provider':provider,'route':route},timeout=35)
        def done(result):
            self.plugin_status.set(provider+' ZIP '+result['version']+' ready. Upload it, then authorize VSC.')
            self.show_plugin_export(result)
        self.background(work,done)

    def show_plugin_export(self,result):
        # Exporting a file does not install a plugin or modify existing provider connections.
        win=tk.Toplevel(self.app);win.title(result['provider']+' plugin ZIP');win.geometry('720x300');win.minsize(580,280)
        f=ttk.Frame(win,padding=18);f.pack(fill='both',expand=True);f.columnconfigure(0,weight=1)
        ttk.Label(f,text=result['provider']+' ZIP ready · '+result['version'],font=('Segoe UI',12,'bold')).grid(row=0,column=0,sticky='w',pady=(0,8))
        win.zip_path=tk.StringVar(value=result['path'])
        ttk.Entry(f,textvariable=win.zip_path,state='readonly').grid(row=1,column=0,sticky='ew')
        bar=ttk.Frame(f);bar.grid(row=2,column=0,sticky='w',pady=10)
        ttk.Button(bar,text='Open folder',command=lambda:self.open_path(Path(result['folder']))).pack(side='left')
        ttk.Button(bar,text='Copy ZIP path',command=lambda:self.copy(result['path'])).pack(side='left',padx=6)
        ttk.Button(bar,text='Open '+result['provider']+' Plugins',command=lambda:webbrowser.open(result['upload_url'])).pack(side='left')
        steps=('ChatGPT: Add → upload this ZIP → authorize VSC.' if result['provider']=='ChatGPT' else
               'Claude: Plugins → upload a plugin → select this ZIP → authorize VSC.')
        ttk.Label(f,text=steps,wraplength=660).grid(row=3,column=0,sticky='w',pady=4)
        ttk.Label(f,text='Keep VSC running. If the tunnel address changes, create a new ZIP.\nExisting local, manual, autofill and reconnect options are unchanged.',wraplength=660).grid(row=4,column=0,sticky='w',pady=8)
        ttk.Button(f,text='Close',command=win.destroy).grid(row=5,column=0,sticky='e')

    def build_helper(self,root,row):
        f=self.group(root,'Connection autofill · Chrome / Edge',row)
        ttk.Label(f,text='Fill the setup form and pairing code. You submit and approve.',wraplength=820).grid(row=0,column=0,sticky='w')
        bar=ttk.Frame(f);bar.grid(row=1,column=0,sticky='w',pady=(7,0))
        ttk.Button(bar,text='Install helper',command=self.setup_helper).pack(side='left')
        ttk.Button(bar,text='Helper folder',command=self.helper_folder).pack(side='left',padx=6)
        ttk.Button(bar,text='Help',command=lambda:self.open_path(APP_DIR/'AUTOFILL_GUIDE.html')).pack(side='left')

    def helper_folder(self):
        from .autofill import EXTENSION_DIR
        self.copy(str(EXTENSION_DIR));self.open_path(EXTENSION_DIR)

    def setup_helper(self):
        from .autofill import register_native_host
        self.background(register_native_host, self.show_helper_setup)

    def show_helper_setup(self, result):
        """Once-per-profile installation help; links open the matching browser."""
        from .autofill import extensions_page_url, open_extensions_page
        self.detail.set(result['status'])
        win=tk.Toplevel(self.app);win.title('Install VSC Connection Autofill — once per browser profile')
        win.geometry('760x680');win.minsize(680,640)
        f=ttk.Frame(win,padding=18);f.pack(fill='both',expand=True);f.columnconfigure(0,weight=1)
        def resize_help(event):
            for child in f.winfo_children():
                if isinstance(child,ttk.Label) and str(child.cget('wraplength')) not in ('','0'):
                    child.configure(wraplength=max(500,event.width-45))
        f.bind('<Configure>',resize_help)
        ttk.Label(f,text='One helper for ChatGPT and Claude',font=('Segoe UI',13,'bold')).grid(row=0,column=0,sticky='w',pady=(0,8))
        ttk.Label(f,text='Load once per browser profile.',wraplength=710).grid(row=1,column=0,sticky='w')
        ttk.Label(f,text='1. Open your browser’s Extensions page',font=('Segoe UI',10,'bold')).grid(row=2,column=0,sticky='w',pady=(12,5))
        urls=ttk.Frame(f);urls.grid(row=3,column=0,sticky='w')
        status=tk.StringVar(value='Open a link, or copy it into the address bar.')
        def copy_url(browser):
            url=extensions_page_url(browser);self.copy(url)
            status.set(url+' copied. Paste it into '+browser+'’s address bar and press Enter.')
        def browser_page(browser):
            url=extensions_page_url(browser)
            self.copy(url)
            try:
                open_extensions_page(browser)
                status.set('Requested '+browser+' to open '+url+'. The URL is also copied; paste it into the address bar if no page opens.')
            except Exception:
                status.set('Could not open '+browser+' automatically. '+url+' is copied; paste it into '+browser+'’s address bar and press Enter.')
        def link(parent, label, action, row, column):
            widget=ttk.Label(parent,text=label,foreground='#14559a',cursor='hand2',font=('Segoe UI',10,'underline'),takefocus=True)
            widget.grid(row=row,column=column,sticky='w',padx=(0,16),pady=4)
            for event in ('<Button-1>','<Return>','<space>'):
                widget.bind(event,lambda e,fn=action:(fn(),'break')[1])
            return widget
        for row,browser in enumerate(('Chrome','Edge')):
            ttk.Label(urls,text=browser+':').grid(row=row,column=0,sticky='w',padx=(0,10))
            link(urls,extensions_page_url(browser),lambda b=browser:browser_page(b),row,1)
            link(urls,'Copy URL',lambda b=browser:copy_url(b),row,2)
        ttk.Label(f,textvariable=status,wraplength=710,justify='left').grid(row=4,column=0,sticky='ew',pady=(4,10))
        ttk.Label(f,text='2. Turn on Developer mode → Load unpacked',font=('Segoe UI',10,'bold')).grid(row=5,column=0,sticky='w',pady=(4,5))
        ttk.Label(f,text='Select this folder (not the ZIP):',wraplength=710).grid(row=6,column=0,sticky='w')
        folder=tk.StringVar(value=result['folder']);ttk.Entry(f,textvariable=folder,state='readonly').grid(row=7,column=0,sticky='ew',pady=4)
        bar=ttk.Frame(f);bar.grid(row=8,column=0,sticky='w',pady=5)
        ttk.Button(bar,text='Copy folder path',command=lambda:self.copy(folder.get())).pack(side='left')
        ttk.Button(bar,text='Open folder',command=lambda:self.open_path(Path(folder.get()))).pack(side='left',padx=5)
        ttk.Label(f,text='3. Pin VSC Connection Autofill',font=('Segoe UI',10,'bold')).grid(row=9,column=0,sticky='w',pady=(10,4))
        ttk.Label(f,text='One extension supports both ChatGPT and Claude.',wraplength=710).grid(row=10,column=0,sticky='w')
        ttk.Label(f,text='4. Click the helper on ChatGPT or Claude',font=('Segoe UI',10,'bold')).grid(row=11,column=0,sticky='w',pady=(10,4))
        ttk.Label(f,text='Click Fill this page. Submit the form, then approve VSC.',wraplength=710).grid(row=12,column=0,sticky='w')
        ttk.Label(f,text='After updates: Reload the extension. After moving VSC: run Install helper again.',wraplength=710).grid(row=13,column=0,sticky='w',pady=(10,3))
        ttk.Button(f,text='Close',command=win.destroy).grid(row=14,column=0,sticky='e',pady=8)
        return win

    def build_library(self,root,row):
        f=self.group(root,'Explicitly shared local media',row)
        bar=ttk.Frame(f);bar.grid(row=0,column=0,sticky='w')
        ttk.Button(bar,text='Share files…',command=self.share_files).pack(side='left')
        ttk.Button(bar,text='Share loaded VSC videos',command=self.share_loaded).pack(side='left',padx=5)
        ttk.Button(bar,text='Revoke selected',command=self.revoke_selected).pack(side='left',padx=5)
        ttk.Button(bar,text='Refresh library',command=self.refresh_library).pack(side='left',padx=5)
        self.library=ttk.Treeview(f,columns=('title','id','kind'),show='headings',height=5,selectmode='extended')
        for k,text,width in [('title','Video',380),('id','Video ID',265),('kind','Access',120)]:
            self.library.heading(k,text=text);self.library.column(k,width=width,stretch=k=='title')
        self.library.grid(row=1,column=0,sticky='ew',pady=6)
        ttk.Label(f,text='Only shared files are accessible. Revoking access cannot recall evidence already sent.',wraplength=900).grid(row=2,column=0,sticky='w')

    def build_web(self,root,row):
        f=self.group(root,'Cloudflare Stable',row)
        ttk.Label(f,text='Stable browser address. Requires a Cloudflare account; free-plan limits apply.',wraplength=920).grid(row=0,column=0,columnspan=3,sticky='w',pady=(0,8))
        ttk.Label(f,text='Temporary API token:').grid(row=1,column=0,sticky='w')
        self.api_token=tk.StringVar();ttk.Entry(f,textvariable=self.api_token,show='•',width=42).grid(row=1,column=1,sticky='we',padx=6,pady=5)
        ttk.Button(f,text='Authorize in Cloudflare',command=lambda:webbrowser.open('https://dash.cloudflare.com/profile/api-tokens')).grid(row=1,column=2)
        ttk.Label(f,text='Token: Workers Scripts Edit (or Workers Admin), Account Settings Read, Billing Read. Not saved.',wraplength=900).grid(row=2,column=0,columnspan=3,sticky='w')
        ttk.Label(f,text='Account (automatic):').grid(row=3,column=0,sticky='w')
        self.account=tk.StringVar(value=config().get('cloudflare_account_id',''))
        self.account_box=ttk.Combobox(f,textvariable=self.account,width=42)
        self.account_box.grid(row=3,column=1,sticky='we',padx=6)
        ttk.Button(f,text='Open dashboard',command=lambda:webbrowser.open('https://dash.cloudflare.com/')).grid(row=3,column=2)
        ttk.Label(f,text='Leave blank to detect your account. Only verified Workers Free is accepted.',wraplength=900).grid(row=4,column=0,columnspan=3,sticky='w',pady=5)
        ttk.Button(f,text='Set up / update connection',command=self.deploy).grid(row=5,column=0,sticky='w')
        self.web_on=tk.BooleanVar(value=config()['web_enabled'])
        ttk.Checkbutton(f,text='Reconnect automatically when VSC starts',variable=self.web_on,command=self.web_changed).grid(row=5,column=1,sticky='w')
        ttk.Label(f,textvariable=self.web).grid(row=6,column=0,columnspan=3,sticky='w',pady=7)
        ttk.Label(f,text='Server URL:').grid(row=7,column=0,sticky='w')
        ttk.Entry(f,textvariable=self.endpoint,state='readonly').grid(row=7,column=1,sticky='we',padx=6)
        ttk.Button(f,text='Copy server URL',command=lambda:self.copy(self.endpoint.get())).grid(row=7,column=2)
        links=ttk.Frame(f);links.grid(row=8,column=0,sticky='w',pady=7)
        ttk.Button(links,text='Connect ChatGPT',command=lambda:self.open_provider('stable','ChatGPT')).pack(side='left')
        ttk.Button(links,text='Connect Claude',command=lambda:self.open_provider('stable','Claude')).pack(side='left',padx=5)
        ttk.Entry(f,textvariable=self.pair,state='readonly').grid(row=8,column=1,sticky='we',padx=6)
        ttk.Button(f,text='Copy pairing code',command=lambda:self.copy(self.pair.get())).grid(row=8,column=2)
        ttk.Button(f,text='Refresh pairing code',command=self.pairing).grid(row=9,column=0,sticky='w')
        ttk.Button(f,text='Revoke all assistant access',command=self.revoke_web).grid(row=9,column=1,sticky='w')
        ttk.Label(f,text='Update the deployed bridge after this release for pairing fixes and service checks.',wraplength=900).grid(row=10,column=0,columnspan=3,sticky='w',pady=(8,0))
        f.columnconfigure(1,weight=1)
        self.manual_buttons(f,11,'stable')

    def build_jobs(self,root,row):
        f=ttk.Frame(root,padding=10);f.grid(row=row,column=0,sticky='nsew');f.columnconfigure(0,weight=1);f.rowconfigure(1,weight=1)
        bar=ttk.Frame(f);bar.grid(row=0,column=0,columnspan=2,sticky='ew',pady=(0,8))
        for text,fn in [('Open task folder',self.open_task_folder),('Cancel',self.cancel_jobs),
                        ('Resume MCP',self.resume_jobs),('Refresh',self.refresh_local_jobs),
                        ('Clear cache',self.clear_cache)]:ttk.Button(bar,text=text,command=fn).pack(side='left',padx=(0,5))
        self.jobs=ttk.Treeview(f,columns=('origin','status','phase','elapsed','frames','folder'),show='tree headings',height=14,selectmode='extended')
        self.jobs.heading('#0',text='Task / video / operation');self.jobs.column('#0',width=220,minwidth=140)
        for key,label,width in [('origin','Source',56),('status','Status',80),('phase','Operation / progress',205),
                                ('elapsed','Elapsed',70),('frames','Frames ready',105),('folder','Folder',60)]:
            self.jobs.heading(key,text=label);self.jobs.column(key,width=width,minwidth=55,stretch=key=='phase')
        self.jobs.grid(row=1,column=0,sticky='nsew')
        sy=ttk.Scrollbar(f,orient='vertical',command=self.jobs.yview);sy.grid(row=1,column=1,sticky='ns');self.jobs.configure(yscrollcommand=sy.set)
        sx=ttk.Scrollbar(f,orient='horizontal',command=self.jobs.xview);sx.grid(row=2,column=0,sticky='ew');self.jobs.configure(xscrollcommand=sx.set)
        self.jobs.bind('<Double-1>',lambda e:self.open_task_folder())
        self.jobs.bind('<ButtonRelease-1>',self.job_folder_click,add='+')
        self.jobs.bind('<<TreeviewSelect>>',self.job_details)
        self.job_note=tk.StringVar(value='Frames include extracted and reused images. Select a row for details; click Open to open its task folder.')
        ttk.Label(f,textvariable=self.job_note,wraplength=850).grid(row=3,column=0,sticky='ew',pady=7)
        outputs=ttk.Frame(f);outputs.grid(row=4,column=0,sticky='ew');outputs.columnconfigure(1,weight=1)
        from .tasks import ai_output_root
        self.ai_output_var=tk.StringVar(value=str(ai_output_root()))
        ttk.Label(outputs,text='AI output').grid(row=0,column=0,sticky='w')
        ttk.Entry(outputs,textvariable=self.ai_output_var,state='readonly').grid(row=0,column=1,sticky='ew',padx=6)
        ttk.Button(outputs,text='Change…',command=self.change_ai_output).grid(row=0,column=2)
        self._job_rows={};self._job_paths={}

    def change_ai_output(self):
        folder=filedialog.askdirectory(parent=self.app,title='AI output folder',initialdir=self.ai_output_var.get())
        if folder:
            save_config({'ai_output_root':str(Path(folder).resolve())});self.ai_output_var.set(folder)
            self.job_note.set('New tasks use this folder. Existing task folders and local output are unchanged.')

    def render_jobs(self,rows):
        from .tasks import Tasks,elapsed_text,ACTIVE
        import time
        store=Tasks(self.catalog);wanted=set();self._job_rows={};self._job_paths={}
        grouped={}
        for row in rows:grouped.setdefault(row['task_id'],[]).append(row)
        def upsert(parent,ident,text,values,opened=False):
            wanted.add(ident)
            if self.jobs.exists(ident):self.jobs.item(ident,text=text,values=values)
            else:self.jobs.insert(parent,'end',iid=ident,text=text,values=values,open=opened)
        for tid,operations in grouped.items():
            task=store.task(tid);active=any(o['status'] in ACTIVE for o in operations)
            total=sum(o.get('frames_total') or 0 for o in operations);ready=sum(o.get('frames_ready') or 0 for o in operations)
            oldest=min(o['created'] for o in operations);end=time.time() if active else max(o.get('ended') or o['created'] for o in operations)
            phase='Working' if active else ('Needs attention' if any(o['status'] in ('failed','interrupted') for o in operations) else 'Finished')
            upsert('',tid,task['name'],('',phase,f'{len(operations)} operations',elapsed_text(end-oldest),f'{ready}/{total}' if total else str(ready) if ready else '—','Open'),True)
            self._job_paths[tid]=task['folder']
            for row in reversed(operations):
                ident=row['job_id'];self._job_rows[ident]=row;self._job_paths[ident]=row['task_folder']
                count=row.get('frames_ready');total=row.get('frames_total')
                frames=f'{count or 0}/{total}' if total else str(count) if count is not None else '—'
                upsert(tid,ident,row['title'],(row['origin'],row['status'],row.get('message') or row.get('phase',''),elapsed_text(row['elapsed_seconds']),frames,'Open'),False)
                for i,video in enumerate(row.get('videos',[])):
                    vid=ident+':'+str(i);self._job_paths[vid]=row['folder'];self._job_rows[vid]=row
                    n=video.get('frames_ready');t=video.get('frames_total')
                    upsert(ident,vid,video.get('title','Video'),('',video.get('status',''),video.get('phase',''),elapsed_text(video.get('elapsed_seconds')),f'{n or 0}/{t}' if t else str(n) if n is not None else '—','Open'))
        def remove(parent=''):
            for ident in self.jobs.get_children(parent):
                if ident not in wanted:self.jobs.delete(ident)
                else:remove(ident)
        remove()

    def job_details(self,_event=None):
        selected=self.jobs.selection();row=self._job_rows.get(selected[0]) if selected else None
        if not row:return
        from .tasks import elapsed_text
        parts=['Queue '+elapsed_text(row.get('queue_seconds')), 'Active '+elapsed_text(row.get('elapsed_seconds'))]
        if row.get('frames_generated') is not None:parts.append(str(row['frames_generated'])+' extracted')
        if row.get('frames_reused') is not None:parts.append(str(row['frames_reused'])+' reused')
        if row.get('first_frame_seconds') is not None:parts.append('First frame '+elapsed_text(row['first_frame_seconds']))
        if row.get('dependency'):parts.append('Shared interval dependency')
        if row.get('bytes_received') is not None:parts.append(f"{row['bytes_received']/1024**2:.1f} MiB received")
        elif row.get('phase')=='acquisition':parts.append('Network byte count unavailable for this transport')
        self.job_note.set(' · '.join(parts))

    def job_folder_click(self,event):
        if self.jobs.identify_column(event.x)=='#6':
            ident=self.jobs.identify_row(event.y)
            if ident:self.jobs.selection_set(ident);self.open_task_folder()

    def open_task_folder(self):
        for ident in self.jobs.selection():
            folder=self._job_paths.get(ident)
            if folder and Path(folder).is_dir():self.open_path(Path(folder));break

    def background(self,fn,done=None,quiet=False):
        if self.closed:return
        if self.busy and not quiet:self.detail.set('A connection setup operation is still running.');return
        if not quiet:self.busy=True
        def work():
            try:self.events.put(('done',done,fn(),quiet))
            except Exception as exc:self.events.put(('error',None,public_error(exc),quiet))
        threading.Thread(target=work,daemon=True,name='vsc-connection-ui').start()

    def emit(self,text):self.events.put(('progress',None,str(text),False))

    def pump(self):
        if self.closed:return
        try:
            while True:
                kind,done,value,quiet=self.events.get_nowait()
                if kind=='progress':self.detail.set(value);continue
                if not quiet:self.busy=False
                if kind=='error':self.detail.set(value)
                elif done:
                    try:done(value)
                    except Exception as exc:self.detail.set(public_error(exc))
        except queue.Empty:pass
        self.app.after(150,self.pump)

    def refresh(self):
        if getattr(self,'_refresh_pending',False):return
        self._refresh_pending=True
        def fetch():
            try:
                if not client.alive():return None
                info=client.request('/admin',{'action':'status'})
                try:info['plugin_exports']=client.request('/admin',{'action':'plugin_exports'})
                except Exception:pass
                return info,client.request('/admin',{'action':'jobs'})
            finally:self._refresh_pending=False
        def apply(data):
            if not data:self.status.set('Local service: off');[v.set(p+': service offline') for p,v in self.provider_status.items()];self.web.set('Web bridge: offline');self.quick_status.set('Browser connection: off');self.quick_url.set('');return
            info,jobs=data;self.status.set('Local service: running · '+str(info['build']))
            exports=info.get('plugin_exports',{}).get('providers',{})
            if exports:
                labels={'current':'ZIP ready','outdated':'address changed — create a new ZIP','not_ready':'connection off','missing':'ZIP missing — create again'}
                self.plugin_status.set(' | '.join(p+': '+labels.get(r.get('state'),'not checked') for p,r in exports.items()))
            q=info.get('quick',{});new_url=q.get('endpoint','')
            if new_url!=self.quick_url.get():self.quick_pair.set('')
            self.quick_url.set(new_url)
            notice=' Address changed: update/reconnect each linked assistant.' if q.get('endpoint_changed') and q.get('reconnect_required') else ''
            self.quick_status.set('Tunnel: '+q.get('state','off')+notice)
            ar=info.get('auto_reconnect',{}).get('providers',{})
            enabled=[p+': '+r.get('message','') for p,r in ar.items() if r.get('enabled')]
            self.reconnect_status.set('Auto-reconnect · '+(' | '.join(enabled) if enabled else 'off (enable in the browser helper).'))
            from .diagnostics import describe
            route_index=self.routes.index(self.routes.select())
            if route_index==1:
                for provider,var in self.provider_status.items():var.set(provider+': '+describe(q.get('services',{}).get(provider,{})))
            elif route_index==2:
                stored=info.get('connections',{}).get('routes',{}).get('stable',{}).get('services',{})
                for provider,var in self.provider_status.items():var.set(provider+': '+stored.get(provider,{}).get('summary','not checked'))
            else:
                for provider,var in self.provider_status.items():var.set(provider+': desktop client activity is not provider-attributed')
            if self._quick_requested and new_url and q.get('state') in ('ready','connected'):
                self._quick_requested=False
                self.open_provider('quick',self.provider.get())
            event=info.get('helper_pairing',{})
            if event.get('at') and event.get('at')!=getattr(self,'_helper_pair_seen',None):
                self._helper_pair_seen=event['at']
                (self.quick_pair if event.get('route')=='quick' else self.pair).set('')
                self.detail.set(event.get('provider','Assistant')+': code filled. Approve in your browser.')
            w=info.get('web',{});self.web.set('Web bridge: '+w.get('state','off')+' — '+w.get('message',''))
            self.render_jobs(jobs.get('jobs',[]))
        self.background(fetch,apply,quiet=True)

    def periodic(self):
        if self.closed:return
        import time
        if time.monotonic()-getattr(self,'_last_remote_poll',0)>3:
            self._last_remote_poll=time.monotonic();self.refresh()
        self.refresh_local_jobs();self.app.after(1000,self.periodic)

    def stop(self):
        self.background(lambda:client.request('/admin',{'action':'shutdown'}) if client.alive() else None,
                        lambda _:self.detail.set('MCP stopped; active MCP jobs are cancelled. GUI workflows are unaffected.'))

    def export(self):
        folder=filedialog.askdirectory(parent=self.app,title='Save local MCP connection files')
        if folder:
            client.export_configuration(Path(folder));self.detail.set('Saved vsc-mcp.json and codex-mcp.toml. Paths point to this installation; regenerate after moving it.')

    def guide(self):self.open_path(APP_DIR/'MCP_GUIDE.html')

    def open_path(self,path):
        if os.name=='nt':os.startfile(str(path))
        else:subprocess.Popen(['open' if sys.platform=='darwin' else 'xdg-open',str(path)],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)

    def copy(self,text):
        if text:self.app.clipboard_clear();self.app.clipboard_append(text);self.detail.set('Copied. Keep pairing codes private.')

    def refresh_library(self):
        self.library.delete(*self.library.get_children())
        for v in self.catalog.library(limit=500)['videos']:
            self.library.insert('','end',iid=v['video_id'],values=(v['title'],v['video_id'],'Shared local' if v['local_file_shared'] else 'Public URL'))

    def share_files(self):
        paths=filedialog.askopenfilenames(parent=self.app,title='Share these video/audio files with connected agents',filetypes=[('Media','*.mp4 *.mkv *.webm *.mov *.avi *.m4v *.ts *.mp3 *.m4a *.wav *.flac *.ogg *.opus'),('All files','*.*')])
        count=0
        for p in paths:
            try:self.catalog.share(Path(p));count+=1
            except Exception as exc:self.detail.set(public_error(exc))
        if count:self.detail.set(f'Shared {count} media file(s). Other files remain private.')
        self.refresh_library()

    def share_loaded(self):
        count=0;errors=[]
        for item in list(self.app.items):
            session=item.get('session') or {};p=session.get('source')
            if not p or not Path(p).is_file():continue
            url=session.get('url') or ''
            try:self.catalog.share(Path(p),url=url if 'youtu' in url else '',title=item.get('title') or session.get('title'));count+=1
            except Exception as exc:errors.append(public_error(exc))
        self.detail.set(f'Shared {count} loaded media file(s).'+(' '+errors[0] if errors else ''))
        self.refresh_library()

    def revoke_selected(self):
        ids=self.library.selection()
        for ident in ids:self.catalog.unshare(ident)
        self.refresh_library();self.detail.set(f'Revoked {len(ids)} source(s). To re-enable a local file, share it again.')

    def reuse_changed(self):
        roots=config()['output_roots']
        if self.reuse.get():
            root=str(Path(self.app.output.get()).expanduser().resolve())
            if root not in roots:roots.append(root)
        save_config({'share_output_library':self.reuse.get(),'output_roots':roots})
        self.detail.set('Output-library reuse is '+('enabled for approved folders.' if self.reuse.get() else 'disabled.'))

    def open_transcripts(self):
        page=getattr(self.app,'transcript_page',None)
        if page:page.show()

    def connect_local(self):
        from .local_connections import install_detected
        self.background(lambda:install_detected(self.emit),lambda results:self.detail.set(' '.join(results)))

    def connect_chatgpt(self):
        self.open_provider('stable','ChatGPT')

    def deploy(self):
        if self.busy:self.detail.set('A setup operation is still running.');return
        from .deploy import deploy,AccountChoiceRequired
        token=self.api_token.get().strip() or self._pending_token
        account=self._accounts.get(self.account.get(),self.account.get()).strip()
        self.api_token.set('');self._pending_token=''
        if not token:
            self.detail.set('Authorize in Cloudflare, then paste the temporary scoped token here.');return
        def work():
            try:
                result=deploy(token,account,True,self.emit)
            except AccountChoiceRequired as exc:
                return {'accounts':exc.accounts,'pending_token':token}
            client.ensure_running();client.request('/admin',{'action':'reload_bridge'})
            return result
        def done(result):
            if 'accounts' in result:
                self._pending_token=result['pending_token']
                self._accounts={a['name']+' — '+a['id']:a['id'] for a in result['accounts']}
                self.account_box.configure(values=list(self._accounts),state='readonly')
                self.account.set('')
                self.detail.set('Select your intended account above, then click Set up again. The token is held only in memory for this choice.');return
            self.endpoint.set(result['mcp_url']);self.web_on.set(True);self.account.set(result['account_id']);self.refresh()
            self.detail.set('Bridge deployed and PC connection enabled. Preparing the one-time pairing code…')
            self.pairing()
        self.background(work,done)

    def web_changed(self):
        enabled=self.web_on.get()
        if enabled and not config()['worker_url']:
            self.web_on.set(False);self.detail.set('Complete free-bridge setup first.');return
        save_config({'web_enabled':enabled})
        def work():client.ensure_running();return client.request('/admin',{'action':'reload_bridge'})
        self.background(work,lambda _:self.refresh())

    def pairing(self):
        from .relay import pairing_code
        def work():
            c=config()
            if not c['worker_url']:raise ValueError('Complete free-bridge setup first.')
            return pairing_code(c['worker_url'],secret('device_key'))
        def done(result):
            code,ttl=result;self.pair.set(code);self.detail.set('Pairing code ready for one approval (10 minutes). Use Connect ChatGPT or Connect Claude, then approve the connection on your bridge’s page.')
            self.app.after(ttl*1000,lambda:self.pair.set('') if self.pair.get()==code else None)
        self.background(work,done)

    def revoke_web(self):
        from .relay import device_request
        def work():
            c=config()
            if not c['worker_url']:raise ValueError('No web bridge configured.')
            return device_request(c['worker_url'],secret('device_key'),'/device/revoke',{})
        self.background(work,lambda _:self.detail.set('All previously issued assistant tokens were revoked. A new pairing approval is required.'))

    def selected_operations(self):
        ids=set()
        for ident in self.jobs.selection():
            if ident.startswith('t_'):ids.update(self.jobs.get_children(ident))
            else:ids.add(ident.split(':',1)[0])
        return ids

    def cancel_jobs(self):
        ids=self.selected_operations();remote=[i for i in ids if i.startswith('j_')]
        local=[self._job_rows.get(i,{}) for i in ids if i.startswith('l_') and self._job_rows.get(i,{}).get('status') in ('queued','running')]
        stop_local=not local or messagebox.askyesno('Stop local batch?', 'This stops the selected kind of local generation, including its queued videos. Completed files are kept. MCP jobs are cancelled individually.',parent=self.app,default='no')
        for ident in ids:
            row=self._job_rows.get(ident,{})
            if not stop_local or not ident.startswith('l_') or row.get('status') not in ('queued','running'):continue
            if row.get('kind')=='watch_pack':self.app.request_ai_stop()
            elif row.get('kind')=='transcript':self.app.transcript_page.stop()
            elif row.get('kind')=='screenshots':self.app.request_capture_stop()
            elif row.get('kind')=='screen_text':self.app.request_find_stop()
        if remote:self.background(lambda:[client.rpc('cancel_job',{'job_id':i}) for i in remote],lambda _:self.refresh())
        else:self.refresh_local_jobs()

    def resume_jobs(self):
        ids=[i for i in self.selected_operations() if i.startswith('j_')]
        if ids:self.background(lambda:[client.rpc('resume_job',{'job_id':i}) for i in ids],lambda _:self.refresh())
        else:self.job_note.set('Restart local work from its generation controls. MCP jobs can resume here.')

    def clear_cache(self):
        if not messagebox.askyesno('Clear derived cache',
            'Remove MCP-downloaded media, extracted frames and MCP-created OCR indexes?\n'
            'Original/shared files, GUI outputs, captions, settings and history will be kept.',parent=self.app):return
        def work():
            client.ensure_running();return client.request('/admin',{'action':'clear_cache'})
        self.background(work,lambda r:self.detail.set(f"Cleared {r['cleared_bytes']/1024**2:.1f} MiB. Original files and GUI outputs were preserved."))

    def close(self):
        self.closed=True
        self._pending_token=""
        self.api_token.set("")
        try:
            if client.alive():client.request('/admin',{'action':'shutdown'},timeout=2)
        except Exception:pass


def attach(app,scroller_class):
    page=ConnectionPage(app,scroller_class);app.mcp_page=page;return page
