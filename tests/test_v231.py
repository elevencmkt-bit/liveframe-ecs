"""V2.3.1: Auto reads the photo (light meter + near-gray white balance) and thumbnails never stay black."""
import concurrent.futures as cf
import io
import threading
import urllib.request
from http.server import ThreadingHTTPServer

from PIL import Image, ImageDraw, ImageFilter

from liveframe import adjust
from liveframe.app import make_handler
from test_app import Base

SLUG = "orlando-expo"


def light(im, gain=1.0, r=1.0, g=1.0, b=1.0):
    """The same scene with more / less light (linear gain) and a color cast per channel."""
    lut = lambda m: [min(255, round(((i / 255) ** 2.2 * gain * m) ** (1 / 2.2) * 255)) for i in range(256)]
    return im.point(lut(r) + lut(g) + lut(b))


def room():
    """A room: light wall, white sheets, wood floor, a dark wardrobe, a lamp, a face."""
    im = Image.new("RGB", (900, 600), (205, 200, 192))
    d = ImageDraw.Draw(im)
    d.rectangle([0, 420, 900, 600], fill=(150, 120, 95))
    d.rectangle([100, 300, 600, 470], fill=(235, 235, 232))
    d.rectangle([650, 120, 820, 400], fill=(70, 75, 90))
    d.ellipse([700, 60, 760, 120], fill=(255, 250, 235))
    d.ellipse([300, 150, 380, 230], fill=(215, 170, 140))
    return im.filter(ImageFilter.GaussianBlur(2))


def booth():
    """A bright booth: white walls, a person, a red car."""
    im = Image.new("RGB", (900, 600), (238, 236, 232))
    d = ImageDraw.Draw(im)
    d.rectangle([0, 450, 900, 600], fill=(200, 195, 190))
    d.rectangle([350, 150, 550, 550], fill=(60, 40, 35))
    d.ellipse([410, 100, 490, 180], fill=(215, 170, 140))
    d.rectangle([75, 300, 330, 440], fill=(200, 20, 20))
    return im.filter(ImageFilter.GaussianBlur(2))


def key(im):
    h = im.convert("L").histogram()
    return 0.5 * adjust._pct(h, 0.5) + 0.5 * sum(i * n for i, n in enumerate(h)) / sum(h) / 255


DARK = light(room(), 0.12, 1.25, 1.0, 0.7)          # underexposed bedroom under a warm lamp (DSC00343)
BRIGHT = light(booth(), 1.0, 1.12, 1.0, 0.82)       # bright, warm indoor booth (DSC00376)
GOOD = room()                                       # correctly exposed, neutral


class TestAutoReadsThePhoto(Base):
    def test_dark_photo_is_lifted_to_a_healthy_middle(self):
        a = adjust.auto(DARK)
        self.assertGreater(a["exposure"], 1.0, a)
        self.assertTrue(0.40 <= key(adjust.apply(DARK, a)) <= 0.62, a)

    def test_dark_photo_with_a_lamp_in_frame_is_still_lifted(self):
        im = light(room(), 0.25, 1.1, 1.0, 0.9)
        self.assertGreater(adjust.auto(im)["exposure"], 0.4)

    def test_well_exposed_photo_stays_almost_unchanged(self):
        a = adjust.auto(GOOD)
        self.assertEqual(a["exposure"], 0, a)
        self.assertLessEqual(abs(a["temperature"]), 5, a)
        self.assertEqual(a["tint"], 0, a)
        self.assertLess(abs(key(adjust.apply(GOOD, a)) - key(GOOD)), 0.03, a)

    def test_bright_photo_keeps_its_light_and_warmth_is_only_softened(self):
        a = adjust.auto(BRIGHT)
        self.assertEqual(a["exposure"], 0, a)
        self.assertGreaterEqual(key(adjust.apply(BRIGHT, a)), key(BRIGHT) - 0.01)
        self.assertTrue(-adjust.AUTO_TEMP_MAX <= a["temperature"] < 0, a)  # a bit cooler, never a fixed -50

    def test_white_balance_is_small_varies_per_photo_and_never_pink(self):
        photos = {"dark": DARK, "bright": BRIGHT, "good": GOOD,
                  "blue": light(room(), 0.8, 0.8, 1.0, 1.3), "green": light(room(), 0.8, 1.0, 1.18, 1.0)}
        got = {n: adjust.auto(im) for n, im in photos.items()}
        temps = {n: a["temperature"] for n, a in got.items()}
        self.assertGreater(len(set(temps.values())), 2, temps)              # each photo gets its own value
        for n, a in got.items():
            self.assertLessEqual(abs(a["temperature"]), adjust.AUTO_TEMP_MAX, (n, a))
            self.assertLessEqual(abs(a["tint"]), adjust.AUTO_TINT_MAX, (n, a))
        for n in ("dark", "bright"):                                         # warm light: no magenta cast
            self.assertLessEqual(got[n]["tint"], 0, (n, got[n]))
        self.assertGreater(temps["blue"], 0)                                 # bluish → warmer
        self.assertLess(temps["dark"], 0)                                    # warm lamp → a bit cooler
        self.assertGreater(got["green"]["tint"], 0)                          # greenish → magenta

    def test_overexposed_photo_gets_no_color_from_its_few_colored_bits(self):
        a = adjust.auto(light(booth(), 3.0))
        self.assertLess(a["exposure"], 0)
        self.assertEqual((a["temperature"], a["tint"]), (0, 0), a)


class TestThumbnails(Base):
    def test_same_thumbnail_asked_many_times_at_once_always_comes_back_whole(self):
        self.new_event(lut="", signature="", signature_mode="none")
        self.st.set_status(SLUG, "live")
        for i in range(4):
            self.shoot(f"DSC{i:04d}.jpg")
        self.tick()
        names = [p["name"] for p in self.st.photos(SLUG, "review")]
        self.st.decide(SLUG, names, "reject")
        self.assertEqual(len(self.st.photos(SLUG, "rejected")), 4)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.st, None))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            url = f"http://127.0.0.1:{srv.server_address[1]}/thumb/{SLUG}/%s?s=360"

            def get(n):
                data = urllib.request.urlopen(url % n, timeout=30).read()
                with Image.open(io.BytesIO(data)) as im:
                    im.load()
                    return im.size

            with cf.ThreadPoolExecutor(24) as ex:
                sizes = list(ex.map(get, [n for n in names for _ in range(6)]))
            self.assertTrue(all(max(s) == 360 for s in sizes), sizes)
            left = [p.name for p in (self.st.event(SLUG).root / ".thumbs").iterdir() if p.name.startswith(".")]
            self.assertEqual(left, [])  # no temp files left behind
        finally:
            srv.shutdown()
            srv.server_close()

    def test_grid_keeps_loading_thumbnails_and_retries_a_failed_one(self):
        from test_v23 import WEB
        html = WEB.read_text()
        self.assertIn("function thumbLoad(", html)
        self.assertIn("im.replaceWith(old)", html)
