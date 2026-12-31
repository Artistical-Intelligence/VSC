import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
const source=fs.readFileSync(new URL('../browser-helper/extension/background.js',import.meta.url),'utf8');
function harness(url,kind='provider',steps=[{state:'ready',note:'fixture ready'}]) {
  const calls=[];const listeners=[];let tab={id:7,url,status:'complete'};
  const chrome={runtime:{id:'fixture',getURL:path=>'chrome-extension://fixture/'+path,onMessage:{addListener:fn=>listeners.push(fn)}},
    tabs:{query:async()=>[tab],get:async()=>tab,update:async(id,data)=>{calls.push(['navigate',id,data.url]);tab={...tab,...data};return tab;},
      create:async data=>{calls.push(['new-tab',data.url]);return {id:8,...data};}},
    scripting:{executeScript:async args=>{
      if(args.files){calls.push(['inject',...args.files]);return [{result:null}];}
      const f=String(args.func);
      if(f.includes('.probe()'))return [{result:{kind}}];
      if(f.includes('.reset()'))return [{result:null}];
      if(f.includes('.step()'))return [{result:steps.shift()||{state:'blocked',note:'fixture stop'}}];
      throw new Error('Unexpected script');
    }}};
  const ctx=vm.createContext({chrome,URL,Map,Promise,Date,setTimeout:fn=>{fn();return 0;}});vm.runInContext(source,ctx);
  const sender={id:'fixture',url:'chrome-extension://fixture/popup.html'};
  const send=(message={op:'prepare_setup'},from=sender)=>new Promise(resolve=>{
    let kept=false;for(const fn of listeners)kept=fn(message,from,resolve)||kept;if(!kept)resolve({ignored:true});
  });
  return {send,calls,chrome};
}
{
  const h=harness('https://chatgpt.com/c/test');const r=await h.send();assert.equal(r.ok,true);assert.equal(r.value.state,'ready');
  assert.deepEqual(h.calls.filter(c=>c[0]==='navigate'),[['navigate',7,'https://chatgpt.com/plugins']]);
}
{
  const h=harness('https://claude.ai/chat/test');await h.send();
  assert.equal(h.calls.find(c=>c[0]==='navigate')[2],'https://claude.ai/new?modal=add-custom-connector#customize/connectors');
}
for(const kind of ['connection','authentication']) {
  const h=harness('https://claude.ai/new?modal=add-custom-connector#customize/connectors',kind);const r=await h.send();
  assert.equal(r.value.state,'ready');assert.equal(h.calls.some(c=>c[0]==='navigate'),false);
}
{
  const h=harness('https://private.trycloudflare.com/authorize?x=1','pairing');const r=await h.send();
  assert.equal(r.value.state,'ready');assert.equal(h.calls.some(c=>c[0]==='navigate'),false);
}
for(const url of ['https://example.test/','chrome://extensions/','https://chatgpt.com.evil.test/plugins']) {
  const h=harness(url);const r=await h.send();assert.equal(r.value.state,'choose');assert.equal(h.calls.length,0);
}
{
  const h=harness('https://example.test/');const r=await h.send({op:'prepare_setup',provider:'Claude'});
  assert.equal(r.value.state,'opened');assert.deepEqual(h.calls,[['new-tab','https://claude.ai/new?modal=add-custom-connector#customize/connectors']]);
}
{
  const h=harness('https://chatgpt.com/plugins');const r=await h.send({op:'prepare_setup',provider:'Claude'});
  assert.equal(r.value.state,'opened');assert.equal(h.calls[0][0],'new-tab');
}
{
  const h=harness('https://chatgpt.com/plugins');const r=await h.send({op:'prepare_setup',provider:'https://evil.test'});
  assert.equal(r.ok,false);assert.equal(h.calls.length,0);
}
for(const sender of [{id:'fixture',url:'https://chatgpt.com/plugins',tab:{id:7}},
 {id:'other',url:'chrome-extension://fixture/popup.html'},
 {id:'fixture',url:'chrome-extension://fixture/popup.html',tab:{id:7}}]) {
  const h=harness('https://chatgpt.com/plugins');const r=await h.send({op:'prepare_setup'},sender);
  assert.equal(r.ignored,true);assert.equal(h.calls.length,0);
}
{
  const h=harness('https://chatgpt.com/plugins','provider',[{state:'blocked',note:'unknown controls'}]);const r=await h.send();
  assert.equal(r.value.state,'blocked');
}
// The query-bearing deep link is required even when already on the legacy settings route.
{
  const h=harness('https://claude.ai/new#customize/connectors');const r=await h.send();
  assert.equal(r.value.state,'ready');
  assert.deepEqual(h.calls.filter(c=>c[0]==='navigate'),[['navigate',7,'https://claude.ai/new?modal=add-custom-connector#customize/connectors']]);
}
{
  const h=harness('https://claude.ai/new?modal=add-custom-connector#customize/connectors');const r=await h.send();
  assert.equal(r.value.state,'ready');assert.equal(h.calls.some(c=>c[0]==='navigate'),false);
}
{
  const h=harness('https://claude.ai/new?modal=add-custom-connector#customize/connectors','provider',[
    {state:'pending',note:'Loading Claude connector form…'},{state:'ready',note:'Ready'}]);
  const r=await h.send();assert.equal(r.value.state,'ready');
  assert.equal(h.calls.some(c=>c[0]==='navigate'),false);
}
for(const kind of ['connection','authentication']) {
  const h=harness('https://claude.ai/new#customize/connectors',kind);const r=await h.send();
  assert.equal(r.value.state,'ready');assert.equal(h.calls.some(c=>c[0]==='navigate'),false);
}
{
  const h=harness('https://claude.ai/new?modal=delete-connector#customize/connectors','blocked');const r=await h.send();
  assert.equal(r.value.state,'blocked');assert.equal(h.calls.some(c=>c[0]==='navigate'),false);
}
{
  // Claude may remove the modal query after opening it; do not navigate in a loop.
  const h=harness('https://claude.ai/new#customize/connectors');
  h.chrome.tabs.get=async()=>({id:7,url:'https://claude.ai/new#customize/connectors',status:'complete'});
  const r=await h.send();assert.equal(r.value.state,'ready');
  assert.equal(h.calls.filter(c=>c[0]==='navigate').length,1);
}
console.log('22 offline navigation-worker scenarios passed.');
