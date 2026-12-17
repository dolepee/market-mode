'use strict';
const $ = id => document.getElementById(id);
const escape = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const amount = n => (Number(n)/1e8).toFixed(8).replace(/0+$/,'').replace(/\.$/,'');
const ckb = n => escape(amount(n))+' <small>CKB</small>';
const get = key => {try{return localStorage.getItem(key)}catch{return null}};
const put = (key,value) => {try{localStorage.setItem(key,value)}catch{}};
const drop = key => {try{localStorage.removeItem(key)}catch{}};
const stateName = {not_sent:'Not sent',uncertain:'Checking payment',paid:'Paid',confirmed_unpaid:'Confirmed unpaid'};
const stateClass = {not_sent:'',uncertain:'wait',paid:'ok',confirmed_unpaid:'fail'};
const quoteLabels={
  available:'Quote available, not guaranteed',stale:'Quote expired',unavailable:'Quote unavailable',
  insufficient_capacity:'Not enough route capacity',no_route:'No matching route quote',
};
let expiry=null, quoteClock=null;
function loadOrder(row){
  current=row;
  clearTimeout(expiry);
  quoteClock=null;
  const q=row?.quote;
  if(row?.can_pay && q?.status==='available' &&
     Number.isFinite(q.valid_until_ms) && Number.isFinite(q.observed_at_ms)){
    const left=q.valid_until_ms-q.observed_at_ms;
    if(left>0){
      quoteClock={id:q.id, until:performance.now()+left};
      expiry=setTimeout(render,left+1);
    }
  }
}
function activeQuote(row){
  return row?.can_pay && row.quote?.status==='available' &&
    quoteClock?.id===row.quote.id && performance.now()<quoteClock.until;
}
function quoteMarkup(row){
  if(!row?.can_check_quote)return '';
  const q=row.quote;
  if(!q)return '<div class="notice route-quote"><strong>Check this booth’s route</strong><p>Check the price and fee ceiling for this specific order before paying.</p></div>';
  const state=q.status==='available'&&!activeQuote(row)?'stale':q.status;
  const time=Number.isFinite(q.checked_at_ms)?new Date(q.checked_at_ms).toISOString().slice(11,19)+' UTC':'Not available';
  const message=state==='stale'?'Check this order again before paying.':q.message;
  return '<div class="notice route-quote '+(state==='available'?'route-quote-open':'live-warn')+'" id="route-quote-result">'+
    '<strong>'+escape(quoteLabels[state]||'Quote unavailable')+'</strong>'+
    '<p>'+escape(q.booth)+'</p>'+
    '<dl><div><dt>Order amount</dt><dd>'+ckb(q.price_shannons)+'</dd></div>'+
    '<div><dt>Fee ceiling</dt><dd>'+ckb(q.fee_ceiling_shannons)+'</dd></div>'+
    (state==='available'?'<div><dt>Estimated fee</dt><dd>'+ckb(q.fee_estimate_shannons)+'</dd></div>':'')+
    '<div><dt>Checked at</dt><dd>'+escape(time)+'</dd></div></dl>'+
    '<p>'+escape(message)+'</p></div>';
}
const tokenKey='market-one-booth-prepare';
const ignoredKey='market-one-booth-dismissed';
let menu={}, selected='cold-brew', current=null, status=null, starting=true, work=false, reading=null, ambiguous=false, message='';
let activePickupTickets=[];

async function api(path,payload,signal) {
  const response=await fetch(path,payload===undefined?{cache:'no-store',signal}:{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
  const body=await response.json();
  if(!response.ok)throw new Error(body.error || 'The local checkout did not answer.');
  return body;
}

function renderNetwork() {
  const roles=status?.roles;
  const end=roles?.buyer.reachable&&roles?.vendor.reachable;
  const local=end&&roles?.router.reachable;
  $('network-banner').className='banner'+(!local?' state-blocked':status.chain_rpc.reachable?' state-online':'');
  $('network-title').textContent=starting?'Checking the local nodes':!local?'Local node check incomplete':status.chain_rpc.reachable?'Local nodes reachable':'Local nodes reachable · chain RPC unavailable';
  $('network-detail').textContent=local?'This checks connectivity, not whether a payment will settle.':end?'A relay is unavailable. Check your original order before trying again.':'The buyer or booth node did not answer.';
  $('mode-badge').querySelector('strong').textContent='Native devnet';
  $('route-stages').innerHTML=[
    ['Buyer',roles?.buyer],['Local relay',roles?.router],['Booth',roles?.vendor],['CKB chain',status?.chain_rpc]
  ].map(([label,row])=>'<div><dt>'+label+'</dt><dd>'+(row?.reachable?'Reachable':'Unreachable')+'</dd></div>').join('');
}

function renderMenu() {
  const el=$('menu-items');
  const locked=!!current||work||starting;
  const markup=Object.entries(menu).map(([key,item])=>'<button type="button" data-sku="'+escape(key)+'" aria-pressed="'+(selected===key)+'"'+(locked?' disabled':'')+'><span><span class="menu-name">'+escape(item.name)+'</span><span class="menu-notes">'+escape(item.notes)+'</span></span><span class="menu-price">'+ckb(item.amount)+'</span></button>').join('');
  if(el.dataset.markup!==markup){el.dataset.markup=markup;el.innerHTML=markup}
  el.querySelectorAll('button').forEach(b=>b.onclick=()=>{selected=b.dataset.sku;message='';render()});
}
const line=(label,value)=>'<div class="order-line"><span>'+label+'</span><span>'+value+'</span></div>';
const button=(id,text,alt=false,disabled=false)=>'<button type="button" class="cta'+(alt?' alt':'')+'" id="'+id+'"'+(disabled?' disabled':'')+'>'+text+'</button>';
function renderOrder() {
  const el=$('buyer-order');
  const row=current;
  const item=row?.item||menu[selected]?.name||'Night Shift Cold Brew';
  const price=row?.price_shannons??menu[selected]?.amount??10000000;
  const fee=row?.fee_shannons;
  const cap=row?.max_fee_shannons??status?.max_fee_shannons??100000;
  const receipt=row?.receipt;
  const isUncertain=ambiguous||row?.state==='uncertain';
  const verifiedPickup=!isUncertain && row?.state==='paid' && !!receipt && !row.pickup_clock_check && !row.served_at;
  const receiptMissing=row?.state==='paid'&&!receipt&&!row.served_at;
  const statusText=row?.served_at?'Served':row?.pickup_clock_check?'Paid · pickup paused':isUncertain?'Checking payment':receiptMissing?'Receipt not verified':stateName[row?.state];
  const phase=row?'<p class="phase-line"><span class="chip '+(row.served_at?'ok':(isUncertain||receiptMissing||row.pickup_clock_check)?'wait':stateClass[row.state])+'"><i></i>'+statusText+'</span></p>':'';
  let copy='', buttons='';
  if(starting) copy='<p class="muted">Loading your checkout…</p>';
  else if(!row){
    copy='<div class="notice"><strong>Prefunded local checkout</strong><p>Uses the disposable devnet balance already assigned to this market. No top-ups or real funds.</p></div>';
    if (Object.keys(menu).length){
      buttons=button('prepare','Review '+escape(item),false,work||!status?.roles?.buyer.reachable||!status?.roles?.vendor.reachable);
    } else {
      buttons=button('check','Check connection',true,reading);
    }
  }else if(isUncertain){
    copy='<div class="notice live-warn"><strong>Keep this order</strong><p>Do not make a second payment. The booth cannot serve until the original is verified.</p></div>';
    buttons=button('check','Check original payment',true,work||reading);
  }else if(row.served_at){
    copy='<div class="ticket-rule">The cashier recorded this handoff at Booth 04.</div>';
    buttons=button('new-order','Start another order',true,work);
  }else if(verifiedPickup){
    copy='<div class="ticket-rule">Show this code at Booth 04. Wait for the cashier to confirm the handoff on their screen.</div>';
    buttons=button('check','Check pickup status',true,reading)+button('new-order','Start another order',true,work);
  }else if(row.state==='paid'){
    copy=row.pickup_clock_check?'<div class="ticket-rule no">Payment was verified. Pickup is paused until the booth clock agrees with the receipt. Do not pay again.</div>':'<div class="ticket-rule no">Pickup is not ready. Check the original order for its verified receipt.</div>';
    buttons=button('check','Check original payment',true,work||reading);
  }else if(row.state==='confirmed_unpaid'){
    copy='<div class="ticket-rule no">No charge was found for this invoice. The booth should not hand over the order.</div>';
    buttons=button('new-order','Start another order',true,work);
  }else if(row.can_check_quote){
    const allowed=activeQuote(row);
    copy=quoteMarkup(row);
    buttons=(allowed?button('pay','Pay with dev CKB',false,work):'')+
      button('quote',row.quote?'Check route again':'Check route quote',allowed,work)+
      button('new-order','Choose another drink',true,work);
  }else{
    copy='<div class="ticket-rule no">This app did not send a payment for this order.</div>';
    buttons=button('new-order','Start another order',true,work);
  }
  const paid=Number(receipt?.buyer_total_shannons);
  const explicitFailure=row?.state==='confirmed_unpaid';
  const total=receipt?line('Total paid',ckb(paid)):explicitFailure?line('Total paid',ckb(0)):line('Maximum total',ckb(price+cap));
  const feeLine=fee===null||fee===undefined?line('Routing fee cap',ckb(cap)):line('Routing fee',ckb(fee));
  const pickupMode=row?.served_at?'served':verifiedPickup?'ready':'reference';
  const pickupLabel=pickupMode==='served'?'Pickup complete':pickupMode==='ready'?'Ready for pickup':'Order reference';
  const pickupGuidance=pickupMode==='served'?'Already handed over. Do not collect again.':
    pickupMode==='ready'?'Show this pickup code to the cashier.':'Cashier lookup only. Do not collect until payment is verified.';
  const lookup=row&&row.pickup_code?'<div class="pickup-buyer pickup-'+pickupMode+'"><span class="pickup-label">'+pickupLabel+'</span><strong id="pickup-code">'+escape(row.pickup_code)+'</strong><small>'+pickupGuidance+'</small><small>Booth 04 · '+escape(row.item)+'</small></div>':'';
  const detail=row?'<details class="trace"><summary>Order details</summary><dl><dt>Order ID</dt><dd>'+escape(row.id)+'</dd><dt>Original invoice</dt><dd>'+escape(row.payment_hash)+'</dd>'+(row.served_at?'<dt>Handoff recorded</dt><dd>'+escape(row.served_at)+'</dd>':'')+'</dl></details>':'';
  const markup='<div class="order-lines">'+line('1 × '+escape(item),ckb(price))+feeLine+'<div class="order-line total">'+total.replace('<div class="order-line">','').replace(/<\/div>$/,'')+'</div></div>'+phase+lookup+copy+
    (row?.reason?'<p class="muted order-reason">'+escape(row.reason)+'</p>':'')+
    (message?'<p class="alert" role="status">'+escape(message)+'</p>':'')+(buttons?'<div class="buttons">'+buttons+'</div>':'')+detail;
  if(el.dataset.markup!==markup){
    const open=el.querySelector('details[open]'), focused=el.contains(document.activeElement)?document.activeElement.id:null;
    el.innerHTML=markup;el.dataset.markup=markup;
    if(open)el.querySelector('details')?.setAttribute('open','');
    if(focused)$(focused)?.focus({preventScroll:true});
  }
  if($('prepare'))$('prepare').onclick=prepare;
  if($('pay'))$('pay').onclick=pay;
  if($('quote'))$('quote').onclick=quoteRoute;
  if($('check'))$('check').onclick=()=>refresh(true);
  if($('new-order'))$('new-order').onclick=()=>{
    if(work||ambiguous||current?.state==='uncertain')return;
    supersedeRead();
    if(current)put(ignoredKey,current.id);
    loadOrder(null);message='';drop(tokenKey);render();refresh();
  };
}
function renderEarlierPickups(){
  const section=$('active-pickup'), list=$('active-pickup-list');
  const tickets=activePickupTickets.filter(t=>t.id!==current?.id);
  const markup=tickets.map(t=>'<li><span>'+escape(t.item)+'</span><strong>'+
    (t.pickup_clock_check===true?'Paid · pickup paused. Do not pay again.':escape(t.pickup_code))+
    '</strong></li>').join('');
  if(list.dataset.markup!==markup){list.dataset.markup=markup;list.innerHTML=markup}
  section.hidden=!tickets.length;
}
function render(){renderNetwork();renderMenu();renderOrder();renderEarlierPickups()}

function supersedeRead(){
  const previous=reading;
  reading=null;
  previous?.abort();
}
async function refresh(manual=false) {
  if(reading||work)return;
  const request=new AbortController();
  reading=request;
  const saved=current?.id;
  const [network,row]=await Promise.allSettled([
    api('/api/status',undefined,request.signal),
    api(saved?'/api/orders/'+saved:'/api/orders/current',undefined,request.signal),
  ]);
  // A user action supersedes this read even if the abort lost to a queued response.
  if(reading!==request)return;
  if(network.status==='fulfilled'){
    status=network.value;menu=status.products;
  }
  else status=null;
  activePickupTickets=row.status==='fulfilled'&&Array.isArray(row.value.active_pickup_tickets)?row.value.active_pickup_tickets:[];
  if(row.status==='fulfilled'){
    const value=saved?row.value:row.value.order;
    if((saved&&current?.id===saved)||(!saved&&!current&&value?.id!==get(ignoredKey))){
      loadOrder(value);
      if(value)selected=value.sku;
      ambiguous=false;
    }
    if(manual)message='';
  }else if(manual){
    message='I could not check the original order. Do not pay again while its status is unknown.';
  }
  starting=false;reading=null;render();
}
async function prepare() {
  if(work||current)return;
  supersedeRead();
  work=true;message='';render();
  try{
    const old=get(tokenKey);
    let saved=null;
    try{saved=old?JSON.parse(old):null}catch{}
    if(saved?.sku!==selected)saved={sku:selected,id:crypto.randomUUID()};
    put(tokenKey,JSON.stringify(saved));
    loadOrder(await api('/api/orders',{sku:selected,request_id:saved.id}));
    drop(ignoredKey);
  }catch(error){
    message=error.message||'The bill could not be checked. Try checking this checkout again.';
  }
  finally{work=false;render()}
}
async function quoteRoute(){
  if(work||ambiguous||!current?.can_check_quote)return;
  const id=current.id;
  supersedeRead();
  work=true;message='Checking this order’s route…';render();
  try{loadOrder(await api('/api/orders/'+id+'/quote',{}));message=''}
  catch(error){message=error.message||'The quote could not be checked.'}
  finally{work=false;render()}
}
async function pay() {
  if(work||ambiguous||!activeQuote(current))return;
  const id=current.id;
  const quote_id=current.quote.id;
  supersedeRead();
  work=true;ambiguous=true;message='';render();
  try{loadOrder(await api('/api/orders/'+id+'/pay',{quote_id}));ambiguous=false}
  catch(error){message=error.message||'The response was interrupted. Check the original order.'}
  finally{work=false;render();if(ambiguous)refresh()}
}
$('network-toggle').onclick=()=>{
  const detail=$('network-detail-card');
  detail.hidden=!detail.hidden;
  $('network-toggle').setAttribute('aria-expanded',String(!detail.hidden));
};
render();
refresh();
setInterval(()=>{if(document.visibilityState!=='hidden')refresh()},2200);
document.addEventListener('visibilitychange',()=>{if(document.visibilityState==='visible')refresh()});
