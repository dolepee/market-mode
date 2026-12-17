'use strict';
const $=id=>document.getElementById(id);
const escape=value=>String(value??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const units=n=>(Number(n)/1e8).toFixed(8).replace(/0+$/,'').replace(/\.$/,'');
const remembered='market-cashier-last-pickup';
const normal=s=>s.toUpperCase().replace(/\s/g,'');
const valid=s=>/^[23456789ABCDEFGHJKMNPQRSTUVWXYZ]{6}$/.test(s);
let revision=0, selected=null, pending=false, grant=null;
async function api(path,data){
  const req=data===undefined?{cache:'no-store'}:{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)};
  const res=await fetch(path,req);const json=await res.json();
  if(!res.ok){const e=new Error(json.error||'Cashier request failed.');e.status=res.status;throw e}
  return json;
}
const status=text=>{$('cashier-message').textContent=text};
function remember(code){try{if(code)sessionStorage.setItem(remembered,code);else sessionStorage.removeItem(remembered)}catch{}}
let queueVersion=0;
function clearQueue(){
  $('queue-ready').replaceChildren();
  $('queue-checking').replaceChildren();
  $('queue-review').replaceChildren();
}
async function refreshQueue(){
  const v=++queueVersion;
  clearQueue();
  $('queue-message').textContent='Checking booth queue…';
  try{
    const data=await api('/api/cashier/queue');
    if(v!==queueVersion)return;
    for(const lane of ['ready','checking','review']){
      const target=$('queue-'+lane);
      for(const row of data[lane]){
        const item=document.createElement('li');
        const opened=new Date(row.opened_at??NaN);
        const when=Number.isNaN(opened.getTime())?'time unavailable':opened.toLocaleTimeString([], {hour:'2-digit',minute:'2-digit',timeZone:'UTC'})+' UTC';
        item.textContent=row.item+(row.reference?' · Order '+row.reference:'')+' · '+when;
        target.appendChild(item);
      }
      if(data[lane].length){
        const button=document.createElement('button');
        button.type='button';button.textContent='Look up customer code';
        button.addEventListener('click',()=>$('pickup-input').focus());
        const action=document.createElement('li');action.appendChild(button);target.appendChild(action);
      }else{
        const empty=document.createElement('li');empty.textContent='None';target.appendChild(empty);
      }
    }
    $('queue-message').textContent=data.scan_limited?'Queue scan limited; later orders may not be shown.':
      Object.values(data.clipped).some(Boolean)?'Showing the oldest 30 per group.':'';
  }catch(e){
    if(v!==queueVersion)return;
    clearQueue();
    if(e.status===401){authenticated(false);return;}
    $('queue-message').textContent='Queue unavailable. Use the original customer code.';
  }
}
function authenticated(on){
  $('auth-wait').hidden=true;
  $('cashier-unlock').hidden=on;
  $('pickup-form').hidden=!on;
  $('cashier-queue').hidden=!on;
  if(on){void refreshQueue()}
  else{++queueVersion;clearQueue();$('queue-message').textContent=''}

  if(!on){selected=null;grant=null;draw()}
}
/* Presentation only. The cashier's release decision is unchanged. */
function tillEvidence(row){
  const receipt=row?.receipt;
  // An unserved order requires the server's shared verified-receipt decision.
  // Previously recorded handoffs remain visible without implying a new grant.
  if(!row?.served_at&&row?.can_serve!==true)return null;
  if(row?.state!=='paid'||!receipt||!valid(String(row.pickup_code??''))||
     receipt.order_id!==row.id||receipt.pickup_code!==row.pickup_code||
     receipt.payment_hash!==row.payment_hash||receipt.asset!=='CKB local devnet'||
     row.payer!=='Success'||row.vendor!=='Paid'||receipt.payer_rpc!=='Success'||receipt.vendor_rpc!=='Paid')return null;
  const received=receipt.merchant_shannons, fee=receipt.routing_fee_shannons, total=receipt.buyer_total_shannons;
  if(![received,fee,total].every(v=>Number.isSafeInteger(v)&&v>=0)||
     received===0||received!==row.price_shannons||fee!==row.fee_shannons||total!==received+fee)return null;
  const proof=receipt.mirrored_commitments;
  const hash=v=>typeof v==='string'&&/^0x[0-9a-f]{64}$/i.test(v);
  const expected=[['buyer','router',-total],['router','buyer',total],['router','vendor',-received],['vendor','router',received]];
  if(!Array.isArray(proof)||proof.length!==expected.length||!expected.every(([role,peer,delta])=>
     proof.filter(p=>p?.role===role&&p.peer===peer&&p.delta_shannons===delta&&
       hash(p.commitment_before)&&hash(p.commitment_after)&&p.commitment_before!==p.commitment_after).length===1))return null;
  const n=BigInt(received), scale=100000000n;
  const fraction=String(n%scale).padStart(8,'0').replace(/0+$/,'');
  return {reference:row.pickup_code,received:String(n/scale)+(fraction?'.'+fraction:'')+' dev CKB',
    handoff:row.served_at?'Recorded':'Not recorded'};
}
function renderTillEvidence(row){
  const evidence=tillEvidence(row);
  $('till-evidence').hidden=!evidence;
  $('till-reference').textContent=evidence?.reference??'';
  $('till-received').textContent=evidence?.received??'';
  $('till-handoff-state').textContent=evidence?.handoff??'';
}
function draw(){
  renderTillEvidence(selected);
  const decision=$('counter-decision');
  const receiptMissing=selected?.state==='paid'&&!selected.receipt&&!selected.served_at;
  const clockHold=selected?.pickup_clock_check===true&&!selected.served_at;
  if(selected&&!selected.served_at&&(selected.state!=='paid'||receiptMissing||clockHold)){
    const states={confirmed_unpaid:'Confirmed unpaid. No charge was found.',uncertain:'Payment is not verified.',not_sent:'No payment was sent.'};
    $('counter-decision-detail').textContent=selected.pickup_code+' · '+(clockHold?'Payment verified. Pickup paused for a booth clock check.':selected.needs_review?'Needs review. The original pre-payment record is missing or invalid.':receiptMissing?'Receipt not verified.':states[selected.state]||'Payment is not verified.');
    decision.hidden=false;
  }else{
    decision.hidden=true;
    $('counter-decision-detail').textContent='';
  }
  const station=$('cashier-order');
  if(!selected){
    station.innerHTML='<p class="muted">'+(pending?'Looking up the exact pickup…':'No order selected.')+'</p>';
    return;
  }
  const row=selected;
  const released=row.served_at;
  const canServe=row.state==='paid'&&!!row.receipt&&row.can_serve===true&&!released&&!pending;
  const names={not_sent:'Not sent',uncertain:'Checking payment',paid:'Paid',confirmed_unpaid:'Confirmed unpaid'};
  const styles={not_sent:'',uncertain:'wait',paid:'ok',confirmed_unpaid:'fail'};
  let copy=row.state==='confirmed_unpaid'?'No charge was found. Do not hand over.':
    row.state==='uncertain'?'This payment is not verified. Do not hand over or ask the customer to pay again.':
    clockHold?'Payment verified. Do not hand over until the booth clock agrees with the receipt. Do not ask for payment again.':
    receiptMissing?'Receipt not verified. Do not hand over. Check the original order.':
    row.state==='paid'?'Match the pickup code and item. Confirm once when ready to hand it over.':'No payment has been sent by this app. Do not hand over.';
  if(row.checkout_paused&&!released) copy=(canServe?
    'New checkout is paused. This saved payment is verified. Confirm this pickup once.':
    'New checkout is paused. Do not hand over or ask the buyer to pay again.');
  if(released) copy=grant==='granted'?'Handoff confirmed for this code. Hand over this order once.':'Handoff already recorded. Do not hand over again. If delivery is unclear, ask the booth lead.';
  const received=row.receipt?units(row.receipt.merchant_shannons)+' CKB':row.state==='confirmed_unpaid'?'0 CKB':'Not confirmed';
  station.innerHTML='<div class="receipt-top"><div><div class="eyebrow">MATCHED PICKUP</div><h3 id="matched-code">'+escape(row.pickup_code)+'</h3></div><span class="chip '+(released?'ok':(receiptMissing||clockHold)?'wait':styles[row.state])+'"><i></i>'+escape(released?'Handoff recorded':clockHold?'Paid · pickup paused':row.needs_review?'Needs review':receiptMissing?'Receipt not verified':names[row.state])+'</span></div>'+
    '<div class="counter-item"><strong>'+escape(row.item)+'</strong><span>Booth 04</span></div>'+
    '<dl class="counter-balances"><div><dt>Order amount</dt><dd>'+escape(units(row.price_shannons))+' CKB</dd></div><div><dt>Booth received</dt><dd>'+escape(received)+'</dd></div></dl>'+
    '<div class="ticket-rule '+(row.state==='paid'&&!clockHold&&(!row.checkout_paused||canServe)?'':'no')+'">'+escape(copy)+'</div>'+
    (row.reason&&!released?'<p class="order-mini">'+escape(row.reason)+'</p>':'')+
    (canServe?'<button type="button" class="cta" id="confirm-handoff">Confirm handoff</button>':'')+
    ((row.state==='uncertain'||receiptMissing||clockHold)&&!pending?'<button type="button" class="cta alt" id="check-original">Check original payment</button>':'')+
    '<details class="trace"><summary>Order details</summary><dl><dt>Order ID</dt><dd>'+escape(row.id)+'</dd><dt>Original invoice</dt><dd>'+escape(row.payment_hash)+'</dd>'+
    (row.served_at?'<dt>Handoff recorded</dt><dd>'+escape(row.served_at)+'</dd>':'')+'</dl></details>';
  if($('confirm-handoff'))$('confirm-handoff').onclick=handoff;
  if($('check-original'))$('check-original').onclick=lookup;
}
async function lookup(event){
  event?.preventDefault();
  const code=normal($('pickup-input').value);
  const my=++revision;selected=null;pending=false;grant=null;remember(null);
  if(!valid(code)){status('Enter the six-character pickup code from the buyer’s screen.');draw();return}
  $('pickup-input').value=code;
  pending=true;status('');draw();
  try{
    const row=await api('/api/cashier/lookup',{pickup_code:code});
    if(my!==revision)return;
    if(row.pickup_code!==code)throw new Error('The lookup did not match this pickup code.');
    selected=row;remember(code);void refreshQueue();
  }catch(error){
    if(my!==revision)return;
    if(error.status===401)authenticated(false);
    status(error.message||'The lookup did not complete.');
  }
  finally{if(my===revision){pending=false;draw()}}
}
async function handoff(){
  if(pending||selected?.state!=='paid'||!selected.receipt||selected.served_at||selected.can_serve!==true||selected.pickup_code!==normal($('pickup-input').value))return;
  const {id,pickup_code}=selected;
  const my=++revision;
  pending=true;grant=null;status('Confirming this handoff…');draw();
  try{
    const response=await api('/api/cashier/handoff',{order_id:id,pickup_code});
    if(my!==revision)return;
    if(response.order.id!==id||response.order.pickup_code!==pickup_code)throw new Error('The response did not match this order.');
    selected=response.order;grant=response.result;void refreshQueue();
    status(grant==='granted'?'One handoff granted for '+pickup_code+'.':grant==='already_served'?'Handoff was already recorded.':'No handoff was granted.');
  }catch(error){
    if(my!==revision)return;
    selected=null;grant=null;
    if(error.status===401)authenticated(false);
    status('Couldn’t confirm this handoff. Do not hand over. Look up the original code to recover its recorded status.');
  }
  finally{if(my===revision){pending=false;draw()}}
}
$('pickup-input').addEventListener('input',()=>{
  revision++;selected=null;grant=null;pending=false;remember(null);status('');draw();
});
$('pickup-form').addEventListener('submit',lookup);
$('queue-refresh').addEventListener('click',refreshQueue);
$('cashier-unlock').addEventListener('submit',async e=>{
  e.preventDefault();const input=$('setup-code');const code=input.value.trim();input.value='';
  try{await api('/api/cashier/unlock',{setup_code:code});authenticated(true);status('');$('pickup-input').focus()}
  catch(error){status(error.message||'Could not unlock cashier.')}
});
(async()=>{
  try{
    await api('/api/cashier/status');authenticated(true);
    let code=null;
    try{code=sessionStorage.getItem(remembered)}catch{}
    if(code&&valid(code)){$('pickup-input').value=code;await lookup()}
  }catch(error){authenticated(false);if(error.status!==401)status('Could not check the cashier session.')}
})();
