"""V2.2: quick fix in the review (Auto, sliders, presets per location) and undo."""
import json
import os
import time
import unittest

from PIL import Image, ImageStat

from liveframe import adjust, samples
from liveframe.studio import StudioError
from test_app import Base
import test_app

SLUG = "orlando-expo"


def mean(img):
    return ImageStat.Stat(img.convert("RGB")).mean


class TestAdjustMath(unittest.TestCase):
    def setUp(self):
        self.img = Image.new("RGB", (64, 64), (110, 110, 110))

    def test_zero_is_the_photo_as_shot(self):
        self.assertIs(adjust.apply(self.img, adjust.clean({})), self.img)
        self.assertTrue(adjust.is_neutral({"exposure": "0", "contrast": None}))

    def test_clean_clamps_and_ignores_junk(self):
        c = adjust.clean({"exposure": 9, "contrast": -400, "shadows": "abc", "nope": 5, "saturation": float("nan")})
        self.assertEqual(c, {"exposure": 2.0, "contrast": -100, "highlights": 0, "shadows": 0, "temperature": 0,
                             "saturation": 0})

    def test_sliders_move_the_picture_the_right_way(self):
        base = mean(self.img)
        self.assertGreater(mean(adjust.apply(self.img, {"exposure": 1}))[1], base[1] + 20)
        self.assertLess(mean(adjust.apply(self.img, {"exposure": -1}))[1], base[1] - 20)
        warm = mean(adjust.apply(self.img, {"temperature": 60}))
        self.assertGreater(warm[0], warm[2] + 10)
        dark = Image.new("RGB", (8, 8), (40, 40, 40))
        self.assertGreater(mean(adjust.apply(dark, {"shadows": 80}))[0], 48)
        bright = Image.new("RGB", (8, 8), (200, 200, 200))
        self.assertLess(mean(adjust.apply(bright, {"highlights": -80}))[0], 192)
        color = Image.new("RGB", (8, 8), (180, 90, 60))
        r, g, b = mean(adjust.apply(color, {"saturation": -100}))
        self.assertLess(max(r, g, b) - min(r, g, b), 2)

    def test_curves_stay_monotonic(self):
        for a in ({"contrast": 100}, {"contrast": -100}, {"shadows": 100, "highlights": -100},
                  {"exposure": 2, "contrast": 100}):
            c = adjust._curve(adjust.clean(a), 1.0)
            self.assertEqual(c, sorted(c), a)

    def test_auto_fixes_dark_and_blue_photos(self):
        dark_blue = Image.new("RGB", (300, 200))
        for x in range(300):
            for y in range(0, 200, 20):
                dark_blue.paste((30 + x // 6, 40 + x // 6, 80 + x // 5), (x, y, x + 1, y + 20))
        a = adjust.auto(dark_blue)
        self.assertGreater(a["exposure"], 0.5)
        self.assertGreater(a["temperature"], 0)      # bluish → warmer
        fixed = adjust.apply(dark_blue, a)
        self.assertGreater(mean(fixed)[1], mean(dark_blue)[1] + 25)
        good = Image.new("RGB", (100, 100), (118, 118, 118))
        self.assertEqual(adjust.auto(good)["exposure"], 0)
        self.assertEqual(adjust.auto(good)["temperature"], 0)


class TestQuickFix(Base):
    def live_photos(self, n=2):
        self.new_event()
        self.st.set_status(SLUG, "live")
        for i in range(n):
            self.shoot(f"DSC{i:04d}.JPG")
        self.tick()
        return [p["name"] for p in self.st.photos(SLUG, "review")]

    def test_presets_are_saved_on_the_mac_with_numbers(self):
        P = self.st.adjust
        d = P.save("Dark booth", {"exposure": 0.7, "shadows": 30})
        self.assertEqual([(p["key"], p["name"]) for p in d["presets"]], [(1, "Dark booth")])
        P.save("Bright aisle", {"exposure": -0.3})
        d = P.save("dark BOOTH", {"exposure": 0.9})          # same name = update, keeps number 1
        self.assertEqual([(p["key"], p["name"], p["adjust"]["exposure"]) for p in d["presets"]],
                         [(1, "dark BOOTH", 0.9), (2, "Bright aisle", -0.3)])
        with self.assertRaises(adjust.AdjustError):
            P.save("  ", {})
        for i in range(7):
            P.save(f"P{i}", {})
        with self.assertRaises(adjust.AdjustError):
            P.save("Tenth", {})                                # keys 1–9
        pid = d["presets"][1]["id"]
        P.set_active(pid)
        self.assertEqual(self.st.state()["preset"]["name"], "Bright aisle")
        self.assertEqual(P.delete(pid)["active"], "")          # deleting the active one turns it off
        self.assertIsNone(P.active())
        with self.assertRaises(adjust.AdjustError):
            P.set_active("nope")
        data = json.loads((self.st.home / "adjust_presets.json").read_text())
        self.assertEqual(len(data["presets"]), 8)

    def test_active_preset_goes_to_every_new_photo(self):
        self.new_event()
        self.st.set_status(SLUG, "live")
        self.shoot("DSC0001.JPG")
        self.tick()
        plain = self.st.photos(SLUG, "review")[0]["name"]
        d = self.st.adjust.save("Dark booth", {"exposure": 1.0})
        self.st.adjust.set_active(d["presets"][0]["id"])
        self.shoot("DSC0002.JPG")
        self.tick()
        names = [p["name"] for p in self.st.photos(SLUG, "review")]
        fixed = [n for n in names if n != plain][0]
        self.assertEqual(self.st.edit_info(SLUG, fixed)["preset"], "Dark booth")
        self.assertEqual(self.st.edit_info(SLUG, fixed)["adjust"]["exposure"], 1.0)
        self.assertEqual(self.st.edit_info(SLUG, plain)["preset"], "")
        self.st.adjust.set_active("")                          # off: the next ones come as shot
        self.shoot("DSC0003.JPG")
        self.tick()
        third = [p["name"] for p in self.st.photos(SLUG, "review") if p["name"] not in names][0]
        self.assertTrue(adjust.is_neutral(self.st.edit_info(SLUG, third)["adjust"]))

    def test_adjust_treats_again_from_the_original_and_keeps_the_order(self):
        names = self.live_photos(2)
        first = self.st.event(SLUG).review / names[0]
        before_mtime = first.stat().st_mtime
        with Image.open(first) as im:
            before = mean(im)
        time.sleep(0.02)
        r = self.st.adjust_photo(SLUG, names[0], {"exposure": 1.2, "temperature": 40}, "Dark booth")
        with Image.open(first) as im:
            after = mean(im)
            self.assertEqual(im.size, (900, 600))              # same size as before, signature still applied
        self.assertGreater(after[1], before[1] + 15)
        self.assertEqual(first.stat().st_mtime, before_mtime)
        self.assertEqual([p["name"] for p in self.st.photos(SLUG, "review")], names)
        self.assertEqual(self.st.edit_info(SLUG, names[0])["preset"], "Dark booth")
        # back to zero = the photo as first treated (from the original, never from the edited JPEG)
        self.st.adjust_photo(SLUG, names[0], {})
        with Image.open(first) as im:
            again = mean(im)
        self.assertLess(max(abs(a - b) for a, b in zip(again, before)), 1.5)
        self.assertEqual(self.st.edit_info(SLUG, names[0])["preset"], "")
        # the thumbnail follows the new version
        t = self.st.thumbnail(SLUG, names[0], 200)
        self.assertGreaterEqual(t.stat().st_mtime, first.stat().st_ctime)

    def test_auto_and_preview(self):
        names = self.live_photos(1)
        a = self.st.auto_adjust(SLUG, names[0])["adjust"]
        self.assertEqual(set(a), set(adjust.SLIDERS))
        jpg = self.st.adjust_preview(SLUG, names[0], {"exposure": "0.5"})
        self.assertEqual(jpg[:2], b"\xff\xd8")
        # preview is not saved
        self.assertTrue(adjust.is_neutral(self.st.edit_info(SLUG, names[0])["adjust"]))

    def test_only_photos_still_in_review_can_be_adjusted(self):
        names = self.live_photos(2)
        self.st.decide(SLUG, [names[0]], "approve")
        self.tick()
        self.assertFalse(self.st.edit_info(SLUG, names[0])["editable"])
        with self.assertRaises(StudioError):
            self.st.adjust_photo(SLUG, names[0], {"exposure": 1})
        with self.assertRaises(StudioError):
            self.st.adjust_photo(SLUG, "../settings.json", {"exposure": 1})
        self.st.decide(SLUG, [names[1]], "reject")
        self.tick()
        self.st.adjust_photo(SLUG, names[1], {"exposure": 0.5})  # rejected: can be fixed and approved after all

    def test_photos_from_before_v22_find_their_original(self):
        names = self.live_photos(1)
        ev = self.st.event(SLUG)
        from liveframe.state import Ledger
        led = Ledger(ev.state_db)
        led.conn.execute("DELETE FROM edits")
        led.close()
        self.st.adjust_photo(SLUG, names[0], {"exposure": 0.4})
        led = Ledger(ev.state_db)
        self.assertTrue(led.get_edit(names[0])["original"].startswith("originals/"))
        led.close()

    def test_undo_window_for_approvals_and_undo_reject(self):
        names = self.live_photos(3)
        self.st.undo_hold = 5.0
        self.st.decide(SLUG, [names[0]], "approve")
        self.tick()
        self.assertEqual(self.hub.posts, 0)                    # still inside the undo window
        r = self.st.undo(SLUG, names[0])
        self.assertEqual(r["name"], names[0])
        self.assertEqual([p["name"] for p in self.st.photos(SLUG, "review")], names)  # same place
        # reject → Z brings it back
        self.st.decide(SLUG, [names[1]], "reject")
        self.tick()
        self.st.undo(SLUG, names[1])
        self.tick()
        self.assertEqual(self.st.summary(self.st.event(SLUG))["counters"]["rejected"], 0)
        self.assertEqual(len(self.st.photos(SLUG, "review")), 3)
        # after the window the approval goes out and can't be undone
        self.st.decide(SLUG, [names[2]], "approve")
        f = self.st.event(SLUG).approved / names[2]
        old = time.time() - 10
        os.utime(f, (old, old))
        self.tick()
        self.assertEqual(sorted(self.hub.files), [names[2]])
        with self.assertRaises(StudioError):
            self.st.undo(SLUG, names[2])


class TestQuickFixScreen(test_app.TestScreen):
    test_screen_flow = None  # runs in test_app already; only the HTTP helper is reused

    def test_routes(self):
        self.new_event()
        self.st.set_status(SLUG, "live")
        self.shoot("DSC1.JPG")
        self.tick()
        name = json.loads(self.call(f"/api/events/{SLUG}/photos?folder=review")[1])["photos"][0]["name"]
        code, body = self.call("/api/adjust")
        self.assertEqual((code, json.loads(body)["presets"]), (200, []))
        code, body = self.call(f"/api/events/{SLUG}/auto?name={name}")
        self.assertEqual(code, 200, body)
        code, jpg = self.call(f"/adjust-preview/{SLUG}/{name}?exposure=0.6&temperature=20")
        self.assertEqual((code, jpg[:2]), (200, b"\xff\xd8"))
        code, body = self.call(f"/api/events/{SLUG}/adjust", {"name": name, "adjust": {"exposure": 0.6}})
        self.assertEqual(code, 200, body)
        self.assertEqual(json.loads(self.call(f"/api/events/{SLUG}/edit?name={name}")[1])["adjust"]["exposure"], 0.6)
        code, body = self.call("/api/adjust/presets", {"name": "Dark booth", "adjust": {"exposure": 0.6}})
        pid = json.loads(body)["presets"][0]["id"]
        self.assertEqual(json.loads(self.call("/api/adjust/active", {"id": pid})[1])["active"], pid)
        self.assertEqual(self.call("/api/adjust/active", {"id": "zzz"})[0], 400)
        self.assertEqual(json.loads(self.call(f"/api/adjust/presets/{pid}/delete", {})[1])["presets"], [])
        code, _ = self.call(f"/api/events/{SLUG}/decide", {"names": [name], "decision": "reject"})
        self.assertEqual(json.loads(self.call(f"/api/events/{SLUG}/undo", {"name": name})[1])["name"], name)
        self.assertEqual(self.call(f"/api/events/{SLUG}/adjust", {"name": name, "adjust": [1]})[0], 400)


if __name__ == "__main__":
    unittest.main()
