"""Deciding whether a THORChain/Maya swap is streamed, and at what price limit.

A streaming swap is split into sub-swaps over several blocks, so that each one
moves the pool less. :func:`quote_with_streaming` is the single place that
decides; backend selection (``Backend.try_quote``) and execution
(``prepare_swap``) both go through it, so they cannot quote differently.

See ``docs/streaming.md`` for the live measurements behind the rules.
"""

from __future__ import annotations

import dataclasses
from typing import TYPE_CHECKING, Any

from swapsack.net import HTTP_ERRORS
from swapsack.thorchain import (
    Quote,
    ThorchainError,
    asset_unit,
    tolerance_rejection,
)

if TYPE_CHECKING:
    from collections.abc import Callable

# Streaming costs time, so it has to save more than both of these.
MIN_SAVING_BPS = 10
MIN_SAVING_EUR = 0.20


@dataclasses.dataclass(frozen=True)
class Streaming:
    """What the user wants: by default, stream when it saves enough.

    ``interval`` (blocks between sub-swaps) forces streaming; ``quantity`` is
    the number of sub-swaps that goes with it (None/0 = the network picks).
    ``enabled=False`` forces a single swap. ``eur_price`` looks up the EUR price
    of one whole output coin; without a price only the relative saving counts.
    """

    interval: int | None = None
    quantity: int | None = None
    enabled: bool = True
    eur_price: Callable[[], float | None] | None = None


AUTO_STREAMING = Streaming()


def quote_with_streaming(
    client: Any,  # noqa: ANN401 (ThorchainClient or ThorchainLike)
    from_asset: str,
    to_asset: str,
    amount: int,
    destination: str | None,
    *,
    tolerance_bps: int | None,
    streaming: Streaming = AUTO_STREAMING,
) -> Quote:
    """The quote to use, streamed or not; raises ThorchainError when refused.

    ``tolerance_bps`` of None asks for a price without any limit.
    """

    def ask(**kwargs: int | None) -> Quote:
        return client.quote_swap(from_asset, to_asset, amount, destination, **kwargs)

    def ask_streamed(**kwargs: int) -> Quote:
        # tolerance_bps would make the node compare the limit to what a single
        # swap emits, and refuse. liquidity_tolerance_bps puts a limit in the
        # memo relative to the streamed output instead.
        if tolerance_bps is not None:
            kwargs["liquidity_tolerance_bps"] = tolerance_bps
        return ask(tolerance_bps=None, **kwargs)

    # THORChain streams by itself (several sub-swaps per block) unless told to
    # use one sub-swap. Maya only streams when given an interval.
    self_streaming = getattr(client, "path_prefix", None) == "thorchain"

    if not streaming.enabled:
        single = {"streaming_quantity": 1} if self_streaming else {}
        return ask(tolerance_bps=tolerance_bps, **single)

    forced = streaming.interval is not None
    plain: Quote | None = None
    refusal: ThorchainError | None = None
    limit = 0
    if not forced or tolerance_bps is not None:
        try:
            plain = ask(tolerance_bps=tolerance_bps)
            limit = plain.price_limit
        except ThorchainError as exc:
            rejected = tolerance_rejection(str(exc))
            if rejected is None:
                raise
            refusal = exc
            limit = rejected[1]

    if plain is not None and not forced and (self_streaming or _low_slip(plain)):
        return plain

    params: dict[str, int] = {}
    if forced:
        params["streaming_interval"] = streaming.interval
        if streaming.quantity is not None:
            params["streaming_quantity"] = streaming.quantity
    elif not self_streaming:
        params["streaming_interval"] = 1
    try:
        streamed = ask_streamed(**params)
    except (ThorchainError, *HTTP_ERRORS):
        if plain is not None and not forced:
            return plain
        raise
    if streamed.expected_amount_out < limit:
        # The user's own limit, which the node was not asked to apply. In the
        # node's words, so that it is explained like the node's own refusal.
        raise ThorchainError(
            f"streamed, emit asset {streamed.expected_amount_out} less than "
            f"price limit {limit}"
        ) from refusal
    if plain is None or forced or _saves_enough(plain, streamed, to_asset, streaming):
        return streamed
    return plain


def _low_slip(plain: Quote) -> bool:
    """Whether streaming cannot save enough, whatever the streamed quote says.

    A swap loses about as much to the price it moves as to the slip fee.
    """
    return 2 * plain.fees.slippage_bps <= MIN_SAVING_BPS


def _saves_enough(
    plain: Quote, streamed: Quote, to_asset: str, streaming: Streaming
) -> bool:
    saved = streamed.expected_amount_out - plain.expected_amount_out
    if saved * 10_000 <= plain.expected_amount_out * MIN_SAVING_BPS:
        return False
    price = streaming.eur_price() if streaming.eur_price is not None else None
    return price is None or saved / asset_unit(to_asset) * price > MIN_SAVING_EUR
