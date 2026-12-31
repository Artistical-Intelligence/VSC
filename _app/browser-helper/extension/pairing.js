/* Exact-origin /authorize content script. Never submits or approves. */
(async()=>{
  const page=globalThis.__vscFormHelper?.probe();
  if(page?.kind!=='pairing'||globalThis.__vscPairingStarted)return;
  globalThis.__vscPairingStarted=true;
  const hint=document.getElementById('vsc-pair-status');
  try {
    if(hint)hint.textContent='Getting pairing code from VSC…';
    const reply=await chrome.runtime.sendMessage({op:'pair_from_page',provider:page.provider,page_url:page.page_url,flow:page.flow});
    if(!reply?.ok)throw new Error(reply?.error||'Open the VSC helper to fill the code.');
    await globalThis.__vscFormHelper.fillPair(reply.value);
  }catch(e){if(hint)hint.textContent=e.message||'Open the VSC helper to fill the code.';}
})();
