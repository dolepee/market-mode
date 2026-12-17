#!/usr/bin/env python3
import concurrent.futures,http.cookiejar,hashlib,json,pathlib,os,secrets,socket,sqlite3,fcntl,struct,subprocess,uuid,urllib.request,sys,time,re,shutil
D=pathlib.Path.cwd()
os.umask(0o077)
OWN=pathlib.Path(os.environ['MARKET_LAB_DIR']).resolve()
if not OWN.is_dir() or list(OWN.iterdir()): raise SystemExit('Refusing: MARKET_LAB_DIR must be a fresh empty directory')
for leaf in ('home','data','config','cache'): (OWN/leaf).mkdir(exist_ok=True)
os.environ.update(HOME=str(OWN/'home'),XDG_DATA_HOME=str(OWN/'data'),XDG_CONFIG_HOME=str(OWN/'config'),XDG_CACHE_HOME=str(OWN/'cache'))
os.environ['NO_PROXY']='127.0.0.1,localhost'
os.environ['no_proxy']='127.0.0.1,localhost'
ENV=os.environ.copy()
SCRIPT=D/'deps/node_modules/.bin/offckb'
CKB=next(x for x in D.glob('ckb_v0.210.0*/ckb') if x.is_file())
FNN=D/'fnn'
CHAIN=8114
OFF=[str(SCRIPT),'--json']
ANCHOR=['node','--binary-path',str(CKB),'--daemon']
roles={'buyer':2,'router':3,'vendor':4,'buyer_b':5}
procs={}
events=[]
stage='init'
app=None
browser=None
app_b=None
desk=None
BASE_A=URL_A=None
KEY=OWN/"cashier-setup.key"
KEY.write_text(secrets.token_urlsafe(24)+"\n")
QA=OWN/"qa";QA.mkdir()
PROBE=os.environ.get("MARKET_BROWSER_QA")
APP=pathlib.Path(__file__).resolve().parent.parent/'app'/'market.py'
PORT=4380
URL=f'http://127.0.0.1:{PORT}'
URL_A=URL; URL_B="http://127.0.0.1:4381"
def api(path,payload=None,origin=URL):
 request=urllib.request.Request(URL+path,data=None if payload is None else json.dumps(payload).encode(),headers={'Origin':origin,'Content-Type':'application/json'} if payload is not None else {})
 with raw_open.open(request,timeout=7) as r:
  return json.load(r)
def view(path):
 with raw_open.open(URL+path,timeout=7) as r:
  return r.read().decode(),r.headers
def site_start(interrupt=False):
 global app
 f=(OWN/'private-app.log').open('ab')
 entry=str(APP.parent.parent/'qa'/'interrupt-after-native-send.py') if interrupt else str(APP.parent.parent/'qa'/'explicit-buyer.py')
 app=subprocess.Popen([sys.executable,entry,'--live-devnet','--db',str(OWN/'orders.db'),'--cashier-key-file',str(KEY),'--port',str(PORT)],
    env=ENV|{'PYTHONDONTWRITEBYTECODE':'1','MARKET_QA_BOUNDARY':str(QA),'MM_EXPLICIT_BUYER':'A','MM_EXPECTED_BUYER_PUBKEY':ids['buyer']},stdout=f,stderr=f)
 f.close()
 return wait('Market Mode HTTP service',lambda:api('/api/status'),13)
def site_stop():
 global app
 if app and app.poll() is None:
  app.terminate()
  try:app.wait(6)
  except subprocess.TimeoutExpired:app.kill();app.wait(4)
def must_http(status,fn):
 try:fn()
 except urllib.error.HTTPError as e:
  assert e.code==status,e.code
 else:raise AssertionError('HTTP request unexpectedly accepted')
def order(sku='cold-brew',request=None):return api('/api/orders',{'sku':sku,'request_id':request or str(uuid.uuid4())})
def submit(o):return api('/api/orders/'+o['id']+'/pay',{})
def read_o(o):return api('/api/orders/'+o['id'])
EVID=OWN/'one-booth-native-proof.json'
raw_open=urllib.request.build_opener(urllib.request.ProxyHandler({}))
def sha(s): return hashlib.sha256(s).hexdigest()
def now(): return int(time.time()*1000)
def note(label,**kwargs):
 events.append({'event':label,'at_ms':now(),**kwargs})
 EVID.write_text(json.dumps({'test_fixture':True,'native_fiber':True,'network':'local CKB devnet; no WAN route; no real funds; not public Pudge','events':events},indent=2)+'\n')
 print(label,json.dumps({k:v for k,v in kwargs.items() if k not in ('snap','raw')},separators=(',',':'))[:1100],flush=True)
def rpc(port,method,params=None,timeout=3):
 req=urllib.request.Request(f'http://127.0.0.1:{port}/',data=json.dumps({'jsonrpc':'2.0','id':1,'method':method,'params':[] if params is None else params}).encode(),headers={'Content-Type':'application/json'})
 with raw_open.open(req,timeout=timeout) as r: result=json.load(r)
 if 'error' in result: raise ValueError(f'{method}: {str(result["error"])[:360]}')
 return result['result']
def node(role,method,params=None): return rpc(21713+roles[role],method,params)
def off(*args, timeout=65, allowed=False):
 p=subprocess.run(OFF+list(args),cwd=D,env=ENV,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,timeout=timeout)
 label=' '.join(args[:2])
 if p.returncode and not allowed: raise RuntimeError(f'offckb {label} ({p.returncode}): {p.stderr[-2500:]} {p.stdout[-700:]}')
 for line in reversed(p.stdout.splitlines()):
  try:
   out=json.loads(line)
   return out.get('result',out.get('data',out)) if isinstance(out,dict) else out
  except ValueError: pass
 if not p.returncode:return {}
 return {'stop_error':label,'code':p.returncode,'stderr':p.stderr[-650:]}
def wait(label, f, seconds=55):
 deadline=time.monotonic()+seconds
 last=None
 while time.monotonic()<deadline:
  try:
   r=f()
   if r:return r
  except Exception as e:last=str(e)
  time.sleep(0.65)
 raise RuntimeError(f'timeout waiting for {label}: {last}')
def address_list(obj):
 if isinstance(obj,dict):
  if isinstance(obj.get('fundingAddress'),str) and 'id' in obj: yield (obj['id'],obj['fundingAddress'])
  for v in obj.values():yield from address_list(v)
 elif isinstance(obj,list):
  for v in obj:yield from address_list(v)
def dev_block():
 b=rpc(CHAIN,'get_block_by_number',['0x0'])
 g=b['header']['hash']
 assert not g.startswith('0x10639e0895502b5688a6be8cf69460d76541bfa4821629d86d62ba0aae3f9606'), 'public Pudge not allowed in local harness'
 info=rpc(CHAIN,'get_blockchain_info')
 assert info['chain'] not in ('ckb','ckb_testnet','mainnet','testnet'), info
 return g
def info(role): return node(role,'node_info')
def localport(role):
 return 21713+roles[role]
def num(value): return int(value,16) if isinstance(value,str) else int(value)
def safe_hash(s):return isinstance(s,str) and re.fullmatch('0x[0-9a-fA-F]{64}',s)
def record(role,ch):
 keep=('channel_id','channel_outpoint','pubkey','state','local_balance','remote_balance','offered_tlc_balance','received_tlc_balance','pending_tlcs','latest_commitment_transaction_hash')
 if 'pending_tlcs' not in ch: raise AssertionError('real channel did not expose pending TLC state')
 return {n:ch.get(n) for n in keep}
def nodesnap():
 return {r:[record(r,c) for c in node(r,'list_channels',[{}])['channels']] for r in roles}
def state(c):return c.get('state',{}).get('state_name')
def get_hop(snap,r,to,ids):
 for c in snap[r]:
  if c.get('pubkey')==ids[to] and state(c)=='ChannelReady':return c
def four(snap,ids):
 return [get_hop(snap,a,b,ids) for a,b in [('buyer','router'),('router','buyer'),('router','vendor'),('vendor','router')]]
def clear(f):
 return all(c and not c['pending_tlcs'] and num(c['offered_tlc_balance'])==0 and num(c['received_tlc_balance'])==0 for c in f)
def funding_check(cs):
 seen={}
 for c in cs:
  raw=c['channel_outpoint']
  if isinstance(raw,str):
   h=raw[:66]
  elif isinstance(raw,dict):h=raw['tx_hash']
  else:raise ValueError('no funded outpoint')
  assert safe_hash(h), 'bad funding hash'
  if h in seen:continue
  obj=rpc(CHAIN,'get_transaction',[h])
  assert obj['tx_status']['status']=='committed',obj['tx_status']
  seen[h]=obj['tx_status']['block_hash']
 return seen
def start_role(role):
 rid=roles[role]
 path=next((OWN/'data').glob(f'*/devnet/fiber/nodes/{rid}'))
 pw=(path/'password').read_text().strip()
 cfg=path/'config.yml'
 private_text=cfg.read_text()
 assert '127.0.0.1:8114' in private_text and 'mainnet.ckb.dev' not in private_text and 'testnet.ckb' not in private_text
 log=(OWN/(role+'.log')).open('ab')
 p=subprocess.Popen([str(FNN),'-c',str(cfg),'-d',str(path)],cwd=D,env=ENV|{'FIBER_SECRET_KEY_PASSWORD':pw,'RUST_LOG':'info'},stdout=log,stderr=log)
 log.close();procs[role]=p
 return wait(role+' FNN RPC',lambda: info(role),45)
def terminate_role(role):
 p=procs.get(role)
 if p and p.poll() is None:
  p.terminate()
  try:p.wait(8)
  except subprocess.TimeoutExpired:p.kill();p.wait(4)
def connect(a,b,ids):
 return node(a,'connect_peer',[{'pubkey':ids[b],'address':f'/ip4/127.0.0.1/tcp/{8343+roles[b]}','save':False}])
def no_socket(host,port):
 try:
  c=socket.create_connection((host,port),timeout=.7);c.close();return False
 except OSError:return True
def make_invoice(name):
 r=node('vendor','new_invoice',[{'amount':hex(10_000_000),'description':name,'currency':'Fibd','expiry':'0x12c','allow_mpp':False,'hash_algorithm':'sha256'}])
 return r['invoice_address'],r['invoice']['data']['payment_hash'],num(r['invoice']['data']['timestamp'])
def pay(i):return node('buyer','send_payment',[{'invoice':i,'max_fee_amount':hex(100000),'max_parts':'0x1','timeout':'0x0f'}])
def statuses(h,role='buyer'):
 try:p=node(role,'get_payment',[{'payment_hash':h}]); p={k:v for k,v in p.items() if k in ('payment_hash','status','failed_error','fee')}
 except Exception as e:p={'status':'absent','detail':str(e)}
 i=node('vendor','get_invoice',[{'payment_hash':h}])
 return p,i['status']
def mirror(a,b):
 assert a['local_balance']==b['remote_balance'] and a['remote_balance']==b['local_balance']
def ns():
 cur=os.readlink('/proc/self/ns/net')
 assert os.environ['PARENT_NS']!=cur and list(open('/proc/net/route'))[1:]==[], 'refuse host network or any routes'
 interfaces=[n.strip().split(':')[0] for n in open('/proc/net/dev').readlines()[2:]]
 assert interfaces==['lo'],interfaces
 s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM)
 fmt='16sH14x';old=struct.unpack(fmt,fcntl.ioctl(s,0x8913,struct.pack(fmt,b'lo',0)))[1]
 fcntl.ioctl(s,0x8914,struct.pack(fmt,b'lo',old|1))
 assert list(open('/proc/net/route'))[1:]==[] and no_socket('192.0.2.1',443)
 return cur
def ready_chain():return wait('deterministic local CKB chain',dev_block,45)
try:
 stage='isolated namespace'
 current=ns()
 note('namespace',only_loopback=True,external_test_connect_blocked=True,namespace=current)
 stage='devnet bootstrap'
 managed=OWN/'data/offckb-nodejs/bins/0.210.0/ckb'
 managed.parent.mkdir(parents=True)
 shutil.copy2(CKB,managed)
 off('config','set','ckb-version','0.210.0',timeout=15)
 off(*ANCHOR,'--fiber','--fnn-binary-path',str(FNN),'--fiber-nodes','1',timeout=100)
 g=ready_chain()
 note('devnet_bootstrap',genesis=g,tip=rpc(CHAIN,'get_tip_block_number'))
 stage='four fresh independent devnet roles'
 addresses={}
 for role,rid in roles.items():
  ans=off('fiber','init','--add','--random-account',timeout=30)
  addresses.update(dict(address_list(ans)))
  if rid not in addresses: raise RuntimeError('fresh funding address missing for '+role+': '+str(ans)[:1300])
 # Use the public deterministic local genesis faucet solely on this isolated chain.
 accounts=json.loads((D/'deps/node_modules/@offckb/cli/account/account.json').read_text())
 faucet_key=OWN/'home'/'published-devnet-genesis-faucet.key'
 pk=accounts[3]['privkey']
 assert re.fullmatch('0x[0-9a-fA-F]{64}',pk)
 faucet_key.write_text(pk+'\n')
 for role,rid in roles.items():
  tx=off('transfer',addresses[rid],'2000','--network','devnet','--privkey-file',str(faucet_key),timeout=50)
  th=tx.get('txHash')
  if not safe_hash(th):raise AssertionError('Missing devnet faucet tx for '+role+': '+str(tx)[:400])
  wait('fresh role genesis faucet credit confirmed',lambda: (txdata:=rpc(CHAIN,'get_transaction',[th])) and txdata['tx_status']['status']=='committed',35)
  note('synthetic_devnet_funding',role=role,tx=th,source='published local chain genesis fixture only')
 ids={role:start_role(role)['pubkey'] for role in roles}
 assert len(set(ids.values()))==4
 note('independent_nodes',devnet_faucet_roles=list(roles),ids=ids)
 stage='funding and channel readiness'
 for a,b in [('buyer','router'),('router','vendor'),('buyer_b','router')]:connect(a,b,ids)
 wait('local buyer and router peer',lambda:bool(node('buyer','list_peers')['peers']),15)
 wait('local vendor and router peer',lambda:bool(node('vendor','list_peers')['peers']),15)
 for a,b in [('buyer','router'),('router','vendor'),('buyer_b','router')]:
  o=node(a,'open_channel',[{'pubkey':ids[b],'funding_amount':hex(500*10**8),'public':True}])
  note('open_channel_requested',sender=a,receiver=b,reply=o)
  def this_pair():
   s=nodesnap()
   a_side=get_hop(s,a,b,ids); b_side=get_hop(s,b,a,ids)
   return [a_side,b_side] if a_side and b_side and clear([a_side,b_side]) else None
  pair=wait(a+' to '+b+' one ready channel before starting the next',this_pair,105)
  note('sequential_channel_ready',sender=a,receiver=b,funding=funding_check(pair))
 def get_before():
  s=nodesnap(); f=four(s,ids)
  return s if clear(f) and all(c['channel_outpoint'] for c in f) else None
 before=wait('TWO funded ChannelReady hops',get_before,120)
 bf=four(before,ids)
 mirror(bf[0],bf[1]);mirror(bf[2],bf[3])
 bpair_before=[get_hop(before,'buyer_b','router',ids),get_hop(before,'router','buyer_b',ids)]
 assert clear(bpair_before)
 mirror(*bpair_before)
 funding=funding_check(bf+bpair_before)
 assert len(funding)==3
 assert [len(before[r]) for r in roles]==[1,3,1,1]
 note('three_funded_channels',funding=funding,snap=before)
 stage='payer route preflight before chain cut'
 pi,ph,_=make_invoice('MARKET MODE DEVNET routing control only')
 pre=wait('valid route preflight with chain available',lambda:node('buyer','send_payment',[{'invoice':pi,'dry_run':True,'max_fee_amount':hex(100000),'max_parts':'0x1'}]),35)
 node('vendor','cancel_invoice',[{'payment_hash':ph}])
 assert nodesnap()==before,'route preflight or its invoice changed balances'
 note('route_preflight',probe_only=True,fee=pre.get('fee'),on_chain_noop=True)
 stage='chain cut plus actual role reachability'
 off('node','stop',timeout=60)
 for t in (8114,28114,18114):wait(f'chain port {t} unreachable',lambda:no_socket('127.0.0.1',t),15)
 for role,p in procs.items():
  assert p.poll() is None and os.readlink('/proc/'+str(p.pid)+'/ns/net')==current
  assert info(role)['pubkey']==ids[role]
  assert all(no_socket('127.0.0.1',t) for t in (8114,28114,18114)) and no_socket('192.0.2.1',443)
 cut=now(); note('chain_cut',cut_at_ms=cut,all_four_role_rpcs_available=True,all_four_roles_same_loopback_only_namespace=True,chain_rpc_ports_blocked=[8114,28114,18114],external_ipv4_test_blocked=True)
 stage='shared TLS checkout and independent browser profiles'
 check=pathlib.Path(__file__).with_name('review_shared_browser.py')
 wait('private review completion checks ready',lambda:check.is_file(),200)
 from review_shared_browser import accept
 result=accept(globals())
 note('shared_browser_review',**result)
 note('verdict',gate='PASS on local shared-ledger synthetic devnet; no physical phone or LAN claim.')
except Exception as e:
 note('bounded_stop',stage=stage,error=type(e).__name__+': '+str(e)[:2600],snapshot_retained=True)
 raise
finally:
 if browser and browser.poll() is None:
  browser.terminate()
  try:browser.wait(5)
  except subprocess.TimeoutExpired:browser.kill();browser.wait(5)
 if desk and desk.poll() is None:
  desk.terminate();desk.wait(8)
 if app_b and app_b.poll() is None:
  app_b.terminate();app_b.wait(8)
 site_stop()
 for r in list(procs):terminate_role(r)
 try:off('node','stop',timeout=15,allowed=True)
 except Exception as e:note('cleanup_warning',message=str(e)[:300])
 note('cleanup_closed',known_owned_nodes_stopped=all(p.poll() is not None for p in procs.values()),chain_rpc_unreachable=no_socket('127.0.0.1',8114))
