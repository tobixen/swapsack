"""Tests for the Zcash adapter (Phase 1: t-addr derivation + balance).

The derivation is money-sensitive — a wrong ``t1…`` receive address sends funds
to one the wallet cannot spend, and there is no funded-testnet path to catch
it. The golden addresses below were produced from the standard BIP39 test
mnemonic and independently cross-checked: three implementations (bitcoinlib,
eth-account+coincurve, hdwallet) agree on the compressed pubkey at
``m/44'/133'/0'/0/{0,1}``, and hdwallet independently agrees on the two-byte
base58check encoding. See docs/zcash.md.

The lightwalletd wire format (hand-rolled protobuf, like cosmos_tx) is pinned
against byte-literal golden messages assembled from the proto definitions in
zcash/librustzcash `service.proto`.
"""

import pytest

pytest.importorskip("bitcoinlib")
pytest.importorskip("grpc")

from swapsack.chains.p2pkh import p2pkh_address  # noqa: E402
from swapsack.chains.zcash import (  # noqa: E402
    ZecAdapter,
    decode_balance,
    decode_block_id_height,
    encode_address_list,
    encode_block_filter,
)

# Standard BIP39 test mnemonic -> its Zcash t-addrs at m/44'/133'/0'/0/x.
TEST_MNEMONIC = (
    "abandon abandon abandon abandon abandon abandon abandon "
    "abandon abandon abandon abandon about"
)
GOLDEN = {
    "m/44'/133'/0'/0/0": "t1XVXWCvpMgBvUaed4XDqWtgQgJSu1Ghz7F",
    "m/44'/133'/0'/0/1": "t1aQ2b1XszNVo15BguYLbQGqETBL9QZA8Jq",
}
# The pubkey behind GOLDEN[.../0/0], for the raw two-byte-prefix encoding test.
GOLDEN_PUBKEY = bytes.fromhex(
    "03db98d8f87716269ed31879aef19bdadbc869a9ea67729e36332d023b916cbcc9"
)

# The golden 0/0 address is NOT fresh on mainnet: other users of the standard
# test mnemonic really used it (two 2018-era Overwinter txs onwards) — on-chain
# history never disappears, which makes it a stable live target for the
# has-history path that keeps the gap-limit scan going. Its *balance* is not
# stable: anyone with the test mnemonic can fund or sweep it, so no live test
# may assert an amount there.


def test_derive_address_matches_golden_vectors():
    a = ZecAdapter()
    for path, address in GOLDEN.items():
        assert a.derive_address(TEST_MNEMONIC, path) == address


def test_p2pkh_encoding_handles_the_two_byte_prefix():
    assert p2pkh_address(GOLDEN_PUBKEY, b"\x1c\xb8") == GOLDEN["m/44'/133'/0'/0/0"]


def test_bip39_passphrase_changes_the_address():
    plain = ZecAdapter().derive_address(TEST_MNEMONIC)
    other = ZecAdapter(bip39_passphrase="secret").derive_address(TEST_MNEMONIC)
    assert plain != other
    assert other.startswith("t1")


# --- lightwalletd wire format (hand-rolled protobuf) -------------------------


def test_encode_address_list_single_address():
    addr = GOLDEN["m/44'/133'/0'/0/0"]
    # AddressList { repeated string addresses = 1; }
    assert encode_address_list([addr]) == b"\x0a\x23" + addr.encode()


def test_decode_balance_varint():
    # Balance { int64 valueZat = 1; } — 12345 = varint b9 60
    assert decode_balance(b"\x08\xb9\x60") == 12345


def test_decode_balance_empty_message_is_zero():
    # proto3: a zero int64 is omitted from the wire entirely.
    assert decode_balance(b"") == 0


def test_encode_block_filter_nests_the_range():
    # TransparentAddressBlockFilter { string address = 1; BlockRange range = 2; }
    # BlockRange { BlockID start = 1; BlockID end = 2; }
    # BlockID { uint64 height = 1; }
    got = encode_block_filter("t1abc", start=1, end=300)
    start_msg = b"\x08\x01"
    end_msg = b"\x08\xac\x02"  # varint(300) = ac 02
    block_range = b"\x0a\x02" + start_msg + b"\x12\x03" + end_msg
    expected = b"\x0a\x05t1abc" + b"\x12\x09" + block_range
    assert got == expected


def test_decode_block_id_height():
    # BlockID { uint64 height = 1; bytes hash = 2; } — hash is ignored.
    assert decode_block_id_height(b"\x08\xac\x02\x12\x02\xab\xcd") == 300


# --- balance / scan -----------------------------------------------------------


def test_wallet_balance_scans_and_sums(monkeypatch):
    from swapsack.chains.base import AddressInfo

    a = ZecAdapter()
    funded = a.derive_address(TEST_MNEMONIC)  # 0/0

    def fake_info(address):
        if address == funded:
            return AddressInfo(has_history=True, confirmed=250000, pending=0)
        return AddressInfo(has_history=False, confirmed=0, pending=0)

    monkeypatch.setattr(a, "address_info", fake_info)
    # wallet_balance pins one chain tip for the whole scan; without this the
    # "unit" suite reaches out to a live lightwalletd and fails wherever there
    # is no network (or the public node is down).
    monkeypatch.setattr(a, "latest_height", lambda: 3_407_167)
    report = a.wallet_balance(TEST_MNEMONIC)
    assert report.symbol == "ZEC"
    assert report.decimals == 8
    assert report.confirmed == 250000
    assert report.addresses == (funded,)


def test_broadcast_returns_computed_txid_on_success(monkeypatch):
    a = ZecAdapter()
    sent = {}

    def fake_unary(method, request):
        sent["method"], sent["request"] = method, request
        return b""  # SendResponse { errorCode: 0 } — proto3 omits zeros

    monkeypatch.setattr(a, "_unary", fake_unary)
    tx_id = a.broadcast([REAL_V5_TX.hex()])
    assert tx_id == REAL_TXID  # v5 txid = ZIP-244 tree hash
    assert sent["method"] == "SendTransaction"
    assert sent["request"].endswith(REAL_V5_TX)


def test_broadcast_raises_on_node_rejection(monkeypatch):
    from swapsack.chains.cosmos_tx import _string, _uint64

    a = ZecAdapter()
    reply = _uint64(1, 16) + _string(2, "tx-expired")  # SendResponse error
    monkeypatch.setattr(a, "_unary", lambda m, r: reply)
    with pytest.raises(RuntimeError, match="tx-expired"):
        a.broadcast([REAL_V5_TX.hex()])


def test_decode_utxos_reply_reverses_txid():
    from swapsack.chains.cosmos_tx import _delimited, _uint64
    from swapsack.chains.zcash import decode_utxos_reply

    txid_le = bytes.fromhex(REAL_TXID)[::-1]
    entry = (
        _delimited(1, txid_le)  # txid, tx-serialization order
        + _uint64(2, 1)  # index
        + _delimited(3, REAL_PREVOUT_SCRIPT)  # script
        + _uint64(4, 2393379)  # valueZat
        + _uint64(5, 3407167)  # height
    )
    reply_list = _delimited(1, entry)
    (utxo,) = decode_utxos_reply(reply_list, "t1evBud5G5F4HFUPRBpt7sz5s66PeVUYBur")
    assert utxo.txid == REAL_TXID  # display order for the rest of the wallet
    assert utxo.vout == 1
    assert utxo.value == 2393379


def test_build_and_verify_send_full_offline_loop(monkeypatch):
    # scan -> select (ZIP-317) -> build -> gate -> sign -> reparse -> verify,
    # entirely offline (tip + branch id pinned to the real-fixture values).

    from swapsack.chains.coins import Utxo

    a = ZecAdapter()
    monkeypatch.setattr(a, "latest_height", lambda: 3_407_167)
    monkeypatch.setattr(a, "branch_id", lambda: REAL_BRANCH_ID)
    path0, path1 = "m/44'/133'/0'/0/0", "m/44'/133'/0'/0/1"
    addr0, addr1 = GOLDEN[path0], GOLDEN[path1]
    utxos = [
        Utxo(txid="cc" * 32, vout=1, value=150_000, address=addr0, path=path0),
        Utxo(txid="dd" * 32, vout=0, value=90_000, address=addr1, path=path1),
    ]
    prepared = a.build_and_verify_send(
        recipient="t1evBud5G5F4HFUPRBpt7sz5s66PeVUYBur",
        amount=200_000,
        now=0,
        mnemonic=TEST_MNEMONIC,
        scanned_utxos=utxos,
        fee_rate=0.0,
        change_address=addr0,
        max_fee=50_000,
    )
    assert prepared.problems == []
    assert prepared.built.fee == 10_000  # 2-in 2-out ZIP-317 grace fee
    assert prepared.built.tx.expiry_height == 3_407_167 + 40
    assert prepared.built.tx.branch_id == REAL_BRANCH_ID  # live, not hardcoded
    # value conserved: inputs = recipient + change + fee
    assert sum(o.value for o in prepared.built.outputs) + prepared.built.fee == 240_000

    (raw_hex,) = a.sign(prepared.built)
    _assert_signatures_verify(bytes.fromhex(raw_hex), prepared.built.spent)


def test_build_and_verify_send_to_t3_p2sh_recipient(monkeypatch):
    # A send to a t3 (P2SH) address — e.g. an exchange deposit — must build,
    # gate and sign like any t1 send; regression for the raw-ValueError crash
    # when address_to_script only knew P2PKH.

    from swapsack.chains.coins import Utxo

    a = ZecAdapter()
    monkeypatch.setattr(a, "latest_height", lambda: 3_407_167)
    monkeypatch.setattr(a, "branch_id", lambda: REAL_BRANCH_ID)
    path0 = "m/44'/133'/0'/0/0"
    addr0 = GOLDEN[path0]
    utxos = [Utxo(txid="cc" * 32, vout=1, value=250_000, address=addr0, path=path0)]
    t3 = "t3Vz22vK5z2LcKEdg16Yv4FFneEL1zg9ojd"
    prepared = a.build_and_verify_send(
        recipient=t3,
        amount=200_000,
        now=0,
        mnemonic=TEST_MNEMONIC,
        scanned_utxos=utxos,
        fee_rate=0.0,
        change_address=addr0,
        max_fee=50_000,
    )
    assert prepared.problems == []
    # Neutral extraction must decode the P2SH output back to the t3 recipient,
    # so the gate confirms the payee (not report address=None).
    payee = [o for o in prepared.built.outputs if o.op_return_data is None]
    assert any(o.address == t3 and o.value == 200_000 for o in payee)

    (raw_hex,) = a.sign(prepared.built)
    _assert_signatures_verify(bytes.fromhex(raw_hex), prepared.built.spent)


def test_build_and_verify_sweep_spends_everything(monkeypatch):
    from swapsack.chains.coins import Utxo

    a = ZecAdapter()
    monkeypatch.setattr(a, "latest_height", lambda: 3_407_167)
    monkeypatch.setattr(a, "branch_id", lambda: REAL_BRANCH_ID)
    path0 = "m/44'/133'/0'/0/0"
    addr0 = GOLDEN[path0]
    utxos = [Utxo(txid="cc" * 32, vout=1, value=150_000, address=addr0, path=path0)]
    amount, fee = a.sweep_send_amount(150_000, 1, 0.0)
    assert (amount, fee) == (140_000, 10_000)  # 1-in 1-out grace fee
    prepared = a.build_and_verify_send(
        recipient="t1evBud5G5F4HFUPRBpt7sz5s66PeVUYBur",
        amount=amount,
        now=0,
        mnemonic=TEST_MNEMONIC,
        scanned_utxos=utxos,
        fee_rate=0.0,
        change_address=addr0,
        max_fee=50_000,
        sweep=True,
    )
    assert prepared.problems == []
    assert len(prepared.built.outputs) == 1  # nothing left behind
    assert prepared.built.outputs[0].value + prepared.built.fee == 150_000


def test_gate_wrappers_are_shared_not_duplicated():
    # Finding 8: the build-then-gate wrappers must be inherited from the single
    # GatedTxBuilder, not re-copied per chain (a missed copy silently weakens a
    # chain's money-safety gate). Lock in the single source of truth.
    from swapsack.chains.gated import GatedTxBuilder
    from swapsack.chains.utxo import UtxoTxBuilder

    assert issubclass(ZecAdapter, GatedTxBuilder)
    assert issubclass(UtxoTxBuilder, GatedTxBuilder)
    for name in (
        "build_and_verify",
        "build_and_verify_deposit",
        "build_and_verify_send",
    ):
        assert getattr(ZecAdapter, name) is getattr(GatedTxBuilder, name)
        assert getattr(UtxoTxBuilder, name) is getattr(GatedTxBuilder, name)
    # ...while each chain still supplies its own build hook.
    assert ZecAdapter.build_unsigned_swap is not GatedTxBuilder.build_unsigned_swap
    assert UtxoTxBuilder.build_unsigned_swap is not GatedTxBuilder.build_unsigned_swap


def test_lp_backends_are_thorchain_and_maya():
    # ZEC.ZEC was Maya-only until THORChain 3.21 opened its own pool; both now
    # run one, so LP (and the `balance` LP probe) covers both networks.
    assert ZecAdapter.lp_backends == ("thorchain", "maya")


@pytest.mark.network
def test_live_lightwalletd_roundtrip():
    # Read-only guards against lightwalletd API drift, all in one connection:
    # the chain tip is past the 2026-07 height, the golden 0/0 address shows
    # history (the case that must keep a scan going even at zero balance), and
    # a random never-used address shows neither. The random address is fresh
    # with overwhelming probability (a 160-bit collision would break Zcash
    # itself).
    import secrets

    fresh_addr = p2pkh_address(secrets.token_bytes(33), b"\x1c\xb8")
    with ZecAdapter() as a:
        assert a.latest_height() > 3_400_000
        # Balance and UTXO set back to back: a tx touching this address
        # confirming between the two calls would break the equality below.
        used = a.address_info(GOLDEN["m/44'/133'/0'/0/0"])
        utxos = a.fetch_utxos(GOLDEN["m/44'/133'/0'/0/0"])
        fresh = a.address_info(fresh_addr)
        # Phase-2 read-only surface: a real branch id, and the UTXO set agrees
        # with the balance. Its *value* is not ours to assert — anyone holding
        # the standard test mnemonic can fund or sweep this address at will
        # (someone dusted it with 1000 zatoshi on 2026-09-08); what must hold
        # is that GetTaddressUtxos and GetTaddressBalance tell the same story.
        assert a.branch_id() > 0
        assert a.fetch_utxos(fresh_addr) == []
    assert used.has_history
    assert sum(u.value for u in utxos) == used.confirmed
    # Once the dust is swept the sum above is 0 == 0 and decodes nothing, so
    # check the shape of whatever is there while there is something to check.
    assert all(u.value > 0 and len(u.txid) == 64 for u in utxos)
    assert not fresh.has_history
    assert fresh.confirmed == 0


# --- Phase 2: v5 transparent tx build / ZIP-244 sighash / sign ---------------
#
# NU7 (branch id 0x77190ad9) rejects v4 transactions ("transaction version 4
# not supported by the network upgrade Nu7"), so the builder emits v5 (ZIP-225).
# The anchor below is a REAL mainnet v5 transaction mined after NU7 (txid
# 86b61c67…3a5b15, block 3628991, 2026-11-30, fetched via lightwalletd): a Maya
# vault outbound with two P2PKH inputs and an OP_RETURN memo, plus the
# scriptPubKey/value of each output it spends. Its txid must match OUR ZIP-244
# tree hash, and both embedded ECDSA signatures must verify against OUR ZIP-244
# digest — which commits to every input's amount and script, so this proves the
# sighash matches what real Zcash wallets sign, not merely our reading of it.

REAL_V5_TX = bytes.fromhex(
    "050000800a27a726d90a197700000000d75f370002348d335778563003488c4a5975"
    "403ace16c316e1800b82f3a280de0ac055c83c000000006a47304402204be0d42144"
    "b83f5d7e94a28ad83ea3c5ff0e6c4916d4b26ac58c1ad4b006ef1002203f8b664ca3"
    "9c3d87056f4444d92447148afa75e9e1798d27fb9d5fe395abe674012102ffca25d5"
    "b248ad446cbfcd93a24902d04dc9afeb170c0f36c3524e8ee700d12effffffff4169"
    "d6dfd584eb13f53ad5153dc07d93ab0636870f70183f19728754515d3be201000000"
    "6b48304502210098b7ed997125bfd93fd662da448d009539ff813e4a0853b5880804"
    "ed649d40a40220582e9f39c6441b88a0346b62c91fb9c638c97b9289d701e2748eb3"
    "3000f1d986012102ffca25d5b248ad446cbfcd93a24902d04dc9afeb170c0f36c352"
    "4e8ee700d12effffffff0326563b00000000001976a91449f7f0cddea3b6a62af89f"
    "727f78a4ec0d03379c88ac88a4f5c7170000001976a91496745079a47ad76ec61038"
    "ebee01e5aed5fbd52d88ac0000000000000000466a444f55543a4142413143444144"
    "3346313837453742383543353235443535383636353935443232463531414145373634"
    "393344363046383544414641333137414141463737000000"
)
REAL_PREVOUT_SCRIPT = bytes.fromhex(
    "76a91496745079a47ad76ec61038ebee01e5aed5fbd52d88ac"
)
REAL_SPENT = [(REAL_PREVOUT_SCRIPT, 900_000), (REAL_PREVOUT_SCRIPT, 102_142_025_910)]
REAL_BRANCH_ID = 0x77190AD9  # NU7
REAL_TXID = "86b61c67f47be675f88fe4cc8aa3f57bc3898afb47b9fe059dd65f6bab3a5b15"


def _assert_signatures_verify(raw: bytes, spent: list[tuple[bytes, int]]) -> None:
    """Every input's embedded signature verifies against our ZIP-244 digest."""
    from coincurve import PublicKey

    from swapsack.chains.zcash_tx import parse_v5, sighash_zip244

    tx = parse_v5(raw)
    for i in range(len(tx.inputs)):
        s = tx.inputs[i].script_sig
        der, hashtype, pub = s[1 : s[0]], s[s[0]], s[s[0] + 2 :]
        assert hashtype == 0x01  # SIGHASH_ALL
        digest = sighash_zip244(tx, i, spent)
        assert PublicKey(pub).verify(der, digest, hasher=None)


def test_real_mainnet_tx_roundtrips_byte_identically():
    from swapsack.chains.zcash_tx import parse_v5, serialize_v5

    tx = parse_v5(REAL_V5_TX)
    assert serialize_v5(tx) == REAL_V5_TX
    assert tx.branch_id == REAL_BRANCH_ID
    assert len(tx.inputs) == 2 and len(tx.outputs) == 3


def test_zip244_txid_matches_a_real_mainnet_tx():
    # A v5 txid is the ZIP-244 tree hash, not double-SHA256 of the bytes.
    from swapsack.chains.zcash_tx import txid

    assert txid(REAL_V5_TX) == REAL_TXID


def test_zip244_sighash_verifies_a_real_mainnet_signature():
    import dataclasses

    from swapsack.chains.zcash_tx import parse_v5, serialize_v5

    _assert_signatures_verify(REAL_V5_TX, REAL_SPENT)
    # The digest commits to the branch id and to every input's amount: a stale
    # branch, or a wrong amount on the OTHER input, must not verify.
    stale = dataclasses.replace(parse_v5(REAL_V5_TX), branch_id=0xC8E71055)
    with pytest.raises(AssertionError):
        _assert_signatures_verify(serialize_v5(stale), REAL_SPENT)
    wrong_amount = [REAL_SPENT[0], (REAL_PREVOUT_SCRIPT, 1)]
    with pytest.raises(AssertionError):
        _assert_signatures_verify(REAL_V5_TX, wrong_amount)


def test_parse_v5_rejects_a_v4_tx():
    from swapsack.chains.zcash_tx import ZcashTxError, parse_v5

    v4 = bytes.fromhex("0400008085202f89") + REAL_V5_TX[20:]
    with pytest.raises(ZcashTxError, match="not a v5"):
        parse_v5(v4)


def test_parse_v5_rejects_shielded_components():
    from swapsack.chains.zcash_tx import ZcashTxError, parse_v5

    with pytest.raises(ZcashTxError, match="shielded"):
        parse_v5(REAL_V5_TX[:-1] + b"\x01")


@pytest.mark.parametrize("cut", [10, 20, 21, 60, 100, 300, len(REAL_V5_TX) - 1])
def test_parse_v5_reports_a_truncated_tx_as_truncated(cut):
    # Not an IndexError, and not "shielded components": a cut anywhere — in
    # the header, at a count, inside a script or a value — says what it is.
    from swapsack.chains.zcash_tx import ZcashTxError, parse_v5

    with pytest.raises(ZcashTxError, match="truncated"):
        parse_v5(REAL_V5_TX[:cut])


def test_address_script_roundtrip_and_prefix_check():
    from swapsack.chains.zcash_tx import (
        ZcashTxError,
        address_to_script,
        script_to_address,
    )

    addr = GOLDEN["m/44'/133'/0'/0/0"]
    script = address_to_script(addr)
    assert script[:3] == b"\x76\xa9\x14" and len(script) == 25
    assert script_to_address(script) == addr
    # The real tx's first output pays the t1evBud… address seen on-chain.
    assert (
        script_to_address(
            bytes.fromhex("76a914e6d7c5deebc177fafd724e65bd1fa2c826245aef88ac")
        )
        == "t1evBud5G5F4HFUPRBpt7sz5s66PeVUYBur"
    )
    with pytest.raises(ZcashTxError):
        address_to_script("XoJA8qE3N2Y3jMLEtZ3vcN42qseZ8LvFf5")  # a DASH address


def test_t3_p2sh_address_script_roundtrip():
    # t3 (P2SH, prefix 0x1cbd) recipients — e.g. exchange/multisig deposit
    # addresses. The scriptPubKey is `a9 14 <hash160> 87`. Anchored to the same
    # hash160 as the t1 vector above (t1evBud…/76a914e6d7…88ac): re-encoded under
    # the P2SH prefix it is the on-chain-consistent t3 address below.
    from swapsack.chains.zcash_tx import address_to_script, script_to_address

    t3 = "t3fcCqAZhd9NfLe5rJvYiJcSoEcgN3Z5R9Q"
    script = address_to_script(t3)
    assert script == bytes.fromhex("a914e6d7c5deebc177fafd724e65bd1fa2c826245aef87")
    assert script[:2] == b"\xa9\x14" and script[-1:] == b"\x87" and len(script) == 23
    assert script_to_address(script) == t3
    # A real mainnet t3 address round-trips too (external anchor for the prefix).
    real = "t3Vz22vK5z2LcKEdg16Yv4FFneEL1zg9ojd"
    assert script_to_address(address_to_script(real)) == real


def test_build_sign_own_tx_and_verify_roundtrip():
    # Build a 2-in 2-out spend from the test mnemonic's own addresses, sign it,
    # re-parse the raw bytes and check both signatures against freshly computed
    # digests — the full offline loop our send path performs.
    from swapsack.chains.p2pkh import derive_p2pkh_key
    from swapsack.chains.zcash_tx import (
        TxIn,
        TxOut,
        TxV5,
        address_to_script,
        serialize_v5,
        sign_transparent,
    )

    paths = ["m/44'/133'/0'/0/0", "m/44'/133'/0'/0/1"]
    keys = [derive_p2pkh_key(TEST_MNEMONIC, p) for p in paths]
    scripts = [address_to_script(GOLDEN[p]) for p in paths]
    tx = TxV5(
        inputs=(TxIn(b"\xaa" * 32, 1), TxIn(b"\xbb" * 32, 0)),
        outputs=(
            TxOut(150_000, address_to_script("t1evBud5G5F4HFUPRBpt7sz5s66PeVUYBur")),
            TxOut(139_000, scripts[0]),  # change back to us
        ),
        branch_id=REAL_BRANCH_ID,
        expiry_height=3_700_000,
    )
    spent = [(scripts[0], 200_000), (scripts[1], 100_000)]
    signed = sign_transparent(tx, spent, [k.private_byte for k in keys])
    _assert_signatures_verify(serialize_v5(signed), spent)


def test_sign_refuses_non_p2pkh_input():
    from swapsack.chains.p2pkh import derive_p2pkh_key
    from swapsack.chains.zcash_tx import (
        TxIn,
        TxOut,
        TxV5,
        ZcashTxError,
        sign_transparent,
    )

    key = derive_p2pkh_key(TEST_MNEMONIC, "m/44'/133'/0'/0/0")
    tx = TxV5(
        inputs=(TxIn(b"\xaa" * 32, 0),),
        outputs=(TxOut(1000, b"\x51"),),
        branch_id=REAL_BRANCH_ID,
    )
    with pytest.raises(ZcashTxError, match="non-P2PKH"):
        sign_transparent(tx, [(b"\x51", 2000)], [key.private_byte])


# --- Phase 3: swap-from / LP deposits (vault + OP_RETURN memo) ----------------


def test_built_deposit_carries_memo_and_signs(monkeypatch):
    # The swap-from/LP shape: vault output + OP_RETURN memo + change, priced
    # with the memo's ZIP-317 actions, gated by verify_btc_swap, signed and
    # re-verified from the serialized bytes.

    from swapsack.chains.coins import Utxo

    a = ZecAdapter()
    monkeypatch.setattr(a, "latest_height", lambda: 3_407_167)
    monkeypatch.setattr(a, "branch_id", lambda: REAL_BRANCH_ID)
    path0 = "m/44'/133'/0'/0/0"
    addr0 = GOLDEN[path0]
    utxos = [Utxo(txid="cc" * 32, vout=1, value=500_000, address=addr0, path=path0)]
    memo = "=:BTC.BTC:bc1qcr8te4kr609gcawutmrza0j4xv80jy8z306fyu"
    vault = "t1evBud5G5F4HFUPRBpt7sz5s66PeVUYBur"
    prepared = a.build_and_verify_deposit(
        vault=vault,
        memo=memo,
        amount=200_000,
        now=0,
        mnemonic=TEST_MNEMONIC,
        scanned_utxos=utxos,
        fee_rate=0.0,
        change_address=addr0,
        max_fee=50_000,
    )
    assert prepared.problems == []
    op_returns = [o for o in prepared.built.outputs if o.op_return_data is not None]
    assert [o.op_return_data for o in op_returns] == [memo.encode()]
    # 2 standard outputs (68 B) + 51-byte memo (~63 B) = 131 B -> 4 actions.
    assert prepared.built.fee == 20_000

    (raw_hex,) = a.sign(prepared.built)
    assert memo.encode().hex() in raw_hex  # the raw v5 tx carries the memo
    _assert_signatures_verify(bytes.fromhex(raw_hex), prepared.built.spent)


def test_zec_send_change_returns_to_the_wallets_change_address(monkeypatch):
    """The change output must land on the caller's change path, not the receive one.

    The gate cannot catch this by itself: it puts ``change_address`` into the
    owned set by construction, and the receive address is owned too — so change
    misrouted to the receive branch certifies itself as safe. BTC pins this
    (test_btc_send_change_returns_to_the_wallets_change_address); ZEC did not,
    and every other ZEC test happens to pass the receive address as
    ``change_address``, so the two were indistinguishable.
    """
    from swapsack.chains.coins import Utxo
    from swapsack.chains.zcash import CHANGE_PATH

    a = ZecAdapter()
    monkeypatch.setattr(a, "latest_height", lambda: 3_407_167)
    monkeypatch.setattr(a, "branch_id", lambda: REAL_BRANCH_ID)

    path0 = "m/44'/133'/0'/0/0"
    receive = GOLDEN[path0]
    change = a.derive_address(TEST_MNEMONIC, CHANGE_PATH)
    # Independently derived, and genuinely a different address — otherwise this
    # test would pass against the very mutation it exists to catch.
    assert change != receive

    prepared = a.build_and_verify_send(
        recipient="t1evBud5G5F4HFUPRBpt7sz5s66PeVUYBur",
        amount=100_000,
        now=0,
        mnemonic=TEST_MNEMONIC,
        scanned_utxos=[
            Utxo(txid="cc" * 32, vout=1, value=150_000, address=receive, path=path0)
        ],
        fee_rate=0.0,
        change_address=change,
        max_fee=50_000,
    )
    assert prepared.problems == []
    # built.outputs is decoded back out of the serialized tx, so this reads the
    # bytes that would be broadcast rather than the builder's intent.
    change_outs = [o for o in prepared.built.outputs if o.address == change]
    assert len(change_outs) == 1
    # inputs - recipient - fee, all of it, to the change path.
    assert change_outs[0].value == 150_000 - 100_000 - prepared.built.fee
    # Explicitly NOT the receive address.
    assert all(o.address != receive for o in prepared.built.outputs)


def test_zec_says_allow_unconfirmed_cannot_apply(monkeypatch, capsys):
    """The flag is chain-wide: ZEC must say it did nothing, not imply it did."""
    import argparse

    from swapsack import cli

    a = ZecAdapter()
    monkeypatch.setattr("swapsack.chains.scan.scan_account", lambda **kw: [])
    args = argparse.Namespace(allow_unconfirmed=True)
    assert cli._spendable_utxos(a, "mnemonic", args) == []
    assert "no effect on ZEC" in capsys.readouterr().err


# --- ZIP-320 TEX addresses (THORChain's ZEC vault is a `tex1…`) ---------------

# ZIP-320's own example: the TEX encoding of a t1 address' P2PKH hash.
ZIP320_T1 = "t1VmmGiyjVNeCjxDZzg7vZmd99WyzVby9yC"
ZIP320_TEX = "tex1s2rt77ggv6q989lr49rkgzmh5slsksa9khdgte"
# THORChain's live ZEC inbound vault (inbound_addresses, 2026-10). The same
# vault key's BTC address is bc1qrqrefwzvtv50r539hn7umufj84gm2xx9vz7ykw — a
# P2WPKH over the very same 20-byte hash, which anchors the decode
# independently of our own bech32m reading.
THOR_ZEC_VAULT = "tex1rqrefwzvtv50r539hn7umufj84gm2xx9cav0nq"
THOR_BTC_VAULT = "bc1qrqrefwzvtv50r539hn7umufj84gm2xx9vz7ykw"


def test_tex_decodes_to_the_zip320_vector():
    from swapsack.chains.zcash_tx import address_to_script, t1_to_tex, tex_to_t1

    assert tex_to_t1(ZIP320_TEX) == ZIP320_T1
    assert t1_to_tex(ZIP320_T1) == ZIP320_TEX
    # A TEX output is a plain P2PKH output to the same hash.
    assert address_to_script(ZIP320_TEX) == address_to_script(ZIP320_T1)


def test_thor_zec_vault_decodes_to_the_btc_vault_hash():
    from swapsack.bech32 import convertbits, split
    from swapsack.chains.zcash_tx import address_to_script, t1_to_tex, tex_to_t1

    _, values, _ = split(THOR_BTC_VAULT)
    btc_hash = bytes(convertbits(values[1:-6], 5, 8, pad=False))
    script = address_to_script(THOR_ZEC_VAULT)
    assert script == b"\x76\xa9\x14" + btc_hash + b"\x88\xac"
    assert t1_to_tex(tex_to_t1(THOR_ZEC_VAULT)) == THOR_ZEC_VAULT


def _wrong_hrp_tex() -> str:
    from swapsack.bech32 import bech32m_encode
    from swapsack.chains.zcash_tx import address_to_script

    return bech32m_encode("tex1abc", address_to_script(ZIP320_T1)[3:23])


_TEX_WRONG_HRP = _wrong_hrp_tex()


def test_zec_display_address_adds_the_tex_form_of_a_t1_vault():
    # The LP confirm prompt gets the canonical t1 vault; it must also show the
    # tex1 string THORNode publishes, so the two can be compared.
    from swapsack.chains.zcash import ZecAdapter

    shown = ZecAdapter.display_address(ZecAdapter, ZIP320_T1)
    assert ZIP320_T1 in shown and ZIP320_TEX in shown


@pytest.mark.parametrize(
    "bad",
    [
        ZIP320_TEX[:-1] + ("q" if ZIP320_TEX[-1] != "q" else "p"),  # checksum
        "tmtex1qqqqqq",  # not tex1…: refused by the base58 path
        _TEX_WRONG_HRP,  # valid bech32m over a 20-byte hash, but HRP "tex1abc"
    ],
)
def test_malformed_tex_is_refused(bad):
    from swapsack.chains.zcash_tx import ZcashTxError, address_to_script

    with pytest.raises(ZcashTxError):
        address_to_script(bad)


def test_tex_with_a_plain_bech32_checksum_is_refused():
    # The right hash under the wrong checksum constant: ZIP-320 mandates
    # bech32m, and accepting either would defeat the point of the variant.
    from swapsack.bech32 import bech32_encode
    from swapsack.chains.zcash_tx import ZcashTxError, address_to_script

    h = address_to_script(ZIP320_T1)[3:23]
    with pytest.raises(ZcashTxError):
        address_to_script(bech32_encode("tex", h))


def test_tex_with_a_non_20_byte_payload_is_refused():
    from swapsack.bech32 import bech32m_encode
    from swapsack.chains.zcash_tx import ZcashTxError, address_to_script

    with pytest.raises(ZcashTxError):
        address_to_script(bech32m_encode("tex", b"\x01" * 32))


def _tex_fixture(monkeypatch):
    from swapsack.chains.coins import Utxo

    a = ZecAdapter()
    monkeypatch.setattr(a, "latest_height", lambda: 3_407_167)
    monkeypatch.setattr(a, "branch_id", lambda: REAL_BRANCH_ID)
    path0 = "m/44'/133'/0'/0/0"
    addr0 = GOLDEN[path0]
    utxos = [Utxo(txid="cc" * 32, vout=1, value=500_000, address=addr0, path=path0)]
    return a, addr0, utxos


def test_lp_deposit_to_a_tex_vault_passes_the_gate_and_pays_p2pkh(monkeypatch):
    # THORChain's inbound_addresses hands out a tex1… vault: the deposit must
    # build, pass the gate (which compares the address decoded back out of the
    # serialized bytes) and pay a P2PKH output to the vault's hash.
    from swapsack.chains.zcash_tx import address_to_script, tex_to_t1

    a, addr0, utxos = _tex_fixture(monkeypatch)
    prepared = a.build_and_verify_deposit(
        vault=THOR_ZEC_VAULT,
        memo="+:ZEC.ZEC",
        amount=200_000,
        now=0,
        mnemonic=TEST_MNEMONIC,
        scanned_utxos=utxos,
        fee_rate=0.0,
        change_address=addr0,
        max_fee=50_000,
    )
    assert prepared.problems == []
    vault_t1 = tex_to_t1(THOR_ZEC_VAULT)
    assert prepared.plan.inbound_address == vault_t1
    vault_outs = [o for o in prepared.built.tx.outputs if o.value == 200_000]
    assert [o.script for o in vault_outs] == [address_to_script(THOR_ZEC_VAULT)]
    # Spends stay transparent P2PKH-only, as ZIP-320 requires for a TEX payee.
    for script, _ in prepared.built.spent:
        assert script[:3] == b"\x76\xa9\x14"
    a.sign(prepared.built)  # signs (and self-verifies) like any deposit


def test_swap_to_a_tex_quote_vault_passes_the_gate(monkeypatch):
    from swapsack.swap import SwapRequest
    from swapsack.thorchain import Quote, SwapFees

    a, addr0, utxos = _tex_fixture(monkeypatch)
    dest = "bc1qcr8te4kr609gcawutmrza0j4xv80jy8z306fyu"
    quote = Quote(
        inbound_address=THOR_ZEC_VAULT,
        expected_amount_out=100_000,
        memo=f"=:BTC.BTC:{dest}",
        fees=SwapFees("BTC.BTC", 1092, 0, 324, 1416, 21, 92),
        recommended_min_amount_in=20_000,
        expiry=10**12,
        dust_threshold=15_000,
        recommended_gas_rate=67501,
        gas_rate_units="satsperbyte",
        router=None,
        max_streaming_quantity=1,
        streaming_swap_blocks=1,
        total_swap_seconds=75,
        raw={},
    )
    prepared = a.build_and_verify(
        quote=quote,
        request=SwapRequest("ZEC.ZEC", "BTC.BTC", 200_000, dest),
        now=0,
        mnemonic=TEST_MNEMONIC,
        scanned_utxos=utxos,
        fee_rate=0.0,
        change_address=addr0,
        max_fee=50_000,
    )
    assert prepared.problems == []


def test_gate_still_catches_a_tex_vault_paid_to_the_wrong_hash(monkeypatch):
    # Normalising tex1 -> t1 for the gate must not make it lenient: a build
    # that pays some other hash still fails the vault check.
    from swapsack.chains.zcash_tx import address_to_script

    a, addr0, utxos = _tex_fixture(monkeypatch)
    real = a.build_unsigned_swap

    def misdirected(**kw):
        kw["vault_address"] = "t1evBud5G5F4HFUPRBpt7sz5s66PeVUYBur"
        return real(**kw)

    monkeypatch.setattr(a, "build_unsigned_swap", misdirected)
    prepared = a.build_and_verify_deposit(
        vault=THOR_ZEC_VAULT,
        memo="+:ZEC.ZEC",
        amount=200_000,
        now=0,
        mnemonic=TEST_MNEMONIC,
        scanned_utxos=utxos,
        fee_rate=0.0,
        change_address=addr0,
        max_fee=50_000,
    )
    assert any("vault" in p for p in prepared.problems)
    assert address_to_script(THOR_ZEC_VAULT) not in [
        o.script for o in prepared.built.tx.outputs
    ]
