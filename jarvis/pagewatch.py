"""Watching web pages: "tell me when the new drop is out", "let me know when this is back in stock".

Every few minutes Jarvis reads the page (a shop's new-arrivals or drops page, a product page, a news page) and
compares it with what it saw before. Only new things count: a product name, a link or a line of text that wasn't
there yet. A fast free AI (Nemotron, else Groq) then decides whether one of them is what you're waiting for, and
writes the announcement; with no AI set up, every word of what you're waiting for has to appear in a new line.
The first read is the baseline: nothing is announced until something changes after it.

Pages built by JavaScript (most big shops) send almost no text to a plain request, so then the page is opened in
a headless Chrome/Chromium for a moment and read from there. Product names inside the page's data (JSON) count too.

This is plain Python with no Windows parts, so it runs on the PC and on the always-on hub (hub.py, a Raspberry Pi).
Watches are saved in .brain/pagewatch.json and keep going after a restart, for 30 days unless cancelled.
"""
import hashlib
import html
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import requests

from . import quickai
from .config import ROOT

log = logging.getLogger("jarvis.pagewatch")

FILE = ROOT / ".brain" / "pagewatch.json"
TICK = 20                 # seconds between looks at which watch is due
MIN_EVERY = 2             # minutes: never read a page more often than this
DEFAULT_EVERY = 10
DEFAULT_DAYS = 30
MAX_SEEN = 6000           # remembered items per watch (oldest dropped)
FAILS_BEFORE_TELLING = 12  # in a row: then say once that the page can't be read
AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
         "Chrome/142.0.0.0 Safari/537.36")
HEADERS = {"User-Agent": AGENT, "Accept-Language": "en-US,en;q=0.9,bg;q=0.8",
           "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"}

_watches: dict[str, dict] = {}
_lock = threading.Lock()
_notifier = None          # fn(title, body, url): the PC's or the hub's way to tell you
_started = False
_loaded = False


def set_notifier(fn) -> None:
    global _notifier
    _notifier = fn


# ------------------------------------------------------------------ reading a page

class _Items(HTMLParser):
    """Visible text, one line per block, and every link's text with its address."""
    SKIP = {"script", "style", "noscript", "svg", "template", "head", "iframe"}
    BLOCK = {"p", "div", "li", "tr", "td", "th", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article", "br",
             "a", "button", "span", "dd", "dt", "figcaption", "label", "option"}

    def __init__(self, base: str):
        super().__init__(convert_charrefs=True)
        self.base, self.skip, self.buf = base, 0, []
        self.lines: list[str] = []
        self.links: list[tuple[str, str]] = []
        self._href: str | None = None
        self._link_text: list[str] = []
        self.data_scripts: list[str] = []
        self._script_kind = ""

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "script":
            kind = (a.get("type") or "").lower()
            self._script_kind = "data" if ("json" in kind or a.get("id") == "__NEXT_DATA__") else "code"
        if tag in self.SKIP:
            self.skip += 1
            return
        if tag in self.BLOCK:
            self._flush()
        if tag == "a" and a.get("href"):
            self._href, self._link_text = urljoin(self.base, a["href"]), []
        if tag == "img" and a.get("alt") and not self.skip:
            self.lines.append(a["alt"])

    def handle_endtag(self, tag):
        if tag in self.SKIP:
            self.skip = max(0, self.skip - 1)
            self._script_kind = ""
            return
        if tag == "a" and self._href:
            text = " ".join(" ".join(self._link_text).split())
            if text:
                self.links.append((text, self._href))
            self._href = None
        if tag in self.BLOCK:
            self._flush()

    def handle_data(self, data):
        if self.skip:
            if self._script_kind == "data":
                self.data_scripts.append(data)
            return
        self.buf.append(data)
        if self._href is not None:
            self._link_text.append(data)

    def _flush(self):
        text = " ".join(" ".join(self.buf).split())
        if text:
            self.lines.append(text)
        self.buf = []

    def close(self):
        super().close()
        self._flush()


_NAME = re.compile(r'"(?:name|title|productName|displayName|headline)"\s*:\s*"((?:[^"\\]|\\.){3,140})"')
_NOISE = re.compile(r"^[\W\d_]+$|^\d+\s*(?:sec|min|hour|day|week|month|year)s?\s+ago$|^(?:just now|today|yesterday)$", re.I)


def items_of(page: str, base: str) -> list[str]:
    """The page as a list of short items: text lines, links (text → address) and product names from its data."""
    p = _Items(base)
    try:
        p.feed(page)
        p.close()
    except Exception:
        log.debug("couldn't parse %s", base, exc_info=True)
    out: list[str] = []
    for line in p.lines:
        if 2 < len(line) <= 300 and not _NOISE.match(line):
            out.append(line)
    for text, href in p.links:
        if 2 < len(text) <= 200 and not _NOISE.match(text) and not href.startswith(("javascript:", "mailto:")):
            out.append(f"{text} → {href.split('#')[0]}")
    for blob in p.data_scripts:
        for m in _NAME.finditer(blob):
            try:
                name = json.loads(f'"{m.group(1)}"')
            except ValueError:
                name = m.group(1)
            name = " ".join(html.unescape(name).split())
            if 2 < len(name) <= 140 and not _NOISE.match(name):
                out.append(name)
    seen, unique = set(), []
    for x in out:
        if x not in seen:
            seen.add(x)
            unique.append(x)
    return unique


def browser() -> str | None:
    """A Chrome or Chromium to read JavaScript-built pages with, if there is one."""
    for name in ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable", "chrome"):
        found = shutil.which(name)
        if found:
            return found
    for p in (Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / "Google/Chrome/Application/chrome.exe",
              Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")) / "Google/Chrome/Application/chrome.exe",
              Path(os.environ.get("LOCALAPPDATA", "")) / "Google/Chrome/Application/chrome.exe"):
        if str(p) and p.exists():
            return str(p)
    return None


def _rendered(url: str) -> str:
    exe = browser()
    if not exe:
        return ""
    flags = 0x08000000 if os.name == "nt" else 0   # CREATE_NO_WINDOW
    try:
        r = subprocess.run([exe, "--headless=new", "--disable-gpu", "--no-first-run", "--mute-audio",
                            f"--user-agent={AGENT}", "--virtual-time-budget=8000", "--dump-dom", url],
                           capture_output=True, timeout=60, creationflags=flags)
        return r.stdout.decode("utf-8", "replace")
    except (subprocess.TimeoutExpired, OSError):
        log.debug("headless read of %s failed", url, exc_info=True)
        return ""


def read(url: str) -> list[str]:
    """What's on the page now. Raises when it can't be read at all."""
    r = requests.get(url, headers=HEADERS, timeout=25)
    r.raise_for_status()
    found = items_of(r.text, r.url)
    if len(found) < 25:   # built by JavaScript (or a bot check): read it the way a browser shows it
        page = _rendered(url)
        if page:
            more = items_of(page, url)
            if len(more) > len(found):
                found = more
    return found


def _key(item: str) -> str:
    return hashlib.sha1(" ".join(item.lower().split()).encode()).hexdigest()[:14]


# ------------------------------------------------------------------ deciding

PROMPT = """You watch a web page for someone. They are waiting for: {what}
Page: {url}
These items just appeared on it (new since the last look; "text → link" is a link):
{items}

Is any of them what they're waiting for? Ignore things that only look new: times, counters, prices of other
products, cookie banners, ads, "x people viewing". If nothing matches, answer exactly NONE.
If something matches, answer with ONE short line to announce it (in the language they wrote "waiting for" in),
then on a second line the best link for it from the items, or nothing if there is none."""


def judge(what: str, url: str, new: list[str]) -> tuple[str, str] | None:
    """(announcement, link) when one of the new items is what's being waited for, else None."""
    shown = new[:80]
    answer = quickai.ask(PROMPT.format(what=what, url=url, items="\n".join(f"- {x[:220]}" for x in shown)),
                         max_tokens=400)
    if answer is not None:
        lines = [x.strip(" -*`\"") for x in answer.strip().splitlines() if x.strip()]
        if not lines or lines[0].upper().startswith("NONE"):
            return None
        link = next((m.group(0) for x in lines[1:] for m in [re.search(r"https?://\S+", x)] if m), "")
        return lines[0][:300], link.rstrip(").,")
    # no AI: every word of what they wait for has to be in one new item
    words = [w for w in re.findall(r"\w+", what.lower()) if len(w) > 2 and w not in ("new", "the", "and", "anything")]
    for x in new:
        low = x.lower()
        if words and all(w in low for w in words):
            link = x.split(" → ", 1)[1] if " → " in x else ""
            return f"New on {_site(url)}: {x.split(' → ')[0][:200]}", link
    if not words:   # "anything new"
        return f"New on {_site(url)}: {new[0].split(' → ')[0][:200]}", ""
    return None


def _site(url: str) -> str:
    return urlsplit(url).netloc.removeprefix("www.") or url


# ------------------------------------------------------------------ the watches

def _save() -> None:
    with _lock:
        data = list(_watches.values())
    try:
        FILE.parent.mkdir(exist_ok=True)
        tmp = FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        tmp.replace(FILE)
    except OSError:
        log.warning("Couldn't save the page watches", exc_info=True)


def load() -> None:
    global _loaded
    if _loaded:
        return
    _loaded = True
    try:
        data = json.loads(FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = []
    with _lock:
        for w in data:
            _watches[w["id"]] = w
    if data:
        log.info("Watching %d page(s).", len(data))
        _ensure_loop()


def _ensure_loop() -> None:
    global _started
    if not _started:
        _started = True
        threading.Thread(target=_loop, daemon=True, name="pagewatch").start()


def add(url: str, what: str = "", every_minutes: float = 0, once: bool = False, days: float = 0) -> str:
    url = (url or "").strip()
    if not re.match(r"https?://", url):
        if re.match(r"[\w-]+(\.[\w-]+)+(/|$)", url):
            url = "https://" + url
        else:
            return "I need the page's address (a link) to watch it."
    load()
    every = max(MIN_EVERY, min(1440.0, float(every_minutes or DEFAULT_EVERY)))
    what = (what or "anything new").strip()
    wid = "p" + hashlib.sha1(f"{url}{what}{time.time()}".encode()).hexdigest()[:6]
    w = {"id": wid, "url": url, "what": what, "every": every, "once": bool(once), "since": time.time(),
         "until": time.time() + float(days or DEFAULT_DAYS) * 86400, "next": 0, "seen": [], "fails": 0,
         "told_fail": False, "hits": 0, "checked": 0}
    try:   # the baseline, now: so the first look after this already finds what's new
        items = read(url)
        w["seen"] = [_key(x) for x in items][-MAX_SEEN:]
        w["checked"], w["next"] = time.time(), time.time() + every * 60
        got = f" I can see {len(items)} things on it now; I'll tell you when something new matches."
    except Exception as e:
        log.info("First read of %s failed: %s", url, e)
        got = " I couldn't read it just now, so I'll keep trying."
    with _lock:
        _watches[wid] = w
    _save()
    _ensure_loop()
    how = "the first time" if once else "every time"
    return (f"Okay, I'm watching {_site(url)} every {every:g} minutes for {what}, and I'll tell you {how} it "
            f"shows up.{got}")


def check(w: dict) -> tuple[str, str] | None:
    """Read one watch's page now. Returns (announcement, link) when there's news; updates the watch."""
    items = read(w["url"])
    seen = set(w["seen"])
    new = [x for x in items if _key(x) not in seen]
    w["seen"] = (w["seen"] + [_key(x) for x in new])[-MAX_SEEN:]
    w["checked"] = time.time()
    if not new or not seen:   # nothing new, or this was the first read (the baseline)
        return None
    log.info("%d new item(s) on %s", len(new), w["url"])
    return judge(w["what"], w["url"], new)


def _loop() -> None:
    while True:
        time.sleep(TICK)
        now = time.time()
        with _lock:
            due = [w for w in _watches.values() if w["next"] <= now]
            ended = [wid for wid, w in _watches.items() if w["until"] < now]
            for wid in ended:
                _watches.pop(wid, None)
        if ended:
            _save()
        for w in due:
            w["next"] = time.time() + w["every"] * 60
            try:
                hit = check(w)
                w["fails"], w["told_fail"] = 0, False
            except Exception as e:
                hit = None
                w["fails"] += 1
                log.info("Couldn't read %s (%s), %d in a row", w["url"], e, w["fails"])
                if w["fails"] >= FAILS_BEFORE_TELLING and not w["told_fail"]:
                    w["told_fail"] = True
                    _tell("⚠️ Can't read " + _site(w["url"]),
                          f"I've been unable to read it for a while ({e}). I'll keep trying; say 'stop watching "
                          f"{_site(w['url'])}' to stop.", w["url"])
            if hit:
                w["hits"] += 1
                text, link = hit
                _tell("🛍️ " + _site(w["url"]), text, link or w["url"])
                if w["once"]:
                    with _lock:
                        _watches.pop(w["id"], None)
            _save()


def _tell(title: str, body: str, url: str) -> None:
    log.info("Page watch: %s: %s", title, body)
    try:
        from . import activity
        activity.record(f"{title}: {body}", kind="watch", reply="Sent you a notification.")
    except Exception:
        log.debug("couldn't record the page watch", exc_info=True)
    if _notifier:
        try:
            _notifier(title, body, url)
        except Exception:
            log.exception("Couldn't deliver a page watch")
    else:
        log.warning("A page watch fired with no way to tell you: %s", body)


def cancel(which: str = "all") -> str:
    """Stop one watch (its id, or part of its address or of what it waits for) or all of them."""
    load()
    which = (which or "all").strip().lower()
    with _lock:
        if which in ("all", "*", ""):
            gone = list(_watches)
        else:
            gone = [wid for wid, w in _watches.items()
                    if wid == which or which in w["url"].lower() or which in w["what"].lower()]
        for wid in gone:
            _watches.pop(wid, None)
    _save()
    if not gone:
        return "I'm not watching a page like that."
    return f"Stopped watching {len(gone)} page{'s' if len(gone) != 1 else ''}."


def listing() -> str:
    load()
    with _lock:
        ws = list(_watches.values())
    if not ws:
        return "No pages are being watched."
    lines = []
    for w in ws:
        ago = int((time.time() - w["checked"]) / 60) if w.get("checked") else None
        last = f"last looked {ago} min ago" if ago is not None else "not read yet"
        lines.append(f"- [{w['id']}] {_site(w['url'])}: {w['what']} (every {w['every']:g} min, {last}; "
                     f"{w['hits']} found so far)")
    return "Pages I'm watching:\n" + "\n".join(lines)


def count() -> int:
    load()
    return len(_watches)
