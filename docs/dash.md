# Dash (DASH) support — design notes

Status: **all phases (0–3) are DONE** (2026-07-10): destination, Hold +
Balance, send/sweep, swap-**from** and single-sided LP (Maya, pairs with
CACAO). A single-sided LP add is proven on mainnet (checked 2026-11-23), and so
are the withdraw and swap-from (by 2026-12-17); every
other spend path ships **unproven on mainnet** (no Dash testnet; an
opt-in mainnet self-sweep test exists — see `docs/testnet.md`) — test with a
tiny amount first. This note records the findings from scoping "full support
for Dash" so the work is recoverable and the risky parts are decided
deliberately rather than in the middle of a money path.

## TL;DR

- **Swaps are feasible — via Maya only.** Dash is **not on THORChain** at all.
  Maya runs a live `DASH.DASH` pool (checked 2026-07-01: `Available`, depth
  ~2,291 DASH). Every Dash swap therefore routes through the Maya backend
  (`--backend maya`, or `auto`, which price-routes across backends).
- **Destination (`--to DASH`) is a small, low-risk, testable increment** — it
  mirrors LTC/DOGE/BCH: an `ASSET` entry plus a permissive `--dest` sanity
  rule. No wallet-side code, no new data source. **Do this first.**
- **The full wallet side (Hold/Bal/Send/Sweep/From/Liq) is a much bigger,
  riskier job than the other UTXO coins**, because Dash is a *legacy* (non-
  segwit) UTXO chain with **no Blockstream Esplora** and **no easy testnet
  path**. It needs a new legacy-UTXO adapter, generalized money-sensitive fee
  maths, and a Dash data source we must choose and trust.

## Why Dash is not "just another BTC"

The BTC adapter (`chains/btc.py`) and the coin-selection/fee maths
(`chains/coins.py`) are hardcoded to **native segwit (P2WPKH)**: bech32
addresses, `witness_type="segwit"`, and P2WPKH input/output virtual sizes
(`P2WPKH.input_vb = 68`, `P2WPKH.output_vb = 31`, `P2WPKH.dust = 294`). Dash
has **no segwit** — it is legacy pay-to-pubkey-hash only. That means:

1. **No Dash network in bitcoinlib.** The installed bitcoinlib ships
   `bitcoin`, `litecoin`, `dogecoin` — but **not** `dash` (nor bch/zcash). A
   Dash network must be registered at runtime by adding an entry to
   `bitcoinlib.networks.NETWORK_DEFINITIONS`. Dash mainnet parameters:

   | field | value | note |
   |---|---|---|
   | `prefix_address` (P2PKH) | `4C` (76) | addresses start with `X` |
   | `prefix_address_p2sh` | `10` (16) | P2SH start with `7` |
   | `prefix_wif` | `CC` (204) | |
   | xpub / xprv | `0488B21E` / `0488ADE4` | standard BIP32 (as Trust Wallet uses; the legacy `drkp/drkv` bytes are deprecated) |
   | `bip44_cointype` | `5` | derivation `m/44'/5'/0'/0/x` |
   | segwit | **none** | legacy `p2pkh` only |

2. **Legacy derivation + script type.** Addresses derive at `m/44'/5'/0'/0/x`
   with `script_type="p2pkh"` / `encoding="base58"` (contrast BTC's
   `m/84'/0'/0'/0/x`, `p2wpkh`/bech32). The transaction must be built with
   `witness_type="legacy"`.

3. **Different fee maths.** Legacy vsizes differ from segwit: a P2PKH input is
   ~148 vbytes and a P2PKH output ~34 vbytes (vs 68/31 for P2WPKH), with no
   witness discount and a different dust threshold (~546). `coins.py`
   (`estimate_vsize`, `select_coins`, `sweep_amount`, the `P2WPKH_*`/`DUST_*`
   constants) must be **parameterized by script type**, not copy-pasted — this
   is the money-sensitive core and should stay a single, well-tested code path.

## The data-source problem (the real blocker)

The BTC adapter's entire balance / UTXO / broadcast / fee layer is
**Esplora-shaped** (`/address/{a}`, `/address/{a}/utxo`, `POST /tx`,
`/fee-estimates`). **There is no Blockstream Esplora for Dash.** So the wallet
side needs a different data source, with its own client methods. Options
scoped on 2026-07-01:

| Option | keyless | status when checked | API shape | risk |
|---|:--:|---|---|---|
| **Insight** (`insight.dash.org/insight-api`) | ✅ | up, synced 100% (height 2,497,657) | Insight/Bitcore: `GET /addr/{a}`, `GET /addr/{a}/utxo`, `POST /tx/send`, `GET /addrs/{a}/txs` | **single community-run instance** — a lone SPOF for a wallet; if it's down you can't spend, if it lies you mis-report funds |
| **Trezor Blockbook** (`dashN.trezor.io/api/v2`) | ✅ | **did not respond** at the probed hosts | Blockbook v2: `/address/{a}`, `/utxo/{a}`, `/sendtx/{hex}` | keyless + reputable operator, but availability unconfirmed; different (non-Esplora) shape |
| **Blockchair** (`api.blockchair.com/dash`) | ❌ | not probed | its own JSON; UTXO + push | needs an API key + is rate-limited; ToS |
| **Configurable `--dash-api`** | — | — | pick one shape, allow override | best for resilience: default to one, let the user point at their own node/instance; ideally **union two sources** so a stale/lying instance can't silently *shrink* the balance |

Notes:
- `estimatefee` is not available on the Insight instance (Dash Core doesn't
  expose it usefully). Dash fees are ~fixed and low; for a **swap** use Maya's
  quote `recommended_gas_rate` / `gas_rate_units`, and for a plain **send** use
  a conservative fixed rate (duffs/byte) or Maya `inbound_addresses` gas rate.
- A wallet's worst failure is silently **under-reporting** funds (see the
  balance-cache caveat in `TODO.md`). A single explorer that is behind or
  degraded can do exactly that, so the "let me decide later / configurable +
  union" path is the safest and is the current owner preference.

**Decision (2026-07-10):** configurable endpoint with **Insight as the
default** (`--dash-api` / `$SWAPSACK_DASH_API`). Re-probed before committing:
Insight was up and consistent; the Blockbook hosts (`dashN.trezor.io`) no
longer resolve in DNS; Blockchair works keyless but transiently blacklists IPs.
Unioning a second source stays a TODO for the spend side, where a lying/stale
explorer does the most damage.

**Update (2026-10-29):** insight.dash.org (and explorer.dash.org) answered
every request with a 502, and no other public Insight instance for Dash was
left (`insight.dashevo.org`, `dash.insight.blockexplorer.com` and the others
no longer answer); `dashN.trezor.io` did not respond either. A Blockbook at
`dash.atomicwallet.io/api/v2` was up and in sync, so the adapter now speaks
both APIs and defaults to Insight, then that Blockbook. An unreachable
endpoint or a 5xx moves to the next one, which is then pinned; a 4xx is an
answer and does not. A history walk restarts on the new endpoint rather than
mixing two explorers' cursors. A URL ending in `/api/v2` is taken as
Blockbook. This is failover, not the union above: a stale explorer that
answers can still under-report.

## Testability caveat

Like the rest of the project's spending paths, the Dash spend side would ship
**unexercised on mainnet**: there is no widely-available Dash testnet with an
Esplora/Insight faucet path comparable to BTC testnet3 / ETH Sepolia
(`tests/test_integration_testnet.py`). Coin-selection/fee maths and the verify
gate are unit-testable offline; the actual UTXO-scan-and-broadcast loop is not,
without funded mainnet Dash. Plan units + an opt-in mainnet broadcast test
gated on a funded account/secret, mirroring the Nile TRC-20 loop.

## Recommended phasing

- **Phase 0 — destination (`--to DASH`). DONE.** Add `DASH: "DASH.DASH"` to the CLI
  asset map and a `--dest` rule to `addresses.py`
  (`re.compile(rf"^[X7]{_B58}{{24,34}}$")` — Dash P2PKH `X` / P2SH `7`, charset
  + length; the base58check checksum is verified too, since the checksum-aware
  validator landed). Confirm with a live
  `--backend maya`/`auto` quote that a `DASH.DASH` pool is hit and the memo
  pays the dest. Fully doable and testable today.
- **Phase 1 — Hold + Balance (read-only). DONE.** `chains/dash.py` with
  `derive_address` (`m/44'/5'`, p2pkh) and `wallet_balance` via Insight +
  `scan_account`; wired into `cmd_address`, `balance` and destination
  auto-derivation (with a loud receive-only warning). No bitcoinlib network
  registration needed after all: BIP32 derivation is network-independent, so
  the shared `chains/p2pkh.py` derives the pubkey and base58check-encodes the
  address directly (pinned to golden vectors cross-checked against three
  independent implementations; registering the network in bitcoinlib is only
  needed for Phase 2's Transaction building). The derived 0/0 address of the
  standard BIP39 test mnemonic has real on-chain history, giving the scan an
  opt-in live guard (`pytest -m network`).
- **Phase 2 — Send / Sweep. DONE.** `coins.py` grew a `ScriptParams`
  parameterization (P2WPKH 68/31/294 vs P2PKH 148/34/546 — one code path, not
  copies), and the whole BTC build/gate/sign machinery moved to a shared
  `chains/utxo.py::UtxoTxBuilder` that `DashAdapter` joins with
  `witness_type="legacy"`, `script=P2PKH` and a `dash` network registered in
  bitcoinlib (address/WIF prefixes + standard BIP32 bytes; a test pins that
  the registered network derives the same golden addresses as the independent
  `p2pkh.py` path, so the signer's keys own the scanned UTXOs). The verify
  gate is the chain-agnostic `verify_btc_send` (pure output checks — no
  Dash-specific copy needed). UTXOs come from Insight `/addr/{a}/utxo`
  (confirmed-only, fail closed), broadcast posts to `/tx/send`, and the fee
  rate is a conservative flat 2 duffs/vB (Insight exposes no usable
  `estimatefee`). Opt-in mainnet self-sweep test: `SWAPSACK_DASH_MNEMONIC`,
  see `docs/testnet.md`.
- **Phase 3 — From (swap source) + Liq. DONE.** Pure CLI wiring: the shared
  `UtxoTxBuilder` already carried `build_and_verify` (swap) and
  `build_and_verify_deposit` (LP), so `_swap_from_btc`/`_liquidity_btc`
  generalized to `_swap_from_utxo`/`_liquidity_utxo` (BTC and DASH share
  them). `swap --from DASH` auto-routes to Maya via the normal backend
  selection; `add-liquidity --asset DASH` refuses any backend not in the
  adapter's `lp_backends` (Maya-only — LP has no `auto`, it's a pairing
  choice). On OP_RETURN relay policy: Dash Core's default `datacarriersize`
  is 83 bytes (80 payload), same as Bitcoin, and the builder's existing
  80-byte OP_RETURN cap already enforces it — an over-long memo aborts before
  signing.

## See also

- `docs/TODO.md` — "Swap backends" → Maya-only assets (DASH/ADA/ARB; ZEC was
  one until THORChain 3.21 opened a pool).
- `docs/monero.md` — the other "doesn't fit the model yet" chain, same note style.
- `README.md` — currency roadmap row for DASH.
