"""Tests for the bitcoinlib-backed BtcAdapter.

The build path is the safety-critical one: a constructed (unsigned) swap tx must
pass the same verify gate that guards broadcasting, and must sign across the
distinct derivation paths of its inputs. Skipped if bitcoinlib is not installed.
"""

import dataclasses

import pytest

pytest.importorskip("bitcoinlib")

from conftest import FakeSession
from swapsack.chains.btc import BtcAdapter  # noqa: E402
from swapsack.chains.coins import Utxo  # noqa: E402
from swapsack.verify import SwapPlan, verify_btc_swap  # noqa: E402

MNEMONIC = (
    "abandon abandon abandon abandon abandon abandon "
    "abandon abandon abandon abandon abandon about"
)
PATH = "m/84'/0'/0'/0/0"
EXPECTED_ADDR = "bc1qcr8te4kr609gcawutmrza0j4xv80jy8z306fyu"
VAULT = "bc1qct4mxayrdy96d4py20l4u02mu06r667f42p9fp"
MEMO = "=:ETH.ETH:0x1111111111111111111111111111111111111111"


def test_derive_address_matches_bip84_vector():
    assert BtcAdapter().derive_address(MNEMONIC, PATH) == EXPECTED_ADDR


def test_testnet_network_derives_testnet_address():
    # A testnet adapter derives a tb1 (bech32 testnet) address, not bc1 mainnet.
    addr = BtcAdapter(network="testnet").derive_address(MNEMONIC, PATH)
    assert addr.startswith("tb1")
    assert BtcAdapter().network == "bitcoin"  # default stays mainnet


def test_built_swap_passes_verify_gate():
    a = BtcAdapter()
    addr = a.derive_address(MNEMONIC, PATH)
    utxos = [Utxo(txid="aa" * 32, vout=0, value=200000, address=addr, path=PATH)]
    built = a.build_unsigned_swap(
        mnemonic=MNEMONIC,
        utxos=utxos,
        vault_address=VAULT,
        amount=178100,
        memo=MEMO,
        fee_rate=2,
    )
    plan = SwapPlan(
        inbound_address=VAULT, amount=178100, memo=MEMO, expiry=9_999_999_999
    )
    problems = verify_btc_swap(
        built.outputs,
        fee=built.fee,
        plan=plan,
        owned_addresses={addr, built.change_address},
        now=0,
        max_fee=100_000,
    )
    assert problems == []


# bitcoinlib's script parser takes any 64-byte script for a bare (Schnorr
# signature sized) data push, so OP_RETURN + a 62-byte memo came out as an
# "unknown" output with address "" -- and a Maya CACAO memo is exactly that
# long. The gate then saw no OP_RETURN and a change output to nobody.
MEMO_62 = "=:c:maya1" + "q" * 38 + ":39636357793095"


@pytest.mark.parametrize("n", range(1, 81))
def test_extract_outputs_finds_op_return_of_any_length(n):
    from bitcoinlib.transactions import Transaction

    from swapsack.chains.coins import encode_op_return
    from swapsack.chains.utxo import extract_outputs

    data = bytes(range(n))
    tx = Transaction(network="bitcoin", witness_type="segwit")
    tx.add_output(0, lock_script=encode_op_return(data))
    (out,) = extract_outputs(tx)
    assert out.address is None
    assert out.op_return_data == data


def test_built_swap_with_62_byte_memo_passes_verify_gate():
    assert len(MEMO_62) == 62
    a = BtcAdapter()
    utxos = [
        Utxo(txid="aa" * 32, vout=0, value=200000, address=EXPECTED_ADDR, path=PATH)
    ]
    built = a.build_unsigned_swap(
        mnemonic=MNEMONIC,
        utxos=utxos,
        vault_address=VAULT,
        amount=150000,
        memo=MEMO_62,
        fee_rate=2,
    )
    plan = SwapPlan(
        inbound_address=VAULT, amount=150000, memo=MEMO_62, expiry=9_999_999_999
    )
    problems = verify_btc_swap(
        built.outputs,
        fee=built.fee,
        plan=plan,
        owned_addresses={EXPECTED_ADDR, built.change_address},
        now=0,
        max_fee=100_000,
    )
    assert problems == []
    a.sign(built)
    assert built.tx.verify() is True


def test_signs_multiple_inputs_across_paths():
    a = BtcAdapter()
    path0, path1 = "m/84'/0'/0'/0/0", "m/84'/0'/0'/0/1"
    addr0 = a.derive_address(MNEMONIC, path0)
    addr1 = a.derive_address(MNEMONIC, path1)
    utxos = [
        Utxo(txid="aa" * 32, vout=0, value=120000, address=addr0, path=path0),
        Utxo(txid="bb" * 32, vout=0, value=120000, address=addr1, path=path1),
    ]
    built = a.build_unsigned_swap(
        mnemonic=MNEMONIC,
        utxos=utxos,
        vault_address=VAULT,
        amount=178100,
        memo=MEMO,
        fee_rate=2,
    )
    assert len(built.keys) == 2
    raws = a.sign(built)
    assert len(raws) == 1 and isinstance(raws[0], str)
    assert built.tx.verify() is True


def test_sign_refuses_a_half_signed_tx():
    # M3: if the signer leaves an input unsigned (e.g. a key didn't match and
    # fail_on_unknown_key swallowed it), sign() must refuse rather than emit a
    # tx that only gets rejected at broadcast. Simulate by no-op'ing the signer.
    a = BtcAdapter()
    utxos = [
        Utxo(txid="aa" * 32, vout=0, value=200000, address=EXPECTED_ADDR, path=PATH)
    ]
    built = a.build_unsigned_swap(
        mnemonic=MNEMONIC,
        utxos=utxos,
        vault_address=VAULT,
        amount=150000,
        memo=MEMO,
        fee_rate=2,
    )
    built.tx.sign = lambda *args, **kwargs: None  # signer does nothing
    with pytest.raises(RuntimeError, match="unsigned"):
        a.sign(built)


def test_generate_mnemonic_is_usable():
    from swapsack.chains.btc import generate_mnemonic

    mnemonic = generate_mnemonic()
    assert len(mnemonic.split()) == 12
    addr = BtcAdapter().derive_address(mnemonic, PATH)
    assert addr.startswith("bc1q")


def test_build_sweep_spends_all_with_no_change():
    from swapsack.chains.coins import sweep_amount

    a = BtcAdapter()
    p0, p1 = "m/84'/0'/0'/0/0", "m/84'/0'/0'/0/1"
    a0, a1 = a.derive_address(MNEMONIC, p0), a.derive_address(MNEMONIC, p1)
    utxos = [
        Utxo(txid="aa" * 32, vout=0, value=100000, address=a0, path=p0),
        Utxo(txid="bb" * 32, vout=0, value=100000, address=a1, path=p1),
    ]
    total = 200000
    send, _ = sweep_amount(total, len(utxos), 2, len(MEMO.encode()))
    built = a.build_unsigned_swap(
        mnemonic=MNEMONIC,
        utxos=utxos,
        vault_address=VAULT,
        amount=send,
        memo=MEMO,
        fee_rate=2,
        sweep=True,
    )
    assert built.fee == total - send
    non_data = [o for o in built.outputs if o.op_return_data is None]
    assert len(non_data) == 1  # only the vault output, no change
    assert non_data[0].address == VAULT
    assert non_data[0].value == send
    assert len(built.keys) == 2
    plan = SwapPlan(inbound_address=VAULT, amount=send, memo=MEMO, expiry=9_999_999_999)
    problems = verify_btc_swap(
        built.outputs,
        fee=built.fee,
        plan=plan,
        owned_addresses={a0, a1, built.change_address},
        now=0,
        max_fee=100_000,
    )
    assert problems == []


def test_btc_build_and_verify_send_clean_and_signs():
    a = BtcAdapter()
    addr = a.derive_address(MNEMONIC, PATH)
    recipient = a.derive_address(MNEMONIC, "m/84'/0'/0'/0/9")  # a valid external addr
    utxos = [Utxo(txid="aa" * 32, vout=0, value=200000, address=addr, path=PATH)]
    prepared = a.build_and_verify_send(
        recipient=recipient,
        amount=100000,
        now=0,
        mnemonic=MNEMONIC,
        scanned_utxos=utxos,
        fee_rate=2,
        change_address=addr,
        max_fee=100000,
    )
    assert prepared.problems == []
    # A plain send carries no OP_RETURN/memo output.
    assert all(o.op_return_data is None for o in prepared.built.outputs)
    pays = [o for o in prepared.built.outputs if o.address == recipient]
    assert len(pays) == 1 and pays[0].value == 100000
    raws = a.sign(prepared.built)
    assert len(raws) == 1 and prepared.built.tx.verify() is True


def test_btc_send_sweep_spends_all_no_change():
    from swapsack.chains.coins import sweep_amount

    a = BtcAdapter()
    addr = a.derive_address(MNEMONIC, PATH)
    recipient = a.derive_address(MNEMONIC, "m/84'/0'/0'/0/9")
    utxos = [Utxo(txid="aa" * 32, vout=0, value=150000, address=addr, path=PATH)]
    send, _ = sweep_amount(150000, len(utxos), 2, memo_len=0)
    prepared = a.build_and_verify_send(
        recipient=recipient,
        amount=send,
        now=0,
        mnemonic=MNEMONIC,
        scanned_utxos=utxos,
        fee_rate=2,
        change_address=addr,
        max_fee=100000,
        sweep=True,
    )
    assert prepared.problems == []
    assert prepared.built.fee == 150000 - send
    non_data = [o for o in prepared.built.outputs if o.op_return_data is None]
    assert len(non_data) == 1 and non_data[0].address == recipient


def test_btc_send_change_returns_to_the_wallets_change_address():
    """A partial (non-sweep) send must return the remainder to OUR change path.

    The live BTC loop in ``test_integration_testnet.py`` only ever sweeps, so
    the change output — which on a 10%-of-balance send carries the other 90% —
    is exercised nowhere else. The verify gate cannot catch a wrong change
    address on its own: ``GatedTxBuilder`` puts ``change_address`` into the
    owned set by construction, so a bad path would be self-certifying. Pin it
    against an independently derived address instead.
    """
    from swapsack.chains.btc import CHANGE_PATH

    a = BtcAdapter()
    addr = a.derive_address(MNEMONIC, PATH)
    recipient = a.derive_address(MNEMONIC, "m/84'/0'/0'/0/9")
    change_address = a.derive_address(MNEMONIC, CHANGE_PATH)
    assert change_address != addr  # a real second address, not the receive one
    utxos = [Utxo(txid="aa" * 32, vout=0, value=1_000_000, address=addr, path=PATH)]

    prepared = a.build_and_verify_send(
        recipient=recipient,
        amount=100_000,  # 10% of the UTXO; 90% must come back as change
        now=0,
        mnemonic=MNEMONIC,
        scanned_utxos=utxos,
        fee_rate=2,
        change_address=change_address,
        max_fee=50_000,  # the CLI default
        sweep=False,
    )
    assert prepared.problems == []

    outs = [o for o in prepared.built.outputs if o.op_return_data is None]
    assert len(outs) == 2  # recipient + change, nothing else
    change_outs = [o for o in outs if o.address != recipient]
    assert len(change_outs) == 1
    # Not merely "some owned address": exactly the derived change address.
    assert change_outs[0].address == change_address
    # And the full remainder, to the satoshi — no silent leak into the fee.
    assert change_outs[0].value == 1_000_000 - 100_000 - prepared.built.fee
    assert prepared.built.fee <= 50_000
    a.sign(prepared.built)
    assert prepared.built.tx.verify() is True


def test_btc_swap_change_returns_to_the_wallets_change_address():
    """Same guarantee on the swap path (vault + OP_RETURN + change)."""
    from swapsack.chains.btc import CHANGE_PATH

    a = BtcAdapter()
    addr = a.derive_address(MNEMONIC, PATH)
    change_address = a.derive_address(MNEMONIC, CHANGE_PATH)
    utxos = [Utxo(txid="aa" * 32, vout=0, value=1_000_000, address=addr, path=PATH)]

    built = a.build_unsigned_swap(
        mnemonic=MNEMONIC,
        utxos=utxos,
        vault_address=VAULT,
        amount=100_000,
        memo=MEMO,
        fee_rate=2,
        change_address=change_address,
    )
    change_outs = [
        o for o in built.outputs if o.op_return_data is None and o.address != VAULT
    ]
    assert len(change_outs) == 1
    assert change_outs[0].address == change_address
    assert change_outs[0].value == 1_000_000 - 100_000 - built.fee


def test_btc_change_address_is_found_by_the_wallet_scan():
    """Change must be *recoverable*, not just correctly addressed.

    Change lands on the internal branch, so if the gap-limit scan only walked
    the receive branch the remainder would be unspendable-in-practice: invisible
    to ``balance`` and never selected as an input by a later send. Prove the
    scan that feeds both actually reaches the change address.
    """
    from swapsack.chains.base import AddressInfo
    from swapsack.chains.btc import ACCOUNT, CHANGE_PATH
    from swapsack.chains.scan import scan_account

    a = BtcAdapter()
    change_address = a.derive_address(MNEMONIC, CHANGE_PATH)
    assert CHANGE_PATH.startswith(f"{ACCOUNT}/1/")  # internal branch, per BIP44

    def probe(address: str) -> AddressInfo:
        # Only the change address has history: the wallet spent everything from
        # the receive branch and holds the remainder as change.
        hit = address == change_address
        return AddressInfo(has_history=hit, confirmed=900_000 if hit else 0, pending=0)

    records = scan_account(
        derive_address=lambda p: a.derive_address(MNEMONIC, p),
        probe=probe,
        account=ACCOUNT,
    )
    assert [(path, address) for path, address, _ in records] == [
        (CHANGE_PATH, change_address)
    ]
    assert sum(info.confirmed for _, _, info in records) == 900_000


def test_parse_address_info_confirmed_and_pending():
    from swapsack.chains.btc import parse_address_info

    info = parse_address_info(
        {
            "chain_stats": {
                "funded_txo_sum": 5000,
                "spent_txo_sum": 1000,
                "tx_count": 2,
            },
            "mempool_stats": {
                "funded_txo_sum": 3000,
                "spent_txo_sum": 0,
                "tx_count": 1,
            },
        }
    )
    assert info.confirmed == 4000
    assert info.pending == 3000
    assert info.has_history is True


def test_parse_address_info_unused():
    from swapsack.chains.btc import parse_address_info

    info = parse_address_info(
        {
            "chain_stats": {"funded_txo_sum": 0, "spent_txo_sum": 0, "tx_count": 0},
            "mempool_stats": {"funded_txo_sum": 0, "spent_txo_sum": 0, "tx_count": 0},
        }
    )
    assert info.has_history is False
    assert info.confirmed == 0
    assert info.pending == 0


def _quote(memo, *, inbound=VAULT, expiry=9_999_999_999, min_in=1000):
    from swapsack.thorchain import Quote, SwapFees

    return Quote(
        inbound_address=inbound,
        expected_amount_out=6768430,
        memo=memo,
        fees=SwapFees("ETH.ETH", 15820, 0, 13590, 29410, 19, 43),
        recommended_min_amount_in=min_in,
        expiry=expiry,
        dust_threshold=1000,
        recommended_gas_rate=4,
        gas_rate_units="satsperbyte",
        router=None,
        max_streaming_quantity=1,
        streaming_swap_blocks=1,
        total_swap_seconds=600,
        raw={},
    )


def test_btc_build_and_verify_clean():
    from swapsack.swap import SwapRequest

    a = BtcAdapter()
    addr = a.derive_address(MNEMONIC, PATH)
    utxos = [Utxo(txid="aa" * 32, vout=0, value=200000, address=addr, path=PATH)]
    dest = "0x1111111111111111111111111111111111111111"
    request = SwapRequest(
        from_asset="BTC.BTC", to_asset="ETH.ETH", amount=178100, destination=dest
    )
    prepared = a.build_and_verify(
        quote=_quote(f"=:e:{dest}:6700000"),
        request=request,
        now=0,
        mnemonic=MNEMONIC,
        scanned_utxos=utxos,
        fee_rate=2,
        change_address=addr,
        max_fee=100000,
    )
    assert prepared.problems == []


def test_btc_build_and_verify_flags_wrong_destination():
    from swapsack.swap import SwapRequest

    a = BtcAdapter()
    addr = a.derive_address(MNEMONIC, PATH)
    utxos = [Utxo(txid="aa" * 32, vout=0, value=200000, address=addr, path=PATH)]
    request = SwapRequest(
        from_asset="BTC.BTC", to_asset="ETH.ETH", amount=178100, destination="0xmine"
    )
    prepared = a.build_and_verify(
        quote=_quote("=:e:0xsomeoneelse"),
        request=request,
        now=0,
        mnemonic=MNEMONIC,
        scanned_utxos=utxos,
        fee_rate=2,
        change_address=addr,
        max_fee=100000,
    )
    assert not prepared.safe


def test_btc_derivation_honors_bip39_passphrase():
    base = BtcAdapter().derive_address(MNEMONIC)
    withpw = BtcAdapter(bip39_passphrase="extra-word").derive_address(MNEMONIC)
    assert withpw != base
    # Empty passphrase == no passphrase: a v1 wallet keeps its addresses.
    assert BtcAdapter(bip39_passphrase="").derive_address(MNEMONIC) == base


# --- on-chain transaction summary (what `status` reports for a txid) ---------


def test_parse_tx_summary_reads_a_partial_send(esplora_tx_partial_send):
    from swapsack.chains.btc import parse_tx_summary

    tx = parse_tx_summary(esplora_tx_partial_send)
    assert tx.confirmed is True
    assert tx.block_height == 959260
    assert tx.fee == 160
    assert tx.total_in == 2_010_000
    assert tx.total_out == 2_009_840
    # Inputs + outputs + fee must balance, or we are misreporting a spend.
    assert tx.total_in == tx.total_out + tx.fee
    assert [(o.address, o.value) for o in tx.outputs] == [
        ("1Recipient", 1_527_000),
        ("bc1qchange", 482_840),
    ]
    assert [(i.address, i.value) for i in tx.inputs] == [("bc1qspender", 2_010_000)]
    # vsize drives the fee rate: weight 561 -> ceil(561/4) = 141 vB.
    assert tx.vsize == 141
    assert round(tx.fee_rate, 2) == round(160 / 141, 2)


def test_parse_tx_summary_handles_unconfirmed_and_op_return(esplora_tx_partial_send):
    from swapsack.chains.btc import parse_tx_summary

    payload = {
        **esplora_tx_partial_send,
        "status": {"confirmed": False},
        "vout": [
            *esplora_tx_partial_send["vout"],
            {"scriptpubkey_type": "op_return", "value": 0},
        ],
    }
    tx = parse_tx_summary(payload)
    assert tx.confirmed is False and tx.block_height is None
    # An OP_RETURN (a swap memo) carries no address but must not be dropped:
    # its presence is what distinguishes a swap deposit from a plain send.
    assert tx.outputs[-1].address is None
    assert tx.outputs[-1].op_return is True


def test_built_tx_signals_bip125_rbf():
    """Every input must opt in to Replace-By-Fee (nSequence 0xfffffffd).

    Without it a stuck low-fee tx cannot be fee-bumped (the wallet targets a
    handful of blocks by default, so this is a real risk), and standard-policy
    nodes reject a replacement outright. It is what `swapsack bump` relies on;
    see the replacement tests at the bottom of this file.
    """
    a = BtcAdapter()
    p0, p1 = "m/84'/0'/0'/0/0", "m/84'/0'/0'/0/1"
    a0, a1 = a.derive_address(MNEMONIC, p0), a.derive_address(MNEMONIC, p1)
    utxos = [
        Utxo(txid="aa" * 32, vout=0, value=120000, address=a0, path=p0),
        Utxo(txid="bb" * 32, vout=0, value=120000, address=a1, path=p1),
    ]
    built = a.build_unsigned_swap(
        mnemonic=MNEMONIC,
        utxos=utxos,
        vault_address=VAULT,
        amount=178100,
        memo=MEMO,
        fee_rate=2,
    )
    assert built.tx.inputs, "expected at least one input"
    for inp in built.tx.inputs:
        assert inp.sequence == 0xFFFFFFFD
        assert inp.sequence < 0xFFFFFFFE  # BIP125 opt-in threshold
    # RBF signalling must not break signing/verification.
    (raw_hex,) = a.sign(built)
    assert built.tx.verify() is True
    # What actually relays is the serialization, not the attribute above, so
    # read the sequence back out of the signed bytes. nLockTime must still be 0:
    # 0xfffffffd is chosen precisely to signal RBF while leaving locktime usable.
    from bitcoinlib.transactions import Transaction

    reparsed = Transaction.parse_hex(raw_hex, strict=False)
    assert len(reparsed.inputs) == len(built.tx.inputs)
    for inp in reparsed.inputs:
        assert inp.sequence == 0xFFFFFFFD
    assert reparsed.locktime == 0


# --- binary memos -----------------------------------------------------------

# A Chainflip vault-swap payload is SCALE bytes, not text: it must reach the
# OP_RETURN byte-exact, and .encode() on a str would mangle it.
BINARY_MEMO = bytes.fromhex(
    "0101000000000000000000000000000000000000dead"
    "640000002cf61a24a2290000000000000000ff01000200000000"
)


def _build_with_memo(memo):
    a = BtcAdapter()
    addr = a.derive_address(MNEMONIC, PATH)
    utxos = [Utxo(txid="aa" * 32, vout=0, value=200000, address=addr, path=PATH)]
    return (
        a,
        addr,
        a.build_unsigned_swap(
            mnemonic=MNEMONIC,
            utxos=utxos,
            vault_address=VAULT,
            amount=178100,
            memo=memo,
            fee_rate=2,
        ),
    )


def test_binary_memo_reaches_the_op_return_byte_exact():
    _, _, built = _build_with_memo(BINARY_MEMO)
    op_returns = [o for o in built.outputs if o.op_return_data is not None]
    assert len(op_returns) == 1
    assert op_returns[0].op_return_data == BINARY_MEMO


def test_binary_memo_built_swap_passes_the_gate():
    _, addr, built = _build_with_memo(BINARY_MEMO)
    plan = SwapPlan(
        inbound_address=VAULT,
        amount=178100,
        memo=BINARY_MEMO,
        expiry=9_999_999_999,
    )
    assert (
        verify_btc_swap(
            built.outputs,
            fee=built.fee,
            plan=plan,
            owned_addresses={addr, built.change_address},
            now=0,
            max_fee=100_000,
        )
        == []
    )


def test_binary_memo_is_sized_like_a_text_memo_of_the_same_length():
    # The fee estimate keys off the memo length; bytes and str of equal length
    # must cost the same, or a binary swap underpays its fee.
    _, _, from_bytes = _build_with_memo(BINARY_MEMO)
    _, _, from_text = _build_with_memo("x" * len(BINARY_MEMO))
    assert from_bytes.fee == from_text.fee


def test_the_three_outputs_are_in_chainflips_required_order():
    # Chainflip vault swaps require exactly: pay the vault, the nulldata
    # OP_RETURN, then change (which doubles as the refund address).
    _, _, built = _build_with_memo(BINARY_MEMO)
    assert [o.address == VAULT for o in built.outputs][0] is True
    assert built.outputs[1].op_return_data == BINARY_MEMO
    assert built.outputs[2].address == built.change_address


# --- unconfirmed inputs: opt-in spending, with a CPFP surcharge ---

ESPLORA_UTXOS = [
    {
        "txid": "cc" * 32,
        "vout": 1,
        "value": 150_000,
        "status": {"confirmed": True, "block_height": 959260},
    },
    {
        "txid": "dd" * 32,
        "vout": 0,
        "value": 50_000,
        "status": {"confirmed": False},
    },
]


def _utxo_adapter(monkeypatch) -> BtcAdapter:
    class FakeResp:
        def raise_for_status(self):
            pass

        def json(self):
            return ESPLORA_UTXOS

    a = BtcAdapter()
    a._session = FakeSession(FakeResp())
    return a


def test_fetch_utxos_excludes_unconfirmed_by_default(monkeypatch):
    utxos = _utxo_adapter(monkeypatch).fetch_utxos("bc1qowned")
    assert [(u.txid, u.value, u.confirmed) for u in utxos] == [
        ("cc" * 32, 150_000, True)
    ]


def test_fetch_utxos_can_include_unconfirmed_and_marks_them(monkeypatch):
    utxos = _utxo_adapter(monkeypatch).fetch_utxos(
        "bc1qowned", include_unconfirmed=True
    )
    assert [(u.value, u.confirmed) for u in utxos] == [
        (150_000, True),
        (50_000, False),
    ]


def _parent(fee: int, vsize: int, confirmed: bool = False):
    from swapsack.chains.btc import TxSummary

    return TxSummary(
        txid="dd" * 32,
        confirmed=confirmed,
        block_height=None,
        fee=fee,
        vsize=vsize,
        inputs=(),
        outputs=(),
    )


def test_cpfp_deficits_price_the_unconfirmed_parents_shortfall(monkeypatch):
    a = BtcAdapter()
    monkeypatch.setattr(a, "fetch_tx", lambda txid: _parent(fee=200, vsize=200))
    utxos = [
        Utxo(txid="cc" * 32, vout=1, value=150_000, address="bc1qowned"),
        Utxo(
            txid="dd" * 32,
            vout=0,
            value=50_000,
            address="bc1qowned",
            confirmed=False,
        ),
    ]
    priced = a.cpfp_deficits(utxos, fee_rate=5)
    # Confirmed input untouched; the unconfirmed one carries 5*200 - 200 = 800.
    assert [u.ancestor_deficit for u in priced] == [0, 800]


def test_cpfp_deficits_record_who_funded_the_parent(monkeypatch):
    """The parent's input addresses tell our own change from someone else's tx."""
    from swapsack.chains.base import TxEntry

    a = BtcAdapter()
    parent = dataclasses.replace(
        _parent(fee=200, vsize=200),
        inputs=(
            TxEntry(value=1, address="bc1qowned"),
            TxEntry(value=2, address=None),
        ),
    )
    monkeypatch.setattr(a, "fetch_tx", lambda txid: parent)
    utxos = [
        Utxo(txid="cc" * 32, vout=1, value=150_000, address="bc1qowned"),
        Utxo(txid="dd" * 32, vout=0, value=5, address="bc1qowned", confirmed=False),
    ]
    priced = a.cpfp_deficits(utxos, fee_rate=5)
    assert priced[0].parent_input_addresses is None  # confirmed: nothing looked up
    assert priced[1].parent_input_addresses == ("bc1qowned", None)


def test_cpfp_deficits_charge_nothing_for_a_parent_that_just_confirmed(monkeypatch):
    a = BtcAdapter()
    monkeypatch.setattr(
        a, "fetch_tx", lambda txid: _parent(fee=200, vsize=200, confirmed=True)
    )
    utxo = Utxo(
        txid="dd" * 32, vout=0, value=50_000, address="bc1qowned", confirmed=False
    )
    assert a.cpfp_deficits([utxo], fee_rate=5)[0].ancestor_deficit == 0


def test_cpfp_deficits_fetch_a_shared_parent_once(monkeypatch):
    a = BtcAdapter()
    calls = []

    def fake_fetch(txid):
        calls.append(txid)
        return _parent(fee=200, vsize=200)

    monkeypatch.setattr(a, "fetch_tx", fake_fetch)
    utxos = [
        Utxo(txid="dd" * 32, vout=n, value=50_000, address="bc1qowned", confirmed=False)
        for n in (0, 1)
    ]
    priced = a.cpfp_deficits(utxos, fee_rate=5)
    assert calls == ["dd" * 32]
    # Both carry it; cpfp_surcharge dedupes by txid so the parent is paid once.
    assert [u.ancestor_deficit for u in priced] == [800, 800]


def test_cpfp_deficits_refuse_an_unpriceable_parent(monkeypatch):
    a = BtcAdapter()
    monkeypatch.setattr(a, "fetch_tx", lambda txid: None)
    utxo = Utxo(
        txid="dd" * 32, vout=0, value=50_000, address="bc1qowned", confirmed=False
    )
    with pytest.raises(RuntimeError, match="cannot price"):
        a.cpfp_deficits([utxo], fee_rate=5)


def test_a_spend_of_an_unconfirmed_input_carries_the_surcharge_to_the_chain():
    """End to end: the parent's shortfall reaches the transaction's real fee."""
    a = BtcAdapter()
    addr = a.derive_address(MNEMONIC, PATH)
    recipient = a.derive_address(MNEMONIC, "m/84'/0'/0'/0/9")

    def prepared_with(utxo):
        return a.build_and_verify_send(
            recipient=recipient,
            amount=100_000,
            now=0,
            mnemonic=MNEMONIC,
            scanned_utxos=[utxo],
            fee_rate=2,
            change_address=addr,
            max_fee=100_000,
        )

    base = Utxo(txid="aa" * 32, vout=0, value=200_000, address=addr, path=PATH)
    plain = prepared_with(base)
    lifted = prepared_with(
        dataclasses.replace(base, confirmed=False, ancestor_deficit=800)
    )
    assert lifted.built.fee == plain.built.fee + 800
    assert lifted.problems == []
    # The extra fee comes out of the change, never out of the recipient's output.
    pays = [o for o in lifted.built.outputs if o.address == recipient]
    assert len(pays) == 1 and pays[0].value == 100_000
    assert a.sign(lifted.built) and lifted.built.tx.verify() is True


def test_esplora_reads_give_up_early_and_name_an_alternative():
    # blockstream.info answers in ~0.5 s when it answers at all, and a stalled
    # read never recovers: waiting the full write timeout on one is pure delay
    # (measured 2026-08-28: ~1 request in 20 black-holed, curl included).
    a = BtcAdapter()
    assert a._read_timeout < a._timeout
    # And when every endpoint has failed, the error says where else to look.
    assert "--esplora" in a._hint


def test_two_default_endpoints_so_one_going_quiet_is_survivable():
    a = BtcAdapter()
    assert a._candidates == (
        "https://blockstream.info/api",
        "https://mempool.space/api",
    )
    # The pinned one is what a broadcast goes to, and what `esplora_url` reports.
    assert a.esplora_url == "https://blockstream.info/api"


def test_naming_an_endpoint_turns_the_fallback_off():
    # --esplora / $SWAPSACK_ESPLORA is a deliberate choice of operator (or a
    # self-hosted instance): never silently ask a second one about the wallet's
    # addresses behind the user's back.
    a = BtcAdapter("https://my-own-instance.example/api/")
    assert a._candidates == ("https://my-own-instance.example/api",)


# --- rebuilding a fee-bumped replacement (RBF) ------------------------------
#
# The planner (tests/test_rbf.py) decides what the replacement must look like;
# these cover the half that turns that plan into a signable transaction and puts
# it back through the same verify gate a first-time spend goes through.


def _stuck_deposit(memo=MEMO):
    """A mempool swap deposit from this wallet, as Esplora would report it."""
    a = BtcAdapter()
    spend_path, change_path = "m/84'/0'/0'/0/0", "m/84'/0'/0'/1/0"
    spender = a.derive_address(MNEMONIC, spend_path)
    change = a.derive_address(MNEMONIC, change_path)
    vout = [
        {
            "scriptpubkey_type": "v0_p2wpkh",
            "scriptpubkey_address": VAULT,
            "value": 1_000_000,
        }
    ]
    if memo is not None:
        payload = memo.encode() if isinstance(memo, str) else memo
        vout.append(
            {
                "scriptpubkey": (b"\x6a" + bytes([len(payload)]) + payload).hex(),
                "scriptpubkey_type": "op_return",
                "value": 0,
            }
        )
    vout.append(
        {
            "scriptpubkey_type": "v0_p2wpkh",
            "scriptpubkey_address": change,
            "value": 100_000,
        }
    )
    payload = {
        "txid": "cc" * 32,
        "weight": 1000,  # -> 250 vB
        "fee": 250,  # -> 1 sat/vB, stuck
        "status": {"confirmed": False},
        "vin": [
            {
                "txid": "dd" * 32,
                "vout": 1,
                "sequence": 0xFFFFFFFD,
                "prevout": {
                    "scriptpubkey_type": "v0_p2wpkh",
                    "scriptpubkey_address": spender,
                    "value": 1_100_250,
                },
            }
        ],
        "vout": vout,
    }
    owned = {spender: spend_path, change: change_path}
    return a, payload, owned, change


def _plan_bump(fee_rate=10.0, memo=MEMO):
    from swapsack.chains.btc import parse_tx_summary
    from swapsack.chains.rbf import plan_replacement

    a, payload, owned, change = _stuck_deposit(memo)
    plan = plan_replacement(
        parse_tx_summary(payload),
        owned=owned,
        change_prefix="m/84'/0'/0'/1/",
        fee_rate=fee_rate,
    )
    return a, plan, change


def test_replacement_passes_the_verify_gate_and_signs():
    """A bump is a second irreversible spend: it goes through the same gate.

    Hand-rolling a replacement outside the gate is the one thing this must never
    do — the gate is what proves the rebuild did not drift off the vault output
    or mangle the memo.
    """
    a, plan, _ = _plan_bump()
    prepared = a.build_and_verify_replacement(
        mnemonic=MNEMONIC, replacement=plan, now=1_700_000_000, max_fee=50_000
    )
    assert prepared.problems == []
    assert prepared.built.fee == 2500
    (raw_hex,) = a.sign(prepared.built)
    assert prepared.built.tx.verify() is True
    assert raw_hex


def test_replacement_respends_the_same_outpoints_and_still_signals_rbf():
    """Same inputs is what makes it a replacement; still signalling allows another."""
    a, plan, _ = _plan_bump()
    prepared = a.build_and_verify_replacement(
        mnemonic=MNEMONIC, replacement=plan, now=1_700_000_000, max_fee=50_000
    )
    inputs = prepared.built.tx.inputs
    assert [(i.prev_txid.hex(), i.output_n_int) for i in inputs] == [("dd" * 32, 1)]
    assert all(i.sequence == 0xFFFFFFFD for i in inputs)


def test_replacement_moves_only_the_change_output():
    """The vault amount and the memo bytes are what the protocol matched on."""
    a, plan, change = _plan_bump()
    prepared = a.build_and_verify_replacement(
        mnemonic=MNEMONIC, replacement=plan, now=1_700_000_000, max_fee=50_000
    )
    assert [(o.address, o.value) for o in prepared.built.outputs] == [
        (VAULT, 1_000_000),
        (None, 0),
        (change, 97_750),
    ]
    assert prepared.built.outputs[1].op_return_data == MEMO.encode()


def test_replacement_of_a_plain_send_is_gated_as_a_send():
    """No memo means the send gate, which refuses an OP_RETURN outright."""
    a, plan, change = _plan_bump(memo=None)
    prepared = a.build_and_verify_replacement(
        mnemonic=MNEMONIC, replacement=plan, now=1_700_000_000, max_fee=50_000
    )
    assert prepared.problems == []
    assert [(o.address, o.value) for o in prepared.built.outputs] == [
        (VAULT, 1_000_000),
        (change, 97_750),
    ]


def test_replacement_checks_the_destination_it_is_given():
    """`--dest` re-binds the payout the quote named, by parsing the memo back."""
    a, plan, _ = _plan_bump()
    prepared = a.build_and_verify_replacement(
        mnemonic=MNEMONIC,
        replacement=plan,
        now=1_700_000_000,
        max_fee=50_000,
        destination="0x1111111111111111111111111111111111111111",
    )
    assert prepared.problems == []


def test_replacement_is_refused_when_the_memo_pays_someone_else():
    a, plan, _ = _plan_bump()
    prepared = a.build_and_verify_replacement(
        mnemonic=MNEMONIC,
        replacement=plan,
        now=1_700_000_000,
        max_fee=50_000,
        destination="0x2222222222222222222222222222222222222222",
    )
    assert any("destination" in p for p in prepared.problems)


def test_replacement_destination_check_wants_the_whole_address():
    """A prefix is a substring of the memo, but it is not the destination."""
    a, plan, _ = _plan_bump()
    prepared = a.build_and_verify_replacement(
        mnemonic=MNEMONIC,
        replacement=plan,
        now=1_700_000_000,
        max_fee=50_000,
        destination="0x1111",
    )
    assert any("destination" in p for p in prepared.problems)


def test_replacement_of_a_plain_send_checks_the_destination_as_the_payee():
    a, plan, _ = _plan_bump(memo=None)
    ok = a.build_and_verify_replacement(
        mnemonic=MNEMONIC,
        replacement=plan,
        now=1_700_000_000,
        max_fee=50_000,
        destination=VAULT,
    )
    assert ok.problems == []
    wrong = a.build_and_verify_replacement(
        mnemonic=MNEMONIC,
        replacement=plan,
        now=1_700_000_000,
        max_fee=50_000,
        destination="bc1qxy2kgdygjrsqtzq2n0yrf2493p83kkfjhx0wlh",
    )
    assert any("destination" in p for p in wrong.problems)


def test_replacement_is_refused_when_it_blows_past_max_fee():
    """--max-fee guards the bump exactly as it guards the original spend."""
    a, plan, _ = _plan_bump()
    prepared = a.build_and_verify_replacement(
        mnemonic=MNEMONIC, replacement=plan, now=1_700_000_000, max_fee=1000
    )
    assert any("max_fee" in p for p in prepared.problems)


def test_replacement_plan_outlasts_the_confirmation_prompt():
    """The CLI re-checks `plan.expiry` between printing and broadcasting.

    There is no quote here to expire, so a placeholder that lapses while the
    user reads the summary would abort every interactive bump with a
    "quote expired" that means nothing.
    """
    a, plan, _ = _plan_bump()
    now = 1_700_000_000
    prepared = a.build_and_verify_replacement(
        mnemonic=MNEMONIC, replacement=plan, now=now, max_fee=50_000
    )
    assert prepared.plan.expiry >= now + 600


# --- address transaction history (Esplora paging) ----------------------------


def _esplora_tx(txid: str, *, height: int | None, to: str, value: int = 1000) -> dict:
    status = (
        {"confirmed": True, "block_height": height, "block_time": 1_756_000_000}
        if height is not None
        else {"confirmed": False}
    )
    return {
        "txid": txid,
        "weight": 400,
        "fee": 100,
        "status": status,
        "vin": [],
        "vout": [
            {
                "scriptpubkey_type": "v0_p2wpkh",
                "scriptpubkey_address": to,
                "value": value,
            }
        ],
    }


class _Page:
    def __init__(self, payload):
        self.payload = payload
        self.status_code = 200

    def raise_for_status(self):
        pass

    def json(self):
        return self.payload


def test_address_txs_pages_until_a_page_brings_no_new_confirmed_tx():
    """Esplora hands out 25 confirmed transactions at a time.

    The walk must not stop at the first page: an address whose spend is 30
    transactions back would then be reported as still holding the money.
    """
    first = [
        _esplora_tx(f"{i:02x}" * 32, height=900_000 - i, to="bc1qowned")
        for i in range(3)
    ]
    second = [
        _esplora_tx(f"{i:02x}" * 32, height=899_000 - i, to="bc1qowned")
        for i in range(3, 5)
    ]
    a = BtcAdapter()
    a._session = FakeSession(_Page(first), _Page(second), _Page([]))
    result = a.address_txs("bc1qowned")

    assert [t.txid for t in result.transactions] == [f"{i:02x}" * 32 for i in range(5)]
    assert result.truncated is False
    # Page 2 and 3 must ask from the last *confirmed* txid seen so far.
    assert a._session.gets[1].endswith(f"/txs/chain/{'02' * 32}")
    assert a._session.gets[2].endswith(f"/txs/chain/{'04' * 32}")


def test_address_txs_does_not_page_from_an_unconfirmed_txid():
    """The first page carries mempool transactions too, and ``/txs/chain`` only
    understands a *confirmed* cursor — paging from a mempool txid restarts the
    walk and loops forever."""
    page = [
        _esplora_tx("ff" * 32, height=None, to="bc1qowned"),
        _esplora_tx("aa" * 32, height=900_000, to="bc1qowned"),
    ]
    a = BtcAdapter()
    a._session = FakeSession(_Page(page), _Page([]))
    a.address_txs("bc1qowned")
    assert a._session.gets[1].endswith(f"/txs/chain/{'aa' * 32}")


def test_address_txs_stops_at_the_cap_and_says_it_was_truncated():
    page = [
        _esplora_tx(f"{i:04x}" * 16, height=900_000 - i, to="bc1qowned")
        for i in range(4)
    ]
    a = BtcAdapter()
    a._session = FakeSession(_Page(page))
    result = a.address_txs("bc1qowned", limit=3)
    assert len(result.transactions) == 3
    assert result.truncated is True


def test_address_txs_stops_when_a_page_repeats_instead_of_paging_forever():
    """An explorer that does not honour the cursor answers with the same page
    again. Deduplicating alone would leave the walk spinning; a page that brings
    nothing new has to end it."""
    tx = _esplora_tx("ab" * 32, height=900_000, to="bc1qowned")
    a = BtcAdapter()
    a._session = FakeSession(_Page([tx]), _Page([tx]))
    result = a.address_txs("bc1qowned")
    assert [t.txid for t in result.transactions] == ["ab" * 32]
    assert len(a._session.gets) == 2


def test_address_txs_of_an_unused_address_is_empty_not_an_error():
    a = BtcAdapter()
    a._session = FakeSession(_Page([]))
    result = a.address_txs("bc1qfresh")
    assert result.transactions == [] and result.truncated is False


def test_parse_tx_summary_keeps_the_block_time():
    """A listing dated by block height alone is unreadable; the explorer already
    hands us the timestamp."""
    from swapsack.chains.btc import parse_tx_summary

    tx = parse_tx_summary(_esplora_tx("cd" * 32, height=900_000, to="bc1qowned"))
    assert tx.block_time == 1_756_000_000
    unconfirmed = parse_tx_summary(_esplora_tx("ce" * 32, height=None, to="x"))
    assert unconfirmed.block_time is None


# --- fee-rate estimate -------------------------------------------------------

ESPLORA_A = "https://esplora-a.invalid/api"
ESPLORA_B = "https://esplora-b.invalid/api"


class _Estimates:
    """An Esplora ``fee-estimates`` answer: what fetch_fee_rate reads of it."""

    status_code = 200

    def __init__(self, estimates: dict[str, float]) -> None:
        self._estimates = estimates

    def json(self) -> dict[str, float]:
        return self._estimates

    def raise_for_status(self) -> None:
        pass


def _fee_adapter(*outcomes: object) -> tuple[BtcAdapter, FakeSession]:
    adapter = BtcAdapter([ESPLORA_A, ESPLORA_B])
    session = FakeSession(*outcomes)
    adapter._session = session  # type: ignore[assignment]
    return adapter, session


def test_fee_rate_takes_the_higher_of_two_esploras(no_sleep):
    # Seen 2026-11-26: Blockstream answered 0.129 sat/vB for 4 blocks while
    # mempool.space said 5.5, and an LP withdraw built on the former sat in
    # the mempool. One explorer's estimate is not to be trusted on its own.
    adapter, session = _fee_adapter(
        _Estimates({"3": 6.5, "4": 0.129, "6": 0.1}),
        _Estimates({"3": 6.0, "4": 5.5, "6": 4.0}),
    )
    assert adapter.fetch_fee_rate(4) == 5.5
    assert session.gets == [f"{ESPLORA_A}/fee-estimates", f"{ESPLORA_B}/fee-estimates"]


def test_fee_rate_survives_the_second_opinion_failing(no_sleep, capsys):
    import niquests

    adapter, _ = _fee_adapter(
        _Estimates({"2": 3.0}), niquests.exceptions.ReadTimeout("stalled")
    )
    assert adapter.fetch_fee_rate(2) == 3.0
    # Only the pinned endpoint's answer counts, so the user hears about it.
    assert "esplora-b.invalid" in capsys.readouterr().err


def test_fee_rate_second_opinion_does_not_move_the_pin(no_sleep):
    # The pin is where the wallet's addresses go next; a fee lookup that
    # merely asked another host must not move them there.
    adapter, _ = _fee_adapter(_Estimates({"2": 3.0}), _Estimates({"2": 4.0}))
    adapter.fetch_fee_rate(2)
    assert adapter.base_url == ESPLORA_A


def test_fee_rate_with_a_single_esplora_asks_only_that_one(no_sleep):
    # --esplora names *the* endpoint: no invented second operator.
    adapter = BtcAdapter(ESPLORA_A)
    session = FakeSession(_Estimates({"2": 3.0}))
    adapter._session = session  # type: ignore[assignment]
    assert adapter.fetch_fee_rate(2) == 3.0
    assert session.gets == [f"{ESPLORA_A}/fee-estimates"]


def test_fee_rate_missing_target_falls_back_to_the_highest_rate(no_sleep):
    adapter, _ = _fee_adapter(_Estimates({"1": 9.0, "6": 2.0}), _Estimates({}))
    assert adapter.fetch_fee_rate(2) == 9.0


class _NotJson(_Estimates):
    """A 200 that is not JSON: a maintenance page, a captive portal."""

    def __init__(self) -> None:
        super().__init__({})

    def json(self) -> dict[str, float]:
        import niquests

        raise niquests.exceptions.JSONDecodeError("Expecting value", "<html>", 0)


@pytest.mark.parametrize(
    "garbage", [_NotJson(), _Estimates(["5.0"]), _Estimates({"2": "fast"})]
)  # type: ignore[arg-type]
def test_a_garbled_second_opinion_is_skipped(no_sleep, capsys, garbage):
    # The second host is only asked for an opinion: an answer that is not a
    # fee curve must not kill a send the pinned host could price.
    adapter, _ = _fee_adapter(_Estimates({"2": 3.0}), garbage)
    assert adapter.fetch_fee_rate(2) == 3.0
    assert "esplora-b.invalid" in capsys.readouterr().err


def test_a_host_that_just_failed_is_not_asked_again(no_sleep, capsys):
    import niquests

    # The first host timed out and the call fell over to the second: asking
    # the dead one again for an opinion costs another read timeout.
    stalled = niquests.exceptions.ReadTimeout("stalled")
    adapter, session = _fee_adapter(stalled, _Estimates({"2": 3.0}))
    assert adapter.fetch_fee_rate(2) == 3.0
    assert session.gets == [f"{ESPLORA_A}/fee-estimates", f"{ESPLORA_B}/fee-estimates"]


def test_no_usable_estimate_is_a_readable_network_error(no_sleep):
    from swapsack.net import HTTP_ERRORS

    adapter, _ = _fee_adapter(_Estimates({}), _Estimates({}))
    with pytest.raises(HTTP_ERRORS, match="fee"):
        adapter.fetch_fee_rate(2)
