"""Setup dialog links, clipboard fallback and keyboard access. Needs a display (Xvfb works)."""
import os
from pathlib import Path
import sys
import pytest
APP=Path(__file__).resolve().parents[1];sys.path.insert(0,str(APP))
from vsc_mcp import autofill


def walk(widget):
    for child in widget.winfo_children():
        yield child
        yield from walk(child)


@pytest.fixture
def dialog(monkeypatch):
    import tkinter as tk
    from vsc_mcp.gui import ConnectionPage
    try:root=tk.Tk()
    except tk.TclError:pytest.skip('A display is required for the setup dialog')
    root.withdraw();obj=ConnectionPage.__new__(ConnectionPage);obj.app=root;obj.detail=tk.StringVar()
    calls=[];monkeypatch.setattr(autofill,'open_extensions_page',lambda browser:calls.append(browser))
    win=obj.show_helper_setup({'status':'Native connection ready','folder':str(APP/'browser-helper/extension')})
    root.update()
    yield root,win,obj,calls
    root.destroy()


@pytest.mark.parametrize('browser,url',[('Chrome','chrome://extensions'),('Edge','edge://extensions')])
def test_extension_urls_match_browser(browser,url):
    assert autofill.extensions_page_url(browser)==url


def test_unknown_browser_refused():
    with pytest.raises(ValueError):autofill.extensions_page_url('Other')


def test_open_browser_is_an_inline_url_not_a_button(dialog):
    from tkinter import ttk
    root,win,_,_=dialog
    names=[str(w.cget('text')) for w in walk(win) if isinstance(w,ttk.Button)]
    assert 'Open Chrome extensions' not in names and 'Open Edge extensions' not in names
    assert 'Copy folder path' in names
    for url in ['chrome://extensions','edge://extensions']:
        links=[w for w in walk(win) if isinstance(w,ttk.Label) and str(w.cget('text'))==url]
        assert len(links)==1 and str(links[0].cget('cursor'))=='hand2'
        assert links[0].bind('<Return>') and links[0].bind('<space>')


@pytest.mark.parametrize('browser,url',[('Chrome','chrome://extensions'),('Edge','edge://extensions')])
def test_click_opens_matching_browser_and_copies_url(dialog,browser,url):
    from tkinter import ttk
    root,win,_,calls=dialog
    link=next(w for w in walk(win) if isinstance(w,ttk.Label) and str(w.cget('text'))==url)
    link.event_generate('<Button-1>');root.update()
    assert calls==[browser]
    assert root.clipboard_get()==url


def test_copy_url_does_not_launch_browser(dialog):
    from tkinter import ttk
    root,win,_,calls=dialog
    links=[w for w in walk(win) if isinstance(w,ttk.Label) and str(w.cget('text'))=='Copy URL']
    assert len(links)==2
    for link,url in zip(links,['chrome://extensions','edge://extensions']):
        link.event_generate('<Button-1>');root.update()
        assert root.clipboard_get()==url
    assert not calls


def test_failed_launch_leaves_usable_copied_url(dialog,monkeypatch):
    from tkinter import ttk
    root,win,obj,_=dialog
    def fail(_):raise OSError('Browser missing')
    monkeypatch.setattr(autofill,'open_extensions_page',fail)
    win.destroy()
    win=obj.show_helper_setup({'status':'ready','folder':str(APP/'browser-helper/extension')});root.update()
    link=next(w for w in walk(win) if isinstance(w,ttk.Label) and str(w.cget('text'))=='edge://extensions')
    link.event_generate('<Button-1>');root.update()
    assert root.clipboard_get()=='edge://extensions'
    strings=[root.getvar(str(w.cget('textvariable'))) for w in walk(win) if isinstance(w,ttk.Label) and str(w.cget('textvariable'))]
    assert any('Could not open Edge automatically' in str(s) for s in strings)


def test_close_and_last_step_fit_in_dialog(dialog):
    from tkinter import ttk
    root,win,_,_=dialog
    for size in ['760x680','680x640']:
        win.geometry(size);root.update()
        buttons=[w for w in walk(win) if isinstance(w,ttk.Button) and str(w.cget('text'))=='Close']
        close=buttons[0]
        assert close.winfo_rooty()+close.winfo_height()<=win.winfo_rooty()+win.winfo_height()
