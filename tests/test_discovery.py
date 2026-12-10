"""Auto-discovery with fake DEX Screener feeds (no network)."""
import copy
import shutil
from pathlib import Path

import discovery as D
import floors as F
from test_floors import Clock

ROOT = Path(__file__).resolve().parents[1]
PUMP = "Pump111111111111111111111111111111111pump"
FOMO = "Fomo2222222222222222222222222222222222222"
RH = "0xAbC0000000000000000000000000000000000001"
DUST = "Dust3333333333333333333333333333333333pump"


def pair(chain, addr, pid, liq, vol, h1=5.0, dex="raydium", sym="X"):
    return {"chainId": chain, "dexId": dex, "pairAddress": pid, "priceUsd": "1.0", "baseToken": {"address": addr, "symbol": sym},
            "liquidity": {"usd": liq}, "volume": {"h1": vol}, "txns": {"h1": {"buys": 30, "sells": 10}},
            "priceChange": {"m5": 1.0, "h1": h1}}


PAIRS = {
    PUMP: [pair("solana", PUMP, "PumpPairA", 60000, 90000, dex="pumpswap", sym="PUMPY"),
           pair("solana", PUMP, "PumpPairSmall", 1000, 10)],
    FOMO: [pair("solana", FOMO, "FomoPair", 120000, 70000, h1=30, sym="FOMOX")],
    DUST: [pair("solana", DUST, "DustPair", 100, 5)],
}


class Feeds(F.Http):
    def __init__(self, down=False):
        super().__init__(sleep=lambda s: None)
        self.down = down
        self.urls = []

    def request(self, method, url, body=None, headers=None):
        F.guard_url(url, self.extra_hosts)
        self.urls.append(url)
        if self.down:
            raise RuntimeError("Timeout")
        if "token-profiles" in url:
            return [{"chainId": "solana", "tokenAddress": PUMP}, {"chainId": "bsc", "tokenAddress": "0xnope"}]
        if "token-boosts" in url:
            return [{"chainId": "solana", "tokenAddress": FOMO}, {"chainId": "solana", "tokenAddress": DUST}]
        if "/search" in url:
            return {"pairs": [pair("robinhood", RH, "0xRhPair", 50000, 0, dex="uniswap", sym="RHOOD")]}
        if "/tokens/v1/solana/" in url:
            addrs = url.rsplit("/", 1)[1].split(",")
            return [p for a in addrs for p in copy.deepcopy(PAIRS.get(a, []))]
        if "dex/pairs" in url:
            pid = url.rsplit("/", 1)[1]
            for ps in PAIRS.values():
                for p in ps:
                    if p["pairAddress"] == pid:
                        return {"pairs": [p]}
            if pid == "0xRhPair":
                return {"pairs": [pair("robinhood", RH, "0xRhPair", 50000, 0)]}
            return {"pairs": []}
        return {"coin": body["coin"] if body else "BTC", "levels": [[{"px": "1", "sz": "1"}], [{"px": "1.1", "sz": "1"}]]}


def test_discover_assigns_floors_and_best_pair():
    cfg = F.load_config(ROOT / "config.json")
    rows, counts = D.discover(Feeds(), cfg)
    by = {r["token_id"]: r for r in rows}
    assert by[PUMP]["floor"] == "Pump.fun" and by[PUMP]["pair_id"] == "PumpPairA"
    assert by[FOMO]["floor"] == "Fomo" and "boost" in by[FOMO]["source"]
    assert by[RH]["floor"] == "Robinhood"
    assert DUST not in by  # below min liquidity
    assert counts == {"Pump.fun": 1, "Robinhood": 1, "Fomo": 1}


def make_desk(tmp_path, http, clock):
    for f in ("config.json", "approvals.csv", "manual_snapshots.csv"):
        shutil.copy(ROOT / f, tmp_path / f)
    (tmp_path / "watchlist.csv").write_text("floor,chain,token_id,pair_id,label\nHyperliquid,hyperliquid,BTC,BTC,BTC\n")
    cfg = F.load_config(tmp_path / "config.json")
    return F.Desk(cfg, root=tmp_path, http=http, clock=clock, env={})


def test_scan_runs_discovery_and_gates_found_coins(tmp_path):
    clock, http = Clock(), Feeds()
    desk = make_desk(tmp_path, http, clock)
    snaps, rows = desk.scan()
    floors = {s["floor"] for s in snaps}
    assert floors == {"Pump.fun", "Fomo", "Robinhood", "Hyperliquid"}
    v = {s["label"]: d for s, d in rows}
    assert v["PUMPY"]["verdict"] == "WATCH"
    assert v["RHOOD"]["verdict"] == "SKIP" and v["RHOOD"]["r2_volume"] == "FAIL"  # no hourly volume
    kinds = [r["reason"] for r in F.read_csv(tmp_path / "output" / "decisions.csv") if r["kind"] == "DISCOVERY"]
    assert kinds and "Pump.fun 1" in kinds[0]
    n = len(http.urls)
    clock.advance(300)
    desk.scan()  # within refresh window: no new feed calls, only pair quotes
    assert not any("token-profiles" in u for u in http.urls[n:])


def test_failed_discovery_keeps_previous_list(tmp_path):
    clock, http = Clock(), Feeds()
    desk = make_desk(tmp_path, http, clock)
    desk.scan()
    before = (tmp_path / "output" / "auto_watchlist.csv").read_text()
    http.down = True
    desk.maybe_discover(force=True)
    assert (tmp_path / "output" / "auto_watchlist.csv").read_text() == before


def test_open_position_token_survives_rediscovery(tmp_path):
    clock, http = Clock(), Feeds()
    desk = make_desk(tmp_path, http, clock)
    desk.scan()
    k = F.key_of("solana", FOMO)
    desk.state.data["positions"]["T0001"] = {"key": k, "units": 1, "entry_fill": 1, "notional": 1, "entry_fee": 0,
                                            "stop": 0.5, "target": 2, "floor": "Fomo", "chain": "solana",
                                            "token_id": FOMO, "trade": {}}
    PAIRS_SAVED = dict(PAIRS)
    try:
        PAIRS.pop(FOMO)
        D_BOOST = Feeds.request

        def no_fomo(self, method, url, body=None, headers=None):
            if "token-boosts" in url:
                return [{"chainId": "solana", "tokenAddress": DUST}]
            return D_BOOST(self, method, url, body, headers)
        Feeds.request = no_fomo
        desk.maybe_discover(force=True)
    finally:
        Feeds.request = D_BOOST
        PAIRS.update(PAIRS_SAVED)
    keys = {F.key_of(r["chain"], r["token_id"]) for r in F.read_csv(tmp_path / "output" / "auto_watchlist.csv")}
    assert k in keys


def test_user_watchlist_wins_over_auto(tmp_path):
    clock, http = Clock(), Feeds()
    desk = make_desk(tmp_path, http, clock)
    with open(tmp_path / "watchlist.csv", "a") as f:
        f.write(f"Fomo,solana,{PUMP},PumpPairA,MINE\n")
    snaps, _ = desk.scan()
    s = [s for s in snaps if s["token_id"] == PUMP]
    assert len(s) == 1 and s[0]["floor"] == "Fomo" and s[0]["label"] == "MINE"
