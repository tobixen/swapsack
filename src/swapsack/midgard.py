"""Client for Midgard, THORChain's and Maya's indexer: an LP member's history.

The node API (:mod:`swapsack.thorchain`) only knows a position as it stands
now. Midgard keeps every action that made it, so it can tell a deposit or a
withdrawal from a price move or a pool-wide loss, which the redeemable figure
alone cannot; :mod:`swapsack.lpyield` does that arithmetic. This module
fetches those actions and the pool's depth history; it values no position.

THORChain savers come back too: Midgard files a savers deposit or withdraw
as an ``addLiquidity``/``withdraw`` on the synth pool (``BTC/BTC``), which
:attr:`LpAction.is_savers` tells apart.

Amounts are kept exactly as Midgard reports them, in the network's own base
units: 1e8 for every asset, except Maya's CACAO at 1e10
(:func:`swapsack.thorchain.asset_unit`).

Read-only: an address goes to Midgard as a query parameter, which is the same
disclosure the node lookups of ``balance`` already make.
"""

from __future__ import annotations

import dataclasses
import math
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal

from swapsack.net import DEFAULT_RETRIES, FailoverHttpClient, RateLimited

if TYPE_CHECKING:
    from collections.abc import Sequence

# Public Midgards, by backend name (``backends.default_backends``). Both
# answered ``/v2/actions`` on 2026-12-10; midgard.thorchain.network (Nine
# Realms) no longer resolves, like its thornode.
DEFAULT_MIDGARDS: dict[str, str] = {
    "thorchain": "https://gateway.liquify.com/chain/thorchain_midgard",
    "maya": "https://midgard.mayachain.info",
}

# Midgard's own ceiling for ``limit`` on ``/v2/actions``.
MIDGARD_PAGE_LIMIT = 50

# Most intervals ``/v2/history/depths`` answers in one go; a longer span is
# cut at this many from its start, without saying so.
MIDGARD_HISTORY_LIMIT = 400

# Midgard's action types, mapped to ours. Savers deposits and withdraws share
# these types (on a synth pool, ``BTC/BTC``), so they come back too; anything
# else (swaps, refunds, RUNEPool/CACAO Pool deposits) is skipped.
_KINDS: dict[str, Literal["add", "withdraw"]] = {
    "addLiquidity": "add",
    "withdraw": "withdraw",
}

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


@dataclasses.dataclass(frozen=True)
class Coin:
    """An amount of one asset, in the network's base units."""

    asset: str
    amount: int


@dataclasses.dataclass(frozen=True)
class LpLeg:
    """One side of an action: an address and what it sent or received.

    ``txid`` is empty for a payout on the protocol chain itself (RUNE/CACAO
    out needs no outbound tx). ``height`` is set on outbound legs only: the
    protocol height at which the payout went out, which for an asset on its
    own chain is later than the action's.
    """

    address: str
    txid: str
    coins: tuple[Coin, ...]
    height: int | None = None


@dataclasses.dataclass(frozen=True)
class LpAction:
    """One add or withdraw on an LP position, from Midgard's ``/v2/actions``.

    ``units`` is the change in pool units, signed as Midgard has it: positive
    for an add, negative for a withdraw. ``status`` is Midgard's own
    (``success``, or ``pending`` for a symmetric add still waiting for its
    other leg). The withdraw-only fields are ``None``/empty on an add.
    """

    kind: Literal["add", "withdraw"]
    status: str
    pool: str
    height: int
    date: datetime
    units: int
    memo: str
    inbound: tuple[LpLeg, ...]
    outbound: tuple[LpLeg, ...]
    basis_points: int | None = None
    impermanent_loss_protection: int = 0
    network_fees: tuple[Coin, ...] = ()

    @property
    def is_savers(self) -> bool:
        """A THORChain savers action: Midgard files it on the synth pool
        (``BTC/BTC``), not on an LP pool."""
        return "/" in self.pool

    def amount_in(self, asset: str) -> int:
        """Total of ``asset`` the member sent in this action."""
        return _total(self.inbound, asset)

    def amount_out(self, asset: str) -> int:
        """Total of ``asset`` paid out to the member by this action."""
        return _total(self.outbound, asset)


@dataclasses.dataclass(frozen=True)
class LpHistory:
    """A member address's LP actions, oldest first.

    ``truncated`` means Midgard throttled the walk before its end, so older
    actions may be missing: a report must not treat it as the whole history.
    """

    address: str
    actions: tuple[LpAction, ...]
    truncated: bool = False


@dataclasses.dataclass(frozen=True)
class DepthInterval:
    """A pool's depths at the end of one ``/v2/history/depths`` interval.

    ``protocol_depth`` is the RUNE/CACAO side, in its own base units (CACAO
    1e10). ``pool_units`` is every unit a member's share is a fraction of.
    """

    start: datetime
    end: datetime
    asset_depth: int
    protocol_depth: int
    pool_units: int

    @property
    def index(self) -> float | None:
        """The value of one pool unit, ``sqrt(asset * protocol) / units``.

        Midgard calls it luvi. A swap moves the price but keeps the product
        of the depths, and an add or withdraw moves depths and units in
        step, so only the pool's fees (or a pool-wide loss) change it.
        ``None`` for an empty pool.
        """
        if self.asset_depth <= 0 or self.protocol_depth <= 0 or self.pool_units <= 0:
            return None
        return math.sqrt(self.asset_depth * self.protocol_depth) / self.pool_units

    @property
    def asset_per_protocol(self) -> float:
        """Asset base units per RUNE/CACAO base unit (0 for an empty pool)."""
        if self.protocol_depth <= 0:
            return 0.0
        return self.asset_depth / self.protocol_depth


def _from_epoch(seconds: str | int) -> datetime:
    return _EPOCH + timedelta(seconds=int(seconds))


def parse_depth_history(payload: dict[str, Any]) -> list[DepthInterval]:
    """A ``/v2/history/depths`` answer's intervals, in Midgard's (oldest
    first) order.

    The pool's units are Midgard's ``units`` (LP plus synth units), the total
    a member's share is taken of; THORChain's Midgard has answered negative
    synth units, hence a negative total, and then the LP units stand in.
    """
    intervals = []
    for entry in payload.get("intervals") or ():
        units = int(entry.get("units", 0))
        if units <= 0:
            units = int(entry.get("liquidityUnits", 0))
        intervals.append(
            DepthInterval(
                start=_from_epoch(entry.get("startTime", 0)),
                end=_from_epoch(entry.get("endTime", 0)),
                asset_depth=int(entry.get("assetDepth", 0)),
                protocol_depth=int(entry.get("runeDepth", 0)),
                pool_units=units,
            )
        )
    return intervals


def _total(legs: tuple[LpLeg, ...], asset: str) -> int:
    return sum(c.amount for leg in legs for c in leg.coins if c.asset == asset)


def _coins(entries: list[dict[str, Any]] | None) -> tuple[Coin, ...]:
    return tuple(
        Coin(asset=c.get("asset", ""), amount=int(c.get("amount", 0)))
        for c in entries or ()
    )


def _legs(entries: list[dict[str, Any]] | None) -> tuple[LpLeg, ...]:
    return tuple(
        LpLeg(
            address=e.get("address", ""),
            txid=e.get("txID", ""),
            coins=_coins(e.get("coins")),
            height=int(e["height"]) if e.get("height") else None,
        )
        for e in entries or ()
    )


def _date(nanoseconds: str | int) -> datetime:
    """Midgard's nanosecond timestamp as an aware UTC datetime (to the µs)."""
    return _EPOCH + timedelta(microseconds=int(nanoseconds) // 1000)


def parse_lp_action(entry: dict[str, Any]) -> LpAction | None:
    """One ``/v2/actions`` entry as an :class:`LpAction`; ``None`` if it is
    not an add or a withdraw."""
    raw_type = entry.get("type", "")
    kind = _KINDS.get(raw_type)
    if kind is None:
        return None
    meta = (entry.get("metadata") or {}).get(raw_type) or {}
    pools = entry.get("pools") or [""]
    withdraw = kind == "withdraw"
    return LpAction(
        kind=kind,
        status=entry.get("status", ""),
        pool=pools[0],
        height=int(entry.get("height", 0)),
        date=_date(entry.get("date", 0)),
        units=int(meta.get("liquidityUnits", 0)),
        memo=meta.get("memo", ""),
        inbound=_legs(entry.get("in")),
        outbound=_legs(entry.get("out")),
        basis_points=int(meta.get("basisPoints", 0)) if withdraw else None,
        impermanent_loss_protection=int(meta.get("impermanentLossProtection", 0)),
        network_fees=_coins(meta.get("networkFees")),
    )


def parse_lp_actions(payload: dict[str, Any]) -> tuple[list[LpAction], str | None]:
    """A ``/v2/actions`` page: its LP actions (in Midgard's newest-first order)
    and the token for the next page, ``None`` on the last one."""
    actions = [
        action
        for entry in payload.get("actions") or ()
        if (action := parse_lp_action(entry)) is not None
    ]
    token = (payload.get("meta") or {}).get("nextPageToken") or None
    return actions, token


def _key(action: LpAction) -> tuple[object, ...]:
    """What tells two actions apart across pages (Midgard has no action id)."""
    return (
        action.kind,
        action.height,
        action.date,
        action.pool,
        tuple(leg.txid for leg in action.inbound),
    )


class MidgardClient(FailoverHttpClient):
    """Read-only Midgard ``/v2`` client; THORChain's and Maya's share the API."""

    def __init__(
        self,
        base_url: str | Sequence[str],
        timeout: float = 20.0,
        retries: int = DEFAULT_RETRIES,
    ) -> None:
        super().__init__(base_url, timeout=timeout, retries=retries)

    def lp_actions(self, address: str, pool: str | None = None) -> LpHistory:
        """Every add and withdraw ``address`` took part in, oldest first.

        ``address`` is a member address on either side: the asset address or
        the RUNE/CACAO one. ``pool`` narrows the walk to one pool.

        Pages are followed until Midgard hands out no next token, which is
        the complete history. A page with nothing new while a token is still
        offered (a token it does not honour must not page forever), or a
        throttle that outlasts the retries, ends the walk with what was
        fetched, marked ``truncated``; any other failure raises.
        """
        params: dict[str, Any] = {
            "address": address,
            "type": ",".join(_KINDS),
            "limit": MIDGARD_PAGE_LIMIT,
        }
        if pool:
            params["asset"] = pool
        seen: set[tuple[object, ...]] = set()
        newest_first: list[LpAction] = []
        truncated = False
        token: str | None = None
        while True:
            page_params = dict(params)
            if token:
                page_params["nextPageToken"] = token
            try:
                resp = self._get_with_fallback("v2/actions", params=page_params)
            except RateLimited:
                truncated = True
                break
            resp.raise_for_status()
            page, token = parse_lp_actions(resp.json())
            new = [a for a in page if _key(a) not in seen]
            seen.update(_key(a) for a in new)
            newest_first.extend(new)
            if token is None:
                break
            if not new:
                # Midgard offers another page but this one repeated what we
                # had: a token it does not honour. Stop, but do not call that
                # the whole history.
                truncated = True
                break
        return LpHistory(
            address=address,
            actions=tuple(reversed(newest_first)),
            truncated=truncated,
        )

    def depth_history(
        self, pool: str, since: datetime, until: datetime | None = None
    ) -> list[DepthInterval]:
        """``pool``'s daily depths from ``since`` to ``until`` (default: now).

        Midgard answers at most :data:`MIDGARD_HISTORY_LIMIT` intervals per
        request, cut from the start of the span, so a longer span is asked for
        in pieces, each starting where the last one ended.
        """
        end = int((until or datetime.now(UTC)).timestamp())
        start = int(since.timestamp())
        intervals: list[DepthInterval] = []
        while start < end:
            resp = self._get_with_fallback(
                f"v2/history/depths/{pool}",
                params={"interval": "day", "from": start, "to": end},
            )
            resp.raise_for_status()
            page = parse_depth_history(resp.json())
            intervals.extend(page)
            if len(page) < MIDGARD_HISTORY_LIMIT:
                break
            next_start = int(page[-1].end.timestamp())
            if next_start <= start:
                break
            start = next_start
        return intervals


def midgard_client(
    network: str, timeout: float = 20.0, retries: int = DEFAULT_RETRIES
) -> MidgardClient:
    """A client for ``network``'s public Midgard (a backend name: ``thorchain``
    or ``maya``)."""
    try:
        url = DEFAULT_MIDGARDS[network]
    except KeyError:
        raise ValueError(f"no Midgard known for {network!r}") from None
    return MidgardClient(url, timeout=timeout, retries=retries)
