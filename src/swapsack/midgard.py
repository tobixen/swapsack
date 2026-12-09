"""Client for Midgard, THORChain's and Maya's indexer: an LP member's history.

The node API (:mod:`swapsack.thorchain`) only knows a position as it stands
now. Midgard keeps every action that made it, so it can tell a deposit or a
withdrawal from a price move or a pool-wide loss, which the redeemable figure
alone cannot (see "LP yield and EUR P/L for liquidity positions" in
``docs/TODO.md``). This module fetches those actions; it does no maths.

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
