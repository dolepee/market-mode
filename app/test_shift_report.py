#!/usr/bin/env python3
"""Synthetic ledger acceptance for the read-only one-booth shift report."""
import hashlib
import json
import pathlib
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from unittest.mock import patch
import market
from shift_report import ShiftSnapshotError, ShiftWindowError, review_shift

START="2026-12-15T12:00:00Z"
END="2026-12-15T13:00:00Z"
NEXT_END="2026-12-15T14:00:00Z"
NOW=datetime(2026,12,15,14,0,1,tzinfo=timezone.utc)
NAMES={"cold-brew":"Night Shift Cold Brew"}
PRICE=10000000
FEE=10000
CASES={
    "paid_served":"S4RV3D","refused":"REFU53","unresolved":"PEND24",
    "carry_served":"CARR24","paid_wait":"WA2T24",
    "next_shift":"NEXT24","not_sent":"N2S3NT",
    "later_pending":"AFTR24","later_verified_waiting":"MATR24",
}


def seed_row(db,n,code,created,*,state="ready",paid_at=None,served_at=None,checked=None,
             dispatched_at=None,price=PRICE,fee=FEE,alter_receipt=None):
    oid=f"12341234-4321-4111-8888-{n:012d}"
    invoice_hash="0x"+f"{n:064x}"
    receipt=None
    prior=None
    vendor_id="test-vendor-public-key"
    payer=vendor=paid_fee=None
    if state=="settled":
        payer,vendor,paid_fee="Success","Paid",fee
        edges=(("buyer","router",-(price+fee)),("router","buyer",price+fee),("router","vendor",-price),("vendor","router",price))
        prior={}
        proof=[]
        for i,(role,peer,delta) in enumerate(edges):
            fund="first-test-outpoint" if i<2 else "second-test-outpoint"
            before="0x"+f"{i+1:064x}"
            prior.setdefault(role,{})[peer]={
                "id":"0x"+str(1 if i<2 else 2)*64, "funding_outpoint":fund, "commitment":before,
                "local":1000000000,"remote":1000000000,"pending":0,"hold_out":0,"hold_in":0,
            }
            proof.append({"funding_outpoint":fund,"commitment_before":before,"commitment_after":"0x"+f"{i+9:064x}",
                          "role":role,"peer":peer,"delta_shannons":delta})
        receipt={"order_id":oid,"payment_hash":invoice_hash,"pickup_code":code,"settled_at":paid_at,
                 "asset":"CKB local devnet","merchant_shannons":price,"routing_fee_shannons":fee,
                 "buyer_total_shannons":price+fee,"payer_rpc":payer,"vendor_rpc":vendor,
                 "vendor_node":vendor_id,"mirrored_commitments":proof}
        if alter_receipt:
            receipt.update(alter_receipt)
    elif state=="failed":
        payer,vendor,paid_fee="Failed","Cancelled",0
    elif state=="not_sent":
        vendor="Expired"
    elif state in ("paying","verifying"):
        from test_checkout_unit import views
        prior=views()
        payer,vendor="Success","Received"
    with db:
        db.execute("""INSERT INTO booth_orders
            (id,owner,token,pickup,sku,price,invoice,payment_hash,keys,created,state,payer,vendor,fee,checked,receipt,dispatched_at,served_at,prior)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (oid,"synthetic-owner",f"fixture-{n}",code,"cold-brew",price,"fibd-fixture-no-bearer",
             invoice_hash,json.dumps({"vendor":vendor_id}),created,state,payer,vendor,paid_fee,checked,json.dumps(receipt) if receipt else None,
             dispatched_at if dispatched_at is not None else (created if state=="settled" else None),served_at,json.dumps(prior) if prior else None))
    return oid


def seed_main(db):
    k=CASES
    rows={}
    rows["paid_served"]=seed_row(db,1,k["paid_served"],"2026-12-15T11:58:00Z",state="settled",
                                  paid_at=START,served_at="2026-12-15T12:05:00Z",dispatched_at="2026-12-15T11:59:50Z")
    rows["refused"]=seed_row(db,2,k["refused"],"2026-12-15T12:11:00Z",state="failed",
                              checked="2026-12-15T12:15:00Z",dispatched_at="2026-12-15T12:14:00Z")
    rows["unresolved"]=seed_row(db,3,k["unresolved"],"2026-12-15T11:55:00Z",state="verifying",
                                 checked="2026-12-15T12:35:00Z",dispatched_at="2026-12-15T11:57:00Z")
    rows["carry_served"]=seed_row(db,4,k["carry_served"],"2026-12-15T11:43:00Z",state="settled",
                                  paid_at="2026-12-15T11:45:00Z",served_at="2026-12-15T12:10:00Z",
                                  dispatched_at="2026-12-15T11:44:00Z")
    rows["paid_wait"]=seed_row(db,5,k["paid_wait"],"2026-12-15T12:40:00Z",state="settled",
                                paid_at="2026-12-15T12:45:00Z",dispatched_at="2026-12-15T12:42:00Z")
    rows["next_shift"]=seed_row(db,6,k["next_shift"],"2026-12-15T12:59:00Z",state="settled",
                                 paid_at=END,served_at="2026-12-15T13:01:00Z",dispatched_at="2026-12-15T12:59:30Z")
    rows["not_sent"]=seed_row(db,7,k["not_sent"],"2026-12-15T12:25:00Z",state="not_sent",
                               checked="2026-12-15T12:27:00Z")
    rows["later_pending"]=seed_row(db,8,k["later_pending"],"2026-12-15T13:02:00Z",state="paying",
                                    dispatched_at="2026-12-15T13:03:00Z")
    rows["later_verified_waiting"]=seed_row(db,9,k["later_verified_waiting"],"2026-12-15T12:58:00Z",state="settled",
                                            paid_at="2026-12-15T13:03:00Z",dispatched_at="2026-12-15T13:01:00Z")
    return rows


def sha_file(path):
    return hashlib.sha256(pathlib.Path(path).read_bytes()).hexdigest()


class Shift(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup)
        self.path=pathlib.Path(tmp.name)/"shift.db"
        self.store=market.Store(self.path)
        self.addCleanup(self.store.db.close)
    def read(self,start=START,end=END):
        return review_shift(self.path,NAMES,start,end,clock=lambda:NOW)

    def test_separate_ledgers_and_current_queues(self):
        seed_main(self.store.db)
        result=self.read()
        self.assertEqual(result["totals"],{"booth_received_shannons":"20000000","buyer_paid_shannons":"20020000","routing_fee_shannons":"20000"})
        counts=result["counts"]
        self.assertEqual(counts,{"paid_in_shift":2,"handoffs_in_shift":2,"confirmed_unpaid_in_shift":1,
                                 "paid_awaiting_handoff_now":2,"unresolved_now":1,"not_sent_now":1,
                                 "needs_review":0,"handoffs_paid_before_shift":1})
        rows=result["orders"]
        def codes(key):
            return [x["pickup_code"] for x in rows[key]]
        self.assertEqual(codes("paid_in_shift"),[CASES["paid_served"],CASES["paid_wait"]])
        self.assertEqual(codes("handoffs_in_shift"),[CASES["paid_served"],CASES["carry_served"]])
        self.assertTrue(rows["handoffs_in_shift"][1]["paid_before_shift"])
        self.assertEqual(codes("paid_awaiting_handoff_now"),[CASES["paid_wait"],CASES["later_verified_waiting"]])
        self.assertEqual(codes("confirmed_unpaid_in_shift"),[CASES["refused"]])
        self.assertEqual(codes("unresolved_now"),[CASES["unresolved"]])
        self.assertTrue(rows["unresolved_now"][0]["opened_before_shift"])
        self.assertEqual(codes("not_sent_now"),[CASES["not_sent"]])
        self.assertNotIn(CASES["later_pending"],str(rows))
        self.assertEqual(result["snapshot_at_utc"],"2026-12-15T14:00:01Z")

    def test_exact_end_is_excluded_and_prior_orders_can_carry_through(self):
        seed_main(self.store.db)
        old=self.read()
        nxt=self.read(END,NEXT_END)
        self.assertEqual(old["orders"]["paid_in_shift"][0]["payment_verified_at_utc"],START)
        self.assertEqual(nxt["orders"]["paid_in_shift"][0]["payment_verified_at_utc"],END)
        self.assertEqual(nxt["counts"]["paid_in_shift"],2)
        self.assertEqual(nxt["counts"]["handoffs_in_shift"],1)
        self.assertEqual(nxt["counts"]["confirmed_unpaid_in_shift"],0)
        self.assertTrue(nxt["orders"]["paid_awaiting_handoff_now"][0]["paid_before_shift"])
        self.assertEqual(nxt["counts"]["unresolved_now"],2)

    def test_later_verified_order_stays_in_current_queue_not_earlier_money(self):
        seed_row(self.store.db,21,"MATR24","2026-12-15T12:58:00Z",state="settled",
                 paid_at="2026-12-15T13:03:00Z",dispatched_at="2026-12-15T13:01:00Z")
        seed_row(self.store.db,22,"ENDQ24",END,state="settled",
                 paid_at="2026-12-15T13:04:00Z",dispatched_at="2026-12-15T13:02:00Z")
        earlier=self.read()
        later=self.read(END,NEXT_END)
        self.assertEqual([r["pickup_code"] for r in earlier["orders"]["paid_awaiting_handoff_now"]],["MATR24"])
        old_pickup=earlier["orders"]["paid_awaiting_handoff_now"][0]
        self.assertEqual(old_pickup["payment_verified_at_utc"],"2026-12-15T13:03:00Z")
        self.assertTrue(old_pickup["verified_at_or_after_window_end"])
        self.assertNotIn("settled_at",old_pickup)
        self.assertEqual(earlier["counts"]["paid_in_shift"],0)
        self.assertEqual(earlier["totals"],dict.fromkeys(earlier["totals"],"0"))
        self.assertEqual(later["counts"]["paid_in_shift"],2)
        self.assertEqual(later["totals"]["booth_received_shannons"],str(2*PRICE))
        self.assertEqual(later["totals"]["routing_fee_shannons"],str(2*FEE))
        self.assertEqual([r["pickup_code"] for r in later["orders"]["paid_awaiting_handoff_now"]],["MATR24","ENDQ24"])
        self.assertFalse(later["orders"]["paid_awaiting_handoff_now"][0]["verified_at_or_after_window_end"])

    def test_repeated_handoff_and_worker_restart_do_not_write_report_state(self):
        seeded=seed_main(self.store.db)
        before=sha_file(self.path)
        with patch.object(market.Store,"reconcile",side_effect=AssertionError("no reconcile")),             patch.object(market,"rpc",side_effect=AssertionError("no Fiber")):
            a=self.read()
            repeat=self.store.handoff(seeded["paid_served"],CASES["paid_served"])
            self.assertEqual(repeat["result"],"already_served")
            self.store.db.close()
            self.store=market.Store(self.path);self.addCleanup(self.store.db.close)
            self.assertEqual(a,self.read())
        self.assertEqual(sha_file(self.path),before)

    def test_verification_saved_before_actual_dispatch_is_not_counted(self):
        with self.store.db:
            oid=seed_row(self.store.db,99,"Z9Y8X7","2026-12-15T12:00:00Z",
                         state="settled",paid_at="2026-12-15T12:01:00Z",
                         dispatched_at="2026-12-15T12:02:00Z")
        report=self.read()["orders"]
        self.assertNotIn("Z9Y8X7",[row["pickup_code"] for row in report["paid_in_shift"]])
        self.assertNotIn("Z9Y8X7",[row["pickup_code"] for row in report["paid_awaiting_handoff_now"]])
        self.assertTrue(any(row["pickup_code"]=="Z9Y8X7" and "chronology" in row["reason"]
                            for row in report["needs_review"]))

    def test_legacy_baseline_loss_is_explicit_and_excluded_from_paid_and_unpaid(self):
        good=seed_row(self.store.db,51,"G22D34",START,state="settled",paid_at=START,dispatched_at=START)
        held=seed_row(self.store.db,52,"H22D32",START,state="settled",paid_at=START,dispatched_at=START)
        unknown=seed_row(self.store.db,53,"J22D33",START,state="verifying",dispatched_at=START)
        before=json.loads(self.store.get(held)["prior"])
        # A pre-existing legacy migration retained proof edges but not the mirrored balances.
        before["router"]["buyer"].pop("remote")
        with self.store.db:
            self.store.db.execute("UPDATE booth_orders SET prior=? WHERE id=?",(json.dumps(before),held))
            self.store.db.execute("UPDATE booth_orders SET prior=NULL WHERE id=?",(unknown,))
        r=self.read()
        self.assertTrue(r["incomplete_due_to_records"])
        self.assertEqual(r["counts"]["needs_review"],2)
        self.assertEqual(r["counts"]["paid_in_shift"],1)
        self.assertEqual(r["totals"]["booth_received_shannons"],str(PRICE))
        self.assertEqual(r["counts"]["confirmed_unpaid_in_shift"],0)
        self.assertEqual(r["counts"]["unresolved_now"],0)
        self.assertEqual(self.store.handoff(held,"H22D32")["result"],"not_released")
        self.assertEqual(self.store.handoff(good,"G22D34")["result"],"granted")
        self.assertEqual(self.store.handoff(good,"G22D34")["result"],"already_served")

    def test_whole_report_requires_canonical_ordered_utc_bounds(self):
        for a,b in (
            ("2026-12-15T12:00:00+00:00",END),
            ("2026-12-15T12:00Z",END),
            ("2026-2-15T12:00:00Z",END),
            ("2026-02-30T12:00:00Z",END),
            (END,END),
            (END,START),
        ):
            with self.subTest(start=a,end=b),self.assertRaises(ShiftWindowError):
                self.read(a,b)
        with self.assertRaises(ShiftSnapshotError):
            review_shift(self.path.with_name("does-not-exist.db"),NAMES,START,END,clock=lambda:NOW)
        self.assertFalse(self.path.with_name("does-not-exist.db").exists())

    def test_unmatched_receipt_and_bad_handoff_are_flagged_without_false_totals(self):
        seed_row(self.store.db,11,"NVRF22",START,state="settled",paid_at="2026-12-15T12:01:00Z",
                 dispatched_at=START,served_at="2026-12-15T12:02:00Z",alter_receipt={"buyer_total_shannons":PRICE})
        seed_row(self.store.db,12,"BADS22",START,state="settled",paid_at="2026-12-15T12:03:00Z",
                 dispatched_at=START,served_at="2026-12-15T11:59:58Z")
        r=self.read()
        self.assertTrue(r["incomplete_due_to_records"])
        self.assertEqual(r["counts"]["needs_review"],2)
        self.assertEqual(r["counts"]["paid_in_shift"],1)
        self.assertEqual(r["totals"]["booth_received_shannons"],str(PRICE))
        self.assertEqual(r["counts"]["handoffs_in_shift"],0)
        self.assertEqual(r["counts"]["paid_awaiting_handoff_now"],0)

    def test_closeout_and_cashier_reject_the_same_saved_commitment_mismatch(self):
        retained=seed_row(self.store.db,31,"G22D34",START,state="settled",paid_at=START,dispatched_at=START)
        blocked=seed_row(self.store.db,32,"H22D32",START,state="settled",paid_at=START,dispatched_at=START,price=7000000)
        history_at="2026-12-15T12:05:00Z"
        historical=seed_row(self.store.db,33,"J22D33",START,state="settled",paid_at=START,dispatched_at=START,
                            served_at=history_at,price=7000000)
        for oid in (blocked,historical):
            damaged=json.loads(self.store.get(oid)["receipt"])
            damaged["mirrored_commitments"][0]["commitment_before"]="0x"+"f"*64
            with self.store.db:
                self.store.db.execute("UPDATE booth_orders SET receipt=? WHERE id=?",(json.dumps(damaged),oid))
        before=sha_file(self.path)
        result=self.read()
        self.assertEqual(sha_file(self.path),before)
        self.assertEqual(result["counts"]["paid_in_shift"],1)
        self.assertEqual(result["counts"]["paid_awaiting_handoff_now"],1)
        self.assertEqual(result["counts"]["confirmed_unpaid_in_shift"],0)
        self.assertEqual(result["counts"]["handoffs_in_shift"],0)
        self.assertEqual(result["totals"],{"booth_received_shannons":str(PRICE),"buyer_paid_shannons":str(PRICE+FEE),
                                          "routing_fee_shannons":str(FEE)})
        self.assertTrue(result["incomplete_due_to_records"])
        by_code={r["pickup_code"]:r for r in result["orders"]["needs_review"]}
        self.assertEqual(set(by_code),{"H22D32","J22D33"})
        self.assertNotIn("recorded_handoff_at_utc",by_code["H22D32"])
        self.assertEqual(by_code["J22D33"]["recorded_handoff_at_utc"],history_at)
        self.assertIn("Cashier handoff was recorded",by_code["J22D33"]["reason"])
        self.assertFalse(self.store.cashier_lookup("H22D32")["can_serve"])
        self.assertEqual(self.store.handoff(blocked,"H22D32")["result"],"not_released")
        self.assertEqual(self.store.handoff(historical,"J22D33")["result"],"already_served")
        self.assertTrue(self.store.cashier_lookup("G22D34")["can_serve"])
        self.assertTrue(self.store.get(retained)["receipt"])

    def test_missing_terminal_evidence_cannot_be_counted_as_refused(self):
        oid=seed_row(self.store.db,13,"NONS25",START,state="failed",checked="2026-12-15T12:04:00Z",dispatched_at=START)
        with self.store.db:
            self.store.db.execute("UPDATE booth_orders SET vendor='Open' WHERE id=?",(oid,))
        r=self.read()
        self.assertEqual(r["counts"]["confirmed_unpaid_in_shift"],0)
        self.assertEqual(r["counts"]["needs_review"],1)
        self.assertEqual(r["totals"]["booth_received_shannons"],"0")

    def test_exact_integer_amounts_even_past_javascript_integer_precision(self):
        price=9007199254740993
        seed_row(self.store.db,20,"DGTZ22",START,state="settled",paid_at=START,price=price,fee=7,dispatched_at=START)
        result=self.read()
        self.assertEqual(result["totals"],{"booth_received_shannons":"9007199254740993",
                                           "buyer_paid_shannons":"9007199254741000","routing_fee_shannons":"7"})
        self.assertEqual(result["orders"]["paid_in_shift"][0]["booth_received_shannons"],str(price))


if __name__=="__main__":
    unittest.main(verbosity=2)
