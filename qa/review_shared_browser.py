"""Acceptance for exact single-ledger review app on a disposable loopback namespace."""
import contextlib, http.server, os, pathlib, socket, ssl, subprocess, sys, threading
from playwright.sync_api import sync_playwright, expect
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]/'app'))
import market
from multi_payer import Payer, CashierRecovery, shared_https_checkout

def accept(env):
    assert market.no_wan_namespace()
    own=env['OWN']
    ids=env['ids']
    localport=env['localport']
    g=own/'review-tls'
    g.mkdir(mode=0o700)
    def cmd(*args):
        subprocess.run(args,cwd=g,check=True,capture_output=True,timeout=20)
    cmd('openssl','req','-x509','-newkey','rsa:2048','-nodes','-keyout','ca.key','-out','ca.crt',
        '-days','1','-subj','/CN=Market Mode Disposable Review CA','-addext','basicConstraints=critical,CA:TRUE',
        '-addext','keyUsage=critical,keyCertSign,cRLSign')
    cmd('openssl','req','-newkey','rsa:2048','-nodes','-keyout','leaf.key','-out','leaf.csr','-subj','/CN=127.0.0.1')
    (g/'ext.txt').write_text('subjectAltName=IP:127.0.0.1\nextendedKeyUsage=serverAuth\nbasicConstraints=CA:FALSE\n')
    cmd('openssl','x509','-req','-in','leaf.csr','-CA','ca.crt','-CAkey','ca.key','-CAcreateserial',
        '-out','leaf.crt','-days','1','-extfile','ext.txt')
    for profile in (pathlib.Path.home()/'.pki/nssdb', pathlib.Path(os.environ['XDG_CONFIG_HOME'])/'pki/nssdb'):
        profile.mkdir(parents=True,mode=0o700)
        name='sql:'+str(profile)
        cmd('certutil','-N','-d',name,'--empty-password')
        cmd('certutil','-A','-d',name,'-n','Market Mode Disposable Review CA','-t','C,,','-i',str(g/'ca.crt'))
    context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version=ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(g/'leaf.crt',g/'leaf.key')
    key=env['KEY'].read_text().strip()
    ledger=own/'review-shared-ledger.db'
    ports={'buyer_a':4380,'buyer_b':4381,'cashier':4382}
    roots={name:f'https://127.0.0.1:{port}' for name,port in ports.items()}
    payers={'buyer_a':Payer(localport('buyer'),ids['buyer']),'buyer_b':Payer(localport('buyer_b'),ids['buyer_b'])}
    def serve():
        return shared_https_checkout(ledger,payers,ports,key,context,
                                     router_key=ids["router"],vendor_key=ids["vendor"])
    def balance(role,peer):
        views=env['node'](role,'list_channels',[{}])['channels']
        match=[v for v in views if v.get('pubkey')==ids[peer]]
        assert len(match)==1
        return env['num'](match[0]['local_balance'])
    def buyer(p):
        expect(p.locator('#prepare')).to_be_enabled(timeout=15000)
        p.locator('#prepare').click()
        expect(p.locator('#pickup-code')).to_be_visible(timeout=10000)
    def lookup(desk,code):
        desk.locator('#pickup-input').fill(code)
        desk.get_by_role('button',name='Find order',exact=True).click()
        expect(desk.locator('#matched-code')).to_have_text(code,timeout=10000)
    before={r:balance(r,'router') for r in ('buyer','buyer_b','vendor')}
    errors=[]
    with sync_playwright() as pw:
        browser=pw.chromium.launch(executable_path=os.environ['MM_CHROMIUM'],headless=True,args=['--disable-background-networking','--disable-dev-shm-usage'])
        try:
            profiles=[browser.new_context() for _ in range(3)]
            A,B,desk=[p.new_page() for p in profiles]
            for p in (A,B,desk): p.on('pageerror',lambda e: errors.append(str(e)))
            with serve() as db:
                for page,lane in ((A,'buyer_a'),(B,'buyer_b')):
                    page.goto(roots[lane]+'/',timeout=15000)
                    normal=page.evaluate("async () => {const r=await fetch('/api/status');return {ok:r.ok,data:await r.json()}}")
                    assert normal['ok'] and normal['data']['chain_rpc']['reachable'] is False
                desk.goto(roots['cashier']+'/cashier',timeout=15000)
                desk.locator('#setup-code').fill(key)
                desk.get_by_role('button',name='Unlock cashier').click()
                expect(desk.locator('#pickup-input')).to_be_visible()
                def denied(profile,url):
                    check=profile.new_page()
                    try:
                        return check.goto(url,timeout=10000).status==403
                    finally:
                        check.close()
                assert denied(profiles[0],roots['buyer_b']+'/api/orders/current')
                assert denied(profiles[1],roots['buyer_a']+'/api/orders/current')
                assert denied(profiles[2],roots['cashier']+'/api/orders/current')
                assert denied(profiles[0],roots['buyer_a']+'/api/cashier/status')
                codes=[]; newer=None; recall=[]
                for page,lane in ((A,'buyer_a'),(B,'buyer_b')):
                    buyer(page)
                    page.locator('#quote').click()
                    expect(page.locator('#pay')).to_be_visible(timeout=12000)
                    page.locator('#pay').click()
                    expect(page.locator('.phase-line .chip')).to_have_text('Paid',timeout=25000)
                    code=page.locator('#pickup-code').inner_text().strip()
                    assert code not in codes
                    codes.append(code)
                    if lane=='buyer_a':
                        expect(A.locator('#active-pickup')).to_be_hidden()
                        A.locator('#new-order').click()
                        expect(A.locator('#active-pickup')).to_contain_text(code,timeout=10000)
                        A.locator('[data-sku="oat-latte"]').click()
                        buyer(A)
                        newer=A.locator('#pickup-code').inner_text().strip()
                        assert newer!=code
                        A.reload(timeout=12000)
                        expect(A.locator('#pickup-code')).to_have_text(newer,timeout=12000)
                        expect(A.locator('#buyer-order')).to_contain_text('Order reference')
                        old=A.locator('#active-pickup')
                        expect(old).to_contain_text(code,timeout=12000)
                        expect(old).not_to_contain_text(newer)
                        recall += ['new order kept earlier paid ticket','reload kept earlier paid ticket and newer unpaid order']
                        for width in (1440,390,320):
                            A.set_viewport_size({'width':width,'height':900})
                            expect(old).to_be_in_viewport()
                            assert A.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
                        recall += ['1440/390/320 no overflow; recall visible']
                        def private_list(page):
                            return page.evaluate("async () => (await (await fetch('/api/orders/current')).json()).active_pickup_tickets")
                        assert private_list(B)==[]
                        other_session=browser.new_context()
                        try:
                            visitor=other_session.new_page()
                            visitor.goto(roots['buyer_a']+'/',timeout=12000)
                            assert private_list(visitor)==[]
                        finally:
                            other_session.close()
                        recall += ['no ticket exposure to another payer or new session on same lane']
                    if lane=='buyer_b':
                        continue
                    lookup(desk,code);desk.locator('#confirm-handoff').click()
                    expect(desk.locator('#cashier-order')).to_contain_text('Hand over this order once.')
                    lookup(desk,code)
                    expect(desk.locator('#cashier-order')).to_contain_text('Do not hand over again.')
                    assert desk.locator('#confirm-handoff').count()==0
                    if lane=='buyer_a':
                        expect(A.locator('#active-pickup')).to_be_hidden(timeout=10000)
                        expect(A.locator('#pickup-code')).to_have_text(newer)
                        recall += ['one handoff clears recall without replacing current unpaid order']
                    other=('buyer_b' if lane=='buyer_a' else 'buyer')
                    if lane=='buyer_a': assert balance(other,'router')==before[other]
                with db.lock:
                    rows=db.db.execute("SELECT b.slot,o.state,o.served_at,o.receipt FROM booth_orders o JOIN booth_payer_bindings b ON o.owner=b.owner WHERE o.state='settled' ORDER BY b.slot").fetchall()
                    assert [r['slot'] for r in rows]==['buyer_a','buyer_b']
                    assert all(r['state']=='settled' and r['receipt'] for r in rows)
                    assert [bool(r['served_at']) for r in rows]==[True,False]
                balances={r:balance(r,'router') for r in before}
                assert [before[r]-balances[r] for r in ('buyer','buyer_b')]==[10010000,10010000]
                assert balances['vendor']-before['vendor']==20000000
                for x,y in [('buyer','router'),('buyer_b','router'),('router','vendor')]:
                    snap=env['nodesnap']();u,v=env['get_hop'](snap,x,y,ids),env['get_hop'](snap,y,x,ids)
                    env['mirror'](u,v);assert env['clear']([u,v])
            env['terminate_role']('buyer')
            assert env['no_socket']('127.0.0.1',localport('buyer'))
            with serve() as db:
                assert isinstance(db,CashierRecovery)
                for lane in ('buyer_a','buyer_b'):
                    assert env['no_socket']('127.0.0.1',ports[lane])
                cold_desk_context=browser.new_context()
                desk=cold_desk_context.new_page()
                desk.on("pageerror",lambda e:errors.append(str(e)))
                desk.goto(roots['cashier']+'/cashier',timeout=12000)
                desk.locator('#setup-code').fill(key)
                desk.get_by_role('button',name='Unlock cashier').click()
                expect(desk.locator('#pickup-input')).to_be_visible()
                lookup(desk,newer)
                expect(desk.locator('#cashier-order')).to_contain_text('Do not hand over')
                assert desk.locator('#confirm-handoff').count()==0
                lookup(desk,codes[1])
                expect(desk.locator('#cashier-order')).to_contain_text('This saved payment is verified')
                desk.locator('#confirm-handoff').click()
                expect(desk.locator('#cashier-order')).to_contain_text('Hand over this order once.')
                lookup(desk,codes[1])
                expect(desk.locator('#cashier-order')).to_contain_text('Do not hand over again.')
                assert desk.locator('#confirm-handoff').count()==0
                assert balance('buyer_b','router')==balances['buyer_b']
                assert balance('vendor','router')==balances['vendor']
                env['note']('cold_cashier_pickup_verified',payer_a_stopped=True,one_b_pickup=True,
                            repeat_refused=True,unpaid_refused=True,only_cashier_listener=True,
                            buyer_b_vendor_balances_unchanged=True)
                cold_desk_context.close()
            assert env['start_role']('buyer')['pubkey']==ids['buyer']
            with serve() as db:
                assert not isinstance(db,CashierRecovery)
                A.reload(timeout=12000)
                expect(A.locator('#pickup-code')).to_have_text(newer,timeout=12000)
                expect(A.locator('#active-pickup')).to_be_hidden(timeout=10000)
                B.reload(timeout=12000)
                expect(B.locator('#pickup-code')).to_have_text(codes[1],timeout=12000)
                expect(B.locator('#buyer-order')).to_contain_text('cashier recorded this handoff',ignore_case=True)
                recall += ['server restart preserves new order and does not resurrect served ticket']
                restored_desk_context=browser.new_context()
                desk=restored_desk_context.new_page()
                desk.on("pageerror",lambda e:errors.append(str(e)))
                desk.goto(roots['cashier']+'/cashier',timeout=12000)
                desk.locator('#setup-code').fill(key)
                desk.get_by_role('button',name='Unlock cashier').click()
                expect(desk.locator('#pickup-input')).to_be_visible()
                for code in codes:
                    lookup(desk,code)
                    expect(desk.locator('#cashier-order')).to_contain_text('Do not hand over again.')
                B.locator('#new-order').click()
                buyer(B)
                blocked=B.locator('#pickup-code').inner_text().strip()
                assert blocked not in codes
                env['terminate_role']('router')
                B.locator('#quote').click()
                expect(B.locator('#route-quote-result')).to_contain_text('unavailable',ignore_case=True,timeout=10000)
                assert B.locator('#pay').count()==0
                lookup(desk,blocked)
                expect(desk.locator('#cashier-order')).to_contain_text('Do not hand over',ignore_case=True)
                assert desk.locator('#confirm-handoff').count()==0
                with db.lock:
                    row=db.db.execute('SELECT dispatched_at,receipt,served_at FROM booth_orders WHERE pickup=?',(blocked,)).fetchone()
                    assert tuple(row)==(None,None,None)
                for role in ('buyer','buyer_b','vendor'):
                    assert balance(role,'router')==balances[role]
            assert not errors,errors
        finally:
            browser.close()
    return {'isolated_tls':True,'independent_buyer_browser_profiles':2,'shared_cashier':1,'shared_ledger':1,'total_merchant_shannons':20000000,'single_pickup_each':True,'profile_lane_refusals':True,'restart_reconciled_existing_history':True,'relay_loss_pre_dispatch_no_debit_or_pickup':True,'cold_payer_offline_verified_pickup_once':True,'physical_phones':False,'earlier_pickup_recall_checks':recall}
