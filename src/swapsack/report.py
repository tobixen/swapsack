"""The printed sheets: rows in, aligned lines out — `balance`, `history`, `utxos`.

Pure — no network, no adapters, no printing — so the layout and, more
importantly, the *arithmetic of the total* can be tested offline.

Four rules the total obeys, all of them the same rule really: a balance sheet
may not quietly overstate what you have or understate what it does not know.

* A row it cannot price is **named**, never counted as zero. Silently dropping
  it under-reports the total with nothing on screen to say so — the same defect
  as the LP position `balance` used to hide entirely.
* Liquidity is totalled **separately** from spendable funds. An LP position is
  not liquid and its redeem value is gross of exit fees, so folding it into one
  number would present an estimate of a non-withdrawable amount as cash.
* A row worth nothing is not worth a line, but its absence is still accounted
  for: zero rows collapse into one trailing "zero:" line naming them, so a chain
  never simply disappears from the sheet.
* A chain that **did not answer** is not a chain holding nothing. Its row stays
  on the sheet with "?" for an amount, it is named in the footer, and the total
  is stamped INCOMPLETE — an unknown holding may not be quietly totalled as
  zero, and a warning on stderr does not count because stdout is what gets
  read, redirected and pasted.
"""

from __future__ import annotations

import dataclasses
import time
from typing import TYPE_CHECKING

from swapsack.pricefeed import Unit

if TYPE_CHECKING:  # imported for types only — report.py stays a leaf module
    from collections.abc import Sequence

    from swapsack.chains.base import BalanceReport
    from swapsack.chains.history import Output, WalletTx
    from swapsack.liquidity import ProtocolPool
    from swapsack.lpyield import LpReport
    from swapsack.thorchain import LiquidityPosition, PoolProviderPosition

# Column gap. Two spaces reads as a column; one reads as a typo.
GAP = "  "


@dataclasses.dataclass(frozen=True)
class Row:
    """One line of the sheet, before layout.

    ``asset`` is the wallet asset key used to price it (``BTC``, ``USDC-ETH``,
    …) — the same string `--asset` accepts, which is also `COINGECKO_IDS`' key.
    Empty means "no idea what this is worth", which the footer then says.
    """

    label: str
    amount: float
    asset: str = ""
    note: str = ""
    lp: bool = False  # a liquidity position: not spendable, never hidden
    approx: bool = False  # amount is an estimate (an LP's repriced total)
    # The chain did not answer. NOT the same as a zero balance: the amount is
    # unknown, so the row must never be hidden, never counted, and must make
    # the total say it is short of something.
    unavailable: bool = False

    def amount_text(self) -> str:
        if self.unavailable:
            return "?"
        return f"{'~' if self.approx else ''}{self.amount:.8f}"


def balance_row(report: BalanceReport) -> Row:
    """A wallet balance as a sheet row.

    The report's ``symbol`` doubles as the pricing key because it is the same
    string `--asset` accepts (`ETH-ARB`, `USDC-ETH`, …) — the property the
    Arbitrum labelling fix established, and the reason no lookup table is
    needed here.
    """
    note = report.note.strip("()")
    if report.pending:
        pending = report.pending / 10**report.decimals
        note = f"+{pending:.8f} pending" + (f"; {note}" if note else "")
    return Row(
        label=report.symbol,
        amount=report.confirmed / 10**report.decimals,
        asset=report.symbol,
        note=note,
    )


def lp_row(
    position: LiquidityPosition,
    *,
    source: str,
    asset_key: str = "",
    protocol: str = "RUNE",
    protocol_price_in_asset: float | None = None,
    unit_scale: int = 100_000_000,
) -> Row:
    """A liquidity position as a sheet row, indented under its asset.

    The amount is what the position is worth *in the pool's asset*: the asset
    side plus the RUNE/CACAO side repriced at the current pool rate. That second
    half is an estimate and gross of exit fees, so the row is marked ``approx``
    whenever it is included — and when no pool price is available the row shows
    the asset side alone and says the other side is uncounted, rather than
    quietly showing half a position as if it were whole.
    """
    asset_side = position.asset_redeem_value / unit_scale
    extras = []
    if protocol_price_in_asset is not None and position.protocol_redeem_value:
        other = position.protocol_redeem_value * protocol_price_in_asset / unit_scale
        amount, approx = asset_side + other, True
        extras.append(f"{other:.8f} via {protocol}")
    else:
        amount, approx = asset_side, False
        if position.protocol_redeem_value:
            extras.append(f"plus a {protocol} side not counted")
    if protocol_price_in_asset is not None and (
        position.asset_deposit_value or position.protocol_deposit_value
    ):
        deposited = (
            position.asset_deposit_value
            + position.protocol_deposit_value * protocol_price_in_asset
        ) / unit_scale
        extras.insert(0, f"deposited ~{deposited:.8f}")
    if position.pending_asset:
        extras.append(f"+{position.pending_asset / unit_scale:.8f} pending")
    if not position.asset_address:
        # A RUNE/CACAO-only add: valued in the pool's asset like the rest, but
        # a withdraw never pays out in that asset.
        extras.append(f"withdraws as {protocol}")
    return Row(
        label=f"  +LP {source} {short_pool(position.pool)}",
        amount=amount,
        asset=asset_key,
        note="; ".join(extras),
        lp=True,
        approx=approx,
    )


def pool_provider_row(position: PoolProviderPosition, pool: ProtocolPool) -> Row:
    """A CACAO Pool / RUNEPool share as a sheet row, indented under its token."""
    unit = 10**pool.decimals
    return Row(
        label=f"  +{pool.name}",
        amount=position.value / unit,
        asset=pool.token,
        note=(
            f"deposited {position.deposit_amount / unit:.8f}; "
            f"pnl {position.pnl / unit:+.8f}"
        ),
        lp=True,
    )


def short_pool(pool: str) -> str:
    """``ETH.USDC-0XA0B8…`` -> ``ETH.USDC``: 42 characters of contract carry no
    information the symbol and chain do not already give a reader."""
    return pool.split("-", 1)[0]


def value_of(row: Row, prices: dict[str, float]) -> float | None:
    """``row``'s worth in the price map's currency, or ``None`` if unpriceable."""
    price = prices.get(row.asset) if row.asset else None
    return None if price is None else row.amount * price


def render(
    rows: list[Row],
    *,
    unit: Unit | None = None,
    prices: dict[str, float] | None = None,
    show_zeros: bool = False,
) -> list[str]:
    """The sheet as lines. Without ``unit``/``prices`` the value column and the
    totals are simply absent — an unpriced sheet is a complete sheet, just a
    less informative one, so a dead price feed never costs the user their
    balances."""
    prices = prices or {}
    valued = unit is not None

    keep = [show_zeros or bool(r.amount) or r.lp or r.unavailable for r in rows]
    # An LP row is indented under the asset above it, so that asset keeps its
    # line even at zero — otherwise the position dangles under whatever row
    # happened to come before it.
    for i, row in enumerate(rows):
        if row.lp and i and not keep[i - 1] and not rows[i - 1].lp:
            keep[i - 1] = True
    shown = [row for row, wanted in zip(rows, keep, strict=True) if wanted]
    hidden = [
        row.label.strip() for row, wanted in zip(rows, keep, strict=True) if not wanted
    ]

    cells: list[tuple[str, str, str, str]] = []
    for row in shown:
        value = value_of(row, prices) if valued else None
        cells.append(
            (
                row.label,
                row.amount_text(),
                unit.format(value) if valued and value is not None else "",
                row.note,
            )
        )
    footer: list[str] = []
    silent = [row.label.strip() for row in rows if row.unavailable]
    if valued:
        totals, unpriced = _totals(shown, unit, prices, incomplete=bool(silent))
        if totals:
            cells.append(("", "", "", ""))  # blank line, then the totals block
            cells.extend(totals)
        if unpriced:
            names = ", ".join(unpriced)
            footer.append(f"not priced (excluded from the total): {names}")
    if silent:
        footer.append(
            f"did not answer (holdings unknown, not in the total): {', '.join(silent)}"
        )
    if hidden:
        footer.append(f"zero: {', '.join(hidden)}")
    # One layout pass over body *and* totals, so a total sits under the column
    # it totals rather than in a block of its own alignment.
    return _layout(cells, valued=valued) + footer


def align_columns(rows: Sequence[Sequence[str]], aligns: str) -> list[str]:
    """Pad ragged rows into columns. One char of ``aligns`` per column: ``<``/``>``.

    The **last** column is never padded — it is the free-text one (a note, a
    detail), and padding it would leave every line trailing spaces. Shared by
    every sheet here so their columns are laid out by one rule rather than three.
    """
    if not rows:
        return []
    widths = [max(len(row[i]) for row in rows) for i in range(len(aligns) - 1)]
    lines = []
    for row in rows:
        cells = [f"{row[i]:{aligns[i]}{w}}" for i, w in enumerate(widths)]
        cells.append(row[-1])
        lines.append(GAP.join(cells).rstrip())
    return lines


def _layout(cells: list[tuple[str, str, str, str]], *, valued: bool) -> list[str]:
    """Pad the columns to a common width: label left, numbers right, note left."""
    if valued:
        return align_columns(cells, "<>><")
    return align_columns(
        [(label, amount, note) for label, amount, _, note in cells], "<><"
    )


def _totals(
    rows: list[Row], unit: Unit, prices: dict[str, float], *, incomplete: bool = False
) -> tuple[list[tuple[str, str, str, str]], list[str]]:
    """The spendable/liquidity/total cells, and the names left out of them.

    ``incomplete`` marks the total as short of at least one chain that never
    answered — the number is still worth printing, but it must not read as the
    whole picture.
    """
    spendable = liquidity = 0.0
    unpriced: list[str] = []
    for row in rows:
        if row.unavailable:  # an unknown amount cannot be added or excused
            continue
        value = value_of(row, prices)
        if value is None:
            if row.amount:  # a row worth nothing is no loss to the total
                unpriced.append(row.label.strip())
            continue
        if row.lp:
            liquidity += value
        else:
            spendable += value

    cells = []
    if liquidity:
        cells.append(("spendable", "", unit.format(spendable), ""))
        cells.append(
            (
                "liquidity",
                "",
                unit.format(liquidity),
                "not spendable; gross of exit fees",
            )
        )
    cells.append(
        (
            "total",
            "",
            unit.format(spendable + liquidity),
            "INCOMPLETE — a chain did not answer" if incomplete else "",
        )
    )
    return cells, unpriced


# --- `balance --lp-yield`: one block per liquidity position -----------------


def _short_address(address: str) -> str:
    """Enough of a member address to tell two positions in one pool apart."""
    return address if len(address) <= 14 else f"{address[:8]}…{address[-4:]}"


def _signed(unit: Unit, value: float) -> str:
    return ("+" if value >= 0 else "-") + unit.format(abs(value))


def render_lp_report(report: LpReport, unit: Unit | None) -> list[str]:
    """A position's flows, fee yield, value and P/L, then the flagged days.

    A figure that cannot be stated reads ``n/a``, and the reason follows on
    a ``?`` line: a P/L left out without saying why would read as zero.
    """
    ticker = short_pool(report.pool).split(".", 1)[-1]
    since = report.since.strftime("%Y-%m-%d") if report.since else "?"
    span = f"since {since}"
    if report.until is not None:
        span = f"{since} to {report.until.strftime('%Y-%m-%d')}, closed"
    lines = [
        f"+LP {report.network} {short_pool(report.pool)}  "
        f"{_short_address(report.member)}  {span}"
    ]
    cells = []
    for flow in report.flows:
        sides = [f"{flow.asset:.8f} {ticker}"] if flow.asset else []
        if flow.protocol:
            sides.append(f"{flow.protocol:.8f} {report.protocol}")
        cells.append(
            (
                "  " + flow.date.strftime("%Y-%m-%d"),
                flow.kind + (" (pending)" if flow.pending else ""),
                " + ".join(sides) or "-",
                "n/a" if flow.value is None else f"~{flow.value:.8f} {ticker}",
                unit.format(flow.fiat) if unit and flow.fiat is not None else "",
            )
        )
    lines += align_columns(cells, "<<>><")
    lines.append(
        "  fee yield  "
        + (
            "n/a"
            if report.fee_yield is None
            else f"{report.fee_yield:+.8f} {ticker} (net of price moves)"
        )
    )
    now = "n/a" if report.value_now is None else f"~{report.value_now:.8f} {ticker}"
    if report.closed:
        now = "closed (fully withdrawn)"
    elif unit and report.fiat_now is not None:
        now += f"  {unit.format(report.fiat_now)}"
    lines.append(f"  now        {now}")
    asset_pnl = report.asset_pnl
    lines.append(
        "  net        "
        + (
            "n/a"
            if asset_pnl is None
            else f"{asset_pnl:+.8f} {ticker} (each flow at its day's pool rate)"
        )
    )
    if unit is not None:
        pnl = report.pnl
        lines.append(
            "  P/L        "
            + (
                "n/a"
                if pnl is None
                else f"{_signed(unit, pnl)} "
                + ("realised" if report.closed else f"since {since}")
            )
        )
    for event in report.events:
        day = event.date.strftime("%Y-%m-%d")
        if event.kind == "repricing":
            text = (
                f"repricing: {ticker} per {report.protocol} {event.change:+.1%} "
                "in one day"
            )
        else:
            what = "pool-wide loss" if event.kind == "loss" else "unexplained jump"
            text = f"{what}: value index {event.change:+.2%}"
            if event.amount is not None:
                text += f" ({event.amount:+.8f} {ticker}, not in the fee yield)"
        lines.append(f"  ! {day}  {text}")
    lines += [f"  ? {problem}" for problem in report.problems]
    return lines


# --- the `history` and `utxos` listings --------------------------------------
#
# Both are UTXO-chain views of the same fetched data (see
# :mod:`swapsack.chains.history`), and both print **full** transaction ids. A
# truncated id is not something you can paste into `swapsack status`, an
# explorer or a support thread, which is the entire reason for having the
# listing; `--json` is there for anything that wants to be narrower.


def _scaled(value: int, decimals: int, *, signed: bool = False) -> str:
    text = f"{value / 10**decimals:.{decimals}f}"
    return f"+{text}" if signed and value >= 0 else text


def _when(confirmed: bool, block_time: int | None, block_height: int | None) -> str:
    """When it happened, in UTC — or the honest substitute.

    A transaction still in the mempool has no time to state, and a source that
    confirms one without dating it leaves only the height. Both beat a blank
    column, which reads as "nothing known".
    """
    if not confirmed:
        return "mempool"
    if block_time:
        return time.strftime("%Y-%m-%d %H:%M", time.gmtime(block_time))
    return f"block {block_height}" if block_height is not None else "confirmed"


def memo_text(memo: bytes) -> str:
    """An OP_RETURN payload as text when it *is* text, hex otherwise.

    A THORChain/Maya memo is printable ASCII (``=:ETH.ETH:0x…``) and reading it
    is how you tell what a deposit asked for. A Chainflip vault-swap payload is
    binary; decoding that as text would print mojibake, so it falls back to the
    hex an explorer would show.
    """
    try:
        text = memo.decode("ascii")
    except UnicodeDecodeError:
        return memo.hex()
    return text if text.isprintable() else memo.hex()


def render_history(
    transactions: Sequence[WalletTx], *, symbol: str, decimals: int = 8
) -> list[str]:
    """Every transaction touching the wallet, newest first, as lines.

    The amount column is the **net** effect on the wallet, signed, because that
    is the number a reader is looking for. The fee is shown only on transactions
    the wallet actually paid for: an incoming transaction's fee was the sender's
    cost, and putting it on our row would misattribute it.
    """
    if not transactions:
        return [f"no transactions found for {symbol}"]
    rows: list[tuple[str, ...]] = [("WHEN", f"NET ({symbol})", "TXID", "DETAIL")]
    for tx in transactions:
        detail = []
        if tx.has_op_return:
            detail.append("swap deposit")
        if tx.counterparties:
            detail.append("-> " + ", ".join(tx.counterparties))
        if tx.memo:
            detail.append(f"memo {memo_text(tx.memo)}")
        if tx.outgoing:
            detail.append(f"fee {tx.fee}")
        rows.append(
            (
                _when(tx.confirmed, tx.block_time, tx.block_height),
                _scaled(tx.net, decimals, signed=True),
                tx.txid,
                "; ".join(detail),
            )
        )
    net = sum(tx.net for tx in transactions)
    return [
        *align_columns(rows, "<><<"),
        "",
        f"{len(transactions)} transactions, net "
        f"{_scaled(net, decimals, signed=True)} {symbol}",
    ]


def render_outputs(
    outputs: Sequence[Output], *, symbol: str, decimals: int = 8
) -> list[str]:
    """Every output that ever paid the wallet — spent ones included — as lines.

    Only the *unspent* ones are totalled. Spent outputs are history; adding them
    would double-count money that has already left.
    """
    if not outputs:
        return [f"no outputs found for {symbol}"]
    rows: list[tuple[str, ...]] = [
        ("WHEN", "OUTPOINT", f"AMOUNT ({symbol})", "PATH", "STATUS")
    ]
    for out in outputs:
        rows.append(
            (
                _when(out.confirmed, out.block_time, out.block_height),
                out.outpoint,
                _scaled(out.value, decimals),
                out.path,
                f"spent by {out.spent_by}" if out.spent else "unspent",
            )
        )
    unspent = [o for o in outputs if not o.spent]
    total = sum(o.value for o in unspent)
    return [
        *align_columns(rows, "<<><<"),
        "",
        f"{len(unspent)} unspent of {len(outputs)} outputs, "
        f"{_scaled(total, decimals)} {symbol}",
    ]


# --- `status`: a THORChain/Maya /tx/status body, read for a human -------------
#
# The node's answer is a nested JSON object of a dozen stages; what anyone
# running `status` wants is three facts: what went in, where it is now, what
# came out. `status --json` still prints the body itself.

# In the order a swap passes them. Only stages present in the body count: the
# node omits the ones that do not apply (no outbound delay for a small swap).
_TX_STAGES = (
    ("inbound_observed", "waiting for the vaults to observe the inbound"),
    ("inbound_confirmation_counted", "waiting for inbound confirmations"),
    ("inbound_finalised", "waiting for the inbound to finalise"),
    ("swap_status", "swapping"),
    ("swap_finalised", "waiting for the swap to finalise"),
    ("outbound_delay", "outbound delayed"),
    ("outbound_signed", "waiting for the outbound to be signed and sent"),
)


def _thor_amount(coin: dict) -> str:
    """A thornode coin as ``0.01000000 BTC.BTC``: 1e8 base units, except
    Maya's native CACAO (1e10, see :func:`swapsack.thorchain.asset_unit`)."""
    from swapsack.thorchain import asset_unit

    asset = str(coin.get("asset", "?"))
    try:
        amount = _scaled(int(coin.get("amount", 0)), len(str(asset_unit(asset))) - 1)
    except (TypeError, ValueError):
        amount = str(coin.get("amount"))
    return f"{amount} {asset}"


def _coins(coins: list | None) -> str:
    return " + ".join(_thor_amount(c) for c in coins or []) or "nothing"


def _minutes(seconds: object) -> str:
    try:
        return f"~{max(1, round(int(seconds) / 60))} min"  # type: ignore[call-overload]
    except (TypeError, ValueError):
        return ""


def _tx_state(stages: dict) -> str:
    if not any(isinstance(stages.get(key), dict) for key, _ in _TX_STAGES):
        return "unknown"  # nothing to read a state from; not "done"
    for key, waiting in _TX_STAGES:
        stage = stages.get(key)
        if not isinstance(stage, dict):
            continue
        if key == "swap_status":
            if not stage.get("pending"):
                continue
            streaming = stage.get("streaming") or {}
            if streaming.get("quantity"):
                return (
                    f"{waiting} (streaming, {streaming.get('count', 0)}/"
                    f"{streaming['quantity']} sub-swaps done)"
                )
            return waiting
        if stage.get("completed"):
            continue
        extra = ""
        if key == "inbound_confirmation_counted":
            extra = _minutes(stage.get("remaining_confirmation_seconds"))
        elif key == "outbound_delay":
            extra = _minutes(stage.get("remaining_delay_seconds"))
            blocks = stage.get("remaining_delay_blocks")
            if blocks:
                extra = f"{extra}, {blocks} blocks" if extra else f"{blocks} blocks"
        return f"{waiting} ({extra} left)" if extra else waiting
    return "done"


def render_tx_status(status: dict) -> list[str]:
    """A few lines saying what a swap took in, where it is, and what it paid."""
    stages = status.get("stages") or {}
    tx = status.get("tx")
    if not tx and not (stages.get("inbound_observed") or {}).get("started"):
        return ["  state: not observed"]
    lines = []
    if tx:
        sender = tx.get("from_address")
        lines.append(
            f"  in:    {_coins(tx.get('coins'))}"
            + (f" from {sender}" if sender else "")
        )
        if tx.get("memo"):
            lines.append(f"  memo:  {tx['memo']}")
    lines.append(f"  state: {_tx_state(stages)}")
    out_txs = status.get("out_txs") or []
    for out in out_txs:
        kind = (
            "refund" if str(out.get("memo", "")).upper().startswith("REFUND") else "out"
        )
        dest = out.get("to_address", "?")
        lines.append(f"  {kind + ':':<6} {_coins(out.get('coins'))} -> {dest}")
        if out.get("id"):
            lines.append(f"         tx {out['id']}")
    if not out_txs:
        for planned in status.get("planned_out_txs") or []:
            kind = "refund" if planned.get("refund") else "out"
            lines.append(
                f"  {kind + ':':<6} {_thor_amount(planned.get('coin') or {})} -> "
                f"{planned.get('to_address', '?')} (planned, not sent yet)"
            )
    return lines
