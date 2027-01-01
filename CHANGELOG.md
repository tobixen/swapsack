# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versioning is derived
automatically from git tags (PEP 440 / SemVer).

## [Unreleased]

### Changed

- **Swaps are streamed by default when that saves money**: on Maya, when it
  gains more than 10 bps and more than €0.20 (THORChain already streams by
  itself). `--no-stream` forces a single swap; `--stream-interval` still
  forces streaming, but no longer rules out CoW and Chainflip, which may be
  cheaper.
- **Swaps streamed with `--stream-interval` have a price limit.** They used
  to accept any price. Now the quote must be within `--tolerance-bps`, and
  sub-swaps that fall further than that below the quote are refunded. `swap`
  prints the least output it accepts on a `floor:` line.
- **`--stream-quantity` without `--stream-interval` is refused** instead of
  having no effect.
- **`status` is short and readable by default; scripts need `--json`.** A
  THORChain/Maya swap or a CoW order used to come back as the protocol's
  whole JSON status body; `status` now says what went in, which stage the
  swap is waiting on (with the time left, or streaming progress), and what
  came out or was refunded, with the payout tx. A script that parsed the
  old output must add `--json`, which prints one JSON document: the
  `backend` that answered and the protocol's body (`status`, `order`,
  `swap` or `native_tx`), plus, for a BTC, DASH or EVM txid, what the
  transaction did on-chain under `onchain` (EVM wei amounts as decimal
  strings, which jq does not round), with every
  human-readable line on stderr. When
  no node could be asked, `status` now says so and exits 1 instead of
  calling the hash "not observed".

### Added

- **`status` shows what a Dash transaction did on-chain**, as it does for BTC:
  inputs, outputs and fee. A hash that Bitcoin has not seen is looked up on
  Dash; `--dash-api` picks the explorer. When Bitcoin's or Dash's explorers
  cannot be asked and no other chain has the hash, it says so and exits 1,
  instead of calling the transaction not observed.
- **Chainflip swaps can pay out on Tron**, in TRX or USDT-TRON, from BTC,
  ETH, ARB and their tokens. They used to be quoted only. `status` and
  `bump` show such a payout as its `T…` address, and `bump --dest` checks
  it. The encoding is checked against mainnet; no such swap has been sent
  yet.
- **`bump --dest <address>`: re-check where a bumped swap pays out.** The
  memo of the deposit being replaced is parsed back (a Chainflip payload
  decoded) and must name exactly that
  address — a plain send must pay it — or the replacement is refused before
  signing. Without `--dest` the summary
  now shows the destination the memo names.
- **`--allow-unconfirmed` tells your own change from someone else's.** On
  BTC a mempool input that is your own unconfirmed change — which only you
  can replace, by bumping it, unless that transaction itself spent someone
  else's unconfirmed coins — now gets a `note:` instead of a `WARNING:`; the
  warning is kept for coins from someone else's transaction, which its sender
  can still replace.
- **`create-request`: payment requests and QR codes.** Prints your receive
  address for `--asset`, or with `--amount` a BIP21 (BTC, DASH, ZEC) or
  EIP-681 (native ETH, ETH-ARB, AVAX, BNB) payment URI, optionally with
  `--label`/`--message`. `--qr-out FILE.png|.svg` and `--qr-terminal` draw it
  as a QR code, with the new optional `qr` extra (segno; qrcode also works).
  `--reuse` is required on UTXO chains, where every request hands out the same
  address.
- **Amounts in a currency, and margins, for `send` and `create-request`.**
  `--amount 100EUR` (or `'1000 NOK'`, `1.5kNOK`; any ISO 4217 currency,
  gold, silver, platinum and palladium included) is converted at the mean of
  CoinGecko's, Coinbase's and CoinPaprika's prices (metals also via
  gold-api.com and Swissquote); `3mBTC` and `250µBTC` work for the asset
  itself. A send is refused unless at least two sources have a price and they
  all agree within 2%; `--accept-one-source` makes do with one, at a terminal
  only. `--margin 2%` asks for or sends 2% more; `--my-margin 2%` asks for
  2% more or sends 2% less. `--margin -2%` works.
- **`status <0x…>` shows what an EVM transaction did.** For an Ethereum,
  Arbitrum, Avalanche or BSC hash, `status` now finds the chain it is on and
  prints whether it is pending, succeeded or reverted, the sender, the address
  called, the native coin sent with it, the fee, and what the call was: a
  Chainflip vault swap, a THORChain/Maya deposit with its memo, a token
  transfer or approval, or a plain transfer. A token call is named, not
  decoded: for an ERC-20 transfer or approve, or a router deposit, the address
  shown is the contract and the amount is the native value (usually zero), not
  the token's recipient or amount. A reverted transaction is called out, since
  it moved nothing but still cost its fee. `--eth-rpc`, `--arb-rpc`,
  `--avax-rpc` and `--bsc-rpc` choose the nodes asked; if one cannot be asked
  and no other chain has the hash, `status` says the lookup was incomplete and
  exits 1. Only the `0x` form is looked up on the EVM chains; a hash copied
  without it is treated as before.

- **`balance --lp-yield`: what each liquidity position earned.** After the
  sheet, one block per THORChain/Maya position lists its adds and withdraws,
  the fee yield in the pool's asset net of price moves, its value now, and the
  profit or loss since the first deposit in `--unit`, each deposit and
  withdrawal valued at its own day's pool rate and price. Days that look like
  a pool-wide loss or an unexplained jump are listed separately and kept out
  of the fee yield; a sharp repricing is listed too. The history comes from
  the network's public Midgard. Prices are taken from your saved `balance`
  sheets and from earlier runs where they suffice, and otherwise fetched from
  CoinGecko, a few requests at most per report (`--max-price-requests`); flows
  older than 365 days cannot be priced there, and the P/L then says `n/a`
  rather than guessing. Fully withdrawn positions get a block too, found in
  the Midgard history of the wallet's addresses: the span they were held,
  the fee yield over it and the realised P/L. `--no-lp-withdrawn` skips that
  search, which shows each Midgard all the probed addresses at once.

- **Cardano (ADA) wallet.** `address` and `balance` show ADA, and it can
  now be sent, swept, swapped from and added as liquidity, through Maya (the
  only network with an ADA pool). The addresses are the ones Yoroi and Eternl
  show for your words and passphrase (not a Ledger's), read through the
  keyless Koios API (`--ada-api` to use another instance). A swap to ADA pays
  your own address unless you give `--dest`; from BTC, DASH or ZEC that
  address is too long for the swap memo, so swap from ETH instead. Outputs
  that hold Cardano tokens are left alone. ADA liquidity uses only the ADA
  on your first address (the one `address` shows). `--max-fee` now defaults
  to 0.5 ADA for ADA. Receiving ADA and adding it as liquidity have been done
  with real funds; sending, swapping from ADA and withdrawing have not yet, so
  start small.

- **`add-liquidity --address`** picks the BTC, DASH or ZEC address to add
  from. An add on these chains is now spent from one address only (by default
  the one with the most to spend), and its change goes back there, as does
  that of a withdraw, so a later withdraw seldom needs that address funded
  first. An add larger than any single address holds is refused; gather the
  coins on one first.
- **`withdraw-liquidity --address`** picks which position to withdraw when
  several of your BTC, DASH or ZEC addresses hold one in the same pool. It
  also reaches a position held by such an address when you have a RUNE- or
  CACAO-side one in that pool too. Before you confirm, it lists the
  positions on your other addresses that the withdraw leaves untouched.

- **`withdraw-liquidity --protocol-only`** takes a two-sided Maya position
  out wholly as CACAO. That also works while Maya has trading or signing
  halted for the asset's chain, when an ordinary withdraw is refused. Not yet
  tried with real funds, so start with a small `--bps`.

- **CACAO liquidity without another asset.** `add-liquidity --protocol-only`
  adds CACAO (or RUNE) alone to one pool; `--amount` is then CACAO (or RUNE),
  and the position withdraws entirely in that token through the usual
  `withdraw-liquidity`. `cacao-pool-add` and `cacao-pool-withdraw` use Maya's
  CACAO Pool instead, which spreads the CACAO across every pool; a withdraw is
  locked for about 21 days after your last deposit, which the CLI checks before
  sending anything. `balance` shows the CACAO Pool share under CACAO. A CACAO
  Pool deposit and a partial withdraw have been done with real funds;
  `--protocol-only` has been done with RUNE on THORChain, and a partial withdraw of such a position, but not yet with CACAO, so start small. `rune-pool-add` and `rune-pool-withdraw` do the
  same with THORChain's RUNEPool (locked for about 30 days); not yet tried with
  real funds.

- **`history --asset TRX`.** TRON transactions are listed like the UTXO
  chains' — net TRX per transaction, fee, counterparty and swap memo. The
  data comes from TronGrid's address index (keyless, rate-limited, and it
  sees your TRON address, so it asks first, or takes `--yes`); point
  `--trongrid-api` elsewhere to avoid it. Only
  native TRX is counted: TRC-20 token amounts are not.

- **BNB Smart Chain.** Native `BNB` and the BEP-20 dollar tokens `USDT-BSC`
  and `USDC-BSC`, which `balance` could already show, can now be sent, swept
  and **spent as a swap source**, and paid *to* — the address is your
  Ethereum one, so `--to BNB` needs no `--dest`. `--bsc-rpc` now works on
  `send`, `swap` and the liquidity commands too. THORChain only, like Avalanche,
  and that includes liquidity: `add-liquidity --asset USDT-BSC` (or
  `USDC-BSC`) works while THORChain accepts deposits there. Swapping to BNB
  and adding USDT-BSC liquidity have been done with real funds; sending and
  swapping *from* BSC have not yet, so start small. Keep some BNB at the
  address for gas — a token can't be moved without it.

- **Avalanche.** Native `AVAX` and the two dollar tokens `USDC-AVAX` and
  `USDT-AVAX` can now be held, shown in `balance`, sent, swept and **spent as
  a swap source** — where `USDC-AVAX` could previously only be paid *to*. The
  address is your Ethereum one, so `--to AVAX` no longer needs a `--dest`
  typed out by hand. C-Chain only: an `X-avax1…` address is refused, since a
  payout could never credit it.

  Two limits to know before you use it. Avalanche routes through **THORChain
  alone** — Maya has no AVAX pools and Chainflip no Avalanche — so a THORChain
  halt leaves it unreachable, with no second venue to fall back on. And
  liquidity is not available at all for the same reason, so `add-liquidity`
  refuses up front instead of sending a deposit that would come back minus
  gas.

  **Nothing has been broadcast on Avalanche yet.** Every spend path is built,
  checked by the same safety gate as Ethereum's and covered by tests, but as
  with Arbitrum, the first real transaction will be yours. Start small.

- **Chainflip swaps from an EVM source.** `swap --from ETH`, `ETH-ARB`,
  `USDC-ETH`, `USDT-ETH` or `USDC-ARB` with `--backend chainflip` (or `auto`)
  now goes through, where it previously only showed you a price. A token source
  is two transactions, an approve and the swap, and is warned about like the
  other token paths.

  **BTC is now a Chainflip destination** too — but only from one of those EVM
  sources, not from BTC itself. And unlike a Chainflip swap from BTC,
  `--amount max` works here.

  As before, nothing is registered on your behalf and nothing is trusted: the
  gate reads the transaction it is about to sign and checks that it pays your
  address, refunds to your address, clears your floor, carries no
  broker/boost/affiliate fee, and goes to the vault the protocol itself
  publishes. What it enforces on-chain here is a minimum *price* rather than a
  minimum amount, computed on the strict side — a swap that drifts is more
  likely to refund than to underpay.

  `status` reports one of these swaps in full once Chainflip has witnessed
  it, as it does for Bitcoin. In the window right after you broadcast, before
  it has, `status` reads the swap out of the Vault call itself: what went in,
  whether it called the Vault the protocol publishes, the destination, the
  encoded minimum price applied to the deposit (Chainflip's flat fees come off
  that, so the guaranteed minimum is lower) and the refund address — or, if
  the call reverted, that nothing was deposited and no swap will follow.

  Not yet proven with real money: no EVM vault swap has been broadcast.

- **`history` and `utxos`.** `swapsack history` lists every transaction that
  touched the wallet — newest first, mempool first — with what it did to your
  balance, the full txid, who else was paid, and the memo that marks a swap
  deposit rather than a plain send. `swapsack utxos` lists the coins behind
  those numbers: every output that ever paid you, the spent ones included, each
  saying either `unspent` or which transaction spent it. `--json` on both, and
  `--unspent` / `--spent` to narrow the second.

  BTC and DASH get the full listing; `utxos --asset ZEC` shows what you still
  hold but cannot show the spent outputs, and says so. The other chains are not
  offered: nothing this wallet talks to can list an ETH or TRON address's
  transactions.

  Both listings cover the addresses the gap-limit scan finds, exactly as
  `balance` does — coins further out than that are missing from them, and
  nothing can warn you about it.

- **`status <txid>` now tracks Chainflip swaps.** A Chainflip vault swap leaves
  no channel or order id behind — only the deposit transaction you broadcast —
  and it is invisible to THORChain and Maya, so `status` used to end on "not
  observed", which reads as *your money went nowhere*. It now asks Chainflip
  first and reports what the protocol says: the state, what went in, what came
  out, and the payout transaction. Amounts in assets this wallet has no key for
  are shown in base units rather than scaled by a guess. A swap the protocol
  refunded — the price moved before the deposit confirmed, so fill-or-kill
  sent it back rather than filling worse — is reported as refunded, with the
  amount and the refund transaction, not as still pending.

  Chainflip only witnesses a deposit **after it confirms**, though — which is
  not the moment you ask, having just broadcast one. In that window `status`
  now reads the swap out of the deposit's own `OP_RETURN`: which published
  protocol vault was paid and how much, the destination the payload names, and
  the floor it enforces on-chain. Nobody's service has to be up for that, so a
  Chainflip API that is merely slow costs you a payout figure, not the answer.
  A deposit whose payload is well-formed but pays no address the current
  vault list publishes is flagged — vaults rotate every few days, so this is
  a reason to check, not proof the swap failed. And the summary printed
  before you broadcast now points at `swapsack status` rather than sending
  you off to a block explorer.

- **`status` says which backend settled the swap.** Every view that names a
  settling protocol now opens with a `backend:` line — `thorchain`, `maya`,
  `cow` or `chainflip` — where before you had to infer it from the shape of
  the answer, and `--backend thorchain` printed bare JSON that named nothing
  at all. The on-chain view no longer calls every `OP_RETURN` a "swap/LP
  memo" either: it says whether the bytes are a Chainflip vault swap or a
  recognised THORChain/Maya memo, and prints the memo.

- **`--to ATOM` no longer needs a `--dest`.** Without one, the payout goes to
  your own `cosmos1…` address, derived the way Keplr and other Cosmos wallets
  derive it. swapsack still cannot *spend* ATOM, so the swap warns you:
  getting the coins out means importing your seed into a Cosmos wallet
  (with your BIP-39 passphrase, if you use one — not every wallet takes
  one). `swapsack address` shows the address, so you can check it first.

- **ZEC on THORChain.** THORChain now runs a ZEC pool too (since 3.21), so
  `add-liquidity --asset ZEC` no longer needs `--backend maya`: the default
  THORChain backend pairs your ZEC with RUNE, and `--backend auto` swaps
  compare THORChain's price with Maya's. THORChain's ZEC deposit address is a
  `tex1…` (ZIP-320) address, which swapsack now pays (as a vault only: `send`
  and `--dest` still take `t1…`/`t3…`). Adding ZEC liquidity has been done
  with real funds on both THORChain and Maya, and withdrawing it on Maya;
  sending and swapping from ZEC have not yet, so start small. Two-sided
  (`--symmetric`) ZEC liquidity stays unsupported, as for every UTXO coin.

### Fixed

- **TRON: the txid to sign is computed locally.** It was taken from the node,
  so a dishonest or broken node could have had the wallet sign a different
  transaction than the one that was checked. A mismatch is now refused.
- **TRON: a node failing at the moment of signing gives an error message**,
  not a traceback.
- **TRON: a node that does not answer a broadcast no longer gives a
  traceback.** The transaction may have gone out all the same, so the error
  now says so and links to where to check before sending again.
- **`balance` shows USDT-TRON again.** Since 0.2.0 it was left off the sheet
  without a word: no row, no mention under `zero:`, and missing from the
  total. The funds were never affected.

- **A TRON spend (TRX or USDT-TRON) no longer fails with `ValueError:
  expired`.** A TRON transaction expires 60 seconds after it is built, and
  the steps before signing (lookups, the confirmation prompt) could take
  longer. It now gets a fresh expiry when it is signed.

- **Uppercase bech32 and cashaddr addresses, and BCH CashTokens addresses,
  are accepted.** `send` and `--dest` refused `BC1Q…` and
  `BITCOINCASH:Q…`, the spellings BIP-21 and cashaddr QR codes carry, and
  the token-aware `bitcoincash:z…`/`r…` form. All three now pass the same
  checksum check; mixed case is still refused, as both specs require,
  though not in a URI scheme (`BitcoinCash:q…`), which BIP-21 leaves
  case-insensitive. The address is paid in lowercase, and a token-aware
  one in its plain `q…`/`p…` form, which pays the same script. Passing it
  through would lose funds: THORChain's cashaddr decoder reads an `r…`
  address as P2PKH of the script hash (`z…` works only by luck), and Maya
  has no BCH.
- **A swap to a 32-byte BCH P2SH address says why THORChain cannot do it.**
  Its address decoder knows 20-byte hashes only, which the node reported as
  "THORName doesn't exist". `quote` and `swap` now refuse the address for
  THORChain before asking the node.
- **A swap to a `bitcoincash:q…` address works.** The colon in the prefix
  broke THORChain's memo, so the quote failed unless the address was given
  without its prefix. The prefix is now left out of the request, and
  `bump --dest` accepts either spelling.
- **No more minute-long stalls on a network with broken IPv6.** Every
  new connection tried each of a host's IPv6 addresses in turn, with the full
  connect timeout, before falling back to IPv4; on a network that
  advertises an IPv6 route but carries nothing, `status` sat silent for
  over two minutes. IPv6 and IPv4 are now raced, as curl and browsers do.

- **The "vs market" line no longer makes CACAO swaps look ruinous.**
  CoinGecko still answered with CACAO's July 2026 price long after the coin
  stopped trading there, so a CACAO swap costing 17 bps was reported as
  ~2700 bps and a loss of hundreds of euros. A public price that has not
  changed for a day is now ignored. CACAO, which no public price source
  still covers, is valued from Maya's own deepest pool whose other asset has
  a live price, never one the swap itself uses; the line names that pool.
  Balances and fee estimates in CACAO use the same price.

- **ZEC could not be spent after the NU7 network upgrade.** Every send,
  sweep, swap, `add-liquidity` and `withdraw-liquidity` from ZEC was rejected
  with "transaction version 4 not supported by the network upgrade Nu7".
  ZEC transactions are now built as version 5 (ZIP-225/ZIP-244), checked
  against a real transaction mined after NU7. The first one swapsack
  broadcast, a Maya liquidity withdraw, went through on 2026-12-01.

- **`withdraw-liquidity` no longer sends a withdraw the network will
  refuse.** While THORChain (or Maya) has liquidity actions paused or the
  pool's chain halted, a withdraw fails on-chain and its fee is spent; on
  2026-11-30 THORChain had paused them all. It is now refused up front,
  naming the reason, before the keystore is opened.

- **A RUNE or CACAO transaction that failed is no longer reported as
  sent.** The node accepts a transaction before running it, and it can still
  fail in its block with the fee charged, as the withdraws above did. After
  broadcasting, swapsack now waits for the block (up to 30 seconds) and says
  `BROADCAST FAILED` with the node's reason when it failed.

- **"no swap backend can serve this pair/amount" now says why.** With
  `--backend auto` (the default), `swap` and `quote` dropped each backend's
  answer, so a swap Maya refused only for exceeding the slippage tolerance
  looked impossible. The abort now lists every backend's reason, with the
  same advice (send more or less, raise `--tolerance-bps`) a single backend
  gives. Where THORChain or Maya has no pool for one of the assets, the
  abort says so instead of showing the node's own error, which could be
  about a bad destination address. With an explicit `--backend thorchain`
  or `--backend maya`, the node's error is still shown as it is.

- **`status` says when a RUNE or CACAO transaction failed.** A failed
  withdraw trigger was reported as "not observed … not a swap inbound at
  all". `status` now finds the transaction on THORChain or Maya itself and
  says it failed, in which block, why, and that the fee was charged.

- **Large THORChain swaps are no longer refused over slippage they would not
  have.** THORChain compares the tolerance to what one single swap would give,
  although it streams a large one: 300 LTC→ETH was refused at 3% while it
  really cost 0.3%.

- **A swap refused for its slippage no longer advises sending more.** The
  tolerance refusal always said "Send a larger amount", which only helps when
  a small swap is eaten by the fixed outbound fee. It now says which advice
  fits a small swap and which a large one.

- **A service that says it is down is no longer reported as "rate-limited".**
  When a server answers that it is unavailable and says why (such as
  Chainflip's quote API, down for maintenance since its November 2026
  exploit), the warning and the error now show that reason. A refused
  THORChain or Maya quote (such as during a trading halt) is shown as the
  node's sentence instead of raw JSON.

- **A BTC transaction could go out at a near-zero fee and stay unconfirmed.**
  The fee rate came from one explorer, and Blockstream has been seen
  answering 0.13 sat/vB where mempool.space said 5.5. Both explorers are now
  asked and the higher rate is used (with `--esplora`, only that one). No
  address is sent, but both now see your IP shortly before each BTC
  transaction appears.

- **`withdraw-liquidity` on BTC, DASH and ZEC could not withdraw.** Its
  trigger was exactly the network's dust threshold, which the vaults ignore
  (seen on BTC), so the trigger was lost and nothing came back. It is now one
  unit above that, on ADA too. The trigger also has to come from the address
  that added the liquidity, but it was sent from wherever the wallet's coins
  were. It is now sent only from that address. When that address is empty,
  nothing is sent: the CLI names the address and how much to send it first.
  It also refuses when none of your addresses holds a position in the pool.
  An `add-liquidity` at or below the dust threshold is refused, since it too
  would be lost. A full single-sided BTC withdraw on Maya has since been done
  this way with real funds (2026-11-27); a ZEC withdraw on Maya
  followed (2026-12-01), then a full DASH one (by 2026-12-17); ADA
  withdraws are still untried.

- **DASH keeps working when insight.dash.org is down.** Reads and broadcasts
  now fall over to a second explorer (a Blockbook run by Atomic Wallet) when
  insight.dash.org does not answer or answers with a server error, as it did
  on 2026-10-29. A note on stderr names the host that is used instead, since
  it then sees your addresses. `--dash-api` (or `$SWAPSACK_DASH_API`) accepts
  a Blockbook URL ending in `/api/v2` too, and naming one turns the fallback
  off.

- **A BTC swap whose memo is exactly 62 bytes is no longer refused.**
  bitcoinlib misreads an OP_RETURN of that length, so the safety gate saw no
  memo and a change output to an empty address, and stopped the swap. A
  BTC → CACAO memo is typically that long. Nothing was broadcast; the gate
  now reads the OP_RETURN itself.

- **`status` no longer reports a finished swap as "not observed".** It read
  "observed" off a stage flag that THORChain and Maya both stop sending once
  the stage completes — so it worked mid-flight and broke on success, and with
  `--backend auto` printed the *other* protocol's empty answer instead. It
  now asks whether the node returned the transaction at all.

- **A swap Maya refuses for slippage is now explained.** When a swap's fees
  and slippage exceed `--tolerance-bps`, THORChain's refusal came with advice
  (send more, stream it, or raise the tolerance), but Maya's differently
  worded refusal came through as a raw node error. Both are explained now,
  and the message names the tolerance that would have cleared that quote.
  Maya's refusals and halts are also no longer attributed to THORChain, and a
  refusal over a halt now says why: the chain is halted, or its trading is paused.

- **A rate-limited explorer no longer kills the run.** A public Esplora
  instance answers a busy wallet with `429 Too Many Requests` — and it took
  only a plain `swap` to draw one. That was a hard error: the run died with
  the throttling explorer's own message, which quotes the URL it refused, i.e.
  one of your addresses on the terminal. A 429 (or a 503) now moves the request
  to the next explorer, which throttles independently of the first; if every
  one of them says no, the wait honours their `Retry-After` (capped, so a
  "come back in an hour" ends the run rather than hanging it) and the failure
  names the hosts, the status and who refused — the `Server` header and any
  Cloudflare error code — without the address. `history` and `utxos`
  additionally return the pages they did get, marked INCOMPLETE, instead of
  losing them.

- **Chainflip vault swaps work again.** The broker account this wallet named
  when asking the Chainflip chain to encode a vault swap started enforcing a
  minimum commission of 5 bps, and since a commission is a skim the verify gate
  refuses, every BTC swap through Chainflip aborted with `DispatchError: Broker
  commission is too low`. The account is now a fallback list, tried in order
  until one encodes at zero commission. What the transaction says is unchanged
  — the swap parameters are byte-identical whichever broker answers — and it
  may pay a different one of the protocol's vaults, which is checked against
  the vault list the protocol publishes, as before.

## [0.2.0] - 2026-08-30

Note: this section is a hand-rewritten, slimmed-down version. Most people
probably aren't interested in a wall of text; if you want the detailed
AI-generated original, it is the `CHANGELOG.md` at commit
[8cb7b2bc](https://github.com/tobixen/swapsack/blob/8cb7b2bc/CHANGELOG.md).

### Changed

These "features" are indeed breaking changes:

- **Spends now signal opt-in RBF (BIP125).** Every BTC/DASH
  transaction sets `nSequence 0xfffffffd`, which is what lets `bump`
  (below) replace a stuck BTC spend rather than leaving you to wait it
  out.  This is a breaking change if you depend on merchants or other
  people to instantly accept a zero-confirmation transaction - **the
  RBF mechanism can be used to divert the transaction back to your own
  wallet** (this is not implemented in swapsack).  I'll get around to
  making it configurable in a later release.  (Be aware that the RBF
  signal is a courtesy flag - in reality an RBF can often be performed
  without the initial signalling, so don't trust unconfirmed bitcoin
  transactions).

- **More readable `balance` sheet** - with EUR-estimates and total
  value in EUR printed by default, opt-out by `--no-price-check`,
  other units available through `--unit BTC/USD/USDT/USDC/ETH/SATS`.
  `--zeros` to have one line per asset (default is to collapse all
  assets with 0 balance into one line).  This is a breaking change if
  you have scripts scraping the earlier output.

- **Configurable UTXO fee target, with a faster default.** BTC/DASH
  spends previously always targeted 6-block confirmation, which could
  leave a spend stuck for a longer time and surprise an impatient
  user. The default is now next-block-ish (2 blocks), and it's
  configurable: `--fee-blocks N` per run, `$SWAPSACK_FEE_BLOCKS`, or a
  new config file at `~/.config/swapsack/config.toml` (`[fees]
  target_blocks`), in that precedence.  Lower N is faster and
  pricier. Adds the first support for a config file
  (`$SWAPSACK_CONFIG` relocates it).  This is a breaking
  change if you expect the cheapest possible transactions.

### Added

- **`bump <txid>`: unstick a fee-starved BTC transaction (BIP125 replace-by-fee).**
  Fee target via `--fee-rate N` (sats/vB) or `--fee-blocks N`, floored by what
  BIP125 needs to relay at all.  BTC only.

- **`--allow-unconfirmed`: spend money that is still in the mempool.**
  The spend pays its parents' fee shortfall (CPFP).  Confirmed coins
  are still spent first.

- **Chainflip is added as the fourth swap backend**, but only works
  with BTC input for now (use `--backend chainflip` or `--backend
  auto`).  Chainflip is an independent protocol with its own
  validators and pools, so it will continue working when THORChain and
  Maya are both down due to a common bug. **`--amount max` is refused
  for a vault swap** - the Chainflip protocol mandates having a change
  address which it will use for refunds.

- **Support for Arbitrum** — `ETH-ARB` (native ETH on Arbitrum) and
  `USDC-ARB`, Maya-only. Ships **mainnet-unproven**: nothing has been
  broadcast on Arbitrum yet.

- **Two-sided (symmetric) liquidity**: `add-liquidity --symmetric`. Adds both
  sides of a pool at once — the asset leg to the inbound vault, and a matching
  RUNE/CACAO leg as a native `MsgDeposit` — so you enter at the current pool
  ratio and pay **no entry slip**. You give `--amount` for the asset side; the
  RUNE/CACAO amount comes from the live pool ratio and must already be in your
  wallet (`swap --to CACAO --dest maya1…` is how you get it). THORChain has LP
  deposits paused, so this means Maya + CACAO today.

- **USDC as a swap destination on Avalanche and Arbitrum: `USDC-AVAX` and
  `USDC-ARB`**, payable with `--dest` like the other destination-only assets
  (AVAX via THORChain, ARB via Maya). Same dollar, on a chain where moving it
  afterwards costs cents rather than dollars — the swap payout itself is priced
  much the same on all three (the flat outbound fee was ~0.25 USDC on ETH and
  AVAX, ~0.12 on ARB when checked on 2026-08-16), so the saving is in what you
  do with the coins next, not in the swap.

- **Four new swap destinations: `ATOM`, `XRP`, `ADA` and `ETH-ARB`** (Cosmos
  Hub, XRP Ledger, Cardano, and native ETH on Arbitrum), payable with `--dest`
  like LTC/DOGE/BCH. Two caveats:
  - **An XRP payout cannot carry a destination tag.** THORChain accepts only a
    classic `r…` address — X-addresses and `address:tag` are both rejected — so
    `--to XRP` warns you not to use an exchange deposit address that needs a
    tag, since such a deposit is usually unrecoverable.
  - **ADA is usually reachable only from an account-model source** such as
    ETH. The Cardano address a wallet normally hands out is 103 characters,
    which pushes the swap memo past the 80-byte `OP_RETURN` a BTC/DASH/ZEC
    spend has to carry it in. Asking for it from a UTXO source now explains
    that, instead of reporting "no quotes" as if a pool were merely missing.
    The check is per-address, so a shorter Cardano address (an enterprise one
    is 58 characters) still works from BTC.

- **Recipient and `--dest` addresses are now checksum-verified**

- **`status <txid>` now shows information on a BTC transaction**. Previously
  `status` would only return information on swaps, not regular transactions.

- **Transaction fees are also shown in approximate EUR**, so "20000
  sats" or "0.000420 ETH" reads as a cost you can judge before
  confirming: `btc fee: 20000 @ 2.0/vB (~€11.43)`. Amounts under a
  cent show `<€0.01`. The rate comes from the CoinGecko feed. If it is
  unreachable the estimate is simply omitted instead of delaying or
  blocking a spend. Use `--no-price-check` to disable.

- **BIP21 payment URIs** are accepted:
  `swapsack send 'bitcoin:bc1q…?amount=0.01&label=Alice'` and `--dest
  ethereum:0x…` now work. On `send` a URI `amount=` that contradicts
  `--amount` aborts rather than silently preferring one of them. For
  `--dest` only the address is used.

- **CoW Protocol backend (same-chain ETH-token swaps):** `--backend cow`
  (and `auto`) for `quote`/`swap` between USDT-ETH/USDC-ETH/ETH — a keyless
  intent API (`api.cow.fi`) that settles a solver auction instead of routing
  through two THORChain/Maya pool legs, cutting cost sharply for same-chain
  pairs (see `docs/backends.md`).

- **ZEC support** (hold, balance, send, sweep, swap-from, liquidity), through
  a bespoke v4/ZIP-243 signer — bitcoinlib cannot sign Zcash. Ships
  **unproven on mainnet** (there is no Zcash testnet); test with a tiny
  amount first.

- **DASH support** (hold, balance, send, sweep, swap-from, liquidity),
  Maya-routed. Ships **unproven on mainnet** (Dash has no testnet); test
  with a tiny amount first.

- **Tab-completion now works out of the box** — at least on my
  laptop. Installing swapsack now also installs a completion file that
  bash and zsh find on their own; start a new shell and press
  Tab. Doing it by hand still works, and is still needed for fish (see
  README).

### Fixed

- **A dropped reply from a public API no longer aborts a swap.** The
  default Bitcoin endpoint, `blockstream.info`, does not always work
  100% reliable.  An HD account scan makes lots of calls to check the
  balance.  We now have retries in place should a single call fail,
  and mempool.space is utilized as a fallback.  It's also possible to
  name a custom endpoint with `--esplora` / `$SWAPSACK_ESPLORA`.
  Should things still fail, it will be with a clear error message
  rather than a long incomprehensible traceback.

- **Two-sided positions** are now fully supported - and for balance and
  withdrawals it's considered a bug that it didn't work.

- **Working primary THORChain endpoint (the old one is dead):** the previous
  default, `thornode.thorchain.network`, was a Nine Realms host, and Nine Realms
  wound down, so `quote`/`swap --backend thorchain`/`auto` and RUNE
  balance/send stopped working out of the box. The default is now Liquify's
  public gateway. Override with `$SWAPSACK_THORNODE` (a single
  URL) to use your own node.

## [0.1.0] - 2026-07-08

First release
