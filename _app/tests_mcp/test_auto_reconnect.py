"""No live accounts: persistent broker and browser-fixture safety regressions."""
import sys
from pathlib import Path
from types import SimpleNamespace
import pytest
APP=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(APP))
from vsc_mcp.auto_reconnect import AutoReconnect
from vsc_mcp.autofill import native_dispatch
OWNER='browser_profile_abcdefghijklmnop'
OTHER='another_profile_abcdefghijklmnop'
OLD='https://old-vsc.trycloudflare.com/mcp'
NEW='https://new-vsc.trycloudflare.com/mcp'

class Quick:
    def __init__(self):
        self.data={'state':'ready','endpoint':OLD,'services':{p:{'authorized':True} for p in ('ChatGPT','Claude')}}
        self.gateway=SimpleNamespace(connection_id='known-connection')
    def status(self):return self.data
    def change(self):self.data={'state':'ready','endpoint':NEW,'services':{}}

@pytest.fixture
def setup(tmp_path):
    q=Quick();now=[1000.0];a=AutoReconnect(q,tmp_path,clock=lambda:now[0]);return a,q,now

def pending(a,q,p='ChatGPT'):
    a.configure(OWNER,p,True);q.change();a.ready(NEW.removesuffix('/mcp'));return a.claim(OWNER,p)

def test_disabled_by_default(setup):
    a,q,_=setup;q.change();assert not a.claim(OWNER,'Claude')['claimed']
    assert not a.status(OWNER)['providers']['ChatGPT']['enabled']

def test_enable_requires_real_authorization(setup):
    a,q,_=setup;q.data['services']={}
    with pytest.raises(ValueError,match='Connect Claude'):a.configure(OWNER,'Claude',True)

def test_address_change_retained_and_claimed_once(setup):
    a,q,_=setup;j=pending(a,q)
    assert j['claimed'] and j['endpoint']==NEW and j['previous_endpoint']==OLD
    assert not a.claim(OWNER,'ChatGPT')['claimed']
    assert a.check(OWNER,'ChatGPT',j['run_id'])['active']

def test_each_provider_independent(setup):
    a,q,_=setup
    for p in ('ChatGPT','Claude'):a.configure(OWNER,p,True)
    q.change();j=a.claim(OWNER,'ChatGPT');k=a.claim(OWNER,'Claude')
    assert j['claimed'] and k['claimed'] and j['run_id']!=k['run_id']

def test_different_profile_not_allowed(setup):
    a,q,_=setup;a.configure(OWNER,'ChatGPT',True);q.change()
    with pytest.raises(ValueError,match='another browser'):a.configure(OTHER,'ChatGPT',True)
    assert not a.claim(OTHER,'ChatGPT')['claimed']

def test_disable_invalidates_run(setup):
    a,q,_=setup;j=pending(a,q);a.configure(OWNER,'ChatGPT',False)
    with pytest.raises(ValueError):a.check(OWNER,'ChatGPT',j['run_id'])

def test_stop_all_disables_both(setup):
    a,q,_=setup
    for p in ('ChatGPT','Claude'):a.configure(OWNER,p,True)
    a.disable_all();q.change()
    assert not any(v['enabled'] for v in a.status(OWNER)['providers'].values())

def test_unknown_stage_refused(setup):
    a,q,_=setup;j=pending(a,q)
    with pytest.raises(ValueError):a.check(OWNER,'ChatGPT',j['run_id'],'run_shell')

def test_origin_change_mid_attempt_stops(setup):
    a,q,_=setup;j=pending(a,q);q.data['endpoint']='https://third-vsc.trycloudflare.com/mcp'
    with pytest.raises(ValueError):a.check(OWNER,'ChatGPT',j['run_id'])
    assert a.status(OWNER)['providers']['ChatGPT']['state']=='manual'

def test_restart_never_repeats_mutation(setup):
    a,q,now=setup;pending(a,q)
    b=AutoReconnect(q,a.path.parent,clock=lambda:now[0])
    assert b.status(OWNER)['providers']['ChatGPT']['state']=='manual'
    assert not b.claim(OWNER,'ChatGPT')['claimed']

def test_pending_survives_restart(setup):
    a,q,now=setup;a.configure(OWNER,'ChatGPT',True);q.change();a.ready('unused')
    b=AutoReconnect(q,a.path.parent,clock=lambda:now[0]);assert b.claim(OWNER,'ChatGPT')['claimed']

def test_clicks_alone_are_not_success(setup):
    a,q,_=setup;j=pending(a,q);a.check(OWNER,'ChatGPT',j['run_id'],'verifying')
    assert not a.check(OWNER,'ChatGPT',j['run_id'])['confirmed']

def test_real_provider_token_confirms(setup):
    a,q,now=setup;j=pending(a,q);now[0]+=5
    q.data['services']={'ChatGPT':{'authorized':True,'token_received_at':now[0]}}
    result=a.check(OWNER,'ChatGPT',j['run_id'])
    assert result['confirmed'] and not result['active']
    assert a.status(OWNER)['providers']['ChatGPT']['endpoint']==NEW

def test_old_provider_event_not_success(setup):
    a,q,now=setup;j=pending(a,q)
    q.data['services']={'ChatGPT':{'authorized':True,'token_received_at':500}}
    assert not a.check(OWNER,'ChatGPT',j['run_id'])['confirmed']

def test_failed_runs_do_not_loop(setup):
    a,q,_=setup;j=pending(a,q);a.failed(OWNER,'ChatGPT',j['run_id'],'manual')
    assert not a.claim(OWNER,'ChatGPT')['claimed']

def test_confirmation_reconciles_lost_browser_response(setup):
    a,q,now=setup;j=pending(a,q);a.failed(OWNER,'ChatGPT',j['run_id'],'interrupted');now[0]+=4
    q.data['services']={'ChatGPT':{'authorized':True,'token_received_at':now[0],'tools_discovered_at':now[0]}}
    assert a.status(OWNER)['providers']['ChatGPT']['stage']=='verified'

def test_expired_attempt_stops(setup):
    a,q,now=setup;j=pending(a,q);now[0]+=300
    assert a.status(OWNER)['providers']['ChatGPT']['state']=='manual'

def test_native_only_projects_expected_parameters():
    calls=[]
    result=native_dispatch({'op':'reconnect','owner':OWNER,'operation':'status'},requester=lambda path,data:(calls.append((path,data)) or {}))
    assert calls==[('/admin',{'action':'helper_reconnect','owner':OWNER,'operation':'status'})]
    with pytest.raises(ValueError):native_dispatch({'op':'reconnect','owner':OWNER,'operation':'status','command':'bad'})

@pytest.mark.parametrize('value',[None,'short','/a/path','a'*81])
def test_invalid_owner_refused(setup,value):
    a,_,_=setup
    with pytest.raises(ValueError):a.configure(value,'ChatGPT',True)

def test_no_secrets_in_persisted_file(setup):
    a,q,_=setup;pending(a,q)
    value=a.path.read_text()
    assert 'pairing_code' not in value and 'access_token' not in value and 'cookie' not in value

def test_unknown_native_fields_refused(setup):
    a,_,_=setup
    with pytest.raises(ValueError):a.dispatch({'action':'helper_reconnect','owner':OWNER,'operation':'status','password':'x'})
