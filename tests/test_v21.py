"""V2.1: Looks, 4-field New event, SMS through Quo, the bugs from the 30/11 test."""
import json
import os
import time
import unittest

from PIL import Image

from fakequo import QUO_KEY
from liveframe import samples, sms
from liveframe.studio import StudioError
import test_app
from test_app import KEY, Base


class TestV21(Base):
    def add_look(self, name="Brand warm", **over):
        lk = self.st.looks
        data = {"name": name, "lut": lk.add_file("warm.cube", (self.st.home / "assets" / "warm.cube").read_bytes()),
                "signature": lk.add_file("h.png", (self.st.home / "assets" / "frame.png").read_bytes()),
                "signature_portrait": lk.add_file("v.png", samples.write_frame_png(self.tmp / "v.png", 400, 600)
                                                  .read_bytes()),
                "style": "frame", "long_edge": 1600}
        data.update(over)
        return lk.save(data)

    def approved_photo_in_gallery(self, slug="orlando-expo"):
        self.shoot("DSC1.JPG")
        self.tick()
        self.st.decide(slug, [p["name"] for p in self.st.photos(slug)], "approve")
        self.tick()

    def test_builtin_looks_and_missing_files(self):
        looks = {x["slug"]: x for x in self.st.looks.all()}
        self.assertEqual(set(looks), {"original", "ecs-clean", "ecs-neutral"})  # V2.3: + Original
        self.assertIn("ECS_Clean_v1.cube", looks["ecs-clean"]["missing"])
        self.assertNotIn("ECS_Neutral_identity.cube", looks["ecs-neutral"]["missing"])  # written by the app
        with self.assertRaises(StudioError):
            self.st.save_event({"name": "X", "look": "ecs-clean"})  # says which file is missing
        for name in ("ECS_signature_test_horizontal.png", "ECS_signature_test_vertical.png"):
            self.st.looks.add_file(name, (self.st.home / "assets" / "frame.png").read_bytes())
        self.assertFalse(self.st.looks.get("ecs-neutral")["missing"])
        self.assertTrue(self.st.setup()["look"])

    def test_look_files_preview_and_event(self):
        look = self.add_look()
        self.assertEqual(look["slug"], "brand-warm")
        same = self.st.looks.add_file("warm.cube", (self.st.home / "assets" / "warm.cube").read_bytes())
        self.assertEqual(same, "warm.cube")  # same file dropped again: no copy
        other = self.st.looks.add_file("warm.cube", b"LUT_3D_SIZE 2\n" + b"0 0 0\n" * 8)
        self.assertEqual(other, "warm_2.cube")  # different file, same name: kept apart
        with self.assertRaises(Exception):
            self.st.looks.add_file("notes.txt", b"x")
        for o in ("h", "v"):
            for w in ("before", "after"):
                with Image.open(self.st.looks.preview(look, o, w)) as im:
                    self.assertEqual(im.width > im.height, o == "h")
        ev = self.st.save_event({"name": "Expo", "look": "brand-warm", "client_mobile": "4075550123"})
        self.assertEqual((ev["look_name"], ev["lut"], ev["signature"], ev["signature_portrait"], ev["long_edge"]),
                         ("Brand warm", "warm.cube", "h.png", "v.png", 1600))
        self.assertEqual((ev["curation"], ev["backend"], ev["hub_key"]), ("review", "hub", False))  # defaults
        self.assertEqual(ev["client_mobile"], "+14075550123")
        ev = self.st.save_event({"name": "Expo", "look": "brand-warm", "long_edge": "2560"}, "expo")
        self.assertEqual(ev["long_edge"], 2560)  # Advanced overrides the Look's size
        self.assertEqual(ev["client_mobile"], "")  # cleared on purpose

    def test_portrait_photo_uses_vertical_signature(self):
        self.add_look()
        self.st.save_event({"name": "Expo", "look": "brand-warm", "hub_key": KEY})
        self.st.set_status("expo", "live")
        p = samples.write_photo(self.st.inbox / "V1.JPG", 600, 900, seed=77)
        os.utime(p, (time.time() - 30,) * 2)
        self.tick()
        with Image.open(self.st.event("expo").review / "expo_V1.jpg") as im:
            self.assertLess(im.width, im.height)
        self.assertEqual(self.st.event("expo").signature_portrait.name, "v.png")

    def test_edit_event_keeps_drive_folder_and_vertical_signature(self):
        gallery = self.tmp / "drive"
        gallery.mkdir()
        samples.write_frame_png(self.st.home / "assets" / "frame_v.png", 400, 600)
        ev = self.new_event(backend="folder", hub_key="", target=str(gallery), gallery_link="https://drive/x",
                            signature_portrait="frame_v.png")
        self.assertEqual((ev["target"], ev["signature_portrait"]), (str(gallery), "frame_v.png"))
        # what the Edit form sends back: it has the Drive folder now; blank fields keep the saved ones
        ev = self.st.save_event({"name": "Orlando Expo 2", "client": "Acme", "lut": "warm.cube",
                                 "signature": "frame.png", "signature_portrait": "frame_v.png",
                                 "backend": "folder", "target": "", "gallery_link": ""}, "orlando-expo")
        self.assertEqual((ev["name"], ev["target"], ev["gallery_link"], ev["signature_portrait"]),
                         ("Orlando Expo 2", str(gallery), "https://drive/x", "frame_v.png"))

    def test_raw_files_are_reported(self):
        self.new_event()
        self.st.set_status("orlando-expo", "live")
        raw = self.st.inbox / "DSC0001.ARW"
        raw.write_bytes(b"raw")
        os.utime(raw, (time.time() - 30,) * 2)
        self.tick()
        self.assertEqual(self.st.summary(self.st.event("orlando-expo"))["counters"]["raw"], 1)

    def test_hourly_sms_only_with_new_photos(self):
        sms.save_key(QUO_KEY)
        self.new_event()
        slug = "orlando-expo"
        self.st.set_status(slug, "live")
        self.assertIsNone(self.st.auto_notify(self.st.event(slug)))  # nothing in the gallery yet
        self.approved_photo_in_gallery()
        self.assertEqual(self.quo.sent, [])  # less than an hour since play
        later = time.time() + 3601
        self.assertEqual(self.st.auto_notify(self.st.event(slug), now=later)["count"], 1)
        self.assertEqual(len(self.quo.sent), 1)
        self.assertIsNone(self.st.auto_notify(self.st.event(slug), now=later + 4000))  # nothing new
        self.assertEqual(self.st.sms_log(slug)[0]["kind"], "update (auto)")

    def test_failed_sms_is_logged_and_retried_later(self):
        sms.save_key(QUO_KEY)
        self.new_event()
        slug = "orlando-expo"
        self.st.set_status(slug, "live")
        self.approved_photo_in_gallery()
        self.quo.fail_next = 1
        t = time.time() + 3601
        self.assertIsNone(self.st.auto_notify(self.st.event(slug), now=t))
        self.assertEqual(self.st.sms_log(slug)[0]["status"], "failed")
        self.assertIsNone(self.st.auto_notify(self.st.event(slug), now=t + 60))  # waits 5 min
        self.assertEqual(self.st.auto_notify(self.st.event(slug), now=t + 301)["count"], 1)

    def test_setup_steps(self):
        su = self.st.setup()
        self.assertEqual((su["camera"], su["gallery"], su["sms"]), (False, False, False))
        with self.assertRaises(StudioError):
            self.st.save_sms_key("short")
        self.st.save_sms_key(QUO_KEY)
        self.assertNotIn(QUO_KEY, (self.st.home / "settings.json").read_text())
        with self.assertRaises(StudioError):
            self.st.test_sms("123")
        self.assertTrue(self.st.test_sms("407 555 0199")["sms"])
        self.assertEqual(self.quo.sent[-1]["to"], ["+14075550199"])
        self.st.save_settings(gallery_default="hub")
        self.assertFalse(self.st.setup()["gallery"])  # V2.1.1: Hub needs the one-time connection
        self.st.save_settings(gallery_default="folder")
        self.assertTrue(self.st.setup()["gallery"])
        self.st.save_hub_link(test_app.STUDIO)
        self.assertTrue(self.st.setup()["gallery"])

    def test_old_whatsapp_events_still_load(self):
        f = self.st.home / "events" / "old.toml"
        f.write_text('[event]\nname = "Old"\n[treatment]\nsignature_mode = "none"\n[publish]\nbackend = "hub"\n'
                     '[notice]\nclient_whatsapp = "14075550123"\n'
                     'template = "📸 +{n} new photos from {event} are live in your gallery: {link}"\n')
        ev = self.st.event("old")
        self.assertEqual(ev.client_mobile, "+14075550123")
        self.assertIn("Reply STOP", ev.notice_template)


class TestV21Screen(test_app.TestScreen):
    test_screen_flow = None  # runs in test_app

    def test_looks_and_setup_routes(self):
        import urllib.request
        data = (self.st.home / "assets" / "frame.png").read_bytes()
        req = urllib.request.Request(self.base + "/api/assets", data=data, method="POST",
                                     headers={"x-liveframe": "1", "x-file-name": "My%20Logo.png"})
        with urllib.request.urlopen(req, timeout=10) as r:
            self.assertEqual(json.loads(r.read())["name"], "My_Logo.png")
        code, body = self.call("/api/looks", {"name": "Mine", "signature": "My_Logo.png", "style": "logo"})
        self.assertEqual(code, 201, body)
        looks = json.loads(self.call("/api/looks")[1])["looks"]
        self.assertIn("mine", [x["slug"] for x in looks])
        code, img = self.call("/look-thumb/mine")
        self.assertEqual((code, img[:2]), (200, b"\xff\xd8"))
        code, img = self.call("/look-preview?signature=My_Logo.png&style=logo&orient=v&which=after")
        self.assertEqual((code, img[:2]), (200, b"\xff\xd8"))
        self.assertEqual(self.call("/look-preview?lut=..%2F..%2Fsettings.json")[0], 200)  # name only, ignored
        code, body = self.call("/api/setup/hub-link", {"key": test_app.STUDIO})
        self.assertEqual(code, 200, body)
        self.assertTrue(json.loads(body)["gallery"])
        code, body = self.call("/api/events", {"name": "Expo", "look": "mine", "client_mobile": "+1 407 555 0123"})
        self.assertEqual(code, 201, body)
        self.assertEqual(json.loads(self.call("/api/state")[1])["setup"]["look"], True)


if __name__ == "__main__":
    unittest.main()
