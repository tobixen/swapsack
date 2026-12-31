"""Tests for the local price store and the adaptive sampling (pricecache.py).

Every snapshot here is synthetic, shaped like a saved ``balance`` sheet.
"""

import json
from datetime import UTC, datetime, timedelta

import pytest

from swapsack.net import HostUnreachable, RateLimited, ServiceUnavailable
from swapsack.pricecache import (
    DEFAULT_MAX_REQUESTS,
    STABLE_MOVE,
    Budget,
    PriceCache,
    lookup,
    parse_snapshot,
    resolve,
    snapshot_prices,
    snapshot_time,
)

NOW = datetime(2026, 12, 12, 12, tzinfo=UTC)
H = timedelta(hours=1)
D = timedelta(days=1)

IDS = {"ETH": "ethereum", "USDC-ETH": "usd-coin", "ETH.USDC": "usd-coin"}

SNAPSHOT = """\
ETH                           0.01000000     €3.00  0x0000…0000
  +LP maya ETH.ETH           ~0.05000000    €15.00  deposited ~0.05; 0.02 via CACAO
USDC-ETH                     20.00000000    €17.20
  +LP maya ETH.USDC         ~99.00000000    €85.14  deposited ~98; 49 via CACAO
CACAO                        10.00000000     €0.50  maya1…0000

spendable                                   €20.70
total                                      €120.84
"""


# --- the saved balance sheets ----------------------------------------------


def test_a_snapshot_prices_each_coin_from_its_largest_row():
    """A value is rounded to the cent, so the biggest row of a coin carries
    the most precise price; a small one (or an unmapped coin) is no price."""
    prices = parse_snapshot(SNAPSHOT, IDS | {"ETH.ETH": "ethereum"})
    assert prices == {
        "ethereum": pytest.approx(300.0),
        "usd-coin": pytest.approx(0.86),
    }


def test_rows_worth_too_little_to_be_precise_are_skipped():
    assert parse_snapshot(SNAPSHOT, {"ETH": "ethereum"}) == {}


def test_a_snapshot_in_another_unit_or_the_old_format_gives_nothing():
    other = SNAPSHOT.replace("€", "$")
    assert parse_snapshot(other, IDS) == {}
    old = "  +LP maya ETH.USDC: ~99.0 redeemable (…); deposited ~98\n"
    assert parse_snapshot(old, IDS) == {}


def test_the_snapshot_time_is_its_name_in_local_time(tmp_path):
    path = tmp_path / "balance.2026-12-05T0924"
    path.write_text("")
    assert snapshot_time(path) == datetime(2026, 12, 5, 9, 24).astimezone()


def test_an_unstamped_snapshot_is_no_price(tmp_path):
    """Its file time may be that of a copy, so nothing says when it was taken."""
    path = tmp_path / "balance2"
    path.write_text(SNAPSHOT)
    assert snapshot_time(path) is None
    assert snapshot_prices(str(tmp_path / "balance*"), IDS) == {}


def test_snapshot_prices_collects_a_series_per_coin(tmp_path):
    (tmp_path / "balance.2026-12-05T0924").write_text(SNAPSHOT)
    (tmp_path / "balance.2026-12-06T0924").write_text(SNAPSHOT)
    (tmp_path / "unrelated").write_text(SNAPSHOT)
    series = snapshot_prices(str(tmp_path / "balance*"), IDS)
    assert [t.day for t, _ in series["usd-coin"]] == [5, 6]


# --- the store of fetched prices -------------------------------------------


def test_the_cache_keeps_fetched_points_per_coin_and_unit(tmp_path):
    path = tmp_path / "sub" / "prices.jsonl"
    cache = PriceCache(path)
    assert cache.points("ethereum", "eur") == []
    cache.add("ethereum", "eur", [(NOW, 3000.0), (NOW - D, 2900.0)])
    cache.add("ethereum", "usd", [(NOW, 3500.0)])
    again = PriceCache(path)
    assert again.points("ethereum", "eur") == [(NOW - D, 2900.0), (NOW, 3000.0)]
    assert again.points("ethereum", "usd") == [(NOW, 3500.0)]
    # Prices only: no amount, no address ever goes into it.
    assert set(json.loads(path.read_text().splitlines()[0])) == {
        "coin",
        "vs",
        "t",
        "price",
    }


def test_a_damaged_cache_line_is_skipped(tmp_path):
    path = tmp_path / "prices.jsonl"
    path.write_text('{"coin": "ethereum"\nnot json\n')
    assert PriceCache(path).points("ethereum", "eur") == []


# --- when is a sample close enough -----------------------------------------


def test_lookup_interpolates_between_close_samples():
    t = NOW - 10 * D
    half = timedelta(minutes=30)
    series = [(t - half, 100.0), (t + half, 102.0)]
    assert lookup(series, t, now=NOW) == pytest.approx(101.0)


def test_recent_moments_need_hourly_samples():
    t = NOW - 3 * H
    series = [(t - 6 * H, 100.0), (t + 2 * H, 100.0)]
    assert lookup(series, t, now=NOW) is None


def test_a_stable_day_is_good_enough_within_90_days():
    t = NOW - 30 * D
    stable = [(t - 12 * H, 100.0), (t + 12 * H, 100.0 * (1 + STABLE_MOVE / 2))]
    assert lookup(stable, t, now=NOW) is not None
    moving = [(t - 12 * H, 100.0), (t + 12 * H, 110.0)]
    assert lookup(moving, t, now=NOW) is None


def test_a_stable_week_is_good_enough_for_old_data():
    t = NOW - 200 * D
    week = [(t - 3 * D, 100.0), (t + 3 * D, 101.0)]
    assert lookup(week, t, now=NOW) is not None
    # …but not within 90 days, where a week-wide gap needs filling in.
    t2 = NOW - 30 * D
    assert lookup([(t2 - 3 * D, 100.0), (t2 + 3 * D, 101.0)], t2, now=NOW) is None


def test_after_the_last_sample_only_a_close_one_counts():
    t = NOW - 200 * D
    assert lookup([(t - H, 100.0)], t, now=NOW) == 100.0
    assert lookup([(t - 2 * D, 100.0)], t, now=NOW) is None
    assert lookup([(t + 2 * H, 100.0)], t, now=NOW) is None


@pytest.mark.parametrize("age", [12 * H, 30 * D, 200 * D])
def test_a_close_sample_counts_whatever_the_next_one_says(age):
    t = NOW - age
    near, far = timedelta(minutes=1), 6 * H
    assert lookup([(t - near, 100.0), (t + far, 110.0)], t, now=NOW) == 100.0
    assert lookup([(t - far, 110.0), (t + near, 100.0)], t, now=NOW) == 100.0


# --- resolving the moments a report needs ----------------------------------


class _Fetcher:
    """Answers any window with hourly points of a price that rises 1 % a day."""

    def __init__(self):
        self.windows: list[tuple[datetime, datetime]] = []

    def __call__(self, start, end):
        self.windows.append((start, end))
        points, t = [], start
        while t <= end:
            points.append((t, 100.0 * (1.01 ** ((t - start) / D))))
            t += H
        return points


def test_known_samples_cost_no_request():
    t = NOW - 30 * D
    fetch = _Fetcher()
    prices, new, reason = resolve(
        [t], [(t - H, 100.0), (t + H, 100.0)], fetch, now=NOW, budget=Budget(5)
    )
    assert prices == {t: pytest.approx(100.0)}
    assert fetch.windows == [] and new == [] and reason is None


def test_a_single_unknown_moment_gets_a_narrow_hourly_window():
    t = NOW - 200 * D
    fetch = _Fetcher()
    prices, new, _ = resolve([t], [], fetch, now=NOW, budget=Budget(5))
    ((start, end),) = fetch.windows
    assert start <= t <= end and end - start <= 2 * D
    assert t in prices and new


@pytest.mark.parametrize("clock", [(19, 13, 27), (0, 0, 5), (23, 59, 58)])
def test_a_window_does_not_give_the_moment_away(clock):
    """The feed could match a coin and an exact second with a public LP
    transaction, so it is asked for whole UTC days only."""
    hour, minute, second = clock
    moments = [
        datetime(2026, 6, day, hour, minute, second, tzinfo=UTC) for day in (3, 20)
    ]
    for wanted in (moments[:1], moments):
        fetch = _Fetcher()
        prices, _, _ = resolve(wanted, [], fetch, now=NOW, budget=Budget(5))
        assert set(prices) == set(wanted)
        for start, end in fetch.windows:
            assert start.time() == datetime.min.time()
            assert end == NOW or end.time() == datetime.min.time()


def test_a_rerun_gets_further_and_stores_nothing_twice():
    """Each run may ask once; a span that was too coarse is not asked again."""

    def moving(start, end):  # daily over a long span, else hourly
        step = D if end - start > 90 * D else H
        points, t = [], start
        while t <= end:
            points.append((t, 100.0 * (1.05 ** ((t - NOW) / D))))
            t += step
        return points

    moments = [NOW - 200 * D + 5 * H, NOW - 100 * D + 5 * H]
    stored: list = []
    priced = []
    for _ in range(3):
        prices, new, _ = resolve(moments, stored, moving, now=NOW, budget=Budget(1))
        assert not {t for t, _ in new} & {t for t, _ in stored}
        stored += new
        priced.append(len(prices))
    assert priced == [0, 1, 2]


def test_several_unknown_moments_share_one_span_request_first():
    moments = [NOW - 40 * D, NOW - 20 * D, NOW - 10 * D]
    fetch = _Fetcher()
    prices, _, reason = resolve(moments, [], fetch, now=NOW, budget=Budget(5))
    assert len(fetch.windows) == 1
    assert fetch.windows[0][0] <= moments[0]
    assert set(prices) == set(moments) and reason is None


def test_the_request_limit_is_a_hard_cap_and_says_so():
    moments = [NOW - 200 * D, NOW - 100 * D]

    def coarse(start, end):  # daily, off the hour, moving: never good enough
        fetch_log.append((start, end))
        points, t = [], start + 7 * H
        while t <= end:
            points.append((t, 100.0 * (1.05 ** ((t - start) / D))))
            t += D
        return points

    fetch_log: list = []
    budget = Budget(1)
    prices, _, reason = resolve(moments, [], coarse, now=NOW, budget=budget)
    assert len(fetch_log) == 1
    assert prices == {}
    assert reason is not None and "limit" in reason
    assert budget.used == 1


def test_the_budget_is_shared_across_coins():
    budget = Budget(1)
    resolve([NOW - 200 * D], [], _Fetcher(), now=NOW, budget=budget)
    fetch = _Fetcher()
    prices, _, reason = resolve([NOW - 100 * D], [], fetch, now=NOW, budget=budget)
    assert fetch.windows == [] and prices == {}
    assert "limit" in reason


def test_a_moment_past_the_keyless_year_is_never_fetched():
    fetch = _Fetcher()
    t = NOW - 400 * D
    prices, _, reason = resolve([t], [], fetch, now=NOW, budget=Budget(5))
    assert fetch.windows == [] and prices == {}
    assert "365" in reason


def test_a_failed_fetch_leaves_the_moment_unpriced_with_its_reason():
    def broken(start, end):
        raise OSError("down")

    prices, _, reason = resolve([NOW - 10 * D], [], broken, now=NOW, budget=Budget(5))
    assert prices == {} and "failed" in reason


@pytest.mark.parametrize(
    "refusal", [RateLimited("HTTP 429"), ServiceUnavailable("HTTP 503: maintenance")]
)
def test_a_throttle_ends_the_requests_but_keeps_what_was_fetched(refusal):
    """Asking on is what a throttled feed punishes; a later rerun fills the rest."""
    moments = [NOW - days * D + 5 * H for days in (300, 200, 100)]
    asked: list = []
    refuse_at = 3

    def feed(start, end):  # daily over a long span, else hourly; always moving
        asked.append((start, end))
        if len(asked) == refuse_at:
            raise refusal
        step = D if end - start > 90 * D else H
        points, t = [], start
        while t <= end:
            points.append((t, 100.0 * (1.05 ** ((t - NOW) / D))))
            t += step
        return points

    budget = Budget(5)
    prices, new, reason = resolve(moments, [], feed, now=NOW, budget=budget)
    assert len(asked) == 3
    assert set(prices) == {moments[0]}
    assert str(refusal) in reason and reason.count("later rerun") == 1

    # The next coin of the same report does not ask either, and says why.
    other = _Fetcher()
    prices, _, reason = resolve([NOW - 50 * D], [], other, now=NOW, budget=budget)
    assert other.windows == [] and prices == {}
    assert "refused" in reason and "later rerun" in reason
    assert "limit" not in reason

    # A rerun asks for the two missing windows only.
    asked.clear()
    refuse_at = 0
    prices, _, reason = resolve(moments, new, feed, now=NOW, budget=Budget(5))
    assert set(prices) == set(moments) and reason is None
    assert len(asked) == 2
    for (start, end), moment in zip(asked, moments[1:], strict=True):
        assert start <= moment <= end and end - start <= 2 * D


def test_another_failure_does_not_end_the_requests():
    """A timeout is one request's bad luck, not the feed asking for a pause."""
    moments = [NOW - 200 * D, NOW - 100 * D]
    hourly = _Fetcher()
    asked: list = []

    def flaky(start, end):
        asked.append((start, end))
        if len(asked) == 1:
            raise HostUnreachable("timed out")
        return hourly(start, end)

    prices, _, _ = resolve(moments, [], flaky, now=NOW, budget=Budget(5))
    assert len(asked) == 3 and set(prices) == set(moments)


def test_the_default_cap_is_small():
    assert 1 <= DEFAULT_MAX_REQUESTS <= 10
