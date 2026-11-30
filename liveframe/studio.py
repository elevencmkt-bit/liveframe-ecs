"""LiveFrame app core: events, the live engine, camera input and Levi's decisions.

The web screen (app.py) is a thin layer over this. Everything lives in the LiveFrame home
folder (~/LiveFrame, or LIVEFRAME_HOME):

    settings.json         Hub address, FTP port, tether folder, active event, setup steps (no secrets)
    looks.json            the Looks (LUT + signatures + style + size), see looks.py
    inbox/                where the camera's FTP uploads land (routed to the live event)
    assets/               LUTs (.cube), signature PNGs, licensed tracks (the app copies dropped files here)
    events/<slug>.toml    one file per event (the V1 format + [app] status)
    work/<slug>/          the event's folders (incoming, review, sent, ...) and ledger

One event is live at a time (one camera). Pausing keeps camera files in inbox/ until play.
Closing stops intake; anything still in the queue keeps uploading until it is empty.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import socket
import threading
import time
import urllib.parse
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageOps

from . import __version__, hub, notify, pipeline, recap, secrets, sms
from .config import DEFAULT_HUB_URL, ConfigError, Event, load_event, normalize_mobile
from .looks import LookError, Looks
from .state import Ledger

log = logging.getLogger("liveframe.studio")

STATUSES = ("draft", "live", "paused", "closed")
PHOTO_FOLDERS = ("review", "approved", "ready", "sent", "rejected")
ASSET_KINDS = {"lut": {".cube"}, "signature": {".png"}, "music": {".m4a", ".mp3", ".wav", ".aac"}}
START_TEMPLATE = ("Hi! Your live photo gallery for {event} is ready: {link} "
                  "New photos will keep arriving during the session. — Eleven Creative Studio. "
                  "Reply STOP to opt out.")
SETTLE = 2.0
RAW_EXT = {".arw", ".srf", ".sr2", ".cr2", ".cr3", ".nef", ".dng", ".raf", ".orf", ".rw2"}
NOTICE_EVERY = 3600.0      # automatic SMS update: at most once an hour, only with new photos
NOTICE_RETRY = 300.0       # a failed automatic SMS is tried again after 5 min
GALLERY_RETRY = 60.0       # a gallery the Hub could not create yet (offline) is tried again every minute


class StudioError(ValueError):
    pass


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:60]


def _toml_value(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    return json.dumps(str(v), ensure_ascii=False)  # JSON strings are valid TOML basic strings


def write_toml(path: Path, sections: dict[str, dict]) -> None:
    lines = ["# LiveFrame ECS event (written by the app). No passwords or keys here."]
    for name, values in sections.items():
        lines.append(f"\n[{name}]")
        lines += [f"{k} = {_toml_value(v)}" for k, v in values.items() if v is not None and v != ""]
    tmp = path.with_suffix(".tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.replace(tmp, path)


@dataclass
class Net:
    online: bool = False
    checked: float = 0.0


class Studio:
    def __init__(self, home: Path | None = None):
        self.home = Path(home) if home else secrets.home()
        for d in ("inbox", "assets", "events", "work"):
            (self.home / d).mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.looks = Looks(self.home)
        self._auto_try: dict[str, float] = {}
        self._gallery_try: dict[str, float] = {}
        self.net = Net()
        self.camera = None              # ftpserver.CameraStatus when the FTP server runs
        self.recaps: dict[str, dict] = {}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # settings ----------------------------------------------------------
    @property
    def settings_file(self) -> Path:
        return self.home / "settings.json"

    def settings(self) -> dict:
        base = {"hub_url": DEFAULT_HUB_URL, "ftp_port": 2121, "tether_folder": "", "active": "",
                "camera_ok_at": 0, "gallery_default": "", "owner_mobile": "", "sms_test_ok_at": 0,
                "sms_from": sms.STUDIO_NUMBER, "install_id": ""}
        try:
            base.update(json.loads(self.settings_file.read_text()))
        except (FileNotFoundError, ValueError):
            pass
        return base

    def save_settings(self, **changes) -> dict:
        with self.lock:
            s = self.settings()
            allowed = {"hub_url", "ftp_port", "tether_folder", "active", "camera_ok_at", "gallery_default",
                       "owner_mobile", "sms_test_ok_at", "install_id", "hub_linked_at"}
            s.update({k: v for k, v in changes.items() if k in allowed})
            tmp = self.settings_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(s, indent=2))
            os.replace(tmp, self.settings_file)
            return s

    def install_id(self) -> str:
        """This Mac's id for the Hub, so two Macs (or iPads) never share a gallery by event name."""
        with self.lock:
            iid = self.settings().get("install_id")
            if not iid:
                iid = "lf-" + os.urandom(5).hex()
                self.save_settings(install_id=iid)
            return iid

    @property
    def inbox(self) -> Path:
        return self.home / "inbox"

    # assets ------------------------------------------------------------
    def assets(self) -> dict[str, list[str]]:
        files = sorted(p.name for p in (self.home / "assets").iterdir() if p.is_file())
        return {k: [f for f in files if Path(f).suffix.lower() in ext] for k, ext in ASSET_KINDS.items()}

    def asset_path(self, value: str | None, kind: str) -> Path | None:
        if not value:
            return None
        p = Path(value).expanduser()
        if not p.is_absolute():
            p = self.home / "assets" / value
        if p.suffix.lower() not in ASSET_KINDS[kind] or not p.is_file():
            raise StudioError(f"{kind} file not found: {value}")
        return p

    # events ------------------------------------------------------------
    def event_file(self, slug: str) -> Path:
        if not re.fullmatch(r"[a-z0-9-]{1,60}", slug or ""):
            raise StudioError("unknown event")
        return self.home / "events" / f"{slug}.toml"

    def event(self, slug: str) -> Event:
        f = self.event_file(slug)
        if not f.exists():
            raise StudioError("unknown event")
        return load_event(f)

    @staticmethod
    def status_of(ev: Event) -> str:
        return ev.extra.get("app", {}).get("status", "draft")

    def counters(self, ev: Event) -> dict:
        out = {"review": 0, "approved": 0, "queue": 0, "sent": 0, "rejected": 0, "failed": 0,
               "videos": 0, "retry_error": "", "raw": 0, "last_raw": 0}
        if ev.skipped.is_dir():  # RAW files the camera sent: ignored, but Levi has to know
            for p in ev.skipped.iterdir():
                if p.suffix.lower() in RAW_EXT:
                    out["raw"] += 1
                    out["last_raw"] = max(out["last_raw"], p.stat().st_mtime)
        if not ev.state_db.exists():
            return out
        led = Ledger(ev.state_db)
        try:
            for k in ("review", "sent", "rejected", "failed"):
                out[k] = led.count(k)
            out["videos"] = led.count("video")
            out["queue"] = led.count("ready")
            row = led.conn.execute("SELECT error FROM files WHERE status='ready' AND error IS NOT NULL"
                                   " ORDER BY next_try DESC LIMIT 1").fetchone()
            out["retry_error"] = row[0] if row else ""
            out["last_notice"] = led.last_notice_at()
            out["since_notice"] = led.sent_since(out["last_notice"])
        finally:
            led.close()
        # approved by Levi but not picked up by the engine yet → part of the queue
        if ev.approved.is_dir():
            n = sum(1 for p in ev.approved.iterdir() if p.is_file() and not p.name.startswith("."))
            out["approved"] = n
            out["queue"] += n
        return out

    def summary(self, ev: Event) -> dict:
        app = ev.extra.get("app", {})
        return {"slug": ev.slug, "name": ev.name, "client": ev.client, "status": self.status_of(ev),
                "created": app.get("created", 0), "backend": ev.publish_backend,
                "gallery_link": ev.gallery_link, "client_mobile": ev.client_mobile,
                "target": ev.publish_target if ev.publish_backend != "hub" else "",
                "curation": ev.curation, "long_edge": ev.long_edge,
                "look": app.get("look", ""), "look_name": app.get("look_name", ""),
                "long_edge_custom": bool(app.get("long_edge_custom")),
                "lut": ev.lut.name if ev.lut else "", "signature": ev.signature.name if ev.signature else "",
                "signature_portrait": ev.signature_portrait.name if ev.signature_portrait else "",
                "signature_mode": ev.signature_mode, "sms_ready": sms.configured(),
                "hub_key": ev.publish_backend == "hub" and secrets.has(hub.key_name(ev)),
                "counters": self.counters(ev)}

    def events(self) -> list[dict]:
        out = []
        for f in (self.home / "events").glob("*.toml"):
            try:
                out.append(self.summary(load_event(f)))
            except (ConfigError, OSError, ValueError) as exc:
                out.append({"slug": f.stem, "name": f.stem, "status": "error", "error": str(exc), "created": 0})
        return sorted(out, key=lambda e: e.get("created", 0), reverse=True)

    def presets(self) -> list[dict]:
        """Past events' look and delivery settings, newest first (no secrets)."""
        keys = ("look", "lut", "signature", "signature_portrait", "signature_mode", "long_edge", "curation",
                "backend", "client")
        return [{"from": e["name"], **{k: e.get(k) for k in keys}} for e in self.events() if e["status"] != "error"]

    def save_event(self, data: dict, slug: str | None = None) -> dict:
        """Creates (slug=None) or edits an event from the New event form.

        Visible fields: name, client, look, client_mobile. Advanced (with defaults): curation (review),
        long_edge (the Look's size), backend (hub), target / gallery_link (Drive), hub_key.
        Without a Look (CLI, old screens) lut / signature / signature_portrait / signature_mode are used.
        On edit, a blank Drive folder, link or key keeps what the event already had.
        """
        name = str(data.get("name", "")).strip()
        if not name:
            raise StudioError("Give the event a name.")
        with self.lock:
            old = None
            if slug is None:
                base = slugify(name) or "event"
                slug, n = base, 2
                while self.event_file(slug).exists():
                    slug, n = f"{base}-{n}", n + 1
                app = {"status": "draft", "created": int(time.time())}
            else:
                old = self.event(slug)
                app = dict(old.extra.get("app", {}))
            backend = data.get("backend") or (old.publish_backend if old else "") or \
                self.settings().get("gallery_default") or "hub"
            if backend not in ("hub", "folder", "rclone"):
                raise StudioError("Unknown gallery type.")
            look_slug = str(data.get("look") or "").strip()
            if look_slug:
                try:
                    look = self.looks.get(look_slug)
                except LookError as exc:
                    raise StudioError(str(exc)) from exc
                if look["missing"]:
                    raise StudioError(f"The Look “{look['name']}” is missing {', '.join(look['missing'])}. "
                                      "Open Looks and drop the file.")
                mode = look.get("style") or "frame"
                lut = self.asset_path(look.get("lut"), "lut")
                sig = self.asset_path(look.get("signature"), "signature") if mode != "none" else None
                sig_p = self.asset_path(look.get("signature_portrait"), "signature") if mode != "none" else None
                look_edge = int(look.get("long_edge") or 2048)
                app.update(look=look_slug, look_name=look["name"])
            else:
                mode = data.get("signature_mode") or "frame"
                lut = self.asset_path(data.get("lut"), "lut")
                sig = self.asset_path(data.get("signature"), "signature")
                sig_p = self.asset_path(data.get("signature_portrait"), "signature")
                look_edge = 2048
                if mode != "none" and not sig:
                    raise StudioError("Choose a Look for the photos.")
                app.pop("look", None)
                app.pop("look_name", None)
            raw_edge = str(data.get("long_edge") or "").strip()
            try:
                long_edge = int(raw_edge) if raw_edge else look_edge
            except ValueError as exc:
                raise StudioError("Output size must be a number of pixels.") from exc
            app["long_edge_custom"] = bool(raw_edge) and long_edge != look_edge
            raw_mobile = str(data.get("client_mobile", data.get("client_whatsapp", ""))).strip()
            mobile = normalize_mobile(raw_mobile)
            if raw_mobile and not mobile:
                raise StudioError("Client mobile: use the country code, e.g. +1 407 555 0123.")
            key = str(data.get("hub_key", "")).strip()
            if key and not re.fullmatch(r"lf_[A-Za-z0-9_-]{20,80}", key):
                raise StudioError("That doesn't look like a LiveFrame key from the Hub (starts with lf_).")
            target = str(data.get("target", "")).strip()
            gallery_link = str(data.get("gallery_link", "")).strip()
            if old is not None and old.publish_backend == backend:
                target = target or (old.publish_target if backend != "hub" else "")
                gallery_link = gallery_link or old.gallery_link
            if backend != "hub" and not target:
                raise StudioError("Drive folder: give the Drive for desktop folder (Advanced).")
            if backend == "hub" and (old is None or old.publish_backend != "hub"):
                gallery_link = ""  # the Hub gives the link (refresh_gallery)
            if key:
                secrets.set(f"hub:{slug}", key)
            write_toml(self.event_file(slug), {
                "event": {"name": name, "slug": slug, "client": str(data.get("client", "")).strip(),
                          "root": str(self.home / "work" / slug),
                          "curation": data.get("curation") or (old.curation if old else "review"),
                          "min_rating": 1},
                "treatment": {"lut": str(lut) if lut else "", "signature": str(sig) if sig else "",
                              "signature_portrait": str(sig_p) if sig_p else "",
                              "signature_mode": mode, "long_edge": long_edge, "jpeg_quality": 90},
                "publish": {"backend": backend, "hub_url": self.settings()["hub_url"], "hub_key_ref": slug,
                            "target": target if backend != "hub" else "",
                            "gallery_link": gallery_link},
                "notice": {"client_mobile": mobile},
                "app": app,
            })
            try:
                ev = self.event(slug)
            except ConfigError as exc:
                raise StudioError(str(exc)) from exc
            ev.ensure_dirs()
        if backend == "hub" and secrets.has(f"hub:{slug}"):
            self.refresh_gallery(slug)
        elif backend == "hub" and hub.studio_linked():
            self.ensure_gallery(slug)  # offline → the engine tries again every minute
        return self.summary(self.event(slug))

    def ensure_gallery(self, slug: str) -> dict:
        """V2.1.1: the Hub creates the event's gallery; the app keeps its key (Keychain) and client link."""
        ev = self.event(slug)
        if ev.publish_backend != "hub" or secrets.has(hub.key_name(ev)):
            return {"link": ev.gallery_link}
        self._gallery_try[slug] = time.time()
        try:
            info = hub.create_gallery(self.settings()["hub_url"], f"{self.install_id()}.{slug}", ev.name, ev.client)
        except hub.HubError as exc:
            log.warning("Hub gallery for %s not created yet (%s)", slug, exc)
            return {"error": str(exc)}
        key, link = str(info.get("key", "")), str(info.get("link", ""))
        if not re.fullmatch(r"lf_[A-Za-z0-9_-]{20,80}", key) or not link.startswith(("https://", "http://")):
            return {"error": "The Hub answered without a gallery."}
        secrets.set(hub.key_name(ev), key)
        with self.lock:
            import tomllib
            f = self.event_file(slug)
            raw = tomllib.loads(f.read_text(encoding="utf-8"))
            raw.setdefault("publish", {})["gallery_link"] = link
            raw.setdefault("app", {}).update({"gallery_auto": True, "gallery_published": True,
                                              "gallery_title": ev.name})
            write_toml(f, raw)
        return {"link": link}

    def _set_app(self, slug: str, **values) -> Event:
        with self.lock:
            f = self.event_file(slug)
            import tomllib
            raw = tomllib.loads(f.read_text(encoding="utf-8"))
            raw.setdefault("app", {}).update(values)
            write_toml(f, raw)
            return self.event(slug)

    def refresh_gallery(self, slug: str) -> dict:
        """Asks the Hub which gallery the key opens and keeps its client link in the event."""
        ev = self.event(slug)
        if ev.publish_backend != "hub":
            return {"link": ev.gallery_link}
        try:
            info = hub.gallery_info(ev)
        except hub.HubError as exc:
            return {"error": str(exc)}
        with self.lock:
            import tomllib
            f = self.event_file(slug)
            raw = tomllib.loads(f.read_text(encoding="utf-8"))
            raw.setdefault("publish", {})["gallery_link"] = info.get("link", "")
            raw.setdefault("app", {}).update({"gallery_title": info.get("title", ""),
                                              "gallery_published": bool(info.get("published"))})
            write_toml(f, raw)
        return info

    def set_status(self, slug: str, status: str) -> dict:
        if status not in STATUSES:
            raise StudioError("unknown status")
        with self.lock:
            ev = self.event(slug)
            if self.status_of(ev) == "closed" and status != "closed":
                raise StudioError("This event is closed.")
            active = self.settings()["active"]
            if status == "live":
                if active and active != slug:
                    try:
                        if self.status_of(self.event(active)) == "live":
                            self._set_app(active, status="paused")
                    except StudioError:
                        pass
                self.save_settings(active=slug)
                ev.ensure_dirs()
            elif active == slug and status == "closed":
                self.save_settings(active="")
            extra = {"closed_at": int(time.time())} if status == "closed" else {}
            if status == "live" and not ev.extra.get("app", {}).get("live_since"):
                extra["live_since"] = int(time.time())
            ev = self._set_app(slug, status=status, **extra)
        return self.summary(ev)

    def active_event(self) -> Event | None:
        slug = self.settings()["active"]
        if not slug:
            return None
        try:
            ev = self.event(slug)
        except (StudioError, ConfigError):
            return None
        return ev if self.status_of(ev) == "live" else None

    # photos and decisions -------------------------------------------------
    def photos(self, slug: str, folder: str = "review", limit: int = 400) -> list[dict]:
        if folder not in PHOTO_FOLDERS:
            raise StudioError("unknown folder")
        d = getattr(self.event(slug), folder)
        if not d.is_dir():
            return []
        files = [p for p in d.iterdir() if p.suffix.lower() in (".jpg", ".jpeg") and not p.name.startswith(".")]
        files.sort(key=lambda p: p.stat().st_mtime, reverse=folder != "review")  # review: oldest first
        return [{"name": p.name, "at": p.stat().st_mtime} for p in files[:limit]]

    def find_photo(self, slug: str, name: str) -> Path | None:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,150}", name or ""):
            return None
        ev = self.event(slug)
        for folder in PHOTO_FOLDERS:
            p = getattr(ev, folder) / name
            if p.is_file():
                return p
        return None

    def thumbnail(self, slug: str, name: str, size: int = 480) -> Path | None:
        src = self.find_photo(slug, name)
        if src is None:
            return None
        size = min(max(size, 120), 1600)
        thumb = self.event(slug).root / ".thumbs" / f"{size}_{name}"
        if not thumb.exists() or thumb.stat().st_mtime < src.stat().st_mtime:
            thumb.parent.mkdir(parents=True, exist_ok=True)
            with Image.open(src) as im:
                im = ImageOps.exif_transpose(im).convert("RGB")
                im.thumbnail((size, size))
                tmp = thumb.with_name("." + thumb.name)
                im.save(tmp, "JPEG", quality=82)
                os.replace(tmp, thumb)
        return thumb

    def decide(self, slug: str, names: list[str], decision: str) -> dict:
        """approve: review/ or rejected/ → approved/ · reject: review/ → rejected/."""
        if decision not in ("approve", "reject"):
            raise StudioError("unknown decision")
        ev = self.event(slug)
        if self.status_of(ev) == "closed" and decision == "approve":
            raise StudioError("This event is closed.")
        ev.ensure_dirs()
        moved, missing = [], []
        with self.lock:
            sources = (ev.review, ev.rejected) if decision == "approve" else (ev.review,)
            dest = ev.approved if decision == "approve" else ev.rejected
            for n in names:
                src = next((d / n for d in sources if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,150}", n)
                            and (d / n).is_file()), None)
                if src is None:
                    missing.append(n)
                    continue
                os.replace(src, dest / n)
                moved.append(n)
        return {"moved": moved, "missing": missing, "counters": self.counters(ev)}

    # client SMS (Quo) ----------------------------------------------------------
    def sms_log(self, slug: str, limit: int = 50) -> list[dict]:
        return sms.read_log(self.event(slug).root / "sms.log", limit)

    def send_sms(self, slug: str, kind: str = "update", auto: bool = False) -> dict:
        """kind = start (gallery link, at the beginning) | update (+N new photos since the last notice).
        Returns {"count", "message", "sent", "log"}; count 0 + sent False = nothing new to tell."""
        if kind not in ("start", "update"):
            raise StudioError("unknown message")
        ev = self.event(slug)
        if not ev.gallery_link:  # the Hub may not have answered yet: one more try now
            if ev.publish_backend == "hub" and secrets.has(hub.key_name(ev)):
                self.refresh_gallery(slug)
            elif ev.publish_backend == "hub" and hub.studio_linked():
                self.ensure_gallery(slug)
            ev = self.event(slug)
        if not ev.gallery_link:
            raise StudioError("The gallery isn't ready yet: check the internet and try again in a minute."
                              if ev.publish_backend == "hub" and hub.studio_linked() else
                              "No gallery yet: connect the app to the Hub (Setup → Gallery)."
                              if ev.publish_backend == "hub" else
                              "Add the gallery link to send the client (Edit → Advanced).")
        if not ev.client_mobile:
            raise StudioError("Add the client's mobile (Edit event) to send SMS.")
        logf = ev.root / "sms.log"
        led = Ledger(ev.state_db)
        try:
            if kind == "start":
                count, msg = 0, START_TEMPLATE.format(event=ev.name, link=ev.gallery_link)
            else:
                n = notify.build(ev, led)
                if n is None:
                    return {"count": 0, "message": "", "sent": False, "log": sms.read_log(logf, 20)}
                count, msg = n.count, n.message
            try:
                r = sms.send(ev.client_mobile, msg, self.settings().get("sms_from") or sms.STUDIO_NUMBER)
            except sms.SMSError as exc:
                sms.log_entry(logf, ev.client_mobile, kind + (" (auto)" if auto else ""), "failed", str(exc), count)
                raise StudioError(str(exc)) from exc
            # the gallery-link SMS also starts the clock for the first hourly update
            led.record_notice(count, msg)
        finally:
            led.close()
        sms.log_entry(logf, ev.client_mobile, kind + (" (auto)" if auto else ""), r["status"], "", count)
        return {"count": count, "message": msg, "sent": True, "log": sms.read_log(logf, 20)}

    def auto_notify(self, ev: Event, now: float | None = None) -> dict | None:
        """Hourly SMS for the live event: only with new approved photos in the gallery."""
        now = time.time() if now is None else now
        if not (ev.client_mobile and ev.gallery_link and sms.configured()):
            return None
        if now - self._auto_try.get(ev.slug, 0) < NOTICE_RETRY:
            return None
        led = Ledger(ev.state_db)
        try:
            last = led.last_notice_at()
            new = led.sent_since(last)
        finally:
            led.close()
        start = last or float(ev.extra.get("app", {}).get("live_since") or now)
        if not new or now - start < NOTICE_EVERY:
            return None
        self._auto_try[ev.slug] = now
        try:
            return self.send_sms(ev.slug, "update", auto=True)
        except StudioError as exc:
            log.warning("hourly SMS failed (%s); trying again in 5 min", exc)
            return None

    # setup (first use) -----------------------------------------------------------
    def setup(self) -> dict:
        s = self.settings()
        looks = self.looks.all()
        linked = hub.studio_linked()
        return {
            "camera": bool(s.get("camera_ok_at")),
            "look": any(not x["missing"] for x in looks),
            "gallery": s.get("gallery_default") == "folder" or linked,
            "hub_linked": linked,
            "sms": sms.configured() and bool(s.get("sms_test_ok_at")),
            "sms_key": sms.configured(), "owner_mobile": s.get("owner_mobile", ""),
            "gallery_default": s.get("gallery_default") or "hub", "sms_from": s.get("sms_from"),
        }

    def save_hub_link(self, key: str) -> dict:
        """Setup → Gallery: the one-time Hub connection (Levi). Checked with the Hub before it is kept."""
        key = (key or "").strip()
        if not re.fullmatch(hub.STUDIO_KEY_RE, key):
            raise StudioError("That doesn't look like the LiveFrame connection key from the Hub (starts with lfs_).")
        try:
            hub.check_studio(self.settings()["hub_url"], key)
        except hub.HubError as exc:
            raise StudioError("The Hub didn't accept this key (or there's no internet): " + str(exc)) from exc
        secrets.set(hub.STUDIO_KEY, key)
        self.save_settings(gallery_default="hub", hub_linked_at=int(time.time()))
        return self.setup()

    def save_sms_key(self, key: str) -> dict:
        try:
            sms.save_key(key)
        except sms.SMSError as exc:
            raise StudioError(str(exc)) from exc
        self.save_settings(sms_test_ok_at=0)
        return self.setup()

    def test_sms(self, mobile: str) -> dict:
        number = normalize_mobile(mobile)
        if not number:
            raise StudioError("Your mobile: use the country code, e.g. +1 407 555 0123.")
        self.save_settings(owner_mobile=number)
        text = "LiveFrame ECS test: SMS is connected. — Eleven Creative Studio"
        logf = self.home / "sms-test.log"
        try:
            r = sms.send(number, text, self.settings().get("sms_from") or sms.STUDIO_NUMBER)
        except sms.SMSError as exc:
            sms.log_entry(logf, number, "test", "failed", str(exc))
            raise StudioError(str(exc)) from exc
        sms.log_entry(logf, number, "test", r["status"])
        self.save_settings(sms_test_ok_at=int(time.time()))
        return self.setup()

    # recap --------------------------------------------------------------
    def start_recap(self, slug: str, music: str | None, bpm: float = 120.0, duration: float = 45.0) -> dict:
        ev = self.event(slug)
        track = self.asset_path(music, "music") if music else None
        if self.recaps.get(slug, {}).get("state") == "running":
            return self.recaps[slug]
        out = ev.root / "recap" / f"{ev.slug}_recap.mp4"
        job = self.recaps[slug] = {"state": "running", "started": time.time(), "file": str(out)}

        def work():
            try:
                rep = recap.build(ev.video, out, track, ev.lut, ev.signature_portrait or ev.signature,
                                  float(duration), float(bpm))
                job.update(state="done", report=rep)
            except Exception as exc:  # shown on screen; Levi decides what to do
                job.update(state="error", error=str(exc))

        threading.Thread(target=work, daemon=True).start()
        return job

    # live engine ----------------------------------------------------------
    def route_inbox(self, ev: Event, settle: float = 10.0) -> int:
        """Camera files (FTP inbox, tether folder) → the live event's incoming/."""
        n = 0
        sources = [self.inbox]
        tether = self.settings().get("tether_folder")
        if tether and Path(tether).expanduser().is_dir():
            sources.append(Path(tether).expanduser())
        now = time.time()
        for src_dir in sources:
            for p in sorted(src_dir.rglob("*")):
                if not p.is_file() or p.name.startswith("."):
                    continue
                try:
                    if now - p.stat().st_mtime < settle:
                        continue  # still arriving
                except FileNotFoundError:
                    continue
                dst = ev.incoming / p.name
                if dst.exists():
                    dst = ev.incoming / f"{p.stem}_{int(now * 1000) % 10**8}{p.suffix}"
                shutil.move(str(p), str(dst))
                n += 1
        return n

    def check_internet(self, every: float = 10.0) -> bool:
        if time.time() - self.net.checked < every:
            return self.net.online
        host = urllib.parse.urlparse(self.settings()["hub_url"]).hostname or "hub.elevencreativestudio.com"
        try:
            socket.create_connection((host, 443), timeout=3).close()
            self.net.online = True
        except OSError:
            self.net.online = False
        self.net.checked = time.time()
        return self.net.online

    def tick(self, settle: float = SETTLE, route_settle: float = 10.0, online: bool | None = None) -> dict:
        """One engine cycle: route camera files, treat, pick up decisions, then upload the queue."""
        online = self.check_internet() if online is None else online
        done = {"routed": 0, "treated": 0, "sent": 0}
        if self.camera is not None and self.camera.last_seen and not self.settings().get("camera_ok_at"):
            self.save_settings(camera_ok_at=int(self.camera.last_seen))  # Setup step 1 turns green
        work: list[Event] = []
        with self.lock:
            ev = self.active_event()
            if ev is not None:
                ev.ensure_dirs()
                done["routed"] = self.route_inbox(ev, route_settle)
                led = Ledger(ev.state_db)
                st = pipeline.Stats()
                try:
                    pipeline.ingest(ev, led, st, settle)
                    pipeline.release(ev, led, st)
                finally:
                    led.close()
                done["treated"] = st.treated
            # every event with something queued keeps uploading (also paused / closed ones)
            for e in self.events():
                c = e.get("counters", {})
                if e["status"] in ("live", "paused", "closed") and c.get("queue"):
                    try:
                        qe = self.event(e["slug"])
                    except (StudioError, ConfigError):
                        continue
                    if qe.slug != (ev.slug if ev else None) and qe.approved.is_dir():
                        led = Ledger(qe.state_db)
                        try:
                            pipeline.release(qe, led, pipeline.Stats())
                        finally:
                            led.close()
                    work.append(qe)
        if online:
            for qe in work:
                led = Ledger(qe.state_db)
                st = pipeline.Stats()
                try:
                    pipeline.upload(qe, led, st)
                finally:
                    led.close()
                done["sent"] += st.sent
                if qe.publish_backend == "hub" and not qe.gallery_link and secrets.has(hub.key_name(qe)):
                    self.refresh_gallery(qe.slug)
            self._create_missing_galleries()
            if ev is not None:
                try:
                    if self.auto_notify(self.event(ev.slug)):
                        done["notified"] = 1
                except (StudioError, ConfigError):
                    pass
        return done

    def _create_missing_galleries(self) -> None:
        """Events made while offline (or before the Hub answered) get their gallery as soon as possible."""
        if not hub.studio_linked():
            return
        now = time.time()
        for e in self.events():
            if (e.get("backend") == "hub" and not e.get("hub_key") and e.get("status") in ("draft", "live", "paused")
                    and now - self._gallery_try.get(e["slug"], 0) >= GALLERY_RETRY):
                self.ensure_gallery(e["slug"])

    def start(self, interval: float = 1.5) -> None:
        def loop():
            while not self._stop.is_set():
                try:
                    self.tick()
                except Exception:
                    log.exception("engine cycle failed; trying again")
                self._stop.wait(interval)

        self._thread = threading.Thread(target=loop, daemon=True, name="liveframe-engine")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def state(self) -> dict:
        ev = self.active_event()
        cam = self.camera.as_dict() if self.camera else {"connected": False, "disabled": True}
        return {"camera": cam, "online": self.net.online, "active": ev.slug if ev else "",
                "active_name": ev.name if ev else "", "setup": self.setup(),
                "inbox_waiting": sum(1 for p in self.inbox.rglob("*") if p.is_file() and not p.name.startswith(".")),
                "settings": self.settings(), "recaps": self.recaps,
                "version": __version__, "home": str(self.home)}
