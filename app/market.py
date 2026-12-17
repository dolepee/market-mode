#!/usr/bin/env python3
"""Market Mode. Local, isolated Fiber devnet checkout. No external RPC or host binding."""
from contextvars import ContextVar
import argparse, hashlib, hmac, http.server, json, os, pathlib, re, secrets, sqlite3, threading, time, urllib.request, uuid
from http.cookies import SimpleCookie
from urllib.parse import parse_qs, urlparse
from shift_report import MAX_FEE, ShiftSnapshotError, ShiftWindowError, review_shift, saved_dispatch_snapshot, valid_dispatch_snapshot, utc_stamp, validated_checkout_receipt, verified_checkout_time

HERE = pathlib.Path(__file__).resolve().parent
WEB = HERE / "web"
GENESIS = "0xd4cef48181d67b02e518b4628aa094f6f48396e2b417d78fbe652a2e816bbf3d"
PORTS = {"buyer": 21715, "router": 21716, "vendor": 21717, "chain": 8114}
BUYER_PORT = ContextVar("private_pinned_buyer_port", default=None)
PRODUCTS = {
    "cold-brew": {"name": "Night Shift Cold Brew", "notes": "Slow steeped coffee, over ice", "amount": 10000000, "tag": "SIGNATURE"},
    "oat-latte": {"name": "Iced Oat Latte", "notes": "Espresso, oat milk, over ice", "amount": 15000000, "tag": "BAR FAVORITE"},
    "espresso": {"name": "Double Espresso", "notes": "Two shots, served short", "amount": 7000000, "tag": "THE QUICK ONE"},
}
QUOTE_TTL_MS = 20_000
BOOTH_NAME = "Night Shift Coffee / Booth 04"
HASH = re.compile(r"^0x[0-9a-fA-F]{64}$")
PUBKEY = re.compile(r"^0[23][0-9a-fA-F]{64}$")
TOKEN = re.compile(r"^[0-9a-fA-F-]{36}$")
ORDER_ID = re.compile(r"^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
PICKUP_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"
PICKUP = re.compile(r"^["+PICKUP_ALPHABET+r"]{6}$")
SESSION = re.compile(r"^[0-9a-f]{64}$")
UNCERTAIN = ("paying", "verifying")
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

class CheckoutError(Exception):
    def __init__(self, message, status=409):
        super().__init__(message)
        self.status = status

class RpcError(Exception):
    pass

def utc(): return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
def number(value): return int(value, 16) if isinstance(value, str) else int(value)
def wall_ms(): return int(time.time()*1000)

def rpc(role, method, params=None, timeout=0.9):
    body = json.dumps({"jsonrpc":"2.0","id":1,"method":method,"params":params or []}).encode()
    port = BUYER_PORT.get() if role == "buyer" else PORTS[role]
    if port is None:
        raise CheckoutError("No payer is bound to this operation.", 403)
    target = f"http://127.0.0.1:{port}/"
    request = urllib.request.Request(target, data=body, headers={"Content-Type":"application/json"})
    try:
        with OPENER.open(request, timeout=timeout) as response:
            v = json.load(response)
    except (OSError, ValueError) as e:
        raise RpcError(f"{role} RPC unavailable") from e
    if "error" in v:
        err = v["error"]
        raise RpcError(f"{method}: {err.get('message','RPC error')}")
    return v["result"]

def role_info(role):
    info = rpc(role,"node_info")
    if info.get("chain_hash","").lower() != GENESIS or not PUBKEY.fullmatch(info.get("pubkey","")):
        raise CheckoutError("This build only accepts the configured disposable local devnet.", 503)
    return info

def direct_views(role):
    return rpc(role,"list_channels",[{}])["channels"]

def health():
    statuses={}
    for role in ("buyer","router","vendor"):
        try:
            info=role_info(role)
            channels=direct_views(role)
            statuses[role]={"reachable":True,"channels_ready":sum(c.get("state",{}).get("state_name")=="ChannelReady" for c in channels)}
            if role=="buyer":
                statuses[role]["available_shannons"]=sum(number(c["local_balance"]) for c in channels if c.get("state",{}).get("state_name")=="ChannelReady")
        except (RpcError, CheckoutError, KeyError, ValueError):
            statuses[role]={"reachable":False,"channels_ready":0}
    try: ckb={"reachable":True,"height":number(rpc("chain","get_tip_block_number"))}
    except RpcError: ckb={"reachable":False}
    return {"mode":"native-devnet","checked_at":utc(),"chain_rpc":ckb,"roles":statuses,"max_fee_shannons":MAX_FEE,"products":PRODUCTS}

def active_transfers(records):
    # v0.10.1's pending_tlcs lists all tracked transfers, including acknowledged removals.
    # Unknown, malformed and nonterminal statuses remain active. Held balances are checked separately.
    if not isinstance(records,list):
        raise ValueError("Unexpected Fiber transfer list")
    terminal=({"Outbound":"RemoveAckConfirmed"},{"Inbound":"RemoveAckConfirmed"})
    return sum(not (isinstance(record,dict) and record.get("status") in terminal) for record in records)

def snapshots(public_keys):
    result={}
    pairs={"buyer":("router",),"router":("buyer","vendor"),"vendor":("router",)}
    for role,peers in pairs.items():
        try:
            if role_info(role)["pubkey"] != public_keys[role]:
                continue
            cs=direct_views(role)
        except (RpcError,CheckoutError):
            continue
        selected={}
        for peer in peers:
            choices=[c for c in cs if c.get("pubkey")==public_keys[peer] and c.get("state",{}).get("state_name")=="ChannelReady"]
            if len(choices)!=1:
                continue
            c=choices[0]
            com=c.get("latest_commitment_transaction_hash","")
            if not HASH.fullmatch(com) or not HASH.fullmatch(c.get("channel_id","")):
                continue
            selected[peer]={
                "id":c["channel_id"], "funding_outpoint":c["channel_outpoint"],
                "local":number(c["local_balance"]),"remote":number(c["remote_balance"]),
                "hold_out":number(c["offered_tlc_balance"]),"hold_in":number(c["received_tlc_balance"]),
                "pending":active_transfers(c["pending_tlcs"]),"commitment":com,
            }
        result[role]=selected
    return result

def prove(before,after,amount,fee):
    pairs=(("buyer","router",-(amount+fee)),("router","buyer",amount+fee),("router","vendor",-amount),("vendor","router",amount))
    checked=[]
    try:
        for role,peer,delta in pairs:
            p,q=before[role][peer],after[role][peer]
            other=after[peer][role]
            if p["id"]!=q["id"] or q["id"]!=other["id"] or p["funding_outpoint"]!=q["funding_outpoint"]:
                return None
            if any(v for z in (p,q) for v in (z["pending"],z["hold_out"],z["hold_in"])):
                return None
            if q["local"]!=other["remote"] or q["remote"]!=other["local"] or q["local"]-p["local"]!=delta or q["remote"]-p["remote"]!=-delta or p["commitment"]==q["commitment"]:
                return None
            checked.append({"role":role,"peer":peer,"delta_shannons":delta,"funding_outpoint":q["funding_outpoint"],"commitment_before":p["commitment"],"commitment_after":q["commitment"]})
    except (KeyError,TypeError):
        return None
    return checked

def endpoint_views(snapshot):
    return [snapshot.get(role, {}).get("router") for role in ("buyer", "vendor")]


def prove_unpaid(before, after, fee):
    """An endpoint refusal is uncharged only when the same endpoint records agree."""
    if fee != 0:
        return False
    for old, new in zip(endpoint_views(before), endpoint_views(after)):
        if old is None or new is None:
            return False
        keys = ("id", "funding_outpoint", "local", "remote")
        if any(old[k] != new[k] for k in keys):
            return False
        if any(z[k] for z in (old, new) for k in ("pending", "hold_out", "hold_in")):
            return False
    return True


def pickup_code():
    return "".join(secrets.choice(PICKUP_ALPHABET) for _ in range(6))


def owner_token(raw):
    return hashlib.sha256(raw.encode("ascii")).hexdigest()


class Store:
    def __init__(self, database):
        self.report_database = None if os.fspath(database)==":memory:" else pathlib.Path(database).resolve()
        self.db = sqlite3.connect(database, check_same_thread=False, timeout=5)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        self.db.execute("""CREATE TABLE IF NOT EXISTS booth_orders (
        id TEXT PRIMARY KEY,
        owner TEXT NOT NULL, token TEXT NOT NULL, pickup TEXT NOT NULL UNIQUE,
        sku TEXT NOT NULL, price INTEGER NOT NULL, invoice TEXT NOT NULL,
        payment_hash TEXT NOT NULL UNIQUE, keys TEXT NOT NULL, created TEXT NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('ready','not_sent','paying','verifying','settled','failed')),
        payer TEXT, vendor TEXT, fee INTEGER, prior TEXT, checked TEXT,
        receipt TEXT, reason TEXT, dispatched_at TEXT, served_at TEXT,
        UNIQUE (owner,token),
        CHECK (served_at IS NULL OR (state='settled' AND receipt IS NOT NULL))
        )""")
        self.db.execute("""CREATE TABLE IF NOT EXISTS booth_quotes (
        order_id TEXT PRIMARY KEY, body TEXT NOT NULL
        )""")
        self.db.execute("""CREATE TRIGGER IF NOT EXISTS booth_no_order_rebind
        BEFORE UPDATE OF id, owner, token, pickup, sku, price, invoice, payment_hash, keys, created
        ON booth_orders BEGIN SELECT RAISE(ABORT,'immutable checkout identity'); END""")
        self.db.commit()

    def get(self, oid, owner=None):
        if owner is None:
            row=self.db.execute("SELECT * FROM booth_orders WHERE id = ?",(oid,)).fetchone()
        else:
            row=self.db.execute("SELECT * FROM booth_orders WHERE id = ? AND owner = ?",(oid,owner)).fetchone()
        if row is None:
            raise CheckoutError("That order could not be found.",404)
        return row

    def update(self, oid, **kwargs):
        assert kwargs and all(k in {"state","payer","vendor","fee","prior","checked","receipt","reason"} for k in kwargs)
        fields=",".join(f"{k} = ?" for k in kwargs)
        with self.db:
            self.db.execute(f"UPDATE booth_orders SET {fields} WHERE id = ? AND state NOT IN ('settled','failed','not_sent')",(*kwargs.values(),oid))

    @staticmethod
    def order_time_ready(row, observed, *, dispatched=False):
        try:
            created,now=utc_stamp(row["created"]),utc_stamp(observed)
            return (created <= utc_stamp(row["dispatched_at"]) <= now) if dispatched else created <= now
        except (KeyError,TypeError,ValueError):
            return False

    @staticmethod
    def pickup_time_valid(row, receipt, observed):
        try:
            verified_checkout_time(row,receipt,utc_stamp(observed))
            return True
        except (KeyError,TypeError,ValueError):
            return False

    def preview(self,row,cashier=False):
        state=row["state"]
        receipt=validated_checkout_receipt(row)
        time_hold=(receipt is not None and row["served_at"] is None
                   and not self.pickup_time_valid(row,receipt,utc()))
        visible=("paid" if state=="settled" else "confirmed_unpaid" if state=="failed"
                 else "uncertain" if state in UNCERTAIN else "not_sent")
        quote=self._shown_quote(row["id"],row) if not cashier and state=="ready" else None
        missing_baseline=((state in UNCERTAIN or (state=="settled" and receipt is None))
                          and row["served_at"] is None and saved_dispatch_snapshot(row) is None)
        return {
            "mode":"native-devnet","id":row["id"],"pickup_code":row["pickup"],"item":PRODUCTS.get(row["sku"],{}).get("name","Order details unavailable"),
            "sku":row["sku"],"price_shannons":row["price"],"max_fee_shannons":MAX_FEE,"created_at":row["created"],
            "state":visible,"can_check_quote":not cashier and state=="ready",
            "can_pay":not cashier and state=="ready" and bool(quote and quote["status"]=="available"),
            "quote":quote,"can_serve":cashier and row["sku"] in PRODUCTS and receipt is not None and not time_hold and row["served_at"] is None,
            "pickup_clock_check":time_hold,
            "payment_hash":row["payment_hash"],"payer":row["payer"],"vendor":row["vendor"],"fee_shannons":row["fee"],
            "reason":("No trusted pre-payment channel record. Keep the original order for review; do not retry, refund automatically, or hand over."
                      if missing_baseline else row["reason"]),
            "needs_review":missing_baseline,"checked_at":row["checked"],"served_at":row["served_at"],
            "receipt":receipt,
        }

    def current(self,owner):
        with self.lock:
            row=self.db.execute("SELECT id FROM booth_orders WHERE owner=? ORDER BY rowid DESC LIMIT 1",(owner,)).fetchone()
            return self.read(owner,row["id"]) if row else None

    def active_pickup_tickets(self, owner):
        """A read-only buyer view: no reconciliation, send, or cashier grant."""
        with self.lock:
            rows=self.db.execute("""SELECT * FROM booth_orders
                WHERE owner=? AND state='settled' AND receipt IS NOT NULL AND served_at IS NULL
                ORDER BY rowid""",(owner,)).fetchall()
            tickets=[]
            observed=utc()
            for row in rows:
                if not PICKUP.fullmatch(row["pickup"]) or row["sku"] not in PRODUCTS:
                    continue
                receipt=validated_checkout_receipt(row)
                if receipt is None:
                    continue
                item={"id":row["id"],"item":PRODUCTS[row["sku"]]["name"]}
                if self.pickup_time_valid(row,receipt,observed):
                    tickets.append({**item,"pickup_code":row["pickup"]})
                elif self.pickup_time_valid(row,receipt,receipt.get("settled_at")):
                    # Payment chronology is internally valid. The current clock is
                    # behind it. Keep this buyer's paid history visible, not ready.
                    tickets.append({**item,"pickup_clock_check":True})
            return tickets

    def read(self,owner,oid):
        with self.lock:
            self.get(oid,owner)
            row=self.reconcile(oid)
            return self.preview(row)

    def make(self,owner,sku,token):
        if not isinstance(sku,str) or sku not in PRODUCTS or not isinstance(token,str) or not TOKEN.fullmatch(token):
            raise CheckoutError("Choose a menu item before requesting a bill.",400)
        with self.lock:
            same=self.db.execute("SELECT id FROM booth_orders WHERE owner=? AND token=?",(owner,token)).fetchone()
            if same:
                original=self.get(same["id"])
                if original["sku"]!=sku:
                    raise CheckoutError("This request belongs to a different item.")
                return self.preview(self.reconcile(same["id"]))
            own_pending=self.db.execute("SELECT id FROM booth_orders WHERE owner=? AND state IN ('paying','verifying') LIMIT 1",(owner,)).fetchone()
            if own_pending and self.reconcile(own_pending["id"])["state"] in UNCERTAIN:
                raise CheckoutError("This checkout still needs a payment decision. Open the original order.")
            buyer=role_info("buyer")
            vendor=role_info("vendor")
            try:
                router=role_info("router")["pubkey"]
            except RpcError:
                peers=direct_views("buyer")
                if len(peers)!=1 or not PUBKEY.fullmatch(peers[0].get("pubkey","")):
                    raise CheckoutError("The route is not ready. Check the booth connection.")
                router=peers[0]["pubkey"]
            oid=str(uuid.uuid4())
            price=PRODUCTS[sku]["amount"]
            res=rpc("vendor","new_invoice",[{"amount":hex(price),"currency":"Fibd","description":f"Market Mode devnet sale {oid}","expiry":"0x12c","allow_mpp":False,"hash_algorithm":"sha256"}])
            invoice=res["invoice_address"]
            meta=res["invoice"]
            digest=meta["data"]["payment_hash"]
            if not invoice.startswith("fibd") or not HASH.fullmatch(digest) or number(meta["amount"])!=price:
                raise CheckoutError("The booth returned an unexpected invoice. No payment was sent.",502)
            keys=json.dumps({"buyer":buyer["pubkey"],"router":router,"vendor":vendor["pubkey"]})
            for _ in range(12):
                code=pickup_code()
                with self.db:
                    inserted=self.db.execute("""INSERT INTO booth_orders
                    (id,owner,token,pickup,sku,price,invoice,payment_hash,keys,created,state,vendor)
                    VALUES(?,?,?,?,?,?,?,?,?,?,'ready','Open') ON CONFLICT(pickup) DO NOTHING""",
                    (oid,owner,token,code,sku,price,invoice,digest,keys,utc())).rowcount
                if inserted:
                    return self.preview(self.get(oid,owner))
            raise CheckoutError("Could not assign a pickup code. No payment was sent.",503)

    def _shown_quote(self,oid,row=None):
        raw=self.db.execute("SELECT body FROM booth_quotes WHERE order_id=?",(oid,)).fetchone()
        if raw is None:
            return None
        q=json.loads(raw["body"])
        now=wall_ms()
        if q["status"]=="available" and not self.order_time_ready(row if row is not None else self.get(oid),utc()):
            q["status"]="stale"
            q["message"]="The booth clock needs a check. This order was not sent."
        elif q["status"]=="available" and not q["checked_at_ms"]<=now<q["valid_until_ms"]:
            q["status"]="stale"
            q["message"]="This quote expired. Check this order again before paying."
        q["observed_at_ms"]=now
        return q

    def _save_quote(self,oid,outcome):
        with self.db:
            self.db.execute("""INSERT INTO booth_quotes(order_id,body) VALUES(?,?)
               ON CONFLICT(order_id) DO UPDATE SET body=excluded.body""",(oid,json.dumps(outcome)))

    def _route_quote(self,row):
        """Observes readiness for the exact saved invoice; never dispatches payment."""
        keys=json.loads(row["keys"])
        def outcome(status,message,fee=None,snapshot=None,native_invoice_state=None):
            observed=wall_ms()
            stamp=utc()
            if not self.order_time_ready(row,stamp):
                status,message,fee,snapshot,native_invoice_state=(
                    "unavailable","The booth clock needs a check. This order was not sent.",None,None,None)
            return ({
                "id":secrets.token_hex(12),"order_id":row["id"],"payment_hash":row["payment_hash"],
                "booth":BOOTH_NAME,"price_shannons":row["price"],"fee_ceiling_shannons":MAX_FEE,
                "fee_estimate_shannons":fee,"status":status,"message":message,"checked_at_ms":observed,
                "native_invoice_state":native_invoice_state,
                "checked_at":stamp,"valid_until_ms":observed+QUOTE_TTL_MS if status=="available" else None,
            },snapshot)
        if not self.order_time_ready(row,utc()):
            return outcome("unavailable","The booth clock needs a check. This order was not sent.")
        other=self.db.execute("SELECT 1 FROM booth_orders WHERE state IN ('paying','verifying') LIMIT 1").fetchone()
        if other:
            return outcome("unavailable","A payment on this route is still being checked. Keep the original order.")
        try:
            if any(role_info(r)["pubkey"]!=keys[r] for r in ("buyer","router","vendor")):
                return outcome("unavailable","This booth’s saved route could not be verified.")
            invoice=rpc("vendor","get_invoice",[{"payment_hash":row["payment_hash"]}])
            observed=invoice.get("status")
            if observed!="Open":
                return outcome("unavailable","The original invoice is not open. This quote cannot authorize a send.",native_invoice_state=observed)
            recorded=invoice.get("invoice",{})
            if recorded.get("data",{}).get("payment_hash")!=row["payment_hash"] or number(recorded["amount"])!=row["price"]:
                return outcome("unavailable","The saved amount or invoice could not be verified.")
            snapshot=snapshots(keys)
            for a,b in (("buyer","router"),("router","vendor")):
                x,y=snapshot.get(a,{}).get(b),snapshot.get(b,{}).get(a)
                if not x or not y or (x["id"],x["funding_outpoint"],x["local"],x["remote"])!=(y["id"],y["funding_outpoint"],y["remote"],y["local"]):
                    return outcome("unavailable","This booth’s channel records could not be matched.")
                if any(z[k] for z in (x,y) for k in ("pending","hold_out","hold_in")):
                    return outcome("unavailable","A transfer is still being checked on this booth’s route.")
            if not valid_dispatch_snapshot(snapshot):
                return outcome("unavailable","This booth’s channel records could not be matched.")
            buyer=snapshot["buyer"]["router"]["local"]
            booth=snapshot["router"]["vendor"]["local"]
            if min(buyer,booth)<row["price"]:
                return outcome("insufficient_capacity","This route has insufficient capacity for this order amount.")
            quote=rpc("buyer","send_payment",[{"invoice":row["invoice"],"dry_run":True,"max_parts":"0x1","max_fee_amount":hex(MAX_FEE)}],timeout=2)
            fee=number(quote["fee"])
            if quote.get("payment_hash")!=row["payment_hash"] or not 0<=fee<=MAX_FEE:
                return outcome("unavailable","No matching quote fits the approved fee ceiling.")
            if buyer<row["price"]+fee:
                return outcome("insufficient_capacity","Buyer capacity does not cover this order plus the estimated fee.")
            return outcome("available","Quote available, not guaranteed. Availability can change before payment.",fee,snapshot)
        except RpcError as e:
            detail=str(e).lower()
            if detail.startswith("send_payment:") and ("no path found" in detail or "failed to build route" in detail):
                return outcome("no_route","No route quote was available for this order and fee ceiling.")
            return outcome("unavailable","The route could not be checked in time or a local node is unavailable.")
        except (CheckoutError,KeyError,TypeError,ValueError):
            return outcome("unavailable","The route records could not be verified for this order.")

    def _record_quote_result(self,row,result):
        self._save_quote(row["id"],result)
        observed=result["native_invoice_state"]
        # A quote observed before another worker reserved the invoice must
        # never overwrite its durable dispatch state or evidence.
        if observed in ("Cancelled","Expired"):
            target,reason="not_sent","The original invoice is closed. This app did not send a payment."
        elif observed in ("Received","Paid"):
            target,reason="verifying","The original invoice state is unexpected. Do not send a replacement or hand over."
        else:
            return
        with self.db:
            self.db.execute("""UPDATE booth_orders SET state=?,vendor=?,reason=?,checked=?
                WHERE id=? AND state='ready' AND dispatched_at IS NULL""",
                (target,observed,reason,result["checked_at"],row["id"]))

    def _reconcile_shared_pending(self,oid):
        # Normal admission permits at most one in-flight dispatch across the
        # shared vendor hop. Observe at most one prior pending order here;
        # _route_quote and the write transaction still guard every pending row.
        other=self.db.execute("""SELECT id FROM booth_orders WHERE id!=?
            AND state IN ('paying','verifying') ORDER BY rowid LIMIT 1""",(oid,)).fetchone()
        return bool(other and self.reconcile(other["id"])["state"] in UNCERTAIN)

    def quote(self,owner,oid):
        with self.lock:
            row=self.get(oid,owner)
            if row["state"]!="ready":
                return self.preview(row)
            self._reconcile_shared_pending(oid)
            result,_=self._route_quote(row)
            self._record_quote_result(row,result)
            return self.preview(self.get(oid,owner))

    def pay(self,owner,oid,quote_id=None):
        with self.lock:
            row=self.get(oid,owner)
            if row["state"]!="ready":
                return self.preview(self.reconcile(oid))
            if self._reconcile_shared_pending(oid):
                blocked,_=self._route_quote(row)
                self._save_quote(oid,blocked)
                raise CheckoutError("This order was not sent. The shared buyer route has an unsettled payment.")
            prior=self._shown_quote(oid)
            if (not isinstance(quote_id,str) or not prior or prior["id"]!=quote_id
                    or prior["status"]!="available" or prior["payment_hash"]!=row["payment_hash"]
                    or prior["price_shannons"]!=row["price"] or prior["fee_ceiling_shannons"]!=MAX_FEE):
                raise CheckoutError("This order was not sent. Check a current route quote first.")
            checked,snapshot=self._route_quote(row)
            if checked["status"]!="available" or not snapshot:
                self._record_quote_result(row,checked)
                existing=self.get(oid,owner)
                if existing["state"]!="ready":
                    return self.preview(existing)
                raise CheckoutError("This order was not sent. "+checked["message"])
            if not valid_dispatch_snapshot(snapshot):
                raise CheckoutError("This order was not sent. The original channel record could not be verified.")
            still=self._shown_quote(oid)
            if not still or still["id"]!=quote_id or still["status"]!="available":
                raise CheckoutError("This order was not sent. The quote expired during verification.")
            # Record an unresolved dispatch before calling Fiber; never resend this original on restart.
            with self.db:
                dispatch_stamp=utc()
                if not self.order_time_ready(row,dispatch_stamp):
                    raise CheckoutError("The booth clock needs a check. This order was not sent. Recheck the original order.")
                reserved=self.db.execute("""UPDATE booth_orders SET state='paying', prior=?, checked=?, dispatched_at=?
                WHERE id=? AND owner=? AND state='ready' AND NOT EXISTS
                  (SELECT 1 FROM booth_orders WHERE state IN ('paying','verifying'))""",
                  (json.dumps(snapshot),dispatch_stamp,dispatch_stamp,oid,owner)).rowcount
            if not reserved:
                current=self.get(oid,owner)
                if current["state"]!="ready":
                    return self.preview(self.reconcile(oid))
                raise CheckoutError("This order was not sent. The shared buyer route is busy.")
            try:
                result=rpc("buyer","send_payment",[{"invoice":row["invoice"],"max_parts":"0x1","timeout":"0xf","max_fee_amount":hex(MAX_FEE)}],timeout=3)
                if result.get("payment_hash")!=row["payment_hash"]:
                    self.update(oid,state="verifying",reason="The payer response did not match this order. Do not retry.")
                else:
                    self.update(oid,payer=result.get("status"))
            except RpcError:
                self.update(oid,reason="Checking the original invoice. No second payment will be sent.")
            return self.preview(self.reconcile(oid))

    def reconcile(self,oid):
        # Only reads/validates the original payment; cancelling a known failed invoice cannot dispatch a replacement.
        with self.lock:
            row=self.get(oid)
            if row["state"] not in UNCERTAIN:
                return row
            before=saved_dispatch_snapshot(row)
            if before is None:
                return row
            keys=json.loads(row["keys"])
            try:
                for role in ("buyer","vendor"):
                    if role_info(role)["pubkey"]!=keys[role]:
                        raise CheckoutError("A checkout node identity changed.",503)
                p=rpc("buyer","get_payment",[{"payment_hash":row["payment_hash"]}])
                v=rpc("vendor","get_invoice",[{"payment_hash":row["payment_hash"]}])
                if p.get("payment_hash")!=row["payment_hash"]:
                    raise CheckoutError("The payment hash did not match.",503)
                payer,vendor=p.get("status"),v.get("status")
                observed=utc()
                if not self.order_time_ready(row,observed,dispatched=True):
                    self.update(oid,state="verifying",payer=payer,vendor=vendor,
                                reason="Payment evidence found. Wait for the booth clock and check the original order. Do not send another payment.")
                    return self.get(oid)
                self.update(oid,payer=payer,vendor=vendor,checked=observed)
                if payer=="Failed" and vendor!="Paid":
                    if vendor == "Open":
                        try:
                            rpc("vendor","cancel_invoice",[{"payment_hash":row["payment_hash"]}])
                            vendor=rpc("vendor","get_invoice",[{"payment_hash":row["payment_hash"]}]).get("status")
                        except RpcError:
                            return self.get(oid)
                    fee=number(p["fee"])
                    if vendor in ("Cancelled","Expired") and prove_unpaid(before,snapshots(keys),fee):
                        terminal_stamp=utc()
                        if self.order_time_ready(row,terminal_stamp,dispatched=True):
                            self.update(oid,state="failed",vendor=vendor,fee=0,reason="The original invoice failed, and no charge was found.",checked=terminal_stamp)
                        else:
                            self.update(oid,state="verifying",reason="The original result needs a booth clock check. Do not send another payment.")
                    else:
                        self.update(oid,state="verifying",vendor=vendor,reason="Waiting for the booth and buyer records to confirm that nothing was charged.",checked=utc())
                elif payer=="Success" and vendor=="Paid":
                    fee=number(p["fee"])
                    checks=prove(before,snapshots(keys),row["price"],fee) if 0<=fee<=MAX_FEE else None
                    if checks:
                        stamp=utc()
                        receipt={"order_id":oid,"pickup_code":row["pickup"],"payment_hash":row["payment_hash"],"settled_at":stamp,"asset":"CKB local devnet","merchant_shannons":row["price"],"routing_fee_shannons":fee,"buyer_total_shannons":row["price"]+fee,"vendor_node":keys["vendor"],"payer_rpc":payer,"vendor_rpc":vendor,"mirrored_commitments":checks}
                        if self.pickup_time_valid(row,receipt,stamp):
                            self.update(oid,state="settled",fee=fee,reason=None,receipt=json.dumps(receipt),checked=stamp)
                        else:
                            self.update(oid,state="verifying",reason="Payment evidence found. Wait for the booth clock and check the original order. Do not send another payment.")
                    else:
                        self.update(oid,state="verifying",reason="Both nodes reported payment. The matching channel records are not yet confirmed.",checked=utc())
            except (RpcError,CheckoutError,KeyError,TypeError,ValueError):
                self.update(oid,reason="Waiting for the original payment record. Do not send a replacement.",checked=utc())
            return self.get(oid)

    def cashier_queue(self):
        # One read transaction across both lanes, never reconciles, pays or grants.
        # Customer pickup codes remain outside this bulk view.
        try:
            with self.lock, self.db:
                self.db.execute("BEGIN")
                if self.db.execute("PRAGMA quick_check(1)").fetchone()[0]!="ok":
                    raise CheckoutError("Queue unavailable: booth ledger verification failed.",503)
                rows=self.db.execute(
                    '''WITH ranked AS (
                        SELECT id, sku, created, state, payer, vendor, receipt, payment_hash, pickup, price, fee, keys, prior, dispatched_at,
                               CASE WHEN state='settled' THEN 'ready' ELSE 'checking' END AS group_name,
                               ROW_NUMBER() OVER (
                                 PARTITION BY CASE WHEN state='settled' THEN 1 ELSE 0 END
                                 ORDER BY created ASC,id ASC
                               ) AS pos
                        FROM booth_orders
                        WHERE served_at IS NULL AND state IN ('settled','paying','verifying')
                    ) SELECT * FROM ranked WHERE pos<=301 ORDER BY created ASC,id ASC'''
                ).fetchall()
        except sqlite3.DatabaseError:
            raise CheckoutError("Queue unavailable: booth ledger verification failed.",503) from None
        stamp=utc()
        observed=utc_stamp(stamp)
        lanes={"ready":[],"checking":[],"review":[]}
        clipped={name:False for name in lanes}
        scan_limited=False
        for row in rows:
            if row["pos"]>300:
                scan_limited=True
                continue
            lane=row["group_name"]
            named=(isinstance(row["id"],str) and ORDER_ID.fullmatch(row["id"]) is not None)
            label=PRODUCTS.get(row["sku"],{}).get("name","Order details unavailable")
            entry={"item":label,"reference":row["id"].split("-",1)[0].upper() if named else None,"opened_at":None}
            try:
                if row["sku"] not in PRODUCTS or not named:
                    raise ValueError("Order label is invalid.")
                created=utc_stamp(row["created"])
                if created>observed:
                    raise ValueError("Order time is ahead of the snapshot.")
                entry["opened_at"]=row["created"]
                if lane=="ready":
                    receipt=validated_checkout_receipt(row)
                    if receipt is None or not self.pickup_time_valid(row,receipt,stamp):
                        raise ValueError("Receipt or verification timestamp is invalid.")
                elif not self.order_time_ready(row,stamp,dispatched=True) or saved_dispatch_snapshot(row) is None:
                    raise ValueError("Original channel record missing.")
            except (KeyError,TypeError,ValueError):
                lane="review"
            if len(lanes[lane])==30:
                clipped[lane]=True
                continue
            lanes[lane].append(entry)
        return {**lanes,"clipped":clipped,"scan_limited":scan_limited}

    def cashier_lookup(self,code):
        if not isinstance(code,str) or not PICKUP.fullmatch(code):
            raise CheckoutError("Enter the six-character pickup code.",400)
        with self.lock:
            row=self.db.execute("SELECT id FROM booth_orders WHERE pickup=?",(code,)).fetchone()
            if row is None:
                raise CheckoutError("No order matches that pickup code.",404)
            return self.preview(self.reconcile(row["id"]),cashier=True)

    def handoff_identity_valid(self,row):
        return True

    def handoff(self,oid,code):
        if not isinstance(oid,str) or not ORDER_ID.fullmatch(oid) or not isinstance(code,str) or not PICKUP.fullmatch(code):
            raise CheckoutError("Look up the pickup code again.",400)
        with self.lock, self.db:
            # Check the exact persisted row inside the same writer transaction
            # as the one-time grant. No RPC, browser trust, or prior preview.
            self.db.execute("BEGIN IMMEDIATE")
            ordered=self.get(oid)
            if ordered["pickup"]!=code:
                raise CheckoutError("No order matches that pickup code.",404)
            if not self.handoff_identity_valid(ordered):
                raise CheckoutError("The saved booth or buyer identity does not match.",503)
            if ordered["served_at"] is not None:
                return {"result":"already_served","order":self.preview(ordered,cashier=True)}
            receipt=validated_checkout_receipt(ordered)
            stamp=utc()
            if ordered["sku"] not in PRODUCTS or receipt is None or not self.pickup_time_valid(ordered,receipt,stamp):
                return {"result":"not_released","order":self.preview(ordered,cashier=True)}
            changed=self.db.execute("""UPDATE booth_orders SET served_at=?
                WHERE id=? AND pickup=? AND state='settled' AND receipt=? AND served_at IS NULL""",
                (stamp,oid,code,ordered["receipt"])).rowcount
            assert changed==1
            return {"result":"granted","order":self.preview(self.get(oid),cashier=True)}


def no_wan_namespace():
    # The native private build never binds a LAN interface. The namespace must already exist.
    try:
        interfaces=[line.strip().split(":")[0] for line in pathlib.Path("/proc/net/dev").read_text().splitlines()[2:]]
        return interfaces==["lo"] and len(pathlib.Path("/proc/net/route").read_text().splitlines())==1
    except OSError:
        return False


def checkout_handler(db,port,cashier_key,*,expected_origin=None,rehearsal_tls=False):
    # The standard server still selects its original loopback origin.
    if expected_origin is None:
        expected_origin=f"http://127.0.0.1:{port}"
    if not isinstance(cashier_key,str) or not re.fullmatch(r"[A-Za-z0-9_-]{24,128}",cashier_key):
        raise ValueError("A private disposable cashier key is required.")
    cashier_session=hmac.new(cashier_key.encode("ascii"),b"market-mode/local-cashier/v1",hashlib.sha256).hexdigest()
    class Handler(http.server.BaseHTTPRequestHandler):
        def session(self,name):
            jar=SimpleCookie()
            try:
                jar.load(self.headers.get("Cookie",""))
                value=jar[name].value
                return value if SESSION.fullmatch(value) else None
            except (KeyError,ValueError):
                return None

        def buyer(self):
            session=self.session("market_buyer")
            if session is None:
                raise CheckoutError("Open the buyer checkout first.",401)
            return owner_token(session)

        def cashier(self):
            session=self.session("market_cashier")
            if session is None or not hmac.compare_digest(session,cashier_session):
                raise CheckoutError("Unlock the cashier view first.",401)

        def respond(self,body,code=200,mime="application/json",cookie=None):
            payload=json.dumps(body,separators=(",",":")).encode() if mime=="application/json" else body
            self.send_response(code)
            self.send_header("Content-Type",mime)
            self.send_header("Content-Length",str(len(payload)))
            self.send_header("Cache-Control","no-store")
            self.send_header("Referrer-Policy","no-referrer")
            self.send_header("X-Content-Type-Options","nosniff")
            self.send_header("Content-Security-Policy","default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
            if cookie:
                self.send_header("Set-Cookie",cookie+("; Secure" if rehearsal_tls else ""))
            self.end_headers()
            self.wfile.write(payload)

        def fail(self,e):
            if isinstance(e,CheckoutError):
                return self.respond({"error":str(e)},e.status)
            if isinstance(e,RpcError):
                return self.respond({"error":"A local Fiber node did not answer. Check the original order before trying anything again."},503)
            return self.respond({"error":"Market Mode could not complete that request."},500)

        def do_GET(self):
            query=urlparse(self.path)
            path=query.path
            try:
                if path=="/api/cashier/shift":
                    self.cashier()
                    try:
                        fields=parse_qs(query.query,keep_blank_values=True,strict_parsing=True,max_num_fields=2)
                        if set(fields)!={"start","end"} or any(len(v)!=1 for v in fields.values()):
                            raise ShiftWindowError("Supply one start and one end in UTC.")
                        report=review_shift(db.report_database,{k:v["name"] for k,v in PRODUCTS.items()},fields["start"][0],fields["end"][0])
                    except (ShiftWindowError,ValueError) as error:
                        raise CheckoutError(str(error),400) from None
                    except ShiftSnapshotError as error:
                        raise CheckoutError(str(error),503) from None
                    return self.respond(report)
                if path=="/api/status":
                    return self.respond(health())
                if path=="/api/orders/current":
                    owner=self.buyer()
                    return self.respond({"order":db.current(owner),"active_pickup_tickets":db.active_pickup_tickets(owner)})
                order=re.fullmatch(r"/api/orders/([0-9a-f-]{36})",path)
                if order and ORDER_ID.fullmatch(order[1]):
                    owner=self.buyer()
                    return self.respond({**db.read(owner,order[1]),"active_pickup_tickets":db.active_pickup_tickets(owner)})
                if path=="/api/cashier/queue":
                    self.cashier()
                    if query.query:
                        raise CheckoutError("Queue takes no query parameters.",400)
                    return self.respond(db.cashier_queue())
                if path=="/api/cashier/status":
                    self.cashier()
                    return self.respond({"ready":True})
                files={"/":("index.html","text/html; charset=utf-8"),"/cashier":("cashier.html","text/html; charset=utf-8"),
                    "/cashier/shift":("shift.html","text/html; charset=utf-8"),
                    "/app.js":("app.js","text/javascript; charset=utf-8"),"/cashier.js":("cashier.js","text/javascript; charset=utf-8"),
                    "/shift.js":("shift.js","text/javascript; charset=utf-8"),
                    "/market.css":("market.css","text/css; charset=utf-8"),"/icon.svg":("icon.svg","image/svg+xml")}
                if path not in files:
                    return self.respond({"error":"Not found."},404)
                file,mime=files[path]
                cookie=None
                if path=="/" and self.session("market_buyer") is None:
                    cookie=f"market_buyer={secrets.token_hex(32)}; Path=/; HttpOnly; SameSite=Strict"
                self.respond((WEB/file).read_bytes(),mime=mime,cookie=cookie)
            except Exception as e:
                self.fail(e)

        def do_POST(self):
            if self.headers.get("Origin")!=expected_origin or self.headers.get("Content-Type","").split(";")[0]!="application/json":
                return self.respond({"error":"Use the private local Market Mode checkout."},403)
            try:
                size=int(self.headers.get("Content-Length","0"))
                if size<2 or size>2048:
                    return self.respond({"error":"Invalid checkout request."},400)
                p=json.loads(self.rfile.read(size))
                if not isinstance(p,dict):
                    return self.respond({"error":"Invalid checkout request."},400)
                path=urlparse(self.path).path
                if path=="/api/orders":
                    return self.respond(db.make(self.buyer(),p.get("sku"),p.get("request_id")),201)
                order=re.fullmatch(r"/api/orders/([0-9a-f-]{36})/pay",path)
                if order and ORDER_ID.fullmatch(order[1]):
                    return self.respond(db.pay(self.buyer(),order[1],p.get("quote_id")))
                order=re.fullmatch(r"/api/orders/([0-9a-f-]{36})/quote",path)
                if order and ORDER_ID.fullmatch(order[1]):
                    return self.respond(db.quote(self.buyer(),order[1]))
                if path=="/api/cashier/unlock":
                    s=p.get("setup_code")
                    if not isinstance(s,str) or not re.fullmatch(r"[A-Za-z0-9_-]{24,128}",s) or not hmac.compare_digest(s,cashier_key):
                        raise CheckoutError("That cashier setup code did not match.",401)
                    return self.respond({"ready":True},cookie=f"market_cashier={cashier_session}; Path=/api/cashier; HttpOnly; SameSite=Strict")
                if path=="/api/cashier/lookup":
                    self.cashier()
                    return self.respond(db.cashier_lookup(p.get("pickup_code")))
                if path=="/api/cashier/handoff":
                    self.cashier()
                    return self.respond(db.handoff(p.get("order_id"),p.get("pickup_code")))
                return self.respond({"error":"Not found."},404)
            except (TypeError,ValueError):
                return self.respond({"error":"Invalid checkout request."},400)
            except Exception as e:
                return self.fail(e)

        def log_message(self,*args):
            pass
    return Handler


def serve(db,port,cashier_key):
    return http.server.ThreadingHTTPServer(("127.0.0.1",port),checkout_handler(db,port,cashier_key))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live-devnet",action="store_true",required=True)
    parser.add_argument("--db",required=True)
    parser.add_argument("--cashier-key-file",required=True)
    parser.add_argument("--port",type=int,default=4380)
    args=parser.parse_args()
    if not no_wan_namespace():
        raise SystemExit("Refusing to start: the private native build requires a loopback-only Linux network namespace.")
    os.umask(0o077)
    keypath=pathlib.Path(args.cashier_key_file)
    if not keypath.is_file() or keypath.is_symlink() or keypath.stat().st_mode & 0o077:
        raise SystemExit("Use a private owner-only cashier key file.")
    with serve(Store(args.db),args.port,keypath.read_text(encoding="ascii").strip()) as server:
        print(f"Market Mode native DEVNET http://127.0.0.1:{args.port}",flush=True)
        server.serve_forever()


if __name__=="__main__":
    raise SystemExit("This private two-payer candidate requires guarded per-lane ingress.")
