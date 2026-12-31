"""Standalone transcript workspace. No AI connection or file sharing required."""
from __future__ import annotations
import os
from pathlib import Path
import queue
import re
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import ttk, filedialog

from speech_models import MODELS, description
import transcript_support as support
import speech_choice
from vsc_mcp import speech
from vsc_mcp.common import APP_DIR, atomic_json, config, read_json, save_config


class TranscriptPage:
    def __init__(self, app, scroller_class):
        self.app = app
        self.closed = False
        self.busy = False
        self.stop_event = threading.Event()
        self.events = queue.Queue()
        self.items = {}
        self.state_file = APP_DIR / 'transcript-state' / 'gui.json'
        saved = read_json(self.state_file, {}) or {}
        self.status = tk.StringVar(value='Transcripts: ready.')
        self.setup_status = tk.StringVar(value='Checking local speech setup…')
        self.model = tk.StringVar(value=config()['speech_model'])
        self.selection = tk.StringVar(value=speech_choice.summary(config()))
        self.detect_speech = tk.BooleanVar(value=config()['speech_vad'])
        self.requested = None
        self.model_hint = tk.StringVar(value=description(self.model.get()))
        self.mode = tk.StringVar(value=saved.get('mode', support.MODES[0]))
        if self.mode.get() not in support.MODES:
            self.mode.set(support.MODES[0])
        self.language = tk.StringVar(value=saved.get('language', 'auto'))
        self.prompt = tk.StringVar(value=saved.get('prompt', ''))
        self.output = tk.StringVar(value=saved.get('output') or app.output.get())
        self.refresh = tk.BooleanVar(value=False)
        self.formats = {x: tk.BooleanVar(value=x in saved.get('formats', list(support.FORMATS))) for x in support.FORMATS}
        self.holder = app.transcript_host
        root = self.holder; root.columnconfigure(0,weight=1)
        self.options=ttk.LabelFrame(root,text='Transcript options',padding=8)
        self.options.grid(row=0,column=0,sticky='ew');self.options.columnconfigure(1,weight=1)
        line=ttk.Frame(self.options);line.grid(row=0,column=0,columnspan=2,sticky='ew')
        ttk.Label(line,text='Source').pack(side='left')
        app.add_tooltip(ttk.Combobox(line,textvariable=self.mode,values=support.MODES,state='readonly',width=28),
            'Choose where the words come from. Captions first uses existing subtitles when available. Whisper listens to the audio on this computer.').pack(side='left',padx=(6,16))
        ttk.Label(line,textvariable=self.selection).pack(side='left',padx=4)
        app.add_tooltip(ttk.Button(line,text='Change…',command=self.choose_model),
            'Choose a speech model or ask VSC to recommend one. Small Q8 is included in the Windows ZIP.').pack(side='left')
        app.add_tooltip(ttk.Button(line,text='Advanced…',command=self.toggle_advanced),
            'Set the language, add names, choose file types or change where transcripts are saved.').pack(side='right')
        self.advanced=ttk.Frame(self.options);self.advanced.grid(row=1,column=0,columnspan=2,sticky='ew',pady=5)
        self.advanced.columnconfigure(1,weight=1)
        ttk.Label(self.advanced,textvariable=self.model_hint,wraplength=760).grid(row=0,column=0,columnspan=3,sticky='w')
        ttk.Label(self.advanced,text='Language').grid(row=1,column=0,sticky='w',pady=4)
        app.add_tooltip(ttk.Combobox(self.advanced,textvariable=self.language,values=['auto','en','es','fr','de','it','pt','ja','ko','zh','ar'],width=14),
            'Leave this on auto to detect the spoken language. Choose a language if detection gets it wrong.').grid(row=1,column=1,sticky='w',padx=8)
        ttk.Button(self.advanced,text='Compare models',command=self.open_models).grid(row=1,column=2)
        ttk.Label(self.advanced,text='Names / terms').grid(row=2,column=0,sticky='w')
        app.add_tooltip(ttk.Entry(self.advanced,textvariable=self.prompt),
            'Type names or unusual words you expect to hear, separated by commas. This can help with spelling.').grid(row=2,column=1,columnspan=2,sticky='ew',padx=8)
        ttk.Label(self.advanced,text='Output folder').grid(row=3,column=0,sticky='w',pady=5)
        ttk.Entry(self.advanced,textvariable=self.output).grid(row=3,column=1,sticky='ew',padx=8)
        ttk.Button(self.advanced,text='Browse…',command=self.browse).grid(row=3,column=2)
        fmt=ttk.Frame(self.advanced);fmt.grid(row=4,column=0,columnspan=3,sticky='w')
        for kind,var in self.formats.items():ttk.Checkbutton(fmt,text=kind.upper(),variable=var).pack(side='left',padx=(0,8))
        app.add_tooltip(ttk.Checkbutton(fmt,text='Recreate cached transcripts',variable=self.refresh),
            'Make a new transcript even if a saved one exists. Leave this off to reuse earlier work.').pack(side='left',padx=8)
        ttk.Button(self.advanced,text='Retry speech setup',command=self.prepare_speech).grid(row=5,column=0,sticky='w',pady=5)
        self.filter_button=ttk.Checkbutton(self.advanced,text='Conservative speech detection (uncheck to process all audio)',
            variable=self.detect_speech,command=self.change_filter)
        app.add_tooltip(self.filter_button, 'Skip sections that sound silent to save time. If quiet speech is missing, turn this off and select Recreate cached transcripts.')
        self.filter_button.grid(row=6,column=0,columnspan=3,sticky='w')
        self.advanced.grid_remove()
        ttk.Label(self.options,textvariable=self.setup_status,wraplength=780).grid(row=2,column=0,columnspan=2,sticky='w',pady=3)
        self.options.grid_remove()
        app.add_tooltip(ttk.Button(root,text='Transcript sources & results…',command=self.toggle_queue),
            'Add audio or video just for transcription, then preview or copy finished transcripts.').grid(row=1,column=0,sticky='w',pady=5)
        self.queue_panel=ttk.LabelFrame(root,text='Transcript sources and results',padding=8)
        self.queue_panel.grid(row=2,column=0,sticky='ew');self.queue_panel.columnconfigure(0,weight=1)
        add=ttk.Frame(self.queue_panel);add.grid(row=0,column=0,sticky='w')
        for label,fn in [('Add video/audio…',self.add_files),('Add selected VSC items',self.add_loaded),
                         ('Load URL list…',self.load_urls),('Remove selected',self.remove)]:
            ttk.Button(add,text=label,command=fn).pack(side='left',padx=(0,5))
        self.urls=tk.Text(self.queue_panel,height=2,wrap='word');self.urls.grid(row=1,column=0,sticky='ew',pady=5)
        ttk.Button(self.queue_panel,text='Add pasted URLs',command=self.add_pasted).grid(row=2,column=0,sticky='w')
        self.tree=ttk.Treeview(self.queue_panel,columns=('title','state','source'),show='headings',height=5,selectmode='extended')
        for key,text,width in [('title','Media',260),('state','Status',140),('source','Source',360)]:
            self.tree.heading(key,text=text);self.tree.column(key,width=width,stretch=True)
        self.tree.grid(row=3,column=0,sticky='ew',pady=5);self.tree.bind('<<TreeviewSelect>>',self.preview_selected)
        actions=ttk.Frame(self.queue_panel);actions.grid(row=4,column=0,sticky='w')
        for label,fn in [('Transcribe selected',lambda:self.start(False)),('Transcribe all',lambda:self.start(True)),
                         ('Stop',self.stop),('Open results',self.open_result),('Copy transcript',self.copy_transcript)]:
            ttk.Button(actions,text=label,command=fn).pack(side='left',padx=(0,5))
        self.preview=tk.Text(self.queue_panel,height=5,wrap='word',state='disabled')
        self.preview.grid(row=5,column=0,sticky='ew',pady=5)
        self.queue_panel.grid_remove()
        self.progress=ttk.Progressbar(root,maximum=100);self.progress.grid(row=3,column=0,sticky='ew',pady=(2,0))
        ttk.Label(root,textvariable=self.status,wraplength=800).grid(row=4,column=0,sticky='w',pady=3)
        for item in saved.get('items', [])[:1000]:
            if isinstance(item, dict) and isinstance(item.get('source'), str):
                self.add(item['source'], item.get('title'), item.get('cached_path'), persist=False)
        self.app.after(100, self.pump)
        self.app.after(400, self.auto_prepare)

    def set_options_visible(self,visible):
        if visible:self.options.grid()
        else:self.options.grid_remove()

    def toggle_advanced(self):
        if self.advanced.winfo_manager():self.advanced.grid_remove()
        else:self.advanced.grid()

    def toggle_queue(self):
        if self.queue_panel.winfo_manager():self.queue_panel.grid_remove()
        else:
            self.queue_panel.grid();self.app.generate_transcripts.set(True);self.set_options_visible(True)

    def show(self):
        self.app.show_step(2)
        self.app.generate_transcripts.set(True);self.set_options_visible(True)
        if not self.busy:
            self.model.set(config()['speech_model']);self.model_hint.set(description(self.model.get()))

    def start_for_items(self,items):
        if self.busy:
            self.status.set('A transcript/setup operation is already running.');return False
        ids=[]
        for item in items:
            session=item.get('session') or {};path=session.get('source')
            source=session.get('url') or item.get('url') or path or item.get('source')
            if source:
                ids.append(self.add(str(source),item.get('title') or session.get('title'),str(path) if path else None))
        return self.start(False,ids=[i for i in ids if i])

    def save(self):
        atomic_json(self.state_file, {'mode': self.mode.get(), 'language': self.language.get(),
            'prompt': self.prompt.get(), 'output': self.output.get(),
            'formats': [k for k, v in self.formats.items() if v.get()],
            'items': [{k: row.get(k) for k in ('source', 'title', 'cached_path')} for row in self.items.values()]})

    def add(self, source, title=None, cached_path=None, persist=True):
        source = str(source).strip().strip('"')
        if not source:return None
        for ident,row in self.items.items():
            if row['source']==source:
                if cached_path:row['cached_path']=cached_path
                return ident
        ident = 'transcript-' + str(len(self.items)) + '-' + str(id(source))
        row = {'source': source, 'title': title or (Path(source).name if not source.startswith('http') else source),
               'cached_path': cached_path, 'state': 'Ready'}
        self.items[ident] = row
        self.tree.insert('', 'end', iid=ident, values=(row['title'], row['state'], source))
        if persist:
            self.save()
        return ident

    def add_files(self):
        paths = filedialog.askopenfilenames(parent=self.app, title='Add videos or audio to transcribe',
            filetypes=[('Video and audio', ' '.join('*' + x for x in support.MEDIA_EXTENSIONS.split())), ('All files', '*.*')])
        for path in paths:
            self.add(path)

    def add_loaded(self):
        selected = self.app.selected_main_items()
        rows = selected or list(self.app.items)
        for item in rows:
            session = item.get('session') or {}
            path = session.get('source')
            source = item.get('url') or session.get('url') or item.get('source') or path
            if source:
                self.add(source, item.get('title') or session.get('title'), str(path) if path else None)
        self.status.set(f'Added selected VSC items; {len(self.items)} transcript sources in the queue.')

    def add_pasted(self):
        for line in self.urls.get('1.0', 'end').splitlines():
            if line.strip():
                self.add(line)
        self.urls.delete('1.0', 'end')

    def load_urls(self):
        paths = filedialog.askopenfilenames(parent=self.app, filetypes=[('URL lists', '*.txt')])
        for path in paths:
            for line in Path(path).read_text(encoding='utf-8-sig').splitlines():
                if line.strip() and not line.lstrip().startswith('#'):
                    self.add(line)

    def open_models(self):
        import webbrowser
        webbrowser.open((APP_DIR / 'SPEECH_GUIDE.html').as_uri())

    def browse(self):
        folder = filedialog.askdirectory(parent=self.app)
        if folder:
            self.output.set(folder); self.save()

    def remove(self):
        if self.busy:
            self.status.set('Stop the active batch before removing queue entries.'); return
        for ident in self.tree.selection():
            self.items.pop(ident, None); self.tree.delete(ident)
        self.save()

    def sync_choice(self):
        prefs = config()
        self.selection.set(speech_choice.summary(prefs))
        self.model.set(prefs['speech_model'])
        self.model_hint.set(description(self.model.get()))
        self.detect_speech.set(prefs['speech_vad'])

    def change_filter(self):
        if self.busy:
            self.detect_speech.set(config()['speech_vad'])
            self.status.set('Finish or stop the current job before changing speech detection.')
            return
        save_config({'speech_vad': self.detect_speech.get()})

    def auto_prepare(self):
        if self.closed or self.busy or os.environ.get('VSC_TESTING')=='1':
            return
        prefs = config()
        if not prefs['speech_choice']:
            self.choose_model()
        elif speech.ready():
            self.setup_status.set('Speech ready · '+speech_choice.summary(prefs))
        else:
            status=read_json(APP_DIR/'transcript-state'/'setup-status.json',{}) or {}
            if status.get('status')=='error':
                self.setup_status.set('Setup needs attention. '+status.get('message','Use Retry speech setup.'))
            else:
                self.prepare_speech()

    def choose_model(self):
        if self.busy:
            self.status.set('Finish or stop the active operation before changing models.')
            return
        selected=speech_choice.choose(self.app,config(),speech.ready)
        if selected:
            self.prepare_speech(selected)
            self.show_setup_progress()
        elif not config()['speech_choice']:
            self.setup_status.set('Setup postponed. Choose Change… to select a model or detect this computer.')

    def show_setup_progress(self):
        # The initial choice can be made before the Transcript controls are visible.
        window = tk.Toplevel(self.app)
        window.withdraw()
        window.title('Local speech setup')
        window.transient(self.app)
        body = ttk.Frame(window, padding=16)
        body.pack(fill='both', expand=True)
        title = ttk.Label(body, text='Preparing local transcription', font=('Segoe UI', 12, 'bold'))
        title.pack(anchor='w')
        ttk.Label(body, textvariable=self.setup_status, wraplength=430, width=56).pack(anchor='w', pady=10)
        buttons = ttk.Frame(body)
        buttons.pack(fill='x')
        close = ttk.Button(buttons, text='Run in background', command=window.destroy)
        close.pack(side='right')
        def stop():
            self.stop()
            self.setup_status.set('Stopping setup…')
            action.configure(state='disabled')
        action = ttk.Button(buttons, text='Stop', command=stop)
        action.pack(side='right', padx=8)
        def retry():
            window.destroy()
            if not self.busy:
                self.prepare_speech()
                self.show_setup_progress()
        def refresh():
            if self.closed or not self.requested:
                window.destroy()
            elif self.busy:
                window.after(120, refresh)
            else:
                title.configure(text='Speech setup incomplete')
                action.configure(state='normal', text='Retry', command=retry)
                close.configure(text='Close')
        window.update_idletasks()
        x = max(0, (window.winfo_screenwidth() - window.winfo_reqwidth()) // 2)
        y = max(0, (window.winfo_screenheight() - window.winfo_reqheight()) // 2)
        window.geometry(f'+{x}+{y}')
        window.deiconify()
        refresh()

    def prepare_speech(self, settings=None):
        if self.busy:
            self.status.set('A transcript or speech setup operation is already running.')
            return
        prefs=config()
        if not settings and not self.requested and not prefs['speech_choice']:
            self.choose_model()
            return
        wanted=dict(settings or self.requested or {k:prefs[k] for k in ('speech_model','speech_device','speech_choice')})
        self.requested=wanted
        target=wanted['speech_model']
        self.busy=True
        self.stop_event.clear()
        self.setup_status.set('Preparing '+speech_choice.summary(wanted)+'…')
        self.status.set(self.setup_status.get())
        def run():
            try:
                actual=speech.install(lambda msg:self.events.put(('setup',msg)),target,self.stop_event,device=wanted['speech_device'])
                if self.stop_event.is_set():
                    raise InterruptedError('Setup stopped.')
                if actual:
                    wanted['speech_device']=actual
                save_config(wanted)
                atomic_json(APP_DIR/'transcript-state'/'setup-status.json',{'status':'ready','model':target})
                self.events.put(('setup_done',wanted))
            except Exception as exc:
                self.events.put(('setup_error',str(exc)))
            finally:
                self.events.put(('idle',None))
        threading.Thread(target=run,daemon=True,name='vsc-speech-setup').start()

    def start(self, all_items, ids=None):
        if self.busy:
            self.status.set('A transcript or speech setup operation is already running.'); return
        if self.mode.get()!='Captions only' and not config()['speech_choice']:
            self.choose_model()
            self.status.set('Once speech setup finishes, click Generate again.' if self.busy else 'Speech setup postponed.')
            return
        if ids is None: ids = list(self.items) if all_items else list(self.tree.selection())
        if not ids:
            self.status.set('Add sources and select at least one row, or choose Transcribe all.'); return
        formats = tuple(k for k, v in self.formats.items() if v.get())
        if not formats:
            self.status.set('Choose at least one output format.'); return
        try:
            lang = support._language(self.language.get())
        except ValueError as exc:
            self.status.set(str(exc)); return
        settings = {'mode': self.mode.get(), 'model': config()['speech_model'], 'language': lang,
                    'prompt': self.prompt.get(), 'refresh': self.refresh.get()}
        output = Path(self.output.get()).expanduser()
        if not self.output.get().strip():
            self.status.set('Choose an output folder.'); return
        rows = [(ident, dict(self.items[ident])) for ident in ids]
        self.save(); self.busy = True; self.stop_event.clear(); self.progress['value'] = 0
        from vsc_mcp.tasks import Tasks
        task_id=Tasks().create('Transcripts')['task_id']
        def run():
            completed = failed = 0
            try:
                if settings['mode'] != 'Captions only':
                    speech.install(lambda msg: self.events.put(('setup', msg)), settings['model'], self.stop_event)
                for number, (ident, row) in enumerate(rows, 1):
                    if self.stop_event.is_set():
                        break
                    self.events.put(('item_status', (ident, 'Working')))
                    from vsc_mcp.tasks import LocalOperation
                    operation=LocalOperation('transcript',row['title'],task_id=task_id)
                    operation.update('Reading transcript',phase='transcript')
                    try:
                        def emit(message):
                            operation.update(message,phase='transcript')
                            self.events.put(('progress', f'{number}/{len(rows)} · {message}'))
                        data = support.create_transcript(row['source'], cached_path=row.get('cached_path'),
                                                        emit=emit, stop_event=self.stop_event, **settings)
                        result = support.export_transcript(data, output, formats)
                        operation.finish(result=result,message='Transcript ready')
                        self.events.put(('result', (ident, data, result))); completed += 1
                    except InterruptedError:
                        operation.finish('cancelled',message='Stopped')
                        self.events.put(('item_status', (ident, 'Stopped'))); break
                    except Exception as exc:
                        operation.finish('failed',message=str(exc))
                        failed += 1
                        self.events.put(('item_error', (ident, str(exc))))
                self.events.put(('summary', f'{completed} completed, {failed} failed' + (' · stopped; finished files kept.' if self.stop_event.is_set() else '.')))
            except Exception as exc:
                self.events.put(('summary', str(exc)))
            finally:
                self.events.put(('idle', None))
        threading.Thread(target=run, daemon=True, name='vsc-transcript-batch').start()
        return True

    def stop(self):
        self.stop_event.set()
        self.status.set('Stopping the active transcript/setup operation; finished files are kept.')

    def preview_selected(self, _event=None):
        ids = self.tree.selection()
        if not ids:
            return
        row = self.items.get(ids[0], {})
        data = row.get('data')
        text = row.get('error', '')
        if data:
            text = '\n'.join('[' + support.timestamp(s['start']) + '] ' + s['text'] for s in data.get('segments', []))
        self.preview.configure(state='normal'); self.preview.delete('1.0', 'end')
        self.preview.insert('1.0', text); self.preview.configure(state='disabled')

    def copy_transcript(self):
        text = self.preview.get('1.0', 'end').strip()
        if text:
            self.app.clipboard_clear(); self.app.clipboard_append(text); self.status.set('Transcript copied.')

    def open_result(self):
        ids = self.tree.selection()
        folder = self.items.get(ids[0], {}).get('folder') if ids else None
        folder = Path(folder or (Path(self.output.get()) / 'Transcripts'))
        folder.mkdir(parents=True, exist_ok=True)
        if os.name == 'nt':
            os.startfile(str(folder))
        else:
            subprocess.Popen(['open' if sys.platform == 'darwin' else 'xdg-open', str(folder)],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def pump(self):
        if self.closed:
            return
        try:
            for _ in range(150):
                kind, value = self.events.get_nowait()
                if kind == 'idle':
                    self.busy = False
                elif kind == 'setup':
                    self.setup_status.set(value)
                    if self.requested: self.status.set(value)
                elif kind == 'setup_done':
                    self.requested=None
                    self.sync_choice()
                    self.setup_status.set('Ready · '+speech_choice.summary(value)+' · '+value['speech_device'].upper())
                    self.status.set(self.setup_status.get())
                elif kind == 'setup_error':
                    self.sync_choice()
                    self.setup_status.set(value)
                    self.status.set('Speech setup incomplete. Use Advanced → Retry speech setup. '+value[:180])
                elif kind in ('progress', 'summary'):
                    self.status.set(value)
                    match = re.search(r'Transcribing: ([\d.]+)%', value)
                    if match:
                        self.progress['value'] = float(match[1])
                elif kind in ('item_status', 'item_error'):
                    ident, text = value
                    if ident in self.items:
                        self.items[ident]['state'] = 'Failed' if kind == 'item_error' else text
                        if kind == 'item_error':
                            self.items[ident]['error'] = text
                        self.tree.set(ident, 'state', self.items[ident]['state'])
                elif kind == 'result':
                    ident, data, result = value
                    self.items[ident].update({'data': data, 'folder': result['folder'], 'title': data['title'],
                                             'state': 'No speech' if data.get('status') == 'no_speech' else ('Cached' if data.get('cached') else 'Complete')})
                    self.tree.item(ident, values=(data['title'], self.items[ident]['state'], self.items[ident]['source']))
                    self.tree.selection_set(ident); self.preview_selected(); self.progress['value'] = 100
        except queue.Empty:
            pass
        if self.busy and hasattr(self.app,'stop_capture_btn'):
            self.app.stop_capture_btn.configure(state='normal')
        self.app.after(100, self.pump)

    def close(self):
        self.closed = True
        self.stop_event.set()
        self.save()


def attach(app, scroller_class):
    app.transcript_page = TranscriptPage(app, scroller_class)
    return app.transcript_page
