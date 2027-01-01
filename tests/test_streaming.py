"""Tests for when a THORChain/Maya swap is streamed, and at what price limit.

The numbers are live quotes of 2027-01-01 (Maya ZEC -> BTC, THORChain LTC -> ETH).
"""

import niquests
import pytest

from swapsack.streaming import Streaming, quote_with_streaming
from swapsack.thorchain import Quote, SwapFees, ThorchainError


def make_quote(out, *, slip=0, suffix="", max_quantity=1, blocks=0):
    return Quote(
        inbound_address="vault",
        expected_amount_out=out,
        memo=f"=:b:dest{suffix}",
        fees=SwapFees("BTC.BTC", 0, 0, 0, 0, slip, slip),
        recommended_min_amount_in=0,
        expiry=10**12,
        dust_threshold=0,
        recommended_gas_rate=1,
        gas_rate_units="x",
        router=None,
        max_streaming_quantity=max_quantity,
        streaming_swap_blocks=blocks,
        total_swap_seconds=1,
        raw={},
    )


class Node:
    """Answers plain and streamed requests from two canned results."""

    def __init__(self, plain, streamed=None, *, prefix="mayachain"):
        self.path_prefix = prefix
        self.plain = plain
        self.streamed = streamed
        self.calls = []

    def quote_swap(self, _from, _to, _amount, _dest=None, **kwargs):
        self.calls.append(kwargs)
        is_streamed = (
            kwargs.get("streaming_interval") is not None
            or "liquidity_tolerance_bps" in kwargs
        )
        answer = self.streamed if is_streamed else self.plain
        if isinstance(answer, Exception):
            raise answer
        return answer


def ask(node, streaming=None, tolerance_bps=300):
    return quote_with_streaming(
        node,
        "ZEC.ZEC",
        "BTC.BTC",
        10 * 10**8,
        "dest",
        tolerance_bps=tolerance_bps,
        streaming=streaming or Streaming(),
    )


PLAIN = make_quote(20_096_500, slip=129)
STREAMED = make_quote(
    20_536_400, slip=31, suffix=":19920315/1/0", max_quantity=6, blocks=5
)
TOO_MUCH_SLIP = ThorchainError(
    "failed to simulate swap: emit asset 90972969 less than price limit 100040473"
)


def test_streams_when_it_saves_enough_and_keeps_a_price_limit():
    node = Node(PLAIN, STREAMED)
    assert ask(node) is STREAMED
    assert node.calls[0]["tolerance_bps"] == 300
    assert node.calls[1] == {
        "streaming_interval": 1,
        "liquidity_tolerance_bps": 300,
        "tolerance_bps": None,
    }


def test_low_slip_is_not_worth_a_second_request():
    node = Node(make_quote(24_194_900, slip=3), STREAMED)
    assert ask(node) is node.plain
    assert len(node.calls) == 1


@pytest.mark.parametrize(
    ("gain", "price", "streams"),
    [
        (10_000, 50_000.0, False),  # exactly 10 bps, EUR 5
        (11_000, 50_000.0, True),  # 11 bps, EUR 5.50
        (11_000, 1_000.0, False),  # 11 bps, EUR 0.11
        (11_000, None, True),  # no price: the relative test decides alone
    ],
)
def test_both_thresholds_must_be_passed(gain, price, streams):
    plain = make_quote(10_000_000, slip=50)
    streamed = make_quote(10_000_000 + gain, suffix=":0/1/0", max_quantity=2)
    got = ask(Node(plain, streamed), Streaming(eur_price=lambda: price))
    assert got is (streamed if streams else plain)


def test_the_price_is_not_looked_up_when_the_relative_gain_is_too_small():
    def lookup():
        raise AssertionError("needless request to a third party")

    plain = make_quote(10_000_000, slip=50)
    node = Node(plain, make_quote(10_000_001))
    assert ask(node, Streaming(eur_price=lookup)) is plain


def test_a_swap_only_streaming_can_do_within_the_tolerance_is_streamed():
    streamed = make_quote(102_712_200, suffix=":99630789/1/0", max_quantity=32)
    assert ask(Node(TOO_MUCH_SLIP, streamed)) is streamed


def test_a_streamed_quote_below_the_users_limit_is_refused():
    # liquidity_tolerance_bps is relative to the quoted output, so the node
    # itself accepts any price here.
    node = Node(TOO_MUCH_SLIP, make_quote(100_040_472))
    with pytest.raises(
        ThorchainError, match="emit asset 100040472 less than price limit 100040473"
    ):
        ask(node)


def test_other_refusals_are_not_retried():
    node = Node(ThorchainError("trading is halted"), STREAMED)
    with pytest.raises(ThorchainError, match="halted"):
        ask(node)
    assert len(node.calls) == 1


def test_a_failing_streamed_quote_falls_back_to_the_plain_one():
    assert ask(Node(PLAIN, ThorchainError("streaming is paused"))) is PLAIN


def test_without_a_tolerance_no_limit_is_sent():
    node = Node(PLAIN, STREAMED)
    assert ask(node, tolerance_bps=None) is STREAMED
    assert node.calls[1] == {"streaming_interval": 1, "tolerance_bps": None}


def test_no_stream_asks_once():
    node = Node(PLAIN, STREAMED)
    assert ask(node, Streaming(enabled=False)) is PLAIN
    assert node.calls == [{"tolerance_bps": 300}]


def test_an_explicit_interval_streams_even_when_it_saves_nothing():
    plain = make_quote(100, slip=0)
    streamed = make_quote(100)
    node = Node(plain, streamed)
    assert ask(node, Streaming(interval=3, quantity=4)) is streamed
    assert node.calls[-1] == {
        "streaming_interval": 3,
        "streaming_quantity": 4,
        "liquidity_tolerance_bps": 300,
        "tolerance_bps": None,
    }


def test_an_explicit_interval_still_honours_the_users_limit():
    node = Node(TOO_MUCH_SLIP, make_quote(90_000_000))
    with pytest.raises(ThorchainError, match="less than price limit"):
        ask(node, Streaming(interval=1))


# --- THORChain streams by itself, interval 0, whenever the quantity is > 1 ---


def test_thorchain_streams_by_itself_so_one_request_is_enough():
    plain = make_quote(
        738_531_100, slip=20, suffix=":0/0/28", max_quantity=28, blocks=10
    )
    node = Node(plain, prefix="thorchain")
    assert ask(node) is plain
    assert len(node.calls) == 1


def test_thorchain_large_swap_is_not_refused_on_its_unstreamed_price():
    # 300 LTC -> ETH: really 32 bps below the market, yet the node compares the
    # limit to what a single swap would emit, and refuses.
    streamed = make_quote(738_531_100, suffix=":716375173/0/28", max_quantity=28)
    node = Node(
        ThorchainError("emit asset 695933339 less than price limit 718643029"),
        streamed,
        prefix="thorchain",
    )
    assert ask(node) is streamed
    assert node.calls[1] == {"liquidity_tolerance_bps": 300, "tolerance_bps": None}


def test_no_stream_on_thorchain_asks_for_a_single_sub_swap():
    node = Node(PLAIN, prefix="thorchain")
    ask(node, Streaming(enabled=False))
    assert node.calls == [{"tolerance_bps": 300, "streaming_quantity": 1}]


@pytest.mark.parametrize(
    ("suffix", "max_quantity", "expected"),
    [
        ("", 28, 1),  # THORChain with one sub-swap asked for
        (":673251144", 28, 1),
        (":0/1/0", 6, 6),  # the network picks the maximum
        (":0/1/4", 6, 4),
        (":0/0/28", 28, 28),
        (":0/1/0", 1, 1),
        (":0/1/0", 0, 1),
    ],
)
def test_sub_swaps_are_read_from_the_memo(suffix, max_quantity, expected):
    quote = make_quote(1, suffix=suffix, max_quantity=max_quantity)
    assert quote.sub_swaps == expected


def test_an_explicit_interval_is_held_to_the_limit_of_a_successful_plain_quote():
    plain = make_quote(1_000_000, suffix=":970000")
    node = Node(plain, make_quote(969_999, suffix=":940899/1/0"))
    with pytest.raises(
        ThorchainError, match="emit asset 969999 less than price limit 970000"
    ):
        ask(node, Streaming(interval=1))


def test_a_network_error_on_the_streamed_request_keeps_the_plain_quote():
    assert ask(Node(PLAIN, niquests.exceptions.ReadTimeout("timeout"))) is PLAIN


@pytest.mark.parametrize(
    ("suffix", "limit"),
    [("", 0), (":673251144", 673251144), (":0/1/0", 0), (":19920315/1/0", 19920315)],
)
def test_the_price_limit_is_read_from_the_memo(suffix, limit):
    assert make_quote(1, suffix=suffix).price_limit == limit
