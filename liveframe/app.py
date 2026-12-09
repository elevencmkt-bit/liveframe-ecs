"""LiveFrame ECS app: a local screen in the browser over the live engine.

    python3 -m liveframe app            → http://127.0.0.1:8711 (opens by itself)

Works offline: the screen, the camera FTP and treatment run on the Mac; only the gallery
upload needs internet, and it waits in the queue while there is none.
The screen listens on 127.0.0.1 only. The FTP server listens on the network (the camera's side).
"""
from __future__ import annotations

import json
import logging
import mimetypes
import re
import threading
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from . import __version__
from .adjust import SLIDERS, AdjustError
from .config import ConfigError
from .livetake import LiveTake, LiveTakeError
from .ftpserver import FTP_USER, CameraFTP, ftp_password
from .looks import LookError
from .studio import Studio, StudioError

MAX_ASSET = 60 * 1024 * 1024  # a 65-point .cube is ~10 MB; signature PNGs a few MB
MAX_PHOTO = 80 * 1024 * 1024  # V2.3 Add photos: one JPEG (a 60 MP JPEG is ~30 MB)

log = logging.getLogger("liveframe.app")
WEB = Path(__file__).parent / "web"
LOCAL_HOSTS = {"127.0.0.1", "localhost"}


def make_handler(studio: Studio, ftp: CameraFTP | None = None):
    lt = getattr(studio, "livetake", None)
    if lt is None:  # V2.4: LiveTake (short video) lives next to the photo engine
        lt = studio.livetake = LiveTake(studio)

    class Handler(BaseHTTPRequestHandler):
        server_version = "LiveFrame"

        def log_message(self, fmt, *args):  # quiet; errors still go to the log
            log.debug(fmt, *args)

        # helpers ------------------------------------------------------
        def _host_ok(self) -> bool:
            # DNS-rebinding guard: only answer to the Mac itself
            host = (self.headers.get("host") or "").rsplit(":", 1)[0].strip("[]")
            return host in LOCAL_HOSTS

        def _send(self, code: int, body: bytes, ctype: str, extra: dict | None = None):
            self.send_response(code)
            self.send_header("content-type", ctype)
            self.send_header("content-length", str(len(body)))
            self.send_header("cache-control", "no-store")
            self.send_header("x-content-type-options", "nosniff")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, data, code: int = 200):
            self._send(code, json.dumps(data, ensure_ascii=False).encode(), "application/json; charset=utf-8")

        def _file(self, path: Path, ctype: str | None = None, cache: bool = False):
            data = path.read_bytes()
            self._send(200, data, ctype or mimetypes.guess_type(path.name)[0] or "application/octet-stream",
                       {"cache-control": "private, max-age=300"} if cache else None)

        def _video(self, path: Path):
            """An mp4 with byte ranges (Safari's video player asks for them)."""
            size = path.stat().st_size
            rng = re.match(r"bytes=(\d*)-(\d*)$", self.headers.get("range") or "")
            start, end = 0, size - 1
            if rng and (rng.group(1) or rng.group(2)):
                if rng.group(1):
                    start = int(rng.group(1))
                    end = min(int(rng.group(2)), size - 1) if rng.group(2) else size - 1
                else:
                    start = max(0, size - int(rng.group(2)))
                if start > end or start >= size:
                    return self._send(416, b"", "video/mp4", {"content-range": f"bytes */{size}"})
            with open(path, "rb") as fh:
                fh.seek(start)
                data = fh.read(end - start + 1)
            extra = {"accept-ranges": "bytes"}
            if rng:
                extra["content-range"] = f"bytes {start}-{end}/{size}"
            return self._send(206 if rng else 200, data, "video/mp4", extra)

        def _body(self) -> dict:
            n = int(self.headers.get("content-length") or 0)
            if n > 1_000_000:
                raise StudioError("request too large")
            raw = self.rfile.read(n) if n else b"{}"
            try:
                data = json.loads(raw or b"{}")
            except ValueError as exc:
                raise StudioError("bad JSON") from exc
            if not isinstance(data, dict):
                raise StudioError("bad JSON")
            return data

        # routes -------------------------------------------------------
        def do_GET(self):
            if not self._host_ok():
                return self._json({"error": "forbidden"}, 403)
            u = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            parts = [p for p in u.path.split("/") if p]
            try:
                if u.path in ("/", "/index.html"):
                    return self._file(WEB / "index.html", "text/html; charset=utf-8")
                if u.path == "/api/state":
                    st = studio.state()
                    if ftp:
                        st["ftp"] = {"port": ftp.port, "user": FTP_USER}
                    return self._json(st)
                if u.path == "/api/events":
                    return self._json({"events": studio.events(), "presets": studio.presets(),
                                       "assets": studio.assets()})
                if u.path == "/api/looks":
                    return self._json({"looks": studio.looks.all(), "assets": studio.assets()})
                if u.path == "/api/adjust":
                    return self._json({**studio.adjust.all(), "sliders": SLIDERS})
                if len(parts) == 3 and parts[0] == "adjust-preview":
                    jpg = studio.adjust_preview(parts[1], parts[2], q)
                    return self._send(200, jpg, "image/jpeg")
                if len(parts) == 4 and parts[:2] == ["api", "events"] and parts[3] in ("edit", "auto"):
                    fn = studio.edit_info if parts[3] == "edit" else studio.auto_adjust
                    return self._json(fn(parts[2], q.get("name", "")))
                if u.path == "/api/setup":
                    return self._json(studio.setup())
                if u.path == "/look-preview":
                    f = studio.looks.preview(q, q.get("orient", "h"), q.get("which", "after"))
                    return self._file(f, "image/jpeg", cache=True)
                if len(parts) == 4 and parts[:2] == ["api", "looks"] and parts[3] == "usage":
                    return self._json(studio.look_usage(parts[2]))  # V2.2.4: which events use it
                if len(parts) == 2 and parts[0] == "look-thumb":
                    return self._file(studio.looks.thumb(parts[1]), "image/jpeg", cache=True)
                if len(parts) == 4 and parts[:2] == ["api", "events"] and parts[3] == "sms":
                    return self._json({"log": studio.sms_log(parts[2])})
                if u.path == "/api/camera-setup":
                    # Shown on demand for the one-time camera setup; local screen only.
                    return self._json({"user": FTP_USER, "password": ftp_password(),
                                       "port": ftp.port if ftp else None, "addresses": _lan_addresses()})
                if len(parts) == 3 and parts[:2] == ["api", "events"]:
                    return self._json(studio.summary(studio.event(parts[2])))
                if len(parts) == 4 and parts[:2] == ["api", "events"] and parts[3] == "photos":
                    return self._json({"photos": studio.photos(parts[2], q.get("folder", "review"))})
                if len(parts) == 3 and parts[0] == "thumb":
                    t = studio.thumbnail(parts[1], parts[2], int(q.get("s", 480)))
                    return self._file(t, "image/jpeg", cache=True) if t else self._json({"error": "not found"}, 404)
                if len(parts) == 3 and parts[0] == "cover":
                    t = studio.cover_thumb(parts[1], parts[2])
                    return self._file(t, "image/jpeg", cache=True) if t else self._json({"error": "not found"}, 404)
                if len(parts) == 3 and parts[0] == "original":
                    p = studio.focus_photo(parts[1], parts[2])
                    return self._file(p, "image/jpeg") if p else self._json({"error": "not found"}, 404)
                if len(parts) == 3 and parts[0] == "before":
                    p = studio.before_photo(parts[1], parts[2])  # V2.2.3 Before / After: camera original, no Look
                    return self._file(p, "image/jpeg", cache=True) if p else self._json({"error": "not found"}, 404)
                if len(parts) == 4 and parts[:2] == ["api", "events"] and parts[3] == "livetake":
                    return self._json(lt.info(parts[2]))  # V2.4 LiveTake
                if len(parts) == 3 and parts[0] == "livetake" and parts[2] in ("preview.mp4", "final.mp4"):
                    v = lt.video(parts[1], parts[2][:-4])
                    return self._video(v) if v else self._json({"error": "not found"}, 404)
                if len(parts) == 3 and parts[0] == "livetake-thumb":
                    t = lt.thumb(parts[1], unquote(parts[2]), float(q.get("t", 0) or 0), q.get("crop", "center"))
                    return self._file(t, "image/jpeg", cache=True) if t else self._json({"error": "not found"}, 404)
                if len(parts) == 3 and parts[0] == "photo":
                    p = studio.find_photo(parts[1], parts[2])
                    return self._file(p, "image/jpeg") if p else self._json({"error": "not found"}, 404)
                return self._json({"error": "not found"}, 404)
            except (StudioError, ConfigError, LookError, AdjustError, LiveTakeError, ValueError) as exc:
                return self._json({"error": str(exc)}, 400)

        do_HEAD = do_GET

        def _asset_upload(self):
            """Raw file body (drag and drop on a Look) → assets/. Name in x-file-name."""
            n = int(self.headers.get("content-length") or 0)
            if not n or n > MAX_ASSET:
                raise StudioError("File is empty or too large.")
            from urllib.parse import unquote
            data = self.rfile.read(n)
            return self._json({"name": studio.looks.add_file(unquote(self.headers.get("x-file-name", "")), data)}, 201)

        def _photo_upload(self, slug: str):
            """Raw JPEG body (Add photos box) → the event's watched folder. Name in x-file-name."""
            n = int(self.headers.get("content-length") or 0)
            if not n or n > MAX_PHOTO:
                raise StudioError(f"File is empty or larger than {MAX_PHOTO // 1024 // 1024} MB.")
            from urllib.parse import unquote
            data = self.rfile.read(n)
            return self._json(studio.add_photo(slug, unquote(self.headers.get("x-file-name", "")), data), 201)

        def do_POST(self):
            # Custom header = a browser on another site can't post here without a CORS preflight we never answer.
            if not self._host_ok() or self.headers.get("x-liveframe") != "1":
                return self._json({"error": "forbidden"}, 403)
            parts = [p for p in urlparse(self.path).path.split("/") if p]
            try:
                if parts == ["api", "assets"]:
                    return self._asset_upload()
                if len(parts) == 4 and parts[:2] == ["api", "events"] and parts[3] == "add-photo":
                    return self._photo_upload(parts[2])  # V2.3: photos from another camera
                if len(parts) == 5 and parts[:2] == ["api", "events"] and parts[3:] == ["livetake", "add-clip"]:
                    n = int(self.headers.get("content-length") or 0)  # V2.4: streamed to disk, clips are big
                    return self._json(lt.add_clip(parts[2], unquote(self.headers.get("x-file-name", "")),
                                                  self.rfile, n), 201)
                if parts == ["api", "livetake", "music"]:
                    n = int(self.headers.get("content-length") or 0)
                    if not n or n > 60 * 1024 * 1024:
                        raise StudioError("Track empty or over 60 MB.")
                    return self._json({"name": lt.add_music(unquote(self.headers.get("x-file-name", "")),
                                                            self.rfile.read(n))}, 201)
                body = self._body()
                if parts == ["api", "looks"]:
                    return self._json(studio.looks.save(body), 201)
                if len(parts) == 3 and parts[:2] == ["api", "looks"]:
                    return self._json(studio.looks.save(body, parts[2]))
                if len(parts) == 4 and parts[:2] == ["api", "looks"] and parts[3] == "delete":
                    return self._json({"ok": True, **studio.delete_look(parts[2])})
                if parts == ["api", "adjust", "presets"]:
                    return self._json(studio.adjust.save(str(body.get("name", "")), body.get("adjust") or {}))
                if len(parts) == 5 and parts[:3] == ["api", "adjust", "presets"] and parts[4] == "delete":
                    return self._json(studio.adjust.delete(parts[3]))
                if parts == ["api", "setup", "gallery"]:
                    g = body.get("gallery_default") or "hub"
                    if g not in ("hub", "folder"):
                        raise StudioError("unknown gallery type")
                    studio.save_settings(gallery_default=g)
                    return self._json(studio.setup())
                if parts == ["api", "setup", "hub-link"]:
                    return self._json(studio.save_hub_link(str(body.get("key", ""))))
                if parts == ["api", "setup", "sms-key"]:
                    return self._json(studio.save_sms_key(str(body.get("key", ""))))
                if parts == ["api", "setup", "email-test"]:
                    return self._json(studio.test_email())
                if parts == ["api", "setup", "sms-test"]:
                    return self._json(studio.test_sms(str(body.get("mobile", ""))))
                if parts == ["api", "events"]:
                    return self._json(studio.save_event(body), 201)
                if parts == ["api", "settings"]:
                    s = studio.save_settings(**{k: body[k] for k in ("hub_url", "tether_folder") if k in body})
                    return self._json(s)
                if len(parts) == 5 and parts[:2] == ["api", "events"] and parts[3] == "livetake":
                    slug, action = parts[2], parts[4]
                    if action == "setup":
                        return self._json(lt.save_setup(slug, body))
                    if action == "edit":
                        return self._json(lt.edit(slug, body))
                    if action == "approve":
                        return self._json(lt.approve(slug, str(body.get("hash", ""))))
                    if action == "retry":
                        return self._json(lt.retry(slug))
                    if action == "open-folder":
                        return self._json(lt.open_folder(slug, str(body.get("which", "clips"))))
                if len(parts) == 4 and parts[:2] == ["api", "events"]:
                    slug, action = parts[2], parts[3]
                    if action == "edit":
                        return self._json(studio.save_event(body, slug))
                    if action in ("play", "pause", "close"):
                        status = {"play": "live", "pause": "paused", "close": "closed"}[action]
                        return self._json(studio.set_status(slug, status))
                    if action == "decide":
                        names = body.get("names") or []
                        if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
                            raise StudioError("names must be a list")
                        return self._json(studio.decide(slug, names[:500], str(body.get("decision"))))
                    if action == "undo":
                        return self._json(studio.undo(slug, str(body.get("name", ""))))
                    if action == "adjust":
                        adj = body.get("adjust") or {}
                        if not isinstance(adj, dict):
                            raise StudioError("adjust must be an object")
                        return self._json(studio.adjust_photo(slug, str(body.get("name", "")), adj,
                                                              str(body.get("preset") or "")))
                    if action == "cover":
                        return self._json(studio.shuffle_cover(slug))
                    if action == "notify":
                        only = body.get("to")  # V2.5: just these recipients (added during the event)
                        if only is not None and (not isinstance(only, list) or not all(isinstance(x, str) for x in only)):
                            raise StudioError("to must be a list")
                        return self._json(studio.send_sms(slug, str(body.get("kind", "update")), only=only or None))
                    if action == "delete":  # V2.3
                        return self._json(studio.delete_event(slug, bool(body.get("gallery")), bool(body.get("files")),
                                                              str(body.get("confirm") or "")))
                    if action == "open-folder":  # V2.3 Add photos → Show in Finder
                        return self._json(studio.open_photo_folder(slug))
                    if action == "missing-hide":  # V2.5: "I deleted these on the camera"
                        return self._json(studio.hide_missing(slug))
                    if action == "gallery":
                        return self._json(studio.refresh_gallery(slug))
                return self._json({"error": "not found"}, 404)
            except (StudioError, ConfigError, LookError, AdjustError, ValueError) as exc:
                return self._json({"error": str(exc)}, 400)

    return Handler


def _lan_addresses() -> list[str]:
    """This Mac's IPv4 addresses (the one on the travel router goes in the camera)."""
    import socket
    out = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            out.add(info[4][0])
    except OSError:
        pass
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))  # no packet is sent; just picks the LAN interface
        out.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    return sorted(a for a in out if not a.startswith("127."))


class Server:
    """The running app: screen (HTTP on 127.0.0.1), camera FTP and the live engine."""

    def __init__(self, port: int = 8711, ftp_port: int | None = None, studio: Studio | None = None):
        self.studio = studio or Studio()
        self.ftp = None
        try:
            self.ftp = CameraFTP(self.studio.inbox, port=ftp_port if ftp_port is not None
                                 else int(self.studio.settings()["ftp_port"]),
                                 on_partial=self.studio.note_interrupted)
            self.ftp.start()
            self.studio.camera = self.ftp.status
        except Exception as exc:  # e.g. port taken: the app still works with tethering
            log.error("FTP server not started (%s); camera over cable only", exc)
            self.ftp = None
        try:
            self.httpd = ThreadingHTTPServer(("127.0.0.1", port), make_handler(self.studio, self.ftp))
        except OSError:
            if self.ftp:
                self.ftp.stop()
            raise
        self.studio.start()
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/"
        log.info("LiveFrame ECS %s → %s (data: %s)", __version__, self.url, self.studio.home)

    def serve_forever(self) -> None:
        self.httpd.serve_forever()

    def start_background(self) -> threading.Thread:
        t = threading.Thread(target=self.httpd.serve_forever, name="liveframe-http", daemon=True)
        t.start()
        return t

    def stop(self) -> None:
        self.studio.stop()
        if getattr(self.studio, "livetake", None):
            self.studio.livetake.stop()
        if self.ftp:
            self.ftp.stop()
        self.httpd.shutdown()
        self.httpd.server_close()


def serve(port: int = 8711, ftp_port: int | None = None, open_browser: bool = True,
          studio: Studio | None = None) -> None:
    srv = Server(port, ftp_port, studio)
    if open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(srv.url)).start()
    t = srv.start_background()
    try:
        while t.is_alive():
            t.join(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        srv.stop()
