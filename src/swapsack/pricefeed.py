"""Best-effort external spot-price lookup, to compare a swap quote against a
public market mid.

This is **advisory**: it is used to print a "vs market" line so the user
can see the *total* realised cost of a swap (protocol fees + slip + the
pool-vs-market spread that arbitrageurs capture), which the quote's own fee
fields do not include. Those callers treat a failure here as "just skip the
line".

The one exception is an amount the user gives in a currency (``send --amount
100EUR``, ``create-request``). There a price does decide what gets signed or
asked for. For that, two independent sources (CoinGecko and Coinbase) must
agree before the conversion is used (``payreq.combine_prices``), and the rate
is shown before the confirmation.

Keyless (CoinGecko ``simple/price``). The pure helpers are kept free of I/O so
they can be unit-tested against a recorded response.

A price CoinGecko has stopped updating is treated as no price at all
(:data:`MAX_PRICE_AGE`): it kept serving CACAO at its July 2026 value for
months after the coin went inactive. An asset with no live public price
(:data:`POOL_PRICED`) is instead valued from its own protocol's deepest pool
whose other side does have one (:func:`pool_price_ref`).
"""

from __future__ import annotations

import dataclasses
import time
from collections.abc import Collection, Iterable, Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation

from swapsack.net import HttpClient
from swapsack.thorchain import THORCHAIN_UNIT, PoolDepth

DEFAULT_COINGECKO = "https://api.coingecko.com/api/v3"
# Human-readable name of the price source, shown in the swap/quote output header.
SOURCE = "CoinGecko"

# Wallet ASSET key (the --from / --to values) -> CoinGecko coin id. Tokens map
# to the underlying asset regardless of chain (USDT on ETH or TRON is "tether").
# Assets absent here (and from POOL_PRICED) simply get no market line (synths).
COINGECKO_IDS: dict[str, str] = {
    "BTC": "bitcoin",
    "ETH": "ethereum",
    "TRX": "tron",
    "LTC": "litecoin",
    "DOGE": "dogecoin",
    "BCH": "bitcoin-cash",
    "DASH": "dash",
    "ZEC": "zcash",
    "RUNE": "thorchain",
    "BNB": "binancecoin",
    "ATOM": "cosmos",
    "XRP": "ripple",
    "ADA": "cardano",
    # Native ETH on Arbitrum is ETH — same asset, same price, different chain.
    "ETH-ARB": "ethereum",
    # "avalanche-2", not "avalanche" (a different, long-defunct coin). A wrong
    # id silently drops the market line rather than erroring.
    "AVAX": "avalanche-2",
    "USDT-ETH": "tether",
    "USDT-TRON": "tether",
    "USDC-ETH": "usd-coin",
    # The same dollar on a cheaper chain: one price per token regardless of
    # which chain carries it, so a stablecoin row is never left unpriceable.
    "USDC-AVAX": "usd-coin",
    "USDT-AVAX": "tether",
    "USDC-ARB": "usd-coin",
    "USDT-BSC": "tether",
    "USDC-BSC": "usd-coin",
}

# How old a public price may be before it counts as none. CoinGecko updates a
# traded coin every few minutes; a day of silence means nobody is trading it.
MAX_PRICE_AGE = 24 * 3600

# Assets with no live public price, valued from their own protocol's pools:
# wallet key -> (thornode-style path prefix, native decimals). CACAO is
# inactive at CoinGecko and CoinPaprika alike, so Maya's pools are the market.
POOL_PRICED: dict[str, tuple[str, int]] = {"CACAO": ("mayachain", 10)}


@dataclasses.dataclass(frozen=True)
class PriceRef:
    """Where an asset's price comes from: ``factor`` × the spot of ``coin_id``.

    A direct public price has factor 1; a pool-derived one reads the factor
    off the pool named in ``via`` (whole yardstick coins per whole asset).
    """

    coin_id: str
    factor: float = 1.0
    via: str = ""
    # Next-best references, tried in order when this one's spot price is
    # missing (the feed drops stale prices): a pool-derived price has more
    # than one usable yardstick.
    fallbacks: tuple[PriceRef, ...] = ()

    @property
    def coin_ids(self) -> tuple[str, ...]:
        """Every id the spot request must ask for, this one's first."""
        return (self.coin_id, *(f.coin_id for f in self.fallbacks))

    def resolve(self, spot: Mapping[str, Mapping[str, float]], vs: str) -> PriceRef:
        """The first reference whose price ``spot`` has; KeyError if none."""
        for ref in (self, *self.fallbacks):
            if vs in spot.get(ref.coin_id, {}):
                return ref
        raise KeyError(self.coin_id)

    def price(self, spot: Mapping[str, Mapping[str, float]], vs: str) -> float:
        """The price in ``vs``; raises KeyError when the spot lacks it."""
        ref = self.resolve(spot, vs)
        return ref.factor * spot[ref.coin_id][vs]


def pool_price_ref(
    pools: Iterable[PoolDepth],
    ids_by_pool: Mapping[str, str],
    *,
    protocol_decimals: int,
    exclude: Collection[str] = (),
) -> PriceRef | None:
    """Value the protocol asset (CACAO) from its deepest usable pool.

    Usable: Available, non-empty, with a public price for its other side, and
    not in ``exclude``. Callers exclude the pools a swap itself trades in:
    valuing CACAO through the very pool a CACAO->BTC swap uses would only
    measure that pool against itself, and hide any gap to the wider market.
    Depth is what makes a pool a good yardstick, so the deepest one wins (on
    Maya that is ZEC or BTC, ten times the stablecoin pools).
    """
    usable = [
        p
        for p in pools
        if p.status == "Available"
        and p.asset in ids_by_pool
        and p.asset not in exclude
        and p.balance_asset > 0
        and p.balance_protocol > 0
    ]
    if not usable:
        return None
    ranked = sorted(usable, key=lambda p: p.balance_protocol, reverse=True)
    refs = [
        PriceRef(
            ids_by_pool[p.asset],
            (p.balance_asset / THORCHAIN_UNIT)
            / (p.balance_protocol / 10**protocol_decimals),
            via=p.asset,
        )
        for p in ranked
    ]
    return dataclasses.replace(refs[0], fallbacks=tuple(refs[1:]))


@dataclasses.dataclass(frozen=True)
class Unit:
    """A unit the `balance` sheet can be denominated in.

    ``vs`` is CoinGecko's ``vs_currencies`` name, which is *not* always the name
    the user types: it has no ``usdt``/``usdc``, so the dollar stablecoins have
    to mean ``usd`` — near enough for a display total, and far better than a
    flag that silently prices nothing.
    """

    name: str
    vs: str
    prefix: str = ""
    suffix: str = ""
    decimals: int = 2

    def format(self, value: float) -> str:
        return f"{self.prefix}{value:,.{self.decimals}f}{self.suffix}".replace(",", "")


UNITS: dict[str, Unit] = {
    "EUR": Unit("EUR", "eur", prefix="€"),
    "USD": Unit("USD", "usd", prefix="$"),
    "USDT": Unit("USDT", "usd", prefix="$"),
    "USDC": Unit("USDC", "usd", prefix="$"),
    "BTC": Unit("BTC", "btc", prefix="₿", decimals=8),
    "ETH": Unit("ETH", "eth", prefix="Ξ", decimals=6),
    "SATS": Unit("SATS", "sats", suffix=" sats", decimals=0),
}


def unit_for(name: str) -> Unit:
    """Look up a ``--unit`` value, case-insensitively."""
    try:
        return UNITS[name.upper()]
    except KeyError:
        raise ValueError(
            f"unknown unit {name!r}; choose from {', '.join(UNITS)}"
        ) from None


def parse_prices(
    payload: dict, *, now: float | None = None, max_age: float = MAX_PRICE_AGE
) -> dict[str, dict[str, float]]:
    """Extract ``{coin_id: {currency: price}}`` from a ``simple/price`` body
    (e.g. USD *and* EUR in one call). Malformed entries are skipped, and so
    is a coin whose ``last_updated_at`` is more than ``max_age`` before
    ``now`` (default: the current time)."""
    if now is None:
        now = time.time()
    prices: dict[str, dict[str, float]] = {}
    for coin, v in payload.items():
        if not isinstance(v, dict):
            continue
        updated = v.get("last_updated_at")
        if updated is not None and now - float(updated) > max_age:
            continue
        prices[coin] = {
            cur: float(price) for cur, price in v.items() if cur != "last_updated_at"
        }
    return prices


# How far back the keyless ``market_chart/range`` reaches; it refuses a span
# that starts earlier outright (error 10012), rather than shortening it.
MAX_HISTORY_DAYS = 365


def parse_price_history(payload: dict) -> list[tuple[datetime, float]]:
    """``[(when, price)]`` from a ``market_chart/range`` body, oldest first.
    Malformed points are skipped."""
    series = []
    for point in payload.get("prices") or ():
        try:
            ms, price = point
            when = datetime.fromtimestamp(float(ms) / 1000, UTC)
            series.append((when, float(price)))
        except (TypeError, ValueError):
            continue
    return sorted(series)


def market_out(amount_in: float, price_in: float, price_out: float) -> float:
    """Destination units a perfect (fee-less, slip-less) mid-price swap would yield.

    ``amount_in`` is in whole source units; prices are USD per whole unit.
    """
    if price_out <= 0:
        raise ValueError("non-positive destination price")
    return amount_in * price_in / price_out


def loss_vs_market_bps(quoted_out: float, market: float) -> float:
    """How far the quoted output falls below the market mid, in basis points.

    Positive = you receive less than market (the normal case: fees + slip +
    spread). Negative would mean the pool priced in your favour.
    """
    if market <= 0:
        return 0.0
    return (market - quoted_out) / market * 10_000


def loss_amount(quoted_out: float, market: float) -> float:
    """Destination units lost vs the market mid (negative = pool favoured you)."""
    return market - quoted_out


class PriceFeed(HttpClient):
    """Thin keyless client for CoinGecko spot prices."""

    source = SOURCE

    def __init__(
        self, base_url: str = DEFAULT_COINGECKO, timeout: float = 10.0
    ) -> None:
        # No retries, deliberately. Every caller here already treats a failure
        # as "skip the line", and CoinGecko's keyless endpoint answers a busy
        # client with 429 + Retry-After — which the shared client honours up to
        # MAX_RETRY_AFTER. Inheriting DEFAULT_RETRIES would therefore let a
        # throttled *advisory* lookup sleep 2x30s in front of a swap
        # confirmation, after the passphrase prompt, which is exactly what the
        # 5s timeout at that call site exists to prevent. A cap chosen for a
        # deep explorer walk must not become the price feed's floor.
        super().__init__(timeout, retries=0)
        self.base_url = base_url.rstrip("/")

    def spot(
        self, coin_ids: list[str], *, vs: tuple[str, ...] = ("usd",)
    ) -> dict[str, dict[str, float]]:
        """``{coin_id: {currency: price}}`` for ``coin_ids`` in each ``vs`` currency."""
        resp = self._get(
            f"{self.base_url}/simple/price",
            params={
                "ids": ",".join(sorted(set(coin_ids))),
                "vs_currencies": ",".join(vs),
                "include_last_updated_at": "true",
            },
        )
        resp.raise_for_status()
        return parse_prices(resp.json())

    def history(
        self,
        coin_id: str,
        vs: str,
        since: datetime,
        *,
        until: datetime | None = None,
        now: datetime | None = None,
    ) -> list[tuple[datetime, float]]:
        """``coin_id``'s price in ``vs`` from ``since`` to ``until`` (default:
        now), oldest first.

        One request, however long the span: 5-minute points for a span of up
        to a day, hourly up to 90 days, daily beyond (at any age). A start
        further back than :data:`MAX_HISTORY_DAYS` is moved up to it, so the
        older days go unpriced rather than the whole span being refused.
        """
        now = now or datetime.now(UTC)
        earliest = now - timedelta(days=MAX_HISTORY_DAYS) + timedelta(hours=1)
        start = max(since, earliest)
        end = min(until or now, now)
        if start >= end:
            return []
        resp = self._get(
            f"{self.base_url}/coins/{coin_id}/market_chart/range",
            params={
                "vs_currency": vs,
                "from": int(start.timestamp()),
                "to": int(end.timestamp()),
            },
        )
        resp.raise_for_status()
        return parse_price_history(resp.json())


# A second, independent keyless source, used only where a price decides an
# amount (a fiat --amount): two sources that agree are much harder to get
# wrong than one. Rates come as decimal strings, in every fiat currency.
DEFAULT_COINBASE = "https://api.coinbase.com/v2"
COINBASE = "Coinbase"


def parse_coinbase_rates(payload: dict, base: str) -> dict[str, Decimal]:
    """``{currency: price of one base}`` from an ``exchange-rates`` body.

    An answer for another base than ``base`` (or an error body) yields ``{}``,
    and so does a rate that is not a positive finite number.
    """
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict) or str(data.get("currency", "")).upper() != base:
        return {}
    rates: dict[str, Decimal] = {}
    for currency, value in (data.get("rates") or {}).items():
        try:
            rate = Decimal(str(value)) if value is not None else None
        except InvalidOperation:
            continue
        if rate is not None and rate.is_finite() and rate > 0:
            rates[str(currency).upper()] = rate
    return rates


class CoinbaseRates(HttpClient):
    """Thin keyless client for Coinbase's public exchange rates."""

    source = COINBASE

    def __init__(self, base_url: str = DEFAULT_COINBASE, timeout: float = 10.0) -> None:
        # No retries, for the same reason as PriceFeed: it sits in front of a
        # confirmation prompt.
        super().__init__(timeout, retries=0)
        self.base_url = base_url.rstrip("/")

    def rates(self, symbol: str) -> dict[str, Decimal]:
        """``{currency: price}`` of one ``symbol`` (BTC, ETH, …); ``{}`` if unknown."""
        resp = self._get(
            f"{self.base_url}/exchange-rates", params={"currency": symbol.upper()}
        )
        if resp.status_code == 400:  # "base currency not recognized"
            return {}
        resp.raise_for_status()
        return parse_coinbase_rates(resp.json(), symbol.upper())
