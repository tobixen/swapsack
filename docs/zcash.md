# Zcash (ZEC) support — design notes

Status: **all phases (0–3) are DONE** (2026-07-11): destination, Hold +
Balance, send/sweep, swap-**from** and single-sided LP (THORChain or Maya,
pairing with RUNE or CACAO) — the spend side via a bespoke v5/ZIP-244 signer (`chains/zcash_tx.py`,
see below; bitcoinlib cannot sign Zcash). Everything network rides
**lightwalletd** (gRPC, default `zec.rocks`, override `--zec-lwd` /
`$SWAPSACK_ZEC_LWD`). A single-sided LP add was proven on mainnet on 2026-10-25 (THORChain and Maya),
with the v4 signer NU7 has since retired; the v5 signer was proven on
2026-12-01 by a Maya LP withdraw, paid out, and a THORChain LP withdraw and a swap from ZEC through Maya followed on 2026-12-13. Every other spend path ships **unproven on mainnet** (no
Zcash testnet path; an opt-in mainnet self-sweep test exists — see
`docs/testnet.md`) — test with a tiny amount first. This note records the
scoping so the risky parts are decided deliberately, not mid-way through a
money path. It mirrors `docs/dash.md`; read that first for the shared
legacy-UTXO issues.

## TL;DR

- **Swaps and LP run on THORChain and Maya.** Maya runs a live `ZEC.ZEC`
  pool (checked 2026-07-03: `Available`, depth ~3,623 ZEC). THORChain added
  its own in 3.21 (checked 2026-10-25: `Available`, ~22 ZEC deep — shallow,
  so mind the slip). `--backend auto` quotes both and takes the better swap
  price; LP defaults to `--backend thorchain`, `--backend maya` pairs with
  CACAO instead. **A single-sided add was proven on mainnet on 2026-10-25, on
  both networks** (including the `tex1…` vault on THORChain), with the v4
  signer NU7 has since retired. The first v5 transaction, a Maya LP withdraw
  on 2026-12-01, was paid out, and a THORChain withdraw and a swap from
  ZEC through Maya on 2026-12-13. A swap from ZEC through THORChain has
  not gone out yet.
- **THORChain's ZEC vault is a ZIP-320 TEX address** (`tex1…`: bech32m over
  a P2PKH hash, "accept funds from transparent inputs only"). The builder
  decodes it to the 20-byte hash and pays an ordinary P2PKH output, which is
  all a TEX address is on-chain; every spend this wallet builds already has
  transparent inputs only, which is ZIP-320's one extra demand. The verify
  gate compares the output it decodes back from the serialized bytes (a
  `t1…`) with the `t1…` form of the vault. The decode is pinned to ZIP-320's
  own example and to the live vault, whose hash is the same vault key's BTC
  P2WPKH address. Dust (THORChain: 15,000 zat, the withdraw-trigger amount)
  and the ZIP-317 fee are unchanged: a TEX output is the same size as a t1
  one.
- **Destination (`--to ZEC`) is done** — it mirrors LTC/DOGE/BCH/DASH: a
  `ZEC.ZEC` `ASSET` entry, a `--dest` sanity rule (transparent `t1`/`t3`
  base58, charset + length, plus the base58check checksum since the
  checksum-aware validator landed), and a CoinGecko id (`zcash`) for the market
  line. Both pools are
  transparent-only, so **only t-addresses** are accepted; shielded `zs1…`
  (Sapling) and unified `u1…` addresses are intentionally rejected.
- **The full wallet side is a bigger, riskier job than Dash** for two reasons:
  the same missing-data-source / no-testnet problem Dash has, **plus** a
  transaction-format problem Dash does not — see below. Not recommended without
  a deliberate decision on a signer and a data source.

## Why Zcash is *not* "just another legacy UTXO coin" (the real blocker)

Dash is plain legacy pay-to-pubkey-hash: once its network params are registered
in bitcoinlib, bitcoinlib can build **and sign** a valid Dash transaction. Zcash
cannot be signed by bitcoinlib at all, even for **transparent-only** (t-addr →
t-addr) spends:

- Since **Overwinter/Sapling** (2018) and **NU5** (2022), Zcash transactions use
  a distinct format — an `fOverwintered` header flag, an `nVersionGroupId`, an
  `nExpiryHeight`, a `nConsensusBranchId`, and (Sapling+) a `valueBalance` and
  shielded bundles. Transaction versions are **v4** (Sapling, ZIP-243 sighash),
  **v5** (NU5, ZIP-225 format, ZIP-244 txid and sighash) and, since NU7,
  **v6**, not Bitcoin's v1/v2. NU7 no longer accepts v4.
- The **signature hash is not Bitcoin's**. ZIP-143/243/225 bind the sighash to
  the consensus branch ID of the active network upgrade, with a
  BIP143-like-but-different preimage. bitcoinlib produces a Bitcoin sighash, so
  any signature it emits is **rejected by Zcash consensus**.

So the spending side needs a **bespoke Zcash transparent-tx builder + signer**
(implementing the current consensus branch's sighash), or a different library
than bitcoinlib. This is the money-sensitive core; getting the branch ID or
sighash wrong yields a tx that is either rejected or — worse — malleable.

## The other blockers (shared with Dash)

- **Data source: decided (owner, 2026-07-10) — lightwalletd.** No Blockstream
  Esplora for Zcash, and the alternatives probed poorly (Blockbook's `zecN.
  trezor.io` is Cloudflare-blocked for non-browsers, Blockchair keyless
  transiently blacklists IPs, the community explorers expose no address API).
  lightwalletd is the canonical Zcash light-client infra with several
  reputable public operators (default `zec.rocks`, configurable) and covers
  the whole roadmap: `GetTaddressBalance`/`GetTaddressTxids` (Phase 1, done),
  `GetAddressUtxos` + `SendTransaction` (Phase 2). It's gRPC: the transport
  uses grpcio, but the messages are tiny and hand-rolled on the cosmos_tx
  protobuf primitives — no codegen/protobuf dependency. The "single source
  that is behind can silently *under-report* funds" caveat still applies;
  unioning a second source stays a TODO for the spend side.
- **Fees.** Zcash uses **ZIP-317** (conventional fee ≈ `5000 * max(2,
  n_logical_actions)` zatoshis; for a small transparent spend this is ~10,000
  zat = 0.0001 ZEC). The quote's `recommended_gas_rate` is not used: the
  builder always pays the ZIP-317 fee.
- **Testability.** No easy funded-testnet faucet + broadcast path comparable to
  BTC signet / ETH Sepolia. The spend side would ship **unexercised on
  mainnet** — the exact "irreversible loss of funds" the README warns about.
  Coin-selection/fee maths and the verify gate are unit-testable offline; the
  UTXO-scan-and-broadcast loop is not, without funded mainnet ZEC.

## Recommended phasing

- **Phase 0 — destination (`--to ZEC`). DONE.** `ZEC: "ZEC.ZEC"` in the CLI
  asset map, a `t[13]…` `--dest` rule in `addresses.py`, and `ZEC: "zcash"` in
  `pricefeed.py`. Unit-tested (address sanity + CoinGecko id).
- **Phase 1 — Hold + Balance (read-only). DONE.** `chains/zcash.py` derives
  `t1…` at `m/44'/133'/0'/0/x` via the shared `chains/p2pkh.py` (no bitcoinlib
  network registration — BIP32 derivation is network-independent, and the
  two-byte `1CB8` prefix wouldn't fit bitcoinlib's one-byte `prefix_address`
  anyway; golden vectors cross-checked against three independent
  implementations), and `wallet_balance` gap-limit scans via lightwalletd
  (`GetTaddressTxids` answers "ever used?" so used-but-emptied addresses keep
  the scan going; `GetTaddressBalance` prices the hits; no per-address mempool
  view, so pending is always 0). Wired into `cmd_address`, `balance` and
  destination auto-derivation (with a loud receive-only warning). The standard
  test mnemonic's 0/0 address has real 2018-era on-chain history, giving the
  scan an opt-in live guard (`pytest -m network`).
- **Phase 2 — Send / Sweep. DONE.** The bespoke signer landed as
  `chains/zcash_tx.py`: **v5 (ZIP-225) transparent-only** transactions
  with the **ZIP-244** txid and sighash (trees of BLAKE2b-256 digests, the
  root's personalization bound to the consensus branch id) and coincurve ECDSA. Design points:
  - **v5, not v4 or v6**: the signer was first written for v4/ZIP-243
    (simpler, no txid tree), but NU7 (branch id `0x77190ad9`) rejects v4:
    `transaction version 4 not supported by the network upgrade Nu7`. v5
    transparent txs are still mined after NU7, which is where the test anchor
    comes from; v6 brings nothing a transparent spend needs.
  - **The branch id is fetched live** from lightwalletd (`GetLightdInfo`),
    never hardcoded — a stale id after a network upgrade would silently
    invalidate every signature (it is baked into the sighash
    personalization). A test pins that a wrong branch id fails verification.
  - **Correctness is anchored to a real mainnet tx** mined after NU7 (txid
    `86b61c67…3a5b15`, two inputs and an OP_RETURN): it round-trips
    byte-identically through the parser/serializer, its txid equals *our*
    ZIP-244 tree hash, and both embedded ECDSA signatures verify against *our*
    ZIP-244 digest, which commits to every input's amount and script — proving
    the implementation matches what real Zcash wallets sign, not merely our
    reading of the spec.
  - **Fees are ZIP-317** (`coins.zip317_fee`: 5000 zat × max(2, inputs,
    outputs) logical actions), with coin selection sharing the same greedy
    core as the BTC/DASH vbyte model. Transactions set `nExpiryHeight` =
    tip + 40, so an unmined spend expires instead of lingering.
  - The verify gate is the chain-agnostic `verify_btc_send` over outputs
    re-extracted from the serialized bytes; UTXOs come from
    `GetAddressUtxos`, broadcast via `SendTransaction` (a zero errorCode is
    the node's mempool acceptance). Opt-in mainnet self-sweep test:
    `SWAPSACK_ZEC_MNEMONIC`, see `docs/testnet.md`.
- **Phase 3 — From (swap source) + Liq. DONE.** The Phase-2 builder grew the
  OP_RETURN memo output (v5 transparent txs carry them exactly like Bitcoin;
  the shared 80-byte cap matches zcashd's relay default), and the ZIP-317 fee
  now counts the memo's bytes as logical actions (an 80-byte memo ≈ 3 extra
  actions — undercounting would drop the tx below the conventional-fee floor).
  `swap --from ZEC` and `add-liquidity --asset ZEC` route through the same
  generalized `_swap_from_utxo`/`_liquidity_utxo` CLI paths as BTC/DASH. (Until
  THORChain 3.21 a THORChain LP request was refused up front; both networks
  are allowed now, see the TL;DR.) `--symmetric` is refused for ZEC like any
  UTXO chain: the pairing needs a single sender, and a UTXO tx has none. Gated by the same chain-agnostic swap gate (vault + memo +
  change binding) as the other UTXO chains.

## See also

- `docs/dash.md` — the sibling legacy-UTXO chain (Maya-only); shares the
  data-source and testnet issues (but not the tx-format one).
- `docs/monero.md` — the other "doesn't fit the model yet" chain.
- `README.md` — currency roadmap row for ZEC.
