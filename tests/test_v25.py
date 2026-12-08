"""V2.5 (after the first real event, 07/12/2026): the camera side never waits on the internet, videos are set
aside at once, photos that didn't arrive are listed, several people get the notices, Auto measures with the
Look and protects the highlights, Clarity / Sharpness, presets in a dropdown."""
import threading
import time

from PIL import Image, ImageDraw, ImageFilter

import test_app
from fakequo import QUO_KEY
from liveframe import adjust, pipeline, sms
from liveframe.lut import apply_lut
from liveframe.studio import StudioError, Uplink
from test_v23 import WEB

SLUG = "orlando-expo"


class TestReceiving(test_app.Base):
    def test_video_is_set_aside_without_reading_it_and_photos_keep_coming(self):
        self.new_event(lut="", signature="", signature_mode="none")
        self.st.set_status(SLUG, "live")
        self.shoot("DSC00010.JPG")
        clip = self.st.inbox / "C0001.MP4"
        clip.write_bytes(b"\0" * 300_000)
        t = time.time() - 30
        import os
        os.utime(clip, (t, t))
        self.shoot("DSC00011.JPG")
        real = pipeline.sha1_of

        def no_video(p):
            assert p.suffix.lower() != ".mp4", "a video must never be read"
            return real(p)

        pipeline.sha1_of = no_video
        try:
            self.tick(online=False)
        finally:
            pipeline.sha1_of = real
        ev = self.st.event(SLUG)
        self.assertEqual(len(self.st.photos(SLUG, "review")), 2)
        self.assertTrue((ev.video / "C0001.MP4").exists())
        c = self.st.counters(ev)
        self.assertEqual((c["videos"], c["failed"]), (1, 0))
        self.assertEqual(self.st.missing(ev)["count"], 0)       # a video never counts as a missing photo

    def test_slow_upload_never_holds_the_camera_side(self):
        self.new_event(lut="", signature="", signature_mode="none")
        self.st.set_status(SLUG, "live")
        self.shoot("DSC00001.JPG")
        self.tick(online=False)
        name = self.st.photos(SLUG, "review")[0]["name"]
        self.st.decide(SLUG, [name], "approve")
        self.st.local_tick(settle=0, route_settle=0)
        gate, started = threading.Event(), threading.Event()
        real = pipeline.publish

        def stuck(f, ev):  # the phone's internet: one photo takes forever
            started.set()
            gate.wait(10)
            return real(f, ev)

        pipeline.publish = stuck
        try:
            th = threading.Thread(target=self.st.send_tick, kwargs={"online": True})
            th.start()
            self.assertTrue(started.wait(5))
            self.assertTrue(self.st.uplink.as_dict(True)["busy"])
            self.shoot("DSC00002.JPG")
            t0 = time.time()
            self.st.local_tick(settle=0, route_settle=0)    # the camera's new photo comes in meanwhile
            self.assertLess(time.time() - t0, 5)
            self.assertEqual(len(self.st.photos(SLUG, "review")), 1)
            gate.set()
            th.join(10)
        finally:
            pipeline.publish = real
        self.assertIn(name, self.hub.files)
        up = self.st.uplink.as_dict(True)
        self.assertEqual((up["queue"], up["busy"]), (0, False))
        self.assertGreater(up["last_ok"], 0)

    def test_uplink_tells_slow_from_offline(self):
        u = Uplink()
        self.assertEqual(u.as_dict(False)["state"], "offline")
        self.assertEqual(u.as_dict(True)["state"], "ok")
        u.queue = 10
        for _ in range(3):
            u.record("x.jpg", 1_500_000, 12.0)                 # 12 s per photo
        d = u.as_dict(True)
        self.assertEqual((d["state"], d["per_photo"], d["eta"]), ("slow", 12.0, 120))
        self.assertEqual(d["kbps"], 122)
        u.fail("Hub unreachable: timed out")
        self.assertEqual(u.as_dict(True)["state"], "failing")


class TestMissingPhotos(test_app.Base):
    def test_gaps_in_the_numbers_and_cut_off_transfers(self):
        self.new_event(lut="", signature="", signature_mode="none")
        self.st.set_status(SLUG, "live")
        for n in (120, 121, 243, 244):
            self.shoot(f"DSC{n:05d}.JPG")
        self.tick(online=False)
        self.st.note_interrupted(self.st.inbox / "DSC00245.JPG")   # Wi-Fi lost in the middle of the last one
        ev = self.st.event(SLUG)
        m = self.st.missing(ev)
        self.assertEqual(m["count"], 122)
        self.assertEqual(m["ranges"], [{"from": "DSC00122", "to": "DSC00242", "count": 121},
                                       {"from": "DSC00245", "to": "DSC00245", "count": 1}])
        self.assertEqual(self.st.summary(ev)["missing"]["count"], 122)
        # Levi sends them again from the camera (Not Transferred): they come in and the warning goes away
        for n in range(122, 243):
            self.shoot(f"DSC{n:05d}.JPG")
        self.shoot("DSC00245.JPG")
        self.tick(online=False)
        self.assertEqual(self.st.missing(ev)["count"], 0)

    def test_raw_and_numbers_from_other_names(self):
        ev = self.st.event(self.new_event(lut="", signature="", signature_mode="none")["slug"])
        names = ["DSC00010.JPG", "DSC00011.ARW", "DSC00013.JPG", "C0001.MP4", "C0009.MP4", "IMG_1.jpg",
                 "DSC00013_1234.JPG", "_DSC5000.JPG", "DSC09000.JPG"]
        m = self.st.missing(ev, names)
        self.assertEqual(m["ranges"], [{"from": "DSC00012", "to": "DSC00012", "count": 1}])  # 9000: a new card

    def test_hide_deleted_on_camera(self):
        self.new_event(lut="", signature="", signature_mode="none")
        self.st.set_status(SLUG, "live")
        for n in (1, 5):
            self.shoot(f"DSC{n:05d}.JPG")
        self.tick(online=False)
        r = self.st.hide_missing(SLUG)
        self.assertEqual((r["hidden"], r["missing"]["count"]), (3, 0))
        self.shoot("DSC00009.JPG")
        self.tick(online=False)
        self.assertEqual(self.st.missing(self.st.event(SLUG))["count"], 3)  # a new gap still shows


class TestRecipients(test_app.Base):
    def test_several_mobiles_and_emails_all_get_the_notices(self):
        sms.save_key(QUO_KEY)
        ev = self.new_event(lut="", signature="", signature_mode="none", notice_channel="both",
                            client_mobiles=["(407) 555-0123", "+1 321 555 0199", "4075550123"],
                            client_emails="ana@acme.com, Bob@Acme.com")
        self.assertEqual(ev["client_mobiles"], ["+14075550123", "+13215550199"])     # repeat dropped
        self.assertEqual(ev["client_emails"], ["ana@acme.com", "Bob@Acme.com"])
        self.assertEqual(ev["client_mobile"], "+14075550123")                       # old screens: the first
        r = self.st.send_sms(SLUG, "start")
        self.assertEqual(sorted(x["to"][0] for x in self.quo.sent), ["+13215550199", "+14075550123"])
        self.assertEqual(sorted(r["to"]), sorted(["+14075550123", "+13215550199", "ana@acme.com", "Bob@Acme.com"]))
        self.assertEqual(len(self.st.sms_log(SLUG)), 4)

    def test_add_someone_during_the_event_and_send_only_to_them(self):
        sms.save_key(QUO_KEY)
        self.new_event(lut="", signature="", signature_mode="none")
        self.st.send_sms(SLUG, "start")
        self.st.save_event({"name": "Orlando Expo", "client_mobiles": "+1 407 555 0123\n+1 321 555 0199"}, SLUG)
        r = self.st.send_sms(SLUG, "start", only=["(321) 555-0199"])
        self.assertEqual(r["to"], ["+13215550199"])
        self.assertEqual(self.quo.sent[-1]["to"], ["+13215550199"])
        self.assertEqual(len(self.quo.sent), 2)

    def test_bad_entry_is_named(self):
        with self.assertRaises(StudioError) as cm:
            self.new_event(client_mobiles=["+1 407 555 0123", "12"])
        self.assertIn("12", str(cm.exception))
        with self.assertRaises(StudioError):
            self.new_event(notice_channel="email", client_emails=["ana@acme.com", "nope"])


def booth():
    im = Image.new("RGB", (900, 600), (150, 148, 145))
    d = ImageDraw.Draw(im)
    d.rectangle([0, 450, 900, 600], fill=(110, 105, 100))
    d.rectangle([350, 150, 550, 550], fill=(45, 35, 30))
    d.ellipse([410, 100, 490, 180], fill=(190, 150, 125))
    d.rectangle([75, 300, 330, 440], fill=(170, 20, 20))
    d.rectangle([620, 80, 860, 260], fill=(232, 232, 230))    # a lit white sign
    return im.filter(ImageFilter.GaussianBlur(2))


def bright_look(im):
    """A Look that already brightens a lot (like an S-Log → Rec.709 LUT does)."""
    return im.point([min(255, round(((i / 255) ** 0.6) * 255)) for i in range(256)] * 3)


def clipped(im):
    h = im.convert("L").histogram()
    return sum(h[250:]) / sum(h)


class TestAutoWithTheLook(test_app.Base):
    def test_auto_does_not_add_up_with_a_brightening_look(self):
        dim = booth().point(lambda v: int(v * 0.55))
        alone = adjust.auto(dim)
        with_look = adjust.auto(dim, look=bright_look)
        self.assertGreater(alone["exposure"], 0.3, alone)
        self.assertLess(with_look["exposure"], alone["exposure"], with_look)
        out = bright_look(adjust.apply(dim, with_look))
        self.assertLessEqual(clipped(out), max(clipped(bright_look(dim)), 0.01) + 0.006)

    def test_auto_protects_the_highlights(self):
        im = booth()
        a = adjust.auto(im)
        self.assertLessEqual(clipped(adjust.apply(im, a)), max(clipped(im), 0.01) + 0.006, a)

    def test_studio_auto_uses_the_event_look(self):
        self.new_event(signature="", signature_mode="none")
        self.st.set_status(SLUG, "live")
        self.shoot("DSC00001.JPG")
        self.tick(online=False)
        name = self.st.photos(SLUG, "review")[0]["name"]
        seen = {}
        real = adjust.auto

        def spy(img, look=None):
            seen["look"] = look
            return real(img, look=look)

        adjust.auto = spy
        try:
            self.st.auto_adjust(SLUG, name)
        finally:
            adjust.auto = real
        self.assertIsNotNone(seen["look"])
        probe = Image.new("RGB", (4, 4), (120, 90, 60))
        self.assertEqual(seen["look"](probe).tobytes(), apply_lut(probe, self.st.event(SLUG).lut).tobytes())


class TestDetail(test_app.Base):
    def test_clarity_and_sharpness(self):
        im = booth()
        self.assertIs(adjust.apply(im, {"sharpness": 0, "clarity": 0}), im)
        self.assertNotEqual(adjust.apply(im, {"clarity": 60}).tobytes(), im.tobytes())
        self.assertNotEqual(adjust.apply(im, {"clarity": -60}).tobytes(), im.tobytes())
        self.assertEqual(adjust.apply(im, {"sharpness": 80}).tobytes(), im.tobytes())  # sharpness: at output size
        self.assertNotEqual(adjust.sharpen(im, {"sharpness": 80}).tobytes(), im.tobytes())
        self.assertEqual(adjust.clean({"sharpness": -50})["sharpness"], 0)
        self.assertFalse(adjust.is_neutral({"sharpness": 10}))

    def test_sharpened_photo_is_saved(self):
        self.new_event(lut="", signature="", signature_mode="none")
        self.st.set_status(SLUG, "live")
        self.shoot("DSC00001.JPG")
        self.tick(online=False)
        name = self.st.photos(SLUG, "review")[0]["name"]
        before = (self.st.event(SLUG).review / name).read_bytes()
        r = self.st.adjust_photo(SLUG, name, {"sharpness": 70, "clarity": 30})
        self.assertEqual((r["adjust"]["sharpness"], r["adjust"]["clarity"]), (70, 30))
        self.assertNotEqual((self.st.event(SLUG).review / name).read_bytes(), before)


class TestScreen(test_app.Base):
    def test_screen_has_v25_controls(self):
        html = WEB.read_text()
        for s in ('id="q-psel"', 'name="client_mobiles"', "client_emails", "+ Add another mobile", "misshide",
                  "didn’t arrive from the camera", "Not Transferred", "function netPill", "Slow internet",
                  "'Detail'", "offerLinkToNew"):
            self.assertIn(s, html)
        self.assertNotIn('class="pchip', html)
