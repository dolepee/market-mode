"""Cashier queue completeness and integrity on deterministic local checkout evidence."""
import json
import unittest

from market import CheckoutError
from unittest.mock import patch
import test_checkout_unit as checkout


class QueueIntegrity(unittest.TestCase):
    def setUp(self):
        self.fixture=checkout.Checkout("test_two_shoppers_keep_distinct_codes_even_for_same_item")
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.store=self.fixture.store
        self.order=self.fixture.order()
        self.paid=self.store.pay(checkout.BUYER_A,self.order["id"],self.fixture.quote_key(self.order))

    def replace_receipt(self, receipt):
        with self.store.lock,self.store.db:
            self.store.db.execute("UPDATE booth_orders SET receipt=? WHERE id=?",
                (None if receipt is None else json.dumps(receipt),self.order["id"]))

    def held(self):
        lanes=self.store.cashier_queue()
        self.assertEqual(lanes["ready"],[])
        self.assertEqual(len(lanes["review"]),1)

    def test_one_invalid_record_does_not_hide_valid_pickup(self):
        f=self.fixture
        f.rail.channel_reads=checkout.views()
        other=f.order(checkout.BUYER_B)
        other_paid=self.store.pay(checkout.BUYER_B,other["id"],f.quote_key(other,checkout.BUYER_B))
        self.assertEqual(other_paid["state"],"paid")
        self.replace_receipt(None)
        lanes=self.store.cashier_queue()
        self.assertEqual([r["reference"] for r in lanes["ready"]],[other["id"].split("-")[0].upper()])
        self.assertEqual(len(lanes["review"]),1)
        self.assertEqual(self.store.handoff(self.order["id"],self.order["pickup_code"])["result"],"not_released")
        self.assertEqual(self.store.handoff(other["id"],other["pickup_code"])["result"],"granted")
        self.assertEqual(self.store.handoff(other["id"],other["pickup_code"])["result"],"already_served")
        self.assertEqual(f.rail.sent,2)

    def test_original_payment_without_saved_baseline_stays_held(self):
        f=self.fixture
        f.rail.channel_reads=checkout.views()
        f.rail.arrive=False
        pending=f.order(checkout.BUYER_B)
        self.assertEqual(self.store.pay(checkout.BUYER_B,pending["id"],f.quote_key(pending,checkout.BUYER_B))["state"],"uncertain")
        with self.store.db:
            self.store.db.execute("UPDATE booth_orders SET prior=NULL,payer='Success',vendor='Paid' WHERE id=?",(pending["id"],))
        with patch("market.rpc",side_effect=AssertionError("Held legacy lookup must not call a rail")):
            looked=self.store.cashier_lookup(pending["pickup_code"])
            self.assertEqual(looked["state"],"uncertain")
            self.assertTrue(looked["needs_review"])
            self.assertIsNone(looked["receipt"])
            self.assertFalse(looked["can_serve"])
            self.assertIn("pre-payment channel record",looked["reason"])
            self.assertEqual(self.store.handoff(pending["id"],pending["pickup_code"])["result"],"not_released")
        lanes=self.store.cashier_queue()
        self.assertEqual(len(lanes["review"]),1)
        self.assertEqual(len(lanes["ready"]),1)
        self.assertEqual(lanes["checking"],[])
        another=self.store.make(checkout.BUYER_A,"espresso","00000000-0000-4000-8000-abcdef12345f")
        self.assertEqual(self.store.quote(checkout.BUYER_A,another["id"])["quote"]["status"],"unavailable")
        self.assertEqual(f.rail.sent,2)

    def test_global_ledger_error_does_not_serve_partial_queue(self):
        self.store.db.close()
        with self.assertRaises(CheckoutError) as caught:
            self.store.cashier_queue()
        self.assertEqual(caught.exception.status,503)
        self.assertIn("ledger verification failed",str(caught.exception))

    def test_normal_ready_row_and_missing_receipt_are_not_equivalent(self):
        self.assertEqual(len(self.store.cashier_queue()["ready"]),1)
        self.replace_receipt(None)
        self.held()
        self.assertEqual(self.fixture.rail.sent,1)

    def test_malformed_early_and_future_verification_times_fail_closed(self):
        for when in ("not-a-time","2026-02-30T00:00:00Z","2000-01-01T00:00:00Z","2099-01-01T00:00:00Z"):
            with self.subTest(when=when):
                self.replace_receipt({**self.paid["receipt"],"settled_at":when})
                self.held()
        self.assertEqual(self.fixture.rail.sent,1)

    def test_clock_correction_pauses_pickup_keeps_payment_and_allows_one_recovery(self):
        oid=self.order["id"]
        code=self.order["pickup_code"]
        self.assertTrue(self.store.cashier_lookup(code)["can_serve"])
        with patch("market.utc",return_value="2000-01-01T00:00:00Z"):
            self.held()
            cashier=self.store.cashier_lookup(code)
            buyer=self.store.read(checkout.BUYER_A,oid)
            for row in (buyer,cashier):
                self.assertEqual(row["state"],"paid")
                self.assertEqual(row["receipt"],self.paid["receipt"])
                self.assertTrue(row["pickup_clock_check"])
            self.assertFalse(cashier["can_serve"])
            self.assertEqual(self.store.active_pickup_tickets(checkout.BUYER_A),[{"id":oid,"item":buyer["item"],"pickup_clock_check":True}])
            self.assertEqual(self.store.handoff(oid,code)["result"],"not_released")
            self.assertIsNone(self.store.get(oid)["served_at"])
        self.assertTrue(self.store.cashier_lookup(code)["can_serve"])
        self.assertEqual(len(self.store.active_pickup_tickets(checkout.BUYER_A)),1)
        self.assertEqual(self.store.handoff(oid,code)["result"],"granted")
        served=self.store.get(oid)["served_at"]
        with patch("market.utc",return_value="2000-01-01T00:00:00Z"):
            repeat=self.store.handoff(oid,code)
            self.assertEqual(repeat["result"],"already_served")
            self.assertEqual(repeat["order"]["served_at"],served)
        self.assertEqual(self.fixture.rail.sent,1)

    def test_payment_detected_during_clock_correction_reconciles_original_only(self):
        f=self.fixture
        f.rail.channel_reads=checkout.views()
        f.rail.arrive=False
        order=f.order(checkout.BUYER_B)
        oid=order["id"]
        code=order["pickup_code"]
        self.assertEqual(self.store.pay(checkout.BUYER_B,oid,f.quote_key(order,checkout.BUYER_B))["state"],"uncertain")
        dispatched=self.store.get(oid)["dispatched_at"]
        f.rail.channel_reads=checkout.views(paid=True)
        with patch("market.utc",return_value="2000-01-01T00:00:00Z"):
            cashier=self.store.cashier_lookup(code)
            self.assertEqual(cashier["state"],"uncertain")
            self.assertFalse(cashier["can_serve"])
            self.assertIn("Payment evidence found",cashier["reason"])
            self.assertEqual(self.store.handoff(oid,code)["result"],"not_released")
            self.assertEqual(self.store.get(oid)["dispatched_at"],dispatched)
        self.assertTrue(self.store.cashier_lookup(code)["can_serve"])
        self.assertEqual(self.store.handoff(oid,code)["result"],"granted")
        self.assertEqual(self.store.handoff(oid,code)["result"],"already_served")
        self.assertEqual(f.rail.sent,2)

    def test_backward_clock_before_quote_and_before_pay_never_dispatches(self):
        f=self.fixture
        f.rail.channel_reads=checkout.views()
        order=f.order(checkout.BUYER_B)
        oid=order["id"]
        def late_change():
            stack=__import__("inspect").stack()
            origin=next(frame.function for frame in stack[1:] if frame.filename.endswith("/market.py"))
            return "2000-01-01T00:00:00Z" if origin=="pay" else "2099-01-01T00:00:00Z"
        with patch("market.utc",return_value="2000-01-01T00:00:00Z"):
            self.assertEqual(self.store.quote(checkout.BUYER_B,oid)["quote"]["status"],"unavailable")
        q=f.quote_key(order,checkout.BUYER_B)
        with patch("market.utc",return_value="2000-01-01T00:00:00Z"):
            self.assertFalse(self.store.read(checkout.BUYER_B,oid)["can_pay"])
            with self.assertRaises(CheckoutError):
                self.store.pay(checkout.BUYER_B,oid,q)
        with patch("market.utc",side_effect=late_change):
            with self.assertRaisesRegex(CheckoutError,"clock"):
                self.store.pay(checkout.BUYER_B,oid,q)
        self.assertIsNone(self.store.get(oid)["dispatched_at"])
        self.assertEqual(f.rail.sent,1)
        self.assertEqual(self.store.pay(checkout.BUYER_B,oid,f.quote_key(order,checkout.BUYER_B))["state"],"paid")
        self.assertEqual(f.rail.sent,2)

    def test_terminal_failure_waits_for_coherent_clock_across_reopen(self):
        f=self.fixture
        f.rail.channel_reads=checkout.views()
        f.rail.node_mode="interrupted"
        order=f.order(checkout.BUYER_B)
        oid=order["id"]
        self.assertEqual(self.store.pay(checkout.BUYER_B,oid,f.quote_key(order,checkout.BUYER_B))["state"],"uncertain")
        f.rail.by_hash[order["payment_hash"]].update(payer="Failed",vendor="Cancelled",fee="0x0")
        import market
        restarted=market.Store(f.dbpath)
        self.addCleanup(restarted.db.close)
        with patch("market.utc",return_value="2000-01-01T00:00:00Z"):
            self.assertEqual(restarted.read(checkout.BUYER_B,oid)["state"],"uncertain")
            self.assertEqual(restarted.handoff(oid,order["pickup_code"])["result"],"not_released")
        self.assertEqual(restarted.read(checkout.BUYER_B,oid)["state"],"confirmed_unpaid")
        self.assertEqual(f.rail.sent,2)
