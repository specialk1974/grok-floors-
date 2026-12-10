"""Self-update from GitHub for the four-floor paper desk.

Downloads the latest commit of the configured branch as a zip, replaces the
program files and keeps your data: watchlist.csv, approvals.csv,
manual_snapshots.csv, config.json (new settings are merged in, your values
win) and everything in output/. The previous files are backed up to
.backup/<time>/ and restored automatically if the new code fails to compile.

Only talks to api.github.com and codeload.github.com.
"""
from __future__ import annotations

import io
import json
import os
import shutil
import tempfile
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent
DEFAULT_REPO = "specialk1974/grok-floors-"
DEFAULT_BRANCH = "main"
UPDATE_HOSTS = {"api.github.com", "codeload.github.com"}
USER_FILES = {"watchlist.csv", "approvals.csv", "manual_snapshots.csv", "config.json"}
SKIP_DIRS = {"output", ".backup", ".git", "__pycache__", ".pytest_cache"}
VERSION_FILE = ".version"
MAX_ZIP_BYTES = 50 * 1024 * 1024


class UpdateError(RuntimeError):
    pass


def _settings(root: Path) -> tuple[str, str]:
    try:
        cfg = json.loads((root / "config.json").read_text(encoding="utf-8"))
        u = cfg.get("update", {})
        return u.get("repo", DEFAULT_REPO), u.get("branch", DEFAULT_BRANCH)
    except (OSError, ValueError):
        return DEFAULT_REPO, DEFAULT_BRANCH


class _GuardedRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urlparse(newurl).hostname not in UPDATE_HOSTS or urlparse(newurl).scheme != "https":
            raise UpdateError(f"refused redirect to {urlparse(newurl).hostname}")
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and urlparse(newurl).hostname != "api.github.com":
            new.remove_header("Authorization")  # token only ever goes to the API host
        return new


def _get(url: str, timeout: float = 30) -> bytes:
    u = urlparse(url)
    if u.scheme != "https" or u.hostname not in UPDATE_HOSTS:
        raise UpdateError(f"host not allowed: {u.hostname}")
    headers = {"User-Agent": "paper-research-desk-updater", "Accept": "application/vnd.github+json"}
    token = os.environ.get("GITHUB_TOKEN", "")
    if token and u.hostname == "api.github.com":
        headers["Authorization"] = f"Bearer {token}"
    opener = urllib.request.build_opener(_GuardedRedirect)
    try:
        with opener.open(urllib.request.Request(url, headers=headers), timeout=timeout) as r:
            data = r.read(MAX_ZIP_BYTES + 1)
    except UpdateError:
        raise
    except Exception as e:  # noqa: BLE001
        code = getattr(e, "code", None)
        hint = " (repo private? set GITHUB_TOKEN)" if code == 404 else ""
        raise UpdateError(f"download failed: {code or type(e).__name__}{hint}") from None
    if len(data) > MAX_ZIP_BYTES:
        raise UpdateError("download too large")
    return data


def local_version(root: Path = ROOT) -> str:
    p = root / VERSION_FILE
    return p.read_text(encoding="utf-8").strip() if p.exists() else ""


def check(root: Path = ROOT, fetch=_get) -> dict:
    """Return {'latest': sha, 'current': sha, 'available': bool, 'message': str, 'date': str}."""
    repo, branch = _settings(root)
    info = json.loads(fetch(f"https://api.github.com/repos/{repo}/commits/{branch}"))
    sha = info["sha"]
    cur = local_version(root)
    return {"latest": sha, "current": cur, "available": sha != cur,
            "message": (info.get("commit", {}).get("message") or "").splitlines()[0][:120],
            "date": info.get("commit", {}).get("committer", {}).get("date", "")}


def _merge_config(old: dict, new: dict) -> dict:
    """Keep every user value; add keys that exist only in the new defaults."""
    out = dict(old)
    for k, v in new.items():
        if k not in out:
            out[k] = v
        elif isinstance(v, dict) and isinstance(out[k], dict):
            out[k] = _merge_config(out[k], v)
    return out


def _safe_members(zf: zipfile.ZipFile) -> tuple[str, list[zipfile.ZipInfo]]:
    names = [i for i in zf.infolist() if not i.is_dir()]
    if not names:
        raise UpdateError("empty archive")
    top = names[0].filename.split("/")[0] + "/"
    out = []
    for i in names:
        n = i.filename
        if not n.startswith(top) or n.startswith("/") or "\\" in n or ".." in Path(n).parts:
            raise UpdateError(f"unsafe path in archive: {n}")
        out.append(i)
    return top, out


def apply_update(root: Path = ROOT, fetch=_get, sha: str | None = None) -> dict:
    """Download and install the latest version. Returns a summary dict."""
    repo, branch = _settings(root)
    if sha is None:
        sha = check(root, fetch)["latest"]
    data = fetch(f"https://api.github.com/repos/{repo}/zipball/{sha}")
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise UpdateError("download is not a zip file") from None
    top, members = _safe_members(zf)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup = root / ".backup" / stamp
    changed, added, merged = [], [], False
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        for m in members:
            rel = m.filename[len(top):]
            if not rel:
                continue
            dest = tmp / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(m) as src, open(dest, "wb") as out:
                shutil.copyfileobj(src, out)
        if not (tmp / "floors.py").exists() or not (tmp / "desk_app.py").exists():
            raise UpdateError("archive does not look like this app")
        for src in sorted(p for p in tmp.rglob("*") if p.is_file()):
            rel = src.relative_to(tmp)
            if rel.parts[0] in SKIP_DIRS:
                continue
            dest = root / rel
            if rel.as_posix() in USER_FILES and dest.exists():
                if rel.as_posix() == "config.json":
                    try:
                        old = json.loads(dest.read_text(encoding="utf-8"))
                        new = json.loads(src.read_text(encoding="utf-8"))
                        mergedcfg = _merge_config(old, new)
                        if mergedcfg != old:
                            (backup / rel).parent.mkdir(parents=True, exist_ok=True)
                            shutil.copy2(dest, backup / rel)
                            dest.write_text(json.dumps(mergedcfg, indent=2), encoding="utf-8")
                            merged = True
                    except ValueError:
                        pass  # leave a hand-edited config alone if either side is invalid
                continue
            if dest.exists():
                if dest.read_bytes() == src.read_bytes():
                    continue
                (backup / rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(dest, backup / rel)
                changed.append(rel.as_posix())
            else:
                added.append(rel.as_posix())
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dest)
    # compile check; roll back if the new code is broken
    try:
        for f in ("floors.py", "desk_app.py", "updater.py"):
            compile((root / f).read_text(encoding="utf-8"), f, "exec")
    except (SyntaxError, ValueError, OSError) as e:
        rollback(root, backup, added)
        raise UpdateError(f"new version failed to compile, rolled back: {str(e)[:200]}") from None
    (root / VERSION_FILE).write_text(sha, encoding="utf-8")
    return {"sha": sha, "changed": changed, "added": added, "config_merged": merged,
            "backup": str(backup) if (changed or merged) else ""}


def rollback(root: Path, backup: Path, added: list[str]) -> None:
    if backup.exists():
        for f in backup.rglob("*"):
            if f.is_file():
                dest = root / f.relative_to(backup)
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(f, dest)
    for rel in added:
        try:
            (root / rel).unlink()
        except OSError:
            pass


if __name__ == "__main__":
    info = check()
    print(json.dumps(info, indent=2))
    if info["available"]:
        print(json.dumps(apply_update(sha=info["latest"]), indent=2))
