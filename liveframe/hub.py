"""Client gallery in the ECS Hub (V2): approved photos go straight to the gallery Levi sends the client.

Each Hub gallery has a LiveFrame key (Hub → gallery → LiveFrame → Create key). The app keeps
it in the Keychain under `hub:<event key ref>`; LIVEFRAME_HUB_KEY overrides it for the CLI.
The Hub skips a photo whose name is already in the gallery, so offline retries never duplicate.

V2.1.1: Levi connects the app to the Hub once (Hub → Galleries → LiveFrame app → Connect; Setup → Gallery here).
That studio key (lfs_…) lives in the Keychain under `hub:studio`. With it, New event asks the Hub to create
the event's gallery and keeps the gallery key it returns, so the photographer never sees a key.
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from . import secrets
from .config import Event

TIMEOUT = 25
UPLOAD_TIMEOUT = 90  # V2.5: a 1–2 MB photo on a slow phone connection needs more than 25 s without data


class HubError(RuntimeError):
    pass


def key_name(event: Event) -> str:
    return f"hub:{event.hub_key_ref or event.slug}"


def _key(event: Event) -> str:
    key = os.environ.get("LIVEFRAME_HUB_KEY") or secrets.get(key_name(event))
    if not key:
        raise HubError("no Hub gallery key for this event (New event → Hub gallery key)")
    return key


STUDIO_KEY = "hub:studio"
STUDIO_KEY_RE = r"lfs_[A-Za-z0-9_-]{20,80}"


def _call(event: Event, method: str, path: str, body: bytes | None = None,
          headers: dict | None = None, key: str | None = None, timeout: float = TIMEOUT) -> dict:
    return _request(event.hub_url, key or _key(event), method, path, body, headers, timeout)


def _request(hub_url: str, key: str, method: str, path: str, body: bytes | None = None,
             headers: dict | None = None, timeout: float = TIMEOUT) -> dict:
    req = urllib.request.Request(hub_url.rstrip("/") + path, data=body, method=method,
                                 headers={"authorization": f"Bearer {key}",
                                          "user-agent": "LiveFrame-ECS", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as exc:
        try:
            msg = json.loads(exc.read()).get("error", "")
        except Exception:
            msg = ""
        raise HubError(f"Hub {exc.code}: {msg or exc.reason}") from exc
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise HubError(f"Hub unreachable: {exc}") from exc


def gallery_info(event: Event, key: str | None = None) -> dict:
    """{title, client, status, published, link} for the gallery this key opens."""
    return _call(event, "GET", "/api/liveframe/gallery", key=key)


def upload_photo(event: Event, file: Path) -> dict:
    return _call(event, "POST", "/api/liveframe/photo", body=file.read_bytes(),
                 headers={"content-type": "image/jpeg",
                          "x-file-name": urllib.parse.quote(file.name)}, timeout=UPLOAD_TIMEOUT)


def studio_linked() -> bool:
    return secrets.has(STUDIO_KEY)


def check_studio(hub_url: str, key: str) -> dict:
    """{ok, name} when the Hub accepts this studio key."""
    return _request(hub_url, key, "GET", "/api/liveframe/studio")


def create_gallery(hub_url: str, event_id: str, title: str, client: str = "") -> dict:
    """Creates (or finds again) the event's gallery in the Hub → {key, link, id, existed}."""
    key = secrets.get(STUDIO_KEY)
    if not key:
        raise HubError("the app is not connected to the Hub (Setup → Gallery)")
    body = json.dumps({"event": event_id, "title": title, "client": client}).encode()
    return _request(hub_url, key, "POST", "/api/liveframe/event", body, {"content-type": "application/json"})


def send_email(event: Event, kind: str, to: str, count: int = 0) -> dict:
    """V2.2.3: the Hub emails the client the gallery link (start) or "+N new photos" (update).
    Hub events use the gallery key; Drive events the studio key with the event's own link.
    Returns {sent, reason?}; raises HubError when the Hub can't be reached or refuses."""
    payload = {"kind": kind, "to": to, "count": count}
    if event.publish_backend == "hub" and (os.environ.get("LIVEFRAME_HUB_KEY") or secrets.has(key_name(event))):
        key = _key(event)
    else:
        key = secrets.get(STUDIO_KEY)
        if not key:
            raise HubError("Email goes out through the Hub: connect the app first (Setup → Gallery).")
        payload.update(event=event.slug, title=event.name, link=event.gallery_link)
    return _request(event.hub_url, key, "POST", "/api/liveframe/notify", json.dumps(payload).encode(),
                    {"content-type": "application/json"})


def test_email(hub_url: str) -> dict:
    """Setup → Notices → Send test email (to the studio inbox set in the Hub) → {sent, to, reason?}."""
    key = secrets.get(STUDIO_KEY)
    if not key:
        raise HubError("Connect the app to the Hub first (Setup → Gallery).")
    return _request(hub_url, key, "POST", "/api/liveframe/notify", json.dumps({"kind": "test"}).encode(),
                    {"content-type": "application/json"})


def delete_gallery(event: Event) -> dict:
    """V2.3 (Delete event → "Also delete the client gallery"): the Hub deletes the event's gallery and its
    photos, so the client link stops working. Contract: POST /api/liveframe/delete with the gallery key
    (Bearer lf_…) → {"deleted": true}. A Hub without this route answers 404: nothing is deleted then."""
    try:
        return _call(event, "POST", "/api/liveframe/delete", b"{}", {"content-type": "application/json"})
    except HubError as exc:
        if str(exc).startswith("Hub 404"):
            raise HubError("The Hub can't delete galleries from the app yet. Delete it in the Hub "
                           "(Galleries), or uncheck “Also delete the client gallery”.") from exc
        raise
