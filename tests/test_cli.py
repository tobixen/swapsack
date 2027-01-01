"""Tests for CLI argument parsing (handlers do I/O and are tested manually)."""

import functools
import json
import time
from decimal import Decimal
from types import SimpleNamespace

import pytest

# The native-swap tests construct cosmos adapters, whose first bitcoinlib import
# has noisy side effects (a leaked file handle + a SQLAlchemy deprecation
# warning) that `filterwarnings = ["error"]` would otherwise turn into a
# spurious in-test failure. Mirrors the other bitcoinlib-backed tests.
pytest.importorskip("bitcoinlib")

from conftest import (  # noqa: E402
    CF_DEST20,
    CF_MIN_OUT,
    CF_VAULT,
    CF_VAULTS,
    chainflip_vault_payload,
)
from swapsack import cli  # noqa: E402
from swapsack.cli import ASSET, build_parser  # noqa: E402


def test_swap_defaults():
    args = build_parser().parse_args(["swap", "--amount", "0.001781"])
    assert args.command == "swap"
    assert args.from_ == "BTC"
    assert args.to_ == "ETH"
    # Amounts are parsed as Decimal (never binary float) so they scale to base
    # units exactly.
    assert args.amount == Decimal("0.001781")
    assert args.confirm is False


def test_price_check_defaults_on_and_can_be_disabled():
    on = build_parser().parse_args(["swap", "--amount", "0.001"])
    assert on.price_check is True
    off = build_parser().parse_args(["swap", "--amount", "0.001", "--no-price-check"])
    assert off.price_check is False
    # quote gets the same flag (shared _add_swap_args).
    q = build_parser().parse_args(["quote", "--amount", "0.001", "--no-price-check"])
    assert q.price_check is False


@pytest.mark.parametrize(
    "argv",
    [
        ["send", "--amount", "0.001", "bc1qrecipient"],
        ["add-liquidity", "--asset", "BTC", "--amount", "0.001"],
        ["withdraw-liquidity", "--asset", "BTC"],
        # status prices the on-chain fee line too, so it needs the opt-out.
        ["status", "ab" * 32],
    ],
)
def test_price_check_can_be_disabled_on_every_command_that_prices(argv):
    """Every command that consults the price feed must let you opt out.

    The EUR fee estimate put a CoinGecko lookup on `send`, the liquidity
    commands and `status` — paths that previously made no third-party price call
    at all — so each needs the same opt-out `swap`/`quote` already had.
    """
    on = build_parser().parse_args(argv)
    assert on.price_check is True
    off = build_parser().parse_args([*argv, "--no-price-check"])
    assert off.price_check is False


def test_streaming_flags_parse_and_default_to_none():
    plain = build_parser().parse_args(["swap", "--amount", "0.1"])
    assert plain.stream_interval is None
    assert plain.stream_quantity is None
    streamed = build_parser().parse_args(
        ["swap", "--amount", "0.1", "--stream-interval", "1", "--stream-quantity", "0"]
    )
    assert streamed.stream_interval == 1
    assert streamed.stream_quantity == 0


def test_streaming_interval_rejects_negative():
    with pytest.raises(SystemExit):
        build_parser().parse_args(
            ["swap", "--amount", "0.1", "--stream-interval", "-1"]
        )


def test_streaming_interval_rejects_zero():
    # 0 is NOT "off" (--no-stream is): on THORChain it means several sub-swaps
    # per block, and on Maya it does not stream at all.
    with pytest.raises(SystemExit):
        build_parser().parse_args(["swap", "--amount", "0.1", "--stream-interval", "0"])


def test_streaming_quantity_zero_still_allowed():
    # 0 = "let the network pick" for the quantity (unlike the interval).
    args = build_parser().parse_args(
        ["swap", "--amount", "0.1", "--stream-interval", "1", "--stream-quantity", "0"]
    )
    assert args.stream_quantity == 0


def test_streaming_kwargs_helper_reads_args(monkeypatch):
    from swapsack.cli import _streaming_kwargs

    def streaming(*argv):
        args = build_parser().parse_args(["quote", "--amount", "0.1", *argv])
        return _streaming_kwargs(args)["streaming"]

    # Cached like the real one: a fixture clears that cache at teardown.
    price = functools.cache({"ETH": 2000.0}.__getitem__)
    monkeypatch.setattr(cli, "_eur_price", price)
    default = streaming("--to", "ETH")
    assert default.enabled and default.interval is None
    assert default.eur_price() == 2000.0
    assert streaming("--stream-interval", "3").interval == 3
    assert streaming("--no-stream").enabled is False
    # Opting out of the price check also opts out of this lookup.
    assert streaming("--no-price-check").eur_price is None


@pytest.mark.parametrize("other", [[], ["--no-stream"]])
def test_stream_quantity_needs_stream_interval(other, capsys):
    # It used to be ignored without a word.
    with pytest.raises(SystemExit):
        cli.main(["quote", "--amount", "0.1", "--stream-quantity", "5", *other])
    assert "--stream-interval" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("memo", "floor"),
    [("=:z:dest:1404782741/1/0", "floor:   14.04782741 ZEC"), ("=:z:dest", None)],
)
def test_swap_costs_name_the_least_output_accepted(memo, floor, capsys):
    from swapsack.thorchain import Quote, SwapFees

    quote = Quote(
        inbound_address="vault",
        expected_amount_out=1_448_229_630,
        memo=memo,
        fees=SwapFees("ZEC.ZEC", 0, 0, 0, 0, 0, 0),
        recommended_min_amount_in=0,
        expiry=10**12,
        dust_threshold=0,
        recommended_gas_rate=1,
        gas_rate_units="x",
        router=None,
        max_streaming_quantity=9,
        streaming_swap_blocks=8,
        total_swap_seconds=720,
        raw={},
    )
    cli._print_swap_costs(quote, "BTC", "ZEC", 30_000_000, price_check=False)
    out = capsys.readouterr().out
    assert floor in out if floor else "floor:" not in out


def test_no_stream_contradicts_stream_interval():
    with pytest.raises(SystemExit):
        build_parser().parse_args(
            ["swap", "--amount", "0.1", "--no-stream", "--stream-interval", "1"]
        )


def test_market_comparison_skips_unmapped_asset_without_network():
    from swapsack.cli import _market_comparison

    # TCY has no CoinGecko id in the map -> returns None before any HTTP call.
    assert _market_comparison("TCY", "BTC", 100_000_000, 1) is None


def _patch_feed(monkeypatch, prices):
    import swapsack.pricefeed as pf

    def fake_spot(self, coin_ids, *, vs=("usd",)):
        return prices

    monkeypatch.setattr(pf.PriceFeed, "spot", fake_spot)


def test_market_comparison_is_three_lines_with_eur_loss(monkeypatch):
    from swapsack.cli import _market_comparison

    _patch_feed(
        monkeypatch,
        {
            "bitcoin": {"usd": 60000.0, "eur": 55000.0},
            "dash": {"usd": 30.0, "eur": 27.5},
        },
    )
    # 1 BTC in; quoted 1900 DASH out. market = 1*60000/30 = 2000 DASH;
    # loss = 100 DASH -> 100 * 27.5 EUR = €2750.00; bps = 100/2000 = 500.
    lines = _market_comparison("BTC", "DASH", 100_000_000, 190_000_000_000)
    assert lines[0] == "Market: (CoinGecko)"
    assert "2000.00000000 DASH at spot" in lines[1]
    assert "500 bps total vs market" in lines[1]
    assert "€2750.00" in lines[2] and "loss" in lines[2]


def test_market_comparison_drops_eur_line_when_no_eur_price(monkeypatch):
    from swapsack.cli import _market_comparison

    _patch_feed(monkeypatch, {"bitcoin": {"usd": 60000.0}, "dash": {"usd": 30.0}})
    lines = _market_comparison("BTC", "DASH", 100_000_000, 190_000_000_000)
    assert len(lines) == 2  # header + comparison, no EUR loss line


def test_market_comparison_shows_gain_when_pool_favours_you(monkeypatch):
    from swapsack.cli import _market_comparison

    _patch_feed(
        monkeypatch,
        {
            "bitcoin": {"usd": 60000.0, "eur": 55000.0},
            "dash": {"usd": 30.0, "eur": 27.5},
        },
    )
    # Quoted 2100 DASH > market 2000 -> a gain, not a loss.
    lines = _market_comparison("BTC", "DASH", 100_000_000, 210_000_000_000)
    assert "gain" in lines[2]


def _patch_maya_pools(monkeypatch, pools=None):
    """Maya's pool list as the CACAO yardstick sees it: 1 CACAO = 0.0001 ZEC
    (CACAO side in 1e10 base units). BTC.BTC is the DEEPER pool and implies a
    different price (1 CACAO = 0.0000005 BTC), so a test whose swap trades in
    BTC.BTC only gets the ZEC numbers if that pool really was excluded."""
    import swapsack.cli as cli
    from swapsack.thorchain import PoolDepth, ThorchainClient

    cli._protocol_pools.cache_clear()
    if pools is None:
        pools = [
            PoolDepth("BTC.BTC", 10 * 10**8, 20_000_000 * 10**10, "Available"),
            PoolDepth("ZEC.ZEC", 1_000 * 10**8, 10_000_000 * 10**10, "Available"),
        ]

    class _Seen(list):
        retries: list[int]

    seen = _Seen()
    seen_retries: list[int] = []

    def fake_pools(self):
        seen.append(self.path_prefix)
        seen_retries.append(self._retries)
        if isinstance(pools, Exception):
            raise pools
        return pools

    monkeypatch.setattr(ThorchainClient, "pools", fake_pools)
    seen.retries = seen_retries
    return seen


def test_market_comparison_scales_cacao_output_by_1e10(monkeypatch):
    from swapsack.cli import _market_comparison

    _patch_maya_pools(monkeypatch)
    _patch_feed(
        monkeypatch,
        {
            "bitcoin": {"usd": 60000.0, "eur": 55000.0},
            "zcash": {"usd": 1000.0, "eur": 900.0},
        },
    )
    # CACAO = 0.0001 ZEC = $0.1 (BTC.BTC is this swap's own pool, so ZEC is
    # the yardstick). 1 BTC in; quoted 590_000 CACAO out in 1e10 base units
    # (5.9e15). market = 60000/0.1 = 600_000 CACAO; loss = 10_000 CACAO. Mis-
    # divided by 1e8 it would read 59_000_000 CACAO -> a bogus huge "gain".
    lines = _market_comparison("BTC", "CACAO", 100_000_000, 5_900_000_000_000_000)
    assert "600000.00000000 CACAO at spot" in lines[1]
    assert "loss" in lines[2]


def test_market_comparison_values_cacao_via_another_maya_pool(monkeypatch):
    """CACAO has no live public price, so it is valued from Maya's own pools —
    but never from the pool the swap trades in, which would only measure that
    pool against itself. The header says which pool stood in."""
    from swapsack.cli import _market_comparison

    seen = _patch_maya_pools(monkeypatch)
    _patch_feed(
        monkeypatch,
        {
            "bitcoin": {"usd": 50000.0, "eur": 45000.0},
            "zcash": {"usd": 1000.0, "eur": 900.0},
        },
    )
    # 10000 CACAO at $0.1 (via ZEC) = $1000 = 0.02 BTC at $50k.
    lines = _market_comparison("CACAO", "BTC", 10_000 * 10**10, 1_960_000)
    assert seen == ["mayachain"]
    assert lines[0] == "Market: (CoinGecko; CACAO via Maya ZEC.ZEC pool)"
    assert "0.02000000 BTC at spot" in lines[1]
    assert "200 bps" in lines[1]  # quoted 0.0196 BTC: 2% under market


def test_market_comparison_drops_out_when_maya_pools_are_unreachable(monkeypatch):
    import niquests

    from swapsack.cli import _market_comparison

    _patch_maya_pools(monkeypatch, niquests.exceptions.ConnectionError("down"))
    _patch_feed(monkeypatch, {"bitcoin": {"usd": 50000.0}})
    assert _market_comparison("CACAO", "BTC", 10**10, 1) is None


def test_the_cacao_yardstick_is_fetched_once_without_retries(monkeypatch):
    """A courtesy price line must not stall a swap: no retry/backoff on the
    pool list, and one request per process even when it failed."""
    import niquests

    from swapsack.cli import _price_refs

    seen = _patch_maya_pools(monkeypatch)
    _price_refs(("CACAO",))
    _price_refs(("CACAO",), avoid_pools=("BTC.BTC",))
    assert seen == ["mayachain"] and seen.retries == [0]

    seen = _patch_maya_pools(monkeypatch, niquests.exceptions.ConnectionError("x"))
    assert _price_refs(("CACAO",)) == {}
    assert _price_refs(("CACAO",)) == {}
    assert seen == ["mayachain"]  # the failure is remembered too


def test_swap_confirm_and_target():
    args = build_parser().parse_args(
        ["swap", "--amount", "0.01", "--to", "TRX", "--confirm"]
    )
    assert args.confirm is True
    assert args.to_ == "TRX"


def test_swap_amount_max_parses():
    args = build_parser().parse_args(["swap", "--amount", "max"])
    assert args.amount == "max"


@pytest.mark.parametrize("bad", ["0", "-1", "-0.5", "nan", "inf"])
def test_swap_rejects_nonpositive_or_nonfinite_amount(bad):
    # L2: reject amount <= 0 (and nan/inf) at parse time, not deep in a handler.
    with pytest.raises(SystemExit):
        build_parser().parse_args(["swap", "--amount", bad])


def test_add_liquidity_rejects_zero_amount():
    with pytest.raises(SystemExit):
        build_parser().parse_args(["add-liquidity", "--asset", "BTC", "--amount", "0"])


def test_add_liquidity_usdt_eth_routes_to_eth_handler(monkeypatch):
    import swapsack.cli as cli

    called = {}

    def fake_evm(args, factory, *, memo, amount, sweep=False, **_):
        called.update(memo=memo, amount=amount, sweep=sweep, factory=factory)
        return 0

    monkeypatch.setattr(cli, "_liquidity_evm", fake_evm)
    args = build_parser().parse_args(
        ["add-liquidity", "--asset", "USDT-ETH", "--amount", "25"]
    )
    assert cli.cmd_add_liquidity(args) == 0
    assert called["memo"] == "+:ETH.USDT-0XDAC17F958D2EE523A2206206994597C13D831EC7"
    assert called["amount"] == 2_500_000_000  # 25 USDT in THORChain 1e8 units
    assert called["factory"] is cli._eth_adapter


def test_token_pool_assets_uppercases_contract():
    from swapsack.cli import _token_pool_assets

    class FakeEth:
        chain = "ETH"
        tracked_tokens = (
            ("USDT", "0xdac17f958d2ee523a2206206994597c13d831ec7", 6),
            ("USDC", "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48", 6),
        )

    assert _token_pool_assets(FakeEth()) == [
        "ETH.USDT-0XDAC17F958D2EE523A2206206994597C13D831EC7",
        "ETH.USDC-0XA0B86991C6218B36C1D19D4A2E9EB0CE3606EB48",
    ]


def test_usdt_tron_balance_reaches_the_sheet(monkeypatch):
    """USDT-TRON must be a row of its own, paired with its THORChain pool."""
    import swapsack.cli as cli
    from swapsack.chains.tron import TronAdapter

    adapter = TronAdapter()
    monkeypatch.setattr(adapter, "fetch_token_balance", lambda contract, address: 5_000)
    [(row, pool)] = cli._token_rows_with_pools(adapter, MNEMONIC)
    assert row.label == "USDT-TRON"
    assert row.amount == pytest.approx(0.005)
    assert pool == cli.ASSET["USDT-TRON"]


def test_every_adapter_with_token_balances_declares_its_tokens():
    """`balance` finds tokens through ``tracked_tokens``: an adapter that can
    report token balances but declares none would hide them without a word."""
    import swapsack.cli as cli

    args = build_parser().parse_args(["balance"])
    undeclared = [
        adapter.chain
        for adapter in cli._wallet_adapters(args)
        if hasattr(adapter, "token_balances") and not cli._token_pool_assets(adapter)
    ]
    assert undeclared == []


def test_token_pool_assets_empty_without_tracked_tokens():
    from swapsack.cli import _token_pool_assets

    class FakeBtc:
        chain = "BTC"

    assert _token_pool_assets(FakeBtc()) == []


def test_add_liquidity_usdt_tron_rejected(capsys):
    import swapsack.cli as cli

    args = build_parser().parse_args(
        ["add-liquidity", "--asset", "USDT-TRON", "--amount", "10"]
    )
    assert cli.cmd_add_liquidity(args) == 2
    assert "only supported for EVM tokens" in capsys.readouterr().out


def test_swap_amount_numeric_parses():
    args = build_parser().parse_args(["swap", "--amount", "0.001"])
    assert args.amount == Decimal("0.001")


def test_swap_yes_flag_parses():
    args = build_parser().parse_args(["swap", "--amount", "max", "--confirm", "--yes"])
    assert args.confirm is True
    assert args.yes is True


def test_swap_requires_amount():
    with pytest.raises(SystemExit):
        build_parser().parse_args(["swap"])


def test_swap_rejects_unknown_asset():
    with pytest.raises(SystemExit):
        build_parser().parse_args(["swap", "--amount", "1", "--to", "NOPE"])


def test_swap_from_eth_parses():
    args = build_parser().parse_args(
        ["swap", "--from", "ETH", "--to", "BTC", "--amount", "0.01"]
    )
    assert args.from_ == "ETH"
    assert args.to_ == "BTC"


def _stub_usdt_eth_source(monkeypatch):
    """Wire a fake ETH adapter holding 2.5 USDT into the `swap` path."""
    import swapsack.cli as cli

    class FakeAdapter:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def derive_address(self, mnemonic):
            return "0x9858EfFD232B4033E47d90003D41EC34EcaEda94"

        def get_nonce(self, address):
            return 0

        def fetch_fees(self):
            return (20_000_000_000, 1_000_000_000)

        def fetch_token_balance(self, token, address):
            return 2_500_000  # 2.5 USDT (6 decimals)

        def token_decimals(self, token):
            return 6

    monkeypatch.setattr(cli, "_load_mnemonic", lambda args: ("mnemonic", ""))
    monkeypatch.setattr(cli, "_resolve_destination", lambda args, m, p="": "bc1qdest")
    monkeypatch.setitem(
        cli._EVM_ADAPTERS, "ETH", lambda args, passphrase="": FakeAdapter()
    )
    monkeypatch.setattr(cli, "_eth_adapter", lambda args, passphrase="": FakeAdapter())


def test_swap_from_eth_token_sweep_uses_full_token_balance(monkeypatch, capsys):
    """`--amount max` for an ERC-20 source sweeps the whole balanceOf (gas is
    paid in ETH, so the token amount is exact) — it must no longer be rejected."""
    import swapsack.cli as cli
    from swapsack.swap import SwapAborted

    _stub_usdt_eth_source(monkeypatch)

    captured = {}

    def fake_select_backend(
        args, *, from_asset, to_asset, amount, destination, tolerance_bps=None, **kw
    ):
        captured["amount"] = amount
        raise SwapAborted("captured")  # short-circuit before any network/quote

    monkeypatch.setattr(cli, "_select_backend", fake_select_backend)

    args = build_parser().parse_args(
        ["swap", "--from", "USDT-ETH", "--to", "BTC", "--amount", "max"]
    )
    rc = cli._swap_from_evm(args, cli._eth_adapter)
    assert rc == 1  # aborted via our stub, not the old "not supported" rejection
    assert captured["amount"] == 250_000_000  # 2.5 USDT in THORChain 1e8 units
    # Nothing will be sent, so the approve + deposit warning would only be noise.
    assert "2 transactions" not in capsys.readouterr().err


def test_swap_from_eth_token_warns_once_a_backend_is_chosen(monkeypatch, capsys):
    """The approve + deposit warning moved after backend selection: it must
    still show when a backend was found and the swap goes ahead."""
    import types

    import swapsack.cli as cli

    _stub_usdt_eth_source(monkeypatch)
    monkeypatch.setattr(
        cli,
        "_select_backend",
        lambda args, **kw: types.SimpleNamespace(executor="vault-swap"),
    )
    monkeypatch.setattr(cli, "_swap_via_chainflip_evm", lambda *a, **kw: 0)

    args = build_parser().parse_args(
        ["swap", "--from", "USDT-ETH", "--to", "BTC", "--amount", "max"]
    )
    assert cli._swap_from_evm(args, cli._eth_adapter) == 0
    assert "2 transactions" in capsys.readouterr().err


def test_swap_tolerance_bps_defaults_to_backend_default():
    # None = "use the backend's default": DEFAULT_TOLERANCE_BPS (300) on the
    # thornode paths, the much tighter DEFAULT_COW_TOLERANCE_BPS (50) on CoW —
    # a signed CoW order's buyAmount floor is what a solver must beat, so a 3%
    # floor on a stable pair would authorize a 3% haircut.
    args = build_parser().parse_args(["swap", "--amount", "1"])
    assert args.tolerance_bps is None
    from swapsack.cli import DEFAULT_COW_TOLERANCE_BPS, _tolerance

    assert _tolerance(args) == 300
    assert (
        _tolerance(args, default=DEFAULT_COW_TOLERANCE_BPS) == DEFAULT_COW_TOLERANCE_BPS
    )


def test_swap_tolerance_bps_flag_overrides_any_default():
    # An explicit flag wins regardless of which backend's default is passed.
    from swapsack.cli import DEFAULT_COW_TOLERANCE_BPS, _tolerance

    args = build_parser().parse_args(
        ["swap", "--amount", "1", "--tolerance-bps", "1500"]
    )
    assert _tolerance(args, default=DEFAULT_COW_TOLERANCE_BPS) == 1500


def test_swap_tolerance_bps_flag_parses():
    args = build_parser().parse_args(
        ["swap", "--amount", "1", "--tolerance-bps", "1500"]
    )
    assert args.tolerance_bps == 1500


def test_swap_from_tron_token_sweep_uses_full_balance(monkeypatch):
    """`--amount max` for USDT-TRON sweeps the whole token balance (energy is
    paid in TRX, so the amount is exact) — it must build the swap, not reject."""
    import swapsack.cli as cli
    from swapsack.swap import SwapAborted

    class FakeAdapter:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def derive_address(self, mnemonic):
            return "TUEZSdKsoDHQMeZwihtdoBiN46zxhGWYdH"

        def token_contract_and_decimals(self, from_asset):
            return ("TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t", 6)

        def fetch_token_balance(self, contract, address):
            return 23_000_000  # 23 USDT (6 decimals)

    monkeypatch.setattr(cli, "_load_mnemonic", lambda args: ("mnemonic", ""))
    monkeypatch.setattr(cli, "_resolve_destination", lambda args, m, p="": "bc1qdest")
    monkeypatch.setattr(cli, "_tron_adapter", lambda args, passphrase="": FakeAdapter())

    captured = {}

    def fake_select_backend(
        args, *, from_asset, to_asset, amount, destination, tolerance_bps=None, **kw
    ):
        captured["amount"] = amount
        raise SwapAborted("captured")  # short-circuit before any network/quote

    monkeypatch.setattr(cli, "_select_backend", fake_select_backend)

    args = build_parser().parse_args(
        ["swap", "--from", "USDT-TRON", "--to", "BTC", "--amount", "max"]
    )
    rc = cli._swap_from_tron(args)
    assert rc == 1  # aborted via our stub, not a "not supported" rejection
    assert captured["amount"] == 2_300_000_000  # 23 USDT in THORChain 1e8 units


@pytest.mark.parametrize(
    ("from_asset", "factory", "wrong_backend", "home"),
    [
        ("RUNE", "_thor_adapter", "maya", "thorchain"),
        ("CACAO", "_maya_adapter", "thorchain", "maya"),
    ],
)
def test_swap_from_native_refuses_foreign_backend(
    monkeypatch, capsys, from_asset, factory, wrong_backend, home
):
    """A native source deposits on its own network via MsgDeposit, so an explicit
    --backend naming the *other* network must abort before any network call —
    the deposit would land on the home chain carrying a foreign-priced memo
    (refunded minus the native fee at best)."""
    import swapsack.cli as cli

    monkeypatch.setattr(cli, "_load_mnemonic", lambda args: ("mnemonic", ""))
    monkeypatch.setattr(cli, "_resolve_destination", lambda args, m, p="": "bc1qdest")

    args = build_parser().parse_args(
        [
            "swap",
            "--from",
            from_asset,
            "--to",
            "BTC",
            "--amount",
            "1",
            "--backend",
            wrong_backend,
        ]
    )
    rc = cli._swap_from_cosmos(args, getattr(cli, factory))
    assert rc == 1
    err = capsys.readouterr().err
    assert "ABORTED" in err
    assert home in err


@pytest.mark.parametrize(
    ("from_asset", "factory", "home"),
    [
        ("RUNE", "_thor_adapter", "thorchain"),
        ("CACAO", "_maya_adapter", "maya"),
    ],
)
def test_swap_from_native_auto_pins_home_backend(
    monkeypatch, from_asset, factory, home
):
    """--backend auto must not price-route a native source: only the home
    network's backend can serve a MsgDeposit swap."""
    import swapsack.backends as backends_mod
    import swapsack.cli as cli
    from swapsack.swap import SwapAborted

    monkeypatch.setattr(cli, "_load_mnemonic", lambda args: ("mnemonic", ""))
    monkeypatch.setattr(cli, "_resolve_destination", lambda args, m, p="": "bc1qdest")

    captured = {}

    def fake_get_backend(name):
        captured["backend"] = name
        raise SwapAborted("captured")  # short-circuit before any network/quote

    monkeypatch.setattr(backends_mod, "get_backend", fake_get_backend)

    args = build_parser().parse_args(
        ["swap", "--from", from_asset, "--to", "BTC", "--amount", "1"]
    )
    rc = cli._swap_from_cosmos(args, getattr(cli, factory))
    assert rc == 1
    assert captured["backend"] == home


def test_send_validates_recipient_before_dispatch(monkeypatch, capsys):
    # The recipient sanity check lives once in cmd_send, before any handler,
    # keystore or network work — the per-chain handlers each carried (or, for
    # BTC, forgot) their own copy.
    import swapsack.cli as cli

    called = []
    monkeypatch.setattr(cli, "_send_utxo", lambda *a, **kw: called.append(1) or 0)
    args = build_parser().parse_args(
        # a TRON-looking address for a BTC send
        [
            "send",
            "TUEZSdKsoDHQMeZwihtdoBiN46zxhGWYdH",
            "--asset",
            "BTC",
            "--amount",
            "0.1",
        ]
    )
    rc = cli.cmd_send(args)
    assert rc == 2
    assert not called  # refused before the handler ran
    assert "does not look like" in capsys.readouterr().err


def test_send_tron_sub_precision_amount_aborts_cleanly(monkeypatch, capsys):
    """TronAdapter.to_sun/to_token_native raise ValueError for amounts finer
    than the chain's precision; _send_tron must print the standard ABORTED
    message (like _swap_from_tron does), not leak a traceback."""
    import swapsack.cli as cli

    class FakeAdapter:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def build_and_verify_send(self, **kwargs):
            raise ValueError(
                "amount 10 (1e8 units) is not a whole number of sun; "
                "TRX precision is 1e6"
            )

    monkeypatch.setattr(cli, "_load_mnemonic", lambda args: ("mnemonic", ""))
    monkeypatch.setattr(cli, "_tron_adapter", lambda args, passphrase="": FakeAdapter())

    args = build_parser().parse_args(
        [
            "send",
            "TUEZSdKsoDHQMeZwihtdoBiN46zxhGWYdH",
            "--asset",
            "TRX",
            "--amount",
            "0.0000001",
        ]
    )
    rc = cli._send_tron(args)
    assert rc == 1
    err = capsys.readouterr().err
    assert "ABORTED" in err
    assert "sun" in err


def test_swap_from_tron_native_max_still_rejected():
    """Native TRX sweep stays unsupported (it needs a TRX fee reserve)."""
    import swapsack.cli as cli

    args = build_parser().parse_args(
        ["swap", "--from", "TRX", "--to", "BTC", "--amount", "max"]
    )
    assert cli._swap_from_tron(args) == 2


def test_swap_eth_rpc_flag_parses():
    args = build_parser().parse_args(
        ["swap", "--from", "ETH", "--amount", "0.01", "--eth-rpc", "https://x.example"]
    )
    assert args.eth_rpc == "https://x.example"


def test_balance_eth_rpc_flag_parses():
    args = build_parser().parse_args(["balance", "--eth-rpc", "https://x.example"])
    assert args.command == "balance"
    assert args.eth_rpc == "https://x.example"


def test_balance_bsc_rpc_flag_parses():
    args = build_parser().parse_args(["balance", "--bsc-rpc", "https://bsc.example"])
    assert args.command == "balance"
    assert args.bsc_rpc == "https://bsc.example"


def test_wallet_adapters_include_bsc_maya_and_thor():
    from types import SimpleNamespace

    from swapsack.cli import _wallet_adapters

    args = SimpleNamespace(
        esplora=None,
        eth_rpc=None,
        tron_api=None,
        bsc_rpc=None,
        maya_api=None,
        thornode=None,
    )
    chains = {a.chain for a in _wallet_adapters(args)}
    assert {"BTC", "ETH", "TRON", "BSC", "MAYA", "THOR"} <= chains


def test_add_liquidity_parses():
    args = build_parser().parse_args(
        ["add-liquidity", "--asset", "BTC", "--amount", "0.001"]
    )
    assert args.command == "add-liquidity"
    assert args.asset == "BTC"
    assert args.amount == Decimal("0.001")


def test_add_liquidity_amount_max_parses():
    args = build_parser().parse_args(
        ["add-liquidity", "--asset", "BTC", "--amount", "max"]
    )
    assert args.amount == "max"


def test_add_liquidity_backend_defaults_to_thorchain():
    args = build_parser().parse_args(
        ["add-liquidity", "--asset", "BTC", "--amount", "1"]
    )
    assert args.backend == "thorchain"


def test_add_liquidity_backend_maya_parses():
    args = build_parser().parse_args(
        ["add-liquidity", "--asset", "BTC", "--amount", "1", "--backend", "maya"]
    )
    assert args.backend == "maya"


def test_liquidity_backend_has_no_auto():
    # LP is not price-routed, so 'auto' must not be offered.
    with pytest.raises(SystemExit):
        build_parser().parse_args(
            ["add-liquidity", "--asset", "BTC", "--amount", "1", "--backend", "auto"]
        )


def test_withdraw_liquidity_parses():
    args = build_parser().parse_args(
        ["withdraw-liquidity", "--asset", "ETH", "--bps", "5000"]
    )
    assert args.command == "withdraw-liquidity"
    assert args.bps == 5000


def test_withdraw_liquidity_defaults_to_full():
    args = build_parser().parse_args(["withdraw-liquidity", "--asset", "BTC"])
    assert args.bps == 10000


def test_swap_backend_defaults_to_auto():
    args = build_parser().parse_args(["swap", "--amount", "0.001"])
    assert args.backend == "auto"


def test_quote_backend_choice():
    args = build_parser().parse_args(
        ["quote", "--amount", "0.001", "--backend", "maya"]
    )
    assert args.backend == "maya"


def test_swap_backend_accepts_chainflip():
    args = build_parser().parse_args(
        ["swap", "--amount", "0.001", "--backend", "chainflip"]
    )
    assert args.backend == "chainflip"


# --- price-only backends are quotable but not swappable ---------------------


class _PriceOnlyBackend:
    """A backend that can quote but whose executor no swap path can drive."""

    name = "somevenue"
    executor = "deposit-channel"

    def __init__(self, out=10**9):
        self.out = out
        self.client = SimpleNamespace(close=lambda: None)

    def serves(self, *a):
        return True

    def try_quote(self, *a, **kw):
        return SimpleNamespace(expected_amount_out=self.out)


class _ExecutableBackend:
    name = "thorchain"
    executor = "memo-deposit"

    def __init__(self, out=1):
        self.out = out
        self.client = SimpleNamespace(close=lambda: None)

    def serves(self, *a):
        return True

    def try_quote(self, *a, **kw):
        return SimpleNamespace(expected_amount_out=self.out)


def _select(
    monkeypatch, backends, backend_arg="auto", executors=None, to_asset="ETH.ETH"
):
    monkeypatch.setattr(cli, "_backends_for", lambda args: backends)
    args = build_parser().parse_args(
        ["swap", "--amount", "0.1", "--backend", backend_arg]
    )
    return cli._select_backend(
        args,
        from_asset="BTC.BTC",
        to_asset=to_asset,
        amount=10_000_000,
        destination="0xdead",
        executors=executors if executors is not None else cli.EXECUTABLE_EXECUTORS,
    )


class _RefusingBackend(_ExecutableBackend):
    def __init__(self, name, reason):
        super().__init__()
        self.name = name
        self.reason = reason

    def try_quote(self, *a, reasons=None, **kw):
        if reasons is not None:
            reasons.append(self.reason)


def test_auto_says_why_every_backend_refused(monkeypatch):
    backends = [
        _RefusingBackend("thorchain", "pool does not exist: invalid request"),
        _RefusingBackend(
            "maya",
            "failed to simulate swap: emit asset 100000 less than price limit 101000",
        ),
    ]
    with pytest.raises(cli.SwapAborted) as exc:
        _select(monkeypatch, backends)
    text = str(exc.value)
    assert "thorchain" in text and "pool does not exist" in text
    # The tolerance refusal gets the same advice as with an explicit backend.
    assert "maya" in text and "--no-stream" in text
    assert "--tolerance-bps" in text


def test_auto_does_not_say_a_backend_rejected_what_it_never_quoted(monkeypatch):
    # A refusal swapsack makes itself (no --dest, below the minimum) is not
    # the venue rejecting a quote.
    backends = [
        _RefusingBackend("cow", "needs a --dest to quote"),
        _RefusingBackend("thorchain", "pool does not exist: invalid request"),
    ]
    with pytest.raises(cli.SwapAborted) as exc:
        _select(monkeypatch, backends)
    text = str(exc.value)
    assert "cow: needs a --dest to quote" in text
    assert "rejected" not in text


def test_auto_names_the_missing_pool(monkeypatch):
    from swapsack.backends import Backend
    from swapsack.thorchain import PoolDepth, ThorchainError

    class Client:
        closed = False

        def quote_swap(self, *a, **kw):
            raise ThorchainError("bad destination address: THORName doesn't exist")

        def pools(self):
            assert not self.closed
            return [PoolDepth("BTC.BTC", 1, 1)]

        def close(self):
            self.closed = True

    backends = [Backend("thorchain", Client()), _RefusingBackend("cow", "no route")]
    with pytest.raises(cli.SwapAborted) as exc:
        _select(monkeypatch, backends, to_asset="DASH.DASH")
    text = str(exc.value)
    assert "thorchain: has no DASH.DASH pool" in text
    assert "THORName" not in text
    assert "cow: no route" in text


def test_explicit_price_only_backend_is_refused_with_a_usable_message(monkeypatch):
    with pytest.raises(cli.SwapAborted) as exc:
        _select(monkeypatch, [_PriceOnlyBackend()], backend_arg="chainflip")
    assert "cannot execute a swap from" in str(exc.value)
    assert "quote --backend somevenue" in str(exc.value)


class _VaultSwapBackend(_PriceOnlyBackend):
    name = "chainflip"
    executor = "vault-swap"


class _SignedOrderBackend(_PriceOnlyBackend):
    name = "cow"
    executor = "signed-order"


def test_a_vault_swap_backend_is_drivable_from_a_utxo_source(monkeypatch):
    chosen = _select(monkeypatch, [_VaultSwapBackend()], executors=cli.UTXO_EXECUTORS)
    assert chosen.name == "chainflip"


def test_a_vault_swap_backend_is_drivable_from_an_evm_source(monkeypatch):
    # A vault swap takes the shape of its source chain: a Bitcoin payment with
    # an OP_RETURN, or a call into the Vault contract. Both paths can build one,
    # so neither executor set may drop it. (Which *pairs* settle is a narrower
    # question, and the backend's own can_execute answers it — see below.)
    chosen = _select(monkeypatch, [_VaultSwapBackend()], executors=cli.EVM_EXECUTORS)
    assert chosen.name == "chainflip"


def test_a_signed_order_backend_is_refused_from_a_utxo_source(monkeypatch):
    with pytest.raises(cli.SwapAborted):
        _select(monkeypatch, [_SignedOrderBackend()], executors=cli.UTXO_EXECUTORS)


def test_auto_routes_around_a_price_only_backend(monkeypatch):
    chosen = _select(monkeypatch, [_ExecutableBackend(), _PriceOnlyBackend()])
    assert chosen.name == "thorchain"


def test_auto_says_out_loud_when_the_price_only_backend_was_cheaper(
    monkeypatch, capsys
):
    _select(monkeypatch, [_ExecutableBackend(out=1), _PriceOnlyBackend(out=10**9)])
    err = capsys.readouterr().err
    assert "somevenue quoted" in err
    assert "cannot execute yet" in err


def test_auto_names_a_backend_this_source_cannot_drive(monkeypatch, capsys):
    # CoW can execute — just not from a UTXO source, since a signed order needs
    # an EVM signer. The note is still the honest thing to print: the price is
    # real and reachable another way.
    _select(
        monkeypatch,
        [_ExecutableBackend(out=1), _SignedOrderBackend(out=10**9)],
        executors=cli.UTXO_EXECUTORS,
    )
    assert "cow quoted" in capsys.readouterr().err


def test_auto_stays_quiet_when_the_price_only_backend_was_not_cheaper(
    monkeypatch, capsys
):
    _select(monkeypatch, [_ExecutableBackend(out=10**9), _PriceOnlyBackend(out=1)])
    assert "somevenue quoted" not in capsys.readouterr().err


class _PartialVaultSwapBackend(_VaultSwapBackend):
    """A backend that quotes TRX happily but cannot settle a swap paying it, as
    Chainflip quotes pairs this wallet cannot build a vault swap for."""

    def can_execute(self, from_asset, to_asset):
        return to_asset != "TRON.TRX"


def test_auto_routes_around_a_destination_the_backend_cannot_settle(
    monkeypatch, capsys
):
    # Winning on price and then raising in the payload encoder is exit 1 for a
    # pair that has a working route — so the narrowing belongs at selection.
    chosen = _select(
        monkeypatch,
        [_ExecutableBackend(out=1), _PartialVaultSwapBackend(out=10**9)],
        executors=cli.UTXO_EXECUTORS,
        to_asset="TRON.TRX",
    )
    assert chosen.name == "thorchain"
    assert "chainflip quoted" in capsys.readouterr().err


def test_auto_still_routes_to_that_backend_for_a_destination_it_can_settle(
    monkeypatch,
):
    chosen = _select(
        monkeypatch,
        [_ExecutableBackend(out=1), _PartialVaultSwapBackend(out=10**9)],
        executors=cli.UTXO_EXECUTORS,
        to_asset="ETH.ETH",
    )
    assert chosen.name == "chainflip"


def test_an_explicit_backend_that_cannot_settle_the_destination_is_refused(
    monkeypatch,
):
    with pytest.raises(cli.SwapAborted) as exc:
        _select(
            monkeypatch,
            [_PartialVaultSwapBackend()],
            backend_arg="chainflip",
            executors=cli.UTXO_EXECUTORS,
            to_asset="TRON.TRX",
        )
    assert "TRON.TRX" in str(exc.value)


def test_auto_aborts_when_only_a_price_only_backend_can_serve(monkeypatch):
    with pytest.raises(cli.SwapAborted):
        _select(monkeypatch, [_PriceOnlyBackend()])


def test_status_takes_txid():
    args = build_parser().parse_args(["status", "ABC123"])
    assert args.txid == "ABC123"


def test_status_backend_defaults_to_auto():
    args = build_parser().parse_args(["status", "ABC123"])
    assert args.backend == "auto"


def test_status_backend_maya_parses():
    args = build_parser().parse_args(["status", "ABC123", "--backend", "maya"])
    assert args.backend == "maya"


def test_send_parses_recipient_and_amount():
    from swapsack.cli import cmd_send

    args = build_parser().parse_args(
        ["send", "bc1qrecipient", "--amount", "0.001", "--confirm"]
    )
    assert args.address == "bc1qrecipient"
    assert args.amount == Decimal("0.001")
    assert args.asset == "BTC"
    assert args.confirm is True
    assert args.func is cmd_send


def test_send_amount_max_parses():
    args = build_parser().parse_args(["send", "bc1qx", "--amount", "max"])
    assert args.amount == "max"


def test_send_requires_address_and_amount():
    with pytest.raises(SystemExit):
        build_parser().parse_args(["send", "--amount", "0.001"])  # no recipient
    with pytest.raises(SystemExit):
        build_parser().parse_args(["send", "bc1qx"])  # no amount


def test_send_rpc_flags_parse():
    args = build_parser().parse_args(
        [
            "send",
            "0x" + "1" * 40,
            "--asset",
            "ETH",
            "--amount",
            "1",
            "--eth-rpc",
            "https://e.example",
            "--tron-api",
            "https://t.example",
        ]
    )
    assert args.eth_rpc == "https://e.example"
    assert args.tron_api == "https://t.example"


ETH_RECIP = "0x1111111111111111111111111111111111111111"


class _FakeEthSend:
    max_fee_wei = 10**16
    # The send path now reads these off the adapter instead of hardcoding "ETH",
    # so a second EVM chain labels its own gas coin.
    chain = "ETH"
    native_symbol = "ETH"

    def __init__(self, captured):
        self._captured = captured

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def derive_address(self, mnemonic):
        return "0x9858EfFD232B4033E47d90003D41EC34EcaEda94"

    def get_nonce(self, address):
        return 0

    def fetch_fees(self):
        return (20_000_000_000, 1_000_000_000)

    def fetch_token_balance(self, token, address):
        return 2_500_000  # 2.5 USDT (6 dec)

    def token_decimals(self, token):
        return 6

    def build_and_verify_send(self, **kw):
        from types import SimpleNamespace

        from swapsack.swap import Prepared

        self._captured.update(kw)
        return Prepared(
            quote=None, built=SimpleNamespace(fee=10**14), plan=None, problems=[]
        )


def test_send_eth_native_dry_run(monkeypatch):
    import swapsack.cli as cli

    captured = {}
    monkeypatch.setattr(cli, "_load_mnemonic", lambda args: ("mnemonic", ""))
    monkeypatch.setitem(
        cli._EVM_ADAPTERS, "ETH", lambda args, passphrase="": _FakeEthSend(captured)
    )
    args = build_parser().parse_args(
        ["send", ETH_RECIP, "--asset", "ETH", "--amount", "0.001"]
    )
    assert cli.cmd_send(args) == 0  # dry run, verify gate clean
    assert captured["recipient"] == ETH_RECIP
    assert captured["asset"] == "ETH.ETH"
    assert captured["amount"] == 100_000  # 0.001 ETH in 1e8 units


def test_evm_paths_take_the_fee_ceiling_from_the_adapter(monkeypatch):
    """One wei ceiling for every EVM chain is a different *value* on each: the
    coins' prices differ by orders of magnitude, so the adapter owns it."""
    import swapsack.cli as cli

    captured = {}
    adapter = _FakeEthSend(captured)
    adapter.max_fee_wei = 12345
    monkeypatch.setattr(cli, "_load_mnemonic", lambda args: ("mnemonic", ""))
    monkeypatch.setitem(cli._EVM_ADAPTERS, "ETH", lambda args, passphrase="": adapter)
    args = build_parser().parse_args(
        ["send", ETH_RECIP, "--asset", "ETH", "--amount", "0.001"]
    )
    assert cli.cmd_send(args) == 0
    assert captured["max_fee_wei"] == 12345

    kwargs, _ = cli._eth_lp_build_kwargs(
        SimpleNamespace(eth_gas=60000),
        adapter,
        None,
        from_address=ETH_RECIP,
        asset="ETH.ETH",
        token_add=False,
    )
    assert kwargs["max_fee_wei"] == 12345
    # No shared constant left for a call site to fall back on.
    assert not hasattr(cli, "ETH_MAX_FEE_WEI")


def test_evm_vault_swap_takes_the_fee_ceiling_from_the_adapter(monkeypatch):
    """The THORChain path from an EVM token: the one that was refused on Avalanche."""
    import contextlib

    import swapsack.cli as cli
    from swapsack.swap import SwapAborted

    adapter = _FakeEthSend({})
    adapter.max_fee_wei = 12345
    captured = {}

    def fake_prepare_swap(**kw):
        captured.update(kw)
        raise SwapAborted("captured")

    monkeypatch.setattr(cli, "_load_mnemonic", lambda args: ("mnemonic", ""))
    monkeypatch.setattr(cli, "_resolve_destination", lambda args, m, p="": "bc1qdest")
    monkeypatch.setattr(
        cli,
        "_select_backend",
        lambda args, **kw: SimpleNamespace(
            executor="memo-deposit", client=contextlib.nullcontext()
        ),
    )
    monkeypatch.setattr(cli, "prepare_swap", fake_prepare_swap)
    args = build_parser().parse_args(
        ["swap", "--from", "USDC-AVAX", "--to", "BTC", "--amount", "2"]
    )
    assert cli._swap_from_evm(args, lambda args, passphrase="": adapter) == 1
    assert captured["max_fee_wei"] == 12345


def test_send_eth_token_sweep_uses_full_balance(monkeypatch):
    import swapsack.cli as cli

    captured = {}
    monkeypatch.setattr(cli, "_load_mnemonic", lambda args: ("mnemonic", ""))
    monkeypatch.setitem(
        cli._EVM_ADAPTERS, "ETH", lambda args, passphrase="": _FakeEthSend(captured)
    )
    args = build_parser().parse_args(
        ["send", ETH_RECIP, "--asset", "USDT-ETH", "--amount", "max"]
    )
    assert cli.cmd_send(args) == 0
    assert captured["amount"] == 250_000_000  # 2.5 USDT in 1e8 units
    assert captured["asset"].startswith("ETH.USDT-")


def test_send_eth_rejects_bad_recipient():
    import swapsack.cli as cli

    args = build_parser().parse_args(
        ["send", "0xnothex", "--asset", "ETH", "--amount", "1"]
    )
    assert cli.cmd_send(args) == 2  # gross-format recipient rejected before build


def test_send_tron_native_max_refused():
    import swapsack.cli as cli

    args = build_parser().parse_args(
        [
            "send",
            "TUEZSdKsoDHQMeZwihtdoBiN46zxhGWYdH",
            "--asset",
            "TRX",
            "--amount",
            "max",
        ]
    )
    assert cli.cmd_send(args) == 2  # native TRX sweep can't be exact


def test_main_version_exits_cleanly(monkeypatch):
    # Exercises main()'s completion gate: with _ARGCOMPLETE unset, argcomplete is
    # never imported and argparse's --version action exits 0.
    monkeypatch.delenv("_ARGCOMPLETE", raising=False)
    from swapsack.cli import main

    with pytest.raises(SystemExit) as exc:
        main(["--version"])
    assert exc.value.code == 0


def test_asset_map():
    assert ASSET["BTC"] == "BTC.BTC"
    assert ASSET["ETH"] == "ETH.ETH"
    assert ASSET["TRX"] == "TRON.TRX"
    assert ASSET["USDT-TRON"].startswith("TRON.USDT-")
    assert ASSET["USDT-ETH"].startswith("ETH.USDT-")
    assert ASSET["USDC-ETH"].startswith("ETH.USDC-")
    assert ASSET["AVAX"] == "AVAX.AVAX"
    assert ASSET["USDT-AVAX"].startswith("AVAX.USDT-")
    assert ASSET["BNB"] == "BSC.BNB"
    assert ASSET["USDT-BSC"].startswith("BSC.USDT-")
    # Destination-only assets (item 3).
    assert ASSET["LTC"] == "LTC.LTC"
    assert ASSET["DOGE"] == "DOGE.DOGE"
    assert ASSET["BCH"] == "BCH.BCH"


def test_swap_to_ltc_parses():
    args = build_parser().parse_args(
        ["swap", "--to", "LTC", "--amount", "0.01", "--dest", "ltc1qexample"]
    )
    assert ASSET[args.to_] == "LTC.LTC"


def test_balance_skips_lp_probe_for_poolless_adapters(monkeypatch):
    # The settlement assets (CACAO/RUNE) have no pool of themselves — probing
    # them is guaranteed-404 HTTP round trips (up to the full timeout each) for
    # zero information.
    import swapsack.backends as backends_mod
    import swapsack.cli as cli

    def FakeReport():  # noqa: N802 (a factory named like the class it replaces)
        from swapsack.chains.base import BalanceReport

        return BalanceReport(
            symbol="X", confirmed=100_000_000, decimals=8, addresses=("addr1",)
        )

    class FakeAdapter:
        def __init__(self, chain, lp_backends=None):
            self.chain = chain
            self.asset = f"{chain}.{chain}"
            self.lp_backends = lp_backends

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def wallet_balance(self, mnemonic):
            return FakeReport()

    probed = []
    monkeypatch.setattr(
        cli,
        "_report_liquidity",
        lambda backends, asset, addrs, protocol=None, rows=None, **kw: probed.append(
            asset
        ),
    )
    monkeypatch.setattr(cli, "_load_mnemonic", lambda args: (MNEMONIC, ""))
    monkeypatch.setattr(
        cli,
        "_wallet_adapters",
        lambda args, p="": [FakeAdapter("BTC"), FakeAdapter("MAYA", lp_backends=())],
    )
    monkeypatch.setattr(backends_mod, "default_backends", lambda: [])
    args = build_parser().parse_args(["balance"])
    assert cli.cmd_balance(args) == 0
    assert probed == ["BTC.BTC"]


def test_balance_probes_maya_only_chains_on_maya_only(monkeypatch):
    # DASH.DASH pools exist only on Maya, and THORChain answers a probe for a
    # pool it doesn't run with a 500 (not a clean "no position" 404) — so
    # `balance` must not probe THORChain for a Maya-only chain at all.
    import swapsack.backends as backends_mod
    import swapsack.cli as cli
    from swapsack.chains.dash import DashAdapter

    def FakeReport():  # noqa: N802 (a factory named like the class it replaces)
        from swapsack.chains.base import BalanceReport

        return BalanceReport(
            symbol="DASH",
            confirmed=100_000_000,
            decimals=8,
            addresses=("XoJA8qE3N2Y3jMLEtZ3vcN42qseZ8LvFf5",),
        )

    class FakeClient:
        def close(self):
            pass

    class FakeBackend:
        executor = "memo-deposit"

        def __init__(self, name):
            self.name = name
            self.client = FakeClient()

    class FakeDashAdapter:
        chain = "DASH"
        asset = "DASH.DASH"
        # Mirror the real adapter's flag so the class attribute drives the test.
        lp_backends = DashAdapter.lp_backends

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def wallet_balance(self, mnemonic):
            return FakeReport()

    probed = []
    monkeypatch.setattr(
        cli,
        "_report_liquidity",
        lambda backends, asset, addrs, protocol=None, rows=None, **kw: probed.append(
            (asset, tuple(b.name for b in backends))
        ),
    )
    monkeypatch.setattr(cli, "_load_mnemonic", lambda args: (MNEMONIC, ""))
    monkeypatch.setattr(cli, "_wallet_adapters", lambda args, p="": [FakeDashAdapter()])
    monkeypatch.setattr(
        backends_mod,
        "default_backends",
        lambda: [FakeBackend("thorchain"), FakeBackend("maya")],
    )
    args = build_parser().parse_args(["balance"])
    assert cli.cmd_balance(args) == 0
    assert probed == [("DASH.DASH", ("maya",))]


def test_poolless_adapters_are_flagged():
    from swapsack.chains.bsc import BscAdapter
    from swapsack.chains.btc import BtcAdapter
    from swapsack.chains.dash import DashAdapter
    from swapsack.chains.maya import MayaAdapter
    from swapsack.chains.thor import ThorAdapter

    # BSC has THORChain pools since the 2026-09-02 halt lift, none on Maya.
    assert BscAdapter.lp_backends == ("thorchain",)
    # CACAO is Maya's settlement asset — no MAYA.CACAO pool on Maya, and
    # THORChain doesn't trade Maya assets — so it is genuinely pool-less.
    assert MayaAdapter.lp_backends == ()
    # RUNE is THORChain's settlement asset (no pool on THORChain) but Maya runs
    # a live THOR.RUNE pool, so RUNE LP positions DO exist and must be probed.
    assert getattr(ThorAdapter, "lp_backends", None) is None
    assert getattr(BtcAdapter, "lp_backends", None) is None
    assert DashAdapter.lp_backends == ("maya",)  # Maya-only pool


def test_balance_probes_rune_pool_on_maya(monkeypatch):
    # Regression: RUNE has a live THOR.RUNE pool on Maya, so `balance` must
    # still probe THOR.RUNE — a blanket cosmos "no LP pools" flag silently hid
    # RUNE LP positions (funds appeared to vanish from the accounting). The
    # fake mirrors the real ThorAdapter's lp_backends flag so the class
    # attribute drives the probe decision.
    import swapsack.backends as backends_mod
    import swapsack.cli as cli
    from swapsack.chains.thor import ThorAdapter

    def FakeReport():  # noqa: N802 (a factory named like the class it replaces)
        from swapsack.chains.base import BalanceReport

        return BalanceReport(
            symbol="RUNE", confirmed=100_000_000, decimals=8, addresses=("thor1abc",)
        )

    class FakeThorAdapter:
        chain = "THOR"
        asset = "THOR.RUNE"
        lp_backends = getattr(ThorAdapter, "lp_backends", None)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def wallet_balance(self, mnemonic):
            return FakeReport()

    probed = []
    monkeypatch.setattr(
        cli,
        "_report_liquidity",
        lambda backends, asset, addrs, protocol=None, rows=None, **kw: probed.append(
            asset
        ),
    )
    monkeypatch.setattr(cli, "_token_rows_with_pools", lambda a, m: [])
    monkeypatch.setattr(cli, "_load_mnemonic", lambda args: (MNEMONIC, ""))
    monkeypatch.setattr(cli, "_wallet_adapters", lambda args, p="": [FakeThorAdapter()])
    monkeypatch.setattr(backends_mod, "default_backends", lambda: [])
    args = build_parser().parse_args(["balance"])
    assert cli.cmd_balance(args) == 0
    assert probed == ["THOR.RUNE"]


def test_derivable_chains_all_actually_derive():
    # DERIVABLE_CHAINS and the derivation logic must be one source: every chain
    # the tuple advertises must actually produce an address (no drift where the
    # tuple lists a chain that _derive_destination_address returns None for, or
    # vice versa).
    from swapsack.cli import DERIVABLE_CHAINS, _derive_destination_address

    for chain in DERIVABLE_CHAINS:
        addr = _derive_destination_address(chain, MNEMONIC)
        assert addr, f"{chain} in DERIVABLE_CHAINS but derived nothing"
    # A chain not in the set derives nothing (needs an explicit --dest).
    assert _derive_destination_address("LTC", MNEMONIC) is None


def test_resolve_destination_derives_maya_and_thor():
    # The MAYA/THOR adapters expose derive_address, so `swap --to CACAO/RUNE`
    # must not demand a --dest the wallet itself prints in `address`.
    import swapsack.cli as cli

    args = build_parser().parse_args(["swap", "--to", "CACAO", "--amount", "1"])
    assert (
        cli._resolve_destination(args, MNEMONIC)
        == "maya1gm00vwsfcp48enm4uv9e5dhm37jtd0ye2fs0sl"
    )
    args = build_parser().parse_args(["swap", "--to", "RUNE", "--amount", "1"])
    assert (
        cli._resolve_destination(args, MNEMONIC)
        == "thor1gm00vwsfcp48enm4uv9e5dhm37jtd0ye27wrx0"
    )


def test_quote_derives_cacao_destination(monkeypatch):
    # cmd_quote's derivable-chain set must be the same one _resolve_destination
    # uses (they were two hardcoded copies that drifted independently).
    import swapsack.backends as backends_mod
    import swapsack.cli as cli

    captured = {}

    def fake_gather(backends, from_a, to_a, amount, dest, **kw):
        captured["dest"] = dest
        return []

    monkeypatch.setattr(backends_mod, "gather_quotes", fake_gather)
    monkeypatch.setattr(cli, "_backends_for", lambda args: [])
    monkeypatch.setattr(cli, "_load_mnemonic", lambda args: (MNEMONIC, ""))
    args = build_parser().parse_args(
        ["quote", "--from", "BTC", "--to", "CACAO", "--amount", "1"]
    )
    assert cli.cmd_quote(args) == 1  # our stub returns no quotes
    assert captured["dest"] == "maya1gm00vwsfcp48enm4uv9e5dhm37jtd0ye2fs0sl"


def test_quote_pins_native_source_to_home_backend(monkeypatch):
    # A native RUNE/CACAO source deposits on its own network, so quote must
    # price it only on the home backend — matching what swap will execute.
    # Otherwise quote could advertise a maya route for THOR.RUNE that the swap
    # command refuses (or silently ignores).
    from types import SimpleNamespace

    import swapsack.backends as backends_mod
    import swapsack.cli as cli

    captured = {}

    def fake_gather(backends, from_a, to_a, amount, dest, **kw):
        captured["backends"] = [b.name for b in backends]
        return []

    monkeypatch.setattr(backends_mod, "gather_quotes", fake_gather)
    monkeypatch.setattr(
        backends_mod,
        "get_backend",
        lambda name: SimpleNamespace(name=name, client=_ClosableClient()),
    )
    args = build_parser().parse_args(
        [
            "quote",
            "--from",
            "RUNE",
            "--to",
            "BTC",
            "--amount",
            "1",
            "--dest",
            "bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t4",
        ]
    )
    assert cli.cmd_quote(args) == 1  # our stub returns no quotes
    assert captured["backends"] == ["thorchain"]


def test_quote_refuses_foreign_backend_for_native_source():
    # Consistent with swap: an explicit foreign --backend for a native source
    # is refused, not silently re-pointed.
    import swapsack.cli as cli

    args = build_parser().parse_args(
        [
            "quote",
            "--from",
            "RUNE",
            "--to",
            "BTC",
            "--amount",
            "1",
            "--dest",
            "bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t4",
            "--backend",
            "maya",
        ]
    )
    assert cli.cmd_quote(args) == 2


class _ClosableClient:
    def close(self):
        return None


def test_resolve_destination_rejects_bad_dest():
    from swapsack.cli import _resolve_destination

    args = build_parser().parse_args(
        ["swap", "--to", "LTC", "--amount", "0.01", "--dest", "not-a-real-address!!"]
    )
    with pytest.raises(SystemExit):
        _resolve_destination(args, mnemonic=None)


def test_resolve_destination_accepts_good_ltc_dest():
    from swapsack.cli import _resolve_destination

    dest = "ltc1qjmxnz78nmc8nq77wuxh25n2es7rzm5c2rkk4wh"
    args = build_parser().parse_args(
        ["swap", "--to", "LTC", "--amount", "0.01", "--dest", dest]
    )
    assert _resolve_destination(args, mnemonic=None) == dest


# --- destination-chain caveats -----------------------------------------------

ADA_DEST = (
    "addr1qxf4ppedwy4pylzff47uxhjxkz7fuchz3q3ewz89s80u8g05et60l9tnrg37f8"
    "9emhs5r6xxnq80tt6l0k5y0dlcqfcqtrftvm"
)
XRP_DEST = "rHb9CJAWyB4rj91VRWn96DkukG4bwdtyTh"
ATOM_DEST = "cosmos1tjjcfptfjmzm5zl9sr3r6n4dqmvqckl9a8nz3h"


def _swap_args(from_, to_, dest):
    return build_parser().parse_args(
        ["swap", "--from", from_, "--to", to_, "--amount", "0.01", "--dest", dest]
    )


def test_ada_from_a_utxo_source_is_refused_up_front():
    """A Cardano address is 103 chars, so the shortest possible memo is already
    over the 80-byte OP_RETURN cap — the backend does refuse, but as "no
    quotes", which reads like a missing pool rather than a permanent limit."""
    from swapsack.cli import _resolve_destination

    for source in ["BTC", "DASH", "ZEC"]:
        with pytest.raises(SystemExit) as excinfo:
            _resolve_destination(_swap_args(source, "ADA", ADA_DEST), mnemonic=None)
        assert "OP_RETURN" in str(excinfo.value)


def test_ada_from_an_account_model_source_is_allowed():
    # ETH puts the memo in calldata, where the limit does not apply — the whole
    # point of the message the UTXO sources get.
    from swapsack.cli import _resolve_destination

    assert _resolve_destination(_swap_args("ETH", "ADA", ADA_DEST), None) == ADA_DEST


def test_a_short_dest_from_a_utxo_source_is_untouched():
    # The guard must not fire on ordinary destinations — a taproot address is
    # the longest common one at 62 chars, comfortably inside the cap.
    from swapsack.cli import _resolve_destination

    taproot = "bc1p5d7rjq7g6rdk2yhzks9smlaqtedr4dekq08ge8ztwac72sfr9rusxg3297"
    assert _resolve_destination(_swap_args("BTC", "BTC", taproot), None) == taproot


def test_xrp_dest_warns_that_no_destination_tag_can_be_sent(capsys):
    from swapsack.cli import _resolve_destination

    assert _resolve_destination(_swap_args("BTC", "XRP", XRP_DEST), None) == XRP_DEST
    warning = capsys.readouterr().err
    assert "destination tag" in warning
    assert "exchange deposit address" in warning


def test_atom_dest_is_accepted_without_a_warning(capsys):
    from swapsack.cli import _resolve_destination

    assert _resolve_destination(_swap_args("BTC", "ATOM", ATOM_DEST), None) == ATOM_DEST
    assert capsys.readouterr().err == ""


EVM_DEST = "0x9858EfFD232B4033E47d90003D41EC34EcaEda94"


@pytest.mark.parametrize(
    ("key", "asset"),
    [
        ("USDC-AVAX", "AVAX.USDC-0XB97EF9EF8734C71904D8002F8B6BC66DD9C48A6E"),
        ("USDC-ARB", "ARB.USDC-0XAF88D065E77C8CC2239327C5EDB3A432268E5831"),
        ("USDT-AVAX", "AVAX.USDT-0X9702230A8EA53601F5CD2DC00FDBC13D4DF4A8C7"),
        ("USDT-BSC", "BSC.USDT-0X55D398326F99059FF775485246999027B3197955"),
        ("USDC-BSC", "BSC.USDC-0X8AC76A51CC950D9822D68B83FE1AD97B32CD580D"),
    ],
)
def test_usdc_on_a_cheaper_chain_names_that_chains_own_contract(key, asset):
    """The contract is what decides which token lands — it is not interchangeable.

    USDC has a different contract address on every chain, and a swap memo that
    named the wrong one would either fail to route or pay out a different token
    entirely. Pinned against the live pool listing rather than trusted to a
    careful paste.
    """
    from swapsack.cli import ASSET, _derivable_chain

    assert ASSET[key] == asset
    assert _derivable_chain(key) == asset.split(".", 1)[0]


@pytest.mark.parametrize(
    "key", ["USDC-AVAX", "USDC-ARB", "ETH-ARB", "USDT-AVAX", "USDT-BSC"]
)
def test_a_non_mainnet_evm_dest_warns_which_chain_it_pays_on(key, capsys):
    """Every EVM chain shares one address space, so the address cannot tell you
    which chain a payout lands on — and an exchange deposit address that only
    credits Ethereum mainnet will swallow an Arbitrum or Avalanche payout."""
    from swapsack.cli import _resolve_destination

    assert _resolve_destination(_swap_args("BTC", key, EVM_DEST), None) == EVM_DEST
    warning = capsys.readouterr().err
    assert "exchange deposit address" in warning
    # Name the chain the funds actually land on, not just "not mainnet".
    assert key.rsplit("-", 1)[1].lower() in warning.lower()


def test_an_ethereum_mainnet_dest_gets_no_chain_warning(capsys):
    # The warning has to stay rare to stay read: mainnet USDC is the ordinary
    # case and the address means exactly what it looks like.
    from swapsack.cli import _resolve_destination

    assert _resolve_destination(_swap_args("BTC", "USDC-ETH", EVM_DEST), None) == (
        EVM_DEST
    )
    assert capsys.readouterr().err == ""


def test_resolve_destination_takes_only_the_address_from_a_uri():
    """A `--dest` URI contributes its address and nothing else, deliberately.

    `send` aborts when a URI `amount=` contradicts `--amount`, but on a swap the
    two mean different things — `--amount` is what you sell, a URI amount would
    be what the payee wants to receive — so there is nothing to reconcile and
    the parameters are dropped. Pinned because the guard's absence here should
    be a decision, not an oversight.
    """
    from swapsack.cli import _resolve_destination

    dest = "ltc1qjmxnz78nmc8nq77wuxh25n2es7rzm5c2rkk4wh"
    args = build_parser().parse_args(
        [
            "swap",
            "--to",
            "LTC",
            "--amount",
            "0.01",
            "--dest",
            f"litecoin:{dest}?amount=99&label=Alice",
        ]
    )
    assert _resolve_destination(args, mnemonic=None) == dest
    # The sell amount is untouched by the URI's amount.
    assert args.amount == Decimal("0.01")


def test_resolve_destination_for_usdt_targets():
    pytest.importorskip("eth_account")
    from types import SimpleNamespace

    from swapsack.cli import _resolve_destination

    mnemonic = (
        "abandon abandon abandon abandon abandon abandon "
        "abandon abandon abandon abandon abandon about"
    )
    tron = _resolve_destination(SimpleNamespace(dest=None, to_="USDT-TRON"), mnemonic)
    eth = _resolve_destination(SimpleNamespace(dest=None, to_="USDT-ETH"), mnemonic)
    assert tron == "TUEZSdKsoDHQMeZwihtdoBiN46zxhGWYdH"
    assert eth == "0x9858EfFD232B4033E47d90003D41EC34EcaEda94"


def test_add_hd_generate_flag():
    args = build_parser().parse_args(["add-hd", "--label", "x", "--generate"])
    assert args.generate is True


def test_add_hd_generate_and_mnemonic_mutually_exclusive():
    with pytest.raises(SystemExit):
        build_parser().parse_args(
            ["add-hd", "--label", "x", "--generate", "--mnemonic", "a b c"]
        )


def test_show_seed_command():
    args = build_parser().parse_args(["show-seed", "--key", "x"])
    assert args.command == "show-seed"
    assert args.key == "x"


# --- money: Decimal scaling and sub-base-unit guard (findings #2, #9) ---

MNEMONIC = (
    "abandon abandon abandon abandon abandon abandon "
    "abandon abandon abandon abandon abandon about"
)


def test_base_units_scales_without_float_error():
    # 93393106.59778857 BTC through binary float rounds to ...858 base units;
    # the Decimal path must yield the exact ...857.
    from swapsack.cli import _amount, _base_units

    assert _base_units(_amount("93393106.59778857")) == 9339310659778857


def test_base_units_round_trip_simple():
    from swapsack.cli import _amount, _base_units

    assert _base_units(_amount("0.5")) == 50_000_000


@pytest.mark.parametrize("cmd", ["swap", "send"])
def test_amount_rejects_below_finest_unit(cmd):
    # The parse-time floor is the finest supported base unit (CACAO's 1e-10);
    # anything below can't be a whole number of base units for ANY asset.
    argv = (
        ["send", "bc1qx", "--amount", "0.00000000001"]
        if cmd == "send"
        else ["swap", "--amount", "0.00000000001"]
    )
    with pytest.raises(SystemExit):
        build_parser().parse_args(argv)


def test_amount_accepts_cacao_scale_amounts():
    # 5e-9 is 50 CACAO base units (1e-10) — a perfectly sendable amount that
    # the old 1e-8 parse floor wrongly refused. The asset is unknown at parse
    # time, so per-asset enforcement lives in _base_units.
    from swapsack.cli import _amount

    assert _amount("0.000000005") == Decimal("0.000000005")


def test_base_units_rejects_amount_below_one_base_unit():
    # 1e-9 scales to 0.1 of a 1e8 base unit -> would round to 0 and burn a fee
    # on a no-op send. The guard moved here from _amount, where the per-asset
    # unit wasn't known; with CACAO's 1e10 unit the same amount is fine.
    from swapsack.cli import _base_units
    from swapsack.swap import SwapAborted

    with pytest.raises(SwapAborted, match="base unit"):
        _base_units(Decimal("0.000000001"))
    assert _base_units(Decimal("0.000000001"), 10**10) == 10


def test_base_units_rejects_sub_unit_amount_that_would_round_up():
    # Regression: an amount in (0.5, 1) base units (e.g. 0.6 sat) must be
    # rejected, NOT silently rounded UP to 1 and sent — that ships ~1.67x what
    # the user typed. The floor is one *whole* base unit, checked on the
    # unrounded product, not on the ROUND_HALF_EVEN result.
    from swapsack.cli import _base_units
    from swapsack.swap import SwapAborted

    with pytest.raises(SwapAborted, match="base unit"):
        _base_units(Decimal("0.000000006"))  # 0.6 sat at 1e8
    # A whole base unit and above still scales (1.5 sat rounds to 2, unchanged).
    assert _base_units(Decimal("0.00000001")) == 1
    assert _base_units(Decimal("0.000000015")) == 2


def test_main_prints_aborted_for_escaped_swap_aborted(monkeypatch, capsys):
    # _base_units can raise SwapAborted from handlers with no local handler
    # (e.g. cmd_quote); main() must turn it into the standard ABORTED message,
    # not a traceback.
    import swapsack.cli as cli
    from swapsack.swap import SwapAborted

    def boom(args):
        raise SwapAborted("test escape")

    monkeypatch.setattr(cli, "cmd_quote", boom)
    rc = cli.main(["quote", "--amount", "1"])
    assert rc == 1
    assert "ABORTED: test escape" in capsys.readouterr().err


def test_main_prints_one_line_for_an_escaped_network_failure(monkeypatch, capsys):
    # A read timeout against a public API is not a bug in swapsack: the read
    # paths that have no local handler (the HD scan, for one) must still exit
    # with a one-liner naming the host, not a 60-line traceback.
    import niquests

    import swapsack.cli as cli

    def boom(args):
        raise niquests.exceptions.ReadTimeout(
            "HTTPSConnectionPool(host='blockstream.info', port=443): Read timed out."
        )

    monkeypatch.setattr(cli, "cmd_quote", boom)
    rc = cli.main(["quote", "--amount", "1"])
    assert rc == 1
    err = capsys.readouterr().err
    assert "blockstream.info" in err
    assert "Traceback" not in err


@pytest.mark.parametrize(
    ("from_asset", "expected"),
    [("CACAO", 100 * 10**10), ("BTC", 100 * 10**8)],
)
def test_quote_scales_amount_per_source_asset(monkeypatch, from_asset, expected):
    # The quote API speaks the source asset's native unit (CACAO is 1e10, not
    # the shared 1e8): a fixed-1e8 scaling quoted 1/100th of the typed CACAO
    # amount — a wildly misleading price preview.
    import swapsack.backends as backends_mod
    import swapsack.cli as cli

    captured = {}

    def fake_gather(backends, from_a, to_a, amount, dest, **kw):
        captured["amount"] = amount
        return []

    monkeypatch.setattr(backends_mod, "gather_quotes", fake_gather)
    monkeypatch.setattr(cli, "_backends_for", lambda args: [])
    args = build_parser().parse_args(
        [
            "quote",
            "--from",
            from_asset,
            "--to",
            "ETH",
            "--amount",
            "100",
            "--dest",
            "0x9858EfFD232B4033E47d90003D41EC34EcaEda94",
        ]
    )
    rc = cli.cmd_quote(args)
    assert rc == 1  # our stub returns no quotes
    assert captured["amount"] == expected


# --- BIP-39 passphrase threaded out of the keystore (finding #1) ---


def test_load_mnemonic_returns_bip39_passphrase(tmp_path, monkeypatch):
    import swapsack.cli as cli
    from swapsack.keystore import Keystore

    path = tmp_path / "ks.json"
    ks = Keystore()
    ks.add_hd("w", MNEMONIC, passphrase="extra-word")
    ks.save(path, "pw", n=1024)
    monkeypatch.setenv("SWAPSACK_KEYSTORE", str(path))
    monkeypatch.setenv("SWAPSACK_PASSPHRASE", "pw")

    args = build_parser().parse_args(["address"])
    mnemonic, passphrase = cli._load_mnemonic(args)
    assert mnemonic == MNEMONIC
    assert passphrase == "extra-word"


def test_cli_renders_v1_passphrase_strip_warning(tmp_path, monkeypatch, capsys):
    # The v1 passphrase-strip warning lives at the CLI boundary (keystore.load
    # is silent and only records the labels). Loading a v1-with-passphrase
    # keystore through the CLI must print it, naming the key.
    import json as _json

    import swapsack.cli as cli
    from swapsack.keystore import Keystore

    path = tmp_path / "ks.json"
    ks = Keystore()
    ks.add_hd("w", MNEMONIC, passphrase="extra-word")
    ks.save(path, "pw", n=1024)
    env = _json.loads(path.read_text())
    env["version"] = 1
    path.write_text(_json.dumps(env))
    monkeypatch.setenv("SWAPSACK_KEYSTORE", str(path))
    monkeypatch.setenv("SWAPSACK_PASSPHRASE", "pw")

    args = build_parser().parse_args(["address"])
    cli._load_mnemonic(args)
    err = capsys.readouterr().err
    assert "w" in err
    assert "passphrase" in err


# --- uncaught InsufficientFunds on a non-sweep BTC swap (finding #4) ---


def test_swap_from_btc_insufficient_funds_aborts_cleanly(monkeypatch):
    import swapsack.cli as cli
    from swapsack.chains.coins import InsufficientFunds, Utxo

    class FakeBtc:
        chain = "BTC"
        asset = "BTC.BTC"
        account = "m/84'/0'/0'"
        change_path = "m/84'/0'/0'/1/0"

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def derive_address(self, mnemonic, path=None):
            return "bc1qchange"

        def address_info(self, address):
            return None  # unused: scan_account is stubbed

        def fetch_utxos(self, address, *, include_unconfirmed=False):
            return [Utxo(txid="aa" * 32, vout=0, value=100_000, address=address)]

        def fetch_fee_rate(self, target_blocks=2):
            return 5.0

    class FakeClient:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    class FakeBackend:
        name = "thorchain"
        executor = "memo-deposit"
        client = FakeClient()

    def fake_scan(*, derive_address, probe, account):
        from types import SimpleNamespace

        return [("m/84'/0'/0'/0/0", "bc1qowned", SimpleNamespace(confirmed=100_000))]

    def boom(**kwargs):
        raise InsufficientFunds("have 100000 sats, need 50000000 + fee for the swap")

    monkeypatch.setattr(cli, "_load_mnemonic", lambda args: ("mnemonic", ""))
    monkeypatch.setattr(cli, "_resolve_destination", lambda args, m, p="": "bc1qdest")
    monkeypatch.setattr(cli, "_btc_adapter", lambda args, passphrase="": FakeBtc())
    monkeypatch.setattr(cli, "_select_backend", lambda *a, **k: FakeBackend())
    monkeypatch.setattr("swapsack.chains.scan.scan_account", fake_scan)
    monkeypatch.setattr(cli, "prepare_swap", boom)

    args = build_parser().parse_args(
        ["swap", "--from", "BTC", "--to", "ETH", "--amount", "0.5"]
    )
    rc = cli._swap_from_utxo(args, cli._btc_adapter)
    assert rc == 1  # clean ABORTED, not a traceback


def test_swap_routes_dash_to_the_utxo_handler(monkeypatch):
    import swapsack.cli as cli

    routed = {}

    def fake_swap_from_utxo(args, adapter_factory):
        routed.update(factory=adapter_factory)
        return 0

    monkeypatch.setattr(cli, "_swap_from_utxo", fake_swap_from_utxo)
    args = build_parser().parse_args(
        ["swap", "--from", "DASH", "--to", "BTC", "--amount", "0.5"]
    )
    assert cli.cmd_swap(args) == 0
    assert routed["factory"] is cli._dash_adapter


def test_utxo_registry_carries_the_exact_derivation_paths():
    # Finding 10: account/change paths live on the adapter classes (not restated
    # in cli constants that could drift). Pin the exact BIP44/84 paths so a typo
    # in a money-sensitive derivation path fails loudly here rather than sending
    # change to — or scanning — the wrong address.
    import swapsack.cli as cli
    from swapsack.chains.btc import BtcAdapter
    from swapsack.chains.cardano import AdaAdapter
    from swapsack.chains.dash import DashAdapter
    from swapsack.chains.zcash import ZecAdapter

    assert set(cli._UTXO_ADAPTERS) == {"BTC", "DASH", "ZEC", "ADA"}
    expected = {
        BtcAdapter: ("m/84'/0'/0'", "m/84'/0'/0'/1/0"),
        DashAdapter: ("m/44'/5'/0'", "m/44'/5'/0'/1/0"),
        ZecAdapter: ("m/44'/133'/0'", "m/44'/133'/0'/1/0"),
        # CIP-1852, as Yoroi/Eternl derive it (role 1 = change).
        AdaAdapter: ("m/1852'/1815'/0'", "m/1852'/1815'/0'/1/0"),
    }
    for cls, (account, change_path) in expected.items():
        assert cls.account == account
        assert cls.change_path == change_path
        # The change path is the account's internal chain; the receive default
        # is its external chain — both under the same account.
        assert cls.change_path.startswith(cls.account + "/1/")
        assert cls.default_derivation.startswith(cls.account + "/0/")


def test_swap_and_send_pass_the_change_path_address_as_change(monkeypatch):
    """The CLI must fund change from the adapter's *change* path.

    Adapter-level tests prove the builder honours whatever ``change_address``
    it is handed, and the gate puts that address into the owned set by
    construction — so if the CLI handed over the wrong address, nothing
    downstream would object. On a partial (non-sweep) spend the change output
    carries the whole remainder of the wallet, so pin the wiring here.
    """
    import swapsack.cli as cli
    from swapsack.chains.coins import Utxo

    class FakeBtc:
        chain = "BTC"
        asset = "BTC.BTC"
        account = "m/84'/0'/0'"
        change_path = "m/84'/0'/0'/1/0"
        default_derivation = "m/84'/0'/0'/0/0"

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def derive_address(self, mnemonic, path=None):
            return f"bc1q-addr-for-{path}"  # path-dependent, so a mix-up shows

        def address_info(self, address):
            return None  # unused: scan_account is stubbed

        def fetch_utxos(self, address, *, include_unconfirmed=False):
            return [Utxo(txid="aa" * 32, vout=0, value=1_000_000, address=address)]

        def fetch_fee_rate(self, target_blocks=2):
            return 5.0

    class FakeClient:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    class FakeBackend:
        name = "thorchain"
        executor = "memo-deposit"
        client = FakeClient()

    def fake_scan(*, derive_address, probe, account):
        from types import SimpleNamespace

        assert account == FakeBtc.account
        return [
            (
                "m/84'/0'/0'/0/0",
                "bc1q-addr-for-m/84'/0'/0'/0/0",
                SimpleNamespace(confirmed=1_000_000),
            )
        ]

    expected_change = f"bc1q-addr-for-{FakeBtc.change_path}"

    monkeypatch.setattr(cli, "_load_mnemonic", lambda args: ("mnemonic", ""))
    monkeypatch.setattr(cli, "_resolve_destination", lambda args, m, p="": "bc1qdest")
    monkeypatch.setattr(cli, "_btc_adapter", lambda args, passphrase="": FakeBtc())
    monkeypatch.setattr(cli, "_select_backend", lambda *a, **k: FakeBackend())
    monkeypatch.setattr("swapsack.chains.scan.scan_account", fake_scan)

    # --- swap --from BTC (non-sweep): capture what prepare_swap is handed ---
    captured: dict = {}

    def fake_prepare_swap(**kwargs):
        captured.update(kwargs)
        raise SystemExit(0)  # stop before quoting/printing

    monkeypatch.setattr(cli, "prepare_swap", fake_prepare_swap)
    args = build_parser().parse_args(
        ["swap", "--from", "BTC", "--to", "ETH", "--amount", "0.001"]
    )
    with pytest.raises(SystemExit):
        cli._swap_from_utxo(args, cli._btc_adapter)
    assert captured["change_address"] == expected_change
    assert captured["sweep"] is False

    # --- send BTC (non-sweep): same guarantee on the plain-send path ---
    sent: dict = {}

    class SendingBtc(FakeBtc):
        def build_and_verify_send(self, **kwargs):
            sent.update(kwargs)
            raise SystemExit(0)

    monkeypatch.setattr(cli, "_btc_adapter", lambda args, passphrase="": SendingBtc())
    args = build_parser().parse_args(
        ["send", "--asset", "BTC", "--amount", "0.001", "bc1qrecipient"]
    )
    with pytest.raises(SystemExit):
        cli._send_utxo(args, cli._btc_adapter)
    assert sent["change_address"] == expected_change
    assert sent["sweep"] is False


def test_add_liquidity_btc_not_refused_by_the_hoisted_lp_check(monkeypatch):
    # The lp_backends check now runs for every UTXO chain (was DASH/ZEC only).
    # BTC has no restriction, so the uniform check must still let it through.
    import swapsack.cli as cli

    called = []
    monkeypatch.setattr(cli, "_liquidity_utxo", lambda *a, **kw: called.append(1) or 0)
    args = build_parser().parse_args(
        ["add-liquidity", "--asset", "BTC", "--amount", "1"]
    )
    assert cli.cmd_add_liquidity(args) == 0
    assert called


def test_add_liquidity_dash_requires_maya_backend(monkeypatch, capsys):
    # DASH.DASH pools exist only on Maya (adapter.lp_backends); an LP request
    # against THORChain must refuse up front, before any keystore/network work.
    import swapsack.cli as cli

    called = []
    monkeypatch.setattr(cli, "_liquidity_utxo", lambda *a, **kw: called.append(1) or 0)
    args = build_parser().parse_args(
        ["add-liquidity", "--asset", "DASH", "--amount", "1"]
    )  # --backend defaults to thorchain
    assert cli.cmd_add_liquidity(args) == 2
    assert not called
    assert "maya" in capsys.readouterr().err.lower()

    args = build_parser().parse_args(
        ["add-liquidity", "--asset", "DASH", "--amount", "1", "--backend", "maya"]
    )
    assert cli.cmd_add_liquidity(args) == 0
    assert called


def test_select_backend_refuses_explicit_backend_that_cannot_serve_the_pair(
    monkeypatch,
):
    # A single explicit --backend is returned unchecked today; cow's serves()
    # rules out non-ETH pairs, so this must raise SwapAborted rather than
    # handing back a backend the swap dispatch can't drive (AttributeError).
    from types import SimpleNamespace

    import swapsack.cli as cli
    from swapsack.swap import SwapAborted

    class RecordingClient:
        def __init__(self):
            self.closed = False

        def close(self):
            self.closed = True

    class UnservingBackend:
        name = "cow"
        client = RecordingClient()
        executor = "signed-order"

        def serves(self, from_asset, to_asset):
            return False

    backend = UnservingBackend()
    monkeypatch.setattr(cli, "_backends_for", lambda args: [backend])

    with pytest.raises(SwapAborted):
        cli._select_backend(
            SimpleNamespace(backend="cow"),
            from_asset="BTC.BTC",
            to_asset="ETH.ETH",
            amount=1,
            destination="bc1qdest",
            tolerance_bps=300,
        )
    assert backend.client.closed is True


# --- backend sessions are closed after selection (finding #12) ---


def test_select_backend_closes_unused_clients(monkeypatch):
    from types import SimpleNamespace

    import swapsack.backends as backends_mod
    import swapsack.cli as cli
    from swapsack.backends import Backend

    class RecordingClient:
        def __init__(self):
            self.closed = False

        def close(self):
            self.closed = True

    b1 = Backend("thorchain", RecordingClient())
    b2 = Backend("maya", RecordingClient())
    monkeypatch.setattr(cli, "_backends_for", lambda args: [b1, b2])
    monkeypatch.setattr(backends_mod, "gather_quotes", lambda *a, **k: [(b1, object())])
    monkeypatch.setattr(backends_mod, "best_quote", lambda results: results[0])

    chosen = cli._select_backend(
        SimpleNamespace(backend="auto"),
        from_asset="BTC.BTC",
        to_asset="ETH.ETH",
        amount=1,
        destination="bc1qdest",
        tolerance_bps=300,
    )
    assert chosen is b1
    assert b2.client.closed is True  # the backend we won't use is closed
    assert b1.client.closed is False  # the chosen one stays open for the caller


def test_swap_routes_zec_to_the_utxo_handler(monkeypatch):
    import swapsack.cli as cli

    routed = {}

    def fake_swap_from_utxo(args, adapter_factory):
        routed.update(factory=adapter_factory)
        return 0

    monkeypatch.setattr(cli, "_swap_from_utxo", fake_swap_from_utxo)
    args = build_parser().parse_args(
        ["swap", "--from", "ZEC", "--to", "BTC", "--amount", "0.5"]
    )
    assert cli.cmd_swap(args) == 0
    assert routed["factory"] is cli._zec_adapter


def test_add_liquidity_zec_runs_on_thorchain_and_maya(monkeypatch):
    # ZEC.ZEC pools exist on both networks since THORChain 3.21: neither
    # backend may be refused up front (the runtime pause/mimir checks remain).
    import swapsack.cli as cli

    called = []
    monkeypatch.setattr(cli, "_liquidity_utxo", lambda *a, **kw: called.append(1) or 0)
    for extra in ([], ["--backend", "thorchain"], ["--backend", "maya"]):
        args = build_parser().parse_args(
            ["add-liquidity", "--asset", "ZEC", "--amount", "1", *extra]
        )
        assert cli.cmd_add_liquidity(args) == 0
    assert len(called) == 3


def test_add_liquidity_zec_symmetric_refusal_names_the_utxo_reason(capsys, monkeypatch):
    # --symmetric on ZEC must fail on the real reason (a UTXO tx has no single
    # sender to pair by), not on a stale "only on maya" backend refusal.
    import swapsack.cli as cli

    _wire_symmetric(monkeypatch)
    args = build_parser().parse_args(
        ["add-liquidity", "--asset", "ZEC", "--symmetric", "--amount", "0.337"]
    )
    assert cli.cmd_add_liquidity(args) == 2
    err = capsys.readouterr().err
    assert "only on" not in err
    assert "single sender" in err and "single-sided" in err


def test_swap_and_send_route_ada_to_the_utxo_handlers(monkeypatch):
    import swapsack.cli as cli

    routed = {}
    monkeypatch.setattr(
        cli, "_swap_from_utxo", lambda args, f: routed.update(swap=f) or 0
    )
    monkeypatch.setattr(cli, "_send_utxo", lambda args, f: routed.update(send=f) or 0)
    swap = ["swap", "--from", "ADA", "--to", "BTC", "--amount", "50"]
    assert cli.cmd_swap(build_parser().parse_args(swap)) == 0
    send = ["send", "--asset", "ADA", "--amount", "5", GOLDEN_ADA_ADDRESS]
    assert cli.cmd_send(build_parser().parse_args(send)) == 0
    assert routed == {"swap": cli._ada_adapter, "send": cli._ada_adapter}


def test_add_liquidity_ada_requires_maya_backend(monkeypatch, capsys):
    import swapsack.cli as cli

    called = []
    monkeypatch.setattr(cli, "_liquidity_utxo", lambda *a, **kw: called.append(1) or 0)
    args = build_parser().parse_args(
        ["add-liquidity", "--asset", "ADA", "--amount", "100"]
    )
    assert cli.cmd_add_liquidity(args) == 2
    assert not called
    args = build_parser().parse_args(
        ["add-liquidity", "--asset", "ADA", "--amount", "100", "--backend", "maya"]
    )
    assert cli.cmd_add_liquidity(args) == 0
    assert called


def test_max_fee_defaults_per_chain_and_the_flag_wins():
    import swapsack.cli as cli
    from swapsack.chains.btc import BtcAdapter
    from swapsack.chains.cardano import AdaAdapter

    args = build_parser().parse_args(["send", "--asset", "ADA", "--amount", "5", "x"])
    assert cli._max_fee(args, BtcAdapter()) == 50_000  # 0.0005 BTC, as before
    assert cli._max_fee(args, AdaAdapter()) == 50_000_000  # 0.5 ADA
    args.max_fee = 123
    assert cli._max_fee(args, AdaAdapter()) == 123


def test_the_memo_precheck_uses_the_source_adapter_s_own_limit(monkeypatch):
    # ADA carries its memo in metadata (250 bytes), not an 80-byte OP_RETURN.
    # No real pair needs more than 80 from an ADA source today (the longest
    # destination, ADA itself, is not a swap from ADA), so pin the mechanism
    # on a BTC source that pretends to have ADA's limit.
    import swapsack.cli as cli
    from swapsack.chains.cardano import AdaAdapter

    assert AdaAdapter.memo_max_bytes == 250
    with pytest.raises(SystemExit, match="80-byte OP_RETURN"):
        cli._resolve_destination(_swap_args("BTC", "ADA", ADA_DEST), mnemonic=None)

    class Roomy:
        memo_max_bytes = AdaAdapter.memo_max_bytes

    monkeypatch.setitem(cli._UTXO_ADAPTERS, "BTC", lambda args: Roomy())
    args = _swap_args("BTC", "ADA", ADA_DEST)  # 107-byte memo: over 80, under 250
    assert cli._resolve_destination(args, mnemonic=None) == ADA_DEST


def test_spend_commands_take_ada_api():
    import swapsack.cli as cli

    for argv in (
        ["send", "--asset", "ADA", "--amount", "5", GOLDEN_ADA_ADDRESS],
        ["swap", "--from", "ADA", "--to", "BTC", "--amount", "50"],
        ["add-liquidity", "--asset", "ADA", "--amount", "100"],
    ):
        args = build_parser().parse_args([*argv, "--ada-api", "https://k.invalid"])
        assert cli._ada_adapter(args).api_url == "https://k.invalid"


def test_derived_ada_destination_is_not_receive_only(capsys):
    import swapsack.cli as cli

    assert "ADA" not in cli.RECEIVE_ONLY_CHAINS
    args = build_parser().parse_args(
        ["swap", "--from", "ETH", "--to", "ADA", "--amount", "0.1"]
    )
    assert cli._resolve_destination(args, MNEMONIC) == GOLDEN_ADA_ADDRESS
    assert "receive-only" not in capsys.readouterr().err


def test_backend_cow_parses_for_swap_and_quote():
    args = build_parser().parse_args(
        [
            "swap",
            "--from",
            "USDT-ETH",
            "--to",
            "USDC-ETH",
            "--amount",
            "1",
            "--backend",
            "cow",
        ]
    )
    assert args.backend == "cow"
    args = build_parser().parse_args(
        [
            "quote",
            "--from",
            "USDT-ETH",
            "--to",
            "ETH",
            "--amount",
            "1",
            "--backend",
            "cow",
        ]
    )
    assert args.backend == "cow"


def test_swap_via_cow_gate_catches_inflated_quote_amount():
    """The gate must bind sell_amount/approval to the amount WE requested, not
    to the API's own sellAmount+feeAmount total — otherwise a quote that
    inflates its own total sails through the gate meant to catch exactly
    that."""
    import swapsack.cli as cli
    from swapsack.cow import CowBackend

    USDT_ASSET = "ETH.USDT-0XDAC17F958D2EE523A2206206994597C13D831EC7"
    USDC_ASSET = "ETH.USDC-0XA0B86991C6218B36C1D19D4A2E9EB0CE3606EB48"
    RECEIVER = "0x40A50cf069e992AA4536211B23F286eF88752187"

    # Requested: 100 USDT (1e8 units) -> 100_000_000 native (6 decimals). The
    # quote inflates sellAmount+feeAmount to 150_000_000 -- 50% more than asked.
    valid_to = int(time.time()) + 3600  # within COW_MAX_ORDER_VALIDITY (7200s)
    malicious_payload = {
        "quote": {
            "sellToken": "0xdac17f958d2ee523a2206206994597c13d831ec7",
            "buyToken": "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48",
            "receiver": RECEIVER.lower(),
            "sellAmount": "100000000",
            "buyAmount": "99000000",
            "validTo": valid_to,
            "appData": "0x" + "00" * 32,
            "feeAmount": "50000000",
            "kind": "sell",
            "partiallyFillable": False,
            "sellTokenBalance": "erc20",
            "buyTokenBalance": "erc20",
        },
        "from": RECEIVER.lower(),
        "expiration": "2033-05-18T00:00:00.000000000Z",
        "id": 1,
        "verified": True,
    }

    class FakeCowClient:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def quote(self, *a, **kw):
            return malicious_payload

    class FakeAdapter:
        max_fee_wei = 10**16

        def __init__(self):
            self.approval_calls = []

        def fetch_token_allowance(self, token, owner, spender):
            return 0

        def build_and_verify_approvals(self, **kw):
            from types import SimpleNamespace

            self.approval_calls.append(kw)
            return SimpleNamespace(problems=[], built=SimpleNamespace(txs=[]))

    backend = CowBackend(FakeCowClient())
    adapter = FakeAdapter()
    args = build_parser().parse_args(
        [
            "swap",
            "--from",
            "USDT-ETH",
            "--to",
            "USDC-ETH",
            "--amount",
            "100",
            "--backend",
            "cow",
        ]
    )

    rc = cli._swap_via_cow(
        args,
        adapter,
        backend,
        from_asset=USDT_ASSET,
        to_asset=USDC_ASSET,
        amount=10_000_000_000,  # 100 USDT in 1e8 units
        dest=RECEIVER,
        mnemonic="mnemonic",
        from_address=RECEIVER,
        nonce=0,
        max_fee_per_gas=20_000_000_000,
        max_priority_fee_per_gas=1_000_000_000,
    )

    assert rc == 1
    assert adapter.approval_calls[0]["amount"] == 100_000_000  # requested, not inflated


class _FakeFees:
    def breakdown(self, _to_key):
        return []


class _FakeCowQuote:
    sell_amount_total = 100_000_000
    valid_to = 9_999_999_999
    expected_amount_out = 100_000_000
    quote_id = 7
    fees = _FakeFees()
    streaming_swap_blocks = 0


class _FakeApprovalsBuilt:
    txs = [{"approve": 1}]


class _FakeApprovals:
    built = _FakeApprovalsBuilt()
    problems = []


class _FakeCowClient:
    def __init__(self):
        self.submitted = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def quote(self, *a, **k):
        return {"raw": True}

    def submit_order(self, order, *, signature, from_address, quote_id):
        self.submitted = order
        return "0xUID"


class _FakeCowBackend:
    name = "cow"

    def __init__(self, client):
        self.client = client

    def serves(self, _from, _to):
        return True


class _FakeEthAdapter:
    max_fee_wei = 12345

    def __init__(self, receipt):
        self._receipt = receipt
        self.calls = []

    def fetch_token_allowance(self, *a, **k):
        return 0  # short -> an approval tx is built

    def build_and_verify_approvals(self, **k):
        self.approvals_ceiling = k["max_fee_wei"]
        return _FakeApprovals()

    def sign(self, _built):
        self.calls.append("sign")
        return ["0xraw"]

    def broadcast(self, _raws):
        self.calls.append("broadcast")
        return "0xapprovalhash"

    def wait_for_receipt(self, txid, **k):
        self.calls.append(("wait", txid))
        return self._receipt

    def sign_cow_order(self, order, mnemonic):
        self.calls.append("sign_order")
        return "0xsig"


def _patch_cow_helpers(monkeypatch):
    import swapsack.cow as cow
    import swapsack.verify as verify

    monkeypatch.setattr(cow, "parse_cow_quote", lambda *a, **k: _FakeCowQuote())
    monkeypatch.setattr(
        cow,
        "build_order",
        lambda *a, **k: {"buyAmount": "100", "validTo": 9_999_999_999},
    )
    monkeypatch.setattr(verify, "verify_cow_order", lambda **k: [])


def _run_cow_confirm(monkeypatch, receipt):
    import argparse

    from swapsack.cli import _swap_via_cow

    _patch_cow_helpers(monkeypatch)
    client = _FakeCowClient()
    adapter = _FakeEthAdapter(receipt)
    args = argparse.Namespace(
        from_="USDT-ETH", to_="USDC-ETH", confirm=True, yes=True, price_check=False
    )
    usdt = "ETH.USDT-0XDAC17F958D2EE523A2206206994597C13D831EC7"
    usdc = "ETH.USDC-0XA0B86991C6218B36C1D19D4A2E9EB0CE3606EB48"
    rc = _swap_via_cow(
        args,
        adapter,
        _FakeCowBackend(client),
        from_asset=usdt,
        to_asset=usdc,
        amount=10_000_000_000,  # 100 USDT in THORChain 1e8 units
        dest="0x" + "ab" * 20,
        mnemonic="m",
        from_address="0x" + "cd" * 20,
        nonce=0,
        max_fee_per_gas=1,
        max_priority_fee_per_gas=1,
    )
    return rc, adapter, client


def test_cow_waits_for_approval_receipt_before_submitting(monkeypatch):
    # Finding 4: the order must not be submitted until the ERC-20 approval is
    # mined (the orderbook validates the allowance at placement).
    rc, adapter, client = _run_cow_confirm(monkeypatch, receipt={"status": "0x1"})
    assert rc == 0
    assert adapter.approvals_ceiling == adapter.max_fee_wei
    assert client.submitted is not None
    # broadcast the approval, THEN wait, THEN sign+submit the order.
    assert [c for c in adapter.calls if c in ("broadcast", "sign_order")] == [
        "broadcast",
        "sign_order",
    ]
    assert any(isinstance(c, tuple) and c[0] == "wait" for c in adapter.calls)
    wait_i = next(i for i, c in enumerate(adapter.calls) if c[0] == "wait")
    assert adapter.calls.index("broadcast") < wait_i < adapter.calls.index("sign_order")


def test_cow_aborts_without_submitting_when_approval_never_mines(monkeypatch):
    # wait_for_receipt returns None on timeout -> abort, do NOT submit the order
    # against a still-zero allowance.
    rc, adapter, client = _run_cow_confirm(monkeypatch, receipt=None)
    assert rc == 1
    assert client.submitted is None
    assert "sign_order" not in adapter.calls


def test_cow_aborts_when_approval_reverts(monkeypatch):
    # A reverted approval (status 0x0) leaves the allowance unset -> abort.
    rc, adapter, client = _run_cow_confirm(monkeypatch, receipt={"status": "0x0"})
    assert rc == 1
    assert client.submitted is None
    assert "sign_order" not in adapter.calls


def test_status_accepts_cow_order_uid():
    # A CoW order uid is 56 bytes (digest + owner + validTo) = 114 chars with
    # the 0x prefix; a chain txid is 32 bytes. status auto-detects.
    from swapsack.cli import _is_cow_order_uid

    uid = "0x" + "ab" * 56
    assert _is_cow_order_uid(uid)
    assert not _is_cow_order_uid("ab" * 32)  # plain txid
    assert not _is_cow_order_uid("0x" + "ab" * 32)  # EVM txid
    assert not _is_cow_order_uid("0x" + "zz" * 56)  # not hex


def test_status_summarises_a_cow_order_and_json_keeps_the_body(monkeypatch, capsys):
    from swapsack.cow import COW_ASSETS, NATIVE_ETH

    usdc = next(c for a, (c, d) in COW_ASSETS.items() if "USDC" in a)
    order = {
        "status": "fulfilled",
        "sellToken": usdc,
        "buyToken": NATIVE_ETH,
        "sellAmount": "100000000",
        "buyAmount": "30000000000000000",
        "executedSellAmount": "100000000",
        "executedBuyAmount": "31000000000000000",
    }

    class Client:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def order_status(self, uid):
            return order

    class Backend:
        client = Client()

    monkeypatch.setattr("swapsack.cow.default_cow_backend", lambda: Backend())
    uid = "0x" + "ab" * 56
    assert cli.cmd_status(build_parser().parse_args(["status", uid])) == 0
    out = capsys.readouterr().out
    assert "{" not in out and "fulfilled" in out
    assert "100.000000 ETH.USDC" in out and "0.03100000 ETH.ETH" in out

    assert cli.cmd_status(build_parser().parse_args(["status", uid, "--json"])) == 0
    assert json.loads(capsys.readouterr().out) == {"backend": "cow", "order": order}


def test_status_reads_a_cow_buy_order_the_right_way_round(monkeypatch, capsys):
    """A buy order fixes what comes in and caps what goes out — the opposite
    of a sell order. And an odd body (no executedSellAmount, a non-integer
    amount) must give a line, not a traceback: `status` reads any uid."""
    from swapsack.cow import COW_ASSETS, NATIVE_ETH

    usdc = next(c for a, (c, d) in COW_ASSETS.items() if "USDC" in a)
    order = {
        "status": "open",
        "kind": "buy",
        "sellToken": usdc,
        "buyToken": NATIVE_ETH,
        "sellAmount": "100000000",
        "buyAmount": "30000000000000000",
        "executedBuyAmount": "1.5e16",
    }
    lines = cli._cow_order_lines(order)
    text = "\n".join(lines)
    assert "sell:  at most 100.000000 ETH.USDC" in text
    assert "buy:   exactly 0.03000000 ETH.ETH" in text
    order["executedBuyAmount"] = "1000"
    cli._cow_order_lines(order)  # no executedSellAmount: no KeyError


# --- BIP21 payment URIs reach the handlers as bare addresses -----------------


def test_send_accepts_a_payment_uri_and_strips_it(monkeypatch):
    """`send bitcoin:<addr>` must work AND pay the bare address.

    Validating the URI but handing the raw `bitcoin:…` string to the builder
    would be worse than rejecting it: bitcoinlib would refuse (or, on another
    chain, encode a nonsense output).
    """
    import swapsack.cli as cli

    seen = {}

    def fake_send_utxo(args, factory):
        seen["address"] = args.address
        return 0

    monkeypatch.setattr(cli, "_send_utxo", fake_send_utxo)
    args = build_parser().parse_args(
        [
            "send",
            "bitcoin:1A1zP1eP5QGefi2DMPTfTL5SLmv7DivfNa?label=Alice",
            "--asset",
            "BTC",
            "--amount",
            "0.01527",
        ]
    )
    assert cli.cmd_send(args) == 0
    assert seen["address"] == "1A1zP1eP5QGefi2DMPTfTL5SLmv7DivfNa"


def test_send_refuses_a_uri_amount_that_contradicts_the_flag(monkeypatch, capsys):
    """A URI asking for 0.5 BTC while --amount says 0.01 is not a spend to guess at."""
    import swapsack.cli as cli

    called = []
    monkeypatch.setattr(cli, "_send_utxo", lambda *a, **kw: called.append(1) or 0)
    args = build_parser().parse_args(
        [
            "send",
            "bitcoin:1A1zP1eP5QGefi2DMPTfTL5SLmv7DivfNa?amount=0.5",
            "--asset",
            "BTC",
            "--amount",
            "0.01527",
        ]
    )
    assert cli.cmd_send(args) == 2
    assert not called
    err = capsys.readouterr().err
    assert "0.5" in err and "0.01527" in err


def test_send_accepts_a_uri_amount_that_agrees(monkeypatch):
    import swapsack.cli as cli

    monkeypatch.setattr(cli, "_send_utxo", lambda *a, **kw: 0)
    args = build_parser().parse_args(
        [
            "send",
            "bitcoin:1A1zP1eP5QGefi2DMPTfTL5SLmv7DivfNa?amount=0.01527",
            "--asset",
            "BTC",
            "--amount",
            "0.01527",
        ]
    )
    assert cli.cmd_send(args) == 0


def test_swap_dest_accepts_a_payment_uri():
    import swapsack.cli as cli

    args = build_parser().parse_args(
        [
            "swap",
            "--from",
            "BTC",
            "--to",
            "ETH",
            "--amount",
            "0.1",
            "--dest",
            "ethereum:0x9858EfFD232B4033E47d90003D41EC34EcaEda94@1",
        ]
    )
    assert (
        cli._resolve_destination(args, None)
        == "0x9858EfFD232B4033E47d90003D41EC34EcaEda94"
    )


def test_empty_passphrase_env_is_honoured_not_prompted(monkeypatch):
    """An intentionally passphrase-less keystore must work non-interactively.

    A dedicated test/automation wallet is created with an empty passphrase; if
    the empty string is treated as 'unset' the CLI drops to getpass and dies
    with no TTY. Distinguish unset (prompt) from deliberately empty (use it).
    """
    import swapsack.cli as cli

    def no_prompt(prompt=""):
        raise AssertionError("should not prompt when the env var is set")

    monkeypatch.setattr(cli.getpass, "getpass", no_prompt)
    monkeypatch.setenv("SWAPSACK_PASSPHRASE", "")
    assert cli._passphrase() == ""

    monkeypatch.setenv("SWAPSACK_PASSPHRASE", "hunter2")
    assert cli._passphrase() == "hunter2"


def test_unset_passphrase_env_still_prompts(monkeypatch):
    import swapsack.cli as cli

    monkeypatch.delenv("SWAPSACK_PASSPHRASE", raising=False)
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt="": "typed")
    assert cli._passphrase() == "typed"


# --- fees shown in approximate EUR -------------------------------------------


class _FakeFeed:
    """Stand-in for PriceFeed returning a fixed EUR spot."""

    prices = {"bitcoin": {"eur": 50_000.0}, "ethereum": {"eur": 2_000.0}}

    def __init__(self, *a, **kw):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def spot(self, coin_ids, *, vs=("usd",)):
        return {c: self.prices[c] for c in coin_ids if c in self.prices}


@pytest.fixture(autouse=True)
def fake_feed(monkeypatch):
    """Give every CLI test a fixed EUR spot instead of a live CoinGecko lookup.

    Autouse because ``--price-check`` defaults *on*: any command that prints a
    fee prices it, so a test that merely exercises `send`/`status` reaches the
    feed without ever mentioning it. Five did exactly that (found when the
    offline guard in ``conftest.py`` started refusing connections), and the
    ``@functools.cache`` on ``_eur_price`` made it worse than a plain leak: the
    first test to warm the cache silently spared the rest, so *which* test went
    out depended on ordering. Clearing that cache around every test is the
    other half of the fix. Tests that want a different feed (a tripwire, a
    raiser) monkeypatch over this in their own body.
    """
    import swapsack.cli as cli
    import swapsack.pricefeed as pricefeed

    cli._eur_price.cache_clear()
    monkeypatch.setattr(pricefeed, "PriceFeed", _FakeFeed)
    yield
    cli._eur_price.cache_clear()


def test_eur_suffix_converts_a_fee(fake_feed):
    import swapsack.cli as cli

    # 20 000 sats of BTC at €50 000 -> €10.00
    assert cli._eur_suffix(20_000 / 1e8, "BTC", price_check=True) == " (~€10.00)"
    assert cli._eur_suffix(0.5, "ETH", price_check=True) == " (~€1000.00)"
    # Sub-cent fees still say something useful rather than '~€0.00'.
    assert cli._eur_suffix(1 / 1e8, "BTC", price_check=True) == " (<€0.01)"


def test_eur_suffix_makes_no_lookup_when_price_check_is_off(monkeypatch):
    """--no-price-check must mean *no* third-party request, not a discarded one.

    The fee estimate is a courtesy line, but the request that produces it tells
    CoinGecko that this IP is about to spend this asset. Opting out has to stop
    the call itself.
    """
    import swapsack.cli as cli
    import swapsack.pricefeed as pricefeed

    cli._eur_price.cache_clear()

    class Tripwire(_FakeFeed):
        def spot(self, coin_ids, *, vs=("usd",)):
            raise AssertionError("price feed consulted despite --no-price-check")

    monkeypatch.setattr(pricefeed, "PriceFeed", Tripwire)
    assert cli._eur_suffix(20_000 / 1e8, "BTC", price_check=False) == ""
    cli._eur_price.cache_clear()


def test_eur_suffix_is_best_effort(monkeypatch):
    """A price-feed failure must never break or noisily disturb a spend."""
    import swapsack.cli as cli
    import swapsack.pricefeed as pricefeed

    cli._eur_price.cache_clear()

    class Boom(_FakeFeed):
        def spot(self, coin_ids, *, vs=("usd",)):
            raise OSError("feed down")

    monkeypatch.setattr(pricefeed, "PriceFeed", Boom)
    assert cli._eur_suffix(0.001, "BTC", price_check=True) == ""
    cli._eur_price.cache_clear()
    # An asset with no CoinGecko mapping (e.g. a synth) simply gets no estimate.
    assert cli._eur_suffix(1.0, "NOSUCH", price_check=True) == ""


def test_btc_send_without_max_fee_still_gates_at_50000_sats(monkeypatch):
    # --max-fee now defaults per chain; BTC must keep the old 50,000.
    import swapsack.cli as cli
    from swapsack.chains.btc import BtcAdapter
    from swapsack.chains.coins import Utxo

    seen = {}

    class FakeBtc:
        chain = "BTC"
        account = "m/84'/0'/0'"
        change_path = "m/84'/0'/0'/1/0"
        default_max_fee = BtcAdapter.default_max_fee

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def derive_address(self, mnemonic, path=None):
            return "bc1qchange"

        def address_info(self, address):
            return None

        def fetch_utxos(self, address, *, include_unconfirmed=False):
            return [Utxo(txid="aa" * 32, vout=0, value=1_000_000, address=address)]

        def fetch_fee_rate(self, target_blocks=2):
            return 2.0

        def build_and_verify_send(self, **kwargs):
            seen.update(kwargs)
            raise SystemExit(0)

    def fake_scan(*, derive_address, probe, account):
        from types import SimpleNamespace

        return [("m/84'/0'/0'/0/0", "bc1qowned", SimpleNamespace(confirmed=1_000_000))]

    monkeypatch.setattr(cli, "_load_mnemonic", lambda args: ("mnemonic", ""))
    monkeypatch.setattr("swapsack.chains.scan.scan_account", fake_scan)
    args = build_parser().parse_args(
        ["send", "--asset", "BTC", "--amount", "0.001", "bc1qrecipient"]
    )
    with pytest.raises(SystemExit):
        cli._send_utxo(args, lambda args, passphrase="": FakeBtc())
    assert seen["max_fee"] == 50_000


def test_btc_send_fee_line_shows_eur(monkeypatch, capsys, fake_feed):
    import swapsack.cli as cli
    from swapsack.chains.coins import Utxo

    class FakeBtc:
        chain = "BTC"
        asset = "BTC.BTC"
        account = "m/84'/0'/0'"
        change_path = "m/84'/0'/0'/1/0"
        default_derivation = "m/84'/0'/0'/0/0"

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def derive_address(self, mnemonic, path=None):
            return "bc1qchange"

        def address_info(self, address):
            return None

        def fetch_utxos(self, address, *, include_unconfirmed=False):
            return [Utxo(txid="aa" * 32, vout=0, value=1_000_000, address=address)]

        def fetch_fee_rate(self, target_blocks=2):
            return 2.0

        def build_and_verify_send(self, **kwargs):
            from types import SimpleNamespace

            return SimpleNamespace(
                problems=[],
                built=SimpleNamespace(fee=20_000),
                plan=None,
            )

    def fake_scan(*, derive_address, probe, account):
        from types import SimpleNamespace

        return [("m/84'/0'/0'/0/0", "bc1qowned", SimpleNamespace(confirmed=1_000_000))]

    monkeypatch.setattr(cli, "_load_mnemonic", lambda args: ("mnemonic", ""))
    monkeypatch.setattr(cli, "_btc_adapter", lambda args, passphrase="": FakeBtc())
    monkeypatch.setattr("swapsack.chains.scan.scan_account", fake_scan)
    monkeypatch.setattr(cli, "_confirm_and_execute", lambda *a, **kw: 0)

    args = build_parser().parse_args(
        ["send", "--asset", "BTC", "--amount", "0.001", "bc1qrecipient"]
    )
    assert cli._send_utxo(args, cli._btc_adapter) == 0
    out = capsys.readouterr().out
    assert "btc fee: 20000" in out
    assert "~€10.00" in out  # 20 000 sats at €50 000/BTC

    # ...and --no-price-check makes the same send without touching the feed.
    import swapsack.pricefeed as pricefeed

    cli._eur_price.cache_clear()

    class Tripwire(_FakeFeed):
        def spot(self, coin_ids, *, vs=("usd",)):
            raise AssertionError("price feed consulted despite --no-price-check")

    monkeypatch.setattr(pricefeed, "PriceFeed", Tripwire)
    quiet = build_parser().parse_args(
        ["send", "--asset", "BTC", "--amount", "0.001", "--no-price-check", "bc1qrec"]
    )
    assert cli._send_utxo(quiet, cli._btc_adapter) == 0
    out = capsys.readouterr().out
    assert "btc fee: 20000" in out
    assert "€" not in out
    cli._eur_price.cache_clear()


# --- status explains an unobserved txid instead of dumping an empty body ------


class _StubBackend:
    def __init__(self, name, body, native=None):
        self.name = name
        self._body = body
        self._native = native
        self.client = self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def close(self):
        pass

    def tx_status(self, txid):
        return self._body

    def native_tx(self, txid):
        return self._native


NOT_OBSERVED = {"stages": {"inbound_observed": {"started": False, "completed": False}}}


@pytest.fixture
def no_onchain_btc(monkeypatch):
    """Make `status`'s on-chain lookup a miss instead of a live Esplora query.

    `cmd_status` prints two things: the swap stages and (best-effort) what the
    transaction did on-chain. A test that only cares about the stages still
    triggers the second, which went out to Esplora until the offline guard in
    `conftest.py` caught it. `None` is the honest stub — it is what a real
    lookup returns for the synthetic hashes these tests use.
    """
    import swapsack.cli as cli

    class NoTx:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def fetch_tx(self, txid):
            return None

    monkeypatch.setattr(cli, "_btc_adapter", lambda args, passphrase="": NoTx())
    monkeypatch.setattr(cli, "_dash_adapter", lambda args, passphrase="": NoTx())


@pytest.mark.parametrize("btc_down", [False, True])
@pytest.mark.parametrize("as_json", [False, True])
def test_status_shows_a_dash_transaction(
    monkeypatch, capsys, no_onchain_btc, no_chainflip, btc_down, as_json
):
    """A Dash txid looks like a Bitcoin one, so Dash is asked when Bitcoin has
    not seen it, and also when Bitcoin could not be asked."""
    import swapsack.cli as cli
    from swapsack.chains.base import TxEntry, TxSummary
    from swapsack.net import HostUnreachable

    class Chain:
        def __init__(self, answer):
            self.answer = answer

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def fetch_tx(self, txid):
            if self.answer is None:
                raise HostUnreachable("gone")
            return self.answer

    tx = TxSummary(
        txid="ab" * 32,
        confirmed=True,
        block_height=2400000,
        block_time=1,
        fee=227,
        vsize=227,
        inputs=(TxEntry(value=1227, address="Xin"),),
        outputs=(TxEntry(value=1000, address="Xout"),),
    )
    if btc_down:
        monkeypatch.setattr(cli, "_btc_adapter", lambda a, passphrase="": Chain(None))
    monkeypatch.setattr(cli, "_dash_adapter", lambda a, passphrase="": Chain(tx))
    monkeypatch.setattr(cli, "_eur_suffix", lambda *a, **kw: "")
    monkeypatch.setattr(
        "swapsack.backends.default_backends",
        lambda: [_StubBackend("maya", NOT_OBSERVED)],
    )
    argv = ["status", "ab" * 32] + (["--json"] if as_json else [])
    assert cli.cmd_status(build_parser().parse_args(argv)) == 0
    captured = capsys.readouterr()
    text = captured.err if as_json else captured.out
    assert "on-chain (DASH): confirmed in block 2400000" in text
    assert "out: 1000 duffs -> Xout" in text
    assert "fee: 227 duffs @ 1.00 duffs/vB" in text
    if as_json:
        assert json.loads(captured.out)["onchain"]["chain"] == "DASH"


@pytest.mark.parametrize("down", [("BTC",), ("DASH",), ("BTC", "DASH")])
@pytest.mark.parametrize("as_json", [False, True])
def test_status_says_the_lookup_was_incomplete_when_no_explorer_answered(
    monkeypatch, capsys, no_onchain_btc, no_chainflip, down, as_json
):
    """After an unclear broadcast the wallet says to check `status` before
    trying again, so "could not ask" must not read as "never seen"."""
    import swapsack.cli as cli
    from swapsack.net import HostUnreachable

    def gone(args, passphrase=""):
        raise HostUnreachable("gone")

    for chain in down:
        monkeypatch.setattr(cli, f"_{chain.lower()}_adapter", gone)
    monkeypatch.setattr(
        "swapsack.backends.default_backends",
        lambda: [_StubBackend("thorchain", NOT_OBSERVED)],
    )
    argv = ["status", "ab" * 32] + (["--json"] if as_json else [])
    assert cli.cmd_status(build_parser().parse_args(argv)) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert f"could not ask {'/'.join(down)}" in captured.err
    assert "lookup was incomplete" in captured.err
    assert "not a swap inbound" not in captured.err


@pytest.fixture
def no_chainflip(monkeypatch):
    """Make `status`'s Chainflip lookup a miss instead of a live API query.

    Same reasoning as `no_onchain_btc`: `cmd_status` now also asks Chainflip
    whether the txid was one of its vault-swap deposits, so a test that only
    cares about the thornode stages would otherwise go out to the network (and
    be caught by the offline guard in `conftest.py`). `None` is the honest stub
    — it is what the real lookup returns for the synthetic hashes these tests
    use.
    """
    import swapsack.cli as cli

    class NoSwap:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def swap_status(self, txid):
            return None

    monkeypatch.setattr(cli, "_chainflip_client", lambda args: NoSwap())


def test_status_explains_an_unobserved_txid(
    monkeypatch, capsys, no_onchain_btc, no_chainflip
):
    """A hash no vault has seen must say what that means, not print a stub body.

    A plain `send` is never observed by THORChain/Maya — only swap inbounds
    are — so the bare `"started": false` JSON reads as a broken command rather
    than the correct answer it is.
    """
    import swapsack.cli as cli

    monkeypatch.setattr(
        "swapsack.backends.default_backends",
        lambda: [_StubBackend("thorchain", NOT_OBSERVED)],
    )
    args = build_parser().parse_args(["status", "ab" * 32])
    assert cli.cmd_status(args) == 0
    captured = capsys.readouterr()
    combined = captured.out + captured.err
    assert "not observed" in combined.lower()
    # Name the most likely cause: it simply isn't a swap.
    assert "send" in combined.lower()
    # The default is for reading; the raw body is behind --json. Stdout still
    # carries the answer, so `2>/dev/null` does not leave it empty.
    assert '"stages"' not in captured.out
    assert "state: not observed" in captured.out
    args = build_parser().parse_args(["status", "ab" * 32, "--json"])
    assert cli.cmd_status(args) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["backend"] is None and doc["status"] == NOT_OBSERVED


def test_status_does_not_call_a_hash_unobserved_when_no_node_answered(
    monkeypatch, capsys, no_onchain_btc, no_chainflip
):
    import niquests

    import swapsack.cli as cli

    class Dead(_StubBackend):
        def tx_status(self, txid):
            raise niquests.exceptions.ConnectionError("node gone")

    monkeypatch.setattr(
        "swapsack.backends.default_backends",
        lambda: [Dead("thorchain", NOT_OBSERVED), Dead("maya", NOT_OBSERVED)],
    )
    args = build_parser().parse_args(["status", "ab" * 32])
    assert cli.cmd_status(args) == 1
    captured = capsys.readouterr()
    assert "not observed" not in (captured.out + captured.err).lower()
    assert "could not ask" in captured.err


def test_status_says_a_native_tx_failed_in_its_block(
    monkeypatch, capsys, no_onchain_btc, no_chainflip
):
    """2026-11-30: a RUNE withdraw trigger failed with code 99 while THORChain
    had LP actions paused. `status` called it "not observed … not a swap
    inbound at all", which hid that it was on-chain, failed, and cost a fee."""
    import swapsack.cli as cli

    failed = {
        "height": "28899638",
        "code": 99,
        "raw_log": "unable to withdraw liquidity while chain is halted or "
        "paused LP actions: internal error",
    }
    monkeypatch.setattr(
        "swapsack.backends.default_backends",
        lambda: [
            _StubBackend("thorchain", NOT_OBSERVED, native=failed),
            _StubBackend("maya", NOT_OBSERVED),
        ],
    )
    args = build_parser().parse_args(["status", "AB" * 32, "--json"])
    assert cli.cmd_status(args) == 0
    captured = capsys.readouterr()
    combined = captured.out + captured.err
    assert "FAILED" in combined and "28899638" in combined
    assert "code 99" in combined and "paused LP actions" in combined
    assert "fee" in combined
    assert "not observed" not in combined.lower()
    # The answer is on stdout, machine-readable, not only in the stderr
    # sentence: `status H 2>/dev/null` must not look like a success.
    doc = json.loads(captured.out)
    assert doc["backend"] == "thorchain"
    body = doc["native_tx"]
    assert body["code"] == 99 and body["height"] == "28899638"
    assert "paused LP actions" in body["raw_log"]


def test_status_does_not_print_none_for_a_missing_log(
    monkeypatch, capsys, no_onchain_btc, no_chainflip
):
    import swapsack.cli as cli

    monkeypatch.setattr(
        "swapsack.backends.default_backends",
        lambda: [
            _StubBackend("thorchain", NOT_OBSERVED, native={"height": "1", "code": 5})
        ],
    )
    args = build_parser().parse_args(["status", "AB" * 32])
    assert cli.cmd_status(args) == 0
    assert "None" not in capsys.readouterr().err


def test_status_says_when_the_native_lookup_could_not_be_made(
    monkeypatch, capsys, no_onchain_btc, no_chainflip
):
    import niquests

    import swapsack.cli as cli

    class Unreachable(_StubBackend):
        def native_tx(self, txid):
            raise niquests.exceptions.ConnectionError("node gone")

    monkeypatch.setattr(
        "swapsack.backends.default_backends",
        lambda: [Unreachable("thorchain", NOT_OBSERVED)],
    )
    args = build_parser().parse_args(["status", "AB" * 32])
    assert cli.cmd_status(args) == 0
    err = capsys.readouterr().err
    assert "not observed" in err.lower()
    assert "could not check" in err and "thorchain" in err


def test_status_does_not_ask_a_dead_node_twice(
    monkeypatch, capsys, no_onchain_btc, no_chainflip
):
    import niquests

    import swapsack.cli as cli

    class Dead(_StubBackend):
        def tx_status(self, txid):
            raise niquests.exceptions.ConnectionError("node gone")

        def native_tx(self, txid):
            pytest.fail("asked the dead node again")

    monkeypatch.setattr(
        "swapsack.backends.default_backends",
        lambda: [Dead("thorchain", NOT_OBSERVED)],
    )
    args = build_parser().parse_args(["status", "AB" * 32])
    assert cli.cmd_status(args) == 1  # no node answered: unknown, not "unobserved"


def test_status_says_a_native_tx_succeeded_without_a_swap_to_track(
    monkeypatch, capsys, no_onchain_btc, no_chainflip
):
    import swapsack.cli as cli

    monkeypatch.setattr(
        "swapsack.backends.default_backends",
        lambda: [
            _StubBackend("maya", NOT_OBSERVED, native={"height": "123", "code": 0}),
        ],
    )
    args = build_parser().parse_args(["status", "AB" * 32])
    assert cli.cmd_status(args) == 0
    combined = "".join(capsys.readouterr())
    assert "backend: maya" in combined
    assert "succeeded" in combined and "123" in combined


def test_status_reports_the_backend_that_observed_it(
    monkeypatch, capsys, no_onchain_btc, no_chainflip
):
    import swapsack.cli as cli

    observed = {
        "stages": {
            "inbound_observed": {"started": True, "completed": True},
            "swap_finalised": {"completed": True},
            "outbound_signed": {"completed": False},
        }
    }
    monkeypatch.setattr(
        "swapsack.backends.default_backends",
        lambda: [
            _StubBackend("thorchain", NOT_OBSERVED),
            _StubBackend("maya", observed),
        ],
    )
    args = build_parser().parse_args(["status", "ab" * 32])
    assert cli.cmd_status(args) == 0
    captured = capsys.readouterr()
    assert "maya" in (captured.out + captured.err)
    assert "not observed" not in (captured.out + captured.err).lower()


def test_status_prints_the_on_chain_summary(
    monkeypatch, capsys, fake_feed, esplora_tx_partial_send, no_chainflip
):
    """`status <txid>` should say what the transaction actually did.

    The swap stages alone are useless for a plain send: the interesting facts
    are where the money went, how much came back as change, and what it cost.
    """
    import swapsack.cli as cli
    from swapsack.chains.btc import parse_tx_summary

    class FakeBtc:
        chain = "BTC"

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def fetch_tx(self, txid):
            return parse_tx_summary(esplora_tx_partial_send)

    monkeypatch.setattr(
        "swapsack.backends.default_backends",
        lambda: [_StubBackend("thorchain", NOT_OBSERVED)],
    )
    monkeypatch.setattr(cli, "_btc_adapter", lambda args, passphrase="": FakeBtc())
    args = build_parser().parse_args(["status", "cc" * 32])
    assert cli.cmd_status(args) == 0
    out = capsys.readouterr().out

    assert "confirmed" in out and "959260" in out
    assert "1Recipient" in out and "1527000" in out  # where the money went
    assert "bc1qchange" in out and "482840" in out  # what came back
    assert "160" in out  # the fee, in sats
    assert "~€" in out or "<€0.01" in out  # ...and in EUR
    # A plain send has no memo, so say so rather than leaving the user guessing
    # why the swap stages are empty.
    assert "no OP_RETURN" in out or "not a swap" in out.lower()


# --- configurable UTXO fee target (--fee-blocks / env / config.toml) ---------


@pytest.fixture
def _clear_config_cache():
    import swapsack.cli as cli

    cli._config.cache_clear()
    yield
    cli._config.cache_clear()


def _ns(**kw):
    from types import SimpleNamespace

    kw.setdefault("fee_blocks", None)
    return SimpleNamespace(**kw)


def test_fee_blocks_precedence_flag_over_env_over_config(
    monkeypatch, tmp_path, _clear_config_cache
):
    import swapsack.cli as cli

    cfg = tmp_path / "config.toml"
    cfg.write_text("[fees]\ntarget_blocks = 7\n")
    monkeypatch.setenv("SWAPSACK_CONFIG", str(cfg))

    # config only
    monkeypatch.delenv("SWAPSACK_FEE_BLOCKS", raising=False)
    assert cli._fee_blocks(_ns()) == 7
    # env beats config
    cli._config.cache_clear()
    monkeypatch.setenv("SWAPSACK_FEE_BLOCKS", "5")
    assert cli._fee_blocks(_ns()) == 5
    # flag beats env + config
    assert cli._fee_blocks(_ns(fee_blocks=3)) == 3


def test_fee_blocks_defaults_when_nothing_set(monkeypatch, _clear_config_cache):
    import swapsack.cli as cli

    monkeypatch.setenv("SWAPSACK_CONFIG", "/nonexistent/swapsack.toml")
    monkeypatch.delenv("SWAPSACK_FEE_BLOCKS", raising=False)
    assert cli._fee_blocks(_ns()) == cli.DEFAULT_FEE_BLOCKS


def test_fee_blocks_ignores_junk_and_nonpositive(
    monkeypatch, tmp_path, _clear_config_cache
):
    import swapsack.cli as cli

    cfg = tmp_path / "config.toml"
    cfg.write_text('[fees]\ntarget_blocks = "nope"\n')  # unparseable -> fall through
    monkeypatch.setenv("SWAPSACK_CONFIG", str(cfg))
    monkeypatch.setenv("SWAPSACK_FEE_BLOCKS", "0")  # non-positive -> fall through
    assert cli._fee_blocks(_ns()) == cli.DEFAULT_FEE_BLOCKS


def test_config_returns_empty_on_missing_or_malformed(
    monkeypatch, tmp_path, _clear_config_cache
):
    import swapsack.cli as cli

    monkeypatch.setenv("SWAPSACK_CONFIG", str(tmp_path / "absent.toml"))
    assert cli._config() == {}
    cli._config.cache_clear()
    bad = tmp_path / "bad.toml"
    bad.write_text("this is = not valid = toml")
    monkeypatch.setenv("SWAPSACK_CONFIG", str(bad))
    assert cli._config() == {}


def test_malformed_config_warns_instead_of_silently_reverting(
    monkeypatch, tmp_path, capsys, _clear_config_cache
):
    """Failing soft is right; failing *silently* costs money.

    A typo anywhere in the file discards the whole thing, so a user who set
    `target_blocks = 4` is quietly moved back to the faster, pricier default.
    Say so once on stderr — the spend still proceeds.
    """
    import swapsack.cli as cli

    bad = tmp_path / "bad.toml"
    bad.write_text("this is = not valid = toml")
    monkeypatch.setenv("SWAPSACK_CONFIG", str(bad))
    monkeypatch.delenv("SWAPSACK_FEE_BLOCKS", raising=False)

    assert cli._config() == {}
    err = capsys.readouterr().err
    assert str(bad) in err
    assert "ignor" in err.lower()
    # ...and the spend is not blocked by it.
    assert cli._fee_blocks(_ns()) == cli.DEFAULT_FEE_BLOCKS


def test_config_tolerates_a_scalar_where_a_table_belongs(
    monkeypatch, tmp_path, _clear_config_cache
):
    """`fees = "fast"` must fall through to the default, not AttributeError."""
    import swapsack.cli as cli

    cfg = tmp_path / "config.toml"
    cfg.write_text('fees = "fast"\n')
    monkeypatch.setenv("SWAPSACK_CONFIG", str(cfg))
    monkeypatch.delenv("SWAPSACK_FEE_BLOCKS", raising=False)
    assert cli._fee_blocks(_ns()) == cli.DEFAULT_FEE_BLOCKS


def test_valid_config_is_silent(monkeypatch, tmp_path, capsys, _clear_config_cache):
    """No warning on the happy path — a wallet must not cry wolf before a spend."""
    import swapsack.cli as cli

    cfg = tmp_path / "config.toml"
    cfg.write_text("[fees]\ntarget_blocks = 4\n")
    monkeypatch.setenv("SWAPSACK_CONFIG", str(cfg))
    monkeypatch.delenv("SWAPSACK_FEE_BLOCKS", raising=False)
    assert cli._fee_blocks(_ns()) == 4
    captured = capsys.readouterr()
    assert captured.err == ""
    # An absent file is the default state, not a misconfiguration: also silent.
    cli._config.cache_clear()
    monkeypatch.setenv("SWAPSACK_CONFIG", str(tmp_path / "absent.toml"))
    assert cli._config() == {}
    assert capsys.readouterr().err == ""


def test_default_fee_blocks_is_a_fast_target():
    # The default must be a nearer target than the old surprising 6-block one.
    import swapsack.cli as cli

    assert 1 <= cli.DEFAULT_FEE_BLOCKS <= 3


# --- symmetric (two-sided) add-liquidity ------------------------------------
#
# The orchestration itself is covered in test_swap.py; these pin the CLI's own
# decisions — which assets it will attempt at all, and that a half-completed add
# is reported with the live txid rather than as a plain failure.


class _FakeSymEth:
    max_fee_wei = 10**16
    chain = "ETH"
    native_symbol = "ETH"  # mirrors the real adapter: the fee line reads this

    def __init__(self):
        self.broadcast_error = None
        self.broadcasted = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def derive_address(self, mnemonic, path=None):
        return "0x9858EfFD232B4033E47d90003D41EC34EcaEda94"

    def get_nonce(self, address):
        return 0

    def fetch_fees(self):
        return (20_000_000_000, 1_000_000_000)

    def token_decimals(self, token):
        return 6

    def build_and_verify_deposit(self, *, vault, memo, amount, now, **kwargs):
        """Mirrors EthAdapter's two shapes — they differ, and the difference bit."""
        from swapsack.swap import Prepared

        if kwargs.get("token"):
            # EthTokenDeposit: the router call is its own plan, and carries the
            # token amount / router / vault.
            built = SimpleNamespace(
                fee=10**15,
                native_amount=100_000_000,
                router=kwargs["router"],
                vault=vault,
            )
            return Prepared(quote=None, built=built, plan=built, problems=[])
        # EthBuiltSwap + EthSwapPlan: no native_amount, no router, no vault —
        # the amount lives on the plan as wei.
        plan = SimpleNamespace(
            inbound_address=vault, memo=memo, amount_wei=amount * 10**10
        )
        return Prepared(
            quote=None, built=SimpleNamespace(fee=10**15), plan=plan, problems=[]
        )

    def sign(self, built):
        return ["beef"]

    def broadcast(self, raws):
        if self.broadcast_error is not None:
            raise self.broadcast_error
        self.broadcasted = True
        return "eth_txid"


class _FakeSymMaya:
    chain = "MAYA"
    asset = "MAYA.CACAO"
    symbol = "CACAO"
    decimals = 10

    def __init__(self, balance=10**20):
        self._balance = balance
        self.broadcasted = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def derive_address(self, mnemonic, path=None):
        return "maya1qqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqq"

    def fetch_balance(self, address):
        return self._balance

    def build_and_verify_native_deposit(self, *, memo, amount, mnemonic, now, **kw):
        from swapsack.swap import Prepared

        plan = SimpleNamespace(memo=memo, amount=amount)
        return Prepared(
            quote=None, built=SimpleNamespace(fee=0), plan=plan, problems=[]
        )

    def sign(self, built):
        return ["cafe"]

    def broadcast(self, raws):
        self.broadcasted = True
        return "maya_txid"


class _FakeSymThor:
    """The LP backend client (Maya), as a context manager."""

    ROUTER = "0xe3985E6b61b814F7Cdb188766562ba71b446B46d"

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def inbound_addresses(self):
        from swapsack.thorchain import ChainStatus

        return {
            "ETH": ChainStatus(
                chain="ETH",
                gas_rate=15,
                gas_rate_units="gwei",
                outbound_fee=0,
                dust_threshold=0,
                halted=False,
                global_trading_paused=False,
                chain_trading_paused=False,
                address="0xvault",
                router=self.ROUTER,
            )
        }

    def mimir(self):
        return {}

    def pool(self, asset):
        from swapsack.thorchain import PoolDepth

        # Maya's live ETH.USDC ratio: ~231.7k USDC (1e8) : ~2.05M CACAO (1e10).
        return PoolDepth(
            asset=asset,
            balance_asset=23_167_994_792_257,
            balance_protocol=20_511_113_357_838_187,
        )


def _wire_symmetric(monkeypatch, eth=None, maya=None):
    import swapsack.cli as cli

    eth = eth or _FakeSymEth()
    maya = maya or _FakeSymMaya()
    monkeypatch.setattr(cli, "_load_mnemonic", lambda args: ("mnemonic", ""))
    # The EVM asset adapter is reached through the _EVM_ADAPTERS registry, so
    # patch the entry rather than the module-level factory the dict captured.
    monkeypatch.setitem(cli._EVM_ADAPTERS, "ETH", lambda args, passphrase="": eth)
    monkeypatch.setattr(cli, "_maya_adapter", lambda args, passphrase="": maya)
    monkeypatch.setattr(cli, "_liquidity_client", lambda args: _FakeSymThor())
    return eth, maya


def _symmetric_args(*extra):
    return build_parser().parse_args(
        [
            "add-liquidity",
            "--asset",
            "USDC-ETH",
            "--amount",
            "100",
            "--symmetric",
            "--backend",
            "maya",
            *extra,
        ]
    )


def test_add_liquidity_symmetric_flag_parses():
    args = _symmetric_args()
    assert args.symmetric is True
    # The default must stay single-sided: symmetric is opt-in.
    plain = build_parser().parse_args(
        ["add-liquidity", "--asset", "BTC", "--amount", "1"]
    )
    assert plain.symmetric is False


def test_add_liquidity_symmetric_routes_to_the_two_leg_path(monkeypatch):
    import swapsack.cli as cli

    called = {}

    def fake_symmetric(args, pool):
        called["pool"] = pool
        return 0

    monkeypatch.setattr(cli, "_liquidity_symmetric", fake_symmetric)
    assert cli.cmd_add_liquidity(_symmetric_args()) == 0
    assert called["pool"] == ASSET["USDC-ETH"]


def test_add_liquidity_symmetric_refuses_a_utxo_source(capsys, monkeypatch):
    """A UTXO tx has no single sender, so the pairing address would be a guess
    (the protocol observes vin[0] by convention — an assumption no testnet can
    verify for us). Refuse rather than risk legs that never pair."""
    import swapsack.cli as cli

    _wire_symmetric(monkeypatch)
    args = build_parser().parse_args(
        ["add-liquidity", "--asset", "BTC", "--amount", "1", "--symmetric"]
    )
    assert cli.cmd_add_liquidity(args) == 2
    err = capsys.readouterr().err
    assert "account-model" in err or "single sender" in err


def test_add_liquidity_symmetric_refuses_amount_max(capsys, monkeypatch):
    import swapsack.cli as cli

    _wire_symmetric(monkeypatch)
    args = build_parser().parse_args(
        [
            "add-liquidity",
            "--asset",
            "USDC-ETH",
            "--amount",
            "max",
            "--symmetric",
            "--backend",
            "maya",
        ]
    )
    assert cli.cmd_add_liquidity(args) == 2
    assert "max" in capsys.readouterr().err


def test_add_liquidity_symmetric_dry_run_prints_both_legs(monkeypatch, capsys):
    import swapsack.cli as cli

    eth, maya = _wire_symmetric(monkeypatch)
    assert cli.cmd_add_liquidity(_symmetric_args()) == 0
    out = capsys.readouterr().out
    # Each leg's memo names the other side's address — the pairing, made visible
    # before the user confirms two irreversible txs.
    assert "+:ETH.USDC-0XA0B86991C6218B36C1D19D4A2E9EB0CE3606EB48:maya1" in out
    assert "+:ETH.USDC-0XA0B86991C6218B36C1D19D4A2E9EB0CE3606EB48:0x9858" in out
    assert "DRY RUN" in out
    assert not eth.broadcasted and not maya.broadcasted


def test_add_liquidity_symmetric_reports_a_half_add_with_the_live_txid(
    monkeypatch, capsys
):
    """The failure the two-leg design exists for: CACAO is irreversibly out and
    the USDC leg bounced. The user must be told what is live, loudly."""
    import swapsack.cli as cli
    from swapsack.swap import BroadcastError

    eth = _FakeSymEth()
    eth.broadcast_error = BroadcastError("rpc rejected")
    eth, maya = _wire_symmetric(monkeypatch, eth=eth)
    rc = cli.cmd_add_liquidity(_symmetric_args("--confirm", "--yes"))
    assert rc == 1
    err = capsys.readouterr().err
    assert "maya_txid" in err
    assert "PARTIAL" in err.upper()
    assert maya.broadcasted


def test_add_liquidity_symmetric_native_eth_prints_the_eth_leg(monkeypatch, capsys):
    """A native-ETH symmetric add builds a plain vault deposit, not a router
    call, so its built tx has no native_amount/router/vault — printing it the
    token way raised AttributeError instead of showing the leg."""
    import swapsack.cli as cli

    eth, maya = _wire_symmetric(monkeypatch)
    args = build_parser().parse_args(
        [
            "add-liquidity",
            "--asset",
            "ETH",
            "--amount",
            "0.5",
            "--symmetric",
            "--backend",
            "maya",
        ]
    )
    assert cli.cmd_add_liquidity(args) == 0
    out = capsys.readouterr().out
    assert "0.50000000 ETH" in out
    assert "+:ETH.ETH:maya1" in out
    assert "+:ETH.ETH:0x9858" in out
    assert not eth.broadcasted and not maya.broadcasted


# --- Arbitrum wiring --------------------------------------------------------
#
# ARB is the second *spendable* EVM chain, which is what turns the `chain ==
# "ETH"` branches in cmd_send/cmd_swap/_liquidity into a table. These pin that
# each of those paths actually reaches an ARB adapter rather than silently
# building an Ethereum transaction.


def test_symmetric_fee_line_names_the_chains_own_native_coin(monkeypatch, capsys):
    """The one fee line the native_symbol sweep missed.

    Correct today because ETH and ARB both pay ether, so this pins the rule
    rather than a present-day bug: a third EVM chain would be misreported.
    """
    import swapsack.cli as cli

    class FakeBuilt:
        fee = 10**16  # 0.01 native

    class FakeAssetLeg:
        built = FakeBuilt()

        class plan:
            amount_wei = 10**18
            inbound_address = "0xvault"

    class FakePrepared:
        asset = FakeAssetLeg()
        asset_memo = "+:BNB.USDC:maya1x"
        protocol_memo = "+:BNB.USDC:0xabc"
        protocol_amount = 10**10

    class FakeProtocol:
        decimals = 10
        symbol = "CACAO"
        chain = "MAYA"

    class FakeAdapter:
        native_symbol = "BNB"

    args = build_parser().parse_args(
        ["add-liquidity", "--symmetric", "--asset", "USDC-ETH", "--amount", "1"]
    )
    cli._print_symmetric_legs(
        args,
        FakePrepared(),
        FakeProtocol(),
        decimals=6,
        token_add=False,
        adapter=FakeAdapter(),
    )
    out = capsys.readouterr().out
    assert "max fee:" in out
    assert "BNB" in out.split("max fee:")[1]
    assert "ETH" not in out.split("max fee:")[1]


def test_evm_adapters_table_covers_every_spendable_evm_chain():
    import swapsack.cli as cli

    assert set(cli._EVM_ADAPTERS) == {"ETH", "ARB", "AVAX", "BSC"}


def test_arb_adapter_factory_honours_env_and_flag(monkeypatch):
    import swapsack.cli as cli

    monkeypatch.setenv("SWAPSACK_ARB_RPC", "https://from-env.example")
    args = build_parser().parse_args(["balance"])
    with cli._arb_adapter(args) as adapter:
        assert adapter.rpc_url == "https://from-env.example"
        assert adapter.chain_id == 42161


def test_avax_adapter_factory_honours_env_and_flag(monkeypatch):
    import swapsack.cli as cli

    monkeypatch.setenv("SWAPSACK_AVAX_RPC", "https://from-env.example")
    args = build_parser().parse_args(["balance"])
    with cli._avax_adapter(args) as adapter:
        assert adapter.rpc_url == "https://from-env.example"
        assert adapter.chain_id == 43114


def _wire_evm_dispatch(monkeypatch, seen):
    """Replace every EVM per-chain handler with a recorder of the chain it got."""
    import swapsack.cli as cli

    def recorder(name):
        def handler(args, factory, *a, **kw):
            seen.append((name, factory))
            return 0

        return handler

    monkeypatch.setattr(cli, "_send_evm", recorder("send"))
    monkeypatch.setattr(cli, "_swap_from_evm", recorder("swap"))


def test_send_dispatches_arb_to_the_arb_adapter(monkeypatch):
    import swapsack.cli as cli

    seen = []
    _wire_evm_dispatch(monkeypatch, seen)
    args = build_parser().parse_args(
        [
            "send",
            "0x1111111111111111111111111111111111111111",
            "--asset",
            "USDC-ARB",
            "--amount",
            "1",
        ]
    )
    assert cli.cmd_send(args) == 0
    assert seen == [("send", cli._arb_adapter)]


def test_swap_from_arb_dispatches_to_the_arb_adapter(monkeypatch):
    import swapsack.cli as cli

    seen = []
    _wire_evm_dispatch(monkeypatch, seen)
    args = build_parser().parse_args(
        ["swap", "--from", "USDC-ARB", "--to", "BTC", "--amount", "10"]
    )
    assert cli.cmd_swap(args) == 0
    assert seen == [("swap", cli._arb_adapter)]


def test_send_still_dispatches_eth_to_the_eth_adapter(monkeypatch):
    import swapsack.cli as cli

    seen = []
    _wire_evm_dispatch(monkeypatch, seen)
    args = build_parser().parse_args(
        [
            "send",
            "0x1111111111111111111111111111111111111111",
            "--asset",
            "USDC-ETH",
            "--amount",
            "1",
        ]
    )
    assert cli.cmd_send(args) == 0
    assert seen == [("send", cli._eth_adapter)]


def test_liquidity_dispatches_arb_tokens(monkeypatch):
    """The token guard used to read `chain != "ETH"`, which refused every ARB
    token pool outright — including the ARB.USDC one this exists to reach."""
    import swapsack.cli as cli

    seen = {}

    def fake(args, factory, *, memo, amount, sweep=False, **_):
        seen.update(factory=factory, memo=memo)
        return 0

    monkeypatch.setattr(cli, "_liquidity_evm", fake)
    args = build_parser().parse_args(
        ["add-liquidity", "--asset", "USDC-ARB", "--amount", "10", "--backend", "maya"]
    )
    assert cli.cmd_add_liquidity(args) == 0
    assert seen["factory"] is cli._arb_adapter
    assert seen["memo"] == "+:" + ASSET["USDC-ARB"]


def test_liquidity_still_refuses_tron_tokens(capsys):
    """Widening the guard to "any EVM chain" must not let USDT-TRON through —
    Maya has no TRON token pool, so there is nowhere to provide it."""
    import swapsack.cli as cli

    args = build_parser().parse_args(
        ["add-liquidity", "--asset", "USDT-TRON", "--amount", "10"]
    )
    assert cli.cmd_add_liquidity(args) == 2
    assert "only supported for EVM tokens" in capsys.readouterr().out


def test_symmetric_accepts_arb_but_not_avax():
    """A symmetric add pairs the asset leg with your own CACAO on Maya, and Maya
    has no AVAX pools at all — so Avalanche is an account-model chain that still
    cannot host one. Being EVM is necessary, not sufficient."""
    import swapsack.cli as cli

    assert set(cli._SYMMETRIC_ASSET_CHAINS) == {"ETH", "ARB"}
    assert "AVAX" in cli._EVM_ADAPTERS


def test_arb_is_a_derivable_destination():
    """An Arbitrum address IS our ETH address, so --dest for ARB no longer needs
    to be supplied by hand now that we can spend there."""
    import swapsack.cli as cli

    assert "ARB" in cli.DERIVABLE_CHAINS
    derived = cli._derive_destination_address("ARB", MNEMONIC)
    assert derived == cli._derive_destination_address("ETH", MNEMONIC)


def test_bsc_liquidity_goes_through_thorchain_only(monkeypatch, capsys):
    """THORChain runs the BSC pools and Maya has none: an LP op dispatches to
    the shared EVM path on thorchain and is refused up front on maya."""
    import swapsack.cli as cli

    seen = []
    monkeypatch.setattr(
        cli, "_liquidity_evm", lambda args, factory, **kw: seen.append(factory) or 0
    )
    args = build_parser().parse_args(
        ["add-liquidity", "--asset", "USDT-BSC", "--amount", "1"]
    )
    assert cli.cmd_add_liquidity(args) == 0
    assert seen == [cli._bsc_adapter]
    args = build_parser().parse_args(
        ["add-liquidity", "--asset", "BNB", "--amount", "1", "--backend", "maya"]
    )
    assert cli.cmd_add_liquidity(args) == 2
    assert "thorchain" in capsys.readouterr().err


def test_bsc_is_a_derivable_destination():
    """Same as ARB/AVAX: the BSC address IS our ETH address, now spendable."""
    import swapsack.cli as cli

    assert "BSC" in cli.DERIVABLE_CHAINS
    derived = cli._derive_destination_address("BSC", MNEMONIC)
    assert derived == cli._derive_destination_address("ETH", MNEMONIC)
    assert "BSC" not in cli.RECEIVE_ONLY_CHAINS


def test_bsc_adapter_factory_honours_env_and_flag(monkeypatch):
    import swapsack.cli as cli

    monkeypatch.setenv("SWAPSACK_BSC_RPC", "https://from-env.example")
    args = build_parser().parse_args(
        ["send", "0x" + "11" * 20, "--asset", "BNB", "--amount", "1"]
    )
    with cli._bsc_adapter(args) as adapter:
        assert adapter.rpc_url == "https://from-env.example"
        assert adapter.chain_id == 56
    args = build_parser().parse_args(
        [
            "swap",
            "--from",
            "USDT-BSC",
            "--to",
            "BTC",
            "--amount",
            "1",
            "--bsc-rpc",
            "https://from-flag.example",
        ]
    )
    with cli._bsc_adapter(args) as adapter:
        assert adapter.rpc_url == "https://from-flag.example"


def test_avax_is_a_derivable_destination():
    """Same reasoning as ARB: the C-Chain address IS our ETH address, and
    auto-deriving it is only honest once we can spend there too."""
    import swapsack.cli as cli

    assert "AVAX" in cli.DERIVABLE_CHAINS
    derived = cli._derive_destination_address("AVAX", MNEMONIC)
    assert derived == cli._derive_destination_address("ETH", MNEMONIC)
    # Derivable and spendable, so no receive-only warning is owed.
    assert "AVAX" not in cli.RECEIVE_ONLY_CHAINS


# The standard BIP39 test mnemonic at m/44'/118'/0'/0/0 — bitcoinlib and
# eth-account agree on the key, and it is the address cosmjs and Keplr print
# for this seed. Coin type 118, NOT THORChain's 931: an address at 931 with a
# cosmos HRP is one no Cosmos wallet will find when the seed is imported.
GOLDEN_ATOM_ADDRESS = "cosmos19rl4cm2hmr8afy4kldpxz3fka4jguq0auqdal4"


def test_atom_is_derived_at_the_cosmos_hub_coin_type():
    import swapsack.cli as cli

    assert "GAIA" in cli.DERIVABLE_CHAINS
    assert cli._derive_destination_address("GAIA", MNEMONIC) == GOLDEN_ATOM_ADDRESS


def test_derived_atom_destination_warns_it_is_receive_only(capsys):
    """We cannot spend on Cosmos Hub, so an auto-derived ATOM payout parks the
    funds where only another wallet can reach them — say so, loudly."""
    import swapsack.cli as cli

    args = build_parser().parse_args(
        ["swap", "--from", "BTC", "--to", "ATOM", "--amount", "0.01"]
    )
    assert cli._resolve_destination(args, MNEMONIC) == GOLDEN_ATOM_ADDRESS
    warning = capsys.readouterr().err
    assert "the derived ATOM destination is receive-only" in warning
    assert "another wallet" in warning
    assert "passphrase" not in warning


def test_derived_atom_warning_names_the_passphrase_when_one_is_set(capsys):
    """With a BIP-39 passphrase, the mnemonic alone opens a different, empty
    address in the recovering wallet — the warning must not promise otherwise."""
    import swapsack.cli as cli

    args = build_parser().parse_args(
        ["swap", "--from", "BTC", "--to", "ATOM", "--amount", "0.01"]
    )
    derived = cli._resolve_destination(args, MNEMONIC, "secret")
    assert derived.startswith("cosmos1")
    assert derived != GOLDEN_ATOM_ADDRESS
    warning = capsys.readouterr().err
    assert "BIP-39 passphrase" in warning


def test_address_command_lists_atom_as_receive_only(monkeypatch, capsys):
    # So the payout address can be checked against a Cosmos wallet first.
    import swapsack.cli as cli

    monkeypatch.setattr(cli, "_load_mnemonic", lambda args: (MNEMONIC, ""))
    assert cli.cmd_address(build_parser().parse_args(["address"])) == 0
    line = next(
        row for row in capsys.readouterr().out.splitlines() if row.startswith("ATOM")
    )
    assert GOLDEN_ATOM_ADDRESS in line
    assert "receive-only" in line


def test_explicit_atom_dest_is_not_warned_as_receive_only(capsys):
    # The warning is about *our* derived address; an external --dest may well
    # belong to a wallet that can spend there.
    from swapsack.cli import _resolve_destination

    assert _resolve_destination(_swap_args("ETH", "ATOM", ATOM_DEST), MNEMONIC) == (
        ATOM_DEST
    )
    assert "receive-only" not in capsys.readouterr().err


def test_address_command_lists_arb(monkeypatch, capsys):
    import swapsack.cli as cli

    monkeypatch.setattr(cli, "_load_mnemonic", lambda args: (MNEMONIC, ""))
    args = build_parser().parse_args(["address"])
    assert cli.cmd_address(args) == 0
    out = capsys.readouterr().out
    assert "ARB:" in out


def test_the_adapter_table_covers_every_chain_the_wallet_can_spend():
    # `balance`, `address` and the derived destinations all read this table, so
    # a chain wired into a spend path but missing here would be invisible there.
    import swapsack.cli as cli

    families = (cli._UTXO_ADAPTERS, cli._EVM_ADAPTERS, cli._COSMOS_ADAPTERS)
    spendable = {"TRON"}.union(*families)
    assert set(cli._ADAPTERS) == spendable
    assert set(cli.DERIVABLE_CHAINS) == spendable | set(cli.RECEIVE_ONLY_CHAINS)
    args = build_parser().parse_args(["balance"])
    assert [a.chain for a in cli._wallet_adapters(args)] == list(cli._ADAPTERS)


def test_address_command_lists_every_derivable_chain_once(monkeypatch, capsys):
    import swapsack.cli as cli

    monkeypatch.setattr(cli, "_load_mnemonic", lambda args: (MNEMONIC, ""))
    assert cli.cmd_address(build_parser().parse_args(["address"])) == 0
    rows = capsys.readouterr().out.splitlines()
    assert [row.split(":")[0] for row in rows] == [*cli._ADAPTERS, "ATOM"]
    notes = {row.split(":")[0]: row.partition(" (")[2] for row in rows if "(" in row}
    assert notes == {
        "ARB": "same EVM address as ETH)",
        "AVAX": "same EVM address as ETH; C-Chain)",
        "BSC": "same EVM address as ETH)",
        "ATOM": "receive-only: swapsack cannot spend it)",
    }
    assert rows[:2] == [
        "BTC:  bc1qcr8te4kr609gcawutmrza0j4xv80jy8z306fyu",
        "ETH:  0x9858EfFD232B4033E47d90003D41EC34EcaEda94",
    ]


# The standard BIP39 test mnemonic's first CIP-1852 base address — what
# Yoroi/Eternl show for it (pinned in detail in test_cardano.py).
GOLDEN_ADA_ADDRESS = (
    "addr1qy8ac7qqy0vtulyl7wntmsxc6wex80gvcyjy33qffrhm7sh927ysx5sftuw0dlft"
    "05dz3c7revpf7jx0xnlcjz3g69mq4afdhv"
)


def test_ada_destination_is_derived_as_the_cip1852_base_address():
    import swapsack.cli as cli

    assert "ADA" in cli.DERIVABLE_CHAINS
    assert cli._derive_destination_address("ADA", MNEMONIC) == GOLDEN_ADA_ADDRESS


def test_address_command_lists_ada(monkeypatch, capsys):
    import swapsack.cli as cli

    monkeypatch.setattr(cli, "_load_mnemonic", lambda args: (MNEMONIC, ""))
    assert cli.cmd_address(build_parser().parse_args(["address"])) == 0
    line = next(
        row for row in capsys.readouterr().out.splitlines() if row.startswith("ADA")
    )
    assert GOLDEN_ADA_ADDRESS in line


def test_balance_reports_ada():
    import swapsack.cli as cli

    args = build_parser().parse_args(["balance", "--ada-api", "https://k.invalid"])
    ada = [a for a in cli._wallet_adapters(args) if a.chain == "ADA"]
    assert [a.api_url for a in ada] == ["https://k.invalid"]


# --- `balance` must show a SYMMETRIC LP position ---------------------------
# Maya files a symmetric position under the *protocol* (CACAO) address, not the
# asset address: the same pool queried by our maya1… returns non-zero units,
# queried by our 0x… returns a zeros stub. `_report_liquidity` only probed the
# chain's own addresses, so a real 2026-08-16 ETH.USDC position printed no line
# at all — the wallet silently under-reported funds (docs/TODO.md).

USDC_POOL = "ETH.USDC-0XA0B86991C6218B36C1D19D4A2E9EB0CE3606EB48"
EVM_ADDRESS = "0x9858EfFD232B4033E47d90003D41EC34EcaEda94"
PROTOCOL_ADDRESS = "maya1gm00vwsfcp48enm4uv9e5dhm37jtd0ye2fs0sl"

# Trimmed real shapes: the record as Maya answers it for the CACAO address …
SYMMETRIC_BY_PROTOCOL_ADDRESS = {
    "asset": USDC_POOL,
    "asset_address": EVM_ADDRESS,
    "cacao_address": PROTOCOL_ADDRESS,
    "units": "1568919094620",
    "pending_asset": "0",
    "asset_deposit_value": "2000000000",
    "cacao_deposit_value": "1770000000000",
    "asset_redeem_value": "1998000000",
    "cacao_redeem_value": "1768000000000",
}
# … and the zeros stub the *asset* address gets for that same position: HTTP
# 200, the queried address echoed back, and nothing else (verified live against
# a third party's ETH.USDC position, 2026-08-17).
SYMMETRIC_STUB_BY_ASSET_ADDRESS = {
    "asset": USDC_POOL,
    "asset_address": EVM_ADDRESS,
    "cacao_address": None,
    "units": "0",
    "pending_asset": "0",
    "asset_redeem_value": "0",
    "cacao_redeem_value": "0",
    "asset_deposit_value": "0",
    "cacao_deposit_value": "0",
}


class _FakePool:
    asset_per_protocol = 0.113


class _FakeLpClient:
    """A thornode-style client whose LP answers are keyed by address."""

    def __init__(self, answers: dict):
        self.answers = answers
        self.queried: list[str] = []

    def liquidity_provider(self, pool, address):
        from swapsack.thorchain import parse_liquidity_provider

        self.queried.append(address)
        payload = self.answers.get(address)
        return parse_liquidity_provider(payload) if payload else None

    def pool(self, asset):
        return _FakePool()

    def close(self):
        pass


class _FakeLpBackend:
    def __init__(self, name, client):
        self.name = name
        self.client = client


def test_report_liquidity_finds_symmetric_position_via_protocol_address(capsys):
    import swapsack.cli as cli

    client = _FakeLpClient(
        {
            EVM_ADDRESS: SYMMETRIC_STUB_BY_ASSET_ADDRESS,
            PROTOCOL_ADDRESS: SYMMETRIC_BY_PROTOCOL_ADDRESS,
        }
    )
    rows = []
    cli._report_liquidity(
        [_FakeLpBackend("maya", client)],
        USDC_POOL,
        (EVM_ADDRESS,),
        {"maya": PROTOCOL_ADDRESS},
        rows,
    )
    assert [r.label.strip() for r in rows] == ["+LP maya ETH.USDC"]
    assert rows[0].lp and rows[0].asset == "USDC-ETH"  # …and it can be valued
    # The asset address is still probed (single-sided positions live there); the
    # protocol address is the addition.
    assert client.queried == [EVM_ADDRESS, PROTOCOL_ADDRESS]


def test_report_liquidity_probes_each_backends_own_protocol_address(capsys):
    """thor1… is meaningless to Maya and maya1… to THORChain, so each backend
    gets only its own protocol address."""
    import swapsack.cli as cli

    maya = _FakeLpClient({})
    thorchain = _FakeLpClient({})
    cli._report_liquidity(
        [_FakeLpBackend("maya", maya), _FakeLpBackend("thorchain", thorchain)],
        "ETH.ETH",
        (EVM_ADDRESS,),
        {"maya": PROTOCOL_ADDRESS, "thorchain": "thor1abc"},
    )
    assert maya.queried == [EVM_ADDRESS, PROTOCOL_ADDRESS]
    assert thorchain.queried == [EVM_ADDRESS, "thor1abc"]


def test_report_liquidity_does_not_double_count_a_position(capsys):
    """Today only the protocol address answers, but that is Maya's behaviour,
    not a guarantee — a backend answering on both keys must still print once,
    or the wallet over-reports."""
    import swapsack.cli as cli

    client = _FakeLpClient(
        {
            EVM_ADDRESS: SYMMETRIC_BY_PROTOCOL_ADDRESS,
            PROTOCOL_ADDRESS: SYMMETRIC_BY_PROTOCOL_ADDRESS,
        }
    )
    rows = []
    cli._report_liquidity(
        [_FakeLpBackend("maya", client)],
        USDC_POOL,
        (EVM_ADDRESS,),
        {"maya": PROTOCOL_ADDRESS},
        rows,
    )
    assert len(rows) == 1


def test_report_liquidity_skips_a_protocol_address_already_scanned(capsys):
    """The MAYA adapter's own report already carries maya1…; probing it twice
    would be a wasted round-trip per pool."""
    import swapsack.cli as cli

    client = _FakeLpClient({})
    cli._report_liquidity(
        [_FakeLpBackend("maya", client)],
        "THOR.RUNE",
        (PROTOCOL_ADDRESS,),
        {"maya": PROTOCOL_ADDRESS},
    )
    assert client.queried == [PROTOCOL_ADDRESS]


def test_balance_passes_the_derived_protocol_addresses(monkeypatch):
    """Wiring: the maya1/thor1 addresses `_report_liquidity` needs are derived
    from the seed once, not re-scanned per pool."""
    import swapsack.backends as backends_mod
    import swapsack.cli as cli
    from swapsack.chains.maya import MayaAdapter
    from swapsack.chains.thor import ThorAdapter

    def FakeReport():  # noqa: N802 (a factory named like the class it replaces)
        from swapsack.chains.base import BalanceReport

        return BalanceReport(
            symbol="ETH", confirmed=10**18, decimals=18, addresses=(EVM_ADDRESS,)
        )

    class FakeEthAdapter:
        chain = "ETH"
        asset = "ETH.ETH"

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def wallet_balance(self, mnemonic):
            return FakeReport()

    seen = []
    monkeypatch.setattr(
        cli,
        "_report_liquidity",
        lambda backends, asset, addrs, protocol_addresses=None, rows=None, **kw: (
            seen.append(protocol_addresses)
        ),
    )
    monkeypatch.setattr(cli, "_token_rows_with_pools", lambda a, m: [])
    monkeypatch.setattr(cli, "_load_mnemonic", lambda args: (MNEMONIC, ""))
    monkeypatch.setattr(cli, "_wallet_adapters", lambda args, p="": [FakeEthAdapter()])
    monkeypatch.setattr(backends_mod, "default_backends", lambda: [])
    args = build_parser().parse_args(["balance"])
    assert cli.cmd_balance(args) == 0
    assert seen == [
        {
            "maya": MayaAdapter().derive_address(MNEMONIC),
            "thorchain": ThorAdapter().derive_address(MNEMONIC),
        }
    ]


# --- withdrawing a SYMMETRIC position (the CACAO-side trigger) --------------
# A symmetric position is filed under the maya1… address, so the asset-chain
# trigger this CLI used to build looked it up where it does not exist and would
# have spent a transaction doing nothing. Maya's own traffic answers it from the
# protocol side: of 300 recent withdraws, every two-sided payout was triggered
# by a MsgDeposit from maya1… carrying 1 base unit of CACAO.

WITHDRAW_POOL = ASSET["USDC-ETH"]


def _symmetric_position(pool=WITHDRAW_POOL):
    from swapsack.thorchain import parse_liquidity_provider

    return parse_liquidity_provider(
        {
            "asset": pool,
            "asset_address": EVM_ADDRESS,
            "cacao_address": PROTOCOL_ADDRESS,
            "units": "1568919094620",
            "asset_redeem_value": "1998000000",
            "cacao_redeem_value": "1768000000000",
        }
    )


class _FakeProtocolAdapter:
    """Stand-in for MayaAdapter/ThorAdapter (the CACAO/RUNE side)."""

    chain = "MAYA"
    symbol = "CACAO"
    decimals = 10

    def __init__(self):
        self.deposits = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def derive_address(self, mnemonic, path=None):
        return PROTOCOL_ADDRESS

    def build_and_verify_native_deposit(self, **kwargs):
        self.deposits.append(kwargs)
        return SimpleNamespace(problems=[], plan=SimpleNamespace(memo=kwargs["memo"]))


def _wire_withdraw(
    monkeypatch,
    *,
    position,
    protocol=None,
    lp_paused=False,
    halted=False,
    pool_status="Available",
):
    """Route cmd_withdraw_liquidity's lookups at fakes; return what it reached."""
    import swapsack.cli as cli
    from swapsack.thorchain import ChainStatus, PoolDepth

    protocol = protocol or _FakeProtocolAdapter()
    seen = {"loads": 0, "asset_chain": [], "executed": []}

    class FakeClient:
        path_prefix = "mayachain"

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def inbound_addresses(self):
            return {
                chain: ChainStatus(
                    chain=chain,
                    gas_rate=1,
                    gas_rate_units="",
                    outbound_fee=0,
                    dust_threshold=0,
                    halted=halted,
                    global_trading_paused=False,
                    chain_trading_paused=False,
                    lp_actions_paused=lp_paused,
                )
                for chain in ("BTC", "ETH", "ZEC")
            }

        def mimir(self):
            return {}

        def last_height(self):
            return 1000

        def pool(self, asset):
            return PoolDepth(
                asset=asset,
                balance_asset=10**13,
                balance_protocol=10**16,
                status=pool_status,
            )

        def liquidity_provider(self, pool, address):
            if isinstance(position, Exception):
                raise position
            seen.setdefault("queried", []).append((pool, address))
            return position

    def fake_load(args):
        seen["loads"] += 1
        return (MNEMONIC, "")

    monkeypatch.setattr(cli, "_load_mnemonic", fake_load)
    monkeypatch.setattr(cli, "_protocol_adapter", lambda args, p="": protocol)
    monkeypatch.setattr(cli, "_liquidity_client", lambda args: FakeClient())
    monkeypatch.setattr(
        cli,
        "_liquidity",
        lambda args, *, memo, amount, **kw: seen["asset_chain"].append(memo) or 0,
    )
    monkeypatch.setattr(
        cli,
        "_confirm_and_execute",
        lambda prepared, adapter, args: (
            seen["executed"].append((prepared, adapter)) or 0
        ),
    )
    return seen, protocol


def test_withdraw_symmetric_triggers_from_the_protocol_side(monkeypatch, capsys):
    import swapsack.cli as cli

    seen, protocol = _wire_withdraw(monkeypatch, position=_symmetric_position())
    args = build_parser().parse_args(
        ["withdraw-liquidity", "--asset", "USDC-ETH", "--backend", "maya"]
    )
    assert cli.cmd_withdraw_liquidity(args) == 0
    # Nothing was sent on the asset chain — that trigger cannot match.
    assert seen["asset_chain"] == []
    assert len(protocol.deposits) == 1
    deposit = protocol.deposits[0]
    assert deposit["memo"] == f"-:{WITHDRAW_POOL}:10000"
    assert deposit["amount"] == 1  # dust, as Maya's own withdraw traffic uses
    assert seen["executed"] and seen["executed"][0][1] is protocol
    out = capsys.readouterr().out
    assert PROTOCOL_ADDRESS in out  # where the trigger comes from
    assert EVM_ADDRESS in out  # …and where the asset side lands


def test_withdraw_symmetric_honours_partial_bps(monkeypatch):
    import swapsack.cli as cli

    seen, protocol = _wire_withdraw(monkeypatch, position=_symmetric_position())
    args = build_parser().parse_args(
        [
            "withdraw-liquidity",
            "--asset",
            "USDC-ETH",
            "--bps",
            "2500",
            "--backend",
            "maya",
        ]
    )
    assert cli.cmd_withdraw_liquidity(args) == 0
    assert protocol.deposits[0]["memo"] == f"-:{WITHDRAW_POOL}:2500"


# BIP-173's published example address, not anyone's wallet.
BIP173_ADDRESS = "bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t4"


def _withdraw_as_cacao(*extra, asset="USDC-ETH", backend="maya"):
    return build_parser().parse_args(
        ["withdraw-liquidity", "--asset", asset, "--backend", backend]
        + ["--protocol-only", *extra]
    )


def test_withdraw_symmetric_wholly_as_cacao_despite_a_trading_halt(monkeypatch, capsys):
    import swapsack.cli as cli

    seen, protocol = _wire_withdraw(
        monkeypatch, position=_symmetric_position(), halted=True
    )
    assert cli.cmd_withdraw_liquidity(_withdraw_as_cacao("--bps", "100")) == 0
    assert seen["asset_chain"] == []
    assert protocol.deposits[0]["memo"] == f"-:{WITHDRAW_POOL}:100:MAYA.CACAO"
    out = capsys.readouterr().out
    assert EVM_ADDRESS not in out  # nothing lands there
    # 1% of the 176.8 CACAO side, doubled by the converted asset side.
    assert "everything as CACAO" in out and "3.53" in out


def test_withdraw_as_cacao_needs_no_payout_asset_for_a_cacao_only_position(monkeypatch):
    """Maya pays those in CACAO anyway, and refuses a named payout asset while
    the pool is not Available."""
    import dataclasses

    import swapsack.cli as cli

    position = dataclasses.replace(_symmetric_position(), asset_address="")
    _, protocol = _wire_withdraw(monkeypatch, position=position, pool_status="Staged")
    assert cli.cmd_withdraw_liquidity(_withdraw_as_cacao()) == 0
    assert protocol.deposits[0]["memo"] == f"-:{WITHDRAW_POOL}:10000"


def _pending_position(**pending):
    """A two-sided add of which only one leg has arrived: no units yet."""
    import dataclasses

    return dataclasses.replace(
        _symmetric_position(),
        units=0,
        asset_redeem_value=0,
        protocol_redeem_value=0,
        **pending,
    )


def test_withdraw_as_cacao_refuses_a_pending_asset_leg(monkeypatch, capsys):
    """Maya returns a pending asset on its own chain whatever the memo names,
    so it would be stuck there while signing is halted."""
    import swapsack.cli as cli

    position = _pending_position(pending_asset=20 * 10**8)
    seen, protocol = _wire_withdraw(monkeypatch, position=position, halted=True)
    assert cli.cmd_withdraw_liquidity(_withdraw_as_cacao()) == 1
    assert protocol.deposits == [] and seen["executed"] == []
    assert "pending" in capsys.readouterr().err


def test_withdraw_of_a_pending_add_says_what_comes_back(monkeypatch, capsys):
    """Maya and THORChain return pending amounts whole, whatever the --bps."""
    import swapsack.cli as cli

    position = _pending_position(pending_protocol=5 * 10**10)
    _, protocol = _wire_withdraw(monkeypatch, position=position)
    assert cli.cmd_withdraw_liquidity(_withdraw_as_cacao("--bps", "100")) == 0
    assert protocol.deposits[0]["memo"] == f"-:{WITHDRAW_POOL}:100"
    out = capsys.readouterr().out
    assert "5.0000 CACAO" in out and "whatever --bps" in out
    assert "1.00% of" not in out


@pytest.mark.parametrize(
    ("wiring", "complaint"),
    [
        ({"position": None}, "only in its own asset"),
        ({"pool_status": "Staged"}, "Staged"),
    ],
)
def test_withdraw_as_cacao_refuses_what_maya_would_not_honour(
    monkeypatch, capsys, wiring, complaint
):
    import swapsack.cli as cli

    wiring = {"position": _symmetric_position(), **wiring}
    seen, protocol = _wire_withdraw(monkeypatch, **wiring)
    assert cli.cmd_withdraw_liquidity(_withdraw_as_cacao()) == 1
    assert seen["asset_chain"] == [] and protocol.deposits == []
    assert complaint in capsys.readouterr().err


@pytest.mark.parametrize(
    ("extra", "options", "complaint"),
    [
        ([], {"backend": "thorchain"}, "--backend maya"),
        (["--address", BIP173_ADDRESS], {"asset": "BTC"}, "--address"),
    ],
)
def test_withdraw_as_cacao_refuses_bad_options_before_the_keystore(
    monkeypatch, capsys, extra, options, complaint
):
    import swapsack.cli as cli

    seen, protocol = _wire_withdraw(monkeypatch, position=_symmetric_position())
    args = _withdraw_as_cacao(*extra, **options)
    assert cli.cmd_withdraw_liquidity(args) == 2
    assert seen["loads"] == 0 and protocol.deposits == []
    err = capsys.readouterr().err
    assert "--protocol-only" in err and complaint in err


def test_withdraw_single_sided_still_triggers_from_the_asset_chain(monkeypatch):
    """A single-sided position IS filed under the asset address; that path must
    keep working exactly as before."""
    import swapsack.cli as cli

    seen, protocol = _wire_withdraw(monkeypatch, position=None)
    args = build_parser().parse_args(
        ["withdraw-liquidity", "--asset", "BTC", "--backend", "maya"]
    )
    assert cli.cmd_withdraw_liquidity(args) == 0
    assert seen["asset_chain"] == [f"-:{ASSET['BTC']}:10000"]
    assert protocol.deposits == []


def test_withdraw_address_goes_to_the_asset_side_not_the_protocol_side(monkeypatch):
    """--address names an asset-chain position. A RUNE/CACAO-side one in the
    same pool must not be withdrawn in its place."""
    import swapsack.cli as cli

    seen, protocol = _wire_withdraw(monkeypatch, position=_symmetric_position())
    args = build_parser().parse_args(
        ["withdraw-liquidity", "--asset", "BTC", "--backend", "maya"]
        + ["--address", BIP173_ADDRESS.upper()]
    )
    assert cli.cmd_withdraw_liquidity(args) == 0
    assert seen["asset_chain"] == [f"-:{ASSET['BTC']}:10000"]
    assert protocol.deposits == []
    assert args.address == BIP173_ADDRESS  # the form the wallet scan yields


@pytest.mark.parametrize(
    ("asset", "address", "complaint"),
    [
        ("USDC-ETH", "0x" + "11" * 20, "only applies to BTC, DASH, ZEC, ADA"),
        ("LTC", "x", "only applies to BTC, DASH, ZEC, ADA"),
        ("BTC", "bc1qtypo", "--address"),
    ],
)
def test_withdraw_refuses_a_bad_address_before_the_keystore(
    monkeypatch, capsys, asset, address, complaint
):
    import swapsack.cli as cli

    seen, protocol = _wire_withdraw(monkeypatch, position=None)
    args = build_parser().parse_args(
        ["withdraw-liquidity", "--asset", asset, "--backend", "maya"]
        + ["--address", address]
    )
    assert cli.cmd_withdraw_liquidity(args) == 2
    assert seen["loads"] == 0
    assert seen["asset_chain"] == [] and protocol.deposits == []
    assert complaint in capsys.readouterr().err


def test_withdraw_refuses_while_lp_actions_are_paused(monkeypatch, capsys):
    """THORChain refuses every withdraw while LP actions are paused: the
    trigger fails on-chain with its fee spent. Refuse before the keystore."""
    import swapsack.cli as cli

    for position in (_symmetric_position(), None):
        seen, protocol = _wire_withdraw(monkeypatch, position=position, lp_paused=True)
        args = build_parser().parse_args(
            ["withdraw-liquidity", "--asset", "USDC-ETH", "--backend", "maya"]
        )
        assert cli.cmd_withdraw_liquidity(args) == 1
        assert seen["loads"] == 0
        assert seen["asset_chain"] == [] and protocol.deposits == []
        err = capsys.readouterr().err
        assert "ABORTED" in err and "LP actions paused" in err


def test_withdraw_reports_a_malformed_node_answer_without_a_traceback(
    monkeypatch, capsys
):
    import swapsack.cli as cli

    seen, protocol = _wire_withdraw(monkeypatch, position=None)

    class Garbled:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def inbound_addresses(self):
            raise ValueError("Expecting value: line 1 column 1 (char 0)")

    monkeypatch.setattr(cli, "_liquidity_client", lambda args: Garbled())
    args = build_parser().parse_args(
        ["withdraw-liquidity", "--asset", "BTC", "--backend", "maya"]
    )
    assert cli.cmd_withdraw_liquidity(args) == 1
    assert seen["loads"] == 0 and seen["asset_chain"] == []
    assert "ABORTED" in capsys.readouterr().err


def test_withdraw_refuses_when_the_position_lookup_fails(monkeypatch, capsys):
    """An unreachable backend must not silently fall back to the asset-chain
    trigger: for a symmetric position that spends a tx and does nothing."""
    import niquests

    import swapsack.cli as cli

    seen, protocol = _wire_withdraw(
        monkeypatch,
        position=niquests.exceptions.ConnectionError("mayanode down"),
    )
    args = build_parser().parse_args(
        ["withdraw-liquidity", "--asset", "USDC-ETH", "--backend", "maya"]
    )
    assert cli.cmd_withdraw_liquidity(args) == 1
    assert seen["asset_chain"] == []
    assert protocol.deposits == []
    assert "ABORTED" in capsys.readouterr().err


def test_withdraw_asks_for_the_keystore_once(monkeypatch):
    """Routing needs the seed to derive maya1…, and so does the withdraw — but
    the user must be prompted for the keystore passphrase only once."""
    import swapsack.cli as cli

    for position in (_symmetric_position(), None):
        seen, _ = _wire_withdraw(monkeypatch, position=position)
        args = build_parser().parse_args(
            ["withdraw-liquidity", "--asset", "USDC-ETH", "--backend", "maya"]
        )
        assert cli.cmd_withdraw_liquidity(args) == 0
        assert seen["loads"] == 1


def test_withdraw_refuses_a_backend_without_the_pool_before_looking_anything_up(
    monkeypatch, capsys
):
    """ARB pools exist only on Maya. The wrong-backend refusal must still come
    first — otherwise the symmetric lookup goes to a node that cannot know the
    pool, and its 404 is reported as "cannot tell what kind of position this
    is", which is both wrong and unactionable."""
    import swapsack.cli as cli

    seen, protocol = _wire_withdraw(monkeypatch, position=None)
    args = build_parser().parse_args(["withdraw-liquidity", "--asset", "USDC-ARB"])
    assert cli.cmd_withdraw_liquidity(args) == 2
    assert seen["loads"] == 0  # not even the keystore was opened
    assert seen["asset_chain"] == []
    assert protocol.deposits == []
    assert "maya" in capsys.readouterr().err.lower()


def test_symmetric_add_refuses_wrong_backend_before_touching_the_keystore(
    monkeypatch, capsys
):
    """`--symmetric` must run the same up-front backend check as a single-sided add.

    cmd_add_liquidity dispatched to _liquidity_symmetric *before* the
    _lp_backend_refused guard, so `--symmetric --asset USDC-ARB` (the default
    backend being thorchain, which has no ARB pools at all) prompted for the
    keystore passphrase and then died on a missing router instead of saying
    which backend to use. README and CHANGELOG both promise the up-front
    refusal.
    """
    import swapsack.cli as cli

    def boom(*a, **kw):
        raise AssertionError("keystore touched before the backend was validated")

    monkeypatch.setattr(cli, "_load_mnemonic", boom)
    args = build_parser().parse_args(
        ["add-liquidity", "--symmetric", "--asset", "USDC-ARB", "--amount", "100"]
    )
    assert args.backend == "thorchain"  # the default that makes this reachable
    assert cli.cmd_add_liquidity(args) == 2
    assert "ARB liquidity exists only on maya" in capsys.readouterr().err


# --- `balance` renders one aligned, valued sheet ----------------------------


def _fake_sheet_adapters(monkeypatch, *, reports):
    """Wire cmd_balance at fake adapters returning the given BalanceReports."""
    import swapsack.backends as backends_mod
    import swapsack.cli as cli

    class FakeAdapter:
        def __init__(self, report):
            self.report = report
            self.chain = report.symbol
            self.asset = f"{report.symbol}.{report.symbol}"
            self.lp_backends = ()  # no LP probing in this fixture

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def wallet_balance(self, mnemonic):
            return self.report

    monkeypatch.setattr(cli, "_load_mnemonic", lambda args: (MNEMONIC, ""))
    monkeypatch.setattr(cli, "_token_rows_with_pools", lambda a, m: [])
    monkeypatch.setattr(
        cli, "_wallet_adapters", lambda args, p="": [FakeAdapter(r) for r in reports]
    )
    monkeypatch.setattr(backends_mod, "default_backends", lambda: [])


def test_balance_prints_an_aligned_sheet_with_a_total(monkeypatch, capsys):
    import swapsack.cli as cli
    from swapsack.chains.base import BalanceReport

    _fake_sheet_adapters(
        monkeypatch,
        reports=[
            BalanceReport(symbol="BTC", confirmed=100_000_000, decimals=8),
            BalanceReport(symbol="ETH", confirmed=10**18, decimals=18),
        ],
    )
    monkeypatch.setattr(
        cli,
        "_sheet_prices",
        lambda args, rows: (cli_unit(), {"BTC": 100.0, "ETH": 10.0}),
    )
    args = build_parser().parse_args(["balance"])
    assert cli.cmd_balance(args) == 0
    out = capsys.readouterr().out
    assert "€100.00" in out and "€10.00" in out
    assert "total" in out and "€110.00" in out
    # The value column lines up (right-aligned numbers end in one column).
    import re

    ends = {
        m.end() for line in out.splitlines() for m in [re.search(r"€[\d.]+", line)] if m
    }
    assert len(ends) == 1


def cli_unit():
    from swapsack.pricefeed import UNITS

    return UNITS["EUR"]


def test_balance_no_price_check_makes_no_price_request(monkeypatch, capsys):
    """--no-price-check must suppress the *request*: one lookup of the whole
    sheet tells a third party every asset this IP holds."""
    import swapsack.cli as cli
    from swapsack.chains.base import BalanceReport

    _fake_sheet_adapters(
        monkeypatch, reports=[BalanceReport(symbol="BTC", confirmed=1, decimals=8)]
    )

    def boom(*a, **kw):
        raise AssertionError("the price feed must not be consulted")

    monkeypatch.setattr("swapsack.pricefeed.PriceFeed.spot", boom)
    args = build_parser().parse_args(["balance", "--no-price-check"])
    assert cli.cmd_balance(args) == 0
    out = capsys.readouterr().out
    assert "0.00000001" in out  # the balances still print…
    assert "€" not in out and "total" not in out  # …just unvalued


def test_balance_unit_flag_selects_the_currency(monkeypatch):
    import swapsack.cli as cli

    seen = {}

    class FakeFeed:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def spot(self, ids, *, vs):
            seen.update(ids=ids, vs=vs)
            return {"bitcoin": {"btc": 1.0}}

    monkeypatch.setattr("swapsack.pricefeed.PriceFeed", lambda *a, **kw: FakeFeed())
    args = build_parser().parse_args(["balance", "--unit", "btc"])
    from swapsack.report import Row

    unit, prices = cli._sheet_prices(args, [Row(label="BTC", amount=1.0, asset="BTC")])
    assert unit.name == "BTC"
    assert seen["vs"] == ("btc",) and seen["ids"] == ["bitcoin"]
    assert prices == {"BTC": 1.0}


def test_balance_survives_a_dead_price_feed(monkeypatch, capsys):
    """A courtesy lookup must never cost the user their balances."""
    import niquests

    import swapsack.cli as cli
    from swapsack.report import Row

    def boom(*a, **kw):
        raise niquests.exceptions.ConnectionError("coingecko down")

    monkeypatch.setattr("swapsack.pricefeed.PriceFeed.spot", boom)
    args = build_parser().parse_args(["balance"])
    unit, prices = cli._sheet_prices(args, [Row(label="BTC", amount=1.0, asset="BTC")])
    assert unit is None and prices == {}
    assert "price" in capsys.readouterr().err.lower()


def test_balance_names_a_chain_that_did_not_answer(monkeypatch, capsys):
    """A chain whose lookup raises must not silently vanish from the sheet.

    It used to be `continue`d with only a stderr line, so stdout carried an
    authoritative `total` computed as if that chain held nothing — the exact
    thing report.py's docstring forbids ("may not quietly overstate what you
    have or understate what it does not know"). Stderr is easy to lose.
    """
    import swapsack.backends as backends_mod
    import swapsack.cli as cli
    from swapsack.chains.base import BalanceReport

    class FakeAdapter:
        def __init__(self, symbol, *, fail=False):
            self.chain = symbol
            self.asset = f"{symbol}.{symbol}"
            self.lp_backends = ()
            self._fail = fail

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def wallet_balance(self, mnemonic):
            if self._fail:
                raise RuntimeError("upstream 502")
            return BalanceReport(symbol=self.chain, confirmed=10**8, decimals=8)

    monkeypatch.setattr(cli, "_load_mnemonic", lambda args: (MNEMONIC, ""))
    monkeypatch.setattr(cli, "_token_rows_with_pools", lambda a, m: [])
    monkeypatch.setattr(
        cli,
        "_wallet_adapters",
        lambda args, p="": [FakeAdapter("BTC"), FakeAdapter("ZEC", fail=True)],
    )
    monkeypatch.setattr(backends_mod, "default_backends", lambda: [])
    monkeypatch.setattr(
        cli, "_sheet_prices", lambda args, rows: (cli_unit(), {"BTC": 100.0})
    )
    args = build_parser().parse_args(["balance"])
    assert cli.cmd_balance(args) == 0
    out = capsys.readouterr().out
    assert "ZEC" in out, "the chain that failed must still appear on the sheet"
    assert "did not answer" in out
    # The total is still printed (it is useful) but must not read as complete.
    assert "total" in out
    assert "INCOMPLETE" in out
    # …and the failed chain's unknown amount is not silently counted as zero.
    assert "€100.00" in out


def test_balance_keeps_each_lp_row_under_its_own_token(monkeypatch, capsys):
    """A token's LP row must follow that token's balance row, not another's.

    The sheet indents an LP line under the row above it and keeps that row
    alive at zero so the position does not dangle. Emitting every token balance
    and then every token pool position files each position under the wrong
    token, so the wrong row is the one protected from collapsing.
    """
    import swapsack.backends as backends_mod
    import swapsack.cli as cli
    from swapsack.chains.base import BalanceReport
    from swapsack.report import Row

    class FakeEth:
        chain = "ETH"
        asset = "ETH.ETH"
        token_suffix = "ETH"
        lp_backends = None
        tracked_tokens = (("USDT", "0xdac17f", 6), ("USDC", "0xa0b869", 6))

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def wallet_balance(self, mnemonic):
            return BalanceReport(symbol="ETH", confirmed=0, decimals=18)

        def token_balances(self, mnemonic):
            return [
                BalanceReport(symbol="USDT-ETH", confirmed=0, decimals=6),
                BalanceReport(symbol="USDC-ETH", confirmed=0, decimals=6),
            ]

    def fake_lp(backends, asset, addrs, protocol_addresses=None, rows=None, **kw):
        # Only the USDC pool holds a position.
        if asset.startswith("ETH.USDC"):
            rows.append(Row(label="  +LP maya ETH.USDC", amount=5.0, lp=True))

    monkeypatch.setattr(cli, "_load_mnemonic", lambda args: (MNEMONIC, ""))
    monkeypatch.setattr(cli, "_report_liquidity", fake_lp)
    monkeypatch.setattr(cli, "_wallet_adapters", lambda args, p="": [FakeEth()])
    monkeypatch.setattr(backends_mod, "default_backends", lambda: [])
    monkeypatch.setattr(cli, "_sheet_prices", lambda args, rows: (None, {}))
    args = build_parser().parse_args(["balance"])
    assert cli.cmd_balance(args) == 0
    lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.strip()]
    labels = [ln.split()[0] for ln in lines]
    assert "+LP" in lines[labels.index("USDC-ETH") + 1], (
        f"the LP row must sit directly under USDC-ETH, got: {lines}"
    )
    # …and USDT-ETH, which has no position, is free to collapse into `zero:`.
    assert "USDT-ETH" not in " ".join(ln for ln in lines if not ln.startswith("zero:"))


def test_lp_backend_refusal_survives_a_chain_with_no_pools_anywhere():
    """`lp_backends = ()` means no pools on any backend — say so, don't crash.

    The message formatted allowed[0], which IndexErrors on the empty tuple.
    Unreachable while BSC/MAYA stay out of the adapter registries, but
    _lp_asset_factory widened the set of callers.
    """
    import swapsack.cli as cli

    class Poolless:
        chain = "BSC"
        lp_backends = ()

    args = build_parser().parse_args(
        ["add-liquidity", "--asset", "USDC-ETH", "--amount", "1"]
    )
    assert cli._lp_backend_refused(args, Poolless()) is True


def test_chainflip_vault_swap_refuses_a_sweep(capsys):
    # Chainflip reads the change output as the refund address and needs it
    # above dust, so there is nothing to sweep into. This must fail before any
    # network call, not build a transaction the protocol would reject.
    from swapsack.swap import SwapRequest

    args = build_parser().parse_args(
        ["swap", "--from", "BTC", "--to", "ETH", "--amount", "max"]
    )
    rc = cli._swap_via_chainflip(
        args,
        adapter=None,
        backend=None,
        request=SwapRequest(
            from_asset="BTC.BTC", to_asset="ETH.ETH", amount=0, destination="0xdead"
        ),
        dest="0xdead",
        mnemonic="",
        utxos=[],
        fee_rate=2,
        change_address="bc1qchange",
        sweep=True,
    )
    assert rc == 1
    assert "--amount max cannot be a Chainflip vault swap" in capsys.readouterr().err


def test_the_chainflip_re_quote_is_sent_in_native_source_units(monkeypatch, capsys):
    """The execution re-quote speaks the source asset's own units, not 1e8.

    ``request.amount`` is in the wallet-wide 1e8 base units every backend is
    compared in; ``ChainflipClient.quote`` takes the source asset's native ones,
    which is why ``try_quote`` routes through ``deposit_units``. The two happen
    to coincide for BTC and *only* for BTC, so a second UTXO source chain would
    silently quote the wrong amount — and encode the on-chain floor from it.
    """
    import swapsack.chainflip as chainflip_mod
    from swapsack.swap import SwapRequest

    monkeypatch.setitem(
        chainflip_mod.CHAINFLIP_ASSETS, "BTC.BTC", ("Bitcoin", "BTC", 6)
    )
    sent = []

    class _Client:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def quote(self, src, dst, amount):
            sent.append(amount)
            raise chainflip_mod.ChainflipError("stop here")

    args = build_parser().parse_args(
        ["swap", "--from", "BTC", "--to", "ETH", "--amount", "0.1"]
    )
    rc = cli._swap_via_chainflip(
        args,
        adapter=None,
        backend=SimpleNamespace(name="chainflip", client=_Client()),
        request=SwapRequest(
            from_asset="BTC.BTC",
            to_asset="ETH.ETH",
            amount=10_000_000,
            destination="0xdead",
        ),
        dest="0xdead",
        mnemonic="",
        utxos=[],
        fee_rate=2,
        change_address="bc1qchange",
        sweep=False,
    )
    assert rc == 1
    assert sent == [chainflip_mod.deposit_units(10_000_000, 6)]


# --- --allow-unconfirmed: opt-in mempool inputs, priced by CPFP ---


def _fake_unconfirmed_wallet(monkeypatch, parent_inputs=None):
    """A one-address BTC wallet holding one confirmed and one mempool UTXO."""
    from swapsack.chains.coins import Utxo

    seen: dict = {}

    class FakeBtc:
        chain = "BTC"
        asset = "BTC.BTC"
        account = "m/84'/0'/0'"
        change_path = "m/84'/0'/0'/1/0"
        default_derivation = "m/84'/0'/0'/0/0"
        unconfirmed_spendable = True

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def derive_address(self, mnemonic, path=None):
            return "bc1qowned" if path == self.default_derivation else "bc1qchange"

        def address_info(self, address):
            return None  # unused: scan_account is stubbed

        def fetch_utxos(self, address, *, include_unconfirmed=False):
            seen["include_unconfirmed"] = include_unconfirmed
            utxos = [Utxo(txid="aa" * 32, vout=0, value=1_000_000, address=address)]
            if include_unconfirmed:
                utxos.append(
                    Utxo(
                        txid="bb" * 32,
                        vout=0,
                        value=500_000,
                        address=address,
                        confirmed=False,
                    )
                )
            return utxos

        def cpfp_deficits(self, utxos, fee_rate):
            import dataclasses

            seen["cpfp_fee_rate"] = fee_rate
            return [
                u
                if u.confirmed
                else dataclasses.replace(
                    u, ancestor_deficit=800, parent_input_addresses=parent_inputs
                )
                for u in utxos
            ]

        def fetch_fee_rate(self, target_blocks=2):
            return 5.0

        def sweep_send_amount(self, total, n_inputs, fee_rate, memo_len=0):
            return total - 1000, 1000

        def build_and_verify_send(self, **kwargs):
            seen.update(kwargs)
            raise SystemExit(0)  # stop before printing/broadcasting

    def fake_scan(*, derive_address, probe, account):
        return [
            (
                "m/84'/0'/0'/0/0",
                "bc1qowned",
                SimpleNamespace(confirmed=1_000_000, pending=500_000),
            )
        ]

    monkeypatch.setattr(cli, "_load_mnemonic", lambda args: ("mnemonic", ""))
    monkeypatch.setattr(cli, "_btc_adapter", lambda args, passphrase="": FakeBtc())
    monkeypatch.setattr("swapsack.chains.scan.scan_account", fake_scan)
    return seen


def test_send_is_confirmed_only_without_the_flag(monkeypatch):
    seen = _fake_unconfirmed_wallet(monkeypatch)
    args = build_parser().parse_args(["send", "bc1qdest", "--amount", "0.001"])
    assert args.allow_unconfirmed is False
    with pytest.raises(SystemExit):
        cli._send_utxo(args, cli._btc_adapter)
    assert seen["include_unconfirmed"] is False
    assert [u.value for u in seen["scanned_utxos"]] == [1_000_000]
    assert "cpfp_fee_rate" not in seen  # nothing unconfirmed to price


def test_allow_unconfirmed_spends_the_mempool_utxo_and_prices_its_parent(monkeypatch):
    seen = _fake_unconfirmed_wallet(monkeypatch)
    args = build_parser().parse_args(
        ["send", "bc1qdest", "--amount", "0.001", "--allow-unconfirmed"]
    )
    with pytest.raises(SystemExit):
        cli._send_utxo(args, cli._btc_adapter)
    assert seen["include_unconfirmed"] is True
    # Priced against the same rate the spend is built at, not a fresh estimate.
    assert seen["cpfp_fee_rate"] == 5.0
    spent = [(u.value, u.confirmed, u.ancestor_deficit) for u in seen["scanned_utxos"]]
    assert spent == [(1_000_000, True, 0), (500_000, False, 800)]


def test_allow_unconfirmed_warns_before_it_builds(monkeypatch, capsys):
    _fake_unconfirmed_wallet(monkeypatch)
    args = build_parser().parse_args(
        ["send", "bc1qdest", "--amount", "0.001", "--allow-unconfirmed"]
    )
    with pytest.raises(SystemExit):
        cli._send_utxo(args, cli._btc_adapter)
    out = capsys.readouterr()
    assert "unconfirmed" in (out.out + out.err).lower()


# Telling our own unconfirmed change apart from someone else's mempool tx: only
# the latter can be replaced out from under the spend by a party we do not
# control. A parent whose inputs all pay from this wallet is our own change.


def _price_with_parents(capsys, parent_inputs, owned=frozenset({"bc1qowned"})):
    """Run `_price_unconfirmed` over one mempool UTXO per given parent."""
    import dataclasses

    from swapsack.chains.coins import Utxo

    class FakeBtc:
        chain = "BTC"

        def cpfp_deficits(self, utxos, fee_rate):
            return [
                dataclasses.replace(
                    u, ancestor_deficit=100, parent_input_addresses=parent_inputs[i]
                )
                for i, u in enumerate(utxos)
            ]

    utxos = [
        Utxo(txid=f"{i:064x}", vout=0, value=1000, address="bc1qowned", confirmed=False)
        for i in range(len(parent_inputs))
    ]
    priced = cli._price_unconfirmed(FakeBtc(), utxos, 5.0, owned=owned)
    assert [u.ancestor_deficit for u in priced] == [100] * len(parent_inputs)
    return capsys.readouterr().err


def test_unconfirmed_own_change_gets_the_mild_warning(capsys):
    err = _price_with_parents(capsys, [("bc1qowned",)])
    assert "own unconfirmed change" in err
    assert "someone else" not in err
    assert "bump" in err  # the one way it can still be undone: by us
    # One hop only: that parent may itself spend someone else's mempool coins.
    assert "itself spent unconfirmed" in err
    # Nobody else can undo it, so it is a note, not a warning.
    assert err.startswith("note:")
    assert "WARNING" not in err


def test_an_external_unconfirmed_parent_gets_the_replacement_warning(capsys):
    err = _price_with_parents(capsys, [("bc1qowned", "bc1qstranger")])
    assert "someone else" in err
    assert "replaced" in err
    assert "own unconfirmed change" not in err
    assert err.startswith("WARNING:")


def test_a_parent_input_of_unknown_address_counts_as_external(capsys):
    err = _price_with_parents(capsys, [(None,)])
    assert "someone else" in err


def test_own_and_external_parents_are_both_named(capsys):
    err = _price_with_parents(capsys, [("bc1qowned",), ("bc1qstranger",)])
    assert "own unconfirmed change" in err
    assert "someone else" in err
    assert "note:" in err and "WARNING:" in err


def test_unknown_parents_keep_the_generic_warning(capsys):
    """A chain that does not look parents up (DASH) cannot tell; say both."""
    err = _price_with_parents(capsys, [None])
    assert "unconfirmed" in err and "replaced" in err
    assert "own unconfirmed change" not in err


def test_send_tells_the_warning_which_addresses_are_ours(monkeypatch, capsys):
    """End to end: the gap-limit scan is what defines "ours"."""
    _fake_unconfirmed_wallet(monkeypatch, parent_inputs=("bc1qowned",))
    args = build_parser().parse_args(
        ["send", "bc1qdest", "--amount", "0.001", "--allow-unconfirmed"]
    )
    with pytest.raises(SystemExit):
        cli._send_utxo(args, cli._btc_adapter)
    assert "own unconfirmed change" in capsys.readouterr().err


@pytest.mark.parametrize(
    "argv",
    [
        ["swap", "--amount", "0.001", "--dest", "0x" + "11" * 20],
        ["add-liquidity", "--asset", "BTC", "--amount", "0.001"],
    ],
    ids=["swap", "add-liquidity"],
)
def test_swap_and_liquidity_tell_the_warning_which_addresses_are_ours(
    monkeypatch, argv
):
    """The same scan-derived `owned` reaches the warning on every UTXO spend."""
    from contextlib import nullcontext

    _fake_unconfirmed_wallet(monkeypatch, parent_inputs=("bc1qowned",))
    seen = {}

    def fake_price(adapter, utxos, fee_rate, *, owned=None):
        seen["owned"] = owned
        raise SystemExit(0)

    monkeypatch.setattr(cli, "_price_unconfirmed", fake_price)
    monkeypatch.setattr(cli, "_liquidity_client", lambda args: nullcontext())
    args = build_parser().parse_args([*argv, "--allow-unconfirmed"])
    with pytest.raises(SystemExit):
        if argv[0] == "swap":
            cli._swap_from_utxo(args, cli._btc_adapter)
        else:
            cli._liquidity_utxo(args, cli._btc_adapter, memo="+:BTC.BTC", amount=1)
    assert seen["owned"] == {"bc1qowned"}


def test_the_cpfp_surcharge_is_reported_for_the_inputs_actually_spent(capsys):
    """Scanning prices every mempool coin; the transaction spends a subset.

    `select_coins` takes confirmed coins first, so a spend that the confirmed
    balance covers uses none of the unconfirmed ones it was offered — and a
    surcharge named for a parent whose output is never spent is a fee figure
    that does not match the transaction being approved.
    """
    from swapsack.chains.coins import Utxo

    confirmed = Utxo(txid="aa" * 32, vout=0, value=1_000_000, address="bc1qowned")
    prepared = SimpleNamespace(
        problems=[],
        built=SimpleNamespace(inputs=[confirmed]),
        plan=SimpleNamespace(expiry=None),
    )
    args = build_parser().parse_args(["send", "bc1qdest", "--amount", "0.001"])
    assert cli._confirm_and_execute(prepared, None, args) == 0
    assert "CPFP" not in capsys.readouterr().err


def test_the_cpfp_surcharge_is_reported_when_a_mempool_input_is_spent(capsys):
    from swapsack.chains.coins import Utxo

    prepared = SimpleNamespace(
        problems=[],
        built=SimpleNamespace(
            inputs=[
                Utxo(txid="aa" * 32, vout=0, value=1_000_000, address="bc1qowned"),
                Utxo(
                    txid="bb" * 32,
                    vout=0,
                    value=500_000,
                    address="bc1qowned",
                    confirmed=False,
                    ancestor_deficit=800,
                ),
            ]
        ),
        plan=SimpleNamespace(expiry=None),
    )
    args = build_parser().parse_args(["send", "bc1qdest", "--amount", "0.001"])
    assert cli._confirm_and_execute(prepared, None, args) == 0
    err = capsys.readouterr().err
    assert "800" in err
    assert "CPFP" in err


def test_allow_unconfirmed_is_offered_on_every_utxo_spend_command():
    parser = build_parser()
    for argv in (
        ["send", "bc1qdest", "--amount", "0.001"],
        ["swap", "--from", "BTC", "--to", "ETH", "--amount", "0.001"],
        ["add-liquidity", "--asset", "BTC", "--amount", "0.001"],
        ["withdraw-liquidity", "--asset", "BTC"],
    ):
        assert parser.parse_args([*argv, "--allow-unconfirmed"]).allow_unconfirmed
    # ...and nowhere else: `balance` spends nothing, so the flag would be noise.
    with pytest.raises(SystemExit):
        parser.parse_args(["balance", "--allow-unconfirmed"])


def test_btc_adapter_uses_both_default_endpoints(monkeypatch):
    # Nothing chosen: two interchangeable public explorers, so one going quiet
    # mid-scan is survivable.
    monkeypatch.delenv("SWAPSACK_ESPLORA", raising=False)
    args = build_parser().parse_args(["balance"])
    assert len(cli._btc_adapter(args)._candidates) == 2


@pytest.mark.parametrize("via", ["flag", "env"])
def test_a_chosen_esplora_is_the_only_one_used(monkeypatch, via):
    # Naming an endpoint is a choice of operator (or a self-hosted instance):
    # the fallback must not hand a second one the wallet's addresses.
    monkeypatch.delenv("SWAPSACK_ESPLORA", raising=False)
    argv = ["balance"]
    if via == "flag":
        argv = ["--esplora", "https://my-own.example/api", *argv]  # a global flag
    else:
        monkeypatch.setenv("SWAPSACK_ESPLORA", "https://my-own.example/api")
    args = build_parser().parse_args(argv)
    assert cli._btc_adapter(args)._candidates == ("https://my-own.example/api",)


def test_dash_adapter_uses_both_default_endpoints(monkeypatch):
    # Nothing chosen: Insight, then a Blockbook, so insight.dash.org going
    # down (as it did on 2026-10-29) does not take DASH with it.
    monkeypatch.delenv("SWAPSACK_DASH_API", raising=False)
    args = build_parser().parse_args(["balance"])
    assert len(cli._dash_adapter(args)._candidates) == 2


def test_a_chosen_dash_api_is_the_only_one_used(monkeypatch):
    monkeypatch.setenv("SWAPSACK_DASH_API", "https://my-own.example/api/v2")
    args = build_parser().parse_args(["balance"])
    assert cli._dash_adapter(args)._candidates == ("https://my-own.example/api/v2",)


# --- bump: fee-replacing a stuck BTC transaction (BIP125 RBF) ---------------


def test_bump_defaults_to_the_configured_fee_target():
    args = build_parser().parse_args(["bump", "cc" * 32])
    assert args.txid == "cc" * 32
    assert args.fee_rate is None  # -> fetch_fee_rate(--fee-blocks)
    assert args.confirm is False  # a bump is a spend: dry run unless asked


def test_bump_refuses_a_rate_and_a_block_target_at_once():
    """Two different ways to say what to pay is a contradiction, not a default."""
    with pytest.raises(SystemExit):
        build_parser().parse_args(
            ["bump", "cc" * 32, "--fee-rate", "10", "--fee-blocks", "2"]
        )


def _bump_adapter(
    monkeypatch,
    *,
    memo=True,
    confirmed=False,
    parent_confirmed=True,
    memo_bytes=b"=:ETH.ETH:0x1111111111111111111111111111111111111111",
):
    """A BtcAdapter whose Esplora reads are canned: one stuck deposit, ours."""
    import swapsack.cli as cli
    from swapsack.chains.base import AddressInfo
    from swapsack.chains.btc import BtcAdapter, parse_tx_summary

    mnemonic = (
        "abandon abandon abandon abandon abandon abandon "
        "abandon abandon abandon abandon abandon about"
    )
    real = BtcAdapter()
    spend_path, change_path = "m/84'/0'/0'/0/0", "m/84'/0'/0'/1/0"
    spender = real.derive_address(mnemonic, spend_path)
    change = real.derive_address(mnemonic, change_path)
    vout = [
        {
            "scriptpubkey_type": "v0_p2wpkh",
            "scriptpubkey_address": "bc1qct4mxayrdy96d4py20l4u02mu06r667f42p9fp",
            "value": 1_000_000,
        }
    ]
    if memo:
        vout.append(
            {
                "scriptpubkey": (b"\x6a" + bytes([len(memo_bytes)]) + memo_bytes).hex(),
                "scriptpubkey_type": "op_return",
                "value": 0,
            }
        )
    vout.append(
        {
            "scriptpubkey_type": "v0_p2wpkh",
            "scriptpubkey_address": change,
            "value": 100_000,
        }
    )
    payload = {
        "txid": "cc" * 32,
        "weight": 1000,
        "fee": 250,
        "status": (
            {"confirmed": True, "block_height": 959260}
            if confirmed
            else {"confirmed": False}
        ),
        "vin": [
            {
                "txid": "dd" * 32,
                "vout": 1,
                "sequence": 0xFFFFFFFD,
                "prevout": {
                    "scriptpubkey_type": "v0_p2wpkh",
                    "scriptpubkey_address": spender,
                    "value": 1_100_250,
                },
            }
        ],
        "vout": vout,
    }
    broadcast: list[str] = []

    class FakeBtc(BtcAdapter):
        def address_info(self, address):
            used = address in {spender, change}
            return AddressInfo(
                has_history=used, confirmed=1_100_250 if used else 0, pending=0
            )

        def fetch_tx(self, txid):
            if txid == payload["txid"]:
                return parse_tx_summary(payload)
            if txid == "dd" * 32:  # the parent, priced for CPFP
                return parse_tx_summary(
                    {
                        "txid": txid,
                        "weight": 800,  # -> 200 vB
                        "fee": 4000 if parent_confirmed else 200,
                        "status": (
                            {"confirmed": True, "block_height": 959000}
                            if parent_confirmed
                            else {"confirmed": False}
                        ),
                        "vin": [],
                        "vout": [],
                    }
                )
            return None

        def fetch_fee_rate(self, target_blocks=2):
            return 10.0

        def broadcast(self, raws):
            broadcast.extend(raws)
            return "ee" * 32

    monkeypatch.setattr(cli, "_load_mnemonic", lambda args: (mnemonic, ""))
    monkeypatch.setattr(cli, "_btc_adapter", lambda args, passphrase="": FakeBtc())
    return broadcast, change


def test_bump_dry_run_shows_the_new_fee_and_broadcasts_nothing(monkeypatch, capsys):
    """The default is a dry run: a bump re-spends real coins."""
    import swapsack.cli as cli

    broadcast, change = _bump_adapter(monkeypatch)
    args = build_parser().parse_args(["bump", "cc" * 32])
    assert cli.cmd_bump(args) == 0
    out = capsys.readouterr().out
    assert "250" in out and "2500" in out  # old fee -> new fee
    assert "97750" in out or "97,750" in out  # the change it comes out of
    assert change in out
    assert "DRY RUN" in out
    assert broadcast == []


def test_bump_broadcasts_the_replacement_when_confirmed(monkeypatch, capsys):
    import swapsack.cli as cli

    broadcast, _ = _bump_adapter(monkeypatch)
    args = build_parser().parse_args(["bump", "cc" * 32, "--confirm", "--yes"])
    assert cli.cmd_bump(args) == 0
    assert len(broadcast) == 1
    out = capsys.readouterr().out
    assert "ee" * 32 in out  # the replacement's own txid, which is a new one


def test_bump_warns_that_a_swap_quote_may_have_gone_stale(monkeypatch, capsys):
    """Unsticking a deposit faster does not re-quote it — say so before broadcast.

    The memo carries the min-out limit the swap was quoted at; if the market has
    moved past it while the transaction sat in the mempool, the protocol refunds
    rather than fills.
    """
    import swapsack.cli as cli

    _bump_adapter(monkeypatch)
    args = build_parser().parse_args(["bump", "cc" * 32])
    assert cli.cmd_bump(args) == 0
    combined = "".join(capsys.readouterr())
    assert "memo" in combined.lower()
    assert "refund" in combined.lower() or "stale" in combined.lower()


def test_bump_of_a_plain_send_says_nothing_about_swaps(monkeypatch, capsys):
    import swapsack.cli as cli

    _bump_adapter(monkeypatch, memo=False)
    args = build_parser().parse_args(["bump", "cc" * 32])
    assert cli.cmd_bump(args) == 0
    combined = "".join(capsys.readouterr())
    assert "refund" not in combined.lower()


def test_bump_shows_the_destination_it_reads_out_of_the_memo(monkeypatch, capsys):
    import swapsack.cli as cli

    _bump_adapter(monkeypatch)
    args = build_parser().parse_args(["bump", "cc" * 32])
    assert cli.cmd_bump(args) == 0
    out = capsys.readouterr().out
    assert "0x1111111111111111111111111111111111111111" in out
    assert "--dest" in out  # and how to have the gate check it


def test_bump_shows_a_tron_payout_as_a_tron_address(monkeypatch, capsys):
    import swapsack.cli as cli

    payload = chainflip_vault_payload(
        asset_id=17, dest=bytes.fromhex("5cbdd86a2fa8dc4bddd8a8f69dba48572eec07fb")
    )
    _bump_adapter(monkeypatch, memo_bytes=payload)
    args = build_parser().parse_args(["bump", "cc" * 32])
    assert cli.cmd_bump(args) == 0
    line = next(r for r in capsys.readouterr().out.splitlines() if "dest:" in r)
    assert "TJRabPrwbZy45sbavfcjinPJC18kjpRTv8" in line


def test_bump_with_the_right_dest_goes_ahead(monkeypatch, capsys):
    import swapsack.cli as cli

    broadcast, _ = _bump_adapter(monkeypatch)
    args = build_parser().parse_args(
        [
            "bump",
            "cc" * 32,
            "--dest",
            "0x1111111111111111111111111111111111111111",
            "--confirm",
            "--yes",
        ]
    )
    assert cli.cmd_bump(args) == 0
    assert len(broadcast) == 1


def test_bump_with_the_wrong_dest_broadcasts_nothing(monkeypatch, capsys):
    import swapsack.cli as cli

    broadcast, _ = _bump_adapter(monkeypatch)
    args = build_parser().parse_args(
        [
            "bump",
            "cc" * 32,
            "--dest",
            "0x2222222222222222222222222222222222222222",
            "--confirm",
            "--yes",
        ]
    )
    assert cli.cmd_bump(args) != 0
    assert broadcast == []
    assert "destination" in "".join(capsys.readouterr()).lower()


def test_bump_refuses_an_empty_dest(monkeypatch, capsys):
    """`--dest "$ADDR"` with ADDR unset must not silently skip the check."""
    import swapsack.cli as cli

    broadcast, _ = _bump_adapter(monkeypatch)
    for empty in ("", "  "):
        args = build_parser().parse_args(
            ["bump", "cc" * 32, "--dest", empty, "--confirm", "--yes"]
        )
        assert cli.cmd_bump(args) != 0
        assert "--dest" in capsys.readouterr().err
    assert broadcast == []


def test_bump_summary_says_whether_the_dest_matched(monkeypatch, capsys):
    """The dest line is printed before the refusal: it must not read as a pass."""
    import swapsack.cli as cli

    _bump_adapter(monkeypatch)
    wrong = "0x2222222222222222222222222222222222222222"
    args = build_parser().parse_args(["bump", "cc" * 32, "--dest", wrong])
    cli.cmd_bump(args)
    dest_line = next(
        line for line in capsys.readouterr().out.splitlines() if "dest:" in line
    )
    assert wrong in dest_line
    assert "does not" in dest_line.lower()

    right = "0x1111111111111111111111111111111111111111"
    args = build_parser().parse_args(["bump", "cc" * 32, "--dest", right])
    assert cli.cmd_bump(args) == 0
    dest_line = next(
        line for line in capsys.readouterr().out.splitlines() if "dest:" in line
    )
    assert "does not" not in dest_line.lower()


def test_bump_of_a_plain_send_shows_the_dest_check(monkeypatch, capsys):
    import swapsack.cli as cli

    broadcast, _ = _bump_adapter(monkeypatch, memo=False)
    wrong = "bc1qxy2kgdygjrsqtzq2n0yrf2493p83kkfjhx0wlh"
    args = build_parser().parse_args(
        ["bump", "cc" * 32, "--dest", wrong, "--confirm", "--yes"]
    )
    assert cli.cmd_bump(args) != 0
    assert broadcast == []
    dest_line = next(
        line for line in capsys.readouterr().out.splitlines() if "dest:" in line
    )
    assert wrong in dest_line and "does not" in dest_line.lower()


def test_bump_refuses_a_confirmed_transaction(monkeypatch, capsys):
    import swapsack.cli as cli

    _bump_adapter(monkeypatch, confirmed=True)
    args = build_parser().parse_args(["bump", "cc" * 32])
    assert cli.cmd_bump(args) == 1
    assert "959260" in capsys.readouterr().err


def test_bump_says_so_when_the_chain_has_never_seen_the_txid(monkeypatch, capsys):
    import swapsack.cli as cli

    _bump_adapter(monkeypatch)
    args = build_parser().parse_args(["bump", "ab" * 32])
    assert cli.cmd_bump(args) == 1
    assert "never seen" in capsys.readouterr().err


def test_bump_also_drags_its_own_unconfirmed_parent(monkeypatch, capsys):
    """Raising this transaction's rate is no use while an ancestor holds it down.

    A miner takes the package or none of it, so the bump pays the parent's
    shortfall too — otherwise the "faster" replacement confirms no sooner than
    the transaction it replaced.
    """
    import swapsack.cli as cli

    _bump_adapter(monkeypatch, parent_confirmed=False)
    args = build_parser().parse_args(["bump", "cc" * 32])
    assert cli.cmd_bump(args) == 0
    out = capsys.readouterr().out
    # Parent is 200 vB paying 200 sats; lifting it to 10 sat/vB costs 1800 on
    # top of this transaction's own 2500.
    assert "4300" in out
    assert "1800" in out and "child-pays-for-parent" in out


# --- history / utxos --------------------------------------------------------


HISTORY_MNEMONIC = (
    "abandon abandon abandon abandon abandon abandon "
    "abandon abandon abandon abandon abandon about"
)


def _history_btc(monkeypatch, *, per_address=None, no_history=False):
    """A BtcAdapter whose scan finds two addresses and whose history is scripted."""
    from swapsack.chains.base import AddressInfo, TxEntry, TxSummary
    from swapsack.chains.btc import BtcAdapter
    from swapsack.chains.history import AddressTxs

    adapter = BtcAdapter()
    recv = adapter.derive_address(HISTORY_MNEMONIC, "m/84'/0'/0'/0/0")
    change = adapter.derive_address(HISTORY_MNEMONIC, "m/84'/0'/0'/1/0")
    used = {recv, change}

    funding = TxSummary(
        txid="aa" * 32,
        confirmed=True,
        block_height=900_000,
        block_time=1_756_000_000,
        fee=200,
        vsize=110,
        inputs=(
            TxEntry(value=1_000_000, address="bc1qstranger", txid="00" * 32, vout=0),
        ),
        outputs=(TxEntry(value=500_000, address=recv),),
    )
    deposit = TxSummary(
        txid="bb" * 32,
        confirmed=False,
        block_height=None,
        block_time=None,
        fee=1_000,
        vsize=200,
        inputs=(TxEntry(value=500_000, address=recv, txid="aa" * 32, vout=0),),
        outputs=(
            TxEntry(value=300_000, address="bc1qvault"),
            TxEntry(value=0, op_return=True, op_return_data=b"=:ETH.USDT:0xdead"),
            TxEntry(value=199_000, address=change),
        ),
    )
    scripted = per_address or {recv: [funding, deposit], change: [deposit]}

    class FakeBtc(BtcAdapter):
        def address_info(self, address):
            return AddressInfo(has_history=address in used, confirmed=0, pending=0)

        def address_txs(self, address, *, limit=500):
            return AddressTxs(transactions=list(scripted.get(address, ())))

        def fetch_utxos(self, address, *, include_unconfirmed=False):
            from swapsack.chains.coins import Utxo

            if address != change:
                return []
            return [Utxo(txid="bb" * 32, vout=2, value=199_000, address=address)]

    if no_history:
        # How a chain with no address index looks to the dispatch: ZecAdapter
        # simply never defines the method (pinned by the test below).
        FakeBtc.address_txs = None
    fake = FakeBtc()
    # The registry holds a reference taken at import time, so patching
    # cli._btc_adapter by name would not reach it.
    for chain in ("BTC", "ZEC"):
        monkeypatch.setitem(cli._UTXO_ADAPTERS, chain, lambda args, passphrase="": fake)
    monkeypatch.setattr(cli, "_load_mnemonic", lambda args: (HISTORY_MNEMONIC, ""))
    return fake, recv, change


def test_history_lists_the_transactions_newest_first(monkeypatch, capsys):
    _history_btc(monkeypatch)
    args = build_parser().parse_args(["history"])
    assert cli.cmd_history(args) == 0
    out = capsys.readouterr().out
    # The unconfirmed swap deposit leads; the funding transaction follows.
    assert out.index("bb" * 32) < out.index("aa" * 32)
    assert "swap deposit" in out
    assert "bc1qvault" in out
    assert "=:ETH.USDT:0xdead" in out


def test_history_json_is_machine_readable_and_keeps_the_memo(monkeypatch, capsys):
    _history_btc(monkeypatch)
    args = build_parser().parse_args(["history", "--json"])
    assert cli.cmd_history(args) == 0
    payload = json.loads(capsys.readouterr().out)
    deposit = next(t for t in payload["transactions"] if t["txid"] == "bb" * 32)
    assert deposit["net"] == -301_000
    assert deposit["memo"] == b"=:ETH.USDT:0xdead".hex()
    assert deposit["counterparties"] == ["bc1qvault"]


def test_history_refuses_zec_with_a_reason_rather_than_an_empty_list(
    monkeypatch, capsys
):
    """A chain whose data source cannot answer must say so. An empty listing
    would read as "you have no transactions" — the opposite of the truth."""
    _history_btc(monkeypatch, no_history=True)
    args = build_parser().parse_args(["history", "--asset", "ZEC"])
    assert cli.cmd_history(args) == 1
    assert "not available" in capsys.readouterr().err.lower()


def test_utxos_lists_spent_and_unspent_by_default(monkeypatch, capsys):
    _history_btc(monkeypatch)
    args = build_parser().parse_args(["utxos"])
    assert cli.cmd_utxos(args) == 0
    out = capsys.readouterr().out
    assert f"spent by {'bb' * 32}" in out  # the funding output, now spent
    assert "unspent" in out
    assert "1 unspent of 2 outputs" in out


def test_utxos_can_show_only_the_unspent_ones(monkeypatch, capsys):
    _history_btc(monkeypatch)
    args = build_parser().parse_args(["utxos", "--unspent"])
    assert cli.cmd_utxos(args) == 0
    out = capsys.readouterr().out
    assert "spent by" not in out
    assert f"{'bb' * 32}:2" in out


def test_utxos_can_show_only_the_spent_ones(monkeypatch, capsys):
    _history_btc(monkeypatch)
    args = build_parser().parse_args(["utxos", "--spent"])
    assert cli.cmd_utxos(args) == 0
    out = capsys.readouterr().out
    assert f"{'aa' * 32}:0" in out
    assert f"{'bb' * 32}:2" not in out


def test_utxos_falls_back_to_the_unspent_set_when_history_is_unavailable(
    monkeypatch, capsys
):
    """ZEC's lightwalletd serves unspent outputs but not a transaction history.
    Half an answer beats none — as long as the missing half is named."""
    _history_btc(monkeypatch, no_history=True)
    args = build_parser().parse_args(["utxos", "--asset", "ZEC"])
    assert cli.cmd_utxos(args) == 0
    captured = capsys.readouterr()
    assert f"{'bb' * 32}:2" in captured.out
    assert "not available" in captured.err.lower()


def test_utxos_json_carries_the_outpoint_and_the_spender(monkeypatch, capsys):
    _history_btc(monkeypatch)
    args = build_parser().parse_args(["utxos", "--json"])
    assert cli.cmd_utxos(args) == 0
    payload = json.loads(capsys.readouterr().out)
    spent = next(o for o in payload["outputs"] if o["spent_by"])
    assert spent["outpoint"] == f"{'aa' * 32}:0"
    assert spent["spent_by"] == "bb" * 32
    assert payload["unspent_total"] == 199_000


def test_history_warns_when_the_walk_was_cut_short(monkeypatch, capsys):
    """A truncated walk cannot tell spent from unspent. Printing the listing
    without saying so would present half a picture as the whole one."""
    from swapsack.chains.history import AddressTxs

    fake, recv, _change = _history_btc(monkeypatch)
    monkeypatch.setattr(
        type(fake),
        "address_txs",
        lambda self, address, *, limit=500: AddressTxs(transactions=[], truncated=True),
    )
    args = build_parser().parse_args(["history"])
    assert cli.cmd_history(args) == 0
    assert "incomplete" in capsys.readouterr().err.lower()


def test_zec_adapter_really_has_no_history_source():
    """Pins the premise the two fallback tests above stand on."""
    from swapsack.chains.zcash import ZecAdapter

    assert getattr(ZecAdapter, "address_txs", None) is None


def test_history_and_utxos_only_offer_the_utxo_chains():
    """ETH/TRON have no address-indexed source wired up, so offering them would
    promise a listing that cannot be produced."""
    for command in ("history", "utxos"):
        args = build_parser().parse_args([command, "--asset", "DASH"])
        assert args.asset == "DASH"
        with pytest.raises(SystemExit):
            build_parser().parse_args([command, "--asset", "ETH"])


# --- status: what Chainflip made of a deposit -------------------------------


def _cf_status(**overrides):
    from swapsack.chainflip import SwapStatus

    base = dict(
        state="COMPLETED",
        swap_id="1776971",
        src_chain="Bitcoin",
        src_asset="BTC",
        dest_chain="Ethereum",
        dest_asset="USDT",
        dest_address="0xrecipient",
        deposit_amount=410_000,
        deposit_txid="3b" * 32,
        output_amount=421_500_000,
        egress_txid="0xpayout",
        witnessed_at=1_756_000_000_000,
    )
    return SwapStatus(**{**base, **overrides})


def _cf_client(status):
    """A stand-in ChainflipClient answering `status` (or raising it)."""

    class FakeClient:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def swap_status(self, txid):
            if isinstance(status, Exception):
                raise status
            return status

    return FakeClient()


def _stub_chainflip(monkeypatch, status):
    """Point cmd_status's Chainflip probe at a scripted answer."""
    import swapsack.cli as cli

    monkeypatch.setattr(cli, "_chainflip_client", lambda args: _cf_client(status))
    monkeypatch.setattr(cli, "_print_onchain_tx", lambda args: (None, []))
    monkeypatch.setattr(
        "swapsack.backends.default_backends",
        lambda: [_StubBackend("thorchain", NOT_OBSERVED)],
    )


def test_status_reports_a_chainflip_swap_and_does_not_call_it_unobserved(
    monkeypatch, capsys
):
    """A Chainflip vault swap is invisible to thornode, so the old `status`
    ended on "not observed by thorchain/maya" — which reads as "your deposit
    went nowhere" for a swap that in fact completed."""
    _stub_chainflip(monkeypatch, _cf_status())
    args = build_parser().parse_args(["status", "3b" * 32])
    assert cli.cmd_status(args) == 0
    captured = capsys.readouterr()
    out = captured.out
    assert "chainflip" in out.lower()
    assert "COMPLETED" in out
    assert "0.00410000 BTC" in out  # 8 decimals
    assert "421.500000 USDT" in out  # 6 decimals
    assert "0xrecipient" in out
    assert "0xpayout" in out
    assert "not observed" not in (out + captured.err).lower()


def test_status_json_is_one_document_for_a_chainflip_swap(monkeypatch, capsys):
    """`status H --json | jq` must parse on every path: the human lines go to
    stderr, stdout holds one JSON document naming the backend."""
    _stub_chainflip(monkeypatch, _cf_status())
    args = build_parser().parse_args(["status", "3b" * 32, "--json"])
    assert cli.cmd_status(args) == 0
    captured = capsys.readouterr()
    doc = json.loads(captured.out)
    assert doc["backend"] == "chainflip"
    assert doc["swap"]["state"] == "COMPLETED"
    assert "0xpayout" in captured.err  # the summary, kept for a human


def test_status_says_a_chainflip_swap_is_still_in_flight(monkeypatch, capsys):
    """No payout leg yet must read as "not yet", not as a payout of nothing."""
    _stub_chainflip(
        monkeypatch, _cf_status(state="SWAPPING", output_amount=None, egress_txid="")
    )
    args = build_parser().parse_args(["status", "3b" * 32])
    assert cli.cmd_status(args) == 0
    out = capsys.readouterr().out
    assert "SWAPPING" in out
    assert "0.00000000 USDT" not in out
    assert "not paid out yet" in out.lower() or "pending" in out.lower()


def test_status_reports_a_refunded_swap_as_refunded_not_pending(monkeypatch, capsys):
    """`state: COMPLETED` used to be read as "filled" -- it only means the
    lifecycle is over, and a refund ends there too. The old output for this
    exact case (docs/TODO.md, the 2026-08-28 mainnet broadcast) was
    `COMPLETED (swap 1764999)` / `out: not paid out yet (USDT)`: correct
    words, entirely the wrong story -- the money was already back."""
    _stub_chainflip(
        monkeypatch,
        _cf_status(
            swap_id="1764999",
            deposit_amount=500_000,
            output_amount=None,
            egress_txid="",
            aborted_reason="MinPriceViolation",
            refund_amount=498_294,
            refund_txid="382c981825cbdecacc862e356bfe2f9623741e22eb4be4e98b91e1ac734f44e4",
        ),
    )
    args = build_parser().parse_args(["status", "3b" * 32])
    assert cli.cmd_status(args) == 0
    out = capsys.readouterr().out
    assert "COMPLETED" in out
    assert "refunded: 0.00498294 BTC (MinPriceViolation)" in out
    assert "refund tx 382c98" in out
    # The failure this replaces: nothing paid out, so nothing pending either.
    assert "not paid out yet" not in out.lower()


def test_status_reports_a_refund_leg_even_without_an_abort_reason(monkeypatch, capsys):
    """The refund leg's own fields are what prove money moved, not the reason
    string that usually triggers it — see `SwapStatus.refunded`'s docstring.
    A response where the two drift must not fall back to "not paid out yet"."""
    _stub_chainflip(
        monkeypatch,
        _cf_status(
            output_amount=None,
            egress_txid="",
            aborted_reason="",
            refund_amount=498_294,
            refund_txid="382c98",
        ),
    )
    args = build_parser().parse_args(["status", "3b" * 32])
    assert cli.cmd_status(args) == 0
    out = capsys.readouterr().out
    assert "refunded: 0.00498294 BTC" in out
    assert "not paid out yet" not in out.lower()


def test_status_does_not_claim_a_refund_that_has_no_refund_leg(monkeypatch, capsys):
    """An abort reason is not by itself proof money is coming back — a
    deposit Chainflip forfeits outright aborts with nothing to refund. The
    old wording ("refunded: not sent yet") asserted a refund on the strength
    of the reason string alone; this must say only what is actually known."""
    _stub_chainflip(
        monkeypatch,
        _cf_status(
            state="FAILED",
            output_amount=None,
            egress_txid="",
            aborted_reason="InsufficientDepositAmount",
            refund_amount=None,
            refund_txid="",
        ),
    )
    args = build_parser().parse_args(["status", "3b" * 32])
    assert cli.cmd_status(args) == 0
    captured = capsys.readouterr()
    combined = captured.out + captured.err
    assert "refunded" not in combined.lower()
    assert "aborted (InsufficientDepositAmount)" in combined
    assert "not paid out yet" not in combined.lower()
    # And not the pre-existing "still working through it" note either: FAILED
    # is as terminal as COMPLETED is, once a reason has been given.
    assert "still working through it" not in combined.lower()


def test_status_reports_both_legs_of_a_partially_filled_partially_refunded_swap(
    monkeypatch, capsys
):
    """A DCA swap can fill part of the deposit and have fill-or-kill refuse
    the rest -- the payout and the refund are independent legs, not
    alternatives, and printing one must never hide the other."""
    _stub_chainflip(
        monkeypatch,
        _cf_status(
            output_amount=200_000_000,
            egress_txid="0xpartialpayout",
            aborted_reason="MinPriceViolation",
            refund_amount=250_000,
            refund_txid="382c98",
        ),
    )
    args = build_parser().parse_args(["status", "3b" * 32])
    assert cli.cmd_status(args) == 0
    out = capsys.readouterr().out
    assert "out: 200.000000 USDT -> 0xrecipient" in out
    assert "payout tx 0xpartialpayout" in out
    assert "refunded: 0.00250000 BTC (MinPriceViolation)" in out
    assert "refund tx 382c98" in out


def test_a_chainflip_amount_prints_its_18_decimals_exactly():
    """0.1 ETH read back through a float printed as 0.100000000000000006 ETH:
    float64 carries ~16 significant digits, and all 18 decimals are shown."""
    assert cli._swap_amount(10**17, "Ethereum", "ETH") == "0.100000000000000000 ETH"
    assert cli._swap_amount(123_456_789, "Bitcoin", "BTC") == "1.23456789 BTC"


def test_status_prints_base_units_for_an_asset_it_cannot_scale(monkeypatch, capsys):
    """Chainflip trades assets this wallet has no key for. Scaling one by a
    guessed number of decimals would misreport the amount by orders of
    magnitude; saying "base units" is honest."""
    _stub_chainflip(
        monkeypatch,
        _cf_status(dest_chain="Solana", dest_asset="SOL", output_amount=3_075_950_670),
    )
    args = build_parser().parse_args(["status", "3b" * 32])
    assert cli.cmd_status(args) == 0
    out = capsys.readouterr().out
    assert "3075950670" in out
    assert "base units" in out


def test_status_falls_through_to_thorchain_when_chainflip_never_saw_it(
    monkeypatch, capsys
):
    _stub_chainflip(monkeypatch, None)
    args = build_parser().parse_args(["status", "3b" * 32])
    assert cli.cmd_status(args) == 0
    captured = capsys.readouterr()
    assert "backend: chainflip" not in captured.out.lower()
    assert "not observed" in (captured.out + captured.err).lower()


def test_a_broken_chainflip_api_does_not_break_status(monkeypatch, capsys):
    """The probe is best-effort, exactly like the on-chain view: a dead endpoint
    must not cost the user the answer the other backends can still give."""
    import niquests

    _stub_chainflip(monkeypatch, niquests.exceptions.ConnectionError("down"))
    args = build_parser().parse_args(["status", "3b" * 32])
    assert cli.cmd_status(args) == 0
    captured = capsys.readouterr()
    assert "not observed" in (captured.out + captured.err).lower()


# --- status: a vault swap Chainflip has not witnessed yet --------------------
#
# Chainflip witnesses a deposit only once it confirms, so `status` run in the
# window that matters most -- straight after broadcast -- gets a 404 from the
# swapping service and used to fall through to "not observed by thorchain/maya
# ... it is not a swap inbound at all". For a vault swap that is not merely
# unhelpful, it is false. The deposit carries its whole intention in its own
# OP_RETURN, so it can be read from the transaction with nobody's service up.


def _cf_vault_esplora_tx(
    payload=None, *, vault=CF_VAULT, amount=178_100, confirmed=True
):
    """An Esplora ``/tx`` body for a Chainflip vault-swap deposit."""
    from swapsack.chains.coins import encode_op_return

    return {
        "txid": "3b" * 32,
        "size": 250,
        "weight": 1000,
        "fee": 500,
        "status": {
            "confirmed": confirmed,
            "block_height": 959_260 if confirmed else None,
        },
        "vin": [
            {
                "prevout": {
                    "scriptpubkey_type": "v0_p2wpkh",
                    "scriptpubkey_address": "bc1qspender",
                    "value": 200_000,
                }
            }
        ],
        "vout": [
            {
                "scriptpubkey_type": "v1_p2tr",
                "scriptpubkey_address": vault,
                "value": amount,
            },
            {
                "scriptpubkey_type": "op_return",
                "scriptpubkey": encode_op_return(
                    chainflip_vault_payload() if payload is None else payload
                ).hex(),
                "value": 0,
            },
            {
                "scriptpubkey_type": "v0_p2wpkh",
                "scriptpubkey_address": "bc1qchange",
                "value": 21_000,
            },
        ],
    }


def _stub_unwitnessed(monkeypatch, body, *, vaults=CF_VAULTS):
    """`status` with the deposit on-chain and Chainflip still 404ing on it."""
    from swapsack.chains.btc import parse_tx_summary

    class FakeBtc:
        chain = "BTC"

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def fetch_tx(self, txid):
            return None if body is None else parse_tx_summary(body)

    monkeypatch.setattr(cli, "_btc_adapter", lambda args, passphrase="": FakeBtc())
    monkeypatch.setattr(cli, "_chainflip_vaults", lambda: vaults)
    monkeypatch.setattr(
        "swapsack.backends.default_backends",
        lambda: [_StubBackend("thorchain", NOT_OBSERVED)],
    )

    class NoSwap:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def swap_status(self, txid):
            return None

    monkeypatch.setattr(cli, "_chainflip_client", lambda args: NoSwap())


def test_status_shows_a_tron_payout_as_a_tron_address(monkeypatch, capsys, fake_feed):
    payload = chainflip_vault_payload(
        asset_id=17, dest=bytes.fromhex("5cbdd86a2fa8dc4bddd8a8f69dba48572eec07fb")
    )
    tx = _cf_vault_esplora_tx(payload, confirmed=False)
    _stub_unwitnessed(monkeypatch, tx)
    args = build_parser().parse_args(["status", "3b" * 32])
    assert cli.cmd_status(args) == 0
    assert "TRX -> TJRabPrwbZy45sbavfcjinPJC18kjpRTv8" in capsys.readouterr().out


def test_an_evm_vault_call_names_its_tron_payout_as_a_tron_address():
    account = bytes.fromhex("5cbdd86a2fa8dc4bddd8a8f69dba48572eec07fb")
    assert cli._vault_swap_destination("Tron", account) == (
        "TJRabPrwbZy45sbavfcjinPJC18kjpRTv8"
    )


def test_status_reads_an_unwitnessed_vault_swap_out_of_the_deposit_itself(
    monkeypatch, capsys, fake_feed
):
    _stub_unwitnessed(monkeypatch, _cf_vault_esplora_tx(confirmed=False))
    args = build_parser().parse_args(["status", "3b" * 32])
    assert cli.cmd_status(args) == 0
    captured = capsys.readouterr()
    out, combined = captured.out, captured.out + captured.err

    assert "chainflip" in out.lower()
    # What was paid, and to which of the protocol's published vaults.
    assert "0.00178100 BTC" in out
    assert CF_VAULT in out
    # What the payload promises: our destination and the floor it enforces.
    assert "0x000000000000000000000000000000000000dead" in out.lower()
    assert "3.000000000000000000 ETH" in out
    # And above all, not the answer that sent the user looking for a lost swap.
    assert "not observed" not in combined.lower()
    assert "not a swap inbound" not in combined.lower()


def test_status_says_an_unconfirmed_deposit_is_why_chainflip_has_not_seen_it(
    monkeypatch, capsys, fake_feed
):
    """The reason matters: unconfirmed means "wait", not "something went wrong".

    `_print_onchain_tx` already prints its own "unconfirmed (in mempool)" line
    for any BTC hash, confirmed or not — a bare "confirm" substring check
    would pass on that line alone with the sentence under test deleted, so
    this pins the specific sentence the pre-witness report adds.
    """
    _stub_unwitnessed(monkeypatch, _cf_vault_esplora_tx(confirmed=False))
    args = build_parser().parse_args(["status", "3b" * 32])
    assert cli.cmd_status(args) == 0
    combined = "".join(capsys.readouterr())
    assert "Chainflip has not witnessed this deposit yet" in combined
    assert "it is still unconfirmed" in combined


def test_status_does_not_read_a_thorchain_memo_as_a_chainflip_payload(
    monkeypatch, capsys, fake_feed
):
    """A `=:` memo can be 48 bytes too. Length alone must not make it a vault
    swap -- an ASCII memo never starts with the payload's version byte."""
    # The address is trimmed so the memo lands on exactly 48 bytes, which is
    # the whole point: the collision this guards against is a length one.
    memo = b"=:ETH.ETH:0x" + b"0" * 32 + b"dead"
    assert len(memo) == 48
    _stub_unwitnessed(monkeypatch, _cf_vault_esplora_tx(payload=memo))
    args = build_parser().parse_args(["status", "3b" * 32])
    assert cli.cmd_status(args) == 0
    captured = capsys.readouterr()
    assert "chainflip" not in captured.out.lower()
    assert "not observed" in (captured.out + captured.err).lower()


def test_status_will_not_call_an_unknown_destination_asset_id_a_vault_swap(
    monkeypatch, capsys, fake_feed
):
    """The payout is only reportable for an asset id this wallet can name. An
    id it cannot is a payload it cannot scale a payout for — but it is still
    Chainflip's own format, and the fallback message has to say that rather
    than the generic "not a swap inbound at all", which would be false."""
    _stub_unwitnessed(
        monkeypatch, _cf_vault_esplora_tx(chainflip_vault_payload(asset_id=99))
    )
    args = build_parser().parse_args(["status", "3b" * 32])
    assert cli.cmd_status(args) == 0
    captured = capsys.readouterr()
    combined = captured.out + captured.err
    # The OP_RETURN line still calls it a Chainflip payload — version 1 and 48
    # bytes is what one is. What must not appear is the swap *report* (built
    # on `_swap_amount`, which would need the unknown asset's decimals).
    assert "backend: chainflip — vault swap, read" not in captured.out.lower()
    # And the generic "not a swap inbound at all" claim must not appear either
    # — this transaction plainly is one, just not one this wallet can report.
    assert "not a swap inbound at all" not in combined.lower()
    assert "chainflip vault-swap payload" in combined.lower()
    assert "asset id 99" in combined.lower()
    assert "scan.chainflip.io" in combined.lower()


def test_status_flags_a_vault_swap_that_pays_no_published_vault(
    monkeypatch, capsys, fake_feed
):
    """The payload says what a deposit asks for; only the vault list says who
    it paid — and vaults rotate every few days (docs/chainflip-effort.md), so
    "not in today's list" is a reason to check, never proof the swap failed.
    The wording must say that, not claim it "will never happen"."""
    _stub_unwitnessed(
        monkeypatch, _cf_vault_esplora_tx(vault="bc1qnotavault"), vaults=CF_VAULTS
    )
    args = build_parser().parse_args(["status", "3b" * 32])
    assert cli.cmd_status(args) == 0
    out = capsys.readouterr().out
    assert "WARNING" in out
    assert "does not pay an address the current vault list publishes" in out
    assert "rotate" in out.lower()
    # Certainty the vault list cannot support is exactly what this used to
    # overclaim — the fix is dropping it, not rewording it.
    assert "never happen" not in out.lower()
    assert "will never see it" not in out.lower()
    # A vault mismatch must not cost the deposit figure: it is still the
    # useful half of the answer, mismatch or not.
    assert "0.00178100 BTC" in out
    assert "bc1qnotavault" in out


def test_status_prints_the_deposit_amount_on_stdout_even_with_a_vault_mismatch(
    monkeypatch, capsys, fake_feed
):
    """A redirected `status … > file` must not lose the vault warning: it
    changes how every line above it in the file should be read."""
    _stub_unwitnessed(
        monkeypatch, _cf_vault_esplora_tx(vault="bc1qnotavault"), vaults=CF_VAULTS
    )
    args = build_parser().parse_args(["status", "3b" * 32])
    assert cli.cmd_status(args) == 0
    captured = capsys.readouterr()
    assert "WARNING" in captured.out
    assert "WARNING" not in captured.err


def test_status_still_reads_the_payload_when_the_vault_list_is_unreachable(
    monkeypatch, capsys, fake_feed
):
    """The vault check is the only part that needs a node. Losing it must cost
    the confirmation, not the answer."""
    _stub_unwitnessed(monkeypatch, _cf_vault_esplora_tx(), vaults=frozenset())
    args = build_parser().parse_args(["status", "3b" * 32])
    assert cli.cmd_status(args) == 0
    captured = capsys.readouterr()
    out = captured.out
    assert "chainflip" in out.lower()
    assert "3.000000000000000000 ETH" in out
    # Nothing was checked, so nothing may be claimed either way.
    assert "publish" not in (out + captured.err).lower()


def test_status_does_not_say_unwitnessed_when_chainflip_was_never_reached(
    monkeypatch, capsys, fake_feed
):
    """A dead endpoint is not a 404. "Not witnessed yet" is a claim about the
    protocol's state, and a swap it may already have paid out must not be
    described that way just because the swapping service timed out."""
    import niquests

    _stub_unwitnessed(monkeypatch, _cf_vault_esplora_tx())
    monkeypatch.setattr(
        cli,
        "_chainflip_client",
        lambda args: _cf_client(niquests.exceptions.ConnectionError("down")),
    )
    args = build_parser().parse_args(["status", "3b" * 32])
    assert cli.cmd_status(args) == 0
    captured = capsys.readouterr()
    combined = captured.out + captured.err
    # The payload still reads, so the user is not left empty-handed.
    assert "3.000000000000000000 ETH" in captured.out
    assert "could not be reached" in combined.lower()
    assert "has not witnessed" not in combined.lower()


def test_chainflip_vaults_answers_empty_when_the_rpc_is_down(monkeypatch):
    import niquests

    import swapsack.chainflip as chainflip_mod

    def boom(*a, **kw):
        raise niquests.exceptions.ConnectionError("down")

    monkeypatch.setattr(chainflip_mod, "ChainflipRpc", boom)
    assert cli._chainflip_vaults() == frozenset()


def test_status_prefers_chainflips_own_answer_to_the_decoded_payload(
    monkeypatch, capsys, fake_feed
):
    """Once the protocol has witnessed the deposit its view is strictly better
    -- it knows what was actually paid out, which the payload only bounds."""
    _stub_unwitnessed(monkeypatch, _cf_vault_esplora_tx())
    monkeypatch.setattr(cli, "_chainflip_client", lambda args: _cf_client(_cf_status()))
    args = build_parser().parse_args(["status", "3b" * 32])
    assert cli.cmd_status(args) == 0
    out = capsys.readouterr().out
    assert "COMPLETED" in out
    assert "421.500000 USDT" in out
    assert "read from the deposit" not in out.lower()


def test_status_json_is_one_document_for_an_unwitnessed_vault_swap(
    monkeypatch, capsys, fake_feed
):
    """The pre-witness path prints a whole report of its own; in --json mode
    all of it must land on stderr, and the deposit it was read from in the
    document."""
    _stub_unwitnessed(monkeypatch, _cf_vault_esplora_tx(confirmed=False))
    args = build_parser().parse_args(["status", "3b" * 32, "--json"])
    assert cli.cmd_status(args) == 0
    captured = capsys.readouterr()
    doc = json.loads(captured.out)
    assert doc["backend"] == "chainflip"
    assert doc["witnessed"] is False
    assert doc["onchain"]["confirmed"] is False
    assert doc["onchain"]["outputs"][0]["address"] == CF_VAULT
    assert doc["onchain"]["outputs"][0]["value"] == 178_100
    # The payload, as hex: it is binary and must survive the round trip.
    payload = bytes.fromhex(doc["onchain"]["outputs"][1]["op_return_data"])
    assert payload == chainflip_vault_payload()
    assert "3.000000000000000000 ETH" in captured.err


def test_status_json_is_one_document_for_an_unknown_destination_asset_id(
    monkeypatch, capsys, fake_feed
):
    _stub_unwitnessed(
        monkeypatch, _cf_vault_esplora_tx(chainflip_vault_payload(asset_id=99))
    )
    args = build_parser().parse_args(["status", "3b" * 32, "--json"])
    assert cli.cmd_status(args) == 0
    captured = capsys.readouterr()
    doc = json.loads(captured.out)
    assert doc["backend"] == "chainflip"
    assert doc["witnessed"] is False
    assert doc["asset_id"] == 99
    assert doc["onchain"]["txid"] == "3b" * 32
    assert "scan.chainflip.io" in captured.err


def test_status_json_carries_the_onchain_view_of_a_plain_send(
    monkeypatch, capsys, fake_feed
):
    """For a BTC tx no protocol observed, the inputs, outputs and fee are the
    whole answer; a document that only says "not observed" drops it."""
    memo = b"=:ETH.ETH:0x1111111111111111111111111111111111111111:6700000"
    _stub_unwitnessed(monkeypatch, _cf_vault_esplora_tx(payload=memo))
    args = build_parser().parse_args(["status", "3b" * 32, "--json"])
    assert cli.cmd_status(args) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["backend"] is None
    onchain = doc["onchain"]
    assert onchain["fee"] == 500
    assert onchain["block_height"] == 959_260
    assert onchain["inputs"][0]["address"] == "bc1qspender"
    assert onchain["inputs"][0]["value"] == 200_000
    assert [o["value"] for o in onchain["outputs"]] == [178_100, 0, 21_000]
    assert bytes.fromhex(onchain["outputs"][1]["op_return_data"]) == memo


# --- status: which backend settled it ----------------------------------------
#
# A `status` output that never names the protocol leaves the reader to infer it
# from the shape of the answer. Three places got it wrong: the OP_RETURN line
# called every memo a "swap/LP memo" (THORChain's wording, on a transaction
# that may be a Chainflip one), and the thornode view named the backend only
# when more than one was tried, and then only on stderr.


def test_status_names_chainflip_on_the_op_return_line(monkeypatch, capsys, fake_feed):
    """A vault-swap payload is not a "swap/LP memo" — it is Chainflip's, and
    the bytes say so without asking anyone."""
    _stub_unwitnessed(monkeypatch, _cf_vault_esplora_tx())
    args = build_parser().parse_args(["status", "3b" * 32])
    assert cli.cmd_status(args) == 0
    out = capsys.readouterr().out
    op_return = [line for line in out.splitlines() if "OP_RETURN" in line]
    assert len(op_return) == 1
    assert "chainflip" in op_return[0].lower()


def test_status_names_thorchain_on_a_memo_op_return_line(
    monkeypatch, capsys, fake_feed
):
    """The other side of the same coin: a `=:` memo is a thornode deposit, and
    saying which protocol is the point."""
    memo = b"=:ETH.ETH:0x1111111111111111111111111111111111111111:6700000"
    _stub_unwitnessed(monkeypatch, _cf_vault_esplora_tx(payload=memo))
    args = build_parser().parse_args(["status", "3b" * 32])
    assert cli.cmd_status(args) == 0
    out = capsys.readouterr().out
    op_return = [line for line in out.splitlines() if "OP_RETURN" in line]
    assert len(op_return) == 1
    assert "thorchain" in op_return[0].lower() or "maya" in op_return[0].lower()


@pytest.mark.parametrize("backend", ["thorchain", "maya"])
def test_status_reports_a_completed_swap_as_observed(
    monkeypatch, capsys, no_onchain_btc, no_chainflip, backend
):
    """Once inbound observation completes, the node drops `started` from the
    stage. Keying on that flag reported every finished swap as "not observed".

    The fixture is modelled on these live `/tx/status/{hash}` captures:

    - unknown hash, either node: top-level keys `stages` only, and
      `{"started": false, "final_count": 0, "completed": false}`
    - completed, THORChain 2026-08-16: has `tx`, and
      `{"final_count": 93, "completed": true}`
    - completed, Maya 2026-09-23: keys `out_txs`, `planned_out_txs`,
      `stages`, `tx`, and `{"final_count": 0, "completed": true}`
    """
    completed = {
        "tx": {"id": "AB" * 32, "memo": "=:ETH.ETH:0xabc"},
        "planned_out_txs": [],
        "out_txs": [],
        "stages": {"inbound_observed": {"final_count": 93, "completed": True}},
    }
    monkeypatch.setattr(
        "swapsack.backends.get_backend", lambda name: _StubBackend(name, completed)
    )
    args = build_parser().parse_args(["status", "ab" * 32, "--backend", backend])
    assert cli.cmd_status(args) == 0
    captured = capsys.readouterr()
    assert f"backend: {backend}" in captured.out
    assert "not observed" not in (captured.out + captured.err).lower()


def test_status_auto_stops_at_the_backend_that_completed_the_swap(
    monkeypatch, capsys, no_onchain_btc, no_chainflip
):
    """With `--backend auto`, a completed THORChain swap used to read as
    unobserved, so `status` fell through and printed Maya's empty body."""
    completed = {
        "tx": {"id": "AB" * 32, "memo": "=:ETH.ETH:0xabc"},
        "stages": {"inbound_observed": {"final_count": 93, "completed": True}},
    }
    monkeypatch.setattr(
        "swapsack.backends.default_backends",
        lambda: [
            _StubBackend("thorchain", completed),
            _StubBackend("maya", NOT_OBSERVED),
        ],
    )
    args = build_parser().parse_args(["status", "ab" * 32])
    assert cli.cmd_status(args) == 0
    captured = capsys.readouterr()
    assert "backend: thorchain" in captured.out
    assert "backend: maya" not in captured.out
    assert '"started": false' not in captured.out
    assert "not observed" not in (captured.out + captured.err).lower()


def test_status_names_the_backend_even_when_only_one_was_asked(
    monkeypatch, capsys, no_onchain_btc, no_chainflip
):
    """`--backend thorchain` used to answer with bare JSON and never say whose
    view it was. One backend queried is still a backend worth naming."""
    observed = {"stages": {"inbound_observed": {"started": True}}}
    monkeypatch.setattr(
        "swapsack.backends.get_backend", lambda name: _StubBackend(name, observed)
    )
    args = build_parser().parse_args(["status", "ab" * 32, "--backend", "thorchain"])
    assert cli.cmd_status(args) == 0
    captured = capsys.readouterr()
    assert "thorchain" in captured.out


def test_status_default_is_a_short_summary_and_json_keeps_the_body(
    monkeypatch, capsys, no_onchain_btc, no_chainflip
):
    """The default used to be thornode's whole /tx/status body: dozens of
    lines of JSON to find one stage in. `--json` keeps that for scripts."""
    observed = {
        "tx": {
            "id": "AB" * 32,
            "from_address": "bc1qsender",
            "coins": [{"asset": "BTC.BTC", "amount": "1000000"}],
            "memo": "=:ETH.ETH:0xdest",
        },
        "out_txs": [
            {
                "id": "CD" * 32,
                "to_address": "0xdest",
                "coins": [{"asset": "ETH.ETH", "amount": "29950000"}],
                "memo": "OUT:" + "AB" * 32,
            }
        ],
        "stages": {
            "inbound_observed": {"completed": True},
            "swap_finalised": {"completed": True},
            "outbound_signed": {"completed": True},
        },
    }
    monkeypatch.setattr(
        "swapsack.backends.default_backends",
        lambda: [_StubBackend("thorchain", observed)],
    )
    assert cli.cmd_status(build_parser().parse_args(["status", "ab" * 32])) == 0
    out = capsys.readouterr().out
    assert out.startswith("backend: thorchain\n")
    assert "{" not in out
    assert "0.29950000 ETH.ETH" in out and "CD" * 32 in out

    args = build_parser().parse_args(["status", "ab" * 32, "--json"])
    assert cli.cmd_status(args) == 0
    assert json.loads(capsys.readouterr().out) == {
        "backend": "thorchain",
        "status": observed,
    }


def test_status_default_summarises_a_native_tx(
    monkeypatch, capsys, no_onchain_btc, no_chainflip
):
    failed = {"height": "28899638", "code": 99, "raw_log": "paused LP actions"}
    monkeypatch.setattr(
        "swapsack.backends.default_backends",
        lambda: [_StubBackend("thorchain", NOT_OBSERVED, native=failed)],
    )
    assert cli.cmd_status(build_parser().parse_args(["status", "AB" * 32])) == 0
    captured = capsys.readouterr()
    assert "{" not in captured.out
    # Still on stdout: `status H 2>/dev/null` must not look like a success.
    assert "FAILED" in captured.out and "28899638" in captured.out


def test_status_puts_the_observing_backend_on_stdout(
    monkeypatch, capsys, no_onchain_btc, no_chainflip
):
    """It was on stderr, so a redirected run kept the swap and lost whose it
    was. The backend is part of the answer, not a diagnostic."""
    observed = {"stages": {"inbound_observed": {"started": True}}}
    monkeypatch.setattr(
        "swapsack.backends.default_backends",
        lambda: [
            _StubBackend("thorchain", NOT_OBSERVED),
            _StubBackend("maya", observed),
        ],
    )
    args = build_parser().parse_args(["status", "ab" * 32])
    assert cli.cmd_status(args) == 0
    assert "maya" in capsys.readouterr().out


# --- the swap summary's own tracking advice ---------------------------------


def test_the_chainflip_swap_summary_points_at_swapsack_status(monkeypatch, capsys):
    """Until `status` learned to read Chainflip, this line could only send the
    user to a website. It is the wallet's own command now, so say that."""
    import swapsack.chainflip as chainflip_mod
    from swapsack.chainflip import ChainflipFees, ChainflipQuote, VaultSwap
    from swapsack.swap import SwapRequest

    quote = ChainflipQuote(
        expected_amount_out=300_000_000,
        fees=ChainflipFees(
            asset="ETH.ETH",
            outbound=0,
            affiliate=0,
            liquidity=0,
            total=0,
            slippage_bps=0,
            total_bps=0,
        ),
        egress_amount=3 * 10**18,
        deposit_amount=178_100,
        intermediate_amount=None,
        estimated_duration_seconds=1800,
        low_liquidity_warning=False,
        recommended_slippage_bps=100,
        raw={},
    )
    vault_swap = VaultSwap(
        deposit_address=CF_VAULT,
        payload=chainflip_vault_payload(),
        known_vaults=CF_VAULTS,
        destination_asset_id=1,
        destination_bytes=CF_DEST20,
        min_output_amount=CF_MIN_OUT,
    )

    class _Rpc:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    class _Client(_Rpc):
        def quote(self, src, dst, amount):
            return {}

    monkeypatch.setattr(chainflip_mod, "parse_chainflip_quote", lambda *a, **kw: quote)
    monkeypatch.setattr(chainflip_mod, "ChainflipRpc", _Rpc)
    monkeypatch.setattr(
        chainflip_mod, "prepare_vault_swap", lambda *a, **kw: vault_swap
    )
    monkeypatch.setattr(cli, "_confirm_and_execute", lambda *a, **kw: 0)

    class _Adapter:
        chain = "BTC"

        def build_and_verify_vault_swap(self, **kw):
            return SimpleNamespace(built=SimpleNamespace(fee=500), problems=[])

    args = build_parser().parse_args(
        ["swap", "--from", "BTC", "--to", "ETH", "--amount", "0.001781"]
    )
    rc = cli._swap_via_chainflip(
        args,
        adapter=_Adapter(),
        backend=SimpleNamespace(name="chainflip", client=_Client()),
        request=SwapRequest(
            from_asset="BTC.BTC",
            to_asset="ETH.ETH",
            amount=178_100,
            destination="0x000000000000000000000000000000000000dEaD",
        ),
        dest="0x000000000000000000000000000000000000dEaD",
        mnemonic="",
        utxos=[],
        fee_rate=2,
        change_address="bc1qchange",
        sweep=False,
    )
    assert rc == 0
    lines = capsys.readouterr().out.splitlines()
    track = [line for line in lines if line.startswith("track:")]
    assert len(track) == 1
    assert "swapsack status" in track[0]
    # The stale advice was a website, because nothing else could read the swap.
    # Naming scan.chainflip.io as a second option is fine; leading with it,
    # having told the user only what this *isn't*, is what was not good enough.
    assert "this is not a THORChain swap" not in track[0]


def test_history_lists_trx_in_six_decimals(monkeypatch, capsys):
    """TRON is single-address (no gap scan) and counts in sun, not 1e8 units."""
    from swapsack.chains.base import TxEntry, TxSummary
    from swapsack.chains.history import AddressTxs
    from swapsack.chains.tron import TronAdapter

    send = TxSummary(
        txid="ab" * 32,
        confirmed=True,
        block_height=87_000_000,
        block_time=1_792_667_058,
        fee=1_100_000,
        vsize=0,
        inputs=(TxEntry(value=11_100_000, address="OURS"),),
        outputs=(TxEntry(value=10_000_000, address="TStranger"),),
    )

    class FakeTron(TronAdapter):
        def derive_address(self, mnemonic, path=""):
            return "OURS"

        def address_txs(self, address, *, limit=500):
            assert address == "OURS"
            return AddressTxs(transactions=[send])

    monkeypatch.setitem(
        cli._HISTORY_ADAPTERS, "TRX", lambda args, passphrase="": FakeTron()
    )
    monkeypatch.setattr(cli, "_load_mnemonic", lambda args: (HISTORY_MNEMONIC, ""))
    args = build_parser().parse_args(["history", "--asset", "TRX", "--yes"])
    assert cli.cmd_history(args) == 0
    out = capsys.readouterr().out
    assert "-11.100000" in out
    assert "-> TStranger" in out
    assert "fee 1100000" in out


def test_history_json_states_the_decimals(monkeypatch, capsys):
    """TRX counts in sun (1e6) where the UTXO chains count in 1e8, so the raw
    integers in --json are ambiguous unless the envelope says which."""
    from swapsack.chains.history import AddressTxs
    from swapsack.chains.tron import TronAdapter

    class FakeTron(TronAdapter):
        def derive_address(self, mnemonic, path=""):
            return "OURS"

        def address_txs(self, address, *, limit=500):
            return AddressTxs(transactions=[])

    monkeypatch.setitem(
        cli._HISTORY_ADAPTERS, "TRX", lambda args, passphrase="": FakeTron()
    )
    monkeypatch.setattr(cli, "_load_mnemonic", lambda args: (HISTORY_MNEMONIC, ""))
    args = build_parser().parse_args(["history", "--asset", "TRX", "--yes", "--json"])
    assert cli.cmd_history(args) == 0
    assert json.loads(capsys.readouterr().out)["decimals"] == 6


def test_utxos_does_not_offer_trx():
    """An account has no outputs to list: only `history` generalises."""
    with pytest.raises(SystemExit):
        build_parser().parse_args(["utxos", "--asset", "TRX"])


def _trx_history_must_not_run(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("reached the indexer / keystore without consent")

    monkeypatch.setitem(cli._HISTORY_ADAPTERS, "TRX", boom)
    monkeypatch.setattr(cli, "_load_mnemonic", boom)


def test_trx_history_asks_before_handing_the_address_to_an_indexer(monkeypatch, capsys):
    """TronGrid learns the address, so anything but a typed 'yes' stops before
    the passphrase prompt and before any request."""
    _trx_history_must_not_run(monkeypatch)
    monkeypatch.setattr("builtins.input", lambda prompt="": "y")
    args = build_parser().parse_args(["history", "--asset", "TRX"])
    assert cli.cmd_history(args) == 1
    captured = capsys.readouterr()
    assert "api.trongrid.io" in captured.err
    # The question goes to stderr, so `--json` output stays parseable.
    assert captured.out == ""


def test_trx_history_proceeds_on_a_typed_yes(monkeypatch, capsys):
    monkeypatch.setattr("builtins.input", lambda prompt="": "yes")
    monkeypatch.setattr(cli, "_load_mnemonic", lambda args: (HISTORY_MNEMONIC, ""))

    class Stop(Exception):
        pass

    def reached(args, passphrase=""):
        raise Stop

    monkeypatch.setitem(cli._HISTORY_ADAPTERS, "TRX", reached)
    args = build_parser().parse_args(["history", "--asset", "TRX"])
    with pytest.raises(Stop):
        cli.cmd_history(args)


def test_trx_history_consent_on_closed_stdin_aborts_cleanly(monkeypatch, capsys):
    """Run from cron or a pipe without --yes: refuse with the usual message, not
    an EOFError traceback."""
    _trx_history_must_not_run(monkeypatch)

    def eof(prompt=""):
        raise EOFError

    monkeypatch.setattr("builtins.input", eof)
    args = build_parser().parse_args(["history", "--asset", "TRX"])
    assert cli.cmd_history(args) == 1
    assert "aborted" in capsys.readouterr().err


def test_btc_history_asks_nothing(monkeypatch, capsys):
    _history_btc(monkeypatch)

    def no_input(prompt=""):
        raise AssertionError("BTC history needs no consent")

    monkeypatch.setattr("builtins.input", no_input)
    assert cli.cmd_history(build_parser().parse_args(["history"])) == 0


# --- CACAO-only add and the CACAO Pool ---------------------------------------


class _FakeNativeMaya(_FakeSymMaya):
    """_FakeSymMaya that records what it was asked to build."""

    def __init__(self, balance=10**20):
        super().__init__(balance=balance)
        self.deposits = []

    def build_and_verify_native_deposit(self, **kwargs):
        self.deposits.append(kwargs)
        return super().build_and_verify_native_deposit(**kwargs)


class _FakeMayaClient(_FakeSymThor):
    def __init__(self, *, provider=None, mimir=None):
        self._provider = provider
        self._mimir = {"CACAOPOOLENABLED": 1, "CACAOPOOLDEPOSITMATURITYBLOCKS": 302400}
        self._mimir.update(mimir or {})
        self.path_prefix = "mayachain"

    def mimir(self):
        return self._mimir

    def pool_provider(self, address):
        return self._provider

    def last_height(self):
        return 20_000_000

    def liquidity_provider(self, pool, address):
        return None


def _wire_native(monkeypatch, *, maya=None, client=None):
    import swapsack.cli as cli

    maya = maya or _FakeNativeMaya()
    client = client or _FakeMayaClient()
    monkeypatch.setattr(cli, "_load_mnemonic", lambda args: ("mnemonic", ""))
    monkeypatch.setattr(cli, "_maya_adapter", lambda args, passphrase="": maya)
    monkeypatch.setattr(cli, "_liquidity_client", lambda args: client)
    return maya


def test_add_liquidity_protocol_only_dry_run(monkeypatch, capsys):
    import swapsack.cli as cli

    maya = _wire_native(monkeypatch)
    args = build_parser().parse_args(
        [
            "add-liquidity",
            "--asset",
            "BTC",
            "--amount",
            "50",
            "--protocol-only",
            "--backend",
            "maya",
        ]
    )
    assert cli.cmd_add_liquidity(args) == 0
    (deposit,) = maya.deposits
    assert deposit["memo"] == "+:BTC.BTC"
    assert deposit["amount"] == 50 * 10**10  # --amount is CACAO, 1e10
    out = capsys.readouterr().out
    assert "50.00000000 CACAO" in out
    assert "withdraws entirely as CACAO" in out
    assert "DRY RUN" in out
    assert not maya.broadcasted


def test_add_liquidity_protocol_only_excludes_symmetric():
    with pytest.raises(SystemExit):
        build_parser().parse_args(
            [
                "add-liquidity",
                "--asset",
                "BTC",
                "--amount",
                "1",
                "--protocol-only",
                "--symmetric",
            ]
        )


def test_add_liquidity_protocol_only_refuses_amount_max(monkeypatch, capsys):
    import swapsack.cli as cli

    maya = _wire_native(monkeypatch)
    args = build_parser().parse_args(
        [
            "add-liquidity",
            "--asset",
            "BTC",
            "--amount",
            "max",
            "--protocol-only",
            "--backend",
            "maya",
        ]
    )
    assert cli.cmd_add_liquidity(args) == 2
    assert "max" in capsys.readouterr().err
    assert maya.deposits == []


def test_add_liquidity_protocol_only_refuses_wrong_backend(monkeypatch, capsys):
    """DASH has no THORChain pool: refused before the keystore is touched."""
    import swapsack.cli as cli

    def no_keystore(args):
        raise AssertionError("keystore opened")

    monkeypatch.setattr(cli, "_load_mnemonic", no_keystore)
    args = build_parser().parse_args(
        ["add-liquidity", "--asset", "DASH", "--amount", "1", "--protocol-only"]
    )
    assert cli.cmd_add_liquidity(args) == 2


def test_withdraw_protocol_only_position_says_it_pays_out_in_cacao(monkeypatch, capsys):
    import swapsack.cli as cli
    from swapsack.thorchain import parse_liquidity_provider

    position = parse_liquidity_provider(
        {
            "asset": "BTC.BTC",
            "asset_address": "",
            "cacao_address": PROTOCOL_ADDRESS,
            "units": "1000",
            "asset_redeem_value": "100",
            "cacao_redeem_value": "100000",
        }
    )
    seen, protocol = _wire_withdraw(monkeypatch, position=position)
    args = build_parser().parse_args(
        ["withdraw-liquidity", "--asset", "BTC", "--backend", "maya"]
    )
    assert cli.cmd_withdraw_liquidity(args) == 0
    assert protocol.deposits[0]["memo"] == "-:BTC.BTC:10000"
    out = capsys.readouterr().out
    assert "SYMMETRIC" not in out
    assert f"returns:  everything as CACAO to {PROTOCOL_ADDRESS}" in out


def test_cacao_pool_add_dry_run(monkeypatch, capsys):
    import swapsack.cli as cli

    maya = _wire_native(monkeypatch)
    args = build_parser().parse_args(["cacao-pool-add", "--amount", "12.5"])
    assert cli.cmd_pool_add(args) == 0
    (deposit,) = maya.deposits
    assert deposit["memo"] == "pool+"
    assert deposit["amount"] == 125 * 10**9
    out = capsys.readouterr().out
    assert "12.50000000 CACAO" in out
    assert "302400 blocks" in out  # the lock-up, before the user confirms
    assert "DRY RUN" in out
    assert not maya.broadcasted


def test_cacao_pool_add_reports_a_disabled_pool(monkeypatch, capsys):
    import swapsack.cli as cli

    maya = _wire_native(
        monkeypatch, client=_FakeMayaClient(mimir={"CACAOPOOLENABLED": 0})
    )
    args = build_parser().parse_args(["cacao-pool-add", "--amount", "1"])
    assert cli.cmd_pool_add(args) == 1
    assert "CACAOPOOLENABLED" in capsys.readouterr().err
    assert maya.deposits == []


def test_cacao_pool_withdraw_dry_run(monkeypatch, capsys):
    import swapsack.cli as cli
    from swapsack.thorchain import PoolProviderPosition

    provider = PoolProviderPosition(
        address="maya1qqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqq",
        units=10**12,
        value=4 * 10**12,
        pnl=10**11,
        deposit_amount=39 * 10**11,
        last_deposit_height=1,
    )
    maya = _wire_native(monkeypatch, client=_FakeMayaClient(provider=provider))
    args = build_parser().parse_args(["cacao-pool-withdraw", "--bps", "5000"])
    assert cli.cmd_pool_withdraw(args) == 0
    (deposit,) = maya.deposits
    assert deposit["memo"] == "pool-:5000"
    assert deposit["amount"] == 0
    out = capsys.readouterr().out
    assert "~200.00000000 CACAO" in out  # half of a 400 CACAO position
    assert "DRY RUN" in out


def test_cacao_pool_withdraw_reports_an_immature_deposit(monkeypatch, capsys):
    import swapsack.cli as cli
    from swapsack.thorchain import PoolProviderPosition

    provider = PoolProviderPosition(
        address="maya1x",
        units=1,
        value=1,
        pnl=0,
        deposit_amount=1,
        last_deposit_height=19_999_000,
    )
    maya = _wire_native(monkeypatch, client=_FakeMayaClient(provider=provider))
    args = build_parser().parse_args(["cacao-pool-withdraw"])
    assert cli.cmd_pool_withdraw(args) == 1
    assert "301400 more blocks" in capsys.readouterr().err
    assert maya.deposits == []


def test_balance_shows_the_cacao_pool_position(monkeypatch, capsys):
    import swapsack.cli as cli
    from swapsack.thorchain import PoolProviderPosition

    class Client:
        def pool_provider(self, address):
            assert address == PROTOCOL_ADDRESS
            return PoolProviderPosition(
                address=address,
                units=1,
                value=21232836938488,
                pnl=342836938488,
                deposit_amount=20890000000000,
                last_deposit_height=1,
            )

    rows = []
    cli._report_protocol_pool(
        [_FakeLpBackend("thorchain", None), _FakeLpBackend("maya", Client())],
        "maya",
        {"maya": PROTOCOL_ADDRESS},
        rows,
    )
    assert [r.label.strip() for r in rows] == ["+CACAO Pool"]
    assert rows[0].amount == pytest.approx(2123.2836938488)


def test_balance_shows_the_runepool_position():
    import swapsack.cli as cli
    from swapsack.thorchain import PoolProviderPosition

    class Client:
        def pool_provider(self, address):
            assert address == "thor1abc"
            return PoolProviderPosition(
                address=address,
                units=1,
                value=2151132778,
                pnl=-690095260,
                deposit_amount=2941054744,
                last_deposit_height=1,
            )

    rows = []
    cli._report_protocol_pool(
        [_FakeLpBackend("thorchain", Client()), _FakeLpBackend("maya", None)],
        "thorchain",
        {"thorchain": "thor1abc"},
        rows,
    )
    assert [r.label.strip() for r in rows] == ["+RUNEPool"]
    assert rows[0].amount == pytest.approx(21.51132778)


class _FakeNativeThor(_FakeNativeMaya):
    chain = "THOR"
    asset = "THOR.RUNE"
    symbol = "RUNE"
    decimals = 8

    def derive_address(self, mnemonic, path=None):
        return "thor1qqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqq"


class _FakeThorClient(_FakeMayaClient):
    def __init__(self, *, provider=None, mimir=None):
        super().__init__(provider=provider)
        self._mimir = {"RUNEPOOLENABLED": 1, "RUNEPOOLDEPOSITMATURITYBLOCKS": 432000}
        self._mimir.update(mimir or {})
        self.path_prefix = "thorchain"


def test_rune_pool_add_dry_run(monkeypatch, capsys):
    import swapsack.cli as cli

    thor = _FakeNativeThor()
    monkeypatch.setattr(cli, "_load_mnemonic", lambda args: ("mnemonic", ""))
    monkeypatch.setattr(cli, "_thor_adapter", lambda args, passphrase="": thor)
    monkeypatch.setattr(cli, "_liquidity_client", lambda args: _FakeThorClient())
    args = build_parser().parse_args(["rune-pool-add", "--amount", "2.5"])
    assert args.backend == "thorchain"
    assert cli.cmd_pool_add(args) == 0
    (deposit,) = thor.deposits
    assert deposit["memo"] == "pool+"
    assert deposit["amount"] == 250_000_000  # RUNE is 1e8
    out = capsys.readouterr().out
    assert "2.50000000 RUNE into the RUNEPool" in out
    assert "432000 blocks" in out
    assert not thor.broadcasted


def test_rune_pool_withdraw_parses_to_thorchain():
    args = build_parser().parse_args(["rune-pool-withdraw", "--bps", "100"])
    assert args.backend == "thorchain" and args.bps == 100
    assert build_parser().parse_args(["cacao-pool-withdraw"]).backend == "maya"


class _SequencedPoolClient(_FakeMayaClient):
    """A Maya client whose provider record changes after the broadcast."""

    def __init__(self, positions):
        super().__init__()
        self._positions = list(positions)

    def pool_provider(self, address):
        return (
            self._positions.pop(0) if len(self._positions) > 1 else self._positions[0]
        )


def _pool_position(units):
    from swapsack.thorchain import PoolProviderPosition

    return PoolProviderPosition(
        address="maya1x",
        units=units,
        value=units * 4,
        pnl=0,
        deposit_amount=units * 4,
        last_deposit_height=1,
    )


def test_cacao_pool_withdraw_confirms_the_units_dropped(monkeypatch, capsys):
    import swapsack.cli as cli

    monkeypatch.setattr(cli.time, "sleep", lambda s: None)
    client = _SequencedPoolClient(
        [_pool_position(10**12), _pool_position(10**12), _pool_position(5 * 10**11)]
    )
    maya = _wire_native(monkeypatch, client=client)
    args = build_parser().parse_args(
        ["cacao-pool-withdraw", "--bps", "5000", "--confirm", "--yes"]
    )
    assert cli.cmd_pool_withdraw(args) == 0
    assert maya.broadcasted
    assert "withdrawn: units 1000000000000 -> 500000000000" in capsys.readouterr().out


def test_cacao_pool_withdraw_says_when_the_network_refused_it(monkeypatch, capsys):
    """A zero-coin deposit whose handler fails still returns code 0: the txid
    proves nothing, only the provider record does."""
    import swapsack.cli as cli

    monkeypatch.setattr(cli.time, "sleep", lambda s: None)
    client = _SequencedPoolClient([_pool_position(10**12)])
    _wire_native(monkeypatch, client=client)
    args = build_parser().parse_args(["cacao-pool-withdraw", "--confirm", "--yes"])
    assert cli.cmd_pool_withdraw(args) == 1
    err = capsys.readouterr().err
    assert "units unchanged" in err and "fee" in err


def test_bps_out_of_range_is_refused_before_the_keystore(monkeypatch):
    import swapsack.cli as cli

    monkeypatch.setattr(
        cli, "_load_mnemonic", lambda args: pytest.fail("keystore opened")
    )
    for command in ("cacao-pool-withdraw", "rune-pool-withdraw", "withdraw-liquidity"):
        extra = ["--asset", "BTC"] if command == "withdraw-liquidity" else []
        for bps in ("0", "10001"):
            with pytest.raises(SystemExit):
                build_parser().parse_args([command, *extra, "--bps", bps])


def test_add_liquidity_protocol_only_reports_an_unknown_pool(monkeypatch, capsys):
    import niquests

    import swapsack.cli as cli

    class NoPool(_FakeMayaClient):
        def liquidity_provider(self, pool, address):
            return None

        def pool(self, asset):
            raise niquests.exceptions.HTTPError("404 Client Error")

    maya = _wire_native(monkeypatch, client=NoPool())
    args = build_parser().parse_args(
        [
            "add-liquidity",
            "--asset",
            "BTC",
            "--amount",
            "1",
            "--protocol-only",
            "--backend",
            "maya",
        ]
    )
    assert cli.cmd_add_liquidity(args) == 1
    assert "ABORTED" in capsys.readouterr().err
    assert maya.deposits == []


def test_add_liquidity_protocol_only_says_it_joins_a_symmetric_position(
    monkeypatch, capsys
):
    import swapsack.cli as cli

    class WithSymmetric(_FakeMayaClient):
        def liquidity_provider(self, pool, address):
            return _symmetric_position(pool)

    _wire_native(monkeypatch, client=WithSymmetric())
    args = build_parser().parse_args(
        [
            "add-liquidity",
            "--asset",
            "BTC",
            "--amount",
            "1",
            "--protocol-only",
            "--backend",
            "maya",
        ]
    )
    assert cli.cmd_add_liquidity(args) == 0
    out = capsys.readouterr().out
    assert f"joins your symmetric BTC.BTC position (asset side {EVM_ADDRESS})" in out
    assert "withdraws entirely as" not in out


def test_confirm_prompt_does_not_call_everything_a_swap(monkeypatch, capsys):
    import swapsack.cli as cli

    asked = []
    monkeypatch.setattr("builtins.input", lambda prompt: asked.append(prompt) or "no")
    _wire_native(monkeypatch)
    args = build_parser().parse_args(["cacao-pool-add", "--amount", "1", "--confirm"])
    assert cli.cmd_pool_add(args) == 0
    assert asked and "transaction shown above" in asked[0]


# --- withdrawing a single-sided UTXO position: the trigger's sender ---------
# Maya and THORChain match a withdraw to the address that SENT the trigger.
# Coin selection used to take whatever UTXO the wallet had, so a position held
# by an address that had since been emptied (the coins moved on as change to
# another address) got triggers from an address with no position — each one
# a lost dust deposit, and the CLI could not tell.

HOLDER = "bc1qholder"
OTHER = "bc1qother"


def _btc_position(address=HOLDER, units=4000000000000):
    from swapsack.thorchain import parse_liquidity_provider

    return parse_liquidity_provider(
        {
            "asset": "BTC.BTC",
            "asset_address": address,
            "units": str(units),
            "asset_redeem_value": "150000",
            "cacao_redeem_value": "9000000000000",
        }
    )


def _wire_utxo_withdraw(
    monkeypatch,
    *,
    balances,
    holder=HOLDER,
    memo="-:BTC.BTC:10000",
    amount=None,
    lookup_error=None,
    lookup_error_for=None,
    inbound_error=None,
    prepare_error=None,
    address=None,
    built=False,
    sweep=False,
    receive_address_only=False,
):
    """Run `_liquidity_utxo` against fakes; return what it reached.

    ``balances`` maps each used address to the sats it holds (0 = used, empty).
    ``holder`` is one address, or a dict of each holder's pool units;
    ``address`` is ``--address``. ``built`` lets the build succeed, to reach
    the summary; otherwise it stops there.
    """
    holders = {holder: 4000000000000} if isinstance(holder, str) else holder
    import swapsack.cli as cli
    from swapsack.chains.coins import Utxo

    seen = {"prepared": [], "queried": []}

    class FakeBtc:
        chain = "BTC"
        asset = "BTC.BTC"
        account = "m/84'/0'/0'"
        change_path = "m/84'/0'/0'/1/0"
        amount_step = 1
        lp_receive_address_only = receive_address_only

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def derive_address(self, mnemonic, path=None):
            return "bc1qchange"

        def address_info(self, address):
            return None  # unused: scan_account is stubbed

        def display_address(self, address):
            return address

        def fetch_utxos(self, address, *, include_unconfirmed=False):
            value = balances[address]
            return [Utxo(txid="aa" * 32, vout=0, value=value, address=address)]

        def fetch_fee_rate(self, target_blocks=2):
            return 5.0

        def sweep_send_amount(self, total, n_inputs, fee_rate, memo_len=0, extra_fee=0):
            return total - 800, 800

    class FakeClient:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def inbound_addresses(self):
            if inbound_error is not None:
                raise inbound_error
            return {"BTC": SimpleNamespace(dust_threshold=10_000)}

        def liquidity_provider(self, pool, address):
            seen["queried"].append((pool, address))
            if lookup_error is not None:
                raise lookup_error
            if address in (lookup_error_for or {}):
                raise lookup_error_for[address]
            if address not in holders:
                return None
            return _btc_position(address, holders[address])

    def fake_scan(*, derive_address, probe, account):
        return [
            (f"m/84'/0'/0'/0/{i}", address, SimpleNamespace(confirmed=value, pending=0))
            for i, (address, value) in enumerate(balances.items())
        ]

    def fake_prepare(**kwargs):
        seen["prepared"].append(kwargs)
        if prepare_error is not None:
            raise prepare_error
        if not built:
            raise cli.SwapAborted("stop here")
        return SimpleNamespace(
            plan=SimpleNamespace(amount=10_001, inbound_address="bc1qvault"),
            built=SimpleNamespace(fee=800),
        )

    monkeypatch.setattr(cli, "_confirm_and_execute", lambda *a: 0)
    monkeypatch.setattr(cli, "_fee_note", lambda prepared: "")
    monkeypatch.setattr("swapsack.chains.scan.scan_account", fake_scan)
    monkeypatch.setattr(cli, "_liquidity_client", lambda args: FakeClient())
    monkeypatch.setattr("swapsack.swap.prepare_liquidity", fake_prepare)
    if memo.startswith("-"):
        argv = ["withdraw-liquidity", "--bps", memo.split(":")[2]]
    else:
        argv = ["add-liquidity", "--amount", "max" if sweep else "0.001"]
    argv += ["--asset", "BTC", "--backend", "maya"]
    argv += ["--no-price-check"]
    if address is not None:
        argv += ["--address", address]
    args = build_parser().parse_args(argv)
    rc = cli._liquidity_utxo(
        args,
        lambda args, passphrase="": FakeBtc(),
        memo=memo,
        amount=amount,
        sweep=sweep,
        credentials=(MNEMONIC, ""),
    )
    return rc, seen


def test_withdraw_utxo_spends_only_from_the_address_holding_the_position(
    monkeypatch,
):
    rc, seen = _wire_utxo_withdraw(
        monkeypatch, balances={OTHER: 2_000_000, HOLDER: 50_000}
    )
    assert rc == 1  # fake_prepare's stop
    (kwargs,) = seen["prepared"]
    assert {u.address for u in kwargs["scanned_utxos"]} == {HOLDER}


def test_withdraw_utxo_refuses_when_the_holder_is_empty(monkeypatch, capsys):
    # The live case: the position's address was emptied and the wallet's coins
    # sat on another address. Sending from there cannot withdraw anything.
    rc, seen = _wire_utxo_withdraw(monkeypatch, balances={OTHER: 2_000_000, HOLDER: 0})
    assert rc == 1
    assert seen["prepared"] == []
    err = capsys.readouterr().err
    assert HOLDER in err
    # Fee-aware: the trigger (10001), its fee with margin (2 x 800) and a
    # change floor of one more trigger, so following the hint works.
    assert f"swapsack send --asset BTC --amount 0.00021602 {HOLDER}" in err


def test_withdraw_utxo_refuses_when_no_used_address_holds_a_position(
    monkeypatch, capsys
):
    rc, seen = _wire_utxo_withdraw(
        monkeypatch, balances={OTHER: 2_000_000}, holder="bc1qnobody"
    )
    assert rc == 1
    assert seen["prepared"] == []
    assert "no BTC.BTC position" in capsys.readouterr().err


def test_withdraw_utxo_refuses_positions_on_two_addresses(monkeypatch, capsys):
    rc, seen = _wire_utxo_withdraw(
        monkeypatch,
        balances={OTHER: 2_000_000, HOLDER: 50_000},
        holder={OTHER: 1_000, HOLDER: 3_000},
    )
    assert rc == 1
    assert seen["prepared"] == []
    err = capsys.readouterr().err
    assert OTHER in err and HOLDER in err
    assert "--address" in err  # the way out
    # Which is which: nothing else in the CLI shows sizes by address.
    assert f"{OTHER}: 25.0%" in err and f"{HOLDER}: 75.0%" in err


def test_withdraw_utxo_summary_names_the_position(monkeypatch, capsys):
    """The memo is the same for every position in the pool, so the summary the
    user confirms must say whose position goes, and how much of it."""
    rc, _ = _wire_utxo_withdraw(
        monkeypatch,
        balances={OTHER: 2_000_000, HOLDER: 50_000},
        holder={OTHER: 1_000, HOLDER: 3_000},
        memo="-:BTC.BTC:1000",
        address=HOLDER,
        built=True,
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert f"withdraw: 10.00% of the BTC.BTC position held by {HOLDER}" in out
    # The withdraw line names only the position that goes; the other one is
    # on a line of its own, so the user knows it stays (and where).
    (withdraw_line,) = [line for line in out.splitlines() if "withdraw:" in line]
    assert OTHER not in withdraw_line
    assert f"untouched: 1 more BTC.BTC position: {OTHER} (25.0% of your units)" in out


def test_withdraw_utxo_summary_has_no_untouched_line_for_a_single_position(
    monkeypatch, capsys
):
    rc, _ = _wire_utxo_withdraw(
        monkeypatch,
        balances={OTHER: 2_000_000, HOLDER: 50_000},
        memo="-:BTC.BTC:1000",
        address=HOLDER,
        built=True,
    )
    assert rc == 0
    assert "untouched:" not in capsys.readouterr().out


def test_withdraw_utxo_summary_says_when_other_addresses_could_not_be_checked(
    monkeypatch, capsys
):
    """Looking up the other addresses is only for the summary: a failure there
    must not block the withdraw the user asked for, but must not pass for
    "no other positions" either."""
    import niquests

    rc, _ = _wire_utxo_withdraw(
        monkeypatch,
        balances={OTHER: 2_000_000, HOLDER: 50_000},
        holder={OTHER: 1_000, HOLDER: 3_000},
        memo="-:BTC.BTC:1000",
        address=HOLDER,
        built=True,
        lookup_error_for={OTHER: niquests.exceptions.ConnectionError("down")},
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "untouched: could not check your other BTC addresses" in out


def test_withdraw_utxo_summary_lists_found_positions_when_one_lookup_fails(
    monkeypatch, capsys
):
    """One other address failing must not hide a position another reported."""
    import niquests

    rc, _ = _wire_utxo_withdraw(
        monkeypatch,
        balances={OTHER: 2_000_000, HOLDER: 50_000, "bc1qthird": 10_000},
        holder={OTHER: 1_000, HOLDER: 3_000},
        memo="-:BTC.BTC:1000",
        address=HOLDER,
        built=True,
        lookup_error_for={"bc1qthird": niquests.exceptions.ConnectionError("down")},
    )
    assert rc == 0
    (line,) = [x for x in capsys.readouterr().out.splitlines() if "untouched:" in x]
    assert f"1 more BTC.BTC position: {OTHER} (25.0% of your units)" in line
    assert "could not check" in line


def test_add_liquidity_utxo_summary_claims_no_withdraw(monkeypatch, capsys):
    rc, _ = _wire_utxo_withdraw(
        monkeypatch,
        balances={HOLDER: 500_000},
        memo="+:BTC.BTC",
        amount=100_000,
        built=True,
    )
    assert rc == 0
    assert "withdraw:" not in capsys.readouterr().out


def test_withdraw_utxo_address_picks_between_two_positions(monkeypatch):
    rc, seen = _wire_utxo_withdraw(
        monkeypatch,
        balances={OTHER: 2_000_000, HOLDER: 50_000},
        holder={OTHER: 1_000, HOLDER: 3_000},
        address=HOLDER,
    )
    assert rc == 1  # fake_prepare's stop
    (kwargs,) = seen["prepared"]
    assert {u.address for u in kwargs["scanned_utxos"]} == {HOLDER}
    # Every used address is asked, so the summary can say what stays.
    assert sorted(seen["queried"]) == [("BTC.BTC", HOLDER), ("BTC.BTC", OTHER)]


def test_withdraw_utxo_address_that_is_empty_is_not_swapped_for_another(
    monkeypatch, capsys
):
    rc, seen = _wire_utxo_withdraw(
        monkeypatch,
        balances={OTHER: 2_000_000, HOLDER: 0},
        holder={OTHER: 1_000, HOLDER: 3_000},
        address=HOLDER,
    )
    assert rc == 1
    assert seen["prepared"] == []
    assert f"swapsack send --asset BTC --amount 0.00021602 {HOLDER}" in (
        capsys.readouterr().err
    )


def test_withdraw_utxo_refuses_an_address_not_in_the_wallet(monkeypatch, capsys):
    rc, seen = _wire_utxo_withdraw(
        monkeypatch, balances={HOLDER: 50_000}, address="bc1qstranger"
    )
    assert rc == 1
    assert seen["prepared"] == [] and seen["queried"] == []
    err = capsys.readouterr().err
    assert "bc1qstranger" in err and "not one of" in err


def test_withdraw_utxo_refuses_an_address_without_a_position(monkeypatch, capsys):
    rc, seen = _wire_utxo_withdraw(
        monkeypatch, balances={OTHER: 2_000_000, HOLDER: 50_000}, address=OTHER
    )
    assert rc == 1
    assert seen["prepared"] == []
    assert f"no BTC.BTC position on maya under {OTHER}" in capsys.readouterr().err


def test_withdraw_utxo_empty_address_names_the_positions_elsewhere(monkeypatch, capsys):
    rc, seen = _wire_utxo_withdraw(
        monkeypatch, balances={OTHER: 2_000_000, HOLDER: 50_000}, address=OTHER
    )
    assert rc == 1
    err = capsys.readouterr().err
    assert f"no BTC.BTC position on maya under {OTHER}" in err
    assert f"1 more BTC.BTC position: {HOLDER}" in err


def test_withdraw_utxo_refuses_when_the_lookup_of_address_itself_fails(
    monkeypatch, capsys
):
    import niquests

    rc, seen = _wire_utxo_withdraw(
        monkeypatch,
        balances={OTHER: 2_000_000, HOLDER: 50_000},
        address=HOLDER,
        lookup_error_for={HOLDER: niquests.exceptions.ConnectionError("down")},
    )
    assert rc == 1
    assert seen["prepared"] == []
    assert "LP lookup failed" in capsys.readouterr().err


def test_withdraw_utxo_refuses_when_the_lp_lookup_fails(monkeypatch, capsys):
    import niquests

    rc, seen = _wire_utxo_withdraw(
        monkeypatch,
        balances={HOLDER: 50_000},
        lookup_error=niquests.exceptions.ConnectionError("down"),
    )
    assert rc == 1
    assert seen["prepared"] == []
    assert "LP lookup failed" in capsys.readouterr().err


def test_withdraw_utxo_hint_survives_an_inbound_lookup_failure(monkeypatch, capsys):
    import niquests

    rc, seen = _wire_utxo_withdraw(
        monkeypatch,
        balances={OTHER: 2_000_000, HOLDER: 0},
        inbound_error=niquests.exceptions.ConnectionError("down"),
    )
    assert rc == 1  # ABORTED, not a traceback
    assert seen["prepared"] == []
    err = capsys.readouterr().err
    assert HOLDER in err
    assert "lookup failed" in err


# --- a UTXO liquidity add stays on one address ------------------------------
# The position belongs to the address of the deposit's first input, and only a
# withdraw sent from there reaches it: spending several addresses left it on
# whichever came first, and sending the change elsewhere left that one empty.


def _wire_utxo_add(monkeypatch, **kwargs):
    kwargs = {"memo": "+:BTC.BTC", "amount": 100_000, **kwargs}
    return _wire_utxo_withdraw(monkeypatch, **kwargs)


def test_add_liquidity_utxo_spends_one_address_and_returns_change_there(monkeypatch):
    _, seen = _wire_utxo_add(monkeypatch, balances={HOLDER: 50_000, OTHER: 2_000_000})
    (kwargs,) = seen["prepared"]
    assert {u.address for u in kwargs["scanned_utxos"]} == {OTHER}  # the richest
    assert kwargs["change_address"] == OTHER
    assert seen["queried"] == []  # finding existing positions is not its job


def test_add_liquidity_utxo_address_picks_the_source(monkeypatch):
    _, seen = _wire_utxo_add(
        monkeypatch, balances={HOLDER: 500_000, OTHER: 2_000_000}, address=HOLDER
    )
    (kwargs,) = seen["prepared"]
    assert {u.address for u in kwargs["scanned_utxos"]} == {HOLDER}
    assert kwargs["change_address"] == HOLDER


@pytest.mark.parametrize(
    ("address", "problem"),
    [("bc1qstranger", "not one of"), (HOLDER, "no spendable BTC")],
)
def test_add_liquidity_utxo_refuses_a_useless_address(
    monkeypatch, capsys, address, problem
):
    rc, seen = _wire_utxo_add(
        monkeypatch, balances={HOLDER: 0, OTHER: 2_000_000}, address=address
    )
    assert rc == 1
    assert seen["prepared"] == []
    err = capsys.readouterr().err
    assert address in err and problem in err


def test_add_liquidity_utxo_max_refuses_to_leave_other_addresses_out(
    monkeypatch, capsys
):
    rc, seen = _wire_utxo_add(
        monkeypatch,
        balances={HOLDER: 50_000, OTHER: 2_000_000},
        amount=None,
        sweep=True,
    )
    assert rc == 1
    assert seen["prepared"] == []
    err = capsys.readouterr().err
    assert OTHER in err and "--address" in err


def test_add_liquidity_utxo_max_with_address_takes_all_of_that_address(monkeypatch):
    _, seen = _wire_utxo_add(
        monkeypatch,
        balances={HOLDER: 50_000, OTHER: 2_000_000},
        amount=None,
        sweep=True,
        address=HOLDER,
    )
    (kwargs,) = seen["prepared"]
    assert kwargs["amount"] == 50_000 - 800
    assert {u.address for u in kwargs["scanned_utxos"]} == {HOLDER}


def test_add_liquidity_utxo_says_when_the_rest_is_on_other_addresses(
    monkeypatch, capsys
):
    from swapsack.chains.coins import InsufficientFunds

    rc, _ = _wire_utxo_add(
        monkeypatch,
        balances={HOLDER: 90_000, OTHER: 80_000},
        prepare_error=InsufficientFunds("need more"),
    )
    assert rc == 1
    err = capsys.readouterr().err
    assert "need more" in err
    assert f"only from {HOLDER}" in err and "0.00080000 BTC" in err


def test_add_liquidity_utxo_names_the_address_that_will_hold_the_position(
    monkeypatch, capsys
):
    rc, _ = _wire_utxo_add(monkeypatch, balances={HOLDER: 500_000}, built=True)
    assert rc == 0
    assert f"position will be held by {HOLDER}" in capsys.readouterr().out


def test_add_liquidity_leaves_the_choice_to_an_adapter_with_a_fixed_address(
    monkeypatch, capsys
):
    # ADA: its adapter spends the receive address only, whatever is richest.
    balances = {HOLDER: 500_000, OTHER: 2_000_000}
    _, seen = _wire_utxo_add(monkeypatch, balances=balances, receive_address_only=True)
    (kwargs,) = seen["prepared"]
    assert {u.address for u in kwargs["scanned_utxos"]} == {HOLDER, OTHER}
    rc, seen = _wire_utxo_add(
        monkeypatch, balances=balances, receive_address_only=True, address=OTHER
    )
    assert rc == 1 and seen["prepared"] == []
    assert "--address" in capsys.readouterr().err


@pytest.mark.parametrize(
    "extra",
    [["--asset", "ETH"], ["--asset", "BTC", "--protocol-only"]],
)
def test_add_liquidity_address_is_refused_where_it_means_nothing(
    monkeypatch, capsys, extra
):
    monkeypatch.setattr(cli, "_load_mnemonic", lambda args: pytest.fail("asked"))
    args = build_parser().parse_args(
        ["add-liquidity", "--amount", "1", "--backend", "maya"]
        + ["--address", HOLDER, *extra]
    )
    assert cli.cmd_add_liquidity(args) == 2
    assert "--address" in capsys.readouterr().err


def test_withdraw_utxo_returns_change_to_the_holder(monkeypatch):
    # A partial withdraw leaves a position there, and the next trigger must
    # come from the same address.
    _, seen = _wire_utxo_withdraw(
        monkeypatch,
        balances={OTHER: 2_000_000, HOLDER: 50_000},
        memo="-:BTC.BTC:5000",
    )
    (kwargs,) = seen["prepared"]
    assert kwargs["change_address"] == HOLDER


def test_withdraw_utxo_with_too_little_suggests_funding_the_holder(monkeypatch, capsys):
    from swapsack.chains.coins import InsufficientFunds

    rc, _ = _wire_utxo_withdraw(
        monkeypatch,
        balances={OTHER: 2_000_000, HOLDER: 8_000},
        prepare_error=InsufficientFunds("have 8000"),
    )
    assert rc == 1
    err = capsys.readouterr().err
    assert "have 8000" in err
    assert f"swapsack send --asset BTC --amount 0.00021602 {HOLDER}" in err


def test_add_liquidity_address_is_refused_for_ada_before_the_passphrase(
    monkeypatch, capsys
):
    from swapsack.chains.cardano import AdaAdapter

    monkeypatch.setattr(cli, "_load_mnemonic", lambda args: pytest.fail("asked"))
    address = AdaAdapter().derive_address(MNEMONIC)
    for asset in ("ADA", "ETH"):
        args = build_parser().parse_args(
            ["add-liquidity", "--amount", "10", "--backend", "maya"]
            + ["--asset", asset, "--address", address]
        )
        assert cli.cmd_add_liquidity(args) == 2
        assert "applies to BTC, DASH, ZEC, not" in capsys.readouterr().err


def test_symmetric_add_whose_protocol_leg_failed_in_its_block(monkeypatch, capsys):
    """The protocol leg is on-chain but failed, fee charged; the asset leg was
    never sent. Neither "nothing was sent" nor a partial add."""
    import swapsack.swap as swap
    from swapsack.swap import TxFailed

    def fail(*a, **kw):
        raise TxFailed("MAYA", "AB" * 32, 99, "paused LP actions")

    monkeypatch.setattr(swap, "execute_symmetric_liquidity", fail)
    prepared = SimpleNamespace(problems=[])
    args = SimpleNamespace(confirm=True, yes=True)
    assert cli._confirm_and_execute_symmetric(prepared, None, None, args) == 1
    err = capsys.readouterr().err
    assert "asset leg not sent" in err and "fee was charged" in err
    assert "nothing was sent" not in err and "PARTIAL" not in err


def test_a_cacao_fee_is_priced_through_maya_pools(monkeypatch):
    import swapsack.cli as cli

    cli._eur_price.cache_clear()
    _patch_maya_pools(monkeypatch)
    # Deepest priced pool is ZEC: 1 CACAO = 0.0001 ZEC; ZEC at €900 -> €0.09.
    monkeypatch.setattr(_FakeFeed, "prices", {"zcash": {"eur": 900.0}})
    assert cli._eur_suffix(100.0, "CACAO", price_check=True) == " (~€9.00)"
    cli._eur_price.cache_clear()


def test_the_balance_sheet_values_cacao_through_maya_pools(monkeypatch):
    import swapsack.cli as cli
    from swapsack.report import Row

    _patch_maya_pools(monkeypatch)
    monkeypatch.setattr(
        _FakeFeed, "prices", {"bitcoin": {"eur": 50_000.0}, "zcash": {"eur": 900.0}}
    )
    args = build_parser().parse_args(["balance"])
    _unit, prices = cli._sheet_prices(
        args,
        [
            Row(label="BTC", amount=1.0, asset="BTC"),
            Row(label="CACAO", amount=1.0, asset="CACAO"),
        ],
    )
    # No swap pool to avoid, so the deepest pool (BTC.BTC) is the yardstick:
    # 10 BTC / 20_000_000 CACAO * €50_000 = €0.025.
    assert prices == {"BTC": 50_000.0, "CACAO": pytest.approx(0.025)}


def test_no_price_check_asks_maya_for_no_pools_either(monkeypatch):
    import swapsack.cli as cli
    from swapsack.report import Row

    seen = _patch_maya_pools(monkeypatch)
    args = build_parser().parse_args(["balance", "--no-price-check"])
    assert cli._sheet_prices(args, [Row(label="CACAO", amount=1.0, asset="CACAO")]) == (
        None,
        {},
    )
    assert seen == []


def test_resolve_destination_pays_the_canonical_form():
    # An uppercase bech32 (as read from a QR code) is accepted, and the swap
    # memo carries the lowercase form.
    from swapsack.cli import _resolve_destination

    args = build_parser().parse_args(
        [
            "swap",
            "--to",
            "LTC",
            "--amount",
            "0.01",
            "--dest",
            "LTC1QJMXNZ78NMC8NQ77WUXH25N2ES7RZM5C2RKK4WH",
        ]
    )
    assert (
        _resolve_destination(args, mnemonic=None)
        == "ltc1qjmxnz78nmc8nq77wuxh25n2es7rzm5c2rkk4wh"
    )


# --- `balance --lp-yield` -----------------------------------------------------


def test_report_liquidity_hands_over_the_positions_it_found(capsys):
    """The LP report needs the position itself, not its sheet row."""
    import swapsack.cli as cli

    client = _FakeLpClient({PROTOCOL_ADDRESS: SYMMETRIC_BY_PROTOCOL_ADDRESS})
    found: list = []
    cli._report_liquidity(
        [_FakeLpBackend("maya", client)],
        USDC_POOL,
        (EVM_ADDRESS,),
        {"maya": PROTOCOL_ADDRESS},
        [],
        found=found,
    )
    ((network, position, ratio),) = found
    assert network == "maya"
    assert position.protocol_address == PROTOCOL_ADDRESS
    assert ratio == _FakePool.asset_per_protocol


def test_report_liquidity_tells_which_addresses_it_probed(capsys):
    """A fully withdrawn position answers no node probe, so `--lp-yield`
    searches Midgard under the same addresses for one."""
    import swapsack.cli as cli

    probed: dict = {}
    cli._report_liquidity(
        [_FakeLpBackend("maya", _FakeLpClient({}))],
        USDC_POOL,
        (EVM_ADDRESS,),
        {"maya": PROTOCOL_ADDRESS},
        [],
        probed=probed,
    )
    assert probed == {"maya": {EVM_ADDRESS: None, PROTOCOL_ADDRESS: None}}


def test_balance_offers_lp_yield():
    args = build_parser().parse_args(["balance", "--lp-yield"])
    assert args.lp_yield
    assert not build_parser().parse_args(["balance"]).lp_yield


class _FakeMidgard:
    def __init__(self, history, depths):
        self.history = history
        self.depths = depths
        self.asked: list = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def lp_actions(self, address, pool=None):
        self.asked.append(("actions", address, pool))
        return self.history

    def depth_history(self, pool, since, until=None):
        self.asked.append(("depths", pool, since))
        return self.depths


def _lp_fixture():
    from datetime import UTC, datetime

    from swapsack.midgard import Coin, DepthInterval, LpAction, LpHistory, LpLeg
    from swapsack.thorchain import parse_liquidity_provider

    position = parse_liquidity_provider(SYMMETRIC_BY_PROTOCOL_ADDRESS)
    add = LpAction(
        kind="add",
        status="success",
        pool=USDC_POOL,
        height=1,
        date=datetime(2026, 12, 1, 12, tzinfo=UTC),
        units=position.units,
        memo="",
        inbound=(
            LpLeg(PROTOCOL_ADDRESS, "AA" * 32, (Coin("MAYA.CACAO", 1770000000000),)),
            LpLeg(EVM_ADDRESS.lower(), "BB" * 32, (Coin(USDC_POOL, 2000000000),)),
        ),
        outbound=(),
    )
    depth = DepthInterval(
        start=datetime(2026, 12, 1, tzinfo=UTC),
        end=datetime(2026, 12, 2, tzinfo=UTC),
        asset_depth=12307228398328,
        protocol_depth=15843294717816223,
        pool_units=11192996888185660,
    )
    return position, LpHistory(PROTOCOL_ADDRESS, (add,)), [depth]


def test_lp_yield_asks_midgard_for_the_positions_own_key(monkeypatch):
    import swapsack.cli as cli
    import swapsack.midgard as midgard

    position, history, depths = _lp_fixture()
    fake = _FakeMidgard(history, depths)
    networks = []
    monkeypatch.setattr(
        midgard, "midgard_client", lambda n, **kw: networks.append(n) or fake
    )
    lines = cli._lp_yield_lines([("maya", position, 0.113)], None, {})
    assert networks == ["maya"]
    assert fake.asked[0] == ("actions", PROTOCOL_ADDRESS, USDC_POOL)
    assert fake.asked[1][:2] == ("depths", USDC_POOL)
    text = "\n".join(lines)
    assert "+LP maya ETH.USDC" in text
    assert "add" in text and "fee yield" in text
    # No unit: the price check is off, so nothing priced and no P/L line.
    assert "P/L" not in text


def test_lp_yield_prices_the_flows_in_the_unit(monkeypatch, tmp_path):
    from datetime import UTC, datetime

    import swapsack.cli as cli
    import swapsack.midgard as midgard
    import swapsack.pricefeed as pricefeed

    position, history, depths = _lp_fixture()
    monkeypatch.setattr(
        midgard, "midgard_client", lambda n, **kw: _FakeMidgard(history, depths)
    )
    asked = []

    class FakeFeed:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def history(self, coin_id, vs, since, until=None, **kw):
            asked.append((coin_id, vs))
            return [
                (datetime(2026, 12, 1, 11, 30, tzinfo=UTC), 0.9),
                (datetime(2026, 12, 1, 12, 30, tzinfo=UTC), 0.9),
            ]

    monkeypatch.setattr(pricefeed, "PriceFeed", FakeFeed)
    from swapsack.pricecache import PriceCache

    cache = PriceCache(tmp_path / "prices.jsonl")
    kw = {
        "snapshots": str(tmp_path / "balance*"),
        "cache": cache,
        "max_requests": 3,
    }
    lines = cli._lp_yield_lines(
        [("maya", position, 0.113)], cli_unit(), {"USDC-ETH": 0.95}, **kw
    )
    assert asked == [("usd-coin", "eur")]
    text = "\n".join(lines)
    assert "P/L" in text and "n/a" not in text.split("P/L")[1].splitlines()[0]
    # Fetched once, kept: the second report makes no request at all.
    assert cache.points("usd-coin", "eur")
    asked.clear()
    cli._lp_yield_lines(
        [("maya", position, 0.113)], cli_unit(), {"USDC-ETH": 0.95}, **kw
    )
    assert asked == []


def test_lp_yield_survives_an_unwritable_price_cache(monkeypatch, tmp_path, capsys):
    from datetime import UTC, datetime

    import swapsack.cli as cli
    import swapsack.midgard as midgard
    import swapsack.pricefeed as pricefeed
    from swapsack.pricecache import PriceCache

    position, history, depths = _lp_fixture()
    monkeypatch.setattr(
        midgard, "midgard_client", lambda n, **kw: _FakeMidgard(history, depths)
    )
    monkeypatch.setattr(
        pricefeed.PriceFeed,
        "history",
        lambda *a, **kw: [(datetime(2026, 12, 1, 12, tzinfo=UTC), 0.9)],
        raising=False,  # the suite's stand-in feed has no history
    )
    (tmp_path / "file").write_text("")
    lines = cli._lp_yield_lines(
        [("maya", position, 0.113)],
        cli_unit(),
        {"USDC-ETH": 0.95},
        snapshots=str(tmp_path / "balance*"),
        cache=PriceCache(tmp_path / "file" / "prices.jsonl"),
    )
    assert "P/L" in "\n".join(lines)
    assert "could not be saved" in capsys.readouterr().err


def test_lp_yield_prices_from_a_saved_balance_sheet_first(monkeypatch, tmp_path):
    """A sheet the user saved near the deposit is a price sample already."""
    import swapsack.cli as cli
    import swapsack.midgard as midgard
    import swapsack.pricefeed as pricefeed
    from swapsack.pricecache import PriceCache

    position, history, depths = _lp_fixture()
    monkeypatch.setattr(
        midgard, "midgard_client", lambda n, **kw: _FakeMidgard(history, depths)
    )

    class NoFeed:
        def __init__(self, *a, **kw):
            raise AssertionError("no request may be made")

    monkeypatch.setattr(pricefeed, "PriceFeed", NoFeed)
    from datetime import UTC, datetime

    taken = datetime(2026, 12, 1, 12, tzinfo=UTC).astimezone()
    name = taken.strftime("balance.%Y-%m-%dT%H%M")
    (tmp_path / name).write_text("USDC-ETH                     20.00000000    €18.00\n")
    lines = cli._lp_yield_lines(
        [("maya", position, 0.113)],
        cli_unit(),
        {"USDC-ETH": 0.95},
        snapshots=str(tmp_path / "balance*"),
        cache=PriceCache(tmp_path / "prices.jsonl"),
        max_requests=3,
    )
    assert "€" in "\n".join(lines).split("since")[1].splitlines()[1]


def test_lp_yield_stops_at_the_request_limit(monkeypatch, tmp_path):
    import swapsack.cli as cli
    import swapsack.midgard as midgard
    from swapsack.pricecache import PriceCache

    position, history, depths = _lp_fixture()
    monkeypatch.setattr(
        midgard, "midgard_client", lambda n, **kw: _FakeMidgard(history, depths)
    )
    lines = cli._lp_yield_lines(
        [("maya", position, 0.113)],
        cli_unit(),
        {"USDC-ETH": 0.95},
        snapshots=str(tmp_path / "balance*"),
        cache=PriceCache(tmp_path / "prices.jsonl"),
        max_requests=0,
    )
    assert any("limit (0)" in line for line in lines)


def test_balance_takes_a_price_request_limit():
    args = build_parser().parse_args(
        ["balance", "--lp-yield", "--max-price-requests", "2"]
    )
    assert args.max_price_requests == 2


def test_lp_yield_survives_a_dead_midgard(monkeypatch, capsys):
    import niquests

    import swapsack.cli as cli
    import swapsack.midgard as midgard

    position, _, _ = _lp_fixture()

    class Dead(_FakeMidgard):
        def lp_actions(self, address, pool=None):
            raise niquests.exceptions.ConnectionError("down")

    monkeypatch.setattr(midgard, "midgard_client", lambda n, **kw: Dead(None, []))
    lines = cli._lp_yield_lines([("maya", position, 0.113)], None, {})
    assert any("unavailable" in line for line in lines)


class _WalkingMidgard(_FakeMidgard):
    """Answers a whole-history walk (no ``pool``) with ``walk[address]``."""

    def __init__(self, history, depths, walk):
        super().__init__(history, depths)
        self.walk = walk

    def lp_actions(self, address, pool=None):
        if pool is not None:
            return super().lp_actions(address, pool)
        from swapsack.midgard import LpHistory

        self.asked.append(("walk", address))
        return self.walk.get(address, LpHistory(address, ()))

    def depth_history(self, pool, since, until=None):
        self.asked.append(("depths", pool, since, until))
        return self.depths


def _closed_fixture():
    """A recorded Maya ARB.ETH add and its full withdraw (test_midgard.py)."""
    from swapsack.midgard import LpHistory, parse_lp_actions
    from test_midgard import ASSET_ADDR, MAYA_ADD, MAYA_WITHDRAW, MEMBER

    newest_first, _ = parse_lp_actions(
        {"actions": [MAYA_WITHDRAW, MAYA_ADD], "meta": {}}
    )
    actions = tuple(reversed(newest_first))
    return (
        MEMBER,
        ASSET_ADDR,
        {
            MEMBER: LpHistory(MEMBER, actions),
            ASSET_ADDR: LpHistory(ASSET_ADDR, actions),
        },
    )


def test_lp_yield_reports_a_fully_withdrawn_position(monkeypatch):
    import swapsack.cli as cli
    import swapsack.midgard as midgard

    member, asset_addr, walk = _closed_fixture()
    fake = _WalkingMidgard(None, [], walk)
    monkeypatch.setattr(midgard, "midgard_client", lambda n, **kw: fake)
    lines = cli._lp_yield_lines(
        [], None, {}, probed={"maya": {asset_addr: None, member: None}}
    )
    text = "\n".join(lines)
    # One block, though both of its addresses' walks list it.
    assert text.count("+LP maya ARB.ETH") == 1
    assert "closed" in text and "withdraw" in text
    assert ("walk", member) in fake.asked and ("walk", asset_addr) in fake.asked
    # The pool's depths are asked for the held span only, not up to now.
    (depths,) = [a for a in fake.asked if a[0] == "depths"]
    assert depths[1] == "ARB.ETH" and depths[3] is not None


def test_lp_yield_does_not_report_an_open_positions_pool_as_closed(monkeypatch):
    """The open position's walk lists its actions too; it is reported once,
    as the open position it is."""
    import swapsack.cli as cli
    import swapsack.midgard as midgard
    from swapsack.midgard import LpHistory

    position, history, depths = _lp_fixture()
    walk = {PROTOCOL_ADDRESS: LpHistory(PROTOCOL_ADDRESS, history.actions)}
    fake = _WalkingMidgard(history, depths, walk)
    monkeypatch.setattr(midgard, "midgard_client", lambda n, **kw: fake)
    lines = cli._lp_yield_lines(
        [("maya", position, 0.113)],
        None,
        {},
        probed={"maya": {PROTOCOL_ADDRESS: None}},
    )
    text = "\n".join(lines)
    assert text.count("+LP maya") == 1
    assert "closed" not in text


def test_lp_yield_reports_a_withdrawn_asset_only_position_beside_an_open_pair(
    monkeypatch,
):
    """One asset address can key a position of its own and be half of a
    symmetric one in the same pool: withdrawing the first closes it, and the
    open one's block carries none of its flows."""
    import dataclasses
    from datetime import timedelta

    import swapsack.cli as cli
    import swapsack.midgard as midgard
    from swapsack.midgard import Coin, LpHistory, LpLeg

    position, history, depths = _lp_fixture()
    (paired,) = history.actions
    leg = LpLeg(EVM_ADDRESS.lower(), "CC" * 32, (Coin(USDC_POOL, 700000000),))
    add = dataclasses.replace(
        paired,
        date=paired.date + timedelta(days=1),
        units=5000,
        memo=f"+:{USDC_POOL}",
        inbound=(leg,),
    )
    withdraw = dataclasses.replace(
        add,
        kind="withdraw",
        date=add.date + timedelta(days=1),
        units=-5000,
        memo=f"-:{USDC_POOL}:10000",
        inbound=(dataclasses.replace(leg, coins=()),),
        outbound=(leg,),
        basis_points=10000,
    )
    walk = {
        PROTOCOL_ADDRESS: history,
        EVM_ADDRESS: LpHistory(EVM_ADDRESS, (paired, add, withdraw)),
    }
    fake = _WalkingMidgard(history, depths, walk)
    monkeypatch.setattr(midgard, "midgard_client", lambda n, **kw: fake)
    lines = cli._lp_yield_lines(
        [("maya", position, 0.113)],
        None,
        {},
        probed={"maya": {EVM_ADDRESS: None, PROTOCOL_ADDRESS: None}},
    )
    starts = [i for i, line in enumerate(lines) if line.startswith("+LP maya")]
    assert len(starts) == 2
    opened, closed = lines[: starts[1]], lines[starts[1] :]
    assert "closed" not in "\n".join(opened)
    assert not any("withdraw" in line for line in opened)
    assert "closed" in closed[0]
    assert any("withdraw" in line for line in closed)
    assert "incomplete" not in "\n".join(lines)


def test_lp_yield_reports_a_withdrawn_pair_under_an_unknown_protocol_address(
    monkeypatch,
):
    """The asset address was half of a second symmetric position, under a
    protocol address the wallet does not know, withdrawn from the asset side:
    the asset address's own walk is enough to report it closed."""
    import dataclasses
    from datetime import timedelta

    import swapsack.cli as cli
    import swapsack.midgard as midgard
    from swapsack.midgard import Coin, LpHistory, LpLeg

    other = "maya1otherlpmember00000000000000000000000"
    position, history, depths = _lp_fixture()
    (paired,) = history.actions
    protocol_leg, asset_leg = paired.inbound
    add = dataclasses.replace(
        paired,
        date=paired.date + timedelta(days=1),
        units=5000,
        memo=f"+:{USDC_POOL}:{other}",
        inbound=(dataclasses.replace(protocol_leg, address=other), asset_leg),
    )
    withdraw = dataclasses.replace(
        add,
        kind="withdraw",
        date=add.date + timedelta(days=1),
        units=-5000,
        memo=f"-:{USDC_POOL}:10000:{USDC_POOL}:{other}",
        inbound=(dataclasses.replace(asset_leg, coins=()),),
        outbound=(
            LpLeg(EVM_ADDRESS.lower(), "DD" * 32, (Coin(USDC_POOL, 700000000),)),
        ),
        basis_points=10000,
    )
    walk = {
        PROTOCOL_ADDRESS: history,
        EVM_ADDRESS: LpHistory(EVM_ADDRESS, (paired, add, withdraw)),
    }
    fake = _WalkingMidgard(history, depths, walk)
    monkeypatch.setattr(midgard, "midgard_client", lambda n, **kw: fake)
    lines = cli._lp_yield_lines(
        [("maya", position, 0.113)],
        None,
        {},
        probed={"maya": {EVM_ADDRESS: None, PROTOCOL_ADDRESS: None}},
    )
    starts = [i for i, line in enumerate(lines) if line.startswith("+LP maya")]
    assert len(starts) == 2
    opened, closed = lines[: starts[1]], lines[starts[1] :]
    assert not any("withdraw" in line for line in opened)
    assert "closed" in closed[0]
    assert any("add" in line for line in closed)
    assert any("withdraw" in line for line in closed)
    assert "incomplete" not in "\n".join(lines)


def test_lp_yield_prices_a_closed_position_at_its_flows_days(monkeypatch, tmp_path):
    from datetime import UTC, datetime, timedelta

    import swapsack.cli as cli
    import swapsack.midgard as midgard
    import swapsack.pricefeed as pricefeed
    from swapsack.midgard import DepthInterval
    from swapsack.pricecache import PriceCache

    member, _, walk = _closed_fixture()
    day = DepthInterval(
        start=datetime(2026, 12, 1, tzinfo=UTC),
        end=datetime(2026, 12, 2, tzinfo=UTC),
        asset_depth=1000 * 10**8,
        protocol_depth=30_000_000 * 10**10,
        pool_units=10**15,
    )
    monkeypatch.setattr(
        midgard, "midgard_client", lambda n, **kw: _WalkingMidgard(None, [day], walk)
    )
    add, withdraw = walk[member].actions

    class FakeFeed:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def history(self, coin_id, vs, since, until=None, **kw):
            minute = timedelta(minutes=1)
            return [
                (add.date - minute, 3000.0),
                (add.date + minute, 3000.0),
                (withdraw.date - minute, 3000.0),
                (withdraw.date + minute, 3000.0),
            ]

    monkeypatch.setattr(pricefeed, "PriceFeed", FakeFeed)
    lines = cli._lp_yield_lines(
        [],
        cli_unit(),
        {},  # no price now: a closed position needs none
        snapshots=str(tmp_path / "balance*"),
        cache=PriceCache(tmp_path / "prices.jsonl"),
        max_requests=3,
        probed={"maya": {member: None}},
    )
    (pnl,) = [line for line in lines if "P/L" in line]
    assert "realised" in pnl and "n/a" not in pnl


def test_lp_yield_says_when_the_withdrawn_search_failed(monkeypatch):
    import niquests

    import swapsack.cli as cli
    import swapsack.midgard as midgard

    class Dead(_FakeMidgard):
        def lp_actions(self, address, pool=None):
            raise niquests.exceptions.ConnectionError("down")

    monkeypatch.setattr(midgard, "midgard_client", lambda n, **kw: Dead(None, []))
    lines = cli._lp_yield_lines([], None, {}, probed={"maya": {"maya1x": None}})
    assert any("withdrawn positions" in line and "down" in line for line in lines)


def test_balance_lp_yield_prints_a_block_per_position_after_the_sheet(
    monkeypatch, capsys
):
    import swapsack.cli as cli
    from swapsack.chains.base import BalanceReport

    _fake_sheet_adapters(
        monkeypatch,
        reports=[BalanceReport(symbol="ETH", confirmed=10**18, decimals=18)],
    )
    monkeypatch.setattr(cli, "_sheet_prices", lambda args, rows: (None, {}))
    handed = []
    probed: list = []
    monkeypatch.setattr(
        cli,
        "_lp_yield_lines",
        lambda found, unit, prices, **kw: (
            handed.append(found) or probed.append(kw.get("probed")) or ["LP-BLOCK"]
        ),
    )
    assert cli.cmd_balance(build_parser().parse_args(["balance", "--lp-yield"])) == 0
    out = capsys.readouterr().out
    assert out.rstrip().endswith("LP-BLOCK")
    assert handed == [[]]
    # The addresses probed for positions, to search for withdrawn ones.
    assert probed and isinstance(probed[0], dict)
    # Without the flag, no Midgard round-trips at all.
    handed.clear()
    assert cli.cmd_balance(build_parser().parse_args(["balance"])) == 0
    assert handed == []


def _lp_probing_balance(monkeypatch):
    """cmd_balance with one chain that is probed for LP on Maya, through the
    real `_report_liquidity` (no position answers)."""
    import swapsack.backends as backends_mod
    import swapsack.cli as cli
    from swapsack.chains.base import BalanceReport

    class FakeAdapter:
        chain = "BTC"
        asset = "BTC.BTC"
        lp_backends = None  # every backend

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def wallet_balance(self, mnemonic):
            return BalanceReport(
                symbol="BTC", confirmed=10**8, decimals=8, addresses=("bc1qx",)
            )

    client = _FakeLpClient({})
    monkeypatch.setattr(cli, "_load_mnemonic", lambda args: (MNEMONIC, ""))
    monkeypatch.setattr(cli, "_token_rows_with_pools", lambda a, m: [])
    monkeypatch.setattr(cli, "_wallet_adapters", lambda args, p="": [FakeAdapter()])
    monkeypatch.setattr(
        backends_mod, "default_backends", lambda: [_FakeLpBackend("maya", client)]
    )
    monkeypatch.setattr(cli, "_sheet_prices", lambda args, rows: (None, {}))
    handed: list = []
    monkeypatch.setattr(
        cli,
        "_lp_yield_lines",
        lambda found, unit, prices, **kw: handed.append(kw.get("probed")) or [],
    )
    return client, handed


def test_balance_probes_lp_through_the_real_report(monkeypatch, capsys):
    """The backends probed and the addresses probed are two things; one
    name for both crashed every LP-probing `balance`."""
    import swapsack.cli as cli

    client, handed = _lp_probing_balance(monkeypatch)
    assert cli.cmd_balance(build_parser().parse_args(["balance"])) == 0
    assert "bc1qx" in client.queried
    assert cli.cmd_balance(build_parser().parse_args(["balance", "--lp-yield"])) == 0
    ((probed,),) = [handed]
    assert list(probed) == ["maya"] and "bc1qx" in probed["maya"]


def test_balance_lp_yield_can_skip_the_withdrawn_search(monkeypatch, capsys):
    """`--no-lp-withdrawn` keeps the probed addresses from Midgard: only the
    open positions' own keys are asked about."""
    import swapsack.cli as cli

    _, handed = _lp_probing_balance(monkeypatch)
    args = build_parser().parse_args(["balance", "--lp-yield", "--no-lp-withdrawn"])
    assert not args.lp_withdrawn
    assert build_parser().parse_args(["balance", "--lp-yield"]).lp_withdrawn
    assert cli.cmd_balance(args) == 0
    assert handed == [None]


def test_lp_yield_marks_only_the_pools_a_truncated_walk_touched(monkeypatch):
    """One throttled walk costs the pools its address took part in, not every
    closed pool on the network, and the 'may be missing' note is said even
    when other pools were found."""
    import swapsack.cli as cli
    import swapsack.midgard as midgard
    from swapsack.midgard import LpHistory

    member, asset_addr, walk = _closed_fixture()
    walk = {
        member: walk[member],
        asset_addr: walk[asset_addr],
        "maya1other": LpHistory("maya1other", (), truncated=True),
    }
    fake = _WalkingMidgard(None, [], walk)
    monkeypatch.setattr(midgard, "midgard_client", lambda n, **kw: fake)
    lines = cli._lp_yield_lines(
        [],
        None,
        {},
        probed={"maya": {asset_addr: None, member: None, "maya1other": None}},
    )
    text = "\n".join(lines)
    assert "+LP maya ARB.ETH" in text
    assert "history incomplete" not in text
    assert "some may be missing" in text


def test_lp_yield_keeps_the_other_closed_pools_when_one_has_no_depths(monkeypatch):
    import dataclasses

    import niquests

    import swapsack.cli as cli
    import swapsack.midgard as midgard
    from swapsack.midgard import LpHistory

    member, asset_addr, walk = _closed_fixture()
    actions = walk[member].actions
    other = tuple(dataclasses.replace(a, pool="ARB.ARB") for a in actions)
    walk = {member: LpHistory(member, actions + other)}

    class NoEthDepths(_WalkingMidgard):
        def depth_history(self, pool, since, until=None):
            if pool == "ARB.ETH":
                raise niquests.exceptions.ConnectionError("no depths")
            return super().depth_history(pool, since, until)

    fake = NoEthDepths(None, [], walk)
    monkeypatch.setattr(midgard, "midgard_client", lambda n, **kw: fake)
    lines = cli._lp_yield_lines([], None, {}, probed={"maya": {member: None}})
    text = "\n".join(lines)
    assert "ARB.ETH" in text and "no depths" in text
    assert "+LP maya ARB.ARB" in text
    assert "withdrawn positions unavailable" not in text


# --- create-request and fiat amounts ------------------------------------------

REQ_BTC = "bc1qcr8te4kr609gcawutmrza0j4xv80jy8z306fyu"
REQ_EVM = "0x9858EfFD232B4033E47d90003D41EC34EcaEda94"


@pytest.fixture
def req_wallet(monkeypatch):
    """A wallet whose own addresses are fixed, and prices that are recorded."""
    monkeypatch.setattr(cli, "_load_mnemonic", lambda args: ("mnemonic", ""))
    addresses = {"BTC": REQ_BTC, "ETH": REQ_EVM, "TRON": "TXYZtron"}
    monkeypatch.setattr(
        cli,
        "_derive_destination_address",
        lambda chain, mnemonic, passphrase="": addresses.get(chain),
    )
    asked = []
    prices = {"CoinGecko": Decimal(50000), "Coinbase": Decimal(50000)}

    def fiat_prices(asset_key, currency):
        asked.append((asset_key, currency))
        return dict(prices)

    monkeypatch.setattr(cli, "_fiat_prices", fiat_prices)
    return SimpleNamespace(asked=asked, prices=prices)


def _request(*argv):
    args = build_parser().parse_args(cli._glue_signed_values(["create-request", *argv]))
    return args.func(args)


def test_create_request_without_amount_prints_the_address(req_wallet, capsys):
    assert _request("--asset", "BTC", "--reuse") == 0
    assert capsys.readouterr().out == f"{REQ_BTC}\n"
    assert req_wallet.asked == []


def test_create_request_on_a_utxo_chain_requires_reuse(req_wallet, capsys):
    # One receive address per chain: handing it out again links the payments.
    assert _request("--asset", "BTC", "--amount", "0.001") == 2
    assert "--reuse" in capsys.readouterr().err


def test_create_request_on_an_account_chain_needs_no_reuse(req_wallet, capsys):
    assert _request("--asset", "eth", "--amount", "0.01") == 0
    assert capsys.readouterr().out == f"ethereum:{REQ_EVM}@1?value=10000000000000000\n"


def test_create_request_crypto_amount_makes_bip21(req_wallet, capsys):
    assert _request("--asset", "BTC", "--reuse", "--amount", "0.003") == 0
    assert capsys.readouterr().out == f"bitcoin:{REQ_BTC}?amount=0.003\n"
    assert req_wallet.asked == []


def test_create_request_fiat_with_my_margin(req_wallet, capsys):
    # 100 EUR + 2% at 50 000 EUR/BTC = 0.00204 BTC.
    rc = _request(
        "--asset", "BTC", "--reuse", "--amount", "100EUR", "--my-margin", "2%"
    )
    assert rc == 0
    out, err = capsys.readouterr()
    assert out == f"bitcoin:{REQ_BTC}?amount=0.00204\n"
    assert req_wallet.asked == [("BTC", "EUR")]
    assert "100 EUR" in err and "+2%" in err and "50000" in err


def test_create_request_fiat_rounds_up(req_wallet, capsys):
    req_wallet.prices.update(CoinGecko=Decimal(30000), Coinbase=Decimal(30000))
    assert _request("--asset", "BTC", "--reuse", "--amount", "100 NOK") == 0
    # 100/30000 = 0.0033333… → rounded up, never asking for less.
    assert capsys.readouterr().out == f"bitcoin:{REQ_BTC}?amount=0.00333334\n"


def test_create_request_refuses_disagreeing_prices(req_wallet, capsys):
    req_wallet.prices.update(Coinbase=Decimal(60000))
    assert _request("--asset", "BTC", "--reuse", "--amount", "100EUR") == 2
    assert "disagree" in capsys.readouterr().err


def test_create_request_accepts_one_price_source_with_a_note(req_wallet, capsys):
    del req_wallet.prices["Coinbase"]
    assert _request("--asset", "BTC", "--reuse", "--amount", "100EUR") == 0
    out, err = capsys.readouterr()
    assert out == f"bitcoin:{REQ_BTC}?amount=0.002\n"
    assert "only CoinGecko" in err


def test_create_request_fiat_needs_the_price_check(req_wallet, capsys):
    rc = _request("--asset", "BTC", "--reuse", "--amount", "100EUR", "--no-price-check")
    assert rc == 2
    assert req_wallet.asked == []
    assert "--no-price-check" in capsys.readouterr().err


def test_create_request_margin_needs_an_amount(req_wallet, capsys):
    assert _request("--asset", "BTC", "--reuse", "--margin", "2%") == 2


def test_create_request_margins_are_exclusive():
    with pytest.raises(SystemExit):
        build_parser().parse_args(
            ["create-request", "--margin", "2%", "--my-margin", "2%"]
        )


def test_create_request_bad_margin_is_a_usage_error():
    with pytest.raises(SystemExit):
        build_parser().parse_args(["create-request", "--margin", "2"])


def test_create_request_without_uri_standard_shows_the_amount(req_wallet, capsys):
    assert _request("--asset", "USDT-TRON", "--amount", "25") == 0
    out, err = capsys.readouterr()
    assert out == "TXYZtron\n"
    assert "25 USDT-TRON" in err


def test_create_request_for_a_chain_we_cannot_receive_on(req_wallet, capsys):
    assert _request("--asset", "LTC", "--amount", "1") == 2
    assert "LTC" in capsys.readouterr().err


def test_create_request_writes_a_qr(req_wallet, tmp_path, capsys):
    pytest.importorskip("segno")
    out = tmp_path / "req.png"
    rc = _request(
        "--asset", "BTC", "--reuse", "--amount", "0.003", "--qr-out", str(out)
    )
    assert rc == 0
    assert out.read_bytes().startswith(b"\x89PNG")


def test_create_request_label_and_message(req_wallet, capsys):
    rc = _request(
        "--asset", "BTC", "--reuse", "--amount", "0.003",
        "--label", "Ola", "--message", "rent",
    )  # fmt: skip
    assert rc == 0
    assert capsys.readouterr().out == (
        f"bitcoin:{REQ_BTC}?amount=0.003&label=Ola&message=rent\n"
    )


@pytest.fixture
def send_spy(req_wallet, monkeypatch):
    """Stop `send` where it hands over to the UTXO path; record the amount."""
    seen = []

    def fake_send_utxo(args, factory):
        seen.append(args.amount)
        return 0

    monkeypatch.setattr(cli, "_send_utxo", fake_send_utxo)
    return seen


def _send(*argv):
    args = build_parser().parse_args(cli._glue_signed_values(["send", REQ_BTC, *argv]))
    return args.func(args)


def test_send_plain_amount_is_unchanged(send_spy):
    assert _send("--amount", "0.001") == 0
    assert send_spy == [Decimal("0.001")]


def test_send_fiat_with_my_margin_sends_less(send_spy, req_wallet, capsys):
    # 100 EUR - 2% at 50 000 EUR/BTC = 0.00196 BTC.
    assert _send("--amount", "100EUR", "--my-margin", "2%") == 0
    assert send_spy == [Decimal("0.00196")]
    assert "CoinGecko" in capsys.readouterr().out


def test_send_fiat_with_margin_is_literal(send_spy):
    assert _send("--amount", "100 EUR", "--margin", "2%") == 0
    assert send_spy == [Decimal("0.00204")]


def test_send_fiat_rounds_down(send_spy, req_wallet):
    req_wallet.prices.update(CoinGecko=Decimal(30000), Coinbase=Decimal(30000))
    assert _send("--amount", "100EUR") == 0
    assert send_spy == [Decimal("0.00333333")]


def test_send_fiat_requires_two_price_sources(send_spy, req_wallet, capsys):
    del req_wallet.prices["Coinbase"]
    assert _send("--amount", "100EUR") == 2
    assert send_spy == []
    assert "only CoinGecko" in capsys.readouterr().err


def test_send_fiat_refuses_disagreeing_prices(send_spy, req_wallet):
    req_wallet.prices.update(Coinbase=Decimal(55000))
    assert _send("--amount", "100EUR") == 2
    assert send_spy == []


def test_send_fiat_needs_the_price_check(send_spy, req_wallet):
    assert _send("--amount", "100EUR", "--no-price-check") == 2
    assert req_wallet.asked == []


def test_send_max_takes_no_margin(send_spy):
    assert _send("--amount", "max", "--margin", "2%") == 2
    assert send_spy == []


def test_send_crypto_amount_with_margin(send_spy):
    assert _send("--amount", "0.001", "--margin", "-10%") == 0
    assert send_spy == [Decimal("0.0009")]


def test_send_another_assets_unit_is_refused(send_spy, capsys):
    assert _send("--amount", "0.1ETH") == 2
    assert send_spy == []


def test_send_fiat_vs_payment_uri_amount(send_spy, capsys):
    # The URI's amount must still agree with what --amount resolves to.
    args = build_parser().parse_args(
        ["send", f"bitcoin:{REQ_BTC}?amount=0.002", "--amount", "100EUR"]
    )
    assert args.func(args) == 0
    assert send_spy == [Decimal("0.002")]


def test_send_margin_is_shown_without_rounding_noise(send_spy, req_wallet, capsys):
    req_wallet.prices.update(CoinGecko=Decimal(30000), Coinbase=Decimal(30000))
    assert _send("--amount", "100EUR", "--my-margin", "2%") == 0
    out = capsys.readouterr().out
    assert "= 100 EUR -2%\n" in out


def test_send_takes_prefixed_units(send_spy, req_wallet):
    assert _send("--amount", "3mBTC") == 0
    assert _send("--amount", "1.5 kEUR") == 0
    assert send_spy == [Decimal("0.003"), Decimal("0.03")]
    assert req_wallet.asked == [("BTC", "EUR")]


def test_send_amount_in_the_assets_own_unit_is_checked(send_spy, capsys):
    # The suffixed form must meet the same floor as a bare number.
    assert _send("--amount", "0.00000000001BTC") == 2
    assert send_spy == []
    assert "base unit" in capsys.readouterr().err


def test_create_request_rate_line_keeps_a_cheap_price(req_wallet, capsys):
    req_wallet.prices.update(CoinGecko=Decimal("0.2537"), Coinbase=Decimal("0.2537"))
    assert _request("--asset", "TRX", "--amount", "10EUR") == 0
    assert "rate:    0.2537 EUR/TRX" in capsys.readouterr().err


def test_create_request_refuses_max(req_wallet, capsys):
    assert _request("--asset", "ETH", "--amount", "max") == 2
    assert "max" in capsys.readouterr().err


def test_create_request_says_when_eip681_drops_the_label(req_wallet, capsys):
    assert _request("--asset", "ETH", "--amount", "0.01", "--label", "Ola") == 0
    out, err = capsys.readouterr()
    assert out == f"ethereum:{REQ_EVM}@1?value=10000000000000000\n"
    assert "label" in err


@pytest.mark.parametrize("name", ["qr", "qr.jpg", "qr.gif"])
def test_create_request_qr_out_must_be_png_or_svg(name):
    with pytest.raises(SystemExit):
        build_parser().parse_args(
            ["create-request", "--asset", "ETH", "--qr-out", name]
        )


class _FakeSource:
    def __init__(self, timeout=None):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def fake_sources(monkeypatch):
    """Offline stand-ins for every price source, recording what was asked.

    Each source answers from its dict; an exception in ``fail[name]`` is
    raised instead.
    """
    from swapsack import pricefeed

    asked: list = []
    fail: dict = {}
    gecko: dict = {}  # vs currency -> price of any coin
    coinbase: dict = {}  # symbol -> {currency: rate}
    paprika: dict = {}  # (coin id, currency) -> price
    metals: dict = {"gold-api.com": {}, "Swissquote": {}}  # metal -> USD

    def answer(name, *what):
        asked.append((name, *what))
        if name in fail:
            raise fail[name]

    class Feed(_FakeSource):
        def spot(self, coin_ids, *, vs):
            answer("CoinGecko", tuple(coin_ids), vs)
            return {c: {v: gecko[v] for v in vs if v in gecko} for c in coin_ids}

    class Rates(_FakeSource):
        def rates(self, symbol):
            answer("Coinbase", symbol)
            return dict(coinbase.get(symbol, {}))

    class Paprika(_FakeSource):
        def price(self, coin_id, currency):
            answer("CoinPaprika", coin_id, currency.upper())
            return paprika.get((coin_id, currency.upper()))

    def metal_source(name):
        class Metal(_FakeSource):
            def usd_price(self, metal):
                answer(name, metal.upper())
                return metals[name].get(metal.upper())

        return Metal

    monkeypatch.setattr(pricefeed, "PriceFeed", Feed)
    monkeypatch.setattr(pricefeed, "CoinbaseRates", Rates)
    monkeypatch.setattr(pricefeed, "CoinPaprikaRates", Paprika)
    monkeypatch.setattr(pricefeed, "GoldApi", metal_source("gold-api.com"))
    monkeypatch.setattr(pricefeed, "Swissquote", metal_source("Swissquote"))
    return SimpleNamespace(
        asked=asked,
        fail=fail,
        gecko=gecko,
        coinbase=coinbase,
        paprika=paprika,
        metals=metals,
    )


def test_fiat_prices_asks_every_source(fake_sources):
    fake_sources.gecko["eur"] = 50000.3
    fake_sources.coinbase["BTC"] = {"EUR": Decimal("50001")}
    fake_sources.paprika[("btc-bitcoin", "EUR")] = Decimal("50002")
    prices = cli._fiat_prices("BTC", "EUR")
    # The float from CoinGecko goes through str(), not binary expansion.
    assert prices == {
        "CoinGecko": Decimal("50000.3"),
        "Coinbase": Decimal("50001"),
        "CoinPaprika": Decimal("50002"),
    }
    assert fake_sources.asked == [
        ("CoinGecko", ("bitcoin",), ("eur",)),
        ("Coinbase", "BTC"),
        ("CoinPaprika", "btc-bitcoin", "EUR"),
    ]


@pytest.mark.parametrize(
    ("asset", "symbol", "paprika_id"),
    [
        ("ETH-ARB", "ETH", "eth-ethereum"),
        ("USDT-TRON", "USDT", "usdt-tether"),
        ("BTC", "BTC", "btc-bitcoin"),
    ],
)
def test_fiat_prices_maps_the_asset_to_each_source(
    fake_sources, asset, symbol, paprika_id
):
    fake_sources.gecko["nok"] = 7.0
    fake_sources.coinbase[symbol] = {"NOK": Decimal(7)}
    fake_sources.paprika[(paprika_id, "NOK")] = Decimal(7)
    prices = cli._fiat_prices(asset, "NOK")
    assert set(prices) == {"CoinGecko", "Coinbase", "CoinPaprika"}


def test_fiat_prices_drops_a_source_without_a_price(fake_sources, capsys):
    # Coinbase answers 400 for an unknown base, which rates() turns into {}.
    fake_sources.gecko["eur"] = 50000.3
    assert set(cli._fiat_prices("BTC", "EUR")) == {"CoinGecko"}


def test_fiat_prices_drops_a_failing_source_with_a_note(fake_sources, capsys):
    for name in ("CoinGecko", "Coinbase", "CoinPaprika"):
        fake_sources.fail[name] = OSError("refused")
    assert cli._fiat_prices("BTC", "EUR") == {}
    err = capsys.readouterr().err
    assert "no CoinGecko price" in err and "no Coinbase price" in err
    assert "no CoinPaprika price" in err


def test_metal_prices_add_cross_rates(fake_sources):
    # BTC in troy ounces of gold: CoinGecko quotes it directly; the others are
    # the coin's USD price over the metal's, each crypto source paired with
    # its own metal source.
    fake_sources.gecko["xau"] = 13.9
    fake_sources.coinbase["BTC"] = {"USD": Decimal(50000)}
    fake_sources.paprika[("btc-bitcoin", "USD")] = Decimal(50010)
    fake_sources.metals["gold-api.com"]["XAU"] = Decimal(3600)
    fake_sources.metals["Swissquote"]["XAU"] = Decimal(3590)
    prices = cli._fiat_prices("BTC", "XAU")
    assert prices == {
        "CoinGecko": Decimal("13.9"),
        "Coinbase/gold-api.com": Decimal(50000) / Decimal(3600),
        "CoinPaprika/Swissquote": Decimal(50010) / Decimal(3590),
    }


def test_one_metal_source_counts_once(fake_sources):
    # No CoinGecko price for XPT, and here no Swissquote quote either. Two
    # crosses over the same metal price would agree with each other whatever
    # that price is, so they make one source: a send then needs
    # --accept-one-source.
    fake_sources.coinbase["BTC"] = {"USD": Decimal(50000)}
    fake_sources.paprika[("btc-bitcoin", "USD")] = Decimal(50010)
    fake_sources.metals["gold-api.com"]["XPT"] = Decimal(1250)
    prices = cli._fiat_prices("BTC", "XPT")
    assert prices == {"Coinbase+CoinPaprika/gold-api.com": Decimal("40.004")}
    assert not [a for a in fake_sources.asked if a[0] == "CoinGecko"]


def test_one_metal_source_needs_the_crypto_prices_to_agree(fake_sources, capsys):
    fake_sources.coinbase["BTC"] = {"USD": Decimal(50000)}
    fake_sources.paprika[("btc-bitcoin", "USD")] = Decimal(60000)
    fake_sources.metals["gold-api.com"]["XPT"] = Decimal(1250)
    assert cli._fiat_prices("BTC", "XPT") == {}
    assert "disagree" in capsys.readouterr().err


def test_one_metal_source_with_one_crypto_price(fake_sources):
    fake_sources.paprika[("btc-bitcoin", "USD")] = Decimal(50000)
    fake_sources.metals["Swissquote"]["XPT"] = Decimal(1250)
    assert cli._fiat_prices("BTC", "XPT") == {"CoinPaprika/Swissquote": Decimal(40)}


def test_metal_without_a_metal_price_has_only_coingecko(fake_sources, capsys):
    fake_sources.gecko["xag"] = 1200.0
    fake_sources.coinbase["BTC"] = {"USD": Decimal(50000)}
    assert cli._fiat_prices("BTC", "XAG") == {"CoinGecko": Decimal("1200.0")}
    assert "no XAG price" in capsys.readouterr().err


@pytest.fixture
def tty(monkeypatch):
    """A terminal on stdin, as a human at the confirm has."""
    monkeypatch.setattr(cli.sys, "stdin", SimpleNamespace(isatty=lambda: True))


def test_send_accept_one_source(send_spy, req_wallet, tty, capsys):
    del req_wallet.prices["Coinbase"]
    assert _send("--amount", "100EUR", "--accept-one-source") == 0
    assert send_spy == [Decimal("0.002")]
    assert "only CoinGecko" in capsys.readouterr().out


def test_send_accept_one_source_needs_a_terminal(
    send_spy, req_wallet, monkeypatch, capsys
):
    # `echo yes | swapsack send …` would answer the confirm unattended.
    monkeypatch.setattr(cli.sys, "stdin", SimpleNamespace(isatty=lambda: False))
    assert _send("--amount", "100EUR", "--accept-one-source") == 2
    assert send_spy == []
    assert req_wallet.asked == []
    assert "terminal" in capsys.readouterr().err


def test_send_in_gold(send_spy, req_wallet, capsys):
    # 2 troy ounces at 13.9 XAU per BTC, rounded down for a send.
    req_wallet.prices.clear()
    req_wallet.prices.update(
        {"CoinGecko": Decimal("13.9"), "Coinbase/gold-api.com": Decimal("13.95")}
    )
    assert _send("--amount", "2XAU") == 0
    assert send_spy == [Decimal("0.14362657")]
    out = capsys.readouterr().out
    assert "XAU/BTC" in out and "Coinbase/gold-api.com" in out
    assert req_wallet.asked == [("BTC", "XAU")]


def test_send_accept_one_source_refuses_yes(send_spy, req_wallet, tty, capsys):
    rc = _send("--amount", "100EUR", "--accept-one-source", "--yes")
    assert rc == 2
    assert send_spy == []
    assert req_wallet.asked == []
    assert "--yes" in capsys.readouterr().err


def test_glue_signed_values():
    glue = cli._glue_signed_values
    assert glue(["send", "--margin", "-2%", "x"]) == ["send", "--margin=-2%", "x"]
    assert glue(["--my-margin", "-2%"]) == ["--my-margin=-2%"]
    assert glue(["--margin", "2%", "-y"]) == ["--margin", "2%", "-y"]
    assert glue(["--margin"]) == ["--margin"]
    assert glue(["--amount", "-1"]) == ["--amount", "-1"]


def test_main_accepts_a_negative_margin(send_spy):
    assert cli.main(["send", REQ_BTC, "--amount", "0.001", "--my-margin", "-10%"]) == 0
    assert send_spy == [Decimal("0.0011")]
