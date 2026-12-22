"""Payment requests and fiat-denominated amounts.

Pure helpers, no I/O except writing a QR image. The CLI fetches the prices
and passes them in here, so all of this can be unit-tested offline.

An amount may be given in the asset itself (``0.003``, ``0.003 BTC``) or in a
national currency (``100EUR``, ``1000 NOK``, ``100,5 NOK``). A currency amount
is converted at the price when the command runs. A payment URI has no
currency field, so a request created now is paid later at this rate.

Two margins exist because the sign of "a 2% margin" depends on which side of
the payment you are on:

* ``--margin 2%`` is literal: 2% more, whether sending or receiving.
* ``--my-margin 2%`` is in my favour: receive 2% more, or send 2% less.
"""

from __future__ import annotations

import dataclasses
import re
from decimal import ROUND_DOWN, ROUND_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Literal
from urllib.parse import quote

# Wallet asset keys (cli.ASSET) whose amounts have a precision other than the
# wallet's shared 1e-8. The TRON and the 6-decimal stablecoin contracts refuse
# anything finer; CACAO is finer.
_DECIMALS: dict[str, int] = {
    "TRX": 6,
    "USDT-TRON": 6,
    "USDT-ETH": 6,
    "USDC-ETH": 6,
    "USDC-AVAX": 6,
    "USDT-AVAX": 6,
    "USDC-ARB": 6,
    "ADA": 6,
    "CACAO": 10,
}
DEFAULT_DECIMALS = 8

# The most two price sources may disagree before a conversion is refused.
# BTC/EUR at CoinGecko and Coinbase is usually within 0.1%. A wider gap means
# a stale or wrong price, which must not decide what gets signed or asked for.
MAX_PRICE_SPREAD = Decimal("0.02")

# BIP21-style schemes (`scheme:address?amount=…`), honoured by most wallets.
_BIP21_SCHEMES: dict[str, str] = {
    "BTC": "bitcoin",
    "LTC": "litecoin",
    "DOGE": "dogecoin",
    "BCH": "bitcoincash",
    "DASH": "dash",
    "ZEC": "zcash",
}
# EIP-681 chain ids for the native coin of each EVM chain. Tokens are left
# out: the `/transfer` form is supported too patchily to trust with amounts.
_EIP681_CHAIN_IDS: dict[str, int] = {
    "ETH": 1,
    "ETH-ARB": 42161,
    "AVAX": 43114,
    "BNB": 56,
}

# ISO 4217 codes of the currencies in circulation, and of gold, silver,
# platinum and palladium (a troy ounce each). A unit on --amount must be one of
# these: any other three letters may be a crypto ticker (XLM, SOL, ARB) that
# would be priced at a crypto-to-crypto rate nobody asked for.
ISO_4217: frozenset[str] = frozenset(
    """
    AED AFN ALL AMD ANG AOA ARS AUD AWG AZN BAM BBD BDT BGN BHD BIF BMD BND BOB
    BRL BSD BTN BWP BYN BZD CAD CDF CHF CLP CNY COP CRC CUP CVE CZK DJF DKK DOP
    DZD EGP ERN ETB EUR FJD FKP GBP GEL GHS GIP GMD GNF GTQ GYD HKD HNL HTG HUF
    IDR ILS INR IQD IRR ISK JMD JOD JPY KES KGS KHR KMF KPW KRW KWD KYD KZT LAK
    LBP LKR LRD LSL LYD MAD MDL MGA MKD MMK MNT MOP MRU MUR MVR MWK MXN MYR MZN
    NAD NGN NIO NOK NPR NZD OMR PAB PEN PGK PHP PKR PLN PYG QAR RON RSD RUB RWF
    SAR SBD SCR SDG SEK SGD SHP SLE SOS SRD SSP STN SVC SYP SZL THB TJS TMT TND
    TOP TRY TTD TWD TZS UAH UGX USD UYU UZS VES VND VUV WST XAF XCD XCG XOF XPF
    YER ZAR ZMW ZWG
    XAU XAG XPT XPD
    """.split()
)

# Unit prefixes (case-sensitive), and what each may go with. A currency takes
# thousands and millions (kNOK, MNOK); the asset itself takes thousandths and
# millionths too (mBTC, µBTC). Mega-BTC and milli-krone are left out on
# purpose: neither is ever meant, and "MBTC" is mBTC with caps lock on, a
# factor of a billion.
_PREFIXES: dict[str, tuple[Decimal, bool, bool]] = {
    # prefix: (factor, for a currency, for the asset)
    "k": (Decimal("1E3"), True, True),
    "K": (Decimal("1E3"), True, True),
    "M": (Decimal("1E6"), True, False),
    "m": (Decimal("1E-3"), False, True),
    "u": (Decimal("1E-6"), False, True),
    "\u00b5": (Decimal("1E-6"), False, True),  # µ, micro sign
    "\u03bc": (Decimal("1E-6"), False, True),  # μ, Greek mu
}

AMOUNT_RE = re.compile(
    r"^\s*([0-9][0-9.,]*|[.,][0-9]+)\s*([A-Za-z\u00b5\u03bc][A-Za-z0-9-]*)?\s*$"
)


class PriceProblem(Exception):
    """The prices at hand are not good enough to convert an amount."""


class QrUnavailable(Exception):
    """No QR library is installed."""


@dataclasses.dataclass(frozen=True)
class AmountSpec:
    """An amount as typed: ``value`` in ``unit``, or in the asset if no ``unit``."""

    value: Decimal
    unit: str | None = None


def asset_symbols(asset_key: str) -> set[str]:
    """Every spelling that means the asset itself: ``USDC-ETH`` and ``USDC``."""
    key = asset_key.upper()
    return {key, key.split("-", 1)[0]}


def _decimal(text: str) -> Decimal:
    """A number with a '.' or a single ',' as the decimal mark.

    A comma followed by exactly three digits is refused: '1,000' is a thousand
    in English and one in Norwegian, and guessing wrong moves money.
    """
    if "," in text:
        if "." in text or text.count(",") > 1:
            raise ValueError(f"cannot read {text!r} as a number")
        if re.fullmatch(r"[0-9]+,[0-9]{3}", text):
            raise ValueError(
                f"{text!r} is ambiguous: write it without the comma, or with "
                "a decimal point"
            )
        text = text.replace(",", ".")
    try:
        value = Decimal(text)
    except InvalidOperation:
        raise ValueError(f"cannot read {text!r} as a number") from None
    if not value.is_finite():
        raise ValueError(f"cannot read {text!r} as a number")
    return value


def parse_amount_spec(text: str, asset_key: str) -> AmountSpec | Literal["max"]:
    """Read ``--amount``: ``max``, an amount of the asset, or one of a currency.

    A suffix naming the asset itself means the asset. Any other crypto asset
    is refused: converting between two coins needs a rate the user did not ask
    for. Any other suffix must be an ISO 4217 currency code. Whether there is
    a price for it is only found out when the price is fetched. A unit may
    carry a prefix: ``1.5kNOK`` is 1500 NOK, ``3mBTC`` is 0.003 BTC.

    The dot is always a decimal point, but with a currency a third decimal
    that is zero (``1.000``, ``12.500``) is refused, like ``1,000``: nobody
    writes a decimal amount that way, and in Norwegian or German notation it
    is a thousand.
    """
    if text.strip().lower() == "max":
        return "max"
    match = AMOUNT_RE.match(text)
    if match is None:
        raise ValueError(
            f"amount must be a number, optionally followed by a currency "
            f"(100EUR, 1000 NOK), or 'max'; got {text!r}"
        )
    number, unit = match.groups()
    value = _decimal(number)
    if value <= 0:
        raise ValueError(f"amount must be positive, got {text!r}")
    if unit is None:
        return AmountSpec(value)
    factor, base = Decimal(1), unit.upper()
    mine = asset_symbols(asset_key)
    prefixed = unit[1:].upper()
    if (
        base not in mine | ISO_4217
        and unit[0] in _PREFIXES
        and prefixed in mine | ISO_4217
    ):
        factor, for_currency, for_asset = _PREFIXES[unit[0]]
        if not (for_asset if prefixed in mine else for_currency):
            raise ValueError(
                f"{unit!r}: the prefix {unit[0]!r} does not go with "
                f"{prefixed} (a currency takes k or M, the asset k, m or µ)"
            )
        base = prefixed
    value = value * factor
    if base in mine:
        return AmountSpec(value)
    if {base, prefixed} & _crypto_symbols():
        raise ValueError(
            f"{unit} is another asset than {asset_key}; give the amount in "
            f"{asset_key} or in a currency such as EUR"
        )
    if base not in ISO_4217:
        raise ValueError(
            f"{unit!r} is not an ISO 4217 currency code (EUR, NOK, USD, …)"
        )
    if re.fullmatch(r"[0-9]+\.[0-9]{2}0", number):
        raise ValueError(
            f"{number!r} is ambiguous: write it without the dot, or with fewer decimals"
        )
    return AmountSpec(value, base)


def _crypto_symbols() -> set[str]:
    """Every asset spelling the wallet knows, plus the units that are not money."""
    from swapsack.cli import ASSET

    symbols = {"SATS", "SAT", "WEI", "GWEI"}
    for key in ASSET:
        symbols |= asset_symbols(key)
    return symbols


def parse_margin(text: str) -> Decimal:
    """``2%``, ``+2%`` or ``-2%`` as a fraction (``0.02``).

    The percent sign is required: a bare ``2`` might mean 2% or 200%. A margin
    of -100% or less would make the amount zero or negative.
    """
    stripped = text.strip()
    if not stripped.endswith("%"):
        raise ValueError(f"margin must be a percentage such as 2% or -2%, got {text!r}")
    number = stripped[:-1].strip()
    sign = Decimal(1)
    if number[:1] in "+-" and number:
        sign = Decimal(-1) if number[0] == "-" else Decimal(1)
        number = number[1:].strip()
    if not number:
        raise ValueError(f"margin must be a percentage such as 2% or -2%, got {text!r}")
    fraction = sign * _decimal(number) / 100
    if fraction <= -1:
        raise ValueError(f"a margin of {text.strip()} leaves nothing")
    return fraction


def apply_margin(
    amount: Decimal,
    *,
    receiving: bool,
    margin: Decimal | None = None,
    my_margin: Decimal | None = None,
) -> Decimal:
    """``amount`` adjusted by ``--margin`` (literal) or ``--my-margin`` (my favour)."""
    if margin is not None and my_margin is not None:
        raise ValueError("give --margin or --my-margin, not both")
    if margin is not None:
        return amount * (1 + margin)
    if my_margin is not None:
        return amount * (1 + my_margin if receiving else 1 - my_margin)
    return amount


def asset_decimals(asset_key: str) -> int:
    """Decimals an amount of ``asset_key`` can carry in this wallet."""
    return _DECIMALS.get(asset_key.upper(), DEFAULT_DECIMALS)


def quantize(amount: Decimal, decimals: int, *, receiving: bool) -> Decimal:
    """Round to ``decimals`` places in my favour: up for a request, down for a send."""
    return amount.quantize(
        Decimal(1).scaleb(-decimals), rounding=ROUND_UP if receiving else ROUND_DOWN
    )


def combine_prices(
    prices: dict[str, Decimal],
    *,
    require: int,
    max_spread: Decimal = MAX_PRICE_SPREAD,
) -> Decimal:
    """The mean of ``{source: price}``, if at least ``require`` sources agree.

    Raises :class:`PriceProblem` when there are too few prices, when one is not
    positive, or when the highest and the lowest are more than ``max_spread``
    apart (relative to the lowest).
    """
    if not prices:
        raise PriceProblem("no price source has a price for this")
    if len(prices) < require:
        raise PriceProblem(
            f"only {', '.join(prices)} has a price, and {require} independent "
            "sources are required"
        )
    if any(p <= 0 for p in prices.values()):
        raise PriceProblem(f"a price source returned a non-positive price: {prices}")
    low, high = min(prices.values()), max(prices.values())
    if (high - low) / low > max_spread:
        listed = ", ".join(f"{s} {p}" for s, p in prices.items())
        raise PriceProblem(
            f"the price sources disagree by more than {max_spread:.0%}: {listed}"
        )
    return sum(prices.values(), Decimal(0)) / len(prices)


def plain_decimal(amount: Decimal) -> str:
    """``amount`` without an exponent or trailing zeros (``1E-7`` → ``0.0000001``)."""
    text = format(amount, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def carries_label(asset_key: str) -> bool:
    """Whether the payment URI of ``asset_key`` has room for a label and message."""
    return asset_key.upper() in _BIP21_SCHEMES


def payment_uri(
    asset_key: str,
    address: str,
    amount: Decimal | None = None,
    *,
    label: str | None = None,
    message: str | None = None,
) -> str | None:
    """A BIP21 or EIP-681 URI for paying ``address``, or None if the asset has none.

    BIP21 for the BTC-like chains; EIP-681 with a chain id for the native coin
    of each EVM chain (the amount in wei). TRON, Cardano, the Cosmos chains and
    every token get None: the caller shows the bare address and the amount.
    """
    key = asset_key.upper()
    scheme = _BIP21_SCHEMES.get(key)
    if scheme is not None:
        prefix = f"{scheme}:"
        uri = address if address.lower().startswith(prefix) else prefix + address
        params = []
        if amount is not None:
            params.append(f"amount={plain_decimal(amount)}")
        if label:
            params.append(f"label={quote(label, safe='')}")
        if message:
            params.append(f"message={quote(message, safe='')}")
        return uri + ("?" + "&".join(params) if params else "")
    chain_id = _EIP681_CHAIN_IDS.get(key)
    if chain_id is not None:
        uri = f"ethereum:{address}@{chain_id}"
        if amount is not None:
            wei = (amount * 10**18).to_integral_value(rounding=ROUND_UP)
            uri += f"?value={wei}"
        return uri
    return None


def _segno():  # noqa: ANN202 (optional module)
    import segno

    return segno


QR_SUFFIXES = (".png", ".svg")


def write_qr(data: str, path: Path | str) -> str:
    """Write ``data`` as a QR image to ``path`` (.png or .svg); return the library.

    Uses segno if it is installed, else qrcode. qrcode needs Pillow for PNG.
    """
    path = Path(path)
    if path.suffix.lower() not in QR_SUFFIXES:
        raise ValueError(f"a QR code is written as .png or .svg, not {path.name!r}")
    try:
        segno = _segno()
    except ImportError:
        pass
    else:
        segno.make(data, error="m").save(str(path), scale=8, border=4)
        return "segno"
    try:
        import qrcode
    except ImportError:
        raise QrUnavailable(_INSTALL_HINT) from None
    if path.suffix.lower() == ".svg":
        from qrcode.image.svg import SvgPathImage

        image = qrcode.make(data, image_factory=SvgPathImage)
    else:
        image = qrcode.make(data)
    with path.open("wb") as fh:
        image.save(fh)
    return "qrcode"


def qr_terminal(data: str) -> str:
    """``data`` as a QR code drawn with text, for printing to a terminal."""
    import io

    try:
        segno = _segno()
    except ImportError:
        pass
    else:
        out = io.StringIO()
        segno.make(data, error="m").terminal(out=out, compact=True)
        return out.getvalue()
    try:
        import qrcode
    except ImportError:
        raise QrUnavailable(_INSTALL_HINT) from None
    from qrcode.constants import ERROR_CORRECT_M

    out = io.StringIO()
    code = qrcode.QRCode(error_correction=ERROR_CORRECT_M)
    code.add_data(data)
    code.print_ascii(out=out)
    return out.getvalue()


_INSTALL_HINT = (
    "a QR code needs the segno (or qrcode) library: install swapsack[qr], "
    "or segno into swapsack's environment"
)


def margin_text(fraction: Decimal) -> str:
    """``0.02`` as ``+2%``, ``-0.005`` as ``-0.5%``."""
    sign = "-" if fraction < 0 else "+"
    return f"{sign}{plain_decimal(abs(fraction) * 100)}%"
