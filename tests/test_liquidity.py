"""Tests for THORChain liquidity-provision memos + symmetric-add maths."""

import pytest

from swapsack.liquidity import (
    POOL_DEPOSIT_MEMO,
    POOL_WITHDRAW_AMOUNT,
    add_liquidity_memo,
    one_sided_payout,
    pair_amount,
    pool_withdraw_memo,
    symmetric_add_memo,
    withdraw_liquidity_memo,
)


def test_add_memo():
    assert add_liquidity_memo("BTC.BTC") == "+:BTC.BTC"


def test_symmetric_add_memo_pairs_the_other_side():
    # Asset leg references the protocol (CACAO/RUNE) address...
    assert symmetric_add_memo("BTC.BTC", "maya1abc") == "+:BTC.BTC:maya1abc"
    # ...and the protocol leg references the asset-chain address.
    assert symmetric_add_memo("BTC.BTC", "bc1qxyz") == "+:BTC.BTC:bc1qxyz"


def test_symmetric_add_memo_requires_paired_address():
    with pytest.raises(ValueError):
        symmetric_add_memo("BTC.BTC", "")


def test_pair_amount_matches_pool_ratio_cacao_1e10():
    # Real Maya BTC.BTC depths: 30.62764092 BTC (1e8) vs 170977282063952174 cacao
    # (1e10). Adding 1 BTC (1e8) -> ~558k CACAO in 1e10 base units.
    protocol = pair_amount(100_000_000, 3_062_764_092, 170_977_282_063_952_174)
    assert protocol == 100_000_000 * 170_977_282_063_952_174 // 3_062_764_092
    assert 5.5e15 < protocol < 5.6e15  # ~558k CACAO * 1e10


def test_pair_amount_rune_1e8():
    # A RUNE pool side is 1e8; e.g. 10 BTC : 5000 RUNE -> add 1 BTC = 500 RUNE.
    assert pair_amount(100_000_000, 1_000_000_000, 500_000_000_000) == 50_000_000_000


def test_pair_amount_rejects_empty_pool_or_nonpositive():
    with pytest.raises(ValueError):
        pair_amount(100_000_000, 0, 1)
    with pytest.raises(ValueError):
        pair_amount(0, 1, 1)


def test_withdraw_memo_full():
    assert withdraw_liquidity_memo("BTC.BTC", 10000) == "-:BTC.BTC:10000"


def test_withdraw_memo_partial():
    assert withdraw_liquidity_memo("ETH.ETH", 2500) == "-:ETH.ETH:2500"


def test_withdraw_memo_rejects_out_of_range():
    with pytest.raises(ValueError):
        withdraw_liquidity_memo("BTC.BTC", 0)
    with pytest.raises(ValueError):
        withdraw_liquidity_memo("BTC.BTC", 10001)


def test_cacao_pool_memos_match_mayanode():
    # mayanode x/mayachain/memo/memo_cacao_pool.go: "pool+" and
    # "pool-:<basis-points>[:<affiliate>:<affiliate-bps>]".
    assert POOL_DEPOSIT_MEMO == "pool+"
    assert pool_withdraw_memo(10000) == "pool-:10000"
    assert pool_withdraw_memo(2500) == "pool-:2500"


def test_cacao_pool_withdraw_memo_rejects_out_of_range():
    with pytest.raises(ValueError):
        pool_withdraw_memo(0)
    with pytest.raises(ValueError):
        pool_withdraw_memo(10001)


def test_cacao_pool_withdraw_carries_no_coins():
    # MsgCacaoPoolWithdraw.ValidateBasic refuses any non-empty coin: unlike an LP
    # withdraw trigger (dust), the pool withdraw must deposit exactly zero.
    assert POOL_WITHDRAW_AMOUNT == 0


def test_protocol_pools_table():
    from swapsack.liquidity import PROTOCOL_POOLS

    maya, thor = PROTOCOL_POOLS["mayachain"], PROTOCOL_POOLS["thorchain"]
    assert (maya.token, maya.decimals, maya.name) == ("CACAO", 10, "CACAO Pool")
    assert (thor.token, thor.decimals, thor.name) == ("RUNE", 8, "RUNEPool")


def test_withdraw_memo_can_name_the_payout_asset():
    memo = withdraw_liquidity_memo("ETH.USDC-0XA0B8", 100, "MAYA.CACAO")
    assert memo == "-:ETH.USDC-0XA0B8:100:MAYA.CACAO"


def test_one_sided_payout_follows_mayas_formula():
    # calcAsymWithdrawalV1: s*A*(2T^2 - 2Ts + s^2) / T^3
    t, s, a = 1000, 100, 50_000
    share = a * s // t
    assert one_sided_payout(share, a) == s * a * (2 * t * t - 2 * t * s + s * s) // t**3
    # A tiny share loses next to nothing against twice its own side.
    assert one_sided_payout(10, 10**9) == 19


def test_one_sided_payout_rejects_an_empty_pool():
    with pytest.raises(ValueError, match="empty pool"):
        one_sided_payout(1, 0)
