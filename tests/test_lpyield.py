"""Tests for the LP yield and P/L report (lpyield.py) and its rendering.

Synthetic pool and member throughout: a Maya ``ARB.ETH`` pool of 1000 ETH
against 10M CACAO (1 CACAO = 0.0001 ETH), 1e12 pool units, so a 1 ETH + 10k
CACAO add is 2 ETH-equivalent and earns 1e9 units (0.1 % of the pool).
"""

from datetime import UTC, datetime, timedelta

import pytest

from swapsack.lpyield import (
    JUMP_THRESHOLD,
    LOSS_THRESHOLD,
    REPRICE_THRESHOLD,
    LpReport,
    closed_positions,
    lp_report,
    member_actions,
)
from swapsack.midgard import Coin, DepthInterval, LpAction, LpLeg
from swapsack.thorchain import LiquidityPosition

POOL = "ARB.ETH"
CACAO = "MAYA.CACAO"
MEMBER = "maya1lpmember0000000000000000000000000000"
OTHER_MEMBER = "maya1otherlpmember00000000000000000000000"
ASSET_ADDR = "0x1111111111111111111111111111111111111111"
OTHER_ADDR = "0x2222222222222222222222222222222222222222"

ETH = 100_000_000  # base units per ETH
CAC = 10_000_000_000  # base units per CACAO
D0 = datetime(2026, 12, 1, tzinfo=UTC)
DAY = timedelta(days=1)

A0 = 1000 * ETH
R0 = 10_000_000 * CAC
U0 = 10**12
UNITS = 10**9


def _day(n: int, a: float = A0, r: float = R0, u: int = U0) -> DepthInterval:
    """Day ``n``'s interval, with the depths it closed at."""
    return DepthInterval(
        start=D0 + n * DAY,
        end=D0 + (n + 1) * DAY,
        asset_depth=int(a),
        protocol_depth=int(r),
        pool_units=u,
    )


def _add(
    when: datetime,
    *,
    eth: int = 1 * ETH,
    cacao: int = 10_000 * CAC,
    units: int = UNITS,
    asset_addr: str = ASSET_ADDR,
    status: str = "success",
    pool: str = POOL,
    memo: str = f"+:{POOL}:{MEMBER}",
) -> LpAction:
    legs = []
    if cacao:
        legs.append(LpLeg(MEMBER, "AA" * 32, (Coin(CACAO, cacao),)))
    if eth:
        legs.append(LpLeg(asset_addr, "BB" * 32, (Coin(POOL, eth),)))
    return LpAction(
        kind="add",
        status=status,
        pool=pool,
        height=1,
        date=when,
        units=units,
        memo=memo,
        inbound=tuple(legs),
        outbound=(),
    )


def _withdraw(when: datetime, *, eth: int, cacao: int, units: int) -> LpAction:
    return LpAction(
        kind="withdraw",
        status="success",
        pool=POOL,
        height=2,
        date=when,
        units=-units,
        memo=f"-:{POOL}:5000",
        inbound=(LpLeg(MEMBER, "CC" * 32, ()),),
        outbound=(
            LpLeg(MEMBER, "", (Coin(CACAO, cacao),)),
            LpLeg(ASSET_ADDR, "DD" * 32, (Coin(POOL, eth),)),
        ),
        basis_points=5000,
    )


def _position(units: int = UNITS, **kw) -> LiquidityPosition:
    fields = {
        "pool": POOL,
        "asset_address": ASSET_ADDR,
        "protocol_address": MEMBER,
        "units": units,
        "asset_redeem_value": 1 * ETH,
        "pending_asset": 0,
        "protocol_redeem_value": 10_000 * CAC,
        **kw,
    }
    return LiquidityPosition(**fields)


def _report(actions, depths, position=None, **kw) -> LpReport:
    return lp_report(
        position or _position(),
        actions,
        depths,
        network="maya",
        member=MEMBER,
        protocol_ratio_now=A0 / R0,
        **kw,
    )


# --- fee yield ---------------------------------------------------------------


def test_fee_yield_is_the_growth_of_the_value_index():
    """0.1 % more of both depths for the same units: the member's 2 ETH
    position earned 0.002 ETH, whatever CACAO did against ETH."""
    report = _report(
        [_add(D0 + DAY / 2)],
        [_day(0), _day(1, A0 * 1.001, R0 * 1.001)],
    )
    assert report.fee_yield == pytest.approx(0.002)
    assert report.events == ()
    assert report.problems == ()


def test_a_price_move_is_not_yield():
    """A swap that moves the price keeps asset x CACAO: no fee, no yield."""
    report = _report(
        [_add(D0 + DAY / 2)],
        [_day(0), _day(1, A0 * 1.1, R0 / 1.1)],
    )
    assert report.fee_yield == pytest.approx(0.0, abs=1e-12)


def test_units_count_only_from_the_day_after_the_add():
    """The pool's growth before the member was in is none of their yield."""
    report = _report(
        [_add(D0 + DAY + DAY / 2)],
        [_day(0), _day(1, A0 * 1.001, R0 * 1.001)],
    )
    assert report.fee_yield == pytest.approx(0.0)


def test_a_pool_wide_loss_is_flagged_and_kept_out_of_the_yield():
    """The 2026-08-18 Maya exploit case: the depths fall with no units
    leaving, which a member's own figures cannot tell from a withdrawal."""
    report = _report(
        [_add(D0 + DAY / 2)],
        [
            _day(0),
            _day(1, A0 * 1.001, R0 * 1.001),
            _day(2, A0 * 1.001 * 0.95, R0 * 1.001 * 0.95),
        ],
    )
    assert report.fee_yield == pytest.approx(0.002)
    (event,) = report.events
    assert event.kind == "loss"
    assert event.date == D0 + 2 * DAY  # the day it happened, not its end
    assert event.change == pytest.approx(-0.05)
    assert event.amount == pytest.approx(-0.1001)


def test_a_sudden_jump_is_flagged_too():
    report = _report(
        [_add(D0 + DAY / 2)],
        [_day(0), _day(1, A0 * 1.05, R0 * 1.05)],
    )
    assert report.fee_yield == pytest.approx(0.0)
    (event,) = report.events
    assert event.kind == "jump"
    assert event.amount == pytest.approx(0.1)


def test_a_repricing_is_flagged_but_costs_no_yield():
    report = _report(
        [_add(D0 + DAY / 2)],
        [_day(0), _day(1, A0 * 1.3, R0 / 1.3)],
    )
    (event,) = report.events
    assert event.kind == "repricing"
    assert event.change == pytest.approx(1.3 * 1.3 - 1)
    assert event.date == D0 + DAY
    assert event.amount is None
    assert report.fee_yield == pytest.approx(0.0, abs=1e-12)


def test_events_before_the_member_was_in_are_not_theirs():
    report = _report(
        [_add(D0 + 2 * DAY + DAY / 2)],
        [_day(0), _day(1, A0 * 0.5, R0 * 0.5), _day(2, A0 * 0.5, R0 * 0.5)],
    )
    assert report.events == ()


def test_the_thresholds_are_sane():
    assert 0 < LOSS_THRESHOLD < JUMP_THRESHOLD < REPRICE_THRESHOLD < 1


def test_a_withdraw_stops_its_units_earning():
    report = _report(
        [
            _add(D0 + DAY / 2),
            _withdraw(
                D0 + DAY + DAY / 2, eth=ETH // 2, cacao=5_000 * CAC, units=UNITS // 2
            ),
        ],
        [
            _day(0),
            _day(1, A0 * 1.001, R0 * 1.001),
            _day(2, A0 * 1.001 * 1.001, R0 * 1.001 * 1.001),
        ],
        position=_position(units=UNITS // 2),
    )
    # Day 1: 1e9 units earn 0.002; day 2: half of them earn 0.001001.
    assert report.fee_yield == pytest.approx(0.002 + 0.001001)


# --- the flows ---------------------------------------------------------------


def test_each_flow_is_valued_in_the_asset_at_its_day_s_pool_rate():
    report = _report(
        [_add(D0 + DAY / 2)],
        [_day(0, A0 * 2, R0)],  # 1 CACAO = 0.0002 ETH that day
    )
    (flow,) = report.flows
    assert flow.kind == "add"
    assert flow.asset == pytest.approx(1.0)
    assert flow.protocol == pytest.approx(10_000.0)
    assert flow.value == pytest.approx(3.0)
    assert report.deposited == pytest.approx(3.0)
    assert report.withdrawn == pytest.approx(0.0)


def test_value_now_folds_the_protocol_side_at_today_s_rate():
    report = _report([_add(D0 + DAY / 2)], [_day(0)])
    assert report.value_now == pytest.approx(2.0)


def test_asset_pnl_compares_now_plus_withdrawn_with_deposited():
    report = _report(
        [
            _add(D0 + DAY / 2),
            _withdraw(
                D0 + DAY + DAY / 2, eth=ETH // 2, cacao=5_000 * CAC, units=UNITS // 2
            ),
        ],
        [_day(0), _day(1)],
        position=_position(
            units=UNITS // 2,
            asset_redeem_value=ETH // 2,
            protocol_redeem_value=5_000 * CAC,
        ),
    )
    assert report.deposited == pytest.approx(2.0)
    assert report.withdrawn == pytest.approx(1.0)
    assert report.value_now == pytest.approx(1.0)
    assert report.asset_pnl == pytest.approx(0.0)


def test_a_pending_add_is_listed_and_counted_as_in():
    report = _report(
        [
            _add(D0 + DAY / 2),
            _add(D0 + DAY + DAY / 2, eth=0, units=0, status="pending"),
        ],
        [_day(0), _day(1)],
        position=_position(pending_protocol=10_000 * CAC),
    )
    assert [f.pending for f in report.flows] == [False, True]
    assert report.deposited == pytest.approx(3.0)
    # The CACAO waiting for its ETH leg is still the member's.
    assert report.value_now == pytest.approx(3.0)


# --- which actions are this position's --------------------------------------


def test_member_actions_keeps_this_positions_pool_and_addresses():
    position = _position()
    mine = _add(D0)
    other_pool = _add(D0, pool="ETH.ETH")
    other_member = _add(D0, asset_addr=OTHER_ADDR)
    assert member_actions([mine, other_pool, other_member], position) == [mine]


def test_an_asset_only_position_is_not_given_a_paired_positions_actions():
    """Midgard lists a symmetric add under its asset address too, but that
    add built the CACAO-keyed position, not the asset-only one."""
    asset_only = _position(protocol_address="", protocol_redeem_value=0)
    symmetric = _add(D0)
    single = _add(D0 + DAY, cacao=0, memo=f"+:{POOL}")
    assert member_actions([symmetric, single], asset_only) == [single]


def _asset_only_withdraw(when: datetime, memo: str = f"-:{POOL}:10000") -> LpAction:
    """A withdraw triggered from, and paid to, the asset address alone."""
    return LpAction(
        kind="withdraw",
        status="success",
        pool=POOL,
        height=2,
        date=when,
        units=-UNITS,
        memo=memo,
        inbound=(LpLeg(ASSET_ADDR, "CC" * 32, ()),),
        outbound=(LpLeg(ASSET_ADDR, "DD" * 32, (Coin(POOL, ETH),)),),
        basis_points=10000,
    )


@pytest.mark.parametrize(
    "memo",
    [
        f"+:{POOL}",
        f"+:{POOL}:",
        f"ADD:{POOL}::ns:0",
        "",
        f"=:{CACAO}:{MEMBER}",  # a swap's memo says nothing of the LP record
    ],
)
def test_a_paired_position_is_not_given_an_asset_only_positions_actions(memo):
    """The network files an add that names no paired address under the asset
    address alone, a record of its own beside the CACAO-keyed one."""
    symmetric = _add(D0)
    single = _add(D0 + DAY, cacao=0, memo=memo)
    out = _asset_only_withdraw(D0 + 2 * DAY)
    assert member_actions([symmetric, single, out], _position()) == [symmetric]
    asset_only = _position(protocol_address="", protocol_redeem_value=0)
    assert member_actions([symmetric, single, out], asset_only) == [single, out]


@pytest.mark.parametrize(
    "action",
    [
        # The asset leg of a symmetric add, its CACAO leg still to come.
        _add(D0, cacao=0, units=0, status="pending"),
        # Only a symmetric add is ever pending, whatever Midgard says of its memo.
        _add(D0, cacao=0, units=0, status="pending", memo=""),
        # A withdraw from the asset side that names the pair address.
        _asset_only_withdraw(D0, memo=f"-:{POOL}:10000:{POOL}:{MEMBER}"),
    ],
)
def test_an_asset_side_action_naming_its_pair_is_the_paired_positions(action):
    assert member_actions([action], _position()) == [action]
    asset_only = _position(protocol_address="", protocol_redeem_value=0)
    assert member_actions([action], asset_only) == []


@pytest.mark.parametrize(
    "action",
    [
        _add(D0, cacao=0, units=0, status="pending", memo=f"+:{POOL}:{OTHER_MEMBER}"),
        _asset_only_withdraw(D0, memo=f"-:{POOL}:10000:{POOL}:{OTHER_MEMBER}"),
    ],
)
def test_an_action_naming_another_pair_address_is_not_this_positions(action):
    """One asset address can be half of two symmetric positions in a pool."""
    assert member_actions([action], _position()) == []
    other = _position(protocol_address=OTHER_MEMBER)
    assert member_actions([action], other) == [action]
    asset_only = _position(protocol_address="", protocol_redeem_value=0)
    assert member_actions([action], asset_only) == []


@pytest.mark.parametrize("pair", [MEMBER.upper(), "somename"])
def test_a_pair_in_another_case_or_by_name_is_still_the_paired_positions(pair):
    """Bech32 may be all upper case; a THORName/MAYAName cannot be compared."""
    out = _asset_only_withdraw(D0, memo=f"-:{POOL}:10000:{POOL}:{pair}")
    assert member_actions([out], _position()) == [out]


def test_evm_addresses_match_whatever_their_case():
    mixed = "0xAbCdEf0000000000000000000000000000000001"
    position = _position(asset_address=mixed)
    action = _add(D0, asset_addr=mixed.lower())
    assert member_actions([action], position) == [action]


def test_savers_actions_are_not_lp_actions():
    savers = _add(D0, pool="ARB.ETH/ETH")
    assert member_actions([savers], _position()) == []


# --- what makes the report incomplete ---------------------------------------


def test_units_that_do_not_reconcile_withhold_yield_and_pnl():
    report = _report(
        [_add(D0 + DAY / 2)],
        [_day(0), _day(1, A0 * 1.001, R0 * 1.001)],
        position=_position(units=2 * UNITS),
        prices={D0 + DAY / 2: 1000.0},
        price_now=1000.0,
    )
    assert report.fee_yield is None
    assert report.pnl is None
    assert report.asset_pnl is None
    assert any("units" in p for p in report.problems)


def test_a_truncated_history_withholds_yield_and_pnl():
    report = _report(
        [_add(D0 + DAY / 2)],
        [_day(0)],
        truncated=True,
        prices={D0 + DAY / 2: 1000.0},
        price_now=1000.0,
    )
    assert report.fee_yield is None
    assert report.pnl is None
    assert any("incomplete" in p for p in report.problems)


def test_no_history_at_all_is_said():
    report = _report([], [])
    assert report.flows == ()
    assert report.fee_yield is None
    assert report.problems


# --- the fiat P/L ------------------------------------------------------------


def test_pnl_values_each_flow_at_its_own_day_s_price():
    report = _report(
        [
            _add(D0 + DAY / 2),
            _withdraw(
                D0 + DAY + DAY / 2, eth=ETH // 2, cacao=5_000 * CAC, units=UNITS // 2
            ),
        ],
        [_day(0), _day(1)],
        position=_position(
            units=UNITS // 2,
            asset_redeem_value=ETH // 2,
            protocol_redeem_value=5_000 * CAC,
        ),
        prices={D0 + DAY / 2: 1000.0, D0 + DAY + DAY / 2: 1200.0},
        price_now=1500.0,
    )
    assert [f.fiat for f in report.flows] == [
        pytest.approx(2000.0),
        pytest.approx(1200.0),
    ]
    assert report.fiat_deposited == pytest.approx(2000.0)
    assert report.fiat_withdrawn == pytest.approx(1200.0)
    assert report.fiat_now == pytest.approx(1500.0)
    assert report.pnl == pytest.approx(700.0)


def test_an_unpriced_deposit_leaves_no_pnl_rather_than_a_guess():
    """Older than the keyless year, or a throttled window: that flow has no
    price, so the P/L is not stated — never a nearest-available price."""
    report = _report(
        [_add(D0 + DAY / 2)],
        [_day(0)],
        prices={D0 + 5 * DAY: 1000.0},
        price_now=1000.0,
        unpriced_reason="price request limit (5) reached",
    )
    assert report.flows[0].fiat is None
    assert report.pnl is None
    assert any(
        "no price for 2026-12-01" in p and "limit (5)" in p for p in report.problems
    )


def test_no_price_check_means_no_fiat_and_no_complaint():
    report = _report([_add(D0 + DAY / 2)], [_day(0)])
    assert report.pnl is None
    assert report.fiat_now is None
    assert report.problems == ()


def test_no_depth_for_a_two_sided_flow_leaves_it_unvalued():
    report = _report([_add(D0 + DAY / 2)], [])
    assert report.flows[0].value is None
    assert report.deposited is None
    assert report.problems


def test_a_one_sided_flow_needs_no_pool_rate():
    report = _report(
        [_add(D0 + DAY / 2, cacao=0)],
        [],
        position=_position(protocol_address="", protocol_redeem_value=0),
    )
    assert report.flows[0].value == pytest.approx(1.0)


# --- rendering ---------------------------------------------------------------


def test_render_lp_report():
    from swapsack.pricefeed import UNITS as PRICE_UNITS
    from swapsack.report import render_lp_report

    report = _report(
        [_add(D0 + DAY / 2)],
        [
            _day(0),
            _day(1, A0 * 1.001, R0 * 1.001),
            _day(2, A0 * 1.001 * 0.95, R0 * 1.001 * 0.95),
        ],
        prices={D0 + DAY / 2: 1000.0},
        price_now=1100.0,
    )
    text = "\n".join(render_lp_report(report, PRICE_UNITS["EUR"]))
    assert "maya ARB.ETH" in text
    # Two positions in one pool must not print the same label.
    assert "maya1lpm…0000" in text
    assert "since 2026-12-01" in text
    assert "add" in text and "€2000.00" in text
    assert "fee yield" in text and "+0.00200000 ETH" in text
    assert "pool-wide loss" in text and "-5.00%" in text
    assert "P/L" in text and "+€200.00" in text


def test_render_says_why_a_figure_is_missing():
    from swapsack.report import render_lp_report

    report = _report([_add(D0 + DAY / 2)], [_day(0)], truncated=True)
    text = "\n".join(render_lp_report(report, None))
    assert "fee yield" in text and "n/a" in text
    assert "incomplete" in text
    assert "€" not in text


# --- fully withdrawn positions -----------------------------------------------


def _round_trip(start: datetime = D0 + DAY / 2, days: int = 2) -> list[LpAction]:
    """An add and, ``days`` later, the withdraw of all its units."""
    return [
        _add(start),
        _withdraw(
            start + days * DAY, eth=ETH + ETH // 100, cacao=10_100 * CAC, units=UNITS
        ),
    ]


def test_a_pool_whose_units_net_to_zero_is_a_closed_position():
    round_trip = _round_trip()
    still_open = _add(D0, pool="ETH.ETH")
    assert closed_positions([*round_trip, still_open]) == {POOL: round_trip}


def test_a_partial_withdraw_does_not_close_a_position():
    partial = [
        _add(D0),
        _withdraw(D0 + DAY, eth=ETH // 2, cacao=5_000 * CAC, units=UNITS // 2),
    ]
    assert closed_positions(partial) == {}


def test_closed_positions_ignore_savers_and_duplicates():
    """The same action comes back from both of its addresses' walks."""
    round_trip = _round_trip()
    savers = [_add(D0, pool="ARB.ETH/ETH")]
    assert closed_positions([*round_trip, *round_trip, *savers]) == {POOL: round_trip}


def test_closed_positions_come_oldest_first():
    first, second = _round_trip()
    assert closed_positions([second, first]) == {POOL: [first, second]}


def _closed(actions, depths, **kw) -> LpReport:
    return lp_report(
        None,
        actions,
        depths,
        network="maya",
        member=MEMBER,
        protocol_ratio_now=None,
        **kw,
    )


def test_a_closed_position_is_worth_nothing_now_and_its_pnl_is_realised():
    """1 ETH + 10k CACAO in, 1.01 ETH + 10.1k CACAO out at an unchanged pool
    rate: +0.02 ETH, and in euro each leg at its own day's price."""
    actions = _round_trip()
    report = _closed(
        actions,
        [_day(0), _day(1), _day(2)],
        prices={actions[0].date: 1000.0, actions[1].date: 1500.0},
    )
    assert report.closed
    assert report.pool == POOL
    assert report.until == actions[1].date
    assert report.value_now == 0.0
    assert report.deposited == pytest.approx(2.0)
    assert report.withdrawn == pytest.approx(2.02)
    assert report.asset_pnl == pytest.approx(0.02)
    # No price now is needed for a position that is no longer there.
    assert report.fiat_now == 0.0
    assert report.pnl == pytest.approx(2.02 * 1500 - 2.0 * 1000)
    assert report.problems == ()


def test_a_closed_position_s_fee_yield_covers_the_held_days_only():
    """Growth while units were held counts; growth after the withdraw does
    not."""
    actions = _round_trip(days=1)
    report = _closed(
        actions,
        [
            _day(0),
            _day(1, A0 * 1.001, R0 * 1.001),
            _day(2, A0 * 1.001 * 1.001, R0 * 1.001 * 1.001),
            _day(3, A0 * 1.001**3, R0 * 1.001**3),
        ],
    )
    # Added on day 0, withdrawn on day 1: day 1 (the withdraw's day) earns
    # 0.002, days 2 and 3 grow the pool after the units left.
    assert report.fee_yield == pytest.approx(0.002)


def test_render_a_closed_position():
    from swapsack.pricefeed import UNITS as PRICE_UNITS
    from swapsack.report import render_lp_report

    actions = _round_trip()
    report = _closed(
        actions,
        [_day(0), _day(1), _day(2)],
        prices={actions[0].date: 1000.0, actions[1].date: 1000.0},
    )
    text = "\n".join(render_lp_report(report, PRICE_UNITS["EUR"]))
    assert "2026-12-01 to 2026-12-03, closed" in text
    assert "withdraw" in text
    assert "now        closed" in text
    assert "P/L        +€20.00 realised" in text


def test_a_pending_action_leaves_a_closed_position_s_pnl_unstated():
    """An add still waiting for its other leg after the full withdraw is not
    money lost: the position is not settled, so its P/L reads n/a with the
    reason rather than counting the add as an unreturned deposit."""
    actions = [
        *_round_trip(),
        _add(D0 + 3 * DAY, eth=0, units=0, status="pending"),
    ]
    report = _closed(
        actions,
        [_day(0), _day(1), _day(2), _day(3)],
        prices={a.date: 1000.0 for a in actions},
    )
    assert report.asset_pnl is None and report.pnl is None
    assert any("pending add" in p for p in report.problems)
    # The span held ends with the withdraw, not with the unsettled add.
    assert report.until == actions[1].date
