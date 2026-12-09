import subprocess
import sys
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest
import requests

from jarvis import hub, hubclient, pagewatch, watchers

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def running(tmp_path, monkeypatch):
    key = hub.new_key()
    monkeypatch.setenv("HUB_KEY", key)
    monkeypatch.setattr(hub, "EVENTS_FILE", tmp_path / "events.json")
    monkeypatch.setattr(hub, "PC_FILE", tmp_path / "pc.json")
    monkeypatch.setattr(hub, "_events", [])
    monkeypatch.setattr(pagewatch, "FILE", tmp_path / "pw.json")
    monkeypatch.setattr(pagewatch, "_watches", {})
    monkeypatch.setattr(pagewatch, "_loaded", True)
    monkeypatch.setattr(pagewatch, "_ensure_loop", lambda: None)
    monkeypatch.setattr(pagewatch, "read", lambda url: ["Old shoe"])
    monkeypatch.setattr(watchers, "REMINDERS_FILE", tmp_path / "rem.json")
    monkeypatch.setattr(watchers, "_watches", {})
    monkeypatch.setattr(watchers, "_ensure_loop", lambda: None)
    server = ThreadingHTTPServer(("127.0.0.1", 0), hub._Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    monkeypatch.setitem(hubclient.settings, "hub_url", url)
    yield key, url
    server.shutdown()


def test_the_pc_hands_the_hub_a_page_watch_and_a_reminder(running):
    assert hubclient.call("status")["ok"]
    said = hubclient.watch_page({"url": "https://shop.example/drops", "what": "a new drop"})
    assert "shop.example" in said and "while your PC is off" in said
    assert pagewatch.count() == 1
    said = hubclient.remind({"message": "Drink water", "in_minutes": 30})
    assert said.startswith("Okay, I'll notify you at ") and "Drink water" in said
    w = next(iter(watchers._watches.values()))
    assert w["kind"] == "at" and 29 * 60 < w["when"] - time.time() <= 30 * 60
    listing = hubclient.listing()
    assert "shop.example: a new drop" in listing and "Drink water" in listing
    assert "Stopped watching 1 page" in hubclient.cancel_all()


def test_what_the_hub_announced_lands_in_the_chat_once(running, tmp_path, monkeypatch):
    monkeypatch.setattr(hubclient, "SEEN_FILE", tmp_path / "seen.txt")
    monkeypatch.setattr(hub, "_push", lambda *a: None)
    hub.page_news("🛍️ shop.example", "AJ1 is out!", "https://shop.example/aj1")
    posted = []
    hubclient._poll(posted.append)
    hubclient._poll(posted.append)
    assert posted == ["🛍️ shop.example: AJ1 is out!\nhttps://shop.example/aj1"]


def test_only_the_key_opens_the_hub(running):
    key, url = running
    other = hub.new_key()
    assert requests.post(url + "/api", data=hub.seal(other, {"op": "status"}), timeout=5).status_code == 403
    assert requests.post(url + "/api", data=b"hello", timeout=5).status_code == 403
    sealed = hub.seal(key, {"op": "status"})
    assert requests.post(url + "/api", data=sealed, timeout=5).status_code == 200
    assert requests.post(url + "/api", data=sealed, timeout=5).status_code == 403   # a replay


def test_an_old_message_is_refused(monkeypatch):
    key = hub.new_key()
    sealed = hub.seal(key, {"op": "status"})
    monkeypatch.setattr(hub.time, "time", lambda: time.monotonic() * 0 + 10**10)
    with pytest.raises(ValueError):
        hub.unseal(key, sealed)


def test_a_hub_that_cant_be_reached_leaves_the_job_to_the_pc(monkeypatch):
    monkeypatch.setenv("HUB_KEY", hub.new_key())
    monkeypatch.setitem(hubclient.settings, "hub_url", "http://127.0.0.1:9")
    assert hubclient.watch_page({"url": "https://x.example", "what": "y"}) is None
    assert hubclient.remind({"message": "x", "in_minutes": 5}) is None


def test_no_hub_means_nothing_changes(monkeypatch):
    monkeypatch.setitem(hubclient.settings, "hub_url", "")
    assert hubclient.call("status") is None and hubclient.listing() == "" and hubclient.cancel_all() == ""


BLOCK_WINDOWS = r'''
import ctypes, importlib.abc, sys
WINDOWS = ("win32", "winreg", "_winreg", "pywintypes", "pythoncom", "comtypes", "uiautomation", "winrt", "winsound",
           "webview", "tkinter", "sounddevice", "openwakeword", "faster_whisper", "mss", "cv2")
class Block(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0].startswith(WINDOWS):
            raise ImportError("no " + name + " on Linux")
sys.meta_path.insert(0, Block())
for attr in ("windll", "WinDLL", "oledll", "WinError"):
    if hasattr(ctypes, attr):
        delattr(ctypes, attr)
from jarvis import hub, pagewatch, watchers, push, wake, quickai, activity
print(hub.handle({"op": "status"})["ok"], hub.handle({"op": "list"})["text"][:9])
'''


def test_the_hub_needs_nothing_from_windows():
    r = subprocess.run([sys.executable, "-c", BLOCK_WINDOWS], cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr[-2000:]
    assert r.stdout.split()[0] == "True"
