"""Run the complete popup in Chromium with mocked extension APIs (no accounts/network).

Unlike form-only fixtures, these cover the action popup's tab-permission boundary,
including the reported Failed to construct 'URL': Invalid URL regression.
"""
import json
from pathlib import Path
import re
import pytest
from test_autofill_browser import browser, page

APP = Path(__file__).resolve().parents[1]
EXT = APP / 'browser-helper/extension'
JS = (EXT / 'popup.js').read_text()
HTML = re.sub(r'<script\b[^>]*src="[^"]+"[^>]*></script>', '', (EXT / 'popup.html').read_text())
BASE = {
    'name': 'Video Screenshot Compiler', 'description': 'Local video evidence.',
    'origin': 'https://vsc-fixture.trycloudflare.com',
    'endpoint': 'https://vsc-fixture.trycloudflare.com/mcp',
    'provider': 'ChatGPT', 'route': 'quick', 'acknowledge_risk': True,
}
MOCK = r'''cfg => {
  const calls=[];
  const state={...cfg, calls, errors:[]};globalThis.fixture=state;
  window.addEventListener('unhandledrejection', e => {state.errors.push(String(e.reason));e.preventDefault();});
  const tabs=()=>state.tabs!==undefined?state.tabs:[{id:7,url:'https://chatgpt.com/plugins',status:'complete'}];
  globalThis.chrome={
    runtime:{
      sendMessage:async m=>{calls.push(['message',m]);return m.op==='prepare_setup'?
        (state.navReply||{ok:true,value:state.nav||{state:'ready',note:'Form ready. Click Fill this page.'}}):
        {ok:true,value:{enabled:true}};},
      sendNativeMessage:async(host,m)=>{
        calls.push(['native',m]);
        if(m.op==='details'){
          if(state.nativeError)return {ok:false,error:state.nativeError};
          const d=Object.hasOwn(state,'details')?state.details:{...state.base,route:m.route,provider:m.provider};
          return {ok:true,value:d};
        }
        if(m.op==='pair')return {ok:true,value:{...state.base,provider:m.provider,page_url:m.page_url,
          flow:m.flow,pairing_code:'a'.repeat(24)}};
        return {ok:true,value:{build:'test',routes:{quick:{state:'ready',reachable:true,services:{}}}}};
      }
    },
    tabs:{query:async()=>{calls.push(['query']);return tabs();}},
    scripting:{executeScript:async opts=>{
      calls.push(['script',opts.files||opts.args?.[0]||'unknown']);
      if(opts.files)return [{result:null}];
      const op=opts.args[0];
      if(op==='probe'){
        const t=tabs()[0];
        return [{result:{ok:true,value:state.probe||{kind:'connection',
          provider:t?.url?.includes('claude.ai')?'Claude':'ChatGPT',page_url:t?.url}}}];
      }
      calls.push(['filled',op,opts.args[1]]);
      return [{result:{ok:true,value:{next:op==='pair'?'Code filled. Click Approve connection.':'Click Continue.',warnings:[]}}}];
    }},
    permissions:{request:opts=>{
      calls.push(['permission',opts]);
      if(state.permissionThrow)throw new TypeError("Failed to construct 'URL': Invalid URL");
      if(state.permissionReject)return Promise.reject(new Error('Permission unavailable.'));
      return Promise.resolve(state.grant!==false);
    }},
    storage:{local:{get:async()=>({preferredRoute:'quick'}),set:async()=>{}}}
  };
}'''

def popup(page, **cfg):
    page.set_content(HTML)
    page.evaluate(MOCK, {'base': BASE, **cfg})
    page.evaluate('() => {' + JS + '}')
    page.wait_for_function('!document.getElementById("fill").disabled')


def status(page):
    return page.locator('#status').inner_text()


def call_names(page):
    return page.evaluate('fixture.calls.map(c=>c[0])')


def click_fill(page):
    page.locator('#fill').click()
    page.wait_for_function('!document.getElementById("fill").disabled')
    assert not page.evaluate('fixture.errors')


@pytest.mark.parametrize('tab', [{ 'id':7 }, {'id':7,'url':None}, {'id':7,'url':''},
                                 {'id':7,'url':'not a URL'}, {'id':7,'url':'chrome://extensions/'}])
def test_new_setup_tab_preserves_instructions_without_parsing_hidden_url(page,tab):
    note='Claude settings opened in a new tab. Click the helper in that tab.'
    popup(page,tabs=[tab],nav={'state':'opened','note':note})
    assert status(page)==note
    assert not page.locator('#status').evaluate('(e)=>e.classList.contains("error")')
    assert not any(x in call_names(page) for x in ('query','native','script','permission'))


@pytest.mark.parametrize('tabs', [[],[{'id':7}],[{'id':7,'url':None}],
                                 [{'id':7,'url':'https://'}],[{'id':7,'url':'about:blank'}]])
def test_missing_or_unreadable_tab_on_ready_has_actionable_status(page,tabs):
    popup(page,tabs=tabs)
    assert 'click the helper there' in status(page)
    assert 'Invalid URL' not in status(page)
    assert 'native' not in call_names(page) and 'script' not in call_names(page)
    click_fill(page)
    assert 'click the helper there' in status(page)
    assert 'script' not in call_names(page)


@pytest.mark.parametrize('state', ['choose','manual','blocked'])
def test_navigation_result_not_replaced_by_optional_post_navigation_work(page,state):
    popup(page,tabs=[{'id':7}],nav={'state':state,'note':'Use the setup tab.'})
    assert status(page)=='Use the setup tab.'
    assert 'query' not in call_names(page)


def test_pending_url_is_not_used_to_bypass_active_tab_permission(page):
    popup(page,tabs=[{'id':7,'pendingUrl':'https://chatgpt.com/plugins','status':'loading'}])
    assert 'native' not in call_names(page) and 'script' not in call_names(page)


def test_loading_tab_waits_without_injecting_or_requesting_native_details(page):
    popup(page,tabs=[{'id':7,'url':'https://chatgpt.com/plugins','status':'loading'}])
    assert 'loading' in status(page)
    click_fill(page)
    assert 'loading' in status(page)
    assert 'native' not in call_names(page) and 'script' not in call_names(page)


@pytest.mark.parametrize('url,provider', [('https://chatgpt.com/plugins','ChatGPT'),
                                        ('https://claude.ai/new#customize/connectors','Claude')])
def test_valid_provider_form_still_fills_and_arms_exact_origin(page,url,provider):
    popup(page,tabs=[{'id':7,'url':url,'status':'complete'}])
    click_fill(page)
    assert status(page).startswith('Filled.')
    messages=page.evaluate('fixture.calls.filter(c=>c[0]==="message").map(c=>c[1])')
    assert {'op':'arm_pairing','route':'quick','provider':provider,'origin':BASE['origin']} in messages
    permission=page.evaluate('fixture.calls.find(c=>c[0]==="permission")[1]')
    assert permission=={'origins':[BASE['origin']+'/*']}
    assert page.evaluate('fixture.calls.find(c=>c[0]==="filled")[2].provider')==provider


@pytest.mark.parametrize('details', [None, {}, {**BASE,'origin':''}, {**BASE,'origin':'https://'},
                                    {**BASE,'endpoint':'/mcp'}, {**BASE,'endpoint':None},
                                    {**BASE,'origin':BASE['origin']+'/different'},
                                    {**BASE,'endpoint':'https://elsewhere.example/mcp'},
                                    {**BASE,'provider':'Claude'}, {**BASE,'route':'stable'},
                                    {**BASE,'endpoint':BASE['endpoint']+'?secret=123'},
                                    {**BASE,'endpoint':'https://user:secret@vsc-fixture.trycloudflare.com/mcp'}])
def test_bad_native_details_give_actionable_error_and_never_request_permission(page,details):
    popup(page,details=details)
    click_fill(page)
    assert 'no valid address' in status(page)
    assert 'secret' not in status(page)
    assert 'permission' not in call_names(page) and 'filled' not in call_names(page)


@pytest.mark.parametrize('permission', [{'permissionThrow':True},{'permissionReject':True},{'grant':False}])
def test_optional_permission_failure_does_not_break_manual_filling(page,permission):
    popup(page,**permission)
    click_fill(page)
    assert status(page).startswith('Filled.')
    assert 'For pairing' in status(page)
    assert 'Invalid URL' not in status(page)
    assert 'filled' in call_names(page)


def test_real_native_startup_error_stays_visible(page):
    popup(page,nativeError='Start Quick Tunnel in VSC.')
    click_fill(page)
    assert status(page)=='Start Quick Tunnel in VSC.'
    assert 'filled' not in call_names(page)


def test_changed_tab_after_initialization_cannot_be_filled(page):
    popup(page)
    page.evaluate('fixture.tabs=[{id:10}]')
    click_fill(page)
    assert 'click the helper there' in status(page)
    assert 'script' not in call_names(page)


@pytest.mark.parametrize('page_url',[None,'','/authorize','https://','https://other.example/authorize'])
def test_invalid_pairing_location_never_requests_a_code(page,page_url):
    actual=BASE['origin']+'/authorize?redirect_uri=https%3A%2F%2Fchatgpt.com%2Fconnector_platform_oauth_redirect'
    popup(page,tabs=[{'id':7,'url':actual}],probe={
        'kind':'pairing','provider':'ChatGPT','page_url':page_url,'flow':'f'*30})
    assert 'Invalid URL' not in status(page)
    assert not page.evaluate('fixture.calls.some(c=>c[0]==="native" && c[1].op==="pair")')
    assert 'filled' not in call_names(page)


def test_verified_pairing_page_still_autofills_on_open(page):
    url=BASE['origin']+'/authorize?redirect_uri=https%3A%2F%2Fclaude.ai%2Fapi%2Fmcp%2Fauth_callback'
    popup(page,tabs=[{'id':7,'url':url}],probe={'kind':'pairing','provider':'Claude','page_url':url,'flow':'f'*30})
    assert 'Code filled' in status(page)
    assert page.evaluate('fixture.calls.some(c=>c[0]==="native" && c[1].op==="pair" && c[1].provider==="Claude")')
    assert page.evaluate('fixture.calls.find(c=>c[0]==="filled")[1]')=='pair'


def test_unexpected_worker_reply_is_actionable(page):
    popup(page,navReply={'ok':True,'value':None})
    assert status(page)=='Reload the helper and try setup again.'


def test_native_parser_error_is_not_leaked_as_raw_url_exception(page):
    popup(page,nativeError="Failed to construct 'URL': Invalid URL")
    click_fill(page)
    assert status(page).startswith('The page address is unavailable')
    assert 'Invalid URL' not in status(page)


def test_update_does_not_add_browser_history_or_all_site_permissions():
    manifest=json.loads((EXT/'manifest.json').read_text())
    assert set(manifest['permissions'])=={'activeTab','scripting','nativeMessaging','storage','alarms'}
    assert not manifest.get('host_permissions')
    assert manifest['optional_host_permissions']==['https://*.trycloudflare.com/*','https://*.workers.dev/*','https://chatgpt.com/*','https://claude.ai/*']
