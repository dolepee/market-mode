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
let quoteTick=null, quoteClock=null;
function loadOrder(row,requestMs=0){
  const prior=quoteClock;
  current=row;
  clearTimeout(quoteTick);
  quoteTick=null;
  quoteClock=null;
  const q=row?.quote;
  const same=prior?.order===row?.id&&prior?.id===q?.id;
  if(row?.can_pay&&q?.status==='available'&&Number.isFinite(q.valid_until_ms)&&Number.isFinite(q.observed_at_ms)){
    const left=Math.max(0,q.valid_until_ms-q.observed_at_ms-requestMs);
    // The server still authorizes a send. Subtract response travel time and never extend this same quote locally.
    const until=performance.now()+left, wallUntil=Date.now()+left;
    quoteClock={order:row.id,id:q.id,until:same?Math.min(prior.until,until):until,
      wallUntil:same?Math.min(prior.wallUntil,wallUntil):wallUntil};
    if(activeQuote(row))quoteTick=setTimeout(tickQuote,0);
  }else if(same&&q){
    // A stale observation must not later revive the same quote.
    quoteClock={...prior,until:performance.now(),wallUntil:Date.now()};
  }
}
function quoteRemaining(row){
  if(!row?.can_pay||row.quote?.status!=='available'||quoteClock?.order!==row.id||quoteClock?.id!==row.quote.id)return 0;
  return Math.max(0,Math.min(quoteClock.until-performance.now(),quoteClock.wallUntil-Date.now()));
}
function activeQuote(row){return quoteRemaining(row)>0}
function tickQuote(){
  const left=quoteRemaining(current);
  if(!left){quoteTick=null;render();return}
  paintQuoteTime(current);
  quoteTick=setTimeout(tickQuote,(left%1000||1000)+1);
}
function paintQuoteTime(row){
  const timer=$('quote-time-left');
  const left=quoteRemaining(row);
  if(timer&&left)timer.textContent=Math.ceil(left/1000)+'s remaining';
}
function quoteMarkup(row){
  if(!row?.can_check_quote)return '';
  const q=row.quote;
  if(!q)return '<div class="notice route-quote"><strong>Check this booth’s route</strong><p>Check the price and fee ceiling for this specific order before paying.</p></div>';
  const state=q.status==='available'&&!activeQuote(row)?'stale':q.status;
  const time=Number.isFinite(q.checked_at_ms)?new Date(q.checked_at_ms).toISOString().slice(11,19)+' UTC':'Not available';
  const message=state==='stale'?'Get a fresh quote for this same order. Checking does not send a payment.':q.message;
  return '<div class="notice route-quote '+(state==='available'?'route-quote-open':'live-warn')+'" id="route-quote-result">'+
    '<strong>'+escape(quoteLabels[state]||'Quote unavailable')+'</strong>'+
    (state==='available'?'<p id="quote-time-left" role="timer" aria-live="off"></p>':'')+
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
let activePickupTickets=[], pickupReadFailed=false, presentedOrder=null;
const pickupDialog=$('pickup-presentation');
const canPresentTickets=typeof pickupDialog.showModal==='function';
const readablePickup=code=>typeof code==='string'&&/^[23456789ABCDEFGHJKMNPQRSTUVWXYZ]{6}$/.test(code);
function currentPickup(row){
  return !ambiguous&&row?.state==='paid'&&!!row.receipt&&!row.pickup_clock_check&&!row.served_at&&readablePickup(row.pickup_code);
}
function presentableTicket(id){
  if(pickupReadFailed)return null;
  if(current?.id===id)return currentPickup(current)?current:null;
  return activePickupTickets.find(t=>t.id===id&&!t.pickup_clock_check&&readablePickup(t.pickup_code))??null;
}
function clearPresentation(){
  presentedOrder=null;
  $('presented-code').textContent='';
  $('presented-item').textContent='';
}
function closePresentation(notice=''){
  clearPresentation();
  if(pickupDialog.open)pickupDialog.close();
  if(notice)$('pickup-presentation-message').textContent=notice;
}
function syncPresentation(){
  if(!pickupDialog.open)return;
  const ticket=presentableTicket(presentedOrder);
  if(!ticket){closePresentation('Pickup is no longer verified here. Check the original order with the booth before collecting.');return}
  $('presented-code').textContent=ticket.pickup_code;
  $('presented-item').textContent=ticket.item;
}
function showPresentation(id){
  if(!canPresentTickets||!presentableTicket(id))return;
  $('pickup-presentation-message').textContent='';
  presentedOrder=id;
  pickupDialog.showModal();
  syncPresentation();
}
pickupDialog.addEventListener('close',()=>{if(!pickupDialog.open)clearPresentation()});
$('close-pickup-presentation').onclick=()=>closePresentation();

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
  const verifiedPickup=currentPickup(row);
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
    buttons=(canPresentTickets&&!pickupReadFailed?button('show-current-pickup','Show pickup ticket'): '')+
      button('check','Check pickup status',true,reading)+button('new-order','Start another order',true,work);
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
      button('quote',row.quote?(allowed?'Check route again':'Get fresh quote'):'Check route quote',allowed,work)+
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
    if(focused)($(focused)||(focused==='pay'?$('quote'):null))?.focus({preventScroll:true});
  }
  paintQuoteTime(row);
  if($('show-current-pickup'))$('show-current-pickup').onclick=()=>showPresentation(row.id);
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
  const markup=tickets.map((t,index)=>{
    const ready=!t.pickup_clock_check&&readablePickup(t.pickup_code);
    return '<li><span>'+escape(t.item)+'</span><strong>'+
      (ready?escape(t.pickup_code):'Paid · pickup paused. Do not pay again.')+'</strong>'+
      (ready&&canPresentTickets&&!pickupReadFailed?'<button class="cta alt" type="button" data-ticket-index="'+index+'" aria-label="Show pickup ticket for '+escape(t.item)+'">Show ticket</button>':'')+
      '</li>';
  }).join('');
  if(list.dataset.markup!==markup){list.dataset.markup=markup;list.innerHTML=markup}
  list.querySelectorAll('[data-ticket-index]').forEach(b=>b.onclick=()=>showPresentation(tickets[Number(b.dataset.ticketIndex)].id));
  section.hidden=!tickets.length;
}
function render(){renderNetwork();renderMenu();renderOrder();renderEarlierPickups();syncPresentation()}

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
  const started=performance.now();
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
  pickupReadFailed=row.status!=='fulfilled';
  activePickupTickets=row.status==='fulfilled'&&Array.isArray(row.value.active_pickup_tickets)?row.value.active_pickup_tickets:[];
  if(row.status==='fulfilled'){
    const value=saved?row.value:row.value.order;
    if((saved&&current?.id===saved)||(!saved&&!current&&value?.id!==get(ignoredKey))){
      loadOrder(value,performance.now()-started);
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
  const started=performance.now();
  try{const row=await api('/api/orders/'+id+'/quote',{});loadOrder(row,performance.now()-started);message=''}
  catch(error){message=error.message||'The quote could not be checked.'}
  finally{work=false;render()}
}
async function pay() {
  if(work||ambiguous||!activeQuote(current))return;
  const id=current.id;
  const quote_id=current.quote.id;
  supersedeRead();
  work=true;ambiguous=true;message='';render();
  try{loadOrder(await api('/api/orders/'+id+'/pay',{quote_id}));pickupReadFailed=false;ambiguous=false}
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
document.addEventListener('visibilitychange',()=>{
  if(document.visibilityState==='visible'){render();refresh()}
  else if(pickupDialog.open)closePresentation();
});
