"""Monero keys and addresses, against vectors made by other software."""

from __future__ import annotations

import pytest

pytest.importorskip("bitcoinlib")

from swapsack.chains.monero_keys import (  # noqa: E402
    ED25519_L,
    MoneroKeys,
    base58_encode,
    derive_keys,
)

# Trezor's own device tests: tests/device_tests/monero/test_getaddress.py in
# https://github.com/trezor/trezor-firmware, for its MNEMONIC12. No passphrase.
TREZOR_MNEMONIC = (
    "alcohol woman abuse must during monitor noble actual mixed trade anger aisle"
)
TREZOR_ADDRESSES = {
    0: (
        "4Ahp23WfMrMFK3wYL2hLWQFGt87ZTeRkufS6JoQZu6MEFDok"
        "AQeGWmu9MA3GFq1yVLSJQbKJqVAn9F9DLYGpRzRAEXqAXKM"
    ),
    1: (
        "44iAazhoAkv5a5RqLNVyh82a1n3ceNggmN4Ho7bUBJ14WkEV"
        "R8uFTe9f7v5rNnJ2kEbVXxfXiRzsD5Jtc6NvBi4D6WNHPie"
    ),
    2: (
        "47ejhmbZ4wHUhXaqA4b7PN667oPMkokf4ZkNdWrMSPy9TNaL"
        "Vr7vLqVUQHh2MnmaAEiyrvLsX8xUf99q3j1iAeMV8YvSFcH"
    ),
}

# The `monero` package on PyPI (1.1.1), generated offline and never imported
# here, for the spend key 1.
ONE = MoneroKeys.from_spend_key((1).to_bytes(32, "little"))
ONE_VIEW_KEY = "06c0f15cce848179f575821411bac9878ec4f8e5bc173827ba75cb10a63a9605"
ONE_ADDRESSES = {
    (0, 0): (
        "44yQXfkWZNmJ8QgRfFWTzmJ8QgRfFWTzmJ8QgRfFWTzmJ9Hs"
        "kYAEKgjVy4kd3K4MaxERLtGa7FFrVNLF3jYWyjHCFA3tNHB"
    ),
    (0, 1): (
        "83hiZbSjZ6zZT7UKafjSAje7anx3A5Vid8mcs2Dfi3Bviy3R"
        "SvSoEu1aS6V4bnnyytTocWnaCqgM1aapt8dAM98Y2FyDiXM"
    ),
    (1, 0): (
        "8C5bWd37CCpdB7aA9u9bm2TSgHTa5qUnaZ4ZT5PUFbdShVNh"
        "M14VvcFJx2Q8sdxBYVVbZs2NMSK7jAgYt5dpkZm5RRABnsw"
    ),
    (2, 5): (
        "85SedwoXhM4Tv1io5zes9dc38r1mC6S9q53RcoRfUTaYTBVK"
        "EZSWbURXxXqwE9bTFB7BQe2TCNZLnCRAhDbyzk4rVNkxQw4"
    ),
}


@pytest.mark.parametrize(("account", "address"), TREZOR_ADDRESSES.items())
def test_a_seed_gives_the_address_a_trezor_shows(account, address):
    assert derive_keys(TREZOR_MNEMONIC, account=account).address() == address


def test_the_bip39_passphrase_changes_the_wallet():
    keys = derive_keys(TREZOR_MNEMONIC, "TREZOR")
    assert keys.address() != TREZOR_ADDRESSES[0]
    assert keys.address().startswith("4")


def test_the_passphrase_is_normalised_as_bip39_says():
    composed, decomposed = "p\u00e4ssword", "pa\u0308ssword"
    assert derive_keys(TREZOR_MNEMONIC, composed) == derive_keys(
        TREZOR_MNEMONIC, decomposed
    )


@pytest.mark.parametrize("account", [-1, 2**31])
def test_an_account_out_of_range_is_refused(account):
    with pytest.raises(ValueError, match="account"):
        derive_keys(TREZOR_MNEMONIC, account=account)


def test_the_view_key_follows_from_the_spend_key():
    assert ONE.view_key.hex() == ONE_VIEW_KEY


@pytest.mark.parametrize(("index", "address"), ONE_ADDRESSES.items())
def test_primary_address_and_subaddresses(index, address):
    assert ONE.address(*index) == address


@pytest.mark.parametrize("index", [(-1, 0), (0, -1), (2**32, 0), (0, 2**32)])
def test_a_subaddress_index_out_of_range_is_refused(index):
    with pytest.raises(ValueError, match="32-bit"):
        ONE.address(*index)


def test_the_spend_key_is_canonical():
    # The 25 words encode the key itself, so an unreduced one would restore
    # to another key than the one in use.
    key = int.from_bytes(derive_keys(TREZOR_MNEMONIC).spend_key, "little")
    assert 0 < key < ED25519_L
    five = (ED25519_L + 5).to_bytes(32, "little")
    assert MoneroKeys.from_spend_key(five).spend_key == (5).to_bytes(32, "little")


@pytest.mark.parametrize("key", [bytes(32), ED25519_L.to_bytes(32, "little"), b"\1"])
def test_an_unusable_spend_key_is_refused(key):
    with pytest.raises(ValueError, match="spend key"):
        MoneroKeys.from_spend_key(key)


def test_the_keys_stay_out_of_the_repr():
    keys = derive_keys(TREZOR_MNEMONIC)
    assert keys.spend_key.hex() not in repr(keys)
    assert repr(keys.spend_key) not in repr(keys)
    assert repr(keys.view_key) not in repr(keys)


def test_base58_blocks_have_a_fixed_width():
    # Monero encodes 8 bytes at a time, so leading zeros pad each block.
    assert base58_encode(bytes(8)) == "1" * 11
    assert base58_encode(bytes(9)) == "1" * 13
    assert base58_encode(b"\xff" * 8) == "jpXCZedGfVQ"
