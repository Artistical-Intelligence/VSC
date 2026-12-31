"""Real Chromium DOM fixtures matching the supplied forms; no live account access."""
import json
from pathlib import Path
import shutil
import sys
import pytest
playwright=pytest.importorskip('playwright.sync_api')
APP=Path(__file__).resolve().parents[1];sys.path.insert(0,str(APP))
JS=(APP/'browser-helper/extension/form.js').read_text()
DATA={'name':'Video Screenshot Compiler','description':'Local video evidence tools.',
      'provider':'ChatGPT','endpoint':'https://vsc-fixture.trycloudflare.com/mcp',
      'origin':'https://vsc-fixture.trycloudflare.com','acknowledge_risk':True}
CHAT='''<div role="dialog"><h2>Add custom MCP server</h2>
<label for="name">Name</label><input id="name" placeholder="Custom Tool">
<label for="desc">Description (optional)</label><textarea id="desc" placeholder="Explain what it does in a few words"></textarea>
<div><button id="server" role="tab">Server URL</button><button id="tunnel" role="tab">Tunnel</button></div>
<input id="endpoint" placeholder="https://example.com/mcp">
<label for="auth">Authentication</label><select id="auth"><option>None</option><option>OAuth</option></select>
<div><input type="checkbox" id="ack"><label for="ack">I understand and want to continue</label><p>Only connect to MCP servers you trust.</p></div>
<label><input type="checkbox" id="other">Unrelated consent</label>
<button id="submit">Create as a plugin</button></div>
<script>window.submitted=0; document.getElementById('submit').onclick=()=>window.submitted++;</script>'''
CLAUDE='''<div role="dialog"><h2>Add custom connector</h2>
<input id="name" placeholder="Name"><div>Shown in the connectors list.</div>
<input id="endpoint" placeholder="MCP server URL"><div>The HTTPS address where the server accepts MCP requests.</div>
<button id="submit">Continue</button></div><script>window.submitted=0;document.getElementById('submit').onclick=()=>window.submitted++;</script>'''
AUTH='''<div role="dialog"><h2>Add custom connector</h2>
<label for="auth">Authentication</label><select id="auth"><option>No sign in</option><option>Sign in now</option><option>Sign in when needed</option></select>
<label for="client">OAuth client</label><select id="client"><option>Use Claude’s published identity (Recommended)</option><option>Register automatically</option><option>Use your own OAuth client</option></select>
<button id="submit">Add</button></div>'''

@pytest.fixture(scope='module')
def browser():
    executable=shutil.which('chromium')
    if not executable:pytest.skip('Chromium is required for DOM tests')
    with playwright.sync_playwright() as p:
        b=p.chromium.launch(executable_path=executable,headless=True,args=['--no-sandbox'])
        yield b;b.close()

@pytest.fixture
def page(browser):
    p=browser.new_page(viewport={'width':1100,'height':900});yield p;p.close()

def open_form(page,html,url='https://chatgpt.com/plugins'):
    # Offline DOM fixtures: provider URLs are not navigated or contacted. Supply only
    # the location facts used by the adapter; browser permissions/live DOM remain separate checks.
    from urllib.parse import urlsplit
    u=urlsplit(url)
    location={'href':url,'protocol':u.scheme+':','host':u.netloc,'pathname':u.path,'origin':u.scheme+'://'+u.netloc}
    page.set_content('<base href="'+url.replace('&','&amp;').replace('"','&quot;')+'">'+html)
    page.evaluate('(location)=>{'+JS+'}',location)

def fill(page,data=DATA,replace=False):
    return page.evaluate('([d,r])=>__vscFormHelper.fill(d,r)',[data,replace])


def test_chatgpt_exact_fields_and_authorized_checkbox(page):
    open_form(page,CHAT)
    result=fill(page)
    assert page.locator('#name').input_value()==DATA['name']
    assert page.locator('#endpoint').input_value()==DATA['endpoint']
    assert page.locator('#desc').input_value()==DATA['description']
    assert page.locator('#auth').input_value()=='OAuth'
    assert page.locator('#ack').is_checked() and not page.locator('#other').is_checked()
    assert not result['submitted'] and page.evaluate('window.submitted')==0
    assert 'I understand and want to continue' in result['filled']
    assert result['warnings']==[]


def test_claude_initial_exact_fields(page):
    open_form(page,CLAUDE,'https://claude.ai/new#customize/connectors')
    result=fill(page,{**DATA,'provider':'Claude'})
    assert page.locator('#endpoint').input_value()==DATA['endpoint']
    assert page.locator('#name').input_value()==DATA['name']
    assert page.evaluate('window.submitted')==0 and 'Click Continue' in result['next']


def test_claude_later_authentication_screen(page):
    open_form(page,AUTH,'https://claude.ai/new#customize/connectors')
    result=fill(page,{**DATA,'provider':'Claude'})
    assert page.locator('#auth').input_value()=='Sign in now'
    assert page.locator('#client').input_value()=='Register automatically'
    assert result['warnings']==[]


def test_preserve_nonempty_fields_transactional(page):
    open_form(page,CHAT)
    page.locator('#endpoint').fill('https://other.example/mcp')
    with pytest.raises(Exception,match='already contains'):fill(page)
    assert page.locator('#name').input_value()=='' and not page.locator('#ack').is_checked()
    result=fill(page,replace=True)
    assert page.locator('#endpoint').input_value()==DATA['endpoint'] and result['filled']


def test_hidden_duplicate_fields_ignored(page):
    open_form(page,CHAT+'<div hidden><label>Name<input placeholder="Custom Tool"></label><input placeholder="https://example.com/mcp"></div>')
    assert fill(page)['filled']


def test_multiple_dialogs_refused(page):
    open_form(page,CHAT+CHAT)
    with pytest.raises(Exception,match='Multiple connector'):fill(page)


def test_unrelated_page_not_read_or_filled(page):
    open_form(page,'<textarea id="chat">do something</textarea><input placeholder="Name">')
    assert page.evaluate('__vscFormHelper.probe().kind')=='provider'
    with pytest.raises(Exception,match='Click ChatGPT setup'):fill(page)
    assert page.locator('#chat').input_value()=='do something'


def test_lookalike_host_refused(page):
    open_form(page,CHAT,'https://chatgpt.com.evil.example/plugins')
    assert page.evaluate('__vscFormHelper.probe().kind')=='unsupported'
    with pytest.raises(Exception,match='does not match'):fill(page)


def test_page_rejects_programmatic_value_reported(page):
    open_form(page,CHAT+'<script>document.getElementById("endpoint").addEventListener("input",e=>e.target.value="");</script>')
    with pytest.raises(Exception,match='did not retain'):fill(page)
    assert not page.locator('#ack').is_checked()


def test_inputs_fire_react_style_events(page):
    open_form(page,CHAT+'<script>window.events=[];document.getElementById("endpoint").addEventListener("input",e=>events.push(e.target.value));</script>')
    fill(page);assert page.evaluate('window.events')==[DATA['endpoint']]


def test_aria_checkbox_not_toggled_twice(page):
    s=CHAT.replace('<input type="checkbox" id="ack"><label for="ack">I understand and want to continue</label>',
     '<button id="ack" role="checkbox" aria-checked="false" aria-label="I understand and want to continue" onclick="this.setAttribute(\'aria-checked\',this.getAttribute(\'aria-checked\')===\'true\'?\'false\':\'true\')">✓</button>')
    open_form(page,s)
    fill(page);fill(page)
    assert page.locator('#ack').get_attribute('aria-checked')=='true'


def test_radix_style_oauth_dropdown(page):
    s=CHAT.replace('<select id="auth"><option>None</option><option>OAuth</option></select>',
      '<button id="auth" role="combobox" aria-labelledby="authlabel" aria-controls="options" onclick="document.getElementById(\'options\').hidden=false">None</button>')
    s=s.replace('<label for="auth">','<label for="auth" id="authlabel">')
    s+='''<div id="options" role="listbox" hidden><div role="option" onclick="document.getElementById('auth').textContent='OAuth';this.parentElement.hidden=true">OAuth</div></div>'''
    open_form(page,s);r=fill(page)
    assert 'OAuth' in r['filled'] and page.locator('#auth').inner_text()=='OAuth'


def test_pairing_only_current_origin_flow_and_provider(page):
    f='f'*32
    html=f'''<h1>Connect Video Screenshot Compiler</h1><form method="post" action="/authorize"><input type="hidden" name="flow" value="{f}"><label>One-time pairing code<input type="password" name="pairing_code"></label><button>Approve this connection</button></form>'''
    url=DATA['origin']+'/authorize?redirect_uri=https%3A%2F%2Fchatgpt.com%2Fconnector%2Foauth%2Ffixture'
    open_form(page,html,url)
    assert page.evaluate('__vscFormHelper.probe().kind')=='pairing'
    data={**DATA,'pairing_code':'z'*24,'flow':f}
    result=page.evaluate('d=>__vscFormHelper.fillPair(d)',data)
    assert page.locator('[name=pairing_code]').input_value()=='z'*24 and not result['submitted']
    with pytest.raises(Exception,match='not the authorization'):
        page.evaluate('d=>__vscFormHelper.fillPair(d)',{**data,'flow':'other'})


def test_missing_auth_not_false_success(page):
    open_form(page,CHAT.replace('<select id="auth"><option>None</option><option>OAuth</option></select>','<div>Changed widget</div>'))
    r=fill(page);assert 'OAuth' not in r['filled'] and r['warnings']


def test_nested_role_and_native_checkbox_are_one_control(page):
    html=CHAT.replace('<input type="checkbox" id="ack"><label for="ack">I understand and want to continue</label>',
      '<div role="checkbox" aria-checked="false" aria-label="I understand and want to continue" id="logical" onclick="this.setAttribute(\'aria-checked\',\'true\')"><input type="checkbox" id="ack"></div><label for="logical">I understand and want to continue</label>')
    open_form(page,html);r=fill(page)
    assert page.locator('#logical').get_attribute('aria-checked')=='true'
    assert 'I understand and want to continue' in r['filled']
    assert not page.locator('#other').is_checked()


def test_radix_hidden_form_proxy_is_not_a_second_checkbox(page):
    html=CHAT.replace('<input type="checkbox" id="ack"><label for="ack">I understand and want to continue</label>',
      '<button type="button" role="checkbox" aria-checked="false" id="logical" aria-label="I understand and want to continue" onclick="this.setAttribute(\'aria-checked\',\'true\')"></button><input type="checkbox" id="ack" aria-hidden="true" style="opacity:0;position:absolute;pointer-events:none"><label for="logical">I understand and want to continue</label>')
    open_form(page,html);r=fill(page)
    assert page.locator('#logical').get_attribute('aria-checked')=='true'
    assert not page.locator('#other').is_checked()


def test_two_genuine_acknowledgments_still_refused(page):
    html=CHAT.replace('<button id="submit">','<label><input type="checkbox" id="second">I understand and want to continue</label><button id="submit">')
    open_form(page,html)
    with pytest.raises(Exception,match='Multiple consent'):fill(page)
    assert page.evaluate('window.submitted')==0


def test_automatic_pairing_content_script_fills_without_submission(page):
    url='https://vsc-fixture.trycloudflare.com/authorize?redirect_uri=https%3A%2F%2Fchatgpt.com%2Fconnector_platform%2Foauth_redirect&client_id=abc'
    html='''<h1>Connect Video Screenshot Compiler</h1><form method="post" action="/authorize">
    <input name="flow" type="hidden" value="fixture-flow-1234567890"><input name="pairing_code" type="password">
    <small id="vsc-pair-status"></small><button type="submit">Approve connection</button></form>
    <script>window.submitted=0;document.querySelector('form').onsubmit=e=>{e.preventDefault();window.submitted++;};</script>'''
    open_form(page,html,url)
    page.evaluate('''() => {globalThis.chrome={runtime:{sendMessage:async m=>({ok:true,value:{
      provider:'ChatGPT',origin:'https://vsc-fixture.trycloudflare.com',page_url:m.page_url,
      flow:m.flow,pairing_code:'fixture_one_time_code_1234567',expires_in:300,flow_verified:true}})}};}''')
    page.evaluate('(async()=>{'+(APP/'browser-helper/extension/pairing.js').read_text()+'})()')
    assert page.locator('input[name=pairing_code]').input_value()=='fixture_one_time_code_1234567'
    assert page.evaluate('window.submitted')==0
    page.wait_for_function("document.getElementById('vsc-pair-status').textContent.includes('Approve')")


def test_automatic_pairing_failure_never_submits(page):
    url='https://vsc-fixture.trycloudflare.com/authorize?redirect_uri=https%3A%2F%2Fclaude.ai%2Fapi%2Fmcp%2Fauth_callback'
    html='''<h1>Connect Video Screenshot Compiler</h1><form method="post" action="/authorize">
    <input name="flow" type="hidden" value="fixture-flow-1234567890"><input name="pairing_code" type="password">
    <small id="vsc-pair-status"></small><button>Approve connection</button></form>'''
    open_form(page,html,url)
    page.evaluate("globalThis.chrome={runtime:{sendMessage:async()=>({ok:false,error:'VSC address changed.'})}}")
    page.evaluate('(async()=>{'+(APP/'browser-helper/extension/pairing.js').read_text()+'})()')
    assert not page.locator('input[name=pairing_code]').input_value()
    assert 'address changed' in page.locator('#vsc-pair-status').inner_text()
