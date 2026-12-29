"""Command-line interface for swapsack.

PYTHON_ARGCOMPLETE_OK — argcomplete's global completion hook only completes a
console script whose entry-point module carries this marker in its first 1024
bytes, so keep it near the top. (Completion also works without that hook, via
the files hatch_build.py ships; see README.)

Commands: init / add-hd / add-raw / list / address / balance / quote / swap /
send / status. Swaps and sends default to a dry run that builds + verifies +
prints without broadcasting; ``--confirm`` is required to actually send funds.

bitcoinlib-backed adapters are imported lazily inside handlers so simple
invocations (and argument-parsing tests) stay light.
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import functools
import getpass
import json
import os
import string
import sys
import time
from collections.abc import Callable, Collection, Iterable
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation
from pathlib import Path
from typing import TYPE_CHECKING

from swapsack.addresses import (
    canonical_address,
    is_evm_chain,
    parse_payment_uri,
    validate_destination_address,
)
from swapsack.chains.coins import Utxo, cpfp_surcharge
from swapsack.chains.history import DEFAULT_TX_LIMIT
from swapsack.cow import DEFAULT_COW_TOLERANCE_BPS
from swapsack.keystore import HdKey, Keystore
from swapsack.net import HTTP_ERRORS, HostUnreachable
from swapsack.swap import (
    DEFAULT_TOLERANCE_BPS,
    BroadcastError,
    Prepared,
    SwapAborted,
    SwapRequest,
    TxFailed,
    execute_swap,
    explain_quote_error,
    is_tolerance_rejection,
    prepare_swap,
    require_lp_withdraw_open,
)
from swapsack.thorchain import THORCHAIN_UNIT, asset_unit
from swapsack.verify import DEFAULT_MAX_FEE, OP_RETURN_MAX_BYTES

if TYPE_CHECKING:  # types only — the chain adapters stay lazily imported below
    from swapsack.chains.base import TxEntry, TxSummary
    from swapsack.chains.eth import EvmTx
    from swapsack.pricefeed import PriceRef
    from swapsack.verify import DecodedEvmVaultCall, DecodedVaultSwap

# The finest base unit across all supported assets (CACAO's 1e10) — the
# parse-time floor for --amount; the per-asset floor lives in _base_units.
FINEST_UNIT = 10**10

try:
    from swapsack._version import __version__
except ImportError:  # not built yet (e.g. running from a fresh checkout)
    __version__ = "0+unknown"

DEFAULT_KEYSTORE = "~/.config/swapsack/keystore.json"
DEFAULT_CONFIG = "~/.config/swapsack/config.toml"
# UTXO fee target when nothing overrides it: the cheaper end of near-next-block
# inclusion (block 1 is the priciest tier; 2 usually matches it but never costs
# more). Deliberately fast — a 6-block target surprised an impatient user with a
# ~30-min-stuck swap. Override per-run with --fee-blocks, or set a personal
# default in config.toml ([fees] target_blocks). Higher = cheaper & slower.
DEFAULT_FEE_BLOCKS = 2
# Per-chain account/change derivation paths live on the adapter classes (see
# the UTXO registry below); the CLI reads them off the built adapter so it can
# never scan or send change on a path that drifts from the adapter's own.
BTC_RECEIVE_PATH = "m/84'/0'/0'/0/0"
MAX_FEE_HELP = (
    "max UTXO-chain fee in 1e-8 base units (BTC sats, DASH duffs; default "
    f"{DEFAULT_MAX_FEE}, or 50000000 = 0.5 ADA for ADA)"
)
ASSET = {
    "BTC": "BTC.BTC",
    "ETH": "ETH.ETH",
    "TRX": "TRON.TRX",
    "USDT-TRON": "TRON.USDT-TR7NHQJEKQXGTCI8Q8ZY4PL8OTSZGJLJ6T",
    "USDT-ETH": "ETH.USDT-0XDAC17F958D2EE523A2206206994597C13D831EC7",
    "USDC-ETH": "ETH.USDC-0XA0B86991C6218B36C1D19D4A2E9EB0CE3606EB48",
    "DASH": "DASH.DASH",  # Maya-only pool; hold/bal/send/sweep; see docs/dash.md
    "ZEC": "ZEC.ZEC",  # THOR + Maya; t-addr hold/bal/send/sweep; see docs/zcash.md
    # Destination-only (no source/hold yet): pay an external --dest address.
    "LTC": "LTC.LTC",
    "DOGE": "DOGE.DOGE",
    "BCH": "BCH.BCH",
    "ATOM": "GAIA.ATOM",  # Cosmos Hub; THORChain names the chain GAIA
    "XRP": "XRP.XRP",  # classic r… addresses only — no destination tag, see below
    # Maya-only; hold/bal/send/sweep/from/LP. Our base address is too long for
    # an OP_RETURN memo, so BTC/DASH/ZEC cannot pay it — see docs/cardano.md.
    "ADA": "ADA.ADA",
    "ETH-ARB": "ARB.ETH",  # Maya-only: native ETH on Arbitrum, not the ARB token
    # Avalanche C-Chain only (the X-/P-Chain address form is refused — a payout
    # could never credit it). THORChain-only: Maya has no AVAX pools.
    "AVAX": "AVAX.AVAX",
    # The same dollar, somewhere cheaper to use than ETH mainnet. Each chain
    # has its own USDC contract, so these are not interchangeable strings.
    "USDC-AVAX": "AVAX.USDC-0XB97EF9EF8734C71904D8002F8B6BC66DD9C48A6E",
    "USDT-AVAX": "AVAX.USDT-0X9702230A8EA53601F5CD2DC00FDBC13D4DF4A8C7",
    "USDC-ARB": "ARB.USDC-0XAF88D065E77C8CC2239327C5EDB3A432268E5831",  # Maya-only
    # BNB Smart Chain, THORChain-only. Its USDT/USDC are 18-decimal BEP-20s,
    # unlike the 6-decimal namesakes above (see chains/bsc.py).
    "BNB": "BSC.BNB",
    "USDT-BSC": "BSC.USDT-0X55D398326F99059FF775485246999027B3197955",
    "USDC-BSC": "BSC.USDC-0X8AC76A51CC950D9822D68B83FE1AD97B32CD580D",
    "CACAO": "MAYA.CACAO",  # Maya native asset; 1e10 decimals; see docs/cacao.md
    "RUNE": "THOR.RUNE",  # THORChain native asset (Cosmos MsgSend/MsgDeposit)
}

# Pool asset -> the wallet key that prices it ("ETH.USDC-0X…" -> "USDC-ETH"),
# so `balance` can value an LP position. Derived from ASSET rather than typed
# out again: a second table is a second thing to forget to update.
_POOL_ASSET_KEYS: dict[str, str] = {pool: key for key, pool in ASSET.items()}

# `balance --unit` choices. Named here (not imported at module scope) because
# argparse needs them while building the parser; pricefeed.unit_for does the
# actual resolution.
_UNIT_NAMES = ("EUR", "USD", "USDT", "USDC", "BTC", "ETH", "SATS")


# --- config helpers ---------------------------------------------------------


def _keystore_path(args: argparse.Namespace) -> Path:
    return Path(
        args.keystore or os.environ.get("SWAPSACK_KEYSTORE") or DEFAULT_KEYSTORE
    ).expanduser()


@functools.cache
def _config() -> dict:
    """Load the TOML config file once, or ``{}`` if it is absent or unreadable.

    Best-effort like the rest of the CLI's config: a missing or malformed file
    yields defaults rather than an error, so the wallet still works out of the
    box. Path is ``$SWAPSACK_CONFIG`` or ``~/.config/swapsack/config.toml``.

    A file that exists but cannot be parsed is *warned* about, though. Failing
    soft is right — a config typo should not stand between you and a spend —
    but failing silently would quietly revert settings the user believes are in
    force, and for ``[fees] target_blocks`` that means paying the faster,
    pricier default without being told. An absent file is the normal state and
    says nothing.
    """
    import tomllib

    path = Path(os.environ.get("SWAPSACK_CONFIG") or DEFAULT_CONFIG).expanduser()
    try:
        with path.open("rb") as fh:
            return tomllib.load(fh)
    except FileNotFoundError:
        return {}
    except (OSError, tomllib.TOMLDecodeError) as exc:
        print(
            f"warning: ignoring config {path}: {exc}; using defaults",
            file=sys.stderr,
        )
        return {}


def _fee_blocks(args: argparse.Namespace) -> int:
    """UTXO fee target in blocks: ``--fee-blocks`` > ``$SWAPSACK_FEE_BLOCKS`` >
    config ``[fees] target_blocks`` > :data:`DEFAULT_FEE_BLOCKS`.

    Lower targets a nearer block (faster, pricier). A non-positive or
    unparseable value anywhere falls through to the next source rather than
    building a zero-fee (unrelayable) tx — including a ``[fees]`` that is not a
    table at all, which is a config typo rather than a reason to crash.
    """
    fees = _config().get("fees")
    candidates = (
        getattr(args, "fee_blocks", None),
        os.environ.get("SWAPSACK_FEE_BLOCKS"),
        fees.get("target_blocks") if isinstance(fees, dict) else None,
    )
    for value in candidates:
        if value is None:
            continue
        try:
            blocks = int(value)
        except (TypeError, ValueError):
            continue
        if blocks > 0:
            return blocks
    return DEFAULT_FEE_BLOCKS


def _passphrase(*, confirm: bool = False) -> str:
    pw = os.environ.get("SWAPSACK_PASSPHRASE")
    # An *unset* variable means "ask me"; a set-but-empty one means the keystore
    # deliberately has no passphrase (a dedicated test/automation wallet), which
    # must not silently fall through to a prompt there is no terminal for.
    if pw is not None:
        return pw
    pw = getpass.getpass("Keystore passphrase: ")
    if confirm and getpass.getpass("Repeat passphrase: ") != pw:
        raise SystemExit("passphrases do not match")
    return pw


def _btc_adapter(args: argparse.Namespace, passphrase: str = ""):  # noqa: ANN202
    from swapsack.chains.btc import DEFAULT_ESPLORA_NODES, BtcAdapter

    # A named endpoint is used alone — see DEFAULT_ESPLORA_NODES on why the
    # default is a list and an override is not.
    url = args.esplora or os.environ.get("SWAPSACK_ESPLORA") or DEFAULT_ESPLORA_NODES
    return BtcAdapter(url, bip39_passphrase=passphrase)


def _eth_adapter(args: argparse.Namespace, passphrase: str = ""):  # noqa: ANN202
    from swapsack.chains.eth import DEFAULT_RPC, EthAdapter

    url = (
        getattr(args, "eth_rpc", None)
        or os.environ.get("SWAPSACK_ETH_RPC")
        or DEFAULT_RPC
    )
    return EthAdapter(url, bip39_passphrase=passphrase)


def _arb_adapter(args: argparse.Namespace, passphrase: str = ""):  # noqa: ANN202
    from swapsack.chains.arb import DEFAULT_ARB_RPC, ArbAdapter

    url = (
        getattr(args, "arb_rpc", None)
        or os.environ.get("SWAPSACK_ARB_RPC")
        or DEFAULT_ARB_RPC
    )
    return ArbAdapter(url, bip39_passphrase=passphrase)


def _avax_adapter(args: argparse.Namespace, passphrase: str = ""):  # noqa: ANN202
    from swapsack.chains.avax import DEFAULT_AVAX_RPC, AvaxAdapter

    url = (
        getattr(args, "avax_rpc", None)
        or os.environ.get("SWAPSACK_AVAX_RPC")
        or DEFAULT_AVAX_RPC
    )
    return AvaxAdapter(url, bip39_passphrase=passphrase)


def _bsc_adapter(args: argparse.Namespace, passphrase: str = ""):  # noqa: ANN202
    from swapsack.chains.bsc import DEFAULT_BSC_RPC, BscAdapter

    url = (
        getattr(args, "bsc_rpc", None)
        or os.environ.get("SWAPSACK_BSC_RPC")
        or DEFAULT_BSC_RPC
    )
    return BscAdapter(url, bip39_passphrase=passphrase)


# The spendable EVM chains. They dispatch identically (derive one address ->
# nonce+fees -> build -> gate -> broadcast) and differ only in their adapter, so
# this registry replaces what were `chain == "ETH"` branches in cmd_send,
# cmd_swap and _liquidity.
_EVM_ADAPTERS = {
    "ETH": _eth_adapter,
    "ARB": _arb_adapter,
    "AVAX": _avax_adapter,
    "BSC": _bsc_adapter,
}


def _tron_adapter(args: argparse.Namespace, passphrase: str = ""):  # noqa: ANN202
    from swapsack.chains.tron import DEFAULT_TRON_API, DEFAULT_TRONGRID, TronAdapter

    url = (
        getattr(args, "tron_api", None)
        or os.environ.get("SWAPSACK_TRON_API")
        or DEFAULT_TRON_API
    )
    history_url = (
        getattr(args, "trongrid_api", None)
        or os.environ.get("SWAPSACK_TRONGRID")
        or DEFAULT_TRONGRID
    )
    return TronAdapter(url, bip39_passphrase=passphrase, history_url=history_url)


DASH_API_HELP = (
    "Dash Insight API URL, or a Blockbook one ending in /api/v2; used alone "
    "instead of the default pair ($SWAPSACK_DASH_API)"
)


def _dash_adapter(args: argparse.Namespace, passphrase: str = ""):  # noqa: ANN202
    from swapsack.chains.dash import DEFAULT_DASH_NODES, DashAdapter

    # A named endpoint is used alone, as for --esplora (see DEFAULT_DASH_NODES).
    url = (
        getattr(args, "dash_api", None)
        or os.environ.get("SWAPSACK_DASH_API")
        or DEFAULT_DASH_NODES
    )
    return DashAdapter(url, bip39_passphrase=passphrase)


def _zec_adapter(args: argparse.Namespace, passphrase: str = ""):  # noqa: ANN202
    from swapsack.chains.zcash import DEFAULT_ZEC_LWD, ZecAdapter

    url = (
        getattr(args, "zec_lwd", None)
        or os.environ.get("SWAPSACK_ZEC_LWD")
        or DEFAULT_ZEC_LWD
    )
    return ZecAdapter(url, bip39_passphrase=passphrase)


def _ada_adapter(args: argparse.Namespace, passphrase: str = ""):  # noqa: ANN202
    from swapsack.chains.cardano import DEFAULT_ADA_API, AdaAdapter

    url = (
        getattr(args, "ada_api", None)
        or os.environ.get("SWAPSACK_ADA_API")
        or DEFAULT_ADA_API
    )
    return AdaAdapter(url, bip39_passphrase=passphrase)


# The UTXO chains dispatch identically (scan -> build -> gate -> broadcast),
# differing only in their adapter; this one registry replaces what used to be
# parallel BTC/DASH/ZEC if/elif chains in cmd_swap, cmd_send and _liquidity.
# Account/change derivation paths ride on the adapter class, so nothing here
# restates them.
_UTXO_ADAPTERS = {
    "BTC": _btc_adapter,
    "DASH": _dash_adapter,
    "ZEC": _zec_adapter,
    "ADA": _ada_adapter,  # memo in CIP-20 metadata, not an OP_RETURN
}
# `history` also reads these account chains, whose single address needs no gap
# scan. Kept apart from `_UTXO_ADAPTERS` so a patch of that registry still
# reaches every UTXO dispatch.
_HISTORY_ADAPTERS = {"TRX": _tron_adapter}


def _maya_adapter(args: argparse.Namespace, passphrase: str = ""):  # noqa: ANN202
    from swapsack.chains.maya import DEFAULT_MAYANODE, MayaAdapter

    url = (
        getattr(args, "maya_api", None)
        or os.environ.get("SWAPSACK_MAYA_API")
        or DEFAULT_MAYANODE
    )
    return MayaAdapter(url, bip39_passphrase=passphrase)


def _thor_adapter(args: argparse.Namespace, passphrase: str = ""):  # noqa: ANN202
    from swapsack.chains.thor import DEFAULT_THORNODE, ThorAdapter

    url = (
        getattr(args, "thornode", None)
        or os.environ.get("SWAPSACK_THORNODE")
        or DEFAULT_THORNODE
    )
    return ThorAdapter(url, bip39_passphrase=passphrase)


def _wallet_adapters(args: argparse.Namespace, passphrase: str = "") -> list:  # noqa: ANN201
    """Adapters whose balances `balance` reports — add a chain here and it scales."""
    return [
        _btc_adapter(args, passphrase),
        _eth_adapter(args, passphrase),
        _arb_adapter(args, passphrase),
        _avax_adapter(args, passphrase),
        _tron_adapter(args, passphrase),
        _bsc_adapter(args, passphrase),
        _dash_adapter(args, passphrase),
        _zec_adapter(args, passphrase),
        _ada_adapter(args, passphrase),
        _maya_adapter(args, passphrase),
        _thor_adapter(args, passphrase),
    ]


def _load_keystore(path: Path | str, passphrase: str) -> Keystore:
    """Load a keystore and surface the v1->v2 passphrase-strip warning.

    ``Keystore.load`` is deliberately silent (a library layer) and only records
    which HD keys lost a stored BIP-39 passphrase in the migration; the
    user-facing warning belongs here, at the CLI boundary. The strip itself is
    intentional (v1 never applied the passphrase, so funds sit at empty-
    passphrase addresses), but the next save erases the secret permanently.
    """
    keystore = Keystore.load(path, passphrase)
    if keystore.stripped_passphrase_labels:
        labels = ", ".join(keystore.stripped_passphrase_labels)
        _warn(
            f"dropping the stored BIP-39 passphrase from HD key(s) {labels}:",
            "this v1 keystore never applied it to derivation, so your funds sit "
            "at empty-passphrase addresses",
            "the next save upgrades to v2 and discards the passphrase "
            "permanently — note it down now if you need it elsewhere",
            "(re-add with `add-hd --bip39-passphrase` to actually use it)",
        )
    return keystore


def _load_mnemonic(args: argparse.Namespace) -> tuple[str, str]:
    """Return ``(mnemonic, bip39_passphrase)`` for the selected HD key.

    The BIP-39 passphrase is ``""`` when the key has none (and always ``""`` for
    a v1 keystore, where it was stripped on load — see keystore.ENVELOPE_VERSION).
    """
    keystore = _load_keystore(_keystore_path(args), _passphrase())
    for entry in keystore.entries:
        if isinstance(entry, HdKey) and (args.key is None or entry.label == args.key):
            passphrase = entry.passphrase.reveal() if entry.passphrase else ""
            return entry.mnemonic.reveal(), passphrase
    raise SystemExit("no matching HD key in keystore")


def _liquidity_client(args: argparse.Namespace):  # noqa: ANN202 (ThorchainClient)
    """The backend client for an LP op (thorchain or its fork maya)."""
    from swapsack.backends import get_backend

    return get_backend(getattr(args, "backend", "thorchain")).client


def _warn(header: str, *bullets: str) -> None:
    """Print a warning header followed by indented bullet lines (to stderr)."""
    print(header, file=sys.stderr)
    for bullet in bullets:
        print(f"  - {bullet}", file=sys.stderr)


# --- handlers ---------------------------------------------------------------


def cmd_init(args: argparse.Namespace) -> int:
    path = _keystore_path(args)
    if path.exists() and not args.force:
        print(f"{path} already exists; use --force to overwrite", file=sys.stderr)
        return 1
    path.parent.mkdir(parents=True, exist_ok=True)
    Keystore().save(path, _passphrase(confirm=True))
    print(f"created empty keystore at {path}")
    return 0


def cmd_add_hd(args: argparse.Namespace) -> int:
    path = _keystore_path(args)
    pw = _passphrase()
    keystore = _load_keystore(path, pw)
    if args.generate:
        from swapsack.chains.btc import generate_mnemonic

        mnemonic = generate_mnemonic()
    else:
        mnemonic = args.mnemonic or getpass.getpass("BIP39 mnemonic: ")
    keystore.add_hd(args.label, mnemonic, passphrase=args.bip39_passphrase or None)
    keystore.save(path, pw)
    print(f"added HD key {args.label!r}")
    if args.generate:
        from swapsack.chains.btc import BtcAdapter

        print(
            "BTC receive address:",
            BtcAdapter(bip39_passphrase=args.bip39_passphrase or "").derive_address(
                mnemonic, BTC_RECEIVE_PATH
            ),
        )
        print(
            "the new seed is stored ENCRYPTED in the keystore; back up the keystore "
            "file + passphrase.\nto reveal the words (do it privately): "
            f"swapsack show-seed --key {args.label}"
        )
    return 0


def cmd_show_seed(args: argparse.Namespace) -> int:
    keystore = _load_keystore(_keystore_path(args), _passphrase())
    for entry in keystore.entries:
        if isinstance(entry, HdKey) and (args.key is None or entry.label == args.key):
            print(entry.mnemonic.reveal())
            if entry.passphrase is not None:
                # Back up the BIP-39 passphrase too — without it the words derive
                # a different (empty-passphrase) wallet.
                print(f"BIP39 passphrase: {entry.passphrase.reveal()}")
            return 0
    raise SystemExit("no matching HD key in keystore")


def cmd_add_raw(args: argparse.Namespace) -> int:
    path = _keystore_path(args)
    pw = _passphrase()
    keystore = _load_keystore(path, pw)
    secret = args.secret or getpass.getpass("private key: ")
    keystore.add_raw(args.label, args.chain, secret)
    keystore.save(path, pw)
    print(f"added raw {args.chain} key {args.label!r}")
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    keystore = _load_keystore(_keystore_path(args), _passphrase())
    for entry in keystore.entries:
        chain = getattr(entry, "chain", "")
        print(f"{entry.label}\t{entry.kind}\t{chain}")
    return 0


def cmd_address(args: argparse.Namespace) -> int:
    from swapsack.chains.arb import ArbAdapter
    from swapsack.chains.avax import AvaxAdapter
    from swapsack.chains.bsc import BscAdapter
    from swapsack.chains.btc import BtcAdapter
    from swapsack.chains.cardano import AdaAdapter
    from swapsack.chains.dash import DashAdapter
    from swapsack.chains.eth import EthAdapter
    from swapsack.chains.maya import MayaAdapter
    from swapsack.chains.thor import ThorAdapter
    from swapsack.chains.tron import TronAdapter
    from swapsack.chains.zcash import ZecAdapter

    mnemonic, passphrase = _load_mnemonic(args)
    print(
        "BTC: ",
        BtcAdapter(bip39_passphrase=passphrase).derive_address(
            mnemonic, BTC_RECEIVE_PATH
        ),
    )
    print("ETH: ", EthAdapter(bip39_passphrase=passphrase).derive_address(mnemonic))
    # Every EVM chain shares one derived address; printed per chain anyway so
    # `address` answers "where do I receive ARB/BSC funds" without the reader
    # having to know that.
    print(
        "ARB: ",
        ArbAdapter(bip39_passphrase=passphrase).derive_address(mnemonic),
        "(same EVM address as ETH)",
    )
    print(
        "AVAX:",
        AvaxAdapter(bip39_passphrase=passphrase).derive_address(mnemonic),
        "(same EVM address as ETH; C-Chain)",
    )
    print(
        "BSC: ",
        BscAdapter(bip39_passphrase=passphrase).derive_address(mnemonic),
        "(same EVM address as ETH)",
    )
    print("TRON:", TronAdapter(bip39_passphrase=passphrase).derive_address(mnemonic))
    print("DASH:", DashAdapter(bip39_passphrase=passphrase).derive_address(mnemonic))
    print("ZEC: ", ZecAdapter(bip39_passphrase=passphrase).derive_address(mnemonic))
    print("ADA: ", AdaAdapter(bip39_passphrase=passphrase).derive_address(mnemonic))
    print("MAYA:", MayaAdapter(bip39_passphrase=passphrase).derive_address(mnemonic))
    print("THOR:", ThorAdapter(bip39_passphrase=passphrase).derive_address(mnemonic))
    print(
        "ATOM:",
        _derive_gaia(mnemonic, passphrase),
        "(receive-only: swapsack cannot spend it)",
    )
    return 0


class _AmountText(str):
    """An ``--amount`` naming a unit (``100EUR``); resolved once the asset is known."""


class AmountProblem(ValueError):
    """An ``--amount``/``--margin`` combination that cannot be turned into an amount."""


def _fiat_prices(asset_key: str, currency: str) -> dict[str, Decimal]:
    """``{source: price of one asset_key in currency}`` from every source that has one.

    CoinGecko, Coinbase and CoinPaprika are asked independently; a source that
    fails or has no price is left out with a note, and the caller decides how
    many it needs. A precious metal (XAU, …) is priced by CoinGecko where it
    can, and as a cross rate: Coinbase's and CoinPaprika's USD price over the
    metal's, each paired with its own metal source. With one metal source
    there is one cross rate, over the mean of the two USD prices (which must
    agree): two crosses over the same metal price would agree with each
    other whatever that price is, and pass for two sources.
    """
    from swapsack import pricefeed as pf
    from swapsack.payreq import PriceProblem, combine_prices

    errors = (*HTTP_ERRORS, OSError, KeyError, ValueError, TypeError, ArithmeticError)
    unit = currency.upper()
    metal = unit in pf.METALS

    def ask(name: str, fetch: Callable[[], Decimal | None]) -> Decimal | None:
        try:
            return fetch()
        except errors as exc:
            reason = exc or type(exc).__name__
            print(f"note: no {name} price ({reason})", file=sys.stderr)
            return None

    def gecko(vs: str) -> Decimal | None:
        ref = _price_refs((asset_key,)).get(asset_key)
        if ref is None:
            return None
        with pf.PriceFeed(timeout=5.0) as feed:
            spot = feed.spot(list(ref.coin_ids), vs=(vs.lower(),))
        return Decimal(str(ref.price(spot, vs.lower())))

    def coinbase(vs: str) -> Decimal | None:
        with pf.CoinbaseRates(timeout=5.0) as rates:
            return rates.rates(asset_key.split("-", 1)[0]).get(vs)

    def paprika(vs: str) -> Decimal | None:
        coin_id = pf.COINPAPRIKA_IDS.get(asset_key)
        if coin_id is None:
            return None
        with pf.CoinPaprikaRates(timeout=5.0) as client:
            return client.price(coin_id, vs)

    def metal_usd(client: type) -> Decimal | None:
        with client(timeout=5.0) as source:
            return source.usd_price(unit)

    prices: dict[str, Decimal] = {}
    if not metal or unit in pf.COINGECKO_METALS:
        price = ask(pf.SOURCE, lambda: gecko(unit))
        if price is not None:
            prices[pf.SOURCE] = price
    if not metal:
        for name, fetch in ((pf.COINBASE, coinbase), (pf.COINPAPRIKA, paprika)):
            price = ask(name, lambda fetch=fetch: fetch(unit))
            if price is not None:
                prices[name] = price
        return prices
    legs = {
        name: ask(name, lambda client=client: metal_usd(client))
        for name, client in ((pf.GOLDAPI, pf.GoldApi), (pf.SWISSQUOTE, pf.Swissquote))
    }
    legs = {name: usd for name, usd in legs.items() if usd is not None}
    if not legs:
        print(f"note: no {unit} price in USD from any metal source", file=sys.stderr)
        return prices
    usd = {
        name: ask(name, lambda fetch=fetch: fetch("USD"))
        for name, fetch in ((pf.COINBASE, coinbase), (pf.COINPAPRIKA, paprika))
    }
    usd = {name: price for name, price in usd.items() if price is not None}
    if len(legs) == 2:
        # Coinbase takes gold-api, CoinPaprika Swissquote: two crosses that
        # share no price.
        pairs = ((pf.COINBASE, pf.GOLDAPI), (pf.COINPAPRIKA, pf.SWISSQUOTE))
        for name, leg in pairs:
            if name in usd:
                prices[f"{name}/{leg}"] = usd[name] / legs[leg]
        return prices
    ((leg, metal_price),) = legs.items()
    if usd:
        try:
            coin_usd = combine_prices(usd, require=1)
        except PriceProblem as exc:
            print(f"note: no cross rate over {leg} ({exc})", file=sys.stderr)
            return prices
        prices[f"{'+'.join(usd)}/{leg}"] = coin_usd / metal_price
    return prices


def _resolve_amount(
    args: argparse.Namespace, asset_key: str, *, receiving: bool
) -> tuple[Decimal | str | None, list[str]]:
    """Turn ``--amount`` and ``--margin``/``--my-margin`` into an amount of the asset.

    Returns the amount (None when no ``--amount`` was given, ``"max"`` for a
    sweep) and lines describing any conversion. A currency amount is converted
    at the mean of the price sources: a send needs two that agree, a request
    makes do with one (it signs nothing). The result is rounded in my favour:
    up for a request, down for a send. A plain amount with no margin is
    returned untouched.

    Raises :class:`AmountProblem` for what cannot be resolved.
    """
    from swapsack.payreq import (
        AmountSpec,
        PriceProblem,
        apply_margin,
        asset_decimals,
        combine_prices,
        margin_text,
        parse_amount_spec,
        plain_decimal,
        quantize,
    )

    margin = getattr(args, "margin", None)
    my_margin = getattr(args, "my_margin", None)
    has_margin = margin is not None or my_margin is not None
    raw = args.amount
    if raw is None:
        if has_margin:
            raise AmountProblem("a margin needs an --amount to apply to")
        return None, []
    if raw == "max":
        if has_margin:
            raise AmountProblem("--amount max takes no margin")
        return "max", []
    if isinstance(raw, Decimal):
        spec = AmountSpec(raw)
    else:
        try:
            spec = parse_amount_spec(str(raw), asset_key)
        except ValueError as exc:
            raise AmountProblem(str(exc)) from None
        if spec == "max":
            raise AmountProblem("--amount max takes no margin")
    if spec.unit is None:
        try:
            # The same checks as a bare number: "0.00000000001BTC" is no
            # more sendable than "0.00000000001".
            _amount(format(spec.value, "f"))
        except argparse.ArgumentTypeError as exc:
            raise AmountProblem(str(exc)) from None
        if not has_margin:
            return spec.value, []

    lines: list[str] = []
    value = spec.value
    described = f"{plain_decimal(value)} {spec.unit or asset_key}"
    if spec.unit is not None:
        if not getattr(args, "price_check", True):
            raise AmountProblem(
                f"an amount in {spec.unit} needs a price lookup: drop "
                f"--no-price-check, or give the amount in {asset_key}"
            )
        prices = _fiat_prices(asset_key, spec.unit)
        try:
            one_ok = receiving or getattr(args, "accept_one_source", False)
            price = combine_prices(prices, require=1 if one_ok else 2)
        except PriceProblem as exc:
            raise AmountProblem(
                f"cannot convert {described} to {asset_key}: {exc}"
            ) from None
        if len(prices) == 1:
            lines.append(
                f"note:    only {next(iter(prices))} has a price; it is not "
                "cross-checked against a second source"
            )
        sources = ", ".join(f"{s} {_price_text(p)}" for s, p in prices.items())
        when = time.strftime("%Y-%m-%d %H:%M %Z")
        lines.append(
            f"rate:    {_price_text(price)} {spec.unit}/{asset_key} "
            f"(mean of {sources}; {when})"
        )
        value = value / price
    adjusted = apply_margin(
        value, receiving=receiving, margin=margin, my_margin=my_margin
    )
    if has_margin:
        # From what was typed, not adjusted / value - 1, which carries the
        # division's rounding noise into the line the user confirms.
        if margin is None:
            margin = my_margin if receiving else -my_margin
        described += f" {margin_text(margin)}"
    amount = quantize(adjusted, asset_decimals(asset_key), receiving=receiving)
    if amount <= 0:
        raise AmountProblem(f"{described} rounds to nothing in {asset_key}")
    lines.append(f"amount:  {plain_decimal(amount)} {asset_key} = {described}")
    return amount, lines


def _price_text(price: Decimal) -> str:
    """A price with at least six significant digits, and at least two decimals.

    ``.2f`` alone shows TRX at 0.2537 EUR as 0.25, too coarse to check a
    conversion against.
    """
    from swapsack.payreq import plain_decimal

    places = max(2, 5 - price.adjusted())
    return plain_decimal(price.quantize(Decimal(1).scaleb(-places)))


def cmd_create_request(args: argparse.Namespace) -> int:
    from swapsack.payreq import (
        QrUnavailable,
        carries_label,
        payment_uri,
        plain_decimal,
        qr_terminal,
        write_qr,
    )

    chain = ASSET[args.asset].split(".", 1)[0]
    if chain in _UTXO_ADAPTERS and not args.reuse:
        print(
            f"swapsack has one receive address on {chain}, and every request "
            "hands out the same one, which links all your payments on-chain. "
            "Pass --reuse to accept that.",
            file=sys.stderr,
        )
        return 2
    try:
        amount, lines = _resolve_amount(args, args.asset, receiving=True)
    except AmountProblem as exc:
        print(f"amount: {exc}", file=sys.stderr)
        return 2
    if amount == "max":
        print("amount: a request needs an amount, not max", file=sys.stderr)
        return 2
    mnemonic, passphrase = _load_mnemonic(args)
    address = _derive_destination_address(chain, mnemonic, passphrase)
    if address is None:
        print(f"this wallet has no {args.asset} receive address", file=sys.stderr)
        return 2
    uri = payment_uri(
        args.asset, address, amount, label=args.label, message=args.message
    )
    if uri is None and amount is not None:
        if not any(line.startswith("amount:") for line in lines):
            lines.append(f"amount:  {plain_decimal(amount)} {args.asset}")
        lines.append(
            f"note:    {args.asset} has no payment URI that wallets agree on, so "
            "the address is all the QR code holds; tell the payer the amount"
        )
    elif (args.label or args.message) and not carries_label(args.asset):
        lines.append(
            f"note:    a {args.asset} payment URI cannot carry --label or "
            "--message (BIP21 only), so they are left out"
        )
    # With nothing to ask for, the bare address is the request: it is what
    # the user asked to see, and every wallet can read it.
    data = uri if uri and (amount or args.label or args.message) else address
    try:
        if args.qr_out:
            write_qr(data, args.qr_out)
            lines.append(f"qr:      {args.qr_out}")
        if args.qr_terminal:
            lines.append(qr_terminal(data).rstrip("\n"))
    except QrUnavailable as exc:
        print(exc, file=sys.stderr)
        return 2
    for line in lines:
        print(line, file=sys.stderr)
    print(data)
    return 0


def cmd_balance(args: argparse.Namespace) -> int:
    """Collect every row first, then print one aligned (and priced) sheet.

    Rows used to print as they arrived, which is why they could not be aligned:
    the column widths — and the total — are only known once every chain has
    answered. The wait is the same; progress moves to stderr so the sheet on
    stdout stays a sheet.
    """
    from swapsack.backends import default_backends
    from swapsack.report import Row, balance_row, render

    print(
        "checking balances (the BTC address scan can take ~10s):",
        file=sys.stderr,
        flush=True,
    )
    mnemonic, passphrase = _load_mnemonic(args)
    backends = default_backends()
    # Derived once, then handed to every LP probe: a symmetric position is filed
    # under the protocol-chain address, not the asset address (see below).
    protocol_addresses = _protocol_lp_addresses(mnemonic, passphrase)
    rows: list = []
    # (backend name, position, asset per RUNE/CACAO) for `--lp-yield`, and
    # {backend name: addresses probed}, where it looks for withdrawn ones
    # unless `--no-lp-withdrawn` keeps those addresses from Midgard.
    found: list = []
    probed: dict | None = (
        {}
        if getattr(args, "lp_yield", False) and getattr(args, "lp_withdrawn", True)
        else None
    )
    try:
        for adapter in _wallet_adapters(args, passphrase):
            print(f" {adapter.chain}", end="", file=sys.stderr, flush=True)
            with adapter:
                try:
                    report = adapter.wallet_balance(mnemonic)
                except (
                    *HTTP_ERRORS,
                    RuntimeError,
                    KeyError,
                    ValueError,
                    IndexError,
                ) as exc:
                    print(
                        f"\n{adapter.chain}: balance unavailable ({exc})",
                        file=sys.stderr,
                    )
                    # Keep the chain on the sheet with an unknown amount rather
                    # than dropping it: stdout would otherwise carry a total
                    # computed as if it held nothing, and stderr is easy to
                    # lose to a redirect or scrollback.
                    rows.append(
                        Row(
                            label=adapter.chain,
                            amount=0.0,
                            note=f"balance unavailable ({exc})",
                            unavailable=True,
                        )
                    )
                    continue
                rows.append(balance_row(report))
                pool_backend = _POOL_BACKENDS.get(adapter.chain)
                if pool_backend is not None:
                    _report_protocol_pool(
                        backends, pool_backend, protocol_addresses, rows
                    )
                # Adapters flag where their pools live: () = pool-less (BSC: no
                # pools anywhere; CACAO: the settlement asset has no pool of
                # itself), a backend-name tuple = only there (DASH: Maya-only —
                # THORChain answers the probe with a 500, not a clean 404), and
                # None/absent = every backend. Probing a backend that cannot
                # host the pool is wasted round-trips at best and noise at worst.
                lp_backends = getattr(adapter, "lp_backends", None)
                lp_targets = (
                    backends
                    if lp_backends is None
                    else [b for b in backends if b.name in lp_backends]
                )
                if lp_backends != ():
                    _report_liquidity(
                        lp_targets,
                        adapter.asset,
                        report.addresses,
                        protocol_addresses,
                        rows,
                        found=found,
                        probed=probed,
                    )
                # A token's balance and that token's LP position are emitted
                # together, in that order. The sheet indents an LP line under
                # the row above it and keeps that row alive at zero so the
                # position never dangles — so emitting every balance and then
                # every position would file each position under the wrong
                # token, and protect the wrong row from collapsing.
                for token_row, pool_asset in _token_rows_with_pools(adapter, mnemonic):
                    if token_row is not None:
                        rows.append(token_row)
                    if lp_backends != ():
                        _report_liquidity(
                            lp_targets,
                            pool_asset,
                            report.addresses,
                            protocol_addresses,
                            rows,
                            found=found,
                            probed=probed,
                        )
    finally:
        print(file=sys.stderr, flush=True)  # close the progress line
        for backend in backends:
            backend.client.close()
    unit, prices = _sheet_prices(args, rows)
    for line in render(
        rows, unit=unit, prices=prices, show_zeros=getattr(args, "zeros", False)
    ):
        print(line)
    if getattr(args, "lp_yield", False):
        from swapsack import pricecache

        conf = _config().get("prices", {})
        limit = getattr(args, "max_price_requests", None)
        for line in _lp_yield_lines(
            found,
            unit,
            prices,
            snapshots=conf.get("snapshots", pricecache.DEFAULT_SNAPSHOTS),
            cache=pricecache.PriceCache(conf.get("cache", pricecache.DEFAULT_CACHE)),
            max_requests=limit
            if limit is not None
            else int(conf.get("max_requests", pricecache.DEFAULT_MAX_REQUESTS)),
            probed=probed,
        ):
            print(line)
    return 0


def _lp_yield_lines(
    found: list,
    unit,  # noqa: ANN001 (pricefeed.Unit | None: None = no price check)
    sheet_prices: dict[str, float],
    *,
    snapshots: str | None = None,
    cache=None,  # noqa: ANN001 (pricecache.PriceCache; None = the default)
    max_requests: int | None = None,
    probed: dict[str, dict[str, None]] | None = None,
) -> list[str]:
    """One `balance --lp-yield` block per position `balance` found, then one
    per fully withdrawn position.

    Each position's adds and withdraws, and its pool's daily depths, come
    from that network's public Midgard, which learns the position's key
    address: the disclosure the node's LP lookups already make. Then, unless
    the price check is off (``unit`` is None), each add's and withdraw's price
    from the saved ``balance`` sheets (``snapshots``, EUR only) and the
    fetched-price ``cache`` where they suffice, and from CoinGecko for the
    rest, at most ``max_requests`` requests in all (:mod:`swapsack.pricecache`):
    CoinGecko learns the coin and whole days, never an address or a time. A
    lookup that fails costs that position's block (or its prices), never the
    sheet already printed.

    A fully withdrawn position no node lookup finds: each address in
    ``probed`` (``{network: addresses}``, the ones `balance` probed for
    positions) has its whole Midgard history walked, and a pool whose units
    net to zero outside the open positions is reported as closed, with its
    realised P/L. That is one walk per address per network (THORChain's and
    Maya's Midgard), telling each Midgard every address probed there: the
    node lookups already disclosed each of them, but one by one, not in one
    burst to one service. ``probed`` ``None`` (``--no-lp-withdrawn``) skips it.
    """
    from datetime import UTC, datetime, timedelta

    from swapsack import midgard, pricecache, pricefeed
    from swapsack.lpyield import closed_positions, lp_report, member_actions
    from swapsack.pricefeed import COINGECKO_IDS
    from swapsack.report import render_lp_report, short_pool

    lines: list[str] = []
    fetched = []
    for network, position, ratio in found:
        member = position.protocol_address or position.asset_address
        try:
            with midgard.midgard_client(network) as client:
                history = client.lp_actions(member, pool=position.pool)
                actions = member_actions(history.actions, position)
                depths = (
                    client.depth_history(
                        position.pool, actions[0].date - timedelta(days=1)
                    )
                    if actions
                    else []
                )
        except HTTP_ERRORS as exc:
            lines += [
                "",
                f"+LP {network} {short_pool(position.pool)}: "
                f"history unavailable ({exc})",
            ]
            continue
        fetched.append(
            (network, position.pool, position, ratio, member, history, actions, depths)
        )

    for network, addresses in (probed or {}).items():
        with midgard.midgard_client(network) as client:
            walked: list = []
            # Lower-cased, as `_closed_member` compares them: a walk Midgard
            # stopped early costs only the pools its address took part in.
            cut_short: set[str] = set()
            try:
                for address in addresses:
                    walk = client.lp_actions(address)
                    walked += walk.actions
                    if walk.truncated:
                        cut_short.add(address.lower())
            except HTTP_ERRORS as exc:
                lines += [
                    "",
                    f"+LP {network}: withdrawn positions unavailable ({exc})",
                ]
                continue
            # The open positions' own actions are theirs, even when an earlier
            # round in that pool was withdrawn in full. A position the
            # same asset address has under another key is not theirs.
            taken = {
                action
                for net, position, _ in found
                if net == network
                for action in member_actions(walked, position)
            }
            closed = closed_positions(a for a in walked if a not in taken)
            for pool, actions in closed.items():
                try:
                    depths = client.depth_history(
                        pool,
                        actions[0].date - timedelta(days=1),
                        actions[-1].date + timedelta(days=1),
                    )
                except HTTP_ERRORS as exc:
                    lines += [
                        "",
                        f"+LP {network} {short_pool(pool)}: withdrawn position: "
                        f"pool depths unavailable ({exc})",
                    ]
                    continue
                member = _closed_member(actions, addresses)
                taking_part = {
                    leg.address.lower()
                    for a in actions
                    for leg in (*a.inbound, *a.outbound)
                }
                history = midgard.LpHistory(
                    member, tuple(actions), bool(taking_part & cut_short)
                )
                fetched.append(
                    (network, pool, None, None, member, history, actions, depths)
                )
        if cut_short:
            # A pool whose older adds the walk never reached nets below zero
            # and is not reported at all: say so, whether others were found.
            lines += [
                "",
                f"+LP {network}: withdrawn positions: Midgard stopped before the "
                "end of an address's history; some may be missing",
            ]

    # {coin: ({moment: price}, why some are unpriced)}
    priced: dict[str, tuple[dict, str | None]] = {}
    if unit is not None:
        moments: dict[str, set] = {}
        for _, pool, _, _, _, _, actions, _ in fetched:
            coin = COINGECKO_IDS.get(_POOL_ASSET_KEYS.get(pool, ""))
            if coin:
                moments.setdefault(coin, set()).update(a.date for a in actions)
        if moments:
            store = cache or pricecache.PriceCache()
            budget = pricecache.Budget(
                pricecache.DEFAULT_MAX_REQUESTS
                if max_requests is None
                else max_requests
            )
            sheets: dict[str, list] = {}
            if unit.vs == "eur":  # the saved sheets carry € values only
                labels = {
                    **{k: cid for k, cid in COINGECKO_IDS.items()},
                    **{
                        short_pool(ASSET[k]): cid
                        for k, cid in COINGECKO_IDS.items()
                        if k in ASSET
                    },
                }
                sheets = pricecache.snapshot_prices(
                    snapshots or pricecache.DEFAULT_SNAPSHOTS, labels
                )
            now = datetime.now(UTC)
            for coin, wanted in moments.items():

                def fetch(start, end, coin=coin):  # noqa: ANN001, ANN202
                    with pricefeed.PriceFeed() as feed:
                        return feed.history(coin, unit.vs, start, until=end)

                known = store.points(coin, unit.vs) + sheets.get(coin, [])
                prices, new, why = pricecache.resolve(
                    wanted, known, fetch, now=now, budget=budget
                )
                try:
                    store.add(coin, unit.vs, new)
                except OSError as exc:  # costs a rerun its requests, no more
                    print(f"fetched prices could not be saved ({exc})", file=sys.stderr)
                priced[coin] = (prices, why)

    for network, pool, position, ratio, member, history, actions, depths in fetched:
        key = _POOL_ASSET_KEYS.get(pool, "")
        coin_prices = priced.get(COINGECKO_IDS.get(key, ""), ({}, None))
        report = lp_report(
            position,
            actions,
            depths,
            network=network,
            member=member,
            protocol_ratio_now=ratio,
            prices=coin_prices[0] if unit is not None else None,
            price_now=sheet_prices.get(key) if unit is not None else None,
            truncated=history.truncated,
            unpriced_reason=coin_prices[1],
        )
        lines += ["", *render_lp_report(report, unit)]
    return lines


def _closed_member(actions: list, addresses: Iterable[str]) -> str:
    """The address a withdrawn position is shown under: the RUNE/CACAO one
    that keyed it if it took part, else the first own address that did."""
    taking_part = {
        leg.address.lower() for a in actions for leg in (*a.inbound, *a.outbound)
    }
    own = [a for a in addresses if a.lower() in taking_part] or list(addresses)
    protocol = [a for a in own if a.startswith(("thor1", "maya1"))]
    return (protocol or own)[0]


def _sheet_prices(  # noqa: ANN202 (tuple[pricefeed.Unit | None, dict[str, float]])
    args: argparse.Namespace, rows: list
):
    """``(unit, {asset: price})`` for the sheet, or ``(None, {})`` when unpriced.

    One request for every asset on the sheet — which is also why
    ``--no-price-check`` has to suppress it rather than merely hide the column:
    a single lookup tells a third party the whole list of assets this IP holds.
    A feed that fails costs the user the value column and nothing else.
    """
    from swapsack.pricefeed import PriceFeed, unit_for

    if not getattr(args, "price_check", True):
        return None, {}
    unit = unit_for(getattr(args, "unit", "EUR"))
    refs = _price_refs({row.asset for row in rows if row.asset})
    wanted = sorted({cid for ref in refs.values() for cid in ref.coin_ids})
    if not wanted:
        return unit, {}
    try:
        with PriceFeed() as feed:
            spot = feed.spot(wanted, vs=(unit.vs,))
    # Deliberately broad, as everywhere the price feed is consulted: nothing it
    # can do may sink a command that has already fetched the balances.
    except (*HTTP_ERRORS, OSError, KeyError, ValueError, TypeError) as exc:
        print(f"price lookup failed ({exc}); showing amounts only", file=sys.stderr)
        return None, {}
    prices = {}
    for asset, ref in refs.items():
        try:
            prices[asset] = ref.price(spot, unit.vs)
        except KeyError:  # stale or unknown at the feed: leave it unpriced
            continue
    return unit, prices


@functools.cache
def _protocol_pools(prefix: str):  # noqa: ANN202 (tuple[PoolDepth, ...] | None)
    """The network's pool list for pricing, or None. Once per process.

    A courtesy lookup on a money path: no retries or backoff (a dead node
    must not stall a swap twice over), and a failure is remembered as well.
    Only Maya prices anything this way; its node is the quote backend's.
    """
    from swapsack.backends import mayanode_url
    from swapsack.thorchain import ThorchainClient

    try:
        with ThorchainClient(
            mayanode_url(), path_prefix=prefix, timeout=5.0, retries=0
        ) as client:
            return tuple(client.pools())
    except (*HTTP_ERRORS, OSError, KeyError, ValueError, TypeError):
        return None


def _price_refs(
    keys: Iterable[str], *, avoid_pools: Iterable[str] = ()
) -> dict[str, PriceRef]:
    """``{wallet key: PriceRef}`` for every key that can be priced at all.

    A key with a public price maps straight to it. A pool-priced one (CACAO)
    costs one request for its protocol's pool list, valued against the
    deepest pool not in ``avoid_pools``; if that request fails the key is
    simply left out, like any other unpriceable asset. Only ever called once
    the user's --price-check has been honoured.
    """
    from swapsack.pricefeed import COINGECKO_IDS, POOL_PRICED, PriceRef, pool_price_ref

    refs: dict[str, PriceRef] = {}
    for key in keys:
        if key in COINGECKO_IDS:
            refs[key] = PriceRef(COINGECKO_IDS[key])
            continue
        if key not in POOL_PRICED:
            continue
        prefix, decimals = POOL_PRICED[key]
        pools = _protocol_pools(prefix)
        if pools is None:
            continue
        ids_by_pool = {ASSET[k]: cid for k, cid in COINGECKO_IDS.items() if k in ASSET}
        ref = pool_price_ref(
            pools,
            ids_by_pool,
            protocol_decimals=decimals,
            exclude=frozenset(avoid_pools),
        )
        if ref is not None:
            refs[key] = ref
    return refs


def _token_pool_assets(adapter) -> list[str]:  # noqa: ANN001 (ChainAdapter)
    """THORChain/Maya pool-asset strings for the adapter's tracked ERC-20/TRC-20
    tokens (e.g. ``ETH.USDT-0X…``), so `balance` also probes *token* LP positions,
    not just the native pool. Empty for adapters that track no tokens.
    """
    return [
        f"{adapter.chain}.{symbol}-{contract.upper()}"
        for symbol, contract, _decimals in getattr(adapter, "tracked_tokens", ())
    ]


def _token_rows_with_pools(adapter, mnemonic: str) -> list[tuple[object, str]]:  # noqa: ANN001 (ChainAdapter)
    """``(balance row or None, pool asset)`` per tracked token, in table order.

    The two travel together so the caller can keep a token's LP row directly
    under that token's own balance row; see the comment at the call site for
    why the order matters to the rendered sheet.

    Token balances are separate network calls from the native balance, so a
    failure here is reported but does not sink the rest of the `balance` output
    — and crucially does not skip the *pool* probes, since a position can exist
    whether or not the balance RPC answered. ``token_balances`` builds its
    reports from the same ``tracked_tokens`` tuple in the same order, which is
    what makes the pairing positional; a short answer drops the pairing rather
    than risk filing a position under the wrong token.
    """
    from swapsack.report import balance_row

    pools = _token_pool_assets(adapter)
    if not pools:
        return []
    token_balances = getattr(adapter, "token_balances", None)
    reports: list = []
    if token_balances is not None:
        try:
            reports = token_balances(mnemonic)
        except (*HTTP_ERRORS, RuntimeError, KeyError, ValueError, IndexError) as exc:
            print(
                f"\n{adapter.chain}: token balances unavailable ({exc})",
                file=sys.stderr,
            )
    if len(reports) != len(pools):
        return [(None, pool) for pool in pools]
    return [
        (balance_row(report), pool) for report, pool in zip(reports, pools, strict=True)
    ]


def _protocol_lp_addresses(mnemonic: str, passphrase: str) -> dict[str, str]:
    """Backend name -> the wallet's address on that backend's *own* chain.

    ``maya1…``/``thor1…`` — the key a **symmetric** LP position is filed under.
    Derived from the two existing sources of truth (which backend settles which
    chain, and how that chain derives an address) so a new settlement chain
    cannot be added here without being added there.
    """
    from swapsack.backends import NATIVE_HOME_BACKEND

    return {
        backend: _DESTINATION_DERIVERS[chain](mnemonic, passphrase)
        for chain, backend in NATIVE_HOME_BACKEND.items()
        if chain in _DESTINATION_DERIVERS
    }


# The protocol pool share shown under each settlement chain's balance row.
_POOL_BACKENDS = {"MAYA": "maya", "THOR": "thorchain"}


def _report_protocol_pool(
    backends: list,  # noqa: ANN401 (list[Backend]; lazy import avoids a cycle)
    backend_name: str,
    protocol_addresses: dict[str, str],
    rows: list,
) -> None:
    """Append a row for the wallet's CACAO Pool / RUNEPool share, if any."""
    from swapsack.liquidity import PROTOCOL_POOLS
    from swapsack.report import pool_provider_row

    address = protocol_addresses.get(backend_name)
    backend = next((b for b in backends if b.name == backend_name), None)
    if address is None or backend is None:
        return
    pool = PROTOCOL_POOLS["mayachain" if backend_name == "maya" else "thorchain"]
    try:
        position = backend.client.pool_provider(address)
    except HTTP_ERRORS as exc:
        print(
            f"\n{backend_name}: {pool.name} lookup failed ({exc})",
            file=sys.stderr,
        )
        return
    if position is not None:
        rows.append(pool_provider_row(position, pool))


def _report_liquidity(
    backends: list,  # noqa: ANN401 (list[Backend]; lazy import avoids a cycle)
    asset: str,
    addresses: tuple[str, ...],
    protocol_addresses: dict[str, str] | None = None,
    rows: list | None = None,
    found: list | None = None,
    probed: dict[str, dict[str, None]] | None = None,
) -> None:
    """Append a row for any LP position the wallet's addresses hold in ``asset``.

    ``found``, if given, also gets ``(backend name, position, asset per
    RUNE/CACAO or None)`` per position, for ``balance --lp-yield``, and
    ``probed`` (``{backend name: addresses}``, an ordered set) every address
    probed, where ``--lp-yield`` looks for fully withdrawn positions.

    Liquidity can sit on either backend, so every address is probed against all
    of them. A position is keyed by the L1 sender; for BTC that's not knowable
    ahead of time, so we probe every used address (most return nothing). The
    redeemable amount is shown as its own line, never folded into the spendable
    balance — an LP position isn't liquid and the figure is gross of exit fees.

    A **symmetric** position is not filed under the asset address at all: the
    protocol keys it by the RUNE/CACAO address that paired the two legs, and the
    asset address answers HTTP 200 with a zeros stub that collapses to "no
    position" — so the whole position was invisible until this probed
    ``protocol_addresses[backend.name]`` too (one extra lookup per pool per
    backend). Positions are de-duplicated by (pool, asset address, units), since
    "only one key answers" is the protocol's current behaviour, not a promise.
    """
    from swapsack.report import lp_row

    rows = [] if rows is None else rows
    asset_key = _POOL_ASSET_KEYS.get(asset, "")
    for backend in backends:
        protocol = "CACAO" if backend.name == "maya" else "RUNE"
        price: float | None = None  # asset per RUNE/CACAO; fetched once, lazily
        priced = False
        seen: set[tuple[str, str, int]] = set()
        probe = list(addresses)
        protocol_address = (protocol_addresses or {}).get(backend.name)
        if protocol_address is not None and protocol_address not in probe:
            probe.append(protocol_address)
        if probed is not None:
            probed.setdefault(backend.name, {}).update(dict.fromkeys(probe))
        for address in probe:
            try:
                position = backend.client.liquidity_provider(asset, address)
            except HTTP_ERRORS as exc:
                print(
                    f"\n{backend.name} {asset}: LP lookup failed ({exc})",
                    file=sys.stderr,
                )
                break  # backend unreachable: don't hammer it for every address
            if position is None:
                continue
            key = (position.pool, position.asset_address, position.units)
            if key in seen:
                continue  # same position, answering on both of its keys
            seen.add(key)
            if not priced:  # only worth a pool fetch once we've found a position
                priced = True
                try:
                    price = backend.client.pool(asset).asset_per_protocol
                except HTTP_ERRORS:
                    price = None  # fall back to flagging the side as uncounted
            rows.append(
                lp_row(
                    position,
                    source=backend.name,
                    asset_key=asset_key,
                    protocol=protocol,
                    protocol_price_in_asset=price,
                )
            )
            if found is not None:
                found.append((backend.name, position, price))


def _derivable_chain(to_: str) -> str:
    """The destination chain prefix (see DERIVABLE_CHAINS; others need --dest)."""
    return ASSET[to_].split(".", 1)[0]


def _derive_btc(mnemonic: str, passphrase: str) -> str:
    from swapsack.chains.btc import BtcAdapter

    return BtcAdapter(bip39_passphrase=passphrase).derive_address(
        mnemonic, BTC_RECEIVE_PATH
    )


def _derive_eth(mnemonic: str, passphrase: str) -> str:
    from swapsack.chains.eth import EthAdapter

    return EthAdapter(bip39_passphrase=passphrase).derive_address(mnemonic)


def _derive_tron(mnemonic: str, passphrase: str) -> str:
    from swapsack.chains.tron import TronAdapter

    return TronAdapter(bip39_passphrase=passphrase).derive_address(mnemonic)


def _derive_dash(mnemonic: str, passphrase: str) -> str:
    from swapsack.chains.dash import DashAdapter

    return DashAdapter(bip39_passphrase=passphrase).derive_address(mnemonic)


def _derive_zec(mnemonic: str, passphrase: str) -> str:
    from swapsack.chains.zcash import ZecAdapter

    return ZecAdapter(bip39_passphrase=passphrase).derive_address(mnemonic)


def _derive_ada(mnemonic: str, passphrase: str) -> str:
    from swapsack.chains.cardano import AdaAdapter

    return AdaAdapter(bip39_passphrase=passphrase).derive_address(mnemonic)


def _derive_arb(mnemonic: str, passphrase: str) -> str:
    from swapsack.chains.arb import ArbAdapter

    return ArbAdapter(bip39_passphrase=passphrase).derive_address(mnemonic)


def _derive_avax(mnemonic: str, passphrase: str) -> str:
    from swapsack.chains.avax import AvaxAdapter

    return AvaxAdapter(bip39_passphrase=passphrase).derive_address(mnemonic)


def _derive_bsc(mnemonic: str, passphrase: str) -> str:
    from swapsack.chains.bsc import BscAdapter

    return BscAdapter(bip39_passphrase=passphrase).derive_address(mnemonic)


def _derive_maya(mnemonic: str, passphrase: str) -> str:
    from swapsack.chains.maya import MayaAdapter

    return MayaAdapter(bip39_passphrase=passphrase).derive_address(mnemonic)


def _derive_thor(mnemonic: str, passphrase: str) -> str:
    from swapsack.chains.thor import ThorAdapter

    return ThorAdapter(bip39_passphrase=passphrase).derive_address(mnemonic)


def _derive_gaia(mnemonic: str, passphrase: str) -> str:
    from swapsack.chains.cosmos import GAIA_DERIVATION, derive_address

    return derive_address(mnemonic, passphrase, "cosmos", GAIA_DERIVATION)


# The one source of truth for "which destination chains can we derive from the
# seed": chain -> deriver. DERIVABLE_CHAINS (used by cmd_quote to decide whether
# to decrypt the keystore) is the key set, so the tuple and the derivation
# capability cannot drift apart.
_DESTINATION_DERIVERS: dict[str, Callable[[str, str], str]] = {
    "BTC": _derive_btc,
    "ETH": _derive_eth,
    # Arbitrum IS the ETH address (same m/44'/60' derivation) — derivable only
    # now that we can also spend there; before that it was --dest-only, since
    # auto-deriving a destination we cannot spend from just parks funds.
    "ARB": _derive_arb,
    # Same reasoning as ARB: the C-Chain address IS the ETH address, and
    # auto-deriving a destination is only honest once we can spend there too.
    "AVAX": _derive_avax,
    "BSC": _derive_bsc,  # same again: the BSC address IS the ETH address
    "TRON": _derive_tron,
    "DASH": _derive_dash,
    "ZEC": _derive_zec,
    "ADA": _derive_ada,
    "MAYA": _derive_maya,
    "THOR": _derive_thor,
    # Cosmos Hub: no adapter, receive-only (see RECEIVE_ONLY_CHAINS).
    "GAIA": _derive_gaia,
}
DERIVABLE_CHAINS = tuple(_DESTINATION_DERIVERS)
# Chains we can receive on but not spend from (Phase 1 in their design notes,
# mapped here) — auto-deriving a swap destination there parks the funds, so
# warn loudly. (DASH, ZEC and ADA graduated when their send paths landed.)
# Value: where to read more.
RECEIVE_ONLY_CHAINS: dict[str, str] = {"GAIA": "README.md (the ATOM row)"}


def _derive_destination_address(
    chain: str, mnemonic: str, passphrase: str = ""
) -> str | None:
    """Our receive address on ``chain``, or None when it needs an explicit --dest."""
    deriver = _DESTINATION_DERIVERS.get(chain)
    return deriver(mnemonic, passphrase) if deriver else None


def _dest_chain_caveats(args: argparse.Namespace, dest: str) -> None:
    """Warn or refuse on destination chains whose payout has a hard limitation.

    Both cases below are total-loss or never-works, and both are invisible in
    the quote: the backend simply returns no route (or pays an address that
    cannot be credited), which reads like a temporary problem rather than a
    permanent one.
    """
    chain = _derivable_chain(args.to_)
    if chain == "XRP":
        # THORChain rejects both an X-address and an 'address:tag' spelling, so
        # a swap payout can carry no destination tag at all. Exchange deposit
        # addresses almost always need one, and an untagged deposit is at best
        # a support ticket.
        _warn(
            "an XRP payout carries no destination tag:",
            "THORChain accepts only a classic r… address — X-addresses and "
            "'address:tag' are both rejected, so a tag cannot be sent",
            "do NOT use an exchange deposit address that requires a tag; "
            "such a deposit is usually unrecoverable",
            "pay a self-custodial XRP address instead",
        )
    if is_evm_chain(chain) and chain != "ETH":
        # Every EVM chain shares one 20-byte address space, so a `0x…` address
        # is silent about which chain it is for — and the payout is final. A
        # self-custodial address usually works on all of them (same key), but
        # an exchange deposit address is per-chain, and crediting is manual at
        # best when funds arrive over the wrong bridge.
        _warn(
            f"this pays out on {chain}, not Ethereum mainnet:",
            "every EVM chain uses the same address format, so the address "
            "itself cannot tell you which chain it belongs to",
            f"make sure the recipient accepts {args.to_} on {chain} — an "
            "exchange deposit address for Ethereum mainnet will not credit it",
        )
    from_chain = ASSET[args.from_].split(".", 1)[0]
    factory = _UTXO_ADAPTERS.get(from_chain)
    if factory is None:
        return
    # A UTXO source carries its memo in an OP_RETURN, which the backend caps at
    # verify.OP_RETURN_MAX_BYTES (ADA carries it in metadata, with a higher
    # cap of its own). The backend builds the memo, so its exact
    # length is not knowable here — but the shortest one it could possibly
    # build is '=:<1-char asset>:<dest>', and if even that is over the cap the
    # swap can never be quoted, whatever the amount, backend or timing. Caught
    # here because the backend's own refusal arrives as "no quotes", which
    # reads as a missing pool rather than a permanent impossibility.
    limit = getattr(factory(args), "memo_max_bytes", OP_RETURN_MAX_BYTES)
    carrier = "OP_RETURN" if limit == OP_RETURN_MAX_BYTES else "memo"
    shortest_memo = len("=:x:") + len(dest)
    if shortest_memo > limit:
        raise SystemExit(
            f"--dest: the {chain} address is {len(dest)} characters, so the "
            f"swap memo needs at least {shortest_memo} bytes — over the "
            f"{limit}-byte {carrier} limit a {from_chain} source "
            f"has to fit it in. Swap from an account-model chain (ETH sends the "
            f"memo as calldata, with no such limit) to reach {args.to_}."
        )


def _resolve_destination(
    args: argparse.Namespace, mnemonic: str | None, passphrase: str = ""
) -> str | None:
    if args.dest:
        problem = validate_destination_address(_derivable_chain(args.to_), args.dest)
        if problem:
            raise SystemExit(f"--dest: {problem}")
        # Pay the address itself, not the URI wrapper it arrived in, and in its
        # canonical spelling (lowercase, plain rather than token-aware cashaddr).
        dest = canonical_address(_derivable_chain(args.to_), args.dest)
        _dest_chain_caveats(args, dest)
        return dest
    if mnemonic is None:
        return None
    # The destination address depends on the target *chain*, so a token like
    # TRON.USDT lands at the same Tron address as native TRX, ETH.USDT at the
    # ETH address, etc. The BIP-39 passphrase must be applied here too, or an
    # auto-derived --dest would pay an address the user cannot spend.
    chain = _derivable_chain(args.to_)
    if chain in RECEIVE_ONLY_CHAINS:
        # With a passphrase, the seed alone opens a different, empty address —
        # and not every wallet can take a passphrase at all.
        recovery = (
            "funds stay recoverable by importing the seed AND its BIP-39 "
            "passphrase into another wallet that supports one — the seed "
            "alone opens a different, empty address"
            if passphrase
            else "funds stay recoverable by importing the seed into another wallet"
        )
        _warn(
            f"the derived {args.to_} destination is receive-only:",
            "this wallet cannot spend from it yet (no spend path implemented)",
            recovery,
            f"see {RECEIVE_ONLY_CHAINS[chain]} — or pay an external --dest instead",
        )
    return _derive_destination_address(chain, mnemonic, passphrase)


def _backends_for(args: argparse.Namespace):  # noqa: ANN202 (list[SwapBackend], lazy import)
    from swapsack.backends import get_backend, swap_backends

    if args.backend == "auto":
        return swap_backends()
    return [get_backend(args.backend)]


def _streaming_kwargs(args: argparse.Namespace) -> dict[str, int | None]:
    """Streaming-swap quote kwargs from the parsed args (None when not requested)."""
    return {
        "streaming_interval": getattr(args, "stream_interval", None),
        "streaming_quantity": getattr(args, "stream_quantity", None),
    }


def _tolerance(
    args: argparse.Namespace, *, default: int = DEFAULT_TOLERANCE_BPS
) -> int:
    """The price tolerance: the flag, or ``default``.

    The flag defaults to None ("use the backend's default") because the right
    default differs per backend: 300 bps quote tolerance on THORChain/Maya, but
    only DEFAULT_COW_TOLERANCE_BPS on CoW, where the tolerance becomes the
    signed order's on-chain buyAmount floor (see _swap_via_cow).
    """
    tolerance = getattr(args, "tolerance_bps", None)
    return default if tolerance is None else tolerance


def _is_cow_order_uid(value: str) -> bool:
    """Whether ``value`` looks like a CoW order uid, not a chain txid.

    A uid is 56 bytes (order digest + owner address + validTo) hex-encoded
    with a ``0x`` prefix -> 112 hex chars. Every chain txid this wallet deals
    with is shorter (a bare 32-byte hash, or an EVM ``0x``-prefixed 32-byte
    hash), so length alone disambiguates cleanly.
    """
    if not value.lower().startswith("0x"):
        return False
    hex_part = value[2:]
    if len(hex_part) != 112:
        return False
    try:
        int(hex_part, 16)
    except ValueError:
        return False
    return True


# Which executors each source path can actually drive. A backend outside its
# caller's set can still *price* a swap (so it competes in `quote` and in
# `auto`'s comparison), but routing execution there would hand its quote to a
# deposit builder that cannot settle it — so selection refuses instead.
# Declared per path rather than globally because it genuinely differs: a signed
# CoW order needs an EVM source, and a Chainflip vault swap is a Bitcoin
# transaction, so neither is drivable from every `swap --from`.
MEMO_DEPOSIT_ONLY = frozenset({"memo-deposit"})
UTXO_EXECUTORS = frozenset({"memo-deposit", "vault-swap"})
EVM_EXECUTORS = frozenset({"memo-deposit", "signed-order", "vault-swap"})
# What the parser's --backend list can reach at all, for the error message.
EXECUTABLE_EXECUTORS = UTXO_EXECUTORS | EVM_EXECUTORS


def _can_execute(
    backend,  # noqa: ANN001 (SwapBackend, lazy import)
    executors: frozenset[str] = EXECUTABLE_EXECUTORS,
    *,
    from_asset: str | None = None,
    to_asset: str | None = None,
) -> bool:
    """Whether this backend can *settle* the swap, not merely price it.

    The executor answers it for most backends. A backend may also narrow it per
    pair by defining ``can_execute``: Chainflip lists Tron and quotes it, but a
    vault swap encodes its destination into the payload the gate re-derives, and
    the gate has no base58check decoder — so that pair prices here and settles
    nowhere. Catching it now routes to a backend that can; catching it in the
    payload encoder is exit 1 for a swap THORChain would have done.
    """
    if getattr(backend, "executor", "") not in executors:
        return False
    narrower = getattr(backend, "can_execute", None)
    if narrower is None or from_asset is None or to_asset is None:
        return True
    return narrower(from_asset, to_asset)


def _select_backend(  # noqa: ANN202 (Backend, lazy import)
    args: argparse.Namespace,
    *,
    from_asset: str,
    to_asset: str,
    amount: int,
    destination: str | None,
    tolerance_bps: int | None = None,
    executors: frozenset[str] = EXECUTABLE_EXECUTORS,
):
    """Pick the backend (lowest price when --backend auto).

    ``tolerance_bps`` is threaded into the selection quotes so a swap the user
    enables by raising it isn't refused here at the default tolerance. The
    backends we don't return are closed before returning (the chosen one is
    closed by the caller's ``with backend.client``); a single explicit backend
    is returned unquoted and closed by the caller.

    Price-only backends (see :data:`EXECUTABLE_EXECUTORS`) are dropped here
    rather than in ``gather_quotes``: they are still worth quoting, and when one
    of them wins on price that is worth *saying* — a cheaper route exists, just
    not through this command yet.
    """
    from swapsack.backends import best_quote, gather_quotes, name_missing_pools

    backends = _backends_for(args)
    if len(backends) == 1:
        backend = backends[0]
        if not _can_execute(backend, executors):
            backend.client.close()
            raise SwapAborted(
                f"{backend.name} cannot execute a swap from {from_asset} "
                f"— use `quote --backend {backend.name}` for the price, and "
                f"another backend (or --backend auto) to swap"
            )
        if not _can_execute(
            backend, executors, from_asset=from_asset, to_asset=to_asset
        ):
            backend.client.close()
            raise SwapAborted(
                f"{backend.name} can quote {from_asset} -> {to_asset} but cannot "
                f"execute it — use `quote --backend {backend.name}` for the "
                f"price, and another backend (or --backend auto) to swap"
            )
        if not backend.serves(from_asset, to_asset):
            backend.client.close()
            raise SwapAborted(f"{backend.name} cannot serve {from_asset} -> {to_asset}")
        return backend
    refusals: dict[str, str] = {}
    results = gather_quotes(
        backends,
        from_asset,
        to_asset,
        amount,
        destination,
        tolerance_bps=tolerance_bps,
        refusals=refusals,
        **_streaming_kwargs(args),
    )
    executable = [
        pair
        for pair in results
        if _can_execute(pair[0], executors, from_asset=from_asset, to_asset=to_asset)
    ]
    if not executable:
        name_missing_pools(backends, refusals, from_asset, to_asset)
        for unused in backends:
            unused.client.close()
        raise SwapAborted(
            _no_backend_message(
                results, refusals, tolerance_bps or DEFAULT_TOLERANCE_BPS
            )
        )
    backend, quote = best_quote(executable)
    _note_unexecutable_best(
        results,
        chosen=quote,
        from_asset=from_asset,
        to_asset=to_asset,
        executors=executors,
    )
    if len(executable) > 1:
        print(
            f"routing via {backend.name} (best of {len(executable)})", file=sys.stderr
        )
    for unused in backends:
        if unused is not backend:
            unused.client.close()
    return backend


def _no_backend_message(
    results,  # noqa: ANN001 (list[tuple[SwapBackend, quote]])
    refusals: dict[str, str],
    tolerance_bps: int,
) -> str:
    """Why no backend can take the swap, one line per backend that was asked.

    A backend's own reason is what tells the user what to change: the same
    tolerance advice an explicit ``--backend`` gives, a missing pool, a
    minimum. Backends that do not list the pair at all are left out.
    """
    from swapsack.thorchain import ThorchainError

    lines = [
        "  - " + explain_quote_error(ThorchainError(why), tolerance_bps, name)
        if is_tolerance_rejection(why)
        else f"  - {name}: {why}"
        for name, why in refusals.items()
    ]
    lines += [
        f"  - {backend.name} quoted it, but cannot execute this swap"
        for backend, _ in results
    ]
    if not lines:
        return "no swap backend lists this pair"
    return "no swap backend can serve this pair/amount:\n" + "\n".join(lines)


def _note_unexecutable_best(
    results,  # noqa: ANN001 (list[tuple[SwapBackend, quote]])
    *,
    chosen,  # noqa: ANN001 (any backend's quote)
    from_asset: str,
    to_asset: str,
    executors: frozenset[str],
) -> None:
    """Say so when a price-only backend beat the one we can actually execute.

    Silently routing around it would hide a real, reachable price — the user can
    take that route by hand today (docs/halt-alternatives.md), so name it and
    say by how much rather than quietly paying more.
    """
    unexecutable = [
        pair
        for pair in results
        if not _can_execute(
            pair[0], executors, from_asset=from_asset, to_asset=to_asset
        )
    ]
    if not unexecutable:
        return
    backend, quote = max(unexecutable, key=lambda pair: pair[1].expected_amount_out)
    if quote.expected_amount_out <= chosen.expected_amount_out:
        return
    unit = asset_unit(to_asset)
    better = (quote.expected_amount_out - chosen.expected_amount_out) / unit
    theirs = quote.expected_amount_out / unit
    ours = chosen.expected_amount_out / unit
    print(
        f"note: {backend.name} quoted {better:.8f} more ({theirs:.8f} vs "
        f"{ours:.8f}) but cannot execute yet; swapping via the best "
        f"backend that can",
        file=sys.stderr,
    )


def _market_comparison(
    from_key: str, to_key: str, amount_units: int, quoted_out_units: int
) -> list[str] | None:
    """Best-effort 'vs public spot' block, or None if unavailable/not mappable.

    Compares the quoted output against what an external mid-price swap would
    yield, surfacing the *total* realised cost (fees + slip + the pool-vs-market
    spread arbitrageurs earn). Returns up to three lines: a source header, the
    per-asset comparison, and (when the feed has a EUR price for the destination)
    the estimated absolute loss in EUR. Never raises: a feed failure drops it.
    """
    from swapsack.pricefeed import (
        COINGECKO_IDS,
        POOL_PRICED,
        SOURCE,
        PriceFeed,
        loss_amount,
        loss_vs_market_bps,
        market_out,
    )

    priceable = COINGECKO_IDS.keys() | POOL_PRICED.keys()
    if from_key not in priceable or to_key not in priceable:
        return None
    refs = _price_refs((from_key, to_key), avoid_pools=(ASSET[from_key], ASSET[to_key]))
    if from_key not in refs or to_key not in refs:
        return None
    try:
        with PriceFeed() as feed:
            prices = feed.spot(
                [*refs[from_key].coin_ids, *refs[to_key].coin_ids], vs=("usd", "eur")
            )
        refs = {k: ref.resolve(prices, "usd") for k, ref in refs.items()}
        market = market_out(
            amount_units / asset_unit(ASSET[from_key]),
            refs[from_key].price(prices, "usd"),
            refs[to_key].price(prices, "usd"),
        )
    except (*HTTP_ERRORS, KeyError, ValueError, ZeroDivisionError):
        return None
    quoted = quoted_out_units / asset_unit(ASSET[to_key])
    bps = loss_vs_market_bps(quoted, market)
    source = SOURCE + "".join(
        f"; {key} via Maya {ref.via} pool" for key, ref in refs.items() if ref.via
    )
    lines = [
        f"Market: ({source})",
        f"  ~{market:.8f} {to_key} at spot"
        f"  ->  ~{bps:.0f} bps total vs market (fees+slip+spread)",
    ]
    try:
        eur_out = refs[to_key].price(prices, "eur")
    except KeyError:
        eur_out = None
    if eur_out:
        loss_eur = loss_amount(quoted, market) * eur_out
        if loss_eur >= 0:
            lines.append(f"  est. total loss ~€{loss_eur:.2f} (fees+slip+spread)")
        else:
            lines.append(
                f"  est. gain ~€{-loss_eur:.2f} vs market (pool priced in your favour)"
            )
    return lines


@functools.cache
def _eur_price(asset_key: str) -> float | None:
    """Best-effort EUR spot for one asset, or None. Cached for the process.

    Advisory only, exactly like :mod:`swapsack.pricefeed`'s market line: a fee
    is quoted and paid in the chain's own units, so an unreachable or wrong
    price must never change what is built, signed or broadcast — nor make a
    spend fail. Cached because a single command may price several fees, and a
    hot wallet should not stall on a courtesy lookup.
    """
    from swapsack.pricefeed import PriceFeed

    ref = _price_refs((asset_key,)).get(asset_key)
    if ref is None:
        return None
    try:
        with PriceFeed(timeout=5.0) as feed:
            prices = feed.spot(list(ref.coin_ids), vs=("eur",))
        price = ref.price(prices, "eur")
    # Deliberately broad: this is a courtesy line on a money path, so *nothing*
    # from the feed (transport, DNS, a malformed body) may reach the caller.
    except (*HTTP_ERRORS, OSError, KeyError, ValueError, TypeError):
        return None
    return price if price > 0 else None


def _eur_suffix(amount_whole: float, asset_key: str, *, price_check: bool) -> str:
    """``" (~€1.23)"`` for a fee of ``amount_whole`` units, or ``""`` if unpriceable.

    ``asset_key`` is a wallet asset/chain key (``BTC``/``ETH``/``DASH``/…).
    Amounts that would round to nothing are shown as ``<€0.01`` rather than
    ``~€0.00``, which reads like "free".

    ``price_check`` is ``--price-check/--no-price-check``, and is required
    rather than defaulted: the lookup tells a third party that this IP is about
    to spend this asset, so opting out has to suppress the *request*, and a
    call site that forgets to pass the user's choice should fail loudly here
    rather than quietly leak.
    """
    if not price_check:
        return ""
    price = _eur_price(asset_key)
    if price is None:
        return ""
    eur = amount_whole * price
    if 0 < eur < 0.01:
        return " (<€0.01)"
    return f" (~€{eur:.2f})"


def _print_swap_costs(
    quote,  # noqa: ANN001
    from_key: str,
    to_key: str,
    amount_units: int,
    *,
    price_check: bool,
) -> None:
    """Print the itemised quoted-cost breakdown, plus an optional market line."""
    # A streaming swap: the network split the trade to cut slip. blocks == 0
    # means it decided no streaming was needed (small/low-slip trade), so the
    # line only appears when streaming is actually in effect.
    if getattr(quote, "streaming_swap_blocks", 0):
        mins = quote.total_swap_seconds / 60
        print(
            f"stream:  ~{quote.max_streaming_quantity} sub-swaps over "
            f"{quote.streaming_swap_blocks} blocks (~{mins:.0f} min) to cut slippage"
        )
    print("cost: (100 bps = 1%)")
    for line in quote.fees.breakdown(to_key):
        print(line)
    if price_check:
        market_lines = _market_comparison(
            from_key, to_key, amount_units, quote.expected_amount_out
        )
        for line in market_lines or ():
            print(line)


def cmd_quote(args: argparse.Namespace) -> int:
    if args.amount == "max":
        print("quote needs a numeric amount ('max' is only for swap)", file=sys.stderr)
        return 2
    from swapsack.backends import best_quote, gather_quotes, name_missing_pools

    # The quote API speaks the *source asset's* native unit (CACAO is 1e10).
    amount = _base_units(args.amount, asset_unit(ASSET[args.from_]))
    # Only decrypt the keystore if we actually need to derive the destination.
    if args.dest is None and _derivable_chain(args.to_) in DERIVABLE_CHAINS:
        mnemonic, passphrase = _load_mnemonic(args)
    else:
        mnemonic, passphrase = None, ""
    dest = _resolve_destination(args, mnemonic, passphrase)
    # A native RUNE/CACAO source deposits on its own network via MsgDeposit, so
    # only the home backend can serve it. Pin the quote to that backend (and
    # refuse an explicit foreign one) so the price shown matches the route the
    # swap command will actually execute — mirrors _swap_from_cosmos.
    from swapsack.backends import NATIVE_HOME_BACKEND, get_backend

    from_chain = ASSET[args.from_].split(".", 1)[0]
    if from_chain in NATIVE_HOME_BACKEND:
        home = NATIVE_HOME_BACKEND[from_chain]
        if args.backend not in ("auto", home):
            print(
                f"native {args.from_} deposits on {from_chain} itself; it can only "
                f"be quoted on the {home} backend (got --backend {args.backend})",
                file=sys.stderr,
            )
            return 2
        backends = [get_backend(home)]
    else:
        backends = _backends_for(args)
    try:
        refusals: dict[str, str] = {}
        results = gather_quotes(
            backends,
            ASSET[args.from_],
            ASSET[args.to_],
            amount,
            dest,
            refusals=refusals,
            **_streaming_kwargs(args),
        )
        if not results:
            name_missing_pools(backends, refusals, ASSET[args.from_], ASSET[args.to_])
            print(
                _no_backend_message([], refusals, DEFAULT_TOLERANCE_BPS),
                file=sys.stderr,
            )
            return 1
        chosen, chosen_quote = best_quote(results)
        print(f"in:     {args.amount} {args.from_}  ->  {args.to_}")
        to_unit = asset_unit(ASSET[args.to_])
        for backend, quote in sorted(results, key=lambda p: -p[1].expected_amount_out):
            out = quote.expected_amount_out / to_unit
            mark = "  <- best" if backend is chosen else ""
            print(f"  {backend.name:9} {out:.8f}  ({quote.fees.total_bps} bps){mark}")
        _print_swap_costs(
            chosen_quote, args.from_, args.to_, amount, price_check=args.price_check
        )
        return 0
    finally:
        for backend in backends:
            backend.client.close()


def cmd_swap(args: argparse.Namespace) -> int:
    chain = ASSET[args.from_].split(".", 1)[0]
    utxo = _UTXO_ADAPTERS.get(chain)  # BTC / DASH / ZEC (pools route via
    if utxo is not None:  # _select_backend; ZEC uses the bespoke v5 signer)
        return _swap_from_utxo(args, utxo)
    evm = _EVM_ADAPTERS.get(chain)  # native coin and ERC-20 tokens
    if evm is not None:
        return _swap_from_evm(args, evm)
    if chain == "TRON":  # native TRX (TRC-20 tokens not yet a source)
        return _swap_from_tron(args)
    if chain == "MAYA":  # native CACAO (Cosmos MsgDeposit; Maya-only)
        return _swap_from_cosmos(args, _maya_adapter)
    if chain == "THOR":  # native RUNE (Cosmos MsgDeposit)
        return _swap_from_cosmos(args, _thor_adapter)
    print(f"swap source {args.from_} is not implemented yet", file=sys.stderr)
    return 2


def cmd_send(args: argparse.Namespace) -> int:
    chain = ASSET[args.asset].split(".", 1)[0]
    if getattr(args, "accept_one_source", False) and args.yes:
        # One unchecked price deciding what gets signed needs a human to look
        # at it before the confirm.
        print(
            "--accept-one-source needs the interactive confirm: drop --yes",
            file=sys.stderr,
        )
        return 2
    if getattr(args, "accept_one_source", False) and not sys.stdin.isatty():
        # `echo yes | swapsack send …` would answer that confirm unattended.
        print(
            "--accept-one-source needs the confirm answered at a terminal",
            file=sys.stderr,
        )
        return 2
    # Recipient sanity check once, before any keystore/network work — the
    # per-chain handlers each carried (or forgot) their own copy.
    problem = validate_destination_address(chain, args.address)
    if problem:
        print(f"recipient: {problem}", file=sys.stderr)
        return 2
    try:
        args.amount, lines = _resolve_amount(args, args.asset, receiving=False)
    except AmountProblem as exc:
        print(f"amount: {exc}", file=sys.stderr)
        return 2
    for line in lines:
        print(line)
    # Accept a BIP21-style payment URI (what wallets and QR codes hand out) and
    # spend to the address inside it. A URI amount that contradicts --amount is
    # refused rather than silently resolved either way: one of the two is what
    # the payee expects, and guessing wrong is irreversible.
    uri_params = parse_payment_uri(args.address)[1]
    args.address = canonical_address(chain, args.address)
    uri_amount = uri_params.get("amount")
    if uri_amount is not None and _amount_differs(uri_amount, args.amount):
        print(
            f"recipient: the payment URI asks for {uri_amount} {args.asset}, "
            f"but --amount is {args.amount}",
            file=sys.stderr,
        )
        return 2
    utxo = _UTXO_ADAPTERS.get(chain)  # BTC / DASH / ZEC (ZEC: v5/ZIP-244 signer)
    if utxo is not None:
        return _send_utxo(args, utxo)
    evm = _EVM_ADAPTERS.get(chain)  # native coin and ERC-20 tokens
    if evm is not None:
        return _send_evm(args, evm)
    if chain == "TRON":  # native TRX and TRC-20 tokens (USDT-TRON)
        return _send_tron(args)
    if chain == "MAYA":  # native CACAO (Cosmos MsgSend)
        return _send_cosmos(args, _maya_adapter)
    if chain == "THOR":  # native RUNE (Cosmos MsgSend)
        return _send_cosmos(args, _thor_adapter)
    print(f"send for {args.asset} is not implemented yet", file=sys.stderr)
    return 2


def _send_cosmos(args: argparse.Namespace, adapter_factory) -> int:  # noqa: ANN001
    """Plain native send for a THORChain-family asset (CACAO/RUNE)."""
    recipient = args.address
    mnemonic, passphrase = _load_mnemonic(args)
    with adapter_factory(args, passphrase) as adapter:
        if args.amount == "max":
            # The chain charges a fixed native tx fee separately from the sent
            # amount, so an exact drain-to-zero sweep isn't known at build time
            # (same reason native TRX has no sweep). Send a fixed amount instead.
            print(
                f"--amount max is not supported for native {adapter.symbol} send",
                file=sys.stderr,
            )
            return 2
        unit = 10**adapter.decimals
        amount = _base_units(args.amount, unit)
        prepared = adapter.build_and_verify_send(
            recipient=recipient, amount=amount, mnemonic=mnemonic
        )
        print(f"send:    {amount / unit:.8f} {adapter.symbol} to {recipient}")
        return _confirm_and_execute(prepared, adapter, args)


def _print_evm_fee_and_execute(
    prepared,  # noqa: ANN001 (swap.Prepared)
    adapter,  # noqa: ANN001 (EthAdapter or a subclass)
    args: argparse.Namespace,
) -> int:
    """Print an EVM tx's max fee in the chain's native coin, then confirm+execute.

    Every EVM chain here prices gas in an 18-decimal native coin; Arbitrum's is
    ether, the same asset as Ethereum's, so ``native_symbol`` is also the right
    key for the EUR lookup on both.
    """
    fee = prepared.built.fee / 10**18
    print(
        f"max fee: {fee:.6f} {adapter.native_symbol}"
        f"{_eur_suffix(fee, adapter.native_symbol, price_check=args.price_check)}"
    )
    return _confirm_and_execute(prepared, adapter, args)


def _send_evm(args: argparse.Namespace, adapter_factory) -> int:  # noqa: ANN001
    from swapsack.chains.coins import InsufficientFunds, token_sweep_amount
    from swapsack.chains.eth import eth_sweep_amount

    asset = ASSET[args.asset]
    recipient = args.address
    is_token = "-" in asset
    sweep = args.amount == "max"
    mnemonic, passphrase = _load_mnemonic(args)
    with adapter_factory(args, passphrase) as adapter:
        native = adapter.native_symbol
        from_address = adapter.derive_address(mnemonic)
        nonce = adapter.get_nonce(from_address)
        max_fee_per_gas, max_priority_fee_per_gas = adapter.fetch_fees()
        try:
            if sweep and is_token:
                token = asset.split("-", 1)[1]
                amount = token_sweep_amount(
                    adapter.fetch_token_balance(token, from_address),
                    adapter.token_decimals(token),
                )
            elif sweep:
                _warn(
                    f"sweeping native {native} on {adapter.chain} keeps only the "
                    f"reserve for THIS tx:",
                    f"you'll have ~no {native} left to pay gas for future token "
                    "transfers, swaps or LP moves",
                    f"consider sending a fixed amount and keeping some {native} "
                    "for gas",
                )
                amount = eth_sweep_amount(
                    adapter.fetch_balance(from_address),
                    # the adapter's budget, not Ethereum's: an L2 reserves more
                    gas=adapter.native_send_gas,
                    max_fee_per_gas=max_fee_per_gas,
                )
            else:
                amount = _base_units(args.amount)
        except InsufficientFunds as exc:
            print(f"ABORTED: {exc}", file=sys.stderr)
            return 1
        prepared = adapter.build_and_verify_send(
            recipient=recipient,
            amount=amount,
            asset=asset,
            mnemonic=mnemonic,
            nonce=nonce,
            max_fee_per_gas=max_fee_per_gas,
            max_priority_fee_per_gas=max_priority_fee_per_gas,
            max_fee_wei=adapter.max_fee_wei,
        )
        print(f"send:    {amount / THORCHAIN_UNIT:.8f} {args.asset} to {recipient}")
        return _print_evm_fee_and_execute(prepared, adapter, args)


def _send_tron(args: argparse.Namespace) -> int:
    from swapsack.chains.coins import InsufficientFunds, token_sweep_amount

    asset = ASSET[args.asset]
    recipient = args.address
    is_token = "-" in asset
    sweep = args.amount == "max"
    if sweep and not is_token:
        # A native TRX sweep can't be exact — bandwidth/energy is charged
        # separately, not deducted from the sent amount (same as the TRX source).
        print("--amount max is not supported for native TRX send", file=sys.stderr)
        return 2
    mnemonic, passphrase = _load_mnemonic(args)
    with _tron_adapter(args, passphrase) as adapter:
        if sweep:
            contract, decimals = adapter.token_contract_and_decimals(asset)
            from_address = adapter.derive_address(mnemonic)
            try:
                amount = token_sweep_amount(
                    adapter.fetch_token_balance(contract, from_address), decimals
                )
            except InsufficientFunds as exc:
                print(f"ABORTED: {exc}", file=sys.stderr)
                return 1
        else:
            amount = _base_units(args.amount)
        if is_token:
            _warn(
                "TRC-20 send — the transfer burns TRX for energy (~15 TRX cap), "
                "separate from the tokens sent:",
                "keep spare TRX in the account",
            )
        try:
            prepared = adapter.build_and_verify_send(
                recipient=recipient, amount=amount, asset=asset, mnemonic=mnemonic
            )
        except ValueError as exc:
            # to_sun/to_token_native reject amounts finer than the chain's
            # precision (TRX is 1e6) — a clean abort, not a traceback (the
            # swap path catches the same pair).
            print(f"ABORTED: {exc}", file=sys.stderr)
            return 1
        print(f"send:    {amount / THORCHAIN_UNIT:.8f} {args.asset} to {recipient}")
        return _confirm_and_execute(prepared, adapter, args)


def _no_utxos_message(args: argparse.Namespace) -> str:
    if getattr(args, "allow_unconfirmed", False):
        return "no UTXOs found for this wallet, confirmed or in the mempool"
    return (
        "no confirmed UTXOs found for this wallet "
        "(--allow-unconfirmed also spends mempool ones)"
    )


def _scan_used(adapter, mnemonic: str) -> list:  # noqa: ANN001 (UTXO adapter)
    """Gap-limit scan the account: ``(path, address, info)`` per used address."""
    from swapsack.chains.scan import scan_account

    return scan_account(
        derive_address=lambda p: adapter.derive_address(mnemonic, p),
        probe=adapter.address_info,
        account=adapter.account,
    )


def _spendable_utxos(
    adapter,  # noqa: ANN001 (any UTXO-chain adapter)
    mnemonic: str,
    args: argparse.Namespace,
    records: list | None = None,
) -> list[Utxo]:
    """Gap-limit scan the wallet's account and collect what it may spend.

    Confirmed outputs only, unless ``--allow-unconfirmed`` opts into the
    mempool ones too — see :func:`_price_unconfirmed`, which must then price
    them before anything is built. ``records`` is an already-made
    :func:`_scan_used` result, to spare a caller that needed it a second scan.
    """
    allow_unconfirmed = getattr(args, "allow_unconfirmed", False)
    if allow_unconfirmed and not adapter.unconfirmed_spendable:
        print(
            f"note: --allow-unconfirmed has no effect on {adapter.chain} — its "
            "data source indexes mined outputs only",
            file=sys.stderr,
        )
        allow_unconfirmed = False
    if records is None:
        records = _scan_used(adapter, mnemonic)
    return [
        dataclasses.replace(u, path=path)
        for path, address, info in records
        if info.confirmed > 0 or (allow_unconfirmed and info.pending > 0)
        for u in adapter.fetch_utxos(address, include_unconfirmed=allow_unconfirmed)
    ]


def _price_unconfirmed(
    adapter,  # noqa: ANN001 (any UTXO-chain adapter)
    utxos: list[Utxo],
    fee_rate: float,
    *,
    owned: Collection[str] | None = None,
) -> list[Utxo]:
    """Attach each unconfirmed input's CPFP surcharge, and say what that risks.

    A mempool input is only as fast as the transaction that created it, and can
    still be replaced or evicted along with our spend of it — so this is where
    the user is told, before the run that is about to build the transaction.

    How much that risks depends on whose transaction the parent is. ``owned``
    is this wallet's address set: a parent spending only from it is our own
    change, which nobody else can replace; any other is someone else's, and
    its sender can. Our own change is therefore only a ``note:``; the
    ``WARNING:`` is kept for someone else's parent. Where the adapter did not
    look the parents up, or no ``owned`` is given, the one warning covers both.

    The count is what was *offered*, not what will be spent: selection has not
    run yet, and pricing has to cover every candidate it might reach. What the
    transaction ends up spending, and what that costs, is
    :func:`_report_cpfp_surcharge`'s to say once it exists.
    """
    if all(u.confirmed for u in utxos):
        return utxos
    priced = adapter.cpfp_deficits(utxos, fee_rate)
    own, external, unknown = _classify_unconfirmed_parents(priced, owned)
    cpfp = (
        "Spending one also pays its parent's shortfall (CPFP), so raise "
        "--max-fee if the gate refuses the total."
    )
    if own:
        print(
            f"note: {own} of the scanned {adapter.chain} input(s) are your "
            "own unconfirmed change, from transactions this wallet sent. Only "
            "you can replace those — bumping one (swapsack bump) would "
            "invalidate this spend — unless such a transaction itself spent "
            "unconfirmed coins from another wallet, whose sender could still "
            f"replace them. {cpfp}",
            file=sys.stderr,
        )
    if external:
        print(
            f"WARNING: {external} of the scanned {adapter.chain} input(s) come "
            "from someone else's unconfirmed transaction. Its sender can still "
            "have it replaced (or it can be evicted from the mempool), which "
            "would invalidate this spend too (no funds lost — it simply never "
            f"happens). {cpfp}",
            file=sys.stderr,
        )
    if unknown:
        print(
            f"WARNING: {unknown} of the scanned {adapter.chain} input(s) "
            "are unconfirmed. Any this spend selects can still be replaced or "
            "evicted from the mempool, which would invalidate this transaction too "
            f"(no funds lost — it simply never happens). {cpfp}",
            file=sys.stderr,
        )
    return priced


def _classify_unconfirmed_parents(
    utxos: list[Utxo], owned: Collection[str] | None
) -> tuple[int, int, int]:
    """Count the unconfirmed ``utxos`` as (own change, external, unknown).

    Own change only when every input of the parent pays from ``owned``: a
    parent with even one input of someone else's (a payjoin, a coinjoin) can be
    replaced by them, and an input of unknown address is not proof of anything.
    """
    own = external = unknown = 0
    for u in utxos:
        if u.confirmed:
            continue
        funders = u.parent_input_addresses
        if owned is None or funders is None:
            unknown += 1
        elif funders and all(a is not None and a in owned for a in funders):
            own += 1
        else:
            external += 1
    return own, external, unknown


def _max_fee(args: argparse.Namespace, adapter) -> int:  # noqa: ANN001
    """``--max-fee``, or the source chain's own default when none was given.

    One number cannot fit every chain: 50,000 base units is a sane ceiling in
    sats, but an ADA fee runs to ~20,000,000 of the same 1e-8 units.
    """
    if args.max_fee is not None:
        return args.max_fee
    return getattr(adapter, "default_max_fee", DEFAULT_MAX_FEE)


def _fee_note(prepared: Prepared) -> str:
    """What part of the fee is not fee (ADA's folded change), if any."""
    note = getattr(prepared.built, "fee_note", "")
    return f" {note}" if note else ""


def _send_utxo(
    args: argparse.Namespace,
    adapter_factory,  # noqa: ANN001 (Callable[..., BtcAdapter | DashAdapter | ZecAdapter])
) -> int:
    """Plain send for a UTXO chain (BTC/DASH/ZEC): scan, select, gate, broadcast."""
    from swapsack.chains.coins import InsufficientFunds

    mnemonic, passphrase = _load_mnemonic(args)
    recipient = args.address
    sweep = args.amount == "max"
    with adapter_factory(args, passphrase) as adapter:
        records = _scan_used(adapter, mnemonic)
        utxos = _spendable_utxos(adapter, mnemonic, args, records)
        if not utxos:
            print(_no_utxos_message(args), file=sys.stderr)
            return 1

        change_address = adapter.derive_address(mnemonic, adapter.change_path)
        fee_rate = adapter.fetch_fee_rate(_fee_blocks(args))
        utxos = _price_unconfirmed(
            adapter, utxos, fee_rate, owned={a for _, a, _ in records}
        )
        try:
            if sweep:
                total = sum(u.value for u in utxos)
                amount, _ = adapter.sweep_send_amount(
                    total, len(utxos), fee_rate, extra_fee=cpfp_surcharge(utxos)
                )
            else:
                amount = _base_units(args.amount)
            prepared = adapter.build_and_verify_send(
                recipient=recipient,
                amount=amount,
                now=int(time.time()),
                mnemonic=mnemonic,
                scanned_utxos=utxos,
                fee_rate=fee_rate,
                change_address=change_address,
                max_fee=_max_fee(args, adapter),
                sweep=sweep,
            )
        except InsufficientFunds as exc:
            print(f"ABORTED: {exc}", file=sys.stderr)
            return 1

        label = adapter.chain.lower()
        print(f"send:    {amount} base units (1e-8 {adapter.chain}) to {recipient}")
        rate = f"@ {fee_rate}/vB" if fee_rate else getattr(adapter, "fee_basis", "")
        eur = _eur_suffix(
            prepared.built.fee / THORCHAIN_UNIT,
            adapter.chain,
            price_check=args.price_check,
        )
        print(f"{label} fee: {prepared.built.fee} {rate}{eur}{_fee_note(prepared)}")
        return _confirm_and_execute(prepared, adapter, args)


def _owned_addresses(adapter, mnemonic: str) -> dict[str, str]:  # noqa: ANN001
    """This wallet's used addresses on ``adapter``'s account, mapped to their paths.

    The same gap-limit scan :func:`_spendable_utxos` runs, but keeping the
    address→path map rather than the outputs: a fee bump re-spends outpoints it
    is told about by the chain, and needs the path for each one to sign, plus
    the whole set to tell its own change from a payee.
    """
    return {address: path for path, address, _ in _scan_used(adapter, mnemonic)}


def cmd_bump(args: argparse.Namespace) -> int:
    """Fee-bump a stuck BTC transaction by replacing it (BIP125 replace-by-fee).

    BTC only: DASH implements no mempool replacement at all (deliberately, for
    InstantSend) and ZEC's transparent spends do not signal RBF, so a
    replacement there is one no node would accept.
    """
    from swapsack.chains.rbf import NotReplaceable, plan_replacement

    if args.dest is not None and not args.dest.strip():
        # `--dest "$ADDR"` with ADDR unset: refuse rather than skip the check.
        print("ABORTED: --dest is empty — nothing to check against.", file=sys.stderr)
        return 2
    mnemonic, passphrase = _load_mnemonic(args)
    with _btc_adapter(args, passphrase) as adapter:
        tx = adapter.fetch_tx(args.txid)
        if tx is None:
            print(
                f"ABORTED: this chain has never seen {args.txid} — nothing to "
                "bump. (Only BTC transactions can be bumped.)",
                file=sys.stderr,
            )
            return 1
        fee_rate = args.fee_rate or adapter.fetch_fee_rate(_fee_blocks(args))
        owned = _owned_addresses(adapter, mnemonic)
        plan_kwargs = {
            "owned": owned,
            "change_prefix": f"{adapter.account}/1/",
            "fee_rate": fee_rate,
        }
        try:
            # Plan once to get every refusal out of the way — including the
            # cheap ones — before spending a network round trip per input on
            # the surcharge below.
            replacement = plan_replacement(tx, **plan_kwargs)
            extra_fee = _bump_cpfp_surcharge(adapter, replacement, fee_rate)
            if extra_fee:
                replacement = plan_replacement(tx, extra_fee=extra_fee, **plan_kwargs)
        except NotReplaceable as exc:
            print(f"ABORTED: {exc}", file=sys.stderr)
            return 1

        prepared = adapter.build_and_verify_replacement(
            mnemonic=mnemonic,
            replacement=replacement,
            now=int(time.time()),
            max_fee=args.max_fee,
            destination=args.dest or "",
        )
        _print_bump(args, replacement, extra_fee)
        return _confirm_and_execute(prepared, adapter, args)


def _bump_cpfp_surcharge(adapter, replacement, fee_rate: float) -> int:  # noqa: ANN001
    """What the bump owes this transaction's own unconfirmed parents.

    Raising a transaction's rate does nothing for a package still held down by
    an unconfirmed ancestor — which is the very stall a bump is meant to clear.
    So the inputs are priced the same way a fresh spend of mempool money is
    (:meth:`BtcAdapter.cpfp_deficits`); an input whose parent is mined prices at
    zero, which is the usual answer and costs one lookup to establish.
    """
    unpriced = [
        dataclasses.replace(u, confirmed=False, ancestor_deficit=0)
        for u in replacement.inputs
    ]
    try:
        return cpfp_surcharge(adapter.cpfp_deficits(unpriced, fee_rate))
    except RuntimeError as exc:
        # The parent of a mempool transaction is on the chain by definition, so
        # this is the explorer failing us rather than a real gap. Refuse instead
        # of guessing: guessing low leaves the package stuck anyway.
        from swapsack.chains.rbf import NotReplaceable

        raise NotReplaceable(f"cannot price this transaction's inputs: {exc}") from exc


def _bump_destination_line(args: argparse.Namespace, replacement) -> str:  # noqa: ANN001
    """Where the bump pays out, and whether that is the ``--dest`` asked for.

    Printed before the gate's verdict, so with ``--dest`` it says the outcome
    itself rather than reading as a pass.
    """
    if args.dest:
        from swapsack.chains.utxo import destination_problem

        swap = replacement.memo is not None
        if destination_problem(args.dest, replacement):
            what = "the memo does not name it" if swap else "this send does not pay it"
            return f"{args.dest} (--dest; {what} — refused)"
        what = "the memo names it" if swap else "it is the recipient"
        return f"{args.dest} (--dest; {what})"
    from swapsack.verify import is_vault_swap_payload, swap_memo_destination

    memo = replacement.memo

    vault_swap = is_vault_swap_payload(memo)
    if vault_swap is not None:
        named = "0x" + vault_swap.destination.hex()
    else:
        try:
            named = swap_memo_destination(memo.decode()) or "(none found)"
        except UnicodeDecodeError:
            named = "(unreadable)"
    return f"{named} (read from the memo; --dest has the gate check it)"


def _print_bump(args: argparse.Namespace, replacement, extra_fee: int) -> None:  # noqa: ANN001
    """Show what changes and — more importantly — what does not."""
    kind = "swap deposit" if replacement.memo is not None else "send"
    print(f"bump:    {args.txid} ({kind}, {replacement.vsize} vB)")
    print(f"  pays:  {replacement.amount} sats to {replacement.recipient} (unchanged)")
    if replacement.memo is not None:
        try:
            print(f"  memo:  {replacement.memo.decode()} (unchanged)")
        except UnicodeDecodeError:
            print(f"  memo:  {replacement.memo.hex()} (binary, unchanged)")
    if replacement.memo is not None or args.dest:
        print(f"  dest:  {_bump_destination_line(args, replacement)}")
    print(
        f"  change: {replacement.change + replacement.bump} -> "
        f"{replacement.change} sats to {replacement.change_address}"
    )
    eur = _eur_suffix(
        replacement.fee / THORCHAIN_UNIT, "BTC", price_check=args.price_check
    )
    print(
        f"  fee:   {replacement.old_fee} -> {replacement.fee} sats "
        f"({replacement.old_fee_rate:.2f} -> {replacement.fee_rate:.2f} sats/vB)"
        f"{eur}"
    )
    if extra_fee:
        print(
            f"         includes {extra_fee} sats of child-pays-for-parent for "
            "this transaction's own unconfirmed inputs"
        )
    if replacement.memo is not None:
        _warn(
            "a bump does not re-quote the swap:",
            "The memo above carries the min-out limit the swap was quoted at. "
            "If the market moved past it while the deposit sat in the mempool, "
            "the protocol refunds rather than fills — confirming it faster does "
            "not change that.",
            "Nor does it settle sooner than the backend's own confirmation "
            "count on the deposit.",
        )
    print(
        "\nnote: this replaces the transaction above; the replacement gets a "
        "NEW txid, and the old one disappears from the mempool."
    )


def _report_cpfp_surcharge(prepared) -> None:  # noqa: ANN001 (swap.Prepared)
    """What the mempool inputs this transaction *actually* spends cost it.

    Said here rather than at scan time because selection has run by now:
    ``select_coins`` takes confirmed coins first and may use none of the
    unconfirmed ones it was offered, so a surcharge worked out over everything
    scanned names a fee for parents this transaction never lifts. Silent for an
    all-confirmed spend, and for chains with no UTXOs at all.
    """
    inputs = getattr(getattr(prepared, "built", None), "inputs", ())
    unconfirmed = [u for u in inputs if not u.confirmed]
    if not unconfirmed:
        return
    surcharge = cpfp_surcharge(inputs)
    detail = (
        f", {surcharge} base units of which lifts their parent(s) to this "
        "transaction's fee rate (CPFP)"
        if surcharge
        else " (their parents already pay the rate, so no CPFP surcharge)"
    )
    print(
        f"note: this spends {len(unconfirmed)} unconfirmed input(s){detail}.",
        file=sys.stderr,
    )


def _confirm_and_execute(
    prepared,  # noqa: ANN001
    adapter,  # noqa: ANN001
    args: argparse.Namespace,
    *,
    after_broadcast: Callable[[str], int] | None = None,
) -> int:
    """Gate, confirm, broadcast; ``after_broadcast(txid)`` decides the exit code
    for an op whose acceptance does not prove it took effect."""
    _report_cpfp_surcharge(prepared)
    if prepared.problems:
        print("VERIFY GATE FAILED — not safe to broadcast:", file=sys.stderr)
        for problem in prepared.problems:
            print(f"  - {problem}", file=sys.stderr)
        return 1
    if not args.confirm:
        print("\nDRY RUN — verified OK, not broadcast. Re-run with --confirm to send.")
        return 0
    # The summary the caller printed is freshly quoted THIS run, so confirm
    # against exactly what will be broadcast.
    if not args.yes:
        prompt = "\nBroadcast the transaction shown above? type 'yes': "
        if input(prompt).strip() != "yes":
            print("aborted, not broadcast.")
            return 0
    expiry = getattr(prepared.plan, "expiry", None)
    if expiry is not None and time.time() >= expiry:
        print("ABORTED: quote expired while confirming; re-run.", file=sys.stderr)
        return 1
    try:
        result = execute_swap(prepared, adapter, confirm=True)
    except (BroadcastError, *HTTP_ERRORS) as exc:
        print(f"BROADCAST FAILED: {exc}", file=sys.stderr)
        return 1
    print(f"\nBROADCAST txid: {result.txid}")
    print(f"track: swapsack status {result.txid}")
    if after_broadcast is not None:
        return after_broadcast(result.txid)
    return 0


def _swap_from_utxo(
    args: argparse.Namespace,
    adapter_factory,  # noqa: ANN001 (Callable[..., BtcAdapter | DashAdapter | ZecAdapter])
) -> int:
    """Swap from a UTXO chain (BTC/DASH/ZEC): scan, quote, build, gate, broadcast."""
    from swapsack.chains.coins import InsufficientFunds

    mnemonic, passphrase = _load_mnemonic(args)
    dest = _resolve_destination(args, mnemonic, passphrase)
    if dest is None:
        print("a --dest address is required for this destination", file=sys.stderr)
        return 2

    sweep = args.amount == "max"
    with adapter_factory(args, passphrase) as adapter:
        records = _scan_used(adapter, mnemonic)
        utxos = _spendable_utxos(adapter, mnemonic, args, records)
        if not utxos:
            print(_no_utxos_message(args), file=sys.stderr)
            return 1

        change_address = adapter.derive_address(mnemonic, adapter.change_path)
        fee_rate = adapter.fetch_fee_rate(_fee_blocks(args))
        utxos = _price_unconfirmed(
            adapter, utxos, fee_rate, owned={a for _, a, _ in records}
        )
        if sweep:
            total = sum(u.value for u in utxos)
            try:
                # The memo isn't known until the quote; size for the maximum
                # so the fee is never underestimated.
                amount, _ = adapter.sweep_send_amount(
                    total,
                    len(utxos),
                    fee_rate,
                    memo_len=getattr(adapter, "memo_max_bytes", OP_RETURN_MAX_BYTES),
                    extra_fee=cpfp_surcharge(utxos),
                )
            except InsufficientFunds as exc:
                print(f"ABORTED: {exc}", file=sys.stderr)
                return 1
        else:
            amount = _base_units(args.amount)

        request = SwapRequest(
            from_asset=adapter.asset,
            to_asset=ASSET[args.to_],
            amount=amount,
            destination=dest,
        )
        try:
            backend = _select_backend(
                args,
                from_asset=request.from_asset,
                to_asset=request.to_asset,
                amount=amount,
                destination=dest,
                tolerance_bps=_tolerance(args),
                executors=UTXO_EXECUTORS,
            )
        except SwapAborted as exc:
            print(f"ABORTED: {exc}", file=sys.stderr)
            return 1
        if backend.executor == "vault-swap":
            return _swap_via_chainflip(
                args,
                adapter,
                backend,
                request=request,
                dest=dest,
                mnemonic=mnemonic,
                utxos=utxos,
                fee_rate=fee_rate,
                change_address=change_address,
                sweep=sweep,
            )
        with backend.client as thor:
            try:
                prepared = prepare_swap(
                    thorchain=thor,
                    adapter=adapter,
                    request=request,
                    now=int(time.time()),
                    mnemonic=mnemonic,
                    tolerance_bps=_tolerance(args),
                    **_streaming_kwargs(args),
                    scanned_utxos=utxos,
                    fee_rate=fee_rate,
                    change_address=change_address,
                    max_fee=_max_fee(args, adapter),
                    sweep=sweep,
                )
            except (SwapAborted, InsufficientFunds) as exc:
                # InsufficientFunds escapes select_coins inside build_and_verify
                # on a non-sweep swap; catch it here (not just in the sweep path)
                # so the user sees a clean ABORTED, not a traceback.
                print(f"ABORTED: {exc}", file=sys.stderr)
                return 1

            out = prepared.quote.expected_amount_out / asset_unit(ASSET[args.to_])
            print(f"via:     {backend.name}")
            print(
                f"send:    {amount} base units (1e-8 {adapter.chain}) to "
                f"{prepared.quote.inbound_address}"
            )
            print(f"expect:  {out:.8f} {args.to_} -> {dest}")
            print(f"memo:    {prepared.quote.memo}")
            _print_swap_costs(
                prepared.quote,
                args.from_,
                args.to_,
                amount,
                price_check=args.price_check,
            )
            rate = f"@ {fee_rate}/vB" if fee_rate else getattr(adapter, "fee_basis", "")
            eur = _eur_suffix(
                prepared.built.fee / THORCHAIN_UNIT,
                adapter.chain,
                price_check=args.price_check,
            )
            print(
                f"inbound: {prepared.built.fee} on {adapter.chain} {rate}{eur}"
                f"{_fee_note(prepared)}"
            )
            return _confirm_and_execute(prepared, adapter, args)


def _swap_via_chainflip(
    args: argparse.Namespace,
    adapter,  # noqa: ANN001 (BtcAdapter)
    backend,  # noqa: ANN001 (ChainflipBackend)
    *,
    request: SwapRequest,
    dest: str,
    mnemonic: str,
    utxos: list,
    fee_rate: float,
    change_address: str,
    sweep: bool,
) -> int:
    """Chainflip's execute path: a vault swap, no broker and no memo protocol.

    The transaction is an ordinary Bitcoin payment to a protocol vault, with
    the swap's parameters — our destination, and a floor the protocol enforces
    — in its OP_RETURN. Nothing is registered anywhere on our behalf, so the
    gate can prove the whole intention from the bytes about to be published:
    see ``verify.verify_chainflip_vault_swap``.
    """
    from swapsack.chainflip import (
        CHAINFLIP_ASSETS,
        VAULT_SWAP_PLAN_TTL,
        ChainflipError,
        ChainflipRpc,
        deposit_units,
        parse_chainflip_quote,
        prepare_vault_swap,
    )
    from swapsack.chains.coins import InsufficientFunds
    from swapsack.verify import ChainflipVaultPlan

    if sweep:
        # Chainflip reads the change output as the swap's refund address and
        # requires it above dust, so there is nothing to sweep into. Refusing
        # beats building a transaction the protocol will not accept.
        print(
            "ABORTED: --amount max cannot be a Chainflip vault swap — the "
            "protocol needs a change output above dust to refund to. Name an "
            "amount, or swap via another backend.",
            file=sys.stderr,
        )
        return 1

    to_key = args.to_
    bps = getattr(args, "tolerance_bps", None)
    src = CHAINFLIP_ASSETS[request.from_asset]
    dst = CHAINFLIP_ASSETS[request.to_asset]
    try:
        with backend.client as client:
            # Re-quote here rather than reuse selection's: the floor encoded
            # into the payload has to come from the price we are about to
            # commit to, not from one taken a few round trips ago.
            # In the source asset's *native* units, as the API speaks — the
            # request carries the wallet-wide 1e8 ones, and the two coincide
            # only because BTC has eight decimals.
            parsed = parse_chainflip_quote(
                client.quote(src[:2], dst[:2], deposit_units(request.amount, src[2])),
                from_asset=request.from_asset,
                to_asset=request.to_asset,
            )
    except (ChainflipError, *HTTP_ERRORS) as exc:
        print(f"ABORTED: chainflip quote failed: {exc}", file=sys.stderr)
        return 1

    now = int(time.time())
    try:
        with ChainflipRpc() as rpc:
            vault_swap = prepare_vault_swap(
                rpc,
                from_asset=request.from_asset,
                to_asset=request.to_asset,
                destination=dest,
                quote=parsed,
                bps=bps,
            )
    except (ChainflipError, *HTTP_ERRORS) as exc:
        print(f"ABORTED: {exc}", file=sys.stderr)
        return 1

    plan = ChainflipVaultPlan(
        deposit_address=vault_swap.deposit_address,
        amount=request.amount,
        payload=vault_swap.payload,
        expiry=now + VAULT_SWAP_PLAN_TTL,
        destination_asset_id=vault_swap.destination_asset_id,
        destination_bytes=vault_swap.destination_bytes,
        min_output_amount=vault_swap.min_output_amount,
        known_vaults=vault_swap.known_vaults,
    )
    try:
        prepared = adapter.build_and_verify_vault_swap(
            plan=plan,
            now=now,
            mnemonic=mnemonic,
            scanned_utxos=utxos,
            fee_rate=fee_rate,
            change_address=change_address,
            max_fee=_max_fee(args, adapter),
        )
    except InsufficientFunds as exc:
        print(f"ABORTED: {exc}", file=sys.stderr)
        return 1

    dest_unit = 10 ** dst[2]
    out = parsed.egress_amount / dest_unit
    floor = vault_swap.min_output_amount / dest_unit
    effective_bps = bps if bps is not None else parsed.recommended_slippage_bps
    print(f"via:     {backend.name} (vault swap — no broker, no memo protocol)")
    print(
        f"send:    {request.amount} base units (1e-8 {adapter.chain}) to "
        f"{plan.deposit_address}"
    )
    print(f"expect:  {out:.8f} {to_key} -> {dest}")
    print(
        f"floor:   {floor:.8f} {to_key} enforced on-chain "
        f"({effective_bps} bps tolerance); below it the swap refunds to "
        f"{change_address}"
    )
    print(f"eta:     ~{parsed.estimated_duration_seconds // 60} min")
    _print_swap_costs(
        parsed, args.from_, to_key, request.amount, price_check=args.price_check
    )
    eur = _eur_suffix(
        prepared.built.fee / THORCHAIN_UNIT, adapter.chain, price_check=args.price_check
    )
    print(f"inbound: {prepared.built.fee} on {adapter.chain} @ {fee_rate}/vB{eur}")
    print(
        "track:   swapsack status <txid> (Chainflip's own view once it has "
        "witnessed the deposit, which is after it confirms; before that, what "
        "the deposit itself asked for) — or scan.chainflip.io"
    )
    return _confirm_and_execute(prepared, adapter, args)


def _evm_sweep_gas(backend: str, requested: int | None = None) -> int:
    """How much gas a native EVM sweep must hold back, given the backend choice.

    A sweep sizes itself before the backend is chosen — the amount is an input
    to the price comparison that picks one — so the reserve has to cover the
    most expensive executor still in the running. A Chainflip vault swap is a
    Vault contract call and declares :data:`VAULT_SWAP_GAS`, roughly double a
    memo deposit's; reserving the deposit's budget and then building the call
    left the transaction unable to pay for itself, and the node refused it every
    time. An over-reserve only leaves a little more dust behind, so the branch
    that cannot reach Chainflip keeps the old number.
    """
    from swapsack.chains.eth import DEFAULT_GAS, VAULT_SWAP_GAS

    gas = DEFAULT_GAS if requested is None else requested
    if backend in ("auto", "chainflip"):
        return max(gas, VAULT_SWAP_GAS)
    return gas


def _swap_from_evm(args: argparse.Namespace, adapter_factory) -> int:  # noqa: ANN001
    from swapsack.chains.coins import (
        InsufficientFunds,
        token_sweep_amount,
    )
    from swapsack.chains.eth import eth_sweep_amount

    mnemonic, passphrase = _load_mnemonic(args)
    dest = _resolve_destination(args, mnemonic, passphrase)
    if dest is None:
        print("a --dest address is required for this destination", file=sys.stderr)
        return 2

    from_asset = ASSET[args.from_]
    is_token = "-" in from_asset
    sweep = args.amount == "max"
    with adapter_factory(args, passphrase) as adapter:
        from_address = adapter.derive_address(mnemonic)
        nonce = adapter.get_nonce(from_address)
        max_fee_per_gas, max_priority_fee_per_gas = adapter.fetch_fees()
        if sweep and is_token:
            # A token sweep sends the whole balanceOf — gas is paid in the
            # native coin, not the token, so the amount is exact.
            token = from_asset.split("-", 1)[1]
            try:
                amount = token_sweep_amount(
                    adapter.fetch_token_balance(token, from_address),
                    adapter.token_decimals(token),
                )
            except InsufficientFunds as exc:
                print(f"ABORTED: {exc}", file=sys.stderr)
                return 1
        elif sweep:
            try:
                amount = eth_sweep_amount(
                    adapter.fetch_balance(from_address),
                    gas=_evm_sweep_gas(args.backend, requested=args.eth_gas),
                    max_fee_per_gas=max_fee_per_gas,
                )
            except InsufficientFunds as exc:
                print(f"ABORTED: {exc}", file=sys.stderr)
                return 1
        else:
            amount = _base_units(args.amount)
        request = SwapRequest(
            from_asset=from_asset,
            to_asset=ASSET[args.to_],
            amount=amount,
            destination=dest,
        )
        try:
            backend = _select_backend(
                args,
                from_asset=from_asset,
                to_asset=request.to_asset,
                amount=amount,
                destination=dest,
                tolerance_bps=_tolerance(args),
                executors=EVM_EXECUTORS,
            )
        except SwapAborted as exc:
            print(f"ABORTED: {exc}", file=sys.stderr)
            return 1
        if is_token:
            _warn(
                "token source — 2 transactions (approve + deposit/order):",
                "if the deposit/order fails after the approve, an exact-amount "
                "allowance to the router/relayer remains",
            )
        if backend.executor == "vault-swap":
            return _swap_via_chainflip_evm(
                args,
                adapter,
                backend,
                request=request,
                dest=dest,
                mnemonic=mnemonic,
                from_address=from_address,
                nonce=nonce,
                max_fee_per_gas=max_fee_per_gas,
                max_priority_fee_per_gas=max_priority_fee_per_gas,
            )
        if backend.executor == "signed-order":
            return _swap_via_cow(
                args,
                adapter,
                backend,
                from_asset=from_asset,
                to_asset=request.to_asset,
                amount=amount,
                dest=dest,
                mnemonic=mnemonic,
                from_address=from_address,
                nonce=nonce,
                max_fee_per_gas=max_fee_per_gas,
                max_priority_fee_per_gas=max_priority_fee_per_gas,
            )
        with backend.client as thor:
            try:
                prepared = prepare_swap(
                    thorchain=thor,
                    adapter=adapter,
                    request=request,
                    now=int(time.time()),
                    mnemonic=mnemonic,
                    tolerance_bps=_tolerance(args),
                    **_streaming_kwargs(args),
                    nonce=nonce,
                    gas=args.eth_gas,
                    max_fee_per_gas=max_fee_per_gas,
                    max_priority_fee_per_gas=max_priority_fee_per_gas,
                    max_fee_wei=adapter.max_fee_wei,
                )
            except SwapAborted as exc:
                print(f"ABORTED: {exc}", file=sys.stderr)
                return 1

            amount_in = amount / THORCHAIN_UNIT
            out = prepared.quote.expected_amount_out / asset_unit(ASSET[args.to_])
            max_fee_eth = prepared.built.fee / 10**18
            vault = prepared.quote.inbound_address
            print(f"via:     {backend.name}")
            print(f"send:    {amount_in:.8f} {args.from_} to {vault}")
            print(f"expect:  {out:.8f} {args.to_} -> {dest}")
            print(f"memo:    {prepared.quote.memo}")
            _print_swap_costs(
                prepared.quote,
                args.from_,
                args.to_,
                amount,
                price_check=args.price_check,
            )
            native = adapter.native_symbol
            print(
                f"inbound: {max_fee_eth:.6f} {native} max "
                f"({len(prepared.built.txs)} tx)"
                f"{_eur_suffix(max_fee_eth, native, price_check=args.price_check)}"
            )
            return _confirm_and_execute(prepared, adapter, args)


def _swap_via_chainflip_evm(
    args: argparse.Namespace,
    adapter,  # noqa: ANN001 (EthAdapter / ArbAdapter)
    backend,  # noqa: ANN001 (ChainflipBackend)
    *,
    request: SwapRequest,
    dest: str,
    mnemonic: str,
    from_address: str,
    nonce: int,
    max_fee_per_gas: int,
    max_priority_fee_per_gas: int,
) -> int:
    """Chainflip's execute path from an EVM source: a call into the Vault.

    The EVM sibling of :func:`_swap_via_chainflip`. Same protocol and same
    promise — nothing is registered anywhere on our behalf, so the gate can
    prove the whole intention from the bytes about to be published — but the
    transaction is a contract call rather than a payment, the refund address has
    to be named rather than inferred from a change output, and the on-chain
    floor is a price rather than an amount. See
    ``chains.eth.verify_chainflip_evm_vault_swap``.
    """
    from swapsack.chainflip import (
        CHAINFLIP_ASSETS,
        VAULT_SWAP_PLAN_TTL,
        ChainflipError,
        ChainflipRpc,
        deposit_units,
        parse_chainflip_quote,
        prepare_evm_vault_swap,
    )
    from swapsack.verify import ChainflipEvmVaultPlan

    to_key = args.to_
    bps = getattr(args, "tolerance_bps", None)
    src = CHAINFLIP_ASSETS[request.from_asset]
    dst = CHAINFLIP_ASSETS[request.to_asset]
    # The wallet-wide 1e8 amount in the source asset's own decimals — what both
    # the quote and the transaction speak, and the one number they must agree on.
    input_amount = deposit_units(request.amount, src[2])
    try:
        with backend.client as client:
            # Re-quote here rather than reuse selection's: the floor encoded
            # into the call has to come from the price we are about to commit
            # to, not from one taken a few round trips ago.
            parsed = parse_chainflip_quote(
                client.quote(src[:2], dst[:2], input_amount),
                from_asset=request.from_asset,
                to_asset=request.to_asset,
            )
    except (ChainflipError, *HTTP_ERRORS) as exc:
        print(f"ABORTED: chainflip quote failed: {exc}", file=sys.stderr)
        return 1

    now = int(time.time())
    try:
        with ChainflipRpc() as rpc:
            vault_swap = prepare_evm_vault_swap(
                rpc,
                from_asset=request.from_asset,
                to_asset=request.to_asset,
                destination=dest,
                # Refunds come back to the address that paid, which is also the
                # only address the gate will accept: ours.
                refund_address=from_address,
                input_amount=input_amount,
                quote=parsed,
                bps=bps,
            )
    except (ChainflipError, *HTTP_ERRORS) as exc:
        print(f"ABORTED: {exc}", file=sys.stderr)
        return 1

    plan = ChainflipEvmVaultPlan(
        vault_contract=vault_swap.vault_contract,
        calldata=vault_swap.calldata,
        value=vault_swap.value,
        source_token=vault_swap.source_token,
        source_amount=vault_swap.source_amount,
        expiry=now + VAULT_SWAP_PLAN_TTL,
        chain_id=vault_swap.source_chain_id,
        destination_chain_id=vault_swap.destination_chain_id,
        destination_asset_id=vault_swap.destination_asset_id,
        destination_bytes=vault_swap.destination_bytes,
        refund_address=from_address,
        min_price=vault_swap.min_price,
        retry_duration=vault_swap.retry_duration,
        known_vaults=vault_swap.known_vaults,
    )
    prepared = adapter.build_and_verify_vault_swap(
        plan=plan,
        now=now,
        mnemonic=mnemonic,
        nonce=nonce,
        max_fee_per_gas=max_fee_per_gas,
        max_priority_fee_per_gas=max_priority_fee_per_gas,
        max_fee_wei=adapter.max_fee_wei,
    )

    dest_unit = 10 ** dst[2]
    out = parsed.egress_amount / dest_unit
    floor = vault_swap.min_output_amount / dest_unit
    effective_bps = bps if bps is not None else parsed.recommended_slippage_bps
    max_fee_eth = prepared.built.fee / 10**18
    native = adapter.native_symbol
    print(f"via:     {backend.name} (vault swap — no broker, no memo protocol)")
    print(
        f"send:    {input_amount / 10 ** src[2]:.8f} {args.from_} to the "
        f"{adapter.chain} Vault {plan.vault_contract}"
    )
    print(f"expect:  {out:.8f} {to_key} -> {dest}")
    print(
        f"floor:   {floor:.8f} {to_key} enforced on-chain "
        f"({effective_bps} bps tolerance); below it the swap refunds to "
        f"{from_address}"
    )
    print(f"eta:     ~{parsed.estimated_duration_seconds // 60} min")
    _print_swap_costs(
        parsed, args.from_, to_key, request.amount, price_check=args.price_check
    )
    print(
        f"inbound: {max_fee_eth:.6f} {native} max "
        f"({len(prepared.built.txs)} tx)"
        f"{_eur_suffix(max_fee_eth, native, price_check=args.price_check)}"
    )
    print(
        "track:   this is not a THORChain swap; follow the deposit on "
        "scan.chainflip.io once it confirms"
    )
    return _confirm_and_execute(prepared, adapter, args)


def _swap_via_cow(
    args: argparse.Namespace,
    adapter,  # noqa: ANN001 (EthAdapter)
    backend,  # noqa: ANN001 (CowBackend)
    *,
    from_asset: str,
    to_asset: str,
    amount: int,
    dest: str,
    mnemonic: str,
    from_address: str,
    nonce: int,
    max_fee_per_gas: int,
    max_priority_fee_per_gas: int,
) -> int:
    """CoW's execute path: sign an EIP-712 order instead of paying a vault.

    Re-quotes with the *real* signer as ``from`` (backend selection quoted
    with ``dest`` doubling as both, matching the shared ``SwapBackend`` quote
    signature — fine for price comparison, but the order's counterparty must
    be the address that will actually sign it). Funds the CoW vault relayer's
    allowance first if short, then gates the order exactly like a memo-deposit
    swap gates its tx, before ever asking for a signature.
    """
    from swapsack.cow import (
        COW_ASSETS,
        VAULT_RELAYER,
        CowError,
        build_order,
        quote_pair,
        sell_units,
    )
    from swapsack.verify import CowOrderPlan, verify_cow_order

    if not backend.serves(from_asset, to_asset):
        print(
            f"ABORTED: cow cannot serve {args.from_} -> {args.to_} "
            "(same-chain ERC-20 sell, ERC-20/ETH buy only)",
            file=sys.stderr,
        )
        return 1

    sell_contract, sell_decimals = COW_ASSETS[from_asset]
    buy_contract, buy_decimals = COW_ASSETS[to_asset]
    # Scale the *requested* amount ourselves: the verify gate and the approval
    # below bind to this (not the quote's own total), so it must use the same
    # conversion quote_pair sends to the API — hence the shared sell_units.
    sell_amount = sell_units(amount, sell_decimals)
    with backend.client as client:
        try:
            quote = quote_pair(
                client,
                from_asset,
                to_asset,
                amount,
                from_address=from_address,
                receiver=dest,
            )
        except (CowError, *HTTP_ERRORS) as exc:
            print(f"ABORTED: cow quote failed: {exc}", file=sys.stderr)
            return 1

        order = build_order(
            quote, tolerance_bps=_tolerance(args, default=DEFAULT_COW_TOLERANCE_BPS)
        )
        plan = CowOrderPlan(
            sell_token=sell_contract,
            buy_token=buy_contract,
            receiver=dest,
            sell_amount=sell_amount,
            min_buy_amount=int(order["buyAmount"]),
            expiry=quote.valid_to,
        )
        now = int(time.time())
        problems = verify_cow_order(order=order, plan=plan, now=now)

        current_allowance = adapter.fetch_token_allowance(
            sell_contract, from_address, VAULT_RELAYER
        )
        approvals = adapter.build_and_verify_approvals(
            mnemonic=mnemonic,
            token=sell_contract,
            spender=VAULT_RELAYER,
            amount=sell_amount,
            current_allowance=current_allowance,
            nonce=nonce,
            max_fee_per_gas=max_fee_per_gas,
            max_priority_fee_per_gas=max_priority_fee_per_gas,
            max_fee_wei=adapter.max_fee_wei,
        )
        problems = problems + approvals.problems

        sell_in = quote.sell_amount_total / 10**sell_decimals
        out = quote.expected_amount_out / asset_unit(to_asset)
        buy_floor = int(order["buyAmount"]) / 10**buy_decimals
        print(f"via:     {backend.name}")
        print(f"sell:    {sell_in:.6f} {args.from_} (signed order, no vault/memo)")
        print(f"expect:  {out:.8f} {args.to_} -> {dest}  (floor {buy_floor:.6f})")
        print(f"valid:   order usable until unix {order['validTo']}")
        _print_swap_costs(
            quote, args.from_, args.to_, amount, price_check=args.price_check
        )
        if approvals.built.txs:
            print(
                f"approve: {len(approvals.built.txs)} tx to fund the CoW vault "
                "relayer allowance"
            )

        if problems:
            print("VERIFY GATE FAILED — not safe to sign:", file=sys.stderr)
            for problem in problems:
                print(f"  - {problem}", file=sys.stderr)
            return 1
        if not args.confirm:
            print(
                "\nDRY RUN — verified OK, not signed/submitted. Re-run with "
                "--confirm to send."
            )
            return 0
        if not args.yes:
            prompt = "\nSign and submit the CoW order shown above? type 'yes': "
            if input(prompt).strip() != "yes":
                print("aborted, not submitted.")
                return 0
        if int(time.time()) >= order["validTo"]:
            print("ABORTED: order expired while confirming; re-run.", file=sys.stderr)
            return 1

        if approvals.built.txs:
            raws = adapter.sign(approvals.built)
            try:
                approval_txid = adapter.broadcast(raws)
            except BroadcastError as exc:
                print(f"BROADCAST FAILED (approval): {exc}", file=sys.stderr)
                return 1
            # The orderbook validates the allowance at placement, so it must be
            # mined before we submit — otherwise the order is rejected, gas is
            # spent and an exact-amount allowance dangles. Wait for the receipt.
            print("approve: broadcast; waiting for it to mine before submitting…")
            receipt = adapter.wait_for_receipt(approval_txid)
            if receipt is None:
                print(
                    "TIMED OUT waiting for the approval to mine. It is still "
                    "pending — once it confirms, re-run the same command: the "
                    "allowance will already be in place, so no new approval is "
                    "sent and the order goes straight out.",
                    file=sys.stderr,
                )
                return 1
            if receipt.get("status") == "0x0":
                print(
                    "ABORTED: the approval transaction reverted; allowance not "
                    "set, order not submitted.",
                    file=sys.stderr,
                )
                return 1

        signature = adapter.sign_cow_order(order, mnemonic)
        try:
            uid = client.submit_order(
                order,
                signature=signature,
                from_address=from_address,
                quote_id=quote.quote_id,
            )
        except (CowError, *HTTP_ERRORS) as exc:
            print(f"ORDER SUBMIT FAILED: {exc}", file=sys.stderr)
            return 1
        print(f"\nORDER submitted, uid: {uid}")
        print(f"track: swapsack status {uid}")
        return 0


def _swap_from_tron(args: argparse.Namespace) -> int:
    from swapsack.chains.coins import InsufficientFunds, token_sweep_amount

    is_token = "-" in ASSET[args.from_]
    sweep = args.amount == "max"
    if sweep and not is_token:
        # A native TRX sweep would need a TRX reserve for bandwidth/energy.
        print("--amount max is not supported for native TRX yet", file=sys.stderr)
        return 2
    if is_token:
        _warn(
            "TRC-20 source — the transfer burns TRX for energy (~15 TRX cap), "
            "separate from the USDT sent:",
            "keep spare TRX in the account, and note TRON deposits are routerless "
            "and unrefundable if the memo/vault is wrong (the verify gate checks both)",
        )

    mnemonic, passphrase = _load_mnemonic(args)
    dest = _resolve_destination(args, mnemonic, passphrase)
    if dest is None:
        print("a --dest address is required for this destination", file=sys.stderr)
        return 2

    with _tron_adapter(args, passphrase) as adapter:
        if sweep:
            # A token sweep sends the whole balance — energy is paid in TRX, not
            # the token, so the amount is exact.
            contract, decimals = adapter.token_contract_and_decimals(ASSET[args.from_])
            try:
                amount = token_sweep_amount(
                    adapter.fetch_token_balance(
                        contract, adapter.derive_address(mnemonic)
                    ),
                    decimals,
                )
            except InsufficientFunds as exc:
                print(f"ABORTED: {exc}", file=sys.stderr)
                return 1
        else:
            amount = _base_units(args.amount)
        request = SwapRequest(
            from_asset=ASSET[args.from_],
            to_asset=ASSET[args.to_],
            amount=amount,
            destination=dest,
        )
        try:
            backend = _select_backend(
                args,
                from_asset=request.from_asset,
                to_asset=request.to_asset,
                amount=amount,
                destination=dest,
                tolerance_bps=_tolerance(args),
                executors=MEMO_DEPOSIT_ONLY,
            )
            with backend.client as thor:
                prepared = prepare_swap(
                    thorchain=thor,
                    adapter=adapter,
                    request=request,
                    now=int(time.time()),
                    mnemonic=mnemonic,
                    tolerance_bps=_tolerance(args),
                    **_streaming_kwargs(args),
                )
        except (SwapAborted, ValueError) as exc:
            print(f"ABORTED: {exc}", file=sys.stderr)
            return 1

        out = prepared.quote.expected_amount_out / asset_unit(ASSET[args.to_])
        vault = prepared.quote.inbound_address
        print(f"via:     {backend.name}")
        if is_token:
            print(f"send:    {amount / THORCHAIN_UNIT:.6f} {args.from_} to {vault}")
        else:
            print(f"send:    {prepared.plan.amount_sun} sun to {vault}")
        print(f"expect:  {out:.8f} {args.to_} -> {dest}")
        print(f"memo:    {prepared.quote.memo}")
        _print_swap_costs(
            prepared.quote, args.from_, args.to_, amount, price_check=args.price_check
        )
        print("inbound: paid from spare TRX (bandwidth/energy), NOT the sent amount")
        print("         -> keep some TRX headroom below your balance")
        return _confirm_and_execute(prepared, adapter, args)


def _swap_from_cosmos(args: argparse.Namespace, adapter_factory) -> int:  # noqa: ANN001
    """Swap FROM a THORChain-family native asset (CACAO/RUNE) via MsgDeposit."""
    if args.amount == "max":
        # A native sweep can't be exact — the chain charges a fixed native fee
        # separately from the deposited amount (same as native TRX).
        print(
            f"--amount max is not supported for native {args.from_} yet",
            file=sys.stderr,
        )
        return 2
    mnemonic, passphrase = _load_mnemonic(args)
    dest = _resolve_destination(args, mnemonic, passphrase)
    if dest is None:
        print("a --dest address is required for this destination", file=sys.stderr)
        return 2

    with adapter_factory(args, passphrase) as adapter:
        from swapsack.backends import NATIVE_HOME_BACKEND, get_backend

        # A native source deposits on its own network via MsgDeposit, so only
        # the home network's backend can serve it — no price routing here, and
        # an explicit foreign --backend would send a foreign-priced memo.
        home = NATIVE_HOME_BACKEND[adapter.chain]
        if args.backend not in ("auto", home):
            print(
                f"ABORTED: native {adapter.symbol} swaps deposit on "
                f"{adapter.chain} itself; only the {home} backend can serve "
                f"them (got --backend {args.backend})",
                file=sys.stderr,
            )
            return 1
        # CACAO is 1e10, RUNE is 1e8; the quote API speaks the asset's native
        # unit, so the scaled amount goes through as-is.
        unit = 10**adapter.decimals
        amount = _base_units(args.amount, unit)
        request = SwapRequest(
            from_asset=ASSET[args.from_],
            to_asset=ASSET[args.to_],
            amount=amount,
            destination=dest,
        )
        try:
            backend = get_backend(home)
            with backend.client as thor:
                prepared = prepare_swap(
                    thorchain=thor,
                    adapter=adapter,
                    request=request,
                    now=int(time.time()),
                    mnemonic=mnemonic,
                    tolerance_bps=_tolerance(args),
                    **_streaming_kwargs(args),
                )
        except (SwapAborted, ValueError) as exc:
            print(f"ABORTED: {exc}", file=sys.stderr)
            return 1

        out = prepared.quote.expected_amount_out / asset_unit(ASSET[args.to_])
        print(f"via:     {backend.name}")
        print(f"deposit: {amount / unit:.8f} {adapter.symbol} (MsgDeposit, no vault)")
        print(f"expect:  {out:.8f} {args.to_} -> {dest}")
        print(f"memo:    {prepared.quote.memo}")
        _print_swap_costs(
            prepared.quote, args.from_, args.to_, amount, price_check=args.price_check
        )
        print(
            f"inbound: {adapter.chain} charges a fixed native {adapter.symbol} tx fee, "
            "separate from"
        )
        print(
            f"         the deposit -> keep a little {adapter.symbol} headroom below "
            "your balance"
        )
        return _confirm_and_execute(prepared, adapter, args)


def cmd_add_liquidity(args: argparse.Namespace) -> int:
    from swapsack.liquidity import add_liquidity_memo

    pool = ASSET[args.asset]
    if getattr(args, "address", None) is not None:
        if getattr(args, "symmetric", False) or getattr(args, "protocol_only", False):
            print(
                "--address picks the address a single-sided add is spent from; it "
                "cannot be combined with --symmetric or --protocol-only",
                file=sys.stderr,
            )
            return 2
        if not _lp_address_ok(args, pool, adding=True):
            return 2
    if getattr(args, "symmetric", False):
        return _liquidity_symmetric(args, pool)
    if getattr(args, "protocol_only", False):
        return _liquidity_protocol_only(args, pool)
    sweep = args.amount == "max"
    amount = None if sweep else _base_units(args.amount)
    return _liquidity(args, memo=add_liquidity_memo(pool), amount=amount, sweep=sweep)


def cmd_withdraw_liquidity(args: argparse.Namespace) -> int:
    from swapsack.liquidity import withdraw_liquidity_memo

    pool = ASSET[args.asset]
    memo = withdraw_liquidity_memo(pool, args.bps)
    # Before any keystore or network work, and before the symmetric lookup in
    # particular: asking a backend that does not run this pool would fail as
    # "cannot tell what kind of position this is" rather than as the wrong
    # backend, which is what it actually is.
    factory = _lp_asset_factory(pool.split(".", 1)[0])
    if factory is not None and _lp_backend_refused(args, factory(args)):
        return 2
    if args.protocol_only and (args.backend != "maya" or args.address is not None):
        print(
            "--protocol-only needs --backend maya, and cannot be combined with "
            "--address (which names a position that pays only in its own asset)",
            file=sys.stderr,
        )
        return 2
    if args.address is not None and not _lp_address_ok(args, pool):
        return 2
    # Also before the keystore: a paused or halted network fails the trigger
    # on-chain whichever side it is sent from, and the fee is spent.
    try:
        with _liquidity_client(args) as be:
            require_lp_withdraw_open(
                be, pool.split(".", 1)[0], protocol_payout=args.protocol_only
            )
    except (SwapAborted, ValueError, *HTTP_ERRORS) as exc:
        print(f"ABORTED: {exc}", file=sys.stderr)
        return 1
    # Loaded once and threaded through: routing has to derive the maya1/thor1
    # address to find out which kind of position this is, and the withdraw
    # itself needs the seed again — but the user gets one passphrase prompt.
    credentials = _load_mnemonic(args)
    if args.address is not None:
        # It names an asset-chain position. Any RUNE/CACAO-side one in the
        # same pool is a different position, so do not route to it.
        return _liquidity(args, memo=memo, amount=None, credentials=credentials)
    try:
        position = _protocol_side_position(args, pool, credentials)
    except SwapAborted as exc:
        print(f"ABORTED: {exc}", file=sys.stderr)
        return 1
    if position is not None:
        return _withdraw_from_protocol_side(args, memo, credentials, position)
    if args.protocol_only:
        print(
            f"ABORTED: no two-sided or CACAO-only {pool} position found; a "
            f"one-sided {args.asset} position is paid out only in its own asset",
            file=sys.stderr,
        )
        return 1
    return _liquidity(args, memo=memo, amount=None, credentials=credentials)


def _lp_address_ok(
    args: argparse.Namespace, pool: str, *, adding: bool = False
) -> bool:
    """Check ``--address`` and store its canonical form; print why if unusable.

    ``adding`` leaves out the chains whose adapter picks an add's address (ADA).
    """
    chain = pool.split(".", 1)[0]
    chains = [
        name
        for name, factory in _UTXO_ADAPTERS.items()
        if not (adding and getattr(factory(args), "lp_receive_address_only", False))
    ]
    if chain not in chains:
        print(
            f"--address only applies to {', '.join(chains)}, not {args.asset}",
            file=sys.stderr,
        )
        return False
    problem = validate_destination_address(chain, args.address)
    if problem:
        print(f"--address: {problem}", file=sys.stderr)
        return False
    args.address = canonical_address(chain, args.address)
    return True


def _protocol_side_position(  # noqa: ANN202 (thorchain.LiquidityPosition | None)
    args: argparse.Namespace, pool: str, credentials: tuple[str, str]
):
    """The LP record filed under our RUNE/CACAO address, or ``None``.

    That is where a **symmetric** position lives, and *only* there — the asset
    address answers a zeros stub for it (the same lookup that once hid it from
    `balance`). A single-sided position is the other way round, so ``None``
    means "withdraw from the asset chain as before".

    A failed lookup raises rather than answering ``None``: falling back to the
    asset-chain trigger on a symmetric position spends a transaction that
    cannot match anything, and the user would read the silence as a completed
    exit.
    """
    mnemonic, passphrase = credentials
    with _protocol_adapter(args, passphrase) as protocol, _liquidity_client(args) as be:
        try:
            return be.liquidity_provider(pool, protocol.derive_address(mnemonic))
        except HTTP_ERRORS as exc:
            raise SwapAborted(
                f"cannot tell whether this is a symmetric position "
                f"({args.backend} LP lookup failed: {exc}); refusing to send a "
                f"withdraw trigger that may not match it"
            ) from exc


def _withdraw_from_protocol_side(
    args: argparse.Namespace,
    memo: str,
    credentials: tuple[str, str],
    position,  # noqa: ANN001 (thorchain.LiquidityPosition)
) -> int:
    """Withdraw a symmetric position by triggering from the RUNE/CACAO side.

    A native ``MsgDeposit`` carrying dust and the ordinary ``-:POOL:<bps>``
    memo. Both sides come back proportionally — the asset to the asset address
    the protocol has on file, the RUNE/CACAO to the address that signs this.
    With ``--protocol-only`` the memo names CACAO, and everything comes there.
    """
    from swapsack.liquidity import (
        WITHDRAW_TRIGGER_AMOUNT,
        one_sided_payout,
        withdraw_liquidity_memo,
    )

    # An add still waiting for its other leg: no units, and the network returns
    # what did arrive, all of it and each coin on its own chain, whatever the
    # memo asks for (mayanode withdraw_current.go, the lp.Units.IsZero branch).
    pending = not position.units
    if pending and args.protocol_only and position.pending_asset:
        print(
            f"ABORTED: this {position.pool} position is a pending add. Maya "
            f"returns its {args.asset} on the asset's own chain and not as "
            f"CACAO, and it may be stuck there while signing is halted. Try "
            f"without --protocol-only once the halts are over",
            file=sys.stderr,
        )
        return 1
    # A position with no asset address is paid out in RUNE/CACAO regardless.
    convert = args.protocol_only and bool(position.asset_address) and not pending
    payout = 0
    if convert:
        try:
            with _liquidity_client(args) as be:
                depth = be.pool(position.pool)
            if depth.status != "Available":
                raise SwapAborted(
                    f"the {position.pool} pool is {depth.status or 'of unknown status'}"
                    f"; Maya converts a withdraw only while it is Available"
                )
            share = position.protocol_redeem_value * args.bps // 10000
            payout = one_sided_payout(share, depth.balance_protocol)
        except (SwapAborted, ValueError, *HTTP_ERRORS) as exc:
            print(f"ABORTED: {exc}", file=sys.stderr)
            return 1
        memo = withdraw_liquidity_memo(position.pool, args.bps, ASSET["CACAO"])

    _warn_liquidity_risks()
    mnemonic, passphrase = credentials
    with _protocol_adapter(args, passphrase) as protocol:
        address = protocol.derive_address(mnemonic)
        prepared = protocol.build_and_verify_native_deposit(
            memo=memo,
            amount=WITHDRAW_TRIGGER_AMOUNT,
            mnemonic=mnemonic,
            now=int(time.time()),
        )
        # No asset address: a RUNE/CACAO-only add, which the protocol pays
        # out wholly on its own side.
        kind = "SYMMETRIC" if position.asset_address else f"{protocol.symbol}-ONLY"
        if pending:
            print(f"withdraw: a PENDING {position.pool} add, all of it, whatever --bps")
        else:
            print(
                f"withdraw: {args.bps / 100:.2f}% of a {kind} {position.pool} "
                f"position ({protocol.symbol}-side, units {position.units})"
            )
        print(
            f"trigger:  dust {protocol.symbol} MsgDeposit on {protocol.chain} "
            f"from {address}"
        )
        print(f"memo:     {memo}")
        if pending:
            parts = []
            if position.pending_asset:
                amount = position.pending_asset / THORCHAIN_UNIT
                parts.append(f"{amount:.8f} {args.asset} to {position.asset_address}")
            if position.pending_protocol:
                amount = position.pending_protocol / 10**protocol.decimals
                parts.append(f"{amount:.4f} {protocol.symbol} to {address}")
            print(f"returns:  {', '.join(parts) or 'nothing'}, before fees")
        elif convert:
            print(
                f"returns:  everything as {protocol.symbol} to {address}, about "
                f"{payout / 10**protocol.decimals:.4f} before fees"
            )
        elif position.asset_address:
            print(
                f"returns:  the asset side to {position.asset_address}, "
                f"the {protocol.symbol} side to {address}"
            )
        else:
            print(f"returns:  everything as {protocol.symbol} to {address}")
        print(f"max fee:  {protocol.chain}'s fixed native tx fee")
        return _confirm_and_execute(prepared, protocol, args)


def _warn_liquidity_risks() -> None:
    """The risks every LP op carries, single-sided or symmetric."""
    _warn(
        "only add liquidity that you can afford to lose, risks include:",
        "experimental feature - bugs may cause lost funds",
        "you're exposed to RUNE/CACAO volatility",
        "volatility may cause arbitrageurs to eat your funds",
        "for small amounts, the networking fees will probably outsize any win",
    )


def _liquidity(
    args: argparse.Namespace,
    *,
    memo: str,
    amount: int | None,
    sweep: bool = False,
    credentials: tuple[str, str] | None = None,
) -> int:
    """Dispatch an LP add/withdraw to the asset chain's own path.

    ``credentials`` is an already-loaded ``(mnemonic, bip39_passphrase)``, so a
    caller that had to open the keystore to *route* the command (see
    `cmd_withdraw_liquidity`) does not make the user type the passphrase twice.
    """
    _warn_liquidity_risks()
    asset = ASSET[args.asset]
    chain = asset.split(".", 1)[0]
    if "-" in asset and chain not in _EVM_ADAPTERS:
        # Only ERC-20 LP on a spendable EVM chain is wired (via that chain's
        # Maya router). USDT-TRON has no Maya pool; there's nowhere to provide
        # it. The guard reads the registry rather than naming ETH so that
        # adding an EVM chain does not silently leave its token pools refused.
        print(f"token liquidity is only supported for EVM tokens, not {args.asset}")
        return 2
    # Refuse a backend that can't host the pool up front, before any keystore or
    # network work — uniformly for every chain that has an adapter. This was
    # once wired only into the DASH/ZEC branches, so an lp_backends restriction
    # on any other adapter was silently ignored. The throwaway adapter does no
    # I/O at construction; it only carries the class attrs.
    factory = _lp_asset_factory(chain)
    if factory is not None and _lp_backend_refused(args, factory(args)):
        return 2
    utxo = _UTXO_ADAPTERS.get(chain)
    if utxo is not None:
        return _liquidity_utxo(
            args,
            utxo,
            memo=memo,
            amount=amount,
            sweep=sweep,
            credentials=credentials,
        )
    evm = _EVM_ADAPTERS.get(chain)
    if evm is not None:
        return _liquidity_evm(
            args,
            evm,
            memo=memo,
            amount=amount,
            sweep=sweep,
            credentials=credentials,
        )
    if chain == "TRON":
        return _liquidity_tron(
            args, memo=memo, amount=amount, sweep=sweep, credentials=credentials
        )
    print(f"liquidity on {chain} is not implemented", file=sys.stderr)
    return 2


def _lp_asset_factory(chain: str):  # noqa: ANN202 (Callable[..., ChainAdapter] | None)
    """The adapter factory an LP op on ``chain`` builds through, or ``None``.

    One lookup for both callers, so the "which chains can hold liquidity" answer
    cannot differ between routing a withdraw and executing one. TRON is absent
    deliberately: it has its own path and no `lp_backends` restriction to check.
    """
    return _UTXO_ADAPTERS.get(chain) or _EVM_ADAPTERS.get(chain)


def _lp_backend_refused(args: argparse.Namespace, adapter: object) -> bool:
    """Refuse an LP request against a backend that cannot host the pool.

    Checked up front, before any keystore/network work: LP has no 'auto'
    routing (it's a choice of network/pairing), so the user must name a
    backend the chain's pools exist on (the adapter's ``lp_backends``).
    ``adapter`` may be a class or an instance — only class attributes are read.
    """
    allowed = getattr(adapter, "lp_backends", None)
    if allowed is None or args.backend in allowed:
        return False
    if not allowed:
        # () means pool-less everywhere (BSC; CACAO, the settlement asset).
        # There is no backend to suggest, and allowed[0] would IndexError.
        print(
            f"{adapter.chain} has no liquidity pools on any backend",
            file=sys.stderr,
        )
        return True
    print(
        f"{adapter.chain} liquidity exists only on {'/'.join(allowed)} — "
        f"re-run with --backend {allowed[0]}",
        file=sys.stderr,
    )
    return True


def _liquidity_utxo(
    args: argparse.Namespace,
    adapter_factory,  # noqa: ANN001 (Callable[..., BtcAdapter | DashAdapter | ZecAdapter])
    *,
    memo: str,
    amount: int | None,
    sweep: bool = False,
    credentials: tuple[str, str] | None = None,
) -> int:
    from swapsack.chains.coins import InsufficientFunds
    from swapsack.swap import prepare_liquidity

    mnemonic, passphrase = credentials or _load_mnemonic(args)
    with adapter_factory(args, passphrase) as adapter, _liquidity_client(args) as thor:
        records = _scan_used(adapter, mnemonic)
        utxos = _spendable_utxos(adapter, mnemonic, args, records)
        fee_rate = adapter.fetch_fee_rate(_fee_blocks(args))
        if memo.startswith("-"):
            try:
                utxos, untouched = _withdraw_trigger_utxos(
                    args, adapter, thor, memo, records, utxos, fee_rate
                )
            except SwapAborted as exc:
                print(f"ABORTED: {exc}", file=sys.stderr)
                return 1
        elsewhere = 0  # spendable, but not on the address an add is pinned to
        pinned = None
        if utxos and memo.startswith("+"):
            total = sum(u.value for u in utxos)
            try:
                utxos, pinned = _add_source_utxos(
                    args, adapter, records, utxos, sweep=sweep
                )
            except SwapAborted as exc:
                print(f"ABORTED: {exc}", file=sys.stderr)
                return 1
            elsewhere = total - sum(u.value for u in utxos)
        if not utxos:
            print(
                f"no spendable {adapter.chain} (add needs funds; withdraw needs "
                f"a little {adapter.chain} in-wallet for the trigger tx)",
                file=sys.stderr,
            )
            return 1
        # The position's address keeps the change of an add and of a withdraw:
        # what is left of the position can only be withdrawn from there.
        holder = utxos[0].address if memo.startswith("-") else pinned
        change_address = holder or adapter.derive_address(mnemonic, adapter.change_path)
        utxos = _price_unconfirmed(
            adapter, utxos, fee_rate, owned={a for _, a, _ in records}
        )
        if sweep:
            total = sum(u.value for u in utxos)
            try:
                amount, _ = adapter.sweep_send_amount(
                    total,
                    len(utxos),
                    fee_rate,
                    memo_len=len(memo.encode()),
                    extra_fee=cpfp_surcharge(utxos),
                )
            except InsufficientFunds as exc:
                print(f"ABORTED: {exc}", file=sys.stderr)
                return 1
        try:
            prepared = prepare_liquidity(
                thorchain=thor,
                adapter=adapter,
                memo=memo,
                amount=amount,
                now=int(time.time()),
                mnemonic=mnemonic,
                scanned_utxos=utxos,
                fee_rate=fee_rate,
                change_address=change_address,
                max_fee=_max_fee(args, adapter),
                sweep=sweep,
            )
        except (SwapAborted, InsufficientFunds) as exc:
            # Non-sweep LP: InsufficientFunds escapes select_coins inside
            # build_and_verify_deposit; catch it here so the user sees ABORTED,
            # not a raw traceback.
            print(f"ABORTED: {exc}", file=sys.stderr)
            if elsewhere and isinstance(exc, InsufficientFunds):
                print(
                    f"an add is spent only from {pinned}; another "
                    f"{elsewhere / THORCHAIN_UNIT:.8f} {adapter.chain} sits on "
                    f"other addresses of yours. Send it there first, or add less",
                    file=sys.stderr,
                )
            if memo.startswith("-") and isinstance(exc, InsufficientFunds):
                hint = _funding_hint(adapter, thor, memo, holder, fee_rate)
                print(
                    f"the withdraw must come from {holder}, so fund it first{hint}",
                    file=sys.stderr,
                )
            return 1
        vault = adapter.display_address(prepared.plan.inbound_address)
        if pinned:
            print(
                f"add:     the {memo.split(':')[1]} position will be held by {pinned}"
            )
        if memo.startswith("-"):
            # The memo is the same for every position in the pool; the sender
            # decides which one goes, so the user must see it before confirming.
            print(
                f"withdraw: {args.bps / 100:.2f}% of the {memo.split(':')[1]} "
                f"position held by {utxos[0].address}"
            )
            if untouched:
                print(f"untouched: {untouched}")
        print(
            f"send:    {prepared.plan.amount} base units (1e-8 {adapter.chain}) "
            f"to {vault}"
        )
        print(f"memo:    {memo}")
        label = adapter.chain.lower()
        rate = f"@ {fee_rate}/vB" if fee_rate else getattr(adapter, "fee_basis", "")
        eur = _eur_suffix(
            prepared.built.fee / THORCHAIN_UNIT,
            adapter.chain,
            price_check=args.price_check,
        )
        print(f"{label} fee: {prepared.built.fee} {rate}{eur}{_fee_note(prepared)}")
        return _confirm_and_execute(prepared, adapter, args)


def _add_source_utxos(
    args: argparse.Namespace,
    adapter,  # noqa: ANN001 (any UTXO-chain adapter)
    records: list,
    utxos: list[Utxo],
    *,
    sweep: bool,
) -> tuple[list[Utxo], str | None]:
    """The UTXOs a liquidity add may spend, and the one address they are on.

    The position belongs to the address of the deposit's first input, and only
    a withdraw sent from that address reaches it. Spending a single address
    decides which one that is, and the change going back to it can pay for the
    withdraw, if there is enough of it. The address is ``--address``, or else
    the one with the most to spend.

    The address is ``None`` for an adapter that pins its deposits itself
    (``lp_receive_address_only``: ADA).
    Raises :class:`SwapAborted` when ``--address`` cannot be used, or when
    ``--amount max`` would leave another address out unasked.
    """
    wanted = args.address
    if getattr(adapter, "lp_receive_address_only", False):
        if wanted is not None:
            raise SwapAborted(
                f"--address cannot be used to add {adapter.chain}: its liquidity "
                f"always uses your first address"
            )
        return utxos, None
    if wanted is not None and wanted not in {address for _, address, _ in records}:
        raise SwapAborted(
            f"{wanted} is not one of your {len(records)} used {adapter.chain} addresses"
        )
    totals: dict[str, int] = {}
    for u in utxos:
        totals[u.address] = totals.get(u.address, 0) + u.value
    if wanted is not None and wanted not in totals:
        raise SwapAborted(f"{wanted} has no spendable {adapter.chain}")
    if wanted is None and sweep and len(totals) > 1:
        listed = ", ".join(
            f"{address}: {value / THORCHAIN_UNIT:.8f}"
            for address, value in totals.items()
        )
        raise SwapAborted(
            f"an add is spent from one address, and your {adapter.chain} is on "
            f"{len(totals)} ({listed}). Send it all to one of them first, or pick "
            f"one with --address to add all it holds"
        )
    source = wanted or max(totals, key=totals.__getitem__)
    return [u for u in utxos if u.address == source], source


def _withdraw_trigger_utxos(
    args: argparse.Namespace,
    adapter,  # noqa: ANN001 (any UTXO-chain adapter)
    thor,  # noqa: ANN001 (ThorchainClient)
    memo: str,
    records: list,
    utxos: list[Utxo],
    fee_rate: float,
) -> tuple[list[Utxo], str | None]:
    """The UTXOs a single-sided withdraw trigger may spend: the holder's only.

    The network matches a withdraw to the address that *sent* the trigger, so
    an input from any other address makes it a deposit that withdraws nothing
    (and, at dust size, is simply lost). The position's address is found the
    way `balance` finds it, by asking the backend about every used address —
    or only about ``--address``, when the user named one.
    With ``--address``, the other used addresses are still asked, so the
    summary can say which positions this withdraw leaves untouched: that is
    the second element, ``None`` when there are none. A failed lookup there
    does not block the withdraw, but the note says so.
    Raises :class:`SwapAborted` when no used address holds a position, when
    several do and none was named, or when the one that does has nothing left
    to spend — then the user must fund it.
    """
    pool = memo.split(":")[1]
    candidates = [address for _, address, _ in records]
    wanted = args.address
    if wanted is not None and wanted not in candidates:
        raise SwapAborted(
            f"{wanted} is not one of your {len(records)} used {adapter.chain} addresses"
        )
    holders = {}  # address -> pool units
    unchecked = False  # an address other than --address failed to answer
    for address in candidates:
        try:
            position = thor.liquidity_provider(pool, address)
        except HTTP_ERRORS as exc:
            if wanted is not None and address != wanted:
                unchecked = True
                continue
            raise SwapAborted(
                f"{args.backend} LP lookup failed ({exc}); cannot tell which "
                f"address must send the withdraw trigger"
            ) from exc
        if position is not None:
            holders[address] = position.units
    untouched = None
    if wanted is not None:
        others = {a: u for a, u in holders.items() if a != wanted}
        notes = []
        if others:
            # Shares of the units, as they need no price to be exact.
            total = sum(holders.values()) or 1  # a pending add has no units yet
            listed = ", ".join(
                f"{a} ({u / total:.1%} of your units)" for a, u in others.items()
            )
            more = f"{len(others)} more {pool} position"
            notes.append(f"{more}{'s' if len(others) > 1 else ''}: {listed}")
        if unchecked:
            other = "some of your other" if others else "your other"
            notes.append(
                f"could not check {other} {adapter.chain} addresses for "
                f"{pool} positions; `swapsack balance` lists them"
            )
        untouched = "; ".join(notes) or None
        holders = {a: u for a, u in holders.items() if a == wanted}
    if not holders:
        where = wanted or f"any of your {len(records)} used {adapter.chain} addresses"
        elsewhere = f" ({untouched})" if untouched else ""
        raise SwapAborted(
            f"no {pool} position on {args.backend} under {where}; a trigger would "
            f"withdraw nothing{elsewhere} (see `swapsack balance`)"
        )
    if len(holders) > 1:
        # One trigger withdraws one address's position; which one is the
        # user's call. Shares of the units, as they need no price to be exact.
        total = sum(holders.values()) or 1  # a pending add has no units yet
        sizes = ", ".join(
            f"{address}: {units / total:.1%}" for address, units in holders.items()
        )
        raise SwapAborted(
            f"{len(holders)} of your {adapter.chain} addresses hold a {pool} "
            f"position; pick the one to withdraw with --address (with each "
            f"one's share of your total: {sizes})"
        )
    (holder,) = holders
    mine = [u for u in utxos if u.address == holder]
    if not mine:
        held = (
            f"the {pool} position is held by {holder}, which has no spendable "
            f"{adapter.chain}. The withdraw trigger must come from that "
            f"address, so fund it first"
        )
        raise SwapAborted(
            f"{held}{_funding_hint(adapter, thor, memo, holder, fee_rate)}"
        )
    return mine, untouched


def _funding_hint(
    adapter,  # noqa: ANN001 (any UTXO-chain adapter)
    thor,  # noqa: ANN001 (ThorchainClient)
    memo: str,
    holder: str,
    fee_rate: float,
) -> str:
    """How much to send ``holder`` so that a withdraw trigger from it works.

    The trigger, its fee twice over (the estimate is for a change-less spend),
    and one more trigger's worth as change: a change output under the chain's
    floor is folded into the fee, which can then trip ``--max-fee`` (ADA's
    min-ADA does exactly that to a bare 2 x trigger).
    """
    from swapsack.chains.coins import InsufficientFunds

    try:
        status = thor.inbound_addresses().get(adapter.chain)
    except HTTP_ERRORS as exc:
        return f" (inbound lookup failed ({exc}), so no amount to suggest)"
    if status is None:
        return f" (the backend lists no {adapter.chain} vault, so no amount to suggest)"
    trigger = status.dust_threshold + adapter.amount_step
    try:
        _, fee = adapter.sweep_send_amount(
            trigger * 100, 1, fee_rate, memo_len=len(memo.encode())
        )
    except (InsufficientFunds, *HTTP_ERRORS) as exc:
        return (
            f" (fee estimate failed ({exc}): send the {trigger}-unit trigger plus fees)"
        )
    need = 2 * trigger + 2 * fee
    return (
        f", e.g. `swapsack send --asset {adapter.chain} --amount "
        f"{need / THORCHAIN_UNIT:.8f} {holder}`, and rerun once it confirms"
    )


def _eth_lp_build_kwargs(
    args: argparse.Namespace,
    adapter,  # noqa: ANN001 (EthAdapter)
    thor,  # noqa: ANN001 (ThorchainClient)
    *,
    from_address: str,
    asset: str,
    token_add: bool,
) -> tuple[dict[str, object], int]:
    """The ``build_and_verify_deposit`` kwargs for an ETH-chain LP leg.

    Shared by the single-sided and symmetric paths so the router lookup, the
    token-decimals lookup and the gas/fee plumbing exist once. Returns the
    kwargs and the deposited asset's decimals (18 for native ETH).
    """
    max_fee_per_gas, max_priority_fee_per_gas = adapter.fetch_fees()
    kwargs: dict[str, object] = {
        "nonce": adapter.get_nonce(from_address),
        "gas": args.eth_gas,
        "max_fee_per_gas": max_fee_per_gas,
        "max_priority_fee_per_gas": max_priority_fee_per_gas,
        "max_fee_wei": adapter.max_fee_wei,
    }
    if not token_add:
        return kwargs, 18
    token = asset.split("-", 1)[1]
    status = thor.inbound_addresses().get(adapter.chain)
    if not status or not status.router:
        raise SwapAborted(
            f"no {adapter.chain} router on this backend — token LP needs it"
        )
    kwargs["router"] = status.router
    # The adapter takes the contract explicitly; it must not parse it out of
    # the memo (a symmetric add memo has a suffix after the pool).
    kwargs["token"] = token
    _warn(
        "token liquidity add — 2 transactions (approve + deposit):",
        # The asset chain's own coin, not a hardcoded "ETH" — the same trap
        # _liquidity_symmetric's fee line already names. AVAX made it live.
        f"gas is paid in {adapter.native_symbol}, separate from the tokens deposited",
        "if the deposit fails after approve, a router allowance remains",
    )
    return kwargs, adapter.token_decimals(token)


def _liquidity_evm(
    args: argparse.Namespace,
    adapter_factory,  # noqa: ANN001 (Callable[..., EthAdapter | ArbAdapter])
    *,
    memo: str,
    amount: int | None,
    sweep: bool = False,
    credentials: tuple[str, str] | None = None,
) -> int:
    from swapsack.chains.coins import InsufficientFunds, token_sweep_amount
    from swapsack.chains.eth import eth_sweep_amount
    from swapsack.swap import prepare_liquidity

    asset = ASSET[args.asset]
    # A token *add* (approve + router deposit) is the only token op that needs
    # the router; a token *withdraw* is a native-coin dust trigger, handled
    # natively.
    token_add = memo.startswith("+") and "-" in asset
    mnemonic, passphrase = credentials or _load_mnemonic(args)
    with adapter_factory(args, passphrase) as adapter, _liquidity_client(args) as thor:
        from_address = adapter.derive_address(mnemonic)
        try:
            build_extra, decimals = _eth_lp_build_kwargs(
                args,
                adapter,
                thor,
                from_address=from_address,
                asset=asset,
                token_add=token_add,
            )
        except SwapAborted as exc:
            print(f"ABORTED: {exc}", file=sys.stderr)
            return 1
        try:
            if sweep and token_add:
                token = asset.split("-", 1)[1]
                amount = token_sweep_amount(
                    adapter.fetch_token_balance(token, from_address), decimals
                )
            elif sweep:
                amount = eth_sweep_amount(
                    adapter.fetch_balance(from_address),
                    gas=args.eth_gas,
                    max_fee_per_gas=build_extra["max_fee_per_gas"],
                )
        except InsufficientFunds as exc:
            print(f"ABORTED: {exc}", file=sys.stderr)
            return 1
        try:
            prepared = prepare_liquidity(
                thorchain=thor,
                adapter=adapter,
                memo=memo,
                amount=amount,
                now=int(time.time()),
                mnemonic=mnemonic,
                **build_extra,
            )
        except SwapAborted as exc:
            print(f"ABORTED: {exc}", file=sys.stderr)
            return 1
        if token_add:
            built = prepared.built
            print(
                f"send:    {built.native_amount / 10**decimals:.6f} {args.asset} "
                f"via router {built.router}"
            )
            print(f"vault:   {built.vault}")
        else:
            native_amt = prepared.plan.amount_wei / 10**18
            print(
                f"send:    {native_amt:.8f} {adapter.native_symbol} to "
                f"{prepared.plan.inbound_address}"
            )
        print(f"memo:    {memo}")
        return _print_evm_fee_and_execute(prepared, adapter, args)


# A symmetric add is offered only for account-model asset chains. The protocol
# pairs the two legs by matching each memo's referenced address against the other
# leg's *observed sender*, and only an account-model chain has one unambiguously:
# a multi-input UTXO tx does not, and the vin[0] convention is an assumption no
# testnet can verify for us. See docs/liquidity-symmetric.md.
_SYMMETRIC_ASSET_CHAINS = ("ETH", "ARB")


def _protocol_adapter(args: argparse.Namespace, passphrase: str = ""):  # noqa: ANN202
    """The RUNE/CACAO adapter for the LP backend — the symmetric add's other leg.

    Resolved through the module globals at call time (not a lookup table built
    at import) so the factories stay monkeypatchable in tests.
    """
    factory = _maya_adapter if args.backend == "maya" else _thor_adapter
    return factory(args, passphrase)


def _liquidity_symmetric(args: argparse.Namespace, pool: str) -> int:
    """Add liquidity to both sides of ``pool`` at once — two linked deposits."""
    from swapsack.swap import prepare_symmetric_liquidity

    chain = pool.split(".", 1)[0]
    # The same up-front refusal _liquidity makes, before any keystore or network
    # work. --symmetric has its own dispatch out of cmd_add_liquidity and so
    # skipped that guard entirely, reaching the backend's missing router only
    # after the risk warnings had printed and the passphrase had been asked for.
    factory = _lp_asset_factory(chain)
    if factory is not None and _lp_backend_refused(args, factory(args)):
        return 2
    if chain not in _SYMMETRIC_ASSET_CHAINS:
        print(
            f"--symmetric needs an account-model asset chain "
            f"({'/'.join(_SYMMETRIC_ASSET_CHAINS)}), not {chain}: the protocol "
            f"pairs the two legs by the asset leg's observed sender, and a UTXO "
            f"transaction has no single sender (the convention is vin[0], which "
            f"no testnet exists to verify). Use a single-sided add instead.",
            file=sys.stderr,
        )
        return 2
    if args.amount == "max":
        print(
            "--symmetric needs a definite --amount, not 'max': the RUNE/CACAO leg "
            "is computed from it at the current pool ratio, and a sweep would "
            "leave no gas for the asset leg either.",
            file=sys.stderr,
        )
        return 2
    _warn_liquidity_risks()
    _warn(
        "symmetric add — TWO irreversible transactions on two chains:",
        "they are prepared and verified together, and neither is broadcast "
        "unless both pass",
        "but if the second fails after the first is out, the position sits "
        "pending until the protocol refunds it",
        "symmetric avoids entry slip; it does NOT reduce your RUNE/CACAO "
        "exposure, which is ~50% of the position either way",
    )

    mnemonic, passphrase = _load_mnemonic(args)
    amount = _base_units(args.amount)
    token_add = "-" in pool
    asset_factory = _EVM_ADAPTERS[chain]
    with (
        asset_factory(args, passphrase) as adapter,
        _protocol_adapter(args, passphrase) as protocol,
        _liquidity_client(args) as thor,
    ):
        asset_address = adapter.derive_address(mnemonic)
        protocol_address = protocol.derive_address(mnemonic)
        try:
            build_extra, decimals = _eth_lp_build_kwargs(
                args,
                adapter,
                thor,
                from_address=asset_address,
                asset=pool,
                token_add=token_add,
            )
            prepared = prepare_symmetric_liquidity(
                thorchain=thor,
                asset_adapter=adapter,
                protocol_adapter=protocol,
                pool=pool,
                asset_amount=amount,
                asset_address=asset_address,
                protocol_address=protocol_address,
                mnemonic=mnemonic,
                now=int(time.time()),
                **build_extra,
            )
        except SwapAborted as exc:
            print(f"ABORTED: {exc}", file=sys.stderr)
            return 1
        _print_symmetric_legs(
            args,
            prepared,
            protocol,
            decimals=decimals,
            token_add=token_add,
            adapter=adapter,
        )
        return _confirm_and_execute_symmetric(prepared, adapter, protocol, args)


def _liquidity_protocol_only(args: argparse.Namespace, pool: str) -> int:
    """Add RUNE/CACAO alone to ``pool`` — ``--amount`` is the protocol asset."""
    from swapsack.swap import prepare_protocol_only_liquidity

    # The same up-front backend refusal as the other add paths, before any
    # keystore or network work: the pool has to exist on --backend.
    factory = _lp_asset_factory(pool.split(".", 1)[0])
    if factory is not None and _lp_backend_refused(args, factory(args)):
        return 2
    if args.amount == "max":
        print(
            "--protocol-only needs a definite --amount, not 'max': the chain "
            "charges its fixed native fee on top of the deposit.",
            file=sys.stderr,
        )
        return 2
    _warn_liquidity_risks()
    mnemonic, passphrase = _load_mnemonic(args)
    with (
        _protocol_adapter(args, passphrase) as protocol,
        _liquidity_client(args) as thor,
    ):
        _warn(
            f"{protocol.symbol}-only add:",
            "the pool rebalances around a one-sided deposit, so it takes entry "
            "slip like a single-sided asset add",
            f"it withdraws entirely as {protocol.symbol} (you never hold the "
            f"pool's asset), unless it joins a symmetric position you already "
            f"hold in this pool",
        )
        address = protocol.derive_address(mnemonic)
        unit = 10**protocol.decimals
        amount = _base_units(args.amount, unit)
        try:
            prepared, existing = prepare_protocol_only_liquidity(
                thorchain=thor,
                protocol_adapter=protocol,
                pool=pool,
                amount=amount,
                protocol_address=address,
                mnemonic=mnemonic,
                now=int(time.time()),
            )
        except SwapAborted as exc:
            print(f"ABORTED: {exc}", file=sys.stderr)
            return 1
        except HTTP_ERRORS as exc:
            # e.g. a pool this backend does not run: nothing was built.
            print(f"ABORTED: {args.backend} lookup failed: {exc}", file=sys.stderr)
            return 1
        print(
            f"deposit: {amount / unit:.8f} {protocol.symbol} into {pool} "
            f"(MsgDeposit on {protocol.chain}, no asset)"
        )
        print(f"from:    {address}")
        print(f"memo:    {prepared.plan.memo}")
        print(f"max fee: {protocol.chain}'s fixed native tx fee")
        if existing is not None and existing.asset_address:
            print(
                f"position joins your symmetric {pool} position (asset side "
                f"{existing.asset_address}) and withdraws proportionally with it"
            )
        else:
            print(f"position withdraws entirely as {protocol.symbol} to {address}")
        return _confirm_and_execute(prepared, protocol, args)


def cmd_pool_add(args: argparse.Namespace) -> int:
    """Deposit into the backend's protocol pool (``pool+``): Maya's CACAO Pool
    or THORChain's RUNEPool."""
    from swapsack.liquidity import PROTOCOL_POOLS
    from swapsack.swap import (
        BLOCK_SECONDS,
        pool_maturity_blocks,
        prepare_pool_deposit,
    )

    if args.amount == "max":
        print(
            f"{args.command} needs a definite --amount, not 'max': the chain "
            "charges its fixed native fee on top of the deposit.",
            file=sys.stderr,
        )
        return 2
    mnemonic, passphrase = _load_mnemonic(args)
    with (
        _protocol_adapter(args, passphrase) as protocol,
        _liquidity_client(args) as thor,
    ):
        symbol = protocol.symbol
        name = PROTOCOL_POOLS[thor.path_prefix].name
        _warn(
            f"only deposit {symbol} you can afford to lose, risks include:",
            "experimental feature - bugs may cause lost funds",
            "the protocol spreads it across every pool: impermanent loss "
            "against all of them, in proportions you do not choose",
            "withdrawals are locked until the deposit matures; another deposit "
            "restarts that lock for the whole position",
        )
        address = protocol.derive_address(mnemonic)
        unit = 10**protocol.decimals
        amount = _base_units(args.amount, unit)
        try:
            prepared = prepare_pool_deposit(
                thorchain=thor,
                protocol_adapter=protocol,
                amount=amount,
                address=address,
                mnemonic=mnemonic,
                now=int(time.time()),
            )
            maturity = pool_maturity_blocks(thor)
        except SwapAborted as exc:
            print(f"ABORTED: {exc}", file=sys.stderr)
            return 1
        print(f"deposit: {amount / unit:.8f} {symbol} into the {name}")
        print(f"from:    {address}")
        print(f"memo:    {prepared.plan.memo}")
        print(
            f"locked:  {maturity} blocks "
            f"(~{maturity * BLOCK_SECONDS / 86400:.0f} days) before any withdraw"
        )
        print(f"max fee: {protocol.chain}'s fixed native tx fee")
        return _confirm_and_execute(prepared, protocol, args)


def cmd_pool_withdraw(args: argparse.Namespace) -> int:
    """Withdraw ``--bps`` of the protocol-pool share (``pool-:<bps>``, zero coin)."""
    from swapsack.liquidity import PROTOCOL_POOLS
    from swapsack.swap import prepare_pool_withdraw

    mnemonic, passphrase = _load_mnemonic(args)
    with (
        _protocol_adapter(args, passphrase) as protocol,
        _liquidity_client(args) as thor,
    ):
        symbol = protocol.symbol
        address = protocol.derive_address(mnemonic)
        try:
            prepared, position = prepare_pool_withdraw(
                thorchain=thor,
                protocol_adapter=protocol,
                basis_points=args.bps,
                address=address,
                mnemonic=mnemonic,
                now=int(time.time()),
            )
        except (SwapAborted, ValueError) as exc:
            print(f"ABORTED: {exc}", file=sys.stderr)
            return 1
        unit = 10**protocol.decimals
        expect = position.value * args.bps // 10000
        print(
            f"withdraw: {args.bps / 100:.2f}% of the "
            f"{PROTOCOL_POOLS[thor.path_prefix].name} share (units {position.units})"
        )
        print(f"expect:   ~{expect / unit:.8f} {symbol} to {address}")
        print(f"memo:     {prepared.plan.memo} (deposits 0 {symbol})")
        print(f"max fee:  {protocol.chain}'s fixed native tx fee")
        return _confirm_and_execute(
            prepared,
            protocol,
            args,
            after_broadcast=lambda txid: _await_pool_withdraw(
                thor, address, position.units
            ),
        )


# A zero-coin deposit whose handler fails still returns code 0 (and the fee is
# kept), so only the provider record shows whether a withdraw happened. Polled
# for about ten blocks.
_POOL_WITHDRAW_POLLS = 10


def _await_pool_withdraw(thor, address: str, units_before: int) -> int:  # noqa: ANN001
    """Poll the provider record until its units drop; 1 if they never do."""
    from swapsack.swap import BLOCK_SECONDS

    for _ in range(_POOL_WITHDRAW_POLLS):
        time.sleep(BLOCK_SECONDS)
        try:
            position = thor.pool_provider(address)
        except HTTP_ERRORS:
            continue
        units = position.units if position is not None else 0
        if units < units_before:
            print(f"withdrawn: units {units_before} -> {units}")
            return 0
    print(
        f"WARNING: units unchanged after ~{_POOL_WITHDRAW_POLLS} blocks: the "
        f"network most likely refused the withdraw and kept the fee (a refused "
        f"zero-coin deposit still reports success). Check `swapsack balance`.",
        file=sys.stderr,
    )
    return 1


def _print_symmetric_legs(
    args: argparse.Namespace,
    prepared,  # noqa: ANN001 (swap.SymmetricPrepared)
    protocol,  # noqa: ANN001 (CosmosAdapter)
    *,
    decimals: int,
    token_add: bool,
    adapter,  # noqa: ANN001 (ChainAdapter — for its native fee symbol)
) -> None:
    built = prepared.asset.built
    # The two ETH deposit shapes differ and neither carries the other's fields:
    # a token add is a router call (its own plan, with native_amount/router/
    # vault), a native add is a plain vault payment whose amount lives on the
    # plan as wei. Same split as the single-sided path below.
    if token_add:
        print(
            f"asset leg:    {built.native_amount / 10**decimals:.6f} {args.asset} "
            f"via router {built.router} -> vault {built.vault}"
        )
    else:
        eth_amount = prepared.asset.plan.amount_wei / 10**18
        print(
            f"asset leg:    {eth_amount:.8f} {args.asset} -> vault "
            f"{prepared.asset.plan.inbound_address}"
        )
    print(f"  memo:       {prepared.asset_memo}")
    protocol_unit = 10**protocol.decimals
    print(
        f"protocol leg: {prepared.protocol_amount / protocol_unit:.8f} "
        f"{protocol.symbol} (MsgDeposit on {protocol.chain})"
    )
    print(f"  memo:       {prepared.protocol_memo}")
    # The asset chain's own coin, not a hardcoded "ETH": ETH and ARB both pay
    # ether, so this reads the same today and would misreport on a third EVM.
    native = adapter.native_symbol
    native_fee = prepared.asset.built.fee / 10**18
    print(
        f"max fee:      {native_fee:.6f} {native}"
        f"{_eur_suffix(native_fee, native, price_check=args.price_check)}"
        f" + {protocol.chain}'s fixed native tx fee"
    )


def _confirm_and_execute_symmetric(
    prepared,  # noqa: ANN001 (swap.SymmetricPrepared)
    asset_adapter,  # noqa: ANN001
    protocol_adapter,  # noqa: ANN001
    args: argparse.Namespace,
) -> int:
    from swapsack.swap import PartialSymmetricAdd, execute_symmetric_liquidity

    if prepared.problems:
        print("VERIFY GATE FAILED — not safe to broadcast:", file=sys.stderr)
        for problem in prepared.problems:
            print(f"  - {problem}", file=sys.stderr)
        return 1
    if not args.confirm:
        print(
            "\nDRY RUN — both legs verified OK, neither broadcast. "
            "Re-run with --confirm to send."
        )
        return 0
    if not args.yes:
        if input("\nBroadcast BOTH legs shown above? type 'yes': ").strip() != "yes":
            print("aborted, nothing broadcast.")
            return 0
    try:
        result = execute_symmetric_liquidity(
            prepared,
            asset_adapter=asset_adapter,
            protocol_adapter=protocol_adapter,
            confirm=True,
        )
    except PartialSymmetricAdd as exc:
        # Must precede the BroadcastError arm below — it is a subclass, and this
        # is the one outcome the user has to act on.
        _warn(
            "PARTIAL ADD — the position is pending, NOT complete:",
            f"the {protocol_adapter.symbol} leg IS ON-CHAIN, txid {exc.protocol_txid}",
            f"the {asset_adapter.chain} leg did NOT go out: {exc.cause}",
            "the protocol refunds an unpaired leg once its window expires; wait "
            "for that before re-running, or the refund and a retry will collide",
        )
        return 1
    except TxFailed as exc:
        # The protocol leg went into a block and failed there; the asset leg
        # was therefore never sent.
        print(f"BROADCAST FAILED (asset leg not sent): {exc}", file=sys.stderr)
        return 1
    except (BroadcastError, *HTTP_ERRORS) as exc:
        print(f"BROADCAST FAILED (nothing was sent): {exc}", file=sys.stderr)
        return 1
    print(f"\nBROADCAST {protocol_adapter.symbol} leg: {result.protocol_txid}")
    print(f"BROADCAST {asset_adapter.chain} leg: {result.asset_txid}")
    print("both legs are out; the protocol pairs them once it has observed both.")
    return 0


def _liquidity_tron(
    args: argparse.Namespace,
    *,
    memo: str,
    amount: int | None,
    sweep: bool = False,
    credentials: tuple[str, str] | None = None,
) -> int:
    from swapsack.swap import prepare_liquidity

    if sweep:
        print("--amount max is not supported for TRON liquidity yet", file=sys.stderr)
        return 2
    mnemonic, passphrase = credentials or _load_mnemonic(args)
    with _tron_adapter(args, passphrase) as adapter, _liquidity_client(args) as thor:
        try:
            prepared = prepare_liquidity(
                thorchain=thor,
                adapter=adapter,
                memo=memo,
                amount=amount,
                now=int(time.time()),
                mnemonic=mnemonic,
            )
        except (SwapAborted, ValueError) as exc:
            print(f"ABORTED: {exc}", file=sys.stderr)
            return 1
        vault = prepared.plan.inbound_address
        print(f"send:    {prepared.plan.amount_sun} sun to {vault}")
        print(f"memo:    {memo}")
        print("trx fee: paid from spare TRX/bandwidth, NOT the sent amount")
        print("         -> keep some TRX headroom below your balance (~1 TRX)")
        return _confirm_and_execute(prepared, adapter, args)


# --- history / utxos --------------------------------------------------------

# Why a chain cannot produce a transaction listing. Keyed by chain, printed
# verbatim: an empty listing would read as "you have no transactions", which is
# the opposite of "I could not look".
# The generic reason, for a chain not spelled out below.
NO_HISTORY_GENERIC = (
    "{chain} transaction history is not available: its data source has no "
    "address history index for this wallet to read."
)
NO_HISTORY_SOURCE = {
    "ZEC": (
        "ZEC transaction history is not available. lightwalletd's address index "
        "hands back raw transactions rather than txids, and this wallet can only "
        "parse and hash transparent v5 ones, not shielded or v6 transactions. "
        "Unspent outputs are served directly, so `utxos --asset ZEC` still works "
        "— it just cannot show the spent ones."
    ),
}
# `utxos` covers the UTXO chains only; `history` adds TRON, read from TronGrid's
# address index. ETH/ARB/AVAX/BSC talk plain JSON-RPC, which has no address
# history index, so a listing there would need an indexer (Etherscan/Blockscout)
# that this wallet does not depend on yet.
LISTING_CHAINS = ("BTC", "DASH", "ZEC")
HISTORY_CHAINS = (*LISTING_CHAINS, "TRX")
# Base-unit decimals of a history chain, where they are not THORChain's 1e8.
HISTORY_DECIMALS = {"TRX": 6}


def _no_history_reason(chain: str) -> str:
    return NO_HISTORY_SOURCE.get(chain) or NO_HISTORY_GENERIC.format(chain=chain)


def _scan_records(adapter, mnemonic: str) -> list[tuple[str, str]]:  # noqa: ANN001
    """The wallet's used ``(path, address)`` pairs on a UTXO chain."""
    print(
        f"scanning {adapter.chain} addresses (this can take ~10s):",
        file=sys.stderr,
        flush=True,
    )
    return [(path, address) for path, address, _ in _scan_used(adapter, mnemonic)]


def _wallet_history(adapter, mnemonic: str, limit: int):  # noqa: ANN001, ANN202
    """Fetch this chain's full history, or ``None`` if the source cannot serve one."""
    from swapsack.chains.history import wallet_history

    address_txs = getattr(adapter, "address_txs", None)
    if address_txs is None:
        return None
    if hasattr(adapter, "address_info"):
        records = _scan_records(adapter, mnemonic)
    else:  # an account chain: one address, nothing to scan
        records = [("", adapter.derive_address(mnemonic))]
    return wallet_history(
        records=records,
        address_txs=lambda address: address_txs(address, limit=limit),
    )


def _warn_truncated(history, limit: int) -> None:  # noqa: ANN001
    """A capped walk cannot tell spent from unspent — say so, do not imply it."""
    if not history.truncated:
        return
    _warn(
        f"the listing is INCOMPLETE: {len(history.truncated)} address(es) could "
        "not be walked to the end.",
        f"the --limit of {limit} transactions was reached, or the address's "
        "history kept moving while it was being read, or every explorer "
        "rate-limited the walk (a 429 note above says so if it was that)",
        "an output shown as unspent may in fact have been spent out of view",
        f"re-run; raise --limit only if an address has more than {limit} "
        "transactions — a rate-limited walk just needs the re-run",
    )


def _tx_json(tx) -> dict:  # noqa: ANN001
    return {
        "txid": tx.txid,
        "confirmed": tx.confirmed,
        "block_height": tx.block_height,
        "block_time": tx.block_time,
        "fee": tx.fee,
        "received": tx.received,
        "sent": tx.sent,
        "net": tx.net,
        # Hex, not a decoded string: a Chainflip vault-swap payload is binary,
        # and JSON has no way to carry the bytes that are not text.
        "memo": tx.memo.hex() if tx.memo else None,
        "counterparties": list(tx.counterparties),
    }


def _tx_summary_json(tx: TxSummary) -> dict[str, object]:
    """A BTC tx as Esplora reports it, for ``status --json``; OP_RETURN bytes as hex."""

    def entry(e: TxEntry) -> dict[str, object]:
        d = dataclasses.asdict(e)
        if e.op_return_data is not None:
            d["op_return_data"] = e.op_return_data.hex()
        return d

    return {
        "txid": tx.txid,
        "confirmed": tx.confirmed,
        "block_height": tx.block_height,
        "block_time": tx.block_time,
        "fee": tx.fee,
        "vsize": tx.vsize,
        "inputs": [entry(i) for i in tx.inputs],
        "outputs": [entry(o) for o in tx.outputs],
    }


def _output_json(out) -> dict:  # noqa: ANN001
    return {
        "outpoint": out.outpoint,
        "txid": out.txid,
        "vout": out.vout,
        "value": out.value,
        "address": out.address,
        "path": out.path,
        "confirmed": out.confirmed,
        "block_height": out.block_height,
        "block_time": out.block_time,
        "spent_by": out.spent_by,
    }


def _indexer_consent(args: argparse.Namespace) -> bool:
    """Ask before a history read hands the wallet's address to an indexer.

    Asked before the passphrase prompt, so a "no" costs nothing. Everything
    goes to stderr: `--json` output must stay parseable.
    """
    if args.asset != "TRX" or args.yes:
        return True
    from swapsack.chains.tron import DEFAULT_TRONGRID

    url = args.trongrid_api or os.environ.get("SWAPSACK_TRONGRID") or DEFAULT_TRONGRID
    _warn(
        f"WARNING: TRX history is read from an address indexer ({url}).",
        "it will see your TRON address and can link it to your IP address",
        "nothing else in this wallet uses it; balance and sends do not",
        "--trongrid-api points it at an indexer of your own",
    )
    print("Query it? type 'yes': ", end="", file=sys.stderr, flush=True)
    try:
        answer = input().strip()
    except EOFError:  # no terminal (cron, a pipe): that is a "no"
        answer = ""
    if answer != "yes":
        print("aborted, nothing was queried.", file=sys.stderr)
        return False
    return True


def cmd_history(args: argparse.Namespace) -> int:
    from swapsack.report import render_history

    if not _indexer_consent(args):
        return 1
    mnemonic, passphrase = _load_mnemonic(args)
    factory = _UTXO_ADAPTERS.get(args.asset) or _HISTORY_ADAPTERS[args.asset]
    with factory(args, passphrase) as adapter:
        history = _wallet_history(adapter, mnemonic, args.limit)
    if history is None:
        print(_no_history_reason(args.asset), file=sys.stderr)
        return 1
    if args.json:
        print(
            json.dumps(
                {
                    "chain": args.asset,
                    # Amounts below are integers in this many decimals (TRX
                    # counts in sun, 1e6; the UTXO chains in 1e8).
                    "decimals": HISTORY_DECIMALS.get(args.asset, 8),
                    "transactions": [_tx_json(tx) for tx in history.transactions],
                    "truncated": list(history.truncated),
                },
                indent=2,
            )
        )
    else:
        for line in render_history(
            history.transactions,
            symbol=args.asset,
            decimals=HISTORY_DECIMALS.get(args.asset, 8),
        ):
            print(line)
    _warn_truncated(history, args.limit)
    return 0


def _unspent_only(adapter, mnemonic: str) -> list:  # noqa: ANN001
    """The fallback for a chain with no history source: its unspent outputs.

    Half an answer — spent outputs are simply not knowable this way — but the
    unspent set is the half that says what you still hold, and the caller names
    the missing half on stderr.
    """
    from swapsack.chains.history import Output

    records = _scan_records(adapter, mnemonic)
    return [
        Output(
            txid=utxo.txid,
            vout=utxo.vout,
            value=utxo.value,
            address=utxo.address,
            path=path,
            confirmed=utxo.confirmed,
        )
        for path, address in records
        for utxo in adapter.fetch_utxos(address, include_unconfirmed=True)
    ]


def cmd_utxos(args: argparse.Namespace) -> int:
    from swapsack.report import render_outputs

    mnemonic, passphrase = _load_mnemonic(args)
    with _UTXO_ADAPTERS[args.asset](args, passphrase) as adapter:
        history = _wallet_history(adapter, mnemonic, args.limit)
        outputs = (
            _unspent_only(adapter, mnemonic) if history is None else history.outputs
        )
    if history is None:
        print(_no_history_reason(args.asset), file=sys.stderr)
    if args.unspent:
        outputs = [o for o in outputs if not o.spent]
    elif args.spent:
        outputs = [o for o in outputs if o.spent]
    if args.json:
        print(
            json.dumps(
                {
                    "chain": args.asset,
                    "outputs": [_output_json(o) for o in outputs],
                    "unspent_total": sum(o.value for o in outputs if not o.spent),
                },
                indent=2,
            )
        )
    else:
        for line in render_outputs(outputs, symbol=args.asset):
            print(line)
    if history is not None:
        _warn_truncated(history, args.limit)
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    """Track a swap, order or native tx; with --json, one JSON document.

    In --json mode every human-readable line (the on-chain summary, the
    backend line, explanations) goes to stderr, so stdout is exactly one
    document: ``{"backend": …}`` plus the protocol's own body under a key
    naming what it is (``status``, ``order``, ``swap``, ``native_tx``).
    """
    if not args.json:
        return _status(args, None)
    doc: dict[str, object] = {}
    with contextlib.redirect_stdout(sys.stderr):
        rc = _status(args, doc)
    if doc:
        print(json.dumps(doc, indent=2))
    return rc


def _status(args: argparse.Namespace, doc: dict[str, object] | None) -> int:
    # A CoW order uid (56 bytes: digest + owner + validTo) looks nothing like a
    # chain txid, so it's auto-detected and routed to the orderbook directly —
    # there is no vault/inbound-observed concept for a signed order.
    if _is_cow_order_uid(args.txid):
        from swapsack.cow import CowError, default_cow_backend

        with default_cow_backend().client as client:
            try:
                status = client.order_status(args.txid)
            except (CowError, *HTTP_ERRORS) as exc:
                print(f"ORDER STATUS FAILED: {exc}", file=sys.stderr)
                return 1
        print("backend: cow — signed order, no vault and no memo")
        if doc is not None:
            doc.update(backend="cow", order=status)
        else:
            for line in _cow_order_lines(status):
                print(line)
        return 0

    # A bare tx hash doesn't say which network observed it, and an inbound only
    # exists on the chain it was deposited to (a Maya LP is invisible to
    # thornode). With --backend auto we query every (thornode-style) backend
    # and report the one that actually observed it; an unknown hash just
    # yields a "not observed" body on each, so falling through to the last is
    # harmless. Deliberately thornode-only backends here (not _backends_for's
    # swap_backends()): CoW has no tx_status concept, only order_status above.
    from swapsack.backends import default_backends

    # Show what the tx itself did before, and independently of, the
    # swap-observation view — that is the useful part for a plain send. A
    # 0x-prefixed hash is an EVM one and can never be a Bitcoin txid, so it is
    # read from the EVM chains instead of costing an Esplora round trip; a bare
    # 64-hex hash could be a BTC (or DASH/ZEC) txid.
    tx: TxSummary | None = None
    evm_tx = None
    evm_unasked: list[str] = []
    if _is_evm_txid(args.txid):
        evm_tx, evm_unasked = _print_onchain_evm_tx(args)
        if doc is not None and evm_tx is not None:
            doc["onchain"] = _evm_tx_json(evm_tx)
    else:
        tx = _print_onchain_tx(args)
        if doc is not None and tx is not None:
            doc["onchain"] = _tx_summary_json(tx)

    # Chainflip before the thornode backends, because a Chainflip vault swap is
    # invisible to them: thornode would answer "not observed", which reads as
    # "your deposit went nowhere" for a swap that may have completed fine.
    answered = _print_chainflip_swap(args, doc)
    if answered:
        return 0
    # Chainflip's own view is the better one, but it only exists once the
    # protocol has witnessed the deposit — i.e. not in the window right after
    # broadcast, which is exactly when a user runs this. Fall back to reading
    # the deposit's own OP_RETURN. `answered is None` means the endpoint could
    # not be asked at all, which is a different sentence to write.
    if _print_unwitnessed_chainflip_swap(tx, asked=answered is not None):
        if doc is not None:
            doc.update(backend="chainflip", witnessed=False)
        return 0
    # An EVM vault swap has no OP_RETURN; the same intention is in the Vault
    # call's own calldata.
    extra = _print_unwitnessed_chainflip_evm_swap(evm_tx, asked=answered is not None)
    if extra is not None:
        if doc is not None:
            doc.update(backend="chainflip", witnessed=False, **extra)
        return 0
    # `_print_unwitnessed_chainflip_swap` only reports a destination asset id
    # it can name — but "cannot report the payout" is not "not a swap inbound
    # at all", which is what the thornode fallback below would otherwise say
    # about a transaction whose OP_RETURN genuinely is Chainflip's own format.
    # Route it around that false claim: `_decode_chainflip_output` is the same
    # check `_print_onchain_tx`'s label already used on this same tx.
    if (found := _decode_chainflip_output(tx)) is not None:
        _output, decoded = found
        print("backend: chainflip")
        print(f"  state: payout unknown (destination asset id {decoded.asset_id})")
        if doc is not None:
            doc.update(backend="chainflip", witnessed=False, asset_id=decoded.asset_id)
        print(
            f"// this is a Chainflip vault-swap payload (version "
            f"{decoded.version}), but its destination asset id "
            f"{decoded.asset_id} is not one this wallet has a table for, so "
            "the payout cannot be reported here. Track it at "
            "scan.chainflip.io.",
            file=sys.stderr,
        )
        return 0

    if args.backend == "auto":
        backends = default_backends()
    else:
        from swapsack.backends import get_backend

        backends = [get_backend(args.backend)]
    status: dict[str, object] = {}
    unreachable: set[str] = set()
    for backend in backends:
        try:
            with backend.client as thor:
                status = thor.tx_status(args.txid)
        except HTTP_ERRORS:
            unreachable.add(backend.name)
            continue
        # A node returns `tx` only for a hash it knows. The stage's `started`
        # flag is not a substitute: both THORChain and Maya drop it once the
        # stage completes, so it is absent exactly when the answer is "yes".
        # It stays as a fallback for a mid-flight body that carries it.
        stage = status.get("stages", {}).get("inbound_observed", {})
        if "tx" in status or stage.get("started"):
            # On stdout, and whether or not more than one backend was asked:
            # which protocol settled a swap is part of the answer, not a
            # diagnostic. It used to be stderr-only and suppressed for a single
            # `--backend`, so the one output that names no protocol at all was
            # the one where the user had already narrowed it to a guess.
            print(f"backend: {backend.name}")
            if doc is not None:
                doc.update(backend=backend.name, status=status)
            else:
                from swapsack.report import render_tx_status

                for line in render_tx_status(status):
                    print(line)
            return 0
    # Not observed on any backend. It may still be a transaction ON one of
    # them — a RUNE/CACAO MsgDeposit that failed in its block is never
    # observed, and "not a swap inbound at all" would hide that it cost a fee.
    for backend in backends:
        if backend.name in unreachable:
            continue  # already failed above; do not wait out its retries again
        try:
            with backend.client as thor:
                native = thor.native_tx(args.txid)
        except (*HTTP_ERRORS, ValueError) as exc:
            print(
                f"note: could not check whether this is a {backend.name} "
                f"transaction itself ({exc})",
                file=sys.stderr,
            )
            continue
        if native is None:
            continue
        height = native.get("height", "?")
        code = native.get("code", 0)
        log = native.get("raw_log") or "no log given"
        print(f"backend: {backend.name}")
        if code:
            what = (
                f"a native {backend.name} transaction that FAILED in block "
                f"{height} (code {code}): {log} — the network fee was charged, "
                "nothing else happened."
            )
        else:
            what = (
                f"a native {backend.name} transaction, included in block "
                f"{height}; it succeeded. It is not a vault inbound, so there "
                "are no swap stages to track."
            )
        if doc is not None:
            doc.update(
                backend=backend.name,
                native_tx={"height": height, "code": code, "raw_log": log},
            )
            print(f"// {what}", file=sys.stderr)
        else:
            print(f"  {what}")
        return 0
    # The bare "started": false body is the correct answer but reads like a
    # broken command, so say what it actually means — the common case is a
    # hash that was never a swap at all.
    names = "/".join(b.name for b in backends)
    if unreachable == {b.name for b in backends}:
        print(
            f"could not ask {names}: no node answered, so whether it was "
            "observed is unknown. Try again later.",
            file=sys.stderr,
        )
        return 1
    if evm_tx is None and evm_unasked:
        # Same footing as an unreachable thornode: a chain that could not be
        # asked may be the one the transaction is on (a Chainflip vault call,
        # which thornode never observes), so "not a swap inbound" would be a
        # guess presented as an answer.
        print(
            f"not observed by {names}, and could not ask "
            f"{'/'.join(evm_unasked)} about this hash: the EVM lookup was "
            "incomplete, so whether it is a transaction there — a Chainflip "
            "vault swap, say — is unknown. Try again later.",
            file=sys.stderr,
        )
        return 1
    if doc is not None:
        doc.update(backend=None, status=status)
    print(f"  state: not observed by {names}")
    print(
        f"// not observed by {names}. Either it is not a swap inbound at all "
        "(a plain 'send' never is — only a deposit to a vault with a swap memo "
        "gets observed), or the vaults have not seen it yet (usually within a "
        "block or two of confirmation).",
        file=sys.stderr,
    )
    return 0


def _cow_order_lines(order: dict) -> list[str]:
    """A CoW orderbook order, read for a human: state, and what was traded.

    Amounts are in each token's own decimals; a token this wallet does not
    track is shown in base units and labelled rather than scaled by a guess.
    """
    from swapsack.cow import COW_ASSETS

    # "ETH.USDC-0XA0B8…" -> "ETH.USDC": the contract is noise in a summary.
    by_contract = {c.lower(): (a.split("-")[0], d) for a, (c, d) in COW_ASSETS.items()}

    def amount(raw: object, token: object) -> str:
        asset, decimals = by_contract.get(str(token).lower(), (None, None))
        try:
            value = int(str(raw))
        except ValueError:
            return f"{raw} of {token}"
        if asset is None:
            return f"{value} base units of {token}"
        return f"{value / 10**decimals:.{min(decimals, 8)}f} {asset}"

    sell, buy = order.get("sellToken"), order.get("buyToken")
    # A sell order fixes what goes out and floors what comes in; a buy order
    # fixes what comes in and caps what goes out.
    sell_bound, buy_bound = (
        ("at most ", "exactly ") if order.get("kind") == "buy" else ("", "at least ")
    )
    lines = [f"  state: {order.get('status', '?')}"]
    lines.append(f"  sell:  {sell_bound}{amount(order.get('sellAmount', 0), sell)}")
    lines.append(f"  buy:   {buy_bound}{amount(order.get('buyAmount', 0), buy)}")
    executed = order.get("executedBuyAmount") or 0
    if str(executed) not in ("0", ""):
        lines.append(
            f"  filled: {amount(order.get('executedSellAmount', '?'), sell)} -> "
            f"{amount(executed, buy)}"
        )
    return lines


def _chainflip_client(args: argparse.Namespace):  # noqa: ANN202
    from swapsack.chainflip import DEFAULT_CHAINFLIP_API, ChainflipClient

    url = (
        getattr(args, "chainflip_api", None)
        or os.environ.get("SWAPSACK_CHAINFLIP_API")
        or DEFAULT_CHAINFLIP_API
    )
    return ChainflipClient(url)


def _swap_amount(amount: int | None, chain: str, asset: str) -> str:
    """A Chainflip amount as whole units, or as base units when we cannot scale.

    Chainflip trades assets this wallet holds no key for (SOL, DOT, …), and a
    swap *to* one of those is ordinary. Guessing its decimals would misreport
    the payout by orders of magnitude, so an unknown asset is shown raw and
    labelled — the one thing that cannot mislead.
    """
    from swapsack.chainflip import asset_decimals

    if amount is None:
        return f"not paid out yet ({asset})"
    decimals = asset_decimals(chain, asset)
    if decimals is None:
        return f"{amount} base units {asset}"
    # Decimal, not a float: float64 carries ~16 significant digits, so an
    # 18-decimal amount printed in full shows noise (0.1 ETH read back as
    # 0.100000000000000006).
    return f"{Decimal(amount).scaleb(-decimals):.{decimals}f} {asset}"


def _print_chainflip_swap(
    args: argparse.Namespace, doc: dict[str, object] | None = None
) -> bool | None:
    """Print what Chainflip made of this deposit; True if it knew the txid.

    Best-effort in the same way as :func:`_print_onchain_tx`: a dead or slow
    endpoint prints nothing and never raises, because the other backends can
    still answer. A 404 is not a failure — it means the deposit is not a
    Chainflip one, which is the common case and the reason this answers rather
    than printing "no".

    Three outcomes, not two, because the fallback below has to say *why* there
    is no protocol view: ``True`` printed one, ``False`` is Chainflip saying the
    txid is not one of its deposits, and ``None`` is "could not ask". Folding
    the last two together would let a dead endpoint print "Chainflip has not
    witnessed this yet" about a swap it may well have completed.
    """
    from swapsack.chainflip import ChainflipError

    try:
        with _chainflip_client(args) as client:
            swap = client.swap_status(args.txid)
    except (*HTTP_ERRORS, ChainflipError, ValueError):
        return None
    if swap is None:
        return False
    if doc is not None:
        doc.update(backend="chainflip", swap=dataclasses.asdict(swap))

    swap_id = f" (swap {swap.swap_id})" if swap.swap_id else ""
    # Not "vault swap": /v2/swaps/<txid> resolves any swap the protocol
    # witnessed under that deposit txid, deposit-channel ones included — this
    # wallet only ever *builds* the vault-swap kind, but `status` reads a
    # txid someone else may have made through Chainflip's own web app.
    print(f"backend: chainflip — {swap.state}{swap_id}")
    when = ""
    if swap.witnessed_at:  # Chainflip dates in milliseconds
        stamp = time.strftime("%Y-%m-%d %H:%M", time.gmtime(swap.witnessed_at / 1000))
        when = f"  witnessed {stamp} UTC"
    deposited = _swap_amount(swap.deposit_amount, swap.src_chain, swap.src_asset)
    print(f"  in:  {deposited}{when}")
    # A payout and a refund are independent legs, not alternatives — a DCA
    # swap can fill part of the deposit and have fill-or-kill refuse the
    # rest, so both can exist on the same swap. Print whichever actually has
    # data rather than picking one; a payout that fires must never go unsaid
    # just because a refund also happened, or the reverse.
    has_payout = swap.output_amount is not None or bool(swap.egress_txid)
    if has_payout:
        out = _swap_amount(swap.output_amount, swap.dest_chain, swap.dest_asset)
        print(f"  out: {out} -> {swap.dest_address}")
        if swap.egress_txid:
            print(f"       payout tx {swap.egress_txid}")
    if swap.refunded:
        # `state: COMPLETED` alone reads as "filled" — it only means the
        # lifecycle is over, and this is the other way it can end: the price
        # never cleared the encoded floor, so fill-or-kill sent the deposit
        # back rather than executing worse. Report *that*, not a destination-
        # asset payout that never happened.
        reason = f" ({swap.aborted_reason})" if swap.aborted_reason else ""
        refunded = _swap_amount(swap.refund_amount, swap.src_chain, swap.src_asset)
        print(f"  refunded: {refunded}{reason}")
        if swap.refund_txid:
            print(f"       refund tx {swap.refund_txid}")
    elif swap.aborted:
        # The protocol has given up on filling, but that alone proves neither
        # a refund is coming nor that one already happened — it could still
        # be witnessed, or the deposit could have been forfeited outright
        # (below the chain's minimum, say, where refunding costs more in fees
        # than it's worth). Say only what is actually known.
        print(
            f"  note: aborted ({swap.aborted_reason}) — no payout and no "
            "refund witnessed yet; re-run shortly, or check scan.chainflip.io",
            file=sys.stderr,
        )
    elif not has_payout:
        # Genuinely still in flight: neither leg exists and nothing says it
        # never will.
        out = _swap_amount(swap.output_amount, swap.dest_chain, swap.dest_asset)
        print(f"  out: {out} -> {swap.dest_address}")
    if not (swap.settled or swap.aborted or swap.refunded):
        print(
            "  note: not finished yet — Chainflip is still working through it",
            file=sys.stderr,
        )
    return True


def _chainflip_vaults() -> frozenset[str]:
    """The Bitcoin vaults the protocol publishes, or an empty set if unreachable.

    Best-effort on purpose: this is the one part of reading a vault swap that
    needs a node up, and it only *confirms* who was paid — the payload says what
    was asked for on its own. Losing the node must cost the confirmation, not
    the answer, so the caller reads an empty set as "not checked" and stays
    quiet about the vault rather than claiming anything either way.
    """
    from swapsack.chainflip import ChainflipError, ChainflipRpc, bitcoin_vault_addresses

    try:
        with ChainflipRpc() as rpc:
            return bitcoin_vault_addresses(rpc)
    except (*HTTP_ERRORS, ChainflipError, ValueError):
        return frozenset()


def _print_unwitnessed_chainflip_swap(
    tx: TxSummary | None, *, asked: bool = True
) -> bool:
    """Read a vault swap out of the deposit's own bytes; True if it is one.

    Chainflip witnesses a deposit only once it confirms, so ``/v2/swaps/<txid>``
    404s in the window a user is most likely to ask — between broadcast and the
    first confirmation — and the thornode fall-through then answers "not
    observed … not a swap inbound at all", which for a vault swap is false. The
    OP_RETURN carries the whole intention, so decode it here: the transaction
    says what it asked for whether or not anyone's service is up.

    Only claims a *report* for a destination asset id this wallet can name —
    an id it cannot name is a payload it cannot scale a payout for, and
    ``cmd_status`` gives that case its own (still Chainflip-labelled) message
    rather than one built on a guess. It still returns ``False`` there, and
    :func:`_decode_chainflip_output` is what both functions share so they
    cannot disagree about which case they are in.

    ``asked`` is False when the swapping service could not be reached at all, as
    opposed to answering "not one of mine". Only the second licenses saying the
    deposit has not been witnessed — the first says nothing about it.
    """
    from swapsack.chainflip import CHAINFLIP_ASSETS, VAULT_SWAP_ASSETS_BY_ID

    found = _decode_chainflip_output(tx)
    if found is None:
        return False
    output, decoded = found
    asset = VAULT_SWAP_ASSETS_BY_ID.get(decoded.asset_id)
    if asset is None:
        return False

    chain, cf_asset, _decimals = CHAINFLIP_ASSETS[asset]
    print("backend: chainflip — vault swap, read from the deposit itself")
    # The deposit output: by construction (`GatedUtxoAdapter.build_and_verify_
    # vault_swap`'s own docstring — "vault output, nulldata OP_RETURN, change")
    # it is the first non-OP_RETURN output. Vaults rotate every few days, so
    # membership in *today's* published list only ever adds a confirmation on
    # top of this — it must never gate whether the paid amount gets printed at
    # all, or a stale vault list would make a genuine deposit disappear.
    paid_outputs = [o for o in tx.outputs if o.op_return_data is None and o.value]
    deposit = paid_outputs[0] if paid_outputs else output
    deposited = _swap_amount(deposit.value, "Bitcoin", "BTC")
    vaults = _chainflip_vaults()
    known_vault = deposit.address in vaults
    tag = " (published protocol vault)" if known_vault else ""
    print(f"  in:  {deposited} -> {deposit.address}{tag}")
    if vaults and not known_vault:
        # The payload says what was asked for; the vault list only *adds*
        # confidence about who was paid — it never subtracts it. A vault swap
        # stays valid across roughly two epoch rotations
        # (docs/chainflip-effort.md), so "not in the list published right
        # now" is not "never will be": say exactly that, not more.
        print(
            "  WARNING: this does not pay an address the current vault list "
            "publishes — vaults rotate every few days, so this alone is not "
            "proof the swap failed. If it is still unresolved after a few "
            "days, check scan.chainflip.io."
        )
    floor = _swap_amount(decoded.min_output_amount, chain, cf_asset)
    print(f"  out: at least {floor} -> 0x{decoded.destination.hex()}")
    if asked:
        where = (
            "it is still unconfirmed"
            if not tx.confirmed
            else f"it confirmed in block {tx.block_height}, so that should be soon"
        )
        why = f"Chainflip has not witnessed this deposit yet — {where}."
    else:
        why = (
            "Chainflip could not be reached, so whether it has witnessed this "
            "deposit — or already paid it out — is unknown here."
        )
    print(
        f"  note: {why} Only the protocol's own view says what was actually "
        "paid out, so re-run this once it has one; the floor above is a bound, "
        "not a payout.",
        file=sys.stderr,
    )
    return True


# THORChain/Maya memo command words, short and long forms both
# (https://docs.thorchain.org's memo reference). "Decodes as ASCII" is not
# "is a memo" — arbitrary OP_RETURN data is common on Bitcoin — so a command
# word is what actually earns the label, not merely being readable text.
_THORCHAIN_MEMO_COMMANDS = frozenset(
    {
        "swap",
        "s",
        "=",
        "add",
        "a",
        "+",
        "withdraw",
        "wd",
        "-",
        "donate",
        "d",
        "%",
        "bond",
        "unbond",
        "leave",
        "migrate",
        "reserve",
        "refund",
        "consolidate",
        "noop",
        "trust",
        "out",
        "name",
    }
)


def _decode_chainflip_output(
    tx: TxSummary | None,
) -> tuple[TxEntry, DecodedVaultSwap] | None:
    """The first output whose OP_RETURN is a real Chainflip vault-swap payload.

    Shared by every reader that needs to recognise one from bytes alone — the
    on-chain protocol label, the pre-witness report, and the "not observed"
    fallback's wording. Routing all three through one decode means they cannot
    disagree about whether a given transaction is Chainflip's, which two of
    them once did for a payload naming an asset id this wallet cannot name.
    """
    from swapsack.verify import is_vault_swap_payload

    if tx is None:
        return None
    for output in tx.outputs:
        if output.op_return_data is None:
            continue
        if (decoded := is_vault_swap_payload(output.op_return_data)) is not None:
            return output, decoded
    return None


def _op_return_protocol(data: bytes | None) -> str:
    """Name the protocol an OP_RETURN belongs to, from its bytes alone.

    The line used to read "swap/LP memo" for every one of them, which is
    THORChain's own vocabulary printed over a transaction that may well be a
    Chainflip deposit — and the deposit is the only thing `status` can show
    before either protocol has witnessed it, so that was the moment the label
    mattered most. The two are trivially distinguishable: a thornode memo is
    ASCII beginning with a command word, a vault-swap payload is 48 binary
    bytes beginning with its exact version.
    """
    from swapsack.chainflip import VAULT_SWAP_ASSETS_BY_ID
    from swapsack.verify import is_vault_swap_payload

    if data is None:
        return "unreadable"
    if (decoded := is_vault_swap_payload(data)) is not None:
        asset = VAULT_SWAP_ASSETS_BY_ID.get(decoded.asset_id)
        if asset is None:
            # Genuinely Chainflip's own format — the version byte says so —
            # but a destination asset id no table here can name. Still worth
            # calling Chainflip's rather than "unrecognised": the shape is
            # unambiguous, only the payout is unreadable.
            return (
                f"Chainflip vault swap, destination asset id {decoded.asset_id} "
                "unrecognised here"
            )
        return f"Chainflip vault swap -> {asset}"
    try:
        memo = data.decode("ascii")
    except UnicodeDecodeError:
        return "binary payload — not a memo this wallet recognises"
    command = memo.split(":", 1)[0].lower()
    if command not in _THORCHAIN_MEMO_COMMANDS:
        # repr'd: the bytes are whoever broadcast the transaction's, and
        # `decode("ascii")` accepts control characters — a bare ESC belongs in
        # a repr, not loose in a terminal that is about to print more lines.
        return f"unrecognised ASCII data, not a memo this wallet can identify: {memo!r}"
    return f"THORChain/Maya memo {memo!r}"


def _print_onchain_tx(args: argparse.Namespace) -> TxSummary | None:
    """Print what a BTC transaction actually did, if the hash is one. Best-effort.

    Queries Esplora directly (no keystore — a txid is public), so it works for a
    hash the wallet did not create. A miss (not a BTC tx / not yet propagated /
    Esplora down) prints nothing and never raises: the swap-stage view below is
    the fallback.

    Returns the transaction it printed, so the caller can go on to read a
    Chainflip vault swap out of its OP_RETURN without fetching it twice.
    """
    try:
        with _btc_adapter(args) as adapter:
            tx = adapter.fetch_tx(args.txid)
    except (*HTTP_ERRORS, ValueError):
        return None
    if tx is None:
        return None

    where = (
        f"confirmed in block {tx.block_height}"
        if tx.confirmed
        else "unconfirmed (in mempool)"
    )
    print(f"on-chain (BTC): {where}")
    print(f"  in:  {tx.total_in} sats over {len(tx.inputs)} input(s)")
    for o in tx.outputs:
        if o.op_return:
            print(f"  out: OP_RETURN ({_op_return_protocol(o.op_return_data)})")
            continue
        print(f"  out: {o.value} sats -> {o.address}")
    fee_eur = _eur_suffix(tx.fee / THORCHAIN_UNIT, "BTC", price_check=args.price_check)
    print(f"  fee: {tx.fee} sats @ {tx.fee_rate:.2f} sats/vB ({tx.vsize} vB){fee_eur}")
    if not tx.has_op_return:
        print("  note: no OP_RETURN — a plain send, not a swap (no vault to track)")
    return tx


# --- EVM transactions ----------------------------------------------------------


def _is_evm_txid(value: str) -> bool:
    """An EVM transaction hash as explorers and this wallet print it: 0x + 32 bytes.

    The prefix is the signal, deliberately: a bare 64-hex hash is just as
    likely a Bitcoin, Dash, Zcash or THORChain one, and asking four EVM nodes
    about every one of those would make each `status` slower for nothing.
    """
    hex_part = value[2:]
    return (
        value[:2].lower() == "0x"
        and len(hex_part) == 64
        and all(c in string.hexdigits for c in hex_part)
    )


def _wei_amount(amount: int, symbol: str) -> str:
    """Wei as whole coins, exactly: a fee of a few gwei must not round to 0."""
    return f"{Decimal(amount).scaleb(-18):f} {symbol}"


def _evm_tx_json(tx: EvmTx) -> dict[str, object]:
    """An EVM tx as its chain reports it, for ``status --json``.

    Calldata as hex; wei amounts (and gas) as decimal strings.
    """
    return {
        "chain": tx.chain,
        "txid": tx.txid,
        "confirmed": tx.confirmed,
        "block_number": tx.block_number,
        "succeeded": tx.succeeded,
        "from": tx.sender,
        "to": tx.to,
        "value": _json_int(tx.value),
        "calldata": tx.calldata.hex(),
        "gas_used": _json_int(tx.gas_used),
        "fee": _json_int(tx.fee),
    }


def _json_int(value: int | None) -> str | None:
    """An integer as a decimal string: wei exceed 2**53, which jq and JavaScript
    hold as a double and would silently round."""
    return None if value is None else str(value)


def _evm_vault_call(tx: EvmTx | None) -> tuple[str, DecodedEvmVaultCall] | None:
    """``(Chainflip chain, decoded call)`` if ``tx`` is a Vault call, else None.

    Only on a chain Chainflip runs a Vault on: the same selector on Avalanche
    or BSC calls nothing of Chainflip's. Shared by the on-chain label and the
    pre-witness report, so the two cannot disagree about what a transaction
    is — the lesson `_decode_chainflip_output` records for the Bitcoin side.
    """
    from swapsack.chainflip import EVM_VAULT_CHAINS, vault_chain
    from swapsack.verify import decode_evm_vault_call

    if tx is None:
        return None
    cf_chain = vault_chain(tx.native_asset)
    if cf_chain not in EVM_VAULT_CHAINS:
        return None
    call = decode_evm_vault_call(tx.calldata)
    return None if call is None else (cf_chain, call)


def _evm_call_label(tx: EvmTx) -> str:
    """Name what an EVM transaction's calldata asks for, from its bytes alone."""
    from swapsack.chainflip import VAULT_SWAP_ASSETS_BY_ID
    from swapsack.chains.eth import (
        APPROVE_SELECTOR,
        TRANSFER_SELECTOR,
        evm_deposit_memo,
    )

    if not tx.calldata:
        return "plain transfer, no calldata"
    if (found := _evm_vault_call(tx)) is not None:
        asset_id = found[1].destination_asset_id
        asset = VAULT_SWAP_ASSETS_BY_ID.get(asset_id)
        if asset is None:
            return (
                f"Chainflip vault swap, destination asset id {asset_id} "
                "unrecognised here"
            )
        return f"Chainflip vault swap -> {asset}"
    if (memo := evm_deposit_memo(tx.calldata)) is not None:
        # Same vocabulary as a Bitcoin OP_RETURN: it is the same memo.
        return _op_return_protocol(memo)
    selector = tx.calldata[:4].hex()
    if selector == TRANSFER_SELECTOR:
        return "ERC-20 transfer"
    if selector == APPROVE_SELECTOR:
        return "ERC-20 approve"
    return f"contract call, selector 0x{selector}"


def _print_onchain_evm_tx(
    args: argparse.Namespace,
) -> tuple[EvmTx | None, list[str]]:
    """Print what an EVM transaction did, if any EVM chain has it. Best-effort.

    The EVM counterpart of :func:`_print_onchain_tx`. A hash does not say which
    chain it is on, so each chain in :data:`_EVM_ADAPTERS` is asked in turn and
    the first that knows it wins — hashes do not collide across chains in
    practice. A node that cannot be asked is noted on stderr and skipped
    rather than ending the search: the hash may well be on the next chain.

    Returns ``(tx, unasked)``: the transaction, or ``None`` if no chain that
    answered has it, and the chains that could not be asked. With no ``tx``,
    a non-empty ``unasked`` means "unknown", not "no EVM chain has it".
    """
    found = None
    unasked: list[str] = []
    for chain, factory in _EVM_ADAPTERS.items():
        try:
            with factory(args) as adapter:
                found = adapter.fetch_tx(args.txid)
        except (*HTTP_ERRORS, RuntimeError, ValueError) as exc:
            print(
                f"note: could not ask {chain} about this hash ({exc})",
                file=sys.stderr,
            )
            unasked.append(chain)
            continue
        if found is not None:
            break
    if found is None:
        return None, unasked
    tx = found

    if not tx.confirmed:
        where = "pending (in mempool)"
    elif tx.succeeded is None:
        where = f"confirmed in block {tx.block_number}, outcome not reported yet"
    else:
        outcome = "succeeded" if tx.succeeded else "REVERTED"
        where = f"confirmed in block {tx.block_number}, {outcome}"
    print(f"on-chain ({tx.chain}): {where}")
    print(f"  from:  {tx.sender}")
    print(f"  to:    {tx.to or '(contract creation)'}")
    print(f"  value: {_wei_amount(tx.value, tx.native_symbol)}")
    print(f"  call:  {_evm_call_label(tx)}")
    if tx.fee is not None:
        eur = _eur_suffix(
            tx.fee / 10**18, tx.native_symbol, price_check=args.price_check
        )
        print(f"  fee:   {_wei_amount(tx.fee, tx.native_symbol)}{eur}")
    if tx.succeeded is False:
        print("  note: the transaction REVERTED — nothing moved; only the fee was paid")
    return tx, unasked


def _chainflip_evm_vaults(cf_chain: str) -> frozenset[str]:
    """The Vault contract Chainflip publishes for ``cf_chain``, or an empty set.

    Best-effort for the same reason as :func:`_chainflip_vaults`: it only
    confirms who was called, so losing the node costs the confirmation, not
    the answer.
    """
    from swapsack.chainflip import ChainflipError, ChainflipRpc, evm_vault_addresses

    try:
        with ChainflipRpc() as rpc:
            return evm_vault_addresses(rpc, cf_chain)
    except (*HTTP_ERRORS, ChainflipError, ValueError):
        return frozenset()


def _vault_swap_destination(dest_chain: str, raw: bytes) -> str:
    """A vault call's encoded destination, back as the address it was made from.

    Bitcoin's is the address string's own ASCII; an EVM one is 20 raw bytes
    (see :func:`swapsack.chainflip.destination_bytes`, the forward direction).
    Anything else is shown as hex rather than guessed at.
    """
    from swapsack.evm import to_checksum_address

    if dest_chain == "Bitcoin" and all(0x21 <= b < 0x7F for b in raw):
        return raw.decode("ascii")
    if dest_chain != "Bitcoin" and len(raw) == 20:
        return to_checksum_address(raw)
    return f"0x{raw.hex()}"


def _chainflip_source_asset(cf_chain: str, tx: EvmTx, call: DecodedEvmVaultCall) -> str:
    """The wallet asset a vault call spends: the chain's coin, or a known token."""
    from swapsack.chainflip import CHAINFLIP_ASSETS, vault_chain

    if not call.source_token:
        return tx.native_asset
    for asset in CHAINFLIP_ASSETS:
        if (
            vault_chain(asset) == cf_chain
            and asset.partition("-")[2].lower() == call.source_token
        ):
            return asset
    return ""


def _print_unwitnessed_chainflip_evm_swap(
    tx: EvmTx | None, *, asked: bool = True
) -> dict[str, object] | None:
    """Read a vault swap out of an EVM Vault call; extra ``--json`` fields, or None.

    The EVM counterpart of :func:`_print_unwitnessed_chainflip_swap`: in the
    window between broadcast and witnessing, ``/v2/swaps/<txid>`` 404s and the
    thornode fall-through would call the deposit "not a swap inbound at all".
    The call's calldata carries the whole intention, and
    ``verify.decode_evm_vault_call`` already reads it — it is what the gate
    used on the way out.

    Differs from the Bitcoin reader in three ways, each forced by the chain:

    * **A revert is final.** An EVM call can mine and fail, moving nothing;
      Chainflip will never witness it and there is nothing to refund. That is
      said outright rather than "not witnessed yet — re-run later".
    * **The floor is a price, not an amount.** ``min_price`` is shown times
      the whole deposit, labelled as that product; the protocol compares it net
      of its flat ingress/egress fees (:func:`swapsack.chainflip.min_price`),
      so the guaranteed minimum is lower, and the output says so.
    * **The Vault does not rotate.** Each chain has one published contract, so
      a call to anything else is a warning that names the right one.

    Unlike the Bitcoin reader, a destination asset id with no table entry is
    handled here too (still Chainflip-labelled, payout unknown) — there is no
    separate fall-through for the EVM side to get wrong.
    """
    from swapsack.chainflip import (
        CHAINFLIP_ASSETS,
        PRICE_FRACTIONAL_BITS,
        VAULT_SWAP_ASSETS_BY_ID,
    )
    from swapsack.evm import to_checksum_address
    from swapsack.verify import decode_evm_vault_parameters

    found = _evm_vault_call(tx)
    if found is None:
        return None
    cf_chain, call = found
    assert tx is not None  # _evm_vault_call answered, so there is a tx

    extra: dict[str, object] = {"asset_id": call.destination_asset_id}
    print("backend: chainflip — vault swap, read from the Vault call itself")
    if tx.succeeded is False:
        extra["reverted"] = True
        print(f"  state: REVERTED in block {tx.block_number} — no swap")
        print(
            "  note: the Vault call reverted, so the Vault never received the "
            "deposit: Chainflip will never witness it and there is nothing to "
            "refund. Only the network fee was spent.",
            file=sys.stderr,
        )
        return extra

    source = _chainflip_source_asset(cf_chain, tx, call)
    amount = call.source_amount if call.source_token else tx.value
    if source:
        src_chain, src_asset, _ = CHAINFLIP_ASSETS[source]
        deposited = _swap_amount(amount, src_chain, src_asset)
    else:
        deposited = f"{amount} base units of token {call.source_token}"
    vaults = _chainflip_evm_vaults(cf_chain)
    known_vault = tx.to in vaults
    tag = " (published protocol Vault)" if known_vault else ""
    print(f"  in:  {deposited} -> {tx.to}{tag}")
    if vaults and not known_vault:
        print(
            f"  WARNING: this calls {tx.to}, not the Vault contract Chainflip "
            f"publishes for {cf_chain} ({', '.join(sorted(vaults))}). Chainflip "
            "only witnesses calls into its own Vault; if this stays unresolved, "
            "check scan.chainflip.io."
        )

    dest_asset = VAULT_SWAP_ASSETS_BY_ID.get(call.destination_asset_id)
    if dest_asset is None:
        print(
            f"  state: payout unknown (destination asset id "
            f"{call.destination_asset_id})"
        )
        print(
            f"// this is a Chainflip Vault call, but its destination asset id "
            f"{call.destination_asset_id} is not one this wallet has a table "
            "for, so the payout cannot be reported here. Track it at "
            "scan.chainflip.io.",
            file=sys.stderr,
        )
        return extra
    dest_chain, dest_cf_asset, _ = CHAINFLIP_ASSETS[dest_asset]
    destination = _vault_swap_destination(dest_chain, call.destination)
    params = decode_evm_vault_parameters(call.parameters)
    if params is None:
        print(f"  out: {dest_asset} -> {destination} (floor not decodable here)")
    else:
        # Rounded up, like the floor itself (chainflip.min_price): the price
        # was computed from this output, so ceil gives the output back.
        # Not a guaranteed minimum: the price was set as (floor + egress fee)
        # over (deposit - ingress fee), so applied to the gross deposit it
        # overstates what is sure to land. Say what the number is.
        product = -(-(params.min_price * amount) >> PRICE_FRACTIONAL_BITS)
        shown = _swap_amount(product, dest_chain, dest_cf_asset)
        print(f"  out: {dest_asset} -> {destination}")
        print(
            f"  floor: min price × deposit ≈ {shown} (Chainflip's flat fees "
            "come off this; the guaranteed minimum is lower)"
        )
        print(f"  refund: {to_checksum_address(params.refund_address)}")
    if not asked:
        why = (
            "Chainflip could not be reached, so whether it has witnessed this "
            "deposit — or already paid it out — is unknown here."
        )
    elif not tx.confirmed:
        why = "Chainflip has not witnessed this deposit yet — it is still pending."
    else:
        why = (
            f"Chainflip has not witnessed this deposit yet — it confirmed in "
            f"block {tx.block_number}, so that should be soon."
        )
    print(
        f"  note: {why} The floor line is the encoded minimum price times the "
        "whole deposit; the protocol applies that price net of its flat "
        "ingress and egress fees, so the guaranteed minimum payout is lower "
        "than that number. Re-run this once Chainflip has its own view.",
        file=sys.stderr,
    )
    return extra


# --- parser -----------------------------------------------------------------


def _amount_differs(uri_amount: str, requested: Decimal | str) -> bool:
    """True if a payment URI's ``amount=`` disagrees with the parsed ``--amount``.

    An unparseable URI amount is not treated as a disagreement — the URI is a
    hint from a third party, and ``--amount`` is what the user actually typed.
    ``max`` (sweep) never matches a fixed URI amount.
    """
    try:
        wanted = Decimal(uri_amount)
    except (ArithmeticError, ValueError):
        return False
    return wanted != requested if isinstance(requested, Decimal) else True


def _amount(value: str) -> Decimal | str:
    """Parse a swap amount: a positive number, or the literal 'max' to sweep.

    Returns a :class:`~decimal.Decimal` (never a binary ``float``) so the amount
    can be scaled to base units exactly — float64 holds only ~15-16 significant
    decimals, enough to mis-size a large swap by a base unit.

    Rejecting ``<= 0`` / nan / inf — and amounts smaller than one base unit
    (1e-8) — here means no handler has to re-check, a typo'd or zero amount fails
    fast at the CLI, and a positive amount that would round to **zero** base
    units can never reach a tx (which would burn a fee on a no-op send).
    """
    if value.lower() == "max":
        return "max"
    try:
        amount = Decimal(value)
    except InvalidOperation:
        raise argparse.ArgumentTypeError(
            f"amount must be a positive number or 'max', got {value!r}"
        ) from None
    if not amount.is_finite() or amount <= 0:
        raise argparse.ArgumentTypeError(
            f"amount must be a positive number or 'max', got {value!r}"
        )
    # The finest base unit any supported asset has is CACAO's 1e-10; the
    # per-asset floor is enforced in _base_units, where the unit is known.
    if amount * FINEST_UNIT < 1:
        raise argparse.ArgumentTypeError(
            f"amount {value!r} is below one base unit (1e-10); too small to send"
        )
    return amount


def _nonneg_int(value: str) -> int:
    """argparse type for a non-negative integer (streaming quantity: 0 = auto)."""
    try:
        n = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"expected an integer, got {value!r}"
        ) from None
    if n < 0:
        raise argparse.ArgumentTypeError(f"must be >= 0, got {n}")
    return n


def _bps(value: str) -> int:
    """argparse type for a withdraw's basis points (1..10000), checked before
    the keystore prompt rather than after it."""
    try:
        bps = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not an integer: {value!r}") from None
    if not 1 <= bps <= 10000:
        raise argparse.ArgumentTypeError(f"must be 1..10000, got {bps}")
    return bps


def _pos_float(value: str) -> float:
    """argparse type for a positive fee rate in sats/vB.

    Zero (or less) would build an unrelayable transaction, which for a *bump* is
    worse than useless: it would be refused as a replacement while the original
    stays stuck.
    """
    try:
        rate = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"expected a fee rate in sats/vB, got {value!r}"
        ) from None
    if rate <= 0:
        raise argparse.ArgumentTypeError(f"must be > 0, got {rate}")
    return rate


def _pos_int(value: str) -> int:
    """argparse type for a positive integer (streaming interval: 0 is NOT "off" —
    it would request streaming handling, dropping the price tolerance, while the
    node returns a plain non-streaming quote with LIM=0)."""
    n = _nonneg_int(value)
    if n < 1:
        raise argparse.ArgumentTypeError(f"must be >= 1, got {n}")
    return n


def _amount_or_money(value: str) -> Decimal | str:
    """``--amount`` that may name a unit: a number or ``max`` as :func:`_amount`,
    or ``100EUR``/``100 NOK``/``0.1 ETH``, kept as text until the asset is known."""
    from swapsack.payreq import AMOUNT_RE

    try:
        Decimal(value)
    except InvalidOperation:
        if value.strip().lower() == "max":
            return "max"
        if AMOUNT_RE.match(value):
            return _AmountText(value)
        raise argparse.ArgumentTypeError(
            f"amount must be a number, optionally with a currency (100EUR, "
            f"'1000 NOK'), or 'max'; got {value!r}"
        ) from None
    return _amount(value)


def _qr_path(value: str) -> str:
    """argparse type for ``--qr-out``: a .png or .svg file name."""
    from swapsack.payreq import QR_SUFFIXES

    if Path(value).suffix.lower() not in QR_SUFFIXES:
        raise argparse.ArgumentTypeError(
            f"a QR code is written as .png or .svg, not {value!r}"
        )
    return value


def _margin(value: str) -> Decimal:
    from swapsack.payreq import parse_margin

    try:
        return parse_margin(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


def _add_margin_args(sub: argparse.ArgumentParser, *, receiving: bool) -> None:
    """``--margin`` (literal) and ``--my-margin`` (in my favour); one at most."""
    group = sub.add_mutually_exclusive_group()
    group.add_argument(
        "--margin",
        type=_margin,
        metavar="PCT",
        help=f"{'ask for' if receiving else 'send'} PCT more than --amount: "
        "2%% means 2%% more, -2%% means 2%% less",
    )
    favour = "ask for 2%% more" if receiving else "send 2%% less"
    group.add_argument(
        "--my-margin",
        type=_margin,
        metavar="PCT",
        help=f"a margin in your favour: 2%% means {favour}",
    )


def _base_units(amount: Decimal, unit: int = THORCHAIN_UNIT) -> int:
    """Scale a human ``--amount`` (whole asset units) to integer base units.

    ``unit`` is the asset's base unit (THORChain's shared 1e8 by default; CACAO
    is 1e10). Decimal end-to-end: a large amount like ``93393106.59778857`` must
    not pick up a float rounding error and be signed/broadcast one base unit off.

    Raises :class:`SwapAborted` when the amount is below one whole base unit —
    checked on the *unrounded* product, so a sub-unit amount like 0.6 base units
    is rejected rather than ROUND_HALF_EVEN'd up to 1 and silently over-sent. A
    0-value (or over-sent) tx is money the user didn't ask to move; main() turns
    an escaped SwapAborted into the standard ABORTED message.
    """
    product = amount * unit
    if product < 1:
        raise SwapAborted(
            f"amount {amount} is below one base unit (1/{unit}); too small to send"
        )
    return int(product.to_integral_value(rounding=ROUND_HALF_EVEN))


def _add_price_check_args(sub: argparse.ArgumentParser) -> None:
    """The CoinGecko opt-out, shared by every command that prices anything.

    Both the swap 'vs market' comparison and the EUR fee estimate go out to the
    same public feed, so one flag governs both — and every command that can
    trigger either has to offer it, or the opt-out is a lie somewhere.
    """
    sub.add_argument(
        "--price-check",
        dest="price_check",
        action="store_true",
        default=True,
        help="consult a public spot price (CoinGecko) to show the quote vs "
        "market and fees in EUR, and (with Coinbase) to convert an amount "
        "given in a currency; default on",
    )
    sub.add_argument(
        "--no-price-check",
        dest="price_check",
        action="store_false",
        help="make no external price request at all (no market comparison, no "
        "EUR fee estimate)",
    )


def _add_swap_args(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("--from", dest="from_", default="BTC", choices=list(ASSET))
    sub.add_argument("--to", dest="to_", default="ETH", choices=list(ASSET))
    sub.add_argument(
        "--amount", type=_amount, required=True, help="amount of --from asset, or 'max'"
    )
    sub.add_argument("--dest", help="destination address (default: derived from seed)")
    sub.add_argument("--key", help="keystore HD key label (default: first)")
    sub.add_argument(
        "--backend",
        choices=["thorchain", "maya", "cow", "chainflip", "auto"],
        default="auto",
        help="swap backend (auto = lowest price across all; cow = same-chain "
        "ETH-token swaps via a signed intent order, no memo/vault; chainflip = "
        "an independent cross-chain venue, executed as a vault swap — no "
        "broker, no deposit channel — from BTC (an OP_RETURN) or from ETH/ARB "
        "and their tokens (a Vault contract call); EVM destinations, plus BTC "
        "from an EVM source; see docs/chainflip-effort.md and "
        "docs/chainflip-evm.md)",
    )
    _add_price_check_args(sub)
    sub.add_argument(
        "--stream-interval",
        type=_pos_int,
        metavar="BLOCKS",
        help="streaming swap: blocks between sub-swaps (>=1). Splits the trade "
        "over time so each hits the pool smaller, sharply cutting slippage on "
        "large/thinly-pooled swaps — at the cost of a longer settlement (funds "
        "in-flight, exposed to price movement). Manages slippage itself, so it "
        "OVERRIDES --tolerance-bps (the memo limit is set to 0). See docs/streaming.md",
    )
    sub.add_argument(
        "--stream-quantity",
        type=_nonneg_int,
        metavar="N",
        help="streaming swap: number of sub-swaps (0/omit = let the network pick "
        "the count that minimises slippage). Only meaningful with --stream-interval",
    )


def _add_unconfirmed_arg(sub: argparse.ArgumentParser) -> None:
    """The opt-in to spending mempool UTXOs — every command that spends one."""
    sub.add_argument(
        "--allow-unconfirmed",
        action="store_true",
        help="also spend UTXOs still in the mempool (default: confirmed only). "
        "The spend pays their parents' fee shortfall on top (child-pays-for-"
        "parent), so a fee-stuck inbound is dragged along with it — but a "
        "parent that gets replaced or evicted takes this transaction with it. "
        "BTC/DASH only (ZEC indexes mined outputs only)",
    )


def _add_evm_rpc_args(sub: argparse.ArgumentParser) -> None:
    """One JSON-RPC override per EVM chain in :data:`_EVM_ADAPTERS`."""
    sub.add_argument("--eth-rpc", help="Ethereum JSON-RPC URL ($SWAPSACK_ETH_RPC)")
    sub.add_argument("--arb-rpc", help="Arbitrum JSON-RPC URL ($SWAPSACK_ARB_RPC)")
    sub.add_argument("--avax-rpc", help="Avalanche JSON-RPC URL ($SWAPSACK_AVAX_RPC)")
    sub.add_argument("--bsc-rpc", help="BSC JSON-RPC URL ($SWAPSACK_BSC_RPC)")


def _add_broadcast_args(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("--key", help="keystore HD key label (default: first)")
    sub.add_argument("--confirm", action="store_true", help="actually broadcast")
    sub.add_argument(
        "--yes", action="store_true", help="skip the interactive confirm (automation)"
    )
    sub.add_argument("--max-fee", type=int, help=MAX_FEE_HELP)
    sub.add_argument("--ada-api", help="Cardano Koios API URL ($SWAPSACK_ADA_API)")
    _add_evm_rpc_args(sub)
    sub.add_argument("--eth-gas", type=int, default=60000, help="ETH gas limit")
    sub.add_argument(
        "--fee-blocks",
        type=int,
        help="UTXO fee target in blocks (lower = faster & pricier); "
        "overrides config.toml [fees] target_blocks and $SWAPSACK_FEE_BLOCKS",
    )
    _add_unconfirmed_arg(sub)
    _add_price_check_args(sub)


def _add_liquidity_backend_arg(sub: argparse.ArgumentParser) -> None:
    # No 'auto': LP is not price-routed — it's a choice of which network (and
    # which pairing, RUNE vs Maya's CACAO) to hold the position on.
    sub.add_argument(
        "--backend",
        choices=["thorchain", "maya"],
        default="thorchain",
        help="network to LP on (maya pairs with CACAO and is the only one "
        "with a DASH or ADA pool; maya has no TRON pool)",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="swapsack",
        description="CLI multi-currency wallet with THORChain swaps",
    )
    parser.add_argument(
        "--version", "-V", action="version", version=f"%(prog)s {__version__}"
    )
    parser.add_argument("--keystore", help="keystore path ($SWAPSACK_KEYSTORE)")
    parser.add_argument(
        "--esplora",
        help="Esplora API base URL ($SWAPSACK_ESPLORA); used alone, in place of "
        "the built-in blockstream.info/mempool.space pair",
    )
    sub = parser.add_subparsers(dest="command")

    s = sub.add_parser("init", help="create an empty encrypted keystore")
    s.add_argument("--force", action="store_true")
    s.set_defaults(func=cmd_init)

    s = sub.add_parser("add-hd", help="add or generate a BIP39 mnemonic")
    s.add_argument("--label", required=True)
    src = s.add_mutually_exclusive_group()
    src.add_argument("--mnemonic", help="mnemonic (omit to be prompted)")
    src.add_argument("--generate", action="store_true", help="generate a fresh seed")
    s.add_argument("--bip39-passphrase")
    s.set_defaults(func=cmd_add_hd)

    s = sub.add_parser("add-raw", help="add a standalone private key")
    s.add_argument("--label", required=True)
    s.add_argument("--chain", required=True)
    s.add_argument("--secret", help="key (omit to be prompted)")
    s.set_defaults(func=cmd_add_raw)

    s = sub.add_parser("list", help="list keystore entries")
    s.set_defaults(func=cmd_list)

    s = sub.add_parser("show-seed", help="reveal an HD mnemonic (run privately)")
    s.add_argument("--key")
    s.set_defaults(func=cmd_show_seed)

    s = sub.add_parser(
        "address",
        help="show derived BTC, ETH, ARB, AVAX, BSC, TRON, DASH, ZEC, ADA, "
        "MAYA and THOR addresses",
    )
    s.add_argument("--key")
    s.set_defaults(func=cmd_address)

    s = sub.add_parser(
        "create-request",
        help="print a payment request (URI or address) for one of your "
        "addresses, optionally as a QR code",
    )
    s.add_argument(
        "--asset",
        type=str.upper,
        default="BTC",
        choices=list(ASSET),
        help="asset to be paid in (default BTC)",
    )
    s.add_argument(
        "--amount",
        type=_amount_or_money,
        help="amount to ask for; without it, only the address is printed. May "
        "be given in a currency (100EUR, '1000 NOK'): converted now, at the "
        "mean of the price sources (CoinGecko, Coinbase, CoinPaprika), "
        "rounded up",
    )
    _add_margin_args(s, receiving=True)
    s.add_argument("--label", help="payee name for the wallet to show (BIP21 only)")
    s.add_argument("--message", help="note for the wallet to show (BIP21 only)")
    s.add_argument(
        "--qr-out",
        metavar="FILE",
        type=_qr_path,
        help="write a QR code to FILE (.png or .svg)",
    )
    s.add_argument(
        "--qr-terminal", action="store_true", help="draw the QR code in the terminal"
    )
    s.add_argument(
        "--reuse",
        action="store_true",
        help="accept handing out the same address again. Required on UTXO "
        "chains (BTC, DASH, ZEC, ADA): swapsack has one receive address there, "
        "and reusing it links your payments on-chain",
    )
    s.add_argument("--key", help="keystore HD key label (default: first)")
    _add_price_check_args(s)
    s.set_defaults(func=cmd_create_request)

    s = sub.add_parser("balance", help="show balances across supported chains")
    s.add_argument("--key")
    s.add_argument("--eth-rpc", help="Ethereum JSON-RPC URL ($SWAPSACK_ETH_RPC)")
    s.add_argument("--arb-rpc", help="Arbitrum JSON-RPC URL ($SWAPSACK_ARB_RPC)")
    s.add_argument("--avax-rpc", help="Avalanche JSON-RPC URL ($SWAPSACK_AVAX_RPC)")
    s.add_argument("--tron-api", help="TRON API base URL ($SWAPSACK_TRON_API)")
    s.add_argument("--bsc-rpc", help="BSC JSON-RPC URL ($SWAPSACK_BSC_RPC)")
    s.add_argument("--dash-api", help=DASH_API_HELP)
    s.add_argument("--zec-lwd", help="Zcash lightwalletd host:port ($SWAPSACK_ZEC_LWD)")
    s.add_argument("--ada-api", help="Cardano Koios API URL ($SWAPSACK_ADA_API)")
    s.add_argument("--maya-api", help="MayaChain REST URL ($SWAPSACK_MAYA_API)")
    s.add_argument("--thornode", help="THORChain REST URL ($SWAPSACK_THORNODE)")
    s.add_argument(
        "--unit",
        type=str.upper,
        default="EUR",
        choices=list(_UNIT_NAMES),
        help="denominate the value column and the total in this unit "
        "(USDT/USDC price in USD — CoinGecko has no stablecoin rate); "
        "default EUR",
    )
    s.add_argument(
        "--zeros",
        action="store_true",
        help="show rows worth nothing instead of naming them on one line",
    )
    s.add_argument(
        "--lp-yield",
        action="store_true",
        help="after the sheet, report each liquidity position: its adds and "
        "withdraws, fee yield net of price moves, value now, P/L since the "
        "first deposit in --unit, and flagged pool-wide days (losses, "
        "repricings). Asks the network's public Midgard for the history",
    )
    s.add_argument(
        "--lp-withdrawn",
        dest="lp_withdrawn",
        action="store_true",
        default=True,
        help="with --lp-yield, also report fully withdrawn positions, found by "
        "walking each probed address's history at THORChain's and Maya's "
        "public Midgard; default on",
    )
    s.add_argument(
        "--no-lp-withdrawn",
        dest="lp_withdrawn",
        action="store_false",
        help="with --lp-yield, report open positions only: Midgard is asked "
        "about their own keys, not about every address balance probed",
    )
    s.add_argument(
        "--max-price-requests",
        type=int,
        help="most price requests --lp-yield may make (default 5, or config "
        "[prices] max_requests); prices already known from saved balance "
        "sheets or earlier runs cost none",
    )
    _add_price_check_args(s)
    s.set_defaults(func=cmd_balance)

    for name, handler, extra_help, chains, asset_help in (
        (
            "history",
            cmd_history,
            "list the transactions touching the wallet",
            HISTORY_CHAINS,
            "which chain to list (default BTC). TRX is read from TronGrid's "
            "address index; the EVM chains are absent: their RPCs have no "
            "address history index, so there is nothing to list them from",
        ),
        (
            "utxos",
            cmd_utxos,
            "list the wallet's outputs, spent ones included",
            LISTING_CHAINS,
            "which UTXO chain to list (default BTC); an account-model chain "
            "has no outputs to list",
        ),
    ):
        s = sub.add_parser(name, help=extra_help)
        s.add_argument("--key")
        s.add_argument(
            "--asset",
            type=str.upper,
            default="BTC",
            choices=list(chains),
            help=asset_help,
        )
        s.add_argument(
            "--limit",
            type=_pos_int,
            default=DEFAULT_TX_LIMIT,
            help=f"stop after this many transactions per address "
            f"(default {DEFAULT_TX_LIMIT}); a capped walk is reported as "
            "INCOMPLETE rather than presented as the whole picture",
        )
        s.add_argument(
            "--json", action="store_true", help="emit JSON instead of a table"
        )
        s.add_argument("--dash-api", help=DASH_API_HELP)
        s.add_argument(
            "--zec-lwd", help="Zcash lightwalletd host:port ($SWAPSACK_ZEC_LWD)"
        )
        if name == "history":
            s.add_argument(
                "--trongrid-api",
                help="TronGrid-compatible API with the /v1/accounts index "
                "($SWAPSACK_TRONGRID)",
            )
            s.add_argument(
                "--yes",
                action="store_true",
                help="skip the confirm before TRX history queries the indexer",
            )
        if name == "utxos":
            which = s.add_mutually_exclusive_group()
            which.add_argument(
                "--unspent", action="store_true", help="only outputs still unspent"
            )
            which.add_argument(
                "--spent", action="store_true", help="only outputs already spent"
            )
        else:
            s.set_defaults(unspent=False, spent=False)
        s.set_defaults(func=handler)

    s = sub.add_parser("quote", help="show a swap quote (best price across backends)")
    _add_swap_args(s)
    s.set_defaults(func=cmd_quote)

    s = sub.add_parser(
        "swap", help="build/verify (and with --confirm, broadcast) a swap"
    )
    _add_swap_args(s)
    s.add_argument("--confirm", action="store_true", help="actually broadcast")
    s.add_argument(
        "--yes", action="store_true", help="skip the interactive confirm (automation)"
    )
    s.add_argument("--max-fee", type=int, help=MAX_FEE_HELP)
    s.add_argument("--ada-api", help="Cardano Koios API URL ($SWAPSACK_ADA_API)")
    s.add_argument("--eth-rpc", help="Ethereum JSON-RPC URL ($SWAPSACK_ETH_RPC)")
    s.add_argument("--arb-rpc", help="Arbitrum JSON-RPC URL ($SWAPSACK_ARB_RPC)")
    s.add_argument("--avax-rpc", help="Avalanche JSON-RPC URL ($SWAPSACK_AVAX_RPC)")
    s.add_argument("--bsc-rpc", help="BSC JSON-RPC URL ($SWAPSACK_BSC_RPC)")
    s.add_argument(
        "--fee-blocks",
        type=int,
        help="UTXO fee target in blocks (lower = faster & pricier); "
        "overrides config.toml [fees] target_blocks and $SWAPSACK_FEE_BLOCKS",
    )
    s.add_argument(
        "--eth-gas", type=int, default=60000, help="gas limit for ETH deposit"
    )
    _add_unconfirmed_arg(s)
    s.add_argument(
        "--tolerance-bps",
        type=int,
        default=None,
        help="max basis points of price tolerance; omit for the backend's own "
        f"default ({DEFAULT_TOLERANCE_BPS} thornode/maya, {DEFAULT_COW_TOLERANCE_BPS} "
        "cow — there it becomes the signed order's on-chain buyAmount floor). "
        "Raise it for small/high-fee swaps refused at the default. Ignored "
        "when --stream-interval is set (streaming manages slippage itself)",
    )
    s.set_defaults(func=cmd_swap)

    s = sub.add_parser("add-liquidity", help="EXPERIMENTAL: add liquidity to a pool")
    s.add_argument("--asset", required=True, choices=list(ASSET))
    s.add_argument(
        "--amount",
        type=_amount,
        required=True,
        help="amount of --asset, or 'max' to add the whole balance (BTC/ETH); "
        "with --protocol-only, the amount of RUNE/CACAO instead",
    )
    sides = s.add_mutually_exclusive_group()
    sides.add_argument(
        "--symmetric",
        action="store_true",
        help="EXPERIMENTAL: two-sided add — pairs --amount with the matching "
        "RUNE/CACAO from your own balance, in two linked txs. Takes no entry "
        "slip, but both legs must land or the position sits pending",
    )
    sides.add_argument(
        "--protocol-only",
        action="store_true",
        help="EXPERIMENTAL: add RUNE/CACAO alone to the --asset pool; --amount "
        "is then RUNE (thorchain) or CACAO (maya). Takes entry slip, and "
        "withdraws entirely as RUNE/CACAO",
    )
    s.add_argument(
        "--address",
        help="add from this address of yours, which will then hold the position "
        "(BTC/DASH/ZEC; default: the one with the most to spend)",
    )
    _add_liquidity_backend_arg(s)
    _add_broadcast_args(s)
    s.set_defaults(func=cmd_add_liquidity)

    # One pair per network, so the token is in the command name rather than
    # hidden behind a --backend default.
    for token, pool_name, backend in (
        ("cacao", "Maya's CACAO Pool", "maya"),
        ("rune", "THORChain's RUNEPool", "thorchain"),
    ):
        s = sub.add_parser(
            f"{token}-pool-add",
            help=f"EXPERIMENTAL: deposit {token.upper()} into {pool_name}",
        )
        s.add_argument(
            "--amount",
            type=_amount,
            required=True,
            help=f"amount of {token.upper()} to deposit",
        )
        _add_broadcast_args(s)
        s.set_defaults(func=cmd_pool_add, backend=backend)

        s = sub.add_parser(
            f"{token}-pool-withdraw",
            help=f"EXPERIMENTAL: withdraw from {pool_name}",
        )
        s.add_argument(
            "--bps",
            type=_bps,
            default=10000,
            help="basis points to withdraw (1..10000)",
        )
        _add_broadcast_args(s)
        s.set_defaults(func=cmd_pool_withdraw, backend=backend)

    s = sub.add_parser(
        "withdraw-liquidity", help="EXPERIMENTAL: withdraw liquidity from a pool"
    )
    s.add_argument("--asset", required=True, choices=list(ASSET))
    s.add_argument(
        "--bps", type=_bps, default=10000, help="basis points to withdraw (1..10000)"
    )
    s.add_argument(
        "--address",
        help="withdraw the single-sided position held by this address of yours "
        "(BTC/DASH/ZEC/ADA; needed when several hold one)",
    )
    s.add_argument(
        "--protocol-only",
        action="store_true",
        help="EXPERIMENTAL, maya only: take a two-sided position out wholly as "
        "CACAO. Works while trading or signing is halted for the asset's chain",
    )
    _add_liquidity_backend_arg(s)
    _add_broadcast_args(s)
    s.set_defaults(func=cmd_withdraw_liquidity)

    s = sub.add_parser(
        "send",
        help="send to an external address (no swap); see --asset for the list",
    )
    s.add_argument("address", help="recipient address")
    s.add_argument(
        "--asset",
        default="BTC",
        choices=list(ASSET),
        help="asset to send (default BTC)",
    )
    s.add_argument(
        "--amount",
        type=_amount_or_money,
        required=True,
        help="amount to send, or 'max' to sweep. May be given in a currency "
        "(100EUR, '1000 NOK'): converted at the mean of CoinGecko's, "
        "Coinbase's and CoinPaprika's prices; at least two must have one, and "
        "all must agree within 2%%",
    )
    _add_margin_args(s, receiving=False)
    s.add_argument(
        "--accept-one-source",
        action="store_true",
        help="convert a currency --amount even if only one price source "
        "answers (shown before the confirm; not with --yes)",
    )
    s.add_argument("--key", help="keystore HD key label (default: first)")
    s.add_argument("--confirm", action="store_true", help="actually broadcast")
    s.add_argument(
        "--yes", action="store_true", help="skip the interactive confirm (automation)"
    )
    s.add_argument("--max-fee", type=int, help=MAX_FEE_HELP)
    s.add_argument("--ada-api", help="Cardano Koios API URL ($SWAPSACK_ADA_API)")
    s.add_argument(
        "--fee-blocks",
        type=int,
        help="UTXO fee target in blocks (lower = faster & pricier); "
        "overrides config.toml [fees] target_blocks and $SWAPSACK_FEE_BLOCKS",
    )
    s.add_argument("--eth-rpc", help="Ethereum JSON-RPC URL ($SWAPSACK_ETH_RPC)")
    s.add_argument("--arb-rpc", help="Arbitrum JSON-RPC URL ($SWAPSACK_ARB_RPC)")
    s.add_argument("--avax-rpc", help="Avalanche JSON-RPC URL ($SWAPSACK_AVAX_RPC)")
    s.add_argument("--bsc-rpc", help="BSC JSON-RPC URL ($SWAPSACK_BSC_RPC)")
    _add_unconfirmed_arg(s)
    s.add_argument("--tron-api", help="TRON API base URL ($SWAPSACK_TRON_API)")
    s.add_argument("--dash-api", help=DASH_API_HELP)
    s.add_argument("--maya-api", help="MayaChain REST URL ($SWAPSACK_MAYA_API)")
    s.add_argument("--thornode", help="THORChain REST URL ($SWAPSACK_THORNODE)")
    _add_price_check_args(s)
    s.set_defaults(func=cmd_send)

    s = sub.add_parser(
        "bump",
        help="fee-bump a stuck BTC transaction (BIP125 replace-by-fee)",
        description="Replace an unconfirmed BTC transaction with an identical "
        "one paying a higher fee. The recipient/vault output and any swap memo "
        "are kept byte-for-byte; the extra fee comes out of the change, and the "
        "replacement goes through the same verify gate as the original. "
        "BTC only: Dash implements no mempool replacement, and Zcash's spends "
        "do not signal RBF.",
    )
    s.add_argument("txid", help="the unconfirmed transaction to replace")
    s.add_argument(
        "--dest",
        help="the address the transaction must pay: a swap deposit's memo is "
        "parsed and must name exactly this payout address, a plain send must "
        "pay it. Refused otherwise; unchecked when omitted",
    )
    rate = s.add_mutually_exclusive_group()
    rate.add_argument(
        "--fee-rate",
        type=_pos_float,
        help="target fee rate in sats/vB (default: whatever --fee-blocks "
        "estimates). BIP125 still forces a 1 sat/vB increment over the old fee, "
        "so a rate at or below the current one bumps by that minimum",
    )
    rate.add_argument(
        "--fee-blocks",
        type=int,
        help="fee target in blocks (lower = faster & pricier); "
        "overrides config.toml [fees] target_blocks and $SWAPSACK_FEE_BLOCKS",
    )
    s.add_argument("--key", help="keystore HD key label (default: first)")
    s.add_argument("--confirm", action="store_true", help="actually broadcast")
    s.add_argument(
        "--yes", action="store_true", help="skip the interactive confirm (automation)"
    )
    s.add_argument(
        "--max-fee",
        type=int,
        default=50_000,
        help="max BTC fee in sats for the replacement",
    )
    _add_price_check_args(s)
    s.set_defaults(func=cmd_bump)

    s = sub.add_parser("status", help="track a swap by inbound txid")
    s.add_argument("txid")
    s.add_argument(
        "--backend",
        choices=["thorchain", "maya", "auto"],
        default="auto",
        help="network to query (auto = try all, report where observed)",
    )
    s.add_argument(
        "--json",
        action="store_true",
        help="print the protocol's own status body instead of a short summary",
    )
    _add_evm_rpc_args(s)
    _add_price_check_args(s)
    s.set_defaults(func=cmd_status)

    return parser


# Options whose value may start with a minus sign (`--margin -2%`).
_SIGNED_VALUE_OPTIONS = frozenset({"--margin", "--my-margin"})


def _glue_signed_values(argv: list[str]) -> list[str]:
    """Rewrite ``--margin -2%`` as ``--margin=-2%``.

    argparse takes a word starting with '-' for an option unless it looks like
    a plain negative number, which "-2%" does not, so it would answer
    "expected one argument".
    """
    out: list[str] = []
    words = iter(argv)
    for word in words:
        if word in _SIGNED_VALUE_OPTIONS:
            value = next(words, None)
            if value is not None and value.startswith("-"):
                out.append(f"{word}={value}")
                continue
            out.append(word)
            if value is not None:
                out.append(value)
            continue
        out.append(word)
    return out


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    # Shell tab-completion. argcomplete sets _ARGCOMPLETE only when the completion
    # machinery invokes us, so gate the import on it: normal runs pay nothing, and
    # there's no optional-vs-required ambiguity (it's a declared dependency).
    # Enable with: eval "$(register-python-argcomplete swapsack)"
    if "_ARGCOMPLETE" in os.environ:
        import argcomplete

        argcomplete.autocomplete(parser)
    args = parser.parse_args(
        _glue_signed_values(sys.argv[1:] if argv is None else argv)
    )
    if not getattr(args, "func", None):
        parser.print_help()
        return 1
    try:
        return args.func(args)
    except SwapAborted as exc:
        # Backstop for handlers with no local handler (e.g. _base_units raising
        # from cmd_quote): the standard ABORTED message, never a traceback.
        print(f"ABORTED: {exc}", file=sys.stderr)
        return 1
    except HTTP_ERRORS as exc:
        # Same backstop for the read paths that never got a local handler (the
        # HD account scan, for one). A public API timing out is not a bug in
        # this program, and a 60-line urllib3 traceback says nothing a user can
        # act on. Anything past the point of no return — a broadcast, an order —
        # is handled where it happens, and keeps its own more careful wording.
        # HostUnreachable already reads as a sentence (host, reason, attempts,
        # and where else to look); anything else gets the "network:" label so
        # it is not mistaken for a wallet-side failure.
        label = "" if isinstance(exc, HostUnreachable) else "network: "
        print(f"ERROR: {label}{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
