# Market Mode

Built by [dolepee](https://github.com/dolepee). Local Fiber development-lab checkout for one prepared booth, with a buyer view, an authenticated cashier, and read-only shift review.

## What it does

Two separately funded payer sessions can make devnet payments through a local Fiber relay and one shared cashier ledger while CKB chain RPC is unavailable. The buyer's funding and an available local route are still required. Relay loss stops new sends. An unresolved original also pauses new sends sharing the route: keep the original, don't pay again, and don't release that order. With the cashier already running, an earlier verified order can still be collected if its saved invoice, channel evidence and recorded times agree. The app records a pickup once; that record isn't proof that goods changed hands.

The [Judge Desk](https://market-mode.dolepee.com/walkthrough/) serves recorded playback, not a live checkout. The [native lab evidence report](https://market-mode.dolepee.com/report/) describes an earlier controlled run, not a fresh native test of every later source change. No mainnet funds, automatic refunds, live venue pilot, or physical phone result is claimed. This source snapshot does not include internal operator setup, private reports, old Git history, captured receipts, raw logs, keys, or account data.

## Offline tests

From this directory, with Python 3.10+ and Node 22+:

```sh
python3 -B -m unittest discover -s app -p 'test_*.py' && node --test qa/desk-shift-window.test.cjs
```

This command requires no wallet, package install, external service, or network. The Python acceptance is synthetic, not native settlement. On Linux, verify the snapshot first with `sha256sum -c SHA256SUMS.txt`; on macOS use `shasum -a 256 -c SHA256SUMS.txt`.

## Reproduce the native lab

Use a disposable x86-64 Linux environment with user/network namespaces, Python 3.10+, Node 22+, OpenSSL, certutil, Chromium and Python Playwright. No host deployment or real wallets. Before isolation, acquire the official [Fiber 0.10.1 release](https://github.com/nervosnetwork/fiber/releases/tag/v0.10.1) and [CKB 0.210.0 release](https://github.com/nervosnetwork/ckb/releases/tag/v0.210.0) for Linux x86-64. The corresponding portable archives have SHA-256 `a60206ba5f7056ba939cb889c9468f9892f9279c4e735ff3cdd555a692586bd7` and `f7ea14476229883153eaef2f96aa3ae9e67c6f7254fe642aa06014cc6333d017`. Put the Fiber executable at `$TOOLCHAIN/fnn` and keep the archive's CKB directory with its `ckb` executable. Copy the two files in `toolchain/` to `$TOOLCHAIN/deps/` and run `npm --prefix "$TOOLCHAIN/deps" ci --ignore-scripts`.

From the absolute source directory set `SOURCE="$PWD"`, set `TOOLCHAIN` to the absolute prepared toolchain path and `MM_CHROMIUM` to the absolute Chromium executable. Then:

```sh
cd "$TOOLCHAIN"
umask 077
export PARENT_NS="$(readlink /proc/self/ns/net)"
export MARKET_LAB_DIR="$(mktemp -d)"
export MM_CHROMIUM
unshare --user --map-root-user --net python3 -B "$SOURCE/qa/review-shared-native.py"
```

The fixture uses synthetic local test accounts, loopback-only disposable HTTPS, and no outside routes; its local temporary files must not be shared. Do not disable the isolation checks or substitute production credentials.

## One-payer cold restart

The isolated shared HTTPS launcher can boot a cashier-only listener when exactly one configured buyer RPC is unreachable at transport level, the other buyer and pinned relay/booth identities verify, and the saved booth ledger is healthy. Buyer listeners, payment, quotes, status reconciliation and the bulk queue are paused. Unlock the cashier if prompted and look up the original code. Only an already verified receipt with the pinned buyer/relay/booth identities and coherent timestamps can record one pickup. Do not request another payment. The offline payer returning does not re-enable checkout on its own; restart the launcher normally after the original route is healthy. An identity mismatch or unavailable relay/booth prevents this fallback.

## Attribution and rights

Component metadata and dependency license notices are retained in the package lock. Fiber, CKB, OffCKB and other dependencies remain under their own upstream terms; this snapshot does not redistribute their binaries or package trees. No project-wide open-source license is asserted by this export.
