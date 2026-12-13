"""Swap backends and lowest-price routing.

Two kinds of backend exist behind one small protocol (``name``, ``client``,
``executor``, ``serves()``, ``try_quote()``):

- *thornode-style* (THORChain and its fork Maya — same API and ``=:`` memo
  format, so one client drives both): executes by paying an inbound vault with
  a memo (``executor = "memo-deposit"``).
- *CoW Protocol*: same-chain ETH-token swaps executed by signing an EIP-712
  order (``executor = "signed-order"``); see ``swapsack.cow``.
- *Chainflip*: an independent cross-chain venue, executed by putting the swap
  parameters in our own transaction (``executor = "vault-swap"``) — an
  OP_RETURN from a UTXO source, a call into the Vault contract from an EVM one;
  see ``swapsack.chainflip``, ``docs/chainflip-effort.md`` and
  ``docs/chainflip-evm.md``.

``gather_quotes`` asks every backend that can serve the pair and normalizes to
"expected output in 1e8 units", so ``best_quote`` picks the backend giving the
most output regardless of kind; the CLI then dispatches execution on
``executor``.
"""

from __future__ import annotations

import dataclasses
import os
from typing import TYPE_CHECKING, Protocol

from swapsack.net import HTTP_ERRORS
from swapsack.thorchain import (
    DEFAULT_BASE_URLS,
    Quote,
    ThorchainClient,
    ThorchainError,
    effective_tolerance_bps,
)

if TYPE_CHECKING:
    from swapsack.chainflip import ChainflipQuote
    from swapsack.cow import CowQuote

# See thorchain.DEFAULT_BASE_URLS for why THORChain has a fallback list rather
# than a single default. Maya has no known second public node yet, so it stays
# a single URL; override either with SWAPSACK_THORNODE/SWAPSACK_MAYANODE.
DEFAULT_MAYANODE = "https://mayanode.mayachain.info"


# A native asset (RUNE/CACAO) is swapped by depositing on its own network via
# MsgDeposit, so only that network's backend can serve it — the other network
# treats the asset as an external chain (inbound vault + MsgSend, which
# CosmosAdapter does not implement). Keyed by the adapter's chain.
NATIVE_HOME_BACKEND = {"THOR": "thorchain", "MAYA": "maya"}


class SwapBackend(Protocol):
    """What ``gather_quotes``/``best_quote`` and the CLI need from a backend."""

    name: str
    client: object  # has close(); thornode-style backends expose ThorchainClient
    executor: str  # "memo-deposit" | "signed-order" | "vault-swap"; the CLI
    # dispatches on it

    def serves(self, from_asset: str, to_asset: str) -> bool: ...

    def try_quote(
        self,
        from_asset: str,
        to_asset: str,
        amount: int,
        destination: str | None,
        *,
        tolerance_bps: int | None = None,
        streaming_interval: int | None = None,
        streaming_quantity: int | None = None,
        reasons: list[str] | None = None,
    ) -> Quote | CowQuote | ChainflipQuote | None:
        """A quote, or None; when None, why goes onto ``reasons`` if given."""
        ...


@dataclasses.dataclass(frozen=True)
class Backend:
    """A thornode-style backend (THORChain / Maya)."""

    name: str
    client: ThorchainClient

    executor = "memo-deposit"

    def serves(self, from_asset: str, to_asset: str) -> bool:
        # Whether a pool exists/trades is only knowable from the quote itself,
        # so a thornode backend "serves" everything and lets try_quote decide.
        return True

    def try_quote(
        self,
        from_asset: str,
        to_asset: str,
        amount: int,
        destination: str | None,
        *,
        tolerance_bps: int | None = None,
        streaming_interval: int | None = None,
        streaming_quantity: int | None = None,
        reasons: list[str] | None = None,
    ) -> Quote | None:
        """One quote, or None when this backend can't serve the swap (no pool,
        halted, below minimum, no memo, or a network error); the why goes onto
        ``reasons`` when given.

        ``tolerance_bps`` is always passed explicitly (None -> the client omits
        the param -> no limit — the informational ``quote`` path, where the
        price must come back even when fees exceed any default tolerance);
        merely leaving the kwarg off would let the client fall back to its
        DEFAULT_TOLERANCE_BPS and refuse the quote. Streaming forces LIM=0 via
        the shared effective_tolerance_bps rule.
        """
        extra: dict[str, int | None] = {
            "tolerance_bps": effective_tolerance_bps(tolerance_bps, streaming_interval)
        }
        if streaming_interval is not None:
            extra["streaming_interval"] = streaming_interval
            if streaming_quantity is not None:
                extra["streaming_quantity"] = streaming_quantity
        try:
            quote = self.client.quote_swap(
                from_asset, to_asset, amount, destination, **extra
            )
        except (ThorchainError, *HTTP_ERRORS) as exc:
            _note(reasons, str(exc))
            return None
        if not quote.memo:
            _note(reasons, "the quote carries no memo to deposit with")
        elif amount < quote.recommended_min_amount_in:
            _note(
                reasons,
                f"amount {amount} is below the recommended minimum of "
                f"{quote.recommended_min_amount_in} (1e8 units)",
            )
        else:
            return quote
        return None

    def missing_pools(self, from_asset: str, to_asset: str) -> list[str]:
        """The assets of this pair the network has no pool for.

        Empty when the node cannot say. The network's own coin (RUNE/CACAO) is
        the other side of every pool and has none of its own.
        """
        try:
            pools = {pool.asset.upper() for pool in self.client.pools()}
        except (ThorchainError, *HTTP_ERRORS):
            return []
        if not pools:
            return []
        return [
            asset
            for asset in (from_asset, to_asset)
            if asset.upper() not in pools
            and NATIVE_HOME_BACKEND.get(asset.split(".", 1)[0]) != self.name
        ]


def name_missing_pools(
    backends: list[SwapBackend],
    refusals: dict[str, str],
    from_asset: str,
    to_asset: str,
) -> None:
    """Replace a refusal in ``refusals`` that really means "no such pool".

    The node's wording cannot be matched on: depending on what it checks first,
    an asset it has no pool for comes back as a bad destination address, a
    THORName that doesn't exist or an empty from address. So ask for the pool
    list. That costs a request per network; call it only when the swap failed.
    """
    for backend in backends:
        if backend.name not in refusals or not isinstance(backend, Backend):
            continue
        missing = backend.missing_pools(from_asset, to_asset)
        if missing:
            # Without the token's contract address, which only adds noise here.
            names = " or ".join(asset.split("-", 1)[0] for asset in missing)
            refusals[backend.name] = f"has no {names} pool, so it cannot swap this pair"


def _note(reasons: list[str] | None, reason: str) -> None:
    if reasons is not None:
        reasons.append(reason)


def mayanode_url() -> str:
    """The Maya node every Maya request goes to (``$SWAPSACK_MAYANODE``)."""
    return os.environ.get("SWAPSACK_MAYANODE") or DEFAULT_MAYANODE


def default_backends() -> list[Backend]:
    """The thornode-style backends (used directly by LP/status/balance, which
    speak the thornode API; swap routing adds CoW via :func:`swap_backends`)."""
    thornode = os.environ.get("SWAPSACK_THORNODE") or DEFAULT_BASE_URLS
    return [
        Backend("thorchain", ThorchainClient(thornode)),
        Backend("maya", ThorchainClient(mayanode_url(), path_prefix="mayachain")),
    ]


def swap_backends() -> list[SwapBackend]:
    """Every backend a swap/quote can price-route across.

    Chainflip earns its place as an independent protocol: it keeps answering
    when THORChain and Maya halt together (as they did on 2026-08-18). Its
    ``vault-swap`` executor takes the shape of its source chain — a Bitcoin
    transaction or an EVM contract call — so the CLI routes execution there
    only for the pairs it can both build and gate; see ``cli._can_execute`` and
    ``chainflip.can_settle_vault_swap``.
    """
    from swapsack.chainflip import default_chainflip_backend
    from swapsack.cow import default_cow_backend

    return [*default_backends(), default_cow_backend(), default_chainflip_backend()]


def get_backend(name: str) -> SwapBackend:
    for backend in swap_backends():
        if backend.name == name:
            return backend
    raise ValueError(f"unknown backend {name!r}")


def gather_quotes(
    backends: list[SwapBackend],
    from_asset: str,
    to_asset: str,
    amount: int,
    destination: str | None,
    *,
    tolerance_bps: int | None = None,
    streaming_interval: int | None = None,
    streaming_quantity: int | None = None,
    refusals: dict[str, str] | None = None,
) -> list[tuple[SwapBackend, Quote | CowQuote | ChainflipQuote]]:
    """Quote every backend that can serve this pair; drop the ones that can't.

    ``tolerance_bps`` is threaded into each quote, so backend selection happens
    at the same tolerance the swap will lock in. ``streaming_interval``/
    ``streaming_quantity`` request a streaming (slip-reducing) quote on the
    thornode backends — and rule out backends with no streaming concept — so
    selection reflects the price the swap will actually use.

    ``refusals``, when given, collects why each backend that serves the pair
    returned no quote (backend name -> reason), so a caller left with nothing
    can say why rather than only that.
    """
    results: list[tuple[SwapBackend, Quote | CowQuote | ChainflipQuote]] = []
    for backend in backends:
        if not backend.serves(from_asset, to_asset):
            continue
        reasons: list[str] = []
        quote = backend.try_quote(
            from_asset,
            to_asset,
            amount,
            destination,
            tolerance_bps=tolerance_bps,
            streaming_interval=streaming_interval,
            streaming_quantity=streaming_quantity,
            reasons=reasons,
        )
        if quote is not None:
            results.append((backend, quote))
        elif refusals is not None:
            refusals[backend.name] = "; ".join(reasons) or "no quote"
    return results


def best_quote(
    results: list[tuple[SwapBackend, Quote | CowQuote | ChainflipQuote]],
) -> tuple[SwapBackend, Quote | CowQuote | ChainflipQuote]:
    """The backend giving the most output (expected_amount_out, 1e8 base units)."""
    return max(results, key=lambda pair: pair[1].expected_amount_out)
