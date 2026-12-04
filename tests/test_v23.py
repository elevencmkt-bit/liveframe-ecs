"""V2.3: optional LUT / signature (Original Look), Auto that never darkens, delete event, add photos, no recap."""
import io
import json
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageStat

from liveframe import adjust, samples, secrets
from liveframe.app import make_handler
from liveframe.looks import LookError
from liveframe.studio import StudioError
from test_app import KEY, Base

WEB = Path(__file__).resolve().parent.parent / "liveframe" / "web" / "index.html"


def key(im):
    """How bright a photo looks (median and mean of the luminance, 0–1)."""
    h = im.convert("L").histogram()
    return 0.5 * adjust._pct(h, 0.5) + 0.5 * sum(i * n for i, n in enumerate(h)) / sum(h) / 255


def booth(gain=1.0):
    """A bright booth: white walls, a person, a red brand wall. gain scales the light (linear)."""
    im = Image.new("RGB", (900, 600), (238, 236, 232))
    d = ImageDraw.Draw(im)
    d.rectangle([0, 450, 900, 600], fill=(200, 195, 190))
    d.rectangle([350, 150, 550, 550], fill=(60, 40, 35))
    d.ellipse([410, 100, 490, 180], fill=(215, 170, 140))
    d.rectangle([75, 125, 275, 325], fill=(200, 20, 20))
    im = im.filter(ImageFilter.GaussianBlur(2))
    return im.point([min(255, round(((i / 255) ** 2.2 * gain) ** (1 / 2.2) * 255)) for i in range(256)] * 3)


class TestAuto(Base):
    def test_auto_never_darkens_a_bright_or_well_exposed_photo(self):
        for gain in (1.0, 0.55, 0.3):  # bright booth, normal, a bit dark
            im = booth(gain)
            a = adjust.auto(im)
            self.assertGreaterEqual(a["exposure"], 0, (gain, a))
            self.assertGreaterEqual(key(adjust.apply(im, a)), key(im) - 0.01, (gain, a))

    def test_auto_lifts_a_dark_photo_and_tames_an_overexposed_one(self):
        dark = booth(0.04)
        a = adjust.auto(dark)
        self.assertGreater(a["exposure"], 0.8)
        self.assertGreater(key(adjust.apply(dark, a)), key(dark) + 0.1)
        over = booth(4.0)
        b = adjust.auto(over)
        self.assertLess(b["exposure"], 0)
        self.assertGreaterEqual(b["exposure"], -0.6)  # only a little

    def test_new_sliders_move_the_right_way(self):
        im = samples.write_photo(self.tmp / "p.jpg", 300, 200)
        with Image.open(im) as src:
            base = src.convert("RGB")
        m = lambda x: ImageStat.Stat(x).mean  # noqa: E731
        self.assertGreater(m(adjust.apply(base, {"whites": 80}))[1], m(base)[1])
        self.assertLess(m(adjust.apply(base, {"blacks": -80}))[1], m(base)[1])
        self.assertLess(m(adjust.apply(base, {"tint": 80}))[1], m(base)[1])          # + = magenta = less green
        gray = Image.new("RGB", (50, 50), (128, 128, 128))
        self.assertEqual(m(adjust.apply(gray, {"vibrance": 100})), m(gray))           # nothing to saturate
        self.assertEqual(adjust.clean({"exposure": 0.5})["whites"], 0)               # old presets: new sliders at 0


class TestOptionalLook(Base):
    def test_original_look_is_built_in_and_needs_no_file(self):
        o = self.st.looks.get("original")
        self.assertEqual((o["lut"], o["signature"], o["style"], o["long_edge"], o["missing"]), ("", "", "none", 2048, []))
        self.assertEqual(o["color_label"], "No color change")

    def test_original_is_added_once_to_a_mac_from_before(self):
        from liveframe.looks import Looks
        self.st.delete_look("original")
        self.assertFalse(Looks(self.st.home).exists("original"))  # deleting it is respected
        (self.st.home / ".looks_v23").unlink()                      # a Mac from before V2.3
        self.assertTrue(Looks(self.st.home).exists("original"))

    def test_look_without_lut_and_signature_saves(self):
        lk = self.st.looks
        lut = lk.add_file("warm2.cube", (self.st.home / "assets" / "warm.cube").read_bytes())
        sig = lk.add_file("sig.png", (self.st.home / "assets" / "frame.png").read_bytes())
        look = lk.save({"name": "Plain", "use_lut": False, "lut": lut, "style": "none",
                        "signature": sig, "signature_portrait": sig, "long_edge": 1600})
        self.assertEqual((look["lut"], look["signature"], look["signature_portrait"]), ("", "", ""))
        with self.assertRaises(LookError):
            lk.save({"name": "Framed", "style": "frame", "signature": ""})
        with_lut = lk.save({"name": "Warm only", "use_lut": True, "lut": lut, "style": "none"})
        self.assertEqual(with_lut["lut"], lut)

    def test_event_with_original_sends_the_photo_unchanged_except_size(self):
        self.st.save_event({"name": "Plain Expo", "client": "Acme", "look": "original", "backend": "hub",
                            "hub_key": KEY, "client_mobile": "4075550123"})
        self.st.set_status("plain-expo", "live")
        src = self.shoot("DSC0001.JPG")
        with Image.open(src) as im:
            want = ImageStat.Stat(im.convert("RGB")).mean
        self.tick()
        names = [p["name"] for p in self.st.photos("plain-expo", "review")]
        self.assertEqual(len(names), 1)
        self.st.decide("plain-expo", names, "approve")
        self.tick()
        out = self.st.event("plain-expo").sent / names[0]
        with Image.open(out) as im:
            got = ImageStat.Stat(im.convert("RGB")).mean
            self.assertEqual(im.size, (900, 600))  # smaller than 2048: not upscaled
        for a, b in zip(want, got):
            self.assertAlmostEqual(a, b, delta=2.0)  # only JPEG noise: no LUT, no signature
        self.assertIn(names[0], self.hub.files)


class TestDeleteEvent(Base):
    def test_open_event_must_be_closed_first(self):
        self.new_event()
        self.st.set_status("orlando-expo", "live")
        with self.assertRaises(StudioError):
            self.st.delete_event("orlando-expo")
        self.st.set_status("orlando-expo", "paused")
        with self.assertRaises(StudioError):
            self.st.delete_event("orlando-expo")

    def test_default_removes_from_the_app_only(self):
        self.new_event()
        self.st.set_status("orlando-expo", "live")
        self.shoot("DSC0001.JPG")
        self.tick()
        self.st.set_status("orlando-expo", "closed")
        root = self.st.event("orlando-expo").root
        r = self.st.delete_event("orlando-expo")
        self.assertEqual((r["gallery_deleted"], r["files_deleted"]), (False, False))
        self.assertNotIn("orlando-expo", [e["slug"] for e in self.st.events()])
        self.assertTrue(root.is_dir())                            # photos stay on the Mac
        self.assertTrue(secrets.has("hub:orlando-expo"))          # gallery stays online
        again = self.new_event()                                  # same name: a new folder, nothing mixes in
        self.assertEqual(again["slug"], "orlando-expo-2")
        self.assertEqual(again["counters"]["review"], 0)

    def test_draft_event_can_be_deleted_with_its_photos_after_typing_the_name(self):
        self.new_event()
        root = self.st.event("orlando-expo").root
        root.mkdir(parents=True, exist_ok=True)
        with self.assertRaises(StudioError):
            self.st.delete_event("orlando-expo", files=True, confirm="wrong")
        self.assertTrue(self.st.event_file("orlando-expo").exists())
        r = self.st.delete_event("orlando-expo", files=True, confirm="orlando expo")
        self.assertTrue(r["files_deleted"])
        self.assertFalse(root.exists())

    def test_gallery_delete_refused_by_the_hub_deletes_nothing(self):
        self.new_event()
        with self.assertRaises(StudioError) as cm:
            self.st.delete_event("orlando-expo", gallery=True, files=True, confirm="Orlando Expo")
        self.assertIn("Hub", str(cm.exception))
        self.assertTrue(self.st.event_file("orlando-expo").exists())
        self.assertTrue(secrets.has("hub:orlando-expo"))

    def test_gallery_deleted_when_the_hub_supports_it(self):
        self.hub.can_delete = True
        self.new_event()
        r = self.st.delete_event("orlando-expo", gallery=True, confirm="Orlando Expo")
        self.assertTrue(r["gallery_deleted"])
        self.assertEqual(self.hub.deleted, 1)
        self.assertFalse(secrets.has("hub:orlando-expo"))           # the key goes with the gallery


class TestAddPhotos(Base):
    def jpg(self, seed=1):
        p = samples.write_photo(self.tmp / f"other{seed}.jpg", 800, 533, seed=seed + 500)
        return p.read_bytes()

    def test_photos_added_to_a_draft_event_reach_review_once(self):
        self.new_event()
        r = self.st.add_photo("orlando-expo", "IMG_0001.JPG", self.jpg())
        self.assertEqual(r["name"], "IMG_0001.jpg")
        self.st.add_photo("orlando-expo", "IMG_0001.JPG", self.jpg())   # same photo twice
        self.tick()
        self.assertEqual(len(self.st.photos("orlando-expo", "review")), 1)  # duplicate ignored
        self.assertEqual(list(self.st.event("orlando-expo").incoming.iterdir()), [])

    def test_only_jpeg_and_not_in_a_closed_event(self):
        self.new_event()
        for name in ("IMG_0002.HEIC", "DSC0003.ARW", "x.png"):
            with self.assertRaises(StudioError) as cm:
                self.st.add_photo("orlando-expo", name, b"\xff\xd8\xff" + b"0" * 10)
            self.assertIn("JPEG", str(cm.exception))
        with self.assertRaises(StudioError):
            self.st.add_photo("orlando-expo", "fake.jpg", b"not a jpeg")
        self.st.set_status("orlando-expo", "closed")
        with self.assertRaises(StudioError):
            self.st.add_photo("orlando-expo", "IMG_0004.jpg", self.jpg(4))

    def test_file_dropped_in_finder_with_an_old_date_waits_until_whole(self):
        self.new_event()
        folder = self.st.photo_folder("orlando-expo")
        p = folder / "IMG_0005.jpg"
        p.write_bytes(self.jpg(5))
        old = time.time() - 86400
        import os
        os.utime(p, (old, old))                 # Finder keeps the camera's date
        self.st.tick(settle=2.0, route_settle=0, online=True)
        self.assertTrue(p.exists())             # first seen: given time to finish copying
        os.utime(p, (time.time() - 5, time.time() - 5))
        self.st.tick(settle=2.0, route_settle=0, online=True)
        self.assertEqual(len(self.st.photos("orlando-expo", "review")), 1)


class TestRoutes(Base):
    def setUp(self):
        super().setUp()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.st))
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        super().tearDown()

    def post(self, path, data: bytes, headers=None):
        req = urllib.request.Request(self.base + path, data=data, method="POST",
                                     headers={"x-liveframe": "1", **(headers or {})})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def test_add_photo_delete_and_no_recap(self):
        self.new_event()
        jpg = samples.write_photo(self.tmp / "o.jpg", 400, 300, seed=900).read_bytes()
        code, r = self.post("/api/events/orlando-expo/add-photo", jpg, {"x-file-name": "IMG%201.jpg"})
        self.assertEqual((code, r["name"]), (201, "IMG_1.jpg"))
        code, _ = self.post("/api/events/orlando-expo/recap", b"{}", {"content-type": "application/json"})
        self.assertEqual(code, 404)                                          # LiveFrame is photo only
        code, r = self.post("/api/events/orlando-expo/delete", b"{}", {"content-type": "application/json"})
        self.assertEqual((code, r["name"]), (200, "Orlando Expo"))

    def test_screen_has_no_browser_dialogs_and_no_recap(self):
        html = WEB.read_text()
        for bad in ("confirm(", "alert(", "prompt(", "Build recap", "recap"):
            self.assertNotIn(bad, html)
        for good in ("No color change", "No signature", "Add photos", "Delete for good", "Send gallery link?"):
            self.assertIn(good, html)
