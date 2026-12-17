import contextlib,io,json,pathlib,sqlite3,tempfile,unittest
from unittest.mock import patch
from urllib.parse import urlsplit
import market
from multi_payer import Payer,SharedPayerStore,ingress

A="02"+"1"*64
B="03"+"2"*64
C="02"+"3"*64
SA="a"*64
SB="b"*64
UC="c"*64

class Fixture:
    def __init__(self):
        self.calls=[]
        self.nodes={21714:A,21715:B,21716:C,21717:C}

    def open(self,req,timeout):
        port=urlsplit(req.full_url).port
        method=json.loads(req.data)["method"]
        self.calls.append((port,method))
        if method=="node_info":
            body={"chain_hash":market.GENESIS,"pubkey":self.nodes[port]}
        else:
            body={"channels":[]}
        return contextlib.closing(io.BytesIO(json.dumps({"result":body}).encode()))

class PayerBindingTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.path=pathlib.Path(self.temp.name)/"ledger.sqlite"
        self.f=Fixture()
        self.p=patch.object(market,"OPENER",self.f);self.p.start()
        self.profiles={"buyer_a":Payer(21714,A),"buyer_b":Payer(21715,B)}
        self.s=SharedPayerStore(self.path,self.profiles)
        self.s.bind_new(SA,"buyer_a")
        self.s.bind_new(SB,"buyer_b")

    def tearDown(self):
        self.s.db.close()
        self.p.stop()
        self.temp.cleanup()

    def test_unscoped_rpc_rejects_before_socket(self):
        self.f.calls.clear()
        with self.assertRaises(market.CheckoutError) as caught:
            market.rpc("buyer","node_info")
        self.assertEqual(caught.exception.status,403)
        self.assertEqual(self.f.calls,[])

    def test_two_pins_and_nested_context_restore(self):
        self.f.calls.clear()
        with self.s.payer_context(SB):
            self.assertEqual(market.role_info("buyer")["pubkey"],B)
            with self.s.payer_context(SA):
                self.assertEqual(market.role_info("buyer")["pubkey"],A)
            self.assertEqual(market.role_info("buyer")["pubkey"],B)
        self.assertIsNone(market.BUYER_PORT.get())
        self.assertEqual([p for p,_ in self.f.calls], [21715,21715,21714,21714,21715])

    def test_unknown_and_cross_lane_reject_before_rpc(self):
        self.f.calls.clear()
        for owner,slot in ((UC,"buyer_a"),(SA,"buyer_b"),(SB,"buyer_a")):
            with self.assertRaises(market.CheckoutError) as caught:
                with self.s.payer_context(owner,slot): pass
            self.assertEqual(caught.exception.status,403)
        self.assertEqual(self.f.calls,[])

    def test_payer_substitution_fails_no_fallback(self):
        self.f.nodes[21715]=A
        self.f.calls.clear()
        with self.assertRaises(market.CheckoutError) as caught:
            with self.s.payer_context(SB): pass
        self.assertEqual(caught.exception.status,503)
        self.assertEqual(self.f.calls,[(21715,"node_info")])
        self.assertIsNone(market.BUYER_PORT.get())

    def test_rebind_and_sql_mutation_rejected(self):
        with self.assertRaises(market.CheckoutError): self.s.bind_new(SA,"buyer_b")
        with self.assertRaises(sqlite3.IntegrityError): self.s.db.execute("UPDATE booth_payer_bindings SET slot='buyer_b' WHERE owner=?",(SA,))
        with self.assertRaises(sqlite3.IntegrityError): self.s.db.execute("DELETE FROM booth_payer_bindings WHERE owner=?",(SB,))
        self.assertEqual(self.s.pinned(SA),Payer(21714,A))
        self.assertEqual(self.s.pinned(SB),Payer(21715,B))

    def test_busy_ledger_fails_without_fallback_and_can_retry(self):
        contender=sqlite3.connect(self.path)
        self.s.db.execute("PRAGMA busy_timeout=8")
        try:
            contender.execute("BEGIN IMMEDIATE")
            with self.assertRaises(market.CheckoutError) as hit:
                self.s.bind_new(UC,"buyer_b")
            self.assertEqual(hit.exception.status,503)
        finally:
            contender.rollback()
            contender.close()
        with self.assertRaises(market.CheckoutError):
            self.s.pinned(UC)
        self.s.bind_new(UC,"buyer_b")
        self.assertEqual(self.s.pinned(UC).port,21715)

    def test_reopen_keeps_old_bindings(self):
        reopened=SharedPayerStore(self.path,self.profiles)
        try:
            self.assertEqual(reopened.pinned(SA),Payer(21714,A))
            self.assertEqual(reopened.pinned(SB),Payer(21715,B))
        finally: reopened.db.close()

    def test_cashier_and_nested_buyer_reconcile_original_payer(self):
        orderid="00000000-0000-4000-8000-abcdef123456"
        with self.s.db:
            self.s.db.execute("""INSERT INTO booth_orders
                (id,owner,token,pickup,sku,price,invoice,payment_hash,keys,created,state,prior)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (orderid,SB,"fixture","ABCDEF","cold-brew",10000000,"fibd-fixture","0x"+"5"*64,
                json.dumps({"buyer":B,"router":C,"vendor":C}),market.utc(),"verifying","{}"))
        observed=[]
        def reconcile_base(store,oid):
            observed.append(market.BUYER_PORT.get())
            return store.get(oid)
        with patch.object(market.Store,"reconcile",reconcile_base):
            result=self.s.cashier_lookup("ABCDEF")
            self.assertEqual(result["state"],"uncertain")
            self.assertFalse(result["can_serve"])
            with self.s.payer_context(SA):
                self.s.reconcile(orderid)
                self.assertEqual(market.BUYER_PORT.get(),21714)
        self.assertEqual(observed,[21715,21715])
        self.assertIsNone(market.BUYER_PORT.get())

    def test_duplicate_endpoint_config_rejected(self):
        with self.assertRaises(ValueError):
            SharedPayerStore(pathlib.Path(self.temp.name)/"wrong.sqlite",{"buyer_a":Payer(21714,A),"buyer_b":Payer(21714,B)})

    def test_cashier_cannot_be_given_arbitrary_buyer_lane(self):
        with self.assertRaises(ValueError):
            ingress(self.s,"unknown",8443,"test-cashier-key-not-a-secret-private","market-mode-lab.invalid:8443")

    def test_startup_refuses_conflicting_pins_for_existing_ledger(self):
        with self.assertRaises(ValueError):
            SharedPayerStore(self.path,{"buyer_a":Payer(21715,B),"buyer_b":Payer(21714,A)})

    def test_known_buyer_can_read_local_history_when_original_node_is_unavailable(self):
        orderid="00000000-0000-4000-8000-abcdef123456"
        with self.s.db:
            self.s.db.execute("""INSERT INTO booth_orders
                (id,owner,token,pickup,sku,price,invoice,payment_hash,keys,created,state,prior)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (orderid,SB,"fixture","ABCDEF","cold-brew",10000000,"fibd-fixture","0x"+"5"*64,
                 json.dumps({"buyer":B,"router":C,"vendor":C}),market.utc(),"failed",None))
        self.f.calls.clear()
        self.assertEqual(self.s.read(SB,orderid)["state"],"confirmed_unpaid")
        self.assertEqual(self.s.current(SB)["id"],orderid)
        self.assertEqual(self.f.calls,[])

    def test_ingress_requires_exact_loopback_authority_and_port(self):
        key="test-cashier-key-not-a-secret-private"
        self.assertTrue(ingress(self.s,"buyer_a",8443,key,"127.0.0.1:8443"))
        for authority in ("market-mode-lab.invalid:8443","127.0.0.1:8444"):
            with self.assertRaises(ValueError):
                ingress(self.s,"buyer_a",8443,key,authority)


class PickupOnlyTests(unittest.TestCase):
    def test_cold_paid_release_is_single_use_and_checkout_stays_paused(self):
        from concurrent.futures import ThreadPoolExecutor
        import errno
        import test_checkout_unit as checkout
        from multi_payer import CashierRecovery
        paid=checkout.Checkout()
        paid.setUp()
        self.addCleanup(paid.doCleanups)
        original=paid.order()
        paid.store.pay(checkout.BUYER_A,original["id"],paid.quote_key(original))
        row=dict(paid.store.get(original["id"]))
        row["owner"]=SB
        pins=json.loads(row["keys"])
        profiles={"buyer_a":Payer(21714,"03"+"a"*64),"buyer_b":Payer(21715,pins["buyer"])}
        status={"a":"live","b":"live","vendor":"live"}
        calls=[]
        def probe(role):
            port=market.BUYER_PORT.get()
            calls.append((role,port))
            if role=="buyer":
                node="a" if port==21714 else "b"
                if status[node]=="wrong":
                    return {"pubkey":"03"+"e"*64}
                if status[node]=="fault":
                    raise market.RpcError("Invalid RPC response") from ValueError("fixture")
                if status[node]=="offline":
                    raise market.RpcError("RPC transport unreachable") from OSError(errno.ECONNREFUSED,"offline")
                return {"pubkey":profiles["buyer_a" if node=="a" else "buyer_b"].pubkey}
            return {"pubkey":("03"+"e"*64 if status.get(role)=="wrong" else pins[role])}
        path=paid.dbpath.with_name("fresh-shared.db")
        with patch.object(market,"role_info",side_effect=probe):
            shared=SharedPayerStore(path,profiles)
            shared.bind_new(SA,"buyer_a")
            shared.bind_new(SB,"buyer_b")
            with shared.db:
                def write(x):
                    columns=",".join(x)
                    values=",".join("?" for _ in x)
                    shared.db.execute(f"INSERT INTO booth_orders ({columns}) VALUES ({values})",tuple(x.values()))
                write(row)
                other=dict(row,id="00000000-0000-4000-8000-000000000001",pickup="Z9Y8X7",
                           token="00000000-0000-4000-8000-000000000001",state="verifying",receipt=None,
                           payment_hash="0x"+"8"*64)
                write(other)
            shared.db.close()
            def recovery():
                return CashierRecovery(path,profiles,router_key=pins["router"],vendor_key=pins["vendor"])
            status["a"]="offline"
            with self.assertRaises(market.RpcError):
                SharedPayerStore(path,profiles)
            for lane,kind in (("b","wrong"),("b","fault"),("b","offline"),("vendor","wrong")):
                status[lane]=kind
                with self.assertRaises((market.CheckoutError,market.RpcError)):
                    recovery()
                status[lane]="live"
            first,second=recovery(),recovery()
            for view in (first,second):
                self.addCleanup(view.db.close)
            calls.clear()
            self.assertTrue(first.cashier_lookup(row["pickup"])["can_serve"])
            self.assertTrue(first.cashier_lookup(row["pickup"])["checkout_paused"])
            self.assertFalse(first.cashier_lookup(other["pickup"])["can_serve"])
            self.assertEqual(first.handoff(other["id"],other["pickup"])["result"],"not_released")
            for action in (first.make,first.quote,first.pay):
                with self.assertRaises(market.CheckoutError): action(SB,row["id"])
            with self.assertRaises(ValueError):
                ingress(first,"buyer_b",21780,"k"*24,"127.0.0.1:21780")
            with ThreadPoolExecutor(2) as pool:
                attempts=pool.map(lambda v:v.handoff(row["id"],row["pickup"])["result"],(first,second))
                self.assertEqual(sorted(attempts),["already_served","granted"])
            self.assertEqual(calls,[])
            self.assertEqual(paid.rail.sent,1)
            status["a"]="live"
            restored=SharedPayerStore(path,profiles)
            self.addCleanup(restored.db.close)
            self.assertEqual(restored.handoff(row["id"],row["pickup"])["result"],"already_served")
