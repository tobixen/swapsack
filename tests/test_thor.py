"""Tests for the THORChain adapter (native RUNE).

RUNE reuses the shared CosmosAdapter (see test_maya.py / test_cosmos_tx.py for the
protobuf + signing coverage); this module pins the RUNE-specific config: the
``thor1`` derivation (same key as maya, different HRP) against a golden vector,
and the 1e8 balance reporting.
"""

import pytest

pytest.importorskip("bitcoinlib")

from swapsack.chains.thor import ThorAdapter  # noqa: E402
from swapsack.report import balance_row

TEST_MNEMONIC = (
    "abandon abandon abandon abandon abandon abandon abandon "
    "abandon abandon abandon abandon about"
)
# Same account bytes as the maya1 golden vector (coin type 931), HRP "thor".
GOLDEN_THOR_ADDRESS = "thor1gm00vwsfcp48enm4uv9e5dhm37jtd0ye27wrx0"


def test_derive_address_matches_golden_vector():
    assert ThorAdapter().derive_address(TEST_MNEMONIC) == GOLDEN_THOR_ADDRESS


def test_rune_is_1e8_not_1e10():
    # RUNE follows THORChain's standard 1e8 (unlike Maya's 1e10 CACAO).
    assert ThorAdapter.decimals == 8


def test_wallet_balance_reports_rune_at_1e8(monkeypatch):
    adapter = ThorAdapter()
    monkeypatch.setattr(adapter, "fetch_balance", lambda address: 1_250_000_000)
    report = adapter.wallet_balance(TEST_MNEMONIC)
    assert report.symbol == "RUNE"
    assert report.decimals == 8
    assert report.addresses == (GOLDEN_THOR_ADDRESS,)
    assert balance_row(report).amount == pytest.approx(12.5)  # 1_250_000_000 / 1e8


def test_build_and_verify_send_signs_validly_for_rune(monkeypatch):
    import base64
    import hashlib

    from eth_keys import keys

    from swapsack.chains import cosmos_tx

    adapter = ThorAdapter()
    monkeypatch.setattr(adapter, "fetch_account", lambda address: (7, 3))
    monkeypatch.setattr(adapter, "fetch_chain_id", lambda: "thorchain-1")

    prepared = adapter.build_and_verify_send(
        recipient=GOLDEN_THOR_ADDRESS, amount=100_000_000, mnemonic=TEST_MNEMONIC
    )
    assert prepared.problems == []
    decoded = cosmos_tx.decode_msg_send_body(prepared.built.body_bytes)
    assert decoded["denom"] == "rune"
    assert decoded["amount"] == "100000000"

    (tx_b64,) = adapter.sign(prepared.built)
    fields = cosmos_tx._read_fields(base64.b64decode(tx_b64))
    doc = cosmos_tx.sign_doc(fields[1][0], fields[2][0], "thorchain-1", 7)
    digest = hashlib.sha256(doc).digest()
    signer = keys.PrivateKey(prepared.built.private_key).public_key
    recovered = [
        keys.Signature(fields[3][0] + bytes([v])).recover_public_key_from_msg_hash(
            digest
        )
        for v in (0, 1)
    ]
    assert signer in recovered


def test_rune_unit_agrees_with_thorchain_asset_units():
    # Mirror of test_maya's cross-check: RUNE uses the shared 1e8 default.
    from swapsack.chains.thor import RUNE_DECIMALS, ThorAdapter
    from swapsack.thorchain import asset_unit

    assert ThorAdapter.decimals == RUNE_DECIMALS
    assert 10**ThorAdapter.decimals == asset_unit("THOR.RUNE")


def test_default_node_is_not_a_retired_host():
    # The RUNE Cosmos adapter has a single default (no fallback list), so a dead
    # default silently breaks RUNE balance/send. Keep it off the retired hosts.
    from swapsack.chains.thor import DEFAULT_THORNODE

    assert "ninerealms.com" not in DEFAULT_THORNODE
    assert DEFAULT_THORNODE != "https://thornode.thorchain.network"
    assert DEFAULT_THORNODE.startswith("https://")


# --- broadcast waits for the block result ---------------------------------
#
# A THORChain/Maya node accepts a tx into its mempool (BROADCAST_MODE_SYNC,
# code 0) before it runs. A MsgDeposit can then fail inside its block — on
# 2026-11-30 two LP withdraw triggers did, with code 99 "unable to withdraw
# liquidity while chain is halted or paused LP actions" — and the fee is still
# charged. Reporting the mempool acceptance as "BROADCAST" hid that.

TXHASH = "3BCB36A1CBAADAAB15768680663692DC1EE3589A1E6D41E3662BF54F163AC7A3"


class _Resp:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload
        self.text = str(payload)

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


SYNC_OK = _Resp(200, {"tx_response": {"code": 0, "txhash": TXHASH}})
NOT_YET = _Resp(404, {"code": 5, "message": f"tx not found: {TXHASH}"})


def _included(code, raw_log=""):
    return _Resp(
        200,
        {
            "tx_response": {
                "txhash": TXHASH,
                "height": "28899638",
                "code": code,
                "raw_log": raw_log,
            }
        },
    )


@pytest.fixture
def no_wait(monkeypatch):
    import swapsack.chains.cosmos as cosmos
    import swapsack.net as net

    monkeypatch.setattr(cosmos.time, "sleep", lambda s: None)
    monkeypatch.setattr(net.time, "sleep", lambda s: None)


def test_broadcast_waits_for_the_block_and_returns_the_hash(no_wait):
    from conftest import FakeSession

    adapter = ThorAdapter()
    adapter._session = session = FakeSession(SYNC_OK, NOT_YET, _included(0))
    assert adapter.broadcast(["eA=="]) == TXHASH
    assert len(session.posts) == 1
    assert len(session.gets) == 2
    assert session.gets[-1].endswith(f"/cosmos/tx/v1beta1/txs/{TXHASH}")


def test_broadcast_raises_when_the_tx_failed_in_its_block(no_wait):
    from conftest import FakeSession
    from swapsack.swap import BroadcastError, TxFailed

    log = (
        "failed to execute message; message index: 0: unable to withdraw "
        "liquidity while chain is halted or paused LP actions: internal error"
    )
    adapter = ThorAdapter()
    adapter._session = FakeSession(SYNC_OK, _included(99, log))
    with pytest.raises(TxFailed) as exc:
        adapter.broadcast(["eA=="])
    assert isinstance(exc.value, BroadcastError)  # existing handlers catch it
    assert exc.value.txid == TXHASH
    text = str(exc.value)
    assert "code 99" in text and "paused LP actions" in text
    assert "fee" in text  # the user paid for it, and must be told


def test_broadcast_stops_waiting_without_calling_it_a_failure(
    no_wait, monkeypatch, capsys
):
    import itertools

    import swapsack.chains.cosmos as cosmos
    from conftest import FakeSession

    clock = itertools.count(0, 5.0)
    monkeypatch.setattr(cosmos.time, "monotonic", lambda: next(clock))
    adapter = ThorAdapter()
    adapter._session = FakeSession(SYNC_OK, *[NOT_YET] * 50)
    assert adapter.broadcast(["eA=="]) == TXHASH
    assert "not in a block yet" in capsys.readouterr().err


def test_broadcast_wait_survives_an_unreachable_node(no_wait, capsys):
    import niquests

    from conftest import FakeSession

    down = niquests.exceptions.ConnectionError("node gone")
    adapter = ThorAdapter()
    adapter._session = FakeSession(SYNC_OK, *[down] * 50)
    # The tx is out; failing to look it up afterwards is not a failed tx.
    assert adapter.broadcast(["eA=="]) == TXHASH
    assert "could not check" in capsys.readouterr().err


def test_broadcast_wait_gives_up_at_once_on_an_unexpected_status(no_wait, capsys):
    # Only a 404 means "not in a block yet". A node that does not index txs
    # answers otherwise; waiting out the deadline and then claiming the tx
    # "may still fail" would be both slow and wrong.
    from conftest import FakeSession

    adapter = ThorAdapter()
    adapter._session = session = FakeSession(
        SYNC_OK, _Resp(501, {"message": "transaction indexing is disabled"})
    )
    assert adapter.broadcast(["eA=="]) == TXHASH
    assert len(session.gets) == 1  # asked once, not polled to the deadline
    err = capsys.readouterr().err
    assert "could not check" in err and "501" in err


@pytest.mark.parametrize(
    "answer",
    [_Resp(200, {"tx_response": None}), _Resp(200, ValueError("not json"))],
)
def test_broadcast_wait_survives_an_unreadable_answer(no_wait, capsys, answer):
    from conftest import FakeSession

    adapter = ThorAdapter()
    adapter._session = FakeSession(SYNC_OK, answer)
    assert adapter.broadcast(["eA=="]) == TXHASH
    assert "could not check" in capsys.readouterr().err
