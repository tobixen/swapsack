"""What an LP position earned: fee yield, P/L since the deposit, pool events.

Pure: Midgard's actions and depth history (:mod:`swapsack.midgard`), the
position as the node reports it now, and a price series go in; figures come
out. No network, so the arithmetic is tested offline.

**Fee yield** is measured with the pool's value index, ``sqrt(asset *
protocol) / units`` (:attr:`~swapsack.midgard.DepthInterval.index`): a swap
moves the price but keeps the product of the depths, and an add or withdraw
moves depths and units in step, so the index only moves with fees, or with a
pool-wide loss. For each day the member held units, their growth in the index
is valued in the pool's asset at that day's depths: "fee yield in asset units,
net of price". A daily step that is not plausibly fees is kept out of it and
**flagged** instead (:data:`LOSS_THRESHOLD`, :data:`JUMP_THRESHOLD`), and so
is a price move large enough to matter (:data:`REPRICE_THRESHOLD`), which
costs no yield but shows up in the P/L.

Daily granularity: units count from the first day that starts after the add,
and a withdraw's units count for the whole day it happens in.

**P/L** is the position now, plus what was withdrawn, minus what was
deposited, each flow valued in the asset at its own day's pool rate and, given
a price series, in the user's unit at that day's price. A flow with no price
leaves the P/L unstated rather than guessed, and so does a history that does
not add up to the position's units.

A **fully withdrawn** position (:func:`closed_positions`) gets the same
report with nothing left now: its P/L is realised, what came out against what
went in, and its fee yield covers the days it held units.
"""

from __future__ import annotations

import dataclasses
import math
from typing import TYPE_CHECKING, Literal

from swapsack.thorchain import THORCHAIN_UNIT, asset_unit

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence
    from datetime import datetime

    from swapsack.midgard import DepthInterval, LpAction
    from swapsack.thorchain import LiquidityPosition

# A day on which the value index fell by more than this is a pool-wide loss
# (the 2026-08-18 Maya exploit), not a quiet day: fees never shrink it. Real
# pools dip by 0.1-0.5 % now and then (synth mints dilute the units), which
# would bury the days that matter, so smaller dips stay in the fee yield.
LOSS_THRESHOLD = 0.005
# A day on which it rose by more than this is not fees either (1 % a day is
# several thousand percent a year): a donation, a refund, a data glitch.
JUMP_THRESHOLD = 0.01
# A day on which the pool's price moved by more than this is a repricing:
# no yield lost, but the P/L moves with it (impermanent loss).
REPRICE_THRESHOLD = 0.2

PROTOCOL_ASSETS: dict[str, str] = {"maya": "MAYA.CACAO", "thorchain": "THOR.RUNE"}


@dataclasses.dataclass(frozen=True)
class LpFlow:
    """One add or withdraw, in whole coins.

    ``value`` is the asset-equivalent at that day's pool rate (``None`` when
    the pool's depth that day is unknown and both sides moved); ``fiat`` is
    that times the day's price. ``pending`` is an add still waiting for its
    other leg: the coins are in, the units are not yet.
    """

    date: datetime
    kind: Literal["add", "withdraw"]
    asset: float
    protocol: float
    value: float | None
    fiat: float | None = None
    pending: bool = False


@dataclasses.dataclass(frozen=True)
class PoolEvent:
    """A pool-wide day worth a separate line.

    ``kind`` is ``loss`` or ``jump`` (the value index moved by ``change``,
    worth ``amount`` of the asset to this position, kept out of the fee
    yield) or ``repricing`` (asset per RUNE/CACAO moved by ``change``;
    ``amount`` is ``None``).
    """

    date: datetime
    kind: Literal["loss", "jump", "repricing"]
    change: float
    amount: float | None


@dataclasses.dataclass(frozen=True)
class LpReport:
    """One position's history and what it came to. Asset figures are whole
    coins of the pool's asset; ``fiat_*`` and ``pnl`` are in the price
    series' unit, ``None`` when unpriced. ``problems`` says why a figure
    that should be there is not."""

    network: str
    pool: str
    member: str
    protocol: str
    flows: tuple[LpFlow, ...]
    events: tuple[PoolEvent, ...]
    fee_yield: float | None
    value_now: float | None
    deposited: float | None
    withdrawn: float | None
    fiat_deposited: float | None = None
    fiat_withdrawn: float | None = None
    fiat_now: float | None = None
    problems: tuple[str, ...] = ()
    complete: bool = True
    closed: bool = False

    @property
    def since(self) -> datetime | None:
        return self.flows[0].date if self.flows else None

    @property
    def until(self) -> datetime | None:
        """The last settled flow's date for a closed position, else ``None``."""
        if not self.closed:
            return None
        settled = [f for f in self.flows if not f.pending]
        return settled[-1].date if settled else None

    @property
    def asset_pnl(self) -> float | None:
        """Now plus withdrawn minus deposited, in the asset."""
        if not self.complete or None in (
            self.value_now,
            self.deposited,
            self.withdrawn,
        ):
            return None
        return self.value_now + self.withdrawn - self.deposited  # type: ignore[operator]

    @property
    def pnl(self) -> float | None:
        """The same in the price unit, each flow at its own day's price."""
        figures = (self.fiat_now, self.fiat_deposited, self.fiat_withdrawn)
        if not self.complete or None in figures:
            return None
        return self.fiat_now + self.fiat_withdrawn - self.fiat_deposited  # type: ignore[operator]


def _norm(address: str) -> str:
    """EVM addresses are case-insensitive; everything else is compared as is."""
    return address.lower() if address[:2].lower() == "0x" else address


# Per kind: the memo's verbs, and which field after the verb is the pair address.
_LP_MEMOS: dict[str, tuple[tuple[str, ...], int]] = {
    "add": (("+", "add"), 1),
    "withdraw": (("-", "wd", "withdraw"), 3),
}


# A THORName/MAYAName is at most this long; a RUNE/CACAO address is longer.
_MAX_NAME = 30


def _built_from_asset_side(action: LpAction, position: LiquidityPosition) -> bool:
    """Whether ``action``, in which ``position``'s asset address alone takes
    part, is on ``position``'s record.

    One asset address can have a record of its own and be half of several
    symmetric ones, each filed under its RUNE/CACAO address. The memo tells
    which, by naming that address: ``+:POOL:PAIR`` on an add,
    ``-:POOL:BPS:ASSET:PAIR`` on a withdraw. No pair is the asset address's own
    record, except on a pending add, which is always half of a symmetric one.

    Three cases the data cannot settle: a pair given as a THORName/MAYAName,
    and a pending add that names none, count as this symmetric position's. An
    add with no memo, or another kind's (a swap's), counts as the asset
    address's own. Should one be wrong, the units do not add up: an open
    position's report says so and withholds its figures, and a withdrawn one
    is not reported. A pending add has no units, so nothing would show there.
    """
    verb, *fields = action.memo.split(":")
    verbs, index = _LP_MEMOS[action.kind]
    named = verb.lower() in verbs and len(fields) > index
    pair = fields[index].lower() if named else ""
    half = action.kind == "add" and action.status == "pending"
    if not position.protocol_address:
        return not pair and not half
    if pair.startswith(("thor1", "maya1")) and len(pair) > _MAX_NAME:
        return pair == position.protocol_address.lower()
    return bool(pair) or half


def member_actions(
    actions: Iterable[LpAction], position: LiquidityPosition
) -> list[LpAction]:
    """The actions that built ``position``: same pool, every address taking
    part is one of the position's own, and the same key.

    Midgard lists an action under every address in it, so the asset address
    of an asset-only position also brings up the symmetric adds it paired
    into a CACAO-keyed position; their CACAO address is not this position's.
    The other way round, an asset address that is half of a symmetric position
    may key an asset-only one in the same pool too, or be half of another
    (:func:`_built_from_asset_side` tells their actions apart).
    """
    own = {_norm(a) for a in (position.asset_address, position.protocol_address) if a}
    kept = []
    for action in actions:
        if action.pool != position.pool or action.is_savers:
            continue
        addresses = {
            _norm(leg.address)
            for leg in (*action.inbound, *action.outbound)
            if leg.address
        }
        if not addresses or not addresses <= own:
            continue
        # An action the position's RUNE/CACAO address takes part in is on its
        # record; one of the asset address alone may be on another.
        if addresses == {_norm(position.asset_address)} and not _built_from_asset_side(
            action, position
        ):
            continue
        kept.append(action)
    return kept


def closed_positions(actions: Iterable[LpAction]) -> dict[str, list[LpAction]]:
    """The pools in which ``actions`` built a position and withdrew all of it:
    ``{pool: its actions, oldest first}``.

    ``actions`` may come from several walks (one per member address), so an
    action listed under both of its addresses is counted once. A pool counts
    as closed when its successful actions' units net to zero and one of them
    is a withdraw; savers actions are not LP positions.
    """
    pools: dict[str, list[LpAction]] = {}
    for action in dict.fromkeys(actions):
        if not action.is_savers:
            pools.setdefault(action.pool, []).append(action)
    closed = {}
    for pool, kept in pools.items():
        done = [a for a in kept if a.status == "success"]
        if sum(a.units for a in done) == 0 and any(a.kind == "withdraw" for a in done):
            closed[pool] = sorted(kept, key=lambda a: (a.date, a.height))
    return closed


def _depth_on(depths: Sequence[DepthInterval], when: datetime) -> DepthInterval | None:
    for depth in depths:
        if depth.start <= when < depth.end:
            return depth
    return None


def _flow(
    action: LpAction,
    depths: Sequence[DepthInterval],
    protocol_asset: str,
    prices: Mapping[datetime, float] | None,
) -> LpFlow:
    pool = action.pool
    if action.kind == "add":
        asset_base, protocol_base = (
            action.amount_in(pool),
            action.amount_in(protocol_asset),
        )
    else:
        asset_base, protocol_base = (
            action.amount_out(pool),
            action.amount_out(protocol_asset),
        )
    value: float | None = asset_base / THORCHAIN_UNIT
    if protocol_base:
        depth = _depth_on(depths, action.date)
        if depth is None or not depth.asset_per_protocol:
            value = None
        else:
            value = (
                asset_base + protocol_base * depth.asset_per_protocol
            ) / THORCHAIN_UNIT
    fiat = None
    if prices is not None and value is not None:
        price = prices.get(action.date)
        fiat = None if price is None else value * price
    return LpFlow(
        date=action.date,
        kind=action.kind,
        asset=asset_base / THORCHAIN_UNIT,
        protocol=protocol_base / asset_unit(protocol_asset),
        value=value,
        fiat=fiat,
        pending=action.status == "pending",
    )


def _yield_and_events(
    actions: Sequence[LpAction], depths: Sequence[DepthInterval]
) -> tuple[float, list[PoolEvent]]:
    """Fee yield (asset coins) over the days units were held, and the days
    flagged instead of counted."""
    total = 0.0
    events: list[PoolEvent] = []
    ordered = sorted(depths, key=lambda d: d.end)
    for before, after in zip(ordered, ordered[1:], strict=False):
        held = sum(a.units for a in actions if a.date < before.end)
        old, new = before.index, after.index
        if held <= 0 or old is None or new is None:
            continue
        # u units are worth 2 * u * index * sqrt(asset/protocol) of the asset.
        earned = (
            held
            * (new - old)
            * 2
            * math.sqrt(after.asset_per_protocol)
            / THORCHAIN_UNIT
        )
        change = new / old - 1
        if change < -LOSS_THRESHOLD:
            events.append(PoolEvent(after.start, "loss", change, earned))
        elif change > JUMP_THRESHOLD:
            events.append(PoolEvent(after.start, "jump", change, earned))
        else:
            total += earned
        if before.asset_per_protocol:
            move = after.asset_per_protocol / before.asset_per_protocol - 1
            if abs(move) > REPRICE_THRESHOLD:
                events.append(PoolEvent(after.start, "repricing", move, None))
    return total, events


def _sum(values: Iterable[float | None]) -> float | None:
    values = list(values)
    if None in values:
        return None
    return sum(values)  # type: ignore[arg-type]


def lp_report(
    position: LiquidityPosition | None,
    actions: Sequence[LpAction],
    depths: Sequence[DepthInterval],
    *,
    network: str,
    member: str,
    protocol_ratio_now: float | None,
    prices: Mapping[datetime, float] | None = None,
    price_now: float | None = None,
    truncated: bool = False,
    unpriced_reason: str | None = None,
) -> LpReport:
    """``position``'s report from its own ``actions`` (see
    :func:`member_actions`, oldest first) and the pool's daily ``depths``.

    ``protocol_ratio_now`` is the pool's asset per RUNE/CACAO now, in base
    units (:attr:`~swapsack.thorchain.PoolDepth.asset_per_protocol`).
    ``prices`` is the asset's price in the report's unit at each action's
    date (:func:`swapsack.pricecache.resolve`), a date missing from it being
    unpriced for ``unpriced_reason``; ``price_now`` is its current price.
    ``None`` for both means no price was asked for (``--no-price-check``),
    which is not a problem to report. ``truncated`` is the Midgard walk's
    own flag.

    ``position`` ``None`` is a fully withdrawn one (:func:`closed_positions`):
    nothing is left of it, so it is worth zero now and needs no price now,
    and its P/L is the realised one.
    """
    closed = position is None
    pool = actions[0].pool if position is None else position.pool
    units = 0 if position is None else position.units
    protocol_asset = PROTOCOL_ASSETS[network]
    protocol = protocol_asset.split(".", 1)[1]
    problems: list[str] = []
    flows = tuple(_flow(a, depths, protocol_asset, prices) for a in actions)

    held = sum(a.units for a in actions if a.status == "success")
    complete = True
    if not actions:
        complete = False
        problems.append("no add or withdraw found for this position at Midgard")
    elif truncated:
        complete = False
        problems.append("history incomplete: Midgard stopped before its end")
    elif held != units:
        complete = False
        problems.append(
            f"history incomplete: its units add up to {held}, "
            f"the position holds {units}"
        )
    elif closed and (unsettled := [a for a in actions if a.status != "success"]):
        # An open position counts a pending add in its value now; a closed one
        # has no value now to offset it, so the add would read as a deposit
        # lost. It is not settled either way: say so rather than guess.
        complete = False
        day = unsettled[0].date.strftime("%Y-%m-%d")
        problems.append(
            f"a {unsettled[0].status} {unsettled[0].kind} on {day}: "
            "not settled, so no realised P/L"
        )

    fee_yield: float | None = None
    events: list[PoolEvent] = []
    if complete:
        fee_yield, events = _yield_and_events(actions, depths)

    value_now: float | None = None
    if position is None:
        value_now = 0.0
    elif protocol_ratio_now is not None:
        value_now = (
            position.asset_redeem_value
            + position.pending_asset
            + (position.protocol_redeem_value + position.pending_protocol)
            * protocol_ratio_now
        ) / THORCHAIN_UNIT
    elif not (position.protocol_redeem_value or position.pending_protocol):
        value_now = (
            position.asset_redeem_value + position.pending_asset
        ) / THORCHAIN_UNIT

    adds = [f for f in flows if f.kind == "add"]
    withdraws = [f for f in flows if f.kind == "withdraw"]
    deposited = _sum(f.value for f in adds)
    withdrawn = _sum(f.value for f in withdraws)
    if flows and (deposited is None or withdrawn is None):
        problems.append("no pool depth for the day of a two-sided add or withdraw")
    if value_now is None:
        problems.append("no pool rate now to value the position with")

    fiat_deposited = fiat_withdrawn = fiat_now = None
    if prices is not None or price_now is not None:
        fiat_deposited = _sum(f.fiat for f in adds)
        fiat_withdrawn = _sum(f.fiat for f in withdraws)
        unpriced = [f for f in flows if f.value is not None and f.fiat is None]
        if unpriced:
            day = unpriced[0].date.strftime("%Y-%m-%d")
            why = unpriced_reason or "the price feed had none"
            problems.append(f"no price for {day}: {why}")
        if closed:
            fiat_now = 0.0
        elif price_now is not None and value_now is not None:
            fiat_now = value_now * price_now
        else:
            problems.append("no price now")

    return LpReport(
        network=network,
        pool=pool,
        member=member,
        protocol=protocol,
        flows=flows,
        events=tuple(events),
        fee_yield=fee_yield,
        value_now=value_now,
        deposited=deposited,
        withdrawn=withdrawn,
        fiat_deposited=fiat_deposited,
        fiat_withdrawn=fiat_withdrawn,
        fiat_now=fiat_now,
        problems=tuple(problems),
        complete=complete,
        closed=closed,
    )
