"""Offline browser fixtures for bounded setup navigation; no live provider sessions."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import pytest
from test_autofill_browser import browser, page, CHAT, CLAUDE, AUTH, open_form, DATA
APP=Path(__file__).resolve().parents[1]
NAV=(APP/'browser-helper/extension/navigation.js').read_text()

def js_html(value):
    return json.dumps(value).replace('</', '<\\/')


def navigation(page,html,provider='ChatGPT'):
    from urllib.parse import urlsplit
    url='https://chatgpt.com/plugins' if provider=='ChatGPT' else 'https://claude.ai/new#customize/connectors'
    open_form(page,html,url)
    u=urlsplit(url)
    location={'href':url,'protocol':u.scheme+':','host':u.netloc,'pathname':u.path,'hash':'#'+u.fragment if u.fragment else '', 'origin':u.scheme+'://'+u.netloc}
    page.evaluate('(location)=>{'+NAV+'}',location)


def step(page):
    return page.evaluate('__vscSetupNavigator.step()')


def test_direct_chatgpt_form_is_opened_without_submission(page):
    navigation(page,'''<main><h1>Plugins</h1><button id="open">Add custom MCP server</button></main>
    <div id="form"></div>'''+f'''<script>document.getElementById('open').onclick=()=>{{document.getElementById('form').innerHTML={js_html(CHAT)};window.submitted=0;document.getElementById('submit').onclick=()=>window.submitted++;}};</script>''')
    assert step(page)['state']=='clicked'
    assert step(page)['state']=='ready'
    assert page.locator('#name').input_value()==''
    assert page.evaluate('window.submitted')==0


def test_chatgpt_add_menu_then_form(page):
    navigation(page,'''<header><h1>Plugins</h1><button id="plus" aria-label="Add" aria-haspopup="menu" onclick="document.getElementById('menu').hidden=false;this.setAttribute('aria-expanded','true')">+</button></header>
    <div role="menu" id="menu" hidden><button role="menuitem" id="addcustom">Add custom MCP server</button></div><div id="form"></div>'''+f'''<script>document.getElementById('addcustom').onclick=()=>{{document.getElementById('form').innerHTML={js_html(CHAT)};}};</script>''')
    assert step(page)['control']=='add-menu'
    assert step(page)['control']=='custom-form'
    assert step(page)['state']=='ready'


def test_claude_direct_menu_item(page):
    navigation(page,'''<header><h1>Connectors</h1><button id="plus" onclick="document.getElementById('menu').hidden=false">+ Add</button></header>
    <div role="menu" id="menu" hidden><button role="menuitem" id="addcustom">Add custom connector</button></div><div id="form"></div>'''+f'''<script>document.getElementById('addcustom').onclick=()=>{{document.getElementById('form').innerHTML={js_html(CLAUDE)};}};</script>''','Claude')
    assert step(page)['control']=='add-menu'
    assert step(page)['control']=='custom-form'
    assert step(page)['state']=='ready'


def test_claude_custom_web_submenu(page):
    navigation(page,'''<header><h1>Connectors</h1><button id="plus" onclick="document.getElementById('menu').hidden=false">Add</button></header>
    <div role="menu" id="menu" hidden><button role="menuitem" aria-haspopup="menu" id="custom" onclick="document.getElementById('sub').hidden=false;this.setAttribute('aria-expanded','true')">Custom</button></div>
    <div role="menu" id="sub" hidden><button role="menuitem" id="web">Web</button></div><div id="form"></div>'''+f'''<script>document.getElementById('web').onclick=()=>{{document.getElementById('form').innerHTML={js_html(CLAUDE)};}};</script>''','Claude')
    assert step(page)['control']=='add-menu'
    assert step(page)['control']=='custom'
    assert step(page)['control']=='web'
    assert step(page)['state']=='ready'


@pytest.mark.parametrize('html,provider',[(CHAT,'ChatGPT'),(CLAUDE,'Claude'),(AUTH,'Claude')])
def test_existing_form_or_auth_is_not_changed(page,html,provider):
    navigation(page,html,provider)
    before=page.content()
    assert step(page)['state']=='ready'
    assert page.content()==before


def test_unrelated_dialog_blocks_navigation(page):
    navigation(page,'''<header><h1>Plugins</h1><button onclick="window.wrong=true">Add</button></header>
    <div role="dialog"><h2>Delete project</h2><button>Continue</button></div>''')
    assert step(page)['state']=='blocked'
    assert page.evaluate('window.wrong') is None


def test_unrelated_plus_button_not_clicked(page):
    navigation(page,'''<h1>Plugins</h1><section><h2>Billing</h2><button onclick="window.wrong=true">+</button></section>''')
    assert step(page)['state']=='pending'
    assert page.evaluate('window.wrong') is None


def test_ambiguous_add_buttons_not_clicked(page):
    navigation(page,'''<header><h1>Plugins</h1><button onclick="window.wrong=true">+</button><button onclick="window.wrong=true">+</button></header>''')
    assert step(page)['state']=='blocked'
    assert page.evaluate('window.wrong') is None


def test_unknown_controls_are_left_alone(page):
    navigation(page,'''<header><h1>Plugins</h1><button onclick="window.wrong=true">Continue</button><button onclick="window.wrong=true">Create as a plugin</button><button onclick="window.wrong=true">Approve</button></header>''')
    assert step(page)['state']=='pending'
    assert page.evaluate('window.wrong') is None


def test_wrong_route_refused(page):
    navigation(page,'<button>Add custom MCP server</button>')
    page.evaluate('''()=>{globalThis.__vscSetupNavigator=null;}''')
    location={'protocol':'https:','host':'chatgpt.com','pathname':'/c/example','hash':''}
    page.evaluate('(location)=>{'+NAV+'}',location)
    assert step(page)['state']=='blocked'


def test_misleading_host_refused(page):
    navigation(page,'<button>Add custom MCP server</button>')
    page.evaluate('globalThis.__vscSetupNavigator=null')
    page.evaluate('(location)=>{'+NAV+'}',{'protocol':'https:','host':'chatgpt.com.evil.test','pathname':'/plugins','hash':''})
    assert step(page)['state']=='blocked'


def test_open_menu_is_not_toggled_closed(page):
    navigation(page,'''<header><h1>Plugins</h1><button aria-expanded="true" onclick="window.wrong=true">+</button></header><div role="menu"><button role="menuitem" id="custom">Add custom MCP server</button></div>''')
    assert step(page)['control']=='custom-form'
    assert page.evaluate('window.wrong') is None
    assert step(page)['state']=='pending'


def test_submit_button_is_not_used_as_navigation(page):
    navigation(page,'''<form onsubmit="window.wrong=true;return false"><button type="submit">Add custom MCP server</button></form>''')
    assert step(page)['state']=='pending'
    assert page.evaluate('window.wrong') is None


def test_no_web_click_without_custom_context(page):
    navigation(page,'''<h1>Connectors</h1><div role="menu"><button role="menuitem" onclick="window.wrong=true">Web</button></div>''','Claude')
    assert step(page)['state']=='pending'
    assert page.evaluate('window.wrong') is None


def test_menu_is_not_clicked_repeatedly(page):
    navigation(page,'''<header><h1>Plugins</h1><button onclick="window.clicks=(window.clicks||0)+1">+</button></header>''')
    assert step(page)['state']=='clicked'
    for _ in range(10):assert step(page)['state']=='pending'
    assert page.evaluate('window.clicks')==1


def test_worker_request_routing():
    node=shutil.which('node')
    if not node:pytest.skip('Node is needed for offline extension-worker tests')
    p=subprocess.run([node,str(APP/'tests_mcp/test_autofill_navigation_worker.mjs')],capture_output=True,text=True,timeout=30)
    assert p.returncode==0,p.stdout+'\n'+p.stderr


def test_existing_expanded_custom_submenu_is_reused(page):
    navigation(page,'''<h1>Connectors</h1><div role="menu"><button role="menuitem" aria-expanded="true" onclick="window.wrong=true">Custom</button></div>
    <div role="menu"><button role="menuitem" onclick="window.opened=true">Web</button></div>''','Claude')
    assert step(page)['control']=='web'
    assert page.evaluate('window.wrong') is None
    assert page.evaluate('window.opened') is True
