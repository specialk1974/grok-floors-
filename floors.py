#!/usr/bin/env python3
"""Four-floor PAPER research desk.

Floors: Pump.fun, Robinhood, Fomo (DEX pools via DEX Screener) and
Hyperliquid (BTC/ETH order books, observe only).

PAPER ONLY. This program never sends orders, never calls Hyperliquid's
/exchange endpoint, never loads wallet keys and only talks to an allow-list
of public read-only hosts (plus the optional Jev reviewer).

Commands:
  check-data            fetch every watchlist entry once and print data health
  scan                  fetch, apply the six gates, rank WATCH candidates
  paper-step            scan + process exits, approvals and paper fills
  run --minutes N       paper-step every interval for N minutes, then finalize
  report                write output/report.html from the logs
  approve ...           record a human-reviewed setup for a WATCH snapshot
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import html
import json
import math
import os
import signal
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

try:
    from paths import DATA as ROOT  # data folder (project folder, or %LOCALAPPDATA% for the .exe)
except ImportError:  # pragma: no cover
    ROOT = Path(__file__).resolve().parent
FLOORS = ("Pump.fun", "Robinhood", "Fomo", "Hyperliquid")
DEX_FLOORS = ("Pump.fun", "Robinhood", "Fomo")

DEXSCREENER_PAIR_URL = "https://api.dexscreener.com/latest/dex/pairs/{chain}/{pair}"
HYPERLIQUID_INFO_URL = "https://api.hyperliquid.xyz/info"
ALLOWED_HOSTS = {"api.dexscreener.com", "api.hyperliquid.xyz"}
FORBIDDEN_PATH_PARTS = ("/exchange", "/order", "/trade", "/swap")

SNAPSHOT_FIELDS = [
    "snapshot_id", "retrieved_utc", "observed_utc", "floor", "floors", "chain",
    "token_id", "pair_id", "label", "source", "status", "price_usd",
    "liquidity_usd", "volume_h1", "buys_h1", "sells_h1", "change_m5",
    "best_bid", "best_ask", "bid_depth_usd", "ask_depth_usd", "error",
    "change_h1", "change_h6",
]
DECISION_FIELDS = [
    "utc", "kind", "floor", "chain", "token_id", "snapshot_id", "r1_liquidity",
    "r2_volume", "r3_no_chase", "r4_flow", "r5_loss_block", "r6_evidence",
    "verdict", "rank", "reason",
]
TRADE_FIELDS = [
    "ticket_id", "approval_id", "reviewer", "floor", "chain", "token_id",
    "entry_utc", "entry_snapshot_id", "entry_observed", "entry_fill", "stop",
    "target", "units", "notional", "entry_costs", "exit_utc", "exit_snapshot_id",
    "exit_observed", "exit_fill", "exit_costs", "total_costs", "net_pnl",
    "status", "exit_reason",
]
EQUITY_FIELDS = ["utc", "cash", "marked_positions", "equity", "open_positions",
                 "exposure", "entries_halted", "unresolved"]
APPROVAL_FIELDS = ["approval_id", "created_utc", "chain", "token_id", "snapshot_id",
                   "trigger_type", "entry_trigger", "stop", "target",
                   "contract_review", "setup_note", "reviewer", "social_only"]
AUTO_APPROVAL_FIELDS = APPROVAL_FIELDS + ["ttl_seconds"]
STRATEGY_VERSION = 2
AUTO_TRADE_DEFAULTS = {
    "enabled": True,            # paper only: the bots write and fill their own setups
    "stop_pct": 0.08,           # stop 8% under the trigger (5% was inside normal 1-min noise)
    "reward_risk": 2.5,         # target = 2.5x the stop distance (covers ~2% round-trip cost)
    "max_new_per_step": 1,      # at most this many new auto setups per scan
    "min_change_h1_pct": 0.0,   # trend filter: bots never buy a coin that is down over 1h ...
    "min_change_h6_pct": 0.0,   # ... or down over 6h (research: READY coins that were falling lost)
    "floor_loss_streak": 2,     # this many losses in a row on one floor ...
    "floor_pause_minutes": 60,  # ... pauses new bot setups on that floor for this long
    "min_quotes": 1,            # set up on the first READY scan; the fill still needs a later quote
    "max_hold_minutes": 180,    # close at the observed price after this long (0 = never)
    "ttl_seconds": 420,         # auto setups wait one scan interval (+ margin) for a later quote
}


def auto_cfg(cfg: dict) -> dict:
    """Auto-trade is always on (paper). A saved "enabled": false from an older
    version is ignored on purpose; only the test suite can switch it off."""
    a = dict(AUTO_TRADE_DEFAULTS, **(cfg.get("auto_trade") or {}))
    a["enabled"] = not a.get("force_off_for_tests", False)
    return a
MANUAL_FIELDS = ["floor", "chain", "token_id", "pair_id", "observed_utc", "price_usd",
                 "liquidity_usd", "volume_h1", "buys_h1", "sells_h1", "change_m5",
                 "source", "verified_by"]


# --------------------------------------------------------------------------- utils

def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc(s: str | None) -> datetime | None:
    if not s:
        return None
    s = s.strip()
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def fnum(v: Any) -> float | None:
    """Parse a number; anything missing or non-finite becomes None (never 0)."""
    if v is None or v == "":
        return None
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def key_of(chain: str, token_id: str) -> str:
    chain = (chain or "").strip().lower()
    token = (token_id or "").strip()
    # EVM addresses are case-insensitive; Solana mints are not.
    if token.startswith("0x"):
        token = token.lower()
    return f"{chain}:{token}"


# Strategy v2 (research run, Dec 2026): the old v1 values are replaced once on load.
STRATEGY_V2 = {
    "auto_trade": {"stop_pct": 0.08, "reward_risk": 2.5, "max_new_per_step": 1,
                   "min_change_h1_pct": 0.0, "min_change_h6_pct": 0.0,
                   "floor_loss_streak": 2, "floor_pause_minutes": 60},
    "discovery": {"min_liquidity_usd": 40000, "min_volume_h1_usd": 25000},
}


def migrate_config(cfg: dict) -> bool:
    """Bring an older saved config up to the current strategy. Returns True if changed."""
    if int(cfg.get("strategy_version", 1)) >= STRATEGY_VERSION:
        return False
    for section, vals in STRATEGY_V2.items():
        cfg.setdefault(section, {}).update(vals)
    cfg["strategy_version"] = STRATEGY_VERSION
    return True


def load_config(path: Path | None = None) -> dict:
    path = path or ROOT / "config.json"
    with open(path, encoding="utf-8") as f:
        cfg = json.load(f)
    if migrate_config(cfg):
        try:
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
            os.replace(tmp, path)
        except OSError:
            pass  # read-only config: the migrated values still apply in memory
    return cfg


def read_csv(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with open(path, newline="", encoding="utf-8") as f:
        return [dict(r) for r in csv.DictReader(f)]


def append_csv(path: Path, fields: list[str], rows: list[dict]) -> None:
    if not rows:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    new = not path.exists() or path.stat().st_size == 0
    if not new:
        with open(path, newline="", encoding="utf-8") as f:
            header = next(csv.reader(f), [])
        if header != fields:  # columns changed in a newer version: start a fresh file
            path.replace(path.with_name(f"{path.stem}.old-{int(time.time())}{path.suffix}"))
            new = True
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        if new:
            w.writeheader()
        for r in rows:
            w.writerow({k: ("" if r.get(k) is None else r.get(k)) for k in fields})


def write_csv(path: Path, fields: list[str], rows: list[dict]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({k: ("" if r.get(k) is None else r.get(k)) for k in fields})
    os.replace(tmp, path)


def r6(x: float | None) -> float | None:
    return None if x is None else round(x, 6)


# --------------------------------------------------------------------------- http

class BlockedRequest(RuntimeError):
    pass


def guard_url(url: str, extra_hosts: set[str] | None = None) -> None:
    """Refuse anything that is not a read-only call to an allow-listed host."""
    from urllib.parse import urlparse
    u = urlparse(url)
    hosts = ALLOWED_HOSTS | (extra_hosts or set())
    if u.scheme != "https" or u.hostname not in hosts:
        raise BlockedRequest(f"host not allowed: {u.hostname}")
    path = u.path.lower()
    if any(p in path for p in FORBIDDEN_PATH_PARTS):
        raise BlockedRequest(f"path not allowed: {u.path}")


class Http:
    """Tiny JSON client with timeout, retry and exponential backoff."""

    def __init__(self, timeout: float = 15, retries: int = 3, backoff: float = 2.0,
                 extra_hosts: set[str] | None = None, sleep: Callable[[float], None] = time.sleep):
        self.timeout, self.retries, self.backoff = timeout, retries, backoff
        self.extra_hosts = extra_hosts or set()
        self.sleep = sleep

    def request(self, method: str, url: str, body: dict | None = None,
                headers: dict | None = None) -> Any:
        guard_url(url, self.extra_hosts)
        data = json.dumps(body).encode() if body is not None else None
        hdrs = {"Accept": "application/json", "User-Agent": "paper-research-desk/1.0"}
        if data is not None:
            hdrs["Content-Type"] = "application/json"
        hdrs.update(headers or {})
        last_err = "unknown error"
        for attempt in range(self.retries + 1):
            try:
                req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                last_err = f"HTTP {e.code}"
                if e.code not in (408, 425, 429, 500, 502, 503, 504, 529):
                    break
            except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as e:
                last_err = type(e).__name__
            if attempt < self.retries:
                self.sleep(self.backoff * (2 ** attempt))
        raise RuntimeError(last_err)  # never includes headers or keys

    def get(self, url: str) -> Any:
        return self.request("GET", url)

    def post(self, url: str, body: dict, headers: dict | None = None) -> Any:
        return self.request("POST", url, body, headers)


# --------------------------------------------------------------------------- watchlist

@dataclass
class WatchItem:
    floor: str
    chain: str
    token_id: str
    pair_id: str
    label: str
    floors: list[str] = field(default_factory=list)

    @property
    def key(self) -> str:
        return key_of(self.chain, self.token_id)

    @property
    def is_hyperliquid(self) -> bool:
        return self.floor == "Hyperliquid" or self.chain.lower() == "hyperliquid"


def load_watchlist(path: Path) -> tuple[list[WatchItem], list[str]]:
    """Load and de-duplicate by chain/token. Returns (items, warnings)."""
    items: dict[str, WatchItem] = {}
    warnings: list[str] = []
    for i, r in enumerate(read_csv(path), start=2):
        floor = (r.get("floor") or "").strip()
        chain = (r.get("chain") or "").strip().lower()
        token = (r.get("token_id") or "").strip()
        pair = (r.get("pair_id") or "").strip()
        if floor not in FLOORS:
            warnings.append(f"line {i}: unknown floor '{floor}' (use {', '.join(FLOORS)})")
            continue
        if not chain or not token or not pair:
            warnings.append(f"line {i}: chain, token_id and pair_id are required")
            continue
        k = key_of(chain, token)
        if k in items:
            if floor not in items[k].floors:
                items[k].floors.append(floor)
            warnings.append(f"line {i}: duplicate {k} merged into floor {items[k].floor}")
            continue
        items[k] = WatchItem(floor, chain, token, pair, (r.get("label") or "").strip(), [floor])
    return list(items.values()), warnings


# --------------------------------------------------------------------------- collection

def snapshot_id_for(retrieved: str, k: str) -> str:
    return "S" + hashlib.sha1(f"{retrieved}|{k}".encode()).hexdigest()[:12]


def parse_dexscreener(payload: Any, item: WatchItem) -> dict:
    """Extract the fields we use. Missing values stay None. Base token must match."""
    out: dict[str, Any] = {"status": "OK", "error": ""}
    pairs = []
    if isinstance(payload, dict):
        if isinstance(payload.get("pairs"), list):
            pairs = payload["pairs"]
        elif isinstance(payload.get("pair"), dict):
            pairs = [payload["pair"]]
    pair = None
    for p in pairs:
        if isinstance(p, dict) and str(p.get("pairAddress", "")).lower() == item.pair_id.lower():
            pair = p
            break
    if pair is None and len(pairs) == 1 and isinstance(pairs[0], dict):
        pair = pairs[0]
    if pair is None:
        return {"status": "MISSING", "error": "pair not found"}
    base = str((pair.get("baseToken") or {}).get("address", ""))
    if key_of(item.chain, base) != item.key:
        return {"status": "MISMATCH", "error": "baseToken.address does not match token_id"}
    if str(pair.get("chainId", item.chain)).lower() != item.chain:
        return {"status": "MISMATCH", "error": "chainId does not match"}
    out["price_usd"] = fnum(pair.get("priceUsd"))
    out["liquidity_usd"] = fnum((pair.get("liquidity") or {}).get("usd"))
    out["volume_h1"] = fnum((pair.get("volume") or {}).get("h1"))
    h1 = (pair.get("txns") or {}).get("h1") or {}
    out["buys_h1"] = fnum(h1.get("buys"))
    out["sells_h1"] = fnum(h1.get("sells"))
    out["change_m5"] = fnum((pair.get("priceChange") or {}).get("m5"))
    out["change_h1"] = fnum((pair.get("priceChange") or {}).get("h1"))
    out["change_h6"] = fnum((pair.get("priceChange") or {}).get("h6"))
    if out["price_usd"] is None:
        out["status"] = "MISSING"
        out["error"] = "priceUsd missing"
    return out


def parse_l2book(payload: Any, levels: int) -> dict:
    try:
        bids, asks = payload["levels"][0], payload["levels"][1]
        best_bid, best_ask = float(bids[0]["px"]), float(asks[0]["px"])
        bd = sum(float(l["px"]) * float(l["sz"]) for l in bids[:levels])
        ad = sum(float(l["px"]) * float(l["sz"]) for l in asks[:levels])
    except (KeyError, IndexError, TypeError, ValueError):
        return {"status": "MISSING", "error": "l2Book incomplete"}
    obs = None
    if isinstance(payload.get("time"), (int, float)):
        obs = iso(datetime.fromtimestamp(payload["time"] / 1000, tz=timezone.utc))
    return {"status": "OK", "error": "", "best_bid": best_bid, "best_ask": best_ask,
            "bid_depth_usd": round(bd, 2), "ask_depth_usd": round(ad, 2), "observed_utc": obs}


class Collector:
    def __init__(self, cfg: dict, out: Path, http: Http | None = None,
                 clock: Callable[[], datetime] = utcnow, manual_path: Path | None = None):
        d = cfg["data"]
        self.cfg, self.out, self.clock = cfg, out, clock
        self.http = http or Http(d["http_timeout_seconds"], d["http_retries"], d["backoff_seconds"])
        self.manual_path = manual_path or ROOT / "manual_snapshots.csv"

    def _raw(self, snap_id: str, retrieved: str, item: WatchItem, payload: Any) -> None:
        raw = self.out / "raw" / f"{retrieved[:10]}.jsonl"
        raw.parent.mkdir(parents=True, exist_ok=True)
        with open(raw, "a", encoding="utf-8") as f:
            f.write(json.dumps({"snapshot_id": snap_id, "retrieved_utc": retrieved,
                                "key": item.key, "pair_id": item.pair_id,
                                "payload": payload}) + "\n")

    def _manual(self, item: WatchItem, now: datetime) -> dict | None:
        """Newest verified manual snapshot for this token that is still fresh."""
        best = None
        for r in read_csv(self.manual_path):
            if key_of(r.get("chain", ""), r.get("token_id", "")) != item.key:
                continue
            if not (r.get("verified_by") or "").strip():
                continue
            if "social" in (r.get("source") or "").lower():
                continue
            t = parse_utc(r.get("observed_utc"))
            if t is None or t > now:
                continue
            if best is None or t > best[0]:
                best = (t, r)
        if best is None:
            return None
        t, r = best
        return {"status": "OK", "error": "", "observed_utc": iso(t),
                "source": f"manual:{(r.get('source') or '').strip()}|by:{r['verified_by'].strip()}",
                "price_usd": fnum(r.get("price_usd")), "liquidity_usd": fnum(r.get("liquidity_usd")),
                "volume_h1": fnum(r.get("volume_h1")), "buys_h1": fnum(r.get("buys_h1")),
                "sells_h1": fnum(r.get("sells_h1")), "change_m5": fnum(r.get("change_m5")),
                "change_h1": fnum(r.get("change_h1")), "change_h6": fnum(r.get("change_h6"))}

    def collect(self, items: list[WatchItem], state: "State") -> list[dict]:
        snaps = []
        for item in items:
            now = self.clock()
            retrieved = iso(now)
            sid = snapshot_id_for(retrieved, item.key)
            snap = {"snapshot_id": sid, "retrieved_utc": retrieved, "floor": item.floor,
                    "floors": "|".join(item.floors), "chain": item.chain,
                    "token_id": item.token_id, "pair_id": item.pair_id, "label": item.label}
            if item.is_hyperliquid:
                snap["source"] = "hyperliquid:l2Book"
                try:
                    payload = self.http.post(HYPERLIQUID_INFO_URL, {"type": "l2Book", "coin": item.token_id})
                    self._raw(sid, retrieved, item, payload)
                    snap.update(parse_l2book(payload, self.cfg["data"]["hyperliquid_depth_levels"]))
                except Exception as e:  # noqa: BLE001
                    snap.update({"status": "ERROR", "error": str(e)[:120]})
            else:
                snap["source"] = "dexscreener:pairs"
                try:
                    url = DEXSCREENER_PAIR_URL.format(chain=item.chain, pair=item.pair_id)
                    payload = self.http.get(url)
                    self._raw(sid, retrieved, item, payload)
                    snap.update(parse_dexscreener(payload, item))
                except Exception as e:  # noqa: BLE001
                    snap.update({"status": "ERROR", "error": str(e)[:120]})
                if snap["status"] != "OK":
                    manual = self._manual(item, now)
                    if manual:
                        snap.update(manual)
                self._source_freshness(snap, state, now)
            snaps.append(snap)
        append_csv(self.out / "snapshots.csv", SNAPSHOT_FIELDS, snaps)
        return snaps

    def _source_freshness(self, snap: dict, state: "State", now: datetime) -> None:
        """Retrieval time alone does not prove freshness: if every market field
        is unchanged for too long, or a manual observation is old, mark STALE."""
        if snap.get("status") != "OK":
            return
        d = self.cfg["data"]
        if snap.get("observed_utc"):
            t = parse_utc(snap["observed_utc"])
            if t is None or (now - t).total_seconds() > d["stale_seconds"]:
                snap["status"], snap["error"] = "STALE", "observation too old"
                return
        fp = json.dumps([snap.get(k) for k in ("price_usd", "liquidity_usd", "volume_h1",
                                                "buys_h1", "sells_h1", "change_m5")])
        k = key_of(snap["chain"], snap["token_id"])
        prev = state.data["fingerprints"].get(k)
        if prev is None or prev["fp"] != fp:
            state.data["fingerprints"][k] = {"fp": fp, "since": iso(now)}
            return
        since = parse_utc(prev["since"]) or now
        if (now - since).total_seconds() > d["unchanged_source_max_seconds"]:
            snap["status"], snap["error"] = "STALE", "source values unchanged"


# --------------------------------------------------------------------------- gates

RULE_KEYS = ["r1_liquidity", "r2_volume", "r3_no_chase", "r4_flow", "r5_loss_block", "r6_evidence"]


def evaluate_gates(snap: dict, closed_losses: int, cfg: dict, now: datetime) -> dict:
    """Apply the six rules. Returns verdicts (PASS/FAIL/MISSING), verdict
    (WATCH/SKIP/OBSERVE) and reason. Any missing input fails closed."""
    g = cfg["gates"]
    res = {k: "" for k in RULE_KEYS}
    floor = snap.get("floor", "")
    if floor == "Hyperliquid" or snap.get("chain") == "hyperliquid":
        res.update({"verdict": "OBSERVE",
                    "reason": "observation only; book depth is not pool liquidity"
                    if snap.get("status") == "OK" else f"no data: {snap.get('error') or snap.get('status')}"})
        return res
    reasons = []
    status = snap.get("status")
    retrieved = parse_utc(snap.get("retrieved_utc"))
    if status != "OK":
        reasons.append(f"data {status}: {snap.get('error', '')}".strip())
    elif retrieved is None or (now - retrieved).total_seconds() > cfg["data"]["stale_seconds"]:
        reasons.append("data STALE: snapshot older than limit")
    liq, vol = fnum(snap.get("liquidity_usd")), fnum(snap.get("volume_h1"))
    buys, sells, chg = fnum(snap.get("buys_h1")), fnum(snap.get("sells_h1")), fnum(snap.get("change_m5"))

    def rule(k: str, value_ok: bool | None, why: str) -> None:
        if value_ok is None:
            res[k] = "MISSING"
            reasons.append(f"{k}: missing data")
        elif value_ok:
            res[k] = "PASS"
        else:
            res[k] = "FAIL"
            reasons.append(f"{k}: {why}")

    rule("r1_liquidity", None if liq is None else liq >= g["min_liquidity_usd"],
         f"liquidity {liq} < {g['min_liquidity_usd']}")
    rule("r2_volume", None if vol is None else vol > g["min_volume_h1_usd"],
         f"1h volume {vol} <= {g['min_volume_h1_usd']}")
    rule("r3_no_chase", None if chg is None else chg < g["max_change_m5_pct"],
         f"5m change {chg}% >= +{g['max_change_m5_pct']}%")
    if buys is None or sells is None:
        rule("r4_flow", None, "")
    else:
        rule("r4_flow", buys > 0 and sells < g["sell_buy_ratio_reject"] * buys,
             "zero 1h buys" if buys <= 0 else f"sells {int(sells)} >= {g['sell_buy_ratio_reject']}x buys {int(buys)}")
    rule("r5_loss_block", closed_losses < g["max_closed_losses_per_token"],
         f"{closed_losses} closed losing paper trades this session")
    src = (snap.get("source") or "").lower()
    evidence_ok = status == "OK" and ("social" not in src) and (
        src.startswith("dexscreener") or (src.startswith("manual:") and "|by:" in src))
    rule("r6_evidence", evidence_ok, "no verified market observation (social post alone never qualifies)")
    res["verdict"] = "WATCH" if not reasons else "SKIP"
    res["reason"] = "all six checks pass; READY for the bots" if not reasons else "; ".join(reasons)
    return res


def rank_watch(rows: list[tuple[dict, dict]]) -> list[tuple[dict, dict]]:
    """Rank WATCH by 1h volume / liquidity (desc), ties by liquidity (desc)."""
    watch = [(s, d) for s, d in rows if d["verdict"] == "WATCH"]
    watch.sort(key=lambda sd: (-(fnum(sd[0]["volume_h1"]) / fnum(sd[0]["liquidity_usd"])),
                               -fnum(sd[0]["liquidity_usd"])))
    for i, (_, d) in enumerate(watch, 1):
        d["rank"] = i
    return watch


# --------------------------------------------------------------------------- state

class State:
    def __init__(self, path: Path, cfg: dict):
        self.path = path
        self.data: dict[str, Any] = {
            "version": 1, "session_start": None, "cash": cfg["paper"]["starting_cash"],
            "starting_cash": cfg["paper"]["starting_cash"], "positions": {},
            "closed": [], "losses": {}, "approvals": {}, "entries_halted": False,
            "halt_reason": "", "last_step_utc": None, "last_prices": {},
            "fingerprints": {}, "ticket_seq": 0,
        }
        if path.exists():
            with open(path, encoding="utf-8") as f:
                self.data.update(json.load(f))

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.data, f, indent=2, sort_keys=True)
        os.replace(tmp, self.path)

    def losses(self, k: str) -> int:
        return int(self.data["losses"].get(k, 0))


# --------------------------------------------------------------------------- jev

def jev_review(cfg: dict, state_obj: dict, http: Http | None = None,
               env: dict | None = None) -> tuple[bool, str]:
    """Optional TypeSafe Jev second review. Returns (ok, label). Any error,
    malformed or out-of-range probability blocks the ticket. Never overrides
    numeric gates (it is only consulted after they pass)."""
    j = cfg["jev"]
    env = os.environ if env is None else env
    key = env.get("TYPESAFE_API_KEY", "")
    if not j.get("enabled") or not key:
        return False, "JEV_UNAVAILABLE"
    from urllib.parse import urlparse
    host = urlparse(j["endpoint"]).hostname or ""
    http = http or Http(j.get("timeout_seconds", 20), 2, 2.0, extra_hosts={host})
    http.extra_hosts = set(http.extra_hosts) | {host}
    body = {
        "model": j.get("model", "jev-latest"),
        "state": state_obj,
        "questions": {
            "A": {"type": "noul", "instructions":
                  "Does the state contain complete verified market evidence and a documented "
                  "setup (entry trigger, stop, target, snapshot id and UTC time) that supports "
                  "further paper research?"},
            "B": {"type": "noul", "instructions":
                  "Is the proposed entry based solely on a social-media post?"},
        },
    }
    try:
        resp = http.post(j["endpoint"], body, {"Authorization": f"Bearer {key}"})
        a = resp["answers"]["A"]["noul"]
        b = resp["answers"]["B"]["noul"]
        if not all(isinstance(x, (int, float)) and 0.0 <= x <= 1.0 for x in (a, b)):
            return False, "JEV_INVALID_PROBABILITY"
    except Exception as e:  # noqa: BLE001  (message never contains the key)
        return False, f"JEV_ERROR {type(e).__name__}"
    if a >= j["min_a"] and b <= j["max_b"]:
        return True, f"JEV A={a:.2f} B={b:.2f}"
    return False, f"JEV_BLOCK A={a:.2f} B={b:.2f}"


# --------------------------------------------------------------------------- paper desk

class Desk:
    def __init__(self, cfg: dict, root: Path = ROOT, http: Http | None = None,
                 clock: Callable[[], datetime] = utcnow, jev_http: Http | None = None,
                 env: dict | None = None):
        self.cfg, self.root, self.clock = cfg, root, clock
        self.out = root / cfg.get("output_dir", "output")
        self.out.mkdir(parents=True, exist_ok=True)
        self.state = State(self.out / "state.json", cfg)
        self.collector = Collector(cfg, self.out, http, clock, root / "manual_snapshots.csv")
        self.jev_http, self.env = jev_http, env
        p = cfg["paper"]
        self.fee, self.slip, self.fixed = p["fee_pct_per_side"], p["slippage_pct_per_side"], p["fixed_fee_per_side_usd"]

    # ---- logging
    def log(self, rows: list[dict]) -> None:
        append_csv(self.out / "decisions.csv", DECISION_FIELDS, rows)

    def note(self, kind: str, reason: str, **kw) -> None:
        self.log([{"utc": iso(self.clock()), "kind": kind, "reason": reason, **kw}])

    # ---- discovery
    def maybe_discover(self, force: bool = False) -> dict | None:
        """Let the floor bots find coins from public feeds (leads only)."""
        import discovery
        dcfg = dict(discovery.DEFAULTS, **(self.cfg.get("discovery") or {}))
        if not dcfg["enabled"]:
            return None
        now = self.clock()
        last = parse_utc(self.state.data.get("last_discovery"))
        if not force and last and (now - last).total_seconds() < dcfg["refresh_minutes"] * 60:
            return None
        rows, counts = discovery.discover(self.collector.http, self.cfg)
        self.state.data["last_discovery"] = iso(now)
        path = self.out / "auto_watchlist.csv"
        if not rows:
            self.note("DISCOVERY", "no coins found this round (feeds unreachable?); keeping the previous list")
            return counts
        busy_keys = {p["key"] for p in self.state.data["positions"].values()}
        busy_keys |= {key_of(a.get("chain", ""), a.get("token_id", "")) for a in read_csv(self.root / "approvals.csv")
                      if a.get("approval_id") and a["approval_id"] not in self.state.data["approvals"]}
        keep = [r for r in read_csv(path) if key_of(r["chain"], r["token_id"]) in busy_keys]
        discovery.write_auto(path, rows, iso(now), keep)
        self.note("DISCOVERY", "bots found " + ", ".join(f"{k} {v}" for k, v in counts.items()) +
                  " coins (leads only; each must pass the six checks)")
        return counts

    def watch_items(self) -> list[WatchItem]:
        items, warnings = load_watchlist(self.root / "watchlist.csv")
        for w in warnings:
            self.note("WATCHLIST", w)
        have = {i.key for i in items}
        auto, _ = load_watchlist(self.out / "auto_watchlist.csv")
        return items + [i for i in auto if i.key not in have]

    # ---- scanning
    def scan(self) -> tuple[list[dict], list[tuple[dict, dict]]]:
        try:
            self.maybe_discover()
        except Exception as e:  # noqa: BLE001
            self.note("DISCOVERY", f"discovery failed: {type(e).__name__}")
        items = self.watch_items()
        snaps = self.collector.collect(items, self.state)
        now = self.clock()
        rows = []
        for s in snaps:
            k = key_of(s["chain"], s["token_id"])
            if s.get("status") == "OK" and fnum(s.get("price_usd")) is not None:
                self.state.data["last_prices"][k] = {"price": fnum(s["price_usd"]),
                                                     "utc": s["retrieved_utc"],
                                                     "snapshot_id": s["snapshot_id"]}
            rows.append((s, evaluate_gates(s, self.state.losses(k), self.cfg, now)))
        rank_watch(rows)
        self.log([{"utc": s["retrieved_utc"], "kind": "GATE", "floor": s["floor"], "chain": s["chain"],
                   "token_id": s["token_id"], "snapshot_id": s["snapshot_id"],
                   **{k: d.get(k, "") for k in RULE_KEYS},
                   "verdict": d["verdict"], "rank": d.get("rank", ""), "reason": d["reason"]}
                  for s, d in rows])
        self.state.save()
        return snaps, rows

    # ---- money
    def fresh_price(self, k: str, snaps: list[dict]) -> tuple[float, dict] | None:
        for s in snaps:
            if key_of(s["chain"], s["token_id"]) == k and s.get("status") == "OK":
                p = fnum(s.get("price_usd"))
                if p is not None and p > 0:
                    return p, s
        return None

    def mark_value(self, pos: dict) -> float:
        lp = self.state.data["last_prices"].get(pos["key"])
        price = lp["price"] if lp else pos["entry_fill"]
        # conservative liquidation mark: observed price less exit slippage and fees
        gross = price * (1 - self.slip) * pos["units"]
        return max(0.0, gross * (1 - self.fee) - self.fixed)

    def equity(self) -> tuple[float, float, float]:
        marked = sum(self.mark_value(p) for p in self.state.data["positions"].values())
        exposure = sum(p["notional"] for p in self.state.data["positions"].values())
        return self.state.data["cash"] + marked, marked, exposure

    def size(self, entry_fill: float, stop: float, equity: float, exposure: float) -> tuple[float, str]:
        p = self.cfg["paper"]
        stop_fill = stop * (1 - self.slip)
        risk_per_unit = (entry_fill - stop_fill) + entry_fill * self.fee + stop_fill * self.fee
        if risk_per_unit <= 0:
            return 0.0, "invalid risk per unit"
        risk_budget = equity * p["max_risk_pct"] - 2 * self.fixed
        caps = {
            "risk": risk_budget / risk_per_unit,
            "token_alloc": equity * p["max_token_pct"] / entry_fill,
            "total_exposure": (equity * p["max_total_exposure_pct"] - exposure) / entry_fill,
            "cash": (self.state.data["cash"] - self.fixed) / (entry_fill * (1 + self.fee)),
        }
        binding = min(caps, key=caps.get)
        units = math.floor(max(0.0, caps[binding]) * 10 ** p["unit_decimals"]) / 10 ** p["unit_decimals"]
        return units, binding

    # ---- exits
    def process_exits(self, snaps: list[dict], force_close: bool = False) -> int:
        unresolved = 0
        now = iso(self.clock())
        for tid, pos in list(self.state.data["positions"].items()):
            fp = self.fresh_price(pos["key"], snaps)
            if fp is None:
                unresolved += 1
                self.note("UNRESOLVED", "no fresh quote; position stays OPEN",
                          floor=pos["floor"], chain=pos["chain"], token_id=pos["token_id"])
                continue
            price, snap = fp
            reason = None
            if price <= pos["stop"]:
                reason = "STOP (filled at adverse observed price, not the stop)"
            elif price >= pos["target"]:
                reason = "TARGET"
            elif pos.get("max_hold_minutes") and (parse_utc(pos["trade"].get("entry_utc")) or self.clock()) \
                    <= self.clock() - timedelta(minutes=pos["max_hold_minutes"]):
                reason = "TIME (max hold reached, closed at observed price)"
            elif force_close:
                reason = "SESSION_END"
            if reason is None:
                continue
            exit_fill = price * (1 - self.slip)
            proceeds = exit_fill * pos["units"]
            exit_fee = proceeds * self.fee + self.fixed
            slip_cost = (price - exit_fill) * pos["units"]
            net_in = proceeds - exit_fee
            pnl = net_in - pos["notional"] - pos["entry_fee"]
            self.state.data["cash"] += net_in
            k = pos["key"]
            if pnl < 0:
                self.state.data["losses"][k] = self.state.losses(k) + 1
            self.track_floor_streak(pos["floor"], pnl)
            trade = dict(pos["trade"])
            trade.update({"exit_utc": now, "exit_snapshot_id": snap["snapshot_id"],
                          "exit_observed": r6(price), "exit_fill": r6(exit_fill),
                          "exit_costs": r6(exit_fee + slip_cost),
                          "total_costs": r6(fnum(trade["entry_costs"]) + exit_fee + slip_cost),
                          "net_pnl": r6(pnl), "status": "CLOSED", "exit_reason": reason})
            self.state.data["closed"].append(trade)
            del self.state.data["positions"][tid]
            self.note("EXIT", f"{reason}; net P&L {pnl:.4f}", floor=pos["floor"], chain=pos["chain"],
                      token_id=pos["token_id"], snapshot_id=snap["snapshot_id"])
        return unresolved

    def track_floor_streak(self, floor: str, pnl: float) -> None:
        a = auto_cfg(self.cfg)
        streaks = self.state.data.setdefault("floor_streak", {})
        streaks[floor] = streaks.get(floor, 0) + 1 if pnl < 0 else 0
        if a["floor_loss_streak"] and streaks[floor] >= a["floor_loss_streak"]:
            until = self.clock() + timedelta(minutes=a["floor_pause_minutes"])
            self.state.data.setdefault("floor_paused_until", {})[floor] = iso(until)
            streaks[floor] = 0
            self.note("PAUSE", f"{floor}: {a['floor_loss_streak']} losses in a row; bots pause new "
                               f"setups on this floor for {a['floor_pause_minutes']} min", floor=floor)

    def floor_paused(self, floor: str) -> bool:
        until = parse_utc((self.state.data.get("floor_paused_until") or {}).get(floor))
        return bool(until and until > self.clock())

    def trend_block(self, s: dict) -> str:
        """Bots only buy coins that are rising over 1h and 6h. Missing data fails closed."""
        a = auto_cfg(self.cfg)
        h1, h6 = fnum(s.get("change_h1")), fnum(s.get("change_h6"))
        if h1 is None or h6 is None:
            return "no 1h/6h trend data"
        if h1 <= a["min_change_h1_pct"]:
            return f"falling: 1h {h1:+g}%"
        if h6 <= a["min_change_h6_pct"]:
            return f"falling: 6h {h6:+g}%"
        return ""

    # ---- approvals and entries
    def load_approvals(self) -> list[dict]:
        manual = [dict(r, _src="manual") for r in read_csv(self.root / "approvals.csv")]
        return manual + [dict(r, _src="auto") for r in read_csv(self.out / "auto_approvals.csv")]

    def create_auto_setups(self, rows: list[tuple[dict, dict]]) -> int:
        """Auto-trade (paper): for READY coins, the bots write a rule-based setup that
        must be met by a LATER quote: momentum continuation, entry at or above the
        current price, stop stop_pct below, target reward_risk x the stop distance."""
        a = auto_cfg(self.cfg)
        d = self.state.data
        if not a["enabled"] or d["entries_halted"]:
            return 0
        pending = {key_of(x.get("chain", ""), x.get("token_id", "")) for x in self.load_approvals()
                   if x.get("approval_id") and x["approval_id"] not in d["approvals"]}
        held = {p["key"] for p in d["positions"].values()}
        seen = d.setdefault("seen_count", {})
        made = []
        watch = sorted([(s, g) for s, g in rows if g["verdict"] == "WATCH"], key=lambda sg: int(sg[1].get("rank") or 99))
        for s, g in watch:
            if len(made) >= a["max_new_per_step"] or len(d["positions"]) + len(made) >= self.cfg["paper"]["max_open_positions"]:
                break
            k = key_of(s["chain"], s["token_id"])
            price = fnum(s.get("price_usd"))
            if k in pending or k in held or not price or seen.get(k, 0) < a["min_quotes"]:
                continue
            if self.floor_paused(s["floor"]):
                continue
            why = self.trend_block(s)
            if why:
                skipped = d.setdefault("trend_skips", {})
                if skipped.get(k) != why.split(":")[0]:
                    skipped[k] = why.split(":")[0]
                    self.note("SKIP", f"bots skip {s.get('label') or s['token_id'][:8]}: {why} "
                                      "(they only buy coins rising over 1h and 6h)",
                              floor=s["floor"], chain=s["chain"], token_id=s["token_id"],
                              snapshot_id=s["snapshot_id"])
                continue
            stop = price * (1 - a["stop_pct"])
            target = price + (price - stop) * a["reward_risk"]
            now = iso(self.clock())
            made.append({"approval_id": "X" + hashlib.sha1(f"{s['snapshot_id']}|auto".encode()).hexdigest()[:10],
                         "created_utc": now, "chain": s["chain"], "token_id": s["token_id"],
                         "snapshot_id": s["snapshot_id"], "trigger_type": "at_or_above", "entry_trigger": r6(price),
                         "stop": r6(stop), "target": r6(target), "contract_review": "AUTO",
                         "setup_note": f"auto uptrend: rank {g.get('rank')}, 1h {s.get('change_h1')}%, "
                                       f"6h {s.get('change_h6')}%, entry >= {price:.8g}, "
                                       f"stop -{a['stop_pct'] * 100:g}%, target {a['reward_risk']:g}R",
                         "reviewer": "AUTO", "social_only": "NO", "ttl_seconds": a["ttl_seconds"]})
            self.note("SETUP", f"bots set up {s.get('label') or s['token_id'][:8]}: entry >= {price:.8g}, "
                               f"stop {stop:.8g}, target {target:.8g} (fills only on a later quote)",
                      floor=s["floor"], chain=s["chain"], token_id=s["token_id"], snapshot_id=s["snapshot_id"],
                      verdict="AUTO")
        append_csv(self.out / "auto_approvals.csv", AUTO_APPROVAL_FIELDS, made)
        return len(made)

    def _close_approval(self, a: dict, status: str, reason: str, snap_id: str = "") -> None:
        self.state.data["approvals"][a["approval_id"]] = {"status": status, "reason": reason,
                                                          "utc": iso(self.clock())}
        self.note("TICKET", f"{status}: {reason}", chain=a.get("chain", ""),
                  token_id=a.get("token_id", ""), snapshot_id=snap_id, verdict=status)

    def process_approvals(self, snaps: list[dict], gates: dict[str, dict]) -> int:
        fills = 0
        now = self.clock()
        p = self.cfg["paper"]
        known = {r["snapshot_id"]: r for r in read_csv(self.out / "snapshots.csv")}
        for a in self.load_approvals():
            aid = (a.get("approval_id") or "").strip()
            if not aid or aid in self.state.data["approvals"]:
                continue  # already filled / rejected / expired: never fill twice
            k = key_of(a.get("chain", ""), a.get("token_id", ""))
            created = parse_utc(a.get("created_utc"))
            trig, stop, tgt = fnum(a.get("entry_trigger")), fnum(a.get("stop")), fnum(a.get("target"))
            base = known.get((a.get("snapshot_id") or "").strip())
            problems = []
            if created is None:
                problems.append("created_utc missing")
            if None in (trig, stop, tgt) or not (0 < stop < trig < tgt):
                problems.append("need 0 < stop < entry_trigger < target")
            if (a.get("trigger_type") or "") not in ("at_or_above", "at_or_below"):
                problems.append("trigger_type must be at_or_above or at_or_below")
            is_auto = a.get("_src") == "auto"  # only rows the bots wrote themselves
            if (a.get("contract_review") or "").strip().upper() != "PASS" and not (
                    is_auto and (a.get("contract_review") or "") == "AUTO"):
                problems.append("manual contract safety review not PASS")
            if (a.get("social_only") or "").strip().upper() != "NO":
                problems.append("setup must be independent of social posts (social_only=NO)")
            if not (a.get("setup_note") or "").strip():
                problems.append("setup_note (independent setup) missing")
            if base is None or key_of(base["chain"], base["token_id"]) != k:
                problems.append("snapshot_id not found for this token")
            elif base.get("floor") == "Hyperliquid" or base.get("chain") == "hyperliquid":
                problems.append("Hyperliquid is observation only")
            if problems:
                self._close_approval(a, "REJECTED", "; ".join(problems), a.get("snapshot_id", ""))
                continue
            ttl = fnum(a.get("ttl_seconds")) or self.cfg["approval"]["ttl_seconds"]
            if (now - created).total_seconds() > ttl:
                self._close_approval(a, "EXPIRED_UNFILLED", "approval older than TTL; trigger not filled")
                continue
            g = gates.get(k)
            fp = self.fresh_price(k, snaps)
            if g is None or fp is None:
                continue  # pending: no fresh quote this step (not filled, not invented)
            if g["verdict"] != "WATCH":
                self._close_approval(a, "EXPIRED_UNFILLED", f"gate conditions changed: {g['reason']}")
                continue
            price, snap = fp
            if (parse_utc(snap["retrieved_utc"]) or now) <= created:
                continue  # must be a LATER observation than the approval
            hit = price >= trig if a["trigger_type"] == "at_or_above" else price <= trig
            if not hit:
                continue  # pending until TTL
            if price <= stop:
                self._close_approval(a, "SKIPPED", "observed price at/below stop", snap["snapshot_id"])
                continue
            if self.state.data["entries_halted"]:
                self._close_approval(a, "SKIPPED", f"entries halted: {self.state.data['halt_reason']}",
                                     snap["snapshot_id"])
                continue
            if len(self.state.data["positions"]) >= p["max_open_positions"]:
                self._close_approval(a, "SKIPPED", "max open positions", snap["snapshot_id"])
                continue
            if any(pos["key"] == k for pos in self.state.data["positions"].values()):
                self._close_approval(a, "SKIPPED", "position already open in this token", snap["snapshot_id"])
                continue
            reviewer = (a.get("reviewer") or "").strip()
            if self.cfg["jev"].get("enabled"):
                ok, label = jev_review(self.cfg, {"snapshot": snap, "gates": g, "setup": a},
                                       self.jev_http, self.env)
                if not ok:
                    self._close_approval(a, "SKIPPED", label, snap["snapshot_id"])
                    continue
                reviewer_label = ("AUTO+" if is_auto else "") + label
            elif is_auto:
                if not auto_cfg(self.cfg)["enabled"]:
                    self._close_approval(a, "SKIPPED", "auto-trade switched off", snap["snapshot_id"])
                    continue
                reviewer_label = "AUTO (no manual contract review)"
            else:
                if not reviewer:
                    self._close_approval(a, "SKIPPED", "no Jev and no named manual reviewer",
                                         snap["snapshot_id"])
                    continue
                reviewer_label = f"MANUAL:{reviewer}"
            entry_fill = price * (1 + self.slip)
            eq, _, exposure = self.equity()
            units, binding = self.size(entry_fill, stop, eq, exposure)
            if units <= 0:
                self._close_approval(a, "SKIPPED", f"size is zero (binding cap: {binding})", snap["snapshot_id"])
                continue
            notional = entry_fill * units
            entry_fee = notional * self.fee + self.fixed
            slip_cost = (entry_fill - price) * units
            self.state.data["cash"] -= notional + entry_fee
            self.state.data["ticket_seq"] += 1
            tid = f"T{self.state.data['ticket_seq']:04d}"
            trade = {"ticket_id": tid, "approval_id": aid, "reviewer": reviewer_label,
                     "floor": snap["floor"], "chain": snap["chain"], "token_id": snap["token_id"],
                     "entry_utc": iso(now), "entry_snapshot_id": snap["snapshot_id"],
                     "entry_observed": r6(price), "entry_fill": r6(entry_fill), "stop": stop,
                     "target": tgt, "units": units, "notional": r6(notional),
                     "entry_costs": r6(entry_fee + slip_cost), "status": "OPEN"}
            self.state.data["positions"][tid] = {
                "key": k, "floor": snap["floor"], "chain": snap["chain"], "token_id": snap["token_id"],
                "units": units, "entry_fill": entry_fill, "notional": notional, "entry_fee": entry_fee,
                "stop": stop, "target": tgt, "trade": trade,
                "max_hold_minutes": auto_cfg(self.cfg)["max_hold_minutes"] if is_auto else 0}
            self.state.data["approvals"][aid] = {"status": "FILLED", "ticket_id": tid, "utc": iso(now)}
            self.state.save()  # persist immediately: a restart can never fill this approval again
            self.note("TICKET", f"FILLED {units} units @ {entry_fill:.8f} (cap: {binding}); {reviewer_label}",
                      floor=snap["floor"], chain=snap["chain"], token_id=snap["token_id"],
                      snapshot_id=snap["snapshot_id"], verdict="FILLED")
            fills += 1
        return fills

    # ---- one step
    def step(self, allow_entries: bool = True, force_close: bool = False) -> dict:
        now = self.clock()
        d = self.state.data
        if d["session_start"] is None:
            d["session_start"] = iso(now)
        last = parse_utc(d.get("last_step_utc"))
        interval = self.cfg["session"]["interval_seconds"]
        if last and (now - last).total_seconds() > 1.5 * interval:
            self.note("GAP", f"no data collected between {iso(last)} and {iso(now)}; not back-filled")
        if allow_entries and d["entries_halted"] and d.get("halt_reason") == "session ended":
            d["entries_halted"], d["halt_reason"] = False, ""  # a new run may trade again; equity halts stay
        snaps, rows = self.scan()
        gates = {key_of(s["chain"], s["token_id"]): g for s, g in rows}
        seen = d.setdefault("seen_count", {})
        for s, g in rows:
            if s.get("status") == "OK":
                k = key_of(s["chain"], s["token_id"])
                seen[k] = seen.get(k, 0) + 1
        unresolved = self.process_exits(snaps, force_close=force_close)
        eq, _, _ = self.equity()
        if not d["entries_halted"] and eq <= self.cfg["paper"]["entry_halt_equity"]:
            d["entries_halted"], d["halt_reason"] = True, f"equity {eq:.2f} <= {self.cfg['paper']['entry_halt_equity']}"
            self.note("HALT", d["halt_reason"])
        fills = self.process_approvals(snaps, gates) if allow_entries else 0
        if allow_entries:
            self.create_auto_setups(rows)
        eq, marked, exposure = self.equity()
        append_csv(self.out / "equity.csv", EQUITY_FIELDS, [{
            "utc": iso(now), "cash": r6(d["cash"]), "marked_positions": r6(marked), "equity": r6(eq),
            "open_positions": len(d["positions"]), "exposure": r6(exposure),
            "entries_halted": d["entries_halted"], "unresolved": unresolved}])
        d["last_step_utc"] = iso(now)
        self.write_trades()
        self.state.save()
        return {"snaps": snaps, "rows": rows, "fills": fills, "equity": eq, "unresolved": unresolved}

    def finalize(self) -> dict:
        d = self.state.data
        d["entries_halted"], d["halt_reason"] = True, "session ended"
        end_close = self.cfg["session"].get("end_action", "close") == "close"
        res = self.step(allow_entries=False, force_close=end_close)
        self.note("SESSION_END", f"equity {res['equity']:.4f}; open positions {len(d['positions'])}; "
                                 f"unresolved {res['unresolved']}")
        return res

    def write_trades(self) -> None:
        rows = list(self.state.data["closed"]) + [p["trade"] for p in self.state.data["positions"].values()]
        write_csv(self.out / "trades.csv", TRADE_FIELDS, rows)


# --------------------------------------------------------------------------- report

def build_report(out: Path, cfg: dict) -> Path:
    snaps = read_csv(out / "snapshots.csv")
    decisions = read_csv(out / "decisions.csv")
    trades = read_csv(out / "trades.csv")
    equity = read_csv(out / "equity.csv")
    e = html.escape
    gates = [d for d in decisions if d.get("kind") == "GATE"]
    cards = []
    for fl in FLOORS:
        g = [d for d in gates if d.get("floor") == fl]
        uniq = {key_of(d["chain"], d["token_id"]) for d in g}
        verdicts = {v: sum(1 for d in g if d["verdict"] == v) for v in ("WATCH", "SKIP", "OBSERVE")}
        reasons: dict[str, int] = {}
        for d in g:
            if d["verdict"] == "SKIP":
                for part in d["reason"].split("; "):
                    r = part.split(":")[0]
                    reasons[r] = reasons.get(r, 0) + 1
        latest: dict[str, dict] = {}
        for s in snaps:
            if s.get("floor") == fl:
                latest[key_of(s["chain"], s["token_id"])] = s
        lrows = "".join(
            f"<tr><td>{e(s.get('label') or s['token_id'][:10])}</td><td>{e(s['status'])}</td>"
            f"<td>{e(s.get('price_usd') or s.get('best_bid') or '')}</td>"
            f"<td>{e(s.get('liquidity_usd') or s.get('bid_depth_usd') or '')}</td>"
            f"<td>{e(s.get('volume_h1') or s.get('ask_depth_usd') or '')}</td>"
            f"<td>{e(s['retrieved_utc'])}</td></tr>" for s in latest.values())
        rlist = "".join(f"<li>{e(k)}: {v}</li>" for k, v in sorted(reasons.items(), key=lambda x: -x[1]))
        hdr = ("<th>asset</th><th>status</th><th>bid</th><th>bid depth $</th><th>ask depth $</th><th>UTC</th>"
               if fl == "Hyperliquid" else
               "<th>asset</th><th>status</th><th>price</th><th>liquidity</th><th>1h vol</th><th>UTC</th>")
        cards.append(f"""<section class="card"><h2>{e(fl)}</h2>
<p>{len(uniq)} unique assets &middot; {len(g)} checks &middot; WATCH {verdicts['WATCH']} &middot;
SKIP {verdicts['SKIP']} &middot; OBSERVE {verdicts['OBSERVE']}</p>
<h3>Rejections by rule</h3><ul>{rlist or '<li>none</li>'}</ul>
<h3>Latest observations</h3><table><tr>{hdr}</tr>{lrows or '<tr><td colspan=6>no data</td></tr>'}</table>
</section>""")
    # equity sparkline (inline SVG, no external assets)
    pts = [fnum(r["equity"]) for r in equity if fnum(r.get("equity")) is not None]
    svg = "<p>No equity rows yet.</p>"
    if pts:
        lo, hi = min(pts + [cfg["paper"]["entry_halt_equity"]]), max(pts)
        span = (hi - lo) or 1.0
        n = max(1, len(pts) - 1)
        line = " ".join(f"{10 + 580 * i / n:.1f},{150 - 130 * (v - lo) / span:.1f}" for i, v in enumerate(pts))
        hy = 150 - 130 * (cfg["paper"]["entry_halt_equity"] - lo) / span
        svg = (f'<svg viewBox="0 0 600 170" width="100%" role="img" aria-label="equity">'
               f'<line x1="10" x2="590" y1="{hy:.1f}" y2="{hy:.1f}" stroke="#c0392b" stroke-dasharray="4"/>'
               f'<polyline fill="none" stroke="#2563eb" stroke-width="2" points="{line}"/></svg>'
               f'<p>Start {pts[0]:.2f} &middot; now {pts[-1]:.2f} &middot; low {min(pts):.2f} &middot; '
               f'high {max(pts):.2f} &middot; red line = entry halt {cfg["paper"]["entry_halt_equity"]:.2f}</p>')
    peak, mdd = -1e18, 0.0
    for v in pts:
        peak = max(peak, v)
        mdd = max(mdd, (peak - v) / peak if peak > 0 else 0)
    trows = "".join("<tr>" + "".join(f"<td>{e(t.get(k, ''))}</td>" for k in
                    ("ticket_id", "floor", "token_id", "entry_utc", "entry_fill", "stop", "target", "units",
                     "exit_fill", "total_costs", "net_pnl", "status", "exit_reason")) + "</tr>" for t in trades)
    log = [d for d in decisions if d.get("kind") != "GATE" or d.get("verdict") == "WATCH"][-150:]
    lrows = "".join(f"<tr><td>{e(d['utc'])}</td><td>{e(d['kind'])}</td><td>{e(d.get('floor', ''))}</td>"
                    f"<td>{e((d.get('token_id') or '')[:14])}</td><td>{e(d.get('verdict', ''))}</td>"
                    f"<td>{e(d.get('reason', ''))}</td></tr>" for d in reversed(log))
    closed = [t for t in trades if t.get("status") == "CLOSED"]
    wins = sum(1 for t in closed if (fnum(t["net_pnl"]) or 0) > 0)
    realized = sum(fnum(t["net_pnl"]) or 0 for t in closed)
    costs = sum(fnum(t.get("total_costs") or t.get("entry_costs")) or 0 for t in trades)
    doc = f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Four-floor paper desk report</title><style>
body{{font:14px/1.45 system-ui,sans-serif;margin:24px;color:#1f2937;background:#f8fafc}}
h1{{margin:0 0 4px}} .muted{{color:#6b7280}} .grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(320px,1fr));gap:16px}}
.card{{background:#fff;border:1px solid #e5e7eb;border-radius:10px;padding:14px}}
table{{border-collapse:collapse;width:100%;font-size:12px}} td,th{{border-bottom:1px solid #eee;padding:4px;text-align:left}}
.banner{{background:#fef3c7;border:1px solid #f59e0b;padding:8px 12px;border-radius:8px;margin:12px 0}}
</style></head><body>
<h1>Four-floor paper research desk</h1>
<p class="muted">Generated {e(iso(utcnow()))}. Local, read-only report. Nothing here was published.</p>
<div class="banner">PAPER ONLY. Simulated fills with modeled costs; no orders were sent. WATCH is not an entry.</div>
<section class="card"><h2>Equity</h2>{svg}
<p>Closed trades {len(closed)} (wins {wins}, losses {len(closed) - wins}) &middot; realized P&amp;L {realized:.4f}
&middot; modeled costs {costs:.4f} &middot; max drawdown {mdd * 100:.2f}% &middot;
open positions {sum(1 for t in trades if t.get('status') == 'OPEN')}</p></section>
<div class="grid">{''.join(cards)}</div>
<section class="card"><h2>Paper tickets</h2><table><tr><th>id</th><th>floor</th><th>token</th><th>entry UTC</th>
<th>entry fill</th><th>stop</th><th>target</th><th>units</th><th>exit fill</th><th>costs</th><th>net P&amp;L</th>
<th>status</th><th>exit reason</th></tr>{trows or '<tr><td colspan=13>no paper tickets</td></tr>'}</table></section>
<section class="card"><h2>Activity log (latest first)</h2><table><tr><th>UTC</th><th>kind</th><th>floor</th>
<th>token</th><th>verdict</th><th>reason</th></tr>{lrows}</table></section>
</body></html>"""
    path = out / "report.html"
    path.write_text(doc, encoding="utf-8")
    return path


# --------------------------------------------------------------------------- cli

def print_table(rows: list[tuple[dict, dict]]) -> None:
    print(f"{'floor':<11} {'asset':<16} {'status':<8} {'verdict':<8} {'rank':<4} reason")
    for s, d in sorted(rows, key=lambda sd: (FLOORS.index(sd[0]['floor']), sd[1].get('rank') or 99)):
        asset = (s.get("label") or s["token_id"])[:16]
        print(f"{s['floor']:<11} {asset:<16} {s.get('status', ''):<8} {d['verdict']:<8} "
              f"{str(d.get('rank', '')):<4} {d['reason']}")


def record_approval(cfg: dict, snapshot_id: str, entry: float, stop: float, target: float,
                    trigger_type: str, setup: str, reviewer: str, contract_review: str,
                    social_only: str, root: Path = ROOT) -> tuple[bool, str]:
    """Append a human-reviewed setup to approvals.csv. Returns (ok, message)."""
    snaps = {r["snapshot_id"]: r for r in read_csv(root / cfg.get("output_dir", "output") / "snapshots.csv")}
    s = snaps.get(snapshot_id)
    if s is None:
        return False, "snapshot_id not found in output/snapshots.csv; run scan first"
    now = iso(utcnow())
    row = {"approval_id": "A" + hashlib.sha1(f"{snapshot_id}|{now}|{entry}".encode()).hexdigest()[:10],
           "created_utc": now, "chain": s["chain"], "token_id": s["token_id"],
           "snapshot_id": snapshot_id, "trigger_type": trigger_type, "entry_trigger": entry,
           "stop": stop, "target": target, "contract_review": contract_review,
           "setup_note": setup, "reviewer": reviewer, "social_only": social_only}
    append_csv(root / "approvals.csv", APPROVAL_FIELDS, [row])
    return True, (f"Recorded {row['approval_id']}. It expires in {cfg['approval']['ttl_seconds']}s "
                  f"or when gate conditions change. Paper-step checks for a later qualifying quote.")


def cmd_approve(args, cfg: dict) -> int:
    ok, msg = record_approval(cfg, args.snapshot, args.entry, args.stop, args.target, args.trigger_type,
                              args.setup, args.reviewer, args.contract_review, args.social_only)
    print(msg)
    return 0 if ok else 2


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Four-floor PAPER research desk (no trading, no keys)")
    ap.add_argument("--config", default=str(ROOT / "config.json"))
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check-data")
    sub.add_parser("discover", help="let the floor bots find coins from public feeds now")
    sub.add_parser("scan")
    sub.add_parser("paper-step")
    r = sub.add_parser("run")
    r.add_argument("--minutes", type=float, required=True)
    sub.add_parser("report")
    a = sub.add_parser("approve", help="record a human-reviewed setup for a WATCH snapshot")
    a.add_argument("--snapshot", required=True)
    a.add_argument("--entry", type=float, required=True)
    a.add_argument("--stop", type=float, required=True)
    a.add_argument("--target", type=float, required=True)
    a.add_argument("--trigger-type", choices=["at_or_above", "at_or_below"], default="at_or_above")
    a.add_argument("--setup", required=True, help="the independent setup, in words")
    a.add_argument("--reviewer", required=True, help="your name/initials (MANUAL review)")
    a.add_argument("--contract-review", choices=["PASS", "FAIL"], required=True)
    a.add_argument("--social-only", choices=["YES", "NO"], required=True)
    args = ap.parse_args(argv)
    cfg = load_config(Path(args.config))
    out = ROOT / cfg.get("output_dir", "output")

    if args.cmd == "report":
        print(f"Wrote {build_report(out, cfg)}")
        return 0
    if args.cmd == "approve":
        return cmd_approve(args, cfg)

    desk = Desk(cfg)
    if args.cmd == "discover":
        counts = desk.maybe_discover(force=True)
        desk.state.save()
        print(f"Discovery: {counts}. List in {out / 'auto_watchlist.csv'}")
        return 0
    if args.cmd == "check-data":
        desk.maybe_discover()
        items = desk.watch_items()
        snaps = desk.collector.collect(items, desk.state)
        desk.state.save()
        for s in snaps:
            print(f"{s['floor']:<11} {s['chain']:<11} {(s.get('label') or s['token_id'])[:18]:<18} "
                  f"{s['status']:<8} price={s.get('price_usd') or s.get('best_bid')} {s.get('error') or ''}")
        bad = sum(1 for s in snaps if s["status"] != "OK")
        print(f"{len(snaps)} assets, {bad} not OK. Raw payloads in {out / 'raw'}")
        return 0
    if args.cmd == "scan":
        _, rows = desk.scan()
        print_table(rows)
        return 0
    if args.cmd == "paper-step":
        res = desk.step()
        print_table(res["rows"])
        print(f"fills={res['fills']} equity={res['equity']:.4f} unresolved={res['unresolved']}")
        return 0
    if args.cmd == "run":
        return run_loop(desk, args.minutes)
    return 1


def run_loop(desk: Desk, minutes: float, sleep: Callable[[float], None] | None = None,
             stop_event: "threading.Event | None" = None) -> int:
    """Step every interval for N minutes, then finalize. Stops early (and still
    finalizes) on Ctrl+C or when stop_event is set (used by the desktop app)."""
    import threading
    stop_event = stop_event or threading.Event()
    if sleep is None:
        sleep = lambda s: stop_event.wait(s)  # noqa: E731
    interval = desk.cfg["session"]["interval_seconds"]
    deadline = desk.clock() + timedelta(minutes=minutes)
    try:
        signal.signal(signal.SIGINT, lambda *_: stop_event.set())
    except ValueError:
        pass  # not the main thread (desktop app, tests)
    desk.note("SESSION_START", f"run for {minutes} minutes, every {interval}s, until {iso(deadline)}")
    while not stop_event.is_set():
        res = desk.step()
        print(f"{iso(desk.clock())} equity={res['equity']:.4f} fills={res['fills']} "
              f"open={len(desk.state.data['positions'])}", flush=True)
        nxt = desk.clock() + timedelta(seconds=interval)
        if nxt > deadline:
            break
        while not stop_event.is_set() and desk.clock() < nxt:
            sleep(min(5.0, max(0.0, (nxt - desk.clock()).total_seconds())))
    if stop_event.is_set():
        desk.note("SESSION_STOP", "stopped early by user")
    res = desk.finalize()
    path = build_report(desk.out, desk.cfg)
    print(f"Session ended. equity={res['equity']:.4f} open={len(desk.state.data['positions'])} report={path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
