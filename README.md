# What is this

It's a **Python library** and a **CLI** for holding, sending, receiving and swapping **multiple** cryptocurrencies.

Non-custodial cross-chain swaps are supported via [THORChain](https://thorchain.org/), [Maya](https://www.mayaprotocol.com/) and [Chainflip](https://chainflip.io/); same-chain ETH-token swaps additionally route through [CoW Protocol](https://cow.fi/)'s keyless intent API.

⚠️ This project is vibed-up ... what could possibly go wrong?

**Don't use this wallet for more funds than what you can afford to lose**.  Bugs in the code may easily cause **irreversible loss of funds**.  Even if all the code is perfect, consider that this is a **hot wallet**, an attacker that gains a foothold on the computer running this wallet software may potentially manage to drain the funds in the wallet.

The rest of this document is partially AI-generated.

## Installation

```
make install
```

This auto-detects `uv`, `pipx`, or `pip` and installs the `swapsack`
binary on your PATH. Then run `swapsack --help`.

## Features

The wallet is still under rapid development as of 2026-07-10.  Missing features and currency support will be prioritized by personal need and by issues/PRs received.  Here is the "current status" of (partially) supported currencies (✅ = working, ◑ = partial, blank = not yet):

<!-- REMEMBER when editing: there is another table further down that also needs to be updated -->

| Currency  | Hold | Bal | To  | From | Send | Sweep | Liq | Track |
|-----------|:----:|:---:|:---:|:----:|:----:|:-----:|:---:|:-----:|
| BTC       |  ✅  |  ✅ |  ✅ |  ✅  |  ✅  |  ✅  |  ✅ |  ✅   |
| ETH       |  ✅  |  ✅ |  ✅ |  ✅  |  ✅  |  ✅  |  ✅ |  ✅   |
| USDT-ETH  |  ✅  |  ✅ |  ✅ |  ✅  |  ✅  |  ✅  |  ✅ |  ◑   |
| USDC-ETH  |  ✅  |  ✅ |  ✅ |  ✅  |  ◑   |  ✅  |     |  ◑   |
| TRX       |  ✅  |  ✅ |  ✅ |  ✅  |  ✅  |      |  ✅ |       |
| USDT-TRON |  ✅  |  ✅ |  ✅ |  ✅  |  ✅  |  ✅  |     |       |
| BNB       |  ✅  |  ✅ |  ✅ |  ◑   |  ◑   |  ◑   |  ◑  |  ✅   |
| USDT-BSC  |  ✅  |  ✅ |  ✅ |  ◑   |  ◑   |  ◑   |  ◑  |  ◑   |
| USDC-BSC  |  ✅  |  ✅ |  ✅ |  ◑   |  ◑   |  ◑   |  ◑  |  ◑   |
| LTC       |      |     |  ✅ |      |      |      |     |       |
| DOGE      |      |     |  ✅ |      |      |      |     |       |
| BCH       |      |     |  ✅ |      |      |      |     |       |
| ATOM      |      |     |  ✅ |      |      |      |     |       |
| XRP       |      |     |  ✅ |      |      |      |     |       |
| ADA       |  ✅  |  ✅ |  ◑  |  ◑   |  ◑   |  ◑   |  ◑  |       |
| ETH-ARB   |  ✅  |  ✅ |  ✅ |  ◑   |  ◑   |  ◑   |  ◑  |  ✅   |
| USDC-ARB  |  ✅  |  ✅ |  ✅ |  ◑   |  ◑   |  ◑   |  ◑  |  ◑   |
| AVAX      |  ✅  |  ✅ |  ✅ |  ◑   |  ◑   |  ◑   |     |  ✅   |
| USDC-AVAX |  ✅  |  ✅ |  ✅ |  ◑   |  ◑   |  ◑   |  ◑  |  ◑   |
| USDT-AVAX |  ✅  |  ✅ |  ✅ |  ◑   |  ◑   |  ◑   |     |  ◑   |
| DASH      |  ✅  |  ✅ |  ✅ |  ✅  |  ◑   |  ◑   |  ✅  |  ✅   |
| ZEC       |  ✅  |  ✅ |  ✅ |  ✅  |  ◑   |  ◑   |  ✅  |       |
| CACAO     |  ✅  |  ✅ |  ✅ |  ◑   |  ◑   |      |     |       |
| RUNE      |  ✅  |  ✅ |  ✅ |  ◑   |  ◑   |      |     |       |

### Features explained

* **Hold** — derive an `address`, hold a balance, receive funds
* **Bal**  — show the `balance`: one aligned sheet of native coins, tracked tokens like USDT, and any THORChain/Maya liquidity positions, each row valued and totalled (see below)
* **To**   — use as a `swap` *destination* (for a currency whose address the wallet can't derive yet, give an external one via `--dest`)
* **From** — use as a `swap` *source* (the asset you spend). ◑ = the native swap-from for CACAO/RUNE (a Cosmos `MsgDeposit`, no inbound vault) is implemented + gated + unit-tested, and the underlying `MsgDeposit` build/sign/broadcast is now **mainnet-proven** on Maya (the symmetric LP leg of [docs/live-session-2026-08-16.md](docs/live-session-2026-08-16.md)) — but the swap variant's own memo/destination binding has not itself broadcast, and on THORChain only RUNE-only LP adds have; there is no Maya/THORChain testnet wired up. The same ◑ covers ARB (Arbitrum signing and broadcast are proven by LP deposits, but no ARB swap has gone out), AVAX (implemented, never broadcast) and ADA (vault + CIP-20 metadata memo, Maya-only, over its bespoke signer). DASH (vault + OP_RETURN memo, Maya-only) is proven: a swap to BTC had gone through by 2026-12-17. ZEC (vault + OP_RETURN memo over its bespoke signer, THORChain or Maya) is ✅: a swap from ZEC through Maya went out on 2026-12-13; through THORChain the same vault deposit is proven by LP adds and withdraws, not yet by a swap
* **Send** — `send` to an external address (a plain transfer, no swap). ✅ = implemented and tested; ◑ = USDC-ETH rides the *same* ERC-20 send path as USDT-ETH (only the contract/decimals differ) but isn't separately covered by a test; the native CACAO/RUNE Cosmos `MsgSend` is implemented + unit-tested (protobuf byte-exact vs cosmpy, signature verified) but its broadcast is **unproven on mainnet** — there is no Maya/THORChain testnet wired up; and the DASH legacy send shares the BTC build/gate/sign path and is unit-tested (signatures verified); its broadcast has carried a mainnet LP deposit, but a plain send has not gone out (no Dash testnet — an opt-in mainnet self-sweep test exists, see docs/testnet.md); ZEC rides a bespoke v5/ZIP-244 signer (bitcoinlib can't sign Zcash) whose txid and sighash are verified against a real mainnet transaction; the signer and its broadcast are proven by a Maya LP withdraw (2026-12-01), but no plain ZEC send has gone out; ARB and AVAX ride Ethereum's own native/ERC-20 send paths with only the chain id and contracts changed (unit-tested against their own gates; ARB's signer is proven by LP deposits, but no plain ARB send has gone out, and nothing AVAX has)
* **Sweep** — `--amount max` sends the maximum amount. ✅ = works: UTXO and token sweeps end at 0 (a token's gas is paid in the native coin); **native account coins (ETH/AVAX/TRX) intentionally retain a small gas reserve** — the fee is only known at send time, and you *want* some left to move tokens or swap later, so the wallet warns rather than draining you to 0. ◑ = DASH/ZEC sweeps end at 0 like BTC, and the ARB/AVAX ones behave exactly like ETH's, but none of them has been swept on mainnet yet (see the send caveats above). Blank = not yet (native TRX).
* **Liq**  — `add-liquidity` and `withdraw-liquidity` provide/withdraw liquidity, single-sided by default and *two-sided* with `--symmetric` (EVM assets only, pairing with your own RUNE/CACAO), now including ERC-20 tokens (e.g. USDT-ETH on Maya, via the router). DASH LP is Maya-only (`--backend maya`, pairs with CACAO) and ZEC LP runs on THORChain (the default, pairs with RUNE) or Maya; both are ✅: adds and withdraws have been tested on mainnet (the ZEC withdraw on Maya on 2026-12-01, the first v5 ZEC transaction, and on THORChain on 2026-12-13, with `--address`; the DASH withdraw by 2026-12-17). ◑ = ADA LP is Maya-only too; its add is proven (2026-10-23), its withdraw not yet; ARB LP is likewise Maya-only, and a symmetric ETH-ARB add plus a single-sided and a symmetric USDC-ARB add are proven, their withdraws not yet. AVAX pools exist only on THORChain, which pauses LP deposits per pool: as of 2026-10-25 native AVAX and USDT-AVAX are paused, hence blank (`add-liquidity` refuses up front and names the mimir key), while USDC-AVAX is open and so ◑ — implemented, but no AVAX add has been broadcast yet. Experimental; see below.

* **Track** — `status <txid>` shows what a transaction did on-chain, a plain send included. ◑ = a token call is named, but its recipient and amount are not decoded. Swaps are tracked from any source, by the swap protocol; this column is about the chain itself

Other features:

* `quote` — read-only price preview for any supported asset
* `status` — track a swap by its inbound txid. For a BTC or DASH hash it also prints what the transaction did on-chain (inputs, each output, change, fee in sats and EUR) — so a plain `send`, which no swap vault ever observes, still shows something useful instead of an empty stage list. An `0x` hash is looked up on Ethereum, Arbitrum, Avalanche and BSC instead (`--eth-rpc`/`--arb-rpc`/`--avax-rpc`/`--bsc-rpc` pick the nodes): pending, succeeded or **reverted**, sender, the address called, the native coin sent with it, fee, and what the call was — a Chainflip vault swap, a THORChain/Maya deposit and its memo, a token transfer or approval. A token call is named, not decoded: for an ERC-20 transfer or approve, or a router deposit, `to:` is the contract and `value:` the native amount (usually zero), not the token's recipient or amount. If a chain's node cannot be asked and no other chain has the hash, `status` says the EVM lookup was incomplete and exits 1 rather than guessing. **Chainflip swaps are tracked too**, keyed by that same deposit txid (a vault swap leaves no channel or order id behind): it reports Chainflip's own state, what went in, what came out and the payout transaction — or, if the price moved and fill-or-kill sent the deposit back rather than filling worse, that it was refunded and for how much, not a payout still pending. That lookup runs before the THORChain/Maya one, because a Chainflip deposit is invisible to those and their honest "not observed" reads as *your money went nowhere*. An amount in an asset this wallet has no key for (SOL, DOT, …) is shown in base units and labelled, rather than scaled by guessed decimals. Chainflip witnesses a deposit only **after it confirms**, so in the window right after broadcasting one — when you are most likely to ask — it answers 404; `status` then decodes the deposit's own OP_RETURN instead and reports which published protocol vault was paid, how much, the destination the payload names and the floor it enforces. That needs no service to be up; a payload paying an address the current vault list does not publish is flagged (vaults rotate every few days, so this is a reason to check, not proof the swap failed). An EVM vault swap is read the same way out of its Vault call — amount, whether it called the Vault the protocol publishes, destination, the encoded minimum price times the deposit (Chainflip's flat fees come off that, so the guaranteed minimum is lower) and refund address — and a call that reverted is reported as final: nothing was deposited, so nothing will be witnessed. Every view that names a settling protocol opens with a **`backend:` line**, and the on-chain view says which protocol an `OP_RETURN` belongs to rather than calling all of them a "swap/LP memo". The THORChain/Maya and CoW views are a short summary — what went in, which stage the swap is waiting on, what came out (or is planned, or was refunded) and the payout tx; **`--json`** prints one JSON document instead — the `backend` that answered and the protocol's own body (`status`, `order`, `swap` or `native_tx`), and for a BTC, DASH or EVM txid what the transaction did under `onchain` (an `OP_RETURN` payload or EVM calldata as hex; EVM wei amounts as decimal strings, since they exceed what a JSON double holds exactly) — with every human-readable line on stderr, so `status H --json | jq` works on every path.
* `--backend auto` — compares **THORChain + Maya + CoW + Chainflip** (CoW only quotes same-chain ETH-token pairs) and routes to the best price (`quote`, `swap`). `--backend cow` forces it: a same-chain USDT-ETH/USDC-ETH/ETH swap settles via a signed EIP-712 order (no vault, no memo) instead of THORChain/Maya's two-pool-leg route — see [docs/backends.md](docs/backends.md). `status <order-uid>` tracks a submitted CoW order (auto-detected by its 56-byte uid shape, vs. a chain txid).
* `--backend chainflip` — an independent cross-chain protocol, so it keeps working when THORChain and Maya halt together (as they did on 2026-08-18 — see [docs/halt-alternatives.md](docs/halt-alternatives.md)). It settles as a *vault swap*: the swap's parameters travel in your own transaction, with no broker, no deposit channel and nothing registered on your behalf. That takes two shapes. **From BTC**, one ordinary Bitcoin transaction paying a protocol vault, with the destination and a minimum-output floor in its OP_RETURN. **From ETH, ARB or their USDC/USDT**, a call into the protocol's Vault contract (plus an `approve` for a token), with the destination and a minimum-*price* floor in its arguments. Either way the gate decodes those bytes **itself** before signing and checks they pay your address, refund to your address, clear your floor, and carry no broker/boost/affiliate fee; the vault must appear in the list the chain publishes. Destinations are the assets the gate can re-derive an address for — the EVM ones (ETH/ARB native and USDC/USDT) from any source, TRX and USDT-TRON, also from any source, and **BTC from an EVM source**, whose address the protocol carries verbatim. A swap *from* Tron is quoted but not executed there, and `auto` routes around it while *saying so* when it was the cheaper route. `--amount max` can't be a vault swap *from BTC* — Chainflip needs a change output above dust to refund to — but is fine from an EVM source. See [docs/chainflip-effort.md](docs/chainflip-effort.md) and [docs/chainflip-evm.md](docs/chainflip-evm.md).
* `swap --tolerance-bps N` — raise the slippage/fee tolerance (default 300 = 3%). Small or thinly-traded swaps whose fees exceed the default are *refused* by THORChain; the wallet aborts with a clear message instead of a traceback, and you can opt into a wider tolerance here.
* **cost breakdown** — `quote` and `swap` itemise what you lose: the slip/swap (liquidity) fee, the flat outbound fee, and the quoted total (with `bps`), plus the inbound (source-chain) tx fee shown separately. On THORChain the *liquidity fee is the slippage* — the two are one number, not two.
* **`Market:` block** — by default `quote`/`swap` also compare the quoted output against a public spot price (CoinGecko), surfacing the *total* realised cost including the pool-vs-market spread arbitrageurs capture (which the protocol's own fee fields don't include). Three lines: a source header, the per-asset comparison (`~X DEST at spot → ~N bps total vs market`), and the estimated absolute loss in **EUR**. Best-effort: silently dropped if the feed is unreachable or the asset isn't mapped (the EUR line is dropped if the feed has no EUR price). Disable with `--no-price-check`, which is accepted by every command that prices anything (`quote`, `swap`, `send`, `add-liquidity`, `withdraw-liquidity`, `status`, `balance`) and suppresses the request itself, not merely its output — the lookup would otherwise tell a third party that you are about to spend that asset.
* **Streaming swaps** — a large swap is spread over blocks (sub-swaps), so that each hits the pool smaller and slips less. THORChain does this by itself, and on Maya it is the default whenever it saves more than 10 bps *and* more than €0.20 (only the 10 bps count with `--no-price-check`, or when there is no price); 0.3 BTC→ZEC on Maya gained 340 bps from it. The tradeoff is time: `quote` prints the estimated duration, during which your funds are in flight. A streamed swap has a price limit too, from `--tolerance-bps`; sub-swaps that miss it are refunded, and `swap` prints the limit as `floor:`. `--no-stream` forces one single swap, `--stream-interval N [--stream-quantity M]` forces streaming with `N` blocks between sub-swaps. CoW and Chainflip do not stream, and compete on their ordinary price. See [docs/streaming.md](docs/streaming.md).
* Transaction listings are not supported yet.

**The balance sheet.** `balance` prints one aligned table once every chain has
answered (progress goes to stderr, so the table on stdout stays a table):

```
BTC                       0.00000000      €0.00  2 used addresses
  +LP maya BTC.BTC       ~0.00162822    €159.57  deposited ~0.00162545; 0.00001600 via CACAO
ETH                       0.05606159    €173.79  0x…
USDC-ETH                 40.94348000     €35.21

spendable                               €217.60
liquidity                             €10879.47  not spendable; gross of exit fees
total                                 €11097.07
zero: USDT-ETH, ETH-ARB, USDC-ARB, AVAX, USDC-AVAX, USDT-AVAX, BNB, DASH, RUNE
```

* **Liquidity is totalled apart from spendable funds.** An LP position is not
  liquid and its redeemable figure is gross of exit fees, so it is never folded
  into one number that reads like cash. A `~` marks an amount that includes the
  RUNE/CACAO side repriced at the current pool rate.
* **A row that cannot be priced is named, never counted as zero** — a total that
  quietly omits something is worse than no total.
* **Rows worth nothing collapse** into the trailing `zero:` line, so nothing
  vanishes without being named. `--zeros` gives each its own row.
* `--unit` denominates the value column and the total (`EUR` `USD` `USDT` `USDC`
  `BTC` `ETH` `SATS`; the dollar stablecoins price in USD, as CoinGecko has no
  stablecoin rate). `--no-price-check` makes **no** price request at all — one
  lookup would otherwise tell a third party every asset this wallet holds — and
  prints the amounts alone. A price feed that fails costs you the value column
  and nothing else.
* `--lp-yield` adds one block per liquidity position after the sheet: its adds
  and withdraws (each valued in the pool's asset at that day's pool rate, and
  in `--unit` at that day's price), the **fee yield** net of price moves, the
  value now, the net result in the asset and the **P/L since the first
  deposit** in `--unit`. Unusual days get a `!` line. A pool-wide loss (the
  value index falling more than 0.5 % in a day, as in an exploit) and an
  unexplained jump (more than 1 %) are not plausibly fees and are kept out of
  the yield; a repricing (the pool's price moving more than 20 % in a day) is
  only pointed out, and that day's fees count. The member address is shortened
  on the header, so two positions in one pool can be told apart. The history
  comes from the network's public Midgard, which sees the position's address
  (as the node lookups already do). Each flow's price comes first from your
  saved `balance` sheets (`~/balance*`, the € column, only files named
  `….YYYY-MM-DDTHHMM`; set `[prices] snapshots` in `config.toml` to look
  elsewhere) and from prices fetched on earlier runs
  (`~/.cache/swapsack/prices.jsonl`, `[prices] cache`; prices only, no amounts
  or addresses), and only then from CoinGecko, which sees the coin and whole
  days, not the time of a flow. How close a sample must be depends on age and
  movement: within the hour for the last day, a day for a stable price within
  90 days, a week for a stable older one; a moving price gets an hourly window.
  At most `--max-price-requests` (default 5, `[prices] max_requests`) go out
  per report, and none after CoinGecko refuses one (HTTP 429 or 503); what is
  left reads `n/a`, and a later rerun gets further. A figure that
  cannot be stated reads `n/a` with the reason on a `?` line: a history that
  does not add up to the position's units, the request limit, or a flow older
  than the 365 days the keyless price feed reaches back. Yield is counted per
  day, so the day of an add earns nothing and the day of a withdraw counts in
  full.
  Positions you have **fully withdrawn** are reported too, after the open
  ones: the header gives the span they were held (`2026-03-01 to
  2026-06-01, closed`), `now` reads `closed`, the fee yield covers the days
  units were held, and the P/L is the **realised** one, what came out
  against what went in, each at its own day's price. No node lookup finds
  such a position, so `--lp-yield` walks the whole Midgard history of every
  address `balance` probed for positions and reports a pool whose units net
  to zero outside the open positions. A withdrawn position is
  told apart from an open two-sided one that shares its asset address and
  pool by the memos, and gets its own block. That is one walk per address per
  network: an address probed on both THORChain and Maya (a BTC address, say)
  is walked at both public Midgards. **Privacy:** the node lookups already
  disclose each address, but one by one; this hands each Midgard operator
  every probed address in one burst, so they can see the addresses belong
  together. `--no-lp-withdrawn` skips the walk: only the open positions'
  own keys go to Midgard, and withdrawn positions are not reported.

**Liquidity (experimental).** `add-liquidity` / `withdraw-liquidity` add or
remove liquidity on a THORChain pool.  By adding liquidity one will earn a share of that pool's swap fees, but it's not without risks.  As of 2026-06-28 THORChain rejects new liquidity for all assets, probably due to a switch to protocol-owned liquidity (POL).  It's still possible to use `add-liquidity --backend maya`.

A single-sided **BTC, DASH or ZEC** position belongs to the address that sent
the add, and only a withdraw sent *from that address* reaches it.  An add is
therefore spent from a single address, and its change goes back there: the one
with the most to spend, or the one you pick with `--address` (to top up a
position, say).  `--amount max` with coins on several addresses needs
`--address`, or the coins gathered on one address first.

If the holding address has too little all the same (after `--amount max`, a
`send` or `swap` that spent its coins, or an add made by an older version),
`withdraw-liquidity` sends nothing, names the address and suggests a `swapsack
send` to fund it first.  If several of your
addresses hold a position in the pool, pick one with `--address`; each takes
its own withdraw, and the summary you confirm names the positions it leaves
untouched.  ADA needs none of this, since its liquidity always uses your first
address and keeps the change there.

For bigger amounts, *double-sided* (symmetric) liquidity is preferable to
single-sided: it enters at the current pool ratio and so takes **no entry
slip**.  `add-liquidity --symmetric` does this, currently for **EVM assets
(Ethereum and Arbitrum)** — see below for what it costs you in exchange.

### Symmetric liquidity (two-sided)

```sh
swapsack add-liquidity --asset USDC-ETH --amount 100 --symmetric --backend maya
```

A symmetric add is **two linked deposits**: the asset leg goes to the inbound
vault with memo `+:POOL:<your maya1/thor1 address>`, and the protocol leg is a
native RUNE/CACAO `MsgDeposit` with memo `+:POOL:<your asset-chain address>`.
The protocol pairs them by matching each memo's referenced address against the
*other* leg's observed sender.  You supply `--amount` for the asset side; the
RUNE/CACAO amount is computed from the live pool ratio and must already be in
your own wallet (`swap --to CACAO --dest maya1…` is how you get it).

What you get and what it costs:

* **No entry slip** — you enter at the pool's current ratio instead of making
  the pool rebalance around a one-sided deposit.
* **It does *not* reduce your RUNE/CACAO exposure.**  A single-sided add ends up
  ~50% exposed to the settlement asset anyway once the pool rebalances.  On a
  stablecoin pool that means half a nominally dollar-stable position is a
  small-cap protocol token either way — go in knowing that.
* **Two irreversible transactions on two chains.**  Both legs are built and
  gated before *either* is broadcast, and the CLI refuses to send anything if
  either gate fails.  The protocol (cheap, fast, native) leg goes first, so a
  failure there leaves nothing live.  If the asset leg then fails, the position
  is genuinely half-added and the CLI says so loudly, with the live txid — wait
  for the protocol to refund the unpaired leg before retrying.
* **EVM assets only** (Ethereum and Arbitrum).  The pairing depends on the asset
  leg having one unambiguous sender, which an account-model chain has and a UTXO
  transaction does not (the `vin[0]` convention is an assumption no testnet
  exists to verify).  `--amount max` is refused for the same reason the amount
  must be definite: the pair leg is derived from it.
* THORChain has LP deposits paused pool by pool (`PAUSELPDEPOSIT-*`: on
  2026-10-22 BTC, ETH, ETH.USDC and every AVAX pool, among others), so
  symmetric works on **Maya** (asset + CACAO) today; the CLI aborts with the
  mimir key if you aim it at a paused pool.  On **RUNE** the `MsgDeposit` itself is proven by RUNE-only
  (`--protocol-only`) adds, but no symmetric RUNE add has been broadcast.
* **Exiting works the same way you got in — from the protocol side.**
  `withdraw-liquidity` looks up which kind of position you hold and, for a
  symmetric one, triggers the withdraw with a dust `MsgDeposit` on
  Maya/THORChain instead of a transaction on the asset chain (that is where the
  protocol files the position, so an asset-chain trigger would find nothing).
  Nothing to pass: `swapsack withdraw-liquidity --asset USDC-ETH --backend maya`
  picks the right one.  Both sides come back proportionally — the asset to your
  asset address, the CACAO to your `maya1…`.
* **Withdraws stop while the network pauses LP or halts the chain.**  A
  per-pool deposit pause (`PAUSELPDEPOSIT-*`) leaves withdraws open, but a
  general one (`PAUSELP`, `PAUSELP<chain>`) or a halted chain makes the node
  refuse them, with the trigger's fee spent all the same; on 2026-11-30
  THORChain had every LP action paused.  `withdraw-liquidity` checks first and
  refuses, naming the reason.
* **On Maya, a two-sided position can leave wholly as CACAO:**
  `withdraw-liquidity --backend maya --protocol-only`.  Nothing then has to be
  signed on the asset's chain, so it also works while Maya has only *trading*
  or *signing* halted there, when an ordinary withdraw is refused because the
  asset side could get stuck.  Converting the asset side costs slip; the
  summary shows about how much CACAO you get.  A one-sided asset position is
  always paid in its own asset and has to wait.  Not yet tried with real
  funds, so start with a small `--bps`.  An add still waiting for its other
  leg is returned as it came, so the option refuses one whose asset leg has
  arrived.

See [docs/liquidity-symmetric.md](docs/liquidity-symmetric.md) for the
mechanics and the full safety protocol.

### CACAO alone (no asset)

There are two ways to put CACAO to work without adding anything else.  A
CACAO Pool deposit was proven on mainnet on 2026-10-22 and a partial withdraw on
2026-11-20; the `--protocol-only` add is still **mainnet-unproven** for CACAO (a
RUNE-only add has been done on THORChain), so start small.

```sh
# 1. CACAO into one pool: --amount is CACAO here, not the pool's asset
swapsack add-liquidity --asset BTC --amount 100 --protocol-only --backend maya
# 2. Maya's CACAO Pool: a share of the protocol-owned liquidity in every pool
swapsack cacao-pool-add --amount 100
swapsack cacao-pool-withdraw --bps 10000
```

* `--protocol-only` deposits CACAO with the plain `+:POOL` memo.  It takes
  entry slip like a single-sided asset add, and the position **withdraws
  entirely as CACAO**: you never hold the pool's asset.  The exception: if
  your `maya1…` address already holds a symmetric position in that pool, the
  CACAO joins it (the CLI says so).  `withdraw-liquidity`
  finds it and triggers from the `maya1…` side, as for a symmetric position.
  If you also hold a single-sided position of the asset in the same pool,
  `withdraw-liquidity` takes the CACAO-side one, unless you name the asset
  address with `--address` (BTC, DASH, ZEC and ADA only).
* The **CACAO Pool** has no pool of its own: the protocol spreads it across
  every pool, so you carry impermanent loss against all of them in proportions
  you do not choose.  A withdraw is refused for
  `CACAOPOOLDEPOSITMATURITYBLOCKS` (302400 blocks, about 21 days) after your
  *last* deposit, and a new deposit restarts that lock for the whole share;
  the CLI checks this before broadcasting.  `balance` shows the share under
  CACAO.
* THORChain's **RUNEPool** is the same thing for RUNE: `rune-pool-add` and
  `rune-pool-withdraw`, locked for `RUNEPOOLDEPOSITMATURITYBLOCKS` (432000
  blocks, about 30 days), and also refused from the block height in
  `RUNEPOOLHALTDEPOSIT` / `RUNEPOOLHALTWITHDRAW`.  RUNEPool providers have
  spent long periods at a loss, a reserve backstop can block every withdraw at
  once, and no RUNE transaction has been broadcast by swapsack yet.
* A refused pool withdraw still gets a txid and costs the fee, so the
  `*-pool-withdraw` commands watch the share for about a minute afterwards and
  warn if it did not shrink.

## Currency roadmap

It's on the roadmap to support the union of the currency sets
supported by the available swapping backends. **Support**:
full = every feature working, partial = some features working, none =
planned. Listed in recommended implementation order; see the
capability grid above for the per-feature detail.

<!-- REMEMBER when editing: there is another table further up that also needs to be kept in sync -->

| Currency | What it is | Family | Support | Track | Notes |
|---|---|---|:--:|:--:|---|
| BTC | Bitcoin | UTXO | full | ✅ | |
| ETH | Ethereum | EVM | full | ✅ | |
| TRX | TRON | TRON | partial | | `send` done; sweep pending |
| BSC / BNB | BNB Smart Chain | EVM | partial | ✅ | **THORChain-only** (Maya has no BSC pools). Hold, balance, destination (auto-derived — it *is* your ETH address), send/sweep and swap-**from**, for native `BNB` and the BEP-20 `USDT-BSC`/`USDC-BSC`. Single-sided THORChain liquidity goes through the shared EVM path, with the same mimir pause guard: on 2026-10-22 deposits were open for `BSC.USDT`/`BSC.USDC` and paused for `BSC.BNB`, unchanged on 2026-11-11. Proven on mainnet 2026-10-22: a swap *to* BNB, and a `USDT-BSC` liquidity add (approve + router deposit). Partial because send/sweep, swap-**from** and LP withdraw are still **mainnet-unproven**. Depth on 2026-11-11: `BSC.BNB` ~2.2k BNB, `BSC.USDT` ~74k, `BSC.USDC` ~32k |
| USDT-ETH | Tether | ERC-20 token | full | ◑ | `send` + single-sided liquidity (Maya, via router) done |
| USDT-TRON | Tether | TRC-20 token | partial | | `send` done |
| USDT-BSC | Tether | BEP-20 token | partial | ◑ | Hold, balance, destination, `send`/sweep and swap-**from**, via `chains/bsc.py` and the shared ERC-20 path. **18-decimal**, unlike its 6-decimal ETH/AVAX namesakes. THORChain-only. Liquidity add proven on mainnet (2026-10-22); send/sweep and swap-**from** still **mainnet-unproven** |
| USDT-AVAX | Tether | ERC-20 token | partial | ◑ | Hold, balance, destination, `send`/sweep and swap-**from**, through the shared ERC-20 path; nothing has been broadcast on Avalanche yet. **THORChain-only**, and its LP deposits are paused |
| USDT-SOL | Tether | SPL token | none | | Not currently available on THORChain/Maya |
| AVAX | Avalanche C-Chain | EVM | partial | ✅ | **THORChain-only** (Maya has no AVAX pools; Chainflip has no Avalanche). Every feature is wired: hold, balance, destination (auto-derived — it *is* your ETH address), send/sweep and swap-**from**, for native AVAX and for the pooled `USDC-AVAX`/`USDT-AVAX`. C-Chain (`0x…`, EIP-55 checked) only — an X-/P-Chain `X-avax1…` address is refused, since a payout could never credit it. Partial because the spend paths ship **mainnet-unproven**, and because LP is unproven: THORChain pauses LP deposits per pool (2026-10-25: native AVAX and USDT-AVAX paused, USDC-AVAX open) and there is no second network to pair with |
| BASE | Base (ETH L2) | EVM | none | | No adapter yet; the halt that used to block it **lifted** (`BASE.USDC` and `BASE.ETH` both `Available` with `trading_halted: false`, re-checked 2026-11-11). Needs a `chains/avax.py`-shaped subclass plus a `_RULES`/`_EVM_CHAINS` entry. Depth on 2026-11-11 (up from ~2.6 ETH / ~31k on 2026-09-02): `BASE.ETH` ~11 ETH, still thin; `BASE.USDC` ~85k, now on par with `BSC.USDT` |
| ARB | Arbitrum (ETH L2) | EVM | partial | ✅ | **Maya-only**. Every feature is wired: hold, balance, destination (auto-derived — it *is* your ETH address), send/sweep, swap-**from** and liquidity, single- and two-sided. `ETH-ARB` is native ETH on Arbitrum; the ARB *token* pool is `Staged`, not tradeable. `USDC-ARB` is Circle's **native** USDC (`0xaf88d065…`), not the bridged `USDC.e`. Proven on mainnet (checked 2026-11-23): a symmetric ETH-ARB add and a single-sided and a symmetric USDC-ARB add, so Arbitrum signing, the router deposit and the token approve work. Partial because send/sweep, swap-**from** and the LP withdraw are still **mainnet-unproven**. Mind the depth: Maya's `ARB.USDC` pool held ~15.9k USDC on 2026-11-23, so anything above ~€100 slips hard — the `Market:` line shows it |
| USDC | USD Coin (ETH/BSC/AVAX/BASE/ARB) | ERC-20 token | partial | ◑ | ETH, ARB, AVAX and BSC are done — hold, balance, destination, `send`/sweep and swap-**from** — all through the shared ERC-20 path, differing only in contract, decimals and chain id. BASE has no adapter yet |
| LTC | Litecoin | UTXO | partial | | destination only (via `--dest`) |
| DOGE | Dogecoin | UTXO | partial | | destination only (via `--dest`) |
| BCH | Bitcoin Cash | UTXO | partial | | destination only (via `--dest`) |
| ADA | Cardano | Cardano | partial | | **Maya-only** (`--backend maya`/`auto`). Every feature is wired: hold, balance, destination, send/sweep, swap-**from** and single-sided LP (pairs with CACAO). Keys are CIP-1852 base addresses (`addr1q…`), the ones Yoroi/Eternl show for the same words (not a Ledger's); data from the keyless Koios API (`--ada-api`). Spends ride a bespoke signer — anchored to a real mainnet Maya deposit and cross-checked with pycardano in the tests. Receiving and a single-sided LP add were proven on mainnet on 2026-10-23; send/sweep, swap-**from** and the LP withdraw still ship **mainnet-unproven**, hence partial. Only token-free UTXOs are spent, so tokens are never touched; `--max-fee` defaults to 0.5 ADA. Liquidity uses only the ADA on your first address (the one `address` shows), so the add and the withdraw always come from the same place. As a destination, any Shelley `addr1…` via `--dest` (Byron `Ae2…`/`DdzFF…` refused — no verifiable checksum); a base address is 103 chars, too long for the 80-byte OP_RETURN memo a BTC/DASH/ZEC source must use, so reach it from ETH — the CLI refuses up front, and a shorter enterprise address (58 chars) does work from BTC. The pool is shallow (~38,600 ADA); see [docs/cardano.md](docs/cardano.md) |
| DASH | Dash | UTXO | partial | | **Maya-only** (`--backend maya`/`auto`). Every feature is wired: hold, balance, destination, send/sweep, swap-**from** and single-sided LP (Maya, pairs with CACAO). A single-sided LP add is proven on mainnet (checked 2026-11-23), and so are the LP withdraw and swap-**from** (by 2026-12-17); send/sweep still ships **mainnet-unproven** (no Dash testnet; opt-in mainnet test in docs/testnet.md), hence partial. See [docs/dash.md](docs/dash.md) |
| ZEC | Zcash | UTXO | partial | | **THORChain and Maya** (THORChain's pool opened in 3.21 and is shallow, ~22 ZEC; its ZIP-320 `tex1…` vault is paid as plain P2PKH; a single-sided add through it is proven on mainnet); transparent (`t1…`) addresses only. Every feature is wired: hold, balance, destination, send/sweep, swap-**from** and single-sided LP (THORChain pairs with RUNE, Maya with CACAO) — the spend paths ride a bespoke v5/ZIP-244 signer with ZIP-317 fees (bitcoinlib can't sign Zcash), anchored to a real mainnet tx in the tests. A single-sided LP add was proven on mainnet on 2026-10-25, on both THORChain and Maya, with the earlier v4 signer, which NU7 has since retired; the v5 signer was proven on 2026-12-01 by a Maya LP withdraw, and the THORChain LP withdraw and a swap-**from** (through Maya) on 2026-12-13; send/sweep still ship **mainnet-unproven** (no testnet; opt-in test in docs/testnet.md), hence partial. See [docs/zcash.md](docs/zcash.md) |
| RUNE | THORChain native | THORChain | partial | | Hold + balance + destination + `send` (`MsgSend`) + swap-**from** (`MsgDeposit`) done — reuses the shared Cosmos-SDK adapter (RUNE is 1e8). RUNEPool (`rune-pool-add`/`-withdraw`) and a RUNE-only add (`add-liquidity --protocol-only`) are wired. The `MsgDeposit` is proven on mainnet by RUNE-only (`--protocol-only`) adds to three THORChain pools (checked 2026-11-23) and by a partial withdraw of one of them, paid out in RUNE (2026-11-26); `send`, swap-**from**, RUNEPool and symmetric RUNE adds are still unproven (no testnet); see [docs/cacao.md](docs/cacao.md) |
| CACAO | Maya native | Maya | partial | | **Maya-only**; 1e10 decimals (not 1e8). Hold + balance + destination + `send` (`MsgSend`) + swap-**from** (`MsgDeposit`, no vault) done; CACAO is the **protocol leg of `add-liquidity --symmetric`**, which is wired and **mainnet-proven** ([docs/live-session-2026-08-16.md](docs/live-session-2026-08-16.md)); a CACAO-only add (`--protocol-only`) and the CACAO Pool (`cacao-pool-add`/`-withdraw`) are wired; `cacao-pool-add` was proven on mainnet 2026-10-22 and a partial `cacao-pool-withdraw` on 2026-11-20; the CACAO-only add is still **mainnet-unproven**. The `MsgSend` path behind a plain `send` has still never broadcast; see [docs/cacao.md](docs/cacao.md) |
| ATOM | Cosmos Hub | Cosmos | partial | | destination only. Without `--dest` the payout goes to your own `cosmos1…` address (`m/44'/118'/0'/0/0`, the path Keplr and other Cosmos wallets use) — but swapsack **cannot spend ATOM**, so the swap warns: to move the coins, import the seed into a Cosmos wallet — with your BIP-39 passphrase too, if you set one, which rules out wallets that cannot take one. `swapsack address` prints the `cosmos1…` address, so check it against the wallet first |
| XRP | XRP Ledger | XRP | partial | | destination only (via `--dest`). Classic `r…` addresses only — THORChain rejects X-addresses and `address:tag`, so a payout **cannot carry a destination tag**; never send to an exchange deposit address that needs one |
| SOL | Solana | Solana | none | | Blocked: `SOL.SOL` exists on THORChain but is **halted** (a live quote returns "trading is halted"), so there is nothing to swap against. Chainflip would be the other route — see [docs/chainflip.md](docs/chainflip.md) |
| XMR | Monero | Monero | none | | Coming soon to THORChain pool; doesn't fit the current model — see [docs/monero.md](docs/monero.md) |
| TCY | THORChain reward token | THORChain token | none | | niche; low priority |
| MAYA | Maya governance token | Maya token | none | | Maya-only; niche; low priority |

## Usage

```sh
swapsack --help                              # subcmd --help also works
swapsack init                                # create encrypted keystore
swapsack add-hd --label main                 # import seed (prompted), or:
swapsack add-hd --label test --generate      # generate a fresh seed
swapsack address                             # BTC / ETH / TRON addresses
swapsack balance                             # balances across chains, valued in EUR
swapsack balance --unit BTC                  # …or in BTC / USD / USDT / ETH / SATS
swapsack balance --zeros --no-price-check    # every row, no external price request
swapsack balance --lp-yield                  # …plus fee yield and P/L per LP position
swapsack quote --from ETH --to USDT-TRON --amount 0.02
swapsack swap  --from ETH --to BTC --amount max          # DRY RUN (sweep)
swapsack swap  --from BTC --to USDT-TRON --amount 0.001 --confirm
swapsack swap  --from BTC --to DASH --dest X... --no-stream  # one single swap, even if streaming is cheaper
swapsack swap  --from USDT-ETH --to USDC-ETH --amount 100 --backend cow  # DRY RUN (CoW order)
swapsack send  bc1q...recipient --amount 0.001                 # DRY RUN
swapsack send  bc1q...recipient --amount max --confirm         # sweep + send
swapsack send  0x...recipient --asset ETH --amount 0.01        # native ETH
swapsack send  0x...recipient --asset USDT-ETH --amount max    # sweep tokens
swapsack send  T...recipient --asset USDT-TRON --amount 25     # TRC-20
swapsack send  bitcoin:bc1q...?label=Alice --amount 0.001      # BIP21 URI / QR code
swapsack send  bc1q...recipient --amount 100EUR --my-margin 2%  # 98 EUR worth of BTC
swapsack create-request --asset ETH                            # just your ETH address
swapsack create-request --amount 1000NOK --reuse --qr-out qr.png  # BIP21 URI + QR code
swapsack create-request --amount '100 EUR' --my-margin 2% --reuse --qr-terminal
swapsack bump  <txid>                                          # unstick a BTC tx (DRY RUN)
swapsack bump  <txid> --fee-rate 25 --confirm                  # …at an explicit sats/vB
swapsack history                                               # every BTC tx the wallet touched
swapsack history --asset DASH --json                           # …as JSON, for a spreadsheet
swapsack history --asset TRX                                   # TRON, via TronGrid's index
swapsack utxos                                                 # every output, spent ones included
swapsack utxos --unspent                                       # …only the coins you still hold
swapsack status <txid>                                         # what a transaction/swap did
```

**Listing what happened (`history`, `utxos`).** `history` prints every
transaction that touched the wallet — newest first, mempool at the top — with
the net effect on your balance, the full txid, who else was paid, and the
`OP_RETURN` memo that marks a swap deposit. `utxos` prints the same data sliced
per output instead: every output that ever paid you, each with its derivation
path and either `unspent` or the txid that spent it. Both take `--json`.

Two limits, both deliberate:

* **UTXO chains plus TRX** (`--asset BTC|DASH|ZEC|TRX`, default BTC; `utxos`
  is UTXO-only). TRX `history` reads TronGrid's keyless, rate-limited address
  index (`--trongrid-api`, `$SWAPSACK_TRONGRID`), which therefore learns your
  TRON address, so it asks first (`--yes` skips that); nothing else in the
  wallet talks to it. Only native TRX is
  counted: a TRC-20 transfer shows as the contract call that cost its fee, and
  TRX a contract sends you is not listed. ETH/ARB/BSC talk plain JSON-RPC, which
  has no address history index, so a listing there would mean depending on an
  indexer (Etherscan, Blockscout) that this wallet does not use.
* **ZEC has no `history`.** lightwalletd's address index returns raw
  transactions rather than txids, and the wallet can only parse and hash
  transparent v5 ones, not shielded or v6 transactions. `utxos --asset ZEC` still lists the
  unspent outputs — it just cannot show the spent ones, and says so.

Spent outputs cost no extra requests: an output paying your address can only be
spent by a transaction that also spends *from* that address, so the address
history already names every spender. That inference needs the history to be
complete, so a walk that hits `--limit` (default 500 transactions per address)
is reported as INCOMPLETE rather than passed off as the whole picture.

One limit is *not* detectable, and is worth knowing: both commands list the
addresses the gap-limit scan finds, exactly as `balance` does — the scan stops
after 20 consecutive unused addresses. Coins on an address beyond that gap, or
on a derivation path this wallet does not scan, are missing from these listings
with no warning, because nothing knows to look for them.

Recipients and `--dest` also accept BIP21-style payment URIs (`bitcoin:…`,
`litecoin:…`, `ethereum:…`, …) as pasted from a wallet or QR code. The scheme
must name the chain being spent — a `litecoin:` URI in a BTC send is refused —
and on `send`, an `amount=` in the URI that contradicts `--amount` aborts rather
than picking one. A `--dest` URI's other parameters are ignored: on a swap the
URI cannot know the output amount, so only the address is taken from it.
bech32 and cashaddr addresses (and URIs) may be all-uppercase, as QR codes
carry them, but not mixed-case; they are paid in lowercase. The URI scheme
itself is case-insensitive (`BitcoinCash:q…` is fine), `bitcoincash:`
included. A BCH CashTokens address (`bitcoincash:z…`/`r…`) is paid in its
plain `q…`/`p…` form, which is the same address without the "this wallet
takes tokens" flag. THORChain cannot be handed the token-aware form: it
decodes an `r…` address as a P2PKH one, and the payout would be lost. Nor can
it pay a BCH address with a 32-byte hash (the longer `p…`/`r…` form some
contract wallets use), so a swap to one is refused; use a 20-byte address.

Defaults are `--from BTC --to ETH`. `--confirm` prints the freshly-quoted swap
and asks before broadcasting (`--yes` skips the prompt for automation).

Swaps default to a **dry run** (build + verify + print); `--confirm`
is required to broadcast, and `--yes` skips the interactive
confirmation prompt. Destination addresses auto-derive from the seed;
pass `--dest` to override.


Config via flags or env: keystore `$SWAPSACK_KEYSTORE`
(`~/.config/swapsack/keystore.json`), passphrase
`$SWAPSACK_PASSPHRASE`, Esplora `$SWAPSACK_ESPLORA` (default: try
`blockstream.info`, fall back to `mempool.space` — when the first
stalls *or* rate-limits the request; setting this uses that endpoint
alone, so a throttle there can only be waited out), Ethereum
RPC `$SWAPSACK_ETH_RPC`, TRON API `$SWAPSACK_TRON_API`, BSC RPC
`$SWAPSACK_BSC_RPC`, Dash Insight API `$SWAPSACK_DASH_API`, Zcash
lightwalletd `$SWAPSACK_ZEC_LWD` (gRPC `host:port`), THORChain REST
`$SWAPSACK_THORNODE`.

**UTXO fee target.** BTC/DASH spends aim for confirmation within N
blocks (lower N = faster & pricier). Default is next-block-ish (2);
override per run with `--fee-blocks N`, or set a personal default via
`$SWAPSACK_FEE_BLOCKS` or a config file at
`~/.config/swapsack/config.toml` (`$SWAPSACK_CONFIG` to relocate):

```toml
[fees]
target_blocks = 4   # cheaper/slower; --fee-blocks and $SWAPSACK_FEE_BLOCKS win
```

Precedence: `--fee-blocks` › `$SWAPSACK_FEE_BLOCKS` › config file › default.

**Spending unconfirmed money.** By default only confirmed UTXOs are
spendable — an output still in the mempool can be replaced or evicted, and
whatever you built on it dies with it (no funds lost; the spend simply never
happens). `--allow-unconfirmed` opts into them anyway, on `send`, `swap` and
the liquidity commands. The spend then pays each unconfirmed parent's fee
shortfall on top of its own fee, so the parent+child *package* reaches the
targeted rate — child-pays-for-parent, which is the point: a fee-stuck
incoming transaction gets dragged into a block by the one you are sending
now. Confirmed coins are still selected first, and the extra fee may need a
higher `--max-fee` before the gate will pass it. On BTC your own unconfirmed
change (a parent spending only from this wallet, which nobody else can
replace) only gets a `note:`; the `WARNING:` is kept for someone else's
transaction, whose sender can. The note looks one hop back too: a parent of
yours that itself spent someone else's unconfirmed coins can still be undone
by that sender.

Two things it does not do: it looks one hop back only (a parent that is
itself spending unconfirmed money can leave the package short), and it does
not make a *swap* settle sooner — THORChain, Maya and Chainflip all wait for
their own confirmation count on the deposit regardless. On DASH the flag
spends mempool outputs with no surcharge (no replacement, flat fee rate); on
ZEC it has nothing to act on, and says so.

**Unsticking a transaction you already sent.** Every BTC spend signals BIP125
opt-in replace-by-fee, so `swapsack bump <txid>` can replace one that is sitting
in the mempool with an identical transaction paying more. Identical is meant
literally: the same inputs, the same recipient (or vault) output for the same
amount, the same OP_RETURN memo byte-for-byte — the extra fee comes out of the
change output and nothing else moves, because a THORChain/Maya deposit is
matched against exactly those bytes. The rebuild goes back through the same
verify gate a first-time spend passes, and like every spend it is a dry run
until `--confirm`. The replacement gets a **new txid**; the old one leaves the
mempool.

The fee target is `--fee-rate N` (sats/vB) or `--fee-blocks N` as everywhere
else, floored by what BIP125 requires to relay at all (1 sat/vB of the
transaction's size on top of the old fee). If the transaction spends inputs
whose own parents are still unconfirmed, the bump pays their shortfall too —
raising one transaction's rate is no use while an ancestor holds the package
down.

It is BTC-only and deliberately narrow. It refuses, with the reason, a
transaction that is already confirmed, one that does not signal RBF, one with
inputs this wallet cannot sign, one with no change output to take the bump from
(a `--amount max` sweep), one whose change would drop below dust (it names the
highest rate that *would* fit), and any shape it did not build itself. Dash
implements no mempool replacement at all — deliberately, for InstantSend — and
Zcash's transparent spends do not signal RBF; on both, child-pays-for-parent
(`--allow-unconfirmed`, above) is the only lever. Bumping a *swap* deposit does
not re-quote it: the memo still carries the min-out limit it was quoted at, so a
market that moved on refunds rather than fills.

The quote that named the swap's payout address is gone by the time you bump,
so the summary shows the destination read back out of the memo. Pass
`--dest <address>` to have the gate check it: the memo is parsed (a
Chainflip payload decoded; give a `0x…` address, or `T…` for a payout on
Tron) and must name exactly that address, or for a plain send the
recipient must be it — anything else, an empty `--dest` included, is refused
before signing. The summary's `dest:` line says whether it matched.

**Shell tab-completion** (via argcomplete) for commands, subcommands and
options should need no setup at all: the install ships a completion file into
`<prefix>/share/bash-completion/completions/swapsack` (and
`share/zsh/site-functions/_swapsack`), which bash-completion and zsh find on
their own — including from a venv, `pipx` or `uv tool` tree. Start a new shell
after installing and press Tab.

If nothing happens, your setup is one of the cases that needs a nudge:

- **bash without the bash-completion package.** Install it (`pacman -S
  bash-completion`, `apt install bash-completion`) — its dynamic loader is what
  picks the shipped file up.
- **fish**, which has no such lookup:

  ```sh
  register-python-argcomplete --shell fish swapsack > ~/.config/fish/completions/swapsack.fish
  ```

- **anything else** — register it by hand for the current shell:

  ```sh
  eval "$(register-python-argcomplete swapsack)"   # add to ~/.bashrc to persist
  ```

argcomplete's [global completion](https://github.com/kislyuk/argcomplete#activating-global-completion)
(`activate-global-python-argcomplete`, one hook for every argcomplete-enabled
command) also works: `swapsack` carries the `PYTHON_ARGCOMPLETE_OK` marker that
hook requires.

### Payment requests and amounts in a currency

`create-request` prints what a payer needs: without `--amount`, your
receive address for `--asset`; with it, a payment URI (BIP21 for BTC, DASH and
ZEC, EIP-681 for native ETH, ETH-ARB, AVAX and BNB). `--qr-out FILE.png` (or
`.svg`) writes it as a QR code, and `--qr-terminal` draws one. Both need the `qr`
extra (`segno`); `qrcode` works too if that is what is installed. The URI (or
address) is the only line on stdout; the rate and notes go to stderr.

TRON, Cardano, THOR/Maya and every token have no payment-URI standard that
wallets share. For those, the request is the bare address, and you tell the
payer the amount yourself.

swapsack has a single receive address per UTXO chain, so every request on
BTC, DASH, ZEC or ADA hands out the same one, which links your payments
on-chain. `--reuse` is required there, to say you accept that. Fresh addresses
per request are not done yet.

`--amount` on `create-request` and `send` may be given in a currency:
`100EUR`, `'1000 NOK'`, `100,5NOK`, `1.5kNOK`. The unit must be an ISO 4217
code, which includes troy ounces of gold, silver, platinum and palladium
(`XAU`, `XAG`, `XPT`, `XPD`): another crypto ticker (`10XLM`) is refused. The
dot is always a decimal point, but `1,000`, `1.000` and `12.500` are refused,
since they mean a thousand in some notations and one in others; `1.234 NOK` is
fine. A suffix naming the asset itself (`0.003BTC`, `3mBTC`, `250µBTC`) also
works. A currency takes the prefixes `k` and `M`, the asset `k`, `m` and `µ`
(or `u`).

It is converted at the mean of CoinGecko's, Coinbase's and CoinPaprika's
prices, and refused if any two disagree by more than 2%. A `send` needs at
least two prices; a request makes do with one, with a note. When only one
source answers (CoinGecko's keyless rate limit is the usual reason),
`send --accept-one-source` takes that one price; it is shown before the
confirm, so the option needs the confirm answered at a terminal (not `--yes`,
not piped). A metal is priced by CoinGecko where it can (XAU, XAG) and as a
cross rate: Coinbase's USD price over gold-api.com's for the metal, and
CoinPaprika's over Swissquote's. When only one metal source answers, the two
USD prices make a single cross rate over it, which counts as one source. The
amount is rounded in your favour: up for a request, down for a send. A request is priced when it is made: the URI carries a fixed
crypto amount.

Two margins, because the sign depends on the side you are on:

- `--margin 2%` is literal: 2% more, whether sending or receiving.
- `--my-margin 2%` is in your favour: ask for 2% more, or send 2% less.

`-2%` works for either.

## Related projects

This project started out from a personal need.  When asking Claude Opus to search for existing products, it found nothing.  Later, when searching for the (temporary) name of this package as well as doing research on possible permanent names, different software appeared on the radar.  Here is a comparison:

The CLI / library niche for *non-custodial cross-chain swaps* appears
unoccupied — GUI swap-wallets for phones, web and desktop are plentiful, but the
closest Python packages on PyPI do something else entirely:

- **[`pywallet`](https://github.com/ranaroussi/pywallet)** — a BIP32/HD
  key-and-address *generator* (BTC, ETH, LTC, DASH, DOGE, …). No balances, no
  broadcasting, no network I/O and no swaps; last released 2018. It's a
  key-derivation helper, not a spendable wallet.
- **[`multiwallet`](https://github.com/mflaxman/multiwallet)** — a PyQt5
  **desktop GUI** for *stateless multisig Bitcoin* (airgapped seedpicker +
  PSBT). Bitcoin-only, cold-storage focused, no swaps; last released 2020.

Neither is multi-chain *and* swap-capable from a terminal or as a library, which
is the gap this project fills.

### Name-collision neighbours on GitHub (surveyed 2026-07-08)

Several GitHub projects share a name with this project or live in the same
"crypto swap" search space; none turned out to compete in this niche:

- **[swaponline/MultiCurrencyWallet](https://github.com/swaponline/MultiCurrencyWallet)**
  — the only substantial one (~540 stars, MIT, TypeScript, still active). A
  client-side **web GUI** wallet (BTC, ETH/ERC-20, BSC, Polygon + tokens) with
  a P2P **atomic-swap** exchange and a 0x orderbook, aimed at white-label /
  embedded deployment (WordPress plugin, iframe widgets). Same spirit —
  non-custodial multi-currency wallet with built-in swapping — but a browser
  app rather than a library/CLI, and its swaps need a live counterparty on
  their own orderbook instead of an AMM.
- **[MatthewShelby/swap](https://github.com/MatthewShelby/swap)** — dead and mostly irrelevant.
- **[yoyoemily/crypto-swap](https://github.com/yoyoemily/crypto-swap)** — a
  small Node CLI / LLM-skill wrapper around **LightningEX**
  (`api.lightningex.io`), an instant-exchange service.  0 stars, but the closest in *shape* — swaps driven from a CLI. It holds no
  keys, though: it's an API client for a custodial exchange service, not a
  wallet.
- **ParaSwap-Crypto-Swap** (GitHub org, deliberately not linked) — **SEO spam
  impersonating** the real ParaSwap (whose actual code lives under
  [VeloraDEX](https://github.com/VeloraDEX)): a lone `.github` profile repo
  full of keyword stuffing, with a "GET ParaSwap" button pointing at a
  third-party `github.io` page. Avoid. The *real* ParaSwap/Velora is a
  same-chain EVM DEX aggregator — see below.

### Backend ideas from the survey

Scoped in depth (with live API probes) in [docs/backends.md](docs/backends.md);
the short version:

- **CoW Protocol** — **done** (`--backend cow`/`auto`): same-chain ETH-token
  swaps (where THORChain/Maya are at their worst) via a keyless API and an
  *intent* model (sign a structured EIP-712 order, solvers settle) that fits
  this wallet's verify-gate philosophy — unlike calldata-style aggregators
  (ParaSwap/1inch/0x/LiFi), whose opaque router calldata can't be
  independently gated.
- **Chainflip** — **done for BTC and EVM sources** (`--backend chainflip`, and
  in `auto`): a second *independent* non-custodial cross-chain venue that
  price-competes on BTC/ETH and keeps working when THORChain and Maya halt
  together. Executes as a **vault swap**, which takes the shape of its source
  chain: one Bitcoin transaction paying a protocol vault with the parameters in
  an OP_RETURN, or a call into the Vault contract from ETH/ARB. Quoting still
  covers more pairs than executing — a Tron source prices but does not settle. It also reaches **SOL and DOT**,
  which need wallet keys of their own first.
- **Instant-exchange APIs (LightningEX, ChangeNOW, SideShift, …)** — huge coin
  coverage behind a trivial REST API, but the operator holds your funds
  mid-swap (custodial in flight, occasionally KYC/AML-frozen), which cuts
  against this project's non-custodial premise. Not planned.
- **P2P atomic swaps (à la MultiCurrencyWallet)** — trust-minimized in theory,
  but they require a counterparty/orderbook network; there is no liquidity
  pool to route against.

## Development

```sh
make dev           # set up the environment (uv)
make test          # unit tests (live network tests excluded)
make test-network  # opt-in: read-only integration tests vs live THORChain
make lint          # ruff check + format check
```

The unit suite is **offline by design, and enforced**: `tests/conftest.py`
refuses outbound connections (sockets and grpc channels) in any test not marked
`network`, and names the offending test if one tries. Live I/O belongs behind
`-m network` — a test that quietly makes a real call does not look broken, it
looks flaky, and only when the remote host happens to be down. The guard cannot
see a client that connects from C without a Python socket (or a subprocess), so
`unshare -rn -- uv run --no-sync pytest -q` (after a `uv sync`) is the
belt-and-braces check; the **Tests** workflow runs the unit suite that way.

Most `network` tests are read-only (no funds moved); they guard against THORChain
API drift and stale hard-coded asset strings, and run in CI (the **Integration
(network)** workflow, on push/PR and a daily schedule) in addition to the
release gate.

`tests/test_integration_history.py` is read-only too, and is there for a claim
no offline fixture can settle: `history`/`utxos` work out which outputs are
spent *without* asking the explorer, on the reasoning that a spender of your
output must itself appear in your address's history. That is an assertion about
how Esplora and Insight paginate and index, so the test walks real mainnet
addresses with several pages of history and checks the result against the
explorer's **own** UTXO endpoint. It samples live addresses rather than pinning
one — a pinned address gets spent down or outgrows `--limit` and then passes
vacuously.

The two halves prove different things. Esplora never says who spent an output,
so the BTC comparison tests the inference itself; Insight does report it and
the wallet believes a reported spend over its own inference, so the DASH half
proves the *paging* reached everything — which matters, because Insight's
numeric offset over a newest-first list is the arrangement where an arriving
transaction can shift a whole page out of view. Both skip rather than fail when
an explorer throttles or goes down, and a mismatch is re-checked against a
second read before it is believed, so an address that changes mid-test skips
instead of going red.

One opt-in network test broadcasts a real **TRC-20 transfer on TRON's Nile
testnet** (build → sign → broadcast → confirm → read the memo back on-chain) to
exercise the USDT-TRON deposit mechanics end to end. It is skipped unless a
funded Nile account is provided via env / CI secrets:

```sh
SWAPSACK_NILE_MNEMONIC=...  # Nile account holding the token + some TRX
SWAPSACK_NILE_TOKEN=T...    # a TRC-20 contract (base58) the account holds
SWAPSACK_NILE_RECIPIENT=T...  # optional; defaults to a self-transfer
```

Two more opt-in tests (`tests/test_integration_testnet.py`) prove the **`send`
spending path end to end** on public testnets — build → sign → broadcast →
confirm a real (valueless) transfer, defaulting to a self-send. They skip unless
a funded testnet account our wallet *derives* is provided. The funding
addresses (and faucets) are documented in [docs/testnet.md](docs/testnet.md);
the seeds live only in CI secrets:

```sh
# BTC signet (sweeps the wallet's signet UTXOs to itself; testnet3 is deprecated)
SWAPSACK_BTC_TESTNET_MNEMONIC=...    # a funded account
SWAPSACK_BTC_TESTNET_NETWORK=...     # optional; "signet" (default) / "testnet"
SWAPSACK_BTC_TESTNET_ESPLORA=...     # optional; defaults to blockstream <network>
SWAPSACK_BTC_TESTNET_RECIPIENT=tb1.. # optional; defaults to a self-send

# ETH Sepolia (self-sends 0.001 ETH, chain id 11155111)
SWAPSACK_ETH_SEPOLIA_MNEMONIC=...    # a funded Sepolia account
SWAPSACK_ETH_SEPOLIA_RPC=...         # optional; defaults to a public Sepolia RPC
SWAPSACK_ETH_SEPOLIA_RECIPIENT=0x..  # optional; defaults to a self-send

# DASH — MAINNET (no Dash testnet path; a self-sweep, fee ~450 duffs)
SWAPSACK_DASH_MNEMONIC=...           # a funded mainnet account (keep it tiny)
SWAPSACK_DASH_RECIPIENT=X...         # optional; defaults to a self-send

# ZEC — MAINNET (no Zcash testnet path; a self-sweep, ZIP-317 fee 10000 zat)
SWAPSACK_ZEC_MNEMONIC=...            # a funded mainnet account (keep it tiny)
SWAPSACK_ZEC_RECIPIENT=t1...         # optional; defaults to a self-send
```

## Releasing

Versioning is automatic from git tags (hatch-vcs). Pushing a `v*` tag triggers
`.github/workflows/publish.yml`, which runs lint + the **full** test suite
*including* the live integration tests (`pytest -m network`) and only then builds
and publishes to PyPI via trusted publishing — so a THORChain outage blocks a
release. (Configure trusted publishing once at pypi.org.) `pre-commit` runs ruff
plus a Conventional-Commits message check on commit, and the unit tests plus a
lychee link check on push. Run `make dev` once to install the hooks.

## Refreshing test fixtures

The fixtures in `tests/` are trimmed real responses from the THORChain REST API:

```sh
curl -s "https://gateway.liquify.com/chain/thorchain_api/thorchain/quote/swap?from_asset=BTC.BTC&to_asset=ETH.ETH&amount=178100"
curl -s "https://gateway.liquify.com/chain/thorchain_api/thorchain/inbound_addresses"
```

## Documentation

Deeper topic notes live in [`docs/`](docs/). Most are also linked inline above
where they're relevant; this is the full index:

- [docs/TODO.md](docs/TODO.md) — the running backlog and roadmap (the live source of "what's next")
- [docs/backends.md](docs/backends.md) — swap backends (THORChain, Maya, CoW, and Chainflip)
- [docs/chainflip-effort.md](docs/chainflip-effort.md) · [docs/chainflip-evm.md](docs/chainflip-evm.md) — Chainflip vault swaps: the Bitcoin shape, and the EVM contract call
- [docs/chainflip.md](docs/chainflip.md) — superseded Chainflip notes (deposit channels, broker decision), kept for the reasoning
- [docs/streaming.md](docs/streaming.md) — when a swap is streamed, and how its price limit works
- [docs/liquidity-symmetric.md](docs/liquidity-symmetric.md) — two-sided (symmetric) liquidity mechanics + the two-leg safety protocol
- [docs/dash.md](docs/dash.md) · [docs/zcash.md](docs/zcash.md) — the legacy-UTXO chains (their bespoke signing/fee specifics)
- [docs/cacao.md](docs/cacao.md) — Maya CACAO and the shared Cosmos-SDK adapter (also covers RUNE)
- [docs/monero.md](docs/monero.md) — why XMR doesn't fit the model yet, and the open custody choices
- [docs/testnet.md](docs/testnet.md) — funded testnet/mainnet broadcast tests: addresses to fund and faucets
- [docs/live-session-2026-07-24.md](docs/live-session-2026-07-24.md) · [docs/live-session-2026-08-16.md](docs/live-session-2026-08-16.md) — real-funds mainnet run-throughs. These are what "mainnet-proven" above cites; anything not exercised in one of them has never actually broadcast. The 2026-07-24 run used a throwaway wallet, so it keeps its addresses, amounts and txids; the 2026-08-16 run used a personal wallet and is redacted accordingly

(`docs/code-review-*.md` are dated review snapshots, not reference docs.)
