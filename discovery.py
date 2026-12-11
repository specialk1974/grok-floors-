"""Auto-discovery: the floor bots find their own coins from public DEX Screener feeds.

Discovery only produces LEADS. Every discovered coin still goes through the six
rules on fresh pair data, and a paper fill still needs your approved setup.
Promoted/boosted listings are leads only; rule 6 is judged on market data.

Feeds (all public, read-only, api.dexscreener.com):
  Pump.fun   Solana tokens whose mint ends in "pump" from the latest token
             profiles, latest boosts and top boosts, plus PumpSwap pairs from search.
  Robinhood  Robinhood Chain (chainId "robinhood") tokens from profiles, boosts
             and search.
  Fomo       Other Solana tokens from the latest profiles and boosts, ranked by
             1h price change x 1h volume (momentum).
  Hyperliquid  BTC and ETH order books (always on, observe only).
"""
from __future__ import annotations

import csv
from pathlib import Path
from typing import Any

PROFILES = "https://api.dexscreener.com/token-profiles/latest/v1"
BOOSTS_LATEST = "https://api.dexscreener.com/token-boosts/latest/v1"
BOOSTS_TOP = "https://api.dexscreener.com/token-boosts/top/v1"
SEARCH = "https://api.dexscreener.com/latest/dex/search?q={q}"
TOKENS = "https://api.dexscreener.com/tokens/v1/{chain}/{addrs}"

AUTO_FIELDS = ["floor", "chain", "token_id", "pair_id", "label", "discovered_utc", "source", "score"]
DEFAULTS = {
    "enabled": True, "refresh_minutes": 15, "per_floor": 8, "min_liquidity_usd": 40000,
    "robinhood_queries": ["robinhood", "hood"], "fomo_queries": [], "pump_queries": ["pump"],
    "min_volume_h1_usd": 25000,
}


def _num(v: Any) -> float:
    try:
        x = float(v)
        return x if x == x else 0.0
    except (TypeError, ValueError):
        return 0.0


def _get(http, url: str) -> Any:
    try:
        return http.get(url)
    except Exception:  # noqa: BLE001  (one dead feed must not stop the others)
        return None


def _leads(http, settings: dict) -> tuple[dict[str, dict[str, set]], dict[str, dict]]:
    """Collect candidate token addresses per chain with the feed that found them,
    plus any pair objects that came with search results."""
    leads: dict[str, dict[str, set]] = {"solana": {}, "robinhood": {}}
    pairs: dict[str, dict] = {}

    def add(chain: str, addr: str, src: str) -> None:
        chain = (chain or "").lower()
        if chain in leads and addr:
            leads[chain].setdefault(addr, set()).add(src)

    for url, src in ((PROFILES, "profile"), (BOOSTS_LATEST, "boost"), (BOOSTS_TOP, "top-boost")):
        data = _get(http, url)
        if isinstance(data, list):
            for it in data:
                if isinstance(it, dict):
                    add(it.get("chainId", ""), str(it.get("tokenAddress", "")), src)
    queries = (settings["pump_queries"] + settings["robinhood_queries"] + settings["fomo_queries"])
    for q in queries:
        data = _get(http, SEARCH.format(q=q))
        for p in (data or {}).get("pairs") or []:
            if not isinstance(p, dict):
                continue
            chain = str(p.get("chainId", "")).lower()
            addr = str((p.get("baseToken") or {}).get("address", ""))
            if chain in leads and addr:
                add(chain, addr, "search")
                pairs.setdefault(f"{chain}:{addr}", p)
    return leads, pairs


def _best_pairs(http, chain: str, addrs: list[str], known: dict[str, dict]) -> dict[str, dict]:
    """Highest-liquidity pair per token, using the batch tokens endpoint (30 per call)."""
    best: dict[str, dict] = {}

    def consider(p: dict) -> None:
        addr = str((p.get("baseToken") or {}).get("address", ""))
        if str(p.get("chainId", "")).lower() != chain or addr not in addrs:
            return
        cur = best.get(addr)
        if cur is None or _num((p.get("liquidity") or {}).get("usd")) > _num((cur.get("liquidity") or {}).get("usd")):
            best[addr] = p
    for i in range(0, len(addrs), 30):
        data = _get(http, TOKENS.format(chain=chain, addrs=",".join(addrs[i:i + 30])))
        for p in data if isinstance(data, list) else []:
            if isinstance(p, dict):
                consider(p)
    for k, p in known.items():
        if k.startswith(chain + ":"):
            consider(p)
    return best


def discover(http, cfg: dict, keep: set[str] | None = None) -> tuple[list[dict], dict[str, int]]:
    """Return (auto watchlist rows, count per floor)."""
    s = dict(DEFAULTS, **(cfg.get("discovery") or {}))
    leads, search_pairs = _leads(http, s)
    rows: list[dict] = []
    counts = {"Pump.fun": 0, "Robinhood": 0, "Fomo": 0}
    taken: set[str] = set()
    for chain in ("solana", "robinhood"):
        addrs = list(leads[chain].keys())[:150]
        if not addrs:
            continue
        best = _best_pairs(http, chain, addrs, search_pairs)
        scored = []
        for addr, p in best.items():
            liq = _num((p.get("liquidity") or {}).get("usd"))
            if liq < s["min_liquidity_usd"]:
                continue
            vol = _num((p.get("volume") or {}).get("h1"))
            chg = _num((p.get("priceChange") or {}).get("h1"))
            dex = str(p.get("dexId", "")).lower()
            if chain == "robinhood":
                floor = "Robinhood"
            elif addr.lower().endswith("pump") or dex.startswith("pump"):
                floor = "Pump.fun"
            else:
                floor = "Fomo"
            if chain == "solana" and vol < s["min_volume_h1_usd"]:
                continue  # dead pool, not worth a desk
            if floor == "Fomo" and leads[chain].get(addr, set()) <= {"search"}:
                continue  # FOMO = tokens the market is actively promoting/trending, not ticker look-alikes
            score = vol * max(chg, 0.1) if floor == "Fomo" else vol
            scored.append((floor, score, addr, p))
        for floor in ("Pump.fun", "Robinhood", "Fomo"):
            picks = sorted((x for x in scored if x[0] == floor), key=lambda x: -x[1])[: s["per_floor"]]
            for _, score, addr, p in picks:
                key = f"{chain}:{addr.lower() if addr.startswith('0x') else addr}"
                if key in taken:
                    continue
                taken.add(key)
                sym = str((p.get("baseToken") or {}).get("symbol", ""))[:16] or addr[:6]
                rows.append({"floor": floor, "chain": chain, "token_id": addr, "pair_id": p.get("pairAddress", ""),
                             "label": sym, "source": "+".join(sorted(leads[chain].get(addr, {"search"}))),
                             "score": round(score, 2)})
                counts[floor] += 1
    return rows, counts


def write_auto(path: Path, rows: list[dict], utc: str, keep_rows: list[dict] | None = None) -> None:
    seen = set()
    out = []
    for r in (keep_rows or []) + rows:
        k = (r["chain"], r["token_id"])
        if k in seen or not r.get("pair_id"):
            continue
        seen.add(k)
        out.append(dict(r, discovered_utc=r.get("discovered_utc") or utc))
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=AUTO_FIELDS, extrasaction="ignore")
        w.writeheader()
        w.writerows(out)
    tmp.replace(path)
