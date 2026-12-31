import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
const source=fs.readFileSync(new URL('../browser-helper/extension/background.js',import.meta.url),'utf8');
let count=0;
function harness({permission=true,liveOrigin='https://unit-test.trycloudflare.com'}={}) {
 const listeners=[],calls=[],store={},scripts=[];
 const chrome={runtime:{id:'fixture',getURL:p=>'chrome-extension://fixture/'+p,onMessage:{addListener:f=>listeners.push(f)},
   sendNativeMessage:async(host,m)=>{calls.push(['native',m]);return m.op==='details'?{ok:true,value:{origin:liveOrigin}}:
     new URL(m.page_url).origin===liveOrigin?{ok:true,value:{pairing_code:'a'.repeat(24),provider:m.provider,flow:m.flow,origin:liveOrigin}}:{ok:false,error:'stale page'};}},
   storage:{local:{get:async()=>({...store}),set:async data=>Object.assign(store,data)}},
   permissions:{contains:async()=>permission},
   scripting:{unregisterContentScripts:async data=>calls.push(['unregister',data]),registerContentScripts:async data=>scripts.push(...data)}};
 const ctx=vm.createContext({chrome,URL,Map,Promise,Date,setTimeout:()=>0});vm.runInContext(source,ctx);
 const popup={id:'fixture',url:'chrome-extension://fixture/popup.html'};
 async function send(m,from=popup){return new Promise(resolve=>{let keep=false;for(const f of listeners)keep=f(m,from,resolve)||keep;if(!keep)resolve({ignored:true});});}
 return {send,calls,store,scripts};
}
const origin='https://unit-test.trycloudflare.com';
const arm={op:'arm_pairing',route:'quick',provider:'ChatGPT',origin};
const page=provider=>({op:'pair_from_page',provider,page_url:origin+'/authorize?client_id=test',flow:'f'.repeat(30)});
const sender={id:'fixture',url:origin+'/authorize?client_id=test',tab:{id:8},frameId:0};
async function test(name,fn){await fn();count++;console.log('PASS '+name);}
await test('exact-origin script registration',async()=>{
 const h=harness();assert.equal((await h.send(arm)).ok,true);assert.equal(h.scripts[0].matches[0],origin+'/authorize*');
 assert.deepEqual(Object.keys(h.store.pairRoutes),['quick']);assert.equal(h.scripts[0].allFrames,false);
});
await test('no automatic host grant',async()=>{const h=harness({permission:false});assert.equal((await h.send(arm)).ok,false);assert.equal(h.scripts.length,0);});
await test('unregistered page gets no code',async()=>{const h=harness();assert.equal((await h.send(page('ChatGPT'),sender)).ok,false);assert.equal(h.calls.length,0);});
await test('both providers supported independently',async()=>{
 const h=harness();await h.send(arm);
 for(const p of ['ChatGPT','Claude']){const m={...page(p),flow:p+'x'.repeat(30)};assert.equal((await h.send(m,sender)).value.provider,p);}
 assert(!JSON.stringify(h.store).includes('pairing_code'));
});
await test('iframe rejected',async()=>{const h=harness();await h.send(arm);assert.equal((await h.send(page('ChatGPT'),{...sender,frameId:1})).ignored,true);});
await test('page cannot arm a new origin',async()=>{const h=harness();assert.equal((await h.send(arm,sender)).ignored,true);});
await test('sender page must match claimed URL',async()=>{const h=harness();await h.send(arm);assert.equal((await h.send({...page('ChatGPT'),page_url:origin+'/authorize?different'},sender)).ok,false);});
await test('changed live tunnel rejected',async()=>{const h=harness({liveOrigin:'https://other-test.trycloudflare.com'});assert.equal((await h.send(arm)).ok,false);assert.equal(h.scripts.length,0);});
await test('lookalike hostname receives no code',async()=>{const h=harness();await h.send(arm);const url=origin+'.evil.example/authorize';assert.equal((await h.send({...page('ChatGPT'),page_url:url},{...sender,url})).ok,false);});
await test('malformed sender URL is rejected without a raw parser error',async()=>{
 const h=harness();await h.send(arm);
 const result=await h.send({...page('ChatGPT'),page_url:'not a URL'},{...sender,url:'not a URL'});
 assert.equal(result.ok,false);assert.equal(result.error,'Unsupported pairing page.');
});
for(const invalid of ['',null,'https://','https://unit-test.trycloudflare.com/other']) {
 await test('invalid origin cannot arm automatic pairing: '+String(invalid),async()=>{
  const h=harness();const result=await h.send({...arm,origin:invalid});
  assert.equal(result.ok,false);assert.match(result.error,/no valid address/);
  assert.equal(h.calls.length,0);assert.equal(h.scripts.length,0);
 });
}
console.log(count+' automatic-pairing security scenarios passed.');
