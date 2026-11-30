"""V2.2.1: every new photo opens as shot (presets apply to the open photo only) and event card covers."""
import json
import os
import time

from PIL import Image, ImageStat

from liveframe import adjust
from test_app import Base
import test_app

SLUG = "orlando-expo"


def mean(path):
    with Image.open(path) as im:
        return ImageStat.Stat(im.convert("RGB")).mean


class TestNewPhotoAsShot(Base):
    def test_preset_and_adjustment_never_carry_over(self):
        self.new_event()
        self.st.set_status(SLUG, "live")
        self.shoot("DSC0001.JPG")
        self.tick()
        first = self.st.photos(SLUG, "review")[0]["name"]
        p = self.st.adjust.save("Dark booth", {"exposure": 1.0})["presets"][0]
        self.st.adjust_photo(SLUG, first, p["adjust"], p["name"])    # preset 1 on photo 1
        self.st.decide(SLUG, [first], "approve")
        self.shoot("DSC0002.JPG")
        self.tick()
        second = self.st.photos(SLUG, "review")[0]["name"]
        self.assertNotEqual(second, first)
        info = self.st.edit_info(SLUG, second)
        self.assertEqual(info["preset"], "")                          # photo 2 opens at zero, no preset
        self.assertTrue(adjust.is_neutral(info["adjust"]))
        self.assertEqual(self.st.edit_info(SLUG, first)["preset"], "Dark booth")
        self.assertEqual(self.st.edit_info(SLUG, first)["adjust"]["exposure"], 1.0)
        # the approved photo went to the gallery with the adjustment it got
        sent = self.st.event(SLUG).sent
        self.assertGreater(mean(sent / first)[1], mean(self.st.event(SLUG).review / second)[1] + 15)

    def test_old_active_key_from_220_is_ignored(self):
        f = self.st.home / "adjust_presets.json"
        f.write_text(json.dumps({"presets": [{"id": "p1", "name": "Dark booth", "adjust": {"exposure": 1}}],
                                 "active": "p1"}))
        self.new_event()
        self.st.set_status(SLUG, "live")
        self.shoot("DSC0001.JPG")
        self.tick()
        name = self.st.photos(SLUG, "review")[0]["name"]
        self.assertTrue(adjust.is_neutral(self.st.edit_info(SLUG, name)["adjust"]))
        self.assertNotIn("preset", self.st.state())
        self.st.adjust.save("Bright aisle", {})
        self.assertNotIn("active", json.loads(f.read_text()))


class TestCover(Base):
    def event_with(self, n_photos, approve):
        self.new_event()
        self.st.set_status(SLUG, "live")
        for i in range(n_photos):
            self.shoot(f"DSC{i:04d}.JPG")
        self.tick()
        names = [p["name"] for p in self.st.photos(SLUG, "review")]
        if approve:
            self.st.decide(SLUG, names[:approve], "approve")
        if len(names) > approve:
            self.st.decide(SLUG, [names[-1]], "reject")
        self.tick()
        return names

    def card(self):
        return next(e for e in self.st.events() if e["slug"] == SLUG)

    def test_cover_is_drawn_once_from_approved_photos_and_kept(self):
        names = self.event_with(7, approve=5)
        approved = set(names[:5])
        c = self.card()
        self.assertEqual(len(c["cover"]), 4)
        self.assertTrue(set(c["cover"]) <= approved)                 # never review or rejected
        self.assertEqual(c["cover_pool"], 5)
        for _ in range(5):                                           # same cover every time the list opens
            self.assertEqual(self.card()["cover"], c["cover"])
        self.assertTrue((self.st.event(SLUG).root / "cover.json").exists())
        new = self.st.shuffle_cover(SLUG)
        self.assertEqual(len(new["cover"]), 4)
        self.assertTrue(set(new["cover"]) <= approved)
        self.assertNotEqual(set(new["cover"]), set(c["cover"]))      # 5 photos: always another set
        self.assertEqual(self.card()["cover"], new["cover"])

    def test_small_event_and_neutral_cover(self):
        self.event_with(3, approve=0)
        c = self.card()
        self.assertEqual((c["cover"], c["cover_pool"]), ([], 0))      # neutral cover (screen shows the name)
        names = [p["name"] for p in self.st.photos(SLUG, "review")]
        self.st.decide(SLUG, names[:2], "approve")
        self.tick()
        self.assertEqual(sorted(self.card()["cover"]), sorted(names[:2]))

    def test_cover_drops_photos_that_left_the_gallery(self):
        names = self.event_with(2, approve=1)
        self.assertEqual(self.card()["cover"], [names[0]])
        os.remove(self.st.event(SLUG).sent / names[0])
        self.assertEqual(self.card()["cover"], [])

    def test_cover_thumbs_are_small_and_cached(self):
        names = self.event_with(2, approve=1)
        t = self.st.cover_thumb(SLUG, names[0])
        with Image.open(t) as im:
            self.assertLessEqual(max(im.size), 360)
        m = t.stat().st_mtime
        time.sleep(0.02)
        self.assertEqual(self.st.cover_thumb(SLUG, names[0]).stat().st_mtime, m)
        self.assertIsNone(self.st.cover_thumb(SLUG, names[1]))       # rejected: never on the cover
        self.assertIsNone(self.st.cover_thumb(SLUG, "../x.jpg"))


class TestCoverScreen(test_app.TestScreen):
    test_screen_flow = None

    def test_routes(self):
        self.new_event()
        self.st.set_status(SLUG, "live")
        for i in range(3):
            self.shoot(f"DSC{i}.JPG")
        self.tick()
        names = [p["name"] for p in self.st.photos(SLUG, "review")]
        self.st.decide(SLUG, names, "approve")
        self.tick()
        ev = json.loads(self.call("/api/events")[1])["events"][0]
        self.assertEqual(sorted(ev["cover"]), sorted(names))
        code, jpg = self.call(f"/cover/{SLUG}/{ev['cover'][0]}")
        self.assertEqual((code, jpg[:2]), (200, b"\xff\xd8"))
        code, body = self.call(f"/api/events/{SLUG}/cover", {})
        self.assertEqual((code, sorted(json.loads(body)["cover"])), (200, sorted(names)))
        self.assertEqual(self.call(f"/cover/{SLUG}/nope.jpg")[0], 404)
