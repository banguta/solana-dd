# solana-dd — Solana token due-diligence agent

> **Long Tail Hackathon entry — AI Agents track** (CoinGecko API × Superteam,
> 1–15 Dec 2026). Give it a ticker or a Solana mint address; it gathers live
> market + onchain data and writes a short memo in which **every figure is
> traceable to the data behind it**. Not financial advice.

```bash
python3 solana_dd.py BONK
python3 solana_dd.py SOL --out examples/sol.md
python3 solana_dd.py --mint DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263
```

## What the memo contains

| Section | What it shows | Source |
|---|---|---|
| Bottom line | Rule-based signals for / against, plus 7d market context | computed from the sections below |
| Price & market | Price, 24h/7d/30d change, market cap, FDV, 24h volume, ATH | CoinGecko `/coins/{id}` |
| Liquidity & pools | Top pool (by 24h volume), liquidity, pool FDV, pool price moves, 24h buys/sells, pool age | CoinGecko Pro `/onchain` **or** GeckoTerminal (see below) |
| Holders | Holder count + top-10 / 11–20 / 21–40 / rest distribution | Token Info endpoint |
| Security | Mint authority, freeze authority, total supply | Solana JSON-RPC `getAccountInfo` + `getTokenSupply`, cross-checked with Token Info |
| Comparables | Top 3 same-category tokens by market cap | CoinGecko `/coins/markets?category=…` |
| Sources | Every endpoint hit, and whether a key was used | — |

Example memos (real runs, 7 Dec 2026): [`examples/sol.md`](examples/sol.md)
(SOL — $61.14, 7d −13.6%), [`examples/bonk.md`](examples/bonk.md)
(BONK — authorities revoked, top-10 holders 40.8%),
[`examples/nvdax.md`](examples/nvdax.md) (NVIDIA xStock — live mint/freeze
authorities flagged, top-10 holders 64.2%).

## How to run

Python 3.10+, standard library only — nothing to install.

```bash
# keyless (free public API + GeckoTerminal fallback)
python3 solana_dd.py BONK

# with a CoinGecko Pro/Analyst key (optional, unlocks Pro /onchain +
# per-wallet top holders when the plan allows it)
export COINGECKO_API_KEY="your-key-here"
python3 solana_dd.py BONK
```

Options: `--mint <address>` (analyse by mint instead of ticker),
`--out <file>` (also write the memo to a file),
`--json` (machine-readable output instead of Markdown).

## How CoinGecko API data is used (core to the product)

- **Market data:** `GET /coins/{id}` (price, market cap, FDV, volume,
  24h/7d/30d changes, categories, Solana contract address) and
  `GET /coins/markets?category=…` (comparables), `GET /search` (ticker
  resolution), `GET /coins/categories/list` (category id mapping).
- **Onchain data:** `GET /onchain/networks/solana/tokens/{address}`,
  `…/tokens/{address}/pools`, `…/tokens/{address}/info`,
  `…/tokens/{address}/holders` — on the **Pro** host
  `https://pro-api.coingecko.com/api/v3` with header `x-cg-pro-api-key`
  when `COINGECKO_API_KEY` is set.

## How Solana is used

- **Onchain data:** all pool/liquidity/token data is for network id
  `solana`; every memo resolves the token to its Solana mint address.
- **Direct chain reads:** mint/freeze authority and total supply are read
  straight from Solana JSON-RPC (`getAccountInfo` with `jsonParsed` and
  `getTokenSupply` on `https://api.mainnet-beta.solana.com`) — the mint
  account itself, not an aggregator. Token Info is shown alongside as a
  cross-check.

## Keyless mode — what changes without a key

The CoinGecko `/onchain` endpoints return **401 without an API key**
(verified live: `Requests without API key are not allowed for this
endpoint`). Keyless, the agent therefore gets pool/liquidity/token-info
data from **GeckoTerminal** (`https://api.geckoterminal.com/api/v2`) —
CoinGecko's own onchain product, same data, free and keyless — and says so
in the memo. With a key, it uses the CoinGecko Pro `/onchain` endpoints
instead. Either way the memo works end-to-end.

Two things still need a key, and the memo says so when they are missing:

- **Per-wallet top-holder list** (`/onchain/…/holders`) is Analyst-plan
  only. Keyless, the memo uses the Token Info aggregate instead (holder
  count + top-10/11–20/21–40/rest distribution).
- **Demo key alternative:** a free CoinGecko Demo key (same public host,
  header `x-cg-demo-api-key`) also unlocks `/onchain` on the public host;
  the agent does not use it today — `COINGECKO_API_KEY` is the Pro path.

## Known quirks (found while testing, handled in code)

- **SOL ticker:** `solana` is the native chain coin and has no contract in
  `platforms`. The agent maps `SOL` to the wrapped-SOL mint
  `So11111111111111111111111111111111111111112`, which is what every pool
  actually uses.
- **wSOL supply:** the public Solana RPC reports supply `0` for the
  wrapped-SOL mint. The memo falls back to CoinGecko circulating supply
  and says so.
- **Top pool choice:** pools are ranked by 24h volume, not raw reserve —
  the deepest-reserve pool can be an illiquid oddity.
- **Rate limits:** keyless CoinGecko/GeckoTerminal are ~5 calls/min on a
  shared pool. The agent sleeps between calls and retries 429s with
  backoff; a memo takes ~15–20s.
- **Token Info is a screen, not an audit:** `is_honeypot` can be
  `"unknown"` and authorities are `"yes"`/`"no"` flags — the memo reports
  them as-is.

## Setup

```bash
cp .env.example .env   # optional; only if you have a key
# edit .env and set COINGECKO_API_KEY (never commit .env — see .gitignore)
python3 solana_dd.py --help
```

## Project

Built 7 Dec 2026 for the Long Tail Hackathon (AI Agents track).
Demo video: `../demo/solana-dd-demo.mp4` (≤ 3 min, real runs).
Submission notes: `../SUBMISSION.md`.
