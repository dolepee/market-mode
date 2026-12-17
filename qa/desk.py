"""Private loopback-only cashier desk for the disposable two-instance fixture."""
from hmac import compare_digest
import http.cookiejar,http.server,json,pathlib,socket,sys,threading,urllib.error,urllib.parse,urllib.request
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parent.parent/'app'))
import market
ORIGINS={'A':'http://127.0.0.1:4380','B':'http://127.0.0.1:4381'}
ROUTES={'lookup':'/api/cashier/lookup','handoff':'/api/cashier/handoff','readiness':'/api/status','shift':'/api/cashier/shift'}
PAGE=b"""<!doctype html><html lang=en><meta charset=utf-8><title>Private Market Mode cashier</title>
<h1>Private Market Mode cashier</h1><p>Synthetic devnet only. Use the exact payer label and pickup code on the receipt.</p>
<label>Desk key <input id=key type=password autocomplete=off></label>
<label>Checkout <select id=lane><option value="">Choose</option><option>A</option><option>B</option></select></label>
<label>Pickup code <input id=code maxlength=6></label>
<button id=lookup>Look up order</button><button id=release disabled>Record pickup</button>
<p id=decision aria-live=polite></p><pre id=status aria-live=polite></pre>
<section><h2>Booth status and shift close</h2><p>Ready means check the next order quote. Use cash only for a new purchase; never ask a customer to pay again while the original payment is unresolved.</p>
<button id=readiness>Check both lanes</button><div id=readinessOut aria-live=polite></div>
<label>Shift start UTC <input id=start placeholder="2026-12-16T00:00:00Z"></label>
<label>Shift end UTC <input id=end placeholder="2026-12-17T00:00:00Z"></label>
<button id=shift>Review both lanes</button><div id=closeOut aria-live=polite></div></section>
<script>
const el=id=>document.getElementById(id);let chosen=null;
const clear=()=>{chosen=null;el('release').disabled=true;el('status').textContent='';el('decision').textContent=''};
for(const id of ['key','lane','code'])el(id).addEventListener('input',clear);
async function run(action){
 const lane=el('lane').value, code=el('code').value.trim(), key=el('key').value;
 if(action==='lookup')clear();
 let order=chosen; if(action==='handoff'&&(!order||order.lane!==lane||order.code!==code))return;
 el('release').disabled=true;
 try{
  const resp=await fetch('/desk/'+action,{method:'POST',headers:{'Content-Type':'application/json','X-Desk-Key':key},body:JSON.stringify(action==='lookup'?{lane,pickup_code:code}:{lane,pickup_code:code,order_id:order.id})});
  const data=await resp.json(); if(el('lane').value!==lane||el('code').value.trim()!==code||el('key').value!==key)return;
  const d=data.outcome;
  el('decision').textContent=!resp.ok?'WAIT: nothing authorized.':action==='handoff'?(d.result==='granted'?'COLLECTED: one pickup recorded.':d.result==='already_served'?'COLLECTED: do not hand over again.':'WAIT: no pickup authorized.'):d.served_at?'COLLECTED: do not hand over again.':d.state==='paid'?'SETTLED: verify the code and record pickup.':d.state==='confirmed_unpaid'?'REFUSED: no pickup. Cash is an option only for a new purchase.':d.state==='not_sent'?'NOT SENT: no pickup. Check the route for a new purchase.':'WAIT: original payment unresolved. Do not retry or hand over.';
  el('status').textContent=JSON.stringify(data,null,2);
  if(resp.ok&&action==='lookup'&&data.outcome.state==='paid'&&!data.outcome.served_at){
   chosen={lane,code,id:data.outcome.id};el('release').disabled=false;
  }
 }catch(e){el('status').textContent='Cashier unavailable. No pickup authorized.'}
}
el('lookup').onclick=()=>run('lookup');el('release').onclick=()=>run('handoff');
const denominations=n=>{try{const a=BigInt(n);return String(a/100000000n)+'.'+String(a%100000000n).padStart(8,'0').replace(/0+$/,'').padEnd(1,'0')+' dev CKB'}catch(e){return 'Unavailable'}};
const labels={paid_in_shift:'Verified paid sales',handoffs_in_shift:'Collected',confirmed_unpaid_in_shift:'Refused',paid_awaiting_handoff_now:'Paid awaiting pickup',unresolved_now:'Unresolved',not_sent_now:'Not sent',needs_review:'Needs review'};
function showLane(container,lane,result,action){
 const section=document.createElement('section'),title=document.createElement('h3');title.textContent='Checkout '+lane;section.append(title);container.append(section);
 const para=x=>{const p=document.createElement('p');p.textContent=x;section.append(p)};
 if(!result){para('WAIT: lane unavailable. No total or pickup decision inferred.');return}
 if(action==='readiness'){para(result.message);return}
 para('Window: '+result.start_utc+' to '+result.end_utc+' (end excluded). Snapshot: '+result.snapshot_at_utc+'.');
 para('Booth received '+denominations(result.totals.booth_received_shannons)+' | Buyers paid '+denominations(result.totals.buyer_paid_shannons)+' | Routing fees '+denominations(result.totals.routing_fee_shannons));
 if(result.incomplete_due_to_records)para('INCOMPLETE: suspect records excluded; review before closing.');
 for(const [key,label] of Object.entries(labels)){const rows=result.orders[key];para(label+': '+rows.length+(rows.length?' | '+rows.map(row=>(row.pickup_code||'No code')+' ('+row.item+')').join(', '):''))}
}
async function booth(action){
 const target=el(action==='shift'?'closeOut':'readinessOut');const key=el('key').value;
 target.replaceChildren();const op=Symbol();target._op=op;
 const windowUtc=action==='shift'?{start:el('start').value.trim(),end:el('end').value.trim()}:{};
 const results=await Promise.all(['A','B'].map(async lane=>{try{
 const res=await fetch('/desk/'+action,{method:'POST',headers:{'Content-Type':'application/json','X-Desk-Key':key},body:JSON.stringify({lane,...windowUtc})});return res.ok?(await res.json()).outcome:null
 }catch(e){return null}}));
 if(target._op!==op||el('key').value!==key)return;
 results.forEach((r,i)=>showLane(target,'AB'[i],r,action));
 if(action==='shift'&&results.some(r=>!r||r.incomplete_due_to_records)){const p=document.createElement('p');p.textContent='Hold shift close: one or more lane reports are incomplete.';target.prepend(p)}
}
el('readiness').onclick=()=>booth('readiness');el('shift').onclick=()=>booth('shift');
function invalidateReport(id){const target=el(id);target._op=Symbol();target.replaceChildren()}
for(const id of ['start','end'])el(id).addEventListener('input',()=>invalidateReport('closeOut'));
el('key').addEventListener('input',()=>{invalidateReport('closeOut');invalidateReport('readinessOut')});
</script></html>"""
def handler(secret):
 clients={k:urllib.request.build_opener(urllib.request.ProxyHandler({}),urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())) for k in ORIGINS}
 locks={k:threading.Lock() for k in ORIGINS}
 def ask(lane,path,data):
  base=ORIGINS[lane]
  req=urllib.request.Request(base+path,data=json.dumps(data).encode() if data is not None else None,headers={'Origin':base,'Content-Type':'application/json'})
  with clients[lane].open(req,timeout=10) as response: return json.load(response)
 class Handler(http.server.BaseHTTPRequestHandler):
  def log_message(self,*args):pass
  def reply(self,status,body,ctype='application/json'):
   data=body if isinstance(body,bytes) else json.dumps(body).encode()
   self.send_response(status);self.send_header('Content-Type',ctype);self.send_header('Cache-Control','no-store')
   self.send_header('X-Content-Type-Options','nosniff');self.send_header('X-Frame-Options','DENY')
   self.send_header('Content-Security-Policy',"default-src 'none'; script-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'")
   self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data)
  def do_GET(self):
   if self.path=='/':return self.reply(200,PAGE,'text/html; charset=utf-8')
   return self.reply(404,{'error':'Not found.'})
  def do_POST(self):
   if self.headers.get('Origin')!='http://127.0.0.1:4382' or not compare_digest(self.headers.get('X-Desk-Key','').encode(),secret.encode()):
    return self.reply(403,{'error':'Authorized local cashier only.'})
   action=self.path.removeprefix('/desk/')
   if not self.path.startswith('/desk/') or action not in ROUTES:return self.reply(404,{'error':'Not found.'})
   try:
    n=int(self.headers.get('Content-Length','0'))
    if not 0<n<=1024:raise ValueError()
    d=json.loads(self.rfile.read(n));fields={'lane'}|({'pickup_code','order_id'} if action=='handoff' else {'pickup_code'} if action=='lookup' else {'start','end'} if action=='shift' else set())
    if not isinstance(d,dict) or set(d)!=fields or not isinstance(d['lane'],str) or d['lane'] not in ORIGINS:raise ValueError()
    lane=d.pop('lane')
    if action in ('lookup','handoff') and (not isinstance(d['pickup_code'],str) or not market.PICKUP.fullmatch(d['pickup_code'])):raise ValueError()
    if action=='shift' and not all(isinstance(d[k],str) and len(d[k])==20 and d[k].endswith('Z') for k in ('start','end')):raise ValueError()
    if action=='handoff' and (not isinstance(d['order_id'],str) or not market.ORDER_ID.fullmatch(d['order_id'])):raise ValueError()
   except (ValueError,TypeError):return self.reply(400,{'error':'Choose the exact checkout and pickup code.'})
   try:
    with locks[lane]:
     assert ask(lane,'/api/cashier/unlock',{'setup_code':secret})['ready']
     if action=='readiness':
      health=ask(lane,ROUTES[action],None)
      roles=health['roles']
      if not all(roles[r]['reachable'] and roles[r]['channels_ready']>0 for r in ('buyer','router','vendor')):
       output={'state':'cash_for_new','message':'USE CASH FOR A NEW PURCHASE: unavailable Fiber route. Wait for any unresolved original payment.'}
      elif roles['router']['channels_ready']<2 or not roles['buyer'].get('available_shannons',0):
       output={'state':'wait','message':'WAIT: route or capacity must be checked before sending.'}
      else:
       output={'state':'ready_for_quote','message':'READY TO CHECK QUOTE: this is preflight, not confirmation of a payment.'}
     elif action=='shift':output=ask(lane,ROUTES[action]+'?'+urllib.parse.urlencode(d),None)
     else:output=ask(lane,ROUTES[action],d)
    return self.reply(200,{'lane':lane,'outcome':output})
   except urllib.error.HTTPError as err:
    if err.code==404:return self.reply(404,{'lane':lane,'error':'No matching order in this checkout.'})
    return self.reply(503,{'lane':lane,'error':'Checkout unavailable. No pickup authorized.'})
   except (OSError,urllib.error.URLError,ValueError,AssertionError,KeyError):
    return self.reply(503,{'lane':lane,'error':'Checkout unavailable. No pickup authorized.'})
 return Handler
if __name__=='__main__':
 if not market.no_wan_namespace():raise SystemExit('Private isolated loopback only')
 k=pathlib.Path(sys.argv[1])
 if not k.is_file() or k.is_symlink() or k.stat().st_mode&0o077:raise SystemExit('Private key file only')
 with http.server.ThreadingHTTPServer(('127.0.0.1',4382),handler(k.read_text().strip())) as server:server.serve_forever()
