"""Tests for the advisory external spot-price comparison (pricefeed.py)."""

import pytest

from conftest import FakeResponse, FakeSession
from swapsack.net import RateLimited
from swapsack.pricefeed import (
    COINGECKO_IDS,
    MAX_PRICE_AGE,
    PriceFeed,
    PriceRef,
    loss_amount,
    loss_vs_market_bps,
    market_out,
    parse_prices,
    pool_price_ref,
)
from swapsack.thorchain import PoolDepth


def test_parse_prices_keeps_every_currency():
    payload = {
        "bitcoin": {"usd": 60701, "eur": 53313},
        "dash": {"usd": 33.69, "eur": 29.59},
    }
    assert parse_prices(payload) == {
        "bitcoin": {"usd": 60701.0, "eur": 53313.0},
        "dash": {"usd": 33.69, "eur": 29.59},
    }


def test_parse_prices_skips_malformed_entries():
    payload = {"bitcoin": {"usd": 60072}, "broken": "n/a"}
    assert parse_prices(payload) == {"bitcoin": {"usd": 60072.0}}


def test_loss_amount_is_destination_units_below_market():
    # Market mid would give 4.0; the pool quotes 3.98 -> 0.02 units lost.
    assert loss_amount(3.98, 4.00) == pytest.approx(0.02)
    # Pool priced in our favour -> negative "loss".
    assert loss_amount(4.02, 4.00) == pytest.approx(-0.02)


def test_market_out_uses_the_price_ratio():
    # 0.1 BTC at $60,000 == $6,000; at $1,500/ETH that is 4 ETH.
    assert market_out(0.1, 60_000, 1_500) == pytest.approx(4.0)


def test_market_out_rejects_nonpositive_destination_price():
    with pytest.raises(ValueError):
        market_out(1.0, 60_000, 0)


def test_loss_vs_market_bps_positive_when_quote_below_market():
    # Receiving 3.98 vs a 4.00 market mid == 50 bps of loss.
    assert loss_vs_market_bps(3.98, 4.00) == pytest.approx(50.0)


def test_loss_vs_market_bps_negative_when_pool_favours_you():
    assert loss_vs_market_bps(4.02, 4.00) < 0


def test_loss_vs_market_bps_guards_zero_market():
    assert loss_vs_market_bps(1.0, 0.0) == 0.0


def test_tokens_map_to_the_underlying_asset_regardless_of_chain():
    assert COINGECKO_IDS["USDT-ETH"] == COINGECKO_IDS["USDT-TRON"] == "tether"
    assert COINGECKO_IDS["USDC-ETH"] == "usd-coin"
    # Same token on cheaper chains — same price, so the market line works there
    # too rather than silently dropping out.
    assert COINGECKO_IDS["USDC-AVAX"] == COINGECKO_IDS["USDC-ARB"] == "usd-coin"
    assert COINGECKO_IDS["USDT-AVAX"] == "tether"
    assert COINGECKO_IDS["DASH"] == "dash"
    assert COINGECKO_IDS["ZEC"] == "zcash"
    assert COINGECKO_IDS["RUNE"] == "thorchain"
    # Avalanche's native coin is "avalanche-2", NOT "avalanche" (a different,
    # defunct coin) — a wrong id silently drops the market line rather than
    # erroring, so it is worth pinning.
    assert COINGECKO_IDS["AVAX"] == "avalanche-2"


def test_a_throttled_price_lookup_never_sleeps(monkeypatch):
    """A courtesy line must not delay a money path, however throttled it is.

    The shared HTTP client honours a 429's ``Retry-After`` up to 30s and, with
    the default two retries, would sleep twice — up to a minute in front of a
    swap confirmation that has already asked for the passphrase. The feed's
    every caller treats a failure as "skip the line", so it opts out of
    retrying entirely: the 429 comes straight back as ``RateLimited`` and the
    caller drops the line.
    """
    slept: list[float] = []
    monkeypatch.setattr("swapsack.net.time.sleep", slept.append)
    feed = PriceFeed()
    feed._session = FakeSession(  # type: ignore[assignment]
        FakeResponse(429, Retry_After="30"),
        FakeResponse(429, Retry_After="30"),
        FakeResponse(429, Retry_After="30"),
    )
    with pytest.raises(RateLimited):
        feed.spot(["bitcoin"], vs=("eur",))
    assert slept == []


def test_the_price_feed_opts_out_of_retrying():
    # The declaration behind the test above: retries are the mechanism, and a
    # subclass that quietly inherits DEFAULT_RETRIES reintroduces the stall.
    assert PriceFeed()._retries == 0


def test_a_stale_price_is_no_price():
    """CoinGecko kept serving CACAO at its 2026-07-19 value for months after
    the coin went inactive; the frozen $0.123 against Maya's live $0.090 made a
    17 bps swap read as ~2700 bps "vs market". A price that has stopped moving
    must drop the line, not mislead it."""
    now = 1_796_000_000
    payload = {
        "bitcoin": {"usd": 60398, "last_updated_at": now - 60},
        "cacao": {"usd": 0.12301, "last_updated_at": now - 135 * 86400},
    }
    assert parse_prices(payload, now=now) == {"bitcoin": {"usd": 60398.0}}


def test_a_price_just_inside_the_age_limit_is_kept():
    now = 1_796_000_000
    payload = {"bitcoin": {"eur": 55000, "last_updated_at": now - MAX_PRICE_AGE + 1}}
    assert parse_prices(payload, now=now) == {"bitcoin": {"eur": 55000.0}}


def test_the_spot_lookup_asks_for_and_honours_the_update_time(monkeypatch):
    import json

    class Body:
        status_code = 200
        headers: dict = {}

        def raise_for_status(self):
            pass

        def json(self):
            return {
                "bitcoin": {"usd": 1.0, "last_updated_at": 1_000_000_000},
                "zcash": {"usd": 2.0, "last_updated_at": 1_000_000_000 + 10},
            }

    monkeypatch.setattr("swapsack.pricefeed.time.time", lambda: 1_000_000_000 + 30)
    feed = PriceFeed()
    session = FakeSession(Body())
    feed._session = session  # type: ignore[assignment]
    assert feed.spot(["bitcoin", "zcash"]) == {
        "bitcoin": {"usd": 1.0},
        "zcash": {"usd": 2.0},
    }
    assert json.dumps(session.kwargs[0]).count("include_last_updated_at") == 1


def test_cacao_has_no_public_price_id():
    # Delisted at CoinGecko (and inactive at CoinPaprika): any id there is a
    # frozen number, so CACAO is valued from Maya's own pools instead.
    assert "CACAO" not in COINGECKO_IDS


def _pool(asset, balance_asset, balance_cacao, status="Available"):
    return PoolDepth(asset, balance_asset, balance_cacao, status)


MAYA_POOLS = [
    # Maya depths on 2026-12-01 (rounded), CACAO side in 1e10 base units.
    _pool("BTC.BTC", 2_020_311_227, 135_105_170_838_129_331),
    _pool("ZEC.ZEC", 247_344_000_000, 230_452_630_000_000_000),
    _pool(
        "ETH.USDT-0XDAC17F958D2EE523A2206206994597C13D831EC7",
        11_930_000_000_000,
        13_192_960_000_000_000,
    ),
    _pool("MAYA.MAYA", 18_000, 498_100_000_000_000),
    _pool("DOGE.DOGE", 10**15, 10**20, status="Staged"),
]
IDS_BY_POOL = {
    "BTC.BTC": "bitcoin",
    "ZEC.ZEC": "zcash",
    "ETH.USDT-0XDAC17F958D2EE523A2206206994597C13D831EC7": "tether",
    "DOGE.DOGE": "dogecoin",
}


def test_cacao_is_valued_from_the_deepest_externally_priced_pool():
    ref = pool_price_ref(MAYA_POOLS, IDS_BY_POOL, protocol_decimals=10)
    assert ref is not None
    assert ref.via == "ZEC.ZEC" and ref.coin_id == "zcash"
    # 2473.44 ZEC / 23_045_263 CACAO
    assert ref.factor == pytest.approx(2473.44 / 23_045_263.0)


def test_the_swap_s_own_pool_is_not_its_yardstick():
    """Valuing CACAO through the pool a CACAO->ZEC swap trades in would only
    measure that pool against itself: the line would show the quoted fees and
    nothing else. The next-deepest pool gives an independent reading."""
    ref = pool_price_ref(
        MAYA_POOLS, IDS_BY_POOL, protocol_decimals=10, exclude={"ZEC.ZEC"}
    )
    assert ref is not None and ref.via == "BTC.BTC"
    assert ref.factor == pytest.approx(20.20311227 / 13_510_517.0838129331)


def test_an_unpriceable_or_unavailable_pool_is_never_a_yardstick():
    # MAYA.MAYA has no external id; DOGE is deep but not Available.
    pools = [MAYA_POOLS[3], MAYA_POOLS[4]]
    assert pool_price_ref(pools, IDS_BY_POOL, protocol_decimals=10) is None


def test_a_price_ref_scales_the_yardstick_price():
    ref = PriceRef("zcash", factor=0.0001, via="ZEC.ZEC")
    assert ref.price({"zcash": {"usd": 900.0}}, "usd") == pytest.approx(0.09)
    assert PriceRef("bitcoin").price({"bitcoin": {"eur": 5.0}}, "eur") == 5.0
    with pytest.raises(KeyError):
        ref.price({"zcash": {"usd": 900.0}}, "eur")


def test_a_stale_yardstick_falls_back_to_the_next_deepest_pool():
    # The deepest pool is picked before the feed answers; if its price comes
    # back stale (dropped) or missing, CACAO must not go unpriced while a
    # shallower pool's price is live.
    ref = pool_price_ref(MAYA_POOLS, IDS_BY_POOL, protocol_decimals=10)
    assert ref is not None and ref.via == "ZEC.ZEC"
    assert {"zcash", "bitcoin"} <= set(ref.coin_ids)
    spot = {"bitcoin": {"usd": 50000.0}}  # zcash stale: absent
    assert ref.resolve(spot, "usd").via == "BTC.BTC"
    assert ref.price(spot, "usd") == pytest.approx(
        50000.0 * 20.20311227 / 13_510_517.0838129331
    )
    with pytest.raises(KeyError):
        ref.price({}, "usd")


# --- price history (market_chart/range) ------------------------------------
# Shaped like CoinGecko's keyless ``/coins/{id}/market_chart/range`` answer
# (sampled 2026-12-12): [epoch ms, price] pairs, daily for a span over 90 days.

_DAY_MS = 86_400_000
RANGE_BODY = {
    "prices": [
        [1796860800000, 1350.5],
        [1796860800000 + _DAY_MS, 1346.25],
        [1796860800000 + 2 * _DAY_MS, 1343.0],
    ],
    "market_caps": [],
    "total_volumes": [],
}


class _RangeBody:
    status_code = 200
    headers: dict = {}

    def raise_for_status(self):
        pass

    def json(self):
        return RANGE_BODY


def test_parse_price_history():
    from datetime import UTC, datetime

    from swapsack.pricefeed import parse_price_history

    series = parse_price_history(RANGE_BODY)
    assert series[0] == (datetime(2026, 12, 10, tzinfo=UTC), 1350.5)
    assert len(series) == 3


def test_parse_price_history_skips_malformed_points():
    from swapsack.pricefeed import parse_price_history

    assert parse_price_history({"prices": [[1, None], ["x"], None]}) == []
    assert parse_price_history({"error": "nope"}) == []


def test_the_history_lookup_asks_for_the_span_in_the_unit():
    from datetime import UTC, datetime

    feed = PriceFeed()
    session = FakeSession(_RangeBody())
    feed._session = session  # type: ignore[assignment]
    since = datetime(2026, 12, 10, tzinfo=UTC)
    now = datetime(2026, 12, 12, tzinfo=UTC)
    series = feed.history("ethereum", "eur", since, now=now)
    assert session.gets == [
        "https://api.coingecko.com/api/v3/coins/ethereum/market_chart/range"
    ]
    assert session.kwargs[0]["params"] == {
        "vs_currency": "eur",
        "from": int(since.timestamp()),
        "to": int(now.timestamp()),
    }
    assert len(series) == 3


def test_the_history_lookup_stays_inside_the_keyless_year():
    """The keyless tier refuses a span reaching back past 365 days outright,
    so an older start is clamped: those days go unpriced, the rest do not."""
    from datetime import UTC, datetime, timedelta

    from swapsack.pricefeed import MAX_HISTORY_DAYS

    feed = PriceFeed()
    session = FakeSession(_RangeBody())
    feed._session = session  # type: ignore[assignment]
    now = datetime(2026, 12, 12, tzinfo=UTC)
    feed.history("ethereum", "eur", now - timedelta(days=500), now=now)
    start = session.kwargs[0]["params"]["from"]
    assert MAX_HISTORY_DAYS == 365
    assert now.timestamp() - start < MAX_HISTORY_DAYS * 86400


def test_the_history_lookup_can_end_before_now():
    """A narrow window around one moment, for the adaptive sampling."""
    from datetime import UTC, datetime

    feed = PriceFeed()
    session = FakeSession(_RangeBody())
    feed._session = session  # type: ignore[assignment]
    since = datetime(2026, 12, 10, tzinfo=UTC)
    until = datetime(2026, 12, 11, tzinfo=UTC)
    now = datetime(2026, 12, 12, tzinfo=UTC)
    feed.history("ethereum", "eur", since, until=until, now=now)
    assert session.kwargs[0]["params"]["to"] == int(until.timestamp())


# --- Coinbase, the second source for fiat conversions ------------------------

# Trimmed from a live api.coinbase.com/v2/exchange-rates?currency=BTC answer:
# every rate is a decimal string, which must stay a Decimal.
COINBASE_BTC = {
    "data": {
        "currency": "BTC",
        "rates": {"EUR": "42040.15", "NOK": "447656.83423428", "USD": "44984.6"},
    }
}


def test_parse_coinbase_rates_keeps_decimals():
    from decimal import Decimal

    from swapsack.pricefeed import parse_coinbase_rates

    assert parse_coinbase_rates(COINBASE_BTC, "BTC") == {
        "EUR": Decimal("42040.15"),
        "NOK": Decimal("447656.83423428"),
        "USD": Decimal("44984.6"),
    }


def test_parse_coinbase_rates_refuses_another_base():
    # The answer names its base currency; a mismatch is a wrong answer.
    from swapsack.pricefeed import parse_coinbase_rates

    assert parse_coinbase_rates(COINBASE_BTC, "ETH") == {}


def test_parse_coinbase_rates_skips_junk():
    from decimal import Decimal

    from swapsack.pricefeed import parse_coinbase_rates

    body = {"data": {"currency": "BTC", "rates": {"EUR": "x", "NOK": "1", "Q": None}}}
    assert parse_coinbase_rates(body, "BTC") == {"NOK": Decimal(1)}
    assert parse_coinbase_rates({"error": "base currency not recognized"}, "TRX") == {}


def test_coinbase_rates_requests_the_base(monkeypatch):
    from decimal import Decimal

    from swapsack.pricefeed import CoinbaseRates

    class Body:
        status_code = 200
        headers: dict = {}

        def raise_for_status(self):
            pass

        def json(self):
            return COINBASE_BTC

    rates = CoinbaseRates()
    session = FakeSession(Body())
    rates._session = session  # type: ignore[assignment]
    assert rates.rates("BTC")["EUR"] == Decimal("42040.15")
    assert session.gets == ["https://api.coinbase.com/v2/exchange-rates"]
    assert session.kwargs[0]["params"] == {"currency": "BTC"}


# --- more sources for a currency amount ---------------------------------------


class _Json:
    """A response with a status and a JSON body."""

    headers: dict = {}

    def __init__(self, body, status_code=200):
        self._body = body
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return self._body


PAPRIKA_BTC = {
    "id": "btc-bitcoin",
    "symbol": "BTC",
    "last_updated": "2026-12-22T10:34:05Z",
    "quotes": {"NOK": {"price": 452556.5217788301}},
}


def test_coinpaprika_ids_cover_every_priced_asset():
    from swapsack.pricefeed import COINGECKO_IDS, COINPAPRIKA_IDS

    assert set(COINPAPRIKA_IDS) == set(COINGECKO_IDS)
    assert COINPAPRIKA_IDS["ETH-ARB"] == "eth-ethereum"
    assert COINPAPRIKA_IDS["USDT-TRON"] == "usdt-tether"


def test_parse_coinpaprika_price():
    from decimal import Decimal

    from swapsack.pricefeed import parse_coinpaprika_price

    btc = "btc-bitcoin"
    assert parse_coinpaprika_price(PAPRIKA_BTC, btc, "NOK") == Decimal(
        "452556.5217788301"
    )
    assert parse_coinpaprika_price(PAPRIKA_BTC, btc, "EUR") is None
    assert parse_coinpaprika_price({"error": "Invalid parameters"}, btc, "NOK") is None
    junk = {"id": btc, "quotes": {"NOK": {"price": -1}}}
    assert parse_coinpaprika_price(junk, btc, "NOK") is None
    # Another coin's ticker is no price for this one.
    assert parse_coinpaprika_price(PAPRIKA_BTC, "eth-ethereum", "NOK") is None


def test_coinpaprika_requests_the_coin_and_quote():
    from decimal import Decimal

    from swapsack.pricefeed import CoinPaprikaRates

    client = CoinPaprikaRates()
    session = FakeSession(_Json(PAPRIKA_BTC))
    client._session = session  # type: ignore[assignment]
    assert client.price("btc-bitcoin", "nok") == Decimal("452556.5217788301")
    assert session.gets == ["https://api.coinpaprika.com/v1/tickers/btc-bitcoin"]
    assert session.kwargs[0]["params"] == {"quotes": "NOK"}


def test_coinpaprika_other_errors_raise():
    from swapsack.pricefeed import CoinPaprikaRates

    client = CoinPaprikaRates()
    client._session = FakeSession(_Json({"error": "not found"}, 404))  # type: ignore[assignment]
    with pytest.raises(RuntimeError):
        client.price("btc-bitcoin", "NOK")


def test_coinpaprika_unknown_quote_is_no_price():
    from swapsack.pricefeed import CoinPaprikaRates

    client = CoinPaprikaRates()
    client._session = FakeSession(_Json({"error": "Invalid parameters"}, 400))  # type: ignore[assignment]
    assert client.price("btc-bitcoin", "XAU") is None


GOLDAPI_XAU = {
    "currency": "USD",
    "name": "Gold",
    "price": 3591.52002,
    "symbol": "XAU",
    "updatedAt": "2026-12-22T10:45:06Z",
}


def test_parse_goldapi_price():
    from decimal import Decimal

    from swapsack.pricefeed import parse_goldapi_price

    assert parse_goldapi_price(GOLDAPI_XAU, "XAU") == Decimal("3591.52002")
    assert parse_goldapi_price(GOLDAPI_XAU, "XAG") is None  # another metal
    assert parse_goldapi_price({**GOLDAPI_XAU, "currency": "EUR"}, "XAU") is None
    assert parse_goldapi_price({"error": "x"}, "XAU") is None
    assert parse_goldapi_price({**GOLDAPI_XAU, "price": 0}, "XAU") is None
    assert parse_goldapi_price({**GOLDAPI_XAU, "price": -5}, "XAU") is None
    assert parse_goldapi_price([GOLDAPI_XAU], "XAU") is None


def test_goldapi_requests_the_metal():
    from decimal import Decimal

    from swapsack.pricefeed import GoldApi

    client = GoldApi()
    session = FakeSession(_Json(GOLDAPI_XAU))
    client._session = session  # type: ignore[assignment]
    assert client.usd_price("xau") == Decimal("3591.52002")
    assert session.gets == ["https://api.gold-api.com/price/XAU"]


SWISSQUOTE_XAU = [
    {
        "topo": {"platform": "SwissquoteCapitalMarkets", "server": "Live7"},
        "spreadProfilePrices": [
            {"spreadProfile": "premium", "bid": 3590.0, "ask": 3591.0},
            {"spreadProfile": "prime", "bid": 3590.2, "ask": 3590.8},
        ],
        "ts": 1797936000000,
    }
]


def test_parse_swissquote_price_is_the_mid():
    from decimal import Decimal

    from swapsack.pricefeed import parse_swissquote_price

    assert parse_swissquote_price(SWISSQUOTE_XAU) == Decimal("3590.5")
    assert parse_swissquote_price([]) is None  # an instrument it does not quote
    assert parse_swissquote_price([{"spreadProfilePrices": []}]) is None


@pytest.mark.parametrize(
    "prices",
    [
        {"bid": 3591.0, "ask": 3590.0},  # crossed
        {"bid": 0, "ask": 3590.0},
        {"bid": -1, "ask": 3590.0},
        {"bid": 1.0, "ask": 7000.0},  # a spread no real quote has
        {"bid": 3560.0, "ask": 3600.0},  # 1.1% wide: refused
    ],
)
def test_parse_swissquote_price_refuses_bad_quotes(prices):
    from swapsack.pricefeed import parse_swissquote_price

    assert parse_swissquote_price([{"spreadProfilePrices": [prices]}]) is None


def test_parse_swissquote_price_refuses_junk():
    from swapsack.pricefeed import parse_swissquote_price

    assert parse_swissquote_price({"bid": 1}) is None
    assert parse_swissquote_price(["x"]) is None
    assert parse_swissquote_price([{"spreadProfilePrices": ["x"]}]) is None


def test_swissquote_requests_the_pair():
    from swapsack.pricefeed import Swissquote

    client = Swissquote()
    session = FakeSession(_Json(SWISSQUOTE_XAU))
    client._session = session  # type: ignore[assignment]
    assert client.usd_price("XAG") is not None
    assert session.gets == [
        "https://forex-data-feed.swissquote.com/public-quotes/bboquotes/"
        "instrument/XAG/USD"
    ]
