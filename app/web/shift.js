'use strict';
const $=id=>document.getElementById(id);
const put=(id,text)=>{$(id).textContent=text};
const show=(id,yes)=>{$(id).hidden=!yes};
const endpoint='/api/cashier/shift';
let generation=0, active=null;

function amount(raw) {
  if(typeof raw!=='string'||!/^\d+$/.test(raw))throw new Error('The receipt amount is not usable.');
  const n=BigInt(raw);
  const digits=String(n%100000000n).padStart(8,'0').replace(/0+$/,'');
  return String(n/100000000n)+(digits?'.'+digits:'')+' dev CKB';
}
function displayUTC(value) {
  return value.replace('T',' ').replace(/Z$/,' UTC');
}
function inputUTC(value) {
  if(/^\d{4}-\d\d-\d\dT\d\d:\d\d$/.test(value))return value+':00Z';
  if(/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d$/.test(value))return value+'Z';
  throw new Error('Enter the shift start and end in UTC.');
}
function create(tag,text,cls) {
  const el=document.createElement(tag);
  if(text!==undefined)el.textContent=text;
  if(cls)el.className=cls;
  return el;
}
function details(title, rows, content, open=false) {
  const d=create('details',undefined,'shift-list');
  d.open=open;
  d.append(create('summary',title+' · '+rows.length));
  if(!rows.length){
    d.append(create('p','None in this view.','order-mini'));
    return d;
  }
  const list=create('ul');
  for(const row of rows){
    const item=create('li');
    item.append(create('strong',(row.pickup_code||'Unrecognized code')+' · '+row.item),create('span',content(row)));
    list.append(item);
  }
  d.append(list);
  return d;
}
function render(report) {
  const c=report.counts, r=report.orders, m=report.totals;
  put('report-window',displayUTC(report.start_utc)+' to '+displayUTC(report.end_utc)+' (end excluded)');
  put('booth-received',amount(m.booth_received_shannons));
  put('buyers-paid',amount(m.buyer_paid_shannons));
  put('routing-fees',amount(m.routing_fee_shannons));
  put('paid-count',String(c.paid_in_shift));
  put('handoff-count',String(c.handoffs_in_shift));
  put('refused-count',String(c.confirmed_unpaid_in_shift));
  put('carry-handoffs',c.handoffs_paid_before_shift===0?'No handoffs in this window were for payments verified before it.':
      c.handoffs_paid_before_shift+(c.handoffs_paid_before_shift===1?' handoff was for a payment verified before this window.':' handoffs were for payments verified before this window.')+
      ' Earlier verifications are not in this window’s booth proceeds.');
  show('shift-incomplete',report.incomplete_due_to_records);
  put('shift-incomplete',report.incomplete_due_to_records?'Some records need review. The totals exclude unsupported receipts or handoffs.':'');
  put('report-snapshot','As of '+displayUTC(report.snapshot_at_utc)+
    '. This shows the current status of orders opened before the selected end, including payments verified later. It is not the pending list from a past shift close. Choose Show shift to refresh.');
  $('shift-ledger').replaceChildren(
    details('Verified paid in this window',r.paid_in_shift,x=>'Verified by this app at '+displayUTC(x.payment_verified_at_utc)+' · booth received '+amount(x.booth_received_shannons)),
    details('Handoffs recorded in this window',r.handoffs_in_shift,x=>displayUTC(x.handed_off_at)+(x.paid_before_shift?' · payment verified before this window':'')+' · cashier confirmation'),
    details('Confirmed unpaid in this window',r.confirmed_unpaid_in_shift,x=>displayUTC(x.confirmed_at)+' · no charge verified'),
  );
  $('shift-followup').replaceChildren(
    details('Paid, handoff not recorded',r.paid_awaiting_handoff_now,x=>'Verified by this app at '+displayUTC(x.payment_verified_at_utc)+
      (x.paid_before_shift?' · before selected window':x.verified_at_or_after_window_end?' · outside selected totals':'')+
      ' · booth received '+amount(x.booth_received_shannons),true),
    details('Unresolved payment',r.unresolved_now,x=>displayUTC(x.opened_at)+(x.opened_before_shift?' · carried in from before this shift':'')+' · original payment still unverified',true),
    details('Not sent',r.not_sent_now,x=>displayUTC(x.opened_at)+(x.opened_before_shift?' · opened before this shift':'')+' · this app did not send a payment'),
    ...(report.incomplete_due_to_records?[details('Records needing review',r.needs_review,x=>x.reason,true)]:[])
  );
  show('shift-output',true);
}
function cancelReport(){
  generation++;
  active?.abort();
  active=null;
  show('shift-output',false);
  $('show-shift').disabled=false;
  put('shift-message','');
}
async function review(event){
  event.preventDefault();
  cancelReport();
  const request=++generation, controller=new AbortController();
  active=controller;
  $('show-shift').disabled=true;
  put('shift-message','Reading the booth records…');
  try{
    const start=inputUTC($('shift-start').value), end=inputUTC($('shift-end').value);
    if(start>=end)throw new Error('The shift start must be earlier than the end.');
    const params=new URLSearchParams({start,end});
    const response=await fetch(endpoint+'?'+params,{signal:controller.signal,cache:'no-store'});
    const data=await response.json();
    if(request!==generation)return;
    if(!response.ok)throw new Error(data.error||'The shift report could not be read.');
    render(data);
    put('shift-message','');
  }catch(error){
    if(request!==generation)return;
    show('shift-output',false);
    put('shift-message',error.message||'The shift report could not be read.');
  }finally{
    if(request===generation){active=null;$('show-shift').disabled=false}
  }
}
$('shift-form').addEventListener('submit',review);
for(const id of ['shift-start','shift-end'])$(id).addEventListener('input',cancelReport);
(async()=>{
  const now=new Date();
  const day=new Date(Date.UTC(now.getUTCFullYear(),now.getUTCMonth(),now.getUTCDate()));
  $('shift-start').value=day.toISOString().slice(0,19);
  day.setUTCDate(day.getUTCDate()+1);
  $('shift-end').value=day.toISOString().slice(0,19);
  try{
    const r=await fetch('/api/cashier/status',{cache:'no-store'});
    if(!r.ok){
      put('shift-auth','Review Shift is available only to the booth cashier.');
      if(r.status===401)show('shift-auth-link',true);
      return;
    }
    show('shift-auth',false);
    show('shift-form',true);
  }catch{
    put('shift-auth','The local cashier session could not be checked.');
  }
})();
