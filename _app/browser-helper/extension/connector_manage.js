/* Scoped connector replacement for explicit auto-reconnect consent. Never runs on
   chat pages. An old endpoint, not the display name alone, identifies a connector. */
(() => {
  'use strict';
  const VERSION='1.3.0', NAME='Video Screenshot Compiler';
  if(globalThis.__vscConnectorManage?.version===VERSION)return;
  const norm=v=>String(v||'').replace(/\s+/g,' ').trim().toLowerCase();
  const text=e=>norm(e?.innerText||e?.textContent||e?.getAttribute?.('aria-label')||'');
  const visible=e=>!!e&&e.isConnected&&!e.closest('[hidden],[inert],[aria-hidden="true"],textarea,[contenteditable="true"],[role="log"]')&&
    getComputedStyle(e).display!=='none'&&getComputedStyle(e).visibility!=='hidden'&&e.getClientRects().length>0;
  const all=(root,sel)=>[...root.querySelectorAll(sel)].filter(visible);
  const buttons=root=>all(root,'button,[role=button],[role=menuitem],a').filter(e=>!e.disabled&&e.getAttribute('aria-disabled')!=='true');
  const label=e=>text(e)||norm(e.getAttribute('aria-label'));
  const inner=nodes=>nodes.filter(e=>!nodes.some(o=>o!==e&&e.contains(o)));
  const modal=()=>inner(all(document,'[role=dialog],[role=alertdialog],[aria-modal=true],dialog'));
  const error=note=>({state:'blocked',note});
  const URLof=v=>{try{const u=new URL(v);return u.protocol==='https:'&&!u.username&&!u.password&&!u.port?u:null;}catch{return null;}};
  const endpoint=v=>{const u=URLof(v);return u&&u.pathname.replace(/\/$/,'')==='/mcp'&&!u.search&&!u.hash?u.origin+'/mcp':null;};
  let state=null;
  function context(o) {
    if(!o||!['ChatGPT','Claude'].includes(o.provider)||typeof o.run_id!=='string'||
       !/^[A-Za-z0-9_-]{20,80}$/.test(o.run_id)||!endpoint(o.previous_endpoint)||!endpoint(o.endpoint))throw new Error('Invalid reconnect context.');
    if(state?.id!==o.run_id)state={id:o.run_id,menu:false,confirm:false,identity:false,detail:false,old:o.previous_endpoint};
    if(state.old!==o.previous_endpoint)throw new Error('Connector identity changed.');
    const host=o.provider==='ChatGPT'?'chatgpt.com':'claude.ai';
    if(location.protocol!=='https:'||location.host!==host)throw new Error('Wrong provider page.');
    const route=o.provider==='ChatGPT'?/^\/plugins(?:\/[^/]+)?\/?$/.test(location.pathname):
      location.pathname==='/new'&&location.hash==='#customize/connectors';
    if(!route)throw new Error('Not on connector settings.');
    return state;
  }
  function smallestName(root=document) {
    return all(root,'h1,h2,h3,h4,h5,h6,span,div,p,a,button').filter(e=>text(e)===norm(NAME)&&
      ![...e.children].some(c=>text(c)===norm(NAME)));
  }
  function urls(root) {
    const values=[...(root.innerText||'').matchAll(/https:\/\/[^\s<>"']+/g)].map(m=>m[0]);
    for(const e of all(root,'a[href],input:not([type=password]),[data-endpoint]'))
      values.push(e.getAttribute('href'),e.value,e.getAttribute('data-endpoint'));
    return [...new Set(values.map(endpoint).filter(Boolean))];
  }
  function targetRows() {
    const out=[];
    for(const name of smallestName()) {
      if(name.closest('[role=menu]'))continue;
      let row=name.parentElement;
      for(let n=0;row&&row!==document.body&&n<6;n++,row=row.parentElement) {
        // Never grow into the whole connector collection.
        if(smallestName(row).length>1)break;
        if(buttons(row).length) {out.push(row);break;}
      }
    }
    return [...new Set(out)];
  }
  function clickOne(found,stage) {
    if(found.length!==1)return error('A single '+stage+' control was not found.');
    const e=found[0];if(!visible(e))return error('Control changed.');
    const r=e.getBoundingClientRect();const hit=document.elementFromPoint(r.left+r.width/2,r.top+r.height/2);
    if(hit&&hit!==e&&!e.contains(hit))return error('A different dialog covers the control.');
    e.click();return {state:'clicked',step:stage};
  }
  const removeNames=['remove','delete','uninstall','remove connector','delete connector','remove plugin','delete plugin'];
  function removeStep(o) {
    const s=context(o),menus=inner(all(document,'[role=menu]'));
    const dialogs=modal();
    const confirm=dialogs.filter(d=>/remove|delete|uninstall/.test(text(d))&&(smallestName(d).length===1||all(d,'h1,h2,h3,h4,[role=heading]').some(h=>/^(remove|delete|uninstall) [\"“]?video screenshot compiler[\"”]?[?]?$/.test(text(h)))));
    if(confirm.length) {
      if(confirm.length!==1||!s.identity||!s.confirm)return error('An unrelated remove confirmation is open.');
      const r=clickOne(buttons(confirm[0]).filter(e=>[...removeNames,'confirm','yes, remove','yes, delete'].includes(label(e))),'confirm removal');
      if(r.state==='clicked'){s.confirm=false;s.removed=true;}return r;
    }
    if(menus.length) {
      if(menus.length!==1||!s.identity||!s.menu||!s.menuTrigger?.isConnected||
         s.menuTrigger.getAttribute('aria-expanded')!=='true'||!s.row?.isConnected||
         !urls(s.row).includes(endpoint(o.previous_endpoint)))return error('An unrelated menu is open.');
      const controlled=s.menuTrigger.getAttribute('aria-controls');
      if(controlled && menus[0].id!==controlled)return error('An unrelated menu is open.');
      const r=clickOne(buttons(menus[0]).filter(e=>removeNames.includes(label(e))),'remove VSC');
      if(r.state==='clicked'){s.menu=false;s.confirm=true;}return r;
    }
    const probe=globalThis.__vscFormHelper?.probe();
    if(probe&&['connection','authentication','pairing'].includes(probe.kind))return error('Finish the existing setup before reconnecting.');
    // Settings shells may be dialogs. Any other frontmost modal must be left alone.
    for(const d of dialogs)if(!/^(connectors|plugins|settings|customize)\b/.test(text(d))&& !s.detail)
      return error('Another dialog is open.');
    if(all(document,'[aria-busy=true],[role=progressbar]').length)return {state:'pending'};
    let rows=targetRows();
    if(rows.length>1)return error('More than one VSC connector is listed. Choose one manually.');
    if(!rows.length) {
      const heading=all(document,'h1,h2,h3,[role=heading]').some(e=>['connectors','plugins','custom connectors','my plugins'].includes(text(e)));
      if(!heading)return {state:'pending',note:'Waiting for connector list.'};
      return {state:'absent',matched:s.identity===true};
    }
    let row=rows[0], identities=urls(row);
    if(!identities.length && s.detail) {
      const roots=dialogs.filter(d=>smallestName(d).length===1);
      if(roots.length===1){row=roots[0];identities=urls(row);}
    }
    if(identities.length!==1||identities[0]!==endpoint(o.previous_endpoint)) {
      if(identities.includes(endpoint(o.endpoint)))return {state:'current'};
      // Open details only; never remove by a name match alone.
      if(!identities.length&&!s.detail) {
        const links=buttons(row).filter(e=>label(e)===norm(NAME));
        if(links.length===1){s.detail=true;return clickOne(links,'open VSC details');}
      }
      return error('The old VSC address could not be verified. Nothing was removed.');
    }
    s.identity=true;
    const direct=buttons(row).filter(e=>removeNames.includes(label(e)));
    if(direct.length){s.confirm=true;return clickOne(direct,'remove VSC');}
    const menu=buttons(row).filter(e=>e.getAttribute('aria-haspopup')==='menu'||
      /^(more|options|more options|actions|settings|manage|…|\.\.\.)$/.test(label(e)));
    if(menu.length===1){s.menu=true;s.menuTrigger=menu[0];s.row=row;return clickOne(menu,'open VSC menu');}
    if(!s.detail){
      const link=buttons(row).filter(e=>label(e)===norm(NAME));
      if(link.length===1){s.detail=true;return clickOne(link,'open VSC details');}
    }
    return error('The matching VSC connector has no recognized removal control.');
  }
  async function submit(o,details) {
    context(o);
    const page=globalThis.__vscFormHelper?.probe();
    if(!page||page.provider!==o.provider||!['connection','authentication'].includes(page.kind))return error('Connector form is not ready.');
    if(details.endpoint!==o.endpoint||details.provider!==o.provider)return error('New endpoint changed.');
    const r=await globalThis.__vscFormHelper.fill(details,false);
    if(r.warnings?.length)return error(r.warnings.join(' '));
    const roots=inner(all(document,'[role=dialog],[aria-modal=true],dialog,form')).filter(root=>
      /add custom (mcp server|connector)|authentication|oauth client/.test(text(root)));
    if(roots.length!==1)return error('The connector submission form is ambiguous.');
    const names=o.provider==='ChatGPT'?['create','create as a plugin','add','connect']:['continue','add','connect'];
    const options=buttons(roots[0]).filter(e=>names.includes(label(e)));
    return clickOne(options,'submit connector');
  }
  async function approve(details,flow) {
    const u=URLof(location.href);
    if(!u||u.origin!==details.origin||u.pathname!=='/authorize'||u.hash||details.flow!==flow)return error('Wrong VSC approval page.');
    await globalThis.__vscFormHelper.fillPair(details);
    const forms=all(document,'form').filter(f=>f.getAttribute('action')==='/authorize'&&
      f.querySelector('input[name=flow]')?.value===flow);
    if(forms.length!==1)return error('Ambiguous VSC approval.');
    const targets=buttons(forms[0]).filter(e=>['approve connection','approve this connection'].includes(label(e)));
    return clickOne(targets,'approve VSC');
  }
  globalThis.__vscConnectorManage=Object.freeze({version:VERSION,removeStep,submit,approve});
})();
