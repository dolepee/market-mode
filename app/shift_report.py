"""Read-only Booth 04 view of the existing checkout ledger. No Fiber dependencies."""
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sqlite3

BOOTH = "Night Shift Coffee / Booth 04"
ASSET = "CKB local devnet"
MAX_FEE = 100000
STAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
PICKUP = re.compile(r"[23456789ABCDEFGHJKMNPQRSTUVWXYZ]{6}")
HASH = re.compile(r"0x[0-9a-fA-F]{64}")


class ShiftWindowError(ValueError):
    pass


class ShiftSnapshotError(RuntimeError):
    pass


def utc_stamp(value):
    if not isinstance(value, str) or not STAMP.fullmatch(value):
        raise ValueError("Expected a UTC timestamp through seconds.")
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def verified_checkout_time(row, receipt, observed):
    """Return app verification time only when its persisted chronology agrees."""
    created = utc_stamp(row["created"])
    dispatched = utc_stamp(row["dispatched_at"])
    verified = utc_stamp(receipt["settled_at"])
    if not created <= dispatched <= verified <= observed:
        raise ValueError("The saved checkout chronology is inconsistent.")
    return verified


def within(value, start, end):
    return start <= value < end


def shannons(value):
    # bool is an int subclass in Python and is not an amount.
    return type(value) is int and value >= 0


def order_label(row, names):
    code = row["pickup"] if isinstance(row["pickup"], str) and PICKUP.fullmatch(row["pickup"]) else None
    return {"pickup_code": code, "item": names.get(row["sku"], "Unrecognized item")}


def verified_receipt(row):
    receipt = json.loads(row["receipt"])
    if not isinstance(receipt, dict):
        raise ValueError("Missing verified receipt.")
    amounts = [receipt.get(k) for k in ("merchant_shannons", "routing_fee_shannons", "buyer_total_shannons")]
    if not all(shannons(v) for v in amounts):
        raise ValueError("Invalid receipt amounts.")
    received, fee, total = amounts
    if (
        not isinstance(row["payment_hash"], str) or not HASH.fullmatch(row["payment_hash"])
        or not shannons(row["price"]) or not shannons(row["fee"])
        or receipt.get("order_id") != row["id"] or receipt.get("pickup_code") != row["pickup"]
        or receipt.get("payment_hash") != row["payment_hash"]
        or receipt.get("asset") != ASSET
        or receipt.get("payer_rpc") != "Success" or receipt.get("vendor_rpc") != "Paid"
        or row["payer"] != "Success" or row["vendor"] != "Paid"
        or received != row["price"] or fee != row["fee"] or total != received + fee
    ):
        raise ValueError("Receipt does not agree with its original order.")
    return receipt, received, fee, total


def valid_dispatch_snapshot(before):
    """Validate both distinct, idle, mirrored hops of the pre-send baseline."""
    try:
        hops=[]
        for a,b in (("buyer","router"),("router","vendor")):
            x,y=before[a][b],before[b][a]
            for edge in (x,y):
                if (not HASH.fullmatch(edge["id"]) or not HASH.fullmatch(edge["commitment"])
                    or not isinstance(edge["funding_outpoint"],str) or not edge["funding_outpoint"]
                    or any(type(edge[k]) is not int or edge[k]<0 for k in ("local","remote"))
                    or any(type(edge[k]) is not int or edge[k]!=0 for k in ("pending","hold_out","hold_in"))):
                    return False
            if (x["id"],x["funding_outpoint"],x["local"],x["remote"])!=(y["id"],y["funding_outpoint"],y["remote"],y["local"]):
                return False
            hops.append(x["funding_outpoint"])
        return hops[0]!=hops[1]
    except (KeyError,TypeError,ValueError):
        return False


def saved_dispatch_snapshot(row):
    """Never replace the original baseline with observations collected later."""
    try:
        before=json.loads(row["prior"])
        return before if valid_dispatch_snapshot(before) else None
    except (KeyError,TypeError,ValueError):
        return None


def validated_checkout_receipt(row):
    """Validate the persisted receipt against the immutable checkout and all four local proof edges."""
    if row["state"] != "settled" or not row["receipt"] or not PICKUP.fullmatch(row["pickup"]):
        return None
    try:
        receipt, received, fee, total = verified_receipt(row)
        if received <= 0 or fee > MAX_FEE or receipt.get("vendor_node") != json.loads(row["keys"])["vendor"]:
            return None
        # Compare only with the original durable local dispatch snapshot;
        # this does not contact Fiber or independently authenticate the ledger.
        snapshot=saved_dispatch_snapshot(row)
        if snapshot is None:
            return None
        proof=receipt["mirrored_commitments"]
        expected={("buyer","router"):-total,("router","buyer"):total,
                  ("router","vendor"):-received,("vendor","router"):received}
        outpoints={}
        if not isinstance(proof,list) or len(proof)!=len(expected):
            return None
        for edge in proof:
            pair=edge["role"],edge["peer"]
            before,after=edge["commitment_before"],edge["commitment_after"]
            point=edge["funding_outpoint"]
            if (pair not in expected or pair in outpoints or type(edge["delta_shannons"]) is not int
                    or edge["delta_shannons"]!=expected[pair] or not HASH.fullmatch(before)
                    or not HASH.fullmatch(after) or before.lower()==after.lower()
                    or not isinstance(point,str) or not point):
                return None
            role,peer=pair
            captured=snapshot[role][peer]
            if point!=captured["funding_outpoint"] or before!=captured["commitment"]:
                return None
            outpoints[pair]=point
        if (len(set(outpoints.values()))!=2 or
                any(point!=outpoints[(peer,role)] for (role,peer),point in outpoints.items())):
            return None
        return receipt
    except (KeyError,TypeError,ValueError):
        return None


def summarize(rows, names, start, end, observed):
    cash = {"booth_received_shannons": 0, "buyer_paid_shannons": 0, "routing_fee_shannons": 0}
    lists = {key: [] for key in (
        "paid_in_shift", "handoffs_in_shift", "confirmed_unpaid_in_shift",
        "paid_awaiting_handoff_now", "unresolved_now", "not_sent_now", "needs_review",
    )}
    for row in rows:
        label = order_label(row, names)
        try:
            created = utc_stamp(row["created"])
            if created > observed:
                raise ValueError("Order time is ahead of the snapshot.")
        except (TypeError, ValueError):
            lists["needs_review"].append({**label, "reason": "Order time is not usable."})
            continue
        if created >= end:
            # An order cannot have a valid payment or handoff before it existed.
            continue
        state = row["state"]
        if state == "settled":
            try:
                if label["pickup_code"] is None:
                    raise ValueError("Invalid pickup reference.")
                receipt = validated_checkout_receipt(row)
                if receipt is None:
                    raise ValueError("The original receipt does not match the captured channel snapshot.")
                received,fee,total=(receipt[key] for key in (
                    "merchant_shannons","routing_fee_shannons","buyer_total_shannons"))
                # The checkout worker stamps this after app-side verification, not at Fiber execution.
                at = verified_checkout_time(row, receipt, observed)
            except (KeyError, TypeError, ValueError):
                exception={**label,"reason":"Paid status needs review: receipt evidence or dispatch chronology is inconsistent."}
                if row["served_at"] is not None:
                    try:
                        served=utc_stamp(row["served_at"])
                        if not (created <= served <= observed):
                            raise ValueError("The historical handoff time is inconsistent.")
                        exception["recorded_handoff_at_utc"]=row["served_at"]
                        exception["reason"]+=" Cashier handoff was recorded at "+row["served_at"]+"; this sale needs review and no new handoff is permitted."
                    except (TypeError,ValueError):
                        exception["reason"]+=" A cashier handoff exists, but its recorded time needs review. Do not count or grant another handoff."
                lists["needs_review"].append(exception)
                continue
            payable = {**label, "payment_verified_at_utc": receipt["settled_at"], "booth_received_shannons": str(received),
                       "buyer_paid_shannons": str(total), "routing_fee_shannons": str(fee)}
            if within(at, start, end):
                cash["booth_received_shannons"] += received
                cash["routing_fee_shannons"] += fee
                cash["buyer_paid_shannons"] += total
                lists["paid_in_shift"].append(payable)
            if row["served_at"] is None:
                # Selection is by order opening (above), not by verification time.
                # If this order is still waiting now, show it even if verified later.
                lists["paid_awaiting_handoff_now"].append({
                    **payable, "paid_before_shift": at < start,
                    "verified_at_or_after_window_end": at >= end,
                })
            else:
                try:
                    served = utc_stamp(row["served_at"])
                    if not (at <= served <= observed):
                        raise ValueError("The handoff time is inconsistent.")
                except (TypeError, ValueError):
                    lists["needs_review"].append({**label, "reason": "Recorded handoff time is not usable. Do not count another handoff."})
                    continue
                if within(served,start,end):
                    lists["handoffs_in_shift"].append({
                        **label, "handed_off_at":row["served_at"],
                        "payment_verified_at_utc": receipt["settled_at"], "paid_before_shift": at < start,
                    })
        elif state == "failed":
            try:
                decided=utc_stamp(row["checked"])
                dispatched=utc_stamp(row["dispatched_at"])
                if (
                    not (created <= dispatched <= decided <= observed)
                    or row["payer"] != "Failed" or row["vendor"] not in ("Cancelled","Expired")
                    or row["receipt"] is not None or row["served_at"] is not None
                    or not shannons(row["fee"]) or row["fee"] != 0 or label["pickup_code"] is None
                ):
                    raise ValueError("Terminal refusal is not verified.")
            except (TypeError,ValueError):
                lists["needs_review"].append({**label, "reason": "The refusal is not supported by a complete terminal record."})
                continue
            if within(decided,start,end):
                lists["confirmed_unpaid_in_shift"].append({**label, "confirmed_at":row["checked"]})
        elif state in ("paying","verifying"):
            if row["receipt"] is not None or row["served_at"] is not None or label["pickup_code"] is None:
                lists["needs_review"].append({**label, "reason": "Unresolved order has inconsistent receipt or handoff data."})
                continue
            if saved_dispatch_snapshot(row) is None:
                lists["needs_review"].append({**label, "reason": "Original pre-payment channel record is missing or invalid. Do not retry or release."})
                continue
            lists["unresolved_now"].append({**label, "opened_at":row["created"], "opened_before_shift":created < start})
        elif state in ("ready","not_sent"):
            if row["receipt"] is not None or row["served_at"] is not None or row["dispatched_at"] is not None or label["pickup_code"] is None:
                lists["needs_review"].append({**label, "reason": "Not-sent status has inconsistent checkout data."})
                continue
            lists["not_sent_now"].append({**label, "opened_at":row["created"], "opened_before_shift":created < start})
        else:
            lists["needs_review"].append({**label, "reason": "Order state is unrecognized."})
    timestamp_keys={"paid_in_shift":"payment_verified_at_utc","handoffs_in_shift":"handed_off_at","confirmed_unpaid_in_shift":"confirmed_at",
                    "paid_awaiting_handoff_now":"payment_verified_at_utc","unresolved_now":"opened_at","not_sent_now":"opened_at"}
    for name,key in timestamp_keys.items():
        lists[name].sort(key=lambda row:(row[key],row["pickup_code"]))
    lists["needs_review"].sort(key=lambda row:(row["pickup_code"] or "", row["reason"]))
    return {
        "booth":BOOTH,
        "asset":ASSET,
        "start_utc":start.isoformat(timespec="seconds").replace("+00:00","Z"),
        "end_utc":end.isoformat(timespec="seconds").replace("+00:00","Z"),
        "snapshot_at_utc":observed.isoformat(timespec="seconds").replace("+00:00","Z"),
        "totals":{k:str(v) for k,v in cash.items()},
        "counts":{**{k:len(v) for k,v in lists.items()},
                  "handoffs_paid_before_shift":sum(r["paid_before_shift"] for r in lists["handoffs_in_shift"])},
        "incomplete_due_to_records":bool(lists["needs_review"]),
        "orders":lists,
    }


def review_shift(database, names, start_utc, end_utc, clock=None):
    try:
        start,end=utc_stamp(start_utc),utc_stamp(end_utc)
        if start >= end:
            raise ValueError("The start must be earlier than the end.")
    except (TypeError,ValueError) as error:
        raise ShiftWindowError(str(error)) from None
    if database is None:
        raise ShiftSnapshotError("Shift review needs a saved booth ledger.")
    clock=clock or (lambda:datetime.now(timezone.utc))
    try:
        uri=Path(database).resolve().as_uri()+"?mode=ro"
        with closing(sqlite3.connect(uri,uri=True,timeout=2)) as db:
            db.row_factory=sqlite3.Row
            db.execute("PRAGMA query_only = ON")
            db.execute("BEGIN")
            # A read-only snapshot; keys here are public channel peer identifiers.
            # Those and prior proof inputs are for local comparison only, not returned.
            records=db.execute("""SELECT id,pickup,sku,price,payment_hash,created,state,
                                   payer,vendor,fee,checked,receipt,dispatched_at,served_at,keys,prior
                              FROM booth_orders ORDER BY rowid""").fetchall()
            observed=clock().astimezone(timezone.utc).replace(microsecond=0)
            db.rollback()
    except (OSError,sqlite3.Error) as error:
        raise ShiftSnapshotError("Could not read the saved booth ledger. No report was produced.") from error
    return summarize(records,names,start,end,observed)
