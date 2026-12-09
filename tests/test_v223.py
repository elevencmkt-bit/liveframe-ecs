"""V2.2.3: whole vertical photos, finer adjustments, Before / After and client notices by email."""
import io
import os
import time

from PIL import Image, ImageStat

import test_app
from fakequo import QUO_KEY
from liveframe import adjust, hub, samples, secrets, sms
from liveframe.studio import StudioError
from test_app import STUDIO

SLUG = "orlando-expo"


def portrait_like_a7iii(path, seed=5):
    """What the A7 III writes for a vertical shot: landscape pixels + EXIF Orientation 6 (rotate 90°)."""
    im = Image.new("RGB", (900, 600))
    for x in range(0, 900, 30):
        im.paste(((x + seed * 40) % 256, 90, 140), (x, 0, x + 30, 600))
    im.paste((250, 250, 250), (0, 0, 900, 40))  # a white band on one side: must survive (nothing cropped)
    exif = Image.Exif()
    exif[0x0112] = 6
    path.parent.mkdir(parents=True, exist_ok=True)
    im.save(path, "JPEG", exif=exif.tobytes(), quality=92)
    t = time.time() - 30
    os.utime(path, (t, t))
    return path


class TestVerticalWhole(test_app.Base):
    def test_vertical_comes_out_whole_with_vertical_signature(self):
        samples.write_frame_png(self.st.home / "assets" / "frame_v.png", 400, 600)
        self.new_event(signature_portrait="frame_v.png", long_edge="900")
        self.st.set_status(SLUG, "live")
        portrait_like_a7iii(self.st.inbox / "DSC0100.JPG")
        self.tick()
        name = self.st.photos(SLUG, "review")[0]["name"]
        with Image.open(self.st.event(SLUG).review / name) as im:
            self.assertEqual(im.size, (600, 900))                  # upright and whole: 2:3, no crop
        thumb = self.st.thumbnail(SLUG, name, 360)
        with Image.open(thumb) as im:
            self.assertEqual(im.size, (240, 360))
        self.st.decide(SLUG, [name], "approve")
        self.tick()
        with Image.open(io.BytesIO(self.hub.files[name])) as im:  # what the client's gallery got
            self.assertEqual(im.size, (600, 900))
        self.assertEqual(self.st.event(SLUG).signature_portrait.name, "frame_v.png")


class TestFinerAdjust(test_app.Base):
    def test_fine_values_are_kept_and_old_presets_unchanged(self):
        a = adjust.clean({"exposure": 0.0213, "contrast": 0.37, "temperature": 12})
        self.assertEqual((a["exposure"], a["contrast"], a["temperature"]), (0.021, 0.37, 12))
        self.assertIsInstance(a["temperature"], int)                # whole numbers stay whole
        p = self.st.adjust.save("Dark booth", {"exposure": 1.0, "contrast": 20})["presets"][0]
        self.assertEqual((p["adjust"]["exposure"], p["adjust"]["contrast"]), (1.0, 20))

    def test_first_steps_change_little(self):
        img = Image.new("RGB", (64, 64), (110, 110, 110))
        base = ImageStat.Stat(img).mean[0]
        # the screen's first slider step (+1 of 100) = exposure 2 × 0.01² EV; +10 = 0.02 EV
        one = ImageStat.Stat(adjust.apply(img, {"exposure": 0.0002})).mean[0]
        ten = ImageStat.Stat(adjust.apply(img, {"exposure": 0.02})).mean[0]
        self.assertLessEqual(abs(one - base), 1)
        self.assertLess(abs(ten - base), 3)

    def test_new_photo_is_never_adjusted(self):
        self.new_event()
        self.st.set_status(SLUG, "live")
        for i in range(5):
            self.shoot(f"DSC{i:04d}.JPG")
        self.tick()
        names = [p["name"] for p in self.st.photos(SLUG, "review")]
        self.st.adjust_photo(SLUG, names[1], {"exposure": 0.5}, "")
        for n in names:
            info = self.st.edit_info(SLUG, n)
            self.assertEqual(adjust.is_neutral(info["adjust"]), n != names[1], n)
            self.assertEqual(info["preset"], "")


class TestBeforeAfter(test_app.TestScreen):
    def test_before_is_the_camera_original_and_changes_nothing(self):
        self.new_event(long_edge="600")
        self.st.set_status(SLUG, "live")
        self.shoot("DSC0001.JPG")
        self.tick()
        name = self.st.photos(SLUG, "review")[0]["name"]
        self.st.adjust_photo(SLUG, name, {"exposure": 1.0}, "")
        treated = (self.st.event(SLUG).review / name).read_bytes()
        code, jpg = self.call(f"/before/{SLUG}/{name}")
        self.assertEqual(code, 200)
        with Image.open(io.BytesIO(jpg)) as im:
            self.assertEqual(im.size, (900, 600))                   # the camera picture, no 600 px output
        self.assertEqual((self.st.event(SLUG).review / name).read_bytes(), treated)
        self.assertEqual(self.st.edit_info(SLUG, name)["adjust"]["exposure"], 1.0)
        self.assertEqual(self.call(f"/before/{SLUG}/nope.jpg")[0], 404)

    def test_screen_has_v223_controls(self):
        code, html = self.call("/")
        self.assertEqual(code, 200)
        for s in (b'id="ba"', b"Before / After", b"<kbd>B</kbd>", b"SLIDER_CURVE", b'name="client_emails"',
                  b'name="notice_channel"', b"Send test email", b"object-fit: contain"):
            self.assertIn(s, html)


class TestEmailNotices(test_app.TestScreen):
    def gallery_photo(self):
        self.st.set_status(SLUG, "live")
        self.shoot("DSC1.JPG")
        self.tick()
        self.st.decide(SLUG, [p["name"] for p in self.st.photos(SLUG)], "approve")
        self.tick()

    def test_channel_defaults_and_validation(self):
        ev = self.new_event()
        self.assertEqual((ev["notice_channel"], ev["client_email"]), ("sms", ""))
        with self.assertRaises(StudioError):
            self.new_event(notice_channel="email", client_email="")          # email needs the address
        with self.assertRaises(StudioError):
            self.new_event(client_email="not-an-email")
        with self.assertRaises(StudioError):
            self.new_event(notice_channel="fax")
        ev = self.st.save_event({"name": "Orlando Expo", "lut": "warm.cube", "signature": "frame.png",
                                 "notice_channel": "both", "client_email": " ana@acme.com "}, SLUG)
        self.assertEqual((ev["notice_channel"], ev["client_email"]), ("both", "ana@acme.com"))  # Edit changes it

    def test_email_only(self):
        self.new_event(notice_channel="email", client_email="ana@acme.com", client_mobile="")
        r = self.st.send_sms(SLUG, "start")
        self.assertEqual(r["channels"], ["email"])
        self.assertEqual(self.hub.emails[-1], {"kind": "start", "to": "ana@acme.com", "count": 0, "auth": "gallery"})
        self.assertEqual(self.quo.sent, [])
        self.gallery_photo()
        r = self.st.auto_notify(self.st.event(SLUG), now=time.time() + 3601)
        self.assertEqual((r["count"], r["channels"]), (1, ["email"]))
        self.assertEqual(self.hub.emails[-1]["kind"], "update")
        log = self.st.sms_log(SLUG)
        self.assertEqual([(x["channel"], x["to"], x["status"]) for x in log][:2],
                         [("email", "ana@acme.com", "sent"), ("email", "ana@acme.com", "sent")])

    def test_sms_and_email(self):
        sms.save_key(QUO_KEY)
        self.new_event(notice_channel="both", client_email="ana@acme.com")
        self.gallery_photo()
        code, body = self.call(f"/api/events/{SLUG}/notify", {"kind": "update"})
        self.assertEqual(code, 200, body)
        self.assertEqual(len(self.quo.sent), 1)
        self.assertEqual(len(self.hub.emails), 1)
        self.assertEqual({x["channel"] for x in self.st.sms_log(SLUG)}, {"sms", "email"})

    def test_sms_only_is_unchanged(self):
        sms.save_key(QUO_KEY)
        self.new_event(client_email="ana@acme.com")                    # an email on file, but the channel is SMS
        self.st.send_sms(SLUG, "start")
        self.assertEqual(len(self.quo.sent), 1)
        self.assertEqual(self.hub.emails, [])

    def test_email_failure_is_logged(self):
        self.new_event(notice_channel="email", client_email="ana@acme.com", client_mobile="")
        self.hub.email_fail = True
        with self.assertRaises(StudioError):
            self.st.send_sms(SLUG, "start")
        self.assertEqual(self.st.sms_log(SLUG)[0]["status"], "failed")

    def test_drive_event_uses_studio_key_and_test_email(self):
        secrets.set(hub.STUDIO_KEY, STUDIO)
        gallery = self.tmp / "drive"
        gallery.mkdir()
        self.new_event(backend="folder", hub_key="", target=str(gallery), gallery_link="https://drive.example/x",
                       notice_channel="email", client_email="ana@acme.com")
        self.st.send_sms(SLUG, "start")
        e = self.hub.emails[-1]
        self.assertEqual((e["auth"], e["link"], e["title"]), ("studio", "https://drive.example/x", "Orlando Expo"))
        code, body = self.call("/api/setup/email-test", {})
        self.assertEqual(code, 200, body)
        self.assertTrue(self.st.setup()["email_test_ok_at"])
        self.assertEqual(self.hub.emails[-1]["auth"], "studio")
