"""Synthetic-fixture tests. No network: a fake HTTP client serves payloads."""
import copy
import csv
import json
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import floors as F

ROOT = Path(__file__).resolve().parents[1]
SOL_TOKEN = "TokenMintAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
SOL_PAIR = "PairAddrBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB"


class Clock:
    def __init__(self):
        self.t = datetime(2026, 12, 10, 22, 30, tzinfo=timezone.utc)

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += timedelta(seconds=seconds)


def dex_payload(price=1.0, liq=62000, vol=81000, buys=35, sells=18, m5=4.0, token=SOL_TOKEN, h1=5.0, h6=20.0):
    return {"pairs": [{"chainId": "solana", "pairAddress": SOL_PAIR, "priceUsd": str(price),
                       "baseToken": {"address": token}, "liquidity": {"usd": liq},
                       "volume": {"h1": vol}, "txns": {"h1": {"buys": buys, "sells": sells}},
                       "priceChange": {"m5": m5, "h1": h1, "h6": h6}}]}


BOOK = {"coin": "BTC", "time": 0, "levels": [[{"px": "100000", "sz": "1", "n": 1}],
                                            [{"px": "100010", "sz": "2", "n": 1}]]}


class FakeHttp(F.Http):
    def __init__(self):
        super().__init__(sleep=lambda s: None)
        self.dex = dex_payload()
        self.calls = []
        self.fail = False

    def request(self, method, url, body=None, headers=None):
        F.guard_url(url, self.extra_hosts)  # same safety check as the real client
        self.calls.append((method, url, body))
        if self.fail:
            raise RuntimeError("Timeout")
        if "dexscreener" in url:
            return copy.deepcopy(self.dex)
        return dict(BOOK, coin=body["coin"])


@pytest.fixture
def env(tmp_path):
    cfg = F.load_config(ROOT / "config.json")
    cfg["data"]["unchanged_source_max_seconds"] = 10 ** 9
    cfg["discovery"]["enabled"] = False
    cfg["auto_trade"]["force_off_for_tests"] = True
    (tmp_path / "watchlist.csv").write_text(
        "floor,chain,token_id,pair_id,label\n"
        f"Pump.fun,solana,{SOL_TOKEN},{SOL_PAIR},TEST\n"
        "Hyperliquid,hyperliquid,BTC,BTC,BTC\n")
    shutil.copy(ROOT / "approvals.csv", tmp_path / "approvals.csv")
    shutil.copy(ROOT / "manual_snapshots.csv", tmp_path / "manual_snapshots.csv")
    clock, http = Clock(), FakeHttp()

    def make():
        return F.Desk(cfg, root=tmp_path, http=http, clock=clock, env={})
    return {"cfg": cfg, "root": tmp_path, "clock": clock, "http": http, "make": make}


def approve(root, clock, snapshot_id, entry=1.0, stop=0.95, target=1.10, **over):
    row = {"approval_id": over.pop("approval_id", "A1"), "created_utc": F.iso(clock()), "chain": "solana",
           "token_id": SOL_TOKEN, "snapshot_id": snapshot_id, "trigger_type": "at_or_above",
           "entry_trigger": entry, "stop": stop, "target": target, "contract_review": "PASS",
           "setup_note": "reclaim of 1h VWAP with rising buys", "reviewer": "KS", "social_only": "NO"}
    row.update(over)
    F.append_csv(root / "approvals.csv", F.APPROVAL_FIELDS, [row])


def rows(path):
    with open(path, newline="") as f:
        return list(csv.DictReader(f))


# ---------------------------------------------------------------- gate boundaries

def gate(cfg, losses=0, **kw):
    snap = {"floor": "Pump.fun", "chain": "solana", "status": "OK", "source": "dexscreener:pairs",
            "retrieved_utc": "2026-12-10T22:30:00Z", "liquidity_usd": 62000, "volume_h1": 81000,
            "buys_h1": 35, "sells_h1": 18, "change_m5": 4.0}
    snap.update(kw)
    return F.evaluate_gates(snap, losses, cfg, F.parse_utc("2026-12-10T22:30:30Z"))


def test_guide_example_passes(env):
    assert gate(env["cfg"])["verdict"] == "WATCH"


@pytest.mark.parametrize("kw,rule,expect", [
    ({"liquidity_usd": 40000}, "r1_liquidity", "PASS"),
    ({"liquidity_usd": 39999.99}, "r1_liquidity", "FAIL"),
    ({"volume_h1": 50000}, "r2_volume", "FAIL"),          # must EXCEED 50k
    ({"volume_h1": 50000.01}, "r2_volume", "PASS"),
    ({"change_m5": 9.99}, "r3_no_chase", "PASS"),
    ({"change_m5": 10.0}, "r3_no_chase", "FAIL"),
    ({"change_m5": None}, "r3_no_chase", "MISSING"),
    ({"buys_h1": 10, "sells_h1": 19}, "r4_flow", "PASS"),
    ({"buys_h1": 10, "sells_h1": 20}, "r4_flow", "FAIL"),  # 2x buys rejects
    ({"buys_h1": 0, "sells_h1": 0}, "r4_flow", "FAIL"),    # zero buys rejects
    ({"source": "manual:x-post|by:KS"}, "r6_evidence", "PASS"),
    ({"source": "manual:social post|by:KS"}, "r6_evidence", "FAIL"),
    ({"source": "manual:chart"}, "r6_evidence", "FAIL"),  # unverified manual
])
def test_gate_boundaries(env, kw, rule, expect):
    g = gate(env["cfg"], **kw)
    assert g[rule] == expect
    if expect != "PASS":
        assert g["verdict"] == "SKIP"


def test_loss_block_boundary(env):
    assert gate(env["cfg"], losses=1)["r5_loss_block"] == "PASS"
    assert gate(env["cfg"], losses=2)["r5_loss_block"] == "FAIL"


def test_stale_and_missing_skip(env):
    assert gate(env["cfg"], retrieved_utc="2026-12-10T22:00:00Z")["verdict"] == "SKIP"
    assert gate(env["cfg"], status="ERROR")["verdict"] == "SKIP"
    assert gate(env["cfg"], liquidity_usd=None)["r1_liquidity"] == "MISSING"


def test_hyperliquid_is_observe_only(env):
    g = F.evaluate_gates({"floor": "Hyperliquid", "chain": "hyperliquid", "status": "OK"}, 0,
                         env["cfg"], F.utcnow())
    assert g["verdict"] == "OBSERVE"


def test_ranking_by_turnover_then_liquidity():
    w = {"verdict": "WATCH"}
    rows_ = [({"volume_h1": 100, "liquidity_usd": 100}, dict(w)),
             ({"volume_h1": 400, "liquidity_usd": 200}, dict(w)),
             ({"volume_h1": 200, "liquidity_usd": 100}, dict(w)),
             ({"volume_h1": 1, "liquidity_usd": 1}, {"verdict": "SKIP"})]
    ranked = F.rank_watch(rows_)
    assert [s["liquidity_usd"] for s, _ in ranked] == [200, 100, 100]
    assert ranked[0][1]["rank"] == 1 and "rank" not in rows_[3][1]


# ---------------------------------------------------------------- data handling

def test_dedup_by_chain_and_token(tmp_path):
    p = tmp_path / "w.csv"
    p.write_text("floor,chain,token_id,pair_id,label\n"
                 "Pump.fun,solana,Mint1,P1,A\nFomo,Solana,Mint1,P2,A-again\n"
                 "Robinhood,robinhood,0xABC,0xP,R\nFomo,robinhood,0xabc,0xP,R2\n"
                 "Moon,solana,X,Y,bad\n")
    items, warns = F.load_watchlist(p)
    assert len(items) == 2
    assert items[0].floors == ["Pump.fun", "Fomo"]
    assert any("unknown floor" in w for w in warns)


def test_base_token_mismatch_is_rejected(env):
    item = F.WatchItem("Pump.fun", "solana", SOL_TOKEN, SOL_PAIR, "")
    assert F.parse_dexscreener(dex_payload(token="OtherMint"), item)["status"] == "MISMATCH"
    assert F.parse_dexscreener({"pairs": []}, item)["status"] == "MISSING"


def test_unchanged_source_marked_stale(env):
    env["cfg"]["data"]["unchanged_source_max_seconds"] = 600
    desk = env["make"]()
    for _ in range(3):
        desk.scan()
        env["clock"].advance(300)
    snaps, rows_ = desk.scan()
    dex = [s for s in snaps if s["floor"] == "Pump.fun"][0]
    assert dex["status"] == "STALE"
    assert [d for s, d in rows_ if s is dex][0]["verdict"] == "SKIP"


def test_network_failure_skips_and_logs(env):
    env["http"].fail = True
    desk = env["make"]()
    snaps, rows_ = desk.scan()
    assert all(s["status"] == "ERROR" for s in snaps)
    assert {d["verdict"] for _, d in rows_} == {"SKIP", "OBSERVE"}


def test_raw_payload_and_utc_stored(env):
    env["make"]().scan()
    raw = list((env["root"] / "output" / "raw").glob("*.jsonl"))
    assert raw and json.loads(raw[0].read_text().splitlines()[0])["retrieved_utc"].endswith("Z")


# ---------------------------------------------------------------- paper desk

def first_snapshot(desk):
    snaps, _ = desk.scan()
    return [s for s in snaps if s["floor"] == "Pump.fun"][0]["snapshot_id"]


def test_missing_approval_never_fills(env):
    desk = env["make"]()
    for _ in range(3):
        res = desk.step()
        env["clock"].advance(300)
    assert res["fills"] == 0 and not desk.state.data["positions"]
    assert desk.state.data["cash"] == 150.0


def test_fill_requires_later_quote_and_sizes_with_caps(env):
    desk = env["make"]()
    sid = first_snapshot(desk)
    approve(env["root"], env["clock"], sid)
    assert desk.step()["fills"] == 0           # same-second quote is not "later"
    env["clock"].advance(60)
    assert desk.step()["fills"] == 1
    pos = next(iter(desk.state.data["positions"].values()))
    # guide example: risk would allow ~21 units, 10% token cap limits notional to <= $15
    assert pos["notional"] <= 15.0 + 1e-9
    assert pos["entry_fill"] == pytest.approx(1.005)
    assert pos["units"] == pytest.approx(14.925373, abs=1e-6)


def test_risk_cap_binds_with_tight_capital(env):
    desk = env["make"]()
    units, binding = desk.size(entry_fill=1.005, stop=0.80, equity=150, exposure=0)
    assert binding == "risk"
    stop_fill = 0.80 * 0.995
    risk = units * ((1.005 - stop_fill) + 1.005 * 0.005 + stop_fill * 0.005)
    assert risk <= 1.50 + 1e-9


def test_total_exposure_cap(env):
    desk = env["make"]()
    units, binding = desk.size(entry_fill=1.0, stop=0.95, equity=150, exposure=40)
    assert binding == "total_exposure" and units == pytest.approx(5.0)


def test_stop_exit_uses_adverse_observed_price_and_costs(env):
    desk = env["make"]()
    sid = first_snapshot(desk)
    approve(env["root"], env["clock"], sid)
    env["clock"].advance(60)
    desk.step()
    env["clock"].advance(300)
    env["http"].dex = dex_payload(price=0.90)  # gapped through the 0.95 stop
    desk.step()
    t = desk.state.data["closed"][0]
    assert t["exit_observed"] == 0.9 and t["exit_fill"] == pytest.approx(0.9 * 0.995)
    units = t["units"]
    expected = units * 0.9 * 0.995 * 0.995 - units * 1.005 * 1.005
    assert t["net_pnl"] == pytest.approx(expected, abs=1e-5)
    assert desk.state.losses(F.key_of("solana", SOL_TOKEN)) == 1


def test_two_losses_block_token(env):
    desk = env["make"]()
    for n in (1, 2):
        env["http"].dex = dex_payload(price=1.0)
        sid = first_snapshot(desk)
        approve(env["root"], env["clock"], sid, approval_id=f"A{n}")
        env["clock"].advance(60)
        assert desk.step()["fills"] == 1
        env["clock"].advance(300)
        env["http"].dex = dex_payload(price=0.90)
        desk.step()
        env["clock"].advance(60)
    env["http"].dex = dex_payload(price=1.0)
    _, rows_ = desk.scan()
    d = [d for s, d in rows_ if s["floor"] == "Pump.fun"][0]
    assert d["r5_loss_block"] == "FAIL" and d["verdict"] == "SKIP"


def test_target_exit_and_fees(env):
    desk = env["make"]()
    sid = first_snapshot(desk)
    approve(env["root"], env["clock"], sid)
    env["clock"].advance(60)
    desk.step()
    env["clock"].advance(300)
    env["http"].dex = dex_payload(price=1.12)
    desk.step()
    t = desk.state.data["closed"][0]
    assert t["exit_reason"] == "TARGET" and t["net_pnl"] > 0
    assert t["total_costs"] > 0


def test_approval_expires_after_ttl(env):
    desk = env["make"]()
    sid = first_snapshot(desk)
    approve(env["root"], env["clock"], sid, entry=1.05, target=1.2)  # trigger not met at 1.00
    env["clock"].advance(301)
    env["http"].dex = dex_payload(price=1.06)
    assert desk.step()["fills"] == 0
    assert desk.state.data["approvals"]["A1"]["status"] == "EXPIRED_UNFILLED"


def test_approval_expires_when_gates_change(env):
    desk = env["make"]()
    sid = first_snapshot(desk)
    approve(env["root"], env["clock"], sid)
    env["clock"].advance(60)
    env["http"].dex = dex_payload(liq=30000)
    assert desk.step()["fills"] == 0
    assert "gate conditions changed" in desk.state.data["approvals"]["A1"]["reason"]


@pytest.mark.parametrize("over", [{"contract_review": "FAIL"}, {"social_only": "YES"},
                                  {"setup_note": ""}, {"stop": 1.2}, {"snapshot_id": "Snope"}])
def test_bad_approvals_rejected(env, over):
    desk = env["make"]()
    sid = first_snapshot(desk)
    over = dict(over)
    approve(env["root"], env["clock"], over.pop("snapshot_id", sid), **over)
    env["clock"].advance(60)
    assert desk.step()["fills"] == 0
    assert desk.state.data["approvals"]["A1"]["status"] == "REJECTED"


def test_restart_does_not_duplicate_fill(env):
    desk = env["make"]()
    sid = first_snapshot(desk)
    approve(env["root"], env["clock"], sid)
    env["clock"].advance(60)
    assert desk.step()["fills"] == 1
    cash = desk.state.data["cash"]
    desk2 = env["make"]()  # simulated restart, reloads output/state.json
    env["clock"].advance(30)
    assert desk2.step()["fills"] == 0
    assert desk2.state.data["cash"] == pytest.approx(cash)
    assert len(desk2.state.data["positions"]) == 1
    assert len(rows(env["root"] / "output" / "trades.csv")) == 1


def test_equity_halt_blocks_entries(env):
    desk = env["make"]()
    desk.state.data["cash"] = 142.0
    sid = first_snapshot(desk)
    approve(env["root"], env["clock"], sid)
    env["clock"].advance(60)
    assert desk.step()["fills"] == 0
    assert desk.state.data["entries_halted"]
    assert "entries halted" in desk.state.data["approvals"]["A1"]["reason"]


def test_missing_quote_leaves_position_open_then_finalize(env):
    desk = env["make"]()
    sid = first_snapshot(desk)
    approve(env["root"], env["clock"], sid)
    env["clock"].advance(60)
    desk.step()
    env["clock"].advance(300)
    env["http"].fail = True
    res = desk.finalize()
    assert res["unresolved"] == 1 and len(desk.state.data["positions"]) == 1
    assert desk.state.data["entries_halted"]


def test_finalize_closes_with_fresh_quote(env):
    desk = env["make"]()
    sid = first_snapshot(desk)
    approve(env["root"], env["clock"], sid)
    env["clock"].advance(60)
    desk.step()
    env["clock"].advance(300)
    desk.finalize()
    assert not desk.state.data["positions"]
    assert desk.state.data["closed"][0]["exit_reason"] == "SESSION_END"


def test_run_loop_and_report(env):
    desk = env["make"]()
    F.run_loop(desk, 15, sleep=lambda s: env["clock"].advance(s))
    eq = rows(env["root"] / "output" / "equity.csv")
    assert len(eq) == 5  # t=0,5,10,15 + finalize
    html_ = (env["root"] / "output" / "report.html").read_text()
    for fl in F.FLOORS:
        assert fl in html_
    assert "<script" not in html_ and "http" not in html_.split("<body>")[1].lower()


def test_gap_is_logged_not_filled(env):
    desk = env["make"]()
    desk.step()
    env["clock"].advance(1800)
    desk.step()
    kinds = [r["kind"] for r in rows(env["root"] / "output" / "decisions.csv")]
    assert "GAP" in kinds
    assert len(rows(env["root"] / "output" / "equity.csv")) == 2


# ---------------------------------------------------------------- no execution / jev

@pytest.mark.parametrize("url", [
    "https://api.hyperliquid.xyz/exchange",
    "https://evil.example.com/info",
    "http://api.dexscreener.com/latest/dex/pairs/solana/x",
])
def test_no_execution_endpoints(url):
    with pytest.raises(F.BlockedRequest):
        F.guard_url(url)


def test_only_read_endpoints_called(env):
    desk = env["make"]()
    desk.step()
    for method, url, body in env["http"].calls:
        assert "/exchange" not in url
        if "hyperliquid" in url:
            assert method == "POST" and url.endswith("/info") and body["type"] == "l2Book"
        else:
            assert method == "GET"


def test_source_has_no_order_or_key_code():
    src = (ROOT / "floors.py").read_text().lower()
    for bad in ("private_key", "privatekey", "secret_key", "mnemonic", "seed phrase", "sign_transaction"):
        assert bad not in src
    cfg = json.loads((ROOT / "config.json").read_text().lower())
    assert "key" not in json.dumps(cfg).replace("_key", "")  # no key values in config


class FakeJev(F.Http):
    def __init__(self, resp):
        super().__init__(sleep=lambda s: None)
        self.resp = resp
        self.headers = None

    def request(self, method, url, body=None, headers=None):
        F.guard_url(url, self.extra_hosts)
        self.headers = headers
        if isinstance(self.resp, Exception):
            raise self.resp
        return self.resp


def jev_cfg(env):
    cfg = copy.deepcopy(env["cfg"])
    cfg["jev"]["enabled"] = True
    return cfg


@pytest.mark.parametrize("a,b,ok", [(0.80, 0.20, True), (0.79, 0.1, False), (0.9, 0.21, False),
                                    (1.5, 0.1, False), ("0.9", 0.1, False)])
def test_jev_thresholds_and_validation(env, a, b, ok):
    http = FakeJev({"answers": {"A": {"type": "noul", "noul": a}, "B": {"type": "noul", "noul": b}}})
    res, label = F.jev_review(jev_cfg(env), {"x": 1}, http, {"TYPESAFE_API_KEY": "sk-test"})
    assert res is ok
    assert "sk-test" not in label


def test_jev_errors_and_missing_key_block(env):
    res, label = F.jev_review(jev_cfg(env), {}, FakeJev(RuntimeError("HTTP 500")), {"TYPESAFE_API_KEY": "k"})
    assert not res and label.startswith("JEV_ERROR")
    res, label = F.jev_review(jev_cfg(env), {}, FakeJev({}), {})
    assert not res and label == "JEV_UNAVAILABLE"


# ---------------------------------------------------------------- auto-trade (paper)

def auto_env(env):
    env["cfg"]["auto_trade"]["force_off_for_tests"] = False
    return env["make"]()


def test_auto_trade_sets_up_then_fills_on_later_quote(env):
    desk = auto_env(env)
    desk.step()                       # first READY scan: bots write a setup, no fill on the same quote
    setups = F.read_csv(env["root"] / "output" / "auto_approvals.csv")
    assert len(setups) == 1 and setups[0]["reviewer"] == "AUTO" and not desk.state.data["positions"]
    assert float(setups[0]["stop"]) == pytest.approx(0.92) and float(setups[0]["target"]) == pytest.approx(1.20)
    env["clock"].advance(300)
    res = desk.step()                 # later quote meets entry >= 1.00 -> paper fill, no approval
    assert res["fills"] == 1
    pos = next(iter(desk.state.data["positions"].values()))
    assert pos["trade"]["reviewer"].startswith("AUTO") and pos["notional"] <= 15.0 + 1e-9


def test_saved_config_cannot_switch_auto_trade_off(env):
    cfg = dict(env["cfg"], auto_trade={"enabled": False})
    assert F.auto_cfg(cfg)["enabled"] is True


def test_auto_trade_respects_halt_and_loss_block(env):
    desk = auto_env(env)
    desk.state.data["cash"] = 140.0
    for _ in range(4):
        desk.step()
        env["clock"].advance(300)
    assert not desk.state.data["positions"] and desk.state.data["entries_halted"]
    desk2 = auto_env(env)
    desk2.state.data.update({"cash": 150.0, "entries_halted": False, "halt_reason": ""})
    desk2.state.data["losses"][F.key_of("solana", SOL_TOKEN)] = 2
    for _ in range(4):
        desk2.step()
        env["clock"].advance(300)
    assert not desk2.state.data["positions"]


def test_auto_trade_off_never_fills(env):
    desk = env["make"]()
    for _ in range(5):
        desk.step()
        env["clock"].advance(300)
    assert not desk.state.data["positions"]
    assert not F.read_csv(env["root"] / "output" / "auto_approvals.csv")


def test_auto_trade_one_setup_per_token_and_time_exit(env):
    env["cfg"]["auto_trade"]["max_hold_minutes"] = 10
    desk = auto_env(env)
    for _ in range(3):
        desk.step()
        env["clock"].advance(300)
    assert len(F.read_csv(env["root"] / "output" / "auto_approvals.csv")) == 1
    assert len(desk.state.data["positions"]) == 1
    env["clock"].advance(600)
    desk.step()
    assert desk.state.data["closed"][0]["exit_reason"].startswith("TIME")


def test_hand_written_auto_row_cannot_skip_contract_review(env):
    desk = env["make"]()
    sid = first_snapshot(desk)
    approve(env["root"], env["clock"], sid, approval_id="Xfake", reviewer="AUTO", contract_review="AUTO")
    env["clock"].advance(60)
    assert desk.step()["fills"] == 0
    assert desk.state.data["approvals"]["Xfake"]["status"] == "REJECTED"


def test_session_end_halt_clears_for_next_run(env):
    desk = env["make"]()
    desk.finalize()
    assert desk.state.data["entries_halted"]
    desk.step()
    assert not desk.state.data["entries_halted"]


# ---------------------------------------------------------------- strategy v2

@pytest.mark.parametrize("h1,h6", [(-3.0, 20.0), (5.0, -12.0), (None, 20.0)])
def test_bots_skip_falling_or_unknown_trend(env, h1, h6):
    env["http"].dex = dex_payload(h1=h1, h6=h6)
    desk = auto_env(env)
    for _ in range(3):
        desk.step()
        env["clock"].advance(300)
    assert not F.read_csv(env["root"] / "output" / "auto_approvals.csv")
    assert not desk.state.data["positions"]
    skips = [d for d in F.read_csv(env["root"] / "output" / "decisions.csv") if d["kind"] == "SKIP"]
    assert len(skips) == 1  # explained once, not every scan


def test_snapshot_records_1h_and_6h_change(env):
    desk = env["make"]()
    snaps, _ = desk.scan()
    s = next(x for x in snaps if x["chain"] == "solana")
    assert s["change_h1"] == 5.0 and s["change_h6"] == 20.0


def test_floor_pauses_after_two_losses_in_a_row(env):
    desk = auto_env(env)
    desk.track_floor_streak("Pump.fun", -1.0)
    assert not desk.floor_paused("Pump.fun")
    desk.track_floor_streak("Pump.fun", -1.0)
    assert desk.floor_paused("Pump.fun") and not desk.floor_paused("Fomo")
    for _ in range(2):
        desk.step()
        env["clock"].advance(300)
    assert not F.read_csv(env["root"] / "output" / "auto_approvals.csv")
    env["clock"].advance(3600)
    assert not desk.floor_paused("Pump.fun")
    desk.step()
    assert len(F.read_csv(env["root"] / "output" / "auto_approvals.csv")) == 1


def test_win_resets_floor_streak(env):
    desk = auto_env(env)
    desk.track_floor_streak("Pump.fun", -1.0)
    desk.track_floor_streak("Pump.fun", 2.0)
    desk.track_floor_streak("Pump.fun", -1.0)
    assert not desk.floor_paused("Pump.fun")


def test_old_saved_config_is_migrated_once(tmp_path):
    old = json.loads((ROOT / "config.json").read_text())
    old.pop("strategy_version")
    old["auto_trade"].update({"stop_pct": 0.05, "reward_risk": 2.0, "max_new_per_step": 2})
    old["discovery"].update({"min_liquidity_usd": 5000, "min_volume_h1_usd": 1000})
    old["paper"]["starting_cash"] = 500.0  # a user value outside the strategy is kept
    p = tmp_path / "config.json"
    p.write_text(json.dumps(old))
    cfg = F.load_config(p)
    assert cfg["auto_trade"]["stop_pct"] == 0.08 and cfg["auto_trade"]["reward_risk"] == 2.5
    assert cfg["discovery"]["min_liquidity_usd"] == 40000 and cfg["paper"]["starting_cash"] == 500.0
    saved = json.loads(p.read_text())
    assert saved["strategy_version"] == F.STRATEGY_VERSION
    saved["auto_trade"]["stop_pct"] = 0.1  # later hand edits survive
    p.write_text(json.dumps(saved))
    assert F.load_config(p)["auto_trade"]["stop_pct"] == 0.1


def test_csv_with_old_columns_is_rotated(tmp_path):
    p = tmp_path / "snapshots.csv"
    p.write_text("snapshot_id,price_usd\nold,1\n")
    F.append_csv(p, F.SNAPSHOT_FIELDS, [{"snapshot_id": "new"}])
    rows = F.read_csv(p)
    assert [r["snapshot_id"] for r in rows] == ["new"] and "change_h6" in rows[0]
    assert len(list(tmp_path.glob("snapshots.old-*.csv"))) == 1
