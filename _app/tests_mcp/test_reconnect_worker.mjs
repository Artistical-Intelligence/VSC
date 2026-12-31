import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
import {webcrypto} from 'node:crypto';
const code=fs.readFileSync(new URL('../browser-helper/extension/reconnect.js',import.meta.url),'utf8');
const OLD='https://old-vsc.trycloudflare.com/mcp',NEW='https://new-vsc.trycloudflare.com/mcp';
const ORIGIN=NEW.slice(0,-4), OWNER='browser_profile_abcdefghijklmnop';
const wait=()=>new Promise(r=>setTimeout(r,1));
function harness(options={}) {
  const provider=options.provider||'ChatGPT';
  const store={reconnectOwner:OWNER,autoReconnectProviders:{[provider]:options.enabled!==false},reconnectRuns:options.stale?{[provider]:{run_id:'stale'}}:{}};
  const calls=[],listeners=[],tabs=new Map([[1,{id:1,url:'https://chatgpt.com/c/existing',status:'complete'}],[2,{id:2,url:ORIGIN+'/authorize?other',status:'complete'}]]);
  const state={status:'pending',approved:false,phase:'connection',removed:0,run:0};
  const alarm=new Map();let id=10;
  const native=async m=>{
    calls.push(['native',m.op,m.operation||m.provider,m.stage]);
    if(m.op==='details')return {name:'Video Screenshot Compiler',description:'Evidence',provider,origin:ORIGIN,endpoint:NEW};
    if(m.op==='pair')return {provider,origin:ORIGIN,flow:m.flow,pairing_code:'x'.repeat(24)};
    if(m.operation==='status')return {providers:{[provider]:{state:state.status,this_browser:true,enabled:true}}};
    if(m.operation==='configure')return {};
    if(m.operation==='claim'){
      state.status='running';state.run++;
      return {claimed:true,provider,run_id:'r'.repeat(32),endpoint:NEW,previous_endpoint:OLD,connection_id:'instance'};
    }
    if(m.operation==='check'){
      if(options.changed&&m.stage==='removing')throw new Error('Address changed.');
      return {active:!state.approved,confirmed:state.approved,endpoint:NEW};
    }
    if(m.operation==='failed'){state.status='manual';return {};}
    throw new Error('unexpected '+JSON.stringify(m));
  };
  const chrome={
    runtime:{id:'test',getURL:p=>'chrome-extension://test/'+p,onMessage:{addListener:f=>listeners.push(f)},
      onStartup:{addListener:()=>{}},onInstalled:{addListener:()=>{}},
      sendNativeMessage:async(host,m)=>{try{return {ok:true,value:await native(m)};}catch(e){return {ok:false,error:e.message};}},
      connectNative:()=>({onDisconnect:{addListener:()=>{}},disconnect:()=>calls.push(['port-closed'])})},
    storage:{local:{get:async keys=>Object.fromEntries((Array.isArray(keys)?keys:[keys]).map(k=>[k,store[k]])),
      set:async data=>Object.assign(store,structuredClone(data))}},
    permissions:{contains:async()=>options.permissions!==false},
    alarms:{get:async k=>alarm.get(k),create:async(k,d)=>alarm.set(k,d),clear:async k=>alarm.delete(k),onAlarm:{addListener:()=>{}}},
    tabs:{query:async()=>[...tabs.values()],get:async i=>tabs.get(i),
      create:async data=>{const t={id:id++,status:'complete',...data};tabs.set(t.id,t);calls.push(['tab-create',t.id,data.url]);return t;},
      update:async(i,data)=>{Object.assign(tabs.get(i),data);calls.push(['tab-update',i,data.url]);return tabs.get(i);},
      remove:async i=>{calls.push(['tab-remove',i]);tabs.delete(i);}},
    scripting:{executeScript:async ({target,files,func,args=[]})=>{
      if(files){calls.push(['inject',target.tabId,...files]);return [];}
      const f=String(func);let r;
      if(f.includes('.removeStep(')) {
        calls.push(['remove',target.tabId]);
        r=options.noConnector?{state:'absent',matched:false}:state.removed++===0?{state:'clicked'}:{state:'absent',matched:true};
      } else if(f.includes('.reset()'))r={};
      else if(f.includes('.step()'))r={state:'ready'};
      else if(f.includes('.probe()')) {
        if(target.tabId===11)r={kind:'pairing',provider:options.wrongProvider?'other':provider,flow:'f'.repeat(32)};
        else r={kind:state.phase,provider};
      } else if(f.includes('.submit(')) {
        calls.push(['submit',state.phase]);
        if(provider==='Claude'&&state.phase==='connection')state.phase='authentication';
        else {state.phase='provider';tabs.set(11,{id:11,openerTabId:10,status:'complete',url:ORIGIN+'/authorize?client_id=fixture'});}
        r={state:'clicked'};
      } else if(f.includes('.approve(')) {
        calls.push(['approve',target.tabId]);state.approved=!options.noToken;r={state:'clicked'};
        if(!options.noToken)state.status='waiting';
      } else throw new Error('Unknown script '+f);
      return [{result:r}];
    }}
  };
  const context=vm.createContext({chrome,crypto:webcrypto,Map,Set,URL,AbortSignal,Promise,Date,
    setTimeout:(fn,ms)=>setTimeout(fn,0),fetch:async()=>({ok:true,json:async()=>({connection_id:options.badHealth?'wrong':'instance'})})});
  vm.runInContext(code,context);
  async function complete(){for(let n=0;n<1000;n++){await wait();if(store.reconnectNotes?.[provider]&&!store.reconnectRuns?.[provider])return;}
    throw new Error('fixture did not complete');}
  const send=(m,from={id:'test',url:'chrome-extension://test/popup.html'})=>new Promise(resolve=>{
    let keep=false;for(const l of listeners)keep=l(m,from,resolve)||keep;if(!keep)resolve({ignored:true});});
  return {api:context.__vscAutoReconnect,chrome,store,calls,state,tabs,complete,send};
}
let count=0;
for(const provider of ['ChatGPT','Claude']) {
  const h=harness({provider});await h.api.poll();await h.complete();
  assert.equal(h.state.approved,true);assert.equal(h.state.run,1);
  assert.equal(h.tabs.has(1),true);assert.equal(h.tabs.has(2),true); // existing chat and unrelated approval retained
  assert.equal(h.calls.some(x=>x[0]==='inject'&&[1,2].includes(x[1])),false);
  assert.equal(h.calls.filter(x=>x[0]==='submit').length,provider==='Claude'?2:1);
  await h.api.poll();assert.equal(h.state.run,1);count++;
}
for(const options of [{badHealth:true},{changed:true},{wrongProvider:true},{noConnector:true}]) {
  const h=harness(options);await h.api.poll();await h.complete();
  assert.equal(h.state.approved,false);assert.equal(h.state.status,'manual');
  if(options.badHealth)assert.equal(h.calls.some(x=>x[0]==='tab-create'),false);
  if(options.noConnector)assert.equal(h.calls.some(x=>x[0]==='submit'),false);
  await h.api.poll();assert.equal(h.state.run,1);count++;
}
{
  const h=harness({enabled:false});await h.api.poll();assert.equal(h.calls.length,0);count++;
}
{
  const h=harness({permissions:false});await h.api.poll();assert.equal(h.state.run,0);assert.equal(h.calls.some(x=>x[0]==='tab-create'),false);count++;
}
{
  const h=harness({stale:true});await h.api.poll();assert.equal(h.state.run,0);assert.equal(h.state.status,'manual');count++;
}
{
  const h=harness();const r=await h.send({op:'reconnect_configure',provider:'ChatGPT',enabled:true},{id:'test',url:'https://chatgpt.com/plugins',tab:{id:1}});
  assert.equal(r.ignored,true);count++;
}
{
  const h=harness();const r=await h.send({op:'reconnect_configure',provider:'invalid',enabled:true});assert.equal(r.ok,false);count++;
}
{
  const h=harness();await h.api.poll();await h.api.poll();await h.complete();assert.equal(h.state.run,1);count++;
}
{
  const h=harness({noToken:true});await h.api.poll();await h.complete();assert.equal(h.state.approved,false);
  assert.equal(h.state.status,'manual');assert.match(h.store.reconnectNotes.ChatGPT.message,/not yet confirmed|not yet|not.*confirmed/);count++;
}
console.log(count+' reconnect-worker scenarios passed.');
