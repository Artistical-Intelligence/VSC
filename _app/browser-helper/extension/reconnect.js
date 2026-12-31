/* Opt-in Quick Tunnel reconnection. Only extension-created connector tabs are
   operated; no chat contents, cookies, passwords, private provider APIs or SSH. */
(() => {
  'use strict';
  const ALARM='vsc-quick-reconnect', NAME='Video Screenshot Compiler';
  const HOST='com.videoscreenshotcompiler.connection_autofill';
  const LIST={ChatGPT:'https://chatgpt.com/plugins',Claude:'https://claude.ai/new#customize/connectors'};
  const FORM={...LIST,Claude:'https://claude.ai/new?modal=add-custom-connector#customize/connectors'};
  const HOSTS={ChatGPT:'https://chatgpt.com/*',Claude:'https://claude.ai/*'};
  const pause=ms=>new Promise(resolve=>setTimeout(resolve,ms));
  let busy=false, storageQueue=Promise.resolve();
  function updateMap(key,edit) {
    const work=storageQueue.then(async()=>{
      const data=await chrome.storage.local.get(key),map=data[key]||{};
      edit(map);await chrome.storage.local.set({[key]:map});return map;
    });
    storageQueue=work.catch(()=>{});return work;
  }
  const activeProviders=new Set();
  const cleanURL=value=>{try{const u=new URL(value);return u.protocol==='https:'&&!u.username&&!u.password&&!u.port?u:null;}catch{return null;}};
  const native=async value=>{const r=await chrome.runtime.sendNativeMessage(HOST,value);if(!r?.ok)throw new Error(r?.error||'VSC is offline.');return r.value;};
  let identity;
  async function owner() {
    if(!identity)identity=(async()=>{const s=await chrome.storage.local.get('reconnectOwner');if(s.reconnectOwner)return s.reconnectOwner;
      const id=crypto.randomUUID();await chrome.storage.local.set({reconnectOwner:id});return id;})();return identity;
  }
  async function call(operation,args={}){return native({op:'reconnect',operation,owner:await owner(),...args});}
  async function saveNote(provider,message) {
    await updateMap('reconnectNotes',notes=>{notes[provider]={message:String(message).slice(0,300),at:Date.now()};});
  }
  async function rememberRun(provider,value) {
    await updateMap('reconnectRuns',runs=>{if(value)runs[provider]=value;else delete runs[provider];});
  }
  async function configure(provider,enabled) {
    if(!Object.hasOwn(HOSTS,provider)||typeof enabled!=='boolean')throw new Error('Choose a provider.');
    if(enabled&&!await chrome.permissions.contains({origins:[HOSTS[provider],'https://*.trycloudflare.com/*']}))
      throw new Error('Allow the provider and Quick Tunnel sites first.');
    const s=await call('configure',{provider,enabled});
    await updateMap('autoReconnectProviders',providers=>{providers[provider]=enabled;});
    await alarms();return s;
  }
  async function alarms() {
    const saved=await chrome.storage.local.get('autoReconnectProviders');
    if(Object.values(saved.autoReconnectProviders||{}).some(Boolean)) {
      if(!await chrome.alarms.get(ALARM))await chrome.alarms.create(ALARM,{periodInMinutes:1});
    }else await chrome.alarms.clear(ALARM);
  }
  async function execute(tabId,files,func,args) {
    if(files)await chrome.scripting.executeScript({target:{tabId},files});
    if(func){const r=await chrome.scripting.executeScript({target:{tabId},func,args:args||[]});return r?.[0]?.result;}
  }
  async function validTab(id,provider,approvalOrigin=null) {
    const tab=await chrome.tabs.get(id),u=cleanURL(tab.url);
    if(tab.status==='loading')return null;
    if(!u)throw new Error('Setup tab has no accessible address.');
    if(approvalOrigin && u.origin===approvalOrigin && u.pathname==='/authorize'&&!u.hash)return tab;
    const expected=provider==='ChatGPT'?'chatgpt.com':'claude.ai';
    if(u.host!==expected)throw new Error('Finish sign-in manually, then reconnect.');
    const allowed=provider==='ChatGPT'?/^\/plugins(?:\/[^/]+)?\/?$/.test(u.pathname):u.pathname==='/new'&&u.hash==='#customize/connectors';
    if(!allowed)throw new Error('The setup tab left connector settings.');
    return tab;
  }
  async function guard(job,stage=null) {
    const p=job.provider;
    const pref=await chrome.storage.local.get('autoReconnectProviders');
    if(!pref.autoReconnectProviders?.[p])throw new Error('Automatic reconnection was stopped.');
    if(Date.now()>job.deadline)throw new Error('Reconnection timed out. Review the setup page.');
    return call('check',{provider:p,run_id:job.run_id,...(stage?{stage}:{})});
  }
  async function ownedPages(rootId) {
    const tabs=await chrome.tabs.query({}),ids=new Set([rootId]);
    // Accept only descendants opened by this reconnect's own setup tab.
    for(let i=0;i<5;i++)for(const t of tabs)if(ids.has(t.openerTabId))ids.add(t.id);
    return tabs.filter(t=>ids.has(t.id));
  }
  async function publicHealth(job) {
    const u=cleanURL(job.endpoint);if(!u||!/^https:\/\/[a-z0-9-]+\.trycloudflare\.com$/.test(u.origin))throw new Error('Invalid Quick Tunnel address.');
    const response=await fetch(u.origin+'/health',{cache:'no-store',credentials:'omit',redirect:'error',signal:AbortSignal.timeout(10000)});
    if(!response.ok)throw new Error('New tunnel is not reachable; old connector unchanged.');
    const data=await response.json();if(!job.connection_id||data.connection_id!==job.connection_id)throw new Error('New address does not reach this VSC instance.');
    return u.origin;
  }
  async function removeOld(job) {
    let absent=0;
    for(let step=0;step<25;step++) {
      await guard(job);const tab=await validTab(job.tabId,job.provider);
      if(!tab){await pause(400);continue;}
      await execute(job.tabId,['form.js','connector_manage.js']);
      // Persist intent before an operation which may remove a connector.
      await guard(job,'removing');
      const r=await execute(job.tabId,null,o=>globalThis.__vscConnectorManage.removeStep(o),[job]);
      if(r?.state==='blocked')throw new Error(r.note);
      if(r?.state==='current')throw new Error('The new address is already configured. Check it manually; no duplicate was added.');
      if(r?.state==='absent'){if(!r.matched)throw new Error('Old VSC connector not found in this account. Nothing was added or removed.');if(++absent>=2)return;}else absent=0;
      await pause(r?.state==='clicked'?900:400);
    }
    throw new Error('The old connector could not be confirmed removed.');
  }
  async function openAdd(job) {
    await guard(job,'creating');await chrome.tabs.update(job.tabId,{url:FORM[job.provider]});
    let reset=false;
    for(let i=0;i<50;i++){
      await pause(400);await guard(job);
      if(!await validTab(job.tabId,job.provider))continue;
      await execute(job.tabId,['form.js','navigation.js','connector_manage.js']);
      if(!reset){await execute(job.tabId,null,()=>globalThis.__vscSetupNavigator.reset());reset=true;}
      const r=await execute(job.tabId,null,()=>globalThis.__vscSetupNavigator.step());
      if(r?.state==='ready')return;
      if(r?.state==='blocked')throw new Error(r.note);
    }
    throw new Error('Add connector form did not open.');
  }
  async function submitAndApprove(job,origin,details) {
    const submitted=new Map();let flowApproved=false;
    for(let n=0;n<150;n++) {
      const check=await guard(job);
      if(check.confirmed)return true;
      const pages=await ownedPages(job.tabId);
      const approval=pages.filter(t=>{const u=cleanURL(t.url);return t.status!=='loading'&&u?.origin===origin&&u.pathname==='/authorize'&&!u.hash;});
      if(approval.length>1)throw new Error('Several VSC approval pages opened; choose one manually.');
      if(approval.length===1&&!flowApproved) {
        const tab=approval[0];await guard(job,'approving');
        await execute(tab.id,['form.js','connector_manage.js']);
        const probe=await execute(tab.id,null,()=>globalThis.__vscFormHelper.probe());
        if(probe?.kind!=='pairing'||probe.provider!==job.provider)throw new Error('Approval page does not match this provider.');
        const bound=typeof cachedBoundPair==='function' ? await cachedBoundPair('quick',job.provider,tab.url,probe.flow) :
          await native({op:'pair',route:'quick',provider:job.provider,page_url:tab.url,flow:probe.flow});
        await guard(job,'approving');
        // Never persist the code, authorization URL, or flow in extension storage.
        const r=await execute(tab.id,null,(d,f)=>globalThis.__vscConnectorManage.approve(d,f),[bound,probe.flow]);
        if(r?.state!=='clicked')throw new Error(r?.note||'Approval control was not recognized.');
        flowApproved=true;await guard(job,'verifying');
      }
      if(!flowApproved) {
        const tab=await validTab(job.tabId,job.provider,origin);
        if(tab&&cleanURL(tab.url)?.origin!==origin) {
          await execute(tab.id,['form.js','connector_manage.js']);
          const probe=await execute(tab.id,null,()=>globalThis.__vscFormHelper.probe());
          if(probe?.kind==='blocked')throw new Error(probe.note||'Another dialog is open.');
          if(['connection','authentication'].includes(probe?.kind)) {
            // Authentication is a separate form. Never resubmit the same form
            // blindly after timeout or a provider-side validation failure.
            if(!submitted.has(probe.kind)) {
              await guard(job,'creating');
              const r=await execute(tab.id,null,(o,d)=>globalThis.__vscConnectorManage.submit(o,d),[job,details]);
              if(r?.state!=='clicked')throw new Error(r?.note||'Create control was not recognized.');
              submitted.set(probe.kind,Date.now());
            }else if(Date.now()-submitted.get(probe.kind)>18000)
              throw new Error('The submitted form is still open. Review its validation or authorization error.');
          }
        }
      }
      await pause(800);
    }
    return false;
  }
  async function run(job) {
    activeProviders.add(job.provider);let keepalive=null,reason='manual';
    job.deadline=Date.now()+210000;
    try {
      keepalive=chrome.runtime.connectNative(HOST);keepalive.onDisconnect.addListener(()=>{});
      let origin;
      for(let attempt=0;attempt<3;attempt++) {
        try{origin=await publicHealth(job);break;}catch(e){if(attempt===2){reason='unreachable';throw e;}await pause(1500*(attempt+1));await guard(job);}
      }
      await guard(job,'opening');
      const details=await native({op:'details',route:'quick',provider:job.provider});
      if(details.endpoint!==job.endpoint)throw new Error('Tunnel changed before setup.');
      // Use a dedicated tab, never the user's active conversation.
      const tab=await chrome.tabs.create({url:LIST[job.provider],active:false});job.tabId=tab.id;
      await rememberRun(job.provider,{run_id:job.run_id,tabId:job.tabId});
      await saveNote(job.provider,'Reconnecting…');
      await removeOld(job);await openAdd(job);
      if(!await submitAndApprove(job,origin,details)){reason='unverified';throw new Error('Approval is not yet confirmed by VSC.');}
      await saveNote(job.provider,'Authorized. MCP activity appears in Check connections.');
      // Only close our setup tab and its exact, verified VSC/OAuth callback pages.
      for(const owned of await ownedPages(job.tabId)) {
        const u=cleanURL(owned.url);
        if(owned.id===job.tabId) {
          try{if(await validTab(owned.id,job.provider,origin))await chrome.tabs.remove(owned.id);}catch{}
        } else if(u?.origin===origin&&u.pathname==='/authorize')await chrome.tabs.remove(owned.id);
      }
    }catch(e){
      await call('failed',{provider:job.provider,run_id:job.run_id,reason}).catch(()=>{});
      await saveNote(job.provider,e.message||'Stopped. Review connector settings.');
      // Leave failed setup pages available to inspect; never close the user's tabs.
    }finally{
      try{keepalive?.disconnect();}catch{}
      await rememberRun(job.provider,null);activeProviders.delete(job.provider);
    }
  }
  async function poll() {
    if(busy)return;busy=true;
    try {
      const saved=await chrome.storage.local.get(['autoReconnectProviders','reconnectRuns']);
      if(!Object.values(saved.autoReconnectProviders||{}).some(Boolean))return;
      for(const [p,r] of Object.entries(saved.reconnectRuns||{}))if(!activeProviders.has(p)) {
        await call('failed',{provider:p,run_id:r.run_id,reason:'interrupted'});await rememberRun(p,null);
      }
      const status=await call('status');
      for(const provider of ['ChatGPT','Claude']){
        if(!saved.autoReconnectProviders?.[provider]||activeProviders.has(provider))continue;
        if(status.providers?.[provider]?.state!=='pending'||!status.providers[provider].this_browser)continue;
        if(!await chrome.permissions.contains({origins:[HOSTS[provider],'https://*.trycloudflare.com/*']})){
          await saveNote(provider,'Browser permission missing. Disable/re-enable auto-reconnect.');continue;
        }
        const claim=await call('claim',{provider});if(claim.claimed)void run(claim);
      }
    }catch{/* Offline VSC is not a reason to open tabs or recreate connectors. */}
    finally{busy=false;}
  }
  async function status() {
    const local=await chrome.storage.local.get(['autoReconnectProviders','reconnectNotes']);
    try{
      const service=await call('status');
      return {...local,service};
    }catch{return {...local,offline:true};}
  }
  chrome.runtime.onMessage.addListener((m,s,reply)=>{
    if(s.id!==chrome.runtime.id||s.url!==chrome.runtime.getURL('popup.html')||s.tab||!m)return false;
    let task;
    if(m.op==='reconnect_configure')task=configure(m.provider,m.enabled);
    else if(m.op==='reconnect_status')task=status();
    else if(m.op==='reconnect_check_now')task=poll().then(status);
    else return false;
    task.then(value=>reply({ok:true,value}),e=>reply({ok:false,error:e.message}));return true;
  });
  chrome.alarms.onAlarm.addListener(a=>{if(a.name===ALARM)void poll();});
  chrome.runtime.onStartup.addListener(()=>{void alarms().then(poll);});
  chrome.runtime.onInstalled.addListener(()=>{void alarms().then(poll);});
  // Recover a missing alarm after extension updates or browser restarts.
  void alarms().catch(()=>{});
  globalThis.__vscAutoReconnect=Object.freeze({configure,status,poll,publicHealth,validTab,ownedPages});
})();
