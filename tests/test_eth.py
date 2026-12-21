"""Tests for ETH address derivation (destination for BTC->ETH swaps)."""

import pytest

pytest.importorskip("bitcoinlib")

from swapsack.chains.eth import EthAdapter, to_checksum_address  # noqa: E402
from swapsack.report import balance_row

MNEMONIC = (
    "abandon abandon abandon abandon abandon abandon "
    "abandon abandon abandon abandon abandon about"
)


def test_derive_eth_address_matches_vector():
    # m/44'/60'/0'/0/0 for the canonical test mnemonic
    assert EthAdapter().derive_address(MNEMONIC) == (
        "0x9858EfFD232B4033E47d90003D41EC34EcaEda94"
    )


def test_eip55_checksum():
    raw = bytes.fromhex("5aaeb6053f3e94c9b9a09f33669435e7ef1beaed")
    assert to_checksum_address(raw) == "0x5aAeb6053F3E94C9b9A09f33669435E7Ef1BeAed"


VAULT = "0x85034887f6656d610c38ef1710208495791fb146"
BTC_MEMO = "=:BTC.BTC:bc1qexampledest:123"


def _build(nonce=0):
    return EthAdapter().build_unsigned_swap(
        mnemonic=MNEMONIC,
        vault_address=VAULT,
        amount=100000,  # 1e8 units -> 1e15 wei
        memo=BTC_MEMO,
        nonce=nonce,
        gas=60000,
        max_fee_per_gas=20_000_000_000,
        max_priority_fee_per_gas=1_000_000_000,
    )


def test_build_eth_swap_tx_fields():
    built = _build(nonce=3)
    assert built.value == 100000 * 10**10
    assert built.data == "0x" + BTC_MEMO.encode().hex()
    assert built.chain_id == 1
    assert built.to.lower() == VAULT
    assert built.tx["nonce"] == 3
    assert built.fee == 60000 * 20_000_000_000


def test_eth_sign_produces_typed_raw():
    raws = EthAdapter().sign(_build())
    assert len(raws) == 1
    assert raws[0].startswith("0x02")  # EIP-1559 typed transaction


def test_eth_sweep_amount_leaves_gas_reserve():
    from swapsack.chains.eth import eth_sweep_amount

    amount = eth_sweep_amount(10**18, gas=60000, max_fee_per_gas=20_000_000_000)
    expected = (10**18 - 60000 * 20_000_000_000) // 10**10
    assert amount == expected


def test_eth_sweep_amount_insufficient():
    import pytest

    from swapsack.chains.coins import InsufficientFunds
    from swapsack.chains.eth import eth_sweep_amount

    with pytest.raises(InsufficientFunds):
        eth_sweep_amount(1000, gas=60000, max_fee_per_gas=20_000_000_000)


def test_erc20_fetch_token_balance_encodes_and_decodes(monkeypatch):
    adapter = EthAdapter()
    captured = {}

    def fake_rpc(method, params):
        captured["method"] = method
        captured["params"] = params
        return "0x" + (1_234_567).to_bytes(32, "big").hex()

    monkeypatch.setattr(adapter, "_rpc", fake_rpc)
    token = "0xdAC17F958D2ee523a2206206994597C13D831ec7"
    owner = "0x9858EfFD232B4033E47d90003D41EC34EcaEda94"
    assert adapter.fetch_token_balance(token, owner) == 1_234_567
    assert captured["method"] == "eth_call"
    call = captured["params"][0]
    assert call["to"].lower() == token.lower()
    # balanceOf(address) selector + the 20-byte owner left-padded to 32 bytes.
    assert call["data"] == "0x70a08231" + "0" * 24 + owner[2:].lower()


def test_eth_token_balances_report_tracked_tokens(monkeypatch):
    adapter = EthAdapter()
    monkeypatch.setattr(
        adapter, "fetch_token_balance", lambda token, address: 2_500_000
    )
    reports = adapter.token_balances(MNEMONIC)
    assert [r.symbol for r in reports] == ["USDT-ETH", "USDC-ETH"]
    assert all(r.decimals == 6 and r.confirmed == 2_500_000 for r in reports)
    assert balance_row(reports[0]).amount == pytest.approx(2.5)
    assert balance_row(reports[1]).amount == pytest.approx(2.5)


def test_eth_build_and_verify_clean():
    from swapsack.swap import SwapRequest
    from swapsack.thorchain import Quote, SwapFees

    a = EthAdapter()
    dest = "bc1qexampledest"
    quote = Quote(
        inbound_address=VAULT,
        expected_amount_out=170000,
        memo=f"=:b:{dest}",
        fees=SwapFees("BTC.BTC", 1058, 0, 500, 1558, 20, 50),
        recommended_min_amount_in=1000,
        expiry=9_999_999_999,
        dust_threshold=1000,
        recommended_gas_rate=15,
        gas_rate_units="gwei",
        router=None,
        max_streaming_quantity=1,
        streaming_swap_blocks=1,
        total_swap_seconds=30,
        raw={},
    )
    request = SwapRequest(
        from_asset="ETH.ETH", to_asset="BTC.BTC", amount=100000, destination=dest
    )
    prepared = a.build_and_verify(
        quote=quote,
        request=request,
        now=0,
        mnemonic=MNEMONIC,
        nonce=0,
        gas=60000,
        max_fee_per_gas=20_000_000_000,
        max_priority_fee_per_gas=1_000_000_000,
        max_fee_wei=10**17,
    )
    assert prepared.problems == []


def _eth_token_quote(memo, *, expiry=9_999_999_999):
    from swapsack.thorchain import Quote, SwapFees

    return Quote(
        inbound_address="0xe3536ba9559966c357f551ceccccf38b533aa171",
        expected_amount_out=24556,
        memo=memo,
        fees=SwapFees("BTC.BTC", 1058, 0, 500, 1558, 20, 50),
        recommended_min_amount_in=1,
        expiry=expiry,
        dust_threshold=0,
        recommended_gas_rate=15,
        gas_rate_units="gwei",
        router="0xD37BbE5744D730a1d98d8DC97c42F0Ca46aD7146",
        max_streaming_quantity=1,
        streaming_swap_blocks=1,
        total_swap_seconds=30,
        raw={},
    )


USDT_ASSET = "ETH.USDT-0xdAC17F958D2ee523a2206206994597C13D831ec7"


def _build_usdt(dest="bc1qexampledest", amount=500_000_000):
    from swapsack.swap import SwapRequest

    request = SwapRequest(
        from_asset=USDT_ASSET, to_asset="BTC.BTC", amount=amount, destination=dest
    )
    return EthAdapter().build_token_swap(
        mnemonic=MNEMONIC,
        request=request,
        quote=_eth_token_quote(f"=:b:{dest}"),
        nonce=7,
        max_fee_per_gas=20_000_000_000,
        max_priority_fee_per_gas=1_000_000_000,
        decimals=6,
    )


def test_eth_token_build_amounts_and_nonces():
    built = _build_usdt()
    assert built.native_amount == 5_000_000  # 5e8 thorchain units -> 5 USDT (6 dec)
    assert built.approve_tx["nonce"] == 7
    assert built.deposit_tx["nonce"] == 8
    assert built.approve_tx["to"].lower().endswith("831ec7")  # token contract
    assert built.deposit_tx["to"].lower().endswith("ad7146")  # router
    assert len(built.txs) == 2


# --- plain external send (no swap / memo / router) ---------------------------

SEND_RECIPIENT = "0x1111111111111111111111111111111111111111"
_MAX_FEE_WEI = 10**16


def _send_kwargs(**over):
    kw = dict(
        recipient=SEND_RECIPIENT,
        amount=100_000,  # 1e8 units -> 0.001 ETH
        asset="ETH.ETH",
        mnemonic=MNEMONIC,
        nonce=3,
        max_fee_per_gas=20_000_000_000,
        max_priority_fee_per_gas=1_000_000_000,
        max_fee_wei=_MAX_FEE_WEI,
    )
    kw.update(over)
    return kw


def test_eth_native_send_clean():
    prepared = EthAdapter().build_and_verify_send(**_send_kwargs())
    assert prepared.problems == []
    built = prepared.built
    assert built.to.lower() == SEND_RECIPIENT
    assert built.value == 100_000 * 10**10  # 0.001 ETH in wei
    assert built.data == "0x"  # a plain send carries NO calldata
    assert built.tx["nonce"] == 3
    assert built.gas == 21000


def test_eth_token_send_transfers_to_recipient():
    from swapsack.chains.eth import TRANSFER_SELECTOR, _decode_call

    prepared = EthAdapter().build_and_verify_send(
        **_send_kwargs(asset=USDT_ASSET, amount=250_000_000)  # 2.5 USDT
    )
    assert prepared.problems == []
    built = prepared.built
    assert built.value == 0
    assert built.to.lower().endswith("831ec7")  # tx targets the token contract
    recipient, amount = _decode_call(
        built.data, TRANSFER_SELECTOR, ["address", "uint256"]
    )
    assert recipient.lower() == SEND_RECIPIENT
    assert amount == 2_500_000  # 2.5 USDT at 6 decimals


def test_eth_native_send_fee_ceiling_blocks():
    prepared = EthAdapter().build_and_verify_send(**_send_kwargs(max_fee_wei=1))
    assert any("fee" in p for p in prepared.problems)


def test_eth_chain_id_is_configurable_for_testnet():
    # A Sepolia adapter must sign for chain id 11155111, and the gate must accept
    # it (plan.chain_id follows the adapter, not a hardcoded mainnet 1).
    sepolia = EthAdapter(chain_id=11155111)
    prepared = sepolia.build_and_verify_send(**_send_kwargs())
    assert prepared.problems == []
    assert prepared.built.chain_id == 11155111
    assert prepared.built.tx["chainId"] == 11155111
    # Default stays mainnet.
    assert EthAdapter().chain_id == 1


def test_eth_token_verify_clean():
    from swapsack.chains.eth import verify_eth_token_swap

    built = _build_usdt()
    problems = verify_eth_token_swap(
        built=built, destination="bc1qexampledest", now=0, max_fee_wei=10**18
    )
    assert problems == []


def test_eth_token_deposit_honours_configured_chain_id():
    # A Sepolia adapter must sign token txs for its own chain id too — a
    # hardcoded mainnet 1 would emit a validly-signed *mainnet* transaction —
    # and the gate must accept the adapter's chain id, not a constant.
    from swapsack.chains.eth import verify_eth_token_swap
    from swapsack.swap import SwapRequest

    request = SwapRequest(
        from_asset=USDT_ASSET,
        to_asset="BTC.BTC",
        amount=500_000_000,
        destination="bc1qexampledest",
    )
    built = EthAdapter(chain_id=11155111).build_token_swap(
        mnemonic=MNEMONIC,
        request=request,
        quote=_eth_token_quote("=:b:bc1qexampledest"),
        nonce=7,
        max_fee_per_gas=20_000_000_000,
        max_priority_fee_per_gas=1_000_000_000,
        decimals=6,
    )
    assert built.approve_tx["chainId"] == 11155111
    assert built.deposit_tx["chainId"] == 11155111
    problems = verify_eth_token_swap(
        built=built, destination="bc1qexampledest", now=0, max_fee_wei=10**18
    )
    assert problems == []


def test_eth_token_verify_rejects_tampered_chain_id():
    from swapsack.chains.eth import verify_eth_token_swap

    built = _build_usdt()
    built.deposit_tx["chainId"] = 56
    problems = verify_eth_token_swap(
        built=built, destination="bc1qexampledest", now=0, max_fee_wei=10**18
    )
    assert any("chainId" in p for p in problems)


def test_eth_token_verify_rejects_wrong_destination():
    from swapsack.chains.eth import verify_eth_token_swap

    built = _build_usdt()
    problems = verify_eth_token_swap(
        built=built, destination="bc1qsomeoneelse", now=0, max_fee_wei=10**18
    )
    assert any("destination" in p.lower() for p in problems)


def test_eth_token_sign_produces_two_raws():
    raws = EthAdapter().sign(_build_usdt())
    assert len(raws) == 2
    assert all(r.startswith("0x02") for r in raws)


def test_eth_token_build_from_uppercase_0x_asset():
    # ASSET uses THORChain's uppercase "0X..." contract form — must not crash (T0).
    from swapsack.swap import SwapRequest

    asset = "ETH.USDT-0XDAC17F958D2EE523A2206206994597C13D831EC7"
    req = SwapRequest(
        from_asset=asset, to_asset="BTC.BTC", amount=500_000_000, destination="bc1qx"
    )
    built = EthAdapter().build_token_swap(
        mnemonic=MNEMONIC,
        request=req,
        quote=_eth_token_quote("=:b:bc1qx"),
        nonce=1,
        max_fee_per_gas=20_000_000_000,
        max_priority_fee_per_gas=1_000_000_000,
        decimals=6,
    )
    assert built.token.lower().endswith("831ec7")


def test_eth_token_verify_rejects_wrong_amount():
    from swapsack.chains.eth import encode_deposit, verify_eth_token_swap

    built = _build_usdt()
    built.deposit_tx["data"] = encode_deposit(
        built.vault, built.token, built.native_amount + 1, built.memo, built.expiry
    )
    problems = verify_eth_token_swap(
        built=built, destination="bc1qexampledest", now=0, max_fee_wei=10**18
    )
    assert any("amount" in p.lower() for p in problems)


def test_eth_token_verify_rejects_swapped_vault_token():
    from swapsack.chains.eth import encode_deposit, verify_eth_token_swap

    built = _build_usdt()
    # vault and token slots swapped — substring checks would have missed this.
    built.deposit_tx["data"] = encode_deposit(
        built.token, built.vault, built.native_amount, built.memo, built.expiry
    )
    problems = verify_eth_token_swap(
        built=built, destination="bc1qexampledest", now=0, max_fee_wei=10**18
    )
    assert problems


# --- ERC-20 liquidity add (approve + router.depositWithExpiry, "+:POOL" memo) ---

LP_ROUTER = "0xe3985E6b61b814F7Cdb188766562ba71b446B46d"
LP_VAULT = "0x6a16f961e24e6e90bd9f950f768dc42a7f305664"


USDT_CONTRACT = USDT_ASSET.split("-", 1)[1]


def _lp_deposit_kwargs(**over):
    kw = dict(
        vault=LP_VAULT,
        memo=f"+:{USDT_ASSET}",
        amount=2_500_000_000,  # 25 USDT in THORChain 1e8 units
        now=1000,
        mnemonic=MNEMONIC,
        nonce=4,
        gas=60000,  # ignored on the token path (uses APPROVE_GAS/TOKEN_DEPOSIT_GAS)
        max_fee_per_gas=20_000_000_000,
        max_priority_fee_per_gas=1_000_000_000,
        max_fee_wei=10**16,
        router=LP_ROUTER,
        token=USDT_CONTRACT,
    )
    kw.update(over)
    return kw


def test_eth_token_lp_add_builds_and_verifies():
    from swapsack.chains.eth import DEPOSIT_SELECTOR, _decode_call

    prepared = EthAdapter().build_and_verify_deposit(**_lp_deposit_kwargs())
    assert prepared.problems == []
    built = prepared.built
    assert built.native_amount == 25_000_000  # 25 USDT (6 dec)
    assert built.approve_tx["nonce"] == 4
    assert built.deposit_tx["nonce"] == 5
    assert built.router.lower() == LP_ROUTER.lower()
    assert built.vault.lower() == LP_VAULT.lower()
    # The deposit calldata binds vault/token/amount/memo positionally.
    d_vault, d_token, d_amount, d_memo, _exp = _decode_call(
        built.deposit_tx["data"],
        DEPOSIT_SELECTOR,
        ["address", "address", "uint256", "string", "uint256"],
    )
    assert d_vault.lower() == LP_VAULT.lower()
    assert d_amount == 25_000_000
    assert d_memo == f"+:{USDT_ASSET}"


def test_eth_token_lp_add_requires_router():
    from swapsack.swap import SwapAborted

    with pytest.raises(SwapAborted, match="router"):
        EthAdapter().build_and_verify_deposit(**_lp_deposit_kwargs(router=None))


def test_eth_token_lp_withdraw_is_native_dust_not_a_token_deposit():
    # A withdraw ("-:POOL:bps") — even of a token pool — is a dust native-ETH
    # trigger, so it must take the native path (one tx, memo as calldata), not
    # build an approve+deposit pair.
    memo = f"-:{USDT_ASSET}:5000"
    prepared = EthAdapter().build_and_verify_deposit(
        **_lp_deposit_kwargs(memo=memo, amount=1000, token=None)
    )
    assert prepared.problems == []
    built = prepared.built
    assert not hasattr(built, "approve_tx")  # native EthBuiltSwap, not token pair
    assert built.data == "0x" + memo.encode().hex()


def test_eth_token_lp_add_symmetric_memo_keeps_contract_and_memo_intact():
    # A symmetric add memo carries a ":<paired_address>" suffix after the pool
    # (+:ETH.USDT-0X…:maya1…). The token contract comes from the caller, NOT
    # from parsing the memo — memo-splitting would swallow the suffix into the
    # contract and crash token_decimals / to_checksum_address.
    from swapsack.chains.eth import DEPOSIT_SELECTOR, _decode_call
    from swapsack.liquidity import symmetric_add_memo

    memo = symmetric_add_memo(USDT_ASSET.upper(), "maya1qqlz5hu2rtr8y")
    prepared = EthAdapter().build_and_verify_deposit(**_lp_deposit_kwargs(memo=memo))
    assert prepared.problems == []
    built = prepared.built
    assert built.token.lower() == USDT_CONTRACT.lower()
    _v, d_token, _a, d_memo, _e = _decode_call(
        built.deposit_tx["data"],
        DEPOSIT_SELECTOR,
        ["address", "address", "uint256", "string", "uint256"],
    )
    assert d_token.lower() == USDT_CONTRACT.lower()
    assert d_memo == memo  # paired address survives untouched


def test_eth_token_pool_add_without_token_aborts():
    # Defensive: a token-pool add without an explicit token contract would
    # deposit native ETH against a token pool — mispaired at the vault. Refuse
    # rather than guess the contract out of the memo.
    from swapsack.swap import SwapAborted

    with pytest.raises(SwapAborted, match="token"):
        EthAdapter().build_and_verify_deposit(**_lp_deposit_kwargs(token=None))


@pytest.mark.network
def test_eth_token_balance_live():
    """Live ERC-20 balanceOf against the public RPC — guards the call encoding
    and decoding against drift. Asserts shape, not an exact (mutable) balance."""
    reports = EthAdapter().token_balances(MNEMONIC)
    assert [r.symbol for r in reports] == ["USDT-ETH", "USDC-ETH"]
    assert all(r.decimals == 6 and r.confirmed >= 0 for r in reports)


# --- JSON-RPC error handling (broadcast + malformed responses) ---


class _FakeResp:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


def test_eth_broadcast_wraps_rpc_error(monkeypatch):
    # A JSON-RPC rejection comes back HTTP 200 with an `error` body, which _rpc
    # raises as a bare RuntimeError. broadcast() must wrap it in BroadcastError
    # so the CLI's _confirm_and_execute handler catches it (no raw traceback).
    from swapsack.swap import BroadcastError

    adapter = EthAdapter()

    def boom(method, params):
        raise RuntimeError("RPC eth_sendRawTransaction: nonce too low")

    monkeypatch.setattr(adapter, "_rpc", boom)
    with pytest.raises(BroadcastError):
        adapter.broadcast(["0xdeadbeef"])


def test_wait_for_receipt_returns_receipt_once_mined(monkeypatch):
    # eth_getTransactionReceipt returns null until the tx is mined, then the
    # receipt object. wait_for_receipt polls until it appears.
    adapter = EthAdapter()
    calls = {"n": 0}
    receipt = {"status": "0x1", "transactionHash": "0xabc"}

    def fake_rpc(method, params):
        assert method == "eth_getTransactionReceipt"
        assert params == ["0xabc"]
        calls["n"] += 1
        return None if calls["n"] < 3 else receipt

    monkeypatch.setattr(adapter, "_rpc", fake_rpc)
    monkeypatch.setattr("swapsack.chains.eth.time.sleep", lambda _s: None)
    got = adapter.wait_for_receipt("0xabc", timeout=120.0, poll_interval=0.0)
    assert got == receipt
    assert calls["n"] == 3


def test_wait_for_receipt_returns_none_on_timeout(monkeypatch):
    # If the tx never mines within the budget, return None so the CLI can tell
    # the user to re-run rather than submit the CoW order against a 0 allowance.
    adapter = EthAdapter()
    monkeypatch.setattr(adapter, "_rpc", lambda method, params: None)
    monkeypatch.setattr("swapsack.chains.eth.time.sleep", lambda _s: None)
    # Clock jumps past the deadline on the second read.
    ticks = iter([1000.0, 1000.0, 2000.0])
    monkeypatch.setattr("swapsack.chains.eth.time.monotonic", lambda: next(ticks))
    assert adapter.wait_for_receipt("0xabc", timeout=60.0, poll_interval=0.0) is None


def test_wait_for_receipt_rides_out_a_flaky_rpc(monkeypatch):
    """A hiccup mid-poll must not escape: the approval is already broadcast.

    By the time this runs, gas is spent and an exact-amount allowance is (or is
    about to be) on-chain. A transport error or a non-conformant node reply
    escaping here gives the user a traceback instead of the "re-run, the
    allowance is already in place" guidance, with no way to tell whether the
    order went out. Keep polling; the deadline is the only way out.
    """
    import niquests

    adapter = EthAdapter()
    receipt = {"status": "0x1"}
    answers = [
        niquests.exceptions.ConnectionError("connection reset"),
        RuntimeError("RPC eth_getTransactionReceipt: no result"),
        None,
        receipt,
    ]

    def fake_rpc(method, params):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(adapter, "_rpc", fake_rpc)
    monkeypatch.setattr("swapsack.chains.eth.time.sleep", lambda _s: None)
    assert (
        adapter.wait_for_receipt("0xabc", timeout=120.0, poll_interval=0.0) == receipt
    )
    assert answers == []


def test_wait_for_receipt_times_out_on_a_permanently_dead_rpc(monkeypatch):
    """A node that never answers must time out, not raise — same guidance path."""
    import niquests

    adapter = EthAdapter()

    def always_boom(method, params):
        raise niquests.exceptions.ConnectionError("node down")

    monkeypatch.setattr(adapter, "_rpc", always_boom)
    monkeypatch.setattr("swapsack.chains.eth.time.sleep", lambda _s: None)
    ticks = iter([1000.0, 1000.0, 2000.0])
    monkeypatch.setattr("swapsack.chains.eth.time.monotonic", lambda: next(ticks))
    assert adapter.wait_for_receipt("0xabc", timeout=60.0, poll_interval=0.0) is None


def test_eth_rpc_missing_result_is_clean_error(monkeypatch):
    # A non-conformant node may answer with neither `result` nor `error`. _rpc
    # must raise a descriptive RuntimeError, not a bare KeyError on payload["result"].
    adapter = EthAdapter()
    monkeypatch.setattr(
        adapter, "_post", lambda *a, **k: _FakeResp({"jsonrpc": "2.0", "id": 1})
    )
    with pytest.raises(RuntimeError) as excinfo:
        adapter._rpc("eth_getBalance", ["0x0", "latest"])
    assert "result" in str(excinfo.value).lower()


# --- BIP-39 passphrase derivation (finding #1) ---


def test_eth_derivation_honors_bip39_passphrase():
    base = EthAdapter().derive_address(MNEMONIC)
    withpw = EthAdapter(bip39_passphrase="extra-word").derive_address(MNEMONIC)
    assert withpw != base  # a passphrase derives a different wallet
    # An empty passphrase MUST equal the no-passphrase derivation, so a v1
    # wallet (passphrase stripped to "") keeps deriving its existing addresses.
    assert EthAdapter(bip39_passphrase="").derive_address(MNEMONIC) == base


# --- ERC-20 allowance + approvals (CoW vault relayer) ---


RELAYER = "0xC92E8bdf79f0507f65a392b0ab4667716BFE0110"
USDT = "0xdAC17F958D2ee523a2206206994597C13D831ec7"


def test_fetch_token_allowance_encodes_owner_and_spender(monkeypatch):
    adapter = EthAdapter()
    captured = {}

    def fake_rpc(method, params):
        captured["method"] = method
        captured["params"] = params
        return "0x" + (777).to_bytes(32, "big").hex()

    monkeypatch.setattr(adapter, "_rpc", fake_rpc)
    owner = "0x9858EfFD232B4033E47d90003D41EC34EcaEda94"
    assert adapter.fetch_token_allowance(USDT, owner, RELAYER) == 777
    assert captured["method"] == "eth_call"
    call = captured["params"][0]
    assert call["to"].lower() == USDT.lower()
    # allowance(owner, spender): selector + two left-padded addresses.
    assert call["data"] == (
        "0xdd62ed3e" + "0" * 24 + owner[2:].lower() + "0" * 24 + RELAYER[2:].lower()
    )


def _approvals(*, amount=100_000_000, current_allowance=0, max_fee_wei=10**16):
    return EthAdapter().build_and_verify_approvals(
        mnemonic=MNEMONIC,
        token=USDT,
        spender=RELAYER,
        amount=amount,
        current_allowance=current_allowance,
        nonce=7,
        max_fee_per_gas=20_000_000_000,
        max_priority_fee_per_gas=1_000_000_000,
        max_fee_wei=max_fee_wei,
    )


def test_approvals_skipped_when_allowance_sufficient():
    prepared = _approvals(current_allowance=100_000_000)
    assert prepared.problems == []
    assert prepared.built.txs == []


def test_approvals_single_tx_from_zero_allowance():
    prepared = _approvals()
    assert prepared.problems == []
    txs = prepared.built.txs
    assert len(txs) == 1
    assert txs[0]["to"].lower() == USDT.lower()
    assert txs[0]["nonce"] == 7
    assert txs[0]["value"] == 0
    # approve(spender, amount)
    assert txs[0]["data"] == (
        "0x095ea7b3"
        + "0" * 24
        + RELAYER[2:].lower()
        + (100_000_000).to_bytes(32, "big").hex()
    )


def test_approvals_reset_to_zero_first_on_partial_allowance():
    # USDT reverts on a nonzero -> nonzero allowance change, so a leftover
    # partial allowance (e.g. an expired earlier order) needs approve(0) first.
    prepared = _approvals(current_allowance=5)
    assert prepared.problems == []
    txs = prepared.built.txs
    assert len(txs) == 2
    assert txs[0]["nonce"] == 7 and txs[1]["nonce"] == 8
    assert txs[0]["data"].endswith("0" * 64)  # approve(spender, 0)
    assert txs[1]["data"].endswith((100_000_000).to_bytes(32, "big").hex())


def test_approvals_fee_ceiling_blocks():
    prepared = _approvals(max_fee_wei=1)
    assert any("fee" in p for p in prepared.problems)


def test_approvals_verify_rejects_tampered_spender():
    from swapsack.chains.eth import encode_approve, verify_eth_approvals

    prepared = _approvals()
    built = prepared.built
    built.txs[0]["data"] = encode_approve("0x" + "11" * 20, 100_000_000)
    problems = verify_eth_approvals(built, max_fee_wei=10**16)
    assert any("spender" in p for p in problems)


def test_approvals_verify_rejects_tampered_amount():
    from swapsack.chains.eth import encode_approve, verify_eth_approvals

    prepared = _approvals()
    built = prepared.built
    built.txs[0]["data"] = encode_approve(RELAYER, 999)
    problems = verify_eth_approvals(built, max_fee_wei=10**16)
    assert any("amount" in p for p in problems)


def test_approvals_sign_with_shared_adapter_sign():
    # EthAdapter.sign iterates built.txs, so the approvals ride the same signer.
    raws = EthAdapter().sign(_approvals(current_allowance=5).built)
    assert len(raws) == 2
    assert all(raw.startswith("0x02") for raw in raws)


# --- reading a transaction back (`status` on an EVM hash) -------------------
#
# `status` used to be Esplora-only, so an EVM hash got no transaction view and
# fell through to thornode's "not observed", which for a Chainflip vault call
# is false. `fetch_tx` is the read half that was missing: what the chain says a
# transaction did, from its hash alone, with no keystore. The bodies below have
# the shape publicnode's JSON-RPC answers with (fields trimmed to the ones
# read); the hash is synthetic.

TXID = "0x" + "5e" * 32
SENDER = "0x9858effd232b4033e47d90003d41ec34ecaeda94"
TO = "0xf5e10380213880111522dd0efd3dbb45b9f62bcc"


def _rpc_tx(*, block="0x1406f40", chain_id="0x1", value="0xde0b6b3a7640000"):
    return {
        "hash": TXID,
        "blockNumber": block,
        "from": SENDER,
        "to": TO,
        "value": value,
        "input": "0xdd687345",
        "nonce": "0x7",
        "gas": "0x1d4c0",
        "chainId": chain_id,
        "type": "0x2",
    }


def _rpc_receipt(status="0x1"):
    return {
        "transactionHash": TXID,
        "status": status,
        "gasUsed": "0x7dd4",  # 32212, the measured xSwapNative cost
        "effectiveGasPrice": "0x3b9aca00",  # 1 gwei
    }


def _fake_chain(monkeypatch, adapter, answers):
    """Patch ``adapter._rpc`` with canned answers; returns the methods asked."""
    asked = []

    def fake_rpc(method, params, **kwargs):
        asked.append(method)
        assert params == [TXID], "the hash must be passed through verbatim"
        # Both lookups are reads: each must take the retrying path, the
        # receipt as much as the transaction.
        assert kwargs == {"query": True}, f"{method} not asked as a query"
        return answers[method]

    monkeypatch.setattr(adapter, "_rpc", fake_rpc)
    return asked


def test_fetch_tx_answers_none_for_a_hash_this_chain_never_saw(monkeypatch):
    adapter = EthAdapter()
    asked = _fake_chain(monkeypatch, adapter, {"eth_getTransactionByHash": None})
    assert adapter.fetch_tx(TXID) is None
    # No receipt asked for a transaction that does not exist.
    assert asked == ["eth_getTransactionByHash"]


def test_fetch_tx_reads_a_pending_transaction_without_its_receipt(monkeypatch):
    adapter = EthAdapter()
    asked = _fake_chain(
        monkeypatch, adapter, {"eth_getTransactionByHash": _rpc_tx(block=None)}
    )
    tx = adapter.fetch_tx(TXID)
    assert asked == ["eth_getTransactionByHash"]
    assert tx.confirmed is False
    assert tx.block_number is None
    # Pending: nothing is known about the outcome, and no fee is charged yet.
    assert tx.succeeded is None
    assert tx.fee is None
    assert tx.value == 10**18
    assert tx.calldata == bytes.fromhex("dd687345")
    assert tx.chain == "ETH" and tx.native_symbol == "ETH"


def test_fetch_tx_reads_a_mined_transaction_with_its_fee(monkeypatch):
    adapter = EthAdapter()
    _fake_chain(
        monkeypatch,
        adapter,
        {
            "eth_getTransactionByHash": _rpc_tx(),
            "eth_getTransactionReceipt": _rpc_receipt(),
        },
    )
    tx = adapter.fetch_tx(TXID)
    assert tx.confirmed is True
    assert tx.block_number == 0x1406F40
    assert tx.succeeded is True
    assert tx.gas_used == 32212
    assert tx.fee == 32212 * 10**9
    assert tx.sender == SENDER and tx.to == TO
    assert tx.txid == TXID


def test_fetch_tx_reports_a_reverted_transaction_as_failed(monkeypatch):
    """A revert still mines and still costs gas, but moved nothing: a vault
    call that reverted is a swap that will never be witnessed."""
    adapter = EthAdapter()
    _fake_chain(
        monkeypatch,
        adapter,
        {
            "eth_getTransactionByHash": _rpc_tx(),
            "eth_getTransactionReceipt": _rpc_receipt(status="0x0"),
        },
    )
    tx = adapter.fetch_tx(TXID)
    assert tx.succeeded is False
    assert tx.fee == 32212 * 10**9


def test_fetch_tx_keeps_a_mined_transaction_whose_receipt_lacks_the_outcome(
    monkeypatch,
):
    """A pre-Byzantium receipt has ``root`` instead of ``status``, and an old
    or odd node may leave out ``effectiveGasPrice``. The transaction was still
    found: report it with the outcome and fee unknown rather than raising."""
    adapter = EthAdapter()
    receipt = _rpc_receipt()
    del receipt["status"]
    receipt["root"] = "0x" + "ab" * 32
    del receipt["effectiveGasPrice"]
    _fake_chain(
        monkeypatch,
        adapter,
        {
            "eth_getTransactionByHash": _rpc_tx(),
            "eth_getTransactionReceipt": receipt,
        },
    )
    tx = adapter.fetch_tx(TXID)
    assert tx.confirmed is True
    assert tx.succeeded is None
    assert tx.gas_used == 32212
    assert tx.fee is None  # no price, so no fee — not a guessed one


def test_fetch_tx_ignores_a_malformed_status_but_keeps_the_fee(monkeypatch):
    adapter = EthAdapter()
    receipt = _rpc_receipt(status="garbage")
    _fake_chain(
        monkeypatch,
        adapter,
        {
            "eth_getTransactionByHash": _rpc_tx(),
            "eth_getTransactionReceipt": receipt,
        },
    )
    tx = adapter.fetch_tx(TXID)
    assert tx.succeeded is None
    assert tx.fee == 32212 * 10**9


def test_fetch_tx_refuses_an_rpc_that_answers_for_another_chain(monkeypatch):
    """`--arb-rpc` pointed at an Ethereum node would otherwise label an
    Ethereum transaction as Arbitrum's — and the Chainflip vault check, the
    asset names and the fee's currency all follow from that label."""
    from swapsack.chains.arb import ArbAdapter

    adapter = ArbAdapter()
    _fake_chain(monkeypatch, adapter, {"eth_getTransactionByHash": _rpc_tx()})
    with pytest.raises(ValueError, match="chain id 1"):
        adapter.fetch_tx(TXID)


def test_fetch_tx_accepts_a_legacy_transaction_without_a_chain_id(monkeypatch):
    """Pre-EIP-155 transactions carry no chainId; that is not a mismatch."""
    adapter = EthAdapter()
    body = _rpc_tx(block=None)
    del body["chainId"]
    _fake_chain(monkeypatch, adapter, {"eth_getTransactionByHash": body})
    assert adapter.fetch_tx(TXID).value == 10**18


def test_fetch_tx_uses_the_retrying_read_path(monkeypatch):
    """A lookup is a read, so it rides out a dropped request like every other
    public-API read does; only a broadcast must never be replayed blindly."""
    adapter = EthAdapter()
    calls = []

    def post_query(url, **kwargs):
        calls.append(kwargs["json"]["method"])
        return _FakeResp({"jsonrpc": "2.0", "id": 1, "result": None})

    def no_plain_post(*a, **k):
        raise AssertionError("a read must not use the non-retrying _post")

    monkeypatch.setattr(adapter, "_post_query", post_query)
    monkeypatch.setattr(adapter, "_post", no_plain_post)
    assert adapter.fetch_tx(TXID) is None
    assert calls == ["eth_getTransactionByHash"]


def test_deposit_memo_reads_a_native_deposit_and_a_router_deposit():
    from swapsack.chains.eth import encode_deposit, evm_deposit_memo

    # A native deposit carries the memo as the calldata itself.
    assert evm_deposit_memo(BTC_MEMO.encode()) == BTC_MEMO.encode()
    # A token deposit carries it inside depositWithExpiry's string argument.
    data = encode_deposit(VAULT, "0x" + "a0" * 20, 5, BTC_MEMO, 1_900_000_000)
    assert evm_deposit_memo(bytes.fromhex(data[2:])) == BTC_MEMO.encode()
    # Neither: no calldata, or a call into something else entirely.
    assert evm_deposit_memo(b"") is None
    assert evm_deposit_memo(bytes.fromhex("dd687345") + b"\x00" * 64) is None
