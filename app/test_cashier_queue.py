"""Cashier queue completeness and integrity on deterministic local checkout evidence."""
import json
import unittest

from market import CheckoutError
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

    def unavailable(self):
        with self.assertRaises(CheckoutError) as caught:
            self.store.cashier_queue()
        self.assertEqual(caught.exception.status,503)
        self.assertIn("Queue verification unavailable",str(caught.exception))

    def test_normal_ready_row_and_missing_receipt_are_not_equivalent(self):
        self.assertEqual(len(self.store.cashier_queue()["ready"]),1)
        self.replace_receipt(None)
        self.unavailable()
        self.assertEqual(self.fixture.rail.sent,1)

    def test_malformed_early_and_future_verification_times_fail_closed(self):
        for when in ("not-a-time","2026-02-30T00:00:00Z","2000-01-01T00:00:00Z","2099-01-01T00:00:00Z"):
            with self.subTest(when=when):
                self.replace_receipt({**self.paid["receipt"],"settled_at":when})
                self.unavailable()
        self.assertEqual(self.fixture.rail.sent,1)
