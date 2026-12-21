# TODO

Only open work. Completed items live in `CHANGELOG.md` and the code; caveats that
outlived the work that created them are kept below as open risk.

## Low-hanging fruit (cheapest first)

*Cheapest*, which is not the same as *most valuable* — **priority lives in
*Next up* below**, and this list deliberately does not compete with it. Read it
as the answer to "what is a short session worth of work", ranked by how much
code it needs, with what each one is actually worth stated next to it.

1. ~~**BSC as a swap source.**~~ Done 2026-10-22: BNB, USDT-BSC and USDC-BSC
   are wired for send/sweep/swap-from and THORChain single-sided LP. Proven
   on mainnet: swap to BNB and a USDT-BSC LP add; the rest is unproven.
2. **BASE, the same shape one step further out.** Its halt has lifted too, but
   there is no adapter yet — so it is a `chains/avax.py`-shaped subclass plus a
   `_RULES` line and an `_EVM_CHAINS` entry, on top of the same CLI wiring as
   BSC. **`BASE.ETH` held ~11 ETH on 2026-11-11** (~2.6 on 2026-09-02), still
   too thin to swap ETH against at size; `BASE.USDC` grew to ~85k, which is
   comparable to `BSC.USDT`. See the matching bullet in *Swap backends*.
3. ~~**The three address forms the *shape* rules refuse.**~~ Done 2026-12-01:
   uppercase bech32 and cashaddr are accepted (mixed case still refused), and
   CashTokens `z…`/`r…` addresses are paid in their plain `q…`/`p…` form.

## Next up (priority order)

Owner's requested goal (2026-08-16): **two-sided liquidity for `ETH.USDC` and
`ARB.USDC`.** Both are **Maya** pools paired with **CACAO** — THORChain LP is
globally paused (`PAUSELP=1`, and `PAUSELPDEPOSIT-ETH-USDC-…=1`, checked
2026-08-16), so its `ETH.USDC` pool is not an option and no THORChain/RUNE work
is on this path. Maya is open: `PAUSELP`/`PAUSELPETH`/`PAUSELPARB` are all `0`,
both pools are `Available`, and Maya publishes a router for both `ETH`
(`0xe3985E6b…`) and `ARB` (`0x700E97ef…`). **Both are delivered and proven
on mainnet**: `ETH.USDC` in `docs/live-session-2026-08-16.md`, `ARB.USDC` by
symmetric and single-sided positions (checked on chain 2026-11-23).

1. ~~**Prove Arbitrum on mainnet before the first `ARB.USDC` add.**~~ Done:
   checked on chain 2026-11-23, the wallet has broadcast on Arbitrum and holds a
   symmetric `ARB.ETH` position plus a single-sided and a symmetric `ARB.USDC`
   one, none pending. The CACAO `MsgDeposit` was already proven by `ETH.USDC`.
   A plain `send --asset ETH-ARB` has still not gone out.

2. **Size the `ARB.USDC` position against its depth, not your intent.**
   Maya's `ARB.USDC` pool is ~15.9k USDC / ~184k CACAO (2026-11-23; ~8.9k / ~78.7k on 2026-08-16), against
   ~232k USDC / ~2.05M CACAO for `ETH.USDC`. A position large enough to matter
   makes you a dominant share of a pool that thin — that is where the
   impermanent loss lands, and what makes exiting expensive. Symmetric entry
   avoids *entry* slip; it does nothing about that. Re-measure rather than
   trusting this line; it is the one number here most likely to have moved.

3. **More swap *destinations* via external `--dest` addresses.** ATOM, XRP, ADA
   and ETH-ARB are done, and native AVAX arrived with its adapter (auto-derived,
   like ARB, since it *is* the ETH address); **SOL is the only remaining
   candidate, and it is blocked** — `SOL.SOL` exists on THORChain but is
   halted (a live `BTC->SOL.SOL` quote returns "trading is halted, can't
   process swap"). It is now the **only** chain still blocked this way — the
   BSC and BASE halts this used to be compared to have both lifted (see *Swap
   backends*). Revisit when `pools` shows `trading_halted: false`, or reach it
   via Chainflip (see *Swap backends*).
   When it unblocks: SOL addresses are base58 with **no checksum at all** (a
   bare 32-byte ed25519 pubkey), so a `_RULES` shape rule is genuinely all there
   is — add `"SOL"` to `_NO_CHECKSUM` in `addresses.py`, which is what declares
   that as a decision rather than an oversight. A `_RULES` entry alone is
   *rejected* by the invariant test in `test_addresses.py`, deliberately: every
   chain must name a checksum strategy or explicitly say it has none.

   A follow-up this work exposed, not blocking:
   - **ADA is usually unreachable from an OP_RETURN source** (BTC/DASH/ZEC;
     ADA itself carries its memo in metadata, with a 250-byte cap, and is
     fine). The Shelley *base* address wallets hand out — swapsack's own
     included — is 103 chars, so the memo exceeds the 80-byte
     OP_RETURN — see *N5* below, which this made live. Not a blanket rule: the
     guard measures the actual address, and a shorter Shelley form (enterprise,
     58 chars) fits fine, so do not "simplify" it into a per-chain block. `--dest` now refuses it up front instead of letting
     it read as "no route". Reaching ADA from BTC would need a THORName (a
     registered short alias resolving to the address) — worth considering as a
     general memo-length escape hatch, not just for ADA.

## Symmetric liquidity — the standing risk notes

`add-liquidity --symmetric` is implemented (EVM assets) and proven on mainnet
for `ETH.USDC`; the items above
are what is left. These are the general properties of a symmetric add, which
outlive any particular pool, and none of them are closed by having shipped the
code. A symmetric add is two *linked* deposits: the asset leg
(`+:POOL:<protocol-addr>` to the inbound vault) and a RUNE/CACAO leg (a Cosmos
`MsgDeposit` with memo `+:POOL:<asset-addr>`), paired by the protocol via the
cross-referenced addresses within a time window.

- **The partial-failure hazard is a property of the operation, not a bug the
  code removed.** Both legs are gated before either is broadcast and the
  protocol (cheap, fast) leg goes first, so the *avoidable* half is handled —
  but two irreversible txs on two chains can still end with one landed, and
  then the position is lopsided or stuck. `PartialSymmetricAdd` exists to name
  that outcome, not to prevent it.
- **Symmetric buys less than it looks like it does.** One-sided LP already
  carries ~50% RUNE/CACAO price exposure once the pool rebalances, so symmetric
  does not reduce your exposure to the settlement asset — it only avoids *entry
  slip*, in exchange for sourcing and holding RUNE/CACAO yourself. On a USDC
  pool that means half a nominally dollar-stable position is a small-cap
  protocol token either way; go in knowing that, not expecting stablecoin
  behaviour.
- **The asset leg's pairing address is unambiguous only for account-model
  chains.** ETH and ARB have a single derived sender. A UTXO source does not —
  the protocol observes `vin[0]` by convention, an assumption no testnet can
  verify for us, so `--symmetric` refuses UTXO chains outright. Reaching BTC
  would mean either constraining the add to spend from one address or reading
  `vin[0]` back off the built tx and betting on the convention; neither is
  worth doing without a way to test it.
- THORChain LP is paused (`PAUSELP=1`), so symmetric works on Maya (asset +
  CACAO) today and on RUNE only when THORChain re-enables it. See
  `docs/liquidity-symmetric.md`.

## Integration tests towards testnet / stagenet

- **Verify the funded broadcast loop actually RUNS in CI** (not just skips).
  Status 2026-11-30: the documented addresses in `docs/testnet.md` have never
  transacted (BTC signet: 0 txs; Sepolia: balance 0, nonce 0) — the July
  signetfaucet payout never arrived. Yet the daily **Integration (network)**
  run reports `test_eth_sepolia_send_broadcast_and_confirm` **PASSED**, which
  needs ≥0.002 ETH: so the `CRYPTOSWAP_WALLET_ETH_SEPOLIA_MNEMONIC` secret (set
  2026-07-01) derives a *different*, funded address, and the documented one
  is stale or from another seed. `test_btc_testnet_send_broadcast` SKIPS.
  CI now runs with `-rfEsP` and the loops print their txid and sender, so
  the next run's log names the BTC address to fund (skip reason) and the
  real ETH address. Then: correct `docs/testnet.md`, fund the
  real signet address, and confirm the BTC loop PASSES too.
- **Sepolia token send** (USDT/USDC on Sepolia) — to testnet-cover the ERC-20
  send/swap path. This was recorded as blocked on "the token-swap gate bakes in
  mainnet `CHAIN_ID`"; it does not. `EthAdapter.__init__` takes `chain_id` and
  threads `self.chain_id` into every build, and `verify_eth_token_swap` /
  `verify_eth_approvals` compare against `built.chain_id`. The module-level
  `CHAIN_ID` survives only as a dataclass default. What is actually missing is
  Sepolia token *contracts* and a funded test account.
- **THORChain stagenet swaps** — a real cross-chain swap loop (deposit on one
  testnet, receive on another) needs a stagenet vault + memo, a bigger lift.

## RBF — what the `bump` command still leaves open

`swapsack bump <txid>` shipped (see `CHANGELOG.md`): it rebuilds a signalling
mempool transaction byte-identically, takes the higher fee out of the change,
re-runs the verify gate, signs and rebroadcasts. These are the gaps it was
knowingly shipped with.

- **A sweep cannot be bumped at all.** `--amount max` leaves no change output,
  so there is nothing to take the bump from without pulling in another
  confirmed UTXO. That is implementable — select an extra input, rebuild with
  it — but it changes *what is being spent*, so it needs its own confirmation
  step rather than happening silently. Today it refuses and says why.
- **Nor can one whose change is under (dust + the BIP125 increment).** Same
  shape of fix. The refusal names the highest rate that would fit, or says
  outright that no rate does.
- **Only the one-recipient-plus-change shape** this wallet builds is
  recognised; anything else is refused rather than guessed at. Fine while the
  wallet is the only thing creating these transactions.
- **The gate cannot re-check the swap's intent.** It verifies the rebuild did
  not drift from the original's own outputs — same vault, same amount,
  byte-identical memo, change still ours, fee inside `--max-fee` — but the
  quote that authorised the deposit is gone by then, and the destination lives
  inside a memo `bump` does not parse. So a bump inherits the original's
  correctness. Parsing the memo back into a destination check
  (`memo_pays_destination`) would close this for text memos; Chainflip's binary
  payload already has `decode_vault_swap_payload`.
- **No `--force` past the BIP125 relay floor**, and no attempt to check
  Bitcoin's other replacement rules (notably rule 2: the replacement must not
  add new unconfirmed inputs — we never do — and rule 5: at most 100
  descendants evicted). A node rejecting the replacement is the backstop.
- **DASH and ZEC are out**, and stay out. Dash Core implements no mempool
  replacement (deliberate, for InstantSend); Dash's own answer to a stuck tx is
  InstantSend. The ZEC bespoke signer (`chains/zcash_tx.py`) hardcodes
  `sequence 0xffffffff` and Zcash has no standard mempool RBF — leave it unless
  a concrete need appears.
- **Signalling cannot be turned off.** `RBF_SEQUENCE = 0xFFFFFFFD`
  (`chains/utxo.py`) is applied unconditionally by both `build_unsigned_swap`
  and `build_replacement`; there is no flag, env var or config key for it. The
  one concrete reason to want one: some merchants and exchanges refuse to
  credit a zero-conf payment that signals RBF, so a spend from this wallet can
  sit uncredited until it confirms, where a non-signalling one would not have.

  Anyone building a `--no-rbf` must not sell it as more than that. Bitcoin Core
  has had `mempoolfullrbf` on by default since 28.0, so on much of the network
  a transaction that does *not* signal is replaceable anyway — the nSequence
  bit is a courtesy marker to whoever is reading it, not protection against
  replacement. A flag that implies otherwise would be worse than no flag.
  It would also have to refuse, or at least warn, on a swap deposit: THORChain,
  Maya and Chainflip all wait for confirmations, so opting out there buys
  nothing and forfeits `bump` as the way to unstick the deposit.

## Unconfirmed spending — what `--allow-unconfirmed` still leaves open

The flag and its child-pays-for-parent fee maths shipped (see `CHANGELOG.md`);
these are the gaps it was knowingly shipped with.

- **The CPFP surcharge looks one hop back.** A parent that is itself spending
  unconfirmed money has its own ancestors' shortfall uncounted, so the package
  can land under the targeted rate even though the wallet believes it paid for
  it. Walking the chain needs the parents' `vin` txids, which `TxSummary`
  currently drops.
- **Nothing counts against Bitcoin's ancestor/descendant limits** (25 txs,
  101 kvB). A deep enough chain gets the child rejected by mempool policy at
  broadcast, with no warning beforehand.
- **Nothing checks whether the parent is ours.** Spending our own unconfirmed
  change is safe; spending an external RBF-signalling parent is not — it can be
  replaced, which invalidates our child (benign: the spend never happens, no
  funds lost). Today the user gets one warning covering both. The wallet could
  tell them apart: a parent whose inputs are all wallet addresses is our own
  change. Needs input addresses from `/tx`, which `TxSummary` already carries.

## Carried over from the early core reviews

The review documents themselves were removed once obsolete (`f90d329`), so these
descriptions are now the only record — the letter/number codes are historical
labels, not lookups.

- **N5** — a swap memo from a UTXO source vs the 80-byte OP_RETURN limit. No
  longer hypothetical: a Cardano base address makes the memo 113 bytes, and the
  backend refuses the quote outright. `_dest_chain_caveats` in `cli.py`
  now refuses any `--dest` whose *shortest possible* memo would not fit, so the
  user gets the reason instead of "no quotes". Still open: an escape hatch that
  makes long destinations reachable from BTC at all (THORName aliases), and the
  original token-destination case (a `0x…` contract-qualified asset from BTC)
  has never been exercised — the check above bounds it, but nothing tests it.
- **A2/A3** — share the EVM key derivation + `to_checksum`/keccak helpers between
  ETH and **TRON**; default `wallet_balance` on an account-model base. Scope
  correction: the *EVM-to-EVM* half of this is already done — `EthAdapter`
  parameterizes `chain_id` and `chains/bsc.py` proves the subclass shape works,
  so BSC/ARB/AVAX do **not** wait on it. What is left is genuinely the TRON
  sharing, which no other item blocks. It is therefore no longer "the
  highest-leverage refactor here"; **A5 is** (see next), because a second
  spendable EVM chain multiplies the `chain == "ETH"` branches.
- **A5** — table-drive the CLI per-chain factories / `_resolve_destination` /
  `cmd_address` / `_swap_from_*`. **Partly done**: adding Arbitrum forced the
  EVM half, so `_EVM_ADAPTERS` now joins `_UTXO_ADAPTERS` and `cmd_send`,
  `cmd_swap` and `_liquidity` dispatch through it instead of branching on
  `chain == "ETH"`. What is left is the account-model stragglers that still
  have their own branches — TRON, MAYA, THOR — plus `cmd_address`, which still
  hand-lists every adapter — adding Avalanche meant editing it, its help
  string and `_wallet_adapters` by hand, three places one table would make
  one — (and so is the thing that silently forgets a new
  chain).
- **A7** — split `base.ChainAdapter` into `WalletChain` vs `SourceChain` (Tron is
  destination-only). The `swap.SwapSource` protocol already exists from A4.
- **C-list** — one `ThreadPoolExecutor` per scan; `quote` memo row alignment;
  note ETH/TRON balance only inspects index 0.

## Swap backends

- **Chainflip — B1 (quotes) done 2026-08-28; B2 (execution) done from BTC
  2026-08-28, with a mainnet broadcast the same day, and from an EVM source
  2026-09-02.** The BTC broadcast was
  `d7bbc290bcbdefbc3dd058ab8b0680842a596552051bc9f2ec3b159181214458`, block
  964460: it paid that epoch's vault, carried the 48-byte OP_RETURN, and
  Chainflip witnessed it as swap 1764999 — so the payload, the vault check,
  the encoded destination and the refund binding all held against the real
  protocol, and the local decoder's reading of the payload matches field for
  field what the chain reports back. It did **not** fill, and the reason is
  the interesting part: the deposit went out at 1.13 sats/vB, sat in the
  mempool while BTC fell ~2%, and by the time two confirmations landed the
  encoded floor (78,105 USDT/BTC) was above spot — that floor works back to a
  quote taken around 79,300 USDT/BTC, a level BTC last held about ninety
  minutes before the block, which is the mempool wait showing up as a number.
  Inferred from the price, not from a log. 20 retries, every one `MinPriceViolation`, aborted, 498,294 of 500,000
  sats refunded to the change output. Fill-or-kill did exactly what it is for.
  Cost of the round trip: 1,945 sats — and note both an EGRESS *and* a REFUND
  fee are charged although nothing was ever egressed in the output asset, so a
  refused swap does not cost one fee.

  **A source other than BTC** is no longer what remains: ETH, ARB and their
  USDC/USDT now settle through a call into the Vault contract, and that also
  made **BTC a Chainflip destination** (from an EVM source only: the protocol
  carries a Bitcoin address as its own ASCII, where the 48-byte Bitcoin payload
  has a fixed 20-byte destination field). `docs/chainflip-evm.md` has the
  byte-level layout, the evidence, and the open questions. No EVM vault swap
  has been broadcast, though everything short of it is covered by opt-in
  network tests that encode against mainnet and gate a real unsigned tx.

  What remains: **a Solana source** (a program instruction, and another key)
  and **Tron/Solana destinations** are the last quote-but-do-not-settle cases,
  and each says so out loud when it was the cheaper route; a **base58check
  decoder** so a Tron destination can be gated (Solana also needs the 60-byte
  payload variant); **`min_price`'s exact comparands**, which are read strictly
  rather than known — reading the swapping pallet would settle it and could
  relax the floor slightly; and `cf_swap_rate_v2/v3` as a node-native quote
  source, which would drop the hosted service as a dependency.

  **`status` reads an EVM vault swap before Chainflip witnesses it** (done
  2026-12-22). An `0x` hash is looked up on ETH, ARB, AVAX and BSC in turn
  (`EthAdapter.fetch_tx`: transaction plus receipt, read-only), printed as a
  transaction view, and — on ETH/ARB — a Vault call is decoded with
  `verify.decode_evm_vault_call` into what went in, the Vault check against
  `cf_get_vault_addresses`, destination, floor and refund address. A
  reverted call is reported as final rather than "not witnessed yet". All of
  it is tested against the 2026-09-02 golden calldata only; no EVM vault swap
  has been broadcast, so it has never read a real one. Left open:
  - **A bare 64-hex EVM hash is not looked up on the EVM chains**, only an
    `0x`-prefixed one. Thornode prints EVM inbound hashes without the
    prefix, so a hash copied from there gets no transaction view. Trying the
    EVM chains after an Esplora miss would fix it at the cost of four extra
    round trips on every unknown bare hash (and stubbing them in every
    existing `status` test).
  - **The printed floor is not the guaranteed minimum**: it is `min_price`
    times the gross deposit, labelled as such, and overstates the floor by
    the flat ingress/egress fees the protocol compares it net of (the output
    says the guaranteed minimum is lower). Exact would need the fees, which
    are only known once witnessed.
  - **A THORChain/Maya EVM deposit gets the transaction view (memo named)
    but no pre-observation report** of its own: before thornode has seen
    it, the fall-through's hedged "either not a swap inbound at all, or the
    vaults have not seen it yet" still prints, although the memo already
    says which. The memo is decoded (`evm_deposit_memo`); what is missing
    is the specific wording and a check that the recipient is the
    published router/vault.
  - BASE would get the reader for free once it has an adapter in
    `_EVM_ADAPTERS`.

  What is left on this path is **BASE**, now purely a missing adapter rather
  than a protocol block (see the halt entry below).
  Also still missing: `AVAX` **LP**, which needs THORChain's global LP pause to
  lift and has no second network to fall back on — Maya has no AVAX pools at
  all. `add-liquidity --asset AVAX` refuses up front and names the mimir key,
  so there is nothing to build until the pause lifts.

  No ARB swap has broadcast on mainnet yet (only LP deposits have), so the
  gate is all the evidence there is for that path.

  Two things worth knowing before the next EVM adapter, both learned here:
  - **The per-chain surface is three adapter fields plus one shared constant,
    and all four are silent when wrong**: chain id, token decimals,
    `lp_backends` — and `ETH_MAX_FEE_WEI`, which is not per-chain at all and
    is the entry below. Getting the chain id wrong emits a transaction that is
    *valid on Ethereum mainnet* and pays real ETH to the same recipient.
    Getting `lp_backends` wrong from a copy is the subtler one — ARB is
    Maya-only and AVAX is THORChain-only, the exact inverse — and it fails
    closed while naming the wrong network, which reads as a protocol problem
    rather than a typo.
  - **`ETH_MAX_FEE_WEI` is one fixed wei ceiling across chains whose native
    coin has wildly different value** (`cli.py:72`, applied at four call
    sites; the check is in `verify.py`). A token swap burns
    `APPROVE_GAS` 70000 + `TOKEN_DEPOSIT_GAS` 200000 = 270k gas against
    `10**16` wei, so the gate refuses once `max_fee_per_gas` exceeds ~37 gwei.
    On Ethereum that ceiling is ~€21 and generous; on Avalanche the same
    number is ~€0.06, roughly **330× tighter in value**. It fails *closed*, so
    no funds are at risk — but the message reads as a wallet bug rather than a
    policy, on a path the README advertises. Not urgent: Avalanche's base fee
    measured **0.082 gwei** on 2026-09-02 (`fetch_fees` returns `base*2 + tip`,
    so ~2 gwei), needing a ~220× spike to bite. The fix is to make it an
    `EthAdapter` class attribute overridden per chain and read from the
    adapter at those four call sites, rather than imported as one module
    constant — deliberately deferred because it touches the ETH and ARB money
    paths, not only the new chain.
  - **ARB's raised `native_send_gas` is an L2 thing and must not be copied.**
    Arbitrum needs 30000 because an L2 bills the L1 calldata cost as extra gas
    consumed; Avalanche is an L1 and Ethereum's 21000 is the whole cost. The
    next adapter should ask which of the two it is rather than inherit either
    answer by accident.

  Three findings from doing it, worth having before the adapter work:
  - **The premise "far cheaper than ETH mainnet" did not survive measurement.**
    On 2026-08-16 the flat outbound fee was ~0.25 USDC to ETH, ~0.25 to AVAX
    and ~0.12 to ARB, and total cost vs spot on a 0.001 BTC swap was 68/73/139
    bps respectively — i.e. the *swap* is not the expensive part. The real
    saving is what you do with the USDC afterwards (a transfer on ARB/AVAX
    costs cents), which only matters once we can spend there — the adapter
    work, not this. Do not re-justify the adapter with the swap-cost argument.
  - **Maya's `ARB.USDC` pool is thin** — ~8.9k USDC of depth, so a 0.01 BTC
    swap lost ~1269 bps against spot vs ~35 bps for the same swap to
    `USDC-ETH`. Nothing to fix in the code (the `Market:` line surfaces it),
    but it caps how useful `USDC-ARB` is at size, and is worth re-measuring
    rather than assumed stable. Re-measured 2026-08-16: ~8.9k USDC / ~78.7k
    CACAO, unchanged. It bounds the *LP* ambition too, not just swaps — see
    *Next up* item 2.
  - **BASE's halt has lifted — it is now merely unimplemented.** As of
    2026-08-16 `BASE.USDC` and `BASE.ETH` were `Available` but
    `trading_halted: true`; re-checked **2026-09-02**, both are `Available`
    with `trading_halted: false` and `inbound_addresses` reports BASE
    `halted: false`, `chain_trading_paused: false`. So the block is gone and
    what remains is one `_RULES` line, an `_EVM_CHAINS` entry and a
    `chains/avax.py`-shaped adapter. **Depth on 2026-11-11**: `BASE.USDC`
    ~85k, on par with `BSC.USDT`; `BASE.ETH` ~11 ETH, still too thin to
    swap ETH against at size. Both `Available`, with no halt mimir set.
    (2026-09-02: ~2.6 ETH, ~31k USDC.)
- **Two-leg routes when no backend can swap the pair directly, or only at
  a high cost.** On 2026-12-13 THORChain had BTC trading halted and Maya had
  THOR halted, so RUNE could not reach BTC directly. Going through ZEC
  worked: RUNE to ZEC on THORChain, then ZEC to BTC on Maya, quoted at
  about 0.4% in all. Step 1: when `quote` (or the "no swap backend can
  serve this pair" error) finds no direct route, try the assets both
  protocols pool, read from their live pool lists (today ZEC, BTC and
  ETH), and list each route with its combined cost. This only reads,
  so it cannot lose money. Step 2, maybe: `swap --via ASSET` runs the
  first leg to your own address and prints the exact second-leg command,
  so you start the second leg yourself. Fully automatic execution is not
  planned: the legs are separate swaps, so a halt between them leaves you
  holding the middle asset. The second leg has to wait for the first
  payout, which means a long-lived unlocked keystore and resume logic.
  Every gate (price check, address, max fee) would have to span both legs.
  Each leg also pays its own flat fees and is a taxable sale of its own.
- **BasicSwap backend** (trustless P2P / privacy / XMR): orchestrate its daemon
  via API; needs full nodes (heavy) and a different custody seam. Future.
- **Monero (XMR) hold/balance/send**: plan and effort estimate (~19–27 h)
  in `docs/monero.md#plan-proposed-2026-10-22`; swapping *to* an XMR address
  needs no holding and comes first.

## Extend `status <txid>` to every chain (not just BTC)

`status` prints an on-chain transaction summary (inputs, outputs, change, fee in
sats + EUR, and whether it carries a swap memo) — but **only for BTC**, via
`BtcAdapter.fetch_tx` / `parse_tx_summary` (`chains/btc.py`). A plain `send` is
never observed by a swap vault, so this on-chain view is the *only* useful thing
`status` can say about a non-swap tx, and it's missing for every other chain.

To generalize:
- DASH/ZEC are the cheapest wins — DASH has the same Esplora-ish Insight `/tx`
  shape (a `parse_tx_summary`-alike over Insight's fields); ZEC needs the tx read
  back from lightwalletd (transparent in/out only).
- ETH/BSC: an `eth_getTransactionByHash` + receipt summary (to/from/value, gas
  used × price = fee) — different shape (account model, no UTXO change output),
  so `TxSummary` needs a chain-agnostic form or a per-model variant.
- TRON: `gettransactionbyid` + `gettransactioninfobyid` for the energy/bandwidth
  fee.
- CACAO/RUNE: the Cosmos tx query (`/cosmos/tx/v1beta1/txs/{hash}`), decoding the
  `MsgSend`/`MsgDeposit` and the fee.
- Route in `cli._print_onchain_tx` by the same chain-dispatch the rest of the CLI
  uses (`_UTXO_ADAPTERS` + the account-model adapters) instead of hardcoding BTC.

Consider whether the README feature matrix should gain a **Track** (or **Status**)
column for this — it's a distinct capability from Send/Sweep, currently ✅ for BTC
and blank everywhere else. (Remember the duplicated matrix further down the
README — both copies would need the column.)

## Extend `history` / `utxos` to every currency (not just the UTXO chains)

`history` and `utxos` list the UTXO chains only — BTC and DASH in full, ZEC's
unspent set without the spent half. The account-model chains have no listing at
all, and that is a data-source gap rather than a design choice: `chains/eth.py`,
`arb.py`, `avax.py` and `bsc.py` speak plain JSON-RPC to a public node, and
`tron.py` uses
the keyless java-tron HTTP API. **Neither has an address history index**, so
there is no call to enumerate an address's transactions with. Everything else is
already in place: `chains/history.py` is chain-agnostic (it takes `(path,
address)` records plus an `address_txs` fetch and returns `WalletTx`/`Output`
rows), and `report.py` renders whatever it is handed.

So the work is a data source, and picking one is the decision:

- **Etherscan V2** covers Ethereum, Arbitrum and BSC through one multichain
  endpoint, but needs an API key — a new secret to manage, and it binds the
  wallet's addresses to one commercial operator.
- **Blockscout** instances are keyless, but are per-chain URLs, rate-limited,
  and go down; the same class of SPOF as the single Dash Insight explorer that
  `docs/dash.md` already warns about, so it would want the same failover
  treatment `chains/btc.py` gives Esplora.
- **TronGrid**'s `/v1/accounts/{address}/transactions` is keyless but
  rate-limited, and is TRON-only. **Done for native TRX** (`history --asset
  TRX`). Still missing there: TRC-20 amounts (`/v1/accounts/{a}/transactions/trc20`)
  and TRX received via internal transactions (contract → us).
- A **self-hosted indexer** (Erigon/Blockscout of one's own) avoids the trust
  and rate-limit problems and has none of the convenience.

Whichever is chosen, keep the shape the UTXO adapters already established: an
`address_txs(address) -> AddressTxs` returning parsed rows plus a `truncated`
flag, so a paging limit is reported as INCOMPLETE rather than passed off as a
complete history. Note the account model has no UTXOs, so `utxos` stays
UTXO-only by nature — only `history` generalizes. ZEC `history` is a separate,
harder problem: lightwalletd returns raw transactions, and only transparent
v5 ones can be parsed and hashed (`zcash_tx.parse_v5`/`txid`, ZIP-244); shielded
or v6 transactions cannot.

Related: the `status <txid>` generalization above needs the same per-chain
transaction reads, so the two are worth doing together.

## EUR value at the time in `history`

A column with each transaction's value in EUR at the time it was mined — the
figure a tax return wants. On by default; the opt-out is the existing
`--no-price-check` (`_add_price_check_args`), not a flag of its own, so one
switch still stops every CoinGecko request. `--unit` could pick the currency.

The figure is always an estimate: what matters may be the rate when the deal
was agreed, when the tx was signed or when the funds were confirmed received.
So no `~` marker; an unconfirmed row simply shows today's rate.

- **Batch by time span, not by transaction.** CoinGecko's keyless
  `/coins/{id}/market_chart/range` returns hourly prices for a range of up to
  90 days in one call (longer ranges degrade to daily), so a listing costs
  about one request per priced asset per 90 days covered, whatever its
  length (native coin only today; token rows would add their own). The
  keyless tier's limit is low but this needs at most a handful of calls.
- **A 429 must not throw away what was already fetched.** `PriceFeed` runs
  with `retries=0`, so a throttled window fails at once. Only that window's
  rows may go blank; the others keep their rates. Whether to wait out
  `Retry-After` for a listing (unlike the swap path, nothing is waiting on
  it) is still open.
- **The keyless tier reaches back 365 days only.** Older rows show `n/a`,
  never a guessed or nearest-available price.
- **Advisory, like the rest of `pricefeed.py`.** A price failure leaves the
  affected rows empty and says so; it never fails the listing.
- **Privacy:** CoinGecko learns the coin and the time span queried, not the
  addresses. Query only after the listing has been fetched, and not at all
  under the opt-out.
- `--json` gets the rate and the value as separate fields, so a spreadsheet
  can recompute.

## LP yield and EUR P/L for liquidity positions

Delivered as `balance --lp-yield` (`swapsack.lpyield`, rendered by
`report.render_lp_report`): per position, the Midgard adds and withdraws,
the fee yield from the pool's value index (`sqrt(asset*protocol)/units`) per
day held, flagged pool-wide days, the value now and the P/L since the first
deposit, each flow valued at its own day's pool rate and CoinGecko price
(`swapsack.pricecache`: saved `balance` sheets and a local store first,
then CoinGecko `market_chart/range` windows, sampled by age and movement,
under a per-report request cap). What is still open:

- **The thresholds are guesses.** A pool-wide loss is a value-index drop of
  more than 0.5 % in a day, a jump more than 1 %, a repricing a pool price
  move of more than 20 % (`lpyield.LOSS_THRESHOLD` etc.). On Maya's
  `ARB.ETH` (2025-02 to 2026-12) 0.1 % flagged a dozen 0.1-0.5 % dips,
  hence 0.5 %; the 2026-08-18 exploit day shows as a +20.7 % *jump* (the
  CACAO side swelled) together with a -72 % repricing, and 2026-09-30 as a
  -41 % loss. Re-tune against real positions.
- **Daily granularity of the pool depths.** The day of an add earns
  nothing and the day of a withdraw counts in full. The prices are sampled
  adaptively; the depths (Midgard) are not yet.
- **The sampling constants are first guesses** (`pricecache`: stable = 2 %
  between the samples around a moment; hourly for the last day, daily to 90
  days, weekly beyond; 5 requests per report).
- **Flows older than 365 days have no price** unless a saved sheet covers
  them (keyless CoinGecko limit); the P/L then reads `n/a`, by decision.
- **Only positions open now are reported** (the ones `balance` finds); a
  fully withdrawn position's realised P/L is a separate task.
- **The `history` side of the EUR-at-the-time work** is not done: the
  price store and sampler it needs (`pricecache.resolve`) now exist, so it is
  the column that remains.

## Throttling: pacing a deep walk, and the single-endpoint case

A 429 is handled since the `net.py` throttle work: the request fails over to
the other explorer (they throttle independently), an all-endpoints refusal
honours `Retry-After` up to `MAX_RETRY_AFTER`, and `collect_pages` degrades to
a `truncated` — INCOMPLETE — listing rather than dying mid-walk. What is left
is the cheaper half of the problem:

- **Consider a small delay between pages.** Being throttled costs a round trip
  plus a `Retry-After`; a pause between pages costs less than the latency the
  walk already pays. Only worth it if throttling turns out to be routine rather
  than occasional — otherwise it slows every run to protect the rare one.
- **`--esplora` naming one instance turns the failover off**, so a throttle
  there can only be waited out, and the retry budget (3 attempts) is small.
  Whether that deserves a longer budget when there is nowhere to fail over to
  is an open question; naming an endpoint is also a privacy choice, so the
  answer is *not* to quietly re-add a second operator.

## Dash failover: parallel workers each find the dead endpoint

`DashAdapter` pins whichever endpoint answered, but the account scan and the
history walk call it from a thread pool. While Insight is down, every worker
already in flight tries it on its own before the pin moves, so up to
`max_workers` addresses still reach the dead host and the "is down" note is
printed once per worker. Funds are unaffected. A lock around the pin, or
having the first failure decide for the rest, would fix it.

## Upstream: the lychee pre-commit hook misreads `rev` under `git push`

`.pre-commit-config.yaml` pins `rev: lychee-v0.24.2` and *also* passes
`LYCHEE_VERSION=0.24.2` as the hook's first argument. The duplication is a
workaround, and the two must be bumped together — including after a
`pre-commit autoupdate`, which will move `rev` and leave the argument behind.

The bug is upstream, in lycheeverse/lychee's `scripts/lychee_pre_commit.sh`. It
works its own version out with:

```sh
tag="$(git describe --tags --exact-match --match 'lychee-*v*' 2>/dev/null || true)"
```

expecting to run inside pre-commit's cached clone of the lychee repository. But
git exports `GIT_DIR` into every hook process, so under `git push` that command
runs against **the repository being pushed** instead. swapsack has no `lychee-*`
tag, the match fails, and the hook exits 100 with

    lychee pre-commit requires 'rev' to be a versioned release tag,
    such as 'lychee-v0.XX.0'

which is misleading: the rev is valid and exists upstream; the probe is looking
at the wrong repository. The symptom is that **every** `git push` from the repo
is refused, while `pre-commit run lychee --hook-stage pre-push --all-files`
passes — a difference that makes it look like a mystery until you notice only
the hook path is affected.

The script's own escape hatch (a `LYCHEE_VERSION=...` first argument, which
skips the probe) is what we use. The proper fix upstream is for the script to
resolve its own directory explicitly rather than trusting the ambient git
environment — e.g. `git --git-dir="$LYCHEE_DIR/.git"`, or clearing `GIT_DIR`,
`GIT_WORK_TREE` and `GIT_INDEX_FILE` before the describe.

**Not yet reported.** Worth filing against lycheeverse/lychee; anyone using that
hook at the `pre-push` stage hits it. Drop the workaround here once it is fixed
and released.

## `create-request`: fresh addresses instead of `--reuse`

Every request hands out the chain's one receive address, which is why `--reuse`
is required on the UTXO chains. The planned steps (owner, 2026-12-22):

1. Done: `--reuse` is required on BTC, DASH, ZEC and ADA.
2. Store each request made (asset, address, amount, time) and require
   `--reuse` only when the address's previous request has already been paid.
3. A fresh receive index per request. The gap-limit scan that `send`,
   `balance` and `utxos` need for that already exists (`chains/scan.py`,
   `_scan_used`), so this is mostly picking the first unused index and
   storing it. A gap of more than 20 unused requests would hide later ones
   from that scan.

Not done either: refusing a currency `--amount` together with `--yes` on
`send`. With three price sources a throttled CoinGecko no longer blocks a
send on its own; `--accept-one-source` (interactive only) covers the rest.

### Price data age

Only CoinGecko's prices are checked for age (`MAX_PRICE_AGE`). CoinPaprika's
`last_updated`, gold-api.com's `updatedAt`, Swissquote's `ts` and Coinbase
(which sends none) are taken as current. Several sources agreeing within 2%
catches one frozen source; a lone one (a request, `--accept-one-source`, or a
metal with a single metal source) is not caught. Needs a limit per source,
and a weekend rule for the metals, whose markets close.

## Other known gaps

- **The symmetric asset leg is not checked against the dust threshold.**
  `prepare_liquidity` refuses a single-sided add at or below the inbound's
  `dust_threshold` (the protocol never observes it, so the funds are lost),
  but `prepare_symmetric_liquidity`'s asset leg has no such check. Only EVM
  assets go symmetric today, and their native thresholds are 0 or tiny, so
  this is latent. A token add is not checked either: its amount is in the
  token, the threshold in the native coin.

- **UTXO liquidity adds leave the position on an address they empty.** A
  BTC/DASH/ZEC add spends from any of the wallet's addresses and sends change
  to the change address, so the position sits on the add's first input
  address, usually emptied by the add. `withdraw-liquidity` then has to be
  told to fund that address first. Fix: pin a UTXO add to one address, as the
  ADA adapter already does (spend from it, change back to it).

- **The Cloudflare error-code match is tested only against a reconstructed
  page.** `net.py` finds the code in `<span class="cf-error-code">`, but the
  fixture in `tests/test_net.py`
  (`test_the_code_is_found_on_cloudflares_own_error_page`) is rebuilt from
  Cloudflare's template, not captured. If a live 1015 page puts the number in a
  bare span instead, the match silently finds nothing. Save the body of the next
  real Cloudflare refusal and replace the fixture with it.
- **The address checksum guard can now over-reject, which is the worse
  failure.** `validate_destination_address` verifies base58check / bech32 /
  bech32m / cashaddr / EIP-55 as well as the shape. It is fail-open where no
  checksum exists (an all-lowercase EVM address, a chain with no shape rule, a
  chain listed in `_NO_CHECKSUM`), but if a chain has a *second* legitimate
  address form the dispatch does not know about, a valid address is now refused
  — and a blocked spend you meant to make is worse than a missed typo. Known
  deliberate exclusions: Cardano Byron (`Ae2…`/`DdzFF…`, base58-over-CBOR with
  a CRC32, unverifiable here) and XRP X-addresses (rejected by THORChain
  anyway). Adding a chain means naming its strategy — a `_SEGWIT_HRP` /
  `_PLAIN_BECH32_HRP` / `_EVM_CHAINS` / `_BASE58CHECK_ALPHABET` entry, or
  `_NO_CHECKSUM` — and the invariant test fails if a `_RULES` entry names none.
- **An XRP payout can never carry a destination tag.** THORChain rejects both
  spellings that could express one: an X-address (the XRPL's own tag encoding)
  and an `address:tag` suffix each come back "unable to parse address". So
  `--to XRP` can only pay a bare classic `r…` address, and an exchange deposit
  address that requires a tag **must not be used** — such a deposit is usually
  unrecoverable, and nothing downstream of us can fix it. `--dest` warns and the
  `XRP` rule in `addresses.py` refuses X-addresses, which is as far as this side
  can go; the limitation itself is THORChain's and is not ours to close. Recorded
  here so it is not rediscovered as a bug. If THORChain ever adds tag support the
  memo format will change, and that is the trigger to revisit.
- **Broadcast is still partly unproven on mainnet for DASH, ZEC, ARB, AVAX
  and RUNE.** Two
  run-throughs have spent real funds: `docs/live-session-2026-07-24.md` proved
  the BTC send + BTC/ETH/ERC-20 swap paths (THORChain, Maya and CoW), and
  `docs/live-session-2026-08-16.md` proved a **TRX** swap-from, the Cosmos
  `MsgDeposit` on Maya (CACAO), and the two-leg symmetric add. Positions
  checked on chain 2026-11-23 also prove a single-sided DASH add, ARB adds
  (symmetric ETH-ARB, single-sided and symmetric USDC-ARB) and RUNE-only adds
  on THORChain. What is left:
  - **DASH and ZEC** — opt-in broadcast loops gated on a funded
    `SWAPSACK_DASH_MNEMONIC` / `SWAPSACK_ZEC_MNEMONIC` (seeds in
    `docs/testnet.md`). Otherwise feature-complete (hold/balance/send/sweep/
    swap-from/LP); proving the remaining broadcasts is all that is left. DASH: a single-sided
    LP add is proven (checked 2026-11-23), and so are the withdraw and
    swap-from (by 2026-12-17); send/sweep is not. See
    `docs/dash.md`, `docs/zcash.md`. ZEC on **THORChain** (pool since 3.21)
    has had its ZIP-320 `tex1…` vault paid as P2PKH: a single-sided
    `add-liquidity --asset ZEC` was proven on mainnet on both THORChain and
    Maya on 2026-10-25, and the withdraw on Maya (2026-12-01) and on
    THORChain (2026-12-13). A swap from ZEC (through Maya)
    went out on 2026-12-13. Still open for ZEC: send/sweep.
  - **ARB** — LP adds are proven (*Next up* item 1); a plain send/sweep,
    swap-from and the LP withdraw have not gone out.
  - **CACAO-only LP and the CACAO Pool** — `add-liquidity --protocol-only`
    reuses the proven `MsgDeposit` signer, and its memo (`+:POOL` with no
    pair) has gone out on THORChain with RUNE, but never on Maya with CACAO. The CACAO Pool is proven both ways:
    `cacao-pool-add` (`pool+`) on 2026-10-22 and a partial
    `cacao-pool-withdraw` (the zero-coin `pool-:<bps>`) on 2026-11-20, whose
    payout, units burnt and balance change (payout minus the 0.2 CACAO fee)
    all matched on chain. Also open: `withdraw-liquidity` routes to the
    protocol-side record whenever one exists, so a wallet that holds *both* a
    CACAO-only and a single-sided asset position in the same pool cannot reach
    the asset-side one on an EVM chain; it would need an explicit `--side`
    (on BTC/DASH/ZEC/ADA, `--address` reaches it).
  - **AVAX** — likewise nothing on Avalanche, for native AVAX or its tokens.
    The read paths *are* covered against the live chain (balance decoding, the
    chain id asked of the node, both tracked contracts' `decimals()` read back),
    and every spend path passes its own gate — a real unsigned swap, token
    approve+deposit, native send and token send all reach "verified OK" for
    chain 43114. What is missing is only a broadcast, and the wallet holds 0
    AVAX, so it needs gas there first. `swap --to AVAX` funds that in one
    step: THORChain's AVAX outbound fee was ~0.034 AVAX (~€0.21) on
    2026-09-02, about the same as its ETH fee. That is **not** comparable to
    the ~12×-cheaper ARB figure (~4.31 CACAO floor for a CACAO->ETH-ARB swap) — THORChain has
    no ARB pools at all, so that one is Maya's fee schedule, not this one.
    Across protocols ARB is still the cheaper rehearsal; within THORChain,
    AVAX and ETH cost the same.
  - **RUNE** — the `MsgDeposit` is proven on THORChain by RUNE-only
    (`--protocol-only`) adds to three pools (checked 2026-11-23). No RUNE
    swap, symmetric RUNE add, RUNEPool deposit or `MsgSend` has gone out.
  - **`MsgSend` (CACAO/RUNE `send`)** — only `MsgDeposit` has broadcast. These
    are different protobuf messages; one proves nothing about the other.
  - **swap-`--from` CACAO** — both live attempts aborted at the quote, so
    nothing was built. It shares `_prepare_deposit` with the proven LP leg, but
    its own swap-memo/destination binding has not run.
  - **USDT-TRON**, and a plain ETH `send` (as opposed to a swap).
- **The offline guard covers Python sockets and grpc — not every possible
  transport.** `tests/conftest.py` now refuses `socket.connect`/`connect_ex`/
  `create_connection` and the grpc channel factories for any test without the
  `network` marker (`tests/test_offline_guard.py` asserts both the block and
  the lift). Two things it does *not* close:
  - Any **other C-level client** that connects without going through a Python
    socket object is unguarded, for the same reason grpc needed its own seam:
    grpcio's C core connects straight past a patched `socket.socket.connect`
    (verified, not assumed — a real channel to `zec.rocks:443` came up with the
    patch in place). So `unshare -rn -- uv run --no-sync pytest -q` (after a
    `uv sync`, which itself needs the network) remains the definitive check —
    it is the kernel saying no rather than us. **CI now runs the unit suite
    that way** (`tests.yml`), so such a leak fails the build rather than
    waiting for someone to remember the command. A subprocess is the same
    kind of hole: a throwaway test shelling out to `curl` passed under the
    guard and failed under `unshare -rn` (2026-12-19). ubuntu-24.04 runners
    restrict unprivileged user namespaces through AppArmor, so the workflow
    sets `kernel.apparmor_restrict_unprivileged_userns=0` with sudo first.
  - The guard is **per-test**, so a module doing I/O at *import* time still
    escapes it (collection happens before fixtures). Nothing does today.
  Five tests were leaking when the guard first ran: `send`/`status` price their
  fee lines via CoinGecko, and `status` also queried Esplora. `_eur_price` is
  `@functools.cache`d, which made it worse than a plain leak — the first test to
  warm the cache spared the rest, so *which* test went out depended on ordering.
  The `fake_feed` fixture in `test_cli.py` is autouse for that reason.
- **BIP49/44 scanning**: real wiring scans BIP84 only (Trust Wallet's scheme).
  `scan_account` is generic enough to add `m/49'`/`m/44'` accounts + script
  types when needed.
- **EVM gas estimation**: every EVM path uses fixed gas constants (`--eth-gas`
  default 60000, `APPROVE_GAS` 70000, `TOKEN_DEPOSIT_GAS` 200000); could call
  `eth_estimateGas` against the quote's vault/memo instead.

  This was previously flagged as a *blocker* for Arbitrum, on the reasoning that
  L2s charge the L1 calldata cost through an inflated gas limit and so would
  need real estimation. **Measured, and the premise was wrong at this scale.**
  Asking Arbitrum's `NodeInterface` precompile (`gasEstimateL1Component`) on
  2026-08-16, the L1 surcharge was **101 gas at 0 bytes of calldata rising to
  172 at 108 bytes** — negligible against a 60k/200k budget, so ARB inherits the
  *swap and deposit* constants unchanged.

  **The native-send budget was the exception, and it was got wrong once.** The
  same measurement put a plain native transfer at 21,345 against
  `NATIVE_SEND_GAS = 21000`, which is Ethereum's exact floor with no slack — so
  the shared constant was not merely tight on Arbitrum, it was *below* the
  floor, and an `ETH-ARB` send would have run out of gas, reverted and burned
  the whole limit delivering nothing. `NATIVE_SEND_GAS` is now a per-adapter
  `native_send_gas`, which ARB raises to 30000. A gas limit is refunded when
  unused, so the headroom is free. Watch for this when adding any further L2:
  the 60k/200k budgets absorb the surcharge, the 21000 one cannot.

  What would change the rest: the surcharge scales with the L1 base fee, which
  was ~0.8 gwei when measured. It would take roughly a 250x L1 spike to eat the
  60k budget's headroom. Re-measure with the same precompile before assuming
  otherwise — and note this says nothing about chains with a *different* L2 fee
  model.
- **Cache LP provider addresses (balance-report speed-up)**: reporting added
  liquidity queries the backend's `pool/{POOL}/liquidity_provider/{ADDRESS}`
  endpoint. ETH/TRON have a single derived address; BTC's LP is keyed by the
  deposit tx's VIN0, which isn't predictable, so the report has to query every
  *used* address the account scan already enumerates (× each backend). To skip
  those per-address LP calls, cache the provider address learned when *we* build
  an `add-liquidity` tx — read VIN0 back from the final built/signed tx (don't
  predict it from coin-selection order: bitcoinlib may BIP-69-reorder inputs).
  Deferred because it's only a BTC concern and a cache must **extend** coverage,
  never shrink it: a lost/stale cache (seed restored elsewhere, LP added by
  another tool) would silently under-report funds — the worst failure for a
  wallet. So treat it as a hint unioned with the full scan, or as an opt-in fast
  path with the scan as the default source of truth. (See the chat that prompted
  this.) That warning has already come true once — a symmetric position is keyed
  by the `maya1…`/`thor1…` address and was invisible until `_report_liquidity`
  started probing it, so any cache must keep that probe rather than replace it.
- **USDT-ETH source niceties**: `--amount max` (needs token balance), real
  `eth_estimateGas` instead of fixed approve/deposit gas, and the USDT
  "reset allowance to 0 before re-approving" edge case for repeat swaps.
- **Phase 2 — semi-automatic convert**: human-in-the-loop "convert everything
  above dust since last run" command (accumulate small inbounds, stream large
  swaps, idempotent on processed txids).
