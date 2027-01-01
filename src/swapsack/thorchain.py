"""Client for the THORChain REST API: swap quotes, inbound addresses, status.

All monetary amounts are expressed in THORChain's fixed 1e8 base units,
regardless of the underlying asset's native precision (1 BTC, 1 ETH and 1 RUNE
are all ``100_000_000`` here).

The pure parsing helpers (:func:`parse_quote`, :func:`parse_inbound_addresses`)
are kept free of any I/O so they can be tested against recorded responses; the
HTTP plumbing comes from :class:`swapsack.net.HttpClient`.
"""

from __future__ import annotations

import dataclasses
import re
from typing import TYPE_CHECKING, Any

from swapsack.addresses import is_cashaddr_beyond_hash160, strip_cashaddr_prefix
from swapsack.net import DEFAULT_RETRIES, FailoverHttpClient

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence


THORCHAIN_UNIT = 100_000_000
# Public THORNode REST endpoints, tried in order (ThorchainClient pins the first
# that answers). Nine Realms wound down: thornode.ninerealms.com and its
# thornode.thorchain.network gateway were permanently retired (no A record since
# 2026-07-12) and are removed — a dead node isn't free, the client pays its
# DNS/connection-timeout before falling through. thornode.thorchain.liquify.com
# is out too: its TLS cert expired 2024-02-07 and was never renewed.
# thornode.thorswap.net sits behind a Cloudflare bot-challenge (403 to a CLI),
# so it's unusable here too.
# The Liquify gateway is the one reliably CLI-reachable public node; add more as
# they appear, or override with SWAPSACK_THORNODE (a single URL) to point at your
# own node.
DEFAULT_BASE_URL = "https://gateway.liquify.com/chain/thorchain_api"
DEFAULT_BASE_URLS: tuple[str, ...] = (DEFAULT_BASE_URL,)
# Default price tolerance for a quote, in basis points. Defined here (not in
# swap.py) so the client default matches the ThorchainLike protocol default
# without a circular import.
DEFAULT_TOLERANCE_BPS = 300


class ThorchainError(RuntimeError):
    """Raised when the THORChain API returns an error response."""


class TradingHalted(ThorchainError):
    """The node refused a quote because trading is halted (a mimir HALT key).

    A ThorchainError like any other to the swap path and the backend fallback;
    distinct so the live test suite can skip on a halt the network declared
    (THORChain's BTC halt of 2026-11-28) instead of failing on it.
    """


# The node's wording for a quote refused under a trading halt (THORChain and
# Maya share it).
_HALT_MARKER = "trading is halted"


def _quote_error(message: str) -> ThorchainError:
    """The exception for a quote the node refused with ``message``."""
    cls = TradingHalted if _HALT_MARKER in message else ThorchainError
    return cls(message)


@dataclasses.dataclass(frozen=True)
class ChainStatus:
    """Per-chain state from ``/thorchain/inbound_addresses``."""

    chain: str
    gas_rate: int
    gas_rate_units: str
    outbound_fee: int
    dust_threshold: int
    halted: bool
    global_trading_paused: bool
    chain_trading_paused: bool
    address: str = ""  # inbound vault address (for non-quoted deposits, e.g. LP)
    router: str | None = None  # EVM router contract, when present
    # THORChain's own "LP actions paused" verdict for the chain (adds AND
    # withdraws); None where the node does not report it (Maya).
    lp_actions_paused: bool | None = None

    @property
    def tradable(self) -> bool:
        """True only if no halt or pause flag is set for this chain."""
        return not (
            self.halted or self.global_trading_paused or self.chain_trading_paused
        )


# THORChain accounting is a fixed 1e8 for (almost) every asset. Maya's native
# CACAO is the exception: it is 1e10 (10 decimals). Amounts denominated in the
# destination asset (quote output, fee breakdown) must divide by the asset's own
# unit, not the 1e8 default, or CACAO renders 100x too large. Keyed by the full
# THORChain/Maya asset string (e.g. "MAYA.CACAO"). Must agree with the adapter
# decimals (maya.CACAO_DECIMALS etc.) — this module stays free of the heavy
# adapter imports, so tests cross-check the two instead of deriving one from
# the other.
_ASSET_UNITS: dict[str, int] = {"MAYA.CACAO": 10**10}


def asset_unit(asset: str) -> int:
    """Base units per whole coin for a THORChain/Maya ``asset`` string.

    Defaults to :data:`THORCHAIN_UNIT` (1e8); only assets that deviate (Maya's
    1e10 CACAO) need an entry.
    """
    return _ASSET_UNITS.get(asset, THORCHAIN_UNIT)


# The two wordings of one refusal: the swap's emit, after fees, fell below the
# limit the quote derived from ``tolerance_bps``. THORChain phrases it at the
# swap; Maya at its tx-out manager, whose string its own source marks as not to
# be changed. Both carry the emitted amount and the limit, in that order.
_TOLERANCE_REJECTIONS = (
    re.compile(r"emit asset (\d+) less than price limit (\d+)"),
    re.compile(r"outbound amount does not meet requirements \((\d+)/(\d+)\)"),
)


def tolerance_rejection(message: str) -> tuple[int, int] | None:
    """The (emit, limit) of a refusal for falling below the price limit."""
    for pattern in _TOLERANCE_REJECTIONS:
        if (found := pattern.search(message)) is not None:
            return int(found[1]), int(found[2])
    return None


@dataclasses.dataclass(frozen=True)
class SwapFees:
    """Fee breakdown from a quote, denominated in the destination asset."""

    asset: str
    outbound: int
    affiliate: int
    liquidity: int
    total: int
    slippage_bps: int
    total_bps: int

    def breakdown(self, symbol: str) -> list[str]:
        """Itemised, human-readable cost lines for the destination ``symbol``.

        Amounts are in the destination asset's own base units (1e8 for almost
        everything; 1e10 for Maya's CACAO — see :func:`asset_unit`). On THORChain
        the *liquidity* fee **is** the slip (a bigger trade vs. the pool depth
        costs more), so it is labelled slip/swap; ``outbound`` is the flat fee to
        deliver the output on the destination chain. This is the quoted cost
        only — the inbound (source-chain) tx fee is separate and printed by the
        per-chain swap path.
        """
        unit = asset_unit(self.asset)
        lines = [
            f"  slip/swap fee  {self.liquidity / unit:.8f} {symbol}"
            f"  ({self.slippage_bps} bps)",
            f"  outbound fee   {self.outbound / unit:.8f} {symbol}  (flat)",
        ]
        if self.affiliate:
            lines.append(f"  affiliate      {self.affiliate / unit:.8f} {symbol}")
        lines.append(
            f"  quoted total   {self.total / unit:.8f} {symbol}"
            f"  ({self.total_bps} bps of input)"
        )
        return lines


@dataclasses.dataclass(frozen=True)
class Quote:
    """A swap quote from ``/thorchain/quote/swap``.

    ``memo`` is only returned when a ``destination`` was supplied. ``router`` is
    set for EVM source chains, where deposits go through a router contract rather
    than a plain transfer.
    """

    inbound_address: str
    expected_amount_out: int
    memo: str | None
    fees: SwapFees
    recommended_min_amount_in: int
    expiry: int
    dust_threshold: int
    recommended_gas_rate: int
    gas_rate_units: str
    router: str | None
    max_streaming_quantity: int
    streaming_swap_blocks: int
    total_swap_seconds: int
    raw: Mapping[str, Any]

    @property
    def sub_swaps(self) -> int:
        """How many sub-swaps the memo asks for; 1 is an ordinary swap.

        Read from the memo's ``LIM/INTERVAL/QUANTITY`` field, because
        ``max_streaming_quantity`` is what the network would allow, not what
        was asked for. A quantity of 0 lets the network use that maximum.
        """
        parts = self._limit_field()
        if len(parts) < 3:
            return 1
        return max(1, int(parts[2] or 0) or self.max_streaming_quantity)

    @property
    def price_limit(self) -> int:
        """The least output the memo accepts, in the output asset's base units.

        0 when it accepts any price.
        """
        limit = self._limit_field()[0]
        return int(limit) if limit.isdecimal() else 0

    def _limit_field(self) -> list[str]:
        fields = (self.memo or "").split(":")
        return (fields[3] if len(fields) > 3 else "").split("/")


def _int(value: str | int) -> int:
    """Coerce THORChain's stringly-typed integers (e.g. ``"7761"``) to int."""
    return int(value)


@dataclasses.dataclass(frozen=True)
class PoolDepth:
    """A pool's current depths, from ``/pool/{asset}``; used to value the RUNE/
    CACAO side of an LP position in asset terms. 1e8 base units (Maya names the
    protocol balance ``balance_cacao`` where THORChain uses ``balance_rune``)."""

    asset: str
    balance_asset: int
    balance_protocol: int
    # "Available", "Staged", …; empty when the node did not say. A RUNE/CACAO-
    # only add to a non-Available pool is refunded minus the fee.
    status: str = ""

    @property
    def asset_per_protocol(self) -> float:
        """Asset units per 1 unit of RUNE/CACAO (0 for an empty/absent pool)."""
        if not self.balance_protocol:
            return 0.0
        return self.balance_asset / self.balance_protocol


def parse_pool_depth(payload: dict[str, Any]) -> PoolDepth:
    protocol = payload.get("balance_rune", payload.get("balance_cacao", "0"))
    return PoolDepth(
        asset=payload.get("asset", ""),
        balance_asset=_int(payload.get("balance_asset", "0")),
        balance_protocol=_int(protocol),
        status=payload.get("status", ""),
    )


@dataclasses.dataclass(frozen=True)
class LiquidityPosition:
    """A wallet's stake in a pool, from ``pool/{asset}/liquidity_provider/{addr}``.

    All amounts are THORChain 1e8 base units (1 whole asset == ``100_000_000``).
    ``asset_redeem_value`` is what is currently redeemable on this chain's side;
    ``protocol_redeem_value`` is the RUNE (THORChain) / CACAO (Maya) side, which
    is non-zero for symmetric or aged single-sided positions. A single-sided
    withdraw converts that side back to the asset, so given a pool price we fold
    it into a total; without one we flag it rather than silently drop it.

    ``*_deposit_value`` is the protocol's per-side valuation of the position at
    deposit time, **not** what the wallet sent: even a single-sided asset add
    gets a non-zero RUNE/CACAO ``deposit_value`` (the protocol books your units
    across both sides). So the two legs together are the contribution; we never
    show the raw protocol leg (it isn't asset units and can't be added to them),
    but fold it into one asset-equivalent figure at the pool price.
    """

    pool: str
    asset_address: str
    units: int
    asset_redeem_value: int
    pending_asset: int
    protocol_redeem_value: int
    asset_deposit_value: int = 0
    protocol_deposit_value: int = 0
    # RUNE/CACAO waiting for its asset leg (a pending symmetric add).
    pending_protocol: int = 0
    # The RUNE/CACAO address that keys a paired position; empty for an
    # asset-only one. Its history (Midgard) is fetched under this address.
    protocol_address: str = ""


def parse_liquidity_provider(payload: dict[str, Any]) -> LiquidityPosition | None:
    """Parse a ``liquidity_provider`` response, or ``None`` when nothing's worth
    reporting.

    An address with no position answers HTTP 200 with ``units: "0"`` (not a 404),
    and a fully-withdrawn position can linger with units but nothing redeemable;
    both collapse to ``None``. Maya names the protocol side ``cacao_*`` where
    THORChain uses ``rune_*``.
    """
    if "error" in payload:
        return None
    redeem = payload.get("rune_redeem_value", payload.get("cacao_redeem_value", "0"))
    deposit = payload.get("rune_deposit_value", payload.get("cacao_deposit_value", "0"))
    pos = LiquidityPosition(
        pool=payload.get("asset", ""),
        asset_address=payload.get("asset_address", ""),
        units=_int(payload.get("units", "0")),
        asset_redeem_value=_int(payload.get("asset_redeem_value", "0")),
        pending_asset=_int(payload.get("pending_asset", "0")),
        pending_protocol=_int(
            payload.get("pending_rune", payload.get("pending_cacao", "0"))
        ),
        protocol_redeem_value=_int(redeem),
        asset_deposit_value=_int(payload.get("asset_deposit_value", "0")),
        protocol_deposit_value=_int(deposit),
        protocol_address=payload.get("rune_address")
        or payload.get("cacao_address")
        or "",
    )
    if not (
        pos.asset_redeem_value
        or pos.pending_asset
        or pos.pending_protocol
        or pos.protocol_redeem_value
    ):
        return None
    return pos


@dataclasses.dataclass(frozen=True)
class PoolProviderPosition:
    """A wallet's share of Maya's CACAO Pool or THORChain's RUNEPool.

    From ``cacao_provider/{addr}`` / ``rune_provider/{addr}``, which answer the
    same shape. Amounts are the native base units (CACAO 1e10, RUNE 1e8).
    ``value`` is what the units are worth now, ``pnl`` its gain over what was
    deposited net of withdrawals, and ``last_deposit_height`` starts the
    maturity lock a withdraw has to wait out.
    """

    address: str
    units: int
    value: int
    pnl: int
    deposit_amount: int
    last_deposit_height: int


def parse_pool_provider(payload: dict[str, Any]) -> PoolProviderPosition | None:
    """Parse a ``pool_provider`` response; ``None`` when there is no position.

    An address that never deposited answers HTTP 200 with zero units, like the
    LP endpoint does.
    """
    if "error" in payload or not _int(payload.get("units", "0")):
        return None
    return PoolProviderPosition(
        address=payload.get("cacao_address", payload.get("rune_address", "")),
        units=_int(payload["units"]),
        value=_int(payload.get("value", "0")),
        pnl=_int(payload.get("pnl", "0")),
        deposit_amount=_int(payload.get("deposit_amount", "0")),
        last_deposit_height=_int(payload.get("last_deposit_height", 0)),
    )


def parse_last_height(payload: list[dict[str, Any]]) -> int:
    """The protocol chain's own block height from a ``lastblock`` response.

    Every entry carries it (``mayachain`` / ``thorchain``) next to that external
    chain's observation heights, which are a different chain's blocks.
    """
    heights = [
        _int(entry[key])
        for entry in payload
        for key in ("mayachain", "thorchain")
        if key in entry
    ]
    if not heights:
        raise ValueError("lastblock carried no protocol height")
    return max(heights)


def normalize_txid(txid: str) -> str:
    """Normalise a user-supplied txid to the form thornode/mayanode index by.

    EVM tx hashes are quoted with a ``0x`` prefix by explorers, wallets and our
    own broadcast output, but THORChain/Maya store and look up observed inbound
    hashes *without* it. ``tx/status`` answers an unknown hash with an empty
    "never observed" body (not a 404), so passing the prefix verbatim makes an
    already-confirmed inbound look perpetually stuck. UTXO/Cosmos txids carry no
    ``0x`` prefix, so stripping it is a no-op for them (and the endpoint
    uppercases the hex itself, so case needs no handling here).
    """
    return txid.removeprefix("0x").removeprefix("0X")


def parse_inbound_addresses(payload: list[dict[str, Any]]) -> dict[str, ChainStatus]:
    """Parse the ``/thorchain/inbound_addresses`` array, keyed by chain."""
    chains: dict[str, ChainStatus] = {}
    for entry in payload:
        # Read every field with .get: a partial/degraded thornode response must
        # degrade to defaults (and let the halt/pause flags gate tradability),
        # not raise KeyError mid-swap-prep.
        chain = entry.get("chain", "")
        chains[chain] = ChainStatus(
            chain=chain,
            gas_rate=_int(entry.get("gas_rate", 0)),
            gas_rate_units=entry.get("gas_rate_units", ""),
            outbound_fee=_int(entry.get("outbound_fee", 0)),
            dust_threshold=_int(entry.get("dust_threshold", 0)),
            halted=bool(entry.get("halted", False)),
            global_trading_paused=bool(entry.get("global_trading_paused", False)),
            chain_trading_paused=bool(entry.get("chain_trading_paused", False)),
            address=entry.get("address", ""),
            router=entry.get("router"),
            lp_actions_paused=(
                None
                if entry.get("chain_lp_actions_paused") is None
                else bool(entry["chain_lp_actions_paused"])
            ),
        )
    return chains


def parse_quote(payload: dict[str, Any]) -> Quote:
    """Parse a ``/thorchain/quote/swap`` response into a :class:`Quote`.

    Raises :class:`ThorchainError` if the payload carries an ``error`` field.
    """
    if "error" in payload:
        raise _quote_error(str(payload["error"]))
    fees = payload["fees"]
    return Quote(
        # A native-source (RUNE/CACAO) swap is a MsgDeposit to the chain itself,
        # so the quote carries no inbound vault address.
        inbound_address=payload.get("inbound_address", ""),
        expected_amount_out=_int(payload["expected_amount_out"]),
        memo=payload.get("memo"),
        fees=SwapFees(
            asset=fees["asset"],
            outbound=_int(fees["outbound"]),
            affiliate=_int(fees["affiliate"]),
            liquidity=_int(fees["liquidity"]),
            total=_int(fees["total"]),
            slippage_bps=_int(fees["slippage_bps"]),
            total_bps=_int(fees["total_bps"]),
        ),
        recommended_min_amount_in=_int(payload["recommended_min_amount_in"]),
        expiry=_int(payload["expiry"]),
        # dust/gas fields describe the inbound tx on an external source chain; a
        # native-source (RUNE/CACAO) MsgDeposit quote omits them.
        dust_threshold=_int(payload.get("dust_threshold", 0)),
        recommended_gas_rate=_int(payload.get("recommended_gas_rate", 0)),
        gas_rate_units=payload.get("gas_rate_units", ""),
        router=payload.get("router"),
        max_streaming_quantity=_int(payload.get("max_streaming_quantity", 0)),
        streaming_swap_blocks=_int(payload.get("streaming_swap_blocks", 0)),
        total_swap_seconds=_int(payload.get("total_swap_seconds", 0)),
        raw=payload,
    )


class ThorchainClient(FailoverHttpClient):
    """Thin wrapper around a thornode-style REST API.

    Used for both THORChain (``path_prefix="thorchain"``) and its fork Maya
    (``path_prefix="mayachain"``) — the API shape and ``=:`` memos are identical.
    """

    def __init__(
        self,
        base_url: str | Sequence[str] = DEFAULT_BASE_URLS,
        client_id: str | None = None,
        timeout: float = 20.0,
        path_prefix: str = "thorchain",
        retries: int = DEFAULT_RETRIES,
    ) -> None:
        super().__init__(base_url, timeout=timeout, retries=retries)
        self.path_prefix = path_prefix
        self._headers = {"x-client-id": client_id} if client_id else {}

    def inbound_addresses(self) -> dict[str, ChainStatus]:
        resp = self._get_with_fallback(
            f"{self.path_prefix}/inbound_addresses",
            headers=self._headers,
        )
        resp.raise_for_status()
        return parse_inbound_addresses(resp.json())

    def tx_status(self, txid: str) -> dict[str, Any]:
        resp = self._get_with_fallback(
            f"{self.path_prefix}/tx/status/{normalize_txid(txid)}",
            headers=self._headers,
        )
        resp.raise_for_status()
        return resp.json()

    def native_tx(self, txid: str) -> dict[str, Any] | None:
        """The block result of a tx on this network itself, or None if unknown.

        A native MsgDeposit/MsgSend that failed in its block is never
        "observed", so ``tx_status`` cannot tell it from a hash nobody has; the
        cosmos tx query returns its ``code`` and ``raw_log``. A 404 means
        "not in this endpoint's tx index", and ends the lookup: the failover
        client moves on only for a transport failure or a throttle.
        """
        resp = self._get_with_fallback(
            f"cosmos/tx/v1beta1/txs/{normalize_txid(txid).upper()}",
            headers=self._headers,
        )
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        body = resp.json()
        result = body.get("tx_response") if isinstance(body, dict) else None
        if not isinstance(result, dict):
            raise ValueError(f"unexpected tx query answer: {body!r:.200}")
        return result

    def liquidity_provider(self, pool: str, address: str) -> LiquidityPosition | None:
        """``address``'s LP position in ``pool``, or ``None`` if it has none.

        A pool this backend doesn't run (e.g. ``TRON.TRX`` on Maya) 404s; treat
        that as "no position" rather than an error, so a single shared address
        set can be probed against every backend.
        """
        resp = self._get_with_fallback(
            f"{self.path_prefix}/pool/{pool}/liquidity_provider/{address}",
            headers=self._headers,
        )
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return parse_liquidity_provider(resp.json())

    def pool_provider(self, address: str) -> PoolProviderPosition | None:
        """``address``'s CACAO Pool / RUNEPool share, or ``None`` if none."""
        from swapsack.liquidity import PROTOCOL_POOLS

        token = PROTOCOL_POOLS[self.path_prefix].token.lower()
        resp = self._get_with_fallback(
            f"{self.path_prefix}/{token}_provider/{address}",
            headers=self._headers,
        )
        resp.raise_for_status()
        return parse_pool_provider(resp.json())

    def constants(self) -> dict[str, Any]:
        """The node's built-in defaults, which a missing mimir key falls back to."""
        resp = self._get_with_fallback(
            f"{self.path_prefix}/constants",
            headers=self._headers,
        )
        resp.raise_for_status()
        return resp.json()

    def last_height(self) -> int:
        """The protocol chain's current block height."""
        resp = self._get_with_fallback(
            f"{self.path_prefix}/lastblock",
            headers=self._headers,
        )
        resp.raise_for_status()
        return parse_last_height(resp.json())

    def pool(self, asset: str) -> PoolDepth:
        """Current depths for ``asset``'s pool (to value an LP's RUNE/CACAO side)."""
        resp = self._get_with_fallback(
            f"{self.path_prefix}/pool/{asset}",
            headers=self._headers,
        )
        resp.raise_for_status()
        return parse_pool_depth(resp.json())

    def pools(self) -> list[PoolDepth]:
        """Every pool's current depths and status, in one request."""
        resp = self._get_with_fallback(
            f"{self.path_prefix}/pools",
            headers=self._headers,
        )
        resp.raise_for_status()
        return [parse_pool_depth(entry) for entry in resp.json()]

    def mimir(self) -> dict[str, Any]:
        """Network config toggles (e.g. ``PAUSELP``); values are ints."""
        resp = self._get_with_fallback(
            f"{self.path_prefix}/mimir",
            headers=self._headers,
        )
        resp.raise_for_status()
        return resp.json()

    def quote_swap(
        self,
        from_asset: str,
        to_asset: str,
        amount: int,
        destination: str | None = None,
        *,
        streaming_interval: int | None = None,
        streaming_quantity: int | None = None,
        tolerance_bps: int | None = DEFAULT_TOLERANCE_BPS,
        liquidity_tolerance_bps: int | None = None,
    ) -> Quote:
        """Fetch a swap quote. ``amount`` is in 1e8 base units of ``from_asset``.

        Both tolerances put a price limit in the memo, and the node takes only
        one of them: ``tolerance_bps`` counts from the market price before any
        cost, ``liquidity_tolerance_bps`` from the quoted output.
        """
        # THORChain's BCH decoder (gcash/bchutil) knows 20-byte hashes only. The
        # node says so as "THORName doesn't exist", which explains nothing.
        if (
            self.path_prefix == "thorchain"
            and to_asset == "BCH.BCH"
            and destination is not None
            and is_cashaddr_beyond_hash160(destination)
        ):
            raise ThorchainError(
                f"THORChain cannot pay the BCH address {destination}: it has a "
                "32-byte hash (P2SH32), and THORChain only supports 20-byte ones "
                "— use an address of the ordinary length"
            )
        params: dict[str, Any] = {
            "from_asset": from_asset,
            "to_asset": to_asset,
            "amount": amount,
        }
        if destination is not None:
            # The memo's fields are separated by colons, so a cashaddr prefix
            # would push the address out of its own field.
            params["destination"] = strip_cashaddr_prefix(destination)
        if streaming_interval is not None:
            params["streaming_interval"] = streaming_interval
        if streaming_quantity is not None:
            params["streaming_quantity"] = streaming_quantity
        if tolerance_bps is not None:
            params["tolerance_bps"] = tolerance_bps
        if liquidity_tolerance_bps is not None:
            params["liquidity_tolerance_bps"] = liquidity_tolerance_bps
        resp = self._get_with_fallback(
            f"{self.path_prefix}/quote/swap",
            params=params,
            headers=self._headers,
        )
        if resp.status_code >= 400:
            try:
                payload = resp.json()
            except ValueError:
                resp.raise_for_status()
            else:
                # thornode's own {"error": ...}, or a grpc-gateway envelope
                # {"code": 3, "message": ...} — the sentence, not the JSON.
                message = payload.get("error") or payload.get("message")
                raise _quote_error(str(message or resp.text))
        return parse_quote(resp.json())
