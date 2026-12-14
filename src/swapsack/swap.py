"""Swap orchestration: the chain-agnostic half of the pipeline.

``prepare_swap`` does the parts identical for every source chain — tradable
check, quote, recommended-minimum, memo-present — then delegates the
chain-specific tx shape, verify-plan and gate to the source adapter's
``build_and_verify``. ``execute_swap`` signs + broadcasts a gate-passed swap.

This keeps one orchestrator (and one adapter protocol) instead of a near-identical
copy per source chain; see A4 in docs/core-review.md.
"""

from __future__ import annotations

import dataclasses
import math
import re
from typing import Protocol

# DEFAULT_TOLERANCE_BPS lives in thorchain (re-exported here for callers like
# cli) so the client default and this protocol default can't drift apart.
from swapsack.liquidity import ProtocolPool
from swapsack.thorchain import (
    DEFAULT_TOLERANCE_BPS,
    ChainStatus,
    LiquidityPosition,
    PoolDepth,
    PoolProviderPosition,
    Quote,
    ThorchainError,
    effective_tolerance_bps,
)


class SwapAborted(RuntimeError):
    """Raised when a swap must not proceed (halted chain, too small, unsafe tx)."""


# The two wordings of one refusal: the swap's emit, after fees, fell below the
# limit the quote derived from ``tolerance_bps``. THORChain phrases it at the
# swap; Maya at its tx-out manager, whose string its own source marks as not to
# be changed. Both carry the emitted amount and the limit, in that order.
_TOLERANCE_REJECTIONS = (
    re.compile(r"emit asset (\d+) less than price limit (\d+)"),
    re.compile(r"outbound amount does not meet requirements \((\d+)/(\d+)\)"),
)

_NETWORK_NAMES = {"thorchain": "THORChain", "mayachain": "Maya"}
# Maya's and THORChain's nominal block time (Maya measured ~5.9 s over 10k
# blocks, 2026-10-22); only used to turn a block count into a rough wait.
BLOCK_SECONDS = 6


def _network_name(thorchain: object) -> str:
    """The network a client talks to, for user-facing messages."""
    prefix = getattr(thorchain, "path_prefix", "thorchain")
    return _NETWORK_NAMES.get(prefix, prefix)


def _require_tradable(thorchain: ThorchainLike, chain: str) -> ChainStatus:
    """Return ``chain``'s inbound status, or abort naming the network and why.

    The flags are the ones ``inbound_addresses`` reports; a global halt (Maya's
    ``HALTCHAINGLOBAL``) shows up there as every chain halted at once.
    """
    network = _network_name(thorchain)
    status = thorchain.inbound_addresses().get(chain)
    if status is None:
        raise SwapAborted(f"{chain} is not listed by {network}'s inbound addresses")
    if not status.tradable:
        flags = [
            label
            for label, set_ in (
                ("chain halted", status.halted),
                ("global trading paused", status.global_trading_paused),
                ("chain trading paused", status.chain_trading_paused),
            )
            if set_
        ]
        raise SwapAborted(
            f"{chain} is not currently tradable on {network} ({', '.join(flags)})"
        )
    return status


def is_tolerance_rejection(message: str) -> bool:
    """Whether a quote refusal is the emit falling below the price limit."""
    return any(p.search(message) for p in _TOLERANCE_REJECTIONS)


def explain_quote_error(
    exc: ThorchainError, tolerance_bps: int, network: str = "THORChain"
) -> str:
    """Turn a raw THORChain/Maya quote rejection into an actionable abort message.

    The common, confusing case is the swap's emit falling below its price limit:
    the quote derives that limit as ``feeless_emit * (10000 - tolerance_bps) /
    10000``, so when fees and slippage exceed the tolerance the quote is
    refused. Small swaps trip this easily because fixed outbound fees dominate
    them; large ones on slippage, against a shallow pool. The rejection
    carries the emit and the limit, which is enough to name the tolerance
    that would have cleared this particular quote.

    Checked in both sources: thornode derives the limit in
    ``x/thorchain/querier_quotes.go`` and compares the emit, net of the
    outbound fee, in ``swap_current.go`` (develop, 2026-09-24); mayanode does
    the same.
    """
    msg = str(exc)
    for pattern in _TOLERANCE_REJECTIONS:
        if (found := pattern.search(msg)) is None:
            continue
        emitted, limit = (int(n) for n in found.groups())
        needed = ""
        if limit:
            bps = math.ceil(10000 - (10000 - tolerance_bps) * emitted / limit)
            needed = (
                f" This quote needed about --tolerance-bps {bps}; prices move, "
                f"so leave some margin above that."
            )
        return (
            f"{network} rejected the quote: the swap's fees and slippage exceed "
            f"your {tolerance_bps / 100:.2f}% tolerance. On a small swap the "
            f"fixed outbound fee dominates: send more. On a large one slippage "
            f"does: spread it over blocks with --stream-interval. Or raise "
            f"--tolerance-bps."
            f"{needed} [{msg}]"
        )
    return f"{network} rejected the quote: {msg}"


class BroadcastError(RuntimeError):
    """Raised when broadcasting a signed tx is rejected by the network/node.

    Adapters wrap their library-specific broadcast errors in this so the CLI can
    report a clean message instead of leaking a traceback.
    """


class TxFailed(BroadcastError):
    """The tx went into a block but failed there: on-chain, fee charged.

    Unlike its parent, this is not "nothing was sent" — the network fee is
    gone and the tx can be looked up by ``txid``; only its effect did not
    happen.
    """

    def __init__(self, chain: str, txid: str, code: object, log: str) -> None:
        super().__init__(
            f"{chain} tx {txid} FAILED in its block (code {code}): {log} — "
            f"the network fee was charged, nothing else happened"
        )
        self.txid = txid


@dataclasses.dataclass(frozen=True)
class SwapRequest:
    from_asset: str
    to_asset: str
    amount: int  # THORChain 1e8 base units of from_asset
    destination: str  # address on the destination chain


@dataclasses.dataclass(frozen=True)
class Prepared:
    quote: Quote | None  # None for liquidity deposits (no swap quote)
    built: object  # chain-specific built tx (BuiltSwap / EthBuiltSwap)
    plan: object  # chain-specific verify plan (SwapPlan / EthSwapPlan)
    problems: list[str]

    @property
    def safe(self) -> bool:
        return not self.problems


@dataclasses.dataclass(frozen=True)
class SwapResult:
    prepared: Prepared
    txid: str | None
    broadcast: bool


class ThorchainLike(Protocol):
    def inbound_addresses(self) -> dict[str, ChainStatus]: ...

    def quote_swap(
        self,
        from_asset: str,
        to_asset: str,
        amount: int,
        destination: str | None = None,
        *,
        streaming_interval: int | None = None,
        streaming_quantity: int | None = None,
        tolerance_bps: int = DEFAULT_TOLERANCE_BPS,
    ) -> Quote: ...

    def mimir(self) -> dict: ...

    def last_height(self) -> int: ...

    def pool(self, asset: str) -> PoolDepth: ...


def _require_protocol_balance(
    protocol_adapter,  # noqa: ANN001 (chains.cosmos.CosmosAdapter)
    address: str,
    amount: int,
    *,
    what: str,
    why: str = "",
) -> None:
    """Abort unless ``address`` holds ``amount`` RUNE/CACAO (native base units).

    A native deposit the chain will bounce still costs its fixed fee, so this
    refuses up front rather than broadcasting a tx known to fail.
    """
    held = protocol_adapter.fetch_balance(address)
    if held < amount:
        unit = 10**protocol_adapter.decimals
        raise SwapAborted(
            f"{what} needs {amount / unit:.8f} {protocol_adapter.symbol}{why} "
            f"but {address} holds {held / unit:.8f} "
            f"(and the native tx fee comes out of that too)"
        )


def lp_deposit_pause_reason(mimir: dict, pool: str) -> str | None:
    """The mimir key pausing LP *deposits* for ``pool``, or None if open.

    THORChain refunds add-liquidity deposits while any of these are set, so the
    caller should abort before broadcasting. ``pool`` is e.g. ``TRON.TRX``; the
    per-pool key uses ``-`` for ``.``. Withdraws are a separate question, see
    :func:`require_lp_withdraw_open`: ``PAUSELPDEPOSIT-*`` leaves them open,
    but ``PAUSELP``/``PAUSELP<chain>`` refuse them too.
    """
    chain = pool.split(".", 1)[0]
    for key in (
        "PAUSELP",
        f"PAUSELP{chain}",
        f"PAUSELPDEPOSIT-{pool.replace('.', '-')}",
    ):
        if int(mimir.get(key, 0) or 0) >= 1:
            return key
    return None


def _maya_chain_halt_reason(mimir: dict, chain: str, height: int) -> str | None:
    """The mimir key by which Maya counts ``chain``, or its own, as halted.

    mayanode ``keeper_halt.go:IsChainHalted``. A trading or signing halt is not
    one of these, although ``inbound_addresses`` says ``halted`` for the former.
    Maya's own chain counts, as its native transactions fail while it is halted.
    """
    keys = ["HALTCHAINGLOBAL"]
    for name in (chain, "MAYA"):
        keys += [f"HALT{name}CHAIN", f"SOLVENCYHALT{name}CHAIN"]
    for key in keys:
        if 0 < int(mimir.get(key, 0) or 0) < height:
            return key
    if int(mimir.get("NODEPAUSECHAINGLOBAL", 0) or 0) > height:
        return "NODEPAUSECHAINGLOBAL"
    return None


def require_lp_withdraw_open(
    thorchain: ThorchainLike, chain: str, *, protocol_payout: bool = False
) -> None:
    """Abort unless ``thorchain`` would accept an LP withdraw for ``chain``.

    The node refuses a withdraw "while chain is halted or paused LP actions"
    (thornode ``handler_withdraw.go``), and the trigger's fee is spent all the
    same. Where ``inbound_addresses`` reports ``chain_lp_actions_paused``
    (THORChain), that flag is the node's own verdict; where it does not (Maya),
    the ``PAUSELP``/``PAUSELP<chain>`` mimir keys stand in for it.

    ``protocol_payout`` is for a Maya withdraw triggered and paid out wholly in
    CACAO, which nothing on ``chain`` has to sign for. Maya's ``halted`` flag
    only means that trading is halted, so such a withdraw is judged by the keys
    its handler reads instead. Any other withdraw is refused then, and during a
    signing halt, which ``halted`` does not show: Maya would accept it, and owe
    the asset side until signing resumes.
    """
    network = _network_name(thorchain)
    status = thorchain.inbound_addresses().get(chain)
    if status is None:
        raise SwapAborted(f"{chain} is not listed by {network}'s inbound addresses")
    reasons = []
    if getattr(thorchain, "path_prefix", "thorchain") == "mayachain":
        mimir = thorchain.mimir()
        key = _maya_chain_halt_reason(mimir, chain, thorchain.last_height())
        asym_key = f"PAUSEASYMWITHDRAWAL-{chain}"
        # Any value counts: one that takes effect soon may do so before payout.
        signing_halted = any(
            int(mimir.get(k, 0) or 0) > 0
            for k in ("HALTSIGNING", f"HALTSIGNING{chain}")
        )
        if key:
            halted = "Maya's own" if "MAYA" in key else f"the {chain}"
            reasons.append(f"{halted} chain is halted (mimir {key})")
        elif protocol_payout:
            if int(mimir.get(asym_key, 0) or 0) > 0:
                reasons.append(f"one-sided payouts are paused (mimir {asym_key})")
        elif status.halted or signing_halted:
            what = "signing" if signing_halted else "trading"
            raise SwapAborted(
                f"{what} is halted for {chain} on {network}, so the "
                f"{chain} side of a withdraw may not be paid out until that "
                f"ends. Not broadcasting. A two-sided or CACAO-only position "
                f"can be taken out wholly as CACAO with --protocol-only"
            )
    elif status.halted:
        reasons.append(f"the {chain} chain is halted")
    if status.lp_actions_paused:
        reasons.append(f"LP actions paused for {chain}")
    elif status.lp_actions_paused is None:
        mimir = thorchain.mimir()
        reasons += [
            f"LP actions paused (mimir {key})"
            for key in ("PAUSELP", f"PAUSELP{chain}")
            if int(mimir.get(key, 0) or 0) >= 1
        ]
    if reasons:
        raise SwapAborted(
            f"{network} refuses LP withdraws now ({'; '.join(reasons)}); the "
            f"trigger would fail and its fee would be spent. Not broadcasting."
        )


class SwapSource(Protocol):
    """A source-chain adapter: builds + verifies its own swap, signs, broadcasts."""

    chain: str

    def build_and_verify(
        self, *, quote: Quote, request: SwapRequest, now: int, **kwargs: object
    ) -> Prepared: ...

    def build_and_verify_deposit(
        self,
        *,
        vault: str,
        memo: str | bytes,
        amount: int,
        now: int,
        **kwargs: object,
    ) -> Prepared:
        """Build + verify a non-quoted deposit to ``vault`` carrying ``memo``."""
        ...

    def sign(self, built: object) -> list[str]:
        """Sign the built swap; returns raw txs in broadcast order (1 or more)."""
        ...

    def broadcast(self, raws: list[str]) -> str:
        """Broadcast the signed txs in order; return the tracking txid (the last)."""
        ...


def prepare_swap(
    *,
    thorchain: ThorchainLike,
    adapter: SwapSource,
    request: SwapRequest,
    now: int,
    tolerance_bps: int = DEFAULT_TOLERANCE_BPS,
    streaming_interval: int | None = None,
    streaming_quantity: int | None = None,
    **build_kwargs: object,
) -> Prepared:
    """Run the chain-agnostic checks, then delegate build+verify to the adapter.

    Chain-specific inputs (UTXOs/fee_rate/change for BTC; nonce/gas/fees for ETH)
    are passed through ``build_kwargs`` to ``adapter.build_and_verify``.

    ``streaming_interval`` (blocks between sub-swaps) turns this into a streaming
    swap: the trade is split over blocks to cut slippage. When set, THORChain
    returns a memo carrying the ``…/interval/quantity`` suffix, which the adapter
    embeds and the verify gate binds like any other memo. ``streaming_quantity``
    of ``None``/``0`` lets the network pick the sub-swap count that minimises slip.
    """
    # A native source (RUNE/CACAO) is deposited to the chain itself via
    # MsgDeposit — there is no external inbound vault to look up. But the deposit
    # executes on the adapter's own network no matter which network produced the
    # quote, so the quoting client must be the home one: quoting THOR.RUNE on the
    # maya backend would return a Maya-priced memo (a refund minus the native fee
    # at best, a swap at unconfirmed terms at worst). This is a LOCAL identity
    # check — comparing the adapter's home path_prefix against the client's — so
    # a native swap that needs no vault data makes no inbound_addresses() call
    # (which would add a round trip and an uncaught-HTTP crash mode). The CLI
    # already pins native sources to their home backend; this guards a direct
    # library caller that pairs a native adapter with the wrong client.
    if getattr(adapter, "native_source", False):
        home = getattr(adapter, "home_path_prefix", None)
        actual = getattr(thorchain, "path_prefix", None)
        if home is not None and actual is not None and home != actual:
            raise SwapAborted(
                f"this backend ({actual}) is not {adapter.chain}'s home network, "
                f"but a native {request.from_asset} swap deposits on "
                f"{adapter.chain} itself — use the {adapter.chain}-native backend"
            )
    else:
        _require_tradable(thorchain, adapter.chain)

    try:
        # Streaming drops tolerance_bps (LIM=0) — the same shared rule backend
        # selection applies, so the executed swap quotes at the same limit.
        quote = thorchain.quote_swap(
            request.from_asset,
            request.to_asset,
            request.amount,
            request.destination,
            streaming_interval=streaming_interval,
            streaming_quantity=streaming_quantity,
            tolerance_bps=effective_tolerance_bps(tolerance_bps, streaming_interval),
        )
    except ThorchainError as exc:
        raise SwapAborted(
            explain_quote_error(exc, tolerance_bps, _network_name(thorchain))
        ) from exc
    if request.amount < quote.recommended_min_amount_in:
        raise SwapAborted(
            f"amount {request.amount} is below the recommended minimum "
            f"{quote.recommended_min_amount_in}; swap would be uneconomical"
        )
    if not quote.memo:
        raise SwapAborted(
            f"{_network_name(thorchain)} quote returned no memo (missing destination?)"
        )
    # parse_quote tolerates a missing inbound_address because native (RUNE/
    # CACAO) quotes legitimately have none — but an external-chain source pays
    # *to* that vault, so an empty one (degraded/malformed node response) must
    # abort here, not crash inside signing or build a tx around "".
    if not getattr(adapter, "native_source", False) and not quote.inbound_address:
        raise SwapAborted(
            "quote returned no inbound vault address (malformed or degraded "
            "node response); not building a transaction"
        )

    return adapter.build_and_verify(
        quote=quote, request=request, now=now, **build_kwargs
    )


def prepare_liquidity(
    *,
    thorchain: ThorchainLike,
    adapter: SwapSource,
    memo: str,
    amount: int | None,
    now: int,
    **build_kwargs: object,
) -> Prepared:
    """Prepare an (experimental) liquidity add/withdraw deposit to the vault.

    ``amount`` of ``None`` means "use the chain's dust threshold" (for withdraws,
    where the deposit is just a trigger).

    Caveat (less verifiable than a swap by construction): the vault here comes
    from ``inbound_addresses`` and the verify gate then checks the tx pays that
    same address — the same input on both sides. A swap cross-checks the vault
    against an independent quote; LP has no second source, so a compromised
    THORNode response is not caught here. The ``+:POOL`` / ``-:POOL:bps`` memos
    are simple and unit-tested, and LP is opt-in experimental. Treat the vault
    as trusted only as far as you trust the configured THORNode.
    """
    status = _require_tradable(thorchain, adapter.chain)
    if not status.address:
        raise SwapAborted(f"no inbound vault address for {adapter.chain}")
    # An add-liquidity deposit (memo "+:POOL") is refunded minus gas while LP is
    # paused, so check the mimir toggles first. Withdraws ("-:…") are checked
    # once for every route, by require_lp_withdraw_open in the CLI.
    if memo.startswith("+"):
        pool = memo.split(":")[1] if ":" in memo else ""
        reason = lp_deposit_pause_reason(thorchain.mimir(), pool)
        if reason:
            raise SwapAborted(
                f"{_network_name(thorchain)} has LP deposits paused (mimir {reason}); "
                f"an add would "
                f"be observed and then refunded minus gas. Not broadcasting."
            )
    # A withdraw (amount=None) triggers with a nominal deposit one base unit
    # OVER the chain's dust_threshold: the vaults ignore an inbound of exactly
    # the threshold. Three BTC triggers of exactly 10000 sats (Maya's BTC
    # dust_threshold) were never observed, and the only BTC-side withdraw
    # Midgard records sent 10001. A 10001-sat trigger from the holding address
    # paid out on 2026-11-27 — but the sender changed in the same attempt, so
    # that success alone does not show which of the two mattered. The
    # threshold is legitimately 0 on EVM chains
    # (Maya reports "0" for ETH/ARB/KUJI/THOR): a 0-value native tx carrying the
    # memo is exactly how those chains trigger a withdraw, so 0 stays 0 and
    # must NOT be treated as an error here — doing so locked every EVM LP
    # position.
    dust = status.dust_threshold
    if amount is None:
        # One *spendable* unit over: 1 base unit, except on a chain whose
        # amounts come in coarser steps (ADA: a lovelace, TRX: a sun).
        deposit_amount = dust + adapter.amount_step if dust > 0 else 0
    else:
        # dust_threshold is in the chain's native coin; a token add's amount is
        # in the token, so the two do not compare.
        token = "-" in memo.split(":")[1] if ":" in memo else False
        if dust > 0 and amount <= dust and not token:
            # Unobserved is not refunded: the deposit is simply gone.
            raise SwapAborted(
                f"{amount} base units is at or below {adapter.chain}'s dust "
                f"threshold ({dust}); the vault would never observe it and the "
                f"deposit would be lost"
            )
        deposit_amount = amount
    return adapter.build_and_verify_deposit(
        vault=status.address, memo=memo, amount=deposit_amount, now=now, **build_kwargs
    )


def execute_swap(
    prepared: Prepared, adapter: SwapSource, *, confirm: bool
) -> SwapResult:
    """Sign and broadcast a prepared swap. Refuses unless the verify gate passed.

    With ``confirm=False`` this is a dry run: nothing is signed or broadcast.
    """
    if not prepared.safe:
        raise SwapAborted(
            "verify gate refused the transaction: " + "; ".join(prepared.problems)
        )
    if not confirm:
        return SwapResult(prepared=prepared, txid=None, broadcast=False)
    raws = adapter.sign(prepared.built)
    txid = adapter.broadcast(raws)
    return SwapResult(prepared=prepared, txid=txid, broadcast=True)


# --- symmetric (two-sided) liquidity ----------------------------------------


class PartialSymmetricAdd(BroadcastError):
    """The protocol leg is broadcast but the asset leg failed — position pending.

    The one outcome a symmetric add cannot undo. It subclasses
    :class:`BroadcastError` so an existing ``except BroadcastError`` still
    catches it, but carries ``protocol_txid`` so the caller can tell the user
    exactly what is live on-chain rather than reporting a bare failure.
    """

    def __init__(self, protocol_txid: str, cause: Exception) -> None:
        super().__init__(
            f"the protocol leg IS BROADCAST (txid {protocol_txid}) but the asset "
            f"leg failed: {cause}"
        )
        self.protocol_txid = protocol_txid
        self.cause = cause


@dataclasses.dataclass(frozen=True)
class SymmetricPrepared:
    """Both legs of a symmetric add, built and gated but not broadcast."""

    asset: Prepared
    protocol: Prepared
    pool: str
    asset_amount: int  # THORChain 1e8 units of the pool asset
    protocol_amount: int  # RUNE/CACAO native base units (1e8 / 1e10)
    asset_address: str
    protocol_address: str
    asset_memo: str
    protocol_memo: str

    @property
    def problems(self) -> list[str]:
        """Both gates' problems, labelled by leg (either one blocks the add)."""
        return [f"asset leg: {p}" for p in self.asset.problems] + [
            f"protocol leg: {p}" for p in self.protocol.problems
        ]

    @property
    def safe(self) -> bool:
        return self.asset.safe and self.protocol.safe


@dataclasses.dataclass(frozen=True)
class SymmetricResult:
    prepared: SymmetricPrepared
    protocol_txid: str | None
    asset_txid: str | None
    broadcast: bool


def prepare_symmetric_liquidity(
    *,
    thorchain: ThorchainLike,
    asset_adapter: SwapSource,
    protocol_adapter,  # noqa: ANN001 (chains.cosmos.CosmosAdapter)
    pool: str,
    asset_amount: int,
    asset_address: str,
    protocol_address: str,
    mnemonic: str,
    now: int,
    **asset_build_kwargs: object,
) -> SymmetricPrepared:
    """Build + gate **both** legs of a symmetric add, broadcasting neither.

    The asset leg deposits ``asset_amount`` to the asset chain's inbound vault
    with memo ``+:POOL:<protocol_address>``; the protocol leg is a native
    ``MsgDeposit`` of the pool-ratio-matched RUNE/CACAO amount with memo
    ``+:POOL:<asset_address>``. The protocol pairs them by matching each memo's
    referenced address against the *other* leg's observed sender, which is why
    ``asset_address`` must be the address the asset leg will actually send from.
    For an account-model chain that is the single derived address; a UTXO source
    has no unambiguous sender (the protocol observes ``vin[0]`` by convention),
    so callers should not offer this for one — see docs/liquidity-symmetric.md.

    Every check that can refuse the add happens before either leg is built, so
    an abort here means nothing was signed and nothing is live.
    """
    from swapsack.liquidity import pair_amount, symmetric_add_memo

    # The LP-pause check must happen here rather than per-leg: the protocol leg
    # goes to the chain itself, not to an inbound vault, so it never passes
    # through prepare_liquidity's gate and would otherwise be unchecked. A
    # paused pool refunds an add minus gas — on two chains, here.
    reason = lp_deposit_pause_reason(thorchain.mimir(), pool)
    if reason:
        raise SwapAborted(
            f"{_network_name(thorchain)} has LP deposits paused (mimir {reason}); "
            f"a symmetric add would be observed and then refunded minus gas on "
            f"both legs. Not broadcasting."
        )
    status = _require_tradable(thorchain, asset_adapter.chain)
    if not status.address:
        raise SwapAborted(f"no inbound vault address for {asset_adapter.chain}")

    depth = thorchain.pool(pool)
    protocol_amount = pair_amount(
        asset_amount, depth.balance_asset, depth.balance_protocol
    )
    _require_protocol_balance(
        protocol_adapter,
        protocol_address,
        protocol_amount,
        what=f"the {protocol_adapter.symbol} leg",
        why=" at the current pool ratio",
    )

    asset_memo = symmetric_add_memo(pool, protocol_address)
    protocol_memo = symmetric_add_memo(pool, asset_address)
    asset_leg = asset_adapter.build_and_verify_deposit(
        vault=status.address,
        memo=asset_memo,
        amount=asset_amount,
        now=now,
        mnemonic=mnemonic,
        **asset_build_kwargs,
    )
    protocol_leg = protocol_adapter.build_and_verify_native_deposit(
        memo=protocol_memo,
        amount=protocol_amount,
        mnemonic=mnemonic,
        now=now,
    )
    return SymmetricPrepared(
        asset=asset_leg,
        protocol=protocol_leg,
        pool=pool,
        asset_amount=asset_amount,
        protocol_amount=protocol_amount,
        asset_address=asset_address,
        protocol_address=protocol_address,
        asset_memo=asset_memo,
        protocol_memo=protocol_memo,
    )


def execute_symmetric_liquidity(
    prepared: SymmetricPrepared,
    *,
    asset_adapter: SwapSource,
    protocol_adapter,  # noqa: ANN001 (chains.cosmos.CosmosAdapter)
    confirm: bool,
) -> SymmetricResult:
    """Broadcast both legs, protocol first. Refuses unless *both* gates passed.

    Order is deliberate. The protocol leg is native, cheap and fast, so if it
    fails nothing is live and the expensive asset leg is simply never sent —
    the benign failure, and the one we can still choose. Reversing the order
    would risk stranding the costly leg instead.

    If the asset leg fails *after* the protocol leg is out, the position is
    genuinely half-added and :class:`PartialSymmetricAdd` carries the live txid.
    """
    if not prepared.safe:
        raise SwapAborted(
            "verify gate refused the transaction: " + "; ".join(prepared.problems)
        )
    if not confirm:
        return SymmetricResult(
            prepared=prepared, protocol_txid=None, asset_txid=None, broadcast=False
        )
    # Nothing is live yet, so a failure here propagates as an ordinary error.
    protocol_txid = protocol_adapter.broadcast(
        protocol_adapter.sign(prepared.protocol.built)
    )
    try:
        asset_txid = asset_adapter.broadcast(asset_adapter.sign(prepared.asset.built))
    except Exception as exc:
        raise PartialSymmetricAdd(protocol_txid, exc) from exc
    return SymmetricResult(
        prepared=prepared,
        protocol_txid=protocol_txid,
        asset_txid=asset_txid,
        broadcast=True,
    )


# --- protocol-side-only liquidity and Maya's CACAO Pool ---------------------


def prepare_protocol_only_liquidity(
    *,
    thorchain: ThorchainLike,
    protocol_adapter,  # noqa: ANN001 (chains.cosmos.CosmosAdapter)
    pool: str,
    amount: int,
    protocol_address: str,
    mnemonic: str,
    now: int,
) -> tuple[Prepared, LiquidityPosition | None]:
    """Build + gate a RUNE/CACAO-only add to ``pool`` (no asset deposited).

    A native ``MsgDeposit`` of ``amount`` (native base units) with the plain
    ``+:POOL`` memo: no paired address, so the protocol files the position under
    the signer with an empty asset address, and withdrawing it pays out entirely
    in RUNE/CACAO. Like a single-sided asset add it takes entry slip.

    The record is keyed by the signer, so an existing one changes that: a
    symmetric position absorbs the deposit (and withdraws proportionally with
    it), and a pending one refuses it. Returns the existing record, if any, so
    the caller can say which.
    """
    from swapsack.liquidity import add_liquidity_memo

    reason = lp_deposit_pause_reason(thorchain.mimir(), pool)
    if reason:
        raise SwapAborted(
            f"{_network_name(thorchain)} has LP deposits paused (mimir {reason}); "
            f"the add would be refunded minus the fee. Not broadcasting."
        )
    existing = thorchain.liquidity_provider(pool, protocol_address)
    if existing is not None and not existing.units:
        # handler_add_liquidity.go pins a pending record's asset address, and
        # an add with none is refused (errAddLiquidityMismatchAddr).
        raise SwapAborted(
            f"{protocol_address} has a pending (unpaired) add in {pool}; a "
            f"one-sided add would be refused and the fee spent. Let the pending "
            f"leg pair or be refunded first"
        )
    status = thorchain.pool(pool).status
    if status and status != "Available":
        # handler_add_liquidity.go: "cannot add single sided liquidity while a
        # pool is staged".
        raise SwapAborted(
            f"{pool} is {status} on {_network_name(thorchain)}; a one-sided add "
            f"needs an Available pool and would be refunded minus the fee"
        )
    _require_protocol_balance(
        protocol_adapter, protocol_address, amount, what="the add"
    )
    prepared = protocol_adapter.build_and_verify_native_deposit(
        memo=add_liquidity_memo(pool), amount=amount, mnemonic=mnemonic, now=now
    )
    return prepared, existing


def _protocol_pool(thorchain: ThorchainLike) -> ProtocolPool:
    """The protocol pool ``thorchain``'s network runs, or abort."""
    from swapsack.liquidity import PROTOCOL_POOLS

    pool = PROTOCOL_POOLS.get(getattr(thorchain, "path_prefix", ""))
    if pool is None:
        raise SwapAborted(f"{_network_name(thorchain)} has no CACAO Pool or RUNEPool")
    return pool


def _require_protocol_pool(thorchain: ThorchainLike, op: str) -> ProtocolPool:
    """Abort unless the network's protocol pool takes ``op`` (DEPOSIT/WITHDRAW).

    Both networks gate on ``<TOKEN>POOLENABLED``. THORChain also halts each
    direction from a block height (``RUNEPOOLHALTDEPOSIT`` / ``…WITHDRAW``:
    halted once ``height >= value > 0``), which Maya lacks, so those keys are
    simply absent there. Each refusal would cost the fee.
    """
    pool = _protocol_pool(thorchain)
    network = _network_name(thorchain)
    mimir = thorchain.mimir()
    if int(mimir.get(f"{pool.token}POOLENABLED", 0) or 0) < 1:
        raise SwapAborted(
            f"{network} has the {pool.name} disabled (mimir {pool.token}POOLENABLED);"
            f" the transaction would be refused and the fee spent. Not broadcasting."
        )
    halt_key = f"{pool.token}POOLHALT{op}"
    halt = int(mimir.get(halt_key, 0) or 0)
    if halt > 0 and thorchain.last_height() >= halt:
        raise SwapAborted(
            f"{network} has {pool.name} {op.lower()}s halted since block {halt} "
            f"(mimir {halt_key}); the transaction would be refused and the fee "
            f"spent. Not broadcasting."
        )
    return pool


def pool_maturity_blocks(thorchain: ThorchainLike) -> int:
    """Blocks a protocol-pool deposit stays locked: mimir, else the constant.

    The node falls back to its constant when the mimir key is unset (Maya
    14400, THORChain 1296000 ≈ 90 days), so reading a missing key as 0 would
    pass withdraws the node refuses. Neither known → abort.
    """
    pool = _protocol_pool(thorchain)
    key = f"{pool.token}POOLDEPOSITMATURITYBLOCKS"
    mimir = thorchain.mimir()
    if key in mimir:
        return int(mimir[key])
    constant = (
        thorchain.constants()
        .get("int_64_values", {})
        .get(f"{pool.token}PoolDepositMaturityBlocks")
    )
    if constant is None:
        raise SwapAborted(
            f"cannot tell the {pool.name} maturity ({key} is in neither mimir "
            f"nor constants); refusing rather than guessing"
        )
    return int(constant)


def prepare_pool_deposit(
    *,
    thorchain: ThorchainLike,
    protocol_adapter,  # noqa: ANN001 (chains.cosmos.CosmosAdapter)
    amount: int,
    address: str,
    mnemonic: str,
    now: int,
) -> Prepared:
    """Build + gate a ``pool+`` deposit of ``amount`` (native base units)."""
    from swapsack.liquidity import POOL_DEPOSIT_MEMO

    pool = _require_protocol_pool(thorchain, "DEPOSIT")
    _require_protocol_balance(
        protocol_adapter, address, amount, what=f"the {pool.name} deposit"
    )
    return protocol_adapter.build_and_verify_native_deposit(
        memo=POOL_DEPOSIT_MEMO, amount=amount, mnemonic=mnemonic, now=now
    )


def prepare_pool_withdraw(
    *,
    thorchain: ThorchainLike,
    protocol_adapter,  # noqa: ANN001 (chains.cosmos.CosmosAdapter)
    basis_points: int,
    address: str,
    mnemonic: str,
    now: int,
) -> tuple[Prepared, PoolProviderPosition]:
    """Build + gate a ``pool-:<bps>`` trigger (zero coin); return the position.

    The handler refuses a withdraw before ``<TOKEN>POOLDEPOSITMATURITYBLOCKS``
    have passed since the last deposit, and the fee is spent all the same, so
    that is checked here against the current height.
    """
    from swapsack.liquidity import POOL_WITHDRAW_AMOUNT, pool_withdraw_memo

    memo = pool_withdraw_memo(basis_points)
    pool = _require_protocol_pool(thorchain, "WITHDRAW")
    position = thorchain.pool_provider(address)
    if position is None:
        raise SwapAborted(f"{address} has no {pool.name} position to withdraw")
    maturity = pool_maturity_blocks(thorchain)
    left = position.last_deposit_height + maturity - thorchain.last_height()
    if left > 0:
        raise SwapAborted(
            f"the last {pool.name} deposit matures in {left} more blocks "
            f"(~{left * BLOCK_SECONDS / 86400:.1f} days); the withdraw "
            f"would be refused and the fee spent"
        )
    prepared = protocol_adapter.build_and_verify_native_deposit(
        memo=memo, amount=POOL_WITHDRAW_AMOUNT, mnemonic=mnemonic, now=now
    )
    return prepared, position
