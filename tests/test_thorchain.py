"""Tests for the THORChain REST client's parsing logic.

Fixtures are trimmed real responses captured from the live API; see README.
"""

import json

import niquests
import pytest

from conftest import FakeSession
from swapsack.net import HostUnreachable
from swapsack.report import lp_row
from swapsack.thorchain import (
    ThorchainClient,
    ThorchainError,
    TradingHalted,
    normalize_txid,
    parse_inbound_addresses,
    parse_last_height,
    parse_liquidity_provider,
    parse_pool_depth,
    parse_pool_provider,
    parse_quote,
)

BTC_TO_ETH_QUOTE = {
    "inbound_address": "bc1qct4mxayrdy96d4py20l4u02mu06r667f42p9fp",
    "memo": "=:ETH.ETH:0x1111111111111111111111111111111111111111:6700000",
    "fees": {
        "asset": "ETH.ETH",
        "affiliate": "0",
        "outbound": "15820",
        "liquidity": "13590",
        "total": "29410",
        "slippage_bps": 19,
        "total_bps": 43,
    },
    "expiry": 1782589433,
    "dust_threshold": "1000",
    "recommended_min_amount_in": "7761",
    "recommended_gas_rate": "4",
    "gas_rate_units": "satsperbyte",
    "expected_amount_out": "6768430",
    "max_streaming_quantity": 1,
    "streaming_swap_blocks": 1,
    "total_swap_seconds": 606,
}

ETH_TO_TRX_QUOTE = {  # EVM source chains carry a router contract address
    "inbound_address": "0x85034887f6656d610c38ef1710208495791fb146",
    "router": "0xD37BbE5744D730a1d98d8DC97c42F0Ca46aD7146",
    "memo": "=:TRON.TRX:TXxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx",
    "fees": {
        "asset": "TRON.TRX",
        "affiliate": "0",
        "outbound": "151819000",
        "liquidity": "25451600",
        "total": "177270600",
        "slippage_bps": 20,
        "total_bps": 137,
    },
    "expiry": 1782589475,
    "dust_threshold": "1000",
    "recommended_min_amount_in": "98391",
    "recommended_gas_rate": "15",
    "gas_rate_units": "gwei",
    "expected_amount_out": "12546254700",
    "max_streaming_quantity": 1,
    "streaming_swap_blocks": 1,
    "total_swap_seconds": 30,
}

INBOUND_ADDRESSES = [
    {
        "chain": "BTC",
        "gas_rate": "3",
        "gas_rate_units": "satsperbyte",
        "outbound_fee": "1058",
        "dust_threshold": "1000",
        "halted": False,
        "global_trading_paused": False,
        "chain_trading_paused": False,
    },
    {
        "chain": "ETH",
        "gas_rate": "15",
        "gas_rate_units": "gwei",
        "outbound_fee": "15821",
        "dust_threshold": "1000",
        "halted": False,
        "global_trading_paused": False,
        "chain_trading_paused": False,
    },
    {
        "chain": "TRON",
        "gas_rate": "25387800",
        "gas_rate_units": "sun",
        "outbound_fee": "151819000",
        "dust_threshold": "10000000",
        "halted": True,
        "global_trading_paused": False,
        "chain_trading_paused": False,
        "chain_lp_actions_paused": True,
    },
]


def test_parse_quote_btc_to_eth():
    q = parse_quote(BTC_TO_ETH_QUOTE)
    assert q.inbound_address == "bc1qct4mxayrdy96d4py20l4u02mu06r667f42p9fp"
    assert q.expected_amount_out == 6768430
    assert q.recommended_min_amount_in == 7761
    assert q.memo.startswith("=:ETH.ETH:")
    assert q.fees.total == 29410
    assert q.fees.total_bps == 43
    assert q.fees.slippage_bps == 19
    assert q.dust_threshold == 1000
    assert q.router is None


def test_swapfees_breakdown_itemises_slip_outbound_total():
    q = parse_quote(BTC_TO_ETH_QUOTE)
    lines = q.fees.breakdown("ETH")
    body = "\n".join(lines)
    # slip == liquidity fee, shown with its bps; outbound is the flat dest fee;
    # total carries the total_bps. No affiliate line when affiliate is 0.
    assert f"{q.fees.liquidity / 10**8:.8f} ETH" in body
    assert f"({q.fees.slippage_bps} bps)" in body
    assert f"{q.fees.outbound / 10**8:.8f} ETH" in body
    assert f"({q.fees.total_bps} bps of input)" in body
    assert not any("affiliate" in ln for ln in lines)


def test_swapfees_breakdown_shows_affiliate_when_nonzero():
    from swapsack.thorchain import SwapFees

    fees = SwapFees(
        asset="ETH.ETH",
        outbound=15442,
        affiliate=5000,
        liquidity=767328,
        total=787770,
        slippage_bps=20,
        total_bps=21,
    )
    assert any("affiliate" in ln for ln in fees.breakdown("ETH"))


def test_asset_unit_defaults_to_1e8_but_cacao_is_1e10():
    from swapsack.thorchain import THORCHAIN_UNIT, asset_unit

    assert asset_unit("BTC.BTC") == THORCHAIN_UNIT == 10**8
    assert asset_unit("ZEC.ZEC") == 10**8
    # Maya's native CACAO is the one asset that deviates: 10 decimals.
    assert asset_unit("MAYA.CACAO") == 10**10


def test_swapfees_breakdown_scales_cacao_by_1e10():
    from swapsack.thorchain import SwapFees

    # 4578.75867893 CACAO liquidity fee == 45787586789300 in 1e10 base units.
    fees = SwapFees(
        asset="MAYA.CACAO",
        outbound=0,
        affiliate=0,
        liquidity=45_787_586_789_300,
        total=45_787_586_789_300,
        slippage_bps=16,
        total_bps=16,
    )
    body = "\n".join(fees.breakdown("CACAO"))
    # Must divide by 1e10, not 1e8 (which would print 4_578_758.68 CACAO).
    assert "4578.75867893 CACAO" in body
    assert "4578758.6" not in body


def test_parse_quote_evm_source_has_router():
    q = parse_quote(ETH_TO_TRX_QUOTE)
    assert q.router == "0xD37BbE5744D730a1d98d8DC97c42F0Ca46aD7146"


def test_parse_quote_without_memo():
    payload = dict(BTC_TO_ETH_QUOTE)
    del payload["memo"]
    assert parse_quote(payload).memo is None


def test_parse_quote_error_raises():
    with pytest.raises(ThorchainError):
        parse_quote({"error": "swap too small; recommended minimum: 7761"})


def test_parse_inbound_addresses():
    chains = parse_inbound_addresses(INBOUND_ADDRESSES)
    assert chains["BTC"].gas_rate == 3
    assert chains["BTC"].outbound_fee == 1058
    assert chains["BTC"].tradable is True
    assert chains["TRON"].tradable is False  # halted
    assert chains["TRON"].lp_actions_paused is True


def test_parse_inbound_addresses_tells_an_absent_lp_flag_from_false():
    # Maya does not report chain_lp_actions_paused: None, not "running".
    chains = parse_inbound_addresses(
        [{"chain": "ZEC"}, {"chain": "BTC", "chain_lp_actions_paused": False}]
    )
    assert chains["ZEC"].lp_actions_paused is None
    assert chains["BTC"].lp_actions_paused is False


def test_parse_inbound_addresses_tolerates_missing_optional_fields():
    # A partial/degraded thornode entry (missing gas_rate, dust_threshold, …)
    # must not raise KeyError mid-swap-prep — it degrades to defaults, and the
    # halt/pause flags still gate tradability.
    chains = parse_inbound_addresses([{"chain": "BTC", "halted": True}])
    assert chains["BTC"].gas_rate == 0
    assert chains["BTC"].gas_rate_units == ""
    assert chains["BTC"].outbound_fee == 0
    assert chains["BTC"].dust_threshold == 0
    assert chains["BTC"].tradable is False


def test_quote_swap_default_tolerance_matches_protocol():
    # The client's default must equal the ThorchainLike protocol default, so the
    # backend selected on the default tolerance is the same one prepare_swap
    # re-quotes against.
    import inspect

    from swapsack.swap import DEFAULT_TOLERANCE_BPS

    default = (
        inspect.signature(ThorchainClient.quote_swap)
        .parameters["tolerance_bps"]
        .default
    )
    assert default == DEFAULT_TOLERANCE_BPS


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # EVM hashes are quoted 0x-prefixed (explorers, our broadcast output),
        # but thornode/mayanode index them without the prefix.
        ("0x3a8927cc190f91d9", "3a8927cc190f91d9"),
        ("0X3A8927CC190F91D9", "3A8927CC190F91D9"),
        # already in the indexed form -> untouched.
        ("3a8927cc190f91d9", "3a8927cc190f91d9"),
        # UTXO/Cosmos txids have no 0x prefix -> no-op (no regression).
        ("ABCDEF0123456789CABBAGE", "ABCDEF0123456789CABBAGE"),
    ],
)
def test_normalize_txid_strips_evm_prefix(raw, expected):
    assert normalize_txid(raw) == expected


def test_tx_status_queries_without_0x_prefix(monkeypatch):
    """Regression: a 0x-prefixed hash must not be sent verbatim, or Maya/THOR
    return an empty 'never observed' status for an already-confirmed inbound."""
    client = ThorchainClient("https://node.example", path_prefix="mayachain")

    class _Resp:
        def raise_for_status(self) -> None: ...

        def json(self) -> dict[str, object]:
            return {"ok": True}

    session = FakeSession(_Resp())
    client._session = session
    client.tx_status("0x3a8927cc190f91d9")
    assert session.gets == ["https://node.example/mayachain/tx/status/3a8927cc190f91d9"]


class _NativeResp:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)

    def json(self) -> dict[str, object]:
        return self._payload


def test_native_tx_returns_the_block_result():
    # A MsgDeposit that failed in its block is never "observed", so tx/status
    # cannot tell it from a hash nobody knows; the cosmos tx query can.
    client = ThorchainClient("https://node.example", path_prefix="thorchain")
    result = {"height": "28899638", "code": 99, "raw_log": "paused LP actions"}
    client._session = session = FakeSession(_NativeResp(200, {"tx_response": result}))
    assert client.native_tx("0xabcd") == result
    assert session.gets == ["https://node.example/cosmos/tx/v1beta1/txs/ABCD"]


def test_native_tx_is_none_for_a_hash_the_chain_does_not_have():
    client = ThorchainClient("https://node.example", path_prefix="mayachain")
    client._session = FakeSession(_NativeResp(404, {"code": 5, "message": "not found"}))
    assert client.native_tx("ab" * 32) is None


def test_native_tx_refuses_a_body_that_is_not_an_object():
    client = ThorchainClient("https://node.example", path_prefix="thorchain")
    client._session = FakeSession(_NativeResp(200, ["not", "an", "object"]))
    with pytest.raises(ValueError):
        client.native_tx("ab" * 32)


# --- trading halts -------------------------------------------------------------
#
# On 2026-11-28 THORChain set HALTBTCTRADING and every BTC quote answered HTTP
# 500 {"code":3, "message":"failed to simulate swap: failed to simulate
# handler: trading is halted, can't process swap: invalid request"} — a
# grpc-gateway envelope, with no "error" key.

HALTED_BODY = {
    "code": 3,
    "message": "failed to simulate swap: failed to simulate handler: "
    "trading is halted, can't process swap: invalid request",
    "details": [],
}


class _ErrorResp:
    status_code = 500
    text = json.dumps(HALTED_BODY)

    def json(self) -> dict[str, object]:
        return HALTED_BODY


def test_a_halted_quote_raises_trading_halted():
    client = ThorchainClient("https://node.example.com")
    client._session = FakeSession(_ErrorResp())
    with pytest.raises(TradingHalted) as exc:
        client.quote_swap("BTC.BTC", "ETH.ETH", 10_000_000)
    # The grpc-gateway envelope's own message, not the JSON around it: this
    # is what a user reads when a swap is aborted.
    assert str(exc.value) == HALTED_BODY["message"]


# CashTokens CHIP vectors: a P2SH address with a 32-byte hash, and a 20-byte one.
_P2SH32 = "bitcoincash:pvqqqqqqqqqqqqqqqqqqqqqqzg69v7ysqqqqqqqqqqqqqqqqqqqqqpkp7fqn0"
_P2SH20 = "bitcoincash:ppawqn2h74a4t50phuza84kdp3794pq3ccvm92p8sh"


class _NodeAsked(Exception):
    """The request got as far as the node."""


def _client_that_must_not_be_asked(monkeypatch, **kwargs) -> ThorchainClient:
    def asked(*_args, **_kwargs):
        raise _NodeAsked

    client = ThorchainClient(**kwargs)
    monkeypatch.setattr(client, "_get_with_fallback", asked)
    return client


@pytest.mark.parametrize("dest", [_P2SH32, _P2SH32.split(":", 1)[1]])
def test_thorchain_refuses_a_32_byte_bch_destination(monkeypatch, dest):
    client = _client_that_must_not_be_asked(monkeypatch)
    with pytest.raises(ThorchainError, match="32-byte") as excinfo:
        client.quote_swap("ETH.ETH", "BCH.BCH", 10_000_000, dest)
    assert dest in str(excinfo.value)


@pytest.mark.parametrize(
    "dest",
    [
        _P2SH20,
        _P2SH20.split(":", 1)[1],
        "1BpEi6DfDAUFd7GtittLSdBeYJvcoaVggu",  # legacy base58
        None,
    ],
)
def test_thorchain_is_asked_about_other_bch_destinations(monkeypatch, dest):
    client = _client_that_must_not_be_asked(monkeypatch)
    with pytest.raises(_NodeAsked):
        client.quote_swap("ETH.ETH", "BCH.BCH", 10_000_000, dest)


@pytest.mark.parametrize(
    ("dest", "sent"),
    [
        (_P2SH20, _P2SH20.split(":", 1)[1]),
        (_P2SH20.split(":", 1)[1], _P2SH20.split(":", 1)[1]),
        ("1BpEi6DfDAUFd7GtittLSdBeYJvcoaVggu", "1BpEi6DfDAUFd7GtittLSdBeYJvcoaVggu"),
    ],
)
def test_thorchain_gets_a_bch_destination_without_its_prefix(monkeypatch, dest, sent):
    # The node splits the memo at every colon, the prefix's own included.
    asked = {}

    def ask(_path, *, params, **_kwargs):
        asked.update(params)
        raise _NodeAsked

    client = ThorchainClient()
    monkeypatch.setattr(client, "_get_with_fallback", ask)
    with pytest.raises(_NodeAsked):
        client.quote_swap("ETH.ETH", "BCH.BCH", 10_000_000, dest)
    assert asked["destination"] == sent


def test_only_thorchain_refuses_a_32_byte_bch_destination(monkeypatch):
    # The limit is THORChain's decoder, not the address: another network
    # answers for itself.
    client = _client_that_must_not_be_asked(monkeypatch, path_prefix="mayachain")
    with pytest.raises(_NodeAsked):
        client.quote_swap("ETH.ETH", "BCH.BCH", 10_000_000, _P2SH32)


def test_trading_halted_is_still_a_thorchain_error():
    # swap.py and the backend fallback catch ThorchainError; a halt must keep
    # reaching them.
    assert issubclass(TradingHalted, ThorchainError)


def test_a_halt_in_the_error_field_is_recognised_too():
    with pytest.raises(TradingHalted):
        parse_quote({"error": "trading is halted, can't process swap"})


def test_other_quote_errors_are_not_called_a_halt():
    with pytest.raises(ThorchainError) as exc:
        parse_quote({"error": "swap too small; recommended minimum: 7761"})
    assert not isinstance(exc.value, TradingHalted)


# --- liquidity-provider parsing (for the `balance` LP report) ----------------
# Trimmed real responses from /thorchain (and /mayachain) pool/.../
# liquidity_provider/<addr>. An address with no position answers HTTP 200 with
# units "0" (not a 404), so "no position" is detected by nothing being
# redeemable, not by an error.

THOR_LP = {  # single-sided asset add that has accrued a RUNE side over time
    "asset": "BTC.BTC",
    "asset_address": "bc1qprovider",
    "units": "775667659",
    "pending_asset": "0",
    "pending_rune": "0",
    "asset_deposit_value": "180000",
    "rune_deposit_value": "0",
    "asset_redeem_value": "190000",
    "rune_redeem_value": "5000000",
}

MAYA_LP = {  # Maya names the protocol side cacao_*; this one is symmetric
    "asset": "BTC.BTC",
    "asset_address": "bc1qprovider",
    "units": "2391734936428",
    "pending_asset": "0",
    "pending_cacao": "0",
    "asset_deposit_value": "63200",
    "cacao_deposit_value": "3727448215686",
    "asset_redeem_value": "63040",
    "cacao_redeem_value": "3736696648698",
}

EMPTY_LP = {  # an address that never provided: 200 OK, everything zero
    "asset": "BTC.BTC",
    "asset_address": "bc1qnope",
    "units": "0",
    "pending_asset": "0",
    "asset_redeem_value": "0",
    "rune_redeem_value": "0",
}


def test_parse_liquidity_provider_thorchain():
    pos = parse_liquidity_provider(THOR_LP)
    assert pos is not None
    assert pos.pool == "BTC.BTC"
    assert pos.asset_address == "bc1qprovider"
    assert pos.asset_redeem_value == 190000
    assert pos.asset_deposit_value == 180000  # what was provided (cost basis)
    assert pos.pending_asset == 0
    assert pos.protocol_redeem_value == 5000000  # rune side


def test_parse_liquidity_provider_maya_uses_cacao_field():
    pos = parse_liquidity_provider(MAYA_LP)
    assert pos is not None
    assert pos.asset_redeem_value == 63040
    assert pos.protocol_redeem_value == 3736696648698  # from cacao_redeem_value
    assert pos.protocol_deposit_value == 3727448215686  # from cacao_deposit_value


def test_parse_liquidity_provider_keeps_the_protocol_address():
    """The protocol keys a paired position by its RUNE/CACAO address: the LP
    report needs it to fetch that position's history, and only it."""
    thor = parse_liquidity_provider({**THOR_LP, "rune_address": "thor1member"})
    maya = parse_liquidity_provider({**MAYA_LP, "cacao_address": "maya1member"})
    assert thor is not None and thor.protocol_address == "thor1member"
    assert maya is not None and maya.protocol_address == "maya1member"
    # Absent, or null as Maya answers for an asset-only position: empty.
    nulled = parse_liquidity_provider({**MAYA_LP, "cacao_address": None})
    assert nulled is not None and nulled.protocol_address == ""


def test_liquidity_position_row_deposit_is_asset_equiv_not_raw_cacao():
    # The protocol-side deposit (cacao) must never surface as a raw "+ N CACAO"
    # the user can't add to ETH; it's converted to asset and folded in. With
    # price 2e-8: deposited = 63200 + 3727448215686*2e-8 = 137748.96 -> 0.00137749.
    row = lp_row(
        parse_liquidity_provider(MAYA_LP),
        source="maya",
        protocol="CACAO",
        protocol_price_in_asset=2e-8,
    )
    assert "deposited ~0.00137749" in row.note
    assert row.note.count("CACAO") == 1  # only as the in-asset breakdown
    assert "via CACAO" in row.note


def test_parse_liquidity_provider_no_position_is_none():
    assert parse_liquidity_provider(EMPTY_LP) is None


def test_parse_liquidity_provider_error_is_none():
    assert parse_liquidity_provider({"error": "pool does not exist"}) is None


def test_parse_liquidity_provider_dead_units_is_none():
    # Withdrawn position can linger with units but nothing redeemable -> skip it.
    payload = {**EMPTY_LP, "units": "123"}
    assert parse_liquidity_provider(payload) is None


def test_parse_liquidity_provider_pending_only_is_reported():
    payload = {**EMPTY_LP, "pending_asset": "12345"}
    pos = parse_liquidity_provider(payload)
    assert pos is not None
    assert pos.pending_asset == 12345


def test_liquidity_position_row_without_price_flags_uncounted_side():
    # No pool price available -> fall back to asset side only, but say so rather
    # than silently dropping the protocol side.
    row = lp_row(parse_liquidity_provider(THOR_LP), source="thorchain")
    assert row.label.strip() == "+LP thorchain BTC.BTC"
    assert row.amount == pytest.approx(0.0019)  # asset_redeem_value / 1e8
    assert "RUNE" in row.note and "not counted" in row.note
    assert not row.approx  # nothing was estimated into it


def test_liquidity_position_row_with_price_totals_both_sides():
    # protocol_price_in_asset = asset per 1 protocol unit. The RUNE side
    # (5_000_000) is worth 5_000_000 * 0.01 = 50_000 -> total 240_000 (0.0024).
    # The CACAO/RUNE side is converted to asset *before* summing, so the total
    # is a single clean asset figure (you can't add raw RUNE to BTC).
    row = lp_row(
        parse_liquidity_provider(THOR_LP),
        source="thorchain",
        protocol_price_in_asset=0.01,
    )
    assert row.amount == pytest.approx(0.0024)  # asset + RUNE side, in BTC
    assert row.approx  # …half of which is a repricing, so it says so
    assert "0.00050000 via RUNE" in row.note  # RUNE side valued in BTC
    assert "not counted" not in row.note  # it IS counted now
    # cost basis as one asset-equiv figure (asset_deposit 180000, no rune leg)
    assert "deposited ~0.00180000" in row.note


def test_liquidity_position_row_maya_labels_cacao_and_pending():
    payload = {**MAYA_LP, "pending_asset": "1000000"}
    row = lp_row(parse_liquidity_provider(payload), source="maya", protocol="CACAO")
    assert row.label.strip() == "+LP maya BTC.BTC"
    assert "0.01000000 pending" in row.note
    assert "CACAO" in row.note


def test_liquidity_provider_client_builds_url(monkeypatch):
    client = ThorchainClient("https://node.example", path_prefix="mayachain")

    class _Resp:
        status_code = 200

        def raise_for_status(self) -> None: ...

        def json(self) -> dict[str, object]:
            return EMPTY_LP

    session = FakeSession(_Resp())
    client._session = session
    assert client.liquidity_provider("BTC.BTC", "bc1qnope") is None
    assert session.gets == [
        "https://node.example/mayachain/pool/BTC.BTC/liquidity_provider/bc1qnope"
    ]


class _MimirResp:
    def raise_for_status(self) -> None: ...

    def json(self) -> dict[str, object]:
        return {"PAUSELP": 0}


def test_falls_back_to_next_node_on_connection_error(monkeypatch):
    """Regression: thornode.thorchain.network going dark (DNS outage, 2026-07)
    must not take the client down with it when a second node is configured."""
    client = ThorchainClient(("https://dead.example", "https://alive.example"))
    outage = niquests.exceptions.ConnectionError("simulated outage")
    session = FakeSession(outage, _MimirResp(), _MimirResp())
    client._session = session
    assert client.mimir() == {"PAUSELP": 0}
    assert session.gets == [
        "https://dead.example/thorchain/mimir",
        "https://alive.example/thorchain/mimir",
    ]
    # The dead node is now known-bad; pin to the one that answered so later
    # calls don't pay its connection-timeout cost again.
    assert client.base_url == "https://alive.example"
    session.gets.clear()
    client.mimir()
    assert session.gets == ["https://alive.example/thorchain/mimir"]


def test_raises_when_every_node_is_unreachable(monkeypatch):
    client = ThorchainClient(("https://dead1.example", "https://dead2.example"))
    monkeypatch.setattr("swapsack.net.time.sleep", lambda _s: None)
    outage = niquests.exceptions.ConnectionError("simulated outage")
    client._session = FakeSession(*[outage] * 20)
    # HostUnreachable is a RequestException, so callers catching HTTP_ERRORS
    # are unaffected; what it adds is a message naming every node tried.
    with pytest.raises(HostUnreachable, match="dead1.example, dead2.example"):
        client.mimir()


def test_parse_pool_depth_thorchain():
    depth = parse_pool_depth(
        {"asset": "BTC.BTC", "balance_asset": "200", "balance_rune": "1000"}
    )
    assert depth.balance_asset == 200
    assert depth.balance_protocol == 1000
    assert depth.asset_per_protocol == 0.2  # asset per 1 RUNE/CACAO


def test_parse_pool_depth_maya_uses_cacao_balance():
    depth = parse_pool_depth(
        {"asset": "BTC.BTC", "balance_asset": "50", "balance_cacao": "100"}
    )
    assert depth.balance_protocol == 100


def test_parse_pool_depth_keeps_the_status():
    # A CACAO-only add to a Staged pool is refused by the handler, so the
    # status is what the caller checks before broadcasting one.
    depth = parse_pool_depth(
        {"balance_asset": "1", "balance_cacao": "1", "status": "Staged"}
    )
    assert depth.status == "Staged"


def test_pool_depth_empty_pool_has_zero_price():
    depth = parse_pool_depth({"balance_asset": "0", "balance_rune": "0"})
    assert depth.asset_per_protocol == 0.0


def test_default_nodes_exclude_the_retired_ninerealms_hosts():
    """Nine Realms wound down: thornode.ninerealms.com and its
    thornode.thorchain.network gateway no longer resolve. A permanently-dead
    entry isn't harmless — the fallback pays its DNS/connection-timeout on
    every call before moving on — so it must be removed, not just ordered last.
    """
    from swapsack.thorchain import DEFAULT_BASE_URLS

    assert DEFAULT_BASE_URLS, "need at least one default node"
    joined = " ".join(DEFAULT_BASE_URLS)
    assert "ninerealms.com" not in joined
    assert "thornode.thorchain.network" not in joined
    assert all(u.startswith("https://") for u in DEFAULT_BASE_URLS)


# Live mayanode /mayachain/cacao_provider/<addr> responses, sampled 2026-10-22.
CACAO_PROVIDER = {
    "cacao_address": "maya1099eqjssupxhaaf9c3glsxvt2j8q4uaf72s3jn",
    "units": "18442699994180",
    "value": "21232836938488",
    "pnl": "342836938488",
    "deposit_amount": "20890000000000",
    "withdraw_amount": "0",
    "last_deposit_height": 18708498,
    "last_withdraw_height": 0,
}
NO_CACAO_PROVIDER = {
    "cacao_address": "maya10sy79jhw9hw9sqwdgu0k4mw4qawzl7czewzs47",
    "units": "0",
    "value": "0",
    "pnl": "0",
    "deposit_amount": "0",
    "withdraw_amount": "0",
    "last_deposit_height": 0,
    "last_withdraw_height": 0,
}


def test_parse_cacao_provider():
    position = parse_pool_provider(CACAO_PROVIDER)
    assert position is not None
    assert position.address == "maya1099eqjssupxhaaf9c3glsxvt2j8q4uaf72s3jn"
    assert position.units == 18442699994180
    assert position.value == 21232836938488  # CACAO 1e10 base units
    assert position.pnl == 342836938488
    assert position.deposit_amount == 20890000000000
    assert position.last_deposit_height == 18708498


def test_parse_cacao_provider_no_position_is_none():
    # An address that never deposited answers 200 with a zeros record.
    assert parse_pool_provider(NO_CACAO_PROVIDER) is None
    assert parse_pool_provider({"error": "unable to decode address"}) is None


def test_parse_last_height_takes_the_protocol_height():
    payload = [
        {"chain": "ADA", "last_observed_in": 14100549, "mayachain": 18945537},
        {"chain": "BTC", "last_observed_in": 972654, "mayachain": 18945537},
    ]
    assert parse_last_height(payload) == 18945537
    assert parse_last_height([{"chain": "BTC", "thorchain": 7}]) == 7


def test_parse_last_height_refuses_an_empty_answer():
    with pytest.raises(ValueError):
        parse_last_height([])


class _JsonResp:
    status_code = 200

    def __init__(self, payload: object) -> None:
        self._payload = payload

    def raise_for_status(self) -> None: ...

    def json(self) -> object:
        return self._payload


def test_cacao_provider_client_builds_url():
    client = ThorchainClient("https://node.example", path_prefix="mayachain")
    session = FakeSession(_JsonResp(CACAO_PROVIDER))
    client._session = session
    position = client.pool_provider("maya1abc")
    assert position is not None and position.units == 18442699994180
    assert session.gets == ["https://node.example/mayachain/cacao_provider/maya1abc"]


def test_pool_provider_on_thorchain_reads_the_runepool():
    # THORChain's RUNEPool record has the same shape under rune_address.
    payload = {
        "rune_address": "thor1abc",
        "units": "2797238329",
        "value": "2151132778",
        "pnl": "-690095260",
        "deposit_amount": "2941054744",
        "withdraw_amount": "99826706",
        "last_deposit_height": 22199223,
        "last_withdraw_height": 22886378,
    }
    client = ThorchainClient("https://node.example")
    session = FakeSession(_JsonResp(payload))
    client._session = session
    position = client.pool_provider("thor1abc")
    assert position is not None
    assert position.address == "thor1abc"
    assert position.pnl == -690095260
    assert session.gets == ["https://node.example/thorchain/rune_provider/thor1abc"]


def test_last_height_client_builds_url():
    client = ThorchainClient("https://node.example", path_prefix="mayachain")
    session = FakeSession(_JsonResp([{"chain": "BTC", "mayachain": 42}]))
    client._session = session
    assert client.last_height() == 42
    assert session.gets == ["https://node.example/mayachain/lastblock"]


def test_parse_liquidity_provider_keeps_a_protocol_only_pending_record():
    # A pending symmetric record with only its CACAO leg in: nothing redeemable
    # yet, but it still blocks a CACAO-only add, so it must not read as "none".
    position = parse_liquidity_provider(
        {"asset": "BTC.BTC", "units": "0", "pending_cacao": "500"}
    )
    assert position is not None and position.pending_protocol == 500


def test_constants_client_builds_url():
    client = ThorchainClient("https://node.example", path_prefix="mayachain")
    session = FakeSession(_JsonResp({"int_64_values": {"X": 1}}))
    client._session = session
    assert client.constants() == {"int_64_values": {"X": 1}}
    assert session.gets == ["https://node.example/mayachain/constants"]


class _PoolsResp:
    def raise_for_status(self) -> None: ...

    def json(self) -> list[dict[str, object]]:
        return [
            {
                "asset": "BTC.BTC",
                "balance_asset": "20",
                "balance_cacao": "1000",
                "status": "Available",
            },
            {
                "asset": "DOGE.DOGE",
                "balance_asset": "5",
                "balance_cacao": "7",
                "status": "Staged",
            },
        ]


def test_pools_lists_every_pool_with_its_depths():
    client = ThorchainClient("https://maya.example", path_prefix="mayachain")
    session = FakeSession(_PoolsResp())
    client._session = session
    pools = client.pools()
    assert session.gets == ["https://maya.example/mayachain/pools"]
    assert [
        (p.asset, p.balance_asset, p.balance_protocol, p.status) for p in pools
    ] == [
        ("BTC.BTC", 20, 1000, "Available"),
        ("DOGE.DOGE", 5, 7, "Staged"),
    ]
