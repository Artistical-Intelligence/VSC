from pathlib import Path
from urllib.parse import urlsplit
import pytest
from test_autofill_browser import browser, page, open_form, DATA, CHAT, CLAUDE, AUTH
APP=Path(__file__).resolve().parents[1]
JS=(APP/'browser-helper/extension/connector_manage.js').read_text()
OLD='https://old-vsc.trycloudflare.com/mcp'
JOB={'provider':'ChatGPT','run_id':'r'*32,'previous_endpoint':OLD,'endpoint':DATA['endpoint']}

def setup(page,html,url='https://chatgpt.com/plugins'):
    open_form(page,html,url)
    u=urlsplit(url)
    page.evaluate('(location)=>{'+JS+'}',{'protocol':'https:','host':u.netloc,'pathname':u.path,'hash':'#'+u.fragment if u.fragment else '', 'href':url, 'origin':'https://'+u.netloc})

def row(endpoint=OLD,name='Video Screenshot Compiler',control='direct',row_id='vsc'):
    button='<button onclick="this.parentElement.remove();window.removed++">Remove</button>'
    if control=='menu':button='<button aria-haspopup="menu" onclick="this.setAttribute(\'aria-expanded\',\'true\');document.getElementById(\'menu\').hidden=false">Options</button>'
    return f'<div id="{row_id}"><span>{name}</span><a href="{endpoint}">{endpoint}</a>{button}</div>'

def listing(content):return '<h1>Plugins</h1>'+content+'<script>window.removed=0;</script>'
def step(page,job=JOB):return page.evaluate('o=>__vscConnectorManage.removeStep(o)',job)

def test_exact_endpoint_removed_and_confirmed(page):
    setup(page,listing(row()))
    assert step(page)['state']=='clicked'
    r=step(page);assert r['state']=='absent' and r['matched']
    assert page.evaluate('window.removed')==1

def test_unrelated_connector_preserved(page):
    setup(page,listing(row()+row('https://elsewhere.test/mcp','Other connector',row_id='other')))
    assert step(page)['state']=='clicked';assert page.locator('#other').count()==1
    assert page.evaluate('window.removed')==1

@pytest.mark.parametrize('endpoint',['https://different.trycloudflare.com/mcp','https://stable.workers.dev/mcp','https://old-vsc.trycloudflare.com.evil.test/mcp'])
def test_same_name_wrong_endpoint_never_removed(page,endpoint):
    setup(page,listing(row(endpoint)))
    assert step(page)['state']=='blocked';assert page.evaluate('window.removed')==0

def test_duplicate_names_are_not_guessed(page):
    setup(page,listing(row()+row(row_id='duplicate')))
    assert step(page)['state']=='blocked';assert page.evaluate('window.removed')==0

def test_hidden_duplicates_are_ignored(page):
    setup(page,listing(row()+'<div hidden>'+row(row_id='hidden')+'</div>'))
    assert step(page)['state']=='clicked';assert page.locator('#hidden').count()==1

def test_existing_global_menu_never_used(page):
    setup(page,listing(row()+'<div role="menu"><button onclick="window.removed++">Delete</button></div>'))
    assert step(page)['state']=='blocked';assert page.evaluate('window.removed')==0

def test_owned_menu_can_remove_verified_old_connector(page):
    menu='<div role="menu" id="menu" hidden><button onclick="document.getElementById(\'vsc\').remove();this.parentElement.hidden=true;window.removed++">Remove</button></div>'
    setup(page,listing(row(control='menu')+menu))
    assert step(page)['step']=='open VSC menu'
    assert step(page)['step']=='remove VSC'
    assert step(page)['state']=='absent'
    assert page.evaluate('window.removed')==1

def test_unrelated_dialog_is_not_approved(page):
    setup(page,listing(row()+'<div role="alertdialog"><h2>Delete other connector</h2><button onclick="window.removed++">Delete</button></div>'))
    assert step(page)['state']=='blocked';assert page.evaluate('window.removed')==0

def test_no_connector_on_first_visit_is_not_identity_proof(page):
    setup(page,listing(''))
    assert step(page)=={'state':'absent','matched':False}

def test_current_address_not_recreated(page):
    setup(page,listing(row(DATA['endpoint'])))
    assert step(page)['state']=='current';assert page.evaluate('window.removed')==0

def test_chat_content_is_never_targeted(page):
    setup(page,listing(row()),'https://chatgpt.com/c/conversation')
    with pytest.raises(Exception,match='Not on connector settings'):step(page)
    assert page.evaluate('window.removed')==0

def test_unknown_identity_not_removed(page):
    setup(page,listing('<div><span>Video Screenshot Compiler</span><button onclick="window.removed++">Remove</button></div>'))
    assert step(page)['state']=='blocked';assert page.evaluate('window.removed')==0

def test_still_loading_list_not_absent(page):
    setup(page,listing('<div role="progressbar">Loading</div>'))
    assert step(page)['state']=='pending'

@pytest.mark.parametrize('provider,html,url',[('ChatGPT',CHAT,'https://chatgpt.com/plugins'),('Claude',CLAUDE,'https://claude.ai/new?modal=add-custom-connector#customize/connectors'),('Claude',AUTH,'https://claude.ai/new#customize/connectors')])
def test_auto_submit_known_form_only(page,provider,html,url):
    setup(page,html,url)
    page.evaluate("() => {window.submitted=0;document.getElementById('submit').onclick=()=>window.submitted++;}")
    r=page.evaluate('([o,d])=>__vscConnectorManage.submit(o,d)',[{**JOB,'provider':provider},{**DATA,'provider':provider}])
    assert r['state']=='clicked' and page.evaluate('window.submitted')==1

def test_unrelated_modal_prevents_submission(page):
    setup(page,CHAT+'<div role="dialog"><h2>Confirm payment</h2><button onclick="window.submitted+=10">Continue</button></div>')
    r=page.evaluate('([o,d])=>__vscConnectorManage.submit(o,d)',[JOB,DATA])
    assert r['state']=='blocked';assert page.evaluate('window.submitted')==0

def test_existing_other_values_not_overwritten_by_auto(page):
    setup(page,CHAT);page.locator('#endpoint').fill('https://other.test/mcp')
    with pytest.raises(Exception,match='already contains'):page.evaluate('([o,d])=>__vscConnectorManage.submit(o,d)',[JOB,DATA])
    assert page.evaluate('window.submitted')==0

def test_approval_binds_provider_origin_and_flow(page):
    url=DATA['origin']+'/authorize?redirect_uri=https%3A%2F%2Fchatgpt.com%2Fconnector_platform%2Foauth_redirect&client_id=abc'
    form='''<h1>Connect Video Screenshot Compiler</h1><form method="post" action="/authorize"><input name="flow" type="hidden" value="fixture-flow-1234567890"><input name="pairing_code" type="password"><button>Approve connection</button></form><script>window.submitted=0;document.querySelector('form').onsubmit=e=>{e.preventDefault();window.submitted++;};</script>'''
    setup(page,form,url)
    data={**DATA,'flow':'fixture-flow-1234567890','pairing_code':'z'*24}
    r=page.evaluate('d=>__vscConnectorManage.approve(d,d.flow)',data)
    assert r['state']=='clicked' and page.evaluate('window.submitted')==1
    bad={**data,'provider':'Claude'}
    with pytest.raises(Exception,match='not the authorization'):page.evaluate('d=>__vscConnectorManage.approve(d,d.flow)',bad)
    assert page.evaluate('window.submitted')==1
