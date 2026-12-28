"""The txid of a TRON transaction, computed from what it says.

tronpy signs the txid the node returned for the transaction it built, so a
node answering with another transaction's txid would get a signature for that
one. The txid is the SHA-256 of the protobuf-encoded ``raw_data``, encoded here
with the primitives of ``cosmos_tx``. tronpy has
``calculate_txid_from_raw_data``, but it leaves out ``data``, the field that
carries the swap memo, and needs the protobuf package.

Only what :mod:`swapsack.chains.tron` builds is known here. Anything else
raises :class:`ValueError`: a field that was skipped would make a txid that
vouches for something other than the transaction.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable

from swapsack.chains.cosmos_tx import _any, _delimited, _uint64

# Per contract type: its number in ``Transaction.Contract.ContractType``, and its
# message's fields. The encoders of numbers and of hex strings:
_Encoder = Callable[[int, object], bytes]


def _number(field: int, value: object) -> bytes:
    if not isinstance(value, int):
        raise ValueError(f"expected a number, got {value!r}")
    return _uint64(field, value)


def _hex(field: int, value: object) -> bytes:
    if not isinstance(value, str):
        raise ValueError(f"expected a hex string, got {value!r}")
    data = bytes.fromhex(value)
    return _delimited(field, data) if data else b""


_CONTRACTS: dict[str, tuple[int, dict[str, tuple[int, _Encoder]]]] = {
    "TransferContract": (
        1,
        {
            "owner_address": (1, _hex),
            "to_address": (2, _hex),
            "amount": (3, _number),
        },
    ),
    "TriggerSmartContract": (
        31,
        {
            "owner_address": (1, _hex),
            "contract_address": (2, _hex),
            "call_value": (3, _number),
            "data": (4, _hex),
            "call_token_value": (5, _number),
            "token_id": (6, _number),
        },
    ),
}


def _encode_contract(field: int, contract: object) -> bytes:
    if not isinstance(contract, dict) or contract.get("type") not in _CONTRACTS:
        raise ValueError(f"unsupported TRON contract {contract!r}")
    number, fields = _CONTRACTS[contract["type"]]
    parameter = contract["parameter"]
    message = _encode(parameter["value"], fields)
    known = {"type", "parameter", "Permission_id"}
    if unknown := contract.keys() - known:
        raise ValueError(f"unsupported TRON contract fields {sorted(unknown)}")
    return _delimited(
        field,
        _uint64(1, number)
        + _delimited(2, _any(parameter["type_url"], message))
        + _number(5, contract.get("Permission_id", 0)),
    )


def _contracts(field: int, value: object) -> bytes:
    if not isinstance(value, list):
        raise ValueError(f"expected a list of contracts, got {value!r}")
    return b"".join(_encode_contract(field, contract) for contract in value)


_RAW_FIELDS: dict[str, tuple[int, _Encoder]] = {
    "ref_block_bytes": (1, _hex),
    "ref_block_hash": (4, _hex),
    "expiration": (8, _number),
    "data": (10, _hex),
    "contract": (11, _contracts),
    "timestamp": (14, _number),
    "fee_limit": (18, _number),
}


def _encode(message: dict, fields: dict[str, tuple[int, _Encoder]]) -> bytes:
    """``message`` in field-number order, the canonical encoding."""
    if unknown := message.keys() - fields.keys():
        raise ValueError(f"unsupported TRON transaction fields {sorted(unknown)}")
    return b"".join(
        encode(number, message[name])
        for name, (number, encode) in fields.items()
        if name in message
    )


def txid_of(raw_data: dict) -> str:
    """The txid of the transaction with this ``raw_data`` (java-tron's JSON form)."""
    return hashlib.sha256(_encode(raw_data, _RAW_FIELDS)).hexdigest()
