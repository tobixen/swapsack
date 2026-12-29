"""Monero keys: derivation from the BIP39 seed, primary address, subaddresses.

Monero has no BIP32: a wallet is one ed25519 scalar, the private *spend* key,
and the private *view* key is its hash. There is no standard for getting the
spend key from BIP39 words either. This follows Trezor: SLIP-10 ed25519 at
``m/44'/128'/account'`` from the BIP39 seed, and the resulting private key
reduced mod l is the spend key. The same words and passphrase on a Trezor give
the same addresses, which is what the published vectors in
``tests/test_monero_keys.py`` pin. (Ledger's scheme differs.)

Keys and addresses only: seeing a balance needs a scan of the chain with the
view key, and spending needs ring signatures. See ``docs/monero.md``.
"""

from __future__ import annotations

import dataclasses
import hmac
import unicodedata

import base58
from bitcoinlib.mnemonic import Mnemonic
from nacl import bindings

from swapsack.evm import keccak256

HARDENED = 0x8000_0000
COIN_TYPE = 128  # SLIP-44
ED25519_L = 2**252 + 27742317777372353535851937790883648493
# Mainnet network bytes; they make the address start with 4 and 8.
PRIMARY = 18
SUBADDRESS = 42
# Characters per block of 0..8 bytes: Monero encodes 8 bytes at a time, each
# block padded to its full width, unlike Bitcoin's one big number.
_BLOCK_CHARS = (0, 2, 3, 5, 6, 7, 9, 10, 11)


def _reduce(scalar: bytes) -> bytes:
    """``scalar`` mod l, as 32 little-endian bytes (Monero's ``sc_reduce32``)."""
    return bindings.crypto_core_ed25519_scalar_reduce(scalar.ljust(64, b"\0"))


def _hash_to_scalar(data: bytes) -> bytes:
    return _reduce(keccak256(data))


def _point(scalar: bytes) -> bytes:
    return bindings.crypto_scalarmult_ed25519_base_noclamp(scalar)


def base58_encode(data: bytes) -> str:
    """Monero's base58: Bitcoin's alphabet, in blocks of fixed width."""
    blocks = (data[i : i + 8] for i in range(0, len(data), 8))
    return "".join(
        base58.b58encode_int(int.from_bytes(block, "big"), default_one=False)
        .decode()
        .rjust(_BLOCK_CHARS[len(block)], "1")
        for block in blocks
    )


@dataclasses.dataclass(frozen=True)
class MoneroKeys:
    """A Monero wallet's private keys, 32 little-endian bytes each."""

    spend_key: bytes = dataclasses.field(repr=False)
    view_key: bytes = dataclasses.field(repr=False)

    @classmethod
    def from_spend_key(cls, key: bytes) -> MoneroKeys:
        """The wallet of a spend key, which is reduced mod l first."""
        if len(key) != 32:
            raise ValueError(f"a Monero spend key is 32 bytes, not {len(key)}")
        spend_key = _reduce(key)
        if not any(spend_key):
            raise ValueError("the Monero spend key is zero")
        return cls(spend_key=spend_key, view_key=_hash_to_scalar(spend_key))

    def address(self, account: int = 0, index: int = 0) -> str:
        """The mainnet address: primary (``4…``) for (0, 0), else a subaddress (``8…``).

        ``account`` is Monero's own, inside one wallet; not the BIP44 account
        :func:`derive_keys` takes, which gives another wallet.
        """
        if not (0 <= account < 2**32 and 0 <= index < 2**32):
            raise ValueError(f"not a 32-bit subaddress index: ({account}, {index})")
        spend = _point(self.spend_key)
        if account == index == 0:
            return _encode_address(PRIMARY, spend, _point(self.view_key))
        offset = _hash_to_scalar(
            b"SubAddr\0"
            + self.view_key
            + account.to_bytes(4, "little")
            + index.to_bytes(4, "little")
        )
        sub_spend = bindings.crypto_core_ed25519_add(spend, _point(offset))
        sub_view = bindings.crypto_scalarmult_ed25519_noclamp(self.view_key, sub_spend)
        return _encode_address(SUBADDRESS, sub_spend, sub_view)


def _encode_address(network: int, spend_public: bytes, view_public: bytes) -> str:
    payload = bytes([network]) + spend_public + view_public
    return base58_encode(payload + keccak256(payload)[:4])


def _slip10(seed: bytes, path: tuple[int, ...]) -> bytes:
    """The SLIP-10 ed25519 private key at ``path``, every step hardened."""
    node = hmac.digest(b"ed25519 seed", seed, "sha512")
    for index in path:
        data = b"\0" + node[:32] + (index + HARDENED).to_bytes(4, "big")
        node = hmac.digest(node[32:], data, "sha512")
    return node[:32]


def derive_keys(mnemonic: str, passphrase: str = "", *, account: int = 0) -> MoneroKeys:
    """The Monero wallet of BIP39 words, as a Trezor derives it."""
    if not 0 <= account < HARDENED:
        raise ValueError(f"not a valid account number: {account}")
    # BIP39 wants NFKD, which bitcoinlib leaves out.
    seed = Mnemonic().to_seed(mnemonic, unicodedata.normalize("NFKD", passphrase))
    return MoneroKeys.from_spend_key(_slip10(seed, (44, COIN_TYPE, account)))
