
"""Private experimental Booth route binding. No LAN launcher or publication."""
import contextlib
import dataclasses
import hmac
import secrets
import sqlite3
import ssl
from types import MappingProxyType
from urllib.parse import urlsplit
import market

@dataclasses.dataclass(frozen=True)
class Payer:
    port: int
    pubkey: str

class SharedPayerStore(market.Store):
    """One nonmigrated ledger, two pinned payers, and one cashier."""
    def __init__(self, database, payer_slots):
        work=dict(payer_slots)
        if (set(work)!={"buyer_a","buyer_b"} or any(not isinstance(v,Payer)
            or type(v.port) is not int or not 1024<=v.port<=65535
            or v.port in {market.PORTS["chain"],market.PORTS["router"],market.PORTS["vendor"]}
            or not market.PUBKEY.fullmatch(v.pubkey) for v in work.values())
            or len({v.port for v in work.values()})!=2 or len({v.pubkey for v in work.values()})!=2):
            raise ValueError("Use two distinct isolated buyer routes.")
        self.payer_slots=MappingProxyType(work)
        super().__init__(database)
        with self.db:
            self.db.execute("""CREATE TABLE IF NOT EXISTS booth_payer_bindings(
                owner TEXT PRIMARY KEY, slot TEXT NOT NULL CHECK(slot IN ('buyer_a','buyer_b')),
                pubkey TEXT NOT NULL
            )""")
            self.db.execute("""CREATE TRIGGER IF NOT EXISTS booth_no_payer_insert_rebind
                BEFORE INSERT ON booth_payer_bindings
                WHEN EXISTS (SELECT 1 FROM booth_payer_bindings WHERE owner=NEW.owner)
                BEGIN SELECT RAISE(ABORT,'immutable payer binding'); END""")
            self.db.execute("""CREATE TRIGGER IF NOT EXISTS booth_no_payer_update
                BEFORE UPDATE ON booth_payer_bindings BEGIN SELECT RAISE(ABORT,'immutable payer binding'); END""")
            self.db.execute("""CREATE TRIGGER IF NOT EXISTS booth_no_payer_delete
                BEFORE DELETE ON booth_payer_bindings BEGIN SELECT RAISE(ABORT,'immutable payer binding'); END""")
            unmapped=self.db.execute("""SELECT 1 FROM booth_orders o WHERE NOT EXISTS (
                SELECT 1 FROM booth_payer_bindings b WHERE b.owner=o.owner) LIMIT 1""").fetchone()
            if unmapped:
                raise ValueError("Use a fresh private ledger, not prebinding orders.")
            persisted=self.db.execute("SELECT DISTINCT slot,pubkey FROM booth_payer_bindings")
            if any(self.payer_slots[row["slot"]].pubkey!=row["pubkey"] for row in persisted):
                raise ValueError("Existing checkout bindings disagree with the configured pinned payers.")
        for profile in self.payer_slots.values():
            token=market.BUYER_PORT.set(profile.port)
            try:
                if market.role_info("buyer")["pubkey"]!=profile.pubkey:
                    raise market.CheckoutError("A configured buyer node did not match its pinned key.",503)
            finally:
                market.BUYER_PORT.reset(token)

    def bind_new(self, random_owner, expected_slot):
        if not market.SESSION.fullmatch(random_owner) or expected_slot not in self.payer_slots:
            raise market.CheckoutError("This lane does not issue a buyer checkout.",403)
        profile=self.payer_slots[expected_slot]
        try:
            with self.lock, self.db:
                if self.db.execute("SELECT 1 FROM booth_payer_bindings WHERE owner=?",(random_owner,)).fetchone():
                    raise market.CheckoutError("An existing buyer session cannot be rebound.",403)
                self.db.execute("INSERT INTO booth_payer_bindings VALUES(?,?,?)",(random_owner,expected_slot,profile.pubkey))
        except sqlite3.IntegrityError:
            raise market.CheckoutError("An existing buyer session cannot be rebound.",403) from None
        except sqlite3.OperationalError:
            raise market.CheckoutError("The checkout ledger is busy. No checkout was created.",503) from None

    def pinned(self, owner, required_slot=None):
        with self.lock:
            row=self.db.execute("SELECT slot,pubkey FROM booth_payer_bindings WHERE owner=?",(owner,)).fetchone()
        if row is None or (required_slot is not None and row["slot"]!=required_slot):
            raise market.CheckoutError("This session is not bound to this checkout lane.",403)
        selected=self.payer_slots.get(row["slot"])
        if selected is None or not hmac.compare_digest(selected.pubkey,row["pubkey"]):
            raise market.CheckoutError("This checkout lane no longer matches its pinned payer.",503)
        return selected

    @contextlib.contextmanager
    def payer_context(self, owner, required_slot=None):
        profile=self.pinned(owner,required_slot)
        token=market.BUYER_PORT.set(profile.port)
        try:
            if market.role_info("buyer")["pubkey"]!=profile.pubkey:
                raise market.CheckoutError("This checkout lane no longer matches its pinned payer.",503)
            yield
        finally:
            market.BUYER_PORT.reset(token)

    def make(self,owner,sku,reqid):
        with self.payer_context(owner):
            return super().make(owner,sku,reqid)

    def current(self,owner):
        self.pinned(owner)
        return super().current(owner)

    def active_pickup_tickets(self,owner):
        self.pinned(owner)
        return super().active_pickup_tickets(owner)

    def read(self,owner,order):
        self.pinned(owner)
        return super().read(owner,order)

    def quote(self,owner,order):
        with self.payer_context(owner):
            return super().quote(owner,order)

    def pay(self,owner,order,quote_id=None):
        with self.payer_context(owner):
            return super().pay(owner,order,quote_id)

    def reconcile(self,order):
        with self.lock:
            row=self.get(order)
            # Terminal evidence remains accessible even if the original payer is
            # offline; uncertain rows can only reconcile against their pinned keys.
            if row["state"] not in market.UNCERTAIN or not row["prior"]:
                return row
            try:
                with self.payer_context(row["owner"]):
                    return super().reconcile(order)
            except (market.RpcError,market.CheckoutError):
                return row

def ingress(db, slot, port, cashier_key, authority):
    """Loopback-only HTTPS review ingress. A future LAN bridge needs separate admission."""
    if slot not in {*db.payer_slots, "cashier"}:
        raise ValueError("Unknown ingress lane.")
    origin="https://"+authority
    origin_parts=urlsplit(origin)
    if (origin_parts.hostname!="127.0.0.1" or origin_parts.port!=port
        or origin_parts.path or origin_parts.query or origin_parts.fragment or origin_parts.username):
        raise ValueError("Require the exact IPv4 loopback HTTPS listener authority.")
    base=market.checkout_handler(db,port,cashier_key,expected_origin=origin,rehearsal_tls=True)
    fixed_files={"/market.css","/icon.svg"}
    class ScopedBuyer(base):
        def parse_request(self):
            if not super().parse_request():
                return False
            if (self.client_address[0]!="127.0.0.1" or not isinstance(self.request,ssl.SSLSocket)
                or self.headers.get_all("Host")!=[authority] or self.headers.get_all("Transfer-Encoding")):
                self.send_error(403);return False
            if not self.path.startswith("/") or self.path.startswith("//") or self.command not in {"GET","POST"}:
                self.send_error(403);return False
            path=urlsplit(self.path).path
            cashier_path=path in {"/cashier","/cashier/shift","/cashier.js","/shift.js"} or path.startswith("/api/cashier/")
            buyer_path=path in {"/","/app.js","/api/status","/api/orders"} or path.startswith("/api/orders/")
            if path not in fixed_files and not (cashier_path if slot=="cashier" else buyer_path):
                self.send_error(403);return False
            if self.command=="POST" and (self.headers.get_all("Origin")!=[origin]
                or len(self.headers.get_all("Content-Length",[]))!=1
                or len(self.headers.get_all("Content-Type",[]))!=1):
                self.send_error(403);return False
            return True

        def buyer(self):
            owner=super().buyer()
            db.pinned(owner,slot)
            return owner

        def do_GET(self):
            path=urlsplit(self.path).path
            try:
                if path=="/":
                    raw=self.session("market_buyer")
                    cookie=None
                    if raw is None:
                        raw=secrets.token_hex(32)
                        db.bind_new(market.owner_token(raw),slot)
                        cookie=f"market_buyer={raw}; Path=/; HttpOnly; SameSite=Strict"
                    else:
                        self.buyer()
                    return self.respond((market.WEB/"index.html").read_bytes(),mime="text/html; charset=utf-8",cookie=cookie)
                if path=="/api/status":
                    with db.payer_context(self.buyer(),slot):
                        return super().do_GET()
                return super().do_GET()
            except (market.CheckoutError,market.RpcError) as exc:
                return self.fail(exc)
    return ScopedBuyer
