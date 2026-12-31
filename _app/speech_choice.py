"""One-time, local, opt-in recommendation. Never runs on importing the module."""
from __future__ import annotations
import json
import os
import re
import subprocess

from speech_models import DEFAULT_MODEL, MODELS

TURBO = 'turbo-q5'
FASTER = 'large-v3-turbo'
LABELS = {DEFAULT_MODEL:'Low memory  ·  Small Q8',TURBO:'High accuracy  ·  Turbo Q5',
          FASTER:'Faster-Whisper  ·  Turbo INT8'}


def summary(prefs):
    m = prefs['speech_model']
    return ('Automatic  ·  ' if prefs['speech_choice']=='automatic' else '') + LABELS.get(m,m)


def detect_windows():
    """Only called from the explicit Detect button. No serial numbers or saved hardware profile."""
    if os.name != 'nt':
        raise OSError('Automatic recommendations are available on Windows.')
    script = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$c = Get-CimInstance Win32_ComputerSystem -Property Model,TotalPhysicalMemory
$p = Get-CimInstance Win32_Processor -Property Name | Select-Object -First 1
$g = @(Get-CimInstance Win32_VideoController -Property Name | ForEach-Object { $_.Name })
[pscustomobject]@{model=$c.Model;cpu=$p.Name;gpu=$g;ram=[Math]::Round($c.TotalPhysicalMemory/1GB,1)} | ConvertTo-Json -Compress
"""
    exe = os.path.join(os.environ.get('SystemRoot',r'C:\Windows'),'System32','WindowsPowerShell','v1.0','powershell.exe')
    result = subprocess.run([exe,'-NoProfile','-NonInteractive','-Command',script],
        capture_output=True,encoding='utf-8',errors='replace',timeout=15,check=True,
        creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
    hw = json.loads(result.stdout.strip().lstrip('\ufeff'))
    return dict(model=str(hw['model'] or ''),cpu=str(hw['cpu'] or ''),
                gpu=', '.join(str(x) for x in hw['gpu'] if x),ram=float(hw['ram']))


def recommend(hw):
    ram = float(hw.get('ram') or 0)
    cpu, gpu = str(hw.get('cpu','')).lower(), str(hw.get('gpu','')).lower()
    if ram < 14:
        return DEFAULT_MODEL,'cpu','Small keeps memory use down on this PC.'
    # Prefer the detected processor and GPU over a marketing name reused across generations.
    newer_ultra = bool(re.search(r'ultra.*\b(?:25[68]v|355)\b',cpu))
    modern_intel = bool(re.search(r'\barc\b',gpu)) or (newer_ultra and 'intel' in gpu)
    discrete = bool(re.search(r'geforce.*rtx|radeon.*(?:rx [56789]\d{3}|[6789]\d0m)',gpu))
    if modern_intel or discrete:
        return TURBO,'vulkan','Turbo favors accuracy and speed on this graphics hardware.'
    if 'iris' in gpu or 'radeon' in gpu or 'geforce' in gpu:
        return DEFAULT_MODEL,'vulkan','Small saves memory and can use these graphics.'
    return DEFAULT_MODEL,'cpu','No recognized graphics profile. Small is the conservative choice.'


def choose(parent,prefs,installed):
    import tkinter as tk
    from tkinter import ttk
    from queue import Queue,Empty
    from threading import Thread
    win=tk.Toplevel(parent)
    win.withdraw()
    win.title('Speech recognition')
    win.transient(parent)
    box=ttk.Frame(win,padding=(20,16))
    box.pack(fill='both',expand=True)
    old=prefs['speech_model']
    keep=old not in LABELS and old not in ('tiny','base','small') and installed(old)
    initial=old if keep or old in LABELS else DEFAULT_MODEL
    selected=tk.StringVar(win,value=initial)
    graphics=tk.BooleanVar(win,value=prefs['speech_device']=='vulkan')
    cuda=tk.BooleanVar(win,value=prefs['speech_device']=='cuda')
    info=tk.StringVar(win,value='No hardware check has run in this window.')
    status=tk.StringVar(win)
    choice=[prefs['speech_choice'] or ('existing' if keep else 'default')]
    result=[]
    events=Queue()

    ttk.Label(box,text='Choose a transcription model',font=('Segoe UI',15,'bold')).pack(anchor='w')
    ttk.Label(box,text='Small Q8 is the default. You can change your choice in Create Files.',wraplength=500).pack(anchor='w',pady=(3,12))
    panel=ttk.LabelFrame(box,text='Optional recommendation',padding=10)
    panel.pack(fill='x')
    ttk.Label(panel,text='May we check this PC’s model, processor, graphics and RAM? The check runs locally, saves no hardware details and runs no benchmarks.',wraplength=470).pack(anchor='w')
    def center():
        win.update_idletasks()
        x=max(0,(win.winfo_screenwidth()-win.winfo_reqwidth())//2)
        y=max(0,(win.winfo_screenheight()-win.winfo_reqheight()-80)//2)
        win.geometry(f'+{x}+{y}')

    def update(manual=False):
        if manual:
            choice[0]='manual'
        m=selected.get()
        advanced.pack_forget()
        vbox.pack_forget()
        if m in (DEFAULT_MODEL,TURBO):
            vbox.pack(anchor='w',fill='x')
        elif m==FASTER:
            advanced.pack(anchor='w')
        ready=installed(m)
        state='Ready on this computer' if ready else MODELS[m]['size']+' model download'
        if m in (DEFAULT_MODEL,TURBO):
            if not ready and not installed(DEFAULT_MODEL):
                state += '  ·  CPU runtime and speech filter up to 11 MB'
            if ready and not graphics.get(): state += '  ·  No download needed'
            if graphics.get(): state += '  ·  Vulkan up to 18 MB'
        status.set(state)
        save.configure(text='Use recommendation' if choice[0]=='automatic' else 'Use this choice')
    def poll():
        try:
            hw=events.get_nowait()
        except Empty:
            win.after(100,poll)
            return
        detect.configure(state='normal')
        save.configure(state='normal')
        for button in controls:
            button.configure(state='normal')
        if hw is None:
            info.set('Could not read the hardware. Your current choice is unchanged.')
            return
        model,device,reason=recommend(hw)
        selected.set(model)
        graphics.set(device=='vulkan')
        choice[0]='automatic'
        info.set(' · '.join(filter(None,[hw['model'],hw['cpu'],hw['gpu'],f"{hw['ram']:g} GB RAM"]))+
                 '\nRecommended: '+LABELS[model]+'\n'+reason)
        update()
        center()
    def scan():
        def background():
            try: events.put(detect_windows())
            except Exception: events.put(None)
        for button in [detect,save]+controls:
            button.configure(state='disabled')
        info.set('Checking this PC locally…')
        Thread(target=background,daemon=True).start()
        win.after(100,poll)
    detect=ttk.Button(panel,text='Detect and recommend',command=scan)
    detect.pack(anchor='w',pady=(7,3))
    ttk.Label(panel,textvariable=info,wraplength=468).pack(anchor='w')
    radios=ttk.Frame(box)
    radios.pack(fill='x',pady=(10,4))
    controls=[]
    def add(m,label):
        b=ttk.Radiobutton(radios,text=label,value=m,variable=selected,command=lambda:update(True))
        b.pack(anchor='w',pady=2)
        controls.append(b)
    small_size = 'Ready offline' if installed(DEFAULT_MODEL) else '264 MB'
    add(DEFAULT_MODEL,'Low memory   ·   Small Q8   ·   '+small_size+'   (default)')
    add(TURBO,'High accuracy   ·   Large v3 Turbo Q5   ·   574 MB')
    if keep: add(old,'Keep installed model   ·   '+old)
    more=ttk.Frame(box)
    more.pack(fill='x')
    def expand():
        other.pack_forget()
        add(FASTER,'Faster-Whisper   ·   Turbo INT8   ·   about 1.62 GB plus runtime')
    other=ttk.Button(more,text='Other engine…',command=expand)
    other.pack(anchor='w')
    vbox=ttk.Frame(more)
    vk=ttk.Checkbutton(vbox,text='Use graphics acceleration when available',variable=graphics,command=lambda:update(True))
    vk.pack(anchor='w',pady=(5,0))
    ttk.Label(vbox,text='Optional Vulkan support downloads an 18 MB third-party build from DomoticX on GitHub. Leave it off to use the official CPU build only.',wraplength=486).pack(anchor='w')
    advanced=ttk.Checkbutton(more,text='Use NVIDIA CUDA if its libraries are installed',variable=cuda,command=lambda:update(True))
    controls.extend([vk,advanced,other])
    if initial==FASTER: expand()
    ttk.Separator(box).pack(fill='x',pady=10)
    ttk.Label(box,textvariable=status,wraplength=490).pack(anchor='w')
    buttons=ttk.Frame(box)
    buttons.pack(fill='x',pady=(10,0))
    def accept():
        m=selected.get()
        if m in (DEFAULT_MODEL,TURBO):
            device='vulkan' if graphics.get() else 'cpu'
        elif m==FASTER:
            device='cuda' if cuda.get() else 'cpu'
        else:
            device=prefs['speech_device']
        result.append(dict(speech_choice=choice[0],speech_model=m,speech_device=device))
        win.destroy()
    save=ttk.Button(buttons,text='Use this choice',command=accept)
    save.pack(side='right')
    ttk.Button(buttons,text='Cancel' if prefs['speech_choice'] else 'Later',command=win.destroy).pack(side='right',padx=8)
    win.bind('<Escape>',lambda e:win.destroy())
    update()
    center()
    win.deiconify()
    win.grab_set()
    save.focus_set()
    parent.wait_window(win)
    return result[0] if result else None
