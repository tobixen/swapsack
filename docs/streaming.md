# Streaming swaps — notes

How swapsack decides to stream a swap, and how the price limit of a streamed
swap works. The code is in `src/swapsack/streaming.py`.

## What it is

A streaming swap splits one trade into several **sub-swaps** spread over blocks.
Each one hits the pool with a smaller amount, so its price impact (slip) is
small, and the pool partially re-fills in between. The result is a much better
rate on swaps that are large for the pool, at the cost of a longer settlement.

THORChain and Maya express it in the **memo's limit field**:

```
=:ASSET:DEST:LIM                     # one single swap
=:ASSET:DEST:LIM/INTERVAL/QUANTITY   # streaming swap
```

- `LIM` — the least output to accept; 0 accepts any price.
- `INTERVAL` — blocks between sub-swaps. 0 means several per block on
  THORChain, and no streaming on Maya.
- `QUANTITY` — number of sub-swaps; 0 lets the network pick.

## When a swap is streamed

| option | what happens |
|---|---|
| (none) | streamed if that saves more than 10 bps **and** more than €0.20 |
| `--no-stream` | one single swap |
| `--stream-interval N` | always streamed, `N` blocks between sub-swaps |

The two networks differ:

- **THORChain streams by itself.** A plain quote already comes back with a
  `/0/QUANTITY` memo when the swap is large enough, so there is nothing to
  compare. `--no-stream` asks for a quantity of 1.
- **Maya streams only when asked.** swapsack quotes both ways and compares. The
  second request is skipped when the slip fee is at most 5 bps, as a swap loses
  about as much to the price it moves as to the slip fee.

Without a EUR price, or with `--no-price-check`, only the 10 bps count.

CoW and Chainflip do not stream and are quoted as usual, `--stream-interval` or
not. Live quotes, 2027-01-01:

| swap | single | streamed | gain |
|---|--:|--:|--:|
| Maya, 0.05 BTC → ZEC | 2.408369 | 2.408369 | 0 |
| Maya, 0.3 BTC → ZEC | 14.005839 | 14.482296 | 340 bps |
| Maya, 10 ZEC → BTC | 0.200965 | 0.205364 | 219 bps |
| THORChain, 300 LTC → ETH | 6.949776 | 7.385311 | 627 bps (by itself) |

## The price limit

The quote API takes one of two tolerances:

- `tolerance_bps` counts from the market price before any cost. The node checks
  it against what a **single** swap would emit, even when the swap is to be
  streamed, and refuses large swaps that would stream well within it.
- `liquidity_tolerance_bps` counts from the quoted, streamed output. It is never
  refused, whatever the price.

So swapsack uses both. The plain request goes out with `tolerance_bps`, and the
limit is read from its memo, or from the refusal. The streamed request uses
`liquidity_tolerance_bps`, and its output is then compared to that limit here.
With `--tolerance-bps 300` a streamed swap must be *quoted* within 3% of the
market, and may end up at most another 3% below the quote. `swap` prints the
resulting limit on a `floor:` line.

`quote` sends no limit, so that a price always comes back.

## Tradeoffs

- **Time.** Funds are in flight for the printed duration, and exposed to price
  movement.
- **Partial refunds.** Sub-swaps that miss the limit are refunded on the source
  chain, less its network fee, while the rest pays out.
- **Not tried for real** — quotes, memos and the verify gate are tested, but
  swapsack has not been seen to complete a streamed swap on mainnet.

The verify gate needs nothing special: it requires the exact memo of the quote,
and the streaming suffix comes after the destination.

## Ideas that were not worth it (2027-01-01)

- **Splitting into several transactions** where a venue does not stream. Each
  transaction pays its own network fees, and the price can move in between.
- **Chainflip's DCA**, its counterpart to streaming. BTC → ETH gained nothing at
  0.5 BTC and 12 bps at 5 BTC; BTC → USDC lost 1–2 bps at both sizes. The verify
  gate refuses more than one chunk.
