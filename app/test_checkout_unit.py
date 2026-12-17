#!/usr/bin/env python3
"""Deterministic private state/control tests, not native payment evidence."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
import json, sqlite3, threading, unittest
from unittest.mock import patch
import market as m

PUB={name:'02'+str(i)*64 for i,name in enumerate(('buyer','router','vendor'),1)}
BUYER_A='buyer-a-fixture'
BUYER_B='buyer-b-fixture'
REQUEST='00000000-0000-4000-8000-abcdef123456'
PRICE=10000000
FEE=10000
PAIRS=(('buyer','router',-(PRICE+FEE)),('router','buyer',PRICE+FEE),('router','vendor',-PRICE),('vendor','router',PRICE))

def views(paid=False,active=0,hold=0):
    out={}
    for role,peer,delta in PAIRS:
        hop=1 if 'buyer' in (role,peer) else 2
        b=1000000000
        n=b+delta if paid else b
        out.setdefault(role,{})[peer]={
           'id':'0x'+str(hop)*64, 'funding_outpoint':'funded-fixture-'+str(hop),
           'local':n, 'remote':2*b-n, 'pending':active, 'hold_out':hold, 'hold_in':0,
           'commitment':'0x'+('c' if paid else 'd')*64,
        }
    return out

class FiberFixture:
    def __init__(self):
        self.by_invoice={}
        self.by_hash={}
        self.sent=0
        self.quoted=0
        self.quote_error=None
        self.node_mode='good'
        self.arrive=True
        self.channel_reads=views()

    def rpc(self,side,method,params=None,**kwargs):
        dto=(params or [{}])[0]
        if method=='new_invoice':
            k=len(self.by_hash)+1
            h='0x'+f'{k:064x}'
            invoice='fibd-fixture-'+str(k)
            state={'vendor':'Open','hash':h,'payer':None,'fee':hex(0),'amount':dto['amount']}
            self.by_hash[h]=self.by_invoice[invoice]=state
            return {'invoice_address':invoice,'invoice':{'amount':dto['amount'],'data':{'payment_hash':h}}}
        if method=='get_invoice':
            inv=self.by_hash[dto['payment_hash']]
            return {'status':inv['vendor'],'invoice':{'amount':inv['amount'],'data':{'payment_hash':inv['hash']}}}
        if method=='cancel_invoice':
            self.by_hash[dto['payment_hash']]['vendor']='Cancelled'
            return {}
        if method=='send_payment' and dto.get('dry_run') is True:
            self.quoted+=1
            if self.quote_error:
                raise m.RpcError(self.quote_error)
            row=self.by_invoice[dto['invoice']]
            return {'status':'Created','payment_hash':row['hash'],'fee':hex(FEE)}
        if method=='send_payment':
            self.sent+=1
            row=self.by_invoice[dto['invoice']]
            if self.node_mode=='interrupted':
                raise m.RpcError('No response for simulated dispatch')
            if self.node_mode=='refuse':
                row.update(payer='Failed',fee=hex(0))
            if self.node_mode=='good':
                row.update(payer='Success',vendor='Paid',fee=hex(FEE))
                if self.arrive:self.channel_reads=views(paid=True)
            return {'status':row['payer'],'payment_hash':row['hash']}
        if method=='get_payment':
            row=self.by_hash[dto['payment_hash']]
            if row['payer'] is None:
                raise m.RpcError('No original record')
            return {'status':row['payer'],'payment_hash':row['hash'],'fee':row['fee']}
        raise AssertionError((side,method))

    def install(self,ctx):
        ctx.enter_context(patch.object(m,'role_info',side_effect=lambda r:{'pubkey':PUB[r]}))
        ctx.enter_context(patch.object(m,'rpc',side_effect=self.rpc))
        ctx.enter_context(patch.object(m,'snapshots',side_effect=lambda _:self.channel_reads))

class Checkout(unittest.TestCase):
    def setUp(self):
        self.tmp=TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.dbpath=Path(self.tmp.name)/'private-unit.db'
        self.store=m.Store(self.dbpath);self.addCleanup(self.store.db.close)
        self.rail=FiberFixture()
        self.stack=ExitStack();self.addCleanup(self.stack.close)
        self.rail.install(self.stack)

    def order(self,owner=BUYER_A):
        return self.store.make(owner,'cold-brew',REQUEST)

    def quote_key(self,order,owner=BUYER_A):
        q=self.store.quote(owner,order['id'])
        self.assertEqual(q['quote']['status'],'available')
        self.assertEqual(q['quote']['order_id'],order['id'])
        return q['quote']['id']

    def test_two_shoppers_keep_distinct_codes_even_for_same_item(self):
        a=self.order()
        self.assertEqual(self.order()["id"],a["id"])
        self.assertEqual(self.order()["pickup_code"],a["pickup_code"])
        b=self.order(BUYER_B)
        self.assertEqual(a['item'],b['item'])
        for k in ('id','pickup_code','payment_hash'):
            self.assertNotEqual(a[k],b[k])
        self.assertEqual(self.store.current(BUYER_A)['id'],a['id'])
        self.assertEqual(self.store.current(BUYER_B)['id'],b['id'])
        self.assertEqual(self.store.cashier_lookup(a['pickup_code'])['id'],a['id'])
        self.assertEqual(self.store.cashier_lookup(b['pickup_code'])['id'],b['id'])
        with self.assertRaises(m.CheckoutError): self.store.read(BUYER_A,b['id'])
        self.assertEqual(self.store.handoff(a['id'],a['pickup_code'])['result'],'not_released')

    def test_case_sale_refusal_and_reopen(self):
        a=self.order()
        paid=self.store.pay(BUYER_A,a['id'],self.quote_key(a))
        self.assertEqual((paid['state'],paid['receipt']['buyer_total_shannons']),('paid',PRICE+FEE))
        self.assertEqual(self.rail.sent,1)
        b=self.order(BUYER_B)
        self.rail.node_mode='refuse'
        refusal=self.store.pay(BUYER_B,b['id'],self.quote_key(b,BUYER_B))
        self.assertEqual((refusal['state'],refusal['fee_shannons'],refusal['receipt']),('confirmed_unpaid',0,None))
        self.assertEqual(self.store.handoff(b['id'],b['pickup_code'])['result'],'not_released')
        p=self.store.cashier_lookup(a['pickup_code'])
        self.assertFalse(p['can_pay'])
        self.assertTrue(p['can_serve'])
        grant=self.store.handoff(a['id'],a['pickup_code'])
        self.assertEqual(grant['result'],'granted')
        self.assertEqual(grant['order']['state'],'paid')
        self.assertIsNotNone(grant['order']['served_at'])
        restarted=m.Store(self.dbpath);self.addCleanup(restarted.db.close)
        self.assertEqual(restarted.handoff(a['id'],a['pickup_code'])['result'],'already_served')
        self.assertEqual(restarted.read(BUYER_A,a['id'])['served_at'],grant['order']['served_at'])
        self.assertIsNone(restarted.cashier_lookup(b['pickup_code'])['served_at'])
        self.assertEqual(restarted.pay(BUYER_A,a['id'])['receipt'],paid['receipt'])
        self.assertEqual(restarted.pay(BUYER_B,b['id'])['state'],'confirmed_unpaid')
        self.assertEqual(self.rail.sent,2)

    def test_two_cashiers_get_only_one_grant_from_two_db_connections(self):
        a=self.order()
        self.store.pay(BUYER_A,a['id'],self.quote_key(a))
        other=m.Store(self.dbpath);self.addCleanup(other.db.close)
        both=threading.Barrier(2)
        def serve(store):
            both.wait(timeout=3)
            return store.handoff(a['id'],a['pickup_code'])
        with ThreadPoolExecutor(2) as pool:
            f=pool.submit(serve,self.store);g=pool.submit(serve,other)
            x,y=f.result(timeout=5),g.result(timeout=5)
        self.assertEqual(sorted([x['result'],y['result']]),['already_served','granted'])
        self.assertEqual(x['order']['served_at'],y['order']['served_at'])

    def test_corrupt_receipts_fail_closed_in_preview_buyer_and_atomic_handoff(self):
        a=self.order()
        good=self.store.pay(BUYER_A,a['id'],self.quote_key(a))['receipt']
        removed_proof=json.loads(json.dumps(good))
        removed_proof['mirrored_commitments'].pop()
        mismatched_hop=json.loads(json.dumps(good))
        mismatched_hop['mirrored_commitments'][1]['funding_outpoint']='nonmatching-fixture'
        invalid=[
            None, '{', '[]',
            json.dumps(dict(good,merchant_shannons=PRICE+1)),
            json.dumps(dict(good,order_id='incorrect-id')),
            json.dumps(dict(good,vendor_node='incorrect-node')),
            json.dumps(removed_proof),json.dumps(mismatched_hop),
        ]
        for stored in invalid:
            with self.subTest(stored=stored),self.store.db:
                self.store.db.execute("UPDATE booth_orders SET receipt=? WHERE id=?",(stored,a['id']))
            with self.subTest(stored=stored):
                lookup=self.store.cashier_lookup(a['pickup_code'])
                self.assertEqual((lookup['can_serve'],lookup['receipt'],self.store.read(BUYER_A,a['id'])['receipt']), (False,None,None))
                result=self.store.handoff(a['id'],a['pickup_code'])
                self.assertEqual((result['result'],result['order']['served_at']),('not_released',None))
                self.assertFalse(self.store.active_pickup_tickets(BUYER_A))
        self.assertEqual(self.rail.sent,1)

    def test_consistent_but_wrong_receipt_identity_or_missing_snapshot_never_grants(self):
        a=self.order()
        oid=a['id']
        good=self.store.pay(BUYER_A,oid,self.quote_key(a))['receipt']
        original_prior=self.store.get(oid)['prior']
        wrong_identity=json.loads(json.dumps(good))
        for edge in wrong_identity['mirrored_commitments']:
            edge['funding_outpoint']='other-hop-a' if 'buyer' in (edge['role'],edge['peer']) else 'other-hop-b'
        wrong_commit=json.loads(json.dumps(good))
        for edge in wrong_commit['mirrored_commitments']:
            edge['commitment_before']='0x'+'9'*64
        merged=json.loads(json.dumps(good))
        collapsed_prior=json.loads(original_prior)
        for edge in merged['mirrored_commitments']:
            edge['funding_outpoint']='one-collapsed-hop'
            collapsed_prior[edge['role']][edge['peer']]['funding_outpoint']='one-collapsed-hop'
        for receipt,prior in ((wrong_identity,original_prior),(wrong_commit,original_prior),
                              (merged,json.dumps(collapsed_prior)),(good,None)):
            with self.store.db:
                self.store.db.execute("UPDATE booth_orders SET receipt=?,prior=? WHERE id=?",(json.dumps(receipt),prior,oid))
            self.assertIsNone(self.store.cashier_lookup(a['pickup_code'])['receipt'])
            self.assertEqual(self.store.handoff(oid,a['pickup_code'])['result'],'not_released')
            self.assertFalse(self.store.active_pickup_tickets(BUYER_A))
        with self.store.db:
            self.store.db.execute("UPDATE booth_orders SET receipt=?,prior=? WHERE id=?",(json.dumps(good),original_prior,oid))
        self.assertEqual(self.store.handoff(oid,a['pickup_code'])['result'],'granted')
        self.assertEqual(self.store.handoff(oid,a['pickup_code'])['result'],'already_served')
        self.assertEqual(self.rail.sent,1)

    def test_historical_handoff_survives_independent_receipt_inconsistency_after_reopen(self):
        a=self.order()
        self.store.pay(BUYER_A,a['id'],self.quote_key(a))
        original=self.store.handoff(a['id'],a['pickup_code'])
        self.assertEqual(original['result'],'granted')
        with self.store.db:
            self.store.db.execute("UPDATE booth_orders SET receipt='{' WHERE id=?",(a['id'],))
        other=m.Store(self.dbpath);self.addCleanup(other.db.close)
        repeated=other.handoff(a['id'],a['pickup_code'])
        self.assertEqual(repeated['result'],'already_served')
        self.assertEqual(repeated['order']['served_at'],original['order']['served_at'])
        self.assertIsNone(repeated['order']['receipt'])
        self.assertFalse(repeated['order']['can_serve'])
        self.assertEqual(self.rail.sent,1)

    def test_paid_and_served_records_do_not_rebind_or_downgrade(self):
        a=self.order()
        self.store.pay(BUYER_A,a['id'],self.quote_key(a))
        self.store.handoff(a['id'],a['pickup_code'])
        with self.assertRaises(sqlite3.IntegrityError), self.store.db:
            self.store.db.execute("UPDATE booth_orders SET pickup=? WHERE id=?",('ZZZZZZ',a['id']))
        self.store.update(a['id'],state='verifying',reason='stale read')
        self.assertEqual(self.store.cashier_lookup(a['pickup_code'])['state'],'paid')
        with self.assertRaises(m.CheckoutError):self.store.handoff(a['id'],'ZZZZZZ')

    def test_interrupted_send_after_reservation_survives_restart_without_retry(self):
        a=self.order()
        self.rail.node_mode='interrupted'
        lost=self.store.pay(BUYER_A,a['id'],self.quote_key(a))
        self.assertEqual((lost['state'],lost['receipt'],self.rail.sent),('uncertain',None,1))
        restarted=m.Store(self.dbpath);self.addCleanup(restarted.db.close)
        self.assertEqual(restarted.current(BUYER_A)['id'],a['id'])
        self.assertEqual(restarted.pay(BUYER_A,a['id'])['state'],'uncertain')
        self.assertEqual(restarted.handoff(a['id'],a['pickup_code'])['result'],'not_released')
        self.assertEqual(self.rail.sent,1)
        b=restarted.make(BUYER_B,'cold-brew',REQUEST)
        with self.assertRaisesRegex(m.CheckoutError,'unsettled payment'):
            restarted.pay(BUYER_B,b['id'])
        self.assertEqual(restarted.read(BUYER_B,b['id'])['state'],'not_sent')
        # The original native record later becomes available; still no second dispatch.
        native=self.rail.by_hash[a['payment_hash']]
        native.update(payer='Success',vendor='Paid',fee=hex(FEE))
        self.rail.channel_reads=views(paid=True)
        self.assertEqual(restarted.read(BUYER_A,a['id'])['state'],'paid')
        self.assertEqual(self.rail.sent,1)

    def test_quote_reconciles_late_payment_and_reopens_shared_route_without_resend(self):
        a=self.order()
        b=self.order(BUYER_B)
        self.rail.node_mode='interrupted'
        self.assertEqual(self.store.pay(BUYER_A,a['id'],self.quote_key(a))['state'],'uncertain')
        restarted=m.Store(self.dbpath);self.addCleanup(restarted.db.close)
        self.assertEqual(restarted.quote(BUYER_B,b['id'])['quote']['status'],'unavailable')
        native=self.rail.by_hash[a['payment_hash']]
        native.update(payer='Success',vendor='Paid',fee=hex(FEE))
        self.rail.channel_reads=views(paid=True)
        self.assertEqual(restarted.quote(BUYER_B,b['id'])['quote']['status'],'available')
        receipt=restarted.pay(BUYER_A,a['id'])['receipt']
        self.assertEqual(receipt['payment_hash'],a['payment_hash'])
        self.assertEqual(self.rail.sent,1)

    def test_expiry_without_authoritative_payment_and_received_with_failed_do_not_cancel(self):
        a=self.order()
        self.rail.node_mode='interrupted'
        self.store.pay(BUYER_A,a['id'],self.quote_key(a))
        native=self.rail.by_hash[a['payment_hash']]
        native.update(payer=None,vendor='Expired')
        self.assertEqual(self.store.pay(BUYER_A,a['id'])['state'],'uncertain')
        native.update(payer='Failed',vendor='Received')
        self.assertEqual(self.store.pay(BUYER_A,a['id'])['state'],'uncertain')
        self.assertEqual(native['vendor'],'Received')
        self.assertEqual(self.store.handoff(a['id'],a['pickup_code'])['result'],'not_released')
        native.update(payer='Success',vendor='Paid',fee=hex(FEE))
        self.rail.channel_reads=views(paid=True)
        self.assertEqual(self.store.pay(BUYER_A,a['id'])['state'],'paid')
        self.assertEqual(self.rail.sent,1)

    def test_stale_expiry_cannot_overwrite_reserved_dispatch_from_another_worker(self):
        a=self.order()
        oid=a['id']
        stale_row=self.store.get(oid)
        saved=self.store._route_quote(stale_row)[0]
        saved.update(status='unavailable',native_invoice_state='Expired')
        self.rail.node_mode='interrupted'
        other=m.Store(self.dbpath);self.addCleanup(other.db.close)
        other.pay(BUYER_A,oid,self.quote_key(a))
        self.store._record_quote_result(stale_row,saved)
        self.assertIsNotNone(self.store.get(oid)['dispatched_at'])
        self.assertEqual(self.store.pay(BUYER_A,oid)['state'],'uncertain')
        self.assertEqual(self.rail.sent,1)

    def test_already_paid_other_order_remains_servable_during_pending_payment(self):
        a=self.order()
        b=self.order(BUYER_B)
        self.assertEqual(self.store.pay(BUYER_B,b['id'],self.quote_key(b,BUYER_B))['state'],'paid')
        self.rail.node_mode='interrupted'
        self.assertEqual(self.store.pay(BUYER_A,a['id'],self.quote_key(a))['state'],'uncertain')
        first=self.store.handoff(b['id'],b['pickup_code'])
        self.assertEqual(first['result'],'granted')
        restarted=m.Store(self.dbpath);self.addCleanup(restarted.db.close)
        lookup=restarted.cashier_lookup(b['pickup_code'])
        repeat=restarted.handoff(b['id'],b['pickup_code'])
        self.assertEqual(repeat['result'],'already_served')
        self.assertEqual(lookup['served_at'],first['order']['served_at'])
        self.assertEqual(repeat['order']['served_at'],lookup['served_at'])
        self.assertFalse(lookup['can_serve'])
        self.assertEqual(self.rail.sent,2)

    def test_disagreement_has_no_receipt_or_safe_retry(self):
        a=self.order()
        self.rail.arrive=False
        s=self.store.pay(BUYER_A,a['id'],self.quote_key(a))
        self.assertEqual((s['state'],s['payer'],s['vendor'],s['receipt']),('uncertain','Success','Paid',None))
        self.assertEqual(self.store.handoff(a['id'],a['pickup_code'])['result'],'not_released')
        self.store.pay(BUYER_A,a['id'])
        self.assertEqual(self.rail.sent,1)
        self.rail.channel_reads=views(paid=True)
        paid=self.store.read(BUYER_A,a['id'])
        self.assertEqual((paid['state'],paid['receipt']['merchant_shannons'],paid['receipt']['routing_fee_shannons']),('paid',PRICE,FEE))

    def test_cancelled_or_unexpected_invoice_is_not_mapped_to_unpaid(self):
        a=self.order()
        first=self.quote_key(a)
        self.rail.by_hash[a['payment_hash']]['vendor']='Expired'
        row=self.store.pay(BUYER_A,a['id'],first)
        self.assertEqual((row['state'],row['can_pay'],self.rail.sent),('not_sent',False,0))
        b=self.order(BUYER_B)
        second=self.quote_key(b,BUYER_B)
        self.rail.by_hash[b['payment_hash']]['vendor']='Paid'
        row=self.store.pay(BUYER_B,b['id'],second)
        self.assertEqual((row['state'],row['receipt'],self.rail.sent),('uncertain',None,0))

    def test_unpaid_requires_endpoint_evidence_and_zero_fee(self):
        self.assertTrue(m.prove_unpaid(views(),views(),0))
        self.assertFalse(m.prove_unpaid(views(),views(),FEE))
        self.assertFalse(m.prove_unpaid(views(),views(paid=True),0))
        self.assertFalse(m.prove_unpaid(views(),views(hold=1),0))
        unknown=views();del unknown['vendor']
        self.assertFalse(m.prove_unpaid(views(),unknown,0))

    def test_only_exact_acknowledged_history_ignored_and_live_or_held_stops_send(self):
        exact=[{'status':{'Outbound':'RemoveAckConfirmed'}},{'status':{'Inbound':'RemoveAckConfirmed'}}]
        uncertain=[{'status':{'Outbound':'Committed'}},{'status':{'Outbound':'RemoveWaitAck'}},{'status':{'Outbound':'RemoveAckConfirmed','other':True}}, {}, None]
        self.assertEqual(m.active_transfers(exact),0)
        self.assertEqual(m.active_transfers(exact+uncertain),len(uncertain))
        with self.assertRaises(ValueError):m.active_transfers(None)
        a=self.order()
        for bad in (views(active=1),views(hold=1)):
            self.rail.channel_reads=views()
            key=self.quote_key(a)
            self.rail.channel_reads=bad
            with self.assertRaisesRegex(m.CheckoutError,'not sent'):
                self.store.pay(BUYER_A,a['id'],key)
        self.assertEqual(self.rail.sent,0)
        self.assertEqual(self.store.read(BUYER_A,a['id'])['state'],'not_sent')

    def test_warm_quote_is_order_bound_and_expiration_never_dispatches(self):
        a=self.order();b=self.order(BUYER_B)
        with self.assertRaisesRegex(m.CheckoutError,'current route quote'):
            self.store.pay(BUYER_A,a['id'])
        q=self.store.quote(BUYER_A,a['id'])
        self.assertEqual(q['quote']['booth'],m.BOOTH_NAME)
        self.assertEqual(q['quote']['price_shannons'],PRICE)
        self.assertEqual(q['quote']['fee_ceiling_shannons'],m.MAX_FEE)
        self.assertEqual(q['quote']['fee_estimate_shannons'],FEE)
        with self.assertRaisesRegex(m.CheckoutError,'current route quote'):
            self.store.pay(BUYER_B,b['id'],q['quote']['id'])
        with patch.object(m,'wall_ms',return_value=q['quote']['valid_until_ms']+1):
            self.assertEqual(self.store.read(BUYER_A,a['id'])['quote']['status'],'stale')
            with self.assertRaisesRegex(m.CheckoutError,'current route quote'):
                self.store.pay(BUYER_A,a['id'],q['quote']['id'])
        self.assertEqual((self.rail.sent,self.rail.quoted),(0,1))

    def test_quote_expiring_during_revalidation_never_dispatches(self):
        a=self.order()
        quote=self.store.quote(BUYER_A,a['id'])['quote']
        just_before=quote['valid_until_ms']-1
        just_after=quote['valid_until_ms']+1
        with patch.object(m,'wall_ms',side_effect=[just_before,just_after,just_after]):
            with self.assertRaisesRegex(m.CheckoutError,'expired during verification'):
                self.store.pay(BUYER_A,a['id'],quote['id'])
        self.assertEqual(self.rail.sent,0)
        self.assertEqual(self.store.read(BUYER_A,a['id'])['state'],'not_sent')

    def test_healthy_nodes_without_route_is_not_available(self):
        a=self.order()
        self.rail.quote_error='send_payment: Failed to build route, PathFind error: no path found'
        o=self.store.quote(BUYER_A,a['id'])
        self.assertEqual((o['state'],o['quote']['status'],o['can_pay']),('not_sent','no_route',False))
        self.assertEqual((self.rail.sent,self.rail.quoted),(0,1))

    def test_directional_capacity_blocks_without_dispatch(self):
        a=self.order()
        f=views()
        f['router']['vendor']['local']=PRICE-1
        f['vendor']['router']['remote']=PRICE-1
        self.rail.channel_reads=f
        o=self.store.quote(BUYER_A,a['id'])
        self.assertEqual((o['quote']['status'],o['can_pay']),('insufficient_capacity',False))
        self.assertEqual((self.rail.sent,self.rail.quoted),(0,0))

    def test_relay_down_and_quote_timeout_fail_closed_at_pay(self):
        a=self.order()
        first=self.quote_key(a)
        def relay(r):
            if r=='router':raise m.RpcError('router RPC unavailable')
            return {'pubkey':PUB[r]}
        with patch.object(m,'role_info',side_effect=relay):
            with self.assertRaisesRegex(m.CheckoutError,'not sent'):
                self.store.pay(BUYER_A,a['id'],first)
            self.assertEqual(self.store.read(BUYER_A,a['id'])['quote']['status'],'unavailable')
        second=self.quote_key(a)
        self.rail.quote_error='buyer RPC unavailable'
        with self.assertRaisesRegex(m.CheckoutError,'not sent'):
            self.store.pay(BUYER_A,a['id'],second)
        self.assertEqual((self.store.read(BUYER_A,a['id'])['state'],self.rail.sent),('not_sent',0))

    def test_quote_request_does_not_reset_uncertain_original(self):
        a=self.order()
        k=self.quote_key(a)
        self.rail.node_mode='interrupted'
        begun=self.store.pay(BUYER_A,a['id'],k)
        self.assertEqual(begun['state'],'uncertain')
        total=self.rail.quoted
        later=self.store.quote(BUYER_A,a['id'])
        self.assertEqual((later['state'],later['payment_hash'],later['quote'],later['can_pay']),('uncertain',a['payment_hash'],None,False))
        self.assertEqual((self.rail.quoted,self.rail.sent),(total,1))

    def test_paid_proof_requires_matching_no_hold_on_all_four_views(self):
        self.assertEqual(len(m.prove(views(),views(paid=True),PRICE,FEE)),4)
        self.assertIsNone(m.prove(views(),views(paid=True,active=1),PRICE,FEE))
        self.assertIsNone(m.prove(views(),views(paid=True,hold=1),PRICE,FEE))
        bad=views(paid=True); bad['vendor']['router']['remote']+=1
        self.assertIsNone(m.prove(views(),bad,PRICE,FEE))

if __name__=='__main__':
    unittest.main(verbosity=2)
