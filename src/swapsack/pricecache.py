"""Past prices for the LP report: kept locally, fetched sparingly.

Two local sources come first. The saved ``balance`` sheets (``~/balance.<stamp>``
by default, the files the user already keeps, :data:`DEFAULT_SNAPSHOTS`)
each carry a € value per row, so every one of them is a price sample at the
moment it was taken; they are only read. And a store of what was fetched
before (:class:`PriceCache`, JSON lines of coin, unit, time and price, never
an amount or an address), since a sheet cannot be written into without
becoming something other than the user's own output.

Only a moment those samples cannot price is fetched, and how close a sample
must be depends on the moment's age and on how much the price moved between
the samples around it (:func:`lookup`): hourly for the last day, a stable
day within 90 days, a stable week before that. A moment that needs more is
fetched as a narrow hourly window, or, when several do, first as one span.
Both are whole UTC days: an exact time could be matched with the public
transaction it belongs to.
Every request counts against a :class:`Budget` shared by the whole report;
once it is spent, what is left goes unpriced, and says so. A refusal
(HTTP 429 or 503) ends the requests too, without waiting it out: what was
fetched before it is kept, so a later rerun asks only for the rest.
"""

from __future__ import annotations

import dataclasses
import glob
import json
import os
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from swapsack.net import HTTP_ERRORS, RateLimited
from swapsack.pricefeed import MAX_HISTORY_DAYS

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping, Sequence

Point = tuple[datetime, float]

# Where the saved `balance` sheets are looked for; config [prices] snapshots.
DEFAULT_SNAPSHOTS = "~/balance*"
# The fetched-price store; config [prices] cache.
DEFAULT_CACHE = "~/.cache/swapsack/prices.jsonl"
# Price requests one report may make, all coins together; config [prices]
# max_requests or --max-price-requests.
DEFAULT_MAX_REQUESTS = 5

# A sample this close to the moment is always good enough.
HOURLY_GAP = timedelta(minutes=90)
# Moments younger than this need such a sample.
RECENT = timedelta(days=1)
# Up to this age, two samples a day apart do, if the price was stable...
DAILY_AGE = timedelta(days=90)
DAILY_GAP = timedelta(days=1, hours=1)
# ...and beyond it, a week apart.
WEEKLY_GAP = timedelta(days=7, hours=1)
# Stable: the two samples around the moment differ by at most this.
STABLE_MOVE = 0.02
# A sheet's values are rounded to the cent: a smaller row is no price.
MIN_SNAPSHOT_VALUE = 10.0

# "LABEL  ~AMOUNT  €VALUE", the label being an asset key (``USDC-ETH``) or,
# for a liquidity row, ``+LP <network> <short pool>``.
_ROW = re.compile(
    r"^\s*(?:\+LP \w+ )?(?P<label>[A-Za-z0-9.-]+)\s+~?(?P<amount>[\d.]+)"
    r"\s+€(?P<value>[\d.]+)"
)
_STAMP = re.compile(r"\.(\d{4}-\d{2}-\d{2}T\d{4})$")


def parse_snapshot(text: str, coin_ids: Mapping[str, str]) -> dict[str, float]:
    """``{coin id: EUR price}`` from one saved ``balance`` sheet.

    ``coin_ids`` maps a row label (an asset key or a short pool name) to its
    coin. Each coin is priced from its largest row, whose rounding to the
    cent costs the least precision; rows under :data:`MIN_SNAPSHOT_VALUE`
    and rows in another unit are left out.
    """
    best: dict[str, tuple[float, float]] = {}
    for line in text.splitlines():
        match = _ROW.match(line)
        if not match:
            continue
        coin = coin_ids.get(match["label"])
        try:
            amount, value = float(match["amount"]), float(match["value"])
        except ValueError:
            continue
        if coin is None or amount <= 0 or value < MIN_SNAPSHOT_VALUE:
            continue
        if value > best.get(coin, (0.0, 0.0))[0]:
            best[coin] = (value, value / amount)
    return {coin: price for coin, (_, price) in best.items()}


def snapshot_time(path: Path) -> datetime | None:
    """When a sheet was taken: the ``.YYYY-MM-DDTHHMM`` stamp of its name, in
    local time. ``None`` without one: a file's own time may be a copy's."""
    match = _STAMP.search(path.name)
    return datetime.strptime(match[1], "%Y-%m-%dT%H%M").astimezone() if match else None


def snapshot_prices(
    pattern: str, coin_ids: Mapping[str, str]
) -> dict[str, list[Point]]:
    """Every sheet matching ``pattern`` as ``{coin id: [(when, EUR price)]}``."""
    series: dict[str, list[Point]] = {}
    for name in glob.glob(os.path.expanduser(pattern)):
        path = Path(name)
        try:
            when = snapshot_time(path)
            if when is None or not path.is_file():
                continue
            prices = parse_snapshot(path.read_text(errors="replace"), coin_ids)
        except (OSError, ValueError):
            continue
        for coin, price in prices.items():
            series.setdefault(coin, []).append((when, price))
    return {coin: sorted(points) for coin, points in series.items()}


class PriceCache:
    """Fetched prices, one JSON line each, appended and never rewritten."""

    def __init__(self, path: str | Path = DEFAULT_CACHE) -> None:
        self.path = Path(path).expanduser()

    def points(self, coin: str, vs: str) -> list[Point]:
        """``coin``'s known prices in ``vs``, oldest first."""
        found: dict[datetime, float] = {}
        try:
            lines = self.path.read_text().splitlines()
        except OSError:
            return []
        for line in lines:
            try:
                entry = json.loads(line)
                if entry["coin"] != coin or entry["vs"] != vs:
                    continue
                found[datetime.fromtimestamp(entry["t"], UTC)] = float(entry["price"])
            except (ValueError, KeyError, TypeError):
                continue
        return sorted(found.items())

    def add(self, coin: str, vs: str, points: Iterable[Point]) -> None:
        lines = [
            json.dumps({"coin": coin, "vs": vs, "t": when.timestamp(), "price": p})
            for when, p in points
        ]
        if not lines:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a") as fh:
            fh.write("\n".join(lines) + "\n")


@dataclasses.dataclass
class Budget:
    """The price requests one report may still make: none after a refusal."""

    limit: int
    used: int = 0
    refused: bool = False

    def take(self) -> bool:
        if self.refused or self.used >= self.limit:
            return False
        self.used += 1
        return True


def lookup(series: Sequence[Point], when: datetime, *, now: datetime) -> float | None:
    """``when``'s price from the samples around it, or ``None`` if they are
    too far apart for its age and the price's movement (see the module)."""
    before = after = None
    for point in series:
        if point[0] <= when:
            before = point
        else:
            after = point
            break
    if before and after and (gap := after[0] - before[0]) <= HOURLY_GAP:
        share = (when - before[0]) / gap
        return before[1] + (after[1] - before[1]) * share
    around = [p for p in (before, after) if p]
    nearest = min(around, key=lambda p: abs(p[0] - when), default=None)
    if nearest and abs(nearest[0] - when) <= HOURLY_GAP:
        return nearest[1]
    if before is None or after is None:
        return None
    share = (when - before[0]) / gap
    price = before[1] + (after[1] - before[1]) * share
    age = now - when
    if age <= RECENT or not before[1]:
        return None
    stable = abs(after[1] / before[1] - 1) <= STABLE_MOVE
    allowed = DAILY_GAP if age <= DAILY_AGE else WEEKLY_GAP
    return price if stable and gap <= allowed else None


def _day_start(when: datetime) -> datetime:
    return when.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)


def _window(first: datetime, last: datetime) -> tuple[datetime, datetime]:
    """Whole UTC days with a sample on either side of ``first`` and ``last``."""
    margin = timedelta(hours=2)
    return _day_start(first - margin), _day_start(last + margin) + timedelta(days=1)


def _sampled_daily(series: Sequence[Point], when: datetime) -> bool:
    """Whether ``series`` already has what a long span could give ``when``."""
    before = max((t for t, _ in series if t <= when), default=None)
    after = min((t for t, _ in series if t >= when), default=None)
    return before is not None and after is not None and after - before <= DAILY_GAP


def resolve(
    moments: Iterable[datetime],
    known: Sequence[Point],
    fetch: Callable[[datetime, datetime], list[Point]],
    *,
    now: datetime,
    budget: Budget,
) -> tuple[dict[datetime, float], list[Point], str | None]:
    """Price each of ``moments``: ``({moment: price}, fetched points, why
    some are unpriced or None)``.

    ``known`` is what the local sources hold; ``fetch(start, end)`` asks the
    feed for a window. Several unpriced moments first share one span (the
    feed answers hourly up to 90 days, daily beyond), unless ``known`` has
    daily samples there already; whatever that leaves gets an hourly window
    of a day or two each, while the ``budget`` lasts. The fetched points
    returned are those ``known`` did not have.
    """
    points = sorted(known)
    fetched: list[Point] = []
    reasons: list[str] = []
    earliest = now - timedelta(days=MAX_HISTORY_DAYS) + timedelta(hours=1)

    def open_moments() -> list[datetime]:
        return sorted(
            t
            for t in set(moments)
            if t >= earliest and lookup(points, t, now=now) is None
        )

    def stopped(why: str) -> None:
        when = "later rerun" if budget.refused else "rerun"
        hint = f"fetched prices are kept, so a {when} gets further"
        if not any(hint in reason for reason in reasons):
            reasons.append(f"{why}; {hint}")

    def get(start: datetime, end: datetime) -> bool:
        if not budget.take():
            stopped(
                "the price feed refused an earlier request"
                if budget.refused
                else f"price request limit ({budget.limit}) reached"
            )
            return False
        try:
            new = fetch(max(start, earliest), min(end, now))
        except RateLimited as exc:
            budget.refused = True
            stopped(f"price lookup failed ({exc})")
            return False
        except (*HTTP_ERRORS, OSError, ValueError, KeyError, TypeError) as exc:
            reasons.append(f"price lookup failed ({exc})")
            return True
        have = {t for t, _ in points}
        fresh = [p for p in new if p[0] not in have]
        fetched.extend(fresh)
        points[:] = sorted([*points, *fresh])
        return True

    todo = open_moments()
    sparse = [t for t in todo if not _sampled_daily(points, t)]
    if len(sparse) > 1:
        get(_window(sparse[0], sparse[0])[0], now)
        todo = open_moments()
    for moment in todo:
        if lookup(points, moment, now=now) is not None:
            continue
        if not get(*_window(moment, moment)):
            break
    if any(t < earliest for t in moments):
        reasons.append(f"the keyless feed reaches back {MAX_HISTORY_DAYS} days only")
    prices = {
        t: p for t in set(moments) if (p := lookup(points, t, now=now)) is not None
    }
    unpriced = len(prices) < len(set(moments))
    return prices, fetched, "; ".join(reasons) if unpriced and reasons else None
