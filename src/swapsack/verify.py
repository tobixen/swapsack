"""The pre-broadcast safety gate for Bitcoin -> * swaps.

Given the outputs of an *unsigned* transaction and the swap we intend it to
perform, return a list of human-readable problems. An empty list means the
transaction matches the intended swap exactly and is safe to sign and
broadcast; a non-empty list MUST block broadcasting. On THORChain a wrong
vault, amount or memo means irreversible loss of funds, so this gate is
deliberately strict and pulls in no chain library (easy to read and test): it
imports a sizing constant from :mod:`swapsack.chains.coins` and a string helper
from :mod:`swapsack.addresses`, both pure Python.
"""

from __future__ import annotations

import dataclasses

from swapsack.addresses import strip_cashaddr_prefix, tron_account, tron_address
from swapsack.chains.coins import P2WPKH

OP_RETURN_MAX_BYTES = 80
# The --max-fee a UTXO spend gets when none is given, in 1e-8 base units
# (0.0005 BTC/DASH/ZEC); a chain whose fees run higher overrides it.
DEFAULT_MAX_FEE = 50_000
# wei (1e18) per THORChain base unit (1e8)
WEI_PER_THORCHAIN_UNIT = 10**10


def memo_pays_destination(destination: str, memo: str | bytes) -> bool:
    """Whether the swap memo actually pays ``destination``.

    Exact (case-sensitive) match — correct for bech32 (BTC) and base58 (TRON),
    where case is significant. Only EVM hex addresses (``0x…``) get a
    case-insensitive fallback, since THORChain may re-case them.

    A **binary** memo (a Chainflip vault-swap payload) encodes its destination
    in a chain-specific layout this text search cannot read, so it is refused
    rather than waved through: a caller that binds the destination some other
    way must say so by leaving ``destination`` empty, which makes the skip
    deliberate and greppable instead of accidental.
    """
    if not destination:
        return True
    if isinstance(memo, bytes):
        return False
    address = strip_cashaddr_prefix(destination)  # no memo carries the prefix
    if address and address in memo:
        return True
    if destination.lower().startswith("0x"):
        return destination.lower() in memo.lower()
    return False


# The spellings THORChain and Maya accept for the swap command (`=` is what
# their quotes return).
_SWAP_MEMO_COMMANDS = frozenset({"=", "s", "swap"})


def swap_memo_destination(memo: str) -> str | None:
    """The payout address a THORChain/Maya swap memo names, or None.

    ``SWAP:ASSET:DEST[/REFUND]:LIMIT…`` — the third field, without the optional
    refund address. None for anything that is not a swap memo or has no
    destination, so a caller can refuse rather than guess.
    """
    fields = memo.split(":")
    if len(fields) < 3 or fields[0].lower() not in _SWAP_MEMO_COMMANDS:
        return None
    return fields[2].split("/", 1)[0] or None


# Chainflip's output-asset ids on Tron (chainflip.VAULT_SWAP_ASSET_IDS; a test
# keeps the two in step). A Bitcoin payload's destination is 20 bytes for Tron
# and EVM chains alike, so only the asset id tells which kind of address it is.
TRON_ASSET_IDS = frozenset({17, 18})


def memo_names_destination(destination: str, memo: str | bytes) -> bool:
    """Whether ``memo``, parsed back, pays exactly ``destination``.

    The strict sibling of :func:`memo_pays_destination`, for a memo read back
    off the chain rather than one a quote just returned: the destination is
    *parsed out* and compared whole, so a prefix or any other substring of the
    memo does not pass. Case is significant except for EVM hex (``0x…``), and a
    ``bitcoincash:`` prefix on ``destination`` is ignored: no memo carries one.

    ``memo`` may be the raw OP_RETURN bytes. A Chainflip vault-swap payload is
    decoded and its fixed 20-byte destination field compared with the bytes of
    ``destination``, which must be an address on the chain the payload names:
    ``T…`` for Tron, ``0x…`` otherwise. Bytes that are neither UTF-8 nor
    Chainflip's format name nobody. An empty ``destination`` is refused:
    this is only ever asked when there is something to check.
    """
    if not destination:
        return False
    if isinstance(memo, bytes):
        vault_swap = is_vault_swap_payload(memo)
        if vault_swap is not None:
            if vault_swap.asset_id in TRON_ASSET_IDS:
                return vault_swap.destination == tron_account(destination)
            return vault_swap.destination == _evm_address_bytes(destination)
        try:
            memo = memo.decode()
        except UnicodeDecodeError:
            return False
    named = swap_memo_destination(memo)
    if named is None:
        return False
    if destination.lower().startswith("0x"):
        return named.lower() == destination.lower()
    return named == strip_cashaddr_prefix(destination)


def _evm_address_bytes(destination: str) -> bytes | None:
    """``destination`` as the 20 bytes of an EVM address, or None if it is not one."""
    if not (destination.lower().startswith("0x") and len(destination) == 42):
        return None
    try:
        return bytes.fromhex(destination[2:])
    except ValueError:
        return None


@dataclasses.dataclass(frozen=True)
class TxOutput:
    """One output of a Bitcoin transaction.

    ``address`` is ``None`` for an OP_RETURN (data) output, in which case
    ``op_return_data`` holds the raw bytes.
    """

    address: str | None
    value: int
    op_return_data: bytes | None = None


@dataclasses.dataclass(frozen=True)
class SwapPlan:
    """What we intend the transaction to do, derived from a THORChain quote."""

    inbound_address: str
    amount: int
    memo: str | bytes  # text on THORChain/Maya; binary for a Chainflip vault swap
    expiry: int
    destination: str = ""  # our payout address; must appear in the memo when set


def verify_btc_swap(
    outputs: list[TxOutput],
    fee: int,
    plan: SwapPlan,
    owned_addresses: set[str],
    now: int,
    *,
    max_fee: int,
    memo_max_bytes: int = OP_RETURN_MAX_BYTES,
) -> list[str]:
    """Return reasons the tx does not match ``plan``; empty means safe.

    ``now`` and ``plan.expiry`` are unix timestamps. ``fee`` and ``max_fee`` are
    in satoshis. ``memo_max_bytes`` is what the source chain can carry: an
    OP_RETURN's 80 bytes by default, more for ADA's metadata memo.
    """
    problems: list[str] = []

    if now >= plan.expiry:
        problems.append(f"quote expired (now {now} >= expiry {plan.expiry})")

    # Exactly one output to the vault, for the exact amount.
    vault_outs = [o for o in outputs if o.address == plan.inbound_address]
    if len(vault_outs) != 1:
        problems.append(
            f"expected exactly one output to vault {plan.inbound_address}, "
            f"found {len(vault_outs)}"
        )
    elif vault_outs[0].value != plan.amount:
        problems.append(
            f"vault output amount {vault_outs[0].value} != intended {plan.amount}"
        )

    # Exactly one OP_RETURN, decoding to exactly the quoted memo.
    op_returns = [o for o in outputs if o.op_return_data is not None]
    if len(op_returns) != 1:
        problems.append(
            f"expected exactly one OP_RETURN output, found {len(op_returns)}"
        )
    else:
        data = op_returns[0].op_return_data
        assert data is not None  # narrowed by the op_return_data filter above
        if len(data) > memo_max_bytes:
            problems.append(
                f"memo is {len(data)} bytes, exceeds the memo limit of {memo_max_bytes}"
            )
        if isinstance(plan.memo, bytes):
            # A binary payload is compared verbatim: decoding it as text would
            # both fail and destroy the very bytes being checked.
            if data != plan.memo:
                problems.append(
                    f"OP_RETURN memo {data.hex()} != intended memo {plan.memo.hex()}"
                )
        else:
            try:
                decoded = data.decode("utf-8")
            except UnicodeDecodeError:
                problems.append("OP_RETURN memo is not valid UTF-8")
            else:
                if decoded != plan.memo:
                    problems.append(
                        f"OP_RETURN memo {decoded!r} != quoted memo {plan.memo!r}"
                    )

    # Every non-vault, non-OP_RETURN output (i.e. change) must return to us.
    for o in outputs:
        if o.op_return_data is not None or o.address == plan.inbound_address:
            continue
        if o.address not in owned_addresses:
            problems.append(f"change output to non-owned address {o.address}")

    # The quoted memo must actually pay our own destination.
    if not memo_pays_destination(plan.destination, plan.memo):
        problems.append(
            f"quoted memo {plan.memo!r} does not pay destination {plan.destination}"
        )

    if fee < 0:
        problems.append(f"negative fee {fee}")
    elif fee > max_fee:
        problems.append(f"fee {fee} exceeds max_fee {max_fee}")

    return problems


@dataclasses.dataclass(frozen=True)
class SendPlan:
    """What we intend a plain BTC send transaction to do.

    Unlike a swap there is no THORChain vault, no memo and no quote/expiry: just
    pay ``amount`` sats to ``recipient`` and return any change to ourselves.
    """

    recipient: str
    amount: int  # sats to the recipient


def verify_btc_send(
    outputs: list[TxOutput],
    fee: int,
    plan: SendPlan,
    owned_addresses: set[str],
    *,
    max_fee: int,
) -> list[str]:
    """Return reasons a plain send tx does not match ``plan``; empty means safe.

    A send pays exactly ``plan.amount`` sats to ``plan.recipient`` and returns
    any change to an owned address. It carries no swap memo, so an OP_RETURN
    output here is unexpected and blocks (it would burn value and signals a
    misconstructed tx). ``fee`` and ``max_fee`` are in satoshis.
    """
    problems: list[str] = []

    # Exactly one output to the recipient, for the exact amount.
    recipient_outs = [o for o in outputs if o.address == plan.recipient]
    if len(recipient_outs) != 1:
        problems.append(
            f"expected exactly one output to recipient {plan.recipient}, "
            f"found {len(recipient_outs)}"
        )
    elif recipient_outs[0].value != plan.amount:
        problems.append(
            f"recipient output amount {recipient_outs[0].value} != "
            f"intended {plan.amount}"
        )

    # A plain send must not carry data outputs.
    if any(o.op_return_data is not None for o in outputs):
        problems.append("plain send must not carry an OP_RETURN output")

    # Every non-recipient, non-data output (i.e. change) must return to us.
    for o in outputs:
        if o.op_return_data is not None or o.address == plan.recipient:
            continue
        if o.address not in owned_addresses:
            problems.append(f"change output to non-owned address {o.address}")

    if fee < 0:
        problems.append(f"negative fee {fee}")
    elif fee > max_fee:
        problems.append(f"fee {fee} exceeds max_fee {max_fee}")

    return problems


@dataclasses.dataclass(frozen=True)
class TronSwapPlan:
    """What we intend a TRON deposit transaction to do (swap or LP).

    ``amount_sun`` is the native TRX amount (1 TRX = 1e6 sun) sent to the vault;
    ``memo`` is carried in the transaction's ``data`` field. A swap sets
    ``destination`` (which must appear in the memo); an LP deposit leaves it
    blank.
    """

    inbound_address: str  # base58 vault address
    amount_sun: int
    memo: str
    expiry: int
    destination: str = ""


def verify_tron_swap(
    *,
    contract_type: str,
    to_address: str,
    amount_sun: int,
    memo: str,
    plan: TronSwapPlan,
    now: int,
) -> list[str]:
    """Return reasons a TRON deposit tx does not match ``plan``; empty means safe.

    A TRON swap/LP deposit is a single ``TransferContract`` paying ``amount_sun``
    to the vault with ``memo`` in the tx data. A wrong vault, amount or memo
    means irreversible loss. ``memo`` is the already-decoded UTF-8 string. There
    is no fee output to check (TRON charges bandwidth/energy separately).
    """
    problems: list[str] = []

    if now >= plan.expiry:
        problems.append(f"quote expired (now {now} >= expiry {plan.expiry})")
    if contract_type != "TransferContract":
        problems.append(f"contract type {contract_type!r} != 'TransferContract'")
    if to_address != plan.inbound_address:
        problems.append(f"tx pays {to_address} != vault {plan.inbound_address}")
    if amount_sun != plan.amount_sun:
        problems.append(f"tx amount {amount_sun} sun != intended {plan.amount_sun}")
    if memo != plan.memo:
        problems.append(f"tx memo {memo!r} != intended {plan.memo!r}")
    if not memo_pays_destination(plan.destination, plan.memo):
        problems.append(
            f"quoted memo {plan.memo!r} does not pay destination {plan.destination}"
        )

    return problems


@dataclasses.dataclass(frozen=True)
class TronTokenSwapPlan:
    """What we intend a TRON TRC-20 (e.g. USDT-TRON) deposit to do.

    TRON has no THORChain router, so the deposit is a plain ``transfer(vault,
    amount)`` on the token contract with the swap ``memo`` in the tx data field.
    ``token`` is the TRC-20 contract the ``TriggerSmartContract`` must target;
    ``inbound_address`` is the vault the transfer must pay; ``amount`` is in the
    token's native units.
    """

    inbound_address: str  # base58 vault (the transfer recipient)
    token: str  # base58 TRC-20 contract (the TriggerSmartContract target)
    amount: int  # token native units transferred to the vault
    memo: str
    expiry: int
    destination: str = ""


def verify_tron_token_swap(
    *,
    contract_type: str,
    trigger_to: str,
    recipient: str,
    transfer_amount: int,
    trx_value: int,
    memo: str,
    plan: TronTokenSwapPlan,
    now: int,
) -> list[str]:
    """Return reasons a TRON TRC-20 deposit does not match ``plan``; empty is safe.

    Binds every field that can cause irreversible loss: the trigger must target
    the intended token contract, the decoded ``transfer`` must pay the vault the
    intended amount, no native TRX may ride along, and the memo (carried in the
    tx data) must match the quote and pay the destination. ``recipient``,
    ``transfer_amount`` and ``memo`` are the already-decoded values.
    """
    problems: list[str] = []

    if now >= plan.expiry:
        problems.append(f"quote expired (now {now} >= expiry {plan.expiry})")
    if contract_type != "TriggerSmartContract":
        problems.append(f"contract type {contract_type!r} != 'TriggerSmartContract'")
    if trigger_to != plan.token:
        problems.append(f"tx triggers {trigger_to} != token contract {plan.token}")
    if recipient != plan.inbound_address:
        problems.append(f"transfer pays {recipient} != vault {plan.inbound_address}")
    if transfer_amount != plan.amount:
        problems.append(f"transfer amount {transfer_amount} != intended {plan.amount}")
    if trx_value != 0:
        problems.append(f"token deposit must not send TRX value (got {trx_value} sun)")
    if memo != plan.memo:
        problems.append(f"tx memo {memo!r} != intended {plan.memo!r}")
    if not memo_pays_destination(plan.destination, plan.memo):
        problems.append(
            f"quoted memo {plan.memo!r} does not pay destination {plan.destination}"
        )

    return problems


@dataclasses.dataclass(frozen=True)
class EthSwapPlan:
    """What we intend an ETH deposit transaction to do (from a THORChain quote)."""

    inbound_address: str
    amount_wei: int
    memo: str
    expiry: int
    chain_id: int = 1
    destination: str = ""  # our payout address; must appear in the memo when set


def verify_eth_swap(
    *,
    to: str,
    value: int,
    data: str,
    chain_id: int,
    gas: int,
    max_fee_per_gas: int,
    plan: EthSwapPlan,
    now: int,
    max_fee_wei: int,
) -> list[str]:
    """Return reasons the ETH deposit tx does not match ``plan``; empty means safe.

    Native ETH deposits send ``value`` wei to the vault with the memo as hex
    calldata. A wrong vault, amount, or memo means irreversible loss.
    """
    problems: list[str] = []

    if now >= plan.expiry:
        problems.append(f"quote expired (now {now} >= expiry {plan.expiry})")
    if (to or "").lower() != plan.inbound_address.lower():
        problems.append(f"tx 'to' {to} != vault {plan.inbound_address}")
    if value != plan.amount_wei:
        problems.append(f"tx value {value} wei != intended {plan.amount_wei}")
    expected_data = "0x" + plan.memo.encode().hex()
    if (data or "").lower() != expected_data.lower():
        problems.append(f"calldata {data!r} != memo-encoded {expected_data!r}")
    if chain_id != plan.chain_id:
        problems.append(f"chainId {chain_id} != {plan.chain_id}")
    if not memo_pays_destination(plan.destination, plan.memo):
        problems.append(
            f"quoted memo {plan.memo!r} does not pay destination {plan.destination}"
        )
    total_fee = gas * max_fee_per_gas
    if total_fee > max_fee_wei:
        problems.append(f"max fee {total_fee} wei exceeds limit {max_fee_wei}")

    return problems


# --- plain external sends (no swap: no vault, no memo, no router) -------------
#
# A send pays an arbitrary recipient the exact amount and carries NO memo/router/
# extra calldata. An unexpected memo or data field signals a misconstructed tx
# (e.g. a swap builder used by mistake) and MUST block — hence these gates assert
# emptiness as strictly as the swap gates assert the memo.


@dataclasses.dataclass(frozen=True)
class EthSendPlan:
    """What we intend a plain native-ETH send to do."""

    recipient: str
    amount_wei: int
    chain_id: int = 1


def verify_eth_send(
    *,
    to: str,
    value: int,
    data: str,
    chain_id: int,
    gas: int,
    max_fee_per_gas: int,
    plan: EthSendPlan,
    max_fee_wei: int,
) -> list[str]:
    """Return reasons a native-ETH send does not match ``plan``; empty means safe."""
    problems: list[str] = []

    if (to or "").lower() != plan.recipient.lower():
        problems.append(f"tx 'to' {to} != recipient {plan.recipient}")
    if value != plan.amount_wei:
        problems.append(f"tx value {value} wei != intended {plan.amount_wei}")
    if (data or "0x") not in ("0x", ""):
        problems.append(f"plain ETH send must carry no calldata, got {data!r}")
    if chain_id != plan.chain_id:
        problems.append(f"chainId {chain_id} != {plan.chain_id}")
    total_fee = gas * max_fee_per_gas
    if total_fee > max_fee_wei:
        problems.append(f"max fee {total_fee} wei exceeds limit {max_fee_wei}")

    return problems


@dataclasses.dataclass(frozen=True)
class EthTokenSendPlan:
    """What we intend a plain ERC-20 send to do: transfer(recipient, amount)."""

    token: str  # the ERC-20 contract the tx must target
    recipient: str  # the decoded transfer recipient
    amount: int  # token native units
    chain_id: int = 1


def verify_eth_token_send(
    *,
    to: str,
    value: int,
    chain_id: int,
    recipient: str,
    transfer_amount: int,
    gas: int,
    max_fee_per_gas: int,
    plan: EthTokenSendPlan,
    max_fee_wei: int,
) -> list[str]:
    """Return reasons an ERC-20 send does not match ``plan``; empty means safe.

    ``recipient``/``transfer_amount`` are the already-decoded ``transfer`` args
    (a routerless, approveless plain token transfer). A wrong token target,
    recipient or amount means irreversible loss.
    """
    problems: list[str] = []

    if (to or "").lower() != plan.token.lower():
        problems.append(f"tx 'to' {to} != token contract {plan.token}")
    if value != 0:
        problems.append(f"token send must not send ETH value (got {value})")
    if (recipient or "").lower() != plan.recipient.lower():
        problems.append(f"transfer pays {recipient} != recipient {plan.recipient}")
    if transfer_amount != plan.amount:
        problems.append(f"transfer amount {transfer_amount} != intended {plan.amount}")
    if chain_id != plan.chain_id:
        problems.append(f"chainId {chain_id} != {plan.chain_id}")
    total_fee = gas * max_fee_per_gas
    if total_fee > max_fee_wei:
        problems.append(f"max fee {total_fee} wei exceeds limit {max_fee_wei}")

    return problems


@dataclasses.dataclass(frozen=True)
class TronSendPlan:
    """What we intend a plain native-TRX send to do."""

    recipient: str  # base58
    amount_sun: int


def verify_tron_send(
    *,
    contract_type: str,
    to_address: str,
    amount_sun: int,
    memo: str,
    plan: TronSendPlan,
) -> list[str]:
    """Return reasons a native-TRX send does not match ``plan``; empty means safe."""
    problems: list[str] = []

    if contract_type != "TransferContract":
        problems.append(f"contract type {contract_type!r} != 'TransferContract'")
    if to_address != plan.recipient:
        problems.append(f"tx pays {to_address} != recipient {plan.recipient}")
    if amount_sun != plan.amount_sun:
        problems.append(f"tx amount {amount_sun} sun != intended {plan.amount_sun}")
    if memo:
        problems.append(f"plain send must carry no memo, got {memo!r}")

    return problems


@dataclasses.dataclass(frozen=True)
class TronTokenSendPlan:
    """What we intend a plain TRC-20 send to do: transfer(recipient, amount)."""

    token: str  # base58 TRC-20 contract (the TriggerSmartContract target)
    recipient: str  # base58 transfer recipient
    amount: int  # token native units


def verify_tron_token_send(
    *,
    contract_type: str,
    trigger_to: str,
    recipient: str,
    transfer_amount: int,
    trx_value: int,
    memo: str,
    plan: TronTokenSendPlan,
) -> list[str]:
    """Return reasons a TRC-20 send does not match ``plan``; empty means safe."""
    problems: list[str] = []

    if contract_type != "TriggerSmartContract":
        problems.append(f"contract type {contract_type!r} != 'TriggerSmartContract'")
    if trigger_to != plan.token:
        problems.append(f"tx triggers {trigger_to} != token contract {plan.token}")
    if recipient != plan.recipient:
        problems.append(f"transfer pays {recipient} != recipient {plan.recipient}")
    if transfer_amount != plan.amount:
        problems.append(f"transfer amount {transfer_amount} != intended {plan.amount}")
    if trx_value != 0:
        problems.append(f"token send must not send TRX value (got {trx_value} sun)")
    if memo:
        problems.append(f"plain send must carry no memo, got {memo!r}")

    return problems


@dataclasses.dataclass(frozen=True)
class CosmosSendPlan:
    """What we intend a plain native send (CACAO/RUNE) to do (MsgSend, no memo)."""

    from_addr: str
    recipient: str
    denom: str
    amount: str  # native base units (CACAO 1e10 / RUNE 1e8), as the on-chain string


def verify_cosmos_send(*, decoded: dict, plan: CosmosSendPlan) -> list[str]:
    """Return reasons a decoded MsgSend body does not match ``plan``; empty is safe.

    ``decoded`` is :func:`swapsack.chains.cosmos_tx.decode_msg_send_body`
    output — i.e. what was *actually serialized*, so a build bug that bound the
    wrong recipient/amount is caught before signing.
    """
    problems: list[str] = []

    if decoded.get("type_url") != "/cosmos.bank.v1beta1.MsgSend":
        problems.append(f"message type {decoded.get('type_url')!r} != MsgSend")
    if decoded.get("from_addr") != plan.from_addr:
        problems.append(f"tx sends from {decoded.get('from_addr')} != {plan.from_addr}")
    if decoded.get("to_addr") != plan.recipient:
        problems.append(
            f"tx pays {decoded.get('to_addr')} != recipient {plan.recipient}"
        )
    if decoded.get("denom") != plan.denom:
        problems.append(f"tx denom {decoded.get('denom')!r} != {plan.denom!r}")
    if decoded.get("amount") != plan.amount:
        problems.append(f"tx amount {decoded.get('amount')} != intended {plan.amount}")
    if decoded.get("memo"):
        problems.append(f"plain send must carry no memo, got {decoded.get('memo')!r}")

    return problems


@dataclasses.dataclass(frozen=True)
class CosmosDepositPlan:
    """What we intend a native ``MsgDeposit`` (swap from CACAO/RUNE) to do.

    A native swap has no inbound vault — the memo drives it — so the gate binds
    the deposited coin/amount, the memo, our own signer, and that the memo pays
    the intended destination.
    """

    asset: str  # "MAYA.CACAO" / "THOR.RUNE"
    amount: str  # native base units, as the on-chain string
    memo: str
    destination: str
    signer: bytes  # our 20-byte account (must match the address we derived)
    expiry: int


def verify_cosmos_deposit(
    *, decoded: dict, plan: CosmosDepositPlan, now: int
) -> list[str]:
    """Return reasons a decoded MsgDeposit body does not match ``plan``; empty is ok."""
    problems: list[str] = []

    if now >= plan.expiry:
        problems.append(f"quote expired (now {now} >= expiry {plan.expiry})")
    if decoded.get("type_url") != "/types.MsgDeposit":
        problems.append(f"message type {decoded.get('type_url')!r} != MsgDeposit")
    if decoded.get("coins") != [(plan.asset, plan.amount)]:
        problems.append(
            f"tx deposits {decoded.get('coins')} != intended "
            f"[({plan.asset!r}, {plan.amount!r})]"
        )
    if decoded.get("memo") != plan.memo:
        problems.append(f"tx memo {decoded.get('memo')!r} != quoted {plan.memo!r}")
    if decoded.get("signer") != plan.signer:
        problems.append("tx signer != our derived account")
    if not memo_pays_destination(plan.destination, plan.memo):
        problems.append(
            f"quoted memo {plan.memo!r} does not pay destination {plan.destination}"
        )

    return problems


# CoW submits orders with the zero appData hash ("no metadata"); anything else
# in the order we are about to sign was injected by someone.
COW_ZERO_APP_DATA = "0x" + "00" * 32
# Refuse orders valid further out than this: an open order is a standing
# instruction at today's price, so a long validity is risk, not convenience.
COW_MAX_ORDER_VALIDITY = 7200


@dataclasses.dataclass(frozen=True)
class CowOrderPlan:
    """What we intend a CoW order to do, from sources independent of the API.

    ``sell_token``/``buy_token`` come from the wallet's own asset table (never
    the quote response), ``receiver`` is the destination the user resolved, and
    ``sell_amount`` is the user's requested amount in the token's native units
    — so a quote response lying about any of them is caught here, before the
    EIP-712 signature authorizes it. ``min_buy_amount`` is the tolerance floor
    recomputed by the caller; ``expiry`` is the quote's expiration (checked
    again right before submission, like every other plan's expiry).
    """

    sell_token: str
    buy_token: str
    receiver: str
    sell_amount: int  # native sell-token units, fee included
    min_buy_amount: int  # native buy-token units the order must enforce
    expiry: int
    max_validity: int = COW_MAX_ORDER_VALIDITY


def verify_cow_order(*, order: dict, plan: CowOrderPlan, now: int) -> list[str]:
    """Return reasons the order-to-be-signed does not match ``plan``; empty is ok.

    The signed order IS the authorization — a solver can settle exactly what
    these fields say, nothing else — so every field is bound. Addresses compare
    case-insensitively (EIP-55 casing is display-only); amounts arrive as the
    API's uint256 strings and are compared as ints.
    """
    problems: list[str] = []

    def addr_eq(a: object, b: str) -> bool:
        return isinstance(a, str) and a.lower() == b.lower()

    if not addr_eq(order.get("sellToken"), plan.sell_token):
        problems.append(
            f"order sell token {order.get('sellToken')} != {plan.sell_token}"
        )
    if not addr_eq(order.get("buyToken"), plan.buy_token):
        problems.append(f"order buy token {order.get('buyToken')} != {plan.buy_token}")
    receiver = order.get("receiver")
    if not addr_eq(receiver, plan.receiver):
        problems.append(f"order receiver {receiver} != destination {plan.receiver}")
    if isinstance(receiver, str) and set(receiver.lower().removeprefix("0x")) <= {"0"}:
        # On-chain, a zero receiver means "pay the order owner"; this wallet
        # always sets an explicit receiver, so a zero is a build bug.
        problems.append("order receiver is the zero address")
    if int(order.get("sellAmount", -1)) != plan.sell_amount:
        problems.append(
            f"order sell amount {order.get('sellAmount')} != requested "
            f"{plan.sell_amount}"
        )
    if int(order.get("buyAmount", -1)) < plan.min_buy_amount:
        problems.append(
            f"order buy amount {order.get('buyAmount')} is below the tolerance "
            f"floor {plan.min_buy_amount}"
        )
    if int(order.get("feeAmount", -1)) != 0:
        problems.append(
            f"order fee amount {order.get('feeAmount')} != 0 (the fee must be "
            f"folded into the sell amount)"
        )
    if order.get("kind") != "sell":
        problems.append(f"order kind {order.get('kind')!r} != 'sell'")
    if order.get("partiallyFillable") is not False:
        problems.append("order must not be partially fillable (fill-or-kill)")
    for side in ("sellTokenBalance", "buyTokenBalance"):
        if order.get(side) != "erc20":
            problems.append(f"order {side} balance {order.get(side)!r} != 'erc20'")
    app_data = order.get("appData")
    if not isinstance(app_data, str) or app_data.lower() != COW_ZERO_APP_DATA:
        problems.append(f"order appData {app_data!r} != the zero hash")
    valid_to = int(order.get("validTo", 0))
    if valid_to <= now:
        problems.append(f"order validTo {valid_to} already passed (now {now})")
    elif valid_to > now + plan.max_validity:
        problems.append(
            f"order validTo {valid_to} is more than {plan.max_validity}s away"
        )

    return problems


# --- Chainflip vault swaps --------------------------------------------------
#
# A vault swap needs no broker and no deposit channel: the swap's parameters
# ride in the transaction's own OP_RETURN, and the destination is ours to
# encode rather than a broker's to register. That is what makes it gateable
# here — but only if the gate reads those bytes *itself*. Asking the node that
# produced the payload what the payload says would prove nothing; the whole
# point is to catch a node that lies. So the layout below is decoded locally,
# with no dependencies, like the rest of this module.
#
# Layout verified by differential encoding against mainnet on 2026-08-28 (vary
# one RPC parameter, see which byte moves). It is identical for every EVM and
# Tron destination — 48 bytes with a 20-byte address; Solana's 32-byte address
# makes it 60, which is why VAULT_SWAP_PAYLOAD_BYTES is checked rather than
# assumed.

VAULT_SWAP_PAYLOAD_BYTES = 48
VAULT_SWAP_VERSION = 1
_VS_ASSET_ID = 1
_VS_DEST = slice(2, 22)
_VS_RETRY = slice(22, 24)
_VS_MIN_OUTPUT = slice(24, 40)
_VS_ORACLE_SLIPPAGE = 40
_VS_DCA_CHUNKS = slice(41, 43)
_VS_DCA_INTERVAL = slice(43, 45)
_VS_BOOST_FEE = 45
_VS_BROKER_FEE = 46
_VS_AFFILIATES = 47


@dataclasses.dataclass(frozen=True)
class DecodedVaultSwap:
    """A Chainflip vault-swap payload, decoded from its bytes alone."""

    version: int
    asset_id: int
    destination: bytes
    retry_duration: int
    min_output_amount: int
    oracle_slippage: int
    dca_chunks: int
    dca_interval: int
    boost_fee: int
    broker_fee: int
    affiliates: int


def decode_vault_swap_payload(payload: bytes) -> DecodedVaultSwap | None:
    """Decode a 48-byte vault-swap payload, or None if it is not one.

    Length-only: it decodes *any* 48 bytes, this wallet's own memos included —
    an ASCII ``=:`` memo padded to 48 bytes decodes without complaint, with its
    first byte (``ord("=")`` = 61) landing in the version field. That is only a
    shape check. Callers that need to know the bytes are actually Chainflip's
    own format want :func:`is_vault_swap_payload` instead.
    """
    if len(payload) != VAULT_SWAP_PAYLOAD_BYTES:
        return None
    little = "little"
    return DecodedVaultSwap(
        version=payload[0],
        asset_id=payload[_VS_ASSET_ID],
        destination=payload[_VS_DEST],
        retry_duration=int.from_bytes(payload[_VS_RETRY], little),
        min_output_amount=int.from_bytes(payload[_VS_MIN_OUTPUT], little),
        oracle_slippage=payload[_VS_ORACLE_SLIPPAGE],
        dca_chunks=int.from_bytes(payload[_VS_DCA_CHUNKS], little),
        dca_interval=int.from_bytes(payload[_VS_DCA_INTERVAL], little),
        boost_fee=payload[_VS_BOOST_FEE],
        broker_fee=payload[_VS_BROKER_FEE],
        affiliates=payload[_VS_AFFILIATES],
    )


def vault_swap_address(decoded: DecodedVaultSwap) -> str:
    """The payload's destination, as an address on the chain it pays out on."""
    if decoded.asset_id in TRON_ASSET_IDS:
        return tron_address(decoded.destination)
    return "0x" + decoded.destination.hex()


def is_vault_swap_payload(data: bytes) -> DecodedVaultSwap | None:
    """Decode ``data`` only if it is actually shaped like Chainflip's own.

    The one check that tells a vault-swap payload apart from a same-length
    ASCII memo: the exact version byte, not merely a non-zero one. Three
    places in this codebase need to recognise a vault swap from bytes alone
    — the pre-broadcast gate, ``status``'s on-chain label, and its pre-witness
    report — and all three must agree, or the same transaction reads as
    Chainflip's in one line and not-a-swap-at-all in the next. Route every one
    of them through here rather than reimplementing the check.
    """
    decoded = decode_vault_swap_payload(data)
    if decoded is None or decoded.version != VAULT_SWAP_VERSION:
        return None
    return decoded


@dataclasses.dataclass(frozen=True)
class ChainflipVaultPlan:
    """What we intend a Chainflip vault swap to do.

    ``known_vaults`` comes from the chain's own ``cf_get_vault_addresses``: the
    deposit address is not something to trust from the encoding response, it is
    something to find in the protocol's published list.
    """

    deposit_address: str
    amount: int
    payload: bytes
    expiry: int
    destination_asset_id: int
    destination_bytes: bytes
    min_output_amount: int
    known_vaults: frozenset[str]


def verify_chainflip_vault_swap(
    outputs: list[TxOutput],
    fee: int,
    plan: ChainflipVaultPlan,
    owned_addresses: set[str],
    now: int,
    *,
    max_fee: int,
) -> list[str]:
    """Return reasons the tx is not the vault swap we intend; empty means safe.

    Two layers. The Bitcoin layer is the same one every UTXO swap goes through
    (:func:`verify_btc_swap`): one output to the deposit address for the exact
    amount, one OP_RETURN carrying exactly our payload, change only to us, a
    sane fee. The Chainflip layer then reads the payload and checks it promises
    what we asked for — our destination, our floor, and nobody skimming.
    """
    problems = verify_btc_swap(
        outputs,
        fee=fee,
        plan=SwapPlan(
            inbound_address=plan.deposit_address,
            amount=plan.amount,
            memo=plan.payload,
            expiry=plan.expiry,
            # The destination is bound below, from the payload's own bytes —
            # memo_pays_destination is a text search and cannot read this.
            destination="",
        ),
        owned_addresses=owned_addresses,
        now=now,
        max_fee=max_fee,
    )

    if plan.deposit_address not in plan.known_vaults:
        problems.append(
            f"deposit address {plan.deposit_address} is not one of the "
            f"protocol vaults published on-chain"
        )

    # The change output doubles as the refund address — it is where Chainflip
    # sends the money back when the price never clears `min_output_amount`. The
    # inherited "change only to us" loop above says nothing when there is no
    # change output, and there are two ways to reach that: a sweep, and a
    # selection that folds a sub-dust change into the fee. Both must fail here,
    # because the refusal is only free *before* the deposit confirms.
    change = [
        o
        for o in outputs
        if o.op_return_data is None and o.address != plan.deposit_address
    ]
    if not change:
        problems.append(
            "no change output: a vault swap refunds to its change address, so "
            "a transaction without one has nowhere to be refunded to"
        )
    else:
        for o in change:
            if o.value < P2WPKH.dust:
                problems.append(
                    f"change output {o.address} is {o.value} sats, under the "
                    f"{P2WPKH.dust}-sat dust limit — the refund address must "
                    f"be spendable"
                )

    decoded = decode_vault_swap_payload(plan.payload)
    if decoded is None:
        problems.append(
            f"vault swap payload is {len(plan.payload)} bytes, expected "
            f"{VAULT_SWAP_PAYLOAD_BYTES}"
        )
        return problems

    if decoded.version != VAULT_SWAP_VERSION:
        problems.append(
            f"vault swap payload version {decoded.version} != "
            f"{VAULT_SWAP_VERSION}; refusing to guess its layout"
        )
    if decoded.asset_id != plan.destination_asset_id:
        problems.append(
            f"payload pays output asset {decoded.asset_id}, intended "
            f"{plan.destination_asset_id}"
        )
    if decoded.destination != plan.destination_bytes:
        problems.append(
            f"payload pays destination {decoded.destination.hex()}, intended "
            f"{plan.destination_bytes.hex()}"
        )
    if decoded.min_output_amount < plan.min_output_amount:
        problems.append(
            f"payload min output {decoded.min_output_amount} is below our "
            f"floor {plan.min_output_amount}"
        )
    if decoded.broker_fee:
        problems.append(f"payload carries a broker fee of {decoded.broker_fee} bps")
    if decoded.boost_fee:
        problems.append(f"payload carries a boost fee of {decoded.boost_fee} bps")
    if decoded.affiliates:
        problems.append(
            f"payload carries {decoded.affiliates} affiliate fee entries; expected none"
        )
    if decoded.dca_chunks != 1:
        problems.append(
            f"payload splits the swap into {decoded.dca_chunks} DCA chunks; "
            f"one was intended"
        )
    return problems


# --- Chainflip vault swaps from an EVM source --------------------------------
#
# A Bitcoin vault swap is a *payment* carrying an OP_RETURN; an EVM one is a
# *call* into the protocol's Vault contract — xSwapNative for the chain's own
# coin, xSwapToken for an ERC-20. Both carry the same intention: where the swap
# pays out (dstChain / dstAddress / dstToken), and a SCALE-encoded
# ``cfParameters`` blob holding the refund address and the on-chain price floor.
#
# Everything below decodes those bytes *locally*, for the same reason the
# Bitcoin decoder does: the node that produced the calldata cannot be the one
# that tells us what it says. Unlike Bitcoin, the chain offers no readback at
# all — ``cf_decode_vault_swap_parameter`` answers "Decoding Vault Swap only
# supports Bitcoin and Solana" — so this decoder is the only readback there is.
#
# Selectors and the parameter layout were mapped by differential encoding
# against mainnet on 2026-09-02 (vary one RPC field, see which byte moves), and
# both selectors were confirmed against keccak of their signatures. See
# ``docs/chainflip-evm.md``.

XSWAP_NATIVE_SELECTOR = "dd687345"  # xSwapNative(uint32,bytes,uint32,bytes)
XSWAP_TOKEN_SELECTOR = (
    "04fc7da0"  # xSwapToken(uint32,bytes,uint32,address,uint256,bytes)
)

# Words in each call's ABI head, i.e. how many 32-byte slots precede the
# dynamic tail. Hard-coded rather than derived: the gate must know the exact
# shape it accepts, and a call whose head is a different size is not one of
# these two functions however plausibly it decodes.
_XSWAP_NATIVE_WORDS = 4
_XSWAP_TOKEN_WORDS = 6


def _abi_word(raw: bytes, index: int) -> int:
    """The ``index``-th 32-byte word of an ABI argument block, as an integer."""
    start = index * 32
    return int.from_bytes(raw[start : start + 32], "big")


def _abi_bytes(raw: bytes, offset: int, *, head_words: int) -> bytes | None:
    """The dynamic ``bytes`` at ``offset``, or ``None`` if it is not canonical.

    Strict on purpose. Solidity's encoder emits one canonical form, so anything
    else — an offset pointing into the head, a length running past the end,
    padding that is not zero — is hand-made calldata trying to make one
    decoder disagree with another. Refusing is free; being lenient here is the
    hole the whole gate exists to close.
    """
    if offset < head_words * 32 or offset + 32 > len(raw) or offset % 32:
        return None
    length = _abi_word(raw, offset // 32)
    end = offset + 32 + length
    if end > len(raw):
        return None
    padded = end + (-length % 32)
    if padded > len(raw) or any(raw[end:padded]):
        return None
    return raw[offset + 32 : end]


@dataclasses.dataclass(frozen=True)
class DecodedEvmVaultCall:
    """A Chainflip Vault call, decoded from its calldata alone."""

    destination_chain_id: int
    destination: bytes
    destination_asset_id: int
    # "" and 0 for xSwapNative, where the transaction's own value is the amount.
    source_token: str
    source_amount: int
    parameters: bytes


def decode_evm_vault_call(calldata: bytes) -> DecodedEvmVaultCall | None:
    """Decode an ``xSwapNative``/``xSwapToken`` call, or ``None`` if it is not one."""
    if len(calldata) < 4:
        return None
    selector = calldata[:4].hex()
    args = calldata[4:]
    if selector == XSWAP_NATIVE_SELECTOR:
        words, token_word, amount_word, params_word = _XSWAP_NATIVE_WORDS, None, None, 3
    elif selector == XSWAP_TOKEN_SELECTOR:
        words, token_word, amount_word, params_word = _XSWAP_TOKEN_WORDS, 3, 4, 5
    else:
        return None
    if len(args) < words * 32:
        return None
    destination = _abi_bytes(args, _abi_word(args, 1), head_words=words)
    parameters = _abi_bytes(args, _abi_word(args, params_word), head_words=words)
    if destination is None or parameters is None:
        return None
    token, amount = "", 0
    if token_word is not None and amount_word is not None:
        raw_token = _abi_word(args, token_word)
        if raw_token >= 1 << 160:  # a padded address with dirty high bits
            return None
        token = f"0x{raw_token:040x}"
        amount = _abi_word(args, amount_word)
    return DecodedEvmVaultCall(
        destination_chain_id=_abi_word(args, 0),
        destination=destination,
        destination_asset_id=_abi_word(args, 2),
        source_token=token,
        source_amount=amount,
        parameters=parameters,
    )


# The SCALE layout of ``cfParameters`` as the protocol encodes it for an EVM
# source with no CCM, no oracle-slippage limit and no DCA — the only shape this
# wallet asks for, and the only one it will sign. Every Option below is None in
# that shape and takes one zero byte; a Some would lengthen the blob, which the
# length check catches before any offset here is read.
EVM_VAULT_PARAMS_BYTES = 96
EVM_VAULT_PARAMS_VERSION = 1
_EVP_RETRY = slice(1, 5)
_EVP_REFUND = slice(5, 25)
_EVP_MIN_PRICE = slice(25, 57)
_EVP_CCM = 57  # Option<CcmChannelMetadata> on the refund leg
_EVP_ORACLE = 58  # Option<u8> max_oracle_price_slippage
_EVP_DCA = 59  # Option<DcaParameters>
_EVP_BOOST = 60
_EVP_BROKER = slice(61, 93)
_EVP_BROKER_FEE = slice(93, 95)
_EVP_AFFILIATES = 95


@dataclasses.dataclass(frozen=True)
class DecodedEvmVaultParameters:
    """A Chainflip EVM ``cfParameters`` blob, decoded from its bytes alone."""

    version: int
    retry_duration: int
    refund_address: bytes
    min_price: int
    ccm: int
    oracle_slippage: int
    dca: int
    boost_fee: int
    broker: bytes
    broker_fee: int
    affiliates: int


def decode_evm_vault_parameters(params: bytes) -> DecodedEvmVaultParameters | None:
    """Decode a 96-byte ``cfParameters`` blob, or ``None`` if it is not one."""
    if len(params) != EVM_VAULT_PARAMS_BYTES:
        return None
    little = "little"
    return DecodedEvmVaultParameters(
        version=params[0],
        retry_duration=int.from_bytes(params[_EVP_RETRY], little),
        refund_address=params[_EVP_REFUND],
        min_price=int.from_bytes(params[_EVP_MIN_PRICE], little),
        ccm=params[_EVP_CCM],
        oracle_slippage=params[_EVP_ORACLE],
        dca=params[_EVP_DCA],
        boost_fee=params[_EVP_BOOST],
        broker=params[_EVP_BROKER],
        broker_fee=int.from_bytes(params[_EVP_BROKER_FEE], little),
        affiliates=params[_EVP_AFFILIATES],
    )


@dataclasses.dataclass(frozen=True)
class ChainflipEvmVaultPlan:
    """What we intend a Chainflip vault swap from an EVM chain to do.

    ``known_vaults`` comes from the chain's own ``cf_get_vault_addresses``, as
    on the Bitcoin side: the contract we are about to hand money to is not
    something to take from the encoding response, it is something to find in the
    protocol's published list.

    ``source_token`` is ``""`` for a native-coin source, which also says the
    transaction must be an ``xSwapNative`` with no ``approve`` beside it.

    ``chain_id`` is the EIP-155 id of the chain Chainflip encoded *for*, not the
    one the adapter happens to sign with — the gate compares the two, so an
    adapter pointed at the wrong network is a refusal rather than a call to an
    address that is not a contract there.
    """

    vault_contract: str
    calldata: bytes
    value: int
    source_token: str
    source_amount: int
    expiry: int
    chain_id: int
    destination_chain_id: int
    destination_asset_id: int
    destination_bytes: bytes
    refund_address: str
    min_price: int
    retry_duration: int
    known_vaults: frozenset[str]
