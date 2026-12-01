# Testnet accounts for the integration broadcast tests

The opt-in `network` broadcast tests in `tests/test_integration_testnet.py`
move real (valueless) testnet coins, so they need funded accounts. The seeds
live **only** in CI secrets (GitHub Actions secrets are write-only — they can't
be read back), so if a seed is lost it is not recoverable from GitHub. To make
re-funding possible without the seed, the **public addresses are documented
here** (addresses are safe to publish; seeds are not and must never be committed).

Both tests derive from a single BIP39 seed (one seed → all chains, as the wallet
does). The same mnemonic is set as both secrets below.

## Addresses to fund

**Unverified (2026-11-30):** neither address below has ever transacted, yet
CI's Sepolia loop passes, so the CI secrets likely derive other addresses.
Read the funding address from the next **Integration (network)** log (skip
reason, or `broadcast … from …`) before funding; see `docs/TODO.md`.

| Chain | Network | Derivation | Address | Secret / env |
|---|---|---|---|---|
| BTC | **signet** | `m/84'/0'/0'/0/0` (P2WPKH) | `tb1qaxgpvty4myyaf7qwz43f9meq5qsuz2dfzhhrdr` | `CRYPTOSWAP_WALLET_BTC_TESTNET_MNEMONIC` → `SWAPSACK_BTC_TESTNET_MNEMONIC` |
| ETH | Sepolia | `m/44'/60'/0'/0/0` | `0xd3074A2Bf86F5Db92C2F096302359CeEFEBC7176` | `CRYPTOSWAP_WALLET_ETH_SEPOLIA_MNEMONIC` → `SWAPSACK_ETH_SEPOLIA_MNEMONIC` |

The BTC test defaults to **signet** (`blockstream.info/signet/api`). Signet and
testnet3 share the same `tb1…` address format, so the address above is the same
on either; set `SWAPSACK_BTC_TESTNET_NETWORK=testnet` (+ a matching
Esplora) to fall back to testnet3.

The BTC test *sweeps the wallet's UTXOs to itself* and the ETH test *self-sends*
a tiny amount, so both just need a small balance at the address above (enough to
cover fees). Each test **skips** (not fails) when its account is unfunded or too
small, so a dry faucet never turns CI red.

## DASH and ZEC: MAINNET loops (no testnet path)

Dash and Zcash have no faucet-plus-explorer testnet path (see `docs/dash.md` /
`docs/zcash.md`), so their broadcast loops run on **mainnet**:

- `test_dash_mainnet_send_broadcast`, gated on `SWAPSACK_DASH_MNEMONIC`
  (optional: `SWAPSACK_DASH_RECIPIENT`, `SWAPSACK_DASH_API`). A sweep costs
  ~450 duffs (≈ €0.0002). Fund the `m/44'/5'/0'/0/0` address.
- `test_zec_mainnet_send_broadcast`, gated on `SWAPSACK_ZEC_MNEMONIC`
  (optional: `SWAPSACK_ZEC_RECIPIENT`, `SWAPSACK_ZEC_LWD`). The ZIP-317 sweep
  fee is 10,000 zat (≈ €0.05 at a €455 ZEC). Fund the `m/44'/133'/0'/0/0`
  (`t1…`) address.
  Besides the Maya LP withdraw of 2026-12-01, this is the one place the bespoke v5/ZIP-244 signer meets a real validator.

Both self-sweep like the BTC test: the coins moved are real but stay in the
wallet. `swapsack address` prints the addresses a seed derives. Prefer a
dedicated small-value seed over reusing a real wallet's.

## Faucets

- **BTC signet:** https://signetfaucet.com/ (volunteer-run and unreliable:
  it has been offline for stretches, e.g. Cloudflare 522 in October 2026) ·
  `alt.signetfaucet.com` (a mirror run by someone else; down in October 2026,
  redirecting to a 403).  Signet coins
  are stable, unlike testnet3.  Not https://faucet.mutinynet.com/: that pays
  out on Mutinynet, a separate signet, so the coins never reach the default
  signet the tests use.  If you
  switch back to testnet3: https://coinfaucet.eu/en/btc-testnet/ ·
  https://bitcoinfaucet.uo1.net/ (chronically drained).
- **ETH Sepolia:** https://sepoliafaucet.com/ · https://www.alchemy.com/faucets/ethereum-sepolia
  · https://cloud.google.com/application/web3/faucet/ethereum/sepolia

## Setting / rotating the CI secret

```sh
# one seed, both secrets (GitHub Actions):
gh secret set CRYPTOSWAP_WALLET_BTC_TESTNET_MNEMONIC   # paste the 12 words
gh secret set CRYPTOSWAP_WALLET_ETH_SEPOLIA_MNEMONIC   # paste the same 12 words
```

The secrets keep the project's old `CRYPTOSWAP_WALLET_` prefix;
`.github/workflows/integration.yml` maps them to the `SWAPSACK_` env names the
tests read.

Keep a copy of the words in a password manager too — the secret can't be read
back, and this doc deliberately does **not** contain the seed.

## Re-deriving the address from the seed

If you have the mnemonic and want to confirm the address:

```sh
SWAPSACK_BTC_TESTNET_MNEMONIC="word1 … word12" python -c "import os; \
from swapsack.chains.btc import BtcAdapter; \
print(BtcAdapter(network='testnet').derive_address(os.environ['SWAPSACK_BTC_TESTNET_MNEMONIC'], \"m/84'/0'/0'/0/0\"))"

SWAPSACK_ETH_SEPOLIA_MNEMONIC="word1 … word12" python -c "import os; \
from swapsack.chains.eth import EthAdapter; \
print(EthAdapter().derive_address(os.environ['SWAPSACK_ETH_SEPOLIA_MNEMONIC']))"
```

## Network choice

The BTC test defaults to **signet** because testnet3 is being deprecated and its
faucets are chronically drained; signet is stable with a reliable faucet. The
network is env-driven (`SWAPSACK_BTC_TESTNET_NETWORK`, default
`signet`), and the Esplora default follows it
(`https://blockstream.info/<network>/api`), so testnet3/testnet4 remain a
one-env-var switch. bitcoinlib supports `signet`, `testnet` (testnet3) and
`testnet4`. The derived `tb1…` address is identical across them.
