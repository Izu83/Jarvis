"""The always-on hub: a slice of Jarvis on a small Linux computer that never sleeps (a Raspberry Pi).

Your PC sleeps and gets switched off; the hub doesn't. So the jobs that are about waiting go to it:
- watching web pages ("tell me when the new drop is out", pagewatch.py), every few minutes, for days;
- reminders ("remind me at 7"), which then fire even when the PC is off.
When one fires, the hub sends the notification to your phone itself (the same Web Push keys as the PC, which it
gets from the PC), and the PC, when it's on, also puts it in your chat.

You still talk to Jarvis on your PC (or the app): when you ask for a page watch or a reminder there, the PC hands
it to the hub. If the hub can't be reached, the PC keeps it itself, as before.

The PC and the hub talk over your home network on port 8790. Every message is encrypted and signed with a key only
they have (AES-256-GCM, like the phone link), carries the time, and is used once, so nobody else on the network can
read, fake or replay one.

    python -m jarvis.hub            run it (the installer makes it a service that starts with the Pi)
    python -m jarvis.hub --setup    make the key and show the code to type on the PC (run.bat --hub)
    python -m jarvis.hub --code     show that code again
It also updates itself from GitHub once a night and restarts when there was something new.

Only portable parts of Jarvis are imported here (no Windows libraries), so this runs on Linux.
"""
import argparse
import base64
import json
import logging
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .config import ROOT, secret, set_secret

log = logging.getLogger("jarvis.hub")

PORT = 8790
SKEW = 120                     # seconds a message may be old (or the clocks apart)
EVENTS_FILE = ROOT / ".brain" / "hub-events.json"
PC_FILE = ROOT / ".brain" / "hub-pc.json"
AAD_ASK, AAD_REPLY = b"jarvis-hub", b"jarvis-hub-reply"
SYNCED_KEYS = ("NVIDIA_API_KEY", "GROQ_API_KEY")   # what the hub's quick AI may use (from the PC)
STARTED = time.time()

_events: list[dict] = []
_events_lock = threading.Lock()
_used: dict[str, float] = {}   # message ids seen in the last few minutes (no replays)


# ------------------------------------------------------------------ the key and the sealed messages

def new_key() -> str:
    return base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode()


def _aes(key: str) -> AESGCM:
    raw = base64.urlsafe_b64decode(key + "=" * (-len(key) % 4))
    if len(raw) != 32:
        raise ValueError("That isn't a hub key.")
    return AESGCM(raw)


def seal(key: str, obj: dict, aad: bytes = AAD_ASK) -> bytes:
    data = json.dumps({"t": time.time(), "id": secrets.token_hex(8), "body": obj}).encode()
    nonce = secrets.token_bytes(12)
    return base64.b64encode(nonce + _aes(key).encrypt(nonce, data, aad))


def unseal(key: str, blob: bytes, aad: bytes = AAD_ASK, check_replay: bool = True) -> dict:
    """The message inside, or ValueError when it's not from someone with the key, too old, or seen before."""
    try:
        raw = base64.b64decode(blob)
        data = json.loads(_aes(key).decrypt(raw[:12], raw[12:], aad))
    except (InvalidTag, ValueError, TypeError) as e:
        raise ValueError("not sealed with this key") from e
    if abs(time.time() - float(data.get("t", 0))) > SKEW:
        raise ValueError("too old (or the clocks are far apart)")
    if check_replay:
        now = time.time()
        for k in [k for k, t in _used.items() if now - t > 2 * SKEW]:
            _used.pop(k, None)
        if data.get("id") in _used:
            raise ValueError("seen before")
        _used[data.get("id")] = now
    return data.get("body") or {}


# ------------------------------------------------------------------ telling you

def _event(title: str, body: str, url: str = "") -> None:
    with _events_lock:
        _events.append({"at": time.time(), "title": title, "body": body, "url": url})
        del _events[:-200]
        try:
            EVENTS_FILE.parent.mkdir(exist_ok=True)
            EVENTS_FILE.write_text(json.dumps(_events), encoding="utf-8")
        except OSError:
            log.warning("Couldn't save the hub's events", exc_info=True)


def _push(title: str, body: str, tag: str, url: str) -> None:
    try:
        from . import push
        if not push.have_subs():
            log.warning("No phone to notify yet: the PC hasn't shared its notification keys with the hub.")
            return
        push.send(title, body, tag, url)
    except Exception:
        log.exception("Couldn't send the notification")


def page_news(title: str, body: str, url: str = "") -> None:
    _event(title, body, url)
    _push(title, body, "page", url or "./")


def reminder(title: str, body: str, call: bool = False) -> None:
    _event(title, body)
    if call:
        _push("📞 Jarvis is calling…", body or "Tap to answer.", "call", "./?call=1")
    else:
        _push(title, body, "watch", "./")


# ------------------------------------------------------------------ what the PC can ask

def _sync(body: dict) -> dict:
    """The PC's Web Push keys and phones (so the hub's notifications reach the same phones), the AI keys its quick
    judgements use, and the PC's network card (to wake it)."""
    from . import push
    changed = []
    vapid = body.get("vapid")
    if vapid and isinstance(vapid, dict) and vapid.get("private_pem"):
        old = push.VAPID_FILE.read_text() if push.VAPID_FILE.exists() else ""
        new = json.dumps(vapid)
        if old != new:
            push.VAPID_FILE.parent.mkdir(exist_ok=True)
            push.VAPID_FILE.write_text(new)
            push._V = push._vapid()
            changed.append("notification keys")
    subs = body.get("subs")
    if isinstance(subs, list):
        with push._lock:
            push._save_subs([s for s in subs if isinstance(s, dict) and s.get("endpoint")][-10:])
    for name in SYNCED_KEYS:
        value = (body.get("keys") or {}).get(name)
        if value and value != secret(name):
            set_secret(name, value)
            changed.append(name.split("_")[0].title() + " key")
    if isinstance(body.get("pc"), dict):
        PC_FILE.write_text(json.dumps(body["pc"]), encoding="utf-8")
    if changed:
        log.info("The PC shared: %s.", ", ".join(changed))
    return {"ok": True, "phones": len(subs) if isinstance(subs, list) else None}


def handle(body: dict) -> dict:
    from . import pagewatch, watchers
    op = body.get("op")
    if op == "status":
        return {"ok": True, "name": socket.gethostname(), "pages": pagewatch.count(),
                "reminders": sum(1 for w in watchers._watches.values() if w["kind"] == "at"),
                "up": int(time.time() - STARTED), "version": _version()}
    if op == "watch":
        return {"text": pagewatch.add(body.get("url", ""), body.get("what", ""), body.get("every_minutes") or 0,
                                      bool(body.get("once")))}
    if op == "stop":
        return {"text": pagewatch.cancel(body.get("which", "all"))}
    if op == "remind":
        minutes = max(0.05, float(body.get("in_minutes") or 0))
        watchers.remind(body.get("message", ""), in_minutes=minutes, call=bool(body.get("call")))
        return {"ok": True}
    if op == "list":
        rem = [w for w in watchers._watches.values() if w["kind"] == "at"]
        text = pagewatch.listing()
        if rem:
            text += "\nReminders on the hub: " + "; ".join(
                f"{w['label']} (at {w['when']:.0f})" for w in sorted(rem, key=lambda w: w["when"]))
        return {"text": text, "reminders": [{"label": w["label"], "when": w["when"]} for w in rem]}
    if op == "cancel_all":
        n = sum(1 for w in watchers._watches.values() if w["kind"] == "at")
        watchers.clear()
        return {"text": pagewatch.cancel("all") + (f" Cancelled {n} reminder(s) on the hub." if n else "")}
    if op == "events":
        since = float(body.get("since") or 0)
        with _events_lock:
            return {"events": [e for e in _events if e["at"] > since]}
    if op == "sync":
        return _sync(body)
    if op == "wake":
        from . import wake
        try:
            pc = json.loads(PC_FILE.read_text(encoding="utf-8"))
            wake.send(pc["mac"], pc.get("broadcast", ""))
            return {"text": f"Sent {pc.get('name', 'your PC')} a wake-up signal."}
        except (OSError, ValueError, KeyError):
            return {"text": "The hub doesn't know your PC's network card yet: start Jarvis on the PC once."}
    return {"error": "unknown"}


class _Handler(BaseHTTPRequestHandler):
    server_version = "JarvisHub"
    sys_version = ""

    def log_message(self, fmt, *args):
        log.debug("%s " + fmt, self.client_address[0], *args)

    def _send(self, code: int, data: bytes, kind: str = "text/plain") -> None:
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self._send(200, b"Jarvis hub\n")

    def do_POST(self):
        key = secret("HUB_KEY")
        size = int(self.headers.get("Content-Length") or 0)
        if self.path != "/api" or not key or not 0 < size < 2_000_000:
            return self._send(404, b"")
        try:
            body = unseal(key, self.rfile.read(size))
        except ValueError as e:
            log.info("Refused a message from %s: %s", self.client_address[0], e)
            return self._send(403, b"")
        try:
            out = handle(body)
        except Exception as e:
            log.exception("The hub couldn't do %s", body.get("op"))
            out = {"error": str(e)}
        self._send(200, seal(key, out, AAD_REPLY))


# ------------------------------------------------------------------ keeping itself up to date

def _version() -> str:
    try:
        return subprocess.run(["git", "-C", str(ROOT), "rev-parse", "--short", "HEAD"], capture_output=True,
                              text=True, timeout=10).stdout.strip()
    except OSError:
        return ""


def _update_nightly() -> None:
    """At about 4 in the morning: get the newest Jarvis from GitHub; when there was something new, restart (the
    service starts it again)."""
    while True:
        time.sleep(600)
        if time.localtime().tm_hour != 4 or not (ROOT / ".git").exists():
            continue
        before = _version()
        try:
            subprocess.run(["git", "-C", str(ROOT), "pull", "--ff-only", "-q"], capture_output=True, timeout=300)
        except (OSError, subprocess.TimeoutExpired):
            log.info("Couldn't update", exc_info=True)
            continue
        if _version() != before:
            log.info("Updated to %s; restarting.", _version())
            os._exit(0)
        time.sleep(3600)


# ------------------------------------------------------------------ running it

def _addresses() -> list[str]:
    out = [f"{socket.gethostname()}.local"]
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("1.1.1.1", 80))
            out.append(s.getsockname()[0])
    except OSError:
        pass
    return out


def code() -> str:
    """What to type on the PC (run.bat --hub): where the hub is, and the key."""
    key = secret("HUB_KEY")
    return " ".join(f"http://{a}:{PORT}" for a in _addresses()) + f" {key}"


def setup() -> None:
    if not secret("HUB_KEY"):
        set_secret("HUB_KEY", new_key())
    print("The hub is set up. On your PC, open a terminal in the Jarvis folder and run:  run.bat --hub")
    print("When it asks, paste this line (it's the hub's address and its private key: keep it to yourself):\n")
    print("  " + code() + "\n")


def serve() -> None:
    from . import pagewatch, watchers
    try:
        _events.extend(json.loads(EVENTS_FILE.read_text(encoding="utf-8"))[-200:])
    except (OSError, ValueError):
        pass
    if not secret("HUB_KEY"):
        set_secret("HUB_KEY", new_key())
        log.info("Made a new hub key; run `python -m jarvis.hub --code` to see what to type on the PC.")
    watchers.set_notifier(reminder)
    watchers.load_reminders()
    pagewatch.set_notifier(page_news)
    pagewatch.load()
    threading.Thread(target=_update_nightly, daemon=True, name="update").start()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), _Handler)
    log.info("Jarvis hub on port %d (%s), version %s.", PORT, ", ".join(_addresses()), _version() or "?")
    server.serve_forever()


def main() -> None:
    parser = argparse.ArgumentParser(prog="jarvis.hub")
    parser.add_argument("--setup", action="store_true", help="make the hub key and show what to type on the PC")
    parser.add_argument("--code", action="store_true", help="show what to type on the PC again")
    args = parser.parse_args()
    if args.setup:
        return setup()
    if args.code:
        return print(code())
    handlers = [logging.FileHandler(ROOT / "jarvis-hub.log", encoding="utf-8"), logging.StreamHandler(sys.stdout)]
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s: %(message)s", datefmt="%m-%d %H:%M:%S",
                        handlers=handlers)
    for noisy in ("urllib3",):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    serve()


if __name__ == "__main__":
    main()
