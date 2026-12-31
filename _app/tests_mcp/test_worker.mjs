import assert from 'node:assert/strict';
import {pathToFileURL} from 'node:url';
const file=process.argv[2]?pathToFileURL(process.argv[2]):new URL('../web_bridge/worker.mjs',import.meta.url);
const {VscBridge,default:worker}=await import(file);
const origin='https://vsc-video-aaaaaaaaaaaa.owner.workers.dev';
const env={PUBLIC_ORIGIN:origin,DEVICE_KEY:'private-device-key'};
class Storage {
  constructor(){this.map=new Map();this.alarm=null;}
  async get(k){return structuredClone(this.map.get(k));}
  async put(k,v){this.map.set(k,structuredClone(v));}
  async delete(k){if(Array.isArray(k)){for(const x of k)this.map.delete(x);}else this.map.delete(k);}
  async getAlarm(){return this.alarm;}
  async setAlarm(x){this.alarm=x;}
  async transaction(fn){return fn(this);}
  async list({prefix=''}={}){return new Map([...this.map].filter(([k])=>k.startsWith(prefix)));}
}
let tests=0;
async function test(name,fn){try{await fn();tests++;console.log('PASS '+name);}catch(e){console.error('FAIL '+name,e);process.exitCode=1;}}
function build(){
 const ctx={storage:new Storage(),sockets:[],getWebSockets(){return this.sockets;},setWebSocketAutoResponse(){}};
 return {ctx,bridge:new VscBridge(ctx,env)};
}
function req(path,method='GET',data=undefined,headers={}){
 let body=data===undefined?undefined:(typeof data==='string'?data:JSON.stringify(data));
 return new Request(origin+path,{method,body,headers:{'Content-Type':'application/json',...headers}});
}
async function form(bridge,path,data,headers={}){
 return bridge.fetch(req(path,'POST',new URLSearchParams(data).toString(),{'Content-Type':'application/x-www-form-urlencoded',...headers}));
}
const dig=async s=>Buffer.from(await crypto.subtle.digest('SHA-256',new TextEncoder().encode(s))).toString('base64url');
async function register(bridge,extra={}){
 const r=await bridge.fetch(req('/register','POST',{redirect_uris:['https://chatgpt.com/connector_platform/oauth_redirect'],...extra}));
 assert.equal(r.status,201);return r.json();
}
async function authorization(bridge,client,code='pairing_code_123456789012345',scope='video.read offline_access'){
 const verifier='a'.repeat(43),challenge=await dig(verifier);
 const query=new URLSearchParams({client_id:client.client_id,redirect_uri:client.redirect_uris[0],response_type:'code',code_challenge_method:'S256',code_challenge:challenge,resource:origin+'/mcp',scope,state:'original-state'});
 const view=await bridge.fetch(req('/authorize?'+query));assert.equal(view.status,200);
 const html=await view.text();const flow=html.match(/name="flow" value="([a-f0-9]+)"/)[1];
 const pair=await bridge.fetch(req('/device/pair','POST',{code},{Authorization:'Bearer '+env.DEVICE_KEY}));assert.equal(pair.status,200);
 const consent=await form(bridge,'/authorize',{flow,pairing_code:code},{Origin:origin});assert.equal(consent.status,303);
 const redirect=new URL(consent.headers.get('Location'));assert.equal(redirect.searchParams.get('state'),'original-state');
 return {code:redirect.searchParams.get('code'),verifier,flow};
}
async function exchange(bridge,client,a,extra={}){
 return form(bridge,'/token',{grant_type:'authorization_code',client_id:client.client_id,redirect_uri:client.redirect_uris[0],code:a.code,code_verifier:a.verifier,resource:origin+'/mcp',...extra});
}
await test('Pinned worker origin rejects wrong host',async()=>{
 const r=await worker.fetch(new Request('https://evil.test/health'),env);assert.equal(r.status,403);
});
await test('OAuth discovery and refresh scope',async()=>{
 const {bridge}=build();const r=await bridge.fetch(req('/.well-known/oauth-authorization-server'));const m=await r.json();
 assert.equal(m.issuer,origin);assert(m.scopes_supported.includes('offline_access'));assert(m.code_challenge_methods_supported.includes('S256'));
 const resource=await (await bridge.fetch(req('/.well-known/oauth-protected-resource/mcp'))).json();assert.equal(resource.resource,origin+'/mcp');
});
await test('Unauthenticated MCP and device denied',async()=>{
 const {bridge}=build();let r=await bridge.fetch(req('/mcp','POST',{jsonrpc:'2.0',id:1,method:'ping'}));
 assert.equal(r.status,401);assert(r.headers.get('WWW-Authenticate').includes('oauth-protected-resource'));
 assert.equal((await bridge.fetch(req('/device/pair','POST',{code:'pair_12345678901234567'}))).status,401);
});
await test('Bad Origin and oversized bodies rejected',async()=>{
 const {bridge}=build();assert.equal((await bridge.fetch(req('/register','POST',{}, {Origin:'https://evil.test'}))).status,403);
 assert.equal((await bridge.fetch(req('/register','POST','x'.repeat(140000)))).status,413);
});
await test('External OAuth callback rejected',async()=>{
 const {bridge}=build();assert.equal((await bridge.fetch(req('/register','POST',{redirect_uris:['https://evil.test/callback']}))).status,400);
});
await test('Consent escapes untrusted client names',async()=>{
 const {bridge}=build();const c=await register(bridge,{client_name:'<script>alert(1)</script>'});
 const params=new URLSearchParams({client_id:c.client_id,redirect_uri:c.redirect_uris[0],response_type:'code',code_challenge_method:'S256',code_challenge:'a'.repeat(43)});
 const r=await bridge.fetch(req('/authorize?'+params)),h=await r.text();assert(!h.includes('<script>'));assert(h.includes('<b>ChatGPT</b>'));assert(!h.includes('<script>'));
});
await test('PKCE exchange, wrong verifier and one-time code',async()=>{
 const {bridge}=build();const c=await register(bridge),a=await authorization(bridge,c);
 assert.equal((await exchange(bridge,c,a,{code_verifier:'b'.repeat(43)})).status,400);
 const response=await exchange(bridge,c,a);assert.equal(response.status,200);const t=await response.json();assert.equal(t.token_type,'Bearer');assert(t.refresh_token);
 assert.equal((await exchange(bridge,c,a)).status,400);
 const offline=await bridge.fetch(req('/mcp','POST',{jsonrpc:'2.0',id:1,method:'ping'},{Authorization:'Bearer '+t.access_token}));assert.equal(offline.status,503);
});
await test('Wrong resource cannot redeem code',async()=>{
 const {bridge}=build();const c=await register(bridge),a=await authorization(bridge,c);
 assert.equal((await exchange(bridge,c,a,{resource:'https://evil.test/mcp'})).status,400);
 assert.equal((await exchange(bridge,c,a)).status,200);
});
await test('Refresh rotation and owner revocation',async()=>{
 const {bridge}=build();const c=await register(bridge),a=await authorization(bridge,c);const t=await (await exchange(bridge,c,a)).json();
 const p={grant_type:'refresh_token',client_id:c.client_id,refresh_token:t.refresh_token,resource:origin+'/mcp'};
 const r=await form(bridge,'/token',p);assert.equal(r.status,200);const next=await r.json();
 assert.equal((await form(bridge,'/token',p)).status,400);
 assert.equal((await bridge.fetch(req('/device/revoke','POST',{}, {Authorization:'Bearer '+env.DEVICE_KEY}))).status,200);
 assert.equal((await form(bridge,'/token',{...p,refresh_token:next.refresh_token})).status,400);
 assert.equal((await bridge.fetch(req('/mcp','POST',{jsonrpc:'2.0',id:1,method:'ping'},{Authorization:'Bearer '+next.access_token}))).status,401);
});
await test('Owner revocation invalidates outstanding authorization codes',async()=>{
 const {bridge}=build();const c=await register(bridge),a=await authorization(bridge,c);
 await bridge.fetch(req('/device/revoke','POST',{}, {Authorization:'Bearer '+env.DEVICE_KEY}));
 assert.equal((await exchange(bridge,c,a)).status,400);
});
await test('Confidential client requires its secret',async()=>{
 const {bridge}=build();const c=await register(bridge,{token_endpoint_auth_method:'client_secret_post'}),a=await authorization(bridge,c);
 assert.equal((await exchange(bridge,c,a)).status,401);
 assert.equal((await exchange(bridge,c,a,{client_secret:c.client_secret})).status,200);
});
await test('Authenticated MCP forwards bounded chunks to the real socket',async()=>{
 const {bridge,ctx}=build();const c=await register(bridge),a=await authorization(bridge,c),t=await (await exchange(bridge,c,a)).json();
 const socket={readyState:1,send(raw){const e=JSON.parse(raw);const response=JSON.stringify({jsonrpc:'2.0',id:e.message.id,result:{text:'hello '+ 'x'.repeat(70000)}});
  setTimeout(()=>{for(let i=0;i<2;i++)bridge.webSocketMessage(socket,JSON.stringify({id:e.id,type:'part',index:i,total:2,text:response.slice(i*60000,(i+1)*60000)}));},1);}};
 ctx.sockets=[socket];
 const r=await bridge.fetch(req('/mcp','POST',{jsonrpc:'2.0',id:4,method:'ping'},{Authorization:'Bearer '+t.access_token}));
 assert.equal(r.status,200);const data=await r.json();assert.equal(data.id,4);assert(data.result.text.startsWith('hello'));
 assert.equal(ctx.storage.map.size>0,true);assert(!JSON.stringify([...ctx.storage.map]).includes('hello'));
});
await test('Wrong-socket replies cannot complete pending work',async()=>{
 const {bridge}=build();let resolved=false;const real={};const other={};
 bridge.pending.set('x',{socket:real,parts:[],size:0,total:null,timer:setTimeout(()=>{},100),resolve(){resolved=true;},reject(){}});
 bridge.webSocketMessage(other,JSON.stringify({id:'x',type:'part',index:0,total:1,text:'{"jsonrpc":"2.0","id":1,"result":{}}'}));
 assert.equal(resolved,false);bridge.rejectPending('x','cleanup');
});
await test('Rate limiting blocks registration floods',async()=>{
 const {bridge}=build();for(let i=0;i<6;i++)await register(bridge);
 assert.equal((await bridge.fetch(req('/register','POST',{redirect_uris:['https://chatgpt.com/connector_platform/oauth_redirect']}))).status,429);
});
await test('Expired control records removed by alarm',async()=>{
 const {bridge,ctx}=build();await ctx.storage.put('old',{exp:1});await ctx.storage.put('new',{exp:Date.now()/1000+100});
 await bridge.alarm();assert.equal(await ctx.storage.get('old'),undefined);assert(await ctx.storage.get('new'));
});
for (const host of ['claude.ai','claude.com']) {
 await test('Claude OAuth end-to-end '+host,async()=>{
  const {bridge}=build();const c=await register(bridge,{redirect_uris:[`https://${host}/api/mcp/auth_callback`],client_name:'Claude'});
  const a=await authorization(bridge,c),t=await (await exchange(bridge,c,a)).json();assert(t.access_token);assert(t.refresh_token);
  const r=await form(bridge,'/token',{grant_type:'refresh_token',client_id:c.client_id,refresh_token:t.refresh_token,resource:origin+'/mcp'});assert.equal(r.status,200);
 });
}
await test('Claude redirect spoofing is rejected',async()=>{
 for(const uri of ['https://claude.ai.evil.test/api/mcp/auth_callback','https://claude.ai/other','https://claude.ai/api/mcp/auth_callback?next=evil','https://claude.ai@evil.test/api/mcp/auth_callback']){
  const {bridge}=build();assert.equal((await bridge.fetch(req('/register','POST',{redirect_uris:[uri]}))).status,400);
 }
});
await test('ChatGPT and Claude independent grants',async()=>{
 const {bridge}=build();const c=await register(bridge);const a=await authorization(bridge,c);const ct=await (await exchange(bridge,c,a)).json();
 const d=await register(bridge,{redirect_uris:['https://claude.ai/api/mcp/auth_callback']});const b=await authorization(bridge,d);const dt=await (await exchange(bridge,d,b)).json();
 assert.notEqual(ct.access_token,dt.access_token);
 const r=await form(bridge,'/token',{grant_type:'refresh_token',client_id:c.client_id,refresh_token:dt.refresh_token,resource:origin+'/mcp'});assert.equal(r.status,400);
});
await test('Helper pairing code is bound to one live authorization flow',async()=>{
 const {bridge}=build();const c=await register(bridge,{redirect_uris:['https://claude.ai/api/mcp/auth_callback']});
 async function start(){
  const q=new URLSearchParams({client_id:c.client_id,redirect_uri:c.redirect_uris[0],response_type:'code',code_challenge_method:'S256',code_challenge:'a'.repeat(43)});
  const r=await bridge.fetch(req('/authorize?'+q));assert.equal(r.status,200);
  return (await r.text()).match(/name="flow" value="([a-f0-9]+)"/)[1];
 }
 const first=await start(),second=await start(),code='helper_pairing_123456789012345';
 const result=await bridge.fetch(req('/device/pair','POST',{code,flow:first,client_id:c.client_id,redirect_uri:c.redirect_uris[0]},{Authorization:'Bearer '+env.DEVICE_KEY}));
 assert.equal(result.status,200);assert.equal((await result.json()).flow_verified,true);
 assert.equal((await form(bridge,'/authorize',{flow:second,pairing_code:code},{Origin:origin})).status,403);
 assert.equal((await form(bridge,'/authorize',{flow:first,pairing_code:code},{Origin:origin})).status,303);
});
await test('Helper rejects a missing or mismatched flow before issuing a code',async()=>{
 const {bridge}=build();const code='helper_pairing_123456789012345';
 const result=await bridge.fetch(req('/device/pair','POST',{code,flow:'f'.repeat(32),client_id:'missing',redirect_uri:'https://claude.ai/api/mcp/auth_callback'},{Authorization:'Bearer '+env.DEVICE_KEY}));
 assert.equal(result.status,403);
 assert.equal(await bridge.get('pair'),null);
});

await test('Approval HTML preserves a valid same-origin POST and callback',async()=>{
 const {bridge}=build(),c=await register(bridge);
 const q=new URLSearchParams({client_id:c.client_id,redirect_uri:c.redirect_uris[0],response_type:'code',code_challenge_method:'S256',code_challenge:'a'.repeat(43)});
 const r=await bridge.fetch(req('/authorize?'+q));
 assert.equal(r.headers.get('referrer-policy'),'same-origin');
 assert(r.headers.get('content-security-policy').includes("form-action 'self' "+c.redirect_uris[0]));
 assert.equal((await form(bridge,'/authorize',{},{Origin:'null'})).status,403);
});
await test('Distinct provider pairing codes survive concurrent starts',async()=>{
 const {bridge}=build();const clients=[await register(bridge),await register(bridge,{redirect_uris:['https://claude.ai/api/mcp/auth_callback']})],flows=[];
 for(let i=0;i<2;i++){
  const c=clients[i],q=new URLSearchParams({client_id:c.client_id,redirect_uri:c.redirect_uris[0],response_type:'code',code_challenge_method:'S256',code_challenge:'a'.repeat(43)});
  const h=await (await bridge.fetch(req('/authorize?'+q))).text(),flow=h.match(/name="flow" value="([a-f0-9]+)"/)[1];flows.push(flow);
  const r=await bridge.fetch(req('/device/pair','POST',{code:'pairing_provider_'+i+'_12345678',flow,client_id:c.client_id,redirect_uri:c.redirect_uris[0]},{Authorization:'Bearer '+env.DEVICE_KEY}));assert.equal(r.status,200);
 }
 for(let i=0;i<2;i++)assert.equal((await form(bridge,'/authorize',{flow:flows[i],pairing_code:'pairing_provider_'+i+'_12345678'},{Origin:origin})).status,303);
});
await test('Provider check distinguishes authorization from actual tool discovery',async()=>{
 const {bridge,ctx}=build(),c=await register(bridge),a=await authorization(bridge,c);
 let state=await (await bridge.fetch(req('/device/status','GET',undefined,{Authorization:'Bearer '+env.DEVICE_KEY}))).json();
 assert(!state.services.ChatGPT.authorized);assert(state.services.ChatGPT.approved_at);assert(!state.services.ChatGPT.tools_discovered_at);
 const t=await (await exchange(bridge,c,a)).json();
 const socket={readyState:1,send(raw){const e=JSON.parse(raw);setTimeout(()=>bridge.webSocketMessage(socket,JSON.stringify({id:e.id,type:'part',index:0,total:1,text:JSON.stringify({jsonrpc:'2.0',id:e.message.id,result:{tools:[]}})})),1);}};ctx.sockets=[socket];
 await bridge.fetch(req('/mcp','POST',{jsonrpc:'2.0',id:77,method:'tools/list'},{Authorization:'Bearer '+t.access_token}));
 state=await (await bridge.fetch(req('/device/status','GET',undefined,{Authorization:'Bearer '+env.DEVICE_KEY}))).json();
 assert(state.services.ChatGPT.authorized);assert(state.services.ChatGPT.tools_discovered_at);assert(!state.services.Claude.authorized);
 assert(!JSON.stringify(state).includes(t.access_token));assert(!JSON.stringify(state).includes(t.refresh_token));
 await bridge.fetch(req('/device/revoke','POST',{}, {Authorization:'Bearer '+env.DEVICE_KEY}));
 state=await (await bridge.fetch(req('/device/status','GET',undefined,{Authorization:'Bearer '+env.DEVICE_KEY}))).json();assert(!state.services.ChatGPT.authorized);
});

await test('Private relay methods cannot be invoked by an OAuth MCP client',async()=>{
 const {bridge,ctx}=build(),c=await register(bridge),a=await authorization(bridge,c),t=await (await exchange(bridge,c,a)).json();
 let sent=0;ctx.sockets=[{readyState:1,send(){sent++;}}];
 for(const method of ['_vsc_revoke_exports','_vsc_export_download']){
  const response=await bridge.fetch(req('/mcp','POST',{jsonrpc:'2.0',id:1,method},{Authorization:'Bearer '+t.access_token}));
  assert.equal(response.status,400);assert.equal((await response.json()).error.code,-32601);
 }
 assert.equal(sent,0);
});
await test('Signed export route transports binary bytes and byte-range headers',async()=>{
 const {bridge,ctx}=build();let received;
 const socket={readyState:1,send(raw){const e=JSON.parse(raw);received=e.message;
  const result={status:206,headers:{'Content-Type':'image/jpeg','Content-Range':'bytes 0-3/10','Accept-Ranges':'bytes'},body:Buffer.from([255,216,255,224]).toString('base64')};
  setTimeout(()=>bridge.webSocketMessage(socket,JSON.stringify({id:e.id,type:'part',index:0,total:1,text:JSON.stringify({jsonrpc:"2.0",id:e.message.id,result})})),1);
 }};ctx.sockets=[socket];
 const path='/exports/e_'+ 'a'.repeat(32)+'/0001_f_'+'b'.repeat(32)+'.jpg?expires=2000000000&signature='+'c'.repeat(64);
 const response=await bridge.fetch(req(path,'GET',undefined,{Range:'bytes=0-3'}));
 assert.equal(response.status,206);assert.equal(response.headers.get('Content-Range'),'bytes 0-3/10');
 assert.deepEqual([...new Uint8Array(await response.arrayBuffer())],[255,216,255,224]);
 assert.equal(received.method,'_vsc_export_download');assert.equal(received.params.range,'bytes=0-3');
 assert.equal(received.params.name,'0001_f_'+'b'.repeat(32)+'.jpg');
});
await test('Export refuses malformed, duplicated, or expanded capability queries',async()=>{
 const {bridge,ctx}=build();let sent=0;ctx.sockets=[{readyState:1,send(){sent++;}}];
 const path='/exports/e_'+ 'a'.repeat(32)+'/frames.zip';
 for(const suffix of ['', '?expires=2000000000&signature=no', '?expires=2000000000&expires=2000000001&signature='+'a'.repeat(64),'?expires=2000000000&signature='+'a'.repeat(64)+'&path=/etc/passwd']){
  assert.equal((await bridge.fetch(req(path+suffix))).status,400);
 }
 assert.equal(sent,0);
});
await test('Export does not return file bytes if the local device rejects the capability',async()=>{
 const {bridge,ctx}=build();
 const socket={readyState:1,send(raw){const e=JSON.parse(raw);setTimeout(()=>bridge.webSocketMessage(socket,JSON.stringify({id:e.id,type:'part',index:0,total:1,text:JSON.stringify({jsonrpc:'2.0',id:e.message.id,error:{message:'Expired or revoked'}})})),1);}};
 ctx.sockets=[socket];const path='/exports/e_'+ 'a'.repeat(32)+'/frames.zip?expires=2000000000&signature='+'b'.repeat(64);
 const response=await bridge.fetch(req(path));assert.equal(response.status,403);assert.equal(response.headers.get('Content-Type'),'application/json');
});

console.log(`\n${tests} Worker protocol/security tests passed.`);
