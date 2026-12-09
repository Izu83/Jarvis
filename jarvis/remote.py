"""Phone channel: an end-to-end encrypted WebSocket straight from the phone to this PC.

Jarvis runs a small WebSocket server on 127.0.0.1 and exposes it through a Cloudflare quick tunnel (tunnel.py).
Every message, both ways, is AES-256-GCM encrypted with a key only the phone and this PC know, so the tunnel only
sees ciphertext. The tunnel's address changes when it restarts, so we announce it (encrypted) on an ntfy.sh topic;
that's the only thing the relay carries now, a handful of messages a day instead of thousands.
"""
import os
import asyncio
import base64
import collections
import json
import re
import logging
import mimetypes
import secrets
import threading
import time
from urllib.parse import quote

import requests
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

from . import (activity, approval, away, camera, faceid, inbox, media, modes, nap, outbox, pc, proactive, push, screens,
               siri, stopping, sysinfo, tools, watchers)
from .config import ROOT, secret, set_secret, set_setting, settings
from .tunnel import Tunnel, last_url

log = logging.getLogger("jarvis.remote")

CMD_AAD = b"jarvis-cmd"
REPLY_AAD = b"jarvis-reply"
FRAME_AAD = b"jarvis-frame"   # live-screen pictures: binary WebSocket messages (no base64, ~45% smaller)
WATCH_INTERVAL = 3          # seconds between live stats while the System page is open
ANNOUNCE_EVERY = 4 * 3600   # re-announce the address before the relay forgets it (12 h)
MAX_AGE_MS = 120_000
PHOTO_MAX = 120_000   # your profile photo, as a data URL: the app shrinks it to about 30 KB


def b64e(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _pcm(b64: str) -> bytes:
    """A voice recording from the phone (url-safe base64, no padding)."""
    b64 = b64 or ""
    return base64.urlsafe_b64decode(b64 + "=" * (-len(b64) % 4))


def b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _short_label(number: int) -> str:
    """'right vertical monitor' -> 'Right', for captions on the phone."""
    name = settings["monitor_names"].get(str(number), "").lower()
    for word, label in (("left", "Left"), ("right", "Right"), ("main", "Main"), ("middle", "Main"), ("vertical", "Vertical")):
        if word in name:
            return label
    return f"Monitor {number}"


def ensure_keys() -> tuple[str, bytes]:
    topic, key = secret("JARVIS_TOPIC"), secret("JARVIS_KEY")
    if not topic or not key:
        topic, key = "jarvis-" + secrets.token_hex(12), b64e(secrets.token_bytes(32))
        set_secret("JARVIS_TOPIC", topic)
        set_secret("JARVIS_KEY", key)
    return topic, b64d(key)


def pairing_link() -> str:
    topic, key = ensure_keys()
    base = settings["phone_page_url"] or "https://<your-github-name>.github.io/jarvis/"
    link = f"{base}#t={topic}&k={b64e(key)}&s={settings['ntfy_server']}"
    # which computer this is, so a phone paired with several (your PC and your laptop) can tell them apart
    link += f"&n={quote(pc.device_name())}&d={pc.kind()}"
    url = last_url()   # lets the phone connect right away, even before it hears an announcement
    return link + (f"&u={url}" if url else "")


# the model picker's ticks (Settings and the model menu) and what the log calls them
MODEL_TICKS = {"use_claude": "Claude", "use_gemini": "Gemini", "use_openrouter": "The free models",
               "use_chatgpt": "ChatGPT", "use_grok": "Grok", "use_perplexity": "Perplexity",
               "use_deepseek": "DeepSeek", "use_nvidia": "NVIDIA", "use_groq": "Groq", "use_nemotron": "Nemotron",
               "use_hermes": "Hermes", "use_qwen": "Qwen3"}


class PhoneChannel:
    def __init__(self, on_command):
        self.on_command = on_command
        self._parts = {}   # Voice mode: what the phone has recorded so far, per recording, for the live words
        self.on_stop = lambda target="": None   # the stop button (set by __main__)
        self.topic, key = ensure_keys()
        self.aes = AESGCM(key)
        self.server = settings["ntfy_server"].rstrip("/")
        self.port = int(settings.get("phone_port", 8787))
        self.seen = collections.deque(maxlen=500)
        self.clients: set = set()
        self.desktops: set = set()   # the desktop app's connections (also in clients)
        self.phone_seen = 0.0         # when a phone was last connected (the desktop app shows it)
        # what each remote connection says it is ({"name": "iPhone", "kind": "phone"}, or your laptop's Jarvis app),
        # so the desktop app can say "Laptop connected" instead of calling everything a phone; and the last one to leave
        self.client_info: dict = {}
        self.last_client: dict | None = None
        self.loop: asyncio.AbstractEventLoop | None = None
        self.tunnel = Tunnel(self.port, self._announce)
        self.watch_until = 0.0
        self._watching = False
        self.asks: dict[str, dict] = {}   # permission prompts waiting for an answer
        self.uploads: dict[str, dict] = {}   # files arriving from the phone in pieces
        self.last_chat: str | None = None   # the chat of the latest phone command (files sent go there)
        self._soon: dict[str, threading.Timer] = {}   # coalesced state / activity updates
        self._soon_lock = threading.Lock()
        activity.set_on_change(lambda: self.soon("activity", 0.3, self.send_activity))
        watchers.set_on_change(lambda: self.soon("activity", 0.3, self.send_activity))
        stopping.on_stop(self._drop_asks)
        away.set_handler(self._away_alert)
        away.set_on_change(lambda: self.soon("state", 0.2, self.send_state))   # the phone's away-mode chip
        nap.set_on_change(lambda: self.soon("state", 0.2, self.send_state))    # …and its napping chip
        self._frame_lock = threading.Lock()   # one live-screen picture at a time (the old, one-at-a-time way)
        from .live import LiveStream
        self.live = LiveStream(self._publish_frame, _short_label)

    def _drop_asks(self) -> None:
        """Stop pressed: any permission prompt still waiting is answered No and taken off the phone."""
        for ask_id, entry in list(self.asks.items()):
            entry["ok"] = False
            entry["event"].set()
            self._publish({"kind": "ask_done", "id": ask_id})

    # ------------------------------------------------------------ crypto

    def _decrypt(self, message: str) -> dict | None:
        try:
            raw = b64d(message.strip())
            data = json.loads(self.aes.decrypt(raw[:12], raw[12:], CMD_AAD))
        except (InvalidTag, ValueError, json.JSONDecodeError):
            log.warning("Ignored a message that wasn't encrypted with our key.")
            return None
        if abs(time.time() * 1000 - data.get("ts", 0)) > MAX_AGE_MS:
            log.warning("Ignored a stale phone message (is the phone's clock right?).")
            return None
        if data.get("id") in self.seen:
            # The phone re-sends a command when it hears nothing back (its socket had silently died). Don't run it
            # twice; just tell it where that command is, so it doesn't sit there looking like nothing happened.
            if data.get("text"):
                return {"type": "_resent", "id": data.get("id")}
            return None
        self.seen.append(data.get("id"))
        return data

    def _seal(self, payload: dict) -> str:
        payload["ts"] = int(time.time() * 1000)
        iv = secrets.token_bytes(12)
        return b64e(iv + self.aes.encrypt(iv, json.dumps(payload).encode(), REPLY_AAD))

    # ------------------------------------------------------------ sending

    def _publish(self, payload: dict) -> None:
        """Send to every connected phone. Safe to call from any thread."""
        if not self.clients or not self.loop:
            return
        text = self._seal(payload)
        for ws in list(self.clients):
            asyncio.run_coroutine_threadsafe(self._send(ws, text), self.loop)

    def _publish_frame(self, header: dict, jpeg: bytes | None) -> None:
        """A live-screen picture, sealed as one binary message: 2-byte header length, header JSON, then the JPEG."""
        if not self.clients or not self.loop:
            return
        head = json.dumps(header).encode()
        iv = secrets.token_bytes(12)
        data = iv + self.aes.encrypt(iv, len(head).to_bytes(2, "big") + head + (jpeg or b""), FRAME_AAD)
        for ws in list(self.clients):
            asyncio.run_coroutine_threadsafe(self._send(ws, data), self.loop)

    async def _send(self, ws, text: str | bytes) -> None:
        try:
            await ws.send(text)
        except ConnectionClosed:
            self.clients.discard(ws)

    def _announce(self, url: str) -> None:
        """Tell the phone where to connect (encrypted, kept by the relay for 12 h)."""
        body = self._seal({"kind": "hello", "id": "hello", "url": url})
        try:
            r = requests.post(f"{self.server}/{self.topic}-r", data=body, timeout=10)
            if r.status_code == 429:
                log.warning("Couldn't post the address to the relay (its free daily limit is used up). A phone that "
                            "already knows this address connects fine; otherwise paste the link from `run.bat --pair`.")
            elif r.status_code != 200:
                log.warning("Couldn't tell the phone the new address (relay answered %s). To connect now, run "
                            "`run.bat --pair` and scan the QR code.", r.status_code)
            else:
                log.info("Told your phone the new address.")
            # the Siri Shortcut can't decrypt, so it reads the address from a topic of its own; the address alone
            # is no use without the Siri key
            requests.post(f"{self.server}/{self.topic}-s", data=url.rstrip("/") + siri.PATH, timeout=10)
        except requests.RequestException as e:
            log.warning("Couldn't announce the address to the relay: %s", e)

    def _re_announce(self) -> None:
        while True:
            time.sleep(ANNOUNCE_EVERY)
            if self.tunnel.url:
                self._announce(self.tunnel.url)

    def reply(self, msg_id: str, text: str, done: bool = True, kind: str = "reply", thinking: str = "",
              step_kind: str = "", steps: list | None = None) -> None:
        payload = {"kind": kind, "id": msg_id, "text": text, "done": done}
        if thinking:
            payload["thinking"] = thinking[:6000]
        if step_kind:
            payload["step_kind"] = step_kind   # a real step (shown as a pill), not just a status like "On it"
        if steps is not None:
            payload["steps"] = steps[-40:]
        self._publish(payload)
        if done:
            # Never on the caller's thread: this runs on the command worker, and a slow or failing status read
            # must not hold up (or kill) the next command.
            self.soon("state", 0.2, self.send_state)

    def soon(self, key: str, delay: float, fn) -> None:
        """Run fn once after `delay`, on its own thread, folding repeated requests into one."""
        with self._soon_lock:
            if key in self._soon:
                return

            def run():
                with self._soon_lock:
                    self._soon.pop(key, None)
                try:
                    fn()
                except Exception:
                    log.exception("Couldn't send %s to the phone", key)

            t = threading.Timer(delay, run)
            t.daemon = True
            self._soon[key] = t
            t.start()

    def send_activity(self) -> None:
        """What Jarvis is doing / has done, and the reminders it's holding (cheap: no PC stats)."""
        self._publish({"kind": "activity", "id": "activity", "activity": activity.summary(),
                       "watches": watchers.items() + proactive.items()})

    def send_state(self) -> None:
        """Modes (shown as buttons) and live PC status (the phone's Control Center)."""
        try:
            status = pc.status(on_ready=self.send_state)   # once the busiest app and the music are in, again with them
        except Exception:
            log.exception("Couldn't read PC status")
            status = None
        from . import usage
        try:
            from .hermes import local_status
            local = local_status()
        except Exception:
            log.exception("Couldn't check the local models")
            local = []
        from . import briefing
        try:
            where = briefing.where_now()   # the clock on the phone: where this PC is and its local time
        except Exception:
            log.debug("Couldn't say where the PC is", exc_info=True)
            where = None
        from .brain import RUNNING
        self._publish({"kind": "state", "id": "state", "where": where, "modes": modes.overview(), "pc": status, "local": local,
                       "use_claude": settings["use_claude"],
                       # the model picker
                       "claude_model": settings["claude_code_model"], "effort": settings["claude_code_effort"],
                       "use_hermes": bool(settings.get("use_hermes", True)), "use_qwen": bool(settings.get("use_qwen", True)),
                       "models": self._models_state(),
                       "model_id": RUNNING["model"],
                       # the desktop app's "is the phone connected?" card
                       "devices": {"phones": len(self.clients) - len(self.desktops), "desktops": len(self.desktops),
                                   "phone_seen": self.phone_seen, "tunnel": bool(last_url()),
                                   "others": [self.client_info.get(ws, {"name": "A phone", "kind": "phone"})
                                              for ws in list(self.clients) if ws not in self.desktops],
                                   "last": self.last_client},
                       "local_first": bool(settings.get("local_first", False)),
                       "hotkey_enabled": settings["hotkey_enabled"], "hotkey": settings["hotkey"],
                       "listening": bool(settings.get("listening", True)) and bool(settings["voice_enabled"]),
                       "name_alone": settings.get("wake_name_alone") is True,
                       "voice_language": settings.get("voice_language", "en"), "voice": settings["edge_voice"],
                       # your name and photo, so every phone and the desktop app show the same (None = never set)
                       "me": {"name": settings.get("user_name"), "photo": settings.get("user_photo")},
                       # this computer's network card, so the phone can have your other computer wake it (wake.py)
                       "wake": self._wake_info(),
                       "away": away.is_on(), "away_since": away.since(), "faceid": faceid.enabled(),
                       "ask_permission": bool(settings.get("ask_permission", True)),
                       "nap": nap.is_on(), "nap_since": nap.since(),
                       "brain": settings["brain"], "usage": usage.summary(),
                       "vapid": push.public_key(), "notify": push.have_subs(),
                       "activity": activity.summary(), "watches": watchers.items() + proactive.items()})

    @staticmethod
    def _wake_info() -> dict | None:
        from . import wake
        try:
            return wake.info()
        except Exception:
            log.debug("Couldn't read the network card", exc_info=True)
            return None

    @staticmethod
    def _models_state() -> dict:
        """The model picker: what's ticked, what's set up, and this month's spend on the pay-per-use ones."""
        from . import cloud, usage
        return {"use_gemini": bool(settings.get("use_gemini", True)), "gemini_key": cloud.has_key("gemini"),
                "use_openrouter": bool(settings.get("use_openrouter", True)), "openrouter_key": cloud.has_key("openrouter"),
                "openrouter_now": cloud.current_free_model(),
                "use_chatgpt": bool(settings.get("use_chatgpt")), "chatgpt_key": cloud.has_key("chatgpt"),
                "use_grok": bool(settings.get("use_grok")), "grok_key": cloud.has_key("grok"),
                "use_perplexity": bool(settings.get("use_perplexity")), "perplexity_key": cloud.has_key("perplexity"),
                "use_deepseek": bool(settings.get("use_deepseek")), "deepseek_key": cloud.has_key("deepseek"),
                "use_nvidia": bool(settings.get("use_nvidia", True)), "nvidia_key": cloud.has_key("nvidia"),
                "use_groq": bool(settings.get("use_groq", True)), "groq_key": cloud.has_key("groq"),
                "use_nemotron": bool(settings.get("use_nemotron", True)), "nemotron_key": cloud.has_key("nemotron"),
                "gemini_model": settings.get("gemini_model") or "",
                "spend": round(usage.month_spend(), 2), "budget": float(settings.get("paid_budget", 5.0))}

    @staticmethod
    def _model_info(who: str) -> dict:
        """One AI's details page: requests and tokens (today, this week, month, all time, the last 14 days), what it
        allows and what's left when the provider says, its models and which are resting, and its last answer."""
        from . import cloud, usage
        from .brain import EFFORTS, MODELS, RUNNING
        if who == "claude":
            out = {"provider": "claude", "name": "Claude", "free": True, "key": True, "on": bool(settings["use_claude"]),
                   "pinned": settings.get("claude_code_model") or "", "running": RUNNING.get("model") or "",
                   "models": [{"id": m, "name": m.capitalize(), "resting": 0, "ladder": True} for m in MODELS],
                   "effort": settings.get("claude_code_effort"), "efforts": list(EFFORTS),
                   "plan_limit": RUNNING.get("limit") or {},
                   "limits": "Your Claude plan: a limit every 5 hours and one for the week. Jarvis sees where it "
                             "stands only after Claude has answered at least once since Jarvis started."}
        elif who in ("hermes", "qwen"):
            out = {"provider": who, "name": "Hermes" if who == "hermes" else "Qwen3", "free": True, "key": True,
                   "on": bool(settings.get("use_" + who, True)), "models": [], "local": True,
                   "limits": "Free and private: it runs on your PC's graphics card, so there's no limit, only speed. "
                             "The counts are for both local models together."}
            who = "local"
        elif who in cloud.PROVIDERS:
            out = cloud.info(who)
        else:
            return {}
        out["stats"] = usage.stats(who)
        return out

    def send_memory(self) -> None:
        """What Jarvis remembers, for Settings > Memory on the phone."""
        from . import memory
        self._publish({"kind": "memory", "id": "memory", "about": memory.about(),
                       "facts": [f["text"] for f in memory.facts()][::-1],   # newest first
                       "humour": settings.get("humour", "light"), "span": settings.get("memory_span", "normal"),
                       "proactive": proactive.level(), "briefing": self._briefing_state()})

    @staticmethod
    def _briefing_state() -> dict:
        from . import briefing
        where = briefing._cache().get("place") or {}
        return {"on": bool(settings.get("briefing", True)), "time": settings.get("morning_time", "08:30"),
                "speak": bool(settings.get("briefing_speak")), "city": settings.get("weather_city", ""),
                "place": where.get("name", ""), "calendar": len(briefing.calendars()),
                "recap": bool(settings.get("recap", True)), "recap_time": settings.get("recap_time", "21:30")}

    def _set_briefing(self, b: dict) -> None:
        """Settings › Morning briefing on the phone."""
        from . import briefing
        if isinstance(b.get("on"), bool):
            set_setting("briefing", b["on"])
        if isinstance(b.get("speak"), bool):
            set_setting("briefing_speak", b["speak"])
        for key, setting in (("time", "morning_time"), ("recap_time", "recap_time")):
            if isinstance(b.get(key), str) and re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", b[key]):
                set_setting(setting, b[key])
        if isinstance(b.get("recap"), bool):
            set_setting("recap", b["recap"])
        if isinstance(b.get("city"), str):
            set_setting("weather_city", b["city"].strip()[:60])
            briefing.place()   # look it up now, so the phone can show what it found
        if isinstance(b.get("calendar"), str):   # a link adds that calendar; "" removes them all
            if b["calendar"].strip():
                if not briefing.add_calendar(b["calendar"]):
                    return
            else:
                briefing.remove_calendars()
        log.info("Morning briefing settings changed from the phone.")

    def _later(self, seconds: float, fn, *args) -> None:
        threading.Timer(seconds, fn, args).start()

    def send_screens(self, msg_id: str) -> None:
        """One picture of all monitors, straight to the phone; Claude never sees it."""
        try:
            jpeg, layout = screens.capture_desktop()
        except Exception as e:
            log.exception("Screenshot failed")
            self.reply(msg_id, f"I couldn't take a screenshot: {e}")
            return
        for m in layout:
            m["label"] = _short_label(m["monitor"])
        self._publish({"kind": "image", "id": msg_id, "monitors": layout, "data": base64.b64encode(jpeg).decode()})

    def send_camera(self, msg_id: str) -> None:
        """One webcam photo straight to the phone; Claude never sees it, so it costs no tokens."""
        try:
            jpeg = camera.capture()
        except Exception as e:
            log.warning("Camera capture failed: %s", e)
            if isinstance(e, camera.NoCamera):
                camera.tell_when_back(lambda: self.message("Your webcam is connected again, so /camera works now."))
                e = f"{e}. I'll tell you when it's back"
            self.reply(msg_id, f"I couldn't take a photo: {e}.")
            return
        self._publish({"kind": "image", "id": msg_id, "monitors": [], "title": "Camera",
                       "data": base64.b64encode(jpeg).decode()})

    def _away_alert(self) -> None:
        """Away mode saw a real hand on the mouse or keyboard: tell the phone, with a webcam photo if there is one."""
        self.message("🚨 Someone is using your PC right now (away mode is on). Type /lock to lock it, or /away "
                     "when it's you.")
        try:
            jpeg = camera.capture()
        except Exception as e:
            self.message(f"I couldn't take a webcam photo of them: {e}.", notify=False)
            return
        folder = ROOT / ".brain" / "away"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / time.strftime("away-%Y%m%d-%H%M%S.jpg")
        path.write_bytes(jpeg)
        self.send_file({"path": str(path), "name": path.name, "size": len(jpeg), "mime": "image/jpeg"})

    def send_frame(self, msg_id: str, monitor) -> None:
        """One picture of a monitor for the live screen. Skipped if the last one is still being made."""
        if not self._frame_lock.acquire(blocking=False):
            return
        try:
            jpeg, info = screens.capture_monitor(int(monitor) if monitor else None)
            mons = [{"monitor": n, "label": _short_label(n)} for n in info.pop("all")]
            self._publish({"kind": "frame", "id": msg_id, **info, "monitors": mons,
                           "data": base64.b64encode(jpeg).decode()})
        except Exception as e:
            log.warning("Live screen picture failed: %s", e)
        finally:
            self._frame_lock.release()

    def live_input(self, d: dict) -> None:
        """A tap, scroll or typing from the live screen on the phone, done on the PC."""
        from . import ui
        from . import windows as win
        away.note_own_input()
        act = d.get("act", "")
        try:
            b = win.get_monitor(int(d.get("monitor") or 0)).bounds
            x = round(b.x + min(1.0, max(0.0, float(d.get("x", .5)))) * (b.w - 1))
            y = round(b.y + min(1.0, max(0.0, float(d.get("y", .5)))) * (b.h - 1))
            if act in ("click", "right", "double"):
                ui.mouse_click(x, y, "right" if act == "right" else "left", act == "double")
            elif act == "scroll":
                ui.mouse_scroll(max(-15, min(15, int(d.get("amount", 0)))), x, y)
            elif act == "type":
                ui.type_text(str(d.get("text", ""))[:2000])
            elif act == "key":
                ui.press_keys(str(d.get("keys", ""))[:40])
        except Exception as e:
            log.warning("Live screen %s failed: %s", act, e)

    def pc_voice(self, state: str, text: str = "") -> None:
        """What the PC's own voice is doing ("Hey Jarvis" on the PC): the apps' orb in Voice mode follows it."""
        if self.clients:
            self._publish({"kind": "pcvoice", "id": "pcvoice", "state": state, "text": text[:200]})

    def send_voice(self, req: str, text: str, voice: str | None = None) -> None:
        """Speak text with the PC pop-up's neural voice and send the MP3 to the phone (no tokens). voice: try
        another of speak.VOICES (Settings › Jarvis's voice plays a sample)."""
        from . import speak
        audio = speak.synth(text[:4000], voice) if text.strip() else None
        self._publish({"kind": "tts", "id": "tts", "req": req,
                       **({"data": base64.b64encode(audio).decode()} if audio else {"error": True})})

    def send_words(self, req: str, pcm_b64: str, keep_wake: bool = False) -> None:
        """Voice mode: what the phone recorded, as words (Whisper on this PC, no tokens)."""
        from . import voice
        getattr(self, "_parts", {}).pop(req, None)   # the live words for this one are done
        try:
            text, lang = voice.transcribe_phone(_pcm(pcm_b64), keep_wake)
            self._publish({"kind": "stt", "id": "stt", "req": req, "text": text, "lang": lang})
        except Exception as e:
            log.warning("Couldn't transcribe the phone's recording: %s", e)
            self._publish({"kind": "stt", "id": "stt", "req": req, "error": True})

    def words_so_far(self, req: str, pcm_b64: str) -> None:
        """Voice mode: another piece of what you're saying. The words so far go back to the phone while you talk
        (a quick, rough pass; one at a time per recording, so a slow pass never queues up behind itself)."""
        from . import voice
        now = time.time()
        for k in [k for k, v in self._parts.items() if now - v["ts"] > 60]:
            self._parts.pop(k, None)
        part = self._parts.setdefault(req, {"pcm": bytearray(), "busy": False, "ts": now})
        part["pcm"] += _pcm(pcm_b64)
        part["ts"] = now
        if part["busy"]:
            return
        part["busy"] = True

        def run():
            try:
                text = voice.quick_phone(bytes(part["pcm"]))
                if text and req in self._parts:
                    self._publish({"kind": "stt_partial", "id": "stt", "req": req, "text": text})
            except Exception as e:
                log.debug("Live words failed: %s", e)
            finally:
                part["busy"] = False
        threading.Thread(target=run, daemon=True, name="phone-stt-live").start()

    def send_art(self, art_id: str) -> None:
        jpeg = media.art(art_id)
        if jpeg:
            self._publish({"kind": "art", "id": "art", "art": art_id, "data": base64.b64encode(jpeg).decode()})

    def push(self, payload: dict) -> None:
        """Send a payload straight to the phone (used by tools via the approval bridge, e.g. file downloads)."""
        if payload.get("kind") == "file" and payload.get("path"):
            self.send_file(payload)
            return
        self._publish(payload)

    def send_file(self, payload: dict) -> None:
        """A file for the phone goes through the outbox: it's kept until the phone confirms it, so it still arrives
        if the app is closed right now (it's delivered the moment the app connects, with a notification first)."""
        item = outbox.add(payload["path"], payload.get("name", ""), payload.get("size", 0),
                          payload.get("mime", ""), self.last_chat)
        if self.clients:
            self.deliver_files()
        if not self.clients and push.have_subs():
            what = ("A video" if item["mime"].startswith("video/") else
                    "A picture" if item["mime"].startswith("image/") else "A file")
            push.send_async("Jarvis", f"{what} is ready for you: {item['name']}. Open Jarvis to get it.",
                            "file-" + item["fid"], "./")

    def message(self, text: str, chat: str | None = None, reply_to: str = "", notify: bool = True) -> None:
        """A message from Jarvis that isn't the answer to a command: an extra one during a task (reply_to = that
        command), or one he sends on his own. Kept until the phone confirms it, like files. If the phone doesn't
        confirm it soon (the app is closed, or its connection is asleep), it also comes as a notification."""
        text = (text or "").strip()
        if not text:
            return
        item = inbox.add(text, chat or self.last_chat, reply_to)
        self.deliver_messages()
        if notify and push.have_subs():
            self._later(0 if not self.clients else 12, self._push_if_unread, item["mid"], text)

    def _push_if_unread(self, mid: str, text: str) -> None:
        if any(i["mid"] == mid for i in inbox.due(force=True)):
            push.send("Jarvis", text[:160], "msg-" + mid, "./")

    def deliver_messages(self, force: bool = False) -> None:
        """Send every message the phone hasn't confirmed yet."""
        if not self.clients:
            return
        for item in inbox.due(force):
            inbox.mark_sent(item["mid"])
            self._publish(inbox.payload(item))

    def deliver_files(self, force: bool = False) -> None:
        """Send every file the phone hasn't confirmed yet (each read fresh from disk)."""
        if not self.clients:
            return
        for item in outbox.due(force):
            body = outbox.payload(item)
            if body:
                log.info("Sending %s to the phone.", item["name"])
                outbox.mark_sent(item["fid"])
                self._publish(body)

    def ask(self, title: str, detail: str, confirm: str) -> bool:
        """Show an Allow / Don't Allow prompt on the phone and wait for the answer (no answer = no)."""
        ask_id = secrets.token_hex(6)
        payload = {"kind": "ask", "id": ask_id, "title": title, "detail": detail, "confirm": confirm}
        if faceid.enabled():   # "Allow" must come back signed by your face (checked in _answer)
            payload.update(faceid=True, challenge=faceid.challenge(), keys=faceid.ids())
        entry = {"event": threading.Event(), "ok": False, "payload": payload}
        self.asks[ask_id] = entry
        self._publish(dict(payload))
        answered = entry["event"].wait(approval.TIMEOUT)
        self.asks.pop(ask_id, None)
        if not answered:
            self._publish({"kind": "ask_done", "id": ask_id})   # take the stale prompt off the screen
        return entry["ok"]

    def _clean_scan(self, msg_id: str, drive: str) -> None:
        """Scan a disk for /cleandisk. The paths stay here; the phone gets ids, labels, sizes and reasons."""
        from . import cleandisk
        progress = lambda t: self._publish({"kind": "clean_progress", "id": msg_id, "text": t})
        items = cleandisk.scan(drive, progress)
        scan_id = secrets.token_hex(6)
        self._clean = {"scan": scan_id, "items": {i["id"]: i for i in items}, "drive": drive, "ts": time.time(),
                       "challenge": faceid.challenge() if faceid.enabled() else ""}
        shown = [{k: i.get(k) for k in ("id", "label", "verdict", "why", "size", "partial", "blocked")} for i in items]
        self._publish({"kind": "clean_result", "id": msg_id, "scan": scan_id, "drive": drive, "items": shown,
                       "admin": cleandisk.ADMIN, "faceid": bool(self._clean["challenge"]),
                       "challenge": self._clean["challenge"], "keys": faceid.ids()})

    def _clean_run(self, msg_id: str, data: dict) -> None:
        """Clean what was ticked, from the latest scan only. Deleting: with Face ID on, it needs your face."""
        from . import cleandisk
        from .files import fmt_size
        scan = getattr(self, "_clean", None)
        if not scan or data.get("scan") != scan["scan"] or time.time() - scan["ts"] > 1800:
            self.reply(msg_id, "That scan is out of date. Run /cleandisk again.")
            return
        if scan["challenge"] and not self._its_you(data, scan["challenge"], "Let Jarvis clean up your disk"):
            self.reply(msg_id, "That wasn't confirmed as you, so nothing was cleaned.")
            return
        chosen = [scan["items"][i] for i in data.get("ids", []) if i in scan["items"]]
        self._clean = None   # one clean per scan
        log.info("Disk clean-up on %s: %s", scan["drive"], ", ".join(i["label"] for i in chosen) or "nothing")
        progress = lambda t: self._publish({"kind": "clean_progress", "id": msg_id, "text": t})
        out = cleandisk.clean(chosen, progress)
        free = next((d["free"] for d in sysinfo.disks() if d["name"].upper() == scan["drive"].upper()), None)
        text = f"Freed {fmt_size(out['freed'])} on {scan['drive']}."
        if out["skipped"]:
            text += f" {out['skipped']} files were in use and stayed."
        if free is not None:
            text += f" {fmt_size(free)} is free now."
        self._publish({"kind": "clean_done", "id": msg_id, "text": " ".join([text, *out["notes"]]),
                       "freed": out["freed"]})

    @staticmethod
    def _its_you(data: dict, challenge: str, reason: str) -> bool:
        """Face ID from the phone, checked against its key; from the desktop app, Windows checks it's you instead
        (your PIN, face, fingerprint or password: winverify.py)."""
        if data.get("_desktop"):
            from . import winverify
            return winverify.verify(reason)
        return faceid.verify(data.get("webauthn"), challenge)

    def _answer(self, data: dict) -> None:
        """Allow / Don't Allow from the phone. With Face ID on, an Allow needs a valid signature for this exact
        prompt; a bad one leaves the prompt open (Face ID can be tried again), it never counts as a yes."""
        ask_id = data.get("ask", "")
        entry = self.asks.get(ask_id)
        if not entry:
            return
        allow = data.get("allow") is True
        p = entry["payload"]
        if allow and p.get("faceid") and not self._its_you(data, p["challenge"], "Allow Jarvis to: " + p.get("title", "")):
            log.warning("Permission: an Allow that wasn't confirmed as you was ignored (%s).", p.get("title"))
            self._publish({"kind": "ask_retry", "id": ask_id, "text": (
                "Windows didn't confirm it's you" if data.get("_desktop") else "Face ID didn't check out")
                + ", so it isn't allowed yet. Try again."})
            return
        entry["ok"] = allow
        entry["event"].set()

    def watch(self) -> None:
        """The System page is open: stream detailed stats until it stops asking (60 s)."""
        self.watch_until = time.time() + 60
        if self._watching:
            return
        self._watching = True

        def loop():
            try:
                while time.time() < self.watch_until and self.clients:
                    started = time.time()
                    try:
                        self._publish({"kind": "sys", "id": "sys", "sys": sysinfo.snapshot()})
                    except Exception:
                        log.exception("Couldn't read system stats")
                    time.sleep(max(0.5, WATCH_INTERVAL - (time.time() - started)))
            finally:
                self._watching = False

        threading.Thread(target=loop, daemon=True, name="sys-watch").start()

    # ------------------------------------------------------------ receiving

    def _handle(self, data: dict) -> None:
        kind, msg_id = data.get("type", "cmd"), data.get("id", "")
        if kind == "_resent":
            entry = activity.by_msg(msg_id)
            if entry and entry["status"] in ("done", "error"):
                self.reply(msg_id, entry["reply"] or "Done.", steps=entry["steps"])
            else:
                last = (entry or {}).get("steps") or []
                self.reply(msg_id, last[-1]["t"] if last else "On it...", done=False,
                           step_kind=last[-1]["k"] if last else "")
        elif kind == "sync":
            if data.get("tz") and not (data.get("client") or {}).get("kind") == "computer":
                proactive.set_phone_tz(str(data["tz"]))   # where you are: the 22:00 email summary goes by your clock
            self.send_state()
            self.deliver_messages(force=True)   # anything that was waiting for the app to open
            self.deliver_files(force=True)
        elif kind == "get_upload":   # the app wants the full picture you sent earlier (it only kept a small copy)
            self._publish({"kind": "upload_file", "id": msg_id, **self._read_upload(str(data.get("path") or ""))})
        elif kind == "chats_hello":   # a phone or computer connected: the chats it's missing, and the ones we want
            from . import chatsync
            out = chatsync.hello(data.get("have"), data.get("groups_at", 0))
            self._publish({"kind": "chats", "id": msg_id, **out})
        elif kind == "chats_push":   # chats changed on one of them: keep them, and pass them on to all of them
            from . import chatsync
            out = chatsync.push(data.get("chats"), data.get("deleted"), data.get("groups"), data.get("groups_at", 0))
            self._publish({"kind": "chats", "id": msg_id, "ack": True, **out})
        elif kind == "got_file":   # the phone has saved a file: stop re-sending it
            outbox.done(data.get("fid", ""))
        elif kind == "got_msg":   # the phone has a message from Jarvis: stop re-sending it
            inbox.done(data.get("mid", ""))
        elif kind == "fetch_reply":   # the app reloaded while a command ran: send it the answer it missed
            entry = activity.by_msg(data.get("msg", ""))
            if entry and entry["status"] in ("done", "error"):
                self.reply(entry["msg_id"], entry["reply"] or "Done.", steps=entry["steps"])
        elif kind == "siri_get":   # Settings › Siri & Share: what the Shortcut needs (sent encrypted, like everything)
            self._publish({"kind": "siri", "id": "siri", "key": siri.key(),
                           "address": siri.address_url(self.server, self.topic)})
            if self.tunnel.url:   # make sure the address topic has the current address right away
                threading.Thread(target=self._announce, args=(self.tunnel.url,), daemon=True).start()
        elif kind == "stop":   # the stop button on a command that's queued or running
            log.info("Phone: stop")
            threading.Thread(target=self.on_stop, args=(data.get("target", ""),), daemon=True,
                             name="phone-stop").start()
        elif kind == "cancel_watch":
            if proactive.cancel(data.get("watch", "")) is None:   # a scheduled task, else a reminder / watch
                watchers.cancel(data.get("watch", ""))
        elif kind == "screens":
            log.info("Phone: screenshots")
            self.send_screens(msg_id)
        elif kind == "camera":
            log.info("Phone: camera photo")
            self.send_camera(msg_id)
        elif kind == "live":   # the live screen wants its next picture (an older phone page)
            self.send_frame(msg_id, data.get("monitor"))
        elif kind == "live_start":   # the live screen opened (or switched monitor): stream pictures
            self.live.start(data.get("monitor"))
        elif kind == "live_ack":
            self.live.ack(data.get("seq", 0))
        elif kind == "live_stop":
            self.live.stop()
        elif kind == "live_input":
            self.live_input(data)
            self.live.poke()
        elif kind == "away":   # /away on the phone: instant, even while a command is running
            self.reply(msg_id, away.toggle())
        elif kind == "briefing":   # /briefing on the phone: weather, calendar, email… takes a few seconds
            from . import briefing
            threading.Thread(target=lambda: self.reply(msg_id, briefing.compose()), daemon=True,
                             name="briefing").start()
        elif kind == "briefing_set":
            threading.Thread(target=lambda: (self._set_briefing(data), self.send_memory()), daemon=True,
                             name="briefing-set").start()
        elif kind == "title":   # a new chat's name, after Jarvis's first answer in it (titles.py)
            from . import titles
            user, answer = str(data.get("text") or ""), str(data.get("reply") or "")
            threading.Thread(target=lambda: self.reply(msg_id, titles.title_for(user, answer)), daemon=True,
                             name="title").start()
        elif kind == "info":   # /info in the app: the connection, Jarvis's share of the PC, listening, AIs, usage
            from . import info
            app = str(data.get("app") or "")[:40]
            threading.Thread(target=lambda: self.reply(msg_id, info.safe_text(self, app)), daemon=True,
                             name="info").start()
        elif kind == "health":   # /health on the phone
            from . import health
            self.reply(msg_id, health.check_now())
        elif kind == "watch":
            self.watch()
        elif kind == "tts":   # the phone wants a reply read aloud in Jarvis's own voice
            threading.Thread(target=self.send_voice, args=(data.get("req", ""), data.get("text", ""), data.get("voice")),
                             daemon=True, name="phone-tts").start()
        elif kind == "stt":   # Voice mode on the phone: you talked, it recorded, Whisper here writes it down
            threading.Thread(target=self.send_words, args=(data.get("req", ""), data.get("pcm", ""),
                                                           bool(data.get("keep_wake"))),
                             daemon=True, name="phone-stt").start()
        elif kind == "stt_part":   # …and while you're still talking, a piece at a time
            self.words_so_far(str(data.get("req", ""))[:40], data.get("pcm", ""))
        elif kind == "recap":   # /recap on the phone: the evening recap now
            from . import recap
            threading.Thread(target=lambda: self.reply(msg_id, recap.compose()), daemon=True, name="recap").start()
        elif kind == "answer":
            self._answer(data)
        elif kind == "faceid_add":   # Settings: Face ID for permissions, on
            err = faceid.add(data.get("cred", ""), data.get("key", ""), data.get("client", ""), data.get("label", ""))
            self.reply(msg_id, err or "Face ID is on. Risky actions now need your face before they're allowed.")
        elif kind == "faceid_off_begin":   # turning it off needs Face ID too: here's what to sign
            self._faceid_off = faceid.challenge()
            self._publish({"kind": "faceid_challenge", "id": msg_id, "challenge": self._faceid_off,
                           "keys": faceid.ids()})
        elif kind == "faceid_off":
            ch, self._faceid_off = getattr(self, "_faceid_off", ""), ""
            if ch and self._its_you(data, ch, "Turn off Face ID for Jarvis's permissions"):
                faceid.clear()
                self.reply(msg_id, "Face ID for permissions is off.")
            else:
                self.reply(msg_id, "That wasn't confirmed as you, so it's still on.")
        elif kind == "nap":   # Sleep tile › Nap, /nap: screens off, still reachable
            self.reply(msg_id, nap.turn_on())
        elif kind == "nap_off":   # the napping chip's Wake, /wake
            self.reply(msg_id, nap.turn_off())
        elif kind == "away_off":   # the away-mode chip
            self.reply(msg_id, away.turn_off())
        elif kind == "clean_disks":   # /cleandisk: which disk?
            self._publish({"kind": "clean_disks", "id": msg_id, "disks": sysinfo.disks()})
        elif kind == "clean_scan":
            self._clean_scan(msg_id, str(data.get("drive", "C:")))
        elif kind == "clean_run":
            self._clean_run(msg_id, data)
        elif kind == "clean_open":   # the admin-only part: Windows' own Disk Cleanup, on the PC
            import subprocess
            drive = str(data.get("drive", "C:"))[:2]
            subprocess.Popen(["cleanmgr.exe", "/d", drive if drive[1:] == ":" else "C:"])
            self.reply(msg_id, "Windows Disk Cleanup is open on your PC. Click Clean up system files there.")
        elif kind == "art":
            self.send_art(data.get("art", ""))
        elif kind == "media":  # Control Center buttons: instant, no Claude
            tools.run("media_key", {"key": data["key"]})
            self._later(0.8, self.send_state)  # apps need a moment to update what's playing
        elif kind == "lock":
            log.info("Phone: lock PC")
            self.reply(msg_id, "Locked your PC.")
            pc.lock()
        elif kind == "clip_set":
            pc.set_clipboard(data.get("text", ""))
            self.reply(msg_id, "Copied to your PC's clipboard.")
        elif kind == "push_sub":   # the phone registered for notifications
            push.add_sub(data.get("sub") or {})
            if data.get("quiet"):
                self.send_state()
            else:
                self.reply(msg_id, "Notifications are on. You'll hear from me even when the app is closed.")
        elif kind == "push_off":
            push.remove_sub(data.get("endpoint", ""))
            self.send_state()
        elif kind == "push_test":
            if not push.have_subs():
                self.reply(msg_id, "Your PC has no phone registered. Turn the switch off and on again.")
            else:
                sent = push.send("Jarvis", "Notifications are working \U0001f44d", "test")
                self.reply(msg_id, "Test notification sent." if sent else
                           "Apple refused the notification. Turn the switch off and on again (details in jarvis.log).")
        elif kind == "set":   # a settings toggle from the phone
            key, value = data.get("key"), bool(data.get("value"))
            if key == "voice_language" and data.get("value") in ("en", "bg", "both"):
                set_setting("voice_language", data["value"])
                log.info("Voice language set to %s from the phone.", data["value"])
                from . import voice
                voice.language_changed()
            elif key == "device_name" and isinstance(data.get("value"), str):   # renamed in the device switcher
                set_setting("device_name", data["value"].strip()[:30])
                log.info("This computer is now called %s on the phone.", pc.device_name())
            elif key == "user_name" and isinstance(data.get("value"), str) and data["value"].strip():   # Profile: your name
                set_setting("user_name", " ".join(data["value"].split())[:30])
                log.info("Your name in the app is now %s.", settings["user_name"])
            elif key == "user_photo" and isinstance(data.get("value"), str):   # Profile: your photo ("" = initials)
                photo = data["value"]
                if photo == "" or (photo.startswith("data:image/jpeg;base64,") and len(photo) <= PHOTO_MAX):
                    set_setting("user_photo", photo)
                    log.info("Your photo in the app was %s.", "changed" if photo else "removed")
            elif key == "edge_voice":
                from . import speak
                if data.get("value") in speak.VOICES:
                    set_setting("edge_voice", data["value"])
                    log.info("Jarvis's voice set to %s from the phone.", speak.VOICES[data["value"]][0])
            elif key in MODEL_TICKS:   # the model picker's ticks
                set_setting(key, value)
                log.info("%s turned %s.", MODEL_TICKS[key], "on" if value else "off")
            elif isinstance(key, str) and key.endswith("_model") and key[:-6] in ("gemini", "openrouter", "nvidia", "groq", "nemotron"):
                from . import cloud   # a model picked on an AI's details page ("" = Jarvis picks)
                pick = data.get("value") if isinstance(data.get("value"), str) else None
                if pick is not None and (pick == "" or pick in cloud.choices(key[:-6])):
                    set_setting(key, pick)
                    cloud._good.pop(key[:-6], None)   # the new pick goes first right away
                    log.info("%s will use %s first.", cloud.NAMES[key[:-6]], pick or "the best free model")
            elif key == "claude_code_model":
                from .brain import MODELS
                if data.get("value") in MODELS:
                    set_setting("claude_code_model", data["value"])
                    log.info("Model set to %s.", data["value"])
            elif key == "claude_code_effort":
                from .brain import EFFORTS
                if data.get("value") in EFFORTS:
                    set_setting("claude_code_effort", data["value"])
                    log.info("Thinking effort set to %s.", data["value"])
            elif key == "ask_permission":
                set_setting("ask_permission", value)
                log.info("Asking before risky actions turned %s.", "on" if value else "off")
            elif key == "local_first":
                set_setting("local_first", value)
                log.info("Local models first turned %s from the phone.", "on" if value else "off")
            elif key == "listening":   # Settings › Voice › Listen for "Hey Jarvis"
                from . import voice
                voice.set_listening(value)
            elif key == "wake_name_alone":
                from . import voice
                voice.set_name_alone(value)
                log.info("Waking on just \"Jarvis\" turned %s.", "on" if value else "off")
            elif key == "hotkey_enabled":
                set_setting("hotkey_enabled", value)
                from . import hotkey
                hotkey.set_enabled(value)
                log.info("Keyboard shortcut turned %s from the phone.", "on" if value else "off")
            self.send_state()
        elif kind == "model_info":   # an AI's details page: usage, limits, its models
            self._publish({"kind": "model_info", "id": msg_id, "info": self._model_info(str(data.get("who") or ""))})
        elif kind == "set_key":   # the model list's Paste Key: an API key, sent over this encrypted link
            from . import cloud
            provider, pasted = data.get("provider"), data.get("key")
            if provider in cloud.PROVIDERS and isinstance(pasted, str):
                saved, message = cloud.save_key(provider, pasted[:400])
            else:
                saved, message = False, "That key couldn't be saved."
            self._publish({"kind": "key_saved", "id": msg_id, "provider": provider, "ok": saved, "text": message})
            self.send_state()
        elif kind == "peers":   # the phone's other computers, so "wake up my PC" works from here (wake.py)
            from . import wake
            if wake.learn(data.get("list")):
                log.info("The phone told me about your other computers: %s.", ", ".join(settings.get("peers") or {}))
        elif kind == "wake":   # the phone's Wake button for another computer that's asleep
            from . import wake
            try:
                wake.send(str(data.get("mac", "")), str(data.get("broadcast", "")))
                name = " ".join(str(data.get("name") or "it").split())[:30]
                self.reply(msg_id, f"Sent {name} a wake-up signal. It should be online in about a minute.")
            except (ValueError, OSError) as e:
                self.reply(msg_id, f"I couldn't send the wake-up signal: {e}")
        elif kind == "memory_get":
            self.send_memory()
        elif kind == "memory_set":   # Settings > Memory: About me, humour, how far back it remembers
            from . import memory
            if isinstance(data.get("about"), str):
                memory.set_about(data["about"])
                log.info("About me updated from the phone.")
            if data.get("humour") in memory.HUMOUR:
                set_setting("humour", data["humour"])
                log.info("Humour set to %s from the phone.", data["humour"])
            if data.get("proactive") in proactive.LEVELS:
                set_setting("proactive", data["proactive"])
                log.info("Messages on his own set to %s from the phone.", data["proactive"])
            if data.get("span") in memory.SPANS:
                set_setting("memory_span", data["span"])
                log.info("Memory span set to %s from the phone.", data["span"])
            self.send_memory()
        elif kind == "memory_add":
            from . import memory
            memory.remember(data.get("text", ""))
            self.send_memory()
        elif kind == "memory_forget":
            from . import memory
            memory.forget_exact(data.get("text", ""))
            self.send_memory()
        elif kind == "memory_clear":
            from . import memory
            memory.clear_conversations()
            log.info("Conversation memory cleared from the phone.")
            self.send_memory()
        elif kind == "usage_reset":
            from . import usage
            usage.reset()
            log.info("Usage counters reset from the phone.")
            self.send_state()
        elif kind == "clip_get":
            text = pc.get_clipboard()
            self.reply(msg_id, text or "Your PC's clipboard has no text in it.", kind="clip" if text else "reply")
        elif kind == "upload":   # a file sent from the phone -> save it on the PC (old single-message form)
            self._save_upload(data)
        elif kind == "upload_part":   # big files come in pieces so no single message is too large
            self._upload_part(data)
        elif kind == "gesture":   # the Gesture button: start/stop the webcam hand controller, no Claude
            from . import gesture
            action = data.get("action", "toggle")
            self.reply(msg_id, {"start": gesture.start, "stop": gesture.stop, "toggle": gesture.toggle}[action]())
        elif data.get("text"):
            log.info("%s: %r", "Desktop app" if data.get("_desktop") else "Phone", data["text"])
            from . import location
            location.update(data.get("where"), "desktop" if data.get("_desktop") else "phone", msg_id)
            self.last_chat = data.get("chat") or self.last_chat
            self.reply(msg_id, "On it...", done=False)
            text = data["text"]
            files = [f for f in (data.get("files") or []) if isinstance(f, str) and os.path.isfile(f)]
            if files:   # the user attached files (photos, screenshots, docs) from the phone
                text += ("\n\n[The user attached these files from their phone (saved on this PC): "
                         + "; ".join(files) + ". Open them with the Read tool (it shows images) if they "
                         "matter for the request.]")
            self.on_command(text, lambda text, think="", steps=None, i=msg_id: self._reply_or_push(i, text, think, steps),
                            chat=data.get("chat"), recent=data.get("recent"),
                            progress=lambda text, k="", i=msg_id: self.reply(i, text, done=False, step_kind=k),
                            via="phone", msg_id=msg_id,
                            partial=lambda text, i=msg_id: self._publish({"kind": "partial", "id": i,
                                                                          "text": text[-8000:]}))

    async def _http(self, connection, request):
        """Plain HTTP requests on the phone port: only the Siri Shortcut's /ask (see siri.py). Anything else
        carries on as the app's WebSocket."""
        if request.path.split("?")[0] != siri.PATH:
            return None
        if not siri.authorised(request.headers.get("X-Jarvis-Key", "")):
            log.warning("Siri: a request with a wrong or missing key was refused.")
            return connection.respond(401, "Wrong Jarvis key. Copy it again from the Jarvis app's Settings.\n")
        text = siri.question(request.headers.get("X-Jarvis-Ask", ""))
        if not text:
            return connection.respond(400, "There was nothing to ask.\n")
        log.info("Siri: %r", text[:80])
        answer = await self.loop.run_in_executor(None, self._ask_from_siri, text)
        return connection.respond(200, answer)

    def _ask_from_siri(self, text: str) -> str:
        """Run it like any command and wait for the answer; if it's slow, it goes to the app as a message later."""
        done, lock, box = threading.Event(), threading.Lock(), {"late": False}

        def reply(answer, thinking="", steps=None):
            with lock:
                box["answer"] = answer
                late = box["late"]
            done.set()
            if late:
                self.message(answer)

        self.on_command(text, reply, via="siri")
        done.wait(siri.WAIT)
        with lock:
            if "answer" in box:
                return box["answer"]
            box["late"] = True
        return siri.LATE

    def _reply_or_push(self, msg_id: str, text: str, thinking: str = "", steps: list | None = None) -> None:
        """Final reply to a phone command: if the app has since closed, send it as a notification instead."""
        self.reply(msg_id, text, thinking=thinking, steps=steps)
        if not self.clients and push.have_subs():
            push.send_async("Jarvis", text[:160], "reply", "./")

    async def _client(self, ws) -> None:
        # the desktop app (desktop.py) connects on this PC at /desktop/ws; everything else is a phone, via the tunnel
        is_desktop = ws.request is not None and ws.request.path.startswith("/desktop")
        self.clients.add(ws)
        if is_desktop:
            self.desktops.add(ws)
        else:
            self.phone_seen = time.time()
        log.info("%s connected (%d open).", "Desktop app" if is_desktop else "Phone", len(self.clients))
        self.soon("state", 0.3, self.send_state)
        for entry in list(self.asks.values()):   # a question still waiting? ask again on the new connection
            await ws.send(self._seal(dict(entry["payload"])))
        try:
            async for message in ws:
                if isinstance(message, str):
                    data = self._decrypt(message)
                    if data and not is_desktop and data.get("type") == "sync" and isinstance(data.get("client"), dict):
                        info = self._client_label(data["client"])
                        if self.client_info.get(ws) != info:
                            self.client_info[ws] = info
                            log.info("That connection is %s.", info["name"])
                            self.soon("state", 0.3, self.send_state)
                    if data:   # run off the event loop so slow work never blocks other messages
                        data["_desktop"] = is_desktop   # set here, never taken from the message
                        self.loop.run_in_executor(None, self._safe_handle, data)
        except ConnectionClosed:
            pass
        finally:
            self.clients.discard(ws)
            self.desktops.discard(ws)
            info = self.client_info.pop(ws, None)
            if not is_desktop:
                self.phone_seen = time.time()
                self.last_client = {**(info or {"name": "A phone", "kind": "phone"}), "at": self.phone_seen}
            log.info("%s disconnected (%d open).", "Desktop app" if is_desktop else "Phone", len(self.clients))
            self.soon("state", 0.3, self.send_state)

    @staticmethod
    def _client_label(c: dict) -> dict:
        """What a connection says it is, tidied: a short name and phone / tablet / computer."""
        kind = c.get("kind") if c.get("kind") in ("phone", "tablet", "computer") else "phone"
        name = " ".join(str(c.get("name") or "").split())[:24] or {"phone": "A phone", "tablet": "A tablet"}.get(kind, "A computer")
        return {"name": name, "kind": kind}

    def _safe_handle(self, data: dict) -> None:
        try:
            self._handle(data)
        except Exception:
            log.exception("Phone request failed")

    def _upload_part(self, data: dict) -> None:
        up, i, n = data.get("up", ""), int(data.get("i", 0)), int(data.get("n", 1))
        now = time.time()
        for k in [k for k, v in self.uploads.items() if now - v["t"] > 600]:   # drop abandoned uploads
            self.uploads.pop(k, None)
        entry = self.uploads.setdefault(up, {"name": data.get("name", "file"), "n": n, "parts": {}, "t": now})
        entry["parts"][i] = data.get("data", "")
        entry["t"] = now
        if len(entry["parts"]) < entry["n"]:
            self._publish({"kind": "upload_progress", "id": up, "got": len(entry["parts"]), "n": entry["n"]})
            return
        self.uploads.pop(up, None)
        joined = b"".join(base64.b64decode(entry["parts"][k]) for k in range(entry["n"]))
        self._save_upload({"id": up, "name": entry["name"]}, joined)

    def _save_upload(self, data: dict, raw: bytes | None = None) -> None:
        try:
            dest = self._store_file(data.get("name", "file"), raw if raw is not None else base64.b64decode(data.get("data", "")))
        except Exception:
            log.exception("Couldn't save the uploaded file")
            self._publish({"kind": "uploaded", "id": data.get("id", ""), "ok": False, "text": "I couldn't save that file."})
            return
        log.info("Saved a file from the phone: %s", dest)
        self._publish({"kind": "uploaded", "id": data.get("id", ""), "ok": True, "path": str(dest),
                       "text": f"Saved {dest.name} to {dest.parent}."})

    @staticmethod
    def _upload_folders() -> list:
        from pathlib import Path
        return [Path(settings.get("upload_folder") or (Path(ROOT).anchor + "From Phone")),
                Path(os.path.expanduser("~/Downloads")) / "From Phone"]

    @classmethod
    def _read_upload(cls, path: str) -> dict:
        """A file sent from the phone, read back for the app: only from the folders phone files are saved in, only
        pictures, up to 25 MB."""
        from pathlib import Path
        try:
            p = Path(path).resolve()
        except (OSError, ValueError):
            return {"ok": False, "text": "That picture isn't on your PC any more."}
        inside = any(p.is_relative_to(f.resolve()) for f in cls._upload_folders() if f.exists())
        mime = mimetypes.guess_type(p.name)[0] or ""
        if not inside or not mime.startswith("image/") or not p.is_file():
            return {"ok": False, "text": "That picture isn't on your PC any more."}
        if p.stat().st_size > 25 * 1024 * 1024:
            return {"ok": False, "text": "That picture is too big to show here."}
        return {"ok": True, "mime": mime, "name": p.name, "data": base64.b64encode(p.read_bytes()).decode()}

    @staticmethod
    def _store_file(name: str, raw: bytes):
        """Save a file from the phone (the app or the Share button) without overwriting anything; returns its path."""
        from pathlib import Path
        name = os.path.basename(name or "file") or "file"
        # Default to "From Phone" on the same drive as the project (D:), so a nearly-full C: isn't a problem.
        # Override with "upload_folder" in config.json. Fall back to Downloads if that folder can't be made.
        folder = Path(settings.get("upload_folder") or (Path(ROOT).anchor + "From Phone"))
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError:
            folder = Path(os.path.expanduser("~/Downloads")) / "From Phone"
            folder.mkdir(parents=True, exist_ok=True)
        dest = folder / name
        i = 1
        while dest.exists():   # don't overwrite
            dest = folder / f"{Path(name).stem} ({i}){Path(name).suffix}"
            i += 1
        dest.write_bytes(raw)
        return dest

    def _share(self, path: str, headers: dict, body: bytes) -> tuple[int, str]:
        """"Send to Jarvis" from an iPhone's Share button: a photo, file, link or text (see siri.py and front.py)."""
        if path.split("?")[0] != siri.PATH:
            return 404, "Not found.\n"
        if not siri.authorised(headers.get("x-jarvis-key", "")):
            log.warning("Share: a request with a wrong or missing key was refused.")
            return 401, "Wrong Jarvis key. Copy it again from the Jarvis app's Settings.\n"
        text = siri.shared(siri.question(headers.get("x-jarvis-ask", "")), headers, body, self._store_file)
        if not text:
            return 400, "There was nothing to send.\n"
        log.info("Share: %r", text[:120])
        return 200, self._ask_from_siri(text)

    def _monitor(self) -> None:
        """Warn the phone when the disk gets low or the GPU runs hot (once per episode, re-armed on recovery)."""
        warned: set[str] = set()
        while True:
            time.sleep(60)
            if not self.clients and not push.have_subs():
                continue
            try:
                limit = float(settings.get("warn_disk_gb", 10))
                for d in sysinfo.disks():   # every drive, not just C: (phone uploads go to D: by default)
                    free_gb, tag = d["free"] / 1024**3, "disk-" + d["name"]
                    if d["total"] < 32 * 1024**3:   # skip USB sticks and small recovery partitions
                        continue
                    if free_gb < limit and tag not in warned:
                        warned.add(tag)
                        self._alert("warn-" + tag, "warning", "disk", "Low disk space",
                                    f"Only {free_gb:.1f} GB free on {d['name']}. Ask me to clean up.")
                    elif free_gb >= limit + 2:
                        warned.discard(tag)
                gpus = sysinfo.gpus()
                temp = gpus[0]["temp"] if gpus and gpus[0].get("temp") is not None else 0
                hot = float(settings.get("warn_gpu_temp", 85))
                if temp >= hot and "gpu" not in warned:
                    warned.add("gpu")
                    self._alert("warn-gpu", "danger", "cpu", "GPU running hot", f"Your GPU is at {temp:.0f}\u00b0C.")
                elif temp and temp < hot - 8:
                    warned.discard("gpu")
            except Exception:
                log.debug("monitor check failed", exc_info=True)

    def _alert(self, tag: str, level: str, icon: str, title: str, text: str, also_push: bool = True) -> None:
        """Show a banner if the app is open, otherwise send it as a phone notification."""
        if self.clients:
            self._publish({"kind": "warn", "id": tag, "level": level, "icon": icon, "title": title, "text": text})
        elif also_push and push.have_subs():
            push.send_async(title, text, tag, "./")

    async def _serve(self) -> None:
        self.loop = asyncio.get_running_loop()
        # The WebSocket server sits on a private port behind front.py, which takes the Share button's POSTs (the
        # WebSocket server only speaks GET) and passes everything else through. open_timeout covers _http too,
        # which may wait up to siri.WAIT for an answer.
        from .front import MAX_HEAD, Front
        async with serve(self._client, "127.0.0.1", 0, max_size=2**26, ping_interval=20, ping_timeout=20,
                         compression=None, process_request=self._http, open_timeout=siri.WAIT + 15) as inner:
            inner_port = inner.sockets[0].getsockname()[1]
            self.front = await asyncio.start_server(Front(inner_port, self._share).handle, "127.0.0.1", self.port,
                                                    limit=MAX_HEAD)
            log.info("Phone server on 127.0.0.1:%d; starting tunnel...", self.port)
            self.tunnel.start()
            threading.Thread(target=self._re_announce, daemon=True, name="announce").start()
            threading.Thread(target=self._monitor, daemon=True, name="monitor").start()
            threading.Thread(target=self._watchdog, daemon=True, name="watchdog").start()
            await asyncio.Future()  # run forever

    def _watchdog(self) -> None:
        """If the phone server stops answering for a few seconds (the phone can't connect then), write down what every
        thread was doing at that moment, so the cause can be found. At most once a minute."""
        import sys
        import traceback
        last = 0.0
        while True:
            time.sleep(2)
            beat = threading.Event()
            try:
                self.loop.call_soon_threadsafe(beat.set)
            except RuntimeError:
                return
            if beat.wait(5) or time.time() - last < 60:
                continue
            last = time.time()
            names = {t.ident: t.name for t in threading.enumerate()}
            parts = [f"--- {names.get(tid, tid)}\n" + "".join(traceback.format_stack(frame)[-12:])
                     for tid, frame in sys._current_frames().items()]
            log.warning("The phone server froze for over 5 s. What each thread was doing:\n%s", "\n".join(parts))

    def run(self) -> None:
        asyncio.run(self._serve())
