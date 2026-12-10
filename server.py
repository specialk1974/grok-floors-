"""Local engine API for the GROKBOT-style screen (ui/index.html).

Binds to 127.0.0.1 only. Every API call must carry the per-launch token
(X-Desk-Token header) and a 127.0.0.1 Host header, so other web pages on the
same computer can't drive the desk. Paper only: it calls the same floors.py
engine as the command line.
"""
from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
import threading
import traceback
import webbrowser
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

import floors as F
import updater
from paths import BUNDLE, DATA, FROZEN

UI_DIR = BUNDLE / "ui"
HISTORY_POINTS = 90


class LogBuffer:
    def __init__(self, n: int = 400):
        self.lines: deque[str] = deque(maxlen=n)
        self._partial = ""
        self.lock = threading.Lock()

    def write(self, s: str) -> int:
        with self.lock:
            self._partial += s
            while "\n" in self._partial:
                line, self._partial = self._partial.split("\n", 1)
                if line.strip():
                    self.lines.append(line)
        return len(s)

    def flush(self) -> None:
        pass


class Engine:
    """Runs desk actions one at a time in a worker thread."""

    def __init__(self, root: Path = DATA, desk_factory=None, update_mod=updater):
        self.root = root
        self.desk_factory = desk_factory or (lambda cfg: F.Desk(cfg, root=root))
        self.updater = update_mod
        self.lock = threading.Lock()
        self.busy = ""
        self.session_stop: threading.Event | None = None
        self.session_minutes = 0.0
        self.session_started = ""
        self.update_info: dict | None = None
        self.update_error = ""
        self.last_error = ""
        self.log = LogBuffer()
        self.restart_requested = False
        self.auto_on = False
        self.next_auto = 0.0
        self._auto_thread: threading.Thread | None = None

    # ---------------------------------------------------------------- helpers
    def cfg(self) -> dict:
        return F.load_config(self.root / "config.json")

    def out(self) -> Path:
        return self.root / self.cfg().get("output_dir", "output")

    def _run(self, label: str, fn, session: bool = False) -> bool:
        with self.lock:
            if self.busy:
                return False
            self.busy = label
        self.last_error = ""

        def runner():
            old = sys.stdout
            try:
                sys.stdout = self.log
                print(f"--- {label} ---")
                fn()
            except Exception as e:  # noqa: BLE001
                self.last_error = f"{label} failed: {e}"
                print(self.last_error)
                traceback.print_exc(file=self.log)
            finally:
                sys.stdout = old
                with self.lock:
                    self.busy = ""
                    if session:
                        self.session_stop = None
        threading.Thread(target=runner, daemon=True).start()
        return True

    # ---------------------------------------------------------------- actions
    def scan(self) -> bool:
        return self._run("Scan", lambda: self.desk_factory(self.cfg()).scan())

    def step(self) -> bool:
        def job():
            res = self.desk_factory(self.cfg()).step()
            print(f"fills={res['fills']} equity={res['equity']:.4f} unresolved={res['unresolved']}")
        return self._run("Paper step", job)

    def discover(self) -> bool:
        def job():
            desk = self.desk_factory(self.cfg())
            counts = desk.maybe_discover(force=True)
            print(f"Discovery: {counts}")
            res = desk.step()
            print(f"Scanned {len(res['snaps'])} coins; fills={res['fills']} equity={res['equity']:.4f}")
        return self._run("Bots looking for coins", job)

    def set_auto(self, on: bool) -> None:
        """Auto-scan: a paper step every interval (collect only unless you approved a setup)."""
        import time as _t
        self.auto_on = bool(on)
        if self.auto_on:
            self.next_auto = _t.time()
            if not (self._auto_thread and self._auto_thread.is_alive()):
                self._auto_thread = threading.Thread(target=self._auto_loop, daemon=True)
                self._auto_thread.start()

    def _auto_loop(self) -> None:
        import time as _t
        while self.auto_on:
            if _t.time() >= self.next_auto and not self.session_stop and not self.busy:
                if self.step():
                    self.next_auto = _t.time() + self.cfg()["session"]["interval_seconds"]
            _t.sleep(1)

    def set_auto_trade(self, on: bool) -> None:
        """Paper auto-trade switch, saved in config.json (auto_trade.enabled)."""
        path = self.root / "config.json"
        with self.lock:
            cfg = json.loads(path.read_text(encoding="utf-8"))
            cfg.setdefault("auto_trade", {})["enabled"] = bool(on)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
            os.replace(tmp, path)
        self.log.write(f"Auto-trade {'ON' if on else 'OFF'} (paper only)\n")

    def reset_desk(self) -> str:
        """Archive output/ and start a fresh $150 paper desk."""
        if self.session_stop or self.busy:
            raise ValueError("Stop the session and wait for the current scan to finish first.")
        from datetime import datetime, timezone
        out = self.out()
        if not out.exists():
            return ""
        dest = self.root / "output_archive" / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        dest.parent.mkdir(parents=True, exist_ok=True)
        with self.lock:
            out.rename(dest)
            out.mkdir()
        self.log.write(f"Paper desk reset. Old session archived to {dest}\n")
        return str(dest)

    def start_session(self, minutes: float) -> bool:
        if not (0 < minutes <= 24 * 60):
            raise ValueError("minutes must be between 1 and 1440")
        stop = threading.Event()

        def job():
            F.run_loop(self.desk_factory(self.cfg()), minutes, stop_event=stop)
            F.build_report(self.out(), self.cfg())
        ok = self._run(f"Session {minutes:g} min", job, session=True)
        if ok:
            self.session_stop = stop
            self.session_minutes = minutes
            self.session_started = F.iso(F.utcnow())
        return ok

    def stop_session(self) -> bool:
        if self.session_stop:
            self.session_stop.set()
            self.log.write("Stopping after the current step; closing positions with fresh quotes...\n")
            return True
        return False

    def approve(self, body: dict) -> tuple[bool, str]:
        try:
            entry, stop, target = float(body["entry"]), float(body["stop"]), float(body["target"])
        except (KeyError, TypeError, ValueError):
            return False, "Entry, stop and target must be numbers."
        if not (0 < stop < entry < target):
            return False, "Need 0 < stop < entry < target."
        setup, reviewer = str(body.get("setup", "")).strip(), str(body.get("reviewer", "")).strip()
        if not setup or not reviewer:
            return False, "Describe your setup and enter a reviewer name."
        if not body.get("contract_ok"):
            return False, "Check the contract first. Without it the ticket is rejected."
        trig = body.get("trigger", "at_or_above")
        if trig not in ("at_or_above", "at_or_below"):
            return False, "Bad trigger type."
        ok, msg = F.record_approval(self.cfg(), str(body.get("snapshot_id", "")), entry, stop, target, trig,
                                    setup, reviewer, "PASS", "YES" if body.get("social_only") else "NO",
                                    root=self.root)
        self.log.write(msg + "\n")
        return ok, msg

    def check_update(self, auto_install: bool = False) -> bool:
        def job():
            self.update_error = ""
            try:
                self.update_info = (self.updater.check_release(self.root) if FROZEN
                                    else self.updater.check(self.root))
                print("Update available" if self.update_info["available"] else "You have the latest version")
            except Exception as e:  # noqa: BLE001
                self.update_error = str(e)
                print(f"Update check failed: {e}")
                return
            info = self.update_info
            if auto_install and FROZEN and info.get("available") and not self.session_stop:
                print(f"Installing {info['latest']} automatically...")
                self.updater.apply_exe_update(info, Path(sys.executable))
                self.update_info = None
                self.restart_requested = True
        return self._run("Check for updates", job)

    def apply_update(self) -> bool:
        if self.session_stop:
            raise ValueError("Stop the running session before updating.")
        info = self.update_info
        if not info or not info.get("available"):
            raise ValueError("No update available. Check for updates first.")

        def job():
            if FROZEN:
                res = self.updater.apply_exe_update(info, Path(sys.executable))
            else:
                res = self.updater.apply_update(self.root, sha=info["latest"])
            print(f"Updated to {str(res['sha'])[:12]}. Restarting...")
            self.update_info = None
            self.restart_requested = True
        return self._run("Update", job)

    def open_target(self, what: str) -> str:
        paths = {"watchlist": self.root / "watchlist.csv", "settings": self.root / "config.json",
                 "output": self.out(), "manual": self.root / "manual_snapshots.csv"}
        if what == "report":
            p = F.build_report(self.out(), self.cfg())
            webbrowser.open(p.as_uri())
            return str(p)
        p = paths.get(what)
        if p is None:
            raise ValueError("unknown target")
        p.parent.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            os.startfile(str(p))  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(p)])
        else:
            subprocess.Popen(["xdg-open", str(p)])
        return str(p)

    # ---------------------------------------------------------------- state
    def version(self) -> str:
        if FROZEN:
            return self.updater.current_tag() or "dev"
        v = self.updater.local_version(self.root)
        return v[:7] if v else "source"

    def state(self) -> dict:
        cfg = self.cfg()
        out = self.root / cfg.get("output_dir", "output")
        desk = F.Desk(cfg, root=self.root)
        eq, marked, exposure = desk.equity()
        d = desk.state.data
        snaps = F.read_csv(out / "snapshots.csv")
        decisions = F.read_csv(out / "decisions.csv")
        trades = F.read_csv(out / "trades.csv")
        equity = F.read_csv(out / "equity.csv")

        hist: dict[str, list] = {}
        latest: dict[str, dict] = {}
        for s in snaps:
            k = F.key_of(s["chain"], s["token_id"])
            latest[k] = s
            px = F.fnum(s.get("price_usd"))
            if px is None and F.fnum(s.get("best_bid")) and F.fnum(s.get("best_ask")):
                px = (F.fnum(s["best_bid"]) + F.fnum(s["best_ask"])) / 2
            if px is not None and s.get("status") == "OK":
                hist.setdefault(k, []).append(px)
        gate_by_snap = {g["snapshot_id"]: g for g in decisions if g.get("kind") == "GATE"}
        auto_src = {F.key_of(r["chain"], r["token_id"]): "bots: " + (r.get("source") or "feed")
                    for r in F.read_csv(out / "auto_watchlist.csv")}
        current = ({i.key for i in F.load_watchlist(self.root / "watchlist.csv")[0]} |
                   {i.key for i in F.load_watchlist(out / "auto_watchlist.csv")[0]})
        latest = {k: v for k, v in latest.items() if k in current}
        losses = d.get("losses", {})
        floors: dict[str, list] = {f: [] for f in F.FLOORS}
        for k, s in latest.items():
            g = gate_by_snap.get(s["snapshot_id"], {})
            floors.setdefault(s["floor"], []).append({
                "key": k, "floor": s["floor"], "chain": s["chain"], "token_id": s["token_id"],
                "pair_id": s["pair_id"], "label": s.get("label") or s["token_id"][:8],
                "snapshot_id": s["snapshot_id"], "retrieved_utc": s["retrieved_utc"], "status": s["status"],
                "error": s.get("error", ""), "source": s.get("source", ""),
                "price": F.fnum(s.get("price_usd")), "liq": F.fnum(s.get("liquidity_usd")),
                "vol": F.fnum(s.get("volume_h1")), "buys": F.fnum(s.get("buys_h1")),
                "sells": F.fnum(s.get("sells_h1")), "m5": F.fnum(s.get("change_m5")),
                "bid": F.fnum(s.get("best_bid")), "ask": F.fnum(s.get("best_ask")),
                "bid_depth": F.fnum(s.get("bid_depth_usd")), "ask_depth": F.fnum(s.get("ask_depth_usd")),
                "rules": {r: g.get(r, "") for r in F.RULE_KEYS}, "verdict": g.get("verdict", ""),
                "rank": g.get("rank", ""), "reason": g.get("reason", ""), "losses": losses.get(k, 0),
                "history": hist.get(k, [])[-HISTORY_POINTS:], "found_by": auto_src.get(k, "your watchlist"),
            })
        for f in floors:
            floors[f].sort(key=lambda r: (r["verdict"] != "WATCH", int(r["rank"] or 99), r["label"]))
        rejections: dict[str, dict[str, int]] = {f: {} for f in F.FLOORS}
        for g in decisions:
            if g.get("kind") == "GATE" and g.get("verdict") == "SKIP":
                for r in F.RULE_KEYS:
                    if g.get(r) in ("FAIL", "MISSING"):
                        rejections.setdefault(g["floor"], {})[r] = rejections.get(g["floor"], {}).get(r, 0) + 1
        closed = [t for t in trades if t.get("status") == "CLOSED"]
        pnl = [F.fnum(t.get("net_pnl")) or 0.0 for t in closed]
        eqs = [F.fnum(r.get("equity")) for r in equity if F.fnum(r.get("equity")) is not None]
        peak, mdd = 0.0, 0.0
        for v in eqs:
            peak = max(peak, v)
            mdd = max(mdd, (peak - v) / peak if peak else 0.0)
        gross_win = sum(p for p in pnl if p > 0)
        gross_loss = -sum(p for p in pnl if p < 0)
        approvals = d.get("approvals", {})
        pending = [a for a in F.read_csv(self.root / "approvals.csv")
                   if a.get("approval_id") and a["approval_id"] not in approvals]
        activity = [x for x in decisions if x.get("kind") != "GATE" or x.get("verdict") == "WATCH"][-120:]
        p = cfg["paper"]
        return {
            "version": self.version(), "frozen": FROZEN, "busy": self.busy, "error": self.last_error,
            "session": {"running": bool(self.session_stop), "minutes": self.session_minutes,
                        "started": self.session_started if self.session_stop else ""},
            "auto_trade": F.auto_cfg(cfg),
            "auto": {"on": self.auto_on, "next_in": max(0, int(self.next_auto - __import__("time").time()))
                     if self.auto_on else None, "last_discovery": d.get("last_discovery"),
                     "discovery": bool((cfg.get("discovery") or {}).get("enabled", True))},
            "update": {"info": self.update_info, "error": self.update_error},
            "desk": {"equity": eq, "cash": d["cash"], "start": d.get("starting_cash", p["starting_cash"]),
                     "marked": marked, "exposure": exposure, "open": len(d["positions"]),
                     "halted": d["entries_halted"], "halt_reason": d.get("halt_reason", ""),
                     "last_step": d.get("last_step_utc"), "session_start": d.get("session_start"),
                     "trades": len(closed), "wins": sum(1 for x in pnl if x > 0), "realized": sum(pnl),
                     "profit_factor": (gross_win / gross_loss) if gross_loss else None,
                     "max_drawdown": mdd,
                     "costs": sum(F.fnum(t.get("total_costs") or t.get("entry_costs")) or 0 for t in trades)},
            "limits": {"max_open": p["max_open_positions"], "token_pct": p["max_token_pct"],
                       "exposure_pct": p["max_total_exposure_pct"], "risk_pct": p["max_risk_pct"],
                       "halt": p["entry_halt_equity"], "fee": p["fee_pct_per_side"],
                       "slip": p["slippage_pct_per_side"], "gates": cfg["gates"],
                       "ttl": cfg["approval"]["ttl_seconds"], "interval": cfg["session"]["interval_seconds"],
                       "jev": bool(cfg.get("jev", {}).get("enabled"))},
            "floors": floors, "rejections": rejections,
            "positions": [dict(v["trade"], key=v["key"], mark=(d["last_prices"].get(v["key"]) or {}).get("price"))
                          for v in d["positions"].values()],
            "trades": trades[-60:], "equity": [{"utc": r["utc"], "equity": F.fnum(r["equity"])} for r in equity][-500:],
            "activity": activity, "pending": pending, "log": list(self.log.lines)[-80:],
        }


def make_handler(engine: Engine, token: str):
    class Handler(BaseHTTPRequestHandler):
        server_version = "GrokFloorsDesk"

        def log_message(self, *a):  # keep the console quiet
            pass

        def _host_ok(self) -> bool:
            host = (self.headers.get("Host") or "").split(":")[0]
            return host in ("127.0.0.1", "localhost")

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, obj) -> None:
            self._send(code, json.dumps(obj, default=str).encode(), "application/json")

        def _authed(self) -> bool:
            return self._host_ok() and secrets.compare_digest(self.headers.get("X-Desk-Token", ""), token)

        def do_GET(self):  # noqa: N802
            if not self._host_ok():
                return self._json(403, {"error": "forbidden"})
            path = urlparse(self.path).path
            if path in ("/", "/index.html"):
                html = (UI_DIR / "index.html").read_text(encoding="utf-8").replace("__DESK_TOKEN__", token)
                return self._send(200, html.encode(), "text/html; charset=utf-8")
            if path == "/icon.png":
                return self._send(200, (BUNDLE / "assets" / "icon.png").read_bytes(), "image/png")
            if path == "/api/state":
                if not self._authed():
                    return self._json(403, {"error": "forbidden"})
                try:
                    return self._json(200, engine.state())
                except Exception as e:  # noqa: BLE001
                    return self._json(500, {"error": str(e)})
            return self._send(404, b"not found", "text/plain")

        def do_POST(self):  # noqa: N802
            if not self._authed():
                return self._json(403, {"error": "forbidden"})
            n = min(int(self.headers.get("Content-Length") or 0), 65536)
            try:
                body = json.loads(self.rfile.read(n) or b"{}")
            except ValueError:
                return self._json(400, {"error": "bad json"})
            path = urlparse(self.path).path
            try:
                if path == "/api/scan":
                    ok = engine.scan()
                elif path == "/api/step":
                    ok = engine.step()
                elif path == "/api/session/start":
                    ok = engine.start_session(float(body.get("minutes", 0)))
                elif path == "/api/discover":
                    ok = engine.discover()
                elif path == "/api/auto":
                    engine.set_auto(bool(body.get("on")))
                    ok = True
                elif path == "/api/autotrade":
                    engine.set_auto_trade(bool(body.get("on")))
                    ok = True
                elif path == "/api/reset":
                    return self._json(200, {"ok": True, "path": engine.reset_desk()})
                elif path == "/api/session/stop":
                    ok = engine.stop_session()
                elif path == "/api/approve":
                    ok, msg = engine.approve(body)
                    return self._json(200 if ok else 400, {"ok": ok, "message": msg})
                elif path == "/api/update/check":
                    ok = engine.check_update()
                elif path == "/api/update/apply":
                    ok = engine.apply_update()
                elif path == "/api/open":
                    return self._json(200, {"ok": True, "path": engine.open_target(str(body.get("what")))})
                else:
                    return self._json(404, {"error": "unknown"})
            except (ValueError, TypeError) as e:
                return self._json(400, {"ok": False, "message": str(e)})
            return self._json(200 if ok else 409, {"ok": ok, "message": "" if ok else f"busy: {engine.busy}"})
    return Handler


def start_server(engine: Engine | None = None, port: int = 0) -> tuple[ThreadingHTTPServer, str, str]:
    engine = engine or Engine()
    token = secrets.token_urlsafe(24)
    httpd = ThreadingHTTPServer(("127.0.0.1", port), make_handler(engine, token))
    httpd.engine = engine  # type: ignore[attr-defined]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{httpd.server_address[1]}/"
    return httpd, url, token
