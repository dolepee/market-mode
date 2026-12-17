"""Buyer recall tests: isolated fixtures; no native settlement or Internet."""
import json
import unittest
from unittest.mock import patch

from market import CheckoutError, Store
import test_checkout_unit as checkout
import test_multi_payer_binding as bindings

class BuyerRecallTest(unittest.TestCase):
    def setUp(self):
        self.fixture=checkout.Checkout(methodName="test_two_shoppers_keep_distinct_codes_even_for_same_item")
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.s=self.fixture.store
        self.rail=self.fixture.rail

    def test_recalls_older_paid_order_and_removes_it_after_handoff(self):
        a=self.fixture.order(checkout.BUYER_A)
        paid=self.s.pay(checkout.BUYER_A,a["id"],self.fixture.quote_key(a,checkout.BUYER_A))
        new=self.s.make(checkout.BUYER_A,"oat-latte","00000000-0000-4000-8000-abcdef123459")
        self.fixture.order(checkout.BUYER_B)
        self.assertEqual(self.s.current(checkout.BUYER_A)["id"],new["id"])
        self.assertEqual(self.s.current(checkout.BUYER_A)["state"],"not_sent")
        expected=[{"id":a["id"], "pickup_code":paid["pickup_code"], "item":paid["item"]}]
        self.assertEqual(self.s.active_pickup_tickets(checkout.BUYER_A),expected)
        self.assertEqual(self.s.active_pickup_tickets(checkout.BUYER_B),[])
        restarted=Store(self.fixture.dbpath)
        self.addCleanup(restarted.db.close)
        self.assertEqual(restarted.active_pickup_tickets(checkout.BUYER_A),expected)
        self.assertEqual(restarted.handoff(a["id"],paid["pickup_code"])["result"],"granted")
        self.assertEqual(restarted.active_pickup_tickets(checkout.BUYER_A),[])
        self.assertEqual(restarted.handoff(a["id"],paid["pickup_code"])["result"],"already_served")
        self.assertEqual(self.rail.sent,1)

    def test_older_paid_clock_hold_is_owner_only_and_has_no_pickup_code(self):
        a=self.fixture.order(checkout.BUYER_A)
        paid=self.s.pay(checkout.BUYER_A,a["id"],self.fixture.quote_key(a))
        later=self.s.make(checkout.BUYER_A,"oat-latte","00000000-0000-4000-8000-abcdef123451")
        with patch("market.utc",return_value="2000-01-01T00:00:00Z"):
            self.assertEqual(self.s.current(checkout.BUYER_A)["id"],later["id"])
            self.assertEqual(self.s.active_pickup_tickets(checkout.BUYER_A),
                             [{"id":a["id"],"item":paid["item"],"pickup_clock_check":True}])
            self.assertEqual(self.s.active_pickup_tickets(checkout.BUYER_B),[])
            self.assertFalse(self.s.cashier_lookup(a["pickup_code"])["can_serve"])
            self.assertEqual(self.s.handoff(a["id"],a["pickup_code"])["result"],"not_released")
        self.assertEqual(self.s.active_pickup_tickets(checkout.BUYER_A)[0]["pickup_code"],a["pickup_code"])
        self.assertEqual(self.s.handoff(a["id"],a["pickup_code"])["result"],"granted")
        self.assertEqual(self.s.handoff(a["id"],a["pickup_code"])["result"],"already_served")
        self.assertEqual(self.s.active_pickup_tickets(checkout.BUYER_A),[])
        self.assertEqual(self.rail.sent,1)

    def test_legacy_receipt_without_time_does_not_hide_a_newer_valid_pickup(self):
        owner=checkout.BUYER_A
        older=self.fixture.order(owner)
        paid=self.s.pay(owner,older["id"],self.fixture.quote_key(older))
        legacy=dict(paid["receipt"])
        legacy.pop("settled_at")
        self.rail.channel_reads=checkout.views()
        newer=self.s.make(owner,"cold-brew","00000000-0000-4000-8000-abcdef123452")
        valid=self.s.pay(owner,newer["id"],self.fixture.quote_key(newer))
        with self.s.db:
            self.s.db.execute("UPDATE booth_orders SET receipt=? WHERE id=?",(json.dumps(legacy),older["id"]))
        self.assertEqual(self.s.current(owner)["id"],newer["id"])
        self.assertEqual(self.s.active_pickup_tickets(owner),
                         [{"id":newer["id"],"item":valid["item"],"pickup_code":valid["pickup_code"]}])
        self.assertFalse(self.s.cashier_lookup(older["pickup_code"])["can_serve"])
        self.assertEqual(self.s.handoff(older["id"],older["pickup_code"])["result"],"not_released")
        self.assertEqual(self.s.handoff(newer["id"],newer["pickup_code"])["result"],"granted")
        self.assertEqual(self.s.handoff(newer["id"],newer["pickup_code"])["result"],"already_served")
        self.assertEqual(self.rail.sent,2)

    def test_inconsistent_receipt_not_offered_as_a_pickup(self):
        a=self.fixture.order(checkout.BUYER_A)
        paid=self.s.pay(checkout.BUYER_A,a["id"],self.fixture.quote_key(a,checkout.BUYER_A))
        inconsistent=dict(paid["receipt"],merchant_shannons=paid["receipt"]["merchant_shannons"]+1)
        with self.s.db:
            self.s.db.execute("UPDATE booth_orders SET receipt=? WHERE id=?",(json.dumps(inconsistent),a["id"]))
        self.assertEqual(self.s.active_pickup_tickets(checkout.BUYER_A),[])
        self.assertEqual(self.rail.sent,1)

class SharedBuyerRecallTest(unittest.TestCase):
    def test_shared_recall_requires_existing_buyer_pin_and_no_rpc(self):
        f=bindings.PayerBindingTests(methodName="test_unscoped_rpc_rejects_before_socket")
        f.setUp()
        self.addCleanup(f.tearDown)
        f.f.calls.clear()
        self.assertEqual(f.s.active_pickup_tickets(bindings.SA),[])
        self.assertEqual(f.s.active_pickup_tickets(bindings.SB),[])
        with self.assertRaises(CheckoutError) as fault:
            f.s.active_pickup_tickets(bindings.UC)
        self.assertEqual(fault.exception.status,403)
        self.assertEqual(f.f.calls,[])
