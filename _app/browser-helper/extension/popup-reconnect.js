/* Optional permission prompts must originate in the user click. */
(() => {
  const providers={ChatGPT:'reconnect-chatgpt',Claude:'reconnect-claude'};
  const hosts={ChatGPT:'https://chatgpt.com/*',Claude:'https://claude.ai/*'};
  const out=document.getElementById('reconnect-status');
  async function send(message){const r=await chrome.runtime.sendMessage(message);if(!r?.ok)throw new Error(r?.error||'Reload the helper.');return r.value;}
  async function refresh(){
    const r=await send({op:'reconnect_status'});
    for(const [p,id] of Object.entries(providers))document.getElementById(id).checked=!!r.autoReconnectProviders?.[p] && (r.offline || r.service?.providers?.[p]?.enabled!==false);
    out.textContent=r.offline?'VSC is offline.':Object.keys(providers).map(p=>{
      const s=r.service?.providers?.[p],note=r.reconnectNotes?.[p]?.message;
      return p+': '+(!s?.enabled?'Off':s.state==='manual'?(note||s.message):(s.message||note||'Waiting'));
    }).join('\n');
  }
  for(const [provider,id] of Object.entries(providers))document.getElementById(id).addEventListener('change',async e=>{
    const el=e.target,enabled=el.checked;el.disabled=true;
    try{
      // This grant is broader than manual activeTab: explain it before the click.
      if(enabled&&!await chrome.permissions.request({origins:[hosts[provider],'https://*.trycloudflare.com/*']}))
        throw new Error('Permission declined. Manual autofill still works.');
      await send({op:'reconnect_configure',provider,enabled});await refresh();
    }catch(error){el.checked=!enabled;out.textContent=error.message;}finally{el.disabled=false;}
  });
  document.getElementById('reconnect-check').addEventListener('click',async()=>{
    try{await send({op:'reconnect_check_now'});await refresh();}catch(e){out.textContent=e.message;}
  });
  refresh().catch(e=>{out.textContent=e.message;});
})();
