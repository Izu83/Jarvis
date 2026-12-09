"""The PC's side of the always-on hub (hub.py, e.g. a Raspberry Pi): hand it the waiting jobs, show what it found.

With a hub set up (`run.bat --hub`: its address and key, from `python -m jarvis.hub --setup` on the Pi), page
watches and reminders go to the hub, so they keep going when this PC sleeps or is off. Every minute the PC asks
the hub what it announced and puts it in your chat (the hub already sent the phone notification). Every few
minutes it shares what the hub needs to reach your phone: the Web Push keys, the phones, the AI key for its quick
judgements and this PC's network card (so it can wake the PC). If the hub can't be reached, the PC does the job
itself, as before. With no hub every function here returns None or "" and nothing runs.
"""
import datetime as dt
import hashlib
import json
import logging
import threading
import time

import requests

from . import hub
from .config import ROOT, secret, set_secret, set_setting, settings

log = logging.getLogger("jarvis.hubclient")

SEEN_FILE = ROOT / ".brain" / "hub-seen.txt"
POLL = 60
SYNC_EVERY = 6 * 3600   # and whenever something changed
NOTE = " The hub keeps watching while your PC is off."
_state = {"synced": "", "synced_at": 0.0, "down_since": 0.0}


def enabled() -> bool:
    return bool(settings.get("hub_url") and secret("HUB_KEY"))


def call(op: str, timeout: float = 8, **body) -> dict | None:
    """Ask the hub; None when there's no hub or it can't be reached right now."""
    if not enabled():
        return None
    key = secret("HUB_KEY")
    for url in str(settings["hub_url"]).split():
        try:
            r = requests.post(url.rstrip("/") + "/api", data=hub.seal(key, {"op": op, **body}), timeout=timeout)
            if r.status_code == 403:
                log.warning("The hub refused this PC's message: its key doesn't match (run.bat --hub again).")
                return None
            if r.status_code != 200:
                continue
            out = hub.unseal(key, r.content, hub.AAD_REPLY, check_replay=False)
            if _state["down_since"]:
                log.info("The hub is reachable again.")
            _state["down_since"] = 0.0
            if url != settings["hub_url"].split()[0]:   # remember the address that works
                set_setting("hub_url", " ".join([url] + [u for u in settings["hub_url"].split() if u != url]))
            return out
        except (requests.RequestException, ValueError) as e:
            log.debug("hub at %s: %s", url, e)
    if not _state["down_since"]:
        _state["down_since"] = time.time()
        log.warning("The hub can't be reached at %s.", settings["hub_url"])
    return None


# ------------------------------------------------------------------ the jobs it takes

def watch_page(args: dict) -> str | None:
    r = call("watch", timeout=60, **args)   # it reads the page once first (the baseline)
    return (r["text"] + NOTE) if r and r.get("text") else None


def stop_watching(which: str) -> str:
    r = call("stop", which=which)
    return r.get("text", "") if r else ""


def remind(args: dict) -> str | None:
    """A reminder at the time asked (worked out here, in this PC's time zone), kept by the hub."""
    if not enabled():
        return None
    from . import watchers
    try:
        when = watchers.parse_when(args.get("at", ""), args.get("in_minutes") or 0)
    except ValueError:
        return None   # the PC's own path explains the time it can't read
    message, ring = args.get("message", "") or "Reminder", bool(args.get("call"))
    r = call("remind", message=message, in_minutes=(when - time.time()) / 60, call=ring)
    if not r or not r.get("ok"):
        return None
    t = dt.datetime.fromtimestamp(when)
    day = "" if t.date() == dt.date.today() else " tomorrow" if t.date() == dt.date.today() + dt.timedelta(1) \
        else t.strftime(" on %a %d %b")
    return f"Okay, I'll {'call' if ring else 'notify'} you at {t:%H:%M}{day}: {message}." + \
        " It's on your always-on hub, so it comes even if this PC is off."


def listing() -> str:
    r = call("list")
    if not r:
        return "The hub can't be reached right now." if enabled() else ""
    text = r.get("text", "")
    rem = r.get("reminders") or []
    if rem:   # the hub writes times as seconds; say them in this PC's time
        text = text.split("\nReminders on the hub:")[0] + "\nReminders on the hub: " + "; ".join(
            f"{dt.datetime.fromtimestamp(x['when']):%a %H:%M} {x['label']}" for x in sorted(rem, key=lambda x: x["when"]))
    return "On the hub: " + text


def cancel_all() -> str:
    r = call("cancel_all")
    return (" On the hub: " + r.get("text", "")) if r else ""


def wake_pc() -> str:
    r = call("wake")
    return r.get("text", "") if r else ""


# ------------------------------------------------------------------ keeping in touch

def _share() -> None:
    from . import push, wake
    try:
        vapid = json.loads(push.VAPID_FILE.read_text())
    except (OSError, ValueError):
        vapid = None
    body = {"vapid": vapid, "subs": push._load_subs(),
            "keys": {k: secret(k) for k in hub.SYNCED_KEYS if secret(k)}}
    info = wake.info()
    if info:
        from . import pc
        body["pc"] = {**info, "name": pc.device_name()}
    digest = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
    if digest == _state["synced"] and time.time() - _state["synced_at"] < SYNC_EVERY:
        return
    r = call("sync", timeout=15, **body)
    if r and r.get("ok"):
        _state.update(synced=digest, synced_at=time.time())
        log.info("Shared the notification keys and %d phone(s) with the hub.", len(body["subs"]))


def _seen() -> float:
    try:
        return float(SEEN_FILE.read_text().strip())
    except (OSError, ValueError):
        return time.time() - 3600   # a new PC side: just the last hour


def _poll(post) -> None:
    since = _seen()
    r = call("events", since=since)
    if not r:
        return
    for e in r.get("events") or []:
        since = max(since, float(e.get("at", 0)))
        text = f"{e.get('title', '')}: {e.get('body', '')}" + (f"\n{e['url']}" if e.get("url") else "")
        try:
            post(text)
        except Exception:
            log.debug("couldn't put the hub's news in the chat", exc_info=True)
    try:
        SEEN_FILE.write_text(str(since))
    except OSError:
        pass


def start(post) -> None:
    """Keep in touch with the hub: `post(text)` puts what it announced in the chat."""
    if not enabled():
        return

    def loop() -> None:
        while True:
            try:
                _share()
                _poll(post)
            except Exception:
                log.debug("hub check failed", exc_info=True)
            time.sleep(POLL)

    threading.Thread(target=loop, daemon=True, name="hub").start()


def setup() -> None:
    """run.bat --hub: connect this PC to the hub with the line `python -m jarvis.hub --setup` showed on it."""
    import getpass
    print("On the hub (the Raspberry Pi) run:  ~/jarvis/.venv/bin/python -m jarvis.hub --code")
    print("and paste the line it shows here (its address and key). Type 'off' to disconnect this PC from the hub.\n")
    line = getpass.getpass("Hub line (hidden): ").strip()
    if line.lower() == "off":
        set_setting("hub_url", "")
        print("Disconnected. Page watches and reminders stay on this PC from now on. Restart Jarvis to apply.")
        return
    parts = line.split()
    urls = [p for p in parts if p.startswith("http")]
    keys = [p for p in parts if not p.startswith("http")]
    if not urls or len(keys) != 1:
        print("That doesn't look like the hub's line (one or two http://… addresses, then the key). Nothing changed.")
        return
    try:
        hub.seal(keys[0], {})
    except ValueError:
        print("The key in that line isn't right. Nothing changed.")
        return
    old_url, old_key = settings.get("hub_url", ""), secret("HUB_KEY")
    set_setting("hub_url", " ".join(urls))
    set_secret("HUB_KEY", keys[0])
    r = call("status", timeout=10)
    if not r:
        set_setting("hub_url", old_url)
        set_secret("HUB_KEY", old_key)
        print("Couldn't reach the hub with that. Is it on, on the same network, and is the service running "
              "(sudo systemctl status jarvis-hub)? Nothing changed.")
        return
    _share()
    print(f"Connected to the hub '{r.get('name')}'. From now on page watches and reminders live there, and keep "
          "going when this PC is off. Restart Jarvis to start using it.")
