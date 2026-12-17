const {test}=require('node:test'), assert=require('node:assert/strict');
const vm=require('node:vm'),fs=require('node:fs'),path=require('node:path');
const source=fs.readFileSync(process.env.MM_DESK_SOURCE || path.join(__dirname,'desk.py'),'utf8').match(/<script>([\s\S]+?)<\/script>/)[1];
const original={start:'2026-12-16T12:00:00Z',end:'2026-12-16T13:00:00Z'};
const later={start:'2026-12-16T13:00:00Z',end:'2026-12-16T14:00:00Z'};
const fields=['paid_in_shift','handoffs_in_shift','confirmed_unpaid_in_shift','paid_awaiting_handoff_now','unresolved_now','not_sent_now','needs_review'];
class Element{
 constructor(){this.children=[];this.value='';this.textContent='';this.events={}}
 addEventListener(type,fn){(this.events[type]||=[]).push(fn)}
 input(value){this.value=value;for(const fn of this.events.input||[])fn()}
 append(el){this.children.push(el)}
 prepend(el){this.children.unshift(el)}
 replaceChildren(){this.children=[]}
 text(){return [this.textContent,...this.children.map(x=>x.text())].join(' ')}
}
function fixture(){
 const elements=new Map(), queue=[];
 const el=id=>{if(!elements.has(id))elements.set(id,new Element());return elements.get(id)};
 const document={getElementById:el,createElement:()=>new Element()};
 const fetch=(url,opts)=>new Promise(resolve=>queue.push({url,body:JSON.parse(opts.body),resolve}));
 vm.runInNewContext(source,{document,fetch});
 el('key').value='fixture-key';el('start').value=original.start;el('end').value=original.end;
 return {el,queue,complete(batch){for(const q of batch){const {start,end}=q.body;
 const outcome=q.url.endsWith('readiness')?{message:'READY TO CHECK QUOTE'}:{start_utc:start,end_utc:end,snapshot_at_utc:end,totals:{booth_received_shannons:0,buyer_paid_shannons:0,routing_fee_shannons:0},orders:Object.fromEntries(fields.map(x=>[x,[]]))};
 q.resolve({ok:true,json:async()=>({outcome})});
 }}}
}
test('edits to either input clear a prior report instantly without clearing readiness',async()=>{
 for(const [id,value] of Object.entries(later)){
  const f=fixture(), shift=f.el('shift').onclick(), ready=f.el('readiness').onclick();
  f.complete(f.queue.splice(0));await Promise.all([shift,ready]);
  assert.match(f.el('closeOut').text(),/12:00/);
  f.el(id).input(value);
  assert.deepEqual(f.el('closeOut').children,[]);
  assert.match(f.el('readinessOut').text(),/READY TO CHECK QUOTE/);
 }
});
test('a delayed response cannot repopulate a report after time edits or reverting the text',async()=>{
 const f=fixture(), p=f.el('shift').onclick();
 f.el('start').input(later.start);f.el('start').input(original.start);
 f.complete(f.queue.splice(0));await p;
 assert.deepEqual(f.el('closeOut').children,[]);
});
test('only the latest requested window wins regardless of response order',async()=>{
 const f=fixture(), stale=f.el('shift').onclick(), old=f.queue.splice(0);
 f.el('start').input(later.start);f.el('end').input(later.end);
 const fresh=f.el('shift').onclick();f.complete(f.queue.splice(0));await fresh;
 assert.match(f.el('closeOut').text(),/13:00:00Z to 2026-12-16T14:00:00Z/);
 f.complete(old);await stale;
 assert.doesNotMatch(f.el('closeOut').text(),/12:00:00Z/);
});
test('changing and restoring the cashier key discards both pending views',async()=>{
 const f=fixture(), shift=f.el('shift').onclick(), ready=f.el('readiness').onclick();
 f.el('key').input('changed');f.el('key').input('fixture-key');
 f.complete(f.queue.splice(0));await Promise.all([shift,ready]);
 assert.deepEqual(f.el('closeOut').children,[]);
 assert.deepEqual(f.el('readinessOut').children,[]);
});
