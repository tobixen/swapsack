# More swap backends — scoping notes

Status: **Phase A (CoW Protocol) done** (2026-07-12) — `--backend cow`/`auto`
for same-chain ETH-token swaps; see `src/swapsack/cow.py`. **Phase B1
(Chainflip quotes) done** (2026-08-28) — `--backend chainflip`/`auto` price it,
and **B2 (execution from BTC, as a vault swap) done** the same day; see
`src/swapsack/chainflip.py` and `docs/chainflip-effort.md`. **B2 also covers an
EVM source since 2026-09-02** — a call into the Vault contract rather than a
Bitcoin transaction, see `docs/chainflip-evm.md`. A Tron source is still
quoted but does not settle, and Solana is not supported at all. This note records what a new backend must
provide, which candidates are actually usable from a keyless CLI, and a
recommended order — so the work starts from decisions, not mid-way through a
money path. Style/spirit as `docs/dash.md`.

## Why more backends at all

THORChain + Maya cover the core cross-chain need, and every added backend is a
new money path and maintenance surface. Honest reasons to add one anyway:

1. **Same-chain token↔token swaps are served badly.** USDT-ETH↔USDC-ETH
   routes through *two* cross-chain pool legs plus a flat outbound fee —
   dollars of cost for what a DEX does for ~0.1–0.3 % including gas. Measured
   2026-07-11 for 100 USDT → USDC (same block hour): CoW quoted **99.85 USDC**
   (settlement gas already inside), ParaSwap **99.95** (plus ~$0.10 gas paid
   separately), LiFi/Kyberswap **99.71** (plus ~$0.10 gas).
2. **Assets neither protocol lists** — SOL and DOT exist on Chainflip; nothing
   on THORChain/Maya serves them.
3. **Resilience.** `thornode.thorchain.network` (then our default, a Nine
   Realms host) had a DNS outage while this note was written, and went dark
   to DNS for good on 2026-07-12 when Nine Realms wound down; it has since
   been removed. `ThorchainClient` takes an ordered list of nodes and falls
   through on connection failure (see `thorchain.DEFAULT_BASE_URLS`), rather
   than a single hardcoded default. `--backend auto` across *independent*
   protocols also hedges against one protocol's infra/halt days.

## What a backend must provide (current abstraction)

`backends.Backend` is thornode-shaped: `client.quote_swap()` returns a `Quote`
(inbound vault + `=:`-memo + expected out in 1e8 units), `gather_quotes`/
`best_quote` price-route, and execution is "pay the vault with the memo" via
the per-chain adapters. Anything non-thornode needs: (a) a quote normalized to
expected-out-in-1e8 so `auto` can compare, and (b) its own execution path,
dispatched like the per-chain `_swap_from_*` handlers already are.

## Candidates (all probed live, 2026-07-11)

| Candidate | Keyless? | Model | Fills gap | Execution shape |
|---|---|---|---|---|
| **CoW Protocol** (`api.cow.fi`) | ✅ quote *and* order submission | same-chain intent/solver auction (ETH, ARB, GNO, BASE) | same-chain tokens | one-time ERC-20 approval to the vault relayer, then **sign an EIP-712 order** — no calldata, no per-swap gas tx; solvers settle atomically or the order expires harmlessly |
| **Chainflip** (`chainflip-swap.chainflip.io/v2/quote`) | ✅ quote; executing needs a **deposit channel** opened via a broker (see below) | cross-chain JIT AMM (BTC, ETH, ARB, SOL, DOT; USDC/USDT) | **SOL, DOT**; price-competes with THORChain on BTC/ETH | open channel → get a one-off deposit address → **plain send, no memo** — reuses our existing send builders + verify gates as-is |
| **ParaSwap/Velora** (`api.paraswap.io`) | ✅ (addresses must be lowercase) | same-chain DEX aggregator | same-chain tokens | returns **router calldata** to sign — see the gating problem below |
| **LiFi** (`li.quest`) | ✅ | aggregator-of-aggregators + bridges | same-chain + bridges | returns calldata — same gating problem |
| chainflip-broker.io | ❌ needs a (free) API key | hosted Chainflip broker | — | alternative to running `chainflip-broker-api` |
| 1inch, 0x | ❌ API key walls | same-chain aggregators | — | calldata |
| ChangeNOW / SideShift / LightningEX … | mixed | **instant exchangers — custodial in flight** | huge asset lists | against the project's non-custodial premise; only ever with loud labeling |

### The calldata-gating problem (why CoW over ParaSwap/1inch/LiFi)

This wallet's safety story is the verify gate: before signing, an independent
check binds what the tx *actually does* to what the quote promised. A CoW
order is structured fields (sellToken, buyToken, amounts, receiver, validTo) —
gateable exactly like a `SendPlan`. An aggregator's router calldata is an
opaque blob: verifying "this bytes-string swaps X for ≥Y to me" means either
trusting the API or reimplementing the router's semantics. That's the same
class of risk the gates exist to kill, so intent-style (CoW) fits the project;
calldata-style doesn't, regardless of price.

### Chainflip execution notes (for its phase)

**Superseded by `docs/chainflip.md`** (live-probed 2026-07-13): the open
broker/channel decision below is resolved there — a channel's registered
destination is readable from a public keyless State Chain RPC
(`cf_*_open_deposit_channels`), so the verify gate can confirm the broker
registered *our* destination before funding. The notes below stand as the
original scoping.

Quoting is keyless REST (probed: 0.1 BTC → 3.57 ETH with itemized ingress/
egress/broker fees and a recommended slippage). Executing requires a deposit
channel from a **broker**: options are (a) the same swap-service the official
frontend uses, (b) self-hosting the open-source `chainflip-broker-api`
against a Chainflip node, or (c) a keyed third-party broker. Decide at
implementation time; (a) needs verifying it's stable/public. The deposit
itself is a *plain* transfer to the channel's address (channels expire, so the
gate must also bind the channel expiry — like quote expiry today). Tracking:
channel/swap status via the same service. Boiler-room risk to document: the
deposit address is single-use; sending after expiry loses funds unless
refunded — Chainflip has refund parameters worth setting.

## Recommendation

1. **Phase A — CoW Protocol** (same-chain ETH tokens) — **done**. Keyless end
   to end, intent model matches our gating philosophy, and the ETH adapter's
   existing ERC-20 plumbing covers the approval (`EthAdapter.build_and_verify_
   approvals`, granting the vault relayer — not the THORChain router — exact
   allowance, with the USDT reset-to-zero quirk handled); EIP-712 signing via
   eth-account (`cow.sign_order`). Wired as a quote source in `auto` for
   same-chain pairs (`CowBackend.serves`/`try_quote` in `backends.py`) + an
   execute path (`cli._swap_via_cow`) that builds/gates/signs the order and
   posts it, printing the order uid; `status <uid>` polls it. No new chain
   adapters. Live-tested: `tests/test_integration_cow.py` proves a signed
   order from an unfunded key clears every orderbook check up to
   `InsufficientBalance`.
2. **Phase B — Chainflip** (cross-chain) — **done for BTC and EVM sources.** Quotes
   price-compete in `auto`; execution is a **vault swap** — pay a protocol vault
   with the swap parameters in an OP_RETURN, no broker and no deposit channel,
   which is the transaction shape `UtxoTxBuilder` already emits. The gate
   decodes that payload locally, which is what makes the route gateable at all.
   Sizing, outcomes, and the corrections to the original broker plan in
   **`docs/chainflip-effort.md`** (`docs/chainflip.md` is the superseded
   scoping note). Mainnet-proven 2026-08-28 — a swap the protocol
   witnessed and then refunded on its own price floor (see `docs/TODO.md`).
   Still open: an EVM source (a contract call, not this path) and SOL/DOT
   wallet keys.
3. **Not planned**: keyed aggregators (1inch/0x — key friction for a CLI),
   calldata-style keyless ones (ParaSwap/LiFi — gating problem; revisit only
   if CoW's coverage disappoints), instant exchangers (custodial).

**The custodial/orderbook row was re-opened on 2026-08-28**, when THORChain and
Maya were both halted at once and BTC→ETH had no route at all. The survey —
custodial exchangers and CEX/atomic-swap orderbooks, all live-quoted against
each other — is in **`docs/halt-alternatives.md`**. It closes the question the
same way: Chainflip beat every custodial exchanger by 70–241 bps and Kraken's
orderbook by ~40 bps, so the custodial branch loses on *price* before custody is
argued. The outage is also the concrete case for doing Phase B's B1 (quote-only)
sooner: it is what would have let `quote` still answer that day.

## Abstraction changes both phases need

- A `Backend` protocol wider than "thornode client": `name`, capability
  (which (from, to) pairs it can serve), `quote() -> NormalizedQuote`
  (expected out in 1e8, expiry, fee breakdown for the cost display), and an
  executor discriminator the CLI dispatches on (memo-deposit / plain-deposit /
  signed-order).
- `gather_quotes` iterates the wider protocol; `best_quote` unchanged.
- `--backend` grows choices; `auto` stays lowest-price across whatever can
  serve the pair.
- `status` needs per-backend trackers (thorchain txid / CoW order uid /
  Chainflip channel).
