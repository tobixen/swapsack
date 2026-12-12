"""Tests for the Midgard client: an LP member's add/withdraw actions.

The payloads keep the shape of real ``/v2/actions`` answers from THORChain's
and Maya's public Midgards (sampled 2026-12-10), with the addresses, txids and
amounts replaced by synthetic ones.
"""

from datetime import UTC, datetime

import pytest

from conftest import FakeResponse, FakeSession
from swapsack.midgard import (
    DEFAULT_MIDGARDS,
    MIDGARD_PAGE_LIMIT,
    Coin,
    LpAction,
    MidgardClient,
    midgard_client,
    parse_lp_actions,
)

MEMBER = "maya1lpmember0000000000000000000000000000"
ASSET_ADDR = "0x1111111111111111111111111111111111111111"

# A symmetric add: both legs in, each with its own txid; units credited.
MAYA_ADD = {
    "date": "1796127667074382988",
    "height": "19517687",
    "in": [
        {
            "address": MEMBER,
            "coins": [{"amount": "180000000000", "asset": "MAYA.CACAO"}],
            "txID": "AA" * 32,
        },
        {
            "address": ASSET_ADDR,
            "coins": [{"amount": "42644", "asset": "ARB.ETH"}],
            "txID": "BB" * 32,
        },
    ],
    "metadata": {
        "addLiquidity": {
            "affiliateAddress": "",
            "affiliateFee": "0",
            "liquidityUnits": "59487205848",
            "memo": f"+:ARB.ETH:{MEMBER}",
        }
    },
    "out": [],
    "pools": ["ARB.ETH"],
    "status": "success",
    "type": "addLiquidity",
}

# Its full withdraw: a coinless trigger in, both sides out (the asset leg on
# its own chain, later, with an outbound txid); units given back as negative.
MAYA_WITHDRAW = {
    "date": "1796132855641662253",
    "height": "19518588",
    "in": [{"address": MEMBER, "coins": [], "txID": "CC" * 32}],
    "metadata": {
        "withdraw": {
            "asymmetry": "0",
            "basisPoints": "10000",
            "impermanentLossProtection": "0",
            "liquidityUnits": "-59487205848",
            "memo": "-:ARB.ETH:10000",
            "networkFees": [{"amount": "5875", "asset": "ARB.ETH"}],
        }
    },
    "out": [
        {
            "address": MEMBER,
            "coins": [{"amount": "130031799716", "asset": "MAYA.CACAO"}],
            "height": "19518588",
            "txID": "",
        },
        {
            "address": ASSET_ADDR,
            "coins": [{"amount": "63432", "asset": "ARB.ETH"}],
            "height": "19518630",
            "txID": "DD" * 32,
        },
    ],
    "pools": ["ARB.ETH"],
    "status": "success",
    "type": "withdraw",
}


# An earlier add, only on the second page.
OLDER_ADD = {
    **MAYA_ADD,
    "date": "1796000000000000000",
    "height": "19500000",
    "in": [{**MAYA_ADD["in"][0], "txID": "EE" * 32}],
}


def _page(actions, next_token=""):
    return {
        "actions": actions,
        "count": str(len(actions)),
        "meta": {"nextPageToken": next_token, "prevPageToken": ""},
    }


class _JsonResp:
    status_code = 200

    def __init__(self, body):
        self._body = body

    def raise_for_status(self) -> None: ...

    def json(self):
        return self._body


def test_parse_add_liquidity():
    actions, token = parse_lp_actions(_page([MAYA_ADD], "123"))
    assert token == "123"
    (add,) = actions
    assert isinstance(add, LpAction)
    assert add.kind == "add"
    assert add.status == "success"
    assert add.pool == "ARB.ETH"
    assert add.height == 19517687
    assert add.date == datetime(2026, 12, 1, 12, 21, 7, 74382, tzinfo=UTC)
    assert add.units == 59487205848
    assert add.memo == f"+:ARB.ETH:{MEMBER}"
    assert add.basis_points is None
    assert [leg.address for leg in add.inbound] == [MEMBER, ASSET_ADDR]
    assert add.inbound[1].txid == "BB" * 32
    assert add.inbound[0].coins == (Coin("MAYA.CACAO", 180000000000),)
    assert add.outbound == ()
    assert add.amount_in("ARB.ETH") == 42644
    assert add.amount_in("MAYA.CACAO") == 180000000000
    assert add.amount_out("ARB.ETH") == 0


def test_parse_withdraw():
    (wd,), _ = parse_lp_actions(_page([MAYA_WITHDRAW]))
    assert wd.kind == "withdraw"
    assert wd.units == -59487205848  # signed, as Midgard reports it
    assert wd.basis_points == 10000
    assert wd.impermanent_loss_protection == 0
    assert wd.network_fees == (Coin("ARB.ETH", 5875),)
    assert wd.amount_in("MAYA.CACAO") == 0
    assert wd.amount_out("MAYA.CACAO") == 130031799716
    assert wd.amount_out("ARB.ETH") == 63432
    assert wd.outbound[1].height == 19518630
    assert wd.outbound[0].txid == ""


def test_empty_next_token_means_last_page():
    assert parse_lp_actions(_page([], "")) == ([], None)


def test_other_action_types_are_skipped():
    swap = {**MAYA_ADD, "type": "swap", "metadata": {"swap": {}}}
    actions, _ = parse_lp_actions(_page([swap, MAYA_WITHDRAW]))
    assert [a.kind for a in actions] == ["withdraw"]


def test_a_pending_add_keeps_its_status():
    pending = {**MAYA_ADD, "status": "pending"}
    (add,), _ = parse_lp_actions(_page([pending]))
    assert add.status == "pending"


def test_client_asks_for_one_members_lp_actions():
    session = FakeSession(_JsonResp(_page([MAYA_WITHDRAW, MAYA_ADD])))
    client = MidgardClient("https://midgard.example.com")
    client._session = session
    history = client.lp_actions(MEMBER)
    assert session.gets == ["https://midgard.example.com/v2/actions"]
    assert session.kwargs[0]["params"] == {
        "address": MEMBER,
        "type": "addLiquidity,withdraw",
        "limit": MIDGARD_PAGE_LIMIT,
    }
    # Midgard lists newest first; the history reads oldest first.
    assert [a.kind for a in history.actions] == ["add", "withdraw"]
    assert history.address == MEMBER
    assert not history.truncated


def test_client_narrows_to_one_pool():
    session = FakeSession(_JsonResp(_page([])))
    client = MidgardClient("https://midgard.example.com")
    client._session = session
    client.lp_actions(MEMBER, pool="ARB.ETH")
    assert session.kwargs[0]["params"]["asset"] == "ARB.ETH"


def test_client_follows_the_page_token_until_it_runs_out():
    session = FakeSession(
        _JsonResp(_page([MAYA_WITHDRAW], "tok1")),
        _JsonResp(_page([MAYA_ADD], "tok2")),
        _JsonResp(_page([], "")),
    )
    client = MidgardClient("https://midgard.example.com")
    client._session = session
    history = client.lp_actions(MEMBER)
    assert [kw["params"].get("nextPageToken") for kw in session.kwargs] == [
        None,
        "tok1",
        "tok2",
    ]
    assert [a.kind for a in history.actions] == ["add", "withdraw"]


def test_client_stops_on_a_page_that_brings_nothing_new():
    """A Midgard that keeps answering the same page must not be paged forever."""
    same = _JsonResp(_page([MAYA_ADD], "again"))
    session = FakeSession(*[same] * 5)
    client = MidgardClient("https://midgard.example.com")
    client._session = session
    history = client.lp_actions(MEMBER)
    assert len(session.gets) == 2
    assert len(history.actions) == 1
    # Midgard still offered a next page, so the end was never reached.
    assert history.truncated


def test_a_throttled_walk_returns_what_it_has_as_truncated(monkeypatch):
    monkeypatch.setattr("swapsack.net.time.sleep", lambda _s: None)
    throttled = FakeResponse(429)
    session = FakeSession(_JsonResp(_page([MAYA_WITHDRAW], "tok1")), *[throttled] * 9)
    client = MidgardClient("https://midgard.example.com")
    client._session = session
    history = client.lp_actions(MEMBER)
    assert history.truncated
    assert [a.kind for a in history.actions] == ["withdraw"]


@pytest.mark.parametrize("network", ["thorchain", "maya"])
def test_midgard_client_per_network(network):
    client = midgard_client(network)
    assert isinstance(client, MidgardClient)
    assert client.base_url == DEFAULT_MIDGARDS[network]


def test_unknown_network_is_refused():
    with pytest.raises(ValueError, match="no Midgard"):
        midgard_client("chainflip")


def test_overlapping_pages_are_deduplicated():
    session = FakeSession(
        _JsonResp(_page([MAYA_WITHDRAW, MAYA_ADD], "tok1")),
        _JsonResp(_page([MAYA_ADD, OLDER_ADD], "")),
    )
    client = MidgardClient("https://midgard.example.com")
    client._session = session
    history = client.lp_actions(MEMBER)
    assert [a.height for a in history.actions] == [
        int(OLDER_ADD["height"]),
        int(MAYA_ADD["height"]),
        int(MAYA_WITHDRAW["height"]),
    ]
    assert not history.truncated


def test_an_http_error_partway_through_the_walk_raises():
    import niquests

    class _ErrResp:
        status_code = 500
        text = ""
        headers: dict[str, str] = {}

        def raise_for_status(self) -> None:
            raise niquests.exceptions.HTTPError("500")

    session = FakeSession(_JsonResp(_page([MAYA_WITHDRAW], "tok1")), _ErrResp())
    client = MidgardClient("https://midgard.example.com", retries=0)
    client._session = session
    with pytest.raises(niquests.exceptions.HTTPError):
        client.lp_actions(MEMBER)


def test_a_throttle_on_the_first_page_is_an_empty_truncated_history(monkeypatch):
    monkeypatch.setattr("swapsack.net.time.sleep", lambda _s: None)
    session = FakeSession(*[FakeResponse(429)] * 9)
    client = MidgardClient("https://midgard.example.com")
    client._session = session
    history = client.lp_actions(MEMBER)
    assert history.actions == ()
    assert history.truncated


def test_a_one_leg_pending_add_has_zero_units():
    pending = {
        **MAYA_ADD,
        "status": "pending",
        "in": [MAYA_ADD["in"][0]],
        "metadata": {"addLiquidity": {"liquidityUnits": "0", "memo": "+:ARB.ETH"}},
    }
    (add,), _ = parse_lp_actions(_page([pending]))
    assert add.status == "pending"
    assert add.units == 0
    assert add.amount_in("MAYA.CACAO") == 180000000000
    assert add.amount_in("ARB.ETH") == 0


def test_savers_actions_are_marked():
    savers = {**MAYA_ADD, "pools": ["BTC/BTC"]}
    (add,), _ = parse_lp_actions(_page([savers]))
    assert add.is_savers
    (plain,), _ = parse_lp_actions(_page([MAYA_ADD]))
    assert not plain.is_savers


# --- pool depth history ------------------------------------------------------
# Shaped like Maya's ``/v2/history/depths/ARB.ETH?interval=day`` (sampled
# 2026-12-12); the depths are real public pool figures, no member data.

DEPTH_DAY_1 = {
    "assetDepth": "2109584540",
    "assetPrice": "18238.029229282936",
    "assetPriceUSD": "1449.4026962649052",
    "endTime": "1796947200",
    "liquidityUnits": "1766384904013788",
    "luvi": "0.0016126887332539744",
    "membersCount": "40",
    "runeDepth": "3847466450216340",
    "startTime": "1796860800",
    "synthSupply": "485639",
    "synthUnits": "203339598810",
    "units": "1766588243612598",
}
DEPTH_DAY_2 = {
    **DEPTH_DAY_1,
    "assetDepth": "2093378907",
    "runeDepth": "3885422574507659",
    "startTime": "1796947200",
    "endTime": "1797033600",
    "units": "1766589817923476",
}
# THORChain's Midgard has answered negative synth units, so negative total
# units and a NaN luvi, for BTC.BTC (2026-12-12).
DEPTH_NEGATIVE_UNITS = {
    **DEPTH_DAY_1,
    "liquidityUnits": "232320343174483",
    "synthUnits": "-953751142610968",
    "units": "-721430799436485",
    "luvi": "NaN",
}


def _depths(*intervals):
    return {"intervals": list(intervals), "meta": {}}


def test_parse_depth_history():
    from swapsack.midgard import DepthInterval, parse_depth_history

    (day,) = parse_depth_history(_depths(DEPTH_DAY_1))
    assert isinstance(day, DepthInterval)
    assert day.start == datetime(2026, 12, 10, tzinfo=UTC)
    assert day.end == datetime(2026, 12, 11, tzinfo=UTC)
    assert day.asset_depth == 2109584540
    assert day.protocol_depth == 3847466450216340
    assert day.pool_units == 1766588243612598
    # The same value index Midgard calls luvi: sqrt(asset * rune) / units.
    assert day.index == pytest.approx(0.0016126887332539744, rel=1e-9)
    assert day.asset_per_protocol == pytest.approx(2109584540 / 3847466450216340)


def test_negative_total_units_fall_back_to_the_lp_units():
    from swapsack.midgard import parse_depth_history

    (day,) = parse_depth_history(_depths(DEPTH_NEGATIVE_UNITS))
    assert day.pool_units == 232320343174483
    assert day.index is not None and day.index > 0


def test_an_empty_pool_has_no_index():
    from swapsack.midgard import parse_depth_history

    empty = {**DEPTH_DAY_1, "assetDepth": "0"}
    (day,) = parse_depth_history(_depths(empty))
    assert day.index is None


def test_client_asks_for_daily_depths_over_a_span():
    from swapsack.midgard import MIDGARD_HISTORY_LIMIT

    session = FakeSession(_JsonResp(_depths(DEPTH_DAY_1, DEPTH_DAY_2)))
    client = MidgardClient("https://midgard.example.com")
    client._session = session
    since = datetime(2026, 12, 10, tzinfo=UTC)
    until = datetime(2026, 12, 12, tzinfo=UTC)
    depths = client.depth_history("ARB.ETH", since, until)
    assert session.gets == ["https://midgard.example.com/v2/history/depths/ARB.ETH"]
    assert session.kwargs[0]["params"] == {
        "interval": "day",
        "from": int(since.timestamp()),
        "to": int(until.timestamp()),
    }
    assert [d.end for d in depths] == [
        datetime(2026, 12, 11, tzinfo=UTC),
        datetime(2026, 12, 12, tzinfo=UTC),
    ]
    assert MIDGARD_HISTORY_LIMIT == 400


def test_client_pages_a_span_longer_than_midgard_answers_at_once(monkeypatch):
    """Midgard cuts a span at 400 intervals from its start, silently."""
    import swapsack.midgard as midgard

    monkeypatch.setattr(midgard, "MIDGARD_HISTORY_LIMIT", 1)
    session = FakeSession(
        _JsonResp(_depths(DEPTH_DAY_1)), _JsonResp(_depths(DEPTH_DAY_2))
    )
    client = MidgardClient("https://midgard.example.com")
    client._session = session
    since = datetime(2026, 12, 10, tzinfo=UTC)
    until = datetime(2026, 12, 12, tzinfo=UTC)
    depths = client.depth_history("ARB.ETH", since, until)
    assert [kw["params"]["from"] for kw in session.kwargs] == [
        int(since.timestamp()),
        int(DEPTH_DAY_1["endTime"]),
    ]
    assert len(depths) == 2
