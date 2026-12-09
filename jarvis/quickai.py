"""A short answer from a fast free AI, with nothing but `requests`: for jobs that need a moment of judgement and no
tools (is this new item on the page the drop you're waiting for?). Runs anywhere, the hub included.

Nemotron with the NVIDIA key first (its fast models), then Groq. None when neither is set up or answers.
"""
import logging
import re

import requests

from .config import secret

log = logging.getLogger("jarvis.quickai")

NVIDIA = "https://integrate.api.nvidia.com/v1/chat/completions"
GROQ = "https://api.groq.com/openai/v1/chat/completions"
PLAN = [  # (key name, address, model): fastest good ones first
    ("NVIDIA_API_KEY", NVIDIA, "nvidia/nemotron-3.5-super-vl-120b-a12b"),
    ("NVIDIA_API_KEY", NVIDIA, "nvidia/nemotron-3.5-lightning-30b-a3b"),
    ("GROQ_API_KEY", GROQ, "openai/gpt-oss-120b"),
    ("NVIDIA_API_KEY", NVIDIA, "nvidia/nemotron-3.5-bolt-e4b"),
]


def available() -> bool:
    return any(secret(k) for k, _, _ in PLAN)


def ask(prompt: str, max_tokens: int = 300) -> str | None:
    for key_name, url, model in PLAN:
        key = secret(key_name)
        if not key:
            continue
        try:
            r = requests.post(url, timeout=40, headers={"Authorization": f"Bearer {key}"},
                              json={"model": model, "max_tokens": max_tokens, "temperature": 0.2,
                                    "messages": [{"role": "user", "content": prompt}]})
            if r.status_code >= 400:
                log.info("%s couldn't answer (%s)", model, r.status_code)
                continue
            msg = ((r.json().get("choices") or [{}])[0].get("message") or {})
            text = re.sub(r"(?s)<think>.*?</think>", "", msg.get("content") or "").strip()
            if text:
                return text
        except (requests.RequestException, ValueError) as e:
            log.info("%s couldn't answer (%s)", model, e)
    return None
