"""Zcash v5 (NU5-format) transparent transaction build / sighash / sign.

bitcoinlib cannot produce Zcash signatures (see docs/zcash.md): the
transaction format carries an ``fOverwintered`` header, a version-group id,
the consensus branch id, an expiry height and shielded sections, and both the
txid and the signature hash are ZIP-244 trees of BLAKE2b-256 digests, rooted in
a personalization carrying the *consensus branch id* of the active network
upgrade. This module implements exactly the transparent-only subset the wallet
needs: v5 (ZIP-225) transactions with P2PKH inputs, P2PKH/P2SH (t1/t3) outputs
and empty Sapling/Orchard bundles. The wallet only ever *spends* its own P2PKH
inputs; P2SH support is for paying t3 recipients (exchange/multisig deposit
addresses). ZIP-320 TEX addresses (``tex1…``, bech32m over a P2PKH hash —
THORChain's ZEC vault uses one, and only as a vault: ``addresses.py`` still
refuses ``tex1…`` as a send recipient) pay an ordinary P2PKH output;
ZIP-320's only extra demand, that the spend have transparent inputs only, is
the only kind of spend built here.

Correctness anchors (test_zcash.py): a real mainnet v5 transaction mined after
NU7 round-trips byte-identically through ``parse_v5``/``serialize_v5``, its
txid equals the ZIP-244 tree hash computed here, and its embedded ECDSA
signatures verify against the ZIP-244 digest computed here — so the sighash
matches what real Zcash wallets sign, not merely our own reading of the spec.
The consensus branch id is never hardcoded in the adapter: it is fetched live
from lightwalletd, because a stale id after a network upgrade would make every
signature invalid (and v5 also serializes it, so the node rejects a stale one).

Why v5: NU7 dropped v4 ("transaction version 4 not supported by the network
upgrade Nu7"); v5 is still mined after NU7.
"""

from __future__ import annotations

import dataclasses
import hashlib
import struct

import base58
from coincurve import PrivateKey, PublicKey

from swapsack.bech32 import bech32m_decode, bech32m_encode

V5_HEADER = 0x80000005  # fOverwintered | version 5
V5_VERSION_GROUP = 0x26A7270A  # NU5
SIGHASH_ALL = 1
PREFIX_T1 = b"\x1c\xb8"  # transparent P2PKH ("t1…")
PREFIX_T3 = b"\x1c\xbd"  # transparent P2SH ("t3…")
TEX_HRP = "tex"  # ZIP-320 transparent-source-only P2PKH ("tex1…"), mainnet


class ZcashTxError(ValueError):
    """A transaction that cannot be parsed/built as transparent-only v5."""


# --- script / address helpers -------------------------------------------------


def _tex_hash160(address: str) -> bytes:
    """The 20-byte P2PKH hash a ZIP-320 ``tex1…`` address encodes."""
    try:
        hrp, payload = bech32m_decode(address)
    except ValueError as exc:
        raise ZcashTxError(f"not a valid TEX address: {address}: {exc}") from None
    if hrp != TEX_HRP or len(payload) != 20:
        raise ZcashTxError(f"not a valid mainnet TEX address: {address}")
    return payload


def tex_to_t1(address: str) -> str:
    """The ``t1…`` address paying the same P2PKH hash as a ``tex1…`` (ZIP-320)."""
    return base58.b58encode_check(PREFIX_T1 + _tex_hash160(address)).decode()


def t1_to_tex(address: str) -> str:
    """The ZIP-320 ``tex1…`` form of a ``t1…`` (P2PKH) address."""
    script = address_to_script(address)
    h = _p2pkh_hash160(script)
    if h is None:
        raise ZcashTxError(f"only a P2PKH (t1) address has a TEX form: {address}")
    return bech32m_encode(TEX_HRP, h)


def canonical_address(address: str) -> str:
    """``address`` as :func:`script_to_address` would decode its output back.

    A ``tex1…`` and its ``t1…`` pay the identical scriptPubKey, so a gate that
    compares the address decoded out of the serialized bytes against the
    intended one must compare against the ``t1…`` form. Everything else is
    returned unchanged.
    """
    return tex_to_t1(address) if address.startswith(TEX_HRP + "1") else address


def address_to_script(address: str) -> bytes:
    """The scriptPubKey for a ``t1…``/``tex1…`` (P2PKH) or ``t3…`` (P2SH) address.

    t1 and ZIP-320 tex1 pay to ``76 a9 14 <hash160> 88 ac``; t3
    (exchange/multisig deposit addresses) pays to ``a9 14 <hash160> 87``.
    """
    if address.startswith(TEX_HRP + "1"):
        return b"\x76\xa9\x14" + _tex_hash160(address) + b"\x88\xac"
    try:
        payload = base58.b58decode_check(address)
    except ValueError:
        raise ZcashTxError(f"not a transparent t1/t3/tex address: {address}") from None
    prefix, hash160 = payload[:2], payload[2:]
    if len(payload) != 22:
        raise ZcashTxError(f"not a transparent t1/t3 address: {address}")
    if prefix == PREFIX_T1:
        return b"\x76\xa9\x14" + hash160 + b"\x88\xac"
    if prefix == PREFIX_T3:
        return b"\xa9\x14" + hash160 + b"\x87"
    raise ZcashTxError(f"not a transparent t1/t3 address: {address}")


def _p2pkh_hash160(script: bytes) -> bytes | None:
    """The 20-byte hash of a P2PKH scriptPubKey, or None for other scripts."""
    if (
        len(script) == 25
        and script[:3] == b"\x76\xa9\x14"
        and script[23:] == b"\x88\xac"
    ):
        return script[3:23]
    return None


def _p2sh_hash160(script: bytes) -> bytes | None:
    """The 20-byte hash of a P2SH scriptPubKey, or None for other scripts."""
    if len(script) == 23 and script[:2] == b"\xa9\x14" and script[22:] == b"\x87":
        return script[2:22]
    return None


def script_to_address(script: bytes) -> str | None:
    """The ``t1…``/``t3…`` address of a P2PKH/P2SH scriptPubKey, else None."""
    h = _p2pkh_hash160(script)
    if h is not None:
        return base58.b58encode_check(PREFIX_T1 + h).decode()
    h = _p2sh_hash160(script)
    if h is not None:
        return base58.b58encode_check(PREFIX_T3 + h).decode()
    return None


# --- transaction structure ------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class TxIn:
    prev_txid: bytes  # 32 bytes, tx-serialization order (little-endian)
    vout: int
    script_sig: bytes = b""
    sequence: int = 0xFFFFFFFF


@dataclasses.dataclass(frozen=True)
class TxOut:
    value: int  # zatoshis
    script: bytes


@dataclasses.dataclass(frozen=True)
class TxV5:
    inputs: tuple[TxIn, ...]
    outputs: tuple[TxOut, ...]
    branch_id: int  # consensus branch id; serialized AND committed by ZIP-244
    lock_time: int = 0
    expiry_height: int = 0


def _varint(n: int) -> bytes:
    if n < 0xFD:
        return bytes([n])
    if n <= 0xFFFF:
        return b"\xfd" + struct.pack("<H", n)
    raise ZcashTxError(f"varint {n} out of the transparent-tx range")


def _take(b: bytes, i: int, n: int) -> tuple[bytes, int]:
    """``n`` bytes at ``i``, or a ZcashTxError if the tx ends first."""
    if i + n > len(b):
        raise ZcashTxError("truncated tx")
    return b[i : i + n], i + n


def _read_varint(b: bytes, i: int) -> tuple[int, int]:
    (v,), i = _take(b, i, 1)
    if v < 0xFD:
        return v, i
    if v == 0xFD:
        raw, i = _take(b, i, 2)
        return int.from_bytes(raw, "little"), i
    raise ZcashTxError("varint too large for a transparent tx")


def _ser_inputs(inputs: tuple[TxIn, ...]) -> bytes:
    return _varint(len(inputs)) + b"".join(
        i.prev_txid
        + struct.pack("<I", i.vout)
        + _varint(len(i.script_sig))
        + i.script_sig
        + struct.pack("<I", i.sequence)
        for i in inputs
    )


def _ser_outputs(outputs: tuple[TxOut, ...]) -> bytes:
    return b"".join(
        struct.pack("<Q", o.value) + _varint(len(o.script)) + o.script for o in outputs
    )


def serialize_v5(tx: TxV5) -> bytes:
    """Serialize a transparent-only v5 transaction (ZIP-225, no shielded bundles)."""
    return (
        struct.pack(
            "<IIIII",
            V5_HEADER,
            V5_VERSION_GROUP,
            tx.branch_id,
            tx.lock_time,
            tx.expiry_height,
        )
        + _ser_inputs(tx.inputs)
        + _varint(len(tx.outputs))
        + _ser_outputs(tx.outputs)
        + b"\x00\x00\x00"  # nSpendsSapling, nOutputsSapling, nActionsOrchard
    )


def parse_v5(raw: bytes) -> TxV5:
    """Parse a transparent-only v5 transaction; reject anything shielded."""
    if len(raw) < 20:
        raise ZcashTxError("truncated tx")
    header, vgroup, branch_id, lock_time, expiry_height = struct.unpack_from(
        "<IIIII", raw
    )
    if header != V5_HEADER or vgroup != V5_VERSION_GROUP:
        raise ZcashTxError(f"not a v5/NU5 tx (header {header:#x})")
    i = 20
    n_in, i = _read_varint(raw, i)
    inputs = []
    for _ in range(n_in):
        prev_txid, i = _take(raw, i, 32)
        vout, i = _take(raw, i, 4)
        slen, i = _read_varint(raw, i)
        script_sig, i = _take(raw, i, slen)
        sequence, i = _take(raw, i, 4)
        inputs.append(
            TxIn(
                prev_txid,
                int.from_bytes(vout, "little"),
                script_sig,
                int.from_bytes(sequence, "little"),
            )
        )
    n_out, i = _read_varint(raw, i)
    outputs = []
    for _ in range(n_out):
        value, i = _take(raw, i, 8)
        slen, i = _read_varint(raw, i)
        script, i = _take(raw, i, slen)
        outputs.append(TxOut(int.from_bytes(value, "little"), script))
    _take(raw, i, 3)  # the three empty-bundle counts must at least be there
    if raw[i:] != b"\x00\x00\x00":
        raise ZcashTxError("tx carries shielded components; transparent-only here")
    return TxV5(tuple(inputs), tuple(outputs), branch_id, lock_time, expiry_height)


# --- ZIP-244 txid + sighash ------------------------------------------------------


def _blake2b256(person: bytes, data: bytes) -> bytes:
    return hashlib.blake2b(data, digest_size=32, person=person).digest()


def _header_digest(tx: TxV5) -> bytes:
    return _blake2b256(
        b"ZTxIdHeadersHash",
        struct.pack(
            "<IIIII",
            V5_HEADER,
            V5_VERSION_GROUP,
            tx.branch_id,
            tx.lock_time,
            tx.expiry_height,
        ),
    )


def _prevouts_digest(tx: TxV5) -> bytes:
    return _blake2b256(
        b"ZTxIdPrevoutHash",
        b"".join(i.prev_txid + struct.pack("<I", i.vout) for i in tx.inputs),
    )


def _sequence_digest(tx: TxV5) -> bytes:
    return _blake2b256(
        b"ZTxIdSequencHash", b"".join(struct.pack("<I", i.sequence) for i in tx.inputs)
    )


def _outputs_digest(tx: TxV5) -> bytes:
    return _blake2b256(b"ZTxIdOutputsHash", _ser_outputs(tx.outputs))


def _root(tx: TxV5, transparent_digest: bytes) -> bytes:
    """The ZIP-244 root over the four bundle digests (Sapling/Orchard empty)."""
    return _blake2b256(
        b"ZcashTxHash_" + struct.pack("<I", tx.branch_id),
        _header_digest(tx)
        + transparent_digest
        + _blake2b256(b"ZTxIdSaplingHash", b"")
        + _blake2b256(b"ZTxIdOrchardHash", b""),
    )


def txid(raw: bytes) -> str:
    """The v5 txid: the ZIP-244 tree hash, displayed byte-reversed."""
    tx = parse_v5(raw)
    if not tx.inputs and not tx.outputs:
        transparent = _blake2b256(b"ZTxIdTranspaHash", b"")
    else:
        transparent = _blake2b256(
            b"ZTxIdTranspaHash",
            _prevouts_digest(tx) + _sequence_digest(tx) + _outputs_digest(tx),
        )
    return _root(tx, transparent)[::-1].hex()


def sighash_zip244(tx: TxV5, index: int, spent: list[tuple[bytes, int]]) -> bytes:
    """The SIGHASH_ALL digest for ``tx.inputs[index]`` per ZIP-244 (S.2).

    ``spent`` is every input's spent output as ``(scriptPubKey, value)``, in
    input order: unlike ZIP-243, the digest commits to ALL inputs' amounts and
    scripts. The branch id comes from ``tx`` itself (it is serialized in v5).
    """
    if len(spent) != len(tx.inputs):
        raise ZcashTxError("spent outputs and inputs must align 1:1")
    amounts = _blake2b256(
        b"ZTxTrAmountsHash", b"".join(struct.pack("<q", v) for _, v in spent)
    )
    scripts = _blake2b256(
        b"ZTxTrScriptsHash", b"".join(_varint(len(s)) + s for s, _ in spent)
    )
    inp = tx.inputs[index]
    script_code, value = spent[index]
    txin = _blake2b256(
        b"Zcash___TxInHash",
        inp.prev_txid
        + struct.pack("<I", inp.vout)
        + struct.pack("<q", value)
        + _varint(len(script_code))
        + script_code
        + struct.pack("<I", inp.sequence),
    )
    transparent = _blake2b256(
        b"ZTxIdTranspaHash",
        bytes([SIGHASH_ALL])
        + _prevouts_digest(tx)
        + amounts
        + scripts
        + _sequence_digest(tx)
        + _outputs_digest(tx)
        + txin,
    )
    return _root(tx, transparent)


def sign_transparent(
    tx: TxV5,
    spent: list[tuple[bytes, int]],  # per input: (scriptPubKey, value) being spent
    privkeys: list[bytes],
) -> TxV5:
    """Sign every input (SIGHASH_ALL) and return the tx with scriptSigs filled.

    Refuses to return anything that does not verify: each produced signature is
    checked against the digest with the corresponding public key before the
    transaction is considered signed (mirrors the bitcoinlib-path safeguard).
    """
    if not (len(tx.inputs) == len(spent) == len(privkeys)):
        raise ZcashTxError("inputs, spent outputs and keys must align 1:1")
    signed = []
    for index, (inp, (script_code, _), priv) in enumerate(
        zip(tx.inputs, spent, privkeys, strict=True)
    ):
        # The wallet only owns t1 P2PKH; a P2SH (t3) input cannot be signed with
        # this single-key <sig><pubkey> scriptSig, so reject it explicitly rather
        # than lean on script_to_address (which now also decodes P2SH outputs).
        if _p2pkh_hash160(script_code) is None:
            raise ZcashTxError(f"input {index} spends a non-P2PKH output")
        # scriptSigs are not committed to by ZIP-244, so every digest can be
        # taken over the unsigned tx.
        digest = sighash_zip244(tx, index, spent)
        key = PrivateKey(priv)
        der = key.sign(digest, hasher=None)
        pub = key.public_key.format(compressed=True)
        if not PublicKey(pub).verify(der, digest, hasher=None):
            raise ZcashTxError(f"self-check failed: input {index} signature invalid")
        sig = der + bytes([SIGHASH_ALL])
        script_sig = bytes([len(sig)]) + sig + bytes([len(pub)]) + pub
        signed.append(dataclasses.replace(inp, script_sig=script_sig))
    return dataclasses.replace(tx, inputs=tuple(signed))
