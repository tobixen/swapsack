"""Tests for the permissive destination-address sanity check."""

import pytest

from swapsack.addresses import validate_destination_address

# Real-format mainnet example addresses per chain. Every one of these carries a
# *valid* checksum — the validator now verifies them, so a made-up-looking
# address is no longer an acceptable fixture. Where no published address was at
# hand (DASH, ZEC) the vector is a synthetic hash160 encoded with the chain's
# real version byte, which is exactly as valid as a wallet-derived one.
VALID = {
    "BTC": [
        "bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t4",
        # Taproot (BIP-350 test vector) — bech32*m*, not bech32: a witness
        # version >0 flips the checksum constant, so this is the case a
        # bech32-only verifier would wrongly reject.
        "bc1p5d7rjq7g6rdk2yhzks9smlaqtedr4dekq08ge8ztwac72sfr9rusxg3297",
        "1BvBMSEYstWetqTFn5Au4m4GFg7xJaNVN2",
        "3J98t1WpEZ73CNmQviecrnyiWrnqRhWNLy",
    ],
    "LTC": [
        "ltc1qjmxnz78nmc8nq77wuxh25n2es7rzm5c2rkk4wh",
        "LdP8Qox1VAhCzLJNqrr74YovaWYyNBUWvL",
    ],
    "DOGE": ["DH5yaieqoZN36fDVciNyRueRGvGLR3mr7L"],
    "DASH": [
        "XoRuP4dEMWNMY9ux4okvw6uZJ81axKDsgX",  # P2PKH ('X', version 0x4c)
        "7m6AYGt2Mt3h9fp1RxPofcjjfmrTFxcYko",  # P2SH ('7', version 0x10)
    ],
    "ZEC": [
        "t1VvJNmqYAPenpQanGwQzK68kutAnMCKHHW",  # transparent P2PKH ('t1', 0x1cb8)
        "t3LgmRCFBxtvfHUoudscbabPu4yshejUw9c",  # transparent P2SH ('t3', 0x1cbd)
    ],
    "BCH": [
        "bitcoincash:qpm2qsznhks23z7629mms6s4cwef74vcwvy22gdx6a",
        "qpm2qsznhks23z7629mms6s4cwef74vcwvy22gdx6a",
        "1BpEi6DfDAUFd7GtittLSdBeYJvcoaVggu",
    ],
    "ETH": ["0x9858EfFD232B4033E47d90003D41EC34EcaEda94"],
    "TRON": ["TUEZSdKsoDHQMeZwihtdoBiN46zxhGWYdH"],
    # Arbitrum is EVM — the same address space and EIP-55 rule as ETH.
    "ARB": ["0x9858EfFD232B4033E47d90003D41EC34EcaEda94"],
    # Avalanche: THORChain pools live on the *C-Chain*, which is EVM — same
    # address space and EIP-55 rule again. (X-/P-Chain addresses look nothing
    # like this; see the test below.)
    "AVAX": ["0x9858EfFD232B4033E47d90003D41EC34EcaEda94"],
    "BSC": ["0x9858EfFD232B4033E47d90003D41EC34EcaEda94"],
    # Maya native chain (Cosmos-SDK bech32), for a CACAO destination.
    "MAYA": ["maya10sy79jhw9hw9sqwdgu0k4mw4qawzl7czewzs47"],
    # THORChain native chain (Cosmos-SDK bech32), for a RUNE destination.
    "THOR": ["thor1gm00vwsfcp48enm4uv9e5dhm37jtd0ye27wrx0"],
    # Cosmos Hub (THORChain names the chain GAIA, the HRP is 'cosmos').
    # Synthetic but checksum-valid, and accepted by a live THORChain quote.
    "GAIA": ["cosmos1tjjcfptfjmzm5zl9sr3r6n4dqmvqckl9a8nz3h"],
    # XRP Ledger classic address — the XRPL genesis ("blackhole") account.
    "XRP": ["rHb9CJAWyB4rj91VRWn96DkukG4bwdtyTh"],
    # Cardano Shelley base address (header byte + payment hash + stake hash),
    # synthetic but checksum-valid; a live Maya quote built a memo for it.
    "ADA": [
        "addr1qxf4ppedwy4pylzff47uxhjxkz7fuchz3q3ewz89s80u8g05et60l9tnrg37f8"
        "9emhs5r6xxnq80tt6l0k5y0dlcqfcqtrftvm"
    ],
}


@pytest.mark.parametrize("chain", sorted(VALID))
def test_valid_addresses_accepted(chain):
    for addr in VALID[chain]:
        assert validate_destination_address(chain, addr) is None, addr


def test_empty_is_rejected():
    assert validate_destination_address("BTC", "") is not None


def test_wrong_network_rejected():
    # An ETH address is not a BTC address, and vice versa.
    assert validate_destination_address("BTC", VALID["ETH"][0]) is not None
    assert validate_destination_address("ETH", VALID["BTC"][1]) is not None
    # A DOGE address (starts D) is not LTC (starts L/M/3 or ltc1).
    assert validate_destination_address("LTC", VALID["DOGE"][0]) is not None
    # A DASH address (starts X) is not BTC, and a DOGE address is not DASH.
    assert validate_destination_address("BTC", VALID["DASH"][0]) is not None
    assert validate_destination_address("DASH", VALID["DOGE"][0]) is not None
    # A ZEC transparent address (starts t1/t3) is not BTC, and vice versa.
    assert validate_destination_address("BTC", VALID["ZEC"][0]) is not None
    assert validate_destination_address("ZEC", VALID["BTC"][1]) is not None
    # A Maya (maya1) address is not BTC, and a BTC address is not Maya.
    assert validate_destination_address("BTC", VALID["MAYA"][0]) is not None
    assert validate_destination_address("MAYA", VALID["BTC"][1]) is not None
    # A THOR (thor1) address is not a MAYA (maya1) one, and vice versa.
    assert validate_destination_address("MAYA", VALID["THOR"][0]) is not None
    assert validate_destination_address("THOR", VALID["MAYA"][0]) is not None


def test_truncated_rejected():
    assert validate_destination_address("ETH", "0xdead") is not None
    assert validate_destination_address("TRON", "Tshort") is not None


def test_unknown_chain_has_no_opinion():
    assert validate_destination_address("DOT", "1no_rule_yet") is None


# --- destination-only chains added for `--to` --------------------------------


def test_xrp_x_addresses_are_rejected():
    """An X-address is how the XRPL encodes a destination tag — and THORChain
    cannot parse one ("unable to parse address"), so accepting it here would
    quote a swap that can never be built. Classic 'r…' only."""
    assert (
        validate_destination_address(
            "XRP", "X7AcgcsBL6XDcUb289X4mJ8djcdyKaB5hJDWMArnXr61cqZ"
        )
        is not None
    )


def test_ada_byron_addresses_are_rejected():
    # Byron-era addresses are base58 over CBOR with a CRC32 — not base58check,
    # so nothing here can verify one. Shelley 'addr1…' bech32 only.
    for byron in [
        "Ae2tdPwUPEZFRbyhz3cpfC2CumGzNkFBN2L42rcUc2yjQpEkxDbkPodpMAi",
        "DdzFFzCqrhstpwKc8WMvPwwBb5oabcTW9zc5ykA37wJR1T7yUJRdE4Nk1Vjkfvod"
        "wRWnbhBhqGGKvLDgHm7HKQMhcqRhqEqbLRQLKzKQzc",
    ]:
        assert validate_destination_address("ADA", byron) is not None


def test_avalanche_x_chain_addresses_are_rejected():
    """Avalanche has three chains; only the C-Chain is EVM and only it is pooled.

    An `X-avax1…` address is a perfectly valid Avalanche address — for the
    X-Chain, which a THORChain payout can never credit. Refusing it here is the
    difference between a clear "wrong address" and an irrecoverable payout.
    """
    for x_chain in [
        "X-avax1x459sj0ssujguq723cljfty4jlae28evjzt7xz",
        "P-avax1x459sj0ssujguq723cljfty4jlae28evjzt7xz",
    ]:
        assert validate_destination_address("AVAX", x_chain) is not None


def test_a_cosmos_hub_address_is_not_a_thorchain_one():
    # All three are plain bech32; only the HRP separates them, and the HRP is
    # itself checksummed — so this has to be caught, not merely likely to be.
    assert validate_destination_address("GAIA", VALID["THOR"][0]) is not None
    assert validate_destination_address("THOR", VALID["GAIA"][0]) is not None
    assert validate_destination_address("MAYA", VALID["GAIA"][0]) is not None


# --- checksums ---------------------------------------------------------------
#
# The shape rules above catch a wrong network or a truncated paste, but not the
# single-character typo — which is the mistake an address checksum exists to
# catch, and the one that is irreversible if it reaches a vault.


def test_every_shape_rule_declares_how_it_is_checksummed():
    """A `_RULES` entry must not silently pick up a checksum strategy.

    The dispatch used to end in a bare base58check fallback, so adding a shape
    rule for a chain that carries *no* checksum (Solana addresses are bare
    ed25519 pubkeys) would have rejected every valid address on it. Each chain
    now has to say which strategy applies, or say explicitly that none does.
    """
    from swapsack.addresses import (
        _BASE58CHECK_ALPHABET,
        _EVM_CHAINS,
        _NO_CHECKSUM,
        _PLAIN_BECH32_HRP,
        _RULES,
        _SEGWIT_HRP,
    )

    covered = (
        set(_SEGWIT_HRP)
        | set(_PLAIN_BECH32_HRP)
        | set(_EVM_CHAINS)
        | set(_BASE58CHECK_ALPHABET)
        | set(_NO_CHECKSUM)
    )
    assert set(_RULES) - covered == set()


def test_a_chain_with_no_checksum_strategy_is_accepted_not_rejected():
    # The failure this guards against: a shape rule alone must mean "no
    # checksum to verify", never "verify it as base58check and reject".
    from swapsack.addresses import _checksum_problem

    solana = "9WzDXwBbmkg8ZTbNMqUxvQRAyrZzDsGYdLVL9zYtAWWM"
    assert _checksum_problem("NOSUCHCHAIN", solana) is None


def _corrupt(address: str) -> str:
    """Swap the last two differing characters.

    Same alphabet, same length, same prefix — so the shape rules still pass and
    only the checksum can tell the result apart from the real address.
    """
    chars = list(address)
    for i in range(len(chars) - 1, 0, -1):
        if chars[i] != chars[i - 1]:
            chars[i], chars[i - 1] = chars[i - 1], chars[i]
            return "".join(chars)
    raise AssertionError(f"cannot corrupt {address!r}")


@pytest.mark.parametrize("chain", sorted(VALID))
def test_a_typo_that_keeps_the_shape_is_rejected(chain):
    for addr in VALID[chain]:
        typo = _corrupt(addr)
        assert typo != addr
        assert validate_destination_address(chain, typo) is not None, typo


def test_zec_typo_is_caught_before_the_builder():
    # Regression: a one-character typo in a t1… recipient passed the regex-only
    # check and then died deep in the bespoke signer with base58's
    # `ValueError: Invalid checksum` — a traceback where the user should have
    # seen "that is not a valid address".
    problem = validate_destination_address("ZEC", _corrupt(VALID["ZEC"][0]))
    assert problem is not None and "checksum" in problem


def test_a_typo_inside_a_payment_uri_is_rejected_too():
    typo = _corrupt(VALID["BTC"][0])
    assert validate_destination_address("BTC", f"bitcoin:{typo}?amount=0.1") is not None


def test_eth_is_only_checksummed_when_the_casing_says_so():
    # EIP-55 is carried in the letter casing, so an all-lowercase (or
    # all-uppercase) address carries no checksum at all and must stay accepted —
    # rejecting those would refuse addresses THORChain itself accepts.
    addr = VALID["ETH"][0]
    assert validate_destination_address("ETH", addr.lower()) is None
    assert validate_destination_address("ETH", "0x" + addr[2:].upper()) is None
    # A mixed-case address, though, claims a checksum: honour it.
    flipped = addr.replace("Ef", "eF", 1)
    assert flipped != addr
    assert validate_destination_address("ETH", flipped) is not None


# --- BIP21-style payment URIs -----------------------------------------------
#
# Wallets and QR codes hand out `bitcoin:<address>?amount=…`, not a bare
# address, so pasting one into `send`/`--dest` must work rather than be
# rejected as malformed.


def test_parse_payment_uri_strips_the_scheme():
    from swapsack.addresses import parse_payment_uri

    address, params = parse_payment_uri("bitcoin:1A1zP1eP5QGefi2DMPTfTL5SLmv7DivfNa")
    assert address == "1A1zP1eP5QGefi2DMPTfTL5SLmv7DivfNa"
    assert params == {}


def test_parse_payment_uri_keeps_a_bare_address_untouched():
    from swapsack.addresses import parse_payment_uri

    for chain, addresses in VALID.items():
        for address in addresses:
            assert parse_payment_uri(address) == (address, {}), chain


def test_parse_payment_uri_extracts_query_parameters():
    from swapsack.addresses import parse_payment_uri

    address, params = parse_payment_uri(
        "bitcoin:bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t4"
        "?amount=0.015&label=Coffee%20Shop&message=hi"
    )
    assert address == "bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t4"
    assert params["amount"] == "0.015"
    assert params["label"] == "Coffee Shop"


def test_parse_payment_uri_accepts_the_other_chain_schemes():
    from swapsack.addresses import parse_payment_uri

    assert parse_payment_uri("litecoin:LdP8Qox1VAhCzLJNqrr74YovaWYyNBUWvL")[0] == (
        "LdP8Qox1VAhCzLJNqrr74YovaWYyNBUWvL"
    )
    assert parse_payment_uri("dash:Xwm4fpRLuvyQY4wgcbffLTMkVFAJKrxs8k")[0] == (
        "Xwm4fpRLuvyQY4wgcbffLTMkVFAJKrxs8k"
    )
    assert parse_payment_uri("zcash:t1PZ6UUwARqz7pjkFbQh3M8bQ4rr5nHkPqM")[0] == (
        "t1PZ6UUwARqz7pjkFbQh3M8bQ4rr5nHkPqM"
    )
    # EIP-681 may carry a chain id suffix: ethereum:0x…@1
    assert parse_payment_uri("ethereum:0x9858EfFD232B4033E47d90003D41EC34EcaEda94@1")[
        0
    ] == ("0x9858EfFD232B4033E47d90003D41EC34EcaEda94")


def test_parse_payment_uri_keeps_the_cashaddr_prefix():
    # 'bitcoincash:' is the canonical cashaddr prefix, not merely a URI scheme:
    # keep the address in the form the network expects, minus any query.
    from swapsack.addresses import parse_payment_uri

    address, params = parse_payment_uri(
        "bitcoincash:qpm2qsznhks23z7629mms6s4cwef74vcwvy22gdx6a?amount=1"
    )
    assert address == "bitcoincash:qpm2qsznhks23z7629mms6s4cwef74vcwvy22gdx6a"
    assert params["amount"] == "1"
    assert validate_destination_address("BCH", address) is None


def test_validate_accepts_a_payment_uri():
    # The gross-mistake guard must see through the scheme, not reject it.
    assert (
        validate_destination_address(
            "BTC", "bitcoin:1A1zP1eP5QGefi2DMPTfTL5SLmv7DivfNa"
        )
        is None
    )
    assert (
        validate_destination_address(
            "BTC", "bitcoin:bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t4?amount=0.1"
        )
        is None
    )


def test_validate_rejects_a_uri_for_the_wrong_chain():
    # Pasting a litecoin: URI into a BTC send is exactly the irreversible
    # mistake this guard exists for — the scheme names the chain, so use it.
    problem = validate_destination_address(
        "BTC", "litecoin:LdP8Qox1VAhCzLJNqrr74YovaWYyNBUWvL"
    )
    assert problem is not None and "litecoin" in problem.lower()
    # ...and the address inside a matching scheme still has to be plausible.
    assert validate_destination_address("BTC", "bitcoin:0xdeadbeef") is not None


# --- letter case and CashTokens-aware cashaddr ------------------------------
#
# bech32/bech32m (BIP-173) and cashaddr may be written all-lowercase or
# all-uppercase — the uppercase form is what BIP-21 / cashaddr QR codes carry,
# because QR alphanumeric mode has no lowercase. Mixed case is invalid in both
# specs and must stay rejected.

# Every chain whose addresses are (or may be) bech32 or cashaddr.
_ONE_CASE_CHAINS = ("BTC", "LTC", "BCH", "MAYA", "THOR", "GAIA", "ADA")


def _one_case_vectors():
    for chain in _ONE_CASE_CHAINS:
        for addr in VALID[chain]:
            # Legacy base58 is case-sensitive: upper-casing it is not the
            # same address, so it is no part of this rule.
            if addr.startswith(("1", "3", "L", "M")):
                continue
            yield chain, addr


@pytest.mark.parametrize(("chain", "addr"), list(_one_case_vectors()))
def test_an_all_uppercase_address_is_accepted(chain, addr):
    assert validate_destination_address(chain, addr.upper()) is None


def test_bip173_uppercase_vector_is_accepted():
    # Verbatim from BIP-173's valid-address list.
    vector = "BC1QW508D6QEJXTDG4Y5R3ZARVARY0C5XW7KV8F3T4"
    assert validate_destination_address("BTC", vector) is None


@pytest.mark.parametrize(("chain", "addr"), list(_one_case_vectors()))
def test_a_mixed_case_address_is_rejected(chain, addr):
    # Upper-case a single letter of the payload: the checksum is
    # case-insensitive, so only the one-case rule can catch this.
    i = max(i for i, c in enumerate(addr) if c.isalpha())
    mixed = addr[:i] + addr[i].upper() + addr[i + 1 :]
    problem = validate_destination_address(chain, mixed)
    assert problem is not None and "case" in problem, mixed


# 'bitcoincash:' is both the cashaddr prefix and a BIP-21 URI scheme, and URI
# schemes are case-insensitive (RFC 3986), so its case is not held against the
# address. The address part itself keeps the one-case rule.
@pytest.mark.parametrize("scheme", ["BitcoinCash", "BITCOINCASH", "bitcoincash"])
def test_the_cashaddr_scheme_case_is_ignored(scheme):
    from swapsack.addresses import canonical_address

    body = "qpm2qsznhks23z7629mms6s4cwef74vcwvy22gdx6a"
    plain = f"bitcoincash:{body}"
    for addr in (body, body.upper()):
        uri = f"{scheme}:{addr}?amount=1"
        assert validate_destination_address("BCH", uri) is None, uri
        assert canonical_address("BCH", uri) == plain, uri
    mixed = body[:-1] + body[-1].upper()
    problem = validate_destination_address("BCH", f"{scheme}:{mixed}")
    assert problem is not None and "case" in problem


def test_a_mixed_case_uri_scheme_is_accepted():
    from swapsack.addresses import canonical_address

    uri = "Bitcoin:bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t4?amount=0.1"
    assert validate_destination_address("BTC", uri) is None
    assert canonical_address("BTC", uri) == "bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t4"
    # ...and still names its chain.
    assert validate_destination_address("LTC", uri) is not None


# Legacy base58check LTC addresses (version 0x30) can begin with 'ltc1' in any
# casing but the all-lowercase one; only that, or 'LTC1' in an all-uppercase
# address, is bech32. These are base58 and case-sensitive, not mixed-case bech32.
LTC_LEGACY_LOOKALIKES = [
    "LTc1hFxGJbn2ynkhPKTvrzXPJyzRLCyAYF",
    "LTC1vUUK3a22Rxo5fvGLWEbZVV5xaiGg8n",
]


@pytest.mark.parametrize("addr", LTC_LEGACY_LOOKALIKES)
def test_a_legacy_ltc_address_starting_ltc1_is_not_bech32(addr):
    from swapsack.addresses import canonical_address

    assert validate_destination_address("LTC", addr) is None
    assert canonical_address("LTC", addr) == addr
    assert validate_destination_address("LTC", _corrupt(addr)) is not None


def test_a_mixed_case_bech32_hrp_is_still_rejected():
    addr = VALID["LTC"][0]  # ltc1q…
    assert validate_destination_address("LTC", "Ltc1" + addr[4:]) is not None
    assert validate_destination_address("LTC", "LTC1" + addr[4:]) is not None
    btc = "bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t4"
    assert validate_destination_address("BTC", "Bc1" + btc[3:]) is not None


def test_an_uppercase_payment_uri_is_accepted():
    # What a QR code in alphanumeric mode decodes to.
    assert (
        validate_destination_address(
            "BTC", "BITCOIN:BC1QW508D6QEJXTDG4Y5R3ZARVARY0C5XW7KV8F3T4?amount=0.1"
        )
        is None
    )
    assert (
        validate_destination_address(
            "BCH", "BITCOINCASH:QPM2QSZNHKS23Z7629MMS6S4CWEF74VCWVY22GDX6A?amount=1"
        )
        is None
    )


# CashTokens CHIP test vectors (test-vectors/cashaddr.json): a token-aware
# address ('z' = type 2, P2PKH; 'r' = type 3, P2SH) and the plain address with
# the same payload ('q' = type 0, 'p' = type 1).
TOKEN_AWARE = {
    "bitcoincash:zr6m7j9njldwwzlg9v7v53unlr4jkmx6eycnjehshe": (
        "bitcoincash:qr6m7j9njldwwzlg9v7v53unlr4jkmx6eylep8ekg2"
    ),
    "bitcoincash:zpagr634w55t4wp56ftxx53xukhqgl24ys77z7gth2": (
        "bitcoincash:qpagr634w55t4wp56ftxx53xukhqgl24yse53qxdge"
    ),
    "bitcoincash:zz7xc0vl85nck65ffrsx5wvewjznp9lflg3p4x6pp5": (
        "bitcoincash:qz7xc0vl85nck65ffrsx5wvewjznp9lflgktxc5878"
    ),
    "bitcoincash:rpawqn2h74a4t50phuza84kdp3794pq3cct3k50p0y": (
        "bitcoincash:ppawqn2h74a4t50phuza84kdp3794pq3ccvm92p8sh"
    ),
    "bitcoincash:rqv53dwyatxse2xh7nnlqhyr6ryjgfdtag38xjkhc5": (
        "bitcoincash:pqv53dwyatxse2xh7nnlqhyr6ryjgfdtagkd4vc388"
    ),
    # 32-byte (P2SH32) payload.
    "bitcoincash:rvqqqqqqqqqqqqqqqqqqqqqqzg69v7ysqqqqqqqqqqqqqqqqqqqqqn9alsp2y": (
        "bitcoincash:pvqqqqqqqqqqqqqqqqqqqqqqzg69v7ysqqqqqqqqqqqqqqqqqqqqqpkp7fqn0"
    ),
}


@pytest.mark.parametrize("addr", sorted(TOKEN_AWARE))
def test_a_cashtokens_aware_address_is_accepted(addr):
    assert validate_destination_address("BCH", addr) is None
    assert validate_destination_address("BCH", addr.split(":", 1)[1]) is None
    assert validate_destination_address("BCH", addr.upper()) is None
    # ...and its plain twin is too (the vectors double as cashaddr ones).
    assert validate_destination_address("BCH", TOKEN_AWARE[addr]) is None


@pytest.mark.parametrize("addr", sorted(TOKEN_AWARE))
def test_a_cashtokens_aware_typo_is_rejected(addr):
    assert validate_destination_address("BCH", _corrupt(addr)) is not None


# --- canonical form: what is actually paid ------------------------------------


def test_canonical_address_lowercases_an_uppercase_address():
    from swapsack.addresses import canonical_address

    for chain, addr in _one_case_vectors():
        assert canonical_address(chain, addr.upper()) == addr, addr
        assert canonical_address(chain, addr) == addr, addr


def test_canonical_address_leaves_case_sensitive_forms_alone():
    from swapsack.addresses import canonical_address

    for chain in ("BTC", "LTC", "BCH", "ETH", "TRON", "XRP", "DOGE"):
        for addr in VALID[chain]:
            assert canonical_address(chain, addr) == addr, addr


def test_canonical_address_strips_a_payment_uri():
    from swapsack.addresses import canonical_address

    assert (
        canonical_address(
            "BTC", "BITCOIN:BC1QW508D6QEJXTDG4Y5R3ZARVARY0C5XW7KV8F3T4?amount=0.1"
        )
        == "bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t4"
    )
    assert (
        canonical_address(
            "BCH", "BITCOINCASH:QPM2QSZNHKS23Z7629MMS6S4CWEF74VCWVY22GDX6A?amount=1"
        )
        == "bitcoincash:qpm2qsznhks23z7629mms6s4cwef74vcwvy22gdx6a"
    )


@pytest.mark.parametrize("addr", sorted(TOKEN_AWARE))
def test_canonical_address_pays_a_token_aware_address_in_its_plain_form(addr):
    # A swap payout carries no tokens, and the token-aware form only says the
    # receiving wallet understands them: both encode the same locking script.
    # Paying the plain form keeps the memo in the form every node and
    # THORChain/Maya parse.
    from swapsack.addresses import canonical_address

    plain = TOKEN_AWARE[addr]
    assert canonical_address("BCH", addr) == plain
    assert canonical_address("BCH", addr.upper()) == plain
    assert canonical_address("BCH", addr.split(":", 1)[1]) == plain.split(":", 1)[1]
