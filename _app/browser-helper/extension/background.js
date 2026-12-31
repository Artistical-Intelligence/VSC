/* A bounded continuation lets setup navigation finish if its popup closes during
   same-origin navigation. Navigation is bounded. Automatic pairing is limited to explicitly enabled VSC origins. */
'use strict';
const SETUP = Object.freeze({ChatGPT:'https://chatgpt.com/plugins',Claude:'https://claude.ai/new?modal=add-custom-connector#customize/connectors'});
const active = new Map();
const pause = ms => new Promise(resolve=>setTimeout(resolve,ms));
function pageURL(value) {
  if(typeof value!=='string' || !value.trim())return null;
  try {const u=new URL(value);return u.protocol==='https:'&&!u.username&&!u.password?u:null;}
  catch{return null;}
}
function providerFor(url) {
  const u=pageURL(url);
  return u?.host==='chatgpt.com'?'ChatGPT':u?.host==='claude.ai'?'Claude':null;
}
function setupRoute(url,provider) {
  const u=pageURL(url),target=pageURL(SETUP[provider]);
  if(!u || !target || u.origin!==target.origin ||
     u.pathname.replace(/\/$/,'')!==target.pathname || u.hash!==target.hash)return false;
  if(provider==='Claude' && u.searchParams.has('modal'))
    return u.searchParams.getAll('modal').length===1 && u.searchParams.get('modal')==='add-custom-connector';
  return true;
}
function sameSetup(url,provider) {
  if(!setupRoute(url,provider))return false;
  return provider!=='Claude' || pageURL(url).searchParams.get('modal')==='add-custom-connector';
}
async function execute(tabId,func,files) {
  const result=await chrome.scripting.executeScript(files?{target:{tabId},files}:{target:{tabId},func});
  return result?.[0]?.result;
}
async function probe(tabId) {
  await execute(tabId,null,['form.js']);
  return execute(tabId,()=>globalThis.__vscFormHelper.probe());
}
async function openForm(tab,provider) {
  let existing;
  try {existing=await probe(tab.id);}catch { /* handle navigation/loading below */ }
  if (existing && ['connection','authentication','pairing'].includes(existing.kind))
    return {state:'ready',note:'The current '+(existing.kind==='pairing'?'VSC approval':provider+' setup')+' form is open. Click Fill this page.'};
  if(existing?.kind==='blocked')return {state:'blocked',note:existing.note};
  const target=SETUP[provider];
  if(!sameSetup(tab.url,provider))await chrome.tabs.update(tab.id,{url:target});
  const deadline=Date.now()+14000;
  let initialized=false;
  while(Date.now()<deadline) {
    await pause(250);
    const current=await chrome.tabs.get(tab.id);
    // A redirect to login or a user's subsequent navigation is never followed with blind clicks.
    if(current.url && !setupRoute(current.url,provider)) {
      if(current.status==='loading' && current.pendingUrl===target)continue;
      return {state:'manual',note:'Sign in or finish navigation, then click the helper again. Setup address: '+target};
    }
    if(current.status==='loading')continue;
    if(!setupRoute(current.url,provider))return {state:'manual',note:'Click the helper again in the setup tab.'};
    try {
      await execute(tab.id,null,['form.js','navigation.js']);
      if(!initialized){await execute(tab.id,()=>globalThis.__vscSetupNavigator.reset());initialized=true;}
      const r=await execute(tab.id,()=>globalThis.__vscSetupNavigator.step());
      if(r?.state==='ready'||r?.state==='blocked')return r;
    }catch(e){
      // A same-origin reload can destroy the isolated world; retry only within this bounded request.
      if(!/frame|context|loading|removed|cannot access/i.test(String(e.message)))throw e;
    }
  }
  return {state:'manual',note:provider==='Claude' ?
    'Claude’s connector form did not finish loading. Click Claude setup to reopen it, then Fill this page.' :
    'Open Plugins → + → Add custom MCP server, then Fill this page.'};
}
async function prepare(message) {
  const [tab]=await chrome.tabs.query({active:true,currentWindow:true});
  if(!tab?.id)return {state:'choose',note:'Choose ChatGPT or Claude below.'};
  const currentProvider=providerFor(tab.url);
  if(message.provider && !Object.hasOwn(SETUP,message.provider))throw new Error('Choose ChatGPT or Claude.');
  if(message.provider && message.provider!==currentProvider) {
    // activeTab applies only to the invoked tab. Do not ask for persistent site access.
    await chrome.tabs.create({url:SETUP[message.provider],active:true});
    return {state:'opened',note:message.provider+' settings opened in a new tab. Click the helper in that tab to open its custom connector form.'};
  }
  if(!currentProvider) {
    try {
      if(pageURL(tab.url)?.pathname==='/authorize') {
        const page=await probe(tab.id);
        if(page?.kind==='pairing')return {state:'ready',note:'Filling the pairing code…'};
      }
    }catch{ /* no access to unrelated/restricted tabs */ }
    return {state:'choose',note:'Choose ChatGPT or Claude. Click the helper in the new tab.'};
  }
  if(active.has(tab.id))return active.get(tab.id);
  const task=openForm(tab,currentProvider).finally(()=>active.delete(tab.id));
  active.set(tab.id,task);return task;
}
chrome.runtime.onMessage.addListener((message,sender,sendResponse)=>{
  // Only our packaged popup can initiate navigation; not webpages, content scripts or other extensions.
  if(sender.id!==chrome.runtime.id || sender.url!==chrome.runtime.getURL('popup.html') || sender.tab ||
     !message || message.op!=='prepare_setup')return false;
  prepare(message).then(value=>sendResponse({ok:true,value}),error=>sendResponse({ok:false,error:error.message||'Setup navigation failed.'}));
  return true;
});

// Only an explicitly enabled, exact VSC origin receives this content script.
const VSC_HOST='com.videoscreenshotcompiler.connection_autofill';
const pairRequests=new Map();
async function localVsc(message) {
  const reply=await chrome.runtime.sendNativeMessage(VSC_HOST,message);
  if(!reply?.ok)throw new Error(reply?.error||'VSC is unavailable.');
  return reply.value;
}
async function armPairing(message) {
  const {route,provider,origin}=message;
  if(!['quick','stable'].includes(route)||!['ChatGPT','Claude'].includes(provider))throw new Error('Unknown VSC connection.');
  const requested=pageURL(origin);
  if(!requested || requested.origin!==origin)throw new Error('VSC has no valid address. Restart the connection in VSC.');
  const current=await localVsc({op:'details',route,provider});
  if(current?.origin!==origin)throw new Error('VSC address changed. Fill the form again.');
  if(!await chrome.permissions.contains({origins:[origin+'/*']}))throw new Error('Allow this VSC address for automatic pairing.');
  const id='vsc-pair-'+route;
  await chrome.scripting.unregisterContentScripts({ids:[id]}).catch(()=>{});
  const saved=await chrome.storage.local.get('pairRoutes'),routes=saved.pairRoutes||{};
  routes[route]={origin};await chrome.storage.local.set({pairRoutes:routes});
  await chrome.scripting.registerContentScripts([{id,matches:[origin+'/authorize*'],js:['form.js','pairing.js'],
    runAt:'document_idle',allFrames:false,persistAcrossSessions:true}]);
  return {enabled:true};
}
async function autoPair(message,sender) {
  if(!sender.tab?.id || sender.frameId!==0 || !sender.url || message.page_url!==sender.url)throw new Error('Unsupported pairing page.');
  const u=pageURL(sender.url);
  if(!u||u.pathname!=='/authorize'||u.hash)throw new Error('Unsupported pairing page.');
  const {pairRoutes={}}=await chrome.storage.local.get('pairRoutes');
  const route=Object.keys(pairRoutes).find(r=>pairRoutes[r].origin===u.origin);
  if(!route)throw new Error('Automatic pairing is not enabled for this VSC address.');
  if(!['ChatGPT','Claude'].includes(message.provider)||typeof message.flow!=='string')throw new Error('Unknown pairing request.');
  return cachedBoundPair(route,message.provider,sender.url,message.flow);
}
async function cachedBoundPair(route,provider,page_url,flow) {
  // Manual autopair and reconnect share one flow-bound code, avoiding invalidation
  // if both helpers reach the same approval page at the same time.
  const key=route+':'+provider+':'+flow;
  if(pairRequests.has(key))return pairRequests.get(key);
  const request=localVsc({op:'pair',route,provider,page_url,flow});
  pairRequests.set(key,request);
  setTimeout(()=>pairRequests.delete(key),60000);
  try{return await request;}catch(e){pairRequests.delete(key);throw e;}
}
chrome.runtime.onMessage.addListener((message,sender,reply)=>{
  if(sender.id!==chrome.runtime.id || !message)return false;
  let task;
  if(message.op==='arm_pairing'&&sender.url===chrome.runtime.getURL('popup.html')&&!sender.tab)task=armPairing(message);
  else if(message.op==='pair_from_page'&&sender.tab&&sender.frameId===0)task=autoPair(message,sender);
  else return false;
  task.then(value=>reply({ok:true,value}),error=>reply({ok:false,error:error.message||'Pairing failed.'}));
  return true;
});

// Reconnect is opt-in and runs separately from manual form filling.
if(typeof importScripts === "function") importScripts("reconnect.js");
