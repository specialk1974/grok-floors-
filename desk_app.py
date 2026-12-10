"""Grok Floors Desk: the desktop window for the four-floor PAPER research desk.

Start it with  pythonw desk_app.py  (or the Start Menu shortcut made by
install.ps1). Everything runs locally; it only reads public market data and,
when you press Update, the app's own GitHub repository.
"""
from __future__ import annotations

import os
import queue
import subprocess
import sys
import threading
import traceback
import webbrowser
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from paths import ASSETS, DATA as ROOT, FROZEN  # noqa: E402

os.chdir(ROOT)



def _fatal(msg: str) -> None:
    """Show a startup error even under pythonw (no console) and log it."""
    try:
        (ROOT / "output").mkdir(exist_ok=True)
        (ROOT / "output" / "app_error.log").write_text(msg, encoding="utf-8")
    except OSError:
        pass
    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, msg[-1500:], "Grok Floors Desk - error", 0x10)
            return
        except Exception:  # noqa: BLE001
            pass
    sys.__stderr__ and sys.__stderr__.write(msg + "\n")


try:
    import tkinter as tk  # noqa: E402
    from tkinter import messagebox, ttk  # noqa: E402

    import floors as F  # noqa: E402
    import updater  # noqa: E402
except Exception:  # noqa: BLE001
    _fatal("Grok Floors Desk could not start:\n\n" + traceback.format_exc() +
           "\nIf it mentions tkinter, re-run the python.org installer and keep 'tcl/tk and IDLE' ticked.")
    raise SystemExit(1)

APP_NAME = "Grok Floors Desk"
FLOOR_COLORS = {"Pump.fun": "#22c55e", "Robinhood": "#3b82f6", "Fomo": "#f59e0b", "Hyperliquid": "#a855f7"}


class QueueWriter:
    """Sends print() output into the activity log (pythonw has no console)."""

    def __init__(self, q: queue.Queue):
        self.q = q

    def write(self, s: str) -> int:
        if s:
            self.q.put(("log", s))
        return len(s)

    def flush(self) -> None:
        pass


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(f"{APP_NAME}  (paper only)")
        self.geometry("1180x720")
        self.minsize(900, 560)
        self._set_icon()
        self.q: queue.Queue = queue.Queue()
        sys.stdout = sys.stderr = QueueWriter(self.q)
        self.busy = False
        self.session_stop: threading.Event | None = None
        self.update_info: dict | None = None
        self.cfg = F.load_config()
        if FROZEN:
            updater.cleanup_old_exe(Path(sys.executable))
        self._build()
        self.refresh_status()
        self.after(150, self._drain)
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        if self.cfg.get("update", {}).get("check_on_start", True):
            self.check_updates(quiet=True)

    # ------------------------------------------------------------------ ui
    def _set_icon(self) -> None:
        try:
            if os.name == "nt" and (ASSETS / "icon.ico").exists():
                self.iconbitmap(default=str(ASSETS / "icon.ico"))
            else:
                self._icon = tk.PhotoImage(file=str(ASSETS / "icon.png"))
                self.iconphoto(True, self._icon)
        except tk.TclError:
            pass

    def _build(self) -> None:
        style = ttk.Style(self)
        if "vista" in style.theme_names():
            style.theme_use("vista")
        style.configure("Big.TLabel", font=("Segoe UI", 15, "bold"))
        style.configure("Stat.TLabel", font=("Segoe UI", 11))

        top = ttk.Frame(self, padding=(10, 8))
        top.pack(fill="x")
        ttk.Label(top, text=APP_NAME, style="Big.TLabel").pack(side="left")
        tk.Label(top, text=" PAPER ONLY ", bg="#fef3c7", fg="#92400e",
                 font=("Segoe UI", 9, "bold")).pack(side="left", padx=10)
        self.version_lbl = ttk.Label(top, text=self._version_text())
        self.version_lbl.pack(side="right", padx=(6, 0))
        self.update_btn = ttk.Button(top, text="Check for updates", command=self.on_update)
        self.update_btn.pack(side="right")

        stats = ttk.Frame(self, padding=(10, 0))
        stats.pack(fill="x")
        self.stat_vars = {k: tk.StringVar(value="-") for k in
                          ("equity", "cash", "open", "halted", "last", "session")}
        for label, k in (("Equity", "equity"), ("Cash", "cash"), ("Open positions", "open"),
                         ("Entries", "halted"), ("Last step (UTC)", "last"), ("Session", "session")):
            f = ttk.Frame(stats, padding=(0, 0, 22, 0))
            f.pack(side="left")
            ttk.Label(f, text=label, foreground="#6b7280").pack(anchor="w")
            ttk.Label(f, textvariable=self.stat_vars[k], style="Stat.TLabel").pack(anchor="w")

        bar = ttk.Frame(self, padding=(10, 8))
        bar.pack(fill="x")
        self.action_btns = []
        for text, cmd in (("Check data", self.on_check), ("Scan", self.on_scan),
                          ("Paper step", self.on_step), ("Approve setup...", self.on_approve)):
            b = ttk.Button(bar, text=text, command=cmd)
            b.pack(side="left", padx=(0, 6))
            self.action_btns.append(b)
        ttk.Separator(bar, orient="vertical").pack(side="left", fill="y", padx=8)
        ttk.Label(bar, text="Minutes").pack(side="left")
        self.minutes = tk.StringVar(value="15")
        ttk.Entry(bar, textvariable=self.minutes, width=6).pack(side="left", padx=4)
        self.run_btn = ttk.Button(bar, text="Start session", command=self.on_run)
        self.run_btn.pack(side="left", padx=(0, 6))
        self.stop_btn = ttk.Button(bar, text="Stop session", command=self.on_stop, state="disabled")
        self.stop_btn.pack(side="left")
        ttk.Separator(bar, orient="vertical").pack(side="left", fill="y", padx=8)
        for text, cmd in (("Report", self.on_report), ("Watchlist", lambda: self.open_path(ROOT / "watchlist.csv")),
                          ("Settings", lambda: self.open_path(ROOT / "config.json")),
                          ("Output folder", lambda: self.open_path(ROOT / "output"))):
            ttk.Button(bar, text=text, command=cmd).pack(side="left", padx=(0, 6))

        nb = ttk.Notebook(self)
        nb.pack(fill="both", expand=True, padx=10, pady=(0, 10))
        # floors tab
        f1 = ttk.Frame(nb)
        nb.add(f1, text="Floors")
        cols = ("floor", "asset", "status", "verdict", "rank", "price", "liquidity", "vol1h", "reason")
        widths = (90, 150, 70, 70, 45, 100, 100, 100, 420)
        self.tree = ttk.Treeview(f1, columns=cols, show="headings", selectmode="browse")
        for c, w in zip(cols, widths):
            self.tree.heading(c, text=c.capitalize() if c != "vol1h" else "1h volume")
            self.tree.column(c, width=w, stretch=(c == "reason"))
        for fl, col in FLOOR_COLORS.items():
            self.tree.tag_configure(fl, foreground=col)
        self.tree.tag_configure("WATCH", background="#ecfdf5")
        sb = ttk.Scrollbar(f1, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.rowdata: dict[str, dict] = {}
        # trades tab
        f2 = ttk.Frame(nb)
        nb.add(f2, text="Paper tickets")
        tcols = ("ticket_id", "floor", "token_id", "entry_utc", "entry_fill", "stop", "target",
                 "units", "exit_fill", "net_pnl", "status", "exit_reason")
        self.trades = ttk.Treeview(f2, columns=tcols, show="headings")
        for c in tcols:
            self.trades.heading(c, text=c)
            self.trades.column(c, width=90, stretch=True)
        self.trades.pack(fill="both", expand=True)
        # log tab
        f3 = ttk.Frame(nb)
        nb.add(f3, text="Activity log")
        self.log = tk.Text(f3, wrap="word", font=("Consolas", 9), state="disabled")
        lsb = ttk.Scrollbar(f3, orient="vertical", command=self.log.yview)
        self.log.configure(yscrollcommand=lsb.set)
        self.log.pack(side="left", fill="both", expand=True)
        lsb.pack(side="right", fill="y")
        self.nb = nb

    def _version_text(self) -> str:
        if FROZEN:
            return f"version {updater.current_tag() or 'dev'}"
        v = updater.local_version(ROOT)
        return f"version {v[:7]}" if v else "version: original install"

    # ------------------------------------------------------------------ helpers
    def log_line(self, s: str) -> None:
        self.log.configure(state="normal")
        self.log.insert("end", s)
        self.log.see("end")
        self.log.configure(state="disabled")

    def _drain(self) -> None:
        try:
            while True:
                kind, payload = self.q.get_nowait()
                if kind == "log":
                    self.log_line(payload)
                elif kind == "call":
                    payload()
        except queue.Empty:
            pass
        self.after(150, self._drain)

    def ui(self, fn) -> None:
        self.q.put(("call", fn))

    def set_busy(self, busy: bool, running: bool = False) -> None:
        self.busy = busy
        st = "disabled" if busy else "normal"
        for b in self.action_btns:
            b.configure(state=st)
        if running:
            self.action_btns[-1].configure(state="normal")  # approving is allowed during a session
        self.run_btn.configure(state=st)
        self.update_btn.configure(state=st)
        self.stop_btn.configure(state="normal" if running else "disabled")

    def work(self, label: str, fn, done=None, running: bool = False) -> None:
        if self.busy:
            return
        self.set_busy(True, running)
        print(f"\n--- {label} ---")

        def runner():
            result, err = None, None
            try:
                result = fn()
            except Exception as e:  # noqa: BLE001
                err = e
                print("".join(traceback.format_exception_only(type(e), e)).strip())

            def finish():
                self.set_busy(False)
                self.refresh_status()
                if done:
                    done(result, err)
            self.ui(finish)
        threading.Thread(target=runner, daemon=True).start()

    def open_path(self, p: Path) -> None:
        try:
            if os.name == "nt":
                os.startfile(str(p))  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(p)])
            else:
                subprocess.Popen(["xdg-open", str(p)])
        except OSError as e:
            messagebox.showerror(APP_NAME, f"Could not open {p.name}: {e}")

    def show_rows(self, rows) -> None:
        self.tree.delete(*self.tree.get_children())
        self.rowdata.clear()
        rows = sorted(rows, key=lambda sd: (F.FLOORS.index(sd[0]["floor"]), sd[1].get("rank") or 99))
        for s, d in rows:
            hl = s["floor"] == "Hyperliquid"
            vals = (s["floor"], (s.get("label") or s["token_id"])[:24], s.get("status", ""), d["verdict"],
                    d.get("rank", ""), s.get("best_bid") if hl else s.get("price_usd"),
                    (f"bid depth {s['bid_depth_usd']}" if s.get("bid_depth_usd") is not None else "") if hl
                    else s.get("liquidity_usd"),
                    (f"ask depth {s['ask_depth_usd']}" if s.get("ask_depth_usd") is not None else "") if hl
                    else s.get("volume_h1"), d["reason"])
            iid = self.tree.insert("", "end", values=["" if v is None else v for v in vals],
                                   tags=(s["floor"], d["verdict"]))
            self.rowdata[iid] = s

    def refresh_status(self) -> None:
        try:
            self.cfg = F.load_config()
            desk = F.Desk(self.cfg)
            eq, marked, exposure = desk.equity()
            d = desk.state.data
            self.stat_vars["equity"].set(f"${eq:,.2f}")
            self.stat_vars["cash"].set(f"${d['cash']:,.2f}")
            self.stat_vars["open"].set(f"{len(d['positions'])}  (exposure ${exposure:,.2f})")
            self.stat_vars["halted"].set("HALTED" if d["entries_halted"] else "allowed")
            self.stat_vars["last"].set(d.get("last_step_utc") or "-")
            self.stat_vars["session"].set("RUNNING" if self.session_stop else "idle")
            self.trades.delete(*self.trades.get_children())
            for t in F.read_csv(desk.out / "trades.csv"):
                self.trades.insert("", "end", values=[t.get(c, "") for c in self.trades["columns"]])
        except Exception as e:  # noqa: BLE001
            print(f"status refresh failed: {e}")

    # ------------------------------------------------------------------ actions
    def on_check(self) -> None:
        def job():
            desk = F.Desk(F.load_config())
            items, warnings = F.load_watchlist(ROOT / "watchlist.csv")
            for w in warnings:
                print("WARN", w)
            snaps = desk.collector.collect(items, desk.state)
            desk.state.save()
            for s in snaps:
                print(f"{s['floor']:<11} {(s.get('label') or s['token_id'])[:20]:<20} {s['status']:<8} "
                      f"{s.get('error') or ''}")
            print(f"{len(snaps)} assets, {sum(1 for s in snaps if s['status'] != 'OK')} not OK")
        self.work("Check data", job)

    def on_scan(self) -> None:
        def job():
            _, rows = F.Desk(F.load_config()).scan()
            return rows
        self.work("Scan", job, lambda rows, err: rows and self.show_rows(rows))

    def on_step(self) -> None:
        def job():
            res = F.Desk(F.load_config()).step()
            print(f"fills={res['fills']} equity={res['equity']:.4f} unresolved={res['unresolved']}")
            return res["rows"]
        self.work("Paper step", job, lambda rows, err: rows and self.show_rows(rows))

    def on_run(self) -> None:
        try:
            minutes = float(self.minutes.get())
            assert minutes > 0
        except (ValueError, AssertionError):
            messagebox.showerror(APP_NAME, "Minutes must be a positive number, e.g. 15 or 450.")
            return
        if minutes > 60 and not messagebox.askyesno(
                APP_NAME, f"Run a {minutes:g}-minute session? Keep this window open and the computer awake."):
            return
        self.session_stop = threading.Event()
        stop = self.session_stop
        cfg = F.load_config()

        class LiveDesk(F.Desk):
            def step(inner, *a, **kw):  # noqa: N805
                res = super().step(*a, **kw)
                rows = res["rows"]
                self.ui(lambda: (self.show_rows(rows), self.refresh_status()))
                return res

        def job():
            F.run_loop(LiveDesk(cfg), minutes, stop_event=stop)

        def done(_r, _e):
            self.session_stop = None
            self.refresh_status()
            self.on_report(open_it=False)
        self.work(f"Session: {minutes:g} minutes", job, done, running=True)
        self.stat_vars["session"].set("RUNNING")

    def on_stop(self) -> None:
        if self.session_stop:
            print("Stopping after the current step; closing positions with fresh quotes...")
            self.session_stop.set()
            self.stop_btn.configure(state="disabled")

    def on_report(self, open_it: bool = True) -> None:
        cfg = F.load_config()
        path = F.build_report(ROOT / cfg.get("output_dir", "output"), cfg)
        print(f"Report written: {path}")
        if open_it:
            webbrowser.open(path.as_uri())

    def on_approve(self) -> None:
        sel = self.tree.selection()
        snap = self.rowdata.get(sel[0]) if sel else None
        verdict = self.tree.set(sel[0], "verdict") if sel else ""
        if not snap or verdict != "WATCH":
            messagebox.showinfo(APP_NAME, "Run Scan, then select a WATCH row (green background) "
                                          "before approving a setup.")
            return
        ApproveDialog(self, snap)

    # ------------------------------------------------------------------ updates
    def check_updates(self, quiet: bool = False) -> None:
        def job():
            return updater.check_release(ROOT) if FROZEN else updater.check(ROOT)

        def done(info, err):
            if err:
                if not quiet:
                    messagebox.showerror(APP_NAME, f"Update check failed: {err}")
                return
            self.update_info = info
            if info["available"]:
                self.update_btn.configure(text="Update available - install" if info["current"]
                                          else "Get latest version")
                if not quiet:
                    self.on_update()
            else:
                self.update_btn.configure(text="Up to date")
                if not quiet:
                    messagebox.showinfo(APP_NAME, "You have the latest version.")
        if quiet:
            def bg():
                try:
                    info, err = job(), None
                except Exception as e:  # noqa: BLE001
                    info, err = None, e
                self.ui(lambda: done(info, err))
            threading.Thread(target=bg, daemon=True).start()
        else:
            self.work("Check for updates", job, done)

    def on_update(self) -> None:
        if self.session_stop:
            messagebox.showinfo(APP_NAME, "Stop the running session before updating.")
            return
        info = self.update_info
        if not info or not info.get("available"):
            self.check_updates(quiet=False)
            return
        msg = (f"Install the latest version?\n\n{info['message']}\n{info['date']}\n\n"
               "Your watchlist, approvals, settings and output are kept. "
               "Old files are backed up to the .backup folder.")
        if not messagebox.askyesno(APP_NAME, msg):
            return

        def job():
            if FROZEN:
                return updater.apply_exe_update(info, Path(sys.executable))
            return updater.apply_update(ROOT, sha=info["latest"])

        def done(res, err):
            if err:
                messagebox.showerror(APP_NAME, f"Update failed, nothing was lost:\n{err}")
                return
            print(f"Updated to {res['sha'][:12]}: changed {res['changed']} added {res['added']}")
            self.update_info = None
            self.version_lbl.configure(text=self._version_text())
            self.update_btn.configure(text="Check for updates")
            if messagebox.askyesno(APP_NAME, "Update installed. Restart the app now?"):
                self.restart()
        self.work("Update", job, done)

    def restart(self) -> None:
        if FROZEN:
            subprocess.Popen([sys.executable], cwd=str(ROOT))
            self.destroy()
            return
        exe = sys.executable
        if os.name == "nt" and exe.lower().endswith("python.exe"):
            exe = exe[:-10] + "pythonw.exe"
        subprocess.Popen([exe, str(ROOT / "desk_app.py")], cwd=str(ROOT))
        self.destroy()

    def on_close(self) -> None:
        if self.session_stop:
            if not messagebox.askyesno(APP_NAME, "A session is running. Stop it and quit? "
                                                 "Open positions are closed at fresh quotes where possible."):
                return
            self.session_stop.set()
        self.destroy()


class ApproveDialog(tk.Toplevel):
    def __init__(self, app: App, snap: dict):
        super().__init__(app)
        self.app, self.snap = app, snap
        self.title("Approve a paper setup")
        self.transient(app)
        self.resizable(False, False)
        price = F.fnum(snap.get("price_usd")) or 0.0
        frm = ttk.Frame(self, padding=14)
        frm.pack(fill="both")
        ttk.Label(frm, text=f"{snap['floor']}  {snap.get('label') or ''}\n{snap['chain']}:{snap['token_id']}\n"
                            f"snapshot {snap['snapshot_id']} at {snap['retrieved_utc']}, price {price}",
                  justify="left").grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 8))
        self.vars = {
            "entry": tk.StringVar(value=f"{price:.10g}"), "stop": tk.StringVar(), "target": tk.StringVar(),
            "trigger": tk.StringVar(value="at_or_above"), "setup": tk.StringVar(), "reviewer": tk.StringVar(),
        }
        rows = (("Entry trigger price", "entry"), ("Stop price", "stop"), ("Target price", "target"),
                ("Your setup (not a social post)", "setup"), ("Reviewer name/initials", "reviewer"))
        for i, (lbl, k) in enumerate(rows, start=1):
            ttk.Label(frm, text=lbl).grid(row=i, column=0, sticky="w", pady=2)
            ttk.Entry(frm, textvariable=self.vars[k], width=40).grid(row=i, column=1, sticky="w", pady=2)
        ttk.Label(frm, text="Trigger").grid(row=6, column=0, sticky="w", pady=2)
        ttk.Combobox(frm, textvariable=self.vars["trigger"], values=("at_or_above", "at_or_below"),
                     state="readonly", width=14).grid(row=6, column=1, sticky="w")
        self.contract_ok = tk.BooleanVar(value=False)
        self.social_only = tk.BooleanVar(value=False)
        ttk.Checkbutton(frm, text="I checked the contract (no transfer restrictions, no concentrated ownership)",
                        variable=self.contract_ok).grid(row=7, column=0, columnspan=2, sticky="w", pady=(8, 0))
        ttk.Checkbutton(frm, text="This entry is based only on a social post",
                        variable=self.social_only).grid(row=8, column=0, columnspan=2, sticky="w")
        ttk.Label(frm, text="The approval expires in 5 minutes. A paper fill needs a LATER quote that\n"
                            "meets your trigger while all six checks still pass.",
                  foreground="#6b7280").grid(row=9, column=0, columnspan=2, sticky="w", pady=8)
        btns = ttk.Frame(frm)
        btns.grid(row=10, column=0, columnspan=2, sticky="e")
        ttk.Button(btns, text="Cancel", command=self.destroy).pack(side="right")
        ttk.Button(btns, text="Record approval", command=self.submit).pack(side="right", padx=6)
        self.grab_set()

    def submit(self) -> None:
        v = {k: x.get().strip() for k, x in self.vars.items()}
        try:
            entry, stop, target = float(v["entry"]), float(v["stop"]), float(v["target"])
        except ValueError:
            messagebox.showerror(APP_NAME, "Entry, stop and target must be numbers.", parent=self)
            return
        if not (0 < stop < entry < target):
            messagebox.showerror(APP_NAME, "Need 0 < stop < entry < target.", parent=self)
            return
        if not v["setup"] or not v["reviewer"]:
            messagebox.showerror(APP_NAME, "Describe your setup and enter a reviewer name.", parent=self)
            return
        if not self.contract_ok.get():
            messagebox.showerror(APP_NAME, "Check the contract first. Without it the ticket is rejected.",
                                 parent=self)
            return
        ok, msg = F.record_approval(self.app.cfg, self.snap["snapshot_id"], entry, stop, target, v["trigger"],
                                    v["setup"], v["reviewer"], "PASS", "YES" if self.social_only.get() else "NO")
        print(msg)
        (messagebox.showinfo if ok else messagebox.showerror)(APP_NAME, msg, parent=self)
        if ok:
            self.destroy()


def selftest() -> int:
    """Used by install.bat: check Python, tkinter, config and that a window can be created."""
    if sys.version_info < (3, 11):
        if sys.stdout:
            print(f"Python {sys.version.split()[0]} is too old; 3.11+ needed")
        return 1
    F.load_config()
    F.load_watchlist(ROOT / "watchlist.csv")
    root = tk.Tk()
    root.withdraw()
    root.destroy()
    msg = f"selftest OK: Python {sys.version.split()[0]}, Tk {tk.TkVersion}, data folder {ROOT}"
    (ROOT / "output").mkdir(exist_ok=True)
    (ROOT / "output" / "selftest.log").write_text(msg, encoding="utf-8")
    if sys.stdout:
        print(msg)
    return 0


def main() -> None:
    if "--selftest" in sys.argv:
        raise SystemExit(selftest())
    try:
        App().mainloop()
    except Exception:  # noqa: BLE001
        _fatal("Grok Floors Desk stopped with an error:\n\n" + traceback.format_exc())
        raise SystemExit(1)


if __name__ == "__main__":
    main()
