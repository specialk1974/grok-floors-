"""GROKBOT Floors desk: the desktop app for the four-floor PAPER research desk.

Starts the local engine (server.py, 127.0.0.1 only) and shows the
GROKBOT-style screen (ui/index.html) in its own window:
  1. pywebview (Edge WebView2) - its own window, icon and taskbar button;
  2. otherwise Microsoft Edge / Chrome in app mode;
  3. otherwise your default browser.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from paths import ASSETS, DATA as ROOT, FROZEN  # noqa: E402

os.chdir(ROOT)
APP_NAME = "GROKBOT Floors"


def _fatal(msg: str) -> None:
    """Show a startup error even without a console, and log it."""
    try:
        (ROOT / "output").mkdir(exist_ok=True)
        (ROOT / "output" / "app_error.log").write_text(msg, encoding="utf-8")
    except OSError:
        pass
    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, msg[-1500:], f"{APP_NAME} - error", 0x10)
            return
        except Exception:  # noqa: BLE001
            pass
    if sys.__stderr__:
        sys.__stderr__.write(msg + "\n")


try:
    import floors as F  # noqa: E402
    import server  # noqa: E402
    import updater  # noqa: E402
except Exception:  # noqa: BLE001
    _fatal(f"{APP_NAME} could not start:\n\n" + traceback.format_exc())
    raise SystemExit(1)


def _restart_cmd() -> list[str]:
    if FROZEN:
        return [sys.executable]
    exe = sys.executable
    if os.name == "nt" and exe.lower().endswith("python.exe"):
        exe = exe[:-10] + "pythonw.exe"
    return [exe, str(Path(__file__).resolve())]


def _find_app_browser() -> str | None:
    cands = []
    if os.name == "nt":
        for base in (os.environ.get("PROGRAMFILES(X86)"), os.environ.get("PROGRAMFILES"), os.environ.get("LOCALAPPDATA")):
            if base:
                cands += [Path(base) / "Microsoft/Edge/Application/msedge.exe",
                          Path(base) / "Google/Chrome/Application/chrome.exe"]
    for c in cands:
        if c.exists():
            return str(c)
    for name in ("msedge", "google-chrome", "chromium", "chromium-browser"):
        p = shutil.which(name)
        if p:
            return p
    return None


def run_window(url: str, engine: "server.Engine") -> None:
    try:
        import webview  # pywebview
    except Exception:  # noqa: BLE001
        webview = None
    if webview is not None:
        try:
            _run_webview(webview, url, engine)
            return
        except Exception:  # noqa: BLE001  (e.g. WebView2 runtime missing): use a browser window
            (ROOT / "output").mkdir(exist_ok=True)
            (ROOT / "output" / "window_fallback.log").write_text(traceback.format_exc(), encoding="utf-8")
    _run_browser_window(url, engine)


def _run_webview(webview, url: str, engine: "server.Engine") -> None:
    win = webview.create_window(APP_NAME, url, width=1440, height=920, min_size=(980, 640),
                                background_color="#0b0c0f", text_select=True)

    def watch():
        while True:
            time.sleep(1)
            if engine.restart_requested:
                time.sleep(1.5)
                subprocess.Popen(_restart_cmd(), cwd=str(ROOT))
                win.destroy()
                return
    threading.Thread(target=watch, daemon=True).start()
    icon = str(ASSETS / ("icon.ico" if os.name == "nt" else "icon.png"))
    try:
        webview.start(icon=icon)
    except TypeError:
        webview.start()


def _run_browser_window(url: str, engine: "server.Engine") -> None:
    """Fallbacks: app-mode browser window, else default browser; keep serving until it closes."""
    browser = _find_app_browser()
    if browser:
        prof = ROOT / "output" / ".window-profile"
        proc = subprocess.Popen([browser, f"--app={url}", f"--user-data-dir={prof}", "--window-size=1440,920",
                                 "--no-first-run", "--no-default-browser-check"])
        while proc.poll() is None:
            if engine.restart_requested:
                time.sleep(1.5)
                proc.terminate()
                subprocess.Popen(_restart_cmd(), cwd=str(ROOT))
                return
            time.sleep(1)
        return
    import webbrowser
    webbrowser.open(url)
    while not engine.restart_requested:
        time.sleep(1)
    subprocess.Popen(_restart_cmd(), cwd=str(ROOT))


def selftest() -> int:
    """Used by install.bat and the GitHub build: engine + API + UI file must work."""
    import json
    import urllib.request
    lines = []
    try:
        if sys.version_info < (3, 11):
            raise RuntimeError(f"Python {sys.version.split()[0]} is too old; 3.11+ needed")
        F.load_config()
        F.load_watchlist(ROOT / "watchlist.csv")
        httpd, url, token = server.start_server()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # never via a proxy
        html = opener.open(url, timeout=10).read().decode()
        assert "GROKBOT" in html and token in html, "UI page not served"
        req = urllib.request.Request(url + "api/state", headers={"X-Desk-Token": token})
        state = json.loads(opener.open(req, timeout=10).read())
        assert "desk" in state and "floors" in state, "state API incomplete"
        httpd.shutdown()
        try:
            import webview  # noqa: F401
            lines.append("window: pywebview")
        except Exception as e:  # noqa: BLE001
            lines.append(f"window: fallback ({type(e).__name__})")
        lines.insert(0, f"selftest OK: Python {sys.version.split()[0]}, version {updater.current_tag() or 'source'}, "
                        f"data folder {ROOT}")
        code = 0
    except Exception:  # noqa: BLE001
        lines.append("selftest FAILED:\n" + traceback.format_exc())
        code = 1
    msg = "\n".join(lines)
    (ROOT / "output").mkdir(exist_ok=True)
    (ROOT / "output" / "selftest.log").write_text(msg, encoding="utf-8")
    if sys.stdout:
        print(msg)
    return code


def main() -> None:
    if "--selftest" in sys.argv:
        raise SystemExit(selftest())
    try:
        if FROZEN:
            updater.cleanup_old_exe(Path(sys.executable))
        engine = server.Engine()
        if F.load_config().get("update", {}).get("check_on_start", True):
            engine.check_update(auto_install=F.load_config().get("update", {}).get("auto_install", True))
        if F.load_config().get("session", {}).get("auto_scan_on_open", True):
            engine.set_auto(True)  # the floor bots start looking for coins right away
        httpd, url, _ = server.start_server(engine)
        run_window(url, engine)
        if engine.session_stop:
            engine.session_stop.set()
            for _ in range(60):  # let the session finalize (closes with fresh quotes)
                if not engine.busy:
                    break
                time.sleep(1)
        httpd.shutdown()
    except Exception:  # noqa: BLE001
        _fatal(f"{APP_NAME} stopped with an error:\n\n" + traceback.format_exc())
        raise SystemExit(1)


if __name__ == "__main__":
    main()
