"""Where the app's files live.

Source install: everything sits in the project folder.
Windows .exe (PyInstaller): program files are inside the .exe; your data
(watchlist, approvals, settings, output) lives in %LOCALAPPDATA%\\GrokFloorsDesk
so it survives updates and the .exe can sit anywhere (e.g. Downloads).
"""
from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

FROZEN = bool(getattr(sys, "frozen", False))
BUNDLE = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
DEFAULT_DATA_FILES = ("config.json", "watchlist.csv", "approvals.csv", "manual_snapshots.csv")


def data_root() -> Path:
    if not FROZEN:
        return Path(__file__).resolve().parent
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    d = Path(base) / "GrokFloorsDesk"
    (d / "output").mkdir(parents=True, exist_ok=True)
    for name in DEFAULT_DATA_FILES:
        if not (d / name).exists() and (BUNDLE / name).exists():
            shutil.copy2(BUNDLE / name, d / name)
    return d


DATA = data_root()
ASSETS = BUNDLE / "assets"
