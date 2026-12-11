"""Analyze a paper research run: why trades lose, and what would have worked.

Usage: python research/analyze.py <output_dir>
Reads trades.csv, decisions.csv, snapshots.csv and raw/*.jsonl. Prints a report.
"""
from __future__ import annotations

import csv
import json
import statistics as st
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

RT_COST = 0.02  # round trip: 0.5% fee + 0.5% slippage per side


def rd(p):
    p = Path(p)
    if not p.exists():
        return []
    with open(p, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def t(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def stats(xs):
    xs = [x for x in xs if x is not None]
    if not xs:
        return "n=0"
    return (f"n={len(xs)} mean={st.mean(xs) * 100:+.2f}% median={st.median(xs) * 100:+.2f}% "
            f"win={sum(1 for x in xs if x > 0) / len(xs) * 100:.0f}%")


def main(out):
    out = Path(out)
    trades = rd(out / "trades.csv")
    snaps = rd(out / "snapshots.csv")
    decs = rd(out / "decisions.csv")
    raw = {}
    for p in sorted((out / "raw").glob("*.jsonl")):
        for line in open(p, encoding="utf-8"):
            try:
                j = json.loads(line)
            except ValueError:
                continue
            pl = j.get("payload") or {}
            pairs = pl.get("pairs") if isinstance(pl, dict) else None
            if pairs:
                pid = j.get("pair_id", "")
                pr = next((x for x in pairs if str(x.get("pairAddress", "")).lower() == pid.lower()), pairs[0])
                raw[j["snapshot_id"]] = pr

    print("=" * 70)
    print("1. TRADES")
    closed = [x for x in trades if x["status"] == "CLOSED"]
    print(f"closed={len(closed)} open={len(trades) - len(closed)}")
    pnl = [f(x["net_pnl"]) for x in closed]
    print(f"net P&L ${sum(pnl):.2f}  costs ${sum(f(x['total_costs']) or 0 for x in closed):.2f}  "
          f"wins {sum(1 for p in pnl if p > 0)}/{len(pnl)}")
    by = defaultdict(list)
    for x in closed:
        by[x["floor"]].append(x)
    for fl, xs in by.items():
        ret = [f(x["exit_fill"]) / f(x["entry_fill"]) - 1 for x in xs]
        gross = [f(x["exit_observed"]) / f(x["entry_observed"]) - 1 for x in xs]
        print(f"  {fl:<11} n={len(xs)} P&L ${sum(f(x['net_pnl']) for x in xs):+.2f}  "
              f"gross move {stats(gross)}  after slippage {stats(ret)}")
    er = defaultdict(list)
    for x in closed:
        er[x["exit_reason"].split(" ")[0]].append(x)
    for k, xs in er.items():
        print(f"  exit {k:<12} n={len(xs)} P&L ${sum(f(x['net_pnl']) for x in xs):+.2f} "
              f"avg ${st.mean(f(x['net_pnl']) for x in xs):+.3f}")
    stops = er.get("STOP", [])
    if stops:
        gaps = [f(x["exit_observed"]) / f(x["stop"]) - 1 for x in stops]
        print(f"  stop gap (observed exit vs stop level): {stats(gaps)}")
    holds = [(t(x["exit_utc"]) - t(x["entry_utc"])) / 60 for x in closed]
    if holds:
        print(f"  hold minutes: mean {st.mean(holds):.1f} median {st.median(holds):.1f}")
    print(f"  expectancy check: round-trip modeled cost ~{RT_COST * 100:.1f}% of notional per trade")

    # price paths per token
    path = defaultdict(list)
    for s in snaps:
        if s["status"] == "OK" and f(s["price_usd"]):
            path[(s["chain"], s["token_id"])].append((t(s["retrieved_utc"]), f(s["price_usd"]), s))
    for k in path:
        path[k].sort(key=lambda r: r[0])

    def fwd(k, t0, mins):
        target = t0 + mins * 60
        for ts, px, _ in path[k]:
            if ts >= target:
                return px
        return None

    gate = {d["snapshot_id"]: d for d in decs if d.get("kind") == "GATE"}
    print("=" * 70)
    print("2. FORWARD RETURNS AFTER A COIN IS READY (all six checks pass), net of 2% round trip")
    rows = []
    for k, pts in path.items():
        for ts, px, s in pts:
            g = gate.get(s["snapshot_id"])
            if not g or s["floor"] == "Hyperliquid":
                continue
            r = raw.get(s["snapshot_id"], {})
            feat = {
                "floor": s["floor"], "verdict": g["verdict"], "m5": f(s["change_m5"]),
                "h1": f((r.get("priceChange") or {}).get("h1")), "h6": f((r.get("priceChange") or {}).get("h6")),
                "liq": f(s["liquidity_usd"]), "vol": f(s["volume_h1"]),
                "bs": (f(s["buys_h1"]) or 0) / max(1.0, f(s["sells_h1"]) or 0),
                "m5bs": ((r.get("txns") or {}).get("m5") or {}),
                "age_h": (ts - (r.get("pairCreatedAt") or 0) / 1000) / 3600 if r.get("pairCreatedAt") else None,
            }
            feat["coin"] = k
            feat["sid"] = s["snapshot_id"]
            for m in (5, 15, 30, 60):
                p2 = fwd(k, ts, m)
                feat[f"f{m}"] = (p2 / px - 1 - RT_COST) if p2 else None
            rows.append(feat)
    rowmap = {r["sid"]: r for r in rows}
    ready = [r for r in rows if r["verdict"] == "WATCH"]
    skip = [r for r in rows if r["verdict"] == "SKIP"]
    for name, rs in (("READY", ready), ("SKIP (rejected)", skip)):
        print(f" {name}:")
        for m in (5, 15, 30, 60):
            print(f"   +{m:>2}m {stats([r[f'f{m}'] for r in rs])}")
    for fl in ("Pump.fun", "Robinhood", "Fomo"):
        rs = [r for r in ready if r["floor"] == fl]
        print(f" READY {fl:<10} +15m {stats([r['f15'] for r in rs])} | +30m {stats([r['f30'] for r in rs])}")

    print("=" * 70)
    print("3. WHICH READY COINS DID BETTER (forward 30m, net)")

    def bucket(name, fn, cuts, rs=ready, key="f30"):
        print(f" by {name}:")
        for lo, hi in cuts:
            sel = [r[key] for r in rs if fn(r) is not None and lo <= fn(r) < hi]
            print(f"   [{lo:>8}, {hi:>8}) {stats(sel)}")
    bucket("5m change %", lambda r: r["m5"], [(-99, -2), (-2, 0), (0, 2), (2, 5), (5, 10)])
    bucket("1h change %", lambda r: r["h1"], [(-999, -10), (-10, 0), (0, 10), (10, 30), (30, 9999)])
    bucket("6h change %", lambda r: r["h6"], [(-999, -20), (-20, 0), (0, 50), (50, 9999)])
    bucket("1h buys/sells", lambda r: r["bs"], [(0, 1), (1, 1.5), (1.5, 3), (3, 999)])
    bucket("vol/liq 1h", lambda r: (r["vol"] or 0) / (r["liq"] or 1), [(0, 0.5), (0.5, 1), (1, 3), (3, 999)])
    bucket("liquidity $K", lambda r: (r["liq"] or 0) / 1000, [(40, 75), (75, 150), (150, 500), (500, 1e9)])
    bucket("pair age h", lambda r: r["age_h"], [(0, 6), (6, 24), (24, 24 * 7), (24 * 7, 1e9)])

    print("=" * 70)
    print("4. EXIT RULES REPLAYED ON READY COINS (entry next quote >= trigger, 1-min quotes)")
    seen_entry = set()
    entries = []
    for k, pts in path.items():
        for i, (ts, px, s) in enumerate(pts):
            g = gate.get(s["snapshot_id"])
            if not g or g["verdict"] != "WATCH" or s["floor"] == "Hyperliquid":
                continue
            if i + 1 < len(pts) and pts[i + 1][1] >= px and (k, i) not in seen_entry:
                entries.append((k, i + 1, s["floor"], s))
                seen_entry.add((k, i))

    def replay(stop, tgt, hold, trail=None, cooldown=True):
        res = []
        busy_until = {}
        for k, i, fl, s in entries:
            pts = path[k]
            ts0, e, _ = pts[i]
            if cooldown and busy_until.get(k, 0) > ts0:
                continue
            peak, out = e, None
            for ts, px, _ in pts[i + 1:]:
                peak = max(peak, px)
                if px <= e * (1 - stop) or (trail and px <= peak * (1 - trail) and peak > e * (1 + trail)):
                    out = (ts, px)
                elif px >= e * (1 + tgt):
                    out = (ts, px)
                elif (ts - ts0) / 60 >= hold:
                    out = (ts, px)
                if out:
                    break
            if out is None:
                continue
            busy_until[k] = out[0]
            res.append((fl, out[1] / e - 1 - RT_COST))
        return res
    combos = [(0.05, 0.10, 180, None), (0.03, 0.06, 60, None), (0.08, 0.16, 120, None), (0.10, 0.30, 120, None),
              (0.05, 0.20, 60, 0.05), (0.12, 0.40, 90, 0.08), (0.04, 0.12, 30, None), (0.15, 0.30, 60, None)]
    for stop, tgt, hold, trail in combos:
        r = replay(stop, tgt, hold, trail)
        line = f" stop {stop * 100:>4.0f}% target {tgt * 100:>4.0f}% hold {hold:>3}m trail {trail or '-'}: {stats([x for _, x in r])}"
        per = " | ".join(f"{fl} {stats([x for f2, x in r if f2 == fl])}" for fl in ("Pump.fun", "Fomo", "Robinhood"))
        print(line)
        print("     " + per)
    print("=" * 70)
    print("5. ALTERNATIVE ENTRY RULES (all floors, every OK quote; forward returns net of 2%)")
    print("   coins = distinct coins behind the sample; overlapping minutes inflate n")
    for r in rows:
        r["ready"] = r["verdict"] == "WATCH"
    base_ok = lambda r: (r["liq"] or 0) >= 40000 and (r["vol"] or 0) > 50000 and (r["m5"] if r["m5"] is not None else 99) < 10
    rules = {
        "all quotes (no filter)": lambda r: True,
        "six rules READY (current)": lambda r: r["ready"],
        "v2: READY + 1h>0 + 6h>0": lambda r: r["ready"] and (r["h1"] or -1) > 0 and (r["h6"] or -1) > 0,
        "READY and 1h<-10% (falling)": lambda r: r["ready"] and (r["h1"] or 0) < -10,
        "liq/vol ok + 1h>0 + 6h>0": lambda r: base_ok(r) and (r["h1"] or -1) > 0 and (r["h6"] or -1) > 0,
        "liq/vol ok + 1h>0 + 6h>0 + flow>=1.2": lambda r: base_ok(r) and (r["h1"] or -1) > 0 and (r["h6"] or -1) > 0 and r["bs"] >= 1.2,
        "liq/vol ok + 6h>20 + 1h>-5 + 5m dip": lambda r: base_ok(r) and (r["h6"] or -1) > 20 and (r["h1"] or -99) > -5 and -6 < (r["m5"] if r["m5"] is not None else 0) < 0,
        "liq/vol ok + 1h>5 + 5m 0..5": lambda r: base_ok(r) and (r["h1"] or -1) > 5 and 0 <= (r["m5"] if r["m5"] is not None else -1) < 5,
        "liq>=100K + 1h>0 + 6h>0": lambda r: (r["liq"] or 0) >= 100000 and (r["vol"] or 0) > 50000 and (r["h1"] or -1) > 0 and (r["h6"] or -1) > 0,
        "age>24h + 1h>0 + 6h>0": lambda r: base_ok(r) and (r["age_h"] or 0) > 24 and (r["h1"] or -1) > 0 and (r["h6"] or -1) > 0,
    }
    tkey = {}
    for k, pts in path.items():
        for ts, px, s in pts:
            tkey[s["snapshot_id"]] = k
    for name, fn in rules.items():
        sel = [r for r in rows if fn(r)]
        coins = len({r["coin"] for r in sel})
        print(f" {name}: coins={coins}")
        for m in (15, 30, 60):
            print(f"   +{m:>2}m {stats([r[f'f{m}'] for r in sel])}")
        for fl in ("Pump.fun", "Robinhood", "Fomo"):
            fs = [r for r in sel if r["floor"] == fl]
            if fs:
                print(f"     {fl:<10} coins={len({r['coin'] for r in fs})} +30m {stats([r['f30'] for r in fs])}")

    print("=" * 70)
    print("6. FULL REPLAY: entry rule x exit rule (one position per coin at a time, 2% cost)")

    def replay2(entry_fn, stop, tgt, hold, trail=None):
        res = []
        for k, pts in path.items():
            busy = 0
            for i, (ts, px, s) in enumerate(pts):
                if ts < busy or i + 1 >= len(pts):
                    continue
                r = rowmap.get(s["snapshot_id"])
                if not r or not entry_fn(r):
                    continue
                if pts[i + 1][1] < px:
                    continue  # needs a confirming next quote at or above
                ts0, e, _ = pts[i + 1]
                peak, out = e, None
                for ts2, p2, _ in pts[i + 2:]:
                    peak = max(peak, p2)
                    if p2 <= e * (1 - stop) or (trail and peak > e * (1 + trail) and p2 <= peak * (1 - trail)):
                        out = (ts2, p2)
                    elif p2 >= e * (1 + tgt) or (ts2 - ts0) / 60 >= hold:
                        out = (ts2, p2)
                    if out:
                        break
                if out is None:
                    break
                busy = out[0] + 600  # 10 min cooldown after an exit
                res.append((s["floor"], out[1] / e - 1 - RT_COST))
        return res
    exits = [(0.05, 0.10, 180, None), (0.08, 0.20, 180, None), (0.08, 0.20, 120, None), (0.10, 0.30, 180, 0.08), (0.12, 0.40, 240, 0.10)]
    for name in ("six rules READY (current)", "v2: READY + 1h>0 + 6h>0", "liq/vol ok + 1h>0 + 6h>0", "liq/vol ok + 1h>0 + 6h>0 + flow>=1.2",
                 "liq/vol ok + 6h>20 + 1h>-5 + 5m dip", "liq>=100K + 1h>0 + 6h>0", "age>24h + 1h>0 + 6h>0"):
        print(f" entry: {name}")
        for stop, tgt, hold, trail in exits:
            r = replay2(rules[name], stop, tgt, hold, trail)
            tot = sum(x for _, x in r)
            print(f"   stop {stop * 100:>3.0f}% tgt {tgt * 100:>3.0f}% hold {hold:>3}m trail {trail or '-'}: {stats([x for _, x in r])} sum={tot * 100:+.1f}%")
    print("=" * 70)
    n_tokens = len({(s['chain'], s['token_id']) for s in snaps})
    span = (max(t(s["retrieved_utc"]) for s in snaps) - min(t(s["retrieved_utc"]) for s in snaps)) / 60 if snaps else 0
    print(f"DATA: {len(snaps)} snapshots, {n_tokens} coins, {span:.0f} minutes, {len(ready)} READY observations, {len(entries)} replay entries")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "research_out")
