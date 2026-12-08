#!/usr/bin/env python3
"""
solana-dd — Token due-diligence agent for Solana.

Given a ticker or a Solana mint address, it gathers live market + onchain
data and writes a short, sourced memo: price, liquidity, pools, holder
signals, security flags (mint/freeze authority, read straight from Solana),
and same-category comparables. Every figure in the memo cites the endpoint
it came from — nothing is invented.

Data sources (all free, no signup needed to run keyless):
  * CoinGecko API v3 (public, keyless):  https://api.coingecko.com/api/v3
      /coins/{id}, /coins/markets, /search, /coins/categories/list
  * CoinGecko API v3 Pro (only when COINGECKO_API_KEY is set):
      https://pro-api.coingecko.com/api/v3  (header x-cg-pro-api-key)
      /onchain/networks/solana/tokens/{address} (+ /pools, /holders)
  * GeckoTerminal API (free, keyless — CoinGecko's onchain product):
      https://api.geckoterminal.com/api/v2
      Used as the keyless fallback for pool/liquidity data, because the
      CoinGecko /onchain endpoints return 401 without an API key.
  * Solana JSON-RPC (free, keyless): https://api.mainnet-beta.solana.com
      getAccountInfo (jsonParsed) for mint/freeze authority + supply.

Usage:
  python3 solana_dd.py BONK
  python3 solana_dd.py SOL --out examples/sol.md
  python3 solana_dd.py --mint DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263
  python3 solana_dd.py AAPLX --json --out examples/aaplx.json

API key (optional): set COINGECKO_API_KEY to a CoinGecko Pro/Analyst key.
With a key, onchain data comes from CoinGecko Pro /onchain endpoints
(including top holders when the plan allows it). Without a key the agent
still works end-to-end via the public API + GeckoTerminal fallback.

Stdlib only. No dependencies to install.
"""

import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

PUBLIC_BASE = "https://api.coingecko.com/api/v3"
PRO_BASE = "https://pro-api.coingecko.com/api/v3"
GT_BASE = "https://api.geckoterminal.com/api/v2"
SOLANA_RPC = "https://api.mainnet-beta.solana.com"

API_KEY = os.environ.get("COINGECKO_API_KEY", "").strip()
UA = {"User-Agent": "solana-dd/1.0 (Long Tail Hackathon entry; +https://superteam.fun/earn/hackathon/long-tail)"}

BASE58 = set("123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz")

WSOL_MINT = "So11111111111111111111111111111111111111112"
# Tickers that search handles badly; resolve them directly to a coin id.
ALIASES = {"SOL": "solana", "WSOL": "solana", "BTC": "bitcoin", "ETH": "ethereum"}

_category_id_cache = None


def log(msg):
    print(f"[solana-dd] {msg}", file=sys.stderr)


def http_get(url, headers=None, tries=4):
    """GET JSON with polite retries on 429/5xx. Returns (data, status)."""
    h = dict(UA)
    if headers:
        h.update(headers)
    last_err = None
    for attempt in range(tries):
        req = urllib.request.Request(url, headers=h, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=25) as resp:
                return json.loads(resp.read().decode("utf-8", "replace")), resp.status
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")[:300]
            last_err = (e.code, body)
            if e.code in (429, 500, 502, 503) and attempt < tries - 1:
                wait = 2 ** attempt
                try:
                    wait = int(e.headers.get("Retry-After", wait))
                except (TypeError, ValueError):
                    pass
                log(f"HTTP {e.code} from {url[:80]}... retrying in {wait}s")
                time.sleep(wait)
                continue
            return _err_obj(e.code, body), e.code
        except Exception as e:  # network error
            last_err = (0, str(e))
            if attempt < tries - 1:
                time.sleep(2 ** attempt)
                continue
            return _err_obj(0, str(e)), 0
    return _err_obj(0, str(last_err)), 0


def _err_obj(code, msg):
    return {"status": {"error_code": code, "error_message": msg}}


def http_post_json(url, payload, tries=3):
    data = json.dumps(payload).encode("utf-8")
    h = dict(UA)
    h["Content-Type"] = "application/json"
    for attempt in range(tries):
        req = urllib.request.Request(url, data=data, headers=h, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=25) as resp:
                return json.loads(resp.read().decode("utf-8", "replace")), resp.status
        except Exception as e:
            if attempt < tries - 1:
                time.sleep(2 ** attempt)
                continue
            return _err_obj(0, str(e)), 0
    return _err_obj(0, "rpc failed"), 0


def cg_get(path, params=None):
    """CoinGecko v3 GET. Uses Pro base + key when available, else public."""
    base = PRO_BASE if API_KEY else PUBLIC_BASE
    headers = {"x-cg-pro-api-key": API_KEY} if API_KEY else {}
    url = base + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    return http_get(url, headers)


def gt_get(path, params=None):
    url = GT_BASE + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    return http_get(url)


def looks_like_mint(s):
    return 32 <= len(s) <= 44 and all(c in BASE58 for c in s)


def fmt_usd(x):
    if x is None:
        return "n/a"
    try:
        x = float(x)
    except (TypeError, ValueError):
        return "n/a"
    if x == 0:
        return "$0"
    if x < 0.0001:
        return f"${x:.8g}"
    if x < 1:
        return f"${x:.6g}"
    if x < 1000:
        return f"${x:,.2f}"
    return f"${x:,.0f}"


def fmt_pct(x):
    if x is None:
        return "n/a"
    try:
        return f"{float(x):+.2f}%"
    except (TypeError, ValueError):
        return "n/a"


def fmt_num(x):
    if x is None:
        return "n/a"
    try:
        return f"{float(x):,.0f}"
    except (TypeError, ValueError):
        return "n/a"


# ---------------------------------------------------------------- resolve

def resolve(query):
    """Return (coin_id, mint, name, symbol) for a ticker or mint address."""
    if looks_like_mint(query):
        mint = query
        # Identify the token via GeckoTerminal (keyless), then map to a
        # CoinGecko coin id when one exists.
        data, _ = gt_get(f"/networks/solana/tokens/{mint}")
        attrs = (data.get("data") or {}).get("attributes", {}) if isinstance(data, dict) else {}
        name = attrs.get("name") or "Unknown token"
        symbol = attrs.get("symbol") or ""
        coin_id = attrs.get("coingecko_coin_id") or ""
        if not coin_id:
            # Fall back to search by symbol.
            coin_id = search_coin_id(symbol or name)
        return coin_id, mint, name, symbol
    alias = ALIASES.get(query.strip().upper())
    coin_id = alias or search_coin_id(query)
    if not coin_id:
        raise SystemExit(f"error: could not resolve '{query}' to a Solana token")
    coin, _ = cg_get(f"/coins/{coin_id}", {
        "localization": "false", "tickers": "false", "market_data": "false",
        "community_data": "false", "developer_data": "false", "sparkline": "false",
    })
    if isinstance(coin, dict) and coin.get("status", {}).get("error_code"):
        raise SystemExit(f"error: CoinGecko lookup failed: {coin['status']}")
    platforms = (coin or {}).get("platforms", {}) or {}
    mint = platforms.get("solana") or ""
    if coin_id == "solana" and not mint:
        # SOL is the native chain coin: no contract in platforms.
        # Its wrapped form (wSOL) is the mint every pool actually uses.
        mint = WSOL_MINT
    return coin_id, mint, coin.get("name", coin_id), coin.get("symbol", "")


def search_coin_id(query):
    data, _ = cg_get("/search", {"query": query})
    coins = data.get("coins", []) if isinstance(data, dict) else []
    if not coins:
        return ""
    q = query.strip().lower()
    # Prefer an exact symbol match that has a Solana contract.
    for c in coins:
        if c.get("symbol", "").lower() == q:
            cid = c["id"]
            coin, _ = cg_get(f"/coins/{cid}", {
                "localization": "false", "tickers": "false", "market_data": "false",
                "community_data": "false", "developer_data": "false", "sparkline": "false",
            })
            if isinstance(coin, dict) and (coin.get("platforms") or {}).get("solana"):
                return cid
    # Otherwise take the first result that has a Solana contract.
    for c in coins:
        cid = c["id"]
        coin, _ = cg_get(f"/coins/{cid}", {
            "localization": "false", "tickers": "false", "market_data": "false",
            "community_data": "false", "developer_data": "false", "sparkline": "false",
        })
        if isinstance(coin, dict) and (coin.get("platforms") or {}).get("solana"):
            return cid
    return coins[0]["id"] if coins else ""


# ---------------------------------------------------------------- fetch

def fetch_market(coin_id):
    coin, status = cg_get(f"/coins/{coin_id}", {
        "localization": "false", "tickers": "false", "market_data": "true",
        "community_data": "false", "developer_data": "false", "sparkline": "false",
    })
    time.sleep(1.2)
    return coin, status


def fetch_token_info(mint):
    """Token Info: security flags + holder distribution.

    Pro: CoinGecko /onchain/.../info (keyed). Keyless: GeckoTerminal /info.
    Returns attributes dict (may be empty). Fields include mint_authority /
    freeze_authority ("yes"/"no"), is_honeypot, gt_score, holders.count and
    holders.distribution_percentage (top_10 / 11_20 / 21_40 / rest).
    """
    if API_KEY:
        data, _ = cg_get(f"/onchain/networks/solana/tokens/{mint}/info")
    else:
        data, _ = gt_get(f"/networks/solana/tokens/{mint}/info")
    if isinstance(data, dict):
        return (data.get("data") or {}).get("attributes", {}) or {}
    return {}


def fetch_onchain(mint):
    """Pool/token data. Pro /onchain with a key, else GeckoTerminal fallback.

    Returns (token_attrs, pools, source_label, info_attrs, holders_note).
    """
    if API_KEY:
        data, status = cg_get(f"/onchain/networks/solana/tokens/{mint}")
        attrs = (data.get("data") or {}).get("attributes", {}) if isinstance(data, dict) else {}
        pools_data, _ = cg_get(f"/onchain/networks/solana/tokens/{mint}/pools", {"page": 1})
        pools = pools_data.get("data", []) if isinstance(pools_data, dict) else []
        info = fetch_token_info(mint)
        holders_note, _ = fetch_holders_pro(mint)
        return attrs, pools, "CoinGecko Pro /onchain (keyed)", info, holders_note
    data, _ = gt_get(f"/networks/solana/tokens/{mint}")
    attrs = (data.get("data") or {}).get("attributes", {}) if isinstance(data, dict) else {}
    pools_data, _ = gt_get(f"/networks/solana/tokens/{mint}/pools", {"page": 1})
    pools = pools_data.get("data", []) if isinstance(pools_data, dict) else []
    info = fetch_token_info(mint)
    note = holder_distribution_note(info)
    return attrs, pools, "GeckoTerminal (keyless fallback for CoinGecko /onchain)", info, note


def holder_distribution_note(info):
    """Human-readable holder concentration from a Token Info payload."""
    holders = (info or {}).get("holders", {}) or {}
    dist = holders.get("distribution_percentage", {}) or {}
    count = holders.get("count")
    if not dist and count is None:
        return ("Holder distribution is not available for this token "
                "(Token Info returned nothing).")
    parts = []
    if count is not None:
        parts.append(f"{fmt_num(count)} holders")
    if dist.get("top_10") is not None:
        parts.append(f"top 10 hold {dist.get('top_10')}%")
    if dist.get("11_20") is not None:
        parts.append(f"11–20 hold {dist.get('11_20')}%")
    if dist.get("21_40") is not None:
        parts.append(f"21–40 hold {dist.get('21_40')}%")
    if dist.get("rest") is not None:
        parts.append(f"rest hold {dist.get('rest')}%")
    note = "Holder concentration: " + "; ".join(parts) + "."
    note += (" Per-wallet top-holder list needs a CoinGecko Analyst key; "
             "this distribution is the keyless aggregate.")
    return note


def fetch_holders_pro(mint):
    """Pro /onchain holders endpoint. Returns (note, top10_pct_or_None)."""
    data, status = cg_get(f"/onchain/networks/solana/tokens/{mint}/holders")
    if isinstance(data, dict) and data.get("status", {}).get("error_code"):
        return (f"Holders endpoint unavailable (HTTP {status}: "
                f"{data['status'].get('error_message', '')[:120]})."), None
    rows = data.get("data", []) if isinstance(data, dict) else []
    if not rows:
        return "Holders endpoint returned no rows.", None
    total = 0.0
    for r in rows[:10]:
        pct = (r.get("attributes") or {}).get("percentage")
        try:
            total += float(pct)
        except (TypeError, ValueError):
            pass
    return (f"Top 10 holders own {total:.2f}% of supply "
            f"(CoinGecko Pro /onchain holders)."), total


def fetch_mint_info(mint):
    """Mint/freeze authority + supply straight from Solana (JSON-RPC)."""
    payload = {"jsonrpc": "2.0", "id": 1, "method": "getAccountInfo",
               "params": [mint, {"encoding": "jsonParsed"}]}
    data, _ = http_post_json(SOLANA_RPC, payload)
    value = (data.get("result") or {}).get("value") if isinstance(data, dict) else None
    if not value:
        return {"ok": False, "note": "Solana RPC returned no account data for this mint."}
    info = (value.get("data") or {}).get("parsed", {}).get("info", {})
    # Supply via getTokenSupply (authoritative): the parsed mint account's
    # supply field reads 0 for wrapped SOL, so do not trust it for supply.
    supply_txt = None
    sup, _ = http_post_json(SOLANA_RPC, {"jsonrpc": "2.0", "id": 2,
                                         "method": "getTokenSupply", "params": [mint]})
    sval = (sup.get("result") or {}).get("value", {}) if isinstance(sup, dict) else {}
    if sval.get("uiAmountString") is not None:
        supply_txt = sval["uiAmountString"]
    return {"ok": True,
            "mint_authority": info.get("mintAuthority"),
            "freeze_authority": info.get("freezeAuthority"),
            "supply": supply_txt,
            "decimals": info.get("decimals"),
            "initialized": info.get("isInitialized")}


def category_id_for(display_name):
    """Map a /coins/{id} category display name to its markets category_id."""
    global _category_id_cache
    if _category_id_cache is None:
        data, _ = cg_get("/coins/categories/list")
        _category_id_cache = data if isinstance(data, list) else []
        time.sleep(1.2)
    for c in _category_id_cache:
        if c.get("name") == display_name:
            return c.get("category_id", "")
    return ""


def fetch_comparables(category, exclude_id):
    if not category:
        return []
    cat_id = category_id_for(category)
    if not cat_id:
        return []
    data, _ = cg_get("/coins/markets", {
        "vs_currency": "usd", "category": cat_id,
        "order": "market_cap_desc", "per_page": 4, "page": 1,
        "sparkline": "false", "price_change_percentage": "24h,7d",
    })
    time.sleep(1.2)
    if not isinstance(data, list):
        return []
    return [c for c in data if c.get("id") != exclude_id][:3]


# Comparables should use a meaningful category, not the first one listed
# (a memecoin's first category is often a chain ecosystem, whose peers
# are unrelated). Prefer content categories over chain ecosystems.
PREFERRED_CATEGORIES = ["Meme", "Tokenized Stocks", "Smart Contract Platform",
                        "Decentralized Finance (DeFi)", "Solana Meme Coins",
                        "Tokenized Assets", "Solana Ecosystem"]


def pick_category(cats):
    for pref in PREFERRED_CATEGORIES:
        if pref in cats:
            return pref
    for c in cats:
        if not c.endswith("Ecosystem"):
            return c
    return cats[0] if cats else ""

def build_memo(query):
    sources = []
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    coin_id, mint, name, symbol = resolve(query)
    log(f"resolved {query!r} -> {name} ({symbol}) coin_id={coin_id} mint={mint or 'n/a'}")

    coin, _ = fetch_market(coin_id)
    md = (coin or {}).get("market_data", {}) or {}
    cats = (coin or {}).get("categories", []) or []
    category = pick_category(cats)
    sources.append(f"CoinGecko /coins/{coin_id} (market data) — "
                   f"{(PRO_BASE if API_KEY else PUBLIC_BASE)}/coins/{coin_id}")

    price = (md.get("current_price") or {}).get("usd")
    chg24 = md.get("price_change_percentage_24h")
    chg7 = md.get("price_change_percentage_7d")
    chg30 = md.get("price_change_percentage_30d")
    mcap = (md.get("market_cap") or {}).get("usd")
    vol24 = (md.get("total_volume") or {}).get("usd")
    fdv = md.get("fully_diluted_valuation", {}).get("usd") if isinstance(md.get("fully_diluted_valuation"), dict) else None
    ath = (md.get("ath") or {}).get("usd")
    ath_chg_raw = md.get("ath_change_percentage")
    ath_chg = (ath_chg_raw or {}).get("usd") if isinstance(ath_chg_raw, dict) else ath_chg_raw

    onchain_attrs, pools, onchain_source, info_attrs, holders_note = ({}, [], "n/a", {}, "")
    top_pool = None
    if mint:
        onchain_attrs, pools, onchain_source, info_attrs, holders_note = fetch_onchain(mint)
        sources.append(f"Onchain pools/token — {onchain_source}")
        if pools:
            # Rank by 24h volume (most-traded pool), not raw reserve: the
            # deepest reserve pool can be an illiquid oddity.
            def _vol24(p):
                try:
                    return float(((p.get("attributes") or {}).get("volume_usd") or {}).get("h24") or 0)
                except (TypeError, ValueError):
                    return 0.0
            top_pool = max(pools, key=_vol24).get("attributes", {})
    liq = top_pool.get("reserve_in_usd") if top_pool else None

    mint_info = fetch_mint_info(mint) if mint else {"ok": False, "note": "No Solana mint found for this coin."}
    sources.append("Solana JSON-RPC getAccountInfo (jsonParsed) — https://api.mainnet-beta.solana.com")
    # Supply fallback: the public RPC reports 0 for the wrapped-SOL mint
    # (a known quirk); fall back to CoinGecko circulating supply and say so.
    if mint_info.get("ok"):
        supply_txt = mint_info.get("supply")
        supply_note = ""
        if (not supply_txt or supply_txt == "0") and md.get("circulating_supply"):
            supply_txt = f"{float(md['circulating_supply']):,.2f}"
            supply_note = " (CoinGecko circulating supply — the Solana RPC reports 0 for this mint)"
        try:
            mint_info["supply_display"] = f"{float(supply_txt):,.2f}" if supply_txt else "n/a"
        except (TypeError, ValueError):
            mint_info["supply_display"] = supply_txt or "n/a"
        mint_info["supply_note"] = supply_note

    peers = fetch_comparables(category, coin_id)
    if peers:
        sources.append(f"CoinGecko /coins/markets?category={category} (comparables)")

    # ---- flags (transparent, rule-based; this is a data memo, not advice)
    # Positive signals vs watch-outs; the 7d direction is market context,
    # not a buy/sell signal, so it is reported separately.
    flags = []
    if mint_info.get("ok"):
        flags.append(("Mint authority revoked (no one can mint more)", mint_info.get("mint_authority") is None))
        flags.append(("Freeze authority revoked (no one can freeze holdings)", mint_info.get("freeze_authority") is None))
    try:
        flags.append(("24h volume above $100k (there is real trading)", float(vol24 or 0) > 100_000))
    except (TypeError, ValueError):
        pass
    try:
        flags.append(("Liquidity above $1M in the top pool", float(liq or 0) > 1_000_000))
    except (TypeError, ValueError):
        pass
    pool_age_days = None
    if top_pool and top_pool.get("pool_created_at"):
        try:
            created = datetime.fromisoformat(top_pool["pool_created_at"].replace("Z", "+00:00"))
            pool_age_days = (datetime.now(timezone.utc) - created).days
            flags.append((f"Top pool is {pool_age_days} days old (older than 90 days)", pool_age_days > 90))
        except ValueError:
            pass

    green = [t for t, ok in flags if ok]
    amber = [t for t, ok in flags if not ok]
    context = []
    try:
        d7 = float(chg7)
        context.append(f"7d change {d7:+.2f}% — the market is red this week" if d7 < 0
                       else f"7d change {d7:+.2f}% — up over the last week")
    except (TypeError, ValueError):
        pass

    lines = []
    lines.append(f"# Due-diligence memo: {name} ({symbol.upper() if symbol else ''})")
    lines.append("")
    lines.append(f"_Generated {now} by solana-dd (Long Tail Hackathon — AI Agents track). "
                 "Not financial advice._")
    lines.append("")
    lines.append(f"- **CoinGecko id:** `{coin_id}`")
    lines.append(f"- **Solana mint:** `{mint or 'n/a'}`")
    lines.append(f"- **Categories:** {', '.join(cats[:4]) if cats else 'n/a'}")
    lines.append("")
    lines.append("## Bottom line")
    if green or amber:
        lines.append(f"Signals in favour: {len(green)} — {'; '.join(green) if green else 'none'}.")
        lines.append(f"Watch-outs: {len(amber)} — {'; '.join(amber) if amber else 'none'}.")
    else:
        lines.append("Not enough live data to score signals — see the sections below.")
    if context:
        lines.append(f"Market context: {'; '.join(context)}.")
    lines.append("")
    lines.append("## Price & market")
    lines.append(f"- **Price:** {fmt_usd(price)}")
    lines.append(f"- **24h change:** {fmt_pct(chg24)} | **7d:** {fmt_pct(chg7)} | **30d:** {fmt_pct(chg30)}")
    lines.append(f"- **Market cap:** {fmt_usd(mcap)} | **FDV:** {fmt_usd(fdv)}")
    lines.append(f"- **24h volume:** {fmt_usd(vol24)}")
    if ath:
        ath_line = f"- **All-time high:** {fmt_usd(ath)}"
        if ath_chg is not None:
            ath_line += f" ({fmt_pct(ath_chg)} from ATH)"
        lines.append(ath_line)
    else:
        lines.append("- **All-time high:** n/a")
    lines.append("")
    lines.append("## Liquidity & pools")
    if top_pool:
        lines.append(f"- **Top pool:** {top_pool.get('name', 'n/a')} ({top_pool.get('address', '')})")
        lines.append(f"- **Pool liquidity:** {fmt_usd(liq)}")
        lines.append(f"- **Pool FDV:** {fmt_usd(top_pool.get('fdv_usd'))}")
        pc = top_pool.get("price_change_percentage", {}) or {}
        lines.append(f"- **Pool price change 24h:** {fmt_pct(pc.get('h24'))} | 1h: {fmt_pct(pc.get('h1'))}")
        tx = top_pool.get("transactions", {}) or {}
        h24 = tx.get("h24", {}) or {}
        lines.append(f"- **Pool transactions 24h:** {fmt_num(h24.get('buys'))} buys / {fmt_num(h24.get('sells'))} sells, "
                     f"{fmt_num(h24.get('unique_traders'))} unique traders")
        lines.append(f"- **Pool created:** {top_pool.get('pool_created_at', 'n/a')}")
        lines.append(f"- **Onchain data via:** {onchain_source}")
    else:
        lines.append("- No pool data returned for this mint (see Sources).")
        lines.append(f"- **Onchain data via:** {onchain_source}")
    lines.append("")
    lines.append("## Holders")
    lines.append(f"- {holders_note}")
    lines.append("")
    lines.append("## Security (read from Solana itself + Token Info)")
    if mint_info.get("ok"):
        lines.append(f"- **Mint authority:** {'REVOKED (null) — no one can mint more' if mint_info.get('mint_authority') is None else mint_info.get('mint_authority')}")
        lines.append(f"- **Freeze authority:** {'REVOKED (null) — no one can freeze holdings' if mint_info.get('freeze_authority') is None else mint_info.get('freeze_authority')}")
        lines.append(f"- **Total supply:** {mint_info.get('supply_display', 'n/a')} tokens ({mint_info.get('decimals')} decimals){mint_info.get('supply_note', '')}")
        lines.append("- _Source: Solana JSON-RPC `getAccountInfo` (jsonParsed) + `getTokenSupply` — the mint account itself, not an aggregator._")
    else:
        lines.append(f"- {mint_info.get('note', 'Unavailable.')}")
    if info_attrs:
        lines.append(f"- **Token Info mint authority:** {info_attrs.get('mint_authority', 'n/a')} | "
                     f"**freeze authority:** {info_attrs.get('freeze_authority', 'n/a')} | "
                     f"**honeypot flag:** {info_attrs.get('is_honeypot', 'n/a')}")
        if info_attrs.get("gt_score") is not None:
            lines.append(f"- **GeckoTerminal score:** {info_attrs.get('gt_score')} (verified: {info_attrs.get('gt_verified')})")
        if info_attrs.get("developer_holding_percentage") is not None:
            lines.append(f"- **Developer holding:** {info_attrs.get('developer_holding_percentage')}% of supply")
        lines.append("- _Source: Token Info endpoint (CoinGecko Pro /onchain with a key, "
                     "GeckoTerminal /info keyless)._")
    lines.append("")
    lines.append("## Comparables")
    if peers:
        lines.append(f"Same category (`{category}`), by market cap:")
        for p in peers:
            lines.append(f"- **{p.get('name')} ({(p.get('symbol') or '').upper()})** — "
                         f"{fmt_usd(p.get('current_price'))}, 24h {fmt_pct(p.get('price_change_percentage_24h'))}, "
                         f"7d {fmt_pct(p.get('price_change_percentage_7d_in_currency'))}, "
                         f"mcap {fmt_usd(p.get('market_cap'))}")
    else:
        lines.append("- No comparables returned (no category, or the category listing failed).")
    lines.append("")
    lines.append("## Sources (every figure above traces to one of these)")
    for s in sources:
        lines.append(f"- {s}")
    lines.append("- CoinGecko API key used: " + ("yes (Pro /onchain endpoints)" if API_KEY else "no — keyless run (public API + GeckoTerminal fallback)"))
    lines.append("")
    lines.append("_Disclaimer: automated memo from public data. Not investment advice. "
                 "Verify before acting; token data changes fast._")
    memo = "\n".join(lines)

    raw = {"query": query, "coin_id": coin_id, "mint": mint, "name": name, "symbol": symbol,
           "generated_at": now, "api_key_used": bool(API_KEY),
           "market": {"price_usd": price, "chg_24h": chg24, "chg_7d": chg7, "chg_30d": chg30,
                      "market_cap_usd": mcap, "fdv_usd": fdv, "volume_24h_usd": vol24,
                      "ath_usd": ath, "ath_change_pct": ath_chg, "categories": cats},
           "liquidity_usd_top_pool": liq, "top_pool": top_pool, "onchain_source": onchain_source,
           "token_info": info_attrs, "holders_note": holders_note, "mint_info": mint_info,
           "comparables": peers, "sources": sources,
           "flags_for": green, "flags_against": amber}
    return memo, raw


def main(argv):
    args = [a for a in argv[1:] if not a.startswith("--")]
    out = None
    mint_arg = None
    want_json = False
    i = 1
    while i < len(argv):
        a = argv[i]
        if a == "--out" and i + 1 < len(argv):
            out = argv[i + 1]
            i += 2
        elif a == "--mint" and i + 1 < len(argv):
            mint_arg = argv[i + 1]
            i += 2
        elif a == "--json":
            want_json = True
            i += 1
        elif a in ("-h", "--help"):
            print(__doc__)
            return 0
        else:
            i += 1
    query = mint_arg or (args[0] if args else "")
    if not query:
        print("usage: python3 solana_dd.py <TICKER|MINT> [--mint ADDR] [--out FILE] [--json]")
        print("example: python3 solana_dd.py BONK --out examples/bonk.md")
        return 2
    memo, raw = build_memo(query)
    if want_json:
        text = json.dumps(raw, indent=2, default=str)
    else:
        text = memo
    print(text)
    if out:
        parent = os.path.dirname(os.path.abspath(out))
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(out, "w", encoding="utf-8") as f:
            f.write(text + "\n")
        log(f"wrote {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
