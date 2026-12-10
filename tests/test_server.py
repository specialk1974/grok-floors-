"""Local API tests: auth, state, actions, approvals (no network)."""
import json
import shutil
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

import floors as F
import server
from test_floors import FakeHttp, SOL_PAIR, SOL_TOKEN

ROOT = Path(__file__).resolve().parents[1]
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


@pytest.fixture
def srv(tmp_path):
    for f in ("config.json", "approvals.csv", "manual_snapshots.csv"):
        shutil.copy(ROOT / f, tmp_path / f)
    (tmp_path / "watchlist.csv").write_text(
        "floor,chain,token_id,pair_id,label\n"
        f"Pump.fun,solana,{SOL_TOKEN},{SOL_PAIR},TEST\nHyperliquid,hyperliquid,BTC,BTC,BTC\n")
    cfg = json.loads((tmp_path / "config.json").read_text())
    cfg["discovery"]["enabled"] = False
    cfg["session"]["auto_scan_on_open"] = False
    cfg["auto_trade"]["enabled"] = False
    (tmp_path / "config.json").write_text(json.dumps(cfg))
    http = FakeHttp()
    eng = server.Engine(root=tmp_path, desk_factory=lambda cfg: F.Desk(cfg, root=tmp_path, http=http, env={}))
    httpd, url, token = server.start_server(eng)
    yield eng, url, token
    httpd.shutdown()


def call(url, path, token, body=None, host=None):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url + path.lstrip("/"), data=data, method="GET" if body is None else "POST",
                                 headers={"X-Desk-Token": token, "Content-Type": "application/json"})
    if host:
        req.add_header("Host", host)
    try:
        with OPENER.open(req, timeout=10) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def wait_idle(eng, t=10):
    end = time.time() + t
    while eng.busy and time.time() < end:
        time.sleep(0.05)
    assert not eng.busy


def test_page_served_with_token(srv):
    _, url, token = srv
    html = OPENER.open(url, timeout=10).read().decode()
    assert "GROKBOT" in html and token in html and "__DESK_TOKEN__" not in html


def test_api_requires_token_and_local_host(srv):
    _, url, token = srv
    assert call(url, "/api/state", "wrong")[0] == 403
    assert call(url, "/api/scan", "wrong", {})[0] == 403
    assert call(url, "/api/state", token, host="evil.example.com")[0] == 403
    assert call(url, "/api/state", token)[0] == 200


def test_scan_populates_floors(srv):
    eng, url, token = srv
    assert call(url, "/api/scan", token, {})[0] == 200
    wait_idle(eng)
    _, st = call(url, "/api/state", token)
    pf = st["floors"]["Pump.fun"][0]
    assert pf["verdict"] == "WATCH" and pf["rules"]["r1_liquidity"] == "PASS" and pf["history"] == [1.0]
    assert st["floors"]["Hyperliquid"][0]["verdict"] == "OBSERVE"
    assert st["desk"]["equity"] == 150.0


def test_approve_validation_and_fill(srv):
    eng, url, token = srv
    call(url, "/api/scan", token, {})
    wait_idle(eng)
    _, st = call(url, "/api/state", token)
    sid = st["floors"]["Pump.fun"][0]["snapshot_id"]
    bad = {"snapshot_id": sid, "entry": 1, "stop": 0.95, "target": 1.1, "setup": "x", "reviewer": "KS"}
    code, j = call(url, "/api/approve", token, bad)
    assert code == 400 and "contract" in j["message"]
    code, j = call(url, "/api/approve", token, dict(bad, stop=2))
    assert code == 400
    code, j = call(url, "/api/approve", token, dict(bad, contract_ok=True))
    assert code == 200 and j["ok"]
    time.sleep(1.1)  # the fill needs a LATER quote
    call(url, "/api/step", token, {})
    wait_idle(eng)
    _, st = call(url, "/api/state", token)
    assert st["desk"]["open"] == 1 and st["positions"][0]["reviewer"] == "MANUAL:KS"


def test_busy_rejects_second_action(srv):
    eng, url, token = srv
    eng.busy = "Something"
    code, j = call(url, "/api/scan", token, {})
    assert code == 409
    eng.busy = ""


def test_session_start_stop(srv):
    eng, url, token = srv
    assert call(url, "/api/session/start", token, {"minutes": 0})[0] == 400
    assert call(url, "/api/session/start", token, {"minutes": 15})[0] == 200
    time.sleep(0.3)
    assert call(url, "/api/state", token)[1]["session"]["running"]
    assert call(url, "/api/session/stop", token, {})[0] == 200
    wait_idle(eng, 20)
    assert not call(url, "/api/state", token)[1]["session"]["running"]
    kinds = [r["kind"] for r in F.read_csv(eng.root / "output" / "decisions.csv")]
    assert "SESSION_STOP" in kinds and "SESSION_END" in kinds


def test_update_apply_needs_available_update(srv):
    _, url, token = srv
    code, j = call(url, "/api/update/apply", token, {})
    assert code == 400


def test_auto_scan_steps_and_discover_endpoint(srv):
    eng, url, token = srv
    assert call(url, "/api/auto", token, {"on": True})[0] == 200
    end = time.time() + 10
    while time.time() < end and not F.read_csv(eng.root / "output" / "equity.csv"):
        time.sleep(0.1)
    assert F.read_csv(eng.root / "output" / "equity.csv")  # a step ran without any button press
    st = call(url, "/api/state", token)[1]
    assert st["auto"]["on"] and st["auto"]["next_in"] is not None
    call(url, "/api/auto", token, {"on": False})
    wait_idle(eng)
    assert call(url, "/api/discover", token, {})[0] == 200
    wait_idle(eng)
    assert not call(url, "/api/state", token)[1]["auto"]["on"]


def test_autotrade_toggle_persists_and_reset(srv):
    eng, url, token = srv
    assert not call(url, "/api/state", token)[1]["auto_trade"]["enabled"]
    assert call(url, "/api/autotrade", token, {"on": True})[0] == 200
    assert json.loads((eng.root / "config.json").read_text())["auto_trade"]["enabled"] is True
    assert call(url, "/api/state", token)[1]["auto_trade"]["enabled"]
    call(url, "/api/scan", token, {})
    wait_idle(eng)
    code, j = call(url, "/api/reset", token, {})
    assert code == 200 and Path(j["path"]).exists()
    assert not F.read_csv(eng.root / "output" / "snapshots.csv")
    assert call(url, "/api/state", token)[1]["desk"]["cash"] == 150.0
