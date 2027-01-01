'use strict';
const HOST = 'com.videoscreenshotcompiler.connection_autofill';
const statusBox = document.getElementById('status');
function show(message, error=false) {statusBox.textContent=message;statusBox.classList.toggle('error',error);}
// activeTab does not grant access to a newly opened tab. Chrome may omit its URL;
// never parse a missing value or use pendingUrl as permission to inspect a page.
function pageURL(value) {
  if(typeof value!=='string' || !value.trim())return null;
  try {const url=new URL(value);
    return url.protocol==='https:' && !url.username && !url.password ? url : null;
  }catch{return null;}
}
function pageProvider(url) {
  return url?.host==='claude.ai'?'Claude':
    ['chatgpt.com','chat.openai.com'].includes(url?.host)?'ChatGPT':null;
}
function connectionDetails(value,route,provider) {
  const endpoint=pageURL(value?.endpoint),origin=pageURL(value?.origin);
  if(!endpoint || !origin || value.origin!==origin.origin || endpoint.origin!==origin.origin ||
     endpoint.pathname!=='/mcp' || endpoint.search || endpoint.hash || value.route!==route ||
     value.provider!==provider || typeof value.name!=='string' || !value.name.trim() ||
     typeof value.description!=='string')
    throw new Error('VSC has no valid address for this connection. Start it in VSC, then retry.');
  return value;
}
function errorMessage(error) {
  const message=typeof error?.message==='string'?error.message:'';
  // Avoid exposing URLs, OAuth state, or a raw browser parser exception.
  if(/(?:failed to construct ['"]URL['"]|invalid (?:base )?url)/i.test(message))
    return 'The page address is unavailable or changed. Reopen the helper on the setup or VSC approval page.';
  return message || 'The helper could not complete this request.';
}
async function native(message) {
  let result;
  try { result=await chrome.runtime.sendNativeMessage(HOST,message); }
  catch {throw new Error('The VSC local bridge is unavailable. Open VSC → AI → Connection setup → Install helper, then retry.');}
  if (!result?.ok) throw new Error(result?.error || 'VSC did not return connection details.');
  return result.value;
}
async function onPage(tabId, operation, data, replace) {
  const result=await chrome.scripting.executeScript({target:{tabId},func:async (op,payload,overwrite)=>{
    try {const api=globalThis.__vscFormHelper;
      return {ok:true,value:op==='probe'?api.probe():op==='pair'?await api.fillPair(payload):await api.fill(payload,overwrite)};
    } catch(e){return {ok:false,error:e.message||'The page could not be filled.'};}
  },args:[operation,data??null,Boolean(replace)]});
  if (!result?.[0]?.result?.ok) throw new Error(result?.[0]?.result?.error || 'The connector page is unavailable.');
  return result[0].result.value;
}
let readyDetails=null;
let detailsGeneration=0;
async function fill() {
  const [tab]=await chrome.tabs.query({active:true,currentWindow:true});
  if (!tab?.id || !pageURL(tab.url))
    throw new Error('Open the ChatGPT/Claude setup or VSC approval tab and click the helper there.');
  if(tab.status==='loading')throw new Error('The page is loading. Retry when it finishes.');
  // A click grants activeTab. No permanent access to chat websites or arbitrary pages.
  await chrome.scripting.executeScript({target:{tabId:tab.id},files:['form.js']});
  let page=await onPage(tab.id,'probe');
  const deadline=Date.now()+5000;
  while(page.kind==='loading' && Date.now()<deadline) {
    show(page.note);
    await new Promise(resolve=>setTimeout(resolve,150));
    page=await onPage(tab.id,'probe');
  }
  if (!['connection','authentication','pairing'].includes(page.kind))
    throw new Error(page.kind==='loading' ? 'Connector form is still loading. Retry Fill when it is ready.' : page.note);
  let route=document.getElementById('route').value;
  if (!['ChatGPT','Claude'].includes(page.provider)) throw new Error('This authorization page does not identify a supported assistant.');
  const details=connectionDetails(await native({op:'details',route,provider:page.provider}),route,page.provider);
  let result;
  if (page.kind==='pairing') {
    // Current VSC origin, hidden flow and provider identity are checked again in Python.
    const approval=pageURL(page.page_url);
    if (!approval || approval.pathname!=='/authorize' || approval.hash)
      throw new Error('The approval page changed. Open a fresh VSC authorization and retry.');
    if (approval.origin!==details.origin) throw new Error('This approval page is not the current '+route+' address. Select the matching connection or restart pairing.');
    const data=await native({op:'pair',route,provider:page.provider,page_url:page.page_url,flow:page.flow});
    result=await onPage(tab.id,'pair',data);
  } else result=await onPage(tab.id,'fill',details,document.getElementById('replace').checked);
  show('Filled. '+result.next+(result.warnings.length?'\n'+result.warnings.join(' '):''));
}
let busy=false;
async function run(operation, message='Checking the running VSC program…') {
  if(busy)return;busy=true;
  for (const b of document.querySelectorAll('button'))b.disabled=true;
  for (const a of document.querySelectorAll('nav a'))a.setAttribute('aria-disabled','true');
  show(message);
  try {await operation();}catch(e){show(errorMessage(e),true);}
  finally {busy=false;for(const b of document.querySelectorAll('button'))b.disabled=false;
    for(const a of document.querySelectorAll('nav a'))a.removeAttribute('aria-disabled');}
}
document.getElementById('fill').addEventListener('click',()=>{
  const d=readyDetails?.route===document.getElementById('route').value?readyDetails:null;
  const wants=document.getElementById('auto-pair').checked;
  run(async()=>{
    // run invokes this synchronously within the click: request permission before
    // any await, while handling synchronous throws and rejected permission requests.
    let granted=false;
    if(wants && d) {
      try {granted=await chrome.permissions.request({origins:[d.origin+'/*']});}
      catch {/* A denied/unavailable optional permission must not break form filling. */}
    }
    if(granted){
      const reply=await chrome.runtime.sendMessage({op:'arm_pairing',route:d.route,provider:d.provider,origin:d.origin});
      if(!reply?.ok)throw new Error(reply?.error||'Automatic pairing could not start.');
    }
    await fill();
    if(wants&&!granted)show(statusBox.textContent+'\nFor pairing, click the helper on VSC’s approval page.');
  });
});
document.getElementById('check').addEventListener('click',()=>run(async()=>{
  const s=await native({op:'status'}),route=document.getElementById('route').value;
  const r=s.routes?.[route];
  if(!r){show('VSC is running. Restart it after installing this update.');return;}
  const reach=r.reachable===true?'reachable':r.reachable===false?'unreachable':r.state;
  show('VSC '+s.build+' · '+reach+'\n'+['ChatGPT','Claude'].map(p=>p+': '+(r.services?.[p]?.summary||'Not checked')).join('\n')+
       (r.error?'\n'+r.error:'')+(r.note?'\n'+r.note:'')+'\nStatus reflects actual provider requests.');
},'Checking VSC and provider activity…'));
async function prefetch() {
  const generation=++detailsGeneration;
  readyDetails=null;
  try {
    const route=document.getElementById('route').value;
    const [tab]=await chrome.tabs.query({active:true,currentWindow:true});
    const url=pageURL(tab?.url),provider=pageProvider(url);
    if(!tab?.id || !provider || tab.status==='loading')return;
    const details=connectionDetails(await native({op:'details',route,provider}),route,provider);
    // A slow reply for a previous route/tab must not arm automatic pairing there.
    const [current]=await chrome.tabs.query({active:true,currentWindow:true});
    if(generation===detailsGeneration && document.getElementById('route').value===route &&
       current?.id===tab.id && current.url===tab.url)readyDetails=details;
  }catch{/* Fill reports the actionable connection error, without a stale permission request. */}
}
document.getElementById('route').addEventListener('change',()=>{
  chrome.storage.local.set({preferredRoute:document.getElementById('route').value}).catch(()=>{});
  prefetch();
});

async function prepare(provider) {
  readyDetails=null;++detailsGeneration;
  const reply=await chrome.runtime.sendMessage({op:'prepare_setup',...(provider?{provider}:{})});
  if(!reply?.ok)throw new Error(reply?.error||'Setup navigation is unavailable. Reload the extension, then retry.');
  if(!reply.value || typeof reply.value.note!=='string')throw new Error('Reload the helper and try setup again.');
  show(reply.value.note,reply.value.state==='blocked');
  // Opening a new tab does not transfer activeTab. Keep the navigation result;
  // do not inspect or prefetch the new tab until the user invokes us in that tab.
  if(reply.value.state!=='ready')return;
  const [tab]=await chrome.tabs.query({active:true,currentWindow:true});
  const url=pageURL(tab?.url);
  if(!tab?.id || !url) {
    show('Open the setup or VSC approval tab, then click the helper there.');return;
  }
  if(tab.status==='loading') {
    show('Setup is loading. Click the helper when the page is ready.');return;
  }
  if(url.pathname==='/authorize') {
    await chrome.scripting.executeScript({target:{tabId:tab.id},files:['form.js']});
    const page=await onPage(tab.id,'probe');
    if(page.kind==='pairing')await fill();
  }else await prefetch();
}
for(const [id,provider] of [['open-chatgpt','ChatGPT'],['open-claude','Claude']]) {
  document.getElementById(id).addEventListener('click',event=>{
    event.preventDefault();run(()=>prepare(provider),'Opening '+provider+' connector setup…');
  });
}
// This popup only opens after a toolbar invocation. Keep VSC requests explicit: navigation
// never starts a tunnel or asks for provider credentials. A recognized VSC approval page is autofilled.
run(async()=>{const saved=await chrome.storage.local.get('preferredRoute');if(['quick','stable'].includes(saved.preferredRoute))document.getElementById('route').value=saved.preferredRoute;await prepare();},'Opening setup…');
