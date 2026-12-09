"""LiveFrame app core: events, the live engine, camera input and Levi's decisions.

The web screen (app.py) is a thin layer over this. Everything lives in the LiveFrame home
folder (~/LiveFrame, or LIVEFRAME_HOME):

    settings.json         Hub address, FTP port, tether folder, active event, setup steps (no secrets)
    looks.json            the Looks (LUT + signatures + style + size), see looks.py
    adjust_presets.json   the quick-fix presets (V2.2), for every event, see adjust.py
    inbox/                where the camera's FTP uploads land (routed to the live event)
    assets/               LUTs (.cube), signature PNGs, licensed tracks (the app copies dropped files here)
    events/<slug>.toml    one file per event (the V1 format + [app] status)
    work/<slug>/          the event's folders (incoming, review, sent, ...) and ledger

One event is live at a time (one camera). Pausing keeps camera files in inbox/ until play.
V2.3: photos added by hand (Add photos, or dropped in Finder in work/<slug>/incoming) enter the same flow
in any open event (draft, live or paused), not only the live one. LiveFrame is photo only: no recap.
Closing stops intake; anything still in the queue keeps uploading until it is empty.
"""
from __future__ import annotations

import json
import logging
import os
import platform
import random
import re
import shutil
import socket
import subprocess
import threading
import time
import tomllib
import urllib.parse
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageOps

from . import __version__, adjust, hub, notify, pipeline, secrets, sms
from .config import (CHANNELS, DEFAULT_HUB_URL, MAX_RECIPIENTS, ConfigError, Event, load_event, normalize_email,
                     normalize_list, normalize_mobile, split_list)
from .looks import LookError, Looks
from .lut import apply_lut
from .state import Ledger, sha1_of
from .treat import render, treat_photo

log = logging.getLogger("liveframe.studio")

STATUSES = ("draft", "live", "paused", "closed")
PHOTO_FOLDERS = ("review", "approved", "ready", "sent", "rejected")
COVER_FOLDERS = ("approved", "ready", "sent")  # approved or in the gallery, already with the Look + signature
COVER_SIZE = 4                                 # photos in an event card's cover (fewer if the event has fewer)
COVER_THUMB = 360                              # cover thumbnails: small, cached in work/<slug>/.thumbs
ASSET_KINDS = {"lut": {".cube"}, "signature": {".png"}, "music": {".m4a", ".mp3", ".wav", ".aac"}}
START_TEMPLATE = ("Hi! Your live photo gallery for {event} is ready: {link} "
                  "New photos will keep arriving during the session. — Eleven Creative Studio. "
                  "Reply STOP to opt out.")
SETTLE = 2.0
RAW_EXT = {".arw", ".srf", ".sr2", ".cr2", ".cr3", ".nef", ".dng", ".raf", ".orf", ".rw2"}
NOTICE_EVERY = 3600.0      # automatic SMS update: at most once an hour, only with new photos
NOTICE_RETRY = 300.0       # a failed automatic SMS is tried again after 5 min
GALLERY_RETRY = 60.0       # a gallery the Hub could not create yet (offline) is tried again every minute
UNDO_HOLD = 5.0            # an approved photo waits this long before it goes to the gallery (Z undoes it)
PREVIEW_EDGE = 1400        # live preview of the quick fix (the saved photo uses the event's size)
NAME_RE = r"[A-Za-z0-9][A-Za-z0-9._-]{0,150}"
SEQ_RE = re.compile(r"^([A-Za-z_]{1,5})(\d{4,6})(?=$|[^0-9])")  # camera file number: DSC01234, _DSC1234, IMG_0042
MAX_GAP = 999              # a bigger jump in the numbers is a new card / counter, not missing photos


class StudioError(ValueError):
    pass


def _changed(p: Path) -> float:
    """Last change of a photo file, also when it was replaced keeping its time (quick fix)."""
    st = p.stat()
    return max(st.st_mtime, st.st_ctime)


_SMALL_LOCKS: dict[str, threading.Lock] = {}
_SMALL_LOCKS_GUARD = threading.Lock()


def _small_jpeg(src: Path, dst: Path, size: int, quality: int, fresh: bool = True) -> Path:
    """Cached small copy of a photo (thumbnails, the quick-fix preview source), with the camera's color profile.

    V2.3.1: the grid can ask for the same thumbnail twice at once (it repaints while a photo is still
    loading). One writer per file (the others wait and reuse it) and a temp name of its own, so a request
    never gets a half-written or missing file (that was the black thumbnail in Rejected). The camera JPEG
    is decoded already reduced (draft), which makes a 24 MP photo several times faster."""
    def ok() -> bool:
        return dst.exists() and (not fresh or dst.stat().st_mtime >= _changed(src))

    if ok():
        return dst
    with _SMALL_LOCKS_GUARD:
        lock = _SMALL_LOCKS.setdefault(str(dst), threading.Lock())
    with lock:
        if ok():
            return dst
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name(f".{threading.get_ident()}.{dst.name}")
        try:
            with Image.open(src) as im:
                icc = im.info.get("icc_profile")
                if im.format == "JPEG":
                    im.draft("RGB", (size, size))  # decodes at 1/2, 1/4 or 1/8, never below the size asked
                im = ImageOps.exif_transpose(im).convert("RGB")
                im.thumbnail((size, size), Image.LANCZOS)
                im.save(tmp, "JPEG", quality=quality, **({"icc_profile": icc} if icc else {}))
            os.replace(tmp, dst)
        finally:
            tmp.unlink(missing_ok=True)
    return dst


def _version(p: Path) -> int:
    return int(_changed(p) * 1000)


def glob_escape(text: str) -> str:
    import glob
    return glob.escape(text)


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:60]


def _toml_value(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, (list, tuple)):  # V2.5: a list of strings (recipients) is a valid TOML array as JSON
        return json.dumps([str(x) for x in v], ensure_ascii=False)
    return json.dumps(str(v), ensure_ascii=False)  # JSON strings are valid TOML basic strings


def write_toml(path: Path, sections: dict[str, dict]) -> None:
    lines = ["# LiveFrame ECS event (written by the app). No passwords or keys here."]
    for name, values in sections.items():
        lines.append(f"\n[{name}]")
        lines += [f"{k} = {_toml_value(v)}" for k, v in values.items() if v is not None and v != "" and v != []]
    tmp = path.with_suffix(".tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.replace(tmp, path)


@dataclass
class Net:
    online: bool = False
    checked: float = 0.0


class Uplink:
    """V2.5: what the screen shows about Mac → gallery: photos waiting, speed and time per photo, so the
    operator sees when the internet is the problem (the camera → Mac side doesn't need internet)."""
    WINDOW = 180.0   # speed over the last 3 minutes of uploads
    SLOW = 8.0       # seconds per photo above which the connection counts as slow

    def __init__(self):
        self.lock = threading.Lock()
        self.recent: list[tuple[float, int, float]] = []  # (when, bytes, seconds) of each photo sent
        self.queue = 0
        self.busy = False
        self.last_ok = 0.0
        self.last_error = ""
        self.last_error_at = 0.0

    def record(self, name: str, size: int, took: float) -> None:
        now = time.time()
        with self.lock:
            self.recent = [r for r in self.recent if now - r[0] < self.WINDOW][-60:] + [(now, size, max(took, 0.01))]
            self.last_ok = now

    def fail(self, error: str) -> None:
        with self.lock:
            self.last_error, self.last_error_at = str(error)[:200], time.time()

    def as_dict(self, online: bool) -> dict:
        now = time.time()
        with self.lock:
            recent = [r for r in self.recent if now - r[0] < self.WINDOW]
        per_photo = sum(r[2] for r in recent) / len(recent) if recent else 0.0
        kbps = (sum(r[1] for r in recent) / 1024) / (sum(r[2] for r in recent) or 1) if recent else 0.0
        failing = self.last_error_at > self.last_ok and now - self.last_error_at < 300
        state = ("offline" if not online else "failing" if failing and self.queue else
                 "slow" if per_photo > self.SLOW else "ok")
        return {"queue": self.queue, "busy": self.busy, "per_photo": round(per_photo, 1),
                "kbps": round(kbps), "eta": round(per_photo * self.queue) if per_photo else 0,
                "last_ok": self.last_ok, "state": state,
                "error": self.last_error if failing else ""}


class Studio:
    def __init__(self, home: Path | None = None):
        self.home = Path(home) if home else secrets.home()
        for d in ("inbox", "assets", "events", "work"):
            (self.home / d).mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.looks = Looks(self.home)
        self.adjust = adjust.Presets(self.home)
        self.undo_hold = UNDO_HOLD
        self._held: dict[tuple[str, str], float] = {}   # approved photo → its review-order time (for undo)
        self._auto_try: dict[str, float] = {}
        self._gallery_try: dict[str, float] = {}
        self.net = Net()
        self.uplink = Uplink()          # V2.5: upload queue and speed for the screen
        self._sender: threading.Thread | None = None
        self.camera = None              # ftpserver.CameraStatus when the FTP server runs
        self._seen: dict[str, tuple[int, float]] = {}  # V2.3: incoming file → (size, first seen) to know it's done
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
                       "owner_mobile", "sms_test_ok_at", "install_id", "hub_linked_at",
                       "email_test_ok_at", "email_test_to"}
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

    # V2.5: photos that didn't arrive ------------------------------------------
    def note_interrupted(self, path: Path) -> None:
        """FTP: the camera's transfer of this file was cut off. Kept in the live event's ledger."""
        ev = self.active_event()
        if ev is None:
            return
        ev.ensure_dirs()
        led = Ledger(ev.state_db)
        try:
            led.add_interrupted(Path(path).name)
        finally:
            led.close()

    def _hidden_file(self, ev: Event) -> Path:
        return ev.root / "missing_hidden.json"

    def missing(self, ev: Event, names: list[str] | None = None, every: bool = False) -> dict:
        """Camera photos that never arrived, from the gaps in the file numbers (DSC00123 … DSC00242) plus the
        transfers the camera started and couldn't finish. The camera sends in order, so a gap is a photo
        it skipped (Wi-Fi lost, a video started). Photos deleted on the camera also leave a gap: the
        operator hides those (hide_missing)."""
        if names is None:
            names = []
            if ev.state_db.exists():
                led = Ledger(ev.state_db)
                try:
                    names = led.source_names()
                    cut = led.interrupted()
                finally:
                    led.close()
            else:
                cut = []
            # originals/ also holds a photo the camera sent twice (same content: no new row in the ledger)
            for folder in [ev.incoming, ev.skipped, ev.originals] + (
                    [self.inbox] if self.settings().get("active") == ev.slug else []):
                if folder.is_dir():
                    names += [p.name for p in folder.rglob("*") if p.is_file() and not p.name.startswith(".")]
        else:
            cut = []
        seen: dict[tuple[str, int], set[int]] = {}
        have_stems = set()
        photo_ext = pipeline.PHOTO_EXT | RAW_EXT  # videos have their own numbers (C0001.MP4) and don't matter here
        for n in names:
            m = SEQ_RE.match(Path(n).name)
            if m and Path(n).suffix.lower() in photo_ext:
                seen.setdefault((m.group(1), len(m.group(2))), set()).add(int(m.group(2)))
                have_stems.add(m.group(1) + m.group(2))
        try:
            hidden = set(json.loads(self._hidden_file(ev).read_text(encoding="utf-8")).get("hidden", []))
        except (FileNotFoundError, ValueError, AttributeError):
            hidden = set()
        lost: dict[tuple[str, int], set[int]] = {}
        for (prefix, width), nums in seen.items():
            order = sorted(nums)
            for lo, hi in zip(order, order[1:]):
                if 1 < hi - lo <= MAX_GAP + 1:
                    lost.setdefault((prefix, width), set()).update(range(lo + 1, hi))
        for n in cut:  # cut off and never sent again (also after the last photo that arrived)
            m = SEQ_RE.match(n)
            if m and Path(n).suffix.lower() in photo_ext and m.group(1) + m.group(2) not in have_stems:
                lost.setdefault((m.group(1), len(m.group(2))), set()).add(int(m.group(2)))
        ranges, total = [], 0
        for (prefix, width), nums in sorted(lost.items()):
            nums = sorted(x for x in nums if f"{prefix}{x:0{width}d}" not in hidden)
            start = prev = None
            for x in nums + [None]:
                if x is not None and prev is not None and x == prev + 1:
                    prev = x
                    continue
                if start is not None:
                    ranges.append({"from": f"{prefix}{start:0{width}d}", "to": f"{prefix}{prev:0{width}d}",
                                   "count": prev - start + 1})
                    total += prev - start + 1
                start = prev = x
        if every:
            return {"count": total, "ranges": ranges, "more_ranges": 0}
        return {"count": total, "ranges": ranges[:20], "more_ranges": max(0, len(ranges) - 20)}

    def hide_missing(self, slug: str) -> dict:
        """The operator deleted these photos on the camera (or doesn't want them): stop listing them."""
        ev = self.event(slug)
        miss = self.missing(ev, every=True)
        f = self._hidden_file(ev)
        try:
            hidden = set(json.loads(f.read_text(encoding="utf-8")).get("hidden", []))
        except (FileNotFoundError, ValueError, AttributeError):
            hidden = set()
        for r in miss["ranges"]:
            m1, m2 = SEQ_RE.match(r["from"]), SEQ_RE.match(r["to"])
            prefix, width = m1.group(1), len(m1.group(2))
            hidden.update(f"{prefix}{x:0{width}d}" for x in range(int(m1.group(2)), int(m2.group(2)) + 1))
        ev.root.mkdir(parents=True, exist_ok=True)
        tmp = f.with_name(".missing_hidden.json.tmp")
        tmp.write_text(json.dumps({"hidden": sorted(hidden)}), encoding="utf-8")
        os.replace(tmp, f)
        return {"hidden": miss["count"], "missing": self.missing(ev)}

    def summary(self, ev: Event) -> dict:
        app = ev.extra.get("app", {})
        return {"slug": ev.slug, "name": ev.name, "client": ev.client, "status": self.status_of(ev),
                "created": app.get("created", 0), "backend": ev.publish_backend,
                "gallery_link": ev.gallery_link, "client_mobile": ev.client_mobile,
                "client_email": ev.client_email, "notice_channel": ev.notice_channel,
                "client_mobiles": list(ev.client_mobiles), "client_emails": list(ev.client_emails),
                "email_ready": self.email_ready(ev),
                "target": ev.publish_target if ev.publish_backend != "hub" else "",
                "curation": ev.curation, "long_edge": ev.long_edge,
                "look": app.get("look", ""), "look_name": app.get("look_name", ""),
                "look_removed": bool(app.get("look")) and not self.looks.exists(app["look"]),  # V2.2.4
                "long_edge_custom": bool(app.get("long_edge_custom")),
                "lut": ev.lut.name if ev.lut else "", "signature": ev.signature.name if ev.signature else "",
                "signature_portrait": ev.signature_portrait.name if ev.signature_portrait else "",
                "signature_mode": ev.signature_mode, "sms_ready": sms.configured(),
                "hub_key": ev.publish_backend == "hub" and secrets.has(hub.key_name(ev)),
                "counters": self.counters(ev), "missing": self.missing(ev), **self.cover(ev)}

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

    # looks (V2.2.4: delete) ------------------------------------------------
    def _event_refs(self) -> list[dict]:
        """Every event's Look, status and treatment files, read straight from its file (so an event that
        doesn't load any more is still counted)."""
        out = []
        for f in (self.home / "events").glob("*.toml"):
            try:
                with open(f, "rb") as fh:
                    raw = tomllib.load(fh)
            except (OSError, ValueError):
                continue
            app, tr = raw.get("app", {}), raw.get("treatment", {})
            files = set()
            for k in ("lut", "signature", "signature_portrait"):
                v = str(tr.get(k) or "")
                if v:
                    p = Path(v).expanduser()
                    files.add(str((p if p.is_absolute() else f.parent / p).resolve()))
            out.append({"slug": f.stem, "name": raw.get("event", {}).get("name") or f.stem,
                        "status": app.get("status", "draft"), "look": app.get("look", ""), "files": files})
        return out

    def look_usage(self, slug: str) -> dict:
        """The events that use this Look: open ones (draft / live / paused) block deleting it."""
        look = self.looks.get(slug)
        users = [{k: e[k] for k in ("slug", "name", "status")} for e in self._event_refs() if e["look"] == slug]
        order = {"live": 0, "paused": 1, "draft": 2}
        return {"slug": slug, "name": look["name"], "builtin": bool(look.get("builtin")),
                "open": sorted([e for e in users if e["status"] != "closed"], key=lambda e: order.get(e["status"], 3)),
                "closed": [e for e in users if e["status"] == "closed"]}

    def delete_look(self, slug: str) -> dict:
        """Deletes a Look and its files in assets/, except files another Look or an event still uses.

        A Look in use by an open event (draft, live, paused) can't be deleted. Closed events keep their
        photos and their treatment as they are; the screen shows "Look removed" in place of the name."""
        with self.lock:
            use = self.look_usage(slug)
            if use["open"]:
                names = ", ".join(f"{e['name']} ({e['status']})" for e in use["open"])
                raise StudioError(f"“{use['name']}” is the Look of {names}. Switch the event to another Look "
                                  "(Edit) or close it, then delete the Look.")
            look = self.looks.get(slug)
            self.looks.delete(slug)
            keep = {x.get(k) for x in self.looks.all() for k in ("lut", "signature", "signature_portrait")}
            used_by_events = set().union(set(), *(e["files"] for e in self._event_refs()))
            removed, kept = [], []
            for k in ("lut", "signature", "signature_portrait"):
                name = look.get(k)
                if not name or name in removed or name in kept:
                    continue
                p = self.home / "assets" / name
                if name in keep or str(p.resolve()) in used_by_events:
                    kept.append(name)
                elif p.is_file():
                    p.unlink()
                    removed.append(name)
            log.info("look %s deleted (files removed: %s, kept: %s)", slug, removed, kept)
            return {"deleted": slug, "name": look["name"], "removed_files": removed, "kept_files": kept,
                    "looks_left": len(self.looks.all())}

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
                while self.event_file(slug).exists() or (self.home / "work" / slug).exists():
                    slug, n = f"{base}-{n}", n + 1  # V2.3: photos kept from a deleted event never mix in
                app = {"status": "draft", "created": int(time.time())}
            else:
                old = self.event(slug)
                app = dict(old.extra.get("app", {}))
            backend = data.get("backend") or (old.publish_backend if old else "") or \
                self.settings().get("gallery_default") or "hub"
            if backend not in ("hub", "folder", "rclone"):
                raise StudioError("Unknown gallery type.")
            look_slug = str(data.get("look") or "").strip()
            kept = False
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
            elif old is not None and not any(data.get(k) for k in ("lut", "signature", "signature_portrait",
                                                                    "signature_mode")):
                # V2.2.4: editing without picking a Look (its Look was deleted, or the event is from before
                # Looks) keeps the treatment the event already has.
                mode, lut, sig, sig_p = old.signature_mode, old.lut, old.signature, old.signature_portrait
                look_edge, kept = old.long_edge, True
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
            if not (kept and not raw_edge):  # V2.2.4: kept treatment keeps its size flag too
                app["long_edge_custom"] = bool(raw_edge) and long_edge != look_edge
            # V2.5: one or more mobiles / emails (a list, or one text with commas / new lines)
            if "client_mobiles" in data:
                raw_mobiles = split_list(data.get("client_mobiles"))
            else:  # as before V2.5: a form without the mobile field clears it
                raw_mobiles = split_list(data.get("client_mobile", data.get("client_whatsapp", "")))
            bad = [m for m in raw_mobiles if not normalize_mobile(m)]
            if bad:
                raise StudioError(f"Mobile {bad[0]}: use the country code, e.g. +1 407 555 0123.")
            mobiles = normalize_list(raw_mobiles, normalize_mobile)
            if len(raw_mobiles) > MAX_RECIPIENTS:
                raise StudioError(f"Up to {MAX_RECIPIENTS} mobiles per event.")
            channel = str(data.get("notice_channel") or (old.notice_channel if old else "") or "sms")
            if channel not in CHANNELS:
                raise StudioError("Unknown way to notify the client.")
            if "client_emails" in data:
                raw_emails = split_list(data.get("client_emails"))
            elif "client_email" in data:
                raw_emails = split_list(data.get("client_email"))
            else:
                raw_emails = list(old.client_emails) if old else []
            bad = [m for m in raw_emails if not normalize_email(m)]
            if bad:
                raise StudioError(f"Email {bad[0]}: that doesn't look like an email address (name@example.com).")
            if len(raw_emails) > MAX_RECIPIENTS:
                raise StudioError(f"Up to {MAX_RECIPIENTS} emails per event.")
            emails = normalize_list(raw_emails, normalize_email)
            if channel != "sms" and not emails:
                raise StudioError("Add the client's email, or choose SMS to notify the client.")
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
                "notice": {"client_mobile": mobiles[0] if mobiles else "", "client_email": emails[0] if emails else "",
                           "client_mobiles": mobiles, "client_emails": emails, "channel": channel},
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

    # V2.3: delete an event ----------------------------------------------------
    def delete_event(self, slug: str, gallery: bool = False, files: bool = False, confirm: str = "") -> dict:
        """Removes the event from the app. By default the client's Hub gallery (and the photos in it) stays
        online and the photos stay on this Mac (work/<slug>). Optional, with the event name typed again:
        gallery=True deletes the Hub gallery (the link stops working), files=True deletes the photos here.
        A live or paused event has to be closed first."""
        ev = self.event(slug)
        status = self.status_of(ev)
        if status in ("live", "paused"):
            raise StudioError("Close this event first (Close event), then delete it.")
        if (gallery or files) and confirm.strip().lower() != ev.name.strip().lower():
            raise StudioError("Type the event name to confirm.")
        out = {"slug": slug, "name": ev.name, "gallery_deleted": False, "files_deleted": False}
        if gallery and ev.publish_backend == "hub" and secrets.has(hub.key_name(ev)):
            try:
                hub.delete_gallery(ev)  # first: if the Hub refuses, nothing else is deleted
            except hub.HubError as exc:
                raise StudioError(str(exc)) from exc
            out["gallery_deleted"] = True
        elif gallery and ev.publish_backend != "hub":
            out["gallery_note"] = "Drive folder galleries are not deleted by the app: delete the folder in Drive."
        with self.lock:
            self.event_file(slug).unlink(missing_ok=True)
            if self.settings().get("active") == slug:
                self.save_settings(active="")
            if out["gallery_deleted"]:
                secrets.delete(hub.key_name(ev))
            if files and ev.root.resolve().is_relative_to((self.home / "work").resolve()) and ev.root.is_dir():
                shutil.rmtree(ev.root, ignore_errors=True)
                out["files_deleted"] = True
            for k in [k for k in self._held if k[0] == slug]:
                self._held.pop(k, None)
        return out

    # V2.3: photos from another camera -------------------------------------------
    def photo_folder(self, slug: str) -> Path:
        """The folder the app watches for this event (Add photos → Show in Finder). Anything dropped here
        goes through the same flow as the camera's FTP photos (Review → Look → gallery → hourly notice)."""
        ev = self.event(slug)
        if self.status_of(ev) == "closed":
            raise StudioError("This event is closed: photos can't be added.")
        ev.ensure_dirs()
        return ev.incoming

    def add_photo(self, slug: str, name: str, data: bytes) -> dict:
        """One file from the Add photos box → the event's watched folder (copied whole, then picked up)."""
        folder = self.photo_folder(slug)
        name = Path(str(name or "")).name
        ext = Path(name).suffix.lower()
        if ext not in pipeline.PHOTO_EXT:
            kind = "RAW" if ext in RAW_EXT else "HEIC" if ext in (".heic", ".heif") else (ext.upper().strip(".") or "that file")
            raise StudioError(f"{name}: only JPEG photos. Export the {kind} as JPEG first.")
        if not data[:3] == b"\xff\xd8\xff":
            raise StudioError(f"{name}: that's not a JPEG photo.")
        stem = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(name).stem).strip("._") or "photo"
        dst, n = folder / f"{stem}.jpg", 2
        while dst.exists():
            dst, n = folder / f"{stem}_{n}.jpg", n + 1
        tmp = folder / f".{dst.name}.part"
        tmp.write_bytes(data)
        now = time.time() - 60  # ready at once: it's whole
        os.utime(tmp, (now, now))
        os.replace(tmp, dst)
        return {"name": dst.name, "status": self.status_of(self.event(slug))}

    def open_photo_folder(self, slug: str) -> dict:
        folder = self.photo_folder(slug)
        if platform.system() == "Darwin":
            subprocess.run(["open", str(folder)], check=False)
            return {"opened": True, "folder": str(folder)}
        return {"opened": False, "folder": str(folder)}

    def _settle_incoming(self, ev: Event) -> bool:
        """Files dropped in Finder keep the camera's old date, so "settled" is judged by the size: a file
        counts as new (date set to now) when first seen or while it still grows. True if any file waits."""
        waiting = False
        try:
            files = [p for p in ev.incoming.rglob("*") if p.is_file() and not p.name.startswith(".")]
        except OSError:
            return False
        now = time.time()
        for p in files:
            waiting = True
            try:
                size = p.stat().st_size
            except OSError:
                continue
            key = str(p)
            prev = self._seen.get(key)
            if prev is None or prev[0] != size:
                self._seen[key] = (size, now)
                try:
                    old = now - p.stat().st_mtime > 120  # an old camera date (Finder copy), not the FTP inbox
                except OSError:
                    continue
                if prev is not None or old:
                    os.utime(p, (now, now))
        for key in [k for k in self._seen if not Path(k).exists()]:
            self._seen.pop(key, None)
        return waiting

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
        return [{"name": p.name, "at": p.stat().st_mtime, "v": _version(p)} for p in files[:limit]]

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
        thumb = self.event(slug).root / ".thumbs" / f"{size}c_{name}"  # V2.3 "c": keeps the color profile
        return _small_jpeg(src, thumb, size, 86)

    # event card cover (V2.2.1) ----------------------------------------------
    def _cover_pool(self, ev: Event) -> list[str]:
        """Names of the event's approved / sent photos (never review or rejected)."""
        out = []
        for folder in COVER_FOLDERS:
            d = getattr(ev, folder)
            if d.is_dir():
                out += [p.name for p in d.iterdir() if p.is_file() and not p.name.startswith(".")
                        and p.suffix.lower() in (".jpg", ".jpeg")]
        return sorted(set(out))

    def cover(self, ev: Event, shuffle: bool = False) -> dict:
        """The card cover: up to 4 photos drawn at random once and kept in work/<slug>/cover.json,
        so the cover stays the same every time the list opens. A photo that left the pool is replaced;
        an event with fewer than 4 photos gets more as they are approved. shuffle=True draws again."""
        pool = self._cover_pool(ev)
        f = ev.root / "cover.json"
        try:
            kept = json.loads(f.read_text(encoding="utf-8")).get("photos", [])
        except (FileNotFoundError, ValueError, AttributeError):
            kept = []
        have = set(pool)
        chosen = [n for n in kept if isinstance(n, str) and n in have][:COVER_SIZE]
        want = min(COVER_SIZE, len(pool))
        if shuffle and pool:
            prev = set(chosen)
            chosen = random.sample(pool, want)
            if len(pool) > want:  # a different set when there is one
                for _ in range(5):
                    if set(chosen) != prev:
                        break
                    chosen = random.sample(pool, want)
        elif len(chosen) < want:
            rest = [n for n in pool if n not in chosen]
            chosen += random.sample(rest, want - len(chosen))
        if chosen != kept and ev.root.is_dir():
            tmp = f.with_name(".cover.json.tmp")
            tmp.write_text(json.dumps({"photos": chosen}), encoding="utf-8")
            os.replace(tmp, f)
        return {"cover": chosen, "cover_pool": len(pool)}

    def shuffle_cover(self, slug: str) -> dict:
        with self.lock:
            return self.cover(self.event(slug), shuffle=True)

    def cover_thumb(self, slug: str, name: str) -> Path | None:
        """Small cached thumbnail of a cover photo (only approved / sent photos)."""
        if not re.fullmatch(NAME_RE, name or ""):
            return None
        ev = self.event(slug)
        if not any((getattr(ev, folder) / name).is_file() for folder in COVER_FOLDERS):
            return None
        return self.thumbnail(slug, name, COVER_THUMB)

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
                st = src.stat()
                os.replace(src, dest / n)
                if decision == "approve":
                    # the clock for the undo window (pipeline.release waits undo_hold seconds)
                    self._held[(slug, n)] = st.st_mtime
                    now = time.time()
                    os.utime(dest / n, (now, now))
                moved.append(n)
        return {"moved": moved, "missing": missing, "counters": self.counters(ev)}

    def undo(self, slug: str, name: str) -> dict:
        """Z: an approved photo still waiting (undo_hold) or a rejected one goes back to review."""
        ev = self.event(slug)
        if not re.fullmatch(NAME_RE, name or ""):
            raise StudioError("unknown photo")
        with self.lock:
            src = next((d / name for d in (ev.approved, ev.rejected) if (d / name).is_file()), None)
            if src is None:
                raise StudioError("Too late to undo: the photo is already on its way to the gallery."
                                  if self.find_photo(slug, name) else "unknown photo")
            ev.review.mkdir(parents=True, exist_ok=True)
            os.replace(src, ev.review / name)
            t = self._held.pop((slug, name), None)
            if t:
                os.utime(ev.review / name, (t, t))  # back to its place in the review order
            led = Ledger(ev.state_db)
            try:
                row = led.by_output(name)
                if row and row[1] == "rejected":
                    led.set_status(row[0], "review")
            finally:
                led.close()
        return {"name": name, "counters": self.counters(ev)}

    # quick fix (V2.2) ------------------------------------------------------------
    def _original(self, ev: Event, led: Ledger, name: str) -> Path:
        """The camera JPEG behind a treated photo (kept in originals/)."""
        e = led.get_edit(name)
        if e and e.get("original"):
            p = ev.root / e["original"]
            if p.is_file():
                return p
        row = led.by_output(name)  # photos from before V2.2: find it by name, check by content
        if row:
            info = led.get(row[0])
            src = info[1] if info else ""
            stem, suf = Path(src).stem, Path(src).suffix
            cands = [ev.originals / src] + sorted(ev.originals.glob(f"{glob_escape(stem)}_*{glob_escape(suf)}"))
            for c in cands:
                if c.is_file() and sha1_of(c) == row[0]:
                    led.set_edit(name, str(c.relative_to(ev.root)))
                    return c
        raise StudioError("The camera original of this photo is not on this Mac, so it can't be adjusted.")

    def focus_photo(self, slug: str, name: str) -> Path | None:
        """The camera JPEG at full size, for the 100% focus check in the review box (V2.2.2).
        Falls back to the treated photo when the original is not on this Mac."""
        found = self.find_photo(slug, name)
        if found is None:
            return None
        ev = self.event(slug)
        led = Ledger(ev.state_db)
        try:
            return self._original(ev, led, name)
        except StudioError:
            return found
        finally:
            led.close()

    def before_photo(self, slug: str, name: str) -> Path | None:
        """V2.2.3 Before / After: the camera original (no adjustment, no Look, no signature), screen size.
        Only to look at; it never changes what gets approved. None when the original isn't on this Mac."""
        if self.find_photo(slug, name) is None:
            return None
        try:
            return self._small_original(self.event(slug), name)
        except StudioError:
            return None

    def _editable(self, ev: Event, name: str) -> Path:
        if not re.fullmatch(NAME_RE, name or ""):
            raise StudioError("unknown photo")
        for d in (ev.review, ev.rejected):
            if (d / name).is_file():
                return d / name
        raise StudioError("Only photos waiting for review (or rejected) can be adjusted.")

    def _small_original(self, ev: Event, name: str) -> Path:
        cache = ev.root / ".thumbs" / f"src{PREVIEW_EDGE}c_{name}"  # V2.3 "c": with the camera's color profile
        if not cache.exists():
            led = Ledger(ev.state_db)
            try:
                orig = self._original(ev, led, name)
            finally:
                led.close()
            _small_jpeg(orig, cache, PREVIEW_EDGE, 92, fresh=False)  # V2.3: same colors
        return cache

    def edit_info(self, slug: str, name: str) -> dict:
        ev = self.event(slug)
        led = Ledger(ev.state_db)
        try:
            e = led.get_edit(name) or {}
        finally:
            led.close()
        try:
            self._editable(ev, name)
            editable = True
        except StudioError:
            editable = False
        return {"name": name, "adjust": adjust.clean(e.get("adjust")), "preset": e.get("preset", ""),
                "editable": editable}

    def auto_adjust(self, slug: str, name: str) -> dict:
        ev = self.event(slug)
        self._editable(ev, name)
        lut = ev.lut
        with Image.open(self._small_original(ev, name)) as im:
            # V2.5: measured with the event's Look, so Auto and the LUT never add up
            return {"adjust": adjust.auto(im, look=(lambda x: apply_lut(x, lut)) if lut else None)}

    def adjust_preview(self, slug: str, name: str, values: dict) -> bytes:
        """The photo with these slider values, Look and signature, small and fast (not saved)."""
        import io
        ev = self.event(slug)
        self._editable(ev, name)
        with Image.open(self._small_original(ev, name)) as im:
            icc = im.info.get("icc_profile")
            out = render(im, ev, values, long_edge=PREVIEW_EDGE)
        buf = io.BytesIO()
        # V2.3 faithful viewer: the same render as the export (adjustment → Look → size → signature),
        # with the camera's color profile, so the screen shows what the client gets
        out.save(buf, "JPEG", quality=88, **({"icc_profile": icc} if icc else {}))
        return buf.getvalue()

    def adjust_photo(self, slug: str, name: str, values: dict, preset: str = "") -> dict:
        """Treats the photo again from the camera original with these values (same name, same place)."""
        ev = self.event(slug)
        values = adjust.clean(values)
        self._editable(ev, name)
        led = Ledger(ev.state_db)
        try:
            orig = self._original(ev, led, name)
        finally:
            led.close()
        tmp = ev.review / f".{name}.adjust.jpg"
        treat_photo(orig, tmp, ev, values)
        with self.lock:
            try:
                dst = self._editable(ev, name)
            except StudioError:
                tmp.unlink(missing_ok=True)  # approved meanwhile: it keeps the version Levi approved
                raise
            st = dst.stat()
            os.replace(tmp, dst)
            os.utime(dst, (st.st_atime, st.st_mtime))  # keeps its place in the review order
            led = Ledger(ev.state_db)
            try:
                led.set_edit(name, adjust=values, preset=str(preset or "")[:40] if not adjust.is_neutral(values) else "")
            finally:
                led.close()
        return {"name": name, "v": _version(dst), "adjust": values}

    # client SMS (Quo) ----------------------------------------------------------
    def sms_log(self, slug: str, limit: int = 50) -> list[dict]:
        return sms.read_log(self.event(slug).root / "sms.log", limit)

    def email_ready(self, ev: Event) -> bool:
        """Email goes out through the Hub: the event's gallery key or the app's Hub connection."""
        return (ev.publish_backend == "hub" and secrets.has(hub.key_name(ev))) or hub.studio_linked()

    def _channels(self, ev: Event) -> list[str]:
        return ["sms", "email"] if ev.notice_channel == "both" else [ev.notice_channel or "sms"]

    def send_sms(self, slug: str, kind: str = "update", auto: bool = False, only: list | None = None) -> dict:
        """Client notice by the event's channel(s) (V2.2.3: SMS, email or both; name kept from V2.1).
        kind = start (gallery link, at the beginning) | update (+N new photos since the last notice).
        V2.5: goes to every mobile / email of the event; only = just these recipients (a number or email added
        during the event gets the gallery link), and then the hourly clock is not touched.
        Returns {"count", "message", "sent", "log", "channels", "to"}; count 0 + sent False = nothing new to tell.
        Sent when at least one recipient got it; one that failed is in the log (and in "errors")."""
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
        channels = self._channels(ev)
        if "sms" in channels and not ev.client_mobiles:
            if channels == ["sms"]:
                raise StudioError("Add the client's mobile (Edit event) to send SMS.")
            channels.remove("sms")
        if "email" in channels and not ev.client_emails:
            raise StudioError("Add the client's email (Edit event) to send email.")
        wanted = {str(x).strip().lower() for x in only} if only else None
        if wanted is not None:
            wanted |= {normalize_mobile(x) for x in only if normalize_mobile(x)}
        targets = [(ch, to) for ch in channels
                   for to in (ev.client_mobiles if ch == "sms" else ev.client_emails)
                   if wanted is None or to.lower() in wanted]
        if not targets:
            raise StudioError("Nobody to send to: check the mobiles and emails of the event (Edit).")
        logf = ev.root / "sms.log"
        tag = kind + (" (auto)" if auto else "")
        led = Ledger(ev.state_db)
        try:
            if kind == "start":
                count, msg = 0, START_TEMPLATE.format(event=ev.name, link=ev.gallery_link)
            else:
                n = notify.build(ev, led)
                if n is None:
                    return {"count": 0, "message": "", "sent": False, "log": sms.read_log(logf, 20),
                            "channels": [], "to": []}
                count, msg = n.count, n.message
            done, errors, reached = [], [], []
            for ch, to in targets:
                try:
                    if ch == "sms":
                        r = sms.send(to, msg, self.settings().get("sms_from") or sms.STUDIO_NUMBER)
                        status = r["status"]
                    else:
                        r = hub.send_email(ev, kind, to, count)
                        if not r.get("sent"):
                            raise hub.HubError(str(r.get("reason") or "the Hub could not send the email"))
                        status = "sent"
                except (sms.SMSError, hub.HubError) as exc:
                    sms.log_entry(logf, to, tag, "failed", str(exc), count, channel=ch)
                    errors.append(f"{'SMS' if ch == 'sms' else 'Email'} {to}: {exc}")
                    continue
                sms.log_entry(logf, to, tag, status, "", count, channel=ch)
                if ch not in done:
                    done.append(ch)
                reached.append(to)
            if not done:
                raise StudioError(" · ".join(errors) or "Nothing was sent.")
            # the gallery-link notice also starts the clock for the first hourly update
            if wanted is None:
                led.record_notice(count, msg)
        finally:
            led.close()
        return {"count": count, "message": msg, "sent": True, "log": sms.read_log(logf, 20),
                "channels": done, "errors": errors, "to": reached}

    def can_notify(self, ev: Event) -> bool:
        chans = self._channels(ev)
        sms_ok = "sms" in chans and bool(ev.client_mobiles) and sms.configured()
        email_ok = "email" in chans and bool(ev.client_emails) and self.email_ready(ev)
        return sms_ok or email_ok

    def auto_notify(self, ev: Event, now: float | None = None) -> dict | None:
        """Hourly notice for the live event (SMS and/or email): only with new approved photos in the gallery."""
        now = time.time() if now is None else now
        if not (ev.gallery_link and self.can_notify(ev)):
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
            log.warning("hourly notice failed (%s); trying again in 5 min", exc)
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
            "email_ready": linked, "email_test_ok_at": s.get("email_test_ok_at", 0),
            "email_test_to": s.get("email_test_to", ""),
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

    def test_email(self) -> dict:
        """Setup → Notices → Send test email: the Hub sends it to the studio inbox (Levi)."""
        logf = self.home / "sms-test.log"
        try:
            r = hub.test_email(self.settings()["hub_url"])
            if not r.get("sent"):
                raise hub.HubError(str(r.get("reason") or "the Hub could not send the email"))
        except hub.HubError as exc:
            sms.log_entry(logf, "studio", "test", "failed", str(exc), channel="email")
            raise StudioError(str(exc)) from exc
        sms.log_entry(logf, str(r.get("to", "")), "test", "sent", channel="email")
        self.save_settings(email_test_ok_at=int(time.time()), email_test_to=str(r.get("to", "")))
        return self.setup()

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
        """One full cycle (tests, CLI): the local part, then the internet part. The app runs them in two
        threads (V2.5), so a slow upload never holds up the camera → Mac side."""
        done = self.local_tick(settle, route_settle)
        done.update(self.send_tick(online))
        return done

    def local_tick(self, settle: float = SETTLE, route_settle: float = 10.0) -> dict:
        """Camera → Mac, no internet needed: route camera files, treat them, pick up Levi's decisions."""
        done = {"routed": 0, "treated": 0}
        if self.camera is not None and self.camera.last_seen and not self.settings().get("camera_ok_at"):
            self.save_settings(camera_ok_at=int(self.camera.last_seen))  # Setup step 1 turns green
        with self.lock:
            ev = self.active_event()
            if ev is not None:
                ev.ensure_dirs()
                done["routed"] = self.route_inbox(ev, route_settle)
                self._settle_incoming(ev)
                led = Ledger(ev.state_db)
                st = pipeline.Stats()
                try:
                    pipeline.ingest(ev, led, st, settle)
                    pipeline.release(ev, led, st, self.undo_hold)
                finally:
                    led.close()
                done["treated"] = st.treated
            # V2.3: photos added by hand to another open event (draft / paused) get treated too
            for f in (self.home / "events").glob("*.toml"):
                if ev is not None and f.stem == ev.slug:
                    continue
                try:
                    oe = load_event(f)
                except (ConfigError, OSError, ValueError):
                    continue
                if self.status_of(oe) in ("draft", "paused") and oe.incoming.is_dir() and self._settle_incoming(oe):
                    oe.ensure_dirs()
                    led = Ledger(oe.state_db)
                    st = pipeline.Stats()
                    try:
                        pipeline.ingest(oe, led, st, settle)
                    finally:
                        led.close()
                    done["treated"] += st.treated
        return done

    def _queued(self) -> list[Event]:
        """Events with photos on their way to the gallery (live, paused or closed), with their approvals
        picked up (the live event's are picked up by local_tick)."""
        out, total = [], 0
        with self.lock:
            active = self.settings()["active"]
            for f in (self.home / "events").glob("*.toml"):
                try:
                    qe = load_event(f)
                except (ConfigError, OSError, ValueError):
                    continue
                status = self.status_of(qe)
                if status not in ("live", "paused", "closed"):
                    continue
                if qe.slug != active and qe.approved.is_dir() and qe.state_db.exists():
                    led = Ledger(qe.state_db)
                    try:
                        pipeline.release(qe, led, pipeline.Stats(), self.undo_hold)
                    finally:
                        led.close()
                n = self.counters(qe)["queue"]
                if n:
                    out.append(qe)
                    total += n
        self.uplink.queue = total
        return out

    def send_tick(self, online: bool | None = None) -> dict:
        """The internet part: approved photos → gallery, galleries still to create, the hourly notice."""
        online = self.check_internet() if online is None else online
        done = {"sent": 0}
        work = self._queued()
        if online:
            for qe in work:
                led = Ledger(qe.state_db)
                st = pipeline.Stats()
                self.uplink.busy = True
                try:
                    pipeline.upload(qe, led, st, on_sent=self.uplink.record, stop=self._stop.is_set)
                finally:
                    self.uplink.busy = False
                    led.close()
                done["sent"] += st.sent
                if st.retrying:
                    self.uplink.fail(st.errors[-1] if st.errors else "")
                if qe.publish_backend == "hub" and not qe.gallery_link and secrets.has(hub.key_name(qe)):
                    self.refresh_gallery(qe.slug)
            if done["sent"]:
                self._queued()  # the number on screen follows right away
            self._create_missing_galleries()
            ev = self.active_event()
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
        """Two loops (V2.5): camera → Mac (never waits on the internet) and Mac → gallery / SMS."""
        def loop(fn, name):
            while not self._stop.is_set():
                try:
                    fn()
                except Exception:
                    log.exception("%s cycle failed; trying again", name)
                self._stop.wait(interval)

        self._thread = threading.Thread(target=loop, args=(self.local_tick, "engine"), daemon=True,
                                        name="liveframe-engine")
        self._thread.start()
        self._sender = threading.Thread(target=loop, args=(self.send_tick, "upload"), daemon=True,
                                        name="liveframe-upload")
        self._sender.start()

    def stop(self) -> None:
        self._stop.set()

    def state(self) -> dict:
        ev = self.active_event()
        cam = self.camera.as_dict() if self.camera else {"connected": False, "disabled": True}
        return {"camera": cam, "online": self.net.online, "upload": self.uplink.as_dict(self.net.online),
                "active": ev.slug if ev else "",
                "active_name": ev.name if ev else "", "setup": self.setup(),
                "inbox_waiting": sum(1 for p in self.inbox.rglob("*") if p.is_file() and not p.name.startswith(".")),
                "settings": self.settings(),
                "version": __version__, "home": str(self.home)}
