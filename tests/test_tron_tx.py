# ruff: noqa: E501
"""The TRON txid is computed from the transaction, not taken from the node."""

import copy

import pytest

from swapsack.chains.tron_tx import txid_of

# From the main chain, as /wallet/gettransactionbyid returns them.
ON_CHAIN = {
    "transfer": (
        "49159c52782c5f388aa2b001930349455598339f3451c936fbba2d7aa6212cbb",
        {
            "ref_block_bytes": "0888",
            "ref_block_hash": "0c978368b07efc39",
            "expiration": 1798461861000,
            "contract": [
                {
                    "parameter": {
                        "value": {
                            "owner_address": "41bc12d2faaa028b62df90ccfad1dcc9011d0d42be",
                            "to_address": "418fac4ea80ef8d32fde7792753c8aa490c135861c",
                            "amount": 6,
                        },
                        "type_url": "type.googleapis.com/protocol.TransferContract",
                    },
                    "type": "TransferContract",
                }
            ],
            "timestamp": 1798461804090,
        },
    ),
    "transfer with memo": (
        "f3a833b220b8b2f09ee80a1e62e96a08ed1c9b49686c1eb5ae4410457e257983",
        {
            "ref_block_bytes": "0684",
            "ref_block_hash": "7b7c2cc4611a0bce",
            "expiration": 1798461794884,
            "data": "4f55543a38334542454437343941453846334537343033393739373138393046433539433731414643443236313630364639333437463035414432423546344639423039",
            "contract": [
                {
                    "parameter": {
                        "value": {
                            "owner_address": "418f410a6999f56703f9299df5fbb7e43e07c1324e",
                            "to_address": "4163e1108d2a3dc996978a9e3b02a01c97f5d52d3d",
                            "amount": 33830109,
                        },
                        "type_url": "type.googleapis.com/protocol.TransferContract",
                    },
                    "type": "TransferContract",
                }
            ],
            "timestamp": 1798460594884,
        },
    ),
    "token transfer": (
        "3a51d83c330cad5df366c55a9866de29440fc742f6e4484a756b1607ab8b06b2",
        {
            "ref_block_bytes": "0888",
            "ref_block_hash": "0c978368b07efc39",
            "expiration": 1798461861000,
            "contract": [
                {
                    "parameter": {
                        "value": {
                            "owner_address": "41ddb0132599837a32a0ad2c32daa1a8652aaa37e9",
                            "contract_address": "41a614f803b6fd780986a42c78ec9c7f77e6ded13c",
                            "data": "a9059cbb000000000000000000000041d5085523eb98f71753baa2febe6adbe4919b371c0000000000000000000000000000000000000000000000000000000010b07600",
                        },
                        "type_url": "type.googleapis.com/protocol.TriggerSmartContract",
                    },
                    "type": "TriggerSmartContract",
                }
            ],
            "timestamp": 1798461804144,
            "fee_limit": 30000000,
        },
    ),
    "token transfer with memo and permission": (
        "010643a42288e9d00d8023bb9e7ffa0dd59224a1504e0368f9b08c748a2f2b93",
        {
            "ref_block_bytes": "0216",
            "ref_block_hash": "1c7c38b7e3bae127",
            "expiration": 1798543245000,
            "data": "63303132",
            "contract": [
                {
                    "parameter": {
                        "value": {
                            "owner_address": "41748dceb71fbe1a4da2434649d9cad6928b6a9108",
                            "contract_address": "41a614f803b6fd780986a42c78ec9c7f77e6ded13c",
                            "data": "a9059cbb000000000000000000000000b1b991ce8fa78048d7e25323a7a3c1c36c7310fe00000000000000000000000000000000000000000000000000000001a13b8600",
                        },
                        "type_url": "type.googleapis.com/protocol.TriggerSmartContract",
                    },
                    "type": "TriggerSmartContract",
                    "Permission_id": 2,
                }
            ],
            "timestamp": 1798456846431,
            "fee_limit": 1000000000,
        },
    ),
}


@pytest.mark.parametrize(("txid", "raw_data"), ON_CHAIN.values(), ids=ON_CHAIN)
def test_txid_matches_the_chain(txid, raw_data):
    assert txid_of(raw_data) == txid


def test_fields_that_are_zero_leave_the_txid_alone():
    # tronpy writes these in every token transfer; protobuf leaves zeros out.
    txid, raw = copy.deepcopy(ON_CHAIN["token transfer"])
    raw["contract"][0]["parameter"]["value"] |= {
        "call_value": 0,
        "call_token_value": 0,
        "token_id": 0,
    }
    assert txid_of(raw) == txid


def _changed(path, value):
    raw = copy.deepcopy(ON_CHAIN["transfer with memo"][1])
    *parents, last = path
    target = raw
    for step in parents:
        target = target[step]
    target[last] = value
    return raw


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (["scripts"], "00"),
        (["contract", 0, "provider"], "00"),
        (["contract", 0, "type"], "TransferAssetContract"),
        (["contract", 0, "parameter", "value", "asset_name"], "00"),
        (["contract", 0, "parameter", "value", "amount"], "1"),
        (["contract", 0, "parameter", "value", "amount"], -1),
        (["data"], 7),
    ],
)
def test_what_is_not_understood_is_refused(path, value):
    with pytest.raises(ValueError):
        txid_of(_changed(path, value))
