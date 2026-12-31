"""Offline Claude direct-link and DOM regressions. No provider account is contacted."""
from pathlib import Path
import pytest
from test_autofill_browser import browser, page, open_form, fill, DATA, CLAUDE, AUTH

APP = Path(__file__).resolve().parents[1]
DIRECT = 'https://claude.ai/new?modal=add-custom-connector#customize/connectors'
NAV = (APP/'browser-helper/extension/navigation.js').read_text()
CLAUDE_DATA = {**DATA, 'provider': 'Claude'}


def open_claude(page, html):
    open_form(page, html, DIRECT)
    from urllib.parse import urlsplit
    u=urlsplit(DIRECT)
    page.evaluate('(location)=>{'+NAV+'}', {'protocol':'https:', 'host':'claude.ai',
      'pathname':'/new', 'search':u.query, 'hash':'#'+u.fragment, 'href':DIRECT, 'origin':'https://claude.ai'})


@pytest.mark.parametrize('tag', ['h4','h5','h6','div','span','p'])
def test_plain_or_non_h123_title_is_recognized(page, tag):
    open_claude(page, CLAUDE.replace('<h2>', '<'+tag+'>').replace('</h2>', '</'+tag+'>'))
    assert page.evaluate('__vscFormHelper.probe().kind') == 'connection'
    assert page.evaluate('__vscSetupNavigator.step().state') == 'ready'
    assert fill(page, CLAUDE_DATA)['submitted'] is False
    assert page.locator('#endpoint').input_value() == DATA['endpoint']
    assert page.evaluate('window.submitted') == 0


def test_dialog_accessible_label_without_heading(page):
    html=CLAUDE.replace('role="dialog"','role="dialog" aria-label="Add custom connector"').replace('<h2>Add custom connector</h2>','')
    open_claude(page,html)
    assert page.evaluate('__vscFormHelper.probe().kind')=='connection'
    fill(page, CLAUDE_DATA)
    assert page.locator('#name').input_value()==DATA['name']


def test_dialog_aria_labelledby_plain_element(page):
    html=CLAUDE.replace('role="dialog"','role="dialog" aria-labelledby="connector-title"').replace('<h2>Add custom connector</h2>','<div id="connector-title"><span>Add custom</span> <span>connector</span></div>')
    open_claude(page,html)
    assert page.evaluate('__vscSetupNavigator.step().state')=='ready'
    fill(page, CLAUDE_DATA)
    assert page.locator('#endpoint').input_value()==DATA['endpoint']


def test_exact_fields_and_continue_identify_unnamed_modal(page):
    open_claude(page,CLAUDE.replace('<h2>Add custom connector</h2>',''))
    assert page.evaluate('__vscFormHelper.probe().kind')=='connection'
    fill(page, CLAUDE_DATA)
    assert page.locator('#name').input_value()==DATA['name']


def test_standalone_direct_link_form_without_dialog_role(page):
    html=CLAUDE.replace('<div role="dialog">','<form onsubmit="event.preventDefault();window.submitted++">').replace('</div><script>','</form><script>').replace('<h2>Add custom connector</h2>','<div>Add custom connector</div>')
    open_claude(page,html)
    assert page.evaluate('__vscFormHelper.probe().kind')=='connection'
    assert fill(page, CLAUDE_DATA)['submitted'] is False
    assert page.evaluate('window.submitted')==0


def test_direct_setup_url_is_used_by_program_and_extension():
    import sys
    sys.path.insert(0,str(APP))
    from vsc_mcp.providers import PROVIDERS
    assert PROVIDERS['Claude']['url']==DIRECT
    assert DIRECT in (APP/'browser-helper/extension/background.js').read_text()
    assert DIRECT.replace('&','&amp;') in (APP/'browser-helper/extension/popup.html').read_text()


@pytest.mark.parametrize('hidden', ['hidden','inert','aria-hidden="true"','style="display:none"'])
def test_hidden_stale_dialog_is_not_counted(page,hidden):
    open_claude(page,CLAUDE+'<section '+hidden+'>'+CLAUDE+'</section>')
    assert page.evaluate('__vscFormHelper.probe().kind')=='connection'
    fill(page,CLAUDE_DATA)
    assert page.locator('#endpoint').first.input_value()==DATA['endpoint']


def test_nested_modal_wrappers_are_one_form(page):
    html='<div role="dialog" aria-label="Settings"><h1>Connectors</h1><div aria-modal="true">'+CLAUDE+'</div></div>'
    open_claude(page,html)
    assert page.evaluate('__vscSetupNavigator.step().state')=='ready'
    fill(page,CLAUDE_DATA)
    assert page.locator('#endpoint').input_value()==DATA['endpoint']
    assert page.evaluate('window.submitted')==0


def test_settings_shell_behind_portaled_form_is_not_a_blocker(page):
    settings='<div role="dialog" aria-label="Connectors"><h1>Connectors</h1><button onclick="window.settingsClicked=true">Add</button></div>'
    open_claude(page,settings+CLAUDE)
    assert page.evaluate('__vscSetupNavigator.step().state')=='ready'
    fill(page,CLAUDE_DATA)
    assert page.evaluate('window.settingsClicked') is None


def test_nested_html_form_is_not_a_second_dialog(page):
    html=CLAUDE.replace('<input id="name"','<form onsubmit="event.preventDefault();window.submitted++"><input id="name"').replace('<button id="submit">Continue</button>','<button id="submit">Continue</button></form>')
    open_claude(page,html)
    assert page.evaluate('__vscSetupNavigator.step().state')=='ready'
    fill(page,CLAUDE_DATA)
    assert page.evaluate('window.submitted')==0


@pytest.mark.parametrize('name', ['Delete connector','Sign in','Confirm payment'])
def test_unrelated_modal_never_filled_or_dismissed(page,name):
    html=CLAUDE+'<div role="dialog"><h2>'+name+'</h2><input id="unrelated" placeholder="Name"><button onclick="window.wrong=true">Continue</button></div>'
    open_claude(page,html)
    assert page.evaluate('__vscFormHelper.probe().kind')=='blocked'
    assert page.evaluate('__vscSetupNavigator.step().state')=='blocked'
    with pytest.raises(Exception,match='other dialog'):fill(page,CLAUDE_DATA)
    assert page.locator('#name').input_value()==''
    assert page.locator('#unrelated').input_value()==''
    assert page.evaluate('window.wrong') is None


def test_edit_form_is_not_treated_as_add_without_title(page):
    html=CLAUDE.replace('Add custom connector','Edit custom connector')
    open_claude(page,html)
    assert page.evaluate('__vscFormHelper.probe().kind')=='blocked'
    with pytest.raises(Exception): fill(page,CLAUDE_DATA)
    assert page.locator('#endpoint').input_value()==''


@pytest.mark.parametrize('skeleton',['','Loading…','<span role="progressbar" aria-label="Loading"></span>'])
def test_direct_modal_hydration_waits_then_recognizes(page,skeleton):
    open_claude(page,'<div role="dialog" id="hydrating">'+skeleton+'</div>')
    assert page.evaluate('__vscFormHelper.probe().kind')=='loading'
    assert page.evaluate('__vscSetupNavigator.step().state')=='pending'
    page.locator('#hydrating').evaluate('(el)=>el.innerHTML="<div>Add custom connector</div><input placeholder=Name>"')
    assert page.evaluate('__vscFormHelper.probe().kind')=='loading'
    page.locator('#hydrating').evaluate('(el)=>el.innerHTML="<div>Add custom connector</div><input id=name placeholder=Name><input id=endpoint placeholder=\\\"MCP server URL\\\"><button id=submit>Continue</button>"')
    assert page.evaluate('__vscSetupNavigator.step().state')=='ready'
    fill(page,CLAUDE_DATA)
    assert page.locator('#endpoint').input_value()==DATA['endpoint']


def test_wait_for_direct_modal_does_not_click_background_add(page):
    open_claude(page,'<h1>Connectors</h1><button onclick="window.wrong=true">Add</button>')
    assert page.evaluate('__vscSetupNavigator.step().state')=='pending'
    assert page.evaluate('window.wrong') is None


def test_actual_duplicate_forms_still_block(page):
    open_claude(page,CLAUDE+CLAUDE)
    with pytest.raises(Exception,match='Multiple connector'):fill(page,CLAUDE_DATA)


def test_existing_claude_authentication_not_replaced_by_direct_link(page):
    open_claude(page,AUTH)
    assert page.evaluate('__vscSetupNavigator.step().state')=='ready'
    assert page.evaluate('__vscFormHelper.probe().kind')=='authentication'
    fill(page,CLAUDE_DATA)
    assert page.locator('#client').input_value()=='Register automatically'


def test_raw_chat_text_and_inputs_are_not_a_connector_form(page):
    html='<div contenteditable="true"><h2>Add custom connector</h2><input placeholder="Name"><input placeholder="MCP server URL"><button>Continue</button></div>'
    open_claude(page,html)
    assert page.evaluate('__vscFormHelper.probe().kind')=='loading'
    with pytest.raises(Exception,match='Loading'): fill(page,CLAUDE_DATA)
    assert page.locator('input').first.input_value()==''


def test_frontmost_settings_modal_still_blocks_filling(page):
    overlay='<div role="dialog" aria-label="Settings" style="position:fixed;inset:0;z-index:999;background:white"><h1>Settings</h1><button>Done</button></div>'
    open_claude(page,CLAUDE+overlay)
    assert page.evaluate('__vscFormHelper.probe().kind')=='blocked'
    with pytest.raises(Exception,match='other dialog'):fill(page,CLAUDE_DATA)
    assert page.locator('#name').input_value()==''


def test_popup_fill_waits_for_a_delayed_claude_form(page):
    from test_autofill_url_errors import popup,click_fill,status
    popup(page,tabs=[{'id':7,'url':DIRECT,'status':'complete'}])
    page.evaluate('''() => {
      const orig=chrome.scripting.executeScript;let n=0;
      chrome.scripting.executeScript=async opts=>{
        if(opts.args?.[0]==='probe' && ++n<=2) {
          fixture.calls.push(['hydration_wait']);
          return [{result:{ok:true,value:{kind:'loading',provider:'Claude',note:'Loading Claude connector form…'}}}];
        }
        return orig(opts);
      };
    }''')
    click_fill(page)
    assert status(page).startswith('Filled.')
    assert page.evaluate('fixture.calls.filter(c=>c[0]==="hydration_wait").length')==2
    assert page.evaluate('fixture.calls.find(c=>c[0]==="filled")[2].provider')=='Claude'


def test_popup_unrelated_dialog_does_not_fill(page):
    from test_autofill_url_errors import popup,click_fill,status,call_names
    popup(page,tabs=[{'id':7,'url':DIRECT,'status':'complete'}],probe={
       'kind':'blocked','provider':'Claude','note':'Close the other dialog, then retry.'})
    click_fill(page)
    assert status(page)=='Close the other dialog, then retry.'
    assert 'filled' not in call_names(page)
