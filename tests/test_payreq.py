"""Tests for payment requests and fiat-denominated amounts (payreq.py)."""

from decimal import Decimal

import pytest

from swapsack.payreq import (
    AmountSpec,
    PriceProblem,
    apply_margin,
    asset_decimals,
    combine_prices,
    parse_amount_spec,
    parse_margin,
    payment_uri,
    quantize,
)

# --- parse_amount_spec -------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "value", "unit"),
    [
        ("0.003", "0.003", None),
        ("0.003BTC", "0.003", None),
        ("0.003 btc", "0.003", None),
        ("100EUR", "100", "EUR"),
        ("100 EUR", "100", "EUR"),
        ("100eur", "100", "EUR"),
        ("1000NOK", "1000", "NOK"),
        ("100,5 NOK", "100.5", "NOK"),
        ("100.50 USD", "100.50", "USD"),
        (" 7 sek ", "7", "SEK"),
    ],
)
def test_parse_amount_spec(text, value, unit):
    assert parse_amount_spec(text, "BTC") == AmountSpec(Decimal(value), unit)


@pytest.mark.parametrize(
    ("text", "value", "unit"),
    [
        ("1.0 NOK", "1.0", "NOK"),
        ("1.0000 NOK", "1.0000", "NOK"),
        ("1.234 NOK", "1.234", "NOK"),  # the dot is a decimal point
        ("1.000", "1.000", None),  # no currency: the dot is a decimal point
        ("1.000 BTC", "1.000", None),
    ],
)
def test_parse_amount_spec_dot_is_a_decimal_point(text, value, unit):
    assert parse_amount_spec(text, "BTC") == AmountSpec(Decimal(value), unit)


@pytest.mark.parametrize(
    ("text", "value", "unit"),
    [
        ("1.234 kNOK", "1234", "NOK"),
        ("2KEUR", "2000", "EUR"),
        ("1.5 MNOK", "1500000", "NOK"),
        ("3 mBTC", "0.003", None),
        ("250 uBTC", "0.00025", None),
        ("250 µBTC", "0.00025", None),
        ("2 kBTC", "2000", None),
        ("5 mETH", "0.005", None),
    ],
)
def test_parse_amount_spec_unit_prefixes(text, value, unit):
    asset = "ETH" if "ETH" in text else "BTC"
    assert parse_amount_spec(text, asset) == AmountSpec(Decimal(value), unit)


@pytest.mark.parametrize(
    ("text", "value", "unit"),
    [("2 XAU", "2", "XAU"), ("10 xag", "10", "XAG"), ("1 XPT", "1", "XPT")],
)
def test_parse_amount_spec_precious_metals(text, value, unit):
    # Troy ounces of gold, silver, platinum: ISO 4217 codes, and money enough.
    assert parse_amount_spec(text, "BTC") == AmountSpec(Decimal(value), unit)


def test_parse_amount_spec_max_passes_through():
    assert parse_amount_spec("max", "BTC") == "max"
    assert parse_amount_spec("MAX", "BTC") == "max"


def test_parse_amount_spec_token_takes_its_own_symbol():
    # "50 USDC" with --asset USDC-ETH is the asset itself, not a currency.
    assert parse_amount_spec("50 USDC", "USDC-ETH") == AmountSpec(Decimal(50), None)
    assert parse_amount_spec("50USDC-ETH", "USDC-ETH") == AmountSpec(Decimal(50), None)
    assert parse_amount_spec("0.1 ETH", "ETH-ARB") == AmountSpec(Decimal("0.1"), None)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "EUR",
        "0",
        "-5 EUR",
        "nan",
        "inf EUR",
        "1e400000 EUR",
        "0.01ETH",  # another crypto asset: no implicit crypto-to-crypto rate
        "5 SATS",
        "1,000NOK",  # thousands separator or decimal comma? refuse to guess
        "1.000 NOK",  # likewise: a thousand in Norwegian or German notation
        "12.500EUR",
        "1.230 NOK",  # nobody writes a decimal amount with a third zero
        "MBTC",  # mega-BTC is never meant: caps lock on mBTC
        "1 MBTC",
        "2 mNOK",  # a milli-krone is never meant either
        "1 kSATS",
        "10XLM",  # a crypto the wallet does not hold is still not a currency
        "1ARB",
        "5 SOL",
        "3 ABC",  # not an ISO 4217 code
        "1,5.0 EUR",
        "100 EURO",
        "100 E1R",
        "12abcd",
    ],
)
def test_parse_amount_spec_rejects(text):
    with pytest.raises(ValueError):
        parse_amount_spec(text, "BTC")


# --- margins -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "fraction"),
    [
        ("2%", "0.02"),
        ("+2%", "0.02"),
        ("-2%", "-0.02"),
        ("0.5%", "0.005"),
        ("2,5%", "0.025"),
        (" 3 % ", "0.03"),
    ],
)
def test_parse_margin(text, fraction):
    assert parse_margin(text) == Decimal(fraction)


@pytest.mark.parametrize("text", ["2", "0.02", "%", "-100%", "-150%", "x%", "nan%"])
def test_parse_margin_rejects(text):
    # A bare number is refused: "2" might mean 2% or 200%.
    with pytest.raises(ValueError):
        parse_margin(text)


def test_margin_is_literal_both_ways():
    # --margin: 2% means 2% more, whether sending or receiving.
    two = Decimal("0.02")
    assert apply_margin(Decimal(100), margin=two, receiving=True) == Decimal(102)
    assert apply_margin(Decimal(100), margin=two, receiving=False) == Decimal(102)


def test_my_margin_is_in_my_favour():
    # --my-margin: 2% means receive 2% more, or send 2% less.
    two = Decimal("0.02")
    assert apply_margin(Decimal(100), my_margin=two, receiving=True) == Decimal(102)
    assert apply_margin(Decimal(100), my_margin=two, receiving=False) == Decimal(98)
    assert apply_margin(
        Decimal(100), my_margin=Decimal("-0.02"), receiving=False
    ) == Decimal(102)


def test_no_margin_is_identity():
    assert apply_margin(Decimal(100), receiving=True) == Decimal(100)


def test_both_margins_refused():
    with pytest.raises(ValueError):
        apply_margin(
            Decimal(1), margin=Decimal(0), my_margin=Decimal(0), receiving=True
        )


# --- rounding ----------------------------------------------------------------


def test_quantize_rounds_in_my_favour():
    # A request rounds up (never ask for less than the price), a send rounds
    # down (never send more than was asked).
    x = Decimal("0.001143731")
    assert quantize(x, 8, receiving=True) == Decimal("0.00114374")
    assert quantize(x, 8, receiving=False) == Decimal("0.00114373")


def test_asset_decimals():
    assert asset_decimals("BTC") == 8
    assert asset_decimals("ETH") == 8  # the wallet's own send precision
    assert asset_decimals("TRX") == 6
    assert asset_decimals("USDT-TRON") == 6
    assert asset_decimals("USDC-ETH") == 6
    assert asset_decimals("ADA") == 6
    assert asset_decimals("CACAO") == 10


# --- combine_prices ----------------------------------------------------------


def test_combine_prices_averages_agreeing_sources():
    price = combine_prices(
        {"CoinGecko": Decimal(100), "Coinbase": Decimal(101)}, require=2
    )
    assert price == Decimal("100.5")


def test_combine_prices_refuses_disagreement():
    with pytest.raises(PriceProblem, match="disagree"):
        combine_prices({"CoinGecko": Decimal(100), "Coinbase": Decimal(103)}, require=1)


def test_combine_prices_refuses_too_few_sources():
    with pytest.raises(PriceProblem, match="only CoinGecko"):
        combine_prices({"CoinGecko": Decimal(100)}, require=2)
    with pytest.raises(PriceProblem, match="no price"):
        combine_prices({}, require=1)


def test_combine_prices_single_source_when_allowed():
    assert combine_prices({"Coinbase": Decimal(7)}, require=1) == Decimal(7)


def test_combine_prices_refuses_nonpositive():
    with pytest.raises(PriceProblem):
        combine_prices({"CoinGecko": Decimal(0)}, require=1)


# --- payment_uri -------------------------------------------------------------

BTC_ADDR = "bc1qcr8te4kr609gcawutmrza0j4xv80jy8z306fyu"
ETH_ADDR = "0x9858EfFD232B4033E47d90003D41EC34EcaEda94"


def test_bip21_without_amount():
    assert payment_uri("BTC", BTC_ADDR) == f"bitcoin:{BTC_ADDR}"


def test_bip21_with_amount_label_and_message():
    uri = payment_uri(
        "BTC", BTC_ADDR, Decimal("0.00114374"), label="Ola N", message="Rent & co"
    )
    assert uri == (
        f"bitcoin:{BTC_ADDR}?amount=0.00114374&label=Ola%20N&message=Rent%20%26%20co"
    )


def test_bip21_amount_has_no_exponent_or_trailing_zeros():
    assert payment_uri("BTC", BTC_ADDR, Decimal("1E-7")) == (
        f"bitcoin:{BTC_ADDR}?amount=0.0000001"
    )
    assert payment_uri("BTC", BTC_ADDR, Decimal("1.50000000")) == (
        f"bitcoin:{BTC_ADDR}?amount=1.5"
    )


def test_bip21_other_utxo_chains():
    assert payment_uri("DASH", "Xabc", Decimal(1)) == "dash:Xabc?amount=1"
    assert payment_uri("ZEC", "t1abc", Decimal(1)) == "zcash:t1abc?amount=1"


def test_bip21_bitcoincash_keeps_its_prefix_once():
    assert payment_uri("BCH", "bitcoincash:qabc", Decimal(1)) == (
        "bitcoincash:qabc?amount=1"
    )


def test_eip681_native_value_in_wei_with_chain_id():
    assert payment_uri("ETH", ETH_ADDR, Decimal("0.01")) == (
        f"ethereum:{ETH_ADDR}@1?value=10000000000000000"
    )
    assert payment_uri("ETH-ARB", ETH_ADDR, Decimal(1)) == (
        f"ethereum:{ETH_ADDR}@42161?value=1000000000000000000"
    )
    assert payment_uri("AVAX", ETH_ADDR).startswith(f"ethereum:{ETH_ADDR}@43114")
    assert payment_uri("BNB", ETH_ADDR).startswith(f"ethereum:{ETH_ADDR}@56")


@pytest.mark.parametrize("asset", ["USDC-ETH", "TRX", "USDT-TRON", "ADA", "RUNE"])
def test_no_uri_where_wallets_share_no_standard(asset):
    assert payment_uri(asset, "whatever", Decimal(1)) is None


# --- QR codes ----------------------------------------------------------------


def test_write_qr_png_with_segno(tmp_path):
    pytest.importorskip("segno")
    from swapsack.payreq import write_qr

    out = tmp_path / "qr.png"
    assert write_qr("bitcoin:bc1qexample?amount=1", out) == "segno"
    assert out.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")


def test_write_qr_svg_with_segno(tmp_path):
    pytest.importorskip("segno")
    from swapsack.payreq import write_qr

    out = tmp_path / "qr.svg"
    write_qr("bitcoin:bc1qexample", out)
    assert b"<svg" in out.read_bytes()


def test_qr_terminal_with_segno():
    pytest.importorskip("segno")
    from swapsack.payreq import qr_terminal

    text = qr_terminal("bitcoin:bc1qexample")
    assert len(text.splitlines()) > 10


def test_write_qr_falls_back_to_qrcode(tmp_path, monkeypatch):
    import sys
    import types

    from swapsack.payreq import write_qr

    saved = []

    class FakeImage:
        def save(self, stream):
            saved.append(stream.name)

    fake = types.ModuleType("qrcode")
    fake.make = lambda data, **kw: FakeImage()
    monkeypatch.setitem(sys.modules, "segno", None)  # import segno -> ImportError
    monkeypatch.setitem(sys.modules, "qrcode", fake)
    out = tmp_path / "qr.png"
    assert write_qr("bitcoin:x", out) == "qrcode"
    assert saved == [str(out)]


def test_write_qr_without_any_library_says_how_to_install(tmp_path, monkeypatch):
    import sys

    from swapsack.payreq import QrUnavailable, write_qr

    monkeypatch.setitem(sys.modules, "segno", None)
    monkeypatch.setitem(sys.modules, "qrcode", None)
    with pytest.raises(QrUnavailable, match=r"swapsack\[qr\]"):
        write_qr("bitcoin:x", tmp_path / "qr.png")
