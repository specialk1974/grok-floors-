"""Updater tests with an in-memory fake GitHub (no network)."""
import io
import json
import zipfile
from pathlib import Path

import pytest

import updater as U

GOOD_FLOORS = "print('floors v2')\n"


def make_zip(files: dict, top="specialk1974-grok-floors--abc123/"):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, data in files.items():
            z.writestr(top + name, data)
    return buf.getvalue()


def fake_github(zip_bytes, sha="b" * 40):
    calls = []

    def fetch(url):
        calls.append(url)
        if "/commits/" in url:
            return json.dumps({"sha": sha, "commit": {"message": "New feature\nbody",
                                                       "committer": {"date": "2026-12-10T08:00:00Z"}}}).encode()
        if "/zipball/" in url:
            return zip_bytes
        raise AssertionError(url)
    fetch.calls = calls
    return fetch


@pytest.fixture
def install(tmp_path):
    (tmp_path / "floors.py").write_text("print('floors v1')\n")
    (tmp_path / "desk_app.py").write_text("print('app v1')\n")
    (tmp_path / "updater.py").write_text("print('updater v1')\n")
    (tmp_path / "watchlist.csv").write_text("floor,chain,token_id,pair_id,label\nMY,ROWS,KEEP,ME,x\n")
    (tmp_path / "approvals.csv").write_text("mine\n")
    (tmp_path / "config.json").write_text(json.dumps({"paper": {"starting_cash": 500}, "update": {
        "repo": "specialk1974/grok-floors-", "branch": "main"}}))
    (tmp_path / "output").mkdir()
    (tmp_path / "output" / "state.json").write_text("{\"cash\": 1}")
    return tmp_path


NEW = {"floors.py": GOOD_FLOORS, "desk_app.py": "print('app v2')\n", "updater.py": "print('u2')\n",
       "watchlist.csv": "floor,chain,token_id,pair_id,label\n", "approvals.csv": "",
       "config.json": json.dumps({"paper": {"starting_cash": 150, "new_knob": 7}, "brand_new": {"x": 1}}),
       "output/state.json": "{}", "tests/test_new.py": "x = 1\n"}


def test_check_reports_available(install):
    info = U.check(install, fake_github(make_zip(NEW)))
    assert info["available"] and info["current"] == "" and info["message"] == "New feature"


def test_update_replaces_code_and_keeps_user_data(install):
    res = U.apply_update(install, fake_github(make_zip(NEW)))
    assert (install / "floors.py").read_text() == GOOD_FLOORS
    assert "KEEP" in (install / "watchlist.csv").read_text()
    assert (install / "approvals.csv").read_text() == "mine\n"
    assert (install / "output" / "state.json").read_text() == "{\"cash\": 1}"
    cfg = json.loads((install / "config.json").read_text())
    assert cfg["paper"]["starting_cash"] == 500 and cfg["paper"]["new_knob"] == 7 and cfg["brand_new"] == {"x": 1}
    assert (install / "tests" / "test_new.py").exists()
    assert U.local_version(install) == "b" * 40
    assert "floors.py" in res["changed"] and Path(res["backup"], "floors.py").read_text() == "print('floors v1')\n"
    assert not U.check(install, fake_github(make_zip(NEW)))["available"]


def test_broken_update_rolls_back(install):
    bad = dict(NEW, **{"floors.py": "def broken(:\n"})
    with pytest.raises(U.UpdateError, match="rolled back"):
        U.apply_update(install, fake_github(make_zip(bad)))
    assert (install / "floors.py").read_text() == "print('floors v1')\n"
    assert not (install / "tests" / "test_new.py").exists()
    assert U.local_version(install) == ""


def test_unsafe_archive_refused(install):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("top/floors.py", GOOD_FLOORS)
        z.writestr("top/../../evil.py", "x")
    with pytest.raises(U.UpdateError, match="unsafe"):
        U.apply_update(install, fake_github(buf.getvalue()))
    assert (install / "floors.py").read_text() == "print('floors v1')\n"


def test_wrong_archive_refused(install):
    with pytest.raises(U.UpdateError, match="does not look like"):
        U.apply_update(install, fake_github(make_zip({"README.md": "hi"})))


@pytest.mark.parametrize("url", ["https://evil.example.com/x.zip", "http://api.github.com/repos/a/b"])
def test_only_github_hosts(url):
    with pytest.raises(U.UpdateError, match="not allowed"):
        U._get(url)


# ---------------------------------------------------------------- .exe releases

import hashlib


def release_fetch(tag="v1.0.5", body=b"MZnew-exe", digest=True):
    def fetch(url):
        if url.endswith("/releases/latest"):
            asset = {"name": U.EXE_ASSET, "size": len(body),
                     "browser_download_url": "https://github.com/o/r/releases/download/x/GrokFloorsDesk.exe"}
            if digest:
                asset["digest"] = "sha256:" + hashlib.sha256(body).hexdigest()
            return json.dumps({"tag_name": tag, "name": f"Grok Floors Desk {tag}",
                               "published_at": "2026-12-10T09:00:00Z", "assets": [asset]}).encode()
        return body
    return fetch


def test_release_version_compare(install):
    f = release_fetch("v1.0.12")
    assert U.check_release(install, f, current="v1.0.9")["available"]
    assert not U.check_release(install, f, current="v1.0.12")["available"]
    assert not U.check_release(install, f, current="v1.0.13")["available"]
    assert U.check_release(install, f, current="")["available"]


def test_exe_swap(install):
    exe = install / "GrokFloorsDesk.exe"
    exe.write_bytes(b"MZold")
    f = release_fetch()
    info = U.check_release(install, f, current="v1.0.1")
    U.apply_exe_update(info, exe, fetch=f)
    assert exe.read_bytes() == b"MZnew-exe"
    assert (install / "GrokFloorsDesk.old.exe").read_bytes() == b"MZold"
    U.cleanup_old_exe(exe)
    assert not (install / "GrokFloorsDesk.old.exe").exists()


@pytest.mark.parametrize("body,tamper", [(b"<html>not exe", False), (b"MZgood", True)])
def test_exe_rejects_bad_downloads(install, body, tamper):
    exe = install / "GrokFloorsDesk.exe"
    exe.write_bytes(b"MZold")
    info = U.check_release(install, release_fetch(body=body), current="v1")
    if tamper:
        info["digest"] = "sha256:" + "0" * 64
    with pytest.raises(U.UpdateError):
        U.apply_exe_update(info, exe, fetch=release_fetch(body=body))
    assert exe.read_bytes() == b"MZold"


def test_release_without_exe_is_error(install):
    f = lambda url: json.dumps({"tag_name": "v2", "assets": []}).encode()  # noqa: E731
    with pytest.raises(U.UpdateError):
        U.check_release(install, f)
