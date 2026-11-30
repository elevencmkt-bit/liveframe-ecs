"""Client SMS through Quo (ex-OpenPhone), sent from the studio number +1 (689) 361-0311.

The Quo API key is pasted once in the app (Setup → SMS) and lives in the Keychain under
`quo:api_key`; never in a file, an event or the logs. Every message sent (or tried) is written
to the event's sms.log (time, number, status) so the screen can show it.

API: POST https://api.openphone.com/v1/messages, header `Authorization: <key>` (no "Bearer"),
JSON {"content", "from", "to": ["+1…"]} → 202 with {"data": {"id", "status", …}}.
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import secrets
from .config import normalize_mobile

KEY_NAME = "quo:api_key"
STUDIO_NUMBER = "+16893610311"
API_URL = "https://api.openphone.com/v1/messages"
TIMEOUT = 20
MAX_CHARS = 1600


class SMSError(RuntimeError):
    pass


def configured() -> bool:
    return secrets.has(KEY_NAME)


def save_key(key: str) -> None:
    key = (key or "").strip()
    if len(key) < 16 or any(c.isspace() for c in key):
        raise SMSError("That doesn't look like a Quo API key (Quo → Settings → API → Generate API key).")
    secrets.set(KEY_NAME, key)


def send(to: str, text: str, sender: str = STUDIO_NUMBER, api_url: str | None = None) -> dict:
    """Sends one SMS. Returns {"id", "status"}; raises SMSError with a plain-English reason."""
    number = normalize_mobile(to)
    if not number:
        raise SMSError("Mobile number missing or invalid (use the country code, e.g. +1 407 555 0123).")
    if not text or len(text) > MAX_CHARS:
        raise SMSError("Message is empty or too long.")
    key = secrets.get(KEY_NAME)
    if not key:
        raise SMSError("SMS is not connected yet (Setup → SMS: paste the Quo API key).")
    body = json.dumps({"content": text, "from": normalize_mobile(sender) or sender, "to": [number]}).encode()
    api_url = api_url or os.environ.get("LIVEFRAME_SMS_URL") or API_URL  # env: tests only
    req = urllib.request.Request(api_url, data=body, method="POST",
                                 headers={"authorization": key, "content-type": "application/json",
                                          "user-agent": "LiveFrame-ECS"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            data = json.loads(r.read() or b"{}").get("data") or {}
    except urllib.error.HTTPError as exc:
        try:
            j = json.loads(exc.read())
            msg = j.get("message") or j.get("error") or ""
        except Exception:
            msg = ""
        if exc.code in (401, 403):
            msg = "Quo refused the API key. Paste it again in Setup → SMS."
        raise SMSError(f"Quo {exc.code}: {msg or exc.reason}") from exc
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise SMSError(f"No connection to Quo ({exc}). Check the internet.") from exc
    return {"id": str(data.get("id", "")), "status": str(data.get("status") or "sent")}


# log (one JSON line per SMS, inside the event's folder) ---------------------------------
def log_entry(log_file: Path, to: str, kind: str, status: str, error: str = "",
              count: int = 0, at: float | None = None, channel: str = "sms") -> dict:
    """One line per notice; V2.2.3 also logs the emails here (channel "email") so the screen shows both."""
    entry = {"at": time.time() if at is None else at, "channel": channel,
             "to": (normalize_mobile(to) or to) if channel == "sms" else to, "kind": kind,
             "status": status, "count": count, "error": error[:300]}
    log_file.parent.mkdir(parents=True, exist_ok=True)
    with open(log_file, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return entry


def read_log(log_file: Path, limit: int = 50) -> list[dict]:
    try:
        lines = log_file.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []
    out = []
    for line in lines[-limit:]:
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return list(reversed(out))
