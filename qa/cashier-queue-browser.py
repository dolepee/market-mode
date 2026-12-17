"""Private loopback Chromium integration of the real cashier HTML and HTTP/store paths."""
import http.server
import os
from pathlib import Path
import sys
import threading
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"app"))
import market as m
import test_checkout_unit as f
from playwright.sync_api import expect, sync_playwright

F=f.Checkout("test_two_shoppers_keep_distinct_codes_even_for_same_item")
F.setUp()
try:
    a=F.order()
    F.store.pay(f.BUYER_A,a["id"],F.quote_key(a))
    F.rail.channel_reads=f.views()
    b=F.store.make(f.BUYER_B,"oat-latte","00000000-0000-4000-8000-abcdef12345a")
    lost=F.store.make(f.BUYER_B,"espresso","00000000-0000-4000-8000-abcdef12345b")
    original=F.quote_key(lost,f.BUYER_B)
    F.rail.by_hash[lost["payment_hash"]]["vendor"]="Expired"
    assert F.store.pay(f.BUYER_B,lost["id"],original)["state"]=="not_sent"
    F.rail.arrive=False
    assert F.store.pay(f.BUYER_B,b["id"],F.quote_key(b,f.BUYER_B))["state"]=="uncertain"
    assert F.rail.sent==2
    key="private-cashier-queue-fixture-12345"
    with http.server.ThreadingHTTPServer(("127.0.0.1",0),http.server.BaseHTTPRequestHandler) as server:
        port=server.server_address[1]
        server.RequestHandlerClass=m.checkout_handler(F.store,port,key)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        base=f"http://127.0.0.1:{port}"
        try:
            with sync_playwright() as pw:
                browser=pw.chromium.launch(executable_path=os.environ["MM_CHROMIUM"],headless=True,args=["--disable-background-networking","--disable-dev-shm-usage","--no-sandbox"])
                ctx=browser.new_context(viewport={"width":390,"height":844})
                request_log=[]
                def restrict(route):
                    if not route.request.url.startswith(base+"/"):
                        return route.abort()
                    request_log.append((route.request.method,route.request.url.removeprefix(base)))
                    return route.continue_()
                ctx.route("**/*",restrict)
                assert ctx.request.get(base+"/api/cashier/queue").status==401
                assert ctx.request.get(base+"/api/cashier/queue",headers={"Cookie":"market_buyer="+"a"*64}).status==401
                pg=ctx.new_page();errors=[];pg.on("pageerror",lambda e:errors.append(str(e)))
                pg.goto(base+"/cashier")
                expect(pg.locator("#cashier-queue")).to_be_hidden()
                pg.locator("#setup-code").fill(key)
                pg.locator("#cashier-unlock button").click()
                ready=pg.locator("#queue-ready");checking=pg.locator("#queue-checking")
                expect(ready).to_contain_text("Night Shift Cold Brew")
                expect(checking).to_contain_text("Iced Oat Latte")
                expect(pg.locator("#cashier-queue")).not_to_contain_text("Double Espresso")
                q=ctx.request.get(base+"/api/cashier/queue")
                assert q.status==200 and q.headers["cache-control"]=="no-store"
                assert ctx.request.get(base+"/api/cashier/queue?order=other").status==400
                assert set(q.json())=={"ready","checking","review","clipped","scan_limited"}
                for row in q.json()["ready"]+q.json()["checking"]:
                    assert set(row)=={"item","reference","opened_at"}
                for row in (a,b,lost):
                    assert row["pickup_code"] not in q.text() and row["id"] not in q.text() and row["payment_hash"] not in q.text()
                pg.reload()
                expect(ready).to_contain_text("Night Shift Cold Brew");expect(checking).to_contain_text("Iced Oat Latte")
                pg.locator("#pickup-input").fill(a["pickup_code"])
                with patch("market.utc",return_value="2000-01-01T00:00:00Z"):
                    pg.locator("#pickup-form button").click()
                    expect(pg.locator("#cashier-order")).to_contain_text("Paid · pickup paused")
                    expect(pg.locator("#cashier-order")).to_contain_text("Do not ask for payment again.")
                    expect(pg.locator("#confirm-handoff")).to_have_count(0)
                pg.locator("#check-original").click()
                expect(pg.locator("#confirm-handoff")).to_be_visible()
                expect(checking).to_contain_text("Iced Oat Latte")
                checking.get_by_role("button").click()
                expect(pg.locator("#pickup-input")).to_be_focused()
                assert not any(method=="POST" and uri.endswith(("/pay","/handoff")) for method,uri in request_log)
                F.rail.channel_reads=f.views(paid=True)
                for role,peer,extra in (
                    ("buyer","router",-5000000),("router","buyer",5000000),
                    ("router","vendor",-5000000),("vendor","router",5000000),
                ):
                    edge=F.rail.channel_reads[role][peer]
                    edge["local"]+=extra;edge["remote"]-=extra
                pg.locator("#pickup-input").fill(b["pickup_code"])
                pg.locator("#pickup-form button").click()
                expect(checking).to_have_text("None");expect(ready).to_contain_text("Iced Oat Latte")
                # One legacy receipt cannot hide a different verified order.
                original_a=F.store.get(a["id"])["receipt"]
                with F.store.lock,F.store.db:
                    F.store.db.execute("UPDATE booth_orders SET receipt=NULL WHERE id=?",(a["id"],))
                pg.locator("#queue-refresh").click()
                expect(pg.locator("#queue-review")).to_contain_text("Night Shift Cold Brew")
                expect(ready).to_contain_text("Iced Oat Latte")
                expect(ready).not_to_contain_text("Night Shift Cold Brew")
                assert a["pickup_code"] not in pg.locator("#cashier-queue").inner_text()
                with F.store.lock,F.store.db:
                    F.store.db.execute("UPDATE booth_orders SET receipt=? WHERE id=?",(original_a,a["id"]))
                handoff=pg.get_by_role("button",name="Confirm handoff",exact=False)
                handoff.click()
                expect(ready).not_to_contain_text("Iced Oat Latte")
                expect(ready).to_contain_text("Night Shift Cold Brew")
                expect(pg.locator("#cashier-message")).to_contain_text("One handoff granted")
                assert F.rail.sent==2
                assert sum(uri=="/api/cashier/handoff" for method,uri in request_log if method=="POST")==1
                assert not errors,errors
                pg.reload();expect(ready).to_contain_text("Night Shift Cold Brew")
                expect(ready).not_to_contain_text("Iced Oat Latte");expect(checking).to_have_text("None")
                assert pg.evaluate("document.documentElement.scrollWidth===window.innerWidth")
                with F.store.lock,F.store.db:
                    F.store.db.execute("UPDATE booth_orders SET receipt=? WHERE id=?",(None,a["id"]))
                assert ctx.request.get(base+"/api/cashier/queue").status==200
                pg.locator("#queue-refresh").click()
                expect(pg.locator("#queue-review")).to_contain_text("Night Shift Cold Brew")
                expect(ready).not_to_contain_text("Night Shift Cold Brew")
                assert F.rail.sent==2
                browser.close()
        finally:
            server.shutdown();thread.join(timeout=3)
    print("PASS: real localhost cashier and Chromium mobile queue; auth, minimal data, three lanes and row isolation, reload, native-mock reconciliation, one existing handoff, no new dispatch, refused excluded.")
finally:
    F.doCleanups()
